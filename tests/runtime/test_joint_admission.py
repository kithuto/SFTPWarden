"""Exercise restricted startup, selective revocation and failure containment."""

from __future__ import annotations

import stat
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sftpwarden.config import default_project_config
from sftpwarden.config.access import FTPConfig, SharedFolder
from sftpwarden.runtime import core, ftp, gate, probes, sessions, worker
from sftpwarden.runtime.lifecycle import atomic_json, read_json
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import RuntimeError

PUBLIC = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFMsDFmvcbuEKKQ2nRx6M4jxyJuS9KoOesN7GyrXw+d+"
KEY = gate.Grant("alice", 10000, 10000, 0, "transfer", "key", "key-a", 0, "-", "/data/alice")


@pytest.fixture
def env(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(sessions, "PROC", proc)
    for module in (gate, sessions):
        monkeypatch.setattr(module, "RUN", run)
    monkeypatch.setattr(gate, "admission_barrier", nullcontext)
    monkeypatch.setattr(probes, "process_matches", bool)
    monkeypatch.setattr(gate, "process_matches", bool)
    monkeypatch.setattr(probes, "sshd_accepting", lambda: True)
    monkeypatch.setattr(ftp, "accepting", lambda *a: True)
    gate.initialize()
    cfg = default_project_config("sample")
    cfg.server.state_dir = str(tmp_path)
    cfg.server.data_dir = str(tmp_path / "data")
    cfg.ftp = FTPConfig(
        host="127.0.0.1",
        port=2121,
        transport="plain",
        advertised_address="127.0.0.1",
        passive_min_port=40000,
        passive_max_port=40008,
    )
    live = dict(
        version=1,
        joint=True,
        generation="new",
        owner=True,
        sshd=True,
        ftp=True,
        port=2121,
        ipv6=False,
        tls=False,
        phase="starting",
        heartbeat=10,
    )
    atomic_json(tmp_path / "lifecycle.json", live)
    return cfg, live, run


def test_private_shared_and_ftp_only_projections(env, test_password_hash):
    cfg, _, _ = env
    cfg.shared_folders = {"group": SharedFolder(upload_dir="files")}
    users = ProviderUsers(
        schema_version=3,
        users=[
            SFTPUser(
                username="alice",
                password_hash=test_password_hash,
                password_scope="account",  # noqa: S106 - scope
                ftp_enabled=True,
                keys=[dict(name="example", public_key=PUBLIC)],
                shared_folder="group",
            ),
            SFTPUser(
                username="bob",
                ftp_enabled=True,
                ftp_password_hash=test_password_hash,
                password_scope="ftp_only",  # noqa: S106 - scope
            ),
            SFTPUser(username="carol", disabled=True),
        ],
    )
    state = core.RuntimeState({})

    def policy():
        plan = core.build_runtime_plan(cfg, users, state)
        return gate.policy(cfg, users, state, plan, [])

    grants = policy()
    assert {(g.user, g.kind) for g in grants} == {
        ("alice", "key"),
        ("alice", "ssh"),
        ("alice", "ftp"),
        ("bob", "ftp"),
    }
    for grant in grants:
        assert (grant.verifier == test_password_hash) == (grant.kind == "ftp")
        assert bool(grant.shared) == (grant.user == "alice")
        assert test_password_hash not in repr(grant)
    cfg.auth.allow_password = False
    assert {g.kind for g in policy()} == {"ftp", "key"}


def test_missing_private_only_preserves_ssh(env):
    cfg, _, _ = env
    cfg.sync.disable_missing_users = False
    previous = [KEY, replace(KEY, kind="ftp"), replace(KEY, shared=50123)]
    users = ProviderUsers(schema_version=3, users=[])
    state = core.RuntimeState({})
    plan = core.build_runtime_plan(cfg, users, state)
    assert gate.policy(cfg, users, state, plan, previous) == [KEY]


def test_maintenance_reopens_only_proven_private_ssh(env, monkeypatch):
    _, live, run = env
    grants = [KEY, replace(KEY, kind="ftp"), replace(KEY, shared=50123)]
    gate.switch(live, grants)
    op = {"operation_id": "original", "plan": {"retained_private": ["alice"]}}
    for _ in range(2):
        gate.fence(live, {"alice"}, op)
    gate.resume_private(live, dict(operation_id="different"), {"alice"})
    assert gate.read(run / "access") == []
    check = Mock()
    monkeypatch.setattr(gate, "verify_accounts", check)
    gate.resume_private(live, op, {"alice"})
    check.assert_called_once_with([KEY])
    assert gate.read(run / "access") == [KEY]
    gate.initialize()
    gate.resume_private(live, op, {"alice"})
    assert not gate.read(run / "access")


def test_startup_receipts_and_health(env, tmp_path, monkeypatch):
    cfg, live, run = env
    monkeypatch.setattr(gate, "verify_accounts", lambda grants: None)
    state = core.RuntimeState({}, fingerprint="fresh")
    gate.finish(cfg, state, [KEY])
    assert not core.state_path(cfg).exists() and not (run / "access").read_bytes()
    with pytest.raises(RuntimeError, match="stale"):
        gate.startup(tmp_path, live)
    atomic_json(tmp_path / "sync-status.json", dict(version=1, generation="new", pending=True))
    gate.startup(tmp_path, live)
    assert gate.read(run / "access") == [KEY]
    assert core.RuntimeState.load(core.state_path(cfg)) == state
    assert not (run / "candidate").exists()

    def probe():
        atomic_json(tmp_path / "lifecycle.json", live)
        return probes.probe_runtime(tmp_path, now=11)

    assert not probe()[0]
    live["phase"] = "running"
    assert probe()[0] and "without encryption" in probe()[1]
    live["tls"] = True
    assert "explicit FTPS" in probe()[1]
    live["ftp"] = False
    assert not probe()[0]
    del live["ftp"]
    assert probe()[0]
    (run / "access").write_bytes(b"")
    assert not probe()[0]
    (run / "access").unlink()
    assert not probe()[0]


def test_deny_first_retry_rolls_back_only_new_grants(env, tmp_path, monkeypatch):
    cfg, live, run = env
    monkeypatch.setattr(gate, "verify_accounts", lambda grants: None)
    live.update(phase="running")
    atomic_json(tmp_path / "lifecycle.json", live)
    old = replace(KEY, token="old")  # noqa: S106 - fingerprint
    new = replace(KEY, token="new")  # noqa: S106 - fingerprint
    short = replace(KEY, expires=300)
    monkeypatch.setattr(gate, "time", SimpleNamespace(time=lambda: 200, monotonic=lambda: 10))
    gate.switch(live, [KEY, old])
    state = core.RuntimeState({}, fingerprint="new")
    monkeypatch.setattr(gate, "policy", lambda *a: [short, new])
    candidate = gate.restrict(cfg, None, state, None)
    assert gate.read(run / "access") == [short]
    with monkeypatch.context() as mp:
        mp.setattr(core.RuntimeState, "save", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            gate.finish(cfg, state, candidate)
    assert gate.read(run / "access") == [short]
    gate.finish(cfg, state, candidate)
    assert gate.read(run / "access") == [short, new]
    gate.expire(live)
    gate.time.time = lambda: 300
    gate.expire(live)
    assert gate.read(run / "access") == [new]
    gate.fence(live, {"alice"})
    assert not gate.read(run / "access")
    (run / "access").write_text("stale")
    with pytest.raises(RuntimeError, match="unverified"):
        gate.restrict(cfg, None, state, None)
    live["next_sweep"] = 0
    with pytest.raises(RuntimeError, match="Unexpected"):
        gate.expire(live)
    (run / "ready").unlink()
    with pytest.raises(RuntimeError, match="stale"):
        gate.expire(live)


def test_absent_or_interrupted_supervisor(env, tmp_path, monkeypatch):
    cfg, live, run = env
    (tmp_path / "lifecycle.json").unlink()
    with pytest.raises(RuntimeError, match="supervisor"):
        gate.restrict(cfg, None, None, None)
    for key in ("worker", "sshd", "ftp"):
        with pytest.raises(RuntimeError, match="unavailable"):
            gate.check_listeners(live | {key: False})
    monkeypatch.setattr(gate, "time", SimpleNamespace(monotonic=iter([10, 16]).__next__))
    with pytest.raises(RuntimeError, match="unavailable"):
        gate.startup(tmp_path, live | dict(ftp=False))
    assert not (run / "ready").exists()
    monkeypatch.setattr(worker.sys, "argv", ["worker", "--once", "file"])
    monkeypatch.setattr(worker.signal, "signal", Mock())
    monkeypatch.setattr(worker, "apply_once", Mock(side_effect=KeyboardInterrupt))
    assert worker.main() == 1


def test_offline_pass_is_pending_until_verified_startup(
    env, tmp_path, monkeypatch, reconciliation_lock
):
    cfg, live, run = env
    state = core.RuntimeState({})
    users = ProviderUsers(schema_version=3, users=[])
    monkeypatch.setattr(core, "load_config", lambda _: cfg)
    monkeypatch.setattr(core, "load_runtime_inputs", lambda _: (cfg, users, state))
    monkeypatch.setattr(gate, "verify_accounts", lambda grants: None)
    core.apply_once("config")
    status = tmp_path / "sync-status.json"
    assert read_json(status)["pending"] and not (run / "ready").exists()
    gate.startup(tmp_path, live)
    live["phase"] = "running"
    atomic_json(tmp_path / "lifecycle.json", live)
    assert not read_json(status)["pending"]
    core.apply_once("config")
    record = read_json(status)
    assert (
        record["attempt_monotonic"] <= record["received_monotonic"] <= record["success_monotonic"]
    )
    assert record["failure"] is None


def test_mapping_requires_exact_groups_and_safe_home(monkeypatch):
    account = SimpleNamespace(
        pw_name="alice", pw_uid=KEY.uid, pw_gid=KEY.gid, pw_dir=KEY.home, pw_shell="/sbin/nologin"
    )
    group = SimpleNamespace(gr_mem=["alice"], gr_name=KEY.group)
    groups = [group]
    monkeypatch.setattr(core, "pwd", SimpleNamespace(getpwall=lambda: [account]))
    monkeypatch.setattr(core, "grp", SimpleNamespace(getgrall=lambda: groups))
    info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
    monkeypatch.setattr(gate, "Path", lambda home: SimpleNamespace(lstat=lambda: info))
    gate.verify_accounts([KEY])
    shared = replace(KEY, shared=50123)
    with pytest.raises(RuntimeError):
        gate.verify_accounts([shared])
    groups.append(SimpleNamespace(gr_mem=["alice"], gr_name="swf.50123"))
    gate.verify_accounts([shared])
    info.st_mode = stat.S_IFLNK
    with pytest.raises(RuntimeError):
        gate.verify_accounts([shared])
    monkeypatch.setattr(core, "pwd", None)
    with pytest.raises(RuntimeError):
        gate.verify_accounts([])


def test_orphan_or_lost_receipt_contains_without_signalling(env, monkeypatch):
    _, live, run = env
    (sessions.PROC / "40").mkdir()
    monkeypatch.setattr(sessions, "process_info", lambda p: ("sshd-session", KEY.uid, 1))
    with pytest.raises(RuntimeError, match="process"):
        gate.switch(live, [KEY])
    assert (run / "contain").exists() and not (run / "access").exists()
    (run / "sessions" / ".40").touch()
    gate.initialize()
    assert not (run / "contain").exists() and not list((run / "sessions").iterdir())


def test_stalled_listener_retries_but_failed_start_never_opens(env, tmp_path, monkeypatch):
    cfg, live, run = env
    monkeypatch.setattr(gate, "verify_accounts", lambda grants: None)
    gate.finish(cfg, core.RuntimeState({}), [KEY])
    atomic_json(tmp_path / "sync-status.json", dict(version=1, generation="new", pending=True))
    listener = Mock(side_effect=[RuntimeError("busy"), None])
    monkeypatch.setattr(gate, "check_listeners", listener)
    monkeypatch.setattr(core.RuntimeState, "save", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        gate.startup(tmp_path, live)
    assert listener.call_count == 2
    assert not (run / "access").read_bytes()
    assert not (tmp_path / "state.json").exists()
    live["phase"] = "stopping"
    atomic_json(tmp_path / "lifecycle.json", live)
    with pytest.raises(RuntimeError, match="not accepting"):
        gate.finish(cfg, core.RuntimeState({}), [KEY])


@pytest.mark.parametrize("state", ["S", "T"])
def test_unconfirmed_termination_is_never_success(env, monkeypatch, state):
    proc = sessions.PROC / "10"
    task = proc / "task" / "10"
    task.mkdir(parents=True)
    (task / "children").touch()
    (proc / "stat").write_text(f"10 (vsftpd) {state}")
    monkeypatch.setattr(sessions, "signal", SimpleNamespace(SIGSTOP=19, SIGKILL=9))
    monkeypatch.setattr(sessions, "process_info", lambda p: ("vsftpd", 65534, 9))
    monkeypatch.setattr(sessions, "process_identity", lambda p: "123")
    monkeypatch.setattr(sessions, "process_matches", bool)
    monkeypatch.setattr(sessions, "linux", SimpleNamespace(pidfd_open=lambda pid: pid))
    monkeypatch.setattr(sessions, "os", SimpleNamespace(close=Mock()))
    monkeypatch.setattr(sessions, "signals", SimpleNamespace(pidfd_send_signal=Mock()))
    monkeypatch.setattr(sessions, "time", SimpleNamespace(monotonic=iter([10, 14]).__next__))
    with pytest.raises(RuntimeError, match="freeze|termination"):
        sessions.terminate_tree(10, "123", "ftp", dict(ftp={"pid": 9}))
    sessions.signals.pidfd_send_signal.assert_called_with(10, 9)


@pytest.mark.parametrize("stage", ["open", "signal", "zombie", "reaped"])
def test_logout_racing_with_revocation(env, monkeypatch, stage):
    """Only a live, pinned session may be signalled during concurrent logout."""
    _, live, run = env
    pid = 42
    receipt = run / "sessions" / str(pid)
    receipt.write_text("123 alice key old")
    live["sshd"] = {"pid": 9}
    if stage == "zombie":
        proc = sessions.PROC / str(pid)
        proc.mkdir()
        (proc / "stat").write_text("42 (sshd-session) Z")
    closed = Mock()
    opener = Mock(return_value=4, side_effect=ProcessLookupError if stage == "open" else None)
    signal = Mock(side_effect=ProcessLookupError if stage == "signal" else None)
    monkeypatch.setattr(sessions, "signal", SimpleNamespace(SIGSTOP=19, SIGKILL=9))
    monkeypatch.setattr(sessions, "os", SimpleNamespace(close=closed))
    monkeypatch.setattr(sessions, "linux", SimpleNamespace(pidfd_open=opener))
    monkeypatch.setattr(sessions, "signals", SimpleNamespace(pidfd_send_signal=signal))
    monkeypatch.setattr(sessions, "process_matches", bool)
    monkeypatch.setattr(sessions, "process_info", lambda p: ("sshd-session", 0, 9))
    monkeypatch.setattr(sessions, "process_identity", Mock(side_effect=["123", "123", "123", None]))
    sessions.reconcile(live, set(), {KEY.uid})
    assert not receipt.exists()
    if stage == "open":
        signal.assert_not_called()
        closed.assert_not_called()
    else:
        closed.assert_called_once_with(4)
        assert signal.call_count == 2


def test_missing_receipt_with_unrelated_parent_is_not_authority(env, monkeypatch):
    (sessions.PROC / "net").mkdir()
    (sessions.PROC / "40").mkdir()
    info = {40: ("vsftpd", KEY.uid, 9), 9: ("python", 0, 1)}
    monkeypatch.setattr(sessions, "process_info", info.get)
    with pytest.raises(RuntimeError, match="process"):
        sessions.verify_inventory(set(), {KEY.uid})


def test_receipts_and_pinned_tree(env, monkeypatch):
    _, live, run = env
    live["sshd"] = {"pid": 9}
    records = run / "sessions"
    for filename in ("junk", "10", "20", "30"):
        (records / filename).write_text("123 alice key " + ("old" if filename == "10" else "key-a"))
    parents = {10: 9, 11: 10, 12: 11, 20: 9, 21: 20, 22: 21}
    sent = []
    closed = []
    owners = []
    gone = set()
    for pid in parents:
        proc = sessions.PROC / str(pid)
        task = proc / "task" / str(pid)
        task.mkdir(parents=True)
        (proc / "stat").write_text(f"{pid} (sshd-session) T")
        (task / "children").write_text(" ".join(str(p) for p, v in parents.items() if v == pid))

    def info(pid):
        if pid in gone or pid not in parents:
            return None
        return ("sshd-session", 0 if parents[pid] == 9 else KEY.uid, parents[pid])

    def send(fd, sig):
        if fd == 12 and not owners:
            raise PermissionError
        sent.append((fd, sig))
        if sig == 9:
            gone.add(fd)

    monkeypatch.setattr(sessions, "signal", SimpleNamespace(SIGSTOP=19, SIGKILL=9))
    monkeypatch.setattr(sessions, "process_info", info)
    monkeypatch.setattr(sessions, "process_identity", lambda p: "123" if info(p) else None)
    monkeypatch.setattr(sessions, "process_matches", bool)
    monkeypatch.setattr(sessions, "linux", SimpleNamespace(pidfd_open=lambda pid: pid))
    monkeypatch.setattr(
        sessions,
        "os",
        SimpleNamespace(close=closed.append, geteuid=lambda: 0, seteuid=owners.append),
    )
    monkeypatch.setattr(sessions, "signals", SimpleNamespace(pidfd_send_signal=send))
    sessions.reconcile(live, {KEY.credential}, {KEY.uid})
    assert sorted(p.name for p in records.iterdir()) == ["20"]
    assert owners == [KEY.uid, 0] and closed == [12, 11, 10]
    assert sent == [(10, 19), (11, 19), (12, 19), (12, 9), (11, 9), (10, 9)]
    sessions.terminate_tree(20, "obsolete", "key", live)
    with pytest.raises(RuntimeError, match="ancestry"):
        sessions.terminate_tree(20, "123", "key", dict(sshd={"pid": 8}))
    with pytest.raises(RuntimeError, match="listener"):
        sessions.terminate_tree(20, "123", "key", dict(sshd=None))
    assert gone == {10, 11, 12}


def test_managed_global_activation_and_withdrawal(env, monkeypatch, tmp_path, test_password_hash):
    cfg, live, run = env
    cfg.ftp.enable_for_all_users = True
    monkeypatch.setenv("SFTPWARDEN_FTP_MANAGED", "1")
    monkeypatch.setattr(gate, "verify_accounts", lambda grants: None)
    live["phase"] = "running"
    atomic_json(tmp_path / "lifecycle.json", live)
    gate.switch(live, [])
    users = ProviderUsers(
        schema_version=3,
        users=[
            SFTPUser(username="alice", password_scope="account", password_hash=test_password_hash)  # noqa: S106
        ],
    )
    state = core.RuntimeState(users={})
    plan = core.build_runtime_plan(cfg, users, state)
    assert gate.ftp_held(cfg)
    assert all(g.kind != "ftp" for g in gate.restrict(cfg, users, state, plan))
    with pytest.raises(RuntimeError, match="Incomplete"):
        gate.change_ftp(cfg, users, state, release=True)
    monkeypatch.setattr(
        core,
        "build_runtime_plan",
        lambda *_: SimpleNamespace(changed=False, resolved_users=plan.resolved_users),
    )
    assert gate.change_ftp(cfg, users, state, release=True) == ["alice"]
    assert not gate.ftp_held(cfg)
    assert [g.user for g in gate.read(run / "access")] == ["alice"]
    assert gate.change_ftp(cfg, users, state, release=False) == []
    assert gate.ftp_held(cfg)
    assert not gate.read(run / "access")
    save = gate.atomic_json

    def fail_release(path, content):
        if path.name == "ftp-release.json":
            raise OSError("state unavailable")
        save(path, content)

    with monkeypatch.context() as patch:
        patch.setattr(gate, "atomic_json", fail_release)
        with pytest.raises(OSError, match="state unavailable"):
            gate.change_ftp(cfg, users, state, release=True)
    assert gate.ftp_held(cfg) and not gate.read(run / "access")
    live["phase"] = "starting"
    atomic_json(tmp_path / "lifecycle.json", live)
    with pytest.raises(RuntimeError, match="supervisor"):
        gate.change_ftp(cfg, users, state, release=True)
