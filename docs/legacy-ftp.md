# Legacy FTP and explicit FTPS

**Use SFTP whenever the client supports it.** A new project has no FTP
listener or published FTP ports. Only enable this compatibility service
when a partner requires it. Plain FTP exposes passwords, commands and file
contents on the network. Restrict its use to an isolated, trusted path.

## Decide who can connect

The service uses one transport and one IP family for the whole deployment.
An account always uses its existing SFTP chroot, writable path and file
permissions. A shared account sees the same documents through both protocols.

| Deployed transport | Global selection | Individual preference | Result |
| --- | --- | --- | --- |
| `off` | either | either | No listener, even if a preference is saved |
| `plain` or `explicit_tls` | false | false | No FTP access |
| `plain` or `explicit_tls` | false | true | Selected individually |
| `plain` or `explicit_tls` | true | either | Selected globally, including future accounts |

Selection still requires a valid password and an enabled, assigned account.
A disabled or detached account cannot connect. Check credentials before
enabling those accounts. A missing password never grants access. Clearing
one preference cannot override global selection. To exclude a single user,
save the required individual grants first, turn off global selection and deploy.

## Prepare the network and certificate

1. Choose one IPv4 or IPv6 bind address. Publish a dedicated TCP control
   port and up to 64 consecutive passive ports. Keep them distinct from
   SSH and other services. Forward the same numbers through the firewall,
   NAT and load balancer to one runtime. Allow only the client networks.
2. Advertise a reachable IP address or DNS name in that family. Use passive
   clients with PASV or EPSV on IPv4 and EPSV on IPv6. Disable active mode.
   With NodePort, choose matching port numbers in the cluster's configured
   range. A ClusterIP alone does not provide external access.
3. For explicit FTPS, provision a root-owned certificate chain, leaf first,
   with the exact advertised DNS or IP subject alternative name. Keep the
   matching key separate from SSH, mode `0600`. Compose reads files on the
   service host, including over SSH. Use an absolute path or a path relative
   to the directory of the Compose file on that host. For a custom filename
   in the project root, the base is still the project root.
   Kubernetes and Helm take existing Secret
   names with `tls.crt` and `tls.key`. Keep private keys out of project files,
   Helm values and backups. Plan [separate recovery](recovery.md#optional-ftp-runtime-recovery-in-15).

## Activate for one partner

Use a deployed v3 project. Check the context and prepare the service with
`sftpwarden config ftp`. The interactive CLI asks which transport to use
even if a mode was supplied. The following preview uses example addresses
and paths for a Compose host.

```bash
sftpwarden config ftp --transport explicit_tls --host 192.0.2.10 --port 30210 \
  --passive-min-port 30211 --passive-max-port 30226 \
  --advertised-address files.example.org \
  --certificate-ref /srv/tls/tls.crt --private-key-ref /srv/tls/tls.key --dry-run
```

Substitute the service host's real bind address and reviewed settings.
Repeat without `--dry-run` to save. For automation supply the complete
configuration and `--yes`. Plain FTP requires `--transport plain` without
TLS references, plus separate `--accept-plain-ftp` consent when first
enabled or replacing FTPS. Confirm the risk at deployment as well.
There is no automatic fallback to cleartext.

```bash
sftpwarden deploy --dry-run
sftpwarden deploy
sftpwarden user ftp enable alice --dry-run
sftpwarden user ftp enable alice
sftpwarden user ftp show alice --json
sftpwarden health --json
```

The CLI reuses an eligible account password. For a key-only account it asks
twice for a hidden FTP-only password. Unlock the context manager when
requested. This does not enable SSH password login. Promotion requires
`user update alice --allow-sftp-password` and an SSH server policy that permits
passwords. Provision missing credentials before running unattended commands.
A read-only source requires upstream changes. Deliver the provider revision
before testing. File providers on Kubernetes require deployment.

## Select all accounts

```bash
sftpwarden config ftp.enable_for_all_users true --dry-run --json
sftpwarden config ftp.enable_for_all_users true
sftpwarden deploy
```

Review every selected account, outstanding credential and blocker. Interactive
setup collects missing values with hidden confirmation. Cancellation or
missing unattended input prevents partial activation. A prepared batch stays
outside the active provider until deployment verifies the service. File
delivery may require two brief interruptions. Provision credentials upstream
first on shared databases and where the CLI cannot publish a protected batch.
If the running service cannot confirm the selected transport and current
provider revision, deploy or complete the pending refresh before granting
access. This check also applies to imports and copies. Split independent
revocations out of a rejected batch. For an interrupted activation, follow
the [password manager recovery steps](password-manager.md) before restaging.
If the manager is unavailable when you turn off global access, deploy the
withdrawal and review any pending credential records once access returns.

With `--json`, inspect `delivered`, `phase` and `ftp_effective` separately.
A matching provider file can still be waiting for refresh. A held listener
has not released the batch. If a refresh fails after saving, the command
exits unsuccessfully and reports the next action. Check the saved preference
before retrying.

## Test from the client network

Use a disposable account and a non-sensitive test file. For explicit FTPS
select explicit TLS on the control connection, verify the server against
the trusted issuer, require protected data transfers and enable TLS session
reuse. A client without reuse may log in but fail to list or transfer files.
Check directory listing, upload, download, matching contents, rename and
deletion. Check the same path over SFTP and verify a different customer's
account cannot see it. Test a denied account. If login works but transfer
fails, inspect the passive range, address family, firewall and data-channel
TLS settings. Keep verification enabled.

Test the number of simultaneous logins you expect at peak times. Password
checks use CPU. If clients time out before login under load, check the
container's CPU usage and budget. Stagger scheduled connections or provide
more CPU. If a password or access grant changes during login, the runtime
rejects the pending login. Reconnect with the current credentials.

## Remove access

```bash
sftpwarden config ftp.enable_for_all_users false
sftpwarden deploy
sftpwarden user ftp disable alice
sftpwarden config ftp --transport off
sftpwarden deploy
```

Turning off global selection preserves individual preferences. Inspect them
before reactivation. Deploying `off` removes the listener and published ports.
Verify the old endpoint is closed and test SFTP again. Remove obsolete firewall
and NAT rules. Review interrupted transfers for partial files and rotate
credentials that crossed an untrusted network.
