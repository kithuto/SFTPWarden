"""Route CI conservatively and reuse only complete, identical trusted candidates."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import tomllib
import urllib.request
from pathlib import Path

DOC_FILES = frozenset(
    {
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
        "AGENTS.md",
        "requirements/docs.txt",
    }
)
FUZZ_FILES = frozenset(
    {
        "tools/fuzz_metadata.py",
        "tools/fuzz_providers.py",
        "requirements/fuzz.txt",
    }
)
# Only files covered by focused checks may use this route alongside the contributor guide.
RELEASE_CI_FILES = frozenset(
    {
        *FUZZ_FILES,
        "tools/lock_requirements.py",
        ".github/dependabot.yml",
        "CONTRIBUTING.md",
        "tools/ci_candidate.py",
        "tools/github_candidate.py",
        "tools/promote_image.py",
        "tools/promote_index.py",
        "tools/sign_release.py",
        "tools/verify_openssh.py",
        "tools/pypi_candidate.py",
        "tests/packaging/test_ci_candidate.py",
        "tests/packaging/test_locked_dependencies.py",
        "requirements/checks.txt",
        "requirements/lock.txt",
        "tests/packaging/test_promotion_guards.py",
        "tests/packaging/test_workflows.py",
    }
)
ARTIFACTS = frozenset(
    {
        "candidate-packages",
        "candidate-images-amd64",
        "candidate-images-arm64",
        "candidate-validation",
    }
)
FULL_JOBS = frozenset({"ordinary", "packages", "images", "contracts", "external", "cluster"})
PUBLICATION_JOBS = frozenset(
    {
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
)


def publication_requested(event: dict, event_name: str, ref: str, changed: bool) -> bool:
    """Publish version bumps on main or explicitly requested recovery on main."""
    value = event.get("inputs", {}).get("publish", False)
    manual = event_name == "workflow_dispatch" and (value is True or value == "true")
    if manual and ref != "refs/heads/main":
        raise ValueError("Publication recovery is only allowed on main.")
    return ref == "refs/heads/main" and ((event_name == "push" and changed) or manual)


def git(*args: str) -> str:
    """Read exact Git state without evaluating shell input."""
    return subprocess.check_output(["git", *args], text=True).strip()


def docs_only(paths: list[str]) -> bool:
    """Unknown paths require full validation; renames must include both names."""
    return all(path in DOC_FILES or path.startswith("docs/") for path in paths)


def is_workflow(path: str) -> bool:
    """Match only workflow files directly under GitHub's workflow directory."""
    return re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path) is not None


def codeql_languages(paths: list[str] | None) -> list[str]:
    """Select the changed languages and scan both when the diff is unknown."""
    if paths is None:
        return ["python", "actions"]
    languages = []
    if any(path.endswith((".py", ".pyw")) or path == "pyproject.toml" for path in paths):
        languages.append("python")
    if any(
        (path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")))
        or path.rsplit("/", 1)[-1] in {"action.yml", "action.yaml"}
        for path in paths
    ):
        languages.append("actions")
    return languages


def needs_fuzzing(branch: str, paths: list[str] | None) -> bool:
    """Run on dev for source, dependency or harness changes and unknown diffs."""
    if branch != "dev":
        return False
    return paths is None or any(
        path.startswith("sftpwarden/")
        or path in FUZZ_FILES
        or path in {"pyproject.toml", "requirements/runtime.txt", "requirements/watcher.txt"}
        for path in paths
    )


def changes(base: str, head: str) -> list[str] | None:
    """Use the complete diff, including removals, without GitHub's path limits."""
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        return None
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", base, head],
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        result.stdout.rstrip("\0").split("\0")
        if result.returncode == 0 and result.stdout
        else ([] if result.returncode == 0 else None)
    )


def request(repository: str, path: str) -> dict:
    """Read Actions metadata with a scoped token and fail on ambiguous responses."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("An explicit GitHub owner/repository is required.")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    message = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/{path}", headers=headers
    )
    with urllib.request.urlopen(message, timeout=30) as response:  # noqa: S310
        return json.load(response)


def reusable_run(
    repository: str, tree: str, current_run: int, *, dev_push: bool = False, extended: bool = False
) -> dict | None:
    """Trust complete dev push/manual validations, never fork/PR artifacts."""
    for page in range(1, 6):
        runs = request(
            repository,
            f"actions/workflows/release.yml/runs?branch=dev&per_page=100&page={page}",
        )["workflow_runs"]
        for run in runs:
            if (
                run["id"] == current_run
                or run.get("event") not in {"push", "workflow_dispatch"}
                or run.get("head_branch") != "dev"
                or run.get("path") != ".github/workflows/release.yml"
                or run.get("head_repository", {}).get("full_name", "").lower() != repository.lower()
                or (run.get("head_commit") or {}).get("tree_id") != tree
            ):
                continue
            if dev_push and (run["status"] != "completed" or run["conclusion"] != "success"):
                # A new dev run can replace incomplete evidence. Promotion cannot.
                return None
            if run["status"] != "completed":
                return run
            if run["conclusion"] != "success":
                raise RuntimeError(
                    "The matching dev candidate failed or was cancelled; inspect it."
                )
            artifacts = request(repository, f"actions/runs/{run['id']}/artifacts?per_page=100")[
                "artifacts"
            ]
            available = {a["name"] for a in artifacts if not a["expired"]}
            # A docs-only or old workflow run is not proof of full validation.
            if available >= ARTIFACTS:
                if extended and not platform_reports() <= available:
                    return None
                return run
            # Reuse uploads copies without issuing a new full-validation receipt.
            # Only the original successful run can supply that proof.
            copies = ARTIFACTS - {"candidate-validation"}
            names = {a["name"] for a in artifacts if a["name"].startswith("candidate-")}
            if names == copies and available >= copies:
                continue
            return None
        if len(runs) < 100:
            break
    return None


def select_candidate(
    repository: str,
    tree: str,
    current_run: int,
    *,
    discovery_seconds: int = 0,
    wait_seconds: int = 2100,
    extended: bool = False,
) -> dict | None:
    """Wait for an identical in-flight dev candidate instead of testing it twice."""
    start = time.monotonic()
    waiting_for = None
    while True:
        run = reusable_run(repository, tree, current_run, extended=extended)
        if run is None:
            if time.monotonic() - start >= discovery_seconds:
                return None
        elif run["status"] == "completed":
            return run
        elif time.monotonic() - start >= wait_seconds:
            raise RuntimeError(
                "The identical dev candidate is still running; retry promotion later."
            )
        if run and run["id"] != waiting_for:
            waiting_for = run["id"]
            print(f"Waiting for identical dev candidate run {waiting_for}.", flush=True)
        time.sleep(15)


def ordinary_matrix(mode: str, *, extended: bool) -> list[dict[str, str]]:
    """Run coverage once and retain every platform pair for full validation."""
    jobs = []
    for host in ("ubuntu-latest", "macos-latest", "windows-latest"):
        for version in ("3.11", "3.12", "3.13", "3.14"):
            if not extended and host != "ubuntu-latest" and version in {"3.12", "3.13"}:
                continue
            coverage = host == "ubuntu-latest" and version == "3.14"
            if mode != "quick" or coverage:
                jobs.append(
                    {
                        "os": host,
                        "python-version": version,
                        "tox-env": "coverage" if coverage else "py" + version.replace(".", ""),
                    }
                )
    return jobs


def platform_reports() -> set[str]:
    """Require the original twelve unit reports before reusing a release candidate."""
    return {
        f"unit-{job['os']}-py{job['python-version']}"
        for job in ordinary_matrix("full", extended=True)
    }


def plan(event: dict, event_name: str, ref: str, commit: str, run_id: int, repository: str) -> dict:
    """Choose focused checks, full validation, or promotion of byte-identical artifacts."""
    pr = event.get("pull_request", {})
    base = pr.get("base", {}).get("sha", "") if pr else event.get("before", "")
    paths = changes(base, commit)
    branch = pr["base"]["ref"] if pr else ref.removeprefix("refs/heads/")
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    previous = None
    dev_pr = event_name == "pull_request" and pr.get("base", {}).get("ref") == "dev"
    if paths is not None and (event_name == "push" or (pr and "pyproject.toml" in paths)):
        result = subprocess.run(
            ["git", "show", f"{base}:pyproject.toml"], capture_output=True, text=True, check=False
        )
        if result.returncode == 0:
            previous = tomllib.loads(result.stdout)["project"]["version"]
    changed = previous is not None and previous != version
    extended = (
        event_name == "workflow_dispatch"
        or paths is None
        or changed
        or ("pyproject.toml" in paths and previous is None)
    )
    publish = publication_requested(event, event_name, ref, changed)
    check_locks = any(path.startswith("requirements/") for path in paths or ())
    result = {
        "mode": "full",
        "extended": extended,
        "check_locks": str(check_locks).lower(),
        "codeql": json.dumps(codeql_languages(paths)),
        "fuzz": str(needs_fuzzing(branch, paths)).lower(),
        "version": version,
        "changed": str(changed).lower(),
        "publish": str(publish).lower(),
        "tree": git("rev-parse", f"{commit}^{{tree}}"),
        "candidate_commit": commit,
        "source_run_id": str(run_id),
    }
    if event_name in {"push", "pull_request"} and paths is not None and not changed:
        if docs_only(paths):
            result["mode"] = "docs"
            return result
        other = [path for path in paths if not is_workflow(path)]
        if not other:
            result["mode"] = "workflows"
            return result
        if RELEASE_CI_FILES.issuperset(other):
            result["mode"] = "release-ci"
            return result
        if dev_pr:
            # Unknown base versions require a full candidate, just like unknown diffs.
            if "pyproject.toml" not in paths or previous == version:
                result["mode"] = "quick"
            return result
        if set(paths) <= {
            "requirements/ci.txt",
            "requirements/quality.txt",
            "requirements/security.txt",
        }:
            result["mode"] = "tooling"
            return result
    promotion_pr = (
        event_name == "pull_request"
        and pr.get("base", {}).get("ref") == "main"
        and pr.get("head", {}).get("ref") == "dev"
        and pr.get("head", {}).get("repo", {}).get("full_name", "").lower() == repository.lower()
    )
    source = None
    if event_name == "push" and ref == "refs/heads/dev" and paths is not None:
        try:
            source = reusable_run(
                repository, result["tree"], run_id, dev_push=True, extended=extended
            )
        except (OSError, KeyError, json.JSONDecodeError):
            print("Candidate history unavailable. Running full validation.", flush=True)
    elif promotion_pr or (event_name == "push" and ref == "refs/heads/main") or publish:
        source = select_candidate(
            repository,
            result["tree"],
            run_id,
            discovery_seconds=90 if promotion_pr else 0,
            extended=extended,
        )
    if source:
        result.update(
            mode="reuse", candidate_commit=source["head_sha"], source_run_id=str(source["id"])
        )
    return result


def require_results(mode: str, results: dict) -> None:
    """Reject failed/missing required jobs and unexpected skips for each route."""
    required = {
        "full": FULL_JOBS | {"security", "version"},
        "reuse": {"reuse", "security", "version"},
        "docs": {"documentation", "version"},
        "workflows": {"release-checks", "version"},
        "release-ci": {"release-checks", "version"},
        "tooling": {"ordinary", "version"},
        "quick": {"ordinary", "version"},
    }.get(mode)
    if required is None:
        raise ValueError("Unknown CI route.")
    outputs = results.get("version", {}).get("outputs", {})
    if outputs.get("codeql") != "[]":
        required = required | {"codeql"}
    if outputs.get("fuzz") == "true":
        required = required | {"fuzz"}
    failures = [
        name for name in sorted(required) if results.get(name, {}).get("result") != "success"
    ]
    failures.extend(
        name
        for name, item in results.items()
        if name not in required and item.get("result") not in {"success", "skipped"}
    )
    if failures:
        raise RuntimeError("Release is blocked by: " + ", ".join(failures))


def require_publication(results: dict) -> None:
    """Reject a requested release if any publication job failed or was skipped."""
    failures = [
        name
        for name in sorted(PUBLICATION_JOBS)
        if results.get(name, {}).get("result") != "success"
    ]
    if failures:
        raise RuntimeError("Publication is incomplete: " + ", ".join(failures))


def verify_receipt(path: Path, commit: str, tree: str, run_id: str) -> None:
    """Match the downloaded full-validation receipt to the selected source run."""
    if path.is_symlink() or json.loads(path.read_text()) != {
        "format": 1,
        "commit": commit,
        "tree": tree,
        "run_id": run_id,
    }:
        raise ValueError("Candidate validation receipt does not match the selected run.")


def main() -> None:
    """Write workflow outputs or enforce the required route's aggregate check."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["plan", "gate", "verify", "publication-gate"])
    args = parser.parse_args()
    if args.action == "publication-gate":
        require_publication(json.loads(os.environ["RESULTS"]))
        return
    if args.action == "verify":
        verify_receipt(
            Path("candidate-proof/candidate-validation.json"),
            os.environ["CANDIDATE_COMMIT"],
            os.environ["CI_TREE"],
            os.environ["SOURCE_RUN_ID"],
        )
        return
    if args.action == "gate":
        require_results(os.environ["CI_MODE"], json.loads(os.environ["RESULTS"]))
        if os.environ["CI_MODE"] == "full":
            Path("candidate-validation.json").write_text(
                json.dumps(
                    {
                        "format": 1,
                        "commit": os.environ["GITHUB_SHA"],
                        "tree": os.environ["CI_TREE"],
                        "run_id": os.environ["GITHUB_RUN_ID"],
                    }
                )
                + "\n"
            )
        return
    result = plan(
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
        os.environ["GITHUB_EVENT_NAME"],
        os.environ["GITHUB_REF"],
        os.environ["GITHUB_SHA"],
        int(os.environ["GITHUB_RUN_ID"]),
        os.environ["GITHUB_REPOSITORY"],
    )
    extended = result.pop("extended")
    if result["mode"] in {"quick", "full", "tooling"}:
        result["ordinary_matrix"] = json.dumps(ordinary_matrix(result["mode"], extended=extended))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in result.items():
            output.write(f"{key}={value}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
