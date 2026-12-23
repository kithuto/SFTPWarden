"""Credential review and guarded publication shared by account and FTP workflows."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from passlib.hash import sha512_crypt

from sftpwarden.config import SFTPWardenConfig, load_config
from sftpwarden.providers.base import BaseProvider
from sftpwarden.security.passwords import hash_password
from sftpwarden.security.vault import canonical, token
from sftpwarden.security.vault import revision as credential_revision
from sftpwarden.services.password_manager import Batch, Manager
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import ftp_verifier
from sftpwarden.users.service import find_user
from sftpwarden.utils.errors import ProviderError


@dataclass(frozen=True)
class Review:
    """A redacted, repeatable preflight over one desired and deployed snapshot."""

    revision: str
    affected: tuple[str, ...]
    account_ids: dict[str, str | None]
    missing: tuple[str, ...]
    blockers: tuple[str, ...]
    transport: str
    deployed_global: bool | None
    desired_global: bool


def review(
    config: SFTPWardenConfig,
    users: ProviderUsers,
    applied: SFTPWardenConfig | None = None,
    *,
    target: str | None = None,
) -> Review:
    """Evaluate every active selection before requesting input."""
    active = sorted(
        (
            u
            for u in users.users
            if not u.disabled
            and not u.detached
            and (
                u.username == target if target else u.ftp_enabled or config.ftp.enable_for_all_users
            )
        ),
        key=lambda u: u.username,
    )
    missing = tuple(u.username for u in active if not ftp_verifier(u))
    blockers = []
    if users.schema_version != 3:
        blockers.append("Migrate the provider to schema v3.")
    if config.provider.query and (missing or target):
        blockers.append("Custom query is read-only. Provision credentials upstream.")
    for user in active:
        if (
            user.username in missing
            and user.password_hash
            and not user.password_hash.startswith(("!", "*"))
        ):
            blockers.append(f"Rotate the unsupported account password for {user.username} first.")
    digest = hashlib.sha256(
        canonical(
            config.model_dump(mode="json"),
            users.model_dump(mode="json"),
            applied.ftp.model_dump() if applied else None,
        )
    ).hexdigest()
    return Review(
        digest,
        tuple(u.username for u in active),
        {u.username: u.account_id for u in active},
        missing,
        tuple(blockers),
        config.ftp.transport,
        applied.ftp.enable_for_all_users if applied else None,
        config.ftp.enable_for_all_users,
    )


def credential(user: SFTPUser, verifier: str, *, ftp: bool = False) -> SFTPUser:
    """Keep account and FTP-only credentials mutually exclusive across updates."""
    if (
        ftp
        and user.password_hash
        and not user.password_hash.startswith(("!", "*"))
        and not ftp_verifier(user)
    ):
        raise ProviderError("Rotate the unsupported account password before enabling FTP.")
    restricted = user.password_scope == "ftp_only" or (ftp and not ftp_verifier(user))
    return user.model_copy(
        update=dict(
            account_id=user.account_id or token(),
            password_scope="ftp_only" if restricted else "account",
            password_hash=None if restricted else verifier,
            ftp_password_hash=verifier if restricted else None,
        )
    )


def verify_known(user: SFTPUser, value: str) -> None:
    """Accept only a known supplied credential matching a supported current record."""
    verifier = ftp_verifier(user)
    if verifier and not (
        verifier.startswith("$6$rounds=") and int(verifier.split("$")[2][7:]) > 1_000_000
    ):
        try:
            if sha512_crypt.verify(value, verifier):
                return
        except ValueError:
            pass
    raise ProviderError("Cannot verify that password. Rotate it through the authoritative writer.")


@dataclass(repr=False)
class Issuance:
    """Ephemeral authorization for a single provider revision and managed write."""

    manager: Manager
    key: bytes | None
    value: str = field(repr=False)
    snapshot: ProviderUsers

    def prepare(self, users: ProviderUsers, replacement: SFTPUser) -> None:
        """Abort rather than publishing an unrecorded credential."""
        if self.snapshot != users or self.manager.target.read() != self.manager.raw:
            raise ProviderError("Credential inputs changed during review.")
        if self.manager.state.mode == "pending":
            raise ProviderError("Choose whether to enable the password manager first.")
        if self.manager.state.mode == "enabled":
            if self.key is None or not replacement.account_id:
                raise ProviderError("Managed issuance requires unlock and a permanent account ID.")
            before = next((u for u in users.users if u.username == replacement.username), None)
            self.manager.reconcile_batch(users)
            self.manager.prepare(self.key, before, replacement, self.value)

    def complete(self, users: ProviderUsers) -> None:
        """Reconcile against the actual write result before reporting completion."""
        if self.key is not None and self.manager.reconcile(users) != "committed":
            raise ProviderError("Credential publication did not complete.")


def stage_global(
    manager: Manager,
    key: bytes | None,
    config: SFTPWardenConfig,
    users: ProviderUsers,
    plan: Review,
    values: dict[str, str],
) -> None:
    """Keep an entire activation generation outside provider and runtime until joint admission."""
    if plan.blockers or set(values) != set(plan.missing) or not config.ftp.enable_for_all_users:
        raise ProviderError("Incomplete FTP activation preflight.")
    if manager.state.pending:
        raise ProviderError("Resolve the pending password change first.")
    manager.reconcile_batch(users)
    batch = Batch(snapshot=plan.revision, verifiers={})
    if values and manager.state.mode == "pending":
        raise ProviderError("Select a password manager policy first.")
    if values and manager.state.mode == "enabled":
        if not key:
            raise ProviderError("Unlock the password manager first.")
        batch.proposed = manager.current().model_copy(deep=True)
    for name, value in values.items():
        verifier = hash_password(value)
        original = find_user(users, name)
        batch.original[name] = credential_revision(original)
        user = credential(original, verifier, ftp=True)
        batch.verifiers[name] = verifier
        assert user.account_id
        batch.identities[name] = user.account_id
        if key and batch.proposed:
            batch.proposed.store(key, user, value)
    from sftpwarden.runtime.folder_delivery import revision

    batch.source = revision(users)
    batch.policy = activation_policy(config)
    batch.target = revision(batch_users(users, batch))
    manager.state.batch = batch
    manager.commit("ftp-activation", outcome="staged", operation=batch.operation)


def compare_source(
    config_path: Path, config: SFTPWardenConfig, provider: BaseProvider, users: ProviderUsers
) -> None:
    """Require the reviewed project and complete provider to remain current."""
    if load_config(config_path) != config or provider.read() != users:
        raise ProviderError("Configuration or provider changed during credential review.")


def activation_policy(config: SFTPWardenConfig) -> str:
    """Bind the plan to project inputs across the managed directory migration."""
    from pathlib import PurePosixPath

    from sftpwarden.config import FILE_PROVIDER_TYPES, DeployTarget
    from sftpwarden.runtime.folder_delivery import digest
    from sftpwarden.services.kubernetes_identity import pin_context
    from sftpwarden.utils.images import official_image

    if config.deploy.target == DeployTarget.KUBERNETES:
        config = pin_context(config)
    data = config.model_dump(mode="json")
    if official_image(config.docker.image):
        data["docker"]["image"] = "managed"
    if config.provider.type in FILE_PROVIDER_TYPES:
        data["provider"]["path"] = PurePosixPath(config.provider.path).name
    return digest(data)


def batch_users(users: ProviderUsers, batch: Batch) -> ProviderUsers:
    """Build the complete replacement in memory without touching any live source."""
    proposed = users.model_copy(deep=True)
    for index, user in enumerate(proposed.users):
        if user.username in batch.verifiers:
            updated = credential(user, batch.verifiers[user.username], ftp=True)
            updated.account_id = batch.identities[user.username]
            proposed.users[index] = updated
    return proposed
