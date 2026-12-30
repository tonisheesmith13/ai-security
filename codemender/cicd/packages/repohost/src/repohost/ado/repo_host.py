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
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0007
# Governing: docs/openspec/specs/tech/components/ado/spec.md#req-0009
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0003
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0004
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0005
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0007
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0008
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0009
# Governing: docs/openspec/specs/tech/components/repohost/spec.md#req-0013

"""Azure DevOps repository host implementation for CodeMender."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.parse

import requests

from codemender.vcs.git import (
    is_protected_config_path,
    normalize_repo_relative_path,
)
from launcher.cache import safe_git_run
from repohost.base import RepoHost
from repohost.formatting import (
    FINDING_TAG_RE,
    STICKY_SUMMARY_MARKER,
    finding_tag,
    format_patch_comment,
    sanitize_markdown_commands_and_mentions,
    truncate_markdown_comment,
    truncate_status_description,
)
from repohost.models import (
    ChangeContext,
    Comment,
    InvalidOutputError,
    OUTPUT_KEY_PATTERN,
    RepoHostAuthError,
    RepoHostError,
    SecurityGate,
    SecurityGateState,
    SuggestedEdit,
)
from repohost.rest import (
    check_response,
    parse_json,
    parse_utc_timestamp,
    scrub,
)

logger = logging.getLogger(__name__)

ADO_API_VERSION = "7.1"
DEFAULT_CI_OUTPUT_PATH = ".codemender-cache/ci-outputs.json"
MAX_ADO_COMMENT_CHARACTERS = 150_000
_ADO_TRUNCATION_NOTICE = (
    "\n\n---\n"
    "*⚠️ This comment was truncated because it exceeded Azure DevOps' "
    "character limit. See the pipeline artifacts for the full output.*"
)

_SECURITY_GATE_STATE_TO_ADO: Mapping[SecurityGateState, str] = {
    SecurityGateState.PENDING: "pending",
    SecurityGateState.SUCCESS: "succeeded",
    SecurityGateState.FAILURE: "failed",
    SecurityGateState.ERROR: "error",
}

_THREAD_CLOSED_STATUSES = frozenset(
    {"fixed", "closed", "byDesign", "wontFix"}
)
_PR_ID_RE = re.compile(r"^[1-9][0-9]*\Z")


def _strip_ref_prefix(ref: str) -> str:
  """Strips `refs/heads/` from a Git ref name when present."""
  return ref.removeprefix("refs/heads/")


class AdoRepoHost(RepoHost):
  """Azure DevOps Git REST API adapter implementing `RepoHost`."""

  def __init__(
      self,
      *,
      token: str = "",
      uses_pat: bool = False,
      env: Mapping[str, str] | None = None,
      session: requests.Session | None = None,
      workspace_dir: Path | None = None,
      ci_output_path: Path | str = DEFAULT_CI_OUTPUT_PATH,
  ) -> None:
    self._env = os.environ if env is None else env
    self._token = token.strip()
    self._uses_pat = uses_pat
    self._session = session or requests.Session()
    self._workspace_dir = workspace_dir or Path.cwd()
    self._ci_output_path = Path(ci_output_path)

    self._collection_uri = (
        self._env.get("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", "")
        .strip()
        .rstrip("/")
    )
    self._project = self._env.get("SYSTEM_TEAMPROJECT", "").strip()
    self._repo_id = (
        self._env.get("BUILD_REPOSITORY_ID", "").strip()
        or self._env.get("BUILD_REPOSITORY_NAME", "").strip()
    )
    self._pr_id = self._env.get("SYSTEM_PULLREQUEST_PULLREQUESTID", "").strip()

    self._cached_user_id: str | None = None
    self._cached_context: ChangeContext | None = None

  def _auth_headers(self) -> dict[str, str]:
    """Builds Authorization and JSON headers for ADO REST calls."""
    if not self._token:
      raise RepoHostAuthError(
          "An Azure DevOps token (SYSTEM_ACCESSTOKEN or CODEMENDER_ADO_TOKEN) "
          "is required for this operation."
      )
    if self._uses_pat:
      encoded = base64.b64encode(f":{self._token}".encode("utf-8")).decode(
          "ascii"
      )
      auth_value = f"Basic {encoded}"
    else:
      auth_value = f"Bearer {self._token}"
    return {
        "Authorization": auth_value,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

  def _repo_api_base(self) -> str:
    """Returns `<collection>/<project>/_apis/git/repositories/<repo_id>`."""
    if not (self._collection_uri and self._project and self._repo_id):
      raise RepoHostError(
          "Missing Azure Pipelines repository context "
          "(SYSTEM_TEAMFOUNDATIONCOLLECTIONURI, SYSTEM_TEAMPROJECT, "
          "BUILD_REPOSITORY_ID)."
      )
    proj = urllib.parse.quote(self._project, safe="")
    repo = urllib.parse.quote(self._repo_id, safe="")
    return f"{self._collection_uri}/{proj}/_apis/git/repositories/{repo}"

  def _request(
      self,
      method: str,
      url: str,
      *,
      context: str,
      json_body: Mapping[str, Any] | None = None,
      allow_statuses: Sequence[int] = (),
  ) -> requests.Response:
    """Executes an ADO REST request with token scrubbing and error mapping."""
    sep = "&" if "?" in url else "?"
    full_url = (
        url
        if "api-version=" in url
        else f"{url}{sep}api-version={ADO_API_VERSION}"
    )
    try:
      resp = self._session.request(
          method,
          full_url,
          headers=self._auth_headers(),
          json=json_body,
          timeout=30,
          allow_redirects=False,
      )
    except requests.RequestException as exc:
      raise RepoHostError(
          scrub(
              f"Azure DevOps API request failed for {context}: {exc}",
              (self._token,),
          )
      ) from exc

    if resp.status_code in allow_statuses:
      return resp
    check_response(
        resp,
        context,
        tokens=(self._token,),
        host_name="Azure DevOps",
    )
    return resp

  def _get_authenticated_user_id(self) -> str:
    """Resolves the active token's ADO identity ID for authorship checks."""
    if self._cached_user_id is not None:
      return self._cached_user_id
    if not self._collection_uri:
      raise RepoHostError("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI is required.")
    url = f"{self._collection_uri}/_apis/connectionData"
    resp = self._request("GET", url, context="GET connectionData")
    data = parse_json(resp, "GET connectionData", "Azure DevOps")
    user = data.get("authenticatedUser") if isinstance(data, Mapping) else None
    user_id = str(user.get("id") or "").strip() if isinstance(user, Mapping) else ""
    if not user_id:
      raise RepoHostError(
          "Azure DevOps connectionData response did not include "
          "authenticatedUser.id."
      )
    self._cached_user_id = user_id
    return user_id

  def _resolve_local_commit(self, ref: str) -> str:
    """Resolves a branch/ref to a local commit SHA via `safe_git_run`."""
    candidates = [ref]
    if not ref.startswith("refs/"):
      candidates.extend([f"origin/{ref}", f"refs/remotes/origin/{ref}"])
    for candidate in candidates:
      proc = safe_git_run(
          ["rev-parse", "--verify", f"{candidate}^{{commit}}"],
          cwd=self._workspace_dir,
      )
      if proc.returncode == 0:
        return proc.stdout.decode("utf-8", errors="replace").strip()
    return ""

  def get_change_context(self) -> ChangeContext:
    """Discovers PR repo, ID, base/head SHAs, refs, and fork status."""
    if self._cached_context is not None:
      return self._cached_context

    if not _PR_ID_RE.match(self._pr_id):
      raise RepoHostError(
          "SYSTEM_PULLREQUEST_PULLREQUESTID must be a positive integer PR ID."
      )

    is_fork_raw = self._env.get("SYSTEM_PULLREQUEST_ISFORK", "False").strip()
    is_fork = is_fork_raw.lower() == "true"

    source_ref = _strip_ref_prefix(
        self._env.get("SYSTEM_PULLREQUEST_SOURCEBRANCH", "").strip()
    )
    target_ref = _strip_ref_prefix(
        self._env.get("SYSTEM_PULLREQUEST_TARGETBRANCH", "").strip()
    )
    head_sha = (
        self._env.get("SYSTEM_PULLREQUEST_SOURCECOMMITID", "").strip()
        or self._env.get("BUILD_SOURCEVERSION", "").strip()
    )
    base_sha = self._env.get("SYSTEM_PULLREQUEST_TARGETCOMMITID", "").strip()

    if self._token and (not base_sha or not head_sha):
      url = f"{self._repo_api_base()}/pullRequests/{self._pr_id}"
      resp = self._request("GET", url, context=f"GET PR {self._pr_id}")
      pr = parse_json(resp, f"GET PR {self._pr_id}", "Azure DevOps")
      if isinstance(pr, Mapping):
        if not head_sha:
          src = pr.get("lastMergeSourceCommit")
          if isinstance(src, Mapping):
            head_sha = str(src.get("commitId") or "").strip()
        if not base_sha:
          tgt = pr.get("lastMergeTargetCommit")
          if isinstance(tgt, Mapping):
            base_sha = str(tgt.get("commitId") or "").strip()
        if not source_ref:
          source_ref = _strip_ref_prefix(str(pr.get("sourceRefName") or ""))
        if not target_ref:
          target_ref = _strip_ref_prefix(str(pr.get("targetRefName") or ""))
        fork_src = pr.get("forkSource")
        if fork_src is not None:
          is_fork = True

    if not base_sha and target_ref:
      base_sha = self._resolve_local_commit(target_ref)

    if not (self._repo_id and head_sha and base_sha):
      raise RepoHostError(
          "Could not resolve complete ADO PR context (repo_id, head_sha, "
          "base_sha)."
      )

    ctx = ChangeContext(
        repo_id=self._repo_id,
        change_id=self._pr_id,
        base_sha=base_sha,
        head_sha=head_sha,
        base_ref=target_ref,
        head_ref=source_ref,
        is_fork=is_fork,
    )
    self._cached_context = ctx
    return ctx

  def list_existing_comments(self) -> Sequence[Comment]:
    """Lists existing CodeMender PR thread comments with authorship flags."""
    if not self._token:
      return []
    bot_user_id = self._get_authenticated_user_id()
    url = f"{self._repo_api_base()}/pullRequests/{self._pr_id}/threads"
    resp = self._request("GET", url, context=f"GET PR {self._pr_id} threads")
    payload = parse_json(resp, "GET PR threads", "Azure DevOps")
    threads = payload.get("value", []) if isinstance(payload, Mapping) else []

    comments: list[Comment] = []
    for thread in threads:
      if not isinstance(thread, Mapping) or thread.get("isDeleted"):
        continue
      thread_id = thread.get("id")
      thread_status = str(thread.get("status") or "")
      outdated = thread_status in _THREAD_CLOSED_STATUSES
      raw_comments = thread.get("comments") or []
      for item in raw_comments:
        if not isinstance(item, Mapping) or item.get("isDeleted"):
          continue
        cid = item.get("id")
        body = str(item.get("content") or "")
        author_obj = item.get("author")
        author_id = (
            str(author_obj.get("id") or "").strip()
            if isinstance(author_obj, Mapping)
            else ""
        )
        author_name = (
            str(author_obj.get("displayName") or "").strip()
            if isinstance(author_obj, Mapping)
            else None
        )
        is_bot = bool(author_id and author_id == bot_user_id)
        match = FINDING_TAG_RE.search(body)
        finding_id = match.group(1) if match else None
        kind = "summary" if STICKY_SUMMARY_MARKER in body else "suggestion"
        links = item.get("_links")
        web_url = ""
        if isinstance(links, Mapping):
          self_link = links.get("self")
          if isinstance(self_link, Mapping):
            web_url = str(self_link.get("href") or "")
        comments.append(
            Comment(
                comment_id=f"{thread_id}:{cid}",
                url=web_url,
                finding_id=finding_id,
                outdated=outdated,
                kind=kind,
                body=body,
                author=author_name,
                is_bot_comment=is_bot,
                created_at=parse_utc_timestamp(item.get("publishedDate")),
                updated_at=parse_utc_timestamp(item.get("lastUpdatedDate")),
            )
        )
    return comments

  def _format_body(self, raw_body: str) -> str:
    """Neutralizes `@` mentions outside fences and truncates to ADO limits."""
    sanitized = sanitize_markdown_commands_and_mentions(raw_body)
    return truncate_markdown_comment(
        sanitized,
        max_chars=MAX_ADO_COMMENT_CHARACTERS,
        truncation_notice=_ADO_TRUNCATION_NOTICE,
    )

  def _post_thread(
      self,
      body: str,
      *,
      thread_context: Mapping[str, Any] | None = None,
      allow_4xx: bool = False,
  ) -> requests.Response:
    """Posts a new PR thread, optionally with `threadContext`."""
    url = f"{self._repo_api_base()}/pullRequests/{self._pr_id}/threads"
    payload: dict[str, Any] = {
        "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
        "status": 1,  # active
    }
    if thread_context is not None:
      payload["threadContext"] = dict(thread_context)
    return self._request(
        "POST",
        url,
        context=f"POST PR {self._pr_id} thread",
        json_body=payload,
        allow_statuses=(400, 422) if allow_4xx else (),
    )

  def _parse_created_thread(
      self, resp: requests.Response, *, finding_id: str | None, kind: str
  ) -> Comment:
    """Parses an ADO thread creation response into a `Comment`."""
    data = parse_json(resp, "POST PR thread", "Azure DevOps")
    thread_id = data.get("id") if isinstance(data, Mapping) else None
    raw_comments = (
        data.get("comments", []) if isinstance(data, Mapping) else []
    )
    first = raw_comments[0] if raw_comments and isinstance(raw_comments[0], Mapping) else {}
    cid = first.get("id", 1)
    body = str(first.get("content") or "")
    return Comment(
        comment_id=f"{thread_id}:{cid}",
        url="",
        finding_id=finding_id,
        kind=kind,
        body=body,
        is_bot_comment=True,
        created_at=parse_utc_timestamp(first.get("publishedDate")),
    )

  def post_suggestion(self, suggestion: SuggestedEdit) -> Comment:
    """Posts an inline `threadContext` suggestion or PR-level fallback."""
    if not self._token:
      raise RepoHostAuthError(
          "An Azure DevOps token is required to post PR suggestions."
      )
    body = self._format_body(
        f"{finding_tag(suggestion.finding_id)}\n"
        f"{format_patch_comment(suggestion)}"
    )

    if suggestion.file_path and suggestion.line and suggestion.line >= 1:
      norm_path = normalize_repo_relative_path(suggestion.file_path)
      if norm_path and not is_protected_config_path(norm_path):
        start_line = (
            suggestion.start_line
            if suggestion.start_line and 1 <= suggestion.start_line <= suggestion.line
            else suggestion.line
        )
        thread_ctx = {
            "filePath": f"/{norm_path}",
            "rightFileStart": {"line": start_line, "offset": 1},
            "rightFileEnd": {"line": suggestion.line, "offset": 1},
        }
        resp = self._post_thread(body, thread_context=thread_ctx, allow_4xx=True)
        if resp.status_code < 400:
          return self._parse_created_thread(
              resp, finding_id=suggestion.finding_id, kind="suggestion"
          )
        logger.info(
            "ADO rejected inline threadContext (%s) for %s; falling back to "
            "PR-level thread.",
            resp.status_code,
            norm_path,
        )

    resp = self._post_thread(body)
    return self._parse_created_thread(
        resp, finding_id=suggestion.finding_id, kind="patch"
    )

  def reply_to_comment(self, comment_id: str, body: str) -> Comment:
    """Replies to an existing PR thread."""
    thread_id = comment_id.split(":", 1)[0].strip()
    if not thread_id:
      raise RepoHostError(f"Invalid ADO comment_id {comment_id!r}.")
    url = (
        f"{self._repo_api_base()}/pullRequests/{self._pr_id}/threads/"
        f"{thread_id}/comments"
    )
    formatted = self._format_body(body)
    resp = self._request(
        "POST",
        url,
        context=f"POST PR {self._pr_id} thread {thread_id} reply",
        json_body={"content": formatted, "commentType": 1},
    )
    data = parse_json(resp, "POST PR thread reply", "Azure DevOps")
    cid = data.get("id", 1) if isinstance(data, Mapping) else 1
    return Comment(
        comment_id=f"{thread_id}:{cid}",
        url="",
        kind="reply",
        body=formatted,
        is_bot_comment=True,
        created_at=parse_utc_timestamp(
            data.get("publishedDate") if isinstance(data, Mapping) else None
        ),
    )

  def upsert_summary(self, body: str) -> Comment:
    """Creates or updates the bot-authored sticky summary PR thread."""
    if not self._token:
      raise RepoHostAuthError(
          "An Azure DevOps token is required to upsert the PR summary."
      )
    full_body = body if STICKY_SUMMARY_MARKER in body else f"{STICKY_SUMMARY_MARKER}\n{body}"
    formatted = self._format_body(full_body)

    existing = [
        c
        for c in self.list_existing_comments()
        if c.is_bot_comment and STICKY_SUMMARY_MARKER in c.body
    ]
    if existing:
      target = existing[-1]
      thread_id, cid = target.comment_id.split(":", 1)
      url = (
          f"{self._repo_api_base()}/pullRequests/{self._pr_id}/threads/"
          f"{thread_id}/comments/{cid}"
      )
      resp = self._request(
          "PATCH",
          url,
          context=f"PATCH PR {self._pr_id} summary thread {thread_id}",
          json_body={"content": formatted},
      )
      data = parse_json(resp, "PATCH PR summary", "Azure DevOps")
      return Comment(
          comment_id=target.comment_id,
          url=target.url,
          kind="summary",
          body=formatted,
          is_bot_comment=True,
          updated_at=parse_utc_timestamp(
              data.get("lastUpdatedDate") if isinstance(data, Mapping) else None
          ),
      )

    resp = self._post_thread(formatted)
    return self._parse_created_thread(resp, finding_id=None, kind="summary")

  def set_security_gate(self, gate: SecurityGate) -> None:
    """Publishes `CodeMender / Security Gate` via ADO PR Statuses API."""
    if not self._token:
      logger.info(
          "Skipping ADO PR status update because no ADO token is configured."
      )
      return
    ado_state = _SECURITY_GATE_STATE_TO_ADO[gate.state]
    url = f"{self._repo_api_base()}/pullRequests/{self._pr_id}/statuses"
    payload: dict[str, Any] = {
        "state": ado_state,
        "description": truncate_status_description(
            gate.description or gate.context
        ),
        "context": {"name": "Security Gate", "genre": "CodeMender"},
    }
    if gate.target_url:
      payload["targetUrl"] = gate.target_url
    self._request(
        "POST",
        url,
        context=f"POST PR {self._pr_id} status",
        json_body=payload,
    )

  def emit_ci_outputs(self, outputs: Mapping[str, str]) -> None:
    """Writes `.codemender-cache/ci-outputs.json` and Azure Pipelines vars."""
    validated: dict[str, str] = {}
    for key, value in outputs.items():
      if not OUTPUT_KEY_PATTERN.match(key):
        raise InvalidOutputError(f"Invalid CI output key: {key!r}")
      if "\n" in value or "\r" in value or "\x00" in value:
        raise InvalidOutputError(
            f"CI output value for {key!r} must be single-line."
        )
      validated[key] = value

    out_path = (
        self._ci_output_path
        if self._ci_output_path.is_absolute()
        else self._workspace_dir / self._ci_output_path
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(validated, indent=2, sort_keys=True), encoding="utf-8"
    )
    for key, value in validated.items():
      print(
          f"##vso[task.setvariable variable={key};isOutput=true]{value}",
          file=sys.stderr,
      )

  def add_reaction(self, comment_id: str, reaction: str) -> None:
    """No-op: Azure DevOps PR thread comments do not support reactions."""
    del comment_id, reaction
