"""Tests for how download_deps turns database entries into download targets.

The pre-1.0.8 loop paired URLs with hashes using zip(). The book records one
MD5 sum per package but lists patches as extra URLs, so for 89 of 924 BLFS
packages zip() truncated the list and the patch was never downloaded -- the
build then failed at `patch -Np1`.

Transport concerns (resume, mirrors, cache verification) belong to
blfs_manager.downloader and are covered in tests/test_downloader.py. Here the
Downloader is stubbed so these tests pin the mapping from database entry to
(filename, mirrors, hash) and the handling of packages that are not downloadable.
"""

import os

import pytest

from blfs_manager import commands as commands_module
from blfs_manager import paths
from blfs_manager.commands import Commands
from blfs_manager.downloader import ChecksumError, DownloadResult, DownloadStatus
from tests.conftest import entry

TARBALL = 'https://example.invalid/pkg-1.0.tar.xz'
MIRROR = 'https://mirror.invalid/pkg-1.0.tar.xz'
EXTRA_ARCHIVES = ['https://example.org/ed-1.19.tar.lz', 'https://example.org/words.xz',
                  'https://example.org/font.pcf.gz', 'https://example.org/box.jar']
PATCH = 'https://www.linuxfromscratch.org/patches/blfs/11.3/pkg-1.0-fix-1.patch'
MD5 = '0123456789abcdef0123456789abcdef'


class FakeDownloader:
    """Records fetch() calls instead of touching the network."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def fetch(self, urls, destination, expected_hash=None):
        self.calls.append((list(urls), destination, expected_hash))
        if self.error is not None:
            raise self.error
        return DownloadResult(filename=destination,
                              status=DownloadStatus.DOWNLOADED,
                              url=list(urls)[0])

    @property
    def filenames(self):
        return [os.path.basename(path) for _, path, _ in self.calls]

    @property
    def hashes(self):
        return {os.path.basename(path): md5 for _, path, md5 in self.calls}


@pytest.fixture
def fake_downloader(monkeypatch):
    fetcher = FakeDownloader()
    monkeypatch.setattr(commands_module, 'Downloader', lambda *a, **kw: fetcher)
    return fetcher


def test_patch_url_is_downloaded_despite_single_hash(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH], hashes=[MD5])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.filenames == ['pkg-1.0.tar.xz', 'pkg-1.0-fix-1.patch']


def test_hash_is_applied_to_the_tarball_only(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH], hashes=[MD5])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {
        'pkg-1.0.tar.xz': MD5, 'pkg-1.0-fix-1.patch': None}


def test_hashes_skip_over_a_patch_between_two_archives(fake_downloader):
    """Lua 5.4.4: the patch used to be checked against the test suite's sum."""
    docs = 'https://example.invalid/pkg-docs-1.0.tar.xz'
    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH, docs], hashes=[MD5, 'f' * 32])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {
        'pkg-1.0.tar.xz': MD5, 'pkg-1.0-fix-1.patch': None,
        'pkg-docs-1.0.tar.xz': 'f' * 32}


def test_hashes_skip_over_mirrors(fake_downloader):
    """texlive lists every file twice, over HTTP and FTP."""
    other = 'https://example.invalid/other-1.0.tar.xz'
    db = {'pkg': entry('pkg', urls=[TARBALL, MIRROR, other, other],
                       hashes=[MD5, 'f' * 32])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {
        'pkg-1.0.tar.xz': MD5, 'other-1.0.tar.xz': 'f' * 32}


def test_one_hash_entry_per_url_is_read_by_position(fake_downloader):
    docs = 'https://example.invalid/pkg-docs-1.0.tar.xz'
    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH, docs],
                       hashes=[MD5, None, 'f' * 32])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {
        'pkg-1.0.tar.xz': MD5, 'pkg-1.0-fix-1.patch': None,
        'pkg-docs-1.0.tar.xz': 'f' * 32}


def test_files_the_commands_use_are_downloaded_whatever_their_extension(
        fake_downloader):
    """TigerVNC installs ../vncserver, which no extension list would match."""
    db = {'pkg': entry(
        'pkg', urls=[TARBALL, 'https://example.invalid/vncserver',
                     'https://example.invalid/docs/'],
        hashes=[MD5], commands=['install -m755 ../vncserver /usr/bin'])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.filenames == ['pkg-1.0.tar.xz', 'vncserver']


def test_a_hash_slot_without_a_sum_is_not_taken_from_a_neighbour(fake_downloader):
    docs = 'https://example.invalid/pkg-docs-1.0.tar.xz'
    db = {'pkg': entry('pkg', urls=[TARBALL, docs], hashes=[None, 'f' * 32])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {
        'pkg-1.0.tar.xz': None, 'pkg-docs-1.0.tar.xz': 'f' * 32}


def test_a_mirror_with_a_sum_fills_in_for_one_without(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL, MIRROR], hashes=[None, MD5])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.hashes == {'pkg-1.0.tar.xz': MD5}


def test_query_and_escapes_are_not_part_of_the_filename(fake_downloader):
    db = {'pkg': entry(
        'pkg', urls=['https://example.invalid/gtk%2B-1.0.tar.xz?download=1'],
        hashes=[MD5])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.filenames == ['gtk+-1.0.tar.xz']


def test_files_are_stored_in_the_source_cache(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL], hashes=[MD5])}
    before = os.getcwd()
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.calls[0][1] == str(
        paths.sources_dir() / 'pkg-1.0.tar.xz')
    assert os.getcwd() == before


def test_all_urls_downloaded_when_hashes_absent(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH], hashes=[])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.filenames == ['pkg-1.0.tar.xz', 'pkg-1.0-fix-1.patch']


def test_urls_sharing_a_basename_are_grouped_as_mirrors(fake_downloader):
    db = {'pkg': entry('pkg', urls=[TARBALL, MIRROR], hashes=[MD5])}
    Commands(db, []).download_deps(['pkg'])
    assert len(fake_downloader.calls) == 1, 'mirrors are one logical file'
    mirrors, destination, hash_val = fake_downloader.calls[0]
    assert mirrors == [TARBALL, MIRROR]
    assert os.path.basename(destination) == 'pkg-1.0.tar.xz'
    assert hash_val == MD5


def test_checksum_error_does_not_stop_the_other_downloads(monkeypatch, caplog):
    """One stale sum used to end `blfs-pm --all` with a traceback."""
    fetcher = FakeDownloader(error=ChecksumError('does not match'))
    monkeypatch.setattr(commands_module, 'Downloader', lambda *a, **kw: fetcher)
    db = {'pkg': entry('pkg', urls=[TARBALL], hashes=[MD5]),
          'other': entry('other', urls=['https://example.invalid/other.tgz'])}
    failed = Commands(db, []).download_deps(['pkg', 'other'])
    assert failed == ['pkg-1.0.tar.xz', 'other.tgz']
    assert 'does not match' in caplog.text


def test_transport_failure_is_reported_not_raised(monkeypatch, caplog):
    """fetch() reports transport failures via the result, not an exception."""
    class FailingDownloader(FakeDownloader):
        def fetch(self, urls, destination, expected_hash=None):
            self.calls.append((list(urls), destination, expected_hash))
            return DownloadResult(filename=destination,
                                  status=DownloadStatus.FAILED,
                                  error='connection reset')

    fetcher = FailingDownloader()
    monkeypatch.setattr(commands_module, 'Downloader', lambda *a, **kw: fetcher)

    db = {'pkg': entry('pkg', urls=[TARBALL, PATCH], hashes=[MD5])}
    Commands(db, []).download_deps(['pkg'])

    assert len(fetcher.calls) == 2, 'a failed file must not abort the queue'
    assert 'connection reset' in caplog.text


def test_non_archive_urls_are_skipped(fake_downloader):
    db = {'pkg': entry('pkg', urls=['https://example.invalid/homepage.html'],
                       hashes=[])}
    Commands(db, []).download_deps(['pkg'])
    assert fake_downloader.calls == []


def test_book_section_is_skipped_not_downloaded(fake_downloader):
    db = {'Xorg Libraries': entry('Xorg Libraries', urls=[TARBALL], hashes=[])}
    Commands(db, []).download_deps(['Xorg Libraries'])
    assert fake_downloader.calls == []


def test_collection_page_is_skipped_not_downloaded(fake_downloader, caplog):
    caplog.set_level('INFO')
    db = {'XCB Utilities': entry(
        'XCB Utilities', urls=['https://xcb.freedesktop.org/dist/', PATCH],
        hashes=[None, None])}
    assert Commands(db, []).download_deps(['XCB Utilities']) == []
    assert fake_downloader.calls == []
    assert '"XCB Utilities" package must be installed manually' in caplog.text


def test_unknown_package_does_not_crash(fake_downloader):
    Commands({}, []).download_deps(['Cantarell fonts'])
    assert fake_downloader.calls == []


def test_every_package_in_the_queue_is_fetched(fake_downloader):
    db = {
        'a': entry('a', urls=['https://x.invalid/a-1.tar.gz'], hashes=[MD5]),
        'b': entry('b', urls=['https://x.invalid/b-1.tar.gz'], hashes=[MD5]),
    }
    Commands(db, []).download_deps(['a', 'b'])
    assert fake_downloader.filenames == ['a-1.tar.gz', 'b-1.tar.gz']


def test_every_archive_type_the_book_uses_is_downloaded():
    database = {'pkg-1.0': entry('pkg-1.0', urls=EXTRA_ARCHIVES)}
    files = Commands(database, [])._source_files('pkg-1.0')
    assert [source.mirrors[0] for source in files] == EXTRA_ARCHIVES
