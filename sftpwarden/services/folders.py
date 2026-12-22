"""Shared administration workflow for Compose, SSH, manifests and Helm."""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
import tempfile
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from sftpwarden.config import FILE_PROVIDER_TYPES
from sftpwarden.config.access import FolderId, SharedFolder
from sftpwarden.contexts import ContextEntry
from sftpwarden.runtime.folder_delivery import digest, revision
from sftpwarden.runtime.folder_review import host_identity
from sftpwarden.services.backup_manifest import validate_backup_manifest
from sftpwarden.services.folder_target import Payload, selected_target
from sftpwarden.services.recovery_capacity import administrator_capacity
from sftpwarden.services.recovery_contract import HELPER, data_revision
from sftpwarden.services.restore_target import recovery_metadata
from sftpwarden.utils.archives import extract_private_archive
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import reject_symlink, sync_directory


def verify_conversion_archive(path: Path, plan: Payload) -> str:
    """Verify every archived payload and the exact reviewed source before cutover."""
    reject_symlink(path)
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise RuntimeError("Use the private verified conversion archive.")
    with path.open("rb") as stream, tempfile.TemporaryDirectory() as work:
        root = Path(work)
        with tarfile.open(fileobj=stream, mode="r:gz") as archive:
            headers = extract_private_archive(archive, root, private_staging=True)
        manifest = validate_backup_manifest(root, headers)
        recovery_metadata(root, manifest, manifest.entries)
        scope = plan.get("scope", {})
        if not isinstance(scope, dict):
            raise RuntimeError("Missing recovery inventory.")
        overhead = (
            len(json.dumps(manifest.manager.model_dump_json()).encode()) + 256
            if manifest.manager
            else 0
        )
        if (
            manifest.kind != "conversion"
            or scope.get("helper") != HELPER
            or scope.get("ftps") != json.loads((root / "manifest.json").read_bytes()).get("ftps")
            or scope.get("data_revision") != data_revision(manifest.members)
            or len(headers) > scope["entries"]
            or sum(h.size for h in headers.values()) > scope["expanded"] + overhead
            or max(headers[n].size for n in ("manifest.json", "provider/users.json"))
            > scope["metadata"] + overhead
        ):
            raise RuntimeError("Recovery inventory exceeds or differs from the reviewed scope.")
        if (
            not {"data", "state", "host_keys"} <= set(manifest.entries)
            or revision(manifest.users) != plan["provider"]
            or digest(json.loads((root / "state/state.json").read_bytes())) != plan["state"]
            or host_identity(root / "host_keys") != plan["host_identity"]
        ):
            raise RuntimeError("The recovery point does not match the reviewed provider.")
        prefix = "data/" + plan["source"]
        captured = {
            key.removeprefix(prefix).lstrip("/"): value
            for key, value in manifest.members.items()
            if key == prefix or key.startswith(prefix + "/")
        }
        if captured.keys() != plan["before"].keys() or any(
            item[field] != plan["before"][name][field]
            for name, item in captured.items()
            for field in ("uid", "gid", "mode", "size", "sha256")
        ):
            raise RuntimeError("Recovery inventory differs from the reviewed private data.")
        stream.seek(0)
        return hashlib.file_digest(stream, "sha256").hexdigest()


class FolderService:
    """Coordinate operator consent, backup verification and deployment effects."""

    def __init__(self, entry: ContextEntry):
        self.target = selected_target(entry)

    def remove_account(self, username: str, *, delete_files: bool) -> str:
        """Close admission and revoke the live identity before provider removal."""
        request = dict(action="remove", username=username, delete_files=delete_files)
        plan = self.preview(request)
        self.apply(request, plan["revision"])
        return (
            "Removed account and private data."
            if delete_files
            else "Removed account. Retained all data."
        )

    def status(self, folder: str = "") -> Payload:
        """Inspect active and historical assignments without changing the project."""
        data = self.target.request("status")
        if folder:
            data["folders"] = [item for item in data["folders"] if item["folder_id"] == folder]
            if data["operation"].get("folder_id") != folder:
                data["operation"] = {}
            if not data["folders"] and not data["operation"]:
                raise RuntimeError("Unknown folder.")
        return data

    def create(self, name: str, upload: str, *, dry_run: bool) -> Payload:
        """Declare a destination without creating or adopting a data tree."""
        TypeAdapter(FolderId).validate_python(name)
        config = self.target.config.model_copy(deep=True)
        if name in config.shared_folders or config.provider.user_schema != 3:
            raise RuntimeError("Choose an unused ID in a schema v3 project.")
        with self.target.lock():
            generation = None
            root = Path(self.target.entry.root)
            if (
                self.target.cluster
                or self.target.entry.remote
                or (root / "state/state.json").exists()
                or (root / "data/.shared").exists()
                or config.provider.path.startswith("/etc/sftpwarden/provider-data/")
                and (root / config.docker.compose_file).exists()
            ):
                previous = next(
                    (item for item in self.status()["folders"] if item["folder_id"] == name), None
                )
                if previous:
                    if previous["status"] != "destroyed":
                        raise RuntimeError("The folder is still reserved.")
                    generation = uuid4().hex
            config.shared_folders[name] = SharedFolder(upload_dir=upload, generation=generation)
            if not dry_run:
                self.target.write_definition(config)
        return dict(folder_id=name, upload_dir=upload, requires_deploy=True, dry_run=dry_run)

    def review_scope(self, backup: Path | None) -> str:
        """Bind approval to the management target and destination, without leaking either."""
        return digest(
            [
                self.target.entry.model_dump(mode="json"),
                self.target.command(),
                str(backup.resolve()) if backup else "",
            ]
        )

    def preview(self, request: Payload, backup: Path | None = None) -> Payload:
        """Check the runtime and management provider against one revision."""
        if request.get("folder_id"):
            TypeAdapter(FolderId).validate_python(request["folder_id"])
        plan = self.target.request("preview", **request, review_scope=self.review_scope(backup))
        self.target.sync_file(plan, apply=False)
        if plan["action"] == "convert":
            self.capacity(plan, backup)
        return plan

    def capacity(self, plan: Payload, backup: Path | None) -> None:
        """Refuse inaccessible, colliding or undersized recovery destinations."""
        if backup is None:
            raise RuntimeError("Select a private recovery archive with --backup.")
        reject_symlink(backup)
        if backup.exists():
            raise RuntimeError("Choose an unused recovery archive path.")
        entry = self.target.entry
        if entry.root and any(
            (Path(entry.root) / part).resolve() in backup.resolve().parents
            for part in ("data", "state", "provider", "host_keys", ".sftpwarden-manager")
        ):
            raise RuntimeError("Keep the recovery archive outside managed storage.")
        from sftpwarden.services.manager_recovery import snapshot
        from sftpwarden.services.manager_storage import manager_for
        from sftpwarden.services.recovery_capacity import archive_limits

        manager = manager_for(entry, self.target.config)
        scope = plan["scope"].copy()
        if scope.get("helper") != HELPER:
            raise RuntimeError("Deploy a matching recovery helper before conversion.")
        if manager.raw:
            overhead = len(json.dumps(snapshot(manager)).encode()) + 128
            scope["metadata"] += overhead
            scope["expanded"] += overhead
            archive_limits(scope["entries"], scope["expanded"], scope["metadata"])
            scope["expanded"] *= 2
        plan["administrator_capacity"] = administrator_capacity(backup.parent, scope)

    def apply(
        self, request: Payload, approval: str, *, backup: Path | None = None, confirm_id: str = ""
    ) -> Payload:
        """Revalidate operator consent under project and target exclusion."""
        with self.target.lock():
            plan = self.preview(request, backup)
            if approval != plan["revision"]:
                raise RuntimeError("Stale approval. Review the current folder revision.")
            operation = self.target.request(
                "begin",
                **request,
                review_scope=self.review_scope(backup),
                revision=approval,
                confirm_id=confirm_id,
            )
            return self.advance(plan, operation, backup)

    def resume(
        self, folder: str, operation_id: str, *, backup: Path | None = None, cancel: bool = False
    ) -> Payload:
        """Reconcile a specific pending operation or return its verified receipt."""
        with self.target.lock():
            current: Payload = self.status(folder)["operation"]
            if current.get("operation_id") != operation_id:
                raise RuntimeError("Obsolete operation ID.")
            if current.get("outcome"):
                return current
            method = "cancel" if cancel else "resume"
            result = self.target.request(method, operation_id=operation_id)
            if cancel:
                return result
            plan = result.pop("plan")
            if plan["review_scope"] != self.review_scope(backup):
                raise RuntimeError(
                    "Resume from the reviewed context with the original --backup path."
                )
            return self.advance(plan, result, backup)

    def protect(self, plan: Payload, phase: str, operation_id: str, backup: Path) -> str:
        """Publish a verified, private, non-overwriting recovery archive."""
        if phase == "fenced":
            self.capacity(plan, backup)
            fd, name = tempfile.mkstemp(dir=backup.parent, prefix=".sftpwarden-safety-")
            temp = Path(name)
            try:
                from sftpwarden.services.manager_recovery import rewrite
                from sftpwarden.services.manager_storage import manager_for

                with os.fdopen(fd, "wb") as stream:
                    manager = manager_for(self.target.entry, self.target.config)
                    self.target.request("capture", output=stream, operation_id=operation_id)
                    stream.flush()
                    os.fsync(stream.fileno())
                if manager.raw:
                    rewrite(temp, temp, manager)
                checksum = verify_conversion_archive(temp, plan)
                os.link(temp, backup)
                sync_directory(backup.parent)
                return checksum
            finally:
                temp.unlink(missing_ok=True)
        return verify_conversion_archive(backup, plan)

    def advance(self, plan: Payload, operation: Payload, backup: Path | None) -> Payload:
        """Continue at the last confirmed runtime boundary."""
        op = operation["operation_id"]
        phase = operation["phase"]
        action = plan["action"]
        args = dict(operation_id=op, deployment=plan["deployment"])
        if (
            action == "convert"
            and phase in ("publishing", "verifying", "admitting")
            and (
                not backup
                or verify_conversion_archive(backup, plan) != operation.get("backup_digest")
            )
        ):
            raise RuntimeError("Restore the original verified archive before resuming.")
        if phase in ("fenced", "captured", "protected", "moving", "retiring") or (
            action == "destroy" and phase in ("deleting", "deleted")
        ):
            checksum = ""
            if action == "convert":
                if not backup:
                    raise RuntimeError("Resume with the verified --backup path.")
                try:
                    checksum = self.protect(plan, phase, op, backup)
                except Exception:
                    if phase in ("fenced", "captured"):
                        self.target.request("cancel", **args)
                    raise
            self.target.request("stage", backup_digest=checksum, **args)
            phase = "publishing"
        if phase == "publishing":
            self.target.sync_file(plan, apply=True)
            if self.target.cluster or self.target.config.provider.type not in FILE_PROVIDER_TYPES:
                self.target.request("publish", **args)
            if action == "retire" and plan["folder_id"] in self.target.config.shared_folders:
                cfg = self.target.config.model_copy(deep=True)
                del cfg.shared_folders[plan["folder_id"]]
                self.target.write_definition(cfg)
        result = self.target.request("finish", **args)
        if result.get("outcome") != "complete":
            raise RuntimeError("Maintenance incomplete. Inspect folder status.")
        result["requires_deploy"] = action == "retire"
        if action == "convert":
            result["backup"] = str(backup)
        return result
