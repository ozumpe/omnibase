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
as for any contract. In ``auto_new_approved`` the ``settle`` command promotes
it (:func:`promote_passed`), but only once a model passed on it from staging,
and only a change that is exactly one new column from a source still in the
approved file, checked again from the files on disk; anything else stops at a
human in every mode.

**Settling** (:func:`settle`): once the column is in ``specs/``, the holdout
judgements on the new fixture decide (:func:`verdict`). A model that passed
and was merged: the series is adopted. A candidate the backtest gate
rejected: it is recorded as rejected and then the column comes out again
(:func:`revert`; one cut short is tried again on the next settle), from a
copy of the files kept when it was staged and checked to be exactly the live
contract less the column. The lineage keeps the judgements spent on the
column's fixture, so a revert gives none back.
In ``human`` the revert is staged for a human; in ``auto_new_approved`` the
loop promotes it. Each automatic write goes into the operator audit log and
pages through the Notifier.

**Judged from staging** (OMNI-350, :mod:`sis.staged_exam`): a candidate may be
judged on the staged column before ``specs/`` is written (:func:`verified` is
the check before it). :func:`settle_staged` then keeps a column that helped a
model pass for a human to promote, and drops one that lost. A column that
passed there is adopted once it is promoted. A cycle does this by itself for
the contract a column is staged for (OMNI-367, :mod:`sis.staged_cycle`).

**One change at a time.** A new column is refused while the last one is
unsettled or its revert is pending, and the command takes the run lock
(:mod:`sis.run_lock`), so ``specs/`` never changes under a running gate.

**The files are the fixture's**, not the contract's: contracts judged on one
fixture (:func:`sis.holdout.fixture_home`) share the column, its lineage and
the staging directory named for it.

**Between ephemeral boxes** (OMNI-349) the ledger, the kept copies and the
staging folder travel through the private bucket. A staged column that still
waits is never replaced (:func:`awaiting`), and in ``human`` each newly staged
change pages once.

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
import re
import shutil
import sys
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, replace
from typing import Any

from sis import fixture_columns, holdout, sensor_sources, sensor_trace
from sis.atomic import write_text_atomic
from sis.backtest import Backtest
from sis.backtest import holdout as held_out
from sis.episodic import STAGED_PASS, EpisodicEvent
from sis.fixture_builder import FixtureRefused
from sis.holdout import weeks_key
from sis.paths import PROJECT_ROOT, RUNTIME_DIR
from sis.ports import Reading, RequiresHumanApproval
from sis.scout import AFTER_THE_FACT, CANDIDATES, TEXT_TRACES, TRACES, WARNS_AHEAD, Candidate
from sis.sensor_input import Absent, SourceRules

LEDGER = RUNTIME_DIR / "discovery" / "adoptions.jsonl"
# The contract files as they were before each staged column, by manifest digest.
BACKUPS = RUNTIME_DIR / "discovery" / "adoption_backups"
STAGED, PASSED, PROMOTED, REJECTED, ADOPTED, REVERTED = (
    "staged", "passed", "promoted", "rejected", "adopted", "reverted")
STATES = (STAGED, PASSED, PROMOTED, REJECTED, ADOPTED, REVERTED)
SETTING = "policy.sensor_adoption"
HUMAN, AUTO = "human", "auto_new_approved"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# What the episodic log says of a held PR's end (sis.org).
_MERGED = frozenset({"human_merged", "agent_merged"})
_DECLINED = frozenset({"human_declined", "pr_vanished"})
_TAG_ORDER = {WARNS_AHEAD: 0, AFTER_THE_FACT: 1}


@dataclass(frozen=True)
class Record:
    """One line of the ledger."""

    contract: str
    source: str
    series: str
    weeks: str                  # weeks_key() of the held-out weeks it was tried on
    state: str                  # one of STATES
    at: str                     # ISO time
    digest: str = ""            # the staged manifest's digest
    reason: str = ""
    fixture: str = ""           # the held-out fixture digest with the column in
    private: bool = False       # whether the column may be git-tracked
    licence: str = ""           # the approved licence's sha256 when it was staged
    tag: str = ""               # the scout's tag and score when it was staged
    score: float | None = None

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"adoption state {self.state!r} is not one of {STATES}")


class NotYet(FixtureRefused):
    """Nothing is wrong: the last change waits for its review, verdict or revert."""


# --- pure parts ----------------------------------------------------------------


def closed(records: Iterable[Record], contract: str | AbstractSet[str],
           weeks: str) -> frozenset[tuple[str, str]]:
    """The (source, series) already rejected or adopted on these weeks. Pure."""
    allowed = {contract} if isinstance(contract, str) else contract
    return frozenset((r.source, r.series) for r in records
                     if r.contract in allowed and r.weeks == weeks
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


def live(records: Sequence[Record], fixture: str) -> tuple[Record, str] | None:
    """The staged change whose column is in the fixture now, and where it stands. Pure.

    *fixture* is the held-out fixture digest as it is now. The state is
    STAGED while no verdict is recorded, REJECTED while its revert is
    pending, and ADOPTED once it stays. None when the last change is not in.
    """
    for r in reversed(records):
        if r.state == STAGED and r.fixture == fixture:
            return r, next((e.state for e in reversed(records) if e.digest == r.digest
                            and e.state in (REJECTED, ADOPTED)), STAGED)
    return None


def awaiting(records: Sequence[Record], staged: str, fixture: str, weeks: str) -> Record | None:
    """The column staged under digest *staged*, if it still waits to be judged or promoted. Pure.

    *fixture* and *weeks* are the contract's as it is now. None once the column
    is in, once anything was decided on it, and after a rotation to other weeks,
    for which it was not built.
    """
    about = [r for r in records if staged and r.digest == staged]
    if not about or any(r.state not in (STAGED, PASSED) for r in about):
        return None
    last = about[-1]
    return last if last.weeks == weeks and last.fixture != fixture else None


def verdict(events: Iterable[EpisodicEvent],
            contract: str | AbstractSet[str], fixture: str) -> str | None:
    """ADOPTED or REJECTED from the judgements on *fixture*, else None. Pure.

    REJECTED only for a candidate the backtest gate itself refused: a broken
    sandbox, a review, a canary or a cycle with nothing to build says nothing
    about the column. ADOPTED only once a model that passed on it is merged.
    One that passed and waits for its merge holds the verdict open; if its PR
    is declined and no other waits, the next judgement decides. A feature
    step that passed holds nothing open: it has no PR to wait for. Read in
    time order, each cycle once, since the records of several runs are joined
    file by file. *contract* may name one contract or sibling contracts sharing
    *fixture* (OMNI-378).
    """
    allowed = {contract} if isinstance(contract, str) else contract
    seen: set[str] = set()
    waiting: set[str] = set()       # the PRs of candidates that passed
    for event in sorted(events, key=lambda e: e.ts):
        if event.contract not in allowed or event.cycle_id in seen:
            continue
        seen.add(event.cycle_id)
        if event.outcome in _MERGED and event.pr_id in waiting:
            return ADOPTED
        if event.outcome in _DECLINED and event.pr_id in waiting:
            waiting.discard(event.pr_id)
        if event.holdout_digest != fixture or not holdout.judged_holdout(event):
            continue
        if event.outcome == "promoted":
            return ADOPTED
        if event.outcome == "verified_awaiting_human_merge" and event.pr_id:
            waiting.add(event.pr_id)
        elif event.reject_gate == "backtest" and not waiting:
            return REJECTED
    return None


def staged_verdict(events: Iterable[EpisodicEvent],
                   contract: str | AbstractSet[str], fixture: str) -> str | None:
    """PASSED or REJECTED from the judgements made from staging on *fixture*, else None. Pure.

    The first one that says something about the column decides, as in
    :func:`verdict`: a pass, or a candidate the backtest gate itself refused.
    *contract* may name one contract or a set of sibling contracts sharing
    *fixture* (OMNI-378).
    """
    allowed = {contract} if isinstance(contract, str) else contract
    for event in sorted(events, key=lambda e: e.ts):
        if event.contract not in allowed or event.holdout_digest != fixture \
                or event.staged_weeks is None or not holdout.judged_holdout(event):
            continue
        if event.outcome == STAGED_PASS:
            return PASSED
        if event.reject_gate == "backtest":
            return REJECTED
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


def _home(backtests: Sequence[Backtest]) -> str:
    """The name of the directory under ``specs/`` that holds the fixture, or a refusal.

    It is also the name the change is staged and promoted under.
    """
    home = holdout.fixture_home(backtests)
    parts = pathlib.PurePosixPath(home or "").parts
    if len(parts) != 2 or parts[0] != "specs":
        raise FixtureRefused("the held-out fixture is not in one directory under specs/")
    return parts[1]


def contract_files(backtests: Sequence[Backtest], *,
                   root: pathlib.Path = PROJECT_ROOT) -> dict[str, str]:
    """The files a column change touches, relative to the fixture's directory.

    A private episode file must match the digest its index lists, so a
    stale or tampered local copy is refused before anything is staged.
    """
    directory = f"specs/{_home(backtests)}"
    files: dict[str, str] = {}
    for b in backtests:
        for path, digest in ((b.fixture, b.fixture_sha256), (b.expect, b.expect_sha256)):
            data = (root / path).read_bytes()
            if digest is not None and hashlib.sha256(data).hexdigest() != digest:
                raise FixtureRefused(
                    f"{path} is not the file its index lists. If a promotion was cut short, "
                    f"finish it: python -m sis.contract_author review {_home(backtests)}")
            files[_relative(path, directory)] = data.decode("utf-8")
    for extra in (fixture_columns.PRIVATE_INDEX, fixture_columns.TRAINING,
                  fixture_columns.LINEAGE_FILE):
        found = root / directory / extra
        if found.is_file():
            files[extra] = found.read_text(encoding="utf-8")
    return files


def fixture_digest(backtests: Sequence[Backtest], files: Mapping[str, str]) -> str:
    """The held-out fixture digest *files* (as from :func:`contract_files`)
    would have, by :func:`sis.holdout.fixture_digest`."""
    directory = f"specs/{_home(backtests)}"

    def text(path: str) -> str:
        return files[_relative(path, directory)]

    moved = [replace(b, fixture_sha256=_sha(text(b.fixture)) if b.fixture_sha256 else None,
                     expect_sha256=_sha(text(b.expect)) if b.expect_sha256 else None)
             for b in backtests]
    digest = holdout.fixture_digest(moved, lambda p: text(p).encode("utf-8"))
    if digest is None:
        raise FixtureRefused("the contract has no held-out episodes")
    return digest


def _week_names(backtests: Sequence[Backtest]) -> list[str]:
    return [b.name for b in held_out(tuple(backtests))]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def series_input(contract: str, source: str, series: str, *, home: str = "",
                 traces: pathlib.Path = TRACES, text: pathlib.Path = TEXT_TRACES
                 ) -> tuple[SourceRules, list[Reading], list[Absent]]:
    """The source's rules and every vintage of *series* its trace holds.

    A text source's schema is found under the contract, else under *home*, the
    contract whose fixture it is judged on.
    """
    from sis import scout, text_signals

    adapter = scout.ADAPTERS.get(source)
    if adapter is not None:
        rules, trace = adapter.rules, traces / f"{source}.jsonl"
    elif source in text_signals.TEXT_ADAPTERS and (
            schema := text_signals.SCHEMAS.get(contract, text_signals.SCHEMAS.get(home))):
        rules, trace = schema.rules(source), text / f"{source}.jsonl"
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
          root: pathlib.Path = PROJECT_ROOT, page: Any = None,
          now: datetime.datetime | None = None) -> Staged | None:
    """Pick a series for contract *name*, stage the column change, and record it.

    Returns None when no series qualifies. Never writes ``specs/``. Refused
    while the last column is unsettled or waits for its revert: a second one
    could not be judged apart from it, and staging would replace the revert.
    Also refused while the last one waits for its judgement or promotion. In
    ``human`` a newly staged column pages.
    """
    from sis import contract_author

    home = _home(backtests)
    old = contract_files(backtests, root=root)
    digest = fixture_digest(backtests, old)
    records = read_ledger(ledger)
    if (current := live(records, digest)) is not None and current[1] != ADOPTED:
        raise NotYet(
            f"{current[0].source}/{current[0].series} is in specs/{home}/ and "
            + ("its revert is pending" if current[1] == REJECTED else "has no verdict yet")
            + f": python -m sis.adoption settle --contract {current[0].contract}")

    weeks = weeks_key(backtests)
    if (waits := awaiting(records, staged_digest(home, staging_dir),
                          digest, weeks)) is not None:
        raise NotYet(f"{waits.source}/{waits.series} is staged for {waits.contract} and waits for "
                     "a review or its judgement "
                     f"(digest {waits.digest}): python -m sis.contract_author review {home}")
    # Another contract on the same fixture may have adopted or rejected a series already.
    shown = _series(old)
    siblings = _siblings(name, home, records, ledger=ledger)
    choice = pick((c for c in candidates if c.series not in shown), contract=name,
                  approved=frozenset(approved), skip=closed(records, siblings, weeks))
    if choice is None:
        return None
    rules, readings, absent = series_input(name, choice.source, choice.series, home=home,
                                           traces=traces, text=text)
    source = approved[choice.source]
    private = (source.cls == sensor_sources.PRIVATE or choice.private
               or choice.series in rules.licensed)
    new = fixture_columns.add_column_to_contract(
        old, choice.series, readings, absent, rules, current_digest=digest,
        weeks=_week_names(backtests), private=private)
    draft = contract_author.ContractDraft(
        name=home, spec_ref=f"sensor adoption {choice.source}/{choice.series} (OMNI-325)",
        files=new)
    staged = contract_author.stage(draft, staging_dir=staging_dir)
    write_text_atomic(_backup_path(ledger, home, staged.digest),
                      json.dumps({"files": old}, sort_keys=True))
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    record = Record(contract=name, source=choice.source, series=choice.series,
                    weeks=weeks, state=STAGED, at=at, digest=staged.digest,
                    fixture=fixture_digest(backtests, new), private=private,
                    licence=source.licence_sha256, tag=choice.tag, score=choice.score)
    append(ledger, record)
    if mode() == HUMAN:
        _page_review(page, record, home, staged.digest, "a new input column")
    return Staged(candidate=choice, digest=staged.digest, directory=staged.directory,
                  files=staged.files)


def staged_digest(home: str, staging_dir: pathlib.Path | None) -> str:
    """The digest of what is staged for *home*, or "" for nothing.

    A manifest that is there but does not read is refused (``ValueError``):
    it may be the change someone is reviewing.
    """
    from sis import contract_author

    try:
        return contract_author.load_staged(home, staging_dir=staging_dir).digest
    except FileNotFoundError:
        return ""


def _page_review(page: Any, record: Record, home: str, digest: str, what: str) -> None:
    """Ask a human to review a staged change. Names and scores, never a value."""
    score = "not recorded" if record.score is None else f"{record.score:.2f}"
    _page(page, f"omnibase staged {what} for {home}: review it",
          f"Contract {record.contract}, source {record.source}, series {record.series}, "
          f"tag {record.tag or 'not recorded'}, score {score}, staged digest {digest}. "
          "Nothing changes until you promote it: docs/SENSOR_ADOPTION.md, "
          "\"Reviewing a change the AWS run staged\".")


def _siblings(name: str, home: str, records: Iterable[Record] = (), *,
              ledger: pathlib.Path = LEDGER) -> frozenset[str]:
    """*name*, *home*, and any sibling contract sharing ``specs/<home>/`` (OMNI-378)."""
    from sis.contract import REGISTERED_CONTRACTS, FeatureContract

    shared = {
        c.name for c in REGISTERED_CONTRACTS
        if isinstance(c, FeatureContract) and c.backtests
        and holdout.fixture_home(c.backtests) == f"specs/{home}"
    }
    base = BACKUPS if ledger == LEDGER else ledger.parent / BACKUPS.name
    from_backups = {
        r.contract for r in records
        if r.digest and _SHA256.match(r.digest) and (base / home / f"{r.digest}.json").is_file()
    }
    return frozenset({name, home, *shared, *from_backups})


def _backup_path(ledger: pathlib.Path, name: str, digest: str) -> pathlib.Path:
    # Kept beside the ledger, so a test's ledger keeps its own backups.
    if not _SHA256.match(digest):
        raise FixtureRefused(f"{digest!r} is not a staged change's digest")
    base = BACKUPS if ledger == LEDGER else ledger.parent / BACKUPS.name
    path = base / name / f"{digest}.json"
    if any(p.is_symlink() for p in (base, path.parent, path)):
        raise FixtureRefused(f"{path}: a kept copy is never read or written through a symlink")
    return path


def _series(files: Mapping[str, str]) -> frozenset[str]:
    """Every series the fixture's episodes show."""
    return frozenset(str(r["series"]) for path, text in files.items()
                     if path.endswith("_fixture.json") for state in json.loads(text)["args"]
                     for r in [*state["readings"], *state.get("absent", [])])


def _read_backup(path: pathlib.Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise FixtureRefused(f"{path}: the kept copy cannot be read as JSON") from exc
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict) or not all(isinstance(v, str) for v in files.values()):
        raise FixtureRefused(f"{path}: the kept copy does not map files to their text")
    return files


def _staged_files(directory: pathlib.Path, files: Iterable[str]) -> dict[str, str]:
    return {rel: (directory / rel).read_text(encoding="utf-8") for rel in files}


def _latest_staged(records: Sequence[Record], name: str) -> Record:
    for r in reversed(records):
        if r.contract == name and r.state == STAGED:
            return r
    raise FixtureRefused(f"{name}: nothing is staged")


@dataclass(frozen=True)
class Change:
    """A staged column change whose every byte was checked, as text."""

    record: Record
    home: str                   # the directory under specs/ it would be promoted to
    before: str                 # the held-out fixture digest in specs/ now
    fixture: str                # the one with the column in
    files: Mapping[str, str]    # what was checked, relative to the fixture's directory
    licensed: frozenset[str]    # the source's licensed series


def verified(name: str, backtests: Sequence[Backtest], record: Record, *,
             approved: Mapping[str, sensor_sources.ApprovedSource],
             traces: pathlib.Path = TRACES, text: pathlib.Path = TEXT_TRACES,
             staging_dir: pathlib.Path | None = None,
             root: pathlib.Path = PROJECT_ROOT) -> Change:
    """The staged change *record* names, read once and checked, or a refusal.

    The staging area is loop-writable, so before anything trusts it: the
    source is still approved under the same licence, the manifest is the one
    recorded, the change is exactly one new column on the live contract, with
    the source's class as it is approved now, and that column is what the
    captured trace gives. The caller uses the returned text, never the files
    again.
    """
    from sis import contract_author

    source = approved.get(record.source)
    if source is None:
        raise RequiresHumanApproval(f"{record.source} is not in the approved sources file")
    if source.licence_sha256 != record.licence:
        raise RequiresHumanApproval(
            f"{record.source}: its approved licence changed since the column was staged")
    home = _home(backtests)
    staged = contract_author.load_staged(home, staging_dir=staging_dir)
    if staged.digest != record.digest:
        raise RequiresHumanApproval(f"{name}: the staged change is not the one recorded")
    new = _staged_files(staged.directory, staged.files)
    old = contract_files(backtests, root=root)
    before = fixture_digest(backtests, old)
    rules, readings, absent = series_input(name, record.source, record.series, home=home,
                                           traces=traces, text=text)
    weeks = _week_names(backtests)
    private = (record.private or source.cls == sensor_sources.PRIVATE
               or record.series in rules.licensed)
    fixture_columns.check_contract_change(old, new, record.series, rules, current_digest=before,
                                          weeks=weeks, private=private)
    # And built again from the trace: values that only look right are not enough.
    if new != fixture_columns.add_column_to_contract(
            old, record.series, readings, absent, rules, current_digest=before, weeks=weeks,
            private=private):
        raise FixtureRefused(f"{home}: the staged column is not what the captured trace of "
                             f"{record.source} gives now; stage it again")
    fixture = fixture_digest(backtests, new)
    if fixture != record.fixture:
        raise FixtureRefused(f"{home}: the staged fixture is not the one recorded; stage it again")
    return Change(record=record, home=home, before=before, fixture=fixture, files=new,
                  licensed=rules.licensed)


def auto_promote(name: str, backtests: Sequence[Backtest], *,
                 approved: Mapping[str, sensor_sources.ApprovedSource],
                 ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
                 text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
                 root: pathlib.Path = PROJECT_ROOT,
                 page: Any = None, now: datetime.datetime | None = None) -> Record:
    """Write the last staged column into ``specs/`` without a human, in ``auto_new_approved``.

    Refused in any other mode (:func:`mode`, read here), for a column no model
    has passed on from staging (OMNI-367), for a source no longer approved or
    approved again under another licence since it was staged, for a change
    already settled, for a staged change that is not the recorded one, and for
    anything but exactly one new column on the live contract, checked again from
    the staged files with the source's class as it is approved now.
    """
    from sis import contract_author

    if mode() != AUTO:
        raise RequiresHumanApproval(
            f"{name}: {SETTING} is {HUMAN!r}; a human promotes the staged column")
    records = read_ledger(ledger)
    record = _latest_staged(records, name)
    if any(r.digest == record.digest and r.state in (REJECTED, ADOPTED) for r in records):
        raise RequiresHumanApproval(
            f"{name}: {record.source}/{record.series} is settled already")
    if not any(r.digest == record.digest and r.state == PASSED for r in records):
        raise RequiresHumanApproval(
            f"{name}: no model has passed on {record.source}/{record.series} from staging yet")
    change = verified(name, backtests, record, approved=approved, traces=traces, text=text,
                      staging_dir=staging_dir, root=root)
    home, before = change.home, change.before
    staged = contract_author.load_staged(home, staging_dir=staging_dir)
    contract_author.promote(staged, approved=True, digest=record.digest,
                            specs_dir=root / "specs")
    done = replace(record, state=PROMOTED,
                   at=(now or datetime.datetime.now(datetime.UTC)).isoformat(),
                   reason=f"{AUTO}: one new column from an approved source")
    append(ledger, done)
    _audit(ledger, done, home, before=before, after=record.fixture)
    _page(page, f"omnibase adopted {record.source}/{record.series} into {home}",
          f"{SETTING}={AUTO} wrote one new input column into specs/{home}/ "
          f"(staged digest {record.digest}), after a model passed on it from staging. "
          "That model is the next cycle's first candidate.")
    return done


def promote_passed(name: str, backtests: Sequence[Backtest], *,
                   approved: Mapping[str, sensor_sources.ApprovedSource],
                   ledger: pathlib.Path = LEDGER, traces: pathlib.Path = TRACES,
                   text: pathlib.Path = TEXT_TRACES, staging_dir: pathlib.Path | None = None,
                   root: pathlib.Path = PROJECT_ROOT, page: Any = None,
                   now: datetime.datetime | None = None) -> Record | None:
    """:func:`auto_promote` the staged column of *name* if a model passed on it, else None."""
    if mode() != AUTO:
        return None
    fixture = fixture_digest(backtests, contract_files(backtests, root=root))
    waits = awaiting(read_ledger(ledger), staged_digest(_home(backtests), staging_dir),
                     fixture, weeks_key(backtests))
    if waits is None or waits.contract != name or waits.state != PASSED:
        return None
    return auto_promote(name, backtests, approved=approved, ledger=ledger, traces=traces,
                        text=text, staging_dir=staging_dir, root=root, page=page, now=now)


def _audit(ledger: pathlib.Path, record: Record, home: str, *, before: str, after: str) -> None:
    """One line of the operator audit log for a write no human approved one by one."""
    from sis.operator import OPERATOR_AUDIT_JSONL, AuditEntry, append_audit

    path = (OPERATOR_AUDIT_JSONL if ledger == LEDGER
            else ledger.parent / OPERATOR_AUDIT_JSONL.name)
    append_audit([AuditEntry(
        at=record.at, path=f"specs/{home}", tier="sensor-adoption",
        before={"fixture": before}, after={"fixture": after, "digest": record.digest},
        justification=f"{record.source}/{record.series}: {record.reason}",
        note="sis.adoption", operator=f"loop:{AUTO}")], path)


def _page(page: Any, title: str, body: str) -> None:
    if page is None:
        print(f"[sis] WARNING: no notifier topic is set, so nobody is paged: {title}. {body}",
              file=sys.stderr)
        return
    page(title, body)


def settle(name: str, backtests: Sequence[Backtest], events: Iterable[EpisodicEvent], *,
           ledger: pathlib.Path = LEDGER, staging_dir: pathlib.Path | None = None,
           root: pathlib.Path = PROJECT_ROOT, page: Any = None,
           now: datetime.datetime | None = None) -> Record | None:
    """Record the verdict on a live column, and take it out again if it lost.

    Without a live column, the staged one is settled (:func:`settle_staged`).
    None while there is no verdict yet. The verdict is recorded first, so a
    revert that is refused or cut short leaves the series rejected; the next
    settle finds it still live and reverts it then.
    """
    fixture = fixture_digest(backtests, contract_files(backtests, root=root))
    records = read_ledger(ledger)
    current = live(records, fixture)
    if current is None:
        return settle_staged(name, backtests, events, ledger=ledger, staging_dir=staging_dir,
                             root=root, page=page, now=now)
    if current[1] == ADOPTED:
        return None
    record, state = current
    # A column that already helped a model pass from staging is in because it
    # was promoted after that: that settles it (OMNI-350).
    home = _home(backtests)
    siblings = _siblings(name, home, records, ledger=ledger) | {record.contract}
    passed = any(r.digest == record.digest and r.state == PASSED for r in records)
    outcome = (REJECTED if state == REJECTED else ADOPTED if passed
               else verdict(events, siblings, fixture))
    if outcome is None:
        return None
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    done = replace(record, state=outcome, at=at,
                   reason=("it passed its holdout judgement from staging and was promoted"
                           if outcome == ADOPTED and passed else
                           "a model that passed the holdout judgement on it is merged"
                           if outcome == ADOPTED else
                           "a candidate failed the holdout judgement on the new fixture"))
    if state != outcome:
        append(ledger, done)
    if outcome == REJECTED:
        revert(backtests, done, ledger=ledger, staging_dir=staging_dir, root=root, page=page)
    return done


def settle_staged(name: str, backtests: Sequence[Backtest], events: Iterable[EpisodicEvent], *,
                  ledger: pathlib.Path = LEDGER, staging_dir: pathlib.Path | None = None,
                  root: pathlib.Path = PROJECT_ROOT, page: Any = None,
                  now: datetime.datetime | None = None) -> Record | None:
    """Act on the verdict of a judgement made from staging (OMNI-350).

    Passed: the staged change stays for a human to promote, and the page says
    that it helped. Rejected: the series is recorded as rejected for these
    weeks, then the staged change is dropped; cut short in between, the next
    call drops it. ``specs/`` is not touched. None when nothing is staged for
    *name*, when there is no verdict, or when it was settled before.
    """
    home = _home(backtests)
    digest = staged_digest(home, staging_dir)
    # Match by staged digest across sibling contracts sharing *home* (OMNI-378),
    # just as awaiting() does, so switching between ca_price_wholesale and
    # ca_price_wholesale_dist still settles and drops the staged change.
    about = [r for r in read_ledger(ledger) if digest and r.digest == digest]
    if not about or about[-1].weeks != weeks_key(backtests):
        return None
    if about[-1].state == REJECTED and all(r.state in (STAGED, PASSED, REJECTED) for r in about):
        _drop_staged(home, digest, staging_dir)
        return None
    if any(r.state != STAGED for r in about):
        return None
    siblings = _siblings(name, home, about, ledger=ledger) | {about[-1].contract}
    outcome = staged_verdict(events, siblings, about[-1].fixture)
    if outcome is None:
        return None
    done = replace(about[-1], state=outcome,
                   at=(now or datetime.datetime.now(datetime.UTC)).isoformat(),
                   reason=("a candidate passed every gate on the staged column"
                           if outcome == PASSED else
                           "a candidate failed the holdout judgement on the staged column"))
    append(ledger, done)
    if outcome == REJECTED:
        _drop_staged(home, digest, staging_dir)
    elif mode() == AUTO:
        _page(page, f"omnibase: a model passed on {done.source}/{done.series} for {home}",
              f"{SETTING}={AUTO}: `python -m sis.adoption settle --contract {done.contract}` "
              f"writes the staged column (digest {digest}) into specs/{home}/.")
    else:
        _page_review(page, done, home, digest, "a new input column that helped a model pass")
    return done


def _drop_staged(home: str, digest: str, staging_dir: pathlib.Path | None) -> None:
    """Remove the staged change *digest*, and nothing staged since."""
    from sis import contract_author

    staged = contract_author.load_staged(home, staging_dir=staging_dir)
    if staged.digest == digest:
        shutil.rmtree(staged.directory)


def revert(backtests: Sequence[Backtest], record: Record, *,
           ledger: pathlib.Path = LEDGER, staging_dir: pathlib.Path | None = None,
           root: pathlib.Path = PROJECT_ROOT, page: Any = None) -> str:
    """Stage the contract as it was before *record*'s column; promote it in auto mode.

    The kept copy must be exactly the live contract less the column, so a
    tampered copy is refused. It needs no trace: the column's values passed
    the sensor door on the way in. Returns the staged revert's digest. In
    ``human`` it pages when the revert was not staged already.
    """
    from sis import contract_author

    home, weeks = _home(backtests), _week_names(backtests)
    path = _backup_path(ledger, home, record.digest)
    before = _read_backup(path)
    current = contract_files(backtests, root=root)
    if set(before) | {fixture_columns.LINEAGE_FILE} != set(current):
        raise FixtureRefused(f"{path}: the kept copy has other files than the contract")
    restored_digest = fixture_digest(backtests, before)
    fixture_columns.check_contract_change(before, current, record.series, None,
                                          current_digest=restored_digest, weeks=weeks,
                                          private=record.private)
    # Everything the live lineage lists but the fixture coming back, whose own
    # judgements count without being listed.
    lineage = fixture_columns.read_lineage(current[fixture_columns.LINEAGE_FILE])
    live_digest = fixture_digest(backtests, current)
    restored = {**before, fixture_columns.LINEAGE_FILE: fixture_columns.lineage_after(
        live_digest, lineage.digests - {restored_digest}, weeks=weeks,
        origin=lineage.origin)}
    draft = contract_author.ContractDraft(
        name=home, spec_ref=f"revert sensor adoption {record.source}/{record.series} "
                            "(OMNI-325)", files=restored)
    already = staged_digest(home, staging_dir) if mode() == HUMAN else ""
    staged = contract_author.stage(draft, staging_dir=staging_dir)
    if mode() == AUTO:
        contract_author.promote(staged, approved=True, digest=staged.digest,
                                specs_dir=root / "specs")
        done = replace(record, state=REVERTED, digest=staged.digest,
                       reason="column removed after a failed judgement")
        append(ledger, done)
        _audit(ledger, done, home, before=live_digest, after=restored_digest)
        _page(page, f"omnibase removed {record.source}/{record.series} from {home}",
              f"A holdout judgement with the new column failed, so {SETTING}="
              f"{AUTO} restored specs/{home}/ as it was (revert digest {staged.digest}).")
    elif staged.digest != already:
        _page_review(page, record, home, staged.digest, "the removal of a column that lost")
    return staged.digest


def conclude(name: str, backtests: Sequence[Backtest], *, source: str, series: str,
             state: str, reason: str, ledger: pathlib.Path = LEDGER,
             now: datetime.datetime | None = None) -> Record:
    """Record a tried series as rejected or adopted on the contract's weeks.

    The change staged for it, if any, is what the record settles: a rejected
    column that is live is taken out by the next settle.
    """
    if state not in (REJECTED, ADOPTED):
        raise ValueError(f"conclude takes {REJECTED!r} or {ADOPTED!r}, not {state!r}")
    at = (now or datetime.datetime.now(datetime.UTC)).isoformat()
    record = Record(contract=name, source=source, series=series, weeks=weeks_key(backtests),
                    state=state, at=at, reason=reason)
    for r in reversed(read_ledger(ledger)):
        if r.state == STAGED and (r.contract, r.source, r.series, r.weeks) == (
                name, source, series, record.weeks):
            record = replace(r, state=state, at=at, reason=reason)
            break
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
    args, rest = parser.parse_known_args(argv)

    from sis import config, run_lock
    from sis.contract import REGISTERED_CONTRACTS, FeatureContract
    from sis.contract_author import StagedChanged

    # Any config key's flag, as main.py takes them (--policy-sensor-adoption).
    config.apply_cli_overrides(config.parse_cli(rest, own=()))
    spec = {c.name: c for c in REGISTERED_CONTRACTS}.get(args.contract)
    if not isinstance(spec, FeatureContract):
        print(f"{args.contract}: no forecasting contract by that name", file=sys.stderr)
        return 2
    try:
        lock = run_lock.acquire()
    except run_lock.AlreadyRunning as exc:
        print(f"{spec.name}: refused, specs/ must not change under a running loop: {exc}",
              file=sys.stderr)
        return 1
    try:
        return _command(args, spec.name, spec.backtests)
    except NotYet as exc:
        print(f"{spec.name}: nothing new to {args.command}: {exc}")
        return 0
    except (FixtureRefused, OSError, ValueError, RequiresHumanApproval, StagedChanged) as exc:
        print(f"{spec.name}: {args.command} stopped: {exc}", file=sys.stderr)
        return 1
    finally:
        lock.close()


def _command(args: argparse.Namespace, name: str, backtests: Sequence[Backtest]) -> int:
    """One command, under the run lock."""
    from sis.adapters_real import sns_pager
    from sis.scout import read

    home = _home(backtests)
    if args.command == "settle":
        from sis.episodic import get_episodic_store

        in_specs = live(read_ledger(LEDGER),
                        fixture_digest(backtests, contract_files(backtests))) is not None
        settled = settle(name, backtests, holdout.recorded_events(get_episodic_store()),
                         page=sns_pager())
        promoted = (promote_passed(name, backtests, approved=sensor_sources.load(),
                                   page=sns_pager())
                    if mode() == AUTO and not in_specs else None)
        if promoted is not None:
            print(f"{name}: adopted {promoted.source}/{promoted.series} into specs/{home}/ "
                  f"({AUTO}), after a model passed on it from staging")
        elif settled is None:
            print(f"{name}: no sensor column with a verdict to settle")
        elif settled.state == REJECTED and not in_specs:
            print(f"{name}: {settled.source}/{settled.series} lost its judgement on the "
                  "staged column, which is dropped; specs/ was never changed")
        elif settled.state == PASSED:
            print(f"{name}: {settled.source}/{settled.series} passed on the staged column: "
                  f"python -m sis.contract_author review {home}")
        elif settled.state == REJECTED and mode() != AUTO:
            print(f"{name}: {settled.source}/{settled.series} lost its judgement; the "
                  f"revert is staged: python -m sis.contract_author review {home}")
        else:
            print(f"{name}: {settled.source}/{settled.series} {settled.state}")
        return 0
    if args.command != "stage":
        state = REJECTED if args.command == "reject" else ADOPTED
        conclude(name, backtests, source=args.source, series=args.series,
                 state=state, reason=args.reason)
        print(f"{args.source}/{args.series}: recorded as {state} for {name}")
        return 0
    staged = stage(name, backtests, candidates=read(CANDIDATES),
                   approved=sensor_sources.load(), page=sns_pager())
    if staged is None:
        print(f"{name}: no approved candidate series left to try on these weeks")
        return 0
    c = staged.candidate
    if mode() == AUTO:
        print(f"{name}: staged {c.source}/{c.series} ({c.tag}, score {c.score:.2f}); the next "
              f"cycle judges it from staging, and settle promotes it ({AUTO}) if a model passes")
        return 0
    print(f"{name}: staged {c.source}/{c.series} ({c.tag}, score {c.score:.2f}) as a new "
          f"input in {staged.directory}\n"
          f"  review:  python -m sis.contract_author review {home}\n"
          f"  promote: python -m sis.contract_author promote {home} "
          f"--digest {staged.digest} --reason \"...\"")
    return 0


__all__ = ["ADOPTED", "AUTO", "HUMAN", "LEDGER", "PASSED", "PROMOTED", "REJECTED", "REVERTED",
           "SETTING", "STAGED", "TEXT_TRACES", "TRACES", "Change", "NotYet", "Record", "Staged",
           "auto_promote", "awaiting", "closed", "conclude", "contract_files", "fixture_digest",
           "live", "main", "mode", "pick", "promote_passed", "read_ledger", "revert",
           "series_input", "settle", "settle_staged", "stage", "staged_digest", "staged_verdict",
           "verdict", "verified", "weeks_key"]


if __name__ == "__main__":
    raise SystemExit(main())
