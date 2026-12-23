"""Observational schema discovery for configured providers."""

from sftpwarden.config import ProviderType
from sftpwarden.providers.base import BaseProvider
from sftpwarden.providers.mysql_provider import PyMySQLProvider
from sftpwarden.users import ProviderUsers
from sftpwarden.utils.errors import ProviderError

SQL_PROVIDERS = {
    ProviderType.SQLITE,
    ProviderType.MYSQL,
    ProviderType.MARIADB,
    ProviderType.POSTGRESQL,
}


def read_schema_snapshot(provider: BaseProvider) -> ProviderUsers:
    """Discover the highest published schema before a legacy projection hides policy."""
    if provider.config.query:
        return provider.read()
    if provider.config.type in SQL_PROVIDERS:

        def versioned(version: int) -> BaseProvider:
            if provider.config.user_schema == version:
                return provider
            other = type(provider)(
                provider.config.model_copy(update={"user_schema": version}), path=provider.path
            )
            other.project, other.state_dir = provider.project, provider.state_dir
            return other

        latest = versioned(3)
        if isinstance(latest, PyMySQLProvider):
            version = latest.access_schema()
            if version is not None:
                return versioned(version).read()
        elif latest.table_exists():  # type: ignore[attr-defined]
            return latest.read()
        newer = versioned(2)
        if newer.table_exists():  # type: ignore[attr-defined]
            return newer.read()
        if provider.config.user_schema >= 2:
            older = versioned(1)
            if older.table_exists():  # type: ignore[attr-defined]
                return older.read()
    return provider.read()


def require_configured_schema(provider: BaseProvider) -> ProviderUsers:
    """Read without writes, rejecting schema drift before users can be applied."""
    users = read_schema_snapshot(provider)
    if users.schema_version != provider.config.user_schema:
        raise ProviderError(
            "Provider data schema differs from provider.user_schema.",
            suggestion=("Run `sftpwarden provider schema show` and deploy the matching config."),
        )
    return users
