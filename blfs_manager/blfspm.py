import argparse
import signal
import logging

from .utils import load_db, load_installed_log, print_commands, print_deps
from .commands import Commands
from . import paths
from .book import DEFAULT_BOOK, UnknownBookError, resolve
from blfs_manager import __VERSION__, __PKGNAME__


def main():
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    logging.info(f'{__PKGNAME__} {__VERSION__}')

    # Fail fast on an unwritable state/cache directory rather than after
    # scraping ~1600 book pages, and migrate any pre-1.1 state in-place.
    paths.preflight()

    parser = argparse.ArgumentParser(
        description='A simple package that lists, downloads, and installs any valid BLFS package along with any dependencies.\n', 
        prog='blfs-pm')
    parser.add_argument('-a', '--all', help='Downloads ALL BLFS packages - uses a lot of time and space.\n', action='store_true')
    parser.add_argument(
        '-b', '--build', help='Install a given package on the LFS system with all of it\'s dependencies.\n', metavar='PACKAGE', default=False)
    parser.add_argument('-c', '--commands',
                        help='List installation (without installing) commands for a given package.\n', metavar='PACKAGE', default=False)
    parser.add_argument('-d', '--download',
                        help='Downloads a given BLFS package with all of its dependencies.\n', metavar='PACKAGE')
    parser.add_argument(
        '-f', '--force', help='Build the given package even if it is already installed. Installed dependencies are not rebuilt.\n', action='store_true')
    parser.add_argument(
        '-l', '--list', help='Lists all of the dependencies for a given BLFS package in order of installation.\n', metavar='PACKAGE', default=False)
    parser.add_argument('-o', '--optional',
                        help='List, download or build optional dependencies too.\n', action='store_true')
    parser.add_argument('-r', '--recommended',
                        help='List, download or build recommended dependencies too.\n', action='store_true')
    parser.add_argument('-s', '--search', help='Search for a given package. (Case insensitive)\n', metavar='PACKAGE')
    parser.add_argument('--book-version', metavar='VERSION',
                        help='BLFS edition to use, e.g. 12.4, 12.4-systemd or svn. Defaults to the one '
                             f'matching /etc/lfs-release, or {DEFAULT_BOOK} if that is missing.\n')
    parser.add_argument('--systemd', help='Use the systemd edition of the book.\n', action='store_true')
    parser.add_argument('--refresh-book', action='store_true',
                        help='Download the package database of this edition again.\n')
    parser.add_argument('--resume', help='Resume the last interrupted build queue.\n', action='store_true')
    parser.add_argument('--history', help='Show recent build history and exit.\n', action='store_true')
    parser.add_argument('-V', '--version', action='version',
                        version=f'{__PKGNAME__} {__VERSION__}')
    args = parser.parse_args()

    try:
        book = resolve(args.book_version, args.systemd)
    except UnknownBookError as exc:
        parser.error(str(exc))

    needs_db = any((args.all, args.build, args.commands, args.download,
                    args.list, args.search, args.resume, args.refresh_book))
    if not needs_db and not args.history:
        parser.print_help()
        return

    db = {}
    if needs_db:
        logging.info(f'Using the BLFS {book.name} book')
        db = load_db(book, refresh=args.refresh_book)
    installed = load_installed_log()

    action = Commands(db, installed, book=book.name)
    signal.signal(signal.SIGINT, action.cleanup)

    failed = []
    try:
        if args.history:
            action.journal.print_history()
        elif args.resume:
            action.build_pkg(None, args.force, resume=True)
        elif args.download:
            failed = action.download_deps(action.list_deps(
                args.download, args.recommended, args.optional))
        elif args.list:
            print_deps(action.list_deps(args.list, args.recommended, args.optional))
        elif args.commands:
            print_commands(action.list_commands(args.commands), args.commands)
        elif args.all:
            failed = action.download_deps(list(db))
        elif args.build:
            action.build_pkg(args.build, args.force,
                             rec=args.recommended, opt=args.optional)
        elif args.search:
            action.search(args.search)
    finally:
        # Persist progress even when a build aborts partway through.
        action.write_installed_log()

    if failed:
        raise SystemExit(1)
