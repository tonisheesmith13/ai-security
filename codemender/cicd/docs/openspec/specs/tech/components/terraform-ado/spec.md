<!--
sdd_spec_id: docs/openspec/specs/tech/components/terraform-ado/spec.md
sdd_level: COMPONENT
sdd_implements:
  - docs/openspec/specs/tech/systems/security-and-trust-zones/spec.md
sdd_extends: docs/openspec/specs/tech/components/terraform/spec.md
-->

# Terraform (Azure DevOps) Component Specification

**Implements Spec:**
[Security and Trust Zones](../../systems/security-and-trust-zones/spec.md)

**Extends Spec:** [Terraform Component Specification](../terraform/spec.md)

**Governing Journeys:**

- **CI / Security Operator (`ci-operator`)**: As an operator setting up
  CodeMender for Azure DevOps ([User Journeys](../../../index.md#user-journeys)),
  I want Terraform to set up keyless Google Cloud sign-in and Cloud Run scanning
  without static cloud keys.

## Overview

This setup lets an Azure Pipelines pull request validation run sign in to Google
Cloud using a short-lived OIDC token instead of static cloud keys. It extends
the shared [Terraform Component Specification](../terraform/spec.md) root
(inheriting var-driven multi-host activation and
[least-privilege Cloud Run permissions](../terraform/spec.md#req-0004)). This
spec defines only the rules unique to Azure DevOps.

## Requirements

### REQ-0001: Azure DevOps Sign-In Rules and Cloud Run Wiring {#req-0001}

Extending [Terraform Cloud Run mode](../terraform/spec.md#req-0004) for
[Azure DevOps' Cloud Run-only runner](../ado/spec.md#req-0002):

1. **Azure DevOps input activation and Cloud Run-only rules:** Operators MUST
   configure Azure DevOps through the root's nullable `ado` object input (per
   [Terraform REQ-0001](../terraform/spec.md#req-0001) and
   [REQ-0002](../terraform/spec.md#req-0002)). Whenever `ado` is configured
   (standalone or alongside another host), `local` execution mode MUST be
   rejected at plan time, ADO input validation MUST run, and the regional
   `gcp_region` check from [Terraform REQ-0002](../terraform/spec.md#req-0002)
   applies (rejecting empty values and `'global'`).
1. **ADO-specific default names:** Default names for Azure DevOps' sign-in
   pool, provider, and coordinator account MUST use an ADO-specific prefix
   (`codemender-ado-wif-*`) so they never collide with other enabled hosts.
1. **Supported OIDC issuers and HTTPS validation:** The sign-in provider MUST
   support both:
   - **ADO Native OIDC (`oidc_type = "ado"`, default):** Uses
     `https://vstoken.dev.azure.com/<org_id>` where `org_id` MUST be a valid
     UUID/GUID.
   - **Entra ID WIF (`oidc_type = "entra"`):** Uses
     `https://login.microsoftonline.com/<entra_tenant_id>/v2.0` where
     `entra_tenant_id` MUST be a valid UUID/GUID.
   Planning MUST fail when `org_url` is non-HTTPS or when the required issuer
   GUID for the selected `oidc_type` is missing or malformed.
1. **Bounded subject length and two-layer allowlist checks:** Sign-in MUST keep
   `google.subject` within Google Cloud's 127-character limit. Operators MUST
   provide at least one non-empty allowlist entry (`allowed_project_ids` or
   `allowed_repo_ids` for ADO Native OIDC, or `allowed_subject_ids` for Entra
   ID WIF), and planning MUST fail if the required allowlist is empty or
   contains wildcards. Both Google Cloud's token-exchange `attribute_condition`
   and the coordinator service account's `roles/iam.workloadIdentityUser`
   principal bindings MUST restrict access strictly to the allowlisted
   identifiers.

#### Scenario: Allowlisted ADO identifiers wire both trust layers while invalid inputs fail at plan time

- **GIVEN** an operator configures `ado` in `cloud_run` mode with a valid
  region, `oidc_type = "ado"`, a valid `org_id` GUID, and `allowed_project_ids`
- **WHEN** `terraform plan` runs
- **THEN** the WIF provider uses `https://vstoken.dev.azure.com/<org_id>`,
  token exchange restricts access strictly to the allowlisted project/repository
  IDs, and coordinator service account impersonation binds strictly to those
  allowlisted principals
- **AND** selecting `local` execution mode or `'global'` region, leaving the
  allowlist empty, or passing a malformed GUID or non-HTTPS `org_url` fails at
  plan time.

### REQ-0002: Azure DevOps Pipeline Variables, Variable Group & Secret Boundary {#req-0002}

Supporting the [Azure DevOps runner variable contract](../ado/spec.md#req-0001)
and [job image contract](../ado/spec.md#req-0008):

1. **Grouped settings output:** Every apply where `ado` is configured MUST
   export a single grouped `ado_ci_variables` map containing the six non-secret
   settings expected by `cm-ado` (formatted per
   [ADO pipeline variables](../ado/spec.md#req-0001), with `GCP_WIF_PROVIDER`
   using Google Cloud's numeric project-number provider format):
   - `GCP_PROJECT_ID`
   - `GCP_WIF_PROVIDER`
   - `GCP_SERVICE_ACCOUNT`
   - `CODEMENDER_GCS_TRANSIT_BUCKET`
   - `CODEMENDER_CLOUD_RUN_JOB_NAME`
   - `CODEMENDER_GCP_REGION`
1. **Optional Azure DevOps Variable Group setup:** When `ado` is configured and
   `manage_ado_resources` is `true`, Terraform MUST create an Azure DevOps
   Variable Group (`codemender-gcp` by default) containing all six non-secret
   variables on the target ADO project(s). When `ado` is `null` or
   `manage_ado_resources` is `false`, Terraform MUST make zero Azure DevOps API
   calls and succeed without an ADO token or network access to Azure DevOps.
1. **Token and job image boundaries:** Terraform MUST NOT accept, create, or
   store `CODEMENDER_ADO_TOKEN` or `SYSTEM_ACCESSTOKEN` in inputs or state, and
   MUST NOT build the `docker/ado.Dockerfile` job image. It MUST print manual
   setup steps for granting the Project Collection Build Service **Contribute to
   pull requests** (or adding an optional `CODEMENDER_ADO_TOKEN` secret),
   configuring PR Build Validation / Status Check branch policies, and pushing
   the digest-pinned job image (`@sha256:...`).

#### Scenario: Skipping ADO API calls when `manage_ado_resources` is false

- **GIVEN** an operator configures `ado` in `cloud_run` mode with
  `manage_ado_resources = false`
- **WHEN** `terraform apply` runs without ADO provider credentials
- **THEN** Terraform provisions the GCP WIF pool, provider, service account,
  Cloud Run Job, and transit bucket, exports `ado_ci_variables`, makes zero
  Azure DevOps API calls, and prints manual setup steps for the ADO Variable
  Group, Build Service permissions, branch policy, and job image.
