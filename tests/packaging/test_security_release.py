"""Exercise the patch helper against a disposable Git history."""

import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sftpwarden import __version__ as VERSION

SCRIPT = Path("tools/security_release.py").resolve()
SERIES, PATCH = VERSION.rsplit(".", 1)
NEXT = f"{SERIES}.{int(PATCH) + 1}"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def prepare(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "Update Alpine.", *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    module = importlib.import_module("security_release")
    monkeypatch.chdir(tmp_path)
    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    for name in (
        "pyproject.toml",
        "charts/sftpwarden/Chart.yaml",
        "sftpwarden/release_compatibility.json",
        "README.md",
        "docs/index.md",
        "docs/getting-started.md",
        "CHANGELOG.md",
    ):
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPT.parents[1] / path, path)
    git("add", ".")
    git("commit", "-qm", "stable")
    git("tag", f"v{VERSION}")
    return module


def test_preview_write_and_repeated_bump(release):
    assert release.next_patch(f"{SERIES}.9") == f"{SERIES}.10"
    readme = Path("README.md").read_text(encoding="utf-8")
    compatibility = Path("sftpwarden/release_compatibility.json")
    original = json.loads(compatibility.read_text())
    assert prepare().returncode == 0
    assert not git("status", "--porcelain")
    refs = git("show-ref")
    result = prepare("--write")
    assert result.returncode == 0, result.stderr
    assert "pull request from dev to main" in result.stdout
    assert git("show-ref") == refs
    assert Path("README.md").read_text(encoding="utf-8") == readme.replace(
        f"**SFTPWarden {VERSION}**", f"**SFTPWarden {NEXT}**"
    )
    assert Path("charts/sftpwarden/Chart.yaml").read_text().count(NEXT) == 2
    assert json.loads(compatibility.read_text()) == {**original, "release": NEXT}
    before = git("diff")
    assert prepare("--write").returncode != 0
    assert git("diff") == before


def test_inconsistent_metadata_is_rejected_before_writing(release):
    Path("docs/index.md").write_text("different release")
    assert prepare("--write").returncode != 0
    assert git("diff", "--name-only") == "docs/index.md"
