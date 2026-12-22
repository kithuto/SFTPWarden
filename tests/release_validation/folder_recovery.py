"""Verify the recovery boundary of each real conversion target."""

import tarfile
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from sftpwarden.runtime.recovery import write_recovery_record
from sftpwarden.services.backup_manifest import validate_backup_manifest
from sftpwarden.services.restore_target import recovery_metadata
from sftpwarden.utils.archives import MAX_ARCHIVE_BYTES, extract_private_archive
from sftpwarden.utils.errors import RuntimeError

from .conftest import eventually, free_tcp_port, run_external
from .shared_client import Channel


def reject_oversize(command, operator, request, backup, client, path, payload):
    """Use a sparse file to exceed the real limit without consuming that capacity."""
    file = "/data/alice" + path
    run_external([*command, "truncate", "-s", str(MAX_ARCHIVE_BYTES + 1), file])
    try:
        with pytest.raises(RuntimeError, match="expanded bytes"):
            operator.preview(request, backup)
        assert not backup.exists()
    finally:
        run_external([*command, "truncate", "-s", str(len(payload)), file])
    assert client.get(path) == payload


def verify_fresh(archive, image, key, path, payload):
    """Boot a fresh Linux root with restored ownership, private credentials and pinned keys."""
    name = "sftpwarden-fresh-" + uuid4().hex[:12]
    port = free_tcp_port()
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        with tarfile.open(archive) as source:
            headers = extract_private_archive(source, root, private_staging=True)
        manifest = validate_backup_manifest(root, headers)
        write_recovery_record(
            root, recovery_metadata(root, manifest, manifest.entries), manifest.config
        )
        public = (root / "host_keys/ssh_host_ed25519_key.pub").read_text().strip()
        with (key.parent / "known_hosts").open("a") as hosts:
            hosts.write(f"[127.0.0.1]:{port} {public}\n")
        try:
            run_external(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "-v",
                    f"{root}:/backup:ro",
                    "-p",
                    f"127.0.0.1:{port}:22",
                    "--entrypoint",
                    "sh",
                    image,
                    "-ec",
                    "mkdir -p /etc/sftpwarden /var/lib/sftpwarden /data; "
                    "cp /backup/sftpwarden.yaml /etc/sftpwarden/; "
                    "cp -R /backup/host_keys /etc/sftpwarden/; "
                    "cp -R /backup/provider /etc/sftpwarden/provider-data; "
                    "cp -R /backup/state/. /var/lib/sftpwarden/; "
                    "cp -R /backup/data/. /data/; "
                    "exec sftpwarden-entrypoint /usr/sbin/sshd -D -e",
                ]
            )
            eventually(
                lambda: (
                    run_external(
                        [
                            "docker",
                            "exec",
                            name,
                            "sftpwarden",
                            "runtime",
                            "health",
                            "--config",
                            "/etc/sftpwarden/sftpwarden.yaml",
                            "--probe",
                            "liveness",
                            "--json",
                        ],
                        check=False,
                    ).returncode
                    == 0
                ),
                timeout_seconds=30,
                description="fresh recovered SFTP server",
            )
            client = Channel(port, "alice", key)
            try:
                assert client.get(path) == payload
                item = manifest.members["data/alice" + path]
                assert (
                    run_external(
                        ["docker", "exec", name, "stat", "-c", "%u:%g:%a", "/data/alice" + path]
                    ).stdout.strip()
                    == f"{item['uid']}:{item['gid']}:{item['mode']:o}"
                )
                for user in manifest.users.users:
                    if user.disabled:
                        with pytest.raises((EOFError, ConnectionError)):
                            Channel(port, user.username, key).close()
            finally:
                client.close()
        finally:
            run_external(["docker", "rm", "-fv", name], check=False)
