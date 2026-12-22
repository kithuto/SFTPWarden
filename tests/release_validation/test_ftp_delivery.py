"""Exercise protected provider delivery and real passive sockets through managed routes."""

import base64
import ftplib
import io
import json
import secrets
import ssl
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sftpwarden.cli_commands import ftp_activation
from sftpwarden.config import ProviderType, default_project_config, load_config, write_config
from sftpwarden.config.access import FTPConfig, FTPReferences
from sftpwarden.contexts import local_context
from sftpwarden.providers import provider_from_config
from sftpwarden.security.passwords import hash_password
from sftpwarden.services.deploy import apply_deployment_plan
from sftpwarden.services.ftp_delivery import deliver
from sftpwarden.services.kubernetes_identity import idle_helper_command
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.system.commands import CommandResult, run
from sftpwarden.users import ProviderUsers, SFTPUser

from .conftest import (
    assert_ok,
    cleanup_kubernetes_namespace,
    docker_compose_down,
    remove_docker_container,
    run_external,
)
from .test_auth_policy import policy_image  # noqa: F401
from .test_kubernetes_helm import require_kubernetes_cluster, select_candidate
from .test_shared_runtime import ReusingTLS, SharedRuntime, available_ports

pytestmark = [pytest.mark.release_validation, pytest.mark.release_external]


def listener(port):
    return FTPConfig(
        transport="plain",
        host="127.0.0.1",
        advertised_address="127.0.0.1",
        port=port,
        passive_min_port=port + 1,
        passive_max_port=port + 3,
        enable_for_all_users=True,
    )


def exchange(port, password, certificate=None, *, host="127.0.0.1"):
    if certificate:
        client = ReusingTLS(timeout=12, context=ssl.create_default_context(cafile=str(certificate)))
    else:
        client = ftplib.FTP(timeout=12)  # noqa: S321 - legacy protocol test
    with client:
        client.connect(host, port)
        client.login("alice", password)
        if certificate:
            client.prot_p()
        client.storbinary("STOR /upload/sample", io.BytesIO(b"private"))
        result = io.BytesIO()
        client.retrbinary("RETR /upload/sample", result.write)
        assert result.getvalue() == b"private"


@pytest.mark.release_docker
@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE])
def test_managed_ftp_batch_and_removal(
    tmp_path,
    cleanup_stack,
    unique_name,
    policy_image,  # noqa: F811
    monkeypatch,
    kind,
):
    """Exercise the actual candidate, omitting only the registry pull of a local test tag."""
    root = tmp_path / unique_name
    cleanup_stack.add(lambda: cleanup_stack.remove_tree(root))
    if sys.platform == "darwin":
        # Desktop file sharing cannot enforce Linux chroot ownership.
        cleanup_stack.add(
            lambda: run_external(["docker", "volume", "rm", unique_name], check=False)
        )
    cleanup_stack.add(lambda: docker_compose_down(root))
    cleanup_stack.add(lambda: remove_docker_container(unique_name))
    root.mkdir(mode=0o700)
    override = root / "linux.yaml"
    if sys.platform == "darwin":
        override.write_text(
            f"services:\n  sftpwarden:\n    volumes: [{unique_name}:/data]\n"
            f"volumes:\n  {unique_name}:\n    name: {unique_name}\n"
        )
    port = available_ports(5)
    config = default_project_config(unique_name, kind)
    config.sync.interval_seconds = 5
    config.sync.enabled = True
    config.server.port = port + 4
    config.server.host = "127.0.0.1"
    config.docker.image = policy_image
    config.docker.container_name = unique_name
    config.ftp = listener(port)
    path = root / "sftpwarden.yaml"
    write_config(path, config)
    entry = local_context(unique_name, root, config.provider.type)
    manager = manager_for(entry)
    if kind == ProviderType.YAML:
        from sftpwarden.security.vault import Vault

        vault, unlock_key, _ = Vault.create(manager.state.context, secrets.token_urlsafe(24))
        manager.install(vault, "setup")
        monkeypatch.setattr(ftp_activation, "unlock", lambda _: unlock_key)
    else:
        manager.state.mode = "off"
        manager.commit("disable")
    provider = provider_from_config(root, config)
    users = [SFTPUser(username="alice")]
    if kind == ProviderType.YAML:
        users.append(SFTPUser(username="bob"))
    provider.write(ProviderUsers(schema_version=3, users=users))
    password = secrets.token_urlsafe(24)
    second = secrets.token_urlsafe(24)
    monkeypatch.setattr(
        ftp_activation,
        "hidden",
        lambda prompt, **kw: second if prompt.endswith("bob") else password,
    )
    plan = ftp_activation.deploy_check(entry, dry_run=False, unattended=False, accept_plain=True)
    assert provider.read().users[0].ftp_password_hash is None

    def execute(args, *, cwd):
        if args[-1] == "pull":
            return CommandResult(args, 0, "", "")
        if override.exists() and args[:3] == ["docker", "compose", "-f"]:
            args = [*args[:4], "-f", str(override), *args[4:]]
        return run(args, cwd=cwd)

    def deploy():
        return apply_deployment_plan(entry, runner=execute)

    if kind == ProviderType.YAML:
        from sftpwarden.services import ftp_delivery
        from sftpwarden.services.access_status import inspect_access

        def interrupted(_entry):
            raise OSError("interrupted after provider publication")

        with monkeypatch.context() as fault:
            fault.setattr(ftp_delivery, "refresh_context", interrupted)
            with pytest.raises(OSError, match="interrupted after provider publication"):
                deliver(entry, plan, deploy)
        staged = manager_for(entry).state.batch
        assert staged and staged.operation == plan["operation"]
        assert inspect_access(entry)["ftp_held"]
        with pytest.raises(ftplib.error_perm):
            exchange(port, password)
        plan = ftp_activation.deploy_check(entry, dry_run=False, unattended=True, accept_plain=True)
        assert plan["operation"] == staged.operation
    deliver(entry, plan, deploy)
    assert plan["admitted"] == len(users) and manager_for(entry).state.batch is None
    if kind == ProviderType.YAML:
        stored = manager_for(entry)
        recovered = provider_from_config(root, load_config(path)).read().users
        if stored.disclose(unlock_key, recovered[1]) != second:
            pytest.fail("The independent second credential was lost during recovery.")
        if stored.disclose(unlock_key, recovered[0]) != password:
            pytest.fail("Managed issuance did not survive FTP delivery.")
    exchange(port, password)
    config = load_config(path)
    if kind == ProviderType.SQLITE:
        from sftpwarden.services.access_status import inspect_access

        from .conftest import eventually

        database = provider_from_config(root, config)
        old = database.read()
        database.mutate_user(old, "alice", old.users[0].model_copy(update={"disabled": True}))
        eventually(
            lambda: inspect_access(entry).get("ftp_users") == [],
            timeout_seconds=30,
            description="SQLite polling revocation",
        )
        old = database.read()
        database.mutate_user(old, "alice", old.users[0].model_copy(update={"disabled": False}))
        eventually(
            lambda: inspect_access(entry).get("ftp_users") == ["alice"],
            timeout_seconds=30,
            description="SQLite polling admission",
        )
    tls = root / "tls"
    tls.mkdir(mode=0o700)
    SharedRuntime.certificate(
        SimpleNamespace(work=root, cleanup=cleanup_stack, name=unique_name, image=policy_image),
        "127.0.0.1",
    )
    config.ftp.transport = "explicit_tls"
    config.ftp.tls = FTPReferences(certificate_ref="tls/tls.crt", private_key_ref="tls/tls.key")
    write_config(path, config)
    if kind == ProviderType.YAML:
        from sftpwarden.services.provider_transfer import write_provider_users
        from sftpwarden.utils.errors import ProviderError

        authority = provider_from_config(root, config)
        before = authority.read()
        proposed = before.model_copy(deep=True)
        proposed.users[0].ftp_password_hash = hash_password(secrets.token_urlsafe(24))
        with pytest.raises(ProviderError, match="Deploy"):
            write_provider_users(
                entry=entry,
                config=config,
                provider=authority,
                source_users=proposed,
                mode="replace",
                dry_run=False,
                no_refresh=True,
            )
        assert authority.read() == before
        exchange(port, password)
    protected = ftp_activation.deploy_check(entry, dry_run=False, unattended=True)
    deliver(entry, protected, deploy)
    exchange(port, password, tls / "tls.crt")
    with pytest.raises(ftplib.error_perm):
        exchange(port, password)
    config.ftp = FTPConfig()
    write_config(path, config)
    deliver(entry, None, deploy)
    with pytest.raises(OSError):
        exchange(port, password)


@pytest.mark.release_kubernetes
@pytest.mark.parametrize(
    ("mode", "service"),
    [(m, s) for m in ("kube", "helm") for s in ("ClusterIP", "NodePort", "LoadBalancer")],
)
def test_passive_service_delivery(cli, tmp_path, cleanup_stack, unique_name, mode, service):
    """Use a real Service address for control, upload and download."""
    require_kubernetes_cluster()
    root = tmp_path / unique_name
    namespace = "ftp-" + unique_name
    cleanup_stack.add(lambda: cleanup_stack.remove_tree(root))
    cleanup_stack.add(lambda: cleanup_kubernetes_namespace(namespace))
    assert_ok(
        cli.run(
            "init",
            unique_name,
            "--no-password-manager",
            "--root",
            root,
            "--deploy",
            mode,
            "--namespace",
            namespace,
            "--yes",
            timeout=120,
        )
    )
    select_candidate(root)
    path = root / "sftpwarden.yaml"
    config = load_config(path)
    port = 30000 + secrets.randbelow(2750) if service == "NodePort" else available_ports(4)
    config.ftp = listener(port)
    config.kubernetes.service_type = type(config.kubernetes.service_type)(service)
    write_config(path, config)
    password = secrets.token_urlsafe(24)
    provider = provider_from_config(root, config)
    provider.write(
        ProviderUsers(
            schema_version=3,
            users=[
                SFTPUser(
                    username="alice",
                    password_scope="account",  # noqa: S106 - scope
                    password_hash=hash_password(password),
                )
            ],
        )
    )
    result = cli.run(
        "deploy", "--context", unique_name, "--json", "--yes", "--accept-plain-ftp", timeout=300
    )
    assert_ok(result)
    assert json.loads(result.stdout)["ftp"]["admitted"] == 1
    if service == "ClusterIP" and mode == "kube":
        from sftpwarden.render.kubernetes import bootstrap_name
        from sftpwarden.services.kubernetes_identity import get_resource

        revisions = [bootstrap_name(config, root)]
        for label in ("first replacement", "second replacement"):
            users = provider.read()
            users.users[0].comment = label
            provider.write(users)
            revisions.append(bootstrap_name(config, root))
            assert_ok(
                cli.run(
                    "kube",
                    "apply",
                    "--context",
                    unique_name,
                    "--json",
                    "--yes",
                    "--accept-plain-ftp",
                    timeout=300,
                )
            )
        assert get_resource(config, "secret", revisions[0]) is None
        for revision in revisions[1:]:
            assert get_resource(config, "secret", revision)["immutable"]
    external = None
    if service == "LoadBalancer":
        from sftpwarden.services.kubernetes_identity import get_resource

        route = get_resource(config, "service", config.kubernetes.release)
        endpoints = route.get("status", {}).get("loadBalancer", {}).get("ingress", [])
        if endpoints:
            ingress = endpoints[0]
            external = ingress.get("ip") or ingress["hostname"]
            exchange(port, password, host=external)
        else:
            # Kind has no ingress provider. Report only the independent internal check.
            assert config.kubernetes.kube_context and config.kubernetes.kube_context.startswith(
                "kind-"
            )
    probe = """
import ftplib,io,sys,json,ssl
host,port,password,tls=json.load(sys.stdin)
class Protected(ftplib.FTP_TLS):
    def ntransfercmd(self,cmd,rest=None):
        conn,size=ftplib.FTP.ntransfercmd(self,cmd,rest)
        return self.context.wrap_socket(conn,server_hostname=host,session=self.sock.session),size
if tls:
    ctx=ssl.create_default_context(cadata=tls)
    client=Protected(timeout=10,context=ctx)
else:
    client=ftplib.FTP(timeout=10)
with client:
    client.connect(host,port)
    client.login("alice",password)
    if tls:
        client.prot_p()
    client.storbinary("STOR /upload/test",io.BytesIO(b"transfer"))
    out=io.BytesIO()
    client.retrbinary("RETR /upload/test",out.write)
    assert out.getvalue()==b"transfer"
"""
    command = ["kubectl", "-n", namespace]
    if config.kubernetes.kube_context:
        command.extend(["--context", config.kubernetes.kube_context])
    pod = config.kubernetes.release + "-0"
    client = "transfer-client"
    run_external(
        [
            *command,
            "run",
            client,
            "--image=" + config.docker.image,
            "--restart=Never",
            "--image-pull-policy=IfNotPresent",
            "--overrides",
            '{"spec":{"automountServiceAccountToken":false}}',
            "--command",
            "--",
            *idle_helper_command(),
        ],
        timeout=45,
    )
    run_external(
        [*command, "wait", "pod/" + client, "--for=condition=Ready", "--timeout=90s"], timeout=100
    )
    host = config.kubernetes.release
    if service == "NodePort":
        host = subprocess.check_output(
            [*command, "get", "pod", pod, "-o", "jsonpath={.status.hostIP}"], text=True, timeout=20
        )

    def transfer(*, tls):
        completed = subprocess.run(
            [*command, "exec", "-i", client, "--", "python", "-c", probe],
            input=json.dumps([host, port, password, cert.read_text() if tls else None]),
            text=True,
            capture_output=True,
            timeout=40,
        )
        assert completed.returncode == 0, "Passive Service round trip failed"

    transfer(tls=False)
    # Trust only the synthetic public certificate on the independent client.
    import ipaddress

    def subject(name):
        try:
            ipaddress.ip_address(name)
        except ValueError:
            return "DNS:" + name
        return "IP:" + name

    sans = [subject(host)] + ([subject(external)] if external else [])
    key, cert = root / "test.key", root / "test.crt"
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
            "subjectAltName=" + ",".join(sans),
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ]
    )
    key.chmod(0o600)
    run_external(
        [
            *command,
            "create",
            "secret",
            "tls",
            "test-tls",
            "--cert=" + str(cert),
            "--key=" + str(key),
        ]
    )
    config = load_config(path)
    config.ftp.transport = "explicit_tls"
    config.ftp.advertised_address = host
    config.ftp.tls = FTPReferences(certificate_ref="test-tls", private_key_ref="test-tls")
    write_config(path, config)
    apply = ("helm", "upgrade") if mode == "helm" else ("kube", "apply")
    assert_ok(cli.run(*apply, "--context", unique_name, "--json", "--yes", timeout=300))
    transfer(tls=True)
    if external:
        exchange(port, password, cert, host=external)
    markers = (
        key.read_bytes(),
        password.encode(),
        provider.read().users[0].password_hash.encode(),
        provider.path.read_bytes(),
    )
    for number in ("1", "2") if mode == "helm" else ():
        args = [
            "helm",
            "get",
            "all",
            config.kubernetes.release,
            "-n",
            namespace,
            "--revision",
            number,
        ]
        if config.kubernetes.kube_context:
            args.extend(["--kube-context", config.kubernetes.kube_context])
        history = subprocess.check_output(args, timeout=30)
        if any(m in history or base64.b64encode(m) in history for m in markers):
            pytest.fail("Sensitive input in Helm history.")
    config.ftp = FTPConfig()
    write_config(path, config)
    removed = cli.run(*apply, "--context", unique_name, "--json", "--yes", timeout=300)
    assert_ok(removed)
    assert json.loads(removed.stdout)["ftp"]["admitted"] == 0
    service_spec = json.loads(
        subprocess.check_output(
            [*command, "get", "service", config.kubernetes.release, "-o", "json"], timeout=30
        )
    )["spec"]
    assert [item["name"] for item in service_spec["ports"]] == ["sftp"]
    pod_spec = json.loads(
        subprocess.check_output([*command, "get", "pod", pod, "-o", "json"], timeout=30)
    )["spec"]
    assert not any(volume["name"].startswith("ftp-") for volume in pod_spec["volumes"])
