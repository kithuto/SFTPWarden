"""Exercise the administrator protocol with disposable provider and state files."""

import io
import json
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from sftpwarden.config import ProviderType, default_project_config, runtime_config_fingerprints
from sftpwarden.providers import provider_from_config
from sftpwarden.runtime import credential_operation as worker
from sftpwarden.security.vault import Vault, token
from sftpwarden.services import credential_target as client
from sftpwarden.services.credentials import Issuance
from sftpwarden.services.folder_target import FolderTarget
from sftpwarden.services.manager_storage import LocalStore
from sftpwarden.services.password_manager import Manager
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError, RuntimeError


@pytest.fixture
def channel(tmp_path, monkeypatch, test_password_hash):
    cfg = default_project_config("sample")
    cfg.server.state_dir = str(tmp_path / "state")
    cfg.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    data = provider_from_config(tmp_path, cfg)
    user = SFTPUser(
        username="alice",
        account_id=token(),
        password_scope="ftp_only",  # noqa: S106
        ftp_password_hash=test_password_hash,
    )
    data.write(ProviderUsers(schema_version=3, users=[user, SFTPUser(username="control")]))
    state = worker.core.RuntimeState({})
    monkeypatch.setattr(worker, "runtime_lock", lambda path: nullcontext())
    monkeypatch.setattr(worker, "load_config", lambda path: cfg)
    monkeypatch.setattr(worker, "load_runtime_config", lambda path: cfg)
    monkeypatch.setattr(worker, "provider_for_config", lambda *a: data)
    monkeypatch.setattr(worker.core, "load_runtime_inputs", lambda path: (cfg, data.read(), state))
    monkeypatch.setattr(
        worker.core, "build_runtime_plan", lambda *a: SimpleNamespace(changed=False)
    )
    monkeypatch.setattr(worker.sys, "argv", ["worker"])
    Path(cfg.server.state_dir).mkdir()
    state.save(worker.core.state_path(cfg))
    return cfg, data, user


def exchange(monkeypatch, message):
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source:
        with os.fdopen(writer, "w") as reply, monkeypatch.context() as patch:
            patch.setattr(worker.sys, "stdin", io.StringIO(message))
            patch.setattr(worker.sys, "stdout", reply)
            status = worker.main()
        return status, source.read()


def test_private_reply_preserves_account_only_on_pipe(channel, monkeypatch, capsys):
    _, _, before = channel
    status, reply = exchange(monkeypatch, json.dumps(dict(action="read", username="alice")))
    assert status == 0
    assert SFTPUser.model_validate(json.loads(reply)["user"]) == before
    assert capsys.readouterr() == ("", "")


def test_private_worker_contract(channel, monkeypatch, tmp_path, capsys):
    cfg, data, before = channel
    inventory = worker.dispatch({"action": "inventory"})
    assert inventory == {
        "accounts": [{"username": "alice", "scope": "ftp_only", "disabled": False}]
    }
    snapshot = worker.dispatch({"action": "inspect"})
    assert snapshot["applied"] and "user" not in snapshot
    after = before.model_copy(
        update={
            "password_hash": before.ftp_password_hash,
            "ftp_password_hash": None,
            "password_scope": "account",
        }
    )
    request = dict(
        action="promote",
        username="alice",
        deployment=runtime_config_fingerprints(cfg)[1],
        snapshot=snapshot["snapshot"],
        user=after.model_dump(mode="json"),
    )
    with pytest.raises(RuntimeError):
        worker.dispatch(request)
    monkeypatch.setattr(worker.sys, "argv", ["worker", "--writer"])
    for changed in (
        {"snapshot": "stale"},
        {"deployment": "other"},
        {"user": dict(request["user"], disabled=True)},
    ):
        with pytest.raises(RuntimeError):
            worker.dispatch({**request, **changed})
        assert data.read().users[0] == before
    assert worker.dispatch(request) == {"changed": True}
    assert data.read().users[0] == after
    with pytest.raises(RuntimeError):
        worker.dispatch(request)
    request.update(
        action="write",
        snapshot=worker.revision(data.read()),
        user=dict(request["user"], ftp_enabled=True),
    )
    message = json.dumps(request)
    output = tmp_path / "output"
    with output.open("w") as destination, monkeypatch.context() as patch:
        patch.setattr(worker.sys, "stdin", io.StringIO(message))
        patch.setattr(worker.sys, "stdout", destination)
        assert worker.main() == 1
    assert not output.read_bytes()
    assert data.read().users[0] == after
    monkeypatch.setattr(worker.sys, "stdin", io.StringIO(message))
    assert worker.main() == 1
    assert data.read().users[0] == after
    status, reply = exchange(monkeypatch, message)
    assert status == 0
    assert json.loads(reply) == {"changed": True}
    assert data.read().users[0].ftp_enabled
    (Path(cfg.server.state_dir) / worker.OPERATION).touch()
    with pytest.raises(RuntimeError):
        worker.dispatch({"action": "inspect"})
    assert exchange(monkeypatch, "invalid") == (1, b"")
    assert capsys.readouterr() == ("", "")


def test_joint_worker_requires_matching_runtime_before_release(channel, monkeypatch):
    from sftpwarden.runtime import gate

    cfg, data, _ = channel
    directory = Path(cfg.server.state_dir)
    (directory / "lifecycle.json").write_text(json.dumps({"joint": True}))
    ready = False
    monkeypatch.setattr(worker, "probe_runtime", lambda *a, **k: (ready, "test"))
    monkeypatch.setattr(gate, "ftp_held", lambda _: False)
    monkeypatch.setattr(
        gate,
        "read",
        lambda _: [
            SimpleNamespace(user="control", kind="key"),
            SimpleNamespace(user="alice", kind="ftp"),
        ],
    )
    changes = []

    def apply(*args, release):
        changes.append(release)
        return ["alice"] if release else []

    monkeypatch.setattr(gate, "change_ftp", apply)
    assert "ftp_users" not in worker.dispatch({"action": "inspect"})
    request = dict(
        action="release-ftp",
        deployment=runtime_config_fingerprints(cfg)[1],
        snapshot=worker.revision(data.read()),
        ftp=cfg.ftp.model_dump(),
    )
    with pytest.raises(RuntimeError, match="deployment changed"):
        worker.dispatch(request)
    ready = True
    for changed in (dict(snapshot="stale"), dict(deployment="other"), dict(ftp={})):
        with pytest.raises(RuntimeError, match="deployment changed"):
            worker.dispatch({**request, **changed})
    assert not changes
    assert worker.dispatch(dict(request, previous="a" * 64)) == {"ftp_users": ["alice"]}
    status = worker.dispatch({"action": "inspect"})
    assert status["ftp_users"] == ["alice"] and not status["ftp_held"]
    assert worker.dispatch(dict(request, action="withdraw-ftp")) == {"ftp_users": []}
    assert changes == [True, False]


def test_legacy_worker_checks_administrative_writer(channel, monkeypatch):
    cfg, source, _ = channel
    inspect = dict(action="identity-snapshot", deployment=runtime_config_fingerprints(cfg)[1])
    with pytest.raises(RuntimeError):
        worker.dispatch(inspect)
    cfg.provider.user_schema = 2
    source.path.unlink()
    legacy = ProviderUsers(schema_version=2, users=[SFTPUser(username="legacy", disabled=True)])
    source.write(legacy)
    inspect["deployment"] = runtime_config_fingerprints(cfg)[1]
    assert worker.dispatch(inspect)["users"] == legacy.model_dump(mode="json")
    write = dict(inspect, action="assign-ids", snapshot=worker.revision(legacy))
    with pytest.raises(RuntimeError):
        worker.dispatch(write)
    monkeypatch.setattr(worker.sys, "argv", ["worker", "--writer"])
    result = worker.dispatch(write)
    current = source.read()
    assert result["snapshot"] == worker.revision(current)
    assert current.users[0].account_id and current.users[0].disabled
    with pytest.raises(RuntimeError):
        worker.dispatch(write)
    monkeypatch.setattr(worker.sys, "argv", ["worker"])
    cfg.provider.query = "select username from accounts"
    inspect["deployment"] = runtime_config_fingerprints(cfg)[1]
    with pytest.raises(RuntimeError):
        worker.dispatch(inspect)


@pytest.mark.parametrize("file", [True, False])
def test_named_remote_roundtrip(channel, monkeypatch, tmp_path, file):
    from sftpwarden.runtime import gate
    from sftpwarden.services import access_status

    cfg, source, before = channel
    entry = SimpleNamespace(
        config="",
        name="alias",
        remote=SimpleNamespace(remote_root="~/legacy", compose_file="docker-compose.yml"),
    )
    target = FolderTarget(entry, cfg)
    monkeypatch.setattr("sftpwarden.services.access_status.previous_transport", lambda _: {})
    monkeypatch.setattr(
        "sftpwarden.services.folder_target.ssh_base_command", lambda remote: ["ssh"]
    )
    monkeypatch.setattr(client, "selected_target", lambda e: target)
    monkeypatch.setattr(client, "resolve_context", lambda **kw: entry)
    monkeypatch.setattr(target, "lock", nullcontext)
    if not file:
        # Route through the transactional writer, keeping the disposable backing store.
        target.config = cfg.model_copy(deep=True)
        target.config.provider.type = ProviderType.POSTGRESQL

    def remote(path, content=None, previous=b""):
        assert path == "provider/users.yaml"
        if content:
            assert source.path.read_bytes() == previous
            source.path.write_bytes(content)
        return source.path.read_bytes()

    monkeypatch.setattr(target, "remote_file", remote)

    def communicate(command, content):
        assert "credential_operation" in command[-1]
        monkeypatch.setattr(
            worker.sys, "argv", ["worker", "--writer"] if "--writer" in command[-1] else ["worker"]
        )
        return json.dumps(worker.dispatch(json.loads(content))).encode()

    monkeypatch.setattr(client, "private_run", communicate)
    monkeypatch.setattr(
        access_status, "inspect_access", lambda _: client.request(target, "inspect")
    )
    assert client.deployed(entry) == cfg.ftp
    account = client.Account(entry.name, "alice")
    assert account.delivery() == "pending"
    (Path(cfg.server.state_dir) / "lifecycle.json").write_text(json.dumps({"joint": True}))
    monkeypatch.setattr(worker, "probe_runtime", lambda *a, **k: (True, "ready"))
    monkeypatch.setattr(gate, "ftp_held", lambda _: False)
    monkeypatch.setattr(gate, "read", lambda _: [])
    assert account.delivery() == "applied"
    manager = Manager(LocalStore(tmp_path))
    vault, key, _ = Vault.create(manager.state.context, token())
    manager.install(vault, "setup")
    new = before.model_copy(update={"ftp_enabled": True})
    account.publish(new, Issuance(manager, key, token(), account.users))
    assert manager.status(source.read().users[0])["availability"] == "current"
    assert account.delivery() == "pending"
    with pytest.raises(ProviderError):
        account.verify()
    fresh = client.Account(entry.name, "alice")
    promoted = new.model_copy(
        update={
            "password_hash": new.ftp_password_hash,
            "ftp_password_hash": None,
            "password_scope": "account",
        }
    )
    fresh.publish(promoted, promote=True)
    assert source.read().users[0] == promoted
    assert len(source.read().users) == 2
    applied = client.Account(entry.name, "alice")
    assert applied.delivery() == "applied"
    monkeypatch.setattr(worker, "probe_runtime", lambda *a, **k: (False, "pending"))
    assert applied.delivery() == "pending"
    monkeypatch.setattr(client, "private_run", lambda *a: b"[]")
    with pytest.raises(ProviderError):
        client.request(target, "inspect")
    assert client.deployed(entry) is None
    assert fresh.delivery() == "unknown"
