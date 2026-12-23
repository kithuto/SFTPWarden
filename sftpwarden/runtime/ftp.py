"""Frozen, passive-only vsftpd configuration and bounded listener checks."""

from __future__ import annotations

import ipaddress
import os
import socket
import ssl
import stat
from datetime import UTC, datetime
from pathlib import Path

from sftpwarden.config.access import FTPConfig
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import atomic_bytes

CONFIG = Path("/run/sftpwarden/vsftpd.conf")
CERTIFICATE = Path("/run/sftpwarden-tls/tls.crt")
PRIVATE_KEY = Path("/run/sftpwarden-tls/tls.key")
PLAIN_WARNING = "Warning: plain FTP transmits passwords and data without encryption."


def validate_tls(endpoint: str) -> None:
    """Check mounted material before the daemon can use it, including SAN and validity."""
    try:
        for path in (CERTIFICATE, PRIVATE_KEY):
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid
                or info.st_mode & (0o077 if path == PRIVATE_KEY else 0o022)
                or not os.statvfs(path).f_flag & os.ST_RDONLY
            ):
                raise ValueError
        validate_material(endpoint, CERTIFICATE.read_bytes(), PRIVATE_KEY.read_bytes())
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(CERTIFICATE, PRIVATE_KEY)
    except Exception:
        raise RuntimeError(
            "FTPS requires a protected certificate chain and key for the advertised endpoint."
        ) from None


def validate_material(endpoint: str, certificate: bytes, private: bytes) -> None:
    """Check a certificate and matching key without persisting Kubernetes Secrets."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    try:
        chain = x509.load_pem_x509_certificates(certificate)
        now = datetime.now(UTC)
        if not chain or any(
            not cert.not_valid_before_utc <= now < cert.not_valid_after_utc for cert in chain
        ):
            raise ValueError
        for leaf, issuer in zip(chain, chain[1:], strict=False):
            leaf.verify_directly_issued_by(issuer)
        names = chain[0].extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        try:
            address = ipaddress.ip_address(endpoint)
        except ValueError:
            if endpoint.casefold() not in {
                name.casefold() for name in names.get_values_for_type(x509.DNSName)
            }:
                raise ValueError from None
        else:
            if address not in names.get_values_for_type(x509.IPAddress):
                raise ValueError
        key = serialization.load_pem_private_key(private, password=None)
        if key.public_key() != chain[0].public_key():
            raise ValueError
    except Exception:
        raise RuntimeError(
            "FTPS requires a protected certificate chain and key for the advertised endpoint."
        ) from None


def ipv6(ftp: FTPConfig) -> bool:
    """Select one family per deployment. Bind the host address at publication."""
    return ":" in (ftp.host or "")


def render(ftp: FTPConfig) -> str:
    """Reject ambiguous passive routing and keep all paths independent of provider data."""
    if ftp.transport == "off" or ftp.port == 22 or ftp.in_passive_range(22):
        raise RuntimeError("FTP listener is disabled or conflicts with OpenSSH.")
    endpoint = ftp.advertised_address or ""
    family = socket.AF_INET6 if ipv6(ftp) else socket.AF_INET
    try:
        address = socket.getaddrinfo(endpoint, None, family, socket.SOCK_STREAM)[0][4][0]
        if (
            ipaddress.ip_address(address).is_unspecified
            or ipaddress.ip_address(address).is_multicast
        ):
            raise ValueError
    except (OSError, ValueError, IndexError):
        raise RuntimeError("Invalid advertised FTP address for the deployment family.") from None
    settings = [
        "listen=NO" if ipv6(ftp) else "listen=YES",
        "listen_ipv6=YES" if ipv6(ftp) else "listen_ipv6=NO",
        f"listen_port={ftp.port}",
        "background=NO",
        "anonymous_enable=NO",
        "local_enable=YES",
        "pam_service_name=sftpwarden",
        "chroot_local_user=YES",
        "secure_chroot_dir=/var/empty",
        "write_enable=YES",
        "file_open_mode=0660",
        "local_umask=0007",
        "chmod_enable=NO",
        "port_enable=NO",
        "pasv_enable=YES",
        "pasv_promiscuous=NO",
        f"pasv_min_port={ftp.passive_min_port}",
        f"pasv_max_port={ftp.passive_max_port}",
        "lock_upload_files=NO",
        "log_ftp_protocol=NO",
        "xferlog_enable=NO",
        "max_clients=64",
        "max_per_ip=32",
        "idle_session_timeout=300",
        "accept_timeout=30",
        "data_connection_timeout=120",
        "cmds_denied=SITE,PORT,EPRT,ALLO,SMNT" + (",PASV" if ipv6(ftp) else ""),
    ]
    if not ipv6(ftp):
        settings.append(f"pasv_address={address}")
    if ftp.transport == "explicit_tls":
        validate_tls(endpoint)
        settings.extend(
            [
                "ssl_enable=YES",
                "implicit_ssl=NO",
                "force_local_logins_ssl=YES",
                "force_local_data_ssl=YES",
                "require_ssl_reuse=YES",
                f"rsa_cert_file={CERTIFICATE}",
                f"rsa_private_key_file={PRIVATE_KEY}",
            ]
        )
    else:
        settings.append("ssl_enable=NO")
    return "\n".join(settings) + "\n"


def prepare(ftp: FTPConfig) -> list[str] | None:
    """Never start or probe a compatibility service unless explicitly configured."""
    if ftp.transport == "off":
        CONFIG.unlink(missing_ok=True)
        return None
    atomic_bytes(CONFIG, render(ftp).encode())
    return ["/usr/sbin/vsftpd", str(CONFIG)]


def accepting(port: int, v6: bool, tls: bool) -> bool:
    """Check the greeting and explicit TLS negotiation without sending a username."""
    try:
        with socket.create_connection(("::1" if v6 else "127.0.0.1", port), timeout=1) as stream:
            if not stream.recv(512).startswith(b"220 "):
                return False
            if tls:
                stream.sendall(b"AUTH TLS\r\n")
                if not stream.recv(512).startswith(b"234 "):
                    return False
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE  # noqa: S323 - exact leaf pin below
                with context.wrap_socket(stream) as protected:
                    expected = CERTIFICATE.read_text().split("-----END CERTIFICATE-----", 1)[0]
                    return protected.getpeercert(binary_form=True) == ssl.PEM_cert_to_DER_cert(
                        expected + "-----END CERTIFICATE-----"
                    )
            return True
    except (OSError, ValueError):
        return False
