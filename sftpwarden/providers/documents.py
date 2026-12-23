"""Strict document parsing shared by file providers, import and recovery."""

from __future__ import annotations

import csv
import io
from typing import Literal

import yaml

from sftpwarden.users import ProviderUsers
from sftpwarden.users.schemas import detect_csv_schema, users_from_mapping
from sftpwarden.utils.errors import ProviderError
from sftpwarden.utils.json import strict_json_value
from sftpwarden.utils.yaml import UniqueKeyLoader

DocumentFormat = Literal["yaml", "csv", "json"]


def parse_provider_document(text: str, fmt: DocumentFormat) -> ProviderUsers:
    """Require explicit complete input and keep sensitive parser values out of errors."""
    try:
        if fmt == "csv":
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            fields = list(reader.fieldnames or [])
            if not {"username", "username_v3"}.intersection(fields) or len(fields) != len(
                set(fields)
            ):
                raise ValueError("Invalid CSV header")
            schema = detect_csv_schema(fields, fallback_schema=1)
            users = []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("Invalid CSV row width")
                users.append(schema.user_from_csv_row(row))
            return ProviderUsers(schema_version=schema.version, users=users)
        data = (
            strict_json_value(text) if fmt == "json" else yaml.load(text, Loader=UniqueKeyLoader)  # noqa: S506
        )
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            raise ValueError("An explicit users list is required")
        return users_from_mapping(data, fallback_schema=1)
    except (ValueError, TypeError, KeyError, csv.Error, yaml.YAMLError, ProviderError) as exc:
        raise ProviderError(
            f"Invalid {fmt.upper()} provider document.",
            suggestion=(
                "Provide a complete users list or CSV header and complete rows. "
                "Use an explicit empty users list or header-only CSV to remove all users."
            ),
        ) from exc
