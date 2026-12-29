"""sis.brakes — the decision logic of the CEO's spend brakes and circuit breaker.

Pure functions and the brake configuration, nothing else: which brake trips
(:func:`evaluate_brakes`), how much a failed cycle adds to the streak
(:func:`failure_weight`, :func:`streak_after`), whether an attempt fits the
hard cap (:func:`within_budget`), and the fail-closed state a CEO boots with
when its saved state cannot be read.

FORBIDDEN (``sis.policy.GUARDRAIL_PATHS``, OMNI-87): a loop able to edit these
could weaken the breaker that stops it. The CEO actor in ``sis/roles.py`` only
holds the state and calls in here; it stays STRICT. The thresholds themselves
are ``brakes.*`` keys in ``sis/config.py`` / ``config.yml``, both FORBIDDEN to
the loop and ``forbidden_`` in the operator UI, so only a human edits them
(by hand, env or CLI).
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sis import config

# CEO spend-brake defaults, read off the config schema rather than restated here.
# They were previously literals in this module *and* the documented defaults in
# the README — the drift that OMNI-27 exists to end. One declaration in
# sis/config.py now feeds CEO.__init__, ceo_config_from_env, config.yml, and the
# --brakes-* flags, so a configured run and a default run cannot disagree.
DEFAULT_BUDGET_USD: float = config.key_for("brakes.budget_usd").default
DEFAULT_BREAKER_THRESHOLD: int = config.key_for("brakes.breaker_threshold").default
DEFAULT_MAX_COST_PER_ACCEPTED_USD: float = config.key_for(
    "brakes.max_cost_per_accepted_usd").default
DEFAULT_SLO_MIN_SPEND_USD: float = config.key_for("brakes.slo_min_spend_usd").default
DEFAULT_SLO_FAILURE_WEIGHT: float = config.key_for("brakes.slo_failure_weight").default


@dataclass(frozen=True)
class CEOConfig:
    """The CEO's spend brakes — the hard cap and the two SLO thresholds."""

    budget_usd: float = DEFAULT_BUDGET_USD
    breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD
    max_cost_per_accepted_usd: float = DEFAULT_MAX_COST_PER_ACCEPTED_USD
    slo_min_spend_usd: float = DEFAULT_SLO_MIN_SPEND_USD
    slo_failure_weight: float = DEFAULT_SLO_FAILURE_WEIGHT

    def __post_init__(self) -> None:
        check_slo_failure_weight(self.slo_failure_weight)


def check_slo_failure_weight(weight: float) -> float:
    """Reject a weight outside (0, 1]. Pure.

    The config schema already refuses zero and negatives; the upper bound lives
    here because it is a property of the breaker, not of number parsing. Above
    1.0 a correct-but-slow cycle would count for *more* than a wrong one, which
    inverts the whole point of weighing them differently. Zero is refused for
    the opposite reason: it would silently switch SLO failures off.
    """
    if not 0.0 < weight <= 1.0:
        raise ValueError(
            f"brakes.slo_failure_weight must be in (0, 1], got {weight} — 1.0 counts an "
            "over-budget cycle like a wrong one; smaller values count it for less"
        )
    return weight


def failure_weight(reject_gate: str | None, *, slo_failure_weight: float) -> float:
    """How much one failed cycle adds to the consecutive-failure streak. Pure.

    Only a correct-but-over-budget rejection (``slo``) is discounted. Everything
    else — including ``slo_error``, a candidate that *raised* on the SLO
    workload, which is a wrong answer rather than a slow one — counts in full.

    ``harness`` (a broken sandbox, OMNI-37) also counts in full, deliberately.
    A broken sandbox fails *every* cycle, and each one spends on a proposal
    first, so the breaker stopping the loop after N of them is the right
    outcome. What OMNI-37 fixed is the attribution — the bug says the
    infrastructure failed, not the candidate — not whether it counts.
    """
    return slo_failure_weight if reject_gate == "slo" else 1.0


def ceo_config_from_env(env: Mapping[str, str] | None = None) -> CEOConfig:
    """Build the CEO's spend brakes from configuration (pure — unit-testable).

    Lets a run set a deliberately tiny budget without editing source
    (KNOWN_ISSUES.md M5), now through the whole precedence chain rather than the
    environment alone: ``--brakes-budget-usd`` > ``SIS_BUDGET_USD`` >
    ``config.yml``'s ``brakes.forbidden_budget_usd`` > the built-in default. An
    unparseable or negative value raises rather than falling back — a typo'd
    ``0.1O`` that quietly became $5 would defeat the whole point of the gate.

    Keeps its *env mapping* parameter because that is what makes it unit-testable
    without touching the process environment; the mapping is threaded into
    :func:`sis.config.resolve` as that layer.
    """
    cfg = config.config(env=env).brakes
    return CEOConfig(
        budget_usd=cfg.budget_usd,
        breaker_threshold=cfg.breaker_threshold,
        max_cost_per_accepted_usd=cfg.max_cost_per_accepted_usd,
        slo_min_spend_usd=cfg.slo_min_spend_usd,
        slo_failure_weight=cfg.slo_failure_weight,
    )


# Tolerance for comparing the weighted failure streak with its threshold.
_STREAK_EPSILON = 1e-9


def evaluate_brakes(
    *,
    spent: float,
    budget: float,
    consecutive_failures: float,
    threshold: int,
    accepted: int,
    max_cost_per_accepted: float,
    slo_min_spend: float,
) -> str | None:
    """Return the name of the tripped brake, or None. Pure — easy to unit-test.

    Order is intentional: the hard spend cap dominates, then the regression
    breaker, then the economics SLO (only judged once real money is spent).

    *consecutive_failures* is a weighted streak (OMNI-24): a correct-but-over-
    budget cycle adds ``brakes.slo_failure_weight`` rather than 1, so it may be
    fractional. It is compared with a small tolerance: a weight like 0.1 summed
    ten times is 0.9999999999999999 in binary floating point, and a breaker
    that never reaches its threshold because of rounding is a breaker that
    never trips.
    """
    if spent > budget:
        return "hard spend cap exceeded"
    if consecutive_failures + _STREAK_EPSILON >= threshold:
        return "consecutive failure threshold"
    cost_per_accepted = spent / accepted if accepted else float("inf")
    if spent >= slo_min_spend and cost_per_accepted > max_cost_per_accepted:
        return "cost-per-accepted-improvement SLO breached"
    return None


def brake_persistence_problem(
    store: str, proposer_backend: str, adapters_mode: str
) -> str | None:
    """Why this configuration may not run with ephemeral brakes, or None. Pure.

    OMNI-61, decided 2026-09-26: ``episodic.store = none`` is refused only when
    the brakes protect something. With ``none``, every ``python main.py``
    rehydrates nothing and starts at ``spent=0`` — repeated runs have no spend
    cap at all — and the episodic log reconciled against the provider's bill is
    discarded too. That matters when a real proposer spends money or real
    adapters touch real systems; with the stub and in-memory adapters (the
    default run and the whole test suite) nothing is spent and nothing leaves
    the process, so per-process brakes cost nothing.

    No override flag, deliberately unlike M1: ``jsonl`` writes to the gitignored
    ``runtime/``, so the safe alternative costs nothing, and an override on a
    spend guardrail would be a permanent off-switch.
    """
    if store != "none" or (proposer_backend == "stub" and adapters_mode != "real"):
        return None
    return (
        f"episodic.store=none with proposer.backend={proposer_backend!r} and "
        f"adapters.mode={adapters_mode!r}: brake state would be per-process, so "
        "every restart starts at spent=0 (no durable spend cap), and the episodic "
        "log that reconciles spend against the bill is discarded (no audit trail). "
        "Use episodic.store=jsonl (the default; it writes to the gitignored runtime/)."
    )


def ensure_brake_persistence() -> None:
    """Raise if the configured store cannot back the brakes (see above)."""
    problem = brake_persistence_problem(
        str(config.get("episodic.store")), str(config.get("proposer.backend")),
        str(config.get("adapters.mode")))
    if problem:
        raise RuntimeError(problem)


def unreadable_brake_state(detail: str) -> dict[str, Any]:
    """The state a CEO boots with when its persisted state cannot be read. Pure.

    Fails closed (OMNI-61): the breaker is open and says why. Spend is unknown,
    not zero — so no cycle runs until a human has looked, repaired or moved the
    file aside, and reset the breaker on purpose (``python -m sis.admin
    reset-breaker``). The store refuses to overwrite the unreadable file, so the
    evidence survives until then.
    """
    return {
        "tripped": True,
        "trip_reason": (
            f"brake state unreadable ({detail}); spend and failure streak are unknown. "
            "Inspect it, repair it or move it aside, then run "
            "`python -m sis.admin reset-breaker`."
        ),
    }


def streak_after(
    streak: float, *, success: bool, reject_gate: str | None, slo_failure_weight: float,
) -> float:
    """The consecutive-failure streak after one cycle's outcome. Pure.

    An accepted cycle resets it; a failed one adds :func:`failure_weight`.
    """
    if success:
        return 0.0
    return streak + failure_weight(reject_gate, slo_failure_weight=slo_failure_weight)


def settle_saved(snapshot: Mapping[str, Any], cfg: CEOConfig) -> dict[str, Any]:
    """Saved CEO state with a reservation no cycle reported on settled. Pure.

    What ``CEO._settle_unknown_outcome`` does to the same state when a CEO
    boots from it: the reservation is counted as spent and the cycle as a
    failure, and either may trip a brake. ``sis.admin`` reads and changes
    saved state with no CEO running, so it settles first: otherwise its status
    shows less spend than the next CEO will, and a reset it saves is undone
    by the charge that CEO makes on boot. State with nothing reserved comes
    back unchanged, unless a step's end was lost (``unsettled``, OMNI-353):
    then only its brakes are still to be evaluated.
    """
    after = dict(snapshot)
    reserved = float(after.get("reserved_usd") or 0.0)
    unsettled = after.pop("unsettled", False)
    if not reserved and not unsettled:
        return after
    after["spent_usd"] = float(after.get("spent_usd", 0.0)) + reserved
    after["reserved_usd"] = 0.0
    after["consecutive_failures"] = float(after.get("consecutive_failures", 0.0))
    if reserved:
        after["consecutive_failures"] = streak_after(
            after["consecutive_failures"], success=False, reject_gate=None,
            slo_failure_weight=cfg.slo_failure_weight)
    version = after.get("version")
    if type(version) is int:
        after["version"] = version + 1
    reason = evaluate_brakes(
        spent=after["spent_usd"], budget=cfg.budget_usd,
        consecutive_failures=after["consecutive_failures"], threshold=cfg.breaker_threshold,
        accepted=int(after.get("accepted", 0)),
        max_cost_per_accepted=cfg.max_cost_per_accepted_usd, slo_min_spend=cfg.slo_min_spend_usd)
    if reason and not after.get("tripped"):
        after.update(tripped=True, trip_reason=reason)
    return after


def reserve_saved(snapshot: Mapping[str, Any] | None, estimate: float,
                  cfg: CEOConfig) -> dict[str, Any] | None:
    """Saved CEO state with *estimate* reserved for work outside a cycle, or None. Pure.

    For spend no cycle makes, such as a sensor research run (OMNI-323): it
    counts against the same hard cap as the loop's. None when the breaker is
    open or the estimate does not fit the cap. A reservation no outcome ever
    replaced is settled first, as a booting CEO would (:func:`settle_saved`).
    No saved state is a fresh lineage at zero spend. A paused loop spends
    nothing here either, and an amount that is not a finite, non-negative
    number is refused.
    """
    if not _amount(estimate):
        return None
    fresh = {"spent_usd": 0.0, "consecutive_failures": 0.0, "accepted": 0, "version": 0,
             "lineage": uuid.uuid4().hex}
    after = settle_saved(snapshot or fresh, cfg)
    after.setdefault("lineage", fresh["lineage"])
    if type(after.get("version")) is not int:
        after["version"] = 0
    if after.get("tripped") or after.get("paused") or not within_budget(
            spent=float(after.get("spent_usd", 0.0)), reserved=0.0, estimate=estimate,
            budget=cfg.budget_usd):
        return None
    after["reserved_usd"] = float(estimate)
    if type(after.get("version")) is int:
        after["version"] += 1
    return after


def charge_saved(snapshot: Mapping[str, Any], spent: float, cfg: CEOConfig) -> dict[str, Any]:
    """Saved CEO state with *spent* charged and the reservation released. Pure.

    The outcome of :func:`reserve_saved`'s work: spend, not a cycle, so the
    failure streak and the accepted count are untouched; the hard cap may trip.
    An amount that is not a finite, non-negative number raises: spend that
    cannot be counted is never counted as a refund or as nothing.
    """
    if not _amount(spent):
        raise ValueError(f"spend must be a finite amount of at least 0, got {spent!r}")
    after = dict(snapshot)
    after["spent_usd"] = float(after.get("spent_usd", 0.0)) + float(spent)
    after["reserved_usd"] = 0.0
    if type(after.get("version")) is int:
        after["version"] += 1
    reason = evaluate_brakes(
        spent=after["spent_usd"], budget=cfg.budget_usd,
        consecutive_failures=float(after.get("consecutive_failures", 0.0)),
        threshold=cfg.breaker_threshold, accepted=int(after.get("accepted", 0)),
        max_cost_per_accepted=cfg.max_cost_per_accepted_usd, slo_min_spend=cfg.slo_min_spend_usd)
    if reason == "hard spend cap exceeded" and not after.get("tripped"):
        after.update(tripped=True, trip_reason=reason)
    return after


def _amount(value: object) -> bool:
    """A finite, non-negative number that is not a bool. Pure."""
    return (not isinstance(value, bool) and isinstance(value, int | float)
            and math.isfinite(value) and value >= 0)


def within_budget(*, spent: float, reserved: float, estimate: float, budget: float) -> bool:
    """May an attempt estimated at *estimate* start under the hard cap? Pure.

    An outstanding reservation counts as spent until an outcome replaces it
    (OMNI-157), so two attempts can never each fit the cap on their own.
    """
    return spent + reserved + estimate <= budget
