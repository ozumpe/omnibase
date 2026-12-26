"""Tests for the episodic store (port + backends). No Ray, no network."""

import pathlib

import pytest

from sis.episodic import (
    DuckDBEpisodicStore,
    EpisodicEvent,
    JsonlEpisodicStore,
    NullEpisodicStore,
    event_from_cycle_result,
    gate_from_reason,
    get_episodic_store,
    summarize,
)


def _ev(outcome: str, **kw: object) -> EpisodicEvent:
    return EpisodicEvent(cycle_id=EpisodicEvent.new_cycle_id(), ts="2026-01-01T00:00:00",
                         outcome=outcome, **kw)  # type: ignore[arg-type]


def test_jsonl_round_trip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = JsonlEpisodicStore(tmp_path / "ep.jsonl")
    store.append(_ev("verified_awaiting_human_merge", cost_usd=0.0, baseline_latency=0.1,
                      candidate_latency=0.01, improvement_pct=90.0))
    store.append(_ev("rolled_back", reject_gate="mypy", reject_reason="mypy --strict failed"))
    events = store.events()
    assert [e.outcome for e in events] == ["verified_awaiting_human_merge", "rolled_back"]
    assert events[1].reject_gate == "mypy"


def test_jsonl_skips_malformed_and_legacy_lines(tmp_path) -> None:  # type: ignore[no-untyped-def]
    p = tmp_path / "ep.jsonl"
    p.write_text('{"not":"an event"}\nnot json\n', encoding="utf-8")
    store = JsonlEpisodicStore(p)
    # legacy/extra keys ignored; non-JSON skipped — must not crash.
    assert all(isinstance(e, EpisodicEvent) for e in store.events())


def test_jsonl_state_round_trip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # L9: latest-wins key/value state persists next to the event log and reads back.
    store = JsonlEpisodicStore(tmp_path / "ep.jsonl")
    assert store.load_state("ceo") is None
    store.save_state("ceo", {"spent_usd": 0.5, "tripped": False})
    store.save_state("ceo", {"spent_usd": 1.5, "tripped": True})  # latest wins
    assert store.load_state("ceo") == {"spent_usd": 1.5, "tripped": True}
    # A second store on the same path sees it (survives a "restart").
    assert JsonlEpisodicStore(tmp_path / "ep.jsonl").load_state("ceo")["tripped"] is True


def test_duckdb_state_round_trip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    pytest.importorskip("duckdb")
    store = DuckDBEpisodicStore(tmp_path / "ep.duckdb")
    assert store.load_state("ceo") is None
    store.save_state("ceo", {"spent_usd": 0.5})
    store.save_state("ceo", {"spent_usd": 2.0})  # upsert, latest wins
    assert store.load_state("ceo") == {"spent_usd": 2.0}


def test_null_store_state_is_noop() -> None:
    store = NullEpisodicStore()
    store.save_state("ceo", {"spent_usd": 9.9})
    assert store.load_state("ceo") is None


def test_summary_rollups() -> None:
    events = [
        _ev("verified_awaiting_human_merge", cost_usd=2.0),
        _ev("verified_awaiting_human_merge", cost_usd=2.0),
        _ev("rolled_back", reject_gate="benchmark"),
        _ev("rolled_back", reject_gate="mypy"),
    ]
    s = summarize(events)
    assert s["total"] == 4
    assert s["accepted"] == 2
    assert s["by_outcome"]["rolled_back"] == 2
    assert s["rejected_by_gate"] == {"benchmark": 1, "mypy": 1}
    assert s["total_cost_usd"] == 4.0
    assert s["cost_per_accepted_usd"] == 2.0


def test_null_store_is_noop() -> None:
    store = NullEpisodicStore()
    store.append(_ev("rolled_back"))
    assert store.events() == []
    assert store.summary()["total"] == 0


def test_factory_selects_backend(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_EPISODIC_STORE", "none")
    assert isinstance(get_episodic_store(), NullEpisodicStore)
    monkeypatch.setenv("SIS_EPISODIC_STORE", "jsonl")
    assert isinstance(get_episodic_store(), JsonlEpisodicStore)
    assert isinstance(get_episodic_store("none"), NullEpisodicStore)  # explicit arg wins


def test_gate_from_reason() -> None:
    assert gate_from_reason("mypy --strict failed") == "mypy"
    assert gate_from_reason("pytest failed") == "pytest"
    assert gate_from_reason("correctness mismatch (...)") == "correctness"
    assert gate_from_reason("no improvement: ...") == "benchmark"
    assert gate_from_reason("no change: candidate is identical to the baseline") == "noop"
    assert gate_from_reason("Policy blocked: ...") == "policy"
    assert gate_from_reason("gauntlet sandbox timed out after 2s") == "timeout"
    # L12: a gate-timeout reason names the gate ("mypy gate timed out") — the
    # timeout check must win over the "mypy"/"pytest" substring checks.
    assert gate_from_reason("mypy gate timed out") == "timeout"
    assert gate_from_reason("pytest gate timed out") == "timeout"
    assert gate_from_reason("benchmark gate timed out") == "timeout"
    # A harness fault names the gate it could not run, so — like a timeout — it
    # must win over the gate-name substring checks, or "the suite is missing"
    # is counted in the analytics as "candidates keep failing pytest".
    assert gate_from_reason(
        "harness: contract acceptance tests missing at specs/x/tests.py "
        "— the pytest gate cannot run"
    ) == "harness"
    assert gate_from_reason(None) is None


@pytest.mark.parametrize(("reason", "gate"), [
    ("acceptance tests failed: AssertionError: the request timed out", "acceptance"),
    ("invariant violated in sandbox (seed 7): raised TimeoutError: timeout", "invariant"),
    ("backtest failed: 2022-09-05: the model timed out on its own", "backtest"),
    ("correctness mismatch (input 4: 'timed out' != 7)", "correctness"),
])
def test_a_candidates_own_words_do_not_make_a_timeout(reason: str, gate: str) -> None:
    # L27 (OMNI-73): a reason quotes what the candidate raised or returned, so
    # "timed out" anywhere in it is the candidate's text. Only the harness's own
    # reasons, which start with it, are timeouts.
    assert gate_from_reason(reason) == gate


def test_gate_from_reason_for_the_canarys_own_gates() -> None:
    # evaluate_canary's four reasons (sis/canary.py), each named distinctly
    # from its offline analogue -- OMNI-14 -- so rejected_by_gate can tell
    # whether the sandbox or live traffic caught a rejection.
    assert gate_from_reason(
        "insufficient evidence: 42 observations, need 100 "
        "(a percentile over a handful of requests is not a measurement)"
    ) == "canary_evidence"
    assert gate_from_reason(
        "invariant violated: sorted_permutation (3 of 100 checks failed)"
    ) == "canary_invariant"
    assert gate_from_reason(
        "response disagreement: 12 of 12 sampled requests got a different "
        "answer from the candidate"
    ) == "canary_disagreement"
    assert gate_from_reason(
        "live p95 regression: candidate 0.001234s vs baseline 0.000987s "
        "(need <= 0.001086s)"
    ) == "canary_regression"
    # A SHADOW window missing its baseline is a harness fault, not a candidate
    # verdict -- it already matches the existing "harness:" prefix and must
    # keep doing so rather than needing a fifth canary-specific branch.
    assert gate_from_reason(
        "harness: SHADOW mode sample is missing its baseline_response — "
        "the shadow dispatcher recorded only one side"
    ) == "harness"


def test_event_from_cycle_result_maps_fields() -> None:
    ev = event_from_cycle_result(
        {"status": "verified_awaiting_human_merge", "spec_id": "PAGE-2",
         "story_id": "STORY-3", "pr_id": "PR-2", "candidate_sha": "abc123def456",
         "baseline_latency": 0.0004, "candidate_latency": 0.00002},
        cost_usd=0.0, proposer="stub")
    assert ev.outcome == "verified_awaiting_human_merge"
    assert ev.gauntlet_passed is True
    assert ev.candidate_sha == "abc123def456"
    assert ev.improvement_pct == 95.0  # (1 - 0.00002/0.0004) * 100

    rej = event_from_cycle_result(
        {"status": "rolled_back", "reason": "mypy --strict failed"}, cost_usd=0.0)
    assert rej.gauntlet_passed is False
    assert rej.reject_gate == "mypy"


def test_duckdb_backend_parity(tmp_path) -> None:  # type: ignore[no-untyped-def]
    pytest.importorskip("duckdb")  # only runs when the analytics extra is installed
    store = DuckDBEpisodicStore(tmp_path / "ep.duckdb")
    store.append(_ev("verified_awaiting_human_merge", cost_usd=2.0))
    store.append(_ev("rolled_back", reject_gate="benchmark"))
    assert [e.outcome for e in store.events()] == [
        "verified_awaiting_human_merge", "rolled_back"]
    # Same rollup shape/values as the JSONL/pure path.
    assert store.summary()["accepted"] == 1
    assert store.summary()["rejected_by_gate"] == {"benchmark": 1}
    # Ad-hoc SQL works.
    assert store.sql("SELECT count(*) FROM episodes")[0][0] == 2


# --- OMNI-121: every event names the contract it ran against ---------------------


def test_an_event_records_its_contract() -> None:
    event = event_from_cycle_result({"status": "rolled_back", "contract": "sort"})
    assert event.contract == "sort"
    assert event_from_cycle_result({"status": "paused"}).contract is None


def test_an_old_jsonl_row_without_a_contract_still_loads(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The first AWS run's log (2026-09-27) predates the field.
    path = tmp_path / "ep.jsonl"
    path.write_text('{"cycle_id": "ce5bb3a707ac", "ts": "2026-09-26T23:58:38", '
                    '"outcome": "rolled_back", "cost_usd": 0.04}\n', encoding="utf-8")
    (event,) = JsonlEpisodicStore(path).events()
    assert event.contract is None and event.outcome == "rolled_back"


def test_a_duckdb_file_from_before_a_field_existed_keeps_accepting_rows(tmp_path) -> None:  # type: ignore[no-untyped-def]
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "ep.duckdb"
    old = duckdb.connect(str(path))
    old.execute("CREATE TABLE episodes (cycle_id VARCHAR, ts VARCHAR, outcome VARCHAR, "
                "proposer VARCHAR, model VARCHAR, spec_id VARCHAR, story_id VARCHAR, "
                "pr_id VARCHAR, candidate_sha VARCHAR, gauntlet_passed BOOLEAN, "
                "reject_gate VARCHAR, reject_reason VARCHAR, baseline_latency DOUBLE, "
                "candidate_latency DOUBLE, improvement_pct DOUBLE, cost_usd DOUBLE)")
    old.execute("INSERT INTO episodes (cycle_id, ts, outcome, cost_usd) "
                "VALUES ('old', '2026-09-26', 'rolled_back', 0.04)")
    old.close()
    store = DuckDBEpisodicStore(path)
    store.append(_ev("rolled_back", contract="sort"))
    by_id = {e.cycle_id: e for e in store.events()}
    assert by_id["old"].contract is None
    assert [e.contract for e in store.events() if e.cycle_id != "old"] == ["sort"]


# --- OMNI-220: the proposer's token counts are on the record ---------------------


def test_an_event_records_the_calls_token_counts() -> None:
    usage = {"input_tokens": 5210, "output_tokens": 7570, "cache_creation_tokens": 1200,
             "cache_read_tokens": 300, "output_limit": 8000, "stop_reason": "end_turn"}
    event = event_from_cycle_result({"status": "rolled_back", "usage": usage})
    assert (event.input_tokens, event.output_tokens, event.output_limit) == (5210, 7570, 8000)
    assert (event.cache_creation_tokens, event.cache_read_tokens) == (1200, 300)
    assert event.stop_reason == "end_turn"
    none = event_from_cycle_result({"status": "paused"})
    assert none.output_tokens is None and none.stop_reason is None


def test_an_event_records_the_last_turn_beside_the_total(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # OMNI-347 (L102): the total of a workbench proposal sat next to one call's limit.
    usage = {"output_tokens": 25155, "output_limit": 16000, "turns": 5,
             "last_output_tokens": 7100, "last_output_limit": 8000}
    event = event_from_cycle_result({"status": "rolled_back", "usage": usage})
    assert (event.output_tokens, event.output_limit) == (25155, 16000)
    assert (event.turns, event.last_output_tokens, event.last_output_limit) == (5, 7100, 8000)
    store = JsonlEpisodicStore(tmp_path / "ep.jsonl")
    store.append(event)
    assert [e.turns for e in store.events()] == [5]
    one_call = event_from_cycle_result({"status": "rolled_back",
                                        "usage": {"output_tokens": 7570, "output_limit": 8000}})
    assert one_call.turns is None and one_call.last_output_tokens is None


def test_a_rejection_records_the_baseline_it_was_judged_against(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # OMNI-189: with candidate_sha, what a later run on a new box matches on.
    event = event_from_cycle_result({"status": "rolled_back", "candidate_sha": "c1",
                                     "baseline_sha": "b1", "reason": "acceptance tests failed"})
    assert (event.candidate_sha, event.baseline_sha) == ("c1", "b1")
    assert event_from_cycle_result({"status": "paused"}).baseline_sha is None
    store = JsonlEpisodicStore(tmp_path / "ep.jsonl")
    store.append(event)
    assert [e.baseline_sha for e in store.events()] == ["b1"]


def test_a_count_that_is_not_a_whole_number_is_not_recorded() -> None:
    event = event_from_cycle_result(
        {"status": "rolled_back", "usage": {"output_tokens": "7570", "input_tokens": True}})
    assert event.output_tokens is None and event.input_tokens is None


def test_an_old_jsonl_row_without_token_counts_still_loads(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "ep.jsonl"
    path.write_text('{"cycle_id": "a1", "ts": "2026-11-13T15:40:00", "outcome": "rolled_back", '
                    '"cost_usd": 0.4, "contract": "ca_price_wholesale"}\n', encoding="utf-8")
    (event,) = JsonlEpisodicStore(path).events()
    assert event.output_tokens is None and event.output_limit is None
    store = JsonlEpisodicStore(path)
    store.append(_ev("rolled_back", output_tokens=7570, output_limit=8000))
    assert [e.output_tokens for e in store.events()] == [None, 7570]


def test_a_duckdb_file_without_token_columns_gets_them(tmp_path) -> None:  # type: ignore[no-untyped-def]
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "ep.duckdb"
    old = duckdb.connect(str(path))
    old.execute("CREATE TABLE episodes (cycle_id VARCHAR, ts VARCHAR, outcome VARCHAR, "
                "cost_usd DOUBLE, contract VARCHAR)")
    old.execute("INSERT INTO episodes VALUES ('old', '2026-11-13', 'rolled_back', 0.4, 'x')")
    old.close()
    store = DuckDBEpisodicStore(path)
    store.append(_ev("rolled_back", output_tokens=7570, stop_reason="max_tokens"))
    by_id = {e.cycle_id: e for e in store.events()}
    assert by_id["old"].output_tokens is None
    new = next(e for e in store.events() if e.cycle_id != "old")
    assert (new.output_tokens, new.stop_reason) == (7570, "max_tokens")


def test_a_second_process_can_use_the_duckdb_store_beside_a_running_one(
        tmp_path: pathlib.Path) -> None:
    # OMNI-271: the store held its connection for life, so `sis.admin` beside
    # a running loop failed on DuckDB's file lock, and each store leaked one.
    pytest.importorskip("duckdb")
    import subprocess
    import sys

    from sis.paths import PROJECT_ROOT

    path = tmp_path / "ep.duckdb"
    held = DuckDBEpisodicStore(path)         # the loop's store, alive the whole time
    held.save_state("brakes", {"version": 1})
    other = subprocess.run(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from sis.episodic import DuckDBEpisodicStore; "
         "s = DuckDBEpisodicStore(Path(sys.argv[1])); "
         "print(s.load_state('brakes')); s.save_state('admin', {'version': 1})",
         str(path)],
        cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60)
    assert other.returncode == 0, other.stderr[-600:]
    assert "'version': 1" in other.stdout
    assert held.load_state("admin") == {"version": 1}


def test_duckdb_events_sharing_a_timestamp_come_back_in_the_order_written(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # OMNI-300 (M63): ordered by ts alone, records written in the same instant
    # (a retrain's start and its cycle, a batch replayed by one clock) came
    # back in whatever order DuckDB chose. The jsonl store keeps file order.
    pytest.importorskip("duckdb")
    store = DuckDBEpisodicStore(tmp_path / "ep.duckdb")
    ts = "2026-12-18T00:00:00+00:00"
    ids = [f"c{n:02d}" for n in range(40)]
    import random

    for cycle in random.Random(7).sample(ids, len(ids)):
        store.append(EpisodicEvent(cycle_id=cycle, ts=ts, outcome="no_change"))
    written = [e.cycle_id for e in store.events()]
    again = [e.cycle_id for e in DuckDBEpisodicStore(tmp_path / "ep.duckdb").events()]
    jsonl = JsonlEpisodicStore(tmp_path / "ep.jsonl")
    for cycle in written:
        jsonl.append(EpisodicEvent(cycle_id=cycle, ts=ts, outcome="no_change"))
    assert written == again == [e.cycle_id for e in jsonl.events()]
    assert written == random.Random(7).sample(ids, len(ids))

