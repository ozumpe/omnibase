"""OMNI-317: Phase C's demo, three sampled forecasts through the gauntlet.

The demo is ``scripts/phase_c_demo.py``. A seeded synthetic stochastic
contract judges a calibrated skilful model (accepted), an always-climatology
model (rejected for no skill) and an over-confident one (rejected as
miscalibrated), each through ``gauntlet.validate`` in the subprocess sandbox,
with no credentials.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
from typing import Any

import pytest

from sis.contract import Determinism
from sis.paths import PROJECT_ROOT


@pytest.fixture(scope="module")
def demo() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        "phase_c_demo", PROJECT_ROOT / "scripts" / "phase_c_demo.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up in sys.modules while they are built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def demo_outcomes(
    demo: types.ModuleType, tmp_path_factory: pytest.TempPathFactory,
) -> list[Any]:
    # Run the three full gauntlet validations once per module (kept on one
    # xdist worker via _OWN_GROUP_MODULES in conftest.py).
    return list(demo.run(tmp_path_factory.mktemp("phase_c_demo"), seed=demo.DEFAULT_SEED))


def test_the_demo_contract_is_stochastic_and_judged_on_held_out_history(
    demo: types.ModuleType, tmp_path: pathlib.Path,
) -> None:
    spec = demo.build_contract(tmp_path, seed=demo.DEFAULT_SEED)
    assert spec.determinism is Determinism.STOCHASTIC
    assert spec.skill is not None
    assert len(spec.backtests) >= spec.calibration.min_questions
    assert all(pathlib.Path(bt.fixture).is_file() for bt in spec.backtests)


def test_the_recorded_history_is_reproducible_from_the_seed(
    demo: types.ModuleType, tmp_path: pathlib.Path,
) -> None:
    assert demo.history(demo.DEFAULT_SEED) == demo.history(demo.DEFAULT_SEED)
    assert demo.history(demo.DEFAULT_SEED) != demo.history(demo.DEFAULT_SEED + 1)


def test_each_candidate_gets_the_verdict_it_demonstrates(
    demo: types.ModuleType, demo_outcomes: list[Any],
) -> None:
    outcomes = {o.name: o for o in demo_outcomes}
    assert set(outcomes) == {"calibrated", "climatology", "over-confident"}
    assert outcomes["calibrated"].result.passed
    assert outcomes["calibrated"].result.seed == demo.DEFAULT_SEED, "a pass carries its seed"
    clim = outcomes["climatology"].result
    assert not clim.passed and "did not beat the baseline" in clim.reason
    assert "not calibrated" not in clim.reason
    over = outcomes["over-confident"].result
    assert not over.passed and "not calibrated" in over.reason
    assert all(o.as_expected for o in outcomes.values())


def test_main_prints_each_verdict_and_exits_zero(
    demo: types.ModuleType,
    demo_outcomes: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[pathlib.Path, int]] = []

    def _run(workdir: pathlib.Path, *, seed: int) -> list[Any]:
        seen.append((workdir, seed))
        return demo_outcomes

    monkeypatch.setattr(demo, "run", _run)
    assert demo.main([]) == 0
    assert len(seen) == 1 and seen[0][1] == demo.DEFAULT_SEED
    out = capsys.readouterr().out
    for name in ("calibrated", "climatology", "over-confident"):
        assert name in out
    assert "ACCEPTED" in out and out.count("REJECTED") == 2
