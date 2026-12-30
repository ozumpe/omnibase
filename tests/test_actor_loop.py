"""OMNI-358 end to end: one loop, two stub actors, each with stops of its own.

Its own module and a fresh cluster. Copies of ``roman`` stand in for the
modelled actors' contracts; the real SWE, QA and gauntlet judge.
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from sis import config, episodic, gauntlet, holdout, loop, org, workbench  # noqa: E402
from sis.backtest import FIXTURE_SCHEMA, Backtest  # noqa: E402
from sis.contract import ROMAN  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402
from sis.policy import DEFAULT_TARGET_PATHS  # noqa: E402

_GOOD = (PROJECT_ROOT / "runtime/candidates/roman.py").read_text(encoding="utf-8")
_NAMES = ("act_built", "act_wrong", "act_exam", "act_other", "act_share")


@pytest.fixture(scope="module")
def workdir() -> Iterator[pathlib.Path]:
    with tempfile.TemporaryDirectory(
            dir=PROJECT_ROOT / "runtime", prefix="_test_actors_") as tmp:
        yield pathlib.Path(tmp)


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


@pytest.fixture(scope="module")
def handles(workdir: pathlib.Path) -> Iterator[dict[str, Any]]:
    # Read by the actors when they are created, so set before bootstrap.
    before = os.environ.get("SIS_TARGET_PATHS")
    os.environ["SIS_TARGET_PATHS"] = ",".join(
        [*DEFAULT_TARGET_PATHS, *(_rel(workdir / f"{name}.py") for name in _NAMES)])
    ray.shutdown()
    try:
        yield org.bootstrap()
    finally:
        ray.shutdown()
        if before is None:
            os.environ.pop("SIS_TARGET_PATHS", None)
        else:
            os.environ["SIS_TARGET_PATHS"] = before


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    titles: list[str] = []
    real = org.page

    def page(ws: Any, store: Any, severity: Any, title: str, body: str) -> dict[str, str]:
        titles.append(title)
        return real(ws, store, severity, title, body)

    monkeypatch.setattr(org, "page", page)
    return titles


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
          handles: dict[str, Any]) -> Iterator[episodic.JsonlEpisodicStore]:
    log = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    monkeypatch.setattr(episodic, "get_episodic_store", lambda kind=None: log)
    monkeypatch.setattr(holdout, "HISTORY_DIR", tmp_path / "history")
    ray.get(handles["CEO"].reset_breaker.remote())
    yield log
    config.reset_config_cache()


def _register(handles: dict[str, Any], workdir: pathlib.Path, name: str, answer: str,
              **fields: Any) -> Any:
    stub = workdir / f"{name}_stub.py"
    stub.write_text(answer, encoding="utf-8")
    spec = replace(ROMAN, name=name, entry_module=_rel(workdir / f"{name}.py"),
                   stub_candidate_path=str(stub), invariant_examples=10, **fields)
    ray.get(handles["SelfModel"].register_contract.remote(spec))
    return spec


def _serve(handles: dict[str, Any], names: tuple[str, ...], **kwargs: Any
           ) -> list[tuple[str, str]]:
    actors = [loop.ActorIntake(n, loop.repeat(f"Build {n}", "Build it.")) for n in names]
    results = loop.serve(handles, actors=actors, interval_s=0.0, watch_merges=False,
                         one_canary_in_flight=False, **kwargs)
    return [(r["contract"], r["status"]) for r in results]


def test_one_converges_and_the_other_carries_on(
        handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
        pages: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    _register(handles, workdir, "act_built", _GOOD)
    (workdir / "act_built.py").write_text(_GOOD, encoding="utf-8")   # built already
    _register(handles, workdir, "act_wrong", _GOOD.replace(
        'return "".join(parts)', 'return "".join(parts).lower()'))
    ran = _serve(handles, ("act_built", "act_wrong"), converged_after=2, max_cycles=5)
    assert ran == [("act_built", "no_gain"), ("act_wrong", "rolled_back"),
                   ("act_built", "no_gain"), ("act_wrong", "rolled_back"),
                   ("act_wrong", "rolled_back")]
    assert [p for p in pages if "modelled actor done" in p] == [
        "modelled actor done: act_built has converged (2 cycle(s) in a row found "
        "nothing to improve)"]
    # The breaker is global: three failures in a row over all actors trip it,
    # though a converged sibling's neutral cycles lie between them.
    assert ray.get(handles["CEO"].breaker_open.remote())
    out = capsys.readouterr().out
    assert "[loop] act_built: 2 cycle(s)" in out and "[loop] act_wrong: 3 cycle(s)" in out


def test_one_spends_its_holdout_budget_and_the_other_is_still_judged(
        handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
        pages: list[str]) -> None:
    def exam(name: str) -> tuple[Backtest, ...]:
        fixture, expect = workdir / f"{name}.json", workdir / f"{name}.expect.json"
        fixture.write_text(json.dumps({"schema": FIXTURE_SCHEMA, "args": [4]}))
        expect.write_text(json.dumps({"schema": FIXTURE_SCHEMA, "value": "IV"}))
        return (Backtest(name="w1", fixture=str(fixture), expect=str(expect)),)

    _register(handles, workdir, "act_exam", _GOOD, holdout_budget=1, backtests=exam("act_exam"))
    _register(handles, workdir, "act_other", _GOOD, holdout_budget=5,
              backtests=exam("act_other"))
    ran = _serve(handles, ("act_exam", "act_other"), max_cycles=4)
    assert ran[:3] == [("act_exam", "verified_awaiting_human_merge"),
                       ("act_other", "verified_awaiting_human_merge"),
                       ("act_exam", "holdout_spent")]
    assert ran[3][0] == "act_other" and ran[3][1] != "holdout_spent"
    assert pages.count("holdout budget spent: act_exam") == 1
    assert not any("holdout budget spent: act_other" in p for p in pages)


def test_the_loop_ends_when_every_turn_is_over(
        handles: dict[str, Any], store: episodic.JsonlEpisodicStore,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[tuple[str, float]] = []

    def cycle(*args: Any, contract_name: str, allowance_usd: float, **kwargs: Any
              ) -> dict[str, Any]:
        seen.append((contract_name, allowance_usd))
        return {"status": "no_gain", "contract": contract_name}

    monkeypatch.setattr(org, "run_cycle", cycle)
    left = loop._left(ray.get(handles["CEO"].economics.remote()))
    _serve(handles, ("act_built", "act_wrong"), converged_after=1)     # no max_cycles
    # The first may spend its half; the second, alone by then, all of it.
    assert seen == [("act_built", pytest.approx(left / 2, abs=1e-5)),
                    ("act_wrong", pytest.approx(left, abs=1e-5))]
    assert "every modelled actor's turn is over" in capsys.readouterr().out


def test_an_idle_batch_run_ends_and_a_loop_needs_one_kind_of_intake(
        handles: dict[str, Any], store: episodic.JsonlEpisodicStore) -> None:
    quiet = [loop.ActorIntake(n, lambda: None) for n in ("act_built", "act_wrong")]
    assert loop.serve(handles, actors=quiet, interval_s=0.0, stop_when_idle=True,
                      one_canary_in_flight=False) == []
    with pytest.raises(ValueError, match="a trigger, or the actors"):
        loop.serve(handles)


@pytest.mark.parametrize(("cost", "retried"), [(0.2, True), (0.5, False)])
def test_a_share_lowers_what_a_workbench_proposal_and_its_retry_may_spend(
        handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
        pages: list[str], monkeypatch: pytest.MonkeyPatch, cost: float, retried: bool) -> None:
    spec = _register(handles, workdir, "act_share", _GOOD)
    monkeypatch.setenv("SIS_PROPOSER_BACKEND", "anthropic")
    monkeypatch.setattr(workbench, "applies", lambda *a: True)
    monkeypatch.setattr(workbench, "refusal", lambda *a: None)
    monkeypatch.setattr(gauntlet, "ensure_sandbox_allows_proposer", lambda: None)
    config.reset_config_cache()
    full, least = org.reserved_usd(spec), org.least_usd(spec)
    assert least < 1.25 < full, "half of a $2.50 cap: less than usual, and enough"
    review = full - float(config.get("proposer.workbench_spend_usd"))
    asked: list[tuple[float, float]] = []

    def implement(*args: Any, spend_usd: float | None = None, **kwargs: Any) -> Any:
        assert spend_usd is not None
        reserved = ray.get(handles["CEO"].state_snapshot.remote())["reserved_usd"]
        asked.append((spend_usd, reserved))
        return ray.put({"passed": False, "reason": "proposer: cut off", "pr_id": None,
                        "cost_usd": cost, "contract": spec.name, "cut_off": len(asked) == 1,
                        "cut_off_limit": "output", "usage": {"output_limit": 16000}})

    swe = SimpleNamespace(implement=SimpleNamespace(remote=implement),
                          already_built=handles["SWE"].already_built)
    result = org.run_cycle({**handles, "SWE": swe}, "t", "b", contract_name=spec.name,
                           allowance_usd=1.25)
    assert asked[0] == (pytest.approx(1.25 - review), pytest.approx(1.25))
    assert len(asked) == (2 if retried else 1)
    if retried:
        assert asked[1] == (pytest.approx(1.25 - cost - review), pytest.approx(1.25 - cost))
    else:
        assert "would pass the $1.25 this actor may spend" in result["reason"]
    # Too little for any cycle: refused, and nothing is asked for — without paging
    # CRITICAL "spend cap reached" when only the actor's share was too small (OMNI-398).
    ray.get(handles["CEO"].reset_breaker.remote())
    pages_before = list(pages)
    refused = org.run_cycle({**handles, "SWE": swe}, "t", "b", contract_name=spec.name,
                            allowance_usd=least - 0.01)
    assert refused["status"] == "budget_denied" and refused.get("share_denied") is True
    assert len(asked) == (2 if retried else 1)
    assert pages == pages_before
    assert "actor budget share reached" in org.cycle_summary(refused)
    assert "budget share" in (loop.budget_stop_note(refused) or "")


def test_unrelated_offline_spend_is_not_charged_to_the_first_actors_share(
        handles: dict[str, Any], workdir: pathlib.Path, store: episodic.JsonlEpisodicStore,
        capsys: pytest.CaptureFixture[str]) -> None:
    """OMNI-399: offline spend synced inside run_cycle is not billed to that actor's share."""
    _register(handles, workdir, "act_built", _GOOD)
    _register(handles, workdir, "act_wrong", _GOOD)
    state = ray.get(handles["CEO"].state_snapshot.remote())
    # Simulate an offline tool advancing saved CEO spend by $0.40 on disk before tick 1.
    store.save_state("ceo", {
        **state,
        "spent_usd": float(state["spent_usd"]) + 0.40,
        "version": int(state["version"]) + 1,
    })
    ran = _serve(handles, ("act_built", "act_wrong"), max_cycles=1)
    assert len(ran) == 1
    out = capsys.readouterr().out
    assert "[loop] act_built: 1 cycle(s), spent $0.0000," in out
