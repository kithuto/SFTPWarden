"""Short-lived administrator process. No vault, master or plaintext input."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

from sftpwarden.config import load_config, runtime_config_fingerprints
from sftpwarden.providers import provider_for_config
from sftpwarden.providers.schema import require_configured_schema
from sftpwarden.runtime import core
from sftpwarden.runtime.configuration import load_runtime_config
from sftpwarden.runtime.folder_delivery import OPERATION, revision
from sftpwarden.runtime.lifecycle import read_json, runtime_lock
from sftpwarden.runtime.probes import probe_runtime
from sftpwarden.users import SFTPUser
from sftpwarden.users.service import find_user
from sftpwarden.utils.constants import CONTAINER_CONFIG_PATH
from sftpwarden.utils.errors import RuntimeError


def dispatch(request: dict[str, Any]) -> dict[str, Any]:
    """Permit checked credential edits and private inspection of a named account."""
    path = os.environ.get("SFTPWARDEN_CONFIG", CONTAINER_CONFIG_PATH)
    writer = sys.argv[1:] == ["--writer"]
    config = load_config(path) if writer else load_runtime_config(path)
    directory = Path(config.server.state_dir)
    with runtime_lock(directory):
        if writer:
            source = provider_for_config(config.provider, Path(config.provider.path))
            source.project = config
            source.state_dir = directory
            users = require_configured_schema(source)
            state = core.RuntimeState.load(core.state_path(config))
        else:
            config, users, state = core.load_runtime_inputs(path)
        if (directory / OPERATION).exists():
            raise RuntimeError("Folder maintenance in progress.")
        result = dict(
            identity_version=1,
            ftp=config.ftp.model_dump(),
            snapshot=revision(users),
            schema=users.schema_version,
            applied=not writer
            and not state.pending
            and (
                not read_json(directory / "lifecycle.json").get("joint")
                or probe_runtime(directory)[0]
            )
            and not core.build_runtime_plan(config, users, state).changed,
        )
        if request["action"] in ("withdraw-ftp", "release-ftp"):
            from sftpwarden.runtime import gate

            releasing = request["action"] == "release-ftp"
            if (
                writer
                or request["ftp"] != config.ftp.model_dump()
                or (
                    releasing
                    and (
                        request["deployment"] != runtime_config_fingerprints(config)[1]
                        or request["snapshot"] != result["snapshot"]
                        or not result["applied"]
                    )
                )
            ):
                raise RuntimeError("FTP deployment changed during admission.")
            if releasing and request.get("previous") and request["previous"] != result["snapshot"]:
                from sftpwarden.runtime.folder_delivery import remember

                remember(directory, request["previous"], revision(users))
            return {"ftp_users": gate.change_ftp(config, users, state, release=releasing)}
        if request["action"] == "inspect":
            result["folders"] = {
                name: definition.model_dump()
                for name, definition in config.shared_folders.items()
                if (folder := state.folders.get(name)) is not None
                and folder.status == "active"
                and not folder.pending
                and folder.generation == definition.generation
                and folder.upload_dir == definition.upload_dir
            }
            if not writer and read_json(directory / "lifecycle.json").get("joint"):
                from sftpwarden.runtime import gate

                if probe_runtime(directory, probe="liveness")[0]:
                    result["ftp_held"] = gate.ftp_held(config)
                    result["ftp_users"] = sorted(
                        g.user for g in gate.read(gate.RUN / "access") if g.kind == "ftp"
                    )
            return result
        if request["action"] in ("identity-snapshot", "assign-ids"):
            from sftpwarden.providers.identities import assign_missing

            if (
                users.schema_version >= 3
                or runtime_config_fingerprints(config)[1] != request["deployment"]
            ):
                raise RuntimeError("Legacy identity preparation does not match the deployment.")
            if request["action"] == "identity-snapshot":
                if config.provider.query:
                    raise RuntimeError("Provision identities upstream.")
                return {"users": users.model_dump(mode="json")}
            if not writer or revision(users) != request["snapshot"]:
                raise RuntimeError("Identity preparation requires a checked writer.")
            return {"snapshot": revision(assign_missing(source, users))}
        if request["action"] == "inventory":
            return {
                "accounts": [
                    {
                        "username": u.username,
                        "scope": u.password_scope or "account",
                        "disabled": u.disabled or u.detached,
                    }
                    for u in users.users
                    if u.password_hash or u.ftp_password_hash
                ]
            }
        user = find_user(users, request["username"])
        if request["action"] == "read":
            return dict(result, user=user.model_dump(mode="json"))
        if (
            not writer
            or request["action"] not in ("write", "promote")
            or runtime_config_fingerprints(config)[1] != request["deployment"]
            or revision(users) != request["snapshot"]
        ):
            raise RuntimeError("Deployment or provider revision changed.")
        updated = SFTPUser.model_validate(request["user"])
        allowed = {
            "account_id",
            "ftp_password_hash",
            "password_hash",
            "password_scope",
            "ftp_enabled",
        }
        if user.model_dump(exclude=allowed) != updated.model_dump(exclude=allowed):
            raise RuntimeError("Unexpected account edit.")
        provider = provider_for_config(config.provider, Path(config.provider.path))
        provider.project = config
        provider.state_dir = directory
        provider.require_writable()
        if request["action"] == "promote":
            provider.promote_password(users, updated)
        else:
            provider.mutate_user(users, user.username, updated)
        return {"changed": True}


def main() -> int:
    """Use only the private administrative channel for request and response."""
    try:
        # A reply may include provider verifiers. Check the non-TTY exec
        # channel before dispatch, including for requests that mutate state.
        mode = os.fstat(sys.stdout.fileno()).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            return 1
        response = dispatch(json.load(sys.stdin))
        json.dump(response, sys.stdout)
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
