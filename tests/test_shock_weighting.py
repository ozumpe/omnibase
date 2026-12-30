"""Shock-weighted held-out scoring (OMNI-320, Phase C 5a).

Olaf, 2026-12-19: "shocks need to count more, however, the model will miss
inputs that are causing these shocks, so it may learn something but not the
right thing." A held-out week whose outcome jumped counts more only when a
known input moved with it; a jump no input explains keeps weight 1 and is
counted as a likely missing input.
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sis import gauntlet
from sis.backtest import (
    FIXTURE_SCHEMA,
    Backtest,
    BacktestSkill,
    ShockWeighting,
    Split,
    TrainingSplit,
    target_changes,
)
from sis.contract import ROMAN, Determinism, OptimizationContract, default_contract
from sis.scoring import (
    MIN_SHOCK_HISTORY,
    CalibrationCheck,
    ComparisonVerdict,
    is_shock,
    paired_comparison,
    quantile,
    shock_threshold,
    shock_weights,
    unexplained_shocks,
)

# --- the pure rules -------------------------------------------------------


def test_quantile_interpolates_between_order_statistics() -> None:
    assert quantile([0.0, 10.0], 0.5) == 5.0
    assert quantile([3.0, 1.0, 2.0], 1.0) == 3.0
    assert quantile([3.0, 1.0, 2.0], 0.0) == 1.0


def test_the_threshold_is_a_quantile_of_the_training_moves() -> None:
    moves = [0.1] * 18 + [1.0, 2.0]
    assert shock_threshold(moves, 0.9) == pytest.approx(quantile(moves, 0.9))


def test_a_threshold_needs_enough_history_and_a_moving_series() -> None:
    with pytest.raises(ValueError, match="at least"):
        shock_threshold([0.1] * (MIN_SHOCK_HISTORY - 1))
    with pytest.raises(ValueError, match="zero threshold"):
        shock_threshold([0.0] * MIN_SHOCK_HISTORY)
    with pytest.raises(ValueError):
        shock_threshold([-0.1] * MIN_SHOCK_HISTORY)


def test_a_shock_is_a_move_beyond_the_threshold() -> None:
    assert is_shock(10.0, 12.0, 1.0)
    assert is_shock(10.0, 8.0, 1.0)
    assert not is_shock(10.0, 10.5, 1.0)
    assert not is_shock(10.0, 11.0, 1.0)  # at the threshold is not beyond it


def test_only_explained_shocks_weigh_more() -> None:
    shocks = [True, True, False, False]
    explained = [True, False, True, False]
    assert shock_weights(shocks, explained, 3.0) == [3.0, 1.0, 1.0, 1.0]
    assert unexplained_shocks(shocks, explained) == 1
    with pytest.raises(ValueError):
        shock_weights(shocks, explained, 0.5)
    with pytest.raises(ValueError):
        shock_weights(shocks, explained[:2], 2.0)


def test_equal_weights_change_nothing() -> None:
    cand = [0.2, 0.3, 0.1, 0.4, 0.25]
    ref = [0.5, 0.4, 0.3, 0.6, 0.45]
    plain = paired_comparison(cand, ref, margin=0.1)
    assert paired_comparison(cand, ref, margin=0.1, weights=[2.0] * 5) == plain
    assert paired_comparison(cand, ref, margin=0.1, weights=None) == plain


def test_weights_can_turn_a_rejection_into_an_acceptance() -> None:
    # Worse on thirty ordinary weeks, far better on six weighted shocks.
    cand = [0.5] * 30 + [0.01] * 6
    ref = [0.1] * 30 + [2.0, 2.1] * 3
    assert paired_comparison(cand, ref, margin=0.1).verdict is ComparisonVerdict.REJECT
    weighted = paired_comparison(cand, ref, margin=0.1, weights=[1.0] * 30 + [5.0] * 6)
    assert weighted.verdict is ComparisonVerdict.ACCEPT


@pytest.mark.parametrize("weights", [[1.0, 2.0], [1.0, 0.0, 1.0], [1.0, -1.0, 1.0],
                                     [1.0, float("nan"), 1.0]])
def test_bad_weights_are_refused(weights: list[float]) -> None:
    with pytest.raises(ValueError):
        paired_comparison([0.1, 0.2, 0.3], [0.2, 0.3, 0.4], margin=0.0, weights=weights)


# --- the training split is the only source of the threshold --------------

_T0 = datetime(2020, 1, 6, tzinfo=UTC)


def _training(values: list[float]) -> TrainingSplit:
    readings = [{"event_time": (_T0 + timedelta(weeks=i)).isoformat(),
                 "known_at": (_T0 + timedelta(weeks=i, days=2)).isoformat(),
                 "series": "T", "source": "eia", "unit": "x", "value": v}
                for i, v in enumerate(values)]
    readings.append({**readings[0], "series": "OTHER", "value": 1000.0})
    as_of = (_T0 + timedelta(weeks=len(values), days=3)).isoformat()
    return TrainingSplit(path="t.json", target="T", first=_T0.date().isoformat(),
                         state={"as_of": as_of, "readings": readings, "absent": []})


def test_target_changes_are_the_targets_weekly_moves_in_time_order() -> None:
    split = _training([10.0, 10.5, 10.0, 13.0])
    assert target_changes(split) == pytest.approx([0.5, 0.5, 3.0])


def test_the_threshold_reads_only_the_training_split() -> None:
    # The gate fits it from target_changes(contract.training) alone, over the
    # weeks the contract forecasts (OMNI-360); the
    # held-out fixtures are not an argument, so no answer can move it.
    import inspect
    assert list(inspect.signature(target_changes).parameters) == ["training", "horizon"]


# --- the contract field ---------------------------------------------------


@pytest.mark.parametrize("kwargs", [{"context": "", "weight": 2.0},
                                    {"context": "c", "weight": 0.5},
                                    {"context": "c", "weight": 11.0},
                                    {"context": "c", "weight": True},
                                    {"context": "c", "weight": float("nan")},
                                    {"context": "c", "weight": 2.0, "quantile": 1.0},
                                    {"context": "c", "weight": 2.0, "quantile": True},
                                    {"context": "c", "weight": 2.0, "quantile": float("nan")},
                                    {"context": "c", "weight": 2.0, "quantile": 0.2}])
def test_an_incoherent_shock_weighting_is_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ShockWeighting(**kwargs)


def test_shock_weighting_needs_a_stochastic_contract_with_skill() -> None:
    assert ROMAN.shocks is None
    with pytest.raises(ValueError, match="stochastic"):
        replace(ROMAN, shocks=ShockWeighting(context="ctx", weight=2.0))


# --- the gate -------------------------------------------------------------


@dataclass(frozen=True)
class _Shocked(OptimizationContract):
    """A stochastic contract with a training split and shock weighting, for the gate."""

    training: TrainingSplit | None = None
    shocks: ShockWeighting | None = None


# 30 held-out weeks, all last known at 10.0. Weeks 1-4 jump to 12 with an
# input that moved (explained); weeks 5-6 jump to 12 with none (unexplained);
# the rest stay near 10.
_EXPLAINED = {1, 2, 3, 4}
_UNEXPLAINED = {5, 6}
_RECORDED = {n: 12.0 if n in _EXPLAINED | _UNEXPLAINED else 10.0 + 0.01 * (n % 5 - 2)
             for n in range(1, 31)}
_ORACLE = (
    "def persistence(n):\n    return 10.0\n"
    f"def context(n):\n    return {{'previous': 10.0, 'explained': n in {sorted(_EXPLAINED)}}}\n"
    "def broken(n):\n    return 'no'\n"
)
# Sees the input that explains weeks 1-4, misses 5-6, and is wide elsewhere:
# worse than persistence on ordinary weeks, far better on explained shocks.
_SEES_INPUT = ("import random\n\n"
               f"def sum_of_divisors(n, seed=0):\n"
               f"    r = random.Random(seed)\n"
               f"    if n in {sorted(_EXPLAINED)}:\n"
               "        return 12.0 + r.gauss(0.0, 0.02)\n"
               "    return 10.0 + r.gauss(0.0, 2.0)\n")


def _write(path: pathlib.Path, body: dict[str, Any]) -> str:
    path.write_text(json.dumps({"schema": FIXTURE_SCHEMA, **body}), encoding="utf-8")
    return str(path)


def _spec(tmp_path: pathlib.Path, weighting: ShockWeighting | None) -> _Shocked:
    backtests = tuple(
        Backtest(name=f"week-{n:02d}", split=Split.HOLDOUT,
                 fixture=_write(tmp_path / f"f{n}.json", {"args": [n]}),
                 expect=_write(tmp_path / f"e{n}.json", {"value": v}))
        for n, v in _RECORDED.items())
    base = default_contract()
    moves = [10.0 + 0.1 * (i % 3) for i in range(40)] + [11.5]
    fields = {f: getattr(base, f) for f in base.__dataclass_fields__}
    fields.update(determinism=Determinism.STOCHASTIC, sampled_runs=32, backtests=backtests,
                  skill=BacktestSkill(baseline="persistence", margin=0.10),
                  calibration=CalibrationCheck(levels=(0.9,), z=4.0),
                  training=_training(moves), shocks=weighting)
    return _Shocked(**fields)


def _gate(tmp_path: pathlib.Path, weighting: ShockWeighting | None,
          candidate: str = _SEES_INPUT) -> gauntlet.Result | None:
    spec = _spec(tmp_path, weighting)
    target = tmp_path / "target.py"
    target.write_text(candidate, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(_ORACLE, encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(gauntlet._NETWORK_GUARD, encoding="utf-8")
    ctx = gauntlet._GateContext(
        contract=spec, code_str=candidate, tmp=tmp_path, tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=target, oracle=oracle, seed=5,
    )
    result = gauntlet._gate_backtest(ctx)
    if result is None:
        assert ctx.unexplained_shocks == (None if weighting is None else 2)
    return result


def _sub(tmp_path: pathlib.Path, name: str) -> pathlib.Path:
    path = tmp_path / name
    path.mkdir()
    return path


def test_without_weighting_the_wide_model_loses_to_persistence(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, None)
    assert result is not None and "did not beat the baseline" in result.reason
    assert "missing input" not in result.reason
    assert result.unexplained_shocks is None


def test_a_weight_of_one_judges_as_without_weighting_but_counts_unexplained_shocks(
    tmp_path: pathlib.Path,
) -> None:
    plain = _gate(_sub(tmp_path, "a"), None)
    one = _gate(_sub(tmp_path, "b"), ShockWeighting(context="context", weight=1.0))
    assert plain is not None and one is not None
    assert one.reason.startswith(plain.reason.split(" — ")[0])
    assert one.unexplained_shocks == 2
    assert "likely missing input: 2 held-out shock week(s)" in one.reason


def test_explained_shocks_weigh_more_and_unexplained_ones_are_reported(
    tmp_path: pathlib.Path,
) -> None:
    assert _gate(tmp_path, ShockWeighting(context="context", weight=10.0)) is None


def test_the_counts_show_no_held_out_week(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, ShockWeighting(context="context", weight=1.0))
    assert result is not None
    assert "week-" not in result.reason and "12.0" not in result.reason


@pytest.mark.parametrize("context", ["missing", "broken"])
def test_a_missing_or_malformed_context_is_a_harness_fault(
    tmp_path: pathlib.Path, context: str,
) -> None:
    result = _gate(tmp_path, ShockWeighting(context=context, weight=2.0))
    assert result is not None and result.reason.startswith("harness:")


def test_a_training_split_too_short_for_a_threshold_is_a_harness_fault(
    tmp_path: pathlib.Path,
) -> None:
    spec = _spec(tmp_path, ShockWeighting(context="context", weight=2.0))
    short = replace(spec, training=_training([10.0, 10.1, 10.2]))
    target = tmp_path / "target.py"
    target.write_text(_SEES_INPUT, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(_ORACLE, encoding="utf-8")
    ctx = gauntlet._GateContext(
        contract=short, code_str=_SEES_INPUT, tmp=tmp_path, tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=target, oracle=oracle, seed=5,
    )
    result = gauntlet._gate_backtest(ctx)
    assert result is not None and "shock threshold" in result.reason


def test_weighted_paired_comparison_handles_extreme_weights() -> None:
    cand = [0.1, 0.2, 0.15, 0.12, 0.18]
    ref = [0.5, 0.6, 0.55, 0.52, 0.58]
    # Huge finite weights scale cleanly without overflowing wi * wi.
    huge = paired_comparison(cand, ref, margin=0.1,
                             weights=[1e200, 2e200, 1e200, 1e200, 1e200])
    scaled = paired_comparison(cand, ref, margin=0.1, weights=[1.0, 2.0, 1.0, 1.0, 1.0])
    assert huge.verdict is scaled.verdict
    assert huge.ci_low == pytest.approx(scaled.ci_low)
    assert huge.ci_high == pytest.approx(scaled.ci_high)
    # A dominating weight leaves effective sample size ~1: UNMEASURABLE, not ZeroDivisionError.
    collapsed = paired_comparison(cand, ref, margin=0.1,
                                  weights=[1e-20, 1e-20, 1e-20, 1e-20, 1.0])
    assert collapsed.verdict is ComparisonVerdict.UNMEASURABLE


def test_target_changes_deduplicates_and_skips_non_finite_and_multi_week_gaps() -> None:
    readings = [
        # Duplicate event_time: later known_at (10.5) must win, no spurious 0.0 change.
        {"event_time": (_T0 + timedelta(weeks=0)).isoformat(),
         "known_at": (_T0 + timedelta(days=1)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": 10.0},
        {"event_time": (_T0 + timedelta(weeks=0)).isoformat(),
         "known_at": (_T0 + timedelta(days=2)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": 10.5},
        {"event_time": (_T0 + timedelta(weeks=1)).isoformat(),
         "known_at": (_T0 + timedelta(weeks=1, days=2)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": 11.5},
        # Non-finite reading must be skipped.
        {"event_time": (_T0 + timedelta(weeks=2)).isoformat(),
         "known_at": (_T0 + timedelta(weeks=2, days=2)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": float("nan")},
        # Week 2 missing -> 2-week jump from week 1 to week 3 must be skipped.
        {"event_time": (_T0 + timedelta(weeks=3)).isoformat(),
         "known_at": (_T0 + timedelta(weeks=3, days=2)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": 20.0},
        {"event_time": (_T0 + timedelta(weeks=4)).isoformat(),
         "known_at": (_T0 + timedelta(weeks=4, days=2)).isoformat(),
         "series": "T", "source": "eia", "unit": "x", "value": 20.25},
    ]
    split = TrainingSplit(path="t.json", target="T", first=_T0.date().isoformat(),
                          state={"as_of": (_T0 + timedelta(weeks=5)).isoformat(),
                                 "readings": readings, "absent": []})
    assert target_changes(split) == pytest.approx([1.0, 0.25])
