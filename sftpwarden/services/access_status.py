"""Compare administrative intent with an independently verified runtime snapshot."""

from __future__ import annotations

from pathlib import Path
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
    effective = user.username in active if isinstance(active, list) else None
    requires_deploy = (
        bool(live.get("ftp_held"))
        or observed != config.ftp.model_dump()
        or bool(selected and config.ftp.transport == "off")
    )
    phase = "pending"
    if live.get("ftp_held"):
        phase = "held"
    elif (
        effective is None
        or observed is None
        or delivered is None
        or live.get("ftp_held") is not False
        or not isinstance(live.get("applied"), bool)
    ):
        phase = "unverified"
    elif (
        delivered
        and live.get("applied") is True
        and not requires_deploy
        and effective == (bool(selected) and not blockers)
    ):
        phase = "applied"
    return dict(
        blockers=blockers,
        folder_id=folder_id(config, user.shared_folder) if user.shared_folder else None,
        folder_mode="detached" if user.detached else "shared" if user.shared_folder else "private",
        ftp_requested=bool(selected),
        ftp_source=("none", "user", "global", "both")[selected],
        ftp_effective=effective,
        phase=phase,
        requires_deploy=requires_deploy,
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
    entry: ContextEntry,
    config: SFTPWardenConfig,
    previous: SFTPUser | None,
    updated: SFTPUser,
    *,
    snapshot: str | None = None,
) -> None:
    """Permit denials and metadata edits during a pending transport change."""
    guard_changes(entry, config, [(previous, updated)], snapshot=snapshot)


def guard_transfer(
    entry: ContextEntry,
    config: SFTPWardenConfig,
    current: ProviderUsers,
    replacement: ProviderUsers,
) -> None:
    """Review the canonical destination diff with a single inspection per transaction."""
    if replacement.schema_version == 3:
        old = {u.username: u for u in current.users}
        guard_changes(
            entry,
            config,
            [(old.get(u.username), u) for u in replacement.users if old.get(u.username) != u],
            snapshot=revision(current),
        )


def retained_target(root: Path) -> bool:
    """Treat retained identity or shared storage as evidence of a prior installation."""
    for path in (root / "state", root / "host_keys"):
        if path.is_symlink() or (path.exists() and any(path.iterdir())):
            return True
    data = root / "data"
    return data.is_symlink() or (data / ".shared").exists() or (data / ".shared").is_symlink()


def guard_changes(
    entry: ContextEntry,
    config: SFTPWardenConfig,
    changes: list[tuple[SFTPUser | None, SFTPUser]],
    *,
    snapshot: str | None,
) -> None:
    """Check all newly acquired rights before any write or sync."""
    from sftpwarden.users.policy import ftp_verifier
    from sftpwarden.utils.errors import ProviderError

    folders = set()
    individual = False
    credentials = False
    for previous, updated in changes:
        if updated.disabled or updated.detached:
            continue
        old = previous if previous and not (previous.disabled or previous.detached) else None
        if old and old.account_id and old.account_id != updated.account_id:
            old = None
        if updated.shared_folder and (not old or old.shared_folder != updated.shared_folder):
            folders.add(folder_id(config, updated.shared_folder))
        if ftp_verifier(updated) and (
            not old
            or ftp_verifier(old) != ftp_verifier(updated)
            or old.password_scope != updated.password_scope
            or (not old.ftp_enabled and updated.ftp_enabled)
        ):
            credentials = True
            individual |= updated.ftp_enabled
    if not folders and not credentials:
        return
    previous_policy = previous_transport(entry)
    check_ftp = credentials and (
        previous_policy.get("ftp_global")
        or previous_policy.get("status") == "pending"
        or individual
        or config.ftp.enable_for_all_users
        or config.ftp.transport != "off"
    )
    if not folders and not check_ftp:
        return
    live = inspect_access(entry)
    if folders:
        seen = live or previous_policy or retained_target(Path(entry.root))
        if not seen and (entry.remote or config.deploy.target.value == "kubernetes"):
            from sftpwarden.services.deployment_upgrade import deployed_version

            seen = bool(deployed_version(entry, config=config))
        if seen and (
            live.get("applied") is not True
            or (snapshot and live.get("snapshot") != snapshot)
            or any(
                live.get("folders", {}).get(name) != config.shared_folders[name].model_dump()
                for name in folders
            )
        ):
            raise ProviderError(
                "Cannot verify the deployed shared folder. Deploy its definition and retry."
            )
    if not check_ftp:
        return
    observed = live.get("ftp", {})
    if not observed and (
        previous_policy.get("ftp_transport", "off") != "off"
        or previous_policy.get("status") == "pending"
        or (not previous_policy and bool(getattr(entry, "remote", None)) and not entry.config)
        or (not previous_policy and bool(live))
    ):
        raise ProviderError("Cannot verify the active FTP listener. Deploy and retry.")
    if (
        observed.get("transport", "off") != "off"
        and (individual or observed.get("enable_for_all_users") or config.ftp.enable_for_all_users)
        and (
            live.get("ftp_held") is not False
            or observed != config.ftp.model_dump()
            or not isinstance(live.get("ftp_users"), list)
            or live.get("applied") is not True
            or (snapshot and live.get("snapshot") != snapshot)
        )
    ):
        raise ProviderError(
            "FTP deployment changed. Deploy the reviewed transport first and retry."
        )
