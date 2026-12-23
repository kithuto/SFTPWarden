"""Descriptor-relative inspection and replay of approved folder changes."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from sftpwarden.runtime.shared_storage import DIRECTORY, linux, managed_group, mount_id, trusted
from sftpwarden.services.recovery_capacity import archive_limits
from sftpwarden.utils.archives import archive_path_key, archive_relative_path
from sftpwarden.utils.errors import RuntimeError

Tree = dict[str, dict[str, Any]]


@contextmanager
def data_parent(
    root: Path, relative: str, *, create_namespace: bool = False
) -> Iterator[tuple[int, str, int]]:
    """Pin every ancestor, refusing missing roots, symlinks and nested mounts."""
    parts = archive_relative_path(relative).parts
    if (
        relative != PurePosixPath(*parts).as_posix()
        or not root.is_absolute()
        or ".." in root.parts
        or root == Path("/")
    ):
        raise RuntimeError("Invalid managed data root.")
    with ExitStack() as stack:
        fd = os.open("/", DIRECTORY)
        stack.callback(os.close, fd)
        for part in root.parts[1:]:
            trusted(fd, mount_id(fd))
            fd = os.open(part, DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        mount = mount_id(fd)
        trusted(fd, mount)
        for part in parts[:-1]:
            if create_namespace and part == ".shared":
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            fd = os.open(part, DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
            trusted(fd, mount)
        yield fd, parts[-1], mount


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def _read(fd: int, mount: int) -> dict[str, Any]:
    before = os.fstat(fd)
    directory = stat.S_ISDIR(before.st_mode)
    if not directory and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1):
        raise RuntimeError("Only ordinary files and directories can be reviewed.")
    if mount_id(fd) != mount or before.st_mode & 0o5000:
        raise RuntimeError("Nested mount or unsupported special mode.")
    if any(
        attr in linux.listxattr(fd)
        for attr in ("system.posix_acl_access", "system.posix_acl_default", "security.capability")
    ):
        raise RuntimeError("Remove unsupported ACLs or capabilities before maintenance.")
    digest = ""
    if not directory:
        with os.fdopen(os.dup(fd), "rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if _identity(os.fstat(fd)) != _identity(before):
        raise RuntimeError("File changed during inventory.")
    return dict(
        device=before.st_dev,
        inode=before.st_ino,
        directory=directory,
        size=0 if directory else before.st_size,
        uid=before.st_uid,
        gid=before.st_gid,
        mode=stat.S_IMODE(before.st_mode),
        sha256=digest,
    )


def inventory(root: Path, relative: str, *, missing_ok: bool = False) -> Tree:
    """Hash the pinned files, never opening devices, links or untrusted paths."""
    result: Tree = {}
    seen: set[str] = set()
    expanded = 0

    def visit(parent: int, name: str, path: str, mount: int) -> None:
        nonlocal expanded
        key = archive_path_key(archive_relative_path(path or "root"))
        if path and key in seen:
            raise RuntimeError("Case or Unicode collision in the recovery archive.")
        if path:
            seen.add(key)
        with ExitStack() as stack:
            pin = os.open(name, linux.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, pin)
            info = os.fstat(pin)
            if (
                not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or mount_id(pin) != mount
            ):
                raise RuntimeError("Unsupported link, device or nested mount.")
            if stat.S_ISREG(info.st_mode):
                expanded += info.st_size
            archive_limits(len(result) + 1, expanded, 0)
            fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            result[path] = _read(fd, mount)
            if stat.S_ISDIR(info.st_mode):
                for child in sorted(os.listdir(fd)):
                    visit(fd, child, f"{path}/{child}" if path else child, mount)
            if _identity(info) != _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise RuntimeError("Folder changed during inventory.")

    with data_parent(root, relative) as (parent, name, mount):
        if missing_ok and name not in os.listdir(parent):
            return {}
        visit(parent, name, "", mount)
    if not result[""]["directory"]:
        raise RuntimeError("The reviewed root must be a directory.")
    return result


def shared_modes(tree: Tree, upload: str, uid: int, primary: int, group: int) -> Tree:
    """Derive exact owner and permission changes for one private subtree."""
    if upload not in tree or not tree[upload]["directory"]:
        raise RuntimeError("Missing private upload directory.")
    after: Tree = {}
    for path, item in tree.items():
        info = item.copy()
        if info["mode"] & 0o7000:
            raise RuntimeError("Unsupported private mode.")
        if not path or upload.startswith(path + "/"):
            if not info["directory"] or info["uid"] or info["gid"] or info["mode"] & 0o022:
                raise RuntimeError("Untrusted private chroot ancestor.")
        else:
            if path != upload and not path.startswith(upload + "/"):
                raise RuntimeError("Unreviewed content outside the upload directory.")
            if (info["uid"], info["gid"]) != (uid, primary):
                raise RuntimeError("Unexpected private document owner.")
            info.update(
                uid=0 if path == upload else uid,
                gid=group,
                mode=0o2770 if info["directory"] else 0o660,
            )
        after[path] = info
    return after


def move_root(root: Path, source: str, destination: str, approved: Tree) -> None:
    """Rename exactly once, refusing even an empty replacement destination."""
    import ctypes

    with (
        data_parent(root, source) as (old, name, mount),
        data_parent(root, destination, create_namespace=True) as (new, target, other),
    ):
        if name not in os.listdir(old):
            if target not in os.listdir(new):
                raise RuntimeError(
                    "Missing source and destination. Recover from the verified copy."
                )
            return
        if mount != other or target in os.listdir(new) or inventory(root, source) != approved:
            raise RuntimeError("Source or destination changed before move.")
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.renameat2(old, os.fsencode(name), new, os.fsencode(target), 1):
            raise RuntimeError("Atomic no-replace folder move failed.")
        os.fsync(old)
        os.fsync(new)


def deletion_order(path: str) -> tuple[int, str]:
    """Stable postorder across process restarts and JSON serialization."""
    return (-len(PurePosixPath(path).parts), path)


def reconcile_tree(
    root: Path,
    relative: str,
    before: Tree,
    after: Tree,
    *,
    completed: set[str] | None = None,
    record: Callable[[str, bool], None] | None = None,
    intent: str | None = None,
) -> None:
    """Replay only the verified original, intermediate or final inode of each step."""
    deleting = not after
    done = completed or set()
    actual = inventory(root, relative, missing_ok=deleting)
    expected = before.keys() - done
    if deleting and intent is not None and intent not in actual:
        expected.discard(intent)
        if record:
            record(intent, True)
    if actual.keys() != expected:
        raise RuntimeError("Unexpected inventory during folder recovery.")
    for path, item in actual.items():
        old = before[path]
        if deleting:
            if item != old:
                raise RuntimeError("Reviewed deletion target changed.")
        elif item not in (
            old,
            after[path],
            {**old, "uid": after[path]["uid"], "gid": after[path]["gid"]},
        ):
            raise RuntimeError("Reviewed conversion target changed.")

    with data_parent(root, relative) as (base, name, mount):
        for path in sorted(actual, key=deletion_order):
            if not deleting and actual[path] == after[path]:
                continue
            with ExitStack() as stack:
                parts = (name, *PurePosixPath(path).parts)
                parent = base
                for index, component in enumerate(parts):
                    fd = os.open(
                        component, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY, dir_fd=parent
                    )
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    approved = actual["/".join(parts[1 : index + 1])]
                    if (info.st_dev, info.st_ino, mount_id(fd)) != (
                        approved["device"],
                        approved["inode"],
                        mount,
                    ):
                        raise RuntimeError("Replaced folder component.")
                    if index < len(parts) - 1:
                        parent = fd
                if _read(fd, mount) != actual[path]:
                    raise RuntimeError("Approved entry changed before mutation.")
                if deleting:
                    if record:
                        record(path, False)
                    if _identity(
                        os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    ) != _identity(info):
                        raise RuntimeError("Replaced deletion target.")
                    remove = os.rmdir if actual[path]["directory"] else os.unlink
                    remove(parts[-1], dir_fd=parent)
                    os.fsync(parent)
                    if record:
                        record(path, True)
                else:
                    desired = after[path]
                    os.fchown(fd, desired["uid"], desired["gid"])
                    with managed_group(desired["gid"]):
                        os.fchmod(fd, desired["mode"])
                    os.fsync(fd)
    if inventory(root, relative, missing_ok=deleting) != after:
        raise RuntimeError("Folder verification failed after mutation.")
