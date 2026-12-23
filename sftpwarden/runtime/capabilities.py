"""Wire capability shared by deployed readers, init containers and watcher receipts."""

from __future__ import annotations

READER = "provider-v3-recovery-v3"


def require_reader(expected: str) -> None:
    """Reject delivery before publishing a provider for a different reader."""
    if expected != READER:
        raise ValueError("Incompatible SFTPWarden reader.")


if __name__ == "__main__":
    print(READER)
