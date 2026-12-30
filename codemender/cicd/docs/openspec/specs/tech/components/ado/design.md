<!--
sdd_spec_id: docs/openspec/specs/tech/components/ado/spec.md
sdd_level: COMPONENT
sdd_implements:
  - docs/openspec/specs/tech/systems/codemender-runner/spec.md
  - docs/openspec/specs/tech/systems/security-and-trust-zones/spec.md
sdd_extends: docs/openspec/specs/tech/components/repohost/spec.md
-->

# Design: Azure DevOps PR Scanning, Remediation & Verification on Cloud Run

## Context

`cm-ado` (`packages/repohost/src/repohost/ado/`, packaged in `docker/ado.Dockerfile` and invoked by `templates/codemender-ado.yml`) is the Azure DevOps composition root from the [CodeMender Runner System Design](../../systems/codemender-runner/design.md). Governed by the [Azure DevOps Component Specification](spec.md), [RepoHost Component Specification](../repohost/spec.md), and [Launcher Component Specification](../launcher/spec.md), this design records the ADO-specific decisions driven by Azure Pipelines and Azure Repos constraints:

1. Microsoft-hosted and standard self-hosted Azure Pipelines agents do not provide an isolated gVisor sandbox for executing untrusted repository code and post-fix builds alongside pipeline tokens.
1. Azure Pipelines PR validation builds typically check out a synthetic merge commit (`refs/pull/<id>/merge` in `BUILD_SOURCEVERSION`) rather than the PR source branch head, and inject `SYSTEM_ACCESSTOKEN` / OIDC endpoints into the job environment.

**Non-Goals:** On-agent `cm` execution ([Decision 1](#decision-1)); default-branch or scheduled scans; and fork PRs (`System.PullRequest.IsFork == True`, since untrusted fork PRs must not access WIF credentials or Cloud Run).

### Reused vs. New Components

- **Reused Unchanged:**
  - `packages/codemender` (`cm-runner`, SARIF splitting/fingerprinting) and `docker/runner.Dockerfile` (`cm-worker` Cloud Run Job container).
  - `GcsArtifactCache`, `CloudRunLauncher`, `ensure_repo_snapshot()`, and `Launcher.find()`/`fix()`/`verify()` in `packages/launcher` ([Launcher Component Design](../launcher/design.md), [CodeMender Runner System Design](../../systems/codemender-runner/design.md)).
  - `terraform/modules/gcp` provisioning the shared Cloud Run Job, runtime service account, and GCS transit bucket ([Terraform](../terraform/design.md)).
- **Brand New:**
  - `packages/repohost/src/repohost/ado/`: `cm-ado` CLI entrypoint, `AdoRepoHost` REST adapter (PR threads with `threadContext`, PR Statuses, active-token authorship verification, `@` mention neutralization), in-process WIF `external_account` ADC builder, and PR source-branch checkout helper.
  - `docker/ado.Dockerfile` (slim Python + `git` job image, no `cm`) and `templates/codemender-ado.yml` (PR scan and on-demand verification pipeline template).

## Decisions

<a id="decision-1"></a>
### Decision 1: Cloud Run Jobs as the Only Execution Backend

- **Implements:** [REQ-0001](spec.md#req-0001), [REQ-0002](spec.md#req-0002), [REQ-0004](spec.md#req-0004).
- **Choice:** `cm-ado` always dispatches `cm` to Cloud Run Jobs.
- **Alternatives Considered:**
  - *On-agent gVisor (`local` backend):* Requires custom privileged agent VMs, per-task network namespaces/NAT, and host egress filtering, and is unavailable on Microsoft-hosted agents.
  - *Agent-level container isolation:* Isolates the host VM from the container, not the job's ADO/OIDC tokens from `cm`'s post-fix build running outside `cm`'s inner sandbox.

<a id="decision-2"></a>
### Decision 2: Slim Job Image & Azure Pipelines Template

- **Implements:** [REQ-0001](spec.md#req-0001), [REQ-0007](spec.md#req-0007), [REQ-0008](spec.md#req-0008).
- **Choice:** `docker/ado.Dockerfile` is a digest-pinned slim Python image containing only `git` and `artifactstore`, `codemender`, `launcher[cloudrun]`, and `repohost[ado]` in an isolated virtualenv (no `cm`), avoiding pulling the multi-gigabyte runner image on every PR pipeline. `templates/codemender-ado.yml` exports `report.sarif`, `report.md`, `findings/`, `fixes/`, and `cm-logs/` on `find` and `verified/` on `verify` (`condition: always()`). For `CODEMENDER_LOG_LEVEL`, `cm-ado` reuses `codemender.log_format.parse_log_level` (defaulting unset, empty, or whitespace-only values to `info`, and clamping `critical` to `error` for both host logging and `RunManifest.log_level`).

<a id="decision-3"></a>
### Decision 3: PR Source Checkout & Git-Bundle/Override Hygiene

- **Implements:** [REQ-0003](spec.md#req-0003), [REQ-0006](spec.md#req-0006), aligned with [Launcher](../launcher/design.md) & [CodeMender Runner System Design](../../systems/codemender-runner/design.md) Decision 2.
- **Choice:** `templates/codemender-ado.yml` sets `fetchDepth: 0` so Azure Pipelines clones full history natively (handling repo auth, proxy, and custom CA); `cm-ado find` verifies local `head` (`SYSTEM_PULLREQUEST_SOURCECOMMITID`), `base` (`SYSTEM_PULLREQUEST_TARGETBRANCH` or PR API `lastMergeTargetCommit.commitId`), and merge-base availability, detaches `HEAD` at `head` with git hooks disabled and unsafe Git config keys overridden when Azure Pipelines checked out a synthetic PR merge commit, delegates `shared/repo.bundle` packaging and repository hygiene to `Launcher.ensure_repo_snapshot()`, and dispatches Cloud Run tasks with `--cache-uri`, `--task-id`, and a task-bounded timeout only (zero environment variables).
- **Alternatives Considered:**
  - *Shallow `fetchDepth: 1` with in-Python `git fetch`:* Re-implements Azure Pipelines' clone auth, proxy, and CA transport inside Python and expands the `SYSTEM_ACCESSTOKEN` attack surface.

<a id="decision-4"></a>
### Decision 4: `SYSTEM_ACCESSTOKEN` Default, Optional `CODEMENDER_ADO_TOKEN` & Dual Merge Gating

- **Implements:** [REQ-0001](spec.md#req-0001), [REQ-0007](spec.md#req-0007), [REQ-0008](spec.md#req-0008) ([ADR-0004](../../../../../adr/ADR-0004.md), [RepoHost REQ-0005](../repohost/spec.md#req-0005)).
- **Choice:** `cm-ado` defaults to `SYSTEM_ACCESSTOKEN` (`Authorization: Bearer`) for ADO Git REST API calls, with an optional `CODEMENDER_ADO_TOKEN` override (`Basic` for PATs or `Bearer` for Entra Service Principals) when a dedicated bot identity is desired. `AdoRepoHost` resolves the active token's identity via ADO `_apis/connectionData` (`authenticatedUser.id`) to verify thread authorship and prevent spoofed `<!-- codemender-summary -->` or finding comments. When an ADO token is present, `cm-ado` publishes `CodeMender / Security Gate` via the ADO PR Statuses API (`_apis/git/repositories/{repoId}/pullRequests/{prId}/statuses`), **and** honors `CODEMENDER_FAIL_ON_FINDINGS` (default `'true'`) for pipeline job exit-code gating.
- **Rationale:** `SYSTEM_ACCESSTOKEN` is short-lived and automatically rotated per pipeline run, avoiding static PAT management in enterprise deployments. Supporting both PR Statuses and exit-code gating lets organizations enforce required PR Branch Policies or simple build-validation gating without extra pipeline jobs.

<a id="decision-5"></a>
### Decision 5: In-Process WIF Impersonation (ADO Native OIDC Default + Entra Compatible)

- **Implements:** [REQ-0005](spec.md#req-0005).
- **Choice:** `cm-ado` accepts `GCP_OIDC_TOKEN` directly (minted via ADO native OIDC `vstoken.dev.azure.com` or an Entra ID WIF service connection) or exchanges `SYSTEM_OIDCREQUESTURI` + `SYSTEM_ACCESSTOKEN` in-process for an OIDC JWT, then writes the token and an `external_account` ADC file (`0600`, outside `$(Build.SourcesDirectory)`) impersonating `GCP_SERVICE_ACCOUNT` ([Terraform REQ-0004](../terraform/spec.md#req-0004)) and deletes them on exit.
- **Rationale:** Decoupling `cm-ado` from the OIDC issuer lets ADO-only + GCP customers use ADO native OIDC without an Azure subscription or Entra App Registration, while Azure-centric enterprises can use Entra ID WIF service connections with the same `cm-ado` binary.

<a id="decision-6"></a>
### Decision 6: Deterministic PR + Commit Scan Prefix

- **Implements:** [REQ-0008](spec.md#req-0008), [REQ-0009](spec.md#req-0009).
- **Choice:** Scans call the shared `build_gcs_cache_uri` helper to write under `gs://<bucket>/ado/<BUILD_REPOSITORY_ID>/prs/<pr_id>/<head_sha>/`, using Azure DevOps' immutable repository GUID (`BUILD_REPOSITORY_ID`) and `SYSTEM_PULLREQUEST_PULLREQUESTID`.
- **Rationale:** Using `BUILD_REPOSITORY_ID` keeps the repository identifier a single safe path segment invariant to project or repository renames, while scoping by PR ID prevents two PRs sharing a commit against different target branches from overwriting each other.

<a id="decision-7"></a>
### Decision 7: ADO PR `threadContext` Inline Positioning, Patch Fallback & On-Demand `verify`

- **Implements:** [REQ-0008](spec.md#req-0008), [REQ-0009](spec.md#req-0009) ([ADR-0004](../../../../../adr/ADR-0004.md)).
- **Choice:** `AdoRepoHost` posts inline PR threads using ADO `threadContext` (`filePath` prefixed with `/`, `rightFileStart`, `rightFileEnd`) containing formatted diff/patch remediation blocks (since ADO PR threads do not natively render GitHub/GitLab 1-click `suggestion` blocks). If the target line is outside the PR diff or ADO rejects `threadContext` with `400`/`422`, `AdoRepoHost` falls back once to posting a PR-level thread without `threadContext`, while `401`/`403`/`429`/`5xx` fail closed. `cm-ado verify` scans PR threads for authorized `@codemender verify` replies (or uses `--findings` / `CODEMENDER_VERIFY_FINDING`), reads cached scan outputs from the PR's deterministic GCS prefix, replies on finding threads, and updates `DISMISSED` sticky `Fix` cells to `🚫 Dismissed`.
- **Alternatives Considered:**
  - *Line-less file-level comments for all findings:* Loses inline diff context for findings within changed hunks.

## Open Questions

1. **Per-project Cloud Run isolation ([Terraform REQ-0004](../terraform/spec.md#req-0004)):** Onboarded ADO repositories sharing one Cloud Run Job, runtime SA, and transit bucket share Zone 3 transit access until Terraform provisions per-project Cloud Run Jobs/runtime SAs or bucket prefix IAM conditions.
1. **Automated `@codemender verify` webhook triggering:** Without an external ADO Service Hook webhook receiver, `cm-ado verify` runs via manual pipeline trigger or explicit parameter; an ADO Service Hook webhook can later trigger `verify` automatically on PR comment events.
