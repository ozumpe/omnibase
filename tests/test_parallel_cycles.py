"""OMNI-353 end to end: one step works on several candidates of a feature.

Its own module and a fresh cluster. The real SWE, QA and gauntlet judge; the
proposers are real processes whose answers and timing the tests choose.
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from sis import config, episodic, holdout, org, proposer, verdict  # noqa: E402
from sis.contract import ROMAN  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402
from sis.policy import DEFAULT_TARGET_PATHS  # noqa: E402

_GOOD = (PROJECT_ROOT / "runtime/candidates/roman.py").read_text(encoding="utf-8")
_WRONG = _GOOD.replace('return "".join(parts)', 'return "".join(parts).lower()')
_NAMES = ("par_first", "par_second", "par_none", "par_dead", "par_cut", "par_stub",
          "par_errors", "par_lost", "par_built", "par_late")


@pytest.fixture(scope="module")
def workdir() -> Iterator[pathlib.Path]:
    with tempfile.TemporaryDirectory(
            dir=PROJECT_ROOT / "runtime", prefix="_test_parallel_") as tmp:
        yield pathlib.Path(tmp)


@pytest.fixture(scope="module")
def handles(workdir: pathlib.Path) -> Iterator[dict[str, Any]]:
    # Read by the actors when they are created, so set before bootstrap.
    before = os.environ.get("SIS_TARGET_PATHS")
    os.environ["SIS_TARGET_PATHS"] = ",".join(
        [*DEFAULT_TARGET_PATHS, *(_rel(workdir, name) for name in _NAMES)])
    ray.shutdown()
    try:
        yield org.bootstrap()
    finally:
        ray.shutdown()
        if before is None:
            os.environ.pop("SIS_TARGET_PATHS", None)
        else:
            os.environ["SIS_TARGET_PATHS"] = before


def _rel(workdir: pathlib.Path, name: str) -> str:
    return (workdir / f"{name}.py").relative_to(PROJECT_ROOT).as_posix()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
          handles: dict[str, Any]) -> Iterator[episodic.JsonlEpisodicStore]:
    real = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    monkeypatch.setattr(episodic, "get_episodic_store", lambda: real)
    monkeypatch.setenv("SIS_LOOP_PARALLEL_CANDIDATES", "2")
    config.reset_config_cache()
    ray.get(handles["CEO"].reset_breaker.remote())
    yield real
    config.reset_config_cache()


# How long a scripted proposer waits for a log entry before it answers anyway.
_LATEST_S = 60.0
# Logged once the step has the first proposal, or its proposer's death.
_FIRST_IN = [0, "first in"]


@ray.remote
class _Scripted:
    """A proposer process that answers as its script for its number says."""

    def __init__(self) -> None:
        self._stopped = False

    def propose(self, question: dict[str, Any], *, number: int,
                spend_usd: float) -> proposer.Proposal:
        folder = pathlib.Path(question["contract"].target_file).parent
        plan = json.loads((folder / f"{question['contract'].name}.json").read_text())[str(number)]
        log = folder / f"{question['contract'].name}.log"

        def note(what: str) -> None:
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps([number, what, time.time()]) + "\n")

        note("start")
        if plan.get("dies"):
            os._exit(1)
        # "after" names a log entry to wait for, so the order of two proposals
        # does not depend on how fast the machine is (OMNI-366).
        after = plan.get("after")
        until = time.time() + (_LATEST_S if after else plan["seconds"])
        while time.time() < until and not self._stopped:
            if after and after in [json.loads(line)[:2] for line in log.read_text().splitlines()]:
                break
            time.sleep(0.05)
        if self._stopped and plan.get("dies_when_stopped"):
            os._exit(1)
        note("stopped" if self._stopped else "end")
        if self._stopped:
            return proposer.Proposal(None, 0.02, "m", failure="stopped", reason="stopped")
        if plan.get("failure"):
            return proposer.Proposal(None, 0.03, "m", {"output_limit": 16000},
                                     failure=plan["failure"], reason=plan["reason"])
        return proposer.Proposal(plan["answer"], 0.05, "m")

    def stop(self) -> None:
        self._stopped = True


def _run(handles: dict[str, Any], workdir: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
         name: str, script: dict[int, dict[str, Any]]) -> tuple[dict[str, Any], list[list[Any]]]:
    ray.get(handles["SelfModel"].register_contract.remote(replace(
        ROMAN, name=name, entry_module=_rel(workdir, name), invariant_examples=10)))
    (workdir / f"{name}.json").write_text(json.dumps(script), encoding="utf-8")
    monkeypatch.setattr(org, "Proposer", _Scripted)
    log = workdir / f"{name}.log"
    wait, seen = ray.wait, []

    def first_in(*args: Any, **kwargs: Any) -> Any:
        ready = wait(*args, **kwargs)
        if not seen and kwargs.get("num_returns") == 1:
            seen.append(ready)
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps([*_FIRST_IN, time.time()]) + "\n")
        return ready

    with monkeypatch.context() as patch:
        patch.setattr(ray, "wait", first_in)
        result = org.run_cycle(handles, "t", "b", contract_name=name)
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    return result, [entry for entry in entries if entry[:2] != _FIRST_IN]


def _ceo(handles: dict[str, Any]) -> dict[str, Any]:
    return dict(ray.get(handles["CEO"].state_snapshot.remote()))


def test_the_first_to_pass_gets_the_pr_and_the_other_is_stopped(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _ceo(handles)
    result, log = _run(handles, workdir, monkeypatch, "par_first", {
        1: {"seconds": 120, "answer": _GOOD}, 2: {"seconds": 1, "answer": _GOOD}})
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert result["slot"] == 2 and result["pr_id"]
    # Number 1 was still at work when 2 passed: it stopped, unjudged.
    assert [entry[:2] for entry in log if entry[1] != "start"] == [[2, "end"], [1, "stopped"]]
    assert result["candidates"] == [
        {"slot": 2, "status": "verified_awaiting_human_merge", "cost_usd": 0.05},
        {"slot": 1, "status": "not_judged", "cost_usd": 0.02}]
    won, lost = store.events()
    assert (won.slot, lost.slot) == (2, 1) and won.step_id == lost.step_id is not None
    assert lost.outcome == "not_judged" and lost.cost_usd == 0.02 and lost.pr_id is None
    after = _ceo(handles)
    assert after["spent_usd"] == pytest.approx(before["spent_usd"] + 0.07)
    assert after["accepted"] == before["accepted"] + 1 and after["consecutive_failures"] == 0
    assert after["reserved_usd"] == 0.0
    saved = store.load_state("ceo")
    assert saved is not None and saved["spent_usd"] == after["spent_usd"]
    assert saved["reserved_usd"] == 0.0


def test_a_rejection_goes_on_to_the_next_candidate(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, log = _run(handles, workdir, monkeypatch, "par_second", {
        1: {"after": [2, "start"], "answer": _WRONG}, 2: {"after": _FIRST_IN, "answer": _GOOD}})
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert [c["status"] for c in result["candidates"]] == [
        "rolled_back", "verified_awaiting_human_merge"]
    # The proposals overlapped: 1 waited for 2 to start, which a sequential
    # loop would do only after 1 ended.
    at = {(n, what): when for n, what, when in log}
    assert at[2, "start"] < at[1, "end"] and at[1, "start"] < at[2, "end"]
    prs = [e for e in ray.get(handles["SelfModel"].provenance.remote()) if e["kind"] == "pr"]
    assert sum(e["ref"] == result["pr_id"] for e in prs) == 1


def test_when_none_passes_each_rejection_counts_and_no_pr_opens(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = _run(handles, workdir, monkeypatch, "par_none", {
        1: {"seconds": 0, "answer": _WRONG}, 2: {"seconds": 0, "answer": _WRONG + "\n# two\n"}})
    assert result["status"] == "rolled_back" and not result.get("pr_id")
    assert [c["status"] for c in result["candidates"]] == ["rolled_back"] * 2
    assert _ceo(handles)["consecutive_failures"] == 2
    feature = ray.get(handles["SelfModel"].feature.remote("par_none"))
    assert len(feature["rejected"]) == 2, "both are remembered for the next prompt"


def _reservation(handles: dict[str, Any], name: str) -> float:
    """What each of two proposals of the contract *name* may spend now."""
    economics = ray.get(handles["CEO"].economics.remote())
    slots = org.parallel_slots(
        replace(ROMAN, name=name), 2, judgements_left=None,
        available_usd=economics["budget_usd"] - _ceo(handles)["spent_usd"])
    assert slots is not None
    return slots.proposal_usd


def test_a_dead_proposer_costs_its_own_reservation_only(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before, reserved = _ceo(handles)["spent_usd"], _reservation(handles, "par_dead")
    result, _ = _run(handles, workdir, monkeypatch, "par_dead", {
        1: {"dies": True}, 2: {"after": _FIRST_IN, "answer": _GOOD}})
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert [c["status"] for c in result["candidates"]] == [
        "error", "verified_awaiting_human_merge"]
    assert _ceo(handles)["spent_usd"] == pytest.approx(before + reserved + 0.05)


def test_a_death_noticed_after_the_pass_costs_the_same_and_is_named(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-366 (L104): recorded at its whole reservation with "no reason recorded".
    before, reserved = _ceo(handles)["spent_usd"], _reservation(handles, "par_late")
    result, _ = _run(handles, workdir, monkeypatch, "par_late", {
        1: {"seconds": 120, "dies_when_stopped": True}, 2: {"seconds": 0, "answer": _GOOD}})
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert result["candidates"] == [
        {"slot": 2, "status": "verified_awaiting_human_merge", "cost_usd": 0.05},
        {"slot": 1, "status": "not_judged", "cost_usd": pytest.approx(reserved)}]
    after = _ceo(handles)
    assert after["spent_usd"] == pytest.approx(before + reserved + 0.05)
    assert after["reserved_usd"] == 0.0 and after["consecutive_failures"] == 0
    _, lost = store.events()
    assert lost.outcome == "not_judged" and lost.candidate_sha is None
    assert "the proposer's process ended" in (lost.reject_reason or "")
    assert not holdout.judged_holdout(lost)


def test_all_cut_off_stops_the_run_and_names_the_limit(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut = {"seconds": 0, "failure": "cut_off", "reason": "stopped at the token limit"}
    result, _ = _run(handles, workdir, monkeypatch, "par_cut", {1: cut, 2: cut})
    assert result["status"] == "rolled_back" and result["breaker_bug_id"]
    assert "2 cut off at 16000 output tokens" in _ceo(handles)["trip_reason"]


def test_a_brake_that_opens_on_the_step_is_reported_once_at_its_end(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ray.get(handles["CEO"].report_outcome.remote(success=False))
    failed = {"seconds": 0, "failure": "error", "reason": "error: RateLimit: 429"}
    result, _ = _run(handles, workdir, monkeypatch, "par_errors", {1: failed, 2: failed})
    assert [c["status"] for c in result["candidates"]] == ["error"] * 2
    assert _ceo(handles)["trip_reason"] == "consecutive failure threshold"
    assert result["breaker_bug_id"]
    saved = store.load_state("ceo")
    assert saved is not None and saved["tripped"] and saved["reserved_usd"] == 0.0


def test_an_error_of_the_step_itself_settles_it_and_repeats_no_candidate(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Review of PR 348: the reservations stayed behind, and the row of the
    # candidate reported last was written again with its cost.
    before = _ceo(handles)["spent_usd"]
    real, calls = ray.wait, []

    def wait(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("lost the cluster")
        return real(*args, **kwargs)

    monkeypatch.setattr(ray, "wait", wait)
    result, _ = _run(handles, workdir, monkeypatch, "par_lost", {
        1: {"seconds": 0, "answer": _WRONG}, 2: {"seconds": 30, "answer": _GOOD}})
    assert result["status"] == "error" and "lost the cluster" in result["reason"]
    judged, lost = store.events()
    assert judged.slot == 1 and judged.outcome == "rolled_back"
    assert lost.slot is None and lost.candidate_sha is None and lost.step_id == judged.step_id
    after = _ceo(handles)
    assert after["reserved_usd"] == 0.0 and "unsettled" not in after
    assert after["consecutive_failures"] == 2
    # What the proposal still running spent is unknown: its whole reservation.
    assert lost.cost_usd > 0.05
    assert after["spent_usd"] == pytest.approx(before + judged.cost_usd + lost.cost_usd)


def test_a_feature_already_built_is_recorded_under_its_name(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Review of PR 348: with the contract taken from the config, a step that
    # turned out to have nothing to build was recorded without a contract.
    spec = replace(ROMAN, name="par_built", entry_module=_rel(workdir, "par_built"),
                   invariant_examples=10)
    ray.get(handles["SelfModel"].register_contract.remote(spec))
    done = {"passed": False, "no_gain": True, "pr_id": None, "cost_usd": 0.0,
            "candidate_sha": "c0ffee", "contract": "par_built", "model": None,
            **verdict.carried("already built: it passes every gate", "built")}

    class _Built:
        """The real SWE, but question() finds the feature built."""

        def __getattr__(self, name: str) -> Any:
            return getattr(handles["SWE"], name)

        question = SimpleNamespace(remote=lambda *a, **k: ray.put({"done": done}))

    monkeypatch.setenv("SIS_CONTRACT", "par_built")
    config.reset_config_cache()
    result = org.run_cycle({**handles, "SWE": _Built()}, "t", "b")
    assert result["status"] == "no_gain"
    (event,) = store.events()
    assert event.contract == "par_built" and event.candidate_sha == "c0ffee"


def test_the_real_proposers_make_the_stubs_answer(
    handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
) -> None:
    ray.get(handles["SelfModel"].register_contract.remote(replace(
        ROMAN, name="par_stub", entry_module=_rel(workdir, "par_stub"), invariant_examples=10)))
    result = org.run_cycle(handles, "t", "b", contract_name="par_stub")
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert sorted(c["slot"] for c in result["candidates"]) == [1, 2]
    # Built now: the next step has nothing to do and asks for nothing.
    assert len(store.events()) == 2
