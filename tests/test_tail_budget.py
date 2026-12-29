"""Class 2 accuracy is judged in aggregate (OMNI-216).

One bad week is no veto: a tail budget says how many may be far off, and the
skill margin must be confirmed by a paired interval, which can also say that it
cannot tell. Safety checks stay one strike.
"""

from __future__ import annotations

import json
import math
import pathlib
from dataclasses import replace
from typing import Any

import pytest

from sis import episodic, feature, gauntlet, holdout, site_export, verdict
from sis.backtest import Backtest, BacktestSkill, Split, TailBudget, build_script
from sis.contract import Determinism, default_contract
from tests.test_backtest import _ctx, _write_expect, _write_fixture

N = 40
RECORDED = [100.0 + n for n in range(N)]
# Off by 4 every week, a little more on odd ones: a baseline with some spread.
ORACLE = ("def base(n):\n    return 100.0 + n + (4.5 if n % 2 else 3.5)\n"
          "def exact(n):\n    return 100.0 + n\n")
TAIL = TailBudget(beyond=0.10, share=0.05)          # 2 of 40
SKILL = BacktestSkill(baseline="base", margin=0.10, confidence=0.95, tail=TAIL)


def _candidate(expression: str) -> str:
    return f"def sum_of_divisors(n):\n    return {expression}\n"


def _gate(tmp_path: pathlib.Path, expression: str, skill: BacktestSkill = SKILL,
          incumbent: str | None = None, weeks: int = N) -> gauntlet.Result | None:
    backtests = tuple(
        Backtest(name=f"week{n}", fixture=_write_fixture(tmp_path / f"f{n}.json", [n]),
                 expect=_write_expect(tmp_path / f"e{n}.json", RECORDED[n]), tolerance=0.001)
        for n in range(weeks))
    ctx = _ctx(tmp_path, replace(default_contract(), backtests=backtests, skill=skill),
               candidate_source=_candidate(expression), oracle_source=ORACLE)
    ctx.incumbent_code = None if incumbent is None else _candidate(incumbent)
    result = gauntlet._gate_backtest(ctx)
    if result is None:
        assert ctx.worst_miss is not None
        return gauntlet.Result(passed=True, reason="", worst_miss=ctx.worst_miss)
    return result


def _gate_of(result: gauntlet.Result | None) -> str:
    assert result is not None and result.verdict is not None, result
    return result.verdict.gate


def test_a_few_bad_weeks_do_not_veto_a_better_model(tmp_path: pathlib.Path) -> None:
    # Every week misses the 0.1% tolerance, and two miss by about 20%.
    result = _gate(tmp_path, "(100.0 + n) * (1.2 if n in (3, 30) else 1.005)")
    assert result is not None and result.passed, result
    assert result.worst_miss == pytest.approx(0.2)


def test_one_bad_week_more_than_the_budget_is_a_rejection(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, "(100.0 + n) * (1.11 if n in (3, 9, 30) else 1.0)")
    assert _gate_of(result) == "backtest" and result is not None
    assert "tail budget" in result.reason and '"beyond": 0.1' in result.reason


@pytest.mark.parametrize("expression", [
    "float('nan') if n == 30 else 100.0 + n", "'130' if n == 30 else 100.0 + n",
    "1 / (n - 30) and 100.0 + n", "None if n == 30 else 100.0 + n"],
    ids=["not finite", "text", "raises", "nothing"])
def test_an_unsound_answer_is_still_one_strike(tmp_path: pathlib.Path, expression: str) -> None:
    result = _gate(tmp_path, expression)
    assert _gate_of(result) == "backtest" and result is not None
    assert "a held-out episode" in result.reason and "week30" not in result.reason


def test_the_interval_accepts_rejects_or_cannot_tell(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir(), (tmp_path / "c").mkdir()
    assert _gate(tmp_path / "a", "102.0 + n").passed  # type: ignore[union-attr]
    assert _gate_of(_gate(tmp_path / "b", "104.0 + n")) == "backtest"
    # Exact on most weeks, 9 off on a third: about a quarter better on average,
    # and the weeks disagree far too much to be sure of a tenth.
    unsure = _gate(tmp_path / "c", "100.0 + n + (9.0 if n % 3 == 0 else 0.0)")
    assert unsure is not None and unsure.verdict is not None
    assert unsure.verdict.gate == "backtest_inconclusive" and unsure.verdict.kind == "neutral"
    assert unsure.verdict.neutral == "inconclusive"


def test_without_confidence_the_means_alone_decide(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, "100.0 + n + (9.0 if n % 3 == 0 else 0.0)",
                   replace(SKILL, confidence=None))
    assert result is not None and result.passed


def test_a_certain_rejection_is_never_called_inconclusive(tmp_path: pathlib.Path) -> None:
    # The interval cannot tell, but the merged model is certainly better.
    result = _gate(tmp_path, "100.0 + n + (9.0 if n % 3 == 0 else 0.0)", incumbent="100.0 + n")
    assert _gate_of(result) == "backtest" and result is not None
    assert "merged model" in result.reason


def test_the_worst_miss_is_only_in_the_private_field(tmp_path: pathlib.Path) -> None:
    result = _gate(tmp_path, "(100.0 + n) * (1.37 if n in (3, 9, 30) else 1.0)")
    assert result is not None and result.verdict is not None
    assert result.worst_miss == pytest.approx(0.37)
    said = " ".join([result.reason, result.verdict.detail, *result.errors])
    assert "0.37" not in said and "0.36" not in said and "WORST" not in said
    assert "3 " not in result.reason.partition("—")[2]      # nor how many missed


def test_the_worst_miss_line_is_taken_out_of_the_output() -> None:
    assert gauntlet._take_worst_miss("a\nWORSTMISS 0.25\nOK n\n") == (0.25, "a\nOK n\n")
    assert gauntlet._take_worst_miss("WORSTMISS x\nOK\n") == (None, "OK\n")
    assert gauntlet._take_worst_miss("OK\n") == (None, "OK\n")


@pytest.mark.parametrize(("share", "episodes", "allowed"), [
    (0.01, 354, 3), (0.01, 99, 1), (0.01, 200, 2), (0.0, 354, 0), (1.0, 8, 8), (0.07, 100, 7)])
def test_a_share_is_rounded_down_but_never_to_one_strike(share: float, episodes: int,
                                                allowed: int) -> None:
    assert TailBudget(0.1, share).allowed(episodes) == allowed


def test_a_rule_that_could_never_judge_is_refused_at_declaration(tmp_path: pathlib.Path) -> None:
    for beyond, share in ((0.0, 0.1), (math.nan, 0.1), (0.1, -0.1), (0.1, 1.1), (True, 0.1)):
        with pytest.raises(ValueError, match="tail budget"):
            TailBudget(beyond, share)
    with pytest.raises(ValueError, match="confidence"):
        replace(SKILL, confidence=1.0)
    with pytest.raises(ValueError, match="scoring"):
        build_script(candidate_path="c", canonical_path="n", comparators_path="m",
                     oracle_path="o", entry="f", plan=[], skill=SKILL)
    with pytest.raises(ValueError, match="at least 2"):
        _gate(tmp_path, "1.0", weeks=1)
    two: Any = tuple(Backtest(name=str(n), fixture="f", expect="e") for n in range(2))
    with pytest.raises(ValueError, match="scored as a distribution"):
        replace(default_contract(), backtests=two, skill=SKILL,
                determinism=Determinism.STOCHASTIC)


def test_a_training_episode_keeps_its_own_tolerance(tmp_path: pathlib.Path) -> None:
    held = tuple(Backtest(name=f"h{n}", fixture=_write_fixture(tmp_path / f"f{n}.json", [n]),
                          expect=_write_expect(tmp_path / f"e{n}.json", RECORDED[n]))
                 for n in range(4))
    train = replace(held[0], name="t", split=Split.TRAIN, tolerance=0.001)
    ctx = _ctx(tmp_path, replace(default_contract(), backtests=(*held, train), skill=SKILL),
               candidate_source=_candidate("101.0 + n"), oracle_source=ORACLE)
    result = gauntlet._gate_backtest(ctx)
    assert result is not None and "within_tolerance" in result.reason


# --- what the rest of the engine makes of "inconclusive" --------------------


def _event(**fields: Any) -> episodic.EpisodicEvent:
    return episodic.EpisodicEvent(cycle_id="c", ts="t", **fields)


def test_an_inconclusive_backtest_is_neutral_and_spends_a_judgement() -> None:
    judged = verdict.Verdict.of("backtest_inconclusive", "backtest inconclusive: x")
    assert verdict.legacy_gate(judged.detail) == judged.gate
    assert holdout.judged_holdout(_event(outcome="inconclusive", reject_gate=judged.gate,
                                         reject_reason=judged.detail))
    # It says nothing about the head, so it does not finish a feature.
    assert not feature.ends_feature(judged)
    assert judged.gate in site_export._GATE_SENTENCES


def test_the_worst_miss_reaches_the_private_log_only_as_a_number() -> None:
    assert episodic._opt_miss(0.12) == 0.12
    for bad in (None, "0.1", True, math.nan, math.inf, -1.0):
        assert episodic._opt_miss(bad) is None
    row = json.loads(json.dumps(_event(outcome="inconclusive", worst_miss=0.12).__dict__))
    assert row["worst_miss"] == 0.12


def test_a_retrain_the_interval_cannot_confirm_is_inconclusive(tmp_path: pathlib.Path) -> None:
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    # A hair better on average than the merged model, by luck on a few weeks.
    unsure = _gate(tmp_path / "a", "102.0 + n - (0.5 if n % 7 == 0 else -0.05)",
                   incumbent="102.0 + n")
    assert _gate_of(unsure) == "backtest_inconclusive" and unsure is not None
    assert "merged model" in unsure.reason
    better = _gate(tmp_path / "b", "101.0 + n", incumbent="102.0 + n")
    assert better is not None and better.passed


@pytest.mark.parametrize("confidence", [None, 0.95])
def test_an_error_too_large_for_a_float_is_the_candidates(
        tmp_path: pathlib.Path, confidence: float | None) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [0])
    weeks = tuple(Backtest(name=f"w{i}", fixture=fixture,
                           expect=_write_expect(tmp_path / f"e{i}.json", 1e308))
                  for i in range(3))
    ctx = _ctx(tmp_path, replace(default_contract(), backtests=weeks,
                                 skill=replace(SKILL, confidence=confidence)),
               candidate_source=_candidate("-1e308"),
               oracle_source="def base(n):\n    return 1.0\n")
    result = gauntlet._gate_backtest(ctx)
    assert _gate_of(result) == "backtest" and result is not None
    assert "overflowed" in result.reason
