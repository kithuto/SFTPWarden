# Qualify an installation on independent targets

The release workflow qualifies the built artifacts on the environments in
the [support matrix](../../docs/support-matrix.md). Use this checklist before
putting a specific installation into production. Keep the two records
separate. Never infer an independent observation from a CI result.

Use the [release suite](README.md) on dedicated hosts. Keep SFTP as the
baseline. Run plain FTP only on a trusted isolated network with disposable
credentials. Review the endpoint, context, namespace, engine and storage
before each run. Register disposal before creating any resource. Never
reuse a real keyring, account, cluster namespace or volume.

## Record each observation

Use one row per scenario, target, provider, schema, transport, address family,
architecture and fault point. Record the commit, wheel hash, image IDs, chart
digest, client and daemon versions, operation identifier, elapsed time,
expected result, observed result and cleanup. Use only public identifiers
and synthetic file checksums. Disable shell tracing and terminal recording.
Keep secrets, private logs, provider rows and backups out of reports.

The [assignment file](acceptance.json) covers five targets. Repeat these
sequences for each target in use (local Compose, SSH local-sync, SSH
remote-only, Kubernetes manifests or Helm). Use a fresh project per
destructive variant. Test each deployed architecture natively. Only the
1.3.0 image cases are AMD64-only. Record why a variant does not apply.
Record passed, failed, blocked, skipped and unrun separately. Require a
successful comparison and cleanup before marking a row passed. Missing
observations block production use of that target even if a related automated
test passed.

## Independent clients and authorities

- Pin the host key on a separate client machine. Use unique SSH keys and
  passwords per account, a random file and a different sentinel for each
  root. Keep an authenticated control session open. Verify both contents
  and numeric ownership on storage before and after each change.
- Start with FTP off. Repeat protocol-dependent cases for plain FTP and
  explicit FTPS on separate deployments. Use IPv4 PASV and EPSV, then IPv6
  EPSV. Inspect the negotiated passive port and verify both directions over
  NAT. Reject an untrusted, expired or changed chain and a protected client
  without session reuse. Verify SFTP remains available during FTP denial.
- In local-sync pause the watcher before each change, compare the remote
  revision, restart it and verify acknowledgement only after application.
  In remote-only perform the authoritative edits on the service host. Use a
  second administrative machine without a local project copy.
- For both cluster modes use an independent client pod for ClusterIP,
  the node address and assigned ports for NodePort, and an external client
  outside the cluster for LoadBalancer. Wait for a real ingress address,
  allow the client network and verify the certificate against that address.
  An internal Kind result covers only the internal route. Rotate the Secret,
  restart, repeat the transfer and confirm removal of the previous endpoint.

## End-to-end acceptance

| Cases | Action | Observable result |
| --- | --- | --- |
| V01, V17, V35 | Follow the [upgrade checkpoints](../../docs/upgrading-to-1.5.md) on a fresh install and an installed 1.4.3 service with private files, password, key-only and disabled accounts. Interrupt before migration and attempt a downgrade after migration. | Login, ownership, file checksums and host identity survive restart. No FTP ports or processes. Old readers cannot expose a v3 credential. YAML IDs wait for capable readers. |
| V02–V04, V06, V26 | Run the [Alice, Bob and Carol workflow](../../docs/shared-folders.md). Add another customer with identical filenames. Repeat on a nested upload path with files created as 0600 and directories as 0700. Test conflicting member paths and obsolete generations. | The original root is private. After conversion both members edit the same file in both directions. Carol and the other customer cannot see it. No links, permission changes or alternate paths alter an unrelated sentinel. |
| V05, V22, V24, V25 | Repeat the withdrawal table below with open channels and data transfers. Detach, restart and attempt reactivation without assignment. Reassign while disabled. Remove first and last members with both missing-user policies. Retire, hold a file open, destroy after closing it and reuse the ID. | Only affected sessions close. Retained files survive membership removal. Stale confirmation and outstanding handles block destruction. Old bindings cannot access a new generation. |
| V07, V32, V33 | Before and after fencing, capture, movement, publication, verification and admission, stop the disposable process, restart and resume with the original operation ID. Repeat with disabled accounts retaining keys, insufficient space, changed content and stale previews. Repeat on detach, retirement and destruction. | Verify backup and ownership first. A failure preserves the authoritative tree. No duplicate move, stale approval or unintended admission. A replay after completion has no additional effect. |
| V08–V11, V15, V23 | Follow [legacy access](../../docs/legacy-ftp.md). Compare individual and global selection. Cancel the last prompt. Try a mismatched password, missing input, failed deployment and clearing one preference under global selection. Repeat each pair of off, plain and explicit TLS with single edits, merge and replace. | Unreviewed grants never work on the old listener. No staged credential works before admission. Plain mode needs independent consent. Verify the approved password with an actual transfer, then remove the listener. |
| V12, V13, V21 | Delay refresh after publication. Disconnect the provider or watcher, supply a malformed source, then an intentional empty source. Stop each required daemon independently. | A saved edit alone cannot report applied. Missing input keeps last valid state. Explicit denials still work. Check health, receipts and actual login after convergence. |
| V16, V29, V42 | Capture [backups](../../docs/recovery.md) with and without data before and after detach, with enabled and sealed managers. Restore v1/v2 archives, v3 configuration, runtime and full conversion archives on an empty second host. Repeat over an occupied destination and with missing TLS material. | One copy of each shared file. Configuration-only recovery warns and cannot replace existing data. Verify pinned host trust, owners, identity reservations, membership, protected SQL keys and manager generation. Require explicit FTPS replacement approval before login. |
| V27, V28, V30 | Synchronize two clients at open, rename, overwrite and unlink. Interrupt a transfer. Rotate and explicitly promote an FTP-only password with SSH password login enabled and disabled. Scan output, history and artifacts for private markers in memory. | Check file contents through both protocols. A withdrawn method stops working. A key still works independently. No unintended SSH password login or secret in diagnostic output. |
| V34–V37 | Run the [manager guide](../../docs/password-manager.md) with and without a terminal, including opt-out, weak-master refusal and explicit confirmation. Issue and rotate two credentials, retain a third control and interrupt the batch at each boundary below. | Setup decisions persist per context. Verify each stored value against its current verifier and a real login. A locked store or unresolved proposal cannot prevent revocation. |
| V38–V41 | Use two isolated administrator profiles on different hosts. Re-register the same context and create another on the same SQL source. Seal, edit upstream, reopen, change the master, replace the recovery code, recover and replay. Preview reset with lost secrets, confirm context and revision and rotate just one account. Preview deletion separately. | One shared store per context. An unrelated context cannot unlock it. Stale entries cannot be revealed. Old codes and grants fail. Reset leaves login intact. Only newly enrolled or rotated values are available. |

### Interruption boundaries and controls

For V21 and V37 use a reviewed batch with two missing passwords. Pause
immediately before and after staging, provider replacement, each delivery,
refresh, admission, receipt, manager publication and acknowledgement. Stop
the administrator at each point. Reopen from a fresh process. Try retry,
cancellation, withdrawal and rotation of the first account. Repeat after an
independent edit, disable, expiry, removal and recreation. Compare the second
issued credential and untouched control in memory. Unpublished inputs can
be cancelled. Published matches must remain recoverable. A mixed revision
requires explicit review and a partial merge requires unlock. No step may
release access after cancellation. Check both ordinary and conversion
backups during each interruption. Inconsistent capture must fail.

| Change | SFTP | FTP and FTPS |
| --- | --- | --- |
| Disable, remove, detach, reassign or convert | Close affected sessions before cutover | Same |
| Revoke one SSH key or let it expire | Close channels authenticated by that key | Preserve |
| Rotate or withdraw a password | Close sessions using that password | Close sessions using that password |
| Withdraw the last FTP grant | Preserve | Close affected sessions |
| Comment edit or clear an individual flag still covered globally | Preserve | Preserve |

### Additional gates

- **V14, V20, V26, V31.** Use YAML, CSV, SQLite, PostgreSQL, MySQL,
  MariaDB and MongoDB. Repeat forward migration from v1 and v2, including
  interrupted writes, read-only projections, missing scope and contradictory
  hashes. Compare the original reader and candidate against each SQL engine
  with independent administrators. Check protected backups, historical
  reader denial, one private and one shared login, and a mismatched remote
  SQLite key. Keep MongoDB standalone and replica set results separate.
- **V18.** Run the native load group without extra CPU limits. Require 100
  and 1,000 accounts, three keys, ten SFTP and ten FTP or FTPS clients, half
  private and half shared, 256 KiB in both directions, warm-up and three
  measured cycles. Keep peak memory at or below 256 MiB, at most 128 tasks
  and admission waits within two seconds. Check the recorded convergence,
  transfer and recovery limits in the executable test.
- **V19, V28.** Verify the installed wheel and sdist, both runtime variants,
  watcher and chart against their recorded digests. Check package contents,
  Helm history, failed commands and reports for synthetic secret markers.
- **V38–V41.** Use dedicated disposable macOS Keychain, Windows Credential
  Manager and Linux Secret Service profiles. Remember twice, revoke from
  another machine, retry with the keyring unavailable, reconnect and verify
  cleanup. Test immediately before and at 900 seconds. Confirm another
  context and an unrelated item survive. Delete only owned items and profiles.

Remove owned containers with anonymous volumes, temporary image tags,
namespaces, credentials, archives, gateways, test file systems and firewall
rules. Compare final storage with the pre-run inventory. Document any
incomplete cleanup and keep the result blocked until resolved.
