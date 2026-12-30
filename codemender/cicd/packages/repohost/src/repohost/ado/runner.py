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
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0008
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0013

"""Azure Pipelines startup validation and Google Cloud WIF credential setup."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
import dataclasses
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Self

from codemender import log_format
from launcher import validators
from launcher.cache.errors import InvalidCacheKeyError
from launcher.cache.gcs import parse_gcs_uri
import requests

from repohost import formatting
from repohost.models import RepoHostError
from repohost.rest import scrub

logger = logging.getLogger(__name__)

DEFAULT_LOG_LEVEL = log_format.DEFAULT_LOG_LEVEL
DEFAULT_FAIL_ON_FINDINGS = True
DEFAULT_FIX_ENABLED = True
DEFAULT_MAX_WORKERS = 4
DEFAULT_VERIFY_FINDING = ""

_WIF_MANAGED_ENV_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "CLOUDSDK_CORE_PROJECT",
    "TMPDIR",
)
_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})

_GCP_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]\Z")
_GCP_WIF_PROVIDER_RE = re.compile(
    r"^projects/[1-9][0-9]*/locations/global/workloadIdentityPools/"
    r"[a-z0-9][a-z0-9_-]{0,61}[a-z0-9]/providers/"
    r"[a-z0-9][a-z0-9_-]{0,61}[a-z0-9]\Z"
)
_GCP_SERVICE_ACCOUNT_RE = re.compile(
    r"^[a-z][a-z0-9-]{1,28}[a-z0-9]@"
    r"[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com\Z"
)
_CLOUD_RUN_JOB_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_GCP_REGION_RE = re.compile(r"^[a-z]+(?:-[a-z]+)+[0-9]+\Z")
_INT_RE = re.compile(r"^[+-]?[0-9]+\Z")


class AdoConfigError(RepoHostError):
  """Raised when `cm-ado` configuration, CLI flags, or WIF setup fails."""


def _check_pattern(
    raw: str | None,
    name: str,
    pattern: re.Pattern[str],
    expected: str,
    errors: list[str],
) -> str:
  """Checks that `raw` is non-empty and matches `pattern`."""
  if raw is None or validators.non_empty_str_error(raw) is not None:
    errors.append(f"{name} is required; set it to {expected}")
    return ""
  candidate = raw.strip()
  if not pattern.match(candidate):
    errors.append(f"{name} must be {expected}")
    return ""
  return candidate


def _validate_transit_bucket(raw: str | None, errors: list[str]) -> str:
  """Checks that `CODEMENDER_GCS_TRANSIT_BUCKET` is a bare bucket name."""
  name = "CODEMENDER_GCS_TRANSIT_BUCKET"
  if raw is None or validators.non_empty_str_error(raw) is not None:
    errors.append(
        f"{name} is required; set it to the bare GCS bucket name used to "
        "stage Cloud Run scan files (such as 'my-transit-bucket')"
    )
    return ""
  candidate = raw.strip()
  if "/" in candidate or any(ch.isspace() for ch in candidate):
    errors.append(
        f"{name} must be a bare GCS bucket name without 'gs://' or '/' prefixes"
    )
    return ""
  try:
    bucket, prefix = parse_gcs_uri(f"gs://{candidate}")
  except InvalidCacheKeyError:
    errors.append(f"{name} must be a valid bare GCS bucket name")
    return ""
  if bucket != candidate or prefix:
    errors.append(f"{name} must be a bare GCS bucket name without a prefix")
    return ""
  return bucket


def _validate_gcp_region(raw: str | None, errors: list[str]) -> str:
  """Checks `CODEMENDER_GCP_REGION`, explicitly rejecting `'global'`."""
  name = "CODEMENDER_GCP_REGION"
  if raw is None or validators.non_empty_str_error(raw) is not None:
    errors.append(
        f"{name} is required; set it to the Cloud Run region (such as "
        "'us-central1')"
    )
    return ""
  candidate = raw.strip()
  if candidate.lower() == "global":
    errors.append(
        f"{name} cannot be 'global'; set it to the Cloud Run region (such as "
        "'us-central1')"
    )
    return ""
  if not _GCP_REGION_RE.match(candidate):
    errors.append(f"{name} must be a GCP region name (such as 'us-central1')")
    return ""
  return candidate


def _validate_secret_token(
    raw: str, name: str, required: bool, errors: list[str]
) -> str:
  """Validates a secret token without ever echoing its value."""
  if not raw:
    if required:
      errors.append(f"{name} is required")
    return ""
  if "\x00" in raw or any(ch.isspace() for ch in raw):
    errors.append(f"{name} must not contain whitespace or NUL bytes")
    return ""
  return raw


def validate_verify_finding(
    raw: str, *, field_name: str = "CODEMENDER_VERIFY_FINDING"
) -> str:
  """Validates `'all'` or comma-separated `SAFE_FINDING_ID_RE` selectors."""
  if validators.non_empty_str_error(raw) is not None:
    raise AdoConfigError(
        f"{field_name} must be 'all' or comma-separated finding IDs"
    )
  stripped = raw.strip()
  if stripped == "all":
    return "all"
  tokens = [part.strip() for part in stripped.split(",")]
  if any(not tok for tok in tokens) or "all" in tokens:
    raise AdoConfigError(
        f"{field_name} must be either 'all' or comma-separated finding IDs"
    )
  if any(not formatting.SAFE_FINDING_ID_RE.match(tok) for tok in tokens):
    raise AdoConfigError(f"{field_name} contains an invalid finding ID")
  return ",".join(tokens)


def _parse_bool_var(
    env: Mapping[str, str], name: str, default: bool, errors: list[str]
) -> bool:
  """Parses a boolean pipeline variable (`true`/`1`/`yes` or `false`/`0`/`no`)."""
  raw = env.get(name, "true" if default else "false")
  norm = raw.strip().lower() if "\x00" not in raw else ""
  if norm in _TRUE_VALUES:
    return True
  if norm in _FALSE_VALUES:
    return False
  errors.append(f"{name} must be true/1/yes or false/0/no")
  return default


def _parse_optional_vars(
    env: Mapping[str, str], errors: list[str]
) -> tuple[str, bool, bool, int, str]:
  """Parses optional `CODEMENDER_*` settings, filling in defaults when unset."""
  try:
    parsed_level = log_format.parse_log_level(
        env.get("CODEMENDER_LOG_LEVEL"), allow_critical=True
    )
  except ValueError as exc:
    errors.append(f"CODEMENDER_LOG_LEVEL: {exc}")
    log_level = DEFAULT_LOG_LEVEL
  else:
    log_level = "error" if parsed_level == "critical" else parsed_level

  fail_on_findings = _parse_bool_var(
      env, "CODEMENDER_FAIL_ON_FINDINGS", DEFAULT_FAIL_ON_FINDINGS, errors
  )
  fix_enabled = _parse_bool_var(
      env, "CODEMENDER_FIX_ENABLED", DEFAULT_FIX_ENABLED, errors
  )

  raw_workers = env.get("CODEMENDER_MAX_WORKERS", str(DEFAULT_MAX_WORKERS))
  w_str = raw_workers.strip() if "\x00" not in raw_workers else ""
  w_ok = bool(_INT_RE.match(w_str)) and int(w_str, 10) >= 1
  max_workers = int(w_str, 10) if w_ok else DEFAULT_MAX_WORKERS
  if not w_ok:
    errors.append("CODEMENDER_MAX_WORKERS must be an integer >= 1")

  raw_finding = env.get("CODEMENDER_VERIFY_FINDING", DEFAULT_VERIFY_FINDING)
  if "\x00" in raw_finding:
    errors.append("CODEMENDER_VERIFY_FINDING must not contain NUL bytes")
    finding = DEFAULT_VERIFY_FINDING
  elif not raw_finding.strip():
    finding = ""
  else:
    try:
      finding = validate_verify_finding(raw_finding)
    except AdoConfigError as exc:
      errors.append(str(exc))
      finding = DEFAULT_VERIFY_FINDING
  return log_level, fail_on_findings, fix_enabled, max_workers, finding


@dataclasses.dataclass(frozen=True)
class AdoRunnerConfig:
  """Validated environment configuration for `cm-ado`."""

  gcp_project_id: str
  gcp_wif_provider: str
  gcp_service_account: str
  gcs_transit_bucket: str
  cloud_run_job_name: str
  gcp_region: str
  gcp_oidc_token: str = dataclasses.field(default="", repr=False)
  oidc_request_uri: str = ""
  system_access_token: str = dataclasses.field(default="", repr=False)
  ado_token: str = dataclasses.field(default="", repr=False)
  log_level: str = DEFAULT_LOG_LEVEL
  fail_on_findings: bool = DEFAULT_FAIL_ON_FINDINGS
  fix_enabled: bool = DEFAULT_FIX_ENABLED
  max_workers: int = DEFAULT_MAX_WORKERS
  verify_finding: str = DEFAULT_VERIFY_FINDING

  @property
  def effective_ado_token(self) -> str:
    """Returns `CODEMENDER_ADO_TOKEN` if set, else `SYSTEM_ACCESSTOKEN`."""
    return self.ado_token or self.system_access_token

  @property
  def uses_pat_auth(self) -> bool:
    """Returns True when explicit `CODEMENDER_ADO_TOKEN` PAT override is set."""
    return bool(self.ado_token)

  @classmethod
  def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
    """Loads and validates `AdoRunnerConfig` in a single read-only pass."""
    source = os.environ if env is None else env
    errors: list[str] = []

    if source.get("CODEMENDER_BACKEND", "") != "":
      errors.append(
          "CODEMENDER_BACKEND is not supported in Azure DevOps (scans always "
          "run on Cloud Run Jobs; unset CODEMENDER_BACKEND)"
      )
    for key in sorted(source):
      if key.startswith("CODEMENDER_SANDBOX_"):
        errors.append(
            f"{key} cannot be set in Azure DevOps (sandbox settings are fixed "
            "on the Cloud Run Job)"
        )

    gcp_project, wif_provider, service_account, bucket, job_name, region = (
        cls._parse_required_vars(source, errors)
    )
    oidc_token = _validate_secret_token(
        source.get("GCP_OIDC_TOKEN", ""), "GCP_OIDC_TOKEN", False, errors
    )
    oidc_request_uri = source.get("SYSTEM_OIDCREQUESTURI", "").strip()
    if "\x00" in oidc_request_uri:
      errors.append("SYSTEM_OIDCREQUESTURI must not contain NUL bytes")
      oidc_request_uri = ""
    system_access_token = _validate_secret_token(
        source.get("SYSTEM_ACCESSTOKEN", ""),
        "SYSTEM_ACCESSTOKEN",
        False,
        errors,
    )
    ado_token = _validate_secret_token(
        source.get("CODEMENDER_ADO_TOKEN", ""),
        "CODEMENDER_ADO_TOKEN",
        False,
        errors,
    )

    if not oidc_token and not (oidc_request_uri and system_access_token):
      errors.append(
          "GCP_OIDC_TOKEN (or SYSTEM_OIDCREQUESTURI + SYSTEM_ACCESSTOKEN) is "
          "required for keyless Google Cloud WIF authentication"
      )

    log_level, fail_on_findings, fix_enabled, max_workers, verify_finding = (
        _parse_optional_vars(source, errors)
    )
    if errors:
      msg = errors[0] if len(errors) == 1 else "\n  - " + "\n  - ".join(errors)
      raise AdoConfigError(msg)

    return cls(
        gcp_project_id=gcp_project,
        gcp_wif_provider=wif_provider,
        gcp_service_account=service_account,
        gcs_transit_bucket=bucket,
        cloud_run_job_name=job_name,
        gcp_region=region,
        gcp_oidc_token=oidc_token,
        oidc_request_uri=oidc_request_uri,
        system_access_token=system_access_token,
        ado_token=ado_token,
        log_level=log_level,
        fail_on_findings=fail_on_findings,
        fix_enabled=fix_enabled,
        max_workers=max_workers,
        verify_finding=verify_finding,
    )

  @staticmethod
  def _parse_required_vars(
      env: Mapping[str, str], errors: list[str]
  ) -> tuple[str, str, str, str, str, str]:
    """Validates all required Cloud Run and WIF variables."""
    project = _check_pattern(
        env.get("GCP_PROJECT_ID"),
        "GCP_PROJECT_ID",
        _GCP_PROJECT_ID_RE,
        "a GCP project ID such as 'my-gcp-project'",
        errors,
    )
    provider = _check_pattern(
        env.get("GCP_WIF_PROVIDER"),
        "GCP_WIF_PROVIDER",
        _GCP_WIF_PROVIDER_RE,
        (
            "'projects/<project-number>/locations/global/"
            "workloadIdentityPools/<pool>/providers/<provider>'"
        ),
        errors,
    )
    sa_email = _check_pattern(
        env.get("GCP_SERVICE_ACCOUNT"),
        "GCP_SERVICE_ACCOUNT",
        _GCP_SERVICE_ACCOUNT_RE,
        "a service account email ending in '.iam.gserviceaccount.com'",
        errors,
    )
    bucket = _validate_transit_bucket(
        env.get("CODEMENDER_GCS_TRANSIT_BUCKET"), errors
    )
    job = _check_pattern(
        env.get("CODEMENDER_CLOUD_RUN_JOB_NAME"),
        "CODEMENDER_CLOUD_RUN_JOB_NAME",
        _CLOUD_RUN_JOB_RE,
        "a bare Cloud Run Job name such as 'codemender-runner'",
        errors,
    )
    region = _validate_gcp_region(env.get("CODEMENDER_GCP_REGION"), errors)
    return project, provider, sa_email, bucket, job, region


def resolve_workspace_dir(
    workspace_dir: Path | None, env: Mapping[str, str] | None
) -> Path:
  """Returns the resolved repo checkout path (`BUILD_SOURCESDIRECTORY` or `cwd`)."""
  if workspace_dir is not None:
    return workspace_dir.resolve()
  raw = (
      (os.environ if env is None else env)
      .get("BUILD_SOURCESDIRECTORY", "")
      .strip()
  )
  if not raw:
    return Path.cwd().resolve()
  if "\x00" in raw:
    raise AdoConfigError("BUILD_SOURCESDIRECTORY must not contain NUL bytes.")
  return Path(raw).resolve()


def _acquire_oidc_token(config: AdoRunnerConfig) -> str:
  """Returns `GCP_OIDC_TOKEN` or exchanges `SYSTEM_OIDCREQUESTURI` for one."""
  if config.gcp_oidc_token:
    return config.gcp_oidc_token
  if not (config.oidc_request_uri and config.system_access_token):
    raise AdoConfigError(
        "GCP_OIDC_TOKEN or SYSTEM_OIDCREQUESTURI + SYSTEM_ACCESSTOKEN is "
        "required."
    )
  sep = "&" if "?" in config.oidc_request_uri else "?"
  url = f"{config.oidc_request_uri}{sep}api-version=7.1"
  try:
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {config.system_access_token}",
            "Content-Type": "application/json",
        },
        json={},
        timeout=30,
    )
  except requests.RequestException as exc:
    raise AdoConfigError(
        scrub(
            f"Failed to acquire ADO OIDC token: {exc}",
            (config.system_access_token,),
        )
    ) from exc
  if resp.status_code >= 400:
    raise AdoConfigError(
        scrub(
            f"ADO OIDC token endpoint returned HTTP {resp.status_code}: "
            f"{resp.text}",
            (config.system_access_token,),
        )
    )
  try:
    payload = resp.json()
  except ValueError as exc:
    raise AdoConfigError(
        "ADO OIDC token endpoint returned invalid JSON."
    ) from exc
  token = str(payload.get("oidcToken") or "").strip()
  if not token:
    raise AdoConfigError(
        "ADO OIDC token response did not contain 'oidcToken'."
    )
  return token


def _select_temp_parent(
    workspace_resolved: Path, env: Mapping[str, str] | None
) -> Path:
  """Finds a writable temp folder that resolves outside the repo checkout."""
  source = os.environ if env is None else env
  env_candidates = [source.get(key, "") for key in ("TMPDIR", "TEMP", "TMP")]
  cached_tmp = tempfile.tempdir if isinstance(tempfile.tempdir, str) else ""
  for raw in (*env_candidates, cached_tmp, "/tmp", "/var/tmp"):
    if not raw or "\x00" in raw:
      continue
    try:
      resolved = Path(raw).resolve()
      if not resolved.is_dir():
        continue
    except (OSError, RuntimeError):
      continue
    if resolved == workspace_resolved or workspace_resolved in resolved.parents:
      continue
    if os.access(resolved, os.W_OK | os.X_OK):
      return resolved
  raise AdoConfigError(
      "Could not find a writable temporary directory outside "
      f"{workspace_resolved} for WIF credentials."
  )


def _write_secret_file(path: Path, content: str) -> None:
  """Creates a `0600` file atomically without world-readable permissions."""
  fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
  with os.fdopen(fd, "w", encoding="utf-8") as handle:
    handle.write(content)


@contextlib.contextmanager
def setup_wif_credentials(
    config: AdoRunnerConfig,
    *,
    workspace_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Iterator[Path]:
  """Stages short-lived `0600` WIF ADC credentials outside the repo."""
  if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
    logger.info(
        "Ignoring pre-existing GOOGLE_APPLICATION_CREDENTIALS; using in-process "
        "WIF credentials for %s.",
        config.gcp_service_account,
    )

  oidc_token = _acquire_oidc_token(config)
  workspace_resolved = resolve_workspace_dir(workspace_dir, env)
  temp_parent = _select_temp_parent(workspace_resolved, env)
  cred_dir = Path(tempfile.mkdtemp(prefix="cm-ado-wif-", dir=temp_parent))
  os.chmod(cred_dir, 0o700)

  token_path = cred_dir / "oidc-token.txt"
  adc_path = cred_dir / "adc.json"
  adc_payload = {
      "universe_domain": "googleapis.com",
      "type": "external_account",
      "audience": f"//iam.googleapis.com/{config.gcp_wif_provider}",
      "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
      "token_url": "https://sts.googleapis.com/v1/token",
      "service_account_impersonation_url": (
          "https://iamcredentials.googleapis.com/v1/projects/-/"
          f"serviceAccounts/{config.gcp_service_account}:generateAccessToken"
      ),
      "credential_source": {"file": str(token_path), "format": {"type": "text"}},
  }

  previous_env = {key: os.environ.get(key) for key in _WIF_MANAGED_ENV_VARS}
  try:
    _write_secret_file(token_path, oidc_token)
    _write_secret_file(adc_path, json.dumps(adc_payload, indent=2))
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_path)
    os.environ["GOOGLE_CLOUD_PROJECT"] = config.gcp_project_id
    os.environ["CLOUDSDK_CORE_PROJECT"] = config.gcp_project_id
    os.environ["TMPDIR"] = str(temp_parent)
    yield adc_path
  finally:
    for key, prior in previous_env.items():
      if prior is None:
        os.environ.pop(key, None)
      else:
        os.environ[key] = prior
    for secret_file in (token_path, adc_path):
      with contextlib.suppress(OSError):
        secret_file.unlink()
    with contextlib.suppress(OSError):
      cred_dir.rmdir()
