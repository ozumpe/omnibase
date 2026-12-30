"""Contract-local laws and the baseline for ``wc_price_ex_ca`` (OMNI-364).

Next week's retail gasoline price on the West Coast outside California,
answered with 32 seeded samples and scored by CRPS. **Runs in the harness**,
beside the backtest replay and the invariant gate, so this is standard
library only and imports nothing from ``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

- ``persistence_samples``, the skill baseline: the latest price plus every
  weekly change of the year ``state["readings"]`` shows, so noise added to
  "no change" does not beat it.
- ``shock_context``, for shock weighting (OMNI-320): the latest price, and
  whether a known input moved enough to explain a shock.
- ``plausible_prices``, the invariant: every sample is a price the sensor
  would accept. It only refutes (D4).
"""

import datetime
import math
from decimal import Decimal
from typing import Any

OUTSIDE = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"
CALIFORNIA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
STOCKS = "PET.WGTSTP51.W"
# The plausible range as the EIA sensor declares it ($/gal).
LOW, HIGH = 0.5, 15.0
# A week's move of an input beyond these explains a shock: the 90th percentile
# of 2011 to 2019 for the two prices, and ca_price_wholesale_dist's own cutoff
# for the stocks. Compared as decimals, exactly at the cutoff.
CALIFORNIA_MOVE = Decimal("0.11")
US_MOVE = Decimal("0.08")
STOCKS_DROP = Decimal("0.03")
WEEK = datetime.timedelta(weeks=1)


def _series(state: dict[str, Any], series: str) -> dict[datetime.date, float]:
    """*series*' latest vintage of each week in *state*."""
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


def _latest(state: dict[str, Any]) -> float:
    prices = _series(state, OUTSIDE)
    if not prices:
        raise ValueError("no price outside California is known yet")
    return prices[max(prices)]


def persistence_samples(state: dict[str, Any]) -> list[float]:
    """The baseline: the latest price plus each weekly change shown before it.

    The latest price alone when no two weeks shown follow each other.
    """
    latest = _latest(state)
    prices = _series(state, OUTSIDE)
    changes = [prices[day] - prices[day - WEEK] for day in sorted(prices) if day - WEEK in prices]
    return [latest + change for change in changes] or [latest]


def _last_move(state: dict[str, Any], series: str) -> tuple[Decimal, Decimal]:
    """*series*' value the week before its latest, and the move since; zeros without one."""
    values = _series(state, series)
    if not values or max(values) - WEEK not in values:
        return Decimal(0), Decimal(0)
    before, now = (Decimal(str(values[day])) for day in (max(values) - WEEK, max(values)))
    return before, now - before


def shock_context(state: dict[str, Any]) -> dict[str, Any]:
    """The week's previous price and whether a known input moved with it (OMNI-320)."""
    stocks, change = _last_move(state, STOCKS)
    return {"previous": _latest(state),
            "explained": (abs(_last_move(state, CALIFORNIA)[1]) > CALIFORNIA_MOVE
                          or abs(_last_move(state, US)[1]) > US_MOVE
                          or -change > stocks * STOCKS_DROP)}


def plausible_prices(args: tuple[Any, ...], samples: list[float]) -> bool:
    """Every sampled forecast is a finite price in the plausible range."""
    del args
    return bool(samples) and all(
        isinstance(s, int | float) and not isinstance(s, bool)
        and math.isfinite(s) and LOW <= s <= HIGH for s in samples)
