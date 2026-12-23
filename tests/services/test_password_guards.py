"""Failure boundaries for administrator-only credentials and private activation."""

from types import SimpleNamespace

import pytest
import typer

from sftpwarden.cli_commands import manager_input as prompts
from sftpwarden.config import default_project_config
from sftpwarden.security.vault import Vault, token
from sftpwarden.services import devices
from sftpwarden.services.credentials import Issuance, credential, review, stage_global
from sftpwarden.services.manager_recovery import restore, snapshot
from sftpwarden.services.manager_storage import LocalStore
from sftpwarden.services.password_manager import Manager, State
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError, RuntimeError


@pytest.fixture
def unlocked(tmp_path):
    m = Manager(LocalStore(tmp_path))
    vault, key, _ = Vault.create(m.state.context, token())
    m.install(vault, "setup")
    return m, key


def test_native_store_selection_and_expiry(unlocked, monkeypatch, tmp_path):
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    manager, key = unlocked
    cache = {}

    def set_value(service, name, value):
        cache[name] = value

    backend = SimpleNamespace(
        set_password=set_value,
        get_password=lambda service, name: cache.get(name),
        delete_password=lambda service, name: cache.pop(name),
    )
    monkeypatch.setattr(devices.platform, "system", lambda: "unsupported")
    with pytest.raises(ProviderError):
        devices.native_store()
    with pytest.raises(ProviderError):
        devices.remember(manager, key)
    monkeypatch.setattr(devices.platform, "system", lambda: "Darwin")

    def module(name):
        assert name == "keyring.backends.macOS"
        return SimpleNamespace(Keyring=lambda: backend)

    monkeypatch.setattr(devices, "importlib", SimpleNamespace(import_module=module))
    monkeypatch.setattr(devices, "time", SimpleNamespace(time=lambda: 1000))
    devices.remember(manager, key)
    name = next(iter(manager.state.devices))
    assert manager.state.devices[name].expires == 1900
    assert prompts.unlock(manager) == key
    assert cache[name] not in snapshot(manager)["payload"]
    assert not State.parse(snapshot(manager)["payload"].encode()).devices
    monkeypatch.setattr(devices.time, "time", lambda: 1900)
    assert devices.remembered(manager) is None
    assert name not in cache
    monkeypatch.setattr(devices.time, "time", lambda: 1899)
    cache.clear()
    assert devices.remembered(manager) is None
    cache[name] = "malformed"
    assert devices.remembered(manager) is None
    assert manager.state.events[-1].outcome == "denied"
    monkeypatch.setattr(devices.importlib, "import_module", lambda path: None)
    with pytest.raises(ProviderError):
        devices.native_store()
    devices.revoke(manager)
    assert manager.state.devices == {}


def test_reconcile_after_publish_then_rotate(unlocked, test_password_hash):
    from sftpwarden.services.credentials import batch_users, verify_known

    manager, key = unlocked
    config = default_project_config("staged")
    config.ftp.enable_for_all_users = True
    values = {"bob": token(), "carol": token()}
    source = ProviderUsers(
        schema_version=3, users=[SFTPUser(username=n, account_id=token()) for n in values]
    )
    stage_global(manager, key, config, source, review(config, source), values)
    with pytest.raises(ProviderError, match="Reconcile"):
        manager.prepare(key, source.users[0], source.users[0], token())
    with pytest.raises(RuntimeError, match="pending"):
        snapshot(manager)
    published = batch_users(source, manager.state.batch)
    bob, carol = published.users
    carol.disabled = True
    restart = Manager(manager.target)
    issue = Issuance(restart, key, token(), published)
    replacement = credential(bob, test_password_hash, ftp=True)
    issue.prepare(published, replacement)
    with pytest.raises(RuntimeError, match="pending"):
        snapshot(restart)
    published.users[0] = replacement.model_copy(update={"comment": "changed after write"})
    recovered = Manager(manager.target)
    assert recovered.reconcile(published) == "committed"
    assert Manager(manager.target).reconcile(published) == "idle"
    assert not carol.password_hash and carol.password_scope == "ftp_only"
    verify_known(carol, recovered.disclose(key, carol))
    assert not recovered.state.batch


def test_withdrawn_proposal_cannot_be_replayed(unlocked, test_password_hash):
    manager, key = unlocked
    before = SFTPUser(username="bob", account_id=token())
    updated = credential(before, test_password_hash, ftp=True)
    manager.prepare(key, before, updated, token())
    manager.state.withdrawn["bob"] = manager.state.pending.proposed.records["bob"].revision
    manager.commit("withdraw", "bob")
    with pytest.raises(ProviderError, match="withdrawn"):
        Manager(manager.target).reconcile(ProviderUsers(schema_version=3, users=[updated]))
    assert Manager(manager.target).state.pending


def test_revoke_retries_only_own_keyring_entries(unlocked, monkeypatch, tmp_path):
    monkeypatch.setenv("SFTPWARDEN_HOME", str(tmp_path / "home"))
    manager, key = unlocked
    items = {}
    backend = SimpleNamespace(
        set_password=lambda s, n, v: items.update({(s, n): v}),
        get_password=lambda s, n: items.get((s, n)),
        delete_password=lambda s, n: items.pop((s, n)),
    )
    monkeypatch.setattr(devices, "native_store", lambda: backend)
    monkeypatch.setattr(devices, "owner", lambda: "first")
    devices.remember(manager, key)
    first = next(iter(manager.state.devices))
    stale = Manager(manager.target)
    with monkeypatch.context() as second:
        second.setattr(devices, "owner", lambda: "second")
        devices.remember(manager, key)
        devices.revoke(manager, first)
        assert len(items) == 2 and devices.remembered(manager) == key
    devices.cleanup(stale)
    assert len(items) == 2

    def offline(*args):
        raise OSError

    with monkeypatch.context() as unavailable:
        unavailable.setattr(backend, "delete_password", offline)
        assert devices.remembered(manager) is None
        assert len(items) == 2
    assert devices.remembered(Manager(manager.target)) is None
    assert len(items) == 1 and next(iter(items))[1] != first
    with monkeypatch.context() as broken:
        broken.setattr(manager.target, "publish", offline)
        with pytest.raises(ProviderError, match="remember"):
            devices.remember(manager, key)
    assert len(items) == 1


def test_delivery_fails_before_publication(tmp_path, monkeypatch):
    m = Manager(LocalStore(tmp_path))
    path = tmp_path / "recovery"
    setup = prompts.Enrollment(recovery=path)
    monkeypatch.setattr(prompts, "read_secret", lambda p: "different")
    with pytest.raises(ProviderError):
        setup.initialize(m, token())
    assert not m.target.read() and not path.exists()
    with pytest.raises(ProviderError):
        prompts.deliver(token(), tmp_path / "missing" / "result")
    m.disable()
    with pytest.raises(ProviderError):
        setup.initialize(m, None)
    with pytest.raises(ProviderError):
        prompts.Enrollment(master=path, recovery=tmp_path / "missing" / "code").choose("dev")
    monkeypatch.setattr(prompts, "terminal", lambda: True)
    monkeypatch.setattr(typer, "confirm", lambda *a, **kw: False)
    monkeypatch.setattr(typer, "echo", lambda *a, **kw: None)
    with pytest.raises(ProviderError):
        prompts.deliver(token(), None)

    def cancel(*args):
        raise EOFError

    monkeypatch.setattr(prompts.getpass, "getpass", cancel)
    with pytest.raises(ProviderError):
        prompts.hidden("master")


def test_lost_grant_and_credential_conflicts(unlocked, test_password_hash):
    m, key = unlocked
    user = SFTPUser(username="alice", account_id=token(), password_hash=test_password_hash)
    users = ProviderUsers(users=[user])
    before = Manager(m.target)
    issue = Issuance(before, key, token(), users)
    m.disable()
    with pytest.raises(ProviderError):
        issue.prepare(users, user)
    with pytest.raises(ProviderError):
        issue.complete(users)
    with pytest.raises(ProviderError):
        m.current()
    with pytest.raises(RuntimeError):
        restore(m, None, dry=True)
    with pytest.raises(ProviderError):
        m.current(sealed=True).store(key, user, "unsafe\nvalue")
    with pytest.raises(ProviderError):
        m.current(sealed=True).store(key, SFTPUser(username="unknown"), token())
    assert not m.state.pending


def test_activation_blockers_and_stale_review(unlocked, test_password_hash):
    m, key = unlocked
    cfg = default_project_config("scope")
    cfg.ftp.enable_for_all_users = True
    alice = SFTPUser(username="alice", account_id=token())
    users = ProviderUsers(schema_version=3, users=[alice])
    plan = review(cfg, users, cfg)
    assert plan.deployed_global and plan.desired_global
    assert plan.account_ids == {"alice": alice.account_id}
    for secret, values in ((key, {}), (None, {"alice": token()})):
        with pytest.raises(ProviderError):
            stage_global(m, secret, cfg, users, plan, values)
    assert not m.state.batch
    waiting = Manager(LocalStore(m.target.directory / "waiting"))
    with pytest.raises(ProviderError):
        stage_global(waiting, None, cfg, users, plan, {"alice": token()})
    with pytest.raises(ProviderError):
        Issuance(waiting, None, token(), users).prepare(users, alice)
    with pytest.raises(ProviderError):
        Issuance(m, None, token(), users).prepare(users, alice)
    m.prepare(key, alice, credential(alice, test_password_hash), token())
    with pytest.raises(ProviderError):
        stage_global(m, key, cfg, users, plan, {"alice": token()})
    with pytest.raises(ProviderError):
        m.prepare(key, alice, credential(alice, test_password_hash), token())
    assert m.reconcile(users) == "discarded"
    cfg.provider.query = "select username from accounts"
    unsupported = alice.model_copy(
        update={"password_hash": "$y$j9T$sample$" + "a" * 43, "password_scope": "account"}
    )
    blocked = review(cfg, ProviderUsers(schema_version=3, users=[unsupported]))
    assert len(blocked.blockers) == 2
    with pytest.raises(ProviderError):
        credential(unsupported, test_password_hash, ftp=True)
    assert unsupported.password_hash.startswith("$y$")


def test_corrupt_storage_is_not_absence(tmp_path, unlocked):
    m, _ = unlocked
    with pytest.raises(ProviderError):
        m.target.publish(m.raw, b"")
    for patch in ({"mode": "off"}, {"mode": "enabled", "vault": None}, {"context": token()}):
        malformed = m.state.model_copy(update=patch)
        with pytest.raises(ProviderError):
            State.parse(malformed.model_dump_json().encode())
    target = LocalStore(tmp_path / "orphan")
    target.directory.mkdir(mode=0o700, parents=True)
    (target.directory / "unpublished").touch()
    with pytest.raises(ProviderError):
        Manager(target)
