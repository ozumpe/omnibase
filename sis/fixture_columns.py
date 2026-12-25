"""sis.fixture_columns — one new input column for a held-out fixture (OMNI-325, story 1).

Sensor adoption (``docs/SENSOR_ADOPTION.md``) lets a model read a series it
was not built with. It can only be judged on that series once the contract's
fixture shows it too, each value as it was known when the question was asked.
This module adds that one column, and checks that nothing else changed.

**Adding** (:func:`add_column`): for each episode, the new series' readings
and stated absences known by the episode's ``as_of`` (the as-of view,
:func:`sis.replay.as_of`), back to the episode's earliest reading. The
episodes, their ``as_of``, every existing reading and absence and every
answer stay as they were.

**Checking** (:func:`only_new_column`): the old and new files of a fixture
differ only by that series. Same files; answers byte-identical; in each
episode the same ``as_of`` and question time, and the old readings and
absences exactly the new ones less the series; the series new to the
fixture; none of its values known after the episode's ``as_of``; every value
through the sensor door again under the source's rules. Anything else
refuses, whoever asks: a new week, a changed answer, a changed input, or a
value from the future.

**A licensed series stays private** (Decision 1 of the design note): a
column from a series the rules mark licensed is refused for a public fixture
and for the training split (:func:`refuse_public_licensed`), which are
git-tracked.

**The budget carries over** (Decision 3): the new fixture has the same
held-out weeks, so its judgements count against the old one's budget.
:func:`lineage_after` gives the digests to list in the contract's
``holdout_lineage.json``, which :mod:`sis.holdout` reads.

Pure: no I/O. Guardrail code (POLICY-FORBIDDEN): it writes the exam's inputs.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sis.clock import parse_event_time
from sis.fixture_builder import FixtureRefused
from sis.ports import Reading
from sis.replay import as_of
from sis.sensor_input import Absent, SourceRules, sanitise

LINEAGE_FILE = "holdout_lineage.json"
LINEAGE_SCHEMA = 1


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=1, allow_nan=False) + "\n"


def _absent_record(item: Absent) -> dict[str, Any]:
    return {"source": item.source, "series": item.series, "marker": item.marker,
            "event_time": item.event_time.isoformat(), "known_at": item.known_at.isoformat()}


def _order(record: Mapping[str, Any]) -> tuple[datetime.datetime, str, str]:
    return (parse_event_time(str(record["event_time"]), where="event_time"),
            str(record["source"]), str(record["series"]))


def _merge(old: Sequence[Mapping[str, Any]], new: Sequence[Mapping[str, Any]]
           ) -> list[Mapping[str, Any]]:
    """*new* placed into *old* in the as-of order, *old*'s own order kept."""
    out: list[Mapping[str, Any]] = []
    pending = sorted(new, key=_order)
    i = 0
    for record in old:
        while i < len(pending) and _order(pending[i]) < _order(record):
            out.append(pending[i])
            i += 1
        out.append(record)
    out.extend(pending[i:])
    return out


def add_column(fixture: Mapping[str, Any], series: str, readings: Iterable[Reading],
               absent: Iterable[Absent] = ()) -> str:
    """*fixture* (one episode's parsed ``_fixture.json``) with *series* added. Pure.

    *readings* and *absent* are every vintage of *series* there is (a trace
    read back). Returns the new file's text, in the builder's layout.
    """
    readings = [r for r in readings if r.series == series]
    absent = [a for a in absent if a.series == series]
    if not readings:
        raise FixtureRefused(f"{series}: no readings to add")
    states = []
    for state in fixture["args"]:
        if any(r.get("series") == series for r in [*state["readings"], *state["absent"]]):
            raise FixtureRefused(f"{series} is already an input of this fixture")
        at = parse_event_time(str(state["as_of"]), where="as_of")
        held = [parse_event_time(str(r["event_time"]), where="event_time")
                for r in state["readings"]]
        floor = min(held) if held else at
        view = as_of(readings, absent, at)
        shown = [r.as_record() for r in view.readings if r.event_time >= floor]
        gone = [_absent_record(a) for a in view.absent if a.event_time >= floor]
        states.append({**state, "readings": _merge(state["readings"], shown),
                       "absent": _merge(state["absent"], gone)})
    return _dump({**fixture, "args": states})


def only_new_column(old: Mapping[str, str], new: Mapping[str, str], series: str,
                    rules: SourceRules) -> None:
    """Refuse unless *new* is *old* plus the input *series* and nothing else. Pure.

    *old* and *new* map a fixture's file paths (``*_fixture.json`` and
    ``*_expect.json``) to their text.
    """
    if set(old) != set(new):
        more, fewer = sorted(set(new) - set(old)), sorted(set(old) - set(new))
        raise FixtureRefused(f"the files differ: added {more[:3]}, dropped {fewer[:3]}")
    if series not in rules.series:
        raise FixtureRefused(f"{series} is not a series of source {rules.source!r}")
    added = 0
    for path in sorted(old):
        if not path.endswith("_fixture.json"):
            if old[path] != new[path]:
                raise FixtureRefused(f"{path}: an answer or another file changed")
            continue
        before, after = json.loads(old[path]), json.loads(new[path])
        if {k: v for k, v in before.items() if k != "args"} != \
                {k: v for k, v in after.items() if k != "args"} \
                or len(before["args"]) != len(after["args"]):
            raise FixtureRefused(f"{path}: the question changed")
        for was, now in zip(before["args"], after["args"], strict=True):
            added += _state_added(path, was, now, series, rules)
    if not added:
        raise FixtureRefused(f"{series}: no episode shows a value of it")


def _state_added(path: str, was: Mapping[str, Any], now: Mapping[str, Any], series: str,
                 rules: SourceRules) -> int:
    """How many readings of *series* one state gained; refuses any other change."""
    if {k: v for k, v in was.items() if k not in ("readings", "absent")} != \
            {k: v for k, v in now.items() if k not in ("readings", "absent")}:
        raise FixtureRefused(f"{path}: the episode's as_of or another field changed")
    for key in ("readings", "absent"):
        if any(r.get("series") == series for r in was.get(key, ())):
            raise FixtureRefused(f"{path}: {series} was an input already")
        if [r for r in now.get(key, ()) if r.get("series") != series] != list(was.get(key, ())):
            raise FixtureRefused(f"{path}: an existing {key[:-1]} changed")
    at = parse_event_time(str(now["as_of"]), where="as_of")
    column = [r for r in now.get("readings", ()) if r.get("series") == series]
    gone = [a for a in now.get("absent", ()) if a.get("series") == series]
    for record in [*column, *gone]:
        if parse_event_time(str(record["known_at"]), where="known_at") > at:
            raise FixtureRefused(f"{path}: a {series} value known after the episode's as_of")
    _through_the_door(column, gone, rules, path)
    return len(column)


def _through_the_door(readings: Sequence[Mapping[str, Any]],
                      absent: Sequence[Mapping[str, Any]], rules: SourceRules,
                      path: str) -> None:
    """Every value of the new column accepted by the sensor door as it is."""
    for r in readings:
        if r.get("source") != rules.source:
            raise FixtureRefused(f"{path}: a {r.get('series')} value from another source")
    if not readings:
        return
    result = sanitise([{"series": r["series"], "value": r["value"], "unit": r["unit"],
                        "event_time": r["event_time"], "known_at": r["known_at"]}
                       for r in readings], rules)
    if result.rejections or len(result.readings) != len(readings):
        why = result.rejections[0].reason if result.rejections else "a value was not read"
        raise FixtureRefused(f"{path}: the sensor door refuses the new column: {why}")
    del absent


def refuse_public_licensed(series: str, rules: SourceRules, *, private: bool) -> None:
    """A licensed series goes only into a private (gitignored) fixture. Pure."""
    if series in rules.licensed and not private:
        raise FixtureRefused(f"{series} is licensed: it may be modelled, never written to a "
                             "git-tracked fixture or training split")


# --- the whole contract: index, training split and lineage --------------------

PRIVATE_INDEX = "private.json"
TRAINING = "training.json"


def _episode_file(path: str) -> bool:
    return path.endswith(("_fixture.json", "_expect.json"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _add_to_training(text: str, series: str, readings: Sequence[Reading],
                     absent: Sequence[Absent]) -> str:
    data = json.loads(text)
    wrapped = add_column({"args": [data["state"]]}, series, readings, absent)
    return _dump({**data, "state": json.loads(wrapped)["args"][0]})


def _reindexed(text: str, new: Mapping[str, str]) -> str:
    data = json.loads(text)
    episodes = [{**e, "fixture_sha256": _sha(new[e["fixture"]])} for e in data["episodes"]]
    return _dump({**data, "episodes": episodes})


def add_column_to_contract(files: Mapping[str, str], series: str,
                           readings: Sequence[Reading], absent: Sequence[Absent],
                           rules: SourceRules, *, current_digest: str,
                           training: bool = True) -> dict[str, str]:
    """A contract's files with *series* added as one input column. Pure.

    *files* maps paths relative to ``specs/<contract>/`` to their text: every
    episode file, and ``private.json``, ``training.json`` and
    ``holdout_lineage.json`` where the contract has them. *current_digest* is
    the held-out fixture's digest now (:func:`sis.holdout.fixture_digest`).
    The column goes into every fixture, into the training split when
    *training* is set and the series may be git-tracked, and a private
    index's digests follow the new fixtures. The result is checked with
    :func:`check_contract_change` before it is returned.
    """
    readings, absent = list(readings), list(absent)
    new = dict(files)
    for path, text in files.items():
        if path.endswith("_fixture.json"):
            new[path] = add_column(json.loads(text), series, readings, absent)
    if PRIVATE_INDEX in files:
        new[PRIVATE_INDEX] = _reindexed(files[PRIVATE_INDEX], new)
    if TRAINING in files and training and series not in rules.licensed:
        new[TRAINING] = _add_to_training(files[TRAINING], series, readings, absent)
    carried = read_lineage(files[LINEAGE_FILE]) if LINEAGE_FILE in files else frozenset()
    new[LINEAGE_FILE] = lineage_after(current_digest, carried)
    check_contract_change(files, new, series, rules, current_digest=current_digest)
    return new


def check_contract_change(old: Mapping[str, str], new: Mapping[str, str], series: str,
                          rules: SourceRules, *, current_digest: str) -> None:
    """Refuse unless *new* is the contract *old* plus the input *series*. Pure.

    The episode files differ only by the column (:func:`only_new_column`); a
    private index only by the fixtures' new digests; the training split is
    the same or gains the column alone, and never a licensed one; the lineage
    lists the fixture being replaced and every digest it carried; nothing
    else differs.
    """
    if set(new) != set(old) | {LINEAGE_FILE}:
        raise FixtureRefused(f"the contract's files differ: {sorted(set(new) ^ set(old))[:3]}")
    episodes = sorted(p for p in old if _episode_file(p))
    for path in episodes:
        refuse_public_licensed(series, rules, private=path.startswith("private/"))
    only_new_column({p: old[p] for p in episodes}, {p: new[p] for p in episodes}, series, rules)
    for path in sorted(old):
        if _episode_file(path) or path == LINEAGE_FILE:
            continue
        if path == PRIVATE_INDEX:
            if json.loads(new[path]) != json.loads(_reindexed(old[path], new)):
                raise FixtureRefused(f"{path}: more than the fixtures' digests changed")
        elif path == TRAINING and old[path] != new[path]:
            refuse_public_licensed(series, rules, private=False)
            before, after = json.loads(old[path]), json.loads(new[path])
            if {k: v for k, v in before.items() if k != "state"} != \
                    {k: v for k, v in after.items() if k != "state"}:
                raise FixtureRefused(f"{path}: more than the training state changed")
            _state_added(path, before["state"], after["state"], series, rules)
        elif old[path] != new[path]:
            raise FixtureRefused(f"{path}: changed, and only the new column may change")
    carried = read_lineage(old[LINEAGE_FILE]) if LINEAGE_FILE in old else frozenset()
    if read_lineage(new[LINEAGE_FILE]) != {current_digest, *carried}:
        raise FixtureRefused(f"{LINEAGE_FILE}: must list the replaced fixture and what it "
                             "carried, and nothing else")


def lineage_after(current: str, carried: Iterable[str] = ()) -> str:
    """``holdout_lineage.json`` once a fixture with digest *current* is replaced
    by one with the same held-out weeks: its judgements, and those it carried,
    count against the new one. Pure."""
    digests = sorted({current, *carried})
    return _dump({"schema": LINEAGE_SCHEMA, "digests": digests})


def read_lineage(text: str) -> frozenset[str]:
    """The digests a ``holdout_lineage.json`` lists. Refuses a malformed file. Pure."""
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("schema") != LINEAGE_SCHEMA \
            or not isinstance(data.get("digests"), list) \
            or not all(isinstance(d, str) and len(d) == 64 for d in data["digests"]):
        raise ValueError(f"{LINEAGE_FILE}: not a schema-{LINEAGE_SCHEMA} list of digests")
    return frozenset(data["digests"])


__all__ = ["LINEAGE_FILE", "LINEAGE_SCHEMA", "PRIVATE_INDEX", "TRAINING", "add_column",
           "add_column_to_contract", "check_contract_change", "lineage_after",
           "only_new_column", "read_lineage", "refuse_public_licensed"]
