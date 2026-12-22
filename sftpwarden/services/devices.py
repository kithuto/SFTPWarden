"""Short-lived, revocable context unlocks using an optional native keyring."""

from __future__ import annotations

import hashlib
import importlib
import os
import platform
import secrets
import time
from typing import Any

from sftpwarden.security.vault import decoded, encoded, seal, unseal
from sftpwarden.services.password_manager import Device, Manager
from sftpwarden.utils.errors import ProviderError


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
    try:
        native_store().set_password("sftpwarden/" + vault.context, device, encoded(secret))
    except Exception:
        raise ProviderError("Cannot remember this device. Use the master password.") from None
    manager.state.devices = {
        k: v
        for k, v in manager.state.devices.items()
        if v.owner != identity and v.expires > time.time()
    }
    manager.state.devices[device] = grant
    manager.commit("remember")


def remembered(manager: Manager) -> bytes | None:
    """Revalidate the live grant and fail back to a normal unlock on any keyring error."""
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
    for name in removed:
        try:
            native_store().delete_password("sftpwarden/" + manager.state.context, name)
        except Exception:  # noqa: S112
            # The live wrapper has already been removed.
            continue
