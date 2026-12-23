"""Bound reconciliation subprocesses and terminate their entire process group."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

from sftpwarden.runtime.lifecycle import ATTEMPT_SECONDS, SHUTDOWN_SECONDS
from sftpwarden.utils.errors import RuntimeError


def report_failure(error: Exception) -> None:
    """Identify a failing runtime instruction without printing inputs or traceback data."""
    location = "unknown:0"
    frame = error.__traceback__
    while frame:
        source = Path(frame.tb_frame.f_code.co_filename)
        if source.parent == Path(__file__).parent and source.suffix == ".py":
            location = f"{source.stem}:{frame.tb_lineno}"
        frame = frame.tb_next
    print(f"Runtime failure at {location}", file=sys.stderr)


def stop_process(process: subprocess.Popen[str], *, grace: float = SHUTDOWN_SECONDS) -> None:
    """Terminate a private process group and reap its leader within a fixed grace."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=grace)
    # Descendants may survive their leader; always close this owned process group.
    try:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    except PermissionError:
        # Some POSIX hosts report EPERM while a terminated group is being reaped.
        # Do not treat that as success unless the child demonstrably exits.
        process.wait(timeout=SHUTDOWN_SECONDS)
    process.wait(timeout=SHUTDOWN_SECONDS)


def execute_pass(
    config_path: str | Path, *, force: bool = False, timeout: float = ATTEMPT_SECONDS
) -> str:
    """Apply policy with a wall-clock deadline, including provider and lock waits."""
    command = [sys.executable, "-m", "sftpwarden.runtime.worker", "--once", str(config_path)]
    if force:
        command.append("--force")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        if process.returncode:
            if re.fullmatch(r"Runtime failure at [a-z_]{1,48}:[0-9]{1,6}\n", stderr):
                print(stderr, file=sys.stderr, end="")
            raise RuntimeError("Runtime reconciliation failed; inspect the private runtime status.")
        return stdout.strip()
    except subprocess.TimeoutExpired:
        raise RuntimeError("Runtime reconciliation exceeded its deadline.") from None
    finally:
        stop_process(process, grace=0)
