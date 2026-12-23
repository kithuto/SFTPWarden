"""Cross-platform transport, immutable input and activation contracts."""

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
import yaml

from sftpwarden.config import KubernetesServiceType, default_project_config
from sftpwarden.config.access import FTPConfig, FTPReferences
from sftpwarden.render.compose import compose_model
from sftpwarden.render.kubernetes import helm_values_text, kubernetes_manifests
from sftpwarden.services import access_status, ftp_delivery
from sftpwarden.services import kubernetes_delivery as delivery
from sftpwarden.users import SFTPUser
from sftpwarden.utils.errors import ProviderError


@pytest.fixture
def config():
    cfg = default_project_config("files")
    cfg.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=30021,
        passive_min_port=30100,
        passive_max_port=30103,
        advertised_address="127.0.0.1",
    )
    return cfg


def test_local_sqlite_state_precedes_compose_and_failed_key_probe_blocks_deploy(
    tmp_path, monkeypatch, config
):
    import os
    import tempfile

    from sftpwarden.config import ProviderType, write_config
    from sftpwarden.contexts import local_context
    from sftpwarden.providers import provider_from_config
    from sftpwarden.remote.deploy import prepare_compose_deployment
    from sftpwarden.security.sql_credentials import KEY_FILE, prepare_sqlite_state
    from sftpwarden.users import ProviderUsers
    from sftpwarden.utils.persistence import atomic_bytes

    cfg = default_project_config("files", ProviderType.SQLITE)
    entry = local_context("files", tmp_path, ProviderType.SQLITE)
    write_config(tmp_path / "sftpwarden.yaml", cfg)
    provider_from_config(tmp_path, cfg).write(ProviderUsers(schema_version=3, users=[]))
    state = tmp_path / "state"
    prepare_compose_deployment(entry)
    assert state.is_dir() and not (state / KEY_FILE).exists()
    if os.name != "nt":
        assert state.stat().st_mode & 0o077 == 0
    original = state.stat()
    cfg.ftp = config.ftp
    cfg.ftp.enable_for_all_users = True
    plan = dict(context=entry.name, policy=ftp_delivery.activation_policy(cfg), missing=["alice"])
    monkeypatch.setattr(ftp_delivery, "context_config", lambda _: cfg)

    def denied(*args, **kwargs):
        assert kwargs["dir"] == state
        raise PermissionError

    monkeypatch.setattr(tempfile, "TemporaryFile", denied)
    with pytest.raises(ProviderError, match="SQLite"):
        ftp_delivery.deliver(entry, plan, lambda: pytest.fail("unwritable key location"))
    assert state.stat().st_mode == original.st_mode and state.stat().st_uid == original.st_uid
    assert not (state / KEY_FILE).exists()
    key = os.urandom(32)
    atomic_bytes(state / KEY_FILE, key)
    prepare_sqlite_state(tmp_path, provision=True)
    assert (state / KEY_FILE).read_bytes() == key


@pytest.mark.parametrize(
    "changes",
    [
        dict(port=22),
        dict(passive_max_port=30164),
        dict(host="localhost"),
        dict(advertised_address="::1"),
        dict(host="224.0.0.1"),
        dict(advertised_address="0.0.0.0"),
    ],
)
def test_bad_publication(config, changes):
    with pytest.raises(ValueError):
        config.ftp.model_copy(update=changes).ports()


@pytest.mark.parametrize("family", ["IPv4", "IPv6"])
@pytest.mark.parametrize("service", list(KubernetesServiceType))
def test_publication(config, family, service):
    if family == "IPv6":
        config.ftp.host = "::"
        config.ftp.advertised_address = "::1"
    config.kubernetes.service_type = service
    config.ftp.transport = "explicit_tls"
    config.ftp.tls = FTPReferences(certificate_ref="partner", private_key_ref="partner")
    config.ftp.enable_for_all_users = True
    ports = [30021, 30100, 30101, 30102, 30103]
    compose = compose_model(config)["services"]["sftpwarden"]
    assert [int(p["published"]) for p in compose["ports"][1:]] == ports
    for v in compose["volumes"][-2:]:
        assert v["read_only"] and not v["bind"]["create_host_path"]
    resources = {o["kind"]: o for o in kubernetes_manifests(config)}
    spec = resources["Service"]["spec"]
    assert spec["ipFamilies"] == [family]
    assert [p["port"] for p in spec["ports"][1:]] == ports
    for item in spec["ports"][1:]:
        assert (item.get("nodePort") == item["port"]) == (service.value == "NodePort")
    pod = resources["StatefulSet"]["spec"]["template"]["spec"]
    server = pod["containers"][0]
    assert [p["containerPort"] for p in server["ports"][1:]] == ports
    assert {
        v["subPath"]
        for v in server["volumeMounts"]
        if v["name"].startswith("ftp-") and v["readOnly"]
    } == {"tls.crt", "tls.key"}
    assert all(v["name"] != "bootstrap" for v in server["volumeMounts"])
    assert "bootstrapContent" not in helm_values_text(config)
    config.ftp.tls.private_key_ref = "/var/tls/key"
    with pytest.raises(ProviderError, match="Secret"):
        helm_values_text(config)


def test_secret_lineage_and_retention(tmp_path, monkeypatch):
    cfg = default_project_config("files")
    resources = {}
    path = tmp_path / "users.yaml"
    deleted = []

    def create(config, document, *, action):
        assert action == "create" and document["immutable"]
        name = document["metadata"]["name"]
        document["metadata"].update(uid=name, resourceVersion="4")
        resources[name] = document

    def request(config, args, payload=None):
        if args[:2] == ["get", "secrets"]:
            return "\n".join("secret/" + name for name in resources if name != "files-0").encode()
        if args[0] == "get":
            return json.dumps(resources["files-0"]).encode()
        assert args[0] == "delete"
        deleted.append(json.loads(payload)["preconditions"])
        return b""

    monkeypatch.setattr(
        delivery.cluster, "get_resource", lambda config, kind, name: resources.get(name)
    )
    monkeypatch.setattr(delivery.cluster, "write_resource", create)
    monkeypatch.setattr(delivery.cluster, "request", request)
    names = []
    for i in range(3):
        data = f"schema_version: 3\nusers: []\n# private-record-{i}\n".encode()
        path.write_bytes(data)
        name = delivery.prepare_inputs(cfg, tmp_path)
        assert delivery.prepare_inputs(cfg, tmp_path) == name
        content = resources[name]["data"]
        assert base64.b64decode(content["users.yaml"]) == data
        if names:
            old = base64.b64decode(resources[names[-1]]["data"]["users.yaml"])
            assert base64.b64decode(content["previous"]) == hashlib.sha256(old).hexdigest().encode()
        names.append(name)
        resources["files-0"] = {
            "spec": {"volumes": [{"name": "bootstrap", "secret": {"secretName": name}}]}
        }
        output = yaml.safe_dump(kubernetes_manifests(cfg, tmp_path)) + helm_values_text(
            cfg, tmp_path
        )
        assert (
            name in output
            and "private-record" not in output
            and content["users.yaml"] not in output
        )
        delivery.retire_inputs(cfg, name)
    assert deleted == [dict(uid=names[0], resourceVersion="4")]
    first = resources[names[0]]
    for key, bad in [
        ("type", "Opaque"),
        ("metadata", dict(first["metadata"], ownerReferences=[{"name": "unrelated"}])),
        ("data", {"users.yaml": base64.b64encode(b"unverified").decode()}),
    ]:
        resources[names[0]] = {**first, key: bad}
        delivery.retire_inputs(cfg, names[-1])
    assert len(deleted) == 1
    resources[names[0]] = first
    resources["files-0"]["spec"]["volumes"].append(
        {"name": "referenced", "secret": {"secretName": names[0]}}
    )
    delivery.retire_inputs(cfg, names[-1])
    assert len(deleted) == 1
    active = resources.pop(names[-1])
    resources["unknown"] = {}
    with pytest.raises(ProviderError, match="ownership"):
        delivery.retire_inputs(cfg, names[-1])
    resources[names[-1]] = active
    resources[names[-1]]["immutable"] = False
    with pytest.raises(ProviderError, match="Conflicting"):
        delivery.prepare_inputs(cfg, tmp_path)
    path.write_bytes(b"schema_version: 3\nusers: []\n# next revision\n")
    with pytest.raises(ProviderError, match="previous"):
        delivery.prepare_inputs(cfg, tmp_path)


def test_bootstrap_refuses_untrusted_inputs(tmp_path, monkeypatch):
    from sftpwarden.render import kubernetes as renderer

    cfg = default_project_config("files")
    path = tmp_path / "users.yaml"
    with pytest.raises(ProviderError, match="missing"):
        renderer.bootstrap_name(cfg, tmp_path)
    path.write_bytes(b"schema_version: 2\nusers: []\n")
    with pytest.raises(ProviderError, match="schema"):
        renderer.bootstrap_name(cfg, tmp_path)
    with pytest.raises(ProviderError, match="Secret size"):
        renderer.bootstrap_name(cfg, tmp_path, content=bytes(1024 * 1024))
    monkeypatch.setattr(renderer, "MAX_METADATA_BYTES", 4)
    with pytest.raises(ProviderError, match="unreadable"):
        renderer.bootstrap_name(cfg, tmp_path)
    path.unlink()
    path.mkdir()
    with pytest.raises(ProviderError, match="unreadable"):
        renderer.bootstrap_name(cfg, tmp_path)


@pytest.mark.parametrize("running", ["off", "plain", "explicit_tls"])
@pytest.mark.parametrize("desired", ["off", "plain", "explicit_tls"])
def test_grant_matrix(config, monkeypatch, test_password_hash, running, desired):
    from sftpwarden.runtime.folder_delivery import revision
    from sftpwarden.users import ProviderUsers

    def policy(mode):
        if mode == "off":
            return FTPConfig()
        ftp = config.ftp.model_copy(deep=True)
        ftp.transport = mode
        if mode == "explicit_tls":
            ftp.tls = FTPReferences(certificate_ref="partner", private_key_ref="partner")
        return ftp

    source = ProviderUsers(
        schema_version=3,
        users=[
            SFTPUser(
                username="alice",
                password_hash=test_password_hash,
                password_scope="account",  # noqa: S106 - scope
            )
        ],
    )
    target = source.model_copy(deep=True)
    target.users[0].ftp_enabled = True
    live = dict(
        ftp=policy(running).model_dump(),
        applied=True,
        ftp_held=False,
        ftp_users=[],
        snapshot=revision(source),
    )
    config.ftp = policy(desired)
    entry = SimpleNamespace()
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"ftp_transport": running})
    monkeypatch.setattr(access_status, "inspect_access", lambda _: live)
    if running == "off" or running == desired:
        access_status.guard_transfer(entry, config, source, target)
    else:
        with pytest.raises(ProviderError, match="Deploy"):
            access_status.guard_transfer(entry, config, source, target)
    if running != "off" and running == desired:
        for field, invalid in (("ftp_held", True), ("applied", False), ("snapshot", "stale")):
            with monkeypatch.context() as patch:
                patch.setitem(live, field, invalid)
                with pytest.raises(ProviderError, match="Deploy"):
                    access_status.guard_transfer(entry, config, source, target)
    live.clear()
    access_status.guard_transfer(entry, config, target, source)


def test_missing_receipt_with_retained_storage_is_not_a_new_project(config, monkeypatch, tmp_path):
    from sftpwarden.config.access import SharedFolder

    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    entry = SimpleNamespace(remote=None, root=str(tmp_path))
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {})
    member = SFTPUser(username="bob", shared_folder="acme")
    access_status.guard_grant(entry, config, None, member)
    (tmp_path / "host_keys").mkdir()
    (tmp_path / "host_keys" / "retained").touch()
    with pytest.raises(ProviderError, match="folder"):
        access_status.guard_grant(entry, config, None, member)


def test_remote_replacement_requires_live_folder_proof(config, monkeypatch, tmp_path):
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.security.vault import token
    from sftpwarden.services import deployment_upgrade

    entry = SimpleNamespace(remote=True, root=str(tmp_path))
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    old = SFTPUser(username="bob", shared_folder="acme", account_id=token())
    new = old.model_copy(update={"account_id": token()})
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {})
    monkeypatch.setattr(deployment_upgrade, "deployed_version", lambda *a, **kw: "1.5.0")
    with pytest.raises(ProviderError, match="folder"):
        access_status.guard_grant(entry, config, old, new)
    access_status.guard_grant(entry, config, old, new.model_copy(update={"disabled": True}))
    access_status.guard_grant(entry, config, old, old.model_copy(update={"comment": "partner"}))


def test_transition_and_offline_guard(config, monkeypatch, test_password_hash):
    user = SFTPUser(username="alice", password_hash=test_password_hash)
    new = user.model_copy(update={"ftp_enabled": True})
    entry = SimpleNamespace()
    live = dict(
        ftp=config.ftp.model_dump(),
        ftp_users=["alice"],
        snapshot="test",
        applied=True,
        ftp_held=False,
    )
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"ftp_transport": "plain"})
    monkeypatch.setattr(access_status, "inspect_access", lambda _: live)
    access_status.guard_grant(entry, config, user, new)
    config.ftp.port += 1
    fields = access_status.access_fields(config, new, live, delivered=False)
    assert fields["ftp_effective"] and fields["requires_deploy"] and fields["ftp_source"] == "user"
    with pytest.raises(ProviderError, match="Deploy"):
        access_status.guard_grant(entry, config, user, new)
    live.clear()
    with pytest.raises(ProviderError, match="verify"):
        access_status.guard_grant(entry, config, user, new)
    access_status.guard_grant(entry, config, new, user)
    access_status.guard_grant(entry, config, new, new.model_copy(update={"disabled": True}))


def test_preflight_bindings_and_withdrawal(config, monkeypatch):
    entry = SimpleNamespace(remote=None)
    monkeypatch.setattr(ftp_delivery, "context_config", lambda _: config)
    command = ["run", "--entrypoint", "python"]
    assert ftp_delivery.probe_bindings(entry, command).count("--publish") == 5
    previous = config.ftp.model_dump()
    monkeypatch.setattr(ftp_delivery, "inspect_access", lambda _: dict(ftp=previous))
    assert ftp_delivery.probe_bindings(entry, command) == command
    entry.remote = True
    config.ftp.port += 1
    assert (
        "127.0.0.1:30022:30022"
        in ftp_delivery.probe_bindings(entry, ["ssh", "run --entrypoint python"])[1]
    )
    events = []
    config.ftp = FTPConfig()
    monkeypatch.setattr(ftp_delivery, "selected_target", lambda _: SimpleNamespace(config=config))

    def request(target, action, **kw):
        events.append(action)
        return dict(ftp=config.ftp.model_dump(), ftp_users=[], applied=True)

    monkeypatch.setattr(ftp_delivery, "request", request)
    plan = {"withdraw": True}
    ftp_delivery.deliver(entry, plan, lambda: events.append("deploy"))
    assert events == ["withdraw-ftp", "deploy", "inspect"]
    assert plan["admitted"] == 0 and plan["delivered"]
    monkeypatch.setattr(ftp_delivery, "inspect_access", lambda _: {})
    monkeypatch.setattr(ftp_delivery, "previous_transport", lambda _: {"ftp_transport": "plain"})
    with pytest.raises(ProviderError, match="withdrawal"):
        ftp_delivery.deliver(entry, plan, lambda: pytest.fail("unverified withdrawal"))


def test_storage_preflight_checks_access_and_redacts_errors(config, monkeypatch, tmp_path):
    from contextlib import nullcontext
    from pathlib import Path

    from sftpwarden.runtime import filesystem
    from sftpwarden.runtime import ftp_preflight as check

    failures = []
    checked = []

    def run(command, **kwargs):
        assert kwargs["user"] == kwargs["group"] == 65534 and kwargs["extra_groups"] == []
        assert kwargs["cwd"] == tmp_path and command[1:3] == ["-I", "-c"]
        return SimpleNamespace(returncode=int(bool(failures)))

    monkeypatch.setenv("SFTPWARDEN_CONFIG", "candidate")
    monkeypatch.setattr(check, "load_config", lambda _: config)
    monkeypatch.setattr(check, "render", checked.append)
    monkeypatch.setattr(filesystem, "open_private_directory", lambda path: 12345)
    monkeypatch.setattr(check.tempfile, "TemporaryDirectory", lambda **kw: nullcontext(tmp_path))
    monkeypatch.setattr(check.subprocess, "run", run)
    closed = []
    monkeypatch.setattr(
        check,
        "os",
        SimpleNamespace(
            environ=check.os.environ,
            close=closed.append,
            chmod=lambda path, mode: checked.append((Path(path), mode)),
        ),
    )
    check.main()
    assert checked == [config.ftp, (tmp_path, 0o755)]
    failures.append("unsafe")
    with pytest.raises(SystemExit, match="FTP preflight failed") as err:
        check.main()
    assert str(tmp_path) not in str(err.value)
    config.ftp = FTPConfig()
    check.main()
    assert closed == [12345, 12345]


def test_tls_inputs_validate_only_after_api_preflight(config, monkeypatch):
    from sftpwarden.config import ProviderType

    config.ftp.transport = "explicit_tls"
    config.ftp.tls = FTPReferences(certificate_ref="public", private_key_ref="protected")
    config.provider.type = ProviderType.SQLITE
    calls = []
    material = {}

    def request(cfg, args, data):
        assert "--dry-run=server" in args and json.loads(data)["kind"] == "Service"
        assert b"private" not in data
        calls.append("dry")

    monkeypatch.setattr(delivery.cluster, "request", request)
    monkeypatch.setattr(
        delivery.cluster, "get_resource", lambda cfg, kind, name: material.get(name)
    )
    monkeypatch.setattr(delivery, "validate_material", lambda *a: calls.append(a))
    for bad in [None, {"data": {}}, {"data": {"tls.crt": "!"}}]:
        material["public"] = bad
        with pytest.raises(ProviderError, match="Secret"):
            delivery.prepare_inputs(config, None)
    material.update(
        public={"data": {"tls.crt": base64.b64encode(b"certificate")}},
        protected={"data": {"tls.key": base64.b64encode(b"private")}},
    )
    assert delivery.prepare_inputs(config, None) == ""
    assert calls == ["dry"] * 4 + [(config.ftp.advertised_address, b"certificate", b"private")]
    delivery.retire_inputs(config, "")
    config.provider.type = ProviderType.YAML
    with pytest.raises(ProviderError, match="local provider"):
        delivery.prepare_inputs(config, None)


def test_ftp_activation_requires_matching_context_and_generation(config, monkeypatch):
    from sftpwarden.cli_commands import ftp_activation
    from sftpwarden.services import deployment_upgrade

    entry = SimpleNamespace(config=None, remote=True, name="files")
    monkeypatch.setattr(deployment_upgrade, "context_config", lambda _: config)
    monkeypatch.setattr(ftp_delivery, "context_config", lambda _: config)
    preview = ftp_activation.deploy_check(entry, dry_run=True, unattended=True)
    assert preview["warning"] and preview["phase"] == "preview"
    with pytest.raises(ProviderError, match="accept-plain"):
        ftp_activation.deploy_check(entry, dry_run=False, unattended=True)
    plan = ftp_activation.deploy_check(entry, dry_run=False, unattended=True, accept_plain=True)
    with pytest.raises(ProviderError, match="preflight"):
        ftp_delivery.deliver(
            entry, dict(plan, context="another"), lambda: pytest.fail("wrong context")
        )
    target = SimpleNamespace(config=config.model_copy(deep=True))
    monkeypatch.setattr(ftp_delivery, "selected_target", lambda _: target)
    target.config.ftp.port += 1
    with pytest.raises(ProviderError, match="changed during deployment"):
        ftp_delivery.deliver(entry, plan, lambda: "ready")
    entry.config = "project"
    monkeypatch.setattr(ftp_activation, "load_config", lambda _: config)
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"ftp_transport": "plain"})
    config.ftp = FTPConfig()
    removal = ftp_activation.deploy_check(entry, dry_run=True, unattended=True)
    assert removal["withdraw"] and removal["requires_deploy"] and removal["phase"] == "preview"


def test_shared_database_requires_provisioning_before_global_batch(config, monkeypatch, tmp_path):
    from sftpwarden.cli_commands import ftp_activation
    from sftpwarden.config import ProviderType
    from sftpwarden.users import ProviderUsers

    entry = SimpleNamespace(
        config=tmp_path / "project.yaml", remote=None, name="shared", root=tmp_path
    )
    config.provider.type = ProviderType.POSTGRESQL
    config.ftp.enable_for_all_users = True
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice")])
    monkeypatch.setattr(ftp_activation, "provider_from_config", lambda *a: object())
    monkeypatch.setattr(ftp_activation, "require_configured_schema", lambda _: users)
    monkeypatch.setattr(ftp_activation, "deployed", lambda _: None)
    monkeypatch.setattr(ftp_activation, "hidden", lambda *a, **kw: pytest.fail("unexpected prompt"))
    plan = ftp_activation.configure(entry, config, config, yes=True, dry=True)
    assert plan["missing"] == ("alice",) and "upstream" in plan["blockers"][0]
    with pytest.raises(ProviderError, match="upstream"):
        ftp_activation.configure(entry, config, config, yes=True, accept_plain=True)
    assert not entry.config.exists()


def test_remote_publication_replaces_service_before_admission(config, monkeypatch, tmp_path):
    from contextlib import nullcontext

    entry = SimpleNamespace(config=tmp_path / "project.yaml", remote=True, name="files")
    config.ftp.enable_for_all_users = True
    plan = dict(context=entry.name, policy=ftp_delivery.activation_policy(config))
    target = SimpleNamespace(config=config, cluster=False, lock=nullcontext)
    events = []
    monkeypatch.setattr(ftp_delivery, "context_config", lambda _: config)
    monkeypatch.setattr(ftp_delivery, "selected_target", lambda _: target)
    monkeypatch.setattr(ftp_delivery, "_publish", lambda *a: events.append("publish") or True)
    monkeypatch.setattr(ftp_delivery, "_admit", lambda *a: events.append("release"))

    def replace():
        events.append("deploy")
        if events.count("deploy") == 2:
            raise ProviderError("delivery interrupted")
        return "ok"

    with pytest.raises(ProviderError, match="interrupted"):
        ftp_delivery.deliver(entry, plan, replace)
    assert events == ["deploy", "publish", "deploy"]
    monkeypatch.setattr(ftp_delivery, "_publish", lambda *a: False)
    ftp_delivery.deliver(entry, plan, replace)
    assert events[-2:] == ["deploy", "release"]
