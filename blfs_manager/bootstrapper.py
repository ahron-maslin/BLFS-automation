import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from multiprocessing.pool import ThreadPool
from urllib.parse import urldefrag, urljoin

import requests
from bs4 import BeautifulSoup as bs4
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from .define import DEFAULT_BASE_URL, HEADERS, DbTypes
from . import paths

INDEX_PAGE = 'longindex.html'

# linuxfromscratch.org is a small volunteer-run site.
MAX_CONNECTIONS = 5

DEP_CLASSES = (DbTypes.REQUIRED, DbTypes.RECOMMENDED, DbTypes.OPTIONAL)

HEADING_TAGS = ('h2', 'h3', 'h4', 'h5', 'h6')
# "Required Additional Downloads" introduces files, not dependencies.
DEP_HEADING_RE = re.compile(
    r'(required|recommended|optional)\b(?!.*\bdownload)', re.IGNORECASE)
MD5_RE = re.compile(r'\b[0-9a-fA-F]{32}\b')
HEREDOC_RE = re.compile(r'(?<!<)<<-?\s*["\'\\]?(\w+)')
KCONF_MENU = '--->'


class BookError(Exception):
    """Raised when a book page does not have the structure the parser needs."""


def _no_deps():
    """Returns an empty dependency mapping with every class present."""
    return {dep_class: [] for dep_class in DEP_CLASSES}


@dataclass
class DbEntry:
    """
    Represents a package's entry in the database.

    Attributes:
        name (str): The package name.
        url (list): A list of package URLs.
        deps (dict): A dictionary with three keys, "required", "recommended", and "optional". The value for each key is a list of the package dependencies.
        commands (list): A list of commands to run the package.
        hashes (list): The MD5 sum of the URL at the same index, or None where the book gives no sum.
        kconf (list): A list of kernel configuration options.
        pkg_type (str): The type of package, either "BLFS" or "external".
    """
    name: str
    url: list = field(default_factory=list)
    deps: dict = field(default_factory=_no_deps)
    commands: list = field(default_factory=list)
    hashes: list = field(default_factory=list)
    kconf: list = field(default_factory=list)
    pkg_type: str = 'BLFS'


@dataclass
class Page:
    """
    Represents what one book page contributes to the database.

    Attributes:
        packages (list): The DbEntry of every package the page documents.
        externals (list): The DbEntry of every non-BLFS dependency it mentions.
        links (dict): Maps the name of each BLFS dependency to the URL of the page it links to.
    """
    packages: list = field(default_factory=list)
    externals: list = field(default_factory=list)
    links: dict = field(default_factory=dict)


def url_get(url, headers=None, timeout=30):
    """
    Sends an HTTP GET request to the specified URL.

    Args:
        url (str): The URL to send the request to.
        headers (dict): A dictionary of headers to include in the request.
        timeout (int): The maximum amount of time to wait for a response.

    Returns:
        requests.Response: A response object containing the HTTP response.
    """
    session = requests.Session()

    retries = Retry(total=5,
                    backoff_factor=0.1,
                    status_forcelist=[500, 502, 503, 504])

    session.mount('http://', HTTPAdapter(max_retries=retries))
    session.mount('https://', HTTPAdapter(max_retries=retries))

    with session as s:
        response = s.get(url.rstrip(), headers=headers or HEADERS, timeout=timeout)
        response.raise_for_status()

    return response


def strip_text(string):
    """
    Collapses every run of whitespace, non-breaking spaces included.

    Args:
        string (str): The string to strip.

    Returns:
        str: The stripped string.
    """
    return ' '.join(string.split())


def _unique(items):
    """Returns the items without repeats, in their original order."""
    return list(dict.fromkeys(items))


def _collect_downloads(info):
    """
    Pairs every download URL on a page with its own MD5 sum.

    The sum is either in the same list item as the URL or in the next one that
    has a sum, and some files, patches above all, have none. An FTP URL listed
    between an HTTP URL and its sum is a mirror of the same file, sometimes
    under another name, and is dropped.

    Args:
        info (bs4.element.Tag): The element holding the package information.

    Returns:
        list: Lists of [url, MD5 sum or None].
    """
    downloads = []
    for listing in info.find_all('div', class_='itemizedlist', recursive=False):
        previous = None
        for item in listing.find_all('li'):
            links = item.find_all('a', href=True, class_='ulink')
            urls = [a['href'].strip() for a in links]
            if (previous and previous[1] is None
                    and not previous[0].startswith('ftp://')):
                urls = [url for url in urls if not url.startswith('ftp://')]
            found = [[url, None] for url in urls if url]
            downloads.extend(found)

            text = ' '.join(string for string in item.find_all(string=True)
                            if string.find_parent('a') is None)
            described = found or ([previous] if previous else [])
            for download, md5 in zip(described, MD5_RE.findall(text)):
                if download[1] is None:
                    download[1] = md5.lower()
            previous = found[-1] if found else previous
    return downloads


def _dependency_paragraphs(info):
    """
    Finds the paragraphs that list dependencies.

    The heading a reader sees decides the class, because the book's CSS classes
    sometimes contradict it. Paragraphs without a class only count when nothing
    else under the same heading has one; otherwise they are commentary.
    Paragraphs inside notes are skipped: they describe what to do after the
    installation.

    Args:
        info (bs4.element.Tag): The element holding the package information.

    Yields:
        tuple: The dependency class and the bs4.element.Tag of the paragraph.
    """
    groups = [(None, [])]
    for child in info.find_all(True, recursive=False):
        if child.name in HEADING_TAGS:
            match = DEP_HEADING_RE.match(strip_text(child.text))
            groups.append((match.group(1).lower() if match else None, []))
        elif child.name == 'p':
            classes = {c.lower() for c in child.get('class') or []}
            groups[-1][1].append((classes, child))

    for heading_class, paragraphs in groups:
        listed = []
        for classes, paragraph in paragraphs:
            own_class = next((c for c in DEP_CLASSES if c in classes), None)
            if own_class or 'runtime' in classes:
                listed.append((heading_class or own_class or DbTypes.RECOMMENDED,
                               paragraph))
        if not listed and heading_class:
            listed = [(heading_class, paragraph)
                      for classes, paragraph in paragraphs if not classes]
        yield from listed


def _collect_deps(info, page_url, page):
    """
    Collects dependencies, recording links and external packages on the page.

    Args:
        info (bs4.element.Tag): The element holding the package information.
        page_url (str): The URL of the page, used to resolve relative links.
        page (Page): The page to add the links and external packages to.

    Returns:
        dict: Lists of dependency names keyed by dependency class.
    """
    deps = _no_deps()
    for dep_class, paragraph in _dependency_paragraphs(info):
        names = deps[dep_class]
        for link in paragraph.find_all('a', title=True, href=True, class_='xref'):
            name = strip_text(link['title'])
            names.append(name)
            page.links[name] = urldefrag(urljoin(page_url, link['href'])).url

        for link in paragraph.find_all('a', href=True, class_='ulink'):
            name = strip_text(link.text)
            if not name or '://' in name:  # a reference, not a package
                continue
            names.append(name)
            page.externals.append(DbEntry(name, [urljoin(page_url, link['href'])],
                                          hashes=[None], pkg_type='external'))

    return {dep_class: _unique(names) for dep_class, names in deps.items()}


def _collect_commands(package, info):
    """
    Collects the commands that build, install and configure a package.

    Args:
        package (bs4.element.Tag): The element documenting the package.
        info (bs4.element.Tag): The package information inside it, whose commands only illustrate the prose.

    Returns:
        list: The commands in document order.
    """
    commands = []
    for block in package.find_all('pre'):
        parts = block.find_all('kbd', class_='command')
        if not parts or (info is not package and info in block.parents):
            continue

        # The text around a <kbd> is normally an explanation, but the book
        # also splits one command over two of them, or ends a here-document
        # outside of it.
        command = ''.join(part.text for part in parts)
        open_heredoc = any(not re.search(rf'^\s*{end}$', command, re.MULTILINE)
                           for end in HEREDOC_RE.findall(command))
        if open_heredoc:
            command = block.text

        if not command.lstrip().startswith('-'):  # options to add, not a command
            commands.append(command.strip('\n'))
    return commands


def _collect_kconf(package):
    """
    Collects the kernel configuration a package asks for.

    Args:
        package (bs4.element.Tag): The element documenting the package.

    Returns:
        list: The kernel configuration menus in document order.
    """
    return [block.text for block in package.find_all('pre', class_='screen')
            if KCONF_MENU in block.text
            or block.find_parent('div', class_='kernel')]


def _collect_package(package, heading, page_url, page):
    """
    Collects one package and adds it to the page.

    Args:
        package (bs4.element.Tag): The element documenting the package.
        heading (bs4.element.Tag): The heading carrying the package name.
        page_url (str): The URL of the page.
        page (Page): The page to add the package to.

    Returns:
        None
    """
    name = strip_text(heading.text)
    logging.debug('Parsing %s', name)

    info = package.find('div', class_='package') or package
    downloads = _collect_downloads(info)
    page.packages.append(DbEntry(
        name=name,
        url=[url for url, _ in downloads],
        deps=_collect_deps(info, page_url, page),
        commands=_collect_commands(package, info),
        hashes=[md5 for _, md5 in downloads],
        kconf=_collect_kconf(package)))


def parse_page(markup, page_url):
    """
    Parses one page of the book.

    Most pages document one package. The module pages document many, each in a
    section that has its own package information.

    Args:
        markup (bytes | str): The HTML. Pass bytes so the encoding the page declares is used.
        page_url (str): The URL of the page, used to resolve relative links.

    Returns:
        Page: The packages and links found.

    Raises:
        BookError: If a package has no heading to take its name from.
    """
    soup = bs4(markup, 'html.parser')
    page = Page()

    modules = [section for section in soup.find_all('div', class_='sect2')
               if section.find('div', class_='package')]
    if modules:
        sections = [(module, module.find('h2', class_='sect2'))
                    for module in modules]
    else:
        # Newer editions put the heading in front of the section.
        sections = [(soup.find('div', class_='sect1') or soup,
                     soup.find('h1', class_='sect1'))]

    for section, heading in sections:
        if heading is None or not strip_text(heading.text):
            raise BookError(f'{page_url}: no package heading found')
        _collect_package(section, heading, page_url, page)
    return page


def parse_index(markup, base_url):
    """
    Lists the pages the book's index refers to.

    Args:
        markup (bytes | str): The HTML of the index.
        base_url (str): The URL of the book.

    Returns:
        tuple: The URLs of the indexed packages, and the URLs found only in
            other sections of the index, such as programs and libraries.

    Raises:
        BookError: If the package section is missing or empty.
    """
    soup = bs4(markup, 'html.parser')
    anchor = soup.find('a', id='package-index')
    listing = anchor.find_parent(HEADING_TAGS).find_next_sibling() if anchor else None

    def pages(element):
        return _unique(urljoin(base_url, a['href'])
                       for a in element.select('.indexref a[href]')
                       if '#' not in a['href'])

    packages = pages(listing) if listing else []
    if not packages:
        raise BookError(f'{base_url}{INDEX_PAGE}: no package index found')
    return packages, [url for url in pages(soup) if url not in set(packages)]


def _fetch_pages(urls):
    """
    Downloads and parses pages in parallel.

    Args:
        urls (list): The URLs of the pages.

    Returns:
        dict: Maps each URL to its Page, in the order given.
    """
    with ThreadPool(MAX_CONNECTIONS) as pool:
        return {url: parse_page(response.content, url)
                for url, response in zip(urls, pool.imap(url_get, urls))}


def _fetch_unlisted(url):
    """
    Downloads a page that may or may not document a package.

    Args:
        url (str): The URL of the page.

    Returns:
        Page: The page, or None if it has no package with a download.
    """
    try:
        markup = url_get(url).content
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
        logging.warning('The book links to a missing page: %s', url)
        return None
    if not bs4(markup, 'html.parser').find('div', class_='package'):
        return None
    page = parse_page(markup, url)
    return page if any(package.url for package in page.packages) else None


def _add_unlisted_packages(pages, candidates, base_url):
    """
    Adds packages the book documents but leaves out of its package index.

    Args:
        pages (dict): Maps page URLs to Page; packages found are added to it.
        candidates (list): The URLs of other pages to look at.
        base_url (str): The URL of the book, used to skip links leaving it.

    Returns:
        None
    """
    seen = set(pages)
    new_pages = list(pages.values())
    with ThreadPool(MAX_CONNECTIONS) as pool:
        while True:
            linked = [url for page in new_pages for url in page.links.values()
                      if url.startswith(base_url)]
            urls = [url for url in _unique(candidates + linked) if url not in seen]
            if not urls:
                return
            seen.update(urls)
            found = {url: page for url, page in
                     zip(urls, pool.imap(_fetch_unlisted, urls)) if page}
            pages.update(found)
            candidates, new_pages = [], list(found.values())


def _resolve_deps(package, links, pages, database):
    """
    Points dependencies on a section of a package's page at that package.

    Dependencies are named after the title of their link, which for a link to
    "DejaVu fonts" is a section of the page of "TTF and OTF fonts".

    Args:
        package (DbEntry): The package to update.
        links (dict): Maps dependency names to the page they link to.
        pages (dict): Maps page URLs to Page.
        database (dict): The database, holding every known name.

    Returns:
        None
    """
    def resolve(name):
        target = pages.get(links.get(name))
        if name in database or target is None or len(target.packages) != 1:
            return name
        return target.packages[0].name

    for dep_class, names in package.deps.items():
        package.deps[dep_class] = [name for name in _unique(map(resolve, names))
                                   if name != package.name]


def build_database(pages):
    """
    Merges parsed pages into one database.

    Args:
        pages (dict): Maps page URLs to Page.

    Returns:
        dict: Maps package names to DbEntry. A book package always wins over an
            external one of the same name, and the first page wins otherwise.
    """
    database = {}
    for url, page in pages.items():
        for package in page.packages:
            if package.name in database:
                logging.warning('%s documents %s again - ignored', url, package.name)
            database.setdefault(package.name, package)

    for page in pages.values():
        for external in page.externals:
            database.setdefault(external.name, external)

    for page in pages.values():
        for package in page.packages:
            _resolve_deps(package, page.links, pages, database)
    return database


def write_database(database, db_path):
    """
    Writes the database, replacing an existing one only once it is complete.

    Args:
        database (dict): Maps package names to DbEntry.
        db_path (pathlib.Path | str): The file to write.

    Returns:
        None
    """
    tmp_path = f'{db_path}.tmp'
    try:
        with open(tmp_path, 'w') as file:
            json.dump({name: asdict(entry) for name, entry in database.items()}, file)
        os.replace(tmp_path, db_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def bootstrap(base_url=DEFAULT_BASE_URL, db_path=None):
    """
    Scrapes one edition of the book into a package database.

    Args:
        base_url (str): The URL of the book, trailing slash included.
        db_path (pathlib.Path | str | None): The file to write. Defaults to the installed database.

    Returns:
        None

    Raises:
        BookError: If the book is not structured as expected.
        requests.RequestException: If a page cannot be downloaded.
        OSError: If the database cannot be written.
    """
    db_path = paths.db_path() if db_path is None else db_path
    paths.ensure_writable(os.path.dirname(os.path.abspath(db_path)))

    logging.info('Collecting base URLs....')
    index = url_get(urljoin(base_url, INDEX_PAGE)).content
    listed, others = parse_index(index, base_url)

    logging.info('Downloading %d package pages....', len(listed))
    pages = _fetch_pages(listed)
    _add_unlisted_packages(pages, others, base_url)

    write_database(build_database(pages), db_path)
    logging.info('Database successfully downloaded!')
