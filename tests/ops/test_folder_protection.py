"""W3 protection must precede any provider or filesystem effects."""

import os
import tarfile
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from sftpwarden.cli import app
from sftpwarden.config import load_config, write_config
from sftpwarden.config.access import SharedFolder
from sftpwarden.providers import provider_from_config
from sftpwarden.runtime.core import effective_users
from sftpwarden.services.backup import safe_extract, write_backup_archive
from sftpwarden.services.backup_manifest import validate_backup_manifest
from sftpwarden.users import ProviderUsers, SFTPUser, SFTPUserKey
from sftpwarden.users.policy import runtime_fingerprint
from sftpwarden.utils.errors import RuntimeError

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFMsDFmvcbuEKKQ2nRx6M4jxyJuS9KoOesN7GyrXw+d+"


@pytest.mark.parametrize("version", [1, 2, 3])
def test_capture_preserves_inactive_credentials(local_project_factory, test_password_hash, version):
    root, entry = local_project_factory()
    config = load_config(entry.config)
    config.provider.user_schema = version
    write_config(entry.config, config)
    inactive = SFTPUser(
        username="erin",
        disabled=True,
        password_hash=test_password_hash,
        password_scope="account" if version == 3 else None,
        public_keys=[KEY] if version == 1 else [],
        keys=[SFTPUserKey(name="office", public_key=KEY)] if version > 1 else [],
    )
    users = [inactive]
    if version > 1:
        expired = SFTPUserKey(name="old", public_key=KEY, expires_at="2000-01-01")
        users.append(SFTPUser(username="expired", keys=[expired]))
    if version == 3:
        users.append(
            SFTPUser(
                username="legacy",
                password_scope="ftp_only",  # noqa: S106 - scope discriminator
                ftp_password_hash=test_password_hash,
            )
        )
    provider = provider_from_config(root, config)
    (root / "users.yaml").unlink()
    provider.write(ProviderUsers(schema_version=version, users=users))
    raw = provider.read()
    active = effective_users(config, raw, datetime.now(UTC))
    fingerprint = runtime_fingerprint(config, active)
    path = root.parent / "safety.tgz"

    def capture():
        write_backup_archive(
            output_path=path,
            root=root,
            entries=["sftpwarden.yaml", "users.yaml"],
            provider_type="yaml",
            context_name=entry.name,
            include_data=False,
            applied_fingerprint=fingerprint,
        )

    capture()
    stage = root.parent / "fresh"
    with tarfile.open(path) as archive:
        headers = safe_extract(archive, stage)
    restored = validate_backup_manifest(stage, headers).users
    assert raw == restored
    assert effective_users(config, restored, datetime.now(UTC)) == active
    assert all(not u.keys and not u.password_hash for u in active.users)
    saved = path.read_bytes()
    raw.users[0].disabled = False
    provider.write(raw)
    with pytest.raises(RuntimeError, match="differs"):
        capture()
    assert path.read_bytes() == saved


@pytest.mark.parametrize("flag", ["--delete-files", "--force-delete-files"])
@pytest.mark.parametrize("detached", [False, True])
def test_forbid_ambiguous_user_deletion(local_project_factory, flag, detached):
    root, entry = local_project_factory()
    config = load_config(entry.config)
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    write_config(entry.config, config)
    user = SFTPUser(
        username="alice",
        shared_folder=None if detached else "acme",
        disabled=True,
        detached=detached,
    )
    provider = provider_from_config(root, config)
    provider.write(ProviderUsers(schema_version=3, users=[user]))
    original = (root / "users.yaml").read_bytes()
    result = CliRunner().invoke(app, ["user", "remove", "alice", flag, "--yes", "--no-refresh"])
    assert (root / "users.yaml").read_bytes() == original
    assert result.exit_code and "private" in result.output.lower()


def test_verify_full_safety_archive_against_approved_state(local_project_factory, monkeypatch):
    import hashlib
    import json

    from sftpwarden.runtime.core import RuntimeState, RuntimeUserState
    from sftpwarden.runtime.folder_delivery import digest, revision
    from sftpwarden.services import folders

    root, entry = local_project_factory()
    cfg = load_config(entry.config)
    provider = provider_from_config(root, cfg)
    provider.write(
        ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    )
    fingerprint = runtime_fingerprint(cfg, effective_users(cfg, provider.read(), datetime.now(UTC)))
    state = RuntimeState({"alice": RuntimeUserState(1500, 1500, True)}, fingerprint=fingerprint)
    state_path = root / "state/state.json"
    for name in ("state", "data/alice", "host_keys"):
        (root / name).mkdir(parents=True, exist_ok=True)
    state.save(state_path)
    (root / "host_keys/ssh_host_ed25519_key").write_bytes(b"synthetic")
    archive = root.parent / "point.tgz"
    write_backup_archive(
        output_path=archive,
        root=root,
        entries=["sftpwarden.yaml", "users.yaml", "state", "data", "host_keys"],
        provider_type="yaml",
        context_name=entry.name,
        include_data=True,
        ownership=lambda *a: (0, 0),
        applied_fingerprint=fingerprint,
        consistency="fenced-runtime",
    )
    monkeypatch.setattr(
        folders, "host_identity", lambda keys: (keys / "ssh_host_ed25519_key").read_text()
    )
    monkeypatch.setattr(
        "sftpwarden.runtime.host_keys.read_keys",
        lambda path: {"ssh_host_ed25519_key": (b"synthetic", b"public")},
    )
    plan = dict(
        state=digest(json.loads(state_path.read_bytes())),
        provider=revision(provider.read()),
        source="alice",
        host_identity="synthetic",
        before={
            "": dict(
                uid=0, gid=0, mode=(root / "data/alice").stat().st_mode & 0o777, size=0, sha256=""
            )
        },
    )
    from sftpwarden.services.recovery_contract import HELPER, data_revision

    with tarfile.open(archive) as packed:
        manifest = json.load(packed.extractfile("manifest.json"))
    plan["scope"] = dict(
        helper=HELPER,
        data_revision=data_revision(manifest["members"]),
        entries=len(manifest["members"]) + 1,
        expanded=10**6,
        metadata=10**6,
    )
    if os.name != "posix":
        with pytest.raises(RuntimeError, match="private"):
            folders.verify_conversion_archive(archive, plan)
        return
    assert (
        folders.verify_conversion_archive(archive, plan)
        == hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    for key in ("helper", "data_revision", "metadata", "expanded", "entries", "ftps"):
        changed = dict(plan["scope"], **{key: 0})
        with pytest.raises(RuntimeError, match="inventory"):
            folders.verify_conversion_archive(archive, {**plan, "scope": changed})
    for key in ("provider", "state", "host_identity", "before", "scope"):
        with pytest.raises(RuntimeError, match="recovery point|inventory"):
            folders.verify_conversion_archive(
                archive, {**plan, key: {} if key == "before" else "drift"}
            )
    with pytest.raises(RuntimeError, match="private"):
        folders.verify_conversion_archive(root / "absent", plan)


@pytest.mark.parametrize("kind", ["yaml", "csv", "sqlite"])
def test_generation_binding_survives_provider_round_trip(local_project_factory, kind):
    from sftpwarden.config import ProviderType
    from sftpwarden.users.policy import folder_id
    from sftpwarden.utils.errors import ProviderError

    root, entry = local_project_factory(provider=ProviderType(kind))
    cfg = load_config(entry.config)
    cfg.shared_folders["team"] = SharedFolder(generation="a" * 32, upload_dir="upload")
    provider = provider_from_config(root, cfg)
    ref = cfg.shared_folders["team"].reference("team")
    provider.write(
        ProviderUsers(
            schema_version=3, users=[SFTPUser(username="alice", shared_folder=ref, disabled=True)]
        )
    )
    assert folder_id(cfg, provider.read().users[0].shared_folder) == "team"
    cfg.shared_folders["team"].generation = "b" * 32
    for old in ("team", ref):
        with pytest.raises(ProviderError, match="generation"):
            folder_id(cfg, old)


def test_raw_metadata_drift_during_capture_prevents_publication(local_project_factory, monkeypatch):
    from sftpwarden.services import backup

    root, entry = local_project_factory()
    cfg = load_config(entry.config)
    provider = provider_from_config(root, cfg)
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    provider.write(users)
    original = backup._write_prepared_archive
    destination = root.parent / "backup.tgz"

    def change_during_capture(**kw):
        raw = provider.read()
        raw.users[0].comment = "changed after review"
        # Simulate an independent editor outside the provider's lock.
        (root / "users.yaml").write_text(raw.model_dump_json())
        original(**kw)

    monkeypatch.setattr(backup, "_write_prepared_archive", change_during_capture)
    with pytest.raises(RuntimeError, match="changed during recovery"):
        write_backup_archive(
            output_path=destination,
            root=root,
            entries=["users.yaml", "sftpwarden.yaml"],
            provider_type="yaml",
            context_name=entry.name,
            include_data=False,
            applied_fingerprint=runtime_fingerprint(
                cfg, effective_users(cfg, provider.read(), datetime.now(UTC))
            ),
        )
    assert not destination.exists()
