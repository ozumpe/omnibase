"""sis.scoring — proper scoring rules for forecasts given as samples (OMNI-312).

A stochastic contract (docs/OMNITRACK_VISION.md §3 E2) is judged by how well a
predictive distribution scored against what happened, not by an exact value.
The candidate's distribution is the N seeded samples it returned for one
question. Every score here is negatively oriented: lower is better, 0 is a
perfect forecast.

- :func:`crps` — continuous ranked probability score of the samples' empirical
  distribution against a real outcome, in the outcome's unit. For a point mass
  it is the absolute error, so it generalises the mean absolute error that
  ``BacktestSkill`` compares today.
- :func:`brier` and :func:`log_score` — for the probability of an event.
  :func:`exceedance_probability` turns samples into such a probability.
- :func:`paired_comparison` — per-question score differences against a
  reference forecast (the climatology baseline, or the merged incumbent),
  decided by a margin with a Student-t interval: the shape of the backtest
  skill decision and of the benchmark's run decision.

Input that is empty or not finite is refused with ``ValueError``; it is never
scored as 0, which would be the best score there is. Pure functions, standard
library only. FORBIDDEN in ``sis/policy.py``: what scores a forecast decides
whether it is promoted.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

DEFAULT_CONFIDENCE = 0.95
# Questions needed before a comparison may decide: a t-interval needs two, and
# with very few its width says nothing. A caller with fewer gets UNMEASURABLE.
MIN_QUESTIONS = 2


def _finite(value: float, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{what} must be a number, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{what} must be finite, got {number!r}")
    return number


def _samples(samples: Sequence[float]) -> list[float]:
    if len(samples) == 0:
        raise ValueError("a forecast needs at least one sample")
    return [_finite(x, "every sample") for x in samples]


def _probability(probability: float) -> float:
    p = _finite(probability, "a probability")
    if not 0.0 <= p <= 1.0:
        raise ValueError(f"a probability must be in [0, 1], got {p!r}")
    return p


def _occurred(occurred: bool) -> bool:
    if not isinstance(occurred, bool):
        raise ValueError(f"occurred must be a bool, got {type(occurred).__name__}")
    return occurred


def crps(samples: Sequence[float], outcome: float) -> float:
    """CRPS of the samples' empirical distribution at *outcome*. Pure.

    Exact integral of ``(F_n(t) - 1_{t >= y})^2`` over adjacent sorted sample
    intervals — algebraically identical to the energy form
    ``mean|X - y| - mean|X - X'| / 2`` for the empirical distribution, still
    ``O(n log n)``, with every summand non-negative (no large-offset
    cancellation and no ``inf - inf`` clamping to ``0.0``). A single sample
    scores its absolute error.
    """
    xs = sorted(_samples(samples))
    y = _finite(outcome, "the outcome")
    n = len(xs)
    total = 0.0
    if y < xs[0]:
        total += xs[0] - y
    for i in range(1, n):
        prev, cur = xs[i - 1], xs[i]
        f = i / n
        if prev < y < cur:
            total += (f * f) * (y - prev) + ((1.0 - f) ** 2) * (cur - y)
        elif cur <= y:
            total += (f * f) * (cur - prev)
        else:
            total += ((1.0 - f) ** 2) * (cur - prev)
    if y > xs[-1]:
        total += y - xs[-1]
    return total


def exceedance_probability(samples: Sequence[float], threshold: float) -> float:
    """Share of the samples strictly above *threshold*: P(event) for Brier/log. Pure."""
    xs = _samples(samples)
    t = _finite(threshold, "the threshold")
    return sum(1 for x in xs if x > t) / len(xs)


def brier(probability: float, occurred: bool) -> float:
    """Brier score ``(p - o)^2`` of one event forecast. Pure."""
    p = _probability(probability)
    happened = _occurred(occurred)
    return (p - (1.0 if happened else 0.0)) ** 2


def log_score(probability: float, occurred: bool) -> float:
    """Negative log likelihood of what happened, in nats. Pure.

    A probability of 0 for an event that happened scores ``math.inf``: the
    rule's honest answer, and :func:`paired_comparison` refuses it rather than
    average it, so a caller that wants to compare such forecasts bounds the
    probabilities first (a contract field, not the candidate's choice).
    """
    p = _probability(probability)
    happened = _occurred(occurred)
    if happened:
        if p == 0.0:
            return math.inf
        return 0.0 if p == 1.0 else -math.log(p)
    if p == 1.0:
        return math.inf
    return 0.0 if p == 0.0 else -math.log1p(-p)


class ComparisonVerdict(str, Enum):
    ACCEPT = "accept"              # the score is lower by the margin, and the interval confirms it
    REJECT = "reject"              # the mean score misses the margin
    INCONCLUSIVE = "inconclusive"  # the mean clears the margin, the interval cannot confirm it
    UNMEASURABLE = "unmeasurable"  # too few questions, or a reference that scores 0 throughout


@dataclass(frozen=True)
class Comparison:
    """The outcome of :func:`paired_comparison`, all scores lower-is-better.

    ``ci_low`` and ``ci_high`` bound the mean of the per-question margin
    contrast ``candidate - (1 - margin) * reference``, tested against 0
    (equal to ``candidate - reference`` when ``margin == 0``).
    """

    verdict: ComparisonVerdict
    questions: int
    candidate_mean: float
    reference_mean: float
    skill: float          # 1 - candidate_mean / reference_mean; NaN when unmeasurable
    mean_difference: float  # mean of candidate - reference per question
    ci_low: float         # lower bound on mean(candidate - (1 - margin) * reference)
    ci_high: float        # upper bound on mean(candidate - (1 - margin) * reference)
    margin: float
    confidence: float


def _t_betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularised incomplete beta function."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)),
                   -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + aa * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + aa / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < 1e-14:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta ``I_x(a, b)``."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _t_betacf(a, b, x) / a
    return 1.0 - front * _t_betacf(b, a, 1.0 - x) / b


def t_quantile(p: float, df: int) -> float:
    """The *p* quantile of Student's t with *df* degrees of freedom, 0.5 < p < 1. Pure."""
    prob = _finite(p, "p")
    if not 0.5 < prob < 1.0:
        raise ValueError(f"p must be in (0.5, 1), got {prob!r}")
    if isinstance(df, bool) or not isinstance(df, int) or df < 1:
        raise ValueError(f"df must be an integer >= 1, got {df!r}")

    def upper_tail(t: float) -> float:
        return 0.5 * _betainc(df / 2.0, 0.5, df / (df + t * t))

    low, high = 0.0, 1.0
    while upper_tail(high) > 1.0 - prob:
        high *= 2.0
    for _ in range(100):
        mid = (low + high) / 2.0
        if upper_tail(mid) > 1.0 - prob:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def paired_comparison(
    candidate: Sequence[float],
    reference: Sequence[float],
    *,
    margin: float,
    confidence: float = DEFAULT_CONFIDENCE,
) -> Comparison:
    """Is the candidate's mean score at least *margin* below the reference's? Pure.

    *candidate* and *reference* are per-question scores of the same questions,
    in the same order, from one rule. The question is the backtest skill
    check's (``cand < (1 - margin) * ref`` on the means), so ``margin=0.10``
    asks for a score 10% lower. The evidence is the per-question margin
    contrast ``c_i - (1 - margin) * r_i``: a Student-t interval on its mean
    must lie strictly below ``0`` to accept, accounting for the variance of
    both forecasts and their covariance across questions. A tie loses, so a
    candidate equal to its reference is rejected even at margin 0 (the no-op
    analogue).

    - ``ACCEPT`` — the mean contrast and the interval's upper bound are < 0.
    - ``REJECT`` — the mean contrast is >= 0 (misses or only meets the margin).
    - ``INCONCLUSIVE`` — the mean contrast is < 0, the interval upper bound is >= 0.
    - ``UNMEASURABLE`` — fewer than :data:`MIN_QUESTIONS` questions, or a
      reference that scores 0 on every question (nothing to be better than).

    Unequal lengths, a negative or non-finite score, a margin outside
    ``[0, 1)`` or a confidence outside ``(0, 1)`` is refused.
    """
    if len(candidate) != len(reference):
        raise ValueError(f"paired scores need one per question on both sides, got "
                         f"{len(candidate)} and {len(reference)}")
    m = _finite(margin, "the margin")
    if not 0.0 <= m < 1.0:
        raise ValueError(f"margin must be in [0, 1), got {m!r}")
    conf = _finite(confidence, "the confidence")
    if not 0.0 < conf < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {conf!r}")
    cand = [_finite(s, "every candidate score") for s in candidate]
    ref = [_finite(s, "every reference score") for s in reference]
    if any(s < 0.0 for s in (*cand, *ref)):
        raise ValueError("scores here are lower-is-better and never negative")
    n = len(cand)
    nan = math.nan
    if n < MIN_QUESTIONS:
        return Comparison(ComparisonVerdict.UNMEASURABLE, n, nan, nan, nan, nan, nan, nan,
                          m, conf)
    scale = max(max(cand), max(ref))
    if scale == 0.0:
        return Comparison(ComparisonVerdict.UNMEASURABLE, n, 0.0, 0.0, nan, 0.0, 0.0, 0.0, m, conf)
    # Scale into [0, 1] before fmean/stdev so huge finite scores cannot raise
    # OverflowError in math.fsum or squaring; the test and skill are scale-invariant.
    c_scaled = [c / scale for c in cand]
    r_scaled = [r / scale for r in ref]
    cand_mean_s, ref_mean_s = statistics.fmean(c_scaled), statistics.fmean(r_scaled)
    mean_diff_s = statistics.fmean(c - r for c, r in zip(c_scaled, r_scaled, strict=True))
    contrast_s = [c - (1.0 - m) * r for c, r in zip(c_scaled, r_scaled, strict=True)]
    mean_contrast_s = statistics.fmean(contrast_s)
    half_s = t_quantile(0.5 + conf / 2.0, n - 1) * statistics.stdev(contrast_s) / math.sqrt(n)
    low_s, high_s = mean_contrast_s - half_s, mean_contrast_s + half_s
    cand_mean, ref_mean = cand_mean_s * scale, ref_mean_s * scale
    mean_diff = mean_diff_s * scale
    low, high = low_s * scale, high_s * scale
    if ref_mean_s == 0.0:
        return Comparison(ComparisonVerdict.UNMEASURABLE, n, cand_mean, ref_mean, nan,
                          mean_diff, low, high, m, conf)
    if mean_contrast_s >= 0.0:
        verdict = ComparisonVerdict.REJECT
    elif high_s < 0.0:
        verdict = ComparisonVerdict.ACCEPT
    else:
        verdict = ComparisonVerdict.INCONCLUSIVE
    return Comparison(verdict, n, cand_mean, ref_mean, 1.0 - cand_mean_s / ref_mean_s,
                      mean_diff, low, high, m, conf)
