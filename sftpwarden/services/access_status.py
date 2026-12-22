"""Compare administrative intent with an independently verified runtime snapshot."""

from __future__ import annotations

from typing import Any

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.contexts import ContextEntry
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.services import credential_target
from sftpwarden.services.folder_target import selected_target
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import folder_id
from sftpwarden.utils.errors import SFTPWardenError


def inspect_access(entry: ContextEntry) -> dict[str, Any]:
    """Return no evidence when the administrative channel is unavailable."""
    try:
        return credential_target.request(selected_target(entry), "inspect")
    except (SFTPWardenError, OSError, ValueError, KeyError):
        return {}


def access_fields(
    config: SFTPWardenConfig, user: SFTPUser, live: dict[str, Any], *, delivered: bool | None = None
) -> dict[str, Any]:
    """Report effective access only with a verified admission receipt."""
    selected = 2 * config.ftp.enable_for_all_users + user.ftp_enabled
    active = live.get("ftp_users")
    observed = live.get("ftp")
    blockers = []
    if user.disabled or user.detached:
        blockers.append("Account is disabled or detached.")
    if selected:
        from sftpwarden.users.policy import ftp_verifier

        if not ftp_verifier(user):
            blockers.append("Missing FTP password.")
        if config.ftp.transport == "off":
            blockers.append("No FTP transport selected.")
    return dict(
        blockers=blockers,
        folder_id=folder_id(config, user.shared_folder) if user.shared_folder else None,
        folder_mode="detached" if user.detached else "shared" if user.shared_folder else "private",
        ftp_requested=bool(selected),
        ftp_source=("none", "user", "global", "both")[selected],
        ftp_effective=user.username in active if isinstance(active, list) else None,
        phase="held"
        if live.get("ftp_held")
        else "unverified"
        if active is None
        else "applied"
        if delivered
        else "pending",
        requires_deploy=bool(live.get("ftp_held"))
        or observed != config.ftp.model_dump()
        or bool(selected and config.ftp.transport == "off"),
        delivered=delivered,
    )


def inventory(
    entry: ContextEntry, config: SFTPWardenConfig, users: ProviderUsers
) -> dict[str, dict[str, Any]]:
    """Inspect one deployment for a complete listing, without per-user round trips."""
    live = inspect_access(entry)
    delivered = revision(users) == live["snapshot"] if "snapshot" in live else None
    return {u.username: access_fields(config, u, live, delivered=delivered) for u in users.users}


def previous_transport(entry: ContextEntry) -> dict[str, Any]:
    """Recover the last verified transport for offline transition checks only."""
    from sftpwarden.runtime.lifecycle import read_json
    from sftpwarden.services.deployment_upgrade import receipt_path

    return read_json(receipt_path(entry))


def guard_grant(
    entry: ContextEntry, config: SFTPWardenConfig, previous: SFTPUser | None, updated: SFTPUser
) -> None:
    """Permit denials and metadata edits during a pending transport change."""
    from sftpwarden.users.policy import ftp_verifier
    from sftpwarden.utils.errors import ProviderError

    if updated.disabled or updated.detached or not ftp_verifier(updated):
        return
    if (
        previous
        and not (previous.disabled or previous.detached)
        and (
            ftp_verifier(previous) == ftp_verifier(updated)
            and (previous.ftp_enabled or not updated.ftp_enabled)
        )
    ):
        return
    previous_policy = previous_transport(entry)
    if not (
        previous_policy.get("ftp_global")
        or updated.ftp_enabled
        or config.ftp.enable_for_all_users
        or (previous and previous.ftp_enabled)
        or config.ftp.transport != "off"
    ):
        return
    live = inspect_access(entry)
    observed = live.get("ftp", {})
    if not observed and previous_policy.get("ftp_transport", "off") != "off":
        raise ProviderError("Cannot verify the active FTP listener. Deploy and retry.")
    if (
        observed.get("transport", "off") != "off"
        and (updated.ftp_enabled or observed.get("enable_for_all_users"))
        and (live.get("ftp_held") or observed != config.ftp.model_dump() or "ftp_users" not in live)
    ):
        raise ProviderError(
            "FTP deployment changed. Deploy the reviewed transport first and retry."
        )
