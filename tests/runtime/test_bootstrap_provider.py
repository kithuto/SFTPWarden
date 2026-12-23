"""Reject invalid bootstrap input before attempting any privileged publication."""

import sys
from pathlib import Path

import pytest

from sftpwarden.config import ProviderType, default_project_config
from sftpwarden.providers import provider_for_config
from sftpwarden.runtime import bootstrap_provider as bootstrap
from sftpwarden.users import ProviderUsers
from sftpwarden.utils.errors import ProviderError, RuntimeError


@pytest.mark.parametrize("content", ["users:", "users: [", "schema_version: 1\nusers: []\n"])
def test_invalid_bootstrap_does_not_touch_the_provider_volume(tmp_path, monkeypatch, content):
    config = default_project_config("bootstrap")
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    (tmp_path / "users.yaml").write_text(content)
    monkeypatch.setattr(
        bootstrap,
        "open_private_directory",
        lambda *_args: pytest.fail("privileged publication started before validation"),
    )
    with pytest.raises((ProviderError, RuntimeError)):
        bootstrap.bootstrap_provider(config, tmp_path)


def test_missing_bootstrap_does_not_become_empty_policy(tmp_path, monkeypatch):
    config = default_project_config("bootstrap")
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    monkeypatch.setattr(
        bootstrap, "open_private_directory", lambda *_args: pytest.fail("provider volume touched")
    )
    with pytest.raises(FileNotFoundError):
        bootstrap.bootstrap_provider(config, tmp_path)


def test_bootstrap_refuses_paths_outside_dedicated_volume(tmp_path):
    config = default_project_config("bootstrap")
    config.provider.path = "/etc/sftpwarden/users.yaml"
    with pytest.raises(RuntimeError, match="dedicated"):
        bootstrap.bootstrap_provider(config, tmp_path)


@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.CSV, ProviderType.SQLITE])
def test_valid_bootstrap_publishes_documents_and_preserves_sqlite(
    linux_publication, tmp_path, kind
):
    case = linux_publication
    case.attach(bootstrap)
    config = default_project_config("bootstrap", kind, user_schema=2)
    filename = {
        ProviderType.YAML: "users.yaml",
        ProviderType.CSV: "users.csv",
        ProviderType.SQLITE: "users.sqlite",
    }[kind]
    source = tmp_path / "source"
    source.mkdir()
    path = (case.directory if kind == ProviderType.SQLITE else source) / filename
    provider_for_config(config.provider, path).write(ProviderUsers(schema_version=2, users=[]))
    before = path.read_bytes()
    config.provider.path = "/etc/sftpwarden/provider-data/" + filename
    bootstrap.bootstrap_provider(config, source)
    assert (case.directory / filename).read_bytes() == before
    assert case.closed == [case.descriptor]
    assert len(case.changes) == 2


def test_sqlite_init_reads_restricted_key_from_previous_state_mount(
    linux_publication, tmp_path, monkeypatch, test_password_hash
):
    from sftpwarden.users import SFTPUser

    case = linux_publication
    case.attach(bootstrap)
    config = default_project_config("files", ProviderType.SQLITE)
    config.provider.path = "/etc/sftpwarden/provider-data/users.sqlite"
    config.server.state_dir = str(tmp_path / "runtime-only")
    state = tmp_path / "previous-state"
    state.mkdir()
    mounted = bootstrap.Path
    monkeypatch.setattr(
        bootstrap, "Path", lambda path: state if str(path) == "/previous-state" else mounted(path)
    )
    provider = provider_for_config(config.provider, case.directory / "users.sqlite")
    provider.state_dir = state
    user = SFTPUser(
        username="alice",
        password_scope="ftp_only",  # noqa: S106
        ftp_password_hash=test_password_hash,
    )
    provider.write(ProviderUsers(schema_version=3, users=[user]))
    bootstrap.bootstrap_provider(config, tmp_path)
    assert provider.read().users == [user]
    assert not Path(config.server.state_dir).exists()


def test_bootstrap_database_is_external_and_never_touches_files(tmp_path, monkeypatch):
    config = default_project_config(
        "bootstrap", ProviderType.POSTGRESQL, dsn="postgresql://db/test"
    )
    monkeypatch.setattr(
        bootstrap, "open_private_directory", lambda *a: pytest.fail("external provider modified")
    )
    bootstrap.bootstrap_provider(config, tmp_path)


def test_bootstrap_rejects_oversized_document_before_publication(tmp_path, monkeypatch):
    config = default_project_config("bootstrap")
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    (tmp_path / "users.yaml").write_text("schema_version: 2\nusers: []\n")
    monkeypatch.setattr(bootstrap, "MAX_METADATA_BYTES", 2)
    with pytest.raises(RuntimeError, match="size"):
        bootstrap.bootstrap_provider(config, tmp_path)


@pytest.mark.parametrize("failure", [False, True])
def test_bootstrap_entrypoint_redacts_source_errors(monkeypatch, failure):
    monkeypatch.setattr(sys, "argv", ["bootstrap", "--config", "selected.yaml"])
    config = default_project_config("bootstrap")
    monkeypatch.setattr(bootstrap, "load_config", lambda path: config)
    calls = []

    def run(selected, directory):
        calls.append((selected, directory))
        if failure:
            raise OSError("private-sentinel")

    monkeypatch.setattr(bootstrap, "bootstrap_provider", run)
    if failure:
        with pytest.raises(SystemExit, match="bootstrap failed") as caught:
            bootstrap.main()
        assert "private-sentinel" not in str(caught.value)
    else:
        bootstrap.main()
    assert calls == [(config, Path("."))]


@pytest.mark.parametrize("kind", [ProviderType.YAML, ProviderType.SQLITE])
def test_unsafe_provider_volume_is_not_replaced(linux_publication, tmp_path, kind):
    linux_publication.attach(bootstrap)
    config = default_project_config("files", kind)
    filename = "users.sqlite" if kind == ProviderType.SQLITE else "users.yaml"
    config.provider.path = "/etc/sftpwarden/provider-data/" + filename
    destination = linux_publication.directory / filename
    destination.mkdir()
    (tmp_path / "users.yaml").write_text("schema_version: 3\nusers: []\n")
    with pytest.raises(RuntimeError, match="storage|regular file"):
        bootstrap.bootstrap_provider(config, tmp_path)
    assert destination.is_dir()


@pytest.mark.parametrize("previous", ["missing", "different", "matching", "identical"])
def test_predecessor_required_to_replace_pvc(linux_publication, tmp_path, previous):
    import hashlib

    linux_publication.attach(bootstrap)
    config = default_project_config("test")
    config.provider.path = "/etc/sftpwarden/provider-data/users.yaml"
    source = tmp_path / "users.yaml"
    dest = linux_publication.directory / "users.yaml"
    source.write_bytes(b"schema_version: 3\nusers: []\n")
    before = (
        source.read_bytes()
        if previous == "identical"
        else b"schema_version: 3\nusers: []\n# private revision\n"
    )
    dest.write_bytes(before)
    stamp = tmp_path / "previous"
    if previous != "missing":
        stamp.write_text(hashlib.sha256(before if previous == "matching" else b"stale").hexdigest())
    if previous in ("matching", "identical"):
        bootstrap.bootstrap_provider(config, tmp_path)
        assert dest.read_bytes() == source.read_bytes()
    else:
        with pytest.raises((RuntimeError, FileNotFoundError)):
            bootstrap.bootstrap_provider(config, tmp_path)
        assert dest.read_bytes() == before
