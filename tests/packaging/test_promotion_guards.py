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
                "sign_release",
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
        assert module.promote("candidate", "versioned") == "sha256:candidate"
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


@pytest.mark.parametrize("state", ["valid", "changed", "bad-readback", "missing"])
def test_latest_cli_pins_the_signed_digest(promotion_tools, monkeypatch, state):
    module = promotion_tools.promote_index
    image = "registry.invalid/runtime"
    signed = "sha256:" + "a" * 64
    other = "sha256:" + "b" * 64
    index = {
        "manifests": [
            {"platform": {"os": "linux", "architecture": arch}, "digest": "sha256:" + arch}
            for arch in ("amd64", "arm64")
        ]
    }
    creates = []

    def run(cmd):
        if "create" in cmd:
            creates.append(cmd)
            return ""
        arch = cmd[-1].rsplit("-", 1)[1]
        if "{{json .Manifest}}" in cmd:
            return json.dumps({"digest": "sha256:" + arch})
        return json.dumps({"architecture": arch, "os": "linux"})

    def read(ref):
        if ref.endswith(":latest"):
            return (other if state == "bad-readback" else signed), index
        return (other if state == "changed" else signed), index

    monkeypatch.setattr(module, "run", run)
    monkeypatch.setattr(module, "remote_manifest", lambda _: None if state == "missing" else index)
    monkeypatch.setattr(module, "manifest_at", read)
    monkeypatch.setattr(sys, "argv", ["promote_index.py", image, VERSION, "--latest", signed])
    if state == "valid":
        module.main()
    else:
        with pytest.raises(RuntimeError):
            module.main()
    if state in {"changed", "missing"}:
        assert not creates
    else:
        assert len(creates) == 1
        assert creates[0][-2:] == [image + ":latest", image + "@" + signed]


@pytest.mark.parametrize(
    ("ref", "event"),
    [
        ("refs/heads/dev", "push"),
        ("refs/heads/main", "pull_request"),
        (f"refs/tags/v{VERSION}", "push"),
    ],
)
def test_non_release_events_never_request_signatures(promotion_tools, monkeypatch, ref, event):
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setattr(sys, "argv", ["sign_release.py", "sign"])
    with pytest.raises(ValueError, match="release commit on main"):
        promotion_tools.sign_release.main()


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


@pytest.fixture
def release_files(tmp_path):
    root = tmp_path / "dist"
    (root / "chart").mkdir(parents=True)
    for name in (
        f"sftpwarden-{VERSION}.tar.gz",
        f"sftpwarden-{VERSION}-py3-none-any.whl",
        f"chart/sftpwarden-{VERSION}.tgz",
        "artifact-manifest.json",
    ):
        (root / name).write_bytes(name.encode())
    return root


@pytest.mark.parametrize("digest", [None, "sha256:different"])
def test_github_asset_missing_or_conflicting_digest_stops_promotion(
    promotion_tools, monkeypatch, release_files, digest
):
    module = promotion_tools.github_candidate

    def request(path):
        if "/git/ref/" in path:
            return {"object": {"type": "commit", "sha": "a" * 40}}
        return {
            "tag_name": f"v{VERSION}",
            "draft": False,
            "prerelease": False,
            "immutable": True,
            "assets": [{"name": "artifact-manifest.json", "state": "uploaded", "digest": digest}],
        }

    monkeypatch.setattr(module, "request", request)
    with pytest.raises(RuntimeError, match="assets differ"):
        module.check(release_files, "owner/repository", VERSION, "a" * 40)


def test_release_bundle_recovery_verifies_all_assets_and_rejects_mismatches(
    promotion_tools, monkeypatch, release_files
):
    module = promotion_tools.github_candidate
    bundle = release_files.parent / module.BUNDLE
    commit = "b" * 40
    repo = "owner/repository"
    original = b"original bundle"
    files = module.release_files(release_files)
    assets = [
        {"name": p.name, "digest": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in files
    ]
    assets.append({"name": bundle.name, "digest": "sha256:" + hashlib.sha256(original).hexdigest()})
    verified = []

    def request(path):
        if "/git/ref/" in path:
            return {"object": {"type": "commit", "sha": commit}}
        return {
            "tag_name": f"v{VERSION}",
            "draft": False,
            "prerelease": False,
            "immutable": True,
            "assets": [dict(asset, state="uploaded") for asset in assets],
        }

    def run(cmd, **kwargs):
        assert kwargs["check"] is True
        if cmd[:3] == ["gh", "release", "download"]:
            assert cmd[3] == f"v{VERSION}"
            Path(cmd[-1]).write_bytes(original)
            return
        assert cmd[:3] == ["gh", "attestation", "verify"]
        assert cmd[cmd.index("--source-digest") + 1] == commit
        assert cmd[cmd.index("--source-ref") + 1] == "refs/heads/main"
        assert cmd[cmd.index("--signer-workflow") + 1] == f"{repo}/.github/workflows/release.yml"
        assert cmd[cmd.index("--bundle") + 1] == str(bundle)
        assert "--deny-self-hosted-runners" in cmd
        verified.append(Path(cmd[3]))

    monkeypatch.setattr(module, "request", request)
    monkeypatch.setattr(module.subprocess, "run", run)
    args = (release_files, repo, VERSION, commit)
    module.check(*args, bundle=bundle, recover=True)
    assert bundle.read_bytes() == original
    module.check(*args, bundle=bundle, complete=True)
    assert set(verified) == set(files)
    bundle.write_bytes(b"replacement")
    with pytest.raises(RuntimeError, match="assets differ"):
        module.check(*args, bundle=bundle)
    assets.pop()
    with pytest.raises(RuntimeError, match="missing candidate"):
        module.check(*args, bundle=bundle, complete=True)
    bundle.unlink()
    with pytest.raises(RuntimeError, match="bundle"):
        module.check(*args, bundle=bundle)


def test_invalid_attestation_blocks_even_a_new_release(promotion_tools, monkeypatch, release_files):
    module = promotion_tools.github_candidate
    bundle = release_files.parent / module.BUNDLE
    bundle.write_bytes(b"invalid")

    def reject(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(module.subprocess, "run", reject)
    monkeypatch.setattr(module, "request", lambda _: None)
    with pytest.raises(subprocess.CalledProcessError):
        module.check(release_files, "owner/repo", VERSION, "b" * 40, bundle=bundle)


@pytest.mark.parametrize(
    "case",
    [
        "new",
        "retry",
        "missing",
        "extra",
        "duplicate",
        "changed",
        "uploading",
        "other-commit",
        "other-id",
        "other-author",
        "ambiguous",
        "prerelease",
        "no-draft",
        "mutable",
        "locked",
    ],
)
def test_only_complete_matching_drafts_can_be_locked(
    promotion_tools, monkeypatch, release_files, case
):
    module = promotion_tools.github_candidate
    bundle = release_files.parent / module.BUNDLE
    original = b"original proof"
    bundle.write_bytes(original)
    commit = "b" * 40
    published = case in {"mutable", "locked"}
    assets = [
        {
            "name": file.name,
            "id": i,
            "digest": "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest(),
            "state": "uploaded",
        }
        for i, file in enumerate([*module.release_files(release_files), bundle], start=1)
    ]
    release = {
        "id": 42,
        "tag_name": f"v{VERSION}",
        "target_commitish": commit,
        "draft": not published,
        "immutable": case == "locked",
        "prerelease": case == "prerelease",
        "author": {"login": "github-actions[bot]"},
        "assets": assets,
    }
    if case == "missing":
        assets.pop()
    elif case == "extra":
        assets.append(dict(assets[0], name="unexpected"))
    elif case == "duplicate":
        assets.append(assets[0])
    elif case == "changed":
        assets[0]["digest"] = "sha256:" + "1" * 64
    elif case == "uploading":
        assets[0]["state"] = "starter"
    elif case == "other-commit":
        release["target_commitish"] = "a" * 40
    elif case == "other-author":
        release["author"]["login"] = "other"

    def request(path):
        if "/git/ref/" in path:
            return {"object": {"type": "commit", "sha": commit}} if published else None
        if "/releases/tags/" in path:
            return release if published else None
        assert "/releases?per_page=" in path
        if case == "no-draft":
            return []
        return [release, release] if case == "ambiguous" else [release]

    writes = []

    def run(cmd, **kwargs):
        assert kwargs["check"]
        if cmd[:3] == ["gh", "attestation", "verify"]:
            assert bundle.read_bytes() == original
        elif cmd[:3] == ["gh", "api", "repos/owner/repo/releases/assets/5"]:
            return SimpleNamespace(stdout=original)
        else:
            writes.append(cmd)

    monkeypatch.setattr(module, "request", request)
    monkeypatch.setattr(module.subprocess, "run", run)
    args = (release_files, "owner/repo", VERSION, commit)
    if case == "retry":
        bundle.write_bytes(b"fresh proof")
        assert not module.check(*args, bundle=bundle, prepare=True)
        assert bundle.read_bytes() == original
    if case in {"new", "retry"}:
        module.check(*args, bundle=bundle, publish_draft=42)
        assert writes == [
            [
                "gh",
                "api",
                "--method",
                "PATCH",
                "repos/owner/repo/releases/42",
                "-F",
                "draft=false",
                "--silent",
            ]
        ]
        return
    if case == "locked":
        assert module.check(*args, bundle=bundle, prepare=True)
        assert module.check(*args, bundle=bundle, complete=True)
    else:
        with pytest.raises(RuntimeError):
            if case == "mutable":
                module.check(*args, bundle=bundle, complete=True)
            else:
                module.check(*args, bundle=bundle, publish_draft=99 if case == "other-id" else 42)
    assert not writes


def test_github_release_retry_only_waits_for_visibility(
    promotion_tools, monkeypatch, release_files
):
    module = promotion_tools.github_candidate
    argv = [
        "github_candidate.py",
        str(release_files),
        "--repository",
        "owner/repo",
        "--version",
        VERSION,
        "--commit",
        "a" * 40,
        "--bundle",
        module.BUNDLE,
    ]
    monkeypatch.setattr(sys, "argv", [*argv, "--complete"])
    delays = []
    monkeypatch.setattr(module.time, "sleep", delays.append)
    results = iter([module.ReleaseNotReady(), True, RuntimeError("digest conflict")])

    def check(*args, **kwargs):
        assert kwargs["complete"]
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(module, "check", check)
    module.main()
    with pytest.raises(RuntimeError, match="digest conflict"):
        module.main()
    assert delays == [3]

    monkeypatch.setattr(sys, "argv", [*argv, "--publish-draft", "42"])
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2


@pytest.mark.parametrize("fault", ["none", "image", "index", "chart", "missing", "drift"])
def test_sign_only_candidate_digests_and_detect_tag_drift(
    promotion_tools, monkeypatch, release_files, fault
):
    module = promotion_tools.sign_release
    monkeypatch.chdir(release_files.parent)
    repo = "owner/SFTPWarden"
    base = "ghcr.io/owner/sftpwarden"
    chart = release_files / f"chart/sftpwarden-{VERSION}.tgz"
    configs, registry = {}, {}

    def sha(text):
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()

    for role, image in (("runtime", base), ("watcher", base + "-watcher")):
        children = []
        for arch in ("amd64", "arm64"):
            tag = f"{image}:{VERSION}-{arch}"
            config = configs[f"{role}_{arch}"] = sha(tag + "-config")
            registry[tag] = (sha(tag), {"config": {"digest": config}})
            children.append({"platform": {"os": "linux", "architecture": arch}, "digest": sha(tag)})
        registry[f"{image}:{VERSION}"] = (sha(image), {"manifests": children})
    layer = {
        "mediaType": "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
        "digest": "sha256:" + module.digest(chart),
    }
    registry[f"ghcr.io/owner/charts/sftpwarden:{VERSION}"] = (
        sha("chart"),
        {"config": {"mediaType": "application/vnd.cncf.helm.config.v1+json"}, "layers": [layer]},
    )
    if fault == "image":
        configs["runtime_amd64"] = sha("other")
    elif fault == "missing":
        del configs["watcher_arm64"]
    elif fault == "index":
        registry[f"{base}:{VERSION}"][1]["manifests"][0]["digest"] = sha("other")
    elif fault == "chart":
        layer["digest"] = sha("other")
    signed = []
    output = release_files.parent / "outputs"
    for key, value in {
        "GITHUB_REPOSITORY": repo,
        "GITHUB_SHA": "b" * 40,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "push",
        "VERSION": VERSION,
        "CONFIGS": json.dumps(configs),
        "GITHUB_OUTPUT": str(output),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(module, "manifest_at", registry.__getitem__)
    monkeypatch.setattr(module, "sign_and_verify", lambda ref, *_: signed.append(ref))
    monkeypatch.setattr(sys, "argv", ["sign_release.py", "sign"])
    if fault not in {"none", "drift"}:
        with pytest.raises(ValueError):
            module.main()
        assert not signed and not output.exists()
        return
    module.main()
    assert len(signed) == 7
    assert set(signed) == {tag.rsplit(":", 1)[0] + "@" + d for tag, (d, _) in registry.items()}
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["runtime"] == sha(base) and values["watcher"] == sha(base + "-watcher")
    monkeypatch.setenv("SIGNED_TARGETS", values["targets"])
    monkeypatch.setattr(sys, "argv", ["sign_release.py", "check"])
    if fault == "drift":
        tag = f"{base}:{VERSION}"
        registry[tag] = (sha("different index"), registry[tag][1])
        with pytest.raises(ValueError, match="changed after signing"):
            module.main()
    else:
        module.main()
    assert len(signed) == 7


@pytest.mark.parametrize("case", ["already-signed", "retry", "failure", "sign-error"])
def test_keyless_verification_is_mandatory(promotion_tools, monkeypatch, case):
    module = promotion_tools.sign_release
    reference = "ghcr.io/owner/image@sha256:" + "a" * 64
    commit = "c" * 40
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd[1])
        assert cmd[-1] == reference
        if cmd[1] == "sign":
            assert cmd == ["cosign", "sign", "--yes", reference] and kwargs["check"]
            if case == "sign-error":
                raise subprocess.CalledProcessError(1, cmd)
        else:
            assert cmd[cmd.index("--certificate-identity") + 1] == (
                "https://github.com/owner/repo/.github/workflows/release.yml@refs/heads/main"
            )
            assert cmd[cmd.index("--certificate-github-workflow-sha") + 1] == commit
            assert (
                cmd[cmd.index("--certificate-oidc-issuer") + 1]
                == "https://token.actions.githubusercontent.com"
            )
        valid = case == "already-signed" or (case == "retry" and len(commands) == 4)
        return SimpleNamespace(returncode=0 if valid else 1)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module.time, "sleep", lambda delay: None)
    if case in {"failure", "sign-error"}:
        with pytest.raises(RuntimeError if case == "failure" else subprocess.CalledProcessError):
            module.sign_and_verify(reference, "owner/repo", commit)
    else:
        module.sign_and_verify(reference, "owner/repo", commit)
    assert commands.count("sign") == int(case != "already-signed")
