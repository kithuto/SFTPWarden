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
    ctx.return_value.minimum_version = None
    monkeypatch.setattr(ftp.ssl, "SSLContext", ctx)
    secure = ctx.return_value.wrap_socket.return_value.__enter__.return_value
    secure.getpeercert.side_effect = [leaf, b"wrong"]
    assert not ftp.accepting(2121, False, False)
    assert ftp.accepting(2121, True, False)
    dial.assert_called_with(("::1", 2121), timeout=1)
    for success in (False, True, False, False):
        assert ftp.accepting(2121, False, True) is success
    assert ctx.return_value.minimum_version == ftp.ssl.TLSVersion.TLSv1_2
    assert [c.args for c in stream.sendall.call_args_list] == [(b"AUTH TLS\r\n",)] * 3


def test_ftps_capture_requires_stable_provider_and_matching_identity(
    local_project_factory, tmp_path, material, monkeypatch
):
    import hashlib
    import json
    import tarfile

    from sftpwarden.config import load_config, write_config
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.runtime.core import RuntimeState
    from sftpwarden.runtime.folders import FolderState
    from sftpwarden.services.backup import safe_extract, write_backup_archive
    from sftpwarden.services.recovery_contract import validate_contract
    from sftpwarden.services.restore_existing import verify_safety_archive
    from sftpwarden.users import ProviderUsers
    from sftpwarden.users.policy import runtime_fingerprint

    root, entry = local_project_factory()
    config = load_config(entry.config)
    der = material[0]()
    config.ftp = settings(
        transport="explicit_tls", tls=dict(certificate_ref="chain", private_key_ref="key")
    )
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    write_config(entry.config, config)
    users = ProviderUsers(schema_version=3, users=[])
    fingerprint = runtime_fingerprint(config, users)
    state = RuntimeState({}, fingerprint=fingerprint)
    state.folders["acme"] = FolderState(
        relative_root=".shared/acme", gid=2040, upload_dir="upload", owners=[], pending=False
    )
    (root / "state").mkdir(exist_ok=True)
    state.save(root / "state/state.json")
    (root / "host_keys").mkdir(exist_ok=True)
    (root / "host_keys/ssh_host_ed25519_key").write_bytes(b"synthetic")
    monkeypatch.setattr(
        "sftpwarden.runtime.host_keys.read_keys",
        lambda _: {"ssh_host_ed25519_key": (b"synthetic", b"public")},
    )
    path = tmp_path / "recovery.tgz"

    def capture(live):
        write_backup_archive(
            output_path=path,
            root=root,
            entries=["sftpwarden.yaml", "users.yaml", "state", "host_keys"],
            context_name=entry.name,
            provider_type="yaml",
            include_data=False,
            applied_fingerprint=fingerprint,
            live_provider_path=live,
        )

    capture(root / "users.yaml")
    verified = verify_safety_archive(path)
    verified.require_runtime(False)
    with pytest.raises(RuntimeError, match="Incomplete recovery"):
        verified.require_runtime(True)
    stage = tmp_path / "verify"
    stage.mkdir()
    with tarfile.open(path) as archive:
        safe_extract(archive, stage, private_staging=True)
    marker = stage / "state/ftps-recovery.json"
    document = json.loads((stage / "manifest.json").read_bytes())
    assert (
        json.loads(marker.read_bytes())
        == document["ftps"]
        == dict(endpoint="127.0.0.1", chain=[hashlib.sha256(der).hexdigest()])
    )
    assert all(
        ftp.PRIVATE_KEY.read_bytes() not in item.read_bytes()
        for item in stage.rglob("*")
        if item.is_file()
    )
    marker.write_text("{}")
    with pytest.raises(RuntimeError, match="Inconsistent FTPS"):
        validate_contract(stage, document, config, users)
    previous = path.read_bytes()
    changed = tmp_path / "changed.yaml"
    changed.write_text("schema_version: 3\nusers:\n - username: alice\n   disabled: true\n")
    with pytest.raises(RuntimeError, match="Mounted provider"):
        capture(changed)
    assert path.read_bytes() == previous


def test_conversion_review_accounts_for_ftps_and_shared_metadata(material, tmp_path, monkeypatch):
    from sftpwarden.config import default_project_config
    from sftpwarden.runtime import folder_review
    from sftpwarden.runtime.core import RuntimeState
    from sftpwarden.users import ProviderUsers

    config = default_project_config("files")
    config.server.data_dir = str(tmp_path / "data")
    config.server.state_dir = str(tmp_path / "state")
    config.server.host_keys_dir = str(tmp_path / "keys")
    for path in ("data/.shared", "state", "keys"):
        (tmp_path / path).mkdir(parents=True)
    provider = tmp_path / "users.yaml"
    provider.write_text("schema_version: 3\nusers: []\n")
    config.provider.path = str(provider)
    monkeypatch.setattr(folder_review, "volumes", lambda *_: [])
    monkeypatch.setattr(folder_review, "host_identity", lambda keys: "verified")
    root = dict(uid=0, gid=0, mode=0o755, directory=True, size=0, sha256="")
    monkeypatch.setattr(folder_review, "inventory", lambda *_: {"": root})

    def review():
        return folder_review.capture_scope(
            config, ProviderUsers(schema_version=3, users=[]), RuntimeState({}), "private", {}
        )

    before = review()
    config.ftp = settings(
        transport="explicit_tls", tls=dict(certificate_ref="chain", private_key_ref="key")
    )
    material[0]()
    after = review()
    assert after["entries"] == before["entries"] + 1
    assert after["ftps"]["chain"] and before["ftps"] is None
    assert after["data_revision"] == before["data_revision"]
    (tmp_path / "state/ftps-recovery.json").touch()
    with pytest.raises(RuntimeError, match="collision"):
        review()
    (tmp_path / "state/ftps-recovery.json").unlink()
    root["mode"] = 0o777
    with pytest.raises(RuntimeError, match="shared recovery"):
        review()
