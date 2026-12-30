<!--
sdd_spec_id: docs/openspec/specs/tech/components/terraform-ado/spec.md
sdd_level: COMPONENT
sdd_implements:
  - docs/openspec/specs/tech/systems/security-and-trust-zones/spec.md
sdd_extends: docs/openspec/specs/tech/components/terraform/spec.md
-->

# Design: Terraform for Azure DevOps

## Context

This design backs the [Terraform (Azure DevOps) Component Specification](spec.md).
Because Azure Pipelines runs CodeMender only on Cloud Run Jobs
([ADO design](../ado/design.md#decision-1)), Terraform sets up keyless sign-in
from Azure Pipelines to Google Cloud plus the Cloud Run scanner and temporary
storage bucket, and optionally provisions the ADO Variable Group.

```mermaid
flowchart TD
    A["1. Azure Pipelines PR job"] -->|"Short-lived OIDC token"| B["2. Google Cloud identity check"]
    B -->|"Temporary access"| C["3. Coordinator identity"]
    C -->|"Uploads code snapshot"| D["4. Temporary storage bucket"]
    C -->|"Starts and watches"| E["5. Cloud Run scanner job"]
    E -->|"Runs as isolated worker"| F["6. Reads code, calls Gemini"]
    D -.->|"Input and results"| F
```

**Non-Goals:** Local runner mode, default-branch scans, fork PRs, and
per-project Cloud Run multi-tenancy in V1.

## Decisions

<a id="decision-1"></a>
### Decision 1: ADO Child Module Contract & Provider Wiring

- **Implements:** [REQ-0001](spec.md#req-0001), [REQ-0002](spec.md#req-0002).
- **Choice:** Plug Azure DevOps into the shared multi-host root architecture
  ([Terraform Decision 6](../terraform/design.md#decision-6)) by adding
  `terraform/modules/ado/` declaring `microsoft/azuredevops` in
  `required_providers` and exporting the shared 4-output OIDC contract
  (`oidc_issuer_uri`, `oidc_attribute_mapping`, `oidc_attribute_condition`,
  `wif_principal_subpaths`). Configure ADO via the root's nullable `ado`
  object using fixed `codemender-ado-wif-*` WIF defaults. Configure
  `provider "azuredevops"` in root `terraform/provider.tf` using environment
  variable authentication (`AZDO_ORG_SERVICE_URL` / `AZDO_PERSONAL_ACCESS_TOKEN`
  or `var.ado.org_url`), making zero ADO API calls when `var.ado == null` or
  `manage_ado_resources = false`.
- **Rationale:**
  - **Matches existing host pattern:** Reuses the root's var-driven `for_each`
    WIF composition and shared Cloud Run Job / transit bucket alongside GitHub
    and GitLab with zero duplicated root plumbing.
  - **Graceful opt-out for ADO APIs:** Supporting `manage_ado_resources = false`
    lets GCP admins provision WIF and Cloud Run without needing an ADO PAT or
    Variable Group permissions.

<a id="decision-2"></a>
### Decision 2: Single Shared Coordinator Service Account

- **Implements:** [REQ-0001](spec.md#req-0001).
- **Choice:** All onboarded ADO repositories impersonate one shared coordinator
  service account (`codemender-ado-wif-sa`), reusing `terraform/modules/wif/`
  while remaining distinct from `codemender-wif-sa` (GitHub) and
  `codemender-gitlab-wif-sa` (GitLab) when multiple hosts share one root state.
- **Rationale:** Onboarded repositories already share one Cloud Run Job,
  worker identity, and transit bucket, so separate coordinator accounts add
  setup overhead without adding isolation
  ([Security and Trust Zones](../../systems/security-and-trust-zones/design.md)).

<a id="decision-3"></a>
### Decision 3: Dual OIDC Issuer Support (ADO Native OIDC Default + Entra ID WIF)

- **Implements:** [REQ-0001](spec.md#req-0001).
- **Choice:** Support `oidc_type = "ado"` (default, `https://vstoken.dev.azure.com/<org_id>`)
  and `oidc_type = "entra"` (`https://login.microsoftonline.com/<entra_tenant_id>/v2.0`):
  - For **ADO Native OIDC**, map `google.subject` to a bounded identifier
    within 127 characters and map ADO project/repository claims so
    `attribute_condition` and `wif_principal_subpaths` restrict access strictly
    to `allowed_project_ids` / `allowed_repo_ids`.
  - For **Entra ID WIF**, map `google.subject` from `assertion.sub` and
    restrict both `attribute_condition` and `wif_principal_subpaths` strictly to
    `allowed_subject_ids` (the Entra service principal object IDs).
- **Rationale:** ADO Native OIDC lets GCP-focused teams authenticate Azure
  Pipelines without creating an Azure Subscription or Entra App Registration,
  while Entra ID WIF supports enterprises that standardize all federation
  through Entra ID.

<a id="decision-4"></a>
### Decision 4: Optional Variable Group Provisioning & Manual Secret Boundary

- **Implements:** [REQ-0002](spec.md#req-0002).
- **Choice:** Always export `ado_ci_variables` (with `GCP_WIF_PROVIDER`
  formatted as `projects/<project_number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`).
  When `manage_ado_resources = true`, create `azuredevops_variable_group`
  (`codemender-gcp`) with the six non-secret variables. Keep
  `CODEMENDER_ADO_TOKEN` and `SYSTEM_ACCESSTOKEN` strictly outside Terraform
  state, and print `next_step_ado_manual_setup` instructions for Build Service
  PR permissions (`Contribute to pull requests`), PR Build Validation / Status
  Check branch policies, and the digest-pinned `docker/ado.Dockerfile` image.
- **Rationale:**
  - **Single-apply convenience with safe opt-out:** Creating the Variable Group
    automatically avoids typos in `GCP_WIF_PROVIDER` and resource names when the
    operator has ADO permissions, while `manage_ado_resources = false` lets
    GCP-only operators still deploy WIF and Cloud Run without ADO credentials.
  - **No runtime secrets in Terraform state:** Keeping `CODEMENDER_ADO_TOKEN`
    outside Terraform ensures runtime credentials are never persisted in state.
  - **No public image hosting in Terraform:** Keeping `docker/ado.Dockerfile`
    build/push outside Terraform matches the GitLab pattern and avoids forcing
    a public Artifact Registry mirror for the slim wrapper image.
- **Alternatives considered:**
  - *Require ADO Variable Group creation unconditionally:* Blocks operators who
    only have GCP permissions from running `terraform apply`.
