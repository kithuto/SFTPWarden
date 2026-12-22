"""Declarative access settings. No filesystem or network effects."""

from __future__ import annotations

import ipaddress
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from sftpwarden.utils.validation import validate_relative_safe_path

FolderId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Port = Annotated[int, Field(strict=True, ge=1, le=65535)]


class SharedFolder(BaseModel):
    """Define one relative writable directory within a managed root."""

    model_config = ConfigDict(extra="forbid")
    upload_dir: str = Field(max_length=255)
    generation: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$", exclude_if=lambda v: v is None
    )

    def reference(self, name: str) -> str:
        """Bind reused names to one specific generation within a v3 field."""
        return "@" + self.generation if self.generation else name

    @field_validator("upload_dir")
    @classmethod
    def validate_path(cls, value: str) -> str:
        """Reject ambiguous path segments before resolving membership."""
        validate_relative_safe_path(value, field_name="upload_dir")
        if (
            "\\" in value
            or ":" in value
            or not value.isprintable()
            or any(part != part.strip() or part.endswith(".") for part in value.split("/"))
        ):
            raise ValueError("Unsafe or ambiguous shared path.")
        return value


class FTPReferences(BaseModel):
    """Identify the certificate chain and key without storing PEM material."""

    model_config = ConfigDict(extra="forbid")
    certificate_ref: str
    private_key_ref: str
    recovery_certificate_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )

    @field_validator("certificate_ref", "private_key_ref")
    @classmethod
    def check_reference(cls, value: str) -> str:
        """Allow only safe path or Secret references."""
        if not re.fullmatch(r"/?[a-zA-Z0-9_./-]+", value):
            raise ValueError("Expected a file or Secret reference.")
        validate_relative_safe_path(value.removeprefix("/"), field_name="TLS reference")
        return value


class FTPConfig(BaseModel):
    """Describe the desired compatibility listener independently of grants."""

    model_config = ConfigDict(extra="forbid")
    enable_for_all_users: StrictBool = False
    transport: Literal["off", "plain", "explicit_tls"] = "off"
    host: str | None = None
    port: Port | None = None
    passive_min_port: Port | None = None
    passive_max_port: Port | None = None
    advertised_address: str | None = None
    tls: FTPReferences | None = None

    @field_validator("host", "advertised_address")
    @classmethod
    def check_address(cls, value: str | None) -> str | None:
        """Validate an address without performing a network lookup."""
        if value is not None:
            try:
                ipaddress.ip_address(value)
            except ValueError:
                if (
                    len(value) > 253
                    or re.fullmatch(r"[0-9.]+", value)
                    or any(
                        not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                        for label in value.split(".")
                    )
                ):
                    raise ValueError("Invalid FTP address.") from None
            if "%" in value:
                raise ValueError("Scoped addresses are unsupported.")
        return value

    @model_validator(mode="after")
    def check_transport(self) -> FTPConfig:
        """Require a complete and consistent deployment request."""
        if (self.transport == "explicit_tls") != (self.tls is not None):
            raise ValueError("TLS references are required exclusively for explicit_tls.")
        low, high = self.passive_min_port, self.passive_max_port
        if self.transport != "off" and None in (
            self.host,
            self.port,
            low,
            high,
            self.advertised_address,
        ):
            raise ValueError("FTP requires host, port, passive range and advertised address.")
        if (low is None) != (high is None) or (low and high and low > high):
            raise ValueError("Invalid FTP passive range.")
        if self.port and self.in_passive_range(self.port):
            raise ValueError("FTP control and passive ports overlap.")
        return self

    def in_passive_range(self, port: int) -> bool:
        """Return whether a port falls within the advertised passive range."""
        return (
            self.passive_min_port is not None
            and self.passive_max_port is not None
            and self.passive_min_port <= port <= self.passive_max_port
        )

    def validate_publication(self) -> None:
        """Check published endpoints before generating any platform resources."""
        if self.transport == "off":
            return
        host = ipaddress.ip_address(self.host or "")
        if host.is_multicast or getattr(host, "ipv4_mapped", None):
            raise ValueError("Invalid FTP bind address.")
        if self.port == 22 or self.in_passive_range(22):
            raise ValueError("FTP and OpenSSH ports overlap.")
        if (self.passive_max_port or 0) - (self.passive_min_port or 0) >= 64:
            raise ValueError("FTP supports at most 64 contiguous passive ports.")
        try:
            address = ipaddress.ip_address(self.advertised_address or "")
        except ValueError:
            return  # DNS names are resolved inside the candidate runtime.
        if (
            address.version != host.version
            or address.is_multicast
            or address.is_unspecified
            or getattr(address, "ipv4_mapped", None)
        ):
            raise ValueError("Invalid FTP advertised address for the selected family.")

    def ports(self) -> list[tuple[str, int]]:
        """Return the control and data ports in stable publication order."""
        if self.transport == "off":
            return []
        if not self.port or not self.passive_min_port or not self.passive_max_port:
            raise ValueError("Incomplete FTP network configuration.")
        self.validate_publication()
        return [
            ("ftp", self.port),
            *[(f"pasv-{p}", p) for p in range(self.passive_min_port, self.passive_max_port + 1)],
        ]
