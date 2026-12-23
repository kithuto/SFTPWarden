"""Check the patched session binary and the current Alpine package inside the candidate."""

import json
import subprocess
import sys
from pathlib import Path


def verify(pin: str, built: str, alpine: str) -> None:
    """Compare the full package revision against a fresh, repository-only index."""
    if not pin or built != pin:
        raise SystemExit(f"OpenSSH build {built!r} does not match the Dockerfile pin {pin!r}.")
    branch = ".".join(alpine.split(".")[:2])
    repo = f"https://dl-cdn.alpinelinux.org/alpine/v{branch}/main"
    # "none" restricts apk to command-line repositories, excluding the installed database.
    query = ["apk", "query", "--no-cache", "--from", "none", "--repository", repo]
    result = subprocess.check_output(
        [*query, "--format", "json", "--fields", "version", "openssh-server"], timeout=20
    )
    packages = json.loads(result)
    if not packages:
        raise SystemExit(f"Cannot verify openssh-server in {repo}. Check the index and retry.")
    if packages != [{"version": pin}]:
        raise SystemExit(
            f"OpenSSH changed in Alpine {branch}: pinned {pin}, available {packages}. "
            "Review build-session.sh and both OpenSSH patches, then validate a new candidate."
        )
    print(f"Verified patched sshd-session and openssh-server {pin} against Alpine {branch}.")


if __name__ == "__main__":
    from sftpwarden.runtime.admission import SESSION, verify_session_binary

    verify_session_binary()
    verify(
        sys.argv[1],
        SESSION.with_suffix(".version").read_text().strip(),
        Path("/etc/alpine-release").read_text().strip(),
    )
