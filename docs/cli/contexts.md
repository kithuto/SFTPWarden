# Context Commands

A context is a named environment registered on the operator machine. It tells
SFTPWarden where the project lives, which provider it uses, whether it is local
or remote and how remote sync should work.

See [Choose a context](../operations.md#choose-a-context) to compare local
Compose, the two SSH modes, Kubernetes manifests and Helm.
Changing directories leaves the saved default unchanged.
`context use` selects an installation; `context clear` only clears that
selection. `context remove` is a cleanup operation that can stop a runtime and
delete a project directory. Read its effects before using it.

Registration checks the [password manager](users.md#administrator-password-manager)
at the actual destination. An alias shares that decision. A new destination
offers enrollment by default with the same protected input options as
[`init`](init.md). To register a fresh SSH target for a restore, use
`--skip-checks --no-password-manager` and restore the backup before the first
deploy. This keeps the remote root empty for recovery. Back up the project
and review separate password manager deletion before removing its last root.

Examples below are alternatives. Inspect `context show` before commands that
change an installation.

## `sftpwarden context`

Command group for the context registry. It also exposes dynamic field commands
such as `sftpwarden context root` and `sftpwarden context remote-root`.

```bash
sftpwarden context --help
```

Subcommands:

- `ls`
- `current`
- `use`
- `default`
- `show`
- `add`
- `rename`
- `remove`
- `clear`
- [`password-manager`](users.md#administrator-password-manager)
- dynamic field commands documented under [`sftpwarden context FIELD`](#sftpwarden-context-field)

## `sftpwarden context ls`

Lists registered contexts.

```bash
sftpwarden context ls
sftpwarden context ls --json
```

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--json` | flag | false | Prints the full context registry as JSON. |

### Cleanup Behavior

Before listing, SFTPWarden prunes local contexts whose local project folder was
deleted manually. For remote local-sync contexts, this cleanup is local-only: it
removes stale local registry and watcher traces but does not connect to the
remote host or delete remote files.

Remote-only contexts have no local project folder to prune. Real remote commands
such as `deploy`, `refresh`, `health` or `backup` detect missing remote roots
when they connect.

## `sftpwarden context current`

Prints the active context name.

```bash
sftpwarden context current
```

### Options

No command-specific options.

## `sftpwarden context use`

Sets the active context.

```bash
sftpwarden context use dev
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `name` | Yes | `TEXT` | Existing registered context to make active. |

### Options

No command-specific options.

## `sftpwarden context default`

Explicit form of `sftpwarden context use`.

```bash
sftpwarden context default prod
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `name` | Yes | `TEXT` | Existing registered context to make active. |

### Options

No command-specific options.

## `sftpwarden context show`

Shows one context as JSON.

```bash
sftpwarden context show
sftpwarden context show --name prod
```

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--name` | `TEXT` | active context | Shows a specific registered context. |

## `sftpwarden context add`

Registers an existing local or remote project. A second administrator
inherits the destination's [password manager](../password-manager.md)
policy. If enrollment is pending, the CLI asks for a choice even with
`--yes`. For unattended enrollment, supply both protected paths below
or choose `--no-password-manager`.

```bash
sftpwarden context add dev
sftpwarden context add dev --root ~/sftpwarden-dev
sftpwarden context add prod deploy@example.com:/opt/sftpwarden --root ~/sftpwarden-prod --critical
sftpwarden context add archive deploy@example.com:/opt/sftpwarden --remote-only --critical
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `name` | Yes | `TEXT` | Context name to register. |
| `remote_url` | No | `REMOTE` | Optional `user@host:/path` remote URL. If omitted, SFTPWarden registers a local project. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--root` | `PATH` | `.` for local, `~/sftpwarden-<name>` for local-sync | Directory containing the existing local project. Unused for remote-only. |
| `--provider` | `yaml`, `csv`, `sqlite`, `mysql`, `mariadb`, `postgresql`, `mongodb` | provider from local config or global default for remote | Provider type stored in the registry. |
| `--user` | `TEXT` | parsed from remote URL or SSH default | Remote SSH user. |
| `--port` | `INTEGER` | global SSH default | Remote SSH port. |
| `--remote-root` | `PATH` | global remote root | Explicit remote project root. |
| `--remote-only` | flag | false | Registers a context that has no local project files. |
| `--ssh-key` | `PATH` | SSH default | Explicit SSH key for remote operations and Docker watcher mode. |
| `--watcher` | `auto`, `systemd`, `openrc`, `runit`, `supervisord`, `launchd`, `windows-task`, `docker` | auto when needed | Watcher backend to install or reuse for remote local-sync contexts. |
| `--critical` | flag | false | Marks the context as critical. |
| `--skip-checks` | flag | false | Skips remote prerequisites. With `--no-password-manager`, offline SSH and Kubernetes registration defers the policy check until deployment. |
| `--no-password-manager` | flag | false | Choose verifier-only operation when enrollment is pending. An existing manager keeps its settings. |
| `--master-file` | `PATH` | unset | Read the new master from a private file during enrollment. |
| `--recovery-out` | `PATH` | unset | Write the one-time recovery code to a new file in a protected directory. |
| `--accept-weak-master` | flag | false | Separately accept a weak, nonempty master after review. |
| `--yes`, `-y` | flag | false | Accept ordinary setup and watcher prompts. Enrollment and weak master approval remain separate. |

### When To Use It

Use [`init`](init.md) for a new project. For an existing installation, use
`--root` to register the matching local project or `--remote-only` if its
files live only on the server. Registration never downloads project files.
For a remote project, specify `--provider` if its provider differs from
your default. The SSH prerequisite checks do not detect the provider.
Use a unique name. Reusing one replaces its registry entry.

## `sftpwarden context rename`

Renames a registered context.

```bash
sftpwarden context rename old-name new-name
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `old_name` | Yes | `TEXT` | Existing registered context. |
| `new_name` | Yes | `TEXT` | Replacement context name. |

### Options

No command-specific options.

## `sftpwarden context remove`

Removes the named registration and cleans up project resources. To deselect
the current context without deleting files, use [`context clear`](#sftpwarden-context-clear).
Check the target first.

```bash
sftpwarden context show --name prod
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `name` | Yes | `TEXT` | Registered context to remove. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--yes`, `-y` | flag | false | Skips both removal questions. Remote files are kept unless `--delete-remote` is also present. |
| `--delete-remote` | flag | false | Also stops/removes remote runtime resources and deletes the remote project root for remote contexts. |

### Effects

For a remote context, the following commands are alternatives. Both prompts
default to No. Declining the first cancels removal.

| Command | Prompts | Remote result if you proceed |
| --- | --- | --- |
| `sftpwarden context remove prod` | Confirm local cleanup, then choose whether to remove the remote project. | The second answer determines whether the server is kept or removed. |
| `sftpwarden context remove prod --yes` | None | Keeps the server and its files. |
| `sftpwarden context remove prod --delete-remote` | One prompt about local cleanup. **Yes also authorizes remote deletion.** | Requests Compose shutdown and deletion of the remote directory. |
| `sftpwarden context remove prod --yes --delete-remote` | None | Requests the same destructive cleanup on both machines. |

Review the [cleanup examples and remote path warning](../operations.md#context-cleanup).
Local cleanup preserves directories shared by registered contexts. It skips
directory deletion if the project configuration cannot be verified or its
project name differs from the context name. Check the reported paths.

Protected password manager data or a pending FTP credential batch in a
store being removed can block cleanup even with `--yes`. Back up first and
review the [password manager](../password-manager.md) before retrying.

## `sftpwarden context clear`

Clears the active/default context.

```bash
sftpwarden context clear
```

### Options

No command-specific options.

## `sftpwarden context FIELD`

Reads or updates one field in the active context registry entry. If `VALUE` is
omitted, the command prints the current value. If `VALUE` is supplied, the
command updates the registry field.

```bash
sftpwarden context root
sftpwarden context root ~/sftpwarden-dev2 --yes
sftpwarden context remote-root /opt/sftpwarden-prod --yes
sftpwarden context type remote --remote deploy@example.com:/opt/sftpwarden --yes
sftpwarden context type local --yes
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `FIELD` | Yes | one supported field command | Registry field command, such as `root`, `type` or `remote-root`. |
| `VALUE` | No | YAML-like scalar text | Replacement value. Omit it to read the current value. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | active context | Context entry to read or edit. |
| `--remote` | `REMOTE` | prompt when converting to remote | Remote URL used when changing `type` to `remote`. |
| `--root` | `PATH` | existing root or generated default | Local root used by root moves or type conversion. |
| `--user` | `TEXT` | existing remote user or SSH default | Remote SSH user used by type conversion. |
| `--port` | `INTEGER` | existing or default SSH port | Remote SSH port used by type conversion. |
| `--remote-root` | `PATH` | existing or default remote root | Remote root used by type conversion. |
| `--remote-only` | flag | false | Creates a remote-only registry entry when converting to remote. |
| `--delete-old-root` | flag | false | Deletes the previous local root after copying it during `root` migration. |
| `--yes`, `-y` | flag | false | Accepts prompts for root copy/delete, remote-root updates, type conversion and watcher cleanup. |

### Supported Field Commands

| Command | Registry field | Notes |
| --- | --- | --- |
| `name` | `name` | Renames the context and updates `project.name` in local `sftpwarden.yaml` when present. |
| `type` | `type` | Accepts `local` or `remote`. Type conversion may add or remove remote metadata. |
| `root` | `root` | Copies project files to the new root and updates the registered config path. |
| `config` | `config` | Direct registry config path. Use carefully. |
| `provider` | `provider` | Provider type stored in the registry. |
| `critical` | `critical` | Boolean critical-context flag. |
| `storage` | `storage` | Remote storage mode, normally `local-sync` or `remote-only` depending context type. |
| `watcher-required`, `watcher_required` | `watcher_required` | Boolean flag used by watcher planning. |
| `remote-root`, `remote_root`, `remote.remote_root` | `remote.remote_root` | Remote project root. Updates dependent remote config path. |
| `remote-config`, `remote_config`, `remote.remote_config` | `remote.remote_config` | Remote path to `sftpwarden.yaml`. |
| `ssh-key`, `ssh_key`, `remote.ssh_key` | `remote.ssh_key` | Explicit remote SSH key path. |
| `host`, `remote.host` | `remote.host` | Remote SSH host. |
| `user`, `remote.user` | `remote.user` | Remote SSH user. |
| `port`, `remote.port` | `remote.port` | Remote SSH port. |
| `compose-file`, `compose_file`, `remote.compose_file` | `remote.compose_file` | Remote Compose file path/name. |

### Safety

Changing context registry fields changes how future commands find and operate on
projects. It does not move remote files automatically. After changing fields that
affect deployment, run `sftpwarden deploy` to apply project desired state.
