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
- Both decisions allow for a forecast horizon (OMNI-360): questions asked
  every week about an answer *h* weeks ahead share ``h - 1`` of their weeks, so
  neighbours are not independent evidence. At one week nothing changes.

Input that is empty or not finite is refused with ``ValueError``; it is never
scored as 0, which would be the best score there is. Pure functions, standard
library only. FORBIDDEN in ``sis/policy.py``: what scores a forecast decides
whether it is promoted.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

DEFAULT_CONFIDENCE = 0.95
# Questions needed before a comparison may decide: a t-interval needs two, and
# with very few its width says nothing. A caller with fewer gets UNMEASURABLE.
MIN_QUESTIONS = 2

# --- overlapping questions (OMNI-360) ----------------------------------------
#
# The interval of a horizon above one week is over blocks of consecutive
# questions, each this many horizons long: long enough that only a block's
# edges overlap its neighbour, short enough that some years of weekly questions
# still make some twenty blocks. Slower swings than a block are not allowed for.
BLOCK_HORIZONS = 4
# Fewer blocks than this say nothing about how blocks spread.
MIN_BLOCKS = 5
MAX_HORIZON = 26


def check_horizon(horizon: int) -> int:
    """*horizon* in questions, a whole number from 1 to :data:`MAX_HORIZON`, or ``ValueError``."""
    if type(horizon) is not int or not 1 <= horizon <= MAX_HORIZON:
        raise ValueError(f"a forecast horizon is a whole number of weeks from 1 to "
                         f"{MAX_HORIZON}, got {horizon!r}")
    return horizon


def min_questions(horizon: int) -> int:
    """The fewest questions a comparison at *horizon* may decide on. Pure."""
    h = check_horizon(horizon)
    return MIN_QUESTIONS if h == 1 else MIN_BLOCKS * BLOCK_HORIZONS * h


def _overlap_correlation(lag: int, horizon: int) -> float:
    """Correlation of two *horizon*-week changes that start *lag* weeks apart, for a series
    whose weekly moves are independent: the share of their weeks they have in common."""
    return max(0.0, 1.0 - lag / horizon)


def coverage_inflation(horizon: int) -> float:
    """How much overlap widens the variance of an interval's observed coverage. Pure.

    Whether an outcome lies in a central interval depends on the size of the
    miss, not its sign, and for normal misses with correlation ``r`` two such
    events correlate by at most ``r ** 2``. A fixed factor, not one estimated
    from the candidate's own misses: a model whose misses come in clusters must
    not earn a wider band by it.
    """
    h = check_horizon(horizon)
    return 1.0 + 2.0 * math.fsum(_overlap_correlation(k, h) ** 2 for k in range(1, h))


def _block_interval(contrast: Sequence[float], weights: Sequence[float] | None, mean: float,
                    horizon: int, probability: float) -> float:
    """Half the width of the interval on *mean* over blocks of overlapping questions. Pure.

    The questions, in time order, are cut into nearly equal blocks of
    ``BLOCK_HORIZONS * horizon`` or more, and Student's t is applied to the
    blocks. Two neighbouring blocks still overlap at their edge, which the
    spread between blocks cannot show, so the variance is raised by what full
    overlap there leaves out.
    """
    n = len(contrast)
    w = [1.0] * n if weights is None else list(weights)
    count = n // (BLOCK_HORIZONS * horizon)
    edges = [i * n // count for i in range(count + 1)]
    sums = [math.fsum(w[i] * (contrast[i] - mean) for i in range(a, b))
            for a, b in zip(edges, edges[1:], strict=False)]
    sizes = [math.fsum(w[a:b]) for a, b in zip(edges, edges[1:], strict=False)]
    total = math.fsum(sizes)
    variance = count / (count - 1) * math.fsum(s * s for s in sums) / (total * total)
    length = n / count
    seen = 1.0 + 2.0 * math.fsum((1.0 - k / length) * _overlap_correlation(k, horizon)
                                 for k in range(1, horizon))
    effective = total * total / math.fsum(s * s for s in sizes)
    df = max(1, round(effective) - 1)
    # Changes that share no more than their weeks sum to a factor of horizon.
    return t_quantile(probability, df) * math.sqrt(variance * horizon / seen)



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


def _weighted_span(weight: float, low: float, high: float) -> float:
    """``weight * (high - low)`` without intermediate overflow when representable."""
    span = high - low
    if math.isfinite(span):
        return weight * span
    return weight * high - weight * low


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
            total += (_weighted_span(f * f, prev, y)
                      + _weighted_span((1.0 - f) ** 2, y, cur))
        elif cur <= y:
            total += _weighted_span(f * f, prev, cur)
        else:
            total += _weighted_span((1.0 - f) ** 2, prev, cur)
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


def _weights(weights: Sequence[float] | None, n: int) -> list[float] | None:
    """Checked per-question weights, or None when they would change nothing."""
    if weights is None:
        return None
    if len(weights) != n:
        raise ValueError(f"one weight per question, got {len(weights)} for {n}")
    w = [_finite(x, "every weight") for x in weights]
    if any(x <= 0.0 for x in w):
        raise ValueError("every weight is positive")
    return None if len(set(w)) <= 1 else w


def paired_comparison(
    candidate: Sequence[float],
    reference: Sequence[float],
    *,
    margin: float,
    confidence: float = DEFAULT_CONFIDENCE,
    weights: Sequence[float] | None = None,
    horizon: int = 1,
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

    *weights* (OMNI-320), one positive weight per question, weigh the means
    and the interval (reliability weights; the t-interval's degrees of
    freedom follow the effective number of questions). Equal weights, or
    None, take exactly the unweighted path.

    *horizon* (OMNI-360) is how many questions ahead each answer lies. Above 1
    neighbouring questions overlap: the scores must be in time order, the
    interval is over blocks of them (:func:`_block_interval`), and fewer than
    :func:`min_questions` is ``UNMEASURABLE``. At 1 nothing changes.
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
    w = _weights(weights, n)
    nan = math.nan
    if n < min_questions(horizon):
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
    if w is not None:
        w_scale = max(w)
        w_scaled = [wi / w_scale for wi in w]
        total = math.fsum(w_scaled)
        cand_mean_s = math.fsum(wi * c for wi, c in zip(w_scaled, c_scaled, strict=True)) / total
        ref_mean_s = math.fsum(wi * r for wi, r in zip(w_scaled, r_scaled, strict=True)) / total
        mean_diff_s = (
            math.fsum(wi * (c - r)
                      for wi, c, r in zip(w_scaled, c_scaled, r_scaled, strict=True)) / total
        )
        mean_contrast_s = math.fsum(wi * x
                                    for wi, x in zip(w_scaled, contrast_s, strict=True)) / total
        squares = math.fsum(wi * wi for wi in w_scaled)
        denom = total - squares / total
        if denom <= 0.0:
            cand_mean, ref_mean = cand_mean_s * scale, ref_mean_s * scale
            skill = nan if ref_mean_s == 0.0 else 1.0 - cand_mean_s / ref_mean_s
            return Comparison(ComparisonVerdict.UNMEASURABLE, n, cand_mean, ref_mean,
                              skill, mean_diff_s * scale, nan, nan, m, conf)
        spread = math.fsum(wi * (x - mean_contrast_s) ** 2
                           for wi, x in zip(w_scaled, contrast_s, strict=True))
        variance = spread / denom
        effective = total * total / squares
        df = max(1, int(effective) - 1)
        half_s = t_quantile(0.5 + conf / 2.0, df) * math.sqrt(variance * squares) / total
    if horizon > 1:
        half_s = _block_interval(contrast_s, w, mean_contrast_s, horizon, 0.5 + conf / 2.0)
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


# --- calibration (OMNI-314) -------------------------------------------------
#
# Skill alone is not enough: a sharp model can be badly miscalibrated, and an
# always-climatology model is calibrated and useless (docs/OMNITRACK_VISION.md
# §3 E2). The backtest's stochastic path checks both: calibration here, skill
# by paired_comparison against the baseline.

DEFAULT_CALIBRATION_LEVELS = (0.5, 0.9)
# Two standard errors of a binomial coverage: about 95% of calibrated models
# pass each level. Conservative in the direction that matters: a wider band
# passes more, so the floor on questions below is what stops luck.
DEFAULT_CALIBRATION_Z = 2.0
# Below this many held-out questions a coverage band is wide enough to pass
# almost anything, so the contract is refused rather than judged by chance.
DEFAULT_CALIBRATION_MIN_QUESTIONS = 20
MIN_CALIBRATION_QUESTIONS = 5


class CalibrationVerdict(str, Enum):
    """What the calibration check found."""

    CALIBRATED = "calibrated"
    OVERCONFIDENT = "overconfident"     # too few outcomes inside the intervals
    UNDERCONFIDENT = "underconfident"   # too many: the intervals are too wide
    TOO_FEW = "too_few"                 # not enough questions to tell


@dataclass(frozen=True)
class CalibrationCheck:
    """How the held-out coverage of central intervals is judged; human-set, per contract.

    *levels* are central-interval probabilities (0.5: the middle half of the
    forecast). Each level's observed coverage must lie within
    ``z * sqrt(level * (1 - level) / n)`` of the level, *n* being the number of
    held-out questions, and *n* must be at least *min_questions*.
    """

    levels: tuple[float, ...] = DEFAULT_CALIBRATION_LEVELS
    z: float = DEFAULT_CALIBRATION_Z
    min_questions: int = DEFAULT_CALIBRATION_MIN_QUESTIONS

    def __post_init__(self) -> None:
        if not self.levels or any(not 0.0 < _finite(lv, "a level") < 1.0
                                  for lv in self.levels):
            raise ValueError(f"calibration levels must be in (0, 1), got {self.levels!r}")
        if not 0.0 < _finite(self.z, "z") <= 4.0:
            raise ValueError(f"calibration z must be in (0, 4], got {self.z!r}")
        if type(self.min_questions) is not int \
                or self.min_questions < MIN_CALIBRATION_QUESTIONS:
            raise ValueError(f"calibration min_questions must be a whole number of at least "
                             f"{MIN_CALIBRATION_QUESTIONS}, got {self.min_questions!r}")


@dataclass(frozen=True)
class Calibration:
    """The check's result: the verdict and, when not calibrated, the level that failed."""

    verdict: CalibrationVerdict
    questions: int
    level: float | None = None


def _in_central_interval(u: float, level: float) -> bool:
    # Allow one unit in the last place at the midpoint for rounding the PIT
    # and half-width, so both ends of the closed interval are included.
    return abs(u - 0.5) <= level / 2.0 + math.ulp(0.5)


def attainable_coverage(samples: int, level: float) -> float:
    """Expected central-interval coverage of uniform discrete PIT ranks. Pure.

    With *samples* distinct draws from a calibrated continuous forecast, the
    outcome's rank ``r`` is uniform on ``{0, ..., samples}`` and
    ``pit = (r + 0.5) / (samples + 1)``. At finite sample counts the fraction
    of ranks inside ``|pit - 0.5| <= level / 2`` can differ materially from the
    nominal *level* (e.g. 9/11 at ``samples=10, level=0.9``).
    """
    if type(samples) is not int or samples < 1:
        raise ValueError(f"samples must be a positive whole number, got {samples!r}")
    lv = _finite(level, "a level")
    if not 0.0 < lv < 1.0:
        raise ValueError(f"calibration level must be in (0, 1), got {lv!r}")
    if samples >= 1 << 53:
        return lv
    denom = samples + 1
    left_end = samples // 2 + 1
    right_start = (samples + 1) // 2
    lo, lo_r = 0, left_end
    while lo < lo_r:
        m = (lo + lo_r) // 2
        if _in_central_interval((m + 0.5) / denom, lv):
            lo_r = m
        else:
            lo = m + 1
    hi_excl, hi_r = right_start, denom
    while hi_excl < hi_r:
        m = (hi_excl + hi_r) // 2
        if _in_central_interval((m + 0.5) / denom, lv):
            hi_excl = m + 1
        else:
            hi_r = m
    return (hi_excl - lo) / denom


def pit(samples: Sequence[float], outcome: float) -> float:
    """Where *outcome* falls in the samples' distribution, in (0, 1). Pure.

    The probability integral transform from ranks: with *r* samples below the
    outcome (ties count half, deterministically, with no RNG so replay is exact)
    out of *n*, ``(r + 0.5) / (n + 1)``. For a calibrated continuous forecast
    ties have probability zero and the ranks are uniform on ``{0, ..., n}``;
    repeated ties pull PITs toward ``0.5`` and surface as ``UNDERCONFIDENT``
    rather than being hidden by random tie-breaking. The outcome lies inside a
    central interval of probability *level* when ``|pit - 0.5| <= level / 2``.
    """
    xs = _samples(samples)
    y = _finite(outcome, "the outcome")
    below = sum(1.0 if x < y else 0.5 if x == y else 0.0 for x in xs)
    return (below + 0.5) / (len(xs) + 1)


def calibration(
    pits: Sequence[float],
    check: CalibrationCheck,
    *,
    samples: int | None = None,
    horizon: int = 1,
) -> Calibration:
    """Is the held-out coverage of each central interval within its band? Pure.

    *pits* holds one :func:`pit` per held-out question. When *samples* is given
    (the per-question sample count used to compute each PIT), each level's
    expected coverage and binomial standard error use
    :func:`attainable_coverage` for the discrete rank grid instead of the
    continuous nominal *level*; an unresolvable level (attainable coverage 0 or
    1) raises ``ValueError``. Fewer than ``check.min_questions`` gives
    ``TOO_FEW``, never a pass. Levels are checked in the order given; the first
    outside its band decides: too little coverage is ``OVERCONFIDENT``
    (intervals too narrow), too much ``UNDERCONFIDENT``.

    With a *horizon* above 1 the questions overlap (OMNI-360), so they count
    as fewer: the band and the ``min_questions`` floor use the number divided
    by :func:`coverage_inflation`.
    """
    values = [_finite(u, "every pit") for u in pits]
    if any(not 0.0 < u < 1.0 for u in values):
        raise ValueError("a pit lies strictly between 0 and 1")
    targets: list[tuple[float, float]] = []
    if samples is not None:
        if type(samples) is not int or samples < 1:
            raise ValueError(f"samples must be a positive whole number, got {samples!r}")
        for level in check.levels:
            expected = attainable_coverage(samples, level)
            if not 0.0 < expected < 1.0:
                raise ValueError(
                    f"samples={samples} cannot resolve calibration level {level:g} "
                    f"(attainable coverage is {expected:g})"
                )
            targets.append((level, expected))
    else:
        targets = [(level, level) for level in check.levels]
    n = len(values)
    independent = n / coverage_inflation(horizon)
    if independent < check.min_questions:
        return Calibration(CalibrationVerdict.TOO_FEW, n)
    for level, expected in targets:
        covered = sum(1 for u in values if _in_central_interval(u, level)) / n
        band = check.z * math.sqrt(expected * (1.0 - expected) / independent)
        if covered < expected - band:
            return Calibration(CalibrationVerdict.OVERCONFIDENT, n, level)
        if covered > expected + band:
            return Calibration(CalibrationVerdict.UNDERCONFIDENT, n, level)
    return Calibration(CalibrationVerdict.CALIBRATED, n)


# --- shocks (OMNI-320) ------------------------------------------------------
#
# Olaf, 2026-12-19: "shocks need to count more, however, the model will miss
# inputs that are causing these shocks, so it may learn something but not the
# right thing." So a held-out week whose outcome jumped counts more only when a
# known input moved with it (explained); a jump no input explains keeps weight 1
# and is counted, as the sign of a missing input.

DEFAULT_SHOCK_QUANTILE = 0.9
# Weekly changes a threshold needs: a decile of fewer is a guess.
MIN_SHOCK_HISTORY = 20


def quantile(values: Sequence[float], q: float) -> float:
    """The *q* quantile of *values*, linearly interpolated between order statistics. Pure."""
    xs = sorted(_samples(values))
    p = _finite(q, "q")
    if not 0.0 <= p <= 1.0:
        raise ValueError(f"q must be in [0, 1], got {p!r}")
    position = p * (len(xs) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high or xs[low] == xs[high]:
        return xs[low]
    frac = position - low
    return (1.0 - frac) * xs[low] + frac * xs[high]


def shock_threshold(changes: Sequence[float], q: float = DEFAULT_SHOCK_QUANTILE) -> float:
    """How large a weekly move must be to count as a shock: the *q* quantile of *changes*. Pure.

    *changes* are absolute week-on-week moves of the target **in the training
    split only**, so no held-out answer can move the threshold. Fewer than
    :data:`MIN_SHOCK_HISTORY`, or a zero threshold (every week a shock), is
    refused.
    """
    if len(changes) < MIN_SHOCK_HISTORY:
        raise ValueError(f"a shock threshold needs at least {MIN_SHOCK_HISTORY} weekly "
                         f"changes, got {len(changes)}")
    if any(_finite(c, "every change") < 0.0 for c in changes):
        raise ValueError("changes are absolute moves, never negative")
    threshold = quantile(changes, q)
    if threshold <= 0.0:
        raise ValueError("the training split barely moves: a zero threshold would make "
                         "every week a shock")
    return threshold


def is_shock(previous: float, outcome: float, threshold: float) -> bool:
    """Whether the move from *previous* to *outcome* is beyond *threshold*. Pure."""
    return abs(_finite(outcome, "the outcome") - _finite(previous, "the previous value")) \
        > _finite(threshold, "the threshold")


def shock_weights(shocks: Sequence[bool], explained: Sequence[bool],
                  weight: float) -> list[float]:
    """Per-question weights: *weight* for an explained shock, 1 otherwise. Pure.

    An unexplained shock keeps weight 1: fitting a jump no input explains
    earns the candidate nothing extra.
    """
    if len(shocks) != len(explained):
        raise ValueError("one explained flag per question")
    w = _finite(weight, "the shock weight")
    if w < 1.0:
        raise ValueError(f"a shock weight is at least 1, got {w!r}")
    return [w if s and e else 1.0 for s, e in zip(shocks, explained, strict=True)]


def unexplained_shocks(shocks: Sequence[bool], explained: Sequence[bool]) -> int:
    """How many shocks no known input explains: the likely-missing-input count. Pure."""
    if len(shocks) != len(explained):
        raise ValueError("one explained flag per question")
    return sum(1 for s, e in zip(shocks, explained, strict=True) if s and not e)


# --- scenario bounds (OMNI-315) ----------------------------------------------

BOUND_STATS = ("median", "mean", "lower", "upper", "width")
BOUND_OPS = ("<", "<=", ">", ">=")
DEFAULT_BOUND_LEVEL = 0.9


@dataclass(frozen=True)
class Bound:
    """An expected *bound* on a scenario's forecast, not an expected value (§3 E2).

    ``stat`` of the samples for ``case`` must stand in relation ``op`` to
    ``other``: the same statistic of another case (``"before"``), or a number
    in the target's unit. ``lower``, ``upper`` and ``width`` are of the central
    ``level`` interval. A tie never satisfies a strict ``op``, so "the median
    rises" fails for a model that does not move.
    """

    stat: str
    case: str
    op: str
    other: str | float
    level: float = DEFAULT_BOUND_LEVEL

    def __post_init__(self) -> None:
        if self.stat not in BOUND_STATS:
            raise ValueError(f"a bound's stat is one of {BOUND_STATS}, got {self.stat!r}")
        if self.op not in BOUND_OPS:
            raise ValueError(f"a bound's op is one of {BOUND_OPS}, got {self.op!r}")
        if not isinstance(self.case, str) or not self.case:
            raise ValueError("a bound names the case it is about")
        if isinstance(self.other, str):
            if not self.other or self.other == self.case:
                raise ValueError("a bound compares a case with another case or a number")
        else:
            _finite(self.other, "a bound's number")
        level = _finite(self.level, "a bound's level")
        if not 0.0 < level < 1.0:
            raise ValueError(f"a bound's level must be in (0, 1), got {level!r}")

    def _term(self, case: str) -> str:
        tag = f"{self.stat}{round(self.level * 100)}" \
            if self.stat in ("lower", "upper", "width") else self.stat
        return f"{tag}({case})"

    def describe(self) -> str:
        """The bound in words a reject reason can carry, e.g. ``median(after) > median(before)``."""
        right = self._term(self.other) if isinstance(self.other, str) else f"{self.other:g}"
        return f"{self._term(self.case)} {self.op} {right}"


def statistic(samples: Sequence[float], stat: str, level: float = DEFAULT_BOUND_LEVEL) -> float:
    """One summary of a sampled forecast, as a :class:`Bound` reads it. Pure."""
    xs = _samples(samples)
    lv = _finite(level, "level")
    if not 0.0 < lv < 1.0:
        raise ValueError(f"level must be in (0, 1), got {lv!r}")
    tail = (1.0 - lv) / 2.0
    if stat == "median":
        return quantile(xs, 0.5)
    if stat == "mean":
        scale = max(abs(x) for x in xs)
        return 0.0 if scale == 0.0 else statistics.fmean(x / scale for x in xs) * scale
    if stat == "lower":
        return quantile(xs, tail)
    if stat == "upper":
        return quantile(xs, 1.0 - tail)
    if stat == "width":
        return quantile(xs, 1.0 - tail) - quantile(xs, tail)
    raise ValueError(f"unknown statistic {stat!r}")


def bound_holds(cases: Mapping[str, Sequence[float]], bound: Bound) -> bool:
    """Whether *bound* holds for the scenario's samples per case. Pure.

    A case the bound names and the scenario did not produce is refused with
    ``ValueError``: that is the contract's mistake, never the candidate's.
    """
    for name in (bound.case, bound.other):
        if isinstance(name, str) and name not in cases:
            raise ValueError(f"the scenario has no case {name!r}")
    left = statistic(cases[bound.case], bound.stat, bound.level)
    right = (statistic(cases[bound.other], bound.stat, bound.level)
             if isinstance(bound.other, str) else float(bound.other))
    if not (math.isfinite(left) and math.isfinite(right)):
        return False
    return {"<": left < right, "<=": left <= right,
            ">": left > right, ">=": left >= right}[bound.op]


def first_broken(cases: Mapping[str, Sequence[float]],
                 bounds: Sequence[Bound]) -> Bound | None:
    """The first of *bounds* that does not hold, or None when all hold. Pure."""
    for bound in bounds:
        if not bound_holds(cases, bound):
            return bound
    return None
