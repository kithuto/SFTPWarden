"""Join a verified management revision to the administrator's private archive."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

from sftpwarden.services.password_manager import Manager, State
from sftpwarden.services.recovery_capacity import archive_limits
from sftpwarden.services.recovery_contract import check_revision, seal
from sftpwarden.utils.archives import MAX_METADATA_BYTES
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import atomic_binary_output


def _archive_checksum(payload: bytes) -> str:
    """Detect corruption of the serialized format-1 state. The vault authenticates its secrets."""
    return hashlib.sha256(payload).hexdigest()


def snapshot(manager: Manager) -> dict[str, Any]:
    """Omit device grants and reject unfinished publication."""
    state = manager.state.model_copy(deep=True)
    if state.pending or (state.batch and state.batch.verifiers):
        raise RuntimeError("Resume the pending password change before taking a backup.")
    state.devices.clear()
    payload = state.model_dump_json()
    return dict(format=1, sha256=_archive_checksum(payload.encode()), payload=payload)


def validate(document: dict[str, Any]) -> State | None:
    """Check completeness before invoking any restore helper."""
    if "password_manager" not in document and "manager_required" not in document:
        return None
    if "password_manager" not in document and document.get("manager_required") == "absent":
        return None
    data = document.get("password_manager")
    if (
        not isinstance(data, dict)
        or data.get("format") != 1
        or not isinstance(data.get("payload"), str)
    ):
        raise RuntimeError("Incomplete password manager recovery material.")
    payload = data["payload"].encode()
    if _archive_checksum(payload) != data.get("sha256"):
        raise RuntimeError("Incomplete password manager recovery material.")
    state = State.parse(payload)
    if (
        state.devices
        or state.pending
        or (state.batch and state.batch.verifiers)
        or state.mode != document.get("manager_required")
    ):
        raise RuntimeError("Inconsistent password manager recovery revision.")
    return state


def rewrite(
    source: Path, output: Path, manager: Manager | None, *, owner: tuple[int, int] | None = None
) -> None:
    """Stream without extraction. Strip administrative material for a runtime restore."""
    found = False
    if manager:
        from sftpwarden.services.recovery_capacity import volumes

        overhead = len(json.dumps(snapshot(manager)).encode()) + 65536
        volumes([(output.parent, source.stat().st_size + overhead, 1)])
    with (
        tarfile.open(source, "r:gz") as original,
        atomic_binary_output(output, owner=owner) as out,
        tarfile.open(fileobj=out, mode="w:gz") as archive,
    ):
        for member in original:
            data = original.extractfile(member) if member.isfile() else None
            if member.name == "manifest.json":
                if found or data is None or member.size > MAX_METADATA_BYTES:
                    raise RuntimeError("Invalid archive manifest.")
                found = True
                document = json.load(data)
                check_revision(document)
                if manager:
                    document["password_manager"] = snapshot(manager)
                    document["manager_required"] = manager.state.mode
                    validate(document)
                else:
                    validate(document)
                    document.pop("password_manager", None)
                    document["manager_required"] = "absent"
                seal(document)
                payload = json.dumps(document, sort_keys=True).encode()
                member.size = len(payload)
                members = document["members"]
                archive_limits(
                    len(members) + 1,
                    sum(int(m["size"]) for m in members.values()) + member.size,
                    member.size,
                )
                data = io.BytesIO(payload)
            archive.addfile(member, data)
        if not found:
            raise RuntimeError("Missing recovery manifest.")
        if manager:
            if manager.target.read() != manager.raw:
                raise RuntimeError("Manager changed during capture. Retry the backup.")
            manager.commit("backup")


def restore(manager: Manager, state: State | None, *, dry: bool) -> None:
    """Import an encrypted revision only into a fresh or identical destination."""
    if manager.raw:
        if state is None:
            if manager.state.vault:
                raise RuntimeError("Legacy restore cannot overwrite a live password manager.")
            return
        if (
            manager.state.context != state.context
            or manager.state.vault != state.vault
            or manager.state.withdrawn != state.withdrawn
            or manager.state.pending is not None
            or (manager.state.mode != state.mode or manager.state.batch != state.batch)
        ):
            raise RuntimeError("A different manager exists. Restore into a fresh destination.")
    if state is None or dry:
        return
    if not manager.raw:
        manager.state = state.model_copy(
            deep=True, update={"destination": manager.state.destination}
        )
    manager.state.devices.clear()
    manager.commit("restore")
    from sftpwarden.services.devices import cleanup

    cleanup(manager)
