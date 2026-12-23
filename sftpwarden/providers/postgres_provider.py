from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeAlias, cast

if TYPE_CHECKING:
    import psycopg

    _DictConnection: TypeAlias = psycopg.Connection[dict[str, Any]]

from sftpwarden.config import ProviderType
from sftpwarden.providers.base import BaseProvider
from sftpwarden.providers.postgres_transport import connect_postgres
from sftpwarden.providers.registry import register_provider
from sftpwarden.providers.sql import (
    create_sql_user_keys_table_if_missing_statement,
    create_sql_user_keys_table_statement,
    create_sql_users_table_statement,
    delete_missing_sql_users,
    delete_sql_user,
    execute_validated_sql,
    has_identity,
    prepare_identity_column,
    prepare_key_table,
    publish_sql_v3,
    published_sql_v3,
    schema_uses_key_table,
    sql_check_table_query,
    sql_select_user_keys_query,
    sql_select_users_query,
    sql_user_keys_table,
    upsert_sql_user,
    upsert_sql_users,
    users_from_sql_rows,
    validate_projection,
    validate_sql_read_query,
    validate_sql_table,
)
from sftpwarden.providers.sql_mutations import mutate_sql_user, replace_sql_snapshot
from sftpwarden.security.environment import resolve_provider_dsn
from sftpwarden.security.provider_errors import private_database_errors
from sftpwarden.users.models import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError


@register_provider
class PostgreSQLProvider(BaseProvider):
    """PostgreSQL-backed user provider."""

    provider_type = ProviderType.POSTGRESQL

    @classmethod
    def empty_text(cls) -> str:
        """Return an empty document for SQL providers.

        Returns
        -------
        str
            Empty string because SQL providers do not use seed files.
        """
        return ""

    @private_database_errors
    def read(self) -> ProviderUsers:
        """Read users from PostgreSQL.

        Returns
        -------
        ProviderUsers
            Users loaded from PostgreSQL.

        Raises
        ------
        ProviderError
            Raised when DSN or optional dependencies are missing.
        """
        dsn = self.config.dsn
        if not dsn:
            raise ProviderError("PostgreSQL provider requires dsn.")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        connection = cast(
            "_DictConnection",
            connect_postgres(
                psycopg,
                resolve_provider_dsn(dsn),
                row_factory=dict_row,
            ),
        )
        with connection, connection.cursor() as cursor:
            cursor.execute("set transaction isolation level repeatable read, read only")
            if self.config.user_schema < 3 and not self.config.query:
                self.identity_supported = has_identity(cursor, self.config.table)
            query = self.config.query or sql_select_users_query(
                self.config.table, self.config.user_schema, identity=self.identity_supported
            )
            if self.config.query:
                validate_sql_read_query(query)
            execute_validated_sql(cursor, query)
            if self.config.query and (
                self.config.user_schema == 3 or getattr(cursor, "description", None)
            ):
                validate_projection(cursor, self.config.user_schema)
            self.sql_reader = self.sql_credentials(cursor)
            rows = cursor.fetchall()
            key_rows = None
            if schema_uses_key_table(self.config.user_schema):
                execute_validated_sql(cursor, sql_select_user_keys_query(self.config.table))
                key_rows = cursor.fetchall()
            return self.snapshot(
                users_from_sql_rows(
                    rows,
                    key_rows=key_rows,
                    schema_version=self.config.user_schema,
                    credentials=self.sql_reader,
                )
            )

    @private_database_errors
    def write(self, users: ProviderUsers) -> None:
        """Replace the PostgreSQL users table with a desired user set.

        Parameters
        ----------
        users
            Desired provider users.
        """
        self.require_writable()
        if self.config.user_schema == 3 and users.schema_version < 3:
            raise ProviderError("Cannot downgrade schema v3.")
        if users.schema_version == 3:
            if self.config.user_schema != 3:
                raise ProviderError("Use a checked migration before publishing v3.")
            self.replace_if_unchanged(self.read(), users)
            return
        users = self.snapshot(users)
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider mutations require dsn.")
        self.ensure_schema_storage(users.schema_version)
        validate_sql_table(self.config.table)
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        with (
            connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
            connection.cursor() as cursor,
        ):
            upsert_sql_users(
                cursor,
                self.config.table,
                users,
                dialect="postgres",
                schema_version=users.schema_version,
                credentials=self.sql_credentials(cursor),
            )
            delete_missing_sql_users(cursor, self.config.table, users)

    @private_database_errors
    def upsert_user(self, user: SFTPUser) -> None:
        """Create or update one PostgreSQL user row.

        Parameters
        ----------
        user
            User to persist.
        """
        self.require_writable()
        if self.config.user_schema == 3:
            self.mutate_user(self.read(), user.username, user)
            return
        user = self.checked_user(user)
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider mutations require dsn.")
        self.ensure_schema_storage(self.config.user_schema)
        validate_sql_table(self.config.table)
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        with (
            connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
            connection.cursor() as cursor,
        ):
            upsert_sql_user(
                cursor,
                self.config.table,
                user,
                dialect="postgres",
                schema_version=self.config.user_schema,
                credentials=self.sql_credentials(cursor),
            )

    @private_database_errors
    def remove_user(self, username: str) -> None:
        """Remove one PostgreSQL user row.

        Parameters
        ----------
        username
            Username to remove.
        """
        self.require_writable()
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider mutations require dsn.")
        self.ensure_schema_storage(self.config.user_schema)
        validate_sql_table(self.config.table)
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        with (
            connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
            connection.cursor() as cursor,
        ):
            delete_sql_user(
                cursor,
                self.config.table,
                username,
                schema_version=self.config.user_schema,
            )

    def _checked_mutation(self, operation: Callable[[Any], None]) -> None:
        for attempt in range(3):
            try:
                self._mutation_transaction(operation)
                return
            except ProviderError:
                raise
            except Exception as exc:
                if getattr(exc, "sqlstate", None) in {"40001", "40P01"} and attempt < 2:
                    continue
                raise ProviderError(
                    "SQL mutation failed or conflicted; reload the provider before retrying."
                ) from exc

    def _mutation_transaction(self, operation: Callable[[Any], None]) -> None:
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider mutations require dsn.")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency."
            ) from exc
        with (
            connect_postgres(
                psycopg, resolve_provider_dsn(self.config.dsn), row_factory=dict_row
            ) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("set transaction isolation level serializable")
            cursor.execute("set local lock_timeout = '5s'")
            cursor.execute("set local statement_timeout = '20s'")
            operation(cursor)

    @private_database_errors
    def prepare_identity(self) -> None:
        """Add nullable IDs without upgrading the configured provider schema."""
        self.require_writable()
        self._checked_mutation(lambda cursor: prepare_identity_column(cursor, self.config.table))

    @private_database_errors
    def mutate_user(
        self,
        expected: ProviderUsers,
        username: str,
        replacement: SFTPUser | None,
        *,
        migrate_schema: bool = False,
    ) -> None:
        """Compare and edit one user while holding transactional row locks."""
        self.require_writable()
        if replacement is not None:
            replacement = self.checked_replacement(replacement, expected)
        if migrate_schema:
            self.ensure_schema_storage(expected.schema_version)
        self._checked_mutation(
            lambda cursor: mutate_sql_user(
                cursor,
                self.config.table,
                expected,
                username,
                replacement,
                dialect="postgres",
                source_schema=self.config.user_schema,
                migrate_schema=migrate_schema,
                provider=self,
            )
        )

    @private_database_errors
    def replace_if_unchanged(self, expected: ProviderUsers, replacement: ProviderUsers) -> None:
        """Check the complete source snapshot before a transactional bulk replacement."""
        self.require_writable()
        replacement = self.snapshot(replacement, expected)
        if (
            replacement.schema_version != expected.schema_version
            and replacement.schema_version != 3
        ):
            self.ensure_schema_storage(replacement.schema_version)
        self._checked_mutation(
            lambda cursor: replace_sql_snapshot(
                cursor, self.config.table, expected, replacement, dialect="postgres", provider=self
            )
        )

    @private_database_errors
    def table_exists(self) -> bool:
        """Return whether the configured PostgreSQL provider storage exists.

        Returns
        -------
        bool
            ``True`` when all tables required by the active schema can be queried.
        """
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider requires dsn.")
        validate_sql_table(self.config.table)
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        try:
            with (
                connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
                connection.cursor() as cursor,
            ):
                execute_validated_sql(cursor, sql_check_table_query(self.config.table))
                if self.config.user_schema == 3 and not published_sql_v3(cursor, self.config.table):
                    return False
                if schema_uses_key_table(self.config.user_schema):
                    execute_validated_sql(
                        cursor,
                        sql_check_table_query(sql_user_keys_table(self.config.table)),
                    )
                return True
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
            if sqlstate == "42P01":
                return False
            raise

    @private_database_errors
    def create_table(self) -> None:
        """Create the configured PostgreSQL users table."""
        self.require_writable()
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider requires dsn.")
        validate_sql_table(self.config.table)
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        with (
            connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
            connection.cursor() as cursor,
        ):
            execute_validated_sql(
                cursor, create_sql_users_table_statement(self.config.table, self.config.user_schema)
            )
            if self.config.user_schema == 3:
                prepare_key_table(cursor, self.config.table)
                publish_sql_v3(cursor, self.config.table)
            if schema_uses_key_table(self.config.user_schema):
                execute_validated_sql(
                    cursor,
                    create_sql_user_keys_table_statement(self.config.table),
                )

    @private_database_errors
    def ensure_schema_storage(self, schema_version: int) -> None:
        """Ensure tables required by a user schema exist."""
        self.require_writable()
        if not self.config.dsn:
            raise ProviderError("PostgreSQL provider requires dsn.")
        validate_sql_table(self.config.table)
        if not schema_uses_key_table(schema_version):
            return
        try:
            import psycopg
        except ImportError as exc:
            raise ProviderError(
                "PostgreSQL provider requires the postgres optional dependency.",
                suggestion='Install SFTPWarden with the "postgres" extra.',
            ) from exc
        with (
            connect_postgres(psycopg, resolve_provider_dsn(self.config.dsn)) as connection,
            connection.cursor() as cursor,
        ):
            execute_validated_sql(
                cursor,
                create_sql_user_keys_table_if_missing_statement(self.config.table),
            )
