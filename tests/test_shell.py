"""Tests for carrying shell state between separately run build commands."""

import os

import pytest

from blfs_manager.shell import BuildShell


@pytest.fixture
def shell(tmp_path):
    with BuildShell(tmp_path) as session:
        yield session


def output(shell, tmp_path, command):
    assert shell.run(f'{{ {command}\n}} > {tmp_path}/output') == 0
    return (tmp_path / 'output').read_text()


def test_reports_success_and_failure(shell):
    assert shell.run('true') == 0
    assert shell.run('exit 3') == 3
    assert shell.run('if then') != 0


def test_starts_in_the_given_directory(shell, tmp_path):
    assert output(shell, tmp_path, 'pwd') == f'{tmp_path}\n'


def test_cd_carries_over(shell, tmp_path):
    assert shell.run('mkdir build && cd build') == 0
    assert shell.directory == str(tmp_path / 'build')
    assert output(shell, tmp_path, 'pwd') == f'{tmp_path}/build\n'


def test_cd_carries_over_an_explicit_exit(shell, tmp_path):
    assert shell.run('mkdir build; cd build; exit 0') == 0
    assert shell.directory == str(tmp_path / 'build')


def test_a_failed_command_changes_nothing(shell, tmp_path):
    assert shell.run('mkdir build; cd build; VALUE=x; false') == 1
    assert shell.directory == str(tmp_path)
    assert output(shell, tmp_path, 'echo "[$VALUE]"') == '[]\n'


def test_awkward_values_survive(shell, tmp_path):
    assert shell.run('''VALUE="it's \\$HOME
second \\"line\\""; LIST=(a "b c"); umask 027''') == 0
    assert output(shell, tmp_path, 'echo "$VALUE"') == \
        'it\'s $HOME\nsecond "line"\n'
    assert output(shell, tmp_path, 'echo "${#LIST[@]} ${LIST[1]}"') == '2 b c\n'
    assert output(shell, tmp_path, 'umask') == '0027\n'


def test_unset_carries_over(shell, tmp_path, monkeypatch):
    monkeypatch.setenv('CC', 'clang')
    assert output(shell, tmp_path, 'echo "$CC"') == 'clang\n'
    assert shell.run('unset CC') == 0
    assert output(shell, tmp_path, 'echo "[$CC]"') == '[]\n'


def test_book_subshell_stops_at_the_first_error(shell, tmp_path):
    """The book runs `bash -e`, a loop, then `exit`, as separate commands.

    Run literally, `bash -e` would wait for input on the user's terminal.
    """
    assert shell.run('as_root() { "$@"; }; export -f as_root; KEEP=1') == 0
    assert shell.run('bash -e') == 0
    assert shell.run('for i in 1 2; do as_root echo $i >> out; false; done') != 0
    assert (tmp_path / 'out').read_text() == '1\n'


def test_leaving_a_book_subshell_restores_the_outer_shell(shell, tmp_path):
    assert shell.run('mkdir sub; VALUE=outer') == 0
    assert shell.run('bash -e') == 0
    assert shell.run('cd sub; VALUE=inner') == 0
    assert output(shell, tmp_path, 'pwd; echo $VALUE') == f'{tmp_path}/sub\ninner\n'
    assert shell.run('exit') == 0
    assert output(shell, tmp_path, 'pwd; echo $VALUE; false; true') == \
        f'{tmp_path}\nouter\n'


def test_exit_outside_a_subshell_is_harmless(shell, tmp_path):
    assert shell.run('mkdir sub && cd sub') == 0
    assert shell.run('exit') == 0
    assert output(shell, tmp_path, 'pwd') == f'{tmp_path}/sub\n'


def test_exec_keeps_the_previous_state(shell, tmp_path):
    assert shell.run('mkdir build && cd build && VALUE=x') == 0
    assert shell.run('exec true') == 0
    assert output(shell, tmp_path, 'pwd; echo "$VALUE"') == \
        f'{tmp_path}/build\nx\n'


def test_a_vanished_directory_is_a_failure(shell, tmp_path):
    assert shell.run('mkdir build && cd build && rmdir ../build') == 0
    assert shell.run('true') != 0


def test_nothing_leaks_into_this_process(tmp_path):
    before = (os.getcwd(), dict(os.environ))
    with BuildShell(tmp_path) as shell:
        shell.run('mkdir build && cd build && export LEAK=1')
        scratch = shell._scratch
    assert (os.getcwd(), dict(os.environ)) == before
    assert not os.path.exists(scratch)
