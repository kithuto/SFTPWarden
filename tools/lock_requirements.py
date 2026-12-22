"""Generate hashed Python requirements for the image and workflow environments."""

from __future__ import annotations

import argparse
import subprocess
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCKS = ROOT / "requirements"


def profiles() -> dict[str, list[str]]:
    """Read the public dependency ranges without pinning downstream installations."""
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata["project"]
    base = project["dependencies"]
    extras = project["optional-dependencies"]
    providers = [dep for group in ("mysql", "postgres", "mongodb") for dep in extras[group]]
    backend = metadata["build-system"]["requires"]
    return {
        "watcher": base,
        "runtime": base + providers,
        "backend": [*backend, "editables"],
        # PyMongo publishes no musllinux wheels. Build its verified sdist without a compiler.
        "mongo-build": [*backend, "hatch-requirements-txt>=0.4.1", "setuptools>=65"],
        "test": ["pytest>=9.0.3"],
        "ci": ["tox", "pytest>=9.0.3", "pytest-cov"],
        "checks": ["pytest>=9.0.3", "pyyaml", "ruff"],
        "quality": ["mypy>=1.15", "types-passlib", "types-PyMySQL", "types-PyYAML", "ruff"],
        "docs": extras["docs"],
        "security": ["pip-audit"],
        "build": [*backend, "build", "twine", "docutils>=0.23.1"],
        "fuzz": ["atheris>=3.1.0"],
        "lock": ["uv"],
    }


def main() -> None:
    """Resolve shared packages consistently and only replace files after all succeed."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--upgrade-package", action="append", default=[])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        resolved = []
        for name, roots in profiles().items():
            target = LOCKS / f"{name}.txt"
            output = Path(directory) / target.name
            if target.exists():
                output.write_bytes(target.read_bytes())
            command = [
                "uv",
                "--no-config",
                "pip",
                "compile",
                "-",
                "--universal",
                "--python-version",
                "3.13" if name in {"docs", "build"} else "3.11",
                "--only-binary=:all:",
                "--generate-hashes",
                "--no-header",
                "--no-annotate",
                "--no-progress",
                "--default-index",
                "https://pypi.org/simple",
                "--output-file",
                str(output),
            ]
            for previous in resolved:
                command.extend(["--constraint", str(previous)])
            for package in args.upgrade_package:
                command.extend(["--upgrade-package", package])
            subprocess.run(
                command,
                input="\n".join(roots) + "\n",
                text=True,
                check=True,
                stdout=subprocess.DEVNULL,
                cwd=ROOT,
            )
            resolved.append(output)

        stale = []
        if not args.check:
            LOCKS.mkdir(exist_ok=True)
        for output in resolved:
            target = LOCKS / output.name
            data = output.read_text(encoding="utf-8")
            if args.check:
                if not target.is_file() or target.read_text(encoding="utf-8") != data:
                    stale.append(target.name)
            else:
                target.write_text(data, encoding="utf-8", newline="\n")
        if stale:
            raise SystemExit(
                f"Outdated requirements: {', '.join(stale)}. "
                "Run python tools/lock_requirements.py and review the diff."
            )


if __name__ == "__main__":
    main()
