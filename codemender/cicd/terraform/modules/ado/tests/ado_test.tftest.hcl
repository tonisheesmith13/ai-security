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

variables {
  gcp_project_id                 = "test-project-123"
  gcp_region                     = "us-central1"
  gcp_workload_identity_provider = "projects/123456789/locations/global/workloadIdentityPools/codemender-ado-wif-pool/providers/codemender-ado-wif-provider"
  gcp_service_account            = "codemender-ado-wif-sa@test-project-123.iam.gserviceaccount.com"
  gcs_transit_bucket_name        = "test-project-123-reports"
  cloud_run_job_name             = "codemender-runner"
  org_id                         = "11111111-1111-1111-1111-111111111111"
  allowed_project_ids            = ["22222222-2222-2222-2222-222222222222"]
}

run "ado_native_oidc_without_ado_api" {
  command = plan

  assert {
    condition     = output.oidc_issuer_uri == "https://vstoken.dev.azure.com/11111111-1111-1111-1111-111111111111"
    error_message = "Expected ADO Native OIDC issuer URI."
  }

  assert {
    condition     = length(azuredevops_variable_group.ci_variables) == 0
    error_message = "Expected zero Variable Groups when manage_ado_resources is false."
  }

  assert {
    condition     = length(output.ado_ci_variables) == 6
    error_message = "Expected all 6 non-secret CI variables in ado_ci_variables."
  }
}

run "entra_oidc_scoping" {
  command = plan

  variables {
    oidc_type           = "entra"
    entra_tenant_id     = "33333333-3333-3333-3333-333333333333"
    allowed_subject_ids = ["44444444-4444-4444-4444-444444444444"]
  }

  assert {
    condition     = output.oidc_issuer_uri == "https://login.microsoftonline.com/33333333-3333-3333-3333-333333333333/v2.0"
    error_message = "Expected Entra ID OIDC issuer URI."
  }

  assert {
    condition     = contains(output.wif_principal_subpaths, "attribute.sub/44444444-4444-4444-4444-444444444444")
    error_message = "Expected Entra subject ID binding in wif_principal_subpaths."
  }
}

run "reject_global_region" {
  command = plan

  variables {
    gcp_region = "global"
  }

  expect_failures = [
    var.gcp_region,
  ]
}

run "reject_invalid_org_id" {
  command = plan

  variables {
    org_id = "not-a-guid"
  }

  expect_failures = [
    var.org_id,
  ]
}
