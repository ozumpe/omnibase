"""Hand-written implementation of the ``ca_price_wholesale_dist`` contract (Class 2, stochastic).

What the stub proposer returns for ``ca_price_wholesale_dist`` (OMNI-316). It
runs in the sandbox like any candidate, and it is there so a human can see the
contract discriminate before it is used: this model should pass, a copy of
the baseline should fail on skill, and a narrow copy on calibration.

One sample of next week's California retail price: the point forecast of the
``ca_price_wholesale`` stub (retail follows the LA spot price with a lag, a
margin far from its usual level tends back, and the season), plus a draw from
a Student-t with three degrees of freedom. Its scale is set so the mean
absolute draw is that model's mean absolute error ($0.051 on 2020-2026, a
statistic, not data); heavy tails, because weekly gas prices jump. Without
enough spot prices the point forecast is persistence and the spread is the
same.
"""

import datetime
import math
import random
from statistics import fmean
from typing import Any

CALIFORNIA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
DAYS = 5            # spot prices in one window
YEAR = 52           # weeks of margin history the usual margin is taken over
ENOUGH = 40         # weeks of it needed before the margin is trusted
# A Student-t with 3 degrees of freedom has mean absolute value 2*sqrt(3)/pi.
SCALE = 0.051 / (2 * math.sqrt(3) / math.pi)
# Intercept, spot change, margin anomaly, sin/cos of the season, sin/cos of twice it.
COEFFICIENTS = (0.00777, 0.11837, -0.17073, 0.01399, 0.00172, 0.01171, -0.00725)


def _day(record: dict[str, Any]) -> datetime.date:
    return datetime.datetime.fromisoformat(str(record["event_time"])).date()


def _series(state: dict[str, Any], series: str) -> list[tuple[datetime.date, float]]:
    return sorted((_day(r), float(r["value"])) for r in state["readings"]
                  if r["series"] == series)


def _window(spot: list[tuple[datetime.date, float]], until: datetime.date,
            skip: int = 0) -> float | None:
    """The mean of *DAYS* spot prices on or before *until*, *skip* windows back."""
    held = [value for day, value in spot if day <= until]
    end = len(held) - skip * DAYS
    window = held[max(0, end - DAYS):end]
    return fmean(window) if len(window) == DAYS else None


def _point(state: dict[str, Any]) -> float:
    """The ``ca_price_wholesale`` stub's forecast. Raises ValueError with no California price."""
    retail = _series(state, CALIFORNIA)
    if not retail:
        raise ValueError("no California price is known yet")
    week, price = retail[-1]
    spot = _series(state, SPOT)
    now, before = _window(spot, week), _window(spot, week, skip=1)
    margins = []
    for past_week, past_price in retail[-1 - YEAR:-1]:
        level = _window(spot, past_week)
        if level is not None:
            margins.append(past_price - level)
    if now is None or before is None or len(margins) < ENOUGH:
        return price
    season = week.timetuple().tm_yday / 365.25 * 2 * math.pi
    features = (1.0, now - before, (price - now) - fmean(margins),
                math.sin(season), math.cos(season), math.sin(2 * season), math.cos(2 * season))
    return price + sum(c * x for c, x in zip(COEFFICIENTS, features, strict=True))


def _student_t(rng: random.Random, df: int = 3) -> float:
    return rng.gauss(0.0, 1.0) / math.sqrt(sum(rng.gauss(0.0, 1.0) ** 2 for _ in range(df)) / df)


def predict_next_week(state: dict[str, Any], seed: int = 0) -> float:
    """One sample of next week's California price, drawn with *seed*.

    Raises ValueError with no California price in *state*.
    """
    return _point(state) + SCALE * _student_t(random.Random(seed))
