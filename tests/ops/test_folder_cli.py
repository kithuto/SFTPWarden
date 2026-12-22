"""Operator-visible review and consent for the shared-folder lifecycle."""

import json
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from sftpwarden.cli import app
from sftpwarden.cli_commands import folders
from sftpwarden.config import load_config
from sftpwarden.providers import provider_from_config


def test_declare_and_assign_without_deployment(local_project_factory, test_password_hash):
    root, entry = local_project_factory()
    runner = CliRunner()
    command = ["folder", "create", "team"]
    assert runner.invoke(app, command).exit_code
    command += ["--shared", "--upload-dir", "in"]
    assert runner.invoke(app, [*command, "--dry-run"]).exit_code == 0
    assert not load_config(entry.config).shared_folders
    result = runner.invoke(app, [*command, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["requires_deploy"]
    assert runner.invoke(app, command).exit_code
    config = load_config(entry.config)
    assert config.shared_folders["team"].generation is None
    result = runner.invoke(
        app,
        [
            "user",
            "create",
            "alice",
            "--password-hash",
            test_password_hash,
            "--shared-folder",
            "team",
            "--no-refresh",
        ],
    )
    assert result.exit_code == 0, result.output
    user = provider_from_config(root, config).read().users[0]
    assert user.shared_folder == "team" and user.upload_dir is None


@pytest.fixture
def operator(monkeypatch):
    selected = Mock()
    monkeypatch.setattr(folders, "service", lambda context: selected)
    selected.preview.return_value = {"revision": "approved"}
    selected.apply.return_value = {"outcome": "complete"}
    selected.resume.return_value = {"outcome": "cancelled"}
    return selected


@pytest.mark.parametrize(
    ("cmd", "action"),
    [
        ("folder convert alice --shared team --backup private.tgz", "convert"),
        ("folder member add team alice", "attach"),
        ("folder member remove team alice", "detach"),
        ("folder remove team", "retire"),
        ("user update alice --private-folder", "private"),
    ],
)
def test_review_and_confirmation(operator, cmd, action):
    runner = CliRunner()
    command = cmd.split()
    assert runner.invoke(app, [*command, "--json"]).exit_code
    assert runner.invoke(app, command, input="n\n").exit_code
    preview = runner.invoke(app, [*command, "--dry-run", "--json"])
    assert json.loads(preview.output) == {"revision": "approved"}
    operator.apply.assert_not_called()
    accepted = runner.invoke(app, command, input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert operator.apply.call_args.args[0]["action"] == action
    assert operator.apply.call_args.args[1] == "approved"


def test_double_consent_status_and_resume(operator):
    runner = CliRunner()
    destroy = ["folder", "destroy", "team"]
    for flags in ([], ["--yes"], ["--revision", "approved"], ["--confirm-id", "team"]):
        assert runner.invoke(app, [*destroy, *flags]).exit_code
    operator.apply.assert_not_called()
    assert (
        runner.invoke(app, [*destroy, "--confirm-id", "team", "--revision", "approved"]).exit_code
        == 0
    )
    operator.status.return_value = dict(folders=[], operation={})
    assert "No shared folders" in runner.invoke(app, ["folder", "list"]).output
    operator.status.return_value = dict(
        folders=[
            dict(
                folder_id="team",
                generation="team",
                count=0,
                members=[],
                present=True,
                status="retired",
                upload_dir="upload",
            )
        ],
        operation=dict(phase="deleting"),
    )
    for cmd in ("show", "status"):
        result = runner.invoke(app, ["folder", cmd, "team"])
        assert "retired" in result.output and "deleting" in result.output
    assert (
        runner.invoke(app, ["folder", "resume", "--operation-id", "op", "--cancel"]).exit_code == 0
    )
    operator.resume.assert_called_once_with("", "op", backup=None, cancel=True)
    for extra in (["--private-folder", "--no-refresh"], ["--revision", "approval"]):
        assert runner.invoke(app, ["user", "update", "alice", *extra]).exit_code
