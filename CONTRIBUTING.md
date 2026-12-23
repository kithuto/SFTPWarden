# Contributing to SFTPWarden

Thanks for helping improve SFTPWarden. Bug reports, docs fixes, examples, tests,
security hardening, provider improvements and operational feedback are all welcome.

SFTPWarden is infrastructure software, so small, clear, well-tested changes are
preferred over large rewrites.

## Ways to Contribute

Found a bug? Open an issue with:

- what you expected to happen;
- what happened instead;
- your OS, Python version, Docker version and SFTPWarden version or commit;
- the exact command you ran;
- relevant logs or traceback with secrets redacted.

Have an idea? Open an issue describing the operational problem first. A short
example of the workflow you want is more helpful than a large design document.

Want to send code? Open a pull request to `dev`. For larger changes, start with an
issue so we can align on behavior before implementation.

## Branch Workflow

`dev` is the integration branch for contributions. `main` is protected and used
for production and release promotion by the maintainer.

Contributors should work like this:

1. Fork the repository.
2. Create your own branch from `dev`.
3. Develop and validate your change in that branch.
4. Open a Pull Request from your branch to `dev`.

```bash
git clone https://github.com/<your-user>/sftpwarden.git
cd sftpwarden
git remote add upstream https://github.com/kithuto/sftpwarden.git
git fetch upstream
git checkout -b dev upstream/dev
git checkout -b fix/my-change
```

After developing and pushing your branch, open the PR as:

```text
fix/my-change -> dev
```

Normal contribution PRs should not target `main`. The maintainer promotes accepted
changes from `dev` to `main` when preparing production or release updates.

## Development Setup

Use Python 3.13 or later for the full setup below. The CLI and its tests
support Python 3.11–3.14. On 3.11 or 3.12, omit the `docs` extra and use
a separate 3.13 or 3.14 environment for documentation and release packaging.

```bash
git clone https://github.com/kithuto/sftpwarden.git
cd sftpwarden
git checkout dev
python -m pip install --upgrade pip
python -m pip install -e ".[dev,docs,mysql,postgres,mongodb]"
sftpwarden --version
```

The `mysql` extra also enables MariaDB because both providers use PyMySQL. The
`mariadb` extra is an alias for the same dependency.

Install all four Python versions to run the full `tox` matrix.

## Daily Development Commands

When the complete code change is ready, run the full ordinary validation:

```bash
tox
```

During development, select only the environment relevant to the change:

```bash
tox -e py311
tox -e py312
tox -e py313
tox -e py314
tox -e lint
tox -e mypy
tox -e coverage
tox -e docs
tox -e package
tox -e audit
```

Batch related changes and use Python 3.14 for focused checks while iterating:

```bash
python -m pytest tests/cli/
```

Select tests for the changed behavior and failure/recovery paths. Run the full
ordinary `tox` matrix once the complete change is ready, including documentation.
If corrections follow, repeat the affected checks rather than an unchanged full
matrix. Runtime, deployment, watcher and recovery changes also require disposable
real-environment checks in [release validation](tests/release_validation/README.md).
Mocked tests and rendered manifests do not establish working SFTP or recovery.
Validate corrections locally before pushing another candidate. When changing CI
execution, compare measured elapsed time and total execution cost, preserve every
required gate and distinguish local evidence from checks requiring native hosts.

The ordinary coverage gate requires at least 95% line coverage, with a project
target above 97%. Add meaningful behavior and failure-path tests; do not
exclude executable code to meet the gate.

The release workflow runs on pushes and pull requests to `dev` and `main`, but
selects the work from the complete Git diff:

- Documentation-only changes build Sphinx without running Python tests, building
  images or starting Docker/Kubernetes environments. This covers `docs/`, the
  root documentation files. For a PR, the complete diff against its target must
  be documentation-only, not just its latest commit.
- Changes confined to workflow YAML files run actionlint, workflow policy
  tests and CodeQL for Actions. They skip platform tests, builds, fuzzing and
  external release validation. The aggregate check still gates the merge.
- Workflow changes combined with release or fuzzing helpers, the lock generator,
  their policy tests or Dependabot configuration run focused lint and tests.
  The contributor guide may accompany these changes.
  The exact list is `RELEASE_CI_FILES` in
  `tools/ci_candidate.py`. This route cannot publish or provide a reusable
  release candidate.
- Other PRs targeting `dev` run the ordinary suite with coverage on Linux and
  Python 3.14, lint, typing, docs, dependency audit, examples and applicable
  CodeQL and fuzz checks. A version change in `pyproject.toml`, an unknown
  diff or an unverifiable base version requires full validation. A quick
  run cannot issue a candidate receipt.
- Outside that PR route, updates confined to the CI, quality and security tool
  locks run the ordinary jobs without building release artifacts. The docs and
  release-checks locks use the corresponding focused routes.
- Full runs, including integration of new application code into `dev`,
  build candidate packages, chart and native images, record their
  hashes and validate those artifacts. Integrations cover Python 3.11–3.14 on
  Linux and 3.11 and 3.14 on macOS and Windows, plus the external release
  gates. Version changes, manual validations and unknown diffs require all
  twelve OS/Python combinations. A reusable candidate for those cases must
  retain the twelve original test reports. Full runs check native password
  manager device grants once per OS in the existing Python 3.14 jobs.
  Follow the [independent target checklist](tests/release_validation/target-acceptance.md)
  before putting an installation into production.
- A push to `dev`, a same-repository `dev` → `main` PR and the subsequent push to `main` can reuse
  a successful `dev` push or manual validation candidate with an identical Git
  tree. This compares
  all tracked files, including documentation, tests and workflows. The source
  run must retain its full-validation receipt and all candidate artifacts.
  Checksums and provenance are verified again; Python dependencies and both
  architectures' container images receive fresh security scans.

Every release, including a security patch or a reused candidate, checks the
patched OpenSSH binary and full package revision against the current Alpine
`main` index for the runtime's stable branch on AMD64 and ARM64. If the index
is unavailable, retry the security check. If the revision changed, follow the
[OpenSSH update checks](tests/release_validation/README.md#shared-sftp-runtime)
and validate a new candidate on `dev` before promotion.

### CodeQL analysis

The release workflow selects CodeQL scans from the complete diff on pushes
and pull requests to `dev` and `main`. Python files and `pyproject.toml` select
Python. Workflow YAML and local action definitions select GitHub Actions.
Manual runs and unavailable diffs select both languages.
Markdown-only changes skip CodeQL. There is no separate scheduled scan.

Each selected language runs once per workflow without building the project.
`Release aggregate` requires the selected analyses to complete and upload their
results, including when reusing a candidate. Review findings in GitHub Code
Scanning. A successful upload does not mean the scan found no alerts.

### Fuzzing provider metadata and transfers

Pushes and pull requests targeting `dev` run Atheris when application code,
`pyproject.toml`, runtime or watcher dependencies, or the fuzzing setup changes.
An unavailable diff also triggers the check. A required run must pass before
validation can succeed. There is no scheduled run or repeat on `main`.

Both checks run in one job using synthetic data in memory.

- Metadata checks JSON round trips, duplicate field rejection and finite
  numbers for up to 50,000 inputs or 30 seconds.
- Transfers export and import users through the JSON, YAML and CSV codecs
  for every registered schema. Each run starts with empty and multi-user
  examples for every format and schema, then tries up to 6,000 inputs or
  15 seconds. The complete model must survive, including user order, IDs,
  upload directories, comments and disabled flags.

To run both checks in an isolated Linux x86-64 Python 3.14 environment, use

```bash
python -m pip install --require-hashes --only-binary=:all: -r requirements/fuzz.txt -r requirements/watcher.txt
python -m tools.fuzz_metadata -runs=50000 -max_len=512 -max_total_time=30
python -m tools.fuzz_providers -runs=6000 -max_len=512 -max_total_time=15
```

Once the workflow is on the default branch, select **Actions → Fuzzing → Run
workflow** and choose `dev` to run this check in isolation.

### Candidate reuse

A PR targeting `dev` cannot supply a trusted candidate. The first integration of
a new tree on `dev` runs the full matrix for code changes. A later push of the
same tree can reuse a completed full validation on `dev`. If the lookup fails
or the previous run is incomplete, the push runs the matrix again. Reusing
artifacts never creates a new full-validation receipt. Promotion checks the
original run and its artifacts.

If an identical dev candidate is still running, promotion waits up to 35 minutes
instead of repeating its tests. A failed/cancelled candidate blocks promotion;
an absent candidate or missing/expired artifacts require full validation.
Manual validation runs force full validation. A successful manual run on `dev`
can establish a reusable candidate after documentation changes supersede an
in-progress code validation. Its complete receipt and artifacts are still required.
PR results and fork artifacts are never used as trusted promotion evidence.
The next version bump must have its own fully validated candidate.

Configure branch protection to require the `Release aggregate` check rather than
individual jobs that intentionally skip on other routes. Failed or missing
required gates block publication. Versioned artifact conflicts are errors, not
permission to overwrite an existing release. Publishing is restricted to the
gated `main` release path; contributor PRs target `dev`. Reused artifacts retain
their original source commit and bytes; the release tag targets the main commit.
Never include local planning files, temporary credentials, backup archives or
unredacted diagnostics in commits.

### Updating Python dependencies

Dependabot is configured to check Python dependencies, GitHub Actions and
the two Dockerfiles weekly and target `dev`. Review the generated hashes and
changes to shared packages together. The CLI generates Compose files locally.
There are no tracked Compose manifests to update.

Keep the public compatibility ranges in `pyproject.toml`. The generated files
under `requirements/` pin the direct and transitive dependencies used by CI
and Docker. When a push or pull request changes files under `requirements/`,
CI checks all profiles together before starting builds. This catches conflicts
in dependencies selected only on older Python versions. From the repository
root, use a Python 3.14 virtual environment and the same uv version as CI.

```bash
python -m pip install --require-hashes --only-binary=:all: -r requirements/lock.txt
python tools/lock_requirements.py --check
python tools/lock_requirements.py --upgrade-package pyyaml
python tools/lock_requirements.py --check
```

Use `python tools/lock_requirements.py` after changing the inputs. The generator
prefers existing versions and constrains shared packages across profiles.
The `docs` and `build` profiles resolve for Python 3.13 and later so both
use a patched Docutils with a compatible Sphinx. The backend for installing
the source distribution retains the CLI's Python 3.11 minimum.
Review version changes, new packages and changed hashes before committing.
Investigate unexpected changes to an existing artifact. Never regenerate locks
as part of a build to work around a hash mismatch.

The watcher uses only the core dependencies. The runtime also includes database
providers. Alpine builds PyMongo from its verified source archive in a separate
stage with locked build tools. All other third-party packages use wheels.
CI downloads hash-verified wheels before running tox with index access disabled.
The release workflow verifies the candidate manifest and installs the local
wheel without resolving dependencies again. The published smoke test still
downloads the exact release from PyPI and verifies it against the candidate.

The security workflow scans the tested image archives without rebuilding them
and retains findings of every severity in JSON and SARIF reports. A separate check blocks HIGH/CRITICAL
findings, including those without a fix; missing or unreadable reports also fail.
Lower-severity findings remain visible for remediation. Do not suppress an
advisory to make CI pass: update the affected dependency when a fix is available.
Scheduled/manual security scans build current source images independently.
OpenSSF Scorecard runs on `main` when the project version increases, weekly
and on manual runs. It publishes results to OpenSSF and uploads SARIF to
GitHub code scanning. Other edits to `pyproject.toml` only run the version
comparison in this workflow. Pages publishes only from `main` when its
documentation inputs change.

The deployment release group rehearses image, multi-architecture index and Helm
chart publication against a disposable loopback registry. It verifies readback,
safe retries and refusal to overwrite conflicting artifacts. Actual publishing
still requires the repository's GHCR permissions, the PyPI trusted publisher
for `release.yml` with environment `pypi`, and Pages access for `main`.
PyPI release metadata and the index used by pip can become visible at different
times. Each published smoke runner retries missing distributions for up to five
minutes. It installs the wheel downloaded from PyPI only after its filename and
SHA-256 match the validated candidate. Conflicting bytes stop promotion immediately.

If publication fails partway through, rerun only the failed jobs in the same
workflow run to reuse its verified candidate artifacts. A new run may have to
rebuild if the trusted dev artifacts are unavailable, and may correctly refuse
to replace already published bytes.

Keep GitHub release immutability enabled and block updates and deletions of
`refs/tags/v*` without bypasses. The release workflow needs permission to
create new tags. It checks the draft's target commit, the signed attestation
and all five asset digests before publishing. Docker `latest` advances only
after GitHub reports an immutable release with the expected tag and files.

A retry can fill missing files in a matching GitHub Actions draft or reuse
an identical immutable release. Investigate conflicting files or tags before
retrying. Correct a shipped artifact in a new patch release. The tag rule
covers older versions too, but immutability only applies to new releases.

If a release was never published and its version is already on `main`, open
Actions → Release candidate → Run workflow, select `main`, and enable
`Publish or recover the current version (main only)`. This is an explicit
publication request; the default manual run only validates. Recovery reuses an
identical fully validated dev candidate when available, or requires full
validation otherwise, and always refreshes security scans. It does not bypass
artifact conflict checks or overwrite existing versioned files. For a partially
published release, prefer rerunning its failed jobs in the original run.

`Release aggregate` approves the candidate. A requested publication also requires
`Publication aggregate`, which rejects failed, cancelled, missing or skipped
publication stages. Intentionally skipped build/test routes must not prevent
approved artifacts from reaching PyPI, GHCR and the GitHub release.

### Verify a signed release

Releases with a `provenance.sigstore.json` asset include a GitHub build
attestation for the wheel, source distribution, packaged Helm chart and
`artifact-manifest.json`. Earlier releases through 1.4.1 predate this policy.
The attestation identifies the publishing commit on `main`. The manifest
records the original candidate commit, which can differ after a merge.
PyPI retains its own Trusted Publishing attestations.

Use GitHub CLI and Cosign 3. Set `VERSION` to the release number without
the leading `v` and `COMMIT` to the full release commit you trust. Run in
an empty directory. Stop if any verification fails.

```bash
set -eu
: "${VERSION:?Set VERSION}" "${COMMIT:?Set COMMIT}"
repo=kithuto/SFTPWarden
workflow="$repo/.github/workflows/release.yml"
gh release download "v$VERSION" --repo "$repo"
for file in *.whl *.tar.gz *.tgz artifact-manifest.json; do
  gh attestation verify "$file" --repo "$repo" --bundle provenance.sigstore.json \
    --signer-workflow "$workflow" --source-ref refs/heads/main \
    --source-digest "$COMMIT" --deny-self-hosted-runners
done
```

For GHCR, verify the immutable digest before pulling it. The example uses
Docker Buildx to resolve the multi-platform runtime index. Repeat for
`ghcr.io/kithuto/sftpwarden-watcher` or `ghcr.io/kithuto/charts/sftpwarden`.
The runtime and watcher also have individually signed `-amd64` and `-arm64`
tags. For Helm, you can install the verified local chart archive directly.

```bash
image=ghcr.io/kithuto/sftpwarden
digest=$(docker buildx imagetools inspect "$image:$VERSION" --format '{{.Manifest.Digest}}')
cosign verify "$image@$digest" \
  --certificate-identity "https://github.com/$workflow@refs/heads/main" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-sha "$COMMIT"
docker pull "$image@$digest"
```

Signing runs only for requested publications on `main` using short-lived
GitHub OIDC identities. No persistent signing key is needed. The workflow
checks the versioned manifests against the promoted candidates and verifies
the signatures before moving `latest` or creating the GitHub release. If
signing fails, some versioned packages may already be available. Follow the
recovery steps above and retain the original bundle if it was published.

Build the documentation with Python 3.13 or later.

```bash
sphinx-build -b html docs docs/_build/html
```

Build release packages in a dedicated Python 3.13 or later environment.

```bash
python -m pip install --require-hashes --only-binary=:all: -r requirements/build.txt
python -m build --no-isolation
```

Optional cleanup after inspecting its scope (not a validation step):

```bash
tox -e clean
```

This removes Python caches, coverage output, docs output, package artifacts and
Docker smoke-test images created during local validation.

## Project Structure

```text
sftpwarden/
  cli_commands/        # Typer command modules
  config/              # Project and global config models
  contexts/            # Context registry and resolution
  providers/           # YAML, CSV, SQLite, SQL and MongoDB providers
  refresh/             # Runtime refresh orchestration
  remote/              # SSH, rsync/scp and remote deploy support
  render/              # Compose and Kubernetes rendering
  security/            # Password/hash helpers
  services/            # Deploy, backup, health and CLI-facing workflows
  system/              # Subprocess wrapper
  users/               # User models and provider mutation helpers
  utils/               # Small shared utilities
  watcher/             # Remote local-sync watcher planning and execution

docker/
  runtime/             # OpenSSH runtime image
  watcher/             # Optional remote local-sync watcher image

charts/                # Official Helm chart
docs/                  # Sphinx documentation
examples/              # Small runnable configuration examples
tests/                 # Unit and CLI tests
tools/                 # Local maintenance helpers
```

## Coding Guidelines

- Keep code, CLI output, logs, examples and docs in English.
- Preserve the public CLI unless a change is explicitly planned.
- Prefer small modules with clear ownership.
- Keep runtime dependencies minimal.
- Use type hints for public functions.
- Use NumPy-style docstrings for public classes and functions.
- Do not print secrets.
- Do not commit generated output such as `.tox/`, `dist/` or `docs/_build/`.
- Preserve unrelated user changes when working in a dirty tree.

## Security patches

Every security fix, including an Alpine-only rebuild, increments the patch
number once across PyPI, both Docker images and Helm. Keep the next feature
release on the roadmap. From a checkout with the current release tag, preview
the update and then apply it with the same summary.

```bash
git fetch origin --tags
python tools/security_release.py "Refresh Alpine security fixes in both images."
python tools/security_release.py "Refresh Alpine security fixes in both images." --write
```

Review the diff, including the compatibility bounds, and commit the metadata
with the fix. The helper does not tag, push or publish. Rebuilds refresh the Alpine base stage
in CI. For a local rebuild, use `docker build --no-cache-filter base` with
the appropriate Dockerfile. Promotion reuses the tested images unchanged.
Existing servers need an explicit deployment after the management upgrade.

### Releasing a security patch

Review the patch in `dev`. When ready, open a pull request from `dev` to
`main`, wait for **Release aggregate** to pass and merge it manually.
The version change on `main` starts the usual gated publication to PyPI,
GHCR and GitHub Releases. Check **Publication aggregate** before announcing
the patch.

## Documentation Guidelines

The README should stay focused on adoption: what the project does, when to use it,
how to install it and the shortest safe path to a running deployment.

Use clear English and avoid serial commas before `and` or `or`. Start with the
simplest working procedure, explain how to verify it and link to advanced detail.
Basic installation follows the latest release without a version pin or required
virtual environment.

Use `docs/` for detail:

- configuration reference;
- operations and remote deployment workflows;
- security model and limitations;
- CLI reference;
- contribution, development and testing workflow.

## Pull Request Checklist

Before opening a PR:

- target `dev`, not `main`;
- for docs-only changes, run `tox -e docs`;
- for code changes, run `tox`;
- verify runtime or deployment changes in disposable real environments;
- update docs and examples when behavior changes;
- add or update tests for code changes;
- keep secrets out of logs, screenshots and fixtures;
- explain the user-facing impact in the PR description.

## Upgrade Changes

When changing upgrades, keep `sftpwarden/release_compatibility.json` aligned with
the release and tested runtime bounds. Verify owning-manager updates in disposable
pip, pipx and uv installations, and watcher replacement against real supported
runtimes. Preserve checkpoints and prove that compatible management updates do
not deploy servers. Incompatible updates must require explicit all-context consent.
Scheduler command tests do not establish native platform support: identify any
unavailable Windows or macOS scheduler checks separately from passing Linux tests.

## Security Issues

Do not open a public issue for vulnerabilities. Follow [SECURITY.md](SECURITY.md).

## License

By contributing, you agree that your contribution is licensed under the MIT
License.
