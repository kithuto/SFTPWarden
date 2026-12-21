"""Check in-memory provider transfers with bounded, synthetic user lists."""

import sys
from itertools import product

from sftpwarden.providers.documents import parse_provider_document
from sftpwarden.services.provider_transfer import deserialize_users, serialize_users
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.schemas import supported_user_schemas

CASES = tuple(product(supported_user_schemas(), ("json", "yaml", "csv")))


def _user(index: int, field: bytes) -> SFTPUser:
    """Keep names and explicit UIDs distinct while varying optional fields."""
    flags = field[0] if field else 0
    return SFTPUser(
        username=f"user{index}_{field[1:5].hex()}",
        uid=1000 + index * 256 + flags if flags & 1 else None,
        gid=2000 + flags if flags & 2 else None,
        disabled=bool(flags & 4),
        upload_dir=f"incoming/team{index}" if flags & 8 else "upload",
        comment=field[1:].decode("utf-8", errors="replace") or None,
    )


def check_transfer(data: bytes) -> None:
    """Require the selected format to preserve the entire ordered user model."""
    schema, fmt = CASES[data[0] % len(CASES)] if data else CASES[0]
    fields = data[1:].split(b"\0", 2) if len(data) > 1 else []
    original = ProviderUsers(
        schema_version=schema,
        users=[_user(index, field) for index, field in enumerate(fields)],
    )
    restored = deserialize_users(serialize_users(original, fmt), fmt)
    if restored != original:
        raise AssertionError(f"{fmt} changed provider data for schema v{schema}")


def check_examples() -> None:
    """Exercise all schema/format pairs even on short runs."""
    for index in range(len(CASES)):
        selector = bytes([index])
        check_transfer(selector)
        check_transfer(selector + '\x0f"sample", café\r\n東京\0\x01yes\0\x02'.encode())


if __name__ == "__main__":
    import atheris

    check_examples()
    targets = (_user, check_transfer, serialize_users, deserialize_users, parse_provider_document)
    for function in targets:
        atheris.instrument_func(function)
    atheris.Setup(sys.argv, check_transfer)
    atheris.Fuzz()
