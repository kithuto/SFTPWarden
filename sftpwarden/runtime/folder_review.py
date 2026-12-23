"""Read-only inventory of the applied deployment and the recovery boundary."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from sftpwarden.config import FILE_PROVIDER_TYPES, SFTPWardenConfig, runtime_config_fingerprints
from sftpwarden.runtime import core
from sftpwarden.runtime.admission import process_info, service_process, verify_session_binary
from sftpwarden.runtime.folder_delivery import OPERATION, digest, revision
from sftpwarden.runtime.folder_tree import Tree, inventory, shared_modes
from sftpwarden.runtime.folders import reserve_folders
from sftpwarden.runtime.host_keys import read_keys
from sftpwarden.runtime.lifecycle import process_identity, read_json
from sftpwarden.runtime.membership import check_groups, group_members
from sftpwarden.runtime.recovery import (
    BLOCK_FILE,
    RECOVERY_FILE,
    shared_metadata,
    validate_data_owner,
)
from sftpwarden.services.backup_inventory import Inventory
from sftpwarden.services.provider_transfer import serialize_users
from sftpwarden.services.recovery_capacity import archive_limits, volumes
from sftpwarden.services.recovery_contract import HELPER, data_revision
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.service import find_user, upsert_user
from sftpwarden.utils.archives import archive_path_key, archive_relative_path, check_source_tree
from sftpwarden.utils.errors import RuntimeError

RECEIPT = "folder-receipt.json"


def host_identity(path: Path) -> str:
    """Bind the safety copy to the deployed host keys."""
    keys = read_keys(path)
    if not keys:
        raise RuntimeError("Missing recovery host identity.")
    return digest({name: public.hex() for name, (_, public) in keys.items()})


def sessions(directory: Path, uids: set[int]) -> list[dict[str, Any]]:
    """Return only redacted process identities from the managed daemons."""
    listener = read_json(directory / "lifecycle.json").get("sshd", {})
    result = []
    for pid in sorted(int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()):
        if service_process(pid, uids, listener):
            info = process_info(pid)
            if info:
                result.append(
                    dict(
                        session=f"{pid}-{process_identity(pid)}",
                        uid=info[1],
                        protocol="sftp" if info[0] == "sshd-session" else "ftp",
                    )
                )
    return result


def require_idle(tree: Tree, directory: Path) -> None:
    """Check pinned inodes, including unlinked names held by other processes."""
    # A worker changing effective IDs can briefly become non-dumpable. Retry
    # a complete scan, never treat an inaccessible descriptor as closed.
    for attempt in range(6):
        try:
            _inspect_handles(tree, directory)
            return
        except PermissionError:
            if attempt == 5:
                raise RuntimeError("Cannot verify all retained handles. Retry when idle.") from None
            time.sleep(0.2)


def _inspect_handles(tree: Tree, directory: Path) -> None:
    identities = {(entry["device"], entry["inode"]) for entry in tree.values()}
    owners = {item["uid"] for item in tree.values()}

    def unavailable(pid: int) -> None:
        info = process_info(pid)
        if (
            info
            and info[:2] == ("sshd-session", 0)
            and service_process(pid, {0}, read_json(directory / "lifecycle.json").get("sshd", {}))
        ):
            # OpenSSH's privileged monitor owns no SFTP file handles. Its
            # unprivileged child is inspected independently below.
            return
        if info and info[1] in owners:
            raise PermissionError

    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            handles = list((process / "fd").iterdir())
        except FileNotFoundError:
            continue
        except PermissionError:
            unavailable(int(process.name))
            continue
        for handle in handles:
            try:
                info_stat = handle.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                unavailable(int(process.name))
                continue
            if (info_stat.st_dev, info_stat.st_ino) in identities:
                raise RuntimeError("A reviewed entry is still open.")


def capture_scope(
    config: SFTPWardenConfig,
    users: ProviderUsers,
    state: core.RuntimeState,
    source: str,
    tree: Tree,
) -> dict[str, Any]:
    """Bound the full capture and staging size before denying access."""
    root = Path(config.server.data_dir)
    directory = Path(config.server.state_dir)
    keys = Path(config.server.host_keys_dir)
    identity = host_identity(keys)
    sizes: dict[str, int] = {}
    names: set[str] = set()

    def add(name: str, size: int) -> None:
        key = archive_path_key(archive_relative_path(name))
        if key in names:
            raise RuntimeError("Archive name collision.")
        names.add(key)
        sizes[name] = size

    add("data", 0)
    reviewed: Inventory = {}
    for child in root.iterdir():
        objects = tree if child.name == source else inventory(root, child.name)
        for path, item in objects.items():
            name = f"data/{child.name}" + ("/" + path if path else "")
            if child.name == ".shared":
                shared_metadata(
                    name,
                    item["uid"],
                    item["gid"],
                    item["mode"],
                    item["directory"],
                    state,
                    capture=True,
                )
            else:
                validate_data_owner(name, (item["uid"], item["gid"]), state)
                if item["mode"] & 0o7000:
                    raise RuntimeError("Unsupported private recovery permissions.")
            reviewed[name] = dict(
                uid=item["uid"],
                gid=item["gid"],
                mode=item["mode"] & 0o777,
                type="directory" if item["directory"] else "file",
                size=item["size"],
                sha256=item["sha256"],
            )
            add(name, item["size"])
    from sftpwarden.runtime.recovery import validated_metadata

    validated_metadata(
        reviewed,
        state,
        config,
        {u.username: u.upload_dir for u in users.users if u.upload_dir and not u.shared_folder},
    )
    state_size = 0
    for base, prefix in ((directory, "state"), (keys, "host_keys")):
        add(prefix, 0)
        for path_obj in base.rglob("*"):
            if path_obj.name in (
                OPERATION,
                "lifecycle.json",
                "sync-status.json",
            ) or path_obj.name.startswith(".lifecycle.json."):
                continue
            info = path_obj.lstat()
            if info.st_mode & 0o7000 or not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            ):
                raise RuntimeError("Unsafe state or key in recovery inventory.")
            size = info.st_size if stat.S_ISREG(info.st_mode) else 0
            add(f"{prefix}/{path_obj.relative_to(base).as_posix()}", size)
            state_size += size
    provider_size = 0
    if config.provider.type in FILE_PROVIDER_TYPES:
        original = Path(config.provider.path)
        check_source_tree(original)
        provider_size = original.stat().st_size
        if original.with_name(original.name + "-wal").exists():
            raise RuntimeError("Checkpoint SQLite before the conversion review.")
        add(f"provider/{original.name}", provider_size)
    else:
        add("provider/ftp.key", 32)
    snapshot = len(serialize_users(users, "json").encode())
    ftps = None
    if config.ftp.tls:
        from sftpwarden.runtime.ftp_recovery import MARKER
        from sftpwarden.runtime.ftp_recovery import identity as tls_identity

        ftps = tls_identity(config.ftp)
        add(f"state/{MARKER}", len(json.dumps(ftps).encode()))
    add("provider/users.json", snapshot)
    # Reserve YAML quoting, Compose interpolation, tar records and the full
    # indented JSON member inventory, including escaping and large numeric IDs.
    generated = 65536 + len(config.model_dump_json().encode()) * 8
    add("sftpwarden.yaml", generated)
    add(config.docker.compose_file, generated)
    metadata = generated + sum(384 + len(json.dumps(name)) for name in sizes)
    add("manifest.json", metadata)
    entries = len(sizes)
    expanded = sum(sizes.values())
    archive_limits(entries, expanded, max(metadata, snapshot))
    journal = 4 * len(json.dumps(tree).encode()) + 2**20
    capacity = volumes(
        [
            (directory, journal + state_size, 8),
            (root, 4096, 2),
            (Path(tempfile.gettempdir()), state_size + provider_size * 2 + 2 * generated, entries),
        ]
    )
    return dict(
        host_identity=identity,
        helper=HELPER,
        ftps=ftps,
        data_revision=data_revision(reviewed),
        mounts=digest([(p.stat().st_dev, p.stat().st_ino) for p in (root, directory, keys)]),
        entries=entries,
        expanded=expanded,
        metadata=metadata,
        volumes=capacity,
    )


def change(
    users: ProviderUsers, action: str, name: str, reference: str, upload: str
) -> ProviderUsers:
    """Compute one exact revision without changing unrelated records or credentials."""
    if action in ("retire", "destroy"):
        return users
    user = find_user(users, name)
    updated = users.model_copy(deep=True)
    if action == "remove":
        updated.users = [u for u in updated.users if u.username != name]
        return updated
    values = user.model_dump()
    if action == "detach":
        if user.shared_folder != reference:
            raise RuntimeError("The account is not a member of this folder.")
        values.update(shared_folder=None, disabled=True, detached=True, upload_dir=None)
    elif action == "private":
        if not user.detached:
            raise RuntimeError("Private assignment requires a detached account.")
        values.update(shared_folder=None, disabled=True, detached=False, upload_dir=upload)
    elif action in ("convert", "attach"):
        if action == "attach" and not user.detached:
            raise RuntimeError("Detach the account or convert its existing private tree first.")
        if action == "convert" and (
            user.shared_folder or user.detached or user.upload_dir != upload
        ):
            raise RuntimeError("Conversion requires a private account and matching upload path.")
        values.update(shared_folder=reference, detached=False, upload_dir=None)
    else:
        raise RuntimeError("Unknown folder operation.")
    return upsert_user(users, SFTPUser.model_validate(values))


def preview(
    config: SFTPWardenConfig,
    users: ProviderUsers,
    state: core.RuntimeState,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Bind the plan to current identities, credentials, membership and filesystem state."""
    action = request["action"]
    name = request.get("username", "")
    folder = request.get("folder_id", "")
    directory = Path(config.server.state_dir)
    root = Path(config.server.data_dir)
    if any((directory / path).exists() for path in (RECOVERY_FILE, BLOCK_FILE)) or state.pending:
        raise RuntimeError("Finish pending recovery or reconciliation first.")
    if users.schema_version != 3 and action != "remove":
        raise RuntimeError("Migrate and deploy provider schema v3 first.")
    if config.provider.query and action not in ("destroy", "retire"):
        raise RuntimeError("This provider is read-only. Edit membership upstream.")
    core.validate_retained_data(config, state)
    plan = core.build_runtime_plan(config, users, state)
    if plan.changed or plan.fingerprint != state.fingerprint:
        raise RuntimeError("Refresh the deployed provider before maintenance.")
    verify_session_binary()
    check_groups(state.folders, state, set())
    identity = state.users.get(name)
    existing = state.folders.get(folder)
    definition = config.shared_folders.get(folder)
    if action in ("convert", "attach", "detach") and not definition:
        raise RuntimeError("Deploy the matching shared folder definition first.")
    reference = definition.reference(folder) if definition else folder
    upload = definition.upload_dir if definition else request.get("upload", "upload")
    desired = change(users, action, name, reference, upload)
    result: dict[str, Any] = dict(
        action=action,
        folder_id=folder,
        username=name,
        upload=upload,
        review_scope=request.get("review_scope", ""),
        deployment=runtime_config_fingerprints(config)[1],
        provider=revision(users),
        target=revision(desired),
        state=digest(json.loads(core.state_path(config).read_bytes())),
        delete_files=bool(request.get("delete_files")),
        source="",
        before={},
        after={},
        prior_running=True,
    )
    uids = {identity.uid} if identity else set()
    if action in ("retire", "destroy"):
        if not existing or existing.status != ("active" if action == "retire" else "retired"):
            raise RuntimeError("The expected active or retired folder is missing.")
        if action == "destroy" and definition:
            raise RuntimeError("Deploy retirement before destruction.")
        if (
            any(u.shared_folder == folder for u in state.users.values())
            or group_members(existing.group)
            or any(u.shared_folder == existing.reference(folder) for u in users.users)
        ):
            raise RuntimeError("Remove all members, including disabled and pending assignments.")
        tree = inventory(root, existing.relative_root)
        for path, item in tree.items():
            shared_metadata(
                "data/" + existing.relative_root + ("/" + path if path else ""),
                item["uid"],
                item["gid"],
                item["mode"],
                item["directory"],
                state,
                capture=True,
            )
        require_idle(tree, directory)
        result.update(
            source=existing.relative_root,
            before=tree,
            owners=existing.owners,
            generation=existing.reference(folder),
            upload=existing.upload_dir,
        )
    elif not identity:
        raise RuntimeError("Missing applied account identity.")
    elif action == "convert":
        if (
            existing
            and existing.status != "destroyed"
            or os.path.lexists(root / ".shared" / folder)
        ):
            raise RuntimeError("Conversion requires an unused destination.")
        tree = inventory(root, name)
        assigned = find_user(desired, name)
        reserved = reserve_folders(
            config,
            state,
            [core.ResolvedUser(assigned, identity.uid, identity.gid)],
            core.used_identity_ids(users, state),
        )[folder]
        check_groups({**state.folders, folder: reserved}, state, set())
        target = shared_modes(tree, upload, identity.uid, identity.gid, reserved.gid)
        result.update(
            source=name,
            destination=reserved.model_dump(),
            before=tree,
            after=target,
            scope=capture_scope(config, users, state, name, tree),
        )
        result["host_identity"] = result["scope"]["host_identity"]
        result["recovery"] = {
            k: result["scope"][k] for k in ("helper", "data_revision", "mounts", "ftps")
        }
        uids = {u.uid for u in state.users.values()}
        present = {u.username for u in users.users}
        admitted = group_members(config.server.group)
        result["retained_private"] = sorted(
            n
            for n, u in state.users.items()
            if n not in present
            and n in admitted
            and not config.sync.disable_missing_users
            and not (u.disabled or u.detached or u.shared_folder)
        )
    elif action == "private" and os.path.lexists(root / name):
        raise RuntimeError("Private reassignment cannot hide or adopt retained data.")
    elif action == "remove" and result["delete_files"]:
        if identity.detached or identity.shared_folder:
            raise RuntimeError("Only verified private accounts support file deletion.")
        tree = inventory(root, name)
        for path, item in tree.items():
            validate_data_owner(f"data/{name}/{path or 'root'}", (item["uid"], item["gid"]), state)
        result.update(source=name, before=tree)
    result["impact"] = {
        "convert": "Disconnect all project sessions. Share listed files with future members.",
        "destroy": "Irreversibly erase all listed data. No automatic backup.",
        "retire": "Remove the definition. Retain all data until separate destruction.",
        "detach": "Disconnect and disable this account. Keep credentials and data.",
        "private": "Assign a private root while disabled.",
        "attach": "Share all folder data with this account once explicitly enabled.",
        "remove": "Revoke this account and delete its private data."
        if result["delete_files"]
        else "Revoke this account and retain its data.",
    }[action]
    result["uids"] = sorted(uids)
    result["sessions"] = sessions(directory, uids)
    result["revision"] = digest({k: v for k, v in result.items() if k != "scope"})
    return result
