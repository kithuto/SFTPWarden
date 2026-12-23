from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from typer.main import get_command, get_command_name

from sftpwarden.cli import app
from sftpwarden.cli_commands.context import CONTEXT_FIELD_COMMANDS
from sftpwarden.utils.constants import PROJECT_CONFIG_PATHS

from .conftest import ReleaseCli, assert_failed, assert_no_traceback, assert_ok


def public_cli_commands_from_code() -> list[list[str]]:
    """Return the public command tree registered by the real Typer app."""
    commands: list[list[str]] = [[]]
    commands.extend(_collect_typer_commands(app))
    return commands


def _collect_typer_commands(typer_app: Any, prefix: list[str] | None = None) -> list[list[str]]:
    """Collect visible commands and groups from a Typer app instance."""
    prefix = prefix or []
    paths: list[list[str]] = []
    registered_commands = sorted(
        getattr(typer_app, "registered_commands", []),
        key=lambda command: _registered_command_name(command),
    )
    for command in registered_commands:
        if getattr(command, "hidden", False):
            continue
        name = _registered_command_name(command)
        path = [*prefix, name]
        paths.append(path)
    registered_groups = sorted(
        getattr(typer_app, "registered_groups", []),
        key=lambda group: _registered_group_name(group),
    )
    for group in registered_groups:
        if getattr(group, "hidden", False):
            continue
        name = _registered_group_name(group)
        path = [*prefix, name]
        paths.append(path)
        paths.extend(_collect_typer_commands(group.typer_instance, path))
    return paths


def _registered_command_name(command: Any) -> str:
    """Return the public CLI name for a Typer command registration."""
    explicit_name = getattr(command, "name", None)
    callback_name = getattr(getattr(command, "callback", None), "__name__", "")
    if explicit_name:
        return str(explicit_name)
    return get_command_name(callback_name)


def _registered_group_name(group: Any) -> str:
    """Return the public CLI name for a Typer group registration."""
    explicit_name = getattr(group, "name", None)
    if explicit_name:
        return str(explicit_name)
    callback_name = getattr(getattr(group, "callback", None), "__name__", "")
    return get_command_name(callback_name)


PUBLIC_HELP_COMMANDS = public_cli_commands_from_code()
ACCESS_COMMANDS = [
    command
    for command in PUBLIC_HELP_COMMANDS
    if command[:1] in (["folder"], ["password-manager"])
    or command[:2] in (["config", "ftp"], ["user", "ftp"], ["user", "password"])
]


@pytest.mark.release_validation
@pytest.mark.parametrize("command", ACCESS_COMMANDS, ids=" ".join)
def test_access_commands_reject_invalid_target(cli: ReleaseCli, command: list[str]) -> None:
    """Reach the operation with valid arguments and reject an absent authority."""
    if any(other[: len(command)] == command and other != command for other in ACCESS_COMMANDS):
        assert_failed(cli.run(*command, "--invalid-release-option"), "No such option")
        return
    arguments = {
        "folder convert": ["alice", "--shared", "acme", "--backup", "unused.tgz"],
        "folder create": ["acme", "--shared"],
        "folder destroy": ["acme"],
        "folder remove": ["acme"],
        "folder resume": ["--operation-id", "missing"],
        "folder member add": ["acme", "alice"],
        "folder member remove": ["acme", "alice"],
        "password-manager revoke-device": ["missing"],
    }
    args = ["alice"] if command[0] == "user" else arguments.get(" ".join(command), [])
    result = cli.run(*command, *args, "--context", "absent-target")
    assert_failed(result, "absent-target")
    assert "No such option" not in result.output
    assert not (cli.cwd / "unused.tgz").exists()


PROJECT_CONFIG_PATH_SET = set(PROJECT_CONFIG_PATHS)
CONTEXT_FIELD_COMMAND_SET = set(CONTEXT_FIELD_COMMANDS)


@pytest.mark.release_validation
@pytest.mark.parametrize(
    "command",
    [["user", "create"], ["folder", "convert"], ["config", "ftp"], ["password-manager"]],
)
def test_public_commands_have_help(cli: ReleaseCli, command: list[str]) -> None:
    """Check representative public entry points in fresh processes."""
    result = cli.run(*command, "--help", timeout=30)

    assert_ok(result)
    assert "Usage:" in result.output


@pytest.mark.release_validation
def test_release_surface_is_discovered_from_code(capsys) -> None:
    """Render the complete installed registry once, including dynamically added fields."""
    root = get_command(app)
    for path in PUBLIC_HELP_COMMANDS:
        command = root
        ctx = root.context_class(root, info_name="sftpwarden")
        for name in path:
            command = command.commands[name]
            ctx = command.context_class(command, info_name=name, parent=ctx)
        help_text = command.get_help(ctx)
        rendered = Text.from_ansi(capsys.readouterr().out + help_text).plain
        assert "Usage:" in rendered and "--help" in rendered, path
    commands = {" ".join(command) for command in PUBLIC_HELP_COMMANDS}

    assert "user create" in commands
    assert "password-manager status" in commands
    assert "config project.name" in commands
    assert "context remote-root" in commands
    assert "helm upgrade" in commands
    assert "kube apply" in commands


@pytest.mark.release_validation
def test_version_and_unknown_command_are_controlled(cli: ReleaseCli) -> None:
    """Global version succeeds and bad commands fail without tracebacks."""
    version = cli.run("--version")
    unknown = cli.run("does-not-exist")

    assert_ok(version)
    assert "SFTPWarden" in version.output
    assert_failed(unknown, "No such command")


@pytest.mark.release_validation
def test_cli_reference_mentions_every_primary_command() -> None:
    """User docs should follow primary public commands discovered from code."""
    docs = Path("docs/cli-reference.md").read_text(encoding="utf-8")
    docs += "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(Path("docs/cli").glob("*.md"))
    )
    documented_commands = {
        " ".join(["sftpwarden", *command])
        for command in PUBLIC_HELP_COMMANDS
        if should_have_explicit_cli_reference_entry(command)
    }

    missing = sorted(command for command in documented_commands if command not in docs)

    assert not missing, f"CLI docs are missing: {missing}"


def should_have_explicit_cli_reference_entry(command: list[str]) -> bool:
    """Return whether a code-discovered command should be named explicitly in docs."""
    if not command or command[0] == "runtime":
        return False
    if command[0] == "config" and len(command) > 1 and command[1] in PROJECT_CONFIG_PATH_SET:
        return False
    return not (
        command[0] == "context" and len(command) > 1 and command[1] in CONTEXT_FIELD_COMMAND_SET
    )


@pytest.mark.release_validation
def test_root_help_does_not_emit_raw_exceptions(cli: ReleaseCli) -> None:
    """A plain invocation should show usage/help instead of internals."""
    result = cli.run(timeout=30)

    assert_no_traceback(result)
    assert result.returncode == 2 and "Usage:" in result.output
