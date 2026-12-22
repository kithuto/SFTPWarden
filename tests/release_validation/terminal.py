"""Bounded private terminal for the installed Linux and macOS release contracts."""

import errno
import os
import select
import subprocess
import sys
import time

import pytest

from .conftest import ReleaseCli


def dialogue(
    cli: ReleaseCli,
    args,
    replies,
    *,
    success: bool = True,
    reveal: str | None = None,
    forbidden=(),
) -> None:
    """Check prompts and synthetic disclosure in memory without logging the transcript."""
    __tracebackhide__ = True
    controller, tty = os.openpty()
    try:
        isolated = ["-I"] if cli.env.get("SFTPWARDEN_TEST_INSTALLED_ARTIFACT") == "1" else []
        with subprocess.Popen(
            [sys.executable, *isolated, "-m", "sftpwarden", *map(str, args)],
            cwd=cli.cwd,
            env=cli.env,
            stdin=tty,
            stdout=tty,
            stderr=tty,
            start_new_session=True,
        ) as process:
            os.close(tty)
            tty = -1
            deadline = time.monotonic() + 45
            output = bytearray()
            offset = 0
            remaining = list(replies)
            try:
                while time.monotonic() < deadline:
                    if not select.select([controller], [], [], 0.25)[0]:
                        continue
                    try:
                        data = os.read(controller, 4096)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not data:
                        break
                    output.extend(data)
                    if len(output) > 65536:
                        pytest.fail("Unexpected terminal output volume.")
                    if remaining and remaining[0][0].encode() in output[offset:]:
                        _, value = remaining.pop(0)
                        offset = len(output)
                        os.write(controller, value.encode() + b"\n")
                if remaining or (process.wait(timeout=2) == 0) != success:
                    pytest.fail("Unexpected prompt sequence or terminal exit status.")
                if any(value.encode() in output for value in forbidden):
                    pytest.fail("A protected input appeared in terminal output.")
                if reveal and output.count(reveal.encode()) != 1:
                    pytest.fail("Expected one confirmed terminal disclosure.")
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        if tty >= 0:
            os.close(tty)
        os.close(controller)


def recover_and_verify(cli, root, code, password, context=None):
    """Replace the master, reject code replay, and reveal one unchanged credential."""
    __tracebackhide__ = True
    selected = ["--context", context] if context else []
    secret = code.read_text().strip()
    master = os.urandom(24).hex()
    new_code = root / "replacement-code"
    command = ["context", "password-manager", "recover", *selected, "--recovery-out"]
    dialogue(
        cli,
        [*command, new_code],
        [
            ("Recovery code:", secret),
            ("Master password:", master),
            ("Repeat Master password:", master),
        ],
        forbidden=(secret, master),
    )
    if not new_code.is_file() or new_code.read_text().strip() == secret:
        pytest.fail("Recovery did not replace the original code.")
    dialogue(
        cli,
        [*command, root / "unexpected"],
        [("Recovery code:", secret)],
        success=False,
        forbidden=(secret,),
    )
    dialogue(
        cli,
        ["user", "password", "show", "alice", *selected],
        [("Master password:", master), ("Reveal alice", "y")],
        reveal=password,
        forbidden=(master, secret),
    )
