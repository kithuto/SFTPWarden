"""Linux admission barrier and process-bound revocation for assignment changes."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

from sftpwarden.runtime.lifecycle import process_matches
from sftpwarden.utils.errors import RuntimeError

linux: ModuleType = os
signals: ModuleType = signal
SESSION = Path("/usr/lib/ssh/sshd-session")
ADMISSION_RETRY_SECONDS = 0.01
SHARED_COMMAND = "internal-sftp -W -d / -u 0007 -P setstat,fsetstat,lsetstat,symlink,hardlink"


def verify_session_binary() -> None:
    """Only the exact session binary qualified by the image build may admit logins."""
    version = SESSION.with_suffix(".version").read_text().strip()
    digest = SESSION.with_suffix(".sha256").read_text().split()[0]
    if not version or hashlib.sha256(SESSION.read_bytes()).hexdigest() != digest:
        raise RuntimeError("The managed OpenSSH session binary is missing or incompatible.")
    subprocess.run(
        ["apk", "info", "-e", f"openssh-server={version}"],
        check=True,
        capture_output=True,
        timeout=5,
    )


def verify_command(candidate: Path, username: str, shared: bool, group: str) -> None:
    """Evaluate Match rules through sshd after installing the intended Linux groups."""
    result = subprocess.run(
        [
            "/usr/sbin/sshd",
            "-T",
            "-f",
            str(candidate),
            "-C",
            f"user={username},host=localhost,addr=127.0.0.1",
        ],
        check=True,
        timeout=5,
        text=True,
        capture_output=True,
    )
    lines = set(result.stdout.splitlines())
    command = SHARED_COMMAND if shared else "internal-sftp -d /"
    required = {
        "chrootdirectory %h",
        f"forcecommand {command}",
        f"allowgroups {group}",
        "allowtcpforwarding no",
        "allowagentforwarding no",
        "permittty no",
        "x11forwarding no",
    }
    if not required <= lines:
        raise RuntimeError("Unexpected effective OpenSSH confinement policy.")


@contextmanager
def admission_barrier() -> Iterator[None]:
    """Serialize with the privileged session child through its final UID switch."""
    import fcntl

    fd = os.open("/run/sftpwarden", os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Admission lock deadline exceeded.") from None
                time.sleep(ADMISSION_RETRY_SECONDS)
        yield
    finally:
        os.close(fd)


def process_info(pid: int) -> tuple[str, int, int] | None:
    """Read kernel-maintained process name, real UID and parent in this namespace."""
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except (ProcessLookupError, FileNotFoundError):
        return None
    fields = dict(line.split(":", 1) for line in lines if ":" in line)
    if fields["State"].strip().startswith("Z"):
        return None
    return fields["Name"].strip(), int(fields["Uid"].split()[0]), int(fields["PPid"])


def service_process(pid: int, uids: set[int], listener: dict[str, Any]) -> bool:
    """Require a managed UID and an unbroken process chain to the live daemon."""
    first = process_info(pid)
    if not first or first[1] not in uids:
        return False
    name, _, parent = first
    if name not in ("sshd-session", "vsftpd"):
        return False
    while parent > 1:
        if name == "sshd-session" and parent == listener.get("pid"):
            if process_matches(listener):
                return True
            break
        record = process_info(parent)
        if not record or record[0] != name:
            break
        if (
            name == "vsftpd"
            and record[1] == 0
            and os.readlink(f"/proc/{parent}/exe") == "/usr/sbin/vsftpd"
        ):
            return True
        parent = record[2]
    if process_info(pid) is not None:
        raise RuntimeError("Cannot verify affected session ancestry.")
    return False


def terminate_sessions(uids: set[int], listener: dict[str, Any]) -> None:
    """Pin each process before verifying its identity. Rescan against concurrent forks."""
    if not uids:
        return
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with ExitStack() as stack:
            sessions = []
            for path in Path("/proc").iterdir():
                if not path.name.isdigit():
                    continue
                pid = int(path.name)
                try:
                    fd = linux.pidfd_open(pid)
                    try:
                        if service_process(pid, uids, listener):
                            stack.callback(os.close, fd)
                            sessions.append((pid, fd))
                            fd = -1
                    finally:
                        if fd != -1:
                            os.close(fd)
                except (ProcessLookupError, FileNotFoundError):
                    continue
            if not sessions:
                return
            # Verify all ancestors while alive before signalling any channel.
            for pid, fd in reversed(sessions):
                try:
                    try:
                        signals.pidfd_send_signal(fd, signal.SIGKILL)
                    except PermissionError:
                        # The published container drops CAP_KILL. Use the verified
                        # session UID for this pinned process only.
                        current = process_info(pid)
                        if current is None:
                            continue
                        if current[1] not in uids:
                            raise RuntimeError("The session owner changed.") from None
                        original = os.geteuid()
                        try:
                            os.seteuid(current[1])
                            signals.pidfd_send_signal(fd, signal.SIGKILL)
                        finally:
                            os.seteuid(original)
                except ProcessLookupError:
                    continue
        time.sleep(0.01)
    raise RuntimeError("Could not verify session termination.")
