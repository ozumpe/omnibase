"""Forecasts more than one week ahead (OMNI-360).

The horizon is a value on the contract. At one week every interval, script,
question and fixture stays what it was; above it, neighbouring questions share
weeks, and what judges them has to know.
"""

from __future__ import annotations

import datetime
import math
import random
from dataclasses import replace
from typing import Any

import pytest

from sis import pretest, scoring
from sis.backtest import (
    Backtest,
    BacktestSkill,
    Split,
    TrainingSplit,
    build_script,
    public_backtests,
    target_changes,
)
from sis.contract import ROMAN, Determinism, FeatureContract
from sis.ports import Reading
from sis.prediction_error import climatology, questions
from sis.scoring import (
    CalibrationCheck,
    CalibrationVerdict,
    ComparisonVerdict,
    calibration,
    coverage_inflation,
    min_questions,
    paired_comparison,
)

WEEK = datetime.timedelta(weeks=1)
START = datetime.datetime(2020, 1, 3, tzinfo=datetime.UTC)
WEEKS = 350


# --- the interval ------------------------------------------------------------


def _overlapping(rng: random.Random, horizon: int, n: int = WEEKS) -> list[float]:
    """*n* sums of *horizon* neighbouring draws, each a week after the one before."""
    draws = [rng.gauss(0.0, 1.0) for _ in range(n + horizon)]
    return [sum(draws[i:i + horizon]) / math.sqrt(horizon) for i in range(n)]


def _accepted(horizon_told: int, *, weights: list[float] | None = None, runs: int = 1500) -> float:
    """How often a candidate exactly at the margin is accepted, four weeks ahead."""
    rng = random.Random(360)
    accepted = 0
    for _ in range(runs):
        noise = _overlapping(rng, 4)
        # Scores: the reference costs 10, the candidate the same on average.
        verdict = paired_comparison([10.0 + x for x in noise], [10.0] * WEEKS, margin=0.0,
                                    weights=weights, horizon=horizon_told).verdict
        accepted += verdict is ComparisonVerdict.ACCEPT
    return accepted / runs


def test_a_candidate_with_no_skill_passes_no_more_often_than_the_confidence_allows() -> None:
    # A two-sided 95% interval lets 2.5% of them through on the good side.
    # 1500 runs have a standard error of 0.4 points.
    assert _accepted(4) <= 0.025 + 3 * 0.004


def test_the_plain_interval_would_let_lucky_candidates_through() -> None:
    assert _accepted(1) > 0.10


def test_weighted_questions_keep_the_confidence_too() -> None:
    weights = [3.0 if i % 9 == 0 else 1.0 for i in range(WEEKS)]
    assert _accepted(4, weights=weights) <= 0.025 + 3 * 0.004


def test_a_clear_gain_is_still_accepted() -> None:
    rng = random.Random(1)
    noise = _overlapping(rng, 4)
    judged = paired_comparison([7.0 + x for x in noise], [10.0] * WEEKS, margin=0.10, horizon=4)
    assert judged.verdict is ComparisonVerdict.ACCEPT


def test_equal_weights_change_nothing_at_any_horizon() -> None:
    noise = _overlapping(random.Random(2), 4)
    scores = [9.0 + x for x in noise]
    plain = paired_comparison(scores, [10.0] * WEEKS, margin=0.0, horizon=4)
    assert paired_comparison(scores, [10.0] * WEEKS, margin=0.0, horizon=4,
                             weights=[2.0] * WEEKS) == plain


def test_one_week_ahead_is_the_interval_it_always_was() -> None:
    rng = random.Random(3)
    cand = [rng.uniform(0.5, 1.2) for _ in range(60)]
    ref = [rng.uniform(0.8, 1.4) for _ in range(60)]
    weights = [rng.choice([1.0, 3.0]) for _ in range(60)]
    for w in (None, weights):
        assert paired_comparison(cand, ref, margin=0.1, weights=w) \
            == paired_comparison(cand, ref, margin=0.1, weights=w, horizon=1)
    # The Student-t interval written out.
    contrast = [c - 0.9 * r for c, r in zip(cand, ref, strict=True)]
    mean = sum(contrast) / 60
    spread = math.sqrt(sum((x - mean) ** 2 for x in contrast) / 59)
    half = scoring.t_quantile(0.975, 59) * spread / math.sqrt(60)
    assert paired_comparison(cand, ref, margin=0.1).ci_high == pytest.approx(mean + half)


def test_too_few_overlapping_questions_decide_nothing() -> None:
    need = min_questions(4)
    assert need == 80 and min_questions(1) == scoring.MIN_QUESTIONS
    short = paired_comparison([1.0] * (need - 1), [2.0] * (need - 1), margin=0.0, horizon=4)
    assert short.verdict is ComparisonVerdict.UNMEASURABLE


@pytest.mark.parametrize("bad", [0, -1, 27, 4.0, True])
def test_a_horizon_is_a_small_whole_number(bad: Any) -> None:
    with pytest.raises(ValueError, match="horizon"):
        paired_comparison([1.0] * 100, [2.0] * 100, margin=0.0, horizon=bad)


# --- calibration -------------------------------------------------------------


def _passes_calibration(horizon_told: int, runs: int = 1000) -> float:
    rng = random.Random(360)
    check = CalibrationCheck(levels=(0.5,), z=2.0)
    passed = 0
    for _ in range(runs):
        pits = [0.5 * math.erfc(-x / math.sqrt(2)) for x in _overlapping(rng, 4)]
        passed += calibration(pits, check, horizon=horizon_told).verdict \
            is CalibrationVerdict.CALIBRATED
    return passed / runs


def test_a_calibrated_forecast_passes_as_often_when_its_questions_overlap() -> None:
    assert _passes_calibration(4) >= 0.95 - 3 * 0.007   # two standard errors
    assert _passes_calibration(1) < 0.90


def test_overlapping_questions_count_as_fewer() -> None:
    assert coverage_inflation(1) == pytest.approx(1.0)
    assert coverage_inflation(4) == pytest.approx(2.75)
    pits = [(i + 0.5) / 40 for i in range(40)]
    check = CalibrationCheck(min_questions=20)
    assert calibration(pits, check).verdict is CalibrationVerdict.CALIBRATED
    assert calibration(pits, check, horizon=4).verdict is CalibrationVerdict.TOO_FEW


# --- the gate's script ---------------------------------------------------------


@pytest.mark.parametrize("seeds", [None, [1, 2]])
def test_only_a_longer_horizon_changes_the_gates_script(seeds: list[int] | None) -> None:
    def script(**more: Any) -> str:
        return build_script(candidate_path="c", canonical_path="k", comparators_path="m",
                            oracle_path="o", entry="f", plan=[], scoring_path="s", seeds=seeds,
                            skill=BacktestSkill("b", 0.1, confidence=0.95), **more)

    assert script() == script(horizon=1) and "horizon" not in script()
    told = script(horizon=4)
    # Skill and gain, and for samples the calibration band too.
    assert told.count("horizon=4") == (2 if seeds is None else 3)
    compile(told, "script", "exec")


# --- the contract ---------------------------------------------------------------


def _held(n: int) -> tuple[Backtest, ...]:
    names = [(START + i * WEEK).date().isoformat() for i in range(n)]
    return tuple(Backtest(name, f"{name}_f", f"{name}_e", split=Split.HOLDOUT) for name in names)


def _contract(n: int = 350, **changes: Any) -> FeatureContract:
    made: dict[str, Any] = {
        "horizon_weeks": 4, "backtests": _held(n), "oracle_path": "specs/roman/oracle.py",
        "skill": BacktestSkill("persistence_samples", 0.1),
        "determinism": Determinism.STOCHASTIC, **changes}
    return replace(ROMAN, **made)


def test_a_contract_asks_one_week_ahead_unless_it_says_otherwise() -> None:
    assert ROMAN.horizon_weeks == 1
    assert _contract().horizon_weeks == 4


@pytest.mark.parametrize(("changes", "says"), [
    ({"horizon_weeks": 0}, "horizon"),
    ({"backtests": _held(79)}, "at least 80"),
    ({"backtests": tuple(reversed(_held(350)))}, "time order"),
    ({"backtests": (*_held(349), Backtest("last", "f", "e"))}, "named"),
    ({"determinism": Determinism.DETERMINISTIC}, "confidence"),
    ({"backtests": _held(100), "calibration": CalibrationCheck(min_questions=40)}, "count as 36"),
])
def test_a_horizon_its_episodes_cannot_judge_is_refused(changes: dict[str, Any],
                                                       says: str) -> None:
    with pytest.raises(ValueError, match=says):
        _contract(**changes)


def test_public_episodes_are_found_in_week_order(tmp_path: Any) -> None:
    assert public_backtests(str(tmp_path)) == ()
    home = tmp_path / "backtests"
    home.mkdir()
    for name in ("2020-01-10", "2020-01-03"):
        for kind in ("fixture", "expect"):
            (home / f"{name}_{kind}.json").write_text("{}")
    assert [b.name for b in public_backtests(str(tmp_path))] == ["2020-01-03", "2020-01-10"]
    (home / "2020-01-10_expect.json").unlink()
    with pytest.raises(ValueError, match="2020-01-10"):
        public_backtests(str(tmp_path))


# --- the questions, climatology and the tail --------------------------------------


def _series(n: int, value: Any = float, missing: tuple[int, ...] = ()) -> list[Reading]:
    return [Reading("eia", "S", float(value(i)), "u", START + i * WEEK,
                    START + i * WEEK + datetime.timedelta(days=5))
            for i in range(n) if i not in missing]


def test_four_weeks_ahead_asks_for_the_value_four_weeks_later() -> None:
    asked = questions(_series(12), [], target="S", horizon_weeks=4)
    assert len(asked) == 12
    first = asked[0]
    assert first.next_week == START + 4 * WEEK and first.actual == pytest.approx(4.0)
    assert max(r["value"] for r in first.state["readings"]) == pytest.approx(0.0)
    assert [q.actual for q in asked[-4:]] == [None] * 4


def test_a_missing_answer_week_is_not_replaced_by_its_neighbour() -> None:
    asked = questions(_series(12, missing=(4,)), [], target="S", horizon_weeks=4)
    assert asked[0].next_week is None and asked[0].actual is None
    assert asked[1].actual == pytest.approx(5.0)


def test_climatology_adds_the_change_over_the_same_weeks_a_year_ago() -> None:
    values = {START + i * WEEK: float(i * i) for i in range(53)}
    week = START + 52 * WEEK
    assert climatology(values, week, horizon_weeks=4) == pytest.approx(52 * 52 + 16)
    assert climatology(values, week) == pytest.approx(52 * 52 + 1)


def _training(n: int) -> TrainingSplit:
    readings = _series(n)
    return TrainingSplit("t.json", "S", START.date().isoformat(), {
        "as_of": readings[-1].known_at.isoformat(),
        "readings": [r.as_record() for r in readings], "absent": []})


def test_the_pretest_tail_hides_its_answers_at_any_horizon() -> None:
    training = _training(60)
    tail = pretest.tail(training, horizon_weeks=4)
    assert len(tail) == pretest.TAIL_WEEKS
    assert tail[-1].next_week == START + 59 * WEEK and tail[-1].week == START + 55 * WEEK
    shown = pretest.visible(training, horizon_weeks=4)
    newest = max(datetime.datetime.fromisoformat(r["event_time"])
                 for r in shown.state["readings"])
    assert newest < tail[0].week


def test_a_shock_is_measured_over_the_weeks_forecast() -> None:
    training = _training(60)
    assert set(target_changes(training)) == {1.0}
    assert set(target_changes(training, 4)) == {4.0}
    gap = replace(training, state={**training.state, "readings": [
        r for r in training.state["readings"] if not 20 <= r["value"] < 25]})
    assert set(target_changes(gap, 4)) == {4.0}
