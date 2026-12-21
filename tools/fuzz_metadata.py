"""Check JSON metadata round trips and validation with synthetic provider data."""

import json
import math
import struct
import sys

import atheris

with atheris.instrument_imports(include=["sftpwarden.utils.json"]):
    from sftpwarden.utils.json import strict_json_value, validate_finite_json_numbers


@atheris.instrument_func
def check_metadata(data: bytes) -> None:
    """Generate nested metadata with arbitrary field names, numbers and text."""
    number = struct.unpack(">d", data[:8].ljust(8, b"\0"))[0]
    key, _, value = data[8:].decode("utf-8", errors="replace").partition("\0")
    metadata = {key: [value, {"number": number}, None, True]}

    if not math.isfinite(number):
        try:
            validate_finite_json_numbers(metadata)
        except ValueError:
            return
        raise AssertionError("Non-finite metadata number accepted")

    validate_finite_json_numbers(metadata)
    encoded = json.dumps(metadata, allow_nan=False, ensure_ascii=False)
    if strict_json_value(encoded) != metadata:
        raise AssertionError("Metadata changed during JSON round trip")

    # Different JSON spellings of the same key must still count as duplicates.
    duplicate = f"{{{json.dumps(key)}:0,{json.dumps(key, ensure_ascii=False)}:1}}"
    try:
        strict_json_value(duplicate)
    except ValueError:
        return
    raise AssertionError("Duplicate metadata field accepted")


if __name__ == "__main__":
    atheris.Setup(sys.argv, check_metadata)
    atheris.Fuzz()
