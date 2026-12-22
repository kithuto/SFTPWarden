from __future__ import annotations

import io
import json
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from sftpwarden.config import (
    FILE_PROVIDER_TYPES,
    DeployTarget,
    ProviderType,
    SFTPWardenConfig,
    load_config,
    provider_local_path,
)
from sftpwarden.contexts import ContextEntry, ContextType, resolve_context
from sftpwarden.providers import provider_for_config, provider_from_config
from sftpwarden.providers.destination import destination_fingerprint
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.runtime.core import RuntimeState, effective_users
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.runtime.folders import resolve_history
from sftpwarden.security.sql_credentials import KEY_FILE
from sftpwarden.services import manager_recovery, recovery_contract
from sftpwarden.services.backup_inventory import Inventory, OwnershipReader, add_payload, add_source
from sftpwarden.services.backup_manifest import validate_backup_manifest
from sftpwarden.services.manager_storage import LocalStore, manager_for
from sftpwarden.services.password_manager import Manager
from sftpwarden.services.provider_transfer import serialize_users
from sftpwarden.services.recovery_capacity import ArchiveLimits, archive_limits
from sftpwarden.services.restore_target import inspect_empty_target, publish_fresh_files
from sftpwarden.users import ProviderUsers
from sftpwarden.users.policy import runtime_fingerprint
from sftpwarden.utils._version import get_version
from sftpwarden.utils.archives import (
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_MEMBERS,
    MAX_METADATA_BYTES,
    archive_path_key,
    archive_relative_path,
    check_managed_path,
    check_source_tree,
    extract_private_archive,
)
from sftpwarden.utils.errors import RuntimeError, SFTPWardenError
from sftpwarden.utils.persistence import atomic_binary_output, file_lock
from sftpwarden.utils.sqlite import snapshot_sqlite
from sftpwarden.utils.state_transactions import state_transaction

BACKUP_SCHEMA_VERSION = recovery_contract.FORMAT


@dataclass(frozen=True)
class BackupResult:
    """Backup or restore result."""

    path: Path
    entries: list[str]
    safety_backup: Path | None = None
    target_root: Path | None = None
    target_state: str | None = None


def create_backup(
    *,
    context_name: str | None,
    output: str | None,
    include_data: bool = False,
    dry_run: bool = False,
    maintenance: bool = False,
) -> BackupResult:
    """Create a SFTPWarden project backup.

    Parameters
    ----------
    context_name
        Optional context name.
    output
        Optional output path.
    include_data
        Whether to include SFTP user data.
    dry_run
        Whether to avoid writing the archive.

    Returns
    -------
    BackupResult
        Backup result.
    """
    entry = resolve_context(context_name=context_name, read_only=dry_run)
    if dry_run:
        return _capture(entry, output, include_data, dry_run, maintenance)
    manager = manager_for(entry)
    target = Path(output) if output else default_backup_path(entry.name)
    if entry.config:
        selected = load_config(entry.config)
        paths = [Path(entry.config), Path(entry.root) / selected.docker.compose_file]
        if selected.provider.type in FILE_PROVIDER_TYPES:
            paths.append(provider_local_path(Path(entry.root), selected))
        if target.resolve() in {file.resolve() for file in paths}:
            raise RuntimeError("Backup output conflicts with a required source file.")
    if entry.root and any(
        (Path(entry.root) / part).resolve() in target.resolve().parents
        for part in ("data", "state", "host_keys", "provider", ".sftpwarden-manager")
    ):
        raise RuntimeError("Backup output must be outside managed storage.")
    if not manager.raw:
        return _capture(entry, output, include_data, dry_run, maintenance)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".sftpwarden-capture-") as work:
        staged = Path(work) / "capture.tar.gz"
        result = _capture(entry, str(staged), include_data, False, maintenance)
        manager_recovery.rewrite(staged, target, manager)
    return BackupResult(path=target, entries=result.entries)


def _capture(
    entry: ContextEntry, output: str | None, include_data: bool, dry_run: bool, maintenance: bool
) -> BackupResult:
    if entry.type == ContextType.REMOTE:
        from sftpwarden.services.backup_remote import create_remote_runtime_backup

        return create_remote_runtime_backup(
            entry,
            Path(output) if output else default_backup_path(entry.name),
            include_data=include_data,
            dry_run=dry_run,
            maintenance=maintenance,
        )
    root = Path(entry.root)
    config_path = Path(entry.config)
    config = load_config(config_path)
    output_path = Path(output) if output else default_backup_path(entry.name)
    if config.deploy.target == DeployTarget.KUBERNETES:
        from sftpwarden.services.backup_kubernetes import create_kubernetes_backup

        return create_kubernetes_backup(
            config, output_path, include_data=include_data, maintenance=maintenance, dry_run=dry_run
        )
    if maintenance:
        from sftpwarden.services.backup_runtime import create_runtime_backup

        return create_runtime_backup(
            entry,
            output_path,
            include_data=include_data,
            dry_run=dry_run,
        )
    for directory in ("state", "host_keys", *(("data",) if include_data else ())):
        try:
            has_runtime_material = any(
                not (
                    directory == "state"
                    and config.provider.type == ProviderType.SQLITE
                    and config.provider.user_schema == 3
                    and item.name in {KEY_FILE, f".{KEY_FILE}.lock"}
                )
                for item in (root / directory).iterdir()
            )
        except FileNotFoundError:
            has_runtime_material = False
        if has_runtime_material:
            raise RuntimeError(
                "Runtime recovery material requires an explicit --maintenance backup.",
                suggestion="Pause external writers and use --maintenance to capture Linux mounts.",
            )
    entries = backup_entries(root, config, include_data=include_data, config_path=config_path)
    if dry_run:
        return BackupResult(path=output_path, entries=entries)

    write_backup_archive(
        output_path=output_path,
        root=root,
        entries=entries,
        context_name=entry.name,
        provider_type=config.provider.type.value,
        include_data=include_data,
        config_path=config_path,
    )
    return BackupResult(path=output_path, entries=entries)


def restore_backup(
    *,
    context_name: str | None,
    backup_path: str,
    include_data: bool = False,
    dry_run: bool = False,
    target_root: str | None = None,
    maintenance: bool = False,
    provider_context: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> BackupResult:
    """Restore a SFTPWarden project backup.

    Parameters
    ----------
    context_name
        Optional context name.
    backup_path
        Backup archive path.
    include_data
        Whether to restore SFTP user data.
    dry_run
        Whether to avoid writing files.

    Returns
    -------
    BackupResult
        Restore result.
    """
    if target_root is not None and context_name is not None:
        raise RuntimeError("Select either --root for fresh recovery or an existing --context.")
    if provider_context is not None and target_root is None and context_name is None:
        raise RuntimeError(
            "--provider-context requires an explicit --root or remote recovery --context."
        )
    if target_root is not None and maintenance:
        raise RuntimeError("Restore maintenance applies to an existing local context, not --root.")
    archive_path = Path(backup_path)
    if not archive_path.exists():
        raise RuntimeError(f"Backup file not found: {archive_path}")

    with tempfile.TemporaryDirectory(prefix="sftpwarden-restore-") as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(archive_path, "r:gz") as archive:
            headers = safe_extract(archive, tmp_path, private_staging=True)
        manifest = validate_backup_manifest(tmp_path, headers)
        without_data = not include_data or "data" not in manifest.entries
        shared_without_data = bool(manifest.config.shared_folders) and without_data
        if shared_without_data and warn:
            warn(
                "Warning: shared folders will be empty. Use --include-data on both backup "
                "and restore to recover documents."
            )
        if manifest.manager:
            clean = tmp_path / "runtime-only.tar.gz"
            manager_recovery.rewrite(archive_path, clean, None)
            runtime_archive = clean
        else:
            runtime_archive = archive_path
        entries = [
            entry
            for entry in manifest.entries
            if include_data or (entry != "data" and not entry.startswith("data/"))
        ]
        if target_root is not None:
            if provider_context is not None:
                from sftpwarden.services.restore_external import restore_external_fresh

                fresh_root, safety = restore_external_fresh(
                    target_root,
                    provider_context,
                    tmp_path,
                    manifest,
                    entries,
                    dry_run=dry_run,
                )
                if manifest.manager and not dry_run:
                    manager_recovery.restore(
                        Manager(LocalStore(fresh_root), str(fresh_root.resolve())),
                        manifest.manager,
                        dry=False,
                    )
                if manifest.config.docker.compose_file not in entries:
                    entries.append(manifest.config.docker.compose_file)
                return BackupResult(
                    path=archive_path,
                    entries=entries,
                    target_root=fresh_root,
                    safety_backup=safety,
                    target_state="empty",
                )
            fresh_root = inspect_empty_target(
                target_root,
                manifest,
                source=tmp_path,
                entries=entries,
            )
            if not dry_run:
                publish_fresh_files(fresh_root, tmp_path, entries, manifest)
                if manifest.manager:
                    manager_recovery.restore(
                        Manager(LocalStore(fresh_root), str(fresh_root.resolve())),
                        manifest.manager,
                        dry=False,
                    )
            return BackupResult(
                path=archive_path,
                entries=entries,
                target_root=fresh_root,
                target_state="empty",
            )
        entry = resolve_context(context_name=context_name, read_only=True)
        destination = manager_for(entry)
        manager_recovery.restore(destination, manifest.manager, dry=True)
        if entry.type == ContextType.REMOTE:
            from sftpwarden.services.restore_remote import restore_fresh_remote

            if (
                entry.remote is None
                or entry.remote.compose_file != manifest.config.docker.compose_file
            ):
                raise RuntimeError("Recovery Compose filename differs from the remote context.")
            remote_archive = runtime_archive
            if manifest.config.provider.type not in FILE_PROVIDER_TYPES:
                from sftpwarden.services.restore_external import protected_provider, rebind_archive

                if provider_context is None:
                    raise RuntimeError(
                        "Remote external recovery requires --provider-context naming "
                        "the separately recovered local project."
                    )
                protected = resolve_context(context_name=provider_context, read_only=True)
                destination_provider = protected_provider(protected, manifest)
                remote_archive = tmp_path / "protected-recovery.tgz"
                rebind_archive(tmp_path, manifest, destination_provider, remote_archive)
            elif provider_context is not None:
                raise RuntimeError("--provider-context only applies to external database recovery.")
            restore_fresh_remote(
                entry,
                remote_archive,
                include_data=include_data,
                dry_run=dry_run,
                protected_external=provider_context is not None,
            )
            manager_recovery.restore(destination, manifest.manager, dry=dry_run)
            return BackupResult(path=archive_path, entries=entries, target_state="empty")
        if provider_context is not None:
            raise RuntimeError(
                "Use --provider-context with fresh --root or remote --context recovery."
            )
        root = Path(entry.root) if entry.root else None
        if root is not None:
            try:
                selected = load_config(entry.config)
            except (OSError, ValueError, SFTPWardenError):
                selected = None  # The damaged-target classifier below retains the original.
            if selected is not None and selected.deploy.target == DeployTarget.KUBERNETES:
                from sftpwarden.services.restore_kubernetes import restore_new_cluster

                restore_new_cluster(
                    entry,
                    selected,
                    runtime_archive,
                    tmp_path,
                    manifest,
                    include_data=include_data,
                    dry_run=dry_run,
                )
                manager_recovery.restore(destination, manifest.manager, dry=dry_run)
                return BackupResult(path=archive_path, entries=entries, target_state="empty")
            from sftpwarden.services.preserve_damaged import (
                DamagedTargetError,
                preserve_readable_project,
            )
            from sftpwarden.services.restore_existing import restore_existing_files

            if shared_without_data or (
                without_data
                and (
                    (selected is not None and selected.shared_folders)
                    or (root / "data" / ".shared").exists()
                )
            ):
                raise RuntimeError(
                    "Shared recovery without documents requires an empty destination. Use --root."
                )

            try:
                restored_root, safety = restore_existing_files(
                    entry,
                    tmp_path,
                    manifest,
                    entries,
                    include_data=include_data,
                    dry_run=dry_run,
                    maintenance=maintenance,
                )
            except DamagedTargetError:
                if dry_run:
                    raise
                preservation = preserve_readable_project(
                    root,
                    entries,
                    root.resolve().parent / default_backup_path("damaged-preservation").name,
                )
                raise RuntimeError(
                    (
                        "The damaged target was not replaced. Readable files were "
                        "preserved with an omission inventory; this is not a complete "
                        "backup."
                    ),
                    suggestion=(
                        f"Keep the original and {preservation}. "
                        "Restore the validated input into a separate empty --root."
                    ),
                ) from None
            manager_recovery.restore(manager_for(entry), manifest.manager, dry=dry_run)
            return BackupResult(
                path=archive_path,
                entries=entries,
                safety_backup=safety,
                target_root=restored_root,
                target_state="existing",
            )
        raise RuntimeError("The selected context has no inspectable recovery destination.")


def create_remote_backup(
    *,
    entry: ContextEntry,
    output: str | None,
    include_data: bool,
    dry_run: bool,
    maintenance: bool = False,
) -> BackupResult:
    """Compatibility entry point for authoritative remote maintenance capture."""
    from sftpwarden.services.backup_remote import create_remote_runtime_backup

    return create_remote_runtime_backup(
        entry,
        Path(output) if output else default_backup_path(entry.name),
        include_data=include_data,
        dry_run=dry_run,
        maintenance=maintenance,
    )


def write_backup_archive(
    *,
    output_path: Path | None,
    root: Path,
    entries: list[str],
    context_name: str,
    provider_type: str,
    include_data: bool,
    config_path: Path | None = None,
    stream: BinaryIO | None = None,
    sources: dict[str, Path] | None = None,
    ownership: OwnershipReader | None = None,
    consistency: str = "provider-snapshot-only",
    topology: str = "project-files",
    applied_fingerprint: str | None = None,
    live_provider_path: Path | None = None,
) -> None:
    """Write a backup archive from a prepared root directory.

    Parameters
    ----------
    output_path
        Target archive path.
    root
        Directory containing files to archive.
    entries
        Relative entries to include.
    context_name
        Context name stored in manifest.
    provider_type
        Provider type stored in manifest.
    include_data
        Whether the backup includes SFTP data.
    """
    selected_config = config_path or root / "sftpwarden.yaml"
    if (output_path is None) == (stream is None):
        raise RuntimeError("Select exactly one backup output path or stream.")
    with state_transaction(selected_config), ExitStack() as stack:
        config = load_config(selected_config)
        provider = provider_from_config(root, config)
        state_dir = (sources or {}).get("state", root / "state")
        provider.state_dir = state_dir
        # A failed required provider read must propagate before publication.
        users = require_configured_schema(provider)
        physical_snapshot = None
        provider_path = None
        if config.provider.type in FILE_PROVIDER_TYPES:
            provider_path = provider_local_path(root, config)
            stack.enter_context(file_lock(provider_path))
            check_source_tree(provider_path)
            if config.provider.type == ProviderType.SQLITE:
                staging = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(
                            prefix="sftpwarden-provider-snapshot-",
                        )
                    )
                )
                physical_snapshot = staging / "provider.sqlite"
                snapshot_sqlite(provider_path, physical_snapshot)
                physical_provider = provider_for_config(config.provider, physical_snapshot)
                physical_provider.project = config
                physical_provider.state_dir = (sources or {}).get("state", root / "state")
                users = require_configured_schema(physical_provider)
                if (
                    physical_provider.sql_reader
                    and physical_provider.sql_reader.key
                    and "state" not in entries
                ):
                    raise RuntimeError("Backup must include the SQLite recovery key.")
            else:
                users = require_configured_schema(provider)

        evaluated = datetime.now(UTC)

        def verify_policy() -> None:
            if live_provider_path is not None:
                live = provider_for_config(config.provider, live_provider_path)
                live.project = config
                live.state_dir = state_dir
                if require_configured_schema(live) != users:
                    raise RuntimeError("Mounted provider changed during capture.")
            if (
                load_config(selected_config) != config
                or require_configured_schema(provider) != users
            ):
                raise RuntimeError(
                    "Provider changed during recovery capture; no archive was published."
                )
            if applied_fingerprint is not None:
                # Compare the same effective snapshot as refresh, but archive the
                # original credentials, including disabled and expired entries.
                history = RuntimeState.load(state_dir / "state.json")
                current = resolve_history(config, users, history)
                active = effective_users(config, current, datetime.now(UTC))
                if runtime_fingerprint(config, active) != applied_fingerprint:
                    raise RuntimeError(
                        "Provider policy differs from the applied runtime. Refresh before capture."
                    )

        if applied_fingerprint is not None:
            verify_policy()
        _write_prepared_archive(
            output_path=output_path,
            root=root,
            entries=entries,
            context_name=context_name,
            provider_type=provider_type,
            include_data=include_data,
            config_path=selected_config,
            users_json=serialize_users(users, "json"),
            users=users,
            evaluated=evaluated,
            applied=applied_fingerprint is not None and "state" in entries,
            provider_path=provider_path,
            physical_snapshot=physical_snapshot,
            stream=stream,
            sources=sources or {},
            ownership=ownership,
            consistency=consistency,
            topology=topology,
            verify_policy=verify_policy,
            provider_destination=destination_fingerprint(config.provider),
            recovery_key=provider.sql_reader.key
            if getattr(provider, "sql_reader", None)
            and provider.sql_reader
            and config.provider.type != ProviderType.SQLITE
            else None,
        )


def _write_prepared_archive(
    *,
    output_path: Path | None,
    root: Path,
    entries: list[str],
    context_name: str,
    provider_type: str,
    include_data: bool,
    config_path: Path,
    users_json: str,
    users: ProviderUsers,
    evaluated: datetime,
    applied: bool,
    provider_path: Path | None,
    physical_snapshot: Path | None,
    stream: BinaryIO | None,
    sources: dict[str, Path],
    ownership: OwnershipReader | None,
    consistency: str,
    topology: str,
    verify_policy: Callable[[], None] | None = None,
    provider_destination: str | None = None,
    recovery_key: bytes | None = None,
) -> None:
    """Publish only a complete supported archive, preserving any old output on failure."""
    normalized: dict[str, str] = {}
    for relative in entries:
        path = archive_relative_path(relative)
        name = path.as_posix()
        key = archive_path_key(path)
        if key in normalized or key in {"manifest.json", "provider/users.json"}:
            raise RuntimeError("Backup entries conflict with archive recovery metadata.")
        normalized[key] = name
        source = sources.get(name) or check_managed_path(root, name)
        check_source_tree(source)
        if output_path is not None and (
            output_path.resolve() == source.resolve()
            or (source.is_dir() and source.resolve() in output_path.resolve().parents)
        ):
            raise RuntimeError(
                "Backup output must be outside the selected source files/directories."
            )
    required = [config_path.relative_to(root).as_posix()]
    if provider_path is not None:
        required.append(provider_path.relative_to(root).as_posix())
    if any(name not in normalized.values() for name in required):
        raise RuntimeError("Backup entries omit required configuration or provider files.")
    kind = "conversion" if consistency == "fenced-runtime" else "runtime" if applied else "project"
    manifest: dict[str, Any] = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "kind": kind,
        "helper": recovery_contract.HELPER,
        "provider_revision": revision(users),
        "created_at": evaluated.isoformat(),
        "manager_required": "absent",
        "sftpwarden_version": get_version(),
        "context": context_name,
        "provider": provider_type,
        "include_data": include_data,
        "entries": entries,
        "config_path": config_path.relative_to(root).as_posix(),
        "consistency": consistency,
        "topology": topology,
        "provider_destination": provider_destination,
    }
    inventory: Inventory = {}
    with (
        (
            atomic_binary_output(output_path) if output_path is not None else nullcontext(stream)
        ) as output_stream,
        tarfile.open(fileobj=output_stream, mode="w:gz") as archive,
    ):
        for relative in entries:
            source = sources.get(relative) or root / relative
            if source == provider_path and physical_snapshot is not None:
                source = physical_snapshot
            add_source(archive, source, relative, inventory, ownership=ownership)
        add_payload(archive, "provider/users.json", users_json.encode("utf-8"), inventory)
        if applied and (tls := load_config(config_path).ftp).tls:
            from sftpwarden.runtime.ftp_recovery import MARKER, identity

            manifest["ftps"] = identity(tls)
            add_payload(
                archive, f"state/{MARKER}", json.dumps(manifest["ftps"]).encode(), inventory
            )
        if recovery_key is not None:
            add_payload(archive, "provider/ftp.key", recovery_key, inventory)
        if verify_policy is not None:
            verify_policy()
        manifest["members"] = inventory
        if applied:
            config = load_config(config_path)
            state = RuntimeState.load(sources.get("state", root / "state") / "state.json")
            manifest["runtime"] = recovery_contract.runtime_evidence(
                state, config, users, inventory, evaluated, include_data=include_data
            )
        recovery_contract.seal(manifest)
        manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        metadata_size = len(manifest_text.encode("utf-8"))
        archive_limits(
            len(inventory) + 1,
            sum(int(item["size"]) for item in inventory.values()) + metadata_size,
            max(metadata_size, len(users_json.encode("utf-8"))),
            writer=ArchiveLimits(MAX_ARCHIVE_MEMBERS, MAX_ARCHIVE_BYTES, MAX_METADATA_BYTES),
        )
        add_text(archive, "manifest.json", manifest_text)


def remote_backup_candidates(compose_file: str, *, include_data: bool) -> list[str]:
    """Return candidate remote paths for backup.

    Parameters
    ----------
    compose_file
        Remote Compose file name.
    include_data
        Whether SFTP user data should be included.

    Returns
    -------
    list[str]
        Candidate relative paths.
    """
    candidates = [
        "sftpwarden.yaml",
        compose_file,
        "users.yaml",
        "users.csv",
        "users.sqlite",
        "host_keys",
        "state",
    ]
    if include_data:
        candidates.append("data")
    return sorted(dict.fromkeys(candidates))


def backup_entries_from_root(root: Path, *, compose_file: str, include_data: bool) -> list[str]:
    """Return backup entries that exist under a prepared root.

    Parameters
    ----------
    root
        Prepared root directory.
    compose_file
        Compose file name to look for.
    include_data
        Whether data entries should be included.

    Returns
    -------
    list[str]
        Existing relative entries.
    """
    entries = []
    for candidate in remote_backup_candidates(compose_file, include_data=include_data):
        path = root / candidate
        if path.exists() and (include_data or candidate != "data"):
            entries.append(candidate)
    return sorted(dict.fromkeys(entries))


def backup_entries(
    root: Path,
    config: SFTPWardenConfig,
    *,
    include_data: bool,
    config_path: Path | None = None,
) -> list[str]:
    """Return backup entry paths.

    Parameters
    ----------
    root
        Project root.
    config
        Project config.
    include_data
        Whether to include user data.

    Returns
    -------
    list[str]
        Relative archive entries.
    """
    config_relative = (config_path or root / "sftpwarden.yaml").relative_to(root).as_posix()
    entries = [config_relative, config.docker.compose_file]
    if config.provider.type in FILE_PROVIDER_TYPES:
        provider_path = provider_local_path(root, config)
        entries.append(provider_path.relative_to(root).as_posix())
    for directory in ("host_keys", "state"):
        if (root / directory).exists():
            entries.append(directory)
    if include_data and (root / "data").exists():
        entries.append("data")
    return sorted(dict.fromkeys(entries))


def default_backup_path(context_name: str) -> Path:
    """Return a default backup path.

    Parameters
    ----------
    context_name
        Context name.

    Returns
    -------
    Path
        Default backup path.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return Path(f"sftpwarden-{context_name}-{stamp}-{uuid4().hex}.tar.gz")


def add_json(archive: tarfile.TarFile, name: str, data: dict[str, Any]) -> None:
    """Add JSON data to an archive."""
    add_text(archive, name, json.dumps(data, indent=2, sort_keys=True) + "\n")


def add_text(archive: tarfile.TarFile, name: str, text: str) -> None:
    """Add text to an archive."""
    encoded = text.encode("utf-8")
    info = tarfile.TarInfo(name)
    info.size = len(encoded)
    info.mode = 0o600
    archive.addfile(info, fileobj=io.BytesIO(encoded))


def safe_extract(
    archive: tarfile.TarFile,
    destination: Path,
    *,
    private_staging: bool = False,
) -> dict[str, tarfile.TarInfo]:
    """Extract a tar archive without allowing path traversal.

    Parameters
    ----------
    archive
        Archive to extract.
    destination
        Destination directory.
    """
    return extract_private_archive(archive, destination, private_staging=private_staging)
