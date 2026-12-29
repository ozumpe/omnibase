"""sis.staged_cycle — when a cycle works on a staged sensor column (OMNI-367).

A sensor column waits in the staging area until a model has shown that it helps
(:mod:`sis.staged_exam`). This module decides, for a cycle of the contract the
column was staged for, which of three things the cycle does:

- **Judge** (:data:`JUDGE`): the column has no verdict yet. The cycle proposes
  a model on the contract with the column in, and judges it from staging.
- **Bring** (:data:`BRING`): the column is in ``specs/`` and the model that
  passed on it is still held. The cycle takes that model as its candidate, so
  its proposal is not paid for again. It passes the normal gauntlet, review
  and QA like any other.
- Neither: the cycle is an ordinary one.

**A judgement must be about the column.** A candidate that never names the new
series is not judged: its result would say nothing about the series, and would
use a held-out judgement (:func:`reads`).

**Three candidates may leave a column undecided** (:data:`ATTEMPTS`), for
example rejected for a type error. After that the column is left to a human
and cycles are ordinary again.

A column that fails :func:`sis.staged_exam.opened`'s checks, or that may not be
judged (a spent budget), costs nothing: the cycle says why and is an ordinary
one.

Guardrail code (POLICY-FORBIDDEN): it decides which exam a cycle sits and what
a held-out judgement is spent on.
"""

from __future__ import annotations

import hashlib
import pathlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sis import adoption, holdout, sensor_sources, staged_exam, verdict
from sis.contract import FeatureContract
from sis.episodic import EpisodicEvent, EpisodicStore, event_from_cycle_result
from sis.paths import PROJECT_ROOT

JUDGE, BRING = "judge", "bring"
# Candidates judged on a staged column without deciding it, before cycles leave
# the column to a human.
ATTEMPTS = 3
# Rejections that say nothing about the candidate: it is tried again.
_FAULTS = frozenset({"error", "harness"})
# What the driver's row about a judged proposal adds to staged_exam's.
_ROW = ("cycle_id", "cost_usd", "model", "spec_id", "story_id", "input_tokens", "output_tokens",
        "cache_creation_tokens", "cache_read_tokens", "output_limit", "stop_reason", "turns",
        "last_output_tokens", "last_output_limit")


@dataclass(frozen=True)
class Turn:
    """What the next cycle does about the contract's sensor column."""

    kind: str                           # JUDGE or BRING
    record: adoption.Record
    task: str = ""                      # what the proposer is asked to do (JUDGE)
    notes: tuple[str, ...] = ()         # and why earlier candidates failed, as data
    budget: holdout.Budget | None = None    # before the judgement (JUDGE)
    weeks: str = ""                     # sis.holdout.weeks_key (JUDGE)
    held: str = ""                      # the held model's source (BRING)
    model: str | None = None            # and who wrote it, if the log says (BRING)
    refused: str = ""                   # why the column can't be judged now

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.record.digest}"

    @property
    def column(self) -> str:
        return f"{self.record.source}/{self.record.series}"


# --- pure parts ----------------------------------------------------------------


def _sha(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()[:12]


def undecided(events: Iterable[EpisodicEvent], contract: str, fixture: str
              ) -> list[EpisodicEvent]:
    """The candidates tried on the staged *fixture*, oldest first, each cycle once. Pure.

    One lost to an error or a broken sandbox was not tried: the circuit breaker
    counts those.
    """
    rows = {e.cycle_id: e for e in sorted(events, key=lambda e: e.ts)
            if e.contract == contract and e.holdout_digest == fixture
            and e.staged_weeks is not None and e.candidate_sha is not None
            and e.reject_gate not in _FAULTS}
    return list(rows.values())


def to_judge(records: Sequence[adoption.Record], events: Sequence[EpisodicEvent], *,
             contract: str, staged: str, fixture: str, weeks: str) -> adoption.Record | None:
    """The column a cycle of *contract* should judge from staging, or None. Pure.

    *staged* is the digest of what is staged, *fixture* and *weeks* the
    contract's as it is now.
    """
    waits = adoption.awaiting(records, staged, fixture, weeks)
    if waits is None or waits.contract != contract or waits.state != adoption.STAGED:
        return None
    if adoption.staged_verdict(events, contract, waits.fixture) is not None:
        return None
    return waits if len(undecided(events, contract, waits.fixture)) < ATTEMPTS else None


def to_bring(records: Sequence[adoption.Record], events: Iterable[EpisodicEvent], *,
             contract: str, fixture: str, held: Mapping[str, str]) -> adoption.Record | None:
    """The column in ``specs/`` whose held model no cycle has judged there yet. Pure.

    *held* maps a staged digest to its held model's source. A model that was
    judged on the live *fixture*, whatever came of it, is not brought again;
    one lost to an error or a broken sandbox is.
    """
    passed = next((r for r in reversed(records) if r.contract == contract
                   and r.state == adoption.PASSED and r.fixture == fixture
                   and r.digest in held), None)
    if passed is None:
        return None
    sha = _sha(held[passed.digest])
    tried = any(e.contract == contract and e.holdout_digest == fixture
                and e.staged_weeks is None and e.candidate_sha == sha
                and e.reject_gate not in _FAULTS for e in events)
    return None if tried else passed


def reads(code: str, series: str) -> bool:
    """Whether *code* names *series*, without which it cannot be judged on it. Pure."""
    return series in code


def blocked_by(records: Sequence[adoption.Record], *, contract: str, staged: str,
               fixture: str, weeks: str) -> adoption.Record | None:
    """Another contract's column, staged on the same fixture and still waiting. Pure.

    Only the contract it was staged for judges it, and until then *contract*
    can stage none of its own.
    """
    waits = adoption.awaiting(records, staged, fixture, weeks)
    return waits if waits is not None and waits.contract != contract else None


def task(record: adoption.Record) -> str:
    """What the proposer is asked to do with the column: names only, never a value. Pure.

    An instruction, not data: the source is one a human approved, and the
    sensor door admits plain identifiers only (:mod:`sis.sensor_input`).
    """
    shown = ("its values are not in the training data, because the source is private"
             if record.private else "the training data shows it")
    return (f"A new input is being tried: series {record.series} from source {record.source}. "
            f"An episode's state shows its readings like the others; {shown}. Write a model "
            f"that reads {record.series} by name and uses it to lower the error.")


def notes(tried: Iterable[EpisodicEvent]) -> tuple[str, ...]:
    """Why earlier candidates on the column were rejected, for the prompt's history. Pure."""
    return tuple(f"rejected: {e.reject_reason}" for e in tried if e.reject_reason)


# --- I/O -----------------------------------------------------------------------


def where() -> dict[str, Any]:
    """The files adoption works on, as they are configured now."""
    return {"ledger": adoption.LEDGER, "traces": adoption.TRACES, "text": adoption.TEXT_TRACES,
            "staging_dir": None, "root": PROJECT_ROOT}


def _held(ledger: pathlib.Path, records: Iterable[adoption.Record]) -> dict[str, str]:
    base = ledger.parent / staged_exam.HELD_MODELS
    found = {}
    for digest in {r.digest for r in records if r.state == adoption.PASSED}:
        path = base / f"{digest}.py"
        if path.is_file() and not path.is_symlink():
            found[digest] = path.read_text(encoding="utf-8")
    return found


def turn(spec: Any, store: EpisodicStore, *, default_budget: int, count_repeats: bool = False,
         page: Any = None, skip: Collection[str] = ()) -> Turn | None:
    """What the next cycle on *spec* does about a sensor column, or None. Spends nothing.

    First settles a verdict an interrupted cycle recorded but did not act on.
    A staged change that may not be judged comes back with :attr:`Turn.refused`.
    *skip* holds the :attr:`Turn.key` of turns the caller does not want again.
    """
    if not isinstance(spec, FeatureContract) or not spec.backtests:
        return None
    files = where()
    ledger, staging, root = files["ledger"], files["staging_dir"], files["root"]
    records = adoption.read_ledger(ledger)
    if not any(r.contract == spec.name and r.state in (adoption.STAGED, adoption.PASSED)
               for r in records):
        return None
    events = holdout.recorded_events(store)
    if adoption.settle_staged(spec.name, spec.backtests, events, ledger=ledger,
                              staging_dir=staging, root=root, page=page) is not None:
        records = adoption.read_ledger(ledger)
    home = (holdout.fixture_home(spec.backtests) or "").removeprefix("specs/")
    fixture = adoption.fixture_digest(
        spec.backtests, adoption.contract_files(spec.backtests, root=root))
    held = _held(ledger, records)
    brought = to_bring(records, events, contract=spec.name, fixture=fixture, held=held)
    if brought is not None:
        code = held[brought.digest]
        author = next((e.model for e in reversed(events)
                       if e.staged_weeks is not None and e.candidate_sha == _sha(code)
                       and e.holdout_digest == brought.fixture), None)
        found = Turn(BRING, brought, held=code, model=author)
        return None if found.key in skip else found
    record = to_judge(records, events, contract=spec.name, fixture=fixture,
                      staged=adoption.staged_digest(home, staging),
                      weeks=holdout.weeks_key(spec.backtests))
    if record is None or f"{JUDGE}:{record.digest}" in skip:
        return None
    try:
        with staged_exam.opened(spec, record.digest, approved=sensor_sources.load(),
                                **files) as exam:
            budget = staged_exam.allowance(exam, events, default_budget=default_budget,
                                           count_repeats=count_repeats)
            weeks = exam.weeks
    except Exception as exc:  # noqa: BLE001 - said, and the cycle is an ordinary one
        return Turn(JUDGE, record, refused=" ".join(f"{type(exc).__name__}: {exc}".split()))
    return Turn(JUDGE, record, budget=budget, weeks=weeks,
                task=task(record), notes=notes(undecided(events, spec.name, record.fixture)))


def sibling(spec: Any) -> str | None:
    """A line naming another contract's staged column that keeps *spec* waiting, or None."""
    if not isinstance(spec, FeatureContract) or not spec.backtests:
        return None
    files = where()
    records = adoption.read_ledger(files["ledger"])
    if not any(r.contract != spec.name and r.state in (adoption.STAGED, adoption.PASSED)
               for r in records):
        return None
    home = (holdout.fixture_home(spec.backtests) or "").removeprefix("specs/")
    staged = adoption.staged_digest(home, files["staging_dir"])
    if not staged:
        return None
    other = blocked_by(
        records, contract=spec.name, staged=staged,
        fixture=adoption.fixture_digest(
            spec.backtests, adoption.contract_files(spec.backtests, root=files["root"])),
        weeks=holdout.weeks_key(spec.backtests))
    if other is None:
        return None
    return (f"the sensor column {other.source}/{other.series} was staged for {other.contract}, "
            f"which shares its fixture with {spec.name}: only a run on {other.contract} judges "
            f"it, and {spec.name} gets no column of its own until it is settled")


def judged(found: Turn, spec: FeatureContract, code: str, *, incumbent: str | None,
           store: EpisodicStore, default_budget: int, count_repeats: bool, proposer: str,
           cycle: Mapping[str, Any], cost_usd: float, model: str | None,
           page: Any = None) -> tuple[dict[str, Any], holdout.Budget | None]:
    """Judge a proposal on the staged column: the step's result, and the budget after it.

    The result has the shape of ``SWE.implement``'s. The judgement is in the
    episodic log before this returns, under *cycle*'s id and with its cost, so
    the driver adds no second row for it; the budget is None when nothing was
    judged and nothing recorded.
    """
    result: dict[str, Any] = {"pr_id": None, "candidate_sha": _sha(code)}
    if not reads(code, found.record.series):
        reason = (f"proposer: the candidate never names {found.record.series}, so it says "
                  "nothing about the new column; not judged")
        return {**result, "passed": False, **verdict.carried(reason, "proposer")}, None
    known = event_from_cycle_result(dict(cycle), cost_usd=cost_usd, model=model)
    done = staged_exam.judge(
        code, spec, found.record.digest, incumbent_source=incumbent,
        approved=sensor_sources.load(), store=store, default_budget=default_budget,
        count_repeats=count_repeats, proposer=proposer, page=page,
        row={name: getattr(known, name) for name in _ROW}, **where())
    result.update(gauntlet_seed=done.result.seed, worst_miss=done.result.worst_miss)
    if done.result.passed:
        return {**result, "passed": True, "staged_pass": True}, done.budget
    rejected = verdict.failure_of(done.result)
    return ({**result, "passed": False, "reason": done.result.reason,
             verdict.KEY: rejected.to_dict()}, done.budget)


__all__ = ["ATTEMPTS", "BRING", "JUDGE", "Turn", "blocked_by", "judged", "notes", "reads",
           "sibling", "task", "to_bring", "to_judge", "turn", "undecided", "where"]
