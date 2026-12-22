"""Global FTP preflight and fencing before joint runtime admission."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

import typer

from sftpwarden.cli_commands.manager_input import hidden, unlock
from sftpwarden.config import SFTPWardenConfig, load_config, write_config
from sftpwarden.contexts import ContextEntry
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.services.credential_target import deployed
from sftpwarden.services.credentials import compare_source, review, stage_global
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.state_transactions import state_transaction


def configure(
    entry: ContextEntry,
    original: SFTPWardenConfig,
    desired: SFTPWardenConfig,
    *,
    yes: bool,
    dry: bool = False,
    deploy: bool = False,
    quiet: bool = False,
) -> dict[str, Any]:
    """Collect all prompts outside locks and publish only private intent."""
    path = Path(entry.config)
    provider = provider_from_config(entry.root, original)
    users = require_configured_schema(provider)
    live = deployed(entry)
    applied = original.model_copy(update={"ftp": live}) if live else None
    plan = review(desired, users, applied)
    result = asdict(plan)
    if desired.ftp.transport == "plain":
        from sftpwarden.runtime.ftp import PLAIN_WARNING

        result["warning"] = PLAIN_WARNING
    if dry:
        return result
    if not quiet and desired.ftp.transport == "plain":
        typer.echo(PLAIN_WARNING)
    global_on = desired.ftp.enable_for_all_users
    if global_on and plan.blockers:
        raise ProviderError(" ".join(plan.blockers))
    manager = manager_for(entry)
    batch = manager.state.batch
    current = bool(batch and batch.snapshot == plan.revision)
    values: dict[str, str] = {}
    key = None
    if global_on and not current:
        if plan.missing and yes:
            raise ProviderError("Missing FTP credentials. Run interactive activation first.")
        if not quiet:
            typer.echo(
                f"Selected {len(plan.affected)} accounts. Missing credentials: {len(plan.missing)}."
            )
        for name in plan.missing:
            values[name] = hidden(f"FTP-only password for {name}", twice=True)
        if values and manager.state.mode == "enabled":
            key = unlock(manager)
    with state_transaction(path):
        compare_source(path, original, provider, users)
        if deployed(entry) != live:
            raise ProviderError("Deployment changed during FTP review.")
        if global_on and not current:
            stage_global(manager, key, desired, users, plan, values)
        if not deploy and original != desired:
            write_config(path, desired)
        if not global_on and batch:
            manager.state.batch = None
            manager.commit("ftp-activation", outcome="cancelled")
    if not deploy and not quiet:
        typer.echo(
            "FTP preference saved. No listener or new global access is active. "
            "Configure transport and deploy with a compatible runtime."
        )
    return result


def deploy_check(entry: ContextEntry, *, dry_run: bool, unattended: bool) -> dict[str, Any] | None:
    """Keep deployment blocked until managed transport delivery is available."""
    if not entry.config:
        return None
    config = load_config(entry.config)
    if config.ftp.transport == "off" and not config.ftp.enable_for_all_users:
        return None
    plan = configure(
        entry, config, config, yes=unattended, dry=dry_run, deploy=True, quiet=unattended
    )
    if not dry_run and config.ftp.transport != "off":
        raise ProviderError(
            "FTP admission via managed deployment is pending W6. Staged credentials remain private."
        )
    if dry_run and not unattended:
        typer.echo(f"FTP preflight: {plan}")
    return plan
