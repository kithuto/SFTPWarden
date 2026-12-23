"""Verify reader gates with isolated engines, interrupted transactions and custom images."""

from types import SimpleNamespace

import pytest

from sftpwarden.config import KubernetesMode, load_config
from sftpwarden.runtime.capabilities import READER, require_reader
from sftpwarden.services import reader_compatibility as readers
from sftpwarden.services.reader_compatibility import cluster_candidate, compose_candidate
from sftpwarden.system.commands import CommandResult
from sftpwarden.utils.errors import RuntimeError


def test_runtime_probe_requires_explicit_capability(local_project_factory, monkeypatch):
    _, entry = local_project_factory()
    config = load_config(entry.config)
    require_reader(READER)
    with pytest.raises(ValueError):
        require_reader("obsolete")
    assert not readers.requirements(2) and readers.requirements(3)["required_reader"] == READER
    for value in (None, READER, "1.4.3", ""):
        monkeypatch.setattr(
            readers.deployment_upgrade, "deployed_version", lambda *a, v=value, **kw: v
        )
        if value in (READER, None):
            readers.check_deployed(entry, config)
        else:
            with pytest.raises(RuntimeError, match="Deploy"):
                readers.check_deployed(entry, config)


def test_compose_probes_before_delivery(local_project_factory):
    _, entry = local_project_factory()
    config = load_config(entry.config)
    config.docker.image = "synthetic/example:v3"
    commands = []

    def execute(args, *, cwd):
        commands.append(args)
        return CommandResult(args, 0, reader if "run" in args else "", "")

    for reader in ("old", READER):
        commands.clear()
        if reader == READER:
            compose_candidate(entry, config, execute)
        else:
            with pytest.raises(RuntimeError, match="Candidate"):
                compose_candidate(entry, config, execute)
        pull, probe, cleanup = commands
        assert pull[-1] == "pull" and config.docker.image in probe
        assert "--read-only" in probe and "none" in probe and "--filter" in cleanup
    with pytest.raises(RuntimeError, match="verify"):
        compose_candidate(entry, config, lambda args, **kw: CommandResult(args, 1, "", ""))


def test_chart_and_image_both_required(local_project_factory, monkeypatch):
    from sftpwarden.services import kubernetes_identity as cluster

    _, entry = local_project_factory()
    cfg = load_config(entry.config)
    cfg.kubernetes.mode = KubernetesMode.HELM
    pods = []
    commands = []
    monkeypatch.setattr(cluster, "write_resource", lambda config, pod, **kw: pods.append(pod))
    monkeypatch.setattr(cluster, "get_resource", lambda *a: pods[-1])

    def request(config, args):
        commands.append(args)
        return reader.encode() if args[0] == "logs" else b""

    monkeypatch.setattr(cluster, "request", request)
    monkeypatch.setattr(readers.deployment_upgrade, "request", lambda args: "name: legacy")
    with pytest.raises(RuntimeError, match="chart"):
        cluster_candidate(cfg)
    assert not pods
    monkeypatch.setattr(
        readers.deployment_upgrade,
        "request",
        lambda args: f"annotations:\n  sftpwarden.io/reader: {READER}",
    )
    for reader in ("legacy", READER):
        if reader == READER:
            cluster_candidate(cfg)
        else:
            with pytest.raises(RuntimeError, match="cluster runtime"):
                cluster_candidate(cfg)
        assert commands[-1][:2] == ["delete", "pod"]
        assert "volumes" not in pods[-1]["spec"]
        assert not pods[-1]["spec"]["automountServiceAccountToken"]


def test_installed_watcher_needs_matching_heartbeat(monkeypatch, tmp_path):
    from sftpwarden.utils._version import get_version
    from sftpwarden.watcher import process, upgrade

    entry = SimpleNamespace(config="config", remote=True)
    state = SimpleNamespace(installed=True, activated=True)
    monkeypatch.setattr(readers, "load_global_config", lambda: SimpleNamespace(watcher=state))
    receipt = dict(status="complete", version=get_version())
    monkeypatch.setattr(upgrade, "read_receipt", lambda: receipt)
    with pytest.raises(RuntimeError, match="watcher"):
        readers.check_watcher(entry)
    receipt["reader"] = READER
    import json
    import time

    receipt["process"] = {"instance": "live"}
    path = tmp_path / "process"
    monkeypatch.setattr(process, "process_path", lambda: path)
    monkeypatch.setattr(upgrade, "process_path", lambda: path)
    path.write_text("{}")
    with pytest.raises(RuntimeError, match="watcher"):
        readers.check_watcher(entry)
    path.write_text(
        json.dumps(
            dict(reader=READER, instance="live", version=get_version(), heartbeat=time.time())
        )
    )
    readers.check_watcher(entry)
    saved = receipt.copy()
    receipt.clear()
    readers.check_watcher(entry)
    receipt.update(saved, status="pending")
    with pytest.raises(RuntimeError, match="watcher"):
        readers.check_watcher(entry)
    receipt.update(saved)
    state.activated = False
    path.unlink()
    readers.check_watcher(entry)


def test_remote_candidate_and_unavailable_deployed_reader(local_project_factory, monkeypatch):
    root, entry = local_project_factory()
    config = load_config(entry.config)
    config.docker.image = "synthetic/example:v3"
    remote = SimpleNamespace(remote=object(), root=root, config=None)
    monkeypatch.setattr(readers, "ssh_base_command", lambda _: ["ssh", "example"])
    commands = []

    def execute(args, *, cwd):
        assert cwd == root and args[:2] == ["ssh", "example"] and len(args) == 3
        commands.append(args[-1])
        return CommandResult(args, 0, READER if "runtime.capabilities" in args[-1] else "", "")

    compose_candidate(remote, config, execute)
    pull, probe, cleanup = commands
    assert pull == "docker pull synthetic/example:v3"
    assert "--network none" in probe and "--filter" in cleanup

    def unavailable(*a, **kw):
        raise RuntimeError("Unavailable")

    monkeypatch.setattr(readers.deployment_upgrade, "deployed_version", unavailable)
    with pytest.raises(RuntimeError, match="Deploy"):
        readers.check_deployed(remote, config)


def test_interrupted_v3_requires_the_same_policy_and_a_current_reader(
    local_project_factory, monkeypatch
):
    from sftpwarden.config import write_config
    from sftpwarden.providers import provider_from_config
    from sftpwarden.services import schema_transition as migration
    from sftpwarden.users import ProviderUsers, SFTPUser
    from sftpwarden.users.schemas import migrate_provider_users
    from sftpwarden.utils.errors import ProviderError

    root, entry = local_project_factory()
    config = load_config(entry.config)
    config.provider.user_schema = 2
    write_config(entry.config, config)
    provider = provider_from_config(root, config)
    source = ProviderUsers(schema_version=2, users=[SFTPUser(username="alice", disabled=True)])
    provider.write(source)
    target = migrate_provider_users(source, to_version=3)
    installed = "1.4.3"
    monkeypatch.setattr(readers.deployment_upgrade, "deployed_version", lambda *a, **kw: installed)

    def publish():
        migration.publish_schema_transition(entry, config, source, target, provider=provider)

    with pytest.raises(RuntimeError, match="Deploy"):
        publish()
    assert migration.pending_transition(entry) is None and provider.read() == source
    installed = READER

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(provider, "replace_if_unchanged", interrupt)
        with pytest.raises(KeyboardInterrupt):
            publish()
    installed = "1.4.3"
    with pytest.raises(RuntimeError, match="Deploy"):
        migration.resume_schema_transition(entry, config)
    installed = READER
    changed = config.model_copy(deep=True)
    changed.auth.allow_password = not config.auth.allow_password
    write_config(entry.config, changed)
    with pytest.raises(ProviderError, match="Access settings"):
        migration.resume_schema_transition(entry, changed)
    assert provider.read() == source and migration.pending_transition(entry)
    write_config(entry.config, config)
    migration.resume_schema_transition(entry, config)
    assert migration.pending_transition(entry) is None
    final = load_config(entry.config)
    assert final.provider.user_schema == 3 and provider_from_config(root, final).read() == target
