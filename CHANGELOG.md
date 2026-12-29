# Changelog

All notable changes to SFTPWarden will be documented in this file.

The format follows Keep a Changelog. SFTPWarden uses three-part release numbers:
major versions identify substantial new product capabilities, minor versions add
capabilities within that direction, and patches correct defects. The planned
major milestones are the management API (2.0) and administrator portal (3.0).
This capability-based policy is not strict Semantic Versioning. Compatibility,
migrations and required operator actions are documented for every release,
independently of its number; a major release need not break existing deployments.

## [Unreleased]

### Planned

After version 1.5, the main sequence prioritizes complete
CLI workflows on local storage, followed by the optional management API and
administrator portal. Roadmap entries have no delivery dates. They describe
future work. Stabilization patches and released changes are recorded separately.

| Version | Delivery | Planned outcome |
| --- | --- | --- |
| v1.6 | Remote Administration, Audit, Sessions and Maintenance | Discover, create or adopt remote projects in either SSH mode. Review upgrades, investigate transfers, disconnect sessions and pause access by user, folder or deployment. |
| v1.7 | Security and Client Trust | Manage trusted keys, security profiles, source networks, connection limits and temporary blocks. |
| v1.8 | Access Policies and Templates | Give members different permissions, apply reusable account templates and explain effective access. |
| v1.9 | Diagnostics and Adoption | Compare desired and applied state, preview repairs and bulk imports, and migrate existing installations. |
| v1.10 | Backup and Selective Recovery | Encrypt, schedule, verify and retain backups. Recover individual files, folders or a complete installation. |
| v1.11 | User Lifecycle and Governance | Schedule access windows, suspend accounts, review inactivity and manage groups of users safely. |
| v1.12 | Metrics and Observability | Monitor sessions, revocation delays and runtime health with optional external monitoring and an official dashboard. |
| v1.13 | Local Storage, Usage and Capacity Alerts | Discover storage capabilities, measure each folder once, track trends and warn about low capacity. |
| v1.14 | Local Storage Quotas | Enforce shared byte and file limits across protocols on verified local storage. |
| v1.15 | Reliable Notifications | Route events to email, Telegram, Slack and HTTP webhooks with independent retries, grouping and delivery history. |
| v1.16 | Data Retention and Archiving | Preview retention, protect active uploads, archive verified revisions and preserve unassigned shared folders. |
| v2.0 | Management API and OpenAPI | Automate administration through an optional API with scoped authorization, capability discovery and recoverable jobs. |
| v2.1 | Identity and Delegated Administration | Manage roles, sessions, service accounts, optional OIDC and multi-factor checks for sensitive actions. |
| v2.2 | Infrastructure as Code | Manage users, keys, folders, memberships and policies with Terraform, Ansible and CI. |
| v2.3 | Controlled Workflows | Process identified document revisions with bounded, authorized and recoverable automation. |
| v2.4 | Quarantine and File Validation | Validate pending documents and publish only approved revisions. Antivirus and PGP integrations remain optional. |
| v3.0 | Administrator Portal | Manage every supported administrative workflow through an accessible, optional web portal backed by the API. |
| v3.1 | Multi-client Administration | Manage separate client deployments, storage, identities, credentials and recovery resources. |
| v3.2 | Kubernetes Operator | Adopt or reconcile installations, folders, policies and quotas through GitOps with a single runtime. |
| v3.3 | Kubernetes High Availability | Coordinate replicas, revocations, storage, quotas and supported passive FTP routing under failure. |

Scoped maintenance in v1.6 will support blocking logins, draining transfers
or disconnecting immediately. The v3.0 web portal will provide guided and
advanced administration for authorized staff through the API. File-transfer
accounts will continue to use SFTP or explicitly enabled FTP/FTPS. There is
no browser file manager or transfer-user portal.

#### Independent integrations

These six tracks will receive version numbers when qualified. They can ship
independently of the main sequence. The API does not require cloud storage.

| Integration | Earliest foundation | Planned outcome |
| --- | --- | --- |
| HTTP User Provider | v1.11 | Read consistent, authenticated upstream user snapshots and preserve the last valid policy during outages. |
| Object Catalog and S3 | v1.16 | Qualify S3 as the first object backend with durable metadata, permissions, quotas, migration and recovery. |
| Google Cloud Storage | Verified S3 contracts | Validate conditional revisions, resumable uploads and catalog recovery on GCS. |
| Azure Blob Storage | Verified S3 contracts | Qualify Azure uploads, revisions, permissions, quotas and recovery independently of GCS. |
| Enterprise Filesystem Integrations | v1.14 | Qualify each filesystem, service, driver and mount combination separately. |
| SSH Certificates and CA Integration | v2.1 | Integrate external CAs first, then qualify optional protected local signing. |

Cloud changes made outside SFTPWarden require explicit reconciliation.
Each supported platform needs real service, isolation, migration and recovery
evidence. Context names or namespaces alone do not establish client isolation.

Transfer bandwidth and volume limits, incremental backups and a recycle bin
are feasibility studies without assigned releases. LDAP/AD, complex per-path
policies and auditing changes outside the runtime remain outside the schedule.

## [1.5.2] - 2026-12-29

### Security

- Update Psycopg and psycopg-binary to 3.3.11 in the runtime. The driver
  now rejects malformed PostgreSQL responses that could cause out-of-bounds
  memory access. It also fixes cursor cleanup and prepared statement handling.
- Update Pygments to 2.21.1 in the runtime and watcher to prevent excessive
  CPU use and infinite loops when highlighting malformed input.

### Upgrade

Redeploy both images to apply the fixes. No configuration or database
migration is required for this patch. Existing Python environments should
also upgrade Pygments and, when using PostgreSQL, `psycopg[binary]`.
The CLI's dependency ranges have not changed.

## [1.5.1] - Password manager CLI and concurrent FTP logins

Use `sftpwarden password-manager` for all vault operations. The 1.5.0 spelling
`sftpwarden context password-manager` remains a temporary alias in 1.5.1 and
will be removed in 1.6. Update scripts before upgrading to 1.6.

The command uses the active context unless you specify
`--context NAME` or `-c NAME`. Account commands stay under `sftpwarden user password`.
Existing vaults, credentials and recovery codes require no migration.

Concurrent FTP and FTPS logins could prevent the supervisor from checking
session permissions in time and cause a shutdown. The runtime now releases
the admission lock during password verification and checks the current
grant again before admitting each session. Deploy the 1.5.1 runtime to
apply this fix.

## [1.5.0] - Shared folders, password management and optional FTP

**Upgrade impact.** Back up the full installation before deployment. Upgrade
the runtime and watcher on the current schema before migrating to v3.
Revocation now interrupts affected transfers when the runtime applies the
change. Check partial files before retrying. If termination cannot be verified,
the runtime stops and may interrupt other clients. Review the
[support matrix and rollback procedure](docs/support-matrix.md).

- Require Python 3.13 or later to build documentation and release packages
  with patched Docutils. The CLI continues to support Python 3.11–3.14.
- Check free space and allocation units for backups on Windows. Keep mount
  checks in place when deleting private data with Python 3.11.
- Keep the vsftpd seccomp filter active on AMD64 with a compatibility patch
  for Alpine. ARM64 continues to use the Alpine binary.
- Check the deployed folder generation and transport before granting access,
  including provider imports and copies. Report delivery separately from
  application. Review interrupted FTP credentials with
  [password manager recovery](docs/password-manager.md#finish-an-interrupted-change).
- Start new CLI projects on schema v3 with private SFTP chroots. Share a
  writable directory with multiple accounts. Removing the last member
  retains the files until separately confirmed destruction.
- Prepare large mixed inventories without blocking session supervision. Verify
  each login policy before admitting the updated accounts.
- Write manifest v3 backups and read earlier v1 and v2 archives. Restore
  shared files with their retained owners and verify FTPS identity before
  activation. Use `--include-data` on capture and restore for all documents.
- Check deployed readers before schema v3 migration and verify candidate
  images and Helm charts before delivery. Interactive activation asks which
  FTP transport to use. SFTP remains the recommended default.
- Enable the password manager for each context during setup or upgrade, with encrypted
  recovery, optional short-lived device grants and individually confirmed
  password retrieval. Unattended setup requires protected inputs or explicit
  opt-out. Permanent account IDs support recovery and rotation on v1, v2
  and v3. Upgrades back up legacy providers and add missing IDs, including
  SQL storage. Existing YAML projects wait for a compatible deployment.
- The 1.5 runtime can supervise an optional passive FTP or explicit FTPS
  listener alongside OpenSSH. Both use the same chroot and file permissions.
  SFTP remains recommended. Use `config ftp` and an explicit deployment for
  legacy clients. Plain FTP requires separate risk acceptance.
- Deliver YAML and CSV to Kubernetes and Helm through revisioned private
  Secrets, with checked PVC import. Rendered values contain references only.
- Revoke active sessions by account or credential, including expiring SSH keys
  when periodic synchronization is off. Failed verification closes admission.
- Review and convert a private SFTP root during a project maintenance window
  with a verified recovery archive. Detach users, inspect retained folders and
  resume interrupted work. Permanent deletion requires a separate ID and revision.
- Explicit account removal revokes live access even with `--no-refresh`.
  Shared and detached data cannot be erased through account deletion flags.
- Recovery compares applied access while preserving stored credentials for
  disabled accounts and expired keys.

## [1.4.3] - 2026-12-21

### Changed

- Update 19 pinned Python dependencies across the container images, build
  tools and documentation. Keep a Sphinx-compatible version of docutils on
  Python 3.11 and 3.12.
- Check dependency locks for all supported Python versions before building
  release candidates when requirements change.

## [1.4.2] - 2026-12-21

### Security

- Require RSA keys of at least 2048 bits in the SFTP runtime and exclude
  HMAC-SHA1 and UMAC-64 MACs. Before deploying the new image, rotate undersized
  keys and check client compatibility as described in the
  [SSH upgrade guidance](docs/security.md#ssh-restrictions).
- Verify Python dependency hashes in Docker builds and CI.
- Sign the runtime and watcher images and the Helm chart. Verify the signed
  release files before publishing an immutable GitHub release. See the
  [verification instructions](CONTRIBUTING.md#verify-a-signed-release).

## [1.4.1] - 2026-12-21

### Security

- Refresh Alpine packages in runtime and watcher builds to pick up BusyBox, OpenSSL and SQLite fixes.

## [1.4.0] - 2026-11-11

### Added

- Add `upgrade` with stable-release discovery, previews, confirmation and separate
  CLI, watcher and deployment results. Self-update supports owning pip virtual
  environments, pipx and uv tool installations, preserving provider dependencies.
- Check watcher/runtime compatibility before updating. Incompatible installations
  require explicit consent to deploy all contexts; normal management updates leave
  servers running until explicit deploy. Custom images remain unchanged.
- Detect actual deployed versions, recommend a backup and orchestrate supported
  migrations during deploy, Kubernetes apply and Helm upgrade. Private receipts
  retain incomplete-operation evidence; completion requires runtime verification.
- Replace installed watchers with process verification and preserved checkpoints,
  retain inactive installations and avoid restarting an unchanged current watcher.
- Add bounded, cached release notices and `upgrade --status` for update recovery.

### Fixed

- Allow approved release candidates to reach publication when unused build/test
  routes are skipped. Require every publication stage to finish successfully and
  add explicit recovery on main for a version whose publication never started.
- Preserve all container security findings in JSON and SARIF reports while
  enforcing the existing HIGH/CRITICAL threshold separately. Report conversion
  errors and missing scan results fail the security job.
- Require Alpine's corrected `zlib` package in runtime and watcher images,
  including both source and release-wheel builds, addressing CVE-2026-4738.
- Make `kube doctor` check the configured host-key Secret or the default retained
  PVC, avoiding false warnings for valid identity configurations.
- Flush SQLite snapshots and restored files through writable descriptors on Windows,
  and protect temporary host-key validation files with owner-only Windows permissions.
- Apply deny-only authentication policies, enforce key expiry, and retain the last
  applied policy when provider input is missing or invalid.
- Supervise required runtime processes and report synchronization failures through
  readiness checks.
- Provision new accounts in a locked batch, verify their locked state and batch
  shared group membership before enabling access. Wake reconciliation on user-file changes while
  retaining periodic expiry checks and serial, bounded application.
- Protect provider and project configuration changes against concurrent writers.
- Allow Docker watchers to start with a read-only context registry. Native remote
  deployment uses OpenSSH file transfer on macOS and Windows, including paths with
  spaces and quotes.
- Report malformed YAML configurations through the private error boundary so
  recovery can classify damaged installations without exposing their contents.
- Coordinate provider schema upgrades with configuration updates and retain private
  recovery records when publication is interrupted. Schema changes require deploy.
- Resolve explicit provider DSN environment references, enforce configured transport
  protections, and keep driver credentials out of CLI error output.
- Prepare remote-only Compose deployments in containers matching the CLI release,
  including schema and provider-mount migration before recreation and readiness.
  Subsequent file-provider edits use the dedicated `provider/` directory.
- Capture applied runtime state from local/remote Compose and Kubernetes/Helm;
  verify complete archives, preserve damaged originals and separate file recovery
  from explicit service activation. External database recovery requires a protected
  destination and checked provider replacement.
- Refuse a data backup without runtime maintenance and retained identity, before
  publishing an archive that cannot restore service.
- Report insufficient host permissions before in-place recovery and retain the
  project owner's access when an administrator restores protected runtime files.
- Reject unsupported non-root chroot ownership and document reserved configuration
  fields without implying runtime effects.
- Retain Kubernetes host identity on persistent storage or an explicit Secret,
  prepare legacy identity before Pod replacement and retain managed claims through
  supported upgrade and uninstall/reinstall operations.
- Persist watcher delivery/application checkpoints and retry failed targets without
  another edit, including after watcher restart. Metadata-only edits do not refresh.
- Keep Docker watcher checkpoints and locks owned by the host operator so native
  CLI inspection and watcher takeover work with private permissions on Linux.
- Bound provider transport waits, reject missing MongoDB collections as invalid
  input and privately deliver explicitly selected remote environment files.
- Stop Kubernetes identity, backup and restore helper Pods gracefully instead of
  waiting for forced termination after their work finishes.
- Clear the legacy rolling-update settings when upgrading StatefulSets to explicit
  activation, for both generated manifests and direct Helm upgrades.

### Changed

- Route documentation-only CI changes to Sphinx without code or infrastructure
  tests. Reuse complete, identical dev candidates during main promotion, verify
  their original artifacts and refresh security scans without rebuilding images.
  Missing or expired evidence requires full validation; failed candidates block
  promotion. Keep scheduled security and repository checks independent of PRs.
- Reduce reconciliation overhead for large YAML inventories while retaining strict
  input validation and the existing provider fingerprint format.
- Release packages, chart and native images pass one artifact-based promotion gate.
  Existing conflicting versioned artifacts cannot be silently overwritten.
  Rehearse image, multi-architecture index and chart publication in a disposable
  registry; recognize missing GHCR versions and verify image identity with both
  classic and containerd Docker stores.
- Check bounded load before expensive release checks, reuse candidate builds and
  run independent external groups concurrently without duplicating CLI contracts.
  Disposable container cleanup removes anonymous test volumes and preserves
  borrowed candidate images.
- Raise the required line coverage to 95%, with a project target above 97% and additional
  tests for interrupted recovery, process cleanup, identity and platform boundaries.
- SQLite cluster bootstrap now requires an initialized provider PVC. Missing input
  does not become an empty policy. See the recovery runbook for migration actions.

## [1.3.0] - 2026-07-08

### Added

- Added schema v2 named SSH keys with name, fingerprint, comment, disabled
  state, timestamps, expiry, source, metadata, rotation, rename, import, and
  per-key enable/disable workflows.
- Added `sftpwarden init --user-schema 1|2`; new projects default to schema v2,
  while quick-start/simple deployments can choose schema v1 explicitly.
- Added command-first user/key commands under `sftpwarden user ...` and
  `sftpwarden user key ...`.
- Added provider schema inspection and explicit migration commands:
  `provider schema show`, `provider schema migrate`, and `provider keys migrate`.

### Changed

- Schema v1 `public_keys` remains a supported simple user format, not a
  deprecated legacy mode.
- Runtime refresh writes only active keys to `authorized_keys`; disabled and
  expired named keys are excluded.
- YAML, CSV, SQLite, MySQL, MariaDB, PostgreSQL, and MongoDB providers can read
  and write schema v1 or schema v2 data.

## [1.2.1] - 2026-06-29

### Added

- Configurable Kubernetes user data PVC sizing for manifests and generated Helm
  values.
- Configurable Docker Compose healthcheck timings and Kubernetes/Helm runtime
  probe timings.
- Pluggable watcher backends with auto-detection for Windows Task Scheduler,
  macOS launchd, Linux systemd/OpenRC/runit/supervisord, and Docker fallback.
- Backend-specific watcher uninstall plans for explicit uninstall, backend
  replacement, and removal of the last remote local-sync context.
- Kubernetes and Helm init now create the default namespace automatically with
  `--yes`, while still supporting explicit namespace selection and strict
  no-create behavior.

### Changed

- Watcher installs now default to `auto` instead of assuming systemd.
- Windows native watcher sync uses OpenSSH `scp` for provider file uploads.
- Kubernetes YAML/CSV providers are treated as declarative deploy inputs:
  deploy, `kube apply`, and Helm upgrades copy the rendered local provider file
  into the provider PVC during rollout; database-backed Kubernetes providers
  remain refreshable through `kubectl exec`.

### Fixed

- Improved Windows and cross-platform CLI/test compatibility outside the Linux
  runtime container.
- Runtime containers now clamp inherited `nofile` limits before starting OpenSSH
  so Kubernetes chrooted `internal-sftp` sessions do not stall on platforms that
  expose extremely high open-file limits.

## [1.2.0] - 2026-06-27

### Added

- Official Kubernetes manifests and Helm chart for single-runtime deployments.
- `sftpwarden kube` and `sftpwarden helm` command groups.
- Kubernetes and Helm deployment targets for `sftpwarden init` and `sftpwarden deploy`.
- Kubernetes ConfigMap, Secret, PVC, Service, StatefulSet, and runtime health probe rendering.
- Documentation and examples for Kubernetes deployment and provider recommendations.

## [1.1.0] - 2026-06-23

### Added

- SQLite, MariaDB, and MongoDB providers.
- Provider import, export, and copy commands for moving users between providers.
- Project backup and restore commands for config, provider snapshots, host keys,
  and runtime state.
- Project and runtime health checks, plus Docker Compose healthcheck generation.
- Examples and documentation for SQLite, MariaDB, MongoDB, transfer, backup,
  restore, and health workflows.

### Changed

- Runtime Docker image installs official database provider extras for MySQL,
  MariaDB, PostgreSQL, and MongoDB.
- Watcher and deploy logic treat SQLite as a local provider file that can be
  synchronized for remote local-sync contexts.

## [1.0.0] - 2026-06-20

### Added

- Production-ready Typer/Rich CLI for init, validate, plan, deploy, compose, refresh,
  sync, watch, contexts, providers, users, watcher management, and runtime commands.
- Local, remote local-sync, and remote-only context workflows with Docker Compose,
  SSH, rsync, critical-context confirmation, and active context handling.
- YAML, CSV, MySQL, and PostgreSQL providers with user listing, add, update,
  remove, SQL table creation support, and provider registry.
- Lightweight OpenSSH runtime image, watcher image, chroot-oriented user isolation,
  UID/GID allocation, persistent runtime state, host key persistence, and refresh
  planning.
- Public documentation, examples, Sphinx site, CI, Docker, release, and security
  workflows for the first stable release.

### Security

- Conservative defaults for secrets, plaintext password rejection in provider data,
  explicit destructive user-data deletion, restricted OpenSSH SFTP runtime, Docker
  image scans, dependency audit, SBOM generation, and OpenSSF Scorecard workflow.
