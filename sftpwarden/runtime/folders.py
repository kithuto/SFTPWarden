"""Persistent folder identities, retained ownership and membership transitions."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, StrictBool, StrictInt, TypeAdapter

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.config.access import FolderId, SharedFolder
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import canonical_user, folder_id
from sftpwarden.utils.errors import RuntimeError

if TYPE_CHECKING:
    from sftpwarden.runtime.core import ResolvedUser, RuntimeState, RuntimeUserState


class FolderState(SharedFolder):
    """An immutable destination and its accumulated authorized creator IDs."""

    relative_root: str
    gid: StrictInt = Field(ge=1000, lt=2**32 - 1)
    owners: list[StrictInt]
    pending: StrictBool
    status: Literal["active", "retired", "destroyed"] = "active"
    previous: list[str] = Field(default_factory=list)

    @property
    def group(self) -> str:
        """Return a short group name outside the account namespace."""
        return f"swf.{self.gid}"


def read_folders(
    data: dict[str, Any], users: dict[str, RuntimeUserState]
) -> dict[str, FolderState]:
    """Accept legacy private state but never infer missing shared history."""
    version = data.get("version", 1)
    if version not in (1, 2, 3) or (version != 3 and "folders" in data):
        raise RuntimeError("Invalid runtime identity version.")
    if version == 3 and (
        not isinstance(data.get("users"), dict)
        or type(data.get("pending")) is not bool
        or any(
            type(record.get(key)) is not bool
            for record in data["users"].values()
            for key in ("detached", "disabled")
        )
    ):
        raise RuntimeError("Incomplete assignment history.")
    folders = TypeAdapter(dict[FolderId, FolderState]).validate_python(
        data["folders"] if version == 3 else {}
    )
    uids = {identity.uid for identity in users.values()}
    used = uids | {identity.gid for identity in users.values()}
    history: set[str] = set()
    for name, folder in folders.items():
        refs = [*folder.previous, folder.reference(name)]
        if (
            folder.relative_root != f".shared/{name}"
            or folder.gid in used
            or not set(folder.owners) <= uids
            or len(folder.owners) != len(set(folder.owners))
            or (folder.pending and not data.get("pending"))
            or len(refs) != len(set(refs))
            or history.intersection(refs)
            or (folder.status != "active" and folder.pending)
        ):
            raise RuntimeError("Inconsistent shared folder state.")
        used.add(folder.gid)
        history.update(refs)
    for identity in users.values():
        if identity.detached and (identity.shared_folder or not identity.disabled or version != 3):
            raise RuntimeError("Invalid detached identity.")
        if identity.shared_folder is not None:
            binding = folders.get(identity.shared_folder)
            if binding is None or binding.status != "active" or identity.uid not in binding.owners:
                raise RuntimeError("Unrecognized shared identity.")
    return folders


def resolve_history(
    config: SFTPWardenConfig, users: ProviderUsers, state: RuntimeState
) -> ProviderUsers:
    """Interpret omissions against durable assignments, including read-only sources."""
    resolved = []
    if users.schema_version < 3 and (
        state.folders or any(u.detached for u in state.users.values())
    ):
        raise RuntimeError("Shared identity history requires user schema v3.")
    obsolete = {ref for f in state.folders.values() for ref in f.previous}
    for name, folder in state.folders.items():
        definition = config.shared_folders.get(name)
        if folder.status == "destroyed":
            obsolete.add(folder.reference(name))
        elif folder.status == "active" and definition is None:
            raise RuntimeError("Retire the folder before removing its definition.")
        elif definition and definition.generation != folder.generation:
            raise RuntimeError("Cannot replace an existing folder generation.")
    if any(f.reference(name) in obsolete for name, f in config.shared_folders.items()):
        raise RuntimeError("Destroyed folder generation cannot be reused.")
    for user in users.users:
        if user.shared_folder:
            binding = state.folders.get(folder_id(config, user.shared_folder))
            if binding and binding.status == "retired":
                raise RuntimeError("Retired folders cannot accept assignments.")
        old = state.users.get(user.username)
        if old and (old.shared_folder or old.detached):
            prior = SFTPUser(
                username=user.username,
                shared_folder=old.shared_folder,
                detached=old.detached,
                disabled=old.disabled,
            )
            user = canonical_user(user, config, previous=prior)
        elif (
            old
            and (user.shared_folder or user.detached)
            and (Path(config.server.data_dir) / user.username).exists()
        ):
            raise RuntimeError("An existing private root requires reviewed conversion.")
        resolved.append(user)
    return ProviderUsers(schema_version=users.schema_version, users=resolved)


def reserve_folders(
    config: SFTPWardenConfig, state: RuntimeState, resolved: list[ResolvedUser], used: set[int]
) -> dict[str, FolderState]:
    """Allocate from the high end so private and shared reservations cannot overlap."""
    folders = {name: folder.model_copy(deep=True) for name, folder in state.folders.items()}
    for existing, folder in folders.items():
        definition = config.shared_folders.get(existing)
        if (
            definition
            and folder.status != "destroyed"
            and definition.upload_dir != folder.upload_dir
        ):
            raise RuntimeError("Cannot change a retained shared directory through refresh.")
    used.update(f.gid for f in folders.values())
    used.update(value for user in resolved for value in (user.uid, user.gid))
    candidate = config.uid_gid.end
    for user in sorted(resolved, key=lambda u: u.spec.username):
        reference = user.spec.shared_folder
        if not reference:
            continue
        name = folder_id(config, reference)
        if name not in folders or folders[name].status == "destroyed":
            previous = folders.get(name)
            while candidate in used:
                candidate -= 1
            if candidate < config.uid_gid.start:
                raise RuntimeError("No free shared folder GID.")
            folders[name] = FolderState(
                relative_root=f".shared/{name}",
                upload_dir=config.shared_folders[name].upload_dir,
                generation=config.shared_folders[name].generation,
                previous=[*previous.previous, previous.reference(name)] if previous else [],
                gid=candidate,
                owners=[],
                pending=True,
            )
            used.add(candidate)
        owners = folders[name].owners
        if user.uid not in owners:
            owners.append(user.uid)
    return folders


def managed_home(config: SFTPWardenConfig, user: SFTPUser) -> str:
    """Construct only managed paths. Detached users have no data root."""
    if user.detached:
        return "/nonexistent"
    if user.shared_folder:
        return f"{config.server.data_dir}/.shared/{folder_id(config, user.shared_folder)}"
    return f"{config.server.data_dir}/{user.username}"
