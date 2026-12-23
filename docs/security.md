# Security

SFTPWarden restricts SFTP users to their assigned directories and keeps account
credentials outside the runtime image. You remain responsible for the host,
network exposure and access to configuration or backups.

For a first local trial, use the password setup in
[Getting Started](getting-started.md). Before sharing a server, test SSH keys,
restrict the networks that can reach it and make a verified backup.

The [password manager](password-manager.md) stores encrypted credentials
for one context. A workstation can remember an unlock for 15 minutes.
Revoke lost devices at the destination. Local keyring cleanup is retried
when the owning workstation can reach the manager and its native keyring.

## Legacy FTP in the 1.5 runtime

Use SFTP whenever possible. Follow the [compatibility guide](legacy-ftp.md)
before opening any additional ports. The 1.5 runtime includes vsftpd for
legacy clients, disabled by default. Use the managed CLI to publish ports,
mount TLS material and complete global credential delivery.
Select one transport explicitly. Plain FTP exposes **passwords and file data**
on the network. Restrict connectivity to trusted networks. Explicit FTPS
requires TLS before login, protected data channels and TLS session reuse.
Incompatible clients fail to transfer. There is no automatic downgrade.

Both protocols use the same managed home, chroot and Linux groups. The
runtime checks the exact identity and folder before login. An FTP-only
verifier never authorizes an SSH password. Clearing an individual FTP
preference leaves global selection in effect. Revoking the actual credential
interrupts its transfers and can leave partial files.

Use an IPv4 or IPv6 literal for `ftp.host` to select one family. Route the
control port and the entire inclusive passive range to the same runtime,
preserving port numbers. Allow one passive port per concurrent data connection
with room for retries, up to 64 ports. Set `advertised_address` to an address or name reachable
by clients in that family. IPv4 supports PASV and EPSV. IPv6 requires EPSV.
Active mode and third-party data destinations are disabled. The listener
allows 64 clients and 32 per IP. Idle control sessions time out after 300
seconds, passive setup after 30 seconds and stalled transfers after 120 seconds.

For explicit FTPS the runtime expects a read-only mount with root-owned
`/run/sftpwarden-tls/tls.crt` (leaf first, then intermediates) and
`/run/sftpwarden-tls/tls.key` (matching private key, mode 0600).
Use a separate key from SSH and an exact DNS or IP subject alternative name
for the advertised endpoint. Clients must verify the server's certificate.
Rotate both files together and deploy under maintenance. Invalid material
prevents startup. Preserve the previous working pair for recovery.

The runtime uses Alpine's vsftpd 3.0.5-r3 (GPL-2.0-only) and libcap2
(BSD-3-Clause or GPL-2.0-only). Their licenses apply independently of the MIT
license for SFTPWarden. ARM64 uses the Alpine binary. On AMD64 the image
rebuilds vsftpd from the verified [Alpine recipe](https://gitlab.alpinelinux.org/alpine/aports/-/tree/3.24-stable/community/vsftpd)
with a compatibility patch for its x86-64 seccomp filter. The daemon keeps
the filter active during authentication and transfers. The corresponding
source, patches and build script are in `/usr/share/sftpwarden/vsftpd-source`
and the license is in `/usr/share/licenses/vsftpd` in the AMD64 runtime.

## Administrator password storage

The 1.5 management CLI keeps a separate encrypted store per destination.
Local and SSH administrators share the private `.sftpwarden-manager/context.json`
under the managed project root. Use a private project root and the same
administrative OS account. The directory uses mode 0700 and the file 0600.
Keep both outside data, provider and watcher mounts. In Kubernetes and Helm
the CLI uses a separate `<release>-password-manager` Secret and checks its
resource version before replacement. Reserve get, create and update rights
for trusted administrators. The decoded payload must fit within 1 MiB.
Keep this Secret across redeployments. Never grant the runtime those rights.

The Docker watcher rejects a local-sync root containing a retained local
password manager. Use a separate working directory or a native watcher.
Keep master, recovery and account password files outside watched roots.

Destination administrators can reset or delete the live store after review.
Reading one current password also requires the master or a live authorized
device. Anyone with a copy can try guesses offline. Prefer a unique, long
passphrase and store the recovery code independently. A weak value requires
explicit confirmation. An empty value is invalid.

Envelope v1 uses the management installation's cryptography library with
Argon2id support. A random 16-byte salt, 64 MiB of memory, three passes and
four lanes derive each wrapping key. The master and recovery code separately
wrap the random 256-bit data key. AES-256-GCM uses random 96-bit nonces and
binds entries to their context, generation, account ID, name, scope and
credential revision. The encrypted store authenticates its record index.
The CLI rejects unknown envelope versions. A new cost profile requires a
versioned reader and explicit re-encryption. See the OWASP guidance on
[password derivation](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)
and [secret management](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html).

## Defaults

- Users and secrets are not baked into Docker images.
- Plaintext passwords are rejected in provider data.
- The 1.5 [password manager](cli/users.md#administrator-password-manager)
  holds a separate recoverable copy for administrator-issued passwords.
  The provider verifier remains the login authority. Protect the management
  host, its SSH credentials and cluster permissions independently.
- `sftpwarden user create alice` prompts privately and stores a password hash.
- Host keys, user data and UID/GID state are persisted outside the image.
- On a deployed service, `sftpwarden user remove` revokes access and closes
  the user's sessions before removing the provider entry, even with
  `--no-refresh`. Files are retained by default.
- `--delete-files` and its alias `--force-delete-files` can erase only a
  verified private root. Shared files survive removal of the last member.
  [Destroying a retired folder](shared-folders.md#withdraw-and-restore-membership)
  requires its ID and the revision shown in a fresh preview.
- `.env`, `data/`, `state/`, `host_keys/`, Git metadata and Python caches are not
  watched or synced by the watcher.
- Production watcher installs should prefer a native host scheduler so SSH uses
  the host's normal `ssh-agent`, `~/.ssh/config`, known hosts and default identity.
- Docker watcher mode requires an explicit dedicated SSH key; it never mounts
  the whole `~/.ssh` directory.
- Backup archives can contain sensitive config, DSNs, host keys, runtime state
  and provider snapshots. Protect them like infrastructure secrets.

## SSH Restrictions

The runtime disables:

- root login;
- empty passwords;
- TCP forwarding;
- agent forwarding;
- X11 forwarding;
- tunnels;
- user environments.

SFTP users are matched by group and forced into `internal-sftp`. OpenSSH
uses the managed absolute home as the chroot and starts the client at `/`.

The runtime requires RSA keys of at least 2048 bits and removes HMAC-SHA1
and UMAC-64 from OpenSSH's default MAC list, including their encrypt-then-MAC
variants. Clients can use an authenticated cipher such as AES-GCM or
ChaCha20-Poly1305, or negotiate a supported MAC such as HMAC-SHA2-256.

Before deploying this change, check existing RSA public keys with
`ssh-keygen -lf path/to/key.pub`. Replace smaller keys with Ed25519 or RSA
keys of at least 2048 bits and test the new credentials before removing the
old ones. Check any imported host keys too. The runtime keeps existing host
identities and does not rotate them automatically. Upgrade clients that rely
on the removed MACs before switching the server image.

The container entrypoint also clamps the inherited `nofile` limit before OpenSSH
starts. Some container platforms expose very large open-file limits; keeping the
runtime limit bounded avoids `internal-sftp` chroot sessions spending excessive
time closing inherited descriptor ranges. The default limit is `65536`; override
`SFTPWARDEN_NOFILE_LIMIT` only when the runtime platform needs a different value.

## Chroot Layout

By default, each private account has its own chroot.

```text
/data/<username>/
  upload/
```

Expected permissions:

```text
/data/<username>         root:root      755
/data/<username>/upload  <uid>:<gid>    750
```

OpenSSH requires the chroot directory itself to be owned by root and not writable
by the user.

## Shared SFTP storage

The 1.5 runtime places new shared chroots under
`<data_dir>/.shared/<id>`. Use a dedicated Linux filesystem that enforces
numeric ownership, group permissions and setgid inheritance. The data root
and its ancestors must belong to root and deny group and other writes.
Do not mount another filesystem below a shared root. A disposable probe
checks access with independent Linux identities before shared provisioning.
Host file sharing that emulates ownership can fail this check.

Each member retains a separate UID and primary GID. A supplementary group
grants access to the shared writable directory. Its root-owned anchor and
new subdirectories use mode `2770`. New files use `0660`, even when a
client requests `0600`. The shared command denies metadata changes and
link creation. Clients that preserve timestamps or permissions may report
an error after transferring data. Disable those client options for shared
uploads. Private accounts retain their original file mode behavior.

Concurrent writers can overwrite each other's byte ranges. Upload to a
unique temporary name, close it and use the OpenSSH POSIX rename extension
within that directory to publish a complete file. Readers opening the name
see either the old file or the replacement. Existing handles continue to
refer to the original inode after rename or unlink. Replacing a file also
replaces its owner with the creator of the new file. A revoked or interrupted
upload can leave partial content. Check completion before processing it.

The build replaces only `sshd-session` using verified Alpine sources and
distribution patches. A separate build stage checks the opt-in creation
policy with a real transfer. Startup checks the binary digest and package
version. Account changes use a login group and a lock shared with the
privileged session process. Detachment, removal and reassignment close the
affected sessions before changing the home. Other members keep their sessions.

## Key-Only Deployments

First add a public key for each account that needs access. Follow
[Alice's key setup](getting-started.md#use-an-ssh-key-recommended) and verify a
real connection with password fallback disabled. A passphrase protects the
private key if its file is stolen; keep that file on the client.

After every required account has a tested key, select the intended context and
save the policy:

```bash
sftpwarden config auth.allow_public_key true
sftpwarden config auth.allow_password false
sftpwarden deploy --dry-run
sftpwarden deploy
sftpwarden health
```

Deployment can interrupt active transfers. Verify a new key-authenticated SFTP
session after deployment. For the local tutorial account, a password-only attempt
should now fail:

```bash
sftp -o PubkeyAuthentication=no -o PreferredAuthentications=password \
  -P 2222 alice@127.0.0.1
```

Adapt the address and port for your server. `auth.recommended` is descriptive
metadata; `auth.allow_password` is the setting that disables password access.

In schemas v2 and v3, disabled or expired keys are not written to `authorized_keys`.
Expiring keys include OpenSSH's UTC `expiry-time` option. A disabled user has no
installed key authorizations. On 1.5 revocation denies new authentication and closes affected live sessions. See
[existing-session handling](named-keys.md#revocation-and-expiry).
The runtime writes only active keys and keeps OpenSSH `restrict` options on every
line. Schema v1 `public_keys` remains supported for simple key-only deployments.

Named key controls in schemas v2 and v3 are operator-facing and auditable:

- key names must match `^[a-z][a-z0-9._-]{0,63}$`;
- fingerprints are derived from the public key and validated when present;
- duplicate key names and duplicate fingerprints are rejected per user;
- `sftpwarden user key rotate`, `expire`, `disable` and `enable` update one key
  without copying raw keys between commands.

## Remote Watcher SSH

Use a native watcher mode for production when the host's SSH configuration,
default identity, agent, `ProxyJump` or bastion rules matter. `auto` chooses
Windows Task Scheduler, macOS launchd or the first available Linux scheduler
from systemd, OpenRC, runit and supervisord. Docker watcher mode is intentionally
stricter: every watched remote context must define `--ssh-key` with an existing
dedicated deployment key. The Docker watcher mounts those keys read-only and
copies them to an internal temporary path with private permissions before opening
SSH connections.

## Kubernetes Security

Kubernetes deployments keep the same boundaries:

- Put database DSNs in an operator-managed Secret. Restrict access to Secrets
  and storage holding private keys; base64 encoding does not encrypt a Secret.
- ConfigMaps contain the runtime configuration. YAML/CSV deployments reference
  a privately prepared Secret by name. Restrict access to both provider PVCs
  and Secrets. Older rendered files and Helm revisions may still contain
  account data. Protect and retire them according to your retention policy.
- SFTP data and runtime state use PVCs so restarts do not lose user files or
  UID/GID state.
- Host keys persist in a retained PVC by default. An existing operator-managed
  Secret can provide them through `kubernetes.host_keys_secret`. Preserve that
  source during upgrades; never commit private host keys to Git.
- SFTPWarden runs one OpenSSH runtime pod per context. `replicas > 1` is
  reserved and rejected until shared storage, shared host keys, provider-safe
  refresh and UID/GID consistency are implemented.
- Use PostgreSQL, MariaDB/MySQL or MongoDB providers for production Kubernetes
  deployments. The runtime reads those databases directly, so user changes can
  be reconciled by the sync loop or `sftpwarden refresh` without embedding
  provider rows in manifests. SQLite is single-pod/lab only.

## Backups

Follow the ordered [recovery procedure](recovery.md) to capture an installation
and test restoration. Archive creation alone does not prove recovery.

`sftpwarden backup` excludes uploaded files by default. Depending on the
provider and backup type, the archive can still contain sensitive material:

- `sftpwarden.yaml`, including DSNs or environment variable names;
- raw YAML/CSV/SQLite provider files when they are local;
- exported `provider/users.json`;
- `host_keys/`;
- runtime `state/`;
- encrypted password manager state. Keep the master password and recovery
  code separate. Device grants cannot be restored.

Use `--include-data` on both backup and restore to recover private and shared
files. SFTP, FTP and FTPS use the same files. A configuration-only backup
cannot recover uploaded files.
Store backups encrypted or in a restricted location and avoid attaching them to
issues or support tickets.

## Advanced Runtime Safeguards

Privileged chroot/upload creation opens each directory relative to an already
open directory descriptor and refuses symlinks or non-directory replacements.
Ownership and permission changes operate on those descriptors. If an existing
upload path contains a symlink, refresh fails; move its content into a real
directory inside the chroot and retry. SFTPWarden does not follow that link and
change an outside directory's ownership. These are Linux container operations;
the operator CLI does not perform privileged account/filesystem changes on a
macOS or Windows workstation.

The runtime refuses to modify an existing account unless its name and UID/GID
match managed state. System-account collisions, primary-group GID conflicts and
duplicate identity mappings fail before user changes. Retiring a provider user
does not release its UID/GID while its state/data are retained. New allocations
also avoid installed system users/groups. Changing a retained identity requires
an explicit maintenance/data-ownership procedure; refresh refuses to silently
renumber it.

Keep `state.json` with the corresponding data when restarting or recovering.
If data contains an identity absent from state, restore the matching state
before refreshing. Do not delete state to force startup. New identity reservations
are saved before account creation so a failed provisioning pass can retry with
the same IDs; the applied fingerprint advances only after the complete pass.

New accounts are provisioned together with Shadow's database locks. The runtime
image gives the root-only `newusers` tool a PAM password stage that leaves its
new shadow entries locked; it does not change SSH authentication. Reconciliation
verifies those locks before adding SFTP group membership, then applies the final
encrypted credentials with `chpasswd`. Chroot directories and authorized keys
are prepared before account creation. An interrupted batch remains pending and
reuses its reserved identities on retry.

## Limitations

OpenSSH chroot inside a container is useful isolation for SFTP workflows. It is
not a replacement for:

- host hardening;
- network firewalling;
- patch management;
- backups;
- log monitoring;
- secret management.

Expose SFTP only to the networks that need it.
