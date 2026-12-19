"""sis.invariant — domain laws over generated inputs, the Class-2 anti-gaming layer.

The differential gate asks *does the candidate agree with a reference?* and a
Class-2 feature has no reference to agree with. What it has instead are **laws**:
cargo is conserved, capacity is never exceeded, converting a number to a numeral
and back returns the number. Those hold for inputs nobody enumerated, which is
exactly the property a hand-written acceptance list cannot have — and exactly
what makes them expensive to game. A candidate can special-case eight spec
examples; it cannot special-case an input distribution it never sees.

## Why Hypothesis rather than seeded `random`

The differential gate already generates random inputs with plain
``random.Random()``, so this could have too. The reason not to is **shrinking**:
when an invariant fails, Hypothesis reports a *minimal* counterexample rather
than whichever 1200-element list happened to break it. That matters more here
than it would elsewhere, because the episodic log is a training set — "this
candidate broke round-tripping at n=4" is a usable signal, and "this candidate
broke round-tripping on [some 1200 integers]" is noise with a stack trace.
``sis/loadgen.py`` anticipated this trade and deferred it to exactly this gate.

## Seeding is not optional

Every run passes an explicit seed and reports it on failure. Hypothesis's
example database is disabled in the sandbox (``database=None``), so the seed is
the *only* thing needed to reproduce a rejection — which is what makes a
recorded failure worth recording. It is also the groundwork for
``Determinism.STOCHASTIC`` (OMNI-17): a distributional gate over unseeded
generation is measuring noise it cannot distinguish from a regression.

## Two predicate shapes, and why the second cannot run on live traffic

A predicate is resolved by name inside the sandbox and called as::

    check(args, output)        -> bool     # canary-compatible
    check(args, output, impl)  -> bool     # offline only

The two-argument form matches :class:`sis.canary.BoundInvariant` exactly, so the
same predicate a contract declares here is the one the Ray Serve canary applies
to live traffic (OMNI-8 already consumes that shape; this module owns the
resolution step from string-valued contract data).

The three-argument form receives an :class:`Impl` — the candidate's module *and*
its bound entry function. Both, because the two kinds of law that need one need
different halves: a shared, domain-agnostic ``deterministic`` wants to call the
entry again and cannot know its name, while a contract-local ``round_trip``
wants a *different* export (``from_roman(to_roman(n)) == n``) and does know its
name. Handing over only the module would make every generic predicate
impossible; only the entry would make round-trip impossible.

Either way the three-argument form is unavailable online by construction:
re-invoking the candidate on a production response would change what production
does. So a round-trip invariant is a genuinely offline-only law rather than an
oversight, and :func:`is_canary_compatible` says which is which instead of
leaving the canary to fail one sample into a live rollout.
"""

from __future__ import annotations

import inspect
import random
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from sis.scoring import Bound

# How many generated examples per invariant. Mirrors ``diff_trials``' role on
# OptimizationContract — statistical power is a property of the target, so it is
# a contract field rather than an engine constant. Higher than Hypothesis's
# default 100 because these targets are microsecond-scale and the gate is the
# anti-gaming layer, where more unpredictable inputs is strictly safer.
DEFAULT_INVARIANT_EXAMPLES = 200

# Fixed default so a run is reproducible without the caller thinking about it;
# the loop passes a fresh one per cycle so a candidate cannot tune to the seed.
DEFAULT_SEED = 0

EXIT_VIOLATED = 3        # an invariant does not hold
EXIT_NO_ENTRY = 4        # candidate does not export the entry point
EXIT_UNRESOLVED = 5      # a named strategy or predicate does not exist
EXIT_STRATEGY_ERROR = 6  # the strategy itself blew up — harness fault, not the candidate
EXIT_OUT_OF_BOUNDS = 7   # a stochastic forecast broke a scenario bound (OMNI-315)
EXIT_BAD_SCENARIO = 8    # a scenario raised or gave no cases — harness fault

# Scenario seeds per bound (OMNI-315): each is one draw of the scenario.
DEFAULT_SCENARIO_SEEDS = 5


@dataclass(frozen=True)
class Invariant:
    """One domain law, as *data*.

    ``strategy`` and ``check`` are names, not callables, because the offline gate
    resolves them inside the sandbox alongside untrusted candidate code — the
    same reason ``Backtest.compare`` is a name. Contract modules are trusted; the
    candidate is not, and a predicate the candidate could reach is not a check.

    Resolution order for both names: the contract's own oracle module first, then
    the shared library in ``specs/invariants.py``. A domain can therefore state a
    law the shared set has no business knowing about, without the engine learning
    the domain's vocabulary.
    """

    name: str
    strategy: str   # factory returning a Hypothesis strategy of *args tuples*
    check: str      # predicate: (args, output[, module]) -> bool

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("invariant name must not be empty")
        if not self.strategy:
            raise ValueError(f"invariant {self.name!r} names no strategy")
        if not self.check:
            raise ValueError(f"invariant {self.name!r} names no predicate")


@dataclass(frozen=True)
class ScenarioBound:
    """A named scenario with expected *bounds* on a stochastic forecast (OMNI-315).

    ``scenario`` names a function, resolved like an invariant's names (the
    contract's oracle first, then ``specs/invariants.py``), called as
    ``scenario(seed)`` and returning ``{case: args}``: e.g. ``before`` and
    ``after`` a supply shock. The candidate is sampled on every case with the
    same seeds, and every bound must hold on each of ``seeds`` scenario draws.
    Refute-only (D4): holding never promotes a candidate.
    """

    name: str
    scenario: str
    bounds: tuple[Bound, ...]
    seeds: int = DEFAULT_SCENARIO_SEEDS

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("scenario bound name must not be empty")
        if not self.scenario:
            raise ValueError(f"scenario bound {self.name!r} names no scenario")
        if not self.bounds or not all(isinstance(b, Bound) for b in self.bounds):
            raise ValueError(f"scenario bound {self.name!r} needs at least one Bound")
        if type(self.seeds) is not int or self.seeds < 1:
            raise ValueError(f"scenario bound {self.name!r}: seeds must be a whole number "
                             f"of at least 1, got {self.seeds!r}")


def scenario_seeds(seed: int, name: str, count: int) -> list[int]:
    """The *count* scenario draws for bound *name* under a validation's *seed*. Pure.

    From the seed a rejection reports, so a broken bound is reproducible;
    different per bound, so two scenarios never share their draws.
    """
    return random.Random(f"{seed}/{name}").sample(range(2**31), count)


def bound_plan_entry(bound: ScenarioBound, seed: int) -> dict[str, Any]:
    """One :func:`build_script` bounds entry for *bound*, with its scenario seeds."""
    return {
        "name": bound.name,
        "scenario": bound.scenario,
        "bounds": [{"stat": b.stat, "case": b.case, "op": b.op, "other": b.other,
                    "level": b.level} for b in bound.bounds],
        "seeds": scenario_seeds(seed, bound.name, bound.seeds),
    }


class BoundInvariant(Protocol):
    """The resolved form :mod:`sis.canary` consumes. See that module's docstring."""

    @property
    def name(self) -> str: ...

    def check(self, request: Any, response: Any) -> bool: ...


@dataclass(frozen=True)
class _Bound:
    name: str
    _predicate: Callable[..., bool]

    def check(self, request: Any, response: Any) -> bool:
        return bool(self._predicate(request, response))


@dataclass(frozen=True)
class Impl:
    """What a three-argument predicate is handed: the candidate, two ways.

    Constructed inside the sandbox. Mirrored here so the shared predicate library
    has a documented shape to be written against, and so tests can exercise a
    predicate without a sandbox.
    """

    module: Any                    # the candidate module, for laws naming a sibling export
    entry: Callable[..., Any]      # the bound entry point, for laws that just re-invoke


def needs_impl(predicate: Callable[..., bool]) -> bool:
    """Does *predicate* want an :class:`Impl` as a third argument?

    Signature inspection rather than a flag on :class:`Invariant`, so the fact
    lives with the predicate that determines it. A contract author who writes a
    round-trip law should not also have to remember to declare that it is one.
    """
    try:
        params = inspect.signature(predicate).parameters
    except (TypeError, ValueError):  # builtins and C callables have no signature
        return False
    return len(params) >= 3


def is_canary_compatible(predicate: Callable[..., bool]) -> bool:
    """Can this law also be applied to live traffic?

    Only the two-argument form. A predicate needing an :class:`Impl` would have
    to re-invoke the candidate on a production response, which changes what
    production does — so it is offline-only by construction.
    """
    return not needs_impl(predicate)


def bind(invariant: Invariant, module: Any) -> BoundInvariant:
    """Resolve *invariant*'s predicate against a trusted *module*, for canary use.

    Main-process resolution, deliberately separate from the in-sandbox path: the
    canary judges responses that have already crossed the network, using
    predicates from the POLICY-FORBIDDEN contract module. Raises if the predicate
    is missing or is offline-only, rather than letting the canary discover either
    one sample into a live rollout.
    """
    predicate = getattr(module, invariant.check, None)
    if not callable(predicate):
        raise ValueError(
            f"invariant {invariant.name!r}: no predicate {invariant.check!r} in "
            f"{getattr(module, '__name__', module)!r}"
        )
    if not is_canary_compatible(predicate):
        raise ValueError(
            f"invariant {invariant.name!r} needs to re-invoke the candidate, so it "
            "cannot run against live traffic — doing so would change what production "
            "does. Offline gate only."
        )
    return _Bound(name=invariant.name, _predicate=predicate)


def build_script(
    *,
    candidate_path: str,
    canonical_path: str,
    exports: list[str],
    shared_path: str,
    oracle_path: str | None,
    entry: str,
    plan: list[dict[str, Any]],
    examples: int,
    seed: int,
    nonce: str = "",
    samples: list[int] | None = None,
    scoring_path: str | None = None,
    bounds: list[dict[str, Any]] | None = None,
) -> str:
    """Build the invariant script, which the gate runs in its harness process.

    *candidate_path* is the stand-in module the gate writes, whose exports call
    the candidate in a worker of its own (OMNI-146), so the script and the
    candidate never share a process. *nonce* is a per-run token the script
    prints after the verdict (``OK <nonce>``); the gate believes a zero exit
    only with that line in the output (M8).
    Empty prints a bare ``OK``, for tests that build the script by hand.

    Pure string building, so what the script checks — and in what order — is
    testable without standing up a sandbox.

    *canonical_path* is the sandbox copy of :mod:`sis.canonical`, and *exports*
    the contract's public API. Every export is wrapped before any law runs, so a
    predicate compares plain values even when it calls a sibling export itself —
    the roman round-trip law was one of the checks a hostile ``__eq__`` defeated
    (OMNI-46, H4).

    Stochastic (OMNI-315): with *samples* (seeds), the entry is called once per
    seed and a law judges the list of samples, every one a finite number; only
    the comparator changes, as in the backtest. *bounds* are
    :func:`bound_plan_entry` dicts, checked after the laws with the exam's copy
    of :mod:`sis.scoring` at *scoring_path*.
    """
    if bounds:
        if scoring_path is None:
            raise ValueError("scenario bounds need scoring_path")
        if samples is None:
            raise ValueError("scenario bounds need samples (seeds)")
    verdict = f"OK {nonce}" if nonce else "OK"
    return textwrap.dedent(
        f"""\
        import sys, copy, json, math, inspect, importlib.util
        from dataclasses import dataclass

        from hypothesis import given, seed as _seed, settings, HealthCheck

        @dataclass(frozen=True)
        class Impl:
            module: object
            entry: object

        def _load(path, name):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        canon = _load({canonical_path!r}, "_sis_canonical")
        cand = _load({candidate_path!r}, "candidate")
        shared = _load({shared_path!r}, "invariants")
        oracle_path = {oracle_path!r}
        oracle = _load(oracle_path, "oracle") if oracle_path else None

        entry_fn = getattr(cand, {entry!r}, None)
        if not callable(entry_fn):
            print("NOENTRY", {entry!r})
            sys.exit({EXIT_NO_ENTRY})

        def _not_plain(law, exc):
            print("VIOLATED", json.dumps({{"invariant": law, "counterexample": str(exc)}}))
            sys.exit({EXIT_VIOLATED})

        try:
            canon.wrap_exports(cand, {exports!r})
        except canon.NotPlainError as exc:
            _not_plain("plain output", exc)
        canon.guard_exports(cand, {exports!r})   # M11: the candidate's own exception is a violation
        entry_fn = getattr(cand, {entry!r})

        sample_seeds = {samples!r}
        bounds = {bounds or []!r}
        scoring_path = {scoring_path!r}
        scoring = None
        if scoring_path:
            _spec = importlib.util.spec_from_file_location("_sis_scoring", scoring_path)
            scoring = importlib.util.module_from_spec(_spec)
            sys.modules["_sis_scoring"] = scoring  # a dataclass looks its module up
            _spec.loader.exec_module(scoring)
        cand_worker = getattr(cand, "_sis_worker", None)
        cand_sw = getattr(cand, "sandbox_worker", None)

        def _number(value):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                return math.isfinite(value)
            except OverflowError:
                return False

        def _forecast(args):
            # One sample per seed; the samples are the forecast (OMNI-315).
            if cand_worker is None or cand_sw is None:
                out = [entry_fn(*copy.deepcopy(args), seed=s) for s in sample_seeds]
            else:
                try:
                    replies = cand_worker.call(
                        [list(args) for _ in sample_seeds], fn={entry!r},
                        kwargs=[{{"seed": s}} for s in sample_seeds],
                    ).results
                except cand_sw.WorkerTimeout as exc:
                    cand_sw._end(cand_sw.PROXY_EXIT_TIMEOUT, f"{entry}(): {{exc}}")
                except cand_sw.WorkerError as exc:
                    raise canon.CandidateRaised(f"the candidate raised: {{exc}}") from None
                out = []
                for reply in replies:
                    if not reply.ok:
                        raise canon.CandidateRaised(
                            f"the candidate raised: {{reply.error or 'the call failed'}}")
                    out.append(canon.canonical(reply.value))
            if not all(_number(v) for v in out):
                raise AssertionError("a sampled forecast is numbers, and a sample is not one")
            return [float(v) for v in out]

        def _resolve(name):
            # Contract-local wins over the shared library.
            found = getattr(oracle, name, None) if oracle else None
            return found if found is not None else getattr(shared, name, None)

        for inv in {plan!r}:
            factory = _resolve(inv["strategy"])
            predicate = _resolve(inv["check"])
            if not callable(factory) or not callable(predicate):
                missing = inv["strategy"] if not callable(factory) else inv["check"]
                print("UNRESOLVED", inv["name"], missing)
                sys.exit({EXIT_UNRESOLVED})

            try:
                strategy = factory()
            except Exception as exc:
                print("STRATEGY", inv["name"], exc)
                sys.exit({EXIT_STRATEGY_ERROR})

            wants_impl = len(inspect.signature(predicate).parameters) >= 3
            impl = Impl(module=cand, entry=entry_fn)

            @_seed({seed!r})
            @settings(
                max_examples={examples!r},
                database=None,          # the seed is the only reproduction handle
                deadline=None,          # a slow candidate is the benchmark's problem
                suppress_health_check=list(HealthCheck),
            )
            @given(strategy)
            # Closure capture rather than default arguments: Hypothesis refuses
            # to apply @given to a function with defaults, and the usual
            # late-binding hazard does not apply because prop() is defined and
            # called within one iteration.
            def prop(args):
                # The candidate gets a copy (OMNI-47, M10): the predicate judges
                # the output against `args`, and a candidate that emptied its
                # input and returned [] was a sorted permutation of what was left.
                try:
                    output = (_forecast(args) if sample_seeds is not None
                              else entry_fn(*copy.deepcopy(args)))
                    held = predicate(args, output, impl) if wants_impl else predicate(args, output)
                except canon.NotPlainError as exc:
                    raise AssertionError(
                        f"{{inv['name']}}: output is not a plain value for args={{args!r}} "
                        f"({{exc}})"
                    ) from None
                except canon.CandidateRaised as exc:
                    raise AssertionError(f"{{inv['name']}}: {{exc}} for args={{args!r}}") from None
                assert held, f"{{inv['name']}} does not hold for args={{args!r}}"

            try:
                prop()
            except AssertionError as exc:
                # Hypothesis has already shrunk to a minimal counterexample by
                # the time it re-raises, and the assertion message carries it.
                #
                # Only that first line is reported. Hypothesis also attaches an
                # "Explanation:" note derived from coverage, which varies between
                # runs of the *same* seed — including it would make the recorded
                # reason unstable and quietly break the reproducibility the seed
                # exists to provide.
                message = str(exc).strip().splitlines()
                print("VIOLATED", json.dumps({{
                    "invariant": inv["name"],
                    "counterexample": message[0] if message else "",
                }}))
                sys.exit({EXIT_VIOLATED})

        def _bad_scenario(name, at, why):
            print("BADSCENARIO", json.dumps({{"scenario": name, "scenario_seed": at,
                                              "why": why}}))
            sys.exit({EXIT_BAD_SCENARIO})

        def _out_of_bounds(name, at, what):
            print("OUTOFBOUNDS", json.dumps({{"scenario": name, "scenario_seed": at,
                                              "bound": what}}))
            sys.exit({EXIT_OUT_OF_BOUNDS})

        for sb in bounds:
            scenario_fn = _resolve(sb["scenario"])
            if not callable(scenario_fn):
                print("UNRESOLVED", sb["name"], sb["scenario"])
                sys.exit({EXIT_UNRESOLVED})
            checks = [scoring.Bound(**b) for b in sb["bounds"]]
            for at in sb["seeds"]:
                try:
                    cases = scenario_fn(at)
                except Exception as exc:
                    _bad_scenario(sb["name"], at, f"it raised {{type(exc).__name__}}: {{exc}}")
                if (not isinstance(cases, dict) or not cases
                        or not all(isinstance(a, (list, tuple)) for a in cases.values())):
                    _bad_scenario(sb["name"], at, "it gave no {{case: args}} dict")
                try:
                    samples_by_case = {{case: _forecast(args) for case, args in cases.items()}}
                except (AssertionError, canon.NotPlainError) as exc:
                    lines = str(exc).strip().splitlines()
                    _out_of_bounds(sb["name"], at, lines[0] if lines else "no forecast")
                try:
                    broken = scoring.first_broken(samples_by_case, checks)
                except ValueError as exc:
                    _bad_scenario(sb["name"], at, str(exc))
                if broken is not None:
                    _out_of_bounds(sb["name"], at, broken.describe() + " does not hold")

        print({verdict!r})
        """
    )


def plan_entry(invariant: Invariant) -> dict[str, Any]:
    """One :func:`build_script` plan entry for *invariant*."""
    return {
        "name": invariant.name,
        "strategy": invariant.strategy,
        "check": invariant.check,
    }
