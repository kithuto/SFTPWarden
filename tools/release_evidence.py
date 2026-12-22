"""Join independent native results before accepting a candidate run."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from collections import Counter
from pathlib import Path

SUITE = Path(__file__).resolve().parents[1] / "tests/release_validation"
ARCHES = ("amd64", "arm64")
LEGACY = {
    "test_real_docker_watcher_replacement_and_current_noop",
    "test_incompatible_upgrade_requires_consent_then_deploys_all_contexts",
}


def cluster_profile(test: str) -> str:
    """Pair each Helm case with its manifest counterpart on the other runner."""
    if "[130-" in test:
        return "upgrade"
    # The two doctor cases exercise different identity sources, independent of Helm.
    return "a" if "helm" in test or test.endswith("[custom-secret]") else "b"


def matrix() -> dict[str, list[str]]:
    """Expand the reviewed node IDs with the narrow 1.3.0 image exception."""
    groups = json.loads((SUITE / "inventory.json").read_text())
    jobs: dict[str, list[str]] = {}
    owners: set[str] = set()
    for group, files in groups.items():
        for file, tests in files.items():
            for test in tests:
                node = f"tests/release_validation/{file}::{test}"
                if node in owners:
                    raise ValueError(f"Duplicate assignment: {node}")
                owners.add(node)
                legacy = test in LEGACY or "[130-" in test
                for arch in ("amd64",) if group == "contracts" or legacy else ARCHES:
                    profile = cluster_profile(test) if group == "cluster" else "current"
                    jobs.setdefault(f"{group}-{arch}-{profile}", []).append(node)
    return jobs


def check_nodes(expected: list[str], actual: list[str]) -> None:
    """Compare exact identities including parameters and multiplicity."""
    missing = Counter(expected) - Counter(actual)
    extra = Counter(actual) - Counter(expected)
    if not expected or missing or extra:
        raise ValueError(
            f"Release inventory mismatch. Missing {list(missing)}, extra {list(extra)}"
        )


def identity() -> dict[str, str]:
    """Bind all results to the same commit, workflow run and attempt."""
    return {
        name: os.environ[name] for name in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
    }


def record(group: str, nodes: list[str], report: Path) -> None:
    """Emit a small receipt only after pytest and all teardown checks succeed."""
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    job = f"{group}-{arch}-{os.environ['SFTPWARDEN_GATE_PROFILE']}"
    check_nodes(matrix()[job], nodes)
    (wheel,) = Path("dist").glob("sftpwarden-*.whl")
    images = {}
    for kind in ("runtime", "watcher"):
        tag = os.environ.get(f"SFTPWARDEN_RELEASE_{kind.upper()}_IMAGE")
        if tag:
            images[kind] = subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}}", tag], text=True, timeout=30
            ).strip()
    if not report.stat().st_size:
        raise ValueError("Missing JUnit evidence.")
    data = dict(
        identity=identity(),
        job=job,
        nodes=nodes,
        wheel=hashlib.sha256(wheel.read_bytes()).hexdigest(),
        images=images,
        junit=hashlib.sha256(report.read_bytes()).hexdigest(),
    )
    Path(f"receipt-{job}.json").write_text(json.dumps(data, sort_keys=True))


def verify(directory: Path) -> None:
    """Reject missing executions, stale retries or inconsistent artifact identities."""
    expected = matrix()
    packages = set()
    images: dict[tuple[str, str], set[str]] = {}
    for path in directory.rglob("receipt-*.json"):
        receipt = json.loads(path.read_text())
        job = receipt["job"]
        if job not in expected or receipt["identity"] != identity():
            raise ValueError(f"Unexpected, duplicate or stale job: {job}")
        check_nodes(expected.pop(job), receipt["nodes"])
        group, arch, _ = job.split("-")
        packages.add(receipt["wheel"])
        if not all(re.fullmatch("[a-f0-9]{64}", receipt[key]) for key in ("wheel", "junit")):
            raise ValueError("Missing artifact digest.")
        reports = list(path.parent.glob("*.xml"))
        if (
            len(reports) != 1
            or not reports[0].stat().st_size
            or hashlib.sha256(reports[0].read_bytes()).hexdigest() != receipt["junit"]
        ):
            raise ValueError(f"Missing or mismatched JUnit report for {job}.")
        if group != "contracts":
            for kind in ("runtime",) if group == "cluster" else ("runtime", "watcher"):
                value = receipt["images"][kind]
                if not re.fullmatch("sha256:[a-f0-9]{64}", value):
                    raise ValueError("Invalid image ID.")
                images.setdefault((arch, kind), set()).add(value)
    if expected or len(packages) != 1 or any(len(ids) != 1 for ids in images.values()):
        raise ValueError(f"Missing jobs or inconsistent artifact digests: {sorted(expected)}")


if __name__ == "__main__":
    verify(Path("candidate-evidence"))
