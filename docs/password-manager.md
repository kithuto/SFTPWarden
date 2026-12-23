# Manage issued passwords

Use this guide on a trusted administrator workstation. Start by checking the
selected context. An administrator with access to the destination and an
unlock method can read a managed password. Use a private, unrecorded terminal.

```bash
sftpwarden context current
sftpwarden password-manager status --json
sftpwarden user password status alice --json
```

The first status describes the store. The second describes one account,
its password scope and delivery. A current entry means the stored value
matches the provider. Check delivery and actual access separately. Disabled
or detached accounts cannot sign in even when the manager retains a password.

To inspect another installation for one command, use `--context` or `-c`.
Both examples target a registered context named `prod` and leave the active
context unchanged.

```bash
sftpwarden password-manager status --context prod
sftpwarden user password status alice -c prod
```

## Set up one context

Accept the default manager choice at installation or upgrade. Type the
master password twice. Choose a long, unique passphrase. An empty value is
invalid and a weak value requires separate confirmation. Save the one-time
recovery code immediately outside project files and ordinary backups.
If you decline, SFTPWarden keeps only login verifiers for new passwords.
Use `sftpwarden password-manager enable` to enroll later.

For automation, supply a private master file and a new protected recovery
destination, or explicitly opt out. See [unattended installation](cli/init.md).
An unattended upgrade with missing inputs leaves enrollment pending.
General confirmation cannot accept a weak master or make this choice for you.

Administrators of the same destination share the encrypted vault, including
when working over SSH. Kubernetes and Helm use a separate administrative
Secret with a size limit. Verify permissions, storage capacity and the
destination before retrying a failed write. A second context using the same
SQL database has its own vault. Never mount either vault into the runtime
or watcher. Database credentials do not unlock managed passwords.

## Choose the right account operation

| Situation | Action |
| --- | --- |
| The password is current | Run `sftpwarden user password show alice`, unlock and confirm the named account. |
| You know a legacy password | Use `sftpwarden user password enroll alice` to verify it against a supported SHA-512 crypt verifier. |
| Only the verifier is available | Coordinate a replacement with the client. A verifier cannot recover the original value. |
| No password exists | Use `sftpwarden user password generate alice` for a first account password. Check SSH policy first. |
| The password needs replacing | Run `sftpwarden user password rotate alice` and enter the new password twice, or add `--generate`. |
| An external change made the entry stale | Check the account identity, then enroll the known value or rotate it. Never distribute the previous value. |

After issuing a password, inspect status again and follow the
[delivery instructions](configuration-effects.md). Verify a fresh connection
before handing over access through an approved private channel. Displaying
a password requires a terminal and a separate confirmation. Do not pipe,
redirect, record or paste the result into a ticket.

Schemas v1 and v2 support account passwords. In v3, enabling legacy FTP for
a key-only user requests an FTP-only password. It cannot authenticate to
SFTP. See [legacy access](legacy-ftp.md) before changing scope.

## Finish an interrupted change

For a single account, check status and run
`sftpwarden user password resume alice`. SFTPWarden checks the provider
before confirming or discarding a proposed change. If a newer edit conflicts,
review it with the other administrator before retrying.

For a pending global FTP activation, verify the project and run
`sftpwarden deploy` to continue the same operation. If the original plan no
longer applies, inspect the batch from its original administrative project.

```bash
sftpwarden password-manager resolve-batch --dry-run --json
```

Check the context and each list. Committed entries match the account and
verifier. Unpublished entries still match their original source. Conflicts
require investigation, including any removed or recreated account.
When only part of the encrypted batch matches, `requires_unlock` is true.
Unlock at confirmation or supply a protected `--master-file` to authenticate
the merged records. A complete matching batch retains its original protection.
Revocation remains available while the manager is locked.

**Discarding a proposal is irreversible.** If the unmatched values are no
longer needed, replace NAME and REVISION with the reviewed values.

```bash
sftpwarden password-manager resolve-batch --confirm-context NAME --revision REVISION
```

This keeps matching records and discards the remaining proposals. It does
not edit accounts, open FTP or revoke access. Review again if either
revision changed. Check password status for every affected account. Rotate
only the passwords that require replacement. A separate deployment is
required to apply a changed transport or global selection.

## Lock a workstation or pause capture

Unlock applies to one operation by default. With the optional `devices`
extra and a supported native keyring, use
`sftpwarden password-manager unlock --remember` for up to 15 minutes.
Each use requires a live grant. Use `lock` on this workstation or list
`devices` and run `revoke-device ID` to withdraw a grant at the destination.

Revocation blocks use immediately. Local keyring deletion can wait until
the device next checks the manager with its keyring available. An older
client may have left entries without local tracking information. Review
those entries in the operating system keyring before manual removal.

Use `sftpwarden password-manager disable` to seal the store.
This keeps encrypted records and stops capture and disclosure. Changes made
while sealed can make stored passwords stale. Re-enable with the original
master, then check each affected account. Permanent deletion is separate.

## Recover or replace the master

Take a verified [protected backup](recovery.md#password-manager-recovery)
before maintenance. Archives retain their original protection. Keep the
master and recovery code separately. Device grants are excluded.

- With the current master, use `change-master` to replace it or
  `replace-code` to replace a lost recovery code.
- With only the recovery code, use `recover`. Choose and confirm a new master.
  Store the replacement code immediately. Previous grants and codes expire.
- With neither, preview `sftpwarden password-manager reset --dry-run`.
  **Reset loses access to stored values.** Confirm the context and revision
  only after reviewing the inventory. Save the new code and rotate selected
  accounts. Existing logins remain unchanged until you rotate them.
- To remove the live vault permanently, review `delete --dry-run` separately.
  Protect retained backups according to your retention policy.

After recovery, verify the context, account identities and delivery before
revealing any value. See the [complete command reference](cli/users.md#administrator-password-manager)
for confirmation options and [upgrade steps](upgrading-to-1.5.md) for old projects.
