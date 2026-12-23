# Init Commands

Start here when creating a project. For installation and the first password-based
connection, use [Getting Started](../getting-started.md).

For a new project, run `init` in an empty directory. YAML is the built-in
default. `--provider` overrides the environment or global default for this
project. [Compare deployment options](../operations.md#choose-a-context).

## `sftpwarden init`

In the 1.5 CLI, accept the default to enable the context
password manager. Enter the master twice and save the one-time recovery
code outside project backups. Weak masters trigger a separate confirmation.
Decline to use verifiers alone. Registering an existing project through
`context add` preserves its choice.

Examples with `--yes` alone still require a terminal for the manager choice.
For unattended setup use private files supplied by your secret manager.
Choose an unused recovery destination. Never place either file in project
data, runtime state, source control or a watched directory.

```bash
sftpwarden init partner --yes --master-file /private/partner.master --recovery-out /private/partner.recovery
sftpwarden init isolated --yes --no-password-manager
```

`--yes` cannot choose a password policy or accept a weak master.
Unattended weak masters require `--accept-weak-master`. Empty values are
rejected. With `--skip-checks --no-password-manager`, offline SSH and cluster
preparation defers the destination check until connected deployment.

Creates a SFTPWarden project and registers it in the local context registry. It
can create local Compose projects, remote local-sync projects, remote-only
context entries, Kubernetes manifest projects and Helm projects.

For new projects, `init` writes `sftpwarden.yaml`, creates empty provider
storage, writes deployment files when the target is Compose and selects the new
context as the active context.

The following commands are alternatives. Database examples require the named
environment variable and initialized database access. Remote-only examples require
an existing remote project; they register it without creating its files.

```bash
sftpwarden init dev --yes
sftpwarden init demo --user-schema 1 --yes
sftpwarden init prod --provider postgresql --dsn '${SFTPWARDEN_POSTGRES_DSN}' --create-table
sftpwarden init prod --remote deploy@example.com:/opt/sftpwarden --critical
sftpwarden init archive --remote deploy@example.com:/opt/sftpwarden --remote-only --critical
sftpwarden init prod --deploy kube --namespace sftpwarden --yes
sftpwarden init prod --deploy helm --namespace sftpwarden --yes
```

### Arguments

| Argument | Required | Value | What it means |
| --- | --- | --- | --- |
| `context_name` | No | `TEXT` | Context/project name to create. If omitted, interactive mode asks for it. The positional value `remote` is accepted for remote init compatibility. |

### Options

| Flag | Value | Default | What it does |
| --- | --- | --- | --- |
| `--context`, `-c` | `TEXT` | none | Context name used by remote init compatibility mode. For normal init, prefer the positional `context_name`. |
| `--provider` | `yaml`, `csv`, `sqlite`, `mysql`, `mariadb`, `postgresql`, `mongodb` | environment/global default, then `yaml` | Selects the user provider type stored in `sftpwarden.yaml`. |
| `--root` | `PATH` | current directory | Local project root to initialize or register. |
| `--remote` | `REMOTE` | none | Creates a remote context from `user@host:/path`. Mutually exclusive with `--remote-url`. |
| `--remote-url` | `REMOTE` | none | Compatibility alias for a remote URL. Mutually exclusive with `--remote`. |
| `--dsn` | `DSN` | none | Database URL for SQL and MongoDB providers. Required with `--yes` for external database providers. |
| `--query` | `TEXT` | provider default | Custom SQL read query for SQL providers. Use only when the table shape is managed outside SFTPWarden. |
| `--table` | `TEXT` | `sftp_users` | SQL users table name for MySQL, MariaDB, PostgreSQL and SQLite. |
| `--collection` | `TEXT` | `sftp_users` | MongoDB collection name. |
| `--user-schema` | `1`, `2` or `3` | `3` | Select legacy public keys, named keys or named keys with explicit access policy. |
| `--deploy`, `-d` | `compose`, `kube`, `helm` | `compose` | Deployment target stored in `sftpwarden.yaml`. `kube` means Kubernetes manifests. `helm` means Helm mode. |
| `--namespace` | `TEXT` | `sftpwarden` for Kubernetes targets | Kubernetes namespace for `--deploy kube` or `--deploy helm`. Invalid for Compose projects. |
| `--create-namespace` / `--no-create-namespace` | flag pair | prompt or create with `--yes` | Controls whether a missing Kubernetes namespace is created during init. |
| `--create-table` / `--no-create-table` | flag pair | prompt or create with `--yes` | Controls whether missing SQL tables or MongoDB storage are created during init. |
| `--host` | `TEXT` | prompt in remote mode | Remote SSH host used when no compact remote URL is supplied. |
| `--user` | `TEXT` | local SSH default | Remote SSH username used when building remote settings. |
| `--port` | `INTEGER` | global default, normally `22` | Remote SSH port. |
| `--remote-root` | `PATH` | global default, normally `~/sftpwarden` | Project root on the remote host. |
| `--ssh-key` | `PATH` | SSH default | Explicit SSH private key path for remote contexts and Docker watcher mode. |
| `--watcher` | `auto`, `systemd`, `openrc`, `runit`, `supervisord`, `launchd`, `windows-task`, `docker` | auto when needed | Watcher backend to install or reuse for remote local-sync contexts. |
| `--remote-only` | flag | false | With `--remote`, register an existing server project locally without creating a local project copy. |
| `--skip-checks` | flag | false | Skips remote and Kubernetes prerequisite checks. Offline preparation also requires `--no-password-manager`. Enrolling the manager requires a connection. |
| `--critical` | flag | false | Marks the context as critical so destructive or deployment commands ask for confirmation. |
| `--no-password-manager` | flag | false | Choose verifier-only operation for the context. |
| `--master-file` | Path | unset | Read the master from a protected file in unattended setup. |
| `--recovery-out` | Path | unset | Create a private recovery file at a new path in a protected directory. Required for unattended enrollment. |
| `--accept-weak-master` | flag | false | Accept a weak nonempty master after separate review. |
| `--yes`, `-y` | flag | false | Accepts ordinary setup defaults. Manager enrollment and weak master approval remain separate. For production-like names without `--critical`, also accepts creating the context as non-critical. |

Use `--critical` for installations where confirmation is required. `--yes`
accepts defaults, including a non-critical context if `--critical` is omitted.

### Behavior By Target

| Target | What `init` creates |
| --- | --- |
| Local Compose | Local project files, provider storage, `docker-compose.yml`, context registry entry, active context. |
| Remote local-sync | Local editable project, remote context metadata, optional watcher setup, active context. |
| Remote-only | A registry entry without a local project copy. Manager enrollment writes to the remote host. With `--skip-checks --no-password-manager`, the policy is checked on the first connected deployment. |
| Kubernetes manifests | Local project plus Kubernetes deployment settings. The namespace is checked or created unless checks are skipped. |
| Helm | Local project plus Helm deployment settings. The namespace is checked or created unless checks are skipped. |

### Database Storage

For SQL and MongoDB providers, `init` checks whether the configured table or
collection exists. If it is missing, interactive mode asks whether to create it.
With `--yes`, SFTPWarden creates it unless `--no-create-table` is provided.

Without `--dsn`, interactive SQL setup asks for host, port, database, username
and password. Interactive MongoDB setup asks for its DSN. For repeatable setups,
pass an environment reference as shown above and provide its value through your
secret-management workflow.

When schema v2 or v3 is selected for SQL providers, storage creation includes
the table needed for named keys.

### When To Use It

Use `init --remote` for a new local-sync project. In 1.5 it creates local
files and does not import the project from the SSH host. Use a new destination.
If the files exist only on the server, use
[`context add --remote-only`](contexts.md#sftpwarden-context-add) or the
[remote-only init example](../operations.md#register-a-remote-only-project).
