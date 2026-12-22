"""Partition release checks without omitting new or architecture-specific cases."""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from pathlib import Path

import pytest

EXTERNAL_GROUPS = {
    "policy": {
        "test_auth_policy.py",
        "test_shared_runtime.py",
        "test_malformed_public_key.py",
        "test_invalid_file_policy.py",
        "test_identity_safety.py",
        "test_incremental_policy.py",
        "test_applied_config.py",
        "test_credential_lifecycle.py",
        "test_managed_password.py",
        "test_custom_compose_refresh.py",
        "test_invalid_sql_policy.py",
    },
    "deployment": {
        "test_docker_compose_runtime.py",
        "test_ftp_delivery.py",
        "test_schema_deployment.py",
        "test_remote_preparation.py",
        "test_remote_compose_artifacts.py",
        "test_upgrade_recovery.py",
        "test_context_cleanup.py",
        "test_management_updates.py",
        "test_publication.py",
    },
    "delivery": {
        "test_watcher_ssh.py",
        "test_watcher_upgrade.py",
        "test_provider_transport.py",
        "test_database_providers.py",
    },
    "databases": {
        "test_manager_databases.py",
        "test_provider_concurrency.py",
        "test_sql_read_snapshot.py",
        "test_readonly_runtime.py",
    },
    "recovery": {
        "legacy_143_migration.py",
        "test_folder_maintenance.py",
        "test_external_runtime_recovery.py",
        "test_fresh_recovery.py",
        "test_database_restore.py",
        "test_schema_database_recovery.py",
    },
}
GROUPS = ("contracts", "load", "cluster", *EXTERNAL_GROUPS)


def group_for(path: Path, markers: set[str]) -> str:
    """Assign each collected case exactly once; unknown external cases block CI."""
    if path.name == "legacy_143_migration.py" and (
        "release_upgrade" in markers or not {"release_legacy_reader", "release_external"} <= markers
    ):
        raise ValueError("The portable 1.4.3 matrix must run on both architectures.")
    if markers & {"release_kubernetes", "release_helm"}:
        return "cluster"
    if "release_external" not in markers:
        return "contracts"
    if path.name == "test_bounded_load.py":
        return "load"
    matches = [name for name, files in EXTERNAL_GROUPS.items() if path.name in files]
    if len(matches) != 1:
        raise ValueError(f"Assign external release module {path.name} to exactly one group.")
    return matches[0]


class Selection:
    """Validate the complete inventory before selecting an independent execution group."""

    def __init__(self, group: str) -> None:
        self.group = group

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> None:
        """Validate every case before retaining this group's independent selection."""
        selected, deselected = [], []
        counts: Counter[str] = Counter()
        seen: set[str] = set()
        for item in items:
            if item.nodeid in seen:
                raise pytest.UsageError(f"Duplicate release case: {item.nodeid}")
            seen.add(item.nodeid)
            try:
                group = group_for(Path(item.path), {mark.name for mark in item.iter_markers()})
            except ValueError as exc:
                raise pytest.UsageError(str(exc)) from None
            counts[group] += 1
            (selected if group == self.group else deselected).append(item)
        if self.group == "recovery" and os.environ.get("SFTPWARDEN_LEGACY_PYTHON"):
            expected = {
                f"test_installed_migration[{version}-{provider}]"
                for version in (1, 2)
                for provider in ("yaml", "csv", "sqlite")
            }
            actual = {
                item.name for item in selected if Path(item.path).name == "legacy_143_migration.py"
            }
            if expected - actual:
                raise pytest.UsageError(f"Missing portable migrations: {sorted(expected - actual)}")
        if not selected:
            raise pytest.UsageError(f"No release cases selected for {self.group}.")
        reporter = config.pluginmanager.getplugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"Complete release inventory: {dict(sorted(counts.items()))}")
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)


def main() -> int:
    """Run one complete group against the installed candidate, with normal pytest exit codes."""
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=GROUPS)
    args, pytest_args = parser.parse_known_args()
    paths = ["tests/release_validation"]
    if args.group == "recovery" and os.environ.get("SFTPWARDEN_LEGACY_PYTHON"):
        paths.extend(["-o", "python_files=test_*.py *_test.py legacy_143_migration.py"])
    return pytest.main(
        [*paths, "--run-release-validation", "--durations=20", *pytest_args],
        plugins=[Selection(args.group)],
    )


if __name__ == "__main__":
    sys.exit(main())
