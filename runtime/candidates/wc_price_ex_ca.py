"""Hand-written implementation of the ``wc_price_ex_ca`` contract (Class 2, stochastic).

What the stub proposer returns for ``wc_price_ex_ca`` (OMNI-364). It runs in
the sandbox like any candidate, and it is there so a human can see the
contract discriminate before it is used.

One sample of next Monday's price on the West Coast outside California: the
latest price plus an expected change and a Student-t draw with three degrees
of freedom. Pump prices follow through slowly, so the change is linear in the
last week's change of this price, California's and the United States', fitted
by least squares on 2011 to 2019. The draw's size follows the mean weekly move
of the year shown, so it is wider in a restless year. Without last week's
prices the expected change is zero.
"""

import datetime
import math
import random
from statistics import fmean
from typing import Any

OUTSIDE = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"
CALIFORNIA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
LOW, HIGH = 0.5, 15.0  # plausible prices ($/gal)
WEEK = datetime.timedelta(weeks=1)
# How much of last week's change of each price is still to come.
COEFFICIENTS = {OUTSIDE: 0.551, CALIFORNIA: 0.0094, US: 0.251}
# The mean miss as a part of the year's mean weekly move. The fit gives 0.57 on
# 2011 to 2015; on 2016 to 2019 that was a little too narrow, so it is wider here.
MISS = 0.65
CALMEST = 0.01         # the least mean weekly move assumed ($/gal)
# A Student-t with 3 degrees of freedom has mean absolute value 2*sqrt(3)/pi.
MEAN_DRAW = 2 * math.sqrt(3) / math.pi


def _series(state: dict[str, Any], series: str) -> dict[datetime.date, float]:
    held: dict[datetime.date, tuple[datetime.datetime, float]] = {}
    for r in state["readings"]:
        if r.get("series") != series:
            continue
        raw = r.get("value")
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
            continue
        day = datetime.datetime.fromisoformat(str(r["event_time"])).date()
        known = datetime.datetime.fromisoformat(str(r["known_at"]))
        if day not in held or known >= held[day][0]:
            held[day] = (known, float(raw))
    return {day: value for day, (_, value) in held.items()}


def _expected_change(state: dict[str, Any], week: datetime.date) -> float:
    change = 0.0
    for series, part in COEFFICIENTS.items():
        prices = _series(state, series)
        if week in prices and week - WEEK in prices:
            change += part * (prices[week] - prices[week - WEEK])
    return change


def _usual_move(prices: dict[datetime.date, float]) -> float:
    moves = [abs(prices[day] - prices[day - WEEK]) for day in prices if day - WEEK in prices]
    return max(CALMEST, fmean(moves)) if moves else 5 * CALMEST


def _student_t(rng: random.Random, df: int = 3) -> float:
    return rng.gauss(0.0, 1.0) / math.sqrt(sum(rng.gauss(0.0, 1.0) ** 2 for _ in range(df)) / df)


def predict_next_week(state: dict[str, Any], seed: int = 0) -> float:
    """One sample of next week's price outside California, drawn with *seed*.

    Raises ValueError with no such price in *state*.
    """
    prices = _series(state, OUTSIDE)
    if not prices:
        raise ValueError("no price outside California is known yet")
    week = max(prices)
    scale = MISS * _usual_move(prices) / MEAN_DRAW
    sample = (prices[week] + _expected_change(state, week)
              + scale * _student_t(random.Random(seed)))
    return max(LOW, min(HIGH, sample))
