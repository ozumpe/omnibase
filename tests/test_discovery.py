"""Sensor discovery 1: the worklist of weeks the twin can't explain (OMNI-322)."""

from __future__ import annotations

import ast
import dataclasses
import datetime
import json
import pathlib

import pytest

from sis import discovery, futility, policy
from sis.adapters_real import EIA_RULES
from sis.backtest import TrainingSplit
from sis.episodic import EpisodicEvent, JsonlEpisodicStore, ScoredWeek
from sis.events import REFINERY_OUTAGE

TARGET = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
STOCKS = "PET.WGTSTP51.W"
CONTRACT = "toy_price"
UTC = datetime.UTC


def _monday(i: int) -> datetime.datetime:
    return datetime.datetime(2019, 1, 7, tzinfo=UTC) + datetime.timedelta(weeks=i)


def _training(moves: list[float] | None = None) -> TrainingSplit:
    """A year of weekly target and stocks values; the target's moves cycle 0.01..0.10."""
    moves = moves or [0.01 * (1 + i % 10) * (1 if i % 2 else -1) for i in range(40)]
    readings = []
    price, stocks = 3.0, 30000.0
    for i, move in enumerate([0.0, *moves]):
        price += move
        stocks += 100.0 * (1 + i % 10) * (1 if i % 3 else -1)
        at = _monday(i)
        known = (at + datetime.timedelta(days=1)).isoformat()
        readings.append({"series": TARGET, "event_time": at.isoformat(), "known_at": known,
                         "value": round(price, 4), "unit": "USD/gal"})
        readings.append({"series": STOCKS, "event_time": at.isoformat(), "known_at": known,
                         "value": stocks, "unit": "Mbbl"})
    as_of = (_monday(len(moves)) + datetime.timedelta(days=2)).isoformat()
    return TrainingSplit(path="specs/toy_price/training.json", target=TARGET,
                         first=_monday(0).date().isoformat(),
                         state={"as_of": as_of, "readings": readings, "absent": []})


def _row(week: datetime.datetime, error: float, *, predictor: str = "p1",
         ts: str = "2026-12-01T00:00:00+00:00", revision: int = 0) -> ScoredWeek:
    nxt = week + datetime.timedelta(weeks=1)
    return ScoredWeek(target=TARGET, predictor=predictor, capture="c1", week=week.isoformat(),
                      at=week.isoformat(), next_week=nxt.isoformat(), predicted=4.0 + error,
                      actual=4.0, actual_known_at=nxt.isoformat(), error=error,
                      climatology=4.0, climatology_error=0.0, skill=None, revision=revision,
                      ts=ts, contract=CONTRACT)


W1 = datetime.datetime(2026, 3, 2, tzinfo=UTC)
W2 = datetime.datetime(2026, 3, 9, tzinfo=UTC)
W3 = datetime.datetime(2026, 3, 16, tzinfo=UTC)
WEEK = datetime.timedelta(weeks=1)


def _three_rows() -> list[ScoredWeek]:
    # W1: a big miss the refinery-outage flag covers; W2: a big miss nothing covers;
    # W3: a small miss, below the training split's shock threshold.
    return [_row(W1, 0.40), _row(W2, -0.35), _row(W3, 0.02)]


def _build(rows: list[ScoredWeek], *, values: dict[str, dict[datetime.datetime, float]]
           | None = None, flags: dict[datetime.datetime, float] | None = None,
           events: list[EpisodicEvent] | None = None,
           licensed: frozenset[str] = frozenset(),
           inputs: tuple[str, ...] = (STOCKS,)) -> list[discovery.Entry]:
    training = _training()
    return discovery.worklist(
        rows, events or [], contract=CONTRACT, training=training, inputs=inputs,
        values=values or {}, flags=flags if flags is not None else {W1 + WEEK: 1.0},
        licensed=licensed)


def test_threshold_is_the_training_splits_shock_quantile() -> None:
    threshold = discovery.threshold(_training())
    assert 0.08 < threshold <= 0.10


def test_flagged_miss_is_explained_unflagged_is_not_and_small_is_not_listed() -> None:
    entries = {e.week: e for e in _build(_three_rows())}
    assert set(entries) == {W1.isoformat(), W2.isoformat()}
    first, second = entries[W1.isoformat()], entries[W2.isoformat()]
    assert first.explained and first.explained_by == (REFINERY_OUTAGE,)
    assert not second.explained and second.explained_by == ()
    assert first.sources == (discovery.ERROR_SERIES,)
    assert first.error == pytest.approx(0.40) and second.error == pytest.approx(0.35)


def test_an_input_jump_past_its_own_training_threshold_explains_a_miss() -> None:
    values = {STOCKS: {W2: 20000.0, W2 + WEEK: 25000.0}}   # 5000 Mbbl in a week
    entries = {e.week: e for e in _build(_three_rows(), values=values)}
    assert entries[W2.isoformat()].explained_by == (STOCKS,)


def test_an_ordinary_input_move_explains_nothing() -> None:
    values = {STOCKS: {W2: 20000.0, W2 + WEEK: 20050.0}}
    entries = {e.week: e for e in _build(_three_rows(), values=values)}
    assert not entries[W2.isoformat()].explained


def test_a_stale_input_baseline_does_not_explain_a_miss() -> None:
    values = {STOCKS: {W2 - 4 * WEEK: 20000.0, W2 + WEEK: 25000.0}}
    entries = {e.week: e for e in _build(_three_rows(), values=values)}
    assert not entries[W2.isoformat()].explained


def test_a_flag_outside_the_forecast_week_explains_nothing() -> None:
    entries = {e.week: e for e in _build(_three_rows(), flags={W1 - WEEK: 1.0, W2 + WEEK: 0.0})}
    assert not entries[W1.isoformat()].explained
    assert not entries[W2.isoformat()].explained


def test_only_the_latest_predictor_at_its_latest_revision_counts() -> None:
    rows = [_row(W2, 0.50, predictor="old", ts="2026-11-01T00:00:00+00:00"),
            _row(W2, 0.01), _row(W1, 0.40), _row(W1, 0.03, revision=1)]
    assert _build(rows) == []


def test_held_out_answers_cannot_move_the_threshold() -> None:
    # The threshold reads the training split only: the scored weeks (the held-out
    # answers and the errors on them) are not an argument to it, and changing them
    # changes which weeks are listed, never the bar.
    training = _training()
    before = discovery.threshold(training)
    wild = [_row(W1 + i * WEEK, 10.0 * (i + 1)) for i in range(30)]
    entries = discovery.worklist(wild, [], contract=CONTRACT, training=training,
                                 inputs=(), values={}, flags={})
    assert {e.threshold for e in entries} == {before}
    assert discovery.threshold(training) == before


def test_held_out_fixture_cannot_move_a_contracts_threshold() -> None:
    from sis.contract import CA_PRICE_WHOLESALE

    if CA_PRICE_WHOLESALE is None or CA_PRICE_WHOLESALE.training is None:
        pytest.skip("ca_price_wholesale is unavailable here")
    half = CA_PRICE_WHOLESALE.backtests[: len(CA_PRICE_WHOLESALE.backtests) // 2]
    stripped = dataclasses.replace(CA_PRICE_WHOLESALE, backtests=half)
    assert stripped.backtests != CA_PRICE_WHOLESALE.backtests
    assert discovery.contract_threshold(stripped) == \
        discovery.contract_threshold(CA_PRICE_WHOLESALE)


def _stopped(contract: str = CONTRACT, ts: str = "2026-12-02T00:00:00+00:00"
             ) -> EpisodicEvent:
    return EpisodicEvent(cycle_id=f"stop-{ts}", ts=ts, outcome=futility.FUTILE_STOPPED,
                         contract=contract, trigger_basis="b")


def test_a_futility_stop_adds_its_worst_weeks() -> None:
    rows = [_row(W1, 0.05), _row(W2, -0.06), _row(W3, 0.02),
            _row(W3 + WEEK, 0.01), _row(W3 + 2 * WEEK, 0.0)]
    assert _build(rows, flags={}) == []
    listed = _build(rows, flags={}, events=[_stopped()])
    assert [e.week for e in listed] == [W2.isoformat(), W1.isoformat(), W3.isoformat()]
    assert all(e.sources == (discovery.FUTILITY,) for e in listed)


def test_a_week_from_both_sources_is_listed_once_with_both() -> None:
    listed = {e.week: e for e in _build(_three_rows(), events=[_stopped()])}
    assert listed[W1.isoformat()].sources == (discovery.ERROR_SERIES, discovery.FUTILITY)


def test_a_reset_or_another_contracts_stop_adds_nothing() -> None:
    reset = EpisodicEvent(cycle_id="reset", ts="2026-12-03T00:00:00+00:00",
                          outcome=futility.FUTILITY_RESET, contract=CONTRACT)
    rows = [_row(W1, 0.05), _row(W2, 0.06)]
    assert _build(rows, flags={}, events=[_stopped(), reset]) == []
    assert _build(rows, flags={}, events=[_stopped("other")]) == []


def test_futility_stopped_orders_mixed_timezone_offsets_chronologically() -> None:
    # 10:00+02:00 is 08:00 UTC, earlier than 09:00+00:00 even though "10" > "09".
    stop = _stopped(ts="2026-12-02T10:00:00+02:00")
    reset = EpisodicEvent(cycle_id="reset", ts="2026-12-02T09:00:00+00:00",
                          outcome=futility.FUTILITY_RESET, contract=CONTRACT)
    assert not discovery.futility_stopped([stop, reset], CONTRACT)


def test_a_licensed_series_never_explains_nor_reaches_the_file(tmp_path: pathlib.Path) -> None:
    licensed = sorted(EIA_RULES.licensed)
    assert licensed, "EIA_RULES declares the LA spot price licensed"
    spot = licensed[0]
    values = {spot: {W2 - 6 * WEEK + i * WEEK: 2.0 + (i % 2) * 0.01 for i in range(6)}
              | {W2 + WEEK: 9.0}}
    entries = _build(_three_rows(), values=values, inputs=(STOCKS, spot),
                     licensed=EIA_RULES.licensed)
    assert all(spot not in e.explained_by for e in entries)
    path = tmp_path / "worklist.jsonl"
    discovery.write(path, entries)
    assert spot not in path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="licensed"):
        discovery.write(path, [dataclasses.replace(entries[0], explained_by=(spot,))])


def test_write_is_idempotent(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "discovery" / "worklist.jsonl"
    entries = _build(_three_rows())
    assert discovery.write(path, entries) == 2
    first = path.read_text(encoding="utf-8")
    assert discovery.write(path, entries) == 0
    assert path.read_text(encoding="utf-8") == first
    rows = [json.loads(line) for line in first.splitlines()]
    assert {r["week"] for r in rows} == {W1.isoformat(), W2.isoformat()}
    assert set(rows[0]) == {"contract", "week", "next_week", "error", "threshold",
                            "explained", "explained_by", "sources"}
    assert discovery.read(path) == sorted(entries, key=lambda e: e.week)


def test_write_deduplicates_duplicate_entries_in_the_same_batch(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "worklist.jsonl"
    entry = _build(_three_rows())[0]
    assert discovery.write(path, [entry, entry]) == 1
    assert len(discovery.read(path)) == 1


def test_run_does_not_write_worklist_for_a_licensed_target(tmp_path: pathlib.Path) -> None:
    licensed = sorted(EIA_RULES.licensed)
    assert licensed
    spot = licensed[0]
    training = dataclasses.replace(
        _training(),
        target=spot,
        state={
            **_training().state,
            "readings": [
                {**r, "series": spot} if r["series"] == TARGET else r
                for r in _training().state["readings"]
            ],
        },
    )
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    store.append_scored([dataclasses.replace(r, target=spot) for r in _three_rows()])
    path = tmp_path / "worklist.jsonl"
    summary = discovery.run(CONTRACT, training, store=store, history_dir=tmp_path / "h",
                            eia_trace=tmp_path / "missing.jsonl",
                            events_trace=tmp_path / "missing_events.jsonl", path=path,
                            inputs=(STOCKS,))
    assert summary.listed == 2
    assert not summary.public
    assert summary.new == 0
    assert not path.exists()
    assert W2.date().isoformat() not in discovery.describe(summary)


def test_discovery_module_is_strict_tier() -> None:
    assert policy.classify("sis/discovery.py") is policy.ChangeTier.STRICT


def test_the_module_reads_local_files_only() -> None:
    tree = ast.parse(pathlib.Path(discovery.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = {"socket", "http", "urllib", "requests", "httpx", "boto3", "sis.llm",
              "sis.ports", "sis.adapters", "sis.proposer"}
    assert not {name for name in imported
                if name in banned or name.split(".")[0] in {"http", "urllib"}}


def test_run_reads_the_store_and_traces_and_prints_a_summary(
        tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    store.append_scored(_three_rows())
    path = tmp_path / "worklist.jsonl"
    summary = discovery.run(CONTRACT, _training(), store=store, history_dir=tmp_path / "h",
                            eia_trace=tmp_path / "missing.jsonl",
                            events_trace=tmp_path / "missing_events.jsonl", path=path,
                            inputs=(STOCKS,))
    assert summary.listed == 2 and summary.unexplained == 2 and summary.new == 2
    text = discovery.describe(summary)
    assert "2 week(s) to explain" in text and W2.date().isoformat() in text
    again = discovery.run(CONTRACT, _training(), store=store, history_dir=tmp_path / "h",
                          eia_trace=tmp_path / "missing.jsonl",
                          events_trace=tmp_path / "missing_events.jsonl", path=path,
                          inputs=(STOCKS,))
    assert again.new == 0


def test_cli_refuses_a_contract_without_a_training_split(
        capsys: pytest.CaptureFixture[str]) -> None:
    assert discovery.main(["worklist", "--contract", "roman"]) == 2
    assert "training split" in capsys.readouterr().err


def test_explaining_inputs_leave_out_the_target_its_parts_and_licensed_series() -> None:
    from sis.contract import CA_PRICE_WHOLESALE

    if CA_PRICE_WHOLESALE is None or CA_PRICE_WHOLESALE.training is None:
        pytest.skip("ca_price_wholesale is unavailable here")
    chosen = discovery.explaining_inputs(CA_PRICE_WHOLESALE.name, CA_PRICE_WHOLESALE.training,
                                         licensed=EIA_RULES.licensed)
    assert TARGET not in chosen and STOCKS in chosen
    assert not set(chosen) & EIA_RULES.licensed
    assert not any("Y05LA" in s or "Y05SF" in s for s in chosen)
