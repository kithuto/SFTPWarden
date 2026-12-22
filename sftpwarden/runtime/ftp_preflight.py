"""Check the exact candidate mounts on the service host without starting daemons."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from sftpwarden.config import load_config
from sftpwarden.runtime.ftp import render


def verify_storage(directory: Path) -> None:
    """Check actual write denial as an unprivileged user on the data filesystem."""
    from sftpwarden.runtime.filesystem import open_private_directory
    from sftpwarden.utils.errors import RuntimeError

    fd = open_private_directory(directory)
    try:
        with tempfile.TemporaryDirectory(dir=f"/proc/self/fd/{fd}", prefix=".ftp-probe-") as root:
            os.chmod(root, 0o755)  # noqa: S103 - probe the empty chroot mode
            probe = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import os,sys; "
                    "sys.exit(int(not os.access('.',os.X_OK) or os.access('.',os.W_OK)))",
                ],
                cwd=root,
                user=65534,
                group=65534,
                extra_groups=[],
                capture_output=True,
                timeout=5,
            )
            if probe.returncode:
                raise RuntimeError("Storage does not enforce a non-writable FTP chroot.")
    finally:
        os.close(fd)


def main() -> None:
    """Redact provider, secret and network diagnostics on failure."""
    try:
        config = load_config(os.environ["SFTPWARDEN_CONFIG"])
        from sftpwarden.runtime.ftp_recovery import verify

        verify(config.ftp, Path(config.server.state_dir))
        if config.ftp.transport != "off":
            render(config.ftp)
            verify_storage(Path(config.server.data_dir))
    except Exception:
        raise SystemExit(
            "FTP preflight failed. Check the advertised address, storage and protected TLS mounts."
        ) from None


if __name__ == "__main__":
    main()
