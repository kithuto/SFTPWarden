"""Prepare one synchronized security patch for PyPI, Docker and Helm."""

from __future__ import annotations

import argparse
import re
import subprocess
import tomllib
from datetime import UTC, datetime
from pathlib import Path


def next_patch(version: str) -> str:
    """Keep the roadmap series unchanged, even after patch nine."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected a stable three-part release number.")
    series, patch = version.rsplit(".", 1)
    return f"{series}.{int(patch) + 1}"


def patch_files(version: str, summary: str) -> dict[Path, str]:
    """Validate all release fields before writing and preserve historical references."""
    if not summary.strip() or "\n" in summary or "\r" in summary:
        raise ValueError("Provide a one-line security changelog entry.")
    target = next_patch(version)
    date = datetime.now(UTC).date().isoformat()
    heading = f"## [{version}] - "
    fields = {
        "pyproject.toml": [f'version = "{version}"'],
        "charts/sftpwarden/Chart.yaml": [f"version: {version}", f'appVersion: "{version}"'],
        "sftpwarden/release_compatibility.json": [f'"release": "{version}"'],
        "README.md": [f"**SFTPWarden {version}**"],
        "docs/index.md": [f"covers SFTPWarden **{version}**"],
        "docs/getting-started.md": [f"**SFTPWarden {version}**"],
        "CHANGELOG.md": [heading],
    }
    updates = {}
    for name, markers in fields.items():
        path = Path(name)
        if path.is_symlink():
            raise ValueError(f"Refusing to edit a symbolic link: {name}")
        content = path.read_text(encoding="utf-8")
        for marker in markers:
            if content.count(marker) != 1:
                raise ValueError(f"Check release metadata in {name} before preparing a patch.")
            replacement = marker.replace(version, target)
            if marker == heading:
                if f"## [{target}]" in content:
                    raise ValueError("The target release already has a changelog entry.")
                replacement += f"{date}\n\n### Security\n\n- {summary.strip()}\n\n{heading}"
            content = content.replace(marker, replacement)
        updates[path] = content
    return updates


def main() -> None:
    """Preview by default and refuse to advance an unpublished patch twice."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", help="One-line security changelog entry")
    parser.add_argument("--write", action="store_true", help="Apply the previewed changes")
    args = parser.parse_args()
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    target = next_patch(version)
    tags = subprocess.check_output(
        ["git", "tag", "--list", f"v{version}", f"v{target}"], text=True
    ).splitlines()
    if tags != [f"v{version}"]:
        parser.error("Fetch tags and check the current release and the next patch number.")
    updates = patch_files(version, args.summary)
    print(f"PyPI, Docker and Helm: {version} -> {target}")
    for path, content in updates.items():
        print(path)
        if args.write:
            path.write_text(content, encoding="utf-8")
    if not args.write:
        print("Preview only. Add --write to prepare the patch.")
    else:
        print("Review and commit the patch. Open a pull request from dev to main when ready.")


if __name__ == "__main__":
    main()
