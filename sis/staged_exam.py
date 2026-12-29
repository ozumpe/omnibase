"""sis.staged_exam — judge a candidate on a staged sensor column (OMNI-350).

Every gate reads its fixture from ``specs/``. A sensor column that nobody has
promoted yet is not there, so until now it had to be written into the exam
before the engine could say whether it helps. This module turns that round
(``docs/SENSOR_ADOPTION.md``, step 4): :func:`judge` runs the normal gauntlet
on the contract with one staged column in, and ``specs/`` is not touched.

**Only a checked column.** The staging area is loop-writable, so the caller
names the staged digest, and :func:`sis.adoption.verified` confirms from the
files on disk that the change is exactly one new column from a source that is
still approved, and what the captured trace gives. Anything else is refused
before a judgement is spent. The checked text is then copied out
(:func:`opened`) and the copy is what is judged, each episode by its sha256,
so a later write to the staging area changes nothing. The gauntlet puts them in
the sandbox read-only and checks them after every gate, like those from
``specs/``.

**The same bar.** The contract's own gates, baseline and margin, and the
merged model where there is one. The caller must say when there is none.

**The same budget.** The judgement goes into the episodic log with the staged
fixture's digest and the held-out weeks, and :mod:`sis.holdout` counts it
against the contract's budget on those weeks, whether the column is kept or
dropped. A spent budget refuses the judgement.

**Afterwards** :func:`sis.adoption.settle_staged` keeps the column for a human
to promote, or records it as rejected and drops it.

**The model waits for its column.** A model that reads the new series must not
be merged before the fixture shows it. So a pass opens no branch and no PR: the
module is kept beside the adoption ledger (:data:`HELD_MODELS`), named for the
staged digest, until the column is in ``specs/``. The next cycle then takes it
as its first candidate (:mod:`sis.staged_cycle`, OMNI-367).

Guardrail code (POLICY-FORBIDDEN): it decides which exam a candidate sits.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import pathlib
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sis import adoption, fixture_columns, gauntlet, holdout, sensor_sources
from sis.atomic import write_text_atomic
from sis.backtest import TrainingSplit, load_training
from sis.clock import now_iso
from sis.contract import FeatureContract
from sis.episodic import STAGED_PASS, EpisodicEvent, EpisodicStore
from sis.fixture_builder import FixtureRefused
from sis.paths import PROJECT_ROOT

# Under the ledger's directory: the models that passed, by staged digest.
HELD_MODELS = "adoption_models"


@dataclass(frozen=True)
class StagedExam:
    """A contract with one staged column in its fixture, ready to judge on."""

    contract: FeatureContract   # its episodes and training split are the checked copies
    record: adoption.Record
    carried: frozenset[str]     # the earlier fixtures on these weeks
    weeks: str                  # sis.holdout.weeks_key


@dataclass(frozen=True)
class Judgement:
    result: gauntlet.Result
    event: EpisodicEvent                # as it was recorded
    settled: adoption.Record | None     # PASSED, REJECTED, or None: nothing was decided
    budget: holdout.Budget              # where it stands after this
    model: pathlib.Path | None          # the held model, after a pass


def named(records: Sequence[adoption.Record], contract: str, digest: str) -> adoption.Record:
    """The staged column *digest* names, if it can still be judged from staging. Pure."""
    about = [r for r in records if r.contract == contract and digest and r.digest == digest]
    if not about:
        raise FixtureRefused(f"{contract}: no column was staged under digest {digest!r}")
    if any(r.state != adoption.STAGED for r in about):
        raise FixtureRefused(f"{contract}: {about[-1].source}/{about[-1].series} is "
                             f"{about[-1].state} already")
    return about[-1]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _training(spec: FeatureContract, copy: pathlib.Path, licensed: frozenset[str]
              ) -> TrainingSplit | None:
    """The staged training split, by the contract's own checks (OMNI-297)."""
    from sis.adapters_real import EIA_RULES

    if spec.training is None:
        return None
    return load_training(str(copy / fixture_columns.TRAINING),
                         licensed=licensed | EIA_RULES.licensed)


@contextlib.contextmanager
def opened(spec: FeatureContract, digest: str, *,
           approved: Mapping[str, sensor_sources.ApprovedSource],
           ledger: pathlib.Path = adoption.LEDGER, traces: pathlib.Path = adoption.TRACES,
           text: pathlib.Path = adoption.TEXT_TRACES, staging_dir: pathlib.Path | None = None,
           root: pathlib.Path = PROJECT_ROOT) -> Iterator[StagedExam]:
    """*spec* judged on the column staged under *digest*, checked first, or a refusal.

    The contract it gives reads a private copy of the checked text, which is
    gone when the block ends. Its training split shows the new series only
    where the column may be public, so a proposer given this contract sees the
    series there and nowhere else.
    """
    record = named(adoption.read_ledger(ledger), spec.name, digest)
    change = adoption.verified(spec.name, spec.backtests, record, approved=approved,
                               traces=traces, text=text, staging_dir=staging_dir, root=root)
    directory = f"specs/{change.home}/"
    with tempfile.TemporaryDirectory(prefix="sis-staged-exam-") as copied:
        copy = pathlib.Path(copied)
        for relative, content in change.files.items():
            path = copy / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        backtests = []
        for b in spec.backtests:
            fixture, expect = b.fixture.removeprefix(directory), b.expect.removeprefix(directory)
            backtests.append(replace(
                b, fixture=str(copy / fixture), expect=str(copy / expect),
                fixture_sha256=_sha256(change.files[fixture]),
                expect_sha256=_sha256(change.files[expect])))
        contract = replace(spec, backtests=tuple(backtests),
                           training=_training(spec, copy, change.licensed))
        lineage = fixture_columns.read_lineage(change.files[fixture_columns.LINEAGE_FILE])
        yield StagedExam(contract=contract, record=record, carried=lineage.digests,
                         weeks=holdout.weeks_key(spec.backtests))


def _event(exam: StagedExam, result: gauntlet.Result, code: str, proposer: str) -> EpisodicEvent:
    """The judgement's row. No ``baseline_sha``: a rejection here says nothing about
    the same code on the fixture in ``specs/``, so it must not skip it there."""
    return EpisodicEvent(
        cycle_id=EpisodicEvent.new_cycle_id(), ts=now_iso(),
        outcome=(STAGED_PASS if result.passed else
                 (result.verdict.neutral if result.verdict else None) or "rolled_back"),
        proposer=proposer,
        contract=exam.contract.name, candidate_sha=_sha256(code)[:12],
        gauntlet_passed=result.passed,
        reject_gate=None if result.verdict is None else result.verdict.gate,
        reject_reason=None if result.passed else result.reason,
        holdout_digest=exam.record.fixture, staged_weeks=exam.weeks, resubmitted=False,
        gauntlet_seed=result.seed, worst_miss=result.worst_miss)


def allowance(exam: StagedExam, events: Sequence[EpisodicEvent], *, default_budget: int,
              count_repeats: bool = False) -> holdout.Budget:
    """The holdout budget *exam* would be judged under, or a refusal.

    Refused for a column with a verdict that is not settled yet, for a spent
    budget and for weeks the proposing model may remember. A cycle asks this
    before it pays for a proposal (OMNI-367), :func:`judge` before it judges.
    """
    from sis import memorised

    spec, record = exam.contract, exam.record
    already = adoption.staged_verdict(events, spec.name, record.fixture)
    if already is not None:
        raise FixtureRefused(
            f"{spec.name}: {record.source}/{record.series} already has an "
            f"unsettled {already} verdict; run `python -m sis.adoption settle`")
    budget = holdout.budget(
        spec.name, spec.backtests, spec.holdout_budget, default_budget, events,
        count_repeats=holdout.counts_repeats(spec.holdout_count_repeats, count_repeats),
        carried=exam.carried)
    if budget is None or budget.digest != record.fixture:
        raise FixtureRefused(f"{spec.name}: the staged fixture is not the one recorded")
    if budget.exhausted:
        raise FixtureRefused(holdout.refusal(budget))
    if (refused := memorised.refusal(spec, memorised.configured_rule())) is not None:
        raise FixtureRefused(refused)
    return budget


def judge(code: str, spec: FeatureContract, digest: str, *, incumbent_source: str | None,
          approved: Mapping[str, sensor_sources.ApprovedSource], store: EpisodicStore,
          default_budget: int, count_repeats: bool = False, proposer: str = "staged_exam",
          ledger: pathlib.Path = adoption.LEDGER, traces: pathlib.Path = adoption.TRACES,
          text: pathlib.Path = adoption.TEXT_TRACES, staging_dir: pathlib.Path | None = None,
          root: pathlib.Path = PROJECT_ROOT, history_dir: pathlib.Path | None = None,
          page: Any = None, seed: int | None = None,
          row: Mapping[str, Any] | None = None) -> Judgement:
    """Judge *code* on *spec* with the staged column *digest* in, record it, and settle.

    *incumbent_source* is the merged model it must also beat; None says that
    nothing is merged. Refused, with nothing spent, for a column that does not
    pass :func:`opened`'s checks and when the holdout budget is spent. The
    record is written before anything is settled: cut short in between, the
    next ``sis.adoption settle`` finishes from it. *row* adds what a cycle knows
    about its proposal (its id, cost and model) to the record.
    """
    with opened(spec, digest, approved=approved, ledger=ledger, traces=traces, text=text,
                staging_dir=staging_dir, root=root) as exam:
        budget = allowance(exam, holdout.recorded_events(store, history_dir),
                           default_budget=default_budget, count_repeats=count_repeats)
        result = gauntlet.validate(code, contract=exam.contract, seed=seed,
                                   incumbent_source=incumbent_source)
        event = replace(_event(exam, result, code, proposer), **(row or {}))
    store.append(event)
    held: pathlib.Path | None = None
    if result.passed:
        held = ledger.parent / HELD_MODELS / f"{digest}.py"
        write_text_atomic(held, code)
    settled = adoption.settle_staged(spec.name, spec.backtests, [event], ledger=ledger,
                                     staging_dir=staging_dir, root=root, page=page)
    return Judgement(result=result, event=event, settled=settled, budget=budget.after(event),
                     model=held)


def _incumbent(args: argparse.Namespace, spec: FeatureContract) -> str | None:
    """The merged model's source, or None when the caller says there is none."""
    if args.nothing_merged:
        return None
    path = pathlib.Path(args.incumbent or spec.target_file)
    source = path.read_text(encoding="utf-8") if path.is_file() else ""
    if not source.strip():
        raise FixtureRefused(f"{spec.name}: no merged model at {path}; name it with "
                             "--incumbent, or say --nothing-merged")
    return source


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m sis.staged_exam judge --contract NAME --digest D --candidate FILE``."""
    parser = argparse.ArgumentParser(prog="python -m sis.staged_exam", description=main.__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("judge", help="judge a candidate module on a staged sensor column")
    cmd.add_argument("--contract", required=True)
    cmd.add_argument("--digest", required=True, help="the staged change's digest")
    cmd.add_argument("--candidate", required=True, help="the module to judge")
    merged = cmd.add_mutually_exclusive_group()
    merged.add_argument("--incumbent", help="the merged model to beat (default: the "
                                            "contract's module in this checkout)")
    merged.add_argument("--nothing-merged", action="store_true",
                        help="no model is merged yet: the baseline alone is the bar")
    args, rest = parser.parse_known_args(argv)

    from sis import config, run_lock
    from sis.adapters_real import sns_pager
    from sis.contract import REGISTERED_CONTRACTS
    from sis.episodic import get_episodic_store
    from sis.ports import RequiresHumanApproval

    config.apply_cli_overrides(config.parse_cli(rest, own=()))
    spec = {c.name: c for c in REGISTERED_CONTRACTS}.get(args.contract)
    if not isinstance(spec, FeatureContract) or not spec.backtests:
        print(f"{args.contract}: no forecasting contract by that name", file=sys.stderr)
        return 2
    try:
        lock = run_lock.acquire()
    except run_lock.AlreadyRunning as exc:
        print(f"{spec.name}: refused while a loop runs: {exc}", file=sys.stderr)
        return 1
    try:
        done = judge(pathlib.Path(args.candidate).read_text(encoding="utf-8"), spec, args.digest,
                     incumbent_source=_incumbent(args, spec), approved=sensor_sources.load(),
                     store=get_episodic_store(),
                     default_budget=int(config.get("brakes.holdout_budget")),
                     count_repeats=bool(config.get("brakes.holdout_count_repeats")),
                     page=sns_pager())
    except (FixtureRefused, OSError, ValueError, RuntimeError, RequiresHumanApproval) as exc:
        print(f"{spec.name}: not judged: {exc}", file=sys.stderr)
        return 1
    finally:
        lock.close()
    print(f"{spec.name}: {'passed' if done.result.passed else 'rejected'}: {done.result.reason}")
    print(done.budget.describe())
    if done.settled is None:
        print("nothing was decided about the column: it stays staged")
    elif done.settled.state == adoption.PASSED:
        print(f"the column stays staged for you to promote; the model waits in {done.model}")
    else:
        print("the column is recorded as rejected for these weeks and dropped")
    return 0 if done.result.passed else 1


__all__ = ["HELD_MODELS", "Judgement", "StagedExam", "allowance", "judge", "main", "named",
           "opened"]


if __name__ == "__main__":
    raise SystemExit(main())
