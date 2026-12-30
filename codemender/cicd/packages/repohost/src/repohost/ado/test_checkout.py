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

"""Unit tests for `repohost.ado.checkout`."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from repohost.ado import checkout
from repohost.models import ChangeContext, RepoHostError


def _git(repo: Path, *args: str) -> str:
  proc = subprocess.run(
      ["git", *args],
      cwd=repo,
      check=True,
      capture_output=True,
      text=True,
  )
  return proc.stdout.strip()


class AdoCheckoutTest(unittest.TestCase):

  def test_rejects_fork_pr(self) -> None:
    ctx = ChangeContext(
        repo_id="repo-1",
        change_id="42",
        base_sha="a" * 40,
        head_sha="b" * 40,
        base_ref="main",
        head_ref="feat",
        is_fork=True,
    )
    with self.assertRaises(RepoHostError) as err:
      checkout.prepare_ado_pr_checkout(Path("/tmp"), change_context=ctx)
    self.assertIn("fork", str(err.exception).lower())

  def test_detaches_head_from_synthetic_merge_commit(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      repo = Path(tmp) / "repo"
      repo.mkdir()
      _git(repo, "init", "-b", "main")
      _git(repo, "config", "user.email", "test@example.com")
      _git(repo, "config", "user.name", "Test")
      (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
      _git(repo, "add", "app.py")
      _git(repo, "commit", "-m", "base")
      base_sha = _git(repo, "rev-parse", "HEAD")

      _git(repo, "checkout", "-b", "feature")
      (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
      _git(repo, "add", "app.py")
      _git(repo, "commit", "-m", "feature")
      head_sha = _git(repo, "rev-parse", "HEAD")

      # Simulate Azure Pipelines checking out a different/merge commit.
      _git(repo, "checkout", "--detach", base_sha)

      ctx = ChangeContext(
          repo_id="repo-1",
          change_id="7",
          base_sha=base_sha,
          head_sha=head_sha,
          base_ref="main",
          head_ref="feature",
          is_fork=False,
      )
      outcome = checkout.prepare_ado_pr_checkout(repo, change_context=ctx)
      self.assertTrue(outcome.switched_head)
      self.assertEqual(outcome.head_sha, head_sha)
      self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_sha)

  def test_rejects_shallow_clone(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      repo = Path(tmp) / "repo"
      (repo / ".git").mkdir(parents=True)
      (repo / ".git" / "shallow").write_text("a" * 40 + "\n", encoding="utf-8")
      ctx = ChangeContext(
          repo_id="repo-1",
          change_id="7",
          base_sha="a" * 40,
          head_sha="b" * 40,
          base_ref="main",
          head_ref="feature",
          is_fork=False,
      )
      with self.assertRaises(RepoHostError) as err:
        checkout.prepare_ado_pr_checkout(repo, change_context=ctx)
      self.assertIn("fetchDepth: 0", str(err.exception))
