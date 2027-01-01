"""Tests for how the command line selects a book edition."""

import pytest

from blfs_manager import blfspm, book as book_module


class FakeJournal:
    def print_history(self):
        pass


class FakeCommands:
    created = []

    def __init__(self, database, installed, journal=None, book=None):
        self.journal = FakeJournal()
        self.cleanup = lambda signum, frame: None
        FakeCommands.created.append((database, book))

    def search(self, pkg):
        pass

    def write_installed_log(self):
        pass


@pytest.fixture
def run(monkeypatch, tmp_path):
    loads = []
    FakeCommands.created = []
    monkeypatch.setattr(book_module, 'LFS_RELEASE_PATH', tmp_path / 'lfs-release')
    monkeypatch.setattr(blfspm.paths, 'preflight', lambda: None)
    monkeypatch.setattr(blfspm, 'load_installed_log', lambda: [])
    monkeypatch.setattr(blfspm.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(blfspm, 'Commands', FakeCommands)

    def fake_load(edition, refresh=False):
        loads.append((edition.name, refresh))
        return {}

    monkeypatch.setattr(blfspm, 'load_db', fake_load)

    def invoke(*argv):
        monkeypatch.setattr('sys.argv', ['blfs-pm', *argv])
        blfspm.main()
        return loads

    return invoke


def test_book_version_selects_the_edition(run):
    assert run('-s', 'zlib', '--book-version', '12.4') == [('12.4', False)]
    assert FakeCommands.created == [({}, '12.4')]


def test_systemd_flag_combines_with_book_version(run):
    assert run('-s', 'zlib', '--book-version', '12.4', '--systemd') == [
        ('12.4-systemd', False)]


def test_detected_edition_is_used_by_default(run, tmp_path):
    (tmp_path / 'lfs-release').write_text('12.4-systemd\n')
    assert run('-s', 'zlib') == [('12.4-systemd', False)]


def test_refresh_alone_is_an_action(run):
    assert run('--refresh-book', '--book-version', 'svn') == [('svn', True)]


@pytest.mark.parametrize('argv', [(), ('--history',)])
def test_actions_without_package_data_do_not_load_a_book(run, argv):
    assert run(*argv) == []


def test_invalid_book_version_is_a_usage_error(run, capsys):
    with pytest.raises(SystemExit) as excinfo:
        run('-s', 'zlib', '--book-version', 'stable')
    assert excinfo.value.code == 2
    assert '12.4-systemd' in capsys.readouterr().err
