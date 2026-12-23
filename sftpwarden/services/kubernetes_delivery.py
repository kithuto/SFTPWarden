"""Private, immutable Kubernetes inputs for both deployment modes."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.render.kubernetes import (
    TEXT_SYNC_PROVIDER_TYPES,
    bootstrap_name,
    kubernetes_resource_name,
    kubernetes_runtime_config,
    provider_bootstrap_text,
    tls_sources,
)
from sftpwarden.runtime.ftp import validate_material
from sftpwarden.services import kubernetes_identity as cluster
from sftpwarden.utils.errors import ProviderError


def _value(secret: dict[str, Any] | None, key: str) -> bytes:
    try:
        if secret:
            return base64.b64decode(secret["data"][key], validate=True)
    except (ValueError, TypeError, KeyError):
        pass
    raise ProviderError("Required Kubernetes Secret or key unavailable.")


def prepare_inputs(config: SFTPWardenConfig, root: str | Path | None) -> str:
    """Check FTPS and create the reviewed provider generation through stdin only."""
    if config.ftp.transport != "off":
        from sftpwarden.render.kubernetes import kubernetes_manifests

        service = next(
            item for item in kubernetes_manifests(config, root) if item["kind"] == "Service"
        )
        # Let the selected API server enforce its own NodePort range and allocation.
        cluster.request(
            config, ["apply", "--dry-run=server", "-f", "-"], json.dumps(service).encode()
        )
    material = [
        _value(cluster.get_resource(config, "secret", name), key)
        for _, name, key in tls_sources(config)
    ]
    if material:
        validate_material(config.ftp.advertised_address or "", material[0], material[1])
    if config.provider.type not in TEXT_SYNC_PROVIDER_TYPES:
        return ""
    if not root:
        raise ProviderError("A local provider is required for private bootstrap.")
    content = provider_bootstrap_text(config, root).encode()
    name = bootstrap_name(config, root, content=content)
    key = Path(kubernetes_runtime_config(config).provider.path).name
    release = kubernetes_resource_name(config.kubernetes.release)
    pod = cluster.get_resource(config, "pod", release + "-0") or {}
    volumes = pod.get("spec", {}).get("volumes", [])
    prior = next((v["secret"]["secretName"] for v in volumes if v["name"] == "bootstrap"), "")
    previous = b""
    if prior and prior != name:
        old = cluster.get_resource(config, "secret", prior)
        raw = _value(old, key)
        if (
            not old
            or not old.get("immutable")
            or bootstrap_name(config, root, content=raw) != prior
        ):
            raise ProviderError("Cannot verify the previous provider Secret.")

        previous = hashlib.sha256(raw).hexdigest().encode()
    current = cluster.get_resource(config, "secret", name)
    if current:
        if (
            not current.get("immutable")
            or _value(current, key) != content
            or (previous and _value(current, "previous") != previous)
        ):
            raise ProviderError("Conflicting provider Secret or stale delivery revision.")
        return name
    cluster.write_resource(
        config,
        dict(
            apiVersion="v1",
            kind="Secret",
            type="sftpwarden.io/provider",
            immutable=True,
            metadata=dict(
                name=name,
                namespace=config.kubernetes.namespace,
                labels={"sftpwarden.io/provider": release},
                annotations={"sftpwarden.io/previous": prior},
            ),
            data={
                key: base64.b64encode(content).decode(),
                "previous": base64.b64encode(previous).decode(),
            },
        ),
        action="create",
    )
    return name


def retire_inputs(config: SFTPWardenConfig, current: str) -> None:
    """Remove only unreferenced CLI revisions after verified replacement."""
    if not current:
        return
    release = kubernetes_resource_name(config.kubernetes.release)
    selector = "sftpwarden.io/provider=" + release
    names = (
        cluster.request(config, ["get", "secrets", "-l", selector, "-o", "name"])
        .decode()
        .splitlines()
    )
    if len(names) <= 2:
        return
    active = cluster.get_resource(config, "secret", current)
    if not active or active.get("type") != "sftpwarden.io/provider":
        raise ProviderError("Cannot establish ownership of the active bootstrap revision.")
    keep = {current, active["metadata"].get("annotations", {}).get("sftpwarden.io/previous")}
    workloads = cluster.request(
        config,
        ["get", "pods,statefulsets,deployments,replicasets,daemonsets,jobs,cronjobs", "-o", "json"],
    )
    for item in names:
        name = item.removeprefix("secret/")
        if name in keep or json.dumps(name).encode() in workloads:
            continue
        secret = cluster.get_resource(config, "secret", name)
        if (
            not secret
            or not secret.get("immutable")
            or secret.get("type") != "sftpwarden.io/provider"
        ):
            continue
        meta = secret["metadata"]
        if meta.get("labels", {}).get("sftpwarden.io/provider") != release or meta.get(
            "ownerReferences"
        ):
            continue
        key = Path(kubernetes_runtime_config(config).provider.path).name
        if (
            key not in secret["data"]
            or bootstrap_name(config, None, content=_value(secret, key)) != name
        ):
            continue
        options = dict(
            apiVersion="v1",
            kind="DeleteOptions",
            preconditions=dict(uid=meta["uid"], resourceVersion=meta["resourceVersion"]),
        )
        cluster.request(
            config,
            [
                "delete",
                "--raw",
                f"/api/v1/namespaces/{config.kubernetes.namespace}/secrets/{name}",
                "-f",
                "-",
            ],
            json.dumps(options).encode(),
        )
