"""The landing page's door (OMNI-229): only public series, no gate reasons, named fields only."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from sis.episodic import ScoredWeek
from sis.modelled_actors import CALIFORNIA
from sis.paths import PROJECT_ROOT
from sis.site_export import (
    LICENSED_SERIES,
    PROBLEMS,
    ExportRefused,
    RunFolder,
    check_public,
    cost,
    live_record,
    page_data,
    runs,
    tried,
    weeks,
)

LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
ATTEMPT = {"ts", "problem", "verdict", "kind", "why", "cost_usd", "pr", "model", "count"}
SITE_DATA = PROJECT_ROOT / "site" / "data" / "site.json"


def _row(week: str, next_week: str, predicted: float, actual: float | None, *,
         target: str = CALIFORNIA, predictor: str = "abc", revision: int = 0,
         ts: str = "2026-11-27T00:00:00+00:00",
         contract: str = "ca_price_wholesale") -> ScoredWeek:
    return ScoredWeek(target=target, predictor=predictor, capture="c", week=week, at=week,
                      next_week=next_week, predicted=predicted, actual=actual,
                      actual_known_at=None, error=None, climatology=None,
                      climatology_error=None, skill=None, revision=revision, ts=ts,
                      contract=contract)


def _page(records: list[dict[str, Any]], series: list[ScoredWeek] | None = None) -> dict[str, Any]:
    return page_data(folders=[RunFolder("20261121-0647", records)], series=series or [],
                     contract="ca_price_wholesale", target=CALIFORNIA, budget_usd=2.5,
                     generated_at="2026-11-27T00:00:00+00:00",
                     repo_url="https://example.invalid/r",
                     test_repo_url="https://example.invalid/t")


def test_la_spot_is_licensed() -> None:
    assert LA_SPOT in LICENSED_SERIES
    assert CALIFORNIA not in LICENSED_SERIES


def test_a_licensed_target_is_refused() -> None:
    with pytest.raises(ExportRefused, match="not a public series"):
        weeks([_row("2026-11-02", "2026-11-09", 2.7, 2.8, target=LA_SPOT)], target=LA_SPOT)


def test_page_data_naming_a_licensed_series_is_refused() -> None:
    with pytest.raises(ExportRefused, match="licensed"):
        check_public({"note": f"made from {LA_SPOT}"})


def test_persistence_is_the_week_before_and_the_latest_revision_wins() -> None:
    series = [
        _row("2026-11-02", "2026-11-09", 4.60, 4.70),
        _row("2026-11-09", "2026-11-16", 4.72, 4.75),
        _row("2026-11-09", "2026-11-16", 4.72, 4.74, revision=1),
    ]
    shown = weeks(series, target=CALIFORNIA)
    assert [w.week for w in shown] == ["2026-11-02", "2026-11-09"]
    assert shown[0].baseline is None
    assert shown[1].baseline == 4.70 and shown[1].actual == 4.74
    assert shown[1].beat_baseline is True


def test_only_the_latest_predictor_is_shown_by_default() -> None:
    series = [_row("2026-11-02", "2026-11-09", 1.0, 4.70, predictor="old", ts="2026-11-01"),
              _row("2026-11-02", "2026-11-09", 4.69, 4.70, predictor="new", ts="2026-11-27")]
    assert [w.predicted for w in weeks(series, target=CALIFORNIA)] == [4.69]


def test_a_week_the_predictor_failed_is_not_shown() -> None:
    # OMNI-265: the series keeps failed weeks; the page has no forecast to show.
    from dataclasses import replace

    failed = replace(_row("2026-11-09", "2026-11-16", 0.0, 4.6), predicted=None,
                     note="the predictor failed: boom")
    shown = weeks([_row("2026-11-02", "2026-11-09", 4.5, 4.55), failed], target=CALIFORNIA)
    assert [w.week for w in shown] == ["2026-11-02"]


def test_only_weeks_after_the_merge_are_live() -> None:
    series = [
        _row("2026-11-09T00:00:00-05:00", "2026-11-16T00:00:00-05:00", 4.74, 4.75),
        _row("2026-11-16T00:00:00-05:00", "2026-11-23T00:00:00-05:00", 4.79, 4.80),
        _row("2026-11-23T00:00:00-05:00", "2026-11-30T00:00:00-05:00", 4.90, 4.86),
        _row("2026-11-30T00:00:00-05:00", "2026-12-07T00:00:00-05:00", 4.99, 4.87),
        _row("2026-12-07T00:00:00-05:00", "2026-12-14T00:00:00-05:00", 4.85, None),
    ]
    shown = weeks(series, target=CALIFORNIA, merged_at="2026-11-21T06:54:08+00:00")
    assert [w.live for w in shown] == [False, False, True, True, True]
    # 4.90 beat 4.80 for 4.86; 4.99 lost to 4.86 for 4.87; the last is not judged.
    assert live_record(shown) == {"judged": 2, "beat": 1, "error_usd": 0.08,
                                  "baseline_error_usd": 0.035}
    assert live_record(weeks(series, target=CALIFORNIA))["judged"] == 0


def test_a_published_price_fills_a_baseline_no_row_holds() -> None:
    series = [_row("2026-11-23T00:00:00-05:00", "2026-11-30T00:00:00-05:00", 5.21, 5.19)]
    shown = weeks(series, target=CALIFORNIA, prices={"2026-11-23": 5.27})
    assert shown[0].baseline == 5.27 and shown[0].beat_baseline is True


def test_a_rejection_shows_its_gate_never_its_reason() -> None:
    reason = 'backtest failed — {"candidate_mae": 0.123456, "baseline_mae": 0.130001}'
    shown = tried([{"outcome": "rolled_back", "reject_gate": "backtest",
                    "reject_reason": reason, "cost_usd": 0.2, "contract": "ca_price_wholesale",
                    "ts": "t", "model": "secret-model", "output_tokens": 9}])
    text = json.dumps(shown)
    assert "0.123456" not in text and "0.130001" not in text and "mae" not in text
    assert shown[0]["verdict"] == "rejected"
    assert "baseline" in shown[0]["why"]
    assert "secret-model" not in text   # only a model this repository prices is named
    assert set(shown[0]) == ATTEMPT


def test_an_unknown_gate_gets_a_generic_sentence() -> None:
    shown = tried([{"outcome": "rolled_back", "reject_gate": "new_gate",
                    "reject_reason": "error 0.42", "ts": "t"}])
    assert shown[0]["why"] == "A gate stopped it."


def test_cost_per_accepted_improvement() -> None:
    records = [{"outcome": "rolled_back", "cost_usd": 0.25},
               {"outcome": "verified_awaiting_human_merge", "cost_usd": 0.35}]
    assert cost(records, budget_usd=2.5) == {"spent_usd": 0.6, "budget_usd": 2.5,
                                             "accepted": 1, "per_accepted_usd": 0.6}
    assert cost(records[:1], budget_usd=2.5)["per_accepted_usd"] is None


def test_a_contract_without_a_plain_question_is_refused() -> None:
    with pytest.raises(ExportRefused, match="no plain question"):
        page_data(folders=[], series=[], contract="sort", target=CALIFORNIA, budget_usd=1,
                  generated_at="", repo_url="", test_repo_url="")


def test_every_contracts_attempts_are_shown_but_an_unknown_ones_name_is_not() -> None:
    data = _page([{"cycle_id": "a", "outcome": "rolled_back", "reject_gate": "benchmark",
                   "contract": "sort", "cost_usd": 1.0, "ts": "t"},
                  {"cycle_id": "b", "outcome": "rolled_back", "reject_gate": "benchmark",
                   "contract": "unannounced_contract", "cost_usd": 0.5, "ts": "t"}])
    assert [a["problem"] for a in data["runs"][0]["attempts"]] == [PROBLEMS["sort"],
                                                                  "Another problem"]
    assert "unannounced" not in json.dumps(data)
    assert data["cost"]["spent_usd"] == 1.5 and data["totals"]["ideas"] == 2


def _cycle(cycle: str, outcome: str = "rolled_back", **more: Any) -> dict[str, Any]:
    return {"cycle_id": cycle, "outcome": outcome, "ts": f"2026-09-29T0{cycle}:00:00+00:00",
            "contract": "sort", "cost_usd": 0.1, "reject_gate": "benchmark", **more}


def test_a_cycle_a_later_folder_holds_again_counts_once() -> None:
    # The early boxes kept their log between runs, so each folder held the last one's too.
    shown, records = runs([
        RunFolder("20260929-2230", [_cycle("1"), _cycle("2")]),
        RunFolder("20260929-2218", [_cycle("1")], log="[sis] running v0.3.3 (abc)\n"),
        RunFolder("20260929-2238", [_cycle("1"), _cycle("2")]),
    ])
    assert [len(run["attempts"]) for run in shown] == [1, 1]
    assert [run["release"] for run in shown] == ["v0.3.3", None]
    assert len(records) == 2


def test_a_quiet_run_is_shown_and_an_empty_folder_is_not() -> None:
    quiet = "[loop] stopped after 0 cycle(s): no further work; spent $0.0000 of $2.50\n"
    crashed = "[loop] stopped after 0 cycle(s): interrupted (Ctrl-C); spent $0.0000 of $2.50\n"
    carried = f"[sis] running v0.10.2 (aaa)\n{quiet}[sis] running v0.11.0 (bbb)\n{crashed}"
    shown, _ = runs([RunFolder("20261210-2005", [], log=quiet),
                     RunFolder("20261217-2005", [], log=crashed),
                     RunFolder("20261218-2005", [], log=carried),
                     RunFolder("not-a-run", [], log=quiet)])
    assert [(run["ts"], run["quiet"]) for run in shown] == [("2026-12-10T20:05:00+00:00", True)]


def test_no_line_of_a_log_reaches_the_page() -> None:
    log = ("[sis] running v0.12.0 (4ac426c)\n[scheduled] key from the secret ends ...kwAA\n"
           "[loop] stopped after 0 cycle(s): no further work; LA spot 2.345\n")
    text = json.dumps(runs([RunFolder("20261210-2005", [], log=log)])[0])
    assert "v0.12.0" in text
    assert "kwAA" not in text and "2.345" not in text and "4ac426c" not in text


def test_checks_that_repeat_become_one_row() -> None:
    built = {"outcome": "no_gain", "reject_gate": "built", "contract": "roman"}
    shown = tried([{**built, "ts": "1"}, {**built, "ts": "2"}, {**built, "ts": "3"},
                   _cycle("4"), _cycle("5")])
    assert [(a["kind"], a["count"]) for a in shown] == [("check", 3), ("reject", 1),
                                                       ("reject", 1)]


def test_a_candidate_never_judged_is_shown_with_what_it_cost() -> None:
    # Review of PR 348: hidden, its cost was in the run's total but in no row.
    rows = tried([
        {"outcome": "verified_awaiting_human_merge", "ts": "2027-01-01", "cost_usd": 0.7},
        {"outcome": "not_judged", "ts": "2027-01-01", "cost_usd": 0.4},
        {"outcome": "passed_on_staged", "ts": "2027-01-01", "cost_usd": 0.5}])
    assert [(r["kind"], r["cost_usd"]) for r in rows] == [
        ("pass", 0.7), ("check", 0.4), ("pass", 0.5)]


def test_the_committed_page_data_is_public() -> None:
    data = json.loads(SITE_DATA.read_text(encoding="utf-8"))
    check_public(data)
    assert set(data) == set(_page([]))
    assert len(data["runs"]) >= 22
    for item in (a for run in data["runs"] for a in run["attempts"]):
        assert set(item) == ATTEMPT


def test_the_page_reads_only_its_own_data_file() -> None:
    script = (PROJECT_ROOT / "site" / "app.js").read_text(encoding="utf-8")
    assert 'fetch("data/site.json"' in script
    assert "innerHTML" not in script


def _mirror(root: pathlib.Path) -> pathlib.Path:
    run = root / "runs" / "20261121-0647"
    run.mkdir(parents=True)
    (run / "episodic.jsonl").write_text(json.dumps(
        {"cycle_id": "c", "outcome": "verified_awaiting_human_merge", "pr_id": "24",
         "contract": "ca_price_wholesale", "cost_usd": 0.35,
         "ts": "2026-11-21T06:50:05+00:00"}) + "\n", encoding="utf-8")
    return root


def test_the_export_script_writes_what_page_data_builds(tmp_path: pathlib.Path) -> None:
    import scripts.export_site_data as export

    out = tmp_path / "site.json"
    assert export.main(["--local", str(_mirror(tmp_path / "b")), "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["runs"][0]["attempts"][0]["pr"] == "24" and data["cost"]["accepted"] == 1


def test_a_page_with_fewer_runs_than_the_last_is_refused(tmp_path: pathlib.Path) -> None:
    import scripts.export_site_data as export

    out = tmp_path / "site.json"
    out.write_text(json.dumps({"runs": [{}, {}]}), encoding="utf-8")
    assert export.main(["--local", str(_mirror(tmp_path / "b")), "--out", str(out)]) == 1
    assert export.main(["--local", str(tmp_path / "empty"), "--out", str(out)]) == 1
    assert json.loads(out.read_text(encoding="utf-8")) == {"runs": [{}, {}]}


def test_the_export_reads_only_what_its_role_may(tmp_path: pathlib.Path) -> None:
    import io
    import re

    import scripts.export_site_data as export

    held = ["runs/20261225-2005/episodic.jsonl", "runs/20261225-2005/loop.log",
            "runs/20261225-2005/llm_calls.jsonl", "runs/20261225-2005/run.json"]
    asked: list[str] = []

    class Client:
        def get_paginator(self, _: str) -> Client:
            return self

        def paginate(self, **_: str) -> list[dict[str, Any]]:
            return [{"Contents": [{"Key": key} for key in held]}]

        def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
            asked.append(Key)
            return {"Body": io.BytesIO(b"")}

    export.fetch(Client(), "bucket", tmp_path)
    assert sorted(asked) == [held[0], held[1], export.SERIES_KEY]
    role = (PROJECT_ROOT / "infra" / "aws" / "site.tf").read_text(encoding="utf-8")
    granted = set(re.findall(r'artifacts\.arn\}/([^"]+)"', role))
    assert granted == {f"runs/*/{name}" for name in export.RUN_FILES} | {export.SERIES_KEY}
    assert set(re.findall(r'Action\s+= "(s3:[^"]+)"', role)) == {"s3:ListBucket", "s3:GetObject"}


def test_the_runner_scores_the_contract_the_page_shows() -> None:
    import scripts.aws_scheduled_run as runner
    import scripts.export_site_data as export

    assert f'default="{runner.SITE_CONTRACT}"' in pathlib.Path(export.__file__).read_text(
        encoding="utf-8")
    own = runner.trace_lines("20261231T200000Z", runner.SITE_CONTRACT)
    other = runner.trace_lines("20261231T200000Z", "ca_price_wholesale_dist")
    call = f"scripts/score_capture.py --contract {runner.SITE_CONTRACT}"
    assert call not in own
    assert other.index("\n  capture_trace\n") < other.index(call) < other.index("\n  keep_series\n")


def _rejected_gates() -> set[str]:
    """Every gate name the gauntlet records on a rejection, read from its source."""
    import re

    source = (PROJECT_ROOT / "sis" / "gauntlet.py").read_text(encoding="utf-8")
    return set(re.findall(r'_reject\(\s*"([a-z_]+)"', source)) - {"harness"}


def test_every_gate_the_gauntlet_records_has_its_own_sentence() -> None:
    # OMNI-270: the sentences were keyed "syntax", "invariants" and
    # "differential", names no record carries (the log writes "ast",
    # "invariant" and "correctness"), so those rejections read "A gate stopped it."
    from sis.site_export import _GATE_SENTENCES

    gates = _rejected_gates()
    assert {"ast", "invariant", "correctness", "backtest"} <= gates
    assert sorted(gates - set(_GATE_SENTENCES)) == []
    assert not {"syntax", "invariants", "differential"} & set(_GATE_SENTENCES)
    shown = tried([{"outcome": "rolled_back", "reject_gate": gate, "ts": "t"}
                   for gate in ("ast", "invariant", "correctness")])
    assert [row["why"] for row in shown] == ["The code did not parse.",
                                             "It broke a rule every answer must keep.",
                                             "Its answers differed from the reference."]


def test_the_scoreboard_shows_only_the_pages_own_contract() -> None:
    # OMNI-270: rows scored for another contract's predictor were mixed into
    # this page's scoreboard; the latest one scored even chose the predictor.
    ours = [_row("2026-11-02", "2026-11-09", 4.69, 4.70, contract="ca_price_wholesale")]
    theirs = [_row("2026-11-02", "2026-11-09", 9.99, 4.70, predictor="other",
                   ts="2026-11-28", contract="ca_price_persistence")]
    data = _page([], ours + theirs)
    assert [w["predicted"] for w in data["scoreboard"]["weeks"]] == [4.69]
    assert [w.predicted for w in weeks(ours + theirs, target=CALIFORNIA,
                                       contract="ca_price_persistence")] == [9.99]


# --- OMNI-303 (M66) -------------------------------------------------------------------


def test_an_accepted_improvement_is_one_pull_request_not_every_step_or_record() -> None:
    # A feature's steps are committed to its branch and become one PR; a PR a
    # human then merged is one improvement, not two; one a human closed
    # without merging is none. Counting records made $0.90 look like $0.18.
    records = [
        {"outcome": "feature_step", "cost_usd": 0.10},
        {"outcome": "feature_step", "cost_usd": 0.10},
        {"outcome": "verified_awaiting_human_merge", "pr_id": "24", "cost_usd": 0.30},
        {"outcome": "human_merged", "pr_id": "24", "cost_usd": 0.0},
        {"outcome": "verified_awaiting_human_merge", "pr_id": "25", "cost_usd": 0.40},
        {"outcome": "human_declined", "pr_id": "25", "cost_usd": 0.0},
    ]
    assert cost(records, budget_usd=2.5) == {"spent_usd": 0.9, "budget_usd": 2.5,
                                             "accepted": 1, "per_accepted_usd": 0.9}


def test_a_merge_seen_without_its_cycle_still_counts_once() -> None:
    # The cycle ran on an earlier box; this log only saw the merge.
    records = [{"outcome": "agent_merged", "pr_id": "31", "cost_usd": 0.0},
               {"outcome": "agent_merged", "pr_id": "31", "cost_usd": 0.0},
               {"outcome": "rolled_back", "cost_usd": 0.5}]
    assert cost(records, budget_usd=2.5)["accepted"] == 1


def test_persistence_survives_a_new_predictor() -> None:
    # The actual price of a week is the world's, not the predictor's: the
    # first week the new model is scored still has persistence beside it.
    series = [_row("2026-11-02", "2026-11-09", 4.60, 4.70, predictor="old", ts="2026-11-10"),
              _row("2026-11-09", "2026-11-16", 4.72, 4.74, predictor="new", ts="2026-11-17")]
    shown = weeks(series, target=CALIFORNIA)
    assert [w.week for w in shown] == ["2026-11-09"]
    assert shown[0].baseline == 4.70 and shown[0].beat_baseline is True


def test_persistence_takes_the_latest_revision_of_the_actual() -> None:
    series = [_row("2026-11-02", "2026-11-09", 4.60, 4.70, predictor="old", ts="2026-11-10"),
              _row("2026-11-02", "2026-11-09", 4.60, 4.71, predictor="old", revision=1,
                   ts="2026-11-12"),
              _row("2026-11-09", "2026-11-16", 4.72, 4.74, predictor="new", ts="2026-11-17")]
    assert weeks(series, target=CALIFORNIA)[0].baseline == 4.71


def test_the_margin_shown_is_the_contracts_own(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from sis import contract as contract_module
    from sis import site_export
    from sis.backtest import BacktestSkill

    assert _page([])["margin_pct"] == 10
    wholesale = next(c for c in contract_module.REGISTERED_CONTRACTS
                     if c.name == "ca_price_wholesale")
    wider = replace(wholesale, skill=BacktestSkill(baseline="persistence", margin=0.15))
    monkeypatch.setattr(site_export, "REGISTERED_CONTRACTS", (wider,))
    assert _page([])["margin_pct"] == 15
    monkeypatch.setattr(site_export, "REGISTERED_CONTRACTS", ())
    with pytest.raises(ExportRefused, match="no skill check"):
        _page([])


def test_export_site_data_fetch_tolerates_missing_series_and_site_tf_lists_series(
        tmp_path: pathlib.Path) -> None:
    # OMNI-382 (M75): missing series/episodic_scored.jsonl must not crash Pages deploy,
    # and infra/aws/site.tf must allow s3:ListBucket on series/* so S3 returns 404 not 403.
    import importlib.util
    import io

    site_tf = (PROJECT_ROOT / "infra" / "aws" / "site.tf").read_text(encoding="utf-8")
    assert '"series/*"' in site_tf

    spec = importlib.util.spec_from_file_location(
        "export_site_data", PROJECT_ROOT / "scripts" / "export_site_data.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _NoSuchKey(Exception):
        response = {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}

    class _Paginator:
        def paginate(self, **_kw: Any) -> list[dict[str, Any]]:
            return [{"Contents": [{"Key": "runs/20261229-0000/episodic.jsonl"}]}]

    class _Client:
        def get_paginator(self, _name: str) -> _Paginator:
            return _Paginator()

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            if Key == mod.SERIES_KEY:
                raise _NoSuchKey("missing")
            return {"Body": io.BytesIO(b"{}\n")}

    mod.fetch(_Client(), "bucket", tmp_path)
    assert not (tmp_path / mod.SERIES_KEY).exists()
    assert (tmp_path / "runs" / "20261229-0000" / "episodic.jsonl").is_file()
