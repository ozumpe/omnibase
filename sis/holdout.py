"""sis.holdout — the holdout budget (OMNI-207, docs/OMNITRACK_VISION.md D5).

Every candidate the backtest gate judges is judged on the same held-out
episodes, and each accept or reject tells the loop a little about them. A loop
that keeps proposing until something clears the skill margin will clear it in
the end by selection, not by skill: it overfits data it was never shown. D5
decided to manage that with a budget, measured from the episodic log.

So each held-out fixture gets a number of judgements. The count is read from
the episodic records, never from an actor's memory, so a restarted loop or a
new box (whose earlier runs' logs are fetched into :data:`HISTORY_DIR`) counts
what came before. It is keyed by the fixture's digest: a re-promoted fixture is
new data and starts a new count. When the budget is spent, a cycle on that
contract is refused before any spend, as a neutral stop that pages a human.

The limit is the contract's ``holdout_budget``, else ``brakes.holdout_budget``.
Both live where the loop cannot write (``specs/`` and the contract layer, the
config schema and ``config.yml``, and this module are all POLICY-FORBIDDEN), so
raising it is a human's edit, never the loop's.

D5's other half is rotation (OMNI-225): :func:`plan_rotation` decides when a
new held-out set can be built. It holds only weeks after the current set's
last, which no candidate has been judged on and no training split shows, so a
rotation never restarts the count on data the loop has seen judged. Every week
of the old set then joins the public training split. The build is
``scripts/build_fixture.py --rotate``; it reaches ``specs/`` by the same human
promotion as any fixture.

What counts as a judgement is decided by :func:`judged_holdout`, which is pure,
like everything here but the two readers at the bottom. A candidate judged
again on the same fixture (the same ``candidate_sha``) is counted once: the
same code on the same weeks gets the same verdict, so the repeat tells the loop
nothing new. That is the "already built" check after a merge, which judges the
merged module again on every cycle (OMNI-224, M41). Where held-out data is
plentiful and a repeat should count anyway, a contract's ``holdout_count_repeats``
(else ``brakes.holdout_count_repeats``) turns that off.
"""

from __future__ import annotations

import datetime
import hashlib
from collections.abc import Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from sis.backtest import Backtest, holdout
from sis.episodic import (
    ACCEPTED_OUTCOMES,
    STAGED_PASS,
    EpisodicEvent,
    EpisodicStore,
    JsonlEpisodicStore,
)
from sis.paths import PROJECT_ROOT, RUNTIME_DIR
from sis.verdict import gate_named

if TYPE_CHECKING:
    from sis.fixture_columns import Lineage

# Earlier runs' episodic logs, as the scheduled AWS runner fetches them from
# the artifacts bucket's ``runs/`` (one directory per run). Below the runtime
# directory, not in it: the artifact sync uploads only the runtime directory's
# own files, so a fetched log is never uploaded again under a new run.
HISTORY_DIR = RUNTIME_DIR / "history"

# The gates every profile runs before the backtest. A candidate rejected at
# one of them never ran on the held-out episodes. ``pytest`` is the
# acceptance gate's name before OMNI-17; ``tampering`` and ``timeout`` are
# not here, since they can happen at any gate (see :func:`judged_holdout`).
BEFORE_BACKTEST = frozenset({"ast", "embedded_data", "noop", "mypy", "interface", "acceptance",
                             "pytest", "invariant", "pretest"})

# What follows a backtest pass: the gates after it in a profile, and every
# judgement made of a candidate that passed the gauntlet (the policy check,
# the review, the canary). Rejected there, the candidate's backtest passed.
AFTER_BACKTEST = frozenset({
    "differential_benchmark", "correctness", "benchmark", "benchmark_inconclusive",
    "benchmark_unmeasurable", "benchmark_malformed", "slo", "slo_error",
    "policy", "review", "review_requested", "built",
    "canary_evidence", "canary_invariant", "canary_disagreement", "canary_regression",
    "canary_errors", "canary_inconclusive",
})

# What :func:`sis.feature.resubmitted` appends: the same candidate, not run again.
_RESUBMITTED = "[resubmitted:"

# The neutral stop a spent budget records: no spend, no breaker count, a page.
HOLDOUT_SPENT = "holdout_spent"


def fixture_digest(
    backtests: Sequence[Backtest], read: Callable[[str], bytes] | None = None
) -> str | None:
    """One digest for a contract's held-out episodes, or None if it has none.

    A private episode's digests are the ones its committed index lists; a
    public one's are read from its files (*read* takes a repo-relative path).
    Each episode's name and both digests go in, sorted by name, so the same
    data in another order is the same fixture and any change is a new one.
    """
    held = holdout(tuple(backtests))
    if not held:
        return None
    reader = read or _read_repo_file

    def file_digest(path: str, known: str | None) -> str:
        if known is not None:
            return known
        try:
            return hashlib.sha256(reader(path)).hexdigest()
        except OSError:
            # The gate will refuse it as a harness fault; the digest only has
            # to differ from the fixture's once it is there.
            return f"missing:{path}"

    lines = sorted(f"{b.name}\t{file_digest(b.fixture, b.fixture_sha256)}\t"
                   f"{file_digest(b.expect, b.expect_sha256)}" for b in held)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def judged_holdout(event: EpisodicEvent) -> bool:
    """Whether the backtest gate gave its verdict on this cycle's candidate. Pure.

    Counted: a candidate that passed the gauntlet, or was rejected by the
    backtest or anything after it. Not counted: a rejection at an earlier gate,
    a cycle with no candidate (a refusal, a pause, a proposal cut off), a
    resubmission the gauntlet did not run again, and a harness fault at the
    backtest gate or before it, which is no verdict. A timeout or tampering is
    counted unless the gate its reason names last is before the backtest (the
    gate it ran at, which ``validate`` makes sure of, OMNI-299): the candidate
    may have run on the held-out episodes, and an over-count only stops the
    loop sooner. So is an exception after a candidate was proposed: where it
    happened is not recorded.
    """
    reason = (event.reject_reason or "").lower()
    if event.resubmitted is None:
        # A row from before the field (OMNI-236): only its reason can say.
        # A newer row's reason is not asked: it carries the candidate's own
        # text, which could say "[resubmitted:" to stay uncounted.
        if _RESUBMITTED in reason:
            return False
    elif event.resubmitted:
        return False
    if event.outcome in ACCEPTED_OUTCOMES or event.outcome == STAGED_PASS:
        return True
    gate = event.reject_gate
    if gate is None:
        return False
    if gate in ("backtest", "backtest_inconclusive") or gate in AFTER_BACKTEST:
        return True
    at = gate_named(reason)
    if gate == "harness":
        return at is not None and at in AFTER_BACKTEST
    if gate in ("timeout", "tampering"):
        return at not in BEFORE_BACKTEST
    if gate == "error":
        return event.candidate_sha is not None
    return False


def counts(event: EpisodicEvent, judged: AbstractSet[str]) -> bool:
    """Whether *event* uses a judgement, given the candidates *judged* already. Pure.

    *judged* holds the ``candidate_sha`` of every candidate already counted on
    the same contract and fixture. A repeat is free (OMNI-224, M41); a
    judgement with no recorded hash always counts, which only stops the loop
    sooner.
    """
    if not judged_holdout(event):
        return False
    return event.candidate_sha is None or event.candidate_sha not in judged


def _tally(events: Iterable[EpisodicEvent], contract: str, digest: str,
           count_repeats: bool = False, carried: AbstractSet[str] = frozenset(),
           weeks: str | None = None) -> tuple[int, frozenset[str]]:
    """The count :func:`spent` returns, and the candidates it counted. Pure.

    With *count_repeats*, every judgement counts, a repeat included, and no
    candidate is remembered. Judgements on a fixture in *carried* (the same
    held-out weeks before a column was added, OMNI-325) count too, and so does
    every judgement made on a staged fixture with the held-out *weeks*
    (OMNI-350), whether its column was kept or dropped."""
    digests = {digest, *carried}
    seen: set[str] = set()
    # A repeat is free only on the same fixture: on one with a new column the
    # same code reads another input, so it is a new judgement (OMNI-325).
    judged: dict[str, set[str]] = {d: set() for d in digests}
    count = 0
    for event in events:
        fixture = event.holdout_digest
        staged = weeks is not None and event.staged_weeks == weeks
        if (event.contract != contract or fixture is None or event.cycle_id in seen
                or not (fixture in digests or staged)):
            continue
        seen.add(event.cycle_id)
        known = judged.setdefault(fixture, set())
        if counts(event, known):
            count += 1
            if event.candidate_sha is not None and not count_repeats:
                known.add(event.candidate_sha)
    return count, frozenset(judged[digest])


def spent(events: Iterable[EpisodicEvent], contract: str, digest: str,
          count_repeats: bool = False, carried: AbstractSet[str] = frozenset(),
          weeks: str | None = None) -> int:
    """How many candidates the backtest judged on *contract*'s fixture *digest*. Pure.

    One per cycle (an event is a cycle), each cycle once even when it is in
    the log twice (``cycle_id``): a box that kept its own log also fetches the
    copy it uploaded. Each candidate once (:func:`counts`): judging the same
    code again tells the loop nothing new, unless *count_repeats*. *weeks* is
    the fixture's :func:`weeks_key`, for the judgements made from staging.
    """
    return _tally(events, contract, digest, count_repeats, carried, weeks)[0]


@dataclass(frozen=True)
class Budget:
    """Where one contract's holdout budget stands."""

    contract: str
    digest: str
    limit: int
    used: int
    # The candidates already counted, so a cycle's own record can say whether
    # it used a judgement (:meth:`after`). Not reported anywhere.
    judged: frozenset[str] = field(default=frozenset(), repr=False, compare=False)
    # Whether a candidate judged again counts again (``holdout_count_repeats``).
    count_repeats: bool = False

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    def after(self, event: EpisodicEvent) -> Budget:
        """Where the budget stands once *event* is counted. Pure."""
        if not counts(event, self.judged):
            return self
        sha = event.candidate_sha
        judged = (self.judged if sha is None or self.count_repeats
                  else self.judged | {sha})
        return replace(self, used=self.used + 1, judged=judged)

    def describe(self) -> str:
        """One line for the console and ``sis.admin``. Names no held-out value."""
        return (f"holdout budget for {self.contract}: {self.used} of {self.limit} "
                f"judgement(s) used, {self.remaining} left (fixture {self.digest[:12]})")

    def as_dict(self) -> dict[str, object]:
        return {"contract": self.contract, "digest": self.digest, "limit": self.limit,
                "used": self.used, "remaining": self.remaining}


def budget(
    contract: str, backtests: Sequence[Backtest], declared: int | None, default: int,
    events: Iterable[EpisodicEvent], read: Callable[[str], bytes] | None = None,
    count_repeats: bool = False, carried: AbstractSet[str] | None = None,
) -> Budget | None:
    """*contract*'s holdout budget, or None when it has no held-out episodes.

    *count_repeats* is the contract's ``holdout_count_repeats``, else
    ``brakes.holdout_count_repeats``: see :func:`counts_repeats`. *carried*
    are the earlier fixtures on the same weeks (:func:`carried_digests`, read
    from the repo when None)."""
    digest = fixture_digest(backtests, read)
    if digest is None:
        return None
    limit = declared if declared is not None else default
    lineage = carried_digests(backtests, read) if carried is None else frozenset(carried)
    used, judged = _tally(events, contract, digest, count_repeats, lineage,
                          weeks_key(backtests))
    return Budget(contract, digest, limit, used, judged, count_repeats)


def names_key(names: Iterable[str]) -> str:
    """Held-out episode names as one digest, whatever their order. Pure."""
    return hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()


def weeks_key(backtests: Sequence[Backtest]) -> str:
    """The held-out weeks, as one digest: the same weeks give the same key. Pure."""
    return names_key(b.name for b in holdout(tuple(backtests)))


def fixture_home(backtests: Sequence[Backtest]) -> str | None:
    """The directory that holds the held-out fixture (``specs/<name>``), or None. Pure.

    The directory above the episodes' ``private/`` or ``backtests/``: two
    contracts judged on one fixture (``ca_price_wholesale`` and its ``_dist``)
    share it, and with it the lineage below. None when the episodes are not
    all in one such directory.
    """
    homes = set()
    for b in holdout(tuple(backtests)):
        parts = PurePosixPath(b.fixture).parts
        cut = next((i for i, part in enumerate(parts) if part in ("private", "backtests")),
                   None)
        if cut is None or cut == 0 or ".." in parts:
            return None
        homes.add(PurePosixPath(*parts[:cut]).as_posix())
    return homes.pop() if len(homes) == 1 else None


def _lineage(backtests: Sequence[Backtest], read: Callable[[str], bytes] | None
             ) -> Lineage | None:
    """The lineage beside the fixture, if there is one for these held-out weeks."""
    from sis.fixture_columns import LINEAGE_FILE, read_lineage

    home = fixture_home(backtests)
    if home is None:
        return None
    try:
        text = (read or _read_repo_file)(f"{home}/{LINEAGE_FILE}")
    except (FileNotFoundError, KeyError):
        return None
    found = read_lineage(text.decode("utf-8"))
    return found if found.weeks == weeks_key(backtests) else None


def added_columns(backtests: Sequence[Backtest], read: Callable[[str], bytes] | None = None
                  ) -> str | None:
    """The fixture's digest while it holds an adopted column, else None (OMNI-325).

    None again once a column that lost was taken out: the fixture is the one
    the lineage started from, though the lineage still carries the column's
    judgements.
    """
    lineage = _lineage(backtests, read)
    digest = fixture_digest(backtests, read) if lineage is not None else None
    return digest if lineage is not None and digest != lineage.origin else None


def carried_digests(backtests: Sequence[Backtest], read: Callable[[str], bytes] | None = None
                    ) -> frozenset[str]:
    """The earlier fixtures whose judgements the current one inherits (OMNI-325).

    Listed in ``holdout_lineage.json`` beside the fixture (:func:`fixture_home`),
    written when a column was added or taken out on the same held-out weeks,
    so every contract judged on the fixture inherits alike. A lineage for
    other weeks (a rotation since) carries nothing. No file: nothing. A file
    that cannot be read, or is malformed, raises: guessing could hand
    judgements back.

    Listing a digest can only use up judgements, never return any, so the
    file is safe in one direction; ``specs/`` is FORBIDDEN in the other.
    """
    lineage = _lineage(backtests, read)
    return lineage.digests if lineage is not None else frozenset()


def counts_repeats(declared: bool | None, default: bool) -> bool:
    """Whether a candidate judged again uses another judgement. Pure.

    The contract's ``holdout_count_repeats`` when it declares one, else the
    config's ``brakes.holdout_count_repeats``. Off by default (OMNI-224): the
    same code on the same weeks tells the loop nothing new. On, for a contract
    whose held-out data is plentiful enough that the simpler count is wanted.
    """
    return default if declared is None else declared


def refusal(b: Budget) -> str:
    """The page body for a spent budget: what happened, and what a human can do."""
    return (f"Contract {b.contract} has used its holdout budget: {b.used} of {b.limit} "
            f"candidates have been judged on its held-out fixture ({b.digest[:12]}). "
            "Each judgement tells the loop a little about the held-out weeks, so more "
            "attempts would start to fit them by selection rather than by skill "
            "(docs/OMNITRACK_VISION.md D5). No cycle on this contract runs, and nothing "
            "was spent. To go on: rotate the held-out weeks (scripts/build_fixture.py "
            f"--fixture {b.contract} --rotate, then review and promote; the new fixture's "
            "count starts at zero and the old weeks join the training split), or raise "
            "the contract's holdout_budget (or brakes.holdout_budget) by hand.")


# --------------------------------------------------------------------------
# Rotation (OMNI-225, D5's other half)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Rotation:
    """Whether a held-out set can be replaced by fresh weeks, and by which. Pure.

    *current* is the held-out set in use, *fresh* the weeks after its last one
    that the trace answers and the release calendar covers, in order and with
    no gap, so a build over them cannot refuse for one.
    """

    current: tuple[datetime.date, ...]
    fresh: tuple[datetime.date, ...]
    min_weeks: int
    horizon: datetime.timedelta = datetime.timedelta(weeks=1)

    @property
    def ready(self) -> bool:
        return len(self.fresh) >= self.min_weeks

    @property
    def first(self) -> datetime.date:
        """The first week of the new held-out set: the week after the current set's last."""
        return self.current[-1] + self.horizon

    @property
    def last(self) -> datetime.date | None:
        return self.fresh[-1] if self.fresh else None

    @property
    def enough_on(self) -> datetime.date:
        """The week whose value makes the fresh weeks enough (it is published a
        few days later, and the release calendar must reach it)."""
        return self.current[-1] + self.min_weeks * self.horizon

    def describe(self) -> str:
        """What the rotation would do, or why it cannot yet. Names no held-out value."""
        old = (f"{len(self.current)} held-out week(s) {self.current[0]} to "
               f"{self.current[-1]}")
        if not self.ready:
            return (f"not enough fresh weeks to rotate: {len(self.fresh)} of "
                    f"{self.min_weeks} (brakes.holdout_rotation_min_weeks) after "
                    f"{self.current[-1]}. Enough once the week of {self.enough_on} is "
                    "captured and the release calendar reaches it.")
        return (f"rotation: {len(self.fresh)} fresh week(s) {self.first} to {self.last} "
                f"become the held-out set; the {old} join the training split, which "
                f"then runs to {self.first - self.horizon}")


def held_out_weeks(backtests: Sequence[Backtest]) -> tuple[datetime.date, ...]:
    """The weeks a contract's held-out episodes ask about, in order. Pure.

    Episodes are named for their week (``2020-01-06``); one that is not
    cannot be placed in time, so rotation refuses rather than guess.
    """
    weeks = []
    for b in holdout(tuple(backtests)):
        try:
            weeks.append(datetime.date.fromisoformat(b.name))
        except ValueError:
            raise ValueError(f"held-out episode {b.name!r} is not named for its week; "
                             "it cannot be rotated") from None
    return tuple(sorted(weeks))


def plan_rotation(
    current: Sequence[datetime.date], available: Iterable[datetime.date], min_weeks: int,
    horizon: datetime.timedelta = datetime.timedelta(weeks=1),
) -> Rotation:
    """Which fresh weeks could replace the held-out set *current*. Pure.

    *available* is every week the trace answers and the release calendar
    covers. Only the unbroken run of weeks right after *current*'s last one
    counts: a week the trace or calendar is missing ends it, since the build
    would refuse the gap. Weeks at or before that last one never count: they
    were judged, or are in the training split.
    """
    if not current:
        raise ValueError("there is no held-out set to rotate: build and promote one first")
    if min_weeks < 1:
        raise ValueError(f"min_weeks must be at least 1, got {min_weeks}")
    ordered = tuple(sorted(current))
    have = set(available)
    fresh = []
    week = ordered[-1] + horizon
    while week in have:
        fresh.append(week)
        week += horizon
    return Rotation(ordered, tuple(fresh), min_weeks, horizon)


# --------------------------------------------------------------------------
# I/O: the records a count reads
# --------------------------------------------------------------------------


def _read_repo_file(path: str) -> bytes:
    return (PROJECT_ROOT / path).read_bytes()


def history_events(history_dir: Path | None = None) -> list[EpisodicEvent]:
    """The events of every earlier run's log fetched into *history_dir*."""
    history_dir = history_dir if history_dir is not None else HISTORY_DIR
    if not history_dir.is_dir():
        return []
    out: list[EpisodicEvent] = []
    for log in sorted(history_dir.rglob("episodic*.jsonl")):
        if log.is_file():
            out.extend(JsonlEpisodicStore(log).events())
    return out


def recorded_events(
    store: EpisodicStore, history_dir: Path | None = None
) -> list[EpisodicEvent]:
    """This box's events and earlier runs', for a count that outlives the box."""
    return [*history_events(history_dir), *store.events()]


__all__ = [
    "AFTER_BACKTEST", "BEFORE_BACKTEST", "HISTORY_DIR", "HOLDOUT_SPENT", "Budget", "Rotation",
    "added_columns", "budget", "carried_digests", "counts", "counts_repeats", "fixture_digest",
    "fixture_home", "held_out_weeks", "history_events",
    "judged_holdout", "names_key", "plan_rotation", "recorded_events", "refusal",
    "spent", "weeks_key",
]
