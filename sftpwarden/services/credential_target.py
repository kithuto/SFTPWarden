"""Named-account credential operations over the selected administrative channel."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from sftpwarden.config import ProviderType, load_config, provider_local_path
from sftpwarden.config.access import FTPConfig
from sftpwarden.contexts import ContextEntry, resolve_context
from sftpwarden.providers import provider_from_config
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.services.credentials import Issuance
from sftpwarden.services.folder_target import FolderTarget, private_run, selected_target
from sftpwarden.services.users import UserService
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.service import find_user
from sftpwarden.utils.errors import ProviderError, SFTPWardenError
from sftpwarden.utils.persistence import atomic_bytes


def request(target: FolderTarget, action: str, **kwargs: Any) -> dict[str, Any]:
    """Run a separate short-lived worker with no administrator secrets."""
    command = target.command(credentials=True, writer=action in ("write", "promote", "assign-ids"))
    data = json.dumps(dict(action=action, deployment=target.deployment, **kwargs)).encode()
    try:
        result = json.loads(private_run(command, data))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, SFTPWardenError):
        raise ProviderError("Cannot verify the credential operation at the destination.") from None


def deployed(entry: ContextEntry) -> FTPConfig | None:
    """Distinguish unavailable deployments from an applied off setting."""
    try:
        return FTPConfig.model_validate(request(selected_target(entry), "inspect")["ftp"])
    except (SFTPWardenError, OSError, ValueError, KeyError):
        return None


class Account:
    """Hold the exact provider revision reviewed before a credential prompt."""

    def __init__(self, context: str | None, name: str):
        self.entry = resolve_context(context_name=context, read_only=True)
        self.name = name
        self.local = UserService(context_name=context) if self.entry.config else None
        self.target = None if self.local else selected_target(self.entry)
        self.config = self.local.config if self.local else self._remote().config
        self.snapshot = ""
        self.users = self.read()
        self.user = find_user(self.users, name)

    def _remote(self) -> FolderTarget:
        assert self.target is not None
        return self.target

    def read(self) -> ProviderUsers:
        """Remote-only reads request one named user, never a provider export."""
        if self.local:
            return self.local.list_users()
        data = request(self._remote(), "read", username=self.name)
        if not self.snapshot:
            self.snapshot = data["snapshot"]
        return ProviderUsers(
            schema_version=data["schema"], users=[SFTPUser.model_validate(data["user"])]
        )

    def verify(self) -> SFTPUser:
        """Recheck the authoritative user before disclosure or publication."""
        if resolve_context(context_name=self.entry.name, read_only=True) != self.entry or (
            self.local and load_config(self.entry.config) != self.config
        ):
            raise ProviderError("Destination changed during credential review.")
        current = find_user(self.read(), self.name)
        if current != self.user:
            raise ProviderError("The reviewed account changed.")
        return current

    def delivery(self) -> str:
        """Prove delivery from an applied snapshot or state the uncertainty."""
        try:
            target = self.target or selected_target(self.entry)
            info = request(target, "inspect")
            if info["snapshot"] != (self.snapshot or revision(self.users)):
                return "pending"
            if self.user.password_scope == "ftp_only":
                from sftpwarden.services.access_status import access_fields

                status = access_fields(self.config, self.user, info, delivered=True)
                return "applied" if status["phase"] == "applied" else "pending"
            return "applied" if info["applied"] is True else "pending"
        except (SFTPWardenError, KeyError, OSError):
            return "unknown"

    def publish(
        self, updated: SFTPUser, issue: Issuance | None = None, *, promote: bool = False
    ) -> None:
        """Apply one reviewed account, coordinating the vault and provider."""
        self.verify()
        if updated == self.user:
            if issue and issue.key:
                issue.manager.available()
                issue.manager.current().store(issue.key, updated, issue.value)
                issue.manager.state.withdrawn.pop(self.name, None)
                issue.manager.commit("enroll", self.name)
            return
        if self.config.provider.query:
            raise ProviderError("Read-only provider. Provision the change upstream.")
        if self.local:
            self.local.issuance = issue
            self.local.publish_credential(self.users, updated, self.name, promote=promote)
            return
        with self._remote().lock():
            self.verify()
            from sftpwarden.services.access_status import guard_grant

            guard_grant(self.entry, self.config, self.user, updated, snapshot=self.snapshot)
            if issue:
                issue.prepare(self.users, updated)
            if self.config.provider.type in (ProviderType.YAML, ProviderType.CSV):
                self._replace_remote_file(updated, promote)
            else:
                request(
                    self._remote(),
                    "promote" if promote else "write",
                    username=self.name,
                    snapshot=self.snapshot,
                    user=updated.model_dump(mode="json"),
                )
            if issue:
                issue.complete(self.read())

    def _replace_remote_file(self, updated: SFTPUser, promote: bool) -> None:
        """Edit a private snapshot and replace it by digest through the SSH authority."""
        target = self._remote()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = provider_local_path(root, self.config)
            if path.parent != root / "provider":
                raise ProviderError("Deploy the dedicated provider directory before editing.")
            relative = path.relative_to(root).as_posix()
            raw = target.remote_file(relative)
            atomic_bytes(path, raw)
            provider = provider_from_config(root, self.config)
            users = provider.read()
            if revision(users) != self.snapshot:
                raise ProviderError("Remote provider changed during credential review.")
            if promote:
                provider.promote_password(users, updated)
            else:
                provider.mutate_user(users, self.name, updated)
            target.remote_file(relative, path.read_bytes(), raw)
            if find_user(self.read(), self.name) != updated:
                raise ProviderError("Remote edit is pending delivery. Inspect the provider mount.")
