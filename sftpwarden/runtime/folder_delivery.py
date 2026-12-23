"""Prevent queued watcher or projected Pod input from undoing maintenance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from sftpwarden.runtime.lifecycle import atomic_json
from sftpwarden.users import ProviderUsers
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import reject_symlink

OPERATION = "folder-operation.json"
HISTORY = "folder-delivery.json"


def digest(value: Any) -> str:
    """Hash a canonical JSON value."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def revision(users: ProviderUsers) -> str:
    """Include all stored credentials and metadata in the approval."""
    return digest(users.model_dump(mode="json"))


def history(directory: Path) -> dict[str, Any]:
    """Never infer absence from a corrupt transition record."""
    path = directory / HISTORY
    reject_symlink(path)
    if not path.exists():
        return {"old": [], "current": ""}
    data = json.loads(path.read_bytes())
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("old"), list)
        or not data.get("current")
    ):
        raise RuntimeError("Invalid folder delivery history.")
    return data


def remember(directory: Path, previous: str, current: str) -> None:
    """Reject superseded snapshots until explicitly selected by a later operation."""
    if previous != current:
        old = set(history(directory)["old"])
        old.add(previous)
        old.discard(current)
        atomic_json(directory / HISTORY, dict(old=sorted(old), current=current))


def check_delivery(directory: Path, incoming: str) -> None:
    """Reject stale watcher uploads before replacing the live provider."""
    if (directory / OPERATION).exists() or incoming in history(directory)["old"]:
        raise RuntimeError("Provider delivery conflicts with folder maintenance.")


def retain_provider(
    directory: Path, destination: Path, users: ProviderUsers, fmt: Literal["yaml", "csv"]
) -> bool:
    """Protect the newer PVC through Pod restarts with a stale projected provider."""
    from sftpwarden.providers.documents import parse_provider_document

    if (directory / OPERATION).exists():
        # The runtime will validate both sides against the pending journal.
        return True
    data = history(directory)
    if revision(users) not in data["old"]:
        return False
    if (
        not destination.is_file()
        or revision(parse_provider_document(destination.read_text(), fmt)) != data["current"]
    ):
        raise RuntimeError("Cannot verify the retained provider. Deploy current configuration.")
    return True
