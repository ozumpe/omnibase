"""sis.backtest — "does the candidate reproduce recorded reality?"

The Class-1 benchmark asks *is it faster than the baseline?* and the differential
gate asks *does it agree with a reference oracle?* Both presuppose an oracle that
can be evaluated on demand. A model of something in the world has neither: there
is no reference implementation of how a junction, a supplier or a regulator
behaves. What there *is* is history — states that occurred and outcomes that
followed. The backtest gate makes that the reference (docs/CLASS2_CONTRACT.md).

Three design choices are load-bearing rather than incidental.

**Input and expected outcome are separate files.** It reads like redundancy, and
it is the reason the holdout can exist at all. A fixture's *inputs* are usually
fine to show a proposer — they describe a situation. The recorded *outcome* is
the exam answer, and a proposer that has seen it can reproduce it without
modelling anything. Keeping them in separate artifacts means "show the inputs,
never the answers" is a file-level rule rather than a discipline someone has to
remember while writing a prompt.

**Comparison is named by the contract, not hardcoded.** ``Backtest.compare``
resolves to a function *inside the sandbox*, the same trick
``OptimizationContract`` already uses for its oracle: contract data is trusted,
the candidate is not, so the comparison must not be something the candidate can
reach. This is also the single seam where non-determinism will enter
(docs/OMNITRACK_VISION.md E2) — a deterministic contract names
``within_tolerance`` and compares values; a stochastic one names a proper scoring
rule and compares distributions. Same gate, same fixtures, different comparator.
Nothing about determinism is a property of *this* module, and a contract that
says nothing stays deterministic forever.

**Fixtures carry event time from the first version.** Today nothing reads it.
The alternative is discovering later that every recorded fixture is unreplayable
— and unlike code, history cannot be re-recorded once the window has passed. See
OMNI-23 for the ``Clock`` port that will populate and consume it.

This module is deliberately pure: dataclasses, validation, and a script builder.
Sandbox execution lives in :mod:`sis.gauntlet`, which already owns that
machinery — keeping it there avoids a circular import and keeps every "how do we
run untrusted code" decision in one file.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from sis.clock import parse_event_time
from sis.paths import PROJECT_ROOT
from sis.sensor_input import SIMULATED_SOURCE, is_simulated

# Fixture schema version. Bumped only for a breaking layout change; the gate
# refuses a version it does not know rather than guessing at the shape and
# silently comparing the wrong field.
FIXTURE_SCHEMA = 1

# The default comparison: numbers within a relative tolerance, structures
# elementwise. Named (not inlined) because the contract must be able to say
# something else without the engine changing.
DEFAULT_COMPARATOR = "within_tolerance"

# 5% — matches the worked example in docs/CLASS2_CONTRACT.md ("land within 5% of
# realized cost"). A per-backtest field because how close counts as reproducing
# history is a property of the domain, never of the engine.
DEFAULT_TOLERANCE = 0.05

# Exit codes the in-sandbox script uses to distinguish *why* it stopped. Distinct
# values because "the candidate got a different answer" and "the harness could
# not run" must never collapse into one verdict — the episodic dataset separates
# a candidate's fault from ours (``harness`` vs a real gate, see sis.episodic).
EXIT_MISMATCH = 3       # candidate did not reproduce the fixture
EXIT_NO_ENTRY = 4       # candidate does not export the contract's entry point
EXIT_NO_COMPARATOR = 5  # the named comparator does not exist (harness fault)
EXIT_BAD_FIXTURE = 6    # fixture/expect file malformed or wrong schema
EXIT_NO_SKILL = 7       # candidate did not beat the baseline on average (BacktestSkill)
EXIT_NO_BASELINE = 8    # the named baseline does not exist (harness fault)
EXIT_NO_GAIN = 9        # candidate did not beat the incumbent it would replace (OMNI-237)
EXIT_NO_INCUMBENT = 10  # the incumbent's worker could not be asked (harness fault, OMNI-295)
EXIT_NOT_REPRODUCIBLE = 11  # a stochastic candidate's sample changed under the same seed
EXIT_IGNORES_SEED = 12      # a stochastic candidate gave one value whatever its seed
EXIT_MISCALIBRATED = 13     # its held-out interval coverage is outside the band (OMNI-314)
EXIT_TOO_FEW_TO_CALIBRATE = 14  # too few held-out questions to judge calibration (harness)
EXIT_NO_SHOCK_CONTEXT = 15  # the contract's shock context is missing or malformed (harness)
EXIT_TAIL = 16              # too many held-out answers far off (TailBudget, OMNI-216)

# What the script prints the worst held-out miss under. For the private log
# only: the gate takes the line out before anything else reads the output (M31).
WORST_MISS = "WORSTMISS"

# A stochastic contract's forecast for one question is this many samples, one
# per seed (OMNI-313). A contract field (``sampled_runs``) like ``diff_trials``:
# how many samples resolve a distribution is a property of the target.
DEFAULT_SAMPLED_RUNS = 32
MIN_SAMPLED_RUNS = 2    # one sample cannot show the seed is used

# A private fixture (OMNI-163) lives in ``specs/<name>/private/``, which is
# gitignored, and is listed with its digest in ``specs/<name>/private.json``,
# which is committed. The data may be modelled, never redistributed; what git
# holds is the proof of which data a verdict was reached on.
PRIVATE_DIR = "private"
PRIVATE_INDEX = "private.json"
PRIVATE_INDEX_SCHEMA = 1
_SHA256 = re.compile(r"[0-9a-f]{64}")


class Split(str, Enum):
    """Which partition a fixture belongs to.

    ``TRAIN`` fixtures may inform a proposal; ``HOLDOUT`` fixtures may only judge
    one. The distinction is worth encoding even though nothing enforces it yet,
    because the enforcement point is a prompt — and a prompt is built from
    whatever fields happen to be at hand. A fixture that never carried a split
    cannot be excluded from one later without re-labelling every fixture by hand.

    The deeper problem this is the hook for: every accept/reject decision leaks
    roughly one bit about the holdout, so a loop run long enough overfits data it
    was never shown (the adaptive-data-analysis problem — cf. Dwork et al.'s
    reusable holdout). Rotation and an evaluation budget are the mitigations;
    both need this field to exist first. See docs/OMNITRACK_VISION.md D5.
    """

    TRAIN = "train"
    HOLDOUT = "holdout"


@dataclass(frozen=True)
class Backtest:
    """One recorded episode a candidate must reproduce.

    *fixture* and *expect* are repo-relative paths into ``specs/`` — POLICY-
    FORBIDDEN, so the implementer cannot edit the history it is judged against,
    the same guarantee that protects the reference oracle.

    *fixture_sha256* and *expect_sha256* are set for a private fixture
    (OMNI-163), one that may not be committed because it shows licensed data:
    the file is gitignored, its digest is in git, and the gate refuses a file
    that is missing or differs (:func:`private_backtests`).
    """

    name: str
    fixture: str                      # repo-relative JSON: the recorded input state
    expect: str                       # repo-relative JSON: the recorded outcome
    split: Split = Split.HOLDOUT      # default to the strict side, not the lenient one
    compare: str = DEFAULT_COMPARATOR
    tolerance: float = DEFAULT_TOLERANCE
    fixture_sha256: str | None = None
    expect_sha256: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("backtest name must not be empty")
        for digest in (self.fixture_sha256, self.expect_sha256):
            if digest is not None and not _SHA256.fullmatch(digest):
                raise ValueError(f"backtest {self.name!r}: {digest!r} is not a sha256 digest")
        if self.tolerance < 0.0:
            raise ValueError(f"tolerance must be >= 0, got {self.tolerance}")
        if not self.compare:
            raise ValueError(f"backtest {self.name!r} names no comparator")


@dataclass(frozen=True)
class TailBudget:
    """How many held-out answers may be far off (OMNI-216).

    At most *share* of the held-out episodes, rounded down, may miss the
    recorded value by more than *beyond* (relative: 0.10 is 10%). It replaces a
    per-episode tolerance, which made one bad week in 354 a veto: a forecast
    may be wrong sometimes, and may not be badly wrong often.
    """

    beyond: float
    share: float

    def __post_init__(self) -> None:
        for name, value in (("beyond", self.beyond), ("share", self.share)):
            if isinstance(value, bool) or not isinstance(value, int | float) \
                    or not math.isfinite(value):
                raise ValueError(f"tail budget: {name} must be a finite number, got {value!r}")
        if self.beyond <= 0.0:
            raise ValueError(f"tail budget: beyond must be > 0, got {self.beyond!r}")
        if not 0.0 <= self.share <= 1.0:
            raise ValueError(f"tail budget: share must be in [0, 1], got {self.share!r}")

    def allowed(self, episodes: int) -> int:
        """How many of *episodes* may be beyond it. Pure.

        At least one unless the share is 0: over a short held-out set the share
        rounds down to none, and one bad week would be a veto again.
        """
        if self.share == 0.0:
            return 0
        return max(1, math.floor(self.share * episodes + 1e-9))


@dataclass(frozen=True)
class BacktestSkill:
    """Beat a baseline on average over the held-out episodes (OMNI-163).

    Each backtest asks whether one episode is reproduced within a tolerance. For
    a forecast that is the wrong question on its own: the autumn-2022 jump in
    California's price is missed by about $0.60 by persistence and by a model
    that beats persistence by a fifth over 355 weeks alike, so no tolerance
    separates the two. This asks the question that does: over every held-out
    episode, is the candidate's mean absolute error at least *margin* below
    the baseline's? The vision's "must beat climatology" (no-op analogue,
    docs/OMNITRACK_VISION.md §3), for a deterministic forecast.

    *baseline* names a function in the contract's oracle, called with each
    episode's arguments like the entry point. It is trusted code and runs in
    the harness, never in the candidate's worker. Both outputs and the recorded
    outcome must be plain numbers.

    With *confidence* (OMNI-216), the paired interval at that level must confirm
    the margin (:func:`sis.scoring.paired_comparison`): a mean that clears it
    while the interval does not is *inconclusive*, neither accepted nor
    rejected. Without it the two means alone decide. A stochastic contract
    always uses the interval.

    With *tail*, no single held-out answer is a veto: the per-episode
    comparator is not asked of them, and the :class:`TailBudget` is, over all of
    them. An exception, an answer that is not a plain finite number, and every
    earlier gate stay one strike.
    """

    baseline: str
    margin: float     # 0.10: mean absolute error at least 10% below the baseline's
    confidence: float | None = None
    tail: TailBudget | None = None

    def __post_init__(self) -> None:
        if not self.baseline:
            raise ValueError("a skill check names the baseline it must beat")
        if not 0.0 <= self.margin < 1.0:
            raise ValueError(f"margin must be in [0.0, 1.0), got {self.margin}")
        if self.confidence is not None and not 0.5 <= self.confidence < 1.0:
            raise ValueError(f"confidence must be in [0.5, 1), got {self.confidence}")


@dataclass(frozen=True)
class ShockWeighting:
    """Held-out shock weeks that a known input explains count more (OMNI-320).

    Human-set, per contract. *context* names a function in the contract's
    oracle, called with each held-out episode's arguments like the baseline,
    that returns ``{"previous": <the target's last known value>, "explained":
    <whether a known input moved with it>}``; it is trusted code and runs in the
    harness. A week is a shock when its outcome moved from ``previous`` by more
    than the *quantile* of the training split's weekly moves
    (:func:`sis.scoring.shock_threshold`). An explained shock weighs *weight*,
    every other week 1. Shocks no input explains are counted and reported as a
    likely missing input.
    """

    context: str
    weight: float
    quantile: float = 0.9

    def __post_init__(self) -> None:
        if not self.context:
            raise ValueError("shock weighting names the oracle function that gives each "
                             "week's context")
        if (isinstance(self.weight, bool)
                or not isinstance(self.weight, int | float)
                or not math.isfinite(self.weight)
                or not 1.0 <= self.weight <= 10.0):
            raise ValueError(f"shock weight must be in [1, 10], got {self.weight!r}")
        if (isinstance(self.quantile, bool)
                or not isinstance(self.quantile, int | float)
                or not math.isfinite(self.quantile)
                or not 0.5 <= self.quantile < 1.0):
            raise ValueError(f"shock quantile must be in [0.5, 1), got {self.quantile!r}")


def target_changes(training: TrainingSplit, horizon: int = 1) -> list[float]:
    """The training split's absolute moves of its target series over *horizon* periods. Pure.

    What a shock threshold is fitted on: the training split only, so no held-out
    answer can move it (OMNI-320). Records are deduplicated by event time
    (latest ``known_at`` wins), ordered by event time, and non-finite values or
    multi-period gaps (more than 1.5x the series's typical step) are skipped.
    With a *horizon* above 1 (OMNI-360) a move is from one period to the
    *horizon*-th after it, half a step of slack like the one-period rule.
    """
    by_time: dict[datetime, tuple[datetime | None, float]] = {}
    for r in training.state["readings"]:
        if r.get("series") != training.target:
            continue
        raw = r.get("value")
        if isinstance(raw, bool) or not isinstance(raw, int | float):
            continue
        try:
            value = float(raw)
        except OverflowError:
            continue
        if not math.isfinite(value):
            continue
        et = parse_event_time(str(r["event_time"]), where=training.path)
        ka_raw = r.get("known_at")
        ka = parse_event_time(str(ka_raw), where=training.path) if ka_raw is not None else None
        prev = by_time.get(et)
        if prev is None or prev[0] is None or (ka is not None and ka >= prev[0]):
            by_time[et] = (ka, value)
    points = sorted((et, val) for et, (_, val) in by_time.items())
    if len(points) < 2:
        return []
    gaps = [t2 - t1 for (t1, _), (t2, _) in zip(points, points[1:], strict=False)]
    typical = sorted(gaps)[(len(gaps) - 1) // 2]
    max_gap = typical * (horizon + 0.5)
    changes: list[float] = []
    for (t1, a), (t2, b) in zip(points, points[horizon:], strict=False):
        if t2 - t1 > max_gap:
            continue
        diff = abs(b - a)
        if math.isfinite(diff):
            changes.append(diff)
    return changes


def check_skill(
    skill: BacktestSkill | None, backtests: tuple[Backtest, ...], *, contract: str,
    has_oracle: bool, min_holdout: int = 1, stochastic: bool = False,
) -> None:
    """Refuse a skill check that could never judge anything, at declaration."""
    if skill is None:
        return
    if not has_oracle:
        raise ValueError(f"contract {contract!r}: its skill check names baseline "
                         f"{skill.baseline!r}, which is resolved in the contract's oracle "
                         "module, but it has none")
    held = holdout(backtests)
    if not held:
        raise ValueError(f"contract {contract!r}: a skill check is judged on the held-out "
                         "backtests, and it declares none")
    if stochastic and skill.tail is not None:
        raise ValueError(f"contract {contract!r}: a tail budget judges single answers; a "
                         "stochastic contract's forecast is scored as a distribution")
    if skill.confidence is not None:
        min_holdout = max(min_holdout, 2)  # an interval needs a spread
    if len(held) < min_holdout:
        raise ValueError(f"contract {contract!r}: a skill check with an interval needs at least "
                         f"{min_holdout} held-out backtests, got {len(held)}")


def sha256_hex(data: bytes | str) -> str:
    """The digest a private index records and the gate checks: sha256, hex. Pure.

    One function for both sides, so the builder that writes ``private.json``
    and the gate that checks it cannot disagree. A str is hashed as UTF-8.
    """
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def private_backtests(
    index: str, *, compare: str = DEFAULT_COMPARATOR, tolerance: float = DEFAULT_TOLERANCE,
) -> tuple[Backtest, ...]:
    """The held-out backtests a committed private index lists, with their digests.

    *index* is the index's path, relative to the repository root
    (``specs/<name>/private.json``) unless absolute; the episodes' paths come
    out in the same form, which the gate resolves against the repository root
    (an absolute path stays as it is). Each episode's files are relative to
    the index's directory and must lie in its ``private/`` directory, so an
    index cannot point the gate at a file outside the exam.
    The index is written by :func:`sis.fixture_builder.build` and reaches
    ``specs/`` by the same human promotion as the fixtures it lists.
    """
    path = PROJECT_ROOT / index
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        # A truncated or garbled index is a ValueError like a wrong schema, so
        # its caller can tell "this index is bad" from a bug (OMNI-176, L61).
        raise ValueError(f"{index}: cannot be read as JSON ({type(exc).__name__})") from None
    if not isinstance(data, dict) or data.get("schema") != PRIVATE_INDEX_SCHEMA:
        raise ValueError(f"{index}: not a schema-{PRIVATE_INDEX_SCHEMA} private index")
    base = Path(index).parent
    episodes = data.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        raise ValueError(f"{index}: lists no episodes")
    out = []
    keys = ("name", "fixture", "expect", "fixture_sha256", "expect_sha256")
    for number, episode in enumerate(episodes):
        if not isinstance(episode, dict):
            raise ValueError(f"{index}: episode {number} is not an object")
        lacking = [key for key in keys if not isinstance(episode.get(key), str)
                   or not episode[key]]
        if lacking:
            raise ValueError(f"{index}: episode {number} has no string "
                             f"{', '.join(lacking)}")
        files = {}
        for key in ("fixture", "expect"):
            relative = Path(episode[key])
            if relative.is_absolute() or ".." in relative.parts \
                    or relative.parts[:1] != (PRIVATE_DIR,):
                raise ValueError(f"{index}: {relative} is not inside {PRIVATE_DIR}/")
            files[key] = (base / relative).as_posix()
        out.append(Backtest(
            name=episode["name"], fixture=files["fixture"], expect=files["expect"],
            split=Split.HOLDOUT, compare=compare, tolerance=tolerance,
            fixture_sha256=episode["fixture_sha256"],
            expect_sha256=episode["expect_sha256"]))
    return tuple(out)


def public_backtests(
    directory: str, *, compare: str = DEFAULT_COMPARATOR, tolerance: float = DEFAULT_TOLERANCE,
) -> tuple[Backtest, ...]:
    """The held-out backtests committed under ``<directory>/backtests``, in week order.

    For a fixture that shows public data only (OMNI-360): its episodes are in
    git, so no index lists them. *directory* is relative to the repository
    root. () when nothing is promoted yet; an episode with no recorded answer,
    or an answer with no question, is refused.
    """
    root = PROJECT_ROOT / directory / "backtests"
    asked = {p.name.removesuffix("_fixture.json") for p in root.glob("*_fixture.json")}
    answered = {p.name.removesuffix("_expect.json") for p in root.glob("*_expect.json")}
    if asked != answered:
        raise ValueError(f"{directory}: {', '.join(sorted(asked ^ answered)[:3])} has a question "
                         "without its answer, or the reverse")
    base = f"{Path(directory).as_posix()}/backtests"
    return tuple(Backtest(name=name, fixture=f"{base}/{name}_fixture.json",
                          expect=f"{base}/{name}_expect.json", split=Split.HOLDOUT,
                          compare=compare, tolerance=tolerance) for name in sorted(asked))


@dataclass(frozen=True)
class Fixture:
    """A parsed fixture file: the recorded input state of one episode."""

    args: list[Any]
    # When this episode occurred, as a timezone-aware instant — parsed and
    # validated (sis.clock), not carried around as whatever string happened to
    # be in the JSON. Still optional, because no adapter records traces yet;
    # when one does, ``ReplayClock.at`` drives a replay straight off this.
    event_time: datetime | None = None


def _simulated(value: Any) -> bool:
    """Whether *value* holds a record whose ``source`` is the simulated one, at any depth."""
    if isinstance(value, dict):
        return is_simulated(value.get("source")) or any(
            _simulated(item) for item in value.values())
    if isinstance(value, list):
        return any(_simulated(item) for item in value)
    return False


def parse_fixture(raw: str, *, where: str) -> Fixture:
    """Parse a fixture document, or raise ValueError naming *where* it came from.

    Strict about the schema version on purpose: an unknown version means the
    layout is not what this code expects, and comparing the wrong field is worse
    than refusing to compare at all.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where}: not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{where}: expected a JSON object, got {type(data).__name__}")

    schema = data.get("schema")
    if schema != FIXTURE_SCHEMA:
        raise ValueError(
            f"{where}: unsupported fixture schema {schema!r} "
            f"(this build understands {FIXTURE_SCHEMA})"
        )

    args = data.get("args")
    if not isinstance(args, list):
        raise ValueError(f"{where}: 'args' must be a list of entry-point arguments")
    if _simulated(args):
        # D4, in the code: a backtest is acceptance evidence, and a generated
        # scenario is for refutation only (OMNI-34). A fixture built from one
        # would let the simulator vouch for the model it drives.
        raise ValueError(f"{where}: holds simulated readings (source {SIMULATED_SOURCE!r}); "
                         "a scenario may reject a candidate, never be the evidence that "
                         "promotes one")

    raw_event_time = data.get("event_time")
    if raw_event_time is None:
        return Fixture(args=args)
    if not isinstance(raw_event_time, str):
        raise ValueError(f"{where}: 'event_time' must be an ISO-8601 string or absent")
    # Parsed here rather than at the point of use: a fixture with an
    # unparseable or naive timestamp is broken *as recorded*, and finding that
    # out during a replay — potentially long after the window to re-record has
    # closed — is the failure this whole field exists to avoid.
    return Fixture(args=args, event_time=parse_event_time(raw_event_time, where=where))


def parse_expectation(raw: str, *, where: str) -> Any:
    """Parse an expectation document and return its recorded outcome value."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where}: not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{where}: expected a JSON object, got {type(data).__name__}")

    schema = data.get("schema")
    if schema != FIXTURE_SCHEMA:
        raise ValueError(
            f"{where}: unsupported fixture schema {schema!r} "
            f"(this build understands {FIXTURE_SCHEMA})"
        )
    if "value" not in data:
        raise ValueError(f"{where}: missing 'value' (the recorded outcome)")
    return data["value"]


def holdout(backtests: tuple[Backtest, ...]) -> tuple[Backtest, ...]:
    """The holdout subset — the fixtures whose outcomes must never reach a prompt."""
    return tuple(b for b in backtests if b.split is Split.HOLDOUT)


# The training split (OMNI-205): what a proposer may see and fit on. One file,
# ``specs/<name>/training.json``, written by
# :func:`sis.fixture_builder.build_training` and promoted like any spec file.
TRAINING_FILE = "training.json"
TRAINING_SCHEMA = 1


@dataclass(frozen=True)
class TrainingSplit:
    """History a proposer may see (``Split.TRAIN``), all of it known before the exam began.

    *state* has the shape of an episode's argument (``as_of``, ``readings``,
    ``absent``): what was known at ``state["as_of"]``, by the replay rule, from
    *first* on. It holds every week's answer too, which is the point: a model
    is fitted on questions whose answers it can see. No gate reads it; the
    backtest gate judges on the held-out episodes only.

    It is committed under ``specs/``, so it shows only series that may be
    redistributed (the build refuses a licensed one), and what reaches a
    prompt from it is never more than git already holds.
    """

    path: str                      # repo-relative, under specs/
    target: str                    # the series the contract forecasts
    first: str                     # ISO date: the earliest period shown
    state: dict[str, Any]
    # When the first held-out question was asked: every record was known
    # strictly before it. None in a split built before OMNI-297 recorded it.
    question_at: str | None = None

    @property
    def as_of(self) -> datetime:
        return parse_event_time(str(self.state["as_of"]), where=f"{self.path} as_of")

    @property
    def asked(self) -> datetime | None:
        """:attr:`question_at` as a time, or None if the split does not say."""
        if self.question_at is None:
            return None
        return parse_event_time(self.question_at, where=f"{self.path} question_at")

    def series(self) -> tuple[str, ...]:
        return tuple(sorted({str(r["series"]) for r in self.state["readings"]}))


def load_training(path: str, *, root: Path | None = None,
                  licensed: frozenset[str] = frozenset()) -> TrainingSplit:
    """The training split at repo-relative *path*, or ValueError naming what is wrong.

    Every reading must be a record with ``known_at`` no later than the split's
    ``as_of``: a file that showed a value before it was known would teach a
    model the future, whoever wrote it. A series in *licensed* is refused
    (OMNI-297): the split goes into a model API's prompt, and a licensed value
    must not, whoever built the file.
    """
    try:
        data = json.loads(((root or PROJECT_ROOT) / path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{path}: cannot be read as JSON ({type(exc).__name__})") from None
    if not isinstance(data, dict) or data.get("schema") != TRAINING_SCHEMA:
        raise ValueError(f"{path}: not a schema-{TRAINING_SCHEMA} training split")
    target, first, state = data.get("target"), data.get("first"), data.get("state")
    if not (isinstance(target, str) and target and isinstance(first, str)):
        raise ValueError(f"{path}: names no target or first period")
    if not isinstance(state, dict) or not isinstance(state.get("readings"), list) \
            or not isinstance(state.get("absent"), list) or not state["readings"]:
        raise ValueError(f"{path}: its state holds no readings")
    if _simulated(state):
        raise ValueError(f"{path}: holds simulated readings (source {SIMULATED_SOURCE!r}); "
                         "a model is fitted on recorded history only")
    shown = sorted({str(record.get("series")) for record in
                    [*state["readings"], *state["absent"]] if isinstance(record, dict)}
                   & licensed)
    if shown:
        raise ValueError(f"{path}: shows {', '.join(shown)}, licensed: it may be modelled "
                         "but never sent to a model API")
    question_at = data.get("question_at")
    if question_at is not None and not isinstance(question_at, str):
        raise ValueError(f"{path}: question_at is not a time")
    split = TrainingSplit(path=path, target=target, first=first, state=state,
                          question_at=question_at)
    asked = split.asked
    cutoff = split.as_of
    for number, record in enumerate([*state["readings"], *state["absent"]]):
        if not isinstance(record, dict):
            raise ValueError(f"{path}: record {number} is not an object")
        known = parse_event_time(str(record.get("known_at")), where=f"{path} record {number}")
        parse_event_time(str(record.get("event_time")), where=f"{path} record {number}")
        if known > cutoff:
            raise ValueError(f"{path}: record {number} became known after the split's "
                             "as_of; nothing in it may be from later")
    if asked is not None and cutoff >= asked:
        raise ValueError(f"{path}: its as_of is not before question_at; it holds only what "
                         "was known before the first held-out question")
    if target not in split.series():
        raise ValueError(f"{path}: shows no {target}, the series it is for")
    return split


def check_training(training: TrainingSplit | None, backtests: tuple[Backtest, ...], *,
                   contract: str) -> None:
    """Refuse a training split that reaches into the held-out exam, at declaration.

    Every held-out episode is named for the week it asks about. So each record
    in the split must describe a period strictly before the first held-out
    week begins (midnight UTC), and have become known strictly before the
    first held-out question, which the build records as ``question_at``
    (OMNI-297). That question may come before the week begins (a Thursday
    question about a Monday) or after it (a Tuesday one), so the week's start
    bounds no ``known_at``; it bounds ``question_at`` to that week. A split
    built before ``question_at`` was recorded is bounded by the week's start,
    as it was then. A held-out episode whose name is not a date cannot be
    placed in time, and a split beside it cannot be shown separate, so it is
    refused.
    """
    if training is None:
        return
    starts = []
    for backtest in holdout(backtests):
        try:
            starts.append(date.fromisoformat(backtest.name))
        except ValueError:
            raise ValueError(f"contract {contract!r}: held-out episode {backtest.name!r} is "
                             "not named for its week, so a training split cannot be shown "
                             "to precede it") from None
    if not starts:
        raise ValueError(f"contract {contract!r}: a training split is fitted on history "
                         "before the held-out episodes, and it declares none")
    begins = datetime.combine(min(starts), time(0), tzinfo=UTC)
    asked = training.asked
    if asked is not None and asked >= begins + timedelta(days=7):
        raise ValueError(f"contract {contract!r}: {training.path} says the first held-out "
                         f"question was asked {training.question_at}, after the week of "
                         f"{min(starts)} it asks about ended")
    cutoff = begins if asked is None else asked
    records = [*training.state["readings"], *training.state["absent"]]
    late = [r for r in records
            if parse_event_time(str(r["event_time"]), where=training.path) >= begins
            or parse_event_time(str(r["known_at"]), where=training.path) >= cutoff]
    if late or training.as_of >= cutoff:
        bound = (f"{min(starts)}, the first held-out week" if asked is None
                 else f"the first held-out question ({training.question_at})")
        raise ValueError(f"contract {contract!r}: {training.path} shows "
                         f"{len(late)} record(s) from on or after {bound}; the training "
                         "split must end before the exam begins")


def build_script(
    *,
    candidate_path: str,
    canonical_path: str,
    comparators_path: str,
    oracle_path: str | None,
    entry: str,
    plan: list[dict[str, Any]],
    nonce: str = "",
    skill: BacktestSkill | None = None,
    incumbent: Mapping[str, Any] | None = None,
    seeds: Sequence[int] | None = None,
    scoring_path: str | None = None,
    calibration: Mapping[str, Any] | None = None,
    shocks: Mapping[str, Any] | None = None,
    horizon: int = 1,
) -> str:
    """Build the backtest script, which the gate runs in its harness process.

    *candidate_path* is the stand-in module the gate writes, whose exports call
    the candidate in a worker of its own (OMNI-146), so the script and the
    candidate never share a process. *nonce* is a per-run token printed after
    the verdict (``OK <nonce>``); the gate believes a zero exit only with that
    line in the output (M8). Empty prints a bare ``OK``, for tests that build
    the script by hand.

    *plan* is one dict per backtest with sandbox-local ``fixture``/``expect``
    paths plus ``name``/``compare``/``tolerance``. Pure string building, so the
    interesting part — what the script checks and in what order — is testable
    without standing up a sandbox.

    Comparator resolution prefers the contract's own oracle module over the
    shared library, so a domain can supply a comparison the shared set has no
    business knowing about, without the engine learning the domain's name.

    *canonical_path* is the sandbox copy of :mod:`sis.canonical`: the output is
    rebuilt from plain builtins before a comparator sees it, since a comparator
    that does ``actual == expected`` would otherwise run the candidate's own
    ``__eq__`` (OMNI-46, H4).

    With *skill*, the held-out episodes are also scored against the contract's
    baseline once every episode has passed its own comparator, and the
    candidate must beat it on average (:class:`BacktestSkill`). The baseline
    gets its own copy of the arguments (M10), and a rejection says neither
    error: both are measured on held-out answers (M31).

    With *incumbent* as well, the merged model a retrain would replace
    (OMNI-237), the candidate must also have a lower error than that model on
    the same held-out episodes. Its keys: ``source`` (the sandbox copy of its
    module), ``root`` (where :mod:`sis` is), ``worker`` (its worker's name) and
    ``timeout`` (seconds all its calls may take together, as long as the
    candidate gets). It runs in a sandbox worker of its own, never in the
    harness, and gets its own copy of the arguments. What goes wrong with it
    is never the candidate's fault. Its own failures are scored as the
    baseline's answer: code that does not load, or an episode it answers with
    no number (it raised or returned something else). A worker that cannot
    be asked (the sandbox broke, it hung starting, a call timed out or died)
    judges nothing, so the gate ends as a harness fault, neither accepting
    nor blaming the candidate (OMNI-295). A rejection says neither error.

    With *seeds*, the contract is stochastic (OMNI-313) and the script is
    :func:`_stochastic_script`'s: the comparator changes, nothing else. Without
    them the script is byte for byte what it was before Phase C. *calibration*
    (``levels``, ``z``, ``min_questions``, a :class:`sis.scoring.CalibrationCheck`
    as plain values) and *shocks* (``context``, ``weight``, ``threshold``,
    OMNI-320) are used only then.

    *horizon* is the contract's, in weeks (OMNI-360): above 1 the interval and
    the calibration band allow for questions that overlap, and the held-out
    episodes of *plan* are in time order. At 1 the script's text is as before.
    """
    overlap = f", horizon={horizon}" if horizon > 1 else ""
    if seeds is not None:
        if scoring_path is None:
            raise ValueError("a stochastic backtest scores with sis.scoring; "
                             "give scoring_path, its copy in the exam")
        return _stochastic_script(
            candidate_path=candidate_path, canonical_path=canonical_path,
            scoring_path=scoring_path, oracle_path=oracle_path, entry=entry, plan=plan,
            nonce=nonce, skill=skill, incumbent=incumbent, seeds=list(seeds),
            calibration=dict(calibration) if calibration is not None else None,
            shocks=dict(shocks) if shocks is not None else None, horizon=horizon)
    if skill is not None and skill.confidence is not None and scoring_path is None:
        raise ValueError("a skill check with an interval scores with sis.scoring; "
                         "give scoring_path, its copy in the exam")
    verdict = f"OK {nonce}" if nonce else "OK"
    skill_plan = _skill_plan(skill)
    # The tail budget as a count of these episodes, worked out here.
    allowed = (skill.tail.allowed(sum(bt.get("split") == "holdout" for bt in plan))
               if skill is not None and skill.tail is not None else 0)
    return textwrap.dedent(
        f"""\
        import sys, json, copy, math, importlib.util

        def _load(path, name):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod  # a dataclass looks its module up while it is built
            spec.loader.exec_module(mod)
            return mod

        canon = _load({canonical_path!r}, "_sis_canonical")
        cand = _load({candidate_path!r}, "candidate")
        shared = _load({comparators_path!r}, "comparators")
        oracle_path = {oracle_path!r}
        oracle = _load(oracle_path, "oracle") if oracle_path else None
        incumbent = {dict(incumbent) if incumbent is not None else None!r}
        inc = None
        if incumbent is not None:
            sys.path.append(incumbent["root"])
            import time as _time
            from sis import sandbox_worker as _sw

            def _no_incumbent(why):
                # The merged model could not be asked: the gate cannot judge the
                # retrain, so it is neither accepted nor blamed (OMNI-295).
                print("NOINCUMBENT", json.dumps({{"why": why}}))
                sys.exit({EXIT_NO_INCUMBENT})

            inc_remaining = float(incumbent["timeout"])
            try:
                with open(incumbent["source"], encoding="utf-8") as fh:
                    _inc_t0 = _time.monotonic()
                    inc = _sw.SandboxWorker(
                        fh.read(), {entry!r}, name=incumbent["worker"],
                        call_timeout_s=incumbent["timeout"]).start()
                    inc_remaining -= _time.monotonic() - _inc_t0
                # Every early exit below closes it too (OMNI-253).
                import atexit
                atexit.register(inc.close)
            except _sw.WorkerStartError as exc:
                if exc.harness or exc.timed_out:
                    _no_incumbent("its worker did not start")
                inc = False  # its own code did not load: judged as the baseline
            except Exception as exc:
                _no_incumbent(f"its worker did not start ({{type(exc).__name__}})")

        entry_fn = getattr(cand, {entry!r}, None)
        if not callable(entry_fn):
            print("NOENTRY", {entry!r})
            sys.exit({EXIT_NO_ENTRY})
        # M11: an exception in the candidate's own call is a failed backtest, not a
        # harness fault. The fixtures may lie outside what the acceptance tests cover.
        canon.guard_exports(cand, [{entry!r}])
        entry_fn = getattr(cand, {entry!r})

        skill = {skill_plan!r}
        if skill is not None:
            baseline_fn = getattr(oracle, skill["baseline"], None) if oracle else None
            if not callable(baseline_fn):
                print("NOBASELINE", skill["baseline"])
                sys.exit({EXIT_NO_BASELINE})
        tail = skill["tail"] if skill is not None else None
        cand_errors, base_errors, inc_errors = [], [], []
        scored = far = 0
        worst = None

        def _number(value):
            # An int too large for a float is not a number to score: isfinite
            # raises OverflowError on it (OMNI-201, L73).
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                return math.isfinite(value)
            except OverflowError:
                return False

        # Run non-holdout (TRAIN) episodes strictly before HOLDOUT episodes so a
        # candidate worker that saw a held-out input never executes an unredacted
        # TRAIN episode afterwards (OMNI-290).
        ordered_plan = sorted({plan!r}, key=lambda item: item.get("split") == "holdout")
        touched_holdout = False

        for bt in ordered_plan:
            if bt["split"] == "holdout":
                touched_holdout = True
            try:
                with open(bt["fixture"], encoding="utf-8") as fh:
                    fixture = json.load(fh)
                with open(bt["expect"], encoding="utf-8") as fh:
                    expected = json.load(fh)["value"]
                args = fixture["args"]
            except Exception as exc:
                print("BADFIXTURE", bt["name"], exc)
                sys.exit({EXIT_BAD_FIXTURE})

            # Contract-local comparator wins over the shared library.
            compare = getattr(oracle, bt["compare"], None) if oracle else None
            if compare is None:
                compare = getattr(shared, bt["compare"], None)
            if not callable(compare):
                print("NOCOMPARATOR", bt["name"], bt["compare"])
                sys.exit({EXIT_NO_COMPARATOR})

            scoring = skill is not None and bt["split"] == "holdout"
            # The baseline's own copy, taken before the candidate is called: a
            # changed argument list is mirrored back from the worker (M10).
            base_args = copy.deepcopy(args) if scoring else None
            inc_args = copy.deepcopy(args) if scoring and inc is not None else None
            redact = bt["split"] == "holdout" or touched_holdout
            try:
                actual = canon.canonical(entry_fn(*args))
            except canon.NotPlainError as exc:
                ok, detail = False, f"output is not a plain builtin value ({{exc}})"
                if redact:
                    # The message names a type the candidate chose (OMNI-236).
                    detail = "output is not a plain builtin value (held out: no detail shown)"
            except canon.CandidateRaised as exc:
                ok, detail = False, str(exc)
                if redact:
                    # The candidate wrote this message, and the class name, on a
                    # held-out input: either can carry the answer it was given
                    # into the log, Jira and the next prompt (OMNI-236, M31).
                    detail = "the candidate raised (held out: no message shown)"
            else:
                if scoring and tail is not None:
                    ok, detail = True, ""  # judged with all the others, below (OMNI-216)
                else:
                    ok, detail = compare(actual, expected, bt["tolerance"])
                if not ok and redact:
                    # A comparator's detail names the recorded outcome, and a
                    # rejection reason reaches the next proposer prompt through
                    # the feature's notes: a held-out answer must not (M31).
                    detail = "outside the comparator's tolerance (held out: no values shown)"
            # A held-out episode's name is its date: which held-out week broke
            # reaches the log, Jira and the next prompt like the rest, so it is
            # not said either (OMNI-268). Replay it locally to find it.
            shown = bt["name"] if not redact else "a held-out episode"
            if not ok:
                print("MISMATCH", json.dumps({{
                    "backtest": shown,
                    "split": bt["split"],
                    "comparator": bt["compare"],
                    "detail": str(detail),
                }}))
                sys.exit({EXIT_MISMATCH})
            if not scoring:
                continue
            if not (_number(actual) and _number(expected)):
                print("MISMATCH", json.dumps({{
                    "backtest": shown,
                    "split": bt["split"],
                    "comparator": "skill",
                    "detail": "the skill check scores numbers, and this output or the "
                              "recorded outcome is not one",
                }}))
                sys.exit({EXIT_MISMATCH})
            base = canon.canonical(baseline_fn(*base_args))
            if not _number(base):
                print("NOBASELINE", skill["baseline"], "returned something other than a number")
                sys.exit({EXIT_NO_BASELINE})
            miss, base_miss = abs(actual - expected), abs(base - expected)
            if not _number(miss):
                # Two finite numbers can be further apart than a float holds:
                # the candidate's answer, not a broken harness.
                print("MISMATCH", json.dumps({{
                    "backtest": shown,
                    "split": bt["split"],
                    "comparator": "skill",
                    "detail": "the forecast's error overflowed",
                }}))
                sys.exit({EXIT_MISMATCH})
            if not _number(base_miss):
                print("NOBASELINE", skill["baseline"], "forecast error overflowed")
                sys.exit({EXIT_NO_BASELINE})
            cand_errors.append(miss)
            base_errors.append(base_miss)
            if tail is not None and miss > tail["beyond"] * abs(expected):
                far += 1
            if expected:
                worst = max(worst or 0.0, miss / abs(expected))
            if inc is not None:
                inc_answer = None
                if inc:
                    if inc_remaining <= 0:
                        _no_incumbent("it ran out of time")
                    _inc_t0 = _time.monotonic()
                    try:
                        reply = inc.call([inc_args], timeout_s=inc_remaining).results[0]
                    except Exception as exc:
                        # Timed out or died: not a judgement of the incumbent's
                        # answers, and scoring the baseline instead would pass
                        # a retrain worse than it (OMNI-295).
                        _no_incumbent(f"a call failed ({{type(exc).__name__}})")
                    inc_remaining -= _time.monotonic() - _inc_t0
                    inc_answer = canon.canonical(reply.value) if reply.ok else None
                inc_miss = abs(inc_answer - expected) if _number(inc_answer) else base_miss
                inc_errors.append(inc_miss if _number(inc_miss) else base_miss)
            scored += 1

        if worst is not None and math.isfinite(worst):
            # Reported, never a veto; the gate keeps it for the private log.
            print({WORST_MISS!r}, json.dumps(worst))

        # What is certainly wrong is said first, so a candidate that fails a
        # rule is never called inconclusive.
        if tail is not None and far > {allowed!r}:
            # How many missed is not said: it is measured on held-out answers (M31).
            print("TAIL", json.dumps({{"beyond": tail["beyond"], "share": tail["share"],
                                       "episodes": scored}}))
            sys.exit({EXIT_TAIL})

        cand_error, base_error = sum(cand_errors), sum(base_errors)

        def _no_skill(judged):
            # Neither error is said: both are measured on held-out answers (M31).
            print("NOSKILL", json.dumps({{
                "baseline": skill["baseline"],
                "margin": skill["margin"],
                "episodes": scored,
                **judged,
            }}))
            sys.exit({EXIT_NO_SKILL})

        inconclusive = False
        if scored and skill["confidence"] is None:
            if cand_error > (1.0 - skill["margin"]) * base_error:
                _no_skill({{}})
        elif scored:
            stats = _load({scoring_path!r}, "_sis_scoring")
            versus = stats.paired_comparison(cand_errors, base_errors, margin=skill["margin"],
                                             confidence=skill["confidence"]{overlap})
            if versus.verdict is stats.ComparisonVerdict.UNMEASURABLE:
                print("NOBASELINE", skill["baseline"],
                      "cannot be compared (unmeasurable: too few episodes or no error at all)")
                sys.exit({EXIT_NO_BASELINE})
            if versus.verdict is stats.ComparisonVerdict.REJECT:
                _no_skill({{"verdict": versus.verdict.value}})
            inconclusive = versus.verdict is stats.ComparisonVerdict.INCONCLUSIVE

        if inc:
            inc.close()
        gain_unsure = False
        if inc is not None and scored:
            if skill["confidence"] is None:
                if not cand_error < sum(inc_errors):
                    # The model it would replace does as well or better on the same
                    # held-out weeks; neither error is said (M31).
                    print("NOGAIN", json.dumps({{"episodes": scored}}))
                    sys.exit({EXIT_NO_GAIN})
            else:
                # Confirmed like the baseline's margin (OMNI-216).
                gain = stats.paired_comparison(cand_errors, inc_errors, margin=0.0,
                                               confidence=skill["confidence"]{overlap})
                if gain.verdict is stats.ComparisonVerdict.INCONCLUSIVE:
                    gain_unsure = True
                elif gain.verdict is not stats.ComparisonVerdict.ACCEPT:
                    print("NOGAIN", json.dumps({{"episodes": scored}}))
                    sys.exit({EXIT_NO_GAIN})
        if inconclusive:
            _no_skill({{"verdict": "inconclusive"}})
        if gain_unsure:
            print("NOGAIN", json.dumps({{"episodes": scored, "verdict": "inconclusive"}}))
            sys.exit({EXIT_NO_GAIN})

        print({verdict!r})
        """
    )


def _skill_plan(skill: BacktestSkill | None) -> dict[str, Any] | None:
    """The skill check as plain values, for a script to hold. Pure."""
    if skill is None:
        return None
    return {"baseline": skill.baseline, "margin": skill.margin,
            "confidence": skill.confidence,
            "tail": None if skill.tail is None else {"beyond": skill.tail.beyond,
                                                     "share": skill.tail.share}}


def _stochastic_script(
    *,
    candidate_path: str,
    canonical_path: str,
    scoring_path: str,
    oracle_path: str | None,
    entry: str,
    plan: list[dict[str, Any]],
    nonce: str,
    skill: BacktestSkill | None,
    incumbent: Mapping[str, Any] | None,
    seeds: list[int],
    calibration: dict[str, Any] | None = None,
    shocks: dict[str, Any] | None = None,
    horizon: int = 1,
) -> str:
    """The backtest script for a stochastic contract (OMNI-313, Phase C 2).

    The candidate is called once per seed on every episode, each call with
    its own copy of the arguments; the samples are its forecast. Each episode
    gets its own seeds (:func:`episode_seeds`), so a model that draws from its
    seed alone is not handed the same noise every week. Every sample
    must be a finite number, and the first seed asked again must give the
    same sample (``NOTREPRODUCIBLE``); a candidate whose samples never vary
    ignores its seed (``IGNORESSEED``). The per-backtest comparator is not
    consulted: a distribution is not within a tolerance of one value.

    With *skill*, each held-out episode is scored by CRPS
    (:func:`sis.scoring.crps`, a copy in the exam) for the candidate and the
    baseline, which may answer with a number or a list of numbers, and
    :func:`sis.scoring.paired_comparison` must ACCEPT the candidate at the
    skill's margin. With *incumbent* as well, the merged model is asked with
    the same seeds in a worker of its own and must lose at margin 0; its
    failures are scored as the baseline's answer and a worker that cannot be
    asked judges nothing, as in :func:`build_script`. A rejection says
    neither score, and nothing the candidate wrote on a held-out input.
    """
    overlap = f", horizon={horizon}" if horizon > 1 else ""
    plan = [{**bt, "seeds": episode_seeds(seeds, bt["name"], bt["split"])} for bt in plan]
    verdict = f"OK {nonce}" if nonce else "OK"
    skill_plan = _skill_plan(skill)
    return textwrap.dedent(
        f"""\
        import sys, json, copy, math, statistics, importlib.util

        def _load(path, name):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod  # a dataclass looks its module up while it is built
            spec.loader.exec_module(mod)
            return mod

        canon = _load({canonical_path!r}, "_sis_canonical")
        scoring = _load({scoring_path!r}, "_sis_scoring")
        cand = _load({candidate_path!r}, "candidate")
        oracle_path = {oracle_path!r}
        oracle = _load(oracle_path, "oracle") if oracle_path else None
        seeds = {seeds!r}
        incumbent = {dict(incumbent) if incumbent is not None else None!r}
        inc = None
        if incumbent is not None:
            sys.path.append(incumbent["root"])
            import time as _time
            from sis import sandbox_worker as _sw

            def _no_incumbent(why):
                print("NOINCUMBENT", json.dumps({{"why": why}}))
                sys.exit({EXIT_NO_INCUMBENT})

            inc_remaining = float(incumbent["timeout"])
            try:
                with open(incumbent["source"], encoding="utf-8") as fh:
                    _inc_t0 = _time.monotonic()
                    inc = _sw.SandboxWorker(
                        fh.read(), {entry!r}, name=incumbent["worker"],
                        call_timeout_s=incumbent["timeout"]).start()
                    inc_remaining -= _time.monotonic() - _inc_t0
                import atexit
                atexit.register(inc.close)
            except _sw.WorkerStartError as exc:
                if exc.harness or exc.timed_out:
                    _no_incumbent("its worker did not start")
                inc = False  # its own code did not load: judged as the baseline
            except Exception as exc:
                _no_incumbent(f"its worker did not start ({{type(exc).__name__}})")

        cand_worker = getattr(cand, "_sis_worker", None)
        cand_sw = getattr(cand, "sandbox_worker", None)
        entry_fn = getattr(cand, {entry!r}, None)
        if not callable(entry_fn):
            print("NOENTRY", {entry!r})
            sys.exit({EXIT_NO_ENTRY})
        canon.guard_exports(cand, [{entry!r}])
        entry_fn = getattr(cand, {entry!r})

        skill = {skill_plan!r}
        if skill is not None:
            baseline_fn = getattr(oracle, skill["baseline"], None) if oracle else None
            if not callable(baseline_fn):
                print("NOBASELINE", skill["baseline"])
                sys.exit({EXIT_NO_BASELINE})

        def _number(value):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                return math.isfinite(value)
            except OverflowError:
                return False

        def _mismatch(shown, split, detail):
            print("MISMATCH", json.dumps({{"backtest": shown, "split": split,
                                           "comparator": "crps", "detail": detail}}))
            sys.exit({EXIT_MISMATCH})

        def _check_value(raw, shown, split, redact):
            try:
                value = canon.canonical(raw)
            except canon.NotPlainError as exc:
                _mismatch(shown, split, "a sample is not a plain builtin value" +
                          (" (held out: no detail shown)" if redact else f" ({{exc}})"))
            if not _number(value):
                _mismatch(shown, split, "a sampled forecast is numbers, and a sample is not one")
            return float(value)

        def _sample(args, seed, shown, split, redact):
            try:
                raw = entry_fn(*copy.deepcopy(args), seed=seed)
            except canon.CandidateRaised as exc:
                _mismatch(shown, split, "the candidate raised" +
                          (" (held out: no message shown)" if redact else f": {{exc}}"))
            return _check_value(raw, shown, split, redact)

        def _sample_batch(args, batch_seeds, shown, split, redact):
            if cand_worker is None or cand_sw is None:
                return [_sample(args, seed, shown, split, redact) for seed in batch_seeds]
            try:
                replies = cand_worker.call(
                    [args for _ in batch_seeds], fn={entry!r},
                    kwargs=[{{"seed": s}} for s in batch_seeds],
                ).results
            except cand_sw.WorkerTimeout as exc:
                if inc:
                    inc.close()
                cand_sw._end(cand_sw.PROXY_EXIT_TIMEOUT, f"{entry}(): {{exc}}")
            except cand_sw.WorkerError as exc:
                _mismatch(shown, split, "the candidate raised" +
                          (" (held out: no message shown)" if redact else f": {{exc}}"))
            out = []
            for reply in replies:
                if not reply.ok:
                    _mismatch(shown, split, "the candidate raised" +
                              (" (held out: no message shown)" if redact
                               else f": {{reply.error or 'the candidate call failed'}}"))
                out.append(_check_value(reply.value, shown, split, redact))
            return out

        cand_scores, base_scores, inc_scores, pits = [], [], [], []
        worst = None
        calibration = {calibration!r}
        shocks = {shocks!r}
        shock_flags, explained_flags = [], []
        if shocks is not None:
            context_fn = getattr(oracle, shocks["context"], None) if oracle else None
            if not callable(context_fn):
                print("NOSHOCKCONTEXT", shocks["context"])
                sys.exit({EXIT_NO_SHOCK_CONTEXT})
        varied = False
        holdout_seen = False
        holdout_varied = False
        # TRAIN episodes before HOLDOUT ones, as in the deterministic script (OMNI-290).
        ordered_plan = sorted({plan!r}, key=lambda item: item.get("split") == "holdout")
        touched_holdout = False

        for bt in ordered_plan:
            if bt["split"] == "holdout":
                touched_holdout = True
                holdout_seen = True
            try:
                with open(bt["fixture"], encoding="utf-8") as fh:
                    fixture = json.load(fh)
                with open(bt["expect"], encoding="utf-8") as fh:
                    expected = json.load(fh)["value"]
                args = fixture["args"]
            except Exception as exc:
                print("BADFIXTURE", bt["name"], exc)
                sys.exit({EXIT_BAD_FIXTURE})
            redact = bt["split"] == "holdout" or touched_holdout
            shown = bt["name"] if not redact else "a held-out episode"
            scoring_here = skill is not None and bt["split"] == "holdout"
            base_args = copy.deepcopy(args) if scoring_here else None
            inc_args = args if scoring_here and inc is not None else None

            ep_seeds = bt["seeds"]
            check_idx = len(ep_seeds) // 2
            batch_seeds = [*ep_seeds, ep_seeds[check_idx], ep_seeds[0]]
            drawn = _sample_batch(args, batch_seeds, shown, bt["split"], redact)
            samples = drawn[:len(ep_seeds)]
            if drawn[len(ep_seeds)] != samples[check_idx] or drawn[len(ep_seeds) + 1] != samples[0]:
                print("NOTREPRODUCIBLE", json.dumps({{"backtest": shown,
                                                      "split": bt["split"]}}))
                sys.exit({EXIT_NOT_REPRODUCIBLE})
            if len(set(samples)) > 1:
                varied = True
                if bt["split"] == "holdout":
                    holdout_varied = True
            if not scoring_here:
                continue
            if not _number(expected):
                _mismatch(shown, bt["split"], "the skill check scores numbers, and the "
                          "recorded outcome is not one")
            base = canon.canonical(baseline_fn(*base_args))
            if _number(base):
                base_samples = [float(base)]
            elif isinstance(base, (list, tuple)) and base and all(_number(v) for v in base):
                base_samples = [float(v) for v in base]
            else:
                print("NOBASELINE", skill["baseline"],
                      "returned something other than a number or a sequence of numbers")
                sys.exit({EXIT_NO_BASELINE})
            cand_score = scoring.crps(samples, expected)
            if not math.isfinite(cand_score):
                _mismatch(shown, bt["split"], "candidate forecast score overflowed")
            base_score = scoring.crps(base_samples, expected)
            if not math.isfinite(base_score):
                print("NOBASELINE", skill["baseline"], "forecast score overflowed")
                sys.exit({EXIT_NO_BASELINE})
            cand_scores.append(cand_score)
            base_scores.append(base_score)
            pits.append(scoring.pit(samples, expected))
            if expected:
                # The middle of the forecast, for the private log (OMNI-216).
                middle = statistics.median(samples)
                worst = max(worst or 0.0, abs(middle - expected) / abs(expected))
            if shocks is not None:
                context = canon.canonical(context_fn(*copy.deepcopy(args)))
                if not (isinstance(context, dict) and _number(context.get("previous"))
                        and isinstance(context.get("explained"), bool)):
                    print("NOSHOCKCONTEXT", shocks["context"],
                          "returned something other than {{previous, explained}}")
                    sys.exit({EXIT_NO_SHOCK_CONTEXT})
                shock_flags.append(scoring.is_shock(context["previous"], expected,
                                                    shocks["threshold"]))
                explained_flags.append(context["explained"])
            if inc is not None:
                inc_samples = None
                if inc:
                    if inc_remaining <= 0:
                        _no_incumbent("it ran out of time")
                    _inc_t0 = _time.monotonic()
                    try:
                        replies = inc.call([inc_args for _ in ep_seeds],
                                           kwargs=[{{"seed": s}} for s in ep_seeds],
                                           timeout_s=inc_remaining).results
                    except Exception as exc:
                        _no_incumbent(f"a call failed ({{type(exc).__name__}})")
                    inc_remaining -= _time.monotonic() - _inc_t0
                    values = [canon.canonical(r.value) if r.ok else None for r in replies]
                    if values and all(_number(v) for v in values):
                        inc_samples = [float(v) for v in values]
                inc_score = (scoring.crps(inc_samples, expected)
                             if inc_samples is not None else None)
                if inc_score is None or not math.isfinite(inc_score):
                    inc_score = base_score
                inc_scores.append(inc_score)

        if not (holdout_varied if holdout_seen else varied):
            print("IGNORESSEED", json.dumps({{"runs": len(seeds)}}))
            sys.exit({EXIT_IGNORES_SEED})

        if worst is not None and math.isfinite(worst):
            print({WORST_MISS!r}, json.dumps(worst))

        weights = None
        if shocks is not None:
            weights = scoring.shock_weights(shock_flags, explained_flags, shocks["weight"])
            # Counts only, never which weeks (M31).
            print("SHOCKS", json.dumps({{
                "shocks": sum(shock_flags),
                "unexplained": scoring.unexplained_shocks(shock_flags, explained_flags)}}))

        if calibration is not None and cand_scores:
            # Calibration before skill (OMNI-314): a sharp but over-confident
            # forecast fails here with its own reason. Only the level and the
            # direction are said, never a coverage (M31).
            judged = scoring.calibration(pits, scoring.CalibrationCheck(
                levels=tuple(calibration["levels"]), z=calibration["z"],
                min_questions=calibration["min_questions"]),
                samples=len(seeds){overlap})
            if judged.verdict is scoring.CalibrationVerdict.TOO_FEW:
                print("TOOFEWTOCALIBRATE", json.dumps({{"episodes": judged.questions}}))
                sys.exit({EXIT_TOO_FEW_TO_CALIBRATE})
            if judged.verdict is not scoring.CalibrationVerdict.CALIBRATED:
                print("MISCALIBRATED", json.dumps({{"verdict": judged.verdict.value,
                                                    "level": judged.level,
                                                    "episodes": judged.questions}}))
                sys.exit({EXIT_MISCALIBRATED})

        if skill is not None and cand_scores:
            # Neither score is said: both are measured on held-out answers (M31).
            level = skill["confidence"] or scoring.DEFAULT_CONFIDENCE
            versus = scoring.paired_comparison(cand_scores, base_scores, confidence=level,
                                               margin=skill["margin"], weights=weights{overlap})
            if versus.verdict is scoring.ComparisonVerdict.UNMEASURABLE:
                print("NOBASELINE", skill["baseline"],
                      "cannot be compared (unmeasurable: too few episodes or zero baseline error)")
                sys.exit({EXIT_NO_BASELINE})
            gain = None
            if inc is not None:
                if inc:
                    inc.close()
                gain = scoring.paired_comparison(cand_scores, inc_scores, margin=0.0,
                                                 confidence=level, weights=weights{overlap})
            accept = scoring.ComparisonVerdict.ACCEPT
            unsure = scoring.ComparisonVerdict.INCONCLUSIVE

            # What is certainly wrong is said before what cannot be told (OMNI-216).
            def _judge(final):
                if versus.verdict is not accept and (final or versus.verdict is not unsure):
                    print("NOSKILL", json.dumps({{
                        "baseline": skill["baseline"],
                        "margin": skill["margin"],
                        "episodes": len(cand_scores),
                        "verdict": versus.verdict.value,
                        "rule": "CRPS",
                    }}))
                    sys.exit({EXIT_NO_SKILL})
                if gain is not None and gain.verdict is not accept and (
                        final or gain.verdict is not unsure):
                    print("NOGAIN", json.dumps({{"episodes": len(cand_scores),
                                                 "verdict": gain.verdict.value,
                                                 "rule": "CRPS"}}))
                    sys.exit({EXIT_NO_GAIN})

            _judge(final=False)
            _judge(final=True)

        print({verdict!r})
        """
    )


def check_sampled_runs(runs: int, *, contract: str) -> None:
    """Refuse a sample count that could not show a distribution, at declaration."""
    if type(runs) is not int or runs < MIN_SAMPLED_RUNS:
        raise ValueError(f"contract {contract!r}: sampled_runs must be a whole number of at "
                         f"least {MIN_SAMPLED_RUNS}; got {runs!r}")


def sample_seeds(seed: int, runs: int) -> list[int]:
    """The *runs* distinct seeds a stochastic backtest calls its candidate with. Pure.

    Drawn from the validation's own seed, so a verdict is reproducible from the
    seed the log records, and a fresh validation asks with fresh seeds.
    """
    if runs < MIN_SAMPLED_RUNS:
        raise ValueError(f"a sampled forecast needs at least {MIN_SAMPLED_RUNS} runs, got {runs}")
    return random.Random(seed).sample(range(2**31), runs)


def episode_seeds(seeds: Sequence[int], name: str, split: str) -> list[int]:
    """The seeds episode *name* of *split* is sampled with, one per seed in *seeds*. Pure.

    Each is a hash of the run's seed and the episode, so every episode gets its
    own distinct, reproducible set, and a model that draws from its seed alone
    shows independent noise on every question. The incumbent gets the same set.
    """
    out: list[int] = []
    for seed in seeds:
        bump = 0
        while True:
            key = f"{seed}\0{split}\0{name}\0{bump}".encode()
            derived = int.from_bytes(hashlib.sha256(key).digest()[:4], "big") & 0x7FFFFFFF
            if derived not in out:
                break
            bump += 1
        out.append(derived)
    return out


def plan_entry(backtest: Backtest, *, fixture_path: Path, expect_path: Path) -> dict[str, Any]:
    """One :func:`build_script` plan entry for *backtest*, with sandbox-local paths."""
    return {
        "name": backtest.name,
        "split": backtest.split.value,
        "compare": backtest.compare,
        "tolerance": backtest.tolerance,
        "fixture": str(fixture_path),
        "expect": str(expect_path),
    }
