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

**A private series stays private** (Decision 1 of the design note): a column
from a series the rules mark licensed, or from a source approved as private,
is refused for a public fixture and for the training split
(:func:`refuse_public`), which are git-tracked.

**The training split keeps its own bound**: it gains only what described a
time before the first held-out week and was known before the first held-out
question, and the result must pass :func:`sis.backtest.check_training`.

**The budget carries over** (Decision 3): the new fixture has the same
held-out weeks, so its judgements count against the old one's budget.
:func:`lineage_after` gives the digests to list in ``holdout_lineage.json``
beside the fixture, with the weeks they are for, which :mod:`sis.holdout` reads.

Pure: no I/O. Guardrail code (POLICY-FORBIDDEN): it writes the exam's inputs.
"""

from __future__ import annotations

import datetime
import functools
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from sis.backtest import PRIVATE_DIR, Backtest, TrainingSplit, check_training
from sis.clock import parse_event_time
from sis.fixture_builder import FixtureRefused
from sis.holdout import names_key
from sis.ports import Reading
from sis.replay import as_of
from sis.sensor_input import Absent, SourceRules, sanitise

LINEAGE_FILE = "holdout_lineage.json"
LINEAGE_SCHEMA = 1
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_READING_KEYS = frozenset({"source", "series", "value", "unit", "event_time", "known_at"})
_ABSENT_KEYS = frozenset({"source", "series", "marker", "event_time", "known_at"})


def _refusing[**P, R](check: Callable[P, R]) -> Callable[P, R]:
    """A file that is not shaped as expected is refused, never a crash."""
    @functools.wraps(check)
    def checked(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return check(*args, **kwargs)
        except FixtureRefused:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise FixtureRefused(f"a malformed contract file: {type(exc).__name__}: {exc}"
                                 ) from exc
    return checked


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise FixtureRefused("a contract file names one JSON key twice")
    return out


def _load(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_once)


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=1, allow_nan=False) + "\n"


def _same(one: Any, other: Any) -> bool:
    """Equal as written: ``True`` is not ``1`` here, as it is to ``==``."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def is_private(path: str) -> bool:
    """Whether *path*, relative to its contract, is in the gitignored ``private/``. Pure.

    A path that is absolute or not in its plain form is refused, so
    ``private/../backtests/x`` never reads as private.
    """
    plain = PurePosixPath(path)
    if plain.is_absolute() or ".." in plain.parts or plain.as_posix() != path or "\\" in path:
        raise FixtureRefused(f"{path!r} is not a plain path inside its contract")
    return len(plain.parts) > 1 and plain.parts[0] == PRIVATE_DIR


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


@_refusing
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
        without = state.get("absent", [])
        if any(r.get("series") == series for r in [*state["readings"], *without]):
            raise FixtureRefused(f"{series} is already an input of this fixture")
        at = parse_event_time(str(state["as_of"]), where="as_of")
        held = [parse_event_time(str(r["event_time"]), where="event_time")
                for r in state["readings"]]
        floor = min(held) if held else at
        view = as_of(readings, absent, at)
        shown = [r.as_record() for r in view.readings if r.event_time >= floor]
        gone = [_absent_record(a) for a in view.absent if a.event_time >= floor]
        added = {**state, "readings": _merge(state["readings"], shown)}
        if gone or "absent" in state:
            added["absent"] = _merge(without, gone)
        states.append(added)
    return _dump({**fixture, "args": states})


@_refusing
def only_new_column(old: Mapping[str, str], new: Mapping[str, str], series: str,
                    rules: SourceRules | None) -> None:
    """Refuse unless *new* is *old* plus the input *series* and nothing else. Pure.

    *old* and *new* map a fixture's file paths (``*_fixture.json`` and
    ``*_expect.json``) to their text. Without *rules* the values are not
    passed through the sensor door again: for a revert, which takes out a
    column that passed it on the way in.
    """
    if set(old) != set(new):
        more, fewer = sorted(set(new) - set(old)), sorted(set(old) - set(new))
        raise FixtureRefused(f"the files differ: added {more[:3]}, dropped {fewer[:3]}")
    if rules is not None and series not in rules.series:
        raise FixtureRefused(f"{series} is not a series of source {rules.source!r}")
    added = 0
    for path in sorted(old):
        if not path.endswith("_fixture.json"):
            if old[path] != new[path]:
                raise FixtureRefused(f"{path}: an answer or another file changed")
            continue
        before, after = _load(old[path]), _load(new[path])
        if not _same({k: v for k, v in before.items() if k != "args"},
                     {k: v for k, v in after.items() if k != "args"}) \
                or not isinstance(after["args"], list) or len(before["args"]) != len(after["args"]):
            raise FixtureRefused(f"{path}: the question changed")
        for was, now in zip(before["args"], after["args"], strict=True):
            added += _state_added(path, was, now, series, rules)
    if not added:
        raise FixtureRefused(f"{series}: no episode shows a value of it")


def _state_added(path: str, was: Mapping[str, Any], now: Mapping[str, Any], series: str,
                 rules: SourceRules | None) -> int:
    """How many readings of *series* one state gained; refuses any other change."""
    if not _same({k: v for k, v in was.items() if k not in ("readings", "absent")},
                 {k: v for k, v in now.items() if k not in ("readings", "absent")}):
        raise FixtureRefused(f"{path}: the episode's as_of or another field changed")
    if set(was) - set(now) or (set(now) - set(was) and not now.get("absent")):
        raise FixtureRefused(f"{path}: the episode's readings or absent list was "
                             "added or dropped")
    if not all(isinstance(now[key], list) for key in ("readings", "absent") if key in now):
        raise FixtureRefused(f"{path}: the episode's readings or absent is not a list")
    for key in ("readings", "absent"):
        if any(r.get("series") == series for r in was.get(key, ())):
            raise FixtureRefused(f"{path}: {series} was an input already")
        if not _same([r for r in now.get(key, ()) if r.get("series") != series],
                     list(was.get(key, ()))):
            raise FixtureRefused(f"{path}: an existing {key[:-1]} changed")
    at = parse_event_time(str(now["as_of"]), where="as_of")
    column = [r for r in now.get("readings", ()) if r.get("series") == series]
    gone = [a for a in now.get("absent", ()) if a.get("series") == series]
    _well_formed(column, gone, path)
    times = [parse_event_time(r["event_time"], where="event_time") for r in [*column, *gone]]
    if len(set(times)) != len(times):
        raise FixtureRefused(f"{path}: {series} says two things about one time")
    if any(parse_event_time(r["known_at"], where="known_at") > at for r in [*column, *gone]):
        raise FixtureRefused(f"{path}: a {series} value known after the episode's as_of")
    if rules is not None:
        _through_the_door(column, gone, rules, path)
    return len(column)


def _well_formed(readings: Sequence[Mapping[str, Any]], absent: Sequence[Mapping[str, Any]],
                 path: str) -> None:
    """Each new record has exactly its fields, as text, and a value that is a number."""
    for records, keys in ((readings, _READING_KEYS), (absent, _ABSENT_KEYS)):
        for r in records:
            if set(r) != keys:
                raise FixtureRefused(f"{path}: a new record has fields {sorted(set(r) ^ keys)}"
                                     " too many or too few")
            if not all(isinstance(v, str) for k, v in r.items() if k != "value"):
                raise FixtureRefused(f"{path}: a new record's field is not text")
            if "value" in keys and type(r["value"]) not in (int, float):
                raise FixtureRefused(f"{path}: a new record's value is not a number")


def _through_the_door(readings: Sequence[Mapping[str, Any]],
                      absent: Sequence[Mapping[str, Any]], rules: SourceRules,
                      path: str) -> None:
    """Every record of the new column accepted by the sensor door as it is."""
    if any(r["source"] != rules.source for r in [*readings, *absent]):
        raise FixtureRefused(f"{path}: a new record from another source")
    values = sanitise([{k: v for k, v in r.items() if k != "source"} for r in readings], rules)
    if values.rejections or len(values.readings) != len(readings):
        why = values.rejections[0].reason if values.rejections else "a value was not read"
        raise FixtureRefused(f"{path}: the sensor door refuses the new column: {why}")
    # A stated absence is its marker where a value belongs: the door must read
    # it as that and nothing else, so no other text rides in on it.
    stated = sanitise([{"series": a["series"], "value": a["marker"],
                        "event_time": a["event_time"], "known_at": a["known_at"]}
                       for a in absent], rules)
    if stated.rejections or [a.marker for a in stated.absent] != [a["marker"] for a in absent]:
        why = stated.rejections[0].reason if stated.rejections else "not a no-value marker"
        raise FixtureRefused(f"{path}: the sensor door refuses a new absence: {why}")


def refuse_public(series: str, *, private: bool, path: str) -> None:
    """A *private* series goes only into a contract's gitignored ``private/``. Pure."""
    hidden = is_private(path)       # refuses a path that is not plain, private or not
    if private and not hidden:
        raise FixtureRefused(f"{series} is licensed or from a private source: it may be "
                             f"modelled, never written to a git-tracked file ({path})")


# --- the whole contract: index, training split and lineage --------------------

PRIVATE_INDEX = "private.json"
TRAINING = "training.json"


def _episode_file(path: str) -> bool:
    return path.endswith(("_fixture.json", "_expect.json"))


@_refusing
def series_shown(files: Mapping[str, str]) -> frozenset[str]:
    """Every series the episodes and the training split among *files* show. Pure."""
    states = [state for path, text in files.items() if path.endswith("_fixture.json")
              for state in _load(text)["args"]]
    if TRAINING in files:
        states.append(_load(files[TRAINING])["state"])
    return frozenset(str(record["series"]) for state in states
                     for record in [*state["readings"], *state.get("absent", [])])


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _first_week(weeks: Iterable[str]) -> datetime.datetime:
    """Midnight UTC of the first held-out week, as :func:`check_training` has it."""
    first = min(datetime.date.fromisoformat(name) for name in weeks)
    return datetime.datetime.combine(first, datetime.time(0), tzinfo=datetime.UTC)


def _add_to_training(text: str, series: str, readings: Sequence[Reading],
                     absent: Sequence[Absent], weeks: Sequence[str]) -> str:
    """The split with the column's records from before the exam; as it is if there are none."""
    data = _load(text)
    begins = _first_week(weeks)
    asked = (begins if data.get("question_at") is None
             else parse_event_time(data["question_at"], where="question_at"))
    readings = [r for r in readings if r.event_time < begins and r.known_at < asked]
    absent = [a for a in absent if a.event_time < begins and a.known_at < asked]
    if not readings:
        return text
    wrapped = add_column({"args": [data["state"]]}, series, readings, absent)
    [state] = json.loads(wrapped)["args"]
    return text if _same(state, data["state"]) else _dump({**data, "state": state})


def _reindexed(text: str, new: Mapping[str, str]) -> str:
    data = _load(text)
    episodes = [{**e, "fixture_sha256": _sha(new[e["fixture"]])} for e in data["episodes"]]
    return _dump({**data, "episodes": episodes})


@_refusing
def add_column_to_contract(files: Mapping[str, str], series: str,
                           readings: Sequence[Reading], absent: Sequence[Absent],
                           rules: SourceRules, *, current_digest: str,
                           weeks: Sequence[str], private: bool) -> dict[str, str]:
    """A contract's files with *series* added as one input column. Pure.

    *files* maps paths relative to the fixture's directory to their text: every
    episode file, and ``private.json``, ``training.json`` and
    ``holdout_lineage.json`` where there are any. *current_digest* is the
    held-out fixture's digest now (:func:`sis.holdout.fixture_digest`) and
    *weeks* the held-out episodes' names. The column goes into every fixture,
    into the training split unless the series is *private* or licensed, and a
    private index's digests follow the new fixtures. The result is checked
    with :func:`check_contract_change` before it is returned.
    """
    readings, absent = list(readings), list(absent)
    new = dict(files)
    for path, text in files.items():
        if path.endswith("_fixture.json"):
            new[path] = add_column(_load(text), series, readings, absent)
    if PRIVATE_INDEX in files:
        new[PRIVATE_INDEX] = _reindexed(files[PRIVATE_INDEX], new)
    if TRAINING in files and not private and series not in rules.licensed:
        new[TRAINING] = _add_to_training(files[TRAINING], series, readings, absent, weeks)
    carried, origin = _carried(files, weeks)
    new[LINEAGE_FILE] = lineage_after(current_digest, carried, weeks=weeks, origin=origin)
    check_contract_change(files, new, series, rules, current_digest=current_digest,
                          weeks=weeks, private=private)
    return new


def _carried(files: Mapping[str, str], weeks: Sequence[str]
             ) -> tuple[frozenset[str], str | None]:
    """The digests and the origin *files*' lineage has for *weeks*; none from others. Pure."""
    if LINEAGE_FILE in files:
        found = read_lineage(files[LINEAGE_FILE])
        if found.weeks == names_key(weeks):
            return found.digests, found.origin
    return frozenset(), None


@_refusing
def check_contract_change(old: Mapping[str, str], new: Mapping[str, str], series: str,
                          rules: SourceRules | None, *, current_digest: str,
                          weeks: Sequence[str], private: bool) -> None:
    """Refuse unless *new* is the contract *old* plus the input *series*. Pure.

    The episode files differ only by the column (:func:`only_new_column`); a
    private index only by the fixtures' new digests; the training split is
    the same or gains the column alone, within its own bound, and never a
    *private* or licensed one; the lineage lists the fixture being replaced
    and every digest it carried on these *weeks*; nothing else differs.
    Without *rules* the values skip the sensor door (:func:`only_new_column`).
    """
    if set(new) != set(old) | {LINEAGE_FILE}:
        raise FixtureRefused(f"the contract's files differ: {sorted(set(new) ^ set(old))[:3]}")
    private = private or (rules is not None and series in rules.licensed)
    episodes = sorted(p for p in old if _episode_file(p))
    for path in episodes:
        refuse_public(series, private=private, path=path)
    only_new_column({p: old[p] for p in episodes}, {p: new[p] for p in episodes}, series, rules)
    for path in sorted(old):
        if _episode_file(path) or path == LINEAGE_FILE:
            continue
        if path == PRIVATE_INDEX:
            if not _same(_load(new[path]), _load(_reindexed(old[path], new))):
                raise FixtureRefused(f"{path}: more than the fixtures' digests changed")
        elif path == TRAINING and old[path] != new[path]:
            refuse_public(series, private=private, path=path)
            before, after = _load(old[path]), _load(new[path])
            if not _same({k: v for k, v in before.items() if k != "state"},
                         {k: v for k, v in after.items() if k != "state"}):
                raise FixtureRefused(f"{path}: more than the training state changed")
            _state_added(path, before["state"], after["state"], series, rules)
            _before_the_exam(after, weeks)
        elif old[path] != new[path]:
            raise FixtureRefused(f"{path}: changed, and only the new column may change")
    carried, origin = _carried(old, weeks)
    if read_lineage(new[LINEAGE_FILE]) != Lineage(
            names_key(weeks), frozenset({current_digest, *carried}), origin or current_digest):
        raise FixtureRefused(f"{LINEAGE_FILE}: must list the replaced fixture and what it "
                             "carried on these weeks, and nothing else")


def _before_the_exam(data: Mapping[str, Any], weeks: Sequence[str]) -> None:
    """The contract's own check of a training split, before it is declared."""
    split = TrainingSplit(path=TRAINING, target=data["target"], first=data["first"],
                          state=data["state"], question_at=data.get("question_at"))
    check_training(split, tuple(Backtest(name=w, fixture="", expect="") for w in weeks),
                   contract=TRAINING)


class Lineage(NamedTuple):
    """What a ``holdout_lineage.json`` says."""

    weeks: str                      # names_key of the held-out weeks it is for
    digests: frozenset[str]         # the earlier fixtures whose judgements carry over
    origin: str                     # the fixture on these weeks before any column was added


def lineage_after(current: str, carried: Iterable[str] = (), *, weeks: Iterable[str],
                  origin: str | None = None) -> str:
    """``holdout_lineage.json`` once a fixture with digest *current* is replaced
    by one with the same held-out *weeks*: its judgements, and those it
    carried, count against the new one. *origin* is the first fixture on
    these weeks, *current* itself by default. Pure."""
    return _dump({"schema": LINEAGE_SCHEMA, "weeks": names_key(weeks),
                  "digests": sorted({current, *carried}), "origin": origin or current})


def read_lineage(text: str) -> Lineage:
    """What the text of a ``holdout_lineage.json`` says. Pure.

    Refuses a malformed file with ValueError.
    """
    data = _load(text)
    if not isinstance(data, dict) or set(data) != {"schema", "weeks", "digests", "origin"} \
            or type(data["schema"]) is not int \
            or data["schema"] != LINEAGE_SCHEMA or not isinstance(data["digests"], list) \
            or not all(isinstance(d, str) and _SHA256.match(d)
                       for d in [data["weeks"], data["origin"], *data["digests"]]):
        raise ValueError(f"{LINEAGE_FILE}: not a schema-{LINEAGE_SCHEMA} list of digests")
    return Lineage(data["weeks"], frozenset(data["digests"]), data["origin"])


__all__ = ["LINEAGE_FILE", "LINEAGE_SCHEMA", "PRIVATE_INDEX", "TRAINING", "Lineage", "add_column",
           "add_column_to_contract", "check_contract_change", "is_private", "lineage_after",
           "only_new_column", "read_lineage", "refuse_public", "series_shown"]
