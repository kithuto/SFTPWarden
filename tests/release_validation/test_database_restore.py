"""Existing database restore uses checked provider transactions and durable recovery points."""

import json
import shutil

import pytest

from sftpwarden.config import load_config, write_config
from sftpwarden.contexts import ContextRegistry, local_context, save_registry
from sftpwarden.providers import provider_from_config
from sftpwarden.services import restore_existing
from sftpwarden.services.backup import create_backup, restore_backup
from sftpwarden.users import SFTPUser
from sftpwarden.utils.errors import RuntimeError

from .conftest import assert_ok, eventually, run_external
from .test_database_providers import (
    DATABASE_CASES,
    init_when_database_is_ready,
    start_database_container,
)

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_databases,
]
CASES = [(case, False) for case in DATABASE_CASES] + [(DATABASE_CASES[-1], True)]


@pytest.mark.parametrize(
    "case,replica",
    CASES,
    ids=[case.provider + ("-replica" if replica else "") for case, replica in CASES],
)
def test_existing_database_restore_and_stale_snapshot_protection(
    cli,
    cleanup_stack,
    tmp_path,
    unique_name,
    monkeypatch,
    case,
    replica,
):
    root = tmp_path / "project"
    for path in (root, cli.home, cli.cwd):
        cleanup_stack.add(lambda path=path: shutil.rmtree(path, ignore_errors=True))
    name = f"sftpwarden-restore-{unique_name}"
    port = start_database_container(
        case,
        name=name,
        host_port=0,
        cleanup_stack=cleanup_stack,
        arguments=("--replSet", "rs0", "--bind_ip_all") if replica else (),
    )
    if replica:

        def initialize_replica():
            return (
                run_external(
                    [
                        "docker",
                        "exec",
                        name,
                        "mongosh",
                        "--quiet",
                        "--eval",
                        "try { rs.status(); } catch (e) { "
                        "rs.initiate({_id:'rs0',members:[{_id:0,host:'localhost:27017'}]}); }",
                    ],
                    check=False,
                    timeout=15,
                ).returncode
                == 0
            )

        eventually(initialize_replica, timeout_seconds=90, description="restore replica startup")
    dsn = case.dsn_template.format(port=port) + ("?directConnection=true" if replica else "")
    assert_ok(init_when_database_is_ready(cli, case=case, root=root, dsn=dsn))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(cli.home))
    monkeypatch.chdir(cli.cwd)
    config = load_config(root / "sftpwarden.yaml")
    provider = provider_from_config(root, config)
    provider.mutate_user(provider.read(), "alice", SFTPUser(username="alice", disabled=True))
    snapshot = provider.read()
    archive = cli.cwd / "source.tar.gz"
    create_backup(context_name=case.provider, output=str(archive))
    provider.mutate_user(provider.read(), "bob", SFTPUser(username="bob", disabled=True))
    if case.provider == "mongodb" and not replica:
        before = provider.read()
        with pytest.raises(RuntimeError, match="interrupted"):
            restore_backup(context_name=case.provider, backup_path=str(archive))
        assert provider.read() == before
        return
    result = restore_backup(context_name=case.provider, backup_path=str(archive))
    assert provider.read() == snapshot
    assert result.safety_backup.is_file()
    journal = json.loads((root / restore_existing.JOURNAL).read_text())
    assert journal["phase"] == "files_restored"
    assert restore_existing.PROVIDER_STEP in journal["completed"]
    replace = provider.replace_if_unchanged

    def concurrent_replace(expected, replacement):
        provider.mutate_user(
            provider.read(),
            "concurrent",
            SFTPUser(
                username="concurrent",
                disabled=True,
            ),
        )
        replace(expected, replacement)

    monkeypatch.setattr(provider, "replace_if_unchanged", concurrent_replace)
    monkeypatch.setattr(restore_existing, "provider_from_config", lambda *_args: provider)
    with pytest.raises(RuntimeError, match="interrupted"):
        restore_backup(context_name=case.provider, backup_path=str(archive))
    assert {user.username for user in provider.read().users} == {"alice", "concurrent"}


@pytest.mark.parametrize(
    "case,replica",
    CASES,
    ids=[case.provider + ("-replica" if replica else "") for case, replica in CASES],
)
def test_fresh_database_recovery_requires_explicit_empty_protected_namespace(
    cli,
    cleanup_stack,
    tmp_path,
    unique_name,
    monkeypatch,
    case,
    replica,
):
    root = tmp_path / "source"
    target = tmp_path / "connection"
    recovered = tmp_path / "recovered"
    cleanup_stack.add(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    name = "sftpwarden-fresh-db-" + unique_name
    port = start_database_container(
        case,
        name=name,
        host_port=0,
        cleanup_stack=cleanup_stack,
        arguments=("--replSet", "rs0", "--bind_ip_all") if replica else (),
    )
    if replica:
        eventually(
            lambda: (
                run_external(
                    [
                        "docker",
                        "exec",
                        name,
                        "mongosh",
                        "--quiet",
                        "--eval",
                        (
                            "try { rs.status(); } catch (e) { "
                            "rs.initiate({_id:'rs0',members:[{_id:0,host:'localhost:27017'}]}); }"
                        ),
                    ],
                    check=False,
                    timeout=15,
                ).returncode
                == 0
            ),
            timeout_seconds=90,
            description="fresh recovery replica startup",
        )
    dsn = case.dsn_template.format(port=port) + ("?directConnection=true" if replica else "")
    assert_ok(init_when_database_is_ready(cli, case=case, root=root, dsn=dsn))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(cli.home))
    monkeypatch.chdir(cli.cwd)
    config = load_config(root / "sftpwarden.yaml")
    original = provider_from_config(root, config)
    original.mutate_user(original.read(), "alice", SFTPUser(username="alice", disabled=True))
    source_users = original.read()
    archive = cli.cwd / "source.tgz"
    create_backup(context_name=case.provider, output=str(archive))
    target.mkdir(mode=0o700)
    isolated = config.model_copy(deep=True)
    if case.provider == "mongodb":
        isolated.provider.collection = "recovery_users"
    else:
        isolated.provider.table = "recovery_users"
    write_config(target / "sftpwarden.yaml", isolated)
    replacement = provider_from_config(target, isolated)
    replacement.create_table()
    context = local_context("new-provider", target, isolated.provider.type)
    save_registry(ContextRegistry(default="new-provider", contexts={"new-provider": context}))
    assert replacement.read().users == []
    if case.provider == "mongodb" and not replica:
        with pytest.raises(RuntimeError, match="incomplete"):
            restore_backup(
                context_name=None,
                backup_path=str(archive),
                target_root=str(recovered),
                provider_context="new-provider",
            )
        assert replacement.read().users == []
        assert original.read() == source_users
        assert not recovered.exists()
        return
    result = restore_backup(
        context_name=None,
        backup_path=str(archive),
        target_root=str(recovered),
        provider_context="new-provider",
    )
    assert original.read() == source_users
    assert replacement.read() == source_users
    assert result.safety_backup.is_file()
    assert load_config(recovered / "sftpwarden.yaml").provider == isolated.provider
    receipt = json.loads(recovered.with_name(".recovered.provider-recovery.json").read_text())
    assert receipt["phase"] == "files_restored_activation_required"


@pytest.mark.parametrize(
    "case,replica", CASES, ids=[c.provider + ("-replica" if r else "") for c, r in CASES]
)
def test_v3_storage_and_checked_migration(
    cli, cleanup_stack, tmp_path, unique_name, monkeypatch, case, replica
):
    """Check physical v3 publication and independent readers on each real engine."""
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.providers.schema import read_schema_snapshot
    from sftpwarden.users import ProviderUsers
    from sftpwarden.users.schemas import migrate_provider_users, user_schema
    from sftpwarden.utils.errors import ProviderError

    from .conftest import PUBLIC_KEY_1, TEST_HASH

    root = tmp_path / "project"
    for path in (root, cli.home, cli.cwd):
        cleanup_stack.add(lambda path=path: shutil.rmtree(path, ignore_errors=True))
    name = f"sftpwarden-v3-{unique_name}"
    port = start_database_container(
        case,
        name=name,
        host_port=0,
        cleanup_stack=cleanup_stack,
        arguments=("--replSet", "rs0", "--bind_ip_all") if replica else (),
    )
    if replica:

        def initialize_replica():
            return (
                run_external(
                    [
                        "docker",
                        "exec",
                        name,
                        "mongosh",
                        "--quiet",
                        "--eval",
                        "try { rs.status(); } catch (e) { "
                        "rs.initiate({_id:'rs0',members:[{_id:0,host:'localhost:27017'}]}); }",
                    ],
                    check=False,
                    timeout=15,
                ).returncode
                == 0
            )

        eventually(initialize_replica, timeout_seconds=90, description="restore replica startup")
    dsn = case.dsn_template.format(port=port) + ("?directConnection=true" if replica else "")
    assert_ok(init_when_database_is_ready(cli, case=case, root=root, dsn=dsn))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(cli.home))
    monkeypatch.chdir(cli.cwd)
    config = load_config(root / "sftpwarden.yaml")
    provider = provider_from_config(root, config)

    old = ProviderUsers(
        schema_version=2, users=[SFTPUser(username="alice", password_hash=TEST_HASH)]
    )
    provider.mutate_user(provider.read(), "alice", old.users[0])
    target = migrate_provider_users(old, to_version=3)
    if case.provider == "mongodb" and not replica:
        with pytest.raises(ProviderError, match="replica set"):
            provider.replace_if_unchanged(old, target)
        assert provider.read() == old
        return
    if case.provider in ("mariadb", "mysql"):
        provider.ensure_schema_storage(3)
        assert read_schema_snapshot(provider) == old
    if case.provider != "mongodb":
        from sftpwarden.providers import sql_mutations

        def fail_publication(*args, **kwargs):
            raise OSError("interruption")

        with monkeypatch.context() as patch:
            patch.setattr(sql_mutations, "upsert_sql_users", fail_publication)
            with pytest.raises(ProviderError):
                provider.replace_if_unchanged(old, target)
        assert read_schema_snapshot(provider) == old
        # A newly prepared key table must not hide anonymous v1 keys on retry.
        anonymous = config.model_copy(deep=True)
        anonymous.provider.table = "legacy_users"
        anonymous.provider.user_schema = 1
        v1 = provider_from_config(root, anonymous)
        v1.create_table()
        before = ProviderUsers(
            schema_version=1, users=[SFTPUser(username="legacy", public_keys=[PUBLIC_KEY_1])]
        )
        v1.write(before)
        after = migrate_provider_users(before, to_version=3)
        with monkeypatch.context() as patch:
            patch.setattr(sql_mutations, "upsert_sql_users", fail_publication)
            with pytest.raises(ProviderError):
                v1.replace_if_unchanged(before, after)
        assert read_schema_snapshot(v1) == before
        v1.replace_if_unchanged(before, after)
        assert read_schema_snapshot(v1) == after
    provider.replace_if_unchanged(old, target)
    assert read_schema_snapshot(provider) == target
    config = config.model_copy(deep=True)
    config.provider.user_schema = 3
    config.shared_folders["acme"] = SharedFolder(upload_dir="files/incoming")
    primary = provider_from_config(root, config)
    other = provider_from_config(tmp_path / "independent", config)
    bob = SFTPUser(
        username="bob",
        shared_folder="acme",
        upload_dir="files/incoming",
        ftp_enabled=True,
        password_scope="ftp_only",  # noqa: S106
        ftp_password_hash=TEST_HASH,
    )
    with pytest.raises(ProviderError, match="Conflicting"):
        primary.mutate_user(target, "bob", bob.model_copy(update={"upload_dir": "upload"}))
    assert other.read() == target
    primary.mutate_user(target, "bob", bob)
    if replica:
        database = primary._database()
        try:
            database[config.provider.collection].update_one(
                {"_id": "bob"}, {"$set": {"external_reference": "preserve"}}
            )
        finally:
            database.client.close()
    snapshot = other.read()
    assert snapshot.users[1].upload_dir is None
    assert snapshot.users[1].ftp_password_hash == TEST_HASH
    other.mutate_user(snapshot, "bob", snapshot.users[1].model_copy(update={"comment": "second"}))
    with pytest.raises(ProviderError):
        primary.replace_if_unchanged(snapshot, target)
    current = primary.read()
    assert current.users[1].comment == "second"
    edited = user_schema(3).add_key(
        current.users[1], key_name="work", public_key=PUBLIC_KEY_1, comment=None, source="test"
    )
    primary.mutate_user(current, "bob", edited)
    current = other.read()
    assert current.users[1] == edited
    assert edited.shared_folder == "acme" and edited.upload_dir is None
    assert edited.password_scope == "ftp_only" and edited.ftp_password_hash == TEST_HASH
    if replica:
        primary.replace_if_unchanged(current, current)
        database = primary._database()
        try:
            assert (
                database[config.provider.collection].find_one({"_id": "bob"})["external_reference"]
                == "preserve"
            )
        finally:
            database.client.close()
    if case.provider != "mongodb":
        legacy = provider.read().users[1]
        assert legacy.disabled and legacy.password_hash is None
        from sftpwarden.security import sql_credentials

        with monkeypatch.context() as patch:
            patch.setattr(sql_credentials, "_wrapping_key", lambda *args: bytes(32))
            with pytest.raises(ProviderError):
                other.read()
        custom = config.model_copy(deep=True)
        custom.provider.query = "select username from sftp_users"
        with pytest.raises(ProviderError):
            provider_from_config(root, custom).read()
        custom.provider.query = "select * from sftp_users order by username"
        reader = provider_from_config(root, custom)
        assert reader.read() == current
        with pytest.raises(ProviderError, match="read-only"):
            reader.upsert_user(bob)
    from sftpwarden.services.backup import write_backup_archive
    from sftpwarden.services.restore_existing import verify_safety_archive

    write_config(root / "sftpwarden.yaml", config)
    archive = tmp_path / "v3.tar.gz"
    cleanup_stack.add(lambda: archive.unlink(missing_ok=True))
    write_backup_archive(
        output_path=archive,
        root=root,
        entries=["sftpwarden.yaml"],
        context_name="db",
        provider_type=case.provider,
        include_data=False,
    )
    recovered = verify_safety_archive(archive)
    assert recovered.users == current
    assert ("provider/ftp.key" in recovered.members) == (case.provider != "mongodb")
    connection = tmp_path / "recovery-context"
    restored = tmp_path / "recovered"
    for path in (connection, restored):
        cleanup_stack.add(lambda path=path: shutil.rmtree(path, ignore_errors=True))
    connection.mkdir(mode=0o700)
    isolated = config.model_copy(deep=True)
    isolated.shared_folders = {}
    if case.provider == "mongodb":
        isolated.provider.collection = "recovery_users"
    else:
        isolated.provider.table = "recovery_users"
    write_config(connection / "sftpwarden.yaml", isolated)
    provider_from_config(connection, isolated).create_table()
    context = local_context("recovery-db", connection, isolated.provider.type)
    save_registry(ContextRegistry(default=context.name, contexts={context.name: context}))
    restore_backup(
        context_name=None,
        backup_path=str(archive),
        target_root=str(restored),
        provider_context=context.name,
    )
    destination = provider_from_config(restored, load_config(restored / "sftpwarden.yaml"))
    assert destination.read() == current
    if case.provider != "mongodb":
        assert destination.sql_reader.key and destination.sql_reader.key == primary.sql_reader.key
    import os
    import subprocess

    if old_python := os.environ.get("SFTPWARDEN_LEGACY_PYTHON"):
        subprocess.run(
            [
                old_python,
                "-I",
                "-c",
                """
from sftpwarden.providers import build_provider
from sftpwarden.utils.errors import ProviderError
from importlib.metadata import version
import os
assert version("sftpwarden")=="1.4.3"
p=build_provider(os.environ["ENGINE"],dsn=os.environ["SYNTHETIC_DSN"],user_schema=2)
if os.environ["ENGINE"]=="mongodb":
    try: p.read()
    except ProviderError: pass
    else: raise AssertionError("legacy MongoDB accepted v3")
else:
    alice,bob=p.read().users
    assert not alice.disabled and alice.password_hash
    assert bob.disabled and bob.password_hash is None
    p.config.query="select username,ftp_password_hash as password_hash from sftp_users"
    try: p.read()
    except ProviderError: pass
    else: raise AssertionError("legacy reader accepted ciphertext")
""",
            ],
            env={**os.environ, "ENGINE": case.provider, "SYNTHETIC_DSN": dsn},
            check=True,
            timeout=30,
        )
    primary.replace_if_unchanged(current, ProviderUsers(schema_version=3))
    assert other.read() == ProviderUsers(schema_version=3)
