"""Named credential operations and explicit FTP selection."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Annotated

import typer

from sftpwarden.cli_commands.app import user_app
from sftpwarden.cli_commands.manager import Context, Dry, Json, display, rotation_advice
from sftpwarden.cli_commands.manager_input import (
    Enrollment,
    Master,
    hidden,
    read_secret,
    require_terminal,
    terminal,
    unlock,
)
from sftpwarden.cli_commands.workflows import print_refresh_after_user_change
from sftpwarden.config import ProviderType
from sftpwarden.contexts import ContextEntry, resolve_context
from sftpwarden.security.passwords import hash_password
from sftpwarden.security.vault import token
from sftpwarden.services.access_status import access_fields, inspect_access
from sftpwarden.services.credential_target import Account
from sftpwarden.services.credentials import Issuance, credential, review, verify_known
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.services.users import UserService
from sftpwarden.users import ProviderUsers
from sftpwarden.users.policy import ftp_verifier
from sftpwarden.utils.errors import ProviderError, SFTPWardenError

passwords = typer.Typer(help="Manage a single account credential.")
ftp = typer.Typer(help="Request legacy FTP compatibility. SFTP is recommended.")
user_app.add_typer(passwords, name="password")
user_app.add_typer(ftp, name="ftp")
NoRefresh = Annotated[bool, typer.Option("--no-refresh")]
Input = Annotated[Path | None, typer.Option("--password-file")]


def issuance(
    entry: ContextEntry,
    users: ProviderUsers,
    value: str,
    master: Path | None,
    *,
    required: bool = False,
) -> Issuance:
    """Resolve pending upgrades and unlock before taking a writer lock."""
    manager = manager_for(entry)
    if entry.root and master:
        Enrollment(master=master).check_paths(Path(entry.root))
    if manager.state.mode == "pending":
        if not terminal():
            raise ProviderError("Choose context password-manager enable or disable first.")
        Enrollment().enroll(manager, entry.name)
        if entry.config:
            rotation_advice(entry)
    key = None
    if manager.state.mode == "enabled":
        if (
            users.schema_version < 3
            and entry.provider == ProviderType.YAML
            and not manager.state.yaml_ready
        ):
            raise ProviderError(
                "Deploy an identity-aware runtime before managing legacy YAML passwords."
            )
        key = unlock(manager, master)
    elif required:
        raise ProviderError("Enable the password manager first.")
    return Issuance(manager, key, value, users)


def account_input(
    service: UserService,
    name: str,
    password: str | None,
    verifier: str | None,
    path: Path | None,
    master: Path | None,
    *,
    prompt: bool = False,
    disabled: bool | None = None,
) -> str | None:
    """Collect a single credential and preserve its protocol restriction."""
    if sum(x is not None for x in (password, verifier, path)) > 1:
        raise ProviderError("Use either --password or --password-hash or --password-file.")
    users = service.list_users()
    old = next((u for u in users.users if u.username == name), None)
    active = not (disabled if disabled is not None else old and old.disabled)
    selected = active and (service.config.ftp.enable_for_all_users or (old and old.ftp_enabled))
    if verifier is not None:
        from sftpwarden.security.passwords import resolve_password_hash

        if selected and not verifier.startswith(("!", "*")):
            from sftpwarden.users import SFTPUser

            if not ftp_verifier(SFTPUser(username=name, password_hash=verifier)):
                raise ProviderError("Unsupported FTP verifier. Provision a SHA-512 crypt password.")
        return resolve_password_hash(password=None, password_hash=verifier)
    if path and service.entry.root:
        Enrollment(master=path).check_paths(Path(service.entry.root))
    value = read_secret(path) if path else password
    if (
        value is None
        and selected
        and (not old or not ftp_verifier(old))
        and (not old or disabled is False)
    ):
        plan = review(service.config, users, target=name)
        if plan.blockers:
            raise ProviderError(" ".join(plan.blockers))
        service.ftp_secret = hidden(f"FTP-only password for {name}", twice=True)
        value = service.ftp_secret
    elif value is None and prompt:
        value = hidden("Password", twice=True)
    if value is None:
        return None
    if not value.isprintable():
        raise ProviderError("Password contains unsupported terminal control characters.")
    hashed = hash_password(value)
    service.issuance = issuance(service.entry, users, value, master)
    return None if service.ftp_secret else hashed


@passwords.command("status")
def status(username: str, context: Context = None, json_output: Json = False) -> None:
    """Show availability separately from delivery and runtime eligibility."""
    account = Account(context, username)
    data = manager_for(account.entry).status(account.user)
    data["delivery"] = account.delivery()
    if data["manager"] != "enabled":
        data["next_action"] = "enable password manager"
    elif data["availability"] == "unknown":
        data["next_action"] = "resume"
    elif data["availability"] == "none":
        data["next_action"] = "generate"
    else:
        data["next_action"] = "show" if data["availability"] == "current" else "enroll or rotate"
    display(data, json_output)


@passwords.command("show")
def show(username: str, context: Context = None) -> None:
    """Reveal one current password on a private terminal after explicit confirmation."""
    account = Account(context, username)
    m = manager_for(account.entry)
    if not terminal():
        if m.raw:
            m.commit("reveal", username, "denied")
        require_terminal()
    key = unlock(m)
    typer.echo("Terminal recording may retain the password. Delivery: " + account.delivery())
    if not typer.confirm(f"Reveal {username} in {account.entry.name}?", default=False):
        m.commit("reveal", username, "cancelled")
        raise typer.Abort()
    try:
        current = account.verify()
    except (SFTPWardenError, OSError):
        m.commit("reveal", username, "denied")
        raise
    value = m.disclose(key, current)
    require_terminal()
    typer.echo(value)


def publish(
    account: Account,
    value: str,
    master: Path | None,
    no_refresh: bool,
    *,
    enroll: bool = False,
    generated: bool = False,
) -> None:
    """Keep the original scope on verified enrollment and rotation."""
    old = account.user
    if enroll:
        verify_known(old, value)
        updated = old.model_copy(update={"account_id": old.account_id or token()})
    else:
        verifier = hash_password(value)
        updated = (
            credential(old, verifier)
            if account.users.schema_version == 3
            else old.model_copy(update={"password_hash": verifier})
        )
    issue = issuance(account.entry, account.users, value, master, required=enroll or generated)
    if issue.key and not updated.account_id:
        updated = updated.model_copy(update={"account_id": token()})
    account.publish(updated, issue)
    typer.echo("Credential saved. Verify delivery before switching clients.")
    if not no_refresh and not enroll:
        print_refresh_after_user_change(account.entry)


@passwords.command("enroll")
def enroll(username: str, context: Context = None, master_file: Master = None) -> None:
    """Verify a known password without rotating it."""
    account = Account(context, username)
    publish(account, hidden("Existing password"), master_file, True, enroll=True)


@passwords.command("generate")
def generate(
    username: str,
    context: Context = None,
    master_file: Master = None,
    no_refresh: NoRefresh = False,
) -> None:
    """Generate a first password and save it without printing it."""
    account = Account(context, username)
    if account.user.password_hash or account.user.ftp_password_hash:
        raise ProviderError("A verifier exists. Use rotate instead.")
    require_terminal()
    if not typer.confirm(f"Assign an account password to {username}?", default=False):
        raise typer.Abort()
    publish(account, secrets.token_urlsafe(24), master_file, no_refresh, generated=True)


@passwords.command("rotate")
def rotate(
    username: str,
    context: Context = None,
    master_file: Master = None,
    no_refresh: NoRefresh = False,
    generate_new: Annotated[bool, typer.Option("--generate")] = False,
) -> None:
    """Replace a password without widening its scope or enabling the account."""
    account = Account(context, username)
    if not (account.user.password_hash or account.user.ftp_password_hash):
        raise ProviderError("No current password. Use generate or user update.")
    require_terminal()
    if not typer.confirm(
        f"Rotate {username} ({account.user.password_scope or 'account'}) in "
        f"{account.entry.name}? Clients must reconnect with the new password",
        default=False,
    ):
        raise typer.Abort()
    value = secrets.token_urlsafe(24) if generate_new else hidden("New password", twice=True)
    publish(account, value, master_file, no_refresh, generated=generate_new)


@passwords.command("resume")
def resume(username: str, context: Context = None, master_file: Master = None) -> None:
    """Reconcile a prepared credential against the authoritative provider."""
    entry = resolve_context(context_name=context, read_only=True)
    m = manager_for(entry)
    if not m.state.pending or m.state.pending.account != username:
        raise ProviderError("No matching pending change.")
    unlock(m, master_file)
    from sftpwarden.services.folder_target import selected_target
    from sftpwarden.utils.state_transactions import state_transaction

    # A failed create can have a durable proposal but no provider row yet.
    guard = state_transaction(Path(entry.config)) if entry.config else selected_target(entry).lock()
    with guard:
        users = (
            UserService(context_name=entry.name).list_users()
            if entry.config
            else Account(entry.name, username).read()
        )
        typer.echo(m.reconcile(users))


def promote(username: str, context: str | None, master: Path | None, no_refresh: bool) -> None:
    """Review an exact promotion without bypassing server password policy."""
    account = Account(context, username)
    old = account.user
    if old.password_scope != "ftp_only" or not ftp_verifier(old):
        raise ProviderError("A usable FTP-only password is required.")
    require_terminal()
    if not typer.confirm(
        f"Allow the FTP password for SFTP on {username} in {account.entry.name} "
        "when server policy permits?",
        default=False,
    ):
        raise typer.Abort()
    updated = old.model_copy(
        update=dict(
            password_scope="account",  # noqa: S106
            password_hash=old.ftp_password_hash,
            ftp_password_hash=None,
        )
    )
    manager = manager_for(account.entry)
    issue = None
    if manager.state.mode == "enabled" and manager.status(old)["availability"] == "current":
        key = unlock(manager, master)
        issue = Issuance(manager, key, manager.current().reveal(key, old), account.users)
    account.publish(updated, issue, promote=True)
    if not no_refresh:
        print_refresh_after_user_change(account.entry)


def preference(
    username: str,
    context: str | None,
    enabled: bool | None,
    dry: bool,
    as_json: bool,
    master: Path | None,
    no_refresh: bool,
) -> None:
    """Report desired and verified deployed policy independently."""
    account = Account(context, username)
    user = account.user
    config = account.config
    evidence = inspect_access(account.entry)
    from sftpwarden.config.access import FTPConfig
    from sftpwarden.runtime.folder_delivery import revision

    live = FTPConfig.model_validate(evidence["ftp"]) if evidence.get("ftp") else None
    requested = user.ftp_enabled if enabled is None else enabled
    plan = review(config, account.users, target=username)
    missing = bool((requested or config.ftp.enable_for_all_users) and plan.missing)
    blockers = list(plan.blockers) if enabled else []
    if (
        enabled
        and live
        and live.transport != "off"
        and (live != config.ftp or evidence.get("ftp_held"))
    ):
        blockers.append("Deploy the reviewed FTP transport first and retry.")
    data = dict(
        username=username,
        account_id=user.account_id,
        individual=requested,
        global_selection=config.ftp.enable_for_all_users,
        requested=requested or config.ftp.enable_for_all_users,
        transport=config.ftp.transport,
        applied_global=live.enable_for_all_users if live else None,
        missing_password=missing,
        **access_fields(
            config,
            user.model_copy(update={"ftp_enabled": requested}),
            evidence,
            delivered=(account.snapshot or revision(account.users)) == evidence["snapshot"]
            if "snapshot" in evidence
            else None,
        ),
        read_only=bool(config.provider.query),
        migration=account.users.schema_version != 3,
    )
    data["blockers"].extend(blockers)
    data["effective"] = data["ftp_effective"]
    if config.ftp.transport == "plain" or (live and live.transport == "plain"):
        from sftpwarden.runtime.ftp import PLAIN_WARNING

        data["warning"] = PLAIN_WARNING
    if dry or enabled is None:
        display(data, as_json)
        return
    if blockers:
        raise ProviderError(" ".join(blockers))
    if config.provider.query or account.users.schema_version != 3:
        raise ProviderError("Use a writable schema v3 provider or provision upstream.")
    updated = user.model_copy(update={"ftp_enabled": enabled})
    if enabled and not as_json and live and live.transport != "off":
        typer.echo(
            "Active transport: " + ("FTPS" if live.transport == "explicit_tls" else "plain FTP")
        )
    issue = None
    if missing and enabled:
        if as_json:
            raise ProviderError("Provide the missing password through an interactive terminal.")
        value = hidden(f"FTP-only password for {username}", twice=True)
        updated = credential(updated, hash_password(value), ftp=True)
        issue = issuance(account.entry, account.users, value, master)
        data["missing_password"] = False
    account.publish(updated, issue)
    if updated != user:
        data["delivered"] = False
        data["phase"] = "pending"
        data["blockers"] = access_fields(config, updated, evidence)["blockers"]
        if as_json and not no_refresh:
            from sftpwarden.cli_commands.workflows import refresh_advice
            from sftpwarden.refresh import refresh_context

            advice = refresh_advice(account.entry)
            if advice:
                data["next_action"] = advice
            else:
                try:
                    refresh_context(account.entry)
                except (SFTPWardenError, OSError):
                    data["next_action"] = (
                        "Provider saved. Refresh failed. Verify delivery and retry."
                    )
                    display(data, True)
                    raise typer.Exit(1) from None
                latest = Account(context, username)
                observed = inspect_access(latest.entry)
                if latest.user == updated:
                    data.update(
                        access_fields(
                            config,
                            updated,
                            observed,
                            delivered=(latest.snapshot or revision(latest.users))
                            == observed["snapshot"]
                            if "snapshot" in observed
                            else None,
                        )
                    )
                    data["effective"] = data["ftp_effective"]
    display(data, as_json)
    if not as_json:
        if not enabled and (
            config.ftp.enable_for_all_users or (live and live.enable_for_all_users)
        ):
            typer.echo("The global FTP selection still applies.")
        if data["requested"] and data["requires_deploy"]:
            typer.echo(
                "Pending deployment. Select plain FTP or explicit FTPS and configure the "
                "network. SFTP remains recommended."
            )
    if not as_json and not no_refresh and updated != user:
        print_refresh_after_user_change(account.entry)


@ftp.command("show")
def ftp_show(username: str, context: Context = None, json_output: Json = False) -> None:
    """Inspect desired and applied selection."""
    preference(username, context, None, True, json_output, None, True)


@ftp.command("enable")
def ftp_enable(
    username: str,
    context: Context = None,
    dry_run: Dry = False,
    json_output: Json = False,
    master_file: Master = None,
    no_refresh: NoRefresh = False,
) -> None:
    """Select optional legacy access, collecting FTP-only credentials if needed."""
    preference(username, context, True, dry_run, json_output, master_file, no_refresh)


@ftp.command("disable")
def ftp_disable(
    username: str,
    context: Context = None,
    dry_run: Dry = False,
    json_output: Json = False,
    no_refresh: NoRefresh = False,
) -> None:
    """Clear individual preference without changing global policy."""
    preference(username, context, False, dry_run, json_output, None, no_refresh)
