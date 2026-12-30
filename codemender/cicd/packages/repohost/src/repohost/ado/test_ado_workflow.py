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

# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0004
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0007
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0009

"""Unit tests for `repohost.ado.ado_workflow` and `repohost.ado.__main__`."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from repohost import workflow
from repohost.ado import __main__ as ado_main
from repohost.ado import ado_workflow
from repohost.ado import runner


def _config(fail_on_findings: bool = True) -> runner.AdoRunnerConfig:
  return runner.AdoRunnerConfig(
      gcp_project_id="my-gcp-project",
      gcp_wif_provider=(
          "projects/123456789/locations/global/workloadIdentityPools/"
          "codemender-ado-wif-pool/providers/codemender-ado-wif-provider"
      ),
      gcp_service_account=(
          "codemender-ado-wif-sa@my-gcp-project.iam.gserviceaccount.com"
      ),
      gcs_transit_bucket="my-transit-bucket",
      cloud_run_job_name="codemender-runner",
      gcp_region="us-central1",
      gcp_oidc_token="header.payload.sig",
      fail_on_findings=fail_on_findings,
  )


class AdoWorkflowTest(unittest.TestCase):

  def test_run_find_exit_codes_for_actionable_gate(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      ws = Path(tmp)
      with mock.patch.object(workflow, "Workflow") as wf_cls:
        wf_inst = wf_cls.return_value
        wf_inst.run_find.return_value = workflow.WorkflowFindOutcome(
            ok=True,
            status=workflow.FindStatus.ACTIONABLE,
            finding_ids=("f-1",),
        )
        rc_fail = ado_workflow.run_find(
            _config(fail_on_findings=True),
            host=mock.Mock(),
            launcher=mock.Mock(),
            workspace_dir=ws,
        )
        self.assertEqual(rc_fail, 1)

        rc_pass = ado_workflow.run_find(
            _config(fail_on_findings=False),
            host=mock.Mock(),
            launcher=mock.Mock(),
            workspace_dir=ws,
        )
        self.assertEqual(rc_pass, 0)
        self.assertEqual(wf_inst.export_artifacts.call_count, 2)

  def test_verify_requires_ado_token(self) -> None:
    env = {
        "GCP_PROJECT_ID": "my-gcp-project",
        "GCP_WIF_PROVIDER": (
            "projects/123456789/locations/global/workloadIdentityPools/"
            "codemender-ado-wif-pool/providers/codemender-ado-wif-provider"
        ),
        "GCP_SERVICE_ACCOUNT": (
            "codemender-ado-wif-sa@my-gcp-project.iam.gserviceaccount.com"
        ),
        "CODEMENDER_GCS_TRANSIT_BUCKET": "my-transit-bucket",
        "CODEMENDER_CLOUD_RUN_JOB_NAME": "codemender-runner",
        "CODEMENDER_GCP_REGION": "us-central1",
        "GCP_OIDC_TOKEN": "header.payload.sig",
    }
    rc = ado_main.main(["verify"], env=env)
    self.assertEqual(rc, 1)
