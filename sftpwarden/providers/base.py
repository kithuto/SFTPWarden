from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sftpwarden.config import ProviderConfig, ProviderType, SFTPWardenConfig
from sftpwarden.security.sql_credentials import SQLCredentials
from sftpwarden.users import service
from sftpwarden.users.models import ProviderUsers, SFTPUser
from sftpwarden.users.policy import canonical_user, canonical_users
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.persistence import (
    file_lock,
    migration_marker,
    pending_deploy_marker,
    reject_symlink,
)


class BaseProvider(ABC):
    """Base class for all user providers.

    Parameters
    ----------
    config
        Provider configuration.
    path
        Optional local provider file path.
    """

    provider_type: ProviderType
    mutable: bool = True

    def __init__(self, config: ProviderConfig, *, path: Path | None = None) -> None:
        self.config = config
        self.path = path
        self.project: SFTPWardenConfig | None = None
        self.state_dir: Path | None = None
        self.recovery_key: bytes | None = None
        self.sql_reader: SQLCredentials | None = None
        self.identity_supported = True
        self._private_assignment: SFTPUser | None = None
        self._promotion: SFTPUser | None = None

    def promote_password(self, expected: ProviderUsers, replacement: SFTPUser) -> None:
        """Publish only a reviewed, exact scope change under the provider's guard."""
        from sftpwarden.users.policy import ftp_verifier

        old = service.find_user(expected, replacement.username)
        if (
            expected.schema_version != 3
            or old.password_scope != "ftp_only"
            or not ftp_verifier(old)
            or replacement
            != old.model_copy(
                update={
                    "password_scope": "account",
                    "password_hash": old.ftp_password_hash,
                    "ftp_password_hash": None,
                }
            )
        ):
            raise ProviderError("Invalid password scope promotion.")
        self._promotion = replacement
        try:
            self.mutate_user(expected, replacement.username, replacement)
        finally:
            self._promotion = None

    def assign_private(self, expected: ProviderUsers, replacement: SFTPUser) -> None:
        """Publish a reviewed disabled destination while retaining every credential."""
        old = service.find_user(expected, replacement.username)
        if (
            not old.detached
            or not replacement.disabled
            or replacement.detached
            or replacement.shared_folder
            or not replacement.upload_dir
            or old.model_copy(update={"detached": False, "upload_dir": replacement.upload_dir})
            != replacement
        ):
            raise ProviderError("Invalid reviewed private assignment.")
        self._private_assignment = replacement
        try:
            self.mutate_user(expected, replacement.username, replacement)
        finally:
            self._private_assignment = None

    def sql_credentials(self, cursor: Any) -> SQLCredentials:
        """Bind credential operations to this transaction and its installation."""
        return SQLCredentials(self.config, cursor, self.state_dir, self.recovery_key)

    def prepare_identity(self) -> None:
        """Only SQL providers require a separate physical storage change."""
        raise ProviderError("This provider does not require account identity preparation.")

    def require_writable(self) -> None:
        """Block custom projections before prompting or writing."""
        if self.config.query:
            raise ProviderError("Custom queries are read-only. Provision changes upstream.")

    def snapshot(
        self, users: ProviderUsers, previous: ProviderUsers | None = None
    ) -> ProviderUsers:
        """Validate and canonicalize account bindings in the owning project."""
        if previous is not None and self._promotion is not None and self._promotion in users.users:
            previous = service.upsert_user(previous, self._promotion)
        snapshot = canonical_users(users, self.project, previous=previous)
        if previous is not None and self._private_assignment in users.users:
            assert self._private_assignment is not None
            return service.upsert_user(snapshot, self._private_assignment)
        return snapshot

    def checked_replacement(self, user: SFTPUser, expected: ProviderUsers) -> SFTPUser:
        """Keep assignment and scope restrictions across an edit."""
        user.validate_schema(expected.schema_version)
        if user == self._private_assignment or user == self._promotion:
            return user
        previous = next((old for old in expected.users if old.username == user.username), None)
        return canonical_user(user, self.project, previous=previous)

    def checked_user(self, user: SFTPUser) -> SFTPUser:
        """Reject fields unsupported by the configured storage."""
        user.validate_schema(self.config.user_schema)
        return canonical_user(user, self.project)

    @classmethod
    @abstractmethod
    def empty_text(cls) -> str:
        """Return an empty provider document.

        Returns
        -------
        str
            Provider-specific empty document text.
        """
        raise NotImplementedError

    @abstractmethod
    def read(self) -> ProviderUsers:
        """Read provider users.

        Returns
        -------
        ProviderUsers
            Users loaded from the provider.
        """
        raise NotImplementedError

    @abstractmethod
    def write(self, users: ProviderUsers) -> None:
        """Write a complete provider user set.

        Parameters
        ----------
        users
            Users to persist.
        """
        raise NotImplementedError

    def upsert_user(self, user: SFTPUser) -> None:
        """Create or replace a user.

        Parameters
        ----------
        user
            User to persist.
        """
        self.write(service.upsert_user(self.read(), user))

    def remove_user(self, username: str) -> None:
        """Remove a user by username.

        Parameters
        ----------
        username
            Username to remove.
        """
        self.write(service.remove_user(self.read(), username))

    def ensure_schema_storage(self, schema_version: int) -> None:
        """Ensure provider storage required by a user schema exists.

        Providers without schema-specific storage can leave this as a no-op.
        """
        return None

    def mutate_user(
        self,
        expected: ProviderUsers,
        username: str,
        replacement: SFTPUser | None,
        *,
        migrate_schema: bool = False,
    ) -> None:
        """Apply a checked single-user edit inside a provider-owned transaction."""
        raise ProviderError("This provider does not implement safe single-user mutations.")

    def replace_if_unchanged(self, expected: ProviderUsers, replacement: ProviderUsers) -> None:
        """Replace a complete provider only if its previously read snapshot still matches."""
        raise ProviderError("This provider does not implement checked provider replacement.")


class FileProvider(BaseProvider):
    """Base provider for file-backed user stores."""

    missing_file_suggestion = "Create it or run `sftpwarden init`."

    @contextmanager
    def writer_lock(self) -> Iterator[None]:
        """Exclude application writers and reject stale paths after deploy migration."""
        path = self.require_path()
        try:
            with file_lock(path):
                reject_symlink(path)
                if migration_marker(path).exists():
                    raise ProviderError(
                        "Provider path was migrated during deploy.",
                        suggestion="Reload the project config and edit its current provider path.",
                    )
                if pending_deploy_marker(path).exists():
                    raise ProviderError(
                        "Provider mount migration requires a successful deploy before user edits.",
                        suggestion="Retry `sftpwarden deploy` and wait for runtime readiness.",
                    )
                yield
        except OSError as exc:
            raise ProviderError(
                "Provider file operation failed.",
                suggestion="Inspect the current provider before retrying the operation.",
            ) from exc

    def write(self, users: ProviderUsers) -> None:
        """Serialize explicit complete replacement with all other application writers."""
        with self.writer_lock():
            current = None
            if (
                self.path
                and self.path.exists()
                and self.path.stat().st_size
                and (self.config.user_schema == 3 or users.schema_version == 3)
            ):
                current = self.read()
                if current.schema_version != users.schema_version:
                    raise ProviderError("Use a checked migration before changing schema v3.")
            self._write(self.snapshot(users, current))

    @abstractmethod
    def _write(self, users: ProviderUsers) -> None:
        """Replace the provider while the stable writer lock is held."""
        raise NotImplementedError

    def upsert_user(self, user: SFTPUser) -> None:
        """Read and replace one user under the same process lock."""
        with self.writer_lock():
            self._upsert_user(self.checked_user(user))

    def _upsert_user(self, user: SFTPUser) -> None:
        current = self.read()
        self._write(service.upsert_user(current, self.checked_replacement(user, current)))

    def remove_user(self, username: str) -> None:
        """Read and remove one user under the same process lock."""
        with self.writer_lock():
            self._remove_user(username)

    def _remove_user(self, username: str) -> None:
        self._write(service.remove_user(self.read(), username))

    def mutate_user(
        self,
        expected: ProviderUsers,
        username: str,
        replacement: SFTPUser | None,
        *,
        migrate_schema: bool = False,
    ) -> None:
        """Compare and edit one user under the complete file read/write lock."""
        from sftpwarden.providers.mutations import prepare_user_mutation

        with self.writer_lock():
            merged, _ = prepare_user_mutation(
                self.read(), expected, username, replacement, migrate_schema=migrate_schema
            )
            self._write(self.snapshot(merged, expected))

    def replace_if_unchanged(self, expected: ProviderUsers, replacement: ProviderUsers) -> None:
        """Check a full import/schema snapshot while holding the stable file lock."""
        from sftpwarden.providers.mutations import require_unchanged_snapshot

        with self.writer_lock():
            require_unchanged_snapshot(self.read(), expected)
            self._write(self.snapshot(replacement, expected))

    def require_path(self) -> Path:
        """Return the configured provider path.

        Returns
        -------
        Path
            Provider file path.

        Raises
        ------
        ProviderError
            Raised when no path was configured.
        """
        if self.path is None:
            raise ProviderError(f"{self.provider_type.value.upper()} provider requires a path.")
        return self.path

    def ensure_exists(self) -> Path:
        """Return the provider path after checking that it exists.

        Returns
        -------
        Path
            Existing provider file path.

        Raises
        ------
        ProviderError
            Raised when the file does not exist.
        """
        path = self.require_path()
        if not path.exists():
            raise ProviderError(
                f"Provider file not found: {path}",
                suggestion=self.missing_file_suggestion,
            )
        return path

    def ensure_parent_dir(self) -> Path:
        """Create the provider parent directory and return the path.

        Returns
        -------
        Path
            Provider file path.
        """
        path = self.require_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
