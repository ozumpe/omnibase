"""OMNI-312 (Phase C 1): proper scoring rules for sampled forecasts."""

from __future__ import annotations

import math
import random
import statistics

import pytest

from sis import policy, scoring
from sis.scoring import ComparisonVerdict, brier, crps, exceedance_probability, log_score

# -- closed forms ---------------------------------------------------------------

def test_crps_of_a_point_mass_is_the_absolute_error() -> None:
    assert crps([3.0], 5.5) == pytest.approx(2.5)
    assert crps([2.0, 2.0, 2.0], -1.0) == pytest.approx(3.0)


def test_crps_of_two_samples_matches_the_hand_value() -> None:
    # mean|X - y| = (1 + 1) / 2 = 1; mean|X - X'| over 4 ordered pairs = 2 * 2 / 4 = 1
    assert crps([0.0, 2.0], 1.0) == pytest.approx(1.0 - 0.5)
    # outcome outside the samples: (3 + 1) / 2 - 0.5
    assert crps([0.0, 2.0], 3.0) == pytest.approx(2.0 - 0.5)


def test_crps_matches_the_quadratic_energy_form() -> None:
    rng = random.Random(7)
    xs = [rng.gauss(0.0, 1.0) for _ in range(40)]
    y = 0.3
    n = len(xs)
    slow = (sum(abs(x - y) for x in xs) / n
            - sum(abs(a - b) for a in xs for b in xs) / (2 * n * n))
    assert crps(xs, y) == pytest.approx(slow, rel=1e-12)


def test_crps_of_a_normal_sample_approaches_the_closed_form() -> None:
    # CRPS of N(0, 1) at y=0 is (sqrt(2) - 1) / sqrt(pi)
    rng = random.Random(1)
    xs = [rng.gauss(0.0, 1.0) for _ in range(4000)]
    assert crps(xs, 0.0) == pytest.approx((math.sqrt(2) - 1) / math.sqrt(math.pi), abs=0.01)


def test_crps_does_not_clamp_overflow_to_zero_or_cancel_large_offsets() -> None:
    # OMNI-312 follow-up: the energy-form subtraction turned [-1e308, 1e308]
    # into inf - inf = nan -> max(0.0, nan) = 0.0 (a perfect score).
    # OMNI-336 (L99): adjacent spans whose unweighted difference overflows still
    # produce the finite weighted score when representable.
    assert crps([-1e308, 1e308], 0.0) == pytest.approx(5e307)
    assert crps([-1e308, 1e308], 1e308) == pytest.approx(5e307)
    assert crps([-1e308, 1e308], -1e308) == pytest.approx(5e307)
    assert crps([-1e308, 1e308], 0.9e308) == pytest.approx(5e307)
    assert crps([-1e308, 1e308], 1.5e308) == pytest.approx(1e308)
    # Truly non-representable score still returns inf (never clamped to 0).
    assert crps([-1e308], 1e308) == math.inf
    # Large offset with small spread: exact integral avoids energy cancellation
    # and preserves precision for nearby large values.
    assert crps([1e15, 1e15 + 1.0], 1e15 + 0.5) == pytest.approx(0.25)
    xs = [1e12 + i * 1e-5 for i in range(100)]
    shifted = [i * 1e-5 for i in range(100)]
    assert crps(xs, 1e12 + 50 * 1e-5) == pytest.approx(crps(shifted, 50 * 1e-5), rel=0.02)


def test_brier_closed_forms() -> None:
    assert brier(1.0, True) == 0.0
    assert brier(0.0, False) == 0.0
    assert brier(0.0, True) == 1.0
    assert brier(0.7, True) == pytest.approx(0.09)
    assert brier(0.7, False) == pytest.approx(0.49)


def test_log_score_closed_forms() -> None:
    assert log_score(1.0, True) == 0.0 and not math.copysign(1.0, log_score(1.0, True)) < 0
    assert log_score(0.0, False) == 0.0 and not math.copysign(1.0, log_score(0.0, False)) < 0
    assert log_score(0.5, True) == pytest.approx(math.log(2))
    assert log_score(0.8, False) == pytest.approx(-math.log(0.2))
    assert log_score(1e-17, False) == pytest.approx(1e-17)
    assert log_score(0.0, True) == math.inf
    assert log_score(1.0, False) == math.inf


def test_exceedance_probability_counts_strictly_above() -> None:
    assert exceedance_probability([1.0, 2.0, 3.0, 4.0], 2.0) == 0.5
    assert exceedance_probability([1.0], 5.0) == 0.0


# -- propriety: the truth scores best in expectation ----------------------------

def _mean_crps(sampler: random.Random, mu: float, sigma: float, truth: list[float],
               n: int = 200) -> float:
    total = 0.0
    for y in truth:
        total += crps([sampler.gauss(mu, sigma) for _ in range(n)], y)
    return total / len(truth)


def test_crps_prefers_the_true_distribution_to_a_shifted_or_wider_one() -> None:
    rng = random.Random(2026)
    truth = [rng.gauss(10.0, 2.0) for _ in range(400)]
    true_score = _mean_crps(random.Random(1), 10.0, 2.0, truth)
    assert true_score < _mean_crps(random.Random(1), 11.0, 2.0, truth)
    assert true_score < _mean_crps(random.Random(1), 10.0, 4.0, truth)
    assert true_score < _mean_crps(random.Random(1), 10.0, 0.5, truth)


@pytest.mark.parametrize("rule", [brier, log_score])
def test_event_rules_prefer_the_true_probability(rule) -> None:  # type: ignore[no-untyped-def]
    rng = random.Random(5)
    outcomes = [rng.random() < 0.3 for _ in range(5000)]

    def mean(p: float) -> float:
        return statistics.fmean(rule(p, o) for o in outcomes)

    observed = sum(outcomes) / len(outcomes)
    assert mean(observed) < mean(observed + 0.15)
    assert mean(observed) < mean(observed - 0.15)
    assert mean(observed) < mean(0.5)


# -- refusals: bad input is never scored as 0 -----------------------------------

@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_samples_and_outcomes_are_refused(bad: float) -> None:
    with pytest.raises(ValueError):
        crps([1.0, bad], 1.0)
    with pytest.raises(ValueError):
        crps([1.0, 2.0], bad)
    with pytest.raises(ValueError):
        exceedance_probability([bad], 0.0)
    with pytest.raises(ValueError):
        brier(bad, True)
    with pytest.raises(ValueError):
        log_score(bad, False)


def test_empty_forecasts_are_refused() -> None:
    with pytest.raises(ValueError):
        crps([], 1.0)
    with pytest.raises(ValueError):
        exceedance_probability([], 1.0)


@pytest.mark.parametrize("bad", [-0.01, 1.01, True, "0.5", None])
def test_probabilities_outside_the_unit_interval_or_not_numbers_are_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        brier(bad, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        log_score(bad, True)  # type: ignore[arg-type]


def test_a_bool_sample_is_refused() -> None:
    with pytest.raises(ValueError):
        crps([True, 2.0], 1.0)  # type: ignore[list-item]


@pytest.mark.parametrize("bad", [0, 1, "false", None])
def test_non_bool_occurred_is_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        brier(0.5, bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        log_score(0.5, bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("p,df", [
    (0.5, 5), (0.4, 5), (1.0, 5), (1.5, 5), (math.nan, 5),
    (0.95, 0), (0.95, -2), (0.95, True), (0.95, 2.5),
])
def test_t_quantile_refuses_out_of_range_inputs(p: float, df: object) -> None:
    with pytest.raises(ValueError):
        scoring.t_quantile(p, df)  # type: ignore[arg-type]


# -- paired comparison ----------------------------------------------------------

def test_a_clearly_better_candidate_is_accepted() -> None:
    ref = [1.0, 1.2, 0.9, 1.1, 1.0, 0.95, 1.05, 1.0]
    cand = [r * 0.7 for r in ref]
    result = scoring.paired_comparison(cand, ref, margin=0.1)
    assert result.verdict is ComparisonVerdict.ACCEPT
    assert result.skill == pytest.approx(0.3)
    assert result.ci_high < 0.0


def test_paired_comparison_accounts_for_reference_variance_at_positive_margin() -> None:
    # OMNI-312 follow-up: constant additive drop gives zero stdev(c - r), which
    # falsely accepted when the big week barely improved (8.4% vs 20% margin).
    ref_outlier = [0.5, 0.5, 0.5, 2.5]
    cand_const = [r - 0.21 for r in ref_outlier]
    assert scoring.paired_comparison(cand_const, ref_outlier, margin=0.20).verdict \
        is ComparisonVerdict.INCONCLUSIVE
    # Conversely, a uniform 25% cut on every question clears a 20% margin cleanly.
    ref_varied = [0.2, 0.3, 0.4, 0.5, 0.6, 1.0]
    cand_mult = [0.75 * r for r in ref_varied]
    assert scoring.paired_comparison(cand_mult, ref_varied, margin=0.20).verdict \
        is ComparisonVerdict.ACCEPT


def test_paired_comparison_does_not_overflow_on_huge_finite_scores() -> None:
    # Scaling by max score avoids OverflowError in fsum/stdev.
    huge = [5e307] * 8
    small = [1.0] * 8
    assert scoring.paired_comparison(huge, small, margin=0.1).verdict is ComparisonVerdict.REJECT
    assert scoring.paired_comparison(small, huge, margin=0.1).verdict is ComparisonVerdict.ACCEPT


def test_a_candidate_that_misses_the_margin_is_rejected() -> None:
    ref = [1.0, 1.2, 0.9, 1.1]
    cand = [r * 0.95 for r in ref]
    assert scoring.paired_comparison(cand, ref, margin=0.1).verdict is ComparisonVerdict.REJECT


def test_an_identical_candidate_is_rejected_at_zero_margin() -> None:
    # The no-op analogue: equal to the reference is not better than it.
    ref = [1.0, 2.0, 3.0]
    result = scoring.paired_comparison(list(ref), ref, margin=0.0)
    assert result.verdict is ComparisonVerdict.REJECT


def test_a_noisy_gain_is_inconclusive_not_accepted() -> None:
    ref = [1.0, 1.0, 1.0, 1.0]
    cand = [0.2, 1.4, 0.3, 1.3]   # mean 0.8 clears a 10% margin, spread is huge
    assert scoring.paired_comparison(cand, ref, margin=0.1).verdict \
        is ComparisonVerdict.INCONCLUSIVE


def test_too_few_questions_or_a_perfect_reference_is_unmeasurable() -> None:
    assert scoring.paired_comparison([0.1], [1.0], margin=0.1).verdict \
        is ComparisonVerdict.UNMEASURABLE
    result = scoring.paired_comparison([0.0, 0.0], [0.0, 0.0], margin=0.1)
    assert result.verdict is ComparisonVerdict.UNMEASURABLE
    assert math.isnan(result.skill)


@pytest.mark.parametrize("cand,ref", [
    ([1.0, math.nan], [1.0, 1.0]),
    ([1.0, math.inf], [1.0, 1.0]),
    ([1.0, 1.0], [1.0, -1.0]),
    ([1.0], [1.0, 1.0]),
])
def test_bad_scores_are_refused(cand: list[float], ref: list[float]) -> None:
    with pytest.raises(ValueError):
        scoring.paired_comparison(cand, ref, margin=0.1)


@pytest.mark.parametrize("margin,confidence", [(-0.1, 0.95), (1.0, 0.95), (0.1, 1.0),
                                               (0.1, 0.0), (math.nan, 0.95)])
def test_bad_margin_or_confidence_is_refused(margin: float, confidence: float) -> None:
    with pytest.raises(ValueError):
        scoring.paired_comparison([1.0, 1.0], [1.0, 1.0], margin=margin,
                                  confidence=confidence)


def test_an_infinite_log_score_cannot_be_compared() -> None:
    with pytest.raises(ValueError):
        scoring.paired_comparison([log_score(0.0, True), 0.1], [0.5, 0.5], margin=0.1)


# -- guardrail tier ------------------------------------------------------------

def test_the_scoring_rules_are_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/scoring.py") is policy.ChangeTier.FORBIDDEN


def test_the_t_quantile_is_the_benchmark_s() -> None:
    from sis import gauntlet
    assert gauntlet._t_quantile is scoring.t_quantile
