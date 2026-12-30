# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Governing: docs/openspec/specs/tech/components/terraform-ado/spec.md#req-0001
# Governing: docs/openspec/specs/tech/components/terraform-ado/spec.md#req-0002

locals {
  project_ids = distinct([for id in var.allowed_project_ids : trimspace(id)])
  repo_ids    = distinct([for id in var.allowed_repo_ids : trimspace(id)])
  subject_ids = distinct([for id in var.allowed_subject_ids : trimspace(id)])

  is_ado_oidc = var.oidc_type == "ado"

  # OIDC issuer URI for GCP WIF: ADO Native OIDC vs. Entra ID WIF.
  oidc_issuer_uri = (
    local.is_ado_oidc
    ? "https://vstoken.dev.azure.com/${trimspace(var.org_id)}"
    : "https://login.microsoftonline.com/${trimspace(var.entra_tenant_id)}/v2.0"
  )

  oidc_attribute_mapping = tomap(
    local.is_ado_oidc
    ? {
      "google.subject"          = "assertion.sub"
      "attribute.project_id"    = "assertion.project_id"
      "attribute.repository_id" = "assertion.repository_id"
    }
    : {
      "google.subject" = "assertion.sub"
      "attribute.sub"  = "assertion.sub"
    }
  )

  ado_project_clauses = (
    length(local.project_ids) > 0
    ? ["assertion.project_id in ${jsonencode(local.project_ids)}"]
    : []
  )

  ado_repo_clauses = (
    length(local.repo_ids) > 0
    ? ["assertion.repository_id in ${jsonencode(local.repo_ids)}"]
    : []
  )

  ado_allowlist_clauses = concat(
    local.ado_project_clauses,
    local.ado_repo_clauses,
  )

  oidc_attribute_condition = (
    local.is_ado_oidc
    ? join(" || ", local.ado_allowlist_clauses)
    : "assertion.sub in ${jsonencode(local.subject_ids)}"
  )

  wif_principal_subpaths = tolist(
    local.is_ado_oidc
    ? concat(
      [for project_id in local.project_ids : "attribute.project_id/${project_id}"],
      [for repo_id in local.repo_ids : "attribute.repository_id/${repo_id}"],
    )
    : [for subject_id in local.subject_ids : "attribute.sub/${subject_id}"]
  )

  ci_variables = {
    GCP_PROJECT_ID                = var.gcp_project_id
    GCP_WIF_PROVIDER              = var.gcp_workload_identity_provider
    GCP_SERVICE_ACCOUNT           = var.gcp_service_account
    CODEMENDER_GCS_TRANSIT_BUCKET = var.gcs_transit_bucket_name
    CODEMENDER_CLOUD_RUN_JOB_NAME = var.cloud_run_job_name
    CODEMENDER_GCP_REGION         = var.gcp_region
  }
}

# Optionally provision the non-secret Variable Group on each allowlisted ADO project.
resource "azuredevops_variable_group" "ci_variables" {
  for_each     = var.manage_ado_resources ? toset(local.project_ids) : toset([])
  project_id   = each.value
  name         = trimspace(var.variable_group_name)
  description  = "CodeMender CI/CD non-secret GCP and Cloud Run configuration"
  allow_access = true

  dynamic "variable" {
    for_each = local.ci_variables
    content {
      name  = variable.key
      value = variable.value
    }
  }
}
