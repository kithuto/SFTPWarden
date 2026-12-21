"""Fast-forward dev to the exact release verified on main."""

import os
import subprocess


def api(path: str, query: str, *options: str) -> str:
    """Read one value through the authenticated GitHub CLI."""
    return subprocess.check_output(
        ["gh", "api", path, "--jq", query, *options], text=True, timeout=30
    ).strip()


def main() -> None:
    """Keep independent development work intact, including concurrent pushes."""
    if not os.environ.get("GH_TOKEN"):
        print("::warning::DEV_SYNC_TOKEN is missing from dev-sync. Leaving dev unchanged.")
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    published = os.environ["GITHUB_SHA"]
    if api("user", ".login").casefold() != os.environ["GITHUB_REPOSITORY_OWNER"].casefold():
        raise RuntimeError("DEV_SYNC_TOKEN must belong to the repository owner.")

    base = f"repos/{repo}"
    status = api(f"{base}/compare/dev...{published}", ".status")
    if status == "identical":
        print("dev already points to the published commit.")
        return
    if status in {"behind", "diverged"}:
        print("dev has unpublished commits. Leaving dev unchanged.")
        return
    if status != "ahead":
        raise RuntimeError("Could not verify the ancestry of dev.")
    if api(f"{base}/git/ref/heads/main", ".object.sha") != published:
        print("main has moved since publication. Leaving dev unchanged.")
        return

    # GitHub rechecks ancestry at write time. PATCH cannot create a deleted branch.
    updated = api(
        f"{base}/git/refs/heads/dev",
        ".object.sha",
        "--method",
        "PATCH",
        "-f",
        f"sha={published}",
        "-F",
        "force=false",
    )
    if updated != published:
        raise RuntimeError("GitHub did not confirm the published commit on dev.")
    print(f"Fast-forwarded dev to {published}.")


if __name__ == "__main__":
    main()
