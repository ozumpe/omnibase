"""scripts/redraft_fixture.py — the weekly box's re-draft of an approved fixture (OMNI-215).

    poetry run python scripts/redraft_fixture.py --fixture ca_price_wholesale \\
        --trace PATH --out DIR --run-id 20270128T200000Z --release v0.13.0

The box-step document's ``redraft`` step runs this before the box's loop
starts. It drafts the same rotation ``build_fixture.py --rotate`` stages for a
human, after three checks no reader of ``specs/`` can make for itself:

1. The trace's history is untouched: the lines the approved README names by
   their sha256 are still the trace's first lines, and rebuild the committed
   ``private.json`` byte for byte.
2. The new weeks show the approved series and no other.
3. EIA's own file, downloaded again now, agrees with every value the new weeks
   show. One it has revised since the last capture stops the job; the week's
   capture then records the revision, and the next run goes on from there.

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
import shutil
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
from sis.adapters_real import EIA_RULES, EIABulk, EIASensor, fetch_eia_bulk  # noqa: E402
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


def changed_since(held: Lines, appended: Lines, question: Question) -> list[str]:
    """What a fresh capture said differently about a period *question* can show. Pure.

    *appended* are the lines a capture of the publisher's file, taken now, adds
    to *held*: new periods, which the draft does not show, and changed ones.
    """
    shown = (question.inputs or frozenset()) | {question.target}
    start = question.first - question.horizon - question.lookback
    before = {(line["series"], line["event_time"]) for line in held if line["kind"] != "capture"}
    return sorted({
        f"{line['series']} {str(line['event_time'])[:10]}" for line in appended
        if line["kind"] != "capture" and line["series"] in shown
        and (line["series"], line["event_time"]) in before
        and start <= parse_event_time(str(line["event_time"]), where="event_time").date()
        <= question.last + datetime.timedelta(days=1)})


def compare_with_source(trace: pathlib.Path, held: Lines, question: Question,
                        fetch: Callable[[pathlib.Path], EIABulk]) -> str:
    """Refuse if EIA's file, fetched now, disagrees with the trace; return its sha256."""
    with tempfile.TemporaryDirectory(prefix="sis-redraft-") as scratch:
        copy = pathlib.Path(scratch) / "eia.jsonl"
        shutil.copyfile(trace, copy)
        report = EIASensor(copy, fetch=fetch).capture()
        appended = sensor_trace.load(copy)[len(held):]
    if report.refused or report.vanished or report.missing:
        raise FixtureRefused(f"EIA's file is not whole: {report.refused} value(s) refused, "
                             f"{report.vanished} vanished, {len(report.missing)} series missing")
    changed = changed_since(held, appended, question)
    if changed:
        raise FixtureRefused(
            f"EIA now says otherwise than the trace for {len(changed)} period(s) the new weeks "
            f"show ({', '.join(changed[:3])}{', …' if len(changed) > 3 else ''}); the next run "
            "sees them once this week's capture has recorded them")
    [capture] = [line for line in appended if line["kind"] == "capture"]
    return str(capture["provenance"]["sha256"])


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
    check_reproduces(name, fixture, approved_history(lines, readme),
                     ReleaseCalendar.parse((specs / "release_calendar.json")
                                           .read_text(encoding="utf-8")), weeks, committed)
    source = compare_with_source(trace, lines, made.question, fetch)
    files = made.draft.files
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
