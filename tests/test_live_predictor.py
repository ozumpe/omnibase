"""OMNI-230: Phase B scores the deployed twin, not always the persistence stub.

What these pin: the scored predictor is the forecasting contract the run
names, else the twin (the contract that must beat a baseline), never
persistence by default; its source is the one merged on the VCS base branch,
else built in this checkout, else the contract's stub; a failed read of the
base raises instead of scoring the stub; each scored row names its contract;
the model-error trigger follows a newly merged twin; and the AWS run scores
the contract it runs.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib

import pytest
import ray

from sis import episodic, error_series, loop
from sis.adapters_real import EIA_RULES
from sis.contract import CA_PRICE_PERSISTENCE, CA_PRICE_WHOLESALE, ROMAN, FeatureContract
from sis.episodic import JsonlEpisodicStore, ScoredWeek
from sis.paths import PROJECT_ROOT
from sis.prediction_error import CALIFORNIA
from tests.test_error_series import DAYS, PRICES, _capture

TWIN = "def predict_next_week(state):\n    return 9.0  # the merged twin\n"
BETTER = "def predict_next_week(state):\n    return 9.5  # a better twin, merged later\n"


def _wholesale() -> FeatureContract:
    if CA_PRICE_WHOLESALE is None:
        pytest.skip("ca_price_wholesale is not promoted in this checkout")
    return CA_PRICE_WHOLESALE


def _never(path: str) -> str:
    raise AssertionError(f"read {path} from the base")


# -- which contract -------------------------------------------------------------------

def test_a_named_forecaster_is_scored() -> None:
    twin = _wholesale()
    held = (CA_PRICE_PERSISTENCE, twin)
    assert error_series.forecast_contract("ca_price_persistence", held) is CA_PRICE_PERSISTENCE
    assert error_series.forecast_contract("ca_price_wholesale", held) is twin


@pytest.mark.parametrize("name", [None, "roman", "no_such_contract"])
def test_otherwise_the_twin_is_scored_not_persistence(name: str | None) -> None:
    twin = _wholesale()
    assert twin.skill is not None
    assert error_series.forecast_contract(name, (CA_PRICE_PERSISTENCE, twin)) is twin


def test_with_no_twin_declared_persistence_is_scored() -> None:
    assert error_series.forecast_contract(None, (CA_PRICE_PERSISTENCE,)) is CA_PRICE_PERSISTENCE
    with pytest.raises(ValueError, match="no forecasting contract"):
        error_series.forecast_contract(None, ())


def test_this_checkout_declares_the_twin() -> None:
    names = [c.name for c in error_series.forecasters()]
    assert names[0] == "ca_price_persistence" and ROMAN.name not in names
    if CA_PRICE_WHOLESALE is not None:
        assert error_series.forecast_contract(None).name == "ca_price_wholesale"


# -- which source ---------------------------------------------------------------------

def _root(tmp_path: pathlib.Path, contract: FeatureContract, *, built: bool) -> pathlib.Path:
    assert contract.stub_candidate_path is not None
    stub = tmp_path / contract.stub_candidate_path
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text("def predict_next_week(state):\n    return 1.0  # stub\n")
    if built:
        (tmp_path / contract.entry_module).write_text(
            "def predict_next_week(state):\n    return 2.0  # built here\n")
    return tmp_path


def test_the_merged_twin_comes_before_the_checkout_and_the_stub(tmp_path: pathlib.Path) -> None:
    twin = _wholesale()
    root = _root(tmp_path, twin, built=True)
    merged = error_series.resolve(twin, merged=TWIN, root=root)
    assert (merged.contract, merged.entry, merged.origin) == (
        "ca_price_wholesale", "predict_next_week", "merged")
    assert merged.source == TWIN and merged.version == error_series.version(TWIN)
    local = error_series.resolve(twin, merged="", root=root)
    assert local.origin == "local" and "built here" in local.source
    (root / twin.entry_module).unlink()
    stub = error_series.resolve(twin, merged="  \n", root=root)
    assert stub.origin == "stub" and "stub" in stub.source
    # Each asks when the contract's fixture asks (OMNI-239).
    assert merged.ask_after == local.ask_after == stub.ask_after == twin.ask_after


def test_the_live_predictor_reads_the_twin_from_the_base_branch() -> None:
    # The bug: the AWS run of 2026-11-27 scored persistence's stub while
    # ca_price_wholesale was merged on the base branch.
    _wholesale()
    asked: list[str] = []

    def base(path: str) -> str:
        asked.append(path)
        return TWIN

    live = error_series.live_predictor(merged=base)
    assert asked == ["runtime/ca_price_wholesale.py"]
    assert (live.contract, live.origin, live.source) == ("ca_price_wholesale", "merged", TWIN)
    persistence = (PROJECT_ROOT / CA_PRICE_PERSISTENCE.stub_candidate_path).read_text()
    assert live.version != error_series.version(persistence)


def test_nothing_merged_scores_the_twins_stub_in_this_checkout() -> None:
    twin = _wholesale()
    live = error_series.live_predictor("roman", merged=lambda path: "")
    assert live.contract == twin.name and live.origin in {"local", "stub"}
    persistence = error_series.live_predictor("ca_price_persistence", merged=lambda path: "")
    assert persistence.contract == "ca_price_persistence"
    assert persistence.source != live.source


def test_a_failed_read_of_the_base_raises_and_never_scores_the_stub() -> None:
    _wholesale()

    def down(path: str) -> str:
        raise RuntimeError("GitHub 502")

    with pytest.raises(RuntimeError, match="502"):
        error_series.live_predictor(merged=down)


def test_without_real_adapters_the_base_is_not_read() -> None:
    assert error_series.base_reader()("runtime/ca_price_wholesale.py") == ""


# -- what is kept ---------------------------------------------------------------------

def test_each_scored_row_names_its_contract(tmp_path: pathlib.Path) -> None:
    trace = tmp_path / "eia.jsonl"
    trace.write_text("".join(json.dumps(line, sort_keys=True) + "\n"
                             for line in _capture([], PRICES, 0)), encoding="utf-8")
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    predictor = error_series.Predictor(contract="ca_price_wholesale", entry="predict_next_week",
                                       source=TWIN, origin="merged")
    scored = error_series.score_trace(trace, rules=EIA_RULES, predictor=predictor, store=store,
                                      since=datetime.datetime(2022, 1, 1, tzinfo=datetime.UTC))
    assert scored.new == len(DAYS) - 1
    assert {row.contract for row in store.scored()} == {"ca_price_wholesale"}
    assert {row.predicted for row in store.scored()} == {9.0}
    assert scored.report().startswith(
        f"scored ca_price_wholesale predictor {predictor.version} (merged) after eia-capture-0")


def test_a_row_kept_before_the_contract_field_reads_back(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "episodic.jsonl"
    store = JsonlEpisodicStore(path)
    row = ScoredWeek(target=CALIFORNIA, predictor="abc", capture="c", week="2022-08-01",
                     at="2022-08-02", next_week="2022-08-08", predicted=5.0, actual=5.1,
                     actual_known_at=None, error=-0.1, climatology=None,
                     climatology_error=None, skill=None)
    old = {k: v for k, v in dataclasses.asdict(row).items() if k != "contract"}
    store.scored_path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert store.scored() == [row] and row.contract == ""


def test_a_duckdb_table_from_before_the_contract_field_gains_it(tmp_path: pathlib.Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "episodic.duckdb"
    con = duckdb.connect(str(path))
    con.execute('CREATE TABLE scored_weeks (seq BIGINT, "target" VARCHAR, "predictor" VARCHAR, '
                '"capture" VARCHAR, "week" VARCHAR, "at" VARCHAR, "next_week" VARCHAR, '
                '"predicted" DOUBLE, "actual" DOUBLE, "actual_known_at" VARCHAR, '
                '"error" DOUBLE, "climatology" DOUBLE, "climatology_error" DOUBLE, '
                '"skill" DOUBLE, "revision" BIGINT, "note" VARCHAR, "ts" VARCHAR)')
    con.execute("INSERT INTO scored_weeks VALUES (0, 'CA', 'abc', 'c', '2022-08-01', "
                "'2022-08-02', '2022-08-08', 5.0, 5.1, NULL, -0.1, NULL, NULL, NULL, 0, '', '')")
    con.close()
    store = episodic.DuckDBEpisodicStore(path)
    assert [row.contract for row in store.scored()] == [""]
    newer = dataclasses.replace(store.scored()[0], week="2022-08-08", contract="ca_price_wholesale")
    store.append_scored([newer])
    assert [row.contract for row in store.scored()] == ["", "ca_price_wholesale"]


# -- who reads it ---------------------------------------------------------------------

def _row(predictor: str, i: int) -> ScoredWeek:
    week = datetime.datetime(2026, 1, 5, tzinfo=datetime.UTC) + datetime.timedelta(weeks=i)
    return ScoredWeek(target=CALIFORNIA, predictor=predictor, capture="c",
                      week=week.isoformat(), at=week.isoformat(),
                      next_week=(week + datetime.timedelta(weeks=1)).isoformat(),
                      predicted=5.3, actual=5.0, actual_known_at=None, error=0.3,
                      climatology=None, climatology_error=0.2, skill=None,
                      contract="ca_price_wholesale")


def test_the_trigger_judges_the_merged_twin_and_follows_a_new_merge(
        tmp_path: pathlib.Path) -> None:
    _wholesale()
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    store.append_scored([_row(error_series.version(TWIN), i) for i in range(3)])
    base = {"runtime/ca_price_wholesale.py": TWIN}
    read = loop.scored_steps(
        store, lambda: error_series.live_predictor(merged=lambda path: base.get(path, "")))
    assert len(read()) == 3
    base["runtime/ca_price_wholesale.py"] = BETTER
    assert list(read()) == []


def test_main_reads_the_twin_through_the_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    import main

    _wholesale()
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    monkeypatch.setenv("SIS_LOOP_TRIGGER", "model-error")
    monkeypatch.setattr(episodic, "get_episodic_store",
                        lambda *a, **k: episodic.NullEpisodicStore())
    asked: list[str] = []

    class Remote:
        def remote(self, path: str) -> str:
            asked.append(path)
            return TWIN

    class Workspace:
        live_target_source = Remote()

    monkeypatch.setattr(ray, "get", lambda ref: ref)
    intake = main._intake({"Workspace": Workspace()}, "roman")
    assert intake.trigger() is None
    assert intake.after_cycle is not None    # the futility stop records each retrain (OMNI-231)
    assert asked == ["runtime/ca_price_wholesale.py"]
    assert any("model-error trigger on ca_price_wholesale" in line for line in printed)


def test_the_aws_run_scores_the_contract_it_runs() -> None:
    from tests.test_aws_scheduled_run import sr

    lines: str = sr.trace_lines("20261127T154100Z", "ca_price_wholesale")
    assert "scripts/capture_sensor.py --contract ca_price_wholesale" in lines
    with pytest.raises(ValueError, match="not a contract name"):
        sr.trace_lines("20261127T154100Z", "x; rm -rf /")


# -- the distributional contract (Phase C) --------------------------------------------

def _dist() -> FeatureContract:
    from sis.contract import CA_PRICE_WHOLESALE_DIST

    if CA_PRICE_WHOLESALE_DIST is None:
        pytest.skip("ca_price_wholesale_dist is not declared in this checkout")
    return CA_PRICE_WHOLESALE_DIST


def test_the_distributional_contract_is_a_forecaster_but_not_the_default() -> None:
    # The AWS run's model-error trigger accepts it (main.resolve_loop_contract
    # refuses a non-forecaster), and the twin stays what an unnamed run scores.
    import main

    dist = _dist()
    names = [c.name for c in error_series.forecasters()]
    assert dist.name in names and names.index(dist.name) > names.index("ca_price_wholesale")
    assert error_series.forecast_contract(dist.name) is dist
    assert error_series.forecast_contract(None).name == "ca_price_wholesale"
    assert main.resolve_loop_contract(dist.name, "model-error") == dist.name
    assert main.resolve_loop_contract(dist.name, "repeat") == dist.name


def test_a_sampled_predictor_is_asked_its_contracts_draws(tmp_path: pathlib.Path) -> None:
    dist = _dist()
    assert dist.stub_candidate_path is not None
    stub = error_series.resolve(dist, merged="", root=PROJECT_ROOT)
    assert (stub.origin, stub.samples) == ("stub", dist.sampled_runs)
    assert error_series.resolve(_wholesale(), merged=TWIN, root=tmp_path).samples == 0
    assert error_series.resolve(CA_PRICE_PERSISTENCE, merged="", root=PROJECT_ROOT).samples == 0


def test_the_distributional_stub_is_scored_on_a_capture(tmp_path: pathlib.Path) -> None:
    # The first AWS run of the new contract scores its stub after the capture:
    # 32 seeded draws a week in the sandbox, the median written as the forecast.
    dist = _dist()
    trace = tmp_path / "eia.jsonl"
    trace.write_text("".join(json.dumps(line, sort_keys=True) + "\n"
                             for line in _capture([], PRICES, 0)), encoding="utf-8")
    since = datetime.datetime(2022, 1, 1, tzinfo=datetime.UTC)
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    predictor = error_series.resolve(dist, merged="", root=PROJECT_ROOT)
    scored = error_series.score_trace(trace, rules=EIA_RULES, predictor=predictor, store=store,
                                      since=since)
    rows = [r for r in store.scored() if r.contract == dist.name]
    assert len(rows) == scored.new == len(DAYS) - 1
    assert all(r.predicted is not None and 0.5 <= r.predicted <= 15.0 for r in rows)
    again = JsonlEpisodicStore(tmp_path / "again.jsonl")
    error_series.score_trace(trace, rules=EIA_RULES, predictor=predictor, store=again,
                               since=since)
    assert [r.predicted for r in again.scored()] == [r.predicted for r in rows]
