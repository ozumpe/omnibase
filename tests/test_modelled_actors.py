"""OMNI-356: one declaration per modelled actor, and everything that reads it."""

from __future__ import annotations

import dataclasses
import datetime
import importlib.util
import json
import pathlib
import re
from collections.abc import Sequence
from typing import Any

import pytest

from sis import config, discovery, episodic, error_series, loop, model_error, modelled_actors
from sis.adapters_real import EIA_RULES, EIA_SERIES
from sis.contract import (
    CA_PRICE_PERSISTENCE,
    CA_PRICE_WHOLESALE,
    CA_PRICE_WHOLESALE_DIST,
    WC_GASOLINE_STOCKS,
    WC_PRICE_EX_CA,
    FeatureContract,
)
from sis.episodic import JsonlEpisodicStore, ScoredWeek
from sis.modelled_actors import CA_PRICE, ModelledActor
from sis.paths import PROJECT_ROOT
from sis.policy import ChangeTier, classify
from tests.test_error_series import DAYS, PRICES, _capture

START = datetime.datetime(2026, 1, 5, tzinfo=datetime.UTC)
SINCE = datetime.datetime(2022, 1, 1, tzinfo=datetime.UTC)
US = "PET.EMM_EPMRR_PTE_NUS_DPG.W"

# A second, synthetic actor in another unit: errors in thousands of barrels.
STOCKS = ModelledActor(name="synthetic_stocks", target="SIM.STOCKS.W", unit="Thousand Barrels",
                       contracts=("stocks_next_week",), live="stocks_next_week",
                       mae_budget=400.0, skill_floor=-5.0, breach_weeks=4)


def _row(target: str, contract: str, i: int, error: float, *, scale: float = 0.2) -> ScoredWeek:
    week = START + datetime.timedelta(weeks=i)
    return ScoredWeek(target=target, predictor=error_series.version(contract), capture="c",
                      week=week.isoformat(), at=week.isoformat(),
                      next_week=(week + datetime.timedelta(weeks=1)).isoformat(),
                      predicted=error, actual=0.0, actual_known_at=None, error=error,
                      climatology=0.0, climatology_error=scale, skill=None, contract=contract)


def _live(contract: str) -> error_series.Predictor:
    return error_series.Predictor(contract=contract, entry="f", source=contract, origin="stub")


# -- the declarations -----------------------------------------------------------------

def test_california_comes_first_and_keeps_the_configured_thresholds() -> None:
    # First: what a run that names no forecaster watches.
    assert modelled_actors.MODELLED_ACTORS[0] == CA_PRICE
    assert (CA_PRICE.mae_budget, CA_PRICE.skill_floor, CA_PRICE.breach_weeks) == (None,) * 3
    assert CA_PRICE.live == "ca_price_wholesale"
    assert CA_PRICE.unit == EIA_RULES.series[CA_PRICE.target].unit
    assert CA_PRICE.parts <= set(EIA_SERIES)


def test_every_forecaster_belongs_to_the_actor_whose_target_it_forecasts() -> None:
    declared = [c for c in (CA_PRICE_PERSISTENCE, CA_PRICE_WHOLESALE, CA_PRICE_WHOLESALE_DIST,
                            WC_GASOLINE_STOCKS, WC_PRICE_EX_CA)
                if c is not None]
    assert list(error_series.forecasters()) == declared
    for contract in declared:
        actor = modelled_actors.of_contract(contract.name)
        if contract.training is not None:
            assert contract.training.target == actor.target


def test_an_undeclared_contract_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match="roman"):
        modelled_actors.of_contract("roman")


@pytest.mark.parametrize(("change", "why"), [
    ({"live": "elsewhere"}, "not one of its contracts"),
    ({"unit": ""}, "needs a name"),
    ({"mae_budget": 0.0}, "mae_budget"),
    ({"mae_budget": float("nan")}, "mae_budget"),
    ({"skill_floor": 1.0}, "skill_floor"),
    ({"breach_weeks": 0}, "breach_weeks"),
])
def test_a_declaration_that_could_not_work_is_refused(change: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        dataclasses.replace(STOCKS, **change)


@pytest.mark.parametrize("change", [
    {"name": CA_PRICE.name}, {"target": CA_PRICE.target},
    {"contracts": ("ca_price_persistence",), "live": "ca_price_persistence"}])
def test_two_actors_share_no_name_target_or_contract(change: dict[str, Any]) -> None:
    modelled_actors.declared(CA_PRICE, STOCKS)
    with pytest.raises(ValueError, match="more than one modelled actor"):
        modelled_actors.declared(CA_PRICE, dataclasses.replace(STOCKS, **change))


def test_the_declarations_are_human_only() -> None:
    assert classify("sis/modelled_actors.py") is ChangeTier.FORBIDDEN


# -- the trigger ----------------------------------------------------------------------

def test_california_is_judged_by_the_rules_it_had() -> None:
    for env in ({}, {"SIS_MODEL_ERROR_MAE_BUDGET": "0.05", "SIS_MODEL_ERROR_BREACH_WEEKS": "2"}):
        settings = config.config(env=env).model_error
        assert loop.model_error_rules(settings, CA_PRICE) == loop.model_error_rules(settings)


def test_an_actors_own_thresholds_replace_the_settings_one_by_one() -> None:
    settings = config.config(env={}).model_error
    budget, floor, window = loop.model_error_rules(settings, STOCKS)
    assert (budget.mae_budget, budget.windows, floor.skill_floor, window) == (400.0, 1, -5.0, 4)
    only = dataclasses.replace(STOCKS, skill_floor=None, breach_weeks=None)
    budget, floor, _ = loop.model_error_rules(settings, only)
    assert (budget.mae_budget, budget.windows, floor.skill_floor) == (
        400.0, 2, settings.skill_floor)


@pytest.mark.parametrize(("ca_error", "stocks_error", "breached"), [
    (0.25, 300.0, {"ca_price"}),
    (0.02, 500.0, {"synthetic_stocks"}),
    (0.25, 500.0, {"ca_price", "synthetic_stocks"}),
    (0.02, 300.0, set()),
])
def test_each_actor_breaches_on_its_own_threshold_only(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        ca_error: float, stocks_error: float, breached: set[str]) -> None:
    actors = modelled_actors.declared(CA_PRICE, STOCKS)
    monkeypatch.setattr(modelled_actors, "MODELLED_ACTORS", actors)
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    for i in range(8):
        store.append_scored([
            _row(CA_PRICE.target, CA_PRICE.live, i, ca_error, scale=1.0),
            _row(STOCKS.target, STOCKS.live, i, stocks_error, scale=1000.0)])
    settings = config.config(env={}).model_error
    found = set()
    for actor in actors:
        steps = loop.scored_steps(store, lambda live=actor.live: _live(live))()
        assert len(steps) == 8
        budget, floor, window = loop.model_error_rules(settings, actor)
        if model_error.standing(model_error.replay(steps, budget, floor, window_weeks=window)):
            found.add(actor.name)
    assert found == breached


# -- scoring after a capture ----------------------------------------------------------

def _twin() -> FeatureContract:
    if CA_PRICE_WHOLESALE is None or CA_PRICE_WHOLESALE_DIST is None:
        pytest.skip("ca_price_wholesale is not promoted in this checkout")
    return CA_PRICE_WHOLESALE


def test_a_capture_scores_the_runs_contract_and_every_live_one() -> None:
    twin = _twin()
    names = [c.name for c in error_series.scored_contracts("ca_price_wholesale_dist")]
    assert names == ["ca_price_wholesale_dist", twin.name]
    assert [c.name for c in error_series.scored_contracts(twin.name)] == [twin.name]
    assert [c.name for c in error_series.scored_contracts("roman")] == [twin.name]


def test_an_actor_whose_live_contract_is_unavailable_is_still_scored() -> None:
    held = (CA_PRICE_PERSISTENCE,)
    assert error_series.live_contract(CA_PRICE, held) is CA_PRICE_PERSISTENCE
    assert error_series.live_contract(STOCKS, held) is None
    assert error_series.scored_contracts(None, held) == held


def _trace(tmp_path: pathlib.Path) -> pathlib.Path:
    trace = tmp_path / "eia.jsonl"
    trace.write_text("".join(json.dumps(line, sort_keys=True) + "\n"
                             for line in _capture([], PRICES, 0)), encoding="utf-8")
    return trace


def _two_actors(monkeypatch: pytest.MonkeyPatch, unit: str) -> FeatureContract:
    """Persistence for California, and a second actor on the US series."""
    second = dataclasses.replace(CA_PRICE_PERSISTENCE, name="us_price")
    one = dataclasses.replace(CA_PRICE, contracts=(CA_PRICE_PERSISTENCE.name,),
                              live=CA_PRICE_PERSISTENCE.name)
    two = ModelledActor(name="us", target=US, unit=unit, contracts=("us_price",),
                        live="us_price")
    monkeypatch.setattr(modelled_actors, "MODELLED_ACTORS", modelled_actors.declared(one, two))
    monkeypatch.setattr("sis.contract.REGISTERED_CONTRACTS", (CA_PRICE_PERSISTENCE, second))
    return second


def _script(name: str, monkeypatch: pytest.MonkeyPatch, store: JsonlEpisodicStore) -> Any:
    spec = importlib.util.spec_from_file_location(
        name, PROJECT_ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(episodic, "get_episodic_store", lambda *a, **k: store)
    real = error_series.score_trace
    monkeypatch.setattr(error_series, "score_trace",
                        lambda *a, **k: real(*a, **{**k, "since": SINCE}))
    return module


def test_one_capture_scores_every_actor_on_its_own_target(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_actors(monkeypatch, "Dollars per Gallon")
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    _script("capture_sensor", monkeypatch, store).score(_trace(tmp_path), CA_PRICE_PERSISTENCE.name)
    by_target: dict[str, set[str]] = {}
    for row in store.scored():
        by_target.setdefault(row.target, set()).add(row.contract)
    assert by_target == {CA_PRICE.target: {"ca_price_persistence"}, US: {"us_price"}}
    assert len(store.scored()) == 2 * (len(DAYS) - 1)


def test_one_actor_that_cannot_be_scored_leaves_the_others(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    # The first one is declared in a unit its series is not in: its budget
    # would mean nothing, so it is refused, by name.
    _two_actors(monkeypatch, "Dollars per Gallon")
    one, two = modelled_actors.MODELLED_ACTORS
    monkeypatch.setattr(modelled_actors, "MODELLED_ACTORS",
                        (dataclasses.replace(one, unit="Cents per Gallon"), two))
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    _script("capture_sensor", monkeypatch, store).score(_trace(tmp_path), None)
    assert {row.target for row in store.scored()} == {US}
    err = capsys.readouterr().err
    assert "scoring ca_price_persistence failed, the capture is kept" in err
    assert "Cents per Gallon" in err


def test_the_scoring_script_scores_every_actor_or_the_one_named(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_actors(monkeypatch, "Dollars per Gallon")
    trace = str(_trace(tmp_path))
    one = JsonlEpisodicStore(tmp_path / "one.jsonl")
    assert _script("score_capture", monkeypatch, one).main(
        ["--trace", trace, "--contract", "us_price"]) == 0
    assert {row.target for row in one.scored()} == {US}
    every = JsonlEpisodicStore(tmp_path / "every.jsonl")
    assert _script("score_capture", monkeypatch, every).main(["--trace", trace]) == 0
    assert {row.target for row in every.scored()} == {US, CA_PRICE.target}


# -- who else reads the target --------------------------------------------------------

def test_the_futility_stop_lists_the_watched_actors_weeks(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import main

    made: list[loop.RetrainBrake] = []
    real = loop.RetrainBrake

    def spy(*args: Any, **kwargs: Any) -> loop.RetrainBrake:
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(loop, "RetrainBrake", spy)
    monkeypatch.setenv("SIS_LOOP_TRIGGER", "model-error")
    monkeypatch.setattr(episodic, "get_episodic_store",
                        lambda *a, **k: episodic.NullEpisodicStore())
    second = _two_actors(monkeypatch, "Dollars per Gallon")
    main._intake({"Workspace": None}, second.name)
    main._intake({"Workspace": None}, None)
    assert [brake.target for brake in made] == [US, CA_PRICE.target]


def test_the_worst_weeks_leave_out_the_targets_own_parts() -> None:
    twin = _twin()
    assert twin.training is not None
    inputs = discovery.explaining_inputs(twin.name, twin.training, licensed=frozenset())
    assert inputs and not CA_PRICE.parts & set(inputs)
    assert modelled_actors.parts_of("SIM.STOCKS.W") == frozenset()


# Code that may name California's series, and why.
MAY_NAME_IT = {
    "sis/modelled_actors.py": "the declaration",
    "sis/twin_view.py": "the price-specific viewer",
    "sis/viewer.py": "the price-specific viewer",
    "scripts/export_site_data.py": "the landing page",
    "sis/site_export.py": "the landing page's list of every captured series, not a target",
    "sis/adapters_real.py": "the sensor's allowlist: what EIA publishes, not what is forecast",
    "scripts/build_fixture.py": "an input the stocks fixture shows, not its target",
    "scripts/draft_release_calendar.py": "which EIA release each captured series is in",
}


def _names_it(paths: Sequence[pathlib.Path]) -> set[str]:
    found = re.compile(rf"{re.escape(CA_PRICE.target)}|\bCALIFORNIA\b|\bCA_PRICE\b")
    return {str(p.relative_to(PROJECT_ROOT)) for p in paths
            if found.search(p.read_text(encoding="utf-8"))}


def test_no_other_module_names_californias_series() -> None:
    paths = [PROJECT_ROOT / "main.py", *(PROJECT_ROOT / "sis").rglob("*.py"),
             *(PROJECT_ROOT / "scripts").rglob("*.py")]
    assert _names_it(paths) == set(MAY_NAME_IT)
