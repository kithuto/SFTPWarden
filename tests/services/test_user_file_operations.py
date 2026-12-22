from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sftpwarden.cli import app
from sftpwarden.config import ProviderType, default_project_config, write_config
from sftpwarden.contexts import (
    ContextRegistry,
    remote_context,
    save_registry,
)
from sftpwarden.services.users import UserService
from sftpwarden.utils.errors import RuntimeError

TEST_HASH = "$6$rounds=500000$saltstring$hashvalue"


def test_user_service_delete_file_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    runner = CliRunner()
    result = runner.invoke(
        app, ["init", "--no-password-manager", "dev", "--root", str(root), "--yes"]
    )
    assert result.exit_code == 0, result.output
    service = UserService(context_name="dev")

    assert service.delete_user_files("missing") == "No data directory found for missing."
    data_dir = root / "data" / "alice"
    data_dir.mkdir(parents=True)
    (data_dir / "file.txt").write_text("data", encoding="utf-8")
    nested = data_dir / "nested"
    nested.mkdir()

    def unsupported(path):
        raise NotImplementedError("Path.is_mount() is unsupported on Windows with Python 3.11")

    monkeypatch.setattr(type(data_dir), "is_mount", unsupported)
    for mount in (data_dir, nested):
        with monkeypatch.context() as patch:
            patch.setattr(os.path, "ismount", lambda path, point=mount: path == point)
            with pytest.raises(RuntimeError, match="Unverified private directory"):
                service.delete_user_files("alice")
            assert (data_dir / "file.txt").read_text(encoding="utf-8") == "data"
    assert "Deleted data directory" in service.delete_user_files("alice")
    assert not data_dir.exists()
    with pytest.raises(RuntimeError, match="Invalid username"):
        service.delete_user_files("../bad")


def test_user_service_remote_delete_requires_runtime_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    config = default_project_config("prod")
    write_config(root / "sftpwarden.yaml", config)
    (root / "users.yaml").write_text("users: []\n", encoding="utf-8")
    entry = remote_context(
        name="prod",
        provider=ProviderType.YAML,
        remote_url="deploy@example.com:/opt/sftpwarden",
        local_root=root,
        remote_root="~/sftpwarden",
        remote_only=False,
        ssh_key=None,
        critical=True,
    )
    save_registry(ContextRegistry(default="prod", contexts={"prod": entry}))
    with pytest.raises(RuntimeError, match="verified private"):
        UserService(context_name="prod").delete_user_files("alice")


def test_user_service_remote_delete_requires_remote_settings(tmp_path: Path) -> None:
    entry = remote_context(
        name="broken",
        provider=ProviderType.YAML,
        remote_url="deploy@example.com:/opt/sftpwarden",
        local_root=tmp_path,
        remote_root="~/sftpwarden",
        remote_only=False,
        ssh_key=None,
        critical=True,
    )
    entry.remote = None
    service = object.__new__(UserService)
    service.entry = entry

    with pytest.raises(RuntimeError, match="missing remote settings"):
        service.delete_user_files("alice")
