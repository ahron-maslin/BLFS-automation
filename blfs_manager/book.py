"""Selection of the BLFS book edition to work from.

Package versions, dependencies and build commands all change between editions,
so the database has to match the LFS release the system was built from. Every
edition gets its own database file, named after :attr:`Book.name`.
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

BOOK_ROOT_URL = 'https://www.linuxfromscratch.org/blfs/view/'
DEFAULT_BOOK = '11.3'
DEVELOPMENT = 'svn'
SYSTEMD_SUFFIX = '-systemd'
DB_PREFIX = 'lfs-deps-'

# BLFS stopped publishing a SysV release with 13.0.
FIRST_SYSTEMD_ONLY_RELEASE = (13, 0)

# LFS has the builder record the release here, e.g. "12.4-systemd".
LFS_RELEASE_PATH = Path('/etc/lfs-release')

_VERSION_RE = re.compile(r'\d+\.\d+')
_DEVELOPMENT_RELEASE_RE = re.compile(r'r\d+\.\d+-\d+')


class UnknownBookError(ValueError):
    """Raised when a string does not name a BLFS book edition."""


@dataclass(frozen=True)
class Book:
    """
    One edition of the BLFS book.

    Attributes:
        version (str): A release such as ``12.4``, or ``svn`` for the
            development book.
        systemd (bool): True for the systemd edition, False for SysV.
    """
    version: str
    systemd: bool = False

    @classmethod
    def parse(cls, text, systemd=False):
        """
        Parse an edition name.

        Args:
            text (str): A name such as ``12.4``, ``12.4-systemd`` or ``svn``.
            systemd (bool): Select the systemd edition even when the name
                does not say so.

        Returns:
            Book: The edition.

        Raises:
            UnknownBookError: If text does not name an edition.
        """
        name = text.strip()
        version = name.removesuffix(SYSTEMD_SUFFIX)
        systemd = systemd or version != name

        if version != DEVELOPMENT:
            if not _VERSION_RE.fullmatch(version):
                raise UnknownBookError(
                    f'{name!r} is not a BLFS edition - use a release such as '
                    f'12.4 or 12.4-systemd, or svn for the development book')
            release = tuple(int(part) for part in version.split('.'))
            systemd = systemd or release >= FIRST_SYSTEMD_ONLY_RELEASE
        return cls(version, systemd)

    @property
    def name(self):
        """str: The canonical edition name, e.g. ``12.4-systemd``."""
        return self.version + (SYSTEMD_SUFFIX if self.systemd else '')

    @property
    def url(self):
        """str: Base URL of the online book, with a trailing slash."""
        if self.version == DEVELOPMENT and self.systemd:
            return f'{BOOK_ROOT_URL}systemd/'
        return f'{BOOK_ROOT_URL}{self.name}/'

    @property
    def db_filename(self):
        """str: Name of the database file holding this edition."""
        return f'{DB_PREFIX}{self.name}'


def detect(systemd=False):
    """
    Identify the edition matching the running LFS system.

    Args:
        systemd (bool): Select the systemd edition regardless of what the
            release file says.

    Returns:
        Book | None: The edition, or None when this is not an LFS system or
            its release is not recognised.
    """
    try:
        release = LFS_RELEASE_PATH.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        logging.warning('Could not read %s: %s', LFS_RELEASE_PATH, exc)
        return None

    version = release.removesuffix(SYSTEMD_SUFFIX)
    if _DEVELOPMENT_RELEASE_RE.fullmatch(version):
        release = release.replace(version, DEVELOPMENT, 1)
    try:
        return Book.parse(release, systemd)
    except UnknownBookError:
        logging.warning(
            'Unrecognised LFS release %r in %s - pass --book-version to '
            'choose the BLFS edition.', release, LFS_RELEASE_PATH)
        return None


def resolve(requested=None, systemd=False):
    """
    Choose the edition to use.

    Args:
        requested (str | None): Edition named by the user, which always wins.
        systemd (bool): Whether the user asked for the systemd edition.

    Returns:
        Book: The requested edition, else the one matching the running LFS
            system, else :data:`DEFAULT_BOOK`.

    Raises:
        UnknownBookError: If requested does not name an edition.
    """
    if requested is not None:
        return Book.parse(requested, systemd)
    return detect(systemd) or Book.parse(DEFAULT_BOOK, systemd)
