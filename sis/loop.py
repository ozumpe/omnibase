"""sis.loop — the long-running driver loop (the "server" part).

``main.py`` runs one cycle and exits; this runs cycles until told to stop. It is
the difference between a self-improvement *cycle* and a self-improving *server*.

Kept testable by the project convention — a pure policy + injectable I/O:

- :func:`decide` is a pure function (breaker/budget/work → RUN | SKIP | STOP),
  unit-testable without Ray, time, or a network.
- :func:`run_loop` is the orchestrator with everything injected (a ``poll``
  callback, a ``run_cycle`` callback, the clock, a stop Event, a cycle bound),
  so tests drive it with fakes and it always terminates.
- :func:`serve` is the thin shell that wires the real Ray reads + ``org.run_cycle``
  and installs SIGINT/SIGTERM handlers.

Two independent exit conditions, on purpose:
- **``stop_event``** — graceful shutdown. A signal handler (or a test) sets it;
  the sleep is ``event.wait`` so shutdown is immediate, not after the interval.
- **``max_cycles``** — run at most N cycles then return (the test bound).
The loop also exits when the breaker trips or the budget is exhausted.
"""

from __future__ import annotations

import signal
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any

from sis import artifact_sync, budget_share, holdout
from sis.artifact_sync import ArtifactSync
from sis.episodic import CONVERGED_STATUSES, STAGED_PASS, EpisodicEvent

if TYPE_CHECKING:
    import datetime

    from sis.contract import FeatureContract
    from sis.futility import Guard
    from sis.model_error import BudgetRule, Decision, SkillRule
    from sis.modelled_actors import ModelledActor
    from sis.ports import Cloud
    from sis.prediction_error import Step
    from sis.staged_cycle import Turn


class Action(str, Enum):
    RUN = "run"    # a trigger fired and we're clear to spend — run a cycle
    SKIP = "skip"  # idle tick: nothing to do, wait and poll again
    STOP = "stop"  # terminal: breaker open or budget exhausted — leave the loop


@dataclass(frozen=True)
class Work:
    """One unit of intake for a cycle — a proposal to refine and build.

    ``trigger`` names what started it (empty for a canned proposal) and
    ``evidence`` the numbers behind it. Only the model-error trigger names
    itself, so a named trigger is a retrain (:attr:`retrain`). The body says the same in words, so
    the spec the cycle writes records why it ran.
    """

    title: str
    body: str
    trigger: str = ""
    evidence: Mapping[str, Any] = field(default_factory=dict)
    # A later cycle of a retrain already started and recorded: a review's
    # revision or another attempt (OMNI-256). It is not a new retrain.
    continued: bool = False

    @property
    def retrain(self) -> bool:
        """A model-error cycle: improve a built model, not build one (OMNI-237)."""
        return bool(self.trigger)


@dataclass(frozen=True)
class Tick:
    """A snapshot the loop policy decides on."""

    breaker_open: bool
    budget_ok: bool
    work: Work | None
    # An operator's pause (sis.admin, OMNI-61). Unlike an open breaker it
    # does not stop the loop: it idles, and picks up again on resume.
    paused: bool = False


def decide(tick: Tick) -> Action:
    """Pure loop policy. No Ray, no time, no I/O — just the decision."""
    if tick.breaker_open or not tick.budget_ok:
        return Action.STOP  # frozen loop / out of money: run_loop's on_stop pages
    if tick.paused:
        return Action.SKIP  # an operator said wait; keep polling for resume
    if tick.work is None:
        return Action.SKIP  # nothing triggered this tick
    return Action.RUN


def converged(statuses: Sequence[str], after: int) -> bool:
    """Whether the last *after* cycles all found nothing to improve. Pure (OMNI-138).

    "Nothing to improve" is no change, or no gain from the base. They cost no
    breaker count, so without this a finished target would keep spending until
    the budget ran out. Anything else in between resets the run: an accepted
    step, a failure, and an inconclusive benchmark, which only a candidate that
    looked faster reaches (L50, OMNI-145). That one stays neutral for the
    breaker, but it is no evidence that there is nothing left to gain.
    """
    n = max(1, after)
    return len(statuses) >= n and all(s in CONVERGED_STATUSES for s in statuses[-n:])


def holdout_stop_note(result: Mapping[str, Any]) -> str | None:
    """Why the loop stops after a cycle the holdout budget refused, else None. Pure.

    A spent budget (OMNI-207, D5) refuses every later cycle on the contract
    too, so the loop ends rather than polling into the same refusal. The
    cycle itself already paged, as a neutral stop.
    """
    if result.get("status") != "holdout_spent":
        return None
    held = result.get("holdout")
    used = held.get("used") if isinstance(held, Mapping) else None
    return (f"{result.get('contract') or 'the target'} has used its holdout budget"
            + (f" ({used} judgement(s))" if used is not None else ""))


def budget_stop_note(result: Mapping[str, Any]) -> str | None:
    """Why the loop stops after a cycle the spend cap refused, else None. Pure.

    The cycle already paged (CRITICAL). Before OMNI-240 the loop polled on,
    and each later tick was refused and paged again, until max_cycles: the
    poll checked a smaller estimate than the cycle reserves. Nothing changes
    the budget inside a run, so one refusal ends it.
    """
    if result.get("status") != "budget_denied":
        return None
    if result.get("share_denied"):
        return "this actor's budget share refused the next cycle"
    return "the spend cap refused the next cycle (brakes.budget_usd)"


def stop_alert(tick: Tick, cycles_run: int) -> tuple[str, str] | None:
    """The page a loop stop needs, as (title, body), or None. Pure (OMNI-62).

    A STOP means no further cycle will start until a human acts, so it pages —
    once. A breaker that tripped during this run was already paged at the trip
    (``org.run_cycle``); one that was open before the first cycle was not, and
    a budget that ran out stopped the loop silently (KNOWN_ISSUES L24) while
    this module's own comment claimed "the human was already paged".
    """
    if tick.breaker_open:
        if cycles_run:
            return None  # paged when it tripped
        return ("loop did not start: circuit breaker already open",
                "The loop found the breaker open before running a single cycle — "
                "tripped in an earlier run, or held open because brake state was "
                "unreadable. Inspect with `python -m sis.admin status`.")
    if not tick.budget_ok:
        return ("loop stopped: spend budget exhausted",
                f"After {cycles_run} cycle(s) the next estimate would exceed "
                "brakes.budget_usd. No cycle starts until the budget is raised.")
    return None


def stop_summary(
    tick: Tick | None,
    cycles_run: int,
    *,
    max_cycles: int | None,
    interrupted: bool,
    trip_reason: str | None,
    spent_usd: float,
    budget_usd: float,
    converged_note: str | None = None,
) -> str:
    """One console line: why the loop stopped, and where spend stands. Pure.

    OMNI-123: the first AWS run printed ``loop stopped after 2 cycle(s)`` — not
    that the breaker had tripped, nor why. *tick* is the one that made
    :func:`decide` return STOP, or None when the loop ended by max_cycles or a
    stop signal rather than by a condition. *converged_note* says the loop
    stopped itself because the target converged (OMNI-138); it sets the stop
    event to do so, which is why it is checked before *interrupted*.
    """
    if tick is not None and tick.breaker_open:
        why = f"circuit breaker open ({trip_reason or 'reason not recorded'})"
    elif tick is not None and not tick.budget_ok:
        why = "spend budget exhausted"
    elif converged_note:
        why = converged_note
    elif interrupted:
        why = "interrupted (Ctrl-C, SIGTERM or a closed terminal)"
    elif max_cycles is not None and cycles_run >= max_cycles:
        why = f"reached loop.max_cycles ({max_cycles})"
    else:
        why = "no further work"
    return (f"[loop] stopped after {cycles_run} cycle(s): {why}; "
            f"spent ${spent_usd:.4f} of ${budget_usd:.2f}")


def run_loop(
    poll: Callable[[], Tick],
    run_cycle: Callable[[Work], dict[str, Any]],
    *,
    interval_s: float = 30.0,
    max_cycles: int | None = None,
    stop_event: threading.Event | None = None,
    sleep: Callable[[float], None] | None = None,
    on_stop: Callable[[Tick, int], None] | None = None,
    stop_when_idle: bool = False,
) -> list[dict[str, Any]]:
    """Drive cycles until a stop condition. Returns the results of cycles run.

    Everything time/Ray-shaped is injected, so this is fully unit-testable and
    always terminates: pass ``max_cycles`` and/or a pre-set ``stop_event``.

    ``stop_when_idle`` ends the loop at the first tick that starts no work and
    is not an operator's pause: a batch run (the weekly AWS run with the
    model-error trigger, OMNI-242) ends instead of polling for a breach that
    may be weeks away. A pause still idles, since a resume is expected.

    ``on_stop`` is called with the tick that made :func:`decide` return STOP
    and the number of cycles run — not on ``max_cycles`` or a stop event, which
    are an operator's choices rather than a condition someone must act on.
    """
    stop = stop_event or threading.Event()
    # Default sleep is the *interruptible* wait, so setting the stop event wakes
    # the loop immediately instead of after the full interval.
    do_sleep = sleep if sleep is not None else stop.wait
    results: list[dict[str, Any]] = []
    cycles = 0
    while not stop.is_set():
        if max_cycles is not None and cycles >= max_cycles:
            break
        action = decide(tick := poll())
        if action is Action.STOP:
            if on_stop is not None:
                on_stop(tick, cycles)
            break
        if action is Action.RUN:
            assert tick.work is not None  # decide() guarantees this
            results.append(run_cycle(tick.work))
            cycles += 1
        elif stop_when_idle and not tick.paused:
            break
        do_sleep(interval_s)
    return results


def once(title: str, body: str) -> Callable[[], Work | None]:
    """A trigger that yields one :class:`Work`, then ``None`` — a single build.

    A real deployment swaps this for a trigger that polls the intake space for
    new proposals (or a sustained-SLO-breach detector once there is a served
    endpoint to measure).
    """
    pending: list[Work] = [Work(title, body)]

    def _trigger() -> Work | None:
        return pending.pop() if pending else None

    return _trigger


def repeat(title: str, body: str) -> Callable[[], Work | None]:
    """A trigger that always yields the same :class:`Work`.

    For a demo that keeps running cycles — terminate it with ``max_cycles`` or a
    stop signal. (``once`` runs one build then idles; ``repeat`` never runs dry,
    so ``max_cycles`` is a clean bound and an idle interval never busy-spins.)
    """
    work = Work(title, body)
    return lambda: work


# --------------------------------------------------------------------------
# The real trigger: a sustained SLO breach on live traffic
# --------------------------------------------------------------------------

# A breach decision needs enough requests behind it to mean anything: the p99 of
# a five-request window *is* one slow request. Spending an LLM cycle on that is
# the online restatement of L5's noise-floor problem, so the floor is a first
# class parameter rather than a hidden constant.
DEFAULT_MIN_BREACH_SAMPLES = 20

# How many consecutive breaching ticks before the loop acts. CLAUDE.md/DESIGN.md
# §4: trigger on a *sustained* breach over a rolling window, never a single spike.
DEFAULT_BREACH_WINDOW_TICKS = 3


def window_in_breach(
    metrics: Mapping[str, float],
    *,
    slo_p99_s: float,
    min_samples: int = DEFAULT_MIN_BREACH_SAMPLES,
) -> bool:
    """Is this one ``live_metrics`` window over the SLO? Pure.

    A window that hasn't cleared ``min_samples`` is *not* a breach — too little
    traffic to judge. An empty window reports ``p99=0.0``, so it also reads as
    healthy, which is the safe direction: no traffic must never start a cycle.
    """
    if metrics.get("samples", 0.0) < min_samples:
        return False
    return metrics.get("p99", 0.0) > slo_p99_s


def serve_breach(
    metrics: Mapping[str, float],
    *,
    slo_p99_s: float,
    consecutive: int,
    breach_window_ticks: int = DEFAULT_BREACH_WINDOW_TICKS,
    min_samples: int = DEFAULT_MIN_BREACH_SAMPLES,
) -> bool:
    """Sustained breach only — never a single spike. Pure.

    ``consecutive`` is how many *prior* consecutive ticks were already in
    breach; this tick completes the streak when the total reaches
    ``breach_window_ticks``. The counter lives in the caller
    (:func:`breach_trigger` owns it) so this stays a function of its arguments.
    """
    if breach_window_ticks < 1:
        raise ValueError(f"breach_window_ticks must be >= 1, got {breach_window_ticks}")
    if not window_in_breach(metrics, slo_p99_s=slo_p99_s, min_samples=min_samples):
        return False
    return consecutive + 1 >= breach_window_ticks


def breach_trigger(
    cloud: Cloud,
    version: str,
    *,
    slo_p99_s: float,
    title: str,
    body: str,
    window_s: float = 60.0,
    breach_window_ticks: int = DEFAULT_BREACH_WINDOW_TICKS,
    min_samples: int = DEFAULT_MIN_BREACH_SAMPLES,
) -> Callable[[], Work | None]:
    """The real monitor, in the shape ``serve()``'s ``trigger`` expects.

    The impure half of :func:`serve_breach`: it owns the ``live_metrics`` read
    and the consecutive-tick counter, and yields :class:`Work` only when the
    breach is sustained. Drop-in for :func:`repeat` — this is what makes
    ``main.py --loop`` a self-improving *server* rather than a scheduler
    replaying one canned proposal.

    The streak resets both when a tick comes back healthy and after firing, so a
    long outage produces one cycle per ``breach_window_ticks``, not one per tick.
    """
    consecutive = 0

    def _trigger() -> Work | None:
        nonlocal consecutive
        metrics = cloud.live_metrics(version, window_s)
        if serve_breach(metrics, slo_p99_s=slo_p99_s, consecutive=consecutive,
                        breach_window_ticks=breach_window_ticks,
                        min_samples=min_samples):
            consecutive = 0
            return Work(title, body)
        consecutive = (
            consecutive + 1
            if window_in_breach(metrics, slo_p99_s=slo_p99_s, min_samples=min_samples)
            else 0
        )
        return None

    return _trigger


# --------------------------------------------------------------------------
# The model-error trigger: a sustained breach of a predictor's error (OMNI-197)
# --------------------------------------------------------------------------


def model_error_work(decisions: Sequence[Decision], *, title: str,
                     body: str) -> Work | None:
    """The cycle that the firing decisions start, or None if none fired. Pure.

    One cycle whichever triggers fired: both ask for the same thing, a better
    predictor. Its body ends with why it runs, and ``evidence`` carries each
    fired trigger's window: the cycle's spec records the reason.
    """
    fired = [d for d in decisions if d.fire]
    if not fired:
        return None
    evidence = {d.trigger.value: {"weeks": d.stats.weeks, "scored": d.stats.scored,
                                  "mae": d.stats.mae, "paired": d.stats.paired,
                                  "skill": d.stats.skill,
                                  "through": (d.counted_through.date().isoformat()
                                              if d.counted_through else None)}
                for d in fired}
    why = "\n".join(f"- {d.reason}" for d in fired)
    return Work(title, f"{body}\n\nWhy this cycle runs (model-error trigger):\n{why}",
                trigger="+".join(d.trigger.value for d in fired), evidence=evidence)


def firing_key(decision: Decision) -> str:
    """The key a model-error firing is acted on once by: trigger and window end. Pure."""
    through = decision.counted_through.date().isoformat() if decision.counted_through else None
    return f"{decision.trigger.value}@{through}"


def work_firings(work: Work) -> tuple[str, ...]:
    """The :func:`firing_key` of each firing behind *work*, from its evidence. Pure."""
    return tuple(f"{name}@{window.get('through')}" for name, window in work.evidence.items()
                 if isinstance(window, Mapping))


def model_error_page(decisions: Sequence[Decision]) -> tuple[str, str] | None:
    """The page an error-budget breach needs, as (title, body), or None. Pure.

    Only the absolute budget pages (D9): the twin is unfit right now and a
    human should stop trusting it. Skill decay is headroom, worth a cycle and
    not a person's attention.
    """
    budget = next((d for d in decisions if d.fire and d.trigger.value == "error_budget"), None)
    if budget is None:
        return None
    return ("model error over budget: the twin is unfit",
            f"{budget.reason}. An improvement cycle starts; until a better predictor is "
            "merged, treat its forecasts with less confidence.")


def model_error_reading(
    decisions: Sequence[tuple[Decision, Decision]],
    *,
    budget: BudgetRule,
    floor: SkillRule,
    window_weeks: int,
    weeks: int,
    through: datetime.datetime | None,
    acted: Iterable[str] = (),
) -> tuple[str, ...]:
    """What the model-error trigger read this tick, one line per trigger. Pure.

    *decisions* is :func:`sis.model_error.replay` over a series of *weeks*
    weeks whose newest is *through*. The latest window's verdict is
    each trigger's ``Decision.reason`` plus how far its streak has got, so a
    quiet run's log says whether it is quiet because the twin is healthy or
    because there was nothing to judge (OMNI-286). A firing in *acted* (see
    :func:`firing_key`) says it was acted on already. The lines carry error
    and skill only, never a price.
    """
    if not decisions:
        return (f"[loop] model-error: {weeks} week(s) in the series, fewer than one window of "
                f"{window_weeks}: nothing judged",)
    done = set(acted)
    end = f" (window to {through.date().isoformat()})" if through is not None else ""
    lines = []
    for decision, windows in zip(decisions[-1], (budget.windows, floor.windows), strict=True):
        name = decision.trigger.value
        text = decision.reason.removeprefix(f"{name}: ")
        if not decision.in_breach:
            text += f", 0 of {windows} window(s) in a row"
        elif decision.fire:
            text += (": fired, acted on already" if firing_key(decision) in done
                     else ": fired")
        lines.append(f"[loop] model-error {name}{end}: {text}")
    return tuple(lines)


def model_error_trigger(
    read_steps: Callable[[], Sequence[Step]],
    *,
    budget: BudgetRule,
    floor: SkillRule,
    window_weeks: int,
    title: str,
    body: str,
    page: Callable[[str, str], None] | None = None,
    may_start: Callable[[float | None], bool] | None = None,
    acted: Iterable[str] = (),
    resume: Callable[[], Work | None] | None = None,
    report: Callable[[str], None] | None = None,
) -> Callable[[], Work | None]:
    """The model-error monitor, in the shape ``serve()``'s ``trigger`` expects.

    Each tick reads the scored error series (*read_steps*) and judges it with
    :func:`sis.model_error.replay`, so the streak is the series', not this
    process's, and acts on each firing that still stands
    (:func:`sis.model_error.standing`). A firing is acted on once: the window
    that fired is remembered (:func:`firing_key`), and the same evidence read
    again starts nothing. *acted* seeds that memory with the firings earlier
    processes acted on (:meth:`RetrainBrake.acted`); without it, a restarted
    process acts once more on a firing that still stands. An error-budget
    firing pages through *page* before the cycle starts.

    *may_start* is asked, with the firing window's MAE, before any cycle
    starts (the futility stop, :class:`RetrainBrake`). When it refuses, the
    firing is spent and neither a cycle nor the error-budget page follows:
    the stop has paged already.

    *resume* is asked first, each tick: a retrain an earlier cycle left open
    (:meth:`RetrainBrake.resume`) goes on before any new firing is read, with
    no page and no futility check, since it is the same retrain (OMNI-256).

    *report* gets what each tick read (:func:`model_error_reading`), one
    line per trigger, whenever it differs from the last reading reported:
    the run log shows why a quiet run started nothing without repeating
    itself every tick (OMNI-286).
    """
    from sis import model_error

    done: set[str] = set(acted)
    reported: list[tuple[str, ...]] = [()]

    def _trigger() -> Work | None:
        if resume is not None and (again := resume()) is not None:
            return again
        steps = read_steps()
        replayed = model_error.replay(steps, budget, floor, window_weeks=window_weeks)
        if report is not None:
            reading = model_error_reading(
                replayed, budget=budget, floor=floor, window_weeks=window_weeks,
                weeks=len(steps), through=max((s.week for s in steps), default=None),
                acted=done)
            if reading != reported[0]:
                reported[0] = reading
                for line in reading:
                    report(line)
        fired = [d for d in model_error.standing(replayed) if firing_key(d) not in done]
        work = model_error_work(fired, title=title, body=body)
        if work is None:
            return None
        done.update(firing_key(d) for d in fired)
        if may_start is not None and not may_start(evidence_mae(work.evidence)):
            return None
        if page is not None and (alert := model_error_page(fired)) is not None:
            page(*alert)
        return work

    return _trigger


def sensor_trigger(
    inner: Callable[[], Work | None], waiting: Callable[[frozenset[str]], Turn | None],
    *, title: str, body: str,
) -> Callable[[], Work | None]:
    """*inner*, and a cycle for a sensor column that waits for one (OMNI-367).

    A column is staged because the model has weeks it cannot explain, which may
    never breach an error budget: without this it would wait for a breach that
    does not come. *inner* is asked first. *waiting* is what the next cycle
    would do about the column, less the keys given to it: one process starts
    one cycle to judge a staged column and one to bring its held model.
    """
    from sis.staged_cycle import JUDGE

    done: set[str] = set()

    def _trigger() -> Work | None:
        if (work := inner()) is not None:
            return work
        turn = waiting(frozenset(done))
        if turn is None:
            return None
        done.add(turn.key)
        if turn.refused:
            print(f"[loop] staged column {turn.column} is not judged: {turn.refused}", flush=True)
            return None
        why = (f"the staged sensor column {turn.column} has no verdict yet"
               if turn.kind == JUDGE else
               f"{turn.column} is in the contract now, and the model that passed on it waits")
        print(f"[loop] a cycle starts: {why}", flush=True)
        return Work(title, f"{body}\n\nWhy this cycle runs (sensor column):\n- {why}")

    return _trigger


def carried_work(record: EpisodicEvent, *, title: str, body: str) -> Work:
    """The retrain an earlier run left open, as the :class:`Work` that carries it on. Pure.

    From its :data:`sis.futility.RETRAIN_OPEN` record (OMNI-287): its trigger,
    the window MAE that started it and the firings it acted on, as
    :func:`evidence_mae` and :func:`work_firings` read them back. *continued*,
    so it is the same retrain: no new record, page or futility check.
    """
    mae = record.trigger_mae
    evidence: dict[str, Any] = {}
    for key in (record.trigger_firings or "").split(","):
        name, _, through = key.partition("@")
        if name:
            evidence[name] = {"mae": mae, "through": None if through in ("", "None") else through}
    shown = "unknown" if mae is None else format(mae, ".4g")
    why = (f"- carried over: an earlier run left this retrain open "
           f"({record.reject_reason or 'unfinished'}); the window MAE that started it was "
           f"{shown}")
    return Work(title, f"{body}\n\nWhy this cycle runs (model-error trigger):\n{why}",
                trigger=record.trigger or "model_error", evidence=evidence, continued=True)


def evidence_mae(evidence: Mapping[str, Any]) -> float | None:
    """The window MAE behind a model-error cycle, from its ``Work.evidence``. Pure.

    The error budget's window when it fired, else the skill window's; None for
    a cycle no model-error trigger started.
    """
    for name in ("error_budget", "skill_decay"):
        window = evidence.get(name)
        mae = window.get("mae") if isinstance(window, Mapping) else None
        if isinstance(mae, int | float) and not isinstance(mae, bool):
            return float(mae)
    return None


def futility_basis(contract: FeatureContract) -> str:
    """The inputs *contract* has, as the futility stop counts retrains by.

    Its training split's series and span: a new input series (an event signal,
    another price) or a rotated split is a new basis, and retrains on it count
    from zero without a human reset (OMNI-228). A contract with no training
    split has the empty basis.

    While the held-out fixture holds an adopted sensor column (OMNI-325), its
    digest is part of it too: a private column never shows in the training
    split, and it is a new input all the same. One that lost and was taken out
    again leaves the basis as it was, so an earlier stop still stands.
    """
    split = contract.training
    basis = "training=none" if split is None else (
        f"training={split.first}..{split.as_of.date().isoformat()};"
        f"series={','.join(split.series())}")
    if (column := holdout.added_columns(contract.backtests)) is not None:
        basis += f";fixture={column[:12]}"
    return basis


# A retrain cycle that ended in one of these is not over: a review sent its
# head back, a gate rejected the attempt, or a step was committed. The next
# tick carries it on (OMNI-256) rather than letting a batch run stop as idle.
# "inconclusive" too (OMNI-216): the interval could not confirm this proposal,
# which says as little about the retrain as a rejected one.
RETRAIN_CONTINUES = frozenset({"feature_step", "rolled_back", "review_requested",
                               "inconclusive"})


@dataclass(frozen=True)
class RetrainBrake:
    """The futility stop (:mod:`sis.futility`) around the model-error trigger (OMNI-231).

    :meth:`may_start` is the trigger's *may_start*; :meth:`started` is
    :func:`serve`'s *after_cycle*, and records each model-error retrain that
    got a proposal with the window MAE that started it and the firings it
    acted on; :meth:`acted` reads those back as the trigger's *acted*.
    :meth:`resume` is the trigger's *resume*: the retrain a cycle left open,
    carried on as the same retrain, not a new one (OMNI-256). An open retrain
    is also recorded (:data:`sis.futility.RETRAIN_OPEN`), so a run that ends
    before it is finished hands it to the next box's loop, whose first
    :meth:`resume` carries it on with *title* and *body* (OMNI-287).
    """

    guard: Guard
    contract: str
    basis: str
    target: str | None = None
    # The live predictor's version, the one the window's MAE was measured on
    # (OMNI-299): a retrain is recorded with it, so one that changed no
    # predictor is not credited with the market's moves.
    version: Callable[[], str | None] | None = None
    title: str = ""
    body: str = ""
    _open: dict[str, Work] = field(default_factory=dict, compare=False, repr=False)
    _from: dict[str, str | None] = field(default_factory=dict, compare=False, repr=False)
    # Whether this process has read the records for a retrain an earlier run
    # left open: once, before its own first retrain cycle, and never after.
    _read: set[str] = field(default_factory=set, compare=False, repr=False)

    def may_start(self, mae: float | None) -> bool:
        # Read before the retrain runs: a cycle the loop may merge itself
        # (OMNI-132) would otherwise be recorded as starting from its own result.
        self._from["version"] = current = self.version() if self.version else None
        verdict = self.guard.may_start(self.contract, basis=self.basis, current_mae=mae,
                                       target=self.target, current_predictor=current)
        if verdict.stop:
            print(f"[loop] retrain not started: {verdict.reason}", flush=True)
        return not verdict.stop

    def started(self, work: Work, result: Mapping[str, Any]) -> None:
        self._open.pop("work", None)
        if not work.retrain:
            return
        self._read.add("history")       # this process's own retrains say the rest
        status = str(result.get("status"))
        if result.get("staged"):
            # The cycle tried a staged sensor column (OMNI-367): the merged model
            # was not retrained, so nothing counts and the retrain is still due.
            # Unless a model passed: it answers the breach once its column is in.
            if status != STAGED_PASS:
                self._open["work"] = work
            return
        proposed = bool(result.get("proposed"))
        # Only a retrain that got a proposal counts: a refused cycle (budget,
        # holdout, pause) or a proposer error retrained nothing (OMNI-237,
        # OMNI-254). A later cycle of the same retrain is not another one.
        if not work.continued and proposed:
            # Under the cycle's own id: a plan's spec id is shared by every
            # cycle of the plan, and the second retrain would be read as a
            # copy of the first (OMNI-255).
            self.guard.started(self.contract,
                               cycle_id=str(result.get("cycle_id")
                                            or EpisodicEvent.new_cycle_id()),
                               trigger=work.trigger, basis=self.basis,
                               mae=evidence_mae(work.evidence), firings=work_firings(work),
                               predictor=self._from.pop("version", None))
        if status in RETRAIN_CONTINUES:
            self._open["work"] = replace(work, continued=True)
            # Recorded too, after its start: a run that ends before the next
            # tick leaves it to the next box (OMNI-287).
            self.guard.opened(self.contract, basis=self.basis, status=status,
                              trigger=work.trigger, mae=evidence_mae(work.evidence),
                              firings=work_firings(work))
        elif not work.continued and not proposed and status == "error":
            # The firing was already added to the trigger's in-memory `done`
            # set and no RETRAIN_OPEN record exists yet; re-queue the unspent
            # first cycle so a transient proposer error does not exit "no
            # further work" before the breaker stops it (OMNI-380).
            self._open["work"] = work
        elif work.continued and proposed:
            # Finished. A continued cycle that proposed nothing (a refusal, a
            # proposer error) leaves its record open for the next box.
            self.guard.closed(self.contract, basis=self.basis, status=status)

    def resume(self) -> Work | None:
        """The retrain the last cycle left open, once; None when there is none.

        On this process's first call, before any retrain cycle of its own, the
        one an earlier run left open (OMNI-287): a new box carries it on.
        """
        if (work := self._open.pop("work", None)) is not None:
            return work
        if "history" in self._read:
            return None
        self._read.add("history")
        record = self.guard.open_retrain(self.contract, basis=self.basis)
        if record is None:
            return None
        carried = carried_work(record, title=self.title, body=self.body)
        print(f"[loop] carrying on the retrain an earlier run left open at {record.ts} "
              f"({record.reject_reason or 'unfinished'}); no new firing, page or count",
              flush=True)
        return carried

    def acted(self) -> frozenset[str]:
        """The firings a recorded retrain on this basis acted on, this box's or earlier."""
        return self.guard.acted(self.contract, basis=self.basis)


def model_error_rules(settings: Any, actor: ModelledActor | None = None
                      ) -> tuple[BudgetRule, SkillRule, int]:
    """The two rules and the window size the ``model_error`` config section names.

    ``breach_weeks`` (how long) becomes the number of windows in a row that
    cover it; ``mae_budget`` (acceptable error) and ``skill_floor`` are the
    thresholds. *actor*'s own replace them, one by one, where it declares any
    (:mod:`sis.modelled_actors`, D9). Raises ``ValueError`` for a setting the
    rules refuse.
    """
    from sis.model_error import BudgetRule, SkillRule, windows_for

    window = int(settings.window_weeks)
    minimum = int(settings.min_weeks)
    if minimum > window:
        raise ValueError(f"model_error.min_weeks ({minimum}) is more than "
                         f"model_error.window_weeks ({window}): no window could breach")

    def own(name: str) -> Any:
        declared = getattr(actor, name) if actor is not None else None
        return getattr(settings, name) if declared is None else declared

    windows = windows_for(int(own("breach_weeks")), window)
    return (BudgetRule(mae_budget=float(own("mae_budget")), min_scored=minimum,
                       windows=windows),
            SkillRule(skill_floor=float(own("skill_floor")), min_paired=minimum,
                      windows=windows),
            window)


def scored_steps(store: Any, predictor: Any) -> Callable[[], Sequence[Step]]:
    """Reads the live predictor's scored series from the episodic *store*, each tick.

    *predictor* returns an :class:`~sis.error_series.Predictor`; the series is
    the target of the modelled actor its contract belongs to. Its version is
    taken from its source on every read, so once a better predictor is
    merged, its own (fresh) series is judged, not the one that started the cycle.
    """
    from sis import error_series, modelled_actors

    def _read() -> Sequence[Step]:
        live = predictor()
        return error_series.as_steps(store.scored(), predictor=live.version,
                                     target=modelled_actors.of_contract(live.contract).target)

    return _read


def canary_in_flight(deployment: Mapping[str, Any]) -> str | None:
    """The version occupying the green slot, if any. Pure.

    One canary at a time: a cycle's own canary traffic feeds the very
    ``live_metrics`` window :func:`breach_trigger` reads, and collecting a window
    is minutes-scale, so a second cycle started meanwhile would both corrupt the
    first one's measurement and (because cycles baseline from the *merged*
    target) re-propose the change still sitting unmerged in the first one's PR.
    """
    slots = deployment.get("slots", {})
    green = slots.get("green")
    return str(green) if green else None


def holding_deployments(deployments: Mapping[str, Mapping[str, Any]], running: str, *,
                        per_contract: bool) -> list[Mapping[str, Any]]:
    """The slots whose canary holds a run of *running*, longest held first. Pure.

    *deployments* is ``SelfModel.deployments()``, one slot per contract
    (OMNI-357). With ``loop.hold_per_contract`` on, only this contract's own
    and any whose contract is unknown (:func:`sis.feature.holds`); off, every
    occupied one (OMNI-282).
    """
    from sis.feature import holds

    return [d for name, d in deployments.items()
            if canary_in_flight(d) is not None
            and holds(d.get("pending_contract") or name or None, running,
                      per_contract=per_contract)]


def holding_canary(deployments: Mapping[str, Mapping[str, Any]], running: str, *,
                   per_contract: bool) -> str | None:
    """The green version that holds a run of *running*, if any. Pure.

    The first of :func:`holding_deployments`.
    """
    held = holding_deployments(deployments, running, per_contract=per_contract)
    return canary_in_flight(held[0]) if held else None


def pending_merge(deployment: Mapping[str, Any]) -> str | None:
    """The PR whose merge would release the current canary, if any. Pure.

    Sibling of :func:`canary_in_flight`, and separate from it because the two
    answer different questions: green can be occupied by a canary that has no
    PR to wait on (a manual ``deploy_canary``), and a recorded PR is only
    actionable while green is actually held.
    """
    pending = deployment.get("pending_pr")
    return str(pending) if pending else None


def sync_artifacts(sync: ArtifactSync | None, workspace: Any, *, final: bool) -> None:
    """Send the run's dataset to the artifacts bucket, if one is configured (OMNI-140).

    Says something only when it matters: a failure always (on stderr, and as a
    ``artifacts.sync_failed`` event), a success only for the last sync of the
    run, so a supervised console is not one line longer per cycle. Never raises.
    """
    if sync is None:
        return
    result = sync.sync()
    if result.error is not None:
        print(f"[sis] WARNING: artifacts not synced to {sync.destination}: {result.error}",
              file=sys.stderr, flush=True)
        try:
            workspace.emit.remote("artifacts.sync_failed", destination=sync.destination,
                                  error=result.error)
        except Exception:  # noqa: BLE001 - the warning above already told the operator
            pass
    elif final:
        print(f"[sis] artifacts synced to {sync.destination} "
              f"({', '.join(result.uploaded) or 'nothing to sync'})", flush=True)


@dataclass(frozen=True)
class ActorIntake:
    """One modelled actor's part of a loop that works for several (OMNI-358)."""

    contract: str
    trigger: Callable[[], Work | None]
    after_cycle: Callable[[Work, Mapping[str, Any]], None] | None = None
    share: float = 1.0      # its budget share, relative to the others'


@dataclass(frozen=True)
class ActorTurn:
    """The cycle that runs next: whose, on what, and the most it may spend."""

    actor: ActorIntake
    work: Work
    allowance_usd: float


class ActorTurns:
    """Whose cycle runs next in a loop for several modelled actors (OMNI-358).

    Holds what one run knows about each actor: the work its trigger gave it, its
    cycles, what it spent and why its turn ended. Who goes next and what it may
    spend is :func:`sis.budget_share.grant`. No Ray and no I/O beyond the triggers.

    A trigger is asked only while its actor holds no work: a firing is handed
    out once, so work that must wait for a sibling is kept here.
    """

    def __init__(self, actors: Sequence[ActorIntake], *, pool_usd: float,
                 converged_after: int) -> None:
        self.actors = {a.contract: a for a in actors}
        if len(self.actors) != len(actors):
            raise ValueError("a loop has one intake per contract")
        self.shares = {a.contract: a.share for a in actors}
        self.portions = budget_share.portions(self.shares)
        self.pool_usd = max(0.0, pool_usd)
        self.after = converged_after
        self.spent = dict.fromkeys(self.actors, 0.0)
        self.ended: dict[str, str] = {}     # why an actor's turn is over
        # Those with work that :meth:`next` last found no money for.
        self.out_of_share: tuple[str, ...] = ()
        self._waiting: dict[str, Work] = {}
        self._statuses: dict[str, list[str]] = {name: [] for name in self.actors}

    def open(self) -> list[str]:
        """The actors whose turn is not over, in the order they were declared."""
        return [name for name in self.actors if name not in self.ended]

    def next(self, needs: Mapping[str, float], *, left_usd: float) -> ActorTurn | None:
        """The next cycle among the actors in *needs*, or None.

        *needs* names the actors that may start a cycle now, each with the least
        its cycle needs. None when none has work, or when what is left of every
        share is too little (:attr:`out_of_share` names them then).
        """
        for name in needs:
            if name not in self._waiting and (
                    work := self.actors[name].trigger()) is not None:
                self._waiting[name] = work
        asking = [budget_share.Asking(name, self._waiting[name].trigger,
                                      len(self._statuses[name]), least)
                  for name, least in needs.items() if name in self._waiting]
        granted = budget_share.grant(asking, shares=self.shares, spent=self.spent,
                                     pool_usd=self.pool_usd, left_usd=left_usd)
        self.out_of_share = tuple(a.name for a in asking) if granted is None else ()
        if granted is None:
            return None
        return ActorTurn(self.actors[granted.name], self._waiting.pop(granted.name),
                         granted.allowance_usd)

    def took(self, turn: ActorTurn, result: Mapping[str, Any], spent_usd: float) -> str | None:
        """Take in a finished cycle; why its actor's turn is over now, else None."""
        name = turn.actor.contract
        self.spent[name] += max(0.0, spent_usd)
        self._statuses[name].append(str(result.get("status")))
        note = holdout_stop_note(result) or budget_stop_note(result)
        if note is None and converged(self._statuses[name], self.after):
            note = (f"{name} has converged ({max(1, self.after)} cycle(s) in a row found "
                    "nothing to improve)")
        if note is not None:
            self.ended[name] = note
        return note

    def lines(self) -> list[str]:
        """One line per actor for the end of the run."""
        def why(name: str) -> str:
            return self.ended.get(name) or (
                "work waiting" if name in self._waiting else "no further work")

        return [f"[loop] {name}: {len(self._statuses[name])} cycle(s), spent "
                f"${self.spent[name]:.4f}, share ${self.portions[name] * self.pool_usd:.2f}; "
                f"{why(name)}" for name in self.actors]


def _left(econ: Mapping[str, float]) -> float:
    """What the spend cap has left, from ``CEO.economics()``. Pure."""
    return float(econ["budget_usd"]) - float(econ["spent_usd"])


def _install_signal_handlers(stop: threading.Event) -> None:
    def _handler(signum: int, frame: Any) -> None:
        stop.set()

    # SIGHUP is a terminal that went away: closing a tmux pane, or an SSM
    # session that ends with no tmux under it (OMNI-139). Left at its default it
    # kills the process on the spot, with no final sync and no stop summary; as
    # a graceful stop the cycle in flight finishes and the dataset is uploaded.
    sigs = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    for sig in sigs:
        try:
            signal.signal(sig, _handler)
        except ValueError:
            pass  # not in the main thread (e.g. under pytest) — skip


def serve(
    handles: dict[str, Any],
    trigger: Callable[[], Work | None] | None = None,
    *,
    interval_s: float = 30.0,
    estimate_usd: float | None = None,
    max_cycles: int | None = None,
    stop_event: threading.Event | None = None,
    one_canary_in_flight: bool = True,
    watch_merges: bool = True,
    canary_backend: str | None = None,
    contract_name: str | None = None,
    converged_after: int | None = None,
    artifacts: Callable[[], ArtifactSync | None] | None = None,
    artifact_sync_every: int | None = None,
    after_cycle: Callable[[Work, Mapping[str, Any]], None] | None = None,
    stop_when_idle: bool | None = None,
    actors: Sequence[ActorIntake] = (),
) -> list[dict[str, Any]]:
    """Run the loop against a live actor org, with graceful SIGINT/SIGTERM stop.

    The run's episodic log, audit and console log (``runtime/loop.log``, when
    the runbook tees one) go to ``adapters.artifacts_bucket`` every
    ``artifact_sync_every`` (default ``loop.artifact_sync_every``) cycles and
    when the loop stops for any reason, a crash included (OMNI-140, OMNI-139). *artifacts*
    builds the sync (default: from the configuration); one that returns None
    syncs nothing. A failed sync warns and never stops the loop.

    ``converged_after`` (default: ``loop.converged_after``) cycles in a row that
    found nothing to improve stop the loop: the target has converged (OMNI-138;
    an inconclusive one is not counted, see :func:`converged`). A WARNING page,
    not a breaker trip — nothing is broken, and there is nothing to reset.

    ``canary_backend`` is threaded to every cycle's ``DevOps.canary()`` call
    (OMNI-14) — ``"serve"`` for a real Ray Serve deployment judged against
    live traffic, anything else for the legacy in-memory/real recording. Most
    relevant here of anywhere: a continuously-running server is exactly where
    a real served canary matters, unlike a single demo cycle.

    ``one_canary_in_flight`` (default on) holds the next cycle while a canary
    still occupies a green slot this run waits on — see :func:`holding_deployments`.

    ``watch_merges`` (default on) is what *releases* that hold. On every tick
    where a canary is held, the loop re-reads the pending PR and, if a human
    has merged it, promotes the candidate and frees green (see
    ``DevOps.observe_merge``). Without it the loop stops permanently at the
    first successful cycle, which is why ``Cloud.promote()`` had no caller at
    all before OMNI-15.

    The loop still never merges and never decides to promote — it only notices
    that a human did. Pass ``watch_merges=False`` to hold until an operator
    calls ``retire_canary``/``observe_merge`` by hand.

    ``after_cycle`` is told each cycle that ran and its result, before the
    next poll: the model-error trigger's futility record (:class:`RetrainBrake`).

    ``stop_when_idle`` (default ``loop.stop_when_idle``): see :func:`run_loop`.

    ``actors`` instead of *trigger*, *after_cycle* and *contract_name* runs one
    loop for several modelled actors (OMNI-358, :class:`ActorTurns`): every
    actor's trigger is asked, one cycle runs at a time, and convergence, a
    spent holdout budget and a refused cycle end that actor's turn, not the
    loop. The spend cap, the breaker and ``max_cycles`` cover them together.
    The loop ends once every turn is over, or with ``stop_when_idle`` at the
    first tick on which no actor has work.
    """
    if bool(actors) == (trigger is not None):
        raise ValueError("serve needs a trigger, or the actors to work for")
    import ray

    from sis import config, episodic, org

    estimate = estimate_usd if estimate_usd is not None else org.DEFAULT_ESTIMATE_USD
    after = (converged_after if converged_after is not None
             else int(config.config().loop.converged_after))
    sync_every = (artifact_sync_every if artifact_sync_every is not None
                  else int(config.config().loop.artifact_sync_every))
    idle_stops = (stop_when_idle if stop_when_idle is not None
                  else bool(config.config().loop.stop_when_idle))
    sync = (artifacts or artifact_sync.from_config)()
    if sync is not None:
        # Named before the first cycle, so a hand sync after a killed loop can
        # aim at this run's folder rather than start another (OMNI-143).
        print(f"[sis] artifacts go to {sync.destination} every {sync_every} cycle(s) and "
              "when the loop stops", flush=True)
    ceo = handles["CEO"]
    self_model = handles["SelfModel"]
    workspace = handles["Workspace"]
    devops = handles["DevOps"]
    stop = stop_event or threading.Event()
    _install_signal_handlers(stop)
    # The last open-PR line printed, so a hold says so once rather than every tick.
    last_line: dict[str | None, str | None] = {}
    # develop as a running platform (OMNI-133): blue is develop's head before
    # any merge this run observes; each observed merge is judged as green.
    develop, develop_line = org.start_develop_platform(handles)
    if develop_line:
        print(develop_line, flush=True)

    def hold(named: str | None, paused: bool) -> str | None:
        """What holds a run of *named* (None: the configured contract), if anything."""
        active = named or org.running_contract()
        held_by: str | None = None
        for deployment in holding_deployments(
                ray.get(self_model.deployments.remote()), active,
                per_contract=bool(config.get("loop.hold_per_contract"))):
            # Check for a human merge *before* deciding to hold, so the tick
            # that observes the merge is also the tick that may start the next
            # cycle — rather than idling one whole interval after the release.
            pending = pending_merge(deployment) if watch_merges else None
            seen = ray.get(devops.observe_merge.remote(pending)) if pending else {}
            if not (seen.get("promoted") or seen.get("released") or seen.get("merged")):
                held_by = held_by or canary_in_flight(deployment)
                continue
            # A merge promotes; a close without merging releases (OMNI-57);
            # an already-live merge releases a stale hold without duplicating
            # the episodic decision (OMNI-372). Either way the PR is no longer
            # remembered for the next start (OMNI-126). Printed and logged,
            # so a run's loop.log and episodic log say what happened (OMNI-185).
            print(f"[sis] PR {pending} was merged: promoted; cycles build on it"
                  if seen.get("promoted") else
                  f"[sis] PR {pending} was {seen.get('reason')}: hold released",
                  flush=True)
            store = episodic.get_episodic_store()
            # The agent's own merge, seen late, is still the agent's (OMNI-280).
            org.record_decision(store, seen,
                                merged_by=org.pending_merged_by(store, str(pending)))
            org.forget_pending_pr(store, str(pending))
            if develop is not None and (
                    judged := org.apply_develop_judgment(handles, store, develop, seen)):
                print(judged, flush=True)
        if held_by:
            ray.get(workspace.emit.remote("loop.held_for_canary", version=held_by))
        elif not paused:
            # Nothing held in this process's memory; the VCS may still know
            # of a PR awaiting a human (OMNI-136) — opened on a box since
            # rebuilt, or left open without a hold. Checked before any new
            # cycle: an adopted PR holds green, and the branch above takes
            # over from the next tick.
            holds, line = org.hold_for_open_prs(handles, episodic.get_episodic_store(), named)
            if line and line != last_line.get(named):
                print(line, flush=True)
            last_line[named] = line
            if holds:
                held_by = "an open PR"
                ray.get(workspace.emit.remote("loop.held_for_open_pr", detail=line))
        return held_by

    def poll() -> Tick:
        assert trigger is not None
        econ = ray.get(ceo.economics.remote())  # read-only; no telemetry side effects
        # What the cycle will reserve, the workbench's included (OMNI-240).
        budget_ok = econ["spent_usd"] + org.planned_estimate_usd(
            handles, contract_name, estimate,
            econ["budget_usd"] - econ["spent_usd"]) <= econ["budget_usd"]
        breaker_open = bool(ray.get(ceo.breaker_open.remote()))
        paused = ray.get(ceo.pause_reason.remote()) is not None
        held_by = (hold(contract_name, paused)
                   if one_canary_in_flight and not breaker_open else None)
        # Don't pull new work while frozen or while a canary is still being
        # evaluated — decide() will SKIP/STOP on a None work item.
        # Nor over budget: decide() stops anyway, and a trigger asked now
        # could page that a cycle starts and spend a firing on none (OMNI-257).
        work = None if (breaker_open or held_by or paused or not budget_ok) else trigger()
        return Tick(breaker_open=breaker_open, budget_ok=budget_ok, work=work,
                    paused=paused)

    turns = (ActorTurns(actors, converged_after=after, pool_usd=_left(ray.get(
        ceo.economics.remote()))) if actors else None)
    granted: list[ActorTurn] = []

    def poll_actors() -> Tick:
        """:func:`poll` for several actors: the first that may run gets the tick."""
        assert turns is not None
        left = _left(ray.get(ceo.economics.remote()))
        breaker_open = bool(ray.get(ceo.breaker_open.remote()))
        paused = ray.get(ceo.pause_reason.remote()) is not None
        # The least each actor's next cycle needs; one the cap cannot cover is
        # not asked for work, which could page and spend a firing on no cycle.
        needs = {name: org.planned_estimate_usd(handles, name, estimate, left, least=True)
                 for name in turns.open()}
        needs = {name: usd for name, usd in needs.items() if usd <= left}
        tick = Tick(breaker_open=breaker_open, budget_ok=bool(needs), work=None, paused=paused)
        if breaker_open or not needs:
            return tick
        if one_canary_in_flight:
            if config.get("loop.hold_per_contract"):
                needs = {name: usd for name, usd in needs.items() if not hold(name, paused)}
            elif hold(next(iter(needs)), paused):     # any open PR holds them all
                return tick
        if paused:
            return tick
        turn = turns.next(needs, left_usd=left)
        if turn is None:
            if turns.out_of_share:
                spent_note[0] = (f"what is left of the budget share of "
                                 f"{' and '.join(turns.out_of_share)} is too little for "
                                 "another cycle, though each has work")
                stop.set()      # nothing in this run gives any of them more
            return tick
        granted[:] = [turn]
        return replace(tick, work=turn.work)

    statuses: list[str] = []
    converged_note: list[str | None] = [None]
    spent_note: list[str | None] = [None]

    def run_cycle(work: Work) -> dict[str, Any]:
        turn = granted.pop() if granted else None
        before = _left(ray.get(ceo.economics.remote())) if turn is not None else 0.0
        result = org.run_cycle(
            handles, work.title, work.body,
            contract_name=turn.actor.contract if turn is not None else contract_name,
            estimate_usd=estimate, canary_backend=canary_backend, retrain=work.retrain,
            **({} if turn is None else {"allowance_usd": turn.allowance_usd}))
        print(org.cycle_summary(result), flush=True)  # OMNI-123: every cycle says why
        # Merged into develop by the agent (OMNI-132): judged on develop as a
        # human's merge is when the poll observes it (OMNI-133).
        merge = result.get("agent_merge") or {}
        if develop is not None and merge.get("promoted") and (
                judged := org.apply_develop_judgment(
                    handles, episodic.get_episodic_store(), develop, merge)):
            print(judged, flush=True)
        told = after_cycle if turn is None else turn.actor.after_cycle
        if told is not None:
            told(work, result)
        statuses.append(str(result.get("status")))
        if artifact_sync.due(len(statuses), sync_every):
            sync_artifacts(sync, workspace, final=False)
        if turn is not None and turns is not None:
            # What this cycle cost the cap, excluding unrelated pre-reserve disk
            # sync or orphaned-reservation settlement (OMNI-399).
            cycle_spend = result.get("cycle_spend_usd")
            spent = (float(cycle_spend)
                     if isinstance(cycle_spend, int | float)
                     else before - _left(ray.get(ceo.economics.remote())))
            over = turns.took(turn, result, spent)
            if over is not None:
                actor_over(turn.actor.contract, over, result)
            return result
        if (note := holdout_stop_note(result) or budget_stop_note(result)) is not None:
            # Refused before any spend, and already paged by run_cycle: every
            # later cycle would be refused too (OMNI-207, OMNI-240).
            spent_note[0] = note
            stop.set()
        elif converged(statuses, after):
            target = result.get("contract") or "the target"
            converged_note[0] = (f"{target} has converged ({max(1, after)} cycle(s) in a "
                                 "row found nothing to improve)")
            stop.set()   # this run is done; the loop ends before the next poll
        return result

    def actor_over(name: str, note: str, result: Mapping[str, Any]) -> None:
        """An actor's turn is over; so is the loop when it was the last one."""
        assert turns is not None
        print(f"[loop] {name}'s turn is over: {note}", flush=True)
        if converged([str(result.get("status"))], 1):
            # The other two stops were paged by the cycle that met them.
            from sis.ports import Severity

            org.page(workspace, episodic.get_episodic_store(), Severity.WARNING,
                     f"modelled actor done: {note}",
                     f"{note}. Nothing to reset. The loop goes on with: "
                     f"{', '.join(turns.open()) or 'nothing, it stops'}.")
        if not turns.open():
            spent_note[0] = "every modelled actor's turn is over"
            stop.set()

    stopped_by: list[Tick] = []

    def on_stop(tick: Tick, cycles_run: int) -> None:
        stopped_by.append(tick)
        if (alert := stop_alert(tick, cycles_run)) is not None:
            from sis.ports import Severity

            org.page(workspace, episodic.get_episodic_store(), Severity.CRITICAL, *alert)

    try:
        results = run_loop(poll if turns is None else poll_actors, run_cycle,
                           interval_s=interval_s, max_cycles=max_cycles, stop_event=stop,
                           on_stop=on_stop, stop_when_idle=idle_stops)
        econ = ray.get(ceo.economics.remote())
        if converged_note[0] is not None:
            # A human decides what to optimise next; the loop is not broken, so
            # WARNING rather than the CRITICAL a breaker trip pages (OMNI-138).
            from sis.ports import Severity

            org.page(workspace, episodic.get_episodic_store(), Severity.WARNING,
                     f"loop stopped: {converged_note[0]}",
                     f"{converged_note[0]}. Spent ${float(econ['spent_usd']):.4f} of "
                     f"${float(econ['budget_usd']):.2f}. Nothing to reset: choose another "
                     "contract (--contract) or add a target, then start the loop again.")
        for line in turns.lines() if turns is not None else ():
            print(line, flush=True)
        print(stop_summary(
            stopped_by[0] if stopped_by else None, len(results),
            max_cycles=max_cycles, interrupted=stop.is_set(),
            trip_reason=ray.get(ceo.state_snapshot.remote()).get("trip_reason"),
            spent_usd=float(econ["spent_usd"]), budget_usd=float(econ["budget_usd"]),
            converged_note=converged_note[0] or spent_note[0],
        ), flush=True)
    except Exception as exc:
        # One line for the console log: Python prints the traceback itself only
        # when the process exits, after the sync below has uploaded the log.
        print(f"[loop] crashed: {type(exc).__name__}: {' '.join(str(exc).split())[:200]}",
              file=sys.stderr, flush=True)
        raise
    finally:
        # Every way out, an exception included: the log is the point of the run.
        # After the stop summary, so the console log the runbook tees to
        # runtime/loop.log (OMNI-139) is uploaded with its last line in it.
        sync_artifacts(sync, workspace, final=True)
        if develop is not None:
            develop.close()
    return results
