from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml

from sftpwarden.config import (
    FILE_PROVIDER_TYPES,
    DeployTarget,
    ProviderType,
    RemoteStorage,
    SFTPWardenConfig,
    load_config,
    provider_local_path,
)
from sftpwarden.contexts import ContextEntry, ContextType, resolve_context
from sftpwarden.providers import BaseProvider, provider_from_config
from sftpwarden.providers.documents import parse_provider_document
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.refresh import refresh_context
from sftpwarden.services.provider_schema import write_provider_schema_backup
from sftpwarden.services.schema_transition import (
    publish_schema_transition,
    require_no_pending_transition,
)
from sftpwarden.users import ProviderUsers, users_fingerprint
from sftpwarden.users.policy import canonical_users
from sftpwarden.users.schemas import migrate_provider_users
from sftpwarden.users.schemas import user_schema as user_schema_for
from sftpwarden.users.service import upsert_user
from sftpwarden.utils.errors import ProviderError, SFTPWardenError
from sftpwarden.utils.files import write_private_text
from sftpwarden.utils.state_transactions import state_transaction
from sftpwarden.watcher import editable_sync_target, sync_target

ProviderFormat = Literal["yaml", "csv", "json"]
ImportMode = Literal["merge", "replace"]


@dataclass(frozen=True)
class ProviderMutationResult:
    """Result returned by provider transfer operations."""

    source_count: int
    destination_count: int
    changed: bool
    runtime_changed: bool
    refresh_output: str | None = None
    sync_output: str | None = None
    deploy_required: bool = False
    manual_action: str | None = None


def resolve_provider_context(
    *, context_name: str | None = None, config_path: str | None = None
) -> tuple[ContextEntry, SFTPWardenConfig, BaseProvider]:
    """Resolve a context, config, and provider.

    Parameters
    ----------
    context_name
        Optional context name.
    config_path
        Optional config path.

    Returns
    -------
    tuple
        Context entry, config, and provider.
    """
    entry = resolve_context(config_path=config_path, context_name=context_name)
    if not entry.root or not entry.config:
        raise ProviderError(
            f"Context {entry.name} has no local provider configuration.",
            suggestion="Use a local or remote local-sync context for provider transfer commands.",
        )
    config = load_config(entry.config)
    return entry, config, provider_from_config(entry.root, config)


def read_context_users(
    *, context_name: str | None = None, config_path: str | None = None
) -> tuple[ContextEntry, ProviderUsers]:
    """Read users from a resolved context.

    Parameters
    ----------
    context_name
        Optional context name.
    config_path
        Optional config path.

    Returns
    -------
    tuple[ContextEntry, ProviderUsers]
        Resolved context and users.
    """
    entry, _config, provider = resolve_provider_context(
        context_name=context_name,
        config_path=config_path,
    )
    require_no_pending_transition(entry)
    return entry, require_configured_schema(provider)


def serialize_users(users: ProviderUsers, fmt: ProviderFormat) -> str:
    """Serialize users in a provider transfer format.

    Parameters
    ----------
    users
        Users to serialize.
    fmt
        Output format.

    Returns
    -------
    str
        Serialized users.
    """
    schema = user_schema_for(users.schema_version)
    data = schema.users_to_mapping(users)
    if fmt == "json":
        return json.dumps(data, indent=2, sort_keys=True) + "\n"
    if fmt == "yaml":
        return yaml.safe_dump(data, sort_keys=False)
    output = io.StringIO()
    fieldnames = schema.csv_fieldnames()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for user in users.users:
        writer.writerow(schema.csv_row_from_user(user))
    return output.getvalue()


def deserialize_users(text: str, fmt: ProviderFormat) -> ProviderUsers:
    """Deserialize users from a provider transfer format.

    Parameters
    ----------
    text
        Input text.
    fmt
        Input format.

    Returns
    -------
    ProviderUsers
        Parsed users.
    """
    return parse_provider_document(text, fmt)


def infer_format(path: str | Path | None, explicit: str | None = None) -> ProviderFormat:
    """Infer a provider transfer format.

    Parameters
    ----------
    path
        Optional file path.
    explicit
        Optional explicit format.

    Returns
    -------
    ProviderFormat
        Resolved format.
    """
    if explicit:
        if explicit not in {"yaml", "csv", "json"}:
            raise ProviderError("Provider format must be yaml, csv, or json.")
        return cast(ProviderFormat, explicit)
    suffix = Path(path).suffix.lower() if path is not None else ".yaml"
    if suffix == ".json":
        return "json"
    if suffix == ".csv":
        return "csv"
    return "yaml"


def export_provider_users(
    *,
    context_name: str | None,
    config_path: str | None,
    output: str | None,
    fmt: ProviderFormat,
) -> tuple[ContextEntry, str]:
    """Export provider users.

    Parameters
    ----------
    context_name
        Optional context name.
    config_path
        Optional config path.
    output
        Optional output path.
    fmt
        Output format.

    Returns
    -------
    tuple[ContextEntry, str]
        Context and serialized users.
    """
    entry, users = read_context_users(context_name=context_name, config_path=config_path)
    if not output and any(u.ftp_password_hash for u in users.users):
        raise ProviderError("Export restricted credentials only to a private output file.")
    text = serialize_users(users, fmt)
    if deserialize_users(text, fmt) != users:
        raise ProviderError("Export would lose provider fields. Choose a lossless format.")
    if output:
        destination = Path(output)
        config = load_config(entry.config)
        protected = [Path(entry.config)]
        if config.provider.type in FILE_PROVIDER_TYPES:
            protected.append(provider_local_path(Path(entry.root), config))
        if any(
            destination.resolve() == path.resolve()
            or (destination.exists() and path.exists() and destination.samefile(path))
            for path in protected
        ):
            raise ProviderError("Export must use a separate output file.")
        write_private_text(destination, text)
    return entry, text


def import_provider_users(
    *,
    context_name: str | None,
    input_path: str,
    mode: ImportMode,
    fmt: ProviderFormat,
    dry_run: bool = False,
    no_refresh: bool = False,
) -> ProviderMutationResult:
    """Import users into a provider.

    Parameters
    ----------
    context_name
        Destination context name.
    input_path
        Input file path.
    mode
        Merge or replace behavior.
    fmt
        Input format.
    dry_run
        Whether to avoid writing.
    no_refresh
        Whether to skip automatic refresh.

    Returns
    -------
    ProviderMutationResult
        Import result.
    """
    users = deserialize_users(Path(input_path).read_text(encoding="utf-8"), fmt)
    entry, config, provider = resolve_provider_context(context_name=context_name)
    return write_provider_users(
        entry=entry,
        config=config,
        provider=provider,
        source_users=users,
        mode=mode,
        dry_run=dry_run,
        no_refresh=no_refresh,
    )


def copy_provider_users(
    *,
    from_context: str,
    to_context: str,
    mode: ImportMode,
    dry_run: bool = False,
    no_refresh: bool = False,
) -> ProviderMutationResult:
    """Copy users between providers.

    Parameters
    ----------
    from_context
        Source context name.
    to_context
        Destination context name.
    mode
        Merge or replace behavior.
    dry_run
        Whether to avoid writing.
    no_refresh
        Whether to skip automatic refresh.

    Returns
    -------
    ProviderMutationResult
        Copy result.
    """
    _source_entry, source_users = read_context_users(context_name=from_context)
    entry, config, provider = resolve_provider_context(context_name=to_context)
    return write_provider_users(
        entry=entry,
        config=config,
        provider=provider,
        source_users=source_users,
        mode=mode,
        dry_run=dry_run,
        no_refresh=no_refresh,
    )


def retire_imported_credentials(
    entry: ContextEntry, before: ProviderUsers, after: ProviderUsers
) -> str | None:
    """Retire changed or reintroduced identities without delaying revocation."""
    from sftpwarden.security.vault import revision
    from sftpwarden.services.manager_storage import manager_for

    old = {u.username: revision(u) for u in before.users if u.account_id}
    new = {u.username: revision(u) for u in after.users if u.account_id}
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    if not changed:
        return None
    try:
        manager = manager_for(entry)
        if manager.state.vault:
            retired = {
                name: record.revision
                for name, record in manager.state.vault.records.items()
                if name in changed and record.revision in (old.get(name), new.get(name))
            }
            if retired:
                manager.state.withdrawn.update(retired)
                manager.commit("import-withdraw")
    except (SFTPWardenError, OSError):
        return "Check password manager withdrawals before restoring any previous credentials."
    return None


def write_provider_users(
    *,
    entry: ContextEntry,
    config: SFTPWardenConfig,
    provider: BaseProvider,
    source_users: ProviderUsers,
    mode: ImportMode,
    dry_run: bool,
    no_refresh: bool,
) -> ProviderMutationResult:
    """Write provider users with merge or replace behavior.

    Parameters
    ----------
    entry
        Destination context.
    config
        Destination project config.
    provider
        Destination provider.
    source_users
        Source users.
    mode
        Merge or replace behavior.
    dry_run
        Whether to avoid writing.
    no_refresh
        Whether to skip automatic refresh.

    Returns
    -------
    ProviderMutationResult
        Mutation result.
    """
    require_no_pending_transition(entry)
    if config.provider.query:
        raise ProviderError("Custom queries are read-only. Provision changes upstream.")
    current = require_configured_schema(provider)
    if current.schema_version < 3 and source_users.schema_version == 3:
        raise ProviderError("Migrate the destination explicitly to schema v3 before import.")
    target_schema = max(current.schema_version, source_users.schema_version)
    next_users = migrate_provider_users(source_users, to_version=target_schema)
    if mode == "merge":
        merged = migrate_provider_users(current, to_version=target_schema)
        for user in next_users.users:
            merged = upsert_user(merged, user)
        next_users = merged

    next_users = canonical_users(next_users, config, previous=current)
    from sftpwarden.services.access_status import guard_transfer

    if dry_run:
        guard_transfer(entry, config, current, next_users)
    changed = current != next_users
    runtime_changed = users_fingerprint(current) != users_fingerprint(next_users)
    sync_output = None
    refresh_output = None
    deploy_required = False
    manual_action = None
    if not dry_run and changed:
        schema_changed = current.schema_version != next_users.schema_version
        with state_transaction(Path(entry.config)):
            require_no_pending_transition(entry)
            live = load_config(entry.config)
            if (
                live.provider != config.provider
                or live.shared_folders != config.shared_folders
                or live.ftp != config.ftp
            ):
                raise ProviderError("Provider configuration changed before import.")
            guard_transfer(entry, config, current, next_users)
            if config.provider.type == ProviderType.YAML and target_schema < 3:
                from sftpwarden.services.manager_storage import manager_for

                known = {u.account_id for u in current.users if u.account_id}
                if (
                    any(u.account_id and u.account_id not in known for u in next_users.users)
                    and not manager_for(entry).state.yaml_ready
                ):
                    raise ProviderError(
                        "Deploy an identity-aware runtime before importing YAML IDs."
                    )
            if schema_changed:
                backup = write_provider_schema_backup(entry.root, current)
                publish_schema_transition(
                    entry,
                    config,
                    current,
                    next_users,
                    provider=provider,
                    backup_path=str(backup),
                )
            else:
                provider.replace_if_unchanged(current, next_users)
            withdrawal = retire_imported_credentials(entry, current, next_users)
        if not schema_changed:
            sync_output = sync_provider_file_if_needed(entry, config)
        if schema_changed:
            deploy_required = True
            manual_action = (
                "Provider schema and config changed. Run `sftpwarden deploy` to apply them."
            )
        elif config.deploy.target == DeployTarget.KUBERNETES and config.provider.type in {
            ProviderType.YAML,
            ProviderType.CSV,
        }:
            deploy_required = True
        elif (
            config.deploy.target == DeployTarget.KUBERNETES
            and config.provider.type == ProviderType.SQLITE
        ):
            manual_action = (
                "SQLite provider changes were saved locally only. SQLite provider files are "
                "not copied into Kubernetes PVCs automatically; use YAML/CSV deploy sync for "
                "declarative file providers or a database provider for production Kubernetes."
            )
        elif runtime_changed and not no_refresh:
            refresh_output = refresh_context(entry)
        if withdrawal:
            manual_action = " ".join(filter(None, (manual_action, withdrawal)))
    return ProviderMutationResult(
        source_count=len(source_users.users),
        destination_count=len(next_users.users),
        changed=changed,
        runtime_changed=runtime_changed,
        refresh_output=refresh_output,
        sync_output=sync_output,
        deploy_required=deploy_required,
        manual_action=manual_action,
    )


def sync_provider_file_if_needed(entry: ContextEntry, config: SFTPWardenConfig) -> str | None:
    """Sync a local provider file for remote local-sync contexts.

    Parameters
    ----------
    entry
        Destination context.
    config
        Destination project config.

    Returns
    -------
    str | None
        Sync output, or ``None`` when no sync is needed.
    """
    if entry.type != ContextType.REMOTE or entry.storage != RemoteStorage.LOCAL_SYNC:
        return None
    target = editable_sync_target(entry, config)
    if not target:
        return None
    return sync_target(entry, target.local_path, target.remote_path)
