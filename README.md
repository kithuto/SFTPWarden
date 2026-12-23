<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/_static/logo-sftpwarden-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/_static/logo-sftpwarden-light.svg">
    <img
      src="https://raw.githubusercontent.com/kithuto/SFTPWarden/main/docs/_static/logo-sftpwarden.png"
      alt="SFTPWarden - Container-native SFTP management"
      width="760"
    >
  </picture>
</p>

<p align="center">
  Run an SFTP server in a container and manage its users from the command line.
</p>

<p align="center">
  <a href="https://www.bestpractices.dev/projects/18485">
    <img src="https://www.bestpractices.dev/projects/18485/badge" alt="OpenSSF Best Practices">
  </a>
</p>

SFTPWarden helps you set up a server for transferring files over SSH, control who
can connect and keep user files and server identity across container
replacements. OpenSSH handles the file transfers; SFTPWarden manages the users,
configuration and deployment.

**Keep SFTP users in sync automatically.** Add or update accounts through the CLI
or directly in your YAML file, database or other configured provider. SFTPWarden
applies the user changes available to the running server, so you can grant access
whenever it is needed without rebuilding the image or restarting the server.
See [automatic user synchronization](docs/operations.md#automatic-user-synchronization)
for timing and deployment-specific delivery.

Use it for a team upload server, an automated file exchange or a local SFTP
environment for development. Start with Docker Compose and a YAML file of users.
Remote servers, database-backed users and Kubernetes are available when your
environment needs them.

This guide covers **SFTPWarden 1.5.0**. Check the
[support matrix](docs/support-matrix.md) before upgrading an existing server.
The [1.5 upgrade guide](docs/upgrading-to-1.5.md) explains when to update the
runtime and watcher and how to bring existing accounts into the password manager.

## Table of Contents

- [Key Features](#key-features)
- [Installation](#installation)
- [Shell Autocomplete](#shell-autocomplete)
- [Quick Start](#quick-start)
- [Deployment Choices](#deployment-choices)
- [Project Files](#project-files)
- [User Management](#user-management)
- [Providers](#providers)
- [Operations](#operations)
- [Updating](#updating)
- [Backup and Restore](#backup-and-restore)
- [Security](#security)
- [Documentation](#documentation)
- [Roadmap](#roadmap)
- [Contributing](#contributing)

## Key Features

- **User synchronization and migration.** Keep accounts in sync automatically
  with a file or database. Preview changes before you
  [copy accounts between providers](docs/providers.md#transfer-and-migration).
- **Private and shared folders.** Each account starts in a private SFTP chroot.
  [Share an existing folder](docs/shared-folders.md) with a team while keeping
  a separate login for each member.
- **Built-in password manager.** Generate, retrieve and rotate passwords you
  issue to users. Each context has its own optional
  [encrypted vault](docs/password-manager.md). Revealing a password requires
  an unlocked vault and confirmation for that account.
- **Named SSH keys.** Rotate or expire keys per device or integration. When
  the server [revokes a key](docs/named-keys.md#revocation-and-expiry), it closes
  active sessions that used it without revoking the user's other keys.
- **Persistent files and server identity.** Keep uploads, host keys and
  operational state across container replacements. Include private and shared
  files in a [backup](docs/recovery.md) with `--include-data`.
- **One CLI for multiple servers.** Switch between named contexts to manage
  SFTPWarden locally, on [remote Docker hosts over SSH](docs/operations.md#remote-deploy)
  or on Kubernetes with manifests or Helm.

SFTP is recommended. [FTP and explicit FTPS](docs/legacy-ftp.md) are disabled
by default. For legacy clients, enable one of them with the same folders and
permissions as SFTP. Transfer accounts have no shell or web portal.

## Installation

You need Python **3.11 or newer**. The quick start also needs a running Docker
engine with **Compose v2**, plus the OpenSSH `sftp` and `ssh-keygen` clients.

Install the latest published release and check the CLI version.

```bash
python -m pip install sftpwarden
sftpwarden --version
```

For development from source, see
[Contributing](docs/contributing.md#install-from-source).

YAML, CSV and SQLite need no additional provider dependencies. For an external
database, see the [provider guide](docs/providers.md).

## Shell Autocomplete

Run `sftpwarden --install-completion`, then open a new terminal. Shell completion
helps you find commands and options as you type.

<a id="5-minute-quick-start"></a>

## Quick Start

This example creates a local server accessible only from your own machine.
Use a new directory and context name. During setup, choose
whether to enable the [context password manager](docs/cli/init.md) and save
its recovery code if enabled. Choose Alice's login password separately.
The manager supports account passwords on v1, v2 and v3. For an existing
database, check [identity storage](docs/providers.md#account-identity-in-all-user-schemas).

```bash
mkdir ~/sftpwarden-demo
cd ~/sftpwarden-demo
sftpwarden init demo --yes
sftpwarden config server.host 127.0.0.1
sftpwarden user create alice --no-refresh
sftpwarden deploy
```

Connect with Alice's password:

```bash
sftp -P 2222 alice@127.0.0.1
```

On your first connection, [verify the server fingerprint](docs/getting-started.md#connect-and-transfer-a-file)
before accepting it. Use the `upload/` directory for files and `bye` to disconnect.

YAML is the default user provider. You can choose another with `--provider` or
change the [global default](docs/getting-started.md#create-a-first-project).
For a complete first transfer and the recommended SSH key setup, follow
[Getting Started](docs/getting-started.md).

## Deployment Choices

Choose where the server runs independently of where you store user accounts.
Docker Compose is the default. [Compare contexts](docs/operations.md#choose-a-context)
to see where to edit files and how to apply changes.

| Model | Choose it when | Guide |
| --- | --- | --- |
| Local Compose | You administer Docker on the same machine as the CLI. Useful for learning and single-host installations. | [Local runtime](docs/operations.md#local-runtime) |
| Remote local-sync | You keep project files on your workstation and deploy them over SSH. | [Create a local-sync project](docs/operations.md#create-a-local-sync-project) |
| Remote-only | The project already exists on the server. You edit files there and run operational commands over SSH. | [Register a remote project](docs/operations.md#register-a-remote-only-project) |
| Kubernetes / Helm | You already operate a cluster and want to deploy through manifests or a chart. | [Kubernetes deployment](docs/operations.md#kubernetes-deploy) |

## Project Files

The project directory holds `sftpwarden.yaml` (settings), a user provider and
generated deployment files. For local Compose, `data/` holds uploads,
`host_keys/` preserves server identity and `state/` preserves runtime state.

These files have different roles. A user provider stores accounts and
credentials; it does not store uploaded documents.
[Getting Started](docs/getting-started.md#create-a-first-project) explains the
layout before and after the first deploy.

## User Management

With the demo running:

```bash
sftpwarden user create bob
sftpwarden users
sftpwarden user show bob
```

The create command asks for Bob's password and normally applies his access
immediately. You can also edit the active provider directly: automatic
synchronization is enabled by default and its periodic interval is 60 seconds.
Use the provider's supported format; passwords stored there must be hashes.

On a deployed server, removing an account revokes access and closes its sessions.
Files are retained by default. Account removal cannot erase shared files.
See the [user command reference](docs/cli/users.md) for updates, disablement,
removal and deployment-specific behavior.

### Password Manager

If you enabled the password manager, check whether it has Bob's current
password before sharing it with him. These commands show status only.

```bash
sftpwarden context password-manager status
sftpwarden user password status bob
```

The manager cannot recover an original password from a hash. For an existing
account, [enroll a known password or rotate it](docs/password-manager.md#choose-the-right-account-operation).

### User Schemas and Named Keys

New projects use schema v3 with named keys, rotation and expiry. Accounts stay
private by default. Existing v1 and v2 projects keep their schema. You do not need to choose a
schema to complete the quick start.

See [Named Keys](docs/named-keys.md) when you need to manage several credentials
for one account or migrate an existing provider.

## Providers

A provider is the file or database that stores the SFTP accounts.

| Need | Provider options |
| --- | --- |
| Start with an editable file | YAML |
| Exchange tabular user records | CSV |
| Keep accounts in a local database file | SQLite |
| Connect to an existing database service | MySQL, MariaDB, PostgreSQL, MongoDB |

Start with YAML if you have no existing database requirement. The
[provider guide](docs/providers.md) covers dependencies, formats, capabilities,
concurrent edits and migration.

## Operations

User synchronization runs automatically by default. Deploy applies project
settings; refresh lets you request a user update without waiting:

| Change | Apply it with |
| --- | --- |
| Project settings, such as the published port | `sftpwarden deploy` |
| User data already visible to the running server | Automatic synchronization or `sftpwarden refresh` to apply it now |

The remote watcher delivers editable user provider files; it does not deploy
project configuration. Kubernetes YAML/CSV user changes need a deploy to deliver
the file to the cluster.

Follow [Configuration](docs/configuration.md#change-the-local-sftp-port) for a
complete port-change example or [Operations](docs/operations.md) for deployment,
synchronization, health and troubleshooting.

## Updating

Check releases with `sftpwarden upgrade --check`, preview with `--dry-run`, then
run `sftpwarden upgrade` to update the CLI and installed watcher. Servers keep
their current version until `sftpwarden deploy --context NAME` applies the update.
Take a verified backup before maintenance. Upgrade readers before migrating
to schema v3. Revoking access on 1.5 closes affected sessions and can
interrupt transfers. To populate the password manager, enroll known passwords
or coordinate a rotation with each client.

If the new watcher is incompatible with a deployment, upgrade warns before making
changes and asks permission to deploy **all contexts**, which may interrupt
transfers. See the [update guide](docs/cli/upgrade.md), including the one-time
installer update needed by CLIs older than 1.4.0.

## Backup and Restore

Backups can preserve configuration, users, server identity and runtime state.
Use `--include-data` on both backup and restore for private and shared files. Archives may contain
secrets and must be protected accordingly.

Follow the [recovery guide](docs/recovery.md) to choose a capture and restore
procedure for your deployment. A usable recovery includes checking access,
uploaded files and server identity after activation.

## Security

The quick start binds to `127.0.0.1` for local access. Before making a server
available to other machines, review authentication, network exposure, host keys
and backups in the [security guide](docs/security.md).

SFTP users have restricted directories, but you remain responsible for the
Docker host, credentials and persistent storage. Keep private keys and backups
out of source control.

## Documentation

| I want to… | Read |
| --- | --- |
| Set up a server and transfer my first file | [Getting Started](docs/getting-started.md) |
| Understand and change settings | [Configuration](docs/configuration.md) |
| Know how a change becomes active | [Configuration Effects](docs/configuration-effects.md) |
| Choose account storage | [Providers](docs/providers.md) |
| Generate, retrieve or rotate a password | [Password Manager](docs/password-manager.md) |
| Give several users access to the same files | [Shared Folders](docs/shared-folders.md) |
| Rotate or expire SSH keys | [Named Keys](docs/named-keys.md) |
| Deploy and administer an environment | [Operations](docs/operations.md) |
| Recover or upgrade an installation | [Recovery](docs/recovery.md) |
| Review security responsibilities | [Security](docs/security.md) |
| Look up commands and options | [CLI Reference](docs/cli-reference.md) |

The documentation uses Sphinx. Build instructions are in
[Contributing](docs/contributing.md#documentation).

## Roadmap

These are planned capabilities. See the [changelog](CHANGELOG.md) for release
history and the longer future roadmap.

### v1.6 - Remote Administration, Audit, Sessions and Maintenance

Find existing servers or create projects from the local CLI. Manage files
on the server with remote-only or import them into a local-sync workspace.
Review upgrades, investigate transfers, disconnect sessions and pause access
for one user, a folder or the entire deployment.

### v1.7 - Security and Client Trust

Manage trusted keys, security profiles, source networks, connection limits
and temporary blocks.

## Contributing

Bug reports, documentation improvements, examples and code contributions are
welcome. Create a branch from `dev` and open normal pull requests against `dev`.

- [Contribution workflow](CONTRIBUTING.md)
- [Development setup and validation](docs/contributing.md)
- [Report a vulnerability](SECURITY.md)
- [Code of conduct](CODE_OF_CONDUCT.md)

SFTPWarden is licensed under the [MIT License](LICENSE).
