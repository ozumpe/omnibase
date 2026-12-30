"""sis.episodic — the episodic log / provenance store, behind a port.

The most valuable output of the loop isn't the optimised code — it's the record
of *what was proposed, why, and what happened*: spec → diff → gauntlet verdict →
outcome, including every rejected diff and the gate that caught it. That record
is the dataset a self-improving system learns from.

The store is a **port** (`EpisodicStore`) with three interchangeable backends,
selected by ``SIS_EPISODIC_STORE``:

- ``jsonl`` (default): append-only JSON lines. Zero deps, durable, git-diffable.
- ``duckdb``: an embedded analytical DB — SQL/rollups over the events. Optional
  dependency (``poetry install --with analytics``); single-writer, so write from
  one process (the loop driver), which is how the loop already runs.
- ``none``: a no-op store, for when you don't want a log at all.

Swapping to Postgres+pgvector later (for a multi-node cluster / embedding
retrieval) is a new backend implementing the same port — the loop doesn't change.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Protocol

from sis import config, verdict
from sis.atomic import write_text_atomic
from sis.clock import Clock, now_iso
from sis.paths import EPISODIC_DUCKDB, EPISODIC_JSONL

# Outcomes that count as an accepted improvement (passed gauntlet + QA, in a PR).
# A feature step (OMNI-130) passed the gauntlet and was committed to its
# feature branch: accepted, though its PR comes when the feature is finished.
ACCEPTED_OUTCOMES = frozenset({"verified_awaiting_human_merge", "promoted", "feature_step"})

# Reject gates that are benign rather than failures, and the cycle status each
# is recorded under: no bug filed, no breaker increment, spend still recorded.
# Defined with the verdict that carries them (sis.verdict).
NEUTRAL_OUTCOMES = verdict.NEUTRAL_OUTCOMES


# A new feature's first step that finds no further gain (OMNI-138): nothing
# beats the base branch's head, so the target has converged. Its reason is an
# ordinary "no improvement", which is neutral only there — inside a feature the
# same verdict ends the feature, and at QA it stays a rejection — so it is not
# a NEUTRAL_OUTCOMES gate: the SWE says which case it is.
NO_GAIN = "no_gain"

# A proposal of a parallel step that no gate judged, because another candidate
# of the step ended it first (OMNI-353). Its cost is charged; it is neither a
# failure nor an acceptance, uses no held-out judgement and says nothing about
# convergence.
NOT_JUDGED = "not_judged"

# A candidate that passed every gate on a *staged* sensor column (OMNI-350): it
# used a held-out judgement, but nothing is merged or in a PR, so it is neither
# an accepted improvement nor a failure.
STAGED_PASS = "passed_on_staged"

# Every neutral cycle status: no bug, no breaker count.
NEUTRAL_STATUSES = frozenset({*NEUTRAL_OUTCOMES.values(), NO_GAIN})

# The neutral statuses that are evidence the target has converged:
# loop.converged_after of them in a row stop the loop (OMNI-138). Not
# "inconclusive", which only a candidate that looked faster reaches (L50,
# OMNI-145): AWS run #5 stopped as "converged" on one that measured 0.83.
CONVERGED_STATUSES = frozenset({NEUTRAL_OUTCOMES["noop"], NO_GAIN})


def neutral_status(reason: str | None) -> str | None:
    """The neutral cycle status an old record's reason maps to, or ``None``. Records only.

    Live results carry a typed verdict whose ``neutral`` says this
    (OMNI-208); this reads rows written before them.
    """
    judged = verdict.legacy(reason)
    return judged.neutral if judged else None


@dataclass
class EpisodicEvent:
    """One cycle outcome. The schema *is* the value — keep it queryable."""

    cycle_id: str
    ts: str
    # outcome: verified_awaiting_human_merge | human_merged | agent_merged |
    #          human_rollback (sis.rollback: candidate_sha is the version put
    #          back, baseline_sha the one taken back) |
    #          rolled_back | qa_rejected |
    #          not_judged (a parallel step's, NOT_JUDGED) |
    #          passed_on_staged (STAGED_PASS) |
    #          no_change | inconclusive | no_gain (neutral: NEUTRAL_STATUSES) |
    #          budget_denied | circuit_breaker_open | paused (sis.admin) | ...
    outcome: str
    proposer: str = "stub"
    model: str | None = None
    spec_id: str | None = None
    story_id: str | None = None
    pr_id: str | None = None
    candidate_sha: str | None = None
    gauntlet_passed: bool | None = None
    # reject_gate: ast | embedded_data | noop | mypy | interface | acceptance | invariant
    #            | backtest | backtest_inconclusive | correctness | benchmark
    #            | benchmark_inconclusive
    #            | benchmark_unmeasurable | benchmark_malformed | policy | timeout
    #            | benchmark_worker (the candidate's benchmark worker crashed,
    #                         OMNI-208) | unknown (an untyped failure no
    #                         record rule names)
    #            | pytest    (pre-OMNI-17 name for `acceptance`; still emitted
    #                         by nothing, still recognised for old rows)
    #            | harness   ("harness" = the gate could not run, not a verdict
    #                         on the candidate)
    #            | taken_back (a person rolled this exact version back, OMNI-359)
    #            | error     (an exception inside the cycle, OMNI-55: no gate's
    #                         verdict at all)
    #            | canary_evidence | canary_invariant | canary_disagreement
    #            | canary_regression | canary_errors | canary_inconclusive
    #                         (evaluate_canary, OMNI-14/50: the ONLINE
    #                         analogue of correctness/benchmark, named
    #                         distinctly so rejected_by_gate can tell whether
    #                         the sandbox or live traffic caught it)
    reject_gate: str | None = None
    reject_reason: str | None = None
    baseline_latency: float | None = None
    candidate_latency: float | None = None
    improvement_pct: float | None = None
    cost_usd: float = 0.0
    # Which contract the cycle ran against (OMNI-121). The first AWS run's log
    # could not say — it optimised the default contract instead of the planned
    # `sort`, and that had to be inferred from the console. Last, and optional,
    # so older rows and older DuckDB files still load.
    contract: str | None = None
    # What the proposer's call used and was allowed (OMNI-220): a cut-off at
    # the output limit could not be told from the log, only the cost was.
    # Counts only, never text. Optional, so older rows still load.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    output_limit: int | None = None
    stop_reason: str | None = None
    # The digest of the held-out fixture the contract had when the cycle ran
    # (OMNI-207, sis.holdout.fixture_digest): what the holdout budget counts
    # against. None for a contract with no held-out episodes, and for every
    # record that is not a cycle (a human's merge, a develop judgment).
    holdout_digest: str | None = None
    # The short sha of the source a rejected candidate was judged against
    # (OMNI-189): with candidate_sha, what lets a later run on a new box know
    # the same code was already rejected against the same baseline. None for
    # everything else.
    baseline_sha: str | None = None
    # A cycle a model-error trigger started (OMNI-228, sis.futility): which
    # trigger, the window's error that started it, and the basis (the inputs
    # the contract had) it ran on. None for every other record.
    trigger: str | None = None
    trigger_mae: float | None = None
    trigger_basis: str | None = None
    # Whether a rejected candidate was a resubmission its gauntlet did not run
    # again (OMNI-127), which the holdout budget does not count (OMNI-236).
    # True or False on every cycle row since; None on older rows and on
    # records that are not cycles, where sis.holdout falls back to the reason.
    resubmitted: bool | None = None
    # The model-error firings a retrain acted on, comma-separated
    # ``trigger@counted-through date`` keys (OMNI-252): what lets a new box
    # skip a firing an earlier box already acted on. None for every other record.
    trigger_firings: str | None = None
    # The version of the predictor a retrain started from (OMNI-299): the
    # futility stop judges a retrain that changed no predictor as no cut in
    # error, whatever the market did. None for every other record.
    trigger_predictor: str | None = None
    # The seed the cycle's gauntlet validation ran with, fresh for each one
    # (OMNI-338). Kept here, in the private log, so a verdict can be rerun.
    # None when no validation ran (a resubmission, a pause) and on older rows.
    gauntlet_seed: int | None = None
    # The candidate's largest held-out miss, as a share of the recorded value
    # (OMNI-216). Reported here only: it is measured on held-out answers, so no
    # prompt, ticket or public page shows it (M31).
    worst_miss: float | None = None
    # A proposal made over several turns (OMNI-347): how many, and the last
    # turn's output tokens and limit. ``output_tokens`` above is then the total
    # of all turns, which ``output_limit``, one call's limit, does not bound.
    # None for a one-call proposal and on older rows.
    turns: int | None = None
    last_output_tokens: int | None = None
    last_output_limit: int | None = None
    # The step a candidate belonged to and its place in it, when the step
    # worked on several (OMNI-353): one row per candidate, the same step_id.
    # None for a step with one candidate and on older rows.
    step_id: str | None = None
    slot: int | None = None
    # The held-out weeks (sis.holdout.weeks_key) of a judgement made on a staged
    # fixture (OMNI-350). Its ``holdout_digest`` may never reach specs/ or its
    # lineage, so the weeks are what the holdout budget counts it by. None for
    # every judgement on specs/ and on older rows.
    staged_weeks: str | None = None
    # Who asked for a rollback, and why (OMNI-359). None for every other record.
    operator: str | None = None
    operator_reason: str | None = None

    @staticmethod
    def new_cycle_id() -> str:
        return uuid.uuid4().hex[:12]


_FIELD_NAMES: tuple[str, ...] = tuple(f.name for f in fields(EpisodicEvent))


def _now(clock: Clock | None = None) -> str:
    """Event time for an episode. Wall clock unless a replay drives it.

    Almost always the wall clock: ``ts`` records when the *engine* ran a cycle,
    which is audit-trail time and should not be movable. The parameter exists
    for the one case where it should — a replay driver reconstructing episodes
    stamps them in the timeline they belong to, not the timeline they are being
    recomputed in. See sis.clock for the engine-time/world-time distinction.
    """
    return now_iso(clock)


def _from_dict(data: dict[str, Any]) -> EpisodicEvent:
    """Build an event from a dict, ignoring unknown keys (schema-evolution safe)."""
    return EpisodicEvent(**{k: v for k, v in data.items() if k in set(_FIELD_NAMES)})


@dataclass(frozen=True)
class ScoredWeek:
    """One week a predictor was scored on, as the error series keeps it (OMNI-198).

    The series is append-only: a later vintage of the actual is a new row with
    the next ``revision``, never an overwrite, so what the trigger saw at any
    time can be read back. ``revision`` 0 is the first scoring; a row whose
    ``actual`` is None is a withdrawal of that week's value.
    """

    target: str                      # the series predicted
    predictor: str                   # the predictor's version: sha256 of its source, 12 hex
    capture: str                     # the trace's last capture when this row was scored
    week: str                        # ISO: the last week the predictor was shown
    at: str                          # ISO: when it was asked (that week's first known_at)
    next_week: str                   # ISO: the week it forecast
    predicted: float | None          # None: the predictor failed this week (see note)
    actual: float | None             # the next week's value, the vintage this row saw
    actual_known_at: str | None      # when that vintage became known
    error: float | None              # predicted - actual
    climatology: float | None
    climatology_error: float | None  # climatology - actual
    skill: float | None              # skill over this predictor's series up to this row
    revision: int = 0
    note: str = ""
    ts: str = ""                     # when it was scored (wall clock)
    contract: str = ""               # whose predictor: the forecasting contract it implements


_SCORED_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(ScoredWeek))


def _scored_from_dict(data: dict[str, Any]) -> ScoredWeek:
    return ScoredWeek(**{k: v for k, v in data.items() if k in set(_SCORED_FIELDS)})


def summarize(events: list[EpisodicEvent]) -> dict[str, Any]:
    """Pure rollup used by every backend, so summaries are identical across them."""
    accepted = sum(1 for e in events if e.outcome in ACCEPTED_OUTCOMES)
    total_cost = round(sum(e.cost_usd for e in events), 6)
    return {
        "total": len(events),
        "by_outcome": dict(Counter(e.outcome for e in events)),
        "rejected_by_gate": dict(Counter(e.reject_gate for e in events if e.reject_gate)),
        "accepted": accepted,
        "total_cost_usd": total_cost,
        "cost_per_accepted_usd": round(total_cost / accepted, 6) if accepted else None,
    }


# --------------------------------------------------------------------------
# Port + backends
# --------------------------------------------------------------------------


class StateUnreadable(RuntimeError):
    """Persisted state exists but cannot be read (OMNI-61).

    Deliberately distinct from "no state": a first boot has nothing to
    rehydrate, a corrupt file has *something* the brakes depended on. Treating
    the second like the first reset the spend cap and failure streak to zero
    without a word, so the caller must decide — and the CEO decides to boot
    with the breaker open.
    """


def superseded(saved: object, value: dict[str, Any]) -> bool:
    """Whether *saved* is a later version of a state than *value*. Pure (OMNI-158).

    A state that carries an integer ``version`` (the CEO's counts its own
    changes) never replaces a saved one with a higher version. Two processes
    save the CEO's state, the loop and ``sis.admin``, each from a snapshot
    taken before it writes, so without this an older snapshot written last
    put back spend the newer one had counted. A lock alone would not help:
    the snapshot is stale before the lock is taken. Without a version on
    either side, the latest write wins, as before.

    Versions are compared only within one ``lineage``. A CEO that could not
    read its saved state begins a new lineage at version 0; a file repaired
    meanwhile keeps its own, higher numbers, which say nothing about the new
    CEO's states, and must not keep them from being saved (the documented
    recovery: spend restarts from what the new CEO has counted since).
    """
    if not isinstance(saved, dict) or saved.get("lineage") != value.get("lineage"):
        return False
    new, old = value.get("version"), saved.get("version")
    return type(new) is int and type(old) is int and old > new


class EpisodicStore(Protocol):
    def append(self, event: EpisodicEvent) -> None: ...
    def events(self) -> list[EpisodicEvent]: ...
    def summary(self) -> dict[str, Any]: ...
    # Small latest-wins key/value state alongside the append-only event log —
    # e.g. the CEO's persisted brake/spend state (L9). Distinct from events so
    # it survives cluster/actor restart and rehydrates on bootstrap.
    #
    # load_state returns None only when there is no state; unreadable state
    # raises StateUnreadable. save_state never overwrites state it could not
    # read — that would destroy the evidence of what the brakes were (OMNI-61)
    # — nor a later version of it (OMNI-158, :func:`superseded`), and returns
    # False when it kept the saved state for that reason.
    def save_state(self, key: str, value: dict[str, Any]) -> bool: ...
    def load_state(self, key: str) -> dict[str, Any] | None: ...
    # The prediction-error series (OMNI-198): append-only, in the order scored.
    def append_scored(self, rows: list[ScoredWeek]) -> None: ...
    def scored(self) -> list[ScoredWeek]: ...


class NullEpisodicStore:
    """Discards events. For when you don't want a log (SIS_EPISODIC_STORE=none)."""

    def append(self, event: EpisodicEvent) -> None:
        return None

    def events(self) -> list[EpisodicEvent]:
        return []

    def summary(self) -> dict[str, Any]:
        return summarize([])

    def save_state(self, key: str, value: dict[str, Any]) -> bool:
        return True

    def load_state(self, key: str) -> dict[str, Any] | None:
        return None

    def append_scored(self, rows: list[ScoredWeek]) -> None:
        return None

    def scored(self) -> list[ScoredWeek]:
        return []


class JsonlEpisodicStore:
    """Append-only JSON lines — the durable, zero-dependency default."""

    def __init__(self, path: Path = EPISODIC_JSONL) -> None:
        self.path = path
        # Latest-wins state sits next to the event log (…/episodic_state.json),
        # so constructing the store on a tmp path isolates both in tests.
        self._state_path = path.with_name(f"{path.stem}_state.json")
        # Held around each read-compare-write of that file, by every process
        # that saves (OMNI-158). Separate, since the state file is replaced.
        self._lock_path = path.with_name(f"{path.stem}_state.lock")
        # The prediction-error series (OMNI-198), its own append-only file.
        self.scored_path = path.with_name(f"{path.stem}_scored.jsonl")

    def append(self, event: EpisodicEvent) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(event)) + "\n")

    def save_state(self, key: str, value: dict[str, Any]) -> bool:
        # Read-modify-write of the whole blob, replaced atomically: a crash
        # leaves the previous file or the new one, never a truncated one. An
        # unreadable existing file is NOT overwritten — it used to be replaced
        # with {} here, which erased the spend the brakes had counted (OMNI-61).
        # Under an exclusive lock, so another process's save cannot land
        # between the read and the write: neither a later version of this key
        # (OMNI-158) nor another key's value is lost.
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            blob = self._read_blob() if self._state_path.exists() else {}
            saved = blob.get(key)
            if saved is not None and not isinstance(saved, dict):
                # What load_state refuses, a save does not replace (OMNI-300).
                raise StateUnreadable(
                    f"{self._state_path}: state for {key!r} is a {type(saved).__name__}, "
                    "not an object; not overwritten")
            if superseded(saved, value):
                return False
            blob[key] = value
            write_text_atomic(self._state_path, json.dumps(blob, indent=2))
        return True

    def load_state(self, key: str) -> dict[str, Any] | None:
        if not self._state_path.exists():
            return None
        value = self._read_blob().get(key)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise StateUnreadable(
                f"{self._state_path}: state for {key!r} is a {type(value).__name__}, "
                "not an object")
        return value

    def _read_blob(self) -> dict[str, Any]:
        try:
            blob = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            raise StateUnreadable(f"{self._state_path}: {exc}") from exc
        if not isinstance(blob, dict):
            raise StateUnreadable(f"{self._state_path}: not a JSON object")
        return blob

    def events(self) -> list[EpisodicEvent]:
        if not self.path.exists():
            return []
        out: list[EpisodicEvent] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(_from_dict(json.loads(line)))
            except (json.JSONDecodeError, TypeError):
                continue  # skip malformed / legacy lines rather than crash
        return out

    def summary(self) -> dict[str, Any]:
        return summarize(self.events())

    def append_scored(self, rows: list[ScoredWeek]) -> None:
        if not rows:
            return
        self.scored_path.parent.mkdir(parents=True, exist_ok=True)
        # One write for the batch, so a crash leaves at most one torn last
        # line, which scored() skips.
        with self.scored_path.open("a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(asdict(row)) + "\n" for row in rows))

    def scored(self) -> list[ScoredWeek]:
        if not self.scored_path.exists():
            return []
        out: list[ScoredWeek] = []
        for line in self.scored_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(_scored_from_dict(json.loads(line)))
            except (json.JSONDecodeError, TypeError):
                continue  # a torn last line, as events() skips one
        return out


# DuckDB column types, keyed by field name. Asserted to match the dataclass so
# the schema can't silently drift.
_DUCK_TYPES: dict[str, str] = {
    "cycle_id": "VARCHAR", "ts": "VARCHAR", "outcome": "VARCHAR",
    "proposer": "VARCHAR", "model": "VARCHAR", "spec_id": "VARCHAR",
    "story_id": "VARCHAR", "pr_id": "VARCHAR", "candidate_sha": "VARCHAR",
    "gauntlet_passed": "BOOLEAN", "reject_gate": "VARCHAR", "reject_reason": "VARCHAR",
    "baseline_latency": "DOUBLE", "candidate_latency": "DOUBLE",
    "improvement_pct": "DOUBLE", "cost_usd": "DOUBLE", "contract": "VARCHAR",
    "input_tokens": "BIGINT", "output_tokens": "BIGINT", "cache_creation_tokens": "BIGINT",
    "cache_read_tokens": "BIGINT", "output_limit": "BIGINT", "stop_reason": "VARCHAR",
    "holdout_digest": "VARCHAR",
    "baseline_sha": "VARCHAR",
    "trigger": "VARCHAR", "trigger_mae": "DOUBLE", "trigger_basis": "VARCHAR",
    "resubmitted": "BOOLEAN", "trigger_firings": "VARCHAR", "trigger_predictor": "VARCHAR",
    "gauntlet_seed": "BIGINT", "worst_miss": "DOUBLE",
    "turns": "BIGINT", "last_output_tokens": "BIGINT", "last_output_limit": "BIGINT",
    "step_id": "VARCHAR", "slot": "BIGINT", "staged_weeks": "VARCHAR",
    "operator": "VARCHAR", "operator_reason": "VARCHAR",
}
assert tuple(_DUCK_TYPES) == _FIELD_NAMES, "DuckDB schema drifted from EpisodicEvent"

_DUCK_SCORED_TYPES: dict[str, str] = {
    "target": "VARCHAR", "predictor": "VARCHAR", "capture": "VARCHAR", "week": "VARCHAR",
    "at": "VARCHAR", "next_week": "VARCHAR", "predicted": "DOUBLE", "actual": "DOUBLE",
    "actual_known_at": "VARCHAR", "error": "DOUBLE", "climatology": "DOUBLE",
    "climatology_error": "DOUBLE", "skill": "DOUBLE", "revision": "BIGINT", "note": "VARCHAR",
    "ts": "VARCHAR", "contract": "VARCHAR",
}
assert tuple(_DUCK_SCORED_TYPES) == _SCORED_FIELDS, "DuckDB schema drifted from ScoredWeek"


# How long a DuckDB call waits for another process to let go of the file.
_LOCK_WAIT_S = 10.0


def _parsed_state(raw: Any, key: str) -> dict[str, Any]:
    """A DuckDB ``kv_state`` value as an object, or :class:`StateUnreadable`."""
    try:
        parsed: Any = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise StateUnreadable(f"duckdb kv_state[{key!r}]: {exc}") from exc
    if not isinstance(parsed, dict):
        raise StateUnreadable(f"duckdb kv_state[{key!r}]: not an object")
    return parsed


class DuckDBEpisodicStore:
    """Embedded analytical store.

    Exposes the same port as the JSONL store, plus ``sql()`` for ad-hoc analytics
    (e.g. reject-rate by gate over time). ``duckdb`` is an optional dependency.

    Each call opens the file and closes it again (OMNI-271). DuckDB lets one
    process at a time hold a database file, and a store used to keep its
    connection for life: ``sis.admin`` beside a running loop failed on the
    lock, and every store the loop made leaked one. A call that finds the file
    held waits up to ``_LOCK_WAIT_S`` for it.
    """

    def __init__(self, path: Path = EPISODIC_DUCKDB) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        with self._connect() as con:
            self._create(con)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[Any]:
        import duckdb

        deadline, delay = time.monotonic() + _LOCK_WAIT_S, 0.05
        while True:
            try:
                con = duckdb.connect(str(self._path))
                break
            except duckdb.IOException as exc:
                if "lock" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
        try:
            yield con
        finally:
            con.close()

    @staticmethod
    def _create(con: Any) -> None:
        cols = ", ".join(f"{name} {dtype}" for name, dtype in _DUCK_TYPES.items())
        con.execute(f"CREATE TABLE IF NOT EXISTS episodes ({cols})")
        # Schema evolution: a database created before a field existed gets the
        # column, instead of every later insert failing (OMNI-121 added
        # `contract`). No-op for columns already there.
        for name, dtype in _DUCK_TYPES.items():
            con.execute(f"ALTER TABLE episodes ADD COLUMN IF NOT EXISTS {name} {dtype}")
        # The order records were written in, which ``ts`` alone cannot keep when
        # two share it (OMNI-300). Rows from before it have none, and come
        # first among their equals, in storage order.
        con.execute("ALTER TABLE episodes ADD COLUMN IF NOT EXISTS seq BIGINT")
        # Latest-wins key/value state (e.g. persisted CEO brake state, L9).
        con.execute(
            "CREATE TABLE IF NOT EXISTS kv_state (key VARCHAR PRIMARY KEY, value VARCHAR)")
        # The prediction-error series (OMNI-198). ``seq`` keeps the order rows
        # were scored in, which ``ts`` alone cannot when a batch shares it.
        # Quoted: ``at`` is an SQL keyword.
        scored = ", ".join(f'"{name}" {dtype}' for name, dtype in _DUCK_SCORED_TYPES.items())
        con.execute(f"CREATE TABLE IF NOT EXISTS scored_weeks (seq BIGINT, {scored})")
        # A table from before `contract` was kept: its rows name no contract.
        con.execute(
            "ALTER TABLE scored_weeks ADD COLUMN IF NOT EXISTS \"contract\" VARCHAR DEFAULT ''")

    def append(self, event: EpisodicEvent) -> None:
        with self._connect() as con:
            cols = ", ".join(_FIELD_NAMES)
            placeholders = ", ".join("?" for _ in _FIELD_NAMES)
            con.execute(
                f"INSERT INTO episodes (seq, {cols}) "
                f"SELECT (SELECT COALESCE(MAX(seq), -1) + 1 FROM episodes), {placeholders}",
                [getattr(event, name) for name in _FIELD_NAMES],
            )

    def events(self) -> list[EpisodicEvent]:
        with self._connect() as con:
            cols = ", ".join(_FIELD_NAMES)
            rows = con.execute(
                f"SELECT {cols} FROM episodes ORDER BY ts, seq NULLS FIRST, rowid").fetchall()
            return [EpisodicEvent(*row) for row in rows]

    def summary(self) -> dict[str, Any]:
        return summarize(self.events())

    def save_state(self, key: str, value: dict[str, Any]) -> bool:
        with self._connect() as con:
            # One transaction: the version check and the upsert (OMNI-158), with
            # the all-or-nothing write the jsonl backend needed sis.atomic for
            # (OMNI-61). DuckDB lets one process write a database file, so the
            # transaction is all the serialising there is to do.
            con.execute("BEGIN TRANSACTION")
            try:
                row = con.execute(
                    "SELECT value FROM kv_state WHERE key = ?", [key]).fetchone()
                # What load_state refuses, a save does not replace (OMNI-300).
                saved = None if row is None else _parsed_state(row[0], key)
                if superseded(saved, value):
                    con.execute("ROLLBACK")
                    return False
                con.execute(
                    "INSERT INTO kv_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    [key, json.dumps(value)],
                )
                con.execute("COMMIT")
            except BaseException:
                try:
                    con.execute("ROLLBACK")
                except Exception:  # noqa: BLE001 - no transaction left; the first error counts
                    pass
                raise
            return True

    def load_state(self, key: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT value FROM kv_state WHERE key = ?", [key]).fetchone()
            return None if row is None else _parsed_state(row[0], key)

    def append_scored(self, rows: list[ScoredWeek]) -> None:
        if not rows:
            return
        with self._connect() as con:
            row = con.execute("SELECT COALESCE(MAX(seq), -1) FROM scored_weeks").fetchone()
            first = int(row[0]) + 1 if row is not None else 0
            cols = ", ".join(f'"{name}"' for name in ("seq", *_SCORED_FIELDS))
            placeholders = ", ".join("?" for _ in range(len(_SCORED_FIELDS) + 1))
            con.executemany(
                f"INSERT INTO scored_weeks ({cols}) VALUES ({placeholders})",
                [[first + i, *(getattr(item, name) for name in _SCORED_FIELDS)]
                 for i, item in enumerate(rows)])

    def scored(self) -> list[ScoredWeek]:
        with self._connect() as con:
            cols = ", ".join(f'"{name}"' for name in _SCORED_FIELDS)
            rows = con.execute(f"SELECT {cols} FROM scored_weeks ORDER BY seq").fetchall()
            return [ScoredWeek(*row) for row in rows]

    def sql(self, query: str) -> list[tuple[Any, ...]]:
        """Run an ad-hoc analytical query against the `episodes` table."""
        with self._connect() as con:
            # Annotated local (not cast): duckdb is an optional dep, so its return
            # type is `Any` when the extra isn't installed (CI) but concrete when it
            # is (local) — a cast would be "redundant" in one and required in the other.
            rows: list[tuple[Any, ...]] = con.execute(query).fetchall()
            return rows


def get_episodic_store(kind: str | None = None) -> EpisodicStore:
    """Return the configured store (``episodic.store``: jsonl|duckdb|none)."""
    kind = (kind or str(config.get("episodic.store"))).lower()
    if kind == "none":
        return NullEpisodicStore()
    if kind == "duckdb":
        return DuckDBEpisodicStore()
    return JsonlEpisodicStore()


# --------------------------------------------------------------------------
# Mapping a control-loop result → an episodic event
# --------------------------------------------------------------------------


def gate_from_reason(reason: str | None) -> str | None:
    """Which gate an old record's reason names. Records only (OMNI-208).

    Live results carry a typed verdict (:mod:`sis.verdict`); this reads rows
    and stored rejections written before them.
    """
    return verdict.legacy_gate(reason)


def error_reason(exc: BaseException, where: str | None = None) -> str:
    """The reason an exception inside a cycle is recorded under (OMNI-55). Pure.

    ``error: Type: message``, which :func:`gate_from_reason` reads as the gate
    ``error``. An exception that crossed a Ray actor arrives wrapped, and its
    text is a coloured remote traceback with the message at the far end, so
    the one that was raised is named, not the wrapper.
    """
    root = exc
    for _ in range(5):
        cause = getattr(root, "cause", None)
        if not isinstance(cause, BaseException):
            break
        root = cause
    text = " ".join(str(root).split())[:300]
    return f"error: {type(root).__name__}: {text}" + (f" ({where})" if where else "")


def event_from_cycle_result(
    result: dict[str, Any], *, cost_usd: float = 0.0,
    proposer: str = "stub", model: str | None = None,
    clock: Clock | None = None,
) -> EpisodicEvent:
    """Build an EpisodicEvent from an ``org.run_cycle`` result dict.

    *clock* defaults to the wall clock, so every existing caller is unchanged;
    pass one only when replaying (see :func:`_now`).
    """
    status = str(result.get("status", "unknown"))
    base = result.get("baseline_latency")
    cand = result.get("candidate_latency")
    improvement = (
        round((1 - cand / base) * 100, 1)
        if isinstance(base, int | float) and isinstance(cand, int | float) and base
        else None
    )
    reason = result.get("reason")
    gauntlet_passed = (
        True if status in ACCEPTED_OUTCOMES
        else False if status == "rolled_back" or status in NEUTRAL_STATUSES
        else None
    )
    raw_usage = result.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    return EpisodicEvent(
        # The cycle's own id when the driver gave it one, so a record made
        # about the same cycle (a retrain's start) carries it too (OMNI-255).
        cycle_id=_opt_str(result.get("cycle_id")) or EpisodicEvent.new_cycle_id(),
        ts=_now(clock),
        outcome=status,
        proposer=proposer,
        model=model,
        spec_id=_opt_str(result.get("spec_id")),
        story_id=_opt_str(result.get("story_id")),
        pr_id=_opt_str(result.get("pr_id")),
        candidate_sha=_opt_str(result.get("candidate_sha")),
        gauntlet_passed=gauntlet_passed,
        reject_gate=judged.gate if (judged := verdict.read(result)) else None,
        reject_reason=reason if isinstance(reason, str) else None,
        baseline_latency=base if isinstance(base, int | float) else None,
        candidate_latency=cand if isinstance(cand, int | float) else None,
        improvement_pct=improvement,
        cost_usd=cost_usd,
        contract=_opt_str(result.get("contract")),
        input_tokens=_opt_count(usage.get("input_tokens")),
        output_tokens=_opt_count(usage.get("output_tokens")),
        cache_creation_tokens=_opt_count(usage.get("cache_creation_tokens")),
        cache_read_tokens=_opt_count(usage.get("cache_read_tokens")),
        output_limit=_opt_count(usage.get("output_limit")),
        stop_reason=_opt_str(usage.get("stop_reason")),
        holdout_digest=_opt_str(result.get("holdout_digest")),
        baseline_sha=_opt_str(result.get("baseline_sha")),
        resubmitted=result.get("resubmitted") is True,
        gauntlet_seed=_opt_count(result.get("gauntlet_seed")),
        worst_miss=_opt_miss(result.get("worst_miss")),
        turns=_opt_count(usage.get("turns")),
        last_output_tokens=_opt_count(usage.get("last_output_tokens")),
        last_output_limit=_opt_count(usage.get("last_output_limit")),
        step_id=_opt_str(result.get("step_id")),
        slot=_opt_count(result.get("slot")),
        staged_weeks=_opt_str(result.get("staged_weeks")),
        operator=_opt_str(result.get("operator")),
        operator_reason=_opt_str(result.get("operator_reason")),
    )


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _opt_miss(value: Any) -> float | None:
    """A share of a value, or None for anything that is not one: finite and not negative."""
    ok = isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < math.inf
    return float(value) if ok else None


def _opt_count(value: Any) -> int | None:
    """A token count, or None for anything that is not a whole number."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None
