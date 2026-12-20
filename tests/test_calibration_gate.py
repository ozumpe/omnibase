"""Calibration + discrimination for stochastic contracts (OMNI-314, Phase C 3).

A sharp model can be miscalibrated and an always-climatology model is
calibrated and useless (docs/OMNITRACK_VISION.md §3 E2). The stochastic
backtest checks the coverage of central intervals on the held-out split, then
skill against the baseline; each failure has its own reason.
"""

from __future__ import annotations

import json
import pathlib
import random
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet
from sis.backtest import FIXTURE_SCHEMA, Backtest, BacktestSkill, Split
from sis.contract import ROMAN, Determinism, OptimizationContract, default_contract
from sis.episodic import gate_from_reason
from sis.scoring import (
    DEFAULT_CALIBRATION_LEVELS,
    DEFAULT_CALIBRATION_MIN_QUESTIONS,
    MIN_CALIBRATION_QUESTIONS,
    CalibrationCheck,
    CalibrationVerdict,
    calibration,
    pit,
)

# --- the pure check -------------------------------------------------------


def test_pit_places_the_outcome_by_rank_with_ties_counting_half() -> None:
    assert pit([1.0, 2.0, 3.0], 0.0) == pytest.approx(0.5 / 4)
    assert pit([1.0, 2.0, 3.0], 9.0) == pytest.approx(3.5 / 4)
    assert pit([1.0, 2.0, 3.0], 2.0) == pytest.approx(2.0 / 4)
    with pytest.raises(ValueError):
        pit([], 1.0)
    with pytest.raises(ValueError):
        pit([1.0], float("nan"))


def _uniform(n: int) -> list[float]:
    return [(i + 0.5) / n for i in range(n)]


def test_uniform_pits_are_calibrated() -> None:
    assert calibration(_uniform(40), CalibrationCheck()).verdict \
        is CalibrationVerdict.CALIBRATED


def test_outcomes_in_the_tails_are_overconfident_and_name_the_level() -> None:
    pits = [0.02] * 20 + [0.98] * 20
    result = calibration(pits, CalibrationCheck())
    assert result.verdict is CalibrationVerdict.OVERCONFIDENT
    assert result.level == 0.5 and result.questions == 40


def test_outcomes_all_in_the_middle_are_underconfident() -> None:
    result = calibration([0.5] * 40, CalibrationCheck())
    assert result.verdict is CalibrationVerdict.UNDERCONFIDENT


def test_too_few_questions_never_pass() -> None:
    check = CalibrationCheck()
    few = _uniform(DEFAULT_CALIBRATION_MIN_QUESTIONS - 1)
    assert calibration(few, check).verdict is CalibrationVerdict.TOO_FEW


@pytest.mark.parametrize("kwargs", [
    {"levels": ()}, {"levels": (0.0,)}, {"levels": (1.0,)}, {"z": 0.0}, {"z": 5.0},
    {"min_questions": MIN_CALIBRATION_QUESTIONS - 1}, {"min_questions": 20.0},
])
def test_an_incoherent_check_is_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CalibrationCheck(**kwargs)


def test_defaults_are_conservative() -> None:
    check = CalibrationCheck()
    assert check.levels == DEFAULT_CALIBRATION_LEVELS == (0.5, 0.9)
    assert check.min_questions >= 20


# --- the contract ---------------------------------------------------------


def test_calibration_is_a_contract_field_on_both_classes() -> None:
    assert default_contract().calibration == CalibrationCheck()
    assert ROMAN.calibration == CalibrationCheck()


_N = 30
_RNG = random.Random(314)
# The truth for episode n is n + a standard normal draw; a calibrated model
# knows the mean (n) and the spread (1), and nothing about the draw.
_RECORDED = {n: n + _RNG.gauss(0.0, 1.0) for n in range(1, _N + 1)}

_CALIBRATED = ("import random\n\n"
               "def sum_of_divisors(n, seed=0):\n"
               "    return n + random.Random(seed).gauss(0.0, 1.0)\n")
_OVERCONFIDENT = _CALIBRATED.replace("1.0)", "0.1)")
_CLIMATOLOGY = ("import random\n\n"
                "def sum_of_divisors(n, seed=0):\n"
                "    r = random.Random(seed)\n"
                f"    return r.uniform(0.5, {_N}.5) + r.gauss(0.0, 1.0)\n")
_BASELINES = "def point(n):\n    return float(n)\n"


def _write(path: pathlib.Path, body: dict[str, Any]) -> str:
    path.write_text(json.dumps({"schema": FIXTURE_SCHEMA, **body}), encoding="utf-8")
    return str(path)


def _episodes(tmp_path: pathlib.Path, count: int = _N) -> tuple[Backtest, ...]:
    out = []
    for n in range(1, count + 1):
        fixture = _write(tmp_path / f"f{n}.json", {"args": [n]})
        expect = _write(tmp_path / f"e{n}.json", {"value": _RECORDED[n]})
        out.append(Backtest(name=f"week-{n:02d}", fixture=fixture, expect=expect,
                            split=Split.HOLDOUT))
    return tuple(out)


def _spec(tmp_path: pathlib.Path, **changes: Any) -> OptimizationContract:
    base = replace(default_contract(), determinism=Determinism.STOCHASTIC, sampled_runs=32,
                   backtests=_episodes(tmp_path),
                   skill=BacktestSkill(baseline="point", margin=0.10))
    return replace(base, **changes)


def test_a_stochastic_contract_with_held_out_episodes_needs_a_skill_check(
    tmp_path: pathlib.Path,
) -> None:
    # The no-op analogue is not optional: calibrated is not enough (§3 E2).
    with pytest.raises(ValueError, match="skill"):
        _spec(tmp_path, skill=None)


def test_too_few_held_out_episodes_for_calibration_are_refused_at_declaration(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(ValueError, match="calibration"):
        _spec(tmp_path, backtests=_episodes(tmp_path, 10))
    # A human may lower the floor, never below the minimum.
    assert _spec(tmp_path, backtests=_episodes(tmp_path, 10),
                 calibration=CalibrationCheck(min_questions=10))


def test_a_deterministic_contract_is_untouched_by_the_calibration_rules(
    tmp_path: pathlib.Path,
) -> None:
    spec = replace(default_contract(), backtests=_episodes(tmp_path, 3))
    assert spec.determinism is Determinism.DETERMINISTIC


def test_sampled_runs_too_small_to_resolve_a_calibration_level_is_refused(
    tmp_path: pathlib.Path,
) -> None:
    # With <= 9 samples, even an outcome completely outside all samples has
    # |pit - 0.5| <= 0.45, so the 90% central interval is always 100% covered.
    with pytest.raises(ValueError, match="cannot resolve calibration level"):
        _spec(tmp_path, sampled_runs=9)
    assert _spec(tmp_path, sampled_runs=10).sampled_runs == 10


# --- the gate -------------------------------------------------------------


def _gate(tmp_path: pathlib.Path, candidate: str, *, seed: int = 11,
          **changes: Any) -> gauntlet.Result | None:
    spec = _spec(tmp_path, **changes)
    target = tmp_path / "target.py"
    target.write_text(candidate, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(_BASELINES, encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(gauntlet._NETWORK_GUARD, encoding="utf-8")
    ctx = gauntlet._GateContext(
        contract=spec, code_str=candidate, tmp=tmp_path, tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=target, oracle=oracle, seed=seed,
    )
    return gauntlet._gate_backtest(ctx)


def _no_held_out_values(reason: str) -> None:
    for value in list(_RECORDED.values())[:5]:
        assert f"{value:.3f}"[:5] not in reason
    assert "week-" not in reason


def test_a_calibrated_model_with_skill_passes(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, _CALIBRATED) is None


# OMNI-334: with the run's seeds reused on every episode, this exact model
# drew the same 32 noise values for every week and failed 4 of these 12
# runs, 3 of them on calibration. Margin 0 keeps the skill check lenient.
@pytest.mark.parametrize("seed", range(1, 13))
def test_an_exact_model_drawing_from_its_seed_alone_passes_at_every_run_seed(
    tmp_path: pathlib.Path, seed: int,
) -> None:
    assert _gate(tmp_path, _CALIBRATED, seed=seed,
                 skill=BacktestSkill(baseline="point", margin=0.0)) is None


def test_an_overconfident_model_fails_as_miscalibrated(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _OVERCONFIDENT)
    assert result is not None and not result.passed
    assert "not calibrated" in result.reason and "over-confident" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    _no_held_out_values(result.reason)


def test_an_always_climatology_model_fails_for_lack_of_skill(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _CLIMATOLOGY)
    assert result is not None and not result.passed
    assert "did not beat the baseline" in result.reason
    assert "not calibrated" not in result.reason
    _no_held_out_values(result.reason)


def test_the_reasons_are_distinct(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    over = _gate(tmp_path / "a", _OVERCONFIDENT)
    clim = _gate(tmp_path / "b", _CLIMATOLOGY)
    assert over is not None and clim is not None
    assert over.reason.split(" — ")[0] != clim.reason.split(" — ")[0]


def test_tolerances_come_from_the_contract_never_the_candidate(tmp_path: pathlib.Path) -> None:
    # Somewhat too narrow (sd 0.5 against a truth of sd 1): outside the
    # default band, inside a band a human widened in the contract. Its skill
    # against the point baseline then passes it.
    narrow = _CALIBRATED.replace("1.0)", "0.5)")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    strict = _gate(tmp_path / "a", narrow)
    assert strict is not None and "not calibrated" in strict.reason
    lax = CalibrationCheck(levels=(0.5,), z=4.0)
    assert _gate(tmp_path / "b", narrow, calibration=lax) is None
