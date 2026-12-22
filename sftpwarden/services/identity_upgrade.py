"""Idempotent 1.5 account preparation from the management installation only."""

from __future__ import annotations

import tempfile
from pathlib import Path

from sftpwarden.config import ProviderType, load_config, provider_local_path
from sftpwarden.contexts import ContextEntry, load_registry
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.documents import parse_provider_document
from sftpwarden.providers.identities import assign_missing
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.services.credential_target import request
from sftpwarden.services.folder_target import selected_target
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.services.provider_schema import write_provider_schema_backup
from sftpwarden.services.schema_transition import require_no_pending_transition
from sftpwarden.users import ProviderUsers
from sftpwarden.utils.errors import ProviderError, SFTPWardenError
from sftpwarden.utils.paths import app_home
from sftpwarden.utils.persistence import atomic_bytes
from sftpwarden.utils.state_transactions import state_transaction


def backup_users(root: Path, users: ProviderUsers) -> None:
    """Reopen the private logical backup before allowing either DDL or data changes."""
    path = write_provider_schema_backup(root, users)
    if parse_provider_document(path.read_text(encoding="utf-8"), "yaml") != users:
        raise ProviderError("Account identity backup could not be verified.")


def prepare(entry: ContextEntry, *, deployed: bool = False) -> str:
    """Keep old YAML readers online until a compatible deployment is verified."""
    if entry.manager_opt_out_pending:
        return "pending"
    config = load_config(entry.config) if entry.config else selected_target(entry).config
    if config.provider.user_schema >= 3:
        return "current"
    if config.provider.type == ProviderType.YAML:
        manager = manager_for(entry, config)
        if not deployed:
            if not manager.state.yaml_ready:
                return "deploy_required"
        else:
            target = selected_target(entry)
            if request(target, "inspect").get("identity_version") != 1:
                return "deploy_required"
            if not manager.state.yaml_ready:
                manager.state.yaml_ready = True
                manager.commit("identity-support")
    if not entry.config:
        return prepare_remote(entry)
    with state_transaction(Path(entry.config)):
        require_no_pending_transition(entry)
        if load_config(entry.config) != config:
            raise ProviderError("Configuration changed during account preparation.")
        provider = provider_from_config(entry.root, config)
        users = require_configured_schema(provider)
        if provider.identity_supported and all(u.account_id for u in users.users):
            return "current"
        provider.require_writable()
        backup_users(Path(entry.root), users)
        assign_missing(provider, users)
        return "prepared"


def prepare_remote(entry: ContextEntry) -> str:
    """Protect the remote-only provider before a checked SSH publication."""
    target = selected_target(entry)
    config = target.config
    with target.lock():
        if config.provider.type in (ProviderType.YAML, ProviderType.CSV):
            with tempfile.TemporaryDirectory() as work:
                root = Path(work)
                path = provider_local_path(root, config)
                if path.parent != root / "provider":
                    return "deploy_required"
                relative = path.relative_to(root).as_posix()
                raw = target.remote_file(relative)
                atomic_bytes(path, raw)
                provider = provider_from_config(root, config)
                users = require_configured_schema(provider)
                if all(u.account_id for u in users.users):
                    return "current"
                backup_users(app_home(), users)
                changed = assign_missing(provider, users)
                target.remote_file(relative, path.read_bytes(), raw)
                if request(target, "inspect")["snapshot"] != revision(changed):
                    return "pending"
        else:
            data = request(target, "identity-snapshot")
            users = ProviderUsers.model_validate(data["users"])
            if users.schema_version != config.provider.user_schema:
                return "pending"
            if users.users and all(u.account_id for u in users.users):
                return "current"
            backup_users(app_home(), users)
            result = request(target, "assign-ids", snapshot=revision(users))
            if request(target, "inspect")["snapshot"] != result["snapshot"]:
                return "pending"
    return "prepared"


def attempt(entry: ContextEntry, *, deployed: bool = False) -> str:
    """Isolate failures by destination and leave credentials and service running."""
    try:
        return prepare(entry, deployed=deployed)
    except (SFTPWardenError, OSError, ValueError, KeyError):
        return "pending"


def upgrade_identities(*, deployed: bool = False) -> dict[str, str]:
    """Report only the context names and outcomes in management receipts."""
    return {
        name: attempt(entry, deployed=deployed)
        for name, entry in sorted(load_registry().contexts.items())
    }
