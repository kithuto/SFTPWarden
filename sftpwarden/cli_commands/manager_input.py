"""Interactive and unattended secret handling for administrators."""

from __future__ import annotations

import getpass
import hmac
import os
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from sftpwarden.contexts import ContextEntry
from sftpwarden.security.vault import Vault
from sftpwarden.services.devices import remembered
from sftpwarden.services.manager_storage import manager_for, private_file
from sftpwarden.services.password_manager import Manager
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.persistence import sync_directory

Master = Annotated[Path | None, typer.Option("--master-file", help="Private master input file.")]
Recovery = Annotated[Path | None, typer.Option("--recovery-out", help="New private recovery file.")]
Accept = Annotated[bool, typer.Option("--accept-weak-master")]
OptOut = Annotated[bool, typer.Option("--no-password-manager")]


def terminal() -> bool:
    """Require input and both output channels on the same terminal."""
    try:
        streams = (sys.stdin, sys.stdout, sys.stderr)
        if os.name == "nt":
            # Windows consoles have no ttyname. Refuse redirected standard handles.
            return all(
                stream.isatty() and stream.fileno() == fd for fd, stream in enumerate(streams)
            )
        return (
            all(s.isatty() for s in streams) and len({os.ttyname(s.fileno()) for s in streams}) == 1
        )
    except (OSError, ValueError, AttributeError):
        return False


def require_terminal() -> None:
    """Refuse fallback to echoed input or redirected output."""
    if not terminal():
        raise ProviderError("Use a private interactive terminal without redirection.")


def hidden(prompt: str, *, twice: bool = False) -> str:
    """Collect hidden text with no echo fallback, including on interruption."""
    require_terminal()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(prompt + ": ")
            if twice and not hmac.compare_digest(
                value.encode(), getpass.getpass("Repeat " + prompt + ": ").encode()
            ):
                raise ProviderError("Passwords do not match.")
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise ProviderError("Secret input cancelled.") from None
    if not value:
        raise ProviderError("Empty passwords are invalid.")
    return value


def read_secret(path: Path) -> str:
    """Read one UTF-8 line from private storage without trimming spaces."""
    try:
        value = private_file(path).decode().removesuffix("\n").removesuffix("\r")
    except UnicodeError:
        raise ProviderError("Invalid secret file encoding.") from None
    if not value or any(c in value for c in "\r\n\0"):
        raise ProviderError("Expected one nonempty secret.")
    return value


def new_master(path: Path | None, accept: bool) -> str:
    """Warn about weak choices without imposing a minimum length."""
    value = read_secret(path) if path else hidden("Master password", twice=True)
    weak = (
        len(value) < 15
        or len(set(value.casefold())) < 5
        or any(item in value.casefold() for item in ("password", "123456", "qwerty", "contraseña"))
    )
    if weak:
        typer.echo("Warning: this master password may be easy to guess.", err=True)
        if path:
            if not accept:
                raise ProviderError("Confirm the weak master with --accept-weak-master.")
        elif not typer.confirm("Use this weak master anyway?", default=False):
            raise ProviderError("Password manager setup cancelled.")
    return value


def check_recovery_output(path: Path) -> None:
    """Check the destination before initialization and again before exclusive creation."""
    try:
        if (
            path.exists()
            or path.is_symlink()
            or path.parent.is_symlink()
            or not path.parent.is_dir()
        ):
            raise ProviderError("Recovery output must be a new file in a private directory.")
        parent = path.parent.stat()
        if hasattr(os, "getuid") and (parent.st_uid != os.getuid() or parent.st_mode & 0o022):
            raise ProviderError("Use a private operator-controlled directory.")
    except OSError:
        raise ProviderError("Cannot verify recovery output permissions.") from None


def deliver(code: str, path: Path | None) -> None:
    """Require acknowledged terminal delivery or a new protected file."""
    if path is None:
        require_terminal()
        typer.echo("Keep this recovery code outside ordinary backups. It is shown once.")
        typer.echo(code)
        if not typer.confirm("Have you stored the recovery code securely?", default=False):
            raise ProviderError("Recovery delivery cancelled.")
        return
    created = None
    try:
        check_recovery_output(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
            created = os.fstat(stream.fileno())
            stream.write((code + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(path.parent)
        if not hmac.compare_digest(read_secret(path), code):
            raise ProviderError("Recovery delivery could not be verified.")
    except (OSError, ProviderError):
        if created:
            try:
                if os.path.samestat(created, path.lstat()):
                    path.unlink()
            except OSError:
                pass
        raise ProviderError("Use an unused, private recovery output file.") from None


def unlock(manager: Manager, path: Path | None = None, *, sealed: bool = False) -> bytes:
    """Prefer explicit input, then an authorized live grant and finally a prompt."""
    if path:
        return manager.unlock(read_secret(path), sealed=sealed)
    if not sealed:
        key = remembered(manager)
        if key:
            return key
    return manager.unlock(hidden("Master password"), sealed=sealed)


@dataclass(frozen=True)
class Enrollment:
    """Only secret references and enrollment choices travel between CLI callbacks."""

    off: bool = False
    master: Path | None = None
    recovery: Path | None = None
    accept: bool = False

    def check_paths(self, root: Path) -> None:
        """Do not place unlock material in a managed or backed-up tree."""
        for path in (self.master, self.recovery):
            if path and path.resolve() in {
                (root / name).resolve()
                for name in (
                    "sftpwarden.yaml",
                    "docker-compose.yml",
                    "users.yaml",
                    "users.csv",
                    "users.sqlite",
                )
            }:
                raise ProviderError("Keep password manager secrets separate from project files.")
            if path and any(
                path.resolve().is_relative_to((root / name).resolve())
                for name in (
                    "provider",
                    "state",
                    "data",
                    "host_keys",
                    ".sftpwarden-manager",
                    ".sftpwarden",
                )
            ):
                raise ProviderError("Keep password manager secrets outside managed storage.")

    def choose(self, name: str) -> str | None:
        """Resolve the enabled default before initiating any installation writes."""
        if self.off and (self.master or self.recovery or self.accept):
            raise ProviderError("Choose either --no-password-manager or protected setup.")
        if self.off:
            return None
        if bool(self.master) != bool(self.recovery):
            raise ProviderError("Supply both --master-file and --recovery-out.")
        if self.recovery:
            check_recovery_output(self.recovery)
        if not self.master:
            if not terminal():
                raise ProviderError(
                    "Choose --master-file and --recovery-out or --no-password-manager."
                )
            typer.echo("Administrators can retrieve issued passwords with the context master.")
            if not typer.confirm(f"Enable the password manager for {name}?", default=True):
                return None
        return new_master(self.master, self.accept)

    def enroll(self, manager: Manager, name: str) -> None:
        """Leave existing choices untouched when registering a second machine."""
        if manager.state.mode != "pending":
            return
        self.initialize(manager, self.choose(name))

    def initialize(self, manager: Manager, master: str | None) -> None:
        """Publish the preflighted decision at the verified destination."""
        if manager.state.mode != "pending":
            raise ProviderError("An enrollment decision already exists.")
        if master is None:
            manager.disable()
        else:
            vault, _, code = Vault.create(manager.state.context, master)
            deliver(code, self.recovery)
            manager.install(vault, "setup")


def enroll_existing(entry: ContextEntry, options: Enrollment) -> None:
    """Register a project against the authoritative administrative store."""
    if entry.root:
        options.check_paths(Path(entry.root))
    manager = manager_for(entry)
    options.enroll(manager, entry.name)
