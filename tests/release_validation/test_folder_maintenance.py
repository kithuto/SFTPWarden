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


@pytest.mark.parametrize("last", [False, True])
def test_shared_recovery_after_detach(
    policy_image,  # noqa: F811
    tmp_path,
    cleanup_stack,
    unique_name,
    monkeypatch,
    last,
):
    """Recover without the source volumes and verify real FTPS, SFTP and historical owners."""
    import io
    import json
    import secrets
    import ssl
    import tarfile
    from types import SimpleNamespace

    from sftpwarden.config import load_config
    from sftpwarden.config.access import FTPReferences
    from sftpwarden.contexts import ContextRegistry, save_registry
    from sftpwarden.security.passwords import hash_password
    from sftpwarden.security.vault import Vault
    from sftpwarden.services import backup_runtime
    from sftpwarden.services.backup import create_backup, restore_backup
    from sftpwarden.services.manager_storage import manager_for
    from sftpwarden.utils.errors import ProviderError

    from .test_ftp_delivery import listener
    from .test_shared_runtime import ReusingTLS, SharedRuntime, available_ports

    cleanup_stack.add(lambda: cleanup_stack.remove_tree(tmp_path))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(backup_runtime, "remote_preparation_image", lambda: policy_image)
    source = tmp_path / (unique_name + "-source")
    source.mkdir(mode=0o700)
    key, public = generate_keypair(tmp_path / "operator")
    (tmp_path / "tls").mkdir(mode=0o700)
    fixture = SimpleNamespace(
        name=unique_name, cleanup=cleanup_stack, work=tmp_path, image=policy_image
    )
    SharedRuntime.certificate(fixture, "127.0.0.1")
    certificate = tmp_path / "tls/tls.crt"
    port = available_ports(5)
    config = default_project_config(unique_name)
    config.docker.image = policy_image
    config.docker.container_name = unique_name
    config.server.port = port + 4
    config.server.host = "127.0.0.1"
    config.healthcheck.interval_seconds = 1
    config.sync.enabled = False
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    config.ftp = listener(port)
    config.ftp.enable_for_all_users = False
    config.ftp.transport = "explicit_tls"
    config.ftp.tls = FTPReferences(
        certificate_ref=str(certificate), private_key_ref=str(tmp_path / "tls/tls.key")
    )
    write_config(source / "sftpwarden.yaml", config)
    password = secrets.token_urlsafe(24)
    owner = SFTPUser(username="alice", shared_folder="acme", public_keys=[public])
    second = owner.model_copy(update={"username": "bob"})
    operator = SFTPUser(
        username="operator",
        account_id=secrets.token_hex(16),
        ftp_enabled=True,
        password_scope="account",  # noqa: S106
        password_hash=hash_password(password),
    )
    users = ProviderUsers(schema_version=3, users=[owner, second, operator])
    provider_from_config(source, config).write(users)
    entry = local_context(unique_name, source, config.provider.type)
    save_registry(ContextRegistry(default=unique_name, contexts={unique_name: entry}))
    manager = manager_for(entry)
    master = secrets.token_urlsafe(24)
    vault, unlock, code = Vault.create(manager.state.context, master)
    manager.install(vault, "setup")
    manager.prepare(unlock, None, operator, password)
    manager.reconcile(users)

    def start(root, cfg, *, seed=False):
        cleanup_stack.add(lambda: docker_compose_down(root))
        project = compose_model(cfg, root)
        project["volumes"] = {name: {} for name in ("data", "state", "host_keys")}
        service = project["services"]["sftpwarden"]
        service["volumes"] = [
            item[2:]
            if isinstance(item, str) and item.split(":")[0][2:] in project["volumes"]
            else item
            for item in service["volumes"]
        ]
        service["restart"] = "no"
        (root / "docker-compose.yml").write_text(yaml.safe_dump(project))
        if seed:
            run_external(
                [
                    "docker",
                    "compose",
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "-v",
                    f"{root}:/backup:ro",
                    "--entrypoint",
                    "sh",
                    "sftpwarden",
                    "-ec",
                    "cp -R /backup/state/. /var/lib/sftpwarden/; "
                    "cp -R /backup/host_keys/. /etc/sftpwarden/host_keys/; "
                    "cp -R /backup/data/. /data/",
                ],
                cwd=root,
            )
        run_external(
            ["docker", "compose", "up", "-d", "--wait", "--wait-timeout", "60"],
            cwd=root,
            timeout=90,
        )

    start(source, config)
    path = "/upload/document"
    stored = "/data/.shared/acme" + path

    def ownership():
        return run_external(
            ["docker", "exec", unique_name, "stat", "-c", "%u:%g:%a", stored]
        ).stdout.strip()

    client = Channel(port + 4, "alice", key)
    try:
        client.put(path, b"retained")
    finally:
        client.close()
    original = ownership()
    if last:
        both = tmp_path / "both.tgz"
        create_backup(
            context_name=unique_name, output=str(both), maintenance=True, include_data=True
        )
        with tarfile.open(both) as packed:
            assert packed.getnames().count(stored[1:]) == 1
            assert packed.extractfile(stored[1:]).read() == b"retained"
            assert json.load(packed.extractfile("manifest.json"))["manager_required"] == "enabled"
        # A capture audits the operation. Refuse edits from the pre-capture revision.
        with pytest.raises(ProviderError, match="changed concurrently"):
            manager.disable()
        manager_for(entry).disable()
    removed = ["alice", "bob"] if last else ["alice"]
    folders = FolderService(entry)
    for name in removed:
        request = dict(action="detach", username=name, folder_id="acme")
        folders.apply(request, folders.preview(request)["revision"])
    archive = tmp_path / "full.tgz"
    create_backup(
        context_name=unique_name, output=str(archive), maintenance=True, include_data=True
    )
    docker_compose_down(source)
    if not last:
        # The project still exists on the host after the disposable Linux
        # volumes are removed. Check this route separately from fresh recovery.
        monkeypatch.chdir(tmp_path)
        options = dict(context_name=unique_name, backup_path=str(archive), include_data=True)
        preview = restore_backup(**options, dry_run=True)
        assert preview.target_state == "existing" and not (source / stored[1:]).exists()
        replaced = restore_backup(**options)
        assert replaced.safety_backup.is_file()
        assert (source / stored[1:]).read_bytes() == b"retained"
        with tarfile.open(replaced.safety_backup) as safety:
            assert json.load(safety.extractfile("manifest.json"))["manager_required"] == "enabled"
    with tarfile.open(archive) as packed:
        assert packed.getnames().count(stored[1:]) == 1
        assert not any(n.endswith("tls.key") for n in packed.getnames())
        manifest = json.load(packed.extractfile("manifest.json"))
        assert len(manifest["ftps"]["chain"]) == 1
        assert password not in json.dumps(manifest)
    restored = tmp_path / (unique_name + "-fresh")
    restore_backup(
        context_name=None, backup_path=str(archive), target_root=str(restored), include_data=True
    )
    cfg = load_config(restored / "sftpwarden.yaml")
    target = local_context(unique_name, restored, cfg.provider.type)
    recovered = manager_for(target)
    current = provider_from_config(restored, cfg)
    actual = next(u for u in current.read().users if u.username == "operator")
    if last:
        assert recovered.state.mode == "sealed"
        with pytest.raises(ProviderError) as error:
            recovered.current()
        assert str(error.value) == "Run 'sftpwarden password-manager enable' first."
        recovered_key = recovered.unlock(code, recovery=True, sealed=True)
        recovered.install(recovered.current(sealed=True), "enable")
    else:
        recovered_key = recovered.unlock(master)
    secret = recovered.disclose(recovered_key, actual)
    if last:
        import hashlib

        SharedRuntime.certificate(fixture, "127.0.0.1")
        der = ssl.PEM_cert_to_DER_cert(certificate.read_text())
        cfg.ftp.tls.recovery_certificate_sha256 = hashlib.sha256(der).hexdigest()
        write_config(restored / "sftpwarden.yaml", cfg)
    start(restored, cfg, seed=True)
    assert ownership() == original
    with ReusingTLS(timeout=12, context=ssl.create_default_context(cafile=str(certificate))) as ftp:
        ftp.connect("127.0.0.1", port)
        ftp.login("operator", secret)
        ftp.prot_p()
        ftp.storbinary("STOR /upload/recovered", io.BytesIO(b"ok"))
        result = io.BytesIO()
        ftp.retrbinary("RETR /upload/recovered", result.write)
        assert result.getvalue() == b"ok"
    if last:
        updated = current.read()
        updated.users.append(owner.model_copy(update={"username": "newmember"}))
        current.write(updated)
        run_external(
            ["docker", "compose", "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "60"],
            cwd=restored,
            timeout=90,
        )
    for name in removed:
        with pytest.raises((EOFError, ConnectionError)):
            Channel(port + 4, name, key).close()
    client = Channel(port + 4, "newmember" if last else "bob", key)
    try:
        assert client.get(path) == b"retained"
        client.put("/upload/another", b"fresh")
        assert ownership() == original
    finally:
        client.close()
