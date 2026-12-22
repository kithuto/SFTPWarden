"""F05 inclusive limits, conservative aggregation and unavailable capacity."""

from types import SimpleNamespace

import pytest

from sftpwarden.services import recovery_capacity as capacity
from sftpwarden.utils.errors import RuntimeError


@pytest.mark.parametrize("side", ["writer", "reader"])
@pytest.mark.parametrize("field", ["members", "expanded", "metadata"])
def test_limits_are_independent(side, field):
    actual = capacity.ArchiveLimits()
    limit = getattr(actual, field)
    values = dict(members=1, expanded=1, metadata=1)
    for value in (limit - 1, limit):
        values[field] = value
        capacity.archive_limits(*values.values())
    with pytest.raises(RuntimeError, match=side):
        capacity.archive_limits(
            *values.values(), **{side: capacity.ArchiveLimits(**{field: limit - 1})}
        )
    values[field] = limit + 1
    with pytest.raises(RuntimeError, match=f"requires {limit + 1}, available {limit}"):
        capacity.archive_limits(*values.values())


def test_workspace_aggregation_and_unknown_capacity(monkeypatch, tmp_path):
    needs = [(tmp_path, 1000, 1), (tmp_path, 2000, 2)]
    space = SimpleNamespace(f_frsize=4096, f_files=100, f_bavail=4, f_favail=3)
    monkeypatch.setattr(capacity.os, "statvfs", lambda p: space, raising=False)
    assert capacity.volumes(needs) == [dict(bytes=15288, free_bytes=16384, files=3, free_files=3)]
    space.f_favail = 2
    with pytest.raises(RuntimeError, match="files"):
        capacity.volumes(needs)
    space.f_bavail = 3
    with pytest.raises(RuntimeError, match="bytes"):
        capacity.volumes(needs)
    space.f_files = 0
    with pytest.raises(RuntimeError, match="unknown"):
        capacity.volumes(needs)
    with pytest.raises(RuntimeError, match="directory"):
        capacity.volumes([(tmp_path / "absent", 1, 1)])

    def error(path):
        raise OSError

    monkeypatch.setattr(capacity.os, "statvfs", error)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        capacity.volumes(needs)
