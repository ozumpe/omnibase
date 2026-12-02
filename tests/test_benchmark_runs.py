"""The benchmark decides over short runs on fresh workers (OMNI-223, M40).

Pure tests of :func:`sis.gauntlet.benchmark_runs_decision`: one run's tight
pairs must not outvote the spread between runs.
"""

import math

import pytest

from sis.gauntlet import (
    BenchmarkVerdict,
    _t_quantile,
    benchmark_decision,
    benchmark_runs_decision,
    median_score,
    run_score,
)

MARGIN = 0.90


def _tight_run(ratio: float, n: int = 20) -> list[tuple[float, float]]:
    """Pairs whose own bootstrap interval is narrow around *ratio*."""
    return [(ratio * (1.0 + 0.002 * (i % 3 - 1)), 1.0) for i in range(n)]


def test_one_lucky_run_among_slower_ones_does_not_accept() -> None:
    # Olaf's case from the OMNI-223 comment: each run is tight, and one of them
    # alone would pass the old single-run rule.
    runs = [_tight_run(r) for r in (0.85, 1.08, 1.09, 1.10, 1.14)]
    assert benchmark_decision(runs[0], max_ratio=MARGIN).verdict is BenchmarkVerdict.ACCEPT
    decision = benchmark_runs_decision(runs, max_ratio=MARGIN)
    assert decision.verdict is BenchmarkVerdict.REJECT
    assert decision.ratio == pytest.approx(1.09, abs=0.01)
    assert len(decision.runs) == 5


def test_the_measured_m40_spread_is_rejected_whichever_run_comes_first() -> None:
    # The eight run ratios measured on develop for the generator candidate.
    measured = [0.876, 0.97, 1.07, 1.07, 1.09, 0.97, 1.21, 1.08]
    for start in range(len(measured) - 4):
        runs = [_tight_run(r) for r in measured[start:start + 5]]
        assert benchmark_runs_decision(runs, max_ratio=MARGIN).verdict is not \
            BenchmarkVerdict.ACCEPT


def test_a_candidate_faster_in_every_run_is_accepted() -> None:
    runs = [_tight_run(r) for r in (0.50, 0.52, 0.49, 0.55, 0.51)]
    decision = benchmark_runs_decision(runs, max_ratio=MARGIN)
    assert decision.verdict is BenchmarkVerdict.ACCEPT
    assert decision.ci_high <= MARGIN


def test_a_median_that_clears_the_margin_with_wide_runs_is_inconclusive() -> None:
    runs = [_tight_run(r) for r in (0.60, 0.85, 0.86, 0.87, 1.40)]
    decision = benchmark_runs_decision(runs, max_ratio=MARGIN)
    assert decision.verdict is BenchmarkVerdict.INCONCLUSIVE


def test_a_slow_candidate_cannot_reach_inconclusive_by_noise() -> None:
    runs = [_tight_run(r) for r in (0.20, 0.95, 1.00, 1.05, 3.0)]
    assert benchmark_runs_decision(runs, max_ratio=MARGIN).verdict is BenchmarkVerdict.REJECT


def test_each_run_scores_total_cost_not_a_typical_pair() -> None:
    # Fast on 70% of inputs, 4x slower on the rest: ~1.9x in total (OMNI-41).
    run = [(0.5, 1.0)] * 7 + [(4.0, 1.0)] * 3
    assert run_score(run) == pytest.approx((3.5 + 12.0) / 10.0)


def test_too_few_scored_runs_are_unmeasurable() -> None:
    runs = [_tight_run(0.5), _tight_run(0.5), [(0.5, 1.0)] * 2, [(math.nan, 1.0)] * 20]
    decision = benchmark_runs_decision(runs, max_ratio=MARGIN)
    assert decision.verdict is BenchmarkVerdict.UNMEASURABLE
    assert len(decision.runs) == 2


def test_the_reducer_is_swappable() -> None:
    runs = [_tight_run(r) for r in (0.80, 0.95, 0.95, 0.96, 0.97)]
    assert benchmark_runs_decision(runs, max_ratio=MARGIN).verdict is BenchmarkVerdict.REJECT
    best = benchmark_runs_decision(runs, max_ratio=MARGIN, reduce=min)
    assert best.ratio == pytest.approx(0.80, abs=0.01)
    assert best.verdict is BenchmarkVerdict.INCONCLUSIVE
    assert median_score([3.0, 1.0, 2.0]) == 2.0


def test_the_decision_is_deterministic_and_described_per_run() -> None:
    runs = [_tight_run(r) for r in (0.70, 0.72, 0.71, 0.69, 0.73)]
    first = benchmark_runs_decision(runs, max_ratio=MARGIN)
    assert benchmark_runs_decision(runs, max_ratio=MARGIN) == first
    assert "5 runs" in first.describe()


@pytest.mark.parametrize(("p", "df", "expected"), [
    (0.975, 1, 12.706), (0.975, 4, 2.776), (0.95, 4, 2.132), (0.995, 10, 3.169),
    (0.975, 30, 2.042),
])
def test_t_quantiles_match_the_table(p: float, df: int, expected: float) -> None:
    assert _t_quantile(p, df) == pytest.approx(expected, abs=0.001)
