"""sis.discovery — the worklist of weeks the twin can't explain (OMNI-322, sensor discovery 1).

The futility stop (:mod:`sis.futility`) says "likely missing input" and stops
paying for retrains. This module writes down *which weeks* that input would
have to explain, so a later step (a human, or the discovery epic OMNI-321's
next stories) can go looking for it. It is offline: it reads local files,
calls no source, no model and no port, and decides nothing.

**A week is listed** when the live predictor's absolute error on it is above
the contract's shock threshold, or when the futility stop has fired for the
contract and the week is one of its worst (:func:`sis.futility.worst_weeks`).
Only the most recently scored predictor counts, each week at its latest
revision, as the futility page reads it.

**The threshold comes from the training split only**: the *quantile* of the
target's absolute weekly moves there (:func:`sis.backtest.target_changes`,
:func:`sis.scoring.shock_threshold`), the contract's shock quantile when it
has one. No held-out answer, and no scored error, is an argument to it, as
with OMNI-320's shock rule.

**A listed week is explained** when a known input already moved with it over
the week forecast (after ``week``, up to ``next_week``): the OMNI-227
refinery-outage flag is set, or an input series moved by more than the same
quantile of its own training-split moves. Otherwise it is unexplained: the
question sensor discovery exists to answer. The inputs are the training
split's series less the target, the target's own parts (the LA and San
Francisco retail prices make up the California average, so they move with
every miss and explain none) and any licensed series.

**The licence.** A licensed series (the LA spot price) never explains a week
and never reaches the worklist; :func:`write` refuses an entry that names one.
The entries hold week dates, the size of a miss on the public California
price, the threshold and series names, never an input's value.

**The file** is ``runtime/discovery/worklist.jsonl`` (gitignored), one row per
contract and week, append-only: a week already listed is not listed again, so
re-running adds nothing.

Deciding is pure (:func:`threshold`, :func:`worklist`); :func:`run` reads the
episodic store, the earlier runs' logs and the two traces, and appends.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import math
import pathlib
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sis import futility, sensor_trace
from sis.backtest import TrainingSplit, target_changes
from sis.episodic import EpisodicEvent, EpisodicStore, ScoredWeek
from sis.events import EVENT_RULES, EVENTS_TRACE, REFINERY_OUTAGE
from sis.paths import RUNTIME_DIR
from sis.prediction_error import CALIFORNIA
from sis.scoring import DEFAULT_SHOCK_QUANTILE, shock_threshold
from sis.sensor_input import SourceRules

if TYPE_CHECKING:
    from sis.contract import FeatureContract

WORKLIST = RUNTIME_DIR / "discovery" / "worklist.jsonl"

# Where a listed week came from.
ERROR_SERIES = "error_series"
FUTILITY = "futility"

# Series that are parts of a target, so they move with every miss of it and
# explain none: the LA and San Francisco retail prices average into California's.
PARTS: Mapping[str, frozenset[str]] = {
    CALIFORNIA: frozenset({"PET.EMM_EPMRR_PTE_Y05LA_DPG.W", "PET.EMM_EPMRR_PTE_Y05SF_DPG.W"}),
}

Values = Mapping[str, Mapping[datetime.datetime, float]]


@dataclass(frozen=True)
class Entry:
    """One week the worklist asks about."""

    contract: str
    week: str                       # ISO: the last week the predictor was shown
    next_week: str                  # ISO: the week it forecast
    error: float                    # the absolute miss on the target
    threshold: float                # the training split's shock threshold
    explained: bool
    explained_by: tuple[str, ...]   # the inputs that moved with it
    sources: tuple[str, ...]        # ERROR_SERIES and/or FUTILITY

    def to_json(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "explained_by": list(self.explained_by),
                "sources": list(self.sources)}

    @staticmethod
    def from_json(data: Mapping[str, Any]) -> Entry:
        return Entry(contract=str(data["contract"]), week=str(data["week"]),
                     next_week=str(data["next_week"]), error=float(data["error"]),
                     threshold=float(data["threshold"]), explained=bool(data["explained"]),
                     explained_by=tuple(map(str, data["explained_by"])),
                     sources=tuple(map(str, data["sources"])))


def threshold(training: TrainingSplit, q: float = DEFAULT_SHOCK_QUANTILE) -> float:
    """The target's shock threshold: the *q* quantile of its training-split moves. Pure."""
    return shock_threshold(target_changes(training), q)


def contract_threshold(contract: FeatureContract) -> float:
    """*contract*'s threshold, at its shock quantile when it has one. Pure.

    Reads ``contract.training`` and nothing else: the held-out fixture cannot
    move it.
    """
    if contract.training is None:
        raise ValueError(f"{contract.name} has no training split to fit a threshold on")
    q = contract.shocks.quantile if contract.shocks is not None else DEFAULT_SHOCK_QUANTILE
    return threshold(contract.training, q)


def explaining_inputs(contract: str, training: TrainingSplit, *,
                      licensed: frozenset[str]) -> tuple[str, ...]:
    """The training split's series that may explain a miss of its target. Pure.

    Every series it shows, less the target, the target's parts and *licensed*.
    """
    shown = {str(r["series"]) for r in training.state.get("readings", []) if r.get("series")}
    left_out = {training.target, *PARTS.get(training.target, ()), *licensed}
    return tuple(sorted(shown - left_out))


def input_thresholds(training: TrainingSplit, inputs: Iterable[str],
                     q: float = DEFAULT_SHOCK_QUANTILE) -> dict[str, float]:
    """Each input's own shock threshold from the training split. Pure.

    An input with too little history there (or that never moves) gets none,
    and so explains nothing.
    """
    out: dict[str, float] = {}
    for series in inputs:
        try:
            out[series] = shock_threshold(
                target_changes(dataclasses.replace(training, target=series)), q)
        except ValueError:
            continue
    return out


def _at_or_before(points: Mapping[datetime.datetime, float], t: datetime.datetime
                  ) -> tuple[datetime.datetime, float] | None:
    held = [(at, value) for at, value in points.items() if at <= t]
    return max(held) if held else None


def jumped(values: Values, thresholds: Mapping[str, float], week: datetime.datetime,
           next_week: datetime.datetime) -> tuple[str, ...]:
    """The inputs that moved past their threshold over the week forecast. Pure.

    The move is from the input's last value at or before *week* to its last
    value after *week* and at or before *next_week*. A stale baseline more than
    1.5 forecast periods earlier than *after* is skipped so multi-week drift is
    never compared against a weekly shock threshold.
    """
    out = []
    max_gap = (next_week - week) * 1.5
    for series, bar in sorted(thresholds.items()):
        points = values.get(series, {})
        before = _at_or_before(points, week)
        after = _at_or_before(points, next_week)
        if before is None or after is None or after[0] <= week:
            continue
        if max_gap > datetime.timedelta(0) and after[0] - before[0] > max_gap:
            continue
        if abs(after[1] - before[1]) > bar:
            out.append(series)
    return tuple(out)


def flagged(flags: Mapping[datetime.datetime, float], week: datetime.datetime,
            next_week: datetime.datetime) -> bool:
    """Whether the refinery-outage flag is set for a week after *week*, up to *next_week*. Pure."""
    return any(week < at <= next_week and value >= 1.0 for at, value in flags.items())


def futility_stopped(events: Iterable[EpisodicEvent], contract: str) -> bool:
    """Whether the futility stop has fired for *contract* since its last reset. Pure."""
    own = sorted((e for e in events if e.contract == contract
                  and e.outcome in (futility.FUTILE_STOPPED, futility.FUTILITY_RESET)),
                 key=lambda e: datetime.datetime.fromisoformat(e.ts))
    return bool(own) and own[-1].outcome == futility.FUTILE_STOPPED


def worklist(rows: Iterable[ScoredWeek], events: Iterable[EpisodicEvent], *, contract: str,
             training: TrainingSplit, inputs: Sequence[str], values: Values,
             flags: Mapping[datetime.datetime, float],
             licensed: frozenset[str] = frozenset(),
             q: float = DEFAULT_SHOCK_QUANTILE) -> list[Entry]:
    """The weeks of *contract* that need explaining, largest miss first. Pure.

    *rows* is the scored error series; *events* the episodic records (this
    box's and earlier runs'); *values* the inputs' observed values by week;
    *flags* the refinery-outage flags by week.
    """
    rows = list(rows)
    bar = threshold(training, q)
    allowed = [s for s in inputs if s not in licensed]
    bars = input_thresholds(training, allowed, q)
    scored = futility.worst_weeks(rows, training.target, k=max(len(rows), 1),
                                  contract=contract)
    sources: dict[str, list[str]] = {}
    by_week = {row.week: row for row in scored}
    for row in scored:
        if abs(row.error or 0.0) > bar:
            sources.setdefault(row.week, []).append(ERROR_SERIES)
    if futility_stopped(events, contract):
        for row in futility.worst_weeks(rows, training.target, contract=contract):
            sources.setdefault(row.week, []).append(FUTILITY)
    out = []
    for week, came_from in sources.items():
        row = by_week[week]
        at = datetime.datetime.fromisoformat(row.week)
        forecast = datetime.datetime.fromisoformat(row.next_week)
        by = ((REFINERY_OUTAGE,) if flagged(flags, at, forecast) else ()) \
            + jumped(values, bars, at, forecast)
        out.append(Entry(contract=contract, week=row.week, next_week=row.next_week,
                         error=abs(row.error or 0.0), threshold=bar, explained=bool(by),
                         explained_by=by, sources=tuple(came_from)))
    return sorted(out, key=lambda e: (-e.error, e.week))


def read(path: pathlib.Path = WORKLIST) -> list[Entry]:
    """The worklist's entries, in the file's order (by week within a write)."""
    if not path.exists():
        return []
    return [Entry.from_json(json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write(path: pathlib.Path, entries: Iterable[Entry], *,
          licensed: frozenset[str] | None = None) -> int:
    """Append the entries whose contract and week are not listed yet; how many were new.

    Refuses an entry that names a licensed series (by default, EIA's).
    """
    if licensed is None:
        from sis.adapters_real import EIA_RULES  # lazy: a declaration, no network
        licensed = EIA_RULES.licensed
    entries = list(entries)
    for entry in entries:
        named = sorted(set(entry.explained_by) & licensed)
        if named:
            raise ValueError(f"{', '.join(named)}: licensed, never written to the worklist")
    held = {(e.contract, e.week) for e in read(path)}
    new: list[Entry] = []
    for entry in sorted(entries, key=lambda e: e.week):
        key = (entry.contract, entry.week)
        if key not in held:
            held.add(key)
            new.append(entry)
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for entry in new:
                fh.write(json.dumps(entry.to_json(), sort_keys=True) + "\n")
    return len(new)


def _latest_values(lines: Sequence[Mapping[str, Any]], rules: SourceRules
                   ) -> dict[str, dict[datetime.datetime, float]]:
    """Each series' latest vintage per week from a trace; a later blanking removes it."""
    readings, absent = sensor_trace.read_back(lines, rules)
    stamped: dict[tuple[str, datetime.datetime], tuple[datetime.datetime, float | None]] = {}
    outcomes: list[tuple[str, datetime.datetime, datetime.datetime, float | None]] = [
        (r.series, r.event_time, r.known_at, r.value) for r in readings]
    outcomes += [(a.series, a.event_time, a.known_at, None) for a in absent]
    for series, event_time, known_at, value in outcomes:
        held = stamped.get((series, event_time))
        if held is None or known_at >= held[0]:
            stamped[(series, event_time)] = (known_at, value)
    out: dict[str, dict[datetime.datetime, float]] = {}
    for (series, event_time), (_, value) in stamped.items():
        if value is not None and math.isfinite(value):
            out.setdefault(series, {})[event_time] = value
    return out


def _trace_values(path: pathlib.Path, rules: SourceRules
                  ) -> dict[str, dict[datetime.datetime, float]]:
    if not path.exists():
        return {}
    return _latest_values(sensor_trace.load(path), rules)


@dataclass(frozen=True)
class Summary:
    """What one run listed."""

    contract: str
    entries: tuple[Entry, ...]
    new: int
    public: bool = True       # whether the target may be shown week by week

    @property
    def listed(self) -> int:
        return len(self.entries)

    @property
    def unexplained(self) -> int:
        return sum(1 for e in self.entries if not e.explained)


def run(contract: str, training: TrainingSplit, *, store: EpisodicStore,
        history_dir: pathlib.Path | None = None, eia_trace: pathlib.Path | None = None,
        events_trace: pathlib.Path = EVENTS_TRACE, path: pathlib.Path = WORKLIST,
        inputs: Sequence[str] | None = None, q: float = DEFAULT_SHOCK_QUANTILE) -> Summary:
    """Read the store, the earlier runs' logs and the traces; append the new weeks."""
    from sis.adapters_real import EIA_RULES, EIA_TRACE  # lazy: declarations, no network
    from sis.holdout import recorded_events

    licensed = EIA_RULES.licensed
    chosen = inputs if inputs is not None else explaining_inputs(contract, training,
                                                                 licensed=licensed)
    values = _trace_values(eia_trace if eia_trace is not None else EIA_TRACE, EIA_RULES)
    flags = _trace_values(events_trace, EVENT_RULES).get(REFINERY_OUTAGE, {})
    entries = worklist(store.scored(), recorded_events(store, history_dir), contract=contract,
                       training=training, inputs=chosen, values=values, flags=flags,
                       licensed=licensed, q=q)
    public = training.target not in licensed
    new = write(path, entries, licensed=licensed) if public else 0
    return Summary(contract, tuple(entries), new, public=public)


def describe(summary: Summary) -> str:
    """A short summary: counts, and the weeks when the target is public."""
    explained = summary.listed - summary.unexplained
    lines = [f"{summary.contract}: {summary.listed} week(s) to explain ({explained} explained, "
             f"{summary.unexplained} unexplained), {summary.new} new"]
    if summary.public:
        for e in summary.entries:
            why = f"explained by {', '.join(e.explained_by)}" if e.explained else "unexplained"
            lines.append(f"  {e.week[:10]}  miss {e.error:.3f} (bar {e.threshold:.3f})  "
                         f"{why}  [{', '.join(e.sources)}]")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sis.discovery", description=__doc__.split(
        "\n", 1)[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("worklist", help="list the weeks the twin can't explain")
    cmd.add_argument("--contract", required=True)
    args = parser.parse_args(argv)

    from sis.contract import REGISTERED_CONTRACTS, FeatureContract
    from sis.episodic import get_episodic_store

    named = {c.name: c for c in REGISTERED_CONTRACTS}
    contract = named.get(args.contract)
    if not isinstance(contract, FeatureContract) or contract.training is None:
        print(f"{args.contract}: no forecasting contract with a training split "
              "(the threshold is fitted on it)", file=sys.stderr)
        return 2
    q = contract.shocks.quantile if contract.shocks is not None else DEFAULT_SHOCK_QUANTILE
    print(describe(run(contract.name, contract.training, store=get_episodic_store(), q=q)))
    return 0


__all__ = ["ERROR_SERIES", "FUTILITY", "PARTS", "WORKLIST", "Entry", "Summary",
           "contract_threshold", "describe", "explaining_inputs", "flagged",
           "futility_stopped", "input_thresholds", "jumped", "main", "read", "run",
           "threshold", "worklist", "write"]


if __name__ == "__main__":
    raise SystemExit(main())
