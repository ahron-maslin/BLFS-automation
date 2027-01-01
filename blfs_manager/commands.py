import logging
import os
import platform
from contextlib import contextmanager
from dataclasses import dataclass, field
from shutil import rmtree
from urllib.parse import unquote, urlsplit

from termcolor import colored

from .define import DbTypes, EXCEPTIONS, EXTENSIONS
from . import paths
from .downloader import ChecksumError, Downloader
from .journal import BuildJournal
from .shell import BuildShell
from .utils import (
    BadArchiveError, LockHeldError, extract_archive, file_lock,
    load_installed_log, rlinput,
)

BUILD_LOCK_NAME = '.build.lock'
INSTALLED_LOCK_NAME = '.installed_log.lock'
DOWNLOAD_LOCK_NAME = '.download.lock'


class BuildFailed(Exception):
    """Raised when a package could not be built; the message says why."""


class BuildQuit(Exception):
    """Raised when the user asks to stop building."""


@dataclass
class SourceFile:
    """One file a package needs, and everywhere it can be fetched from.

    Attributes:
        filename (str): Name of the file in the source cache.
        mirrors (list): URLs serving the file.
        md5 (str): The MD5 sum recorded for the file, if any.

    """

    filename: str
    mirrors: list = field(default_factory=list)
    md5: str = None

    @property
    def is_patch(self):
        """bool: True for a patch, which the book lists without an MD5 sum."""
        return '.patch' in self.filename


class Commands(object):
    """Class to handle installation of BLFS packages.

    Args:
        database (dict): Dictionary containing information on BLFS packages.
        installed (list): List of installed BLFS packages.
        journal (BuildJournal): Build journal to record progress to.
        book (str): Edition of the book the database describes.

    Attributes:
        database (dict): Dictionary containing information on BLFS packages.
        installed (list): List of installed BLFS packages.
        journal (BuildJournal): Build journal progress is recorded to.
        book (str): Edition of the book the database describes, if known.

    """

    def __init__(self, database, installed, journal=None, book=None):
        """Initializes Commands with a database of BLFS packages and a list of installed packages.

        Args:
            database (dict): Dictionary containing information on BLFS packages.
            installed (list): List of installed BLFS packages.
            journal (BuildJournal, optional): Build journal to record progress
                to. Defaults to the one at the resolved state directory.
            book (str, optional): Edition of the book the database describes,
                e.g. '12.4' or '12.4-systemd'. Recorded with every build, so
                that --resume never mixes two editions.

        """
        self.database = database
        self.installed = installed
        self.book = book
        self.journal = journal if journal is not None else BuildJournal(paths.journal_path())

    def write_installed_log(self):
        """Adds the installed packages to the logfile.

        Packages another blfs-pm process recorded in the meantime are kept.
        """
        # Write-then-rename: a crash or power loss mid-write must not truncate
        # the record of what is already on the system.
        installed_path = paths.installed_log_path()
        tmp_path = f'{installed_path}.tmp'
        try:
            with file_lock(paths.state_dir() / INSTALLED_LOCK_NAME):
                recorded = load_installed_log()
                packages = list(dict.fromkeys([*recorded, *self.installed]))
                if packages == recorded:
                    return
                with open(tmp_path, 'w', encoding='utf-8') as install_file:
                    install_file.writelines(f'{pkg}\n' for pkg in packages)
                os.replace(tmp_path, installed_path)
        except OSError as exc:
            logging.error(colored(
                f'Could not write installed-package log ({exc}) - '
                f'run as root so progress can be recorded.', "red"))

    def cleanup(self, signum, frame):
        """Stops when the user interrupts blfs-pm with the keyboard (ctrl-c).

        Only the journal is written here. The build tree and the installed log
        are dealt with while SystemExit unwinds: by then the interrupted
        command is gone, and no lock this process holds can block it.

        Args:
            signum (int): The signal number.
            frame (object): The current stack frame.

        """
        logging.error(colored('Installation interrupted - exiting.', 'red'))
        if self.journal.abort_queue(reason='interrupted (SIGINT)') is not None:
            self._log_resume_hint()
        raise SystemExit(1)

    def check_pkg_status(self, pkg, kconf=False):
        """Checks the status of the given package and logs any relevant information.

        Args:
            pkg (str): The name of the package to check.
            kconf (bool): If True, logs kernel configuration information.

        """
        if pkg not in self.database:
            return
        if self.database[pkg][DbTypes.TYPE] != 'BLFS':
            urls = self.database[pkg][DbTypes.URL]
            where = f', you can download it at {urls[0]}' if urls else ''
            logging.info(f'"{pkg}" is not a BLFS package{where}')
        if kconf:
            if self.database[pkg][DbTypes.KCONF]:
                logging.info('This package requires some kernel configuration before installation.\n')
                for conf in self.database[pkg][DbTypes.KCONF]:
                    logging.info(f'{conf}\n')

    def search(self, pkg):
        """Searches for the given package in the database and logs any relevant information.

        Args:
            pkg (str): The name of the package to search for.

        """
        if len(pkg) < 3:
            logging.error(colored('The inputted value needs to be at least 3 characters.', 'red'))
            raise SystemExit(1)
        if pkg in self.database:
            logging.info(f'"{pkg}" package exists in database.')
            return

        matches = self.find_matches(pkg)
        if not matches:
            logging.error(colored(f'"{pkg}" package not found in database.', "red"))
            raise SystemExit(1)

        logging.info(colored(
            f'"{pkg}" package not found in database, but we found similar ones.\n', "blue"))
        for item in matches:
            logging.info(item)
        raise SystemExit(1)

    def find_matches(self, pkg):
        """Returns database entries whose name contains pkg, case-insensitively.

        Args:
            pkg (str): The substring to look for.

        Returns:
            list: Matching package names.

        """
        needle = pkg.lower()
        return [name for name in self.database if needle in name.lower()]

    def list_commands(self, pkg):
        """Lists the installation commands for a given BLFS package.

        Args:
            pkg (str): The name of the package to list commands for.

        Returns:
            list: A list of the installation commands for the given package.

        """
        self.search(pkg)
        self.check_pkg_status(pkg, kconf=True)

        return list(self.database[pkg][DbTypes.COMMANDS])

    def build_pkg(self, pkg, force=None, resume=False, rec=None, opt=None):
        """
        Installs a given BLFS package on the system, dependencies first.

        The queue stops at the first package that fails, because everything
        after it may depend on it. It can then be continued with resume.

        Args:
            pkg (str): The name of the package to install. Ignored when
                resume is True, since the journal already knows the target.
            force (bool, optional): Build the requested package even if it is
                already installed. Installed dependencies are still skipped.
            resume (bool): Continue the last interrupted build queue instead
                of resolving a new one.
            rec (bool, optional): Also build recommended dependencies of pkg.
            opt (bool, optional): Also build recommended and optional
                dependencies of pkg.

        Returns:
            None

        Raises:
            SystemExit: If the queue could not be built to the end.
        """
        if resume:
            state = self.journal.resume_state()
            if state is None:
                logging.info(colored(
                    'Nothing to resume - no interrupted build queue found.', "blue"))
                return
            self._check_resumable(state)
            target, pkg_queue = state.target, state.remaining
        else:
            target, pkg_queue = pkg, self.list_deps(pkg, rec, opt)

        with self._build_lock():
            if resume:
                logging.info(colored(
                    f'Resuming build of "{target}" - '
                    f'{len(pkg_queue)} package(s) remaining.', "green"))
                self.journal.resume_queue()
            else:
                self.journal.start_queue(
                    target, pkg_queue,
                    metadata={'book': self.book} if self.book else None)
            self._build_queue(pkg_queue, target if force else None)

    def _check_resumable(self, state):
        """Refuses to resume a queue that this database does not describe.

        Package names and versions differ between editions of the book, so the
        rest of the queue would be skipped as unknown or built from the wrong
        instructions.

        Args:
            state (ResumeState): The interrupted queue.

        Raises:
            SystemExit: If the queue belongs to another edition.

        """
        if state.book is not None and state.book != self.book:
            logging.error(colored(
                f'The interrupted build of "{state.target}" uses BLFS '
                f'{state.book}, but the selected book is '
                f'{f"BLFS {self.book}" if self.book else "an unknown edition"}. '
                f'Pass --book-version {state.book} to resume it, or start a new build.',
                "red"))
            raise SystemExit(1)
        if state.target not in self.database:
            logging.error(colored(
                f'The interrupted build of "{state.target}" cannot be resumed: '
                f'this edition of the book has no such package.', "red"))
            raise SystemExit(1)

    @contextmanager
    def _build_lock(self):
        """Keeps two builds from sharing source trees and the journal.

        Yields:
            None

        Raises:
            SystemExit: If another build is running.

        """
        try:
            with file_lock(paths.state_dir() / BUILD_LOCK_NAME, blocking=False):
                yield
        except LockHeldError:
            logging.error(colored(
                'Another blfs-pm build is already running.', "red"))
            raise SystemExit(1) from None

    def _build_queue(self, pkg_queue, forced):
        """Downloads and builds a resolved queue, and closes it in the journal.

        Args:
            pkg_queue (list): The packages to build, in order.
            forced (str): The package to build even if it is installed, or None.

        Raises:
            SystemExit: If a package failed or the user quit.

        """
        to_build = [pkg for pkg in pkg_queue
                    if self._skip_reason(pkg, pkg == forced) is None]
        self.download_deps(to_build)
        failed = False
        for pkg in to_build:
            missing = self._missing_sources(pkg)
            if missing:
                failed = True
                self.journal.fail_package(
                    pkg, reason=f'missing source files: {", ".join(missing)}')
                logging.error(colored(
                    f'"{pkg}" cannot be built without {", ".join(missing)}.', "red"))

        if failed:
            logging.error(colored(
                f'Nothing was built. If a download keeps failing, place the '
                f'file in {paths.sources_dir()} yourself.', "red"))
        else:
            try:
                failed = not all(
                    self.install_package(pkg, pkg == forced) for pkg in pkg_queue)
            except BuildQuit:
                logging.info(colored('Stopping at your request.', "blue"))
                self.journal.abort_queue(reason='stopped by the user')
                self._log_resume_hint()
                raise SystemExit(1) from None

        self.journal.complete_queue()
        if failed:
            self._log_resume_hint()
            raise SystemExit(1)

    @staticmethod
    def _log_resume_hint():
        """Tells the user how to continue an interrupted queue."""
        logging.info(colored(
            'Run blfs-pm --resume to continue this build.', "blue"))

    def _skip_reason(self, pkg, force):
        """Decides whether the queue should step over a package.

        Args:
            pkg (str): The package name.
            force (bool): Whether installed packages are built again.

        Returns:
            str: Why the package is not built, or None if it is.

        """
        if pkg in self.installed and not force:
            return 'already installed'
        if pkg in EXCEPTIONS:
            return 'book section - manual install'
        if pkg not in self.database:
            return 'not in the database - manual install'
        if self.database[pkg][DbTypes.TYPE] != 'BLFS':
            return 'not a BLFS package - manual install'
        if self._source_archive(pkg) is None:
            return 'no single source archive - manual install'
        if not self.database[pkg][DbTypes.COMMANDS]:
            return 'no build commands recorded - manual install'
        return None

    def install_package(self, pkg, force):
        """
        Installs a BLFS package on the system.

        Args:
            pkg (str): The name of the package to install.
            force (bool): A flag to force the installation even if the package is already installed.

        Returns:
            bool: False if the build failed, True if the package was installed
                or deliberately skipped.

        Raises:
            BuildQuit: If the user asked to stop.
        """
        reason = self._skip_reason(pkg, force)
        if reason is not None:
            logging.info(colored(f'Skipping "{pkg}": {reason}.', "blue"))
            if pkg not in self.installed:
                self.check_pkg_status(pkg)
                logging.info(colored(
                    'Packages that need it will not build until you have '
                    'installed it yourself by following the book.', "blue"))
            self.journal.skip_package(pkg, reason=reason)
            return True

        logging.info(colored(f'Installing {pkg}.\n', "green"))
        self.journal.start_package(pkg)
        try:
            source_tree = self._prepare_source(pkg)
        except (BadArchiveError, OSError) as exc:
            logging.error(colored(str(exc), "red"))
            self.journal.fail_package(pkg, reason='extraction failed')
            return False

        self.journal.record_extracted(pkg, source_tree)
        try:
            commands_run = self._run_install_commands(pkg, source_tree)
        except (BuildFailed, BuildQuit) as exc:
            logging.error(colored(
                f'"{pkg}" was not installed - leaving {source_tree} '
                f'in place so you can inspect it.', "red"))
            if isinstance(exc, BuildQuit):
                raise
            self.journal.fail_package(pkg, reason=str(exc))
            return False
        except BaseException:
            rmtree(source_tree, ignore_errors=True)
            raise

        rmtree(source_tree, ignore_errors=True)
        if not commands_run:
            logging.info(colored(
                f'No command was run for "{pkg}" - not recording it as '
                f'installed.', "blue"))
            self.journal.skip_package(pkg, reason='every command was declined')
            return True

        # Record regardless of --force: the package really is on the system
        # now, and dropping it would make the next run rebuild it.
        if pkg not in self.installed:
            self.installed.append(pkg)
        self.write_installed_log()
        logging.info(colored(f'Successfully installed {pkg}!', "green"))
        self.journal.complete_package(pkg)
        return True

    def _prepare_source(self, pkg):
        """Unpacks the source archive of a package.

        Args:
            pkg (str): The name of the package to build.

        Returns:
            pathlib.Path: The directory to build in.

        Raises:
            BadArchiveError: If the archive cannot be unpacked.
            OSError: If the source cache cannot be used.

        """
        sources = self._sources_dir()
        return extract_archive(sources / self._source_archive(pkg), sources)

    def _run_install_commands(self, pkg, source_tree):
        """Prompts for and runs each build command for pkg.

        Args:
            pkg (str): The name of the package being built.
            source_tree (pathlib.Path): The directory the commands start in.

        Returns:
            int: How many commands were run.

        Raises:
            BuildFailed: If a command failed.
            BuildQuit: If the user asked to stop.

        """
        self.check_pkg_status(pkg, kconf=True)
        commands_run = 0
        with BuildShell(source_tree) as shell:
            for command in self.database[pkg][DbTypes.COMMANDS]:
                answer = self._ask(command)
                if answer == 'n':
                    continue
                if answer == 'q':
                    raise BuildQuit
                if answer == 'm':
                    command = rlinput('Custom command to run: ', command)
                    if not command.strip():
                        continue

                status = shell.run(command)
                self.journal.record_command(pkg, command, status)
                if status != 0:
                    raise BuildFailed(f'command exited with status {status}')
                commands_run += 1
        return commands_run

    @staticmethod
    def _ask(command):
        """Asks what to do with a build command until the answer is clear.

        Args:
            command (str): The command to ask about.

        Returns:
            str: 'y', 'n', 'm' or 'q'.

        """
        while True:
            try:
                answer = input(
                    f'Should I run \n"{command}"\n <Y/n/m (modify)/q (quit)> ')
            except EOFError:
                return 'q'
            answer = answer.strip().lower()[:1] or 'y'
            if answer in 'ynmq':
                return answer
            logging.info(colored('Please answer y, n, m or q.', "yellow"))

    @staticmethod
    def _sources_dir():
        """Returns the source cache as an absolute path, creating it if needed.

        Returns:
            pathlib.Path: The source cache.

        """
        return paths.ensure_sources_dir().absolute()

    def download_deps(self, dlist):
        """Downloads all urls in dlist (can be all urls or just some dependencies).

        A file that cannot be downloaded does not stop the others.

        Args:
            dlist (list): A list of package dependencies to download.

        Returns:
            list: Names of the files that could not be downloaded.

        """
        sources = self._sources_dir()
        failed = []
        with Downloader() as fetcher:
            for pkg in dlist:
                if pkg not in self.database:
                    logging.warning(colored(
                        f'"{pkg}" is referenced as a dependency but is not in the '
                        f'database - install it manually.', "yellow"))
                    continue

                if pkg in EXCEPTIONS or (
                        self.database[pkg][DbTypes.TYPE] == 'BLFS'
                        and self._source_archive(pkg) is None):
                    logging.info(f'"{pkg}" package must be installed manually.')
                    continue

                self.check_pkg_status(pkg)
                for source in self._source_files(pkg):
                    error = self._fetch(fetcher, source, sources)
                    if error:
                        failed.append(source.filename)
                        logging.error(colored(
                            f'Failed to download {source.filename}: {error}', "red"))
        return failed

    @staticmethod
    def _fetch(fetcher, source, sources):
        """Downloads one file, unless another process just did.

        Args:
            fetcher (Downloader): The downloader to use.
            source (SourceFile): The file to fetch.
            sources (pathlib.Path): The source cache.

        Returns:
            str: Why the download failed, or None if the file is present.

        """
        # Two processes appending to one partial file would corrupt it.
        with file_lock(sources / DOWNLOAD_LOCK_NAME):
            try:
                result = fetcher.fetch(
                    source.mirrors, str(sources / source.filename), source.md5)
            except ChecksumError as exc:
                return str(exc)
        return None if result.ok else result.error

    def _source_files(self, pkg):
        """Lists the files a package needs, one entry per distinct file.

        The database stores a flat URL list mixing archives, patches, mirrors
        and the odd web page. URLs sharing a basename are mirrors of one file.
        Each URL has an entry in the list of MD5 sums, null where the book
        gives none. Older databases left those out, which made the list
        shorter: there the sums belong to the archives in order, because the
        book has none for patches.

        Args:
            pkg (str): The package whose URLs are being grouped.

        Returns:
            list: SourceFile objects, in book order.

        """
        urls = self.database[pkg][DbTypes.URL]
        hashes = self.database[pkg][DbTypes.HASHES]

        aligned = len(hashes) == len(urls)
        files = {}
        for index, url in enumerate(urls):
            filename = os.path.basename(unquote(urlsplit(url).path))
            if not self._is_source_file(pkg, filename):
                continue
            source = files.setdefault(filename, SourceFile(filename))
            source.mirrors.append(url)
            if aligned and source.md5 is None:
                source.md5 = hashes[index]

        if not aligned:
            hashed = (source for source in files.values() if not source.is_patch)
            for source, md5 in zip(hashed, hashes):
                source.md5 = md5
        return list(files.values())

    def _is_source_file(self, pkg, filename):
        """Tells files to download from links to web pages.

        Args:
            pkg (str): The package the link belongs to.
            filename (str): The last path component of the link.

        Returns:
            bool: True if the name looks like an archive or a patch, or the
                build commands use the file.

        """
        if filename in ('', '.', '..'):
            return False
        return ('.tar.' in filename
                or any(ext in filename for ext in EXTENSIONS)
                or self._is_used(pkg, filename))

    def _is_used(self, pkg, filename):
        """Reports whether the build commands of pkg refer to a cached file.

        Args:
            pkg (str): The package name.
            filename (str): The name of the file.

        Returns:
            bool: True if a command mentions ../filename.

        """
        return any(f'../{filename}' in command
                   for command in self.database[pkg][DbTypes.COMMANDS])

    def _source_archive(self, pkg):
        """Picks the archive a package is built from.

        The book always lists it first. Pages that start with a directory
        listing, or have no download at all, describe a collection of packages
        or a piece of configuration.

        Args:
            pkg (str): The package name.

        Returns:
            str: The first file, or the archive built for this machine where
                the book offers several. None if the page has no archive.

        """
        files = self._source_files(pkg)
        urls = self.database[pkg][DbTypes.URL]
        if not files or files[0].is_patch or files[0].mirrors[0] != urls[0]:
            return None
        machine = platform.machine()
        return next((source.filename for source in files
                     if machine and machine in source.filename),
                    files[0].filename)

    def _missing_sources(self, pkg):
        """Lists the files a package cannot be built without that are absent.

        Args:
            pkg (str): The package name.

        Returns:
            list: Names of missing files. Extras no command refers to, such as
                a documentation archive, are left out.

        """
        sources = self._sources_dir()
        archive = self._source_archive(pkg)
        return [source.filename for source in self._source_files(pkg)
                if not (sources / source.filename).is_file()
                and (source.filename == archive
                     or self._is_used(pkg, source.filename))]

    def list_deps(self, pkg, rec=None, opt=None):
        """Lists all dependencies (can be required, recommended, and/or optional).

        Args:
            pkg (str): The name of the package to list dependencies for.
            rec (bool): Whether to list recommended dependencies.
            opt (bool): Whether to list optional dependencies.

        Returns:
            A list of dependencies.

        Raises:
            None

        """
        if pkg not in self.database:
            self.search(pkg)
            return [pkg]

        order = []
        # None = unseen, False = on the current path, True = emitted
        state = {}
        # Each frame is (package, is_root, children_already_queued)
        stack = [(pkg, True, False)]

        while stack:
            node, is_root, expanded = stack.pop()

            if expanded:
                if not state.get(node):
                    state[node] = True
                    order.append(node)
                continue

            if state.get(node) is True:
                continue
            if state.get(node) is False:
                # Already on the path above us: a dependency cycle. BLFS
                # documents these as "install X, then rebuild it later"; we
                # break the edge and keep the first position we chose.
                continue

            state[node] = False
            stack.append((node, is_root, True))
            for dep in reversed(self._dep_edges(node, is_root, rec, opt)):
                if state.get(dep) is not True:
                    stack.append((dep, False, False))

        return order

    def _dep_edges(self, pkg, is_root, rec, opt):
        """Returns the dependencies of pkg that should be pulled into the build.

        Required dependencies always apply. Recommended and optional ones are
        only expanded for the package the user actually asked for -- pulling
        every optional dependency transitively would drag in most of the book.

        Args:
            pkg (str): The package whose edges are being resolved.
            is_root (bool): True if this is the package the user requested.
            rec (bool): Whether to include recommended dependencies.
            opt (bool): Whether to include optional dependencies.

        Returns:
            list: The dependency names to expand.

        """
        if pkg not in self.database:
            return []

        deps = self.database[pkg][DbTypes.DEPS]
        edges = list(deps[DbTypes.REQUIRED])
        if is_root and (rec or opt):
            edges.extend(deps[DbTypes.RECOMMENDED])
        if is_root and opt:
            edges.extend(deps[DbTypes.OPTIONAL])
        return edges
