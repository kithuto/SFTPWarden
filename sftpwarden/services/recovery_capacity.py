"""Shared archive limits and simultaneous space requirements for maintenance."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sftpwarden.utils.archives import MAX_ARCHIVE_BYTES, MAX_ARCHIVE_MEMBERS, MAX_METADATA_BYTES
from sftpwarden.utils.errors import RuntimeError


@dataclass(frozen=True)
class ArchiveLimits:
    """Inclusive limits of an archive writer or reader."""

    members: int = MAX_ARCHIVE_MEMBERS
    expanded: int = MAX_ARCHIVE_BYTES
    metadata: int = MAX_METADATA_BYTES


def require_capacity(label: str, required: int, available: int) -> None:
    """Report the first failed limit with its scope and available amount."""
    if available < required or available < 0:
        raise RuntimeError(
            f"Recovery limits exceeded. {label} requires {required}, available {available}. "
            "Free space or select a compatible recovery destination before conversion."
        )


def archive_limits(
    entries: int,
    expanded: int,
    metadata: int,
    *,
    writer: ArchiveLimits = ArchiveLimits(),
    reader: ArchiveLimits = ArchiveLimits(),
) -> None:
    """Check totals inclusive of generated metadata against both ends of a transfer."""
    for side, limits in (("writer", writer), ("reader", reader)):
        require_capacity(f"Archive {side} entries", entries, limits.members)
        require_capacity(f"Archive {side} expanded bytes", expanded, limits.expanded)
        require_capacity(f"Archive {side} metadata bytes", metadata, limits.metadata)


def volumes(needs: list[tuple[Path, int, int]]) -> list[dict[str, int]]:
    """Aggregate simultaneous needs, including multiple paths on one volume."""
    totals: dict[int, dict[str, int]] = {}
    try:
        for directory, size, count in needs:
            if (
                not directory.is_dir()
                or directory.is_symlink()
                or not os.access(directory, os.W_OK)
            ):
                raise RuntimeError("Recovery workspace is not an existing writable directory.")
            device = directory.stat().st_dev
            space = os.statvfs(directory)
            if space.f_frsize <= 0 or space.f_files <= 0:
                raise RuntimeError("Recovery capacity is unknown. Use a verifiable filesystem.")
            available = space.f_bavail * space.f_frsize
            row = totals.setdefault(
                device, dict(bytes=0, files=0, free_bytes=available, free_files=space.f_favail)
            )
            row["bytes"] += size + count * max(4096, space.f_frsize)
            row["files"] += count
            row["free_bytes"] = min(row["free_bytes"], available)
            row["free_files"] = min(row["free_files"], space.f_favail)
        for row in totals.values():
            for kind in ("bytes", "files"):
                require_capacity(f"Recovery volume {kind}", row[kind], row["free_" + kind])
    except (OSError, AttributeError):
        raise RuntimeError(
            "Cannot verify recovery capacity. Check the target and temporary directory."
        ) from None
    return list(totals.values())


def administrator_capacity(parent: Path, scope: dict[str, int]) -> list[dict[str, int]]:
    """Allow uncompressed tar/PAX headers, verification and a full restoration."""
    count = scope["entries"]
    size = scope["expanded"]
    bound = size + size // 32 + count * 4096 + scope["metadata"] + 2**20
    return volumes(
        [(parent, bound, 1), (Path(tempfile.gettempdir()), size, count), (parent, size, count)]
    )
