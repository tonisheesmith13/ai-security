<!--
sdd_spec_id: docs/openspec/specs/tech/components/ado/spec.md
sdd_level: COMPONENT
sdd_implements:
  - docs/openspec/specs/tech/systems/codemender-runner/spec.md
  - docs/openspec/specs/tech/systems/security-and-trust-zones/spec.md
sdd_extends: docs/openspec/specs/tech/components/repohost/spec.md
-->

# Azure DevOps Component Specification: Cloud Run PR Scanning, Remediation, Verification & `AdoRepoHost`

**Implements Spec:** [CodeMender Runner](../../systems/codemender-runner/spec.md), [Security and Trust Zones](../../systems/security-and-trust-zones/spec.md)

**Extends Spec:** [RepoHost Component Specification](../repohost/spec.md)

**Governing Journeys:**

- **Pull Request Author & Reviewer (`pr-author`, `pr-reviewer`)**: As an Azure DevOps developer ([User Journeys](../../../index.md#user-journeys)), I want each pull request scanned automatically, with findings, remediation patches, and a security gate status surfaced in PR threads without managing Google Cloud keys.
- **Enterprise Security & Platform Lead (`ci-operator`)**: As a security architect, I mandate that untrusted repository code runs only in Cloud Run microVMs, never on the Azure Pipelines agent, and that Azure DevOps tokens never reach those microVMs.

## Overview

`templates/codemender-ado.yml` adds CodeMender PR scanning (`cm-ado find`) and on-demand verification (`cm-ado verify`) to Azure Pipelines; shared Cloud Run and GCS transit resources follow [Terraform REQ-0004–REQ-0005](../terraform/spec.md#req-0004).

### Reused vs. New

- **Reused Unchanged:**
  - Differential scanning, fix, and verify contracts ([Find-Diff](../find-diff/spec.md), [Fix](../fix/spec.md), [Verify](../verify/spec.md)).
  - Sanitized `shared/repo.bundle` git-bundle packaging, Cloud Run `cm-worker` argument-only overrides, and transit cache layout ([Launcher](../launcher/spec.md), [Distributed Execution & Transit](../../systems/distributed-execution-and-transit/design.md), [CodeMender Runner System Design](../../systems/codemender-runner/design.md)).
  - Host-token isolation, SARIF splitting/fingerprinting, two-tier remediation delivery, and sticky summary fencing ([RepoHost](../repohost/spec.md), [ADR-0003](../../../../../adr/ADR-0003.md), [ADR-0004](../../../../../adr/ADR-0004.md), [ADR-0005](../../../../../adr/ADR-0005.md)).
  - Shared Cloud Run Job, GCS transit bucket, and Cloud Run caller IAM roles ([Terraform REQ-0004](../terraform/spec.md#req-0004)).
- **Brand New for Azure DevOps:**
  - Cloud Run-only execution (no `local` backend) and hardened task overrides: `--cache-uri` and `--task-id` arguments plus a task-bounded timeout only, zero host env vars, no `CODEMENDER_SANDBOX_*` override, and timeout/`SIGTERM` cancellation (`REQ-0001`–`REQ-0003`).
  - `cm-ado` CLI (`find`, `verify`), `docker/ado.Dockerfile`, and `templates/codemender-ado.yml` (`REQ-0001`, `REQ-0004`, `REQ-0008.2`).
  - In-process WIF exchange of `GCP_OIDC_TOKEN` (minted via ADO native OIDC or Entra ID WIF) to impersonate `GCP_SERVICE_ACCOUNT` (`REQ-0005`).
  - PR source-branch checkout (`System.PullRequest.SourceCommitId` / `Build.SourceVersion`), target/merge-base ancestry verification, fork PR rejection, and custom CA / proxy trust (`REQ-0006`).
  - Configurable `CODEMENDER_FAIL_ON_FINDINGS` exit-code gating (default `'true'`) plus ADO PR Statuses (`CodeMender / Security Gate`) for branch policy enforcement (`REQ-0007.1`).
  - Sticky PR summary thread (`<!-- codemender-summary -->`) with active-token authorship verification, `@` mention neutralization, and size-bounded truncation (`REQ-0007.2`).
  - Inline PR diff threads via ADO `threadContext` with PR-level fallback, `@codemender verify` thread scanning, and `🚫 Dismissed` sticky cell updates (`REQ-0008.3`, `REQ-0009`).

## Requirements

### REQ-0001: Pipeline Configuration & Platform Mapping {#req-0001}

Azure DevOps has no `local` backend and no ambient Cloud Run defaults. `cm-ado` MUST validate all required and optional configuration variables in one pass and exit `1` naming any missing or invalid variable before starting Cloud Run:

| ADO Pipeline Variable | GitHub Actions Equivalent | Required / Default | Notes |
| :--- | :--- | :--- | :--- |
| `GCP_PROJECT_ID`, `GCP_WIF_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `CODEMENDER_GCS_TRANSIT_BUCKET`, `CODEMENDER_CLOUD_RUN_JOB_NAME`, `CODEMENDER_GCP_REGION` | `gcp_project_id`, `gcp_workload_identity_provider`, `gcp_service_account`, `gcs_transit_bucket`, `cloud_run_job_name`, `cloud_run_region` | Yes (no defaults) | Cloud Run caller IAM and transit bucket match [Terraform REQ-0004](../terraform/spec.md#req-0004); `'global'` is invalid for region. |
| `GCP_OIDC_TOKEN` | Ambient `ACTIONS_ID_TOKEN_REQUEST_*` | Required (or `SYSTEM_OIDCREQUESTURI` + `SYSTEM_ACCESSTOKEN`) | Minted by `templates/codemender-ado.yml` via ADO native OIDC (`vstoken.dev.azure.com`) or Entra ID WIF (`REQ-0005`, `REQ-0008.2`). |
| `SYSTEM_ACCESSTOKEN` / `CODEMENDER_ADO_TOKEN` | `GITHUB_TOKEN` | Optional (`''`) | `CODEMENDER_ADO_TOKEN` (PAT or Entra SP) overrides `SYSTEM_ACCESSTOKEN` when set. Scan and SARIF run without an ADO token if base/head SHAs resolve locally; PR threads, PR status, and `verify` require one (`REQ-0007`, `REQ-0009`). |
| `CODEMENDER_LOG_LEVEL` | `log_level` | `'info'` | Unset, empty, or whitespace-only values MUST default to `'info'`. Accepts `debug`, `info`, `warning`, `error`, and `critical` (case-insensitive), clamping `critical` to `error` for both host logging and `RunManifest.log_level`. Invalid values MUST fail fast with exit `1`. |
| `CODEMENDER_FAIL_ON_FINDINGS` | `fail_on_findings` | `'true'` | `'true'` exits `1` when un-dismissed findings remain; `'false'` exits `0` while still publishing the PR Status gate (`REQ-0007.1`). |
| `CODEMENDER_FIX_ENABLED`, `CODEMENDER_MAX_WORKERS`, `CODEMENDER_VERIFY_FINDING` | `fix`, `max_parallel_fixes`, `@codemender verify` | `'true'`, `'4'`, `''` | Controls parallel fixes, `verify` workers, and optional explicit `verify` override (else PR `@codemender verify` threads; `REQ-0008`–`REQ-0009`). |
| `CODEMENDER_SCAN_ON_PR`, `HTTPS_PROXY` / `NO_PROXY` | Workflow `if:`, runner proxy | `'true'`, unset | `'false'` skips jobs; `fetchDepth: 0` clones full history, exiting `1` if shallow history omits head, base, or common ancestor (`REQ-0006`). |

#### Scenario: Normalizing, clamping, and rejecting `CODEMENDER_LOG_LEVEL`

- **GIVEN** valid required ADO pipeline variables
- **WHEN** `cm-ado` runs with `CODEMENDER_LOG_LEVEL` unset or blank, with `"critical"`, or with an unrecognized value such as `"trace"`
- **THEN** unset or blank values MUST default to `info`, `"critical"` MUST clamp to `error` for both host logging and `RunManifest.log_level`, and unrecognized values MUST exit `1` naming `CODEMENDER_LOG_LEVEL` before starting Cloud Run.

### REQ-0002: Cloud Run-Only Sandbox Execution {#req-0002}

Azure Pipelines MUST run `cm` only on Cloud Run Jobs via [Launcher](../launcher/spec.md); no `local` Docker or gVisor backend is supported.

### REQ-0003: Cloud Run Execution & Override Hardening {#req-0003}

Implementing [Launcher REQ-0009](../launcher/spec.md#req-0009) and [CodeMender Runner System Design](../../systems/codemender-runner/design.md) Decision 2: `cm-ado` MUST dispatch every task as a Cloud Run Job execution whose override passes only `--cache-uri` and `--task-id` arguments and a task-bounded timeout, with zero environment variables from the Azure Pipelines job (`log_level` travels in `manifest.json`, `CODEMENDER_SANDBOX_*` MUST NOT be set or overridden, and `SYSTEM_ACCESSTOKEN`, `CODEMENDER_ADO_TOKEN`, `GCP_OIDC_TOKEN`, and WIF credentials MUST NOT be sent to Cloud Run). All task I/O MUST stay under the scan's GCS prefix (`REQ-0008.1`), and `cm-ado` MUST cancel running executions on task timeout or `SIGTERM`/`SIGINT`.

#### Scenario: Dispatching tasks with argument-only overrides

- **GIVEN** valid Cloud Run settings and host ADO/OIDC tokens
- **WHEN** `cm-ado` starts a Cloud Run task and later receives `SIGTERM`
- **THEN** the execution override MUST carry only `--cache-uri`, `--task-id`, and a task-bounded timeout with no environment variables, and `cm-ado` MUST cancel the execution.

### REQ-0004: `cm-ado` Subcommands {#req-0004}

`cm-ado` always dispatches to Cloud Run Jobs and MUST provide `find` (with inline parallel fixes when `CODEMENDER_FIX_ENABLED` is true) and `verify` (`REQ-0008`–`REQ-0009`).

### REQ-0005: In-Process WIF Impersonation {#req-0005}

Implementing [Security and Trust Zones REQ-0004](../../systems/security-and-trust-zones/spec.md#req-0004): `cm-ado` MUST exchange `GCP_OIDC_TOKEN` (whether minted by ADO native OIDC `vstoken.dev.azure.com` or Entra ID WIF) via WIF in-process to impersonate the configured `GCP_SERVICE_ACCOUNT` ([Terraform REQ-0004](../terraform/spec.md#req-0004)), writing `0600` credential files outside `$(Build.SourcesDirectory)` and deleting them on exit. It MUST ignore any pre-existing `GOOGLE_APPLICATION_CREDENTIALS` (logging that it did), never fall back to the agent VM's identity, never log `GCP_OIDC_TOKEN` or ADO tokens, and exit `1` before starting Cloud Run if OIDC credentials are missing or invalid.

#### Scenario: Failing without an OIDC token

- **GIVEN** no `GCP_OIDC_TOKEN` (and no `SYSTEM_OIDCREQUESTURI`) with `GOOGLE_APPLICATION_CREDENTIALS` pointing to a service account key
- **WHEN** `cm-ado find` runs
- **THEN** it MUST exit `1` without using the key or starting Cloud Run.

### REQ-0006: PR Source Checkout, Bundle Hygiene & Custom CA {#req-0006}

1. **PR checkout, diff range & custom CA:** The source head MUST be resolved from `SYSTEM_PULLREQUEST_SOURCECOMMITID` when set (else `BUILD_SOURCEVERSION`), and the target base MUST be resolved from `SYSTEM_PULLREQUEST_TARGETBRANCH` (or the ADO PR API `lastMergeTargetCommit.commitId` when an ADO token is set, exiting `1` if unresolved and never guessing `HEAD~1`). `cm-ado find` MUST reject fork PRs (`SYSTEM_PULLREQUEST_ISFORK == "True"` or cross-repository source), verify common-ancestor commit history between `head` and `base` in the local clone (exiting `1` saying to configure `fetchDepth: 0` if shallow history omits `head`, `base`, or a common ancestor), detach `HEAD` at `head` with git hooks disabled before building `shared/repo.bundle`, and honor `HTTPS_PROXY`/`NO_PROXY` and custom CA bundles on ADO API calls.
1. **Inherited snapshot & `git` hygiene:** Inheriting [Launcher REQ-0002](../launcher/spec.md#req-0002) and [RepoHost REQ-0001](../repohost/spec.md#req-0001) `shared/repo.bundle`, symlink, submodule, partial-clone, and scrubbed host `git` allowlist rules (never passing ADO or OIDC tokens in any subprocess environment), `cm-ado` MUST exit `1` before uploading on symlinked or unparseable `.git` metadata, submodules, or partial clones.

#### Scenario: Scanning a PR merge-commit pipeline with git-bundle isolation

- **GIVEN** `SYSTEM_PULLREQUEST_SOURCECOMMITID="f00baa1"`, `BUILD_SOURCEVERSION="merged99"`, `SYSTEM_PULLREQUEST_ISFORK="False"`, an embedded auth header in `.git/config`, and an executable `.git/hooks/post-checkout`
- **WHEN** `cm-ado find` checks out `f00baa1` and builds `shared/repo.bundle`
- **THEN** it MUST detach `HEAD` at `f00baa1` without running hooks, verify common-ancestor history against the target base, scan `f00baa1` against `base`, and omit `.git/config` and hooks from `shared/repo.bundle`.

### REQ-0007: Scan Exit Code, PR Status Gate & Sticky PR Thread {#req-0007}

1. **Exit code, artifacts & PR Status gate:** The scan job MUST stage scan reports (`report.sarif`, `report.md`), per-finding reports, non-empty fix patches, and `cm-logs/` ([RepoHost REQ-0012](../repohost/spec.md#req-0012)) into the workspace on a best-effort basis (logging staging failures as warnings without changing the exit code). The scan job MUST exit `1` if scanning fails or produces no valid SARIF report (non-empty `runs`). When scanning succeeds, it MUST carry forward prior `DISMISSED` findings for the scanned commit before running fixes. Individual fix or PR comment failures MUST NOT change the exit code. When an ADO token (`CODEMENDER_ADO_TOKEN` or `SYSTEM_ACCESSTOKEN`) is available, `cm-ado` MUST publish the `CodeMender / Security Gate` status via the ADO PR Statuses API (`pending` at start when possible, `succeeded` when clean/all dismissed, `failed` when un-dismissed findings remain, `error` on scan failure). After fixing and commenting, the scan job MUST exit `1` when `CODEMENDER_FAIL_ON_FINDINGS` is `'true'` (default) and at least one un-dismissed finding remains, and exit `0` when zero un-dismissed findings remain or when `CODEMENDER_FAIL_ON_FINDINGS` is `'false'`.
1. **Sticky PR thread:** When an ADO token is set, `cm-ado find` MUST post or update `<!-- codemender-summary -->` as a PR thread, updating only a thread whose root comment was authored by the active token's resolved identity, neutralizing `@` mentions outside code fences, and truncating cleanly on a line boundary within ADO comment character limits with open fences or `<details>` closed. Thread post failures MUST be logged without changing the exit code.

#### Scenario: Publishing PR status, gating on findings, and ignoring spoofed threads

- **GIVEN** a human posted a PR thread containing `<!-- codemender-summary -->` and `CODEMENDER_FAIL_ON_FINDINGS` is `'true'`
- **WHEN** `cm-ado find` succeeds with 1 un-dismissed finding containing `@everyone` in `report.md`
- **THEN** it MUST post a new bot-authored summary thread with `@everyone` neutralized outside fences, publish `CodeMender / Security Gate` as `failed` on the PR, stage artifacts, and exit `1` (or exit `0` when `CODEMENDER_FAIL_ON_FINDINGS="false"` or after `cm-ado verify` marks that finding `DISMISSED`).

### REQ-0008: Scan Prefix, Job Image & Pipeline Template {#req-0008}

1. **Deterministic scan prefix:** Each pull request and commit MUST map to one deterministic transit cache prefix scoped by ADO organization, project, repository, pull request ID, and head commit, so retries and `verify` share the same cache location.
1. **Job image & scan template:** The job image (`docker/ado.Dockerfile`) MUST provide the `cm-ado` CLI and `git` without bundling the scanner binary. `templates/codemender-ado.yml` MUST define a digest-pinned scan job that performs a full-history checkout (`fetchDepth: 0`), enforces a 60-minute timeout, acquires an OIDC token for GCP WIF, runs `cm-ado find`, and publishes scan reports, patches, and `cm-logs/` as pipeline artifacts (`condition: always()`). It MUST skip fork PRs and run only when `CODEMENDER_SCAN_ON_PR` is not `"false"`.
1. **On-demand verification template:** `templates/codemender-ado.yml` MUST also support `cm-ado verify` (with the same image, OIDC authentication, full-history checkout, and 60-minute timeout) accepting an optional `CODEMENDER_VERIFY_FINDING` selector (comma-separated finding IDs, ordinals, or `all`) and otherwise scanning PR threads for authorized `@codemender verify` replies, publishing `verified/` artifacts (`condition: always()`).

#### Scenario: Reusing the repository bundle on retry

- **GIVEN** a prior scan for a pull request and commit already staged a repository bundle in its transit cache prefix
- **WHEN** `cm-ado find` runs again on the same pull request and commit
- **THEN** it MUST reuse the cached repository bundle at that prefix instead of rebundling the repository.

### REQ-0009: `AdoRepoHost` PR Diff Suggestions, Fallbacks & `verify` {#req-0009}

Extending [RepoHost REQ-0003–REQ-0004, REQ-0009](../repohost/spec.md#req-0009):
1. **Authorship, `threadContext` & fallbacks:** Only PR threads carrying `<!-- codemender-finding:<id> -->` authored by the active ADO token's identity count as current. Inline findings MUST be posted as PR threads with ADO `threadContext` (`filePath`, `rightFileStart`, `rightFileEnd`) and formatted patch/remediation content. If the target line is outside the PR diff or ADO rejects the `threadContext` (`400`/`422`), the patch MUST be posted once as a PR-level thread without `threadContext`. Bodies MUST stay within ADO comment limits with `@` mentions neutralized outside code fences.
1. **Overlaps & `verify`:** `cm-ado find` MUST post overlapping-line replies on affected PR threads. If no ADO token (`CODEMENDER_ADO_TOKEN` or `SYSTEM_ACCESSTOKEN`) is set, `cm-ado verify` MUST exit `1` and name the missing credential before starting Cloud Run. Unless `--findings` is passed, `verify` MUST scan PR threads for authorized `@codemender verify` replies (per [RepoHost REQ-0008](../repohost/spec.md#req-0008)) without a completed verdict or active lock, exiting `0` right away if none match. For selected findings, `verify` MUST read prior scan outputs from the PR's deterministic cache prefix (`REQ-0008.1`), stage verified SARIF outputs under `verified/`, reply on each finding's thread, and update only `DISMISSED` sticky `Fix` cells to `🚫 Dismissed`.

#### Scenario: Falling back from a rejected `threadContext` and marking `🚫 Dismissed`

- **GIVEN** ADO rejects an inline `threadContext` PR thread with `400`, and `cm-ado verify` later yields `DISMISSED`
- **WHEN** `cm-ado` publishes the fix and runs `verify`
- **THEN** it MUST post the patch once as a PR-level thread and set the `DISMISSED` finding's sticky `Fix` cell to `🚫 Dismissed`.
