# User Commands

Use these commands to list accounts, create access or revoke it. Read commands
show provider data; they do not prove that a client can authenticate. For a full
walkthrough, see [Operations](../operations.md#local-runtime).

Commands below show alternative invocations. Replace `prod` with your context
where needed. User listings and individual JSON reports omit both password
verifiers. The v3 `access_preview` in `user show` uses desired settings and
public key fingerprints. It cannot confirm live transport readiness.
Replacing an FTP-only password preserves its scope.

Explicit removal and [reviewed folder operations](../cli-reference.md#shared-folder-maintenance)
check and reconcile the deployed runtime. Other user changes mutate provider data. After a runtime-affecting user change,
SFTPWarden refreshes the runtime automatically unless `--no-refresh` is passed.
For Kubernetes YAML/CSV providers, SFTPWarden saves the local provider file and
prints the deploy/apply/upgrade command to run because the file is copied into
the provider PVC during rollout.

## `sftpwarden users`

Lists users from the selected provider.

```bash
sftpwarden users
sftpwarden users --context prod
sftpwarden users --config ./sftpwarden.yaml
sftpwarden users --json
```

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--config` | `PATH` | none | Reads users through a project config directly. |
| `--json` | flag | false | Lists accounts without password verifiers. Schema v3 also includes access status. |

## `sftpwarden user`

Command group for managing users in mutable providers.

```bash
sftpwarden user --help
```

Subcommands:

- `show`
- `create`
- `update`
- `disable`
- `enable`
- `remove`
- `key`
- [`password`](#administrator-password-manager)
- [`ftp`](#optional-legacy-ftp-preparation)

## `sftpwarden user show`

Shows one user as JSON.

```bash
sftpwarden user show alice
sftpwarden user show alice --context prod
sftpwarden user show alice --config ./sftpwarden.yaml
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | Provider username to read. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--config` | `PATH` | none | Reads through a project config directly. |

## `sftpwarden user create`

Create Alice with an interactively prompted password:

```bash
sftpwarden user create alice
```

Before the first deployment, add `--no-refresh` because no runtime exists yet.
As an alternative for a new account, use its existing public key:

```bash
sftpwarden user create bob --public-key ./bob-key.pub
```

To add a key to Alice after creating her account, use
`sftpwarden user key add alice laptop --public-key ./alice-key.pub`.
See [Named Keys](../named-keys.md) for key generation and verification.

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | New provider username. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--public-key` | `TEXT` | none | Adds an SSH public key. The value can be literal OpenSSH public key text or a path to a public key file. May be passed multiple times. |
| `--password-file` | Path | none | Read from a protected file. Keep it separate from the manager master. |
| `--master-file` | Path | none | Unlock this context for a managed change with a protected file. |
| `--password` | `TEXT` | none | Plaintext password to hash before saving. Avoid shell history exposure in production. |
| `--password-hash` | `TEXT` | none | Precomputed `sha512crypt` hash to store. Treat it as sensitive; command arguments can be visible to other processes. |
| `--shared-folder` | ID | none | Create an account with the deployed v3 folder's inherited path. Existing private trees require conversion. |
| `--upload-dir` | relative path | `upload` | Upload directory inside the user's chroot. Must be a safe relative path. |
| `--comment` | `TEXT` | none | Operator note stored as metadata. It does not affect runtime access by itself. |
| `--uid` | `INTEGER` | auto-assigned | Explicit Linux UID for the runtime user. |
| `--gid` | `INTEGER` | auto-assigned | Explicit Linux GID for the runtime user. |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--no-refresh` | flag | false | Saves provider data but does not refresh the runtime. |

### Notes

If password authentication is allowed and no key is provided, interactive mode
can prompt for a password. Public key values are normalized and validated before
storage.

## `sftpwarden user update`

Use `sftpwarden user update alice --private-folder --dry-run --json` to
review a detached account's new private assignment. Optionally select
`--upload-dir`. Apply separately with `--revision REVISION` or interactive
confirmation. An existing private tree blocks reassignment. The user stays
disabled until explicitly enabled.

Updates an existing provider user. The examples below are independent changes.
`--public-key` replaces the user's key list; use the named-key commands to change
one key without replacing the others. UID/GID changes to retained identities
require a maintenance and ownership procedure; refresh refuses silent renumbering.

```bash
sftpwarden user update alice --comment "Finance inbox"
sftpwarden user update alice --upload-dir inbound
sftpwarden user update alice --public-key ./alice-new.pub
sftpwarden user update alice --uid 12001 --gid 12001
sftpwarden user update alice --disabled
sftpwarden user update alice --enabled
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | Existing provider username. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--public-key` | `TEXT` | unchanged | Replaces the user's public keys. May be passed multiple times. |
| `--password-file` | Path | none | Read from a protected file. Keep it separate from the manager master. |
| `--master-file` | Path | none | Unlock this context for a managed change with a protected file. |
| `--password` | `TEXT` | unchanged | Plaintext password to hash before saving. |
| `--allow-sftp-password` | Flag | false | Promote an FTP-only password after review. SSH policy still applies. |
| `--private-folder` | Flag | false | Assign a new private root to a detached user. |
| `--dry-run`, `--json` | Flags | false | Preview a private assignment and request structured output. |
| `--revision` | Text | none | Bind assignment to the reviewed revision. |
| `--password-hash` | `TEXT` | unchanged | Replacement precomputed password hash. |
| `--upload-dir` | relative path | unchanged | Replacement upload directory. |
| `--comment` | `TEXT` | unchanged | Replacement operator note. Comment-only changes do not refresh runtime. |
| `--uid` | `INTEGER` | unchanged | Replacement explicit UID. |
| `--gid` | `INTEGER` | unchanged | Replacement explicit GID. |
| `--disabled` / `--enabled` | flag pair | unchanged | Disables or enables the whole user. |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--no-refresh` | flag | false | Saves provider data but skips automatic runtime refresh. |

## `sftpwarden user disable`

Disables an entire user. After successful refresh, new password and key logins
are denied. The 1.5 runtime also ends affected sessions on
[revocation](../named-keys.md#revocation-and-expiry).

```bash
sftpwarden user disable alice
sftpwarden user disable alice --context prod
sftpwarden user disable alice --no-refresh
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | Existing provider username. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--no-refresh` | flag | false | Saves provider data but skips automatic runtime refresh. |

## `sftpwarden user enable`

Enables a disabled user.

```bash
sftpwarden user enable alice
sftpwarden user enable alice --context prod
sftpwarden user enable alice --no-refresh
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | Existing provider username. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--no-refresh` | flag | false | Saves provider data but skips automatic runtime refresh. |

## `sftpwarden user remove`

Removes a user from the provider and retains files by default. Choose one
of the following commands. Only the last one erases the private root.

```bash
sftpwarden user remove alice
sftpwarden user remove alice --yes
sftpwarden user remove alice --delete-files --yes
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `username` | Yes | `TEXT` | Existing provider username to remove. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Selects a registered context. |
| `--yes`, `-y` | flag | false | Accepts the removal confirmation prompt. |
| `--no-refresh` | flag | false | Skips the optional refresh. Deployed accounts still require verified revocation. |
| `--delete-files`, `--force-delete-files` | flag | false | Permanently deletes the user's verified private root after removing the provider entry. |

### Safety

Both deletion flags are irreversible and restricted to verified private roots.
Shared, detached and ambiguous targets are rejected before the provider changes,
including with `--yes` and `--no-refresh`. For deployed projects, explicit
removal closes admission and terminates the user's sessions even when
`sync.disable_missing_users` is false. If the deployment cannot be verified,
recover connectivity before retrying. Undeployed private projects can remove
their local files. To erase retained shared data, use the separate
[folder retirement procedure](../cli-reference.md#shared-folder-maintenance).

## Administrator password manager

Follow [Manage issued passwords](../password-manager.md) for enrollment,
interrupted batches and device cleanup. Review [the upgrade guide](../upgrading-to-1.5.md)
before changing a legacy installation.

Use `sftpwarden password-manager` to manage the encrypted store and
`sftpwarden user password` to work with one account. Both use the active
context by default. Add `--context NAME` or `-c NAME` to a command to target
another context without changing the active one. The destination administrator needs
access to the private store and a valid unlock method. An SFTP login or
database password alone grants no access. Each user has one password scope.
An account password can also serve FTP when selected. An FTP-only password
cannot authenticate SFTP. All [account management operations](../providers.md#account-identity-in-all-user-schemas)
work with v1 and v2 account passwords. Only v3 supports FTP-only scope.

**Compatibility in 1.5.1.** The temporary alias `sftpwarden context password-manager`
prints a warning to standard error. From 1.6, use only `sftpwarden password-manager`.

| Command | Effect |
| --- | --- |
| `sftpwarden password-manager status --json` | Read the destination, enrollment, retained entry count, revision and pending operations. |
| `sftpwarden password-manager resolve-batch --dry-run` | Review interrupted FTP issuance. Keep matching records. Discard only unresolved and unpublished proposals after supplying `--confirm-context NAME --revision REVISION`. Unlock only for a partial merge, interactively or with `--master-file PATH`. This does not change logins or release FTP access. |
| `sftpwarden password-manager enable` | Create the store or reopen a sealed one with its existing master. |
| `sftpwarden password-manager disable` | Seal encrypted entries and withdraw device grants. Password updates continue through the provider. |
| `sftpwarden password-manager unlock` | Check the master for this operation. Add `--remember` for 15 minutes using the optional `devices` extra and a supported OS keyring. |
| `sftpwarden password-manager devices` | List live grant IDs and expiration timestamps. |
| `sftpwarden password-manager revoke-device ID` | Withdraw one grant at the destination. |
| `sftpwarden password-manager lock` | Withdraw this workstation's grants. |
| `sftpwarden password-manager change-master` | Confirm a new master twice, re-encrypt the entries and replace the recovery code. |
| `sftpwarden password-manager replace-code` | Use the current master to replace a lost code and re-encrypt the store. |
| `sftpwarden password-manager recover` | Use the current code once to set a new master and issue a new code. |
| `sftpwarden password-manager reset --dry-run` | Preview irreversible replacement with an empty manager after losing both secrets. |
| `sftpwarden password-manager delete --dry-run` | Preview removal of the live store. This leaves the manager off. |

Reset and delete require a fresh preview followed by the same command without
`--dry-run` and with `--confirm-context NAME --revision REVISION`. They preserve
existing logins. Review the [recovery procedures](../recovery.md#password-manager-recovery)
before either operation.

| Account command | Effect |
| --- | --- |
| `sftpwarden user password status alice --json` | Inspect availability, scope, last managed change and separate delivery state. |
| `sftpwarden user password show alice` | Unlock and confirm one account on a private terminal. Avoid recorded terminals. Pipes, redirection and batch output are refused. |
| `sftpwarden user password enroll alice` | Verify a known SHA-512 crypt password and store it without rotating it. |
| `sftpwarden user password generate alice` | Assign a first randomly generated account password. Retrieve it with a separate confirmed show operation. |
| `sftpwarden user password rotate alice` | Review replacement and enter the new password twice. Use `--generate` for a random replacement. Coordinate reconnection with the client. |
| `sftpwarden user password resume alice` | Reconcile interrupted publication against the original and expected provider revisions. Resolve a divergent edit before retrying. |

For `user create` and `user update`, prefer interactive collection or a
private `--password-file PATH`. Use a separate `--master-file PATH` for
unattended unlock. Legacy `--password` and `--password-hash` arguments may be
visible in process listings and shell history. A supplied hash alone cannot
populate the manager. A verifier change outside the manager, including while
sealed, makes any prior value unavailable. Follow the normal refresh or
deployment workflow after a password change. Check delivery before relying
on the new value.

A manager is shared by administrators of one context. A second context
using the same database still has a separate manager. Keep the one-time
code outside ordinary backups. Inspect and revoke remembered devices when
access changes. Disabling preserves encrypted entries. Permanent deletion
does not erase older backups. See [setup](init.md) for unattended enrollment
and [upgrade](upgrade.md) for populating existing accounts.

## Optional legacy FTP preparation

SFTP remains recommended. Review [client and network requirements](../legacy-ftp.md). Configure the [transport](../configuration.md#optional-ftp-transport)
and deploy explicitly. A saved preference cannot start the
[optional runtime listener](../security.md#legacy-ftp-in-the-15-runtime).
Preview, apply and status output warn when the selected transport is plain FTP.

| Command | Effect |
| --- | --- |
| `sftpwarden user ftp show alice` | Inspect desired selection and the deployed global choice when available. |
| `sftpwarden user ftp enable alice` | Reuse a supported verifier or collect a hidden FTP-only password twice. |
| `sftpwarden user ftp disable alice` | Clear the individual flag. An enabled global selection still applies. |
| `sftpwarden config ftp.enable_for_all_users true --dry-run --json` | Review active accounts, missing credentials, transport and blockers without writing. |
| `sftpwarden user update alice --allow-sftp-password` | Explicitly promote an FTP-only password after review. Deployed SSH policy must also permit password login. |

Remove `--dry-run --json` to prepare a global request interactively.
Unpublished passwords stay outside the active provider. Set the global
value to `false` to cancel the batch while preserving individual choices.
The selection never enables plaintext transport implicitly. Plain FTP
exposes credentials and data in transit.


Check `user ftp show alice --json` for the requested selection, deployed
global switch, effective grant and delivery status. An unverified runtime
reports unknown access. Deploy a pending transport, endpoint or global
change before granting access on a live listener. Denials remain available.
A listener can stay provisioned with zero admitted users.

On initial global activation, the CLI verifies restricted startup, publishes
the complete reviewed provider and checks admission before completing the
password manager operation. SSH and Kubernetes may restart twice. Retry
`deploy` after an interrupted activation. If the provider changed, review
the selection again. Provision missing credentials upstream for shared
databases or remote-only sources. Keep credentials out of watcher inputs
until the project is ready for publication.
