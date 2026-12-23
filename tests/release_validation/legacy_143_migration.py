"""Run with the verified 1.4.3 wheel in SFTPWARDEN_LEGACY_PYTHON."""

import os
import subprocess

import pytest

from sftpwarden.config import load_config
from sftpwarden.contexts import local_context
from sftpwarden.providers import provider_from_config
from sftpwarden.services.provider_schema import reconcile_provider_schema
from sftpwarden.services.restore_existing import verify_safety_archive

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_legacy_reader,
]

LEGACY = """
import sys
from pathlib import Path
from importlib.metadata import version
from sftpwarden.config import default_project_config,ProviderType,write_config,provider_local_path
from sftpwarden.providers import provider_from_config
from sftpwarden.users import ProviderUsers,SFTPUser
from sftpwarden.services.backup import write_backup_archive
assert version('sftpwarden')=='1.4.3'
root=Path.cwd()
schema=int(sys.argv[2])
config=default_project_config('old',ProviderType(sys.argv[1]),user_schema=schema)
provider=provider_from_config(root,config)
if sys.argv[3]=='create':
    write_config(root/'sftpwarden.yaml',config)
    provider.write(ProviderUsers(schema_version=schema,users=[SFTPUser(
        username='alice',uid=2201,gid=2201,disabled=True,upload_dir='upload')]))
    file=provider_local_path(root,config)
    write_backup_archive(output_path=root/'old.tgz',root=root,
        entries=['sftpwarden.yaml',str(file.relative_to(root))],context_name='old',
        provider_type=config.provider.type.value,include_data=False)
else:
    from sftpwarden.services.restore_existing import verify_safety_archive
    from sftpwarden.utils.errors import SFTPWardenError
    try: verify_safety_archive(root/'new.tgz')
    except SFTPWardenError: pass
    else: raise AssertionError('Legacy reader accepted a v3 manifest')
    try: users=provider.read().users
    except SFTPWardenError: pass
    else: assert len(users)==1 and users[0].disabled
"""


@pytest.mark.parametrize("kind", ["yaml", "csv", "sqlite"])
@pytest.mark.parametrize("source", [1, 2])
def test_installed_migration(tmp_path, monkeypatch, kind, source):
    from sftpwarden.config import provider_local_path, write_config
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.services.backup import write_backup_archive

    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    command = [os.environ["SFTPWARDEN_LEGACY_PYTHON"], "-I", "-c", LEGACY, kind, str(source)]
    subprocess.run([*command, "create"], cwd=tmp_path, check=True, timeout=30)
    archive = verify_safety_archive(tmp_path / "old.tgz")
    assert archive.users.schema_version == source
    entry = local_context("old", tmp_path, archive.config.provider.type)
    for target in range(source + 1, 4):
        config = load_config(entry.config)
        config.provider.user_schema = target
        result = reconcile_provider_schema(entry, config)
        assert result.changed and result.to_schema == target
        users = provider_from_config(tmp_path, load_config(entry.config)).read()
        assert (
            users.schema_version == target
            and users.users[0].uid == 2201
            and users.users[0].disabled
        )
    config.shared_folders["acme"] = SharedFolder(upload_dir="upload")
    write_config(entry.config, config)
    provider = provider_from_config(tmp_path, config)
    users.users[0] = users.users[0].model_copy(
        update=dict(disabled=False, upload_dir=None, shared_folder="acme")
    )
    provider.write(users)
    users = provider.read()
    assert users.users[0].shared_folder == "acme" and not users.users[0].disabled
    write_backup_archive(
        output_path=tmp_path / "new.tgz",
        root=tmp_path,
        entries=[
            "sftpwarden.yaml",
            str(provider_local_path(tmp_path, config).relative_to(tmp_path)),
        ],
        context_name="old",
        provider_type=kind,
        include_data=False,
    )
    assert verify_safety_archive(tmp_path / "new.tgz").users == users
    subprocess.run([*command, "check"], cwd=tmp_path, check=True, timeout=30)
