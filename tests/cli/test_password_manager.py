"""Context enrollment, transaction recovery and credential lifecycle contracts."""

import json
import os
import secrets
import shutil
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from sftpwarden.cli import app
from sftpwarden.cli_commands import ftp_activation, manager, manager_input, passwords
from sftpwarden.config import load_config
from sftpwarden.contexts import resolve_context
from sftpwarden.security.vault import token
from sftpwarden.services import credential_target, devices
from sftpwarden.services.manager_storage import manager_for
from sftpwarden.services.users import UserService
from sftpwarden.utils.errors import ProviderError

pytestmark = pytest.mark.usefixtures("capable_candidate")


KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFMsDFmvcbuEKKQ2nRx6M4jxyJuS9KoOesN7GyrXw+d+"
M = ("password-manager",)
P = ("user", "password")


def private(path: Path):
    path.touch(mode=0o600)
    path.write_text(secrets.token_urlsafe(24))
    return path


@pytest.fixture
def project(tmp_path, monkeypatch, request):
    request.addfinalizer(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(credential_target, "request", lambda *a, **kw: {})
    monkeypatch.setattr(ftp_activation, "deployed", lambda e: None)
    root = tmp_path / "project"
    master = private(tmp_path / "master")
    output = tmp_path / "code"
    value = private(tmp_path / "password")
    runner = CliRunner()

    def run(*args, ok=True):
        result = runner.invoke(app, list(map(str, args)))
        assert (result.exit_code == 0) == ok, (args[0], args[1], result.exit_code)
        for f in (master, output, value):
            if f.exists() and len(f.read_text()) >= 12:
                assert f.read_text().strip() not in result.output
        return result.output

    return root, master, output, value, run


def setup(project, provider="yaml", version=3):
    root, master, out, value, run = project
    run(
        "init",
        "test",
        "--provider",
        provider,
        "--user-schema",
        version,
        "--root",
        root,
        "--master-file",
        master,
        "--recovery-out",
        out,
        "--yes",
    )
    run(
        "user", "create", "alice", "--password-file", value, "--master-file", master, "--no-refresh"
    )
    return project


def active():
    return manager_for(resolve_context())


def test_password_manager_context_override_is_scoped_to_one_command(project):
    root, _, _, _, run = setup(project)
    run("init", "other", "--root", root.parent / "other", "--no-password-manager", "--yes")
    run("context", "use", "other")
    assert json.loads(run(*M, "status", "--json"))["context"] == "other"
    for flag in ("--context", "-c"):
        selected = json.loads(run(*M, "status", flag, "test", "--json"))
        assert selected["context"] == "test" and selected["entries"] == 1
        account = json.loads(run(*P, "status", "alice", flag, "test", "--json"))
        assert account["availability"] == "current"
    assert resolve_context().name == "other"
    assert json.loads(run(*M, "status", "--json"))["entries"] == 0


def test_temporary_manager_alias_keeps_json_and_warns_only_on_stderr(project):
    setup(project)
    runner = CliRunner()
    args = [*M, "status", "--context", "test", "--json"]
    current = runner.invoke(app, args)
    alias = runner.invoke(app, ["context", *args])
    assert current.exit_code == alias.exit_code == 0
    assert json.loads(alias.stdout) == json.loads(current.stdout)
    assert not current.stderr
    assert "deprecated" in alias.stderr and "will be removed in 1.6" in alias.stderr
    assert "sftpwarden password-manager" in alias.stderr
    assert "password-manager" not in runner.invoke(app, ["context", "--help"]).stdout
    assert "1.6" in runner.invoke(app, ["context", *M, "--help"]).stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode checks")
def test_reject_unsafe_recovery_parent_before_initialization(project):
    root, master, out, _, run = project
    unsafe = out.parent / "untrusted"
    unsafe.mkdir()
    unsafe.chmod(0o777)
    run(
        "init",
        "test",
        "--root",
        root,
        "--master-file",
        master,
        "--recovery-out",
        unsafe / "code",
        "--yes",
        ok=False,
    )
    assert not root.exists() and not (unsafe / "code").exists()


def test_unattended_and_weak_master(project, monkeypatch):
    root, master, out, _, run = project
    args = ("init", "test", "--root", root, "--yes")
    run(*args, ok=False)
    assert not root.exists()
    master.write_text("x")
    args += ("--master-file", master, "--recovery-out", out)
    run(*args, ok=False)
    assert not root.exists()
    run(*args, "--accept-weak-master")
    if os.name == "posix":
        assert out.stat().st_mode & 0o077 == 0
    original = out.read_text()
    run("context", "add", "alias", "--root", root)
    assert out.read_text() == original
    assert active().state.mode == "enabled"
    run(*M, "unlock", "--master-file", master)
    run(*M, "disable", "--master-file", master)
    assert active().state.mode == "sealed"
    run(*M, "enable", "--master-file", master)
    run(*M, "status", "--json")
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: "a")
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: False)
    with pytest.raises(ProviderError):
        manager_input.new_master(None, True)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: True)
    assert manager_input.new_master(None, False) == "a"


@pytest.mark.parametrize("kind", ["yaml", "csv", "sqlite"])
def test_account_lifecycle_and_restore(project, kind, tmp_path, monkeypatch):
    root, master, _, value, run = setup(project, kind)
    service = UserService()
    user = service.show_user("alice")
    assert user.account_id
    m = active()
    key = m.unlock(master.read_text())
    assert m.disclose(key, user) == value.read_text()
    assert m.status(user.model_copy(update={"account_id": token()}))["availability"] == "stale"
    assert m.status(user.model_copy(update={"disabled": True}))["availability"] == "current"
    run(*P, "show", "alice", ok=False)
    assert active().state.events[-1].outcome == "denied"
    run("user", "update", "alice", "--comment", "test", "--no-refresh")
    status = json.loads(run(*P, "status", "alice", "--json"))
    assert status["availability"] == "current" and status["delivery"] == "unknown"
    run("user", "show", "alice")
    run("users", "--json")
    archive = tmp_path / "archive.tar.gz"
    run("backup", "--output", archive, "--yes")
    with tarfile.open(archive) as a:
        content = a.extractfile("manifest.json").read()
        assert all(path.read_bytes().strip() not in content for path in project[1:4])
        assert json.loads(content)["manager_required"] == "enabled"
    target = tmp_path / "fresh"
    run("restore", archive, "--root", target, "--yes")
    run("context", "add", "new", "--root", target)
    recovered = manager_for(resolve_context(context_name="new"))
    assert recovered.state.context == m.state.context
    assert recovered.disclose(recovered.unlock(master.read_text()), user) == value.read_text()
    run(*M, "disable", "--master-file", master)
    replacement = private(tmp_path / "replacement")
    run("user", "update", "alice", "--password-file", replacement, "--no-refresh")
    run(*M, "enable", "--master-file", master)
    assert active().status(service.show_user("alice"))["availability"] == "stale"
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: value.read_text())
    run(*P, "enroll", "alice", "--master-file", master, ok=False)
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: replacement.read_text())
    run(*P, "enroll", "alice", "--master-file", master)
    assert active().status(service.show_user("alice"))["availability"] == "current"
    run("restore", archive, "--yes", ok=False)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("kind", ["yaml", "csv", "sqlite"])
def test_legacy_manager(project, kind, version, monkeypatch, tmp_path):
    root, master, _, value, run = setup(project, kind, version)
    service = UserService()
    before = service.show_user("alice")
    assert before.account_id and before.password_scope is None
    assert active().status(before)["availability"] == "current"
    run("user", "ftp", "enable", "alice", "--no-refresh", ok=False)
    run("user", "update", "alice", "--comment", "retained", "--no-refresh")
    monkeypatch.setattr(passwords, "require_terminal", lambda: None)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: True)
    run(*P, "rotate", "alice", "--generate", "--master-file", master, "--no-refresh")
    now = service.show_user("alice")
    assert now.account_id == before.account_id and now.password_hash != before.password_hash
    assert service.list_users().schema_version == version
    m = active()
    assert m.disclose(m.unlock(master.read_text()), now) != value.read_text()
    run("user", "create", "bob", "--public-key", KEY, "--no-refresh")
    assert not service.show_user("bob").account_id
    run(*P, "generate", "bob", "--master-file", master, "--no-refresh")
    assert active().status(service.show_user("bob"))["availability"] == "current"
    archive = tmp_path / "legacy.tgz"
    run("backup", "--output", archive, "--yes")
    target = tmp_path / "legacy-recovered"
    run("restore", archive, "--root", target, "--yes")
    run("context", "add", "fresh", "--root", target)
    restored = UserService(context_name="fresh")
    assert restored.list_users() == service.list_users()
    assert manager_for(restored.entry).status(now)["availability"] == "current"


@pytest.mark.parametrize("version", [1, 2])
def test_old_sqlite_preparation(project, version, test_password_hash, monkeypatch):
    from sftpwarden.providers.sql import SQL_CREATE_USER_COLUMNS

    root, master, code, _, run = project
    run(
        "init",
        "test",
        "--root",
        root,
        "--provider",
        "sqlite",
        "--user-schema",
        version,
        "--master-file",
        master,
        "--recovery-out",
        code,
        "--yes",
    )
    service = UserService()
    with closing(sqlite3.connect(service.provider.path)) as db, db:
        db.execute("drop table sftp_users")
        db.execute("create table sftp_users (" + ", ".join(SQL_CREATE_USER_COLUMNS) + ")")
        db.execute(
            "insert into sftp_users(username,password_hash) values(?,?)",
            ("alice", test_password_hash),
        )
    before = service.list_users()
    command = ("provider", "schema", "prepare-identity")
    run(*command, "--dry-run")
    run(
        "user",
        "create",
        "bob",
        "--password-file",
        project[3],
        "--master-file",
        master,
        "--no-refresh",
        ok=False,
    )
    assert service.list_users() == before and not service.provider.identity_supported
    assert not active().state.pending
    run(*command, "--yes")
    run(*command, "--yes")
    assert service.list_users() == before and service.provider.identity_supported
    run(
        "user",
        "update",
        "alice",
        "--password-file",
        project[3],
        "--master-file",
        master,
        "--no-refresh",
    )
    user = service.show_user("alice")
    assert user.account_id and active().status(user)["availability"] == "current"
    run("provider", "schema", "migrate", "--to", "3", "--yes")
    migrated = UserService().show_user("alice")
    assert (
        migrated.account_id == user.account_id
        and active().status(migrated)["availability"] == "current"
    )


def test_password_command_denials_and_refresh(project, monkeypatch):
    _, master, _, value, run = setup(project)
    run("user", "create", "bob", "--public-key", KEY, "--no-refresh")
    service = UserService()
    before = service.list_users()
    refreshed = []
    monkeypatch.setattr(passwords, "print_refresh_after_user_change", refreshed.append)
    monkeypatch.setattr(passwords, "require_terminal", lambda: None)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: False)
    assert json.loads(run(*P, "status", "bob", "--json"))["next_action"] == "generate"
    assert "rotate" in run(*P, "generate", "alice", ok=False)
    assert "generate" in run(*P, "rotate", "bob", ok=False)
    run(*P, "generate", "bob", ok=False)
    run(*P, "rotate", "alice", ok=False)
    run("user", "update", "alice", "--allow-sftp-password", ok=False)
    value.write_text("invalid\x1bcontrol")
    run("user", "update", "alice", "--password-file", value, ok=False)
    assert not refreshed and service.list_users() == before
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: secrets.token_urlsafe(16))
    run("user", "ftp", "enable", "bob", "--master-file", master)
    run("user", "update", "bob", "--allow-sftp-password", ok=False)
    assert service.show_user("bob").password_scope == "ftp_only"
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: True)
    run("user", "update", "bob", "--allow-sftp-password", "--master-file", master)
    run(*P, "rotate", "bob", "--master-file", master)
    assert [entry.name for entry in refreshed] == ["test"] * 3
    assert active().status(service.show_user("bob"))["availability"] == "current"


def test_global_review_invalidated_by_deployment(project, monkeypatch):
    root, _, _, _, run = setup(project)
    switch = ("config", "ftp.enable_for_all_users")
    assert "false" in run(*switch)
    assert "true or false" in run(*switch, "sometimes", ok=False)
    assert "alice" in run(*switch, "true", "--dry-run")
    settings = root / "sftpwarden.yaml"
    snapshot = settings.read_bytes()
    live = iter([None, load_config(settings).ftp])
    monkeypatch.setattr(ftp_activation, "deployed", lambda entry: next(live))
    assert "Deployment changed" in run(*switch, "true", ok=False)
    assert settings.read_bytes() == snapshot and active().state.batch is None


def test_deployed_revocation_survives_manager_failure(project, monkeypatch):
    from sftpwarden.services import folders, manager_storage

    root, *_ = setup(project)
    service = UserService()
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / "deployed").touch()
    revoked = []

    def revoke(self, name, *, delete_files):
        assert not delete_files
        revoked.append(name)
        return "revoked"

    def unavailable(entry):
        assert revoked == ["alice"]
        raise OSError("offline")

    monkeypatch.setattr(folders.FolderService, "remove_account", revoke)
    monkeypatch.setattr(manager_storage, "manager_for", unavailable)
    assert service.remove_user("alice") == "revoked"
    assert "Could not record withdrawal" in service.removal_message


def test_read_only_remote_upgrade_advice(project, monkeypatch, capsys):
    from types import SimpleNamespace

    from sftpwarden.services import folder_target

    setup(project)
    entry = resolve_context()
    cfg = load_config(entry.config)
    cfg.provider.query = "SELECT username FROM accounts"
    entry.config = entry.root = ""
    monkeypatch.setattr(folder_target, "selected_target", lambda e: SimpleNamespace(config=cfg))
    monkeypatch.setattr(
        credential_target,
        "request",
        lambda target, operation: {
            "accounts": [dict(username="alice", scope="account", disabled=True)]
        },
    )
    manager.rotation_advice(entry)
    output = capsys.readouterr().out
    assert "Provision upstream" in output and "disabled=True" in output
    assert "rotate alice" not in output


def test_upgrade_cli_preserves_pending_enrollment(project, monkeypatch):
    from sftpwarden.cli_commands import upgrade

    *_, run = project
    plan = {
        "cli": {"previous": "1.4.3", "target": "1.5.0"},
        "available": "1.5.0",
        "watcher": {"status": "not_installed"},
        "deployments": {
            "requires_deploy_all": True,
            "incompatible": [{"context": "test", "reason": "old runtime"}],
            "contexts": [{"name": "test"}],
        },
    }
    calls = []
    completed = {
        "cli": {"applied": "1.5.0"},
        "watcher": plan["watcher"],
        "deployments": {"status": "deferred"},
        "account_id_upgrade": {"test": "pending"},
    }
    monkeypatch.setattr(upgrade, "upgrade_plan", lambda *a, **kw: plan.copy())
    monkeypatch.setattr(upgrade, "apply_management_update", lambda *a, **kw: completed.copy())
    monkeypatch.setattr(
        manager, "upgrade_contexts", lambda interactive: calls.append(interactive) or ["test"]
    )
    assert "1.5.0" in run("upgrade", "--check")
    assert "old runtime" in run("upgrade", "--dry-run")
    assert "explicit" in run("upgrade", "--yes", ok=False)
    assert not calls
    result = json.loads(run("upgrade", "--yes", "--deploy-all", "--json"))
    assert result["password_manager_pending"] == ["test"]
    monkeypatch.setattr(upgrade.Confirm, "ask", lambda *a, **kw: True)
    output = run("upgrade", "--deploy-all")
    assert "Password manager setup pending" in output and "old runtime" in output
    monkeypatch.setattr(
        upgrade,
        "upgrade_status",
        lambda: dict(status="pending", stage="identity", action="Retry", result=completed),
    )
    report = run("upgrade", "--status", ok=False)
    assert "Account IDs for test: pending" in report and "Retry" in report
    assert calls == [False, True]


def test_scoped_ftp_and_global_barrier(project, monkeypatch):
    root, master, _, value, run = setup(project)
    for name in ("bob", "carol", "dave"):
        run("user", "create", name, "--public-key", KEY, "--no-refresh")
    run("user", "disable", "dave", "--no-refresh")
    service = UserService()
    run("user", "ftp", "enable", "bob", "--dry-run", "--json")
    run("user", "ftp", "enable", "bob", "--no-refresh", ok=False)
    run("config", "ftp.enable_for_all_users", "true", "--yes", ok=False)
    assert not load_config(root / "sftpwarden.yaml").ftp.enable_for_all_users
    calls = []

    def collect(prompt, **kw):
        calls.append(prompt)
        if "carol" in prompt:
            raise ProviderError("cancelled")
        return value.read_text()

    monkeypatch.setattr(ftp_activation, "hidden", collect)
    run("config", "ftp.enable_for_all_users", "true", ok=False)
    assert len(calls) == 2 and "bob" in calls[0] and "carol" in calls[1]
    assert active().state.batch is None
    monkeypatch.setattr(ftp_activation, "hidden", lambda *a, **kw: value.read_text())
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    run("config", "ftp.enable_for_all_users", "true")
    assert set(active().state.batch.verifiers) == {"bob", "carol"}
    assert service.show_user("bob").ftp_password_hash is None
    run("config", "ftp.enable_for_all_users", "false")
    assert not active().state.batch
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: value.read_text())
    run("user", "ftp", "enable", "bob", "--no-refresh")
    scoped = service.show_user("bob")
    assert scoped.ftp_enabled and scoped.password_scope == "ftp_only"
    assert scoped.password_hash is None
    run("user", "ftp", "disable", "bob", "--no-refresh")
    assert not service.show_user("bob").ftp_enabled
    monkeypatch.setattr(passwords, "require_terminal", lambda: None)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: True)
    run("user", "update", "bob", "--allow-sftp-password", "--no-refresh")
    promoted = service.show_user("bob")
    assert promoted.password_scope == "account"
    assert promoted.password_hash == scoped.ftp_password_hash
    assert active().status(promoted)["availability"] == "current"
    run(*P, "generate", "carol", "--master-file", master, "--no-refresh")
    run(*P, "rotate", "carol", "--generate", "--master-file", master, "--no-refresh")
    assert active().status(service.show_user("carol"))["availability"] == "current"


def test_recovery_reset_and_deletion(project, monkeypatch, tmp_path):
    _, master, code, _, run = setup(project)
    original = UserService().show_user("alice")
    new = private(tmp_path / "new")
    newcode = tmp_path / "replacement"
    monkeypatch.setattr(manager, "hidden", lambda *a, **kw: code.read_text().strip())
    monkeypatch.setattr(manager, "new_master", lambda *a, **kw: new.read_text())
    run(*M, "recover", "--recovery-out", newcode)
    run(*M, "recover", "--recovery-out", tmp_path / "other", ok=False)
    run(*M, "unlock", "--master-file", master, ok=False)
    run(*M, "unlock", "--master-file", new)
    assert active().status(original)["availability"] == "current"

    def preview(action):
        return json.loads(run(*M, action, "--dry-run", "--json"))["revision"]

    rev = preview("reset")
    run(*M, "reset", "--revision", rev, "--confirm-context", "wrong", ok=False)
    run(
        *M,
        "reset",
        "--revision",
        rev,
        "--confirm-context",
        "test",
        "--recovery-out",
        tmp_path / "reset",
    )
    assert active().status(original)["availability"] == "verifier_only"
    run(*M, "delete", "--revision", rev, "--confirm-context", "test", ok=False)
    run(*M, "delete", "--revision", preview("delete"), "--confirm-context", "test")
    assert active().state.vault is None and UserService().show_user("alice") == original


def test_remember_and_revoke(project, monkeypatch):
    _, master, _, _, run = setup(project)

    class Keyring:
        data = {}

        def get_password(self, service, name):
            return self.data.get((service, name))

        def set_password(self, service, name, value):
            self.data[service, name] = value

        def delete_password(self, service, name):
            del self.data[service, name]

    monkeypatch.setattr(devices, "native_store", Keyring)
    run(*M, "unlock", "--master-file", master, "--remember")
    run(*M, "unlock", "--master-file", master, "--remember")
    count = len(Keyring.data)
    assert count == 1
    identifier = next(iter(json.loads(run(*M, "devices", "--json"))))
    assert devices.remembered(active())
    run(*M, "revoke-device", identifier)
    assert not devices.remembered(active())
    run(*M, "unlock", "--master-file", master, "--remember")
    run(*M, "lock")
    assert not devices.remembered(active())


def test_retired_identity_interruption_and_replay(project, monkeypatch):
    _, master, _, value, run = setup(project)
    service = UserService()
    original = service.show_user("alice")
    m = active()
    key = m.unlock(master.read_text())
    m.prepare(
        key,
        None,
        original.model_copy(update={"username": "aborted", "account_id": token()}),
        value.read_text(),
    )
    run(*P, "resume", "alice", "--master-file", master, ok=False)
    assert "discarded" in run(*P, "resume", "aborted", "--master-file", master)
    events = [e for e in active().state.events if e.account == "aborted"]
    assert events[0].operation == events[-1].operation
    run("user", "remove", "alice", "--yes", "--no-refresh")
    assert active().status(original)["availability"] == "stale"
    service.provider.upsert_user(original)
    m = active()
    with pytest.raises(ProviderError):
        m.disclose(key, service.show_user("alice"))
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: value.read_text())
    run(*P, "enroll", "alice", "--master-file", master)
    assert active().status(original)["availability"] == "current"


def test_rekey_and_unsafe_delivery(project, monkeypatch, tmp_path):
    root, master, old, _, run = setup(project)
    old_generation = active().state.vault.generation
    monkeypatch.setattr(manager, "hidden", lambda *a, **kw: master.read_text())
    (root / "data").mkdir(exist_ok=True)
    run(*M, "replace-code", "--recovery-out", root / "data" / "secret", ok=False)
    run(*M, "replace-code", "--recovery-out", old, ok=False)
    assert active().state.vault.generation == old_generation
    run(*M, "replace-code", "--recovery-out", tmp_path / "replaced")
    assert old_generation != active().state.vault.generation
    new = private(tmp_path / "second")
    monkeypatch.setattr(manager, "new_master", lambda *a, **kw: new.read_text())
    run(*M, "change-master", "--recovery-out", tmp_path / "changed")
    run(*M, "unlock", "--master-file", master, ok=False)
    run(*M, "unlock", "--master-file", new)
    run(*M, "enable")
    run(*M, "revoke-device", "absent", ok=False)
    run(*P, "generate", "alice", ok=False)


def test_upgrade_inventory_and_enrollment(
    project, monkeypatch, local_project_factory, capsys, test_password_hash
):
    from sftpwarden.users import ProviderUsers, SFTPUser

    _, entry = local_project_factory()
    service = UserService()
    service.provider.write(
        ProviderUsers(
            schema_version=3,
            users=[
                SFTPUser(
                    username="bob",
                    disabled=True,
                    password_hash=test_password_hash,
                    password_scope="account",  # noqa: S106
                ),
                SFTPUser(username="carol", disabled=True),
            ],
        )
    )
    assert manager.upgrade_contexts(False) == [entry.name]
    with pytest.raises(ProviderError):
        passwords.issuance(entry, service.list_users(), token(), None)
    monkeypatch.setattr(manager, "terminal", lambda: True)
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: False)
    assert manager.upgrade_contexts(True) == []
    output = capsys.readouterr().out
    assert "rotate bob" in output and "disabled=True" in output
    assert "carol" not in output and test_password_hash not in output
    assert active().state.mode == "off" and not manager.upgrade_contexts(True)
    with pytest.raises(ProviderError):
        passwords.issuance(entry, service.list_users(), token(), None, required=True)
    run = project[-1]
    run(*M, "enable", "--master-file", project[1], "--recovery-out", project[2])
    assert active().state.mode == "enabled"


def test_ftp_global_new_enabled_and_revoked(project, monkeypatch, test_password_hash):
    from sftpwarden.config import write_config
    from sftpwarden.config.access import FTPConfig

    root, master, _, value, run = setup(project)
    switch = ("config", "ftp.enable_for_all_users")
    run("user", "create", "sleeping", "--public-key", KEY, "--no-refresh")
    run("user", "disable", "sleeping", "--no-refresh")
    plan = json.loads(run(*switch, "true", "--dry-run", "--json"))
    assert plan["affected"] == ["alice"] and plan["missing"] == []
    assert active().state.batch is None
    run(*switch, "true", "--yes")
    run("user", "create", "bob", "--public-key", KEY, "--no-refresh", ok=False)
    run("user", "enable", "sleeping", "--no-refresh", ok=False)
    monkeypatch.setattr(passwords, "hidden", lambda *a, **kw: value.read_text())
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    run("user", "create", "bob", "--public-key", KEY, "--no-refresh")
    run("user", "enable", "sleeping", "--no-refresh")
    service = UserService()
    for name in ("bob", "sleeping"):
        user = service.show_user(name)
        assert user.password_scope == "ftp_only" and not user.password_hash
        assert active().status(user)["availability"] == "current"
    assert "global FTP" in run("user", "ftp", "disable", "bob", "--no-refresh")
    run("user", "update", "bob", "--password-hash", "!", "--no-refresh")
    run("user", "update", "bob", "--comment", "metadata", "--no-refresh")
    assert service.show_user("bob").ftp_password_hash == "!"
    assert json.loads(run("user", "ftp", "show", "bob", "--json"))["missing_password"]
    run("user", "ftp", "enable", "bob", "--json", ok=False)
    run("user", "update", "bob", "--password-hash", test_password_hash, "--no-refresh")
    assert service.show_user("bob").password_hash is None
    cfg = load_config(root / "sftpwarden.yaml")
    cfg.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=40000,
        passive_max_port=40010,
        advertised_address="127.0.0.1",
        enable_for_all_users=True,
    )
    write_config(root / "sftpwarden.yaml", cfg)
    preview = ftp_activation.deploy_check(service.entry, dry_run=True, unattended=False)
    assert preview["transport"] == "plain" and "without encryption" in preview["warning"]
    for action in ("show", "disable"):
        options = ["--no-refresh"] if action == "disable" else []
        status = json.loads(run("user", "ftp", action, "bob", "--json", *options))
        assert status["warning"] == preview["warning"]
    with pytest.raises(ProviderError, match="accept-plain-ftp"):
        ftp_activation.deploy_check(service.entry, dry_run=False, unattended=True)
    ftp_activation.deploy_check(service.entry, dry_run=False, unattended=True, accept_plain=True)
    assert active().state.batch


def test_offline_decline_preserves_remote_enrollment(project, monkeypatch):
    from sftpwarden.cli_commands import core
    from sftpwarden.security.vault import Vault

    root, _, _, _, run = project
    run(
        "init",
        "test",
        "--root",
        root,
        "--deploy",
        "kube",
        "--skip-checks",
        "--no-password-manager",
        "--yes",
    )
    entry = resolve_context()
    assert entry.manager_opt_out_pending
    assert manager.upgrade_contexts(False) == ["test"]
    remote = active()
    vault, _, _ = Vault.create(remote.state.context, token())
    remote.install(vault, "setup")
    monkeypatch.setattr(core, "deploy_context", lambda entry: "Deployed")
    monkeypatch.setattr(core, "complete_upgrade", lambda *a: {})
    monkeypatch.setattr(core, "begin_upgrade", lambda *a: None)
    monkeypatch.setattr(core, "prepare_upgrade", lambda *a, **kw: None)
    run("deploy", "--yes")
    assert not resolve_context().manager_opt_out_pending
    assert active().state.vault == vault


def test_import_rollback_does_not_resurrect_password(project, monkeypatch):
    from sftpwarden.services.provider_transfer import write_provider_users

    setup(project)
    service = UserService()
    before = service.list_users()

    def replace(data):
        return write_provider_users(
            entry=service.entry,
            config=service.config,
            provider=service.provider,
            source_users=data,
            mode="replace",
            dry_run=False,
            no_refresh=True,
        )

    edited = before.model_copy(deep=True)
    edited.users[0].comment = "Metadata only"
    replace(edited)
    assert active().status(before.users[0])["availability"] == "current"
    replace(before.model_copy(update={"users": []}))
    replace(before)
    assert service.list_users() == before
    assert active().status(before.users[0])["availability"] == "stale"
    from sftpwarden.services import manager_storage

    def offline(entry):
        raise ProviderError("unavailable")

    monkeypatch.setattr(manager_storage, "manager_for", offline)
    result = replace(before.model_copy(update={"users": []}))
    assert "withdrawals" in result.manual_action and not service.list_users().users


def test_legacy_yaml_management_waits_for_deploy(project, local_project_factory, monkeypatch):
    from sftpwarden.config import write_config
    from sftpwarden.services import identity_upgrade
    from sftpwarden.users import ProviderUsers, SFTPUser

    root, entry = local_project_factory()
    cfg = load_config(entry.config)
    cfg.provider.user_schema = 2
    write_config(entry.config, cfg)
    service = UserService()
    service.provider.path.unlink()
    service.provider.write(
        ProviderUsers(schema_version=2, users=[SFTPUser(username="alice", disabled=True)])
    )
    before = service.provider.path.read_bytes()
    _, master, code, value, run = project
    run(*M, "enable", "--master-file", master, "--recovery-out", code)
    update = (
        "user",
        "update",
        "alice",
        "--password-file",
        value,
        "--master-file",
        master,
        "--no-refresh",
    )
    run(*update, ok=False)
    from sftpwarden.services.provider_transfer import write_provider_users

    candidate = service.list_users()
    candidate.users[0].account_id = token()
    with pytest.raises(ProviderError, match="Deploy"):
        write_provider_users(
            entry=entry,
            config=cfg,
            provider=service.provider,
            source_users=candidate,
            mode="replace",
            dry_run=False,
            no_refresh=True,
        )
    assert service.provider.path.read_bytes() == before
    monkeypatch.setattr(identity_upgrade, "request", lambda *a: {"identity_version": 1})
    assert identity_upgrade.attempt(entry, deployed=True) == "prepared"
    run(*update)
    user = service.show_user("alice")
    assert user.disabled and user.account_id and active().status(user)["availability"] == "current"
    assert root == Path(entry.root)


def test_reveal_cancellation_and_stale_review(project, monkeypatch):
    _, master, _, _, run = setup(project)
    monkeypatch.setattr(passwords, "terminal", lambda: True)
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: False)
    run(*P, "show", "alice", ok=False)
    assert active().state.events[-1].outcome == "cancelled"

    def change(*a, **kw):
        UserService().update_user("alice", comment="concurrent")
        return True

    monkeypatch.setattr(typer, "confirm", change)
    run(*P, "show", "alice", ok=False)
    assert not any(
        e.action == "reveal" and e.outcome == "authorized" for e in active().state.events
    )
    run(*P, "show", "alice", "--json", ok=False)
    run("user", "update", "alice", "--allow-sftp-password", "--comment", "ignored", ok=False)
    run("user", "update", "alice", "--allow-sftp-password", ok=False)


def test_context_root_move_and_deletion_boundary(project, tmp_path):
    from sftpwarden.cli_commands.context import migrate_context_root
    from sftpwarden.utils.errors import SFTPWardenError

    root, master, _, value, run = setup(project)
    current = active()
    run("context", "remove", "test", "--yes", ok=False)
    assert root.exists() and active().state.context == current.state.context
    with pytest.raises(SFTPWardenError):
        migrate_context_root(
            resolve_context(), str(root / "nested"), delete_old_root=False, yes=True
        )
    path = tmp_path / "moved"
    moved = migrate_context_root(resolve_context(), str(path), delete_old_root=False, yes=True)
    recovery = manager_for(moved)
    assert recovery.state.context == current.state.context
    assert (
        recovery.disclose(recovery.unlock(master.read_text()), UserService().show_user("alice"))
        == value.read_text()
    )
    with pytest.raises(SFTPWardenError):
        migrate_context_root(resolve_context(), str(path), delete_old_root=False, yes=True)


def test_interrupted_provider_edit_recovers_without_disclosure(project, monkeypatch):
    _, master, _, value, run = setup(project)
    service = UserService()
    initial = service.show_user("alice")

    def fail(*a, **kw):
        raise ProviderError("Provider unavailable.")

    with monkeypatch.context() as patch:
        patch.setattr(type(service.provider), "mutate_user", fail)
        run(
            "user",
            "update",
            "alice",
            "--password-file",
            value,
            "--master-file",
            master,
            "--no-refresh",
            ok=False,
        )
    assert json.loads(run(*P, "status", "alice", "--json"))["next_action"] == "resume"
    assert "discarded" in run(*P, "resume", "alice", "--master-file", master)
    assert active().status(initial)["availability"] == "current"
    with monkeypatch.context() as patch:
        patch.setattr(type(active()), "reconcile", fail)
        run(
            "user",
            "update",
            "alice",
            "--password-file",
            value,
            "--master-file",
            master,
            "--no-refresh",
            ok=False,
        )
    changed = service.show_user("alice")
    assert changed.password_hash != initial.password_hash
    assert active().status(changed)["availability"] == "unknown"
    assert "committed" in run(*P, "resume", "alice", "--master-file", master)
    assert active().status(changed)["availability"] == "current"


def test_configure_ftp_network_and_consent(project, monkeypatch):
    root, _, _, _, run = setup(project)
    flags = (
        "config",
        "ftp",
        "--transport",
        "plain",
        "--host",
        "127.0.0.1",
        "--port",
        "2121",
        "--passive-min-port",
        "42000",
        "--passive-max-port",
        "42002",
        "--advertised-address",
        "127.0.0.1",
    )
    path = root / "sftpwarden.yaml"
    before = path.read_bytes()
    preview = json.loads(run(*flags, "--dry-run", "--json"))
    assert preview["phase"] == "preview" and preview["transport"] == "plain"
    assert "accept-plain-ftp" in run(*flags, "--yes", ok=False)
    assert path.read_bytes() == before
    saved = json.loads(run(*flags, "--json", "--accept-plain-ftp"))
    assert saved["requires_deploy"] and saved["context"] == "test"
    assert run("config", "ftp.port").strip() == "2121"
    run("config", "ftp.port", "42001", "--accept-plain-ftp", ok=False)
    run("config", "ftp.port", "2122", "--accept-plain-ftp")
    assert load_config(path).ftp.port == 2122
    run(
        "config",
        "ftp",
        "--transport",
        "explicit_tls",
        "--certificate-ref",
        "chain",
        "--private-key-ref",
        "key",
    )
    assert run("config", "ftp.tls.certificate_ref").strip() == "chain"
    live = load_config(path).ftp
    monkeypatch.setattr(ftp_activation, "deployed", lambda e: live)
    run("config", "ftp.transport", "plain", "--yes", ok=False)
    run("config", "ftp.transport", "off")
    assert load_config(path).ftp.tls is None
    run("config", "ftp", "--transport", "plain", "--private-key-ref", "unsafe", ok=False)
    run("config", "ftp", "--yes", ok=False)


def test_direct_cluster_commands_refuse_cross_target_ftp(project, monkeypatch):
    from sftpwarden.config import DeployTarget, KubernetesMode, write_config
    from sftpwarden.config.access import FTPConfig
    from sftpwarden.services import access_status

    root, _, _, _, run = setup(project)
    path = root / "sftpwarden.yaml"
    cfg = load_config(path)
    cfg.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35005,
        advertised_address="127.0.0.1",
    )
    for target, mode, command in [
        (DeployTarget.COMPOSE, KubernetesMode.MANIFESTS, ("kube", "apply")),
        (DeployTarget.KUBERNETES, KubernetesMode.MANIFESTS, ("helm", "upgrade")),
        (DeployTarget.KUBERNETES, KubernetesMode.HELM, ("kube", "apply")),
    ]:
        cfg.deploy.target = target
        cfg.kubernetes.mode = mode
        write_config(path, cfg)
        before = path.read_bytes()
        assert "deployment target" in run(*command, "--dry-run", "--json", ok=False)
        assert path.read_bytes() == before
    cfg.ftp = FTPConfig()
    write_config(path, cfg)
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"ftp_transport": "plain"})
    assert "deployment target" in run("kube", "apply", "--yes", ok=False)


def test_activation_prompts_even_with_transport_and_checks_recovery_pin(project, monkeypatch):
    root, _, _, _, run = setup(project)
    path = root / "sftpwarden.yaml"
    original = path.read_bytes()
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    answers = ["invalid", "explicit_tls"]
    monkeypatch.setattr(ftp_activation.typer, "prompt", lambda *a, **kw: answers.pop(0))
    args = (
        "config",
        "ftp",
        "--transport",
        "plain",
        "--host",
        "127.0.0.1",
        "--port",
        "2121",
        "--passive-min-port",
        "30001",
        "--passive-max-port",
        "30003",
        "--advertised-address",
        "127.0.0.1",
        "--certificate-ref",
        "chain",
        "--private-key-ref",
        "key",
        "--accept-recovery-certificate",
    )
    run(*args, "A" * 64, "--dry-run")
    assert not answers and path.read_bytes() == original
    args = (*args[:3], "explicit_tls", *args[4:])
    run(*args, "invalid", "--yes", ok=False)
    assert path.read_bytes() == original
    run(*args, "A" * 64, "--yes")
    assert load_config(path).ftp.tls.recovery_certificate_sha256 == "a" * 64


def test_guided_transport_review_and_global_removal(project, monkeypatch):
    from sftpwarden.config import write_config

    root, _, _, _, run = setup(project)
    path = root / "sftpwarden.yaml"
    initial = path.read_bytes()
    run("config", "ftp", "--transport", "plain", "--port", "-1", "--yes", ok=False)
    assert path.read_bytes() == initial
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    answers = ["plain", "127.0.0.1", 2121, 30020, 30025, "127.0.0.1"]
    monkeypatch.setattr(ftp_activation.typer, "prompt", lambda *a, **kw: answers.pop(0))
    run("config", "ftp", "--dry-run")
    assert not answers and path.read_bytes() == initial
    cfg = load_config(path)
    from sftpwarden.config.access import FTPConfig

    cfg.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35005,
        advertised_address="127.0.0.1",
        enable_for_all_users=True,
    )
    write_config(path, cfg)
    monkeypatch.setattr(ftp_activation, "deployed", lambda _: cfg.ftp)
    assert "Deploy to revoke" in run("config", "ftp", "--transport", "off")
    saved = load_config(path)
    assert saved.ftp.enable_for_all_users and saved.ftp.transport == "off"


def test_managed_ftp_generation_retry(project, monkeypatch):
    from sftpwarden.config import write_config
    from sftpwarden.config.access import FTPConfig
    from sftpwarden.runtime.folder_delivery import revision
    from sftpwarden.services import ftp_delivery

    root, master, _, value, run = setup(project)
    run("user", "create", "bob", "--public-key", KEY, "--no-refresh")
    cfg = load_config(root / "sftpwarden.yaml")
    cfg.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35005,
        advertised_address="127.0.0.1",
        enable_for_all_users=True,
    )
    write_config(root / "sftpwarden.yaml", cfg)
    entry = resolve_context()
    monkeypatch.setattr(ftp_activation, "hidden", lambda *a, **kw: value.read_text())
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    plan = ftp_activation.deploy_check(entry, dry_run=False, unattended=False, accept_plain=True)
    batch = active().state.batch
    service = UserService()
    assert batch and batch.source == revision(service.list_users()) and batch.target != batch.source
    held = True
    healthy = False

    def request(target, action, **kw):
        nonlocal held
        users = service.list_users()
        if action == "withdraw-ftp" and can_hold:
            held = True
        if action == "release-ftp":
            assert kw["snapshot"] == batch.target and kw["previous"] == batch.source
            held = False
        return dict(
            ftp=cfg.ftp.model_dump(),
            applied=healthy,
            ftp_held=held,
            snapshot=revision(users),
            ftp_users=[] if held else ["alice", "bob"],
        )

    monkeypatch.setattr(ftp_delivery, "request", request)
    with pytest.raises(ProviderError, match="unverified"):
        ftp_delivery.deliver(entry, plan, lambda: "ready")
    assert revision(service.list_users()) == batch.source
    healthy = True
    with pytest.raises(ProviderError, match="stale"):
        ftp_delivery.deliver(entry, dict(plan, operation="other"), lambda: "ready")
    held = False
    can_hold = False
    with pytest.raises(ProviderError, match="restricted"):
        ftp_delivery.deliver(entry, plan, lambda: "ready")
    assert revision(service.list_users()) == batch.source
    can_hold = True
    with monkeypatch.context() as patch:
        patch.setattr(ftp_delivery, "batch_users", lambda previous, batch: previous)
        with pytest.raises(ProviderError, match="generation changed"):
            ftp_delivery.deliver(entry, plan, lambda: "ready")
    assert held and revision(service.list_users()) == batch.source

    def interrupted(*a):
        raise ProviderError("interrupted")

    monkeypatch.setattr(ftp_delivery, "refresh_context", interrupted)
    with pytest.raises(ProviderError, match="interrupted"):
        ftp_delivery.deliver(entry, plan, lambda: "ready")
    assert held and revision(service.list_users()) == batch.target
    monkeypatch.setattr(ftp_activation, "deployed", lambda _: cfg.ftp)
    retry = ftp_activation.deploy_check(entry, dry_run=False, unattended=True)
    assert retry["operation"] == batch.operation
    ftp_delivery.deliver(entry, retry, lambda: "ready")
    assert retry["phase"] == "applied" and retry["admitted"] == 2
    assert active().state.batch is None and not held
    user = service.show_user("bob")
    assert not user.password_hash and active().status(user)["availability"] == "current"


def test_cancel_after_provider_commit_retains_every_record(project, monkeypatch):
    from sftpwarden.services.credentials import batch_users

    _, master, _, value, run = setup(project)
    for name in ("bob", "carol"):
        run("user", "create", name, "--public-key", KEY, "--no-refresh")
    monkeypatch.setattr(ftp_activation, "hidden", lambda *a, **kw: value.read_text())
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    run("config", "ftp.enable_for_all_users", "true")
    service = UserService()
    before = service.list_users()
    service.provider.replace_if_unchanged(before, batch_users(before, active().state.batch))
    run("config", "ftp.enable_for_all_users", "false")
    restored = active()
    assert restored.state.batch is None
    key = restored.unlock(master.read_text())
    for user in service.list_users().users:
        assert restored.status(user)["availability"] == "current"
        assert restored.disclose(key, user) == value.read_text()
        assert bool(user.password_hash) == (user.username == "alice")


def test_global_withdrawal_survives_inaccessible_manager(project, monkeypatch):
    root, _, _, _, run = setup(project)
    switch = ("config", "ftp.enable_for_all_users")
    run(*switch, "true", "--yes")

    def offline(entry):
        raise ProviderError("private diagnostic")

    monkeypatch.setattr(ftp_activation, "manager_for", offline)
    result = json.loads(run(*switch, "false", "--json"))
    assert "manager" in result["next_action"] and "private diagnostic" not in str(result)
    assert not load_config(root / "sftpwarden.yaml").ftp.enable_for_all_users


def test_empty_preference_allows_sealing(project):
    _, _, _, _, run = setup(project)
    run("config", "ftp.enable_for_all_users", "true", "--yes")
    assert active().state.batch is None
    active().disable()
    assert active().state.mode == "sealed"


def test_review_conflicting_batch_rechecks_provider(project, monkeypatch):
    from sftpwarden.services.credentials import batch_users

    _, master, _, value, run = setup(project)
    for name in ("bob", "carol"):
        run("user", "create", name, "--public-key", KEY, "--no-refresh")
    monkeypatch.setattr(ftp_activation, "hidden", lambda *a, **kw: value.read_text())
    monkeypatch.setattr(manager_input, "hidden", lambda *a, **kw: master.read_text())
    run("config", "ftp.enable_for_all_users", "true")
    service = UserService()
    before = service.list_users()
    after = batch_users(before, active().state.batch)
    after.users = [u for u in after.users if u.username != "carol"]
    service.provider.replace_if_unchanged(before, after)
    with pytest.raises(ProviderError, match="resolve-batch"):
        active().reconcile_batch(after)
    active().reconcile_batch(after, keep_conflicts=True)
    assert active().state.batch
    with pytest.raises(ProviderError, match="partial"):
        active().reconcile_batch(after, reviewed=True)
    assert "resolve-batch" in run("config", "ftp.enable_for_all_users", "false")
    assert active().state.batch and service.list_users() == after
    command = (*M, "resolve-batch")
    report = json.loads(run(*command, "--dry-run", "--json"))
    assert report["committed"] == ["bob"] and report["conflicts"] == ["carol"]
    run(*command, "--revision", report["revision"], ok=False)
    run("user", "disable", "bob", "--no-refresh")
    confirm = (*command, "--confirm-context", "test", "--revision")
    run(*confirm, report["revision"], ok=False)
    current = service.list_users()
    review = json.loads(run(*command, "--dry-run", "--json"))
    assert review["requires_unlock"]
    with monkeypatch.context() as patch:

        def concurrent_unlock(vault, source):
            key = vault.unlock(source.read_text())
            active().commit("reveal", "alice", "denied")
            return key

        patch.setattr(manager, "unlock", concurrent_unlock)
        assert "inputs changed" in run(
            *confirm, review["revision"], "--master-file", master, ok=False
        )
    assert active().state.batch and service.list_users() == current
    review = json.loads(run(*command, "--dry-run", "--json"))
    run(*confirm, review["revision"], "--master-file", master)
    assert service.list_users() == current
    assert active().state.batch is None
    assert active().status(service.show_user("bob"))["availability"] == "current"
    restored = active()
    key = restored.unlock(master.read_text())
    assert restored.disclose(key, service.show_user("bob")) == value.read_text()
    assert restored.disclose(key, service.show_user("alice")) == value.read_text()
    run(*confirm, review["revision"], ok=False)


@pytest.mark.parametrize("mode", ["merge", "replace"])
def test_bulk_grant_checks_transport_before_write(project, monkeypatch, mode):
    from sftpwarden.config.access import FTPConfig
    from sftpwarden.services import access_status, provider_transfer

    setup(project)
    service = UserService()
    before = service.list_users()
    target = before.model_copy(deep=True)
    target.users[0].ftp_enabled = True
    running = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35001,
        advertised_address="127.0.0.1",
    )
    monkeypatch.setattr(
        access_status, "inspect_access", lambda _: dict(ftp=running.model_dump(), ftp_users=[])
    )
    for dry in (True, False):
        with pytest.raises(ProviderError, match="Deploy"):
            provider_transfer.write_provider_users(
                entry=service.entry,
                config=service.config,
                provider=service.provider,
                source_users=target,
                mode=mode,
                dry_run=dry,
                no_refresh=True,
            )
    assert service.list_users() == before


def test_membership_requires_live_generation(project, monkeypatch):
    from sftpwarden.config import write_config
    from sftpwarden.config.access import SharedFolder
    from sftpwarden.services import access_status

    root, _, _, _, _ = setup(project)
    service = UserService()
    definition = SharedFolder(upload_dir="upload", generation=token())
    service.config.shared_folders["acme"] = definition
    write_config(root / "sftpwarden.yaml", service.config)
    live = {}
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"status": "complete"})
    monkeypatch.setattr(access_status, "inspect_access", lambda _: live)

    def create():
        service.add_user(username="bob", shared_folder="acme", public_keys=[KEY])

    for folders in (None, {}, {"acme": SharedFolder(upload_dir="upload").model_dump()}):
        if folders is not None:
            live.update(folders=folders)
        with pytest.raises(ProviderError, match="folder"):
            create()
    assert len(service.list_users().users) == 1
    from sftpwarden.runtime.folder_delivery import revision

    live.update(folders={"acme": definition.model_dump()}, applied=False)
    with pytest.raises(ProviderError, match="folder"):
        create()
    live.update(applied=True, snapshot=revision(service.list_users()))
    create()
    assert service.show_user("bob").shared_folder == definition.reference("acme")


def test_delivery_is_not_application(project, monkeypatch):
    from sftpwarden.runtime.folder_delivery import revision

    _, _, _, _, run = setup(project)
    service = UserService()
    evidence = dict(
        ftp=service.config.ftp.model_dump(),
        ftp_held=False,
        ftp_users=[],
        snapshot=revision(service.list_users()),
        applied=False,
    )
    monkeypatch.setattr(passwords, "inspect_access", lambda _: evidence)

    def show():
        return json.loads(run("user", "ftp", "show", "alice", "--json"))

    assert show()["delivered"] and show()["phase"] == "pending"
    evidence["applied"] = True
    assert show()["phase"] == "applied"
    evidence["ftp_users"] = ["alice"]
    assert show()["phase"] != "applied"
    evidence["ftp_held"] = True
    assert show()["phase"] == "held"


def test_structured_ftp_change_with_deployment_advice(project, monkeypatch):
    from sftpwarden.cli_commands import workflows

    _, _, _, _, run = setup(project)
    monkeypatch.setattr(workflows, "_kubernetes_config", lambda _: UserService().config)
    report = json.loads(run("user", "ftp", "enable", "alice", "--json"))
    assert report["phase"] == "pending" and "deploy" in report["next_action"]
    assert UserService().show_user("alice").ftp_enabled
    disabled = json.loads(run("user", "ftp", "disable", "alice", "--json"))
    assert not disabled["individual"] and "deploy" in disabled["next_action"]
    assert not UserService().show_user("alice").ftp_enabled


def test_json_refresh_failure_preserves_saved_edit(project, monkeypatch):
    from sftpwarden import refresh

    setup(project)

    def offline(entry):
        raise OSError("private diagnostic")

    monkeypatch.setattr(refresh, "refresh_context", offline)
    args = ["user", "ftp", "enable", "alice", "--json"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and not result.stderr
    report = json.loads(result.stdout)
    assert "private diagnostic" not in result.stdout
    assert report["phase"] == "pending" and "Refresh failed" in report["next_action"]
    assert UserService().show_user("alice").ftp_enabled
    unchanged = CliRunner().invoke(app, args)
    assert unchanged.exit_code == 0 and json.loads(unchanged.stdout)["individual"]

    from sftpwarden.runtime.folder_delivery import revision

    def receipt(entry):
        service = UserService()
        return dict(
            ftp=service.config.ftp.model_dump(),
            ftp_held=False,
            applied=True,
            ftp_users=[],
            snapshot=revision(service.list_users()),
        )

    monkeypatch.setattr(refresh, "refresh_context", lambda entry: "refresh completed")
    monkeypatch.setattr(passwords, "inspect_access", receipt)
    result = CliRunner().invoke(app, ["user", "ftp", "disable", "alice", "--json"])
    assert result.exit_code == 0 and not result.stderr
    report = json.loads(result.stdout)
    assert report["delivered"] and report["phase"] == "applied" and not report["effective"]


def test_remote_activation_checks_transport(project, monkeypatch):
    from sftpwarden.cli_commands import config
    from sftpwarden.config.access import FTPConfig
    from sftpwarden.services import deployment_upgrade

    setup(project)
    service = UserService()
    entry = service.entry.model_copy(update={"config": "", "remote": True})
    service.config.ftp = FTPConfig(
        transport="plain",
        host="127.0.0.1",
        port=2121,
        passive_min_port=35000,
        passive_max_port=35001,
        advertised_address="127.0.0.1",
    )
    monkeypatch.setattr(deployment_upgrade, "context_config", lambda _: service.config)
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    monkeypatch.setattr(config, "choose_transport", lambda _: "explicit_tls")
    with pytest.raises(ProviderError, match="transport"):
        ftp_activation.deploy_check(entry, dry_run=False, unattended=False, accept_plain=True)
    monkeypatch.setattr(config, "choose_transport", lambda _: "plain")
    monkeypatch.setattr(ftp_activation.typer, "confirm", lambda *a, **kw: False)
    with pytest.raises(ProviderError, match="accept-plain-ftp"):
        ftp_activation.deploy_check(entry, dry_run=False, unattended=False)
    plan = ftp_activation.deploy_check(entry, dry_run=False, unattended=False, accept_plain=True)
    assert plan["transport"] == "plain" and plan["warning"] and plan["phase"] == "pending"


def test_local_deployment_reviews_transport_and_removal(project, monkeypatch):
    from sftpwarden.cli_commands import config
    from sftpwarden.services import access_status

    _, _, _, _, run = setup(project)
    entry = resolve_context()
    monkeypatch.setattr(access_status, "previous_transport", lambda _: {"ftp_transport": "plain"})
    withdrawal = ftp_activation.deploy_check(entry, dry_run=True, unattended=True)
    assert withdrawal["withdraw"] and withdrawal["transport"] == "off"
    run(
        "config",
        "ftp",
        "--transport",
        "plain",
        "--host",
        "127.0.0.1",
        "--port",
        "2121",
        "--passive-min-port",
        "30020",
        "--passive-max-port",
        "30025",
        "--advertised-address",
        "127.0.0.1",
        "--yes",
        "--accept-plain-ftp",
    )
    monkeypatch.setattr(manager_input, "terminal", lambda: True)
    monkeypatch.setattr(config, "choose_transport", lambda _: "explicit_tls")
    with pytest.raises(ProviderError, match="selected transport"):
        ftp_activation.deploy_check(entry, dry_run=False, unattended=False, accept_plain=True)
    plan = ftp_activation.deploy_check(entry, dry_run=True, unattended=False)
    assert plan["phase"] == "preview" and plan["requires_deploy"] and plan["warning"]
    assert load_config(entry.config).ftp.transport == "plain"
    live = iter([None, load_config(entry.config).ftp])
    monkeypatch.setattr(ftp_activation, "deployed", lambda _: next(live))
    assert "Deployment changed" in run("config", "ftp", "--transport", "off", "--yes", ok=False)
    assert load_config(entry.config).ftp.transport == "plain"
