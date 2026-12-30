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

# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0003
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0004
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0007
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0009
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0012

"""Cloud Run `find` and `verify` workflow orchestration for `cm-ado`."""

from __future__ import annotations

import logging
from pathlib import Path

from launcher import base as launcher_base
from repohost import base as repohost_base
from repohost import workflow
from repohost.ado import runner

logger = logging.getLogger(__name__)


def _evaluate_find_exit_code(
    config: runner.AdoRunnerConfig,
    outcome: workflow.WorkflowFindOutcome,
) -> int:
  """Logs clear failure or findings-gate diagnostics and returns `0` or `1`."""
  if not outcome.ok:
    error_message = (outcome.error or "unknown error").rstrip(".")
    logger.error(
        "CodeMender scan failed: %s. Check the pipeline log for worker "
        "details.",
        error_message,
    )
    return 1
  if config.fail_on_findings and outcome.status == workflow.FindStatus.ACTIONABLE:
    finding_count = len(outcome.findings) or len(outcome.finding_ids)
    logger.error(
        "CodeMender detected %d actionable security finding(s) "
        "(CODEMENDER_FAIL_ON_FINDINGS=true); remediate the finding(s) or set "
        "CODEMENDER_FAIL_ON_FINDINGS=false to report without failing the "
        "pipeline.",
        finding_count,
    )
    return 1
  return 0


def _build_workflow(
    config: runner.AdoRunnerConfig,
    *,
    host: repohost_base.RepoHost,
    launcher: launcher_base.Launcher,
    workspace_dir: Path,
) -> workflow.Workflow:
  """Constructs `Workflow` configured for Azure DevOps PR scanning."""
  workflow_config = workflow.WorkflowConfig(
      workspace_dir,
      fix_enabled=config.fix_enabled,
      fail_on_findings=False,
      max_parallel=config.max_workers,
      best_effort_summary=True,
  )
  return workflow.Workflow(host, launcher, workflow_config)


def run_find(
    config: runner.AdoRunnerConfig,
    *,
    host: repohost_base.RepoHost,
    launcher: launcher_base.Launcher,
    workspace_dir: Path,
) -> int:
  """Runs a PR scan (and optional fixes) and exports pipeline artifacts."""
  scan_workflow = _build_workflow(
      config, host=host, launcher=launcher, workspace_dir=workspace_dir
  )
  try:
    outcome = scan_workflow.run_find()
  except KeyboardInterrupt:
    logger.error("CodeMender scan was cancelled by signal before completion.")
    scan_workflow.cancel()
    return 1
  finally:
    scan_workflow.export_artifacts(workspace_dir.resolve())

  return _evaluate_find_exit_code(config, outcome)


def run_verify(
    config: runner.AdoRunnerConfig,
    *,
    host: repohost_base.RepoHost,
    launcher: launcher_base.Launcher,
    workspace_dir: Path,
) -> int:
  """Runs on-demand `@codemender verify` against cached PR scan outputs."""
  verify_workflow = _build_workflow(
      config, host=host, launcher=launcher, workspace_dir=workspace_dir
  )
  try:
    finding_ids = (
        [f.strip() for f in config.verify_finding.split(",") if f.strip()]
        if config.verify_finding and config.verify_finding != "all"
        else None
    )
    outcomes = verify_workflow.run_verify(finding_ids=finding_ids)
  except KeyboardInterrupt:
    logger.error("CodeMender verify was cancelled by signal before completion.")
    verify_workflow.cancel()
    return 1
  finally:
    verify_workflow.export_artifacts(workspace_dir.resolve())

  if any(not o.ok for o in outcomes):
    return 1
  return 0
