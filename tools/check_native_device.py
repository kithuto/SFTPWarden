"""Exercise a real OS credential store only on disposable GitHub-hosted runners."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sftpwarden.security.vault import Vault, token
from sftpwarden.services import devices
from sftpwarden.services.manager_storage import LocalStore
from sftpwarden.services.password_manager import Manager


def check_device(root: Path) -> None:
    """Prove unlock, remote revocation and cleanup on the original device."""
    home = str(root / "client")
    os.environ["SFTPWARDEN_HOME"] = home
    target = LocalStore(root)
    manager = Manager(target)
    vault, key, _ = Vault.create(manager.state.context, token())
    manager.install(vault, "setup")
    service = "sftpwarden/" + vault.context
    store = devices.native_store()
    try:
        devices.remember(manager, key)
        (device,) = manager.state.devices
        if devices.remembered(Manager(target)) != key:
            raise RuntimeError("The native grant did not unlock the original vault.")

        # A second administrator cannot clean up the first workstation's store.
        os.environ["SFTPWARDEN_HOME"] = str(root / "admin")
        devices.revoke(Manager(target), device)
        if store.get_password(service, device) is None:
            raise RuntimeError("Remote revocation unexpectedly deleted the local entry.")
        os.environ["SFTPWARDEN_HOME"] = home
        if devices.remembered(Manager(target)) is not None:
            raise RuntimeError("A revoked device still unlocked the vault.")
        if store.get_password(service, device) is not None:
            raise RuntimeError("The client left its revoked credential in the native store.")
    finally:
        # Only this randomly generated context and its own grants are in scope.
        for name in manager.state.devices:
            if store.get_password(service, name) is not None:
                store.delete_password(service, name)


if __name__ == "__main__":
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("SFTPWARDEN_RUNNER") != "github-hosted":
        raise SystemExit("Native device validation requires a disposable GitHub-hosted runner.")
    with TemporaryDirectory() as directory:
        check_device(Path(directory))
    print("Native unlock, revocation and credential cleanup passed.")
