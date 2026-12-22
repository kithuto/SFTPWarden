"""Checked transitions over one administrator-owned context."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import Field, ValidationError, model_validator

from sftpwarden.security.vault import EnvelopeModel, Vault, canonical, revision, token
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError


class Destination(Protocol):
    """Private storage supporting checked replacement across administrators."""

    def read(self) -> bytes:
        """Read a snapshot or return empty bytes for confirmed absence."""
        ...

    def publish(self, previous: bytes, replacement: bytes) -> None:
        """Publish only if the previous snapshot still matches."""
        ...


class Device(EnvelopeModel):
    """Short-lived capability requiring a separate OS credential."""

    owner: str
    expires: int
    wrapped: str = Field(repr=False)


class Event(EnvelopeModel):
    """Bounded operation metadata. Do not copy exceptions or CLI arguments."""

    operation: str = Field(default_factory=token)
    time: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    actor: str = Field(
        default_factory=lambda: str(os.getuid()) if hasattr(os, "getuid") else "local"
    )
    action: str
    account: str = ""
    outcome: str


class Pending(EnvelopeModel):
    """A prepared single-account change survives a provider commit interruption."""

    operation: str = Field(default_factory=token)
    account: str
    before: str
    after: str
    proposed: Vault = Field(repr=False)


class Batch(EnvelopeModel):
    """Fenced global intent. Never part of a live provider projection."""

    operation: str = Field(default_factory=token)
    snapshot: str
    source: str = Field(default="", exclude_if=lambda x: not x)
    target: str = Field(default="", exclude_if=lambda x: not x)
    policy: str = Field(default="", exclude_if=lambda x: not x)
    verifiers: dict[str, str] = Field(repr=False)
    identities: dict[str, str] = Field(default_factory=dict)
    original: dict[str, str] = Field(default_factory=dict, exclude_if=lambda x: not x)
    proposed: Vault | None = Field(default=None, repr=False)


class State(EnvelopeModel):
    """Durable administrative state, with no plaintext credentials."""

    version: Literal[1] = 1
    context: str = Field(default_factory=token, pattern=r"^[a-f0-9]{32}$")
    destination: str = ""
    yaml_ready: bool = False
    mode: Literal["pending", "off", "enabled", "sealed"] = "pending"
    vault: Vault | None = None
    pending: Pending | None = None
    batch: Batch | None = None
    devices: dict[str, Device] = Field(default_factory=dict)
    withdrawn: dict[str, str] = Field(default_factory=dict)
    events: list[Event] = Field(default_factory=list, max_length=128)
    sequence: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def consistent(self) -> State:
        """Reject missing records or cross-generation substitutions."""
        if (self.vault is not None) != (self.mode in {"enabled", "sealed"}):
            raise ValueError("Invalid vault state.")
        if self.mode != "enabled" and (self.devices or self.pending):
            raise ValueError("Unexpected active capability.")
        for vault in (
            self.vault,
            self.pending and self.pending.proposed,
            self.batch and self.batch.proposed,
        ):
            if vault and (
                not self.vault
                or vault.context != self.context
                or vault.generation != self.vault.generation
            ):
                raise ValueError("Unexpected key generation.")
        return self

    @classmethod
    def parse(cls, raw: bytes) -> State:
        """Refuse unreadable state rather than treating it as an empty vault."""
        try:
            parsed = cls.model_validate_json(raw)
            if parsed.model_dump(mode="json") != json.loads(raw):
                raise ValueError
            return parsed
        except (ValidationError, ValueError):
            raise ProviderError(
                "Password manager data is invalid. Inspect recovery material."
            ) from None


def account_revision(user: SFTPUser | None) -> str:
    """Compare complete users during transaction recovery."""
    return hashlib.sha256(canonical(user.model_dump(mode="json") if user else None)).hexdigest()


class Manager:
    """Coordinate audit and credential lifecycle using compare-and-swap storage."""

    def __init__(self, destination: Destination, identity: str = ""):
        self.target = destination
        self.raw = destination.read()
        self.state = State.parse(self.raw) if self.raw else State(destination=identity)
        if self.state.destination != identity:
            raise ProviderError("Password manager belongs to a different destination.")

    @property
    def fingerprint(self) -> str:
        """Bind destructive approval to the entire current snapshot."""
        return hashlib.sha256(self.raw).hexdigest()

    def commit(
        self,
        action: str,
        account: str = "",
        outcome: str = "success",
        *,
        operation: str | None = None,
    ) -> None:
        """Commit both operation and audit event or neither."""
        state = self.state
        state.events = [
            *state.events[-127:],
            Event(action=action, account=account, outcome=outcome, operation=operation or token()),
        ]
        state.sequence += 1
        data = state.model_dump_json().encode()
        State.parse(data)
        try:
            self.target.publish(self.raw, data)
        except Exception:
            self.state = State.parse(self.raw) if self.raw else State(destination=state.destination)
            raise
        self.raw = data

    def current(self, *, sealed: bool = False) -> Vault:
        """Require a usable vault in the selected context."""
        if self.state.vault is None or (self.state.mode != "enabled" and not sealed):
            raise ProviderError("Enable the context password manager first.")
        return self.state.vault

    def unlock(self, secret: str, *, recovery: bool = False, sealed: bool = False) -> bytes:
        """Audit successful and rejected interactive unlocks."""
        action = "recover" if recovery else "unlock"
        try:
            key = self.current(sealed=sealed).unlock(secret, recovery=recovery)
        except ProviderError:
            if self.raw:
                self.commit(action, outcome="denied")
            raise
        self.commit(action, outcome="authorized")
        return key

    def available(self) -> None:
        """Keep prepared credential material until explicitly reconciled."""
        batch = self.state.batch
        if self.state.pending or (batch and (batch.verifiers or batch.proposed)):
            raise ProviderError("Resolve the pending password operation before changing the vault.")

    def batch_review(self, users: ProviderUsers) -> dict[str, list[str]]:
        """Classify a proposal against authoritative identities, independently of admission."""
        from sftpwarden.runtime.folder_delivery import revision as snapshot

        batch = self.state.batch
        if not batch:
            raise ProviderError("No pending global activation.")
        source = snapshot(users) == batch.source
        current = {u.username: u for u in users.users}
        result: dict[str, list[str]] = {"committed": [], "unpublished": [], "conflicts": []}
        for name, verifier in sorted(batch.verifiers.items()):
            user = current.get(name)
            record = batch.proposed.records.get(name) if batch.proposed else None
            if source or (user and revision(user) == batch.original.get(name)):
                result["unpublished"].append(name)
            elif (
                user
                and user.account_id
                and user.account_id == batch.identities.get(name)
                and user.password_scope == "ftp_only"
                and user.ftp_password_hash == verifier
                and (
                    not batch.proposed
                    or (
                        record
                        and record.identity == user.account_id
                        and record.revision == revision(user)
                        and self.state.withdrawn.get(name) != record.revision
                    )
                )
            ):
                result["committed"].append(name)
            else:
                result["conflicts"].append(name)
        return result

    def reconcile_batch(
        self,
        users: ProviderUsers,
        *,
        reviewed: bool = False,
        keep_conflicts: bool = False,
        key: bytes | None = None,
    ) -> None:
        """Preserve issued entries on cancellation without authorizing any transport."""
        batch = self.state.batch
        if not batch:
            return
        review = self.batch_review(users)
        if review["conflicts"] and not reviewed and not keep_conflicts:
            raise ProviderError(
                "Conflicting FTP credentials. "
                "Review 'context password-manager resolve-batch --dry-run'."
            )
        committed = review["committed"]
        partial = bool(batch.proposed and committed and len(committed) != len(batch.verifiers))
        if partial and not keep_conflicts and (not reviewed or not key):
            raise ProviderError("Review partial publication with resolve-batch --dry-run.")
        unresolved = bool((review["conflicts"] and not reviewed) or (partial and not key))
        if batch.proposed and committed and not unresolved:
            if partial:
                assert key
                vault = self.current().model_copy(deep=True)
                vault.verify(key)
                batch.proposed.verify(key)
                for name in committed:
                    vault.records[name] = batch.proposed.records[name]
                vault.sign(key)
                self.state.vault = vault
            else:
                # The authenticated index covers every record. Keep it intact.
                self.state.vault = batch.proposed
            for name in committed:
                self.state.withdrawn.pop(name, None)
        if not unresolved:
            self.state.batch = None
        self.commit(
            "ftp-reconcile",
            outcome="conflict" if unresolved else "resolved",
            operation=batch.operation,
        )

    def install(self, vault: Vault, action: str) -> None:
        """Publish only after protected delivery of the new recovery code."""
        self.available()
        self.state.vault = vault
        self.state.devices.clear()
        self.state.mode = "enabled"
        self.commit(action)
        from sftpwarden.services.devices import cleanup

        cleanup(self)

    def disable(self, *, delete: bool = False) -> None:
        """Seal entries by default. Permanent deletion is a separate confirmation."""
        self.available()
        if delete:
            self.state.vault = None
            self.state.withdrawn.clear()
        self.state.devices.clear()
        self.state.mode = "sealed" if self.state.vault else "off"
        self.commit("delete" if delete else "disable")
        from sftpwarden.services.devices import cleanup

        cleanup(self)

    def status(self, user: SFTPUser) -> dict[str, object]:
        """Distinguish login eligibility, entry freshness and manager availability."""
        record = self.state.vault and self.state.vault.records.get(user.username)
        verifier = user.ftp_password_hash or user.password_hash
        status = "verifier_only" if verifier and not verifier.startswith(("!", "*")) else "none"
        if record:
            current = (
                record.revision == revision(user)
                and self.state.withdrawn.get(user.username) != record.revision
            )
            status = "current" if current else "stale"
        if self.state.pending and self.state.pending.account == user.username:
            status = "unknown"
        return dict(
            manager=self.state.mode,
            username=user.username,
            availability=status,
            scope=user.password_scope or ("account" if verifier else None),
            changed=record.changed if record else None,
            disabled=user.disabled or user.detached,
        )

    def withdraw(self, user: SFTPUser) -> None:
        """Prevent withdrawn records from becoming current on provider rollback."""
        record = self.state.vault and self.state.vault.records.get(user.username)
        if record and record.identity == user.account_id:
            self.state.withdrawn[user.username] = record.revision
            self.commit("withdraw", user.username)

    def disclose(self, key: bytes, user: SFTPUser) -> str:
        """Require a durable authorization record before returning a single value."""
        try:
            if self.status(user)["availability"] != "current":
                raise ProviderError("No current managed password. Enroll or rotate first.")
            result = self.current().reveal(key, user)
            if not result.isprintable():
                raise ProviderError("Refusing terminal control characters. Rotate this password.")
        except ProviderError:
            self.commit("reveal", user.username, "denied")
            raise
        self.commit("reveal", user.username, "authorized")
        return result

    def prepare(self, key: bytes, before: SFTPUser | None, user: SFTPUser, value: str) -> None:
        """Fence the proposed credential before the guarded provider edit."""
        if self.state.pending:
            raise ProviderError("Resume the pending password change before issuing another.")
        if self.state.batch:
            raise ProviderError("Reconcile pending FTP credentials before issuing another.")
        proposed = self.current().model_copy(deep=True)
        proposed.store(key, user, value)
        self.state.pending = Pending(
            account=user.username,
            before=account_revision(before),
            after=account_revision(user),
            proposed=proposed,
        )
        self.commit("issue", user.username, "prepared", operation=self.state.pending.operation)

    def reconcile(self, users: ProviderUsers) -> str:
        """Finish a verified commit or discard an unpublished proposal."""
        pending = self.state.pending
        if not pending:
            return "idle"
        user = next((u for u in users.users if u.username == pending.account), None)
        actual = account_revision(user)
        record = pending.proposed.records.get(pending.account)
        if record and self.state.withdrawn.get(pending.account) == record.revision:
            raise ProviderError("Password operation conflicts with a withdrawn credential.")
        if secrets.compare_digest(actual, pending.after) or (
            user
            and record
            and user.account_id == record.identity
            and revision(user) == record.revision
        ):
            self.state.vault = pending.proposed
            outcome = "committed"
        elif secrets.compare_digest(actual, pending.before):
            outcome = "discarded"
        else:
            raise ProviderError("Password operation conflicts with a newer provider edit.")
        if outcome == "committed":
            self.state.withdrawn.pop(pending.account, None)
        self.state.pending = None
        self.commit("issue", pending.account, outcome, operation=pending.operation)
        return outcome
