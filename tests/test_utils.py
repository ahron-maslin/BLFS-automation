"""Tests for extraction safety and the locks between concurrent runs."""

import io
import stat
import tarfile
import threading
import zipfile

import pytest

from blfs_manager.utils import (
    LockHeldError, BadArchiveError, extract_archive, file_lock,
    is_within_directory, safe_extract,
)


class TestIsWithinDirectory:
    def test_child_is_inside(self, tmp_path):
        assert is_within_directory(str(tmp_path), str(tmp_path / 'a' / 'b'))

    def test_parent_is_outside(self, tmp_path):
        assert not is_within_directory(str(tmp_path / 'foo'), str(tmp_path))

    def test_traversal_is_outside(self, tmp_path):
        assert not is_within_directory(str(tmp_path), str(tmp_path / '..' / 'evil'))

    def test_sibling_sharing_name_prefix_is_outside(self, tmp_path):
        # os.path.commonprefix() is a string op and called this "inside".
        (tmp_path / 'foo').mkdir()
        (tmp_path / 'foo-evil').mkdir()
        assert not is_within_directory(
            str(tmp_path / 'foo'), str(tmp_path / 'foo-evil' / 'payload'))


class TestSafeExtract:
    def _tar_with(self, path, name, linkname=None, link_type=None):
        with tarfile.open(path, 'w') as tar:
            if link_type is None:
                data = b'payload'
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                info = tarfile.TarInfo(name)
                info.type = link_type
                info.linkname = linkname
                tar.addfile(info)
        return path

    def test_extracts_normal_archive(self, tmp_path):
        archive = self._tar_with(tmp_path / 'ok.tar', 'pkg-1.0/file.txt')
        dest = tmp_path / 'out'
        dest.mkdir()
        with tarfile.open(archive) as tar:
            safe_extract(tar, str(dest))
        assert (dest / 'pkg-1.0' / 'file.txt').read_bytes() == b'payload'

    def test_rejects_path_traversal(self, tmp_path):
        archive = self._tar_with(tmp_path / 'evil.tar', '../escaped.txt')
        dest = tmp_path / 'out'
        dest.mkdir()
        with tarfile.open(archive) as tar:
            with pytest.raises(BadArchiveError, match='Path Traversal'):
                safe_extract(tar, str(dest))
        assert not (tmp_path / 'escaped.txt').exists()

    def test_rejects_absolute_path(self, tmp_path):
        archive = self._tar_with(tmp_path / 'abs.tar', '/etc/passwd')
        dest = tmp_path / 'out'
        dest.mkdir()
        with tarfile.open(archive) as tar:
            with pytest.raises(BadArchiveError, match='Traversal'):
                safe_extract(tar, str(dest))

    def test_rejects_symlink_escaping_root(self, tmp_path):
        archive = self._tar_with(
            tmp_path / 'link.tar', 'pkg/link',
            linkname='../../../../etc/passwd', link_type=tarfile.SYMTYPE)
        dest = tmp_path / 'out'
        dest.mkdir()
        with tarfile.open(archive) as tar:
            with pytest.raises(BadArchiveError, match='Traversal'):
                safe_extract(tar, str(dest))

    def _extract(self, tmp_path, *members):
        """Extracts (name, type, linkname) members; a type of None is a file."""
        archive = tmp_path / 'evil.tar'
        with tarfile.open(archive, 'w') as tar:
            for name, link_type, linkname in members:
                info = tarfile.TarInfo(name)
                if link_type is None:
                    info.size = len(b'payload')
                    tar.addfile(info, io.BytesIO(b'payload'))
                else:
                    info.type = link_type
                    info.linkname = linkname
                    tar.addfile(info)
        dest = tmp_path / 'out'
        dest.mkdir()
        with tarfile.open(archive) as tar:
            safe_extract(tar, str(dest))
        return dest

    def test_rejects_hardlink_escaping_root(self, tmp_path):
        """A hard link's target is relative to the archive root, not to itself."""
        victim = tmp_path / 'victim'
        victim.write_text('original')
        with pytest.raises(BadArchiveError, match='Link Traversal'):
            self._extract(tmp_path,
                          ('pkg/sub/link', tarfile.LNKTYPE, '../victim'),
                          ('pkg/sub/link', None, None))
        assert victim.read_text() == 'original'

    def test_accepts_hardlink_to_another_directory(self, tmp_path):
        dest = self._extract(tmp_path,
                             ('pkg/a/file', None, None),
                             ('pkg/b/link', tarfile.LNKTYPE, 'pkg/a/file'))
        assert (dest / 'pkg' / 'b' / 'link').read_bytes() == b'payload'

    def test_rejects_escape_through_a_chain_of_symlinks(self, tmp_path):
        """`here/..` looks harmless until `here` itself is a symlink."""
        with pytest.raises(BadArchiveError, match='Traversal'):
            self._extract(tmp_path,
                          ('here', tarfile.SYMTYPE, '.'),
                          ('up', tarfile.SYMTYPE, 'here/..'),
                          ('up/escaped', None, None))
        assert not (tmp_path / 'escaped').exists()

    @pytest.mark.parametrize('kind', [
        tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE])
    def test_rejects_device_nodes(self, tmp_path, kind):
        with pytest.raises(BadArchiveError, match='special file'):
            self._extract(tmp_path, ('pkg/node', kind, ''))


class TestExtractArchive:
    def test_zip_keeps_the_executable_bit(self, tmp_path):
        archive = tmp_path / 'pkg.zip'
        with zipfile.ZipFile(archive, 'w') as handle:
            info = zipfile.ZipInfo('pkg/configure')
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            handle.writestr(info, '#!/bin/sh')
            handle.writestr('pkg/README', 'x')

        tree = extract_archive(archive, tmp_path)

        assert tree == tmp_path / 'pkg'
        assert (tree / 'configure').stat().st_mode & 0o111 == 0o111
        assert (tree / 'README').stat().st_mode & 0o111 == 0

    def test_zip_cannot_write_outside(self, tmp_path):
        archive = tmp_path / 'pkg.zip'
        with zipfile.ZipFile(archive, 'w') as handle:
            handle.writestr('../../escaped', 'x')
        extract_archive(archive, tmp_path)
        assert not (tmp_path / 'escaped').exists()
        assert not (tmp_path.parent / 'escaped').exists()

    def test_replaces_a_tree_left_by_an_earlier_attempt(self, tmp_path):
        archive = tmp_path / 'pkg.zip'
        with zipfile.ZipFile(archive, 'w') as handle:
            handle.writestr('pkg/README', 'x')
        (tmp_path / 'pkg' / 'build').mkdir(parents=True)
        tree = extract_archive(archive, tmp_path)
        assert [p.name for p in tree.iterdir()] == ['README']

    def test_an_empty_archive_is_refused(self, tmp_path):
        archive = tmp_path / 'pkg.zip'
        zipfile.ZipFile(archive, 'w').close()
        with pytest.raises(BadArchiveError, match='empty'):
            extract_archive(archive, tmp_path)
        assert list(tmp_path.iterdir()) == [archive]


class TestFileLock:
    def test_lock_is_exclusive_while_held(self, tmp_path):
        lock = tmp_path / 'state' / 'lock'
        with file_lock(lock):
            with pytest.raises(LockHeldError):
                with file_lock(lock, blocking=False):
                    pass
        with file_lock(lock, blocking=False):
            pass

    def test_a_blocking_lock_waits_for_the_holder(self, tmp_path):
        """Downloads from two processes take turns on the partial file."""
        lock = tmp_path / 'lock'
        entered, order = threading.Event(), []

        def wait_for_it():
            entered.set()
            with file_lock(lock):
                order.append('waiter')

        waiter = threading.Thread(target=wait_for_it)
        with file_lock(lock):
            waiter.start()
            entered.wait(5)
            waiter.join(0.1)
            order.append('holder')
        waiter.join(5)
        assert order == ['holder', 'waiter']
