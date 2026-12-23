"""Pin real temporary inodes. Emulate only the Linux-specific syscalls on macOS."""

import ctypes
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from sftpwarden.runtime import folder_tree as tree
from sftpwarden.utils.errors import RuntimeError


@pytest.fixture
def data(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Descriptor-relative POSIX operations")
    data = tmp_path.resolve() / "data"
    (data / "alice/upload").mkdir(parents=True)
    (data / "alice/upload/file").write_bytes(b"private")
    monkeypatch.setattr(tree, "mount_id", lambda fd: 1)
    monkeypatch.setattr(tree, "trusted", lambda *a: None)
    monkeypatch.setattr(tree, "managed_group", lambda gid: nullcontext())
    monkeypatch.setattr(tree, "linux", SimpleNamespace(O_PATH=os.O_RDONLY, listxattr=lambda fd: []))
    original = os.open

    def pinned(path, *a, **kw):
        if str(path).startswith("/proc/self/fd/"):
            return os.dup(int(Path(path).name))
        return original(path, *a, **kw)

    monkeypatch.setattr(os, "open", pinned)
    return data


def test_move_and_partial_recovery(data, monkeypatch):
    before = tree.inventory(data, "alice")
    target = ".shared/acme"

    def rename(src, name, dest, new, flag):
        assert flag == 1
        os.rename(name, new, src_dir_fd=src, dst_dir_fd=dest)
        return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(renameat2=rename))
    with pytest.raises(RuntimeError, match="changed"):
        tree.move_root(data, "alice", target, {})
    tree.move_root(data, "alice", target, before)
    tree.move_root(data, "alice", target, before)
    after = {k: v.copy() for k, v in before.items()}
    after["upload/file"]["mode"] = 0o660
    tree.reconcile_tree(data, target, before, after)
    tree.reconcile_tree(data, target, before, after)
    with pytest.raises(RuntimeError, match="conversion target"):
        tree.reconcile_tree(data, target, before, before)
    log = []

    def interrupt(path, done):
        if done:
            raise OSError("interrupted")
        log.append(path)

    with pytest.raises(OSError, match="interrupted"):
        tree.reconcile_tree(data, target, after, {}, record=interrupt)
    assert log == ["upload/file"]
    tree.reconcile_tree(
        data, target, after, {}, intent=log[0], record=lambda p, d: log.append((p, d))
    )
    assert log[1] == ("upload/file", True) and log[-1] == ("", True)
    with pytest.raises(RuntimeError, match="Missing source"):
        tree.move_root(data, "alice", target, before)


def test_refuse_mutated_or_replaced_entry(data):
    before = tree.inventory(data, "alice")
    path = data / "alice/upload/file"
    path.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="target changed"):
        tree.reconcile_tree(data, "alice", before, {})
    sentinel = data / "outside"
    sentinel.write_bytes(b"external")
    before = tree.inventory(data, "alice")

    def replace(name, done):
        path.unlink()
        path.symlink_to(sentinel)

    with pytest.raises(RuntimeError, match="Replaced"):
        tree.reconcile_tree(data, "alice", before, {}, record=replace)
    assert sentinel.read_bytes() == b"external"
    path.unlink()
    with pytest.raises(RuntimeError, match="Unexpected inventory"):
        tree.reconcile_tree(data, "alice", before, {})
    os.link(sentinel, path)
    with pytest.raises(RuntimeError, match="ordinary"):
        tree.inventory(data, "alice")
    with pytest.raises(RuntimeError, match="Invalid"):
        tree.inventory(Path("relative"), "alice")


def test_unsafe_modes_and_mounts(data, monkeypatch):
    for attr in ("system.posix_acl_default", "system.posix_acl_access", "security.capability"):
        monkeypatch.setattr(tree.linux, "listxattr", lambda fd, value=attr: [value])
        with pytest.raises(RuntimeError, match="ACL"):
            tree.inventory(data, "alice")
    monkeypatch.setattr(tree.linux, "listxattr", lambda fd: [])
    with pytest.raises(RuntimeError, match="directory"):
        tree.inventory(data, "alice/upload/file")
    monkeypatch.setattr(
        tree,
        "mount_id",
        lambda fd: 2 if os.fstat(fd).st_ino == (data / "alice").stat().st_ino else 1,
    )
    with pytest.raises(RuntimeError, match="nested mount"):
        tree.inventory(data, "alice")


def test_permissions_reject_unknown_content():
    root = dict(uid=0, gid=0, directory=True, mode=0o755)
    upload = dict(root, uid=1000, gid=1000)
    private = {
        "": root,
        "in": root,
        "in/box": upload,
        "in/box/sub": upload,
        "in/box/file": dict(upload, directory=False),
    }
    after = tree.shared_modes(private, "in/box", 1000, 1000, 2000)
    assert after["in/box"]["uid"] == 0 and after["in/box/sub"]["uid"] == 1000
    assert after["in/box/sub"]["mode"] == 0o2770 and after["in/box/file"]["mode"] == 0o660
    for extra in (
        {"in/box": root},
        {"in": upload},
        {"elsewhere": root},
        {"in/box": dict(upload, mode=0o4777)},
        {"in/box": dict(upload, directory=False)},
    ):
        with pytest.raises(RuntimeError):
            tree.shared_modes({**private, **extra}, "in/box", 1000, 1000, 2000)
