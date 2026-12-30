"""Hand-written implementation of the ``wc_gasoline_stocks`` contract (Class 2, stochastic).

What the stub proposer returns for ``wc_gasoline_stocks`` (OMNI-360). It runs in
the sandbox like any candidate, and it is there so a human can see the
contract discriminate before it is used.

One sample of the West Coast's gasoline stocks four weeks ahead: the latest
stocks plus an expected change and a normal draw. The change is linear in how
far the stocks are from their mean of the year before, how they moved over the
last four weeks and the last one, and the season. Fitted by least squares on
2011 to 2019; the draw's spread is that fit's residual one. With less than a
year of stocks, or a gap in it, the expected change is zero.
"""

import datetime
import math
import random
from statistics import fmean
from typing import Any

STOCKS = "PET.WGTSTP51.W"
LOW, HIGH = 10_000.0, 60_000.0  # plausible stocks (thousand barrels)
YEAR = 52
WEEK = datetime.timedelta(weeks=1)
SPREAD = 1346.0
# Intercept, distance from the year's mean, change over four weeks and over one,
# sin/cos of the season, sin/cos of twice it.
COEFFICIENTS = (-24.1, -0.454, 0.0669, 0.175, -109.0, 986.0, -547.0, 784.0)


def _stocks(state: dict[str, Any]) -> dict[datetime.date, float]:
    held: dict[datetime.date, tuple[datetime.datetime, float]] = {}
    for r in state["readings"]:
        if r.get("series") != STOCKS:
            continue
        raw = r.get("value")
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
            continue
        day = datetime.datetime.fromisoformat(str(r["event_time"])).date()
        known = datetime.datetime.fromisoformat(str(r["known_at"]))
        if day not in held or known >= held[day][0]:
            held[day] = (known, float(raw))
    return {day: value for day, (_, value) in held.items()}


def _expected_change(stocks: dict[datetime.date, float], week: datetime.date) -> float:
    past = [stocks.get(week - n * WEEK) for n in range(1, YEAR + 1)]
    year = [value for value in past if value is not None]
    if len(year) < YEAR:
        return 0.0
    now = stocks[week]
    season = 2 * math.pi * week.timetuple().tm_yday / 365.25
    features = (1.0, now - fmean(year), now - year[3], now - year[0],
                math.sin(season), math.cos(season), math.sin(2 * season), math.cos(2 * season))
    return sum(c * x for c, x in zip(COEFFICIENTS, features, strict=True))


def forecast(state: dict[str, Any], seed: int = 0) -> float:
    """One sample of the stocks four weeks after the latest week known, drawn with *seed*.

    Raises ValueError with no West Coast stocks in *state*.
    """
    stocks = _stocks(state)
    if not stocks:
        raise ValueError("no West Coast stocks are known yet")
    week = max(stocks)
    middle = stocks[week] + _expected_change(stocks, week)
    return max(LOW, min(HIGH, middle + SPREAD * random.Random(seed).gauss(0.0, 1.0)))
