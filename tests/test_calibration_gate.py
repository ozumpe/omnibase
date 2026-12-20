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
    attainable_coverage,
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


def test_attainable_coverage_matches_discrete_rank_count() -> None:
    for samples in (1, 5, 9, 10, 11, 15, 19, 32, 64):
        for percent in (5, 10, 25, 50, 80, 85, 90, 95):
            # Count ranks exactly, independent of floating-point PIT rounding.
            expected = sum(
                1 for r in range(samples + 1)
                if 100 * abs(2 * r - samples) <= percent * (samples + 1)
            ) / (samples + 1)
            assert attainable_coverage(samples, percent / 100) == expected
    assert attainable_coverage(10, 0.9) == pytest.approx(9 / 11)
    assert attainable_coverage(32, 0.9) == pytest.approx(29 / 33)
    assert attainable_coverage(9, 0.9) == 1.0
    assert attainable_coverage(11, 0.05) == 0.0
    assert attainable_coverage(1 << 60, 0.9) == 0.9
    assert attainable_coverage(10**309, 0.9) == 0.9
    for bad in (0, -3, True, 10.0):
        with pytest.raises(ValueError, match="samples"):
            attainable_coverage(bad, 0.9)  # type: ignore[arg-type]


def test_mirrored_ranks_on_interval_boundaries_get_the_same_verdict() -> None:
    # The 85% interval includes both 0.075 and 0.925 (18 of 20 ranks).
    check = CalibrationCheck(levels=(0.85,))
    draws = list(range(19))
    ranks = [1] * 15 + [9] * 70 + [0] * 15
    for side in (ranks, [19 - r for r in ranks]):
        pits = [pit(draws, r - 0.5) for r in side]
        assert calibration(pits, check, samples=19).verdict is CalibrationVerdict.CALIBRATED
    assert attainable_coverage(19, 0.85) == 18 / 20


def test_uniform_discrete_ranks_at_finite_sample_counts_are_calibrated() -> None:
    # OMNI-335 (H21): with 10 samples only 9 of 11 ranks lie inside the 90%
    # central interval (54/66); attainable coverage accounts for the grid.
    pits_10 = [pit(list(range(10)), i - 0.5) for i in range(11)] * 6
    assert calibration(pits_10, CalibrationCheck(), samples=10).verdict \
        is CalibrationVerdict.CALIBRATED
    # Materially deficient or excessive coverage at level=0.9 (while matching
    # attainable 5/11 at level=0.5) is still rejected at samples=10.
    inner = pit(list(range(10)), 4.5)   # rank 5: inside 0.5 and 0.9
    mid = pit(list(range(10)), 0.5)     # rank 1: outside 0.5, inside 0.9
    tail = pit(list(range(10)), -1.0)   # rank 0: outside 0.5 and 0.9
    deficient_10 = [inner] * 30 + [mid] * 16 + [tail] * 20
    low = calibration(deficient_10, CalibrationCheck(), samples=10)
    assert low.verdict is CalibrationVerdict.OVERCONFIDENT and low.level == 0.9
    excessive_10 = [inner] * 30 + [mid] * 36
    high = calibration(excessive_10, CalibrationCheck(), samples=10)
    assert high.verdict is CalibrationVerdict.UNDERCONFIDENT and high.level == 0.9
    # Same across other sample counts, including the default 32.
    for samples in (11, 15, 20, 32):
        pits = [pit(list(range(samples)), i - 0.5) for i in range(samples + 1)] * 3
        assert calibration(pits, CalibrationCheck(), samples=samples).verdict \
            is CalibrationVerdict.CALIBRATED


def test_calibration_refuses_unresolvable_or_invalid_sample_counts() -> None:
    pits = _uniform(30)
    with pytest.raises(ValueError, match="cannot resolve calibration level"):
        calibration(pits, CalibrationCheck(), samples=9)
    with pytest.raises(ValueError, match="cannot resolve calibration level"):
        calibration(pits, CalibrationCheck(levels=(0.05,)), samples=11)
    for bad in (0, -1, True, 32.0):
        with pytest.raises(ValueError, match="samples"):
            calibration(pits, CalibrationCheck(), samples=bad)  # type: ignore[arg-type]
    # Minimum question floor still holds when samples is passed.
    few = [pit(list(range(10)), i - 0.5) for i in range(11)]
    assert calibration(few, CalibrationCheck(), samples=10).verdict \
        is CalibrationVerdict.TOO_FEW


def test_tie_handling_is_deterministic_and_surfaces_degenerate_forecasts() -> None:
    # Ties count half deterministically with no RNG; repeated calls match bit-for-bit.
    tied = [1.0, 2.0, 2.0, 2.0, 3.0]
    first = pit(tied, 2.0)
    assert first == pit(tied, 2.0) == pytest.approx(3.0 / 6)
    # A constant forecast that ties every outcome sits at pit=0.5 and is rejected.
    constant_pits = [pit([5.0] * 10, 5.0) for _ in range(30)]
    assert calibration(constant_pits, CalibrationCheck(), samples=10).verdict \
        is CalibrationVerdict.UNDERCONFIDENT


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
    # Opposite extreme: an odd sample count with a very narrow interval has 0
    # ranks inside it, so attainable coverage is 0.0 and must also be refused.
    with pytest.raises(ValueError, match="cannot resolve calibration level"):
        _spec(tmp_path, sampled_runs=11, calibration=CalibrationCheck(levels=(0.05,)))
    assert _spec(tmp_path, sampled_runs=10, calibration=CalibrationCheck(levels=(0.05,)))
    # IEEE 754 rounding of 0.95 / (1 - 0.95) is 18.9999..., so need must report 20, not 19.
    with pytest.raises(ValueError, match="need at least 20 samples"):
        _spec(tmp_path, sampled_runs=19, calibration=CalibrationCheck(levels=(0.95,)))
    assert _spec(tmp_path, sampled_runs=20, calibration=CalibrationCheck(levels=(0.95,)))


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


@pytest.mark.parametrize("runs", [10, 32])
def test_backtest_calibration_passes_uniform_discrete_ranks_across_sample_counts(
    tmp_path: pathlib.Path, runs: int,
) -> None:
    # End-to-end backtest gate check across sample counts (OMNI-335, H21):
    # every discrete rank appears equally often over 66 held-out questions.
    # Before H21, runs=10 failed here as OVERCONFIDENT at level=0.9 (54/66).
    from sis.backtest import episode_seeds, sample_seeds

    seeds = sample_seeds(11, runs)
    count = 66
    episodes = []
    rank_map: dict[int, dict[int, int]] = {}
    for i in range(count):
        rank = i % (runs + 1)
        outcome = float(i * 100) + (rank - 0.5)
        fixture = _write(tmp_path / f"f{i}.json", {"args": [i]})
        expect = _write(tmp_path / f"e{i}.json", {"value": outcome})
        name = f"ep-{i:02d}"
        episodes.append(Backtest(name=name, fixture=fixture, expect=expect,
                                 split=Split.HOLDOUT))
        ep_seeds = episode_seeds(seeds, name, Split.HOLDOUT.value)
        rank_map[i] = {s: idx for idx, s in enumerate(ep_seeds)}
    # Candidate places its `runs` samples at n*100 + 0, 1, ..., runs-1 so each
    # outcome lands in its exact target rank slot and beats the point baseline
    # (which predicts n, far from n*100).
    uniform_candidate = (
        f"_RANK = {rank_map!r}\n\n"
        "def sum_of_divisors(n, seed=0):\n"
        "    return float(n * 100 + _RANK[n][seed])\n"
    )
    overconfident_candidate = (
        f"_RANK = {rank_map!r}\n\n"
        "def sum_of_divisors(n, seed=0):\n"
        f"    return float(n * 100 + {(runs - 1) / 2.0!r}) + _RANK[n][seed] * 1e-4\n"
    )
    good_dir = tmp_path / f"good_{runs}"
    bad_dir = tmp_path / f"bad_{runs}"
    good_dir.mkdir()
    bad_dir.mkdir()
    assert _gate(good_dir, uniform_candidate, sampled_runs=runs, backtests=tuple(episodes)) is None
    rejected = _gate(bad_dir, overconfident_candidate, sampled_runs=runs, backtests=tuple(episodes))
    assert rejected is not None and not rejected.passed
    assert "not calibrated" in rejected.reason and "over-confident" in rejected.reason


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
