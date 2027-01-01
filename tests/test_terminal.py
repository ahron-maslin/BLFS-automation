"""Builds in a separate process on a real terminal, the way a user does.

Everything else calls Commands in the test process; these tests cover what
only shows up with a terminal: prompts through readline, Ctrl+C reaching both
blfs-pm and the running command, and the exit status.
"""

import fcntl
import json
import os
import pty
import readline
import select
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from blfs_manager import paths
from tests.conftest import entry
from tests.test_build import add_source

ROOT = Path(__file__).resolve().parent.parent

# What blfspm.main() does for --build and --resume, with a given database.
DRIVER = '''
import json, logging, signal, sys
from blfs_manager.commands import Commands
from blfs_manager.utils import load_installed_log

logging.basicConfig(level=logging.INFO, format='%(message)s')
with open(sys.argv[1]) as handle:
    action = Commands(json.load(handle), load_installed_log())
signal.signal(signal.SIGINT, action.cleanup)
try:
    action.build_pkg('pkg-1.0', resume=sys.argv[2] == 'resume')
finally:
    action.write_installed_log()
'''


def take_terminal():
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


@pytest.fixture
def terminal(tmp_path):
    """Starts a build with a pseudo-terminal as its standard input and output."""
    started = []

    def start(mode):
        controller, child = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, '-c', DRIVER, str(tmp_path / 'db.json'), mode],
            stdin=child, stdout=child, stderr=child, cwd=ROOT,
            # CI sets no TERM, and readline then scrolls the prompt off a line.
            env={**os.environ, 'TERM': 'xterm'},
            start_new_session=True, preexec_fn=take_terminal)
        os.close(child)
        started.append((process, controller))
        return process, controller

    yield start
    for process, controller in started:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(controller)


def read_until(controller, text, nudge=b''):
    """Reads output until text appears, sending nudge whenever it goes quiet."""
    seen = ''
    deadline = time.monotonic() + 60
    while text not in seen:
        if time.monotonic() > deadline:
            pytest.fail(f'{text!r} did not appear in time in:\n{seen}')
        os.write(controller, nudge)
        if not select.select([controller], [], [], 2)[0]:
            continue
        try:
            data = os.read(controller, 4096)
        except OSError:
            data = b''
        nudge = b'' if data else nudge
        if not data:
            pytest.fail(f'{text!r} never appeared in:\n{seen}')
        seen += data.decode(errors='replace')
    return seen


def write_database(tmp_path, commands):
    """Writes a database with a single package that runs commands."""
    paths.ensure_state_dir()
    source = add_source(paths.ensure_sources_dir(), 'pkg-1.0')
    (tmp_path / 'db.json').write_text(json.dumps({
        'pkg-1.0': entry('pkg-1.0', urls=[source], commands=commands)}))


@pytest.mark.parametrize('moment', ['prompt', 'command'])
def test_ctrl_c_then_resume(terminal, tmp_path, moment):
    write_database(tmp_path, [
        'true', f'[ -e {tmp_path}/again ] || {{ echo ready; sleep 30; }}'])
    process, controller = terminal('build')
    read_until(controller, 'q (quit)>')
    if moment == 'command':
        os.write(controller, b'y\n')
        read_until(controller, 'q (quit)>')
        os.write(controller, b'y\n')
        read_until(controller, '\nready')
    # Python misses a signal that lands just before readline starts waiting,
    # so a single Ctrl+C sent the instant the prompt appears is not enough.
    read_until(controller, '--resume', nudge=b'\x03')
    assert process.wait(timeout=10) == 1
    assert not (paths.sources_dir() / 'pkg-1.0').exists()

    (tmp_path / 'again').touch()
    process, controller = terminal('resume')
    for _ in range(2):
        read_until(controller, 'q (quit)>')
        os.write(controller, b'\n')
    read_until(controller, 'Successfully installed pkg-1.0')
    assert process.wait(timeout=10) == 0
    assert paths.installed_log_path().read_text() == 'pkg-1.0\n'


@pytest.mark.skipif('libedit' in (readline.__doc__ or ''),
                    reason='libedit cannot prefill the input line')
def test_a_multi_line_command_can_be_modified(terminal, tmp_path):
    write_database(tmp_path, [
        f'echo one > {tmp_path}/out &&\necho two >> {tmp_path}/out'])
    process, controller = terminal('build')
    read_until(controller, 'q (quit)>')
    os.write(controller, b'm\n')
    read_until(controller, 'Custom command to run')
    os.write(controller, f' && echo three >> {tmp_path}/out\n'.encode())
    read_until(controller, 'Successfully installed')
    assert process.wait(timeout=10) == 0
    assert (tmp_path / 'out').read_text() == 'one\ntwo\nthree\n'
