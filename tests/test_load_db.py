"""Tests for loading, seeding and scraping the database of one book edition."""

import json

import pytest
import requests

from blfs_manager import paths, utils
from blfs_manager.book import Book
from blfs_manager.bootstrapper import BookError


@pytest.fixture
def layout(tmp_path, monkeypatch):
    package, state = tmp_path / 'pkg', tmp_path / 'state'
    package.mkdir()
    (package / 'lfs-deps-11.3').write_text('{"seed": "11.3"}')
    monkeypatch.setattr(paths, 'PACKAGE_DIR', package)
    monkeypatch.setenv(paths.STATE_DIR_ENV, str(state))
    return state


@pytest.fixture
def scrapes(monkeypatch):
    calls = []

    def fake_bootstrap(base_url, db_path):
        calls.append(base_url)
        with open(db_path, 'w') as handle:
            json.dump({'scraped': base_url, 'run': len(calls)}, handle)

    monkeypatch.setattr(utils, 'bootstrap', fake_bootstrap)
    return calls


def test_shipped_edition_is_seeded_without_scraping(layout, scrapes):
    assert utils.load_db(Book.parse('11.3')) == {'seed': '11.3'}
    assert scrapes == []


def test_other_edition_is_scraped_into_its_own_file(layout, scrapes):
    edition = Book.parse('12.4')
    assert utils.load_db(edition)['scraped'] == edition.url
    assert (layout / 'lfs-deps-12.4').exists()
    assert not (layout / 'lfs-deps-11.3').exists()


def test_systemd_is_not_served_the_sysv_database(layout, scrapes):
    utils.load_db(Book.parse('11.3'))
    edition = Book.parse('11.3-systemd')
    assert utils.load_db(edition)['scraped'] == edition.url
    assert json.loads((layout / 'lfs-deps-11.3').read_text()) == {'seed': '11.3'}


def test_an_edition_is_scraped_only_once(layout, scrapes):
    utils.load_db(Book.parse('12.4'))
    utils.load_db(Book.parse('12.4'))
    assert len(scrapes) == 1


def test_refresh_scrapes_again_even_when_an_edition_shipped(layout, scrapes):
    edition = Book.parse('11.3')
    utils.load_db(edition)
    assert utils.load_db(edition, refresh=True)['scraped'] == edition.url


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


def test_unpublished_edition_names_the_edition(layout, monkeypatch):
    def missing(base_url, db_path):
        raise http_error(404)

    monkeypatch.setattr(utils, 'bootstrap', missing)
    with pytest.raises(SystemExit, match='19.7-systemd.*not published'):
        utils.load_db(Book.parse('19.7'))


@pytest.mark.parametrize('error', [
    requests.ConnectionError('offline'), http_error(500), BookError('no index')])
def test_failed_refresh_keeps_the_existing_database(layout, scrapes, monkeypatch, error):
    edition = Book.parse('12.4')
    utils.load_db(edition)
    before = (layout / 'lfs-deps-12.4').read_text()

    def failing(base_url, db_path):
        raise error

    monkeypatch.setattr(utils, 'bootstrap', failing)
    with pytest.raises(SystemExit, match='Could not download'):
        utils.load_db(edition, refresh=True)
    assert (layout / 'lfs-deps-12.4').read_text() == before
