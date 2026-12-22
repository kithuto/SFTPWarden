"""Real cluster recovery and configuration activation with pinned SFTP identity."""

from __future__ import annotations

import base64
import os
import shutil
import socket
import subprocess
from uuid import uuid4

import pytest

from sftpwarden.config import (
    DeployTarget,
    KubernetesMode,
    default_project_config,
    load_config,
    write_config,
)
from sftpwarden.contexts import ContextRegistry, local_context, save_registry
from sftpwarden.providers import provider_from_config
from sftpwarden.services import backup_kubernetes, restore_kubernetes
from sftpwarden.services.backup import create_backup, restore_backup
from sftpwarden.services.deploy import apply_kubernetes_deployment, kubectl_command
from sftpwarden.services.kubernetes_identity import (
    _capture,
    decode_keys,
    get_resource,
    pin_context,
    request,
    write_resource,
)
from sftpwarden.users import ProviderUsers, SFTPUser

from .conftest import eventually, free_tcp_port, run_external
from .test_auth_policy import PolicyRuntime
from .test_auth_policy import policy_image as policy_image
from .test_fresh_recovery import transfer
from .test_kubernetes_helm import require_kubernetes_cluster

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_kubernetes,
]


def tunnel(config, server, cleanup_stack):
    """Bound a real port-forward process and keep the previously pinned host key."""
    port = free_tcp_port()
    processes = []

    def close():
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)

    cleanup_stack.add(close)
    command = kubectl_command(
        config,
        [
            "port-forward",
            "--address",
            "127.0.0.1",
            "pod/" + config.kubernetes.release + "-0",
            f"{port}:22",
        ],
        namespace=config.kubernetes.namespace,
    )
    processes.append(
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    )

    def ready():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    eventually(ready, timeout_seconds=30, description="disposable cluster SFTP tunnel")
    server.port = port
    if server.known_hosts.exists():
        public = server.known_hosts.read_text().split(" ", 1)[1]
        server.known_hosts.write_text(f"[127.0.0.1]:{port} {public}")
    return close


@pytest.mark.parametrize("mode", [KubernetesMode.MANIFESTS, KubernetesMode.HELM])
@pytest.mark.parametrize("authority", ["generated", "secret", "ftps"])
def test_cluster_capture_fresh_restore_and_configuration_activation(
    tmp_path,
    monkeypatch,
    policy_image,
    cleanup_stack,
    mode,
    authority,
):
    require_kubernetes_cluster()
    cleanup_stack.add(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(backup_kubernetes, "remote_preparation_image", lambda: policy_image)
    monkeypatch.setattr(restore_kubernetes, "remote_preparation_image", lambda: policy_image)
    client = tmp_path / "client"
    client.mkdir(mode=0o700)
    server = PolicyRuntime(client, policy_image, sync=True)
    root = tmp_path / "source"
    root.mkdir(mode=0o700)
    config = default_project_config("cluster-recovery", user_schema=2)
    config.deploy.target = DeployTarget.KUBERNETES
    config.kubernetes.mode = mode
    config.kubernetes.namespace = "sftpwarden-capture-" + uuid4().hex[:12]
    config.kubernetes.release = "runtime"
    config.kubernetes.kube_context = os.environ.get("SFTPWARDEN_RELEASE_KUBE_CONTEXT")
    config = pin_context(config)
    config.docker.image = policy_image
    config.auth.allow_password = False
    config.healthcheck.interval_seconds = 1
    config.sync.interval_seconds = 5
    for namespace in (config.kubernetes.namespace, config.kubernetes.namespace + "-recovered"):
        cleanup_stack.add(
            lambda namespace=namespace: run_external(
                kubectl_command(
                    config,
                    [
                        "delete",
                        "namespace",
                        namespace,
                        "--ignore-not-found",
                        "--wait=true",
                        "--timeout=150s",
                    ],
                ),
                timeout=180,
            )
        )
    material = {}
    if authority == "secret":
        config.kubernetes.host_keys_secret = "operator-identity"
        for kind in ("ed25519", "rsa", "ecdsa"):
            key = client / ("ssh_host_" + kind + "_key")
            run_external(["ssh-keygen", "-q", "-t", kind, "-N", "", "-f", str(key)], timeout=30)
            material[key.name] = base64.b64encode(key.read_bytes()).decode()
            material[key.name + ".pub"] = base64.b64encode(
                key.with_name(key.name + ".pub").read_bytes()
            ).decode()
        for namespace in (config.kubernetes.namespace, config.kubernetes.namespace + "-recovered"):
            selected = config.model_copy(deep=True)
            selected.kubernetes.namespace = namespace
            write_resource(
                selected,
                {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
                action="create",
            )
            write_resource(
                selected,
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "operator-identity", "namespace": namespace},
                    "type": "Opaque",
                    "data": material,
                },
                action="create",
            )
    alice = SFTPUser(username="alice", uid=2001, gid=2001, public_keys=[server.alice_public])
    if authority == "ftps":
        import secrets

        from sftpwarden.config.access import FTPConfig, FTPReferences
        from sftpwarden.security.passwords import hash_password

        config.provider.user_schema = 3
        config.ftp = FTPConfig(
            host="127.0.0.1",
            advertised_address="127.0.0.1",
            port=2121,
            passive_min_port=35100,
            passive_max_port=35103,
            transport="explicit_tls",
            tls=FTPReferences(certificate_ref="operator-tls", private_key_ref="operator-tls"),
        )
        password = secrets.token_urlsafe(24)
        alice = alice.model_copy(
            update=dict(
                ftp_enabled=True,
                ftp_password_hash=hash_password(password),
                password_scope="ftp_only",  # noqa: S106
            )
        )
        key, cert = client / "tls.key", client / "tls.crt"
        run_external(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-x509",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ]
        )
        key.chmod(0o600)
        write_resource(
            config,
            dict(
                apiVersion="v1", kind="Namespace", metadata=dict(name=config.kubernetes.namespace)
            ),
            action="create",
        )

        def provision(selected):
            write_resource(
                selected,
                dict(
                    apiVersion="v1",
                    kind="Secret",
                    type="kubernetes.io/tls",
                    metadata=dict(name="operator-tls", namespace=selected.kubernetes.namespace),
                    data={p.name: base64.b64encode(p.read_bytes()).decode() for p in (cert, key)},
                ),
                action="create",
            )

        provision(config)
    write_config(root / "sftpwarden.yaml", config)
    provider_from_config(root, config).write(
        ProviderUsers(
            schema_version=config.provider.user_schema,
            users=[
                alice,
                SFTPUser(
                    username="control", uid=2002, gid=2002, public_keys=[server.control_public]
                ),
            ],
        )
    )
    source_context = local_context("source", root, config.provider.type)
    save_registry(ContextRegistry(default="source", contexts={"source": source_context}))
    apply_kubernetes_deployment(source_context, config)
    fingerprints = _capture(
        config,
        get_resource(config, "statefulset", "runtime"),
        get_resource(config, "pod", "runtime-0"),
    )[1]
    if authority == "secret":
        assert fingerprints == decode_keys(material)[1]
    public = (
        request(
            config,
            [
                "exec",
                "runtime-0",
                "-c",
                "sftpwarden",
                "--",
                "cat",
                config.server.host_keys_dir + "/ssh_host_ed25519_key.pub",
            ],
        )
        .decode()
        .strip()
    )
    close = tunnel(config, server, cleanup_stack)
    server.known_hosts.write_text(f"[127.0.0.1]:{server.port} {public}\n")
    assert server.connect("control").returncode == 0
    payload = client / "payload.txt"
    payload.write_bytes(b"private cluster recovery bytes\n")
    batch = client / "transfer.batch"
    batch.write_text(
        f'put "{payload.as_posix()}" upload/payload.txt\nchmod 600 upload/payload.txt\n'
    )
    transfer(server, batch)
    close()
    archive = tmp_path / "cluster.tgz"
    create_backup(context_name="source", output=str(archive), include_data=True, maintenance=True)
    close = tunnel(config, server, cleanup_stack)
    assert server.connect("control").returncode == 0
    close()

    recovered = tmp_path / "recovered"
    restore_backup(
        context_name=None, backup_path=str(archive), target_root=str(recovered), include_data=True
    )
    destination = load_config(recovered / "sftpwarden.yaml")
    destination.deploy.target = DeployTarget.KUBERNETES
    destination.kubernetes.namespace = config.kubernetes.namespace + "-recovered"
    destination.kubernetes.mode = mode
    write_config(recovered / "sftpwarden.yaml", destination)
    target_context = local_context("recovered", recovered, destination.provider.type)
    save_registry(
        ContextRegistry(
            default="recovered", contexts={"source": source_context, "recovered": target_context}
        )
    )
    result = restore_backup(context_name="recovered", backup_path=str(archive), include_data=True)
    assert result.target_state == "empty" and result.safety_backup is None
    assert get_resource(destination, "statefulset", "runtime") is None
    if authority == "ftps":
        assert get_resource(destination, "secret", "operator-tls") is None
        provision(destination)
    apply_kubernetes_deployment(target_context, destination)
    if authority == "ftps":
        probe = """
import io,ssl,ftplib,sys
class Client(ftplib.FTP_TLS):
    def ntransfercmd(self,cmd,rest=None):
        conn,size=ftplib.FTP.ntransfercmd(self,cmd,rest)
        wrapped=self.context.wrap_socket(conn,server_hostname=self.host,session=self.sock.session)
        return wrapped,size
context=ssl.create_default_context(cafile="/run/sftpwarden-tls/tls.crt")
with Client(timeout=10,context=context) as ftp:
    ftp.connect("127.0.0.1",2121)
    ftp.login("alice",sys.stdin.read())
    ftp.prot_p()
    result=io.BytesIO()
    ftp.retrbinary("RETR /upload/payload.txt",result.write)
    sys.stdout.buffer.write(result.getvalue())
"""
        assert (
            request(
                destination,
                ["exec", "-i", "runtime-0", "-c", "sftpwarden", "--", "python", "-c", probe],
                password.encode(),
            )
            == payload.read_bytes()
        )
    close = tunnel(destination, server, cleanup_stack)
    assert server.connect("control").returncode == 0
    downloaded = client / "downloaded.txt"
    batch.write_text(f'get upload/payload.txt "{downloaded.as_posix()}"\n')
    transfer(server, batch)
    assert downloaded.read_bytes() == payload.read_bytes()
    assert (
        request(
            destination,
            [
                "exec",
                "runtime-0",
                "-c",
                "sftpwarden",
                "--",
                "stat",
                "-c",
                "%u:%g:%a",
                destination.server.data_dir + "/alice/upload/payload.txt",
            ],
        )
        .decode()
        .strip()
        == "2001:2001:600"
    )
    previous = get_resource(destination, "pod", "runtime-0")["metadata"]["uid"]
    destination.logging.format = "text"
    write_config(recovered / "sftpwarden.yaml", destination)
    close()
    apply_kubernetes_deployment(target_context, destination)
    assert get_resource(destination, "pod", "runtime-0")["metadata"]["uid"] != previous
    tunnel(destination, server, cleanup_stack)
    assert server.connect("control").returncode == 0
    assert (
        _capture(
            destination,
            get_resource(destination, "statefulset", "runtime"),
            get_resource(destination, "pod", "runtime-0"),
        )[1]
        == fingerprints
    )


@pytest.mark.parametrize("mode", [KubernetesMode.MANIFESTS, KubernetesMode.HELM])
def test_folder_on_pvc(tmp_path, monkeypatch, policy_image, cleanup_stack, mode):
    """Convert in place and verify recovery over the actual Pod and provider PVC."""
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.services.folders import FolderService
    from sftpwarden.users import SFTPUserKey

    from .shared_client import Channel

    require_kubernetes_cluster()
    cleanup_stack.add(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    client = tmp_path / "client"
    client.mkdir(mode=0o700)
    server = PolicyRuntime(client, policy_image, sync=False)
    root = tmp_path / "source"
    root.mkdir(mode=0o700)
    config = default_project_config(
        "folder", deploy_target=DeployTarget.KUBERNETES, kubernetes_mode=mode
    )
    config.kubernetes.namespace = "sftpwarden-folder-" + uuid4().hex[:12]
    config.kubernetes.kube_context = os.environ.get("SFTPWARDEN_RELEASE_KUBE_CONTEXT")
    config = pin_context(config)
    config.docker.image = policy_image
    config.auth.allow_password = False
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    config.sync.interval_seconds = 5
    cleanup_stack.add(
        lambda: run_external(
            kubectl_command(
                config,
                [
                    "delete",
                    "namespace",
                    config.kubernetes.namespace,
                    "--ignore-not-found",
                    "--wait=true",
                    "--timeout=150s",
                ],
            ),
            timeout=180,
        )
    )
    write_config(root / "sftpwarden.yaml", config)
    provider_from_config(root, config).write(
        ProviderUsers(
            schema_version=3,
            users=[
                SFTPUser(
                    username="alice",
                    keys=[SFTPUserKey(name="office", public_key=server.alice_public)],
                )
            ],
        )
    )
    entry = local_context("folder", root, config.provider.type)
    apply_kubernetes_deployment(entry, config)
    tunnel(config, server, cleanup_stack)
    operator = FolderService(entry)
    before = Channel(server.port, "alice", server.alice)
    cleanup_stack.add(before.close)
    before.put("/upload/private", b"cluster")
    command = dict(action="convert", folder_id="acme", username="alice")
    backup = tmp_path / "safety.tar.gz"
    from .folder_recovery import reject_oversize, verify_fresh

    reject_oversize(
        kubectl_command(
            config,
            ["exec", config.kubernetes.release + "-0", "--"],
            namespace=config.kubernetes.namespace,
        ),
        operator,
        command,
        backup,
        before,
        "/upload/private",
        b"cluster",
    )
    plan = operator.preview(command, backup)
    assert operator.apply(command, plan["revision"], backup=backup)["outcome"] == "complete"
    verify_fresh(backup, policy_image, server.alice, "/upload/private", b"cluster")
    run_external(
        kubectl_command(
            config,
            ["delete", "pod", config.kubernetes.release + "-0", "--wait=true"],
            namespace=config.kubernetes.namespace,
        )
    )
    eventually(
        lambda: (
            run_external(
                kubectl_command(
                    config,
                    [
                        "wait",
                        "--for=condition=Ready",
                        "pod/" + config.kubernetes.release + "-0",
                        "--timeout=5s",
                    ],
                    namespace=config.kubernetes.namespace,
                ),
                check=False,
            ).returncode
            == 0
        ),
        timeout_seconds=90,
        description="recreated Pod",
    )
    tunnel(config, server, cleanup_stack)
    after = Channel(server.port, "alice", server.alice)
    cleanup_stack.add(after.close)
    assert after.get("/upload/private") == b"cluster"
    detach = dict(action="detach", folder_id="acme", username="alice")
    with operator.target.lock():
        plan = operator.preview(detach)
        held = operator.target.request(
            "begin", **detach, revision=plan["revision"], review_scope=operator.review_scope(None)
        )
    assert operator.resume("acme", held["operation_id"])["outcome"] == "complete"
    assert operator.status("acme")["folders"][0]["count"] == 0

    retire = dict(action="retire", folder_id="acme")
    assert operator.apply(retire, operator.preview(retire)["revision"])["requires_deploy"]
    apply_kubernetes_deployment(entry, load_config(entry.config))
    operator = FolderService(entry)
    destroy = dict(action="destroy", folder_id="acme")
    preview = operator.preview(destroy)
    assert operator.apply(destroy, preview["revision"], confirm_id="acme")["outcome"] == "complete"
    assert not operator.status("acme")["folders"][0]["present"]
