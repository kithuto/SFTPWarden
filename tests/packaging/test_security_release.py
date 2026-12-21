"""Exercise the patch helper and promotion against a disposable Git history."""

import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sftpwarden import __version__ as VERSION

REPO = "example/SFTPWarden"
SCRIPT = Path("tools/security_release.py").resolve()
SERIES, PATCH = VERSION.rsplit(".", 1)
NEXT = f"{SERIES}.{int(PATCH) + 1}"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def prepare(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "Update Alpine.", *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    module = importlib.import_module("promote_security")
    monkeypatch.chdir(tmp_path)
    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    for name in (
        "pyproject.toml",
        "charts/sftpwarden/Chart.yaml",
        "sftpwarden/release_compatibility.json",
        "README.md",
        "docs/index.md",
        "docs/getting-started.md",
        "CHANGELOG.md",
    ):
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPT.parents[1] / path, path)
    git("add", ".")
    git("commit", "-qm", "stable")
    git("tag", f"v{VERSION}")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    return module


def test_preview_write_and_repeated_bump(release):
    assert release.next_patch(f"{SERIES}.9") == f"{SERIES}.10"
    readme = Path("README.md").read_text(encoding="utf-8")
    compatibility = Path("sftpwarden/release_compatibility.json")
    original = json.loads(compatibility.read_text())
    assert prepare().returncode == 0
    assert not git("status", "--porcelain")
    assert prepare("--write").returncode == 0
    assert Path("README.md").read_text(encoding="utf-8") == readme.replace(
        f"**SFTPWarden {VERSION}**", f"**SFTPWarden {NEXT}**"
    )
    assert Path("charts/sftpwarden/Chart.yaml").read_text().count(NEXT) == 2
    assert json.loads(compatibility.read_text()) == {**original, "release": NEXT}
    before = git("diff")
    assert prepare("--write").returncode != 0
    assert git("diff") == before


def test_inconsistent_metadata_is_rejected_before_writing(release):
    Path("docs/index.md").write_text("different release")
    assert prepare("--write").returncode != 0
    assert git("diff", "--name-only") == "docs/index.md"


@pytest.fixture
def patch(release):
    base = git("rev-parse", "HEAD")
    assert prepare("--write").returncode == 0
    git("commit", "-qam", f"security: release {NEXT} (#45)")
    git("update-ref", "refs/remotes/origin/dev", "HEAD")
    run = {
        "event": "push",
        "id": 45,
        "conclusion": "success",
        "path": ".github/workflows/release.yml",
        "head_sha": git("rev-parse", "HEAD"),
        "head_branch": "dev",
        "head_repository": {"full_name": REPO},
    }
    return run, base


def test_only_current_verified_security_commits_are_eligible(release, patch):
    run, base = patch
    assert release.eligible(run, REPO, base) == NEXT
    for overrides in (
        {"conclusion": "failure"},
        {"head_repository": {"full_name": "fork/repo"}},
        {"event": "workflow_dispatch"},
        {"path": "other.yml"},
        {"head_sha": base},
    ):
        assert release.eligible({**run, **overrides}, REPO, base) is None
    git("commit", "--allow-empty", "-qm", "ordinary change")
    git("update-ref", "refs/remotes/origin/dev", "HEAD")
    run["head_sha"] = git("rev-parse", "HEAD")
    assert release.eligible(run, REPO, base) is None
    git("commit", "--allow-empty", "-qm", f"security: release {NEXT}")
    git("update-ref", "refs/remotes/origin/dev", "HEAD")
    run["head_sha"] = git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="unrelated dev"):
        release.eligible(run, REPO, base)


def test_promotion_requires_both_successful_runs_and_an_unchanged_merge_tree(
    release, patch, monkeypatch
):
    run, base = patch
    sha = run["head_sha"]
    pull = {
        "number": 2,
        "state": "open",
        "mergeable_state": "clean",
        "draft": False,
        "merge_commit_sha": "c" * 40,
        "base": {"ref": "main", "sha": base},
        "head": {"ref": "dev", "sha": sha, "repo": {"full_name": REPO}},
    }
    responses = {
        "branches/dev": {"commit": {"sha": sha}},
        "branches/main": {"commit": {"sha": base}},
        "pulls": [],
        "pulls/2": pull,
        "actions/runs/45": run,
        "git/commits/" + "c" * 40: {"tree": {"sha": git("rev-parse", "HEAD^{tree}")}},
    }
    writes = []

    def api(endpoint, method="GET", **fields):
        if method == "GET":
            return responses[endpoint]
        writes.append((endpoint, method, fields))
        return {"merged": True}

    monkeypatch.setattr(release, "api", api)
    release.promote(run, REPO, base, NEXT)
    assert len(writes) == 1 and writes[0][:2] == ("pulls", "POST")
    creation = writes.pop()[2]
    assert creation["head"] == "dev" and creation["base"] == "main"
    pull.update(title=creation["title"], body=creation["body"])
    pr_run = {**run, "event": "pull_request", "pull_requests": [pull]}
    for endpoint, bad in (
        ("branches/dev", {"commit": {"sha": base}}),
        ("pulls/2", {**pull, "mergeable_state": "blocked"}),
        ("actions/runs/45", {**run, "conclusion": "cancelled"}),
        ("git/commits/" + "c" * 40, {"tree": {"sha": "wrong"}}),
    ):
        with monkeypatch.context() as context:
            context.setitem(responses, endpoint, bad)
            with pytest.raises(RuntimeError):
                release.promote(pr_run, REPO, base, NEXT)
        assert not writes
    release.promote(pr_run, REPO, base, NEXT)
    assert writes == [("pulls/2/merge", "PUT", {"sha": sha, "merge_method": "merge"})]
