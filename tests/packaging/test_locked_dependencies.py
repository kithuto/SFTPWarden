"""Verify the supply chain boundary without contacting a package registry."""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

from sftpwarden import __version__ as VERSION


def test_workflow_downloads_require_hashes_and_local_installs_are_offline():
    for path in Path(".github/workflows").iterdir():
        if path.suffix not in {".yml", ".yaml"}:
            continue
        for job in yaml.safe_load(path.read_text())["jobs"].values():
            for step in job.get("steps", []):
                for line in step.get("run", "").replace("\\\n", " ").splitlines():
                    if re.search(r"\bpip (install|download)\b", line):
                        locked = "--require-hashes" in line and "--only-binary=:all:" in line
                        local = "--no-index" in line and "--no-deps" in line
                        assert locked or local, (path, line)
                        if local:
                            assert ".whl" in line or "--no-build-isolation" in line


@pytest.mark.parametrize("image", ["runtime", "watcher"])
def test_image_dependency_boundary(image):
    text = Path(f"docker/{image}/Dockerfile").read_text().replace("\\\n", " ")
    assert f"requirements/{image}.txt" in text
    assert "--require-hashes" in text
    for line in text.splitlines():
        if "pip install" in line:
            assert "--require-hashes" in line or "--no-index --no-deps" in line
    assert "pip check" in text
    if image == "runtime":
        assert "--no-binary=pymongo" in text and "--no-build-isolation" in text
        assert "requirements/mongo-build.txt" in text


def test_lock_entries_pin_every_artifact():
    locks = Path("requirements")
    profiles = {path.stem for path in locks.glob("*.txt")}
    assert profiles >= {
        "backend",
        "build",
        "checks",
        "ci",
        "docs",
        "fuzz",
        "lock",
        "mongo-build",
        "quality",
        "runtime",
        "security",
        "test",
        "watcher",
    }
    for path in locks.glob("*.txt"):
        entries = path.read_text().replace("\\\n", " ").splitlines()
        assert entries
        for line in entries:
            assert re.fullmatch(
                r"[\w.-]+==[\w.+-]+(?: ; [^\\]+?)?(?:\s+--hash=sha256:[0-9a-f]{64})+",
                line,
            ), (path, line[:80])
    watcher = (locks / "watcher.txt").read_text()
    runtime = (locks / "runtime.txt").read_text()
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    for requirement in project["dependencies"]:
        name = re.split(r"[\[<>=!~; ]", requirement, maxsplit=1)[0].lower()
        assert f"{name}==" in watcher and f"{name}==" in runtime
    for package in ("pymongo", "psycopg-binary", "pymysql"):
        assert f"{package}==" in runtime
        assert f"{package}==" not in watcher


def test_release_tools_use_fixed_docutils_without_raising_the_cli_minimum():
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    assert "3.11" in SpecifierSet(project["requires-python"])
    assert not {"sphinx", "docutils", "twine"} & {
        Requirement(dep).name for dep in project["dependencies"]
    }
    for profile in ("docs", "build"):
        text = Path(f"requirements/{profile}.txt").read_text()
        pins = re.findall(r"^docutils==([\d.]+)", text, re.M)
        assert pins and all(Version(pin) >= Version("0.23.1") for pin in pins)


def test_lock_check_reports_all_conflicts_without_rewriting(tmp_path, monkeypatch):
    from tools import lock_requirements as locks

    monkeypatch.setattr(locks, "LOCKS", tmp_path)
    profiles = {"runtime": ["typer"], "docs": ["sphinx"], "build": ["twine"]}
    monkeypatch.setattr(locks, "profiles", lambda: profiles)
    monkeypatch.setattr(sys, "argv", ["lock_requirements.py", "--check"])
    docs = tmp_path / "docs.txt"
    docs.write_text("stale\n")
    (tmp_path / "runtime.txt").write_text("consistent\n")
    build = tmp_path / "build.txt"

    def resolve(command, **kwargs):
        assert kwargs["check"] and "--universal" in command
        output = Path(command[command.index("--output-file") + 1])
        minimum = command[command.index("--python-version") + 1]
        assert minimum == ("3.11" if output.stem == "runtime" else "3.13")
        constraints = [
            Path(command[i + 1]).stem for i, arg in enumerate(command) if arg == "--constraint"
        ]
        assert constraints == list(profiles)[: list(profiles).index(output.stem)]
        output.write_text("consistent\n")

    monkeypatch.setattr(locks.subprocess, "run", resolve)
    with pytest.raises(SystemExit, match=r"docs\.txt, build\.txt"):
        locks.main()
    assert docs.read_text() == "stale\n"
    assert not build.exists()
    for path in (docs, build):
        path.write_text("consistent\n")
    locks.main()


def test_tox_uses_only_the_verified_wheels_in_ci():
    jobs = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())["jobs"]
    for job in jobs.values():
        steps = job["steps"]
        download = next(step["run"] for step in steps if "pip download" in step.get("run", ""))
        execute = next(step for step in steps if step.get("run", "").startswith("tox -e"))
        assert "--require-hashes" in download and "requirements/backend.txt" in download
        assert execute["env"]["PIP_NO_INDEX"] == "1"
        assert execute["env"]["PIP_FIND_LINKS"] in download


def test_pip_rejects_tampering_and_unlocked_transitive_dependencies(tmp_path):
    def wheel(name, requires=""):
        path = tmp_path / f"{name}-{VERSION}-py3-none-any.whl"
        info = f"{name}-{VERSION}.dist-info"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                f"{info}/METADATA",
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {VERSION}\n{requires}\n",
            )
            archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            archive.writestr(f"{info}/RECORD", "")
        return f"{name}=={VERSION} --hash=sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}\n"

    top = wheel("exampletop", f"Requires-Dist: examplechild=={VERSION}")
    child = wheel("examplechild")
    lock = tmp_path / "requirements.txt"

    def resolve():
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "--isolated",
                "install",
                "--dry-run",
                "--ignore-installed",
                "--no-index",
                "--find-links",
                str(tmp_path),
                "--require-hashes",
                "--only-binary=:all:",
                "-r",
                str(lock),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    lock.write_text(top + child)
    success = resolve()
    assert success.returncode == 0, success.stderr
    lock.write_text(top)
    missing = resolve()
    assert missing.returncode and "hash" in missing.stderr.lower()
    lock.write_text(top + child)
    with next(tmp_path.glob("examplechild-*.whl")).open("ab") as stream:
        stream.write(b"changed")
    tampered = resolve()
    assert tampered.returncode and "hash" in tampered.stderr.lower()
