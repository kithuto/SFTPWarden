# SFTPWarden Security Policy

**[Report a vulnerability privately on GitHub](https://github.com/kithuto/SFTPWarden/security/advisories/new)**

Sign in to GitHub to submit a report. You can also open the repository's
**Security** tab, select **Advisories**, then **Report a vulnerability**.
If you are unsure whether a bug has security implications, use the private
form. Keep sensitive details out of public issues, discussions and pull requests.

## What to report

Report any behavior that could compromise a deployment or an official release,
including cases like these.

- A disabled user or a revoked key can start a new SFTP session.
- A user can escape the chroot or read or modify another user's files.
- The CLI, a provider or the watcher accepts unsafe input that bypasses
  validation or runs unintended commands over SSH, rsync or scp.
- Logs, images, documentation or deployment files expose credentials, or
  the watcher can read SSH keys it does not need.
- A build or release workflow allows an untrusted change to reach an official
  Python package, container image or Helm chart.

## What to include

Share what you know, even if you cannot reproduce the problem consistently.

- The affected component and version or commit. When relevant, include the
  output of `sftpwarden --version`, the deployed image tag or digest, and the
  Helm chart version.
- The deployment method, provider and permissions needed to trigger the issue.
- Minimal steps using synthetic accounts and data in an environment you are
  authorized to test. Describe the expected behavior and what happened instead.
- Who could gain access, what data or operations are affected, and whether
  the issue is already public or you have observed active exploitation.

**Never attach a backup archive, private key, password, token, database
connection string or real user data.** Redact logs, screenshots and
configuration excerpts before sharing them, even in a private report.
If a credential has been exposed, revoke or rotate it promptly.

## Coordinated disclosure

Use the private report to discuss reproduction, affected versions, mitigations
and a proposed disclosure timeline with the maintainer. If you have a
publication deadline, include it in the initial report. Please coordinate
public disclosure so operators have time to apply a fix or mitigation.

Check [published security advisories](https://github.com/kithuto/SFTPWarden/security/advisories)
for affected versions and workarounds, and [release notes](https://github.com/kithuto/SFTPWarden/releases)
for available fixes.

## Supported versions

Security fixes target the minor version series of the
[latest stable release](https://github.com/kithuto/SFTPWarden/releases/latest).
Use the latest patch in that series. The maintainer may backport a high-impact
fix to an older series when practical.

## Deployment responsibilities

Operators are responsible for host hardening, firewall rules, patching,
monitoring, secrets and backups. Before exposing a server to the internet,
review the host, container mounts, SSH settings and provider data. See the
[security guide](docs/security.md) and [recovery runbook](docs/recovery.md).
