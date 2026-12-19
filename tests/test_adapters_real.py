"""Tests for the real REST adapters that don't need a live tenant or `requests`.

The `requests`-backed session is built lazily (`_session`), so these construct
the adapter without `__init__` and inject a fake HTTP client. This verifies the
wire behaviour (endpoints, request bodies, parsing) with recorded responses.
"""

import base64
from typing import Any

import pytest

from sis.adapters import InMemoryTelemetry
from sis.adapters_real import (
    DEFAULT_HTTP_TIMEOUT,
    ConfluenceDocumentStore,
    GitHubVersionControl,
    JiraWorkTracker,
    RealCloud,
    _http_timeout,
    _TimeoutHTTP,
)
from sis.ports import Cloud, IssueStatus, PullRequestNotFound, RequiresHumanApproval
from sis.settings import AtlassianSettings, GitHubSettings


class _Resp:
    def __init__(self, payload: dict[str, Any], status_code: int = 200,
                 text: str = "") -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeHttp:
    """Records calls; returns canned responses for the search POST and issue GETs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    def post(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("POST", url, json))
        return _Resp({"issues": [{"key": "SD-2"}, {"key": "SD-3"}]})

    def get(self, url: str, params: Any = None) -> _Resp:
        self.calls.append(("GET", url, params))
        key = url.rsplit("/", 1)[-1]
        return _Resp({
            "key": key,
            "fields": {"summary": f"summary of {key}",
                       "status": {"name": "To Do"},
                       "issuetype": {"name": "Story"}},
        })


def _tracker() -> tuple[JiraWorkTracker, _FakeHttp]:
    jt = object.__new__(JiraWorkTracker)  # bypass __init__ (which builds a requests session)
    jt._s = AtlassianSettings(base_url="https://x.atlassian.net", email="a@b.c",
                              api_token="tok", jira_project="SD")
    jt._tel = InMemoryTelemetry()
    http = _FakeHttp()
    jt._http = http
    return jt, http


def test_children_uses_enhanced_search_endpoint() -> None:
    jt, http = _tracker()
    issues = jt.children("SD-1")

    # H2 regression: must POST to /search/jql (not the removed GET /search).
    post_calls = [c for c in http.calls if c[0] == "POST"]
    assert len(post_calls) == 1
    _, url, body = post_calls[0]
    assert url.endswith("/rest/api/3/search/jql")
    assert body["jql"] == 'parent = "SD-1"'

    # Keys resolved to full issues via get_issue().
    assert [i.id for i in issues] == ["SD-2", "SD-3"]
    assert issues[0].status is IssueStatus.TODO
    assert issues[0].summary == "summary of SD-2"


def test_children_rejects_a_parent_that_is_not_an_issue_key() -> None:
    # /search/jql takes JQL as a string with no parameter binding, and children()
    # interpolates the parent key straight into it. Today's callers only pass
    # internal keys — but that is a property of the callers, not an enforced one,
    # and Confluence intake exists precisely to let outside text into the org.
    # Validate at the boundary, and before any request goes out.
    jt, http = _tracker()
    with pytest.raises(ValueError, match="not a valid Jira issue key"):
        jt.children('SD-1" OR project = "SECRET')
    assert http.calls == []


def test_transition_survives_a_failed_comment() -> None:
    # Regression (2026-07-28 minor list): the comment POST was chained onto the
    # transition with raise_for_status(), so a 500 on the *comment* raised after
    # the transition had already been applied — and could not be undone. The
    # caller saw the whole transition fail and retried, but the issue had moved,
    # so the retry found no matching transition and hard-failed the cycle. An
    # audit note must never cost the state change it annotates.
    jt, http = _tracker()

    def _post(url: str, json: Any = None) -> _Resp:
        http.calls.append(("POST", url, json))
        if url.endswith("/comment"):
            raise RuntimeError("Jira 500 on comment")
        return _Resp({})

    def _get(url: str, params: Any = None) -> _Resp:
        http.calls.append(("GET", url, params))
        if url.endswith("/transitions"):
            return _Resp({"transitions": [{"id": "31", "to": {"name": "In Progress"}}]})
        return _Resp({"key": "SD-1",
                      "fields": {"summary": "s", "status": {"name": "In Progress"},
                                 "issuetype": {"name": "Story"}}})

    http.post = _post  # type: ignore[method-assign]
    http.get = _get  # type: ignore[method-assign]

    issue = jt.transition("SD-1", IssueStatus.IN_PROGRESS, comment="picked up")

    # The state change stands, and the lost comment is visible in telemetry
    # rather than silently swallowed.
    assert issue.status is IssueStatus.IN_PROGRESS
    emitted = [e["event"] for e in jt._tel.events()]
    assert "issue.comment_failed" in emitted
    assert "issue.transition" in emitted


def test_children_handles_empty_result() -> None:
    jt, http = _tracker()

    def _empty_post(url: str, json: Any = None) -> _Resp:
        http.calls.append(("POST", url, json))
        return _Resp({"issues": []})

    http.post = _empty_post  # type: ignore[method-assign]
    assert jt.children("SD-9") == []


class _FakeGitHub:
    """Serves a PR GET and a Contents GET (the file at the PR head ref)."""

    def __init__(self, artifact: str) -> None:
        self._artifact = artifact
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, url: str, params: Any = None) -> _Resp:
        self.calls.append(("GET", url, params))
        if "/pulls/" in url:
            return _Resp({"number": 7, "head": {"ref": "feature/story-3"},
                          "title": "Optimise target", "merged": False})
        if "/contents/" in url:
            encoded = base64.b64encode(self._artifact.encode()).decode()
            return _Resp({"content": encoded})
        return _Resp({}, status_code=404)


def _github() -> tuple[GitHubVersionControl, _FakeGitHub]:
    gh = object.__new__(GitHubVersionControl)  # bypass __init__ (builds a session)
    gh._s = GitHubSettings(token="tok", owner="o", repo="r")
    gh._tel = InMemoryTelemetry()
    http = _FakeGitHub("OPTIMISED SOURCE")
    gh._http = http
    return gh, http


def test_get_pr_populates_artifact_from_head_ref() -> None:
    gh, http = _github()
    pr = gh.get_pr("7", path="runtime/sort_target.py")

    # H2 regression: GitHub's PR API doesn't carry file contents, so get_pr must
    # fetch the candidate from the head ref — otherwise QA re-validates an empty
    # artifact and rejects every real cycle.
    assert pr.artifact == "OPTIMISED SOURCE"
    assert pr.branch == "feature/story-3"

    content_calls = [c for c in http.calls if "/contents/" in c[1]]
    assert len(content_calls) == 1
    _, url, params = content_calls[0]
    # The caller's file (OMNI-51) — this used to be runtime/target.py whatever
    # the contract, so a sort PR was re-validated from the divisor-sum file.
    assert url.endswith("/contents/runtime/sort_target.py")
    assert params == {"ref": "feature/story-3"}  # at the PR head, not main
    assert pr.path == "runtime/sort_target.py"


def test_get_pr_without_a_path_fetches_no_file() -> None:
    # The merge watcher polls for status only; a content fetch per poll would
    # be a wasted API call while a human takes hours to review.
    gh, http = _github()
    pr = gh.get_pr("7", path=None)
    assert pr.artifact == "" and pr.path == ""
    assert not [c for c in http.calls if "/contents/" in c[1]]


def test_get_pr_artifact_empty_when_file_absent() -> None:
    gh, http = _github()

    def _no_file(url: str, params: Any = None) -> _Resp:
        http.calls.append(("GET", url, params))
        if "/pulls/" in url:
            return _Resp({"number": 7, "head": {"ref": "feature/x"},
                          "title": "t", "merged": False})
        return _Resp({}, status_code=404)  # contents missing

    http.get = _no_file  # type: ignore[method-assign]
    # A 404 on the file must not raise — artifact is simply empty.
    assert gh.get_pr("7", path="runtime/target.py").artifact == ""


@pytest.mark.parametrize(("state", "merged", "closed"), [
    ("open", False, False), ("closed", False, True), ("closed", True, True)])
def test_get_pr_reports_whether_a_human_closed_it(
    state: str, merged: bool, closed: bool
) -> None:
    # OMNI-57: a declined PR used to read exactly like one still under review.
    gh, http = _github()
    http.get = lambda url, params=None: _Resp(  # type: ignore[method-assign]
        {"number": 7, "head": {"ref": "f"}, "title": "t", "state": state, "merged": merged})
    pr = gh.get_pr("7", path=None)
    assert (pr.merged, pr.closed) == (merged, closed)


def test_a_pr_github_does_not_have_is_not_found() -> None:
    # OMNI-126: a remembered PR can outlive the PR; only a definite 404 says so.
    gh, http = _github()
    http.get = lambda url, params=None: _Resp({}, status_code=404)  # type: ignore[method-assign]
    with pytest.raises(PullRequestNotFound, match="o/r has no PR #11"):
        gh.get_pr("11", path=None)


def test_an_outage_is_not_mistaken_for_a_missing_pr() -> None:
    # Anything but a 404 says nothing about the PR. Reading it as "gone" would
    # release a remembered hold during an outage, and the duplicate follows.
    class _Down(_Resp):
        def raise_for_status(self) -> None:
            raise RuntimeError("502 Bad Gateway")

    gh, http = _github()
    http.get = lambda url, params=None: _Down({}, status_code=502)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="502"):
        gh.get_pr("11", path=None)


class _ClosingGitHub:
    """Serves a PR GET and records the close PATCH and the comment POST."""

    def __init__(self, *, branch: str = "feature/story-3", state: str = "open",
                 comment_fails: bool = False) -> None:
        self.branch, self.state, self.comment_fails = branch, state, comment_fails
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, url: str, params: Any = None) -> _Resp:
        self.calls.append(("GET", url, params))
        return _Resp({"number": 7, "head": {"ref": self.branch}, "title": "t",
                      "state": self.state, "merged": False})

    def patch(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("PATCH", url, json))
        self.state = "closed"
        return _Resp({})

    def post(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("POST", url, json))
        if self.comment_fails:
            raise RuntimeError("GitHub 500 on comment")
        return _Resp({})


def _closing(**kw: Any) -> tuple[GitHubVersionControl, _ClosingGitHub]:
    gh, _ = _github()
    http = _ClosingGitHub(**kw)
    gh._http = http  # type: ignore[assignment]
    return gh, http


def test_close_pr_closes_without_merging_and_says_why() -> None:
    # OMNI-70 (L22): a cycle that did not verify its PR closes it.
    gh, http = _closing()
    pr = gh.close_pr("7", comment="QA rejected it: acceptance tests failed")

    assert pr.closed and not pr.merged
    writes = [(verb, url.rsplit("/repos/o/r", 1)[-1], body)
              for verb, url, body in http.calls if verb != "GET"]
    assert ("PATCH", "/pulls/7", {"state": "closed"}) in writes
    assert ("POST", "/issues/7/comments",
            {"body": "QA rejected it: acceptance tests failed"}) in writes
    assert not [c for c in http.calls if "/merge" in c[1]], "never a merge"


def test_close_pr_refuses_a_pr_that_is_not_the_loops() -> None:
    # A human's PR is theirs to decide, whatever a cycle concluded.
    gh, http = _closing(branch="docs/readme")
    with pytest.raises(RequiresHumanApproval, match="docs/readme"):
        gh.close_pr("7", comment="x")
    assert [c[0] for c in http.calls] == ["GET"]


def test_close_pr_leaves_a_decided_pr_alone() -> None:
    gh, http = _closing(state="closed")
    assert gh.close_pr("7", comment="x").closed
    assert [c[0] for c in http.calls] == ["GET"]


def test_close_pr_survives_a_failed_comment() -> None:
    # As with a Jira transition: the note must not cost the state change.
    gh, http = _closing(comment_fails=True)
    assert gh.close_pr("7", comment="x").closed
    assert http.state == "closed"
    assert "pr.comment_failed" in [e["event"] for e in gh._tel.events()]


def test_live_target_source_reads_the_base_branch() -> None:
    # A cycle following a merge must start from the merged target, so
    # live_target_source fetches the file at the default base (main), not a
    # feature ref — otherwise it would keep re-proposing the stale source.
    gh, http = _github()
    gh._s = GitHubSettings(token="tok", owner="o", repo="r", default_base="main")

    assert gh.live_target_source("runtime/sort_target.py") == "OPTIMISED SOURCE"

    content_calls = [c for c in http.calls if "/contents/" in c[1]]
    assert len(content_calls) == 1
    _, url, params = content_calls[0]
    assert url.endswith("/contents/runtime/sort_target.py")  # the contract's file
    assert params == {"ref": "main"}  # the live base, not a feature branch


def test_live_target_source_empty_when_base_has_no_target() -> None:
    gh, _ = _github()

    def _no_file(url: str, params: Any = None) -> _Resp:
        return _Resp({}, status_code=404)

    gh._http.get = _no_file  # type: ignore[method-assign]
    # No target on the base yet (first cycle) — empty, so the SWE uses the local file.
    assert gh.live_target_source("runtime/target.py") == ""


@pytest.mark.parametrize("branch", ["main", "develop", "staging"])
def test_github_refuses_direct_writes_to_protected_base_branches(branch: str) -> None:
    gh, http = _github()
    gh._s = GitHubSettings(token="tok", owner="o", repo="r", default_base="staging")
    with pytest.raises(RequiresHumanApproval, match="protected base branch"):
        gh.create_branch(branch)
    with pytest.raises(RequiresHumanApproval, match="protected base branch"):
        gh.commit(branch, "nope")
    with pytest.raises(RequiresHumanApproval, match="protected base branch"):
        gh.write_file(branch, "runtime/target.py", "x = 1\n", "nope")
    with pytest.raises(RequiresHumanApproval, match="protected base branch"):
        gh.open_pr(branch, "title", artifact="x = 1\n", path="runtime/target.py")
    assert http.calls == []


_ENGINE_ACCOUNT = "engine-account"


class _FakeConfluence:
    """Simulates a tenant where the page title is already taken (a re-run)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.stored = "old charter text"
        self.last_editor = _ENGINE_ACCOUNT

    def post(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("POST", url, json))
        return _Resp(
            {"errors": [{"status": 400, "code": "BAD_REQUEST"}]}, status_code=400,
            text="A page with this title already exists: A page already exists "
                 "with the same TITLE in this space",
        )

    def get(self, url: str, params: Any = None) -> _Resp:
        self.calls.append(("GET", url, params))
        if url.endswith("/spaces"):
            return _Resp({"results": [{"id": 999, "key": "TESTRUN"}]})
        if url.endswith("/spaces/999/pages"):
            return _Resp({"results": [{"id": 42, "title": "Project Charter"}]})
        if url.endswith("/pages/42"):
            return _Resp({"id": 42, "title": "Project Charter",
                          "body": {"storage": {"value": self.stored}},
                          "version": {"number": 3, "authorId": self.last_editor}})
        if url.endswith("/wiki/rest/api/user/current"):
            return _Resp({"accountId": _ENGINE_ACCOUNT})
        return _Resp({}, status_code=404)

    def put(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("PUT", url, json))
        return _Resp({"id": 42})


def _docs() -> tuple[ConfluenceDocumentStore, _FakeConfluence]:
    docs = object.__new__(ConfluenceDocumentStore)  # bypass __init__ (builds a session)
    docs._s = AtlassianSettings(base_url="https://x.atlassian.net", email="a@b.c",
                                api_token="tok", jira_project="SD")
    docs._tel = InMemoryTelemetry()
    docs._space_ids = {}
    docs._account_id = None
    http = _FakeConfluence()
    docs._http = http
    return docs, http


def test_create_page_reuses_existing_page_on_duplicate_title() -> None:
    # Level-2 regression: Confluence enforces unique titles per space, so a
    # second run against a live tenant 400s on every fixed-title page (the
    # charter was the first casualty). create_page must fall back to updating
    # the existing page instead of crashing the cycle.
    docs, http = _docs()
    page = docs.create_page("TESTRUN", "Project Charter", "new charter text",
                            labels=["charter"])

    assert page.id == "42"
    assert page.body == "new charter text"

    put_calls = [c for c in http.calls if c[0] == "PUT"]
    assert len(put_calls) == 1
    _, url, body = put_calls[0]
    assert url.endswith("/pages/42")
    assert body["version"] == {"number": 4}  # bumped past the live version 3
    assert body["body"]["value"] == "new charter text"


def test_create_page_refuses_to_overwrite_a_page_someone_else_edited() -> None:
    # L35 (OMNI-80): a same-title page last edited by another account (a
    # human) is not the engine's to overwrite. It needs human approval.
    docs, http = _docs()
    http.last_editor = "a-human"
    with pytest.raises(RequiresHumanApproval, match="Project Charter"):
        docs.create_page("TESTRUN", "Project Charter", "new charter text")
    assert not [c for c in http.calls if c[0] == "PUT"]
    assert any(e["event"] == "page.overwrite_refused" for e in docs._tel.events())


def test_create_page_refuses_when_the_last_editor_is_unknown() -> None:
    # Fails closed: a page whose last editor can't be read is not assumed ours.
    docs, http = _docs()
    http.last_editor = None
    with pytest.raises(RequiresHumanApproval):
        docs.create_page("TESTRUN", "Project Charter", "new charter text")
    assert not [c for c in http.calls if c[0] == "PUT"]


def test_an_unchanged_page_someone_else_edited_is_left_alone() -> None:
    # Nothing would be overwritten, so there is nothing to approve.
    docs, http = _docs()
    http.last_editor = "a-human"
    http.stored = "same text"
    page = docs.create_page("TESTRUN", "Project Charter", "same text")
    assert page.id == "42"
    assert not [c for c in http.calls if c[0] == "PUT"]


def test_create_page_drops_cross_space_parent_on_404() -> None:
    # Level-2 regression: Confluence cannot parent a page across spaces (the
    # spec page in the spec space pointed at its proposal in the intake space)
    # and 404s on the create. The adapter must retry without the parent — the
    # provenance link is tracked in the SelfModel, not the page tree.
    docs, http = _docs()

    def _post(url: str, json: Any = None) -> _Resp:
        http.calls.append(("POST", url, dict(json)))  # snapshot: adapter mutates payload
        if "parentId" in json:
            return _Resp({"errors": [{"status": 404, "code": "NOT_FOUND"}]},
                         status_code=404,
                         text="Cannot find content with id [5406897] in space key [999]")
        return _Resp({"id": 77})

    http.post = _post  # type: ignore[method-assign]
    page = docs.create_page("TESTRUN", "Spec — X", "spec body", parent_id="5406897")

    assert page.id == "77"
    post_calls = [c for c in http.calls if c[0] == "POST"]
    assert len(post_calls) == 2
    assert "parentId" in post_calls[0][2]
    assert "parentId" not in post_calls[1][2]


def test_create_page_skips_version_bump_when_body_unchanged() -> None:
    # L2: on a re-run the duplicate-title fallback must NOT PUT a new version if
    # the stored body already matches — otherwise fixed-title pages churn a new
    # version every cycle.
    docs, http = _docs()

    def _get(url: str, params: Any = None) -> _Resp:
        http.calls.append(("GET", url, params))
        if url.endswith("/spaces"):
            return _Resp({"results": [{"id": 999, "key": "TESTRUN"}]})
        if url.endswith("/spaces/999/pages"):
            return _Resp({"results": [{"id": 42, "title": "Project Charter"}]})
        if url.endswith("/pages/42"):
            return _Resp({"id": 42, "version": {"number": 3},
                          "body": {"storage": {"value": "same charter text"}}})
        return _Resp({}, status_code=404)

    http.get = _get  # type: ignore[method-assign]
    page = docs.create_page("TESTRUN", "Project Charter", "same charter text")

    assert page.id == "42"
    assert not [c for c in http.calls if c[0] == "PUT"]  # no version bump
    assert any(e["event"] == "page.unchanged" for e in docs._tel.events())


def test_create_branch_reuses_existing_branch_on_422() -> None:
    # L8: a retry of the same story hits GitHub's "Reference already exists"
    # (422). create_branch must reuse the branch, not raise.
    gh, _ = _github()

    def _get(url: str, params: Any = None) -> _Resp:
        return _Resp({"object": {"sha": "abc123"}})  # base ref

    def _post(url: str, json: Any = None) -> _Resp:
        return _Resp({"message": "Reference already exists"}, status_code=422,
                     text="Reference already exists")

    gh._http.get = _get  # type: ignore[method-assign]
    gh._http.post = _post  # type: ignore[attr-defined]
    branch = gh.create_branch("feature/tes-9", base="main")

    assert branch.name == "feature/tes-9" and branch.base == "main"
    assert any(e["event"] == "branch.exists" for e in gh._tel.events())


# --- M6: every real-adapter call carries a timeout ------------------------


class _RecordingSession:
    """Stands in for a requests.Session; records the kwargs of each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kw: Any) -> None:
        self.calls.append(("get", kw))

    def post(self, url: str, **kw: Any) -> None:
        self.calls.append(("post", kw))

    def put(self, url: str, **kw: Any) -> None:
        self.calls.append(("put", kw))


def test_timeout_http_injects_a_default_timeout() -> None:
    # M6: requests has no default timeout, so the wrapper must add one to every
    # verb — otherwise a hung tenant API blocks the cycle forever.
    rec = _RecordingSession()
    http = _TimeoutHTTP(rec, 12.5)  # type: ignore[arg-type]
    http.get("u")
    http.post("u", json={"x": 1})
    http.put("u", json={"x": 1})
    assert [kw["timeout"] for _, kw in rec.calls] == [12.5, 12.5, 12.5]


def test_timeout_http_respects_an_explicit_timeout() -> None:
    # An explicit per-call timeout wins over the default.
    rec = _RecordingSession()
    http = _TimeoutHTTP(rec, 12.5)  # type: ignore[arg-type]
    http.get("u", timeout=1.0)
    assert rec.calls[0][1]["timeout"] == 1.0


def test_http_timeout_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIS_HTTP_TIMEOUT", raising=False)
    assert _http_timeout() == DEFAULT_HTTP_TIMEOUT
    monkeypatch.setenv("SIS_HTTP_TIMEOUT", "5")
    assert _http_timeout() == 5.0


def test_http_timeout_rejects_bad_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # A garbled/non-positive timeout must fail loudly, never revert to "forever".
    monkeypatch.setenv("SIS_HTTP_TIMEOUT", "soon")
    with pytest.raises(ValueError, match="SIS_HTTP_TIMEOUT"):
        _http_timeout()
    monkeypatch.setenv("SIS_HTTP_TIMEOUT", "0")
    with pytest.raises(ValueError, match="must be positive"):
        _http_timeout()


def test_create_page_writes_labels_via_v1_endpoint() -> None:
    # L1: labels the roles tag pages with (charter/spec/proposal/outline) are
    # now written — via the v1 content-label endpoint (v2 has no label write).
    docs, http = _docs()
    posts: list[tuple[str, Any]] = []

    def _post(url: str, json: Any = None) -> _Resp:
        posts.append((url, json))
        return _Resp({"id": 77}) if url.endswith("/pages") else _Resp({})

    http.post = _post  # type: ignore[method-assign]
    page = docs.create_page("TESTRUN", "Project Charter", "body",
                            labels=["charter", "gov"])

    assert page.id == "77"
    label_posts = [p for p in posts if p[0].endswith("/content/77/label")]
    assert len(label_posts) == 1
    _, body = label_posts[0]
    assert body == [{"prefix": "global", "name": "charter"},
                    {"prefix": "global", "name": "gov"}]
    assert any(e["event"] == "page.labels_applied" for e in docs._tel.events())


def test_create_page_survives_a_label_failure() -> None:
    # Labels are cosmetic — a failing label API must not break the cycle.
    docs, http = _docs()

    def _post(url: str, json: Any = None) -> _Resp:
        if url.endswith("/pages"):
            return _Resp({"id": 77})
        raise RuntimeError("label API unavailable")

    http.post = _post  # type: ignore[method-assign]
    page = docs.create_page("TESTRUN", "Project Charter", "body", labels=["charter"])

    assert page.id == "77"  # cycle survived despite the label failure
    assert any(e["event"] == "page.labels_failed" for e in docs._tel.events())


# --- L11: a same-story retry reuses the existing open PR (L8's sibling) ----


def test_open_pr_reuses_existing_pr_on_422() -> None:
    # create_branch already reuses the branch on a retry (L8); open_pr must reuse
    # the PR too — GitHub 422s "a pull request already exists" for the head.
    gh, _ = _github()

    def _post(url: str, json: Any = None) -> _Resp:
        return _Resp({"message": "already exists"}, status_code=422,
                     text="A pull request already exists for o:feature/tes-9.")

    def _get(url: str, params: Any = None) -> _Resp:
        if url.endswith("/pulls"):
            assert params == {"head": "o:feature/tes-9", "state": "open"}
            return _Resp([{"number": 9, "title": "Optimise target (TES-9)"}])  # type: ignore[arg-type]
        return _Resp({}, status_code=404)

    gh._http.post = _post  # type: ignore[attr-defined]
    gh._http.get = _get    # type: ignore[method-assign]
    pr = gh.open_pr("feature/tes-9", "Optimise target (TES-9)", path="runtime/target.py")

    assert pr.id == "9"
    assert any(e["event"] == "pr.exists" for e in gh._tel.events())


# --- L14: the GitHub write boundary allows only SOFT target(s) -------------


def test_put_file_refuses_non_target_paths() -> None:
    # L14: _put_file is the last-line write guard. It must refuse a STRICT engine
    # path *and* a FORBIDDEN guardrail path — not just FORBIDDEN — before any API
    # call (defence in depth beyond the SWE's authorize_change).
    gh, http = _github()

    with pytest.raises(RequiresHumanApproval):
        gh._put_file("feature/x", "sis/org.py", "code", "msg")       # STRICT
    with pytest.raises(RequiresHumanApproval):
        gh._put_file("feature/x", "sis/gauntlet.py", "code", "msg")  # FORBIDDEN

    # The refusal happens before any HTTP call.
    assert not http.calls


class _FailingResp(_Resp):
    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.mark.parametrize("status", [403, 500])
def test_put_file_raises_when_it_cannot_read_the_file_first(
        status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-307: a 403 or 5xx on the read was taken for "absent", so the write
    # went out without the file's sha and failed as a misleading 422.
    monkeypatch.setattr("sis.adapters_real.time.sleep", lambda s: None)
    gh, _ = _github()
    puts: list[str] = []
    gh._http.get = lambda url, params=None: _FailingResp(  # type: ignore[method-assign]
        {}, status_code=status)
    gh._http.put = lambda url, json=None: puts.append(url)  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        gh._put_file("feature/x", "runtime/target.py", "code", "msg")
    assert not puts


def test_put_file_retries_a_transient_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sis.adapters_real.time.sleep", lambda s: None)
    gh, _ = _github()
    reads = iter([_FailingResp({}, status_code=502), _FailingResp({"sha": "abc"})])
    payloads: list[Any] = []
    gh._http.get = lambda url, params=None: next(reads)  # type: ignore[method-assign]
    gh._http.put = lambda url, json=None: payloads.append(json) or _Resp({})  # type: ignore[attr-defined]
    gh._put_file("feature/x", "runtime/target.py", "code", "msg")
    assert [p["sha"] for p in payloads] == ["abc"]


def test_put_file_creates_a_file_the_read_says_is_absent() -> None:
    gh, _ = _github()
    payloads: list[Any] = []
    gh._http.get = lambda url, params=None: _FailingResp(  # type: ignore[method-assign]
        {}, status_code=404)
    gh._http.put = lambda url, json=None: payloads.append(json) or _Resp({})  # type: ignore[attr-defined]
    gh._put_file("feature/x", "runtime/target.py", "code", "msg")
    assert len(payloads) == 1 and "sha" not in payloads[0]


# --- The Cloud port: both adapters must satisfy it, always -----------------


def test_real_cloud_still_satisfies_the_cloud_port() -> None:
    # Cloud is @runtime_checkable, so growing the port (shift_traffic /
    # live_metrics, docs/SERVE_CANARY.md) silently drops any adapter that
    # doesn't grow with it. RealCloud is the one that gets forgotten — it lives
    # in a different module from InMemoryCloud, which already had a conformance
    # test. This is that test for the other side.
    assert isinstance(RealCloud(InMemoryTelemetry()), Cloud)


def test_real_cloud_refuses_to_fake_a_canary() -> None:
    # RealCloud records deployments; it has no traffic to split and no metrics
    # source. It must say so loudly rather than no-op — a silent no-op would let
    # a real run report a "passing canary" that never routed a request or
    # measured anything, which is the exact failure a canary exists to prevent.
    cloud = RealCloud(InMemoryTelemetry())
    with pytest.raises(NotImplementedError, match="ServeCloud"):
        cloud.shift_traffic("v1", 0.05)
    with pytest.raises(NotImplementedError, match="ServeCloud"):
        cloud.live_metrics("v1", 60.0)


# --- OMNI-51: the contract's target path, not a constant --------------------


def test_a_sort_pr_writes_the_sort_target_and_nothing_else() -> None:
    # M15: every real-adapter PR used to write runtime/target.py, so a `sort`
    # cycle would have overwritten the divisor-sum target with a sort.
    gh, _ = _github()
    calls: list[tuple[str, str]] = []

    def _get(url: str, params: Any = None) -> _Resp:
        calls.append(("GET", url))
        return _Resp({}, status_code=404)  # a new file on this branch

    def _put(url: str, json: Any = None) -> _Resp:
        calls.append(("PUT", url))
        return _Resp({})

    def _post(url: str, json: Any = None) -> _Resp:
        calls.append(("POST", url))
        return _Resp({"number": 11})

    gh._http.get = _get    # type: ignore[method-assign]
    gh._http.put = _put    # type: ignore[attr-defined]
    gh._http.post = _post  # type: ignore[attr-defined]
    pr = gh.open_pr("feature/tes-11", "Optimise target (TES-11)",
                    artifact="def sort_numbers(v): ...", path="runtime/sort_target.py")

    puts = [url for verb, url in calls if verb == "PUT"]
    assert len(puts) == 1 and puts[0].endswith("/contents/runtime/sort_target.py")
    assert not any("runtime/target.py" in url for _, url in calls)
    assert pr.path == "runtime/sort_target.py"


# --- open_prs: the VCS as the source of truth for pending decisions (OMNI-136) ---


def test_open_prs_asks_for_the_base_branchs_open_prs_oldest_first() -> None:
    gh, http = _github()

    def _listing(url: str, params: Any = None) -> _Resp:
        http.calls.append(("GET", url, params))
        return _Resp([  # type: ignore[arg-type]  # the /pulls listing is a JSON array
            {"number": 13, "head": {"ref": "feature/tes-77"},
             "title": "Optimise sum_of_divisors: 1 step (TES-77)"},
            {"number": 14, "head": {"ref": "feature/tes-83"},
             "title": "Optimise sum_of_divisors: 2 steps (TES-83)"},
        ])

    http.get = _listing  # type: ignore[method-assign]
    prs = gh.open_prs()

    assert [(p.id, p.branch) for p in prs] == [("13", "feature/tes-77"), ("14", "feature/tes-83")]
    assert all(p.artifact == "" for p in prs)  # status only: no file fetched per PR
    ((_, url, params),) = http.calls
    assert url.endswith("/repos/o/r/pulls")
    assert params == {"state": "open", "base": "main", "sort": "created",
                      "direction": "asc", "per_page": 100}


def test_open_prs_raises_when_github_cannot_answer() -> None:
    # Never an empty list on failure: the loop would read "could not ask" as
    # "nothing open" and propose beside a PR still under review.
    import requests

    gh, http = _github()

    class _Down(_Resp):
        def raise_for_status(self) -> None:
            raise requests.HTTPError("503 Service Unavailable")

    http.get = lambda url, params=None: _Down({})  # type: ignore[method-assign]
    with pytest.raises(requests.HTTPError):
        gh.open_prs()


# --- unproposed_branches: a half-built feature is found on GitHub (OMNI-135) ---


def _routes(http: Any, pages: list[list[dict[str, Any]]],
            refs: list[str], compares: dict[str, dict[str, Any]]) -> None:
    def _get(url: str, params: Any = None) -> _Resp:
        http.calls.append(("GET", url, params))
        if "/git/matching-refs/heads/" in url:
            return _Resp([{"ref": f"refs/heads/{r}"} for r in refs])  # type: ignore[arg-type]
        if url.endswith("/pulls"):
            page = int(params["page"])
            return _Resp(pages[page - 1] if page <= len(pages) else [])  # type: ignore[arg-type]
        return _Resp(compares[url.rsplit("...", 1)[1]])

    http.get = _get


def test_unproposed_branches_leave_out_every_branch_a_pr_was_opened_from() -> None:
    gh, http = _github()
    _routes(http, pages=[[{"head": {"ref": "feature/tes-1"}},     # merged, closed or open:
                          {"head": {"ref": "feature/tes-2"}}]],   # a human has it
            refs=["feature/tes-1", "feature/tes-2", "feature/tes-3"],
            compares={"feature/tes-3": {"behind_by": 2, "commits": [
                {"commit": {"message": "Step 1: optimise sort (TES-3)"}}]}})

    (state,) = gh.unproposed_branches("feature/")

    assert (state.name, state.behind_by, state.messages) == (
        "feature/tes-3", 2, ["Step 1: optimise sort (TES-3)"])
    urls = [url for _, url, _ in http.calls]
    assert urls[0].endswith("/repos/o/r/git/matching-refs/heads/feature/")
    assert urls[-1].endswith("/repos/o/r/compare/main...feature/tes-3")
    assert sum("/compare/" in u for u in urls) == 1, "a compare per proposed branch is waste"
    ((_, _, params),) = (c for c in http.calls if c[1].endswith("/pulls"))
    assert params == {"state": "all", "per_page": 100, "page": 1}


def test_unproposed_branches_raise_rather_than_read_part_of_the_prs() -> None:
    # A PR on an unread page could be the one a human closed: carrying on its
    # branch would resume a declined feature. So no answer, not a partial one.
    gh, http = _github()
    full_page = [{"head": {"ref": f"feature/old-{i}"}} for i in range(100)]
    _routes(http, pages=[full_page] * (GitHubVersionControl._MAX_PR_PAGES + 1),
            refs=["feature/tes-3"], compares={})
    with pytest.raises(RuntimeError, match="cannot tell which branches were proposed"):
        gh.unproposed_branches("feature/")


def test_unproposed_branches_ask_nothing_more_when_there_are_none() -> None:
    gh, http = _github()
    _routes(http, pages=[], refs=[], compares={})
    assert gh.unproposed_branches("feature/") == []
    assert len(http.calls) == 1


class _Status(_Resp):
    """A response whose raise_for_status behaves like requests' for 4xx/5xx."""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} error")


def _reads(monkeypatch: pytest.MonkeyPatch, *codes: int) -> tuple[GitHubVersionControl, list[int]]:
    gh, http = _github()
    seen: list[int] = []
    queue = list(codes)

    def get(url: str, params: Any = None) -> _Resp:
        code = queue.pop(0) if queue else codes[-1]
        seen.append(code)
        content = base64.b64encode(b"MERGED").decode() if code == 200 else ""
        return _Status({"content": content}, status_code=code)

    http.get = get  # type: ignore[method-assign]
    monkeypatch.setattr("sis.adapters_real.time.sleep", lambda s: None)
    return gh, seen


def test_only_a_404_means_the_file_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    # L34 (OMNI-79): any failure used to read as "absent", which for a Class-2
    # feature means "not built yet", so a transient 5xx would rebuild it.
    gh, seen = _reads(monkeypatch, 404)
    assert gh.live_target_source("runtime/roman.py") == "" and seen == [404]


def test_a_transient_5xx_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    gh, seen = _reads(monkeypatch, 502, 503, 200)
    assert gh.live_target_source("runtime/roman.py") == "MERGED"
    assert seen == [502, 503, 200]


def test_a_lasting_5xx_or_any_other_failure_is_raised_not_read_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh, seen = _reads(monkeypatch, 502)
    with pytest.raises(RuntimeError, match="502"):
        gh.live_target_source("runtime/roman.py")
    assert seen == [502, 502, 502], "three tries, then it fails loudly"
    gh, seen = _reads(monkeypatch, 403)
    with pytest.raises(RuntimeError, match="403"):
        gh.read_file("feature/x", "runtime/roman.py")
    assert seen == [403], "not a 5xx: no retry"


# --- OMNI-271: retries, pagination, XHTML ---------------------------------------


class _Flaky:
    """Answers each verb with the next of *replies*: a status code, or an exception."""

    def __init__(self, *replies: int | BaseException, headers: dict[str, str] | None = None
                 ) -> None:
        self.replies = list(replies)
        self.headers = headers or {}
        self.calls: list[str] = []

    def _next(self, verb: str) -> _Resp:
        self.calls.append(verb)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        response = _Resp({}, status_code=reply)
        response.headers = self.headers  # type: ignore[attr-defined]
        return response

    def get(self, url: str, **kw: Any) -> _Resp:
        return self._next("get")

    def post(self, url: str, **kw: Any) -> _Resp:
        return self._next("post")


def _retrying(session: _Flaky) -> tuple[_TimeoutHTTP, list[float]]:
    waits: list[float] = []
    return _TimeoutHTTP(session, 1.0, sleep=waits.append), waits  # type: ignore[arg-type]


def test_a_read_that_meets_a_busy_or_broken_tenant_is_tried_again() -> None:
    session = _Flaky(503, ConnectionError("reset"), 200)
    http, waits = _retrying(session)
    assert http.get("u").status_code == 200
    assert session.calls == ["get"] * 3 and waits == [2.0, 4.0]


def test_the_servers_retry_after_is_honoured_and_capped() -> None:
    http, waits = _retrying(_Flaky(429, 429, 200, headers={"Retry-After": "120"}))
    assert http.get("u").status_code == 200 and waits == [30.0, 30.0]


def test_a_read_still_failing_after_three_tries_is_returned_as_it_is() -> None:
    session = _Flaky(502, 502, 502)
    http, _ = _retrying(session)
    assert http.get("u").status_code == 502 and len(session.calls) == 3
    with pytest.raises(ConnectionError):
        _retrying(_Flaky(*[ConnectionError()] * 3))[0].get("u")


def test_a_write_is_repeated_only_when_the_tenant_said_it_did_nothing() -> None:
    # A 500 or a dropped connection may come after the issue was created: a
    # second POST would open it twice. A 429 says nothing was done.
    session = _Flaky(500)
    assert _retrying(session)[0].post("u").status_code == 500 and session.calls == ["post"]
    with pytest.raises(ConnectionError):
        _retrying(_Flaky(ConnectionError(), 200))[0].post("u")
    session = _Flaky(429, 201)
    assert _retrying(session)[0].post("u").status_code == 201 and len(session.calls) == 2


def test_a_page_body_is_escaped_as_storage_and_read_back_as_written() -> None:
    docs, http = _docs()
    text = "Beat persistence <by 5%> & keep A&B's \"quotes\""
    http.stored = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # Stored escaped, it reads back as the same text: no new version is written.
    assert docs.get_page("42").body == text
    docs.create_page("TESTRUN", "Project Charter", text)
    assert not [c for c in http.calls if c[0] == "PUT"], "the same text is no new version"
    sent = next(c for c in http.calls if c[0] == "POST")[2]["body"]["value"]
    assert sent == "Beat persistence &lt;by 5%&gt; &amp; keep A&amp;B's \"quotes\""
    docs.create_page("TESTRUN", "Project Charter", "a < b")
    put = next(c for c in http.calls if c[0] == "PUT")[2]["body"]["value"]
    assert put == "a &lt; b"


def test_list_pages_follows_the_cursor_to_the_last_page() -> None:
    docs, _ = _docs()
    pages = [
        {"results": [{"id": 1, "title": "a"}], "_links": {"next": "/wiki/api/v2/pages?cursor=X"}},
        {"results": [{"id": 2, "title": "b"}], "_links": {}},
    ]
    asked: list[tuple[str, Any]] = []

    class _Pages:
        def get(self, url: str, params: Any = None) -> _Resp:
            asked.append((url, params))
            return _Resp(pages[len(asked) - 1])

    docs._http = _Pages()  # type: ignore[assignment]
    assert [p.title for p in docs.list_pages()] == ["a", "b"]
    assert asked[1] == ("https://x.atlassian.net/wiki/api/v2/pages?cursor=X", {})


def test_children_reads_every_page_of_the_search() -> None:
    jt, http = _tracker()
    bodies: list[Any] = []

    def _paged(url: str, json: Any = None) -> _Resp:
        bodies.append(json)
        if "nextPageToken" not in json:
            return _Resp({"issues": [{"key": "SD-2"}], "nextPageToken": "T"})
        return _Resp({"issues": [{"key": "SD-3"}], "isLast": True})

    http.post = _paged  # type: ignore[method-assign]
    assert [i.id for i in jt.children("SD-1")] == ["SD-2", "SD-3"]
    assert bodies[1]["nextPageToken"] == "T"


def test_the_loops_branches_are_read_past_the_first_hundred() -> None:
    gh, _ = _github()
    refs = [[{"ref": f"refs/heads/feature/b{i}"} for i in range(100)],
            [{"ref": "refs/heads/feature/last"}]]

    class _Refs:
        pages: list[Any] = []

        def get(self, url: str, params: Any = None) -> Any:
            if "/matching-refs/" in url:
                self.pages.append(params["page"])
                return _JsonList(refs[params["page"] - 1])
            if url.endswith("/pulls"):
                return _JsonList([{"head": {"ref": f"feature/b{i}"}} for i in range(100)]
                                 if params["page"] == 1 else
                                 [{"head": {"ref": "feature/last"}}])
            raise AssertionError(url)

    fake = _Refs()
    gh._http = fake  # type: ignore[assignment]
    assert gh.unproposed_branches("feature/") == []
    assert fake.pages == [1, 2]


class _JsonList:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def raise_for_status(self) -> None:
        return None

    def json(self) -> list[Any]:
        return self._items
