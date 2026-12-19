"""scripts/phase_c_demo.py — Phase C's milestone: sampled forecasts pass or fail (OMNI-317).

    poetry run python scripts/phase_c_demo.py            # the default seed
    poetry run python scripts/phase_c_demo.py --seed 7

Builds a seeded synthetic stochastic contract in a temporary folder: a
forecast ``forecast(n, seed)`` whose recorded outcome for question ``n`` is
``n`` plus a standard normal draw (the level rises by one each week), 30
held-out questions, a persistence baseline that answers last week's level
``n - 1``, and an invariant on the samples. Three candidates go
through :func:`sis.gauntlet.validate`, every gate in the subprocess sandbox:

- **calibrated** — knows the mean and the spread: accepted.
- **climatology** — the same wide forecast whatever the question, spread over
  every level the history has seen: calibrated, but no skill against the
  baseline, so rejected.
- **over-confident** — the right mean with a tenth of the spread: rejected as
  miscalibrated before skill is looked at.

No credentials, no network, no LLM, no file in ``specs/``. The contract is
judged exactly as a real one would be (docs/OMNITRACK_VISION.md §3 E2); the
calibration band is two standard errors, so another ``--seed`` may by chance
reject the calibrated model, which is what such a band is for.

Exit 0 if every candidate got the verdict it demonstrates; 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import random
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis import gauntlet  # noqa: E402
from sis.backtest import FIXTURE_SCHEMA, Backtest, BacktestSkill, Split  # noqa: E402
from sis.contract import Determinism, FeatureContract  # noqa: E402
from sis.invariant import Invariant  # noqa: E402

DEFAULT_SEED = 11
QUESTIONS = 30
SAMPLED_RUNS = 32

ORACLE = '''\
"""The demo contract's oracle: its baseline and the strategy and law of its invariant."""
from hypothesis import strategies as st


def persistence(n):
    # Last week's level: the level rises by one a week, so it lags by one.
    return float(n - 1)


def questions():
    return st.tuples(st.integers(1, 30))


def finite_and_plausible(args, samples):
    return all(-100.0 < s < 130.0 for s in samples)
'''

ACCEPTANCE = '''\
"""The demo contract's acceptance tests: a number, reproducible under its seed."""
import target


def test_a_sample_is_a_number():
    assert isinstance(target.forecast(5, seed=1), float)


def test_the_same_seed_gives_the_same_sample():
    assert target.forecast(5, seed=7) == target.forecast(5, seed=7)
'''

CALIBRATED = '''\
import random


def forecast(n: int, seed: int = 0) -> float:
    # Its own draw for every question: the gauntlet asks each with the same seeds.
    return n + random.Random(f"{seed}/{n}").gauss(0.0, 1.0)
'''

CLIMATOLOGY = f'''\
import random


def forecast(n: int, seed: int = 0) -> float:
    r = random.Random(f"{{seed}}/{{n}}")
    return r.uniform(0.5, {QUESTIONS}.5) + r.gauss(0.0, 1.0)
'''

OVER_CONFIDENT = CALIBRATED.replace("1.0)", "0.1)")


@dataclass(frozen=True)
class Candidate:
    """One demo candidate and the verdict it is there to show."""

    name: str
    source: str
    accepted: bool
    reason: str = ""   # a phrase the rejection must carry


CANDIDATES = (
    Candidate("calibrated", CALIBRATED, accepted=True),
    Candidate("climatology", CLIMATOLOGY, accepted=False, reason="did not beat the baseline"),
    Candidate("over-confident", OVER_CONFIDENT, accepted=False, reason="not calibrated"),
)


@dataclass(frozen=True)
class Outcome:
    """What the gauntlet made of one candidate."""

    name: str
    result: gauntlet.Result
    as_expected: bool


def history(seed: int) -> list[float]:
    """The recorded outcome of each question: ``n`` plus a standard normal draw. Pure."""
    rng = random.Random(seed)
    return [n + rng.gauss(0.0, 1.0) for n in range(1, QUESTIONS + 1)]


def _write(path: pathlib.Path, body: object) -> str:
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def build_contract(workdir: pathlib.Path, *, seed: int) -> FeatureContract:
    """Write the demo contract's files under *workdir* and return the contract."""
    oracle = workdir / "oracle.py"
    oracle.write_text(ORACLE, encoding="utf-8")
    tests = workdir / "test_forecast.py"
    tests.write_text(ACCEPTANCE, encoding="utf-8")
    episodes = []
    for n, value in enumerate(history(seed), start=1):
        fixture = _write(workdir / f"q{n:02d}.json", {"schema": FIXTURE_SCHEMA, "args": [n]})
        expect = _write(workdir / f"a{n:02d}.json", {"schema": FIXTURE_SCHEMA, "value": value})
        episodes.append(Backtest(name=f"question-{n:02d}", fixture=fixture, expect=expect,
                                 split=Split.HOLDOUT))
    return FeatureContract(
        name="phase_c_demo",
        spec_ref="demo",
        entry="forecast",
        entry_module=str(workdir / "forecast.py"),
        acceptance_tests=str(tests),
        public_api=("forecast",),
        oracle_path=str(oracle),
        backtests=tuple(episodes),
        skill=BacktestSkill(baseline="persistence", margin=0.10),
        determinism=Determinism.STOCHASTIC,
        sampled_runs=SAMPLED_RUNS,
        invariants=(Invariant("finite_and_plausible", "questions", "finite_and_plausible"),),
        invariant_examples=20,
    )


def judged(candidate: Candidate, result: gauntlet.Result) -> bool:
    """Whether *result* is the verdict *candidate* demonstrates. Pure."""
    if candidate.accepted:
        return result.passed
    return not result.passed and candidate.reason in result.reason


def run(workdir: pathlib.Path, *, seed: int) -> list[Outcome]:
    """Judge every demo candidate against the seeded contract built under *workdir*."""
    spec = build_contract(workdir, seed=seed)
    outcomes = []
    for candidate in CANDIDATES:
        result = gauntlet.validate(candidate.source, contract=spec, seed=seed)
        outcomes.append(Outcome(candidate.name, result, judged(candidate, result)))
    return outcomes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help="seeds the recorded history and the gauntlet's samples")
    args = parser.parse_args(argv)
    print(f"Phase C demo: {QUESTIONS} held-out questions, {SAMPLED_RUNS} samples each, "
          f"seed {args.seed}\n")
    with tempfile.TemporaryDirectory(prefix="phase_c_demo_") as tmp:
        outcomes = run(pathlib.Path(tmp), seed=args.seed)
    for outcome in outcomes:
        verdict = "ACCEPTED" if outcome.result.passed else "REJECTED"
        mark = "" if outcome.as_expected else "   <-- not the verdict it demonstrates"
        print(f"{outcome.name:<15} {verdict}  {outcome.result.reason}{mark}")
    wrong = [o.name for o in outcomes if not o.as_expected]
    if wrong:
        print(f"\nUnexpected verdicts: {', '.join(wrong)}")
        return 1
    print("\nEvery candidate got the verdict it demonstrates.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
