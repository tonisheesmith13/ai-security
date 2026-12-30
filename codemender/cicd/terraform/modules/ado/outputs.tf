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

# --- Shared WIF Module Contract Outputs ---

output "oidc_issuer_uri" {
  description = "Azure DevOps or Entra ID OIDC issuer URI for GCP Workload Identity Provider."
  value       = local.oidc_issuer_uri
}

output "oidc_attribute_mapping" {
  description = "OIDC claim attribute mappings for GCP Workload Identity Provider."
  value       = local.oidc_attribute_mapping
}

output "oidc_attribute_condition" {
  description = "CEL attribute condition restricting GCP WIF token exchange to allowlisted ADO or Entra identifiers."
  value       = local.oidc_attribute_condition
}

output "wif_principal_subpaths" {
  description = "Workload Identity Pool principalSet subpaths bound to the coordinator service account."
  value       = local.wif_principal_subpaths
}

# --- ADO Pipeline Configuration & Manual Setup Outputs ---

output "ado_ci_variables" {
  description = "Grouped map of the six non-secret Azure DevOps pipeline variables expected by cm-ado."
  value       = local.ci_variables
}

output "variable_group_ids" {
  description = "Map of ADO project ID to created Variable Group ID (empty when manage_ado_resources is false)."
  value       = { for k, vg in azuredevops_variable_group.ci_variables : k => vg.id }
}

output "next_step_ado_manual_setup" {
  description = "Manual setup steps for ADO Build Service permissions, branch policies, and job image digest pinning."
  value       = <<-EOT
    Azure DevOps Manual Setup Steps:
    1. Build Service PR Permissions:
       In Project Settings -> Repositories -> Security, grant 'Project Collection Build Service'
       'Contribute to pull requests' = Allow (or configure an optional secret CODEMENDER_ADO_TOKEN).
    2. Variable Group ('${trimspace(var.variable_group_name)}'):
       ${var.manage_ado_resources ? "Provisioned automatically on allowlisted project(s)." : "Create a Variable Group with the six values from 'terraform output ado_ci_variables'."}
    3. Branch Policy:
       Under Repos -> Branches -> Branch Policies, add Build Validation for your CodeMender pipeline
       and optionally add a Status Check for 'CodeMender / Security Gate'.
    4. Job Image:
       Build and push docker/ado.Dockerfile to your container registry and pin its @sha256:... digest
       in templates/codemender-ado.yml.
  EOT
}
