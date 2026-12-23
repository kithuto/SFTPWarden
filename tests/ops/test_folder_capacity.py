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


def test_windows_capacity_uses_user_clusters_on_the_actual_volume(monkeypatch, tmp_path):
    import ctypes

    def volume(directory, root, length):
        assert directory == str(tmp_path.resolve())
        root.value = "C:\\mount\\"
        return True

    def geometry(root, sectors, size, free, total):
        assert root.value == "C:\\mount\\"
        for ref, count in zip((sectors, size, free, total), (16, 512, 4, 200), strict=True):
            ctypes.cast(ref, ctypes.POINTER(ctypes.c_uint32))[0] = count
        return True

    kernel = SimpleNamespace(GetVolumePathNameW=volume, GetDiskFreeSpaceW=geometry)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.delattr(capacity.os, "statvfs", raising=False)
    needs = [(tmp_path, 2048, 1), (tmp_path, 4096, 2)]
    assert capacity.volumes(needs) == [dict(bytes=30720, free_bytes=32768, files=3, free_files=4)]
    with pytest.raises(RuntimeError, match="bytes"):
        capacity.volumes([*needs, (tmp_path, 0, 1)])
    for api in ("GetVolumePathNameW", "GetDiskFreeSpaceW"):
        with monkeypatch.context() as patch:
            patch.setattr(kernel, api, lambda *args: False)
            with pytest.raises(RuntimeError, match="Cannot verify"):
                capacity.volumes(needs)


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


def test_conversion_reserves_space_for_sealed_manager(local_project_factory, tmp_path, monkeypatch):
    import secrets

    from sftpwarden.security.vault import Vault
    from sftpwarden.services import folders
    from sftpwarden.services.manager_storage import manager_for

    _, entry = local_project_factory()
    manager = manager_for(entry)
    manager.install(Vault.create(manager.state.context, secrets.token_urlsafe(24))[0], "setup")
    manager.disable()
    service = folders.FolderService(entry)
    monkeypatch.setattr(folders, "administrator_capacity", lambda parent, scope: scope)
    backup = tmp_path / "fresh.tgz"
    plan = {"scope": dict(entries=10, metadata=1200, expanded=3200)}
    with pytest.raises(RuntimeError, match="matching recovery helper"):
        service.capacity(plan, backup)
    plan["scope"]["helper"] = folders.HELPER
    service.capacity(plan, backup)
    reserved = plan["administrator_capacity"]
    assert reserved["expanded"] > 2 * plan["scope"]["expanded"]
    assert reserved["metadata"] > plan["scope"]["metadata"]
    plan["scope"]["metadata"] = capacity.ArchiveLimits().metadata
    with pytest.raises(RuntimeError, match="metadata"):
        service.capacity(plan, backup)
