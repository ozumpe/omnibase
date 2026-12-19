"""Distributional invariants and scenario bounds (OMNI-315, Phase C 4).

The stochastic analogues of invariants and acceptance tests
(docs/OMNITRACK_VISION.md §3 E2): a law judges a stochastic candidate's N
seeded samples, and a named scenario states expected *bounds* (after a shock
the median rises and the 90% interval widens), not values. Scenarios only
refute (D4); seeds ride in the reject reason.
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet
from sis.backtest import FIXTURE_SCHEMA, Backtest, BacktestSkill, Split
from sis.contract import ROMAN, Determinism, OptimizationContract, default_contract
from sis.episodic import gate_from_reason
from sis.invariant import Invariant, ScenarioBound, bound_plan_entry, build_script, scenario_seeds
from sis.scoring import Bound, bound_holds, first_broken, quantile, statistic

# --- the pure bounds ------------------------------------------------------


@pytest.mark.parametrize("kwargs", [
    {"stat": "mode"}, {"op": "=="}, {"case": ""}, {"other": ""}, {"other": "after"},
    {"other": True}, {"other": float("nan")}, {"level": 0.0}, {"level": 1.0},
])
def test_an_incoherent_bound_is_refused(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {"stat": "median", "case": "after", "op": ">", "other": "before"}
    with pytest.raises(ValueError):
        Bound(**{**base, **kwargs})


def test_statistics_of_a_sampled_forecast() -> None:
    xs = [float(i) for i in range(101)]
    assert statistic(xs, "median") == 50.0
    assert statistic(xs, "mean") == 50.0
    assert statistic(xs, "lower", 0.9) == pytest.approx(5.0)
    assert statistic(xs, "upper", 0.9) == pytest.approx(95.0)
    assert statistic(xs, "width", 0.9) == pytest.approx(90.0)
    with pytest.raises(ValueError):
        statistic([], "median")


def test_a_bound_compares_two_cases_or_a_case_and_a_number() -> None:
    cases = {"before": [1.0, 2.0, 3.0], "after": [2.0, 4.0, 6.0]}
    assert bound_holds(cases, Bound("median", "after", ">", "before"))
    assert bound_holds(cases, Bound("width", "after", ">", "before"))
    assert bound_holds(cases, Bound("upper", "after", "<=", 6.0))
    assert not bound_holds(cases, Bound("median", "after", "<", 3.0))


def test_a_tie_never_satisfies_a_strict_bound() -> None:
    # "The median rises" fails for a model that does not move.
    same = {"before": [1.0, 2.0], "after": [1.0, 2.0]}
    assert not bound_holds(same, Bound("median", "after", ">", "before"))
    assert bound_holds(same, Bound("median", "after", ">=", "before"))


def test_first_broken_names_the_first_bound_that_fails() -> None:
    cases = {"before": [1.0, 2.0, 3.0], "after": [2.0, 3.0, 4.0]}
    rises = Bound("median", "after", ">", "before")
    widens = Bound("width", "after", ">", "before")
    assert first_broken(cases, [rises]) is None
    assert first_broken(cases, [rises, widens]) == widens
    assert widens.describe() == "width90(after) > width90(before)"
    assert Bound("upper", "after", "<=", 9.5, level=0.5).describe() == "upper50(after) <= 9.5"


def test_a_case_the_scenario_did_not_produce_is_the_contracts_mistake() -> None:
    with pytest.raises(ValueError, match="no case"):
        bound_holds({"before": [1.0]}, Bound("median", "after", ">", "before"))


# --- the scenario declaration ---------------------------------------------

_RISES = Bound("median", "after", ">", "before")
_WIDENS = Bound("width", "after", ">", "before")


@pytest.mark.parametrize("kwargs", [
    {"name": ""}, {"scenario": ""}, {"bounds": ()}, {"seeds": 0}, {"seeds": 2.0},
])
def test_an_incoherent_scenario_bound_is_refused(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {"name": "shock", "scenario": "shock", "bounds": (_RISES,)}
    with pytest.raises(ValueError):
        ScenarioBound(**{**base, **kwargs})


def test_scenario_seeds_are_reproducible_and_distinct_per_bound() -> None:
    assert scenario_seeds(11, "shock", 5) == scenario_seeds(11, "shock", 5)
    assert len(set(scenario_seeds(11, "shock", 5))) == 5
    assert scenario_seeds(11, "shock", 5) != scenario_seeds(11, "other", 5)
    assert scenario_seeds(11, "shock", 5) != scenario_seeds(12, "shock", 5)
    plan = bound_plan_entry(ScenarioBound("shock", "shock", (_RISES,), seeds=3), 11)
    assert plan["seeds"] == scenario_seeds(11, "shock", 3)
    assert plan["bounds"] == [{"stat": "median", "case": "after", "op": ">",
                               "other": "before", "level": 0.9}]


_N = 20
_BASELINES = "def point(n):\n    return float(n)\n"


def _write(path: pathlib.Path, body: dict[str, Any]) -> str:
    path.write_text(json.dumps({"schema": FIXTURE_SCHEMA, **body}), encoding="utf-8")
    return str(path)


def _episodes(tmp_path: pathlib.Path) -> tuple[Backtest, ...]:
    out = []
    for n in range(1, _N + 1):
        fixture = _write(tmp_path / f"f{n}.json", {"args": [n]})
        expect = _write(tmp_path / f"e{n}.json", {"value": float(n)})
        out.append(Backtest(name=f"week-{n:02d}", fixture=fixture, expect=expect,
                            split=Split.HOLDOUT))
    return tuple(out)


_SHOCK = ScenarioBound("supply_shock", "shock", (_RISES, _WIDENS))


def _spec(tmp_path: pathlib.Path, **changes: Any) -> OptimizationContract:
    base = replace(default_contract(), determinism=Determinism.STOCHASTIC, sampled_runs=32,
                   backtests=_episodes(tmp_path),
                   skill=BacktestSkill(baseline="point", margin=0.10),
                   invariants=(Invariant("in_range", "sizes", "in_range"),),
                   invariant_examples=10, bounds=(_SHOCK,))
    return replace(base, **changes)


def test_bounds_are_a_contract_field_on_both_classes() -> None:
    assert default_contract().bounds == () and ROMAN.bounds == ()


def test_a_deterministic_contract_cannot_declare_bounds() -> None:
    with pytest.raises(ValueError, match="deterministic"):
        replace(default_contract(), bounds=(_SHOCK,))


def test_bounds_never_stand_alone(tmp_path: pathlib.Path) -> None:
    # Refute-only (D4): without a held-out skill check, passing the scenarios
    # would be all a candidate had to do.
    with pytest.raises(ValueError, match="refute"):
        replace(default_contract(), determinism=Determinism.STOCHASTIC, bounds=(_SHOCK,))
    assert _spec(tmp_path).bounds == (_SHOCK,)


def test_duplicate_scenario_bound_names_are_refused(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="duplicate"):
        _spec(tmp_path, bounds=(_SHOCK, _SHOCK))


# --- the gate -------------------------------------------------------------

_ORACLE = _BASELINES + """
import random
from hypothesis import strategies as st


def sizes():
    return st.tuples(st.integers(5, 50))


def in_range(args, samples):
    return all(-1000.0 < s < 1000.0 for s in samples)


def shock(seed):
    base = random.Random(seed).randint(5, 20)
    return {"before": [base], "after": [base * 3]}


def no_after(seed):
    return {"before": [seed % 10 + 5]}


def broken(seed):
    raise RuntimeError("the generator is broken")
"""

# The spread grows with the level: a shock that triples the price triples
# the 90% interval too.
_GOOD = ("import random\n\n"
         "def sum_of_divisors(n, seed=0):\n"
         "    return n + random.Random(seed).gauss(0.0, n / 5)\n")
_FIXED_WIDTH = ("import random\n\n"
                "def sum_of_divisors(n, seed=0):\n"
                "    return n + random.Random(seed).gauss(0.0, 1.0)\n")
_RUNAWAY = ("import random\n\n"
            "def sum_of_divisors(n, seed=0):\n"
            "    return n * 1e6 + random.Random(seed).random()\n")
_NOT_A_NUMBER = ("def sum_of_divisors(n, seed=0):\n"
                 "    return 'high' if seed % 2 else float(n)\n")


def _gate(tmp_path: pathlib.Path, candidate: str, **changes: Any) -> gauntlet.Result | None:
    spec = _spec(tmp_path, **changes)
    target = tmp_path / "target.py"
    target.write_text(candidate, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(_ORACLE, encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(gauntlet._NETWORK_GUARD, encoding="utf-8")
    ctx = gauntlet._GateContext(
        contract=spec, code_str=candidate, tmp=tmp_path, tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=target, oracle=oracle, seed=11,
    )
    return gauntlet._gate_invariant(ctx)


def test_a_model_that_widens_under_a_shock_passes(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, _GOOD) is None


def test_a_model_that_ignores_the_shocks_size_breaks_the_bound(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _FIXED_WIDTH)
    assert result is not None and not result.passed
    assert result.reason.startswith("invariant violated in sandbox (seed=11): ")
    assert "scenario bound supply_shock (scenario seed=" in result.reason
    assert "width90(after) > width90(before) does not hold" in result.reason
    assert result.seed == 11
    assert gate_from_reason(result.reason) == "invariant"


def test_the_bound_verdict_is_reproducible_from_the_seed(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = _gate(tmp_path / "a", _FIXED_WIDTH)
    second = _gate(tmp_path / "b", _FIXED_WIDTH)
    assert first is not None and second is not None
    assert first.reason == second.reason


def test_a_law_judges_the_samples(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _RUNAWAY)
    assert result is not None and not result.passed
    assert result.reason.startswith("invariant violated in sandbox (seed=11): ")
    assert "in_range" in result.reason and "scenario bound" not in result.reason


def test_every_sample_must_be_a_finite_number(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _NOT_A_NUMBER, bounds=())
    assert result is not None and not result.passed
    assert "invariant violated" in result.reason
    assert "a sampled forecast is numbers" in result.reason


def test_a_scenario_without_the_named_case_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    bad = ScenarioBound("missing", "no_after", (_RISES,))
    result = _gate(tmp_path, _GOOD, bounds=(bad,))
    assert result is not None and result.reason.startswith("harness:")
    assert "no case 'after'" in result.reason


def test_a_scenario_that_raises_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _GOOD, bounds=(ScenarioBound("b", "broken", (_RISES,)),))
    assert result is not None and result.reason.startswith("harness:")
    assert "RuntimeError" in result.reason


def test_an_unknown_scenario_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _GOOD, bounds=(ScenarioBound("u", "nowhere", (_RISES,)),))
    assert result is not None and result.reason.startswith("harness:")
    assert "nowhere" in result.reason


def test_bounds_alone_run_the_gate(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, _FIXED_WIDTH, invariants=())
    assert result is not None and "scenario bound supply_shock" in result.reason


def test_extreme_finite_samples_never_overflow_scoring_or_crash_harness(
    tmp_path: pathlib.Path,
) -> None:
    assert statistic([1e308, 1e308], "mean") == pytest.approx(1e308)
    assert quantile([-1e308, 1e308], 0.0) == -1e308
    assert quantile([-1e308, 1e308], 0.5) == 0.0
    # Overflowing width (inf) never satisfies a bound, even >= itself.
    huge = {"before": [-1e308, 1e308], "after": [-1e308, 1e308]}
    assert not bound_holds(huge, Bound("width", "after", ">=", "before"))
    assert not bound_holds(huge, Bound("width", "after", ">", 1.0))

    # Through the gate: huge finite outputs reject as out-of-bounds, never harness:.
    mean_rises = ScenarioBound("huge_mean", "shock", (Bound("mean", "after", ">", "before"),))
    huge_cand = "def sum_of_divisors(n, seed=0):\n    return 1e308\n"
    result = _gate(tmp_path, huge_cand, invariants=(), bounds=(mean_rises,))
    assert result is not None and not result.passed
    assert not result.reason.startswith("harness:")
    assert "mean(after) > mean(before) does not hold" in result.reason


def test_build_script_with_bounds_requires_scoring_path_and_samples() -> None:
    entry = bound_plan_entry(_SHOCK, 11)
    with pytest.raises(ValueError, match="scoring_path"):
        build_script(
            candidate_path="c.py", canonical_path="canon.py", exports=["f"],
            shared_path="s.py", oracle_path="o.py", entry="f", plan=[],
            examples=5, seed=1, samples=[1, 2], bounds=[entry],
        )
    with pytest.raises(ValueError, match="samples"):
        build_script(
            candidate_path="c.py", canonical_path="canon.py", exports=["f"],
            shared_path="s.py", oracle_path="o.py", entry="f", plan=[],
            examples=5, seed=1, scoring_path="sc.py", bounds=[entry],
        )
