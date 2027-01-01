"""Regression tests for book markup the scraper used to misread.

Every snippet is an excerpt of a real BLFS page, shortened and named in the
test. They run through ``bootstrap()`` and check the JSON it writes, because
that file is what the rest of the package relies on. Nothing here touches the
network.
"""

import json

import pytest
import requests

from blfs_manager import bootstrapper

BASE = 'https://book.invalid/view/12.4/'


class Response:
    """Stands in for a requests.Response served without a charset header."""

    def __init__(self, markup):
        self.content = markup.encode('utf-8')
        self.text = self.content.decode('iso-8859-1')


def index(*hrefs, others=()):
    """Builds a longindex.html page.

    Args:
        *hrefs (str): Links of the package section.
        others (tuple): Links of the section after it.

    Returns:
        str: The markup.
    """
    def items(links):
        return '\n'.join(
            f'<li><strong class="item">x:</strong> <span class="indexref">'
            f'<a href="{href}">x</a><br /></span></li>' for href in links)

    return ('<h2><a id="package-index" name="package-index"></a>Packages</h2>\n'
            f'<ul>{items(hrefs)}</ul>\n'
            '<h2><a id="library-index" name="library-index"></a>Libraries</h2>\n'
            f'<ul>{items(others)}</ul>')


def page(name, info='', body=''):
    """Builds a package page with the layout BLFS 12.4 and later use.

    Args:
        name (str): The page heading.
        info (str): Markup of the package information.
        body (str): Markup following it.

    Returns:
        str: The markup.
    """
    return ('<?xml version="1.0" encoding="utf-8" standalone="no"?>\n'
            '<html><head><meta http-equiv="Content-Type" content='
            '"application/xhtml+xml; charset=utf-8" /></head><body>\n'
            f'<h1 class="sect1"><a id="p" name="p"></a>{name}</h1>\n'
            '<div class="sect1" lang="en"><div class="package" lang="en">'
            f'<h2 class="sect2">Introduction to {name}</h2>{info}</div>\n'
            f'{body}</div></body></html>')


def downloads(*items):
    """Builds the list of downloads on a package page."""
    return ('<div class="itemizedlist"><ul class="compact">'
            + ''.join(f'<li class="listitem"><p>{item}</p></li>' for item in items)
            + '</ul></div>')


def link(url):
    """Builds an external link whose text is its URL."""
    return f'<a class="ulink" href="{url}">{url}</a>'


def xref(href, title):
    """Builds a cross-reference to another page of the book."""
    return f'<a class="xref" href="{href}" title="{title}">{title}</a>'


@pytest.fixture
def scrape(monkeypatch, tmp_path):
    """Returns a function that scrapes a book made of the given pages."""
    def run(pages, listed=None, others=()):
        pages = {BASE + href: markup for href, markup in pages.items()}
        listed = listed or [url[len(BASE):] for url in pages]
        pages[BASE + 'longindex.html'] = index(*listed, others=others)

        def fake_url_get(url, headers=None, timeout=30):
            if url not in pages:
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError(url, response=response)
            return Response(pages[url])

        monkeypatch.setattr(bootstrapper, 'url_get', fake_url_get)
        monkeypatch.setenv('BLFS_PM_STATE_DIR', str(tmp_path))
        bootstrapper.bootstrap(BASE)
        return json.loads(bootstrapper.paths.db_path().read_text())

    return run


class TestDownloads:
    def sums(self, entry):
        return dict(zip(entry['url'], entry['hashes'], strict=True))

    def test_a_patch_between_two_archives_does_not_take_a_sum(self, scrape):
        # lua.html: the patch got the sum of the test suite, so the download
        # of a required patch was rejected as corrupt.
        db = scrape({'lua.html': page('Lua-5.4.8', downloads(
            'Download (HTTP): ' + link('https://www.lua.org/ftp/lua-5.4.8.tar.gz'),
            'Download MD5 sum: 81cf5265b8634967d8a7480d238168ce',
            'Download size: 364 KB') + '<h3>Additional Downloads</h3>' + downloads(
            'Required patch: ' + link('https://lfs.invalid/lua-shared_library-1.patch'),
            'Optional Test Suite Download (HTTP): '
            + link('https://www.lua.org/tests/lua-5.4.8-tests.tar.gz'),
            'Optional Test Suite Download MD5 sum: eafc6cebee86ce2e931b2c2f335de18e'))})
        assert self.sums(db['Lua-5.4.8']) == {
            'https://www.lua.org/ftp/lua-5.4.8.tar.gz':
                '81cf5265b8634967d8a7480d238168ce',
            'https://lfs.invalid/lua-shared_library-1.patch': None,
            'https://www.lua.org/tests/lua-5.4.8-tests.tar.gz':
                'eafc6cebee86ce2e931b2c2f335de18e',
        }

    def test_ftp_mirrors_of_several_files_do_not_shift_the_sums(self, scrape):
        # texlive.html in BLFS 11.3.
        db = scrape({'texlive.html': page('texlive-20220321-source', downloads(
            'Download (HTTP): ' + link('https://utah.invalid/texlive/source.tar.xz'),
            'Download (FTP): ' + link('ftp://tug.org/texlive/source.tar.xz'),
            'Download MD5 sum: 4f05bbd93004175275f50215a4c51608') + downloads(
            'Download (HTTP): ' + link('https://utah.invalid/texlive/texmf.tar.xz'),
            'Download (FTP): ' + link('ftp://tug.org/texlive/texmf.tar.xz'),
            'Download MD5 sum: 9806803f703b6ce4d9845c46806a7a08'))})
        assert self.sums(db['texlive-20220321-source']) == {
            'https://utah.invalid/texlive/source.tar.xz':
                '4f05bbd93004175275f50215a4c51608',
            'https://utah.invalid/texlive/texmf.tar.xz':
                '9806803f703b6ce4d9845c46806a7a08',
        }

    def test_sums_written_next_to_the_link_are_found(self, scrape):
        # fop.html puts the sum behind the link, cracklib.html in front of it.
        db = scrape({'fop.html': page('fop-2.8', downloads(
            'Download (HTTP): ' + link('https://a.invalid/fop-2.8-src.tar.gz'),
            'Download MD5 sum: 610bfd7797755d744b2c4f61422478cf',
            'PDFBox: ' + link('https://a.invalid/pdfbox-2.0.27.jar')
            + ' ddd46402b1692eed9e5c73b4a94c45d8 2.7 MB',
            'Recommended word list (size: 6.7 MB; md5sum: '
            '94e9963e4786294f7fb0f2efd7618551): '
            + link('https://a.invalid/words.bz2')))})
        assert self.sums(db['fop-2.8']) == {
            'https://a.invalid/fop-2.8-src.tar.gz': '610bfd7797755d744b2c4f61422478cf',
            'https://a.invalid/pdfbox-2.0.27.jar': 'ddd46402b1692eed9e5c73b4a94c45d8',
            'https://a.invalid/words.bz2': '94e9963e4786294f7fb0f2efd7618551',
        }

    def test_links_outside_the_package_information_are_not_downloads(self, scrape):
        # nss.html explains its test suite, openldap.html links to manuals.
        db = scrape({'nss.html': page(
            'NSS-3.115',
            downloads('Download (HTTP): ' + link('https://a.invalid/nss.tar.gz')),
            '<div class="installation"><div class="admon note">' + downloads(
                'See <a class="ulink" href="../../lfs/view/network.html">LFS</a>')
            + '</div></div>')})
        assert db['NSS-3.115']['url'] == ['https://a.invalid/nss.tar.gz']

    def test_an_empty_link_is_not_a_download(self, scrape):
        # docbook-dsssl.html in BLFS 12.4.
        db = scrape({'dsssl.html': page('docbook-dsssl-1.79', downloads(
            'Download (HTTP): ' + link('https://a.invalid/dsssl-1.79.tar.bz2'),
            'Download (FTP): <a class="ulink" href=""></a>',
            'Download MD5 sum: bc192d23266b9a664ca0aba4a7794c7c'))})
        assert self.sums(db['docbook-dsssl-1.79']) == {
            'https://a.invalid/dsssl-1.79.tar.bz2': 'bc192d23266b9a664ca0aba4a7794c7c'}


class TestCommands:
    def commands(self, scrape, body, info=''):
        db = scrape({'p.html': page('P-1.0', info, body)})
        return db['P-1.0']['commands']

    def test_a_here_document_closed_outside_the_kbd_is_complete(self, scrape):
        # bluez.html: the truncated command emptied the configuration file.
        assert self.commands(scrape, (
            '<pre class="root"><kbd class=\n"command">cat &gt; /etc/uart.conf '
            '&lt;&lt; "EOF"</kbd>\n<code class="literal"># Start uart.conf\n'
            '# End of uart.conf</code>\nEOF</pre>')) == [
            'cat > /etc/uart.conf << "EOF"\n# Start uart.conf\n'
            '# End of uart.conf\nEOF']

    def test_an_explanation_behind_the_command_is_left_out(self, scrape):
        # frameworks6.html
        assert self.commands(scrape, (
            '<pre class="userinput"><kbd class="command">wget -r $url</kbd>\n'
            '<code class="literal">\nThe options used here are:\n'
            '  -r    recurse</code></pre>')) == ['wget -r $url']

    def test_one_command_split_over_several_kbds_is_joined(self, scrape):
        # dbus.html in BLFS 12.4.
        assert self.commands(scrape, (
            '<pre class="userinput"><kbd class="command">meson setup '
            '--prefix=/usr \\</kbd><kbd class="command">\n'
            '      -D systemd=disabled \\</kbd><kbd class="command">\n'
            '      .. &amp;&amp;\nninja</kbd></pre>')) == [
            'meson setup --prefix=/usr \\\n      -D systemd=disabled \\\n'
            '      .. &&\nninja']

    def test_examples_in_the_introduction_are_not_build_steps(self, scrape):
        # icu.html in BLFS 12.4.
        assert self.commands(
            scrape,
            '<pre class="root"><kbd class="command">make install</kbd></pre>',
            info='<div class="admon warning"><pre class="userinput"><kbd class='
                 '"command">ldd &lt;application or library&gt; </kbd></pre></div>',
        ) == ['make install']

    def test_options_to_add_to_another_command_are_not_a_command(self, scrape):
        # lvm2.html
        assert self.commands(scrape, (
            '<pre class="userinput"><kbd class="command">     '
            '--with-thin-check=    \\\n     --with-thin-dump=</kbd></pre>'
            '<pre class="userinput"><kbd class="command">make</kbd></pre>')) == ['make']


class TestKernelConfiguration:
    def test_reads_the_markup_used_since_12_0(self, scrape):
        # bridge-utils.html: the menu has no <code class="literal"> any more.
        menu = ('[*] Networking support ---&gt;     [NET]\n'
                '  &lt;<span class="blue">*</span>/M&gt; 802.1d Ethernet Bridging [BRIDGE]')
        db = scrape({'p.html': page('bridge-utils-1.7.1', body=(
            f'<div class="kernel"><pre class="screen">{menu}</pre></div>'))})
        assert db['bridge-utils-1.7.1']['kconf'] == [
            '[*] Networking support --->     [NET]\n'
            '  <*/M> 802.1d Ethernet Bridging [BRIDGE]']

    def test_reads_a_menu_outside_the_kernel_section(self, scrape):
        # libusb.html
        db = scrape({'p.html': page('libusb-1.0.26', body=(
            '<div class="configuration"><pre class="screen"><code class="literal">'
            'Device Drivers ---&gt;\n  [*] USB support</code></pre></div>'))})
        assert db['libusb-1.0.26']['kconf'] == ['Device Drivers --->\n  [*] USB support']

    def test_program_output_is_not_kernel_configuration(self, scrape):
        db = scrape({'p.html': page('P-1.0', body=(
            '<div class="configuration"><pre class="screen">hello</pre></div>'))})
        assert db['P-1.0']['kconf'] == []


class TestDependencies:
    def deps(self, scrape, info):
        return scrape({'p.html': page('P-1.0', info)})['P-1.0']['deps']

    def test_class_names_are_matched_regardless_of_case(self, scrape):
        # qca.html
        deps = self.deps(scrape, '<h4>Optional</h4><p class="Optional">'
                         + xref('g.html', 'GnuPG-2.4.8') + '</p>')
        assert deps['optional'] == ['GnuPG-2.4.8']

    def test_a_paragraph_without_a_class_is_read_by_its_heading(self, scrape):
        # mlt.html
        deps = self.deps(scrape, (
            '<h3>MLT Dependencies</h3><h4>\n  Required\n</h4><p>'
            + xref('qt6.html', 'Qt-6.9.2') + '</p><h4>Optional</h4><p>'
            + xref('fftw.html', 'fftw-3.3.10') + '</p>'))
        assert deps['required'] == ['Qt-6.9.2']
        assert deps['optional'] == ['fftw-3.3.10']

    def test_commentary_below_a_list_is_not_a_dependency(self, scrape):
        # php.html
        deps = self.deps(scrape, (
            '<h4>Optional Libraries</h4><p class="optional">'
            + xref('s.html', 'SQLite-3.50.4') + '</p><p>PHP also supports '
            '<a class="ulink" href="https://oracle.invalid/">Oracle</a>.</p>'))
        assert deps['optional'] == ['SQLite-3.50.4']

    def test_additional_downloads_are_not_dependencies(self, scrape):
        # texlive.html
        deps = self.deps(scrape, (
            '<h4>Required Additional Downloads</h4><p>Go to '
            '<a class="ulink" href="https://ctan.invalid/">CTAN</a>.</p>'))
        assert deps['required'] == []

    def test_the_heading_decides_when_the_class_contradicts_it(self, scrape):
        # exempi.html
        deps = self.deps(scrape, '<h4>Optional</h4><p class="required">'
                         + xref('v.html', 'Valgrind-3.25.1') + '</p>')
        assert deps == {'required': [], 'recommended': [],
                        'optional': ['Valgrind-3.25.1']}

    def test_runtime_dependencies_are_read(self, scrape):
        # alsa-lib.html in BLFS 12.4.
        deps = self.deps(scrape, '<h4>Recommended (Runtime)</h4><p class="runtime">'
                         + xref('e.html', 'elogind-255.17') + '</p>')
        assert deps['recommended'] == ['elogind-255.17']

    def test_packages_to_reinstall_afterwards_are_not_dependencies(self, scrape):
        # linux-pam.html: Shadow needs Linux-PAM, not the other way round.
        deps = self.deps(scrape, (
            '<div class="admon note"><h3>Note</h3><p class="required">'
            + xref('s.html', 'Shadow-4.18.0') + ' must be reinstalled and '
            'reconfigured after installing Linux PAM.</p></div>'))
        assert deps['required'] == []

    def test_a_package_does_not_depend_on_itself(self, scrape):
        # freetype2.html: "first, install FreeType without HarfBuzz, ..."
        deps = self.deps(scrape, '<p class="recommended">'
                         + xref('h.html', 'HarfBuzz-7.0.0') + ' (first, install '
                         + xref('p.html', 'P-1.0') + ' without it)</p>')
        assert deps['recommended'] == ['HarfBuzz-7.0.0']

    def test_a_dependency_is_listed_once(self, scrape):
        # notification-daemon.html
        gtk = xref('gtk3.html', 'GTK-3.24.50')
        deps = self.deps(scrape, f'<p class="required">{gtk}, {gtk}</p>')
        assert deps['required'] == ['GTK-3.24.50']

    def test_a_link_to_a_section_resolves_to_the_package_of_the_page(self, scrape):
        db = scrape({
            'xterm.html': page('xterm-401', '<p class="required">'
                               + xref('fonts.html#dejavu-fonts', 'DejaVu fonts')
                               + '</p>'),
            'fonts.html': page('TTF and OTF fonts'),
        })
        assert db['xterm-401']['deps']['required'] == ['TTF and OTF fonts']

    def test_a_link_to_a_chapter_keeps_its_title(self, scrape):
        deps = self.deps(scrape, '<p class="required">' + xref(
            'x/installing.html', 'Chapter\xa024.\xa0Graphical Environments') + '</p>')
        assert deps['required'] == ['Chapter 24. Graphical Environments']


class TestExternalPackages:
    def external(self, text, url):
        return f'<p class="optional"><a class="ulink" href="{url}">{text}</a></p>'

    def test_wrapped_link_text_is_trimmed(self, scrape):
        db = scrape({'p.html': page('P-1.0', self.external(
            '\n          Electric\n          Fence', 'https://ef.invalid/'))})
        assert 'Electric Fence' in db
        assert db['P-1.0']['deps']['optional'] == ['Electric Fence']

    def test_a_book_package_is_not_replaced_by_an_external_one(self, scrape):
        db = scrape({
            'lz4.html': page('lz4', downloads(
                'Download (HTTP): ' + link('https://a.invalid/lz4.tar.gz'))),
            'p.html': page('P-1.0', self.external('lz4', 'https://lz4.invalid/')),
        })
        assert db['lz4']['pkg_type'] == 'BLFS'
        assert db['lz4']['url'] == ['https://a.invalid/lz4.tar.gz']

    def test_the_first_page_in_the_index_wins(self, scrape):
        db = scrape({
            'a.html': page('A-1.0', self.external('Shared', 'https://one.invalid/')),
            'b.html': page('B-1.0', self.external('Shared', 'https://two.invalid/')),
        })
        assert db['Shared']['url'] == ['https://one.invalid/']

    def test_a_relative_link_is_made_absolute(self, scrape):
        db = scrape({'general/p.html': page('P-1.0', self.external(
            'text editor', '../postlfs/editors.html'))})
        assert db['text editor']['url'] == [BASE + 'postlfs/editors.html']

    def test_a_bare_url_is_a_reference_and_not_a_package(self, scrape):
        # imagemagick.html
        url = 'https://imagemagick.invalid/formats.php'
        db = scrape({'p.html': page('P-1.0', self.external(url, url))})
        assert list(db) == ['P-1.0']


class TestPages:
    # frameworks6.html: no <div class="package">, several <div class="sect2">.
    FRAMEWORKS = (
        '<h1 class="sect1"><a id="kf6" name="kf6"></a>Building KDE\n'
        '      Frameworks 6.17.0 (KF6)\n    </h1><div class="sect1" lang="en">'
        '<h3>Package Information</h3>'
        + downloads('Download (HTTP): ' + link('https://kde.invalid/frameworks/6.17'),
                    'Download MD5 sum: See Below')
        + '<h4>Required</h4><p class="required">'
        + xref('general/wget.html', 'Wget-1.25.0') + '</p>'
        '<div class="sect2"><h2 class="sect2">Downloading KDE Frameworks</h2>'
        '<pre class="userinput"><kbd class="command">wget -r $url</kbd></pre></div>'
        '<div class="sect2"><h2 class="sect2">Setting Package Order</h2>'
        '<div class="itemizedlist"><ul><li><p>See '
        '<a class="ulink" href="https://note.invalid/">this</a></p></li></ul></div></div>'
        '<div class="installation"><pre class="userinput"><kbd class="command">'
        'bash -e</kbd></pre></div></div>')

    def test_sections_without_packages_do_not_hide_the_page(self, scrape):
        db = scrape({'kde/frameworks6.html': self.FRAMEWORKS})
        entry = db['Building KDE Frameworks 6.17.0 (KF6)']
        assert entry['url'] == ['https://kde.invalid/frameworks/6.17']
        assert entry['hashes'] == [None]
        assert entry['deps']['required'] == ['Wget-1.25.0']
        assert entry['commands'] == ['wget -r $url', 'bash -e']

    def test_a_page_with_a_single_module_is_read_as_a_module(self, scrape):
        db = scrape({'m.html': (
            '<h1 class="sect1">Modules</h1><div class="sect1"><div class="sect2">'
            '<h2 class="sect2">Only::Module-1.0</h2><div class="package">'
            + downloads('Download (HTTP): ' + link('https://a.invalid/m.tar.gz'))
            + '</div></div></div>')})
        assert list(db) == ['Only::Module-1.0']

    def test_the_declared_encoding_is_used(self, scrape):
        # The server sends no charset, for which requests assumes Latin-1.
        db = scrape({'p.html': page('P-1.0', body=(
            '<pre class="root"><kbd class="command">echo \u201cé\u201d</kbd></pre>'))})
        assert db['P-1.0']['commands'] == ['echo \u201cé\u201d']


class TestUnlistedPackages:
    HWDATA = page('hwdata-0.398', downloads(
        'Download (HTTP): ' + link('https://a.invalid/hwdata-0.398.tar.gz')))

    def test_a_package_indexed_under_another_section_is_included(self, scrape):
        # kirigami-addons.html is only listed among the libraries.
        db = scrape({'a.html': page('A-1.0'), 'general/hwdata.html': self.HWDATA},
                    listed=['a.html'], others=['a.html', 'general/hwdata.html'])
        assert 'hwdata-0.398' in db

    def test_a_package_only_reached_through_a_dependency_is_included(self, scrape):
        # qt5-alternate.html in BLFS 12.0 is not in the index at all.
        db = scrape({
            'a.html': page('A-1.0', '<p class="required">'
                           + xref('b.html', 'B-1.0') + '</p>'),
            'b.html': page('B-1.0', downloads('Download (HTTP): '
                                              + link('https://a.invalid/b.tar.gz'))
                           + '<p class="required">'
                           + xref('general/hwdata.html', 'hwdata-0.398') + '</p>'),
            'general/hwdata.html': self.HWDATA,
        }, listed=['a.html'])
        assert {'A-1.0', 'B-1.0', 'hwdata-0.398'} == set(db)

    @pytest.mark.parametrize('markup', [
        '<h1 class="chapter">24. Graphical Environments</h1>',
        # firmware.html and gitserver.html
        '<h1 class="sect1">About Firmware</h1><div class="sect1">'
        + downloads(link('https://a.invalid/microcode.tar.gz')) + '</div>',
        page('Running a Git Server', '<p>Prose</p>'),
    ], ids=['chapter', 'no-package', 'no-download'])
    def test_other_pages_are_left_out(self, scrape, markup):
        db = scrape({'a.html': page('A-1.0'), 'other.html': markup},
                    listed=['a.html'], others=['other.html'])
        assert list(db) == ['A-1.0']

    def test_a_dead_link_to_a_dependency_is_tolerated(self, scrape):
        db = scrape({'a.html': page('A-1.0', '<p class="required">'
                                    + xref('gone.html', 'Gone-1.0') + '</p>')})
        assert db['A-1.0']['deps']['required'] == ['Gone-1.0']
