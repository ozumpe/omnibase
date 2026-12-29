"""sis.scout — rank approved candidate sensors for each unexplained week (OMNI-324).

Sensor discovery 3. Sensor discovery 1 (:mod:`sis.discovery`) lists the weeks
the twin missed that no known input explains; sensor discovery 2
(:mod:`sis.research`) finds candidate sources and a human approves their
licences in ``specs/sensor_sources.json`` (:mod:`sis.sensor_sources`). This
module captures each approved source that has an adapter and ranks its series
against each unexplained week. It decides nothing and adopts nothing; the
ranking is what sensor discovery 4 offers the proposer.

**Capture goes through the sensor door.** A source's adapter
(:class:`SourceAdapter`) names the pages to fetch, how to read them into
:class:`~sis.sensor_trace.Fetched` series and when the publisher releases
each period. Every fetch goes through :class:`sis.sensor_sources.GatedFetch`
(a source missing from the approved list, a URL off its hosts or a changed
licence is refused), every value through :func:`sis.sensor_input.sanitise`,
and the result is appended to the source's own trace
(``runtime/sensor_traces/discovered/<source>.jsonl``) by
:func:`sis.sensor_trace.capture_lines`, so a replay can show it as it was
known. A source that fails is a logged skip; the run goes on.

**The score is pure and deterministic.** For each unexplained week and
candidate series:

- *moved*: the series moved past its own training-split threshold (the
  contract's shock quantile of its weekly moves, on the target's week grid);
- *lead*: if it moved into the week the forecast was made in, by values known
  then (``known_at`` up to ``week``), it **warns ahead**; if it moved only
  over the week forecast, by values known now, it **explains after the
  fact**. The two are never mixed in a report;
- *direction*: whether the move has the sign that, by the training split's
  correlation of the series' moves with the target's, goes with the price's
  move over the week forecast, read from the target's captured trace
  (unknown when the correlation is weak or the price move is not known; a
  licensed target's move is never used, and the report says why);
- *false alarms*: the share of training weeks in which the series moved past
  its threshold and the target did not move past its own.

``score = 1 (moved) + 0.5 x direction (+1, 0, -1) - false-alarm share``.
Ties break by source and series name.

**The output** is ``runtime/discovery/candidates.jsonl``, one row per
contract, week and series that moved, and a short report: names, tags,
counts and scores, never a value, so a private (model-only) source is as safe
in it as a public one.

**Bounded**: ``discovery.scout_max_fetches`` per run and
``discovery.scout_max_fetches_per_source``. Free sources only (an approved
source is one a human read the licence of); no model is called.

This module is STRICT.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import math
import pathlib
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from sis import config, sensor_sources, sensor_trace
from sis.backtest import TrainingSplit
from sis.discovery import WORKLIST, Entry
from sis.paths import RUNTIME_DIR, SENSOR_TRACES_DIR
from sis.ports import Reading
from sis.scoring import DEFAULT_SHOCK_QUANTILE, quantile
from sis.sensor_input import Absent, SourceRules
from sis.sensor_trace import Fetched

CANDIDATES = RUNTIME_DIR / "discovery" / "candidates.jsonl"
TRACES = SENSOR_TRACES_DIR / "discovered"
TEXT_TRACES = SENSOR_TRACES_DIR / "text"

WARNS_AHEAD = "warns ahead"
AFTER_THE_FACT = "explains after the fact"

# Below this absolute correlation the direction is unknown.
MIN_CORRELATION = 0.2
MIN_HISTORY = 8


class SourceAdapter(Protocol):
    """How one approved source is read: what to fetch and how to read it.

    ``rules`` declares the series (the door refuses any other), ``urls`` the
    pages one capture fetches, ``parse`` turns a fetched page into series and
    ``published`` gives the release time of a period, for a backfilled
    value's ``known_at``.
    """

    source_id: str
    rules: SourceRules

    def urls(self, now: datetime.datetime) -> Sequence[str]: ...

    def parse(self, url: str, text: str) -> Sequence[Fetched]: ...

    def published(self, series: str, period: datetime.datetime) -> datetime.datetime: ...


# The adapters written so far, by source id. A source a human approved but no
# one has written an adapter for is skipped, with a log line saying so.
ADAPTERS: dict[str, SourceAdapter] = {}


@dataclass(frozen=True)
class Candidate:
    """One series' standing for one unexplained week."""

    contract: str
    week: str
    source: str
    series: str
    tag: str                    # WARNS_AHEAD or AFTER_THE_FACT
    direction: int              # +1 agrees, -1 disagrees, 0 unknown
    false_alarms: float         # share of training weeks it moved alone
    score: float
    private: bool

    def to_json(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class Summary:
    candidates: list[Candidate] = field(default_factory=list)
    captured: dict[str, str] = field(default_factory=dict)     # source -> capture report
    skipped: dict[str, str] = field(default_factory=dict)      # source -> why
    fetches: int = 0
    weeks: int = 0
    new: int = 0
    no_direction: str = ""      # why the target's moves are not known, if they are not


# --- pure parts ----------------------------------------------------------------


Series = Mapping[datetime.datetime, list[tuple[datetime.datetime, float]]]
# The oldest period a weekly value may come from: a series silent this long
# has no value this week, rather than its last one carried forward.
_STALE = datetime.timedelta(days=14)


def by_period(readings: Iterable[Reading], absent: Iterable[Absent] = ()
              ) -> dict[str, dict[datetime.datetime, list[tuple[datetime.datetime, float]]]]:
    """Each series' values by period, every vintage as (known_at, value). Pure.

    A stated absence is a vintage too, held as NaN: a later withdrawal or
    blank supersedes the value before it (:func:`value_at` passes it over).
    """
    out: dict[str, dict[datetime.datetime, list[tuple[datetime.datetime, float]]]] = {}
    for r in readings:
        out.setdefault(r.series, {}).setdefault(r.event_time, []).append((r.known_at, r.value))
    for a in absent:
        out.setdefault(a.series, {}).setdefault(a.event_time, []).append((a.known_at, math.nan))
    for periods in out.values():
        for vintages in periods.values():
            vintages.sort()
    return out


def value_at(series: Series, t: datetime.datetime,
             known_by: datetime.datetime | None = None) -> float | None:
    """The series' value for the latest period at or before *t*. Pure.

    With *known_by*, as it was known then: only vintages known by it count,
    and a period with none known yet is passed over, as is one whose latest
    vintage is a stated absence (NaN). Only the latest period at or before
    *t* and the one before it are looked at, so a sparse series never passes
    a value from months ago off as this week's.
    """
    looked = 0
    for period in sorted((p for p in series if p <= t), reverse=True):
        if t - period > _STALE:
            return None
        vintages = [v for k, v in series[period] if known_by is None or k <= known_by]
        if vintages:
            looked += 1
            if math.isfinite(vintages[-1]):
                return vintages[-1]
            if looked >= 2:
                return None
    return None


def weekly_moves(series: Series, weeks: Sequence[datetime.datetime],
                 known_by: datetime.datetime | None = None) -> dict[datetime.datetime, float]:
    """The series' move into each week of *weeks* from the one before it. Pure."""
    out: dict[datetime.datetime, float] = {}
    for before, after in zip(weeks, weeks[1:], strict=False):
        a, b = value_at(series, before, known_by), value_at(series, after, known_by)
        if a is not None and b is not None and math.isfinite(b - a):
            out[after] = b - a
    return out


def training_weeks(training: TrainingSplit) -> tuple[list[datetime.datetime],
                                                       dict[datetime.datetime, float]]:
    """The target's week grid in the training split, and its move into each week. Pure."""
    values: dict[datetime.datetime, tuple[datetime.datetime, float]] = {}
    for r in training.state.get("readings", []):
        if r.get("series") != training.target or not isinstance(r.get("value"), int | float):
            continue
        at = datetime.datetime.fromisoformat(str(r["event_time"]))
        known = datetime.datetime.fromisoformat(str(r.get("known_at") or r["event_time"]))
        held = values.get(at)
        if held is None or known >= held[0]:
            values[at] = (known, float(r["value"]))
    weeks = sorted(values)
    moves = {b: values[b][1] - values[a][1] for a, b in zip(weeks, weeks[1:], strict=False)}
    return weeks, moves


def correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Pearson's correlation; 0 when either side is flat or too short. Pure."""
    n = len(xs)
    if n < MIN_HISTORY or n != len(ys):
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0.0 or syy <= 0.0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sxx * syy)


@dataclass(frozen=True)
class Profile:
    """What the training split says about one candidate series."""

    threshold: float
    sign: int                   # sign of its correlation with the target's moves; 0 weak
    false_alarms: float


def profile(series: Series, weeks: Sequence[datetime.datetime],
            target_moves: Mapping[datetime.datetime, float], target_bar: float,
            q: float) -> Profile | None:
    """The series' training-split profile, or None with too little history. Pure.

    Only periods inside the training split's week grid count, so no held-out
    week moves the threshold.
    """
    moves = weekly_moves(series, weeks)
    if len(moves) < MIN_HISTORY:
        return None
    if is_flag(series):
        # A 0/1 flag: any flip is a move, however rare (a quantile of {0, 1}
        # moves would be 0 or 1, and neither ranks).
        if not any(moves.values()):
            return None
        bar = 0.5
    else:
        bar = quantile([abs(m) for m in moves.values()], q)
    if not math.isfinite(bar) or bar <= 0.0:
        return None
    shared = [w for w in moves if w in target_moves]
    r = correlation([moves[w] for w in shared], [target_moves[w] for w in shared])
    sign = 0 if abs(r) < MIN_CORRELATION else (1 if r > 0 else -1)
    alone = sum(1 for w in shared if abs(moves[w]) > bar and abs(target_moves[w]) <= target_bar)
    return Profile(threshold=bar, sign=sign, false_alarms=alone / len(shared) if shared else 0.0)


def is_flag(series: Series) -> bool:
    """Whether every value of *series* is 0 or 1 (a text signal's flag). Pure."""
    values = {v for vintages in series.values() for _, v in vintages if math.isfinite(v)}
    return bool(values) and values <= {0.0, 1.0}


def rank(contract: str, entries: Sequence[Entry],
         series_by_source: Mapping[str, Mapping[str, Series]],
         profiles: Mapping[tuple[str, str], Profile], *,
         price_moves: Mapping[str, float] | None = None,
         private: frozenset[str] = frozenset()) -> list[Candidate]:
    """The candidates that moved in each unexplained week, best first. Pure.

    *price_moves* maps a worklist week to the target's signed move over the
    week forecast from it (:func:`forecast_moves`); without it the direction
    is unknown.
    """
    out: list[Candidate] = []
    moves = price_moves or {}
    for entry in entries:
        if entry.explained or entry.contract != contract:
            continue
        week = datetime.datetime.fromisoformat(entry.week)
        forecast = datetime.datetime.fromisoformat(entry.next_week)
        start = week - (forecast - week)
        for source, named in sorted(series_by_source.items()):
            for name, series in sorted(named.items()):
                prof = profiles.get((source, name))
                if prof is None:
                    continue
                # Already visible when the forecast was made: the move into
                # the week, as known by then. Otherwise, as known now: the
                # move into the week (published late), then over the
                # forecast week.
                early = _move(series, start, week, known_by=week)
                if early is not None and abs(early) > prof.threshold:
                    tag, move = WARNS_AHEAD, early
                else:
                    late = next((m for m in (_move(series, start, week),
                                             _move(series, week, forecast))
                                 if m is not None and abs(m) > prof.threshold), None)
                    if late is None:
                        continue
                    tag, move = AFTER_THE_FACT, late
                price = moves.get(entry.week)
                direction = 0
                if prof.sign and price:
                    direction = 1 if (move > 0) == ((price > 0) == (prof.sign > 0)) else -1
                score = round(1.0 + 0.5 * direction - prof.false_alarms, 6)
                out.append(Candidate(contract=contract, week=entry.week, source=source,
                                     series=name, tag=tag, direction=direction,
                                     false_alarms=round(prof.false_alarms, 6), score=score,
                                     private=source in private))
    return sorted(out, key=lambda c: (c.week, -c.score, c.source, c.series))


def forecast_moves(target: Series, entries: Iterable[Entry]) -> dict[str, float]:
    """The target's signed move over the week each entry forecast, by the entry's week. Pure.

    Both weeks must hold a value, at its latest vintage: an older price is
    never carried forward, so a week without one is left out.
    """
    out: dict[str, float] = {}
    for entry in entries:
        before = target.get(datetime.datetime.fromisoformat(entry.week))
        after = target.get(datetime.datetime.fromisoformat(entry.next_week))
        if before and after and math.isfinite(after[-1][1] - before[-1][1]):
            out[entry.week] = after[-1][1] - before[-1][1]
    return out


def _move(series: Series, start: datetime.datetime, end: datetime.datetime,
          known_by: datetime.datetime | None = None) -> float | None:
    a = value_at(series, start, known_by)
    b = value_at(series, end, known_by)
    if a is None or b is None or not math.isfinite(b - a):
        return None
    return b - a


def report(summary: Summary) -> str:
    """Names, tags, counts and scores; never a value. Pure."""
    lines = [f"scout: {summary.weeks} unexplained week(s), {len(summary.captured)} source(s) "
             f"captured, {len(summary.skipped)} skipped, {summary.fetches} fetch(es), "
             f"{len(summary.candidates)} candidate(s) ({summary.new} new)"]
    if summary.no_direction:
        lines.append(f"  direction unknown: {summary.no_direction}")
    for source, why in sorted(summary.skipped.items()):
        lines.append(f"  skipped {source}: {why}")
    for tag in (WARNS_AHEAD, AFTER_THE_FACT):
        tagged = [c for c in summary.candidates if c.tag == tag]
        if tagged:
            lines.append(f"  {tag}:")
            lines += [f"    {c.week[:10]}  {c.source}/{c.series}  score {c.score:.2f}  "
                      f"direction {c.direction:+d}  false alarms {c.false_alarms:.0%}"
                      for c in tagged]
    return "\n".join(lines)


# --- I/O ------------------------------------------------------------------------


def write(path: pathlib.Path, candidates: Iterable[Candidate]) -> int:
    """Append the candidates not listed yet (contract, week, source, series); how many."""
    held: set[tuple[str, str, str, str]] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                held.add((row["contract"], row["week"], row["source"], row["series"]))
    new = []
    for c in candidates:
        key = (c.contract, c.week, c.source, c.series)
        if key not in held:
            held.add(key)
            new.append(c)
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for c in new:
                fh.write(json.dumps(c.to_json(), sort_keys=True) + "\n")
    return len(new)


def read(path: pathlib.Path = CANDIDATES) -> list[Candidate]:
    if not path.exists():
        return []
    return [Candidate(**json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@dataclass(frozen=True)
class Bounds:
    fetches: int
    per_source: int

    @classmethod
    def from_config(cls) -> Bounds:
        return cls(fetches=int(config.get("discovery.scout_max_fetches")),
                   per_source=int(config.get("discovery.scout_max_fetches_per_source")))


def text_traces(contract: str, approved: Mapping[str, sensor_sources.ApprovedSource],
                folder: pathlib.Path) -> dict[str, tuple[SourceRules, pathlib.Path]]:
    """The approved text sources' flag traces that exist for *contract*."""
    from sis import text_signals

    schema = text_signals.schema_for(contract)
    if schema is None:
        return {}
    out: dict[str, tuple[SourceRules, pathlib.Path]] = {}
    for source_id in approved:
        trace = folder / f"{source_id}.jsonl"
        if source_id in text_signals.TEXT_ADAPTERS and trace.is_file():
            out[source_id] = (schema.rules(source_id), trace)
    return out


def capture(adapter: SourceAdapter, gated: sensor_sources.GatedFetch, *, trace: pathlib.Path,
            now: datetime.datetime, budget: int, used: list[int] | None = None) -> tuple[int, str]:
    """One capture of *adapter*'s source into *trace*; (fetches used, report line).

    Raises on any failure; the caller logs it as a skip. Every fetch tried
    is counted in *used*, failed ones too, so a failing source cannot spend
    past the run's fetch limit. A source with no page to fetch is refused:
    its licence would go unchecked while its old trace is ranked.
    """
    urls = list(adapter.urls(now))[:budget]
    if not urls:
        raise ValueError("the adapter names no page to fetch, so its licence is unchecked")
    tried = used if used is not None else [0]
    fetched: list[Fetched] = []
    for url in urls:
        tried[0] += 1
        fetched.extend(adapter.parse(url, gated(adapter.source_id, url)))
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    added = sensor_trace.append(trace, lambda prior: sensor_trace.capture_lines(
        prior, fetched, adapter.rules, capture=f"{adapter.source_id}-{stamp}", fetched_at=now,
        published=adapter.published, provenance={"urls": urls}))
    return len(urls), sensor_trace.CaptureReport.of(added).report()


def _target_moves(target: str, entries: Sequence[Entry], trace: pathlib.Path | None,
                  rules: SourceRules | None) -> tuple[dict[str, float], str]:
    """The target's moves from its captured trace, and why there are none, if so."""
    if trace is None or rules is None:
        return {}, "no trace of the target was given"
    if target in rules.licensed:
        return {}, f"{target} is licensed, and the sign of its move is derived from it"
    if not trace.exists():
        return {}, f"no trace of {target} at {trace.name}"
    try:
        readings, absent = sensor_trace.read_back(sensor_trace.load(trace), rules)
    except Exception as exc:  # noqa: BLE001 - a broken trace costs the direction, not the run
        # Not the message: it may quote a line, and the trace holds licensed values.
        return {}, f"{trace.name} cannot be read ({type(exc).__name__})"
    moves = forecast_moves(by_period(readings, absent).get(target, {}), entries)
    return moves, "" if moves else f"the trace shows {target} in none of these weeks"


def run(contract: str, training: TrainingSplit, *, fetch: Callable[[str], str],
        adapters: Mapping[str, SourceAdapter] | None = None,
        approved: Mapping[str, sensor_sources.ApprovedSource] | None = None,
        worklist: pathlib.Path = WORKLIST, out: pathlib.Path = CANDIDATES,
        traces: pathlib.Path = TRACES, now: datetime.datetime | None = None,
        bounds: Bounds | None = None, q: float = DEFAULT_SHOCK_QUANTILE,
        target_trace: pathlib.Path | None = None, target_rules: SourceRules | None = None,
        page: Callable[[str, str], object] | None = None,
        text: pathlib.Path = TEXT_TRACES) -> Summary:
    """Capture each approved source with an adapter, rank, and append the candidates.

    *target_trace*, read by *target_rules*, is the trace the target was
    captured into: without it no candidate has a direction.
    """
    from sis import discovery

    adapters = ADAPTERS if adapters is None else adapters
    approved = sensor_sources.load() if approved is None else approved
    bounds = bounds or Bounds.from_config()
    now = now or datetime.datetime.now(datetime.UTC)
    summary = Summary()
    entries = [e for e in discovery.read(worklist) if e.contract == contract and not e.explained]
    summary.weeks = len(entries)
    if not entries:
        return summary
    gated = sensor_sources.GatedFetch(fetch, approved=approved, page=page)
    weeks, target_moves = training_weeks(training)
    target_bar = quantile([abs(m) for m in target_moves.values()], q) if target_moves else 0.0
    series_by_source: dict[str, dict[str, Series]] = {}
    profiles: dict[tuple[str, str], Profile] = {}
    licensed: set[str] = set()
    for source_id in sorted(approved):
        adapter = adapters.get(source_id)
        if adapter is None:
            summary.skipped[source_id] = "approved, but no adapter is written for it yet"
            continue
        left = min(bounds.per_source, bounds.fetches - summary.fetches)
        if left <= 0:
            summary.skipped[source_id] = "the run's fetch limit is reached"
            continue
        trace = traces / f"{source_id}.jsonl"
        tried = [0]
        try:
            _, line = capture(adapter, gated, trace=trace, now=now, budget=left, used=tried)
            summary.fetches += tried[0]
            summary.captured[source_id] = line
            readings, absent = sensor_trace.read_back(sensor_trace.load(trace), adapter.rules)
        except Exception as exc:  # noqa: BLE001 - a failing source is a skip, never a crash
            summary.fetches += tried[0]
            summary.skipped[source_id] = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        if adapter.rules.licensed:
            licensed.add(source_id)
        named = by_period(readings, absent)
        series_by_source[source_id] = dict(named)
    # Text signals' flags (OMNI-326), read from their traces: text_signals
    # captures them (and checks the licence) earlier in the same run.
    for source_id, (rules, trace) in sorted(text_traces(contract, approved, text).items()):
        try:
            readings, absent = sensor_trace.read_back(sensor_trace.load(trace), rules)
        except Exception as exc:  # noqa: BLE001 - a broken trace is a skip
            summary.skipped[source_id] = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        series_by_source.setdefault(source_id, {}).update(by_period(readings, absent))
    for source_id, by_name in series_by_source.items():
        for name, series in by_name.items():
            prof = profile(series, weeks, target_moves, target_bar, q)
            if prof is not None:
                profiles[(source_id, name)] = prof
    private = frozenset(s for s, e in approved.items() if e.cls == sensor_sources.PRIVATE)
    private |= licensed
    price_moves, summary.no_direction = _target_moves(training.target, entries, target_trace,
                                                      target_rules)
    summary.candidates = rank(contract, entries, series_by_source, profiles,
                              price_moves=price_moves, private=private)
    summary.new = write(out, summary.candidates)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sis.scout", description=__doc__.split(
        "\n", 1)[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("run", help="capture approved sources and rank them per week")
    cmd.add_argument("--contract", required=True)
    args = parser.parse_args(argv)

    from sis.adapters_real import EIA_RULES, EIA_TRACE, HttpDataFetch, sns_pager
    from sis.contract import REGISTERED_CONTRACTS, FeatureContract

    named = {c.name: c for c in REGISTERED_CONTRACTS}
    spec = named.get(args.contract)
    if not isinstance(spec, FeatureContract) or spec.training is None:
        print(f"{args.contract}: no forecasting contract with a training split", file=sys.stderr)
        return 2
    q = spec.shocks.quantile if spec.shocks is not None else DEFAULT_SHOCK_QUANTILE
    print(report(run(spec.name, spec.training, fetch=HttpDataFetch(), q=q, page=sns_pager(),
                     target_trace=EIA_TRACE, target_rules=EIA_RULES)))
    return 0


__all__ = ["ADAPTERS", "AFTER_THE_FACT", "CANDIDATES", "WARNS_AHEAD", "Bounds", "Candidate",
           "Profile", "SourceAdapter", "Summary", "by_period", "capture", "correlation",
           "forecast_moves", "main", "profile", "rank", "read", "report", "run", "training_weeks",
           "value_at", "weekly_moves", "write"]


if __name__ == "__main__":
    raise SystemExit(main())
