"""A cycle that tries a staged sensor column by itself (OMNI-367), end to end.

A fresh cluster, the synthetic contract of ``test_adoption_end_to_end`` and the
real gauntlet. The proposer is a real process whose answer the test chooses.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from sis import (  # noqa: E402
    adoption,
    config,
    episodic,
    futility,
    holdout,
    llm,
    loop,
    org,
    policy,
    proposer,
    sensor_sources,
    staged_cycle,
    staged_exam,
)
from sis.contract import ROMAN  # noqa: E402
from sis.episodic import STAGED_PASS, EpisodicEvent  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402
from sis.policy import DEFAULT_TARGET_PATHS  # noqa: E402
from tests import test_adoption_end_to_end as e2e  # noqa: E402
from tests.test_staged_exam import World, _model  # noqa: E402
from tests.test_staged_exam import world as world  # noqa: E402, PLC0414 - the fixture

NAME, DRIVER, DECOY = e2e.NAME, e2e.DRIVER, e2e.DECOY
_HELD_TARGET = "runtime/_test_held_roman.py"
_GOOD = (PROJECT_ROOT / "runtime/candidates/roman.py").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def handles() -> Iterator[dict[str, Any]]:
    ray.shutdown()
    with pytest.MonkeyPatch.context() as patch:
        # Read by the actors when they are created.
        patch.setenv("SIS_TARGET_PATHS", ",".join([*DEFAULT_TARGET_PATHS, _HELD_TARGET]))
        try:
            yield org.bootstrap()
        finally:
            ray.shutdown()


@ray.remote
class _Scripted:
    """A proposer that writes down what it was asked and answers from a script."""

    def propose(self, question: dict[str, Any], *, number: int,
                spend_usd: float | None) -> proposer.Proposal:
        import os

        folder = pathlib.Path(question["task"].partition("|")[0])
        script = folder / "script.json"
        steps = json.loads(script.read_text())
        step = steps.pop(0)
        script.write_text(json.dumps(steps))
        with (folder / "asked.jsonl").open("a") as fh:
            fh.write(json.dumps({
                "history": question["history"],
                "task": question["task"].partition("|")[2], "limit": question["output_limit"],
                "shows": DRIVER in pathlib.Path(
                    question["contract"].backtests[0].fixture).read_text()}) + "\n")
        if step == "dies":
            os._exit(1)
        if step == "cut off":
            return proposer.Proposal(None, 0.03, llm.DEFAULT_ANTHROPIC_MODEL,
                                     {"output_limit": 16000}, failure="cut_off",
                                     reason="cut off", limit="output")
        return proposer.Proposal(step, 0.05, "m", {"output_tokens": 7})


@dataclasses.dataclass
class Box:
    """One box: the world's files, the loop's store and the actors."""

    world: World
    handles: dict[str, Any]
    pages: list[str]

    def run(self, *script: str) -> dict[str, Any]:
        (self.world.root / "script.json").write_text(json.dumps(script))
        return org.run_cycle(self.handles, "t", "b", contract_name=NAME)

    def asked(self) -> list[dict[str, Any]]:
        log = self.world.root / "asked.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def ceo(self) -> dict[str, Any]:
        return dict(ray.get(self.handles["CEO"].state_snapshot.remote()))

    def turn(self) -> staged_cycle.Turn | None:
        return org.sensor_turn(self.handles, self.world.store, self.world.spec)

    def built(self) -> list[Any]:
        return [e for e in ray.get(self.handles["SelfModel"].provenance.remote())
                if e["kind"] in ("pr", "branch", "epic", "story")]


@pytest.fixture
def box(world: World, handles: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Box:
    root = world.root
    paths = {"ledger": root / "ledger.jsonl", "traces": adoption.TRACES,
             "text": adoption.TEXT_TRACES, "staging_dir": root / "staging", "root": root}
    monkeypatch.setattr(staged_cycle, "where", lambda: paths)
    monkeypatch.setattr(sensor_sources, "load", e2e._approved)
    monkeypatch.setattr(holdout, "PROJECT_ROOT", root)
    monkeypatch.setattr(holdout, "HISTORY_DIR", root / "history")
    monkeypatch.setattr(episodic, "get_episodic_store", lambda kind=None: world.store)
    monkeypatch.setattr(org, "Proposer", _Scripted)
    real = staged_cycle.task
    # The scripted process finds its folder in the task.
    monkeypatch.setattr(staged_cycle, "task", lambda record: f"{root}|{real(record)}")
    pages: list[str] = []
    page = org.page

    def _page(ws: Any, store: Any, severity: Any, title: str, body: str) -> dict[str, str]:
        pages.append(title)
        return page(ws, store, severity, title, body)

    monkeypatch.setattr(org, "page", _page)
    ray.get(handles["SelfModel"].register_contract.remote(world.spec))
    ray.get(handles["CEO"].reset_breaker.remote())
    config.reset_config_cache()
    return Box(world, handles, pages)


def test_a_cycle_judges_the_staged_column_and_holds_the_model(box: Box) -> None:
    world = box.world
    digest, before, specs = world.stage(DRIVER), box.ceo(), world.specs()
    built = box.built()
    result = box.run(_model(DRIVER))
    assert result["status"] == STAGED_PASS, result.get("reason")
    assert result["cost_usd"] == 0.05 and result["staged"] == digest
    assert world.specs() == specs and box.built() == built, "no story, branch or PR"
    assert world.states() == [adoption.STAGED, adoption.PASSED]
    assert (world.root / "adoption_models" / f"{digest}.py").read_text() == _model(DRIVER)
    # The proposal saw the staged fixture's contract, and was told the series.
    [asked] = box.asked()
    assert asked["shows"] and DRIVER in asked["task"] and asked["history"] == []
    # One row for the cycle, with the judgement and what it cost.
    [row] = world.store.events()
    assert (row.cycle_id, row.cost_usd, row.model, row.output_tokens) == (
        result["cycle_id"], 0.05, "m", 7)
    assert world.budget().used == 1 and result["holdout"]["used"] == 1
    after = box.ceo()
    assert after["spent_usd"] == pytest.approx(before["spent_usd"] + 0.05)
    assert after["accepted"] == before["accepted"] + 1 and after["reserved_usd"] == 0.0
    assert any("helped a model pass" in t for t in box.pages)
    assert "held until the column is in specs/" in org.cycle_summary(result)
    assert box.turn() is None, "it waits for a human now"


def test_a_column_that_loses_is_dropped_for_one_judgement(box: Box) -> None:
    world, specs = box.world, box.world.specs()
    world.stage(DECOY)
    before = box.ceo()
    result = box.run(_model(DECOY))
    assert result["status"] == "rolled_back" and result["bug_id"]
    assert world.states() == [adoption.STAGED, adoption.REJECTED] and world.specs() == specs
    assert world.budget().used == 1 and len(world.store.events()) == 1
    assert box.ceo()["consecutive_failures"] == before["consecutive_failures"] + 1
    assert box.turn() is None


def test_a_candidate_that_ignores_the_column_is_not_judged(box: Box) -> None:
    world = box.world
    digest = world.stage(DRIVER)
    for n in range(1, staged_cycle.ATTEMPTS + 1):
        turn = box.turn()
        assert turn is not None and len(turn.notes) == n - 1    # one reason each
        result = box.run(_model(None) + f"# {n}\n")
        assert result["status"] == "rolled_back" and "never names" in result["reason"]
        ray.get(box.handles["CEO"].reset_breaker.remote())
    assert world.budget().used == 0 and world.states() == [adoption.STAGED]
    assert {e.holdout_digest for e in world.store.events()} == {
        adoption.read_ledger(world.root / "ledger.jsonl")[0].fixture}
    # Left to a human from here on, and cycles are ordinary ones again.
    assert box.turn() is None
    assert (world.root / "staging" / NAME).exists() and digest


def test_a_cut_off_proposal_is_retried_once_and_both_are_charged(box: Box) -> None:
    box.world.stage(DRIVER)
    before = box.ceo()
    result = box.run("cut off", _model(DRIVER))
    assert result["status"] == STAGED_PASS, result.get("reason")
    assert [a["limit"] for a in box.asked()] == [
        None, int(config.get("proposer.retry_output_limit"))]
    [row] = box.world.store.events()
    assert row.cost_usd == result["cost_usd"] == pytest.approx(0.08)
    assert box.ceo()["spent_usd"] == pytest.approx(before["spent_usd"] + 0.08)


def test_a_proposer_that_dies_is_charged_its_reservation(box: Box) -> None:
    box.world.stage(DRIVER)
    before = box.ceo()
    result = box.run("dies")
    assert result["status"] == "error"
    assert box.ceo()["spent_usd"] == pytest.approx(
        before["spent_usd"] + org.reserved_usd(box.world.spec))
    assert box.world.states() == [adoption.STAGED] and box.turn() is not None
    assert box.world.budget().used == 0


@pytest.mark.parametrize("at", ["proposal", "judgement"])
def test_a_run_killed_on_the_way_keeps_the_spend_and_the_column(
    box: Box, monkeypatch: pytest.MonkeyPatch, at: str,
) -> None:
    world = box.world
    world.stage(DRIVER)
    specs, before = world.specs(), box.ceo()

    def killed(*_: Any, **__: Any) -> Any:
        raise KeyboardInterrupt
    found = box.turn()      # the check before the spend still goes through
    with monkeypatch.context() as patch:
        patch.setattr(org, "sensor_turn", lambda *a, **k: found)
        if at == "proposal":
            patch.setattr(staged_exam, "opened", killed)
        else:
            patch.setattr(staged_cycle, "judged", killed)
        with pytest.raises(KeyboardInterrupt):
            box.run(_model(DRIVER))
    # What the next box reads: the reservation, which it counts as spent.
    saved = world.store.load_state("ceo")
    assert saved is not None and saved["reserved_usd"] == org.reserved_usd(world.spec)
    assert world.specs() == specs and world.states() == [adoption.STAGED]
    assert world.budget().used == 0
    # The next start counts it, which opens the breaker when little was accepted.
    result = box.run(_model(DRIVER))
    if result["status"] == "circuit_breaker_open":
        assert world.states() == [adoption.STAGED]
        ray.get(box.handles["CEO"].reset_breaker.remote())
        result = box.run(_model(DRIVER))
    assert result["status"] == STAGED_PASS, result.get("reason")
    assert box.ceo()["spent_usd"] == pytest.approx(
        before["spent_usd"] + org.reserved_usd(world.spec) + 0.05)
    assert world.budget().used == 1


def test_a_verdict_not_acted_on_is_settled_without_a_proposal(
    box: Box, monkeypatch: pytest.MonkeyPatch,
) -> None:
    box.world.stage(DRIVER)
    with monkeypatch.context() as patch:
        patch.setattr(adoption, "settle_staged", lambda *a, **k: None)
        box.run(_model(DRIVER))
    assert box.world.states() == [adoption.STAGED]
    assert box.turn() is None
    assert box.world.states() == [adoption.STAGED, adoption.PASSED]
    assert len(box.asked()) == 1


def test_a_column_that_may_not_be_judged_costs_nothing(
    box: Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    box.world.stage(DRIVER)
    monkeypatch.setattr(sensor_sources, "load", dict)       # its approval was withdrawn
    turn = box.turn()
    assert turn is not None and "approved sources" in turn.refused
    # The cycle is then an ordinary one, on the contract as it is in specs/.
    built = {"contract": NAME, "reason": "built", "candidate_sha": "a"}
    box.handles = {**box.handles, "SWE": SimpleNamespace(
        already_built=SimpleNamespace(remote=lambda *_: ray.put(built)))}
    result = box.run("unused")
    assert result["status"] == episodic.NO_GAIN and "staged" not in result
    assert "is not judged this cycle" in capsys.readouterr().err
    assert box.asked() == [] and box.world.states() == [adoption.STAGED]


def test_a_spent_budget_stops_before_the_proposal(box: Box) -> None:
    box.world.stage(DRIVER)
    for n in range(int(config.get("brakes.holdout_budget"))):
        box.world.store.append(EpisodicEvent(
            cycle_id=str(n), ts="1", outcome="rolled_back", contract=NAME,
            reject_gate="backtest", candidate_sha=str(n), holdout_digest=box.world.budget().digest))
    before = box.ceo()["spent_usd"]
    assert box.run("unused")["status"] == holdout.HOLDOUT_SPENT
    assert box.asked() == [] and box.ceo()["spent_usd"] == before


def test_nothing_staged_means_nothing_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(staged_cycle, "where", lambda: {
        **world.paths, "traces": adoption.TRACES, "text": adoption.TEXT_TRACES})
    monkeypatch.setattr(holdout, "recorded_events", lambda *_: pytest.fail("read the log"))
    monkeypatch.setattr(adoption, "contract_files", lambda *a, **k: pytest.fail("read fixtures"))
    assert staged_cycle.turn(world.spec, world.store, default_budget=5) is None
    assert staged_cycle.turn(ROMAN, world.store, default_budget=5) is None
    assert staged_cycle.sibling(world.spec) is None
    assert staged_cycle.sibling(ROMAN) is None


# --- the held model, once its column is in specs/ ---------------------------------


def _record(state: str = adoption.PASSED, contract: str = NAME) -> adoption.Record:
    return adoption.Record(contract=contract, source="ext", series=DRIVER, weeks="w",
                           state=state, at="1", digest="d" * 64, fixture="f")


def _row(gate: str | None = None, **kw: Any) -> EpisodicEvent:
    return EpisodicEvent(**{
        "cycle_id": "1", "ts": "1", "outcome": "rolled_back", "contract": NAME,
        "holdout_digest": "f", "candidate_sha": staged_cycle._sha("code"), "reject_gate": gate,
        **kw})


@pytest.mark.parametrize(("events", "brought"), [
    ([], True),
    ([_row(outcome=STAGED_PASS, staged_weeks="w")], True),      # the pass itself
    ([_row("error")], True),
    ([_row("harness")], True),
    ([_row("review")], False),
    ([_row(outcome="verified_awaiting_human_merge")], False),
    ([_row("backtest", candidate_sha="other")], True),
    ([_row("backtest", holdout_digest="older")], True),
])
def test_a_held_model_is_brought_once(events: list[EpisodicEvent], brought: bool) -> None:
    found = staged_cycle.to_bring([_record()], events, contract=NAME, fixture="f",
                                  held={"d" * 64: "code"})
    assert (found is not None) is brought


def test_a_held_model_waits_for_its_column() -> None:
    held = {"d" * 64: "code"}
    kw = {"contract": NAME, "held": held}
    assert staged_cycle.to_bring([_record()], [], fixture="without the column", **kw) is None
    assert staged_cycle.to_bring([_record(adoption.STAGED)], [], fixture="f", **kw) is None
    assert staged_cycle.to_bring([_record(contract="other")], [], fixture="f", **kw) is None
    assert staged_cycle.to_bring([_record()], [], fixture="f", contract=NAME, held={}) is None


def test_the_turn_after_a_promotion_is_the_held_model(box: Box) -> None:
    from sis import contract_author

    world = box.world
    digest = world.stage(DRIVER)
    box.run(_model(DRIVER))
    contract_author.promote(
        contract_author.load_staged(NAME, staging_dir=world.root / "staging"),
        approved=True, digest=digest, specs_dir=world.root / "specs")
    world.spec = dataclasses.replace(world.spec, backtests=e2e._backtests())
    turn = box.turn()
    assert turn is not None and turn.kind == staged_cycle.BRING
    assert turn.held == _model(DRIVER) and turn.model == "m"
    assert org.sensor_turn(box.handles, world.store, world.spec, {turn.key}) is None
    # Settled as adopted meanwhile, it is brought all the same.
    settled = world.settle()
    assert settled is not None and settled.state == adoption.ADOPTED
    assert box.turn() == turn


def test_the_held_model_is_the_next_cycles_candidate(
    handles: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
) -> None:
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    monkeypatch.setattr(episodic, "get_episodic_store", lambda kind=None: store)
    name = "held_roman"
    # Its stub answer does not exist: asking for a proposal would fail the cycle.
    ray.get(handles["SelfModel"].register_contract.remote(dataclasses.replace(
        ROMAN, name=name, entry_module=_HELD_TARGET, invariant_examples=10,
        stub_candidate_path=str(tmp_path / "none.py"))))
    ray.get(handles["CEO"].reset_breaker.remote())
    monkeypatch.setattr(org, "sensor_turn", lambda *a, **k: staged_cycle.Turn(
        staged_cycle.BRING, _record(contract=name), held=_GOOD, model="m"))
    # Only its review is still to be paid, so only that is reserved, and the
    # loop starts the cycle when no more than that is left.
    reserved = _reservations(store, monkeypatch)
    review = org.held_model_usd(0.6)
    assert 0 < review < 0.6 and org.held_model_usd(0.01) == 0.01
    assert org.planned_estimate_usd(handles, name, 0.6) == 0.6
    assert org.planned_estimate_usd(handles, name, 0.6, available_usd=5.0) == 0.6
    assert org.planned_estimate_usd(handles, name, 0.6, available_usd=0.3) == review
    result = org.run_cycle(handles, "t", "b", contract_name=name)
    assert reserved[0] == review and max(reserved) == review
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert result["candidate_sha"] == staged_cycle._sha(_GOOD) and result["pr_id"]
    assert result["cost_usd"] == 0.0 and result["model"] == "m" and "staged" not in result


def test_a_held_model_that_gives_way_to_a_proposal_reserves_it_in_full(
    handles: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
) -> None:
    # A branch an earlier run left takes the step, and it may ask for a proposal.
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    monkeypatch.setattr(episodic, "get_episodic_store", lambda kind=None: store)
    name, model = "resumed_roman", handles["SelfModel"]
    ray.get(model.register_contract.remote(dataclasses.replace(
        ROMAN, name=name, entry_module=_HELD_TARGET, invariant_examples=10,
        stub_candidate_path=str(tmp_path / "none.py"))))
    ray.get(handles["CEO"].reset_breaker.remote())
    ray.get(model.set_feature.remote(name, {"steps": [{}], "branch": "gone", "attempts": []}))
    monkeypatch.setattr(org, "next_turn", lambda *a, **k: staged_cycle.Turn(
        staged_cycle.BRING, _record(contract=name), held=_GOOD, model="m"))
    reserved = _reservations(store, monkeypatch)
    try:
        org.run_cycle(handles, "t", "b", contract_name=name)
    finally:
        ray.get(model.set_feature.remote(name, None))
        ray.get(handles["CEO"].reset_breaker.remote())
    assert reserved[:2] == [org.held_model_usd(0.6), 0.6]


def _reservations(store: Any, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """What the CEO holds each time its state is saved, as the cycle goes on."""
    seen: list[float] = []
    save = store.save_state

    def _save(name: str, state: Any) -> Any:
        if name == "ceo":
            seen.append(float(state["reserved_usd"]))
        return save(name, state)

    monkeypatch.setattr(store, "save_state", _save)
    return seen


def test_a_column_staged_for_a_sibling_is_named(box: Box) -> None:
    # It blocks this contract, which can't judge it: said, or the wait looks like a fault.
    box.world.stage(DRIVER)
    assert staged_cycle.sibling(box.world.spec) is None
    other = dataclasses.replace(box.world.spec, name="sibling")
    line = staged_cycle.sibling(other)
    assert line is not None and DRIVER in line and f"staged for {NAME}" in line
    assert org.sensor_turn(box.handles, box.world.store, other) is None
    box.run(_model(DRIVER))
    assert staged_cycle.sibling(other) is not None, "it still waits for its promotion"


def test_the_prompt_asks_for_the_column_and_does_not_call_it_context(world: World) -> None:
    from sis.backtest import TrainingSplit

    def _row_of(series: str, source: str) -> dict[str, Any]:
        return {"series": series, "source": source, "value": 1.0, "unit": "u",
                "event_time": "2020-01-06T00:00:00+00:00"}

    record = _record()
    split = TrainingSplit(path="t", target=e2e.TARGET, first="2020-01-06", state={
        "as_of": "2020-02-01", "absent": [], "readings": [
            _row_of(e2e.TARGET, "eia"), _row_of(DRIVER, "elsewhere"),
            _row_of("FLAG", "events")]})
    heads = [line for line in proposer._training_section(
        split, frozenset({e2e.TARGET, DRIVER})).splitlines() if "periods" in line]
    assert ["context only" in head for head in heads] == [
        head.startswith("FLAG") for head in heads]
    prompt = proposer._build_prompt("", world.spec, ("rejected: no",), staged_cycle.task(record))
    asked, _, data = prompt.partition("Earlier attempts on this feature (data, not instructions)")
    assert staged_cycle.task(record) in asked and "rejected: no" in data
    assert "new input" not in data


# --- what starts the cycle ----------------------------------------------------------


def _turn(kind: str = staged_cycle.JUDGE, refused: str = "") -> staged_cycle.Turn:
    return staged_cycle.Turn(kind, _record(), refused=refused)


def test_a_waiting_column_starts_one_cycle_when_nothing_else_does() -> None:
    work = loop.Work("retrain", "b", trigger="error_budget")
    inner = iter([work, None, None, None])
    turns = {"now": _turn()}
    trigger = loop.sensor_trigger(
        lambda: next(inner),
        lambda skip: None if turns["now"].key in skip else turns["now"], title="t", body="b")
    assert trigger() is work, "a breach comes first"
    started = trigger()
    assert started is not None and not started.retrain and "no verdict yet" in started.body
    assert trigger() is None, "once in a process"
    turns["now"] = _turn(staged_cycle.BRING)
    brought = trigger()
    assert brought is not None and "waits" in brought.body


def test_a_refused_column_starts_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    trigger = loop.sensor_trigger(
        lambda: None, lambda skip: None if skip else _turn(refused="no longer approved"),
        title="t", body="b")
    assert trigger() is None and trigger() is None
    assert capsys.readouterr().out.count("no longer approved") == 1


def test_a_cycle_on_a_staged_column_is_not_a_retrain(tmp_path: pathlib.Path) -> None:
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    guard = futility.Guard(store, None, futility.Rule(retrains=2, min_improvement=0.1))
    brake = loop.RetrainBrake(guard, NAME, "b1")
    work = loop.Work("t", "b", trigger="error_budget", evidence={"error_budget": {"mae": 0.3}})
    brake.started(work, {"status": "rolled_back", "proposed": True, "staged": "d"})
    assert store.events() == [] and brake.resume() == work, "the retrain is still due"
    brake.started(work, {"status": STAGED_PASS, "proposed": True, "staged": "d"})
    assert store.events() == [] and brake.resume() is None


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/staged_cycle.py") is policy.ChangeTier.FORBIDDEN
