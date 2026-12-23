"""Crash recovery using real provider CAS and on-disk maintenance checkpoints."""

import io
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from sftpwarden.config import load_config, write_config
from sftpwarden.config.access import SharedFolder
from sftpwarden.providers import provider_from_config
from sftpwarden.runtime import core
from sftpwarden.runtime import folder_operation as op
from sftpwarden.runtime import folder_review as review
from sftpwarden.runtime.folder_delivery import OPERATION
from sftpwarden.services import folder_target, folders
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import folder_id
from sftpwarden.utils.errors import RuntimeError

CONVERT = dict(action="convert", username="alice", folder_id="team")


class LostConnection(BaseException):
    """Simulate a killed caller without invoking ordinary exception recovery."""


@pytest.fixture
def project(local_project_factory, monkeypatch):
    if not hasattr(os, "statvfs"):
        # Model the Linux deployment and its administrator workspace in this
        # transport simulation. Capacity failure is covered separately.
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda path: SimpleNamespace(
                f_frsize=4096, f_files=100000, f_bavail=100000, f_favail=100000
            ),
            raising=False,
        )
    root, entry = local_project_factory()
    cfg = load_config(entry.config)
    cfg.shared_folders["team"] = SharedFolder(upload_dir="upload")
    cfg.server.state_dir = str(root / "state")
    cfg.server.data_dir = str(root / "data")
    cfg.server.host_keys_dir = str(root / "host_keys")
    cfg.sync.disable_missing_users = False
    write_config(entry.config, cfg)
    provider = provider_from_config(root, cfg)
    provider.write(
        ProviderUsers(schema_version=3, users=[SFTPUser(username="alice", disabled=True)])
    )
    state_path = core.state_path(cfg)
    for name in ("state", "data/alice", "host_keys"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "state/lifecycle.json").write_text('{"generation":"one"}')
    core.RuntimeState({}).save(state_path)

    def inputs(path):
        return cfg, provider.read(), core.RuntimeState.load(state_path)

    def reconcile(path, force=False):
        config, users, state = inputs(path)
        plan = core.build_runtime_plan(config, users, state, force=force)
        for member in plan.resolved_users:
            user = member.spec
            state.users[user.username] = core.RuntimeUserState(
                member.uid,
                member.gid,
                user.disabled,
                core.applied_user_fingerprint(member),
                folder_id(config, user.shared_folder) if user.shared_folder else None,
                user.detached,
            )
        for folder in state.folders.values():
            folder.pending = False
        state.pending = False
        state.fingerprint = plan.fingerprint
        state.save(state_path)

    reconcile("")
    identity = inputs("")[2].users["alice"]
    attrs = dict(uid=0, gid=0, mode=0o755, directory=True, device=1, inode=1, size=0, sha256="")
    upload = dict(attrs, uid=identity.uid, gid=identity.gid, inode=2)
    trees = {"alice": {"": attrs, "upload": upload}}

    def inventory(root, name, **kwargs):
        return trees.get(name, {})

    def move(root, src, dest, before):
        if src in trees:
            (root / src).rmdir()
            trees[dest] = trees.pop(src)

    def reconcile_tree(root, src, before, after, **kwargs):
        if after:
            trees[src] = after
        else:
            for path in sorted(trees[src], key=op.deletion_order):
                kwargs["record"](path, False)
                del trees[src][path]
                kwargs["record"](path, True)
            trees.pop(src)
            if (root / src).exists():
                (root / src).rmdir()

    monkeypatch.setattr(core, "load_runtime_inputs", inputs)
    monkeypatch.setattr(core, "_apply_once", reconcile)
    monkeypatch.setattr(core, "user_exists", lambda name: True)
    commands = []
    monkeypatch.setattr(core, "run_command", commands.append)
    monkeypatch.setattr(
        core, "write_authorized_keys", lambda c, r: commands.append(r.spec.disabled)
    )
    monkeypatch.setattr(op, "load_runtime_config", lambda path: cfg)
    monkeypatch.setattr(op, "runtime_lock", lambda directory: nullcontext())
    monkeypatch.setattr(op, "admission_barrier", nullcontext)
    monkeypatch.setattr(op, "change_login_group", lambda *a, **kw: None)
    monkeypatch.setattr(op, "terminate_sessions", lambda *a: None)
    monkeypatch.setattr(op, "probe_runtime", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(op, "move_root", move)
    monkeypatch.setattr(op, "reconcile_tree", reconcile_tree)
    monkeypatch.setattr(op, "capture", lambda *a, **kw: None)
    monkeypatch.setattr(review, "verify_session_binary", lambda: None)
    monkeypatch.setattr(review, "check_groups", lambda *a: None)
    monkeypatch.setattr(review, "host_identity", lambda keys: "host")
    cfg_copy = cfg.model_copy(deep=True)
    cfg_copy.provider.path = str(root / "users.yaml")

    def scope(config, *args):
        return review.capture_scope(cfg_copy, *args)

    for module in (op, review):
        monkeypatch.setattr(module, "inventory", inventory)
        monkeypatch.setattr(module, "sessions", lambda *a: [])
        monkeypatch.setattr(module, "group_members", lambda name: set())
        monkeypatch.setattr(module, "require_idle", lambda *a: None)
    monkeypatch.setattr(op, "capture_scope", scope)
    original = review.capture_scope
    monkeypatch.setattr(review, "capture_scope", lambda c, *a: original(cfg_copy, *a))

    def call(command, content, output=None):
        response = op.dispatch(json.loads(content))
        if output:
            output.write(b"verified")
        return json.dumps(response).encode()

    monkeypatch.setattr(folder_target, "private_run", call)
    monkeypatch.setattr(folders, "verify_conversion_archive", lambda path, p: path.read_text())
    return SimpleNamespace(
        service=folders.FolderService(entry),
        backup=root / "safe.tar.gz",
        config=cfg,
        provider=provider,
        trees=trees,
        state=state_path,
        commands=commands,
        entry=entry,
        inputs=inputs,
        root=root,
    )


def execute(project, request=CONVERT):
    backup = project.backup if request["action"] == "convert" else None
    plan = project.service.preview(request, backup)
    return project.service.apply(
        request, plan["revision"], backup=backup, confirm_id=request.get("folder_id", "")
    )


@pytest.mark.parametrize(
    "phase",
    [
        "prepared",
        "fencing",
        "fenced",
        "captured",
        "protected",
        "moving",
        "publishing",
        "verifying",
        "admitting",
    ],
)
def test_resume_conversion(project, monkeypatch, phase):
    service = project.service
    original = op.Maintenance.save

    def crash(self, current):
        original(self, current)
        if current == phase:
            raise LostConnection

    with monkeypatch.context() as patch:
        patch.setattr(op.Maintenance, "save", crash)
        with pytest.raises(LostConnection):
            execute(project)
    pending = service.status("team")
    assert pending["pending"] and pending["operation"]["phase"] == phase
    token = pending["operation"]["operation_id"]
    with pytest.raises(RuntimeError, match="Obsolete"):
        service.resume("team", "obsolete")
    with pytest.raises(RuntimeError, match="pending"):
        service.preview(CONVERT, project.backup)
    if phase == "captured":
        # A killed receiver may have lost the temporary copy before publication.
        assert service.resume("team", token, cancel=True)["outcome"] == "cancelled"
        result = execute(project)
    else:
        result = service.resume("team", token, backup=project.backup)
    assert result["outcome"] == "complete"
    assert service.resume("team", result["operation_id"])["outcome"] == "complete"
    assert service.status("team")["folders"][0]["members"] == ["alice"]
    assert project.provider.read().users[0].shared_folder == "team"
    assert project.trees[".shared/team"]["upload"]["mode"] == 0o2770
    assert project.backup.read_bytes() == b"verified"


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("delete", [False, True])
def test_explicit_revocation(project, missing, delete):
    project.config.sync.disable_missing_users = missing
    write_config(project.entry.config, project.config)
    project.service = folders.FolderService(project.entry)
    project.service.remove_account("alice", delete_files=delete)
    assert project.commands == [True, ["usermod", "-p", "!", "-G", "", "alice"]]
    assert not project.provider.read().users
    assert ("alice" in project.trees) != delete
    assert project.inputs("")[2].users["alice"].disabled


def test_retire_replay_partial_deletion_and_generation(project, monkeypatch):
    service = project.service
    execute(project)
    retire = dict(action="retire", folder_id="team")
    with pytest.raises(RuntimeError, match="members"):
        service.preview(retire)
    with pytest.raises(RuntimeError, match="private"):
        service.remove_account("alice", delete_files=True)
    execute(project, dict(CONVERT, action="detach"))
    execute(project, dict(CONVERT, action="attach"))
    execute(project, dict(CONVERT, action="detach"))
    execute(project, dict(action="private", username="alice", upload="inbox"))
    user = project.provider.read().users[0]
    assert user.disabled and not user.detached and user.upload_dir == "inbox"
    assert execute(project, retire)["requires_deploy"]
    destroy = dict(action="destroy", folder_id="team")
    with pytest.raises(RuntimeError, match="Deploy retirement"):
        service.preview(destroy)
    del project.config.shared_folders["team"]
    core._apply_once("", force=True)
    project.service = service = folders.FolderService(project.entry)
    with pytest.raises(RuntimeError, match="reserved"):
        service.create("team", "upload", dry_run=False)
    plan = service.preview(destroy)
    with pytest.raises(RuntimeError, match="exact retired"):
        service.apply(destroy, plan["revision"])
    atomic = op.atomic_json

    def interrupt(path, data):
        atomic(path, data)
        if path.name == "folder-progress.json" and data["count"] == 1:
            raise LostConnection

    with monkeypatch.context() as patch:
        patch.setattr(op, "atomic_json", interrupt)
        with pytest.raises(LostConnection):
            execute(project, destroy)
    status = service.status()["operation"]
    assert status["phase"] == "deleting"
    with pytest.raises(RuntimeError, match="phase"):
        service.resume("team", status["operation_id"], cancel=True)
    service.resume("team", status["operation_id"])
    assert service.status()["folders"][0]["status"] == "destroyed"
    service.create("team", "upload", dry_run=False)
    replacement = load_config(project.entry.config)
    assert replacement.shared_folders["team"].reference("team").startswith("@")
    assert not project.trees


def test_approval_and_capacity_drift(project, monkeypatch):
    service = project.service
    review_plan = service.preview(CONVERT, project.backup)
    with pytest.raises(RuntimeError, match="Stale"):
        service.apply(CONVERT, review_plan["revision"], backup=project.root / "other")
    with pytest.raises(RuntimeError, match="outside"):
        service.preview(CONVERT, project.root / "data/fail")
    with pytest.raises(RuntimeError, match="backup"):
        service.preview(CONVERT)
    project.backup.touch()
    with pytest.raises(RuntimeError, match="unused"):
        service.preview(CONVERT, project.backup)
    project.backup.unlink()

    def fail(*a, **kw):
        raise RuntimeError("no space")

    for module, key in [
        (op, "capture_scope"),
        (op, "capture"),
        (folders, "verify_conversion_archive"),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(module, key, fail)
            with pytest.raises(RuntimeError, match="space"):
                execute(project)
            assert service.status()["operation"]["outcome"] == "cancelled"
            assert not project.backup.exists()
            assert "alice" in project.trees
    assert execute(project)["outcome"] == "complete"


def test_reject_concurrent_changes(project, monkeypatch):
    service = project.service
    plan = service.preview(CONVERT, project.backup)
    token = service.target.request(
        "begin",
        **CONVERT,
        revision=plan["revision"],
        review_scope=service.review_scope(project.backup),
    )["operation_id"]
    with pytest.raises(RuntimeError, match="original"):
        service.resume("team", token, backup=project.root / "other")
    with pytest.raises(RuntimeError, match="already held"):
        service.target.request("begin", **CONVERT)
    with pytest.raises(RuntimeError, match="Operation"):
        service.target.request("resume", operation_id="unknown")
    original = project.provider.read()
    project.provider.write(ProviderUsers(schema_version=3, users=[]))
    with pytest.raises(RuntimeError, match="Unexpected provider"):
        service.resume("team", token, cancel=True)
    assert service.status()["pending"]
    project.provider.write(original)
    service.resume("team", token, cancel=True)
    journal = project.state.parent / OPERATION
    journal.write_text("{}")
    with pytest.raises(RuntimeError, match="journal"):
        service.status()


def test_publication_inside_runtime_and_failed_resume(project, monkeypatch):
    service = project.service
    target = service.target
    monkeypatch.setattr(op, "provider_for_config", lambda *a: project.provider)
    with pytest.raises(RuntimeError, match="Stale"):
        target.request("begin", **CONVERT, revision="stale")
    with pytest.raises(RuntimeError, match="Deploy"):
        target.request("preview", **CONVERT, deployment="different")
    with pytest.raises(RuntimeError, match="No matching"):
        target.request("resume", operation_id="unknown")
    with pytest.raises(RuntimeError, match="Unknown"):
        service.status("absent")
    for action in ("convert", "detach", "private"):
        request = dict(CONVERT, action=action)
        if action == "private":
            request["folder_id"] = ""
        result = target.request("preview", **request)
        token = target.request("begin", **request, revision=result["revision"])["operation_id"]

        def run(method, token=token, **kw):
            return target.request(method, operation_id=token, **kw)

        with pytest.raises(RuntimeError, match="Unreviewed"):
            run("publish")
        with pytest.raises(RuntimeError, match="Waiting"):
            run("finish")
        if action == "convert":
            with pytest.raises(RuntimeError, match="Capture"):
                run("stage")
            run("capture", output=io.BytesIO())
            with pytest.raises(RuntimeError, match="fenced"):
                run("capture")
            with pytest.raises(RuntimeError, match="Verify"):
                run("stage")
            saved = project.state.read_bytes()
            state = project.inputs("")[2]
            state.fingerprint = "other"
            state.save(project.state)
            with pytest.raises(RuntimeError, match="identities changed"):
                run("stage", backup_digest="verified")
            project.state.write_bytes(saved)
        run("stage", backup_digest="verified")
        run("publish")
        run("publish")
        if action == "convert":
            document = project.trees[".shared/team"]["upload"]
            document["mode"] = 0o700
            with pytest.raises(RuntimeError, match="Converted data"):
                run("finish")
            document["mode"] = 0o2770
            with monkeypatch.context() as patch:
                patch.setattr(op, "probe_runtime", lambda *a, **kw: (False, "down"))
                with pytest.raises(RuntimeError, match="unavailable"):
                    run("finish")
            assert service.status()["pending"]
        assert run("finish")["outcome"] == "complete"
        assert run("finish")["operation_id"] == token
    assert project.provider.read().users[0].upload_dir == "upload"


def test_reject_unsafe_request_and_recovery_material(project, monkeypatch):
    config, users, state = project.inputs("")
    for action in ("attach", "detach", "private", "invalid"):
        with pytest.raises(RuntimeError):
            review.change(users, action, "alice", "team", "upload")
    with pytest.raises(RuntimeError, match="matching"):
        review.change(users, "convert", "alice", "team", "other")

    def check(message, request=CONVERT):
        with pytest.raises(RuntimeError, match=message):
            review.preview(config, users, state, request)

    state.pending = True
    check("pending")
    state.pending = False
    users.schema_version = 2
    check("v3")
    users.schema_version = 3
    with monkeypatch.context() as patch:
        patch.setattr(config.provider, "query", "custom")
        check("read-only")
    check("matching shared", dict(CONVERT, folder_id="missing"))
    check("active or retired", dict(action="retire", folder_id="team"))
    for name in ("upload", ""):
        item = project.trees["alice"][name]
        previous = item["mode"]
        item["mode"] = 0o4755
        check("private mode")
        item["mode"] = previous
    wal = project.root / "users.yaml-wal"
    wal.touch()
    check("Checkpoint")
    wal.unlink()
    unsafe = project.state.parent / "unsafe"
    unsafe.symlink_to(project.state)
    check("Unsafe")
    unsafe.unlink()
    state.fingerprint = "unapplied"
    check("Refresh")


def test_nested_hold_and_changes_during_capture(project, monkeypatch):
    service = project.service

    def capture(*args, **kwargs):
        config, users, state = project.inputs("")
        runtime = op.Maintenance("", config, users, state)
        assert runtime.op["backup_hold"]["owner"] == "backup"
        with pytest.raises(RuntimeError, match="nested"):
            runtime.admit("cancelled")
        project.trees["alice"]["upload"]["mode"] = 0o700

    monkeypatch.setattr(op, "capture", capture)
    with pytest.raises(RuntimeError, match="Source changed"):
        execute(project)
    assert service.status()["operation"]["outcome"] == "cancelled"
    assert not project.backup.exists()


def test_rpc_errors_are_redacted(monkeypatch, capsys):
    import sys

    for data, code in (("bad-secret", 1), ('{"method":"status"}', 0), ('{"method":"resume"}', 1)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(data))

        def dispatch(request):
            if request["method"] == "resume":
                raise RuntimeError("Unknown ID")
            return dict(pending=False)

        monkeypatch.setattr(op, "dispatch", dispatch)
        assert op.main() == code
        outputs = capsys.readouterr()
        assert "bad-secret" not in outputs.err
        if not code:
            assert json.loads(outputs.out) == dict(pending=False)


def test_retained_private_account_reopens_only_after_verified_resume(project, monkeypatch):
    cfg, users, state = project.inputs("")
    state.users["retained"] = core.RuntimeUserState(24000, 24000)
    state.save(project.state)
    grants = []
    monkeypatch.setattr(
        review, "group_members", lambda name: {"retained"} if name == cfg.server.group else set()
    )
    monkeypatch.setattr(
        op, "change_login_group", lambda group, names, grant: grants.append((names, grant))
    )
    monkeypatch.setattr(core, "validate_system_accounts", lambda users, state: None)
    execute(project)
    assert grants[-1] == ({"retained"}, True)


def test_drift_between_approval_and_fence(project, monkeypatch):
    def change_file(*a):
        project.trees["alice"]["upload"]["mode"] = 0o700

    monkeypatch.setattr(op, "terminate_sessions", change_file)
    monkeypatch.setattr(
        op, "inventory", lambda root, name: json.loads(json.dumps(project.trees[name]))
    )
    monkeypatch.setattr(review, "inventory", op.inventory)
    with pytest.raises(RuntimeError, match="changed while fencing"):
        execute(project)
    assert project.service.status()["operation"]["outcome"] == "cancelled"
    assert not project.backup.exists()


def test_restart_refuses_refresh_and_restores_pending_hold(project, monkeypatch):
    monkeypatch.setattr(core, "load_config", lambda path: project.config)
    monkeypatch.setattr(core, "runtime_lock", lambda directory: nullcontext())
    plan = project.service.preview(CONVERT, project.backup)
    hold = project.service.target.request(
        "begin",
        **CONVERT,
        revision=plan["revision"],
        review_scope=project.service.review_scope(project.backup),
    )
    with pytest.raises(RuntimeError, match="maintenance is pending"):
        core.apply_once("")
    assert "hold restored" in core.apply_once("", force=True)
    journal = op.record(project.state.parent)
    assert journal["restarted"] and journal["operation_id"] == hold["operation_id"]
    assert (
        project.service.resume("team", hold["operation_id"], cancel=True)["outcome"] == "cancelled"
    )
