"""Own sshd and the policy worker under tini, with bounded shutdown."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from sftpwarden.runtime import ftp, gate
from sftpwarden.runtime.configuration import prepare_runtime_configuration
from sftpwarden.runtime.execution import execute_pass, report_failure, stop_process
from sftpwarden.runtime.lifecycle import (
    HEARTBEAT_SECONDS,
    STARTUP_SECONDS,
    atomic_json,
    process_record,
    runtime_lock,
)


def supervise(config_path: str, command: list[str]) -> int:
    """Start policy before sshd, then stop both children if either exits."""
    config = prepare_runtime_configuration(config_path)
    directory = Path(config.server.state_dir)
    gate.initialize()
    from sftpwarden.runtime.ftp_recovery import verify

    pending_identity = verify(config.ftp, directory)
    if config.ftp.transport != "off":
        from sftpwarden.runtime.ftp_preflight import verify_storage

        verify_storage(Path(config.server.data_dir))
    daemon = ftp.prepare(config.ftp)
    lifecycle = {
        "version": 1,
        "joint": True,
        "generation": uuid4().hex,
        "owner": process_record(os.getpid()),
        "sync_enabled": config.sync.enabled,
        "interval": config.sync.interval_seconds,
        "phase": "starting",
        "heartbeat": time.monotonic(),
    }
    children: list[subprocess.Popen[str]] = []
    stopping = False

    def child_exited() -> bool:
        for index, child in enumerate(children):
            status = child.poll()
            if status is not None:
                role = "sshd" if index == 0 else "ftp" if daemon and index == 1 else "worker"
                print(f"Runtime child exited {role}:{status}", file=sys.stderr)
                return True
        return False

    def terminate(signum: int, frame: object) -> None:
        nonlocal stopping
        stopping = True
        if lifecycle["phase"] == "starting":
            raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    atomic_json(directory / "lifecycle.json", lifecycle)
    try:
        execute_pass(config_path, force=True, timeout=STARTUP_SECONDS)
        sshd = subprocess.Popen(command, text=True, start_new_session=True)
        children.append(sshd)
        lifecycle["sshd"] = process_record(sshd.pid)
        if daemon:
            listener = subprocess.Popen(daemon, text=True, start_new_session=True)
            children.append(listener)
            lifecycle.update(
                ftp=process_record(listener.pid),
                port=config.ftp.port,
                ipv6=ftp.ipv6(config.ftp),
                tls=config.ftp.transport == "explicit_tls",
            )
        # A newly spawned worker must not race the offline candidate or its receipt.
        with runtime_lock(directory):
            if config.sync.enabled:
                worker = subprocess.Popen(
                    [sys.executable, "-m", "sftpwarden.runtime.worker", config_path],
                    text=True,
                    start_new_session=True,
                )
                children.append(worker)
                lifecycle["worker"] = process_record(worker.pid)
            if child_exited():
                return 1
            gate.startup(directory, lifecycle)
            if pending_identity:
                pending_identity.unlink()
            lifecycle["phase"] = "running"
            lifecycle["heartbeat"] = time.monotonic()
            atomic_json(directory / "lifecycle.json", lifecycle)
        while not stopping:
            if child_exited():
                return 1
            gate.expire(lifecycle)
            time.sleep(HEARTBEAT_SECONDS)
            if stopping:
                break
            lifecycle["heartbeat"] = time.monotonic()
            atomic_json(directory / "lifecycle.json", lifecycle)
        return 0
    finally:
        lifecycle["phase"] = "stopping"
        try:
            (gate.RUN / "access").unlink(missing_ok=True)
            atomic_json(directory / "lifecycle.json", lifecycle)
        finally:
            for child in reversed(children):
                stop_process(child)


def main() -> int:
    """Run the container lifecycle without logging sensitive exception details."""
    try:
        return supervise(os.environ["SFTPWARDEN_CONFIG"], sys.argv[1:])
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        report_failure(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
