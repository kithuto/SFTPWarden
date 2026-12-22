"""Named keys, folder assignments and independently scoped FTP credentials."""

from __future__ import annotations

from typing import Any

from sftpwarden.users.models import V3_FIELDS, SFTPUser
from sftpwarden.users.schemas.base import (
    FTP_SELECTION,
    PASSWORD_SCOPE,
    SHARED_FOLDERS,
    parse_csv_disabled,
)
from sftpwarden.users.schemas.registry import register_user_schema
from sftpwarden.users.schemas.v2 import CSV_V2_FIELDNAMES, UserSchemaV2
from sftpwarden.utils.errors import ProviderError


@register_user_schema
class UserSchemaV3(UserSchemaV2):
    """Extend named-key providers with explicit access policy."""

    version = 3
    capabilities = UserSchemaV2.capabilities | {SHARED_FOLDERS, FTP_SELECTION, PASSWORD_SCOPE}

    def detect_mapping(self, data: dict[str, Any]) -> bool:
        """Require an explicit version for v3 documents."""
        # Mapping documents must carry their version explicitly.
        return False

    def csv_fieldnames(self) -> list[str]:
        """Return a header that earlier CSV consumers cannot interpret."""
        # A legacy reader requires "username". Reject the entire snapshot there.
        return ["username_v3", *CSV_V2_FIELDNAMES[1:], *V3_FIELDS, "account_id"]

    def detect_csv(self, fieldnames: list[str]) -> bool:
        """Reject incomplete policy columns before reading the first row."""
        if not set(fieldnames).intersection(("username_v3", *V3_FIELDS)):
            return False
        if sorted(fieldnames) not in (
            sorted(self.csv_fieldnames()),
            sorted(self.csv_fieldnames()[:-1]),
        ):
            raise ProviderError("Incomplete or ambiguous v3 CSV header.")
        return True

    def user_from_csv_row(self, row: dict[str, str]) -> SFTPUser:
        """Restore absent paths before validating member and detached records."""
        legacy = super().user_from_csv_row({**row, "username": row["username_v3"]})
        data = legacy.model_dump()
        data.update({field: row.get(field) or None for field in V3_FIELDS})
        data.update(
            upload_dir=row["upload_dir"] or None,
            ftp_enabled=parse_csv_disabled(row["ftp_enabled"]),
            detached=parse_csv_disabled(row["detached"]),
        )
        user = SFTPUser.model_validate(data)
        user.validate_schema(3)
        return user

    def csv_row_from_user(self, user: SFTPUser) -> dict[str, str | int | bool | None]:
        """Store inheritance as an empty cell."""
        row = super().csv_row_from_user(user)
        row["username_v3"] = user.username
        return row
