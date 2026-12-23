"""Administrator envelope integrity and credential isolation."""

import secrets

import pytest

from sftpwarden.security.vault import Vault, decoded, derive, encoded, token
from sftpwarden.users import SFTPUser
from sftpwarden.users.policy import ftp_verifier
from sftpwarden.utils.errors import ProviderError


def test_rekey_and_integrity(test_password_hash):
    password, master, new = (secrets.token_urlsafe() for _ in range(3))
    vault, key, code = Vault.create(token(), master)
    user = SFTPUser(username="alice", account_id=token(), password_hash=test_password_hash)
    vault.store(key, user, password)
    raw = vault.model_dump_json()
    assert all(value not in raw for value in (password, master, code, test_password_hash))
    restored = Vault.model_validate_json(raw)
    assert restored.unlock(code, recovery=True) == key
    assert restored.reveal(key, user.model_copy(update={"comment": "changed"})) == password
    with pytest.raises(ProviderError):
        restored.reveal(key, user.model_copy(update={"password_hash": None}))
    with pytest.raises(ProviderError):
        restored.unlock(new)
    fresh, replacement = restored.rekey(key, new)
    current = fresh.unlock(replacement, recovery=True)
    assert fresh.unlock(new) == current != key
    assert fresh.reveal(current, user) == password
    with pytest.raises(ProviderError):
        fresh.unlock(code, recovery=True)
    with pytest.raises(ProviderError):
        fresh.unlock(master)
    for field in ("context", "generation", "master", "recovery", "check"):
        damaged = restored.model_copy(
            update={field: getattr(fresh, field) if field != "context" else token()}
        )
        with pytest.raises(ProviderError):
            damaged.verify(key)
    restored.records["bob"] = restored.records.pop("alice")
    with pytest.raises(ProviderError):
        restored.verify(key)


def test_invalid_envelope():
    for field in ("!", "AA", "ab=="):
        with pytest.raises(ProviderError):
            decoded(field)
    with pytest.raises(ProviderError):
        derive("invalid", encoded(b"short"))


def test_ftp_support(test_password_hash):
    user = SFTPUser(username="alice", password_hash=test_password_hash)
    assert ftp_verifier(user)
    for value in (
        None,
        "!",
        "*",
        "!" + test_password_hash,
        test_password_hash[:-1],
        "$6$incomplete",
        "$y$j9T$sample$" + "a" * 43,
    ):
        assert ftp_verifier(user.model_copy(update={"password_hash": value})) is None
