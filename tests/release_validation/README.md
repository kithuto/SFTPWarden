# SFTPWarden Release Validation Suite

When updating Alpine, musl, OpenSSL or vsftpd, build both runtime variants
and run the native AMD64 and ARM64 load and policy groups. Check the pinned
Alpine recipe and source checksums in `docker/runtime/build-vsftpd.sh`.
On AMD64, review every rule in `vsftpd-musl.patch` against the new source.
The plain FTP and explicit FTPS tests in `test_same_path_legacy_probe`
check the session's additional seccomp filter on AMD64 and exercise file
operations on both architectures. Keep the port-conflict and negative TLS
cases enabled. An emulated test cannot replace either native job.

## Candidate groups and evidence

Review the [support matrix](../../docs/support-matrix.md) for version
boundaries. Run `docker context show`, `kubectl config current-context` and
`kubectl get nodes` before choosing disposable targets. Set
`SFTPWARDEN_RELEASE_KUBE_CONTEXT` explicitly. Keep credentials, inputs and
backups in owned private temporary directories. Register cleanup first.

| Router group | Main cases | Required execution |
| --- | --- | --- |
| `contracts` | CLI help, invalid options and persisted mutation effects | Installed package |
| `load` | Reference SFTP plus two mixed workloads | Native AMD64 and ARM64 image jobs |
| `policy` | Shared access, scoped credentials, expiry, TLS and process failure | Both native external jobs |
| `deployment` | Managed FTP ports, batch activation, Compose and deployment changes | Both native external jobs |
| `delivery` | Watcher and SSH delivery, remote manager, database transport | Both native external jobs |
| `databases` | Concurrent writers, read-only policy and protected manager changes | Both native external jobs |
| `recovery` | Conversion, fresh restore, mixed readers and database recovery | Both native external jobs |
| `cluster` | Manifest and Helm PVC recovery, migration and passive Services | Two groups per architecture plus AMD64 for 1.3.0 |

Run `python -I tools/run_release_gates.py GROUP --collect-only` with the
candidate installed. The router checks duplicate IDs and assignment before
selection. Recovery CI installs the SHA-256 verified 1.4.3 wheel separately
with locked database dependencies. Set `SFTPWARDEN_LEGACY_PYTHON` to that
interpreter to include all six migration cases locally. Missing cases block
that run. The portable `release_legacy_reader` marker survives the ARM64
filter for `release_upgrade`. A candidate-only collection excludes the
historical file matrix and cannot establish interoperability.

### Review the evidence

[Acceptance assignments](acceptance.json) link requirements to scenarios,
regressions and representative assertions. The [execution inventory](inventory.json)
lists the exact module, test and parameter combinations independently of
pytest discovery. Review changes to both files with the behavior they protect.
An added test needs an owner and an inventory entry. Never regenerate the
inventory to clear a failing gate without reviewing every difference.

The installed registry renders every public help path in process. Four
representative help commands and root usage also start new processes.
Configuration tests copy isolated templates and check actual mutations.
The installed credential workflow uses a private terminal for confirmation,
recovery-code replay rejection and disclosure. Do not record that terminal.

In the full route, each native job requires successful setup, execution and
teardown. [The evidence checker](../../tools/release_evidence.py) validates
the selected node IDs against the inventory and joins 18 receipts by commit,
workflow attempt, installed wheel digest and native runtime and watcher image
IDs. It checks the SHA-256 digest of the JUnit file stored alongside each
receipt. A missing job, skipped
test, new unassigned parameter, stale result or mixed artifact blocks the
aggregate. Re-run the complete candidate after a partial retry. Use
`SFTPWARDEN_GATE_PROFILE=current` for complete non-cluster CI groups. Cluster
jobs use `a` and `b` on both architectures and `upgrade` for the separate AMD64
job using the published 1.3.0 runtime. Local subsets do not produce qualifying receipts.

The 1.4.3 upgrade cases run on both architectures. Fetch the complete Git
history for the original chart. The manifest case renders with the original
runtime. The chart case waits for the OnDelete pod and verifies its existing
host-key claim. Both retain data and host identity across failure and retry.
The full workflow also checks the native credential store on Python 3.14
once per hosted OS. It uses two local profiles on the same runner. Never
run this check against a personal profile.

Before production, run the [target acceptance checklist](target-acceptance.md)
for each applicable installation. External client networks and independent
hosts require separate evidence. An internal Service transfer alone never
establishes external reachability.

## Reproduce the 1.4.3 upgrade inputs

[legacy_143.py](legacy_143.py) runs explicitly in an isolated historical
installation. Keep this environment separate from candidate collection. Use
a disposable local Docker engine with Compose, Helm, OpenSSH clients, Python
3.14 and a private temporary directory. Inspect the selected Docker context
before running. The following example assumes a clean engine with neither
platform of the historical image present.

```bash
(
  set -eu
  umask 077
  image=ghcr.io/kithuto/sftpwarden:1.4.3@sha256:9efcdd13ecd80803d356d7004743cc85597ee33fc47e8b0ef21b3cd4fa77db11
  if docker image inspect "$image" >/dev/null 2>&1; then
    echo "Use a clean engine or borrow the existing image without removing it."
    exit 1
  fi
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  python3.14 -m venv "$work/venv"
  py="$work/venv/bin/python"
  "$py" -m pip download --only-binary=:all: --no-deps -d "$work" sftpwarden==1.4.3
  wheel="$work/sftpwarden-1.4.3-py3-none-any.whl"
  echo "66cccaa4e6b367e39cd3d60644621be2c421892099b2b74567b680ddc5aff19d  $wheel" | shasum -a 256 -c -
  "$py" -m pip install "$wheel" pytest
  helm pull oci://ghcr.io/kithuto/charts/sftpwarden --version 1.4.3 -d "$work"
  export SFTPWARDEN_143_CHART="$work/sftpwarden-1.4.3.tgz"
  export SFTPWARDEN_TEST_INSTALLED_ARTIFACT=1
  trap 'rm -rf -- "$work"; docker image rm "$image"' EXIT
  docker pull "$image"
  "$py" -I -m pytest tests/release_validation/legacy_143.py --run-release-validation \
    -o junit_family=legacy --junitxml="$work/baseline.xml" --tb=short
)
```

Each case checks the installed reader, renders the pinned chart, runs Compose
on loopback, performs real SFTP operations, verifies a maintenance archive
and starts a fresh restore. The fixture retains the live project and archive
only for the lifetime of the test. The `legacy_143` JUnit property contains
the public host fingerprints, client path and expected file metadata. Inspect
it inside the subshell if needed. Never publish project directories, private
keys, provider snapshots or archives. The chart check is offline. Cluster
activation and mixed-version SQL readers require separate live tests.

## Schema v3 mixed-reader validation

With the verified 1.4.3 wheel installed separately, run the file-provider
matrix from the candidate environment. The isolated legacy process creates
the original project and archive, then checks rejection of newer manifests
and preservation of disabled access after migration.

```bash
SFTPWARDEN_LEGACY_PYTHON="$py" python -m pytest --run-release-validation \
  tests/release_validation/legacy_143_migration.py
```

Install the verified historical wheel above with its `mysql`, `postgres` and
`mongodb` extras into a separate private environment. From the candidate
environment set `SFTPWARDEN_LEGACY_PYTHON` to that environment's absolute Python
executable and run the database matrix against disposable Docker instances.

```bash
python -m pytest tests/release_validation/test_database_restore.py \
  --run-release-validation -k v3_storage -vv --tb=short
```

Without the historical interpreter this verifies candidate behavior only.
The isolated 1.4.3 process checks both the ordinary SQL projection and an
attempt to select encrypted data as an account password. Keep full protocol
login and downgrade validation separate from this storage test.

## Folder maintenance

Use the candidate runtime image on the selected Docker engine. Cluster tests
also need that image available to the disposable cluster and a local Docker
engine for the independent restore. Check both contexts before running.

```bash
python -m pytest tests/release_validation --run-release-validation \
  -k 'folder_lifecycle or folder_over_ssh or folder_on_pvc or conversion_fences' -v
```

The Compose, SSH and cluster cases create a sparse oversized file inside
private test storage, verify rejection with the same SFTP connection open,
restore the successful capture on a fresh Linux root and check retirement
and destruction. The Compose case restarts during a hold. Cluster cases
replace the Pod before deploying updated provider input. Disposable containers
exercise the packaged FTP and explicit FTPS listeners during cancellation.

## Shared SFTP runtime

Run the following on disposable Linux storage for the source and wheel
runtime images, on native arm64 and amd64. Set `SFTPWARDEN_RELEASE_RUNTIME_IMAGE`
to the image under test. The tests require Docker, OpenSSH clients, available
loopback ports and OpenSSL with support for `req -addext`. They create synthetic
accounts in disposable containers. The harness directly supplies test ports
and short-lived read-only TLS material. The managed Compose and Service flows run separately in
[test_ftp_delivery.py](test_ftp_delivery.py).
Include IPv6 loopback inside the test container. Repeat these tests on updates
to vsftpd, its PAM service and the OpenSSH session patch.

```bash
python -m pytest tests/release_validation/test_shared_runtime.py \
  --run-release-validation -vv --tb=short
```

When updating OpenSSH, review the pinned Alpine revision, APKBUILD digest,
package version, patch order, source license and request extensions together.
Rebuild both runtime targets. The isolated build checks the managed session
binary through a loopback transfer. Repeat private controls, storage probes,
mode and metadata denials, active-session revocation and concurrent writers
before accepting the new binary.

## Candidate validation

Management-update cases exercise real owning pip, pipx and uv installations in
private temporary environments. Watcher-update cases replace actual Docker and
Linux supervisord processes, retain checkpoints and verify their versions. The
coordinated-upgrade case checks refusal without consent and actual deployment of
every registered context after consent. Native Windows Task Scheduler and macOS
launchd replacement require separate isolated hosts; mocked command ordering is
not evidence that these native lifecycle checks passed.

Local runs can set `SFTPWARDEN_RELEASE_BUILDER` to a disposable Buildx builder.
Test image builds then use that builder and load their outputs. Register ownership
before creating it and remove the builder and its cache after the run. Fixtures
remove their own containers with anonymous volumes and preserve borrowed image
tags; never use global Docker pruning as test cleanup.

The candidate gate installs the built wheel and verifies that imports come from
that installation, then exercises the exact image/chart artifacts recorded in the
candidate inventory. `SFTPWARDEN_TEST_INSTALLED_ARTIFACT=1` enables the import
guard. Runtime and watcher images can be selected using the fixture environment
variables documented in `conftest.py` and the watcher SSH module.
The package gate also installs the candidate sdist in an isolated environment and
exercises local user, provider and recovery workflows through that installation.

Ordinary code PRs targeting `dev` run Linux coverage and quality checks with
the applicable security checks. They produce no release evidence. CI runs
the full gates for version changes, unknown diffs and integration of new code
on `dev`. Documentation-only changes run Sphinx instead.
Pushes to `dev` and promotion to `main` can reuse a completed,
successful dev push or manual validation with an identical Git tree, including
tests and workflows.
It verifies the full-validation receipt, source run, original artifact hashes
and version, then scans the same images again with current vulnerability data.
Missing or expired evidence requires full validation; a matching failed or
cancelled candidate blocks promotion. No external test is reported as newly run
when its result was reused. See [CONTRIBUTING.md](../../CONTRIBUTING.md) for routing,
branch protection and retry behavior.

The infrastructure-free deployment-preview contract substitutes deterministic
read-only version and cluster probes while exercising the installed CLI. It checks
the reported source version, generated operations and unchanged input files.
Live SSH, Compose and cluster gates verify the actual probes and effects; fictional
contract endpoints must never be contacted. Disposable SSH gateways and SFTP
runtimes use explicit host ports so outage/restart and maintenance preserve their
endpoints and delivery checkpoints. Port-allocation collisions retry only startup;
they do not extend recovery deadlines or suppress unrelated errors.

CI checks bounded load first on each native image. The installed CLI contracts
run once, independently of architecture. Five external groups then run in parallel
on both architectures, alongside the cluster gates, using the exact same recorded
image archives. `tools/run_release_gates.py` assigns every collected case to one
group and rejects unassigned external tests. Adding a new external module requires
assigning it to a group; nothing is silently omitted. Every group remains required
by `Release aggregate`. Reports include the slowest cases so the execution layout
can be adjusted using measurements.
Each native architecture runs two independent Kind clusters. Group `a` runs the
Helm cases and the custom Secret identity check. Group `b` runs the manifest
cases and the PVC identity check. Each group covers 11 cases, including one
1.4.3 upgrade. The five 1.3.0 upgrades run separately on AMD64. To compare CI
costs, sum all five job durations including cluster setup and teardown. Measure
elapsed time from the first cluster job start to the last completion.
Each external or cluster job stops at its first failure; a passing run still
executes its complete assigned group. Failed groups block publication, and their
unexecuted cases are not counted as passing.
Each external CI group has its own Docker daemon. Running groups concurrently
against one local daemon requires coordinated ownership of shared images; do not
let one group's cleanup remove another group's dependencies.

The Ubuntu/Python 3.14 ordinary job also enforces coverage, so CI does not repeat
that full test run in the quality job. Package validation inspects the candidate
build used downstream, avoiding a second distribution build solely for CI checks.
Integrations cover all four Python versions on Linux and 3.11 and 3.14 on
macOS and Windows. Version changes, manual validation and unknown diffs
require all twelve OS/Python pairs, including for candidate reuse.
New commits supersede older in-progress validation on the same development branch
or PR. Production promotion on `main` is never interrupted by this rule.

`release_upgrade` uses the actual published 1.3.0 image, which has an amd64 runtime
only. Native arm64 jobs explicitly exclude that legacy-only subset; they still
run candidate runtime/provider/cluster gates. Do not describe an excluded upgrade
as a passing native arm64 upgrade test.
Legacy cluster upgrades preserve their deployment mode: manifest cases use the
1.3.0 image's renderer and `kubectl apply`; Helm cases use the recorded 1.3.0
chart. Chart resources and CLI manifests have different immutable selectors,
so switching between them is not a version-upgrade test.

`release_systemd` requires a disposable Linux host with an active systemd manager
and passwordless service administration. Set
`SFTPWARDEN_DISPOSABLE_SYSTEMD_RUNNER=1` only on that host. macOS/Windows cannot
establish native systemd behavior. Selecting the gate without its prerequisites
fails; exclude it explicitly when reporting a narrower local run.

The bounded load gate covers 100/1,000 users, three keys per user, 20 concurrent
authenticated transfers and repeated provider outage/recovery cycles. Its fixed
convergence budget is 25 seconds with a 10-second sync interval. It records timing,
environment and process/resource samples. These are reference workloads, not
universal capacity guarantees.

In each mixed run use ten SFTP clients and ten passive clients, split evenly
between shared and private accounts. Run plain FTP on isolated networking
and explicit FTPS separately. Generate ephemeral keys, a certificate and
random payloads. Validate trust and TLS data session reuse. Each client
uploads and reads back 256 KiB for byte comparison. Allow 10 seconds for
login, 60 for transfers and less than 10 for no-op reconciliation. Check
session cleanup and last-good access during a provider outage. After one
warm-up, retain three samples per size and the lifetime cgroup v2 peaks
through recovery. Reject peaks over 256 MiB or 128 tasks. Retain the
`mixed_load` JUnit property alongside image digests. The SFTP-only test
limits client bandwidth. Avoid comparing its throughput directly to the
unthrottled mixed cases.

Use free loopback ports and Linux storage. In Kind, test LoadBalancer via
the internal Service and validate external ingress separately where a real
balancer exists. Check for remaining namespaces, containers, anonymous
volumes and borrowed tags after cleanup. Keep only redacted results.

The deployment group also rehearses publication against an owned loopback OCI
registry: native image manifests, a two-platform index, `latest`, and the Helm
chart. It checks readback, retries and conflicting-byte rejection without writing
to GHCR or PyPI. Registry containers, anonymous volumes and temporary image tags
are removed afterward; existing registry images are preserved.

This folder contains opt-in end-to-end tests for major release validation. These
tests run SFTPWarden like a real operator: subprocess CLI calls, isolated
`SFTPWARDEN_HOME`, temporary project roots, real files, real Docker Compose,
real provider databases in Docker, and real Kubernetes/Helm commands.
Assertions should check effects, not just exit codes: generated config files,
provider content, context registry state, watcher metadata and rendered files,
sync targets, deploy plans, Kubernetes/Helm resources, runtime health, and
actual SFTP behavior where applicable.

Normal unit/integration tests cover the fast contract on every run. This suite is
used by the candidate workflow and for explicit local validation. It uses Docker,
databases, clusters,
real subprocesses, and real network ports when the behavior only proves itself
end to end. For example, the Docker Compose runtime test edits several values in
`sftpwarden.yaml` by hand, runs `sftpwarden deploy`, and then verifies that the
generated Compose file and live container reflect the new port, healthcheck, and
restart policy.

`test_mutation_effects_matrix.py` is intentionally data-driven from the
code-registered config and context command lists. When a new project config path
or context field command is added, release validation must define a real value
and assert the persisted file or registry effect.

They are intentionally excluded from normal `pytest` and `tox` runs. Run them
only when explicitly validating a release:

```bash
python -m pytest tests/release_validation --run-release-validation -vv --tb=short
```

Useful subsets:

```bash
python -m pytest tests/release_validation --run-release-validation \
  -m "release_validation and not release_external"

python -m pytest tests/release_validation --run-release-validation \
  -m "release_docker"

python -m pytest tests/release_validation --run-release-validation \
  -m "release_databases"

python -m pytest tests/release_validation --run-release-validation \
  -m "release_kubernetes or release_helm"
```

## External Requirements

On native Linux, the Docker gates create private files owned by runtime users.
The test runner needs passwordless `sudo rm` for cleanup of its own pytest
temporary directories. Cleanup validates each target against the registered test
directory; it never prunes unrelated Docker resources or changes runtime modes.
The existing-target recovery drill also requires passwordless administration of
the candidate Python executable: it first verifies that an unprivileged in-place
restore is refused, then runs only the restore command as an administrator and
checks that the normal operator retains access to project files.

The focused Compose recovery drill is:

```bash
python -m pytest tests/release_validation/test_fresh_recovery.py \
  --run-release-validation -vv --tb=short
```

It captures YAML/CSV/SQLite runtimes during explicit maintenance. Fresh-target
cases damage the original provider before recovering into an empty project.
Existing-target cases change user data, verify the safety archive and progress
journal, and require the runtime to remain stopped after restoration. Both routes
activate the recovered project as a separate action. They verify pinned SSH
identity, numeric UID/GID, `0600` and `000` files, subsequent download/upload, and
the running/stopped maintenance contract. The module builds one disposable
candidate image and removes
owned containers, images, project files and credentials. It does not establish
remote, Kubernetes, external-database or native Windows recovery readiness.

For project/provider restoration against real databases:

```bash
python -m pytest tests/release_validation/test_database_restore.py \
  --run-release-validation -vv --tb=short
```

This checks safety capture, checked replacement and concurrent-edit rejection
with PostgreSQL, MySQL, MariaDB and a MongoDB replica set, including explicitly
selected empty namespaces. Standalone MongoDB must reject bulk restoration without
changing policy. `test_external_runtime_recovery.py` separately exercises runtime
maintenance and fresh SFTP recovery with data, ownership and trusted host identity
against each transactional engine/topology.

- Docker and Docker Compose v2 for runtime and database provider tests.
- `ssh-keygen` and `sftp` for the real SFTP round trip.
- `kubectl` configured against a disposable-capable cluster for Kubernetes tests.
- `helm` configured against that cluster for Helm tests.
- SFTPWarden provider extras installed for real database tests:
  `mysql`, `mariadb`, `postgres`, and `mongodb`.

Use Python 3.13 or later for the full development setup, documentation
and release packaging. CLI compatibility tests still cover 3.11–3.14.

```bash
python -m pip install -e ".[dev,docs,mysql,postgres,mongodb]"
```

## Cleanup Contract

Every test uses temporary project directories and an isolated
`SFTPWARDEN_HOME`. External tests register cleanup callbacks to remove generated
Compose resources, Docker containers, Docker images that were absent before the
test, Helm releases, and Kubernetes namespaces.

Database tests reuse only the image pinned by digest within one pytest
session. Each case creates and removes its own container and storage. The
session removes images it pulled after the last test and leaves pre-existing
images untouched. Failed image inspection blocks allocation.

Recovery deletes both owned namespaces together and waits for both deletions.
The manifest ClusterIP case checks Secret retention across its FTP, FTPS
and disabled revisions without deploying extra revisions just for cleanup.

The Docker runtime test temporarily builds/tags `sftpwarden:local` because that
is what source checkout Compose deployments use. If that tag existed before the
test, the suite retags the original image ID at cleanup. Restoring an alias never
deletes a borrowed candidate image by its ID.
Container cleanup also removes that test container's anonymous volumes. Named
volumes are preserved unless the test explicitly owns and removes them; global
volume pruning is never part of cleanup.

## Adding New Coverage

When adding a user-facing command or behavior:

- Ensure it is registered on the Typer app; `test_cli_surface.py` discovers
  public commands from code automatically.
- Add a happy-path subprocess flow when users are expected to run it directly.
- Add at least one controlled failure assertion with no Python traceback.
- Assert the concrete effect the command promises: file content, JSON state,
  deployment plan, watcher file, provider row/document, or live resource.
- Put infrastructure-dependent behavior behind the appropriate marker:
  `release_docker`, `release_databases`, `release_kubernetes`, or `release_helm`.
- Register cleanup before creating external resources whenever possible.
