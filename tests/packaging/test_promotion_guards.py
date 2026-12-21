"""Conflicting or unverified publications must never be treated as missing artifacts."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from sftpwarden import __version__ as VERSION


@pytest.fixture
def promotion_tools(monkeypatch):
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    return SimpleNamespace(
        **{
            name: importlib.import_module(name)
            for name in (
                "promote_image",
                "promote_index",
                "promote_chart",
                "pypi_candidate",
                "github_candidate",
            )
        }
    )


@pytest.mark.parametrize(
    "diagnostic",
    [
        "unauthorized: manifest unknown",
        "denied: not found",
        "forbidden",
        "DNS host not found",
        "connection refused",
        f"ERROR: registry.invalid/another:{VERSION}: not found",
        f"ERROR: registry.invalid/test:{VERSION}: not found\nunauthorized",
    ],
)
def test_registry_failure_is_not_absence(promotion_tools, monkeypatch, diagnostic):
    module = promotion_tools.promote_image
    monkeypatch.setattr(
        module.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", diagnostic)
    )
    with pytest.raises(RuntimeError, match="absence was not established"):
        module.remote_manifest(f"registry.invalid/test:{VERSION}")


@pytest.mark.parametrize("kind", ["image", "chart"])
@pytest.mark.parametrize("missing", [True, False])
def test_real_registry_not_found_diagnostics(promotion_tools, monkeypatch, tmp_path, kind, missing):
    reference = f"ghcr.io/kithuto/sftpwarden:{VERSION}"
    diagnostic = (
        f"ERROR: {reference}: not found\n"
        if kind == "image"
        else f'Error: failed to perform "FetchReference" on source: {reference}: not found\n'
    )
    if not missing:
        diagnostic = "failed to authorize: " + diagnostic
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", diagnostic)
    )

    def inspect():
        if kind == "image":
            return promotion_tools.promote_image.remote_manifest(reference)
        return promotion_tools.promote_chart.pull(
            "oci://ghcr.io/kithuto/sftpwarden", VERSION, tmp_path
        )

    if missing:
        assert inspect() is None
    else:
        with pytest.raises(RuntimeError, match="absence was not established"):
            inspect()


@pytest.mark.parametrize("existing", ["same", "different", "missing", "bad-readback"])
def test_versioned_image_conflicts_and_partial_publication(promotion_tools, monkeypatch, existing):
    module = promotion_tools.promote_image
    commands = []

    def run(command):
        commands.append(command)
        return (
            json.dumps({"Id": "sha256:candidate"}) if command[1:3] == ["image", "inspect"] else ""
        )

    manifests = {
        "same": [{"config": {"digest": "sha256:candidate"}}],
        "different": [{"config": {"digest": "sha256:other"}}],
        "missing": [None, {"config": {"digest": "sha256:candidate"}}],
        "bad-readback": [None, {"config": {"digest": "sha256:other"}}],
    }[existing]
    monkeypatch.setattr(module, "run", run)
    monkeypatch.setattr(module, "remote_manifest", lambda ref: manifests.pop(0))
    if existing in {"different", "bad-readback"}:
        with pytest.raises(RuntimeError):
            module.promote("candidate", "versioned")
    else:
        module.promote("candidate", "versioned")
    assert any(command[1] == "push" for command in commands) == (
        existing in {"missing", "bad-readback"}
    )


@pytest.mark.parametrize("containerd", [False, True])
def test_config_identity_supports_both_docker_stores_and_removes_archive(
    promotion_tools, monkeypatch, containerd
):
    config = b'{"architecture":"arm64","os":"linux"}'
    expected = "sha256:" + hashlib.sha256(config).hexdigest()
    archives = []

    def run(command):
        if command[2] == "inspect":
            return json.dumps(
                {"Id": "sha256:manifest", "Descriptor": {"digest": "sha256:manifest"}}
                if containerd
                else {"Id": expected}
            )
        assert containerd and command[2] == "save"
        archive = Path(command[command.index("--output") + 1])
        archives.append(archive)
        with tarfile.open(archive, "w") as saved:
            for name, data in (
                ("manifest.json", b'[{"Config":"config.json"}]'),
                ("config.json", config),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                saved.addfile(member, io.BytesIO(data))
        return ""

    monkeypatch.setattr(promotion_tools.promote_image, "run", run)
    assert promotion_tools.promote_image.local_config_digest("candidate") == expected
    assert len(archives) == int(containerd)
    assert all(not archive.parent.exists() for archive in archives)


@pytest.mark.parametrize(
    "platforms", [["amd64", "amd64"], ["amd64", "riscv64"], ["windows", "arm64"]]
)
def test_index_refuses_unverified_platforms(promotion_tools, platforms):
    document = {
        "manifests": [
            {"digest": "sha256:" + arch, "platform": {"os": "linux", "architecture": arch}}
            for arch in platforms
        ]
    }
    with pytest.raises(RuntimeError, match="platform"):
        promotion_tools.promote_index.identities(document)


def test_index_checks_child_platform_before_publishing(promotion_tools, monkeypatch):
    module = promotion_tools.promote_index
    commands = []

    def run(command):
        commands.append(command)
        if "{{json .Manifest}}" in command:
            return json.dumps({"digest": "sha256:" + command[-1].rsplit("-", 1)[1]})
        return json.dumps({"architecture": "amd64", "os": "linux"})

    monkeypatch.setattr(module, "run", run)
    with pytest.raises(RuntimeError, match="native platform"):
        module.publish("registry.invalid/test", VERSION)
    assert not any("create" in command for command in commands)


def test_pypi_partial_publication_only_stages_missing_exact_bytes(
    promotion_tools, monkeypatch, tmp_path
):
    module = promotion_tools.pypi_candidate
    wheel = tmp_path / f"sftpwarden-{VERSION}-py3-none-any.whl"
    source = tmp_path / f"sftpwarden-{VERSION}.tar.gz"
    wheel.write_bytes(b"wheel")
    source.write_bytes(b"sdist")
    published = {wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest()}
    monkeypatch.setattr(module, "published_files", lambda version: published)
    stage = tmp_path / "missing"
    assert module.check(tmp_path, VERSION, output=stage) == 1
    assert [p.name for p in stage.iterdir()] == [source.name]
    with pytest.raises(module.PublicationPending):
        module.check(tmp_path, VERSION)
    published[source.name] = hashlib.sha256(source.read_bytes()).hexdigest()
    assert module.check(tmp_path, VERSION) == 0
    published[wheel.name] = "changed"
    with pytest.raises(ValueError, match="differs"):
        module.check(tmp_path, VERSION, output=tmp_path / "never-created")
    assert not (tmp_path / "never-created").exists()


@pytest.mark.parametrize(
    ("outcome", "expected_error", "expected_waits"),
    [
        ("delayed", None, [5]),
        ("absent", "not visible", [5, 2]),
        ("conflict", "differs", []),
        ("failed", "download failed", []),
    ],
)
def test_published_smoke_waits_only_for_missing_wheel(
    promotion_tools, monkeypatch, tmp_path, outcome, expected_error, expected_waits
):
    module = promotion_tools.pypi_candidate
    wheel = tmp_path / f"sftpwarden-{VERSION}-py3-none-any.whl"
    wheel.write_bytes(b"candidate")
    (tmp_path / f"sftpwarden-{VERSION}.tar.gz").write_bytes(b"sdist")
    published = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    monkeypatch.setattr(module, "published_files", lambda version: published)
    waits, downloads, installs = [], [], []
    clock = SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append)
    monkeypatch.setattr(module, "time", clock)

    def run(command, **kwargs):
        assert "--no-cache-dir" in command
        if "install" in command:
            assert "--no-index" in command and "--no-deps" in command
            path = Path(command[-1])
            assert path == downloads[-1] and path != wheel
            assert path.read_bytes() == wheel.read_bytes()
            installs.append(path)
            return subprocess.CompletedProcess(command, 0)
        assert "download" in command and "--no-deps" in command
        assert command[command.index("--index-url") + 1] == "https://pypi.org/simple"
        assert command[-1] == f"sftpwarden=={VERSION}"
        path = Path(command[command.index("--dest") + 1]) / wheel.name
        downloads.append(path)
        if outcome == "failed":
            return subprocess.CompletedProcess(command, 1, "", "ERROR: disk full")
        if outcome == "absent" or (outcome == "delayed" and len(downloads) == 1):
            message = f"ERROR: No matching distribution found for sftpwarden=={VERSION}\n"
            return subprocess.CompletedProcess(command, 1, "", message)
        path.write_bytes(b"other" if outcome == "conflict" else wheel.read_bytes())
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module.subprocess, "run", run)
    args = ["tool", str(tmp_path), "--version", VERSION, "--smoke-install", "--wait-seconds", "7"]
    monkeypatch.setattr(sys, "argv", args)
    if expected_error:
        with pytest.raises((ValueError, RuntimeError), match=expected_error):
            module.main()
        assert not installs
    else:
        module.main()
        assert installs == [downloads[-1]]
    assert waits == expected_waits
    assert len(downloads) == len(waits) + 1
    assert all(not path.parent.exists() for path in downloads)


def test_chart_conflict_never_pushes(promotion_tools, monkeypatch, tmp_path):
    module = promotion_tools.promote_chart
    candidate, published = tmp_path / "candidate.tgz", tmp_path / "published.tgz"
    candidate.write_bytes(b"candidate")
    published.write_bytes(b"different")
    monkeypatch.setattr(module, "pull", lambda *a: published)
    monkeypatch.setattr(
        module.subprocess, "run", lambda *a, **k: pytest.fail("pushed conflicting chart")
    )
    with pytest.raises(RuntimeError, match="different bytes"):
        module.promote(candidate, "oci://registry.invalid/charts", VERSION)
    published.write_bytes(candidate.read_bytes())
    module.promote(candidate, "oci://registry.invalid/charts", VERSION)


def test_github_tag_conflict_refuses_release_reuse(promotion_tools, monkeypatch, tmp_path):
    module = promotion_tools.github_candidate
    monkeypatch.setattr(
        module, "request", lambda path: {"object": {"type": "commit", "sha": "b" * 40}}
    )
    with pytest.raises(RuntimeError, match="different commit"):
        module.check(tmp_path, "owner/repository", VERSION, "a" * 40)


@pytest.mark.parametrize("digest", [None, "sha256:different"])
def test_github_asset_missing_or_conflicting_digest_stops_promotion(
    promotion_tools, monkeypatch, tmp_path, digest
):
    module = promotion_tools.github_candidate
    (tmp_path / "artifact-manifest.json").write_text("{}")

    def request(path):
        if "/git/ref/" in path:
            return {"object": {"type": "commit", "sha": "a" * 40}}
        return {"assets": [{"name": "artifact-manifest.json", "digest": digest}]}

    monkeypatch.setattr(module, "request", request)
    with pytest.raises(RuntimeError, match="assets differ"):
        module.check(tmp_path, "owner/repository", VERSION, "a" * 40)
