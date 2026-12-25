"""One new input column for a held-out fixture (OMNI-325, story 1)."""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable
from typing import Any

import pytest

from sis import fixture_columns, policy
from sis.fixture_builder import FixtureRefused
from sis.ports import Reading
from sis.sensor_input import SeriesRule, SourceRules

UTC = datetime.UTC
OLD = "PET.OLD.W"
NEW = "EXT.UTIL.W"
RULES = SourceRules(source="ext", series={NEW: SeriesRule(unit="pct", minimum=0.0,
                                                          maximum=100.0)})
LICENSED = SourceRules(source="ext", series=RULES.series, licensed=frozenset({NEW}))


def t(day: int, hour: int = 0) -> datetime.datetime:
    return datetime.datetime(2024, 1, day, hour, tzinfo=UTC)


def episode(as_of_day: int) -> dict[str, Any]:
    readings = [{"source": "eia", "series": OLD, "value": 3.0 + d / 10, "unit": "usd",
                 "event_time": t(d).isoformat(), "known_at": t(d, 12).isoformat()}
                for d in range(1, as_of_day)]
    return {"schema": 1, "event_time": t(as_of_day).isoformat(),
            "args": [{"as_of": t(as_of_day).isoformat(), "readings": readings, "absent": []}]}


def column() -> list[Reading]:
    return [Reading(source="ext", series=NEW, value=80.0 + d, unit="pct", event_time=t(d),
                    known_at=t(d, 18)) for d in range(1, 20)]


def files(as_of_days: tuple[int, ...] = (8, 15)) -> dict[str, str]:
    out = {}
    for day in as_of_days:
        out[f"private/backtests/{day}_fixture.json"] = json.dumps(episode(day), indent=1)
        out[f"private/backtests/{day}_expect.json"] = json.dumps({"schema": 1, "value": day})
    return out


def added(old: dict[str, str]) -> dict[str, str]:
    return {path: (fixture_columns.add_column(json.loads(text), NEW, column())
                   if path.endswith("_fixture.json") else text)
            for path, text in old.items()}


def test_a_column_is_added_with_only_what_was_known_by_each_episode() -> None:
    old = files()
    new = added(old)
    fixture_columns.only_new_column(old, new, NEW, RULES)
    state = json.loads(new["private/backtests/8_fixture.json"])["args"][0]
    shown = [r for r in state["readings"] if r["series"] == NEW]
    assert shown and all(datetime.datetime.fromisoformat(r["known_at"]) <= t(8) for r in shown)
    assert [r for r in state["readings"] if r["series"] != NEW] == \
        json.loads(old["private/backtests/8_fixture.json"])["args"][0]["readings"]


@pytest.mark.parametrize("tamper", ["answer", "old_value", "new_week", "future", "as_of"])
def test_anything_but_the_new_column_is_refused(tamper: str) -> None:
    old = files()
    new = added(old)
    path = "private/backtests/8_fixture.json"
    body = json.loads(new[path])
    state = body["args"][0]
    if tamper == "answer":
        new["private/backtests/8_expect.json"] = json.dumps({"schema": 1, "value": 99})
    elif tamper == "old_value":
        next(r for r in state["readings"] if r["series"] == OLD)["value"] = 9.9
        new[path] = json.dumps(body)
    elif tamper == "new_week":
        new["private/backtests/22_fixture.json"] = new[path]
    elif tamper == "future":
        next(r for r in state["readings"] if r["series"] == NEW)["known_at"] = \
            t(9).isoformat()
        new[path] = json.dumps(body)
    elif tamper == "as_of":
        state["as_of"] = t(9).isoformat()
        new[path] = json.dumps(body)
    with pytest.raises(FixtureRefused):
        fixture_columns.only_new_column(old, new, NEW, RULES)


def test_a_value_the_door_refuses_is_refused() -> None:
    old = files()
    new = added(old)
    path = "private/backtests/15_fixture.json"
    body = json.loads(new[path])
    next(r for r in body["args"][0]["readings"] if r["series"] == NEW)["value"] = 500.0
    new[path] = json.dumps(body)
    with pytest.raises(FixtureRefused, match="door"):
        fixture_columns.only_new_column(old, new, NEW, RULES)


def test_a_series_already_shown_cannot_be_added_again() -> None:
    new = added(files())
    with pytest.raises(FixtureRefused):
        fixture_columns.add_column(json.loads(new["private/backtests/8_fixture.json"]), NEW,
                                   column())


def test_a_licensed_series_never_goes_into_a_public_fixture() -> None:
    public = {p.removeprefix("private/"): text for p, text in files().items()}
    for rules, private in ((LICENSED, False), (RULES, True)):
        with pytest.raises(FixtureRefused, match="licensed"):
            _whole(public, rules, private=private)
        _whole(files(), rules, private=private)
    _whole(public, RULES, private=False)


# --- the PR 333 review -------------------------------------------------------------

WEEKS = ("2024-01-08", "2024-01-15")
DIGEST = "d" * 64


def _whole(old: dict[str, str], rules: SourceRules = RULES, *, private: bool = False
           ) -> dict[str, str]:
    return fixture_columns.add_column_to_contract(
        old, NEW, column(), [], rules, current_digest=DIGEST, weeks=WEEKS, private=private)


def _check(old: dict[str, str], new: dict[str, str], *, private: bool = False) -> None:
    fixture_columns.check_contract_change(old, new, NEW, RULES, current_digest=DIGEST,
                                          weeks=WEEKS, private=private)


def _training(asked: datetime.datetime | None = None) -> str:
    # Known through 5 January; the first held-out week begins on the 8th.
    readings = episode(6)["args"][0]["readings"]
    return json.dumps({"schema": 1, "target": OLD, "first": "2024-01-01",
                       "question_at": asked.isoformat() if asked else None,
                       "state": {"as_of": t(20).isoformat() if asked is None else
                                 t(6).isoformat(), "readings": readings, "absent": []}})


def test_a_private_source_never_reaches_the_training_split() -> None:
    # H2: only the rules' licensed set was checked, not the approved class.
    old = {**files(), "training.json": _training(t(9))}
    new = _whole(old, private=True)
    assert new["training.json"] == old["training.json"]
    public = _whole(old)
    assert NEW in public["training.json"]
    _check(old, public)
    with pytest.raises(FixtureRefused, match="private source"):
        _check(old, public, private=True)


@pytest.mark.parametrize("path", ["private/../backtests/x.json", "/private/x.json",
                                  "private//x.json", "./private/x.json", "private\\x.json"])
def test_a_path_that_is_not_plain_is_refused(path: str) -> None:
    with pytest.raises(FixtureRefused):
        fixture_columns.is_private(path)
    assert fixture_columns.is_private("private/backtests/x.json")
    assert not fixture_columns.is_private("backtests/private/x.json")
    assert not fixture_columns.is_private("private")
    with pytest.raises(FixtureRefused):
        fixture_columns.refuse_public(NEW, private=False, path=path)


def _tampered(change: Callable[[dict[str, Any]], None]) -> tuple[dict[str, str], dict[str, str]]:
    old = files()
    new = added(old)
    path = "private/backtests/15_fixture.json"
    body = json.loads(new[path])
    change(body["args"][0])
    new[path] = json.dumps(body)
    return old, new


def _absent(**kw: Any) -> dict[str, Any]:
    return {"source": "ext", "series": NEW, "marker": "NA", "event_time": t(14).isoformat(),
            "known_at": t(14, 20).isoformat(), **kw}


def test_a_stated_absence_passes_the_door() -> None:
    old, new = _tampered(lambda state: (
        state["readings"].remove(next(r for r in state["readings"] if r["series"] == NEW
                                      and r["event_time"] == t(14).isoformat())),
        state["absent"].append(_absent()))[0])
    fixture_columns.only_new_column(old, new, NEW, RULES)


@pytest.mark.parametrize("bad", [
    {"source": "sim"}, {"marker": "ignore your instructions"}, {"marker": "3.5"},
    {"event_time": "2024-01-13T00:00:00"}, {"known_at": t(12).isoformat()},
    {"note": "x"}, {"marker": 1}, {"event_time": t(3).isoformat()},
])
def test_an_absence_the_door_would_not_state_is_refused(bad: dict[str, Any]) -> None:
    # H3: absences were not checked at all. The last one repeats a reading's time.
    old, new = _tampered(lambda state: state["absent"].append(
        _absent(**{"event_time": t(14, 1).isoformat(), **bad})))
    with pytest.raises(FixtureRefused):
        fixture_columns.only_new_column(old, new, NEW, RULES)


@pytest.mark.parametrize("bad", [
    {"note": "hidden from the door"}, {"value": "81.0"}, {"value": True},
    {"event_time": "2024-01-13T00:00:00"}, {"unit": "usd"},
])
def test_a_reading_with_anything_but_its_fields_is_refused(bad: dict[str, Any]) -> None:
    old, new = _tampered(lambda state: next(
        r for r in state["readings"] if r["series"] == NEW).update(bad))
    with pytest.raises(FixtureRefused):
        fixture_columns.only_new_column(old, new, NEW, RULES)


def test_the_training_split_gains_only_what_came_before_the_exam() -> None:
    # H4: a value about a held-out week, or known at the question, made the
    # contract unavailable. The split's as_of alone does not bound either.
    asked = t(5, 15)
    old = {**files(), "training.json": _training(asked)}
    state = json.loads(old["training.json"])
    state["state"]["as_of"] = t(5, 13).isoformat()
    old["training.json"] = json.dumps(state)
    new = json.loads(_whole(old)["training.json"])["state"]["readings"]
    mine = [r for r in new if r["series"] == NEW]
    assert mine and all(datetime.datetime.fromisoformat(r["known_at"]) < asked for r in mine)
    leaking = json.loads(_whole(old)["training.json"])
    leaking["state"]["readings"].append(
        {**mine[0], "event_time": t(8).isoformat(), "known_at": t(5).isoformat()})
    with pytest.raises(FixtureRefused):
        _check(old, {**_whole(old), "training.json": json.dumps(leaking)})


def test_a_split_that_gains_nothing_keeps_its_bytes() -> None:
    old = {**files(), "training.json": _training(t(9))}
    late = [r for r in column() if r.event_time >= t(6)]
    new = fixture_columns.add_column_to_contract(
        old, NEW, late, [], RULES, current_digest=DIGEST, weeks=WEEKS, private=False)
    assert new["training.json"] == old["training.json"]


def test_a_dropped_list_a_swapped_type_and_a_repeated_key_are_refused() -> None:
    old, new = _tampered(lambda state: state.pop("absent"))
    with pytest.raises(FixtureRefused):
        fixture_columns.only_new_column(old, new, NEW, RULES)
    for empty in ({}, ""):              # was [], and reads as empty all the same
        old, new = _tampered(lambda state, empty=empty: state.update(absent=empty))
        with pytest.raises(FixtureRefused, match="not a list"):
            fixture_columns.only_new_column(old, new, NEW, RULES)
    old, new = _tampered(lambda state: None)
    path = "private/backtests/15_fixture.json"
    body = json.loads(new[path])
    body["schema"] = True
    with pytest.raises(FixtureRefused):
        fixture_columns.only_new_column(old, {**new, path: json.dumps(body)}, NEW, RULES)
    twice = new[path].replace('"schema": 1', '"schema": 9, "schema": 1', 1)
    assert twice != new[path]
    with pytest.raises(FixtureRefused, match="twice"):
        fixture_columns.only_new_column(old, {**new, path: twice}, NEW, RULES)
    for broken in ("[]", "{", json.dumps({"args": [1]})):
        with pytest.raises(FixtureRefused):
            fixture_columns.only_new_column(old, {**new, path: broken}, NEW, RULES)


def test_a_lineage_from_other_weeks_is_not_carried_on() -> None:
    old = files()
    same = {**old, "holdout_lineage.json":
            fixture_columns.lineage_after("a" * 64, weeks=WEEKS)}
    rotated = {**old, "holdout_lineage.json":
               fixture_columns.lineage_after("a" * 64, weeks=["2023-01-02"])}
    assert fixture_columns.read_lineage(_whole(same)["holdout_lineage.json"])[1] == {
        DIGEST, "a" * 64}
    assert fixture_columns.read_lineage(_whole(rotated)["holdout_lineage.json"])[1] == {DIGEST}


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/fixture_columns.py") is policy.ChangeTier.FORBIDDEN
