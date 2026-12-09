"""sis.model_error — when a predictor is wrong enough to act on (OMNI-196, Phase B).

D9 asks two questions of a predictor's error series, and keeps them apart:

- **Error budget** (absolute): is the twin fit for its purpose right now? The
  mean absolute error over a window of scored weeks is above the actor's
  budget. A harder world counts: the budget can fire while the skill holds.
  Its consequence (OMNI-197) is a page *and* an improvement cycle.
- **Skill decay**: is there headroom a code change could recover? The skill
  against climatology (``1 - MAE(model) / MAE(climatology)``, as
  :func:`sis.prediction_error.skill` computes it) is below the actor's floor.
  It can fire while the absolute error still looks fine. Its consequence is a
  cycle, paid for through the CEO's budget gate.

They are separate triggers with separate rules, so one cannot stand in for the
other, and each :class:`Decision` names which one it is and why.

**Sustained, never a spike**: a trigger fires only after ``windows`` windows
in a row are in breach, and those windows share no week. Weekly windows
overlap, so one outlier week sits in the next *N* of them; counting each tick
would let that one week, or one unchanged window ticked again, look sustained.
A streak therefore counts a window only when its oldest week is after the
newest week of the last window it counted (``counted_through``); an
overlapping window in breach leaves the streak where it is. A healthy window
resets the streak but not ``counted_through``, so the weeks that fired once
never start a second streak. Firing resets the streak, so a long breach
starts one cycle per ``windows`` fresh windows. **Too few samples is never a breach**:
a window with fewer scored weeks than the rule's minimum is healthy, the safe
direction, as an empty ``live_metrics`` window is for the SLO trigger. Skipped
weeks (nothing to compare with, a next week already known) never count: they
carry no error. **A failed week is not a skipped one** (OMNI-265): a window in
which the predictor failed (raised, timed out, answered no number) on at least
half the weeks it was asked, and at least the minimum in all, is over the
error budget, so a twin that starts crashing cannot hide behind its last
healthy weeks.

Thresholds are per actor (D9), so every one is an argument; nothing here has a
default threshold. Pure: no Ray, no clock, no I/O. Reading the series and
acting on a decision is :func:`sis.loop.model_error_trigger`'s.
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from sis.prediction_error import Step, failed, skill


class Trigger(StrEnum):
    ERROR_BUDGET = "error_budget"
    SKILL_DECAY = "skill_decay"


@dataclass(frozen=True)
class WindowStats:
    """What a window of weeks says, over the weeks that were scored."""

    weeks: int                     # weeks in the window, skipped ones included
    scored: int                    # weeks with a model error
    mae: float | None              # the model's MAE over the scored weeks
    paired: int                    # weeks with both a model and a climatology error
    skill: float | None            # skill against climatology over the paired weeks
    failed: int = 0                # weeks the predictor failed to answer


def window_stats(steps: Sequence[Step]) -> WindowStats:
    """The statistics both triggers judge, from one window of steps. Pure."""
    errors = [abs(step.error) for step in steps if step.error is not None]
    pairs = [(abs(step.error), abs(step.climatology_error)) for step in steps
             if step.error is not None and step.climatology_error is not None]
    model_paired = sum(m for m, _ in pairs) / len(pairs) if pairs else None
    climatology_paired = sum(c for _, c in pairs) / len(pairs) if pairs else None
    return WindowStats(weeks=len(steps), scored=len(errors),
                       mae=sum(errors) / len(errors) if errors else None,
                       paired=len(pairs), skill=skill(model_paired, climatology_paired),
                       failed=sum(1 for step in steps if failed(step)))


def latest_window(steps: Sequence[Step], weeks: int) -> tuple[Step, ...]:
    """The last *weeks* steps by week, skipped ones included. Pure.

    A window is a span of the calendar, not a count of scored weeks: a run of
    skipped weeks shrinks what it holds, and :func:`window_stats`'s minimums
    then keep it from judging on too little.
    """
    if weeks < 1:
        raise ValueError(f"a window needs at least one week, got {weeks}")
    return tuple(sorted(steps, key=lambda step: step.week)[-weeks:])


@dataclass(frozen=True)
class BudgetRule:
    """An actor's absolute error budget, in the series' unit."""

    mae_budget: float              # a window's MAE above this is a breach
    min_scored: int                # fewer scored weeks than this is never a breach
    windows: int                   # breaching windows in a row, sharing no week, to fire

    def __post_init__(self) -> None:
        _check(self.min_scored, self.windows)
        if not self.mae_budget > 0:
            raise ValueError(f"an error budget must be above 0, got {self.mae_budget}")


@dataclass(frozen=True)
class SkillRule:
    """An actor's floor on skill against climatology."""

    skill_floor: float             # a window's skill below this is a breach
    min_paired: int                # fewer paired weeks than this is never a breach
    windows: int                   # breaching windows in a row, sharing no week, to fire

    def __post_init__(self) -> None:
        _check(self.min_paired, self.windows)
        if not self.skill_floor < 1:
            raise ValueError(f"a skill floor must be below 1, got {self.skill_floor}")


def _check(minimum: int, windows: int) -> None:
    if minimum < 1:
        raise ValueError(f"the minimum number of weeks must be >= 1, got {minimum}")
    if windows < 1:
        raise ValueError(f"windows must be >= 1, got {windows}")


@dataclass(frozen=True)
class Decision:
    """One trigger's verdict on one tick.

    ``in_breach`` is this window alone; ``fire`` is the sustained verdict.
    ``consecutive`` is the streak to carry into the next tick: 0 after firing
    or after a healthy window. ``counted_through`` is the newest week of the
    last window the streak counted, to carry into the next tick with it.
    ``reason`` names the trigger and the numbers.
    """

    trigger: Trigger
    in_breach: bool
    fire: bool
    consecutive: int
    reason: str
    stats: WindowStats
    counted_through: datetime.datetime | None


def budget_in_breach(stats: WindowStats, rule: BudgetRule) -> tuple[bool, str]:
    """Is this one window over the actor's error budget, and why. Pure.

    A predictor that failed at least half the weeks it was asked, over at
    least the minimum, is over budget whatever its other weeks' errors.
    """
    asked = stats.scored + stats.failed
    if stats.failed and asked >= rule.min_scored and 2 * stats.failed >= asked:
        return True, (f"the predictor failed {stats.failed} of {asked} week(s) it was "
                      "asked, so it is not fit for purpose")
    if stats.scored < rule.min_scored or stats.mae is None:
        return False, (f"{stats.scored} scored week(s), fewer than the "
                       f"{rule.min_scored} the error budget needs")
    if stats.mae > rule.mae_budget:
        return True, (f"MAE {stats.mae:.4g} over {stats.scored} scored week(s) is above "
                      f"the budget {rule.mae_budget:.4g}")
    return False, (f"MAE {stats.mae:.4g} over {stats.scored} scored week(s) is within "
                   f"the budget {rule.mae_budget:.4g}")


def skill_in_breach(stats: WindowStats, rule: SkillRule) -> tuple[bool, str]:
    """Is this one window's skill below the actor's floor, and why. Pure.

    A window with no skill to claim (no paired week, or a perfect
    climatology) is never a breach: there is no headroom it can show.
    """
    if stats.paired < rule.min_paired:
        return False, (f"{stats.paired} week(s) scored against climatology, fewer than "
                       f"the {rule.min_paired} the skill floor needs")
    if stats.skill is None:
        return False, "no skill to judge: climatology was perfect over the window"
    if stats.skill < rule.skill_floor:
        return True, (f"skill {stats.skill:+.3f} over {stats.paired} week(s) is below "
                      f"the floor {rule.skill_floor:+.3f}")
    return False, (f"skill {stats.skill:+.3f} over {stats.paired} week(s) is at or above "
                   f"the floor {rule.skill_floor:+.3f}")


def _sustain(trigger: Trigger, steps: Sequence[Step], stats: WindowStats, in_breach: bool,
             why: str, consecutive: int, counted_through: datetime.datetime | None,
             windows: int) -> Decision:
    if consecutive < 0:
        raise ValueError(f"a streak cannot be negative, got {consecutive}")
    if not in_breach:
        return Decision(trigger, False, False, 0, why, stats, counted_through)
    if counted_through is not None and min(step.week for step in steps) <= counted_through:
        # Same evidence again: an outlier still in the window, or the window
        # not moved since the last tick. It neither adds to nor breaks the streak.
        return Decision(trigger, True, False, consecutive,
                        f"{why}, but it shares a week with the last window counted; "
                        f"still {consecutive} of {windows} window(s) in a row",
                        stats, counted_through)
    newest = max(step.week for step in steps)
    streak = consecutive + 1
    if streak >= windows:
        return Decision(trigger, True, True, 0,
                        f"{trigger.value}: {why}, {streak} window(s) in a row", stats, newest)
    return Decision(trigger, True, False, streak,
                    f"{why}, {streak} of {windows} window(s) in a row", stats, newest)


def error_budget(steps: Sequence[Step], rule: BudgetRule, *, consecutive: int,
                 counted_through: datetime.datetime | None) -> Decision:
    """The error-budget trigger on one window. Pure.

    *consecutive* is how many earlier windows the streak counted, and
    *counted_through* the newest week of the last one (``None`` before the
    first). The caller keeps both (OMNI-197's trigger) and passes back the
    returned ones.
    """
    stats = window_stats(steps)
    breach, why = budget_in_breach(stats, rule)
    return _sustain(Trigger.ERROR_BUDGET, steps, stats, breach, why, consecutive,
                    counted_through, rule.windows)


def skill_decay(steps: Sequence[Step], rule: SkillRule, *, consecutive: int,
                counted_through: datetime.datetime | None) -> Decision:
    """The skill-decay trigger on one window. Pure; see :func:`error_budget`."""
    stats = window_stats(steps)
    breach, why = skill_in_breach(stats, rule)
    return _sustain(Trigger.SKILL_DECAY, steps, stats, breach, why, consecutive,
                    counted_through, rule.windows)


def replay(steps: Sequence[Step], budget: BudgetRule, floor: SkillRule, *,
           window_weeks: int) -> list[tuple[Decision, Decision]]:
    """Both triggers' decisions on every window of the series, oldest first. Pure.

    Each window of *window_weeks* weeks is judged in turn with the streak
    carried from the one before (OMNI-197), so the verdicts are a function of
    the series alone: a restarted loop, or a new box reading the same series,
    reaches the same ones without remembering a streak. A series shorter than
    one window has none.
    """
    if window_weeks < 1:
        raise ValueError(f"a window needs at least one week, got {window_weeks}")
    ordered = sorted(steps, key=lambda step: step.week)
    b_streak, b_through = 0, None
    s_streak, s_through = 0, None
    out: list[tuple[Decision, Decision]] = []
    for end in range(window_weeks, len(ordered) + 1):
        window = ordered[end - window_weeks:end]
        b = error_budget(window, budget, consecutive=b_streak, counted_through=b_through)
        s = skill_decay(window, floor, consecutive=s_streak, counted_through=s_through)
        b_streak, b_through = b.consecutive, b.counted_through
        s_streak, s_through = s.consecutive, s.counted_through
        out.append((b, s))
    return out


def standing(decisions: Sequence[tuple[Decision, Decision]]) -> tuple[Decision, ...]:
    """Each trigger's latest firing, if its breach has not ended since. Pure.

    A firing the loop did not see on the tick it happened (two captures
    between ticks, a loop that was not running) still stands while every
    later window is in breach: the error has not come back. A healthy window
    after it means the breach ended on its own, and nothing is owed.
    """
    out: list[Decision] = []
    for kind in (0, 1):
        column = [pair[kind] for pair in decisions]
        fired = [i for i, d in enumerate(column) if d.fire]
        if fired and all(d.in_breach for d in column[fired[-1] + 1:]):
            out.append(column[fired[-1]])
    return tuple(out)


def windows_for(breach_weeks: int, window_weeks: int) -> int:
    """Windows in a row, sharing no week, that cover *breach_weeks*. Pure.

    The operator's knob is how long the error may stay out of bounds
    (``model_error.breach_weeks``); the rules count windows. A breach shorter
    than one window still needs one whole window.
    """
    if breach_weeks < 1 or window_weeks < 1:
        raise ValueError(f"breach_weeks and window_weeks must be >= 1, got "
                         f"{breach_weeks} and {window_weeks}")
    return max(1, -(-breach_weeks // window_weeks))


__all__ = ["BudgetRule", "Decision", "SkillRule", "Trigger", "WindowStats",
           "budget_in_breach", "error_budget", "latest_window", "replay", "skill_decay",
           "skill_in_breach", "standing", "window_stats", "windows_for"]
