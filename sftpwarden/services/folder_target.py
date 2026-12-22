"""Private JSON control channel to the selected deployed runtime."""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from sftpwarden.config import (
    DeployTarget,
    ProviderType,
    SFTPWardenConfig,
    load_config,
    provider_local_path,
    runtime_config_fingerprints,
)
from sftpwarden.contexts import ContextEntry
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.remote.locking import operation_lock as remote_lock
from sftpwarden.remote.ssh import remote_path_expression, ssh_base_command
from sftpwarden.render.kubernetes import kubernetes_resource_name, kubernetes_runtime_config
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.runtime.folder_review import change
from sftpwarden.services.deploy import kubectl_command
from sftpwarden.services.kubernetes_identity import pin_context
from sftpwarden.services.kubernetes_lock import operation_lock as cluster_lock
from sftpwarden.services.restore_existing import require_completed_restore
from sftpwarden.services.schema_transition import require_no_pending_transition
from sftpwarden.users.service import find_user
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import atomic_bytes, reject_symlink
from sftpwarden.utils.state_transactions import state_transaction

Payload = dict[str, Any]


def private_run(command: list[str], content: bytes = b"", output: BinaryIO | None = None) -> bytes:
    """Use stdin for private content and never echo subprocess diagnostics."""
    try:
        result = subprocess.run(
            command,
            input=content,
            stdout=output or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(
            "Cannot reach the selected deployment. Inspect folder status before retrying."
        ) from None
    if result.returncode:
        # Only the explicitly framed domain error may be surfaced. SSH, kubectl
        # and provider diagnostics can contain credentials.
        for line in result.stderr.splitlines():
            if line.startswith(b"SFTPWarden: "):
                raise RuntimeError(line[12:].decode(errors="replace"))
        raise RuntimeError(
            "Maintenance command failed. Inspect folder status and the deployed runtime."
        )
    return result.stdout or b""


class FolderTarget:
    """Pin commands and checked writes to one deployment."""

    def __init__(self, entry: ContextEntry, config: SFTPWardenConfig):
        self.entry = entry
        self.config = config
        self.cluster = config.deploy.target == DeployTarget.KUBERNETES
        self.pinned = pin_context(config) if self.cluster else config
        deployed = kubernetes_runtime_config(config) if self.cluster else config
        self.deployment = runtime_config_fingerprints(deployed)[1]

    def command(self, *, credentials: bool = False, writer: bool = False) -> list[str]:
        """Select a non-interactive runtime over Compose, SSH or kubectl."""
        module = "credential_operation" if credentials else "folder_operation"
        worker = ["python", "-m", "sftpwarden.runtime." + module]
        if self.cluster:
            name = kubernetes_resource_name(self.config.kubernetes.release) + "-0"
            return kubectl_command(
                self.pinned,
                ["exec", "-i", name, "-c", "sftpwarden", "--", *worker],
                namespace=self.config.kubernetes.namespace,
            )
        remote = self.entry.remote
        compose = remote.compose_file if remote else self.config.docker.compose_file
        command = ["docker", "compose", "-f", compose, "exec", "-T", "sftpwarden", *worker]
        if writer and remote:
            from sftpwarden.config import FILE_PROVIDER_TYPES
            from sftpwarden.utils.constants import CONTAINER_PROVIDER_DATA_DIR

            command = [
                "docker",
                "compose",
                "-f",
                compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "python",
            ]
            if self.config.provider.type in FILE_PROVIDER_TYPES:
                if str(Path(self.config.provider.path).parent) != CONTAINER_PROVIDER_DATA_DIR:
                    raise RuntimeError("Deploy the dedicated provider directory before editing.")
                command.extend(["-v", f"./provider:{CONTAINER_PROVIDER_DATA_DIR}:rw"])
            command.extend(["sftpwarden", *worker[1:], "--writer"])
        if remote:
            return [
                *ssh_base_command(remote),
                f"cd -- {remote_path_expression(remote.remote_root)} && " + shlex.join(command),
            ]
        command[3] = str(Path(self.entry.root) / compose)
        return command

    def request(self, method: str, *, output: BinaryIO | None = None, **arguments: Any) -> Payload:
        """Send one control request or stream a backup to a private file."""
        if self.entry.config and method == "preview":
            require_no_pending_transition(self.entry)
            require_completed_restore(Path(self.entry.root))
        data = {"method": method, **arguments}
        if method not in ("status", "resume"):
            data.setdefault("deployment", self.deployment)
        result = private_run(self.command(), json.dumps(data).encode(), output)
        if output is not None:
            return {}
        response = json.loads(result)
        if not isinstance(response, dict):
            raise RuntimeError("Malformed runtime maintenance response.")
        return response

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Acquire project ownership before remote or cluster exclusion."""
        with ExitStack() as stack:
            if self.entry.config:
                stack.enter_context(state_transaction(Path(self.entry.config)))
                require_no_pending_transition(self.entry)
                if self.config != load_config(self.entry.config):
                    raise RuntimeError("The project changed. Review it again.")
                require_completed_restore(Path(self.entry.root))
            if self.entry.remote:
                stack.enter_context(remote_lock(self.entry.remote))
            if self.cluster:
                stack.enter_context(cluster_lock(self.pinned, "folder-maintenance"))
            yield

    def remote_file(self, relative: str, data: bytes | None = None, previous: bytes = b"") -> bytes:
        """Read or conditionally publish a regular project file over SSH."""
        remote = self.entry.remote
        if not remote:
            raise RuntimeError("Missing remote authority.")
        script = f"""set -eu
umask 077
cd -- {remote_path_expression(remote.remote_root)}
test ! -e .sftpwarden/restore-transaction.json
test ! -e .sftpwarden/sftpwarden.yaml.schema-transition.json
test ! -L provider
target={shlex.quote(relative)}
test -f "$target" && test ! -L "$target" || exit 1
"""
        if data is None:
            script += 'cat -- "$target"'
        else:
            script += f"""tmp=$(mktemp "$target.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp"
test "$(sha256sum < "$tmp" | cut -d' ' -f1)" = {hashlib.sha256(data).hexdigest()}
test "$(sha256sum < "$target" | cut -d' ' -f1)" = {hashlib.sha256(previous).hexdigest()}
test ! -L "$target"
mv -f -- "$tmp" "$target"
"""
        return private_run([*ssh_base_command(remote), script], data or b"")

    def sync_file(self, plan: Payload, *, apply: bool) -> None:
        """Verify both authorities before interruption, then deliver exactly the checked edit."""
        cfg = self.config
        if cfg.provider.type not in (ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE):
            return
        if self.cluster and cfg.provider.type == ProviderType.SQLITE:
            return
        with tempfile.TemporaryDirectory() as temp:
            local = Path(self.entry.root) if self.entry.config else None
            roots = [local] if local else []
            remote_bytes = b""
            relative = ""
            if self.entry.remote:
                copy = Path(temp)
                path = provider_local_path(copy, cfg)
                relative = path.relative_to(copy).as_posix()
                if path.parent != copy / "provider":
                    raise RuntimeError("Deploy the dedicated provider directory before editing.")
                remote_bytes = self.remote_file(relative)
                atomic_bytes(path, remote_bytes)
                roots.append(copy)
            for root in roots:
                provider = provider_from_config(root, cfg)
                users = require_configured_schema(provider)
                if apply and revision(users) == plan["target"]:
                    continue
                if revision(users) != plan["provider"]:
                    raise RuntimeError(
                        "Provider delivery is stale. Review the authoritative revision."
                    )
                if not apply or plan["target"] == plan["provider"]:
                    continue
                name = plan["username"]
                folder = plan["folder_id"]
                reference = cfg.shared_folders[folder].reference(folder) if folder else ""
                next_users = change(users, plan["action"], name, reference, plan["upload"])
                if revision(next_users) != plan["target"]:
                    raise RuntimeError("Unexpected target provider revision.")
                if plan["action"] == "private":
                    provider.assign_private(users, find_user(next_users, name))
                else:
                    provider.replace_if_unchanged(users, next_users)
                if revision(provider.read()) != plan["target"]:
                    raise RuntimeError("Provider publication could not be verified.")
                if root != local:
                    self.remote_file(
                        relative, provider_local_path(root, cfg).read_bytes(), remote_bytes
                    )

    def write_definition(self, config: SFTPWardenConfig) -> None:
        """Persist a checked definition edit without deploying other changes."""
        from sftpwarden.config import dump_config

        data = dump_config(config).encode()
        if self.entry.remote:
            previous = self.remote_file("sftpwarden.yaml")
            if read_remote_config(previous) not in (self.config, config):
                raise RuntimeError("Remote configuration changed.")
            self.remote_file("sftpwarden.yaml", data, previous)
        if self.entry.config:
            path = Path(self.entry.config)
            reject_symlink(path)
            if load_config(path) != self.config:
                raise RuntimeError("Local configuration changed.")
            atomic_bytes(path, data)


def read_remote_config(content: bytes) -> SFTPWardenConfig:
    """Parse private remote settings using the normal configuration loader."""
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "sftpwarden.yaml"
        atomic_bytes(path, content)
        return load_config(path)


def selected_target(entry: ContextEntry) -> FolderTarget:
    """Resolve the authoritative configuration for this management context."""
    if entry.config:
        require_no_pending_transition(entry)
        config = load_config(entry.config)
    elif entry.remote:
        path = remote_path_expression(entry.remote.remote_config)
        data = private_run([*ssh_base_command(entry.remote), f"test ! -L {path} && cat -- {path}"])
        config = read_remote_config(data)
    else:
        raise RuntimeError("Missing project configuration.")
    return FolderTarget(entry, config)
