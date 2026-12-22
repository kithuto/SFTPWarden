"""Revoke only sessions attested by an authenticating privileged process."""

from __future__ import annotations

import os
import signal
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from sftpwarden.runtime.admission import linux, process_info, signals
from sftpwarden.runtime.lifecycle import process_identity, process_matches
from sftpwarden.utils.errors import RuntimeError

RUN = Path("/run/sftpwarden")
PROC = Path("/proc")
Credential = tuple[str, str, str]


def terminate_tree(pid: int, start: str, kind: str, lifecycle: dict[str, Any]) -> None:
    """Stop the verified parent before inventorying descendants. Pin PIDs before signaling."""
    ftp = kind == "ftp"
    expected = "vsftpd" if ftp else "sshd-session"
    listener = lifecycle["ftp" if ftp else "sshd"]
    if not process_matches(listener):
        raise RuntimeError("Cannot verify the session listener.")
    with ExitStack() as stack:
        pinned: dict[int, tuple[int, str, int]] = {}

        def pin(child: int, parent: int) -> bool:
            try:
                fd = linux.pidfd_open(child)
                stack.callback(os.close, fd)
                stamp = process_identity(child)
                info = process_info(child)
                if info is None or not stamp or (child == pid and stamp != start):
                    return False
                # vsftpd drops its authenticated parent to Alpine's nobody UID.
                owners = (0, 65534) if ftp else (0,)
                if (
                    info[0] != expected
                    or info[2] != parent
                    or (child == pid and info[1] not in owners)
                ):
                    raise RuntimeError("Cannot verify the session owner and ancestry.")
                pinned[child] = (fd, stamp, info[1])
                send(child, signal.SIGSTOP)
                return True
            except ProcessLookupError:
                return False

        def send(child: int, sig: int) -> None:
            fd, _, uid = pinned[child]
            try:
                try:
                    signals.pidfd_send_signal(fd, sig)
                except PermissionError:
                    # No CAP_KILL. Signal only the pinned child as its verified real owner.
                    original = os.geteuid()
                    try:
                        os.seteuid(uid)
                        signals.pidfd_send_signal(fd, sig)
                    finally:
                        os.seteuid(original)
            except ProcessLookupError:
                return

        if not pin(pid, listener["pid"]):
            return
        deadline = time.monotonic() + 3
        try:
            while True:
                waiting = False
                for parent in list(pinned):
                    proc = PROC / str(parent)
                    try:
                        state = (proc / "stat").read_text().rsplit(")", 1)[1].split()[0]
                        if state in ("X", "Z"):
                            continue
                        if state not in ("T", "t"):
                            waiting = True
                            continue
                        for child in (proc / "task" / str(parent) / "children").read_text().split():
                            if int(child) not in pinned and pin(int(child), parent):
                                waiting = True
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                if not waiting:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Cannot freeze the session tree.")
                time.sleep(0.005)
        finally:
            for pinned_pid in reversed(pinned):
                send(pinned_pid, signal.SIGKILL)
        while any(process_identity(p) == stamp for p, (_, stamp, _) in pinned.items()):
            if time.monotonic() >= deadline:
                raise RuntimeError("Cannot verify termination of a revoked session.")
            time.sleep(0.005)


def verify_inventory(active: set[int], uids: set[int]) -> None:
    """Reject orphaned daemons and managed channels without a privileged receipt."""
    for path in PROC.iterdir():
        if not path.name.isdecimal():
            continue
        pid = int(path.name)
        info = process_info(pid)
        if not info or info[0] not in ("sshd-session", "vsftpd"):
            continue
        name, uid, parent = info
        if parent != 1 and (uid not in uids or pid in active):
            continue
        # A multiplexed SSH channel runs below the unprivileged connection child.
        visited = {pid}
        while parent > 1 and parent not in active and parent not in visited:
            visited.add(parent)
            ancestor = process_info(parent)
            if not ancestor or ancestor[0] != name:
                break
            parent = ancestor[2]
        if parent not in active:
            # A normal logout can briefly leave a child while the kernel reaps it.
            time.sleep(0.02)
            if process_info(pid) == info:
                raise RuntimeError("Cannot verify a live transfer process.")


def reconcile(lifecycle: dict[str, Any], allowed: set[Credential], uids: set[int]) -> None:
    """Read root-only per-connection receipts under the admission lock."""
    active = set()
    for path in (RUN / "sessions").iterdir():
        if not path.name.isdecimal():
            path.unlink()
            continue
        pid = int(path.name)
        start, name, kind, token = path.read_text().split()
        if process_identity(pid) == start:
            if (name, kind, token) in allowed:
                active.add(pid)
                continue
            terminate_tree(pid, start, kind, lifecycle)
        path.unlink()
    verify_inventory(active, uids)
