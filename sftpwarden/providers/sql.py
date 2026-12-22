from __future__ import annotations

import json
import re
from typing import Any

from sftpwarden.security.sql_credentials import SQLCredentials
from sftpwarden.users.models import ProviderUsers, SFTPUser, SFTPUserKey
from sftpwarden.users.schemas import NAMED_KEYS, user_schema
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.json import strict_json_value

DEFAULT_SQL_USERS_TABLE = "sftp_users"
SQL_TABLE_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?$", flags=re.ASCII)
SQL_MUTATION_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|merge|replace)\b",
    re.IGNORECASE,
)
SQL_USER_COLUMNS = (
    "username",
    "public_keys",
    "password_hash",
    "uid",
    "gid",
    "upload_dir",
    "comment",
    "disabled",
)
SQL_CREATE_USER_COLUMNS = (
    "username varchar(32) primary key",
    "public_keys text",
    "password_hash text",
    "uid integer",
    "gid integer",
    "upload_dir varchar(255) not null default 'upload'",
    "comment text",
    "disabled boolean not null default false",
)
SQL_V3_ACCESS = (
    "shared_folder varchar(63)",
    "ftp_enabled boolean",
    "detached boolean",
    "password_scope varchar(8)",
    "ftp_password_hash text",
    "account_disabled boolean",
    "account_id varchar(32) unique",
)
SQL_V3_COLUMNS = (*SQL_USER_COLUMNS, *(col.split()[0] for col in SQL_V3_ACCESS))
SQL_V3_CHECK = (
    "check ((password_hash is null or ftp_password_hash is null) "
    "and (password_scope <> 'ftp_only' or password_hash is null) "
    "and (ftp_password_hash is null or (password_scope is not null "
    "and password_scope = 'ftp_only')) "
    "and (disabled or (shared_folder is null and not detached and not account_disabled)))"
)


def sql_columns(version: int, identity: bool = False) -> tuple[str, ...]:
    """Return the ordered projection shared by reads and writes."""
    if version == 3:
        return SQL_V3_COLUMNS
    return (*SQL_USER_COLUMNS, "account_id") if identity else SQL_USER_COLUMNS


def has_identity(cursor: Any, table: str) -> bool:
    """Discover the optional column in the current transaction without reading rows."""
    validate_sql_table(table)
    cursor.execute(f"select * from {table} where 1=0")  # noqa: S608
    return any(col[0] == "account_id" for col in cursor.description)


def prepare_identity_column(cursor: Any, table: str) -> None:
    """Keep preparation explicit and idempotent on existing SQL installations."""
    if not has_identity(cursor, table):
        cursor.execute(f"alter table {table} add column account_id varchar(32) unique")


def sql_v3_layout(cursor: Any, table: str) -> bool:
    """Detect a complete physical layout before checking publication."""
    validate_sql_table(table)
    cursor.execute(f"select * from {table} where 1=0")  # noqa: S608
    names = {col[0] for col in cursor.description}
    if not names.intersection(set(SQL_V3_COLUMNS) - set(sql_columns(1, True))):
        return False
    if not set(SQL_V3_COLUMNS).issubset(names):
        raise ProviderError("Incomplete SQL v3 storage.")
    return True


def prepare_key_table(cursor: Any, table: str) -> None:
    """Prepare storage without marking an interrupted migration as complete."""
    validate_sql_table(table)
    cursor.execute(
        f"create table if not exists {table}_ftp_keys (id integer primary key, envelope text)"
    )


def publish_sql_v3(cursor: Any, table: str) -> None:
    """Publish the singleton marker atomically with the account rows."""
    validate_sql_table(table)
    cursor.execute(f"insert into {table}_ftp_keys (id) values (1)")  # noqa: S608


def published_sql_v3(cursor: Any, table: str, *, layout_checked: bool = False) -> bool:
    """Distinguish prepared columns from a committed v3 snapshot."""
    validate_sql_table(table)
    if not layout_checked and not sql_v3_layout(cursor, table):
        return False
    cursor.execute(f"select id from {table}_ftp_keys where id=1")  # noqa: S608
    if cursor.fetchone() is not None:
        return True
    cursor.execute(
        f"select 1 from {table} where account_disabled is not null "  # noqa: S608
        "or ftp_password_hash is not null limit 1"
    )  # noqa: S608
    if cursor.fetchone() is not None:
        raise ProviderError("Missing SQL schema publication marker.")
    return False


def prepare_sql_v3(cursor: Any, table: str, *, dialect: str) -> None:
    """Prepare nullable policy columns in one retryable DDL statement."""
    prepare_key_table(cursor, table)
    if sql_v3_layout(cursor, table):
        return
    change = (
        "modify column upload_dir varchar(255) null default null"
        if dialect == "mysql"
        else "alter column upload_dir drop not null, alter column upload_dir drop default"
    )
    fields = SQL_V3_ACCESS[:-1] if has_identity(cursor, table) else SQL_V3_ACCESS
    additions = ", ".join(f"add column {col}" for col in fields)
    cursor.execute(f"alter table {table} {change}, {additions}, add {SQL_V3_CHECK}")


def validate_projection(cursor: Any, schema_version: int) -> None:
    """Check custom result metadata even for an empty query."""
    names = [col[0] for col in cursor.description]
    if len(set(names)) != len(names) or (schema_version == 3 and set(names) != set(SQL_V3_COLUMNS)):
        raise ProviderError("Invalid SQL policy projection.")
    if schema_version < 3 and set(names).intersection(
        set(SQL_V3_COLUMNS) - set(sql_columns(1, True))
    ):
        raise ProviderError("A legacy projection contains v3 policy columns.")


SQL_USER_KEY_COLUMNS = (
    "username",
    "name",
    "public_key",
    "fingerprint",
    "comment",
    "disabled",
    "created_at",
    "updated_at",
    "expires_at",
    "source",
    "metadata",
)
SQL_CREATE_USER_KEY_COLUMNS = (
    "username varchar(32) not null",
    "name varchar(64) not null",
    "public_key text not null",
    "fingerprint varchar(128) not null",
    "comment text",
    "disabled boolean not null default false",
    "created_at text",
    "updated_at text",
    "expires_at text",
    "source text",
    "metadata text",
    "primary key (username, name)",
    "unique (fingerprint)",
)


def validate_sql_table(table: str) -> None:
    """Validate a SQL table identifier.

    Parameters
    ----------
    table
        Table name or schema-qualified table name.

    Raises
    ------
    ProviderError
        Raised when the table name is unsafe.
    """
    if not SQL_TABLE_RE.fullmatch(table):
        raise ProviderError("SQL provider table name is invalid.")


def validate_sql_read_query(query: str) -> None:
    """Validate a custom SQL read query.

    Parameters
    ----------
    query
        SQL query supplied in provider config.

    Raises
    ------
    ProviderError
        Raised when the query is empty, multi-statement, or mutating.
    """
    normalized = query.strip()
    if not normalized:
        raise ProviderError("SQL provider query cannot be empty.")
    if ";" in normalized:
        raise ProviderError("SQL provider query must contain a single read-only statement.")
    first_word = normalized.split(None, 1)[0].lower()
    if first_word not in {"select", "with"}:
        raise ProviderError("SQL provider query must start with SELECT or WITH.")
    if SQL_MUTATION_RE.search(normalized):
        raise ProviderError("SQL provider query must be read-only.")


def sql_select_users_query(
    table: str = DEFAULT_SQL_USERS_TABLE, schema_version: int = 1, *, identity: bool = False
) -> str:
    """Build the default SQL users query.

    Parameters
    ----------
    table
        Users table name.

    Returns
    -------
    str
        SQL select query.
    """
    validate_sql_table(table)
    return (
        f"select {', '.join(sql_columns(schema_version, identity))} from {table} order by username"  # noqa: S608
    )


def sql_user_keys_table(table: str = DEFAULT_SQL_USERS_TABLE) -> str:
    """Return the schema v2 key table name for a users table."""
    validate_sql_table(table)
    if "." in table:
        schema_name, table_name = table.rsplit(".", 1)
        keys_name = (
            "sftp_user_keys" if table_name == DEFAULT_SQL_USERS_TABLE else f"{table_name}_keys"
        )
        key_table = f"{schema_name}.{keys_name}"
    else:
        key_table = "sftp_user_keys" if table == DEFAULT_SQL_USERS_TABLE else f"{table}_keys"
    validate_sql_table(key_table)
    return key_table


def sql_select_user_keys_query(table: str = DEFAULT_SQL_USERS_TABLE) -> str:
    """Build the default schema v2 SQL user keys query."""
    key_table = sql_user_keys_table(table)
    return (
        f"select {', '.join(SQL_USER_KEY_COLUMNS)} from {key_table} "  # noqa: S608
        "order by username, name"
    )


def sql_check_table_query(table: str = DEFAULT_SQL_USERS_TABLE) -> str:
    """Build a lightweight SQL users table existence query.

    Parameters
    ----------
    table
        Users table name.

    Returns
    -------
    str
        Query that succeeds when the table exists.
    """
    validate_sql_table(table)
    return f"select 1 from {table} limit 1"  # noqa: S608


def create_sql_users_table_statement(
    table: str = DEFAULT_SQL_USERS_TABLE, schema_version: int = 1
) -> str:
    """Build the SQL users table creation statement.

    Parameters
    ----------
    table
        Users table name.

    Returns
    -------
    str
        ``CREATE TABLE`` statement for the default provider schema.
    """
    validate_sql_table(table)
    columns = ", ".join(SQL_CREATE_USER_COLUMNS)
    if schema_version == 3:
        columns = (
            columns.replace(" not null default 'upload'", "")
            + ", "
            + ", ".join((*SQL_V3_ACCESS, SQL_V3_CHECK))
        )
    else:
        columns += ", account_id varchar(32) unique"
    return f"create table {table} ({columns})"  # noqa: S608


def create_sql_user_keys_table_statement(table: str = DEFAULT_SQL_USERS_TABLE) -> str:
    """Build the SQL key table creation statement for schema v2."""
    key_table = sql_user_keys_table(table)
    columns = ", ".join(SQL_CREATE_USER_KEY_COLUMNS)
    return f"create table {key_table} ({columns})"  # noqa: S608


def create_sql_user_keys_table_if_missing_statement(
    table: str = DEFAULT_SQL_USERS_TABLE,
) -> str:
    """Build an idempotent SQL key table creation statement for schema migrations."""
    return create_sql_user_keys_table_statement(table).replace(
        "create table ",
        "create table if not exists ",
        1,
    )


def schema_uses_key_table(schema_version: int) -> bool:
    """Return whether a user schema stores named keys in a key table."""
    return user_schema(schema_version).supports(NAMED_KEYS)


def users_from_sql_rows(
    rows: list[dict[str, Any]],
    *,
    key_rows: list[dict[str, Any]] | None = None,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
) -> ProviderUsers:
    """Convert SQL result rows into provider users.

    Parameters
    ----------
    rows
        Mapping rows returned by a SQL driver.

    Returns
    -------
    ProviderUsers
        Validated provider users.
    """
    try:
        return _users_from_sql_rows(
            rows, key_rows=key_rows, schema_version=schema_version, credentials=credentials
        )
    except (ValueError, TypeError, KeyError, ProviderError):
        raise ProviderError(
            "Invalid SQL provider data.",
            suggestion="Check user/key fields, booleans and JSON metadata before retrying.",
        ) from None


def _sql_metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    metadata = strict_json_value(value) if isinstance(value, str) else value
    if not isinstance(metadata, dict):
        raise ValueError("SQL key metadata must be an object")
    return metadata


def _sql_public_keys(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, (list, tuple)) or not all(isinstance(key, str) for key in value):
        raise ValueError("SQL public_keys must contain strings")
    return [key.strip() for key in value if key.strip()]


def _users_from_sql_rows(
    rows: list[dict[str, Any]],
    *,
    key_rows: list[dict[str, Any]] | None,
    schema_version: int,
    credentials: SQLCredentials | None,
) -> ProviderUsers:
    keys_by_username: dict[str, list[SFTPUserKey]] = {}
    uses_key_table = schema_uses_key_table(schema_version)
    if uses_key_table:
        if key_rows is None:
            raise ValueError("SQL schema v2 requires a complete key-row result")
        for row in key_rows:
            username = SFTPUser.validate_username(row["username"])
            key = SFTPUserKey(
                name=row["name"],
                public_key=row["public_key"],
                fingerprint=row.get("fingerprint"),
                comment=row.get("comment"),
                disabled=parse_sql_bool(row.get("disabled", False)),
                created_at=row.get("created_at"),
                updated_at=row.get("updated_at"),
                expires_at=row.get("expires_at"),
                source=row.get("source"),
                metadata=_sql_metadata(row.get("metadata")),
            )
            keys_by_username.setdefault(username, []).append(key)
    users: list[SFTPUser] = []
    for row in rows:
        policy: dict[str, Any] = {"account_id": row.get("account_id")}
        disabled = parse_sql_bool(row.get("disabled", False))
        if schema_version == 3:
            if not set(SQL_V3_COLUMNS).issubset(row):
                raise ProviderError("Missing v3 columns.")
            account_disabled = parse_sql_bool(row["account_disabled"])
            detached = parse_sql_bool(row["detached"])
            if disabled != bool(account_disabled or detached or row["shared_folder"]):
                raise ProviderError("Unsafe legacy account projection.")
            disabled = account_disabled
            encrypted = row["ftp_password_hash"]
            if encrypted is not None and credentials is None:
                raise ProviderError("Missing SQL credential store.")
            policy = dict(
                shared_folder=row["shared_folder"],
                account_id=row["account_id"],
                detached=detached,
                ftp_enabled=parse_sql_bool(row["ftp_enabled"]),
                password_scope=row["password_scope"],
                ftp_password_hash=credentials.decrypt(row["username"], encrypted)
                if credentials and encrypted is not None
                else None,
            )
        elif set(row).intersection(set(SQL_V3_COLUMNS) - set(sql_columns(1, True))):
            raise ProviderError("Unexpected v3 fields.")
        users.append(
            SFTPUser(
                username=row["username"],
                public_keys=[] if uses_key_table else _sql_public_keys(row.get("public_keys")),
                keys=keys_by_username.get(str(row["username"]), []),
                password_hash=row.get("password_hash"),
                uid=row.get("uid"),
                gid=row.get("gid"),
                upload_dir=row["upload_dir"]
                if schema_version == 3
                else "upload"
                if row.get("upload_dir") in (None, "")
                else row["upload_dir"],
                comment=row.get("comment"),
                disabled=disabled,
                **policy,
            )
        )
    return ProviderUsers(schema_version=user_schema(schema_version).version, users=users)


def parse_sql_bool(value: Any) -> bool:
    """Parse a database boolean value.

    Parameters
    ----------
    value
        Raw database value.

    Returns
    -------
    bool
        Parsed boolean value.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, bytes) and value in (b"\x00", b"\x01"):
        return value == b"\x01"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "t", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "f", "no", "n", "off"}:
            return False
    raise ProviderError("Invalid SQL provider boolean value.")


def sql_user_row(
    user: SFTPUser,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
    *,
    identity: bool = False,
) -> tuple[Any, ...]:
    """Convert a user to a SQL parameter row.

    Parameters
    ----------
    user
        User to persist.

    Returns
    -------
    tuple[Any, ...]
        Row values matching ``SQL_USER_COLUMNS``.
    """
    user.validate_schema(schema_version)
    policy: tuple[Any, ...] = (user.account_id,) if identity or user.account_id else ()
    if schema_version == 3:
        if user.ftp_password_hash is not None and credentials is None:
            raise ProviderError("A managed key is required for SQL FTP credentials.")
        encrypted = (
            credentials.encrypt(user.username, user.ftp_password_hash)
            if credentials and user.ftp_password_hash is not None
            else None
        )
        policy = (
            user.shared_folder,
            user.ftp_enabled,
            user.detached,
            user.password_scope,
            encrypted,
            user.disabled,
            user.account_id,
        )
    return (
        user.username,
        "\n".join(user.public_keys),
        user.password_hash,
        user.uid,
        user.gid,
        user.upload_dir,
        user.comment,
        bool(user.disabled or user.shared_folder or user.detached),
        *policy,
    )


def sql_user_key_row(username: str, key: SFTPUserKey) -> tuple[Any, ...]:
    """Convert a key to SQL parameter values."""
    return (
        username,
        key.name,
        key.public_key,
        key.fingerprint,
        key.comment,
        key.disabled,
        key.created_at.isoformat() if key.created_at else None,
        key.updated_at.isoformat() if key.updated_at else None,
        key.expires_at.isoformat() if key.expires_at else None,
        key.source,
        json.dumps(key.metadata, sort_keys=True, allow_nan=False) if key.metadata else None,
    )


def execute_validated_sql(cursor: Any, statement: str, params: Any | None = None) -> Any:
    """Execute a SQL statement that has already passed local validation.

    Parameters
    ----------
    cursor
        Database cursor.
    statement
        SQL statement generated by SFTPWarden or validated with
        ``validate_sql_read_query``.
    params
        Optional query parameters.

    Returns
    -------
    Any
        Driver-specific execute result.
    """
    if params is None:
        return cursor.execute(statement)
    return cursor.execute(statement, params)


def upsert_sql_users(
    cursor: Any,
    table: str,
    users: ProviderUsers,
    *,
    dialect: str,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
    replace_keys: bool = True,
) -> None:
    """Upsert users with a SQL dialect-specific statement.

    Parameters
    ----------
    cursor
        Database cursor.
    table
        Users table name.
    users
        Users to persist.
    dialect
        SQL dialect, either ``mysql`` or ``postgres``.
    """
    validate_sql_table(table)
    uses_key_table = replace_keys and schema_uses_key_table(schema_version)
    if not users.users:
        if uses_key_table:
            replace_sql_user_keys(cursor, table, users, dialect=dialect)
        return
    identity = any(u.account_id for u in users.users)
    selected = sql_columns(schema_version, identity)
    columns = ", ".join(selected)
    placeholders = ", ".join(["%s"] * len(selected))
    if dialect == "mysql":
        updates = ", ".join(
            f"{column}=values({column})" for column in selected if column != "username"
        )
        statement = (
            f"insert into {table} ({columns}) values ({placeholders}) "  # noqa: S608
            f"on duplicate key update {updates}"
        )
    elif dialect == "postgres":
        updates = ", ".join(
            f"{column}=excluded.{column}" for column in selected if column != "username"
        )
        statement = (
            f"insert into {table} ({columns}) values ({placeholders}) "  # noqa: S608
            f"on conflict (username) do update set {updates}"
        )
    else:
        raise ProviderError(f"Unsupported SQL dialect: {dialect}")
    cursor.executemany(
        statement,
        [
            sql_user_row(user, schema_version, credentials, identity=identity)
            for user in users.users
        ],
    )
    if uses_key_table:
        replace_sql_user_keys(cursor, table, users, dialect=dialect)


def replace_sql_user_keys(cursor: Any, table: str, users: ProviderUsers, *, dialect: str) -> None:
    """Replace schema v2 key rows for a complete desired user set."""
    key_table = sql_user_keys_table(table)
    execute_validated_sql(cursor, f"delete from {key_table}")  # noqa: S608
    key_rows = [
        sql_user_key_row(user.username, key) for user in users.users for key in user.key_objects()
    ]
    if not key_rows:
        return
    columns = ", ".join(SQL_USER_KEY_COLUMNS)
    placeholders = ", ".join(["%s"] * len(SQL_USER_KEY_COLUMNS))
    statement = f"insert into {key_table} ({columns}) values ({placeholders})"  # noqa: S608
    cursor.executemany(statement, key_rows)


def replace_sql_user_keys_for_user(
    cursor: Any,
    table: str,
    user: SFTPUser,
    *,
    dialect: str,
) -> None:
    """Replace schema v2 key rows for one user."""
    key_table = sql_user_keys_table(table)
    execute_validated_sql(
        cursor,
        f"delete from {key_table} where username = %s",  # noqa: S608
        [user.username],
    )
    key_rows = [sql_user_key_row(user.username, key) for key in user.key_objects()]
    if not key_rows:
        return
    columns = ", ".join(SQL_USER_KEY_COLUMNS)
    placeholders = ", ".join(["%s"] * len(SQL_USER_KEY_COLUMNS))
    statement = f"insert into {key_table} ({columns}) values ({placeholders})"  # noqa: S608
    cursor.executemany(statement, key_rows)


def upsert_sql_user(
    cursor: Any,
    table: str,
    user: SFTPUser,
    *,
    dialect: str,
    schema_version: int = 1,
    credentials: SQLCredentials | None = None,
) -> None:
    """Upsert a single user.

    Parameters
    ----------
    cursor
        Database cursor.
    table
        Users table name.
    user
        User to persist.
    dialect
        SQL dialect, either ``mysql`` or ``postgres``.
    """
    upsert_sql_users(
        cursor,
        table,
        ProviderUsers(schema_version=schema_version, users=[user]),
        dialect=dialect,
        schema_version=schema_version,
        credentials=credentials,
        replace_keys=False,
    )
    if schema_uses_key_table(schema_version):
        replace_sql_user_keys_for_user(cursor, table, user, dialect=dialect)


def delete_sql_user(
    cursor: Any,
    table: str,
    username: str,
    *,
    schema_version: int = 1,
) -> None:
    """Delete a single user from a SQL provider table.

    Parameters
    ----------
    cursor
        Database cursor.
    table
        Users table name.
    username
        Username to delete.
    """
    validate_sql_table(table)
    if schema_uses_key_table(schema_version):
        key_table = sql_user_keys_table(table)
        execute_validated_sql(
            cursor,
            f"delete from {key_table} where username = %s",  # noqa: S608
            [username],
        )
    execute_validated_sql(cursor, f"delete from {table} where username = %s", [username])  # noqa: S608
    if getattr(cursor, "rowcount", 1) == 0:
        raise ProviderError(f"Unknown user: {username}", suggestion="Run `sftpwarden users`.")


def delete_missing_sql_users(cursor: Any, table: str, users: ProviderUsers) -> None:
    """Delete SQL users that are missing from a desired provider set.

    Parameters
    ----------
    cursor
        Database cursor.
    table
        Users table name.
    users
        Desired provider users.
    """
    validate_sql_table(table)
    usernames = [user.username for user in users.users]
    if not usernames:
        execute_validated_sql(cursor, f"delete from {table}")  # noqa: S608
        return
    placeholders = ", ".join(["%s"] * len(usernames))
    execute_validated_sql(
        cursor,
        f"delete from {table} where username not in ({placeholders})",  # noqa: S608
        usernames,
    )
