"""The landing page's door (OMNI-229): only public series, no gate reasons, named fields only."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from sis.episodic import ScoredWeek
from sis.paths import PROJECT_ROOT
from sis.prediction_error import CALIFORNIA
from sis.site_export import (
    LICENSED_SERIES,
    ExportRefused,
    check_public,
    cost,
    page_data,
    streak,
    tried,
    weeks,
)

LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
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
    return page_data(records=records, series=series or [], contract="ca_price_wholesale",
                     target=CALIFORNIA, budget_usd=2.5, generated_at="2026-11-27T00:00:00+00:00",
                     code_version="v0.9.0", repo_url="https://example.invalid/r",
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


def test_streak_counts_the_latest_judged_weeks() -> None:
    series = [
        _row("2026-10-26", "2026-11-02", 4.00, 4.60),   # no baseline yet
        _row("2026-11-02", "2026-11-09", 4.00, 4.70),   # lost: baseline 4.60 was closer
        _row("2026-11-09", "2026-11-16", 4.74, 4.75),   # won
        _row("2026-11-16", "2026-11-23", 4.79, 4.80),   # won
        _row("2026-11-23", "2026-11-30", 4.85, None),   # not judged yet
    ]
    assert streak(weeks(series, target=CALIFORNIA)) == 2


def test_a_rejection_shows_its_gate_never_its_reason() -> None:
    reason = 'backtest failed — {"candidate_mae": 0.123456, "baseline_mae": 0.130001}'
    shown = tried([{"outcome": "rolled_back", "reject_gate": "backtest",
                    "reject_reason": reason, "cost_usd": 0.2, "contract": "ca_price_wholesale",
                    "ts": "t", "model": "secret-model", "output_tokens": 9}])
    text = json.dumps(shown)
    assert "0.123456" not in text and "0.130001" not in text and "mae" not in text
    assert shown[0]["verdict"] == "rejected"
    assert "baseline" in shown[0]["why"]
    assert set(shown[0]) == {"ts", "contract", "verdict", "why", "cost_usd", "pr"}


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
        page_data(records=[], series=[], contract="sort", target=CALIFORNIA, budget_usd=1,
                  generated_at="", code_version="", repo_url="", test_repo_url="")


def test_other_contracts_records_are_left_out() -> None:
    data = _page([{"outcome": "rolled_back", "reject_gate": "benchmark", "contract": "sort",
                   "cost_usd": 1.0, "ts": "t"}])
    assert data["tried"] == [] and data["cost"]["spent_usd"] == 0


def test_the_committed_page_data_is_public() -> None:
    data = json.loads(SITE_DATA.read_text(encoding="utf-8"))
    check_public(data)
    assert set(data) == set(_page([]))
    for item in data["tried"]:
        assert set(item) == {"ts", "contract", "verdict", "why", "cost_usd", "pr"}


def test_the_page_reads_only_its_own_data_file() -> None:
    script = (PROJECT_ROOT / "site" / "app.js").read_text(encoding="utf-8")
    assert 'fetch("data/site.json"' in script
    assert "innerHTML" not in script


def test_the_export_script_writes_what_page_data_builds(tmp_path: pathlib.Path) -> None:
    import scripts.export_site_data as export

    log = tmp_path / "episodic.jsonl"
    log.write_text(json.dumps({"outcome": "verified_awaiting_human_merge", "pr_id": "24",
                               "contract": "ca_price_wholesale", "cost_usd": 0.35,
                               "ts": "2026-11-21T06:50:05+00:00"}) + "\n", encoding="utf-8")
    out = tmp_path / "site.json"
    assert export.main(["--episodic", str(log), "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["tried"][0]["pr"] == "24" and data["cost"]["accepted"] == 1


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
