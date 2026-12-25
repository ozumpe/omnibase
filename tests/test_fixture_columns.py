"""One new input column for a held-out fixture (OMNI-325, story 1)."""

from __future__ import annotations

import datetime
import json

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


def episode(as_of_day: int) -> dict[str, object]:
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
    with pytest.raises(FixtureRefused, match="licensed"):
        fixture_columns.refuse_public_licensed(NEW, LICENSED, private=False)
    fixture_columns.refuse_public_licensed(NEW, LICENSED, private=True)
    fixture_columns.refuse_public_licensed(NEW, RULES, private=False)


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/fixture_columns.py") is policy.ChangeTier.FORBIDDEN
