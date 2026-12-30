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

# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0001
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0005

"""Unit tests for `repohost.ado.runner`."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from repohost.ado import runner


def _base_env(**overrides: str) -> dict[str, str]:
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
  env.update(overrides)
  return env


class AdoRunnerConfigTest(unittest.TestCase):

  def test_valid_config_with_direct_oidc_token(self) -> None:
    cfg = runner.AdoRunnerConfig.from_env(_base_env())
    self.assertEqual(cfg.gcp_project_id, "my-gcp-project")
    self.assertEqual(cfg.log_level, "info")
    self.assertTrue(cfg.fail_on_findings)
    self.assertTrue(cfg.fix_enabled)
    self.assertEqual(cfg.max_workers, 4)

  def test_valid_config_with_ado_oidc_request_uri(self) -> None:
    env = _base_env(
        SYSTEM_OIDCREQUESTURI="https://dev.azure.com/org/_apis/oidc",
        SYSTEM_ACCESSTOKEN="ado-sys-token",
    )
    del env["GCP_OIDC_TOKEN"]
    cfg = runner.AdoRunnerConfig.from_env(env)
    self.assertEqual(cfg.effective_ado_token, "ado-sys-token")
    self.assertFalse(cfg.uses_pat_auth)

  def test_pat_override_sets_uses_pat_auth(self) -> None:
    cfg = runner.AdoRunnerConfig.from_env(
        _base_env(
            SYSTEM_ACCESSTOKEN="sys-tok",
            CODEMENDER_ADO_TOKEN="pat-tok",
        )
    )
    self.assertEqual(cfg.effective_ado_token, "pat-tok")
    self.assertTrue(cfg.uses_pat_auth)

  def test_rejects_local_backend_and_sandbox_overrides(self) -> None:
    with self.assertRaises(runner.AdoConfigError) as ctx:
      runner.AdoRunnerConfig.from_env(
          _base_env(
              CODEMENDER_BACKEND="local",
              CODEMENDER_SANDBOX_IMAGE="evil",
          )
      )
    self.assertIn("CODEMENDER_BACKEND", str(ctx.exception))
    self.assertIn("CODEMENDER_SANDBOX_IMAGE", str(ctx.exception))

  def test_rejects_global_region(self) -> None:
    with self.assertRaises(runner.AdoConfigError) as ctx:
      runner.AdoRunnerConfig.from_env(_base_env(CODEMENDER_GCP_REGION="global"))
    self.assertIn("CODEMENDER_GCP_REGION", str(ctx.exception))

  def test_normalizes_and_clamps_log_level(self) -> None:
    cfg_blank = runner.AdoRunnerConfig.from_env(
        _base_env(CODEMENDER_LOG_LEVEL="   ")
    )
    self.assertEqual(cfg_blank.log_level, "info")
    cfg_crit = runner.AdoRunnerConfig.from_env(
        _base_env(CODEMENDER_LOG_LEVEL="CRITICAL")
    )
    self.assertEqual(cfg_crit.log_level, "error")
    with self.assertRaises(runner.AdoConfigError):
      runner.AdoRunnerConfig.from_env(_base_env(CODEMENDER_LOG_LEVEL="trace"))

  def test_requires_oidc_credentials(self) -> None:
    env = _base_env()
    del env["GCP_OIDC_TOKEN"]
    with self.assertRaises(runner.AdoConfigError) as ctx:
      runner.AdoRunnerConfig.from_env(env)
    self.assertIn("GCP_OIDC_TOKEN", str(ctx.exception))


class SetupWifCredentialsTest(unittest.TestCase):

  def test_stages_0600_adc_outside_repo_and_cleans_up(self) -> None:
    cfg = runner.AdoRunnerConfig.from_env(_base_env())
    with tempfile.TemporaryDirectory() as ws_tmp:
      ws = Path(ws_tmp).resolve()
      with mock.patch.dict(
          os.environ,
          {"GOOGLE_APPLICATION_CREDENTIALS": "/tmp/stale-key.json"},
          clear=False,
      ):
        with runner.setup_wif_credentials(cfg, workspace_dir=ws) as adc_path:
          self.assertTrue(adc_path.exists())
          self.assertNotIn(ws, adc_path.parents)
          self.assertEqual(adc_path.stat().st_mode & 0o777, 0o600)
          payload = json.loads(adc_path.read_text(encoding="utf-8"))
          self.assertEqual(payload["type"], "external_account")
          self.assertEqual(
              os.environ["GOOGLE_APPLICATION_CREDENTIALS"], str(adc_path)
          )
        self.assertFalse(adc_path.exists())
        self.assertEqual(
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"], "/tmp/stale-key.json"
        )
