"""Administrator enrollment, recovery and vault lifecycle commands."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from sftpwarden.cli_commands.app import app as root_app
from sftpwarden.cli_commands.app import context_app
from sftpwarden.cli_commands.manager_input import (
    Accept,
    Enrollment,
    Master,
    Recovery,
    deliver,
    hidden,
    new_master,
    terminal,
    unlock,
)
from sftpwarden.cli_commands.output import print_json
from sftpwarden.contexts import ContextEntry, load_registry, resolve_context
from sftpwarden.security.vault import Vault
from sftpwarden.services.devices import remember, revoke
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.services.password_manager import Manager
from sftpwarden.utils.errors import ProviderError, SFTPWardenError

ALIAS_NOTICE = (
    "The 'sftpwarden context password-manager' alias is deprecated and will be removed "
    "in 1.6. Use 'sftpwarden password-manager' instead."
)


def warn_alias() -> None:
    """Keep the compatibility notice separate from machine-readable output."""
    typer.echo(ALIAS_NOTICE, err=True)


app = typer.Typer(help="Manage the selected context's encrypted password store.")
root_app.add_typer(app, name="password-manager")
context_app.add_typer(
    app, name="password-manager", hidden=True, callback=warn_alias, help=ALIAS_NOTICE
)
Context = Annotated[str | None, typer.Option("--context", "-c")]
Json = Annotated[bool, typer.Option("--json")]
Revision = Annotated[str | None, typer.Option("--revision")]
Confirm = Annotated[str | None, typer.Option("--confirm-context")]
Dry = Annotated[bool, typer.Option("--dry-run")]


def selected(context: str | None, recovery: Path | None = None) -> tuple[ContextEntry, Manager]:
    """Resolve the destination without changing the registry."""
    entry = resolve_context(context_name=context, read_only=True)
    if entry.root and recovery:
        Enrollment(recovery=recovery).check_paths(Path(entry.root))
    from sftpwarden.services.devices import cleanup

    manager = manager_for(entry)
    cleanup(manager)
    return entry, manager


def display(data: dict[str, Any], as_json: bool) -> None:
    """Render only explicit public fields."""
    if as_json:
        print_json(data)
    else:
        for name, value in data.items():
            typer.echo(f"{name}: {value}")


def summary(entry: ContextEntry, manager: Manager) -> dict[str, Any]:
    """Bind the preview to the selected destination and current revision."""
    state = manager.state
    return dict(
        context=entry.name,
        destination=state.destination,
        mode=state.mode,
        generation=state.vault.generation if state.vault else None,
        revision=manager.fingerprint,
        entries=len(state.vault.records) if state.vault else 0,
        pending=state.pending.operation if state.pending else None,
        staged_ftp=state.batch.operation if state.batch else None,
        staged_accounts=sorted(state.batch.verifiers) if state.batch else [],
        staged_action="Review with resolve-batch --dry-run or retry deploy."
        if state.batch and state.batch.verifiers
        else None,
    )


@app.command()
def status(context: Context = None, json_output: Json = False) -> None:
    """Inspect enrollment, retained entries and incomplete operations."""
    entry, m = selected(context)
    display(summary(entry, m), json_output)


@app.command()
def enable(
    context: Context = None,
    master_file: Master = None,
    recovery_out: Recovery = None,
    accept_weak_master: Accept = False,
) -> None:
    """Enroll a context or reopen its sealed vault."""
    entry, m = selected(context)
    if entry.root:
        Enrollment(master=master_file, recovery=recovery_out).check_paths(Path(entry.root))
    if m.state.mode == "enabled":
        return
    if m.state.mode == "sealed":
        unlock(m, master_file, sealed=True)
        m.state.mode = "enabled"
        m.commit("reenable")
    else:
        secret = new_master(master_file, accept_weak_master)
        vault, _, code = Vault.create(m.state.context, secret)
        deliver(code, recovery_out)
        m.install(vault, "enable")
    typer.echo(f"Password manager enabled for {entry.name}. Verify or rotate unmanaged passwords.")


@app.command()
def disable(context: Context = None, master_file: Master = None) -> None:
    """Stop capture and reveal while retaining encrypted entries."""
    _, m = selected(context)
    if m.state.mode == "enabled":
        unlock(m, master_file)
    m.disable()
    typer.echo("Password manager disabled. Existing logins are unchanged.")


@app.command("unlock")
def unlock_device(
    context: Context = None,
    master_file: Master = None,
    remember_device: Annotated[bool, typer.Option("--remember")] = False,
) -> None:
    """Authenticate and optionally authorize the system keyring for fifteen minutes."""
    _, m = selected(context)
    m.current()
    key = unlock(m, master_file, sealed=True)
    if remember_device:
        remember(m, key)
        typer.echo("Device authorized for 15 minutes.")
    else:
        typer.echo("Unlock verified for this operation only.")


@app.command()
def devices(context: Context = None, json_output: Json = False) -> None:
    """List revocable device identifiers and expiration times."""
    _, m = selected(context)
    display({name: grant.expires for name, grant in m.state.devices.items()}, json_output)


@app.command()
def lock(context: Context = None) -> None:
    """Withdraw remembered access for this workstation."""
    revoke(selected(context)[1])


@app.command("revoke-device")
def revoke_device(device: str, context: Context = None) -> None:
    """Withdraw the selected workstation grant."""
    revoke(selected(context)[1], device)


@app.command()
def recover(context: Context = None, recovery_out: Recovery = None) -> None:
    """Use a one-time code to replace a lost master and re-encrypt all entries."""
    _, m = selected(context, recovery_out)
    m.available()
    key = m.unlock(hidden("Recovery code"), recovery=True, sealed=True)
    vault, code = m.current(sealed=True).rekey(key, new_master(None, False))
    deliver(code, recovery_out)
    m.install(vault, "recover")


@app.command("change-master")
def change_master(context: Context = None, recovery_out: Recovery = None) -> None:
    """Replace both unlock methods, data key and device authorizations."""
    _, m = selected(context, recovery_out)
    m.available()
    key = m.unlock(hidden("Current master password"))
    vault, code = m.current().rekey(key, new_master(None, False))
    deliver(code, recovery_out)
    m.install(vault, "change-master")


@app.command("replace-code")
def replace_code(context: Context = None, recovery_out: Recovery = None) -> None:
    """Issue a replacement recovery code and retire the old generation."""
    _, m = selected(context, recovery_out)
    m.available()
    master = hidden("Current master password")
    key = m.unlock(master)
    vault, code = m.current().rekey(key, master)
    deliver(code, recovery_out)
    m.install(vault, "replace-code")


@app.command("resolve-batch")
def resolve_batch(
    context: Context = None,
    master_file: Master = None,
    revision: Revision = None,
    confirm_context: Confirm = None,
    dry_run: Dry = False,
    json_output: Json = False,
) -> None:
    """Keep matching FTP records and discard unresolved proposals after review."""
    from hashlib import sha256

    from sftpwarden.runtime.folder_delivery import revision as snapshot
    from sftpwarden.services.users import UserService
    from sftpwarden.utils.state_transactions import state_transaction

    entry, m = selected(context)
    if not entry.config:
        raise ProviderError("Resolve the batch from its original administrative project.")
    with state_transaction(Path(entry.config)):
        service = UserService(context_name=entry.name)
        users = service.list_users()
        report = m.batch_review(users)
        batch = m.state.batch
        assert batch
        partial = bool(batch.proposed and 0 < len(report["committed"]) < len(batch.verifiers))
        expected = sha256((m.fingerprint + snapshot(users)).encode()).hexdigest()
        if dry_run:
            display(
                dict(
                    context=entry.name,
                    revision=expected,
                    operation=batch.operation,
                    requires_unlock=partial,
                    **report,
                    impact="Keep matching records. Discard conflicting and unpublished proposals. "
                    "No login changes.",
                ),
                json_output,
            )
            return
        if confirm_context != entry.name or revision != expected or service.list_users() != users:
            raise ProviderError("Review --dry-run and supply --confirm-context and --revision.")
    key = unlock(m, master_file) if partial else None
    with state_transaction(Path(entry.config)):
        current = UserService(context_name=entry.name)
        if (
            current.entry != entry
            or current.config != service.config
            or current.list_users() != users
            or m.target.read() != m.raw
        ):
            raise ProviderError("Resolution inputs changed. Repeat --dry-run.")
        m.reconcile_batch(users, reviewed=True, key=key)
        display(dict(context=entry.name, resolved=True, retained=report["committed"]), json_output)


def destructive(
    context: str | None,
    revision: str | None,
    confirm: str | None,
    dry: bool,
    as_json: bool,
    recovery: Path | None = None,
) -> Manager | None:
    """Require a reviewed context name and revision even when the master is lost."""
    entry, m = selected(context, recovery)
    vault = m.current(sealed=True)
    if dry:
        display(
            dict(
                **summary(entry, m),
                affected=sorted(vault.records),
                impact="Lose all live managed passwords and grants. "
                "Any unpublished proposals will be discarded. "
                "Existing logins and independent backups remain unchanged.",
            ),
            as_json,
        )
        return None
    if as_json or confirm != entry.name or revision != m.fingerprint:
        raise ProviderError("Review --dry-run and supply --confirm-context and --revision.")
    m.state.pending = None
    m.state.batch = None
    m.state.withdrawn.clear()
    return m


@app.command()
def reset(
    context: Context = None,
    revision: Revision = None,
    confirm_context: Confirm = None,
    dry_run: Dry = False,
    json_output: Json = False,
    recovery_out: Recovery = None,
) -> None:
    """Reset after loss of both secrets. Rotate selected accounts separately."""
    m = destructive(context, revision, confirm_context, dry_run, json_output, recovery_out)
    if m:
        vault, _, code = Vault.create(m.state.context, new_master(None, False))
        deliver(code, recovery_out)
        m.install(vault, "reset")
        typer.echo("Empty manager created. Run 'user password rotate NAME' for selected accounts.")


@app.command()
def delete(
    context: Context = None,
    revision: Revision = None,
    confirm_context: Confirm = None,
    dry_run: Dry = False,
    json_output: Json = False,
) -> None:
    """Delete the live vault after separate preview and confirmation."""
    m = destructive(context, revision, confirm_context, dry_run, json_output)
    if m:
        m.disable(delete=True)


def upgrade_contexts(interactive: bool) -> list[str]:
    """Offer enrollment once per undecided destination without changing user access."""
    pending = []
    for name, entry in sorted(load_registry().contexts.items()):
        try:
            if entry.manager_opt_out_pending:
                pending.append(name)
                continue
            manager = manager_for(entry)
            if manager.state.mode != "pending":
                continue
            if interactive and terminal():
                typer.echo(f"{name} at {manager.state.destination}")
                Enrollment().enroll(manager, name)
                rotation_advice(entry)
            else:
                pending.append(name)
        except (SFTPWardenError, OSError):
            pending.append(name)
    return pending


def rotation_advice(entry: ContextEntry) -> None:
    """Recommend per-account rotation without changing credentials or sessions."""
    from sftpwarden.services.users import UserService

    if not entry.config:
        from sftpwarden.services.credential_target import request
        from sftpwarden.services.folder_target import selected_target

        target = selected_target(entry)
        records = request(target, "inventory")["accounts"]
        config = target.config
    else:
        service = UserService(context_name=entry.name)
        config = service.config
        records = [
            {
                "username": u.username,
                "scope": u.password_scope or "account",
                "disabled": u.disabled or u.detached,
            }
            for u in service.list_users().users
            if u.password_hash or u.ftp_password_hash
        ]
    for user in sorted(records, key=lambda u: u["username"]):
        action = (
            "Provision upstream"
            if config.provider.query
            else (f"user password rotate {user['username']} --context {entry.name}")
        )
        typer.echo(
            f"{user['username']} ({user['scope']}, "
            f"disabled={user['disabled']}). Only a verifier exists. "
            f"Coordinate client updates and reconnection before rotation. {action}."
        )
