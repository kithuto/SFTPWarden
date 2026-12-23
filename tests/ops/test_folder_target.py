"""Deployment routing and transport exclusion with disposable provider directories."""

import json
import os
import subprocess
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from sftpwarden.config import (
    DeployTarget,
    ProviderType,
    default_project_config,
    load_config,
    write_config,
)
from sftpwarden.config.access import SharedFolder
from sftpwarden.contexts import remote_context
from sftpwarden.providers import provider_from_config
from sftpwarden.runtime import folder_delivery as delivery
from sftpwarden.runtime.folder_review import change
from sftpwarden.services import folder_target as target
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import RuntimeError


@pytest.mark.skipif(os.name != "posix", reason="Executes the deployment host's POSIX shell")
@pytest.mark.parametrize("only", [True, False])
def test_ssh_publication(monkeypatch, local_project_factory, tmp_path, only):
    root, local = local_project_factory()
    remote = tmp_path / "remote dir"
    remote.mkdir()
    cfg = load_config(local.config)
    cfg.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    cfg.shared_folders["team"] = SharedFolder(upload_dir="upload")
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    for directory in (remote, root):
        write_config(directory / "sftpwarden.yaml", cfg)
        provider_from_config(directory, cfg).write(users)
    entry = remote_context(
        name="remote",
        provider=ProviderType.YAML,
        remote_url="deploy@example.org",
        local_root=None if only else root,
        remote_root=str(remote),
        remote_only=only,
        ssh_key=None,
        critical=False,
    )
    # Exercise the generated shell and its real conditional rename without a network service.
    monkeypatch.setattr(target, "ssh_base_command", lambda endpoint: ["sh", "-c"])
    monkeypatch.setattr(target, "remote_lock", lambda remote: nullcontext())
    endpoint = target.selected_target(entry)
    assert "docker compose" in endpoint.command()[-1]
    converted = change(users, "convert", "alice", "team", "upload")
    plan = dict(
        action="convert",
        username="alice",
        folder_id="team",
        upload="upload",
        provider=delivery.revision(users),
        target=delivery.revision(converted),
    )
    with endpoint.lock():
        endpoint.sync_file(plan, apply=False)
        endpoint.sync_file(plan, apply=True)
        endpoint.sync_file(plan, apply=True)
        assert provider_from_config(remote, cfg).read() == converted
        assert provider_from_config(root, cfg).read() == (users if only else converted)
        with pytest.raises(RuntimeError, match="stale"):
            endpoint.sync_file(plan, apply=False)
        with pytest.raises(RuntimeError, match="failed"):
            endpoint.remote_file("provider/users.yaml", b"new", b"stale")
        updated = cfg.model_copy(deep=True)
        updated.shared_folders["other"] = SharedFolder(upload_dir="upload")
        endpoint.write_definition(updated)
        assert load_config(remote / "sftpwarden.yaml") == updated
        write_config(remote / "sftpwarden.yaml", default_project_config("elsewhere"))
        with pytest.raises(RuntimeError, match="Remote configuration changed"):
            endpoint.write_definition(updated)


def test_control_channel_redaction(monkeypatch):
    runner = Mock()
    monkeypatch.setattr(subprocess, "run", runner)
    runner.return_value = subprocess.CompletedProcess([], 1, b"", b"secret")
    with pytest.raises(RuntimeError, match="command failed") as error:
        target.private_run(["worker"])
    assert "secret" not in str(error.value)
    runner.return_value.stderr = b"secret\nSFTPWarden: Stale approval."
    with pytest.raises(RuntimeError, match="Stale approval"):
        target.private_run(["worker"])
    runner.side_effect = OSError("secret")
    with pytest.raises(RuntimeError, match="Cannot reach"):
        target.private_run(["worker"])


def test_cluster_and_local_locks(local_project_factory, monkeypatch):
    root, entry = local_project_factory()
    local = target.selected_target(entry)
    with pytest.raises(RuntimeError, match="Missing remote"):
        local.remote_file("provider/users.yaml")
    with pytest.raises(RuntimeError, match="Missing project"):
        target.selected_target(entry.model_copy(update={"config": ""}))
    cfg = load_config(entry.config)
    cfg.deploy.target = DeployTarget.KUBERNETES
    cfg.kubernetes.kube_context = "test-pinned"
    write_config(entry.config, cfg)
    with pytest.raises(RuntimeError, match="project changed"), local.lock():
        pytest.fail()
    project = target.selected_target(entry)
    monkeypatch.setattr(target, "cluster_lock", lambda config, action: nullcontext())
    with project.lock():
        command = project.command()
        assert "test-pinned" in command and "exec" in command
    monkeypatch.setattr(target, "private_run", lambda *a: b"[]")
    with pytest.raises(RuntimeError, match="Malformed"):
        project.request("preview")
    directory = root / ".sftpwarden"
    directory.mkdir(exist_ok=True)
    (directory / "restore-transaction.json").touch()
    with pytest.raises(RuntimeError, match="interrupted restore"):
        project.request("preview")
    with pytest.raises(RuntimeError, match="interrupted restore"), project.lock():
        pytest.fail()
    (directory / "restore-transaction.json").write_text(
        json.dumps({"phase": "files_restored", "pending": []})
    )
    with project.lock():
        assert project.cluster


def test_stale_watcher_and_previous_pod_projection(tmp_path):
    users = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    old = delivery.revision(users)
    new = ProviderUsers(schema_version=3, users=[])
    current = delivery.revision(new)
    pvc = tmp_path / "users.yaml"
    pvc.write_text(new.model_dump_json())
    assert not delivery.retain_provider(tmp_path, pvc, users, "yaml")
    delivery.remember(tmp_path, old, current)
    delivery.check_delivery(tmp_path, current)
    with pytest.raises(RuntimeError, match="conflicts"):
        delivery.check_delivery(tmp_path, old)
    assert delivery.retain_provider(tmp_path, pvc, users, "yaml")
    pvc.write_text(users.model_dump_json())
    with pytest.raises(RuntimeError, match="retained provider"):
        delivery.retain_provider(tmp_path, pvc, users, "yaml")
    hold = tmp_path / delivery.OPERATION
    hold.touch()
    with pytest.raises(RuntimeError, match="conflicts"):
        delivery.check_delivery(tmp_path, current)
    assert delivery.retain_provider(tmp_path, pvc, new, "yaml")
    hold.unlink()
    delivery.remember(tmp_path, current, old)
    delivery.check_delivery(tmp_path, old)
    (tmp_path / delivery.HISTORY).write_text(json.dumps({}))
    with pytest.raises(RuntimeError, match="history"):
        delivery.check_delivery(tmp_path, old)
