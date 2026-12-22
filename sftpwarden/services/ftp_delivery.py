"""Verify deployed listeners before admitting any staged global credential."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from sftpwarden.config import DeployTarget, ProviderType, load_config
from sftpwarden.contexts import ContextEntry
from sftpwarden.providers import provider_from_config
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.refresh import refresh_context
from sftpwarden.runtime.folder_delivery import revision
from sftpwarden.services.access_status import inspect_access, previous_transport
from sftpwarden.services.credential_target import request
from sftpwarden.services.credentials import activation_policy, batch_users
from sftpwarden.services.deployment_upgrade import context_config
from sftpwarden.services.folder_target import FolderTarget, selected_target
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.state_transactions import state_transaction


def _verified(target: FolderTarget, expected: str | None = None) -> dict[str, Any]:
    observed = request(target, "inspect")
    if (
        observed.get("ftp") != target.config.ftp.model_dump()
        or not observed.get("applied")
        or "ftp_users" not in observed
        or (expected and observed.get("snapshot") != expected)
    ):
        raise ProviderError("FTP deployment or provider delivery is unverified. Retry deployment.")
    return observed


def _publish(entry: ContextEntry, plan: dict[str, Any], target: FolderTarget) -> bool:
    """Compare-and-swap a complete generation only after restricted startup."""
    config = target.config
    manager = manager_for(entry)
    batch = manager.state.batch
    if (
        not batch
        or batch.operation != plan.get("operation")
        or batch.policy != activation_policy(config)
    ):
        raise ProviderError("FTP activation is stale. Review the project before retrying.")
    provider = provider_from_config(entry.root, config)
    users = require_configured_schema(provider)
    current = revision(users)
    observed = _verified(target, current)
    if current == batch.target:
        return False
    if current != batch.source or not batch.verifiers:
        raise ProviderError("Provider changed before FTP publication.")
    if not observed.get("ftp_held"):
        request(target, "withdraw-ftp", ftp=config.ftp.model_dump())
        if not _verified(target, current).get("ftp_held"):
            raise ProviderError("Could not verify restricted FTP admission.")
    replacement = batch_users(users, batch)
    if (
        revision(replacement) != batch.target
        or load_config(entry.config) != config
        or manager.target.read() != manager.raw
    ):
        raise ProviderError("FTP generation changed before publication.")
    provider.replace_if_unchanged(users, replacement)
    if revision(provider.read()) != batch.target:
        raise ProviderError("Incomplete FTP publication. Inspect provider delivery.")
    return True


def _admit(entry: ContextEntry, plan: dict[str, Any], target: FolderTarget) -> None:
    config = target.config
    manager = manager_for(entry) if entry.config and config.ftp.enable_for_all_users else None
    batch = manager.state.batch if manager else None
    if manager and (
        not batch
        or batch.operation != plan.get("operation")
        or batch.policy != activation_policy(config)
    ):
        raise ProviderError("Pending activation changed. Review before retrying.")
    observed = _verified(target, batch.target if batch else None)
    if batch and revision(provider_from_config(entry.root, config).read()) != batch.target:
        raise ProviderError("Provider changed during FTP delivery.")
    expected = request(
        target,
        "release-ftp",
        ftp=config.ftp.model_dump(),
        snapshot=observed["snapshot"],
        previous=batch.source if batch else None,
    )
    receipt = _verified(target, observed["snapshot"])
    if (
        receipt.get("ftp_held")
        or receipt["ftp_users"] != expected["ftp_users"]
        or (batch and sorted(plan["affected"]) != receipt["ftp_users"])
    ):
        raise ProviderError("FTP admission receipt does not match the reviewed generation.")
    if manager and batch:
        if batch.proposed:
            manager.state.vault = batch.proposed
            for name in batch.identities:
                manager.state.withdrawn.pop(name, None)
        manager.state.batch = None
        manager.commit("ftp-activation", operation=batch.operation)
    plan.update(
        phase="applied", requires_deploy=False, delivered=True, admitted=len(receipt["ftp_users"])
    )


def deliver(entry: ContextEntry, plan: dict[str, Any] | None, deploy: Callable[[], str]) -> str:
    """Keep revocation ahead of removal and completion behind verified delivery."""
    config = context_config(entry)
    if config.ftp.transport == "off":
        previous = inspect_access(entry)
        if not previous and previous_transport(entry).get("ftp_transport", "off") != "off":
            raise ProviderError(
                "Cannot verify FTP withdrawal. Restore administrative access and retry."
            )
        if previous.get("ftp", {}).get("transport", "off") != "off":
            request(selected_target(entry), "withdraw-ftp", ftp=previous["ftp"])
        result = deploy()
        if previous.get("ftp", {}).get("transport", "off") != "off":
            receipt = _verified(selected_target(entry))
            if receipt["ftp_users"]:
                raise ProviderError("FTP withdrawal is incomplete.")
            if plan is not None:
                plan.update(phase="applied", requires_deploy=False, delivered=True, admitted=0)
        return result
    if (
        not plan
        or plan.get("context") != entry.name
        or plan.get("policy") != activation_policy(config)
    ):
        raise ProviderError("FTP configuration changed after preflight.")
    if (
        config.provider.type == ProviderType.SQLITE
        and config.deploy.target == DeployTarget.COMPOSE
        and not entry.remote
        and config.ftp.enable_for_all_users
        and plan.get("missing")
    ):
        from sftpwarden.security.sql_credentials import prepare_sqlite_state

        prepare_sqlite_state(Path(entry.root), provision=True)
    result = deploy()
    target = selected_target(entry)
    if activation_policy(target.config) != plan["policy"]:
        raise ProviderError("FTP project changed during deployment.")
    if entry.config and config.ftp.enable_for_all_users:
        with state_transaction(Path(entry.config)):
            published = _publish(entry, plan, target)
        if published:
            if target.cluster or entry.remote:
                result = deploy()
            else:
                refresh_context(entry)
    with target.lock():
        _admit(entry, plan, target)
    return result


def probe_bindings(entry: ContextEntry, command: list[str]) -> list[str]:
    """Reserve new ports only for the lifetime of the candidate preflight container."""
    import shlex

    from sftpwarden.config.access import FTPConfig

    config = context_config(entry)
    if config.ftp.transport == "off":
        return command
    live = FTPConfig.model_validate(inspect_access(entry).get("ftp", {}))
    existing = {p for _, p in live.ports()} if live.host == config.ftp.host else set()
    host = config.ftp.host or ""
    if ":" in host:
        host = f"[{host}]"
    flags = []
    for _, port in config.ftp.ports():
        if port not in existing:
            flags.extend(["--publish", f"{host}:{port}:{port}"])
    if entry.remote:
        before, after = command[-1].rsplit(" --entrypoint ", 1)
        return [*command[:-1], before + " " + shlex.join(flags) + " --entrypoint " + after]
    index = command.index("--entrypoint")
    return [*command[:index], *flags, *command[index:]]
