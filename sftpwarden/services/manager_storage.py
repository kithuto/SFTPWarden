"""Private context storage with conditional writes over local, SSH and cluster channels."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from sftpwarden.config import DeployTarget, SFTPWardenConfig, load_config
from sftpwarden.contexts import ContextEntry, RemoteEndpoint
from sftpwarden.remote.ssh import remote_path_expression, ssh_base_command
from sftpwarden.render.kubernetes import kubernetes_resource_name
from sftpwarden.security.vault import decoded, encoded
from sftpwarden.services import kubernetes_identity as cluster
from sftpwarden.services.folder_target import private_run
from sftpwarden.services.password_manager import Manager
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.persistence import atomic_bytes, file_lock, reject_symlink

DIRECTORY = ".sftpwarden-manager"
FILE = "context.json"
CONFLICT = "Password manager changed concurrently. Review the current revision."
LIMIT = 64 * 1024 * 1024


def _check(actual: bytes, previous: bytes, replacement: bytes) -> None:
    if actual != previous:
        raise ProviderError(CONFLICT)
    if not replacement or len(replacement) > LIMIT:
        raise ProviderError("Password manager exceeds the supported storage size.")


def private_file(path: Path, limit: int = 4096) -> bytes:
    """Open one private, operator-owned regular file without following links."""
    try:
        reject_symlink(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077))
            ):
                raise ProviderError("Use a private, operator-owned regular file.")
            raw = stream.read(limit + 1)
            if not raw or len(raw) > limit:
                raise ProviderError("Empty or oversized protected file.")
            return raw
    except OSError:
        raise ProviderError("Cannot read the protected file safely.") from None


class LocalStore:
    """Store administrative state outside data, provider and runtime directories."""

    def __init__(self, root: Path):
        self.directory = root / DIRECTORY
        self.path = self.directory / FILE

    def read(self) -> bytes:
        """Distinguish confirmed absence from malformed or unreadable state."""
        try:
            info = self.directory.lstat()
        except FileNotFoundError:
            return b""
        if not stat.S_ISDIR(info.st_mode) or (
            hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077)
        ):
            raise ProviderError("Password manager directory is not private.")
        try:
            self.path.lstat()
        except FileNotFoundError:
            if any(self.directory.iterdir()):
                raise ProviderError(
                    "Incomplete password manager publication. Inspect private storage."
                ) from None
            return b""
        return private_file(self.path, LIMIT)

    def publish(self, previous: bytes, replacement: bytes) -> None:
        """Serialize cooperating operators and durably replace a checked revision."""
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.read()
        with file_lock(self.path):
            actual = self.read() if self.path.exists() or self.path.is_symlink() else b""
            _check(actual, previous, replacement)
            atomic_bytes(self.path, replacement)


class SSHStore:
    """Keep local-sync and remote-only operators on the same host revision."""

    def __init__(self, remote: RemoteEndpoint):
        self.remote = remote

    def _run(self, script: str, data: bytes = b"") -> bytes:
        root = remote_path_expression(self.remote.remote_root)
        preamble = f"""set -eu
umask 077
root={root}
dir="$root/{DIRECTORY}"
file="$dir/{FILE}"
test ! -L "$root" && test ! -L "$dir" && test ! -L "$file" || exit 1
if test -e "$root"; then
    test -d "$root"
    test -x "$root"
fi
if test -e "$dir"; then
    test -d "$dir"
    test "$(stat -c '%u:%a' "$dir")" = "$(id -u):700"
    test ! -e "$dir/writer" || exit 1
fi
if test -e "$file"; then
    test -f "$file"
    test -s "$file"
    test "$(stat -c '%u:%a:%h' "$file")" = "$(id -u):600:1"
    test "$(wc -c < "$file")" -le {LIMIT}
fi
"""
        return private_run([*ssh_base_command(self.remote), preamble + script], data)

    def read(self) -> bytes:
        """Read only from the administrative SSH endpoint."""
        return self._run('if test -e "$file"; then cat -- "$file"; fi')

    def publish(self, previous: bytes, replacement: bytes) -> None:
        """Publish through a private stdin channel and a host-side guarded rename."""
        _check(previous, previous, replacement)
        digest = hashlib.sha256(previous).hexdigest()
        self._run(
            f"""mkdir -p -- "$dir"
mkdir "$dir/writer" || exit 1
tmp="$dir/writer/new"
trap 'rm -f -- "$tmp"; rmdir "$dir/writer"' EXIT
if test -e "$file"; then
    test "$(sha256sum < "$file" | cut -d' ' -f1)" = {digest}
else
    test {len(previous)} -eq 0
fi
cat > "$tmp"
test "$(sha256sum < "$tmp" | cut -d' ' -f1)" = {hashlib.sha256(replacement).hexdigest()}
mv -f -- "$tmp" "$file"
""",
            replacement,
        )


class ClusterStore:
    """Use a standalone Secret with resourceVersion compare-and-swap."""

    def __init__(self, config: SFTPWardenConfig):
        self.config = cluster.pin_context(config)
        self.name = kubernetes_resource_name(config.kubernetes.release) + "-password-manager"

    def _fetch(self) -> tuple[bytes, dict[str, Any]]:
        item = cluster.get_resource(self.config, "secret", self.name)
        if item is None:
            return b"", {}
        try:
            if (
                item["type"] != "sftpwarden.io/password-manager"
                or not item["metadata"]["resourceVersion"]
            ):
                raise ValueError
            content = decoded(item["data"]["context.json"])
            if not content:
                raise ValueError
            return content, item["metadata"]
        except (KeyError, ValueError, TypeError):
            raise ProviderError("Invalid password manager Secret.") from None

    def read(self) -> bytes:
        """Read the selected pinned namespace."""
        return self._fetch()[0]

    def publish(self, previous: bytes, replacement: bytes) -> None:
        """Reject an oversized candidate before attempting a write."""
        actual, metadata = self._fetch()
        _check(actual, previous, replacement)
        if len(replacement) > 1024 * 1024:
            raise ProviderError("Password manager exceeds the Kubernetes Secret size limit.")
        cluster.write_resource(
            self.config,
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "type": "sftpwarden.io/password-manager",
                "metadata": metadata
                or {"name": self.name, "namespace": self.config.kubernetes.namespace},
                "data": {FILE: encoded(replacement)},
            },
            action="replace" if actual else "create",
        )


def manager_for(entry: ContextEntry, config: SFTPWardenConfig | None = None) -> Manager:
    """Resolve the destination independently of the display name and provider DSN."""
    if entry.remote:
        return Manager(SSHStore(entry.remote), entry.remote.remote_root)
    config = config or load_config(entry.config)
    if config.deploy.target == DeployTarget.KUBERNETES:
        store = ClusterStore(config)
        return Manager(store, config.kubernetes.namespace + "/" + store.name)
    root = Path(entry.root).resolve()
    return Manager(LocalStore(root), str(root))
