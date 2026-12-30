"""A deploy slot per contract: one PR's decision never touches another's (OMNI-357).

The real DevOps, SelfModel and Workspace classes, called in this process
through a stand-in for Ray, so every ordering is cheap to run.
"""

from __future__ import annotations

import itertools
import random
import types
from typing import Any

import pytest

pytest.importorskip("ray")

from sis import loop, roles  # noqa: E402
from sis.adapters_real import RealCloud  # noqa: E402
from sis.contract import REGISTERED_CONTRACTS  # noqa: E402
from sis.modelled_actors import MODELLED_ACTORS, ModelledActor  # noqa: E402
from sis.self_model import SelfModel, deployment_lines  # noqa: E402
from sis.workspace import Workspace  # noqa: E402

A, B = "sort", "sum_of_divisors"


def _handle(obj: Any) -> Any:
    class _Handle:
        def __getattr__(self, name: str) -> Any:
            return types.SimpleNamespace(remote=getattr(obj, name))
    return _Handle()


class Engine:
    """One process's DevOps and SelfModel over a VCS that outlives them."""

    def __init__(self) -> None:
        self.ws = Workspace.__ray_actor_class__()  # type: ignore[attr-defined]
        self.remembered: dict[str, tuple[str, str, str | None]] = {}
        self._boot()

    def _boot(self) -> None:
        self.sm = SelfModel.__ray_actor_class__()  # type: ignore[attr-defined]
        for spec in REGISTERED_CONTRACTS:
            self.sm.register_contract(spec)
        self.ws.clouds.clear()
        self.devops = object.__new__(roles.DevOps.__ray_actor_class__)  # type: ignore[attr-defined]
        self.devops._ws, self.devops._sm = _handle(self.ws), _handle(self.sm)
        self.devops._serve_clouds, self.devops._pr_backend = {}, {}

    def restart(self) -> None:
        """A new process: nothing in memory but the remembered PRs, adopted again."""
        self._boot()
        for pr_id, version, contract in list(self.remembered.values()):
            self.devops.adopt_pending(pr_id, version, contract)

    def open(self, contract: str | None, n: int = 1) -> str:
        """A cycle's PR for *contract*, canaried and awaiting a human."""
        branch = self.ws.create_branch(f"feature/{contract}-{n}", "develop").name
        title = f"Optimise {contract}: 1 step (OMNI-1)" if contract else "edited by a human"
        pr = self.ws.open_pr(branch, title, "code", "runtime/target.py")
        if contract:
            self.sm.set_pr_contract(pr.id, contract)
        version = self.devops.canary(pr.id, 0.001)["version"]
        self.remembered[pr.id] = (pr.id, version, contract)
        return str(pr.id)

    def merge(self, pr_id: str) -> dict[str, Any]:
        self.ws.vcs.simulate_human_merge(pr_id)
        self.remembered.pop(pr_id)
        return dict(self.devops.observe_merge(pr_id))

    def close(self, pr_id: str) -> dict[str, Any]:
        self.ws.close_pr(pr_id, "declined")
        self.remembered.pop(pr_id)
        return dict(self.devops.observe_merge(pr_id))

    def held(self, running: str, per_contract: bool = True) -> str | None:
        return loop.holding_canary(self.sm.deployments(), running, per_contract=per_contract)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    monkeypatch.setattr(roles.ray, "get", lambda value: value)
    return Engine()


@pytest.mark.parametrize("restarted", [False, True])
def test_a_waiting_pr_leaves_the_other_contract_free(engine: Engine, restarted: bool) -> None:
    engine.open(A)
    if restarted:
        engine.restart()
    assert engine.held(A) is not None
    assert engine.held(B) is None
    assert engine.held(B, per_contract=False) is not None, "off: any open PR holds, as before"


@pytest.mark.parametrize("restarted", [False, True])
def test_merging_one_promotes_only_it(engine: Engine, restarted: bool) -> None:
    a, b = engine.open(A), engine.open(B)
    if restarted:
        engine.restart()
    before = engine.sm.deployment(B)
    seen = engine.merge(a)
    assert seen["promoted"] is True and seen["contract"] == A
    assert engine.sm.deployment(A)["live_version"] == seen["version"]
    assert engine.ws.live_version(A) == seen["version"] and engine.ws.live_version(B) is None
    assert engine.held(A) is None
    assert engine.sm.deployment(B) == before and before["pending_pr"] == b


@pytest.mark.parametrize("restarted", [False, True])
def test_closing_one_releases_only_it(engine: Engine, restarted: bool) -> None:
    a, b = engine.open(A), engine.open(B)
    if restarted:
        engine.restart()
    before = engine.sm.deployment(A)
    assert engine.close(b)["released"] is True
    assert engine.held(B) is None
    assert engine.sm.deployment(A) == before and before["pending_pr"] == a


def test_a_pr_of_no_known_contract_holds_every_contract(engine: Engine) -> None:
    pr_id = engine.open(None)
    assert engine.held(A) and engine.held(B)
    engine.open(A)
    engine.close(pr_id)
    assert engine.held(A) and engine.held(B) is None


def test_a_second_pr_of_one_contract_does_not_take_its_slot(engine: Engine) -> None:
    first = engine.open(A)
    outcome = engine.devops.adopt_pending("PR-other", "x@PR-other", A)
    assert outcome["adopted"] is False
    assert engine.sm.deployment(A)["pending_pr"] == first


def test_an_operators_release_frees_only_the_version_named(engine: Engine) -> None:
    a, b = engine.open(A), engine.open(B)
    engine.devops.retire_canary(engine.remembered[a][1])
    assert engine.held(A) is None and engine.sm.deployment(B)["pending_pr"] == b


def test_no_ordering_changes_the_other_contracts_slot(engine: Engine) -> None:
    # Every way two PRs can be opened and decided, with a restart anywhere,
    # then longer random runs. After each event the other contract's slot is
    # what it was. A restart forgets what was live in both, and keeps both holds.
    scripts = [list(order) for ends in itertools.product(["merge", "close"], repeat=2)
               for order in itertools.permutations(
                   [(A, "open"), (B, "open"), (A, ends[0]), (B, ends[1]), ("", "restart")])
               if order.index((A, "open")) < order.index((A, ends[0]))
               and order.index((B, "open")) < order.index((B, ends[1]))]
    rng = random.Random(357)
    scripts += [[(rng.choice([A, B]), rng.choice(["open", "merge", "close"]))
                 if rng.random() > 0.15 else ("", "restart") for _ in range(25)]
                for _ in range(40)]
    for script in scripts:
        run, waiting = Engine(), {A: "", B: ""}
        for n, (contract, event) in enumerate(script):
            before = {c: run.sm.deployment(c) for c in (A, B)}
            live = {c: run.ws.live_version(c) for c in (A, B)}
            if event == "restart":
                run.restart()
                for c in (A, B):
                    after = run.sm.deployment(c)
                    assert after["pending_pr"] == before[c]["pending_pr"], script[:n + 1]
                    assert after["slots"]["green"] == before[c]["slots"]["green"]
                continue
            if (event == "open") == bool(waiting[contract]):
                continue  # one waiting PR per contract, and only a waiting one is decided
            if event == "open":
                waiting[contract] = run.open(contract, n)
            else:
                getattr(run, event)(waiting[contract])
                waiting[contract] = ""
            other = B if contract == A else A
            assert run.sm.deployment(other) == before[other], script[:n + 1]
            assert run.ws.live_version(other) == live[other]
            assert (run.sm.deployment(contract)["pending_pr"] or "") == waiting[contract]
            for c in (A, B):
                assert (run.held(c) is not None) == bool(waiting[c])


def test_the_recording_aws_adapter_is_one_per_contract(engine: Engine) -> None:
    engine.ws._new_cloud = lambda: RealCloud(engine.ws._tel)
    engine.ws.promote("v1", A)
    assert engine.ws.live_version(A) == "v1" and engine.ws.live_version(B) is None


def test_with_one_contract_the_whole_engines_view_is_its_slot(engine: Engine) -> None:
    pr_id = engine.open(A)
    version = engine.remembered[pr_id][1]
    assert engine.sm.deployment() == {
        "slots": {"blue": None, "green": version}, "live_version": None,
        "pending_pr": pr_id, "pending_contract": A}
    engine.merge(pr_id)
    assert engine.sm.deployment() == {
        "slots": {"blue": version, "green": None}, "live_version": version,
        "pending_pr": None, "pending_contract": None}


def test_the_longest_held_canary_comes_first(engine: Engine) -> None:
    a = engine.open(A)
    b = engine.open(B)
    assert engine.sm.deployment()["pending_pr"] == a
    engine.merge(a)
    engine.open(A, 2)
    assert engine.sm.deployment()["pending_pr"] == b


# --- what the operator sees -----------------------------------------------------


def _actor(name: str, *contracts: str) -> ModelledActor:
    return ModelledActor(name=name, target=f"series.{name}", unit="u", contracts=contracts,
                         live=contracts[0])


def test_one_line_per_actor(engine: Engine) -> None:
    engine.merge(engine.open(A))
    waiting = engine.open(B)
    actors = (_actor("price", A), _actor("stocks", B), _actor("idle", "c"))
    price, stocks, idle = deployment_lines(engine.sm.deployments(), actors)
    assert price.startswith("price: live feature/sort-1@") and "no PR waiting" in price
    assert stocks.startswith("stocks: ") and f"PR {waiting} waits" in stocks
    assert idle == "idle: nothing promoted, no PR waiting"


def test_a_contract_no_actor_declares_and_an_unknown_one_get_lines(engine: Engine) -> None:
    engine.open(A)
    unknown = engine.open(None)
    lines = deployment_lines(engine.sm.deployments(), (_actor("price", B),))
    assert [line.split(":")[0] for line in lines] == [
        "price", A, "unknown contract (holds every contract)"]
    engine.merge(unknown)
    after = deployment_lines(engine.sm.deployments(), (_actor("price", B),))
    assert [line.split(":")[0] for line in after] == ["price", A, "unknown contract"]


def test_admin_status_reads_the_remembered_prs_when_no_loop_runs(tmp_path: Any) -> None:
    from sis import admin, episodic, org

    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    org.remember_pending_pr(store, {
        "status": "verified_awaiting_human_merge", "pr_id": "11",
        "contract": "ca_price_wholesale", "canary": {"version": "feature/x@11"}}, repo="o/r")
    lines = admin.saved_deployment_lines(store)
    assert lines[0].startswith("ca_price: ca_price_wholesale") and "PR 11 waits" in lines[0]
    # One line per declared actor (OMNI-360 declared a second); only California's has a PR.
    assert [line.split(":")[0] for line in lines] == [a.name for a in MODELLED_ACTORS]
    assert all("no PR waiting" in line for line in lines[1:])
