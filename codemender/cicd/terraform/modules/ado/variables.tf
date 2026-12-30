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

# --- Azure DevOps OIDC Scoping & Allowlists ---

variable "org_url" {
  type        = string
  default     = ""
  nullable    = false
  description = "HTTPS URL of the Azure DevOps organization (e.g. 'https://dev.azure.com/my-org'). Required when manage_ado_resources is true."

  validation {
    condition     = trimspace(var.org_url) == "" || can(regex("^https://[^/\\s?#]+(/[^\\s?#]*)?$", trimspace(var.org_url)))
    error_message = "org_url must be empty or a valid HTTPS URL (for example, 'https://dev.azure.com/my-org')."
  }
}

variable "oidc_type" {
  type        = string
  default     = "ado"
  nullable    = false
  description = "OIDC issuer type for GCP WIF: 'ado' (ADO Native OIDC via vstoken.dev.azure.com) or 'entra' (Entra ID WIF)."

  validation {
    condition     = contains(["ado", "entra"], var.oidc_type)
    error_message = "oidc_type must be either 'ado' or 'entra'."
  }
}

variable "org_id" {
  type        = string
  default     = ""
  nullable    = false
  description = "Azure DevOps organization GUID used for ADO Native OIDC issuer (https://vstoken.dev.azure.com/<org_id>)."

  validation {
    condition     = var.oidc_type != "ado" || can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", trimspace(var.org_id)))
    error_message = "org_id must be a valid UUID/GUID when oidc_type is 'ado'."
  }
}

variable "entra_tenant_id" {
  type        = string
  default     = ""
  nullable    = false
  description = "Entra ID tenant GUID used for Entra WIF issuer (https://login.microsoftonline.com/<entra_tenant_id>/v2.0)."

  validation {
    condition     = var.oidc_type != "entra" || can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", trimspace(var.entra_tenant_id)))
    error_message = "entra_tenant_id must be a valid UUID/GUID when oidc_type is 'entra'."
  }
}

variable "allowed_project_ids" {
  type        = list(string)
  default     = []
  nullable    = false
  description = "Azure DevOps project IDs authorized via WIF (and target projects when manage_ado_resources is true)."

  validation {
    condition     = alltrue([for id in var.allowed_project_ids : id != null && length(trimspace(id)) > 0 && !can(regex("[*?]", id))])
    error_message = "Each entry in allowed_project_ids must be a non-empty identifier without wildcards."
  }
}

variable "allowed_repo_ids" {
  type        = list(string)
  default     = []
  nullable    = false
  description = "Azure DevOps repository IDs authorized via WIF (matched against assertion.repository_id when oidc_type is 'ado')."

  validation {
    condition     = alltrue([for id in var.allowed_repo_ids : id != null && length(trimspace(id)) > 0 && !can(regex("[*?]", id))])
    error_message = "Each entry in allowed_repo_ids must be a non-empty identifier without wildcards."
  }

  validation {
    condition     = var.oidc_type != "ado" || (length(var.allowed_project_ids) + length(var.allowed_repo_ids) > 0)
    error_message = "At least one ID must be provided in allowed_project_ids or allowed_repo_ids when oidc_type is 'ado'."
  }
}

variable "allowed_subject_ids" {
  type        = list(string)
  default     = []
  nullable    = false
  description = "Entra ID service principal object IDs (sub claims) authorized via WIF when oidc_type is 'entra'."

  validation {
    condition     = alltrue([for id in var.allowed_subject_ids : id != null && length(trimspace(id)) > 0 && !can(regex("[*?]", id))])
    error_message = "Each entry in allowed_subject_ids must be a non-empty identifier without wildcards."
  }

  validation {
    condition     = var.oidc_type != "entra" || length(var.allowed_subject_ids) > 0
    error_message = "At least one subject ID must be provided in allowed_subject_ids when oidc_type is 'entra'."
  }
}

variable "manage_ado_resources" {
  type        = bool
  default     = false
  nullable    = false
  description = "Whether Terraform should create the Azure DevOps Variable Group (codemender-gcp) on allowed_project_ids."

  validation {
    condition     = !var.manage_ado_resources || trimspace(var.org_url) != ""
    error_message = "org_url is required when manage_ado_resources is true."
  }

  validation {
    condition     = !var.manage_ado_resources || length(var.allowed_project_ids) > 0
    error_message = "allowed_project_ids must contain at least one project ID when manage_ado_resources is true."
  }
}

variable "variable_group_name" {
  type        = string
  default     = "codemender-gcp"
  nullable    = false
  description = "Name of the Azure DevOps Variable Group created when manage_ado_resources is true."

  validation {
    condition     = length(trimspace(var.variable_group_name)) > 0
    error_message = "variable_group_name must not be empty."
  }
}

# --- GCP & Cloud Run Inputs for ADO Pipeline Variables ---

variable "gcp_project_id" {
  type        = string
  nullable    = false
  description = "Google Cloud Project ID configured as ADO pipeline variable GCP_PROJECT_ID."

  validation {
    condition     = length(trimspace(var.gcp_project_id)) > 0
    error_message = "gcp_project_id must not be empty."
  }
}

variable "gcp_region" {
  type        = string
  nullable    = false
  description = "Regional Google Cloud location configured as ADO pipeline variable CODEMENDER_GCP_REGION."

  validation {
    condition     = length(trimspace(var.gcp_region)) > 0 && lower(trimspace(var.gcp_region)) != "global"
    error_message = "gcp_region must be a valid Google Cloud region (for example, 'us-central1'); 'global' and empty values are not supported for Azure DevOps."
  }
}

variable "gcp_workload_identity_provider" {
  type        = string
  nullable    = false
  description = "Numeric project-number Workload Identity Provider resource name for GCP_WIF_PROVIDER."
}

variable "gcp_service_account" {
  type        = string
  nullable    = false
  description = "Shared coordinator Service Account email configured as ADO pipeline variable GCP_SERVICE_ACCOUNT."
}

variable "gcs_transit_bucket_name" {
  type        = string
  nullable    = false
  description = "Name of the GCS transit bucket configured as ADO pipeline variable CODEMENDER_GCS_TRANSIT_BUCKET."

  validation {
    condition     = length(trimspace(var.gcs_transit_bucket_name)) > 0
    error_message = "gcs_transit_bucket_name is required for Azure DevOps Cloud Run execution."
  }
}

variable "cloud_run_job_name" {
  type        = string
  nullable    = false
  description = "Name of the Cloud Run Job configured as ADO pipeline variable CODEMENDER_CLOUD_RUN_JOB_NAME."

  validation {
    condition     = length(trimspace(var.cloud_run_job_name)) > 0
    error_message = "cloud_run_job_name is required for Azure DevOps Cloud Run execution."
  }
}
