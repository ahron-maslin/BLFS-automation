"""Tests for choosing which BLFS book edition to work from."""

import pytest

from blfs_manager import book as book_module
from blfs_manager.book import Book, DEFAULT_BOOK, UnknownBookError

VIEW = 'https://www.linuxfromscratch.org/blfs/view/'


class TestParse:
    @pytest.mark.parametrize('text,name,url', [
        ('11.3', '11.3', VIEW + '11.3/'),
        ('12.4', '12.4', VIEW + '12.4/'),
        ('12.4-systemd', '12.4-systemd', VIEW + '12.4-systemd/'),
        (' 12.4-systemd\n', '12.4-systemd', VIEW + '12.4-systemd/'),
        ('svn', 'svn', VIEW + 'svn/'),
        ('svn-systemd', 'svn-systemd', VIEW + 'systemd/'),
    ])
    def test_editions(self, text, name, url):
        edition = Book.parse(text)
        assert edition.name == name
        assert edition.url == url
        assert edition.db_filename == f'lfs-deps-{name}'

    def test_systemd_argument_selects_the_systemd_edition(self):
        assert Book.parse('12.4', systemd=True).name == '12.4-systemd'

    def test_systemd_argument_does_not_double_the_suffix(self):
        assert Book.parse('12.4-systemd', systemd=True).name == '12.4-systemd'

    @pytest.mark.parametrize('text', ['13.0', '13.1', '14.0'])
    def test_releases_without_a_sysv_book_use_systemd(self, text):
        assert Book.parse(text).name == f'{text}-systemd'

    @pytest.mark.parametrize('text', [
        '', 'stable', '12', '12.4.1', '../11.3', '12.4/../x', 'systemd', '12.4-rc1'])
    def test_rejects_anything_else(self, text):
        with pytest.raises(UnknownBookError, match='12.4-systemd'):
            Book.parse(text)


class TestResolve:
    @pytest.fixture
    def release(self, tmp_path, monkeypatch):
        path = tmp_path / 'lfs-release'
        monkeypatch.setattr(book_module, 'LFS_RELEASE_PATH', path)
        return path

    def test_explicit_version_wins_over_the_running_system(self, release):
        release.write_text('12.4-systemd\n')
        assert book_module.resolve('12.0').name == '12.0'

    def test_running_system_is_detected(self, release):
        release.write_text('12.4-systemd\n')
        assert book_module.resolve().name == '12.4-systemd'

    def test_systemd_flag_applies_to_the_detected_version(self, release):
        release.write_text('12.4\n')
        assert book_module.resolve(systemd=True).name == '12.4-systemd'

    @pytest.mark.parametrize('text,name', [
        ('r13.1-45', 'svn'), ('r13.1-45-systemd', 'svn-systemd')])
    def test_development_systems_use_the_development_book(self, release, text, name):
        release.write_text(text)
        assert book_module.resolve().name == name

    def test_default_when_not_on_an_lfs_system(self, release):
        assert book_module.resolve().name == DEFAULT_BOOK

    def test_systemd_flag_applies_to_the_default(self, release):
        assert book_module.resolve(systemd=True).name == f'{DEFAULT_BOOK}-systemd'

    def test_unrecognised_release_falls_back_with_a_warning(self, release, caplog):
        release.write_text('my custom build')
        assert book_module.resolve().name == DEFAULT_BOOK
        assert '--book-version' in caplog.text

    def test_undecodable_release_falls_back(self, release):
        release.write_bytes(b'\xff\xfe\x00')
        assert book_module.resolve().name == DEFAULT_BOOK
