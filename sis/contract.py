"""sis.contract — what "correct" and "better" mean, per target.

The gauntlet used to answer both questions with `sum_of_divisors` baked into its
benchmark script: the reference implementation, the random-input domain, and the
fixed workload were all literals inside an f-string. That made
``SIS_TARGET_PATHS`` illusory — any other target failed the benchmark gate — and
it is [L5](../docs/KNOWN_ISSUES.md).

A contract moves those decisions out of the engine and next to the target, split
in two on purpose:

- **Declarative data** (this module): which function is under optimisation,
  where the target lives, how much faster a candidate has to be.
- **A trusted oracle module** (``specs/<name>/oracle.py``): the reference
  implementation, the benchmark inputs, and the random-input generator. These
  have to be *code*, because they run inside the sandbox alongside the untrusted
  candidate — so they are a module the gauntlet copies in, not strings the
  engine interpolates.

Everything under ``specs/`` is POLICY-FORBIDDEN (``sis.policy.GUARDRAIL_DIRS``),
so the implementer cannot edit its own exam. That separation is the anti-gaming
property, made structural rather than incidental.
"""

from __future__ import annotations

import datetime
import importlib.util
import math
import sys
import types
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from sis import scoring
from sis.backtest import (
    DEFAULT_SAMPLED_RUNS,
    TRAINING_FILE,
    Backtest,
    BacktestSkill,
    ShockWeighting,
    TailBudget,
    TrainingSplit,
    check_sampled_runs,
    check_skill,
    check_training,
    holdout,
    load_training,
    private_backtests,
    public_backtests,
)
from sis.invariant import DEFAULT_INVARIANT_EXAMPLES, Invariant, ScenarioBound
from sis.paths import PROJECT_ROOT
from sis.scoring import MIN_QUESTIONS as MIN_STOCHASTIC_HOLDOUT
from sis.scoring import Bound, CalibrationCheck, attainable_coverage
from sis.slo import DomainSLO


class Determinism(str, Enum):
    """Whether a contract's entry point returns a value or a distribution.

    **An axis, not a task class.** The tempting move is to call a stochastic
    target "Class 3", after optimisation (Class 1) and feature construction
    (Class 2). That is a category error: Classes 1 and 2 differ by *what the
    task is*, while determinism differs by *what the output is*, and it crosses
    both. A slow Monte Carlo simulation someone wants sped up is unambiguously a
    Class-1 optimisation and unambiguously stochastic — a linear 1→2→3 ladder
    has nowhere to put it. See docs/OMNITRACK_VISION.md E2.

    Consequences, and the reason this is one field rather than a hierarchy:

    - **The default is DETERMINISTIC and a contract that says nothing stays
      that way, permanently.** There is no ladder to climb and nothing to opt
      out of.
    - **The gate profile does not branch on this.** Only the *comparator*
      inside a gate does (``Backtest.compare``): a deterministic contract names
      ``within_tolerance`` and compares values, a stochastic one names a proper
      scoring rule and compares distributions. Same gates, same fixtures.
    - The one structural difference is the seed requirement below, enforced by
      the interface gate.
    """

    DETERMINISTIC = "deterministic"
    STOCHASTIC = "stochastic"


class GateName(str, Enum):
    """The gates a contract can ask for, in the order they are cheapest to run.

    The *contract* selects the profile; :mod:`sis.gauntlet` owns every
    implementation. That split is deliberate: gate code is guardrail code and
    stays in one FORBIDDEN file, while which gates apply is a property of the
    target and belongs next to it.
    """

    AST = "ast"
    # How many numbers a module judged on held-out history carries (OMNI-226,
    # sis.memorised): a table of remembered prices is not a model.
    EMBEDDED_DATA = "embedded_data"
    NOOP = "noop"
    MYPY = "mypy"
    INTERFACE = "interface"
    ACCEPTANCE = "acceptance"
    INVARIANT = "invariant"
    # The validation tail of the training split (OMNI-325, sis.pretest): a
    # screen before a held-out judgement is spent.
    PRETEST = "pretest"
    BACKTEST = "backtest"
    DIFFERENTIAL_BENCHMARK = "differential_benchmark"
    # A latency *budget*, not a correctness gate (OMNI-24, sis.slo). Last in any
    # profile that asks for it: only a candidate that is already correct is
    # worth timing.
    SLO = "slo"


def check_holdout_budget(limit: int | None, *, contract: str) -> None:
    """Refuse a holdout budget that is not a positive whole number, at declaration."""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError(f"contract {contract!r}: holdout_budget must be a whole number of "
                         f"at least 1, or None for brakes.holdout_budget; got {limit!r}")


def check_horizon(spec: FeatureContract, *, contract: str) -> None:
    """Refuse a forecast horizon the held-out episodes cannot judge, at declaration (OMNI-360).

    Above one week neighbouring questions overlap. So a skill check then needs
    an interval (the means alone cannot say how much the overlap is worth),
    enough held-out episodes for it, and episodes in time order, each named for
    the week it asks about. At one week nothing is asked.
    """
    try:
        scoring.check_horizon(spec.horizon_weeks)
    except ValueError as exc:
        raise ValueError(f"contract {contract!r}: {exc}") from None
    if spec.horizon_weeks == 1 or spec.skill is None:
        return
    if spec.determinism is not Determinism.STOCHASTIC and spec.skill.confidence is None:
        raise ValueError(f"contract {contract!r}: its questions overlap ({spec.horizon_weeks} "
                         "weeks ahead, asked every week), so its skill check needs a "
                         "confidence")
    held = holdout(spec.backtests)
    need = scoring.min_questions(spec.horizon_weeks)
    if len(held) < need:
        raise ValueError(f"contract {contract!r}: a forecast {spec.horizon_weeks} weeks ahead "
                         f"needs at least {need} held-out episodes, got {len(held)}")
    inflation = scoring.coverage_inflation(spec.horizon_weeks)
    if spec.determinism is Determinism.STOCHASTIC \
            and len(held) / inflation < spec.calibration.min_questions:
        raise ValueError(f"contract {contract!r}: {len(held)} overlapping held-out episodes count "
                         f"as {len(held) / inflation:.0f}, and calibration needs at least "
                         f"{spec.calibration.min_questions}")
    try:
        weeks = [datetime.date.fromisoformat(b.name) for b in held]
    except ValueError:
        raise ValueError(f"contract {contract!r}: held-out episodes that overlap are named "
                         "for their week, so their order can be checked") from None
    if any(b <= a for a, b in zip(weeks, weeks[1:], strict=False)):
        raise ValueError(f"contract {contract!r}: held-out episodes that overlap must be "
                         "declared in time order")


def check_shocks(shocks: ShockWeighting | None, spec: FeatureContract, *,
                 contract: str) -> None:
    """Refuse shock weighting that could not be applied, at declaration (OMNI-320).

    It weighs a stochastic contract's skill comparison, so it needs one; its
    threshold is fitted on the training split, so it needs that too; and its
    context function lives in the oracle.
    """
    if shocks is None:
        return
    if spec.determinism is not Determinism.STOCHASTIC or spec.skill is None:
        raise ValueError(f"contract {contract!r}: shock weighting weighs a stochastic "
                         "contract's skill comparison, and this contract has none")
    if spec.training is None:
        raise ValueError(f"contract {contract!r}: a shock threshold is fitted on the "
                         "training split, and this contract declares none")
    if spec.oracle_path is None:
        raise ValueError(f"contract {contract!r}: shock context {shocks.context!r} is "
                         "resolved in the contract's oracle, but it has none")


def check_stochastic(spec: Contract, *, contract: str) -> None:
    """Refuse a stochastic contract its held-out split cannot judge, at declaration.

    With held-out episodes it must name a skill check, because a calibrated
    model that always forecasts climatology is useless (OMNI-314, §3 E2), and
    hold at least ``calibration.min_questions`` of them, because with fewer a
    coverage band passes by chance. A deterministic contract is not touched.
    """
    if spec.determinism is not Determinism.STOCHASTIC:
        return
    held = holdout(spec.backtests)
    if not held:
        return
    if spec.skill is None:
        raise ValueError(f"contract {contract!r}: a stochastic contract judged on held-out "
                         "episodes needs a skill check; calibration alone passes a model "
                         "that always forecasts climatology")
    if len(held) < spec.calibration.min_questions:
        raise ValueError(f"contract {contract!r}: calibration needs at least "
                         f"{spec.calibration.min_questions} held-out episodes, got "
                         f"{len(held)}; with fewer it would pass by chance")
    for level in spec.calibration.levels:
        coverage = attainable_coverage(spec.sampled_runs, level)
        if coverage >= 1.0:
            need = max(1, math.floor(level / (1.0 - level)))
            while attainable_coverage(need, level) >= 1.0:
                need += 1
            raise ValueError(
                f"contract {contract!r}: sampled_runs={spec.sampled_runs} cannot resolve "
                f"calibration level {level:g} (need at least {need} samples so an outcome "
                "outside all samples falls outside that central interval)"
            )
        if coverage <= 0.0:
            raise ValueError(
                f"contract {contract!r}: sampled_runs={spec.sampled_runs} cannot resolve "
                f"calibration level {level:g} (no rank falls inside that central interval)"
            )


def check_bounds(spec: Contract, *, contract: str) -> None:
    """Refuse scenario bounds a contract could promote on, at declaration (OMNI-315).

    A bound is about a distribution, so the contract is stochastic. Scenarios
    can only refute (D4): a contract with bounds must also be judged on held-out
    history, so passing them never promotes a candidate on its own.
    """
    if not spec.bounds:
        return
    if spec.determinism is not Determinism.STOCHASTIC:
        raise ValueError(f"contract {contract!r}: scenario bounds are on a sampled "
                         "forecast, and this contract is deterministic")
    if spec.skill is None:
        raise ValueError(f"contract {contract!r}: scenario bounds can only refute a "
                         "candidate (D4); a contract with them also needs a held-out "
                         "skill check")
    names = [b.name for b in spec.bounds]
    if len(names) != len(set(names)):
        raise ValueError(f"contract {contract!r} has duplicate scenario bound names")


class Contract(Protocol):
    """What the gauntlet needs from a contract, regardless of its class.

    Not ``runtime_checkable``: it carries data members, and an ``isinstance``
    check against those is both unsupported and beside the point — this exists
    so ``validate()`` can be written once against a shape, not so anything can
    interrogate a contract at runtime.
    """

    # Read-only properties, not bare attributes: a Protocol member declared as
    # a plain attribute is a *settable* variable, which a frozen dataclass can
    # never satisfy. Every contract is frozen, so every member here is a
    # property — mypy is right to insist, and the alternative (unfreezing the
    # contracts) would make the exam mutable at runtime.
    @property
    def name(self) -> str:
        """Identifier used in reject reasons and the episodic log."""
        ...

    @property
    def determinism(self) -> Determinism:
        """Whether the entry point returns a value or a distribution."""
        ...

    @property
    def sampled_runs(self) -> int:
        """Samples per question for a stochastic contract (OMNI-313); unused otherwise."""
        ...

    @property
    def calibration(self) -> CalibrationCheck:
        """How a stochastic contract's held-out coverage is judged (OMNI-314)."""
        ...

    @property
    def backtests(self) -> tuple[Backtest, ...]:
        """Recorded episodes the candidate must reproduce."""
        ...

    @property
    def skill(self) -> BacktestSkill | None:
        """A baseline the candidate must beat on the held-out backtests, or None."""
        ...

    @property
    def holdout_budget(self) -> int | None:
        """Candidates the held-out backtests may judge, or None for the config default."""
        ...

    @property
    def holdout_count_repeats(self) -> bool | None:
        """Whether a repeat judgement counts again, or None for the config default."""
        ...

    @property
    def invariants(self) -> tuple[Invariant, ...]:
        """Domain laws the candidate must obey on generated inputs."""
        ...

    @property
    def invariant_examples(self) -> int:
        """How many generated examples per invariant."""
        ...

    @property
    def bounds(self) -> tuple[ScenarioBound, ...]:
        """Scenarios with expected bounds on a stochastic forecast (OMNI-315)."""
        ...

    def gate_profile(self) -> tuple[GateName, ...]:
        """Which gates run, cheapest first."""
        ...

    @property
    def slo(self) -> DomainSLO | None:
        """The spec's latency budget, or None when it declares none."""
        ...

    @property
    def entry(self) -> str:
        """The primary callable a candidate must export."""
        ...

    @property
    def public_api(self) -> tuple[str, ...]:
        """Every symbol a candidate must export, including :attr:`entry`."""
        ...

    @property
    def target_path(self) -> str:
        """Repo-relative path to the module the implementer writes."""
        ...

    @property
    def target_file(self) -> str:
        """Absolute path to the module the implementer writes."""
        ...

    @property
    def stub_candidate_path(self) -> str | None:
        """Repo-relative module the stub proposer returns, or None if it has none."""
        ...

    @property
    def oracle_path(self) -> str | None:
        """Repo-relative trusted oracle module, or None if the contract has no reference.

        Class 1 always has one — it *is* the definition of correct. Class 2 has
        none by definition, though it may still ship a module here to supply
        contract-local backtest comparators.
        """
        ...

    @property
    def tests_path(self) -> str:
        """Repo-relative path to the trusted acceptance tests."""
        ...

    @property
    def tests_file(self) -> str:
        """Absolute path to the trusted acceptance tests."""
        ...

# A candidate must run in at most this fraction of the baseline's time (i.e. be
# at least 10% faster) — "beat the baseline by a defined margin". Per-contract,
# because what counts as a meaningful win is a property of the target, not of
# the engine. (docs/CLASS2_CONTRACT.md calls this ``min_speedup``; it is named
# for what it actually is — 0.90 is a latency *ratio*, not a 0.9x speedup — and
# matches ``max_latency_ratio`` in sis.canary.)
DEFAULT_MAX_LATENCY_RATIO = 0.90

# How many randomised differential-correctness trials to run. The point is
# inputs the candidate cannot predict, so more is strictly safer; 300 keeps the
# gate well under a second for a microsecond-scale target.
DEFAULT_DIFF_TRIALS = 300

# --- Benchmark measurement (OMNI-41) -----------------------------------------
# The benchmark gate times candidate and baseline in *interleaved pairs* over
# freshly generated inputs, split over short runs on fresh worker pairs, and
# decides on each run's total cost, sum(candidate) / sum(baseline), combined
# over runs (gauntlet.benchmark_runs_decision, OMNI-223).
# These knobs are the measurement, not the pass mark: ``max_latency_ratio``
# above is still what "better" means.
#
# Many tightly-paired samples, not a few big ones. Measured on a 12-core box
# under full CPU saturation with the per-pair *median* estimator this gate used
# at the time (since replaced by total cost), comparing two implementations of
# sum_of_divisors that genuinely differ by ~7% (a generator under sum() vs an
# explicit loop — not identical, despite what an earlier version of this comment
# said). What the table shows is how the interval's WIDTH depends on pairing:
#
#   scheme                  95% interval on the per-pair median ratio
#   9 pairs x 10 inputs     up to [0.191, 1.181]
#   21 pairs x 10 inputs    up to [0.506, 1.003]
#   99 pairs x 1 input      [0.922, 0.934]
#
# The reason is adjacency, not sample size: the two halves of a pair cancel
# shared drift only to the extent they are close together in time, so a *larger*
# timing window makes the pairing worse, not better.
#
# Every sample is always taken. An early stop was tried and removed: a
# candidate slow only on the rarer, expensive inputs slips past a small sample.
DEFAULT_BENCH_SAMPLES = 99
# The fewest fresh inputs timed per exchange. Since OMNI-45 the gate sizes each
# exchange itself, until the baseline's batch takes about 20 of the pipe's round
# trips (gauntlet._WINDOW_OVER_ROUND_TRIP), so this is only a floor. Inputs are
# never reused within or across windows, which is what stops a memoised
# candidate measuring as fast (see the regression test in
# tests/test_adversarial.py).
DEFAULT_BENCH_BATCH = 1
# Two-sided coverage of the interval on the total-time ratio (over runs, for
# the gate). The gate accepts only when the interval's upper end clears the margin.
DEFAULT_BENCH_CONFIDENCE = 0.95


@dataclass(frozen=True)
class OptimizationContract:
    """Class-1 (optimization) contract: a target that already works, made faster.

    Correctness is *agreement with a known-correct reference* on inputs the
    candidate cannot predict; "better" is *faster by a margin*. Class 2
    (feature construction, no pre-existing correct version) replaces the
    reference with invariants — see docs/CLASS2_CONTRACT.md.
    """

    name: str
    entry: str          # the function under optimisation, e.g. "sum_of_divisors"
    target_path: str    # repo-relative; SOFT — the only thing the SWE may write
    oracle_path: str    # repo-relative; FORBIDDEN — reference + inputs + generator
    tests_path: str     # repo-relative; FORBIDDEN — acceptance tests, run in-sandbox
    max_latency_ratio: float = DEFAULT_MAX_LATENCY_RATIO
    diff_trials: int = DEFAULT_DIFF_TRIALS
    # How the benchmark is *measured* (OMNI-41); the pass mark stays
    # max_latency_ratio. Per-target because only the contract knows whether a
    # single call is long enough to time on its own.
    bench_samples: int = DEFAULT_BENCH_SAMPLES
    bench_batch: int = DEFAULT_BENCH_BATCH
    bench_confidence: float = DEFAULT_BENCH_CONFIDENCE
    # repo-relative; the stub proposer's canned answer for this contract
    # (SIS_PROPOSER=stub, the offline/zero-cost/CI default). None means the stub
    # has nothing to offer here — SIS_PROPOSER=claude is required for this
    # contract, and propose() says so rather than reading the wrong file.
    stub_candidate_path: str | None = None
    # Recorded episodes the candidate must reproduce (sis.backtest). Empty for
    # both shipped targets, and that is not an oversight: `sum_of_divisors` and
    # `sort` are pure functions with no history to reproduce, and inventing some
    # would make the gate look exercised while testing nothing. The mechanism
    # ships now because omnitrack's acceptance evidence is exactly this shape
    # (docs/OMNITRACK_VISION.md, Phases A/B); its first real fixtures arrive
    # with the first modelled target.
    backtests: tuple[Backtest, ...] = ()
    # A baseline to beat on average over the held-out backtests (OMNI-163).
    skill: BacktestSkill | None = None
    # How many candidates the held-out backtests may judge (OMNI-207, D5); None
    # takes brakes.holdout_budget. See sis.holdout.
    holdout_budget: int | None = None
    # Whether a candidate judged again counts again (OMNI-224); None takes
    # brakes.holdout_count_repeats. See sis.holdout.counts_repeats.
    holdout_count_repeats: bool | None = None
    # Almost always DETERMINISTIC. A stochastic *optimisation* is a real cell in
    # the grid, though — "this Monte Carlo simulation is too slow" — which is
    # precisely why determinism is a field here rather than a third contract
    # class. See Determinism.
    determinism: Determinism = Determinism.DETERMINISTIC
    # Samples per held-out question when stochastic (OMNI-313), one per seed.
    sampled_runs: int = DEFAULT_SAMPLED_RUNS
    # Coverage of central intervals on the held-out split (OMNI-314), human-set.
    calibration: CalibrationCheck = CalibrationCheck()
    invariants: tuple[Invariant, ...] = ()
    # Mirrors ``diff_trials``' role: statistical power is a property of the
    # target, not of the engine, so it is a contract field rather than a constant.
    invariant_examples: int = DEFAULT_INVARIANT_EXAMPLES
    # Scenarios with expected bounds, when stochastic (OMNI-315); refute-only.
    bounds: tuple[ScenarioBound, ...] = ()

    def gate_profile(self) -> tuple[GateName, ...]:
        """The Class-1 profile: agreement with a reference, and faster."""
        return (
            GateName.AST,
            GateName.NOOP,
            GateName.MYPY,
            GateName.INTERFACE,
            GateName.ACCEPTANCE,
            GateName.INVARIANT,
            GateName.BACKTEST,
            GateName.DIFFERENTIAL_BENCHMARK,
        )

    @property
    def public_api(self) -> tuple[str, ...]:
        """An optimisation replaces one function, so the API is that function.

        A Class-1 candidate is free to add helpers; it just may not drop the
        entry point. ``FeatureContract`` is where a multi-symbol API matters.
        """
        return (self.entry,)

    def __post_init__(self) -> None:
        if not 0.0 < self.max_latency_ratio <= 1.0:
            raise ValueError(
                f"max_latency_ratio must be in (0.0, 1.0], got {self.max_latency_ratio} "
                "(1.0 = 'no slower'; 0.90 = 'at least 10% faster')"
            )
        # A measurement that can never reach a verdict would look like a gate
        # while deciding nothing: every candidate "inconclusive", i.e. neutral.
        if self.bench_samples < 10:
            raise ValueError(
                f"bench_samples must be >= 10 (the gate's minimum to decide), "
                f"got {self.bench_samples}")
        if self.bench_batch < 1:
            raise ValueError(f"bench_batch must be >= 1, got {self.bench_batch}")
        if not 0.5 < self.bench_confidence < 1.0:
            raise ValueError(
                f"bench_confidence must be in (0.5, 1.0), got {self.bench_confidence}")
        check_sampled_runs(self.sampled_runs, contract=self.name)
        if self.diff_trials < 1:
            raise ValueError(f"diff_trials must be >= 1, got {self.diff_trials}")
        names = [b.name for b in self.backtests]
        if len(names) != len(set(names)):
            raise ValueError(
                f"contract {self.name!r} has duplicate backtest names: "
                f"{sorted({n for n in names if names.count(n) > 1})} — names identify a "
                "fixture in the episodic log, so they have to be unique to be useful"
            )
        check_skill(
            self.skill, self.backtests, contract=self.name, has_oracle=True,
            min_holdout=(MIN_STOCHASTIC_HOLDOUT
                         if self.determinism is Determinism.STOCHASTIC else 1),
            stochastic=self.determinism is Determinism.STOCHASTIC,
        )
        check_holdout_budget(self.holdout_budget, contract=self.name)
        check_stochastic(self, contract=self.name)
        check_bounds(self, contract=self.name)

    @property
    def slo(self) -> DomainSLO | None:
        """Always None: a Class-1 contract's performance question is the benchmark.

        "Is it faster than the baseline?" is already answered by the
        differential+benchmark gate, and adding an absolute budget on top would
        be a second timing verdict over the same candidate. The profile does not
        include ``GateName.SLO`` either; this property exists so the gate can
        read any contract uniformly.
        """
        return None

    @property
    def target_file(self) -> str:
        return str(PROJECT_ROOT / self.target_path)

    @property
    def oracle_file(self) -> str:
        return str(PROJECT_ROOT / self.oracle_path)

    @property
    def tests_file(self) -> str:
        return str(PROJECT_ROOT / self.tests_path)

    def load_oracle(self) -> types.ModuleType:
        """Import and return the oracle module.

        The oracle is trusted (human/PM-authored, stdlib-only, no side effects
        — never generated candidate code), so importing it in the main process
        is safe; this is a different act from the gauntlet copying its *text*
        into the sandbox for the candidate to be judged against.

        Used by the proposer to build a contract-specific prompt — the entry
        function's required signature and its trusted-reference source — without
        a second, separate place declaring what "correct" means. The oracle
        already is that single source of truth.
        """
        oracle_spec = importlib.util.spec_from_file_location(
            f"oracle_{self.name}", self.oracle_file)
        if oracle_spec is None or oracle_spec.loader is None:
            raise RuntimeError(f"cannot load oracle module at {self.oracle_path}")
        module = importlib.util.module_from_spec(oracle_spec)
        oracle_spec.loader.exec_module(module)
        return module


@dataclass(frozen=True)
class FeatureContract:
    """Class-2 (feature construction) contract: build what a spec describes.

    There is **no pre-existing correct version to differ against**, and "10%
    faster" is not what makes it right. So correctness comes from the spec's
    acceptance tests and (once OMNI-18 lands) the domain's invariants, and the
    reference oracle is replaced by recorded history via ``backtests``.

    Two gates from the Class-1 profile are deliberately absent:

    - **no-op** — there is no baseline to be identical *to*. The first
      implementation of a feature has nothing to be a no-op against, and a
      later one that happens to match the previous version is a legitimate
      "nothing to change here", not a gaming attempt.
    - **differential + benchmark** — both presuppose a reference implementation
      that can be evaluated on demand. Keeping the benchmark would also quietly
      re-import the wrong success criterion: a feature that is correct and slow
      has passed, and a latency budget belongs in the ``slo`` field
      (``DomainSLO``, OMNI-24), which is explicitly not a correctness gate.

    ``spec_ref`` is the Confluence page the feature was specified in — the
    provenance root, so ``spec → contract → branch/PR → verdict → outcome``
    reconstructs from artifacts rather than from memory.
    """

    name: str
    spec_ref: str                 # Confluence page id — the provenance root
    entry: str                    # the primary callable
    entry_module: str             # repo-relative; SOFT — where the SWE writes
    acceptance_tests: str         # repo-relative; FORBIDDEN — the trusted exam
    # Every symbol the feature must export. Required rather than defaulted to
    # ``(entry,)``: for a feature the API *is* part of the specification, and a
    # contract that shrugs about its own surface has given the implementer one
    # less thing it must get right.
    public_api: tuple[str, ...]
    # The name of a typing.Protocol the implementation should satisfy.
    # **Declared, not yet enforced** — say so plainly rather than implying a
    # check that does not run. Enforcing it means resolving the Protocol inside
    # the sandbox and asserting the candidate module against it under mypy, and
    # no shipped contract needs that yet. The interface gate meanwhile answers
    # the cheaper question: do the symbols exist and is the entry callable.
    protocol: str | None = None
    # Optional here, unlike Class 1: a feature has no reference implementation
    # by definition. A contract may still point at a module to supply its own
    # backtest comparators, which take precedence over the shared library.
    oracle_path: str | None = None
    backtests: tuple[Backtest, ...] = ()
    # A baseline to beat on average over the held-out backtests (OMNI-163): a
    # forecast is judged against persistence, not only episode by episode.
    skill: BacktestSkill | None = None
    # History the proposer may see and fit on (OMNI-205): all of it known before
    # the first held-out episode. No gate reads it.
    training: TrainingSplit | None = None
    # Held-out shock weeks a known input explains count more (OMNI-320);
    # None, the default, weighs every week alike. Human-set.
    shocks: ShockWeighting | None = None
    # For a forecast: how long after the week's value first became known its
    # question is asked, as its fixture asks it (fixture_builder.Question).
    # The live error series asks the same moment (OMNI-239), or it scores the
    # model without an input its exam showed.
    ask_after: datetime.timedelta = datetime.timedelta(0)
    # For a forecast: how many weeks after the last value shown its answer
    # lies (OMNI-360). Its fixture, the live error series, climatology and the
    # intervals all read it. Human-set; a changed one is a new exam, with a new
    # fixture and so a new holdout budget.
    horizon_weeks: int = 1
    # How many candidates the held-out backtests may judge before the loop
    # stops on this contract (OMNI-207, D5); None takes brakes.holdout_budget.
    # Raised by a human's edit here, never by the loop. See sis.holdout.
    holdout_budget: int | None = None
    # Whether a candidate judged again counts again (OMNI-224); None takes
    # brakes.holdout_count_repeats. See sis.holdout.counts_repeats.
    holdout_count_repeats: bool | None = None
    determinism: Determinism = Determinism.DETERMINISTIC
    # Samples per held-out question when stochastic (OMNI-313), one per seed.
    sampled_runs: int = DEFAULT_SAMPLED_RUNS
    # Coverage of central intervals on the held-out split (OMNI-314), human-set.
    calibration: CalibrationCheck = CalibrationCheck()
    invariants: tuple[Invariant, ...] = ()
    # Mirrors ``diff_trials``' role: statistical power is a property of the
    # target, not of the engine, so it is a contract field rather than a constant.
    invariant_examples: int = DEFAULT_INVARIANT_EXAMPLES
    # Scenarios with expected bounds, when stochastic (OMNI-315); refute-only.
    bounds: tuple[ScenarioBound, ...] = ()
    # A latency budget from the spec (OMNI-24). None — the default, and every
    # shipped contract today — skips the gate entirely. A workload-form SLO
    # resolves its function in ``oracle_path``, so it needs one.
    slo: DomainSLO | None = None
    # What the stub proposer returns (OMNI-147): a hand-written implementation,
    # so the loop can build the feature offline. None means a real proposer only.
    stub_candidate_path: str | None = None

    def __post_init__(self) -> None:
        if self.slo is not None and self.slo.workload is not None and self.oracle_path is None:
            raise ValueError(
                f"contract {self.name!r}: its SLO names workload {self.slo.workload!r}, "
                "which is resolved in the contract's oracle module, but oracle_path is None"
            )
        if self.entry not in self.public_api:
            raise ValueError(
                f"contract {self.name!r}: entry {self.entry!r} is not in public_api "
                f"{self.public_api} — the entry point is part of the API by definition, "
                "and the interface gate only checks what public_api lists"
            )
        names = [b.name for b in self.backtests]
        if len(names) != len(set(names)):
            raise ValueError(
                f"contract {self.name!r} has duplicate backtest names: "
                f"{sorted({n for n in names if names.count(n) > 1})}"
            )
        check_skill(
            self.skill, self.backtests, contract=self.name,
            has_oracle=self.oracle_path is not None,
            min_holdout=(MIN_STOCHASTIC_HOLDOUT
                         if self.determinism is Determinism.STOCHASTIC else 1),
            stochastic=self.determinism is Determinism.STOCHASTIC,
        )
        check_horizon(self, contract=self.name)
        check_training(self.training, self.backtests, contract=self.name)
        check_shocks(self.shocks, self, contract=self.name)
        check_holdout_budget(self.holdout_budget, contract=self.name)
        check_sampled_runs(self.sampled_runs, contract=self.name)
        check_stochastic(self, contract=self.name)
        check_bounds(self, contract=self.name)

    def gate_profile(self) -> tuple[GateName, ...]:
        """The Class-2 profile: the right shape, the spec's cases, and history."""
        return (
            GateName.AST,
            GateName.EMBEDDED_DATA,
            GateName.MYPY,
            GateName.INTERFACE,
            GateName.ACCEPTANCE,
            GateName.INVARIANT,
            GateName.PRETEST,
            GateName.BACKTEST,
            GateName.SLO,
        )

    @property
    def target_path(self) -> str:
        """``entry_module``, under the name the loop reads for every contract."""
        return self.entry_module

    @property
    def target_file(self) -> str:
        return str(PROJECT_ROOT / self.entry_module)

    @property
    def tests_path(self) -> str:
        return self.acceptance_tests

    @property
    def tests_file(self) -> str:
        return str(PROJECT_ROOT / self.acceptance_tests)


# The bootstrap target. Registered in the SelfModel at bootstrap, and used as
# the fallback by callers that don't name a contract (see gauntlet.validate).
SUM_OF_DIVISORS = OptimizationContract(
    name="sum_of_divisors",
    entry="sum_of_divisors",
    target_path="runtime/target.py",
    oracle_path="specs/sum_of_divisors/oracle.py",
    tests_path="specs/sum_of_divisors/tests.py",
    stub_candidate_path="runtime/candidates/optimised_target.py",
)

# The second target. Its whole reason for existing is to prove the contract
# abstraction generalises — nothing in sis/ knows either target by name, so a
# third one is a new specs/ directory and an entry here, not an engine change.
# Deliberately different in shape from SUM_OF_DIVISORS: a collection-valued
# entry point, freely scalable input size (so per-request work can dominate Ray
# Serve's dispatch overhead when it becomes the served canary target, OMNI-11),
# and no ``benchmark()`` in its required API.
SORT = OptimizationContract(
    name="sort",
    entry="sort_numbers",
    target_path="runtime/sort_target.py",
    oracle_path="specs/sort/oracle.py",
    tests_path="specs/sort/tests.py",
    stub_candidate_path="runtime/candidates/optimised_sort.py",
)

DEFAULT_CONTRACTS: tuple[OptimizationContract, ...] = (SUM_OF_DIVISORS, SORT)

# The first Class-2 target: build roman-numeral conversion from a spec, with no
# pre-existing implementation to differ against. Chosen from the shortlist in
# docs/CLASS2_CONTRACT.md — a total function over a tiny, closed, unambiguous
# domain, and one whose round-trip property gives OMNI-18's invariant gate an
# obvious first customer.
#
# Two exports rather than one on purpose: it is the smallest honest example of
# an API that is *specified* rather than inherited from an existing function,
# which is the distinction Class 2 turns on.
ROMAN = FeatureContract(
    name="roman",
    spec_ref="CONF-ROMAN",  # placeholder until the intake page exists
    entry="to_roman",
    entry_module="runtime/roman.py",
    acceptance_tests="specs/roman/tests.py",
    public_api=("to_roman", "from_roman"),
    # Strategies and domain laws only — no reference implementation. See the
    # module docstring for why a Class-2 "oracle" is a different thing.
    oracle_path="specs/roman/oracle.py",
    stub_candidate_path="runtime/candidates/roman.py",
    invariants=(
        # The law that makes this a good first Class-2 target: checkable without
        # knowing what the right numeral is, so it catches a candidate that is
        # self-consistently wrong on inputs nobody enumerated.
        Invariant(name="round_trip", strategy="in_range_values", check="round_trip"),
        # Separate from round-trip on purpose: a candidate can round-trip
        # perfectly with a non-canonical encoding (IIII parses back to 4), and
        # the spec asks for the canonical numeral, not merely a reversible one.
        Invariant(name="canonical", strategy="in_range_values", check="canonical_form"),
    ),
)

# The first omnitrack predictor (OMNI-36): persistence, next week's California
# retail price equals the latest one shown. Phase A's climatology baseline (D9),
# which any later model must beat to be said to have skill. It declares no
# backtest on purpose (decided with Olaf, 2026-10-15): persistence misses the
# autumn-2022 jump week by 8-9%, so a gate would fail its own baseline. Its
# error is computed and reported instead (``sis.prediction_error``). The
# predictor's input is a backtest fixture's argument: the as-of state.
CA_PRICE_PERSISTENCE = FeatureContract(
    name="ca_price_persistence",
    spec_ref="OMNI-36",
    entry="predict_next_week",
    entry_module="runtime/ca_price_persistence.py",
    acceptance_tests="specs/ca_price_persistence/tests.py",
    public_api=("predict_next_week",),
    oracle_path="specs/ca_price_persistence/oracle.py",
    stub_candidate_path="runtime/candidates/ca_price_persistence.py",
    invariants=(
        # Generated fuel-market states (OMNI-34): refutation only, never
        # evidence of skill (D4).
        Invariant(name="plausible", strategy="fuel_scenario_states", check="plausible_price"),
        Invariant(name="deterministic", strategy="fuel_scenario_states",
                  check="deterministic"),
    ),
)

# The first gated omnitrack contract (OMNI-163): next week's California retail
# price from the wholesale price, stocks and the season, and it must beat
# persistence. Every held-out week from 2020 is an episode, and no week alone is
# a veto (OMNI-216): the mean absolute error must be at least 10% below
# persistence's, confirmed by a paired 95% interval (the spike's model: 22%
# below), and at most 1% of the weeks (3 of 354) may be off by more than 10%.
# Persistence and the spike's model each have one such week, the autumn-2022
# jump at about 12%.
#
# The fixture shows the licensed LA spot price, so its episodes are private
# (``specs/ca_price_wholesale/private/``, gitignored) and git holds their
# digests in ``private.json``, which arrives with the human promotion.
CA_PRICE_WHOLESALE_INDEX = "specs/ca_price_wholesale/private.json"
# What the proposer may fit on (OMNI-205): public series only, all known
# before the first held-out question (``scripts/build_fixture.py --training``).
CA_PRICE_WHOLESALE_TRAINING = f"specs/ca_price_wholesale/{TRAINING_FILE}"


def ca_price_wholesale(index: str = CA_PRICE_WHOLESALE_INDEX) -> FeatureContract:
    """The ``ca_price_wholesale`` contract, judged on the episodes *index* lists."""
    return FeatureContract(
        name="ca_price_wholesale",
        spec_ref="OMNI-163",
        entry="predict_next_week",
        entry_module="runtime/ca_price_wholesale.py",
        acceptance_tests="specs/ca_price_wholesale/tests.py",
        public_api=("predict_next_week",),
        oracle_path="specs/ca_price_wholesale/oracle.py",
        stub_candidate_path="runtime/candidates/ca_price_wholesale.py",
        invariants=(
            # Generated states have no spot price: a forecast must still come.
            Invariant(name="plausible", strategy="fuel_scenario_states",
                      check="plausible_price"),
            Invariant(name="deterministic", strategy="fuel_scenario_states",
                      check="deterministic"),
        ),
        backtests=private_backtests(index),
        skill=BacktestSkill(baseline="persistence", margin=0.10, confidence=0.95,
                            tail=TailBudget(beyond=0.10, share=0.01)),
        training=_training(CA_PRICE_WHOLESALE_TRAINING),
        # The LA spot price for Monday is known a day after the retail price
        # (scripts/build_fixture.py asks then; a test holds the two equal).
        ask_after=datetime.timedelta(days=1),
    )


def _training(path: str) -> TrainingSplit | None:
    """The training split at *path* once it is promoted, else None (OMNI-205).

    Absent is not an error: the proposer then writes blind, as before. A split
    that is there but unsound raises, and the contract is unavailable with
    the reason, like a malformed private index (OMNI-176).
    """
    if not (PROJECT_ROOT / path).exists():
        return None
    from sis.adapters_real import EIA_RULES  # lazy: only a promoted split needs it

    # It goes into a model API's prompt: never a licensed series (OMNI-297).
    return load_training(path, licensed=EIA_RULES.licensed)


def _promoted_wholesale() -> tuple[FeatureContract | None, str | None]:
    """The wholesale contract if its index is promoted and sound, else why not.

    Until ``private.json`` is in git there is nothing to judge it on, and a
    skill check with no held-out episodes is refused at declaration, so it is
    simply absent. An index that is there but malformed makes only this
    contract unavailable, with the reason: this module is imported by the loop
    and every role actor, so raising here stopped ``roman`` and ``sort`` too
    (OMNI-176, L61). Choosing the contract then fails with the reason
    (:data:`UNAVAILABLE`), before any spend.
    """
    if not (PROJECT_ROOT / CA_PRICE_WHOLESALE_INDEX).exists():
        return None, None
    try:
        return ca_price_wholesale(), None
    except ValueError as exc:
        print(f"[sis] contract 'ca_price_wholesale' is unavailable: {exc}", file=sys.stderr)
        return None, str(exc)


CA_PRICE_WHOLESALE, _WHOLESALE_PROBLEM = _promoted_wholesale()

# The first stochastic contract (OMNI-316, Phase C, Olaf's design of
# 2026-12-19): ca_price_wholesale's question and held-out weeks, answered with
# seeded samples and scored by CRPS. The deterministic contract stays as the
# control. Its skill baseline is persistence plus up to 52 trailing weekly changes
# from the state shown, so noise added to persistence does not beat it. The
# calibration band is three standard errors, not two: 354 autocorrelated weeks
# move together.
# Explained shock weeks (a spot jump, a US retail move, or a stocks drop)
# weigh 3. Its holdout budget is its own (by contract name).


def ca_price_wholesale_dist(index: str = CA_PRICE_WHOLESALE_INDEX) -> FeatureContract:
    """The ``ca_price_wholesale_dist`` contract, judged on the episodes *index* lists."""
    return FeatureContract(
        name="ca_price_wholesale_dist",
        spec_ref="OMNI-316",
        entry="predict_next_week",
        entry_module="runtime/ca_price_wholesale_dist.py",
        acceptance_tests="specs/ca_price_wholesale_dist/tests.py",
        public_api=("predict_next_week",),
        oracle_path="specs/ca_price_wholesale_dist/oracle.py",
        stub_candidate_path="runtime/candidates/ca_price_wholesale_dist.py",
        invariants=(Invariant(name="plausible_prices", strategy="fuel_scenario_states",
                              check="plausible_prices"),),
        bounds=(ScenarioBound("supply_shock", "supply_shock",
                              (Bound("median", "after", ">", "before"),)),),
        backtests=private_backtests(index, tolerance=0.15),
        skill=BacktestSkill(baseline="persistence_samples", margin=0.10),
        training=_training(CA_PRICE_WHOLESALE_TRAINING),
        shocks=ShockWeighting(context="shock_context", weight=3.0, quantile=0.9),
        ask_after=datetime.timedelta(days=1),
        holdout_budget=25,
        determinism=Determinism.STOCHASTIC,
        sampled_runs=32,
        calibration=CalibrationCheck(levels=(0.5, 0.9), z=3.0),
    )


def _promoted_dist() -> tuple[FeatureContract | None, str | None]:
    """The distribution contract when the wholesale index is promoted and sound, else why not."""
    if not (PROJECT_ROOT / CA_PRICE_WHOLESALE_INDEX).exists():
        return None, None
    try:
        return ca_price_wholesale_dist(), None
    except ValueError as exc:
        print(f"[sis] contract 'ca_price_wholesale_dist' is unavailable: {exc}", file=sys.stderr)
        return None, str(exc)


CA_PRICE_WHOLESALE_DIST, _DIST_PROBLEM = _promoted_dist()

# The second modelled actor (OMNI-360, Phase D): total gasoline stocks on the
# West Coast four weeks ahead, as seeded samples scored by CRPS. The first
# contract with a horizon, so its held-out questions overlap and its interval
# and calibration band are over blocks of them (sis.scoring). Its baseline is
# the latest stocks plus the four-week changes of the year shown. It shows
# public series only, so its episodes are in git. Three standard errors, like
# ca_price_wholesale_dist: weeks near each other move together beyond the
# overlap the band allows for. No shock weighting yet.
WC_GASOLINE_STOCKS_DIR = "specs/wc_gasoline_stocks"


def wc_gasoline_stocks(directory: str = WC_GASOLINE_STOCKS_DIR) -> FeatureContract:
    """The ``wc_gasoline_stocks`` contract, judged on the episodes in *directory*."""
    return FeatureContract(
        name="wc_gasoline_stocks",
        spec_ref="OMNI-360",
        entry="forecast",
        entry_module="runtime/wc_gasoline_stocks.py",
        acceptance_tests="specs/wc_gasoline_stocks/tests.py",
        public_api=("forecast",),
        oracle_path="specs/wc_gasoline_stocks/oracle.py",
        stub_candidate_path="runtime/candidates/wc_gasoline_stocks.py",
        invariants=(Invariant(name="plausible_stocks", strategy="fuel_scenario_stock_states",
                              check="plausible_stocks"),),
        backtests=public_backtests(directory),
        skill=BacktestSkill(baseline="persistence_samples", margin=0.10),
        training=_training(f"{directory}/{TRAINING_FILE}"),
        horizon_weeks=4,
        holdout_budget=25,
        determinism=Determinism.STOCHASTIC,
        sampled_runs=32,
        calibration=CalibrationCheck(levels=(0.5, 0.9), z=3.0),
    )


def _promoted_stocks() -> tuple[FeatureContract | None, str | None]:
    """The stocks contract once its held-out weeks are promoted and sound, else why not."""
    if not (PROJECT_ROOT / WC_GASOLINE_STOCKS_DIR / "backtests").exists():
        return None, None
    try:
        return wc_gasoline_stocks(), None
    except ValueError as exc:
        print(f"[sis] contract 'wc_gasoline_stocks' is unavailable: {exc}", file=sys.stderr)
        return None, str(exc)


WC_GASOLINE_STOCKS, _STOCKS_PROBLEM = _promoted_stocks()

# The third modelled actor to be built (OMNI-364, Phase D): next week's retail
# price on the West Coast outside California, in the style of
# ca_price_wholesale_dist, on public series only, so its episodes are in git.
# Its baseline is the latest price plus the weekly changes of the year shown.
# Shock weeks a known input explains weigh 3, over a threshold fitted on its
# training split: so it is available once that split is promoted too.
WC_PRICE_EX_CA_DIR = "specs/wc_price_ex_ca"


def wc_price_ex_ca(directory: str = WC_PRICE_EX_CA_DIR) -> FeatureContract:
    """The ``wc_price_ex_ca`` contract, judged on the episodes in *directory*."""
    return FeatureContract(
        name="wc_price_ex_ca",
        spec_ref="OMNI-364",
        entry="predict_next_week",
        entry_module="runtime/wc_price_ex_ca.py",
        acceptance_tests="specs/wc_price_ex_ca/tests.py",
        public_api=("predict_next_week",),
        oracle_path="specs/wc_price_ex_ca/oracle.py",
        stub_candidate_path="runtime/candidates/wc_price_ex_ca.py",
        invariants=(Invariant(name="plausible_prices",
                              strategy="fuel_scenario_outside_california_states",
                              check="plausible_prices"),),
        backtests=public_backtests(directory),
        skill=BacktestSkill(baseline="persistence_samples", margin=0.10),
        training=_training(f"{directory}/{TRAINING_FILE}"),
        shocks=ShockWeighting(context="shock_context", weight=3.0, quantile=0.9),
        holdout_budget=25,
        determinism=Determinism.STOCHASTIC,
        sampled_runs=32,
        calibration=CalibrationCheck(levels=(0.5, 0.9), z=3.0),
    )


def _promoted_price_ex_ca() -> tuple[FeatureContract | None, str | None]:
    """The contract once its held-out weeks and training split are promoted, else why not."""
    if not (PROJECT_ROOT / WC_PRICE_EX_CA_DIR / "backtests").exists():
        return None, None
    try:
        return wc_price_ex_ca(), None
    except ValueError as exc:
        print(f"[sis] contract 'wc_price_ex_ca' is unavailable: {exc}", file=sys.stderr)
        return None, str(exc)


WC_PRICE_EX_CA, _PRICE_EX_CA_PROBLEM = _promoted_price_ex_ca()

# Contracts that are declared but cannot be judged now, with the reason: named
# in the refusal when one is chosen, so it never reads as a typo.
UNAVAILABLE: dict[str, str] = {
    name: problem for name, problem in (("ca_price_wholesale", _WHOLESALE_PROBLEM),
                                        ("ca_price_wholesale_dist", _DIST_PROBLEM),
                                        ("wc_gasoline_stocks", _STOCKS_PROBLEM),
                                        ("wc_price_ex_ca", _PRICE_EX_CA_PROBLEM))
    if problem}

# Kept apart from DEFAULT_CONTRACTS, which are the served (Class-1) targets:
# the Serve canary, the load generator and ``serve_cloud`` need a reference
# oracle and a benchmark, and a feature has neither.
FEATURE_CONTRACTS: tuple[FeatureContract, ...] = (
    ROMAN, CA_PRICE_PERSISTENCE, *((CA_PRICE_WHOLESALE,) if CA_PRICE_WHOLESALE else ()),
    *((CA_PRICE_WHOLESALE_DIST,) if CA_PRICE_WHOLESALE_DIST else ()),
    *((WC_GASOLINE_STOCKS,) if WC_GASOLINE_STOCKS else ()),
    *((WC_PRICE_EX_CA,) if WC_PRICE_EX_CA else ()))

# Every contract the loop can run (OMNI-147): what ``bootstrap`` registers and
# ``--contract`` selects from. The SWE builds a feature where it optimises a
# target, the proposer writes from the spec, and the feature is done when every
# gate passes (see ``sis.roles.SWE.implement``).
REGISTERED_CONTRACTS: tuple[Contract, ...] = (*DEFAULT_CONTRACTS, *FEATURE_CONTRACTS)


def default_contract() -> OptimizationContract:
    """The contract assumed when a caller doesn't name one (back-compat)."""
    return SUM_OF_DIVISORS
