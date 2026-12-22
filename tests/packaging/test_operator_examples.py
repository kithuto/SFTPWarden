"""Check public command examples without executing documentation as shell code."""

import re
import shlex
from pathlib import Path

import pytest
from typer.main import get_command

from sftpwarden.cli import app
from sftpwarden.config import default_project_config
from sftpwarden.utils.constants import PROJECT_CONFIG_PATHS


def parse_example(root, example):
    """Use the installed parser on a leaf, without invoking any command callback."""
    args = shlex.split(example)
    assert args.pop(0) == "sftpwarden"
    command = root
    while args and args[0] in getattr(command, "commands", {}):
        command = command.commands[args.pop(0)]
    if any(flag in args for flag in ("--install-completion", "--show-completion", "--version")):
        assert len(args) == 1 and args[0] in {flag for p in command.params for flag in p.opts}
    elif args == ["--help"]:
        assert command.get_help_option_names(command.context_class(command))
    else:
        if getattr(command, "commands", {}) and args and not args[0].startswith("-"):
            raise ValueError(f"Unknown subcommand {args[0]}")
        with command.make_context("sftpwarden", args):
            pass


def test_operator_examples_parse(tmp_path, monkeypatch):
    root = get_command(app)
    errors = []
    paths = [
        Path("README.md"),
        *Path("docs").rglob("*.md"),
        *Path("examples").rglob("*.md"),
        Path("charts/sftpwarden/README.md"),
    ]
    paths = [path.resolve() for path in paths]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    for folder in ("keys", "single-key"):
        (tmp_path / folder).mkdir()
    for path in paths:
        for index, line in enumerate(path.read_text().replace("\\\n", " ").splitlines(), 1):
            if not line.startswith("sftpwarden ") or line.startswith("sftpwarden <"):
                continue
            command = re.split(r"\s+(?:\||>|&&|#)", line)[0]
            try:
                parse_example(root, command)
            except Exception as exc:
                errors.append(f"{path}:{index} {command} ({exc})")
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize("user", ["bob", "carol"])
def test_invalid_example_is_detected(user):
    with pytest.raises(Exception, match="No such option"):
        parse_example(get_command(app), f"sftpwarden user show {user} --json")


def check_fields(text):
    rows = dict(re.findall(r"^\| `([^`]+)` \| (.*) \|$", text, re.M))
    assert set(PROJECT_CONFIG_PATHS) <= rows.keys()
    default = default_project_config("sample").provider.user_schema
    assert f"New CLI projects use {default}" in rows["provider.user_schema"]


def test_all_config_commands_have_a_reference_and_current_default():
    doc = Path("docs/cli/config.md").read_text()
    check_fields(doc)
    with pytest.raises(AssertionError):
        check_fields(doc.replace("New CLI projects use 3", "New CLI projects use 2"))
    effects = Path("docs/configuration-effects.md").read_text()
    documented = {
        key
        for line in effects.splitlines()
        if line.startswith("| ")
        for key in re.findall(r"`([^`]+)`", line.split("|")[1])
    }
    assert set(PROJECT_CONFIG_PATHS) <= documented


def test_unknown_subcommand_cannot_pass_as_a_help_example():
    with pytest.raises(ValueError, match="Unknown subcommand"):
        parse_example(get_command(app), "sftpwarden user unknown --help")
