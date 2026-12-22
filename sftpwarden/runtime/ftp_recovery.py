"""Preserve public FTPS identity without exporting the operator's key."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sftpwarden.config.access import FTPConfig
from sftpwarden.runtime import ftp
from sftpwarden.utils.errors import RuntimeError

MARKER = "ftps-recovery.json"


def identity(config: FTPConfig) -> dict[str, Any]:
    """Inventory the exact ordered DER certificates mounted for the daemon."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    endpoint = config.advertised_address or ""
    ftp.validate_tls(endpoint)
    certificates = x509.load_pem_x509_certificates(ftp.CERTIFICATE.read_bytes())
    return dict(
        endpoint=endpoint, chain=[cert.fingerprint(hashes.SHA256()).hex() for cert in certificates]
    )


def validate_record(record: Any, endpoint: str | None) -> None:
    """Reject missing or malformed pins even when a replacement is approved."""
    if (
        not isinstance(record, dict)
        or set(record) != {"endpoint", "chain"}
        or record["endpoint"] != endpoint
        or not isinstance(record["chain"], list)
        or not record["chain"]
        or any(
            not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{64}", pin)
            for pin in record["chain"]
        )
    ):
        raise RuntimeError("Invalid FTPS recovery identity.")


def verify(config: FTPConfig, directory: Path) -> Path | None:
    """Keep admission closed until the mounted identity is trusted."""
    marker = directory / MARKER
    if marker.is_symlink():
        raise RuntimeError("Unsafe FTPS recovery marker.")
    if not marker.exists():
        return None
    if not config.tls or config.transport != "explicit_tls":
        raise RuntimeError("Restore the FTPS listener before activation.")
    record = json.loads(marker.read_bytes())
    validate_record(record, config.advertised_address)
    current = identity(config)
    approved = config.tls.recovery_certificate_sha256
    trusted = current["chain"][0] == approved if approved else current == record
    if not trusted:
        raise RuntimeError("FTPS recovery identity changed. Review the replacement certificate.")
    return marker
