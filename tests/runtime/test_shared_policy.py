"""Shared state, planning and admission tests without system account changes."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest

from sftpwarden.config import default_project_config
from sftpwarden.config.access import SharedFolder
from sftpwarden.runtime import admission, core, folders, membership
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.utils.errors import ProviderError, RuntimeError


@pytest.fixture
def settings(tmp_path):
    cfg = default_project_config("shared")
    cfg.server.data_dir = str(tmp_path / "data")
    cfg.server.state_dir = str(tmp_path / "state")
    cfg.shared_folders = {
        "acme": SharedFolder(upload_dir="files/in"),
        "other": SharedFolder(upload_dir="files/in"),
    }
    return cfg


def inventory(*names):
    return ProviderUsers(
        schema_version=3, users=[SFTPUser(username=name, shared_folder="acme") for name in names]
    )


def retained():
    return core.RuntimeState(
        users={"alice": core.RuntimeUserState(12000, 12001, shared_folder="acme")},
        folders={
            "acme": folders.FolderState(
                relative_root=".shared/acme",
                upload_dir="files/in",
                gid=49000,
                owners=[12000],
                pending=False,
            )
        },
    )


def test_stable_mapping_and_multiple_folders(settings, tmp_path):
    state = retained()
    path = tmp_path / "state.json"
    state.save(path)
    assert core.RuntimeState.load(path) == state
    users = inventory("bob", "alice", "carol")
    users.users[-1].shared_folder = "other"
    plan = core.build_runtime_plan(settings, users, state)
    used = {settings.uid_gid.end}
    result = folders.reserve_folders(settings, state, plan.resolved_users, used)
    assert result["acme"].gid == 49000 and result["other"].gid == settings.uid_gid.end - 1
    assert result["other"].pending
    assert result["acme"].owners == [12000, plan.resolved_users[0].uid]
    assert state == retained()
    copy = core.copy_runtime_state(state)
    copy.folders["acme"].owners.clear()
    assert state == retained()
    path = Path(settings.server.data_dir) / ".shared" / "acme"
    path.mkdir(parents=True)
    core.validate_retained_data(settings, state)
    (path.parent / "unmanaged").mkdir()
    with pytest.raises(RuntimeError, match="Unknown"):
        core.validate_retained_data(settings, state)
    assert 49000 in core.used_identity_ids(users, state)
    for field in ("uid", "gid"):
        bad = inventory("dave")
        setattr(bad.users[0], field, 49000)
        with pytest.raises(RuntimeError, match="reserved by a shared"):
            core.build_runtime_plan(settings, bad, state)
    settings.uid_gid.end = settings.uid_gid.start + 1
    with pytest.raises(RuntimeError, match="No free"):
        folders.reserve_folders(
            settings, state, plan.resolved_users, {settings.uid_gid.start, settings.uid_gid.end}
        )
    settings.shared_folders["acme"].upload_dir = "other"
    with pytest.raises(RuntimeError, match="Cannot change"):
        folders.reserve_folders(settings, state, plan.resolved_users, set())


@pytest.mark.parametrize(
    "key,value",
    [
        ("gid", 12000),
        ("gid", 12001),
        ("owners", []),
        ("owners", [13333]),
        ("owners", [12000, 12000]),
        ("pending", True),
        ("relative_root", "/data/alice"),
        ("upload_dir", "a/../b"),
    ],
)
def test_inconsistent_identity_fails_before_reuse(tmp_path, key, value):
    path = tmp_path / "state.json"
    retained().save(path)
    data = json.loads(path.read_text())
    data["folders"]["acme"][key] = value
    path.write_text(json.dumps(data))
    with pytest.raises((RuntimeError, ValueError)):
        core.RuntimeState.load(path)


def test_tampered_bindings(tmp_path):
    path = tmp_path / "state.json"
    retained().save(path)
    data = json.loads(path.read_text())
    for change in ({"version": 2}, {"version": 4}, {"users": []}, {"pending": 1}):
        with pytest.raises(RuntimeError):
            folders.read_folders({**data, **change}, retained().users)
    bad = retained()
    bad.users["alice"].detached = True
    with pytest.raises(RuntimeError, match="detached"):
        folders.read_folders(data, bad.users)


@pytest.mark.parametrize("disable_missing", [True, False])
def test_dropped_binding_and_reenable(settings, disable_missing):
    state = retained()
    settings.sync.disable_missing_users = disable_missing
    assert core.build_runtime_plan(settings, inventory(), state).actions[0].action == "disable"
    missing = ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", ftp_enabled=True)])
    removed = core.build_runtime_plan(settings, missing, state).resolved_users[0].spec
    assert removed.detached and removed.disabled and removed.ftp_enabled
    assert folders.managed_home(settings, removed) == "/nonexistent"
    state.users["alice"] = core.RuntimeUserState(12000, 12001, True, detached=True)
    state.pending = True
    retry = core.build_runtime_plan(settings, inventory(), state)
    assert [(a.username, a.action) for a in retry.actions] == [("alice", "disable")]
    state.pending = False
    assert not core.build_runtime_plan(settings, inventory(), state).changed
    with pytest.raises(ProviderError, match="while disabled"):
        core.build_runtime_plan(settings, inventory("alice"), state)
    with pytest.raises(RuntimeError, match="schema v3"):
        core.build_runtime_plan(settings, ProviderUsers(), state)
    (Path(settings.server.data_dir) / "alice").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="absent"):
        core.validate_retained_data(settings, state)
    state.users["alice"] = core.RuntimeUserState(12000, 12001)
    with pytest.raises(RuntimeError, match="conversion"):
        core.build_runtime_plan(settings, inventory("alice"), state)


def test_binary_and_effective_command(settings, tmp_path, monkeypatch):
    binary = tmp_path / "sshd-session"
    monkeypatch.setattr(admission, "SESSION", binary)
    binary.write_bytes(b"synthetic qualified binary")
    binary.with_suffix(".version").write_text("10.3_p1-r2")
    binary.with_suffix(".sha256").write_text(hashlib.sha256(binary.read_bytes()).hexdigest())
    lines = [
        "allowgroups sftpwarden_users",
        "chrootdirectory %h",
        "permittty no",
        "allowagentforwarding no",
        "allowtcpforwarding no",
        "x11forwarding no",
    ]
    command = "forcecommand " + admission.SHARED_COMMAND
    calls = []

    def execute(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout="\n".join([*lines, command]))

    monkeypatch.setattr(admission.subprocess, "run", execute)
    admission.verify_session_binary()
    assert calls[-1][-1] == "openssh-server=10.3_p1-r2"
    binary.write_bytes(b"stock")
    with pytest.raises(RuntimeError, match="incompatible"):
        admission.verify_session_binary()
    admission.verify_command(binary, "alice", True, settings.server.group)
    with pytest.raises(RuntimeError, match="confinement"):
        admission.verify_command(binary, "alice", False, settings.server.group)
    command = "forcecommand internal-sftp -d /"
    admission.verify_command(binary, "carol", False, settings.server.group)
    settings.server.group = "*"
    with pytest.raises(RuntimeError, match="admission group"):
        core.render_sshd_config_text(settings)


def test_linux_process_identity_and_pid_reuse(monkeypatch):
    records = {
        2: ("sshd", 0, 1),
        3: ("sshd-session", 0, 2),
        4: ("sshd-session", 12000, 3),
        5: ("sleep", 12000, 3),
        6: ("vsftpd", 0, 1),
        7: ("vsftpd", 12000, 6),
        8: ("sshd-session", 12345, 3),
    }

    def read(path):
        pid = int(path.parent.name)
        if pid == 9:
            raise FileNotFoundError
        name, uid, parent = records[pid]
        return (
            f"Name:\t{name}\nUid:\t{uid} {uid}\nPPid:\t{parent}\nState:\t{'Z' if pid == 8 else 'S'}"
        )

    monkeypatch.setattr(admission.Path, "read_text", read)
    monkeypatch.setattr(admission, "process_matches", lambda listener: listener["start"] == "ok")
    monkeypatch.setattr(admission.os, "readlink", lambda _: "/usr/sbin/vsftpd")
    listener = {"pid": 2, "start": "ok"}
    assert admission.service_process(4, {12000}, listener)
    assert admission.service_process(7, {12000}, listener)
    for pid in (3, 5, 8, 9):
        assert not admission.service_process(pid, {12000}, listener)
    listener["start"] = "reused"
    with pytest.raises(RuntimeError, match="ancestry"):
        admission.service_process(4, {12000}, listener)


def test_signal_pinned_sessions_and_rescan(monkeypatch):
    monkeypatch.setattr(admission, "signal", SimpleNamespace(SIGKILL=9))
    active = {3, 4}
    closed = []
    monkeypatch.setattr(
        admission.Path, "iterdir", lambda _: map(Path, ["self", "3", "4", "5", "6"])
    )
    monkeypatch.setattr(admission, "service_process", lambda pid, *_: pid in active)

    def pin(pid):
        if pid == 6:
            raise ProcessLookupError
        return pid + 100

    def send(fd, sig):
        assert sig == 9
        active.remove(fd - 100)
        if fd == 104:
            raise ProcessLookupError

    monkeypatch.setattr(admission, "linux", SimpleNamespace(pidfd_open=pin))
    monkeypatch.setattr(admission, "signals", SimpleNamespace(pidfd_send_signal=send))
    monkeypatch.setattr(admission, "os", SimpleNamespace(close=closed.append))
    admission.terminate_sessions(set(), {})
    admission.terminate_sessions({12000}, {})
    assert not active and sorted(closed) == [103, 103, 104, 104, 105, 105]
    clock = iter([1, 9])
    monkeypatch.setattr(admission, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(RuntimeError, match="termination"):
        admission.terminate_sessions({12000}, {})


def test_checked_group_changes(settings, monkeypatch):
    state = retained()
    group = SimpleNamespace(gr_gid=49000, gr_name="swf.49000", gr_mem=["alice"])

    def lookup(name):
        if name != group.gr_name:
            raise KeyError
        return group

    monkeypatch.setattr(core, "grp", SimpleNamespace(getgrnam=lookup, getgrall=lambda: [group]))
    monkeypatch.setattr(core, "pwd", SimpleNamespace(getpwall=lambda: []))
    membership.check_groups(state.folders, state, set())
    assert membership.group_members("absent") == set()
    group.gr_mem.append("unknown")
    with pytest.raises(RuntimeError, match="Unmanaged"):
        membership.check_groups(state.folders, state, set())
    monkeypatch.setattr(core, "run_command", lambda args: None)
    with pytest.raises(RuntimeError, match="update failed"):
        membership.change_login_group(group.gr_name, {"unknown"}, grant=False)
    monkeypatch.setattr(
        core, "run_command", lambda args: setattr(group, "gr_mem", args[2].split(","))
    )
    membership.change_login_group(group.gr_name, {"unknown"}, grant=False)
    assert group.gr_mem == ["alice"]
    group.gr_name = "foreign"
    with pytest.raises(RuntimeError, match="Conflicting"):
        membership.check_groups(state.folders, state, set())


def test_implicit_primary_gid_cannot_reuse_another_account(settings):
    users = inventory("bob", "carol")
    users.users[0].uid = 13000
    users.users[1].gid = 13000
    with pytest.raises(RuntimeError, match="GID 13000"):
        core.build_runtime_plan(settings, users, retained())
    users.users[1].gid = None
    users.users[0].uid = 12001
    with pytest.raises(RuntimeError, match="GID 12001"):
        core.build_runtime_plan(settings, users, retained())


def test_removal_rejects_replaced_account_before_reservation(settings, monkeypatch):
    state = retained()
    users = inventory()
    plan = core.build_runtime_plan(settings, users, state)
    monkeypatch.setattr(core, "pwd", SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=0)))
    monkeypatch.setattr(core, "grp", SimpleNamespace())
    with pytest.raises(RuntimeError, match="matching managed"):
        membership.apply_membership(settings, users, state, plan)
    assert not core.state_path(settings).exists()


def test_new_members_cannot_legitimize_preexisting_files(settings, monkeypatch):
    state = retained()
    users = inventory("alice", "bob")
    plan = core.build_runtime_plan(settings, users, state)
    monkeypatch.setattr(membership, "check_groups", lambda *_: None)
    monkeypatch.setattr(membership, "admission_barrier", nullcontext)
    monkeypatch.setattr(core, "ensure_group", lambda *_: None)
    monkeypatch.setattr(membership, "change_login_group", lambda *a, **k: None)
    monkeypatch.setattr(membership, "verify_session_binary", lambda: None)

    def inspect_tree(root, mapping, *, inspect):
        assert inspect and mapping["acme"].owners == [12000]
        raise RuntimeError("Unknown owner")

    monkeypatch.setattr(membership, "prepare_shared", inspect_tree)
    with pytest.raises(RuntimeError, match="Unknown owner"):
        membership.apply_membership(settings, users, state, plan)
    assert not core.state_path(settings).exists()


def test_failed_apply_retries_without_implicit_grant(settings, monkeypatch):
    path = core.state_path(settings)
    actions = []
    users = inventory("alice", "bob")
    existing = {}
    groups = {}

    def new_accounts(config, items, stage_only):
        assert stage_only and core.RuntimeState.load(path).pending
        for item in items:
            existing[item.spec.username] = SimpleNamespace(
                pw_uid=item.uid, pw_gid=item.gid, pw_dir=folders.managed_home(config, item.spec)
            )

    def command(args):
        if args[0] == "groupmod":
            groups[args[-1]] = set(filter(None, args[2].split(",")))
        else:
            assert args[0] == "usermod"
            for names in groups.values():
                names.discard(args[-1])
            group = args[args.index("-G") + 1]
            if group:
                groups.setdefault(group, set()).add(args[-1])
            if "-d" in args:
                existing[args[-1]].pw_dir = args[args.index("-d") + 1]

    def lookup(name):
        if name not in groups:
            raise KeyError
        return SimpleNamespace(
            gr_name=name,
            gr_mem=list(groups[name]),
            gr_gid=60000 if name.startswith("swf.") else 1000,
        )

    monkeypatch.setattr(
        core, "grp", SimpleNamespace(getgrnam=lookup, getgrall=lambda: list(map(lookup, groups)))
    )
    monkeypatch.setattr(
        core,
        "pwd",
        SimpleNamespace(getpwall=lambda: list(existing.values()), getpwnam=existing.__getitem__),
    )
    monkeypatch.setattr(core, "validate_system_accounts", lambda *_: None)
    monkeypatch.setattr(
        core, "load_runtime_inputs", lambda _: (settings, users, core.RuntimeState.load(path))
    )
    monkeypatch.setattr(core, "ensure_group", lambda name, *_: groups.setdefault(name, set()))
    monkeypatch.setattr(core, "user_exists", existing.__contains__)
    monkeypatch.setattr(core, "run_command", command)
    monkeypatch.setattr(core, "create_locked_accounts", new_accounts)
    monkeypatch.setattr(
        core, "write_authorized_keys", lambda _, item: actions.append(item.spec.username)
    )
    monkeypatch.setattr(membership, "admission_barrier", nullcontext)
    monkeypatch.setattr(membership, "verify_session_binary", lambda: None)
    monkeypatch.setattr(membership, "prepare_shared", lambda *a, **k: None)
    monkeypatch.setattr(membership, "run_checked", lambda *a, **k: None)
    terminated = []
    monkeypatch.setattr(membership, "terminate_sessions", lambda ids, _: terminated.append(ids))

    def reject(*args):
        raise RuntimeError("staged mismatch")

    monkeypatch.setattr(membership, "verify_command", reject)
    with pytest.raises(RuntimeError, match="staged"):
        core._apply_once("config", force=False)
    state = core.RuntimeState.load(path)
    assert state.pending and state.fingerprint is None and not groups[settings.server.group]
    monkeypatch.setattr(membership, "verify_command", lambda *args: None)
    core._apply_once("config", force=False)
    state = core.RuntimeState.load(path)
    assert not state.pending and groups[settings.server.group] == {"alice", "bob"}
    assert groups["swf.60000"] == {"alice", "bob"}
    users.users.clear()
    core._apply_once("config", force=False)
    removed = core.RuntimeState.load(path)
    assert not groups[settings.server.group] and not groups["swf.60000"]
    assert all(u.detached and u.disabled for u in removed.users.values())
    assert set(removed.folders["acme"].owners) == terminated[-1]
    assert actions == ["alice", "bob"] * 2 + actions[-2:] and set(actions[-2:]) == {"alice", "bob"}


def test_reused_id_rejects_stale_bindings_and_retains_history(settings):
    state = retained()
    state.users["alice"] = core.RuntimeUserState(12000, 12001, disabled=True, detached=True)
    desired = inventory("alice")
    original = settings.shared_folders.pop("acme")
    with pytest.raises(RuntimeError, match="Retire"):
        folders.resolve_history(settings, desired, state)
    settings.shared_folders["acme"] = original
    state.folders["acme"].status = "retired"
    with pytest.raises(RuntimeError, match="Retired"):
        folders.resolve_history(settings, desired, state)
    state.folders["acme"].status = "destroyed"
    with pytest.raises(RuntimeError, match="Destroyed"):
        folders.resolve_history(settings, desired, state)
    original.generation = "a" * 32
    with pytest.raises(ProviderError, match="stale"):
        folders.resolve_history(settings, desired, state)
    desired.users[0].shared_folder = original.reference("acme")
    desired.users[0].disabled = True
    plan = core.build_runtime_plan(settings, desired, state)
    fresh = folders.reserve_folders(settings, state, plan.resolved_users, set())["acme"]
    assert fresh.previous == ["acme"] and fresh.gid != 49000
    assert fresh.generation == original.generation


def test_recovery_reconstructs_inheritance_only_for_known_owners():
    from sftpwarden.runtime.recovery import shared_metadata

    state = retained()
    upload = "data/.shared/acme/files/in"
    assert shared_metadata(upload, 0, 49000, 0o770, True, state) == 0o2770
    assert shared_metadata(upload + "/doc", 12000, 49000, 0o660, False, state) == 0o660
    for name, uid, gid, mode, is_dir in (
        (upload + "/doc", 13000, 49000, 0o660, False),
        (upload, 0, 49000, 0o2770, True),
        ("data/.shared/acme/other", 0, 0, 0o755, True),
        ("data/.shared/unmapped", 0, 0, 0o755, True),
    ):
        with pytest.raises(RuntimeError):
            shared_metadata(name, uid, gid, mode, is_dir, state)


def test_dropped_kill_capability_preserves_root_and_checks_owner(monkeypatch):
    monkeypatch.setattr(admission, "signal", SimpleNamespace(SIGKILL=9))
    active = {3}
    ids = [0]
    monkeypatch.setattr(admission.Path, "iterdir", lambda _: iter([Path("3")]))
    monkeypatch.setattr(admission, "service_process", lambda pid, *a: pid in active)
    monkeypatch.setattr(admission, "linux", SimpleNamespace(pidfd_open=lambda pid: 105))
    monkeypatch.setattr(
        admission,
        "os",
        SimpleNamespace(close=lambda fd: None, geteuid=lambda: ids[-1], seteuid=ids.append),
    )

    def signal(fd, sig):
        assert sig == 9
        if not ids[-1]:
            raise PermissionError
        assert fd == 105 and ids[-1] == 12000
        active.clear()

    monkeypatch.setattr(admission, "signals", SimpleNamespace(pidfd_send_signal=signal))
    monkeypatch.setattr(admission, "process_info", lambda pid: ("sshd-session", 12000, 1))
    with pytest.raises(RuntimeError, match="owner changed"):
        admission.terminate_sessions({13000}, {})
    admission.terminate_sessions({12000}, {})
    assert ids == [0, 12000, 0] and not active


@pytest.mark.parametrize("failure", ["verification", "publication", None])
def test_bulk_admission_releases_barrier_without_partial_grants(settings, monkeypatch, failure):
    users = inventory(*(f"user{n}" for n in range(65))).users
    changed = [core.ResolvedUser(user, 12000 + n, 12000 + n) for n, user in enumerate(users)]
    enabled = {user.username for user in users}
    visible = set()
    checked = []
    releases = []
    yields = []

    def wait(seconds):
        assert seconds > admission.ADMISSION_RETRY_SECONDS
        assert not visible and releases[-1] == (len(checked), set())
        yields.append(len(checked))

    @contextmanager
    def barrier():
        try:
            yield
        finally:
            releases.append((len(checked), visible.copy()))

    def change(group, names, *, grant):
        assert group == settings.server.group
        if grant:
            visible.update(names)
            if failure == "publication" and names == enabled:
                raise RuntimeError("publication")
        else:
            visible.difference_update(names)

    def verify(path, name, shared, group):
        assert shared and name in visible
        checked.append(name)
        if failure == "verification" and len(checked) == len(users):
            raise RuntimeError("verification")

    monkeypatch.setattr(membership, "admission_barrier", barrier)
    monkeypatch.setattr(membership, "sleep", wait)
    monkeypatch.setattr(membership, "change_login_group", change)
    monkeypatch.setattr(membership, "verify_command", verify)
    monkeypatch.setattr(membership, "run_checked", lambda *a, **kw: None)
    monkeypatch.setattr(core, "account_password", lambda *a: "!")
    with pytest.raises(RuntimeError, match=failure) if failure else nullcontext():
        membership.publish(settings, changed)
    assert sorted(checked) == sorted(enabled)
    assert [n for n, _ in releases[:3]] == [32, 64, 65]
    assert yields == [32, 64]
    assert not any(names for _, names in releases[:-1])
    assert visible == (set() if failure else enabled)


def test_parallel_checks_finish_before_failed_batch_is_withdrawn(settings, monkeypatch):
    names = {"alice", "bob", "carol", "dave"}
    users = inventory(*sorted(names)).users
    changed = [core.ResolvedUser(user, 12000 + n, 12000 + n) for n, user in enumerate(users)]
    visible = set()
    finished = set()
    ready = Barrier(len(names), timeout=3)
    lock = Lock()

    def verify(path, name, shared, group):
        ready.wait()
        with lock:
            assert name in visible
            finished.add(name)
        if name == "alice":
            raise RuntimeError("mismatch")

    def change(group, names, *, grant):
        if grant:
            visible.update(names)
        else:
            assert finished == names
            visible.difference_update(names)

    monkeypatch.setattr(membership, "admission_barrier", nullcontext)
    monkeypatch.setattr(membership, "change_login_group", change)
    monkeypatch.setattr(membership, "verify_command", verify)
    monkeypatch.setattr(membership, "run_checked", lambda *a, **kw: None)
    monkeypatch.setattr(core, "account_password", lambda *a: "!")
    with pytest.raises(RuntimeError, match="mismatch"):
        membership.publish(settings, changed)
    assert not visible


def test_staged_groups_read_once_after_updates_and_reject_foreign_member(settings, monkeypatch):
    users = inventory("alice", "bob").users
    for user in users:
        user.shared_folder = None
    changed = {
        user.username: core.ResolvedUser(user, 12000 + n, 12000 + n) for n, user in enumerate(users)
    }
    events = []

    def read_groups():
        events.append("groups")
        return [SimpleNamespace(gr_name="foreign", gr_mem=["bob"])]

    def account(name):
        item = changed[name]
        return SimpleNamespace(
            pw_dir=membership.managed_home(settings, item.spec), pw_uid=item.uid, pw_gid=item.gid
        )

    monkeypatch.setattr(core, "grp", SimpleNamespace(getgrall=read_groups))
    monkeypatch.setattr(core, "pwd", SimpleNamespace(getpwnam=account))
    monkeypatch.setattr(core, "run_command", lambda args: events.append(args[-1]))
    monkeypatch.setattr(core, "write_authorized_keys", lambda *_: events.append("keys"))
    with pytest.raises(RuntimeError, match="isolation"):
        membership.stage_accounts(settings, changed, {}, {"bob"})
    assert events == ["alice", "groups"]


def test_key_write_failure_joins_all_writers_before_return(settings, monkeypatch):
    users = inventory("alice", "bob", "carol", "dave").users
    target = {}
    accounts = {}
    for uid, user in enumerate(users, start=12000):
        user.shared_folder = None
        target[user.username] = core.ResolvedUser(user, uid, uid)
        accounts[user.username] = SimpleNamespace(
            pw_dir=membership.managed_home(settings, user), pw_uid=uid, pw_gid=uid
        )
    ready = Barrier(len(users), timeout=3)
    finished = set()
    lock = Lock()

    def install(config, item):
        ready.wait()
        with lock:
            finished.add(item.spec.username)
        if item.spec.username == "alice":
            raise OSError("fsync failed")

    monkeypatch.setattr(core, "grp", SimpleNamespace(getgrall=lambda: []))
    monkeypatch.setattr(core, "pwd", SimpleNamespace(getpwnam=accounts.__getitem__))
    monkeypatch.setattr(core, "write_authorized_keys", install)
    with pytest.raises(OSError, match="fsync failed"):
        membership.stage_accounts(settings, target, {}, set(target))
    assert finished == set(target)
