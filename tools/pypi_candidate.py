"""Stage missing distributions and verify published PyPI artifacts through JSON and pip."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


class PublicationPending(ValueError):
    """Expected files are not visible yet; conflicting files are never retryable."""


def published_files(version: str) -> dict[str, str]:
    """Accept only an explicit 404 as an absent release."""
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/sftpwarden/{version}/json", timeout=30
        ) as response:  # noqa: S310
            document = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {}
        raise
    return {item["filename"]: item["digests"]["sha256"] for item in document["urls"]}


def digest(path: Path) -> str:
    """Hash the complete distribution."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def smoke_install(candidate: Path, version: str) -> None:
    """Resolve through the runner's pip index and install only the verified download."""
    pip = [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check"]
    options = ["--no-cache-dir", "--index-url", "https://pypi.org/simple"]
    requirement = f"sftpwarden=={version}"
    with tempfile.TemporaryDirectory(prefix="sftpwarden-pypi-") as directory:
        result = subprocess.run(
            [
                *pip,
                "download",
                *options,
                "--no-deps",
                "--only-binary=:all:",
                "--dest",
                directory,
                requirement,
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if result.returncode:
            # PyPI's release JSON can precede the Simple index seen by this runner.
            unavailable = f"ERROR: No matching distribution found for {requirement}"
            if unavailable in result.stderr.splitlines():
                raise PublicationPending(f"{requirement} is not visible to pip yet.")
            raise RuntimeError(f"PyPI download failed for {requirement}.")
        wheel = Path(directory) / candidate.name
        if not wheel.is_file() or digest(wheel) != digest(candidate):
            raise ValueError("Downloaded PyPI wheel differs from the verified candidate.")
        subprocess.run(
            [*pip, "install", "--no-cache-dir", "--no-index", "--no-deps", str(wheel)],
            timeout=180,
            check=True,
        )


def check(root: Path, version: str, *, output: Path | None = None) -> int:
    """Refuse conflicting published bytes and optionally copy distributions still missing."""
    published = published_files(version)
    wheels, sources = list(root.glob("*.whl")), list(root.glob("*.tar.gz"))
    files = wheels + sources
    if len(wheels) != 1 or len(sources) != 1:
        raise ValueError("Candidate requires exactly one wheel and one source distribution.")
    if set(published) - {path.name for path in files}:
        raise ValueError("Published version contains unexpected distributions; stop promotion.")
    missing = []
    for path in files:
        actual = published.get(path.name)
        if actual is not None and actual != digest(path):
            raise ValueError("Published PyPI artifact differs from the candidate; stop promotion.")
        if actual is None:
            missing.append(path)
    if output is None and missing:
        raise PublicationPending("Candidate distributions are not all published yet.")
    if output is not None:
        output.mkdir(exist_ok=False)
        for path in missing:
            shutil.copyfile(path, output / path.name)
    return len(missing)


def main() -> None:
    """Stage before publication or verify the complete published version afterward."""
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--version", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stage", type=Path)
    mode.add_argument("--smoke-install", action="store_true")
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.wait_seconds <= 300 or args.stage and args.wait_seconds:
        parser.error("Wait must be between 0 and 300 seconds and cannot accompany staging.")
    deadline = time.monotonic() + args.wait_seconds
    while True:
        try:
            missing = check(args.root, args.version, output=args.stage)
            if args.smoke_install:
                smoke_install(next(args.root.glob("*.whl")), args.version)
            break
        except PublicationPending as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            print(f"{error} Retrying for up to {remaining:.0f}s.", flush=True)
            time.sleep(min(5, remaining))
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            stream.write(f"missing={missing}\n")


if __name__ == "__main__":
    main()
