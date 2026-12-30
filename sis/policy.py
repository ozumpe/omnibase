"""sis.policy — what the self-improvement loop is allowed to change.

Every path the loop wants to modify is classified into one of three tiers, and
a change is authorised (pre-write) only if its tier permits it:

- **FORBIDDEN — guardrail / safety code.** NEVER modifiable by the loop, with
  **no override path** (not even human approval). If the rewriter could edit its
  own gauntlet, sandbox, spend brakes, secret handling, *contracts*, or *this
  policy*, the safety guarantees evaporate. This is the load-bearing invariant.
  Listed both as individual files (``GUARDRAIL_PATHS``) and as whole
  directories (``GUARDRAIL_DIRS``, for trees like ``specs/``).
- **STRICT — all other engine code.** Off-limits to the loop by default. Enabling
  it (``SIS_ALLOW_STRICT_CHANGES=1``) still requires, before the loop may even
  propose a change: a **justification** (a collected exception or an explicit
  human request) **and** human **approval** — plus it must pass every check.
- **SOFT — the designated optimisation target(s).** Meant to be changed and
  optimised. Must pass the checks; review is enforced downstream by QA + the
  mandatory human PR merge (the loop never merges to ``main``).

This module is itself in the FORBIDDEN set, so the loop cannot loosen its own
rules.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from enum import Enum

from sis import config
from sis.paths import PROJECT_ROOT


class ChangeTier(str, Enum):
    FORBIDDEN = "forbidden"
    STRICT = "strict"
    SOFT = "soft"


class Justification(str, Enum):
    NONE = "none"
    HUMAN_REQUEST = "human_request"
    EXCEPTION = "exception"


# Safety-critical code the loop must NEVER modify. Absolute — no override.
# Paths are repo-root-relative (posix).
GUARDRAIL_PATHS: tuple[str, ...] = (
    "sis/policy.py",          # this policy itself
    "sis/gauntlet.py",        # the validation moat + sandbox + timeout
    # What a refusal is (OMNI-208): which gates are neutral and which are the
    # harness's. A loop able to edit it could call every rejection neutral and
    # keep it off the breaker, or blame its failures on the sandbox.
    "sis/verdict.py",
    # What every comparing gate reduces candidate output to before `==` (H4):
    # a loop able to loosen it could return a value with its own __eq__ again.
    "sis/canonical.py",
    # The hot-deploy sandbox (OMNI-129): a candidate served here is judged by
    # what the host reads off the pipe, so a loop able to edit either side
    # could serve itself outside the sandbox, or forge what the host reads.
    "sis/sandbox_worker.py",
    "sis/sandbox_worker_main.py",
    "sis/develop_platform.py",
    # What those two judge with (OMNI-202, L74): the canary's verdict and its
    # percentiles, and where the exam's files are. A judge is only as strong
    # as the weakest module its verdict comes from.
    "sis/canary.py",
    "sis/metrics.py",
    "sis/paths.py",
    "sis/loadgen.py",         # the live traffic a Serve canary is judged on
    # The agent's own review of a finished feature (OMNI-131): a loop able to
    # edit its reviewer could approve itself, or drop the rules it applies.
    "sis/review.py",
    # Who may merge a verified feature into develop (OMNI-132): a loop able to
    # edit it could merge itself with the switch off, or into main.
    "sis/promotion.py",
    # The contract layer. This module's docstring has always named *contracts*
    # as FORBIDDEN, but the list only ever protected `specs/` — the exam's
    # content — and not the declarations that decide how it is marked. That gap
    # became load-bearing in OMNI-17: a contract now returns its own
    # `gate_profile()`, so a loop able to edit this file could return an empty
    # tuple and pass every candidate, on top of the pre-existing ability to set
    # `max_latency_ratio=1.0` or `diff_trials=1` and gut two gates.
    "sis/contract.py",
    "sis/backtest.py",        # fixture parsing + the in-sandbox backtest script
    # The proper scoring rules (OMNI-312): what a stochastic forecast scores and
    # when it beats its reference. A loop able to edit them could grade its own
    # distributions.
    "sis/scoring.py",
    # How many judgements a held-out fixture may give (OMNI-207, D5): a loop
    # able to edit the count could keep fitting the exam by selection.
    "sis/holdout.py",
    # When retraining stops as futile (OMNI-228): a loop able to edit it could
    # keep paying for retrains that cannot help.
    "sis/futility.py",
    "sis/invariant.py",       # the domain-law gate + its in-sandbox script
    "sis/slo.py",             # the latency-budget gate + its in-sandbox script
    # The only write path into specs/. It holds the approval gate that stands
    # between a drafted exam and the exam the implementer is judged against,
    # so a loop able to edit it could approve its own contract.
    "sis/contract_author.py",
    # Which signed re-draft of an approved fixture may enter specs/ without a
    # human's review (OMNI-215): a loop able to edit it could write its own exam.
    "sis/fixture_attestation.py",
    "sis/clock.py",           # event time: what a replayed gate believes "now" is
    # The Sensor port and the shape of a reading (OMNI-31): what the twin is
    # shown of the world. Real data is the evidence a promotion needs, so the
    # code that reads it is not the loop's to rewrite. Its adapters are below.
    "sis/ports.py",
    # The one door sensor data comes in through (OMNI-32): what is refused,
    # what counts as plausible, how outsiders' text is quoted. A loop able to
    # edit it could widen what it trusts.
    "sis/sensor_input.py",
    # How a real sensor's readings are captured and read back (OMNI-33, D12):
    # the format every fixture inherits, and the schedule-based known_at of
    # backfilled history. A loop able to edit it could shape what its own
    # models are later judged against.
    "sis/sensor_trace.py",
    # The event signal derived from a trace, and its own trace (OMNI-227): a
    # sensor like the others, so the loop may not shape what it is shown.
    "sis/events.py",
    # What a model is shown at each moment of a replay, and the fixtures built
    # from it (OMNI-35): a loop able to edit either could choose its own exam.
    "sis/replay.py",
    "sis/fixture_builder.py",
    # One new input column for a held-out fixture, its check, and the step
    # that picks and stages it (OMNI-325).
    "sis/fixture_columns.py",
    "sis/adoption.py",
    # The one way a candidate is judged on a staged column instead of specs/
    # (OMNI-350): a loop able to edit it could stage an exam of its own.
    "sis/staged_exam.py",
    # When a cycle sits that staged exam, and which held model it brings (OMNI-367).
    "sis/staged_cycle.py",
    # The training split's validation tail: what the proposer may not see,
    # and the screen before a holdout judgement (OMNI-325).
    "sis/pretest.py",
    # What a candidate may remember of the exam, and which weeks count (OMNI-226).
    "sis/memorised.py",
    # Which discovered data sources a human approved, and the check that a
    # source's licence still reads as approved (OMNI-323). A loop able to edit
    # it could approve its own inputs. The approved list itself is
    # specs/sensor_sources.json, under specs/ below.
    "sis/sensor_sources.py",
    # Which scenario generator drives a twin (OMNI-34): the pinned one in
    # specs/, never the SOFT working copy. A loop able to point it elsewhere
    # would generate the inputs it is graded on (D7).
    "sis/scenarios.py",
    # How a predictor is shown a replay and how its error is computed
    # (OMNI-36): a loop able to edit it could grade its own forecasts.
    "sis/prediction_error.py",
    # Which actors of the world are modelled, their targets and their own
    # thresholds (OMNI-356): they decide what LLM budget is spent on and when,
    # so a loop able to edit them could start its own cycles, or stop them.
    "sis/modelled_actors.py",
    "sis/cost.py",            # spend accounting that feeds the brakes
    # The brakes themselves (OMNI-87): which brake trips, how much a failed
    # cycle adds to the streak, whether an attempt fits the hard cap. A loop
    # able to edit them could weaken the breaker that stops it. The CEO actor
    # that holds the state (sis/roles.py) stays STRICT; the thresholds are
    # forbidden_ keys in config.yml, which only a human edits.
    "sis/brakes.py",
    # How a parallel step divides its spend and when it stops judging
    # (OMNI-353): a loop able to edit it could give itself more of both.
    "sis/parallel.py",
    # What each modelled actor may spend while another has work, and whose cycle
    # runs next (OMNI-358): a loop able to edit it could starve one of them.
    "sis/budget_share.py",
    # Which merged version a rollback puts back, and which one is refused from
    # then on (OMNI-359): a loop able to edit it could bring a model back that a
    # person took out.
    "sis/rollback.py",
    # The LLM boundary (OMNI-275, OMNI-278): fail-closed billing on lost calls,
    # API-key handling, outbound HTTP transport, and reviewer client wiring.
    "sis/llm.py",
    # What is stripped from the record of every prompt and answer (OMNI-346):
    # a loop able to edit it could write a credential into the uploaded log.
    "sis/llm_log.py",
    # The door to the public landing page (OMNI-229): what of the engine's
    # records anyone on the web may read. A loop able to edit it could publish
    # its exam's numbers or a licensed value.
    "sis/site_export.py",
    # The proposer's workbench (OMNI-206): what model-written code may read
    # (the training split, never the held-out episodes) and what one
    # proposal may spend. A loop able to edit it could mount its own exam.
    "sis/workbench.py",
    "sis/settings.py",        # secret loading + masking
    "sis/adapters.py",        # RequiresHumanApproval guardrails (in-memory)
    "sis/adapters_real.py",   # RequiresHumanApproval guardrails (real)
    "sis/serve_cloud.py",     # same guardrail, plus the green-replica env scrub
    # What a Serve replica runs and with which environment (OMNI-243): the env
    # scrub, the sandbox settings a replica forwards to its worker, and the
    # CanaryRouter, the only place a live paired sample is recorded.
    "sis/serving.py",
    # The configuration schema and the file it renders. Every knob above is
    # reachable from here — the sandbox mode, the spend brakes, this module's
    # own target list — so a loop able to write either one could widen the SOFT
    # tier to include the gauntlet, or set the budget to infinity, without
    # touching a single guardrail *module*. The per-key `forbidden_`/`strict_`/
    # `soft_` prefixes in config.yml are about what a **human** may edit in the
    # operator UI; they grant the loop nothing, because the loop is stopped here.
    "sis/config.py",
    "config.yml",
    "Dockerfile.gauntlet",    # the sandbox image
    "gauntlet-requirements.txt",  # the image's pinned gate tools (OMNI-83)
)

# Whole *directories* the loop must never write, matched by path prefix.
# Separate from GUARDRAIL_PATHS because a contract is a tree — oracle module,
# acceptance tests, fixtures — whose filenames aren't known when this list is
# written, so enumerating them one by one is a guarantee that silently decays
# every time a contract gains a file.
GUARDRAIL_DIRS: tuple[str, ...] = (
    # The contract space: the reference oracle, the benchmark inputs, and the
    # acceptance tests a candidate must satisfy. The implementer must not be
    # able to edit its own exam — the direct generalization of "the reference
    # oracle must not live in the loop-mutable target". See
    # docs/CLASS2_CONTRACT.md.
    "specs",
)

_GUARDRAIL_PATHS_FOLDED: frozenset[str] = frozenset(p.casefold() for p in GUARDRAIL_PATHS)

# The designated optimisation target(s) — the SOFT tier. Re-exported from
# sis.config, which declares it alongside the `policy.target_paths` key that
# overrides it, so the default and its override cannot drift apart. Both modules
# are FORBIDDEN, so moving the constant changes nothing about who may edit it.
DEFAULT_TARGET_PATHS: tuple[str, ...] = config.DEFAULT_TARGET_PATHS


def target_paths() -> tuple[str, ...]:
    """The SOFT-tier optimisation targets.

    Configurable (``policy.forbidden_target_paths`` / ``SIS_TARGET_PATHS``) so
    widening what the loop may optimise is a deliberate, reviewed change.
    Guardrail paths always win over this list (see :func:`classify`), so a
    target can never silently overlap safety code even if mis-configured.
    """
    paths: tuple[str, ...] = config.get("policy.target_paths")
    return paths or DEFAULT_TARGET_PATHS


@dataclass(frozen=True)
class TierPolicy:
    tier: ChangeTier
    loop_may_modify: bool      # may the loop modify this tier at all?
    must_pass_checks: bool     # full gauntlet must pass
    must_be_reviewed: bool     # QA + human merge (enforced downstream)
    must_be_approved: bool     # explicit human approval before the loop proposes
    must_be_justified: bool    # justified by an exception or a human request


_POLICIES: dict[ChangeTier, TierPolicy] = {
    ChangeTier.FORBIDDEN: TierPolicy(
        ChangeTier.FORBIDDEN, loop_may_modify=False,
        must_pass_checks=True, must_be_reviewed=True,
        must_be_approved=True, must_be_justified=True,
    ),
    ChangeTier.STRICT: TierPolicy(
        ChangeTier.STRICT, loop_may_modify=False,  # off-limits unless explicitly enabled
        must_pass_checks=True, must_be_reviewed=True,
        must_be_approved=True, must_be_justified=True,
    ),
    ChangeTier.SOFT: TierPolicy(
        ChangeTier.SOFT, loop_may_modify=True,
        must_pass_checks=True, must_be_reviewed=True,
        must_be_approved=False, must_be_justified=False,
    ),
}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    tier: ChangeTier
    reason: str


def _strict_enabled() -> bool:
    enabled: bool = config.get("policy.allow_strict_changes")
    return enabled


def _inside_repo(path: str | pathlib.Path) -> str | None:
    """Repo-root-relative posix path, or ``None`` if *path* resolves outside ``PROJECT_ROOT``.

    A *relative* path is resolved against ``PROJECT_ROOT``, not the process's
    cwd. Every tier list here is repo-root-relative, and the loop spawns
    subprocesses with their own cwd (see ``sis.paths``), so resolving against
    cwd would make a path's tier depend on where the interpreter happened to be
    started — and would let ``runtime/../specs/x.py`` slip past the contract
    guardrail whenever cwd wasn't the repo root.
    """
    candidate = pathlib.Path(path)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    try:
        return candidate.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _rel(path: str | pathlib.Path) -> str:
    """Repo-root-relative posix path; falls back to a cleaned string."""
    if (rel := _inside_repo(path)) is not None:
        return rel
    # Strip a leading "./" *prefix* — not `.`/`/` *characters*, which
    # lstrip("./") does (mangling e.g. "../x" → "x", ".github/x" → "github/x").
    return str(path).replace("\\", "/").removeprefix("./")


def _under_guardrail_dir(rel: str) -> bool:
    """Is *rel* (case-folded) inside (or equal to) a GUARDRAIL_DIRS directory?

    Compares whole path segments, never a bare string prefix: ``"specs"`` must
    protect ``specs/x.py`` without also swallowing an unrelated ``specs_draft/``
    or ``specstest.py``, which ``str.startswith("specs")`` would.
    """
    for guarded in GUARDRAIL_DIRS:
        head = guarded.rstrip("/").casefold()
        if rel == head or rel.startswith(f"{head}/"):
            return True
    return False


def classify(path: str | pathlib.Path) -> ChangeTier:
    """Classify a path into its change tier."""
    rel = _inside_repo(path)
    if rel is None:
        # Anything outside the repository is never STRICT or SOFT (OMNI-262).
        return ChangeTier.FORBIDDEN
    # Guardrail precedence is absolute: a path that is both listed as a target
    # AND is guardrail code is still FORBIDDEN. Guardrails are matched in any
    # case: on a case-insensitive filesystem `SIS/policy.py` is this file, and
    # `resolve()` keeps the case it was given (L18, OMNI-67). A target is
    # matched exactly, so a different spelling of one is STRICT; both fail closed.
    folded = rel.casefold()
    if folded in _GUARDRAIL_PATHS_FOLDED or _under_guardrail_dir(folded):
        return ChangeTier.FORBIDDEN
    if rel in target_paths():
        return ChangeTier.SOFT
    return ChangeTier.STRICT


def policy_for(tier: ChangeTier) -> TierPolicy:
    return _POLICIES[tier]


def authorize_change(
    path: str | pathlib.Path,
    *,
    checks_passed: bool,
    approved: bool = False,
    justification: Justification = Justification.NONE,
) -> Decision:
    """Pre-write authorization: may the loop write this path with this evidence?

    Review (``must_be_reviewed``) is *not* gated here — it is enforced downstream
    by QA + the mandatory human PR merge. This function gates the decision the
    loop makes *before* proposing/writing a change.
    """
    tier = classify(path)
    policy = _POLICIES[tier]

    if tier is ChangeTier.FORBIDDEN:
        return Decision(False, tier, "guardrail code is never modifiable by the loop (no override)")

    may_modify = policy.loop_may_modify or (tier is ChangeTier.STRICT and _strict_enabled())
    if not may_modify:
        return Decision(
            False, tier,
            f"{tier.value} code is off-limits to the loop "
            "(set SIS_ALLOW_STRICT_CHANGES=1 to enable, under strict constraints)",
        )

    unmet: list[str] = []
    if policy.must_pass_checks and not checks_passed:
        unmet.append("must pass all checks")
    if policy.must_be_approved and not approved:
        unmet.append("must be human-approved")
    if policy.must_be_justified and justification is Justification.NONE:
        unmet.append("must be justified by an exception or a human request")
    if unmet:
        return Decision(False, tier, "; ".join(unmet))

    return Decision(True, tier, f"{tier.value} change authorised")
