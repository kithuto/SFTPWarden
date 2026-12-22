"""Preserve authentication across legacy provider identity upgrades."""

import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from sftpwarden.config import ProviderType, default_project_config, load_config, write_config
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.documents import parse_provider_document
from sftpwarden.providers.identities import assign_missing
from sftpwarden.providers.sql import SQL_CREATE_USER_COLUMNS
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.security.vault import token
from sftpwarden.services import identity_upgrade as ids
from sftpwarden.services import upgrade
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.service import users_fingerprint
from sftpwarden.utils.errors import ProviderError


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE])
def test_legacy_automatic_upgrade(
    local_project_factory, version, kind, monkeypatch, test_password_hash
):
    root, entry = local_project_factory(provider=kind)
    config = default_project_config(entry.name, kind, user_schema=version)
    write_config(entry.config, config)
    provider = provider_from_config(root, config)
    provider.path.unlink(missing_ok=True)
    old = ProviderUsers(
        schema_version=version,
        users=[
            SFTPUser(username="alice", password_hash=test_password_hash, comment="retained"),
            SFTPUser(username="bob", disabled=True),
            SFTPUser(username="carol", account_id=token(), disabled=True),
        ],
    )
    provider.write(old)
    manager_for(entry).disable()
    if kind == ProviderType.YAML:
        assert ids.attempt(entry) == "deploy_required"
        monkeypatch.setattr(ids, "request", lambda *a: {})
        assert ids.attempt(entry, deployed=True) == "deploy_required"
        assert old == provider.read() and not (root / ".sftpwarden" / "backups").exists()
        monkeypatch.setattr(ids, "request", lambda *a: {"identity_version": 1})
    assert ids.upgrade_identities(deployed=True) == {entry.name: "prepared"}
    after = provider.read()
    assert after.schema_version == version and all(u.account_id for u in after.users)
    assert users_fingerprint(after) == users_fingerprint(old)
    assert after.users[-1] == old.users[-1]
    assert manager_for(entry).state.mode == "off"
    assert ids.attempt(entry) == "current"
    assert provider.read() == after
    (backup,) = (root / ".sftpwarden" / "backups").glob("*.yaml")
    assert parse_provider_document(backup.read_text(), "yaml") == old
    with pytest.raises(ProviderError):
        provider.replace_if_unchanged(after, old)


def test_upgrade_finisher_protects_old_sqlite(local_project_factory, monkeypatch):
    root, entry = local_project_factory(provider=ProviderType.SQLITE)
    config = default_project_config(entry.name, entry.provider, user_schema=2)
    write_config(entry.config, config)
    provider = provider_from_config(root, config)
    provider.path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(provider.path)) as db, db:
        db.execute("create table sftp_users (" + ", ".join(SQL_CREATE_USER_COLUMNS) + ")")
    provider.create_table()
    before = ProviderUsers(schema_version=2, users=[SFTPUser(username="alice", disabled=True)])
    provider.write(before)
    assert provider.read() == before and not provider.identity_supported
    with monkeypatch.context() as m:
        m.setattr(ids, "write_provider_schema_backup", lambda *a: Path(entry.config))
        assert ids.attempt(entry) == "pending"
        assert provider.read() == before and not provider.identity_supported
    monkeypatch.setattr(upgrade, "get_version", lambda: "1.5.0")
    monkeypatch.setattr(
        "sftpwarden.watcher.upgrade.upgrade_watcher", lambda: {"status": "not_installed"}
    )
    result = upgrade.finish_management_update("1.5.0")
    assert result["account_id_upgrade"] == {entry.name: "prepared"}
    assert provider.read().users[0].account_id
    assert provider.identity_supported
    assert manager_for(entry).state.mode == "pending"
    assert len(list((root / ".sftpwarden" / "backups").glob("*.yaml"))) == 1


def test_pending_and_concurrent_identity_upgrade(local_project_factory, monkeypatch):
    root, entry = local_project_factory(provider=ProviderType.CSV)
    cfg = load_config(entry.config)
    assert ids.attempt(entry) == "current"
    entry.manager_opt_out_pending = True
    assert ids.attempt(entry) == "pending"
    entry.manager_opt_out_pending = False
    cfg.provider.user_schema = 1
    write_config(entry.config, cfg)
    provider = provider_from_config(root, cfg)
    old = ProviderUsers(schema_version=1, users=[SFTPUser(username="alice")])
    provider.path.unlink(missing_ok=True)
    provider.write(old)
    provider.mutate_user(old, "alice", old.users[0].model_copy(update={"comment": "concurrent"}))
    with pytest.raises(ProviderError):
        assign_missing(provider, old)
    assert provider.read().users[0].comment == "concurrent"
    with pytest.raises(ProviderError):
        assign_missing(provider, ProviderUsers(schema_version=3))
    with pytest.raises(ProviderError):
        provider.prepare_identity()


def test_reassigned_identity_rejected_before_publication(monkeypatch, tmp_path):
    from sftpwarden.users.policy import canonical_users

    for version in (1, 2, 3):
        alice = SFTPUser(username="alice", account_id=token())
        old = ProviderUsers(schema_version=version, users=[alice])
        new = ProviderUsers(
            schema_version=version, users=[alice.model_copy(update={"username": "other"})]
        )
        with pytest.raises(ProviderError, match="transferred"):
            canonical_users(new, None, previous=old)
    path = tmp_path / "wrong"
    path.write_text("users: []")
    monkeypatch.setattr(ids, "write_provider_schema_backup", lambda *a: path)
    with pytest.raises(ProviderError, match="verified"):
        ids.backup_users(tmp_path, old)


def test_standalone_identity_retry_preserves_committed_documents():
    original = ProviderUsers(
        schema_version=2,
        users=[SFTPUser(username=name, disabled=True) for name in ("first", "second")],
    )
    stored = original.model_copy(deep=True)
    calls = []

    def update(expected, name, changed):
        assert not next(u for u in expected.users if u.username == name).account_id
        calls.append(name)
        if len(calls) == 2:
            raise ProviderError("interrupted")
        stored.users[:] = [changed if u.username == name else u for u in stored.users]

    provider = SimpleNamespace(
        config=SimpleNamespace(type=ProviderType.MONGODB, user_schema=2, query=None),
        identity_supported=True,
        require_writable=lambda: None,
        read=lambda: stored.model_copy(deep=True),
        mutate_user=update,
    )
    with pytest.raises(ProviderError, match="interrupted"):
        assign_missing(provider, original)
    first = stored.users[0].account_id
    assert first and not stored.users[1].account_id
    assigned = assign_missing(provider, provider.read())
    assert calls == ["first", "second", "second"]
    assert assigned.users[0].account_id == first and assigned.users[1].account_id
    assert all(u.disabled for u in stored.users)


def test_upgrade_version_and_receipt_guard(monkeypatch, tmp_path):
    from sftpwarden.services import update_compatibility
    from sftpwarden.utils.errors import SFTPWardenError
    from sftpwarden.watcher import upgrade as watcher

    receipt = tmp_path / "receipt"
    monkeypatch.setattr(upgrade, "receipt_path", lambda: receipt)
    monkeypatch.setattr(upgrade, "get_version", lambda: "1.4.3")
    monkeypatch.setattr(
        upgrade, "discover_release", lambda **kw: dict(status="available", version="1.5.0")
    )
    monkeypatch.setattr(
        upgrade, "installation_plan", lambda v: SimpleNamespace(as_dict=lambda: {"target": v})
    )
    monkeypatch.setattr(watcher, "watcher_upgrade_plan", lambda target: {"status": "not_installed"})
    monkeypatch.setattr(update_compatibility, "validate_compatibility", lambda data, target: target)
    monkeypatch.setattr(
        update_compatibility, "assess_contexts", lambda target, watcher: {"version": target}
    )
    plan = upgrade.upgrade_plan()
    assert plan["installation"]["target"] == plan["deployments"]["version"] == "1.5.0"
    monkeypatch.setattr(upgrade, "get_version", lambda: "1.5.0")
    with pytest.raises(SFTPWardenError, match="changed after planning"):
        upgrade.apply_management_update(plan, json_output=True)
    assert not receipt.exists()
    monkeypatch.setattr(upgrade, "get_version", lambda: "1.4.3")
    receipt.write_text('{"status":"running","worker_pid":999}')
    monkeypatch.setattr(upgrade, "worker_running", lambda pid: pid == 999)
    with pytest.raises(SFTPWardenError, match="already running"):
        upgrade.apply_management_update(plan, json_output=True)
    assert upgrade.upgrade_status()["status"] == "running"
    assert not (tmp_path / "provider").exists()


def test_remote_only_upgrade(local_project_factory, monkeypatch):
    root, entry = local_project_factory(provider=ProviderType.CSV)
    cfg = default_project_config(entry.name, ProviderType.CSV, user_schema=2)
    cfg.provider.path = "/etc/sftpwarden/provider-data/users.csv"
    provider = provider_from_config(root, cfg)
    original = ProviderUsers(schema_version=2, users=[SFTPUser(username="legacy", disabled=True)])
    provider.write(original)
    entry.config = entry.root = ""

    def remote(path, content=None, previous=b""):
        if content:
            assert previous == provider.path.read_bytes()
            provider.path.write_bytes(content)
        return provider.path.read_bytes()

    target = SimpleNamespace(config=cfg, lock=nullcontext, remote_file=remote)
    monkeypatch.setattr(ids, "selected_target", lambda e: target)
    monkeypatch.setattr(ids, "request", lambda *a: {"snapshot": revision(provider.read())})
    assert ids.attempt(entry) == "prepared"
    assert provider.read().users[0].account_id
    assert ids.attempt(entry) == "current"
    target.config = default_project_config("example", ProviderType.SQLITE, user_schema=2)

    def call(target, action, **kw):
        if action == "identity-snapshot":
            return {"users": original.model_dump(mode="json")}
        if action == "assign-ids":
            assert kw["snapshot"] == revision(original)
        return {"snapshot": "applied"}

    monkeypatch.setattr(ids, "request", call)
    assert ids.attempt(entry) == "prepared"
    monkeypatch.setattr(
        ids, "request", lambda *a, **kw: {"users": provider.read().model_dump(mode="json")}
    )
    assert ids.attempt(entry) == "current"
    monkeypatch.setattr(
        ids, "request", lambda *a, **kw: {"users": {"schema_version": 1, "users": []}}
    )
    assert ids.attempt(entry) == "pending"

    def changing(target, action, **kw):
        return {"snapshot": "different"} if action == "inspect" else call(target, action, **kw)

    monkeypatch.setattr(ids, "request", changing)
    assert ids.attempt(entry) == "pending"
