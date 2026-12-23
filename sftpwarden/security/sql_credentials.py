"""Authenticated SQL credential envelopes. Never expose a verifier to a legacy query."""

from __future__ import annotations

import base64
import os
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from sftpwarden.config import ProviderConfig, ProviderType
from sftpwarden.security.environment import resolve_provider_dsn
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.persistence import atomic_bytes, file_lock, reject_symlink

KEY_FILE = "ftp-sql.key"
LABEL = b"sftpwarden/v3/ftp_only/"


def _seal(key: bytes, value: bytes, label: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, value, LABEL + label)


def _open(key: bytes, value: bytes, label: bytes) -> bytes:
    return AESGCM(key).decrypt(value[:12], value[12:], LABEL + label)


def _wrapping_key(config: ProviderConfig, salt: bytes) -> bytes:
    dsn = resolve_provider_dsn(config.dsn or "")
    if config.type == ProviderType.POSTGRESQL:
        from psycopg.conninfo import conninfo_to_dict

        password = conninfo_to_dict(dsn).get("password")
    else:
        password = unquote(urlsplit(dsn).password or "")
    if not isinstance(password, str) or not password:
        raise ProviderError("FTP-only SQL credentials require a shared SQL connection password.")
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode())


class SQLCredentials:
    """One lazy key per transaction. Reads never create keys."""

    def __init__(
        self,
        config: ProviderConfig,
        cursor: Any,
        state: Path | None,
        recovery_key: bytes | None = None,
    ) -> None:
        self.config = config
        self.cursor = cursor
        self.state = state
        self.recovery_key = recovery_key
        self.key: bytes | None = None

    def _new_key(self) -> bytes:
        self.cursor.execute(
            f"select 1 from {self.config.table} where ftp_password_hash is not null limit 1"  # noqa: S608
        )
        if self.cursor.fetchone() is not None:
            raise ProviderError("Existing SQL verifiers require their original recovery key.")
        return self.recovery_key or AESGCM.generate_key(bit_length=256)

    def _local(self, create: bool) -> bytes:
        if self.state is None:
            raise ProviderError("SQLite FTP credentials require managed project state.")
        reject_symlink(self.state)
        path = self.state / KEY_FILE
        reject_symlink(path)
        if create and not path.exists():
            with file_lock(path):
                if not path.exists():
                    atomic_bytes(path, self._new_key())
        return sqlite_key(self.state)

    def _external(self, create: bool) -> bytes:
        table = self.config.table + "_ftp_keys"
        lock = " for update" if create else ""
        self.cursor.execute(f"select envelope from {table} where id=1{lock}")  # noqa: S608
        row = self.cursor.fetchone()
        if row is None:
            raise ProviderError("Missing SQL key storage.")
        encoded = row["envelope"] if isinstance(row, dict) else row[0]
        if encoded is None and create:
            salt = os.urandom(16)
            wrapping = _wrapping_key(self.config, salt)
            key = self._new_key()
            envelope = salt + _seal(wrapping, key, b"key")
            self.cursor.execute(
                f"update {table} set envelope=%s where id=1 and envelope is null",  # noqa: S608
                (base64.b64encode(envelope).decode("ascii"),),
            )
            if self.cursor.rowcount != 1:
                raise ProviderError("Concurrent SQL key initialization.")
            return key
        raw = base64.b64decode(encoded, validate=True)
        return _open(_wrapping_key(self.config, raw[:16]), raw[16:], b"key")

    def _load(self, *, create: bool) -> bytes:
        if self.key is None:
            try:
                key = (
                    self._local(create)
                    if self.config.type == ProviderType.SQLITE
                    else self._external(create)
                )
                if len(key) != 32:
                    raise ValueError
            except (OSError, ValueError, TypeError, InvalidTag):
                raise ProviderError(
                    "Cannot open SQL key. Check credentials or restore the backup."
                ) from None
            self.key = key
        return self.key

    def encrypt(self, username: str, verifier: str) -> str:
        """Bind a SQL verifier to its username under the managed key."""
        value = _seal(self._load(create=True), verifier.encode(), b"user/" + username.encode())
        return "v3:" + base64.b64encode(value).decode("ascii")

    def decrypt(self, username: str, value: str) -> str:
        """Authenticate both the username and the stored verifier."""
        try:
            if not isinstance(value, str) or not value.startswith("v3:"):
                raise ValueError
            raw = base64.b64decode(value[3:], validate=True)
            return _open(self._load(create=False), raw, b"user/" + username.encode()).decode()
        except (ValueError, InvalidTag):
            raise ProviderError("Invalid encrypted FTP verifier.") from None


def prepare_sqlite_state(root: Path, *, provision: bool = False) -> None:
    """Create the local bind source as the administrator before Docker can own it."""
    from sftpwarden.utils.archives import check_managed_path

    try:
        directory = check_managed_path(root, "state")
        directory.mkdir(mode=0o700, exist_ok=True)
        if provision:
            path = check_managed_path(root, f"state/{KEY_FILE}")
            if path.exists():
                sqlite_key(directory)
            else:
                # Exercise the actual filesystem without generating or publishing a key.
                with tempfile.TemporaryFile(dir=directory):
                    pass
    except OSError:
        raise ProviderError(
            "Cannot prepare local SQLite state. Check administrator access to the state "
            "directory and its private key before deploying."
        ) from None


def sqlite_key(directory: Path) -> bytes:
    """Read the exact private key used by this SQLite deployment."""
    reject_symlink(directory)
    path = directory / KEY_FILE
    reject_symlink(path)
    with os.fdopen(
        os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)),
        "rb",
    ) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name != "nt" and info.st_mode & 0o077)
        ):
            raise ProviderError("Invalid SQLite key permissions.")
        key = stream.read(33)
        if len(key) != 32:
            raise ProviderError("Cannot open SQL key. Check credentials or restore the backup.")
        return key


def verify_sqlite_key(directory: Path, expected: str) -> None:
    """Reject missing or different keys before watcher publication."""
    import hashlib

    if hashlib.sha256(sqlite_key(directory)).hexdigest() != expected:
        raise ProviderError("SQLite credential key differs. Review the selected destination.")
