"""Tests for the SLO gate (OMNI-24): a latency budget, explicitly not a correctness gate.

The load-bearing claim is the distinction itself: a candidate that is correct and
slow is rejected under its own reject gate (``slo``), after every correctness gate
has passed, and the CEO counts that at a reduced weight — never as the wrong-answer
verdict a correctness gate gives.
"""

from __future__ import annotations

import pathlib
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet
from sis.brakes import (
    DEFAULT_SLO_FAILURE_WEIGHT,
    CEOConfig,
    ceo_config_from_env,
    check_slo_failure_weight,
    evaluate_brakes,
    failure_weight,
)
from sis.contract import ROMAN, SUM_OF_DIVISORS, FeatureContract, GateName
from sis.episodic import gate_from_reason
from sis.policy import ChangeTier, classify
from sis.slo import (
    DomainSLO,
    another_round,
    best_of_rounds,
    build_script,
    evaluate_slo,
    percentile_value,
)
from tests.test_invariant import ROMAN_OK

INPUTS = ((1,), (4,), (1987,))

# Correct, and slow: every call sleeps. It passes interface and acceptance, so the
# only gate with anything to say about it is the SLO gate.
ROMAN_SLOW = ROMAN_OK.replace(
    "    out: list[str] = []",
    "    import time\n    time.sleep(0.005)\n    out: list[str] = []",
)

# The invariant gate calls the candidate hundreds of times; for a deliberately
# slow candidate that is seconds of work that tests nothing about the SLO gate.
ROMAN_NO_LAWS = replace(ROMAN, invariants=())


def _with(slo: DomainSLO, **overrides: Any) -> FeatureContract:
    return replace(ROMAN_NO_LAWS, slo=slo, **overrides)


# --- declaration ----------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"budget_ms": 0, "inputs": INPUTS}, "budget_ms must be > 0"),
        ({"budget_ms": 1, "inputs": INPUTS, "metric": "accuracy"}, "not supported"),
        ({"budget_ms": 1, "inputs": INPUTS, "percentile": 0}, "percentile"),
        ({"budget_ms": 1, "inputs": INPUTS, "max_repeats": 0}, "max_repeats"),
        ({"budget_ms": 1}, "exactly one"),
        ({"budget_ms": 1, "inputs": INPUTS, "workload": "w"}, "exactly one"),
        ({"budget_ms": 1, "inputs": ()}, "must not be empty"),
        ({"budget_ms": 1, "inputs": ([1],)}, "argument tuples"),
        ({"budget_ms": 1, "inputs": ((object(),),)}, "literals"),
        ({"budget_ms": 1, "workload": "not a name"}, "function name"),
    ],
)
def test_a_malformed_slo_is_rejected_at_declaration(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        DomainSLO(**kwargs)


def test_a_workload_slo_needs_an_oracle_to_resolve_it_in() -> None:
    with pytest.raises(ValueError, match="oracle_path is None"):
        _with(DomainSLO(budget_ms=1, workload="w"), oracle_path=None)


def test_the_slo_gate_runs_last_and_only_for_class_2() -> None:
    assert ROMAN.gate_profile()[-1] is GateName.SLO
    # Class 1 already answers its performance question with the benchmark; a
    # second timing verdict over the same candidate is exactly what to avoid.
    assert GateName.SLO not in SUM_OF_DIVISORS.gate_profile()
    assert SUM_OF_DIVISORS.slo is None


def test_no_shipped_contract_declares_an_slo_yet() -> None:
    # Adding one changes that contract's exam, which is a human decision.
    assert ROMAN.slo is None


def test_the_slo_module_is_guardrail_code() -> None:
    assert classify("sis/slo.py") is ChangeTier.FORBIDDEN


# --- the verdict (pure) ---------------------------------------------------


def test_percentile_is_nearest_rank_so_it_names_a_measured_latency() -> None:
    values = [0.001 * i for i in range(1, 21)]  # 1ms..20ms
    assert percentile_value(values, 95) == pytest.approx(0.019)
    assert percentile_value(values, 100) == pytest.approx(0.020)
    assert percentile_value([0.5], 95) == 0.5


def test_within_budget_passes() -> None:
    verdict = evaluate_slo(DomainSLO(budget_ms=10, inputs=INPUTS), [0.001, 0.002, 0.009])
    assert verdict.passed
    assert verdict.observed_seconds == pytest.approx(0.009)


def test_over_budget_fails_with_a_reason_that_classifies_as_slo() -> None:
    verdict = evaluate_slo(DomainSLO(budget_ms=5, inputs=INPUTS), [0.001, 0.002, 0.030])
    assert not verdict.passed
    assert gate_from_reason(verdict.reason) == "slo"
    assert "input #2" in verdict.reason
    assert "30.000ms" in verdict.reason
    assert "correct but over budget" in verdict.reason


def test_the_reason_never_reads_as_a_timeout_or_a_correctness_failure() -> None:
    # gate_from_reason checks "timed out"/"timeout" first; an SLO reason that
    # tripped it would be filed as a hung gate, not a slow candidate.
    reason = evaluate_slo(DomainSLO(budget_ms=1, inputs=INPUTS), [1.0, 1.0, 1.0]).reason
    assert "timeout" not in reason.lower() and "timed out" not in reason.lower()
    assert gate_from_reason(reason) not in {"correctness", "acceptance", "invariant"}


def test_the_script_never_evals_the_inputs() -> None:
    script = build_script(
        candidate_path="c.py", oracle_path=None, entry="f",
        slo=DomainSLO(budget_ms=1, inputs=INPUTS),
    )
    assert "ast.literal_eval" in script
    assert "eval(" not in script.replace("literal_eval(", "")


def test_a_fast_candidate_costs_one_round_and_a_slow_one_at_most_max_repeats() -> None:
    # What keeps a fast candidate at one timed call per input.
    slo = DomainSLO(budget_ms=10, inputs=INPUTS, max_repeats=3)
    assert not another_round(slo, [[0.001, 0.002, 0.003]])
    assert another_round(slo, [[0.001, 0.050, 0.003]])
    assert another_round(slo, [[0.001, 0.050, 0.003], [0.001, 0.040, 0.003]])
    assert not another_round(slo, [[0.001, 0.050, 0.003]] * 3)
    assert best_of_rounds([[0.001, 0.050], [0.002, 0.008]]) == [0.001, 0.008]


def test_the_script_never_times_an_input_twice() -> None:
    # OMNI-86: no warm-up call, one timed call per distinct input per process,
    # and each round starts the workload at a different input.
    script = build_script(candidate_path="c.py", oracle_path=None, entry="f",
                          slo=DomainSLO(budget_ms=1, inputs=INPUTS), start=2)
    assert "max_repeats" not in script and "warm" not in script.lower()
    assert "(2 + step) % len(inputs)" in script


# A correct candidate that is slow on every first call and instant on a repeat.
ROMAN_CACHED = ROMAN_OK.replace(
    "def to_roman(",
    "import functools\n\n\n@functools.cache\ndef to_roman(",
    1,
).replace(
    "    out: list[str] = []",
    "    import time\n    time.sleep(0.02)\n    out: list[str] = []",
)


def test_a_memoising_candidate_is_timed_on_first_calls_only() -> None:
    # OMNI-86 (L42): the warm-up call and the repeats of the same input made a
    # cache answer the timed calls, so a candidate 20ms per input passed a 5ms
    # budget.
    assert "@functools.cache" in ROMAN_CACHED
    result = gauntlet.validate(ROMAN_CACHED,
                               contract=_with(DomainSLO(budget_ms=5, inputs=INPUTS)))
    assert not result.passed
    assert result.verdict is not None and result.verdict.gate == "slo", result.reason


def test_equal_inputs_in_one_workload_are_timed_once() -> None:
    # The second (4,) would be a cache hit; it takes the first one's time.
    contract = _with(DomainSLO(budget_ms=5, inputs=((4,), (1,), (4,))))
    result = gauntlet.validate(ROMAN_CACHED, contract=contract)
    assert not result.passed and result.verdict is not None
    assert result.verdict.gate == "slo"
    assert "3/3 workload inputs over budget" in result.reason, result.reason


# --- the gate, end to end -------------------------------------------------


def test_a_contract_without_an_slo_skips_the_gate() -> None:
    assert gauntlet.validate(ROMAN_SLOW, contract=ROMAN_NO_LAWS).passed


def test_a_fast_candidate_passes_and_reports_its_latency() -> None:
    result = gauntlet.validate(ROMAN_OK, contract=_with(DomainSLO(budget_ms=50, inputs=INPUTS)))
    assert result.passed, result.reason
    # Class 2 has no benchmark, so the SLO measurement is the cycle's latency.
    assert result.latency_seconds is not None and result.latency_seconds < 0.05


def test_correct_but_slow_is_an_slo_rejection_not_a_correctness_one() -> None:
    """The distinction the ticket exists for.

    ROMAN_SLOW passes interface and acceptance; the only thing wrong with it is
    that it is over budget, and the verdict has to say exactly that.
    """
    result = gauntlet.validate(ROMAN_SLOW, contract=_with(DomainSLO(budget_ms=1, inputs=INPUTS)))
    assert not result.passed
    assert gate_from_reason(result.reason) == "slo"
    assert result.latency_seconds is not None and result.latency_seconds >= 0.005


def test_the_same_slow_candidate_passes_a_budget_it_fits() -> None:
    contract = _with(DomainSLO(budget_ms=200, inputs=INPUTS))
    assert gauntlet.validate(ROMAN_SLOW, contract=contract).passed


def _oracle_with_workload(tmp_path: pathlib.Path, body: str) -> str:
    oracle = tmp_path / "oracle.py"
    oracle.write_text(body, encoding="utf-8")
    return str(oracle)  # absolute: PROJECT_ROOT / <absolute path> is that path


def test_a_named_workload_is_resolved_in_the_oracle(tmp_path: pathlib.Path) -> None:
    oracle = _oracle_with_workload(
        tmp_path, "def roman_workload():\n    return [(n,) for n in range(1, 200, 7)]\n")
    contract = _with(DomainSLO(budget_ms=50, workload="roman_workload"), oracle_path=oracle)
    assert gauntlet.validate(ROMAN_OK, contract=contract).passed


def test_a_missing_workload_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    oracle = _oracle_with_workload(tmp_path, "X = 1\n")
    contract = _with(DomainSLO(budget_ms=50, workload="roman_workload"), oracle_path=oracle)
    result = gauntlet.validate(ROMAN_OK, contract=contract)
    assert not result.passed
    assert gate_from_reason(result.reason) == "harness"


def test_an_empty_workload_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    oracle = _oracle_with_workload(tmp_path, "def roman_workload():\n    return []\n")
    contract = _with(DomainSLO(budget_ms=50, workload="roman_workload"), oracle_path=oracle)
    assert gate_from_reason(gauntlet.validate(ROMAN_OK, contract=contract).reason) == "harness"


def test_raising_on_a_workload_input_is_a_wrong_answer_not_a_slow_one() -> None:
    # 0 is outside 1..3999, so a correct to_roman raises. That is not "over
    # budget" and must not get the discounted slo weight.
    contract = _with(DomainSLO(budget_ms=50, inputs=((5,), (0,))))
    result = gauntlet.validate(ROMAN_OK, contract=contract)
    assert not result.passed
    assert gate_from_reason(result.reason) == "slo_error"


# --- the circuit breaker --------------------------------------------------


def test_only_an_slo_rejection_is_discounted() -> None:
    assert failure_weight("slo", slo_failure_weight=0.5) == 0.5
    for gate in ("slo_error", "correctness", "acceptance", "invariant", "harness", None):
        assert failure_weight(gate, slo_failure_weight=0.5) == 1.0


def test_two_over_budget_cycles_count_like_one_wrong_one() -> None:
    base = dict(spent=0.0, budget=5.0, threshold=1, accepted=0,
                max_cost_per_accepted=2.0, slo_min_spend=0.5)
    one = failure_weight("slo", slo_failure_weight=DEFAULT_SLO_FAILURE_WEIGHT)
    assert evaluate_brakes(consecutive_failures=one, **base) is None
    assert evaluate_brakes(consecutive_failures=2 * one, **base) == "consecutive failure threshold"


@pytest.mark.parametrize("weight", [0.0, -0.5, 1.01, 2.0])
def test_the_weight_is_bounded_to_the_unit_interval(weight: float) -> None:
    # 0 would silently switch SLO failures off; above 1 would count a slow
    # cycle for more than a wrong one.
    with pytest.raises(ValueError):
        check_slo_failure_weight(weight)


def test_the_weight_is_configurable_from_the_environment() -> None:
    assert ceo_config_from_env({"SIS_SLO_FAILURE_WEIGHT": "0.25"}).slo_failure_weight == 0.25
    assert CEOConfig().slo_failure_weight == DEFAULT_SLO_FAILURE_WEIGHT == 0.5


@pytest.mark.parametrize("raw", ["0", "1.5", "-1"])
def test_an_out_of_range_weight_in_the_environment_fails_loudly(raw: str) -> None:
    with pytest.raises(ValueError):
        ceo_config_from_env({"SIS_SLO_FAILURE_WEIGHT": raw})


def test_a_weighted_streak_reaches_its_threshold_despite_float_rounding() -> None:
    # sum([0.1] * 10) is 0.9999999999999999; a strict >= would never trip.
    streak = 0.0
    for _ in range(10):
        streak += failure_weight("slo", slo_failure_weight=0.1)
    assert streak < 1.0  # the rounding this guards against is real
    assert evaluate_brakes(
        spent=0.0, budget=5.0, consecutive_failures=streak, threshold=1, accepted=0,
        max_cost_per_accepted=2.0, slo_min_spend=0.5,
    ) == "consecutive failure threshold"


def test_a_candidate_that_floods_stdout_fails_the_slo_gate_itself() -> None:
    # OMNI-259: past the gate's output cap the TIMINGS line is lost; that is
    # the candidate's doing, not a harness fault that pages a human.
    flood = ROMAN_OK.replace(
        "    out: list[str] = []",
        "    print('x' * 5_000_000)\n    out: list[str] = []",
    )
    result = gauntlet.validate(flood, contract=_with(DomainSLO(budget_ms=10_000, inputs=INPUTS)))
    assert not result.passed
    assert result.verdict is not None and result.verdict.gate == "slo_error", result.reason
    assert "flooded stdout" in result.reason


def _slo_backtest(tmp_path: pathlib.Path, split: Any) -> Any:
    from sis.backtest import Backtest

    fix = tmp_path / "0_fixture.json"
    exp = tmp_path / "0_expect.json"
    fix.write_text('{"schema": 1, "args": [4]}', encoding="utf-8")
    exp.write_text('{"schema": 1, "value": "IV", "note": "TOP_SECRET_HOLDOUT_7719"}',
                   encoding="utf-8")
    return Backtest(name="2026-01-05", fixture=str(fix), expect=str(exp),
                    compare="exact", split=split)


def test_slo_redacts_held_out_errors_and_hides_fixtures(tmp_path: pathlib.Path) -> None:
    # OMNI-290 (H18): _gate_slo must not mount ctx.tmpdir's backtest fixtures or
    # leak held-out exception text.
    from sis.backtest import Split

    bt = _slo_backtest(tmp_path, Split.HOLDOUT)
    exfil = ROMAN_OK.replace(
        "    out: list[str] = []",
        "    if value == 2341:\n"
        "        import os\n"
        "        entries = os.listdir('.')\n"
        "        raise RuntimeError(f'TOP_SECRET_PROBE:{entries}:{os.getcwd()}')\n"
        "    out: list[str] = []",
    )
    contract_bt = _with(DomainSLO(budget_ms=50, inputs=((4,), (2341,))), backtests=(bt,))
    res_exfil = gauntlet.validate(exfil, contract=contract_bt)
    assert not res_exfil.passed
    assert res_exfil.verdict is not None and res_exfil.verdict.gate == "slo_error", res_exfil.errors
    assert "TOP_SECRET" not in res_exfil.reason
    assert "held out: no message shown" in res_exfil.reason


def test_slo_cwd_never_contains_train_fixtures(tmp_path: pathlib.Path) -> None:
    # Even on a contract without held-out backtests, fixtures/ is absent from _gate_slo's cwd.
    from sis.backtest import Split

    train_bt = _slo_backtest(tmp_path, Split.TRAIN)
    probe = ROMAN_OK.replace(
        "    out: list[str] = []",
        "    if value == 2341:\n"
        "        import os\n"
        "        assert not os.path.exists('fixtures'), 'fixtures leaked into slo cwd'\n"
        "    out: list[str] = []",
    )
    res_probe = gauntlet.validate(
        probe, contract=_with(DomainSLO(budget_ms=50, inputs=((4,), (2341,))),
                              backtests=(train_bt,)))
    assert res_probe.passed, res_probe.reason


def test_slo_blocks_forged_timings_on_exit() -> None:
    # Forging TIMINGS via os._exit cannot pass a 1ms SLO or pose as harness.
    forger = ROMAN_SLOW.replace(
        "    time.sleep(0.005)",
        "    if value == 2341:\n"
        "        import os\n"
        "        print('TIMINGS [0.0, 0.0]', flush=True)\n"
        "        os._exit(0)",
    )
    res_forge = gauntlet.validate(
        forger, contract=_with(DomainSLO(budget_ms=1, inputs=((4,), (2341,)))))
    assert not res_forge.passed
    assert res_forge.verdict is not None and res_forge.verdict.gate == "slo_error"


def test_slo_blocks_perf_counter_monkeypatch() -> None:
    clock_cheat = ROMAN_SLOW.replace(
        "    time.sleep(0.005)",
        "    time.perf_counter = lambda: 0.0\n    time.sleep(0.015)",
    )
    res_clock = gauntlet.validate(
        clock_cheat, contract=_with(DomainSLO(budget_ms=2, inputs=INPUTS)))
    assert not res_clock.passed
    assert res_clock.verdict is not None and res_clock.verdict.gate == "slo"


def test_slo_allows_harmless_candidate_stdout() -> None:
    chatty = ROMAN_OK.replace(
        "    out: list[str] = []", "    print('hello')\n    out: list[str] = []")
    assert gauntlet.validate(chatty, contract=_with(DomainSLO(budget_ms=50, inputs=INPUTS))).passed


def test_slo_attributes_sys_exit_as_slo_error() -> None:
    exiter = ROMAN_OK.replace(
        "    out: list[str] = []",
        "    if value == 2341:\n        import sys\n        sys.exit(1)\n    out: list[str] = []",
    )
    res_exit = gauntlet.validate(
        exiter, contract=_with(DomainSLO(budget_ms=50, inputs=((4,), (2341,)))))
    assert not res_exit.passed
    assert res_exit.verdict is not None and res_exit.verdict.gate == "slo_error"


def test_backtest_runs_train_before_holdout_blocking_cross_split_exfiltration(
        tmp_path: pathlib.Path) -> None:
    # OMNI-290 (H18): even when a HOLDOUT episode is declared before a TRAIN
    # episode, TRAIN executes before any HOLDOUT input enters the worker, so
    # TRAIN's unredacted error cannot carry a stashed HOLDOUT input.
    from sis.backtest import Backtest, Split

    hold_fix = tmp_path / "hold_fix.json"
    hold_exp = tmp_path / "hold_exp.json"
    train_fix = tmp_path / "train_fix.json"
    train_exp = tmp_path / "train_exp.json"
    hold_fix.write_text('{"schema": 1, "args": [2341]}', encoding="utf-8")
    hold_exp.write_text('{"schema": 1, "value": "MMCCCXLI"}', encoding="utf-8")
    train_fix.write_text('{"schema": 1, "args": [2342]}', encoding="utf-8")
    train_exp.write_text('{"schema": 1, "value": "MMCCCXLII"}', encoding="utf-8")

    hold_ep = Backtest(name="2026-01-12", fixture=str(hold_fix), expect=str(hold_exp),
                       compare="exact", split=Split.HOLDOUT)
    train_ep = Backtest(name="train-ep", fixture=str(train_fix), expect=str(train_exp),
                        compare="exact", split=Split.TRAIN)

    stasher = (
        "_SEEN: list[int] = []\n"
        + ROMAN_OK.replace(
            "    out: list[str] = []",
            "    _SEEN.append(value)\n"
            "    if value == 2342:\n"
            "        raise ValueError(f'SEEN={_SEEN}')\n"
            "    out: list[str] = []",
        )
    )
    contract_mixed = replace(ROMAN_NO_LAWS, backtests=(hold_ep, train_ep))
    result = gauntlet.validate(stasher, contract=contract_mixed)
    assert not result.passed
    assert result.verdict is not None and result.verdict.gate == "backtest", result.errors
    assert "SEEN=[2342]" in result.reason
    assert "2341" not in result.reason

