"""Candidate gate for password scope, restart and independent key access."""

import os
import secrets
import shutil
import subprocess

import pytest
import yaml

from sftpwarden.security.passwords import hash_password

from .conftest import run_external
from .test_auth_policy import PolicyRuntime
from .test_auth_policy import policy_image as policy_image

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_docker,
]


def test_scope_and_explicit_promotion(tmp_path, policy_image, cleanup_stack):
    cleanup_stack.add(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    runtime = PolicyRuntime(tmp_path, policy_image, sync=True)
    cleanup_stack.add(runtime.close)
    config = runtime.inputs / "config.yaml"
    settings = yaml.safe_load(config.read_text())
    settings["auth"]["allow_password"] = True
    settings["provider"]["user_schema"] = 3
    config.write_text(yaml.safe_dump(settings))
    password = secrets.token_urlsafe(24)
    verifier = hash_password(password)
    document = yaml.safe_load((runtime.inputs / "users.yaml").read_text())
    document["schema_version"] = 3
    alice, control = document["users"]
    alice.update(
        account_id=secrets.token_hex(16),
        ftp_enabled=True,
        password_scope="ftp_only",  # noqa: S106
        ftp_password_hash=verifier,
    )
    control.update(password_scope="account", password_hash=verifier)  # noqa: S106
    (runtime.inputs / "users.yaml").write_text(yaml.safe_dump(document))
    ask = tmp_path / "askpass"
    ask.write_text('#!/bin/sh\ncat "$(dirname "$0")/credential"\n')
    ask.chmod(0o700)
    secret = tmp_path / "credential"
    secret.touch(mode=0o600)
    secret.write_text(password + "\n")

    def login(name):
        return subprocess.run(
            [
                "sftp",
                "-F",
                os.devnull,
                "-P",
                str(runtime.port),
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f'UserKnownHostsFile="{runtime.known_hosts}"',
                "-o",
                "HostKeyAlgorithms=ssh-ed25519",
                "-o",
                "IdentityAgent=none",
                "-o",
                "PreferredAuthentications=password",
                "-o",
                "NumberOfPasswordPrompts=1",
                f"{name}@127.0.0.1",
            ],
            input="pwd\n",
            text=True,
            capture_output=True,
            timeout=12,
            start_new_session=True,
            env=dict(
                os.environ, SSH_ASKPASS=str(ask), SSH_ASKPASS_REQUIRE="force", DISPLAY="synthetic"
            ),
        )

    runtime.start()
    for restart in (False, True):
        if restart:
            run_external(["docker", "restart", runtime.name])
            runtime.refresh_port()
            from .conftest import eventually

            eventually(
                lambda: runtime.connect("control").returncode == 0,
                timeout_seconds=60,
                description="control after restart",
            )
        assert runtime.connect("alice").returncode == 0
        assert login("control").returncode == 0
        denied = login("alice")
        assert denied.returncode != 0 and "Permission denied" in denied.stderr
    alice["password_hash"] = alice.pop("ftp_password_hash")
    alice["password_scope"] = "account"
    temporary = runtime.inputs / "next.yaml"
    temporary.write_text(yaml.safe_dump(document))
    temporary.replace(runtime.inputs / "users.yaml")
    run_external(
        [
            "docker",
            "exec",
            runtime.name,
            "sftpwarden",
            "runtime",
            "refresh",
            "--config",
            "/inputs/config.yaml",
        ],
        timeout=35,
    )
    assert login("alice").returncode == 0
    assert runtime.connect("alice").returncode == 0
