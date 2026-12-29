"""The training split's validation tail: hidden, then a screen (OMNI-325, story 4)."""

from __future__ import annotations

import datetime
import json
import pathlib
from dataclasses import replace

import pytest

from sis import gauntlet, holdout, policy, pretest
from sis.backtest import Backtest, TrainingSplit
from sis.contract import GateName, ca_price_wholesale
from sis.paths import PROJECT_ROOT
from tests.test_backtest import _ctx

TARGET = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
OTHER = "PET.OTHER.W"
TZ = datetime.timezone(datetime.timedelta(hours=-5))
START = datetime.datetime(2019, 1, 7, tzinfo=TZ)


def _reading(series: str, week: int, value: float) -> dict[str, object]:
    t = START + datetime.timedelta(weeks=week)
    return {"source": "eia", "series": series, "unit": "Dollars per Gallon", "value": value,
            "event_time": t.isoformat(),
            "known_at": (t + datetime.timedelta(days=2)).isoformat()}


def split(weeks: int = 40) -> TrainingSplit:
    readings = [_reading(TARGET, w, round(3.0 + 0.01 * w, 4)) for w in range(weeks)]
    readings += [_reading(OTHER, w, 1.0) for w in range(weeks)]
    readings.sort(key=lambda r: (str(r["event_time"]), str(r["series"])))
    as_of = START + datetime.timedelta(weeks=weeks, days=3)
    return TrainingSplit(path="specs/x/training.json", target=TARGET,
                         first=START.date().isoformat(),
                         state={"as_of": as_of.isoformat(), "readings": readings,
                                "absent": []})


def test_the_tail_is_the_last_weeks_and_the_proposer_never_sees_their_answers() -> None:
    training = split()
    asked = pretest.tail(training)
    assert len(asked) == pretest.TAIL_WEEKS
    shown = pretest.visible(training)
    cutoff = datetime.datetime.fromisoformat(shown.state["as_of"])
    assert cutoff < asked[0].at
    known = {r["event_time"] for r in shown.state["readings"] if r["series"] == TARGET}
    for q in asked:
        assert q.next_week is not None and q.next_week.isoformat() not in known
    assert all(datetime.datetime.fromisoformat(r["known_at"]) <= cutoff
               for r in shown.state["readings"])
    assert len(pretest.episodes(training, series={TARGET, OTHER})) == pretest.TAIL_WEEKS


def test_a_short_split_has_no_tail_and_hides_nothing() -> None:
    short = split(pretest.TAIL_WEEKS + pretest.MIN_FIT_WEEKS)
    assert pretest.tail(short) == []
    assert pretest.visible(short) is short


def _fixture(tmp_path: pathlib.Path, series: tuple[str, ...]) -> Backtest:
    state = {"as_of": "2020-01-08T00:00:00-05:00",
             "readings": [_reading(s, 52, 3.5) for s in series], "absent": []}
    fixture, expect = tmp_path / "held_fixture.json", tmp_path / "held_expect.json"
    fixture.write_text(json.dumps({"schema": 1, "event_time": state["as_of"], "args": [state]}))
    expect.write_text(json.dumps({"schema": 1, "value": 3.6}))
    return Backtest(name="2020-01-13", fixture=str(fixture), expect=str(expect))


def _held(tmp_path: pathlib.Path, series: tuple[str, ...]) -> tuple[Backtest, ...]:
    """Two held-out weeks, the fewest an interval can be taken over."""
    episode = _fixture(tmp_path, series)
    return episode, replace(episode, name="2020-01-20")


def test_it_screens_only_when_the_split_shows_every_held_out_series(
        tmp_path: pathlib.Path) -> None:
    base = replace(ca_price_wholesale(), training=split())
    assert pretest.screens(replace(base, backtests=_held(tmp_path, (TARGET, OTHER))))
    spot = replace(base, backtests=_held(tmp_path, (TARGET, "PET.EER_EPMRR_PF4.W")))
    assert not pretest.screens(spot)
    assert pretest.shown(spot) is spot.training
    missing = Backtest(name="2020-01-20", fixture=str(tmp_path / "gone.json"),
                       expect=str(tmp_path / "gone.json"))
    gone = (missing, replace(missing, name="2020-01-27"))
    assert not pretest.screens(replace(base, backtests=gone))
    assert not pretest.screens(replace(base, backtests=_held(tmp_path, (TARGET,)), skill=None))


_TREND = ("def predict_next_week(state):\n"
          f"    xs = [r for r in state['readings'] if r['series'] == {TARGET!r}]\n"
          "    xs.sort(key=lambda r: r['event_time'])\n"
          "    return xs[-1]['value'] + (xs[-1]['value'] - xs[-2]['value'])\n")
_LATEST = ("def predict_next_week(state):\n"
           f"    xs = [r for r in state['readings'] if r['series'] == {TARGET!r}]\n"
           "    xs.sort(key=lambda r: r['event_time'])\n"
           "    return xs[-1]['value']\n")


def _screen(tmp_path: pathlib.Path, candidate: str, incumbent: str | None
            ) -> gauntlet.Result | None:
    spec = replace(ca_price_wholesale(), training=split(),
                   backtests=_held(tmp_path, (TARGET, OTHER)))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir(exist_ok=True)
    ctx = _ctx(sandbox, spec, candidate_source=candidate,  # type: ignore[arg-type]
               oracle_source=(PROJECT_ROOT / "specs/ca_price_wholesale/oracle.py").read_text())
    ctx.incumbent_code = incumbent
    return gauntlet._gate_pretest(ctx)


def test_a_candidate_that_beats_the_merged_model_on_the_tail_passes(
        tmp_path: pathlib.Path) -> None:
    assert _screen(tmp_path, _TREND, _LATEST) is None


def test_one_that_does_not_is_rejected_before_any_holdout_judgement(
        tmp_path: pathlib.Path) -> None:
    result = _screen(tmp_path, _LATEST, _TREND)
    assert result is not None and not result.passed
    assert result.verdict is not None and result.verdict.gate == "pretest"
    assert "no holdout judgement spent" in result.reason
    assert "pretest" in holdout.BEFORE_BACKTEST


def test_the_gate_runs_before_the_backtest_and_the_module_is_forbidden() -> None:
    profile = ca_price_wholesale().gate_profile()
    assert profile.index(GateName.PRETEST) == profile.index(GateName.BACKTEST) - 1
    assert policy.classify("sis/pretest.py") is policy.ChangeTier.FORBIDDEN


def test_a_first_model_that_only_ties_the_baseline_is_rejected(tmp_path: pathlib.Path) -> None:
    # PR 333 review: with nothing merged, a copy of the baseline tied and passed.
    result = _screen(tmp_path, _LATEST, None)
    assert result is not None and result.verdict is not None
    assert result.verdict.gate == "pretest"
    assert _screen(tmp_path, _TREND, None) is None


def test_a_fault_at_the_screen_names_the_pretest_gate(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sis.verdict import Verdict, gate_named

    reason = "backtest gate timed out after 5s"
    monkeypatch.setattr(gauntlet, "_gate_backtest", lambda ctx, judged: gauntlet.Result(
        passed=False, reason=reason, verdict=Verdict.of("timeout", reason)))
    result = _screen(tmp_path, _TREND, _LATEST)
    assert result is not None and result.verdict is not None
    assert result.verdict.gate == "timeout" and gate_named(result.reason) == "pretest"


def test_a_stochastic_contract_is_not_screened(tmp_path: pathlib.Path) -> None:
    # H8: the screen's eight episodes broke the calibration minimum and the
    # shock weighting's need of a training split, so every candidate of
    # ca_price_wholesale_dist ended as a harness fault.
    from sis.contract import ca_price_wholesale_dist

    # Twenty held-out weeks the split could screen, so only the kind differs.
    [episode] = [_fixture(tmp_path, (TARGET, OTHER))]
    held = tuple(replace(episode, name=(START + datetime.timedelta(weeks=w)).date().isoformat())
                 for w in range(60, 85))
    dist = replace(ca_price_wholesale_dist(), training=split(40), backtests=held)
    assert pretest.screens(replace(ca_price_wholesale(), training=split(40), backtests=held))
    assert not pretest.screens(dist)
    assert pretest.shown(dist) is dist.training
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    assert gauntlet._gate_pretest(_ctx(  # type: ignore[arg-type]
        sandbox, dist, candidate_source=_TREND)) is None


def test_a_series_that_starts_in_a_later_held_out_week_counts(tmp_path: pathlib.Path) -> None:
    # H9: only the first episode was read, so a sensor that began later was missed.
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    pair = (_fixture(first, (TARGET,)),
            replace(_fixture(second, (TARGET, "EXT.LATE.W")), name="2020-01-20"))
    assert pretest.held_out_series(pair) == {TARGET, "EXT.LATE.W"}
    assert not pretest.screens(replace(ca_price_wholesale(), training=split(), backtests=pair))


def test_the_tail_shows_only_what_the_held_out_fixture_shows() -> None:
    # H10: the split's context (the outage flag) reached the gate's episodes.
    for _, fixture, _ in pretest.episodes(split(), series={TARGET}):
        [state] = json.loads(fixture)["args"]
        assert {r["series"] for r in state["readings"]} == {TARGET}


def test_the_hidden_weeks_are_named() -> None:
    assert len(pretest.hidden_weeks(split())) == pretest.TAIL_WEEKS
