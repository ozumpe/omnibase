"""OMNI-231 (M42): the model-error trigger asks the futility stop before each retrain.

A breach no retrain can fix keeps the error over budget. Driven through
:func:`sis.loop.run_loop` with a growing canned series, the trigger starts
``futility_retrains`` cycles, the next firing is refused with one "likely
missing input" page, and nothing starts after it until a reset or a new input.
"""

from __future__ import annotations

import datetime
import pathlib
import threading
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from sis import futility, loop
from sis.adapters import InMemoryNotifier, InMemoryTelemetry
from sis.episodic import EpisodicEvent, JsonlEpisodicStore
from sis.futility import Guard, Rule
from sis.holdout import recorded_events
from sis.prediction_error import Step
from tests.test_futility import Ticking

START = datetime.datetime(2026, 1, 5, tzinfo=datetime.UTC)
C = "ca_price_wholesale"
RULE = Rule(retrains=3, min_improvement=0.05)
# Two windows of two weeks in a row: a standing breach fires every four weeks.
SETTINGS = SimpleNamespace(mae_budget=0.10, breach_weeks=4, skill_floor=0.0, window_weeks=2,
                           min_weeks=2)


def _series(errors: Sequence[float]) -> list[Step]:
    out = []
    for i, error in enumerate(errors):
        week = START + datetime.timedelta(weeks=i)
        out.append(Step(week=week, at=week + datetime.timedelta(days=2), predicted=5.0 + error,
                        actual=5.0, error=error, climatology=None, climatology_error=None))
    return out


class _Run:
    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
        self.notifier = InMemoryNotifier(InMemoryTelemetry())
        self.guard = Guard(self.store, self.notifier, RULE, history_dir=tmp_path / "history",
                           clock=Ticking())
        self.cycles: list[loop.Work] = []
        self.error_pages: list[str] = []

    def drive(self, errors: Sequence[float], *, basis: str = "b1") -> None:
        """One week more of *errors* each tick, through the loop and the brake."""
        budget, floor, window = loop.model_error_rules(SETTINGS)
        brake = loop.RetrainBrake(self.guard, C, basis, target="T")
        shown: list[Step] = []
        pending = _series(errors)
        trigger = loop.model_error_trigger(
            lambda: list(shown), budget=budget, floor=floor, window_weeks=window,
            title="t", body="b", page=lambda title, _: self.error_pages.append(title),
            may_start=brake.may_start, acted=brake.acted())

        def poll() -> loop.Tick:
            shown.append(pending.pop(0))
            return loop.Tick(breaker_open=False, budget_ok=True, work=trigger())

        def run_cycle(work: loop.Work) -> dict[str, Any]:
            self.cycles.append(work)
            # One open plan, so one spec id for every cycle: each retrain is
            # its own record all the same (OMNI-255).
            result = {"status": "rolled_back", "spec_id": "plan-1",
                      "cycle_id": f"cycle-{len(self.cycles)}", "proposed": True}
            brake.started(work, result)
            return result

        stop = threading.Event()

        def sleep(_: float) -> None:
            if not pending:
                stop.set()

        loop.run_loop(poll, run_cycle, interval_s=0, stop_event=stop, sleep=sleep)

    def stops(self) -> list[str]:
        return [n["title"] for n in self.notifier.sent() if n["title"].startswith("likely missing")]


def test_a_breach_no_retrain_fixes_starts_n_retrains_then_stops_with_one_page(
        tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    run.drive([0.30] * 40)          # ten firings' worth of breach, never better
    assert len(run.cycles) == RULE.retrains
    assert run.stops() == [f"likely missing input: {C}"]
    assert len(run.error_pages) == RULE.retrains    # the refused firing pages only once
    started = futility.retrains(run.store.events(), C, "b1")
    assert [r.cycle_id for r in started] == ["cycle-1", "cycle-2", "cycle-3"]
    assert all(r.mae is not None and abs(r.mae - 0.30) < 1e-9 for r in started)


def test_retrains_that_cut_the_error_keep_going(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    # Each four-week block is lower than the last by well over 5%, still over budget.
    run.drive([e for level in (0.60, 0.45, 0.33, 0.25, 0.19, 0.15) for e in [level] * 4])
    assert len(run.cycles) > RULE.retrains
    assert run.stops() == []


def test_a_stop_holds_across_a_restart_until_a_new_input(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    run.drive([0.30] * 40)
    assert len(run.cycles) == RULE.retrains
    run.drive([0.30] * 40)          # a new process, the same store: still stopped
    assert len(run.cycles) == RULE.retrains and len(run.stops()) == 1
    run.drive([0.30] * 4, basis="b2")    # a new input is a new basis: retraining resumes
    assert len(run.cycles) == RULE.retrains + 1


def test_a_reset_lets_retraining_start_again(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    run.drive([0.30] * 40)
    futility.reset(run.store, C, "added the refinery-outage signal by hand")
    run.drive([0.30] * 4)
    assert len(run.cycles) == RULE.retrains + 1


def test_a_new_box_does_not_act_again_on_a_firing_an_earlier_box_acted_on(
        tmp_path: pathlib.Path) -> None:
    # OMNI-252 (L79): each weekly AWS run is a new process on a new box, and the
    # scored series survives between them. A firing that still stands, with no
    # new evidence, started another paid cycle and another page every week.
    run = _Run(tmp_path)
    run.drive([0.30] * 4)                 # this week's box: the breach fires once
    assert len(run.cycles) == 1 and len(run.error_pages) == 1
    run.drive([0.30] * 4)                 # next week's box, no new scored week
    assert len(run.cycles) == 1, "a new box re-acted on the same standing firing"
    assert len(run.error_pages) == 1
    run.drive([0.30] * 8)                 # four new weeks of breach: a new firing
    assert len(run.cycles) == 2
    assert [r.cycle_id for r in futility.retrains(run.store.events(), C, "b1")] == [
        "cycle-1", "cycle-2"]


def test_the_recorded_firing_is_the_one_the_trigger_keys_on(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    run.drive([0.30] * 4)
    through = (START + datetime.timedelta(weeks=3)).date().isoformat()
    assert loop.RetrainBrake(run.guard, C, "b1").acted() == frozenset(
        {f"error_budget@{through}"})
    # Another basis, or a reset, does not inherit it: a new input may fix it.
    assert loop.RetrainBrake(run.guard, C, "b2").acted() == frozenset()
    futility.reset(run.store, C, "added an input by hand")
    assert loop.RetrainBrake(run.guard, C, "b1").acted() == frozenset()


def test_firing_keys_from_evidence_match_the_decisions() -> None:
    from sis import model_error

    budget, floor, window = loop.model_error_rules(SETTINGS)
    fired = model_error.standing(model_error.replay(_series([0.30] * 4), budget, floor,
                                                    window_weeks=window))
    work = loop.model_error_work(fired, title="t", body="b")
    assert work is not None
    assert loop.work_firings(work) == tuple(loop.firing_key(d) for d in fired)


def test_evidence_mae_prefers_the_error_budget_window() -> None:
    assert loop.evidence_mae({"skill_decay": {"mae": 0.2}, "error_budget": {"mae": 0.3}}) == 0.3
    assert loop.evidence_mae({"skill_decay": {"mae": 0.2}}) == 0.2
    assert loop.evidence_mae({}) is None
    assert loop.evidence_mae({"error_budget": {"mae": True}}) is None


def test_a_canned_cycle_records_no_retrain(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    loop.RetrainBrake(run.guard, C, "b1").started(loop.Work("t", "b"), {"spec_id": "s"})
    assert futility.retrains(run.store.events(), C, "b1") == ()


def test_a_retrain_that_proposed_nothing_is_not_counted(tmp_path: pathlib.Path) -> None:
    # OMNI-237: a refused cycle (budget, holdout, pause) or an already-built
    # shortcut retrained nothing, so the futility stop must not count it.
    run = _Run(tmp_path)
    brake = loop.RetrainBrake(run.guard, C, "b1")
    work = loop.Work("t", "b", trigger="error_budget", evidence={"error_budget": {"mae": 0.3}})
    assert work.retrain and not loop.Work("t", "b").retrain
    for status in ("budget_denied", "holdout_spent", "paused", "no_gain"):
        brake.started(work, {"status": status, "spec_id": status})
    assert futility.retrains(run.store.events(), C, "b1") == ()
    brake.started(work, {"status": "error", "spec_id": "s", "cycle_id": "c0",
                         "proposed": False})          # the proposer failed (OMNI-254)
    assert futility.retrains(run.store.events(), C, "b1") == ()
    brake.started(work, {"status": "rolled_back", "spec_id": "s", "cycle_id": "c1",
                         "proposed": True})
    assert [r.cycle_id for r in futility.retrains(run.store.events(), C, "b1")] == ["c1"]


def test_retrains_of_one_open_plan_are_each_counted(tmp_path: pathlib.Path) -> None:
    # OMNI-255: recorded under the plan's spec id, the second retrain of a
    # plan still open read as a copy of the first and was dropped, with its
    # futility count and the firings it acted on.
    run = _Run(tmp_path)
    brake = loop.RetrainBrake(run.guard, C, "b1")
    for n, through in enumerate(("2026-01-26", "2026-02-23"), start=1):
        work = loop.Work("t", "b", trigger="error_budget",
                         evidence={"error_budget": {"mae": 0.3, "through": through}})
        brake.started(work, {"status": "no_change", "spec_id": "plan-1",
                             "cycle_id": f"cycle-{n}", "proposed": True})
    assert [r.cycle_id for r in futility.retrains(run.store.events(), C, "b1")] == [
        "cycle-1", "cycle-2"]
    assert brake.acted() == frozenset({"error_budget@2026-01-26", "error_budget@2026-02-23"})


def test_a_retrain_left_open_goes_on_as_the_same_retrain_in_a_batch_run(
        tmp_path: pathlib.Path) -> None:
    # OMNI-256: the weekly run stops when idle. After one cycle the firing was
    # spent, so a review's revision or another attempt never ran, and the
    # branch was left behind with the remaining --loop-max-cycles unused.
    run = _Run(tmp_path)
    budget, floor, window = loop.model_error_rules(SETTINGS)
    brake = loop.RetrainBrake(run.guard, C, "b1", target="T")
    series = _series([0.30] * 4)
    trigger = loop.model_error_trigger(
        lambda: series, budget=budget, floor=floor, window_weeks=window, title="t", body="b",
        page=lambda title, _: run.error_pages.append(title), may_start=brake.may_start,
        acted=brake.acted(), resume=brake.resume)
    # "inconclusive" too (OMNI-216): it ended the retrain after one try.
    outcomes = iter([("inconclusive", "c1"), ("review_requested", "c2"), ("rolled_back", "c3"),
                     ("inconclusive", "c4"), ("verified_awaiting_human_merge", "c5")])

    def run_cycle(work: loop.Work) -> dict[str, Any]:
        status, cycle_id = next(outcomes)
        run.cycles.append(work)
        result = {"status": status, "spec_id": "plan-1", "cycle_id": cycle_id,
                  "proposed": True}
        brake.started(work, result)
        return result

    loop.run_loop(lambda: loop.Tick(breaker_open=False, budget_ok=True, work=trigger()),
                  run_cycle, interval_s=0, max_cycles=10, stop_when_idle=True,
                  sleep=lambda _: None)
    assert [w.continued for w in run.cycles] == [False, True, True, True, True]
    assert all(w.retrain for w in run.cycles)
    assert len(run.error_pages) == 1                    # one firing, one page
    assert [r.cycle_id for r in futility.retrains(run.store.events(), C, "b1")] == ["c1"]


def test_a_retrain_is_recorded_with_the_predictor_it_started_from(
        tmp_path: pathlib.Path) -> None:
    # OMNI-299: read when the retrain is asked for, not after its cycle, which
    # may have merged a new predictor itself (OMNI-132).
    run = _Run(tmp_path)
    live = ["v1"]
    brake = loop.RetrainBrake(run.guard, C, "b1", version=lambda: live[0])
    work = loop.Work("t", "b", trigger="error_budget", evidence={"error_budget": {"mae": 0.3}})
    assert brake.may_start(0.3)
    live[0] = "v2"
    brake.started(work, {"status": "verified_awaiting_human_merge", "cycle_id": "c1",
                         "proposed": True})
    assert [r.predictor for r in futility.retrains(run.store.events(), C, "b1")] == ["v1"]


def test_a_finished_retrain_leaves_nothing_to_resume(tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    brake = loop.RetrainBrake(run.guard, C, "b1")
    work = loop.Work("t", "b", trigger="error_budget", evidence={"error_budget": {"mae": 0.3}})
    for status in ("verified_awaiting_human_merge", "no_change", "error", "budget_denied"):
        brake.started(work, {"status": status, "cycle_id": status, "proposed": True})
        assert brake.resume() is None, status
    brake.started(work, {"status": "rolled_back", "cycle_id": "r", "proposed": True})
    again = brake.resume()
    assert again is not None and again.continued and again.trigger == work.trigger
    assert brake.resume() is None                        # handed out once
    brake.started(loop.Work("t", "b"), {"status": "rolled_back", "cycle_id": "x"})
    assert brake.resume() is None                        # a canned cycle is no retrain


def test_the_basis_names_the_training_split(tmp_path: pathlib.Path) -> None:
    from sis.error_series import forecast_contract

    twin = forecast_contract("ca_price_wholesale")
    basis = loop.futility_basis(twin)
    if twin.training is None:
        assert basis == "training=none"
    else:
        assert basis.startswith(f"training={twin.training.first}..")
        assert ",".join(twin.training.series()) in basis
    assert loop.futility_basis(SimpleNamespace(training=None, backtests=())) == "training=none"  # type: ignore[arg-type]


def test_a_private_column_is_a_new_basis_though_training_does_not_show_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # PR 333 review, H7: the futility stop stayed tripped after such an adoption.
    from sis.error_series import forecast_contract

    twin = forecast_contract("ca_price_wholesale")
    if twin.training is None:
        pytest.skip("the training split is not in this checkout")
    before = loop.futility_basis(twin)
    monkeypatch.setattr(loop.holdout, "added_columns", lambda backtests: "a" * 64)
    after = loop.futility_basis(twin)
    assert after.startswith(before) and after != before


def _box(run: _Run, store_path: pathlib.Path, outcomes: Sequence[tuple[str, bool]], *,
         series: Sequence[Step], max_cycles: int) -> loop.RetrainBrake:
    """One weekly box: a fresh store and brake, the earlier boxes' logs as history."""
    budget, floor, window = loop.model_error_rules(SETTINGS)
    run.store = JsonlEpisodicStore(store_path)
    run.guard = Guard(run.store, run.notifier, RULE, history_dir=store_path.parent.parent
                      / "history", clock=run.guard.clock)
    brake = loop.RetrainBrake(run.guard, C, "b1", target="T", title="t", body="b")
    trigger = loop.model_error_trigger(
        lambda: list(series), budget=budget, floor=floor, window_weeks=window, title="t",
        body="b", page=lambda title, _: run.error_pages.append(title),
        may_start=brake.may_start, acted=brake.acted(), resume=brake.resume)
    pending = iter(outcomes)

    def run_cycle(work: loop.Work) -> dict[str, Any]:
        status, proposed = next(pending)
        run.cycles.append(work)
        result = {"status": status, "spec_id": "plan-1",
                  "cycle_id": f"cycle-{len(run.cycles)}", "proposed": proposed}
        brake.started(work, result)
        return result

    loop.run_loop(lambda: loop.Tick(breaker_open=False, budget_ok=True, work=trigger()),
                  run_cycle, interval_s=0, max_cycles=max_cycles, stop_when_idle=True,
                  sleep=lambda _: None)
    return brake


def _upload(store_path: pathlib.Path, tmp_path: pathlib.Path, name: str) -> None:
    """What the runner's sync and the next box's history fetch do with a box's log."""
    target = tmp_path / "history" / name / "episodic.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(store_path.read_bytes())


def test_a_retrain_left_open_when_the_run_ends_goes_on_on_the_next_box(
        tmp_path: pathlib.Path) -> None:
    # OMNI-287 (L91): the open retrain lived only in the loop's memory. A run
    # that ended at its cycle limit (or the spend cap, or the runner's time
    # limit) lost it with the box, and the next box read the firing as acted
    # on: nothing retried it until two new windows breached, about 8 weeks.
    run = _Run(tmp_path)
    series = _series([0.30] * 4)
    _box(run, tmp_path / "box1" / "episodic.jsonl", [("review_requested", True)],
         series=series, max_cycles=1)
    assert [w.continued for w in run.cycles] == [False]
    _upload(tmp_path / "box1" / "episodic.jsonl", tmp_path, "run1")

    _box(run, tmp_path / "box2" / "episodic.jsonl",
         [("rolled_back", True), ("verified_awaiting_human_merge", True)],
         series=series, max_cycles=10)
    assert [w.continued for w in run.cycles] == [False, True, True]
    carried = run.cycles[1]
    assert carried.retrain and carried.trigger == "error_budget"
    assert "carried over" in carried.body and "review_requested" in carried.body
    assert loop.work_firings(carried) == loop.work_firings(run.cycles[0])
    assert len(run.error_pages) == 1, "carrying a retrain on paged again"
    _upload(tmp_path / "box2" / "episodic.jsonl", tmp_path, "run2")
    events = [*recorded_events(run.store, tmp_path / "history")]
    assert [r.cycle_id for r in futility.retrains(events, C, "b1")] == ["cycle-1"]
    assert futility.open_retrain(events, C, "b1") is None    # finished on box 2

    _box(run, tmp_path / "box3" / "episodic.jsonl", [], series=series, max_cycles=10)
    assert len(run.cycles) == 3, "a finished retrain was carried on again"


def test_a_carried_retrain_that_proposed_nothing_stays_open_for_the_next_box(
        tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    brake = loop.RetrainBrake(run.guard, C, "b1", title="t", body="b")
    work = loop.Work("t", "b", trigger="error_budget",
                     evidence={"error_budget": {"mae": 0.3, "through": "2026-01-26"}})
    brake.started(work, {"status": "rolled_back", "cycle_id": "c1", "proposed": True})
    again = brake.resume()
    assert again is not None and again.continued
    brake.started(again, {"status": "error", "cycle_id": "c2", "proposed": False})
    assert brake.resume() is None                    # this box drops it, as before
    assert futility.open_retrain(run.store.events(), C, "b1") is not None
    nxt = loop.RetrainBrake(run.guard, C, "b1", title="t", body="b").resume()
    assert nxt is not None and nxt.continued and loop.evidence_mae(nxt.evidence) == 0.3
    assert loop.work_firings(nxt) == ("error_budget@2026-01-26",)


def test_a_process_reads_an_earlier_runs_open_retrain_once_and_never_after_its_own(
        tmp_path: pathlib.Path) -> None:
    run = _Run(tmp_path)
    work = loop.Work("t", "b", trigger="error_budget", evidence={"error_budget": {"mae": 0.3}})
    loop.RetrainBrake(run.guard, C, "b1").started(
        work, {"status": "review_requested", "cycle_id": "c1", "proposed": True})
    first = loop.RetrainBrake(run.guard, C, "b1")
    assert first.resume() is not None
    assert first.resume() is None                    # handed out once
    own = loop.RetrainBrake(run.guard, C, "b1")
    own.started(work, {"status": "no_change", "cycle_id": "c2", "proposed": True})
    assert own.resume() is None                      # its own retrain came first


def test_an_open_retrain_ends_with_a_close_a_new_retrain_a_stop_a_reset_or_another_basis(
        ) -> None:
    def event(n: int, outcome: str, basis: str = "b1") -> EpisodicEvent:
        return EpisodicEvent(cycle_id=f"e{n}", ts=f"2026-12-{n:02d}T00:00:00+00:00",
                                      outcome=outcome, contract=C, trigger="error_budget",
                                      trigger_basis=basis)

    opened = [event(1, futility.RETRAIN_STARTED), event(2, futility.RETRAIN_OPEN)]
    assert futility.open_retrain(opened, C, "b1") == opened[1]
    assert futility.open_retrain(opened, C, "b2") is None
    assert futility.open_retrain(opened, "other", "b1") is None
    for later in (futility.RETRAIN_CLOSED, futility.RETRAIN_STARTED, futility.FUTILE_STOPPED):
        assert futility.open_retrain([*opened, event(3, later)], C, "b1") is None, later
    reset = EpisodicEvent(cycle_id="r", ts="2026-12-03T00:00:00+00:00",
                                   outcome=futility.FUTILITY_RESET, contract=C)
    assert futility.open_retrain([*opened, reset], C, "b1") is None
    assert futility.open_retrain([*opened, event(3, futility.RETRAIN_CLOSED, "b2")],
                                 C, "b1") == opened[1]
