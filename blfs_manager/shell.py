"""Runs build commands as if they were typed into one shell.

The book is written for a reader who types every instruction into the same
terminal, so a `cd`, an `export` or a function definition has to reach the
commands that follow. blfs-pm prompts between commands and runs each in a
process of its own, so the shell state is saved when a command ends and
restored before the next one starts.

Where a package is a collection of smaller ones the book says to run `bash -e`,
then a loop, then `exit`, so that the loop stops at the first error without
closing the reader's terminal. Run literally, the first of these would sit and
wait for input; BuildShell tracks the nested shell itself instead.
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile

from termcolor import colored


class BuildShell:
    """A bash session whose state outlives each command it runs.

    Variables, functions, the umask and the working directory carry over from
    one successful command to the next. Nothing leaks into this process or
    into another BuildShell.

    Args:
        directory (str | pathlib.Path): Where the first command starts.

    Attributes:
        directory (str): Where the next command will start.

    """

    def __init__(self, directory):
        self.directory = str(directory)
        self._scratch = tempfile.mkdtemp(prefix='blfs-pm-shell-')
        self._state = os.path.join(self._scratch, 'state')
        self._cwd = os.path.join(self._scratch, 'cwd')
        # (directory, saved state or None) of each shell `bash -e` was run in
        self._outer = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def close(self):
        """Discards the saved state.

        Returns:
            None

        """
        shutil.rmtree(self._scratch, ignore_errors=True)

    def run(self, command):
        """Runs one command in the saved state.

        Args:
            command (str): The command, as written in the book.

        Returns:
            int: The exit status of the command. 0 means success.

        """
        logging.info(colored(f'Running {command}', 'green'))
        if re.fullmatch(r'\s*bash\s+-e\s*', command):
            self._enter_subshell()
            return 0
        if command.strip() == 'exit':
            self._leave_subshell()
            return 0

        # The saved state includes the exported variables. Inheriting them from
        # this process as well would undo an `unset`.
        env = ({'PATH': os.environ.get('PATH', os.defpath)}
               if os.path.exists(self._state) else None)
        try:
            status = subprocess.call(
                ['bash', '-c', self._script(command)],
                cwd=self.directory, env=env)
        except OSError as exc:
            logging.error(colored(f'Could not run the command: {exc}', 'red'))
            return 127

        if status != 0:
            logging.error(colored(
                f'Command failed with exit status {status}: {command}', 'red'))
            return status

        self._adopt_state()
        return 0

    def _enter_subshell(self):
        """Starts a nested shell that stops a command at its first error.

        Returns:
            None

        """
        state = None
        if os.path.exists(self._state):
            state = f'{self._state}.{len(self._outer)}'
            shutil.copyfile(self._state, state)
        self._outer.append((self.directory, state))

    def _leave_subshell(self):
        """Returns to the shell the current nested one was started from.

        Returns:
            None

        """
        if not self._outer:
            return
        self.directory, state = self._outer.pop()
        if state is not None:
            os.replace(state, self._state)
        elif os.path.exists(self._state):
            os.remove(self._state)

    def _script(self, command):
        """Wraps a command so that it starts in, and saves, the shell state.

        Args:
            command (str): The command to wrap.

        Returns:
            str: A bash script.

        """
        state, new_state, new_cwd = (
            shlex.quote(path) for path in
            (self._state, f'{self._state}.new', f'{self._cwd}.new'))
        save = (f'set +e; {{ declare -p; declare -f; declare -F; umask -p; }} > {new_state}; '
                f'pwd > {new_cwd}')
        # Restoring complains about bash's own read-only variables. An EXIT
        # trap still saves the state when the command calls `exit`, and `eval`
        # keeps a syntax error in the command from taking the wrapper with it.
        return (f'if [ -e {state} ]; then . {state}; hash -r; fi >/dev/null 2>&1\n'
                f'trap {shlex.quote(save)} EXIT\n'
                f'{"set -e" if self._outer else ""}\n'
                f'eval {shlex.quote(command)}\n')

    def _adopt_state(self):
        """Makes the state saved by the last command the current one.

        A command that replaced the shell (`exec`) saves none, in which case
        the previous state stays in effect.

        Returns:
            None

        """
        try:
            with open(f'{self._cwd}.new', 'rb') as handle:
                directory = os.fsdecode(handle.read().removesuffix(b'\n'))
            os.replace(f'{self._state}.new', self._state)
            os.remove(f'{self._cwd}.new')
        except FileNotFoundError:
            return
        self.directory = directory
