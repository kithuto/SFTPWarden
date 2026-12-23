"""Operator review, confirmation and status for folder maintenance."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.prompt import Confirm

from sftpwarden.cli_commands.app import app
from sftpwarden.cli_commands.output import print_json
from sftpwarden.contexts import resolve_context
from sftpwarden.services.folders import FolderService
from sftpwarden.utils.console import console
from sftpwarden.utils.errors import RuntimeError

folder_app = typer.Typer(help="Manage deployed shared folders and reviewed maintenance.")
members = typer.Typer(help="Assign or detach an existing account.")
folder_app.add_typer(members, name="member")
app.add_typer(folder_app, name="folder")
Context = Annotated[str | None, typer.Option("--context", "-c")]
Revision = Annotated[
    str | None, typer.Option("--revision", help="Exact revision returned by the preview.")
]
Json = Annotated[bool, typer.Option("--json")]
Dry = Annotated[bool, typer.Option("--dry-run")]


def service(context: str | None) -> FolderService:
    """Resolve the requested context without editing the registry."""
    return FolderService(resolve_context(context_name=context, read_only=True))


def show(result: dict[str, Any], as_json: bool) -> None:
    """Present the reviewed paths without interpreting filenames as markup."""
    if as_json:
        print_json(result)
        return
    if "folders" in result:
        for folder in result["folders"]:
            console.print(
                f"{folder['folder_id']}  {folder['status']}  /{folder['upload_dir']}  "
                f"members {folder['count']}  {', '.join(folder['members'])}  "
                f"data present {folder['present']}  binding {folder['generation']}",
                markup=False,
            )
        if not result["folders"]:
            console.print("No shared folders.")
        if result["operation"]:
            print_json(result["operation"])
        return
    print_json(result)


@folder_app.command("list")
def list_folders(context: Context = None, json_output: Json = False) -> None:
    """List deployed definitions and retained data, including empty folders."""
    show(service(context).status(), json_output)


@folder_app.command("show")
@folder_app.command("status")
def folder_status(
    folder_id: Annotated[str, typer.Argument()] = "",
    context: Context = None,
    json_output: Json = False,
) -> None:
    """Inspect one folder and its operation receipt."""
    show(service(context).status(folder_id), json_output)


@folder_app.command("create")
def create(
    folder_id: str,
    shared: Annotated[bool, typer.Option("--shared")] = False,
    upload_dir: str = "upload",
    context: Context = None,
    dry_run: Dry = False,
    json_output: Json = False,
) -> None:
    """Declare a shared folder. Deploy it before assigning users."""
    if not shared:
        raise RuntimeError("Specify --shared for a new shared definition.")
    show(service(context).create(folder_id, upload_dir, dry_run=dry_run), json_output)


def review(
    context: str | None,
    action: str,
    folder_id: str,
    username: str,
    *,
    dry_run: bool,
    json_output: bool,
    revision: str | None,
    backup: Path | None = None,
    confirm_id: str = "",
    upload: str = "upload",
) -> None:
    """Bind interactive consent or a supplied revision to the current plan."""
    selected = service(context)
    request = dict(action=action, folder_id=folder_id, username=username, upload=upload)
    plan = selected.preview(request, backup)
    if dry_run:
        show(plan, json_output)
        return
    if action == "destroy" and (confirm_id != folder_id or not revision):
        raise RuntimeError(
            "Irreversible deletion requires --confirm-id and --revision from --dry-run."
        )
    if not revision:
        if json_output:
            raise RuntimeError("Use --dry-run --json and supply --revision to apply.")
        show(plan, False)
        question = {
            "convert": "Disconnect every project session, back up and share the listed data?",
            "detach": "Disable and detach this account, preserving all files?",
            "retire": "Retire the folder and retain all files?",
        }.get(action, "Apply this assignment?")
        if not Confirm.ask(question, default=False):
            raise typer.Exit(1)
        revision = plan["revision"]
    show(selected.apply(request, revision, backup=backup, confirm_id=confirm_id), json_output)


@folder_app.command("convert")
def convert(
    username: str,
    shared: Annotated[str, typer.Option("--shared")],
    backup: Annotated[Path, typer.Option("--backup")],
    context: Context = None,
    dry_run: Dry = False,
    revision: Revision = None,
    json_output: Json = False,
) -> None:
    """Convert one private root during project-wide maintenance. Pause external writers."""
    review(
        context,
        "convert",
        shared,
        username,
        dry_run=dry_run,
        json_output=json_output,
        revision=revision,
        backup=backup,
    )


@folder_app.command("remove")
def retire(
    folder_id: str,
    context: Context = None,
    dry_run: Dry = False,
    revision: Revision = None,
    json_output: Json = False,
) -> None:
    """Retire an empty-membership folder. Deploy the removal and retain the data."""
    review(
        context,
        "retire",
        folder_id,
        "",
        dry_run=dry_run,
        json_output=json_output,
        revision=revision,
    )


@folder_app.command("destroy")
def destroy(
    folder_id: str,
    context: Context = None,
    dry_run: Dry = False,
    revision: Revision = None,
    confirm_id: str = "",
    json_output: Json = False,
) -> None:
    """Irreversibly delete the reviewed files of a retired, unassigned generation."""
    review(
        context,
        "destroy",
        folder_id,
        "",
        dry_run=dry_run,
        json_output=json_output,
        revision=revision,
        confirm_id=confirm_id,
    )


@folder_app.command("resume")
def resume(
    operation_id: Annotated[str, typer.Option("--operation-id")],
    folder_id: Annotated[str, typer.Argument()] = "",
    backup: Path | None = None,
    cancel: bool = False,
    context: Context = None,
    json_output: Json = False,
) -> None:
    """Resume by receipt. Cancel only before the first irreversible effect."""
    show(
        service(context).resume(folder_id, operation_id, backup=backup, cancel=cancel), json_output
    )


@members.command("add")
def attach(
    folder_id: str,
    username: str,
    context: Context = None,
    dry_run: Dry = False,
    revision: Revision = None,
    json_output: Json = False,
) -> None:
    """Assign a detached account while disabled. Enable it separately."""
    review(
        context,
        "attach",
        folder_id,
        username,
        dry_run=dry_run,
        json_output=json_output,
        revision=revision,
    )


@members.command("remove")
def detach(
    folder_id: str,
    username: str,
    context: Context = None,
    dry_run: Dry = False,
    revision: Revision = None,
    json_output: Json = False,
) -> None:
    """Disable and detach a member while keeping credentials and documents."""
    review(
        context,
        "detach",
        folder_id,
        username,
        dry_run=dry_run,
        json_output=json_output,
        revision=revision,
    )
