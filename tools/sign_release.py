"""Bind release signatures to the verified GHCR manifests, never to mutable tags."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from promote_chart import digest
from promote_index import identities, manifest_at

ARCHES = ("amd64", "arm64")
ISSUER = "https://token.actions.githubusercontent.com"


def release_targets(
    repository: str, version: str, configs: dict[str, str], chart: Path
) -> dict[str, str]:
    """Validate all seven subjects before requesting any signatures."""
    base = "ghcr.io/" + repository.lower()
    targets = {}
    for role, image in (("runtime", base), ("watcher", base + "-watcher")):
        children = {}
        for arch in ARCHES:
            tag = f"{image}:{version}-{arch}"
            expected = configs.get(f"{role}_{arch}", "")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected):
                raise ValueError(f"Missing or invalid candidate identity for {role}/{arch}.")
            child, manifest = manifest_at(tag)
            if manifest.get("config", {}).get("digest") != expected:
                raise ValueError(f"Published {role}/{arch} no longer matches the candidate.")
            targets[tag] = children[arch] = child
        tag = f"{image}:{version}"
        index, document = manifest_at(tag)
        if identities(document) != children or len(set(children.values())) != len(ARCHES):
            raise ValueError(f"The {role} index does not match the verified images.")
        targets[tag] = index

    tag = f"{base.rsplit('/', 1)[0]}/charts/sftpwarden:{version}"
    chart_digest, document = manifest_at(tag)
    layers = document.get("layers", [])
    if (
        document.get("config", {}).get("mediaType") != "application/vnd.cncf.helm.config.v1+json"
        or len(layers) != 1
        or layers[0].get("mediaType") != "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
        or layers[0].get("digest") != "sha256:" + digest(chart)
    ):
        raise ValueError("The published Helm chart differs from the verified archive.")
    targets[tag] = chart_digest
    return targets


def sign_and_verify(reference: str, repository: str, commit: str) -> None:
    """Reuse a valid keyless signature on retry and require a verified readback."""
    identity = f"https://github.com/{repository}/.github/workflows/release.yml@refs/heads/main"
    verify = [
        "cosign",
        "verify",
        "--certificate-identity",
        identity,
        "--certificate-oidc-issuer",
        ISSUER,
        "--certificate-github-workflow-sha",
        commit,
        reference,
    ]
    if subprocess.run(verify, capture_output=True, timeout=90, check=False).returncode == 0:
        return
    subprocess.run(["cosign", "sign", "--yes", reference], timeout=180, check=True)
    for delay in (0, 3, 10):
        if delay:
            time.sleep(delay)
        if (
            subprocess.run(verify, stdout=subprocess.DEVNULL, timeout=90, check=False).returncode
            == 0
        ):
            return
    raise RuntimeError(f"Could not verify the published signature for {reference}.")


def main() -> None:
    """Sign in the protected publishing job or recheck all tags before completion."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("sign", "check"))
    args = parser.parse_args()
    repository, commit = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    if (
        os.environ["GITHUB_REF"] != "refs/heads/main"
        or os.environ["GITHUB_EVENT_NAME"] not in {"push", "workflow_dispatch"}
        or not re.fullmatch(r"[a-f0-9]{40}", commit)
    ):
        raise ValueError("Signing requires a release commit on main.")
    version = os.environ["VERSION"]
    targets = release_targets(
        repository,
        version,
        json.loads(os.environ["CONFIGS"]),
        Path(f"dist/chart/sftpwarden-{version}.tgz"),
    )
    if args.action == "check":
        if targets != json.loads(os.environ["SIGNED_TARGETS"]):
            raise ValueError("Registry tags changed after signing.")
        return
    for tag, sha in targets.items():
        sign_and_verify(f"{tag.rsplit(':', 1)[0]}@{sha}", repository, commit)
    base = "ghcr.io/" + repository.lower()
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("targets=" + json.dumps(targets), file=output)
        print("runtime=" + targets[f"{base}:{version}"], file=output)
        print("watcher=" + targets[f"{base}-watcher:{version}"], file=output)


if __name__ == "__main__":
    main()
