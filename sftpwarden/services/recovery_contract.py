"""Bind provider bytes, applied policy and retained identities to one recovery point."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.runtime.core import RuntimeState, effective_users
from sftpwarden.runtime.folder_delivery import digest, revision
from sftpwarden.runtime.folders import resolve_history
from sftpwarden.runtime.recovery import STATUS_FILE, validated_metadata
from sftpwarden.services.backup_inventory import Inventory
from sftpwarden.users import ProviderUsers
from sftpwarden.users.policy import folder_id, runtime_fingerprint
from sftpwarden.utils.errors import RuntimeError

FORMAT = 3
HELPER = "recovery-v3"


def receipt(archive: Path, include_data: bool) -> bytes:
    """Bind the helper acknowledgement to the complete private input stream."""
    with archive.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    return f"{HELPER} {int(include_data)} {checksum}\n".encode()


def data_revision(inventory: Inventory) -> str:
    """Compare the complete portable tree, including documents outside the conversion."""
    return digest(
        {
            name: {k: item[k] for k in ("uid", "gid", "mode", "size", "sha256", "type")}
            for name, item in inventory.items()
            if name.startswith("data/")
        }
    )


def seal(document: dict[str, Any]) -> None:
    """Detect accidental revision mixing. Archives still require a trusted source."""
    if document.get("schema_version") == FORMAT:
        document.pop("revision", None)
        document["revision"] = digest(document)


def check_revision(document: dict[str, Any]) -> None:
    """Reject mixed snapshots before modifying or accepting an archive."""
    if document.get("schema_version") == FORMAT and (
        "manager_required" not in document
        or document.get("revision")
        != digest({k: v for k, v in document.items() if k != "revision"})
    ):
        raise RuntimeError("Backup revision mismatch or missing manager record.")


def runtime_evidence(
    state: RuntimeState,
    config: SFTPWardenConfig,
    users: ProviderUsers,
    members: Inventory,
    evaluated: datetime,
    *,
    include_data: bool,
) -> dict[str, Any]:
    """Compare raw provider and time-dependent grants independently."""
    if state.pending or not state.fingerprint or not evaluated.tzinfo:
        raise RuntimeError("Incomplete runtime recovery state.")
    for user in users.users:
        identity = state.users.get(user.username)
        assignment = folder_id(config, user.shared_folder) if user.shared_folder else None
        if (
            not identity
            or identity.shared_folder != assignment
            or identity.detached != user.detached
            or (user.uid is not None and identity.uid != user.uid)
            or (user.gid is not None and identity.gid != user.gid)
            or (user.disabled and not identity.disabled)
        ):
            raise RuntimeError("Provider and retained user identities disagree.")
    resolved = resolve_history(config, users, state)
    applied = runtime_fingerprint(config, effective_users(config, resolved, evaluated))
    if applied != state.fingerprint:
        raise RuntimeError("Recovery policy differs from applied runtime state.")
    required = {"state", "state/state.json", "host_keys"}
    if include_data:
        required.add("data")
    for name, folder in state.folders.items():
        spec = config.shared_folders.get(name)
        if folder.status == "active" and (not spec or spec.upload_dir != folder.upload_dir):
            raise RuntimeError("Shared recovery assignment differs from the configuration.")
        if include_data and folder.status != "destroyed":
            required.add(f"data/{folder.relative_root}/{folder.upload_dir}")
    if not required <= members.keys() or ("data" in members) != include_data:
        raise RuntimeError("Incomplete runtime recovery inventory.")
    selected = {
        n: m
        for n, m in members.items()
        if n.split("/", 1)[0] in {"state", "host_keys", "data"} and n != f"state/{STATUS_FILE}"
    }
    if "state/folder-operation.json" in selected:
        raise RuntimeError("Cannot restore an unfinished folder operation as a clean backup.")
    for name in selected:
        parent = name.rpartition("/")[0]
        if parent and (parent not in selected or selected[parent]["type"] != "directory"):
            raise RuntimeError("Missing or invalid recovery ancestor.")
    validated_metadata(
        selected, state, config, {u.username: u.upload_dir for u in users.users if u.upload_dir}
    )
    keys = {
        n: m["sha256"]
        for n, m in selected.items()
        if n.startswith("host_keys/ssh_host_") and n.endswith("_key")
    }
    if not keys:
        raise RuntimeError("Missing recovery host identity.")
    return dict(
        applied=applied,
        identity=digest(state.to_dict()),
        host_keys=keys,
        inheritance="managed-setgid-v1",
    )


def _verify_host_identity(directory: Path, expected: dict[str, str]) -> None:
    """Derive each public key before allowing replacement of a working server."""
    from sftpwarden.runtime.host_keys import IDENTITY_RECORD, read_keys, validated_key

    keys = read_keys(directory)
    if not keys or {f"host_keys/{name}" for name in keys} != expected.keys():
        raise RuntimeError("Missing or unsupported recovery host identity.")
    record = directory / IDENTITY_RECORD
    if record.exists():
        fingerprints = {
            name: validated_key(name, private, public)[1]
            for name, (private, public) in keys.items()
        }
        if json.loads(record.read_bytes()) != fingerprints:
            raise RuntimeError("Saved host identity differs from the recovered keys.")


def validate_contract(
    root: Path, document: dict[str, Any], config: SFTPWardenConfig, users: ProviderUsers
) -> str:
    """Reconstruct evidence from extracted files before considering a destination."""
    check_revision(document)
    kind = document.get("kind")
    if (
        kind not in ("project", "runtime", "conversion")
        or document.get("helper") != HELPER
        or document.get("provider") != config.provider.type.value
        or document.get("provider_revision") != revision(users)
        or type(document.get("include_data")) is not bool
        or (kind == "conversion" and not document["include_data"])
        or (kind == "conversion") != (document.get("consistency") == "fenced-runtime")
    ):
        raise RuntimeError("Incompatible recovery helper, provider or backup scope.")
    if kind == "project":
        if (
            "runtime" in document
            or "ftps" in document
            or "state/state.json" in document["members"]
            or "state/ftps-recovery.json" in document["members"]
        ):
            raise RuntimeError("Unexpected runtime state in project backup.")
        return "project"
    if not {"state", "host_keys"} <= set(document["entries"]) or (
        document["include_data"] != ("data" in document["entries"])
    ):
        raise RuntimeError("Required runtime recovery roots are absent.")
    try:
        from sftpwarden.runtime.ftp_recovery import MARKER, validate_record

        marker = root / "state" / MARKER
        if config.ftp.tls:
            validate_record(document.get("ftps"), config.ftp.advertised_address)
            if (
                json.loads(marker.read_bytes()) != document["ftps"]
                or config.ftp.tls.recovery_certificate_sha256
            ):
                raise RuntimeError("Inconsistent FTPS recovery identity.")
        elif "ftps" in document or marker.exists():
            raise RuntimeError("Unexpected FTPS recovery identity.")
        evaluated = datetime.fromisoformat(document["created_at"])
        state = RuntimeState.load(root / "state/state.json")
        expected = runtime_evidence(
            state,
            config,
            users,
            document["members"],
            evaluated,
            include_data=document["include_data"],
        )
        _verify_host_identity(root / "host_keys", expected["host_keys"])
    except (ValueError, TypeError, KeyError, OSError):
        raise RuntimeError("Invalid runtime recovery evidence.") from None
    if document.get("runtime") != expected:
        raise RuntimeError("Inconsistent runtime recovery evidence.")
    return str(kind)
