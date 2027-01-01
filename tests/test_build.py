"""End-to-end builds of synthetic packages.

Unlike tests/test_build_journal_integration.py nothing in Commands is stubbed
here: real archives are extracted and real (harmless) shell commands run inside
a temporary directory. Sources are placed in the cache up front, and any
attempt to reach the network fails.
"""

import builtins
import fcntl
import io
import signal
import tarfile
import zipfile

import pytest
import requests

from blfs_manager import paths
from blfs_manager.commands import Commands
from blfs_manager.utils import load_installed_log
from tests.conftest import entry


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(self, method, url, **kwargs):
        raise requests.ConnectionError(f'network disabled in tests: {url}')
    monkeypatch.setattr(requests.Session, 'request', refuse)


@pytest.fixture
def cache():
    return paths.ensure_sources_dir()


@pytest.fixture
def out(tmp_path):
    """Directory build commands write their evidence to."""
    directory = tmp_path / 'out'
    directory.mkdir()
    return directory


@pytest.fixture(autouse=True)
def state():
    return paths.ensure_state_dir()


@pytest.fixture
def answer(monkeypatch):
    """Scripts the replies to the prompts; 'y' once the script runs out."""
    prompts = []

    def script(*replies):
        queue = list(replies)

        def reply(prompt=''):
            prompts.append(prompt)
            value = queue.pop(0) if queue else 'y'
            if isinstance(value, BaseException):
                raise value
            return value

        monkeypatch.setattr(builtins, 'input', reply)
        return prompts

    script()
    return script


def url(filename):
    return f'https://example.invalid/{filename}'


def add_tar(cache, name, members, mode='w:gz'):
    """Writes a tarball holding members, a list of (path, content) pairs.

    A content of None makes a directory entry.
    """
    with tarfile.open(cache / name, mode) as tar:
        for path, content in members:
            info = tarfile.TarInfo(path)
            if content is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            else:
                info.size = len(content)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(content))


def add_source(cache, name):
    """Adds a conventional single-directory tarball and returns its URL."""
    add_tar(cache, f'{name}.tar.gz',
            [(name, None), (f'{name}/configure', b'#!/bin/sh\n')])
    return url(f'{name}.tar.gz')


def package(cache, name, commands, **kwargs):
    return entry(name, urls=[add_source(cache, name)], commands=commands, **kwargs)


def build(db, target, installed=(), **kwargs):
    action = Commands(db, list(installed))
    action.build_pkg(target, **kwargs)
    return action


class TestHaltingOnFailure:
    def _chain(self, cache, out, dep_command):
        return {
            'top-1.0': package(cache, 'top-1.0', [f'touch {out}/top'],
                               required=['dep-1.0']),
            'dep-1.0': package(cache, 'dep-1.0', [dep_command]),
        }

    def test_dependents_are_not_built_after_a_failure(self, cache, out, answer):
        db = self._chain(cache, out, 'false')
        with pytest.raises(SystemExit) as excinfo:
            build(db, 'top-1.0')

        assert excinfo.value.code == 1
        assert not (out / 'top').exists()
        assert load_installed_log() == []

    def test_a_failed_build_can_be_resumed(self, cache, out, answer):
        db = self._chain(cache, out, f'test -e {out}/fixed')
        with pytest.raises(SystemExit):
            build(db, 'top-1.0')
        assert Commands(db, []).journal.history()[0].outcome == 'failed'

        (out / 'fixed').touch()
        action = build(db, None, resume=True)

        assert (out / 'top').exists()
        assert load_installed_log() == ['dep-1.0', 'top-1.0']
        assert action.journal.resume_state() is None
        assert [s.outcome for s in action.journal.history()] == ['completed']

    def test_a_retry_starts_from_a_clean_tree(self, cache, out, answer):
        """`mkdir build` must not fail because the failed attempt made it."""
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [
            'mkdir build && cd build', f'test -e {out}/fixed'])}
        with pytest.raises(SystemExit):
            build(db, 'pkg-1.0')
        assert (cache / 'pkg-1.0' / 'build').is_dir(), (
            'a failed tree stays for inspection')

        (out / 'fixed').touch()
        build(db, None, resume=True)
        assert load_installed_log() == ['pkg-1.0']

    def test_a_failed_download_builds_nothing(self, cache, out, answer):
        db = {
            'top-1.0': entry('top-1.0', urls=[url('top-1.0.tar.gz')],
                             required=['dep-1.0'], commands=['true']),
            'dep-1.0': package(cache, 'dep-1.0', [f'touch {out}/dep']),
        }
        with pytest.raises(SystemExit) as excinfo:
            build(db, 'top-1.0')

        assert excinfo.value.code == 1
        assert not (out / 'dep').exists()
        state = Commands(db, []).journal.resume_state()
        assert state.failed == 'top-1.0'
        assert state.remaining == ['dep-1.0', 'top-1.0']

    def test_a_missing_patch_the_commands_use_stops_the_build(
            self, cache, out, answer):
        db = {'pkg-1.0': package(
            cache, 'pkg-1.0',
            [f'touch {out}/ran', 'patch -Np1 -i ../pkg-1.0-fix-1.patch'])}
        db['pkg-1.0']['url'].append(url('pkg-1.0-fix-1.patch'))
        with pytest.raises(SystemExit):
            build(db, 'pkg-1.0')
        assert not (out / 'ran').exists()

    def test_a_missing_extra_file_no_command_uses_does_not_block(
            self, cache, out, answer):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'touch {out}/ran'])}
        db['pkg-1.0']['url'].append(url('pkg-docs-1.0.tar.gz'))
        build(db, 'pkg-1.0')
        assert (out / 'ran').exists()

    def test_a_corrupt_download_stops_the_build_without_a_traceback(
            self, cache, out, answer):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'touch {out}/ran'],
                                 hashes=['0' * 32])}
        with pytest.raises(SystemExit):
            build(db, 'pkg-1.0')
        assert not (out / 'ran').exists()


class TestSkipping:
    def test_installed_packages_are_not_downloaded_again(
            self, cache, out, answer, caplog):
        db = {
            'top-1.0': package(cache, 'top-1.0', [f'touch {out}/top'],
                               required=['dep-1.0']),
            'dep-1.0': entry('dep-1.0', urls=[url('dep-1.0.tar.gz')],
                             commands=['false']),
        }
        build(db, 'top-1.0', installed=['dep-1.0'])
        assert (out / 'top').exists()
        assert 'dep-1.0.tar.gz' not in caplog.text

    @pytest.mark.parametrize('resume', [False, True])
    def test_force_rebuilds_only_the_requested_package(
            self, cache, out, answer, resume):
        db = {'dep-1.0': package(cache, 'dep-1.0', [f'echo dep >> {out}/log']),
              'top-1.0': package(cache, 'top-1.0', [f'echo top >> {out}/log'],
                                 required=['dep-1.0'])}
        installed = ['dep-1.0', 'top-1.0']
        action = Commands(db, installed)
        if resume:
            action.journal.start_queue('top-1.0', ['dep-1.0', 'top-1.0'])
            action.journal.abort_queue(reason='interrupted')
        action.build_pkg('top-1.0', force=True, resume=resume)
        assert (out / 'log').read_text() == 'top\n'

    def test_force_still_builds_missing_dependencies(self, cache, out, answer):
        db = {'dep-1.0': package(cache, 'dep-1.0', [f'echo dep >> {out}/log']),
              'top-1.0': package(cache, 'top-1.0', [f'echo top >> {out}/log'],
                                 required=['dep-1.0'])}
        build(db, 'top-1.0', installed=['top-1.0'], force=True)
        assert (out / 'log').read_text() == 'dep\ntop\n'

    def test_force_rebuilds_without_duplicating_the_log(self, cache, out, answer):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'echo x >> {out}/runs'])}
        build(db, 'pkg-1.0', installed=['pkg-1.0'], force=True)
        assert (out / 'runs').read_text() == 'x\n'
        assert load_installed_log() == ['pkg-1.0']

    @pytest.mark.parametrize('urls', [
        [], ['https://download.kde.org/stable/frameworks/5.103'],
        ['https://xcb.freedesktop.org/dist/'],
        ['https://example.invalid/list.html', 'https://example.invalid/a.patch']])
    def test_a_page_without_an_archive_is_a_manual_install(
            self, cache, out, answer, caplog, urls):
        """Collections such as KDE Frameworks, under whatever name."""
        name = 'Building KDE Frameworks 5 (KF5)'
        db = {
            'top-1.0': package(cache, 'top-1.0', [f'touch {out}/top'],
                               required=[name]),
            name: entry(name, urls=urls, commands=['bash -e', f'touch {out}/kf5']),
        }
        caplog.set_level('INFO')
        action = build(db, 'top-1.0')
        assert (out / 'top').exists() and not (out / 'kf5').exists()
        assert action.journal.history()[0].outcome == 'completed'
        assert action.journal.history()[0].skipped == [name]
        assert f'Skipping "{name}"' in caplog.text
        assert 'manual install' in caplog.text
        assert load_installed_log() == ['top-1.0']

    def test_manual_packages_do_not_stop_the_queue(self, cache, out, answer):
        db = {
            'top-1.0': package(
                cache, 'top-1.0', [f'touch {out}/top'],
                required=['Xorg Libraries', 'W3m', 'Chapter 24', 'scripts-1.0']),
            'Xorg Libraries': entry('Xorg Libraries', commands=['false']),
            'W3m': entry('W3m', urls=[url('w3m-1.0.tar.gz')], pkg_type='external'),
            'scripts-1.0': package(cache, 'scripts-1.0', []),
        }
        action = build(db, 'top-1.0')
        assert (out / 'top').exists()
        summary = action.journal.history()[0]
        assert summary.outcome == 'completed'
        assert summary.skipped == [
            'Xorg Libraries', 'W3m', 'Chapter 24', 'scripts-1.0']
        assert load_installed_log() == ['top-1.0'], (
            'a package nothing was run for is not installed')


class TestPrompt:
    def test_declining_every_command_does_not_record_the_package(
            self, cache, out, answer):
        db = {
            'top-1.0': package(cache, 'top-1.0', [f'touch {out}/top'],
                               required=['dep-1.0']),
            'dep-1.0': package(cache, 'dep-1.0', ['false', 'false']),
        }
        answer('n', 'n')
        action = build(db, 'top-1.0')
        assert load_installed_log() == ['top-1.0']
        assert action.journal.history()[0].skipped == ['dep-1.0']

    def test_declining_some_commands_still_installs(self, cache, out, answer):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', ['false', f'touch {out}/ran'])}
        answer('n', 'y')
        build(db, 'pkg-1.0')
        assert load_installed_log() == ['pkg-1.0']

    def test_an_unrecognised_answer_asks_again(self, cache, out, answer):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'echo x >> {out}/runs'])}
        prompts = answer('huh?', 'x', 'YES')
        build(db, 'pkg-1.0')
        assert (out / 'runs').read_text() == 'x\n'
        assert len(prompts) == 3

    @pytest.mark.parametrize('reply', ['q', 'quit', EOFError()])
    def test_quitting_stops_the_queue_and_is_resumable(
            self, cache, out, answer, reply):
        db = {
            'top-1.0': package(cache, 'top-1.0', [f'touch {out}/top'],
                               required=['dep-1.0']),
            'dep-1.0': package(cache, 'dep-1.0', [f'touch {out}/dep']),
        }
        answer(reply)
        with pytest.raises(SystemExit):
            build(db, 'top-1.0')
        assert not (out / 'dep').exists() and not (out / 'top').exists()
        journal = Commands(db, []).journal
        assert journal.history()[0].outcome == 'aborted'
        assert journal.resume_state().remaining == ['dep-1.0', 'top-1.0']

        build(db, None, resume=True)
        assert load_installed_log() == ['dep-1.0', 'top-1.0']


class TestCommandState:
    """The book assumes every command is typed into the same shell."""

    def _run(self, cache, out, *commands):
        db = {'pkg-1.0': package(
            cache, 'pkg-1.0', [*commands, f'pwd > {out}/cwd'])}
        build(db, 'pkg-1.0')
        return (out / 'cwd').read_text().strip()

    def test_every_cd_in_a_command_counts(self, cache, out, answer):
        cwd = self._run(cache, out,
                        'mkdir -p one two/build && cd one && cd ../two && cd build')
        assert cwd == str(cache / 'pkg-1.0' / 'two' / 'build')

    def test_cd_into_a_variable(self, cache, out, answer):
        cwd = self._run(cache, out, 'DIR=sub; mkdir $DIR && cd $DIR')
        assert cwd == str(cache / 'pkg-1.0' / 'sub')

    def test_cd_in_a_subshell_does_not_leak(self, cache, out, answer):
        cwd = self._run(cache, out, 'mkdir sub', '( cd sub && true )')
        assert cwd == str(cache / 'pkg-1.0')

    def test_cd_inside_a_here_document_is_text(self, cache, out, answer):
        cwd = self._run(cache, out,
                        'mkdir sub', 'cat > run.sh << "EOF"\ncd sub\nEOF')
        assert cwd == str(cache / 'pkg-1.0')

    def test_popd_returns(self, cache, out, answer):
        cwd = self._run(cache, out, 'mkdir sub && pushd sub && popd')
        assert cwd == str(cache / 'pkg-1.0')

    def test_variables_and_functions_reach_later_commands(self, cache, out, answer):
        self._run(cache, out,
                  'export PREFIX="/opt/a b"', 'BINDIR=$PREFIX/bin',
                  'greet()\n{\n  echo "$BINDIR"\n}\n\nexport -f greet',
                  f'greet > {out}/value',
                  f'bash -c greet >> {out}/value; '
                  f'printenv BINDIR >> {out}/value; true')
        assert (out / 'value').read_text() == '/opt/a b/bin\n\n'

    def test_variables_do_not_leak_into_the_next_package(
            self, cache, out, answer, monkeypatch):
        monkeypatch.delenv('CPPFLAGS', raising=False)
        db = {
            'top-1.0': package(
                cache, 'top-1.0', [f'echo "[$CPPFLAGS]" > {out}/flags'],
                required=['dep-1.0']),
            'dep-1.0': package(cache, 'dep-1.0',
                               ['export CPPFLAGS=-I/opt/texlive']),
        }
        build(db, 'top-1.0')
        assert (out / 'flags').read_text() == '[]\n'

    def test_modified_command_is_the_one_that_runs(
            self, cache, out, answer, monkeypatch):
        monkeypatch.setattr('blfs_manager.commands.rlinput',
                            lambda prompt, prefill: f'touch {out}/custom')
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'touch {out}/original'])}
        answer('m')
        action = build(db, 'pkg-1.0')
        assert (out / 'custom').exists() and not (out / 'original').exists()
        recorded = [e['command'] for e in action.journal.read_events()
                    if e['event'] == 'command_run']
        assert recorded == [f'touch {out}/custom']


class TestSourceLayouts:
    def _build(self, cache, out, archive):
        bystander = cache / 'unrelated-9.9.tar.xz'
        bystander.write_bytes(b'precious')
        db = {'pkg-1.0': entry('pkg-1.0', urls=[url(archive)], commands=[
            f'pwd > {out}/cwd && ls > {out}/files'])}
        action = build(db, 'pkg-1.0')
        assert action.installed == ['pkg-1.0']
        assert bystander.read_bytes() == b'precious', 'the source cache was damaged'
        assert (cache / archive).is_file()
        left = {p.name for p in cache.iterdir() if p.is_dir()}
        assert left == set(), 'the build tree must be removed after success'
        return (out / 'cwd').read_text().strip(), \
            (out / 'files').read_text().split()

    def test_members_under_dot(self, cache, out, answer):
        """This used to make the cache itself the build tree, and delete it."""
        add_tar(cache, 'pkg-1.0.tar.gz', [('./', None), ('./configure', b'x')])
        cwd, files = self._build(cache, out, 'pkg-1.0.tar.gz')
        assert cwd == str(cache / 'pkg-1.0')
        assert files == ['configure']

    def test_dot_prefixed_single_directory(self, cache, out, answer):
        add_tar(cache, 'pkg-1.0.tar.gz',
                [('./', None), ('./tree', None), ('./tree/configure', b'x')])
        cwd, files = self._build(cache, out, 'pkg-1.0.tar.gz')
        assert cwd == str(cache / 'tree')
        assert files == ['configure']

    def test_plain_file_before_the_directory(self, cache, out, answer):
        add_tar(cache, 'pkg-1.0.tgz',
                [('package.xml', b'x'), ('pkg-1.0/configure', b'x')])
        cwd, files = self._build(cache, out, 'pkg-1.0.tgz')
        assert cwd == str(cache / 'pkg-1.0')
        assert files == ['package.xml', 'pkg-1.0']

    def test_an_archive_cannot_overwrite_another_source(self, cache, out, answer):
        add_tar(cache, 'pkg-1.0.tar.gz',
                [('unrelated-9.9.tar.xz', b'evil'), ('pkg/configure', b'x')])
        self._build(cache, out, 'pkg-1.0.tar.gz')

    def test_zip_with_a_top_directory(self, cache, out, answer):
        with zipfile.ZipFile(cache / 'pkg-1.0.zip', 'w') as archive:
            archive.writestr('pkg-1.0/dtd/a.dtd', 'x')
        cwd, files = self._build(cache, out, 'pkg-1.0.zip')
        assert cwd == str(cache / 'pkg-1.0')
        assert files == ['dtd']

    def test_flat_zip(self, cache, out, answer):
        with zipfile.ZipFile(cache / 'docbk31.zip', 'w') as archive:
            archive.writestr('docbook.cat', 'x')
            archive.writestr('docbook.dtd', 'x')
        cwd, files = self._build(cache, out, 'docbk31.zip')
        assert cwd == str(cache / 'docbk31')
        assert files == ['docbook.cat', 'docbook.dtd']

    @pytest.mark.parametrize('damage', ['traversal', 'truncated', 'garbage'])
    def test_an_unusable_archive_fails_the_package(
            self, cache, out, answer, damage):
        target = cache / 'pkg-1.0.tar.gz'
        if damage == 'traversal':
            add_tar(cache, target.name, [('pkg/a', b'x'), ('../escaped', b'x')])
        elif damage == 'truncated':
            add_tar(cache, target.name, [('pkg/a', bytes(range(256)) * 400)])
            target.write_bytes(target.read_bytes()[:300])
        else:
            target.write_bytes(b'<html>moved</html>')
        db = {'pkg-1.0': entry('pkg-1.0', urls=[url(target.name)],
                               commands=['true'])}
        with pytest.raises(SystemExit):
            build(db, 'pkg-1.0')
        assert Commands(db, []).journal.resume_state().failed == 'pkg-1.0'
        assert not (cache.parent / 'escaped').exists()
        assert [p for p in cache.iterdir() if p.is_dir()] == []

    def test_the_archive_for_this_machine_is_used(
            self, cache, out, answer, monkeypatch):
        """Java ships one binary tarball per architecture, i686 first."""
        monkeypatch.setattr('platform.machine', lambda: 'x86_64')
        names = ['jdk-i686-bin', 'jdk-x86_64-bin']
        db = {'Java': entry('Java', urls=[add_source(cache, n) for n in names],
                            commands=[f'pwd > {out}/cwd'])}
        build(db, 'Java')
        assert (out / 'cwd').read_text().strip() == str(cache / 'jdk-x86_64-bin')


class TestInterrupt:
    def test_ctrl_c_during_a_command_is_resumable(self, cache, out, answer):
        db = {
            'top-1.0': package(
                cache, 'top-1.0',
                [f'[ -e {out}/again ] || {{ kill -INT $PPID; sleep 5; }}'],
                required=['dep-1.0']),
            'dep-1.0': package(cache, 'dep-1.0', [f'echo x >> {out}/dep']),
        }
        action = Commands(db, [])
        previous = signal.signal(signal.SIGINT, action.cleanup)
        try:
            with pytest.raises(SystemExit):
                action.build_pkg('top-1.0')
        finally:
            signal.signal(signal.SIGINT, previous)

        assert not (cache / 'top-1.0').exists(), 'the half-built tree is removed'
        assert load_installed_log() == ['dep-1.0']
        assert action.journal.history()[0].outcome == 'aborted'

        (out / 'again').touch()
        build(db, None, installed=load_installed_log(), resume=True)
        assert load_installed_log() == ['dep-1.0', 'top-1.0']
        assert (out / 'dep').read_text() == 'x\n', 'dep must not be rebuilt'


class TestConcurrentRuns:
    def test_the_log_keeps_what_another_process_recorded(self, state):
        ours = Commands({}, ['a-1.0'])
        theirs = Commands({}, ['a-1.0'])
        theirs.installed.append('b-1.0')
        theirs.write_installed_log()
        ours.installed.append('c-1.0')
        ours.write_installed_log()
        assert load_installed_log() == ['a-1.0', 'b-1.0', 'c-1.0']

    def test_blank_lines_in_the_log_are_ignored(self, state):
        paths.installed_log_path().write_text('a-1.0\n\nb-1.0\n')
        assert load_installed_log() == ['a-1.0', 'b-1.0']

    def test_a_second_build_is_refused(self, cache, out, state, answer, caplog):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'touch {out}/ran'])}
        with open(state / '.build.lock', 'a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with pytest.raises(SystemExit) as excinfo:
                build(db, 'pkg-1.0')
        assert excinfo.value.code == 1
        assert 'already running' in caplog.text
        assert not (out / 'ran').exists()
        assert not paths.journal_path().exists()


class TestBookEdition:
    def _interrupted(self, cache, out, book):
        db = {'pkg-1.0': package(cache, 'pkg-1.0', [f'test -e {out}/fixed'])}
        with pytest.raises(SystemExit):
            Commands(db, [], book=book).build_pkg('pkg-1.0')
        (out / 'fixed').touch()
        return db

    def test_the_edition_is_recorded(self, cache, out, answer):
        db = self._interrupted(cache, out, '12.4-systemd')
        journal = Commands(db, []).journal
        assert journal.read_events()[0]['metadata'] == {'book': '12.4-systemd'}
        assert journal.resume_state().book == '12.4-systemd'

    def test_the_same_edition_resumes(self, cache, out, answer):
        db = self._interrupted(cache, out, '12.4')
        Commands(db, [], book='12.4').build_pkg(None, resume=True)
        assert load_installed_log() == ['pkg-1.0']

    @pytest.mark.parametrize('current', ['12.4', None])
    def test_another_edition_is_refused_and_nothing_changes(
            self, cache, out, answer, caplog, monkeypatch, current):
        db = self._interrupted(cache, out, '12.3')
        before = paths.journal_path().read_bytes()
        monkeypatch.setattr(Commands, 'download_deps',
                            lambda *a: pytest.fail('must not download'))
        caplog.clear()
        with pytest.raises(SystemExit) as excinfo:
            Commands(db, [], book=current).build_pkg(None, resume=True)
        assert excinfo.value.code == 1
        assert '12.3' in caplog.text and (current or 'unknown') in caplog.text
        assert paths.journal_path().read_bytes() == before
        assert load_installed_log() == []

    def test_a_queue_without_an_edition_still_resumes(self, cache, out, answer):
        db = self._interrupted(cache, out, None)
        Commands(db, [], book='12.4').build_pkg(None, resume=True)
        assert load_installed_log() == ['pkg-1.0']

    def test_a_target_missing_from_the_database_is_refused(
            self, cache, out, answer, caplog):
        """An older journal has no edition, but its names still give it away."""
        self._interrupted(cache, out, None)
        before = paths.journal_path().read_bytes()
        with pytest.raises(SystemExit):
            Commands({'pkg-2.0': entry('pkg-2.0')}, []).build_pkg(
                None, resume=True)
        assert 'pkg-1.0' in caplog.text
        assert paths.journal_path().read_bytes() == before


def test_a_relative_cache_directory_works(tmp_path, out, answer, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(paths.CACHE_DIR_ENV, 'relative-cache')
    db = {'pkg-1.0': package(paths.ensure_sources_dir(), 'pkg-1.0', [
        'mkdir sub && cd sub', f'pwd > {out}/cwd'])}
    build(db, 'pkg-1.0')
    assert (out / 'cwd').read_text().strip() == \
        str(tmp_path / 'relative-cache' / 'pkg-1.0' / 'sub')


def test_recommended_dependencies_can_be_built(cache, out, answer):
    db = {
        'top-1.0': package(cache, 'top-1.0', ['true'],
                           recommended=['rec-1.0'], optional=['opt-1.0']),
        'rec-1.0': package(cache, 'rec-1.0', ['true']),
        'opt-1.0': package(cache, 'opt-1.0', ['true']),
    }
    assert build(db, 'top-1.0').installed == ['top-1.0']
    assert build(db, 'top-1.0', force=True, rec=True).installed == [
        'rec-1.0', 'top-1.0']
