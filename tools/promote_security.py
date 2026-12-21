"""Promote a single explicitly requested patch after both trusted Actions runs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from security_release import next_patch


def git(*args: str) -> str:
    """Read commit data without executing files from the candidate."""
    return subprocess.check_output(["git", *args], text=True).strip()


def eligible(run: dict, repo: str, main: str) -> str | None:
    """Accept only a single patch based on the exact production tree."""
    sha = run["head_sha"]
    if (
        run.get("path") != ".github/workflows/release.yml"
        or run.get("event") not in {"push", "pull_request"}
        or run.get("conclusion") != "success"
        or run.get("head_branch") != "dev"
        or run.get("head_repository", {}).get("full_name") != repo
        or not re.fullmatch(r"[a-f0-9]{40}", sha)
        or git("rev-parse", "refs/remotes/origin/dev") != sha
        or git("rev-parse", "refs/remotes/origin/main") != main
    ):
        return None
    subject = git("show", "-s", "--format=%s", sha)
    if not re.fullmatch(r"security: release [0-9]+\.[0-9]+\.[0-9]+( \(#[0-9]+\))?", subject):
        return None
    current = tomllib.loads(git("show", f"{main}:pyproject.toml"))["project"]["version"]
    version = next_patch(current)
    if (
        subject.split()[2] != version
        or tomllib.loads(git("show", f"{sha}:pyproject.toml"))["project"]["version"] != version
        or git("rev-parse", f"{sha}^1^{{tree}}") != git("rev-parse", f"{main}^{{tree}}")
        or not re.search(
            rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\n\n### Security$",
            git("show", f"{sha}:CHANGELOG.md"),
            re.MULTILINE,
        )
    ):
        raise ValueError("Check patch metadata or unrelated dev changes before promotion.")
    return version


def api(endpoint: str, method: str = "GET", **fields: str) -> dict | list:
    """Call GitHub with the repository-scoped promotion token from the environment."""
    command = [
        "gh",
        "api",
        "--method",
        method,
        f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}",
    ]
    for key, value in fields.items():
        command.extend(["-f", f"{key}={value}"])
    return json.loads(subprocess.check_output(command, text=True, timeout=30))


def promote(run: dict, repo: str, main: str, version: str) -> None:
    """Open on dev success and merge only after the matching PR succeeds."""
    sha = run["head_sha"]
    title = f"Security patch {version}"
    if api("branches/dev")["commit"]["sha"] != sha or api("branches/main")["commit"]["sha"] != main:
        raise RuntimeError("Branch moved since validation.")
    if run["event"] == "push":
        head = repo.split("/")[0] + ":dev"
        if api("pulls", state="open", base="main", head=head):
            print("A dev promotion PR already exists. Leaving it unchanged.")
            return
        body = (
            f"Promote security patch {version} to PyPI, Docker and Helm. "
            f"Existing servers require explicit deployment.\n\n"
            f"Validated dev run: https://github.com/{repo}/actions/runs/{run['id']}\n"
            f"Candidate: {sha}"
        )
        api("pulls", "POST", title=title, body=body, head="dev", base="main")
        return
    matches = [
        pr
        for pr in run["pull_requests"]
        if pr["base"]["ref"] == "main"
        and pr["base"]["sha"] == main
        and pr["head"]["ref"] == "dev"
        and pr["head"]["sha"] == sha
    ]
    if len(matches) != 1:
        raise RuntimeError("No unique PR validation for the current dev and main commits.")
    endpoint = f"pulls/{matches[0]['number']}"
    pr = api(endpoint)
    proof = re.search(
        rf"Validated dev run: https://github.com/{re.escape(repo)}/actions/runs/(\d+)\n"
        rf"Candidate: {sha}$",
        (pr.get("body") or "").replace("\r\n", "\n"),
    )
    if pr["title"] != title or not proof:
        print("Leaving manual PR unchanged.")
        return
    if (
        pr["state"] != "open"
        or pr["draft"]
        or pr["mergeable_state"] != "clean"
        or pr["head"]["repo"]["full_name"] != repo
        or pr["head"]["ref"] != "dev"
        or pr["head"]["sha"] != sha
        or pr["base"]["ref"] != "main"
        or pr["base"]["sha"] != main
    ):
        raise RuntimeError("Promotion PR changed or is blocked. Inspect the required reviews.")
    source = api(f"actions/runs/{proof[1]}")
    if (
        source["event"] != "push"
        or source["head_sha"] != sha
        or eligible(source, repo, main) != version
    ):
        raise RuntimeError("Successful dev validation could not be verified.")
    merge_tree = api(f"git/commits/{pr['merge_commit_sha']}")["tree"]["sha"]
    if merge_tree != git("rev-parse", f"{sha}^{{tree}}"):
        raise RuntimeError("Proposed merge differs from the tested tree.")
    # Keep dev in main's ancestry so consecutive patches can update the same version fields.
    if not api(endpoint + "/merge", "PUT", sha=sha, merge_method="merge").get("merged"):
        raise RuntimeError("GitHub did not merge the security patch.")


def main() -> None:
    """Keep the write credential out of the eligibility step."""
    run = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"]
    repo, base = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    version = eligible(run, repo, base)
    if not version:
        return
    if sys.argv[1] == "check":
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write("eligible=true\n")
    elif sys.argv[1] == "promote":
        if not os.environ.get("GH_TOKEN"):
            raise RuntimeError("Configure SECURITY_PROMOTION_TOKEN before automatic promotion.")
        promote(run, repo, base, version)


if __name__ == "__main__":
    main()
