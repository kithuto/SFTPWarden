# Upgrade an existing installation to 1.5

Use `sftpwarden password-manager` for vault operations. In 1.5.1,
`sftpwarden context password-manager` is a temporary alias that prints a
warning to standard error. Update scripts before 1.6 removes the alias.
Check the target with `sftpwarden password-manager status --context NAME`.
Existing vaults and recovery codes remain valid.

The steps below cover the upgrade from a working 1.4.3 installation to 1.5.1.
Check the [support matrix](support-matrix.md) and rehearse the upgrade and
rollback on a disposable copy before scheduling maintenance. Use matching
CLI, runtime, watcher and chart versions for the target installation.

## 1. Record a working baseline

Identify each context, target, provider and schema. Record CLI, watcher,
runtime and chart versions, host key fingerprints, account IDs where present,
numeric owners, groups and representative file checksums. Confirm a fresh
private SFTP login and a denied login for a disabled account. Pause external
writers while taking a [complete backup](recovery.md). Include uploaded
files with `--include-data` and verify restoration in isolation.

Keep the old provider, deployment files, image references, chart and keys
together. Stop if the backup fails, including when a legacy disabled account
retains a key. Preserve its credentials and investigate before conversion.
Older releases may need a verified infrastructure snapshot as well.

## 2. Upgrade the administrative tools

Review the [upgrade procedure](cli/upgrade.md) for all registered contexts.
An ordinary CLI update leaves running servers unchanged. If a watcher update
requires a coordinated deployment, inspect the affected contexts and plan
for interrupted sessions before confirming. Recheck status after any failure.

Review the [password manager](password-manager.md) choice separately for each
context. Existing passwords continue working. Enroll known supported values
or rotate selected passwords after the readers and identity storage are ready.
Declining the manager does not opt out of legacy account ID preparation.

## 3. Deploy compatible readers first

Keep the existing schema, private assignments and FTP disabled during this
step. Schedule a maintenance window. Deployments can disconnect clients.
Removing access in 1.5 also closes affected sessions and active transfers.

| Target | Check before deploying | Verify before continuing |
| --- | --- | --- |
| Local Compose | Confirm project path, image, port and Linux ownership semantics. | Check mounted provider contents, host key and private file ownership after restart. |
| Remote local-sync | Check SSH destination, remote project and outstanding watcher deliveries. | Verify watcher compatibility and delivery of a reviewed provider change. Confirm the remote configuration was preserved. |
| Remote-only | Inspect the authoritative project on the service host. Keep a protected backup there or on the administrator machine. | Verify server-side configuration, account status and access through SSH. Do not upload a local provider copy. |
| Kubernetes manifests | Check cluster, namespace, PVC and current file content. Resolve unverified differences before replacement. | Verify rollout, provider revision, host identity and file persistence after pod replacement. |
| Helm | Check cluster, namespace, release, chart and referenced Secrets. | Verify the installed revision, Service, PVC and access after restart. Keep private inputs out of release history. |

For a managed project, inspect the proposed actions before applying them.

```bash
sftpwarden context current
sftpwarden deploy --dry-run
sftpwarden deploy
sftpwarden health --json
```

Check the running version and repeat both baseline logins. Review every
reader of a shared database, including custom queries. Stop on any delivery
conflict, unexpected host key or change to a private file.

## 4. Check account identities

The preparation step preserves the user schema, credentials and permissions.
It includes disabled and key-only accounts. Legacy YAML waits for a deployed
reader that understands IDs. If a database lacks a column, review the private
backup and permissions before [preparing SQL identity storage](cli/providers.md).
For read-only sources, arrange stable IDs upstream. Recheck pending work after
repair. Confirm normal service before enrolling or rotating a password.

## 5. Adopt optional features separately

You can keep v1 or v2 for private accounts and managed account passwords.
Only proceed to v3 after verifying every reader supports the required features.
Use the [provider migration guide](providers.md#transfer-and-migration)
from the authoritative project. Preview the change and preserve the backup.

```bash
sftpwarden provider schema migrate --to 3 --dry-run
```

After migration, deploy and repeat the private access checks. Deploy an empty
folder definition before [converting existing files](shared-folders.md).
Schedule the conversion separately with a verified full recovery point.
Enable [legacy FTP](legacy-ftp.md) only for clients that require it. Confirm
the intended listener, accounts, shared path and denial of unrelated users.

## If a check fails

Stop further changes, retain the last verified state and inspect the
[recovery runbook](recovery.md). Retry a pending delivery only after checking
the provider revision. Never point an older reader at v3 data. For rollback,
stop writers and access, restore the matching pre-upgrade components in
isolation and reconcile later writes before switching back. Verify the
original host key, ownership, file checksums and denied accounts again.
