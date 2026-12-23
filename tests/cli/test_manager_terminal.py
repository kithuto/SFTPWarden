"""Verify the hidden prompt and single-value reveal with a real terminal."""

import os
import secrets
import select
import shutil
import subprocess
import sys
import time

import pytest


@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX pseudoterminal.")
def test_manager_terminal(tmp_path, request):
    import pty

    request.addfinalizer(lambda: shutil.rmtree(tmp_path, ignore_errors=True))

    primary = secrets.token_urlsafe(32)
    value = secrets.token_urlsafe(24)
    home = tmp_path / "home"
    env = dict(os.environ, SFTPWARDEN_HOME=str(home), NO_COLOR="1", TERM="dumb")

    def interact(args, answers):
        master, slave = pty.openpty()
        process = None
        transcript = b""
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "sftpwarden", *args],
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
            deadline = time.monotonic() + 30
            offset = 0
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    transcript += os.read(master, 65536)
                    if answers and answers[0][0].encode() in transcript[offset:]:
                        offset = len(transcript)
                        os.write(master, (answers.pop(0)[1] + "\n").encode())
                elif process.poll() is not None:
                    break
            if answers or process.poll() != 0:
                pytest.fail("Interactive manager command failed or did not complete.")
            if primary.encode() in transcript:
                pytest.fail("Master input was echoed.")
            return transcript.count(value.encode())
        finally:
            if process and process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            os.close(master)
            os.close(slave)

    assert not interact(
        ["init", "demo", "--root", str(tmp_path / "demo")],
        [
            ("Enable the password manager", ""),
            ("Master password:", primary),
            ("Repeat Master password:", primary),
            ("stored the recovery code", "y"),
        ],
    )
    source = tmp_path / "credential"
    source.touch(mode=0o600)
    source.write_text(value)
    assert not interact(
        ["user", "create", "alice", "--password-file", str(source), "--no-refresh"],
        [("Master password:", primary)],
    )
    assert (
        interact(
            ["user", "password", "show", "alice"],
            [("Master password:", primary), ("Reveal alice", "y")],
        )
        == 1
    )
