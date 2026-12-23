"""Check actual reader capabilities independently of release version strings."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from sftpwarden.services.deploy import CommandRunner

import yaml

from sftpwarden.config import KubernetesMode, SFTPWardenConfig
from sftpwarden.config.global_config import load_global_config
from sftpwarden.contexts import ContextEntry
from sftpwarden.remote.ssh import ssh_base_command
from sftpwarden.render.compose import runtime_image_reference
from sftpwarden.runtime.capabilities import READER
from sftpwarden.services import deployment_upgrade
from sftpwarden.services.image_probe import probe_version
from sftpwarden.utils.errors import RuntimeError

COMMAND = ["python", "-m", "sftpwarden.runtime.capabilities"]
IMPACT = (
    "Schema v3 is forward-only. Upgrade the runtime, watcher and chart before migration. "
    "Rollback requires a matching pre-migration backup."
)


def requirements(schema: int) -> dict[str, str]:
    """Expose the forward-only impact to automation."""
    return {"required_reader": READER, "migration_impact": IMPACT} if schema == 3 else {}


def check_watcher(entry: ContextEntry) -> None:
    """Require evidence for installed local-sync watchers."""
    if not entry.remote or not entry.config:
        return
    from sftpwarden.watcher.upgrade import process_is_current, read_receipt

    watcher = load_global_config().watcher
    if not watcher.installed:
        return
    receipt = read_receipt()
    if not receipt and watcher.activated is not False:
        # A first installation has no upgrade receipt. Its live heartbeat must
        # still identify the actual reader before the first delivery.
        from sftpwarden.utils._version import get_version

        if process_is_current(receipt, get_version()):
            return
    if receipt.get("status") == "complete" and receipt.get("reader") == READER:
        if watcher.activated is False:
            return
        if receipt.get("version") and process_is_current(receipt, receipt["version"]):
            return
    raise RuntimeError("Update and verify the installed watcher before delivering schema v3.")


def check_deployed(entry: ContextEntry, config: SFTPWardenConfig) -> None:
    """Inspect installed readers before changing data on a shared mount."""
    check_watcher(entry)
    try:
        if deployment_upgrade.deployed_version(entry, config=config, capability=True) in (
            None,
            READER,
        ):
            return
    except RuntimeError:
        pass
    raise RuntimeError(
        "Deploy a compatible runtime with the current schema before migrating to v3."
    )


def compose_candidate(entry: ContextEntry, config: SFTPWardenConfig, runner: CommandRunner) -> None:
    """Probe the candidate on the target engine before copying any provider."""

    def execute(command: list[str]) -> str:
        if entry.remote:
            command = [*ssh_base_command(entry.remote), shlex.join(command)]
        result = runner(command, cwd=entry.root)
        if result.returncode:
            raise RuntimeError(
                "Unable to verify the candidate image. Upgrade the runtime before deployment."
            )
        return result.stdout.strip()

    image = runtime_image_reference(config, allow_local_build=not entry.remote)
    if image.local_build:
        execute(["docker", "compose", "-f", config.docker.compose_file, "build", "sftpwarden"])
    elif entry.remote:
        execute(["docker", "pull", image.image])
    else:
        execute(["docker", "compose", "-f", config.docker.compose_file, "pull"])
    if probe_version(execute, image.image, command=COMMAND) != READER:
        raise RuntimeError("Candidate runtime cannot read schema v3.")


def cluster_candidate(config: SFTPWardenConfig) -> None:
    """Test the selected image without credentials, PVCs or provider access."""
    from sftpwarden.services.deploy import helm_chart_reference
    from sftpwarden.services.kubernetes_identity import get_resource, request, write_resource

    if config.kubernetes.mode == KubernetesMode.HELM:
        chart = yaml.safe_load(
            deployment_upgrade.request(
                ["helm", "show", "chart", *helm_chart_reference().command_args()]
            )
        )
        if (
            not isinstance(chart, dict)
            or (chart.get("annotations") or {}).get("sftpwarden.io/reader") != READER
        ):
            raise RuntimeError("Upgrade the Helm chart before deploying schema v3.")
    name = "sftpwarden-reader-" + uuid4().hex
    pod = dict(
        apiVersion="v1",
        kind="Pod",
        metadata=dict(name=name, labels={"sftpwarden.io/probe": name}),
        spec=dict(
            automountServiceAccountToken=False,
            restartPolicy="Never",
            activeDeadlineSeconds=120,
            containers=[
                dict(
                    name="reader",
                    image=runtime_image_reference(config, allow_local_build=False).image,
                    imagePullPolicy="IfNotPresent",
                    command=COMMAND,
                )
            ],
        ),
    )
    try:
        write_resource(config, pod, action="create")
        request(
            config,
            ["wait", "--for=jsonpath={.status.phase}=Succeeded", "pod/" + name, "--timeout=135s"],
        )
        if request(config, ["logs", name]).strip() != READER.encode():
            raise RuntimeError("Candidate cluster runtime cannot read schema v3.")
    finally:
        resource = get_resource(config, "pod", name)
        if resource and resource["metadata"]["labels"].get("sftpwarden.io/probe") == name:
            request(config, ["delete", "pod", name, "--wait=true", "--timeout=45s"])
