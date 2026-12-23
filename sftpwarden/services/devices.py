"""Short-lived, revocable context unlocks using an optional native keyring."""

from __future__ import annotations

import hashlib
import importlib
import os
import platform
import re
import secrets
import time
from pathlib import Path
from typing import Any

from sftpwarden.security.vault import decoded, encoded, seal, unseal
from sftpwarden.services.password_manager import Device, Manager
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.paths import app_home
from sftpwarden.utils.persistence import atomic_bytes, file_lock


def native_store() -> Any:
    """Select a native backend explicitly. Never accept a plaintext fallback."""
    name = {"Darwin": "macOS", "Linux": "SecretService", "Windows": "Windows"}.get(
        platform.system()
    )
    try:
        if name:
            module = importlib.import_module("keyring.backends." + name)
            return (module.WinVaultKeyring if name == "Windows" else module.Keyring)()
    except Exception:
        raise ProviderError("Cannot initialize the native keyring.") from None
    raise ProviderError("Secure keyring unavailable. Unlock with the master password.")


def owner() -> str:
    """Scope a grant to an OS identity and workstation."""
    uid = os.getuid() if hasattr(os, "getuid") else os.getlogin()
    return hashlib.sha256(f"{platform.node()}/{uid}".encode()).hexdigest()


def _directory(manager: Manager) -> Path:
    return app_home() / "devices" / owner() / manager.state.context


def cleanup(manager: Manager) -> None:
    """Retry deletion only for this owner's recorded, inactive local IDs."""
    try:
        directory = _directory(manager)
        if not directory.is_dir():
            return
        with file_lock(directory / "index"):
            if manager.target.read() != manager.raw:
                return
            for path in directory.iterdir():
                if not re.fullmatch("[0-9a-f]{32}", path.name):
                    continue
                grant = manager.state.devices.get(path.name)
                if grant and grant.expires > time.time():
                    continue
                store = native_store()
                service = "sftpwarden/" + manager.state.context
                if store.get_password(service, path.name) is not None:
                    store.delete_password(service, path.name)
                path.unlink(missing_ok=True)
    except Exception:
        # A failed local deletion must never roll back a server-side revocation.
        return


def remember(manager: Manager, key: bytes) -> None:
    """Wrap the data key for this workstation for at most fifteen minutes."""
    vault = manager.current()
    vault.verify(key)
    identity = owner()
    expires = int(time.time()) + 900
    device = secrets.token_hex(16)
    secret = secrets.token_bytes(32)
    grant = Device(
        owner=identity,
        expires=expires,
        wrapped=seal(secret, key, vault.binding("device", identity, device, expires)),
    )
    directory = _directory(manager)
    try:
        with file_lock(directory / "index"):
            store = native_store()
            atomic_bytes(directory / device, b"")
            store.set_password("sftpwarden/" + vault.context, device, encoded(secret))
            manager.state.devices = {
                k: v
                for k, v in manager.state.devices.items()
                if v.owner != identity and v.expires > time.time()
            }
            manager.state.devices[device] = grant
            manager.commit("remember")
    except Exception:
        raise ProviderError("Cannot remember this device. Use the master password.") from None
    finally:
        cleanup(manager)


def remembered(manager: Manager) -> bytes | None:
    """Revalidate the live grant and fail back to a normal unlock on any keyring error."""
    cleanup(manager)
    vault = manager.current()
    for device, grant in manager.state.devices.items():
        if grant.owner != owner() or time.time() >= grant.expires:
            continue
        try:
            secret = native_store().get_password("sftpwarden/" + vault.context, device)
            if not secret:
                continue
            key = unseal(
                decoded(secret),
                grant.wrapped,
                vault.binding("device", grant.owner, device, grant.expires),
            )
            vault.verify(key)
        except Exception:
            manager.commit("device-unlock", outcome="denied")
            return None
        manager.commit("device-unlock")
        return key
    return None


def revoke(manager: Manager, device: str | None = None) -> None:
    """Withdraw a named capability remotely or lock this workstation."""
    if device is not None and device not in manager.state.devices:
        raise ProviderError("Unknown device.")
    removed = [
        name
        for name, grant in manager.state.devices.items()
        if (name == device if device else grant.owner == owner())
    ]
    for name in removed:
        del manager.state.devices[name]
    manager.commit("revoke-device" if device else "lock")
    cleanup(manager)
