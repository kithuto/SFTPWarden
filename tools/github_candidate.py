"""Refuse conflicting release tags/assets before any candidate promotion."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

BUNDLE = "provenance.sigstore.json"


class ReleaseNotReady(RuntimeError):
    """GitHub has not yet exposed the published release, tag or lock."""


def release_files(root: Path) -> list[Path]:
    """Require one Python wheel, sdist and chart plus the original candidate manifest."""
    files = [root / "artifact-manifest.json"]
    for pattern in ("*.whl", "*.tar.gz", "chart/*.tgz"):
        matches = list(root.glob(pattern))
        if len(matches) != 1:
            raise RuntimeError(f"Expected one release artifact matching {pattern}.")
        files.extend(matches)
    if any(path.is_symlink() or not path.is_file() for path in files):
        raise RuntimeError("Missing or invalid release artifact.")
    return files


def verify_bundle(root: Path, bundle: Path, repository: str, commit: str) -> None:
    """Require a signed GitHub-hosted release workflow attestation for every asset."""
    if bundle.is_symlink() or not bundle.is_file() or bundle.name != BUNDLE:
        raise RuntimeError("Missing or invalid release attestation bundle.")
    for path in release_files(root):
        subprocess.run(
            [
                "gh",
                "attestation",
                "verify",
                str(path),
                "--bundle",
                str(bundle),
                "--repo",
                repository,
                "--signer-workflow",
                f"{repository}/.github/workflows/release.yml",
                "--source-ref",
                "refs/heads/main",
                "--source-digest",
                commit,
                "--deny-self-hosted-runners",
            ],
            check=True,
            timeout=90,
        )


def request(path: str) -> dict | list | None:
    """Use the workflow token privately; only 404 means absent."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    message = urllib.request.Request("https://api.github.com/" + path, headers=headers)
    try:
        with urllib.request.urlopen(message, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(
            "Release provenance lookup failed; absence was not established."
        ) from None


def check_tag(prefix: str, tag: str, commit: str) -> bool:
    """Allow an absent tag for drafts and require an existing tag to match this commit."""
    reference = request(prefix + "/git/ref/tags/" + tag)
    if reference is not None:
        obj = reference["object"]
        for _ in range(8):
            if obj["type"] != "tag":
                break
            annotated = request(prefix + "/git/tags/" + obj["sha"])
            if annotated is None:
                raise RuntimeError("Existing annotated release tag could not be resolved.")
            obj = annotated["object"]
        if obj["type"] != "commit" or obj["sha"] != commit:
            raise RuntimeError("The version tag already names a different commit; stop promotion.")
    return reference is not None


def find_draft(prefix: str, tag: str) -> dict | None:
    """Find unfinished releases omitted by the published-tag endpoint."""
    matches = []
    for page in range(1, 101):
        releases = request(f"{prefix}/releases?per_page=100&page={page}")
        if not isinstance(releases, list):
            raise RuntimeError("Could not check the repository for unfinished releases.")
        matches.extend(item for item in releases if item["tag_name"] == tag)
        if len(matches) > 1:
            raise RuntimeError("Ambiguous releases for this version. Inspect the drafts.")
        if len(releases) < 100:
            return matches[0] if matches else None
    raise RuntimeError("Could not establish a unique release for this version.")


def check_assets(paths: list[Path], assets: list[dict], *, complete: bool) -> None:
    """Verify all uploaded bytes before locking the release and again after publication."""
    expected = {}
    for path in paths:
        with path.open("rb") as stream:
            expected[path.name] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    seen = set()
    for asset in assets:
        name = asset["name"]
        if (
            name in seen
            or name not in expected
            or asset.get("state") != "uploaded"
            or asset.get("digest") != expected[name]
        ):
            raise RuntimeError(
                "Existing release assets differ or lack verified digests; stop promotion."
            )
        seen.add(name)
    if complete and seen != set(expected):
        raise RuntimeError("The release is missing candidate assets; completion was not verified.")


def check(
    root: Path,
    repository: str,
    version: str,
    commit: str,
    *,
    complete: bool = False,
    bundle: Path | None = None,
    recover: bool = False,
    prepare: bool = False,
    publish_draft: int | None = None,
) -> bool:
    """Return whether a matching immutable release was already published."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("An explicit GitHub owner/repository is required.")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("A full candidate commit is required.")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("A stable release version is required.")
    if (complete or prepare or publish_draft is not None) and (recover or bundle is None):
        raise ValueError("Completion requires the verified release bundle.")
    prefix = "repos/" + repository
    tag = quote("v" + version, safe="")
    tagged = check_tag(prefix, tag, commit)
    release = request(prefix + "/releases/tags/" + tag)
    if prepare or publish_draft is not None:
        release = release or find_draft(prefix, tag)
    if release is None:
        if complete or publish_draft is not None:
            raise ReleaseNotReady("The expected release could not be read back.")
        if bundle is not None and not recover:
            verify_bundle(root, bundle, repository, commit)
        return False
    if release["tag_name"] != tag or release["prerelease"]:
        raise RuntimeError("Unexpected release tag or prerelease.")
    draft = release["draft"]
    if draft:
        if (
            not (prepare or publish_draft is not None)
            or release["target_commitish"] != commit
            or release["author"]["login"] != "github-actions[bot]"
            or (publish_draft is not None and release["id"] != publish_draft)
        ):
            raise RuntimeError("Refusing to modify a draft from another release or commit.")
    elif not tagged or release.get("immutable") is not True:
        raise ReleaseNotReady("The published release must have a verified tag and be immutable.")

    paths = release_files(root)
    assets = release["assets"]
    if bundle is not None:
        proof = next((asset for asset in assets if asset["name"] == BUNDLE), None)
        if recover and proof:
            subprocess.run(
                [
                    "gh",
                    "release",
                    "download",
                    tag,
                    "--repo",
                    repository,
                    "--pattern",
                    BUNDLE,
                    "--output",
                    str(bundle),
                ],
                check=True,
                timeout=90,
            )
        if prepare and draft and proof:
            # The read-only preflight may not see a draft. Reuse its original signed proof.
            response = subprocess.run(
                [
                    "gh",
                    "api",
                    f"{prefix}/releases/assets/{int(proof['id'])}",
                    "-H",
                    "Accept: application/octet-stream",
                ],
                check=True,
                timeout=90,
                stdout=subprocess.PIPE,
            )
            bundle.write_bytes(response.stdout)
        if not recover:
            verify_bundle(root, bundle, repository, commit)
        if not bundle.is_file():
            raise RuntimeError("The release is missing its original attestation.")
        paths.append(bundle)
    check_assets(paths, assets, complete=not draft or publish_draft is not None)
    if draft and publish_draft is not None:
        subprocess.run(
            [
                "gh",
                "api",
                "--method",
                "PATCH",
                f"{prefix}/releases/{publish_draft}",
                "-F",
                "draft=false",
                "--silent",
            ],
            check=True,
            timeout=90,
        )
    return not draft


def main() -> None:
    """Check provenance or publish one fully verified draft by its numeric ID."""
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--complete", action="store_true")
    mode.add_argument("--recover", action="store_true")
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--publish-draft", type=int)
    args = parser.parse_args()
    if args.publish_draft is not None and (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch"}
        or os.environ.get("GITHUB_REPOSITORY") != args.repository
        or os.environ.get("GITHUB_SHA") != args.commit
    ):
        parser.error("Draft publication requires the current main workflow commit.")
    release_files(args.root)
    for attempt in range(6 if args.complete else 1):
        try:
            published = check(
                args.root,
                args.repository,
                args.version,
                args.commit,
                complete=args.complete,
                bundle=args.bundle,
                recover=args.recover,
                prepare=args.prepare,
                publish_draft=args.publish_draft,
            )
            break
        except ReleaseNotReady:
            if not args.complete or attempt == 5:
                raise
            time.sleep(3)
    if args.prepare:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print(f"published={str(published).lower()}", file=output)


if __name__ == "__main__":
    main()
