"""The ``wc_price_ex_ca`` contract (OMNI-364): the pump price outside California.

Its held-out weeks and training split reach ``specs/`` only by a human's
promotion, so these tests draw their own from a made-up market and run the
whole gauntlet on them: the stub passes, "no change" and a narrow copy do not.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import pathlib
import random
from typing import Any

import pytest

from sis import contract, error_series, gauntlet, policy, viewer
from sis.adapters_real import EIA_RULES, EIA_SERIES, eia_published
from sis.backtest import FIXTURE_SCHEMA, TRAINING_SCHEMA
from sis.contract import Determinism, FeatureContract, wc_price_ex_ca
from sis.modelled_actors import CA_PRICE, MODELLED_ACTORS, of_contract
from sis.paths import PROJECT_ROOT
from specs import invariants

OUTSIDE = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"
CA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
STOCKS = "PET.WGTSTP51.W"
STUB = PROJECT_ROOT / "runtime" / "candidates" / "wc_price_ex_ca.py"
ORACLE = PROJECT_ROOT / "specs" / "wc_price_ex_ca" / "oracle.py"
WEEK = datetime.timedelta(weeks=1)
FIRST = datetime.date(2020, 1, 6)
EPISODES = 120


def _load(path: pathlib.Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reading(series: str, day: datetime.date, value: float,
             unit: str = "Dollars per Gallon") -> dict[str, Any]:
    return {"source": "eia", "series": series, "unit": unit, "value": value,
            "event_time": f"{day.isoformat()}T00:00:00-05:00",
            "known_at": f"{(day + datetime.timedelta(days=1)).isoformat()}T23:59:59-05:00"}


def _state(week: datetime.date, rng: random.Random, weeks: int = 53) -> dict[str, Any]:
    """*weeks* of prices to *week*: the US moves, and the price outside California follows."""
    us, outside, step, readings = 2.80, 3.20, 0.0, []
    for n in range(weeks - 1, -1, -1):
        move = rng.gauss(0.0, 0.05)
        step = 0.55 * step + 0.25 * move + rng.gauss(0.0, 0.01)
        us, outside, day = us + move, outside + step, week - n * WEEK
        readings += [_reading(US, day, round(us, 3)), _reading(OUTSIDE, day, round(outside, 3))]
    return {"as_of": readings[-1]["known_at"], "readings": readings, "absent": []}


def _write_training(home: pathlib.Path) -> None:
    state = _state(FIRST - 2 * WEEK, random.Random(1))
    (home / "training.json").write_text(json.dumps({
        "schema": TRAINING_SCHEMA, "target": OUTSIDE, "first": "2018-12-24",
        "held_out_from": FIRST.isoformat(), "question_at": "2019-12-31T23:59:59-05:00",
        "calendar": {"checked_by": "test", "checked_on": "2026-12-30"}, "state": state}))


@pytest.fixture(scope="module")
def judged(tmp_path_factory: pytest.TempPathFactory) -> FeatureContract:
    """The contract over made-up weeks whose price moves as the stub expects, plus chance."""
    stub = _load(STUB, "price_stub")
    rng = random.Random(364)
    home = tmp_path_factory.mktemp("price")
    (home / "backtests").mkdir()
    for n in range(EPISODES):
        week = FIRST + n * WEEK
        state = _state(week - WEEK, rng)
        prices = stub._series(state, OUTSIDE)
        latest = max(prices)
        spread = stub.MISS * stub._usual_move(prices) / stub.MEAN_DRAW
        answer = (prices[latest] + stub._expected_change(state, latest)
                  + spread * stub._student_t(rng))
        for kind, body in (("fixture", {"event_time": state["as_of"], "args": [state]}),
                           ("expect", {"value": round(answer, 3)})):
            (home / "backtests" / f"{week.isoformat()}_{kind}.json").write_text(
                json.dumps({"schema": FIXTURE_SCHEMA, **body}))
    _write_training(home)
    return wc_price_ex_ca(str(home))


def test_the_stub_passes_every_gate(judged: FeatureContract) -> None:
    result = gauntlet.validate(STUB.read_text(encoding="utf-8"), contract=judged)
    assert result.passed, result.reason


@pytest.mark.parametrize(("swap", "why"), [
    # "No change", with a spread as wide as its misses in this made-up market,
    # so that calibration does not stop it before the skill check.
    ({"0.551": "0.0", "0.0094": "0.0", "0.251": "0.0", "MISS = 0.65": "MISS = 1.7"},
     "did not beat the baseline"),
    ({"MISS = 0.65": "MISS = 0.15"}, "over-confident"),
])
def test_a_model_without_skill_or_honest_spread_fails(judged: FeatureContract,
                                                      swap: dict[str, str], why: str) -> None:
    source = STUB.read_text(encoding="utf-8")
    for old, new in swap.items():
        assert old in source
        source = source.replace(old, new)
    result = gauntlet.validate(source, contract=judged)
    assert not result.passed and why in result.reason


# --- the declaration ------------------------------------------------------------


def test_it_forecasts_one_week_ahead_with_its_own_budget(judged: FeatureContract) -> None:
    assert judged.horizon_weeks == 1 and judged.holdout_budget == 25
    assert judged.determinism is Determinism.STOCHASTIC
    assert judged.shocks is not None and judged.shocks.weight == 3.0
    assert judged.training is not None and judged.training.target == OUTSIDE
    assert error_series.resolve(judged, merged="", root=PROJECT_ROOT).origin == "stub"


def test_it_is_registered_only_with_promoted_weeks() -> None:
    promoted = (PROJECT_ROOT / contract.WC_PRICE_EX_CA_DIR / "backtests").exists()
    assert ("wc_price_ex_ca" in {c.name for c in contract.FEATURE_CONTRACTS}) is promoted
    assert "wc_price_ex_ca" not in contract.UNAVAILABLE


def test_held_out_weeks_without_the_training_split_say_what_is_missing(
        judged: FeatureContract, monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path) -> None:
    # A shock threshold is fitted on the split, so both have to be promoted.
    (tmp_path / "backtests").mkdir()
    for n in range(30):
        name = (FIRST + n * WEEK).isoformat()
        for kind, body in (("fixture", {"args": [{"readings": []}]}), ("expect", {"value": 3.0})):
            (tmp_path / "backtests" / f"{name}_{kind}.json").write_text(
                json.dumps({"schema": FIXTURE_SCHEMA, **body}))
    monkeypatch.setattr(contract, "WC_PRICE_EX_CA_DIR", str(tmp_path))
    monkeypatch.setattr(contract, "wc_price_ex_ca", lambda: wc_price_ex_ca(str(tmp_path)))
    held, problem = contract._promoted_price_ex_ca()
    assert held is None and problem is not None and "training split" in problem


def test_its_actor_has_its_own_target_and_budget() -> None:
    actor = of_contract("wc_price_ex_ca")
    assert MODELLED_ACTORS[0] == CA_PRICE and actor in MODELLED_ACTORS
    assert actor.target == OUTSIDE and actor.mae_budget == pytest.approx(0.07)
    assert actor.unit == EIA_RULES.series[OUTSIDE].unit


def test_its_files_are_classified() -> None:
    assert policy.classify("runtime/wc_price_ex_ca.py") is policy.ChangeTier.SOFT
    assert policy.classify("specs/wc_price_ex_ca/oracle.py") is policy.ChangeTier.FORBIDDEN


def test_the_viewer_does_not_draw_it(monkeypatch: pytest.MonkeyPatch,
                                     judged: FeatureContract) -> None:
    monkeypatch.setattr(error_series, "forecasters", lambda: (judged,))
    with pytest.raises(ValueError, match="California"):
        viewer.forecaster("wc_price_ex_ca")


# --- the sensor and the fixtures ----------------------------------------------------


def test_the_series_is_public_and_out_with_californias_price() -> None:
    assert EIA_SERIES[OUTSIDE].redistributable
    monday = datetime.datetime(2026, 12, 21, tzinfo=datetime.UTC)
    assert eia_published(OUTSIDE, monday) == eia_published(CA, monday)


def test_only_its_own_fixture_shows_the_series(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    script = importlib.import_module("build_fixture")
    showing = {name for name, fixture in script.FIXTURES.items()
               if fixture.inputs is None or OUTSIDE in fixture.inputs}
    assert showing == {"wc_price_ex_ca"}
    fixture = script.FIXTURES["wc_price_ex_ca"]
    assert fixture.inputs <= script.EIA_PUBLIC_SERIES and not fixture.private
    assert fixture.horizon == WEEK and fixture.readme == "FIXTURE.md"


def test_a_scenario_shows_the_price_wherever_it_shows_californias() -> None:
    (state,) = invariants.fuel_scenario_outside_california_states().example()

    def weeks(series: str) -> list[str]:
        return [r["event_time"] for r in state["readings"] if r["series"] == series]

    assert weeks(OUTSIDE) and weeks(OUTSIDE) == weeks(CA)


# --- the oracle --------------------------------------------------------------------


def test_the_baseline_adds_the_weekly_changes_of_the_year_shown() -> None:
    oracle = _load(ORACLE, "price_oracle")
    days = [FIRST + n * WEEK for n in range(4)]
    state = {"readings": [_reading(OUTSIDE, day, price)
                          for day, price in zip(days, (3.0, 3.1, 3.05, 3.25), strict=True)]}
    assert oracle.persistence_samples(state) == pytest.approx([3.35, 3.20, 3.45])
    # A gap is no weekly change, and one week alone is "no change".
    del state["readings"][1]
    assert oracle.persistence_samples(state) == pytest.approx([3.45])
    assert oracle.persistence_samples({"readings": state["readings"][-1:]}) == [3.25]
    with pytest.raises(ValueError, match="no price outside California"):
        oracle.persistence_samples({"readings": []})


@pytest.mark.parametrize(("series", "before", "after", "explained"), [
    (US, 3.00, 3.08, False), (US, 3.00, 3.081, True), (US, 3.00, 2.90, True),
    (CA, 4.00, 4.11, False), (CA, 4.00, 4.12, True),
    (STOCKS, 30_000.0, 29_100.0, False), (STOCKS, 30_000.0, 29_000.0, True),
    (STOCKS, 30_000.0, 32_000.0, False),
])
def test_a_known_input_explains_a_shock_only_past_its_cutoff(
        series: str, before: float, after: float, explained: bool) -> None:
    oracle = _load(ORACLE, "price_oracle")
    state = {"readings": [_reading(OUTSIDE, FIRST, 3.2), _reading(series, FIRST - WEEK, before),
                          _reading(series, FIRST, after)]}
    assert oracle.shock_context(state) == {"previous": 3.2, "explained": explained}
