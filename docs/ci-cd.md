# GitHub CI/CD for SF6 Scout

## What runs

```text
PR / main push / merge queue / weekly maintenance check
  -> Windows Python 3.11 + 3.13 full regression, real Chromium fixture tests,
     branch coverage report, wheel build/install and packaged-preset check
  -> critical Python lint, actionlint, lock consistency, dependency vulnerability audit
  -> CI gate (require this check to merge)

Release candidate (manual dispatch from default branch)
  -> repeat CI -> test locked release dependencies -> prepare OCR/browser assets
  -> build ZIP once -> SHA-256 + inventory + provenance attestation
  -> download exact ZIP on another clean Windows runner -> packaged selftest
  -> human tests exact downloaded ZIP, records L01-L09 and R01-R06
  -> reviewed validation record PR
  -> Publish validated release (manual dispatch + release environment)
  -> verify successful candidate run, hash, attestation, record and strict results
  -> create draft, attach tested assets, publish (no rebuild)
```

The pipeline is continuous integration and controlled delivery. Real authentication and
gameplay acceptance are intentionally represented as evidence gates. No account secrets,
live Buckler requests or CAPTCHA solving occur in PR CI. There are no self-hosted runners
exposed to pull-request code. A weekly Dependabot schedule opens update PRs; it does not
automatically merge dependencies or publish releases.

Relevant same-repository pull requests also run the release build and clean-runner ZIP
smoke test with read-only permissions. Those preview artifacts are not attested and cannot
be promoted: publication requires a successful default-branch `workflow_dispatch` run.
Fork PRs receive normal regression checks but do not run the large Windows package job.

## One-time GitHub setup

1. Commit/push these workflow files together with the login changes they test, then merge
   through review. Local files alone do not activate Actions. Enable Actions in the repo.
2. On the default branch, require pull requests and the **CI gate** check; require branches
   to be current or use a merge queue. The workflow includes `merge_group`. Disable force
   pushes/deletion and restrict bypasses to your intended maintainers. If GitHub displays
   a prefixed check name, select the actual CI gate check from the first completed run.
3. Create environment **release**, allow only the default branch, and configure required
   reviewers. Prevent self-review if another maintainer is available; for a solo maintainer
   retain explicit self-review in the validation record. Disable administrator bypass when
   appropriate. Set repository variable **RELEASE_ENABLED=true** only after this setup.
   The publication job fails without that explicit opt-in; merely naming an environment
   in YAML does not configure its protections.
4. Enable immutable releases and protect `v*` tags against changes/deletion. Ensure the
   Actions release identity can create new tags under your tag rules. No external PAT is
   required; jobs use the scoped `GITHUB_TOKEN` and OIDC for provenance.
5. Enable Dependabot alerts and secret scanning/push protection where available. Required
   environment reviewers and attestations have plan/repository-visibility restrictions;
   verify eligibility before relying on them. Do not remove a gate simply to make it green.

These settings are administrative repository state; the YAML does not configure them.
Pushing these files starts PR checks; it does not merge changes or publish a release.

## Daily development

Use an isolated environment and install `requirements/ci.txt` with `--require-hashes`,
then install the project with `--no-deps --no-build-isolation`. Run:

```powershell
python -m playwright install chromium
python tools/verify_release.py --ci --browser --coverage
```

CI permits only `test_detection_corpus` and
`test_detection_corpus_covers_both_seatings_and_a_drop` to skip, and only for the exact
absent-local-corpus reason. Missing Qt/OpenCV/browser dependencies, collection errors,
unexpected skips and failed tests fail the gate. Provision the reviewed private corpus
on the release test machine and run `--strict` there. Never upload that corpus to public
Actions artifacts. The runner uploads only explicitly listed report files, not its
temporary directory, screenshots, `.env`, cookies or local data.

Core tests include capture sharing, VS trigger fixtures, OCR postprocessing, opponent
selection, resolver, stats extraction, database, poller, settings and Qt logic. The three
new browser tests run real headless Chromium against controlled pages; fake cookie arrival
still represents provider success. Native window visibility, real account persistence,
game capture and third-party behavior must be tested in the live protocol.

Coverage is collected as evidence, with no arbitrary percentage that rewards superficial
tests. New defects should add a behavioral regression demonstrating old failure and new
success. Critical syntax/name errors are enforced; a wholesale legacy style cleanup is
outside this change. Failure logs and JUnit results remain available as run artifacts.

## Updating dependencies

`requirements/ci.txt` is a universal Python 3.11+ CI lock. `requirements/release.txt` targets
Windows Python 3.13 and pins the installed OCR/browser baseline in `release.in`.
Transitive packages and distribution hashes are locked. These are repeatable resolutions,
not a claim of byte-for-byte reproducible PyInstaller output: downloaded model contents,
hosted runner images and timestamps may differ. Build once and promote its exact ZIP.

Install uv **0.12.13**, edit `pyproject.toml`/the `.in` inputs as needed, then run:

```powershell
python tools/lock_dependencies.py
python tools/lock_dependencies.py --check
```

Commit the inputs, both generated `.txt` files and `lock-inputs.json`. The check rejects
stale input/output pairs, including a Dependabot PR that changes only one part. To upgrade
an existing transitive pin, update a constraint in the `.in` file or use uv's targeted
upgrade options, then regenerate the metadata. Never hand-edit hashes. Review security
advisories and dependency behavior before merging. pip-audit blocks on known findings or
an unavailable audit service; it does not prove that software is vulnerability-free.
Action SHAs include version comments for Dependabot updates. actionlint is fixed at
1.7.12 through Go module resolution; update that pin deliberately.

## Creating and validating a release

1. Bump `project.version` (for example to 1.0.1), regenerate lock metadata, and merge.
2. Run **Release candidate** on the default branch with `tag=v1.0.1`. The tag is created
   only during publication. Wait for the *whole run*, including clean-runner packaged
   smoke, to succeed. The build may take substantial time and artifact storage (~GB).
3. Download `candidate-RUN_ID`. Retain its ZIP, `candidate.json`, `SHA256SUMS` and dependency
   inventory. Candidate retention is 30 days; complete validation before expiry or build
   and validate a new candidate. A retry requiring a new candidate should use a new
   workflow dispatch/run ID, not overwrite an existing artifact.
4. On a clean checkout of the candidate commit, with release dependencies and your reviewed
   private corpus, run `python tools/verify_release.py --strict`. Keep the full evidence
   directory locally. The strict summary must have an empty working-tree status.
5. Test the downloaded ZIP according to [the V&V protocol](verification-validation.md).
   Run `SF6Scout-selftest.exe doctor` for native window reveal. Complete the live login,
   delayed challenge, cached session, account-switch and gameplay cases on the supported
   configurations. Windows Server CI is not a substitute for Windows 10/11 user testing.
   The packaged selftest now starts Chromium and runs known-digit OCR in `ch` and `en`.
   CI sets model offline flags, but a true disconnected-install test remains part of R06.
6. Add `docs/releases/v1.0.1.json` on the default branch via a reviewed PR. Copy `commit`,
   `tag`, `run_id` (a string) and `sha256` exactly from `candidate.json`; add `decision`,
   `reviewer`, `date`, the complete `strict_summary`, and every required case:

```json
{
  "commit": "COPY_FULL_CANDIDATE_SHA",
  "tag": "v1.0.1",
  "run_id": "COPY_RUN_ID",
  "sha256": "COPY_ZIP_HASH",
  "decision": "APPROVED",
  "reviewer": "Maintainer name",
  "date": "YYYY-MM-DD",
  "strict_summary": {},
  "cases": {
    "L01": {"status": "PASS", "actual": "Observed result", "evidence": "Retained report reference"}
  }
}
```

This example is deliberately incomplete and cannot approve a release. Replace
`strict_summary` with the actual JSON summary and add separate entries for **L01-L09**
and **R01-R06**. Missing, blocked or unexercised cases prevent publication. Do not fabricate
PASS results if Capcom does not present a verification challenge. The parser checks the
record's completeness and artifact binding; a reviewer is responsible for the truth of
the human observations. Evidence references may point to access-controlled retained reports;
the validation JSON itself will be a public release asset, so keep it sanitized.

7. Run **Publish validated release** on the default branch with the candidate run ID and
   tag. Review the environment deployment. It verifies the candidate workflow/run/commit,
   attestation, hash, and record before creating and publishing a release with the original
   ZIP. Existing tags are rejected, so no release is overwritten. If publication stops
   after draft creation, inspect/recover that draft rather than rerunning blindly.

The validation record commit may be newer than the candidate code commit; publication
compares the record to the candidate, not to the newer documentation commit. Rebuilding
or changing dependencies/assets requires a new candidate and new validation.

## Current guidance used

- [GitHub secure-use guidance](https://docs.github.com/en/actions/reference/security/secure-use):
  immutable action pins, minimal permissions and separation of trusted publication work.
- [Artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations):
  cryptographic build provenance; not a Windows code-signing certificate or proof of quality.
- [Deployment reviews](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/review-deployments):
  required reviewers and plan restrictions.
- [Python build and test guidance](https://docs.github.com/en/actions/tutorials/build-and-test-code/python):
  version matrices and retained test artifacts.
- [uv GitHub integration](https://docs.astral.sh/uv/guides/integration/github/):
  pinned tooling and controlled dependency environments.

Guidance and upstream action release SHAs were checked on 2026-09-11. Practices were
chosen for this desktop application's risks; “latest” does not mean replacing meaningful
tests with more tools or treating AI-generated results as verification evidence.
