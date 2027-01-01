"""Parser tests for the BLFS book scraper.

The scraper is the schema: nothing downstream can be more correct than what
``parse_page()`` extracts from the book's HTML. These tests pin its behaviour
against hand-written fixtures that mimic the real book markup, so a BLFS layout
change fails here instead of silently degrading the database. Markup the parser
once misread is covered in ``test_book_parsing.py``.

Everything is offline. ``bootstrap()`` is exercised with ``url_get`` replaced,
and no test performs network I/O.

Realistic whole-page structures live in ``tests/fixtures/*.html``; narrow parser
quirks are expressed as inline HTML so the input and the assertion stay next to
each other.
"""

import json
from dataclasses import asdict
from pathlib import Path

import pytest
import requests

from blfs_manager import bootstrapper
from blfs_manager.bootstrapper import (
    BookError, build_database, parse_index, parse_page, strip_text,
)
from blfs_manager.define import DbTypes

FIXTURES = Path(__file__).parent / 'fixtures'
BASE = 'https://book.invalid/'
PAGE_URL = BASE + 'general/page.html'


def parse_html(markup):
    """Parses one page and returns the database it makes up.

    Args:
        markup (str): HTML source.

    Returns:
        dict: The database, in the form it has on disk.
    """
    database = build_database({PAGE_URL: parse_page(markup, PAGE_URL)})
    return {name: asdict(entry) for name, entry in database.items()}


def parse(name):
    """Parses a fixture file the same way.

    Args:
        name (str): File name inside ``tests/fixtures``.

    Returns:
        dict: The database, in the form it has on disk.
    """
    return parse_html((FIXTURES / name).read_text())


class TestStripText:
    def test_collapses_newline_and_indent(self):
        assert strip_text('Setting up the\n    Xorg Build\n    Environment') == \
            'Setting up the Xorg Build Environment'

    def test_collapses_a_run_of_blank_lines(self):
        assert strip_text('Foo\n\n\nBar') == 'Foo Bar'

    def test_collapses_a_bare_newline(self):
        assert strip_text('Foo\nBar') == 'Foo Bar'

    def test_trims_leading_and_trailing_spaces(self):
        assert strip_text('  Tk  ') == 'Tk'

    def test_leaves_plain_text_untouched(self):
        assert strip_text('NSPR-4.35') == 'NSPR-4.35'

    def test_handles_empty_string(self):
        assert strip_text('') == ''

    def test_non_breaking_space_becomes_a_plain_one(self):
        # Nobody can type the name of a chapter that contains U+00A0.
        assert strip_text('Chapter\xa024.\xa0Graphical Environments') == \
            'Chapter 24. Graphical Environments'


class TestStandardPackagePage:
    def test_extracts_the_package_name_from_h1(self):
        db = parse('standard_package.html')
        assert 'NSPR-4.35' in db

    def test_records_one_entry_per_blfs_package(self):
        db = parse('standard_package.html')
        blfs = [k for k, v in db.items() if v[DbTypes.TYPE] == 'BLFS']
        assert blfs == ['NSPR-4.35']

    def test_extracts_the_download_url(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.URL] == [
            'https://archive.mozilla.org/pub/nspr/releases/v4.35/src/nspr-4.35.tar.gz']

    def test_ftp_mirror_is_filtered_out(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert not any(u.startswith('ftp://') for u in entry[DbTypes.URL])

    def test_extracts_the_md5_sum(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.HASHES] == ['5be51b4a3607b0c2a3b6a0e1b1a1e7ad']

    def test_download_size_lines_are_not_mistaken_for_hashes(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert len(entry[DbTypes.HASHES]) == 1

    def test_extracts_required_dependencies(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.DEPS][DbTypes.REQUIRED] == \
            ['Zlib-1.2.13', 'libffi-3.4.4']

    def test_extracts_recommended_dependencies(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.DEPS][DbTypes.RECOMMENDED] == ['SQLite-3.40.1']

    def test_extracts_optional_dependencies_of_both_kinds(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.DEPS][DbTypes.OPTIONAL] == \
            ['Doxygen-1.9.6', 'Cyrus SASL', 'Electric Fence']

    def test_blfs_dependencies_come_from_the_xref_title_not_the_link_text(self):
        markup = ('<div class="sect1"><h1 class="sect1">P-1.0</h1>'
                  '<p class="required">Required: <a class="xref" '
                  'href="../x.html" title="Zlib-1.2.13">these words</a></p></div>')
        entry = parse_html(markup)['P-1.0']
        assert entry[DbTypes.DEPS][DbTypes.REQUIRED] == ['Zlib-1.2.13']

    def test_xref_without_a_title_is_ignored(self):
        markup = ('<div class="sect1"><h1 class="sect1">P-1.0</h1>'
                  '<p class="required">Required: <a class="xref" '
                  'href="../x.html">Zlib-1.2.13</a></p></div>')
        entry = parse_html(markup)['P-1.0']
        assert entry[DbTypes.DEPS][DbTypes.REQUIRED] == []

    def test_extracts_build_commands_in_document_order(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert len(entry[DbTypes.COMMANDS]) == 2
        assert entry[DbTypes.COMMANDS][0].startswith('cd nspr &&')
        assert entry[DbTypes.COMMANDS][1] == 'make install'

    def test_command_newlines_and_entities_are_preserved(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert '&&\n' in entry[DbTypes.COMMANDS][0]
        assert '&amp;' not in entry[DbTypes.COMMANDS][0]

    def test_extracts_every_kernel_config_block(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert len(entry[DbTypes.KCONF]) == 2
        assert '[CONFIG_SND]' in entry[DbTypes.KCONF][0]
        assert '[CONFIG_EXT2_FS]' in entry[DbTypes.KCONF][1]

    def test_marks_the_page_package_as_blfs(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert entry[DbTypes.TYPE] == 'BLFS'

    def test_stored_name_matches_the_database_key(self):
        db = parse('standard_package.html')
        assert all(k == v[DbTypes.NAME] for k, v in db.items())

    def test_entry_has_the_full_schema(self):
        entry = parse('standard_package.html')['NSPR-4.35']
        assert set(entry) == {
            DbTypes.NAME, DbTypes.URL, DbTypes.DEPS, DbTypes.COMMANDS,
            DbTypes.HASHES, DbTypes.KCONF, DbTypes.TYPE,
        }


class TestExternalDependencies:
    def test_external_deps_become_their_own_records(self):
        db = parse('standard_package.html')
        assert db['Cyrus SASL'][DbTypes.TYPE] == 'external'
        assert db['Electric Fence'][DbTypes.TYPE] == 'external'

    def test_external_record_is_keyed_on_the_link_text(self):
        db = parse('standard_package.html')
        assert db['Cyrus SASL'][DbTypes.NAME] == 'Cyrus SASL'

    def test_external_record_stores_the_href_as_its_url(self):
        db = parse('standard_package.html')
        assert db['Cyrus SASL'][DbTypes.URL] == ['https://cyrusimap.org/sasl/']

    def test_external_record_has_a_null_hash_placeholder(self):
        db = parse('standard_package.html')
        assert db['Cyrus SASL'][DbTypes.HASHES] == [None]

    def test_external_record_has_no_deps_or_commands(self):
        entry = parse('standard_package.html')['Cyrus SASL']
        assert entry[DbTypes.COMMANDS] == []
        assert entry[DbTypes.KCONF] == []
        assert all(v == [] for v in entry[DbTypes.DEPS].values())

    def test_wrapped_anchor_text_is_trimmed(self):
        db = parse('wrapped_name_package.html')
        assert 'Cantarell fonts' in db
        entry = db['Setting up the Xorg Build Environment']
        assert entry[DbTypes.DEPS][DbTypes.OPTIONAL] == ['Cantarell fonts']

    def test_package_heading_is_trimmed_even_when_wrapped(self):
        db = parse('wrapped_name_package.html')
        assert 'Setting up the Xorg Build Environment' in db

    def test_ulink_inside_itemizedlist_is_a_download_not_an_external_package(self):
        db = parse('standard_package.html')
        assert 'https://archive.mozilla.org/pub/nspr/releases/v4.35/src/' \
               'nspr-4.35.tar.gz' not in db


class TestPackagesWithoutUrlsOrDeps:
    def test_page_without_an_itemizedlist_has_no_urls(self):
        entry = parse('no_urls_package.html')['Introduction to Xorg-7']
        assert entry[DbTypes.URL] == []

    def test_page_without_an_itemizedlist_has_no_hashes(self):
        entry = parse('no_urls_package.html')['Introduction to Xorg-7']
        assert entry[DbTypes.HASHES] == []

    def test_page_without_urls_still_records_deps_and_commands(self):
        entry = parse('no_urls_package.html')['Introduction to Xorg-7']
        assert entry[DbTypes.DEPS][DbTypes.REQUIRED] == ['util-macros-1.19.3']
        assert entry[DbTypes.COMMANDS] == ['export XORG_PREFIX="/usr"']

    def test_package_with_no_dependency_paragraphs(self):
        entry = parse('no_deps_package.html')['File::Which-1.27']
        assert entry[DbTypes.DEPS] == {
            DbTypes.REQUIRED: [], DbTypes.RECOMMENDED: [], DbTypes.OPTIONAL: [],
        }

    def test_package_with_no_dependencies_creates_no_external_records(self):
        db = parse('no_deps_package.html')
        assert list(db) == ['File::Which-1.27']

    def test_page_with_nothing_but_a_heading(self):
        db = parse_html('<div class="sect1"><h1 class="sect1">Bare-1.0</h1></div>')
        entry = db['Bare-1.0']
        assert entry[DbTypes.URL] == []
        assert entry[DbTypes.HASHES] == []
        assert entry[DbTypes.COMMANDS] == []
        assert entry[DbTypes.KCONF] == []

    def test_missing_heading_raises_rather_than_storing_a_bad_name(self):
        # A book heading change must fail loudly, not write a junk key.
        with pytest.raises(BookError, match='general/page.html'):
            parse_html('<div class="sect1"><p>no heading here</p></div>')


A_URL = 'Download (HTTP): <a class="ulink" href="https://a/p.tar.gz">a</a>'
B_URL = 'Download (HTTP): <a class="ulink" href="https://b/q.tar.gz">b</a>'
FTP_URL = 'Download (FTP): <a class="ulink" href="ftp://a/p.tgz">a</a>'


def package_page(*lists):
    """Builds a page whose package information holds the given download lists.

    Args:
        *lists (list): The items of each list, as HTML.

    Returns:
        str: The markup.
    """
    return ('<div class="sect1"><h1 class="sect1">P-1.0</h1><div class="package">'
            + ''.join('<div class="itemizedlist"><ul>'
                      + ''.join(f'<li><p>{item}</p></li>' for item in items)
                      + '</ul></div>' for items in lists)
            + '</div></div>')


class TestUrlAndHashPairing:
    def test_patch_url_is_kept_but_carries_no_hash(self):
        entry = parse('patched_package.html')['Apache-2.4.55']
        assert len(entry[DbTypes.URL]) == 2
        assert entry[DbTypes.HASHES][0] is not None
        assert entry[DbTypes.HASHES][1] is None

    def test_the_tarball_is_first_and_the_patch_second(self):
        entry = parse('patched_package.html')['Apache-2.4.55']
        assert entry[DbTypes.URL][0].endswith('.tar.bz2')
        assert entry[DbTypes.URL][1].endswith('.patch')

    def test_hashes_are_gathered_from_every_itemizedlist_on_the_page(self):
        entry = parse_html(package_page(
            [A_URL, 'Download MD5 sum: ' + 'a' * 32],
            [B_URL, 'Download MD5 sum: ' + 'b' * 32]))['P-1.0']
        assert entry[DbTypes.URL] == ['https://a/p.tar.gz', 'https://b/q.tar.gz']
        assert entry[DbTypes.HASHES] == ['a' * 32, 'b' * 32]

    def test_an_ftp_url_without_an_http_one_is_kept(self):
        # stunnel in BLFS 11.3 was only served over FTP.
        entry = parse_html(package_page(
            [FTP_URL, 'Download MD5 sum: ' + 'a' * 32, B_URL]))['P-1.0']
        assert entry[DbTypes.URL] == ['ftp://a/p.tgz', 'https://b/q.tar.gz']
        assert entry[DbTypes.HASHES] == ['a' * 32, None]

    def test_an_ftp_mirror_is_dropped_even_under_another_name(self):
        # UnZip in BLFS 11.3: unzip60.tar.gz over HTTP, unzip60.tgz over FTP.
        entry = parse_html(package_page(
            [A_URL, FTP_URL, 'Download MD5 sum: ' + 'a' * 32]))['P-1.0']
        assert entry[DbTypes.URL] == ['https://a/p.tar.gz']
        assert entry[DbTypes.HASHES] == ['a' * 32]

    def test_prose_explaining_no_md5_is_available_yields_no_hash(self):
        # install-tl-unx's book entry reads "not available, because the
        # upstream tarball is regenerated frequently" - no hex MD5 present.
        entry = parse('junk_hash_package.html')['install-tl-unx']
        assert entry[DbTypes.HASHES] == [None]

    @pytest.mark.parametrize('items', [
        [], ['Download MD5 sum:'], ['Download MD5 sum: see upstream'],
        ['Download MD5 sum: fix-me-please-editor-0cc7774186c'],
    ], ids=['no-paragraph', 'empty', 'prose', 'placeholder'])
    def test_a_download_without_a_usable_sum_has_none(self, items):
        entry = parse_html(package_page([A_URL] + items))['P-1.0']
        assert entry[DbTypes.URL] == ['https://a/p.tar.gz']
        assert entry[DbTypes.HASHES] == [None]

    def test_md5_is_extracted_even_amid_surrounding_prose(self):
        entry = parse_html(package_page(
            [A_URL, 'Download MD5 sum: ' + 'C' * 32 + ' (verified upstream)']))['P-1.0']
        assert entry[DbTypes.HASHES] == ['c' * 32]


class TestMultiModulePage:
    def test_each_module_becomes_its_own_package(self):
        db = parse('multi_module.html')
        assert [k for k, v in db.items() if v[DbTypes.TYPE] == 'BLFS'] == \
            ['Archive::Zip-1.68', 'File::Which-1.27']

    def test_the_page_level_h1_is_not_recorded(self):
        assert 'Perl Modules' not in parse('multi_module.html')

    def test_a_sect2_without_a_package_div_is_skipped(self):
        db = parse('multi_module.html')
        assert 'Notes on Perl Modules' not in db
        assert not any('must never be scraped' in c
                       for e in db.values() for c in e[DbTypes.COMMANDS])

    def test_module_urls_and_hashes_are_not_mixed_between_modules(self):
        db = parse('multi_module.html')
        assert db['Archive::Zip-1.68'][DbTypes.HASHES] == \
            ['a33993309322164867c99e04a4000ee3']
        assert db['File::Which-1.27'][DbTypes.HASHES] == \
            ['d5c9154262b93398f0750ec364207639']

    def test_module_dependencies_are_scoped_to_their_module(self):
        db = parse('multi_module.html')
        assert db['Archive::Zip-1.68'][DbTypes.DEPS][DbTypes.REQUIRED] == ['UnZip-6.0']
        assert db['File::Which-1.27'][DbTypes.DEPS][DbTypes.REQUIRED] == []

    def test_module_commands_are_scoped_to_their_module(self):
        db = parse('multi_module.html')
        assert db['Archive::Zip-1.68'][DbTypes.COMMANDS] == \
            ['perl Makefile.PL &&\nmake', 'make install']
        assert db['File::Which-1.27'][DbTypes.COMMANDS] == ['perl Makefile.PL']


class TestParseIndex:
    def index(self):
        return (FIXTURES / 'longindex.html').read_bytes()

    def test_lists_each_package_page_once_without_fragments(self):
        packages, _ = parse_index(self.index(), BASE)
        assert packages == [BASE + 'server/apache.html', BASE + 'general/nspr.html',
                            BASE + 'general/perl-modules.html']

    def test_pages_of_other_sections_exclude_the_package_pages(self):
        markup = self.index().replace(
            b'"server/apache.html">Apache-2.4.55</a><br /></span>\n          </li>\n'
            b'        </ul>\n      </div>',
            b'"general/hwdata.html">hwdata-0.398</a></span></li></ul></div>')
        _, others = parse_index(markup, BASE)
        assert others == [BASE + 'general/hwdata.html']

    def test_layout_whitespace_does_not_matter(self):
        markup = b''.join(line.strip() + b' ' for line in self.index().splitlines())
        assert len(parse_index(markup.replace(b'> <', b'><'), BASE)[0]) == 3

    @pytest.mark.parametrize('markup', [
        b'<h1>503 Service Unavailable</h1>',
        b'<h2><a id="package-index"></a>Packages</h2>',
        b'<h2><a id="package-index"></a>Packages</h2><ul></ul>',
    ])
    def test_a_missing_or_empty_package_section_is_an_error(self, markup):
        with pytest.raises(BookError, match='longindex.html'):
            parse_index(markup, BASE)


class Response:
    """Stands in for a requests.Response, exposing only what bootstrap() reads."""

    def __init__(self, content):
        self.content = content


class TestBootstrap:
    """Drives bootstrap() end to end with the network replaced."""

    @pytest.fixture
    def book(self, monkeypatch):
        """Serves the fixtures as a book; tests change the pages it holds."""
        pages = {
            BASE + url: (FIXTURES / name).read_bytes() for url, name in {
                'longindex.html': 'longindex.html',
                'general/nspr.html': 'standard_package.html',
                'server/apache.html': 'patched_package.html',
                'general/perl-modules.html': 'multi_module.html',
            }.items()}
        requested = []

        def fake_url_get(url, headers=None, timeout=30):
            requested.append(url)
            if url not in pages:
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError(url, response=response)
            return Response(pages[url])

        monkeypatch.setattr(bootstrapper, 'url_get', fake_url_get)
        pages['requested'] = requested
        return pages

    @pytest.fixture
    def db_path(self, tmp_path):
        return tmp_path / 'state' / 'lfs-deps-test'

    def test_fetches_every_indexed_page_once(self, book, db_path):
        bootstrapper.bootstrap(BASE, db_path)
        indexed = [BASE + 'general/nspr.html', BASE + 'general/perl-modules.html',
                   BASE + 'longindex.html', BASE + 'server/apache.html']
        requested = book['requested']
        assert set(indexed) <= set(requested)
        assert len(requested) == len(set(requested))
        assert not any('#' in url for url in requested)

    def test_standard_pages_modules_and_externals_are_written(self, book, db_path):
        bootstrapper.bootstrap(BASE, db_path)
        written = json.loads(db_path.read_text())
        assert {'NSPR-4.35', 'Apache-2.4.55', 'Archive::Zip-1.68',
                'File::Which-1.27', 'Cyrus SASL'} <= set(written)
        assert 'Perl Modules' not in written
        assert written['Apache-2.4.55'][DbTypes.URL][1].endswith('.patch')

    def test_packages_are_written_in_index_order(self, book, db_path):
        bootstrapper.bootstrap(BASE, db_path)
        written = json.loads(db_path.read_text())
        assert [k for k, v in written.items() if v[DbTypes.TYPE] == 'BLFS'] == \
            ['Apache-2.4.55', 'NSPR-4.35', 'Archive::Zip-1.68', 'File::Which-1.27']

    def test_writes_the_installed_database_by_default(self, book, monkeypatch, tmp_path):
        monkeypatch.setenv('BLFS_PM_STATE_DIR', str(tmp_path))
        bootstrapper.bootstrap(BASE)
        assert 'NSPR-4.35' in json.loads(bootstrapper.paths.db_path().read_text())

    def test_leaves_no_temporary_file_behind(self, book, db_path):
        bootstrapper.bootstrap(BASE, db_path)
        assert list(db_path.parent.iterdir()) == [db_path]

    def test_every_run_starts_from_an_empty_database(self, book, tmp_path):
        bootstrapper.bootstrap(BASE, tmp_path / 'first')
        book[BASE + 'general/nspr.html'] = book[BASE + 'general/nspr.html'].replace(
            b'NSPR-4.35', b'NSPR-4.37')
        bootstrapper.bootstrap(BASE, tmp_path / 'second')
        second = json.loads((tmp_path / 'second').read_text())
        assert 'NSPR-4.37' in second
        assert 'NSPR-4.35' not in second

    @pytest.mark.parametrize('break_book', [
        lambda book: book.pop(BASE + 'longindex.html'),
        lambda book: book.pop(BASE + 'server/apache.html'),
        lambda book: book.update({BASE + 'longindex.html': b'<h1>Moved</h1>'}),
        lambda book: book.update({BASE + 'server/apache.html': b'<h1>Moved</h1>'}),
    ], ids=['no-index', 'page-missing', 'index-changed', 'page-changed'])
    def test_a_failure_raises_and_keeps_the_previous_database(self, book, db_path,
                                                              break_book):
        db_path.parent.mkdir()
        db_path.write_text('previous')
        break_book(book)
        with pytest.raises((BookError, requests.HTTPError)):
            bootstrapper.bootstrap(BASE, db_path)
        assert db_path.read_text() == 'previous'
        assert list(db_path.parent.iterdir()) == [db_path]

    def test_an_interrupted_write_leaves_nothing_behind(self, book, db_path,
                                                        monkeypatch):
        def interrupted(database, file):
            file.write('{"NSPR-4.35": ')
            raise KeyboardInterrupt

        monkeypatch.setattr(bootstrapper.json, 'dump', interrupted)
        with pytest.raises(KeyboardInterrupt):
            bootstrapper.bootstrap(BASE, db_path)
        assert list(db_path.parent.iterdir()) == []

    def test_an_unwritable_target_is_reported_before_fetching(self, book, tmp_path):
        (tmp_path / 'file').write_text('')
        with pytest.raises(NotADirectoryError):
            bootstrapper.bootstrap(BASE, tmp_path / 'file' / 'db')
        assert book['requested'] == []
