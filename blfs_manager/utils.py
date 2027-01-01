import contextlib
import fcntl
import readline
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
import json
import logging
from pathlib import Path

import requests
from termcolor import colored

from .bootstrapper import BookError, bootstrap
from . import paths


class BadArchiveError(Exception):
    """Raised when a source archive is unsafe, damaged or not an archive."""


class LockHeldError(Exception):
    """Raised when another process holds a lock this one will not wait for."""


def load_db(book, refresh=False):
    """
    Load the package database of one book edition.

    Seeds it from the copy shipped in the wheel when there is one, and scrapes
    the online book otherwise.

    Args:
        book (Book): The edition to load.
        refresh (bool): Scrape the online book again even if a database for
            this edition already exists.

    Returns:
        dict: The database, mapping package name to entry.

    Raises:
        SystemExit: If the book has to be scraped and cannot be.
    """
    db_path = paths.ensure_db(book, seed=not refresh)
    if refresh or not db_path.exists():
        logging.info('Downloading the BLFS %s database from %s '
                     '(this takes a few minutes)', book.name, book.url)
        paths.ensure_writable(db_path.parent)
        try:
            bootstrap(book.url, db_path)
        except (requests.RequestException, BookError) as exc:
            response = getattr(exc, 'response', None)
            if response is not None and response.status_code == 404:
                raise SystemExit(
                    f'BLFS {book.name} is not published at {book.url} - '
                    f'choose another edition with --book-version.') from exc
            raise SystemExit(
                f'Could not download the BLFS {book.name} book: {exc}') from exc
    with open(db_path, 'r') as database:
        return json.load(database)


def load_installed_log():
    """
    Load the list of installed packages.

    Returns:
        list: A list containing the names of installed packages.
    """
    try:
        with open(paths.installed_log_path(), 'r', encoding='utf-8') as i:
            installed = [line.rstrip() for line in i if line.strip()]
    except FileNotFoundError:
        installed = []
    return installed


def rlinput(prompt, prefill=''):
    """
    Readline input with pre-filled text.

    Parameters:
        prompt (str): The input prompt.
        prefill (str): The text to pre-fill the input field.

    Returns:
        str: The user input string.
    """
    readline.set_startup_hook(lambda: readline.insert_text(prefill))
    try:
        return input(prompt)
    finally:
        readline.set_startup_hook()


@contextlib.contextmanager
def file_lock(path, blocking=True):
    """
    Hold an exclusive lock shared with every other blfs-pm process.

    The kernel drops the lock when the process ends, however it ends, so a
    crash never leaves one behind.

    Parameters:
        path (pathlib.Path): The lock file. Created if missing, never removed.
        blocking (bool): Wait for another holder instead of raising.

    Yields:
        None
    Raises:
        LockHeldError: If blocking is False and another process holds the lock.
        OSError: If the lock file cannot be created.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if not blocking:
                raise LockHeldError(f'{path} is locked') from exc
            logging.info('Waiting for another blfs-pm process to finish.')
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def is_within_directory(directory, target):
    """
    Check if a target path is within a specified directory.

    Parameters:
        directory (str): The directory path.
        target (str): The target path.

    Returns:
        bool: True if the target is within the directory, False otherwise.
    """
    # os.path.commonprefix() is a *string* operation: it happily reports that
    # "/src/foo-evil" lives inside "/src/foo". Compare resolved path components.
    abs_directory = os.path.realpath(directory)
    abs_target = os.path.realpath(target)
    return os.path.commonpath([abs_directory, abs_target]) == abs_directory


def _checked_members(tar, path, members):
    """
    Yield tar members one at a time, refusing any that could escape path.

    Extraction pulls from this generator, so each member is checked against the
    links the members before it really created.

    Parameters:
        tar (tarfile.TarFile): The TarFile object.
        path (str): The destination directory path.
        members (list): The TarInfo objects to extract, or None for all.

    Yields:
        tarfile.TarInfo: The next member that is safe to extract.
    Raises:
        BadArchiveError: If a member points outside path or is a device node.
    """
    for member in tar if members is None else members:
        member_path = os.path.join(path, member.name)
        if not is_within_directory(path, member_path):
            raise BadArchiveError(
                f'Attempted Path Traversal in Tar File: {member.name}')
        if member.isdev():
            raise BadArchiveError(
                f'Refusing to create the special file {member.name}')
        # A symlink/hardlink whose target escapes the extraction root lets a
        # later member be written outside it. Symlink targets are relative to
        # the link, hard link targets to the root of the archive.
        if member.issym() or member.islnk():
            base = os.path.dirname(member_path) if member.issym() else path
            if not is_within_directory(path, os.path.join(base, member.linkname)):
                raise BadArchiveError(
                    f'Attempted Link Traversal in Tar File: '
                    f'{member.name} -> {member.linkname}')
        yield member


def safe_extract(tar, path=".", members=None, *, numeric_owner=False):
    """
    Safely extract files from a tar archive.

    Parameters:
        tar (tarfile.TarFile): The TarFile object.
        path (str): The destination directory path.
        members (list): A list of TarInfo objects to extract.
        numeric_owner (bool): A flag indicating whether to use numeric owner values or not.

    Returns:
        None
    Raises:
        BadArchiveError: If there is an attempted path traversal in the TarFile.
    """
    # Extraction filters arrived in Python 3.11.4; BLFS 11.3 ships 3.11.2.
    kwargs = {'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}
    tar.extractall(path, _checked_members(tar, path, members),
                   numeric_owner=numeric_owner, **kwargs)


def _unpack(archive, tree):
    """
    Extract a tar or zip archive into an existing directory.

    Parameters:
        archive (pathlib.Path): The archive.
        tree (pathlib.Path): The destination directory.

    Returns:
        None
    Raises:
        BadArchiveError: If the archive is unsafe or of an unknown type.
    """
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive, 'r') as tar:
            safe_extract(tar, str(tree))
    elif zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive, 'r') as handle:
            for info in handle.infolist():
                extracted = handle.extract(info, tree)
                # zipfile drops the permissions `./configure` depends on.
                if not info.is_dir() and (info.external_attr >> 16) & stat.S_IXUSR:
                    os.chmod(extracted, 0o755)
    else:
        raise BadArchiveError('neither a tar nor a zip archive')


def extract_archive(archive, into):
    """
    Unpack a source archive into a directory of its own.

    An archive holding a single top-level directory unpacks to that directory;
    anything else unpacks to a directory named after the archive. A tree left
    there by an earlier attempt is replaced, and nothing else in `into` is
    touched, however the archive is laid out.

    Parameters:
        archive (pathlib.Path): The tar or zip archive.
        into (pathlib.Path): The directory the source tree is created in.

    Returns:
        pathlib.Path: The source tree.
    Raises:
        BadArchiveError: If the archive cannot be unpacked.
    """
    archive, into = Path(archive), Path(into)
    staging = Path(tempfile.mkdtemp(prefix='.extract-', dir=into))
    try:
        # A damaged archive surfaces as any of a dozen exception types from
        # tarfile, zipfile, zlib, bz2 and lzma.
        try:
            _unpack(archive, staging)
            entries = list(staging.iterdir())
            if not entries:
                raise BadArchiveError('the archive is empty')
            if len(entries) == 1 and entries[0].is_dir() \
                    and not entries[0].is_symlink():
                source, name = entries[0], entries[0].name
            else:
                staging.chmod(0o755)
                source = staging
                name = re.sub(r'\.(tar(\.\w+)?|t\w*z\w*|zip)$', '', archive.name)
                if name == archive.name:
                    name += '-src'
            tree = into / name
            if tree.exists():
                logging.info(f'Replacing the source tree left at {tree}.')
                shutil.rmtree(tree)
            source.rename(tree)
        except Exception as exc:
            raise BadArchiveError(
                f'Could not extract {archive.name}: {exc}') from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return tree


def print_deps(pkg_list):
    """
    Print a list of packages to install in order.

    Parameters:
        pkg_list (list): A list of package names.

    Returns:
        None
    """
    logging.info(colored("Install packages in this order:\n", "green"))
    for pkg in pkg_list:
        logging.info(colored(pkg, attrs=['bold']))

def print_commands(cmd_list, pkg):
    """
    Print a list of commands for a package.

    Parameters:
        cmd_list (list): A list of command strings.
        pkg (str): The package name.

    Returns:
        None
    """
    logging.info(colored(f'Listing commands for {pkg}\n', "green"))
    for i, command in enumerate(cmd_list):
        logging.info(f'Command {i+1}:')
        logging.info(colored(command, attrs=['bold']))
        print()
