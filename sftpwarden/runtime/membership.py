"""Apply a reserved membership plan while new OpenSSH admissions are fenced."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from time import sleep

from sftpwarden.config import SFTPWardenConfig
from sftpwarden.runtime import core, gate
from sftpwarden.runtime.admission import (
    ADMISSION_RETRY_SECONDS,
    admission_barrier,
    terminate_sessions,
    verify_command,
    verify_session_binary,
)
from sftpwarden.runtime.folders import FolderState, managed_home, reserve_folders
from sftpwarden.runtime.lifecycle import read_json
from sftpwarden.runtime.shared_storage import prepare_shared
from sftpwarden.system.commands import run_checked
from sftpwarden.users import ProviderUsers, SFTPUser
from sftpwarden.users.policy import folder_id
from sftpwarden.utils.errors import RuntimeError

VERIFY_BATCH_SIZE = 32
MAX_WORKERS = 4


def group_members(name: str) -> set[str]:
    """Read supplementary membership without inferring access from UID ownership."""
    if core.grp is None:
        raise RuntimeError("Linux group lookup is unavailable.")
    try:
        return set(core.grp.getgrnam(name).gr_mem)
    except KeyError:
        return set()


def check_groups(
    folders: dict[str, FolderState], state: core.RuntimeState, changed: set[str]
) -> None:
    """Reject foreign groups, unexpected primary IDs and unmanaged members."""
    if core.grp is None or core.pwd is None:
        raise RuntimeError("Linux identity lookup is unavailable.")
    primary = {account.pw_gid for account in core.pwd.getpwall()}
    primary.update(account.pw_uid for account in core.pwd.getpwall())
    groups = {g.gr_gid: g.gr_name for g in core.grp.getgrall()}
    for name, folder in folders.items():
        existing = groups.get(folder.gid)
        if folder.gid in primary or (
            existing and (existing != folder.group or name not in state.folders)
        ):
            raise RuntimeError("Conflicting shared group identity.")
        allowed = {n for n, u in state.users.items() if not u.disabled and u.shared_folder == name}
        if group_members(folder.group) - allowed - (changed & state.users.keys()):
            raise RuntimeError("Unmanaged shared group membership.")


def change_login_group(group: str, names: set[str], *, grant: bool) -> None:
    """Publish a complete admission list and verify the resulting membership."""
    members = group_members(group)
    desired = (members | names) if grant else (members - names)
    if desired != members:
        core.run_command(["groupmod", "--users", ",".join(sorted(desired)), group])
        if group_members(group) != desired:
            raise RuntimeError("Admission group update failed.")


def stage_accounts(
    config: SFTPWardenConfig,
    target: dict[str, core.ResolvedUser],
    folders: dict[str, FolderState],
    new_names: set[str],
) -> None:
    """Finish Linux mutations, then verify every account before writing any keys."""
    if core.pwd is None:
        raise RuntimeError("Cannot verify managed account.")
    expected = {}
    for name, item in target.items():
        user = item.spec
        group = (
            folders[folder_id(config, user.shared_folder)].group
            if user.shared_folder and not user.disabled
            else ""
        )
        home = managed_home(config, user)
        expected[name] = (home, group)
        if name not in new_names:
            core.run_command(
                ["usermod", "-G", group, "-d", home, "-s", "/sbin/nologin", "-p", "!", name]
            )
    memberships = gate.supplementary_groups()
    for name, item in target.items():
        home, group = expected[name]
        account = core.pwd.getpwnam(name)
        if (account.pw_dir, account.pw_uid, account.pw_gid) != (
            home,
            item.uid,
            item.gid,
        ) or memberships.get(name, set()) != ({group} if group else set()):
            raise RuntimeError("Account isolation verification failed.")
    if len(target) < 2:
        for item in target.values():
            core.write_authorized_keys(config, item)
        return

    # Each account has a distinct file. Join all writes and fsyncs before
    # starting publication, including on failure.
    def install(item: core.ResolvedUser) -> None:
        core.write_authorized_keys(config, item)

    items = list(target.values())
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for offset in range(0, len(items), VERIFY_BATCH_SIZE):
            list(pool.map(install, items[offset : offset + VERIFY_BATCH_SIZE]))


def publish(config: SFTPWardenConfig, changed: list[core.ResolvedUser]) -> None:
    """Enable only accounts with a staged, verified root."""
    enabled = {u.spec.username for u in changed if not u.spec.disabled}
    if not enabled:
        return
    run_checked(
        ["chpasswd", "--encrypted"],
        input_text="".join(
            f"{u.spec.username}:{core.account_password(config, u.spec)}\n" for u in changed
        ),
        error_type=RuntimeError,
        message="Authentication policy update failed.",
        fallback_suggestion="Repair account policy and retry.",
        private_output=True,
    )
    # sshd -T must see real group membership. Keep the temporary grant inside
    # the barrier and remove it before the supervisor can inspect the next batch.
    group = config.server.group
    active = [item.spec for item in changed if not item.spec.disabled]

    def verify(user: SFTPUser) -> None:
        verify_command(core.SSHD_CONFIG_PATH, user.username, bool(user.shared_folder), group)

    for offset in range(0, len(active), VERIFY_BATCH_SIZE):
        if offset:
            # A nonblocking flock waiter polls. Immediate reacquisition can
            # starve the supervisor across many individually short batches.
            sleep(2 * ADMISSION_RETRY_SECONDS)
        batch = active[offset : offset + VERIFY_BATCH_SIZE]
        names = {user.username for user in batch}
        with admission_barrier():
            try:
                change_login_group(group, names, grant=True)
                if len(batch) == 1:
                    verify(batch[0])
                else:
                    # Join all readers before rolling back even on a failed check.
                    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                        list(pool.map(verify, batch))
            finally:
                change_login_group(group, names, grant=False)
    with admission_barrier():
        try:
            change_login_group(group, enabled, grant=True)
        except BaseException:
            change_login_group(group, enabled, grant=False)
            raise


def apply_membership(
    config: SFTPWardenConfig,
    users: ProviderUsers,
    state: core.RuntimeState,
    plan: core.RuntimePlan,
    *,
    candidate: list[gate.Grant] | None = None,
) -> None:
    """Reserve before effects. Deny obsolete grants before provisioning the next set."""
    names = {action.username for action in plan.actions}
    target = {u.spec.username: u for u in plan.resolved_users if u.spec.username in names}
    missing = names - target.keys()
    for name in missing:
        old = state.users[name]
        user = SFTPUser(
            username=name, disabled=True, detached=bool(old.shared_folder or old.detached)
        )
        target[name] = core.ResolvedUser(user, old.uid, old.gid)
    if missing:
        core.validate_system_accounts([target[name] for name in missing], state)
    folders = reserve_folders(
        config, state, plan.resolved_users, core.used_identity_ids(users, state)
    )
    check_groups(folders, state, names)
    # Validate retained documents against the old owner list before persisting
    # a larger one. A retry must never legitimize an unknown owner.
    if any(folders[name].owners != old.owners for name, old in state.folders.items()):
        prepare_shared(Path(config.server.data_dir), state.folders, inspect=True)
    desired = {u.username for u in users.users}
    previous = state
    pending = core.copy_runtime_state(state)
    pending.pending = True
    pending.folders = folders
    for name, item in target.items():
        pending.users[name] = core.RuntimeUserState(
            item.uid,
            item.gid,
            item.spec.detached,
            None,
            folder_id(config, item.spec.shared_folder) if item.spec.shared_folder else None,
            item.spec.detached,
        )
    path = core.state_path(config)
    pending.save(path)
    with admission_barrier():
        core.ensure_group(config.server.group)
        change_login_group(config.server.group, names, grant=False)
        revoked = {
            u.uid
            for n, u in target.items()
            if n in previous.users
            and (
                u.spec.disabled
                or pending.users[n].shared_folder != previous.users[n].shared_folder
                or (previous.pending and previous.users[n].applied_fingerprint is None)
            )
        }
        terminate_sessions(revoked, read_json(path.parent / "lifecycle.json").get("sshd", {}))
    # Both authenticators require the login group. While it is withdrawn,
    # expensive account and filesystem work needs only the runtime writer lock.
    verify_session_binary()
    for folder in folders.values():
        core.ensure_group(folder.group, folder.gid)
    prepare_shared(Path(config.server.data_dir), folders, inspect=True)
    new = []
    for name, item in target.items():
        if not item.spec.shared_folder and not item.spec.detached and name in desired:
            core.ensure_directories(config, item)
        if not core.user_exists(name):
            new.append(item)
    new_names = {item.spec.username for item in new}
    if new:
        core.create_locked_accounts(config, new, stage_only=True)
        additions: dict[str, set[str]] = {}
        for item in new:
            if item.spec.shared_folder and not item.spec.disabled:
                group = folders[folder_id(config, item.spec.shared_folder)].group
                additions.setdefault(group, set()).add(item.spec.username)
        for group, members in additions.items():
            change_login_group(group, members, grant=True)
    stage_accounts(config, target, folders, new_names)
    publish(config, list(target.values()))
    for name, item in target.items():
        pending.users[name] = replace(
            pending.users[name],
            disabled=item.spec.disabled,
            applied_fingerprint=core.applied_user_fingerprint(item),
        )
    for folder in folders.values():
        folder.pending = False
    pending.pending = False
    pending.fingerprint = plan.fingerprint
    gate.finish(config, pending, candidate)
