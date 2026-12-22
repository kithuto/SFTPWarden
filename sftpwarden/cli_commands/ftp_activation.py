"""Global FTP preflight and fencing before joint runtime admission."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

import typer

from sftpwarden.cli_commands.manager_input import hidden, unlock
from sftpwarden.config import (
    DeployTarget,
    KubernetesMode,
    ProviderType,
    SFTPWardenConfig,
    load_config,
    write_config,
)
from sftpwarden.contexts import ContextEntry
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.services.credential_target import deployed
from sftpwarden.services.credentials import activation_policy, compare_source, review, stage_global
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.utils.errors import ProviderError, SFTPWardenError
from sftpwarden.utils.state_transactions import state_transaction


def confirm_plain(*, accepted: bool, unattended: bool) -> None:
    """Never infer acceptance of cleartext passwords from general confirmation."""
    from sftpwarden.cli_commands.manager_input import terminal

    if not accepted and (
        unattended
        or not terminal()
        or not typer.confirm("Accept unencrypted FTP for this deployment?", default=False)
    ):
        raise ProviderError(
            "Plain FTP exposes credentials. Explicitly confirm with --accept-plain-ftp."
        )


def configure(
    entry: ContextEntry,
    original: SFTPWardenConfig,
    desired: SFTPWardenConfig,
    *,
    yes: bool,
    dry: bool = False,
    deploy: bool = False,
    quiet: bool = False,
    accept_plain: bool = False,
) -> dict[str, Any]:
    """Collect all prompts outside locks and publish only private intent."""
    path = Path(entry.config)
    provider = provider_from_config(entry.root, original)
    users = require_configured_schema(provider)
    live = deployed(entry)
    applied = original.model_copy(update={"ftp": live}) if live else None
    plan = review(desired, users, applied)
    result = asdict(plan)
    result.update(
        requires_deploy=desired.ftp != live,
        phase="preview" if dry else "pending",
        context=entry.name,
        policy=activation_policy(desired),
    )
    if (
        desired.ftp.enable_for_all_users
        and plan.missing
        and (
            desired.provider.type not in {ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE}
            or (
                desired.provider.type == ProviderType.SQLITE
                and (entry.remote or desired.deploy.target.value == "kubernetes")
            )
        )
    ):
        result["blockers"] = (
            *plan.blockers,
            "Provision missing FTP credentials upstream before global activation.",
        )
    if desired.ftp.transport == "plain":
        from sftpwarden.runtime.ftp import PLAIN_WARNING

        result["warning"] = PLAIN_WARNING
    if dry:
        return result
    if (
        deploy
        and desired.ftp.transport != "off"
        and not yes
        and not quiet
        and (not live or live.transport == "off")
    ):
        from sftpwarden.cli_commands.config import choose_transport
        from sftpwarden.cli_commands.manager_input import terminal

        if terminal() and choose_transport(desired.ftp.transport) != desired.ftp.transport:
            raise ProviderError("Set the selected transport with 'config ftp' before deploying.")
    if not quiet and desired.ftp.transport == "plain":
        typer.echo(PLAIN_WARNING)
    if desired.ftp.transport == "plain" and (not live or live.transport != "plain"):
        confirm_plain(accepted=accept_plain, unattended=yes)
    global_on = desired.ftp.enable_for_all_users
    if (
        global_on
        and result["blockers"]
        and (desired.ftp.transport != "off" or original.ftp.transport == "off")
    ):
        raise ProviderError(" ".join(result["blockers"]))
    if not global_on or (desired.ftp.transport == "off" and original.ftp.transport != "off"):
        with state_transaction(path):
            compare_source(path, original, provider, users)
            if deployed(entry) != live:
                raise ProviderError("Deployment changed during FTP review.")
            if not deploy and original != desired:
                write_config(path, desired)
            if not global_on:
                try:
                    manager = manager_for(entry)
                    manager.reconcile_batch(users, keep_conflicts=True)
                    if manager.state.batch:
                        result["next_action"] = (
                            "Review conflicting credentials with "
                            "'context password-manager resolve-batch --dry-run'."
                        )
                except (SFTPWardenError, OSError):
                    result["next_action"] = (
                        "Check the password manager for interrupted FTP issuance before reuse."
                    )
        if not quiet:
            if not deploy and desired.ftp.transport == "off" and original.ftp.transport != "off":
                typer.echo("Deploy to revoke FTP and remove the listener.")
            elif not deploy:
                typer.echo("FTP preference saved. Deploy to apply the change. SFTP is recommended.")
            if "next_action" in result:
                typer.echo(result["next_action"])
        return result
    manager = manager_for(entry)
    batch = manager.state.batch
    from sftpwarden.runtime.folder_delivery import revision

    current = bool(
        batch
        and (
            batch.snapshot == plan.revision
            or (
                deploy
                and batch.policy == result["policy"]
                and revision(users) in (batch.source, batch.target)
                and (live == desired.ftp or (live is None and revision(users) == batch.target))
            )
        )
    )
    if deploy and batch and batch.verifiers and not current:
        raise ProviderError(
            "Staged FTP inputs changed. Review global selection again before deployment."
        )
    values: dict[str, str] = {}
    key = None
    if not current:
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
        if not deploy and desired.ftp.transport == "off" and not plan.missing:
            if batch:
                manager.reconcile_batch(users, keep_conflicts=True)
        elif not current:
            stage_global(manager, key, desired, users, plan, values)
        if not deploy and original != desired:
            write_config(path, desired)
    if manager.state.batch:
        result["operation"] = manager.state.batch.operation
    if not deploy and not quiet:
        typer.echo(
            "FTP preference saved. Running access is unchanged. "
            "Deploy to apply transport and global changes. SFTP is recommended."
        )
    return result


def deploy_check(
    entry: ContextEntry,
    *,
    dry_run: bool,
    unattended: bool,
    accept_plain: bool = False,
    kubernetes_mode: KubernetesMode | None = None,
) -> dict[str, Any] | None:
    """Review remote-only settings on the authority, never copy its TLS files."""
    if not entry.config:
        if not entry.remote:
            return None
        from sftpwarden.runtime.ftp import PLAIN_WARNING
        from sftpwarden.services.deployment_upgrade import context_config

        config = context_config(entry)
        if not dry_run and not unattended and config.ftp.transport != "off":
            from sftpwarden.cli_commands.config import choose_transport
            from sftpwarden.cli_commands.manager_input import terminal

            live = deployed(entry)
            if (
                (not live or live.transport == "off")
                and terminal()
                and (choose_transport(config.ftp.transport) != config.ftp.transport)
            ):
                raise ProviderError(
                    "Configure the selected transport on the remote host before deploying."
                )
        if config.ftp.transport == "plain":
            if not unattended:
                typer.echo(PLAIN_WARNING)
            if not dry_run:
                confirm_plain(accepted=accept_plain, unattended=unattended)
        return dict(
            context=entry.name,
            transport=config.ftp.transport,
            policy=activation_policy(config),
            phase="preview" if dry_run else "pending",
            **({"warning": PLAIN_WARNING} if config.ftp.transport == "plain" else {}),
        )
    from sftpwarden.services.access_status import previous_transport

    config = load_config(entry.config)
    removing = (
        config.ftp.transport == "off"
        and previous_transport(entry).get("ftp_transport", "off") != "off"
    )
    if (
        kubernetes_mode is not None
        and (
            config.deploy.target != DeployTarget.KUBERNETES
            or config.kubernetes.mode != kubernetes_mode
        )
        and (config.ftp.transport != "off" or removing)
    ):
        raise ProviderError(
            "The FTP deployment target or Kubernetes mode differs from the selected command. "
            "Use the configured deployment or review the project settings first."
        )
    if config.ftp.transport == "off":
        if not config.ftp.enable_for_all_users and not removing:
            return None
        return dict(
            context=entry.name,
            transport="off",
            phase="preview" if dry_run else "pending",
            requires_deploy=True,
            desired_global=config.ftp.enable_for_all_users,
            withdraw=removing,
        )
    plan = configure(
        entry,
        config,
        config,
        yes=unattended,
        dry=dry_run,
        deploy=True,
        quiet=unattended,
        accept_plain=accept_plain,
    )
    if dry_run and not unattended:
        typer.echo(f"FTP preflight: {plan}")
    return plan
