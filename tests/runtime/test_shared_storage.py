"""Verify validation boundaries using local descriptors without privileged changes."""

import os
import stat
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from sftpwarden.runtime import admission
from sftpwarden.runtime import shared_storage as storage
from sftpwarden.runtime.folders import FolderState
from sftpwarden.utils.errors import RuntimeError


def test_mount_id_required(monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda p: "pos: 0\nmnt_id:\t100\n")
    assert storage.mount_id(1) == 100
    monkeypatch.setattr(Path, "read_text", lambda p: "pos: 0\n")
    with pytest.raises(RuntimeError, match="mount"):
        storage.mount_id(1)


@pytest.mark.skipif(os.name == "nt", reason="Linux directory descriptors")
def test_shared_tree_enforces_history_and_never_chmods_documents(tmp_path, monkeypatch):
    folder = FolderState(
        gid=50200, upload_dir="in/box", relative_root=".shared/acme", owners=[10500], pending=True
    )
    records = {"acme": folder}
    root = tmp_path / "data"
    root.mkdir(mode=0o755)
    modes = {}
    owners = {}
    probes = []

    def inode(fd):
        return os.fstat(fd).st_ino

    def attributes(fd):
        info = os.fstat(fd)
        uid, gid = owners.get(inode(fd), (0, 0))
        return SimpleNamespace(
            st_uid=uid,
            st_gid=gid,
            st_mode=stat.S_IFMT(info.st_mode) | modes.get(inode(fd), stat.S_IMODE(info.st_mode)),
            st_nlink=info.st_nlink,
        )

    changed = []

    def chmod(fd, mode):
        modes[inode(fd)] = mode
        changed.append(inode(fd))

    fake = SimpleNamespace(
        open=os.open,
        close=os.close,
        mkdir=os.mkdir,
        listdir=os.listdir,
        fstat=attributes,
        fchmod=chmod,
        fchown=lambda fd, u, g: owners.update({inode(fd): (u, g)}),
        O_NOFOLLOW=os.O_NOFOLLOW,
    )
    monkeypatch.setattr(storage, "os", fake)
    monkeypatch.setattr(storage, "managed_group", lambda gid: nullcontext())
    monkeypatch.setattr(storage, "linux", SimpleNamespace(O_PATH=os.O_RDONLY))
    monkeypatch.setattr(storage, "mount_id", lambda fd: 1)
    monkeypatch.setattr(
        storage, "open_private_directory", lambda path: os.open(path, storage.DIRECTORY)
    )
    monkeypatch.setattr(storage, "probe_storage", lambda fd, gid: probes.append(gid))
    storage.prepare_shared(root, {}, inspect=True)
    storage.prepare_shared(root, records, inspect=True)
    storage.prepare_shared(root, records, inspect=True)
    assert probes == [50200, 50200] and len(changed) == 4
    folder.pending = False
    anchor = root / folder.relative_root / folder.upload_dir
    directory = anchor / "sub"
    directory.mkdir()
    document = directory / "file"
    document.write_bytes(b"retained")
    for path, mode in ((directory, 0o2770), (document, 0o660)):
        owners[path.stat().st_ino] = (10500, 50200)
        modes[path.stat().st_ino] = mode
    storage.prepare_shared(root, records, inspect=True)
    assert len(changed) == 4
    folder.owners.clear()
    with pytest.raises(RuntimeError, match="owner"):
        storage.prepare_shared(root, records, inspect=True)
    folder.owners.append(10500)
    link = directory / "hardlink"
    os.link(document, link)
    with pytest.raises(RuntimeError, match="link count"):
        storage.prepare_shared(root, records, inspect=True)
    link.unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    link.symlink_to(outside)
    with pytest.raises(OSError):
        storage.prepare_shared(root, records, inspect=True)
    link.unlink()
    invalid = root / ".shared" / "invalid"
    invalid.mkdir()
    with pytest.raises(RuntimeError, match="Unknown"):
        storage.prepare_shared(root, records, inspect=False)
    invalid.rmdir()
    extra = anchor.parent / "outside"
    extra.mkdir()
    with pytest.raises(RuntimeError, match="outside"):
        storage.prepare_shared(root, records, inspect=False)
    extra.rmdir()
    anchor_id = anchor.stat().st_ino
    modes[anchor_id] = 0o770
    with pytest.raises(RuntimeError, match="anchor"):
        storage.prepare_shared(root, records, inspect=False)
    modes[anchor_id] = 0o2770
    monkeypatch.setattr(
        storage, "mount_id", lambda fd: 2 if inode(fd) == directory.stat().st_ino else 1
    )
    with pytest.raises(RuntimeError, match="mount"):
        storage.prepare_shared(root, records, inspect=True)
    modes[root.stat().st_ino] = 0o777
    with pytest.raises(RuntimeError, match="ancestor"):
        storage.prepare_shared(root, records, inspect=True)
    assert (
        len(changed) == 4 and document.read_bytes() == b"retained" and not list(outside.iterdir())
    )


@pytest.mark.parametrize("failure", [None, "inheritance", "overwrite", "outsider"])
def test_probe_verifies_both_access_and_denial(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(storage, "managed_group", lambda gid: nullcontext())
    monkeypatch.setattr(
        storage,
        "tempfile",
        SimpleNamespace(TemporaryDirectory=lambda **kwargs: nullcontext(str(tmp_path))),
    )
    monkeypatch.setattr(
        storage, "os", SimpleNamespace(chown=lambda *_: None, chmod=lambda *_: None)
    )
    seen = []

    def execute(args, *, user, group, extra_groups, check, cwd, **kwargs):
        assert check and group == 65534 and cwd == str(tmp_path)
        seen.append((user, extra_groups))
        if user == 65534 and failure == "outsider":
            raise RuntimeError("outsider")

    class ProbePath:
        def __init__(self, path):
            self.path = Path(path)

        def __truediv__(self, name):
            return ProbePath(self.path / name)

        def stat(self):
            return SimpleNamespace(
                st_uid=65532,
                st_gid=1 if failure == "inheritance" else 60000,
                st_mode=0o2770 if self.path.name == "d" else 0o660,
            )

        def read_bytes(self):
            return b"aa" if failure == "overwrite" else b"ab"

    monkeypatch.setattr(storage, "Path", ProbePath)
    monkeypatch.setattr(storage.subprocess, "run", execute)
    if failure:
        with pytest.raises(RuntimeError):
            storage.probe_storage(7, 60000)
    else:
        storage.probe_storage(7, 60000)
    assert seen == [(65532, [60000]), (65533, [60000]), (65534, [])]


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock")
def test_exclusive_admission_lock_is_released_on_error(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setattr(
        admission,
        "os",
        SimpleNamespace(
            open=lambda *args: os.open(tmp_path, os.O_RDONLY),
            close=os.close,
            O_DIRECTORY=os.O_DIRECTORY,
            O_NOFOLLOW=os.O_NOFOLLOW,
            O_RDONLY=os.O_RDONLY,
        ),
    )
    check = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(RuntimeError, match="interrupted"), admission.admission_barrier():
            with pytest.raises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_SH | fcntl.LOCK_NB)
            raise RuntimeError("interrupted")
        fcntl.flock(check, fcntl.LOCK_SH | fcntl.LOCK_NB)
        clock = iter([0, 1, 2])
        monkeypatch.setattr(
            admission, "time", SimpleNamespace(monotonic=clock.__next__, sleep=lambda _: None)
        )
        with pytest.raises(RuntimeError, match="deadline"), admission.admission_barrier():
            pytest.fail("A shared lock must block publication")
    finally:
        os.close(check)
