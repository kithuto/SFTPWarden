"""Checked writes, interruption recovery and storage policy."""

import hashlib
import os
import secrets

import pytest

from sftpwarden.cli_commands import manager_input
from sftpwarden.config import default_project_config
from sftpwarden.security.vault import Vault, token
from sftpwarden.services import manager_storage as storage
from sftpwarden.services.manager_recovery import snapshot, validate
from sftpwarden.services.password_manager import Manager, State
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError, RuntimeError


@pytest.fixture
def isolated_manager_storage():
    """Exercise the real storage adapters with isolated transport doubles."""


def test_checked_local_revisions_and_recovery(tmp_path, test_password_hash):
    target = storage.LocalStore(tmp_path)
    m = Manager(target)
    master = secrets.token_urlsafe(24)
    vault, key, _ = Vault.create(m.state.context, master)
    m.install(vault, "setup")
    stale = Manager(target)
    user = SFTPUser(
        username="alice",
        account_id=token(),
        password_scope="account",  # noqa: S106
        password_hash=test_password_hash,
    )
    password = secrets.token_hex(18)
    m.prepare(key, None, user, password)
    with pytest.raises(ProviderError, match="concurrently"):
        stale.commit("lock")
    pending = Manager(target)
    with pytest.raises(ProviderError):
        pending.disable()
    with pytest.raises(RuntimeError):
        snapshot(pending)
    with pytest.raises(ProviderError):
        pending.disclose(key, user)
    with pytest.raises(ProviderError):
        pending.reconcile(
            ProviderUsers(schema_version=3, users=[user.model_copy(update={"account_id": token()})])
        )
    assert pending.reconcile(ProviderUsers(schema_version=3)) == "discarded"
    pending.prepare(key, None, user, password)
    after = Manager(target)
    assert after.reconcile(ProviderUsers(schema_version=3, users=[user])) == "committed"
    assert after.reconcile(ProviderUsers(schema_version=3)) == "idle"
    assert after.disclose(key, user) == password
    with pytest.raises(ProviderError):
        Manager(target, "different")
    saved = snapshot(after)
    assert saved["format"] == 1
    assert saved["sha256"] == hashlib.sha256(saved["payload"].encode()).hexdigest()
    assert validate({"manager_required": "enabled", "password_manager": saved}) == after.state
    for broken in (None, {}, dict(saved, sha256="0"), dict(saved, payload=saved["payload"] + " ")):
        with pytest.raises(RuntimeError):
            validate({"manager_required": "enabled", "password_manager": broken})
    with pytest.raises(RuntimeError):
        validate({"manager_required": "sealed", "password_manager": saved})
    with pytest.raises(ProviderError):
        State.parse(b"{}bad")
    if os.name != "nt":
        target.directory.chmod(0o755)
        with pytest.raises(ProviderError):
            target.read()


def test_private_input_constraints(tmp_path, monkeypatch):
    subject = tmp_path / "subject"
    with pytest.raises(ProviderError):
        storage.private_file(subject)
    subject.touch(mode=0o600)
    with pytest.raises(ProviderError):
        storage.private_file(subject)
    subject.write_bytes(b"bad\nsecond")
    with pytest.raises(ProviderError):
        manager_input.read_secret(subject)
    subject.write_bytes(b"\xff")
    with pytest.raises(ProviderError):
        manager_input.read_secret(subject)
    if os.name != "nt":
        link = tmp_path / "link"
        link.symlink_to(subject)
        with pytest.raises(ProviderError):
            storage.private_file(link)
        subject.chmod(0o640)
        with pytest.raises(ProviderError):
            storage.private_file(subject)
    with pytest.raises(ProviderError):
        manager_input.deliver(token(), subject)
    with pytest.raises(ProviderError):
        manager_input.Enrollment(master=subject).choose("test")
    with pytest.raises(ProviderError):
        manager_input.Enrollment(off=True, master=subject).choose("test")
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    monkeypatch.setattr(manager_input.getpass, "getpass", lambda prompt: next(inputs))
    for values in (["one", "two"], ["", ""]):
        inputs = iter(values)
        with pytest.raises(ProviderError):
            manager_input.hidden("value", twice=True)


def test_manager_storage_cluster_revision_and_limit(monkeypatch):
    config = default_project_config("unit")
    monkeypatch.setattr(storage.cluster, "pin_context", lambda c: c)
    remote = {}
    monkeypatch.setattr(storage.cluster, "get_resource", lambda *a: remote or None)

    def write(config, document, action):
        assert action == ("replace" if remote else "create")
        if remote:
            assert document["metadata"]["resourceVersion"] == "one"
        remote.update(document)
        remote["metadata"]["resourceVersion"] = "one"

    monkeypatch.setattr(storage.cluster, "write_resource", write)
    store = storage.ClusterStore(config)
    m = Manager(store)
    m.disable()
    m.commit("lock")
    assert Manager(store).raw == m.raw
    with pytest.raises(ProviderError):
        store.publish(m.raw, b"x" * (1024 * 1024 + 1))
    with pytest.raises(ProviderError):
        store.publish(b"", m.raw)
    remote["type"] = "Opaque"
    with pytest.raises(ProviderError):
        store.read()


def test_manager_storage_ssh_uses_private_stdin(monkeypatch):
    from types import SimpleNamespace

    remote = SimpleNamespace(remote_root="/srv/project with spaces")
    calls = []
    value = token().encode()

    def run(command, data):
        assert value.decode() not in command[-1]
        assert "test ! -L" in command[-1] and "umask 077" in command[-1]
        calls.append((command[-1], data))
        return b""

    monkeypatch.setattr(storage, "private_run", run)
    monkeypatch.setattr(storage, "ssh_base_command", lambda target: ["ssh", "host"])
    target = storage.SSHStore(remote)
    assert target.read() == b""
    target.publish(b"", value)
    assert calls[-1][1] == value and "sha256sum" in calls[-1][0]
    assert 'mkdir "$dir/writer"' in calls[-1][0]


def test_archive_refuses_mixed_manager_revisions(tmp_path):
    import io
    import tarfile

    from sftpwarden.services.manager_recovery import rewrite

    source = tmp_path / "source"
    output = tmp_path / "target"
    m = Manager(storage.LocalStore(tmp_path))
    m.disable()
    Manager(m.target).commit("lock")
    for copies in (0, 1, 2):
        with tarfile.open(source, "w:gz") as archive:
            for _ in range(copies):
                header = tarfile.TarInfo("manifest.json")
                payload = b'{"members":{}}'
                header.size = len(payload)
                archive.addfile(header, io.BytesIO(payload))
        with pytest.raises(RuntimeError):
            rewrite(source, output, m)
        assert not output.exists()
