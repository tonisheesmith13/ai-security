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
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0002
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0004
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0005
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0008
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0013

"""CLI entrypoint and composition root for `cm-ado`."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import contextlib
import dataclasses
import logging
import os
from pathlib import Path
import sys
from typing import Self

os.environ["NO_GCE_CHECK"] = "true"

from codemender import log_format  # noqa: E402
from launcher import base as launcher_base  # noqa: E402
from launcher import cache as launcher_cache  # noqa: E402
from repohost import models  # noqa: E402
from repohost import workflow  # noqa: E402
from repohost.ado import ado_workflow  # noqa: E402
from repohost.ado import checkout as ado_checkout  # noqa: E402
from repohost.ado import repo_host as ado_repo_host  # noqa: E402
from repohost.ado import runner  # noqa: E402

logger = logging.getLogger("repohost.ado")


@dataclasses.dataclass(frozen=True)
class AdoCliCommand:
  """Parsed CLI subcommand and options for `cm-ado`."""

  subcommand: str
  findings: str | None = None

  @classmethod
  def from_cli(cls, args: Sequence[str] | None = None) -> Self:
    """Parses CLI flags and validates `--findings` when explicitly passed."""
    parsed = cls._build_parser().parse_args(args)
    raw_findings: str | None = getattr(parsed, "findings", None)
    findings = (
        runner.validate_verify_finding(raw_findings, field_name="--findings")
        if raw_findings is not None
        else None
    )
    return cls(subcommand=str(parsed.subcommand), findings=findings)

  @staticmethod
  def _build_parser() -> argparse.ArgumentParser:
    """Constructs the `cm-ado` CLI parser (`find` and `verify`)."""
    parser = argparse.ArgumentParser(
        prog="cm-ado",
        description="CodeMender Azure DevOps Cloud Run orchestrator.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    subparsers.add_parser(
        "find", help="Scan pull request diff and stage SARIF/fixes."
    )
    verify_parser = subparsers.add_parser(
        "verify", help="Verify findings from the latest pull request scan."
    )
    verify_parser.add_argument(
        "--findings",
        default=None,
        metavar="SELECTOR",
        help="Finding selector ('all' or comma-separated finding IDs).",
    )
    return parser


def _load_config(
    cli_command: AdoCliCommand,
    env: Mapping[str, str],
) -> runner.AdoRunnerConfig:
  """Loads `AdoRunnerConfig` from `env` and applies CLI flag overrides."""
  config = runner.AdoRunnerConfig.from_env(env)
  if cli_command.findings is not None:
    config = dataclasses.replace(config, verify_finding=cli_command.findings)
  return config


def _open_scan_resources(
    config: runner.AdoRunnerConfig,
    *,
    change_context: models.ChangeContext,
) -> launcher_base.Launcher:
  """Opens the deterministic GCS cache and builds `CloudRunLauncher`."""
  cache_uri = launcher_cache.build_gcs_cache_uri(
      config.gcs_transit_bucket,
      "ado",
      change_context.repo_id,
      change_context.head_sha,
      pr_number=int(change_context.change_id),
  )
  scan_cache = launcher_cache.open_artifact_cache(
      cache_uri,
      project=config.gcp_project_id,
  )
  return workflow.create_cloudrun_launcher(
      project=config.gcp_project_id,
      bucket=config.gcs_transit_bucket,
      job_name=config.cloud_run_job_name,
      region=config.gcp_region,
      cache=scan_cache,
      log_level=config.log_level,
      max_parallel=config.max_workers,
  )


def _prepare_host_and_checkout(
    config: runner.AdoRunnerConfig,
    workspace_dir: Path,
    env: Mapping[str, str],
) -> tuple[ado_repo_host.AdoRepoHost, models.ChangeContext]:
  """Builds `AdoRepoHost`, rejects fork PRs, and detaches HEAD at source."""
  host = ado_repo_host.AdoRepoHost(
      token=config.effective_ado_token,
      uses_pat=config.uses_pat_auth,
      env=env,
      workspace_dir=workspace_dir,
  )
  change_context = host.get_change_context()
  ado_checkout.prepare_ado_pr_checkout(
      workspace_dir, change_context=change_context
  )
  return host, change_context


def _run_command(
    subcommand: str,
    config: runner.AdoRunnerConfig,
    env: Mapping[str, str],
) -> int:
  """Wires real ADO/Cloud Run collaborators and executes `find` or `verify`."""
  if subcommand == "verify" and not config.effective_ado_token:
    raise runner.AdoConfigError(
        "SYSTEM_ACCESSTOKEN or CODEMENDER_ADO_TOKEN is required for "
        "'cm-ado verify' to read '@codemender verify' threads and post results."
    )

  workspace_dir = runner.resolve_workspace_dir(None, env)
  with (
      workflow.stop_on_signal(),
      runner.setup_wif_credentials(
          config, workspace_dir=workspace_dir, env=env
      ),
  ):
    host, change_context = _prepare_host_and_checkout(
        config, workspace_dir, env
    )
    launcher = _open_scan_resources(config, change_context=change_context)
    if subcommand == "find":
      return ado_workflow.run_find(
          config, host=host, launcher=launcher, workspace_dir=workspace_dir
      )
    return ado_workflow.run_verify(
        config, host=host, launcher=launcher, workspace_dir=workspace_dir
    )


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
  """Runs `cm-ado` and maps all failures to exit code `1` on `stderr`."""
  with (
      contextlib.redirect_stdout(sys.stderr),
      log_format.scoped_stderr_logging(log_format.DEFAULT_LOG_LEVEL),
  ):
    active_env: Mapping[str, str] = os.environ if env is None else env
    try:
      cli_command = AdoCliCommand.from_cli(argv)
      config = _load_config(cli_command, active_env)
      log_format.apply_log_level(config.log_level)
      if cli_command.subcommand in ("find", "verify"):
        return _run_command(cli_command.subcommand, config, active_env)
      raise runner.AdoConfigError(f"Unknown command: {cli_command.subcommand}")
    except SystemExit as exc:
      return int(exc.code) if isinstance(exc.code, int) else 1
    except Exception as exc:  # noqa: BLE001
      logger.error("%s", exc)
      return 1


if __name__ == "__main__":
  sys.exit(main())
