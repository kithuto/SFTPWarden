"""Joint, fail-closed admission for the two supervised daemons."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.runtime import sessions
from sftpwarden.runtime.admission import admission_barrier
from sftpwarden.runtime.folders import managed_home, reserve_folders
from sftpwarden.runtime.lifecycle import atomic_json, process_matches, read_json
from sftpwarden.runtime.sessions import RUN as RUN
from sftpwarden.runtime.sessions import Credential
from sftpwarden.users import ProviderUsers
from sftpwarden.users.policy import folder_id, ftp_verifier, resolve_access
from sftpwarden.utils.errors import RuntimeError
from sftpwarden.utils.persistence import atomic_bytes

if TYPE_CHECKING:
    from sftpwarden.runtime.core import RuntimePlan, RuntimeState


@dataclass(frozen=True)
class Grant:
    """One exact credential and Linux identity accepted by the privileged checks."""

    user: str
    uid: int
    gid: int
    shared: int
    group: str
    kind: str
    token: str
    expires: int
    verifier: str = field(repr=False)
    home: str

    @property
    def credential(self) -> Credential:
        """Return the identity recorded on a live session receipt."""
        return self.user, self.kind, self.token

    def line(self) -> str:
        """Serialize the fixed columns consumed by admit.c."""
        return (
            f"{self.user} {self.uid} {self.gid} {self.shared} {self.group} "
            f"{self.kind} {self.token} {self.expires} {self.verifier} {self.home}\n"
        )


def read(path: Path) -> list[Grant]:
    """Parse only the private runtime projection, never the editable provider."""
    result = []
    for line in path.read_text().splitlines():
        name, uid, gid, shared, group, kind, token, expires, verifier, home = line.split(" ", 9)
        result.append(
            Grant(
                name,
                int(uid),
                int(gid),
                int(shared),
                group,
                kind,
                token,
                int(expires),
                verifier,
                home,
            )
        )
    return result


def encode(grants: list[Grant]) -> bytes:
    """Build a complete private policy for atomic replacement."""
    return "".join(g.line() for g in grants).encode()


def policy(
    config: SFTPWardenConfig,
    users: ProviderUsers,
    state: RuntimeState,
    plan: RuntimePlan,
    previous: list[Grant],
) -> list[Grant]:
    """Use original verifiers for FTP even if the SSH projection removed passwords."""
    from sftpwarden.runtime.core import used_identity_ids

    folders = reserve_folders(config, state, plan.resolved_users, used_identity_ids(users, state))
    original = {u.username: u for u in users.users}
    result = [
        g
        for g in previous
        if not config.sync.disable_missing_users
        and not g.shared
        and g.kind != "ftp"
        and g.user not in original
    ]
    for item in plan.resolved_users:
        user = item.spec
        if user.disabled or user.detached:
            continue
        name = user.username
        group = folders[folder_id(config, user.shared_folder)].gid if user.shared_folder else 0
        home = managed_home(config, user)
        assert item.policy_at is not None
        for key in user.keys:
            result.append(
                Grant(
                    name,
                    item.uid,
                    item.gid,
                    group,
                    config.server.group,
                    "key",
                    key.fingerprint or "",
                    int(key.expires_at.timestamp()) if key.expires_at else 0,
                    "-",
                    home,
                )
            )
        source = original[name]
        access = resolve_access(config, source, now=item.policy_at, transport_ready=True)
        for kind, value in (
            ("ssh", user.password_hash if access.ssh_password else None),
            ("ftp", ftp_verifier(source) if access.ftp_allowed else None),
        ):
            if value:
                result.append(
                    Grant(
                        name,
                        item.uid,
                        item.gid,
                        group,
                        config.server.group,
                        kind,
                        hashlib.sha256(value.encode()).hexdigest(),
                        0,
                        value if kind == "ftp" else "-",
                        home,
                    )
                )
    return result


def initialize() -> None:
    """Remove stale grants before any process starts, including on container restart."""
    (RUN / "sessions").mkdir(mode=0o700, exist_ok=True)
    for path in (RUN / "sessions").iterdir():
        path.unlink()
    for name in ("ready", "candidate", "candidate-state", "contain", "held-private"):
        (RUN / name).unlink(missing_ok=True)
    atomic_bytes(RUN / "access", b"")


def valid(grants: list[Grant]) -> list[Grant]:
    """Never reintroduce a key that expired during a reconciliation."""
    now = time.time()
    return [g for g in grants if not g.expires or g.expires > now]


def switch(live: dict[str, Any], grants: list[Grant]) -> None:
    """Remove permissions before closing handles. Caller holds the admission lock."""
    data = encode(grants)
    uids = {g.uid for g in read(RUN / "access")} | {g.uid for g in grants}
    atomic_bytes(RUN / "access", data)
    enforced = time.monotonic()
    try:
        sessions.reconcile(live, {g.credential for g in grants}, uids)
    except BaseException:
        # Never signal an unverified PID. The supervisor must contain the failure.
        (RUN / "access").unlink(missing_ok=True)
        atomic_bytes(RUN / "contain", b"unverified session")
        raise
    atomic_json(
        RUN / "ready",
        dict(
            generation=live["generation"],
            enforced_monotonic=enforced,
            terminated_monotonic=time.monotonic(),
            digest=hashlib.sha256(data).hexdigest(),
            deadline=min((g.expires for g in grants if g.expires), default=0),
        ),
    )


def fence(live: dict[str, Any], names: set[str], operation: dict[str, Any] | None = None) -> None:
    """Apply the same barrier to maintenance as to ordinary provider changes."""
    if live.get("joint"):
        grants = valid(read(RUN / "access"))
        if operation and (retained := operation["plan"].get("retained_private")):
            path = RUN / "held-private"
            if read_json(path).get("id") != operation["operation_id"]:
                # Only previously admitted private SSH identities can survive a conversion.
                saved = [
                    asdict(g)
                    for g in grants
                    if g.user in retained and not g.shared and g.kind in ("key", "ssh")
                ]
                atomic_json(path, dict(id=operation["operation_id"], grants=saved))
        switch(live, [g for g in grants if g.user not in names])


def resume_private(live: dict[str, Any], operation: dict[str, Any], retained: set[str]) -> None:
    """Reopen only a verified in-container hold. Never recreate missing credentials."""
    if not live.get("joint"):
        return
    held = read_json(RUN / "held-private")
    if held.get("id") != operation["operation_id"]:
        return
    grants = valid([Grant(**row) for row in held["grants"] if row["user"] in retained])
    verify_accounts(grants)
    current = [g for g in valid(read(RUN / "access")) if g.user not in retained]
    switch(live, current + grants)


def expire(live: dict[str, Any]) -> None:
    """Independent supervisor deadline, even with no worker or a hung provider."""
    marker = read_json(RUN / "ready")
    if marker.get("generation") != live["generation"] or (RUN / "contain").exists():
        raise RuntimeError("Missing or stale admission generation.")
    if (marker.get("deadline") and marker["deadline"] <= time.time()) or (
        time.monotonic() >= live.get("next_sweep", 0)
    ):
        with admission_barrier():
            data = (RUN / "access").read_bytes()
            if hashlib.sha256(data).hexdigest() != read_json(RUN / "ready").get("digest"):
                raise RuntimeError("Unexpected admission policy.")
            grants = valid(read(RUN / "access"))
            if encode(grants) != data:
                switch(live, grants)
            else:
                sessions.reconcile(live, {g.credential for g in grants}, {g.uid for g in grants})
        live["next_sweep"] = time.monotonic() + 15


def supplementary_groups() -> dict[str, set[str]]:
    """Collect one snapshot after group mutations, never across admission phases."""
    from sftpwarden.runtime import core

    if core.grp is None:
        raise RuntimeError("Linux account inspection unavailable.")
    groups: dict[str, set[str]] = {}
    for group in core.grp.getgrall():
        for user in group.gr_mem:
            groups.setdefault(user, set()).add(group.gr_name)
    return groups


def verify_accounts(grants: list[Grant]) -> None:
    """Verify actual Linux identities, group isolation and chroots before admitting."""
    from sftpwarden.runtime import core

    if core.pwd is None:
        raise RuntimeError("Linux account inspection unavailable.")
    accounts = {p.pw_name: p for p in core.pwd.getpwall()}
    groups = supplementary_groups()
    for grant in {g.user: g for g in grants}.values():
        account = accounts.get(grant.user)
        expected = {grant.group}
        if grant.shared:
            expected.add(f"swf.{grant.shared}")
        info = Path(grant.home).lstat()
        if (
            not account
            or (account.pw_uid, account.pw_gid, account.pw_dir, account.pw_shell)
            != (grant.uid, grant.gid, grant.home, "/sbin/nologin")
            or groups.get(grant.user) != expected
            or (not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022)
        ):
            raise RuntimeError("Unexpected account mapping before admission.")


def check_listeners(live: dict[str, Any]) -> None:
    """Require the managed listener identities and protocol behavior on each commit."""
    from sftpwarden.runtime import ftp, probes

    if "worker" in live and not process_matches(live["worker"]):
        raise RuntimeError("The synchronization worker is unavailable.")
    if not process_matches(live.get("sshd")) or not probes.sshd_accepting():
        raise RuntimeError("OpenSSH is unavailable.")
    if "ftp" in live and (
        not process_matches(live["ftp"])
        or not ftp.accepting(live["port"], live["ipv6"], live["tls"])
    ):
        raise RuntimeError("FTP listener is unavailable.")


def restrict(
    config: SFTPWardenConfig, users: ProviderUsers, state: RuntimeState, plan: RuntimePlan
) -> list[Grant] | None:
    """Keep only the previous grants that still match before making OS changes."""
    directory = Path(config.server.state_dir)
    live = read_json(directory / "lifecycle.json")
    if not live.get("joint"):
        if config.ftp.transport != "off" or (RUN / "access").exists():
            raise RuntimeError("Missing runtime admission supervisor.")
        return None
    with admission_barrier():
        raw = (RUN / "access").read_bytes()
        if live["phase"] == "running":
            marker = read_json(RUN / "ready")
            if (
                marker.get("generation") != live["generation"]
                or marker.get("digest") != hashlib.sha256(raw).hexdigest()
                or (RUN / "contain").exists()
            ):
                raise RuntimeError("Cannot reconcile an unverified admission policy.")
        old = valid(read(RUN / "access"))
        candidate = valid(policy(config, users, state, plan, old))
        if live["phase"] == "starting" and (
            config.ftp.transport == "off"
            or (not config.ftp.enable_for_all_users and not ftp_held(config))
        ):
            (directory / "ftp-release.json").unlink(missing_ok=True)
        if ftp_held(config):
            candidate = [g for g in candidate if g.kind != "ftp"]
        remaining = {replace(g, expires=0): g for g in candidate}
        kept = []
        for grant in old:
            proposed = remaining.get(replace(grant, expires=0))
            if proposed:
                kept.append(
                    proposed
                    if proposed.expires and (not grant.expires or proposed.expires < grant.expires)
                    else grant
                )
        if live["phase"] == "running" and encode(kept) != raw:
            switch(live, kept)
        return candidate


def finish(config: SFTPWardenConfig, state: RuntimeState, candidate: list[Grant] | None) -> None:
    """During offline preparation keep the final state and grants unpublished."""
    from sftpwarden.runtime.core import state_path

    path = state_path(config)
    if candidate is None:
        state.save(path)
        return
    live = read_json(path.parent / "lifecycle.json")
    verify_accounts(candidate)
    if live.get("phase") == "starting":
        atomic_bytes(RUN / "candidate", encode(candidate))
        state.save(RUN / "candidate-state")
        return
    if live.get("phase") != "running":
        raise RuntimeError("Runtime is not accepting policy changes.")
    check_listeners(live)
    with admission_barrier():
        previous = valid(read(RUN / "access"))
        try:
            final = valid(candidate)
            if previous != final or encode(final) != (RUN / "access").read_bytes():
                switch(live, final)
            if read_json(path) != state.to_dict():
                state.save(path)
        except BaseException:
            if not (RUN / "contain").exists():
                switch(live, previous)
            raise


def startup(directory: Path, live: dict[str, Any]) -> None:
    """Commit a verified startup candidate once with both listeners restricted."""
    from sftpwarden.runtime.core import RuntimeState

    held = (directory / "folder-operation.json").exists()
    deadline = time.monotonic() + 5
    while True:
        try:
            check_listeners(live)
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    with admission_barrier():
        grants = [] if held else valid(read(RUN / "candidate"))
        status = read_json(directory / "sync-status.json")
        if not held:
            if (
                not (RUN / "candidate-state").is_file()
                or status.get("generation") != live["generation"]
                or not status.get("pending")
            ):
                raise RuntimeError("Missing or stale startup candidate.")
            verify_accounts(grants)
        try:
            switch(live, grants)
            if not held:
                RuntimeState.load(RUN / "candidate-state").save(directory / "state.json")
                status.update(
                    pending=False,
                    failure=None,
                    last_success=datetime.now(UTC).isoformat(),
                    success_monotonic=time.monotonic(),
                )
                atomic_json(directory / "sync-status.json", status)
        except BaseException:
            atomic_bytes(RUN / "access", b"")
            raise
        for filename in ("candidate", "candidate-state"):
            (RUN / filename).unlink(missing_ok=True)


def ftp_held(config: SFTPWardenConfig) -> bool:
    """Keep global access closed across polling and restart until explicit release."""
    from sftpwarden.runtime.folder_delivery import digest

    if config.ftp.transport == "off":
        return False
    marker = read_json(Path(config.server.state_dir) / "ftp-release.json")
    return bool(
        marker.get("withdrawn")
        or (
            os.getenv("SFTPWARDEN_FTP_MANAGED") == "1"
            and config.ftp.enable_for_all_users
            and marker.get("policy") != digest(config.ftp.model_dump())
        )
    )


def change_ftp(
    config: SFTPWardenConfig, users: ProviderUsers, state: RuntimeState, *, release: bool
) -> list[str]:
    """Change only FTP under the runtime lock and the shared admission barrier."""
    from sftpwarden.runtime.core import build_runtime_plan
    from sftpwarden.runtime.folder_delivery import digest, revision
    from sftpwarden.users.policy import ftp_verifier

    directory = Path(config.server.state_dir)
    live = read_json(directory / "lifecycle.json")
    if not live.get("joint") or live.get("phase") != "running" or config.ftp.transport == "off":
        raise RuntimeError("No verified FTP admission supervisor.")
    marker = directory / "ftp-release.json"
    with admission_barrier():
        retained = [g for g in valid(read(RUN / "access")) if g.kind != "ftp"]
        if not release:
            atomic_json(marker, dict(withdrawn=True))
            switch(live, retained)
            return []
        plan = build_runtime_plan(config, users, state)
        if (
            state.pending
            or plan.changed
            or (
                config.ftp.enable_for_all_users
                and any(
                    not u.disabled and not u.detached and not ftp_verifier(u) for u in users.users
                )
            )
        ):
            raise RuntimeError("Incomplete activation generation.")
        check_listeners(live)
        ftp = [g for g in policy(config, users, state, plan, retained) if g.kind == "ftp"]
        verify_accounts(ftp)
        try:
            switch(live, retained + ftp)
            atomic_json(
                marker, dict(policy=digest(config.ftp.model_dump()), revision=revision(users))
            )
        except BaseException:
            if not (RUN / "contain").exists():
                switch(live, retained)
            raise
        return sorted(g.user for g in ftp)
