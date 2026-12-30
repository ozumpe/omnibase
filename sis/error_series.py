"""sis.error_series — the predictor's error series, scored after each capture (OMNI-198).

Phase B's triggers (:mod:`sis.model_error`) judge a history of errors, and
that history has to outlive one replay, a restart and a new box. This module
keeps it: after a capture, the live predictor is scored on the weeks that have
become scorable since the last scoring, and each one is appended to the
episodic store as a :class:`~sis.episodic.ScoredWeek`.

- **Each week is scored once per predictor version.** A week already in the
  series is not asked again, so scoring twice after one capture adds nothing.
  A week that could not be scored yet (its next week not yet published,
  nothing to compare with) is not written, and is tried again after the next
  capture.
- **A week the predictor failed is kept** (OMNI-265): a row with no prediction
  and the failure as its note, so the triggers see a twin that crashes rather
  than its last healthy weeks. It is asked again after each capture; failing
  again adds nothing, and an answer at last is a row with the next
  ``revision`` and the note ``retried``.
- **A revision is a new row, never an overwrite.** When a later vintage of the
  actual differs from the one a row saw, the week gets a row with the next
  ``revision``: the same prediction, the new actual and errors. A withdrawn
  actual is a revision whose actual is None.
- **The questions are :func:`sis.prediction_error.questions`' questions**, so
  the predictor is shown exactly what a replay shows it, never a value before
  its ``known_at``, and it runs in the sandbox (the caller passes the asking).

Which weeks are new, and how a revision is written, is decided here in pure
functions (:func:`plan`, :func:`rows`); :func:`score_new` does the reading,
asking and writing. Nothing here starts a cycle or pages anyone: wiring the
series to the triggers is OMNI-197.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sis import modelled_actors
from sis.clock import Clock, now_iso
from sis.episodic import EpisodicStore, ScoredWeek
from sis.ports import Reading, Telemetry
from sis.prediction_error import (
    Question,
    Step,
    failed,
    questions,
    score,
    skill,
)
from sis.sensor_input import Absent, SourceRules

if TYPE_CHECKING:
    from sis.contract import FeatureContract
    from sis.modelled_actors import ModelledActor

# With no series yet for the target, the first scoring starts this far before
# the last question the trace asks: a quarter of history to judge from, not
# every week since the trace began.
FIRST_WEEKS = 13

# A failed week's note is the predictor's own error text, so it is clipped.
MAX_NOTE = 200
# The note on the answer to a week the predictor had failed.
RETRIED = "retried"

Ask = Callable[[Sequence[Question]], Sequence[Any]]


def version(source: str) -> str:
    """A predictor's version: the first 12 hex digits of its source's sha256."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]


def latest(series: Iterable[ScoredWeek], *, target: str,
           predictor: str) -> dict[str, ScoredWeek]:
    """Each week's latest row for one predictor on one target, keyed by ``week``."""
    out: dict[str, ScoredWeek] = {}
    for row in series:
        if row.target != target or row.predictor != predictor:
            continue
        held = out.get(row.week)
        if held is None or row.revision > held.revision:
            out[row.week] = row
    return out


def default_since(series: Iterable[ScoredWeek], asked: Sequence[Question], *,
                  target: str, first_weeks: int = FIRST_WEEKS) -> datetime.datetime | None:
    """Where new weeks start: the target's earliest scored week, else *first_weeks* back.

    Keyed by the target, not the predictor, so a new predictor version is
    scored over the same span as the one before it and the two compare.
    """
    ats = [datetime.datetime.fromisoformat(row.at) for row in series if row.target == target]
    if ats:
        return min(ats)
    if not asked:
        return None
    return max(question.at for question in asked) - datetime.timedelta(weeks=first_weeks)


@dataclass(frozen=True)
class Plan:
    """What one scoring does: the weeks to ask, and the weeks whose actual changed."""

    new: tuple[Question, ...]                          # not yet in the series: ask these
    revised: tuple[tuple[Question, ScoredWeek], ...]   # in it, with another actual now


def plan(asked: Sequence[Question], held: dict[str, ScoredWeek], *,
         since: datetime.datetime | None) -> Plan:
    """Which questions to ask, and which held rows to revise. Pure.

    A question is new when it can be scored (a next week, an actual, no skip)
    and its week is either not held and asked at or after *since*, or held as
    one the predictor failed: that one is asked again. A held week is revised
    when the trace's actual for it differs from the row's, whatever *since*
    says: a revision can reach any week.
    """
    new: list[Question] = []
    revised: list[tuple[Question, ScoredWeek]] = []
    for question in asked:
        row = held.get(question.week.isoformat())
        if row is None:
            if question.actual is not None and not question.skip \
                    and (since is None or question.at >= since):
                new.append(question)
            continue
        if question.skip or question.next_week is None:
            continue
        if row.predicted is None:
            if question.actual is not None:
                new.append(question)   # failed before: ask again
            continue
        if question.actual != row.actual:
            revised.append((question, row))
    return Plan(new=tuple(new), revised=tuple(revised))


def actual_known_at(readings: Iterable[Reading], absent: Iterable[Absent], *,
                    target: str) -> dict[datetime.datetime, datetime.datetime]:
    """When each week's latest vintage of *target* became known, a value or a blanking."""
    out: dict[datetime.datetime, datetime.datetime] = {}
    stamps = [(r.series, r.event_time, r.known_at) for r in readings]
    stamps += [(a.series, a.event_time, a.known_at) for a in absent]
    for series, event_time, known_at in stamps:
        if series == target:
            held = out.get(event_time)
            out[event_time] = known_at if held is None else max(held, known_at)
    return out


def rows(the_plan: Plan, steps: Sequence[Step], *, target: str, predictor: str, capture: str,
         known: dict[datetime.datetime, datetime.datetime], held: dict[str, ScoredWeek],
         ts: str, contract: str = "") -> list[ScoredWeek]:
    """The rows one scoring appends, in week order, with a running skill. Pure.

    *steps* are the scored answers to ``the_plan.new``, one each. A step the
    predictor failed is written with no prediction, once: failing again adds
    nothing. An answer to a week held as failed is its next revision, noted
    ``retried``. A step with no error for another reason is not written. A
    revision keeps the held prediction.
    """
    if len(steps) != len(the_plan.new):
        raise ValueError(f"{len(steps)} steps for {len(the_plan.new)} new questions")
    latest_rows = dict(held)
    out: list[ScoredWeek] = []

    def when(question: Question) -> str | None:
        stamp = known.get(question.next_week) if question.next_week is not None else None
        return stamp.isoformat() if stamp is not None else None

    for question, step in zip(the_plan.new, steps, strict=True):
        before = held.get(question.week.isoformat())
        if failed(step):
            if before is not None:
                continue           # failed again: nothing new
            predicted, error, note = None, None, step.note[:MAX_NOTE]
        elif step.error is None or step.predicted is None:
            continue
        else:
            predicted, error, note = step.predicted, step.error, (
                RETRIED if before is not None else "")
        assert question.next_week is not None
        out.append(ScoredWeek(
            target=target, predictor=predictor, capture=capture,
            week=question.week.isoformat(), at=question.at.isoformat(),
            next_week=question.next_week.isoformat(), predicted=predicted,
            actual=step.actual, actual_known_at=when(question), error=error,
            climatology=step.climatology, climatology_error=step.climatology_error,
            skill=None, revision=0 if before is None else before.revision + 1,
            note=note, ts=ts, contract=contract))
    for question, row in the_plan.revised:
        assert row.predicted is not None   # a failed week is asked again, not revised
        actual = question.actual
        base = question.climatology
        out.append(ScoredWeek(
            target=target, predictor=predictor, capture=capture, week=row.week, at=row.at,
            next_week=row.next_week, predicted=row.predicted, actual=actual,
            actual_known_at=when(question),
            error=row.predicted - actual if actual is not None else None,
            climatology=base,
            climatology_error=base - actual if base is not None and actual is not None
            else None,
            skill=None, revision=row.revision + 1,
            note="revised" if actual is not None else "withdrawn", ts=ts, contract=contract))
    out.sort(key=lambda item: (item.week, item.revision))
    # The running skill: over the latest row of every week up to and
    # including this one, as the series stood once it was written.
    finished: list[ScoredWeek] = []
    for item in out:
        latest_rows[item.week] = item
        upto = [r for week, r in latest_rows.items() if week <= item.week]
        finished.append(_with_skill(item, upto))
    return finished


def _first_answer(row: ScoredWeek) -> bool:
    return row.predicted is not None and (row.revision == 0 or row.note == RETRIED)


def _with_skill(row: ScoredWeek, upto: Sequence[ScoredWeek]) -> ScoredWeek:
    pairs = [(abs(r.error), abs(r.climatology_error)) for r in upto
             if r.error is not None and r.climatology_error is not None]
    model = sum(m for m, _ in pairs) / len(pairs) if pairs else None
    base = sum(c for _, c in pairs) / len(pairs) if pairs else None
    return dataclasses.replace(row, skill=skill(model, base))


def as_steps(series: Iterable[ScoredWeek], *, target: str, predictor: str) -> list[Step]:
    """The series as :class:`~sis.prediction_error.Step` s, the latest row of each week.

    In week order: what :mod:`sis.model_error`'s triggers take. A withdrawn
    week is a step with no error, which the triggers never count.
    """
    held = latest(series, target=target, predictor=predictor)
    out: list[Step] = []
    for week in sorted(held):
        row = held[week]
        out.append(Step(week=datetime.datetime.fromisoformat(row.week),
                        at=datetime.datetime.fromisoformat(row.at), predicted=row.predicted,
                        actual=row.actual, error=row.error, note=row.note,
                        climatology=row.climatology, climatology_error=row.climatology_error))
    return out


@dataclass(frozen=True)
class Scored:
    """What one scoring did, for a log line."""

    predictor: str
    capture: str
    asked: int                 # questions put to the predictor
    rows: tuple[ScoredWeek, ...]
    contract: str = ""         # whose predictor it is
    origin: str = ""           # where its source came from (see Predictor)

    @property
    def new(self) -> int:
        """Weeks answered for the first time, a retry of a failed week included."""
        return sum(1 for row in self.rows if _first_answer(row))

    @property
    def failed(self) -> int:
        """Weeks the predictor failed, written this time."""
        return sum(1 for row in self.rows if row.predicted is None)

    @property
    def revised(self) -> int:
        return len(self.rows) - self.new - self.failed

    def report(self) -> str:
        """One line: never silent, even when nothing was new."""
        whose = f"{self.contract} " if self.contract else ""
        where = f" ({self.origin})" if self.origin else ""
        text = (f"scored {whose}predictor {self.predictor}{where} after {self.capture}: "
                f"{self.new} new week(s), {self.revised} revision(s), "
                f"{self.asked} question(s) asked")
        if self.failed:
            text += f"; the predictor failed: {self.failed} failed week(s)"
        last = next((row for row in reversed(self.rows) if row.skill is not None), None)
        if last is not None:
            text += f"; skill to date {last.skill:+.3f}"
        return text


def score_new(readings: Sequence[Reading], absent: Sequence[Absent], *, source: str,
              ask: Ask, store: EpisodicStore, capture: str, target: str,
              unit: str = "", since: datetime.datetime | None = None,
              telemetry: Telemetry | None = None, clock: Clock | None = None,
              contract: str = "", origin: str = "",
              ask_after: datetime.timedelta = datetime.timedelta(0),
              horizon_weeks: int = 1) -> Scored:
    """Score the predictor *source* on what is new since the last scoring, and keep it.

    *ask* puts questions to the predictor (in the sandbox:
    :func:`sis.prediction_error.ask_in_sandbox` bound to the source and its
    entry). *since* defaults to :func:`default_since`. Each appended row is
    also emitted as ``prediction.error`` to *telemetry*, with its predictor,
    capture and revision, and the scoring as ``prediction.scored``. *contract*
    names whose predictor it is, on each row; *origin* only goes in the report.
    *ask_after* is the contract's (OMNI-239): each week is asked when its
    fixture asks it, not before an input the exam showed is known; and so is
    *horizon_weeks*, how far ahead it is asked about (OMNI-360).
    """
    predictor = version(source)
    series = store.scored()
    held = latest(series, target=target, predictor=predictor)
    asked = questions(readings, absent, target=target, ask_after=ask_after,
                      horizon_weeks=horizon_weeks)
    start = since if since is not None else default_since(series, asked, target=target)
    the_plan = plan(asked, held, since=start)
    answers = ask(the_plan.new) if the_plan.new else []
    steps = score(the_plan.new, list(answers), target=target, unit=unit).steps
    known = actual_known_at(readings, absent, target=target)
    new_rows = rows(the_plan, steps, target=target, predictor=predictor, capture=capture,
                    known=known, held=held, ts=now_iso(clock), contract=contract)
    store.append_scored(new_rows)
    if telemetry is not None:
        for row in new_rows:
            telemetry.emit("prediction.error", ref=capture, target=target, unit=unit,
                           contract=contract, predictor=predictor, capture=capture,
                           revision=row.revision, week=row.week, at=row.at, predicted=row.predicted,
                           actual=row.actual, error=row.error, climatology=row.climatology,
                           climatology_error=row.climatology_error, skill=row.skill,
                           note=row.note)
        telemetry.emit("prediction.scored", ref=capture, target=target, contract=contract,
                       predictor=predictor,
                       capture=capture, asked=len(the_plan.new),
                       new=sum(1 for row in new_rows if _first_answer(row)),
                       failed=sum(1 for row in new_rows if row.predicted is None),
                       revised=sum(1 for row in new_rows
                                   if row.predicted is not None and not _first_answer(row)))
    return Scored(predictor=predictor, capture=capture, asked=len(the_plan.new),
                  rows=tuple(new_rows), contract=contract, origin=origin)


@dataclass(frozen=True)
class Predictor:
    """The predictor a scoring asks: whose it is, its source, and where that came from."""

    contract: str              # the forecasting contract it implements
    entry: str                 # the function asked
    source: str
    origin: str                # "merged" (the VCS base branch), "local" (this checkout), "stub"
    # When each week is asked: the contract's (OMNI-239).
    ask_after: datetime.timedelta = datetime.timedelta(0)
    # A stochastic contract's draws per week (Phase C); its median is scored.
    # 0: a deterministic predictor, asked once.
    samples: int = 0
    # How many weeks ahead it forecasts: the contract's (OMNI-360).
    horizon_weeks: int = 1

    @property
    def version(self) -> str:
        return version(self.source)


def forecasters() -> tuple[FeatureContract, ...]:
    """The forecasting contracts whose predictor can be scored.

    The ones a modelled actor declares (:mod:`sis.modelled_actors`) and this
    checkout can judge, in the order they are declared.
    """
    from sis import contract

    held = {c.name: c for c in contract.REGISTERED_CONTRACTS
            if isinstance(c, contract.FeatureContract)}
    return tuple(held[name] for actor in modelled_actors.MODELLED_ACTORS
                 for name in actor.contracts if name in held)


def live_contract(actor: ModelledActor,
                  available: Sequence[FeatureContract] | None = None) -> FeatureContract | None:
    """*actor*'s live contract. Pure given *available*.

    With that one unavailable in this checkout: the actor's first that must
    beat a baseline (``skill``), else its first, else None.
    """
    held = [c for c in (available if available is not None else forecasters())
            if c.name in actor.contracts]
    return next((c for c in held if c.name == actor.live),
                next((c for c in held if c.skill is not None), held[0] if held else None))


def scored_contracts(name: str | None,
                     available: Sequence[FeatureContract] | None = None
                     ) -> tuple[FeatureContract, ...]:
    """The contracts scored after a capture: *name* if it forecasts, then every live one.

    Every declared modelled actor is scored, whichever contract the run is on.
    """
    held = tuple(available) if available is not None else forecasters()
    named = [c for c in held if c.name == name]
    live = [c for actor in modelled_actors.MODELLED_ACTORS
            if (c := live_contract(actor, held)) is not None]
    return tuple({c.name: c for c in (*named, *live)}.values())


def samples(contract: FeatureContract) -> int:
    """How many draws a week of *contract*'s predictor is asked: 0 if deterministic. Pure."""
    from sis.contract import Determinism

    return contract.sampled_runs if contract.determinism is Determinism.STOCHASTIC else 0


def forecast_contract(name: str | None,
                      available: Sequence[FeatureContract] | None = None) -> FeatureContract:
    """The contract whose predictor is scored. Pure given *available*.

    *name* when it names a forecaster; otherwise the first modelled actor's
    live contract (:func:`live_contract`). A run of a contract that forecasts
    nothing (``roman``) so scores the twin, not persistence.
    """
    held = tuple(available) if available is not None else forecasters()
    chosen = next((c for c in held if c.name == name), None) or next(
        (c for actor in modelled_actors.MODELLED_ACTORS
         if (c := live_contract(actor, held)) is not None), None)
    if chosen is None:
        raise ValueError("no forecasting contract is declared")
    return chosen


def resolve(contract: FeatureContract, *, merged: str, root: pathlib.Path) -> Predictor:
    """*contract*'s deployed predictor: merged, else built here, else its stub.

    *merged* is the entry module as merged on the VCS base branch ("" if
    absent), the same source the "already built" check judges. A built twin
    lives there, not in this checkout, so it comes first.
    """
    def made(source: str, origin: str) -> Predictor:
        return Predictor(contract=contract.name, entry=contract.entry, source=source,
                         origin=origin, ask_after=contract.ask_after, samples=samples(contract),
                         horizon_weeks=contract.horizon_weeks)

    if merged.strip():
        return made(merged, "merged")
    built = root / contract.entry_module
    if built.exists():
        return made(built.read_text(encoding="utf-8"), "local")
    if contract.stub_candidate_path is None:
        raise ValueError(f"{contract.name} has nothing built and no stub to score")
    return made((root / contract.stub_candidate_path).read_text(encoding="utf-8"), "stub")


def base_reader() -> Callable[[str], str]:
    """Reads a path as merged on the VCS base branch: GitHub with real adapters, else ""."""
    from sis.settings import cached_settings

    settings = cached_settings()
    if settings.adapters != "real" or settings.github is None:
        return lambda path: ""
    from sis.adapters import InMemoryTelemetry
    from sis.adapters_real import GitHubVersionControl

    return GitHubVersionControl(settings.github, InMemoryTelemetry()).live_target_source


def live_predictor(contract_name: str | None = None, *,
                   merged: Callable[[str], str] | None = None) -> Predictor:
    """The predictor scored after a capture, and judged by the model-error trigger.

    The deployed predictor of :func:`forecast_contract` (*contract_name*, else
    ``contracts.default``). *merged* reads a path from the VCS base branch,
    :func:`base_reader` by default; a failed read raises, never falls back to
    the stub, which would score the wrong model.
    """
    from sis import config
    from sis.paths import PROJECT_ROOT

    name = contract_name or config.get("contracts.default")
    contract = forecast_contract(str(name) if name else None)
    read = merged if merged is not None else base_reader()
    return resolve(contract, merged=read(contract.entry_module), root=PROJECT_ROOT)


def last_capture(lines: Sequence[dict[str, Any]]) -> str:
    """The id of a trace's last capture: what a row was scored after."""
    captures = [line for line in lines if line.get("kind") == "capture"]
    return str(captures[-1]["capture"]) if captures else "no-capture"


def _contract_series(contract_name: str, *,
                     root: pathlib.Path | None = None) -> frozenset[str]:
    """Every series currently shown in *contract_name*'s training or episode fixtures."""
    import hashlib

    from sis import sensor_trace
    from sis.paths import PROJECT_ROOT

    spec = next((c for c in forecasters() if c.name == contract_name), None)
    if spec is None:
        return frozenset()
    base = root or PROJECT_ROOT
    shown: set[str] = set()
    if spec.training is not None:
        training_path = base / spec.training.path
        if training_path.is_file():
            data = json.loads(training_path.read_text(encoding="utf-8"))
            state = data.get("state") or {}
            for rec in [*state.get("readings", ()), *state.get("absent", ())]:
                if isinstance(rec, Mapping) and "series" in rec:
                    shown.add(str(rec["series"]))
        else:
            shown.update(spec.training.series())
    for b in spec.backtests:
        ep = base / b.fixture
        if not ep.is_file():
            continue
        raw = ep.read_bytes()
        if b.fixture_sha256 is not None and hashlib.sha256(raw).hexdigest() != b.fixture_sha256:
            raise sensor_trace.TraceRefused(
                f"{b.fixture} does not match the sha256 listed in its private index")
        for state in json.loads(raw.decode("utf-8")).get("args", ()):
            if isinstance(state, Mapping):
                for rec in [*state.get("readings", ()), *state.get("absent", ())]:
                    if isinstance(rec, Mapping) and "series" in rec:
                        shown.add(str(rec["series"]))
    return frozenset(shown)


def adopted_traces(
    contract_name: str, *,
    sources_path: pathlib.Path | None = None,
    discovered_dir: pathlib.Path | None = None,
    text_dir: pathlib.Path | None = None,
    allowed_series: AbstractSet[str] | None = None,
) -> tuple[list[Reading], list[Absent]]:
    """Readings and absences from approved discovered and text traces on disk (OMNI-377).

    Reads each approved source whose adapter and trace file exist back through
    the sensor door (:func:`sis.sensor_trace.read_back`), filtered to series
    actually adopted in *contract_name*'s fixture (*allowed_series*), so a
    merged model receives its adopted columns during live scoring without
    leaking unadopted or reverted candidate series. A source with no trace file
    on disk is skipped; an unreadable or tampered trace raises
    :class:`~sis.sensor_trace.TraceRefused`.
    """
    from sis import scout, sensor_sources, sensor_trace, text_signals

    approved_file = sources_path or sensor_sources.APPROVED_SOURCES
    if not approved_file.is_file():
        return [], []
    approved = sensor_sources.load(approved_file)
    if not approved:
        return [], []
    wanted = (frozenset(allowed_series) if allowed_series is not None
              else _contract_series(contract_name))
    if not wanted:
        return [], []
    d_dir = discovered_dir or scout.TRACES
    t_dir = text_signals.TRACES if text_dir is None else text_dir
    schema = text_signals.schema_for(contract_name)
    readings: list[Reading] = []
    absent: list[Absent] = []
    for source_id in sorted(approved):
        entries: list[tuple[pathlib.Path, SourceRules]] = []
        if (adapter := scout.ADAPTERS.get(source_id)) is not None:
            if any(s in wanted for s in adapter.rules.series):
                entries.append((d_dir / f"{source_id}.jsonl", adapter.rules))
        if source_id in text_signals.TEXT_ADAPTERS and schema is not None:
            src_rules = schema.rules(source_id)
            if any(s in wanted for s in src_rules.series):
                entries.append((t_dir / f"{source_id}.jsonl", src_rules))
        for path, src_rules in entries:
            if not path.is_file():
                continue
            lines = sensor_trace.load(path)
            if not lines:
                continue
            src_readings, src_absent = sensor_trace.read_back(lines, src_rules)
            readings.extend(r for r in src_readings if r.series in wanted)
            absent.extend(a for a in src_absent if a.series in wanted)
    return readings, absent


def score_trace(trace: pathlib.Path, *, rules: SourceRules, predictor: Predictor,
                store: EpisodicStore, since: datetime.datetime | None = None,
                timeout_s: float = 120.0, telemetry: Telemetry | None = None,
                extra_traces: Sequence[tuple[pathlib.Path, SourceRules]] | None = None) -> Scored:
    """Read *trace* back through the door and :func:`score_new` *predictor* on it.

    The target and its unit are those of the modelled actor *predictor*'s
    contract belongs to. Approved discovered/text traces on disk (or
    *extra_traces* when given) are merged in through the sensor door too
    (OMNI-377). The predictor runs in a sandbox worker. Raises
    :class:`~sis.sensor_trace.TraceRefused` for a trace that is missing or
    does not read back, and ``ValueError`` for a store that keeps nothing, a
    contract no modelled actor declares, or a series in another unit than the
    actor's, which its thresholds are in.
    """
    from sis import sensor_trace
    from sis.episodic import NullEpisodicStore
    from sis.prediction_error import ask_in_sandbox

    if isinstance(store, NullEpisodicStore):
        raise ValueError("episodic.store is none, so there is no series to keep")
    actor = modelled_actors.of_contract(predictor.contract)
    lines = sensor_trace.load(trace)
    if not lines:
        raise sensor_trace.TraceRefused(
            f"no trace at {trace}: capture one first (scripts/capture_sensor.py)")
    base_r, base_a = sensor_trace.read_back(lines, rules)
    readings: list[Reading] = list(base_r)
    absent: list[Absent] = list(base_a)
    if extra_traces is not None:
        for path, src_rules in extra_traces:
            if not path.is_file():
                continue
            extra_lines = sensor_trace.load(path)
            if not extra_lines:
                continue
            extra_r, extra_a = sensor_trace.read_back(extra_lines, src_rules)
            readings.extend(extra_r)
            absent.extend(extra_a)
    else:
        adopted_r, adopted_a = adopted_traces(predictor.contract)
        readings.extend(adopted_r)
        absent.extend(adopted_a)
    source = predictor.source
    units = {r.unit for r in readings if r.series == actor.target}
    if units - {actor.unit}:
        raise ValueError(f"{actor.target} is in {', '.join(sorted(units))}, and modelled actor "
                         f"{actor.name} is declared in {actor.unit}")

    def ask(asked: Sequence[Question]) -> list[Any]:
        return ask_in_sandbox(source, predictor.entry, asked, timeout_s=timeout_s,
                              samples=predictor.samples)

    return score_new(readings, absent, source=source, ask=ask, store=store,
                     capture=last_capture(lines), target=actor.target, unit=actor.unit,
                     since=since, telemetry=telemetry, contract=predictor.contract,
                     origin=predictor.origin, ask_after=predictor.ask_after,
                     horizon_weeks=predictor.horizon_weeks)


__all__ = ["FIRST_WEEKS", "Plan", "Predictor", "Scored", "actual_known_at", "adopted_traces",
           "as_steps", "base_reader", "default_since", "forecast_contract", "forecasters",
           "last_capture", "latest", "live_contract", "live_predictor", "plan", "resolve",
           "rows", "samples", "score_new", "score_trace", "scored_contracts", "version"]
