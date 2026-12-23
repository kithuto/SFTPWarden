"""Generate private pre-upgrade projects with installed 1.4.3 readers only.

Invoke this module explicitly as described in README.md. Historical readers
must never be imported from the candidate checkout or run in ordinary CI.
"""

from __future__ import annotations

import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path

import pytest
import yaml

import sftpwarden
from sftpwarden.config import default_project_config, write_config
from sftpwarden.contexts import ContextRegistry, local_context, save_registry
from sftpwarden.providers import provider_from_config
from sftpwarden.render.compose import write_compose
from sftpwarden.services import backup_runtime
from sftpwarden.services.backup import create_backup, restore_backup
from sftpwarden.services.restore_existing import verify_safety_archive
from sftpwarden.users import ProviderUsers, SFTPUser, SFTPUserKey, users_fingerprint
from sftpwarden.users.models import public_key_fingerprint
from sftpwarden.utils.errors import RuntimeError as WardenError

from .conftest import REPO_ROOT, TEST_HASH, free_tcp_port, run_external
from .test_auth_policy import PolicyRuntime
from .test_docker_compose_runtime import generate_keypair
from .test_fresh_recovery import transfer

IMAGE = (
    "ghcr.io/kithuto/sftpwarden:1.4.3@sha256:"
    "9efcdd13ecd80803d356d7004743cc85597ee33fc47e8b0ef21b3cd4fa77db11"
)
CHART_SHA256 = "3d636f6028110b8b34c307e031580b84cdc7dad9284bd2e9354a8c3efb0b5727"
pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_docker,
]


def check_chart(root, config, provider):
    chart = Path(os.environ["SFTPWARDEN_143_CHART"])
    assert hashlib.sha256(chart.read_bytes()).hexdigest() == CHART_SHA256
    values = root / "input.yaml"
    values.write_text(
        yaml.safe_dump(
            {
                "sftpwardenConfig": (root / "sftpwarden.yaml").read_text(),
                "provider": {
                    "path": config.provider.path,
                    "bootstrapContent": provider.path.read_text(),
                },
            }
        )
    )
    values.chmod(0o600)
    result = run_external(
        ["helm", "template", "legacy", str(chart), "-f", str(values)], check=False
    )
    if result.returncode:
        pytest.fail("The installed historical chart failed to render.")
    objects = {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}
    pod = objects["StatefulSet"]["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == IMAGE.split("@")[0]
    data = objects["ConfigMap"]["data"]
    settings = yaml.safe_load(data["sftpwarden.yaml"])
    assert settings["provider"]["user_schema"] == config.provider.user_schema
    if data["users.yaml"].strip() != provider.path.read_text().strip():
        pytest.fail("Historical chart changed the provider snapshot.")
    values.unlink()


@pytest.fixture(params=[1, 2], ids=["legacy-keys", "named-keys"])
def legacy_project(request, tmp_path, monkeypatch, cleanup_stack):
    """Provide live source, verified archive, old provider and strict SFTP client."""
    assert version("sftpwarden") == "1.4.3"
    assert not Path(sftpwarden.__file__).resolve().is_relative_to(REPO_ROOT)
    run_external(["docker", "image", "inspect", IMAGE])
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setattr(backup_runtime, "remote_preparation_image", lambda: IMAGE)
    schema = request.param
    client = tmp_path / "client"
    client.mkdir(mode=0o700)
    server = PolicyRuntime(client, IMAGE, sync=False)
    root = tmp_path / server.name
    root.mkdir(mode=0o700)
    config = default_project_config(server.name, user_schema=schema)
    config.docker.image = IMAGE
    config.docker.container_name = server.name
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    config.server.host = "127.0.0.1"
    config.server.port = free_tcp_port()
    config.auth.allow_password = True
    config.sync.enabled = False
    config.healthcheck.interval_seconds = 1
    write_config(root / "sftpwarden.yaml", config)
    for name in ("data", "host_keys", "state"):
        (root / name).mkdir(mode=0o700)
    provider = provider_from_config(root, config)
    upload = "upload" if schema == 1 else "clients/acme/incoming"
    keys = {"alice": server.alice_public, "control": server.control_public}
    for username in ("erin", "former"):
        keys[username] = generate_keypair(client / username)[1]
    users = ProviderUsers(
        schema_version=schema,
        users=[
            SFTPUser(
                username=name,
                uid=index,
                gid=index,
                upload_dir=upload if name == "alice" else "upload",
                public_keys=[public] if schema == 1 else [],
                keys=[SFTPUserKey(name="office", public_key=public)] if schema == 2 else [],
            )
            for index, (name, public) in enumerate(keys.items(), 2101)
        ]
        + [SFTPUser(username="bob", uid=2105, gid=2105, password_hash=TEST_HASH)],
    )
    provider.write(users)
    context = local_context("source", root, config.provider.type)
    save_registry(ContextRegistry(default="source", contexts={"source": context}))
    artifact = write_compose(config, root, allow_local_build=False)
    compose = ["docker", "compose", "-f", str(artifact)]
    cleanup_stack.add(lambda: run_external([*compose, "down", "--volumes"]))
    run_external([*compose, "up", "-d", "--wait", "--wait-timeout", "90"])
    server.refresh_port()
    execute = ["docker", "exec", server.name]
    public = run_external(
        [*execute, "cat", "/etc/sftpwarden/host_keys/ssh_host_ed25519_key.pub"]
    ).stdout
    server.known_hosts.write_text(f"[127.0.0.1]:{server.port} {public}")
    for username in keys:
        assert server.connect(username).returncode == 0
    payload = client / "invoice"
    payload.write_bytes(f"synthetic invoice v{schema}\n".encode())
    batch = client / "batch"
    batch.write_text(f'put "{payload}" {upload}/invoice\nchmod 600 {upload}/invoice\n')
    transfer(server, batch)
    users.users = [u for u in users.users if u.username != "former"]
    erin = next(u for u in users.users if u.username == "erin")
    erin.disabled = True
    provider.write(users)
    refresh = [
        *execute,
        "sftpwarden",
        "runtime",
        "refresh",
        "--config",
        "/etc/sftpwarden/sftpwarden.yaml",
    ]
    run_external(refresh)
    # 1.4.3 compares raw provider credentials to the effective runtime fingerprint.
    # Preserve this negative case separately from the restorable legacy input.
    state = json.loads(run_external([*execute, "cat", "/var/lib/sftpwarden/state.json"]).stdout)
    assert not state["pending"]
    assert state["fingerprint"] != users_fingerprint(provider.read())
    refused = tmp_path / "refused.tar.gz"
    with pytest.raises(WardenError, match="Runtime backup capture failed"):
        create_backup(
            context_name="source", output=str(refused), include_data=True, maintenance=True
        )
    assert not refused.exists()
    assert server.connect("control").returncode == 0
    assert "Permission denied" in server.connect("erin").stderr
    erin.keys = []
    erin.public_keys = []
    provider.write(users)
    assert state["fingerprint"] == users_fingerprint(provider.read())
    run_external(refresh)
    check_chart(root, config, provider)
    archive = tmp_path / "maintenance.tar.gz"
    create_backup(context_name="source", output=str(archive), include_data=True, maintenance=True)
    verified = verify_safety_archive(archive)
    assert verified.users.schema_version == schema
    assert {u.username for u in verified.users.users} == {"alice", "control", "bob", "erin"}
    assert next(u for u in verified.users.users if u.username == "erin").disabled
    alice = next(
        u for u in yaml.safe_load(provider.path.read_text())["users"] if u["username"] == "alice"
    )
    if schema == 1:
        assert alice["public_keys"] == [server.alice_public] and not alice.get("keys")
    else:
        assert alice["keys"][0]["name"] == "office" and not alice.get("public_keys")
    member = verified.members[f"data/alice/{upload}/invoice"]
    assert (member["uid"], member["gid"], member["mode"]) == (2101, 2101, 0o600)
    assert member["sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()

    def check_runtime():
        state = json.loads(run_external([*execute, "cat", "/var/lib/sftpwarden/state.json"]).stdout)
        assert not state["pending"]
        for index, name in enumerate([*keys, "bob"], 2101):
            entry = state["users"][name]
            assert (entry["uid"], entry["gid"]) == (index, index)
            assert entry["disabled"] == (name in {"erin", "former"})
        assert server.connect("control").returncode == 0
        for name in ("erin", "former"):
            denied = server.connect(name)
            assert denied.returncode != 0 and "Permission denied" in denied.stderr
        target = client / "download"
        target.unlink(missing_ok=True)
        batch.write_text(f'get {upload}/invoice "{target}"\n')
        transfer(server, batch)
        assert target.read_bytes() == payload.read_bytes()
        path = f"/data/alice/{upload}/invoice"
        # Docker Desktop can synthesize ownership for the calling identity.
        owner = run_external(
            ["docker", "exec", "--user", "2101:2101", server.name, "stat", "-c", "%u:%g:%a", path]
        )
        assert owner.stdout.strip() == "2101:2101:600"
        return {
            kind: public_key_fingerprint(
                run_external(
                    [*execute, "cat", f"/etc/sftpwarden/host_keys/ssh_host_{kind}_key.pub"]
                ).stdout.strip()
            )
            for kind in ("ed25519", "rsa")
        }

    fingerprints = check_runtime()
    request.node.user_properties.append(
        (
            "legacy_143",
            json.dumps(
                {
                    "schema": schema,
                    "path": f"/{upload}/invoice",
                    "host": fingerprints,
                    "member": member,
                },
                sort_keys=True,
            ),
        )
    )
    return archive, compose, check_runtime, fingerprints, config


def test_recover_historical_project(legacy_project, cleanup_stack, tmp_path):
    archive, compose, check_runtime, fingerprints, config = legacy_project
    run_external([*compose, "down", "--volumes"])
    target = tmp_path / f"{config.project.name}-recovered"
    restore_backup(
        context_name=None, backup_path=str(archive), target_root=str(target), include_data=True
    )
    recovered = ["docker", "compose", "-f", str(target / config.docker.compose_file)]
    cleanup_stack.add(lambda: run_external([*recovered, "down", "--volumes"]))
    run_external([*recovered, "up", "-d", "--wait", "--wait-timeout", "90"])
    assert check_runtime() == fingerprints
