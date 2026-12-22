"""F02. Persist and recover the same policy across provider boundaries."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from sftpwarden.config import ProviderType, default_project_config, write_config
from sftpwarden.config.access import SharedFolder
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.mongodb_provider import mongodb_users_from_documents
from sftpwarden.providers.schema import read_schema_snapshot
from sftpwarden.providers.sql import SQL_V3_COLUMNS, sql_user_row, users_from_sql_rows
from sftpwarden.render.compose import write_compose
from sftpwarden.security.sql_credentials import KEY_FILE
from sftpwarden.services.backup import restore_backup, write_backup_archive
from sftpwarden.services.provider_transfer import deserialize_users, serialize_users
from sftpwarden.services.restore_existing import verify_safety_archive
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import resolve_access
from sftpwarden.users.schemas import migrate_provider_users, user_schema
from sftpwarden.utils.errors import ProviderError

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFMsDFmvcbuEKKQ2nRx6M4jxyJuS9KoOesN7GyrXw+d+"


def snapshot(verifier):
    return ProviderUsers(
        schema_version=3,
        users=[
            SFTPUser(
                username="alice",
                password_scope="ftp_only",  # noqa: S106
                ftp_password_hash=verifier,  # noqa: S106
                shared_folder="acme",
                ftp_enabled=True,
                upload_dir="in/box",
                comment='hello, "world"',
            ),
            SFTPUser(username="bob", detached=True, disabled=True),
            SFTPUser(username="carol", upload_dir="private/incoming"),
        ],
    )


@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE])
def test_restore_inheritance_and_restrictions(tmp_path, kind, test_password_hash, monkeypatch):
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    config = default_project_config("v3", kind)
    config.shared_folders["acme"] = SharedFolder(upload_dir="in/box")
    root = tmp_path / "project"
    root.mkdir()
    write_config(root / "sftpwarden.yaml", config)
    write_compose(config, root, allow_local_build=False)
    provider = provider_from_config(root, config)
    provider.write(ProviderUsers(schema_version=3))
    empty = provider.read()
    assert not empty.users and empty.schema_version == 3
    provider.replace_if_unchanged(empty, snapshot(test_password_hash))
    first = provider.read()
    user = first.users[0]
    assert user.upload_dir is None and user.password_hash is None
    assert user.ftp_password_hash == test_password_hash
    for fmt in ("csv", "json", "yaml"):
        assert deserialize_users(serialize_users(first, fmt), fmt) == first
    with pytest.raises(ProviderError, match="Conflicting"):
        provider.mutate_user(first, "alice", user.model_copy(update={"upload_dir": "upload"}))
    with pytest.raises(ProviderError):
        provider.mutate_user(first, "alice", SFTPUser(username="alice"))
    assert provider.read() == first
    updated = user_schema(3).add_key(
        user, key_name="client", public_key=KEY, comment="ssh", source="test"
    )
    updated.keys[0].metadata = {"nested": [1, "two"]}
    provider.mutate_user(first, "alice", updated)
    expected = provider.read()
    assert expected.users[0] == updated
    with pytest.raises(ProviderError, match="conflict"):
        provider.replace_if_unchanged(first, empty)
    archive = tmp_path / "backup.tar.gz"
    entries = [
        "sftpwarden.yaml",
        config.docker.compose_file,
        provider.path.relative_to(root).as_posix(),
    ]
    if kind == ProviderType.SQLITE:
        entries.append("state")
    write_backup_archive(
        output_path=archive,
        root=root,
        entries=entries,
        context_name="dev",
        provider_type=kind.value,
        include_data=False,
    )
    assert verify_safety_archive(archive).users == expected
    target = tmp_path / "restored"
    restore_backup(context_name=None, backup_path=str(archive), target_root=str(target))
    actual = provider_from_config(target, config).read()
    assert actual == expected and actual.users[1].detached
    assert resolve_access(config, actual.users[0], now=datetime.now(UTC)).upload_dir == "in/box"
    if kind == ProviderType.SQLITE:
        assert (root / "state" / KEY_FILE).read_bytes() == (
            target / "state" / KEY_FILE
        ).read_bytes()
        with closing(sqlite3.connect(provider.path)) as db, db:
            row = db.execute(
                "select disabled,password_hash,ftp_password_hash,upload_dir from sftp_users "
                "where username='alice'"
            ).fetchone()
            assert row[0] == 1 and row[1] is None and row[3] is None
            assert row[2].startswith("v3:") and test_password_hash not in row[2]
            db.execute("update sftp_users set ftp_password_hash='v3:broken' where username='alice'")
        with pytest.raises(ProviderError):
            provider.read()
        key = target / "state" / KEY_FILE
        key.unlink()
        with pytest.raises(ProviderError):
            provider_from_config(target, config).read()
        assert not key.exists()


def test_sqlite_transactional_upgrade(tmp_path, monkeypatch, test_password_hash):
    from sftpwarden.providers import sqlite_provider

    config = default_project_config("legacy", ProviderType.SQLITE, user_schema=2)
    provider = provider_from_config(tmp_path, config)
    old = ProviderUsers(users=[SFTPUser(username="alice", password_hash=test_password_hash)])
    provider.write(old)
    new = migrate_provider_users(old, to_version=3)

    def stop(*args, **kwargs):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_provider, "upsert_sqlite_users", stop)
        with pytest.raises(ProviderError, match="operation failed"):
            provider.replace_if_unchanged(old, new)
    assert read_schema_snapshot(provider) == old
    provider.replace_if_unchanged(old, new)
    assert read_schema_snapshot(provider) == new


def test_projection_and_mixed_documents():
    user = SFTPUser(username="alice", shared_folder="acme")
    row = dict(zip(SQL_V3_COLUMNS, sql_user_row(user, 3), strict=True))
    for override in (
        {"disabled": False},
        {"account_disabled": None},
        {"ftp_enabled": "invalid"},
        {"ftp_password_hash": "raw"},
    ):
        with pytest.raises(ProviderError):
            users_from_sql_rows([{**row, **override}], key_rows=[], schema_version=3)
    with pytest.raises(ProviderError):
        users_from_sql_rows([row], key_rows=[], schema_version=2)
    with pytest.raises(ProviderError):
        mongodb_users_from_documents(
            [{"username": "alice", "schema_version": 3}, {"username": "bob", "schema_version": 2}],
            fallback_schema=3,
        )


@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE])
def test_v3_cli_explicit_migration(tmp_path, monkeypatch, test_password_hash, kind):
    """Dry run, migrate, reopen and refuse a downgrade without changing the new state."""
    import json
    from pathlib import Path

    from typer.testing import CliRunner

    from sftpwarden.cli import app
    from sftpwarden.config import load_config
    from sftpwarden.contexts import ContextRegistry, local_context, save_registry

    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    config = default_project_config("older", kind)
    config.provider.user_schema = 2
    path = root / "sftpwarden.yaml"
    write_config(path, config)
    context = local_context("older", root, kind)
    save_registry(ContextRegistry(default="older", contexts={"older": context}))
    source = provider_from_config(root, config)
    old = ProviderUsers(
        schema_version=2, users=[SFTPUser(username="alice", password_hash=test_password_hash)]
    )
    source.write(old)
    runner = CliRunner()
    args = ["provider", "schema", "migrate", "--context", "older", "--json", "--to"]
    preview = runner.invoke(app, [*args, "3", "--dry-run"])
    assert preview.exit_code == 0 and json.loads(preview.output)["changed"]
    assert source.read() == old and load_config(path).provider.user_schema == 2
    migrated = runner.invoke(app, [*args, "3", "--yes"])
    assert migrated.exit_code == 0 and test_password_hash not in migrated.output
    result = json.loads(migrated.output)
    assert result["deploy_required"] and Path(result["backup_path"]).is_file()
    current = load_config(path)
    assert current.provider.user_schema == 3
    destination = provider_from_config(root, current)
    expected = migrate_provider_users(old, to_version=3)
    assert destination.read() == expected
    assert runner.invoke(app, [*args, "2", "--yes"]).exit_code != 0
    assert destination.read() == expected and load_config(path).provider.user_schema == 3


def test_v3_cli_rotation_and_invalid_import(tmp_path, monkeypatch, test_password_hash):
    """Preserve scope on generic edits and reject a malformed replacement before writing."""
    import json

    from typer.testing import CliRunner

    from sftpwarden.cli import app
    from sftpwarden.contexts import ContextRegistry, local_context, save_registry
    from sftpwarden.services.provider_transfer import export_provider_users, import_provider_users
    from sftpwarden.services.users import UserService

    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    config = default_project_config("v3")
    config.shared_folders["acme"] = SharedFolder(upload_dir="in/box")
    write_config(root / "sftpwarden.yaml", config)
    context = local_context("v3", root, config.provider.type)
    save_registry(ContextRegistry(default="v3", contexts={"v3": context}))
    provider = provider_from_config(root, config)
    provider.write(snapshot(test_password_hash))
    runner = CliRunner()
    result = runner.invoke(app, ["user", "show", "alice", "--context", "v3"])
    assert result.exit_code == 0 and test_password_hash not in result.output
    assert json.loads(result.output)["access_preview"]["ftp_denial"] == "transport_off"
    listing = runner.invoke(app, ["users", "--json", "--context", "v3"])
    assert listing.exit_code == 0 and test_password_hash not in listing.output
    with pytest.raises(ProviderError, match="private"):
        export_provider_users(context_name="v3", config_path=None, output=None, fmt="json")
    service = UserService(context_name="v3")
    rotated = test_password_hash.replace("saltstring", "rotated")
    service.update_user("alice", password_hash=rotated)
    saved = provider.read()
    assert saved.users[0].password_hash is None and saved.users[0].ftp_password_hash == rotated
    invalid = tmp_path / "invalid.json"
    payload = json.loads(serialize_users(saved, "json"))
    del payload["users"][0]["password_scope"]
    invalid.write_text(json.dumps(payload))
    with pytest.raises(ProviderError):
        import_provider_users(
            context_name="v3",
            input_path=str(invalid),
            mode="replace",
            fmt="json",
            dry_run=False,
            no_refresh=True,
        )
    assert provider.read() == saved
    with pytest.raises(ProviderError):
        provider.upsert_user(
            SFTPUser(username="alice", password_scope="account", password_hash=test_password_hash)  # noqa: S106
        )
    assert provider.read() == saved


def test_key_envelope_rejects_rebinding(tmp_path, test_password_hash):
    from sftpwarden.security.sql_credentials import SQLCredentials

    config = default_project_config("dev", ProviderType.SQLITE)
    with closing(sqlite3.connect(":memory:")) as db, db:
        db.execute("create table sftp_users (ftp_password_hash text)")
        credentials = SQLCredentials(config.provider, db.cursor(), tmp_path)
        encrypted = credentials.encrypt("alice", test_password_hash)
        assert credentials.decrypt("alice", encrypted) == test_password_hash
        with pytest.raises(ProviderError):
            credentials.decrypt("bob", encrypted)
        db.execute("insert into sftp_users values (?)", (encrypted,))
        (tmp_path / KEY_FILE).unlink()
        with pytest.raises(ProviderError, match="original"):
            SQLCredentials(config.provider, db.cursor(), tmp_path).encrypt(
                "bob", test_password_hash
            )
        assert not (tmp_path / KEY_FILE).exists()


def test_mongo_marker_cannot_hide_a_legal_legacy_username():
    username = "__sftpwarden_schema__"
    users = mongodb_users_from_documents(
        [{"username": username, "schema_version": 2}], fallback_schema=2
    )
    assert users == ProviderUsers(schema_version=2, users=[SFTPUser(username=username)])


def test_mongo_marker_and_unmanaged_fields(install_fake_pymongo, tmp_path, test_password_hash):
    databases = install_fake_pymongo()
    dsn = "mongodb://localhost/test"
    config = default_project_config("v3", ProviderType.MONGODB, dsn=dsn)
    config.shared_folders["acme"] = SharedFolder(upload_dir="in/box")
    provider = provider_from_config(tmp_path, config)
    provider.create_table()
    collection = databases[(dsn, "test")][config.provider.collection]
    from sftpwarden.providers.mongodb_provider import MARKER as marker

    assert collection.documents[marker]["schema_version"] == 3
    with pytest.raises(ProviderError, match="downgrade"):
        provider.write(ProviderUsers(schema_version=2))
    with pytest.raises(ProviderError, match="Reserved"):
        provider.remove_user(marker)
    provider.upsert_user(snapshot(test_password_hash).users[0])
    collection.documents["alice"]["inventory_id"] = 42
    current = provider.read()
    user = current.users[0].model_copy(update={"comment": "new"})
    provider.mutate_user(current, "alice", user)
    assert collection.documents["alice"]["inventory_id"] == 42
    provider.write(snapshot(test_password_hash))
    assert collection.documents["alice"]["inventory_id"] == 42
    provider.replace_if_unchanged(provider.read(), ProviderUsers(schema_version=3))
    assert list(collection.documents) == [marker] and provider.read().schema_version == 3


def test_private_state_required_for_sqlite_key(tmp_path, test_password_hash):
    from sftpwarden.security.sql_credentials import SQLCredentials

    config = default_project_config("private", ProviderType.SQLITE)
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(ProviderError, match="managed project state"):
            SQLCredentials(config.provider, db.cursor(), None).encrypt("alice", test_password_hash)
        path = tmp_path / KEY_FILE
        path.write_bytes(b"short")
        path.chmod(0o600)
        with pytest.raises(ProviderError, match="Cannot open"):
            SQLCredentials(config.provider, db.cursor(), tmp_path).encrypt(
                "alice", test_password_hash
            )
        assert path.read_bytes() == b"short"


def test_sqlite_refuses_custom_ddl_or_unsafe_overwrite(tmp_path):
    config = default_project_config("legacy", ProviderType.SQLITE, user_schema=2)
    provider = provider_from_config(tmp_path, config)
    old = ProviderUsers(users=[SFTPUser(username="alice")])
    provider.write(old)
    with closing(sqlite3.connect(provider.path)) as db, db:
        db.execute("alter table sftp_users add column internal_note text")
    new = migrate_provider_users(old, to_version=3)
    with pytest.raises(ProviderError, match="Custom SQLite"):
        provider.replace_if_unchanged(old, new)
    with pytest.raises(ProviderError, match="checked migration"):
        provider.write(new)
    assert provider.read() == old
    with closing(sqlite3.connect(provider.path)) as db, db:
        db.execute("alter table sftp_users add column detached integer")
    with pytest.raises(ProviderError, match="Incomplete"):
        read_schema_snapshot(provider)


def test_v3_sqlite_scoped_password_survives_upsert_and_lock(tmp_path, test_password_hash):
    config = default_project_config("v3", ProviderType.SQLITE)
    provider = provider_from_config(tmp_path, config)
    alice = SFTPUser(
        username="alice",
        password_scope="ftp_only",  # noqa: S106
        ftp_password_hash=test_password_hash,
    )
    provider.write(ProviderUsers(schema_version=3, users=[alice]))
    provider.upsert_user(alice.model_copy(update={"ftp_password_hash": "!"}))
    locked = provider.read().users[0]
    assert locked.password_scope == "ftp_only" and locked.ftp_password_hash == "!"
    with pytest.raises(ProviderError, match="scope"):
        provider.upsert_user(SFTPUser(username="alice"))
    provider.upsert_user(locked.model_copy(update={"ftp_password_hash": None}))
    removed = provider.read().users[0]
    assert removed.password_scope == "ftp_only" and removed.ftp_password_hash is None
    provider.upsert_user(alice)
    assert provider.read().users[0] == alice
