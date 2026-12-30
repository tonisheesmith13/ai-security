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

# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0006
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0001
# Governing: docs/openspec/specs/tech/systems/security-and-trust-zones/spec.md#req-0003
# ADR: ADR-0003
# ADR: ADR-0005

"""Azure DevOps pull request source-branch checkout and ancestry checks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import re

from launcher.cache import safe_git_run
from repohost.models import ChangeContext, RepoHostError

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}\Z")


@dataclass(frozen=True)
class CheckoutOutcome:
  """Verified local commit SHAs and checkout state for an ADO PR scan."""

  head_sha: str
  base_sha: str
  switched_head: bool


def prepare_ado_pr_checkout(
    repo_dir: Path | str,
    *,
    change_context: ChangeContext,
) -> CheckoutOutcome:
  """Verifies PR ancestry and detaches HEAD at the PR source commit."""
  if change_context.is_fork is not False:
    pr_ref = (
        f"!{change_context.change_id}"
        if change_context.change_id
        else "this pull request"
    )
    raise RepoHostError(
        f"Refusing to check out pull request {pr_ref}: fork pull requests are "
        "not supported."
    )
  repo_path = _validate_repo_git_dir(repo_dir)
  head = _resolve_pr_commit(repo_path, change_context.head_sha, "head_sha")
  base = _resolve_pr_commit(repo_path, change_context.base_sha, "base_sha")
  _verify_merge_base_ancestry(repo_path, base, head)
  switched = _detach_head_if_needed(repo_path, head)
  return CheckoutOutcome(head_sha=head, base_sha=base, switched_head=switched)


def _validate_repo_git_dir(repo_dir: Path | str) -> Path:
  """Validates `repo_dir` and `.git` symlink/metadata boundaries."""
  if not isinstance(repo_dir, (Path, str)):
    raise RepoHostError(
        f"Invalid repository path {repo_dir!r}: expected a path or string."
    )
  raw_str = str(repo_dir)
  if not raw_str.strip() or "\x00" in raw_str:
    raise RepoHostError(
        "Repository path is empty or contains NUL bytes; check "
        "BUILD_SOURCESDIRECTORY."
    )
  raw_path = Path(repo_dir)
  if raw_path.is_symlink():
    raise RepoHostError(
        f"Refusing to use symlinked repository directory {raw_path}."
    )
  try:
    repo_path = raw_path.resolve()
  except (OSError, RuntimeError) as err:
    raise RepoHostError(
        f"Failed to resolve repository path {raw_path}: {err}"
    ) from err
  if not repo_path.is_dir():
    raise RepoHostError(f"Repository directory does not exist: {repo_path}.")

  git_dir = repo_path / ".git"
  if git_dir.is_symlink():
    raise RepoHostError(
        f"Refusing to use repository at {repo_path} because .git is a symlink."
    )
  if git_dir.is_file():
    raise RepoHostError(
        f"Git worktree checkouts (.git file at {git_dir}) are not supported."
    )
  if not git_dir.is_dir():
    raise RepoHostError(
        f"No .git directory found in {repo_path}. Ensure checkout: self ran."
    )
  for name in ("config", "config.worktree", "shallow"):
    if (git_dir / name).is_symlink():
      raise RepoHostError(
          f"Refusing to use repository because .git/{name} is a symlink."
      )
  if (git_dir / "config.worktree").exists():
    raise RepoHostError(
        "Refusing to use repository because .git/config.worktree is present."
    )
  if (git_dir / "shallow").exists():
    raise RepoHostError(
        "Shallow clones are not supported; configure 'fetchDepth: 0' in your "
        "Azure Pipelines checkout step."
    )
  return repo_path


def _run_git(repo_path: Path, args: Sequence[str]) -> tuple[int, str, str]:
  """Runs `safe_git_run` and translates OS launch errors to `RepoHostError`."""
  try:
    proc = safe_git_run(args, cwd=repo_path)
  except OSError as err:
    subcmd = f"git {args[0]}" if args else "git"
    raise RepoHostError(
        f"Failed to run local '{subcmd}' in {repo_path}: {err}"
    ) from err
  return (
      proc.returncode,
      proc.stdout.decode("utf-8", errors="replace"),
      proc.stderr.decode("utf-8", errors="replace"),
  )


def _resolve_pr_commit(repo_path: Path, raw_sha: str, field_name: str) -> str:
  """Verifies that `raw_sha` is a valid hex SHA present in `repo_path`."""
  candidate = (raw_sha or "").strip()
  if not _SHA_RE.match(candidate):
    raise RepoHostError(
        f"Invalid {field_name} {candidate!r}: expected a 7-64 hex commit SHA."
    )
  rc, out, _ = _run_git(repo_path, ["rev-parse", "--verify", f"{candidate}^{{commit}}"])
  if rc != 0:
    raise RepoHostError(
        f"Commit {candidate} ({field_name}) is missing from the local clone; "
        "ensure 'fetchDepth: 0' is configured."
    )
  return out.strip()


def _verify_merge_base_ancestry(repo_path: Path, base: str, head: str) -> None:
  """Ensures `base` and `head` share a common ancestor in local history."""
  rc, _, _ = _run_git(repo_path, ["merge-base", base, head])
  if rc != 0:
    raise RepoHostError(
        f"Could not find a common ancestor between base {base} and head "
        f"{head}; ensure 'fetchDepth: 0' is configured."
    )


def _detach_head_if_needed(repo_path: Path, head: str) -> bool:
  """Detaches HEAD at `head` with hooks disabled if not already at `head`."""
  rc, out, _ = _run_git(repo_path, ["rev-parse", "HEAD"])
  if rc == 0 and out.strip().lower() == head.lower():
    return False
  rc, _, err = _run_git(
      repo_path,
      ["-c", "core.hooksPath=/dev/null", "checkout", "--detach", "--force", head],
  )
  if rc != 0:
    raise RepoHostError(
        f"Failed to detach HEAD at PR source commit {head}: {err.strip()}"
    )
  return True
