"""Private SQLite key preparation in a short-lived deployment helper."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from sftpwarden.config import ProviderType, load_config
from sftpwarden.providers import provider_from_config
from sftpwarden.security.sql_credentials import KEY_FILE, verify_sqlite_key
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.persistence import atomic_bytes, file_lock, reject_symlink


def provision(root: Path, key: bytes) -> None:
    """Never regenerate a missing key for an existing encrypted database."""
    if len(key) != 32:
        raise ProviderError("Incomplete SQLite credential key.")
    directory = root / "state"
    reject_symlink(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / KEY_FILE
    reject_symlink(path)
    with file_lock(path):
        if not path.exists():
            project = root / "sftpwarden.yaml"
            reject_symlink(project)
            if project.exists():
                existing = load_config(project)
                if existing.provider.type != ProviderType.SQLITE:
                    raise ProviderError("Cannot verify a different provider.")
                reject_symlink(root / "provider")
                # Existing restricted rows cannot be read without their original key.
                provider_from_config(root, existing).read()
            elif (root / "provider").exists() or any(root.glob("*.sqlite*")):
                raise ProviderError("Unverified SQLite destination.")
            atomic_bytes(path, key)
        verify_sqlite_key(directory, hashlib.sha256(key).hexdigest())


if __name__ == "__main__":
    try:
        provision(Path("/project"), sys.stdin.buffer.read(33))
    except Exception:
        raise SystemExit("Cannot verify the SQLite credential key.") from None
