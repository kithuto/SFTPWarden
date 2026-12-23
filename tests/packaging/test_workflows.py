"""GitHub Actions workflow policy tests."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml


def workflow_text(name: str) -> str:
    """Read a workflow file by name."""
    return Path(".github/workflows", name).read_text(encoding="utf-8")


def assert_uses_action(text: str, action: str) -> None:
    """Assert that a workflow uses an action without pinning a specific version."""
    assert re.search(rf"uses:\s+{re.escape(action)}@", text)


def workflow_data(name: str) -> dict:
    """Read workflow structure without YAML 1.1 converting the `on` key to True."""
    document = yaml.safe_load(workflow_text(name))
    # PyYAML uses YAML 1.1; normalize this one GitHub Actions schema key explicitly.
    if True in document:
        assert "on" not in document
        document["on"] = document.pop(True)
    return document


def test_dependabot_targets_dev_and_tracks_existing_manifests() -> None:
    config = yaml.safe_load(Path(".github/dependabot.yml").read_text())
    updates = config["updates"]
    for update in updates:
        assert update["schedule"]["interval"] == "weekly"
        assert update["target-branch"] == "dev"
    python = [update for update in updates if update["package-ecosystem"] == "pip"]
    assert len(python) == 1 and python[0]["directory"] == "/"
    assert Path("pyproject.toml").is_file() and Path("requirements/runtime.txt").is_file()
    assert any(update["package-ecosystem"] == "github-actions" for update in updates)
    docker = next(update for update in updates if update["package-ecosystem"] == "docker")
    assert {"/docker/runtime", "/docker/watcher"} <= set(docker["directories"])
    for directory in docker["directories"]:
        assert (Path(directory.lstrip("/")) / "Dockerfile").is_file()
    for update in updates:
        if update["package-ecosystem"] == "docker-compose":
            for directory in update["directories"]:
                root = Path(directory.lstrip("/"))
                assert any(root.glob("*compose*.y*ml"))


def test_ci_validates_integration_and_promotion_changes() -> None:
    workflow = workflow_data("ci.yml")
    assert set(workflow["on"]) == {"workflow_call"}
    release = workflow_data("release.yml")
    trigger = release["on"]["pull_request"]
    assert set(trigger["branches"]) == {"dev", "main"}
    assert "paths" not in trigger
    assert "pull_request_target" not in release["on"]
    assert release["permissions"] == {"contents": "read"}
    assert set(release["on"]["push"]["branches"]) == {"dev", "main"}
    assert release["jobs"]["ordinary"]["uses"] == "./.github/workflows/ci.yml"
    assert release["concurrency"]["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"


def test_changed_locks_are_checked_before_downstream_jobs() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    steps = jobs["version"]["steps"]
    plan = next(step for step in steps if step.get("id") == "version")
    check = next(step for step in steps if "lock_requirements.py --check" in step.get("run", ""))
    assert steps.index(plan) < steps.index(check)
    assert check["if"] == "steps.version.outputs.check_locks == 'true'"
    assert not check.get("continue-on-error")
    assert "--require-hashes --only-binary=:all: -r requirements/lock.txt" in check["run"]
    assert "version" in jobs["gate"]["needs"]
    assert "version" in jobs["packages"]["needs"]
    assert Path("requirements/lock.txt").read_text().startswith("uv==")


def test_fuzzing_uses_release_routing_and_an_isolated_manual_run() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    assert jobs["version"]["outputs"]["fuzz"] == "${{ steps.version.outputs.fuzz }}"
    assert jobs["fuzz"]["needs"] == "version"
    assert jobs["fuzz"]["if"] == "needs.version.outputs.fuzz == 'true'"
    assert jobs["fuzz"]["uses"] == "./.github/workflows/fuzz.yml"
    workflow = workflow_data("fuzz.yml")
    assert set(workflow["on"]) == {"workflow_call", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["providers"]
    assert job["if"] == "github.ref == 'refs/heads/dev' || github.base_ref == 'dev'"
    assert job["timeout-minutes"] <= 5
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "-r requirements/fuzz.txt" in commands
    assert "-r requirements/watcher.txt" in commands
    for module, runs, seconds in (("fuzz_metadata", 50000, 30), ("fuzz_providers", 6000, 15)):
        command = f"python -m tools.{module} -runs={runs} -max_len=512 -max_total_time={seconds}"
        assert commands.splitlines().count(command) == 1
        assert f"tools/{module}.py" in str(jobs["release-checks"]["steps"])


def test_codeql_uses_the_release_diff_without_running_project_code() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    assert jobs["version"]["outputs"]["codeql"] == "${{ steps.version.outputs.codeql }}"
    job = jobs["codeql"]
    assert job["needs"] == "version"
    assert job["if"] == "needs.version.outputs.codeql != '[]'"
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["language"] == "${{ fromJSON(needs.version.outputs.codeql) }}"
    assert job["permissions"] == {"contents": "read", "security-events": "write"}
    checkout, init, analyze = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert init["uses"].startswith("github/codeql-action/init@")
    assert init["with"]["languages"] == "${{ matrix.language }}"
    assert init["with"]["build-mode"] == "none"
    assert analyze["uses"].startswith("github/codeql-action/analyze@")
    assert init["uses"].split("@")[1] == analyze["uses"].split("@")[1]
    assert analyze["with"]["category"] == "/language:${{ matrix.language }}"
    assert analyze["with"]["wait-for-processing"] is True


def test_ci_runs_all_supported_python_versions_on_each_native_host() -> None:
    job = workflow_data("ci.yml")["jobs"]["test"]
    matrix = job["strategy"]["matrix"]
    release = workflow_data("release.yml")["jobs"]
    assert matrix == {"include": "${{ fromJSON(inputs.test-matrix) }}"}
    assert (
        release["version"]["outputs"]["ordinary_matrix"]
        == "${{ steps.version.outputs.ordinary_matrix }}"
    )
    assert (
        release["ordinary"]["with"]["test-matrix"] == "${{ needs.version.outputs.ordinary_matrix }}"
    )
    assert job["runs-on"] == "${{ matrix.os }}"
    assert job.get("continue-on-error", False) is False
    assert job["strategy"]["fail-fast"] is False
    assert (
        release["ordinary"]["with"]["full-validation"]
        == "${{ needs.version.outputs.mode == 'full' }}"
    )
    native = [s for s in job["steps"] if "tools.check_native_device" in s.get("run", "")]
    assert len(native) == 1
    assert native[0]["if"] == "inputs.full-validation && matrix.python-version == '3.14'"
    assert native[0].get("continue-on-error", False) is False
    execution = next(step for step in job["steps"] if step.get("id") == "tests")
    assert execution["run"] == "tox -e ${{ matrix.tox-env }} -- --junitxml=test-results.xml"
    assert execution.get("continue-on-error", False) is False
    report = next(step for step in job["steps"] if "upload-artifact@" in step.get("uses", ""))
    assert report["if"] == "always()"
    assert report["with"]["path"] == "test-results.xml"
    assert "matrix.os" in report["with"]["name"]
    assert "matrix.python-version" in report["with"]["name"]


def test_ci_quality_enforces_coverage_with_existing_checks() -> None:
    steps = workflow_data("ci.yml")["jobs"]["quality"]["steps"]
    assert any("tox -e lint,mypy,docs,audit" in step.get("run", "") for step in steps)
    assert not any(
        "coverage" in step.get("run", "") or "package," in step.get("run", "") for step in steps
    )
    candidate = str(workflow_data("release.yml")["jobs"]["packages"]["steps"])
    assert "python -m twine check dist/*.whl dist/*.tar.gz" in candidate
    assert "Generated artifacts in candidate wheel" in candidate


def test_docs_workflow_only_builds_and_deploys_from_main() -> None:
    """Keep documentation publication scoped to main branch updates."""
    text = workflow_text("docs.yml")

    assert "push:" in text
    assert "branches: [main]" in text
    assert "pull_request:" not in text
    assert "branches: [dev]" not in text
    assert "README.md" in text
    assert "docs/**" in text
    assert ".github/workflows/docs.yml" in text
    assert "CHANGELOG.md" in text
    assert_uses_action(text, "actions/upload-pages-artifact")
    assert_uses_action(text, "actions/deploy-pages")


def test_security_scans_contributors_without_write_credentials() -> None:
    workflow = workflow_data("security.yml")
    assert "pull_request" not in workflow["on"]
    assert "workflow_call" in workflow["on"]
    assert {"schedule", "workflow_dispatch"} <= workflow["on"].keys()
    assert "pull_request_target" not in workflow["on"]
    scan = workflow["jobs"]["container-scan"]
    assert scan["permissions"] == {"contents": "read", "actions": "read"}
    scans = [step for step in scan["steps"] if "trivy-action@" in step.get("uses", "")]
    assert len(scans) == 2
    # Scan once without discarding lower-severity findings. The separate gate
    # must not inherit trivy-action's SARIF severity override.
    assert all(step["with"]["format"] == "json" for step in scans)
    assert all(step["with"]["exit-code"] == "0" for step in scans)
    assert all(step["with"]["severity"] == "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL" for step in scans)
    assert all(step["with"]["ignore-unfixed"] is False for step in scans)
    assert all(step.get("continue-on-error", False) is False for step in scans)
    gate = next(step for step in scan["steps"] if step.get("id") == "container-policy")
    assert gate["if"] == "always()"
    assert gate.get("continue-on-error", False) is False
    assert "for image in runtime watcher" in gate["run"]
    assert "--format sarif --severity UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL" in gate["run"]
    assert "--format table --severity HIGH,CRITICAL --exit-code 1" in gate["run"]
    assert 'exit "$status"' in gate["run"]
    upload = next(step for step in scan["steps"] if "upload-artifact@" in step.get("uses", ""))
    assert upload["if"] == "always()"
    for image in ("runtime", "watcher"):
        assert f"trivy-{image}.json" in upload["with"]["path"]
        assert f"trivy-{image}.sarif" in upload["with"]["path"]
    publisher = workflow["jobs"]["publish-sarif"]
    assert "head.repo.full_name == github.repository" in publisher["if"]
    assert not any(
        "run" in step or "checkout@" in step.get("uses", "") for step in publisher["steps"]
    )


def test_docs_and_promotion_routes_do_not_repeat_the_full_candidate_graph() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    assert jobs["ordinary"]["if"] == (
        "needs.version.outputs.mode == 'full' || needs.version.outputs.mode == 'tooling'"
        " || needs.version.outputs.mode == 'quick'"
    )
    assert jobs["packages"]["if"] == "needs.version.outputs.mode == 'full'"
    assert all("version" in jobs[name]["needs"] for name in ("ordinary", "packages"))
    assert jobs["documentation"]["if"] == "needs.version.outputs.mode == 'docs'"
    checks = jobs["release-checks"]
    assert checks["if"] == (
        "needs.version.outputs.mode == 'release-ci' || needs.version.outputs.mode == 'workflows'"
    )
    assert checks["needs"] == ["version"]
    lint = next(step for step in checks["steps"] if "ACTIONLINT_SHA256" in step.get("env", {}))
    assert re.fullmatch(r"[a-f0-9]{64}", lint["env"]["ACTIONLINT_SHA256"])
    assert lint["run"].index("sha256sum --check") < lint["run"].index("tar -xzf")
    focused = next(
        step
        for step in checks["steps"]
        if step.get("if") == "needs.version.outputs.mode == 'workflows'"
    )
    assert "test_workflows.py" in focused["run"] and "test_promotion_guards" not in focused["run"]
    commands = next(
        step["run"]
        for step in checks["steps"]
        if step.get("if") == "needs.version.outputs.mode == 'release-ci'"
    )
    assert "python -m pytest" in commands
    for suite in ("test_ci_candidate.py", "test_promotion_guards.py", "test_workflows.py"):
        assert suite in commands
    assert all(command not in commands for command in ("docker", "kind", "tox"))
    docs_commands = str(jobs["documentation"]["steps"])
    assert "sphinx" in docs_commands
    assert all(command not in docs_commands for command in ("docker", "kind", "tox"))
    assert [
        step["run"] for step in jobs["documentation"]["steps"] if "pytest" in step.get("run", "")
    ] == ["python -m pytest --confcutdir=tests/packaging tests/packaging/test_operator_examples.py"]
    assert jobs["reuse"]["if"] == "needs.version.outputs.mode == 'reuse'"
    assert jobs["reuse"]["uses"] == "./.github/workflows/reuse.yml"
    assert jobs["security"]["needs"] == ["version", "images", "reuse"]
    assert jobs["security"]["uses"] == "./.github/workflows/security.yml"
    assert (
        jobs["security"]["with"]["candidate-commit"]
        == "${{ needs.version.outputs.candidate_commit }}"
    )
    assert jobs["version"]["permissions"] == {"contents": "read", "actions": "read"}
    assert "ci_candidate.py plan" in str(jobs["version"]["steps"])
    assert "candidate-validation" in str(jobs["gate"]["steps"])
    for name in (
        "publication-preflight",
        "publish-python",
        "publish-images",
        "publish-chart",
        "published-smoke",
        "complete-release",
    ):
        assert (
            jobs[name]["env"]["CANDIDATE_COMMIT"] == "${{ needs.version.outputs.candidate_commit }}"
        )
        assert 'verify dist --commit "$GITHUB_SHA"' not in str(jobs[name])
    assert "sftpwarden-candidate:$CANDIDATE_COMMIT-$ARCH" in str(jobs["publish-images"])
    assert '"$GITHUB_SHA"' in str(jobs["complete-release"])


def test_reused_artifacts_keep_original_provenance_and_are_rescanned_once() -> None:
    job = workflow_data("reuse.yml")["jobs"]["artifacts"]
    assert set(job["strategy"]["matrix"]["artifact"]) == {
        "candidate-packages",
        "candidate-images-amd64",
        "candidate-images-arm64",
    }
    downloads = [s for s in job["steps"] if "download-artifact@" in s.get("uses", "")]
    assert all(s["with"]["run-id"] == "${{ inputs.source-run-id }}" for s in downloads)
    commands = str(job["steps"])
    assert "ci_candidate.py verify" in commands
    assert 'release_artifacts.py verify candidate --commit "$CANDIDATE_COMMIT"' in commands
    assert "docker build" not in commands and "python -m build" not in commands
    scans = workflow_data("security.yml")["jobs"]["container-scan"]
    assert {m["arch"] for m in scans["strategy"]["matrix"]["include"]} == {"amd64", "arm64"}
    builds = [s for s in scans["steps"] if "docker build" in s.get("run", "")]
    assert len(builds) == 2 and all(s["if"] == "inputs.candidate-commit == ''" for s in builds)
    assert all("--no-cache-filter base " in s["run"] for s in builds)
    assert "docker load" in str(scans["steps"])
    assert "trivy-action@" not in workflow_text("docker.yml")


def test_openssh_check_is_required_on_fresh_and_reused_images() -> None:
    steps = workflow_data("security.yml")["jobs"]["container-scan"]["steps"]
    check = next(step for step in steps if step.get("id") == "openssh")
    assert "if" not in check and not check.get("continue-on-error")
    assert any("docker load" in s.get("run", "") for s in steps[: steps.index(check)])
    assert "ARG OPENSSH_VERSION=" in check["run"]
    assert "--pull=never" in check["run"] and "sftpwarden:security" in check["run"]
    assert '"$pin" < tools/verify_openssh.py' in check["run"]


def test_openssh_check_requires_the_exact_published_revision(monkeypatch) -> None:
    from tools import verify_openssh

    pin = "10.3_p1-r2"
    versions = [pin]

    def query(command, *, timeout):
        assert command[:5] == ["apk", "query", "--no-cache", "--from", "none"]
        assert command[6] == "https://dl-cdn.alpinelinux.org/alpine/v3.24/main"
        assert command[-1] == "openssh-server" and 0 < timeout < 60
        return json.dumps([{"version": version} for version in versions])

    monkeypatch.setattr(subprocess, "check_output", query)
    verify_openssh.verify(pin, pin, "3.24.4")
    with pytest.raises(SystemExit, match="Dockerfile pin"):
        verify_openssh.verify(pin, "10.3_p1-r1", "3.24.4")
    for published in (["10.3_p1-r3"], ["10.4_p1-r0"], [], [pin, "10.3_p1-r3"]):
        versions[:] = published
        with pytest.raises(SystemExit, match="Cannot verify|OpenSSH changed"):
            verify_openssh.verify(pin, pin, "3.24.4")


def test_scorecard_only_scans_main_releases_and_scheduled_or_manual_runs() -> None:
    workflow = workflow_data("scorecard.yml")
    assert set(workflow["on"]) == {"push", "schedule", "workflow_dispatch"}
    assert workflow["on"]["push"] == {"branches": ["main"], "paths": ["pyproject.toml"]}
    assert workflow["permissions"] == {"contents": "read"}
    version = workflow["jobs"]["version"]
    assert version["if"] == "github.event_name == 'push'"
    assert version["outputs"]["increased"] == "${{ steps.compare.outputs.increased }}"
    assert version["steps"][0]["with"]["fetch-depth"] == 0
    assert version["steps"][1]["id"] == "compare"
    assert version["steps"][1]["env"]["BEFORE"] == "${{ github.event.before }}"
    job = workflow["jobs"]["scorecard"]
    assert job["needs"] == "version"
    assert job["if"] == (
        "github.ref == 'refs/heads/main' && !cancelled() && "
        "(github.event_name != 'push' || needs.version.outputs.increased == 'true')"
    )
    checkout, scan, upload = job["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert scan["uses"].startswith("ossf/scorecard-action@")
    assert scan["with"]["publish_results"] is True
    assert upload["uses"].startswith("github/codeql-action/upload-sarif@")
    assert upload["with"]["sarif_file"] == scan["with"]["results_file"]


def test_scorecard_compares_numeric_project_versions(tmp_path: Path) -> None:
    step = workflow_data("scorecard.yml")["jobs"]["version"]["steps"][1]
    assert step["shell"] == "python3 -I {0}"
    project = Path("pyproject.toml").read_text()
    current = tomllib.loads(project)["project"]["version"]
    major, minor, patch = map(int, current.split("."))
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(project)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "pyproject.toml"], cwd=tmp_path, check=True)
    before = subprocess.check_output(["git", "write-tree"], cwd=tmp_path, text=True).strip()
    output = tmp_path / "output"
    for version, expected in (
        (current, "false"),
        (f"{major}.{minor}.{patch + 1}", "true"),
        (f"{major}.{minor + 1}.0", "true"),
        (f"{major + 1}.0.0", "true"),
        (f"{major - 1}.{minor}.{patch}", "false"),
    ):
        manifest.write_text(f'[project]\nname = "test"\nversion = "{version}"\n')
        output.write_text("")
        subprocess.run(
            [sys.executable, "-I", "-c", step["run"]],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "BEFORE": before, "GITHUB_OUTPUT": str(output)},
            check=True,
        )
        assert output.read_text().strip() == f"increased={expected}"


def test_candidate_images_are_built_once_and_tested_on_native_platforms() -> None:
    workflow = workflow_data("docker.yml")
    assert set(workflow["on"]) == {"workflow_call"}
    job = workflow["jobs"]["images"]
    matrix = job["strategy"]["matrix"]["include"]
    assert {item["arch"]: item["runner"] for item in matrix} == {
        "amd64": "ubuntu-24.04",
        "arm64": "ubuntu-24.04-arm",
    }
    assert workflow["permissions"] == {"contents": "read"}
    text = workflow_text("docker.yml")
    assert text.count("docker build --target") == 2
    for image in ("runtime", "watcher"):
        assert f"docker build --target {image}-wheel --no-cache-filter base " in text
    assert "SFTPWARDEN_TEST_INSTALLED_ARTIFACT" in text
    assert "python -I tools/run_release_gates.py load" in text
    assert "not release_kubernetes" not in text
    assert "docker save" in text and "docker push" not in text
    assert "runtime-sbom.spdx.json" in text and "watcher-sbom.spdx.json" in text


def test_publication_depends_on_complete_candidate_graph_and_never_rebuilds() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    tools = next(
        step
        for step in jobs["cluster"]["steps"]
        if step.get("name") == "Install pinned disposable cluster tools"
    )
    assert "go install" not in tools["run"]
    assert 'echo "$KIND_SHA256  kind" | sha256sum --check' in tools["run"]
    assert all(
        re.fullmatch(r"[0-9a-f]{64}", item["kind_sha256"])
        for item in jobs["cluster"]["strategy"]["matrix"]["include"]
    )
    assert "KUBECONFIG" not in jobs["cluster"]["env"]
    runners = jobs["cluster"]["strategy"]["matrix"]["include"]
    assert sorted((item["arch"], item["group"]) for item in runners) == [
        ("amd64", "a"),
        ("amd64", "b"),
        ("amd64", "upgrade"),
        ("arm64", "a"),
        ("arm64", "b"),
    ]
    assert any(
        'echo "KUBECONFIG=$RUNNER_TEMP/candidate-kubeconfig" >> "$GITHUB_ENV"'
        in step.get("run", "")
        for step in jobs["cluster"]["steps"]
    )
    sdist = next(
        step for step in jobs["packages"]["steps"] if "candidate sdist" in step.get("name", "")
    )
    assert sdist["env"]["SFTPWARDEN_TEST_INSTALLED_ARTIFACT"] == "1"
    assert "dist/sftpwarden-$VERSION.tar.gz" in sdist["run"]
    assert "pip wheel --no-index --no-deps --no-build-isolation" in sdist["run"]
    assert 'pip install --no-index --no-deps "$candidate_env"/*.whl' in sdist["run"]
    assert "-I -m pytest tests/release_validation/test_local_user_workflows.py" in sdist["run"]
    assert set(jobs["gate"]["needs"]) == {
        "version",
        "ordinary",
        "fuzz",
        "codeql",
        "packages",
        "images",
        "contracts",
        "external",
        "cluster",
        "documentation",
        "release-checks",
        "reuse",
        "security",
    }
    assert jobs["gate"]["if"] == "always()"
    assert "ci_candidate.py gate" in str(jobs["gate"]["steps"])
    preflight = jobs["publication-preflight"]
    assert set(preflight["needs"]) == {"version", "gate"}
    assert "needs.version.outputs.publish == 'true'" in preflight["if"]
    for name in ("publish-python", "publish-chart", "publish-images"):
        job = jobs[name]
        assert "publication-preflight" in job["needs"]
        assert "always()" not in job.get("if", "")
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        assert "release_artifacts.py verify" in commands
        assert not any(
            command in commands for command in ("docker build", "helm package", "python -m build")
        )
    assert set(jobs["published-smoke"]["needs"]) >= {
        "publish-python",
        "publish-chart",
        "publish-indexes",
    }
    smoke = "\n".join(step.get("run", "") for step in jobs["published-smoke"]["steps"])
    assert 'pypi_candidate.py dist --version "$VERSION" --smoke-install --wait-seconds 300' in smoke
    assert 'pip install --no-cache-dir "sftpwarden==$VERSION"' not in smoke
    assert "python -I -m sftpwarden --version" in smoke
    assert "--require-hashes --only-binary=:all: -r requirements/watcher.txt" in smoke
    assert "published-smoke" in jobs["complete-release"]["needs"]
    assert "--latest" not in str(jobs["publish-indexes"])
    assert "--latest" in str(jobs["complete-release"])
    assert jobs["publish-python"]["permissions"] == {"contents": "read", "id-token": "write"}


def test_signatures_are_bound_to_main_and_required_before_latest() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    preflight, sign, complete = (
        jobs[n] for n in ("publication-preflight", "sign-oci", "complete-release")
    )
    assert preflight["permissions"] == {
        "id-token": "write",
        "contents": "read",
        "attestations": "write",
    }
    assert sign["permissions"] == {"id-token": "write", "contents": "read", "packages": "write"}
    for job in (preflight, sign):
        assert "github.ref == 'refs/heads/main'" in job["if"]
        assert (
            "github.event_name == 'push' || github.event_name == 'workflow_dispatch'" in job["if"]
        )
        assert job["steps"][0]["with"]["persist-credentials"] is False
    attestation = next(step for step in preflight["steps"] if step.get("id") == "attest")
    assert re.fullmatch(r"actions/attest@[0-9a-f]{40}", attestation["uses"])
    assets = next(s["with"]["files"] for s in complete["steps"] if "files" in s.get("with", {}))
    assert set(assets.splitlines()) == set(attestation["with"]["subject-path"].splitlines()) | {
        "proof/provenance.sigstore.json"
    }
    assert "recovered" in attestation["if"]
    assert "--recover" in str(preflight["steps"])
    assert "published-smoke" in sign["needs"]
    assert "sign-oci" in complete["needs"]
    assert re.search(r"sigstore/cosign-installer@[0-9a-f]{40}", str(sign["steps"]))
    assert set(jobs["publish-images"]["outputs"]) == {
        f"{role}_{arch}" for role in ("runtime", "watcher") for arch in ("amd64", "arm64")
    }
    assert "tools/sign_release.py sign" in str(sign["steps"])
    commands = "\n".join(step.get("run", "") for step in complete["steps"])
    assert commands.index("sign_release.py check") < commands.index("--latest")
    assert commands.index("--bundle") < commands.index("--latest")
    advancement = next(s["run"] for s in complete["steps"] if "--latest" in s.get("run", ""))
    assert (
        '--latest "$SIGNED_RUNTIME"' in advancement and '--latest "$SIGNED_WATCHER"' in advancement
    )


def test_release_is_checked_as_a_draft_and_locked_before_latest() -> None:
    steps = workflow_data("release.yml")["jobs"]["complete-release"]["steps"]
    upload = next(step for step in steps if "action-gh-release@" in step.get("uses", ""))
    assert upload["with"]["draft"] is True
    assert upload["with"]["fail_on_unmatched_files"] is True
    assert upload["with"]["overwrite_files"] is False
    assert upload["if"] == "steps.prepare.outputs.published == 'false'"
    publish = next(step for step in steps if "--publish-draft" in step.get("run", ""))
    assert publish["if"] == upload["if"]
    assert publish["env"]["DRAFT_ID"] == "${{ steps.draft.outputs.id }}"
    assert '--publish-draft "$DRAFT_ID"' in publish["run"]
    prepare = next(step for step in steps if "--prepare" in step.get("run", ""))
    verify = next(step for step in steps if "--complete" in step.get("run", ""))
    latest = next(step for step in steps if "--latest" in step.get("run", ""))
    assert steps.index(prepare) < steps.index(upload) < steps.index(publish)
    assert steps.index(publish) < steps.index(verify) < steps.index(latest)
    assert "if" not in verify


def test_publication_chain_handles_skipped_ancestors_without_ignoring_failed_gates() -> None:
    """Main reuse skips build jobs; implicit success() must not skip publication."""
    jobs = workflow_data("release.yml")["jobs"]
    for name in (
        "publication-preflight",
        "publish-python",
        "publish-images",
        "publish-chart",
        "publish-indexes",
        "published-smoke",
        "sign-oci",
        "complete-release",
    ):
        condition = jobs[name].get("if", "")
        assert "!cancelled()" in condition, name
        assert "needs.version.outputs.publish == 'true'" in condition, name
        for dependency in jobs[name]["needs"]:
            assert f"needs.{dependency}.result == 'success'" in condition, (name, dependency)


def test_publication_has_an_explicit_recovery_request_and_completion_gate() -> None:
    workflow = workflow_data("release.yml")
    option = workflow["on"]["workflow_dispatch"]["inputs"]["publish"]
    assert option["type"] == "boolean" and option["default"] is False
    jobs = workflow["jobs"]
    assert jobs["version"]["outputs"]["publish"] == "${{ steps.version.outputs.publish }}"
    gate = jobs["publication-gate"]
    assert set(gate["needs"]) == {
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
    }
    assert gate["if"] == "always() && needs.version.outputs.publish == 'true'"
    assert "ci_candidate.py publication-gate" in str(gate["steps"])


def test_external_groups_reuse_verified_images_and_do_not_serialize_clusters() -> None:
    jobs = workflow_data("release.yml")["jobs"]
    assert jobs["packages"]["needs"] == ["version"]
    assert "external" not in jobs["cluster"]["needs"]
    assert set(jobs["external"]["needs"]) == {"packages", "images"}
    assert "run_release_gates.py contracts" in str(jobs["contracts"])
    external = workflow_data("external.yml")["jobs"]["external"]
    setup_python = next(
        step
        for step in external["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    )
    tool_cache = setup_python["env"]["AGENT_TOOLSDIRECTORY"]
    assert "matrix.group == 'deployment'" in tool_cache and "runner.temp" in tool_cache
    assert set(external["strategy"]["matrix"]["arch"]) == {"amd64", "arm64"}
    assert set(external["strategy"]["matrix"]["group"]) == {
        "policy",
        "deployment",
        "delivery",
        "databases",
        "recovery",
    }
    commands = "\n".join(step.get("run", "") for step in external["steps"])
    assert "docker build" not in commands
    assert "release_artifacts.py verify candidate-images" in commands
    assert "docker load" in commands
    assert 'run_release_gates.py "$GROUP"' in commands
    historical = next(
        step for step in external["steps"] if "sftpwarden==1.4.3" in step.get("run", "")
    )
    assert historical["if"] == "matrix.group == 'recovery'"
    script = historical["run"]
    assert "66cccaa4e6b367e39cd3d60644621be2c421892099b2b74567b680ddc5aff19d" in script
    assert script.index("pip download --require-hashes") < script.index(
        'pip install --no-index --no-deps "$legacy/sftpwarden-1.4.3-py3-none-any.whl"'
    )
    assert '-r "$legacy/reader.txt"' in script
    assert 'test -x "$SFTPWARDEN_LEGACY_PYTHON"' in commands
    assert "not release_upgrade" in commands and "not release_legacy_reader" not in commands


def test_external_actions_are_immutable_and_failure_gates_are_not_waived() -> None:
    for path in Path(".github/workflows").iterdir():
        if path.suffix not in {".yml", ".yaml"}:
            continue
        workflow = workflow_data(path.name)
        for job in workflow["jobs"].values():
            for step in [job, *job.get("steps", [])]:
                assert not step.get("continue-on-error", False)
                action = step.get("uses", "")
                if action and not action.startswith("./"):
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), (path.name, action)
