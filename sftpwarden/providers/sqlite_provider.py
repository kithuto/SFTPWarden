from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from sftpwarden.config import ProviderType
from sftpwarden.providers.base import FileProvider
from sftpwarden.providers.mutations import prepare_user_mutation, require_unchanged_snapshot
from sftpwarden.providers.registry import register_provider
from sftpwarden.providers.sql import (
    DEFAULT_SQL_USERS_TABLE,
    SQL_USER_COLUMNS,
    SQL_USER_KEY_COLUMNS,
    create_sql_user_keys_table_if_missing_statement,
    create_sql_users_table_statement,
    has_identity,
    schema_uses_key_table,
    sql_columns,
    sql_select_user_keys_query,
    sql_select_users_query,
    sql_user_key_row,
    sql_user_keys_table,
    sql_user_row,
    users_from_sql_rows,
    validate_sql_table,
)
from sftpwarden.security.sql_credentials import SQLCredentials
from sftpwarden.users.models import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.files import chmod_private


@register_provider
class SQLiteProvider(FileProvider):
    """SQLite-backed user provider."""

    provider_type = ProviderType.SQLITE

    @classmethod
    def empty_text(cls) -> str:
        """Return an empty document placeholder for SQLite providers.

        Returns
        -------
        str
            Empty string because SQLite providers use a database file.
        """
        return ""

    def read(self) -> ProviderUsers:
        """Read users from SQLite.

        Returns
        -------
        ProviderUsers
            Users loaded from SQLite.
        """
        path = self.ensure_exists()
        validate_sql_table(self.config.table)
        with closing(self._connect(path)) as connection:
            try:
                # One read snapshot for users and keys; no read-time migrations.
                connection.execute("begin")
                return self._read_users(connection, self.config.user_schema)
            except sqlite3.DatabaseError as exc:
                raise ProviderError(
                    "Cannot read SQLite provider schema.",
                    suggestion=(
                        "Check the configured user_schema and explicitly initialize or migrate "
                        "storage before refreshing."
                    ),
                ) from exc

    def prepare_identity(self) -> None:
        """Add a nullable column to an existing table without rewriting user records."""
        self.require_writable()
        table = self.config.table
        validate_sql_table(table)
        with (
            self.writer_lock(),
            closing(self._connect(self.ensure_exists(), write=True)) as connection,
        ):
            try:
                connection.execute("begin immediate")
                if not has_identity(connection.cursor(), table):
                    connection.execute(f"alter table {table} add column account_id text")
                    connection.execute(
                        f"create unique index {table}_account_id on {table}(account_id)"
                    )
                connection.commit()
            except sqlite3.DatabaseError:
                raise ProviderError("Unable to prepare SQLite account identities.") from None

    def _read_users(self, connection: sqlite3.Connection, schema_version: int) -> ProviderUsers:
        self.identity_supported = schema_version == 3 or has_identity(
            connection.cursor(), self.config.table
        )
        rows = connection.execute(
            sql_select_users_query(
                self.config.table, schema_version, identity=self.identity_supported
            )
        ).fetchall()
        self.sql_reader = self.sql_credentials(connection.cursor())
        keys = None
        if schema_uses_key_table(schema_version):
            keys = connection.execute(sql_select_user_keys_query(self.config.table)).fetchall()
        return self.snapshot(
            users_from_sql_rows(
                [dict(row) for row in rows],
                key_rows=[dict(row) for row in keys] if keys is not None else None,
                schema_version=schema_version,
                credentials=self.sql_reader,
            )
        )

    def _write(self, users: ProviderUsers) -> None:
        """Replace SQLite users with a desired user set.

        Parameters
        ----------
        users
            Desired provider users.
        """
        path = self.ensure_parent_dir()
        validate_sql_table(self.config.table)
        with closing(self._connect(path, write=True)) as connection:
            connection.execute("begin immediate")
            self._replace_users(connection, users)
            connection.commit()
        chmod_private(path)

    def _replace_users(self, connection: sqlite3.Connection, users: ProviderUsers) -> None:
        ensure_sqlite_schema(connection, self.config.table, schema_version=users.schema_version)
        upsert_sqlite_users(
            connection,
            self.config.table,
            users,
            schema_version=users.schema_version,
            credentials=self.sql_credentials(connection.cursor()),
        )
        delete_missing_sqlite_users(connection, self.config.table, users)
        if schema_uses_key_table(users.schema_version):
            key_table = sql_user_keys_table(self.config.table)
            connection.execute(
                f"delete from {key_table} where username not in "  # noqa: S608
                f"(select username from {self.config.table})"
            )

    def mutate_user(
        self,
        expected: ProviderUsers,
        username: str,
        replacement: SFTPUser | None,
        *,
        migrate_schema: bool = False,
    ) -> None:
        """Hold the SQLite write transaction across comparison and the user/key edit."""
        with (
            self.writer_lock(),
            closing(self._connect(self.ensure_exists(), write=True)) as connection,
        ):
            connection.execute("begin immediate")
            source_schema = self.config.user_schema if migrate_schema else expected.schema_version
            current = self._read_users(connection, source_schema)
            if replacement is not None:
                replacement = self.checked_replacement(replacement, expected)
            merged, migrated = prepare_user_mutation(
                current, expected, username, replacement, migrate_schema=migrate_schema
            )
            if migrated:
                self._replace_users(connection, merged)
            elif replacement is None:
                connection.execute(
                    f"delete from {self.config.table} where username = ?",  # noqa: S608
                    (username,),
                )
                if schema_uses_key_table(current.schema_version):
                    connection.execute(
                        f"delete from {sql_user_keys_table(self.config.table)} where username = ?",  # noqa: S608
                        (username,),
                    )
            else:
                upsert_sqlite_users(
                    connection,
                    self.config.table,
                    ProviderUsers(schema_version=current.schema_version, users=[replacement]),
                    schema_version=current.schema_version,
                    credentials=self.sql_credentials(connection.cursor()),
                )
            connection.commit()

    def replace_if_unchanged(self, expected: ProviderUsers, replacement: ProviderUsers) -> None:
        """Atomically compare and replace an import or schema migration snapshot."""
        with (
            self.writer_lock(),
            closing(self._connect(self.ensure_exists(), write=True)) as connection,
        ):
            connection.execute("begin immediate")
            require_unchanged_snapshot(
                self._read_users(connection, expected.schema_version), expected
            )
            replacement = self.snapshot(replacement, expected)
            if expected.schema_version < 3 and replacement.schema_version == 3:
                _rebuild_sqlite_users(connection, self.config.table)
            self._replace_users(connection, replacement)
            connection.commit()

    def _upsert_user(self, user: SFTPUser) -> None:
        """Create or update one SQLite user row.

        Parameters
        ----------
        user
            User to persist.
        """
        if self.config.user_schema == 3 and self.require_path().exists():
            current = self.read()
            user = self.checked_replacement(user, current)
        path = self.ensure_parent_dir()
        validate_sql_table(self.config.table)
        with closing(self._connect(path, write=True)) as connection:
            ensure_sqlite_schema(
                connection,
                self.config.table,
                schema_version=self.config.user_schema,
            )
            upsert_sqlite_users(
                connection,
                self.config.table,
                ProviderUsers(schema_version=self.config.user_schema, users=[user]),
                schema_version=self.config.user_schema,
                credentials=self.sql_credentials(connection.cursor()),
            )
            connection.commit()
        chmod_private(path)

    def _remove_user(self, username: str) -> None:
        """Remove one SQLite user row.

        Parameters
        ----------
        username
            Username to remove.
        """
        path = self.ensure_exists()
        validate_sql_table(self.config.table)
        with closing(self._connect(path, write=True)) as connection:
            ensure_sqlite_schema(
                connection,
                self.config.table,
                schema_version=self.config.user_schema,
            )
            cursor = connection.execute(
                f"delete from {self.config.table} where username = ?",  # noqa: S608
                (username,),
            )
            if cursor.rowcount == 0:
                raise ProviderError(
                    f"Unknown user: {username}", suggestion="Run `sftpwarden users`."
                )
            if schema_uses_key_table(self.config.user_schema):
                key_table = sql_user_keys_table(self.config.table)
                connection.execute(
                    f"delete from {key_table} where username = ?",  # noqa: S608
                    (username,),
                )
            connection.commit()

    def table_exists(self) -> bool:
        """Return whether the configured SQLite provider storage exists.

        Returns
        -------
        bool
            ``True`` when all tables required by the active schema exist.
        """
        path = self.require_path()
        if not path.exists():
            return False
        validate_sql_table(self.config.table)
        with closing(self._connect(path)) as connection:
            row = connection.execute(
                "select 1 from sqlite_master where type = 'table' and name = ?",
                (self.config.table,),
            ).fetchone()
            if row is None:
                return False
            if self.config.user_schema == 3 and not _sqlite_v3(connection, self.config.table):
                return False
            if not schema_uses_key_table(self.config.user_schema):
                return True
            key_table = sql_user_keys_table(self.config.table)
            key_row = connection.execute(
                "select 1 from sqlite_master where type = 'table' and name = ?",
                (key_table,),
            ).fetchone()
            return key_row is not None

    def create_table(self) -> None:
        """Create the configured SQLite users table."""
        self.ensure_schema_storage(self.config.user_schema)

    def ensure_schema_storage(self, schema_version: int) -> None:
        """Serialize explicit initialization/migration with provider mutations."""
        with self.writer_lock():
            self._ensure_schema_storage(schema_version)

    def _ensure_schema_storage(self, schema_version: int) -> None:
        """Ensure tables required by a user schema exist while holding the writer lock."""
        path = self.ensure_parent_dir()
        validate_sql_table(self.config.table)
        with closing(self._connect(path, write=True)) as connection:
            ensure_sqlite_schema(connection, self.config.table, schema_version=schema_version)
            connection.commit()
        chmod_private(path)

    def _connect(self, path: Path, *, write: bool = False) -> sqlite3.Connection:
        """Open a configured SQLite connection with safe runtime pragmas."""
        connection = (
            sqlite3.connect(path)
            if write
            else sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        )
        connection.row_factory = sqlite3.Row
        connection.execute("pragma busy_timeout = 5000")
        if write:
            connection.execute("pragma journal_mode = delete")
        return connection


def _sqlite_v3(connection: sqlite3.Connection, table: str) -> bool:
    columns = {row[1] for row in connection.execute(f"pragma table_info({table})")}
    if not columns.intersection(set(sql_columns(3)) - set(sql_columns(1, True))):
        return False
    if not set(sql_columns(3)).issubset(columns):
        raise ProviderError("Incomplete SQLite v3 storage.")
    return True


def _rebuild_sqlite_users(connection: sqlite3.Connection, table: str) -> None:
    """Replace only the managed legacy table inside the checked write transaction."""
    validate_sql_table(table)
    columns = tuple(row[1] for row in connection.execute(f"pragma table_info({table})"))
    extra = connection.execute(
        "select 1 from sqlite_master where tbl_name=? and type in ('index','trigger') "
        "and sql is not null and sql<>?",
        (table, f"CREATE UNIQUE INDEX {table}_account_id on {table}(account_id)"),
    ).fetchone()
    if columns not in (SQL_USER_COLUMNS, sql_columns(1, True)) or extra:
        raise ProviderError("Custom SQLite storage requires an upstream migration.")
    # All rows are republished from the locked snapshot. DDL rolls back with the data.
    connection.execute(f"drop table {table}")


def ensure_sqlite_schema(
    connection: sqlite3.Connection,
    table: str = DEFAULT_SQL_USERS_TABLE,
    *,
    schema_version: int = 1,
) -> None:
    """Ensure the SQLite users table exists.

    Parameters
    ----------
    connection
        SQLite connection.
    table
        Users table name.
    """
    validate_sql_table(table)
    statement = create_sql_users_table_statement(table, schema_version).replace(
        "create table ", "create table if not exists ", 1
    )
    if schema_version < 3:
        statement = (
            statement.replace("varchar(32)", "text")
            .replace("varchar(255)", "text")
            .replace("boolean not null default false", "integer not null default 0")
        )
    connection.execute(statement)
    if _sqlite_v3(connection, table) != (schema_version == 3):
        raise ProviderError("Use an explicit migration to change SQLite schema.")
    if schema_uses_key_table(schema_version):
        key_statement = create_sql_user_keys_table_if_missing_statement(table)
        connection.execute(key_statement.replace(" boolean ", " integer "))


def upsert_sqlite_users(
    connection: sqlite3.Connection,
    table: str,
    users: ProviderUsers,
    *,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
) -> None:
    """Upsert users into SQLite.

    Parameters
    ----------
    connection
        SQLite connection.
    table
        Users table name.
    users
        Users to persist.
    """
    validate_sql_table(table)
    uses_key_table = schema_uses_key_table(schema_version)
    if not users.users:
        if uses_key_table:
            replace_sqlite_user_keys(connection, table, users)
        return
    identity = any(u.account_id for u in users.users)
    selected = sql_columns(schema_version, identity)
    columns = ", ".join(selected)
    placeholders = ", ".join(["?"] * len(selected))
    updates = ", ".join(
        f"{column}=excluded.{column}" for column in selected if column != "username"
    )
    connection.executemany(
        f"insert into {table} ({columns}) values ({placeholders}) "  # noqa: S608
        f"on conflict(username) do update set {updates}",
        [
            sqlite_user_row(user, schema_version, credentials, identity=identity)
            for user in users.users
        ],
    )
    if uses_key_table:
        replace_sqlite_user_keys(connection, table, users)


def replace_sqlite_user_keys(
    connection: sqlite3.Connection,
    table: str,
    users: ProviderUsers,
) -> None:
    """Replace schema v2 SQLite key rows for a desired user set."""
    key_table = sql_user_keys_table(table)
    connection.executemany(
        f"delete from {key_table} where username = ?",  # noqa: S608
        [(user.username,) for user in users.users],
    )
    key_rows = [
        sqlite_user_key_row(user.username, key)
        for user in users.users
        for key in user.key_objects()
    ]
    if not key_rows:
        return
    columns = ", ".join(SQL_USER_KEY_COLUMNS)
    placeholders = ", ".join(["?"] * len(SQL_USER_KEY_COLUMNS))
    connection.executemany(
        f"insert into {key_table} ({columns}) values ({placeholders})",  # noqa: S608
        key_rows,
    )


def delete_missing_sqlite_users(
    connection: sqlite3.Connection, table: str, users: ProviderUsers
) -> None:
    """Delete SQLite users that are missing from a desired provider set.

    Parameters
    ----------
    connection
        SQLite connection.
    table
        Users table name.
    users
        Desired provider users.
    """
    validate_sql_table(table)
    usernames = [user.username for user in users.users]
    if not usernames:
        connection.execute(f"delete from {table}")  # noqa: S608
        return
    placeholders = ", ".join(["?"] * len(usernames))
    connection.execute(
        f"delete from {table} where username not in ({placeholders})",  # noqa: S608
        usernames,
    )


def sqlite_user_row(
    user: SFTPUser,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
    *,
    identity: bool = False,
) -> tuple[Any, ...]:
    """Convert a user to SQLite row values.

    Parameters
    ----------
    user
        User to persist.

    Returns
    -------
    tuple[Any, ...]
        SQLite-compatible row values.
    """
    row = list(sql_user_row(user, schema_version, credentials, identity=identity))
    row[7] = int(row[7])
    return tuple(row)


def sqlite_user_key_row(username: str, key: Any) -> tuple[Any, ...]:
    """Convert a key to SQLite-compatible row values."""
    row = list(sql_user_key_row(username, key))
    row[5] = int(key.disabled)
    return tuple(row)
