"""sis.adoption — a ranked series becomes a staged contract input (OMNI-325, story 2).

The last step of sensor discovery (``docs/SENSOR_ADOPTION.md``). The scout
ranks the series of approved sources per unexplained week
(``runtime/discovery/candidates.jsonl``). This module picks the best one for
a contract, adds it as one input column to the contract's held-out fixture
(and its training split, where the series may be git-tracked), checks that
nothing else changed (:mod:`sis.fixture_columns`), and stages the result in
``runtime/contract_staging/`` through :func:`sis.contract_author.stage`.

**Nothing here writes ``specs/``.** In mode ``human`` (the only mode so far)
a human reviews the staged change and promotes it with the digest
``python -m sis.contract_author review`` prints, as for any contract.

**Pick** (:func:`pick`): a "warns ahead" series before an "explains after
the fact" one, then the higher score, then fewer false alarms. Only a source
in ``specs/sensor_sources.json`` qualifies, and a series already rejected or
adopted for the contract on the same held-out weeks is skipped.

**The ledger** (``runtime/discovery/adoptions.jsonl``) records each staged,
rejected and adopted series with the held-out weeks it was tried on
(:func:`weeks_key`), so a rotation to new weeks lets a rejected series be
tried again.

Guardrail code (POLICY-FORBIDDEN): it chooses what goes into the exam.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import pathlib
import sys
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass

from sis import fixture_columns, holdout, sensor_sources, sensor_trace
from sis.backtest import Backtest
from sis.backtest import holdout as held_out
from sis.fixture_builder import FixtureRefused
from sis.paths import PROJECT_ROOT, RUNTIME_DIR
from sis.ports import Reading
from sis.scout import AFTER_THE_FACT, CANDIDATES, TEXT_TRACES, TRACES, WARNS_AHEAD, Candidate
from sis.sensor_input import Absent, SourceRules

LEDGER = RUNTIME_DIR / "discovery" / "adoptions.jsonl"
STAGED, REJECTED, ADOPTED = "staged", "rejected", "adopted"
STATES = (STAGED, REJECTED, ADOPTED)
_TAG_ORDER = {WARNS_AHEAD: 0, AFTER_THE_FACT: 1}


@dataclass(frozen=True)
class Record:
    """One line of the ledger."""

    contract: str
    source: str
    series: str
    weeks: str                  # weeks_key() of the held-out weeks it was tried on
    state: str                  # STAGED, REJECTED or ADOPTED
    at: str                     # ISO time
    digest: str = ""            # the staged manifest's digest
    reason: str = ""

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"adoption state {self.state!r} is not one of {STATES}")


# --- pure parts ----------------------------------------------------------------


def weeks_key(backtests: Sequence[Backtest]) -> str:
    """The held-out weeks, as one digest: the same weeks give the same key. Pure."""
    names = sorted(b.name for b in held_out(tuple(backtests)))
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def closed(records: Iterable[Record], contract: str, weeks: str) -> frozenset[tuple[str, str]]:
    """The (source, series) already rejected or adopted on these weeks. Pure."""
    return frozenset((r.source, r.series) for r in records
                     if r.contract == contract and r.weeks == weeks
                     and r.state in (REJECTED, ADOPTED))


def pick(candidates: Iterable[Candidate], *, contract: str, approved: AbstractSet[str],
         skip: AbstractSet[tuple[str, str]] = frozenset()) -> Candidate | None:
    """The series to try next for *contract*, or None. Pure."""
    eligible = [c for c in candidates if c.contract == contract and c.source in approved
                and (c.source, c.series) not in skip and c.tag in _TAG_ORDER]
    if not eligible:
        return None
    return min(eligible, key=lambda c: (_TAG_ORDER[c.tag], -c.score, c.false_alarms,
                                        c.source, c.series))


def _relative(path: str, directory: str) -> str:
    prefix = directory.rstrip("/") + "/"
    if not path.startswith(prefix):
        raise FixtureRefused(f"{path} is not inside {directory}/")
    return path[len(prefix):]


# --- I/O -----------------------------------------------------------------------


def read_ledger(path: pathlib.Path = LEDGER) -> list[Record]:
    if not path.exists():
        return []
    return [Record(**json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def append(path: pathlib.Path, record: Record) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(record), sort_keys=True) + "\n")


def contract_files(name: str, backtests: Sequence[Backtest], *,
                   root: pathlib.Path = PROJECT_ROOT) -> dict[str, str]:
    """The contract files a column change touches, relative to ``specs/<name>/``.

    A private episode file must match the digest its index lists, so a
    stale or tampered local copy is refused before anything is staged.
    """
    directory = f"specs/{name}"
    files: dict[str, str] = {}
    for b in backtests:
        for path, digest in ((b.fixture, b.fixture_sha256), (b.expect, b.expect_sha256)):
            data = (root / path).read_bytes()
            if digest is not None and hashlib.sha256(data).hexdigest() != digest:
                raise FixtureRefused(f"{path} is not the file its index lists")
            files[_relative(path, directory)] = data.decode("utf-8")
    for extra in (fixture_columns.PRIVATE_INDEX, fixture_columns.TRAINING,
                  fixture_columns.LINEAGE_FILE):
        found = root / directory / extra
        if found.is_file():
            files[extra] = found.read_text(encoding="utf-8")
    return files


def series_input(contract: str, source: str, series: str, *, traces: pathlib.Path = TRACES,
                 text: pathlib.Path = TEXT_TRACES
                 ) -> tuple[SourceRules, list[Reading], list[Absent]]:
    """The source's rules and every vintage of *series* its trace holds."""
    from sis import scout, text_signals

    adapter = scout.ADAPTERS.get(source)
    if adapter is not None:
        rules, trace = adapter.rules, traces / f"{source}.jsonl"
    elif source in text_signals.TEXT_ADAPTERS and contract in text_signals.SCHEMAS:
        rules, trace = text_signals.SCHEMAS[contract].rules(source), text / f"{source}.jsonl"
    else:
        raise FixtureRefused(f"{source}: no adapter is written for it, so no rules to read by")
    if not trace.is_file():
        raise FixtureRefused(f"{source}: no captured trace at {trace}")
    readings, absent = sensor_trace.read_back(sensor_trace.load(trace), rules)
    return (rules, [r for r in readings if r.series == series],
            [a for a in absent if a.series == series])


@dataclass(frozen=True)
class Staged:
    candidate: Candidate
    digest: str                 # the staged manifest's digest, for promote --digest
    directory: pathlib.Path
    files: tuple[str, ...]


def stage(name: str, backtests: Sequence[Backtest], *,
          candidates: Iterable[Candidate],
          approved: Mapping[str, sensor_sources.ApprovedSource],
          ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
          text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
          root: pathlib.Path = PROJECT_ROOT, now: datetime.datetime | None = None
          ) -> Staged | None:
    """Pick a series for contract *name*, stage the column change, and record it.

    Returns None when no series qualifies. Never writes ``specs/``.
    """
    from sis import contract_author

    weeks = weeks_key(backtests)
    choice = pick(candidates, contract=name, approved=frozenset(approved),
                  skip=closed(read_ledger(ledger), name, weeks))
    if choice is None:
        return None
    rules, readings, absent = series_input(name, choice.source, choice.series,
                                           traces=traces, text=text)
    digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    if digest is None:
        raise FixtureRefused(f"{name} has no held-out episodes to add a column to")
    old = contract_files(name, backtests, root=root)
    private = approved[choice.source].cls == sensor_sources.PRIVATE or choice.private
    new = fixture_columns.add_column_to_contract(
        old, choice.series, readings, absent, rules, current_digest=digest,
        training=not private)
    draft = contract_author.ContractDraft(
        name=name, spec_ref=f"sensor adoption {choice.source}/{choice.series} (OMNI-325)",
        files=new)
    staged = contract_author.stage(draft, staging_dir=staging_dir)
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    append(ledger, Record(contract=name, source=choice.source, series=choice.series,
                          weeks=weeks, state=STAGED, at=at, digest=staged.digest))
    return Staged(candidate=choice, digest=staged.digest, directory=staged.directory,
                  files=staged.files)


def conclude(name: str, backtests: Sequence[Backtest], *, source: str, series: str,
             state: str, reason: str, ledger: pathlib.Path = LEDGER,
             now: datetime.datetime | None = None) -> Record:
    """Record a tried series as rejected or adopted on the contract's weeks."""
    if state not in (REJECTED, ADOPTED):
        raise ValueError(f"conclude takes {REJECTED!r} or {ADOPTED!r}, not {state!r}")
    record = Record(contract=name, source=source, series=series, weeks=weeks_key(backtests),
                    state=state, at=(now or datetime.datetime.now(datetime.UTC)).isoformat(),
                    reason=reason)
    append(ledger, record)
    return record


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m sis.adoption stage|reject|adopted --contract NAME``."""
    parser = argparse.ArgumentParser(prog="python -m sis.adoption", description=main.__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("stage", help="stage the best candidate series as a new input")
    cmd.add_argument("--contract", required=True)
    for state in (REJECTED, ADOPTED):
        end = sub.add_parser("reject" if state == REJECTED else state,
                             help=f"record a tried series as {state}")
        end.add_argument("--contract", required=True)
        end.add_argument("--source", required=True)
        end.add_argument("--series", required=True)
        end.add_argument("--reason", required=True)
    args = parser.parse_args(argv)

    from sis.contract import REGISTERED_CONTRACTS, FeatureContract
    from sis.scout import read

    spec = {c.name: c for c in REGISTERED_CONTRACTS}.get(args.contract)
    if not isinstance(spec, FeatureContract):
        print(f"{args.contract}: no forecasting contract by that name", file=sys.stderr)
        return 2
    if args.command != "stage":
        state = REJECTED if args.command == "reject" else ADOPTED
        conclude(spec.name, spec.backtests, source=args.source, series=args.series,
                 state=state, reason=args.reason)
        print(f"{args.source}/{args.series}: recorded as {state} for {spec.name}")
        return 0
    try:
        staged = stage(spec.name, spec.backtests, candidates=read(CANDIDATES),
                       approved=sensor_sources.load())
    except (FixtureRefused, OSError, ValueError) as exc:
        print(f"{spec.name}: nothing staged: {exc}", file=sys.stderr)
        return 1
    if staged is None:
        print(f"{spec.name}: no approved candidate series left to try on these weeks")
        return 0
    c = staged.candidate
    print(f"{spec.name}: staged {c.source}/{c.series} ({c.tag}, score {c.score:.2f}) as a new "
          f"input in {staged.directory}\n"
          f"  review:  python -m sis.contract_author review {spec.name}\n"
          f"  promote: python -m sis.contract_author promote {spec.name} "
          f"--digest {staged.digest} --reason \"...\"")
    return 0


__all__ = ["ADOPTED", "LEDGER", "REJECTED", "STAGED", "Record", "Staged", "closed",
           "conclude", "contract_files", "main", "pick", "read_ledger", "series_input",
           "stage", "weeks_key"]


if __name__ == "__main__":
    raise SystemExit(main())
