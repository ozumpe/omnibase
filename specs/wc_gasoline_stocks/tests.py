"""Acceptance tests for the ``wc_gasoline_stocks`` feature contract (OMNI-360).

**Runs in the harness**: ``import target`` resolves to a stand-in that calls
the candidate in its sandbox worker. Standard library only, nothing from
``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

The spec: *one sample of the West Coast's total gasoline stocks four weeks
after the latest week known, in thousand barrels, drawn with the seed it is
given.* The state holds what was known when that latest week was published:
weekly stocks (``PET.WGTSTP51.W``), refinery utilisation in percent
(``PET.W_NA_YUP_R50_PER.W``) and California's retail price, a year back.
Whether the distribution is calibrated and skilful is the backtest gate's
question on held-out weeks; these say what any sample must look like.
"""

import datetime
import math
import statistics

import pytest
from target import forecast

STOCKS = "PET.WGTSTP51.W"
UTILISATION = "PET.W_NA_YUP_R50_PER.W"
CA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
FRIDAY = datetime.date(2018, 9, 28)
SEEDS = range(32)


def _reading(series: str, day: datetime.date, value: float, unit: str) -> dict:
    known = day + datetime.timedelta(days=5)
    return {"source": "eia", "series": series, "value": value, "unit": unit,
            "event_time": f"{day.isoformat()}T00:00:00-04:00",
            "known_at": f"{known.isoformat()}T23:59:59-04:00"}


def _state(*, level: float = 30_000.0, latest: float | None = None,
           others: bool = True, weeks: int = 53) -> dict:
    """A year of steady stocks at *level*, the last week at *latest*."""
    days = [FRIDAY - datetime.timedelta(weeks=n) for n in range(weeks)]
    readings = [_reading(STOCKS, day, latest if latest is not None and day == FRIDAY else level,
                         "Thousand Barrels") for day in days]
    if others:
        readings += [_reading(UTILISATION, day, 88.0, "Percent") for day in days]
        readings += [_reading(CA, day - datetime.timedelta(days=4), 3.60, "Dollars per Gallon")
                     for day in days]
    return {"as_of": "2018-10-03T23:59:59-04:00", "readings": readings, "absent": []}


def _sample(state: dict, seed: int) -> float:
    value = forecast(state, seed=seed)
    assert isinstance(value, int | float) and not isinstance(value, bool)
    assert math.isfinite(value)
    return float(value)


def _median(state: dict) -> float:
    return statistics.median(_sample(state, seed) for seed in SEEDS)


def test_the_same_seed_gives_the_same_sample() -> None:
    state = _state()
    assert _sample(state, 7) == _sample(state, 7)


def test_samples_vary_with_the_seed() -> None:
    assert len({_sample(_state(), seed) for seed in SEEDS}) > 1


def test_a_steady_year_is_forecast_near_its_level() -> None:
    assert abs(_median(_state()) - 30_000.0) < 4_000.0


def test_the_forecast_follows_the_level_of_the_stocks() -> None:
    assert _median(_state(level=34_000.0)) > _median(_state(level=26_000.0))


def test_order_in_the_list_decides_nothing() -> None:
    state = _state(latest=31_500.0)
    shuffled = dict(state, readings=list(reversed(state["readings"])))
    assert _sample(shuffled, 3) == pytest.approx(_sample(state, 3))


def test_the_latest_vintage_of_a_week_counts() -> None:
    state = _state()
    older = dict(_reading(STOCKS, FRIDAY, 45_000.0, "Thousand Barrels"),
                 known_at=f"{FRIDAY.isoformat()}T12:00:00-04:00")
    with_older = dict(state, readings=[*state["readings"], older])
    assert _sample(with_older, 3) == pytest.approx(_sample(state, 3))


def test_the_stocks_alone_are_enough_for_a_forecast() -> None:
    assert abs(_median(_state(others=False)) - 30_000.0) < 4_000.0


def test_a_short_history_is_still_answered() -> None:
    assert abs(_median(_state(weeks=3)) - 30_000.0) < 6_000.0


def test_no_stocks_at_all_is_refused() -> None:
    state = _state()
    state["readings"] = [r for r in state["readings"] if r["series"] != STOCKS]
    with pytest.raises(ValueError):
        forecast(state, seed=0)
