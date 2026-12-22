"""V06/V07/V24/V25/V32/V33 with the actual least-privilege Compose service."""

import shutil

import pytest
import yaml

from sftpwarden.config import default_project_config, write_config
from sftpwarden.config.access import SharedFolder
from sftpwarden.contexts import local_context
from sftpwarden.providers import provider_from_config
from sftpwarden.render.compose import compose_model
from sftpwarden.services.folders import FolderService
from sftpwarden.users import ProviderUsers, SFTPUser, SFTPUserKey
from sftpwarden.utils.errors import RuntimeError

from .conftest import docker_compose_down, free_tcp_port, run_external
from .folder_recovery import reject_oversize, verify_fresh
from .shared_client import Channel
from .test_auth_policy import policy_image  # noqa: F401
from .test_docker_compose_runtime import generate_keypair

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_docker,
]


def test_folder_lifecycle(policy_image, tmp_path, cleanup_stack, unique_name):  # noqa: F811
    root = tmp_path / unique_name
    root.mkdir()
    cleanup_stack.add(lambda: shutil.rmtree(root, ignore_errors=True))
    cleanup_stack.add(lambda: docker_compose_down(root))
    config = default_project_config(unique_name)
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    config.docker.image = policy_image
    config.docker.container_name = "sftpwarden-folder-" + unique_name
    config.sync.disable_missing_users = False
    config.sync.enabled = False
    config.server.host = "127.0.0.1"
    config.server.port = free_tcp_port()
    config.shared_folders["acme"] = SharedFolder(upload_dir="files/in")
    write_config(root / "sftpwarden.yaml", config)
    project = compose_model(config, root)
    runtime = project["services"]["sftpwarden"]
    project["volumes"] = {name: {} for name in ("data", "state", "host_keys")}
    runtime["volumes"] = [
        item[2:] if item.split(":")[0][2:] in project["volumes"] else item
        for item in runtime["volumes"]
    ]
    runtime["healthcheck"]["interval"] = "2s"
    (root / "docker-compose.yml").write_text(yaml.safe_dump(project))
    key, public = generate_keypair(root / "key")

    def channel(name="alice"):
        client = Channel(config.server.port, name, key)
        cleanup_stack.add(client.close)
        return client

    def start():
        run_external(
            ["docker", "compose", "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "40"],
            cwd=root,
            timeout=60,
        )

    provider = provider_from_config(root, config)
    keys = [SFTPUserKey(name="office", public_key=public)]
    provider.write(
        ProviderUsers(
            schema_version=3,
            users=[
                SFTPUser(username="alice", keys=keys, upload_dir="files/in"),
                SFTPUser(username="control", keys=keys),
                SFTPUser(username="erin", keys=keys, disabled=True),
            ],
        )
    )
    entry = local_context(unique_name, root, config.provider.type)
    import json
    import secrets
    import tarfile

    from sftpwarden.security.vault import Vault
    from sftpwarden.services.manager_recovery import validate
    from sftpwarden.services.manager_storage import manager_for

    manager = manager_for(entry)
    vault, _, _ = Vault.create(manager.state.context, secrets.token_urlsafe(24))
    manager.install(vault, "setup")
    start()
    service = FolderService(entry)
    backup = root / "safety.tar.gz"
    request = dict(action="convert", folder_id="acme", username="alice")
    alice = channel()
    document = "/files/in/document"
    alice.put(document, b"private")
    reject_oversize(
        ["docker", "exec", config.docker.container_name],
        service,
        request,
        backup,
        alice,
        document,
        b"private",
    )
    stale = service.preview(request, backup)
    alice.put(document, b"updated")
    with pytest.raises(RuntimeError, match="Stale"):
        service.apply(request, stale["revision"], backup=backup)
    assert alice.get(document) == b"updated" and not backup.exists()
    plan = service.preview(request, backup)
    assert plan["before"]["files/in/document"]["mode"] == 0o600
    assert plan["after"]["files/in/document"]["mode"] == 0o660
    with service.target.lock():
        held = service.target.request(
            "begin", **request, review_scope=service.review_scope(backup), revision=plan["revision"]
        )
    run_external(["docker", "compose", "restart"], cwd=root)
    from .conftest import eventually

    eventually(
        lambda: (
            run_external(
                [
                    "docker",
                    "exec",
                    config.docker.container_name,
                    "sftpwarden",
                    "runtime",
                    "health",
                    "--config",
                    "/etc/sftpwarden/sftpwarden.yaml",
                    "--probe",
                    "liveness",
                    "--json",
                ],
                check=False,
            ).returncode
            == 0
        ),
        timeout_seconds=30,
        description="held restart",
    )
    assert service.status()["pending"]
    with pytest.raises((EOFError, ConnectionError)):
        channel("control")
    result = service.resume("acme", held["operation_id"], backup=backup)
    assert service.resume("acme", held["operation_id"])["outcome"] == "complete"
    verify_fresh(backup, policy_image, key, document, b"updated")
    with tarfile.open(backup) as archive:
        assert validate(json.load(archive.extractfile("manifest.json"))).vault == vault
    assert backup.exists() and result["outcome"] == "complete"
    with pytest.raises((EOFError, ConnectionError)):
        alice.get(document)
    alice = channel()
    assert alice.get(document) == b"updated"
    control = channel("control")
    control.open(document, denied=True)

    def apply(action, name="alice", folder="acme"):
        command = dict(action=action, folder_id=folder, username=name)
        current = service.preview(command)
        return service.apply(command, current["revision"], confirm_id=folder)

    apply("detach")
    with pytest.raises((EOFError, ConnectionError)):
        alice.get(document)
    control.put("/upload/control", b"retained")
    apply("attach")
    with pytest.raises(RuntimeError):
        apply("retire", "")
    apply("detach")
    apply("private", folder="")
    assert provider.read().users[0].disabled and not provider.read().users[0].detached
    assert control.get("/upload/control") == b"retained"
    apply("retire", "")
    start()
    service = FolderService(entry)
    assert service.status("acme")["folders"][0]["status"] == "retired"
    prefix = ["docker", "exec", config.docker.container_name]
    run_external(
        [
            "docker",
            "exec",
            "-d",
            config.docker.container_name,
            "sh",
            "-ec",
            "exec 3</data/.shared/acme/files/in/document; touch /run/sftpwarden/held; "
            "while test -e /run/sftpwarden/held; do sleep 0.1; done; "
            "exec 3<&-; touch /run/sftpwarden/closed",
        ]
    )

    def marker(name):
        return (
            run_external([*prefix, "test", "-e", f"/run/sftpwarden/{name}"], check=False).returncode
            == 0
        )

    eventually(lambda: marker("held"), timeout_seconds=10, description="retained open handle")
    with pytest.raises(RuntimeError, match="still open"):
        apply("destroy", "")
    run_external([*prefix, "rm", "/run/sftpwarden/held"])
    eventually(lambda: marker("closed"), timeout_seconds=10, description="handle closed")
    apply("destroy", "")
    assert service.status("acme")["folders"][0]["status"] == "destroyed"
    service.create("acme", "files/in", dry_run=False)
    start()
    active = channel("control")
    assert active.get("/upload/control") == b"retained"
    FolderService(entry).remove_account("control", delete_files=True)
    with pytest.raises((EOFError, ConnectionError)):
        active.get("/upload/control")
    with pytest.raises((EOFError, ConnectionError)):
        channel("control")
    run_external(
        ["docker", "exec", config.docker.container_name, "test", "!", "-e", "/data/control"]
    )
