"""Versioned password envelopes for the management CLI only."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime
from typing import Literal, Self

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from pydantic import BaseModel, ConfigDict, Field

from sftpwarden.users import SFTPUser
from sftpwarden.utils.errors import ProviderError


def token() -> str:
    """Allocate an independent record identifier."""
    return secrets.token_hex(16)


def encoded(value: bytes) -> str:
    """Encode binary envelope fields for storage."""
    return base64.b64encode(value).decode("ascii")


def decoded(value: str) -> bytes:
    """Reject malformed or noncanonical envelope fields."""
    try:
        raw = base64.b64decode(value, validate=True)
        if encoded(raw) == value:
            return raw
    except ValueError:
        pass
    raise ProviderError("Invalid password manager envelope.")


def canonical(*parts: object) -> bytes:
    """Bind typed, unambiguous fields as authenticated data."""
    return json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()


def seal(key: bytes, data: bytes, aad: bytes) -> str:
    """Encrypt a value under a fresh random nonce."""
    nonce = secrets.token_bytes(12)
    return encoded(nonce + AESGCM(key).encrypt(nonce, data, aad))


def unseal(key: bytes, envelope: str, aad: bytes) -> bytes:
    """Return only authenticated plaintext."""
    raw = decoded(envelope)
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], aad)
    except (ValueError, InvalidTag):
        raise ProviderError("Cannot unlock or authenticate password manager data.") from None


def derive(secret: str, salt: str) -> bytes:
    """Use the fixed v1 cost profile. Never read arbitrary costs from storage."""
    raw = decoded(salt)
    if not secret or len(secret.encode()) > 4096 or len(raw) != 16:
        raise ProviderError("Invalid master input or salt.")
    try:
        return Argon2id(salt=raw, length=32, iterations=3, lanes=4, memory_cost=65536).derive(
            secret.encode()
        )
    except UnsupportedAlgorithm:
        raise ProviderError("This installation requires Argon2id support.") from None


def revision(user: SFTPUser) -> str:
    """Exclude unrelated account changes from credential freshness checks."""
    return hashlib.sha256(
        canonical(
            user.account_id,
            user.username,
            user.password_scope or "account",
            user.password_hash,
            user.ftp_password_hash,
        )
    ).hexdigest()


class EnvelopeModel(BaseModel):
    """Reject unknown fields and implicit type conversions."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Entry(EnvelopeModel):
    """Authenticated identity and encrypted administrator-issued credential."""

    identity: str = Field(default_factory=token, pattern=r"^[a-f0-9]{32}$")
    revision: str
    scope: Literal["account", "ftp_only"]
    changed: str
    ciphertext: str = Field(default="", repr=False)

    def metadata(self) -> dict[str, str]:
        """Return the fields authenticated along with the credential."""
        return self.model_dump(exclude={"ciphertext"})


class Vault(EnvelopeModel):
    """Bind independent master and recovery wrappers to a single key generation."""

    version: Literal[1] = 1
    context: str = Field(pattern=r"^[a-f0-9]{32}$")
    generation: str = Field(default_factory=token, pattern=r"^[a-f0-9]{32}$")
    salt: str = Field(default_factory=lambda: encoded(secrets.token_bytes(16)))
    master: str = Field(default="", repr=False)
    recovery: str = Field(default="", repr=False)
    records: dict[str, Entry] = Field(default_factory=dict)
    check: str = Field(default="", repr=False)

    def binding(self, purpose: str, *parts: object) -> bytes:
        """Separate key wrapping, record encryption and device use."""
        return canonical("sftpwarden", self.version, self.context, self.generation, purpose, *parts)

    @classmethod
    def create(cls, context: str, master: str) -> tuple[Self, bytes, str]:
        """Return a new vault, a transient key and a one-time recovery code."""
        vault = cls(context=context)
        code = secrets.token_urlsafe(32)
        key = AESGCM.generate_key(bit_length=256)
        vault.master = seal(derive(master, vault.salt), key, vault.binding("master"))
        vault.recovery = seal(derive(code, vault.salt), key, vault.binding("recovery"))
        vault.sign(key)
        vault.unlock(master)
        return vault, key, code

    def _index(self) -> bytes:
        return canonical(self.model_dump(exclude={"check"}))

    def sign(self, key: bytes) -> None:
        """Authenticate the full record set, including absence and wrapper metadata."""
        self.check = seal(key, b"", self._index())

    def verify(self, key: bytes) -> None:
        """Check integrity even when opening an empty vault."""
        if len(key) != 32 or unseal(key, self.check, self._index()):
            raise ProviderError("Invalid password manager key.")

    def unlock(self, secret: str, *, recovery: bool = False) -> bytes:
        """Verify the selected wrapper and record set before any change."""
        kind = "recovery" if recovery else "master"
        key = unseal(
            derive(secret, self.salt),
            self.recovery if recovery else self.master,
            self.binding(kind),
        )
        self.verify(key)
        return key

    def store(self, key: bytes, user: SFTPUser, value: str) -> None:
        """Replace the entry for one verified provider revision."""
        self.verify(key)
        if not value or not value.isprintable():
            raise ProviderError("Password contains unsupported terminal control characters.")
        if not user.account_id:
            raise ProviderError("Managed credentials require a permanent account ID.")
        entry = Entry(
            identity=user.account_id,
            revision=revision(user),
            scope=user.password_scope or "account",
            changed=datetime.now(UTC).isoformat(),
        )
        entry.ciphertext = seal(
            key, value.encode(), self.binding("account", user.username, entry.metadata())
        )
        self.records[user.username] = entry
        self.sign(key)

    def reveal(self, key: bytes, user: SFTPUser) -> str:
        """Refuse stale or withdrawn values independently of caller presentation."""
        self.verify(key)
        entry = self.records.get(user.username)
        if not entry or entry.revision != revision(user):
            raise ProviderError("No current managed password. Enroll or rotate the password.")
        return unseal(
            key, entry.ciphertext, self.binding("account", user.username, entry.metadata())
        ).decode()

    def rekey(self, key: bytes, master: str) -> tuple[Vault, str]:
        """Rotate both wrappers and the data key without changing any provider password."""
        self.verify(key)
        fresh, new_key, code = Vault.create(self.context, master)
        for name, old in self.records.items():
            value = unseal(key, old.ciphertext, self.binding("account", name, old.metadata()))
            fresh.records[name] = old.model_copy(
                update={
                    "ciphertext": seal(
                        new_key, value, fresh.binding("account", name, old.metadata())
                    )
                }
            )
        fresh.sign(new_key)
        return fresh, code
