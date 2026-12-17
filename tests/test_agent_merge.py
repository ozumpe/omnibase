"""The driver's agent merge of a verified feature (OMNI-132), end to end over Ray.

Stand-in Workspace and DevOps actors: the real in-memory Workspace forks from
``main`` (no GitHub configured), which the agent may never merge into, so the
merge-into-develop path needs an adapter whose base is develop. Its own module
for its own cluster.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from sis import episodic, org, promotion  # noqa: E402
from sis.adapters import InMemoryTelemetry, InMemoryVersionControl  # noqa: E402

TARGET = "runtime/target.py"
SOURCE = "def f():\n    return 2\n"
AI = {"env_vars": {"SIS_FEATURE_PROMOTION": "ai"}}


@ray.remote
class _Workspace:
    def __init__(self) -> None:
        self.vcs = InMemoryVersionControl(InMemoryTelemetry(), default_base="develop")

    def open(self, source: str) -> str:
        self.vcs.create_branch("feature/story-1", base="develop")
        self.vcs.write_file("feature/story-1", TARGET, source, "step 1")
        return self.vcs.open_pr("feature/story-1", "f", artifact=source, path=TARGET).id

    def merged(self, pr_id: str) -> bool:
        return self.vcs.get_pr(pr_id, path=None).merged

    def merge_feature_pr(self, pr_id: str, path: str, sha256: str) -> Any:
        return self.vcs.merge_feature_pr(pr_id, path=path, sha256=sha256)


@ray.remote
class _DevOps:
    def __init__(self) -> None:
        self.observed: list[str] = []

    def observe_merge(self, pr_id: str) -> dict[str, Any]:
        self.observed.append(pr_id)
        return {"pr": pr_id, "version": f"feature/story-1@{pr_id}", "merged": True,
                "promoted": True, "contract": "sort"}

    def seen(self) -> list[str]:
        return self.observed


@pytest.fixture(scope="module")
def cluster() -> Iterator[None]:
    ray.init(logging_level=logging.ERROR, ignore_reinit_error=True)
    yield
    ray.shutdown()


def _handles(env: dict[str, Any] | None) -> dict[str, Any]:
    opts = {"runtime_env": env} if env else {}
    return {"Workspace": _Workspace.options(**opts).remote(),  # type: ignore[attr-defined]
            "DevOps": _DevOps.remote()}  # type: ignore[attr-defined]


def _result(pr_id: str, source: str = SOURCE) -> dict[str, Any]:
    return {"status": "verified_awaiting_human_merge", "pr_id": pr_id,
            "review_approved": True, "head_sha256": promotion.content_sha256(source),
            "target_path": TARGET, "canary": {"version": f"feature/story-1@{pr_id}"},
            "contract": "sort"}


def _store(tmp_path: Path, pr_id: str) -> episodic.JsonlEpisodicStore:
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    store.save_state(org.PENDING_PR_KEY, {"pr_id": pr_id, "version": "v", "repo": "o/r"})
    return store


def test_by_default_a_verified_pr_waits_for_a_human(cluster: None, tmp_path: Path) -> None:
    handles = _handles(AI)  # even an adapter that would allow it is never asked
    pr_id = ray.get(handles["Workspace"].open.remote(SOURCE))
    store = _store(tmp_path, pr_id)

    assert org.merge_by_agent(handles, store, _result(pr_id)) is None
    assert ray.get(handles["Workspace"].merged.remote(pr_id)) is False
    assert ray.get(handles["DevOps"].seen.remote()) == []
    assert [r["pr_id"] for r in org.remembered_prs(store)] == [pr_id]  # still held


def test_with_ai_it_merges_into_develop_and_promotes(
        cluster: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "ai")
    handles = _handles(AI)
    pr_id = ray.get(handles["Workspace"].open.remote(SOURCE))
    store = _store(tmp_path, pr_id)

    merge = org.merge_by_agent(handles, store, _result(pr_id))

    assert merge is not None and merge["promoted"] and merge["merged_by"] == "agent"
    assert ray.get(handles["Workspace"].merged.remote(pr_id)) is True
    assert ray.get(handles["DevOps"].seen.remote()) == [pr_id]
    assert [(e.outcome, e.pr_id, e.proposer) for e in store.events()] == [
        ("agent_merged", pr_id, "agent")]
    assert not org.remembered_prs(store)  # the hold is forgotten


def test_a_refusal_leaves_the_pr_for_a_human(
        cluster: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The driver says ai, the host the adapter runs on does not: the adapter's
    # own check wins, and the cycle goes on as by default.
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "ai")
    handles = _handles(None)
    pr_id = ray.get(handles["Workspace"].open.remote(SOURCE))
    store = _store(tmp_path, pr_id)

    merge = org.merge_by_agent(handles, store, _result(pr_id))

    assert merge is not None and merge["merged"] is False
    assert "'human'" in merge["reason"]
    assert ray.get(handles["Workspace"].merged.remote(pr_id)) is False
    assert ray.get(handles["DevOps"].seen.remote()) == []
    assert store.events() == []
    assert [r["pr_id"] for r in org.remembered_prs(store)] == [pr_id]


def test_a_restart_after_the_merge_still_names_the_agent(tmp_path: Path) -> None:
    store = _store(tmp_path, "PR-4")
    org._mark_agent_merge(store, "PR-4")
    assert org.remembered_pr(store, "PR-4")["merged_by"] == "agent"  # type: ignore[index]
    org._mark_agent_merge(store, "PR-5")  # another PR's merge leaves this one alone
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["PR-4"]


# --- OMNI-280 ----------------------------------------------------------------


@ray.remote
class _LaggingDevOps:
    """GitHub has not caught up with the merge yet: the PR still reads open."""

    def observe_merge(self, pr_id: str) -> dict[str, Any]:
        return {"pr": pr_id, "version": f"feature/story-1@{pr_id}", "merged": False,
                "promoted": False}


def test_a_merge_not_yet_visible_keeps_the_hold_and_the_agents_mark(
        cluster: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "ai")
    handles = {"Workspace": _Workspace.options(runtime_env=AI).remote(),  # type: ignore[attr-defined]
               "DevOps": _LaggingDevOps.remote()}  # type: ignore[attr-defined]
    pr_id = ray.get(handles["Workspace"].open.remote(SOURCE))
    store = _store(tmp_path, pr_id)

    merge = org.merge_by_agent(handles, store, _result(pr_id))

    assert merge is not None and merge["merged"] and not merge["promoted"]
    assert merge["merged_by"] == "agent"
    assert store.events() == []   # recorded once the merge is seen, not before
    pending = org.remembered_pr(store, pr_id)
    assert pending["pr_id"] == pr_id and pending["merged_by"] == "agent"
    # The loop's next poll records it as the agent's merge, not a human's.
    assert org.pending_merged_by(store, pr_id) == "agent"
    assert org.pending_merged_by(store, "other") == "human"


def test_a_pr_approved_by_the_model_that_wrote_it_waits_for_a_human(
        cluster: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "ai")
    handles = _handles(AI)
    pr_id = ray.get(handles["Workspace"].open.remote(SOURCE))
    store = _store(tmp_path, pr_id)
    same = {**_result(pr_id), "proposer_model": "m-1", "review_model": "m-1"}

    merge = org.merge_by_agent(handles, store, same)

    assert merge is not None and merge["merged"] is False
    assert "same model" in merge["reason"]
    assert ray.get(handles["Workspace"].merged.remote(pr_id)) is False
    assert promotion.due("ai", same) is None
    assert promotion.due("ai", {**same, "review_model": "m-2"}) == pr_id
