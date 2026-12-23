# Tested versions and upgrade boundaries

This matrix covers **SFTPWarden 1.5.0**. Use matching CLI, runtime, watcher
and chart builds. Verify that every reader supports the provider format
before migrating the data.

## Reference environment

| Component | Version or setting | Scope |
| --- | --- | --- |
| Management CLI | SFTPWarden 1.5.0 | The release matrix covers Python 3.11 through 3.14 on Linux, macOS and Windows. The local ARM64 reference used the wheel on Python 3.14.6. |
| Documentation and release packages | Python 3.13 or later | CI builds with Python 3.14. CLI installation from a wheel or source distribution still supports Python 3.11 and 3.12. |
| Runtime | Alpine 3.24, Python 3.14.11, OpenSSH 10.3_p1-r2 | Linux ARM64. The managed session patch is required for shared creation modes and channel checks. |
| Optional listener | vsftpd 3.0.5-r3 and Linux-PAM 1.7.1-r2 | ARM64 uses the Alpine binary. AMD64 uses the [seccomp compatibility patch](security.md). Plain FTP and explicit FTPS default to off and are tested separately. |
| Clients | OpenSSH 10.3p1, Python 3.14.6 ftplib with OpenSSL 3.6.2 | Passive FTP and verified explicit FTPS with TLS session reuse. No automatic fallback. |
| Local engine | Docker Desktop engine 29.10.2, Compose 5.8.1 | Eight CPUs and about 7.7 GiB shared by Docker. Load tests used Linux volumes with no extra CPU limit. |
| Cluster reference | Kubernetes 1.36.1, kubectl 1.36.2, Helm 4.2.2 | Docker Desktop, single writable replica. Check external routing separately on a cluster with a real load balancer. |
| Historical CLI | 1.4.3 installed separately | YAML, CSV and SQLite migration from v1 and v2. |
| Database migration fixtures | PostgreSQL 16.15, MySQL 8.4.13, MariaDB 11.8.9, MongoDB 7.0.45 | Local disposable storage checks with the 1.4.3 reader, including a MongoDB replica set. These checks cover provider compatibility. Validate client login separately. |

Native Linux AMD64 and ARM64 jobs exercise transfers, deployment, databases,
recovery, the systemd watcher's lifecycle and upgrades from 1.4.3. The
historical 1.3.0 runtime upgrade runs on AMD64 only. Check native service
replacement and password manager device unlock on the target operating system.

## Before using a deployment in production

The full release workflow checks device unlock, revocation from a second
administrator profile and local cleanup on disposable Linux, macOS and
Windows runners. The two profiles share one host. Windows administrators
should repeat the check with the actual Windows account and Credential
Manager policy. On any platform, use the master password if the native
store is unavailable.

Validate the following on an isolated copy of each installation. A passing
release workflow covers the tested environments only.

- Use a separate client to check each required protocol, the selected IP
  family, passive ports and any external NAT or LoadBalancer route. The
  Kind jobs exercise the internal Service path for LoadBalancer.
- [Restore a complete backup](recovery.md) on another host. Compare host
  keys, numeric ownership and file contents. Test an authorized account
  and a revoked account before switching clients.
- Where administrators work from separate machines, revoke a remembered
  device from the second machine and check denial and cleanup on the first.
  Verify the native watcher restarts and delivers the expected revision.

Keep the affected deployment out of production until these checks pass.

## Deployment limits

- Keep private SFTP for independent accounts. A [shared tree](shared-folders.md)
  grants all members read and write access. Storage must honor numeric IDs,
  setgid, modes and a root-owned chroot. A macOS bind mount can make the
  root appear writable and block FTP. Use compatible Linux storage and
  verify access as the client.
- Use one address family per deployment and one [legacy transport](legacy-ftp.md)
  only when required. Test both a directory listing and a bidirectional
  transfer through the real NAT or Service. A working control connection
  does not verify passive ports.
- File delivery to Kubernetes requires a protected provider revision and
  rollout. Remote local-sync uses the watcher for provider files. Remote-only
  uses the destination provider. Administrative password recovery requires
  access to the context's separate encrypted store.
- The reference load used 100 and 1,000 YAML accounts with three keys each.
  Each batch ran ten SFTP clients alongside ten FTP or ten FTPS clients,
  split evenly between private and shared paths. Both passed on local
  ARM64 within 256 MiB and 128 tasks per container. These are regression
  thresholds. Size your installation with representative files and storage.

## Upgrade and rollback checklist

1. Record versions, provider schema, host fingerprints, deployment mode and
   watcher state. Take a verified, complete [backup](recovery.md) with the
   current tools. Keep existing provider and key material, images, chart
   and CLI together. Include private and shared data with `--include-data`.
2. Follow [upgrade](cli/upgrade.md). The minimum runtime for managed upgrade
   is 1.3.0. The watcher requires runtime 1.4.0 or later and directory-based
   delivery. These lower bounds apply to legacy schemas. Keep the current
   schema while updating every reader, including other database consumers.
3. Confirm manager enrollment or opt out per context. Verify account ID
   preparation and rotate selected legacy passwords. Check a fresh SFTP
   login and a revoked account. Keep v1 or v2 if only managing account
   passwords. Require verified 1.5 capabilities before deploying v3.
4. Review the [provider migration](providers.md), then deploy definitions
   before conversion. Keep each complete conversion archive. Verify shared
   access and isolation with separate accounts. Deploy optional transports
   separately and confirm the intended listener.
5. To roll back, stop writers and fence both protocols. Restore the matching
   pre-change provider, data, identity state, configuration and readers in
   isolation. Reconcile later writes before cutover. An older reader cannot
   enforce v3 rules or open a v3 archive. Verify fingerprints, permitted and
   denied operations and watcher delivery before resuming service.
