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

# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0007
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0009

"""Unit tests for `repohost.ado.repo_host`."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import requests

from repohost.ado.repo_host import AdoRepoHost
from repohost.formatting import STICKY_SUMMARY_MARKER
from repohost.models import SecurityGate, SecurityGateState, SuggestedEdit


def _fake_response(status: int, payload: object) -> requests.Response:
  resp = requests.Response()
  resp.status_code = status
  resp._content = json.dumps(payload).encode("utf-8")
  resp.headers["Content-Type"] = "application/json"
  return resp


def _ado_env() -> dict[str, str]:
  return {
      "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI": "https://dev.azure.com/my-org",
      "SYSTEM_TEAMPROJECT": "my-proj",
      "BUILD_REPOSITORY_ID": "11111111-1111-1111-1111-111111111111",
      "SYSTEM_PULLREQUEST_PULLREQUESTID": "42",
      "SYSTEM_PULLREQUEST_SOURCECOMMITID": "b" * 40,
      "SYSTEM_PULLREQUEST_TARGETCOMMITID": "a" * 40,
      "SYSTEM_PULLREQUEST_SOURCEBRANCH": "refs/heads/feat",
      "SYSTEM_PULLREQUEST_TARGETBRANCH": "refs/heads/main",
      "SYSTEM_PULLREQUEST_ISFORK": "False",
  }


class AdoRepoHostTest(unittest.TestCase):

  def test_get_change_context_from_env(self) -> None:
    host = AdoRepoHost(token="tok", env=_ado_env())
    ctx = host.get_change_context()
    self.assertEqual(ctx.change_id, "42")
    self.assertEqual(ctx.base_sha, "a" * 40)
    self.assertEqual(ctx.head_sha, "b" * 40)
    self.assertEqual(ctx.base_ref, "main")
    self.assertEqual(ctx.head_ref, "feat")
    self.assertFalse(ctx.is_fork)

  def test_post_suggestion_falls_back_on_400(self) -> None:
    session = mock.Mock(spec=requests.Session)
    session.request.side_effect = [
        _fake_response(400, {"message": "Invalid threadContext"}),
        _fake_response(
            200,
            {
                "id": 99,
                "comments": [{"id": 1, "content": "patch body"}],
            },
        ),
    ]
    host = AdoRepoHost(token="tok", env=_ado_env(), session=session)
    comment = host.post_suggestion(
        SuggestedEdit(
            finding_id="f-1",
            patch="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n",
            file_path="app.py",
            line=10,
        )
    )
    self.assertEqual(comment.comment_id, "99:1")
    self.assertEqual(comment.kind, "patch")
    self.assertEqual(session.request.call_count, 2)
    first_json = session.request.call_args_list[0].kwargs["json"]
    second_json = session.request.call_args_list[1].kwargs["json"]
    self.assertIn("threadContext", first_json)
    self.assertNotIn("threadContext", second_json)

  def test_upsert_summary_ignores_spoofed_thread_and_posts_new(self) -> None:
    session = mock.Mock(spec=requests.Session)
    session.request.side_effect = [
        _fake_response(200, {"authenticatedUser": {"id": "bot-uuid"}}),
        _fake_response(
            200,
            {
                "value": [
                    {
                        "id": 10,
                        "status": "active",
                        "comments": [
                            {
                                "id": 1,
                                "content": f"{STICKY_SUMMARY_MARKER}\nspoof",
                                "author": {"id": "human-uuid", "displayName": "Alice"},
                            }
                        ],
                    }
                ]
            },
        ),
        _fake_response(
            200,
            {
                "id": 11,
                "comments": [{"id": 1, "content": f"{STICKY_SUMMARY_MARKER}\nreal"}],
            },
        ),
    ]
    host = AdoRepoHost(token="tok", env=_ado_env(), session=session)
    comment = host.upsert_summary("Summary @everyone")
    self.assertEqual(comment.comment_id, "11:1")
    post_payload = session.request.call_args_list[2].kwargs["json"]
    self.assertNotIn("@everyone", post_payload["comments"][0]["content"])

  def test_set_security_gate_posts_status(self) -> None:
    session = mock.Mock(spec=requests.Session)
    session.request.return_value = _fake_response(200, {"id": 1})
    host = AdoRepoHost(token="tok", uses_pat=True, env=_ado_env(), session=session)
    host.set_security_gate(
        SecurityGate(
            state=SecurityGateState.FAILURE,
            description="1 finding detected",
        )
    )
    call = session.request.call_args
    self.assertEqual(call.args[0], "POST")
    self.assertTrue(call.kwargs["headers"]["Authorization"].startswith("Basic "))
    self.assertEqual(call.kwargs["json"]["state"], "failed")
    self.assertEqual(
        call.kwargs["json"]["context"],
        {"name": "Security Gate", "genre": "CodeMender"},
    )

  def test_emit_ci_outputs_writes_json(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      ws = Path(tmp)
      host = AdoRepoHost(token="tok", env=_ado_env(), workspace_dir=ws)
      host.emit_ci_outputs({"finding_count": "2"})
      out_file = ws / ".codemender-cache" / "ci-outputs.json"
      self.assertEqual(
          json.loads(out_file.read_text(encoding="utf-8")),
          {"finding_count": "2"},
      )
