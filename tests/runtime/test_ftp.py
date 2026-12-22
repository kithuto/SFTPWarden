"""Transport policy, offline certificate validation and bounded control probes."""

from __future__ import annotations

import ipaddress
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sftpwarden.config.access import FTPConfig
from sftpwarden.runtime import ftp
from sftpwarden.utils.errors import RuntimeError


def settings(**kw):
    return FTPConfig(
        **(
            dict(
                host="127.0.0.1",
                port=2121,
                passive_min_port=40000,
                passive_max_port=40007,
                advertised_address="127.0.0.1",
                transport="plain",
            )
            | kw
        )
    )


def test_modes_and_passive_limits(tmp_path, monkeypatch):
    path = tmp_path / "ftp.conf"
    monkeypatch.setattr(ftp, "CONFIG", path)
    assert ftp.prepare(settings()) == ["/usr/sbin/vsftpd", str(path)]
    values = dict(line.split("=", 1) for line in path.read_text().splitlines())
    assert (
        values.items()
        >= dict(
            listen="YES",
            listen_ipv6="NO",
            listen_port="2121",
            ssl_enable="NO",
            pasv_address="127.0.0.1",
            pasv_min_port="40000",
            pasv_max_port="40007",
            pasv_promiscuous="NO",
            port_enable="NO",
            anonymous_enable="NO",
            max_clients="64",
            max_per_ip="32",
            idle_session_timeout="300",
            accept_timeout="30",
            data_connection_timeout="120",
            chmod_enable="NO",
            chroot_local_user="YES",
            pam_service_name="sftpwarden",
            local_umask="0007",
            file_open_mode="0660",
        ).items()
    )
    assert ftp.prepare(FTPConfig()) is None and not path.exists()
    for cfg in (
        FTPConfig(),
        settings(port=22),
        settings(passive_min_port=22, passive_max_port=22),
        settings(advertised_address="0.0.0.0"),
        settings(advertised_address="224.0.0.1"),
    ):
        with pytest.raises(RuntimeError):
            ftp.render(cfg)
    v6 = ftp.render(settings(host="::", advertised_address="::1"))
    assert "listen=NO\nlisten_ipv6=YES" in v6 and "pasv_address" not in v6
    assert ",PASV\n" in v6


@pytest.fixture
def material(tmp_path, monkeypatch):
    chain, private = tmp_path / "chain", tmp_path / "key"
    monkeypatch.setattr(ftp, "CERTIFICATE", chain)
    monkeypatch.setattr(ftp, "PRIVATE_KEY", private)
    flags = SimpleNamespace(f_flag=1)
    monkeypatch.setattr(ftp, "os", SimpleNamespace(ST_RDONLY=1, statvfs=lambda path: flags))
    original = Path.lstat

    def info(path):
        if path in (chain, private):
            return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600)
        return original(path)

    monkeypatch.setattr(Path, "lstat", info)
    private.touch(mode=0o600)
    key = ec.generate_private_key(ec.SECP256R1())
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)

    def write(*, expired=False, mismatch=False):
        public = (
            ec.generate_private_key(ec.SECP256R1()).public_key() if mismatch else key.public_key()
        )
        leaf = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .serial_number(42)
            .public_key(public)
            .not_valid_before(now - timedelta(days=2))
            .not_valid_after(now + timedelta(days=-1 if expired else 1))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("test.invalid"),
                        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    ]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        chain.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        return leaf.public_bytes(serialization.Encoding.DER)

    try:
        yield write, flags
    finally:
        private.unlink(missing_ok=True)
        chain.unlink(missing_ok=True)


def test_ftps_identity_material_and_no_downgrade(material):
    write, flags = material
    cfg = settings(
        transport="explicit_tls", tls=dict(certificate_ref="chain", private_key_ref="key")
    )
    write()
    ftp.validate_tls("TEST.invalid")
    settings_text = ftp.render(cfg)
    for option in (
        "ssl_enable",
        "force_local_logins_ssl",
        "force_local_data_ssl",
        "require_ssl_reuse",
    ):
        assert option + "=YES" in settings_text
    for name in ("other.invalid", "127.0.0.2"):
        with pytest.raises(RuntimeError, match="protected"):
            ftp.validate_tls(name)
    for options in ({"expired": True}, {"mismatch": True}, {}):
        write(**options)
        if not options:
            flags.f_flag = 0
        with pytest.raises(RuntimeError, match="protected"):
            ftp.render(cfg)


def test_credential_free_control_probe(monkeypatch, material):
    write, _ = material
    leaf = write()
    dial = MagicMock()
    monkeypatch.setattr(ftp.socket, "create_connection", dial)
    stream = dial.return_value.__enter__.return_value
    stream.recv.side_effect = [
        b"500 error",
        b"220 ready",
        b"220 ready",
        b"500 no",
        b"220 ready",
        b"234 ok",
        b"220 ready",
        b"234 ok",
        TimeoutError(),
    ]
    ctx = MagicMock()
    monkeypatch.setattr(ftp.ssl, "SSLContext", ctx)
    secure = ctx.return_value.wrap_socket.return_value.__enter__.return_value
    secure.getpeercert.side_effect = [leaf, b"wrong"]
    assert not ftp.accepting(2121, False, False)
    assert ftp.accepting(2121, True, False)
    dial.assert_called_with(("::1", 2121), timeout=1)
    for success in (False, True, False, False):
        assert ftp.accepting(2121, False, True) is success
    assert [c.args for c in stream.sendall.call_args_list] == [(b"AUTH TLS\r\n",)] * 3
