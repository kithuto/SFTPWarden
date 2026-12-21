"""Exercise post-publication branch updates without credentials or network access."""

import importlib
import subprocess
from pathlib import Path

import pytest

PUBLISHED = "a" * 40
REPO = "example/SFTPWarden"
COMPARE = f"repos/{REPO}/compare/dev...{PUBLISHED}"
MAIN = f"repos/{REPO}/git/ref/heads/main"
DEV = f"repos/{REPO}/git/refs/heads/dev"


@pytest.fixture
def sync(monkeypatch):
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    module = importlib.import_module("sync_dev")
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "example")
    monkeypatch.setenv("GITHUB_SHA", PUBLISHED)
    responses = {"user": "example", COMPARE: "ahead", MAIN: PUBLISHED, DEV: PUBLISHED}
    commands = []

    def request(command, **kwargs):
        assert command[:2] == ["gh", "api"]
        commands.append(command)
        response = responses[command[2]]
        if isinstance(response, Exception):
            raise response
        return response + "\n"

    monkeypatch.setattr(module.subprocess, "check_output", request)
    return module.main, responses, commands


def test_fast_forward_targets_only_the_verified_main_commit(sync):
    run, _, commands = sync
    run()
    assert [c[2] for c in commands] == ["user", COMPARE, MAIN, DEV]
    assert commands[-1][3:] == [
        "--jq",
        ".object.sha",
        "--method",
        "PATCH",
        "-f",
        f"sha={PUBLISHED}",
        "-F",
        "force=false",
    ]


@pytest.mark.parametrize("status", ["identical", "behind", "diverged"])
def test_no_write_when_current_or_when_dev_has_unpublished_changes(sync, status):
    run, responses, commands = sync
    responses[COMPARE] = status
    run()
    assert [c[2] for c in commands] == ["user", COMPARE]


def test_superseded_release_cannot_update_dev(sync):
    run, responses, commands = sync
    responses[MAIN] = "b" * 40
    run()
    assert [c[2] for c in commands] == ["user", COMPARE, MAIN]


def test_unconfigured_secret_warns_without_using_another_credential(sync, monkeypatch, capsys):
    run, _, commands = sync
    monkeypatch.delenv("GH_TOKEN")
    run()
    assert "::warning::" in capsys.readouterr().out
    assert not commands


@pytest.mark.parametrize("path", ["user", COMPARE])
def test_untrusted_identity_or_unknown_history_fails_closed(sync, path):
    run, responses, commands = sync
    responses[path] = "unknown"
    with pytest.raises(RuntimeError):
        run()
    assert DEV not in [c[2] for c in commands]


def test_concurrent_push_rejection_is_never_retried_with_force(sync):
    run, responses, commands = sync
    responses[DEV] = subprocess.CalledProcessError(1, ["gh", "api"])
    with pytest.raises(subprocess.CalledProcessError):
        run()
    assert [c[-1] for c in commands if c[2] == DEV] == ["force=false"]


def test_unconfirmed_write_fails(sync):
    run, responses, _ = sync
    responses[DEV] = "b" * 40
    with pytest.raises(RuntimeError, match="did not confirm"):
        run()
