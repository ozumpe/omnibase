"""scripts/redraft_fixture.py — the weekly box's re-draft of an approved fixture (OMNI-215).

    poetry run python scripts/redraft_fixture.py --fixture ca_price_wholesale \\
        --trace PATH --out DIR --run-id 20270128T200000Z --release v0.13.0

The box-step document's ``redraft`` step runs this before the box's loop
starts. It drafts the same rotation ``build_fixture.py --rotate`` stages for a
human, after four checks no reader of ``specs/`` can make for itself:

1. The trace's history is untouched: the lines the approved README names by
   their sha256 are still the trace's first lines, and rebuild the committed
   ``private.json`` byte for byte.
2. The new weeks show the approved series and no other.
3. EIA's own file, downloaded again now, gives every value the trace added since
   the approved fixture, in the new weeks and in the training split, and none is
   dated before EIA can have released it. One EIA has revised since the last
   capture stops the job until a capture records the revision; a superseded
   vintage captured since the approval stops it until a human rotates by hand.
4. No new week is asked about once its answer was due out, or shows a price from
   the release that answers it.

It writes the draft's files under ``DIR/files`` and the line to sign as
``DIR/statement.json``, and prints one of:

- ``SIS_REDRAFT drafted <sha256 of the new private.json>``: exit 0;
- ``SIS_REDRAFT not-due <why>``, with too few fresh weeks: exit 0, nothing written;
- ``SIS_REDRAFT refused <why>``: exit 1, nothing written.

It writes nothing into ``specs/`` or staging, signs nothing, and never prints a
value: some are licensed. ``infra/aws/attest_fixture.py`` signs, with a key this
box cannot use; ``scripts/adopt_fixture.py`` promotes.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

# Allow running as a plain script, as build_fixture.py does.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import build_fixture  # noqa: E402

from sis import fixture_attestation as fa  # noqa: E402
from sis import sensor_trace  # noqa: E402
from sis.adapters_real import (  # noqa: E402
    EASTERN,
    EIA_RULES,
    EIA_SERIES,
    EIABulk,
    EIASensor,
    eia_published,
    eia_soonest,
    fetch_eia_bulk,
)
from sis.backtest import PRIVATE_INDEX, sha256_hex  # noqa: E402
from sis.clock import parse_event_time  # noqa: E402
from sis.fixture_builder import (  # noqa: E402
    FixtureRefused,
    Question,
    ReleaseCalendar,
    build,
    trace_digest,
)

Lines = list[dict[str, Any]]


def approved_history(lines: Lines, readme: str) -> Lines:
    """The first lines of the trace, those the approved fixture was built from. Pure.

    A trace is only appended to, whole captures at a time, so they are still
    its start; the README holds their digest.
    """
    want = fa.approved_trace(readme)
    ends = [n for n, line in enumerate(lines) if line["kind"] == "capture" and n]
    for end in [*ends, len(lines)]:
        if trace_digest(lines[:end]) == want:
            return lines[:end]
    raise FixtureRefused("the trace no longer starts with the lines the approved fixture "
                         "was built from")


def check_reproduces(name: str, fixture: build_fixture.Fixture, history: Lines,
                     calendar: ReleaseCalendar, weeks: Sequence[datetime.date],
                     committed: str) -> None:
    """Refuse unless today's code rebuilds the approved private index from its own trace."""
    question = replace(fixture, first=weeks[0]).ask(weeks[-1])
    again = build(history, EIA_RULES, calendar, question, name=name,
                  spec_ref=fixture.spec_ref, private=True).files[PRIVATE_INDEX]
    if again != committed:
        raise FixtureRefused(f"the approved {name} no longer rebuilds byte for byte from the "
                             "trace it was built from")


def fetched_now(fetch: Callable[[pathlib.Path], EIABulk]) -> tuple[Lines, str]:
    """Every value EIA's file, downloaded now, gives, as trace lines, and its sha256."""
    with tempfile.TemporaryDirectory(prefix="sis-redraft-") as scratch:
        empty = pathlib.Path(scratch) / "eia.jsonl"
        report = EIASensor(empty, fetch=fetch).capture()
        lines = sensor_trace.load(empty)
    if report.refused or report.missing:
        raise FixtureRefused(f"EIA's file is not whole: {report.refused} value(s) refused, "
                             f"{len(report.missing)} series missing")
    [capture] = [line for line in lines if line["kind"] == "capture"]
    return lines, str(capture["provenance"]["sha256"])


def _date(line: Mapping[str, Any], key: str = "event_time") -> datetime.datetime:
    return parse_event_time(str(line[key]), where=key)


def _said(line: Mapping[str, Any]) -> tuple[str, object]:
    return str(line["kind"]), line["value"] if line["kind"] == "reading" else line["marker"]


def _named(periods: set[str]) -> str:
    first = sorted(periods)
    return f"{', '.join(first[:3])}{', …' if len(first) > 3 else ''}"


def check_against_source(held: Lines, approved: int, now: Lines, question: Question,
                         first: datetime.date) -> None:
    """Refuse unless the trace says what EIA says, and said it no sooner than EIA did. Pure.

    The first *approved* lines of *held* are the history a human approved. The
    lines after them come from the bucket, which the loop's own role can write,
    and the hash chain only shows that they agree with each other. So every one
    in a period the draft can show, training split included (from *first*), must
    - give the value EIA's file gives (*now*). A vintage EIA has since revised is
      refused too: nothing here can tell it from an invented one;
    - have been known no sooner than EIA can have released it
      (:func:`sis.adapters_real.eia_soonest`), and not be marked reconstructed: a
      series the trace already watched never is.
    And the trace must hold, at EIA's present value, every period up to the last
    question's own week.
    """
    shown = (question.inputs or frozenset()) | {question.target}
    start = min(first, question.first - question.horizon - question.lookback)
    end = question.last + datetime.timedelta(days=1)

    def in_view(line: Mapping[str, Any]) -> bool:
        return (line["kind"] != "capture" and line["series"] in shown
                and start <= _date(line).astimezone(EASTERN).date() <= end)

    def name(line: Mapping[str, Any]) -> str:
        return f"{line['series']} {str(line['event_time'])[:10]}"

    source = {(line["series"], _date(line)): line for line in now if in_view(line)}
    latest = {(line["series"], _date(line)): line for line in held if in_view(line)}
    differs = {name(line) for key, line in latest.items()
               if key not in source or _said(source[key]) != _said(line)}
    if differs:
        raise FixtureRefused(
            f"EIA now says otherwise than the trace for {len(differs)} period(s) the draft can "
            f"show ({_named(differs)}); a later run sees them once a capture has recorded them")
    asked = question.last - question.horizon
    absent = {name(line) for key, line in source.items()
              if key not in latest and _date(line).astimezone(EASTERN).date() <= asked}
    if absent:
        raise FixtureRefused(f"the trace lacks {len(absent)} period(s) EIA gives and the draft "
                             f"can show ({_named(absent)})")
    added = [line for line in held[approved:] if in_view(line)]
    other = {name(line) for line in added
             if _said(source[line["series"], _date(line)]) != _said(line)}
    if other:
        raise FixtureRefused(
            f"since the approved fixture, the trace gave {len(other)} period(s) a value EIA's "
            f"file does not hold now ({_named(other)}): revised since, or never EIA's. A human "
            "looks at it and rotates by hand")
    early = {name(line) for line in added if line["reconstructed"]
             or _date(line, "known_at") < eia_soonest(str(line["series"]), _date(line))}
    if early:
        raise FixtureRefused(f"the trace says {len(early)} value(s) were known before EIA can "
                             f"have released them ({_named(early)})")


def check_no_answer_shown(files: Mapping[str, str], target: str) -> None:
    """Refuse an episode asked once its answer was out, or showing the answer's own release. Pure.

    The retail prices of a week come out together, so another city's price for
    the week asked about all but gives California's. A trace whose captures are
    whole never shows one; a trace that holds one series back would.
    """
    def release(series: str) -> tuple[object, ...]:
        spec = EIA_SERIES[series]
        return spec.release_days, spec.release_at, spec.release_weekday

    for path, text in sorted(files.items()):
        if not path.endswith("_fixture.json"):
            continue
        name = path.rsplit("/", 1)[-1].removesuffix("_fixture.json")
        week = datetime.date.fromisoformat(name)
        [state] = json.loads(text)["args"]
        due = eia_published(target, datetime.datetime.combine(
            week, datetime.time(), tzinfo=EASTERN))
        if _date(state, "as_of") > due:
            raise FixtureRefused(f"the question about {week} would be asked after its answer "
                                 "was due out")
        if any(release(str(r["series"])) == release(target)
               and _date(r).astimezone(EASTERN).date() >= week
               for r in [*state["readings"], *state["absent"]]):
            raise FixtureRefused(f"the question about {week} would show a price from the "
                                 "release that answers it")


def redraft(name: str, trace: pathlib.Path, *, run_id: str, release: str,
            calendar: pathlib.Path | None = None,
            fetch: Callable[[pathlib.Path], EIABulk] = fetch_eia_bulk,
            ) -> tuple[fa.Statement, Mapping[str, str]]:
    """The re-draft of *name* and what to sign about it, or :class:`FixtureRefused`."""
    fixture = build_fixture.FIXTURES[name]
    weeks = build_fixture._committed_weeks(name) if fixture.private else ()
    if not weeks:
        raise FixtureRefused(f"{name} has no approved private fixture: a new one is a "
                             "human's to review, its licence included")
    specs = build_fixture.SPECS / name
    readme = (specs / "README.md").read_text(encoding="utf-8")
    committed = (specs / PRIVATE_INDEX).read_text(encoding="utf-8")
    question = fixture.question
    if (question.inputs or frozenset()) | {question.target} != fa.approved_series(readme):
        raise FixtureRefused(f"{name} would show other series than the approved fixture")
    lines = sensor_trace.load(trace)
    if not lines:
        raise FixtureRefused(f"no trace at {trace}")
    made = build_fixture.draft_rotation(
        name, lines, build_fixture.checked_calendar(calendar or fixture.calendar), fixture, weeks)
    history = approved_history(lines, readme)
    check_reproduces(name, fixture, history,
                     ReleaseCalendar.parse((specs / "release_calendar.json")
                                           .read_text(encoding="utf-8")), weeks, committed)
    files = made.draft.files
    check_no_answer_shown(files, made.question.target)
    now, source = fetched_now(fetch)
    check_against_source(lines, len(history), now, made.question, made.first)
    return fa.Statement(
        fixture=name, spec_ref=fixture.spec_ref, replaces=sha256_hex(committed),
        files={path: sha256_hex(files[path]) for path in sorted(fa.PUBLIC_FILES)},
        series=tuple(sorted(fa.approved_series(files["README.md"]))),
        first=made.episodes[0].isoformat(), last=made.episodes[-1].isoformat(),
        episodes=len(made.episodes), trace=trace_digest(lines), source=source,
        release=release, run_id=run_id), files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/redraft_fixture.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", required=True, choices=sorted(build_fixture.FIXTURES))
    parser.add_argument("--trace", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True, help="a new directory")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--release", required=True, help="the release tag this runs from")
    parser.add_argument("--calendar", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)
    try:
        statement, files = redraft(args.fixture, args.trace, run_id=args.run_id,
                                   release=args.release, calendar=args.calendar)
        fa.Statement.parse(statement.text())   # what the promotion will refuse, refuse now
    except build_fixture.NotEnoughWeeks as exc:
        print(f"SIS_REDRAFT not-due {exc}")
        return 0
    except Exception as exc:  # noqa: BLE001 - every failure is one line to the signer
        kind = "" if isinstance(exc, FixtureRefused) else f"{type(exc).__name__}: "
        print(f"SIS_REDRAFT refused {kind}{' '.join(str(exc).split())[:1500]}")
        return 1
    for path, text in files.items():
        where = args.out / "files" / path
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text(text, encoding="utf-8")
    (args.out / "statement.json").write_text(statement.text() + "\n", encoding="utf-8")
    print(f"SIS_REDRAFT drafted {json.loads(statement.text())['files'][PRIVATE_INDEX]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
