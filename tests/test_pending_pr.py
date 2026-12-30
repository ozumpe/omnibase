"""OMNI-126, OMNI-57, OMNI-136: a PR awaiting a human is waited for. No Ray here.

The second AWS run (2026-09-27) ran one `main.py` cycle, which opened testrun
PR #11, then started `--loop`. The pending PR lived only in the first
process's SelfModel, so the loop proposed the same change again as PR #12,
47 s later. OMNI-126 remembered it in a file on the box; the third run's box
was rebuilt, and #14 opened beside #13 (OMNI-136), so the version-control
system is now asked what is open before every cycle. The live wiring
(restore → hold → a human decides → released) is in
``tests/test_merge_observation.py``.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest

from sis import feature, loop, org
from sis.adapters import InMemoryTelemetry, InMemoryVersionControl
from sis.episodic import JsonlEpisodicStore
from sis.ports import PullRequest, PullRequestNotFound
from sis.roles import pr_resolution
from sis.self_model import SelfModel

_REPO = "ozumpe/testrun"
_VERIFIED: dict[str, Any] = {
    "status": "verified_awaiting_human_merge", "pr_id": "11", "contract": "sort",
    "canary": {"version": "feature/story-58@11"},
}


# --- what a PR's state means -------------------------------------------------


@pytest.mark.parametrize(("merged", "closed", "expected"), [
    (False, False, "hold"),       # under review, however long that takes
    (True, True, "promote"),      # a human merged it
    (False, True, "release"),     # a human declined it (OMNI-57)
])
def test_only_a_human_decision_ends_a_hold(merged: bool, closed: bool, expected: str) -> None:
    pr = PullRequest(id="11", branch="b", title="t", merged=merged, closed=closed)
    assert pr_resolution(pr) == expected


# --- what a cycle leaves behind ---------------------------------------------


def test_a_verified_cycle_on_github_is_remembered() -> None:
    record = org.pending_pr_record(_VERIFIED, repo=_REPO, now="T")
    assert record == {"pr_id": "11", "version": "feature/story-58@11",
                      "contract": "sort", "repo": _REPO, "since": "T"}


@pytest.mark.parametrize("result", [
    {**_VERIFIED, "status": "rolled_back"},      # no PR left for a human
    {**_VERIFIED, "status": "qa_rejected"},
    {**_VERIFIED, "canary": None},                # nothing deployed to hold
    {**_VERIFIED, "pr_id": None},
])
def test_only_a_verified_candidate_leaves_a_pr_to_wait_on(result: dict[str, Any]) -> None:
    assert org.pending_pr_record(result, repo=_REPO, now="T") is None


def test_an_in_memory_pr_is_never_remembered() -> None:
    # It dies with its adapter, and ids restart at PR-1: remembering one would
    # only ever restore a hold on nothing.
    assert org.pending_pr_record(_VERIFIED, repo=None, now="T") is None


def test_durable_only_with_real_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org.config, "get", lambda key: "memory")
    assert org.durable_vcs() is None


# --- remembering and forgetting -----------------------------------------------


def _store(tmp_path: Path) -> JsonlEpisodicStore:
    return JsonlEpisodicStore(tmp_path / "episodic.jsonl")


def test_remembered_next_to_the_brake_state(tmp_path: Path) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)
    record = org.remembered_pr(store, "11")
    assert record is not None and record["pr_id"] == "11" and record["repo"] == _REPO
    assert (tmp_path / "episodic_state.json").exists()


def test_forgetting_only_clears_the_pr_that_was_decided(tmp_path: Path) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)
    org.forget_pending_pr(store, "9")        # a stale caller: not this PR
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11"]
    org.forget_pending_pr(store, "11")
    assert not org.remembered_prs(store)


# --- restoring: the paths that return before any actor is asked -------------


def test_nothing_is_restored_without_a_durable_vcs(tmp_path: Path) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)
    assert org.restore_pending_pr({}, store, repo=None) is None


def test_nothing_to_restore_says_nothing(tmp_path: Path) -> None:
    assert org.restore_pending_pr({}, _store(tmp_path), repo=_REPO) is None


def test_a_pr_in_another_repo_is_forgotten_not_waited_on(tmp_path: Path) -> None:
    # PR numbers are per repo: #11 here is a different PR from #11 there.
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo="someone/else")
    line = org.restore_pending_pr({}, store, repo=_REPO)
    assert line is not None and "someone/else" in line and _REPO in line
    assert not org.remembered_prs(store)


def test_unreadable_state_restores_nothing(tmp_path: Path) -> None:
    # The CEO has already booted with its breaker open over the same file.
    (tmp_path / "episodic_state.json").write_text("{not json", encoding="utf-8")
    assert org.restore_pending_pr({}, _store(tmp_path), repo=_REPO) is None


# --- the in-memory adapter's side of the port ----------------------------------


def test_an_unknown_pr_is_not_found() -> None:
    vcs = InMemoryVersionControl(InMemoryTelemetry())
    with pytest.raises(PullRequestNotFound):
        vcs.get_pr("PR-1", path=None)
    assert issubclass(PullRequestNotFound, LookupError)


def test_a_human_closing_a_pr_is_not_a_merge() -> None:
    vcs = InMemoryVersionControl(InMemoryTelemetry())
    pr = vcs.open_pr(vcs.create_branch("feature/x").name, "t", path="runtime/target.py")
    vcs.simulate_human_close(pr.id)
    seen = vcs.get_pr(pr.id, path=None)
    assert (seen.merged, seen.closed) == (False, True)
    vcs.simulate_human_merge(vcs.open_pr("feature/y", "t", path="p").id)
    assert vcs.get_pr("PR-2", path=None).closed is True


# --- a human's decision is logged as one (OMNI-57) -----------------------------


@pytest.mark.parametrize(("reason", "status"), [
    ("closed without merging", "human_declined"), ("no longer exists", "pr_vanished")])
def test_a_released_hold_is_logged_as_what_ended_it(reason: str, status: str) -> None:
    seen = {"released": True, "reason": reason, "pr": "11", "contract": "sort"}
    assert org.release_result(seen) == {"status": status, "pr_id": "11", "contract": "sort"}


def test_a_hold_that_was_not_released_logs_nothing() -> None:
    assert org.release_result({"released": False, "promoted": True}) is None
    assert org.release_result({}) is None


def test_a_decline_is_never_read_as_a_gauntlet_rejection(tmp_path: Path) -> None:
    # A human closing a PR judges the change; it is not the loop failing. No
    # reject gate, no cost, and nothing the breaker or the gate stats count.
    store = _store(tmp_path)
    org.record_decision(store, {"released": True, "reason": "closed without merging",
                               "pr": "11", "contract": "sort"})
    (event,) = store.events()
    assert (event.outcome, event.pr_id, event.contract) == ("human_declined", "11", "sort")
    assert event.reject_gate is None and event.reject_reason is None
    assert event.gauntlet_passed is None and event.cost_usd == 0.0
    assert event.proposer == "human"
    assert store.summary()["rejected_by_gate"] == {}


def test_a_merge_is_logged_as_a_human_decision_too(tmp_path: Path) -> None:
    # OMNI-185: only a decline was logged, so a run's dataset could not tell a
    # merged PR from a declined one. A merge is the human's decision, not a
    # second accepted improvement: the cycle that opened the PR counted that.
    seen = {"merged": True, "promoted": True, "pr": "12", "contract": "sort"}
    assert org.decision_result(seen) == {"status": "human_merged", "pr_id": "12",
                                         "contract": "sort"}
    assert org.decision_result({"merged": False, "promoted": False, "pr": "12"}) is None
    store = _store(tmp_path)
    org.record_decision(store, seen)
    (event,) = store.events()
    assert (event.outcome, event.pr_id, event.contract) == ("human_merged", "12", "sort")
    assert event.reject_gate is None and event.gauntlet_passed is None
    assert event.cost_usd == 0.0 and event.proposer == "human"
    assert store.summary()["accepted"] == 0


# --- the VCS is the source of truth (OMNI-136) ----------------------------------


def test_only_the_loops_own_prs_await_a_decision() -> None:
    prs = [PullRequest(id="13", branch="feature/tes-77", title="t"),
           PullRequest(id="15", branch="docs/readme", title="t"),
           PullRequest(id="14", branch="feature/tes-83", title="t")]
    assert [p.id for p in feature.awaiting_decision(prs)] == ["13", "14"]  # order kept


@pytest.mark.parametrize(("title", "expected"), [
    ("Optimise sum_of_divisors: 2 steps (TES-83)", "sum_of_divisors"),
    ("Optimise sort: 1 step (TES-9)", "sort"),
    ("Optimise target (TES-61)", None),         # a title from before OMNI-130
    ("Optimise evil: 1 step (TES-1)", None),    # edited to a name nobody registered
])
def test_a_title_names_a_contract_only_if_it_is_registered(
    title: str, expected: str | None
) -> None:
    assert feature.contract_from_title(title, ["sum_of_divisors", "sort"]) == expected


def test_the_in_memory_adapter_lists_what_is_still_open() -> None:
    vcs = InMemoryVersionControl(InMemoryTelemetry())
    first = vcs.open_pr("feature/a", "t", artifact="code", path="runtime/target.py")
    merged = vcs.open_pr("feature/b", "t", path="p")
    closed = vcs.open_pr("feature/c", "t", path="p")
    last = vcs.open_pr("feature/d", "t", path="p")
    vcs.simulate_human_merge(merged.id)
    vcs.simulate_human_close(closed.id)

    listed = vcs.open_prs()

    assert [p.id for p in listed] == [first.id, last.id]      # oldest first
    assert (listed[0].artifact, listed[0].path) == ("", "")   # status only


def _decide(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: dict[str, Any] | None
) -> tuple[bool, str | None]:
    """hold_for_open_prs over a canned ``DevOps.adopt_open_pr`` outcome, without Ray."""
    devops = types.SimpleNamespace(adopt_open_pr=types.SimpleNamespace(remote=lambda: outcome))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    return org.hold_for_open_prs({"DevOps": devops}, _store(tmp_path))


def test_nothing_open_lets_a_cycle_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _decide(monkeypatch, tmp_path, None) == (False, None)


def test_an_open_pr_holds_and_names_the_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hold, line = _decide(monkeypatch, tmp_path, {
        "adopted": True, "pr": "13", "merged": False, "promoted": False, "open": ["13", "14"]})
    assert hold is True
    assert line is not None and "HOLDING: PR 13 is open" in line and "also open: PR 14" in line


def test_a_decided_pr_still_holds_while_another_is_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Closed between the listing and the check: released and logged, but #14
    # is still open, and the next check adopts it before any cycle starts.
    hold, _ = _decide(monkeypatch, tmp_path, {
        "adopted": True, "pr": "13", "released": True, "reason": "closed without merging",
        "open": ["13", "14"], "contract": "sum_of_divisors"})
    assert hold is True
    (event,) = _store(tmp_path).events()
    assert (event.outcome, event.pr_id) == ("human_declined", "13")


@pytest.mark.parametrize("outcome", [
    {"adopted": True, "pr": "13", "released": True, "reason": "closed without merging",
     "open": ["13"]},
    {"adopted": True, "pr": "13", "merged": True, "promoted": True, "open": ["13"]},
])
def test_the_last_open_pr_decided_lets_a_cycle_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: dict[str, Any]
) -> None:
    hold, line = _decide(monkeypatch, tmp_path, outcome)
    assert hold is False and line is not None and "PR 13" in line


def test_a_listing_that_fails_holds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # "Could not ask" is not "nothing open": fail closed, as with the brakes.
    def _down(ref: object) -> object:
        raise ConnectionError("api.github.com unreachable")

    devops = types.SimpleNamespace(adopt_open_pr=types.SimpleNamespace(remote=lambda: "ref"))
    monkeypatch.setattr(org.ray, "get", _down)
    hold, line = org.hold_for_open_prs({"DevOps": devops}, _store(tmp_path))
    assert hold is True
    assert line is not None and "could not list open PRs" in line and "unreachable" in line


# --- holds per contract (OMNI-142) ----------------------------------------------

_KNOWN = ["sort", "sum_of_divisors"]


def _pr(pr_id: str, title: str) -> PullRequest:
    return PullRequest(id=pr_id, branch=f"feature/story-{pr_id}", title=title)


@pytest.mark.parametrize(("pr_contract", "running", "per_contract", "held"), [
    ("sort", "sum_of_divisors", False, True),    # off: every PR holds every contract
    ("sort", "sort", False, True),
    (None, "sort", False, True),
    ("sort", "sum_of_divisors", True, False),    # on: another contract's PR does not
    ("sort", "sort", True, True),                # its own does
    (None, "sort", True, True),                  # an unreadable title holds them all
])
def test_which_open_pr_holds_which_run(
    pr_contract: str | None, running: str, per_contract: bool, held: bool
) -> None:
    assert feature.holds(pr_contract, running, per_contract=per_contract) is held


def test_on_a_pr_for_a_holds_a_but_not_b_and_an_unreadable_one_holds_both() -> None:
    a = _pr("13", "Optimise sort: 3 steps (TES-1)")
    unreadable = _pr("14", "edited by a human")
    for running, expected in (("sort", ["13", "14"]), ("sum_of_divisors", ["14"])):
        assert [p.id for p in feature.holding(
            [a, unreadable], running, _KNOWN, per_contract=True)] == expected
    assert [p.id for p in feature.holding([a], "sum_of_divisors", _KNOWN,
                                          per_contract=True)] == []
    # Off: unchanged, everything holds.
    assert [p.id for p in feature.holding([a, unreadable], "sum_of_divisors", _KNOWN,
                                          per_contract=False)] == ["13", "14"]


def test_off_the_vcs_is_asked_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SIS_HOLD_PER_CONTRACT", raising=False)
    asked: list[tuple[Any, ...]] = []

    def remote(*args: Any) -> None:
        asked.append(args)

    devops = types.SimpleNamespace(adopt_open_pr=types.SimpleNamespace(remote=remote))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    assert org.hold_for_open_prs({"DevOps": devops}, _store(tmp_path)) == (False, None)
    assert asked == [()]
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", "true")
    monkeypatch.setenv("SIS_CONTRACT", "sort")
    org.hold_for_open_prs({"DevOps": devops}, _store(tmp_path))
    assert asked[-1] == (org.running_contract(), True)


def test_on_a_remembered_pr_for_another_contract_is_kept_not_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)      # PR 11, for sort
    monkeypatch.setattr(org, "running_contract", lambda: "sum_of_divisors")
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", "true")
    line = org.restore_pending_pr({}, store, repo=_REPO)       # no actor is asked
    assert line is not None and "not held" in line and "sum_of_divisors" in line
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11"], "kept for a run of sort"


@pytest.mark.parametrize(("per_contract", "running", "remembered"), [
    ("false", "sum_of_divisors", "sort"),     # off: held as before
    ("true", "sort", "sort"),                 # on: its own contract
    ("true", "sum_of_divisors", None),        # on: no contract recorded holds them all
])
def test_a_remembered_pr_that_holds_is_restored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, per_contract: str, running: str,
    remembered: str | None,
) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, {**_VERIFIED, "contract": remembered}, repo=_REPO)
    monkeypatch.setattr(org, "running_contract", lambda: running)
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", per_contract)
    adopted: list[str] = []

    def adopt_pending(pr_id: str, version: str, contract: str | None,
                      **_kw: Any) -> dict[str, Any]:
        adopted.append(pr_id)
        return {"adopted": True, "pr": pr_id}

    devops = types.SimpleNamespace(adopt_pending=types.SimpleNamespace(remote=adopt_pending))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    line = org.restore_pending_pr({"DevOps": devops}, store, repo=_REPO)
    assert adopted == ["11"] and line is not None and "HOLDING" in line


def test_holding_per_contract_is_off_by_default() -> None:
    from sis import config

    assert config.key_for("loop.hold_per_contract").default is False


# --- OMNI-282: one remembered PR per contract --------------------------------


_OTHER: dict[str, Any] = {**_VERIFIED, "pr_id": "12", "contract": "sum_of_divisors",
                          "canary": {"version": "feature/story-59@12"}}


def test_another_contracts_pr_does_not_replace_the_remembered_one(tmp_path: Path) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)    # PR 11, for sort
    org.remember_pending_pr(store, _OTHER, repo=_REPO)      # PR 12, for sum_of_divisors
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11", "12"]
    org.forget_pending_pr(store, "12")
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11"]


def test_a_record_written_before_omni_282_is_still_read(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save_state(org.PENDING_PR_KEY, {"pr_id": "11", "version": "v", "repo": _REPO,
                                          "contract": "sort", "since": "2026-01-01T00:00:00+00:00"})
    org.remember_pending_pr(store, _OTHER, repo=_REPO)
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11", "12"]


def test_each_contracts_remembered_pr_is_restored_on_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(tmp_path)
    org.remember_pending_pr(store, _VERIFIED, repo=_REPO)
    org.remember_pending_pr(store, _OTHER, repo=_REPO)
    monkeypatch.setattr(org, "running_contract", lambda: "sort")
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", "true")
    adopted: list[str] = []

    def adopt_pending(pr_id: str, version: str, contract: str | None,
                      **_kw: Any) -> dict[str, Any]:
        adopted.append(pr_id)
        return {"adopted": True, "pr": pr_id}

    devops = types.SimpleNamespace(adopt_pending=types.SimpleNamespace(remote=adopt_pending))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    line = org.restore_pending_pr({"DevOps": devops}, store, repo=_REPO)
    assert adopted == ["11"]
    assert line is not None and "HOLDING" in line and "PR 12" in line and "not held" in line
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["11", "12"]


def test_multi_actor_restore_pending_pr_restores_every_active_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OMNI-397: multi-actor bootstrap restores remembered PRs for every watched actor."""
    store = _store(tmp_path)
    org.remember_pending_pr(store, {**_VERIFIED, "pr_id": "21", "contract": "actor_a"}, repo=_REPO)
    org.remember_pending_pr(store, {**_VERIFIED, "pr_id": "22", "contract": "actor_b"}, repo=_REPO)
    org.remember_pending_pr(store, {**_VERIFIED, "pr_id": "23", "contract": "other_c"}, repo=_REPO)
    monkeypatch.setattr(org, "running_contract", lambda: "sum_of_divisors")
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", "true")
    adopted: list[str] = []

    def adopt_pending(pr_id: str, version: str, contract: str | None,
                      **_kw: Any) -> dict[str, Any]:
        adopted.append(pr_id)
        return {"adopted": True, "pr": pr_id, "merged": True, "promoted": True,
                "contract": contract}

    devops = types.SimpleNamespace(adopt_pending=types.SimpleNamespace(remote=adopt_pending))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    line = org.restore_pending_pr(
        {"DevOps": devops}, store, repo=_REPO, contracts=("actor_a", "actor_b"))
    assert adopted == ["21", "22"]
    assert line is not None and "PR 23" in line and "not held" in line
    assert [r["pr_id"] for r in org.remembered_prs(store)] == ["23"]


def test_the_vcs_is_asked_for_the_contract_this_run_is_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[tuple[Any, ...]] = []

    def remote(*args: Any) -> None:
        asked.append(args)

    devops = types.SimpleNamespace(adopt_open_pr=types.SimpleNamespace(remote=remote))
    monkeypatch.setattr(org.ray, "get", lambda ref: ref)
    monkeypatch.setenv("SIS_HOLD_PER_CONTRACT", "true")
    monkeypatch.setenv("SIS_CONTRACT", "sort")
    org.hold_for_open_prs({"DevOps": devops}, _store(tmp_path), "sum_of_divisors")
    assert asked == [("sum_of_divisors", True)]


def _deployment(pending_contract: str | None) -> dict[str, Any]:
    model = SelfModel.__ray_actor_class__()  # type: ignore[attr-defined]
    if pending_contract is not None:
        model.set_pr_contract("11", pending_contract)
    model.set_slot("green", "feature/story-58@11")
    model.set_pending_pr("11")
    deployment: dict[str, Any] = model.deployment()
    return deployment


@pytest.mark.parametrize(("per_contract", "pending", "holds"), [
    (True, "sort", False),              # on: another contract's canary does not hold
    (True, "sum_of_divisors", True),    # on: its own
    (True, None, True),                 # on: an unknown contract holds every run
    (True, "", True),                   # on: empty contract fails closed
    (False, "sort", True),              # off: as before
])
def test_a_surviving_canary_holds_only_the_runs_it_should(
    per_contract: bool, pending: str | None, holds: bool
) -> None:
    deployment = _deployment(pending)
    held = loop.holding_canary({"": deployment}, "sum_of_divisors", per_contract=per_contract)
    assert held == ("feature/story-58@11" if holds else None)


def test_devops_adopts_another_contracts_pr_on_a_surviving_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-282: with loop.hold_per_contract on, a detached cluster still holding
    # contract A's PR must not block adopting contract B's PR via adopt_open_pr
    # or adopt_pending. Off (or same/unknown contract), green stays untouched.
    from sis import roles
    from sis.adapters import InMemoryCloud, InMemoryTelemetry, InMemoryVersionControl

    def _remote_proxy(obj: Any) -> Any:
        class _Proxy:
            def __getattr__(self, name: str) -> Any:
                attr = getattr(obj, name)
                return types.SimpleNamespace(remote=attr)
        return _Proxy()

    sm = SelfModel.__ray_actor_class__()  # type: ignore[attr-defined]
    tel = InMemoryTelemetry()
    vcs = InMemoryVersionControl(tel, default_base="develop")
    cloud = InMemoryCloud(tel)

    class _WS:
        def open_prs(self) -> list[Any]:
            return vcs.open_prs()

        def get_pr(self, pr_id: str, path: str | None = None) -> Any:
            return vcs.get_pr(pr_id, path=path)

        def emit(self, event: str, **fields: Any) -> None:
            tel.emit(event, **fields)

        def promote(self, version: str, contract: str = "") -> Any:
            return cloud.promote(version)

        def live_version(self, contract: str = "") -> str | None:
            return cloud.live_version()

        def rollback(self, version: str, contract: str = "") -> None:
            cloud.rollback(version)

        def reads_base_branch(self) -> bool:
            return False

        def live_target_source(self, path: str) -> str:
            return ""

    # Open PR-1 for contract A ("sort") and seed detached SelfModel holding it.
    vcs.create_branch("feature/story-1", base="develop")
    pr_a = vcs.open_pr("feature/story-1", "Optimise sort: 1 step (OMNI-1)",
                       artifact="def f(): return 0\n", path="runtime/target.py")
    sm.set_pr_contract(pr_a.id, "sort")
    sm.set_slot("green", f"feature/story-1@{pr_a.id}", "sort")
    sm.set_pending_pr(pr_a.id, "sort")

    # Open PR-2 for contract B ("sum_of_divisors") on the VCS.
    vcs.create_branch("feature/story-2", base="develop")
    pr_b = vcs.open_pr("feature/story-2", "Optimise sum_of_divisors: 1 step (OMNI-2)",
                       artifact="def f(): return 1\n", path="runtime/target.py")

    devops = object.__new__(roles.DevOps.__ray_actor_class__)  # type: ignore[attr-defined]
    devops.name, devops.role = "DevOps", "DevOps"
    devops._ws = _remote_proxy(_WS())
    devops._sm = _remote_proxy(sm)
    devops._serve_clouds = {}
    devops._pr_backend = {}
    monkeypatch.setattr(roles.ray, "get", lambda ref: ref)

    # Off: PR-1 holds every run already, so nothing else is adopted.
    assert devops.adopt_open_pr() is None
    assert sm.deployment()["pending_pr"] == pr_a.id

    # On: adopt_open_pr adopts contract B's PR even though PR-1 is held for "sort",
    # and each has its own slot (OMNI-357).
    adopted = devops.adopt_open_pr("sum_of_divisors", per_contract=True)
    assert adopted is not None and adopted["adopted"] is True and adopted["pr"] == pr_b.id
    assert sm.deployment("sum_of_divisors")["pending_pr"] == pr_b.id
    assert sm.deployment("sum_of_divisors")["pending_contract"] == "sum_of_divisors"
    assert sm.deployment("sort")["pending_pr"] == pr_a.id

    # And once PR-B merges, observe_merge promotes it.
    vcs.simulate_human_merge(pr_b.id)
    merged = devops.observe_merge(pr_b.id)
    assert merged["merged"] is True and merged["promoted"] is True


# --- OMNI-372 (H24): lagging open_prs() must not wedge an already-live slot --


def test_already_live_observation_writes_no_duplicate_decision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seen = {"adopted": True, "pr": "13", "merged": True, "promoted": False,
            "reason": "already live", "open": ["13"], "contract": "sort"}
    assert org.decision_result(seen) is None
    assert org.decision_result(seen, merged_by="agent") is None
    hold, line = _decide(monkeypatch, tmp_path, seen)
    assert hold is False
    assert line is not None and "already live" in line
    assert _store(tmp_path).events() == []


def test_observe_merge_already_live_releases_only_its_own_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sis import roles
    from sis.adapters import InMemoryCloud, InMemoryTelemetry, InMemoryVersionControl

    def _remote_proxy(obj: Any) -> Any:
        class _Proxy:
            def __getattr__(self, name: str) -> Any:
                return types.SimpleNamespace(remote=getattr(obj, name))
        return _Proxy()

    sm = SelfModel.__ray_actor_class__()  # type: ignore[attr-defined]
    tel = InMemoryTelemetry()
    vcs = InMemoryVersionControl(tel, default_base="develop")
    cloud = InMemoryCloud(tel)
    lagging_open: list[PullRequest] = []

    class _WS:
        def open_prs(self) -> list[Any]:
            return list(lagging_open)

        def get_pr(self, pr_id: str, path: str | None = None) -> Any:
            return vcs.get_pr(pr_id, path=path)

        def emit(self, event: str, **fields: Any) -> None:
            tel.emit(event, **fields)

        def promote(self, version: str, contract: str = "") -> Any:
            return cloud.promote(version)

        def live_version(self, contract: str = "") -> str | None:
            return cloud.live_version()

        def rollback(self, version: str, contract: str = "") -> None:
            cloud.rollback(version)

        def reads_base_branch(self) -> bool:
            return False

        def live_target_source(self, path: str) -> str:
            return ""

    vcs.create_branch("feature/story-1", base="develop")
    pr_1 = vcs.open_pr("feature/story-1", "Optimise sort: 1 step (OMNI-1)",
                       artifact="def f(): return 1\n", path="runtime/target.py")
    sm.set_pr_contract(pr_1.id, "sort")
    sm.set_slot("green", f"feature/story-1@{pr_1.id}", "sort")
    sm.set_pending_pr(pr_1.id, "sort")

    devops = object.__new__(roles.DevOps.__ray_actor_class__)  # type: ignore[attr-defined]
    devops.name, devops.role = "DevOps", "DevOps"
    devops._ws = _remote_proxy(_WS())
    devops._sm = _remote_proxy(sm)
    devops._serve_clouds = {}
    devops._pr_backend = {}
    monkeypatch.setattr(roles.ray, "get", lambda ref: ref)

    # PR-1 merges and promotes; slot is now free.
    vcs.simulate_human_merge(pr_1.id)
    assert devops.observe_merge(pr_1.id)["promoted"] is True
    assert sm.deployment("sort")["pending_pr"] is None

    # Simulate GitHub's open_prs() index lagging behind the merge by one tick.
    lagging_open.append(PullRequest(id=pr_1.id, branch=pr_1.branch, title=pr_1.title))
    adopted = devops.adopt_open_pr("sort", per_contract=True)
    assert adopted is not None and adopted["merged"] is True
    assert adopted["promoted"] is False and adopted["reason"] == "already live"
    assert sm.deployment("sort")["pending_pr"] is None
    assert sm.deployment("sort")["slots"]["green"] is None

    # Calling observe_merge on an old already-live PR must not clear a newer PR's hold.
    vcs.create_branch("feature/story-2", base="develop")
    pr_2 = vcs.open_pr("feature/story-2", "Optimise sort: 1 step (OMNI-2)",
                       artifact="def f(): return 2\n", path="runtime/target.py")
    sm.set_pr_contract(pr_2.id, "sort")
    sm.set_slot("green", f"feature/story-2@{pr_2.id}", "sort")
    sm.set_pending_pr(pr_2.id, "sort")
    again = devops.observe_merge(pr_1.id)
    assert again["reason"] == "already live"
    assert sm.deployment("sort")["pending_pr"] == pr_2.id
