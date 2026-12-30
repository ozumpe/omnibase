"""Acceptance tests for the ``wc_price_ex_ca`` feature contract (OMNI-364).

**Runs in the harness**: ``import target`` resolves to a stand-in that calls
the candidate in its sandbox worker. Standard library only, nothing from
``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

The spec: *one sample of next Monday's average price of regular gasoline on
the West Coast outside California, in dollars per gallon, drawn with the seed
it is given.* The state holds what was known when the latest Monday's price
was published: that price (``PET.EMM_EPMR_PTE_R5XCA_DPG.W``), California's
(``PET.EMM_EPMRR_PTE_SCA_DPG.W``) and the United States'
(``PET.EMM_EPMRR_PTE_NUS_DPG.W``), West Coast gasoline stocks
(``PET.WGTSTP51.W``, thousand barrels) and refinery utilisation in percent
(``PET.W_NA_YUP_R50_PER.W``), a year back. Whether the distribution is
calibrated and skilful is the backtest gate's question on held-out weeks;
these say what any sample must look like.
"""

import datetime
import math
import statistics

import pytest
from target import predict_next_week

OUTSIDE = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"
CA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
STOCKS = "PET.WGTSTP51.W"
UTILISATION = "PET.W_NA_YUP_R50_PER.W"
MONDAY = datetime.date(2018, 9, 24)
SEEDS = range(32)


def _reading(series: str, day: datetime.date, value: float,
             unit: str = "Dollars per Gallon", days: int = 1) -> dict:
    known = day + datetime.timedelta(days=days)
    return {"source": "eia", "series": series, "value": value, "unit": unit,
            "event_time": f"{day.isoformat()}T00:00:00-04:00",
            "known_at": f"{known.isoformat()}T23:59:59-04:00"}


def _state(*, price: float = 3.20, latest: float | None = None, others: bool = True,
           weeks: int = 53) -> dict:
    """A year of steady prices at *price*, the last week at *latest*."""
    mondays = [MONDAY - datetime.timedelta(weeks=n) for n in range(weeks)]
    readings = [_reading(OUTSIDE, day, latest if latest is not None and day == MONDAY else price)
                for day in mondays]
    if others:
        readings += [_reading(CA, day, price + 0.40) for day in mondays]
        readings += [_reading(US, day, price - 0.30) for day in mondays]
        fridays = [day - datetime.timedelta(days=10) for day in mondays]
        readings += [_reading(STOCKS, day, 30_000.0, "Thousand Barrels", 5) for day in fridays]
        readings += [_reading(UTILISATION, day, 88.0, "Percent", 5) for day in fridays]
    return {"as_of": "2018-09-25T23:59:59-04:00", "readings": readings, "absent": []}


def _sample(state: dict, seed: int) -> float:
    value = predict_next_week(state, seed=seed)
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


def test_a_steady_market_is_forecast_near_its_price() -> None:
    assert abs(_median(_state()) - 3.20) < 0.30


def test_the_forecast_follows_the_level_of_the_price() -> None:
    assert _median(_state(price=4.50)) > _median(_state(price=2.50))


def test_order_in_the_list_decides_nothing() -> None:
    state = _state(latest=3.35)
    shuffled = dict(state, readings=list(reversed(state["readings"])))
    assert _sample(shuffled, 3) == pytest.approx(_sample(state, 3))


def test_the_latest_vintage_of_a_week_counts() -> None:
    state = _state()
    older = _reading(OUTSIDE, MONDAY, 5.00, days=0)
    with_older = dict(state, readings=[*state["readings"], older])
    assert _sample(with_older, 3) == pytest.approx(_sample(state, 3))


def test_the_price_alone_is_enough_for_a_forecast() -> None:
    assert abs(_median(_state(others=False)) - 3.20) < 0.30


def test_a_short_history_is_still_answered() -> None:
    assert abs(_median(_state(weeks=3)) - 3.20) < 0.50


def test_no_price_at_all_is_refused() -> None:
    state = _state()
    state["readings"] = [r for r in state["readings"] if r["series"] != OUTSIDE]
    with pytest.raises(ValueError):
        predict_next_week(state, seed=0)
