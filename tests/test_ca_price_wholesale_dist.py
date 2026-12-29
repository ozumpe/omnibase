"""The ``ca_price_wholesale_dist`` contract (OMNI-316): Phase C's first stochastic contract.

``ca_price_wholesale``'s question and held-out weeks, answered with 32 seeded
samples and scored by CRPS against persistence plus the training split's
weekly changes, calibrated within three standard errors, with explained shock
weeks weighing 3 (Olaf's design, 2026-12-19). Its real fixture is private, so
these tests build a small private fixture of their own and run the whole
gauntlet on it: the stub passes, a copy of the baseline fails on skill, and a
narrow copy of the stub fails on calibration.
"""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import math
import pathlib
import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet, policy
from sis.backtest import FIXTURE_SCHEMA, PRIVATE_INDEX, target_changes
from sis.contract import (
    CA_PRICE_WHOLESALE,
    CA_PRICE_WHOLESALE_DIST,
    CA_PRICE_WHOLESALE_INDEX,
    CA_PRICE_WHOLESALE_TRAINING,
    FEATURE_CONTRACTS,
    Determinism,
    ca_price_wholesale_dist,
)
from sis.paths import PROJECT_ROOT
from sis.scoring import shock_threshold

CA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"
SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
STOCKS = "PET.WGTSTP51.W"
OUTAGE = "events.padd5_refinery_outage.W"
STUB = PROJECT_ROOT / "runtime" / "candidates" / "ca_price_wholesale_dist.py"
ORACLE = PROJECT_ROOT / "specs" / "ca_price_wholesale_dist" / "oracle.py"


def _load(path: pathlib.Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the declaration --------------------------------------------------------


def test_it_is_registered_beside_the_deterministic_control() -> None:
    assert CA_PRICE_WHOLESALE_DIST is not None
    names = {c.name for c in FEATURE_CONTRACTS}
    assert {"ca_price_wholesale", "ca_price_wholesale_dist"} <= names


def test_it_is_judged_as_olaf_designed_it() -> None:
    spec = CA_PRICE_WHOLESALE_DIST
    assert spec is not None
    assert spec.determinism is Determinism.STOCHASTIC and spec.sampled_runs == 32
    assert spec.skill is not None and spec.skill.baseline == "persistence_samples"
    assert spec.skill.margin == pytest.approx(0.10)
    assert spec.calibration.levels == (0.5, 0.9) and spec.calibration.z == pytest.approx(3.0)
    assert spec.shocks is not None and spec.shocks.context == "shock_context"
    assert spec.shocks.weight == pytest.approx(3.0) and spec.shocks.quantile == pytest.approx(0.9)
    assert spec.holdout_budget == 25
    assert [i.check for i in spec.invariants] == ["plausible_prices"]
    assert [b.describe() for bound in spec.bounds for b in bound.bounds] \
        == ["median(after) > median(before)"]
    # The same held-out weeks and training split as the deterministic contract.
    assert CA_PRICE_WHOLESALE is not None
    assert len(spec.backtests) == len(CA_PRICE_WHOLESALE.backtests) >= 13
    assert spec.training is not None and spec.training.path == CA_PRICE_WHOLESALE_TRAINING
    assert spec.stub_candidate_path == "runtime/candidates/ca_price_wholesale_dist.py"


def test_its_files_are_classified() -> None:
    assert policy.classify("runtime/ca_price_wholesale_dist.py") is policy.ChangeTier.SOFT
    for path in ("specs/ca_price_wholesale_dist/oracle.py",
                 "specs/ca_price_wholesale_dist/tests.py", CA_PRICE_WHOLESALE_INDEX):
        assert policy.classify(path) is policy.ChangeTier.FORBIDDEN, path


def test_the_shock_threshold_is_fitted_on_the_training_split() -> None:
    spec = CA_PRICE_WHOLESALE_DIST
    assert spec is not None and spec.training is not None
    # Structural check on the live split (survives rotations that append 2020+ weeks),
    # plus exact value check on the initial 2018-2019 training slice (OMNI-375).
    threshold = shock_threshold(target_changes(spec.training), 0.9)
    assert math.isfinite(threshold) and threshold > 0.0
    initial_readings = [
        r for r in spec.training.state["readings"]
        if str(r["event_time"])[:10] <= "2019-12-30"
    ]
    initial = replace(spec.training, state={**spec.training.state, "readings": initial_readings})
    assert shock_threshold(target_changes(initial), 0.9) == pytest.approx(0.121)


# --- the oracle ---------------------------------------------------------------


def test_the_baseline_derives_trailing_weekly_changes_from_state() -> None:
    # OMNI-375 (M68, Option B): persistence_samples uses up to WINDOW (52)
    # trailing latest-vintage weekly changes already in state["readings"], so
    # it stays self-contained in the harness and adapts across rotations.
    oracle = _load(ORACLE, "dist_oracle")
    start = datetime.date(2020, 1, 6)
    prices = [3.0 + 0.01 * i + (0.05 if i % 7 == 0 else 0.0) for i in range(60)]
    readings = [_reading(CA, start + datetime.timedelta(weeks=i), p)
                for i, p in enumerate(prices)]
    # Older vintage on the last week must not displace the latest vintage.
    last_day = start + datetime.timedelta(weeks=59)
    readings.insert(0, {**_reading(CA, last_day, 9.99),
                        "known_at": f"{last_day.isoformat()}T01:00:00-04:00"})
    samples = oracle.persistence_samples({"readings": readings, "absent": []})
    expected_changes = [b - a for a, b in zip(prices, prices[1:], strict=False)][-oracle.WINDOW:]
    assert len(samples) == oracle.WINDOW == 52
    assert samples == pytest.approx([prices[-1] + c for c in expected_changes])

    # Single known price falls back cleanly to point persistence; none raises.
    assert oracle.persistence_samples({"readings": [_reading(CA, start, 4.25)], "absent": []}) \
        == pytest.approx([4.25])
    with pytest.raises(ValueError, match="no California price"):
        oracle.persistence_samples({"readings": [], "absent": []})


def _reading(series: str, day: datetime.date, value: float) -> dict[str, Any]:
    return {"source": "eia", "series": series, "value": round(value, 3),
            "unit": "Dollars per Gallon", "event_time": f"{day.isoformat()}T00:00:00-04:00",
            "known_at": f"{day.isoformat()}T23:00:00-04:00"}


def _steady(monday: datetime.date = datetime.date(2022, 9, 26), *, spot_jump: float = 0.0,
            us_move: float = 0.0, stocks_drop: float = 0.0,
            outage: bool = False) -> dict[str, Any]:
    weeks = [monday - datetime.timedelta(weeks=n) for n in range(10)]
    days = [day for day in (monday - datetime.timedelta(days=n) for n in range(20))
            if day.weekday() < 5]
    readings = [_reading(CA, week, 4.5) for week in weeks]
    readings += [_reading(US, week, 3.5 + (us_move if week == monday else 0.0))
                 for week in weeks]
    readings += [_reading(STOCKS, week, 30000.0 * (1 - (stocks_drop if week == monday else 0.0)))
                 for week in weeks]
    readings += [_reading(SPOT, day, 2.7 + (spot_jump if day in days[:5] else 0.0))
                 for day in days]
    readings += [_reading(OUTAGE, week, 1.0 if outage and week == monday else 0.0)
                 for week in weeks]
    return {"as_of": f"{monday.isoformat()}T17:00:00-04:00", "readings": readings,
            "absent": []}


@pytest.mark.parametrize(("changes", "explained"), [
    ({}, False),
    ({"spot_jump": 0.20}, True), ({"spot_jump": -0.20}, True), ({"spot_jump": 0.10}, False),
    ({"spot_jump": 0.15}, False), ({"spot_jump": 0.151}, True), ({"spot_jump": -0.151}, True),
    ({"us_move": 0.10}, True), ({"us_move": 0.05}, False),
    ({"us_move": 0.08}, False), ({"us_move": 0.081}, True), ({"us_move": -0.081}, True),
    ({"stocks_drop": 0.05}, True), ({"stocks_drop": 0.02}, False),
    ({"stocks_drop": 0.03}, False), ({"stocks_drop": 0.031}, True),
    ({"outage": True}, False),
])
def test_shock_context_names_the_inputs_that_explain_a_shock(
    changes: dict[str, Any], explained: bool,
) -> None:
    oracle = _load(ORACLE, "dist_oracle")
    context = oracle.shock_context(_steady(**changes))
    assert context == {"previous": 4.5, "explained": explained}


def test_shock_context_and_stub_deduplicate_revisions_by_event_time() -> None:
    oracle = _load(ORACLE, "dist_oracle")
    stub = _load(STUB, "dist_stub")
    monday = datetime.date(2022, 9, 26)
    state = _steady(monday)
    # An older vintage for the same day must not displace the latest vintage or look like a move.
    stale_us = {**_reading(US, monday, 5.0), "known_at": f"{monday.isoformat()}T10:00:00-04:00"}
    stale_ca = {**_reading(CA, monday, 9.0), "known_at": f"{monday.isoformat()}T10:00:00-04:00"}
    state["readings"] = [stale_us, stale_ca, *state["readings"]]
    assert oracle.shock_context(state) == {"previous": 4.5, "explained": False}
    assert stub._point(state) == pytest.approx(4.5)
    # A newer vintage for the same day overrides the older one.
    revised_us = {**_reading(US, monday, 3.70), "known_at": "2022-09-27T12:00:00-04:00"}
    state["readings"] = [*state["readings"], revised_us]
    assert oracle.shock_context(state) == {"previous": 4.5, "explained": True}


def test_stub_spread_uses_only_training_persistence_errors() -> None:
    stub = _load(STUB, "dist_stub")
    data = json.loads((PROJECT_ROOT / CA_PRICE_WHOLESALE_TRAINING).read_text(encoding="utf-8"))
    prices = [r["value"] for r in sorted(
        (r for r in data["state"]["readings"]
         if r["series"] == CA and str(r["event_time"])[:10] <= "2019-12-30"),
        key=lambda r: r["event_time"])]
    changes = [b - a for a, b in zip(prices, prices[1:], strict=False)]
    expected_mae = sum(abs(c) for c in changes) / len(changes)
    assert stub.TRAINING_MAE == pytest.approx(expected_mae)
    assert stub.SCALE == pytest.approx(expected_mae / (2 * math.sqrt(3) / math.pi))


def test_stub_clamps_extreme_student_t_tails_to_plausible_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oracle = _load(ORACLE, "dist_oracle")
    stub = _load(STUB, "dist_stub")
    state = _steady()
    for extreme in (-1_000.0, 1_000.0):
        monkeypatch.setattr(stub, "_student_t", lambda rng, df=3, x=extreme: x)
        sample = stub.predict_next_week(state, seed=1)
        assert oracle.plausible_prices((), [sample])
        assert sample == (stub.LOW if extreme < 0 else stub.HIGH)


def test_the_baseline_is_persistence_plus_the_trailing_changes() -> None:
    oracle = _load(ORACLE, "dist_oracle")
    # _steady() emits 10 identical weekly prices of 4.5 -> 9 zero changes.
    samples = oracle.persistence_samples(_steady())
    assert len(samples) == 9
    assert samples == pytest.approx([4.5] * 9)


def test_plausible_prices_and_the_supply_shock_scenario() -> None:
    oracle = _load(ORACLE, "dist_oracle")
    assert oracle.plausible_prices((), [0.5, 4.0, 15.0])
    assert not oracle.plausible_prices((), [4.0, 16.0])
    assert not oracle.plausible_prices((), [])
    assert not oracle.plausible_prices((), [float("nan")])
    assert not oracle.plausible_prices((), [float("inf")])
    assert not oracle.plausible_prices((), [True])
    assert oracle.supply_shock(3) == oracle.supply_shock(3)
    cases = oracle.supply_shock(3)
    spot = [[r["value"] for r in cases[k][0]["readings"] if r["series"] == SPOT]
            for k in ("before", "after")]
    assert max(spot[1]) > max(spot[0])
    for key in ("before", "after"):
        series_present = {r["series"] for r in cases[key][0]["readings"]}
        assert {CA, US, SPOT, STOCKS} <= series_present


# --- the gauntlet on a synthetic private fixture ------------------------------

_QUESTIONS = 30


def _market(monday: datetime.date) -> dict[str, Any]:
    """A year of a synthetic market to *monday*: spot swings fast, retail follows it late."""
    def spot(day: datetime.date) -> float:
        n = day.toordinal()
        return 2.5 + 0.8 * math.sin(n / 9.0) + 0.1 * math.sin(n / 3.1)

    days = [monday - datetime.timedelta(days=n) for n in range(371)]
    weeks = [monday - datetime.timedelta(weeks=n) for n in range(53)]
    readings = [_reading(CA, week, 1.9 + spot(week - datetime.timedelta(days=10)))
                for week in weeks]
    readings += [_reading(SPOT, day, spot(day)) for day in days if day.weekday() < 5]
    return {"as_of": f"{(monday + datetime.timedelta(days=3)).isoformat()}T17:00:00-04:00",
            "readings": readings, "absent": []}


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> str:
    """30 private weeks whose outcome is the stub's point forecast plus its own noise."""
    stub = _load(STUB, "dist_stub")
    return _write_index(tmp_path_factory.mktemp("dist"),
                        lambda state, rng: stub._point(state) + stub.SCALE * stub._student_t(rng))


def _write_index(
    root: pathlib.Path, outcome: Callable[[dict[str, Any], random.Random], float],
) -> str:
    rng = random.Random(316)
    episodes = []
    for n in range(_QUESTIONS):
        monday = datetime.date(2022, 1, 3) + datetime.timedelta(weeks=n)
        state = _market(monday)
        answer = outcome(state, rng)
        name = monday.isoformat()
        files = {"fixture": json.dumps({"schema": FIXTURE_SCHEMA, "event_time": state["as_of"],
                                        "args": [state]}),
                 "expect": json.dumps({"schema": FIXTURE_SCHEMA, "value": answer})}
        entry: dict[str, str] = {"name": name}
        for key, text in files.items():
            relative = f"private/backtests/{name}_{key}.json"
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(text, encoding="utf-8")
            entry[key] = relative
            entry[f"{key}_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        episodes.append(entry)
    (root / PRIVATE_INDEX).write_text(json.dumps({"schema": 1, "episodes": episodes}),
                                      encoding="utf-8")
    return str(root / PRIVATE_INDEX)


def test_the_stub_passes_the_gauntlet(index: str) -> None:
    result = gauntlet.validate(STUB.read_text(encoding="utf-8"),
                               contract=ca_price_wholesale_dist(index), seed=316)
    assert result.passed, result.reason


def test_a_copy_of_the_baseline_is_refuted_and_never_passes(index: str) -> None:
    copy = ("import random\nfrom typing import Any\n\n\n"
            "def predict_next_week(state: dict[str, Any], seed: int = 0) -> float:\n"
            "    prices = [float(v) for _, v in sorted(\n"
            "        (str(r['event_time']), r['value'])\n"
            f"        for r in state['readings'] if r['series'] == {CA!r})]\n"
            "    if not prices:\n"
            "        raise ValueError('no California price is known yet')\n"
            "    changes = [b - a for a, b in zip(prices, prices[1:])][-52:]\n"
            "    rng = random.Random(seed)\n"
            "    if not changes or all(c == 0.0 for c in changes):\n"
            "        return prices[-1] + rng.gauss(0.0, 1e-4)\n"
            "    return prices[-1] + rng.choice(changes)\n")
    spec = ca_price_wholesale_dist(index)
    result = gauntlet.validate(copy, contract=spec, seed=316)
    # Persistence ignores the spot price, so the supply-shock bound refutes it.
    assert not result.passed and "scenario bound supply_shock" in result.reason
    # Without the bound it still fails on held-out history: a baseline is no model.
    unbound = gauntlet.validate(copy, contract=replace(spec, bounds=()), seed=316)
    assert not unbound.passed and unbound.reason.startswith("backtest failed")


def test_a_narrow_stub_fails_on_calibration(index: str) -> None:
    narrow = STUB.read_text(encoding="utf-8").replace(
        "SCALE = TRAINING_MAE /", "SCALE = TRAINING_MAE / 20 /")
    result = gauntlet.validate(narrow, contract=ca_price_wholesale_dist(index), seed=316)
    assert not result.passed and "not calibrated" in result.reason, result.reason


def test_stub_passes_on_an_independent_synthetic_market(tmp_path: pathlib.Path) -> None:
    """Retail closes a quarter of the gap to spot + fixed margin each week; Gaussian noise."""
    def outcome(state: dict[str, Any], rng: random.Random) -> float:
        readings = state["readings"]  # _market emits newest first for each series
        price = next(r["value"] for r in readings if r["series"] == CA)
        spot = next(r["value"] for r in readings if r["series"] == SPOT)
        return float(price + 0.25 * (spot + 1.9 - price) + rng.gauss(0, 0.06))

    spec = ca_price_wholesale_dist(_write_index(tmp_path, outcome))
    result = gauntlet.validate(STUB.read_text(encoding="utf-8"), contract=spec, seed=316)
    assert result.passed, result.reason
