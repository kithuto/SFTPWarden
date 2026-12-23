"""F01 and F02. Snapshot policy and transport selection are independent."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import product

import pytest

from sftpwarden.config import SFTPWardenConfig, default_project_config, load_config
from sftpwarden.config.access import FTPConfig, SharedFolder
from sftpwarden.providers.documents import parse_provider_document
from sftpwarden.runtime.core import RuntimeState, build_runtime_plan
from sftpwarden.services.provider_transfer import deserialize_users, serialize_users
from sftpwarden.users import ProviderUsers, SFTPUser, SFTPUserKey
from sftpwarden.users.policy import canonical_users, resolve_access
from sftpwarden.users.schemas import migrate_provider_users, user_schema, users_from_mapping
from sftpwarden.utils.errors import ConfigError, ProviderError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
NETWORK = dict(
    host="127.0.0.1",
    port=2121,
    passive_min_port=49000,
    passive_max_port=49063,
    advertised_address="ftp.example.org",
)
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFMsDFmvcbuEKKQ2nRx6M4jxyJuS9KoOesN7GyrXw+d+"


@pytest.mark.parametrize(
    "global_flag,individual,source",
    [(False, False, "none"), (False, True, "user"), (True, False, "global"), (True, True, "both")],
)
@pytest.mark.parametrize("scope", ["account", "ftp_only"])
def test_selection_and_denials(test_password_hash, global_flag, individual, source, scope):
    config = default_project_config("policy")
    config.shared_folders["acme"] = SharedFolder(upload_dir="files/drop")
    config.ftp = FTPConfig(transport="plain", enable_for_all_users=global_flag, **NETWORK)
    user = SFTPUser.model_validate(
        dict(
            username="alice",
            ftp_enabled=individual,
            shared_folder="acme",
            password_scope=scope,
            keys=[SFTPUserKey(name="client", public_key=KEY, expires_at=NOW + timedelta(days=1))],
            **{"password_hash" if scope == "account" else "ftp_password_hash": test_password_hash},
        )
    )
    for disabled, valid, ready, ssh, keys in product([True, False], repeat=5):
        config.auth.allow_password = ssh
        config.auth.allow_public_key = keys
        result = resolve_access(
            config,
            user.model_copy(update={"disabled": disabled}),
            now=NOW,
            uid=1200,
            gid=1300,
            root_valid=valid,
            transport_ready=ready,
        )
        assert result.ftp_source == source
        assert result.ftp_allowed == (not disabled and valid and ready and source != "none")
        assert result.ssh_password == (not disabled and valid and ssh and scope == "account")
        assert bool(result.ssh_keys) == (not disabled and valid and keys)
        assert result.root_id == ("shared:acme" if valid else None)
        assert result.upload_dir == ("files/drop" if valid else None)
        assert (result.uid, result.gid) == (1200, 1300)
        assert bool(result.groups) == (valid and not disabled)
        assert test_password_hash not in str(asdict(result))
        assert result.ftp_denial == (
            "inactive"
            if disabled
            else "invalid_root"
            if not valid
            else "not_selected"
            if source == "none"
            else "pending_deploy"
            if not ready
            else None
        )
    config.ftp = FTPConfig(enable_for_all_users=True)
    assert resolve_access(config, user, now=NOW).ftp_denial == "transport_off"
    for marker in (None, "!", "*", "!!"):
        locked = user.model_copy(
            update={
                "password_hash": None,
                "ftp_password_hash": marker if scope == "ftp_only" else None,
            }
        )
        assert resolve_access(config, locked, now=NOW).ftp_denial == "no_password"


@pytest.mark.parametrize(
    "bad",
    ["../drop", "/abs", "./drop", "back\\slash", "nested//dir", "C:/dir", "folder. ", "drop\nline"],
)
def test_path_aliases(bad):
    with pytest.raises(ValueError):
        SharedFolder(upload_dir=bad)


def test_config_boundaries(tmp_path):
    project = {"project": {"name": "dev"}}
    assert SFTPWardenConfig.model_validate(project).provider.user_schema == 1
    assert default_project_config("dev").provider.user_schema == 3
    for name in ("_", "a.b", "..", "Acme", "a" * 64, "a/b"):
        with pytest.raises(ValueError):
            SFTPWardenConfig.model_validate(
                {**project, "shared_folders": {name: {"upload_dir": "upload"}}}
            )
    path = tmp_path / "project.yaml"
    path.write_text(
        "project: {name: test}\nshared_folders:\n  acme: {upload_dir: x}\n  acme: {upload_dir: y}\n"
    )
    with pytest.raises(ConfigError):
        load_config(path)
    tls = {"certificate_ref": "chain.pem", "private_key_ref": "server.pem"}
    assert FTPConfig(transport="explicit_tls", tls=tls, **NETWORK).tls
    for values in (
        {"port": True},
        {"port": 65536},
        {"port": 49001},
        {"passive_max_port": 48000},
        {"port": 22},
        {"advertised_address": "bad host"},
        {"host": "bad\nname"},
        {"tls": tls},
        {"transport": "explicit_tls"},
        {"enable_for_all_users": "false"},
        {"host": None},
    ):
        with pytest.raises(ValueError):
            SFTPWardenConfig.model_validate(
                {
                    **project,
                    "server": {"port": 22},
                    "ftp": {"transport": "plain", **NETWORK, **values},
                }
            )
    with pytest.raises(ValueError):
        FTPConfig(
            transport="explicit_tls",
            tls={**tls, "private_key_ref": "-----BEGIN PRIVATE KEY-----"},
            **NETWORK,
        )


def test_migration_and_legacy_serializers(test_password_hash):
    old = users_from_mapping(
        {
            "users": [
                {"username": "alice", "password_hash": test_password_hash, "public_keys": [KEY]}
            ]
        }
    )
    assert old.schema_version == 1
    named = migrate_provider_users(old, to_version=2)
    assert (
        users_from_mapping(
            {"users": user_schema(2).users_to_mapping(named)["users"]}
        ).schema_version
        == 2
    )
    new = migrate_provider_users(old, to_version=3)
    assert new.users[0].password_scope == "account"
    assert new.users[0].keys == named.users[0].keys
    for fmt in ("csv", "json", "yaml"):
        for snapshot in (new, ProviderUsers(schema_version=3)):
            assert deserialize_users(serialize_users(snapshot, fmt), fmt) == snapshot
    for version in (1, 2):
        schema = user_schema(version)
        with pytest.raises(ProviderError):
            schema.users_to_mapping(new)
        with pytest.raises(ValueError):
            schema.csv_row_from_user(new.users[0])
        with pytest.raises(ProviderError):
            schema.users_from_mapping({"users": [{"username": "alice", "ftp_enabled": False}]})
    with pytest.raises(ProviderError):
        parse_provider_document("username,keys,shared_folder\n", "csv")


def test_reject_incomplete_policy(test_password_hash):
    for fields in (
        {"password_hash": test_password_hash},
        {"password_scope": None, "password_hash": test_password_hash},
        {"ftp_password_hash": test_password_hash},
        {"password_scope": "ftp_only", "password_hash": test_password_hash},
        {"password_scope": "account", "password_hash": "$6$broken"},
        {"password_scope": "ftp_only", "ftp_password_hash": "wrong"},
        {
            "password_scope": "ftp_only",
            "ftp_password_hash": test_password_hash,
            "password_hash": test_password_hash,
        },
        {"ftp_enabled": 1},
        {"disabled": "no"},
        {"detached": True},
        {"shared_folder": "acme", "detached": True, "disabled": True},
    ):
        with pytest.raises((ValueError, ProviderError)):
            users_from_mapping({"schema_version": 3, "users": [{"username": "alice", **fields}]})


def test_detachment_and_effective_plan():
    config = default_project_config("test")
    config.shared_folders["acme"] = SharedFolder(upload_dir="incoming/data")
    alice = SFTPUser(
        username="alice",
        shared_folder="acme",
        keys=[SFTPUserKey(name="key", public_key=KEY, expires_at=NOW + timedelta(seconds=5))],
    )
    members = ProviderUsers(schema_version=3, users=[alice])
    private = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice")])
    detached = canonical_users(private, config, previous=members)
    assert detached.users[0].disabled and detached.users[0].detached
    assert canonical_users(private, config, previous=detached) == detached
    assert resolve_access(config, detached.users[0], now=NOW).root_id is None
    with pytest.raises(ProviderError):
        resolve_access(config, SFTPUser(username="bob", shared_folder="missing"), now=NOW)

    def plan(at=NOW):
        return build_runtime_plan(config, members, RuntimeState(users={}), now=at)

    first = plan()
    alice.comment = "documentation"
    assert plan().fingerprint == first.fingerprint
    assert plan(NOW + timedelta(seconds=5)).fingerprint != first.fingerprint
    config.shared_folders["acme"].upload_dir = "other"
    assert plan().fingerprint != first.fingerprint
    config.ftp.enable_for_all_users = True
    assert plan().fingerprint != first.fingerprint
    assert build_runtime_plan(
        config,
        members,
        RuntimeState(users={}, fingerprint=plan().fingerprint, pending=True),
        now=NOW,
    ).changed


def test_v3_matching_digest_still_repairs_missing_account_checkpoint():
    from sftpwarden.runtime.core import RuntimeUserState, applied_user_fingerprint

    config = default_project_config("repair")
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice")])
    state = RuntimeState(users={})
    first = build_runtime_plan(config, users, state, now=NOW)
    state.fingerprint = first.fingerprint
    assert build_runtime_plan(config, users, state, now=NOW).changed
    resolved = first.resolved_users[0]
    state.users["alice"] = RuntimeUserState(resolved.uid, resolved.gid)
    assert build_runtime_plan(config, users, state, now=NOW).changed
    state.users["alice"].applied_fingerprint = applied_user_fingerprint(resolved)
    assert not build_runtime_plan(config, users, state, now=NOW).changed
    users.users[0].comment = "note"
    assert not build_runtime_plan(config, users, state, now=NOW).changed
    state.pending = True
    assert build_runtime_plan(config, users, state, now=NOW).changed


def test_v3_cannot_apply_unsupported_roots_or_conflicting_identities(monkeypatch, tmp_path):
    """Require supervised FTP admission and prevent identity reuse by private accounts."""
    from types import SimpleNamespace

    from sftpwarden.runtime import core
    from sftpwarden.utils.errors import RuntimeError as WardenError

    config = default_project_config("staged")
    config.shared_folders["acme"] = SharedFolder(upload_dir="files")
    config.server.data_dir = str(tmp_path)
    state = RuntimeState(users={})
    shared = ProviderUsers(
        schema_version=3, users=[SFTPUser(username="alice", shared_folder="acme")]
    )
    monkeypatch.setattr(core, "load_runtime_inputs", lambda _: (config, shared, state))
    config.ftp.transport = "plain"
    with pytest.raises(WardenError, match="Missing runtime admission supervisor"):
        core._apply_once(tmp_path / "config", force=False)
    config.ftp.transport = "off"
    resolved = build_runtime_plan(config, shared, state, now=NOW).resolved_users[0]
    with pytest.raises(WardenError, match="private directory"):
        core.ensure_directories(config, resolved)
    assert not list(tmp_path.iterdir())
    (tmp_path / "alice").mkdir()
    with pytest.raises(WardenError, match="identity absent"):
        core.validate_retained_data(config, state)
    state.users["alice"] = core.RuntimeUserState(resolved.uid, resolved.gid)
    core.validate_retained_data(config, state)
    private = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice")])
    planned = build_runtime_plan(config, private, state, now=NOW).resolved_users

    def missing(_):
        raise KeyError

    pwd = SimpleNamespace(getpwnam=missing, getpwuid=missing)
    grp = SimpleNamespace(getgrgid=missing, getgrnam=missing)
    monkeypatch.setattr(core, "pwd", pwd)
    monkeypatch.setattr(core, "grp", grp)
    core.validate_system_accounts(planned, state)
    pwd.getpwnam = lambda _: SimpleNamespace(pw_uid=resolved.uid, pw_gid=resolved.gid)
    with pytest.raises(WardenError, match="managed"):
        core.validate_system_accounts(planned, RuntimeState(users={}))
    pwd.getpwuid = lambda _: SimpleNamespace(pw_name="other")
    with pytest.raises(WardenError, match="UID"):
        core.validate_system_accounts(planned, state)
    pwd.getpwuid = missing
    grp.getgrgid = lambda _: SimpleNamespace(gr_name="unknown")
    with pytest.raises(WardenError, match="GID"):
        core.validate_system_accounts(planned, state)
    grp.getgrgid = missing
    grp.getgrnam = lambda _: SimpleNamespace(gr_gid=resolved.gid + 1)
    with pytest.raises(WardenError, match="conflicting"):
        core.validate_system_accounts(planned, state)


def test_detached_reassignment_is_separate_from_enabling():
    from sftpwarden.users.policy import canonical_user

    config = default_project_config("acme")
    config.shared_folders["acme"] = SharedFolder(upload_dir="data/in")
    old = SFTPUser(username="alice", detached=True, disabled=True)
    desired = SFTPUser(username="alice", shared_folder="acme")
    with pytest.raises(ProviderError, match="while disabled"):
        canonical_user(desired, config, previous=old)
    assigned = canonical_user(desired.model_copy(update={"disabled": True}), config, previous=old)
    assert assigned.disabled and not assigned.detached
    assert canonical_user(desired, config, previous=assigned) == desired
    assert canonical_user(desired, None) == desired
    with pytest.raises(ProviderError, match="project"):
        canonical_user(desired.model_copy(update={"upload_dir": "data/in"}), None)
    with pytest.raises(ProviderError, match="downgrade"):
        canonical_users(ProviderUsers(), config, previous=ProviderUsers(schema_version=3))
