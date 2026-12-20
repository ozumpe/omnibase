"""Acceptance tests for the ``ca_price_wholesale_dist`` feature contract (OMNI-316).

**Runs in the harness**: ``import target`` resolves to a stand-in that calls
the candidate in its sandbox worker. Standard library only, nothing from
``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

The spec: *one sample of next week's California retail price, from what was
known on Thursday at 17:00 ET, drawn with the seed it is given.* The state is
shaped as for ``ca_price_wholesale``. Whether the distribution is calibrated
and skilful is the backtest gate's question on held-out weeks; these say what
any sample must look like.
"""

import datetime
import math
import statistics

import pytest
from target import predict_next_week

CA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
STOCKS = "PET.WGTSTP51.W"
MONDAY = datetime.date(2022, 9, 26)
SEEDS = range(32)


def _reading(series: str, day: datetime.date, value: float,
             unit: str = "Dollars per Gallon") -> dict:
    return {"source": "eia", "series": series, "value": value, "unit": unit,
            "event_time": f"{day.isoformat()}T00:00:00-04:00",
            "known_at": f"{day.isoformat()}T23:00:00-04:00"}


def _state(*, retail: float = 4.50, spot: float = 2.70, jump: float = 0.0,
           with_spot: bool = True) -> dict:
    """A year of steady prices; *jump* is added to the last five spot prices."""
    weeks = [MONDAY - datetime.timedelta(weeks=n) for n in range(53)]
    days = [MONDAY - datetime.timedelta(days=n) for n in range(371)]
    readings = [_reading(CA, week, retail) for week in weeks]
    readings += [_reading(US, week, retail - 1.0) for week in weeks]
    readings += [_reading(STOCKS, week, 30000.0, unit="Thousand Barrels") for week in weeks]
    if with_spot:
        recent = [day for day in days if day.weekday() < 5][:5]
        readings += [_reading(SPOT, day, spot + (jump if day in recent else 0.0))
                     for day in days if day.weekday() < 5]
    return {"as_of": "2022-09-29T17:00:00-04:00", "readings": readings, "absent": []}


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
    assert abs(_median(_state()) - 4.50) < 0.50


def test_a_rise_in_the_spot_price_does_not_lower_the_median() -> None:
    assert _median(_state(jump=0.50)) >= _median(_state())


def test_a_fall_in_the_spot_price_does_not_raise_the_median() -> None:
    assert _median(_state(jump=-0.50)) <= _median(_state())


def test_order_in_the_list_decides_nothing() -> None:
    state = _state(jump=0.30)
    shuffled = dict(state, readings=list(reversed(state["readings"])))
    assert _sample(shuffled, 3) == pytest.approx(_sample(state, 3))


def test_without_a_spot_price_there_is_still_a_forecast() -> None:
    assert abs(_median(_state(with_spot=False)) - 4.50) < 0.50


def test_no_california_price_at_all_is_refused() -> None:
    state = _state()
    state["readings"] = [r for r in state["readings"] if r["series"] != CA]
    with pytest.raises(ValueError):
        predict_next_week(state, seed=0)
