"""sis.prediction_error — how wrong a predictor was, week by week (OMNI-36).

The Phase-A milestone: drive a predictor from a recorded trace or a generated
scenario, compute its error, and report it. **Nothing acts on the number.** An
error budget and skill against climatology are Phase B's triggers (D9); this
module starts no cycle, files nothing and pages no one, and imports nothing
that could (a test holds it to that).

**Climatology** (OMNI-195, the baseline D9's skill trigger measures against)
is asked every question too, on the host, never in a sandbox, and from exactly
the readings the predictor is shown: the same as-of view, back to the same
*lookback*. It is the latest value plus the mean change from the week 52
weeks earlier to the one after it, in up to :data:`CLIMATOLOGY_YEARS` earlier
years that view holds (:func:`climatology`). With the default 52-week lookback
that is the year before. Not the same ISO week: after a 53-week ISO year (2020,
2026) that is 53 weeks back, out of the predictor's sight, and a whole year
had no climatology and no skill (OMNI-238). Fifty-two weeks is the same week
of the season to within two days a year. A
seasonal change rather than a seasonal level, so a market that moved a dollar
since last year is not forecast to move back. A week with no earlier year in
the view has no climatology, and no skill is claimed for it. The
skill, ``1 - MAE(model) / MAE(climatology)`` over the weeks both were scored
on, is in the summary next to bias, MAE and RMSE: above 0 the model beats
climatology, at 0 it is no better, below 0 worse.

**The question** is the fixture builder's (:mod:`sis.fixture_builder`): at the
moment the target series' value for week *w* first became known, given
everything known then, what is its value for week *w* + 1? The predictor is
shown the as-of view at that moment (:func:`sis.replay.as_of`), so it is never
handed a reading before its ``known_at``. Its answer is compared with the value
for *w* + 1 as the trace holds it now, its latest vintage. A week with no value
for *w* + 1 (missing, or withdrawn by now) has nothing to compare with and is
counted as skipped, never scored as zero. Nor is a week whose next value was
already known when the question was asked, any vintage of it: a capture that
skipped a week, or a late release, brings two weeks in at one moment, and the
view would show the predictor its own answer (M34, OMNI-170; M32 in the
fixture builder). It is still asked, so the answers line up, and skipped.

**A horizon above one week** (OMNI-360, the contract's ``horizon_weeks``) asks
for the value *h* weeks after *w* instead, and climatology adds the change over
the same *h* weeks of earlier years. ``next_week`` is then the week asked about.
The questions are still asked every week, so neighbouring ones overlap.

**The error is signed**, prediction minus actual, in the series' unit ($/gal
for a price), so a model that is always late in a rising market shows as
biased, not merely noisy.

**The predictor is untrusted code.** It is a SOFT target the loop may rewrite,
so it runs in a :class:`~sis.sandbox_worker.SandboxWorker`, never in this
process; only JSON crosses. :func:`score` takes any callable for the pure
part, which is what the tests give it.

Guardrail code (POLICY-FORBIDDEN): it decides what a predictor is shown and
how it is judged.
"""

from __future__ import annotations

import bisect
import datetime
import hashlib
import math
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from sis.clock import ReplayClock
from sis.ports import Reading, Telemetry
from sis.replay import as_of
from sis.sensor_input import Absent

DEFAULT_LOOKBACK = datetime.timedelta(weeks=52)
# How far back climatology looks for "the same week last year": 52 weeks, not
# the same ISO week, which is 53 weeks back after a 53-week year (OMNI-238).
SEASON = datetime.timedelta(weeks=52)
HORIZON = datetime.timedelta(weeks=1)
# How many earlier years climatology averages the seasonal change over: enough
# to smooth one odd year, few enough to follow a market whose seasons changed.
CLIMATOLOGY_YEARS = 5
# A climatology MAE at or below this is perfect: the rest is float rounding.
_PERFECT = 1e-9
# A week whose next value is dated more than this after it is not "next week":
# a gap in the series, skipped rather than scored against a later week.
_NEXT_WEEK_SLACK = datetime.timedelta(days=3)


@dataclass(frozen=True)
class Question:
    """One step: what the predictor is shown at ``at``, and what came true."""

    week: datetime.datetime            # the last week of the target it is shown
    at: datetime.datetime              # when that week's value first became known
    state: dict[str, Any]              # the as-of view, shaped as a fixture argument
    next_week: datetime.datetime | None  # the week asked about: *horizon* weeks on
    actual: float | None               # the next week's value, latest vintage; None: skipped
    skip: str = ""                     # why a week with a next value is not scored
    climatology: float | None = None   # the baseline's forecast; None: no earlier year


@dataclass(frozen=True)
class Step:
    """One scored week."""

    week: datetime.datetime
    at: datetime.datetime
    predicted: float | None
    actual: float | None
    error: float | None                # predicted - actual
    note: str = ""                     # why a step was not scored
    climatology: float | None = None   # the baseline's forecast for the same week
    climatology_error: float | None = None  # climatology - actual, when both exist


# How :func:`score` notes a week the predictor itself failed: it raised, timed
# out, or answered something that is not a finite number.
FAILED = "the predictor failed"
NOT_A_NUMBER = "not a number"


def failed(step: Step) -> bool:
    """Whether the predictor failed *step*'s week, rather than it being skipped. Pure."""
    return (step.error is None and step.predicted is None
            and step.note.startswith((FAILED, NOT_A_NUMBER)))


@dataclass(frozen=True)
class Report:
    """A predictor's errors over a replay, and their summary."""

    target: str
    unit: str
    source: str
    steps: tuple[Step, ...]

    @property
    def scored(self) -> tuple[Step, ...]:
        return tuple(step for step in self.steps if step.error is not None)

    def summary(self) -> dict[str, Any]:
        """Count, bias (mean signed error), MAE and RMSE over the scored weeks.

        And climatology's MAE and the model's skill against it, both over the
        weeks the model and climatology were each scored on (``skill_weeks``):
        a week only one of them answered says nothing about which is better.
        """
        errors = [step.error for step in self.scored if step.error is not None]
        n = len(errors)
        pairs = [(abs(step.error), abs(step.climatology_error)) for step in self.steps
                 if step.error is not None and step.climatology_error is not None]
        model_mae = sum(m for m, _ in pairs) / len(pairs) if pairs else None
        climatology_mae = sum(c for _, c in pairs) / len(pairs) if pairs else None
        return {
            "target": self.target, "unit": self.unit, "source": self.source,
            "weeks": len(self.steps), "scored": n, "skipped": len(self.steps) - n,
            "bias": sum(errors) / n if n else None,
            "mae": sum(abs(e) for e in errors) / n if n else None,
            "rmse": math.sqrt(sum(e * e for e in errors) / n) if n else None,
            "skill_weeks": len(pairs),
            "climatology_mae": climatology_mae,
            "skill": skill(model_mae, climatology_mae),
        }


def skill(model_mae: float | None, climatology_mae: float | None) -> float | None:
    """``1 - model / climatology``; None when either is missing or climatology was perfect.

    A perfect climatology (up to float rounding, :data:`_PERFECT`) leaves no
    headroom to measure against, so no skill is claimed rather than an
    infinity, a division error or a ratio of rounding noise.
    """
    if model_mae is None or climatology_mae is None or climatology_mae <= _PERFECT:
        return None
    return 1.0 - model_mae / climatology_mae


def climatology(values: dict[datetime.datetime, float], week: datetime.datetime, *,
                years: int = CLIMATOLOGY_YEARS, horizon_weeks: int = 1) -> float | None:
    """The climatology forecast for *horizon_weeks* after *week*, from *values* alone.

    *values* is the target series as a model may see it (an as-of view):
    ``event_time -> value``. The forecast is *week*'s value plus the mean
    change from the week *n* times :data:`SEASON` earlier (within
    ``_NEXT_WEEK_SLACK``) to the one *horizon_weeks* on, for *n* up to *years*, over
    the earlier years that have both. None when *week* has no value or no
    earlier year has the pair. Pure: what it may see is the caller's to limit.
    """
    current = values.get(week)
    if current is None:
        return None
    ordered = sorted(values)
    position = {day: i for i, day in enumerate(ordered)}
    changes: list[float] = []
    for back in range(1, years + 1):
        then = _nearest(ordered, week - back * SEASON)
        after = None if then is None else _ahead(ordered, position[then], horizon_weeks)
        if then is None or after is None or after >= week:
            continue
        changes.append(values[after] - values[then])
    if not changes:
        return None
    return current + sum(changes) / len(changes)


def _ahead(ordered: Sequence[datetime.datetime], at: int,
           horizon_weeks: int) -> datetime.datetime | None:
    """The entry of *ordered* *horizon_weeks* after its entry *at*, or None. Pure.

    One week on is the entry that follows, further on the one nearest that
    day, each within ``_NEXT_WEEK_SLACK``: a gap is never bridged.
    """
    if horizon_weeks != 1:
        return _nearest(ordered, ordered[at] + horizon_weeks * HORIZON)
    if at + 1 >= len(ordered) \
            or ordered[at + 1] - ordered[at] > HORIZON + _NEXT_WEEK_SLACK:
        return None
    return ordered[at + 1]


def _nearest(ordered: Sequence[datetime.datetime],
             day: datetime.datetime) -> datetime.datetime | None:
    """The entry of *ordered* nearest *day*, if within ``_NEXT_WEEK_SLACK``. Pure."""
    at = bisect.bisect_left(ordered, day)
    near = [ordered[i] for i in (at - 1, at) if 0 <= i < len(ordered)]
    best = min(near, key=lambda d: abs(d - day), default=None)
    return best if best is not None and abs(best - day) <= _NEXT_WEEK_SLACK else None


def _record(reading: Reading) -> dict[str, Any]:
    return reading.as_record()


def _absent_record(item: Absent) -> dict[str, Any]:
    return {"source": item.source, "series": item.series, "marker": item.marker,
            "event_time": item.event_time.isoformat(), "known_at": item.known_at.isoformat()}


def questions(readings: Iterable[Reading], absent: Iterable[Absent], *, target: str,
              start: datetime.datetime | None = None, end: datetime.datetime | None = None,
              lookback: datetime.timedelta = DEFAULT_LOOKBACK,
              ask_after: datetime.timedelta = datetime.timedelta(0), horizon_weeks: int = 1,
              clock: ReplayClock | None = None) -> list[Question]:
    """Every question a replay of these vintages asks, in the order it asks them.

    One per week of *target* whose first vintage became known in ``[start,
    end)``, ordered by that moment. *clock*, if given, is advanced to each one
    as it is asked, as :func:`sis.ports.replay` does for a reading. The state
    holds what was known then, back to *lookback* before the week asked about,
    and climatology is computed from the same readings. *ask_after* moves the
    moment each question is asked past its week's first vintage, as a
    fixture's ``Question.ask_after`` does (OMNI-239). *horizon_weeks* is the
    contract's (OMNI-360).
    """
    readings, absent = tuple(readings), tuple(absent)
    first: dict[datetime.datetime, datetime.datetime] = {}
    for reading in readings:
        if reading.series == target:
            known = first.get(reading.event_time)
            first[reading.event_time] = reading.known_at if known is None \
                else min(known, reading.known_at)
    # The moment each week is asked: as its fixture asks it (OMNI-239). The
    # check below still refuses one whose next week is known by then (M34).
    asked_at = {week: known + ask_after for week, known in first.items()}
    weeks = sorted(first)
    position = {week: i for i, week in enumerate(weeks)}
    latest = as_of(readings, absent, datetime.datetime.max.replace(tzinfo=datetime.UTC))
    now = {r.event_time: r.value for r in latest.readings if r.series == target}
    out: list[Question] = []
    for week, at in sorted(asked_at.items(), key=lambda item: (item[1], item[0])):
        if (start is not None and at < start) or (end is not None and at >= end):
            continue
        if clock is not None:
            clock.advance_to(at)
        view = as_of(readings, absent, at)
        floor = week - lookback
        shown = [r for r in view.readings if r.event_time >= floor]
        state = {"as_of": at.isoformat(),
                 "readings": [_record(r) for r in shown],
                 "absent": [_absent_record(a) for a in view.absent if a.event_time >= floor]}
        # Climatology sees what the predictor is shown and no more, or part of
        # its lead would be history no change to the predictor could use (L77).
        seen = {r.event_time: r.value for r in shown if r.series == target}
        next_week = _ahead(weeks, position[week], horizon_weeks)
        actual: float | None = None
        skip = ""
        if next_week is not None:
            actual = now.get(next_week)     # None: withdrawn by now
            if first[next_week] <= at:
                # Its first vintage, not only its latest: any vintage known by
                # then is in the view (M34, OMNI-170).
                actual, skip = None, "the next week was already known when asked"
        base = climatology(seen, week, horizon_weeks=horizon_weeks)
        out.append(Question(week=week, at=at, state=state, next_week=next_week, actual=actual,
                            skip=skip, climatology=base))
    return out


Predict = Callable[[dict[str, Any]], Any]


def score(asked: Sequence[Question], answers: Sequence[Any | BaseException], *,
          target: str, unit: str = "", source: str = "") -> Report:
    """The report for *answers* to *asked*, one each, an exception for a failed call."""
    if len(answers) != len(asked):
        raise ValueError(f"{len(answers)} answers to {len(asked)} questions")
    steps: list[Step] = []
    for question, answer in zip(asked, answers, strict=True):
        # Climatology is scored whatever the predictor answered: its errors are
        # the same series whichever model is judged against them.
        base = question.climatology
        base_error = base - question.actual \
            if base is not None and question.actual is not None else None
        if isinstance(answer, BaseException):
            steps.append(Step(question.week, question.at, None, question.actual, None,
                              f"{FAILED}: {answer}", base, base_error))
            continue
        predicted_or_none = _finite(answer)
        if predicted_or_none is None:
            steps.append(Step(question.week, question.at, None, question.actual, None,
                              f"{NOT_A_NUMBER}: {_shown(answer)!r}", base, base_error))
            continue
        predicted = predicted_or_none
        if question.actual is None:
            steps.append(Step(question.week, question.at, predicted, None, None,
                              question.skip or "no value for the next week to compare with",
                              base, None))
            continue
        steps.append(Step(question.week, question.at, predicted, question.actual,
                          predicted - question.actual, "", base, base_error))
    return Report(target=target, unit=unit, source=source, steps=tuple(steps))


def _finite(answer: Any) -> float | None:
    """*answer* as a finite float, or None when it is not a plain finite number.

    An int too large for a float is not one: JSON carries an int of any size,
    and ``math.isfinite`` raises ``OverflowError`` on it (OMNI-201, L73).
    """
    if isinstance(answer, bool) or not isinstance(answer, int | float):
        return None
    try:
        value = float(answer)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _shown(answer: Any) -> str:
    """The first 40 characters of *answer*, without formatting a huge int whole."""
    if isinstance(answer, int) and not isinstance(answer, bool) \
            and answer.bit_length() > 256:
        return f"{'-' if answer < 0 else ''}an int of {answer.bit_length()} bits"
    return str(answer)[:40]


def ask(predict: Predict, asked: Sequence[Question]) -> list[Any | BaseException]:
    """Call a trusted *predict* in this process. For tests and trusted code only."""
    answers: list[Any | BaseException] = []
    for question in asked:
        try:
            answers.append(predict(question.state))
        except Exception as exc:  # noqa: BLE001 - a failed step is a reported outcome
            answers.append(exc)
    return answers


# A sampled batch's time limit grows with its draws, but a hung sampler must
# not hold a capture (and the AWS run behind it) for an hour.
MAX_SAMPLED_TIMEOUT_S = 600.0


def sample_seeds(week: datetime.datetime, runs: int) -> list[int]:
    """The *runs* distinct seeds a sampled predictor is asked *week* with. Pure.

    A hash of the week and the draw, so scoring one version twice gives the
    same answer, and each week gets its own draws (cf. OMNI-334).
    """
    when = week.astimezone(datetime.UTC) if week.tzinfo is not None else week
    out: list[int] = []
    draw = 0
    while len(out) < runs:
        key = f"{when.isoformat()}\0{draw}".encode()
        seed = int.from_bytes(hashlib.sha256(key).digest()[:4], "big") & 0x7FFFFFFF
        if seed not in out:
            out.append(seed)
        draw += 1
    return out


def point_forecast(samples: Sequence[Any]) -> Any:
    """A sampled week's answer: the median of its samples, or why there is none. Pure.

    The first failed draw is the week's failure; a draw that is not a finite
    number fails the week too, so a broken sampler is never scored on its
    healthy draws.
    """
    for sample in samples:
        if isinstance(sample, BaseException):
            return sample
    numbers: list[float] = []
    for sample in samples:
        if isinstance(sample, bool) or not isinstance(sample, int | float) \
                or not math.isfinite(sample):
            return RuntimeError("a sample is not a finite number")
        numbers.append(float(sample))
    if not numbers:
        return RuntimeError("no samples")
    return statistics.median(numbers)


def ask_in_sandbox(source: str, entry: str, asked: Sequence[Question], *,
                   timeout_s: float = 120.0, samples: int = 0) -> list[Any | BaseException]:
    """Ask an untrusted predictor, *source*, through a sandbox worker: one batch.

    A sandbox fault (``exc.harness``) still raises, since no predictor was
    judged; a predictor's own load, crash, protocol or timeout fault becomes
    that step's failed answer so the error series records it (OMNI-289).

    With *samples*, the predictor is stochastic (Phase C): each week is asked
    once per seed of :func:`sample_seeds`, and its answer is
    :func:`point_forecast`, the median, which the error series scores. The
    batch gets *samples* times the time, up to :data:`MAX_SAMPLED_TIMEOUT_S`.
    """
    if not samples:
        return _ask_calls(source, entry, [[question.state] for question in asked],
                          timeout_s=timeout_s)
    seeds = [sample_seeds(question.week, samples) for question in asked]
    calls = [[question.state, seed] for question, drawn in zip(asked, seeds, strict=True)
             for seed in drawn]
    answers = _ask_calls(source, entry, calls,
                         timeout_s=min(timeout_s * samples, MAX_SAMPLED_TIMEOUT_S),
                         per_call_timeout_s=timeout_s, group_size=samples)
    return [point_forecast(answers[n * samples:(n + 1) * samples]) for n in range(len(asked))]


def _ask_calls(source: str, entry: str, calls: Sequence[list[Any]], *,
               timeout_s: float, per_call_timeout_s: float | None = None,
               group_size: int = 1) -> list[Any | BaseException]:
    """Each argument list in *calls* put to *source*'s *entry*, in one worker if it can."""
    from sis.sandbox_worker import SandboxWorker, WorkerError, WorkerStartError

    if not calls:
        return []
    try:
        with SandboxWorker(source, entry, call_timeout_s=timeout_s).start() as worker:
            reply = worker.call(list(calls))
        return [result.value if result.ok else RuntimeError(result.error or "failed")
                for result in reply.results]
    except WorkerStartError as exc:
        if exc.harness:
            raise
        return [exc] * len(calls)
    except WorkerError as exc:
        if exc.harness:
            raise
        if len(calls) == 1:
            return [exc]

    # One call in the batch hung, exited or corrupted the pipe: ask one by
    # one with the per-call timeout, reusing a worker across healthy calls so
    # only the broken one(s) restart one. For a sampled week (group_size > 1),
    # one failed draw already fails the week, so skip its remaining draws.
    single_timeout = per_call_timeout_s if per_call_timeout_s is not None else timeout_s
    answers: list[Any | BaseException] = []
    live: SandboxWorker | None = None
    group_failed: dict[int, BaseException] = {}
    try:
        for idx, call in enumerate(calls):
            group = idx // group_size if group_size > 1 else idx
            if group in group_failed:
                answers.append(group_failed[group])
                continue
            try:
                if live is None:
                    live = SandboxWorker(source, entry, call_timeout_s=single_timeout).start()
                one = live.call([call]).results[0]
                if one.ok:
                    answers.append(one.value)
                else:
                    err = RuntimeError(one.error or "failed")
                    answers.append(err)
                    if group_size > 1:
                        group_failed[group] = err
            except WorkerError as step_exc:
                if live is not None:
                    live.close()
                    live = None
                if step_exc.harness:
                    raise
                answers.append(step_exc)
                if group_size > 1:
                    group_failed[group] = step_exc
    finally:
        if live is not None:
            live.close()
    return answers


class Recorder(Protocol):
    """Where a summary is kept: ``SelfModel.record``'s shape (``kind``, ``ref``, details)."""

    def __call__(self, kind: str, ref: str, **detail: Any) -> object: ...


def publish(report: Report, telemetry: Telemetry, *, ref: str,
            record: Recorder | None = None) -> None:
    """Emit the error series to *telemetry*, and its summary to *record* if given.

    One ``prediction.error`` event per week and one ``prediction.summary``.
    *record* is the SelfModel's provenance (``self_model.record.remote``), the
    home the SLO metrics have. Neither is read by anything that acts: that is
    Phase B.
    """
    for step in report.steps:
        telemetry.emit("prediction.error", ref=ref, target=report.target,
                       week=step.week.isoformat(), at=step.at.isoformat(),
                       predicted=step.predicted, actual=step.actual, error=step.error,
                       climatology=step.climatology,
                       climatology_error=step.climatology_error,
                       unit=report.unit, note=step.note)
    summary = report.summary()
    telemetry.emit("prediction.summary", ref=ref, **summary)
    if record is not None:
        record("prediction_error", ref, **summary)


def table(report: Report) -> str:
    """The per-week errors and the summary, as lines for a terminal."""
    lines = [f"{'week':<10}  {'known at':<16}  {'predicted':>9}  {'actual':>9}  {'error':>8}"
             f"  {'climatology':>11}  {'clim err':>8}"]
    for step in report.steps:
        def cell(value: float | None, width: int) -> str:
            return f"{value:>{width}.3f}" if value is not None else f"{'-':>{width}}"
        lines.append(f"{step.week:%Y-%m-%d}  {step.at:%Y-%m-%d %H:%M}  "
                     f"{cell(step.predicted, 9)}  {cell(step.actual, 9)}  "
                     f"{cell(step.error, 8)}  {cell(step.climatology, 11)}  "
                     f"{cell(step.climatology_error, 8)}"
                     + (f"  {step.note}" if step.note else ""))
    s = report.summary()

    def num(value: float | None, sign: str = "") -> str:
        return "-" if value is None else f"{value:{sign}.3f}"

    lines.append(f"{s['scored']} of {s['weeks']} weeks scored ({report.unit}): "
                 f"bias {num(s['bias'], '+')}, MAE {num(s['mae'])}, RMSE {num(s['rmse'])}")
    if s["skill_weeks"]:
        lines.append(f"against climatology over {s['skill_weeks']} weeks: "
                     f"climatology MAE {num(s['climatology_mae'])}, "
                     f"skill {num(s['skill'], '+')} (above 0 beats climatology)")
    else:
        lines.append("against climatology: no week had an earlier year to learn from")
    return "\n".join(lines)


__all__ = ["CLIMATOLOGY_YEARS", "Question", "Report", "Step", "ask",
           "ask_in_sandbox", "climatology", "point_forecast", "publish", "questions",
           "sample_seeds", "score", "skill", "table"]
