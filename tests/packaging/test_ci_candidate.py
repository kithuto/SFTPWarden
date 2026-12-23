"""Promotion reuse must preserve validation, provenance and docs-only routing."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sftpwarden import __version__ as VERSION


@pytest.fixture
def routing():
    spec = importlib.util.spec_from_file_location("ci_candidate", Path("tools/ci_candidate.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def candidate():
    return {
        "id": 40,
        "event": "push",
        "head_branch": "dev",
        "head_sha": "a" * 40,
        "path": ".github/workflows/release.yml",
        "head_repository": {"full_name": "test/repo"},
        "head_commit": {"tree_id": "b" * 40},
        "status": "completed",
        "conclusion": "success",
    }


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["docs/guide.md"],
        ["README.md", "docs/conf.py"],
        ["CHANGELOG.md"],
    ],
)
def test_documentation_paths_need_only_the_docs_route(routing, paths):
    assert routing.docs_only(paths)


@pytest.mark.parametrize(
    "paths,expected",
    [
        (None, True),
        ([], False),
        (["README.md", "docs/cli.md", "requirements/docs.txt"], False),
        (["LICENSE", "SECURITY.md", ".github/dependabot.yml"], False),
        (["tests/cli/test_commands.py", "requirements/ci.txt"], False),
        (["docs/providers.md", "sftpwarden/providers/documents.py"], True),
        (["pyproject.toml"], True),
        (["requirements/runtime.txt"], True),
        (["requirements/watcher.txt"], True),
        (["requirements/fuzz.txt"], True),
        (["tools/fuzz_metadata.py"], True),
        (["tools/fuzz_providers.py"], True),
        ([".github/workflows/fuzz.yml"], False),
    ],
)
def test_fuzzing_is_scoped_to_dev_and_relevant_changes(routing, paths, expected):
    assert routing.needs_fuzzing("dev", paths) is expected
    assert not routing.needs_fuzzing("main", paths)


@pytest.mark.parametrize(
    "paths,expected",
    [
        (None, ["python", "actions"]),
        ([], []),
        (["README.md", "docs/cli.md", "SECURITY.md", ".github/dependabot.yml"], []),
        (["docker/watcher/Dockerfile", "requirements/ci.txt"], []),
        (["sftpwarden/cli.py", "tools/example.py", "tests/test_cli.py"], ["python"]),
        (["docs/conf.py"], ["python"]),
        (["pyproject.toml"], ["python"]),
        ([".github/workflows/ci.yml", ".github/workflows/fuzz.yaml"], ["actions"]),
        ([".github/actions/example/action.yml"], ["actions"]),
        (["action.yaml"], ["actions"]),
        ([".github/workflows/release.yml"], ["actions"]),
        (["tools/check.py", ".github/workflows/docs.yml"], ["python", "actions"]),
    ],
)
def test_codeql_selects_changed_languages_once(routing, paths, expected):
    assert routing.codeql_languages(paths) == expected


@pytest.mark.parametrize("selection", [["python"], ["actions"], ["python", "actions"]])
def test_required_codeql_must_complete_even_when_reusing_artifacts(routing, selection):
    results = {
        "version": {"result": "success", "outputs": {"codeql": json.dumps(selection)}},
        "reuse": {"result": "success"},
        "security": {"result": "success"},
    }
    with pytest.raises(RuntimeError, match="codeql"):
        routing.require_results("reuse", results)
    for outcome in ("failure", "cancelled", "skipped"):
        with pytest.raises(RuntimeError, match="codeql"):
            routing.require_results("reuse", {**results, "codeql": {"result": outcome}})
    routing.require_results("reuse", {**results, "codeql": {"result": "success"}})


def test_required_fuzzing_cannot_be_skipped_or_fail(routing):
    results = {
        "version": {"result": "success", "outputs": {"fuzz": "true", "codeql": "[]"}},
        "release-checks": {"result": "success"},
    }
    with pytest.raises(RuntimeError, match="fuzz"):
        routing.require_results("release-ci", results)
    for outcome in ("failure", "cancelled", "skipped"):
        with pytest.raises(RuntimeError, match="fuzz"):
            routing.require_results("release-ci", {**results, "fuzz": {"result": outcome}})
    routing.require_results("release-ci", {**results, "fuzz": {"result": "success"}})


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "sftpwarden/cli.py",
        "docker/runtime/Dockerfile",
        "charts/sftpwarden/Chart.yaml",
        "tests/test_docs.py",
        "LICENSE",
        ".github/workflows/release.yml",
        ".github/workflows/docs.yml",
        "tools/ci_candidate.py",
        "new-unknown-file",
        "docs-other/script.py",
    ],
)
def test_unknown_or_executable_changes_cannot_use_docs_route(routing, path):
    assert not routing.docs_only(["README.md", path])


def test_git_diff_handles_renames_deletions_and_large_change_sets(routing, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "sftpwarden").mkdir()
    (tmp_path / "sftpwarden/code.py").write_text("before\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    before = git("rev-parse", "HEAD")
    (tmp_path / "docs").mkdir()
    (tmp_path / "sftpwarden/code.py").rename(tmp_path / "docs/moved.md")
    for index in range(350):
        (tmp_path / f"docs/page-{index}.md").write_text("docs\n")
    git("add", ".")
    git("commit", "-qm", "renamed code and docs")
    paths = routing.changes(before, "HEAD")
    assert len(paths) == 352
    assert "sftpwarden/code.py" in paths and "docs/moved.md" in paths
    assert not routing.docs_only(paths)
    assert routing.changes("0" * 40, "HEAD") is None
    assert routing.changes("unknown", "HEAD") is None
    assert routing.changes("f" * 40, "HEAD") is None
    assert routing.changes(git("rev-parse", "HEAD"), "HEAD") == []


def install_api(monkeypatch, routing, runs, *, expired=None, missing=None, reports=()):
    def request(repository, path):
        assert repository == "test/repo"
        if "/artifacts?" in path:
            return {
                "artifacts": [
                    {"name": name, "expired": name == expired}
                    for name in (*routing.ARTIFACTS, *reports)
                    if name != missing
                ]
            }
        if "event=push&" in path:
            return {"workflow_runs": [run for run in runs if run["event"] == "push"]}
        return {"workflow_runs": runs}

    monkeypatch.setattr(routing, "request", request)


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_only_complete_identical_dev_candidate_can_be_reused(
    routing, candidate, monkeypatch, event
):
    candidate["event"] = event
    install_api(monkeypatch, routing, [candidate])
    assert routing.reusable_run("test/repo", "b" * 40, 99) == candidate
    assert routing.reusable_run("test/repo", "c" * 40, 99) is None
    assert routing.reusable_run("test/repo", "b" * 40, 40) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("event", "pull_request"),
        ("head_branch", "main"),
        ("path", ".github/workflows/other.yml"),
        ("head_repository", {"full_name": "untrusted/fork"}),
    ],
)
def test_other_workflows_branches_and_forks_are_not_trusted(
    routing, candidate, monkeypatch, field, value
):
    candidate[field] = value
    install_api(monkeypatch, routing, [candidate])
    assert routing.reusable_run("test/repo", "b" * 40, 99) is None


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped"])
def test_failed_candidate_cannot_fall_back_to_an_older_success(
    routing, candidate, monkeypatch, conclusion
):
    failed = {**candidate, "id": 41, "conclusion": conclusion}
    install_api(monkeypatch, routing, [failed, candidate])
    with pytest.raises(RuntimeError, match="failed or was cancelled"):
        routing.reusable_run("test/repo", "b" * 40, 99)


@pytest.mark.parametrize(
    "artifact",
    [
        "candidate-packages",
        "candidate-images-amd64",
        "candidate-images-arm64",
        "candidate-validation",
    ],
)
@pytest.mark.parametrize("kind", ["expired", "missing"])
def test_incomplete_or_expired_artifacts_require_fresh_validation(
    routing, candidate, monkeypatch, artifact, kind
):
    install_api(monkeypatch, routing, [candidate], **{kind: artifact})
    assert routing.reusable_run("test/repo", "b" * 40, 99) is None


@pytest.mark.parametrize("history", ["full", "pr", "failed", "busy", "expired", "offline"])
def test_dev_push_only_reuses_a_completed_identical_dev_validation(
    routing, candidate, monkeypatch, history
):
    monkeypatch.setattr(routing, "changes", lambda *_: ["sftpwarden/cli.py"])
    monkeypatch.setattr(routing, "git", lambda *_: "b" * 40)
    if history == "pr":
        candidate["event"] = "pull_request"
    if history == "failed":
        candidate["conclusion"] = "failure"
    if history == "busy":
        candidate.update(status="in_progress", conclusion=None)
    expired = "candidate-images-arm64" if history == "expired" else None
    install_api(monkeypatch, routing, [candidate], expired=expired)
    if history == "offline":

        def unavailable(*_):
            raise TimeoutError

        monkeypatch.setattr(routing, "request", unavailable)
    plan = routing.plan({}, "push", "refs/heads/dev", "d" * 40, 99, "test/repo")
    assert plan["mode"] == ("reuse" if history == "full" else "full")
    assert plan["source_run_id"] == ("40" if history == "full" else "99")
    assert plan["candidate_commit"] == ("a" * 40 if history == "full" else "d" * 40)
    assert plan["publish"] == "false"


def test_promotion_looks_past_reuploaded_copies_to_the_original_proof(
    routing, candidate, monkeypatch
):
    def request(repository, path):
        if "/artifacts?" not in path:
            return {"workflow_runs": [{**candidate, "id": 41}, candidate]}
        names = routing.ARTIFACTS | {"security-reports-arm64"}
        if "/41/" in path:
            names = names - {"candidate-validation"}
        return {"artifacts": [{"name": name, "expired": False} for name in names]}

    monkeypatch.setattr(routing, "request", request)
    assert routing.reusable_run("test/repo", "b" * 40, 99) == candidate


def test_waits_for_same_candidate_and_does_not_start_duplicate_validation(
    routing, candidate, monkeypatch
):
    pending = {**candidate, "status": "in_progress", "conclusion": None}
    responses = iter([None, pending, candidate])
    monkeypatch.setattr(routing, "reusable_run", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(routing.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(routing.time, "monotonic", lambda: 0)
    assert routing.select_candidate("test/repo", "b" * 40, 99, discovery_seconds=90) == candidate


def test_pending_validation_times_out_without_pretending_success(routing, candidate, monkeypatch):
    pending = {**candidate, "status": "in_progress"}
    monkeypatch.setattr(routing, "reusable_run", lambda *args, **kwargs: pending)
    clock = iter([0, 2200])
    monkeypatch.setattr(routing.time, "monotonic", lambda: next(clock))
    with pytest.raises(RuntimeError, match="still running"):
        routing.select_candidate("test/repo", "b" * 40, 99)


@pytest.mark.parametrize(
    "mode,required",
    [
        (
            "full",
            {
                "ordinary",
                "packages",
                "images",
                "contracts",
                "external",
                "cluster",
                "security",
                "version",
            },
        ),
        ("reuse", {"reuse", "security", "version"}),
        ("docs", {"documentation", "version"}),
        ("workflows", {"release-checks", "version"}),
        ("release-ci", {"release-checks", "version"}),
        ("tooling", {"ordinary", "version"}),
        ("quick", {"ordinary", "version"}),
    ],
)
def test_aggregate_requires_every_job_for_the_selected_route(routing, mode, required):
    results = {name: {"result": "success"} for name in required}
    results["version"]["outputs"] = {"codeql": "[]"}
    routing.require_results(mode, results)
    for name in required:
        for outcome in ("failure", "skipped", "cancelled"):
            with pytest.raises(RuntimeError):
                routing.require_results(mode, {**results, name: {"result": outcome}})
        missing = results.copy()
        missing.pop(name)
        with pytest.raises(RuntimeError):
            routing.require_results(mode, missing)
    routing.require_results(mode, {**results, "unused": {"result": "skipped"}})
    with pytest.raises(RuntimeError):
        routing.require_results(mode, {**results, "unused": {"result": "failure"}})
    with pytest.raises(ValueError):
        routing.require_results("unexpected", results)


def test_downloaded_receipt_matches_the_selected_run(routing, tmp_path):
    path = tmp_path / "proof.json"
    data = {"format": 1, "commit": "a" * 40, "tree": "b" * 40, "run_id": "40"}
    path.write_text(json.dumps(data))
    routing.verify_receipt(path, "a" * 40, "b" * 40, "40")
    for key in data:
        path.write_text(json.dumps({**data, key: "wrong"}))
        with pytest.raises(ValueError):
            routing.verify_receipt(path, "a" * 40, "b" * 40, "40")


@pytest.mark.parametrize(
    "event_name,ref,head_repo,base_branch,head_branch,paths,expected",
    [
        ("push", "refs/heads/dev", None, None, None, ["sftpwarden/cli.py"], "full"),
        ("push", "refs/heads/main", None, None, None, ["sftpwarden/cli.py"], "reuse"),
        ("push", "refs/heads/dev", None, None, None, ["README.md"], "docs"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/docs.txt"], "docs"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/ci.txt"], "tooling"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/quality.txt"], "tooling"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/security.txt"], "tooling"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/checks.txt"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/lock.txt"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/fuzz.txt"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["tools/fuzz_metadata.py"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["tools/fuzz_providers.py"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, [".github/dependabot.yml"], "release-ci"),
        ("push", "refs/heads/main", None, None, None, [".github/workflows/docs.yml"], "workflows"),
        ("push", "refs/heads/dev", None, None, None, [".github/workflows/new.yaml"], "workflows"),
        ("push", "refs/heads/dev", None, None, None, [".github/workflows/build.py"], "full"),
        ("push", "refs/heads/dev", None, None, None, [".github/workflows/sub/a.yml"], "full"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/runtime.txt"], "full"),
        ("push", "refs/heads/dev", None, None, None, ["requirements/watcher.txt"], "full"),
        ("push", "refs/heads/dev", None, None, None, ["tools/ci_candidate.py"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["tools/sign_release.py"], "release-ci"),
        ("push", "refs/heads/dev", None, None, None, ["tools/verify_openssh.py"], "release-ci"),
        ("push", "refs/heads/main", None, None, None, ["tools/pypi_candidate.py"], "release-ci"),
        (
            "pull_request",
            "refs/pull/1/merge",
            "test/repo",
            "main",
            "dev",
            [
                ".github/workflows/release.yml",
                "CONTRIBUTING.md",
                "tools/ci_candidate.py",
                "tools/pypi_candidate.py",
                "tests/packaging/test_ci_candidate.py",
                "tests/packaging/test_promotion_guards.py",
                "tests/packaging/test_workflows.py",
            ],
            "release-ci",
        ),
        (
            "workflow_dispatch",
            "refs/heads/dev",
            None,
            None,
            None,
            ["tools/ci_candidate.py"],
            "full",
        ),
        ("push", "refs/heads/main", None, None, None, ["pyproject.toml"], "reuse"),
        (
            "pull_request",
            "refs/pull/1/merge",
            "test/repo",
            "main",
            "dev",
            ["sftpwarden/cli.py"],
            "reuse",
        ),
        (
            "pull_request",
            "refs/pull/1/merge",
            "fork/repo",
            "main",
            "dev",
            ["sftpwarden/cli.py"],
            "full",
        ),
        (
            "pull_request",
            "refs/pull/1/merge",
            "test/repo",
            "dev",
            "fix",
            ["sftpwarden/cli.py"],
            "quick",
        ),
        (
            "pull_request",
            "refs/pull/1/merge",
            "test/repo",
            "main",
            "fix",
            ["sftpwarden/cli.py"],
            "full",
        ),
        ("pull_request", "refs/pull/1/merge", "test/repo", "main", "dev", ["README.md"], "docs"),
        (
            "pull_request",
            "refs/pull/28/merge",
            "test/repo",
            "dev",
            "dependabot/pip/dev/python-dependencies",
            ["requirements/build.txt", "requirements/docs.txt", "requirements/runtime.txt"],
            "quick",
        ),
        ("workflow_dispatch", "refs/heads/dev", None, None, None, None, "full"),
        ("workflow_dispatch", "refs/heads/dev", None, None, None, ["README.md"], "full"),
        ("push", "refs/heads/dev", None, None, None, None, "full"),
    ],
)
def test_event_routing_and_original_candidate_identity(
    routing,
    candidate,
    monkeypatch,
    tmp_path,
    event_name,
    ref,
    head_repo,
    base_branch,
    head_branch,
    paths,
    expected,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{VERSION}"\n')
    monkeypatch.setattr(routing, "changes", lambda *args: paths)
    monkeypatch.setattr(routing, "git", lambda *args: "b" * 40)
    bumped = event_name == "push" and "pyproject.toml" in (paths or [])
    previous = f"{VERSION}.dev0" if bumped else VERSION
    monkeypatch.setattr(
        routing.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            [], 0, f'[project]\nversion = "{previous}"\n', ""
        ),
    )
    looked_up = []

    def select(*args, **kwargs):
        looked_up.append(args)
        return candidate

    monkeypatch.setattr(routing, "select_candidate", select)
    install_api(monkeypatch, routing, [])
    event = {"before": "c" * 40}
    if head_repo:
        event["pull_request"] = {
            "base": {"sha": "c" * 40, "ref": base_branch},
            "head": {"ref": head_branch, "repo": {"full_name": head_repo}},
        }
    result = routing.plan(event, event_name, ref, "d" * 40, 99, "test/repo")
    assert result["mode"] == expected
    lock_change = any(path.startswith("requirements/") for path in paths or [])
    assert result["check_locks"] == ("true" if lock_change else "false")
    assert json.loads(result["codeql"]) == routing.codeql_languages(paths)
    if paths in (["sftpwarden/cli.py"], ["tools/fuzz_metadata.py"], ["tools/fuzz_providers.py"]):
        is_dev = base_branch == "dev" or ref == "refs/heads/dev"
        assert result["fuzz"] == str(is_dev).lower()
    assert bool(looked_up) == (expected == "reuse")
    assert result["candidate_commit"] == ("a" * 40 if expected == "reuse" else "d" * 40)
    assert result["source_run_id"] == ("40" if expected == "reuse" else "99")
    assert result["changed"] == str(bumped).lower()
    assert result["extended"] == (bumped or event_name == "workflow_dispatch" or paths is None)
    assert result["publish"] == str(bumped and ref == "refs/heads/main").lower()


@pytest.mark.parametrize(
    "other",
    [
        "sftpwarden/cli.py",
        "pyproject.toml",
        "docker/runtime/Dockerfile",
        "charts/sftpwarden/Chart.yaml",
        "tests/cli/test_cli.py",
        "docs/conf.py",
        "unknown",
    ],
)
def test_release_ci_route_cannot_mask_other_changes(routing, monkeypatch, other):
    monkeypatch.setattr(routing, "changes", lambda *_: [".github/workflows/release.yml", other])
    monkeypatch.setattr(routing, "git", lambda *_: "b" * 40)
    result = routing.plan({}, "pull_request", "refs/pull/1/merge", "d" * 40, 99, "test/repo")
    assert result["mode"] == "full"


@pytest.mark.parametrize("target", ["dev", "main"])
def test_workflow_changes_run_only_workflow_checks(routing, monkeypatch, target):
    paths = [
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        ".github/workflows/fuzz.yaml",
    ]
    monkeypatch.setattr(routing, "changes", lambda *_: paths)
    monkeypatch.setattr(routing, "git", lambda *_: "b" * 40)
    event = {"pull_request": {"base": {"ref": target}, "head": {"ref": "dev"}}}
    result = routing.plan(event, "pull_request", "refs/pull/1/merge", "d" * 40, 99, "test/repo")
    assert result["mode"] == "workflows"
    assert json.loads(result["codeql"]) == ["actions"]
    assert result["fuzz"] == result["publish"] == "false"
    paths.append("tools/ci_candidate.py")
    mixed = routing.plan(event, "pull_request", "refs/pull/1/merge", "d" * 40, 99, "test/repo")
    assert mixed["mode"] == "release-ci"
    assert json.loads(mixed["codeql"]) == ["python", "actions"]


def test_api_errors_cannot_be_treated_as_valid_evidence(routing, monkeypatch):
    def failure(*args):
        raise OSError("metadata unavailable")

    monkeypatch.setattr(routing, "request", failure)
    with pytest.raises(OSError, match="metadata unavailable"):
        routing.select_candidate("test/repo", "b" * 40, 99)


@pytest.mark.parametrize(
    "base_version,mode", [(VERSION, "quick"), ("0.1.0", "full"), (None, "full")]
)
def test_dev_pr_uses_full_matrix_if_version_changes_or_cannot_be_read(
    routing, monkeypatch, base_version, mode
):
    monkeypatch.setattr(routing, "changes", lambda *_: ["pyproject.toml"])
    monkeypatch.setattr(routing, "git", lambda *_: "b" * 40)
    monkeypatch.setattr(
        routing.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            [], int(base_version is None), f'[project]\nversion = "{base_version}"\n', ""
        ),
    )
    event = {"pull_request": {"base": {"sha": "c" * 40, "ref": "dev"}}}
    result = routing.plan(event, "pull_request", "refs/pull/1/merge", "d" * 40, 99, "test/repo")
    assert result["mode"] == mode
    assert result["extended"] == (mode == "full")
    assert result["publish"] == "false"
    assert result["fuzz"] == "true"
    assert json.loads(result["codeql"]) == ["python"]
    monkeypatch.setattr(routing, "changes", lambda *_: None)
    assert (
        routing.plan(event, "pull_request", "refs/pull/1/merge", "d" * 40, 99, "test/repo")["mode"]
        == "full"
    )


def test_quick_uses_the_same_coverage_job_as_the_complete_platform_matrix(routing):
    full = routing.ordinary_matrix("full", extended=True)
    assert len(full) == 12
    integration = routing.ordinary_matrix("full", extended=False)
    assert len(integration) == 8
    assert integration == [
        job
        for job in full
        if job["os"] == "ubuntu-latest" or job["python-version"] in {"3.11", "3.14"}
    ]
    assert routing.ordinary_matrix("quick", extended=False) == [
        {"os": "ubuntu-latest", "python-version": "3.14", "tox-env": "coverage"}
    ]
    assert {(j["os"], j["python-version"], j["tox-env"]) for j in full} == {
        (host, version, "coverage" if host == "ubuntu-latest" and version == "3.14" else env)
        for host in ("ubuntu-latest", "macos-latest", "windows-latest")
        for version, env in (
            ("3.11", "py311"),
            ("3.12", "py312"),
            ("3.13", "py313"),
            ("3.14", "py314"),
        )
    }


def test_version_change_cannot_reuse_integration_only_reports(routing, candidate, monkeypatch):
    reports = routing.platform_reports()
    assert len(reports) == 12
    install_api(
        monkeypatch, routing, [candidate], reports=reports, missing="unit-windows-latest-py3.12"
    )
    assert routing.reusable_run("test/repo", "b" * 40, 99, extended=True) is None
    install_api(monkeypatch, routing, [candidate], reports=reports)
    assert routing.reusable_run("test/repo", "b" * 40, 99, extended=True) == candidate


def test_workflow_entry_points_with_real_git_and_environment(tmp_path):
    script = Path("tools/ci_candidate.py").resolve()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{VERSION}"\n')
    git("add", ".")
    git("commit", "-qm", "initial")
    base = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_text("Documentation update\n")
    git("add", ".")
    git("commit", "-qm", "documentation")
    commit = git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"before": base}))
    output = tmp_path / "outputs"
    env = {
        **os.environ,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/dev",
        "GITHUB_SHA": commit,
        "GITHUB_RUN_ID": "99",
        "GITHUB_REPOSITORY": "test/repo",
        "CI_TREE": tree,
    }

    def run(action):
        return subprocess.run(
            [sys.executable, str(script), action],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    result = run("plan")
    assert result.returncode == 0, result.stderr
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values == {
        "mode": "docs",
        "check_locks": "false",
        "fuzz": "false",
        "codeql": "[]",
        "version": VERSION,
        "changed": "false",
        "publish": "false",
        "tree": tree,
        "candidate_commit": commit,
        "source_run_id": "99",
    }
    env.update(
        CI_MODE="docs",
        RESULTS=json.dumps(
            {
                "version": {"result": "success", "outputs": values},
                "documentation": {"result": "success"},
                "codeql": {"result": "skipped"},
            }
        ),
    )
    assert run("gate").returncode == 0
    assert not (tmp_path / "candidate-validation.json").exists()
    env["CI_MODE"] = "full"
    assert run("gate").returncode != 0
    assert not (tmp_path / "candidate-validation.json").exists()
    env["RESULTS"] = json.dumps(
        {
            n: {"result": "success", "outputs": values if n == "version" else {}}
            for n in (
                "version",
                "ordinary",
                "packages",
                "images",
                "contracts",
                "external",
                "cluster",
                "security",
            )
        }
    )
    assert run("gate").returncode == 0
    proof = tmp_path / "candidate-proof"
    proof.mkdir()
    (tmp_path / "candidate-validation.json").rename(proof / "candidate-validation.json")
    env.update(CANDIDATE_COMMIT=commit, SOURCE_RUN_ID="99")
    assert run("verify").returncode == 0
    env["SOURCE_RUN_ID"] = "100"
    assert run("verify").returncode != 0
    assert run("publication-gate").returncode != 0
    env["RESULTS"] = json.dumps(
        {
            name: {"result": "success"}
            for name in (
                "version",
                "gate",
                "publication-preflight",
                "publish-python",
                "publish-images",
                "publish-chart",
                "publish-indexes",
                "published-smoke",
                "sign-oci",
                "complete-release",
            )
        }
    )
    assert run("publication-gate").returncode == 0


@pytest.mark.parametrize(
    "name",
    [
        "version",
        "gate",
        "publication-preflight",
        "publish-python",
        "publish-images",
        "publish-chart",
        "publish-indexes",
        "published-smoke",
        "sign-oci",
        "complete-release",
    ],
)
@pytest.mark.parametrize("outcome", ["failure", "skipped", "cancelled", "missing"])
def test_publication_cannot_succeed_with_incomplete_jobs(routing, name, outcome):
    results = {job: {"result": "success"} for job in routing.PUBLICATION_JOBS}
    routing.require_publication(results)
    if outcome == "missing":
        results.pop(name)
    else:
        results[name]["result"] = outcome
    with pytest.raises(RuntimeError, match="Publication is incomplete"):
        routing.require_publication(results)


@pytest.mark.parametrize(
    "event_name,ref,changed,value,expected",
    [
        ("push", "refs/heads/main", True, False, True),
        ("push", "refs/heads/main", False, False, False),
        ("push", "refs/heads/dev", True, False, False),
        ("pull_request", "refs/pull/21/merge", True, True, False),
        ("workflow_dispatch", "refs/heads/main", False, False, False),
        ("workflow_dispatch", "refs/heads/main", False, "false", False),
        ("workflow_dispatch", "refs/heads/main", False, True, True),
        ("workflow_dispatch", "refs/heads/main", False, "true", True),
    ],
)
def test_only_main_version_bumps_or_explicit_main_recovery_publish(
    routing, event_name, ref, changed, value, expected
):
    assert (
        routing.publication_requested({"inputs": {"publish": value}}, event_name, ref, changed)
        is expected
    )


@pytest.mark.parametrize("ref", ["refs/heads/dev", f"refs/tags/v{VERSION}"])
def test_manual_publication_rejects_other_refs(routing, ref):
    with pytest.raises(ValueError, match="only allowed on main"):
        routing.publication_requested(
            {"inputs": {"publish": True}}, "workflow_dispatch", ref, False
        )


@pytest.mark.parametrize("available", [True, False])
def test_manual_recovery_reuses_only_a_verified_identical_candidate(
    routing, candidate, monkeypatch, tmp_path, available
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{VERSION}"\n')
    monkeypatch.setattr(routing, "changes", lambda *args: [])
    monkeypatch.setattr(routing, "git", lambda *args: "b" * 40)
    lookups = []

    def select(repository, tree, current_run, **kwargs):
        lookups.append((repository, tree, current_run))
        return candidate if available else None

    monkeypatch.setattr(routing, "select_candidate", select)
    result = routing.plan(
        {"inputs": {"publish": "true"}},
        "workflow_dispatch",
        "refs/heads/main",
        "d" * 40,
        99,
        "test/repo",
    )
    assert lookups == [("test/repo", "b" * 40, 99)]
    assert result["publish"] == "true" and result["changed"] == "false"
    assert result["mode"] == ("reuse" if available else "full")
    assert result["candidate_commit"] == ("a" * 40 if available else "d" * 40)


def test_candidate_search_continues_to_the_next_page(routing, candidate, monkeypatch):
    calls = []

    def request(repository, path):
        calls.append(path)
        if path.endswith("&page=1"):
            return {"workflow_runs": [{**candidate, "head_commit": {"tree_id": "c" * 40}}] * 100}
        if path.endswith("&page=2"):
            return {"workflow_runs": [candidate]}
        return {"artifacts": [{"name": name, "expired": False} for name in routing.ARTIFACTS]}

    monkeypatch.setattr(routing, "request", request)
    assert routing.reusable_run("test/repo", "b" * 40, 99) == candidate
    assert len(calls) == 3
