"""Exercise managed homes and cross-account operations with real daemons."""

import ftplib
import io
import json
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from sftpwarden.security.passwords import hash_password

from .conftest import eventually, remove_docker_container, run_external
from .shared_client import Channel, string, word
from .test_auth_policy import policy_image  # noqa: F401
from .test_docker_compose_runtime import generate_keypair

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_docker,
]
ROOT = "/incoming/data"
FILE = ROOT + "/document"
PHYSICAL = "/data/.shared/acme" + FILE


def available_ports(count: int) -> int:
    """Check every port below the default client ephemeral ranges before publication."""
    for _ in range(32):
        first = 20000 + secrets.randbelow(10000)
        with ExitStack() as stack:
            try:
                for port in range(first, first + count):
                    sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                    sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return first
    pytest.fail("No contiguous loopback ports for the disposable runtime.")


class SharedRuntime:
    def __init__(
        self,
        image,
        work,
        cleanup,
        name,
        *,
        tls=None,
        ipv6=False,
        global_selection=False,
        suspend=False,
        occupied=False,
        sync_interval=None,
        passive_ports=8,
    ):
        self.image = image
        self.name = name
        self.work = work
        self.cleanup = cleanup
        self.inputs = work / "inputs"
        cleanup.add(lambda: shutil.rmtree(work, ignore_errors=True))
        cleanup.add(lambda: remove_docker_container(name))
        self.inputs.mkdir()
        self.key, public = generate_keypair(work / "identity")
        self.password = secrets.token_urlsafe(24)
        verifier = hash_password(self.password)
        self.users = {}
        for account, folder in (
            ("alice", "acme"),
            ("bob", "acme"),
            ("carol", None),
            ("dave", "other"),
        ):
            user = {
                "username": account,
                "keys": [{"name": "key", "public_key": public}],
                "password_hash": verifier,
                "password_scope": "account",
            }
            if tls is not None:
                user["ftp_enabled"] = True
            if folder:
                user["shared_folder"] = folder
            self.users[account] = user
        self.publish()
        settings = {
            "project": {"name": "shared"},
            "provider": {"type": "yaml", "path": "/inputs/users.yaml", "user_schema": 3},
            "sync": {
                "enabled": suspend or sync_interval is not None,
                "disable_missing_users": False,
            },
            "shared_folders": {
                "acme": {"upload_dir": "incoming/data"},
                "other": {"upload_dir": "incoming/data"},
                "vacant": {"upload_dir": "upload"},
            },
        }
        if sync_interval is not None:
            settings["sync"]["interval_seconds"] = sync_interval
        (self.inputs / "config.yaml").write_text(yaml.safe_dump(settings))
        publish_ftp = tls is not None and not ipv6
        self.port = available_ports(passive_ports + 2 if publish_ftp else 1)
        self.ftp_port = self.port + 1
        self.passive = self.port + 2
        ports = []
        if publish_ftp:
            interval = f"{self.passive}-{self.passive + passive_ports - 1}"
            ports = [
                "-p",
                f"127.0.0.1:{self.ftp_port}:2121",
                "-p",
                f"127.0.0.1:{interval}:{interval}",
            ]
        mounts = []
        if tls is not None:
            endpoint = "::1" if ipv6 else "127.0.0.1"
            settings["ftp"] = {
                "enable_for_all_users": global_selection,
                "host": endpoint,
                "port": 2121,
                "transport": "explicit_tls" if tls else "plain",
                "advertised_address": endpoint,
                "passive_min_port": self.passive,
                "passive_max_port": self.passive + passive_ports - 1,
            }
            if tls:
                directory = work / "tls"
                directory.mkdir(mode=0o700)
                self.certificate(endpoint)
                mounts = ["-v", f"{directory}:/run/sftpwarden-tls:ro"]
                settings["ftp"]["tls"] = {
                    "certificate_ref": "tls.crt",
                    "private_key_ref": "tls.key",
                }
            (self.inputs / "config.yaml").write_text(yaml.safe_dump(settings))
        entrypoint = ["--entrypoint", "tini"] if occupied else []
        command = (
            [
                "--",
                "sh",
                "-ec",
                "python -m http.server 2121 --bind 127.0.0.1 >/dev/null 2>&1 & "
                "exec sftpwarden-entrypoint /usr/sbin/sshd -D -e",
            ]
            if occupied
            else []
        )
        run_external(
            [
                "docker",
                "run",
                *mounts,
                *entrypoint,
                "--cap-drop=ALL",
                *[
                    "--cap-add=" + cap
                    for cap in ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID", "SYS_CHROOT")
                ],
                "--security-opt=no-new-privileges",
                "-d",
                "--name",
                name,
                "-p",
                f"127.0.0.1:{self.port}:22",
                *ports,
                "-v",
                f"{self.inputs}:/inputs:ro",
                "-e",
                "SFTPWARDEN_CONFIG=/inputs/config.yaml",
                image,
                *command,
            ]
        )
        if not occupied:
            self.ready()

    def certificate(self, endpoint):
        """Generate test material and reproduce the root-owned mount on native Linux."""
        directory = self.work / "tls"
        chain = directory / "tls.crt"
        key = directory / "tls.key"
        chain.unlink(missing_ok=True)
        # A previous provision made both files root-owned on native Linux.
        key.unlink(missing_ok=True)
        run_external(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-x509",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:" + endpoint,
                "-keyout",
                str(key),
                "-out",
                str(chain),
            ]
        )
        key.chmod(0o600)
        chain.chmod(0o644)
        helper = self.name + "-provision"
        self.cleanup.add(lambda: remove_docker_container(helper))
        run_external(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--name",
                helper,
                "--entrypoint",
                "sh",
                "-v",
                f"{directory}:/fixture",
                self.image,
                "-ec",
                "for f in /fixture/tls.key /fixture/tls.crt; do "
                'test "$(stat -c %u "$f")" = 0 || chown 0:0 "$f"; done',
            ]
        )

    def ready(self):
        def running():
            if (
                run_external(
                    ["docker", "inspect", "--format", "{{.State.Running}}", self.name]
                ).stdout.strip()
                != "true"
            ):
                state = run_external(
                    ["docker", "inspect", "--format", "{{.State.ExitCode}}", self.name]
                )
                logs = run_external(["docker", "logs", "--tail", "20", self.name], check=False)
                locations = re.findall(
                    r"^Runtime (?:failure at|child exited) ([a-z_]{1,48}:-?[0-9]{1,6})$",
                    logs.stderr,
                    re.MULTILINE,
                )
                raise RuntimeError(
                    f"Test daemon stopped before readiness (exit {int(state.stdout)}, "
                    f"runtime locations or exit codes {locations})."
                )
            result = self.exec(
                "python",
                "-c",
                "from pathlib import Path; import sys; "
                "from sftpwarden.runtime.probes import probe_runtime; "
                "sys.exit(not probe_runtime(Path('/var/lib/sftpwarden'))[0])",
                check=False,
            )
            return not result.returncode

        eventually(
            running, timeout_seconds=60, description="shared runtime startup", interval_seconds=0.3
        )

    def publish(self):
        next_file = self.inputs / "next.yaml"
        next_file.write_text(
            yaml.safe_dump({"schema_version": 3, "users": list(self.users.values())})
        )
        next_file.replace(self.inputs / "users.yaml")

    def exec(self, *args, check=True):
        return run_external(["docker", "exec", self.name, *args], check=check, timeout=45)

    def refresh(self, *, success=True):
        self.publish()
        result = self.exec(
            "python",
            "-m",
            "sftpwarden.runtime.worker",
            "--once",
            "/inputs/config.yaml",
            check=False,
        )
        assert (result.returncode == 0) == success
        return result.stdout

    def state(self):
        return json.loads(self.exec("cat", "/var/lib/sftpwarden/state.json").stdout)

    def channel(self, name):
        channel = Channel(self.port, name, self.key)
        self.cleanup.add(channel.close)
        return channel

    def identity(self, path):
        return self.exec("stat", "-c", "%i %u %g %a", path).stdout.strip().split()


@pytest.fixture
def shared(policy_image, tmp_path, cleanup_stack, unique_name, request):  # noqa: F811
    options = getattr(getattr(request.node, "callspec", None), "params", {})
    return SharedRuntime(
        policy_image,
        tmp_path,
        cleanup_stack,
        "sftpwarden-shared-" + unique_name,
        tls=options.get("tls"),
        ipv6=options.get("ipv6", False),
        global_selection=options.get("global_selection", False),
        suspend=options.get("suspend", False),
        occupied=options.get("occupied", False),
    )


def test_shared_home_modes_and_retained_membership(shared):
    alice, bob, carol, dave = [shared.channel(n) for n in shared.users]
    initial = shared.state()
    gid = str(initial["folders"]["acme"]["gid"])
    for index, (creator, other, name) in enumerate(((alice, bob, "alice"), (bob, alice, "bob"))):
        directory = f"{ROOT}/nested{index}"
        path = directory + "/doc"
        creator.request(14, directory, word(4) + word(0 if index else 0o700))
        creator.put(path, b"first", 0o600 if index else 0)
        uid = str(initial["users"][name]["uid"])
        assert shared.identity("/data/.shared/acme" + directory)[1:] == [uid, gid, "2770"]
        assert shared.identity("/data/.shared/acme" + path)[1:] == [uid, gid, "660"]
        assert other.get(path) == b"first"
        other.put(path, b"second", 0o7777)
        assert creator.get(path) == b"second"
        assert shared.identity("/data/.shared/acme" + path)[1:] == [uid, gid, "660"]
        creator.request(9, path, word(4) + word(0o600), denied=True)
        handle = creator.open(path)
        creator.request(10, handle, word(4) + word(0), denied=True)
        creator.request(4, handle)
        creator.request(200, "lsetstat@openssh.com", string(path) + word(4) + word(0), denied=True)
        creator.request(20, path, string(path + ".link"), denied=True)
        creator.request(
            200, "hardlink@openssh.com", string(path) + string(path + ".link"), denied=True
        )
        other.request(18, path, string(path + ".new"))
        other.request(13, path + ".new")
        other.request(15, directory)
    alice.put(FILE, b"sentinel")
    for path in ("/escape", "/incoming/escape", ROOT + "/../../escape"):
        bob.open(path, write=True, denied=True)
    carol.open(FILE, denied=True)
    dave.open(FILE, denied=True)
    carol.put("/upload/private", b"private")
    assert shared.identity("/data/carol/upload/private")[-1] == "600"
    carol.request(9, "/upload/private", word(4) + word(0o400))
    assert shared.identity("/data/carol/upload/private")[-1] == "400"
    bob.open("/upload/private", denied=True)
    shared.users["bob"]["comment"] = "metadata"
    assert "No user changes" in shared.refresh()
    assert bob.get(FILE) == b"sentinel"
    shared.users["bob"].pop("shared_folder")
    shared.refresh()
    assert shared.state()["users"]["bob"]["detached"]
    with pytest.raises((EOFError, ConnectionError)):
        bob.get(FILE)
    with pytest.raises((EOFError, ConnectionError)):
        shared.channel("bob")
    assert alice.get(FILE) == b"sentinel"
    shared.users["bob"]["shared_folder"] = "other"
    shared.refresh(success=False)
    shared.users["bob"]["disabled"] = True
    shared.refresh()
    shared.users["bob"]["disabled"] = False
    shared.refresh()
    shared.channel("bob").open(FILE, denied=True)
    assert alice.get(FILE) == b"sentinel"
    del shared.users["alice"]
    shared.refresh()
    with pytest.raises((EOFError, ConnectionError)):
        alice.get(FILE)
    assert carol.get("/upload/private") == b"private"
    run_external(["docker", "restart", shared.name])
    shared.ready()
    assert shared.state()["folders"]["acme"] == initial["folders"]["acme"]
    assert shared.exec("cat", PHYSICAL).stdout == "sentinel"
    shared.users["eve"] = {**shared.users["bob"], "username": "eve", "shared_folder": "acme"}
    shared.refresh()
    assert shared.channel("eve").get(FILE) == b"sentinel"


def test_same_path_sftp_handles(shared):
    alice = shared.channel("alice")
    bob = shared.channel("bob")
    a = alice.open(FILE, write=True)
    b = bob.open(FILE, write=True)
    alice.write(a, b"aaaa")
    bob.write(b, b"bbbb", 2)
    assert alice.get(FILE) == b"aabbbb"
    old = shared.identity(PHYSICAL)
    bob.request(18, FILE, string(FILE + ".old"))
    alice.write(a, b"-end", 6)
    assert bob.get(FILE + ".old") == b"aabbbb-end"
    assert shared.identity(PHYSICAL + ".old") == old
    reader = bob.open(FILE + ".old")
    alice.request(13, FILE + ".old")
    assert bob.read(reader) == b"aabbbb-end"
    alice.put(FILE, b"previous")
    prior = alice.open(FILE)
    bob.put(FILE + ".tmp", b"complete", 0o7777)
    before = shared.identity(PHYSICAL + ".tmp")
    bob.replace(FILE + ".tmp", FILE)
    assert shared.identity(PHYSICAL) == before and before[-1] == "660"
    assert alice.read(prior) == b"previous"
    alice.write(a, b"stale")
    assert bob.get(FILE) == b"complete"
    active = alice.open(FILE, write=True)
    alice.write(active, b"partial")
    shared.users["alice"]["disabled"] = True
    shared.refresh()
    with pytest.raises((EOFError, ConnectionError)):
        alice.write(active, b"more")
    assert bob.get(FILE) == b"partial"
    assert shared.exec("cat", PHYSICAL).stdout == "partial"


class ReusingTLS(ftplib.FTP_TLS):
    """Reuse the verified control session on each protected data channel."""

    def ntransfercmd(self, cmd, rest=None):
        stream, size = ftplib.FTP.ntransfercmd(self, cmd, rest)  # noqa: S321 - wrapped below
        return self.context.wrap_socket(
            stream, server_hostname=self.host, session=self.sock.session
        ), size


def start_probe(shared, tls):
    context = ssl.create_default_context(cafile=str(shared.work / "tls/tls.crt")) if tls else None

    def connect(name, password=None):
        client = ReusingTLS(context=context) if tls else ftplib.FTP()  # noqa: S321 - loopback only
        shared.cleanup.add(client.close)
        client.connect("127.0.0.1", shared.ftp_port, timeout=8)
        client.login(name, password or shared.password)
        if tls:
            client.prot_p()
        assert client.pwd() == "/"
        return client

    return connect


@pytest.mark.parametrize("tls,occupied", [(False, True)])
def test_ftp_bind_error_rejects_startup(shared, tls, occupied):
    assert run_external(["docker", "wait", shared.name], timeout=30).stdout.strip() != "0"
    for path in ("/run/sftpwarden/ready", "/run/sftpwarden/access"):
        result = run_external(
            ["docker", "cp", shared.name + ":" + path, str(shared.work / "record")], check=False
        )
        assert result.returncode


@pytest.mark.parametrize("tls", [False, True], ids=["plain", "explicit-tls"])
def test_same_path_legacy_probe(shared, tls):
    sftp = shared.channel("bob")
    ftp = start_probe(shared, tls)
    alice = ftp("alice")
    # Compare against an ordinary process in the same container. Docker's own
    # seccomp profile can otherwise mask a missing vsftpd filter on x86-64.
    shared.exec(
        "python",
        "-c",
        """
from pathlib import Path
import os, pwd
if os.uname().machine == 'x86_64':
    def fields(path):
        return dict(line.split(':', 1) for line in path.read_text().splitlines())
    baseline = int(fields(Path('/proc/self/status'))['Seccomp_filters'])
    uid = pwd.getpwnam('alice').pw_uid
    found = False
    for path in Path('/proc').glob('[0-9]*/status'):
        try:
            row = fields(path)
        except (ProcessLookupError, FileNotFoundError):
            continue
        if row['Name'].strip() == 'vsftpd' and int(row['Uid'].split()[1]) == uid:
            assert int(row['Seccomp_filters']) > baseline
            found = True
    assert found, 'No sandboxed FTP session for Alice'
""",
    )
    bob = ftp("bob")
    alice.mkd(ROOT + "/ftp")
    assert shared.identity("/data/.shared/acme" + ROOT + "/ftp")[-1] == "2770"
    bob.rmd(ROOT + "/ftp")
    private = ftp("carol")
    with pytest.raises(ftplib.error_perm):
        private.cwd(ROOT)
    with pytest.raises(ftplib.error_perm):
        alice.cwd("/../carol/upload")
    alice.storbinary("STOR " + FILE, io.BytesIO(b"prefix"))
    bob.storbinary("STOR " + FILE, io.BytesIO(b"tail"), rest=6)
    assert FILE in bob.nlst(ROOT)
    assert sftp.get(FILE) == b"prefixtail"
    alice.storbinary("STOR " + FILE, io.BytesIO(b"first"))
    assert sftp.get(FILE) == b"first"
    assert shared.identity(PHYSICAL)[-1] == "660"
    with pytest.raises(ftplib.error_perm):
        alice.sendcmd("SITE CHMOD 600 " + FILE)
    # Both uploads are open. Synchronize on the actual ranges visible to the other protocol.
    stream = alice.transfercmd("STOR " + FILE)
    shared.cleanup.add(stream.close)
    stream.sendall(b"aaaa")

    def visible(content):
        return shared.exec("cat", PHYSICAL).stdout == content

    eventually(lambda: visible("aaaa"), timeout_seconds=5, description="first committed FTP range")
    bob.rename(FILE, FILE + ".old")
    sftp.put(FILE, b"replacement")
    stream.sendall(b"bbbb")
    if tls:
        stream.unwrap().close()
    stream.close()
    assert alice.voidresp().startswith("226")
    assert sftp.get(FILE + ".old") == b"aaaabbbb" and sftp.get(FILE) == b"replacement"
    reader = sftp.open(FILE)
    bob.delete(FILE)
    assert sftp.read(reader) == b"replacement"
    sftp.put(FILE + ".tmp", b"new")
    bob.rename(FILE + ".tmp", FILE)
    result = io.BytesIO()
    alice.retrbinary("RETR " + FILE, result.write)
    assert result.getvalue() == b"new"
    stream = alice.transfercmd("STOR " + FILE)
    shared.cleanup.add(stream.close)
    stream.sendall(b"partial")
    eventually(lambda: visible("partial"), timeout_seconds=5, description="open FTP upload")
    # A direct SFTP overwrite does not retarget an existing FTP descriptor.
    sftp.put(FILE, b"mixed!!")
    assert visible("mixed!!")
    stream.sendall(b"more")
    eventually(lambda: visible("mixed!!more"), timeout_seconds=5, description="mixed writes")
    bob.storbinary("STOR " + FILE, io.BytesIO(b"second!tail"))
    assert sftp.get(FILE) == b"second!tail"
    stream.sendall(b"tail")
    eventually(
        lambda: visible("second!tailtail"), timeout_seconds=5, description="overlapping FTP writes"
    )
    shared.users["alice"]["disabled"] = True
    shared.refresh()
    try:
        # Plain vsftpd can report its terminated worker before it closes the socket.
        with pytest.raises((EOFError, ConnectionError, ssl.SSLError, ftplib.error_temp)):
            alice.voidresp()
    except ftplib.error_perm as error:
        assert str(error).startswith("500 OOPS: child died")
        with pytest.raises((EOFError, ConnectionError, ssl.SSLError)):
            alice.pwd()
    with pytest.raises(ftplib.error_perm):
        ftp("alice")
    assert sftp.get(FILE) == b"second!tailtail" and visible("second!tailtail")
    assert bob.pwd() == "/"


@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("ipv6", [True])
def test_ipv6_passive_transfer(shared, tls, ipv6):
    """Use loopback inside the isolated network namespace even on IPv4-only Docker hosts."""
    script = """
import ftplib, io, ssl, sys
class Protected(ftplib.FTP_TLS):
    def ntransfercmd(self, cmd, rest=None):
        data, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        sock = self.context.wrap_socket(data, server_hostname=self.host, session=self.sock.session)
        return sock, size
if sys.argv[1]=='True':
    client = Protected(context=ssl.create_default_context(cafile='/run/sftpwarden-tls/tls.crt'))
else:
    client = ftplib.FTP()
client.connect('::1',2121,timeout=6)
client.login('alice',sys.stdin.read())
if sys.argv[1]=='True':
    client.prot_p()
client.storbinary('STOR /incoming/data/v6',io.BytesIO(b'ipv6'))
client.quit()
"""
    result = subprocess.run(
        ["docker", "exec", "-i", shared.name, "python", "-c", script, str(tls)],
        input=shared.password.encode(),
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0
    assert shared.channel("bob").get(ROOT + "/v6") == b"ipv6"


@pytest.mark.parametrize("tls", [True])
def test_tls_protection_and_no_fallback(shared, tls):
    with ftplib.FTP() as clear:  # noqa: S321 - no password sent
        clear.connect("127.0.0.1", shared.ftp_port, timeout=6)
        with pytest.raises(ftplib.error_perm):
            clear.sendcmd("USER alice")
    untrusted = ftplib.FTP_TLS(context=ssl.create_default_context())  # noqa: S321 - trust test
    shared.cleanup.add(untrusted.close)
    untrusted.connect("127.0.0.1", shared.ftp_port, timeout=6)
    with pytest.raises(ssl.SSLCertVerificationError):
        untrusted.auth()
    ordinary = ftplib.FTP_TLS(  # noqa: S321 - explicit TLS negative test
        context=ssl.create_default_context(cafile=str(shared.work / "tls/tls.crt"))
    )
    shared.cleanup.add(ordinary.close)
    ordinary.connect("127.0.0.1", shared.ftp_port, timeout=6)
    ordinary.login("alice", shared.password)
    with pytest.raises(ftplib.error_perm):
        ordinary.nlst(ROOT)
    ordinary.prot_p()
    with pytest.raises(ftplib.error_perm, match="522"):
        ordinary.nlst(ROOT)
    assert start_probe(shared, tls)("alice").pwd() == "/"


@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("suspend", [False, True])
def test_protocol_specific_revocation_and_expiry(shared, tls, suspend):
    connect = start_probe(shared, tls)
    ftp = connect("alice")
    for cmd in ("PORT 127,0,0,1,7,138", "SITE CHMOD 777 /incoming", "EPRT |1|127.0.0.1|1930|"):
        with pytest.raises(ftplib.error_perm):
            ftp.sendcmd(cmd)
    with pytest.raises(ftplib.error_perm):
        connect("anonymous")
    with pytest.raises(ftplib.error_perm):
        connect("root")
    other, public = generate_keypair(shared.work / "other")
    account = shared.users["alice"]
    account["keys"].append({"name": "other", "public_key": public})
    deadline = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=10)
    account["keys"][0]["expires_at"] = deadline.isoformat()
    shared.refresh()
    first = shared.channel("alice")
    another = shared.channel("alice")
    second = Channel(shared.port, "alice", other)
    shared.cleanup.add(second.close)
    handle = first.open(FILE, write=True)
    first.write(handle, b"before")
    if suspend:
        lifecycle = json.loads(shared.exec("cat", "/var/lib/sftpwarden/lifecycle.json").stdout)
        pid = str(lifecycle["worker"]["pid"])
        shared.exec("kill", "-STOP", pid)
    (shared.inputs / "users.yaml").unlink()
    time.sleep(max(0, deadline.timestamp() - time.time()))
    with pytest.raises((EOFError, ConnectionError)):
        shared.channel("alice")
    for channel in (first, another):
        channel.process.wait(timeout=4)
    assert time.time() - deadline.timestamp() < 5
    with pytest.raises((EOFError, ConnectionError)):
        first.write(handle, b"after")
    assert second.get(FILE) == b"before" and ftp.pwd() == "/"
    if suspend:
        shared.publish()
        shared.exec("kill", "-CONT", pid)
    account["ftp_enabled"] = False
    started = time.monotonic()
    shared.refresh()
    with pytest.raises((EOFError, ConnectionError, ftplib.Error)):
        ftp.pwd()
    assert time.monotonic() - started < 5
    assert second.get(FILE) == b"before"
    with pytest.raises(ftplib.error_perm):
        connect("alice")
    account["ftp_enabled"] = True
    shared.refresh()
    active = connect("alice")
    ask = shared.work / "ask"
    ask.write_text('#!/bin/sh\ncat "$0.secret"\n')
    ask.chmod(0o700)
    secret = ask.with_suffix(".secret")
    secret.touch(mode=0o600)
    secret.write_text(shared.password)
    password_session = Channel(shared.port, "alice", shared.key, askpass=ask)
    shared.cleanup.add(password_session.close)
    assert password_session.get(FILE) == b"before"
    account["password_hash"] = hash_password(secrets.token_urlsafe(24))
    changed = float(shared.exec("python", "-c", "import time;print(time.monotonic())").stdout)
    shared.refresh()
    password_session.process.wait(timeout=4)
    with pytest.raises((EOFError, ConnectionError, ftplib.Error)):
        active.pwd()
    assert second.get(FILE) == b"before"
    if not suspend:
        status = json.loads(shared.exec("cat", "/var/lib/sftpwarden/sync-status.json").stdout)
        marker = json.loads(shared.exec("cat", "/run/sftpwarden/ready").stdout)
        received = status["received_monotonic"]
        enforced = marker["enforced_monotonic"]
        terminated = marker["terminated_monotonic"]
        assert changed <= received <= enforced <= terminated <= status["success_monotonic"]
        assert terminated - changed < 5


@pytest.mark.parametrize("tls", [False, True])
def test_login_revalidates_private_root_and_group_membership(shared, tls):
    connect = start_probe(shared, tls)
    bob = shared.channel("bob")
    shared.exec("mv", "/data/carol", "/data/reserved")

    def denied():
        with pytest.raises(ftplib.error_perm):
            connect("carol")
        with pytest.raises((EOFError, ConnectionError)):
            shared.channel("carol")

    denied()
    shared.exec("ln", "-s", "/data", "/data/carol")
    denied()
    shared.exec("unlink", "/data/carol")
    shared.exec("mv", "/data/reserved", "/data/carol")
    shared.exec("groupadd", "unexpected")
    shared.exec("groupmod", "--append", "--users", "carol", "unexpected")
    denied()
    shared.exec("groupdel", "unexpected")
    private = connect("carol")
    private.storbinary("STOR /upload/private", io.BytesIO(b"private"))
    assert shared.channel("carol").get("/upload/private") == b"private"
    bob.open("/upload/private", denied=True)


@pytest.mark.parametrize("tls,global_selection", [(False, True)])
def test_global_selection_and_daemon_failure(shared, tls, global_selection):
    connect = start_probe(shared, tls)
    active = connect("alice")
    shared.users["alice"]["ftp_enabled"] = False
    bob = shared.users["bob"]
    bob["disabled"] = True
    shared.refresh()
    assert active.pwd() == "/" and connect("alice").pwd() == "/"
    with pytest.raises(ftplib.error_perm):
        connect("bob")
    bob["disabled"] = False
    bob["ftp_enabled"] = False
    bob["password_scope"] = "ftp_only"
    bob["ftp_password_hash"] = bob.pop("password_hash")
    shared.refresh()
    assert connect("bob").pwd() == "/"
    assert (
        shared.exec(
            "sh", "-c", "getent shadow bob | cut -d: -f2 | grep -qx '[!*]'", check=False
        ).returncode
        == 0
    )
    lifecycle = json.loads(shared.exec("cat", "/var/lib/sftpwarden/lifecycle.json").stdout)
    shared.exec("kill", "-KILL", str(lifecycle["ftp"]["pid"]))
    assert run_external(["docker", "wait", shared.name], timeout=12).stdout.strip() != "0"
    with pytest.raises((EOFError, ConnectionError, ftplib.Error)):
        active.pwd()


@pytest.mark.parametrize("tls", [True])
def test_invalid_tls_restart_and_rotation(shared, tls):
    start_probe(shared, tls)("alice")
    run_external(["docker", "stop", shared.name])
    directory = shared.work / "tls"
    key = directory / "tls.key"
    key.unlink()
    run_external(["docker", "start", shared.name])
    assert run_external(["docker", "wait", shared.name], timeout=12).stdout.strip() != "0"
    shared.certificate("127.0.0.1")
    run_external(["docker", "start", shared.name])
    shared.ready()
    assert start_probe(shared, tls)("alice").pwd() == "/"


def test_multiple_channels_on_one_transport(shared):
    with tempfile.TemporaryDirectory() as private:
        control = Path(private) / "mux"
        channels = []
        for _ in range(2):
            channel = Channel(shared.port, "alice", shared.key, control=control)
            shared.cleanup.add(channel.close)
            channels.append(channel)
        assert control.exists()
        assert len(shared.exec("ls", "/run/sftpwarden/sessions").stdout.split()) == 1
        bob = shared.channel("bob")
        channels[0].put(FILE, b"initial")
        handle = channels[1].open(FILE, write=True)
        channels[1].write(handle, b"saved")
        shared.users["alice"]["keys"][0]["disabled"] = True
        shared.refresh()
        for session in channels:
            session.process.wait(timeout=4)
        with pytest.raises((EOFError, ConnectionError)):
            channels[1].write(handle, b"denied")
        with pytest.raises((EOFError, ConnectionError)):
            Channel(shared.port, "alice", shared.key, control=control)
        assert bob.get(FILE).startswith(b"saved")


def test_unverifiable_session_stops_admission(shared):
    active = shared.channel("alice")
    active.put(FILE, b"initial")
    receipt = shared.exec("ls", "/run/sftpwarden/sessions").stdout.strip()
    assert receipt.isdecimal()
    shared.exec("rm", "/run/sftpwarden/sessions/" + receipt)
    shared.users["alice"]["disabled"] = True
    shared.publish()
    result = shared.exec(
        "python", "-m", "sftpwarden.runtime.worker", "--once", "/inputs/config.yaml", check=False
    )
    assert result.returncode
    assert run_external(["docker", "wait", shared.name], timeout=12).stdout.strip() != "0"
    active.process.wait(timeout=4)
    run_external(["docker", "start", shared.name])
    shared.ready()
    with pytest.raises((EOFError, ConnectionError)):
        shared.channel("alice")
    assert shared.channel("bob").get(FILE) == b"initial"


def test_failed_shared_cutover_and_retry(shared):
    alice = shared.channel("alice")
    bob = shared.channel("bob")
    alice.put(FILE, b"retained")
    baseline = shared.state()["fingerprint"]
    # A missing creation option must prevent publication, even with valid sshd syntax.
    shared.exec("sed", "-i", "s/ -W / /", "/etc/ssh/sshd_config")
    shared.users["alice"]["shared_folder"] = "other"
    shared.refresh(success=False)
    assert shared.state()["pending"] and shared.state()["fingerprint"] == baseline
    with pytest.raises((EOFError, ConnectionError)):
        shared.channel("alice")
    with pytest.raises((EOFError, ConnectionError)):
        alice.get(FILE)
    assert bob.get(FILE) == b"retained"
    shared.exec("sed", "-i", "s|-d / -u|-W -d / -u|", "/etc/ssh/sshd_config")
    shared.refresh()
    assert not shared.state()["pending"]
    shared.channel("alice").open(FILE, denied=True)
    assert bob.get(FILE) == b"retained"
    shared.users["carol"]["shared_folder"] = "acme"
    shared.refresh(success=False)
    shared.channel("carol").open(FILE, denied=True)
    shared.users["carol"].pop("shared_folder")
    shared.exec("ln", "-s", "/etc/passwd", "/data/.shared/acme" + ROOT + "/link")
    shared.users["eve"] = {**shared.users["bob"], "username": "eve"}
    before = shared.state()
    shared.refresh(success=False)
    assert shared.state() == before
    shared.exec("rm", "/data/.shared/acme" + ROOT + "/link")
    shared.users["eve"]["uid"] = 31003
    shared.exec("chown", "31003", PHYSICAL)
    shared.refresh(success=False)
    assert shared.state() == before
    shared.exec("chown", "alice", PHYSICAL)
    shared.refresh()
    assert shared.channel("eve").get(FILE) == b"retained"
    # Replace the qualified session executable with an incompatible package binary.
    shared.exec("cp", "/bin/true", "/usr/lib/ssh/wrong")
    shared.exec("mv", "/usr/lib/ssh/wrong", "/usr/lib/ssh/sshd-session")
    shared.users["eve"]["disabled"] = True
    shared.refresh(success=False)
    assert shared.state()["pending"]


@pytest.mark.parametrize("tls", [False, True], ids=["plain", "explicit-tls"])
def test_conversion_fences_legacy_sessions(shared, tls):
    """Cancel before publication and verify that both protocols recover access."""

    ftp = start_probe(shared, tls)
    shared.users["retained"] = {**shared.users["carol"], "username": "retained"}
    shared.refresh()
    retained = shared.channel("retained")
    retained.put("/upload/private", b"own")
    legacy = ftp("retained")
    del shared.users["retained"]
    shared.refresh()
    assert retained.get("/upload/private") == b"own"
    with pytest.raises((EOFError, ConnectionError, ftplib.Error)):
        legacy.pwd()
    with pytest.raises(ftplib.error_perm):
        ftp("retained")
    session = ftp("alice")
    private = shared.channel("carol")
    private.put("/upload/test", b"retained")
    held_file = private.open("/upload/test")
    data = session.transfercmd("STOR " + FILE)
    shared.cleanup.add(data.close)
    data.sendall(b"upload")
    eventually(
        lambda: shared.exec("cat", PHYSICAL, check=False).stdout == "upload",
        timeout_seconds=5,
        description="active upload",
    )

    def rpc(method, **kw):
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                shared.name,
                "python",
                "-m",
                "sftpwarden.runtime.folder_operation",
            ],
            capture_output=True,
            timeout=30,
            input=json.dumps(dict(method=method, **kw)).encode(),
            check=True,
        )
        return json.loads(result.stdout)

    request = dict(action="convert", username="carol", folder_id="vacant")
    plan = rpc("preview", **request)
    assert {"ftp", "sftp"} <= {item["protocol"] for item in plan["sessions"]}
    hold = rpc("begin", revision=plan["revision"], **request)
    with pytest.raises(
        (EOFError, ConnectionError, ftplib.error_temp, ftplib.error_perm, ssl.SSLError)
    ) as disconnected:
        session.pwd()
    if isinstance(disconnected.value, ftplib.error_perm):
        assert str(disconnected.value) in {"500 OOPS: child died", "500 OOPS: priv_sock_get_cmd"}
        with pytest.raises((EOFError, ConnectionError)):
            session.pwd()
    with pytest.raises((EOFError, ConnectionError)):
        private.read(held_file)
    with pytest.raises(ftplib.error_perm):
        ftp("alice")
    assert rpc("cancel", operation_id=hold["operation_id"])["outcome"] == "cancelled"
    assert shared.channel("retained").get("/upload/private") == b"own"
    with pytest.raises(ftplib.error_perm):
        ftp("retained")
    assert ftp("alice").pwd() == "/"
    assert shared.channel("carol").get("/upload/test") == b"retained"
