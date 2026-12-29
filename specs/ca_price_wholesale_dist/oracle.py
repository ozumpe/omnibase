"""Contract-local laws and the baseline for ``ca_price_wholesale_dist`` (OMNI-316).

The probabilistic sibling of ``ca_price_wholesale`` (Phase C, docs/OMNITRACK_VISION.md
§3 E2): the same question and held-out weeks, answered with 32 seeded samples
and scored by CRPS. **Runs in the harness**, beside the backtest replay and
the invariant gate, so this is standard library only and imports nothing
from ``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

- ``persistence_samples``, the skill baseline: the latest California price
  plus up to ``WINDOW`` trailing weekly changes already in ``state["readings"]``,
  so a forecast must carry real signal to beat it and the baseline adapts
  across fixture rotations without touching ``specs/ca_price_wholesale_dist/``.
- ``shock_context``, for shock weighting (OMNI-320): the latest price, and
  whether a known input moved enough to explain a shock.
- ``plausible_prices``, the distributional invariant: every sample is a price
  in California's plausible range.
- ``supply_shock``, the scenario bound's scenario: the same market before and
  after a jump in the LA spot price.

Scenarios and invariants only refute (D4).
"""

import datetime
import math
import random
from decimal import Decimal
from typing import Any

CALIFORNIA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
PADD5_STOCKS = "PET.WGTSTP51.W"
# California's plausible range as the EIA sensor declares it ($/gal).
LOW, HIGH = 0.5, 15.0
# Compare published decimal prices exactly at the strict cutoffs. The
# wholesale fixture has no event trace; OMNI-227 outage flags are training-only.
SPOT_JUMP = Decimal("0.15")
US_MOVE = Decimal("0.08")
STOCKS_DROP = Decimal("0.03")
DAYS = 5
# Trailing weekly changes drawn from state["readings"] for persistence_samples
# (matching Question.lookback = 52 weeks, OMNI-375).
WINDOW = 52


def _day(record: dict[str, Any]) -> datetime.date:
    return datetime.datetime.fromisoformat(str(record["event_time"])).date()


def _known(record: dict[str, Any]) -> datetime.datetime | None:
    raw = record.get("known_at")
    return datetime.datetime.fromisoformat(str(raw)) if raw is not None else None


def _series(state: dict[str, Any], series: str) -> list[float]:
    """*series*' latest vintage per day in *state*, oldest first."""
    by_day: dict[datetime.date, tuple[datetime.datetime | None, float]] = {}
    for r in state["readings"]:
        if r.get("series") != series:
            continue
        raw = r.get("value")
        if isinstance(raw, bool) or not isinstance(raw, int | float):
            continue
        value = float(raw)
        if not math.isfinite(value):
            continue
        day = _day(r)
        known = _known(r)
        prev = by_day.get(day)
        if prev is None or prev[0] is None or (known is not None and known >= prev[0]):
            by_day[day] = (known, value)
    return [value for _, (_, value) in sorted(by_day.items())]


def _latest(state: dict[str, Any]) -> float:
    prices = _series(state, CALIFORNIA)
    if not prices:
        raise ValueError("no California price is known yet")
    return prices[-1]


def persistence_samples(state: dict[str, Any]) -> list[float]:
    """The baseline: the latest California price plus up to ``WINDOW`` trailing weekly changes.

    Derived from the latest-vintage California prices already in
    ``state["readings"]`` so the oracle stays pure, self-contained in the
    harness, and adapts across rotations (OMNI-375). Falls back to ``[latest]``
    when fewer than two prices are known.
    """
    prices = _series(state, CALIFORNIA)
    if not prices:
        raise ValueError("no California price is known yet")
    latest = prices[-1]
    changes = [b - a for a, b in zip(prices, prices[1:], strict=False)][-WINDOW:]
    return [latest + change for change in changes] if changes else [latest]


def _spot_jump(state: dict[str, Any]) -> bool:
    spot = _series(state, SPOT)
    if len(spot) < 2 * DAYS:
        return False
    recent = [Decimal(str(price)) for price in spot[-2 * DAYS:]]
    change = sum(recent[DAYS:], Decimal(0)) - sum(recent[:DAYS], Decimal(0))
    return abs(change) > DAYS * SPOT_JUMP


def _us_move(state: dict[str, Any]) -> bool:
    us = _series(state, US)
    return len(us) >= 2 and abs(Decimal(str(us[-1])) - Decimal(str(us[-2]))) > US_MOVE


def _stocks_drop(state: dict[str, Any]) -> bool:
    stocks = _series(state, PADD5_STOCKS)
    if len(stocks) < 2 or stocks[-2] <= 0:
        return False
    previous, current = (Decimal(str(value)) for value in stocks[-2:])
    return previous - current > previous * STOCKS_DROP


def shock_context(state: dict[str, Any]) -> dict[str, Any]:
    """The week's previous price and whether a known input moved with it (OMNI-320)."""
    return {"previous": _latest(state),
            "explained": _spot_jump(state) or _us_move(state) or _stocks_drop(state)}


def plausible_prices(args: tuple[Any, ...], samples: list[float]) -> bool:
    """Every sampled forecast is a finite price in California's plausible range."""
    del args
    return bool(samples) and all(
        isinstance(s, int | float) and not isinstance(s, bool)
        and math.isfinite(float(s)) and LOW <= float(s) <= HIGH
        for s in samples
    )


def _reading(series: str, day: datetime.date, value: float,
             unit: str = "Dollars per Gallon") -> dict[str, Any]:
    return {"source": "eia", "series": series, "value": round(value, 3),
            "unit": unit, "event_time": f"{day.isoformat()}T00:00:00-04:00",
            "known_at": f"{day.isoformat()}T23:00:00-04:00"}


def _market(retail: float, spot: float, jump: float) -> dict[str, Any]:
    """A year of steady prices to a Monday; *jump* is added to the last five spot prices."""
    monday = datetime.date(2022, 9, 26)
    weeks = [monday - datetime.timedelta(weeks=n) for n in range(53)]
    days = [monday - datetime.timedelta(days=n) for n in range(371)]
    recent = [day for day in days if day.weekday() < 5][:DAYS]
    readings = [_reading(CALIFORNIA, week, retail) for week in weeks]
    readings += [_reading(US, week, retail - 1.0) for week in weeks]
    readings += [_reading(PADD5_STOCKS, week, 30000.0, unit="Thousand Barrels")
                 for week in weeks]
    readings += [_reading(SPOT, day, spot + (jump if day in recent else 0.0))
                 for day in days if day.weekday() < 5]
    return {"as_of": "2022-09-29T17:00:00-04:00", "readings": readings, "absent": []}


def supply_shock(seed: int) -> dict[str, list[Any]]:
    """The same steady market before and after the LA spot price jumps (the scenario bound)."""
    rng = random.Random(seed)
    retail = rng.uniform(3.0, 6.0)
    spot = retail - rng.uniform(1.2, 2.2)
    jump = rng.uniform(0.30, 0.80)
    return {"before": [_market(retail, spot, 0.0)], "after": [_market(retail, spot, jump)]}
