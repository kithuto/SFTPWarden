"""Checked legacy identity assignment for explicit administrative upgrades."""

from __future__ import annotations

import secrets

from sftpwarden.config import ProviderType
from sftpwarden.providers.base import BaseProvider
from sftpwarden.providers.mutations import require_unchanged_snapshot
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.users import ProviderUsers
from sftpwarden.utils.errors import ProviderError


def assign_missing(provider: BaseProvider, expected: ProviderUsers) -> ProviderUsers:
    """Preserve every existing identity, password, key and access setting."""
    provider.require_writable()
    if expected.schema_version not in (1, 2):
        raise ProviderError("Identity preparation applies only to legacy accounts.")
    require_unchanged_snapshot(require_configured_schema(provider), expected)
    if not provider.identity_supported:
        provider.prepare_identity()
        require_unchanged_snapshot(require_configured_schema(provider), expected)
        if not provider.identity_supported:
            raise ProviderError("Cannot verify account identity storage.")
    replacement = ProviderUsers(
        schema_version=expected.schema_version,
        users=[
            u if u.account_id else u.model_copy(update={"account_id": secrets.token_hex(16)})
            for u in expected.users
        ],
    )
    if expected != replacement:
        if provider.config.type == ProviderType.MONGODB:
            # Standalone collections support conditional document writes, not transactions.
            for old, new in zip(expected.users, replacement.users, strict=True):
                if not old.account_id:
                    provider.mutate_user(expected, old.username, new)
        else:
            provider.replace_if_unchanged(expected, replacement)
    require_unchanged_snapshot(require_configured_schema(provider), replacement)
    return replacement
