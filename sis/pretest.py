"""sis.pretest — a screen on the training split before a holdout judgement (OMNI-325).

Your decision 3 carries the holdout budget over when a sensor column is
added, so a judgement on the held-out weeks stays scarce. Before one is
spent, a candidate must beat the merged model (or, with none, the baseline)
on the last weeks of its own training split: the **validation tail**.

The tail is out of sample. The proposer is shown the training split only up
to the moment the tail's first question is asked (:func:`visible`), in its
prompt and in its workbench, so it never sees a tail week's answer. The
gauntlet's ``pretest`` gate asks the tail's questions (:func:`episodes`) the
way the held-out fixture asks its own: the as-of view at the moment each
week's value first became known plus the contract's ``ask_after``
(:func:`sis.prediction_error.questions`), and the value the contract's horizon
later (OMNI-360) as the answer.

With about a year of training weeks it is a screen, not a verdict: only the
held-out judgement promotes. A rejection here is recorded under the gate
``pretest``, before the backtest, so it spends no holdout judgement
(:data:`sis.holdout.BEFORE_BACKTEST`).

**When it screens** (:func:`screens`): a deterministic contract (a stochastic
one is compared by a confidence interval, which eight weeks leave
inconclusive) with a skill to beat, a
split long enough for a tail, and held-out episodes that show no series the
split lacks. The licensed LA spot price, or a private sensor column, is
shown only in the private held-out fixture, so a model that reads it could
not be screened on the tail; there is no screen then, and nothing is hidden
from the proposer (:func:`shown`).

Pure but for :func:`held_out_series`, which reads the held-out fixtures. Guardrail code
(POLICY-FORBIDDEN): it decides what the proposer may see and which
candidates reach the exam.
"""

from __future__ import annotations

import datetime
import json
import pathlib
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import Any

from sis.backtest import FIXTURE_SCHEMA, Backtest, Split, TrainingSplit
from sis.clock import parse_event_time
from sis.contract import Determinism, FeatureContract
from sis.paths import PROJECT_ROOT
from sis.ports import Reading
from sis.prediction_error import DEFAULT_LOOKBACK, Question, questions
from sis.replay import as_of
from sis.sensor_input import Absent

# Scored weeks in the tail, and the fewest earlier weeks a split must keep
# for the proposer to fit on; a shorter split skips the screen.
TAIL_WEEKS = 8
MIN_FIT_WEEKS = 26
_EPSILON = datetime.timedelta(microseconds=1)


def _readings(training: TrainingSplit) -> tuple[list[Reading], list[Absent]]:
    state = training.state
    readings = [Reading.from_record(r, where=training.path) for r in state["readings"]]
    absent = [Absent(source=str(a["source"]), series=str(a["series"]), marker=str(a["marker"]),
                     event_time=parse_event_time(str(a["event_time"]), where=training.path),
                     known_at=parse_event_time(str(a["known_at"]), where=training.path))
              for a in state.get("absent", [])]
    return readings, absent


def tail(training: TrainingSplit, *, ask_after: datetime.timedelta = datetime.timedelta(0),
         lookback: datetime.timedelta = DEFAULT_LOOKBACK,
         horizon_weeks: int = 1) -> list[Question]:
    """The validation tail's questions, oldest first, or [] if the split is too short. Pure."""
    readings, absent = _readings(training)
    scored = [q for q in questions(readings, absent, target=training.target,
                                   lookback=lookback, ask_after=ask_after,
                                   horizon_weeks=horizon_weeks)
              if q.actual is not None and not q.skip]
    if len(scored) < TAIL_WEEKS + MIN_FIT_WEEKS:
        return []
    return scored[-TAIL_WEEKS:]


def visible(training: TrainingSplit, *, ask_after: datetime.timedelta = datetime.timedelta(0),
            horizon_weeks: int = 1) -> TrainingSplit:
    """The split as the proposer may see it: known before the tail's first question. Pure.

    The same split when it is too short for a tail.
    """
    asked = tail(training, ask_after=ask_after, horizon_weeks=horizon_weeks)
    if not asked:
        return training
    readings, absent = _readings(training)
    cutoff = asked[0].at - _EPSILON
    view = as_of(readings, absent, cutoff)
    state: dict[str, Any] = {
        **training.state, "as_of": cutoff.isoformat(),
        "readings": [r.as_record() for r in view.readings],
        "absent": [{"source": a.source, "series": a.series, "marker": a.marker,
                    "event_time": a.event_time.isoformat(),
                    "known_at": a.known_at.isoformat()} for a in view.absent],
    }
    return replace(training, state=state)


def episodes(training: TrainingSplit, *, series: AbstractSet[str],
             ask_after: datetime.timedelta = datetime.timedelta(0), horizon_weeks: int = 1
             ) -> list[tuple[str, str, str]]:
    """The tail as (name, fixture text, expect text), in the backtest schema. Pure.

    An episode shows only *series*, the ones the held-out fixture shows: the
    split's own context (the outage flag, OMNI-227) reaches no gate.
    """
    out = []
    for q in tail(training, ask_after=ask_after, horizon_weeks=horizon_weeks):
        name = f"tail-{q.week.date().isoformat()}"
        fixture = {"schema": FIXTURE_SCHEMA, "event_time": q.at.isoformat(),
                   "args": [{**q.state, **{
                       key: [r for r in q.state.get(key, []) if r["series"] in series]
                       for key in ("readings", "absent")}}]}
        expect = {"schema": FIXTURE_SCHEMA, "value": q.actual}
        out.append((name, json.dumps(fixture, sort_keys=True),
                    json.dumps(expect, sort_keys=True)))
    return out


def held_out_series(backtests: Sequence[Backtest], *, root: pathlib.Path = PROJECT_ROOT
                    ) -> frozenset[str] | None:
    """Every series any held-out episode shows; None if one cannot be read.

    All of them, since a sensor's history may begin after the first episode.
    """
    held = [b for b in backtests if b.split is Split.HOLDOUT]
    if not held:
        return None
    try:
        return frozenset(
            str(r["series"]) for b in held
            for state in json.loads((root / b.fixture).read_text(encoding="utf-8"))["args"]
            for r in [*state["readings"], *state.get("absent", [])])
    except (OSError, ValueError, KeyError, TypeError):
        return None  # the backtest gate reports the fixture itself


def screens(spec: FeatureContract, *, root: pathlib.Path = PROJECT_ROOT) -> bool:
    """Whether the pretest gate judges *spec*'s candidates on its validation tail."""
    return screened_series(spec, root=root) is not None


def screened_series(spec: FeatureContract, *, root: pathlib.Path = PROJECT_ROOT
                    ) -> frozenset[str] | None:
    """The series a tail episode shows *spec*'s candidates, or None for no screen."""
    training = spec.training
    if spec.determinism is Determinism.STOCHASTIC:
        return None  # eight weeks cannot separate two sets of samples
    if training is None or spec.skill is None or not tail(
            training, ask_after=spec.ask_after, horizon_weeks=spec.horizon_weeks):
        return None
    # An episode that cannot be read is no screen: the backtest gate reports it.
    held = held_out_series(spec.backtests, root=root)
    return held if held is not None and held <= set(training.series()) else None


def shown(spec: FeatureContract) -> TrainingSplit | None:
    """The training split the proposer is shown: less the tail when it screens."""
    if spec.training is None or not screens(spec):
        return spec.training
    return visible(spec.training, ask_after=spec.ask_after, horizon_weeks=spec.horizon_weeks)


def hidden_weeks(training: TrainingSplit, *,
                 ask_after: datetime.timedelta = datetime.timedelta(0),
                 horizon_weeks: int = 1) -> Sequence[str]:
    """The tail's answer weeks, for a log line. Pure."""
    return [q.next_week.date().isoformat() for q in tail(training, ask_after=ask_after,
                                                       horizon_weeks=horizon_weeks)
            if q.next_week is not None]


__all__ = ["MIN_FIT_WEEKS", "TAIL_WEEKS", "episodes", "held_out_series", "hidden_weeks",
           "screened_series", "screens", "shown", "tail", "visible"]
