"""Linux session identities and retained handles, with a synthetic proc tree."""

from pathlib import Path

import pytest

from sftpwarden.runtime import folder_review as review
from sftpwarden.utils.errors import RuntimeError


def test_redacted_sessions_and_handles(tmp_path, monkeypatch):
    folder = tmp_path / "proc/111/fd"
    folder.mkdir(parents=True)
    (tmp_path / "proc/other").mkdir()
    (tmp_path / "proc/222").mkdir()
    key = tmp_path / "file"
    key.write_bytes(b"private")
    info = key.stat()
    tree = {"file": dict(device=info.st_dev, inode=info.st_ino, uid=1000)}
    monkeypatch.setattr(review, "Path", lambda name: tmp_path / "proc")
    monkeypatch.setattr(review, "process_identity", lambda pid: str(pid))
    monkeypatch.setattr(review, "process_info", lambda pid: ("sshd-session", 1000, 1))
    monkeypatch.setattr(review, "service_process", lambda pid, uids, listener: pid == 111)
    assert review.sessions(tmp_path, {1000}) == [dict(session="111-111", protocol="sftp", uid=1000)]
    review.require_idle(tree, tmp_path)
    (folder / "1").symlink_to(tmp_path / "gone")
    handle = folder / "2"
    handle.symlink_to(key)
    with pytest.raises(RuntimeError, match="still open"):
        review.require_idle(tree, tmp_path)
    stat = Path.stat

    def restricted(path, *a, **kw):
        if path == handle:
            raise PermissionError
        return stat(path, *a, **kw)

    monkeypatch.setattr(Path, "stat", restricted)
    retries = []
    monkeypatch.setattr(review.time, "sleep", retries.append)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        review.require_idle(tree, tmp_path)
    assert len(retries) == 5
    monkeypatch.setattr(review, "process_info", lambda pid: ("sshd-session", 0, 1))
    review.require_idle(tree, tmp_path)
    iterdir = Path.iterdir

    def blocked(path):
        if path == folder:
            raise PermissionError
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", blocked)
    review.require_idle(tree, tmp_path)
    monkeypatch.setattr(review, "process_info", lambda pid: ("writer", 1000, 1))
    with pytest.raises(RuntimeError, match="Cannot verify"):
        review.require_idle(tree, tmp_path)


def test_require_matching_host_identity(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="Missing"):
        review.host_identity(tmp_path)
    monkeypatch.setattr(review, "read_keys", lambda keys: {"example": (b"private", b"public")})
    assert review.host_identity(tmp_path) == review.digest({"example": b"public".hex()})
