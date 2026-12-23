from __future__ import annotations

import base64
import hashlib
import re
from datetime import UTC, date, datetime, time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from sftpwarden.users.public_keys import PUBLIC_KEY_PREFIXES as PUBLIC_KEY_PREFIXES
from sftpwarden.users.public_keys import normalize_public_key as normalize_public_key
from sftpwarden.utils.validation import validate_relative_safe_path

V3_FIELDS = (
    "shared_folder",
    "ftp_enabled",
    "detached",
    "password_scope",
    "ftp_password_hash",
)
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
KEY_NAME_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


def public_key_fingerprint(public_key: str) -> str:
    """Return the OpenSSH-compatible SHA256 fingerprint for a public key."""
    normalized = normalize_public_key(public_key)
    key_blob = base64.b64decode(normalized.split()[1].encode("ascii"), validate=True)
    digest = base64.b64encode(hashlib.sha256(key_blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def deterministic_key_name(public_key: str, *, prefix: str = "legacy") -> str:
    """Return a deterministic safe key name for an anonymous public key."""
    digest = hashlib.sha256(normalize_public_key(public_key).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:12]}"


def parse_datetime(value: Any) -> datetime | None:
    """Parse date or datetime values as timezone-aware UTC datetimes."""
    if value is None or isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    else:
        raise ValueError("datetime value must be an ISO date or datetime.")
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class SFTPUserKey(BaseModel):
    """Named SSH public key definition for schema v2 providers."""

    model_config = ConfigDict(extra="forbid")

    name: str
    public_key: str
    fingerprint: str | None = None
    comment: str | None = None
    disabled: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    source: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """Validate a stable operator-facing key name."""
        if not KEY_NAME_RE.fullmatch(value):
            raise ValueError("Key name must match ^[a-z][a-z0-9._-]{0,63}$.")
        return value

    @field_validator("public_key")
    @classmethod
    def validate_public_key(cls, value: str) -> str:
        """Validate and normalize the public key string."""
        return normalize_public_key(value)

    @field_validator("created_at", "updated_at", "expires_at", mode="before")
    @classmethod
    def validate_datetimes(cls, value: Any) -> datetime | None:
        """Normalize date and datetime fields."""
        return parse_datetime(value)

    @model_validator(mode="after")
    def derive_fingerprint(self) -> SFTPUserKey:
        """Derive or validate the stored key fingerprint."""
        expected = public_key_fingerprint(self.public_key)
        if self.fingerprint is None:
            self.fingerprint = expected
        elif self.fingerprint != expected:
            raise ValueError("Key fingerprint does not match public_key.")
        return self

    def is_active(self, now: datetime | None = None) -> bool:
        """Return whether this key should be written to authorized_keys."""
        if self.disabled:
            return False
        if self.expires_at is None:
            return True
        reference = now or datetime.now(UTC)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=UTC)
        return self.expires_at > reference.astimezone(UTC)


class SFTPUser(BaseModel):
    """SFTP user definition loaded from a provider."""

    model_config = ConfigDict(extra="forbid")

    username: str
    account_id: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{32}$", exclude_if=lambda v: v is None
    )
    public_keys: list[str] = Field(default_factory=list)
    keys: list[SFTPUserKey] = Field(default_factory=list)
    password_hash: str | None = Field(default=None, repr=False)
    ftp_password_hash: str | None = Field(default=None, repr=False, exclude_if=lambda v: v is None)
    password_scope: Literal["account", "ftp_only"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    shared_folder: str | None = Field(
        default=None,
        pattern=r"^([a-z][a-z0-9_-]{0,62}|@[0-9a-f]{32})$",
        exclude_if=lambda v: v is None,
    )
    ftp_enabled: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    detached: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    uid: int | None = Field(default=None, ge=1000)
    gid: int | None = Field(default=None, ge=1000)
    upload_dir: str | None = None
    comment: str | None = None
    disabled: bool = False

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        """Validate an SFTP username.

        Parameters
        ----------
        value
            Username from provider data.

        Returns
        -------
        str
            Validated username.
        """
        if not USERNAME_RE.fullmatch(value):
            raise ValueError("Username must match ^[a-z_][a-z0-9_-]{0,31}$.")
        return value

    @field_validator("public_keys")
    @classmethod
    def validate_public_keys(cls, keys: list[str]) -> list[str]:
        """Validate and normalize SSH public keys.

        Parameters
        ----------
        keys
            Public keys from provider data.

        Returns
        -------
        list[str]
            Stripped public keys.
        """
        return [normalize_public_key(key) for key in keys]

    @field_validator("upload_dir")
    @classmethod
    def validate_upload_dir(cls, value: str | None) -> str | None:
        """Validate the user's upload directory.

        Parameters
        ----------
        value
            Upload directory from provider data.

        Returns
        -------
        str
            Validated relative path.
        """
        if value is not None:
            validate_relative_safe_path(value, field_name="upload_dir")
        return value

    @model_validator(mode="after")
    def ensure_auth_present(self) -> SFTPUser:
        """Validate credentials, including an intentional deny-only policy.

        Returns
        -------
        SFTPUser
            Validated user model.
        """
        if self.detached:
            if not self.disabled or self.shared_folder is not None or self.upload_dir is not None:
                raise ValueError("A detached user must be disabled and unassigned.")
        elif self.shared_folder is None and self.upload_dir is None:
            self.upload_dir = "upload"
        if self.ftp_password_hash is not None and self.password_scope != "ftp_only":
            raise ValueError("An FTP verifier requires ftp_only scope.")
        if self.password_scope == "ftp_only" and self.password_hash is not None:
            raise ValueError("FTP-only credentials cannot occupy the account column.")
        if self.keys and not self.public_keys:
            self.public_keys = [key.public_key for key in self.keys]
        self._validate_unique_keys()
        if self.password_hash and not self.password_hash.startswith(("$y$", "$6$", "!", "*")):
            raise ValueError("password_hash must be a system password hash, never plaintext.")
        return self

    def validate_schema(self, version: int) -> None:
        """Reject contradictory or lossy credentials even after a model_copy update."""
        if version < 3:
            if self.ftp_password_hash is not None or any(getattr(self, name) for name in V3_FIELDS):
                raise ValueError("Access policy requires user schema v3.")
            return
        SFTPUser.model_validate(self.model_dump())
        for verifier in (self.password_hash, self.ftp_password_hash):
            if verifier is None or verifier in {"!", "!!", "*"}:
                continue
            if not self.password_scope:
                raise ValueError("A v3 password requires an explicit scope.")
            if not re.fullmatch(
                r"!?(?:\$6\$(?:rounds=[1-9]\d{3,8}\$)?[./a-zA-Z0-9]{0,16}\$[./a-zA-Z0-9]{86}"
                r"|\$y\$[./a-zA-Z0-9]+\$[./a-zA-Z0-9]+\$[./a-zA-Z0-9]{43})",
                verifier,
            ):
                raise ValueError("Malformed system password verifier.")

    def _validate_unique_keys(self) -> None:
        """Reject duplicate key names and fingerprints."""
        names = [key.name for key in self.keys]
        if len(names) != len(set(names)):
            raise ValueError("User contains duplicate key names.")
        fingerprints = [key.fingerprint for key in self.keys]
        if len(fingerprints) != len(set(fingerprints)):
            raise ValueError("User contains duplicate key fingerprints.")

    def key_objects(self) -> list[SFTPUserKey]:
        """Return named keys, deriving deterministic virtual keys for schema v1 data."""
        if self.keys:
            return list(self.keys)
        return [
            SFTPUserKey(
                name=deterministic_key_name(public_key),
                public_key=public_key,
                source="public_keys",
            )
            for public_key in self.public_keys
        ]

    def active_keys(self, now: datetime | None = None) -> list[SFTPUserKey]:
        """Return keys that should be active at runtime."""
        return [key for key in self.key_objects() if key.is_active(now)]

    def active_public_keys(self, now: datetime | None = None) -> list[str]:
        """Return active public key strings."""
        return [key.public_key for key in self.active_keys(now)]


class ProviderUsers(BaseModel):
    """Collection of provider users."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=2, ge=1, strict=True)
    users: list[SFTPUser] = Field(default_factory=list)

    @model_validator(mode="after")
    def ensure_unique_users(self) -> ProviderUsers:
        """Validate uniqueness constraints across provider users.

        Returns
        -------
        ProviderUsers
            Validated provider user collection.
        """
        for user in self.users:
            user.validate_schema(self.schema_version)
        names = [user.username for user in self.users]
        if len(names) != len(set(names)):
            raise ValueError("Provider contains duplicate usernames.")
        identities = [user.account_id for user in self.users if user.account_id]
        if len(identities) != len(set(identities)):
            raise ValueError("Provider contains duplicate account identities.")
        explicit_uids = [user.uid for user in self.users if user.uid is not None]
        if len(explicit_uids) != len(set(explicit_uids)):
            raise ValueError("Provider contains duplicate explicit UIDs.")
        return self
