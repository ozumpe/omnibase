"""sis.adapters_real — real-world adapters for the capability ports.

Concrete implementations backed by:
- **Confluence Cloud REST v2** (Document Store)
- **Jira Cloud REST v3** (Work Tracker)
- **GitHub REST v3** (Version Control)
- **AWS / Ray Serve** (Cloud) — thin placeholder; canary records only.
- **EIA's bulk petroleum file** (Sensor, OMNI-33) — captured into an
  append-only trace (:mod:`sis.sensor_trace`); every reading comes through
  :func:`sis.sensor_input.sanitise`, and none is built here.

They satisfy the same protocols as the in-memory adapters in
:mod:`sis.adapters`, so the roles are unchanged — :func:`make_real_adapters`
is selected by :class:`~sis.settings.Settings` when ``SIS_ADAPTERS=real``.

Credentials come from :mod:`sis.settings` (gitignored YAML locally; AWS
Secrets Manager in the cloud) — never hard-coded here.

``requests`` is imported lazily so the default in-memory path needs no extra
deps. The destructive/irreversible guardrails (no commits to main, no PR
merge, no canary promotion without a human) are preserved.

NOTE: these issue live API calls. They have been validated end-to-end against
a live tenant (runbook Level 2, incl. re-runs), but still point them at a
scratch space/project/repo before anything that matters — a cycle creates
real pages, issues, branches, and PRs.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import html
import json
import pathlib
import re
import sys
import tempfile
import time
import urllib.parse
import zipfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from sis import config, promotion, sensor_trace
from sis.adapters import (
    InMemoryTelemetry,
    SimSensor,
    require_loop_pr,
    require_writable_branch,
)
from sis.clock import Clock, WallClock, parse_event_time
from sis.paths import SENSOR_TRACES_DIR
from sis.ports import (
    Branch,
    BranchState,
    DeployRecord,
    Issue,
    IssueStatus,
    IssueType,
    Page,
    PageRefused,
    Proposal,
    PullRequest,
    PullRequestNotFound,
    Reading,
    RequiresHumanApproval,
    SearchHit,
    SearchResult,
    Severity,
    TimeAxis,
    WebPage,
)
from sis.sensor_input import Absent, SeriesRule, SourceRules
from sis.sensor_trace import Fetched
from sis.settings import AtlassianSettings, GitHubSettings, Settings

if TYPE_CHECKING:
    import requests

# Default per-request timeout (seconds), applied to every real-adapter call so a
# wedged tenant API can't hang a whole cycle forever — there is no gauntlet-style
# timeout around adapter I/O (KNOWN_ISSUES.md M6). Override via SIS_HTTP_TIMEOUT.
DEFAULT_HTTP_TIMEOUT = 30.0


def _http_timeout() -> float:
    """The per-request timeout (``adapters.http_timeout_seconds``).

    A bad value fails loudly in :mod:`sis.config` rather than silently reverting
    to "wait forever" — the schema marks the key ``positive``, so zero and
    negative are both rejected at parse time.
    """
    seconds: float = config.get("adapters.http_timeout_seconds")
    return seconds


# Retried by _TimeoutHTTP (OMNI-271): a tenant that is busy (429) or briefly
# down (5xx) answers the same request a moment later, and one such reply used
# to fail the whole cycle.
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_HTTP_ATTEMPTS = 3
_RETRY_AFTER_CAP_S = 30.0


def _retry_after(response: Any, attempt: int) -> float:
    """Seconds to wait before *attempt* + 1: the server's Retry-After, capped, else 2^attempt."""
    header = getattr(response, "headers", {}) or {}
    try:
        asked = float(header.get("Retry-After", ""))
    except (TypeError, ValueError):
        asked = -1.0
    return min(asked, _RETRY_AFTER_CAP_S) if asked >= 0 else float(2 ** attempt)


class _TimeoutHTTP:
    """Wraps a ``requests.Session``: a default ``timeout`` on every call, and retries.

    ``requests`` defaults to *no* timeout, so any missed call site would block a
    cycle indefinitely on a hung tenant API. Routing the adapters through this
    wrapper makes the timeout the default for every request while still letting a
    caller pass an explicit ``timeout=`` (it wins). Only the verbs the adapters
    use are exposed — a deliberately small surface.

    A GET that meets a 429, a 5xx, a dropped connection or a timeout is tried
    again, up to three times, after the server's ``Retry-After`` (capped at
    30 s) or 2 s then 4 s (OMNI-271). A write (POST, PUT, PATCH) is retried
    only on 429, the one reply that says the request was not acted on: a
    repeated write that had landed would open a second issue or page.
    """

    def __init__(self, session: requests.Session, timeout: float,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._s = session
        self._timeout = timeout
        self._sleep = sleep

    def _send(self, verb: str, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self._timeout)
        safe = verb == "get"
        dropped: tuple[type[BaseException], ...] = (ConnectionError, TimeoutError)
        try:
            import requests as _requests

            dropped += (_requests.ConnectionError, _requests.Timeout)
        except ImportError:              # a test's fake session, without requests
            pass
        for attempt in range(1, _HTTP_ATTEMPTS + 1):
            last = attempt == _HTTP_ATTEMPTS
            try:
                response: requests.Response = getattr(self._s, verb)(url, **kwargs)
            except dropped:
                if not safe or last:
                    raise
                self._sleep(float(2 ** attempt))
                continue
            status = int(getattr(response, "status_code", 200))
            if last or status not in _RETRY_STATUS or (not safe and status != 429):
                return response
            self._sleep(_retry_after(response, attempt))
        raise AssertionError("unreachable")

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self._send("get", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._send("post", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> requests.Response:
        return self._send("put", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> requests.Response:
        return self._send("patch", url, **kwargs)


def _session(email: str | None, token: str) -> _TimeoutHTTP:
    import requests
    from requests.auth import HTTPBasicAuth

    session = requests.Session()
    if email:  # Atlassian uses basic auth (email:token)
        session.auth = HTTPBasicAuth(email, token)
        session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    else:  # GitHub uses a bearer token
        session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
    return _TimeoutHTTP(session, _http_timeout())


def _json(response: requests.Response) -> dict[str, Any]:
    response.raise_for_status()
    return cast("dict[str, Any]", response.json())


# --------------------------------------------------------------------------
# Confluence (Document Store)
# --------------------------------------------------------------------------


def _storage(text: str) -> str:
    """*text* as Confluence storage format, which is XHTML (OMNI-271).

    A body is plain text, some of it from outside (an intake proposal): an
    ``&`` or ``<`` in it was rejected as broken XHTML or read as markup.
    Escaped, it is shown as written. Text without those characters is
    unchanged, so pages written before read back as they were.
    """
    return html.escape(text, quote=False)


def _plain(storage: str) -> str:
    """A storage-format body read back as the text :func:`_storage` wrote."""
    return html.unescape(storage)


# Pages read when following a listing's next link: past it, the listing raises
# rather than return part of the answer as if it were all of it (OMNI-271).
_MAX_PAGES = 20


class ConfluenceDocumentStore:
    def __init__(self, settings: AtlassianSettings, telemetry: InMemoryTelemetry) -> None:
        self._s = settings
        self._tel = telemetry
        self._http = _session(settings.email, settings.api_token)
        self._space_ids: dict[str, str] = {}
        self._account_id: str | None = None

    def _api(self, path: str) -> str:
        return f"{self._s.base_url}/wiki/api/v2{path}"

    def _own_account_id(self) -> str:
        """The Atlassian account this adapter writes as (cached)."""
        if self._account_id is None:
            data = _json(self._http.get(f"{self._s.base_url}/wiki/rest/api/user/current"))
            self._account_id = str(data.get("accountId", ""))
        return self._account_id

    def _space_id(self, key: str) -> str:
        if key not in self._space_ids:
            data = _json(self._http.get(self._api("/spaces"), params={"keys": key}))
            results = data.get("results", [])
            if not results:
                raise RuntimeError(f"Confluence space {key!r} not found")
            self._space_ids[key] = str(results[0]["id"])
        return self._space_ids[key]

    def create_page(
        self, space: str, title: str, body: str, *, parent_id: str | None = None,
        labels: list[str] | None = None,
    ) -> Page:
        payload: dict[str, Any] = {
            "spaceId": self._space_id(space),
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": _storage(body)},
        }
        if parent_id:
            payload["parentId"] = parent_id
        resp = self._http.post(self._api("/pages"), json=payload)
        if resp.status_code == 404 and parent_id:
            # Confluence cannot parent a page across spaces (e.g. a spec in the
            # spec space under its proposal in the intake space) — it 404s on
            # the parent. The provenance link lives in the SelfModel anyway, so
            # drop the parent rather than fail the cycle.
            payload.pop("parentId")
            resp = self._http.post(self._api("/pages"), json=payload)
            self._tel.emit("page.parent_dropped", space=space, title=title,
                           parent_id=parent_id)
        if resp.status_code == 400 and "already exists" in resp.text.lower():
            # Confluence enforces unique titles per space, so a re-run against a
            # live tenant 400s on every fixed-title page (charter, specs, …).
            # Reuse the existing page and refresh its content instead.
            page_id = self._page_id_by_title(space, title)
            changed = self._update_body(page_id, title, body, space=space)
            self._tel.emit("page.updated" if changed else "page.unchanged",
                           page_id=page_id, space=space, title=title)
            self._apply_labels(page_id, labels)
            return Page(id=page_id, space=space, title=title, body=body,
                        labels=list(labels or []), parent_id=parent_id)
        data = _json(resp)
        page_id = str(data["id"])
        self._tel.emit("page.created", page_id=page_id, space=space, title=title)
        self._apply_labels(page_id, labels)
        return Page(id=page_id, space=space, title=title, body=body,
                    labels=list(labels or []), parent_id=parent_id)

    def _apply_labels(self, page_id: str, labels: list[str] | None) -> None:
        """Attach labels to a page (best-effort, so a failure never breaks a
        cycle — labels are cosmetic). Confluence v2 has no label *write*, so
        this uses the v1 content-label endpoint; the rest of the adapter is v2.
        Adding an existing label is a no-op, so this is idempotent on re-runs."""
        if not labels:
            return
        url = f"{self._s.base_url}/wiki/rest/api/content/{page_id}/label"
        try:
            resp = self._http.post(
                url, json=[{"prefix": "global", "name": name} for name in labels])
            resp.raise_for_status()
            self._tel.emit("page.labels_applied", page_id=page_id, labels=labels)
        except Exception as exc:  # noqa: BLE001 - cosmetic; never fail a cycle on a label
            self._tel.emit("page.labels_failed", page_id=page_id, labels=labels,
                           error=type(exc).__name__)

    def _page_id_by_title(self, space: str, title: str) -> str:
        data = _json(self._http.get(
            self._api(f"/spaces/{self._space_id(space)}/pages"),
            params={"title": title}))
        results = data.get("results", [])
        if not results:
            raise RuntimeError(f"Confluence page {title!r} not found in space {space!r}")
        return str(results[0]["id"])

    def _update_body(self, page_id: str, title: str, body: str, *, space: str = "") -> bool:
        """Refresh a page's body in place. Returns whether a new version was
        written — a no-op body is skipped so re-runs don't churn the version
        history on fixed-title pages (L2).

        Only a page whose latest version this adapter's own account wrote is
        refreshed. One someone else edited last (a human, or another tool) is
        refused with :class:`RequiresHumanApproval`, as is one whose last
        editor cannot be read: overwriting it would discard their work.
        """
        current = _json(self._http.get(self._api(f"/pages/{page_id}"),
                                       params={"body-format": "storage"}))
        stored = _plain(str(current.get("body", {}).get("storage", {}).get("value", "")))
        if stored == body:
            return False
        editor = current.get("version", {}).get("authorId")
        if not editor or str(editor) != self._own_account_id():
            self._tel.emit("page.overwrite_refused", page_id=page_id, space=space,
                           title=title)
            raise RequiresHumanApproval(
                f"Confluence page {title!r} in space {space!r} was last edited by "
                "another account; overwriting it requires human approval")
        version = int(current.get("version", {}).get("number", 0))
        _json(self._http.put(self._api(f"/pages/{page_id}"), json={
            "id": page_id,
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": _storage(body)},
            "version": {"number": version + 1},
        }))
        return True

    def get_page(self, page_id: str) -> Page:
        data = _json(self._http.get(self._api(f"/pages/{page_id}"),
                                    params={"body-format": "storage"}))
        return Page(id=str(data["id"]), space=str(data.get("spaceId", "")),
                    title=str(data["title"]),
                    body=_plain(str(data.get("body", {}).get("storage", {}).get("value", ""))))

    def list_pages(self, *, space: str | None = None, label: str | None = None) -> list[Page]:
        # `label` is accepted for protocol conformance but not applied: v2
        # GET /pages has no label filter (that needs a CQL search), and no
        # caller in the loop filters by label. See KNOWN_ISSUES.md L1.
        params: dict[str, Any] = {"limit": 250}
        if space:
            params["space-id"] = self._space_id(space)
        # v2 lists by cursor: each page names the next in _links.next (OMNI-271).
        url: str | None = self._api("/pages")
        pages: list[Page] = []
        for _ in range(_MAX_PAGES):
            if url is None:
                return pages
            data = _json(self._http.get(url, params=params))
            pages += [Page(id=str(p["id"]), space=space or "", title=str(p["title"]), body="")
                      for p in data.get("results", [])]
            following = str(data.get("_links", {}).get("next") or "")
            # The link is site-relative ("/wiki/api/v2/pages?cursor=..."); it
            # carries the query, so the first call's params are not sent again.
            prefix = "" if following.startswith("/wiki/") else "/wiki"
            url, params = (f"{self._s.base_url}{prefix}{following}" if following else None), {}
        if url is None:
            return pages
        raise RuntimeError(f"Confluence lists more than {_MAX_PAGES} pages of pages")

    def archive_page(self, page_id: str) -> None:
        raise RequiresHumanApproval(f"archiving page {page_id} requires human approval")


# --------------------------------------------------------------------------
# Jira (Work Tracker)
# --------------------------------------------------------------------------

# Jira's issue-key grammar: PROJECT-123. Anything outside it must never reach a
# JQL string (see JiraWorkTracker.children).
_JIRA_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")


class JiraWorkTracker:
    def __init__(self, settings: AtlassianSettings, telemetry: InMemoryTelemetry) -> None:
        self._s = settings
        self._tel = telemetry
        self._http = _session(settings.email, settings.api_token)

    def _api(self, path: str) -> str:
        return f"{self._s.base_url}/rest/api/3{path}"

    def create_issue(
        self, issue_type: IssueType, summary: str, *, parent_id: str | None = None
    ) -> Issue:
        fields: dict[str, Any] = {
            "project": {"key": self._s.jira_project},
            "summary": summary,
            "issuetype": {"name": issue_type.value},
        }
        if parent_id:
            fields["parent"] = {"key": parent_id}
        data = _json(self._http.post(self._api("/issue"), json={"fields": fields}))
        issue_key = str(data["key"])
        self._tel.emit("issue.created", issue_id=issue_key, type=issue_type.value)
        return Issue(id=issue_key, type=issue_type, summary=summary, parent_id=parent_id)

    def transition(
        self, issue_id: str, status: IssueStatus, *, comment: str | None = None
    ) -> Issue:
        # Resolve the workflow transition whose target status matches by name.
        data = _json(self._http.get(self._api(f"/issue/{issue_id}/transitions")))
        match = next(
            (t for t in data.get("transitions", [])
             if str(t.get("to", {}).get("name", "")).lower() == status.value.lower()),
            None,
        )
        if match is None:
            raise RuntimeError(
                f"No Jira transition to {status.value!r} available on {issue_id}"
            )
        body: dict[str, Any] = {"transition": {"id": match["id"]}}
        resp = self._http.post(self._api(f"/issue/{issue_id}/transitions"), json=body)
        resp.raise_for_status()
        if comment:
            # Best-effort, like the page labels in _apply_labels: the transition
            # above has already succeeded and is not undoable here. Raising on
            # the *comment* would report the whole transition as failed, so the
            # caller retries against an issue that has already moved — and the
            # second attempt finds no matching transition and hard-fails the
            # cycle. The comment is an audit note; losing one must not cost the
            # state change it annotates.
            try:
                self._http.post(self._api(f"/issue/{issue_id}/comment"),
                                json={"body": _adf(comment)}).raise_for_status()
            except Exception as exc:  # noqa: BLE001 - never fail a completed transition
                self._tel.emit("issue.comment_failed", issue_id=issue_id,
                               to=status.value, error=str(exc))
        self._tel.emit("issue.transition", issue_id=issue_id, to=status.value, comment=comment)
        return self.get_issue(issue_id)

    def get_issue(self, issue_id: str) -> Issue:
        data = _json(self._http.get(self._api(f"/issue/{issue_id}")))
        f = data.get("fields", {})
        status_name = str(f.get("status", {}).get("name", "Backlog"))
        return Issue(
            id=str(data["key"]),
            type=IssueType(str(f.get("issuetype", {}).get("name", "Story"))),
            summary=str(f.get("summary", "")),
            status=_status_from_name(status_name),
            parent_id=(str(f["parent"]["key"]) if f.get("parent") else None),
        )

    def children(self, parent_id: str) -> list[Issue]:
        # Enhanced search: the classic GET /rest/api/3/search was removed by
        # Atlassian; use POST /rest/api/3/search/jql. Only keys are needed —
        # get_issue() fetches each issue's fields.
        # /search/jql takes JQL as a string with no parameter binding, so the
        # key is validated against Jira's key grammar before interpolation.
        # Today every caller passes an internal key — but that is a property of
        # the callers, not something enforced here, and the intake path exists
        # to let outside text reach the org. Enforce it at the boundary.
        if not _JIRA_KEY.fullmatch(parent_id):
            raise ValueError(f"not a valid Jira issue key: {parent_id!r}")
        jql = f'parent = "{parent_id}"'
        keys: list[str] = []
        body: dict[str, Any] = {"jql": jql, "fields": ["key"], "maxResults": 100}
        # /search/jql pages by token (OMNI-271): an epic with more children
        # than one page used to lose the rest.
        for _ in range(_MAX_PAGES):
            data = _json(self._http.post(self._api("/search/jql"), json=body))
            keys += [str(i["key"]) for i in data.get("issues", [])]
            token = data.get("nextPageToken")
            if not token or data.get("isLast"):
                return [self.get_issue(key) for key in keys]
            body = {**body, "nextPageToken": token}
        raise RuntimeError(f"{parent_id} has more than {_MAX_PAGES} pages of children")

    def delete_issue(self, issue_id: str) -> None:
        raise RequiresHumanApproval(f"deleting issue {issue_id} requires human approval")


# --------------------------------------------------------------------------
# GitHub (Version Control)
# --------------------------------------------------------------------------


class GitHubVersionControl:
    def __init__(self, settings: GitHubSettings, telemetry: InMemoryTelemetry) -> None:
        self._s = settings
        self._tel = telemetry
        self._http = _session(None, settings.token)
        self._landed_cache: dict[str, tuple[str, PullRequest]] = {}
        self._landed_watermark: str | None = None
        self._landed_etag: str | None = None

    def _api(self, path: str) -> str:
        return f"https://api.github.com/repos/{self._s.owner}/{self._s.repo}{path}"

    def create_branch(self, name: str, *, base: str = "main") -> Branch:
        require_writable_branch(name, base=self._s.default_base)
        ref = _json(self._http.get(self._api(f"/git/ref/heads/{base}")))
        sha = ref["object"]["sha"]
        resp = self._http.post(self._api("/git/refs"),
                               json={"ref": f"refs/heads/{name}", "sha": sha})
        if resp.status_code == 422 and "already exists" in resp.text.lower():
            # L8: a retry of the same story — the branch is already there. Reuse
            # it; open_pr's _put_file updates the target on it either way.
            self._tel.emit("branch.exists", name=name, base=base)
            return Branch(name=name, base=base)
        resp.raise_for_status()
        self._tel.emit("branch.created", name=name, base=base)
        return Branch(name=name, base=base)

    def commit(self, branch: str, message: str) -> str:
        # For GitHub the file write happens in open_pr (it carries the artifact).
        # commit() is a logging marker here; never operate on protected base branches.
        require_writable_branch(branch, base=self._s.default_base)
        self._tel.emit("commit.deferred", branch=branch, message=message)
        return ""

    def open_pr(
        self, branch: str, title: str, *, artifact: str = "", path: str, body: str = ""
    ) -> PullRequest:
        if artifact:
            # The contract's own target (OMNI-51). _put_file still refuses
            # anything that is not SOFT, whoever named it.
            self._put_file(branch, path, artifact, f"{title} (candidate)")
        resp = self._http.post(
            self._api("/pulls"),
            json={"title": title, "head": branch, "base": self._s.default_base,
                  "body": body or "Automated proposal. Human review + merge required."},
        )
        if resp.status_code == 422 and "already exists" in resp.text.lower():
            # L11 (L8's sibling): a retry of the same story — a PR for this head is
            # already open. create_branch already reuses the branch; reuse the PR
            # too instead of dying, so a re-run is idempotent end to end.
            return self._existing_pr(branch, title, artifact, path)
        data = _json(resp)
        pr_id = str(data["number"])
        self._tel.emit("pr.opened", pr_id=pr_id, branch=branch, title=title, path=path)
        return PullRequest(id=pr_id, branch=branch, title=title, artifact=artifact, path=path)

    def _existing_pr(self, branch: str, title: str, artifact: str, path: str) -> PullRequest:
        """Find the open PR already opened for *branch* (used on a 422 re-run)."""
        listing = self._http.get(
            self._api("/pulls"),
            params={"head": f"{self._s.owner}:{branch}", "state": "open"})
        listing.raise_for_status()
        prs = listing.json()
        if not prs:  # 422 for some other reason — surface it
            raise RuntimeError(f"open_pr got 422 but no open PR exists for {branch}")
        pr_id = str(prs[0]["number"])
        self._tel.emit("pr.exists", pr_id=pr_id, branch=branch)
        return PullRequest(id=pr_id, branch=branch,
                           title=str(prs[0].get("title", title)), artifact=artifact,
                           path=path)

    def _put_file(self, branch: str, path: str, content: str, message: str) -> None:
        require_writable_branch(branch, base=self._s.default_base)
        # Hard stop at the write boundary: the loop's GitHub writes are limited to
        # SOFT optimisation target(s). This refuses FORBIDDEN guardrail code *and*
        # STRICT engine code — defence in depth beyond the SWE's authorize_change,
        # so a future caller passing a non-target path can't reach the API (L14).
        from sis.policy import ChangeTier, classify

        tier = classify(path)
        if tier is not ChangeTier.SOFT:
            raise RequiresHumanApproval(
                f"{path} is {tier.value}-tier; the loop's writes are limited to the "
                "SOFT optimisation target(s)"
            )
        # Only a 404 means a new file: any other failure raises here rather
        # than send a write without the file's sha (OMNI-307).
        current = self._read_contents(branch, path) or {}
        sha = current.get("sha")
        if current.get("content") and base64.b64decode(current["content"]).decode() == content:
            # Already there: a feature's last step, written again when its PR
            # opens (OMNI-130). An identical commit would only add noise.
            self._tel.emit("commit.unchanged", branch=branch, path=path)
            return
        payload: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content.encode()).decode(),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        self._http.put(self._api(f"/contents/{path}"), json=payload).raise_for_status()
        self._tel.emit("commit", branch=branch, path=path, message=message)

    def get_pr(self, pr_id: str, *, path: str | None) -> PullRequest:
        response = self._http.get(self._api(f"/pulls/{pr_id}"))
        if response.status_code == 404:
            # Only a definite "no such PR" becomes this (OMNI-126). Any other
            # failure stays an HTTP error: it says nothing about the PR, and a
            # remembered hold must survive an outage rather than be released.
            raise PullRequestNotFound(
                f"{self._s.owner}/{self._s.repo} has no PR #{pr_id}")
        data = _json(response)
        head_ref = str(data["head"]["ref"])
        # GitHub's PR API doesn't carry file contents, but QA re-validates the
        # candidate from pr.artifact — so fetch the caller's file at the head
        # ref (mirrors what open_pr() wrote via _put_file). No path, no fetch:
        # the merge watcher polls for status and needs no content.
        return PullRequest(
            id=str(data["number"]), branch=head_ref, title=str(data["title"]),
            artifact=self._get_file(head_ref, path) if path else "",
            merged=bool(data.get("merged", False)),
            path=path or "",
            closed=data.get("state") == "closed",  # merged or declined (OMNI-57)
            merge_sha=str(data.get("merge_commit_sha") or "") if data.get("merged") else "",
            body=str(data.get("body") or ""),
        )

    def open_prs(self) -> list[PullRequest]:
        # One page of 100: more open PRs than that against one base is a
        # backlog no hold can fix, and the oldest — the one a hold adopts — is
        # on the first page. Any HTTP failure raises: the caller must treat "we
        # could not ask" as "something may be open" (OMNI-136), never as "none".
        listing = self._http.get(self._api("/pulls"), params={
            "state": "open", "base": self._s.default_base,
            "sort": "created", "direction": "asc", "per_page": 100})
        listing.raise_for_status()
        return [PullRequest(id=str(p["number"]), branch=str(p["head"]["ref"]),
                            title=str(p.get("title", "")))
                for p in cast("list[dict[str, Any]]", listing.json())]

    # Safety bound for landed_prs() pagination (50,000 closed PRs); normal
    # steady-state cycles stop on page 1 via ETag / updated_at watermark (OMNI-395).
    _MAX_LANDED_PAGES = 500

    def landed_prs(self) -> list[PullRequest]:
        # GitHub cannot sort by merge time, so an initial cold scan paginates
        # closed PRs ordered by updated_at desc and caches them; later calls in
        # the same process send If-None-Match (304 = 0 rate limit) and otherwise
        # stop as soon as updated_at drops below the last scan's watermark (OMNI-395).
        cache: dict[str, tuple[str, PullRequest]] = getattr(self, "_landed_cache", {})
        watermark: str | None = getattr(self, "_landed_watermark", None)
        etag: str | None = getattr(self, "_landed_etag", None)

        merged: dict[str, tuple[str, PullRequest]] = dict(cache) if watermark is not None else {}
        saw_updated = True
        newest_updated = watermark or ""
        new_etag: str | None = etag
        caught_up = False

        for page in range(1, self._MAX_LANDED_PAGES + 1):
            params: dict[str, Any] = {
                "state": "closed", "base": self._s.default_base,
                "sort": "updated", "direction": "desc",
                "per_page": 100, "page": page,
            }
            if page == 1 and etag:
                listing = self._http.get(
                    self._api("/pulls"), params=params, headers={"If-None-Match": etag})
                if getattr(listing, "status_code", 200) == 304:
                    return [pr for _, pr in sorted(
                        cache.values(), key=lambda item: item[0], reverse=True)]
            else:
                listing = self._http.get(self._api("/pulls"), params=params)
            listing.raise_for_status()
            if page == 1:
                headers = getattr(listing, "headers", None)
                if headers is not None and hasattr(headers, "get"):
                    found_etag = headers.get("ETag") or headers.get("etag")
                    new_etag = str(found_etag) if found_etag else None
                else:
                    new_etag = None
            prs = cast("list[dict[str, Any]]", listing.json())
            for p in prs:
                updated = str(p.get("updated_at") or "")
                if watermark and updated and updated < watermark:
                    caught_up = True
                    break
                if updated:
                    if updated > newest_updated:
                        newest_updated = updated
                else:
                    saw_updated = False
                if p.get("merged_at"):
                    pr = PullRequest(
                        id=str(p["number"]), branch=str(p["head"]["ref"]),
                        title=str(p.get("title") or ""), merged=True, closed=True,
                        merge_sha=str(p.get("merge_commit_sha") or ""),
                        body=str(p.get("body") or ""))
                    merged[pr.id] = (str(p["merged_at"]), pr)
            if caught_up or len(prs) < 100:
                break
        else:
            raise RuntimeError(f"more than {self._MAX_LANDED_PAGES * 100} closed PRs; "
                               "cannot tell which were merged last")

        self._landed_cache = merged
        self._landed_watermark = newest_updated if (saw_updated and newest_updated) else watermark
        self._landed_etag = new_etag
        return [pr for _, pr in sorted(merged.values(), key=lambda item: item[0], reverse=True)]

    def close_pr(self, pr_id: str, *, comment: str) -> PullRequest:
        current = self.get_pr(pr_id, path=None)
        require_loop_pr(current)
        if current.closed:
            return current
        self._http.patch(self._api(f"/pulls/{pr_id}"), json={"state": "closed"}
                         ).raise_for_status()
        self._tel.emit("pr.closed", pr_id=pr_id, by="loop")
        # The note goes after the close and cannot undo it, as with a Jira
        # transition's comment: a reviewer still sees the PR closed.
        try:
            self._http.post(self._api(f"/issues/{pr_id}/comments"), json={"body": comment}
                            ).raise_for_status()
        except Exception as exc:  # noqa: BLE001
            self._tel.emit("pr.comment_failed", pr_id=pr_id, error=str(exc))
        return PullRequest(id=current.id, branch=current.branch, title=current.title,
                           merged=current.merged, closed=True)

    # Pages of 100 PRs read to learn which branches were ever proposed. A repo
    # with more has outgrown a scratch target; reading part of the list could
    # resume a branch a human declined, so it raises instead.
    _MAX_PR_PAGES = 10

    def unproposed_branches(self, prefix: str) -> list[BranchState]:
        # One call for the loop's branches, one per page of PRs, then a compare
        # only for the (few) branches no PR was opened from. Every HTTP failure
        # raises: the caller starts a fresh feature rather than guess (OMNI-135).
        names: list[str] = []
        for page in range(1, self._MAX_PR_PAGES + 1):
            refs = self._http.get(self._api(f"/git/matching-refs/heads/{prefix}"),
                                  params={"per_page": 100, "page": page})
            refs.raise_for_status()
            listed = cast("list[dict[str, Any]]", refs.json())
            names += [str(r["ref"]).removeprefix("refs/heads/") for r in listed]
            if len(listed) < 100:
                break
        else:
            raise RuntimeError(f"more than {self._MAX_PR_PAGES * 100} loop branches")
        if not names:
            return []
        proposed: set[str] = set()
        for page in range(1, self._MAX_PR_PAGES + 1):
            listing = self._http.get(self._api("/pulls"), params={
                "state": "all", "per_page": 100, "page": page})
            listing.raise_for_status()
            prs = cast("list[dict[str, Any]]", listing.json())
            proposed.update(str(p["head"]["ref"]) for p in prs)
            if len(prs) < 100:
                break
        else:
            raise RuntimeError(f"more than {self._MAX_PR_PAGES * 100} PRs; "
                               "cannot tell which branches were proposed")
        states = []
        for name in names:
            if name in proposed:
                continue
            compare = self._http.get(self._api(f"/compare/{self._s.default_base}...{name}"))
            compare.raise_for_status()
            data = compare.json()
            states.append(BranchState(
                name=name, behind_by=int(data.get("behind_by", 0)),
                messages=[str(c["commit"]["message"]) for c in data.get("commits", [])]))
        return states

    def write_file(self, branch: str, path: str, content: str, message: str) -> None:
        # _put_file refuses anything that is not a SOFT target, and protected base branches.
        require_writable_branch(branch, base=self._s.default_base)
        self._put_file(branch, path, content, message)

    def read_file(self, ref: str, path: str) -> str:
        return self._get_file(ref, path)

    def live_target_source(self, path: str) -> str:
        """*path* as merged on the live base branch ("" if absent)."""
        return self._get_file(self._s.default_base, path)

    # Tries before a 5xx is raised (L34): enough to ride out a transient one.
    _READ_ATTEMPTS = 3

    def _get_file(self, ref: str, path: str) -> str:
        """Fetch and decode a file's content at *ref* ("" if absent).

        Only a 404 means absent (L34, OMNI-79). Any failure used to read as "",
        which for a Class-2 feature means "not built yet": a transient 5xx would
        have paid to rebuild a merged feature and opened a second PR for it. A
        5xx is retried; it and any other failure then raise, so the cycle fails
        loudly instead of acting on a file it could not read.
        """
        found = self._read_contents(ref, path)
        content = str(found.get("content", "")) if found is not None else ""
        # GitHub base64-encodes with embedded newlines; b64decode ignores them.
        return base64.b64decode(content).decode("utf-8") if content else ""

    def _read_contents(self, ref: str, path: str) -> dict[str, Any] | None:
        """GitHub's record of *path* at *ref*, or ``None`` when it is absent.

        A 5xx is retried; it and any other failure but a 404 then raise.
        """
        resp = self._http.get(self._api(f"/contents/{path}"), params={"ref": ref})
        for attempt in range(1, self._READ_ATTEMPTS):
            if resp.status_code < 500:
                break
            time.sleep(attempt)
            resp = self._http.get(self._api(f"/contents/{path}"), params={"ref": ref})
        if resp.status_code == 404:
            return None
        return _json(resp)

    def merge_pr(self, pr_id: str) -> PullRequest:
        raise RequiresHumanApproval(
            f"merging {pr_id} to {self._s.default_base} is the mandatory human-review gate"
        )

    def merge_feature_pr(self, pr_id: str, *, path: str, sha256: str) -> PullRequest:
        response = self._http.get(self._api(f"/pulls/{pr_id}"))
        if response.status_code == 404:
            raise PullRequestNotFound(f"{self._s.owner}/{self._s.repo} has no PR #{pr_id}")
        data = _json(response)
        base = str(cast("dict[str, Any]", data["base"])["ref"])
        head = cast("dict[str, Any]", data["head"])
        head_sha = str(head["sha"])
        pr = PullRequest(id=str(data["number"]), branch=str(head["ref"]),
                         title=str(data["title"]), merged=bool(data.get("merged", False)),
                         closed=data.get("state") == "closed")
        repo = cast("dict[str, Any] | None", head.get("repo")) or {}
        files = self._http.get(self._api(f"/pulls/{pr_id}/files"), params={"per_page": 100})
        files.raise_for_status()
        changed: list[str] = []
        for entry in cast("list[dict[str, Any]]", files.json()):
            filename = str(entry["filename"])
            changed.append(filename)
            if prev := entry.get("previous_filename"):
                changed.append(str(prev))
            status = entry.get("status")
            if status is not None and status not in {"added", "modified"}:
                changed.append(f"{filename} ({status})")
        # The file list is not pinned to a commit: the PR is read again, and a
        # head or base that changed meanwhile is refused (OMNI-280). The merge
        # below is pinned to head_sha, so a later move fails on GitHub's side.
        again_data = _json(self._http.get(self._api(f"/pulls/{pr_id}")))
        again_head = cast("dict[str, Any]", again_data["head"])
        again_base = str(cast("dict[str, Any]", again_data["base"])["ref"])
        if str(again_head["sha"]) != head_sha:
            raise RequiresHumanApproval(
                f"PR #{pr_id}'s head moved from {head_sha} to {again_head['sha']} while it was "
                "checked; it waits for a human")
        if again_base != base:
            raise RequiresHumanApproval(
                f"PR #{pr_id}'s base changed from {base!r} to {again_base!r} while it was "
                "checked; it waits for a human")
        # The file at the head *commit*, not the branch: the merge below is
        # pinned to that commit, so what was hashed is what merges (OMNI-132).
        promotion.require_ai_merge(
            pr, base=base,
            configured_base=self._s.default_base,
            head_source=self._get_file(head_sha, path), path=path, sha256=sha256,
            changed=sorted(changed),
            same_repo=repo.get("full_name") == f"{self._s.owner}/{self._s.repo}")
        merged = self._http.put(self._api(f"/pulls/{pr_id}/merge"), json={
            "sha": head_sha, "merge_method": "merge",
            "commit_title": f"Merge PR #{pr_id}: {pr.title} (agent, OMNI-132)"})
        merged.raise_for_status()
        self._tel.emit("pr.merged", pr_id=pr_id, by="ai", sha=head_sha)
        return PullRequest(id=pr.id, branch=pr.branch, title=pr.title, merged=True,
                           closed=True)


# --------------------------------------------------------------------------
# Cloud (AWS + Ray Serve canary) — placeholder for the cloud deployment
# --------------------------------------------------------------------------


class RealCloud:
    """Records canaries; promotion/rollback wire to Ray Serve/AWS later."""

    def __init__(self, telemetry: InMemoryTelemetry) -> None:
        self._tel = telemetry
        self._live: str | None = None

    def deploy_canary(
        self, version: str, *, metrics: dict[str, float] | None = None
    ) -> DeployRecord:
        self._tel.emit("canary.deployed", version=version, slot="green", metrics=metrics or {})
        return DeployRecord(version=version, slot="green", live=False, metrics=dict(metrics or {}))

    # shift_traffic/live_metrics exist so RealCloud keeps satisfying the
    # @runtime_checkable Cloud protocol now that the port has grown them; there
    # is no traffic to split and no deployment to measure until ServeCloud
    # lands. They raise rather than no-op on purpose: a silent no-op here would
    # let a real run report a "passing canary" that never routed a request or
    # measured anything — the failure mode a canary exists to prevent.
    def shift_traffic(self, version: str, fraction: float) -> None:
        raise NotImplementedError(
            "RealCloud cannot split traffic — it records deployments only. "
            "Use ServeCloud (docs/SERVE_CANARY.md) for a weighted canary."
        )

    def live_metrics(self, version: str, window_s: float) -> dict[str, float]:
        raise NotImplementedError(
            "RealCloud has no live metrics source — it records deployments only. "
            "Use ServeCloud (docs/SERVE_CANARY.md) for real per-version metrics."
        )

    def promote(self, version: str) -> DeployRecord:
        # See Cloud.promote: the gate is the observed merge, upstream. RealCloud
        # only records deployments, so promotion here is a bookkeeping entry —
        # ServeCloud is what actually moves traffic.
        self._live = version
        self._tel.emit("canary.promoted", version=version, slot="blue")
        return DeployRecord(version=version, slot="blue", live=True)

    def rollback(self, version: str) -> None:
        self._tel.emit("canary.rolledback", version=version)

    def live_version(self) -> str | None:
        return self._live


# --------------------------------------------------------------------------
# Helpers + factory
# --------------------------------------------------------------------------


def _adf(text: str) -> dict[str, Any]:
    """Wrap plain text in a minimal Atlassian Document Format node (Jira v3)."""
    return {
        "type": "doc", "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


def _status_from_name(name: str) -> IssueStatus:
    for status in IssueStatus:
        if status.value.lower() == name.lower():
            return status
    return IssueStatus.BACKLOG


class SNSNotifier:
    """Pages the operator through one SNS topic (OMNI-62).

    SNS rather than SES, decided on the ticket: a topic with an email
    subscription needs no verified sender identity and no SES-sandbox recipient
    list, and the instance role needs only ``sns:Publish`` on this one topic —
    no credential is held here at all, so there is nothing for anything sharing
    the process to read. The region comes from the ARN, so a topic and a
    ``SIS_AWS_REGION`` that disagree cannot publish into the wrong region.
    """

    def __init__(self, topic_arn: str, telemetry: InMemoryTelemetry,
                 client: Any | None = None) -> None:
        parts = topic_arn.split(":")
        if len(parts) != 6 or parts[:3] != ["arn", "aws", "sns"]:
            raise ValueError(f"not an SNS topic ARN: {topic_arn!r}")
        self._arn = topic_arn
        self._tel = telemetry
        if client is None:
            import boto3  # lazy: only needed when paging for real

            client = boto3.client("sns", region_name=parts[3])
        self._sns = client

    def notify(self, severity: Severity, title: str, body: str) -> str:
        response = self._sns.publish(
            TopicArn=self._arn,
            Subject=sns_subject(f"[sis {severity.value}] {title}"),
            Message=body,
        )
        delivery = str(response["MessageId"])
        self._tel.emit("notify.sent", id=delivery, severity=severity.value, title=title)
        return delivery

    def subscriptions(self) -> tuple[int, int]:
        """Read-only: ``(confirmed, pending)`` subscriptions on the topic."""
        attrs = self._sns.get_topic_attributes(TopicArn=self._arn)["Attributes"]
        return (int(attrs.get("SubscriptionsConfirmed", 0)),
                int(attrs.get("SubscriptionsPending", 0)))

    def check(self) -> str:
        """Preflight: the topic exists, is visible, and reaches someone.

        Raises when no subscription is confirmed (OMNI-122). The first AWS run's
        preflight printed a tick next to "0 confirmed subscription(s)", and the
        breaker-trip page that followed was accepted by SNS and delivered to
        nobody.
        """
        confirmed, pending = self.subscriptions()
        if problem := pager_problem(confirmed, pending):
            raise RuntimeError(problem)
        return f"{self._arn} ({confirmed} confirmed subscription(s))"


def sns_pager() -> Callable[[str, str], object] | None:
    """A ``page(title, body)`` that publishes to ``adapters.notify_sns_topic_arn``
    as a warning, or None with no topic: for the discovery CLIs, which page a
    changed licence (OMNI-321) without a workspace."""
    from sis.adapters import InMemoryTelemetry

    topic = config.get("adapters.notify_sns_topic_arn")
    if not topic:
        return None
    sns = SNSNotifier(str(topic), InMemoryTelemetry())

    def page(title: str, body: str) -> object:
        try:
            return sns.notify(Severity.WARNING, title, body)
        except Exception as exc:  # noqa: BLE001 - the refusal itself still stands
            print(f"[sis] WARNING: could not page {title!r}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return None

    return page


def pager_problem(confirmed: int, pending: int) -> str | None:
    """Why a topic with these subscription counts pages nobody, or None. Pure."""
    if confirmed > 0:
        return None
    waiting = (f"{pending} subscription(s) await confirmation — click the link AWS "
               "mailed to alert_email" if pending
               else "nothing is subscribed — check infra/aws's alert_email")
    return (f"the pager topic has no confirmed subscription, so every page is "
            f"delivered to nobody: {waiting}")


def sns_subject(text: str) -> str:
    """What SNS accepts as an email Subject. Pure.

    ASCII, no line breaks or control characters, under 100 characters — a
    publish with anything else is rejected, and the page never goes out. A
    title can carry a brake reason or a gauntlet message, so it is cleaned
    here rather than trusted.
    """
    flat = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in text)
    return " ".join(flat.split())[:99] or "sis alert"


# --- Sensor: EIA's weekly petroleum data (OMNI-33) ---------------------------------
#
# Read from the bulk file, not API v2. One file holds every series' whole
# history, needs no key, and had each week's prices and stocks within hours of
# their release (last_updated 2026-10-06 and 2026-10-07). API v2 serves the same
# values (compared for 2022-09-23..2026-10-02) but needs a key and pages: one
# path suffices. EIA's terms (checked by Olaf, 2026-10-13): public domain, reuse
# with an acknowledgment that dates the publication, no implied endorsement, and
# no modified content presented as EIA's.

EIA_BULK_URL = "https://www.eia.gov/opendata/bulk/PET.zip"
EIA_TRACE = SENSOR_TRACES_DIR / "eia.jsonl"
EIA_STOCKS_TRACE = SENSOR_TRACES_DIR / "eia_stocks.jsonl"
EIA_SUPPLY_TRACE = SENSOR_TRACES_DIR / "eia_supply.jsonl"
EASTERN = ZoneInfo("America/New_York")
_EIA_HOSTS = ("https://www.eia.gov/", "https://api.eia.gov/")
_EIA_MEMBER = "PET.txt"
_EIA_MAX_ZIPPED = 250_000_000       # 56 MB on 2026-10-13
_EIA_MAX_UNZIPPED = 1_500_000_000   # 368 MB unpacked
_EIA_MAX_LINE = 4_000_000           # the longest line was 210 KB
_SERIES_PREFIX = b'{"series_id":"'
_PERIOD = re.compile(r"\d{8}\Z")
_MONTH = re.compile(r"\d{6}\Z")


@dataclass(frozen=True)
class EIASeries:
    """A series the EIA sensor reads, and when a value of it is taken to be out.

    A value fetched long after it appeared gets a reconstructed ``known_at``:
    its period's date plus ``release_days``, at ``release_at`` Eastern. That is
    after the regular release and its holiday shifts, and before an irregular
    delay: the stocks for the week ending 2022-06-17 came out on 2022-06-29, and
    the retail prices for Monday 2022-06-20 on the same day (EIA's systems
    outage), the stocks for the week ending 2025-12-19 on 2025-12-29 at 5 p.m. A
    replay over a window like those checks EIA's release archive first
    (OMNI-35); the reconstructed mark says where to look.
    """

    rule: SeriesRule
    release_days: int
    release_at: datetime.time
    # A series released once a week, whatever day its value describes: out on
    # the first such weekday (Monday 0) on or after period + ``release_days``.
    release_weekday: int | None = None
    # The other bound, for a check that a time is possible at all (OMNI-215): no
    # value is out before the start of this many days after its period, or of
    # the first such weekday from then on. The period's own day by default.
    soonest_days: int = 0
    soonest_weekday: int | None = None
    # False for a series EIA licenses from a third party: it may be modelled,
    # and its raw values may not be redistributed (OMNI-163). A public fixture
    # never shows it.
    redistributable: bool = True


def _weekly_stocks(low: float = 10_000.0, high: float = 60_000.0) -> EIASeries:
    # Weekly Petroleum Status Report: the week ending Friday, out on Wednesday
    # at 10:30 ET, or Thursday at noon in a holiday week. Taken as Thursday 5 p.m.
    return EIASeries(SeriesRule("Thousand Barrels", low, high,
                                period=datetime.timedelta(days=7)), 6, datetime.time(17),
                     soonest_days=5)


def _monthly(low: float, high: float) -> EIASeries:
    # Petroleum Supply Monthly: a month's total, out on the last working day of
    # the second month after it (September 2026 on 30 November, May on 31 July),
    # at most 62 days after the month's end. Taken as 65 days, at 5 p.m. EIA
    # revises a year of it at once (Petroleum Supply Annual), and the bulk file
    # holds only the latest figures: a backfilled month is the revised one.
    return EIASeries(SeriesRule("Thousand Barrels", low, high,
                                period=datetime.timedelta(days=31)), 65, datetime.time(17))


def _weekly_utilisation() -> EIASeries:
    # Refinery utilisation, the same Weekly Petroleum Status Report as the
    # stocks and the same release. A percentage of operable capacity; above 100
    # happens when capacity is restated late, so the range allows some room.
    return EIASeries(SeriesRule("Percent", 20.0, 115.0, period=datetime.timedelta(days=7)),
                     6, datetime.time(17), soonest_days=5)


def _weekly_retail() -> EIASeries:
    # Gasoline and Diesel Fuel Update: Monday's price. In 2022 it was out on
    # Monday, or Tuesday after a Monday holiday (ALFRED's vintage dates, release
    # 183). Now it is out on Tuesday at about 10:00 ET, or Wednesday after a
    # government holiday (eia.gov/petroleum/gasdiesel/schedule.php). Taken as
    # Wednesday 5 p.m., after both: Tuesday was a day early in a holiday week
    # (OMNI-161, M30).
    return EIASeries(SeriesRule("Dollars per Gallon", 0.5, 15.0), 2, datetime.time(17))


def _daily_spot() -> EIASeries:
    # Spot Prices: a daily price, released once a week on Wednesday, through the
    # Monday before in 2022 and the Tuesday before now (ALFRED vintages of
    # DGASUSGULF, the same release: the 2022-09-28 vintage ends 2022-09-26, the
    # 2026-10-21 one 2026-10-20). Taken as the first Thursday at least three days
    # after the day, at 5 p.m.: a Monday's price on that Thursday, a Tuesday's a
    # week later. A holiday moves the release to Thursday, still before 5 p.m.
    # Thomson Reuters' data under licence to EIA ("Protected materials", checked
    # by Olaf on 2026-10-30): modelled here, never redistributed.
    return EIASeries(SeriesRule("Dollars per Gallon", 0.1, 15.0), 3, datetime.time(17),
                     release_weekday=3, soonest_days=1, soonest_weekday=2,
                     redistributable=False)


# EIA's own ids, as the bulk file writes them. A human adds a series here, with
# its range and its release; one the adapter did not declare is refused.
EIA_SERIES: Mapping[str, EIASeries] = {
    "PET.WGTSTP51.W": _weekly_stocks(),                 # West Coast (PADD 5) total gasoline stocks
    # West Coast (PADD 5) refinery utilisation: what the refinery-outage events
    # are made from (sis.events, OMNI-227).
    "PET.W_NA_YUP_R50_PER.W": _weekly_utilisation(),
    "PET.EMM_EPMRR_PTE_SCA_DPG.W": _weekly_retail(),    # California, regular reformulated, retail
    "PET.EMM_EPMRR_PTE_Y05LA_DPG.W": _weekly_retail(),  # Los Angeles
    "PET.EMM_EPMRR_PTE_Y05SF_DPG.W": _weekly_retail(),  # San Francisco
    "PET.EMM_EPMRR_PTE_NUS_DPG.W": _weekly_retail(),    # United States
    # West Coast except California, regular, all formulations (OMNI-364): EIA
    # has no reformulated price there. Each fixture names the series it shows
    # (scripts/build_fixture.py), so no other exam changes with it.
    "PET.EMM_EPMR_PTE_R5XCA_DPG.W": _weekly_retail(),
    "PET.EER_EPMRR_PF4_Y05LA_DPG.D": _daily_spot(),     # Los Angeles RBOB, spot (licensed)
}
# The series a public fixture may show: every one EIA may let us redistribute.
EIA_PUBLIC_SERIES = frozenset(series for series, spec in EIA_SERIES.items()
                              if spec.redistributable)
EIA_RULES = SourceRules("eia", {series: spec.rule for series, spec in EIA_SERIES.items()},
                        licensed=frozenset(EIA_SERIES) - EIA_PUBLIC_SERIES)

# Gasoline and crude stocks across the country (OMNI-328): EIA's own weekly
# survey, public. Kept apart from EIA_SERIES, in a trace of their own, because
# every series there is an input of the exams built from it. Each range is
# EIA's whole history to 2026-12-18 with room on both sides.
EIA_STOCK_SERIES: Mapping[str, EIASeries] = {
    "PET.WGTSTUS1.W": _weekly_stocks(150_000, 320_000),   # total gasoline: United States
    "PET.WGTSTP11.W": _weekly_stocks(30_000, 95_000),     # PADD 1, East Coast
    "PET.WGTST1A1.W": _weekly_stocks(1_000, 12_000),      # PADD 1A, New England
    "PET.WGTST1B1.W": _weekly_stocks(12_000, 55_000),     # PADD 1B, Central Atlantic
    "PET.WGTST1C1.W": _weekly_stocks(10_000, 40_000),     # PADD 1C, Lower Atlantic
    "PET.WGTSTP21.W": _weekly_stocks(28_000, 90_000),     # PADD 2, Midwest
    "PET.WGTSTP31.W": _weekly_stocks(35_000, 125_000),    # PADD 3, Gulf Coast
    "PET.WGTSTP41.W": _weekly_stocks(2_500, 13_000),      # PADD 4, Rocky Mountain
    "PET.WGTSTP51.W": EIA_SERIES["PET.WGTSTP51.W"],       # PADD 5, West Coast
    "PET.WCESTUS1.W": _weekly_stocks(180_000, 700_000),   # crude outside the SPR: United States
    "PET.WCESTP11.W": _weekly_stocks(3_000, 30_000),
    "PET.WCESTP21.W": _weekly_stocks(35_000, 210_000),
    "PET.WCESTP31.W": _weekly_stocks(80_000, 400_000),
    "PET.WCESTP41.W": _weekly_stocks(5_000, 40_000),
    "PET.WCESTP51.W": _weekly_stocks(20_000, 115_000),
    "PET.W_EPC0_SAX_YCUOK_MBBL.W": _weekly_stocks(3_000, 95_000),   # Cushing, part of PADD 2
    "PET.WCSSTUS1.W": _weekly_stocks(50_000, 800_000),    # the Strategic Petroleum Reserve
}
EIA_STOCK_RULES = SourceRules("eia", {series: spec.rule
                                      for series, spec in EIA_STOCK_SERIES.items()})

# Crude oil and petroleum products together, by the month (OMNI-329): what each
# PADD received from another by pipeline, tanker, barge and rail, and the
# national supply balance. EIA's own monthly surveys, public, in a trace of
# their own for the reason above. ``MXPaPb1`` is a received from b. EIA has no
# series for the three pairs that are missing here, and leaves out a month in
# which some small pairs moved nothing.
EIA_SUPPLY_SERIES: Mapping[str, EIASeries] = {
    "PET.MTTMXP1P21.M": _monthly(0, 80_000),
    "PET.MTTMXP1P31.M": _monthly(0, 300_000),
    "PET.MTTMXP1P51.M": _monthly(0, 15_000),
    "PET.MTTMXP2P11.M": _monthly(0, 60_000),
    "PET.MTTMXP2P31.M": _monthly(0, 250_000),
    "PET.MTTMXP2P41.M": _monthly(0, 150_000),
    "PET.MTTMXP2P51.M": _monthly(0, 5_000),
    "PET.MTTMXP3P11.M": _monthly(0, 15_000),
    "PET.MTTMXP3P21.M": _monthly(0, 300_000),
    "PET.MTTMXP3P41.M": _monthly(0, 35_000),
    "PET.MTTMXP3P51.M": _monthly(0, 50_000),
    "PET.MTTMXP4P21.M": _monthly(0, 80_000),
    "PET.MTTMXP4P31.M": _monthly(0, 15_000),
    "PET.MTTMXP5P11.M": _monthly(0, 5_000),
    "PET.MTTMXP5P21.M": _monthly(0, 40_000),
    "PET.MTTMXP5P31.M": _monthly(0, 40_000),
    "PET.MTTMXP5P41.M": _monthly(0, 15_000),
    "PET.MTTFPUS1.M": _monthly(80_000, 1_300_000),           # field production
    "PET.M_EP00_YNP_NUS_MBBL.M": _monthly(5_000, 100_000),   # biofuel plants, from 2009
    "PET.MTTRPUS1.M": _monthly(150_000, 1_200_000),          # refinery and blender net output
    "PET.MTTRIUS1.M": _monthly(150_000, 1_200_000),          # and their net input
    "PET.MTTIMUS1.M": _monthly(40_000, 900_000),             # imports
    "PET.MTTUA_NUS_1.M": _monthly(-60_000, 80_000),          # EIA's supply adjustment
    "PET.MTTEXUS1.M": _monthly(3_000, 900_000),              # exports
    "PET.MTTSCUS1.M": _monthly(-200_000, 200_000),           # stock change, a build is positive
    "PET.MTTUPUS1.M": _monthly(200_000, 1_200_000),          # product supplied
}
EIA_SUPPLY_RULES = SourceRules("eia", {series: spec.rule
                                       for series, spec in EIA_SUPPLY_SERIES.items()})


class EIAFormatError(ValueError):
    """The bulk file is not shaped as the sensor was written for. Nothing is captured."""


class EIAFetchError(RuntimeError):
    """The bulk file could not be fetched, or what came back is not EIA's file."""


class _Transient(OSError):
    """A failure worth another attempt: a 429 or a 5xx. (Network errors are OSErrors too.)"""


@dataclass(frozen=True)
class EIABulk:
    """A downloaded bulk file: where it is, where it came from, and its digest."""

    path: pathlib.Path
    url: str
    sha256: str
    size: int


def eia_period(raw: object) -> object:
    """The instant a bulk-file period names, or *raw* as sent if it names none.

    EIA states a date (``20220930``), not an instant, and stocks are "as of the
    end of the period". The sensor places a date at midnight Eastern: a choice,
    written down here, not a fact from the source.
    """
    if isinstance(raw, str) and _PERIOD.match(raw):
        try:
            return datetime.datetime(int(raw[:4]), int(raw[4:6]), int(raw[6:]), tzinfo=EASTERN)
        except ValueError:
            return raw
    return raw


def eia_month(raw: object) -> object:
    """The last day of the month a monthly series' period names, or *raw* if it names none.

    A month's total is dated at its end, as a week's figure is at its Friday.
    """
    if isinstance(raw, str) and _MONTH.match(raw):
        try:
            following = (datetime.date(int(raw[:4]), int(raw[4:]), 1)
                         + datetime.timedelta(days=31)).replace(day=1)
        except (ValueError, OverflowError):
            return raw
        return datetime.datetime.combine(following - datetime.timedelta(days=1),
                                         datetime.time(), tzinfo=EASTERN)
    return raw


def eia_published(series: str, period: datetime.datetime,
                  declared: Mapping[str, EIASeries] = EIA_SERIES) -> datetime.datetime:
    """When a value of *series* for *period* is taken to have been out (:class:`EIASeries`)."""
    spec = declared[series]
    day = period.astimezone(EASTERN).date() + datetime.timedelta(days=spec.release_days)
    if spec.release_weekday is not None:
        day += datetime.timedelta(days=(spec.release_weekday - day.weekday()) % 7)
    return datetime.datetime.combine(day, spec.release_at, tzinfo=EASTERN)


def eia_soonest(series: str, period: datetime.datetime,
                declared: Mapping[str, EIASeries] = EIA_SERIES) -> datetime.datetime:
    """The earliest a value of *series* for *period* can have been out (:class:`EIASeries`).

    A lower bound, where :func:`eia_published` is an upper one: a real capture
    may see a Monday's spot price on the Wednesday, a day before the latter.
    """
    spec = declared[series]
    day = period.astimezone(EASTERN).date() + datetime.timedelta(days=spec.soonest_days)
    if spec.soonest_weekday is not None:
        day += datetime.timedelta(days=(spec.soonest_weekday - day.weekday()) % 7)
    return datetime.datetime.combine(day, datetime.time(), tzinfo=EASTERN)


def eia_attribution(updated: Mapping[str, str | None], fetched_at: datetime.datetime) -> str:
    """The acknowledgment EIA's reuse policy asks for, dated by the data's last update."""
    dates = [parse_event_time(value, where="last_updated") for value in updated.values() if value]
    when = max(dates) if dates else fetched_at
    return f"Source: U.S. Energy Information Administration ({when:%b %Y})"


def _instant_or_none(raw: object) -> str | None:
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    try:
        return parse_event_time(raw, where="last_updated").isoformat()
    except ValueError:
        return None


def _lines(stream: IO[bytes]) -> Iterator[tuple[bytes, bool]]:
    """Each line of *stream*, and whether it was whole. One over the limit is skipped."""
    while line := stream.readline(_EIA_MAX_LINE + 1):
        if len(line) <= _EIA_MAX_LINE or line.endswith(b"\n"):
            yield line, True
            continue
        head = line
        while line and not line.endswith(b"\n"):
            line = stream.readline(_EIA_MAX_LINE + 1)
        yield head, False


def _eia_series(series: str, line: bytes) -> tuple[Fetched, str | None]:
    try:
        decoded = json.loads(line)
    except (ValueError, RecursionError):
        raise EIAFormatError(f"{series}: its line is not JSON") from None
    if not isinstance(decoded, dict) or decoded.get("series_id") != series \
            or not isinstance(decoded.get("data"), list):
        raise EIAFormatError(f"{series}: not a series with a list of values")
    period = eia_month if series.endswith(".M") else eia_period
    values = [(period(pair[0]), pair[1]) if isinstance(pair, list) and len(pair) == 2
              else (pair, None) for pair in decoded["data"]]
    return (Fetched(series, decoded.get("units"), values),
            _instant_or_none(decoded.get("last_updated")))


def read_eia_bulk(
    path: pathlib.Path, declared: Collection[str] = EIA_SERIES,
) -> tuple[list[Fetched], dict[str, str | None]]:
    """The declared series in a bulk file, and when the file says each was last updated.

    Streamed: only a declared series' line is decoded, and nothing over the
    limits above is read. Values go to the door as sent; only periods are
    placed in time here (:func:`eia_period`, :func:`eia_month`). A declared series the file lacks
    is simply absent from the result, and the capture says so. *declared* is
    the sensor's own series unless a reader that never writes the trace names
    its own (the landing page's price map, ``sis.site_export.MAP_SERIES``).
    """
    found: dict[str, Fetched] = {}
    updated: dict[str, str | None] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            try:
                info = archive.getinfo(_EIA_MEMBER)
            except KeyError:
                raise EIAFormatError(f"the bulk file has no {_EIA_MEMBER}") from None
            # Only deflate (what EIA ships) or no compression: the other methods
            # decompress a read without bounding its output, so a declared size
            # that lies would be found out only after the memory was gone.
            if info.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
                raise EIAFormatError(f"{_EIA_MEMBER} uses compression method "
                                     f"{info.compress_type}, not deflate")
            if info.file_size > _EIA_MAX_UNZIPPED:
                raise EIAFormatError(f"{_EIA_MEMBER} would unpack to {info.file_size} bytes, "
                                     f"over {_EIA_MAX_UNZIPPED}")
            with archive.open(info) as member:
                for line, whole in _lines(member):
                    if not line.startswith(_SERIES_PREFIX):
                        continue
                    end = line.find(b'"', len(_SERIES_PREFIX))
                    series = line[len(_SERIES_PREFIX):end].decode("ascii", "replace")
                    if end < 0 or series not in declared:
                        continue
                    if not whole:
                        raise EIAFormatError(f"{series}: its line is over {_EIA_MAX_LINE} bytes")
                    if series in found:
                        raise EIAFormatError(f"{series} appears twice")
                    found[series], updated[series] = _eia_series(series, line)
    except (zipfile.BadZipFile, EOFError) as exc:
        raise EIAFormatError(f"the bulk file is not a readable zip archive ({exc})") from None
    return list(found.values()), updated


def _download(session: Any, directory: pathlib.Path) -> EIABulk:
    with session.get(EIA_BULK_URL, stream=True, timeout=_http_timeout()) as response:
        status = int(response.status_code)
        if status == 429 or status >= 500:
            raise _Transient(f"HTTP {status}")
        if status != 200:
            raise EIAFetchError(f"HTTP {status} for {EIA_BULK_URL}")
        url = str(response.url)
        if not url.startswith(_EIA_HOSTS):
            raise EIAFetchError("the bulk file was redirected off EIA's hosts")
        declared = str(response.headers.get("Content-Length", ""))
        if declared.isdigit() and int(declared) > _EIA_MAX_ZIPPED:
            raise EIAFetchError(f"the bulk file is {declared} bytes, over {_EIA_MAX_ZIPPED}")
        digest, size = hashlib.sha256(), 0
        path = directory / "PET.zip"
        try:
            out = open(path, "wb")
        except OSError as exc:      # here, not EIA's: not worth another download
            raise EIAFetchError(f"cannot write the download: {exc.strerror}") from exc
        with out:
            for chunk in response.iter_content(chunk_size=1 << 20):
                size += len(chunk)
                if size > _EIA_MAX_ZIPPED:
                    raise EIAFetchError(f"the bulk file is over {_EIA_MAX_ZIPPED} bytes")
                digest.update(chunk)
                try:
                    out.write(chunk)
                except OSError as exc:
                    raise EIAFetchError(f"cannot write the download: {exc.strerror}") from exc
    return EIABulk(path, url, digest.hexdigest(), size)


def fetch_eia_bulk(directory: pathlib.Path, *, session: Any = None, attempts: int = 3,
                   sleep: Callable[[float], None] = time.sleep) -> EIABulk:
    """Download the bulk file into *directory*, retrying what may pass on its own.

    A dropped connection, a timeout, a 429 or a 5xx is tried again after 2 s,
    then 4 s. Anything else fails at once: a 404, a redirect off EIA's hosts, a
    file over the size limit or a local disk that will not take it will not
    improve by waiting.
    """
    transient: tuple[type[BaseException], ...] = (ConnectionError, TimeoutError, _Transient)
    try:
        import requests

        transient += (requests.ConnectionError, requests.Timeout,
                      requests.exceptions.ChunkedEncodingError)
    except ImportError:             # only a test's fake session gets this far without it
        if session is None:
            raise
    if session is None:
        session = requests.Session()
    for attempt in range(1, attempts + 1):
        try:
            return _download(session, directory)
        except transient as exc:
            if attempt == attempts:
                raise EIAFetchError(f"the EIA bulk file failed {attempts} times; last: "
                                    f"{type(exc).__name__}: {str(exc)[:160]}") from exc
            sleep(2.0 ** attempt)
    raise EIAFetchError("no attempt was made")


class SharedBulk:
    """One download of the bulk file for several captures: a ``fetch`` for :class:`EIASensor`.

    The file stays in *directory*, which must outlive the captures.
    """

    def __init__(self, directory: pathlib.Path,
                 fetch: Callable[[pathlib.Path], EIABulk] = fetch_eia_bulk) -> None:
        self._directory, self._fetch = directory, fetch
        self._bulk: EIABulk | None = None

    def __call__(self, _: pathlib.Path) -> EIABulk:
        if self._bulk is None:
            self._bulk = self._fetch(self._directory)
        return self._bulk


class EIASensor:
    """EIA's weekly petroleum data (OMNI-33): captured from the bulk file, read from the trace.

    Two steps on purpose. :meth:`capture` fetches once and appends what is new
    or changed (``scripts/capture_sensor.py``). :meth:`read` answers from the
    trace alone, through the door again, so a read never waits on a download
    and a replay sees exactly what a live read saw. Nothing captured yet reads
    as nothing: an empty answer, like a week with no release, not an error.

    A read shows readings, and a reading cannot say "withdrawn": a value EIA
    later blanks stays readable as the vintage it was. :meth:`absent` shows the
    blanking, a stated absence with its own ``known_at``, so whoever builds an
    as-of view (OMNI-35) takes both. A period EIA stops sending altogether is
    counted as ``vanished`` in its capture.

    A trace holds the series it is declared with: *series* is the models' own
    unless a caller names others with their own trace (:data:`EIA_STOCK_SERIES`
    in :data:`EIA_STOCKS_TRACE`, :data:`EIA_SUPPLY_SERIES` in :data:`EIA_SUPPLY_TRACE`).
    """

    def __init__(self, trace: pathlib.Path = EIA_TRACE, *,
                 series: Mapping[str, EIASeries] = EIA_SERIES,
                 fetch: Callable[[pathlib.Path], EIABulk] = fetch_eia_bulk,
                 clock: Clock | None = None) -> None:
        self.trace = sensor_trace.writable(trace)
        self._series = series
        self._rules = SourceRules("eia", {name: spec.rule for name, spec in series.items()},
                                  licensed=frozenset(name for name, spec in series.items()
                                                     if not spec.redistributable))
        self._fetch = fetch
        self._clock = clock or WallClock()

    def capture(self) -> sensor_trace.CaptureReport:
        """Fetch the bulk file once, and append to the trace what is new or changed."""
        with tempfile.TemporaryDirectory(prefix="sis-eia-") as scratch:
            bulk = self._fetch(pathlib.Path(scratch))
            fetched, updated = read_eia_bulk(bulk.path, self._series)

        def block(prior: list[dict[str, Any]]) -> list[dict[str, Any]]:
            # Stamped under the trace's lock, after the download: a later stamp
            # is still an upper bound on when the values were known, and two
            # captures at once then append in the order they were stamped. An
            # earlier stamp that reached the lock second was refused as if the
            # clock had gone back (OMNI-160).
            fetched_at = self._clock.now()
            stamp = fetched_at.astimezone(datetime.UTC)
            provenance = {"url": bulk.url, "sha256": bulk.sha256, "bytes": bulk.size,
                          "member": _EIA_MEMBER, "last_updated": updated,
                          "attribution": eia_attribution(updated, fetched_at)}
            return sensor_trace.capture_lines(
                prior, fetched, self._rules,
                capture=f"eia-{stamp:%Y%m%dT%H%M%S.%fZ}-{bulk.sha256[:8]}",
                fetched_at=fetched_at,
                published=lambda name, period: eia_published(name, period, self._series),
                provenance=provenance)

        return sensor_trace.CaptureReport.of(sensor_trace.append(self.trace, block))

    def read(
        self, start: datetime.datetime, end: datetime.datetime, *, by: TimeAxis,
    ) -> list[Reading]:
        readings, _ = sensor_trace.read_back(sensor_trace.load(self.trace), self._rules)
        return SimSensor(readings).read(start, end, by=by)

    def absent(
        self, start: datetime.datetime, end: datetime.datetime, *, by: TimeAxis,
    ) -> list[Absent]:
        """The periods EIA stated no value for, whose time on *by* is in ``[start, end)``.

        Ordered as :meth:`read` orders readings. A value EIA published and later
        blanked appears in :meth:`read` at its first ``known_at`` and here at
        the later one: after that, there is no value.
        """
        _, absent = sensor_trace.read_back(sensor_trace.load(self.trace), self._rules)
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("EIASensor.absent: a window needs timezones, as the trace has")
        other = TimeAxis.EVENT if by is TimeAxis.KNOWN else TimeAxis.KNOWN

        def at(item: Absent, axis: TimeAxis) -> datetime.datetime:
            return item.known_at if axis is TimeAxis.KNOWN else item.event_time
        return sorted((item for item in absent if start <= at(item, by) < end),
                      key=lambda item: (at(item, by), at(item, other), item.source, item.series))


# --------------------------------------------------------------------------
# Sensor discovery: proposals in Jira, and the web (OMNI-323)
# --------------------------------------------------------------------------

# A label naming one proposed source: the dedup key, read back from Jira's own
# fields, so no body is parsed. Source ids are lower-case words (see
# sis.sensor_sources.valid_source_id), which Jira accepts as labels.
SOURCE_LABEL_PREFIX = "sensor-source-"
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{1,9}")
_LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")


def _adf_doc(text: str) -> dict[str, Any]:
    """*text* as an Atlassian Document Format body: one node per line. Pure.

    ``## `` starts a heading, ``- [ ] `` an unticked task (the licence
    checklist), ``- `` a bullet; ``**...**`` around a whole line makes it
    bold. Every other line is a paragraph of plain text: nothing in *text* is
    read as markup beyond these line prefixes, so an outsider's words quoted
    in it stay words.
    """
    content: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    bullets: list[dict[str, Any]] = []

    def run(line: str) -> list[dict[str, Any]]:
        # Jira refuses an empty text node (HTTP 400): an empty line gives none.
        if len(line) > 4 and line.startswith("**") and line.endswith("**") \
                and line[2:-2].strip():
            return [{"type": "text", "text": line[2:-2], "marks": [{"type": "strong"}]}]
        return [{"type": "text", "text": line}] if line.strip() else []

    def flush() -> None:
        if tasks:
            content.append({"type": "taskList", "attrs": {"localId": f"tl{len(content)}"},
                            "content": list(tasks)})
            tasks.clear()
        if bullets:
            content.append({"type": "bulletList", "content": list(bullets)})
            bullets.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("- [ ] "):
            if bullets:
                flush()
            tasks.append({"type": "taskItem",
                          "attrs": {"localId": f"t{len(content)}-{len(tasks)}", "state": "TODO"},
                          "content": run(line[6:])})
            continue
        if line.startswith("- "):
            if tasks:
                flush()
            bullets.append({"type": "listItem",
                            "content": [{"type": "paragraph", "content": run(line[2:])}]})
            continue
        flush()
        if not line.strip():
            continue
        if line.startswith("## "):
            content.append({"type": "heading", "attrs": {"level": 2}, "content": run(line[3:])})
        else:
            content.append({"type": "paragraph", "content": run(line)})
    flush()
    return {"type": "doc", "version": 1, "content": content}


class JiraProposalTracker:
    """Files sensor-source proposals in a Jira project of their own (OMNI-323)."""

    def __init__(self, settings: AtlassianSettings, telemetry: InMemoryTelemetry, *,
                 assignee: str | None = None, http: Any | None = None) -> None:
        self._s = settings
        self._tel = telemetry
        self._assignee = assignee
        self._http = http if http is not None else _session(settings.email, settings.api_token)

    def _api(self, path: str) -> str:
        return f"{self._s.base_url}/rest/api/3{path}"

    @staticmethod
    def _check(project: str, labels: Sequence[str]) -> None:
        if not _PROJECT_KEY.fullmatch(project):
            raise ValueError(f"not a Jira project key: {project!r}")
        bad = [label for label in labels if not _LABEL.fullmatch(label)]
        if bad:
            raise ValueError(f"not a Jira label: {bad[0]!r}")

    def proposals(self, project: str, label: str) -> list[Proposal]:
        self._check(project, [label])
        body: dict[str, Any] = {"jql": f'project = "{project}" AND labels = "{label}"',
                                "fields": ["summary", "labels"], "maxResults": 100}
        out: list[Proposal] = []
        for _ in range(_MAX_PAGES):
            data = _json(self._http.post(self._api("/search/jql"), json=body))
            for issue in data.get("issues", []):
                fields = issue.get("fields", {})
                ids = tuple(str(x)[len(SOURCE_LABEL_PREFIX):] for x in fields.get("labels", [])
                            if str(x).startswith(SOURCE_LABEL_PREFIX))
                out.append(Proposal(key=str(issue["key"]),
                                    summary=str(fields.get("summary", "")), source_ids=ids))
            token = data.get("nextPageToken")
            if not token or data.get("isLast"):
                return out
            body["nextPageToken"] = token
        raise RuntimeError(f"more than {_MAX_PAGES} pages of {project} proposals")

    def file_proposal(self, project: str, summary: str, body: str, *,
                      labels: Sequence[str], source_ids: Sequence[str]) -> Proposal:
        all_labels = [*labels, *(SOURCE_LABEL_PREFIX + s for s in source_ids)]
        self._check(project, all_labels)
        fields: dict[str, Any] = {
            "project": {"key": project}, "summary": summary[:250],
            "issuetype": {"name": IssueType.STORY.value},
            "description": _adf_doc(body), "labels": all_labels}
        if self._assignee:
            fields["assignee"] = {"accountId": self._assignee}
        data = _json(self._http.post(self._api("/issue"), json={"fields": fields}))
        key = str(data["key"])
        self._tel.emit("sensor_proposal.filed", issue_id=key, sources=list(source_ids))
        return Proposal(key=key, summary=summary, source_ids=tuple(source_ids))

    def comment(self, key: str, body: str) -> None:
        if not _JIRA_KEY.fullmatch(key):
            raise ValueError(f"not a valid Jira issue key: {key!r}")
        self._http.post(self._api(f"/issue/{key}/comment"),
                        json={"body": _adf_doc(body)}).raise_for_status()
        self._tel.emit("sensor_proposal.commented", issue_id=key)


# Pages the researcher may read: documentation and licence pages, as text. A
# data file (CSV, JSON, a spreadsheet, an archive) is refused, so before a
# human approves a source none of its data can be read this way.
_TEXT_TYPES = ("text/html", "text/plain", "application/xhtml+xml")
MAX_PAGE_BYTES = 2_000_000


def page_text(raw: str, content_type: str) -> str:
    """A fetched page as the words a reader sees. Pure."""
    if content_type.startswith("text/plain"):
        return " ".join(raw.split())
    from sis.sensor_sources import licence_text  # the same reduction the digest covers

    return licence_text(raw)


# Redirects are followed by hand, one checked hop at a time.
MAX_REDIRECTS = 5
FETCH_DEADLINE_S = 60.0


def _global_host(host: str, resolve: Callable[[str], Sequence[str]]) -> None:
    """Raise PageRefused unless *host* is a name whose every address is public."""
    import ipaddress

    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise PageRefused(f"{host}: an address, not a host name")
    try:
        addresses = list(resolve(host))
    except OSError as exc:
        raise PageRefused(f"{host}: does not resolve ({exc})") from exc
    if not addresses:
        raise PageRefused(f"{host}: does not resolve")
    for raw in addresses:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
        if not ip.is_global:
            raise PageRefused(f"{host}: resolves to a non-public address ({ip})")


def _resolve(host: str) -> list[str]:
    import socket

    return sorted({str(info[4][0]) for info in socket.getaddrinfo(host, 443,
                                                                   type=socket.SOCK_STREAM)})


def safe_url(url: str, resolve: Callable[[str], Sequence[str]] = _resolve) -> str:
    """*url* if it is plain https to a public host name, else raise PageRefused."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise PageRefused(f"{url}: only https pages are fetched")
    if parsed.username is not None or parsed.password is not None:
        raise PageRefused(f"{url}: a URL with credentials in it is refused")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PageRefused(f"{url}: not a valid port") from exc
    if port not in (None, 443):
        raise PageRefused(f"{url}: only the https port is fetched")
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise PageRefused(f"{url!r}: control characters or spaces in the URL")
    _global_host(parsed.hostname, resolve)
    return url


def _media_type(header: str) -> str:
    return header.split(";", 1)[0].strip().lower()


def _short_reads(response: Any) -> Iterator[bytes]:
    """The body as it arrives: each read returns what the socket has, so the
    deadline is checked after every short read, not only after a full 64 KB
    a trickling server may take hours to send. A response without a raw
    stream (a test double) falls back to ``iter_content``."""
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    if not callable(read1):
        yield from response.iter_content(65536)
        return
    while True:
        chunk = read1(65536)
        if not chunk:
            return
        yield bytes(chunk)


def _https_get(session: Any, url: str, max_bytes: int, kinds: tuple[str, ...],
               refusal: str, *, check: Callable[[str], object] | None = None,
               resolve: Callable[[str], Sequence[str]] = _resolve,
               clock: Callable[[], float] = time.monotonic) -> tuple[str, str]:
    """GET *url* over https only: (body as text, media type). Raises PageRefused.

    Every hop, the first and each redirect, must be plain https to a public
    host name (:func:`safe_url`) and pass *check* (a source's approved hosts)
    before it is sent. The body is read raw (no transfer decoding), capped at
    *max_bytes* and :data:`FETCH_DEADLINE_S` in total. Transport and charset
    failures are refusals too, so one bad page never crashes a run.
    """
    import requests
    import urllib3

    started = clock()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        safe_url(current, resolve)
        if check is not None:
            check(current)
        try:
            response = session.get(current, timeout=_http_timeout(), stream=True,
                                   allow_redirects=False,
                                   headers={"Accept-Encoding": "identity"})
        except requests.RequestException as exc:
            raise PageRefused(f"{current}: {type(exc).__name__}") from exc
        try:
            if 300 <= response.status_code < 400 and response.headers.get("Location"):
                current = urllib.parse.urljoin(current, str(response.headers["Location"]))
                continue
            if response.status_code >= 400:
                raise PageRefused(f"{current}: HTTP {response.status_code}")
            coding = str(response.headers.get("Content-Encoding", "identity")).strip().lower()
            if coding not in ("", "identity"):
                raise PageRefused(f"{current}: sent {coding[:20]!r} encoding, not identity")
            kind = _media_type(str(response.headers.get("Content-Type", "")))
            if kind not in kinds:
                raise PageRefused(f"{current}: this content type {refusal}")
            chunks: list[bytes] = []
            size = 0
            try:
                for chunk in _short_reads(response):
                    size += len(chunk)
                    if size > max_bytes:
                        raise PageRefused(f"{current}: larger than {max_bytes} bytes")
                    if clock() - started > FETCH_DEADLINE_S:
                        raise PageRefused(f"{current}: slower than {FETCH_DEADLINE_S:.0f}s")
                    chunks.append(chunk)
            except (requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
                raise PageRefused(f"{current}: {type(exc).__name__}") from exc
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
        encoding = getattr(response, "encoding", None) or "utf-8"
        try:
            return b"".join(chunks).decode(encoding, errors="replace"), kind
        except LookupError:
            return b"".join(chunks).decode("utf-8", errors="replace"), kind
    raise PageRefused(f"{url}: more than {MAX_REDIRECTS} redirects")


# What the scout may read from an approved source: text data, never a binary.
_DATA_TYPES = (*_TEXT_TYPES, "text/csv", "application/json", "application/xml", "text/xml")
MAX_DATA_BYTES = 20_000_000


def _web_session(agent: str) -> Any:
    import requests

    session = requests.Session()
    session.trust_env = False          # no proxy or netrc from the environment
    session.headers.update({"User-Agent": agent})
    return session


class HttpWebFetch:
    """Fetches text pages over https for the researcher; refuses anything else."""

    def __init__(self, session: Any | None = None, *, max_bytes: int = MAX_PAGE_BYTES,
                 resolve: Callable[[str], Sequence[str]] = _resolve) -> None:
        self._s = session if session is not None else _web_session("omnibase-sensor-research/1")
        self._max = max_bytes
        self._resolve = resolve

    def fetch(self, url: str) -> WebPage:
        text, kind = _https_get(self._s, url, self._max, _TEXT_TYPES,
                                "is not a text page (data is read only from approved sources)",
                                resolve=self._resolve)
        return WebPage(url=url, text=page_text(text, kind), content_type=kind)


class HttpDataFetch:
    """Fetches an approved source's pages over https as they were sent (OMNI-324).

    Callable as ``fetch(url) -> str``. Use it only behind
    :class:`sis.sensor_sources.GatedFetch`, which refuses any source a human
    has not approved and any URL off its hosts.
    """

    def __init__(self, session: Any | None = None, *, max_bytes: int = MAX_DATA_BYTES,
                 resolve: Callable[[str], Sequence[str]] = _resolve) -> None:
        self._s = session if session is not None else _web_session("omnibase-sensor-scout/1")
        self._max = max_bytes
        self._resolve = resolve

    def __call__(self, url: str) -> str:
        return self.fetch_checked(url, None)

    def fetch_checked(self, url: str, check: Callable[[str], object] | None) -> str:
        """Fetch *url*, every hop (redirects too) passing *check* before it is sent."""
        return _https_get(self._s, url, self._max, _DATA_TYPES, "is not a text data file",
                          check=check, resolve=self._resolve)[0]


# Anthropic's server-side web search, the basic variant every current model
# takes. Billed per search on top of tokens (see sis.cost.WEB_SEARCH_USD).
_ANTHROPIC_SEARCH_TOOL = "web_search_20250305"


def _field(obj: Any, name: str) -> Any:
    """An attribute or a key, whichever *obj* has: SDK objects and plain dicts alike."""
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


class AnthropicWebSearch:
    """Web search through Anthropic's server-side search tool, one search per call.

    Behind the :class:`~sis.ports.WebResearch` port like any other search API,
    so another provider's search can replace it. One small request asks the
    model to run exactly the given query; the hits are read from the search
    result blocks, not from the model's text. The cost is the request's tokens
    plus the search fee.
    """

    def __init__(self, model: str, fetcher: HttpWebFetch | None = None,
                 client: Any | None = None) -> None:
        from sis.cost import price

        price(model)   # an unpriced model is refused before any call (L25)
        self.model = model
        self._fetch = fetcher or HttpWebFetch()
        self._client = client

    def _messages(self) -> Any:
        if self._client is None:
            import anthropic

            from sis import llm

            self._client = llm._anthropic(anthropic)
        return self._client.messages

    def search(self, query: str, *, limit: int) -> SearchResult:
        """One search, billed fail-closed.

        No SDK retries (a retry would be a second billed search), a bounded
        timeout, and a call lost after sending raises :class:`~sis.llm.LLMCallFailed`
        charged :func:`sis.cost.search_worst_usd`. A reply whose token counts
        cannot price it is charged that worst case too. Searches are counted from
        the usage and from the result blocks, whichever says more.
        """
        from sis import cost, llm

        worst = cost.search_worst_usd(self.model)
        request: dict[str, Any] = dict(
            model=self.model, max_tokens=cost.SEARCH_OUTPUT_TOKENS,
            tools=[{"type": _ANTHROPIC_SEARCH_TOOL, "name": "web_search", "max_uses": 1}],
            messages=[{"role": "user", "content": (
                "Run one web search for exactly this query and then reply 'done':\n"
                + json.dumps(query))}])
        messages = self._messages()
        with_options = getattr(messages, "with_options", None)
        if callable(with_options):
            messages = with_options(max_retries=0, timeout=_http_timeout() * 4)
        try:
            message = messages.create(**request)
        except Exception as exc:
            if llm.refused_before_billing(exc):
                raise
            raise llm.LLMCallFailed(
                f"the search call failed after it was sent ({type(exc).__name__}); charged "
                f"its worst case, ${worst:.4f}", cost_usd=worst, model=self.model) from exc
        blocks = [b for b in getattr(message, "content", []) or []
                  if _field(b, "type") == "web_search_tool_result"]
        usage = getattr(message, "usage", None)
        counted = int(_field(_field(usage, "server_tool_use"), "web_search_requests") or 0)
        searches = max(counted, len(blocks))
        tokens = llm.TokenUsage.from_anthropic(usage) if usage is not None else None
        if tokens is None or llm.unmetered(tokens, answered=True):
            spent = worst
        else:
            spent = cost.cost_from_usage(usage, self.model) + searches * cost.WEB_SEARCH_USD
        hits: list[SearchHit] = []
        for block in blocks:
            results = _field(block, "content")
            if not isinstance(results, list):      # an error object, not a list
                continue
            for item in results:
                url = str(_field(item, "url") or "")
                if url.startswith("https://"):
                    hits.append(SearchHit(title=str(_field(item, "title") or ""), url=url,
                                          snippet=str(_field(item, "page_age") or "")))
        return SearchResult(tuple(hits[:limit]), spent)

    def fetch(self, url: str) -> WebPage:
        return self._fetch.fetch(url)


def make_proposal_tracker(settings: Settings, telemetry: InMemoryTelemetry) -> JiraProposalTracker:
    """The Jira tracker sensor proposals are filed in (``discovery.proposal_assignee``)."""
    assignee = config.get("discovery.proposal_assignee")
    return JiraProposalTracker(settings.require_atlassian(), telemetry,
                               assignee=str(assignee) if assignee else None)


def make_real_adapters(
    settings: Settings, telemetry: InMemoryTelemetry
) -> tuple[Any, Any, Any, Any]:
    """Build (DocumentStore, WorkTracker, VersionControl, Cloud) from settings."""
    atlassian = settings.require_atlassian()
    github = settings.require_github()
    return (
        ConfluenceDocumentStore(atlassian, telemetry),
        JiraWorkTracker(atlassian, telemetry),
        GitHubVersionControl(github, telemetry),
        RealCloud(telemetry),
    )
