"""Shared policy for provider validation, previews and runtime planning."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.users.models import ProviderUsers, SFTPUser
from sftpwarden.users.service import users_fingerprint
from sftpwarden.utils.errors import ProviderError


@dataclass(frozen=True)
class AccessPolicy:
    """Expose effective decisions without returning credential material."""

    active: bool
    root_id: str | None
    upload_dir: str | None
    uid: int | None
    gid: int | None
    groups: tuple[str, ...]
    ssh_keys: tuple[str, ...]
    ssh_password: bool
    ftp_source: str
    ftp_denial: str | None

    @property
    def ftp_allowed(self) -> bool:
        """Return whether every FTP requirement was met."""
        return self.ftp_denial is None


def folder_id(config: SFTPWardenConfig, reference: str) -> str:
    """Resolve a current provider binding, never a stale display name."""
    for name, folder in config.shared_folders.items():
        if reference == folder.reference(name):
            return name
    raise ProviderError("Unknown shared folder or stale generation.")


def canonical_user(
    user: SFTPUser, config: SFTPWardenConfig | None, *, previous: SFTPUser | None = None
) -> SFTPUser:
    """Resolve inheritance before applying private defaults or writing a provider."""
    if previous:
        if previous.account_id and previous.account_id != user.account_id:
            raise ProviderError("An existing account identity cannot be removed or replaced.")
        if previous.password_scope == "ftp_only" and user.password_scope != "ftp_only":
            raise ProviderError("Changing FTP-only scope requires explicit credential replacement.")
        if previous.detached and user.shared_folder and not user.disabled:
            raise ProviderError("Assign a detached account while disabled before re-enabling it.")
        if (previous.shared_folder or previous.detached) and not user.shared_folder:
            return user.model_copy(update={"detached": True, "disabled": True, "upload_dir": None})
    if not user.shared_folder:
        return user
    if config is None:
        if user.upload_dir is not None:
            raise ProviderError("A project is required to verify a shared path.")
        return user
    folder = config.shared_folders[folder_id(config, user.shared_folder)]
    if user.upload_dir not in (None, folder.upload_dir):
        raise ProviderError("Conflicting shared upload directory.")
    return user.model_copy(update={"upload_dir": None})


def canonical_users(
    users: ProviderUsers, config: SFTPWardenConfig | None, *, previous: ProviderUsers | None = None
) -> ProviderUsers:
    """Resolve all bindings before validating or publishing a replacement."""
    if previous:
        names = {u.account_id: u.username for u in previous.users if u.account_id}
        if any(u.account_id in names and names[u.account_id] != u.username for u in users.users):
            raise ProviderError("An account identity cannot be transferred to another username.")
    if users.schema_version < 3:
        if previous and previous.schema_version == 3:
            raise ProviderError("Cannot downgrade schema v3.")
        if previous:
            ids = {u.username: u.account_id for u in previous.users if u.account_id}
            if any(u.username in ids and ids[u.username] != u.account_id for u in users.users):
                raise ProviderError("An existing account identity cannot be removed or replaced.")
        return users
    old = {u.username: u for u in previous.users} if previous else {}
    return ProviderUsers(
        schema_version=3,
        users=[canonical_user(u, config, previous=old.get(u.username)) for u in users.users],
    )


def ftp_verifier(user: SFTPUser) -> str | None:
    """Accept only complete, unlocked records qualified with the Alpine PAM service."""
    value = user.ftp_password_hash if user.password_scope == "ftp_only" else user.password_hash
    if value and re.fullmatch(
        r"\$6\$(?:rounds=[1-9][0-9]{3,8}\$)?[./a-zA-Z0-9]{0,16}\$[./a-zA-Z0-9]{86}",
        value,
    ):
        return value
    return None


def resolve_access(
    config: SFTPWardenConfig,
    user: SFTPUser,
    *,
    now: datetime,
    previous: SFTPUser | None = None,
    uid: int | None = None,
    gid: int | None = None,
    root_valid: bool = True,
    transport_ready: bool = False,
) -> AccessPolicy:
    """Resolve one validated snapshot. Only public key fingerprints leave this boundary."""
    user = canonical_user(user, config, previous=previous)
    active = not user.disabled and not user.detached
    root = f"private:{user.username}"
    path = user.upload_dir
    if user.shared_folder:
        name = folder_id(config, user.shared_folder)
        root = f"shared:{name}"
        path = config.shared_folders[name].upload_dir
    valid = root_valid and not user.detached
    groups: tuple[str, ...] = (config.server.group,) if active and valid else ()
    if user.shared_folder and groups:
        groups += (root,)
    source = ("none", "user", "global", "both")[
        2 * config.ftp.enable_for_all_users + user.ftp_enabled
    ]
    password = user.ftp_password_hash if user.password_scope == "ftp_only" else user.password_hash
    usable = bool(password and not password.startswith(("!", "*")))
    denial = None
    if not active:
        denial = "inactive"
    elif not valid:
        denial = "invalid_root"
    elif source == "none":
        denial = "not_selected"
    elif not ftp_verifier(user):
        denial = "no_password"
    elif config.ftp.transport == "off":
        denial = "transport_off"
    elif not transport_ready:
        denial = "pending_deploy"
    return AccessPolicy(
        active,
        root if valid else None,
        path if valid else None,
        uid or user.uid,
        gid or user.gid,
        groups,
        tuple(k.fingerprint or "" for k in user.active_keys(now))
        if active and valid and config.auth.allow_public_key
        else (),
        active
        and valid
        and config.auth.allow_password
        and usable
        and user.password_scope != "ftp_only",
        source,
        denial,
    )


def deployed_policy(config: SFTPWardenConfig, user: SFTPUser | None = None) -> str:
    """Bind policy to the deployment, limiting per-user changes to applicable folders."""
    folders = {
        k: v.model_dump()
        for k, v in config.shared_folders.items()
        if user is None or v.reference(k) == user.shared_folder
    }
    if not folders and not config.ftp.enable_for_all_users and config.ftp.transport == "off":
        return ""
    return json.dumps(
        [folders, config.ftp.model_dump(), config.auth.model_dump(), config.server.group],
        sort_keys=True,
    )


def runtime_fingerprint(config: SFTPWardenConfig, users: ProviderUsers) -> str:
    """Combine provider policy with the relevant deployed settings."""
    digest = users_fingerprint(users)
    policy = deployed_policy(config)
    return hashlib.sha256((digest + policy).encode()).hexdigest() if policy else digest
