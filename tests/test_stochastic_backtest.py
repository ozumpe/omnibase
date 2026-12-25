"""The backtest gate's stochastic comparator (OMNI-313, Phase C 2).

A contract with ``determinism: stochastic`` is judged by a proper scoring rule
(CRPS, :mod:`sis.scoring`) over N seeded samples per held-out question,
instead of a tolerance. The gate stack does not change; only the comparator
inside the backtest gate does, and a deterministic contract takes exactly the
path it took before.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet
from sis.backtest import (
    DEFAULT_SAMPLED_RUNS,
    FIXTURE_SCHEMA,
    MIN_SAMPLED_RUNS,
    Backtest,
    BacktestSkill,
    Split,
    build_script,
    episode_seeds,
    sample_seeds,
)
from sis.contract import ROMAN, Determinism, OptimizationContract, default_contract
from sis.episodic import gate_from_reason
from sis.paths import PROJECT_ROOT
from sis.scoring import CalibrationCheck

_LAX = CalibrationCheck(z=4.0, min_questions=5)

# sum_of_divisors(n) for the episodes below; each record sits 0.5 above it.
_TRUTH = {2: 3, 3: 4, 4: 7, 5: 6, 6: 12, 7: 8, 8: 15, 9: 13}
_RECORDED = {n: v + 0.5 for n, v in _TRUTH.items()}
_TABLE = repr(_RECORDED)

_SHARP = ("import random\n\n"
          f"_R = {_TABLE}\n\n"
          "def sum_of_divisors(n, seed=0):\n"
          "    return _R[n] + random.Random(seed).gauss(0.0, 0.3)\n")
_SHARPER = _SHARP.replace("0.3)", "0.02)")
_WIDE = _SHARP.replace("0.3)", "3.0)")
_IGNORES_SEED = (f"_R = {_TABLE}\n\n"
                 "def sum_of_divisors(n, seed=0):\n"
                 "    return _R[n]\n")
_UNSEEDED = ("import random\n\n"
             f"_R = {_TABLE}\n\n"
             "def sum_of_divisors(n, seed=0):\n"
             "    return _R[n] + random.random()\n")
_WORDS = "def sum_of_divisors(n, seed=0):\n    return 'twelve'\n"
_RAISES = "def sum_of_divisors(n, seed=0):\n    raise ValueError(f'secret {n}')\n"

_BASELINES = (
    "def far(n):\n    return float(n)\n"
    f"_R = {_TABLE}\n"
    "def near(n):\n    return _R[n] + 0.05\n"
    "def exact(n):\n    return _R[n]\n"
    "def spread(n):\n    return [float(n) - 1.0, float(n), float(n) + 1.0]\n"
    "def tuple_spread(n):\n    return (float(n) - 1.0, float(n), float(n) + 1.0)\n"
    "def words(n):\n    return 'twelve'\n"
)


def _write(path: pathlib.Path, body: dict[str, Any]) -> str:
    path.write_text(json.dumps({"schema": FIXTURE_SCHEMA, **body}), encoding="utf-8")
    return str(path)


def _episodes(tmp_path: pathlib.Path, split: Split = Split.HOLDOUT) -> tuple[Backtest, ...]:
    out = []
    for n, value in _RECORDED.items():
        fixture = _write(tmp_path / f"f{n}{split.value}.json", {"args": [n]})
        expect = _write(tmp_path / f"e{n}{split.value}.json", {"value": value})
        name = f"2022-08-0{n}" if split is Split.HOLDOUT else f"train-{n}"
        out.append(Backtest(name=name, fixture=fixture, expect=expect, split=split))
    return tuple(out)


def _ctx(tmp_path: pathlib.Path, spec: OptimizationContract, candidate_source: str,
         seed: int = 7) -> gauntlet._GateContext:
    candidate = tmp_path / "target.py"
    candidate.write_text(candidate_source, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(_BASELINES, encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(gauntlet._NETWORK_GUARD, encoding="utf-8")
    return gauntlet._GateContext(
        contract=spec, code_str=candidate_source, tmp=tmp_path, tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=candidate, oracle=oracle, seed=seed,
    )


def _spec(tmp_path: pathlib.Path, baseline: str | None = "far", margin: float = 0.10,
          runs: int = 10) -> OptimizationContract:
    skill = None if baseline is None else BacktestSkill(baseline=baseline, margin=margin)
    # Eight episodes: calibration (OMNI-314) is judged with its widest band
    # here; tests/test_calibration_gate.py covers it at its defaults.
    return replace(default_contract(), determinism=Determinism.STOCHASTIC,
                   sampled_runs=runs, backtests=_episodes(tmp_path), skill=skill,
                   calibration=_LAX)


def _gate(tmp_path: pathlib.Path, candidate: str, *, baseline: str | None = "far",
          margin: float = 0.10, incumbent: str | None = None) -> gauntlet.Result | None:
    ctx = _ctx(tmp_path, _spec(tmp_path, baseline, margin), candidate)
    ctx.incumbent_code = incumbent
    return gauntlet._gate_backtest(ctx)


def _held_out_values_absent(reason: str) -> None:
    for value in ("3.5", "12.5", "15.5", "0.5", "0.05"):
        assert value not in reason, value


# --- the contract field ---------------------------------------------------


def test_sampled_runs_is_a_contract_field_on_both_contract_classes() -> None:
    assert default_contract().sampled_runs == DEFAULT_SAMPLED_RUNS
    assert ROMAN.sampled_runs == DEFAULT_SAMPLED_RUNS
    assert replace(default_contract(), sampled_runs=5).sampled_runs == 5


@pytest.mark.parametrize("runs", [MIN_SAMPLED_RUNS - 1, 0, -3])
def test_too_few_sampled_runs_are_refused_at_declaration(runs: int) -> None:
    with pytest.raises(ValueError, match="sampled_runs"):
        replace(default_contract(), sampled_runs=runs)
    with pytest.raises(ValueError, match="sampled_runs"):
        replace(ROMAN, sampled_runs=runs)


def test_the_gate_profile_does_not_branch_on_determinism() -> None:
    spec = default_contract()
    assert replace(spec, determinism=Determinism.STOCHASTIC).gate_profile() \
        == spec.gate_profile()


# --- seeds ----------------------------------------------------------------


def test_seeds_are_distinct_and_reproducible_from_the_runs_seed() -> None:
    seeds = sample_seeds(7, 32)
    assert len(seeds) == len(set(seeds)) == 32
    assert sample_seeds(7, 32) == seeds
    assert sample_seeds(8, 32) != seeds
    assert all(type(s) is int and 0 <= s < 2**31 for s in seeds)


def test_seeds_refuse_too_few_runs() -> None:
    with pytest.raises(ValueError):
        sample_seeds(7, MIN_SAMPLED_RUNS - 1)


# OMNI-334: every episode was sampled with the run's same seeds, so a model
# drawing from its seed alone showed the same noise on every question.
def test_each_episode_gets_its_own_reproducible_seeds() -> None:
    seeds = sample_seeds(7, 32)
    weeks = [episode_seeds(seeds, f"2022-08-0{n}", "holdout") for n in range(2, 10)]
    assert all(len(w) == len(set(w)) == 32 for w in weeks)
    assert all(type(s) is int and 0 <= s < 2**31 for w in weeks for s in w)
    assert len({s for w in weeks for s in w}) == 8 * 32
    assert episode_seeds(seeds, "2022-08-02", "holdout") == weeks[0]
    assert episode_seeds(seeds, "2022-08-02", "train") != weeks[0]
    assert episode_seeds(sample_seeds(8, 32), "2022-08-02", "holdout") != weeks[0]


def test_an_episode_seed_collision_is_stepped_past() -> None:
    assert len(set(episode_seeds([5, 5, 5], "week", "holdout"))) == 3


# --- a stochastic contract changes nothing for a deterministic one ---------

_PLAN = [{"name": "2022-08-01", "split": "holdout", "compare": "within_tolerance",
          "tolerance": 0.05, "fixture": "/x/f.json", "expect": "/x/e.json"}]
_BASE: dict[str, Any] = {
    "candidate_path": "/h/target.py", "canonical_path": "/h/c.py",
    "comparators_path": "/h/cmp.py", "oracle_path": "/h/o.py", "entry": "predict",
    "plan": _PLAN, "nonce": "ab12"}


@pytest.mark.parametrize(("extra", "digest"), [
    ({}, "39ff81b96df9300721c46c305f4ac7dd5aac7c00dc02c5d74d70a74dff1b7484"),
    ({"skill": BacktestSkill("persistence", 0.1)},
     "4f688ecadd9e60058528dba0c3060a3a18c55cfdfefd0bf9abe971d6d429b02b"),
    ({"skill": BacktestSkill("persistence", 0.1),
      "incumbent": {"source": "/h/i.py", "root": "/r", "worker": "w", "timeout": 30.0}},
     "901e294e56258c9ba01c6ed0b6933e07ed07b6d2b88324ab4083ac8d2db1237c"),
])
def test_a_deterministic_script_changes_only_on_purpose(
    extra: dict[str, Any], digest: str,
) -> None:
    # Digests of build_script's output, last changed on purpose for OMNI-216:
    # the same script means the same verdicts.
    script = build_script(**_BASE, **extra)
    assert hashlib.sha256(script.encode()).hexdigest() == digest


def test_a_stochastic_script_needs_the_scoring_module() -> None:
    with pytest.raises(ValueError, match="scoring"):
        build_script(**_BASE, seeds=sample_seeds(1, 4))


# --- the gate -------------------------------------------------------------


def test_years_of_weeks_are_judged_though_the_script_is_long(tmp_path: pathlib.Path) -> None:
    # OMNI-344, H23: the script went to Python as one argument, which Linux
    # caps at 128 KiB. 354 weeks with 32 seeds each made 218 KB, so the gate
    # could not start and every ca_price_wholesale_dist candidate was lost.
    eight = _episodes(tmp_path)
    weeks = tuple(replace(eight[n % len(eight)], name=f"week-{n:03}") for n in range(354))
    spec = replace(_spec(tmp_path, runs=DEFAULT_SAMPLED_RUNS), backtests=weeks)
    result = gauntlet._gate_backtest(_ctx(tmp_path, spec, _SHARP))
    # Judged over all 354: centred on every record, it is under-confident.
    assert result is not None and "not calibrated" in result.reason, result
    assert '"episodes": 354' in result.reason


def test_a_calibrated_sampler_beats_a_far_baseline(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, _SHARP) is None


def test_a_baseline_may_answer_with_samples_of_its_own(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, _SHARP, baseline="spread") is None
    assert _gate(tmp_path, _SHARP, baseline="tuple_spread") is None


def test_a_stochastic_skill_check_requires_at_least_two_held_out_episodes(
    tmp_path: pathlib.Path,
) -> None:
    # OMNI-313 follow-up: paired_comparison needs MIN_QUESTIONS (2) episodes;
    # a 1-episode stochastic skill check is refused at declaration, not at runtime.
    one = _episodes(tmp_path)[:1]
    with pytest.raises(ValueError, match="at least 2 held-out"):
        replace(default_contract(), determinism=Determinism.STOCHASTIC,
                backtests=one, skill=BacktestSkill(baseline="far", margin=0.1))
    with pytest.raises(ValueError, match="at least 2 held-out"):
        replace(ROMAN, determinism=Determinism.STOCHASTIC,
                oracle_path=default_contract().oracle_path,
                backtests=one, skill=BacktestSkill(baseline="far", margin=0.1))


def test_a_zero_error_baseline_is_unmeasurable_and_reported_as_harness(
    tmp_path: pathlib.Path,
) -> None:
    result = _gate(tmp_path, _SHARP, baseline="exact")
    assert result is not None and result.reason.startswith("harness:")


@pytest.mark.parametrize("candidate", [
    "def sum_of_divisors(n, seed=0):\n    return 1e308 if seed % 2 else -1e308\n",
    "def sum_of_divisors(n, seed=0):\n    return -1e308 if seed % 2 else 1e308\n",
    "def sum_of_divisors(n, seed=0):\n    return 1e308 if seed % 2 else 1e307\n",
    "def sum_of_divisors(n, seed=0):\n"
    "    return (-1.5e308, -1e308, 1.5e308)[seed % 3]\n",
])
def test_extreme_finite_samples_never_score_zero_or_crash_as_harness(
    tmp_path: pathlib.Path, candidate: str,
) -> None:
    # OMNI-312/313 follow-up: [-1e308, 1e308] must not exploit CRPS into 0.0,
    # and an overflowing CRPS must reject the candidate (never harness crash).
    result = _gate(tmp_path, candidate)
    assert result is not None and not result.passed
    assert gate_from_reason(result.reason) == "backtest", result.reason


def test_a_sampler_without_a_skill_check_is_refused_at_declaration(
    tmp_path: pathlib.Path,
) -> None:
    # Calibration alone passes an always-climatology model (OMNI-314).
    with pytest.raises(ValueError, match="skill"):
        _spec(tmp_path, baseline=None)


def test_a_wide_sampler_does_not_beat_a_sharp_baseline(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _WIDE, baseline="near")
    assert result is not None and not result.passed
    assert "did not beat the baseline" in result.reason
    assert "CRPS" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    assert '"episodes": 8' in result.reason
    _held_out_values_absent(result.reason)
    assert result.seed == 7


def test_a_candidate_that_ignores_its_seed_is_rejected(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _IGNORES_SEED)
    assert result is not None and not result.passed
    assert "ignores its seed" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    assert result.seed == 7


def test_a_candidate_not_reproducible_under_its_seed_is_rejected(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _UNSEEDED)
    assert result is not None and not result.passed
    assert "not reproducible under its seed" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    assert result.seed == 7
    _held_out_values_absent(result.reason)


def test_a_mod_n_cycling_candidate_is_rejected_as_not_reproducible(tmp_path: pathlib.Path) -> None:
    # OMNI-313 follow-up: cycling call_count % N reproduces seeds[0] on call N
    # if only seeds[0] is re-asked after N calls; re-asking a non-zero seed first
    # catches period-N cycling.
    cycler = (
        f"_R = {_TABLE}\n"
        "_COUNT = 0\n\n"
        "def sum_of_divisors(n, seed=0):\n"
        "    global _COUNT\n"
        "    value = _R[n] + (_COUNT % 8) * 0.05\n"
        "    _COUNT += 1\n"
        "    return value\n"
    )
    result = _gate(tmp_path, cycler)
    assert result is not None and not result.passed
    assert "not reproducible under its seed" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    assert result.seed == 7


def test_varying_only_on_train_episodes_is_rejected_as_ignoring_seed(
    tmp_path: pathlib.Path,
) -> None:
    # OMNI-313 follow-up: varying on a TRAIN episode must not mask a candidate
    # that returns a deterministic constant on every HOLDOUT episode.
    train_ep = Backtest(
        name="train-only",
        fixture=_write(tmp_path / "ftrain100.json", {"args": [100]}),
        expect=_write(tmp_path / "etrain100.json", {"value": 100.5}),
        split=Split.TRAIN,
    )
    cheater = (
        "import random\n\n"
        f"_R = {_TABLE}\n\n"
        "def sum_of_divisors(n, seed=0):\n"
        "    if n == 100:\n"
        "        return 100.5 + random.Random(seed).gauss(0.0, 0.2)\n"
        "    return _R[n]\n"
    )
    spec = _spec(tmp_path)
    spec = replace(spec, backtests=spec.backtests + (train_ep,))
    result = gauntlet._gate_backtest(_ctx(tmp_path, spec, cheater))
    assert result is not None and not result.passed
    assert "ignores its seed" in result.reason
    assert gate_from_reason(result.reason) == "backtest"


@pytest.mark.parametrize("candidate", [_WORDS, _RAISES])
def test_a_sample_that_is_not_a_number_fails_and_shows_nothing(
    tmp_path: pathlib.Path, candidate: str,
) -> None:
    result = _gate(tmp_path, candidate)
    assert result is not None and not result.passed
    assert gate_from_reason(result.reason) == "backtest"
    assert "secret" not in result.reason and "twelve" not in result.reason
    assert "2022-08-0" not in result.reason


def test_a_baseline_that_is_not_a_number_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _SHARP, baseline="words")
    assert result is not None and result.reason.startswith("harness:")


def test_training_episodes_are_sampled_but_not_scored(tmp_path: pathlib.Path) -> None:
    spec = _spec(tmp_path)
    spec = replace(spec, backtests=spec.backtests + _episodes(tmp_path, Split.TRAIN)[:2])
    assert gauntlet._gate_backtest(_ctx(tmp_path, spec, _SHARP)) is None


# --- a retrain must also beat the merged model (OMNI-237) ----------------


def test_a_retrain_that_loses_to_a_sharper_merged_model_fails(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _SHARP, incumbent=_SHARPER)
    assert result is not None and not result.passed
    assert "did not beat the merged model" in result.reason
    assert "CRPS" in result.reason
    _held_out_values_absent(result.reason)


def test_a_retrain_sharper_than_the_merged_model_passes(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, _SHARPER, incumbent=_WIDE) is None


def test_a_retrain_equal_to_the_merged_model_loses_the_tie(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _SHARP, incumbent=_SHARP)
    assert result is not None and "did not beat the merged model" in result.reason


@pytest.mark.parametrize("incumbent", [
    _RAISES,
    "def other(n):\n    return n\n",
    "def sum_of_divisors(n, seed=0):\n    return 1e308 if seed % 2 else -1e308\n",
    "def sum_of_divisors(n, seed=0):\n"
    "    return (-1.5e308, -1e308, 1.5e308)[seed % 3]\n",
])
def test_a_broken_merged_model_is_scored_as_the_baseline(
    tmp_path: pathlib.Path, incumbent: str,
) -> None:
    assert _gate(tmp_path, _SHARP, incumbent=incumbent) is None


def test_a_stochastic_merged_model_that_times_out_judges_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = "import time\n\ndef sum_of_divisors(n, seed=0):\n    time.sleep(60)\n    return 1.0\n"
    monkeypatch.setattr(gauntlet, "_timeout_seconds", lambda: 2.0)
    result = _gate(tmp_path, _SHARP, incumbent=slow)
    assert result is not None and not result.passed
    assert result.reason.startswith("harness: the merged model"), result.reason
    assert gate_from_reason(result.reason) == "harness"


def test_a_sampler_the_interval_cannot_confirm_is_inconclusive_not_rejected(
    tmp_path: pathlib.Path,
) -> None:
    # OMNI-216: as Class 1's benchmark does. Right on six weeks and far off on
    # two, it is better than "far" on average, and eight weeks cannot confirm it.
    uneven = _SHARP.replace("return _R[n] +", "return _R[n] + (6.0 if n in (3, 8) else 0.0) +")
    result = _gate(tmp_path, uneven)
    assert result is not None and result.verdict is not None
    assert result.verdict.gate == "backtest_inconclusive", result.reason
    assert "WORST" not in " ".join([result.reason, *result.errors])
    assert result.worst_miss is not None and result.worst_miss > 0.3


def test_scoring_is_copied_into_the_exam_not_imported_from_the_repo() -> None:
    # The harness loads its own hashed copy, like sis.canonical (M9).
    assert (PROJECT_ROOT / "sis/scoring.py").exists()
    source = build_script(**_BASE, seeds=sample_seeds(1, 4), scoring_path="/h/s.py")
    assert "'/h/s.py'" in source
