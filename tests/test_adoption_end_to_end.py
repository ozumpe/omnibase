"""Sensor adoption end to end on synthetic data (OMNI-325, story 5).

A planted driver moves the target a week ahead; a decoy is noise. The decoy
ranks first, is adopted automatically, loses its holdout judgement and is
taken out again; the driver is tried next, beats the merged model and stays.
The real backtest gate judges both, in the sandbox, and each verdict uses
exactly one judgement of the one budget the two fixtures share.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import random
from dataclasses import replace

import pytest

from sis import adoption, gauntlet, holdout, sensor_sources
from sis.backtest import Backtest, BacktestSkill, private_backtests
from sis.contract import default_contract
from sis.episodic import EpisodicEvent
from sis.ports import Reading
from sis.scout import AFTER_THE_FACT, WARNS_AHEAD, Candidate
from sis.sensor_input import SeriesRule, SourceRules
from tests.test_backtest import _ctx

NAME = "adopt_e2e"
TARGET = "SYN.PRICE.W"
DRIVER, DECOY = "EXT.DRIVER.W", "EXT.DECOY.W"
RULES = SourceRules(source="ext", series={s: SeriesRule(unit="usd", minimum=-5.0, maximum=5.0)
                                          for s in (DRIVER, DECOY)})
TZ = datetime.UTC
START = datetime.datetime(2023, 1, 2, tzinfo=TZ)
WEEKS, HELD_OUT = 60, range(48, 58)

rng = random.Random(325)
MOVES = [round(rng.uniform(-0.3, 0.3), 3) for _ in range(WEEKS)]
NOISE = [round(rng.uniform(-0.3, 0.3), 3) for _ in range(WEEKS)]
PRICE = [3.0]
for move in MOVES[:-1]:
    PRICE.append(round(PRICE[-1] + move, 3))   # the driver for week w is next week's move


def _t(week: int) -> datetime.datetime:
    return START + datetime.timedelta(weeks=week)


def _record(series: str, week: int, value: float, source: str = "syn") -> dict[str, object]:
    return {"source": source, "series": series, "unit": "usd", "value": value,
            "event_time": _t(week).isoformat(),
            "known_at": (_t(week) + datetime.timedelta(days=2)).isoformat()}


def _column(series: str, values: list[float]) -> list[Reading]:
    return [Reading.from_record(_record(series, w, v, "ext")) for w, v in enumerate(values)]


def _contract(root: pathlib.Path) -> None:
    base = root / "specs" / NAME
    (base / "private" / "backtests").mkdir(parents=True)
    index = []
    for week in HELD_OUT:
        at = _t(week) + datetime.timedelta(days=3)
        state = {"as_of": at.isoformat(), "absent": [],
                 "readings": [_record(TARGET, w, PRICE[w]) for w in range(week + 1)]}
        fixture = json.dumps({"schema": 1, "event_time": at.isoformat(), "args": [state]},
                             indent=1)
        expect = json.dumps({"schema": 1, "value": PRICE[week + 1]})
        stem = f"private/backtests/{_t(week + 1).date().isoformat()}"
        (base / f"{stem}_fixture.json").write_text(fixture)
        (base / f"{stem}_expect.json").write_text(expect)
        index.append({"name": _t(week + 1).date().isoformat(),
                      "fixture": f"{stem}_fixture.json", "expect": f"{stem}_expect.json",
                      "fixture_sha256": hashlib.sha256(fixture.encode()).hexdigest(),
                      "expect_sha256": hashlib.sha256(expect.encode()).hexdigest()})
    (base / "private.json").write_text(json.dumps({"schema": 1, "episodes": index}))


ORACLE = f'''
def persistence(state):
    xs = sorted((r for r in state["readings"] if r["series"] == {TARGET!r}),
                key=lambda r: r["event_time"])
    return xs[-1]["value"]
'''


def _model(series: str | None) -> str:
    """A model: the latest price, plus the latest value of *series* if it is shown."""
    add = "" if series is None else (
        f"    ys = sorted((r for r in state['readings'] if r['series'] == {series!r}),\n"
        "                key=lambda r: r['event_time'])\n"
        "    if ys:\n"
        "        return round(xs[-1]['value'] + ys[-1]['value'], 6)\n")
    return ("def sum_of_divisors(state):\n"
            f"    xs = sorted((r for r in state['readings'] if r['series'] == {TARGET!r}),\n"
            "                key=lambda r: r['event_time'])\n"
            f"{add}"
            "    return xs[-1]['value']\n")


MERGED = _model(None)


@pytest.fixture
def world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    _contract(tmp_path)
    monkeypatch.setattr("sis.backtest.PROJECT_ROOT", tmp_path)
    columns = {DRIVER: _column(DRIVER, MOVES), DECOY: _column(DECOY, NOISE)}
    monkeypatch.setattr(adoption, "series_input",
                        lambda contract, source, series, **_: (RULES, columns[series], []))
    return tmp_path


def _backtests() -> tuple[Backtest, ...]:
    return private_backtests(f"specs/{NAME}/private.json", tolerance=0.15)


def _judge(root: pathlib.Path, candidate: str, cycle: str) -> EpisodicEvent:
    """The real backtest gate on the live fixture, recorded as the loop records it."""
    backtests = _backtests()
    # The gate resolves a path against the repository; these are absolute.
    absolute = tuple(replace(b, fixture=str(root / b.fixture), expect=str(root / b.expect))
                     for b in backtests)
    spec = replace(default_contract(), backtests=absolute,
                   skill=BacktestSkill(baseline="persistence", margin=0.10))
    sandbox = root / f"sandbox-{cycle}"
    sandbox.mkdir()
    ctx = _ctx(sandbox, spec, oracle_source=ORACLE, candidate_source=candidate)
    ctx.incumbent_code = MERGED
    result = gauntlet._gate_backtest(ctx)
    digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    if result is None:
        return EpisodicEvent(cycle_id=cycle, ts=cycle, outcome="promoted", contract=NAME,
                             holdout_digest=digest, candidate_sha=cycle * 8)
    assert result.verdict is not None
    return EpisodicEvent(cycle_id=cycle, ts=cycle, outcome="rejected", contract=NAME,
                         holdout_digest=digest, reject_gate=result.verdict.gate,
                         reject_reason=result.reason, candidate_sha=cycle * 8)


def _approved() -> dict[str, sensor_sources.ApprovedSource]:
    return {"ext": sensor_sources.ApprovedSource(
        id="ext", publisher="Ext", hosts=("ext.example",),
        licence_url="https://ext.example/licence", licence_sha256="0" * 64,
        approved_on=datetime.date(2026, 12, 24), approver="you", cls=sensor_sources.PUBLIC)}


def _cand(series: str, tag: str, score: float) -> Candidate:
    return Candidate(contract=NAME, week=_t(50).date().isoformat(), source="ext",
                     series=series, tag=tag, direction=1, false_alarms=0.1, score=score,
                     private=False)


def test_a_planted_driver_is_adopted_and_a_decoy_is_taken_out(world: pathlib.Path) -> None:
    root, ledger, staging = world, world / "ledger.jsonl", world / "staging"
    kw = {"ledger": ledger, "staging_dir": staging, "root": root}
    pool = [_cand(DECOY, WARNS_AHEAD, 0.9), _cand(DRIVER, AFTER_THE_FACT, 0.6)]
    original = _backtests()
    first = holdout.fixture_digest(original, lambda p: (root / p).read_bytes())
    events: list[EpisodicEvent] = []
    pages: list[tuple[str, str]] = []

    def page(title: str, body: str) -> None:
        pages.append((title, body))

    # The decoy ranks first: staged, written by the loop, judged, lost, removed.
    staged = adoption.stage(NAME, original, candidates=pool, approved=_approved(), **kw)
    assert staged is not None and staged.candidate.series == DECOY
    adoption.auto_promote(NAME, original, setting=adoption.AUTO, approved=_approved(),
                          page=page, **kw)
    events.append(_judge(root, _model(DECOY), "1"))
    assert events[-1].reject_gate == "backtest", events[-1].reject_reason
    done = adoption.settle(NAME, _backtests(), events, setting=adoption.AUTO, page=page, **kw)
    assert done is not None and done.state == adoption.REJECTED
    restored = _backtests()
    assert holdout.fixture_digest(restored, lambda p: (root / p).read_bytes()) == first

    # The driver is next: it beats the merged model on the same weeks and stays.
    staged = adoption.stage(NAME, restored, candidates=pool, approved=_approved(), **kw)
    assert staged is not None and staged.candidate.series == DRIVER
    adoption.auto_promote(NAME, restored, setting=adoption.AUTO, approved=_approved(),
                          page=page, **kw)
    events.append(_judge(root, _model(DRIVER), "2"))
    assert events[-1].outcome == "promoted", events[-1].reject_reason
    done = adoption.settle(NAME, _backtests(), events, setting=adoption.AUTO, page=page, **kw)
    assert done is not None and done.state == adoption.ADOPTED

    # One judgement per verdict, both on the one budget the fixtures share.
    live = _backtests()
    budget = holdout.budget(NAME, live, 5, 50, events, lambda p: (root / p).read_bytes(),
                            carried=holdout.carried_digests(
                                NAME, lambda p: (root / p).read_bytes()))
    assert budget is not None and budget.used == 2
    assert [r.state for r in adoption.read_ledger(ledger)] == [
        adoption.STAGED, adoption.PROMOTED, adoption.REJECTED, adoption.REVERTED,
        adoption.STAGED, adoption.PROMOTED, adoption.ADOPTED]
    assert len(pages) == 3
    assert adoption.stage(NAME, live, candidates=pool, approved=_approved(), **kw) is None
