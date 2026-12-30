"""The ``wc_gasoline_stocks`` contract (OMNI-360): West Coast gasoline stocks four weeks ahead.

Its held-out weeks reach ``specs/`` only by a human's promotion, so these tests
draw episodes of their own from a made-up market and run the whole gauntlet on
them: the stub passes, "no change" plus noise and a narrow copy do not.
"""

from __future__ import annotations

import datetime
import importlib
import importlib.util
import json
import math
import pathlib
import random
from typing import Any

import pytest

from sis import contract, error_series, gauntlet, policy, viewer
from sis.adapters_real import EIA_RULES, eia_period, eia_published
from sis.backtest import FIXTURE_SCHEMA
from sis.contract import Determinism, FeatureContract, wc_gasoline_stocks
from sis.fixture_builder import Question, ReleaseCalendar, build, build_training
from sis.modelled_actors import CA_PRICE, MODELLED_ACTORS, WC_GASOLINE_STOCKS, of_contract
from sis.paths import PROJECT_ROOT
from sis.proposer import _backtest_bar
from sis.sensor_trace import Fetched, capture_lines

STOCKS = "PET.WGTSTP51.W"
STUB = PROJECT_ROOT / "runtime" / "candidates" / "wc_gasoline_stocks.py"
ORACLE = PROJECT_ROOT / "specs" / "wc_gasoline_stocks" / "oracle.py"
WEEK = datetime.timedelta(weeks=1)
FIRST = datetime.date(2020, 1, 3)
EPISODES = 160


def _load(path: pathlib.Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state(week: datetime.date, rng: random.Random) -> dict[str, Any]:
    """A year of stocks to *week*: a season, and noise that wears off over the weeks."""
    noise, readings = 0.0, []
    for n in range(52, -1, -1):
        day = week - n * WEEK
        noise = 0.9 * noise + rng.gauss(0.0, 1_500.0)
        season = 2 * math.pi * day.timetuple().tm_yday / 365.25
        readings.append({
            "source": "eia", "series": STOCKS, "unit": "Thousand Barrels",
            "value": round(29_000.0 + 1_500.0 * math.cos(season) + noise),
            "event_time": f"{day.isoformat()}T00:00:00-05:00",
            "known_at": f"{(day + datetime.timedelta(days=5)).isoformat()}T23:59:59-05:00"})
    return {"as_of": readings[-1]["known_at"], "readings": readings, "absent": []}


@pytest.fixture(scope="module")
def judged(tmp_path_factory: pytest.TempPathFactory) -> FeatureContract:
    """The contract over made-up weeks whose stocks move as the stub expects, plus chance."""
    stub = _load(STUB, "stocks_stub")
    rng = random.Random(360)
    home = tmp_path_factory.mktemp("stocks")
    (home / "backtests").mkdir()
    for n in range(EPISODES):
        week = FIRST + n * WEEK
        state = _state(week - 4 * WEEK, rng)
        stocks = stub._stocks(state)
        middle = stocks[max(stocks)] + stub._expected_change(stocks, max(stocks))
        for kind, body in (
                ("fixture", {"event_time": state["as_of"], "args": [state]}),
                ("expect", {"value": round(middle + rng.gauss(0.0, stub.SPREAD))})):
            (home / "backtests" / f"{week.isoformat()}_{kind}.json").write_text(
                json.dumps({"schema": FIXTURE_SCHEMA, **body}))
    return wc_gasoline_stocks(str(home))


def test_the_stub_passes_every_gate(judged: FeatureContract) -> None:
    result = gauntlet.validate(STUB.read_text(encoding="utf-8"), contract=judged)
    assert result.passed, result.reason


@pytest.mark.parametrize(("old", "new", "why"), [
    # "No change" with a spread as wide as its misses: calibrated, no skill.
    ("stocks[week] + _expected_change(stocks, week)", "stocks[week]", "backtest"),
    ("SPREAD = 1346.0", "SPREAD = 300.0", "over-confident"),
])
def test_a_model_without_skill_or_honest_spread_fails(judged: FeatureContract, old: str,
                                                      new: str, why: str) -> None:
    source = STUB.read_text(encoding="utf-8")
    assert old in source
    result = gauntlet.validate(source.replace(old, new), contract=judged)
    assert not result.passed and why in result.reason


# --- the declaration ------------------------------------------------------------


def test_it_forecasts_four_weeks_ahead_with_its_own_budget(judged: FeatureContract) -> None:
    assert judged.horizon_weeks == 4 and judged.holdout_budget == 25
    assert judged.determinism is Determinism.STOCHASTIC
    assert judged.skill is not None and judged.skill.margin == pytest.approx(0.10)
    assert "4 weeks after the latest one" in _backtest_bar(judged)
    predictor = error_series.resolve(judged, merged="", root=PROJECT_ROOT)
    assert predictor.horizon_weeks == 4 and predictor.origin == "stub"


def test_it_is_registered_only_with_promoted_weeks() -> None:
    promoted = (PROJECT_ROOT / contract.WC_GASOLINE_STOCKS_DIR / "backtests").exists()
    names = {c.name for c in contract.FEATURE_CONTRACTS}
    assert ("wc_gasoline_stocks" in names) is promoted
    assert "wc_gasoline_stocks" not in contract.UNAVAILABLE


def test_a_broken_promotion_makes_only_this_contract_unavailable(
        monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    (tmp_path / "backtests").mkdir()
    (tmp_path / "backtests" / "2020-01-03_fixture.json").write_text("{}")
    monkeypatch.setattr(contract, "WC_GASOLINE_STOCKS_DIR", str(tmp_path))
    monkeypatch.setattr(contract, "wc_gasoline_stocks",
                        lambda: wc_gasoline_stocks(str(tmp_path)))
    held, problem = contract._promoted_stocks()
    assert held is None and problem is not None and "2020-01-03" in problem


def test_its_actor_has_its_own_target_and_thresholds() -> None:
    assert MODELLED_ACTORS[:2] == (CA_PRICE, WC_GASOLINE_STOCKS)
    actor = of_contract("wc_gasoline_stocks")
    assert actor.target == STOCKS and actor.unit == "Thousand Barrels"
    assert actor.mae_budget == pytest.approx(1500.0) and actor.breach_weeks == 12


def test_its_files_are_classified() -> None:
    assert policy.classify("runtime/wc_gasoline_stocks.py") is policy.ChangeTier.SOFT
    for name in ("oracle.py", "tests.py", "FIXTURE.md", "training.json"):
        assert policy.classify(f"specs/wc_gasoline_stocks/{name}") is policy.ChangeTier.FORBIDDEN


def test_the_viewer_draws_california_only(monkeypatch: pytest.MonkeyPatch,
                                          judged: FeatureContract) -> None:
    held = error_series.forecasters()
    monkeypatch.setattr(error_series, "forecasters", lambda: (judged, *held))
    assert viewer.forecaster().name != "wc_gasoline_stocks"
    with pytest.raises(ValueError, match="California"):
        viewer.forecaster("wc_gasoline_stocks")


# --- the oracle --------------------------------------------------------------------


def test_the_baseline_adds_the_four_week_changes_of_the_year_shown() -> None:
    oracle = _load(ORACLE, "stocks_oracle")
    state = _state(FIRST, random.Random(1))
    values = [r["value"] for r in state["readings"]]
    assert oracle.persistence_samples(state) == pytest.approx(
        [values[-1] + values[i] - values[i - 4] for i in range(4, 53)])
    # An older vintage does not count, and one week alone is "no change".
    late = {**state["readings"][-1], "value": 1.0, "known_at": "2020-01-03T00:00:00-05:00"}
    assert oracle.persistence_samples({"readings": [*state["readings"], late]}) \
        == oracle.persistence_samples(state)
    assert oracle.persistence_samples({"readings": state["readings"][-1:]}) == [values[-1]]
    with pytest.raises(ValueError, match="no West Coast stocks"):
        oracle.persistence_samples({"readings": []})


# --- the fixture -------------------------------------------------------------------


def _trace(weeks: int) -> tuple[list[dict[str, Any]], ReleaseCalendar]:
    """*weeks* Fridays of stocks to 2020-01-31, each out on the Wednesday after."""
    days = [datetime.date(2020, 1, 31) - n * WEEK for n in range(weeks)][::-1]
    values: list[tuple[object, object]] = [
        (eia_period(day.strftime("%Y%m%d")), 30_000.0 + i) for i, day in enumerate(days)]
    lines = capture_lines(
        [], [Fetched(STOCKS, "Thousand Barrels", values)], EIA_RULES,
        capture="eia-20261015T020000.000000Z-abcdef01", published=eia_published,
        fetched_at=datetime.datetime(2026, 10, 15, 2, tzinfo=datetime.UTC),
        provenance={"url": "u", "sha256": "ab" * 32, "attribution": "a"})
    calendar = ReleaseCalendar.parse(json.dumps({
        "schema": 1, "checked_by": "test", "checked_on": "2020-03-01",
        "timezone": "America/New_York", "reports": {"wpsr": {"series": [STOCKS], "releases": {
            d.isoformat(): (d + datetime.timedelta(days=5)).isoformat() for d in days}}}}))
    return lines, calendar


def _files(question: Question) -> dict[str, str]:
    lines, calendar = _trace(70)
    return dict(build(lines, EIA_RULES, calendar, question, name="wc_gasoline_stocks",
                      spec_ref="OMNI-360", readme="FIXTURE.md").files)


QUESTION = Question(STOCKS, FIRST, datetime.date(2020, 1, 31), horizon=4 * WEEK)


def test_a_fixture_asks_every_week_for_the_value_four_weeks_on() -> None:
    files = _files(QUESTION)
    weeks = sorted(name for name in files if name.endswith("_fixture.json"))
    assert len(weeks) == 5       # every week of January, not every fourth
    asked = json.loads(files["backtests/2020-01-31_fixture.json"])
    answer = json.loads(files["backtests/2020-01-31_expect.json"])["value"]
    shown = {r["event_time"][:10]: r["value"] for r in asked["args"][0]["readings"]}
    assert max(shown) == "2020-01-03" and answer == pytest.approx(shown["2020-01-03"] + 4)
    # Its own account stands beside the contract's hand-written README.
    assert "README.md" not in files and "the week 4 weeks later" in files["FIXTURE.md"]


def test_the_training_split_ends_before_the_first_question() -> None:
    lines, calendar = _trace(70)
    draft = build_training(lines, EIA_RULES, calendar, QUESTION, first=datetime.date(2018, 12, 7),
                           name="wc_gasoline_stocks", spec_ref="OMNI-360")
    body = json.loads(draft.files["training.json"])
    assert max(r["event_time"][:10] for r in body["state"]["readings"]) == "2019-11-29"
    # It ends where the first held-out question is asked, four weeks before its answer.
    first = json.loads(_files(QUESTION)["backtests/2020-01-03_fixture.json"])
    assert body["question_at"] == first["event_time"]


def test_the_script_builds_the_question_its_contract_asks(judged: FeatureContract,
                                                          monkeypatch: pytest.MonkeyPatch
                                                          ) -> None:
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    script = importlib.import_module("build_fixture")
    fixture = script.FIXTURES["wc_gasoline_stocks"]
    assert fixture.horizon == judged.horizon_weeks * WEEK
    assert fixture.ask_after == judged.ask_after and not fixture.private
    assert fixture.inputs <= script.EIA_PUBLIC_SERIES     # never the licensed spot price
