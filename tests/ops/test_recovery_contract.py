"""Recovery scope, provenance and owner checks across archive boundaries."""

import json
import tarfile

import pytest

from sftpwarden.config import default_project_config
from sftpwarden.runtime.core import RuntimeState, RuntimeUserState
from sftpwarden.services.backup import create_backup, safe_extract
from sftpwarden.services.backup_manifest import validate_backup_manifest
from sftpwarden.utils.errors import RuntimeError


def test_project_manifest_rejects_mixed_revision(local_project_factory, tmp_path):
    _, entry = local_project_factory()
    output = tmp_path / "project.tgz"
    create_backup(context_name=entry.name, output=str(output))
    root = tmp_path / "stage"
    root.mkdir()
    with tarfile.open(output) as archive:
        headers = safe_extract(archive, root, private_staging=True)
    path = root / "manifest.json"
    document = json.loads(path.read_bytes())
    assert document["schema_version"] == 3
    assert validate_backup_manifest(root, headers).kind == "project"
    path.write_text(json.dumps(dict(document, context="another")))
    with pytest.raises(RuntimeError, match="revision"):
        validate_backup_manifest(root, headers)


def test_private_recovery_rejects_writable_nested_ancestor():
    from sftpwarden.runtime.recovery import validated_metadata

    config = default_project_config("files")
    config.isolation.upload_dir = "inbound/documents"
    state = RuntimeState(users={"alice": RuntimeUserState(uid=2001, gid=2001)})
    directory = dict(type="directory", size=0, mode=0o755, uid=0, gid=0, sha256="")
    for change in (dict(uid=2001, gid=2001), dict(mode=0o775)):
        with pytest.raises(RuntimeError, match="ancestor"):
            validated_metadata({"data/alice/inbound": {**directory, **change}}, state, config)


def test_recovery_identity_requires_matching_chain_or_explicit_leaf(tmp_path, monkeypatch):
    from sftpwarden.config.access import FTPConfig, FTPReferences
    from sftpwarden.runtime import ftp_recovery as tls

    marker = tmp_path / tls.MARKER
    cfg = FTPConfig(
        transport="explicit_tls",
        host="127.0.0.1",
        advertised_address="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35005,
        tls=FTPReferences(certificate_ref="certificate", private_key_ref="key"),
    )
    original = dict(endpoint="127.0.0.1", chain=["a" * 64, "b" * 64])
    assert tls.verify(cfg, tmp_path) is None
    for invalid in (
        {},
        dict(original, chain=[]),
        dict(original, chain=["abc"]),
        dict(original, endpoint="other"),
    ):
        marker.write_text(json.dumps(invalid))
        with pytest.raises(RuntimeError, match="Invalid FTPS"):
            tls.verify(cfg, tmp_path)
    marker.write_text(json.dumps(original))
    with pytest.raises(RuntimeError, match="listener"):
        tls.verify(FTPConfig(), tmp_path)
    current = original.copy()
    monkeypatch.setattr(tls, "identity", lambda _: current)
    assert tls.verify(cfg, tmp_path) == marker
    for chain in (["a" * 64], ["c" * 64, "b" * 64]):
        current["chain"] = chain
        with pytest.raises(RuntimeError, match="changed"):
            tls.verify(cfg, tmp_path)
    cfg.tls.recovery_certificate_sha256 = "d" * 64
    with pytest.raises(RuntimeError, match="changed"):
        tls.verify(cfg, tmp_path)
    cfg.tls.recovery_certificate_sha256 = "c" * 64
    assert tls.verify(cfg, tmp_path) == marker and marker.exists()


def test_shared_metadata_only_empty_recovery(local_project_factory, tmp_path):
    from sftpwarden.config import load_config, write_config
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.services.backup import restore_backup

    _, entry = local_project_factory()
    config = load_config(entry.config)
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    write_config(entry.config, config)
    path = tmp_path / "shared.tgz"
    create_backup(context_name=entry.name, output=str(path))
    warnings = []
    with pytest.raises(RuntimeError, match="empty destination"):
        restore_backup(
            context_name=entry.name, backup_path=str(path), dry_run=True, warn=warnings.append
        )
    target = tmp_path / "fresh"
    restore_backup(
        context_name=None, backup_path=str(path), target_root=str(target), warn=warnings.append
    )
    assert len(warnings) == 2 and all("--include-data" in text for text in warnings)
    assert not (target / "data").exists()
    config.shared_folders.clear()
    write_config(entry.config, config)
    current = tmp_path / "current.tgz"
    create_backup(context_name=entry.name, output=str(current))
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    write_config(entry.config, config)
    with pytest.raises(RuntimeError, match="empty destination"):
        restore_backup(context_name=entry.name, backup_path=str(current), dry_run=True)


def test_receipt_is_bound_to_archive_and_requested_scope(tmp_path):
    from sftpwarden.services.recovery_contract import receipt

    archive = tmp_path / "data"
    archive.write_bytes(b"first")
    value = receipt(archive, True)
    assert value != receipt(archive, False)
    archive.write_bytes(b"second")
    assert value != receipt(archive, True)


def test_export_rejects_source_alias_and_loss(local_project_factory, tmp_path, monkeypatch):
    from sftpwarden.services import provider_transfer as transfer
    from sftpwarden.utils.errors import ProviderError

    root, entry = local_project_factory()
    original = root / "users.yaml"
    saved = original.read_bytes()
    target = tmp_path / "alias"
    target.hardlink_to(original)
    for path in (original, target, entry.config):
        with pytest.raises(ProviderError, match="separate"):
            transfer.export_provider_users(
                context_name=entry.name, config_path=None, output=str(path), fmt="json"
            )
    assert saved == original.read_bytes()
    monkeypatch.setattr(transfer, "deserialize_users", lambda *_: None)
    with pytest.raises(ProviderError, match="lose"):
        transfer.export_provider_users(
            context_name=entry.name, config_path=None, output=str(target), fmt="json"
        )
    assert saved == original.read_bytes()


def test_runtime_evidence_requires_usable_identity(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from sftpwarden.runtime import host_keys
    from sftpwarden.runtime.folder_delivery import revision
    from sftpwarden.services import recovery_contract as contract
    from sftpwarden.users import ProviderUsers, SFTPUser
    from sftpwarden.users.policy import runtime_fingerprint

    config = default_project_config("files")
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    from sftpwarden.runtime.core import effective_users

    now = datetime.now(UTC)
    fingerprint = runtime_fingerprint(config, effective_users(config, users, now))
    state = RuntimeState({"alice": RuntimeUserState(1500, 1500, True)}, fingerprint=fingerprint)
    directory = dict(type="directory", size=0, mode=0o700, uid=0, gid=0, sha256="")
    file = dict(directory, type="file", sha256="0" * 64, size=1)
    members = {
        "host_keys": directory,
        "state": directory,
        "state/state.json": file,
        "host_keys/ssh_host_ed25519_key": file,
    }

    def evidence():
        return contract.runtime_evidence(state, config, users, members, now, include_data=False)

    doc = dict(
        schema_version=3,
        helper=contract.HELPER,
        kind="runtime",
        provider="yaml",
        manager_required="absent",
        provider_revision=revision(users),
        entries=["state", "host_keys"],
        created_at=now.isoformat(),
        include_data=False,
        members=members,
        runtime=evidence(),
    )
    (tmp_path / "host_keys").mkdir()
    (tmp_path / "state").mkdir()
    state.save(tmp_path / "state/state.json")

    def check(**changes):
        item = {**doc, **changes}
        contract.seal(item)
        return contract.validate_contract(tmp_path, item, config, users)

    with pytest.raises(RuntimeError, match="host identity"):
        check()
    monkeypatch.setattr(
        host_keys, "read_keys", lambda _: {"ssh_host_ed25519_key": (b"private", b"key")}
    )
    monkeypatch.setattr(host_keys, "validated_key", lambda *a: (b"key", "verified"))
    path = tmp_path / "host_keys" / host_keys.IDENTITY_RECORD
    path.write_text("{}")
    with pytest.raises(RuntimeError, match="host identity"):
        check()
    path.write_text(json.dumps({"ssh_host_ed25519_key": "verified"}))
    assert check() == "runtime"
    for mutation in (
        dict(helper="old"),
        dict(kind="conversion"),
        dict(entries=["state"]),
        dict(runtime={}),
        dict(created_at="invalid"),
        dict(ftps={}),
        dict(kind="project"),
    ):
        with pytest.raises(RuntimeError):
            check(**mutation)
    for name in ("state/folder-operation.json", "state/missing/child", "data"):
        members[name] = file
        with pytest.raises(RuntimeError):
            evidence()
        del members[name]
    state.users["alice"].disabled = False
    with pytest.raises(RuntimeError, match="identities"):
        evidence()
    state.users["alice"].disabled = True
    state.fingerprint = "stale"
    with pytest.raises(RuntimeError, match="policy"):
        evidence()
    state.pending = True
    with pytest.raises(RuntimeError, match="Incomplete"):
        evidence()
