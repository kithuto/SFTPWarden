# Share an SFTP folder

Alice and Bob need separate credentials for the same files. Carol must keep
a private inbox. Use one schema v3 folder for Alice and Bob. Each member can
read, replace and delete the other's files. Keep separate folders if either
account needs read-only access. No FTP listener is required.

## Prepare the project

Start with a [working private SFTP project](getting-started.md). Use a
disposable context for this exercise. Alice already has files under
`/upload` and Bob has no account yet. Have Carol's and Bob's public keys
ready on the administrator's machine. Check the selected context first.

```bash
sftpwarden provider schema show
sftpwarden user show alice
sftpwarden user create carol --public-key ./carol.pub
sftpwarden folder create acme --shared --upload-dir upload --dry-run
sftpwarden folder create acme --shared --upload-dir upload
sftpwarden deploy --dry-run
sftpwarden deploy
sftpwarden folder show acme
```

Upgrade readers before [migrating older projects](support-matrix.md).
Use storage that enforces Linux numeric owners, groups and setgid inheritance.
Provision a dedicated empty root. The definition belongs to the project,
so a refresh alone cannot install it. Review other pending settings before
deployment. A deployment can interrupt clients.

For an entirely new team, skip conversion. Create Alice with
`user create alice --shared-folder acme --public-key ./alice.pub` instead
of starting with a private account. Continue with Bob below.

## Convert Alice's private files

**Plan a maintenance window for the whole project.** Pause external writers
and watcher delivery and ask clients to finish transfers. Match Alice's exact
writable path, including any nested components. The deployed destination
must have no members and no data. Select an unused file in a private directory
on the administrator's machine, outside the project.

```bash
sftpwarden folder convert alice --shared acme --backup /secure/alice.tgz --dry-run --json
```

Review `before`, `after`, open sessions, retained owners, capacity and
`revision`. Protect this report because filenames may be sensitive.
The recovery point covers the entire installation, including unrelated
folders and encrypted manager data. The writer and reader allow at most
100,000 archive members, 100 GiB expanded and 64 MiB per metadata document.
These are archive limits, not user quotas.

The estimate includes simultaneous staging, verification, headers, restore
space and available file entries. Space on the same filesystem is counted
together. Check the backup parent and temporary directory as well as runtime
storage. Unknown capacity or an oversized tree blocks conversion before
disconnecting clients. Free space outside managed data or choose another
verified workspace and preview again. More free space cannot bypass a fixed
archive limit. Keep the private service intact if the installation exceeds
one. Never remove customer data to make a preview pass.

Use the reviewed value in place of `REVISION`. A changed file, session or
policy can invalidate it. Generate a new preview if that happens.

```bash
sftpwarden folder convert alice --shared acme --backup /secure/alice.tgz --revision REVISION
sftpwarden folder status acme
```

Conversion closes project sessions, verifies the full archive and moves
the root under `<data_dir>/.shared/acme`. Alice keeps her credentials,
UID, primary GID and client path. Shared files use mode `0660` and writable
directories use `2770` with the reserved group. The chroot root stays
protected. Keep the archive and check Alice's original document before
adding anyone else.

## Add Bob and verify access

```bash
sftpwarden user create bob --shared-folder acme --public-key ./bob.pub
sftpwarden folder list
sftpwarden user show bob
sftpwarden user show carol
sftpwarden health
```

`user show` already returns JSON. On an existing server, deploy the folder
before adding a member. A recreated folder has a new generation even if the
display name is unchanged. Review the current definition before retrying.
`access_preview` describes desired policy. Confirm delivery and test with
real credentials. For Kubernetes file providers deploy the new revision.
For remote local-sync verify watcher delivery. Use the same verified host
key for all three clients. In separate SFTP sessions, have Alice put a
synthetic file in `/upload`, Bob download and replace it and Alice read
Bob's changes. Carol's `/upload` must remain separate, even if she creates
a file of the same name. Neither client can navigate above the chroot.

## Withdraw and restore membership

```bash
sftpwarden folder member remove acme alice --dry-run
sftpwarden folder member remove acme alice
sftpwarden folder show acme
```

Detachment disconnects Alice and disables her account, retaining credentials
and documents. Verify Alice cannot reconnect and Bob can still edit the file.
To return Alice to the team, run `sftpwarden folder member add acme alice`
then `sftpwarden user enable alice`. To give her a private inbox instead,
preview `sftpwarden user update alice --private-folder --dry-run --json`,
apply the reviewed assignment and enable her separately. This does not move
the team's files. Review any retained FTP preference before enabling access.

Removing the last member retains the folder indefinitely. A disabled member
still counts until detached. Use `folder remove acme` with zero members and
deploy the retirement. To erase the retired data, take a verified backup
with `--include-data`, then review `sftpwarden folder destroy acme --dry-run --json`.
Only after reviewing every path, supply both `--confirm-id acme` and the
exact `--revision` to `folder destroy acme`. Deletion is irreversible.
Reusing the name creates a new generation. Prior assignments cannot open it.

## Recover interrupted work

Run `sftpwarden folder status --json` in the original context. Keep the journal,
hold and archive together. Resume with `sftpwarden folder resume acme
--operation-id TOKEN --backup /secure/alice.tgz`. Before movement or publication,
`--cancel` can release a verified unchanged source. For a late failure keep
writers paused and follow [interruption recovery](recovery.md#interrupted-folder-maintenance).
Never clear the journal by hand. Recheck membership, file digests, permissions
and access before resuming writers.
