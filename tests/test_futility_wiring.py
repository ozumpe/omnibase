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

from sis import futility, loop
from sis.adapters import InMemoryNotifier, InMemoryTelemetry
from sis.episodic import JsonlEpisodicStore
from sis.futility import Guard, Rule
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
            result = {"status": "rolled_back", "spec_id": f"spec-{len(self.cycles)}",
                      "proposed": True}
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
    assert [r.cycle_id for r in started] == ["spec-1", "spec-2", "spec-3"]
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
        "spec-1", "spec-2"]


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
    brake.started(work, {"status": "rolled_back", "spec_id": "s", "proposed": True})
    assert [r.cycle_id for r in futility.retrains(run.store.events(), C, "b1")] == ["s"]


def test_the_basis_names_the_training_split(tmp_path: pathlib.Path) -> None:
    from sis.error_series import forecast_contract

    twin = forecast_contract("ca_price_wholesale")
    basis = loop.futility_basis(twin)
    if twin.training is None:
        assert basis == "training=none"
    else:
        assert basis.startswith(f"training={twin.training.first}..")
        assert ",".join(twin.training.series()) in basis
    assert loop.futility_basis(SimpleNamespace(training=None)) == "training=none"  # type: ignore[arg-type]
