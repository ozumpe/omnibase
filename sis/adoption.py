"""sis.adoption — a ranked series becomes a staged contract input (OMNI-325, story 2).

The last step of sensor discovery (``docs/SENSOR_ADOPTION.md``). The scout
ranks the series of approved sources per unexplained week
(``runtime/discovery/candidates.jsonl``). This module picks the best one for
a contract, adds it as one input column to the contract's held-out fixture
(and its training split, where the series may be git-tracked), checks that
nothing else changed (:mod:`sis.fixture_columns`), and stages the result in
``runtime/contract_staging/`` through :func:`sis.contract_author.stage`.

**Who writes ``specs/``** is ``policy.sensor_adoption`` (host-only: env or
CLI). In ``human`` (the default) a human reviews the staged change and
promotes it with the digest ``python -m sis.contract_author review`` prints,
as for any contract. In ``auto_new_approved`` the loop promotes it itself
(:func:`auto_promote`), but only a change that is exactly one new column
from a source still in the approved file, checked again from the files on
disk; anything else stops at a human in every mode.

**Settling** (:func:`settle`): once the column is in ``specs/``, the first
holdout judgement on the new fixture decides. Accepted: the series is
adopted. Rejected: it is recorded as rejected and the column comes out again
(:func:`revert`), from a copy of the files kept when it was staged and
checked to be exactly the live contract less the column. The lineage keeps
the judgements spent on the column's fixture, so a revert gives none back.
In ``human`` the revert is staged for a human; in ``auto_new_approved`` the
loop promotes it. Each automatic write pages through the Notifier.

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
from dataclasses import asdict, dataclass, replace
from typing import Any

from sis import fixture_columns, holdout, sensor_sources, sensor_trace
from sis.backtest import Backtest
from sis.backtest import holdout as held_out
from sis.episodic import ACCEPTED_OUTCOMES, EpisodicEvent
from sis.fixture_builder import FixtureRefused
from sis.paths import PROJECT_ROOT, RUNTIME_DIR
from sis.ports import Reading, RequiresHumanApproval
from sis.scout import AFTER_THE_FACT, CANDIDATES, TEXT_TRACES, TRACES, WARNS_AHEAD, Candidate
from sis.sensor_input import Absent, SourceRules

LEDGER = RUNTIME_DIR / "discovery" / "adoptions.jsonl"
# The contract files as they were before each staged column, by manifest digest.
BACKUPS = RUNTIME_DIR / "discovery" / "adoption_backups"
STAGED, PROMOTED, REJECTED, ADOPTED, REVERTED = (
    "staged", "promoted", "rejected", "adopted", "reverted")
STATES = (STAGED, PROMOTED, REJECTED, ADOPTED, REVERTED)
SETTING = "policy.sensor_adoption"
HUMAN, AUTO = "human", "auto_new_approved"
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
    fixture: str = ""           # the held-out fixture digest with the column in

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


def mode() -> str:
    """The configured adoption mode; anything but ``auto_new_approved`` is ``human``."""
    from sis import config

    return AUTO if config.get(SETTING) == AUTO else HUMAN


def live(records: Sequence[Record], contract: str, fixture: str) -> Record | None:
    """The staged change whose column is the contract's fixture now, if not settled. Pure.

    *fixture* is the contract's held-out fixture digest as it is now.
    """
    settled = {r.digest for r in records if r.state in (REJECTED, ADOPTED)}
    for r in reversed(records):
        if r.contract == contract and r.state == STAGED and r.fixture == fixture:
            return None if r.digest in settled else r
    return None


def verdict(events: Iterable[EpisodicEvent], contract: str, fixture: str) -> str | None:
    """ADOPTED or REJECTED from the first holdout judgement on *fixture*, else None. Pure."""
    for event in events:
        if event.contract == contract and event.holdout_digest == fixture \
                and holdout.judged_holdout(event):
            return ADOPTED if event.outcome in ACCEPTED_OUTCOMES else REJECTED
    return None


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


def fixture_digest(name: str, backtests: Sequence[Backtest], files: Mapping[str, str]) -> str:
    """The held-out fixture digest *files* (a contract's, as from
    :func:`contract_files`) would have, by :func:`sis.holdout.fixture_digest`."""
    directory = f"specs/{name}"

    def text(path: str) -> str:
        return files[_relative(path, directory)]

    moved = [replace(b, fixture_sha256=_sha(text(b.fixture)) if b.fixture_sha256 else None,
                     expect_sha256=_sha(text(b.expect)) if b.expect_sha256 else None)
             for b in backtests]
    digest = holdout.fixture_digest(moved, lambda p: text(p).encode("utf-8"))
    if digest is None:
        raise FixtureRefused(f"{name} has no held-out episodes")
    return digest


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    old = contract_files(name, backtests, root=root)
    digest = fixture_digest(name, backtests, old)
    private = approved[choice.source].cls == sensor_sources.PRIVATE or choice.private
    new = fixture_columns.add_column_to_contract(
        old, choice.series, readings, absent, rules, current_digest=digest,
        training=not private)
    draft = contract_author.ContractDraft(
        name=name, spec_ref=f"sensor adoption {choice.source}/{choice.series} (OMNI-325)",
        files=new)
    staged = contract_author.stage(draft, staging_dir=staging_dir)
    _write_backup(ledger, name, staged.digest, old)
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    append(ledger, Record(contract=name, source=choice.source, series=choice.series,
                          weeks=weeks, state=STAGED, at=at, digest=staged.digest,
                          fixture=fixture_digest(name, backtests, new)))
    return Staged(candidate=choice, digest=staged.digest, directory=staged.directory,
                  files=staged.files)


def _backup_path(ledger: pathlib.Path, name: str, digest: str) -> pathlib.Path:
    # Kept beside the ledger, so a test's ledger keeps its own backups.
    base = BACKUPS if ledger == LEDGER else ledger.parent / BACKUPS.name
    return base / name / f"{digest}.json"


def _write_backup(ledger: pathlib.Path, name: str, digest: str, files: Mapping[str, str]
                  ) -> None:
    path = _backup_path(ledger, name, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"files": dict(files)}, sort_keys=True), encoding="utf-8")


def _staged_files(directory: pathlib.Path, files: Iterable[str]) -> dict[str, str]:
    return {rel: (directory / rel).read_text(encoding="utf-8") for rel in files}


def _latest_staged(records: Sequence[Record], name: str) -> Record:
    for r in reversed(records):
        if r.contract == name and r.state == STAGED:
            return r
    raise FixtureRefused(f"{name}: nothing is staged")


def auto_promote(name: str, backtests: Sequence[Backtest], *, setting: str,
                 approved: Mapping[str, sensor_sources.ApprovedSource],
                 ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
                 text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
                 root: pathlib.Path = PROJECT_ROOT,
                 page: Any = None, now: datetime.datetime | None = None) -> Record:
    """Write the last staged column into ``specs/`` without a human, in ``auto_new_approved``.

    Refused in any other mode, for a source no longer approved, for a staged
    change that is not the recorded one, and for anything but exactly one new
    column on the live contract, checked again from the staged files.
    """
    from sis import contract_author

    if setting != AUTO:
        raise RequiresHumanApproval(
            f"{name}: {SETTING} is {setting!r}; a human promotes the staged column")
    record = _latest_staged(read_ledger(ledger), name)
    if record.source not in approved:
        raise RequiresHumanApproval(f"{record.source} is not in the approved sources file")
    staged = contract_author.load_staged(name, staging_dir=staging_dir)
    if staged.digest != record.digest:
        raise RequiresHumanApproval(f"{name}: the staged change is not the one recorded")
    new = _staged_files(staged.directory, staged.files)
    old = contract_files(name, backtests, root=root)
    rules = series_input(name, record.source, record.series, traces=traces, text=text)[0]
    fixture_columns.check_contract_change(old, new, record.series, rules,
                                          current_digest=fixture_digest(name, backtests, old))
    contract_author.promote(staged, approved=True, digest=record.digest,
                            specs_dir=root / "specs")
    done = replace(record, state=PROMOTED,
                   at=(now or datetime.datetime.now(datetime.UTC)).isoformat(),
                   reason=f"{AUTO}: one new column from an approved source")
    append(ledger, done)
    _page(page, f"omnibase adopted {record.source}/{record.series} into {name}",
          f"{SETTING}={AUTO} wrote one new input column into specs/{name}/ "
          f"(staged digest {record.digest}). The next holdout judgement on the new "
          "fixture decides; a failed one removes the column again.")
    return done


def _page(page: Any, title: str, body: str) -> None:
    if page is not None:
        page(title, body)


def settle(name: str, backtests: Sequence[Backtest], events: Iterable[EpisodicEvent], *,
           setting: str, ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
           text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
           root: pathlib.Path = PROJECT_ROOT, page: Any = None,
           now: datetime.datetime | None = None) -> Record | None:
    """Record the verdict on a live column, and take it out again if it lost.

    None while there is no live column or no judgement on it yet.
    """
    records = read_ledger(ledger)
    current = contract_files(name, backtests, root=root)
    fixture = fixture_digest(name, backtests, current)
    record = live(records, name, fixture)
    if record is None:
        return None
    outcome = verdict(events, name, fixture)
    if outcome is None:
        return None
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    done = replace(record, state=outcome, at=at,
                   reason="the first holdout judgement on the new fixture "
                          + ("passed" if outcome == ADOPTED else "failed"))
    if outcome == ADOPTED:
        append(ledger, done)
        return done
    # Reverted (or staged for a human) before anything is recorded, so a
    # revert that is refused is tried again on the next settle.
    digest = revert(name, backtests, done, setting=setting, ledger=ledger, traces=traces,
                    text=text, staging_dir=staging_dir, root=root, page=page)
    append(ledger, done)
    if setting == AUTO:
        append(ledger, replace(done, state=REVERTED, digest=digest,
                               reason="column removed after a failed judgement"))
    return done


def revert(name: str, backtests: Sequence[Backtest], record: Record, *, setting: str,
           ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
           text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
           root: pathlib.Path = PROJECT_ROOT, page: Any = None) -> str:
    """Stage the contract as it was before *record*'s column; promote it in auto mode.

    The kept copy must be exactly the live contract less the column, so a
    tampered copy is refused. Returns the staged revert's digest.
    """
    from sis import contract_author

    path = _backup_path(ledger, name, record.digest)
    before: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))["files"]
    current = contract_files(name, backtests, root=root)
    rules = series_input(name, record.source, record.series, traces=traces, text=text)[0]
    fixture_columns.check_contract_change(
        before, current, record.series, rules,
        current_digest=fixture_digest(name, backtests, before))
    carried = (fixture_columns.read_lineage(before[fixture_columns.LINEAGE_FILE])
               if fixture_columns.LINEAGE_FILE in before else frozenset())
    restored = {**before, fixture_columns.LINEAGE_FILE: fixture_columns.lineage_after(
        fixture_digest(name, backtests, current), carried)}
    draft = contract_author.ContractDraft(
        name=name, spec_ref=f"revert sensor adoption {record.source}/{record.series} "
                            "(OMNI-325)", files=restored)
    staged = contract_author.stage(draft, staging_dir=staging_dir)
    if setting == AUTO:
        contract_author.promote(staged, approved=True, digest=staged.digest,
                                specs_dir=root / "specs")
        _page(page, f"omnibase removed {record.source}/{record.series} from {name}",
              f"The first holdout judgement with the new column failed, so {SETTING}="
              f"{AUTO} restored specs/{name}/ as it was (revert digest {staged.digest}).")
    return staged.digest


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
    """``python -m sis.adoption stage|settle|reject|adopted --contract NAME``."""
    parser = argparse.ArgumentParser(prog="python -m sis.adoption", description=main.__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("stage", help="stage the best candidate series as a new input")
    cmd.add_argument("--contract", required=True)
    done = sub.add_parser("settle", help="record the verdict on a live column; revert a loser")
    done.add_argument("--contract", required=True)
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
    from sis.adapters_real import sns_pager

    setting = mode()
    if args.command == "settle":
        from sis.episodic import get_episodic_store

        try:
            settled = settle(spec.name, spec.backtests,
                             holdout.recorded_events(get_episodic_store()),
                             setting=setting, page=sns_pager())
        except (FixtureRefused, OSError, ValueError) as exc:
            print(f"{spec.name}: not settled: {exc}", file=sys.stderr)
            return 1
        if settled is None:
            print(f"{spec.name}: no live sensor column with a verdict to settle")
        elif settled.state == REJECTED and setting != AUTO:
            print(f"{spec.name}: {settled.source}/{settled.series} lost its judgement; the "
                  f"revert is staged: python -m sis.contract_author review {spec.name}")
        else:
            print(f"{spec.name}: {settled.source}/{settled.series} {settled.state}")
        return 0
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
    if setting == AUTO:
        try:
            auto_promote(spec.name, spec.backtests, setting=setting,
                         approved=sensor_sources.load(), page=sns_pager())
        except (FixtureRefused, OSError, ValueError, RequiresHumanApproval) as exc:
            print(f"{spec.name}: staged {c.source}/{c.series} but not promoted: {exc}",
                  file=sys.stderr)
            return 1
        print(f"{spec.name}: adopted {c.source}/{c.series} into specs/{spec.name}/ "
              f"({AUTO}); the next holdout judgement decides")
        return 0
    print(f"{spec.name}: staged {c.source}/{c.series} ({c.tag}, score {c.score:.2f}) as a new "
          f"input in {staged.directory}\n"
          f"  review:  python -m sis.contract_author review {spec.name}\n"
          f"  promote: python -m sis.contract_author promote {spec.name} "
          f"--digest {staged.digest} --reason \"...\"")
    return 0


__all__ = ["ADOPTED", "AUTO", "HUMAN", "LEDGER", "PROMOTED", "REJECTED", "REVERTED", "SETTING",
           "STAGED", "Record", "Staged", "auto_promote", "closed", "conclude",
           "contract_files", "fixture_digest", "live", "main", "mode", "pick", "read_ledger",
           "revert", "series_input", "settle", "stage", "verdict", "weeks_key"]


if __name__ == "__main__":
    raise SystemExit(main())
