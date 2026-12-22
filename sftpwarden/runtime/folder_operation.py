"""One recoverable maintenance transaction per deployed project."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sftpwarden.config import SFTPWardenConfig, runtime_config_fingerprints
from sftpwarden.providers import provider_for_config
from sftpwarden.runtime import core
from sftpwarden.runtime.admission import admission_barrier, terminate_sessions
from sftpwarden.runtime.backup import capture
from sftpwarden.runtime.configuration import APPLIED_CONFIG_PATH, load_runtime_config
from sftpwarden.runtime.folder_delivery import OPERATION, digest, remember, revision
from sftpwarden.runtime.folder_review import (
    RECEIPT,
    capture_scope,
    change,
    preview,
    require_idle,
    sessions,
)
from sftpwarden.runtime.folder_tree import deletion_order, inventory, move_root, reconcile_tree
from sftpwarden.runtime.folders import FolderState
from sftpwarden.runtime.lifecycle import atomic_json, read_json, runtime_lock
from sftpwarden.runtime.membership import change_login_group, group_members
from sftpwarden.runtime.probes import probe_runtime
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.service import find_user
from sftpwarden.utils.constants import CONTAINER_CONFIG_PATH
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import reject_symlink, sync_directory

Record = dict[str, Any]


def record(directory: Path) -> Record:
    """Read an existing hold, refusing damaged or replaced journals."""
    path = directory / OPERATION
    reject_symlink(path)
    if not path.exists():
        return {}
    data = read_json(path)
    if not data.get("operation_id") or not data.get("plan") or not data.get("phase"):
        raise RuntimeError("Invalid maintenance journal. Keep access closed.")
    return data


def fence(config: SFTPWardenConfig, op: Record) -> None:
    """Remove login rights under the channel barrier and stop verified sessions."""
    plan = op["plan"]
    with admission_barrier():
        current = group_members(config.server.group)
        names = (
            current
            if plan["action"] == "convert"
            else {plan["username"]}
            if plan["username"]
            else set()
        )
        change_login_group(config.server.group, names, grant=False)
        directory = Path(config.server.state_dir)
        from sftpwarden.runtime import gate

        gate.fence(read_json(directory / "lifecycle.json"), names, op)
        terminate_sessions(
            set(plan["uids"]), read_json(directory / "lifecycle.json").get("sshd", {})
        )
        if sessions(directory, set(plan["uids"])):
            raise RuntimeError("Some affected sessions are still running.")


def status(op: Record) -> Record:
    """Return only operator-visible receipt fields."""
    return {
        k: op[k]
        for k in (
            "operation_id",
            "phase",
            "folder_id",
            "action",
            "revision",
            "scope",
            "owner",
            "protocol",
            "sessions",
            "outcome",
            "backup_digest",
            "prior_running",
        )
        if k in op
    }


class Maintenance:
    """Runtime lock is acquired by the caller before each durable transition."""

    def __init__(
        self, path: str, config: SFTPWardenConfig, users: ProviderUsers, state: core.RuntimeState
    ):
        self.path = path
        self.config = config
        self.users = users
        self.state = state
        self.directory = Path(config.server.state_dir)
        self.root = Path(config.server.data_dir)
        self.op = record(self.directory)

    def save(self, phase: str) -> None:
        """Make the next retry boundary durable before changing data."""
        self.op["phase"] = phase
        atomic_json(self.directory / OPERATION, self.op)

    def close(self, outcome: str) -> Record:
        """Publish the receipt before releasing the last hold."""
        self.op.update(phase=outcome, outcome=outcome)
        result = status(self.op)
        if outcome == "complete":
            plan = self.op["plan"]
            remember(self.directory, plan["provider"], plan["target"])
        atomic_json(self.directory / RECEIPT, result)
        (self.directory / "folder-progress.json").unlink(missing_ok=True)
        (self.directory / OPERATION).unlink()
        sync_directory(self.directory)
        return result

    def begin(self, request: Record) -> Record:
        """Repeat the reviewed checks before taking maintenance ownership."""
        if self.op or not probe_runtime(self.directory)[0]:
            raise RuntimeError("Project unavailable or already held. Inspect maintenance status.")
        plan = preview(self.config, self.users, self.state, request)
        if plan["revision"] != request.get("revision"):
            raise RuntimeError("Stale approval. Review the current inventory again.")
        if plan["action"] == "destroy" and request.get("confirm_id") != plan["folder_id"]:
            raise RuntimeError("Destruction requires the exact retired ID and reviewed revision.")
        self.op = dict(
            operation_id=uuid4().hex,
            owner="folder",
            scope="project" if plan["action"] == "convert" else "assignment",
            protocol=sorted({"sftp", *(item["protocol"] for item in plan["sessions"])}),
            prior_running=True,
            plan=plan,
            action=plan["action"],
            folder_id=plan["folder_id"],
            sessions=plan["sessions"],
            revision=plan["revision"],
        )
        self.save("prepared")
        try:
            return self.prepare()
        except Exception:
            self.op["restarted"] = True
            self.admit("cancelled")
            raise

    def prepare(self) -> Record:
        """Quiesce the selected scope and recheck the complete inventory."""
        plan = self.op["plan"]
        self.save("fencing")
        fence(self.config, self.op)
        if plan["before"]:
            if inventory(self.root, plan["source"]) != plan["before"]:
                raise RuntimeError("Reviewed data changed while fencing. Cancel and review again.")
            require_idle(plan["before"], self.directory)
        if plan["action"] == "convert":
            self.op["capacity"] = capture_scope(
                self.config, self.users, self.state, plan["source"], plan["before"]
            )
            if any(self.op["capacity"][key] != value for key, value in plan["recovery"].items()):
                raise RuntimeError("Recovery inventory or mounts changed while fencing.")
        self.save("fenced")
        return status(self.op)

    def stream(self) -> None:
        """Capture the original generation under a nested backup hold."""
        plan = self.op["plan"]
        if self.op["phase"] != "fenced" or self.op["action"] != "convert":
            raise RuntimeError("Recovery capture requires a fenced conversion.")
        self.prepare()
        self.op["backup_hold"] = dict(
            owner="backup",
            scope="project",
            operation_id=uuid4().hex,
            prior_running=False,
            sessions=[],
        )
        self.save("fenced")
        try:
            capture(APPLIED_CONFIG_PATH, include_data=True, fenced=True)
        finally:
            del self.op["backup_hold"]
            self.save("fenced")
        if inventory(self.root, plan["source"]) != plan["before"]:
            raise RuntimeError("Source changed during recovery capture.")
        self.save("captured")

    def remove_tree(self) -> None:
        """Persist intent and completion for each approved removal."""
        plan = self.op["plan"]
        self.save("deleting")
        require_idle(plan["before"], self.directory)

        progress = self.directory / "folder-progress.json"
        reject_symlink(progress)
        paths = sorted(plan["before"], key=deletion_order)
        step: Record = (
            read_json(progress)
            if progress.exists()
            else dict(operation_id=self.op["operation_id"], count=0, intent=None)
        )
        if step.get("operation_id") != self.op["operation_id"] or not 0 <= step["count"] <= len(
            paths
        ):
            raise RuntimeError("Unexpected deletion progress. Inspect the retained journal.")

        def log(path: str, done: bool) -> None:
            if paths[step["count"]] != path:
                raise RuntimeError("Unexpected deletion order.")
            step.update(intent=None if done else path, count=step["count"] + int(done))
            atomic_json(progress, step)

        reconcile_tree(
            self.root,
            plan["source"],
            plan["before"],
            {},
            completed=set(paths[: step["count"]]),
            intent=step["intent"],
            record=log,
        )
        self.save("deleted")

    def stage(self, request: Record) -> Record:
        """Prepare the protected root or retained identity for publication."""
        plan = self.op["plan"]
        action = plan["action"]
        folder = plan["folder_id"]
        # A crash can land between the identity write and the publishing checkpoint.
        current = digest(json.loads(core.state_path(self.config).read_bytes()))
        if current not in (plan["state"], self.op.get("staged_state")):
            raise RuntimeError("Retained identities changed during maintenance.")
        if revision(self.users) != plan["provider"]:
            raise RuntimeError("Provider changed before staging.")
        if action == "convert":
            if self.op["phase"] == "captured":
                if not request.get("backup_digest"):
                    raise RuntimeError("Verify the complete recovery point before proceeding.")
                self.op["backup_digest"] = request["backup_digest"]
                self.save("protected")
            if self.op["phase"] not in ("protected", "moving"):
                raise RuntimeError("Capture and verify the conversion backup first.")
            if request.get("backup_digest") != self.op["backup_digest"]:
                raise RuntimeError("Recovery point changed.")
            dest = plan["destination"]["relative_root"]
            self.save("moving")
            move_root(self.root, plan["source"], dest, plan["before"])
            reconcile_tree(self.root, dest, plan["before"], plan["after"])
        elif action in ("retire", "destroy"):
            if action == "retire":
                self.save("retiring")
            if action == "destroy" and self.op["phase"] != "deleted":
                self.remove_tree()
            if action == "retire" and inventory(self.root, plan["source"]) != plan["before"]:
                raise RuntimeError("Stale retirement inventory.")
            self.state.folders[folder].status = "retired" if action == "retire" else "destroyed"
            self.op["staged_state"] = digest(self.state.to_dict())
            self.save(self.op["phase"])
            self.state.save(core.state_path(self.config))
        self.save("publishing")
        return status(self.op)

    def publish(self) -> None:
        """Update a writable runtime provider using checked mutation."""
        plan = self.op["plan"]
        if revision(self.users) == plan["target"]:
            return
        if self.op["phase"] != "publishing" or revision(self.users) != plan["provider"]:
            raise RuntimeError("Unreviewed provider change. Keep the operation fenced.")
        config = self.config
        provider = provider_for_config(config.provider, Path(config.provider.path))
        provider.project = config
        provider.state_dir = self.directory
        name = plan["username"]
        desired = change(
            self.users,
            plan["action"],
            name,
            config.shared_folders[plan["folder_id"]].reference(plan["folder_id"])
            if plan["folder_id"] in config.shared_folders
            else "",
            plan["upload"],
        )
        if revision(desired) != plan["target"]:
            raise RuntimeError("Provider revision mismatch.")
        if plan["action"] == "private":
            provider.assign_private(self.users, find_user(desired, name))
        else:
            provider.mutate_user(
                self.users, name, find_user(desired, name) if plan["action"] != "remove" else None
            )

    def finish(self) -> Record:
        """Verify the delivered generation before activating it."""
        plan = self.op["plan"]
        if revision(self.users) != plan["target"]:
            raise RuntimeError("Waiting for the reviewed provider revision.")
        action = plan["action"]
        name = plan["username"]
        allowed = {"publishing", "verifying", "admitting"}
        if action == "remove" and plan["delete_files"]:
            allowed.update(("deleting", "deleted"))
        if self.op["phase"] not in allowed:
            raise RuntimeError("Complete the earlier phases before verification.")
        if self.op["phase"] != "admitting":
            if action == "convert":
                folder = FolderState.model_validate(plan["destination"])
                if inventory(self.root, folder.relative_root) != plan["after"]:
                    raise RuntimeError("Converted data changed before publication.")
                self.state.folders[plan["folder_id"]] = folder
                self.state.users[name].shared_folder = plan["folder_id"]
            elif action == "private":
                self.state.users[name].detached = False
            elif action == "remove":
                identity = self.state.users[name]
                if core.user_exists(name):
                    core.write_authorized_keys(
                        self.config,
                        core.ResolvedUser(
                            SFTPUser(username=name, disabled=True), identity.uid, identity.gid
                        ),
                    )
                    core.run_command(["usermod", "-p", "!", "-G", "", name])
                identity.disabled = True
                identity.detached = bool(identity.shared_folder or identity.detached)
                identity.shared_folder = None
                identity.applied_fingerprint = None
                if plan["delete_files"] and self.op["phase"] not in ("deleted", "verifying"):
                    self.remove_tree()
            self.save("verifying")
            self.state.pending = action == "convert"
            self.state.save(core.state_path(self.config))
            self.save("admitting")
        return self.admit("complete")

    def admit(self, outcome: str) -> Record:
        """Reconcile accounts, check availability and release the hold."""
        plan = self.op["plan"]
        try:
            if self.op.get("backup_hold"):
                raise RuntimeError("A nested recovery hold is still active.")
            force = plan["action"] == "convert" or self.op.get("restarted", False)
            expected = plan["provider"] if outcome == "cancelled" else plan["target"]
            if revision(core.load_runtime_inputs(self.path)[1]) != expected:
                raise RuntimeError("Unexpected provider before admission.")
            core._apply_once(self.path, force=force)
            config, users, state = core.load_runtime_inputs(self.path)
            if (
                revision(users) != expected
                or state.pending
                or core.build_runtime_plan(config, users, state).changed
            ):
                raise RuntimeError("Provider changed before admission.")
            retained = {n for n in plan.get("retained_private", []) if core.user_exists(n)}
            if retained:
                # Missing private rows retain only their previous live grant. Never
                # reconstruct credentials from a missing provider row on restart.
                if any(
                    n not in state.users
                    or state.users[n].disabled
                    or state.users[n].detached
                    or state.users[n].shared_folder
                    for n in retained
                ):
                    raise RuntimeError("Cannot verify previously retained private access.")
                core.validate_system_accounts(
                    [
                        core.ResolvedUser(
                            SFTPUser(username=n), state.users[n].uid, state.users[n].gid
                        )
                        for n in retained
                    ],
                    state,
                )
                with admission_barrier():
                    from sftpwarden.runtime import gate

                    change_login_group(config.server.group, retained, grant=True)
                    gate.resume_private(
                        read_json(self.directory / "lifecycle.json"), self.op, retained
                    )
            if not probe_runtime(self.directory, probe="liveness")[0]:
                raise RuntimeError("Runtime unavailable after publication.")
            lifecycle = read_json(self.directory / "lifecycle.json")
            atomic_json(
                self.directory / "sync-status.json",
                dict(
                    version=1,
                    generation=lifecycle["generation"],
                    pending=False,
                    last_success=datetime.now(UTC).isoformat(),
                    success_monotonic=time.monotonic(),
                ),
            )
            return self.close(outcome)
        except BaseException:
            fence(self.config, self.op)
            raise

    def execute(self, request: Record) -> Record | None:
        """Dispatch a single request under the runtime transaction lock."""
        method = request["method"]
        if method == "status":
            return {
                "operation": status(self.op) if self.op else read_json(self.directory / RECEIPT),
                "pending": bool(self.op),
                "folders": self.list_folders(),
            }
        if method == "preview":
            if self.op:
                raise RuntimeError("Resume pending maintenance first.")
            return preview(self.config, self.users, self.state, request)
        if method == "begin":
            return self.begin(request)
        if not self.op:
            receipt = read_json(self.directory / RECEIPT)
            if receipt and receipt.get("operation_id") == request.get("operation_id"):
                return receipt
            raise RuntimeError("No matching operation to resume.")
        plan = self.op["plan"]
        if (
            self.op["operation_id"] != request.get("operation_id")
            or plan["deployment"] != runtime_config_fingerprints(self.config)[1]
        ):
            raise RuntimeError("Operation or deployed revision changed.")
        if revision(self.users) not in (plan["provider"], plan["target"]):
            raise RuntimeError("Unexpected provider revision. Keep affected access closed.")
        if method == "cancel" and self.op["phase"] in (
            "prepared",
            "fencing",
            "fenced",
            "captured",
            "protected",
        ):
            self.op.pop("backup_hold", None)
            self.op["restarted"] = True
            return self.admit("cancelled")
        if method == "resume":
            if self.op["phase"] in ("prepared", "fencing"):
                self.prepare()
            return dict(status(self.op), plan=plan)
        if method == "capture":
            self.stream()
            return None
        if method == "stage" and self.op["phase"] in (
            "fenced",
            "captured",
            "protected",
            "moving",
            "retiring",
            "deleting",
            "deleted",
        ):
            if self.op["phase"] in ("deleting", "deleted") and plan["action"] != "destroy":
                raise RuntimeError("Unexpected deletion retry.")
            return self.stage(request)
        if method == "publish":
            self.publish()
            return status(self.op)
        if method == "finish":
            return self.finish()
        raise RuntimeError("Unexpected folder operation phase.")

    def list_folders(self) -> list[Record]:
        """Include retained identities with no current definition or members."""
        result = []
        for name in sorted(self.state.folders.keys() | self.config.shared_folders.keys()):
            retained = self.state.folders.get(name)
            if retained and retained.status == "destroyed" and name in self.config.shared_folders:
                retained = None
            folder = retained or self.config.shared_folders[name]
            members = [
                user.username
                for user in self.users.users
                if user.shared_folder == folder.reference(name)
            ]
            present = (self.root / ".shared" / name).is_dir()
            result.append(
                dict(
                    folder_id=name,
                    generation=folder.reference(name),
                    members=members,
                    count=len(members),
                    upload_dir=folder.upload_dir,
                    present=present,
                    status=retained.status if retained else "declared",
                )
            )
        return result


def dispatch(request: Record) -> Record | None:
    """Bind the request to the selected applied configuration."""
    path = os.environ.get("SFTPWARDEN_CONFIG", CONTAINER_CONFIG_PATH)
    config = load_runtime_config(path)
    with runtime_lock(Path(config.server.state_dir)):
        config, users, state = core.load_runtime_inputs(path)
        if (
            request.get("deployment")
            and request["deployment"] != runtime_config_fingerprints(config)[1]
        ):
            raise RuntimeError("Deploy the matching project revision before maintenance.")
        return Maintenance(path, config, users, state).execute(request)


def main() -> int:
    """Keep the private archive stream separate from control responses."""
    try:
        result = dispatch(json.load(sys.stdin))
        if result is not None:
            print(json.dumps(result, sort_keys=True))
        return 0
    except RuntimeError as exc:
        print("SFTPWarden: " + exc.message, file=sys.stderr)
    except Exception:
        print("Maintenance failed. Inspect folder status before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
