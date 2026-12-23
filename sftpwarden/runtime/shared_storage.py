"""Linux-only checks for shared trees. Never change document ownership during sync."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import ModuleType

from sftpwarden.runtime.filesystem import open_private_directory
from sftpwarden.runtime.folders import FolderState
from sftpwarden.utils.errors import RuntimeError

linux: ModuleType = os
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY if os.name == "posix" else 0


@contextmanager
def managed_group(gid: int | None) -> Iterator[None]:
    """Keep setgid on managed directories without requiring CAP_FSETID."""
    if gid is None:
        yield
        return
    previous = os.getegid()
    os.setegid(gid)
    try:
        yield
    finally:
        os.setegid(previous)


def mount_id(fd: int) -> int:
    """Distinguish bind mounts even when st_dev matches."""
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise RuntimeError("Cannot verify shared mount identity.")


def trusted(fd: int, mount: int) -> None:
    """Require a trusted directory on the original data mount."""
    info = os.fstat(fd)
    if info.st_uid or info.st_mode & 0o022 or mount_id(fd) != mount:
        raise RuntimeError("Untrusted chroot ancestor or nested mount.")


def open_component(
    stack: ExitStack, parent: int, name: str, mount: int, *, create: bool, gid: int | None = None
) -> int:
    """Create only reserved components. Existing trees must already be safe."""
    trusted(parent, mount)
    new = False
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            new = True
        except FileExistsError:
            pass
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    stack.callback(os.close, fd)
    if new:
        trusted(fd, mount)
        os.fchown(fd, 0, gid or 0)
        with managed_group(gid):
            os.fchmod(fd, 0o2770 if gid else 0o755)
    if gid is None:
        trusted(fd, mount)
    else:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), mount_id(fd)) != (
            0,
            gid,
            0o2770,
            mount,
        ):
            raise RuntimeError("Invalid shared anchor ownership, mode or mount.")
    return fd


def check_documents(parent: int, folder: FolderState, mount: int) -> None:
    """Inspect through pinned descriptors without following links or opening devices."""
    for name in os.listdir(parent):
        fd = os.open(name, linux.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (
                info.st_uid not in folder.owners
                or info.st_gid != folder.gid
                or mount_id(fd) != mount
            ):
                raise RuntimeError("Unrecognized shared document owner or mount.")
            if stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o2770:
                child = os.open(".", DIRECTORY, dir_fd=fd)
                try:
                    check_documents(child, folder, mount)
                finally:
                    os.close(child)
            elif not (
                stat.S_ISREG(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o660
                and info.st_nlink == 1
            ):
                raise RuntimeError("Unsafe shared document type, link count or mode.")
        finally:
            os.close(fd)


def probe_storage(parent: int, gid: int) -> None:
    """Test setgid and real unprivileged access in a disposable sibling of the jails."""
    with tempfile.TemporaryDirectory(dir=f"/proc/self/fd/{parent}", prefix=".probe-") as work:
        os.chown(work, 0, gid)
        with managed_group(gid):
            os.chmod(work, 0o2770)  # noqa: S103 - probe the required inherited mode
        # No user-controlled path enters the probe. Each child has only its test groups.
        for uid, groups, script in (
            (65532, [gid], "os.mkdir('d',0o770); open('d/f','xb').write(b'a')"),
            (65533, [gid], "open('d/f','ab').write(b'b')"),
            (
                65534,
                [],
                "sys.exit(int(os.access('d/f',os.R_OK | os.W_OK) or os.access('d',os.X_OK)))",
            ),
        ):
            subprocess.run(
                [sys.executable, "-I", "-c", "import os,sys; os.umask(0o007); " + script],
                cwd=work,
                user=uid,
                group=65534,
                extra_groups=groups,
                check=True,
                timeout=3,
                capture_output=True,
            )
        directory = Path(work) / "d"
        file = directory / "f"
        for path, mode in ((directory, 0o2770), (file, 0o660)):
            info = path.stat()
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (65532, gid, mode):
                raise RuntimeError("Shared filesystem does not enforce ownership and inheritance.")
        if file.read_bytes() != b"ab":
            raise RuntimeError("Shared filesystem collaboration probe failed.")


def prepare_shared(root: Path, folders: dict[str, FolderState], *, inspect: bool) -> None:
    """Prepare a shared root once, independently of account order or activity."""
    if not folders:
        return
    folders = {name: folder for name, folder in folders.items() if folder.status != "destroyed"}
    if not folders and not (root / ".shared").exists():
        return
    with ExitStack() as stack:
        data = open_private_directory(root)
        stack.callback(os.close, data)
        mount = mount_id(data)
        namespace = open_component(
            stack, data, ".shared", mount, create=all(f.pending for f in folders.values())
        )
        if set(os.listdir(namespace)) - folders.keys():
            raise RuntimeError("Unknown retained shared root.")
        if inspect and folders:
            probe_storage(namespace, next(iter(folders.values())).gid)
        for name, folder in folders.items():
            with ExitStack() as handles:
                parent = open_component(handles, namespace, name, mount, create=folder.pending)
                parts = folder.upload_dir.split("/")
                for index, part in enumerate(parts):
                    if set(os.listdir(parent)) - {part}:
                        raise RuntimeError("Unmanaged path outside shared writable directory.")
                    parent = open_component(
                        handles,
                        parent,
                        part,
                        mount,
                        create=folder.pending,
                        gid=folder.gid if index == len(parts) - 1 else None,
                    )
                if inspect:
                    check_documents(parent, folder, mount)
