"""OMNI-358: whose cycle runs next among several modelled actors, and what it may spend."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sis import actor_log, admin, budget_share, episodic, error_series, loop, modelled_actors, roles
from sis.budget_share import Asking
from sis.contract import CA_PRICE_PERSISTENCE
from sis.episodic import EpisodicEvent
from sis.modelled_actors import CA_PRICE, ModelledActor
from sis.policy import ChangeTier, classify
from tests.test_parallel import _ceo

EQUAL = {"a": 1.0, "b": 1.0}
STOCKS = ModelledActor(name="stocks", target="SIM.STOCKS.W", unit="Thousand Barrels",
                       contracts=("stocks_next_week",), live="stocks_next_week")


def _usd(amount: float) -> Any:
    return pytest.approx(amount, abs=1e-5)


def _ask(name: str, trigger: str = "", cycles: int = 0, least: float = 0.5) -> Asking:
    return Asking(name, trigger, cycles, least)


def _grant(*asking: Asking, spent: Mapping[str, float] | None = None, left: float = 2.0,
           shares: Mapping[str, float] | None = None) -> budget_share.Grant | None:
    return budget_share.grant(asking, shares=shares or EQUAL, spent=spent or {}, pool_usd=2.0,
                              left_usd=left)


# -- the share rule --------------------------------------------------------------------

def test_the_share_rule_is_forbidden_to_the_loop() -> None:
    assert classify("sis/budget_share.py") is ChangeTier.FORBIDDEN


def test_a_breached_budget_goes_before_a_decayed_skill() -> None:
    first = _grant(_ask("a", "skill_decay"), _ask("b", "error_budget", cycles=5))
    assert first is not None and first.name == "b"
    both = _grant(_ask("a", ""), _ask("b", "error_budget+skill_decay"))
    assert both is not None and both.name == "b"


def test_equals_take_turns_then_go_in_the_order_declared() -> None:
    assert (g := _grant(_ask("a"), _ask("b"))) is not None and g.name == "a"
    assert (g := _grant(_ask("a", cycles=1), _ask("b"))) is not None and g.name == "b"


def test_a_share_holds_only_while_a_sibling_has_work() -> None:
    contested = _grant(_ask("a"), _ask("b"))
    assert contested is not None and contested.allowance_usd == _usd(1.0)
    alone = _grant(_ask("a"))
    assert alone is not None and alone.allowance_usd == _usd(2.0)


def test_an_actor_out_of_share_waits_and_goes_on_once_its_sibling_is_done() -> None:
    spent = {"a": 0.8}
    waits = _grant(_ask("a", "error_budget"), _ask("b", cycles=3), spent=spent, left=1.2)
    assert waits is not None and waits.name == "b"
    goes_on = _grant(_ask("a", "error_budget"), spent=spent, left=1.2)
    assert goes_on is not None and goes_on.allowance_usd == _usd(1.2)
    assert _grant(_ask("a"), _ask("b"), spent={"a": 0.8, "b": 0.7}, left=0.5) is None


def test_declared_shares_divide_the_pool() -> None:
    granted = _grant(_ask("a"), _ask("b"), shares={"a": 3.0, "b": 1.0})
    assert granted is not None and granted.allowance_usd == _usd(1.5)
    for bad in ({}, {"a": 0.0}, {"a": -1.0}, {"a": float("nan")}):
        with pytest.raises(ValueError, match="share"):
            budget_share.portions(bad)
    with pytest.raises(ValueError, match="share"):
        dataclasses.replace(STOCKS, share=0.0)


@settings(max_examples=300, deadline=None)
@given(data=st.data(), budget=st.floats(0.5, 5.0), before=st.floats(0.0, 1.0))
def test_no_order_passes_the_cap_nor_a_share_a_sibling_waits_for(
        data: st.DataObject, budget: float, before: float) -> None:
    """Work comes and goes in any order, each cycle costs at most its allowance,
    and the CEO's own ledger is asked for every one."""
    names = ["a", "b", "c"][:data.draw(st.integers(2, 3), label="actors")]
    shares = {n: data.draw(st.floats(0.1, 4.0), label=f"share {n}") for n in names}
    ceo = _ceo(budget_usd=budget, breaker_threshold=10**6, slo_min_spend_usd=1e9,
               state={"spent_usd": budget * before})
    work: dict[str, loop.Work] = {}

    def ask(name: str) -> loop.Work | None:
        return work.pop(name, None)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(roles.ray, "get", lambda value: value)
        pool = budget - ceo.state_snapshot()["spent_usd"]
        turns = loop.ActorTurns([loop.ActorIntake(n, lambda n=n: ask(n), share=shares[n])
                                 for n in names], pool_usd=pool, converged_after=10**6)
        part = budget_share.portions(shares)
        waiting: set[str] = set()   # work found and not yet run, affordable or not
        for _ in range(data.draw(st.integers(1, 12), label="ticks")):
            for name in data.draw(st.sets(st.sampled_from(names)), label="new work"):
                work[name] = loop.Work("t", "b", trigger=data.draw(
                    st.sampled_from(["", "error_budget", "skill_decay"])))
            left = budget - ceo.state_snapshot()["spent_usd"]
            needs = {n: usd for n in names
                     if (usd := data.draw(st.floats(0.01, 1.0), label="least")) <= left}
            asking = {n for n in needs if n in waiting or n in work}
            waiting |= asking
            turn = turns.next(needs, left_usd=left)
            if turn is None:
                assert not asking or set(turns.out_of_share) == asking
                continue
            name, most = turn.actor.contract, turn.allowance_usd
            assert needs[name] <= most <= left + 1e-9
            if asking - {name}:
                assert turns.spent[name] + most <= part[name] * pool + 1e-9
            assert ceo.reserve(most)
            cost = most * data.draw(st.floats(0.0, 1.0), label="cost")
            ceo.report_outcome(success=data.draw(st.booleans()), cost_usd=cost)
            turns.took(turn, {"status": "rolled_back"}, cost)
            waiting.discard(name)
            state = ceo.state_snapshot()
            assert state["spent_usd"] <= budget + 1e-9


def test_the_whole_rest_of_the_cap_is_granted_so_that_the_ceo_reserves_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # Found by the property test: 2.96 - 0.53 + 0.53 is more than 2.96 in floating
    # point, so the CEO refused, and paged for, a cycle it was asked to grant.
    monkeypatch.setattr(roles.ray, "get", lambda value: value)
    budget = 2.959829291316469
    ceo = _ceo(budget_usd=budget, slo_min_spend_usd=1e9)
    assert ceo.reserve(1.0)
    ceo.report_outcome(success=True, cost_usd=0.5272196)
    ceo.report_outcome(success=True, cost_usd=0.00000049)
    left = loop._left(ceo.economics())
    granted = budget_share.grant([_ask("a")], shares=EQUAL, spent={}, pool_usd=budget,
                                 left_usd=left)
    assert granted is not None and ceo.reserve(granted.allowance_usd)


# -- turns -----------------------------------------------------------------------------

def _turns(*names: str, after: int = 2, works: Mapping[str, list[loop.Work]] | None = None
           ) -> tuple[loop.ActorTurns, list[str]]:
    asked: list[str] = []

    def trigger(name: str) -> loop.Work | None:
        asked.append(name)
        if works is None:
            return loop.Work(name, "b")
        return works[name].pop(0) if works[name] else None

    return loop.ActorTurns([loop.ActorIntake(n, lambda n=n: trigger(n)) for n in names],
                           pool_usd=2.0, converged_after=after), asked


def test_work_that_waits_is_kept_and_its_trigger_not_asked_again() -> None:
    # A firing is handed out once: asked again, the trigger would say None.
    fired = {"a": [loop.Work("a", "b", trigger="skill_decay")],
             "b": [loop.Work("b", "b", trigger="error_budget")]}
    turns, asked = _turns("a", "b", works=fired)
    needs = {"a": 0.5, "b": 0.5}
    first = turns.next(needs, left_usd=2.0)
    assert first is not None and first.work.title == "b" and asked == ["a", "b"]
    turns.took(first, {"status": "rolled_back"}, 0.1)
    second = turns.next(needs, left_usd=1.9)
    assert second is not None and second.work.title == "a"
    assert asked == ["a", "b", "b"]
    assert turns.next(needs, left_usd=1.9) is None and turns.out_of_share == ()


def test_one_actor_converges_and_the_other_carries_on() -> None:
    turns, _ = _turns("a", "b")
    needs = {"a": 0.5, "b": 0.5}
    order = []
    for _ in range(5):
        turn = turns.next({n: needs[n] for n in turns.open()}, left_usd=2.0)
        assert turn is not None
        order.append(turn.actor.contract)
        status = "no_gain" if turn.actor.contract == "a" else "rolled_back"
        over = turns.took(turn, {"status": status}, 0.0)
        assert (over is not None) == (order.count("a") == 2 and order[-1] == "a")
    assert order == ["a", "b", "a", "b", "b"] and turns.open() == ["b"]
    assert "a has converged" in turns.ended["a"]


def test_a_refused_or_spent_actor_ends_its_own_turn_only() -> None:
    turns, _ = _turns("a", "b", after=9)
    for status in ("holdout_spent", "budget_denied"):
        name = turns.open()[0]
        turn = turns.next({name: 0.5}, left_usd=2.0)
        assert turn is not None and turns.took(turn, {"status": status, "contract": name}, 0.0)
        assert name not in turns.open()
    assert turns.open() == [] and len(turns.lines()) == 2


def test_two_intakes_of_one_contract_are_refused() -> None:
    with pytest.raises(ValueError, match="one intake per contract"):
        _turns("a", "a")


# -- which contracts a loop works for ----------------------------------------------------

def test_a_loop_works_for_every_actor_unless_a_contract_is_named(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import main

    assert main.loop_contracts(None, "model-error") == (), "one actor declared: as before"
    second = dataclasses.replace(CA_PRICE_PERSISTENCE, name="stocks_next_week")
    one = dataclasses.replace(CA_PRICE, contracts=(CA_PRICE_PERSISTENCE.name,),
                              live=CA_PRICE_PERSISTENCE.name)
    monkeypatch.setattr(modelled_actors, "MODELLED_ACTORS", modelled_actors.declared(one, STOCKS))
    monkeypatch.setattr("sis.contract.REGISTERED_CONTRACTS", (CA_PRICE_PERSISTENCE, second))
    assert error_series.live_contract(STOCKS) is second
    assert main.loop_contracts(None, "model-error") == ("ca_price_persistence", second.name)
    assert main.loop_contracts(second.name, "model-error") == ()
    assert main.loop_contracts(None, "repeat") == ()

    seen: dict[str, Any] = {}
    bootstrapped: dict[str, Any] = {}
    monkeypatch.setenv("SIS_LOOP_TRIGGER", "model-error")

    def fake_bootstrap(*, contracts: Any = None) -> dict[str, Any]:
        bootstrapped["contracts"] = contracts
        return {"Workspace": None}

    monkeypatch.setattr(main.org, "bootstrap", fake_bootstrap)
    monkeypatch.setattr(episodic, "get_episodic_store",
                        lambda *a, **k: episodic.NullEpisodicStore())
    monkeypatch.setattr(loop, "serve", lambda handles, **kwargs: seen.update(kwargs))
    main.run_server_loop()
    assert bootstrapped["contracts"] == ("ca_price_persistence", second.name)
    assert [a.contract for a in seen["actors"]] == ["ca_price_persistence", second.name]
    assert all(a.trigger() is None and a.after_cycle for a in seen["actors"])
    assert "contract_name" not in seen


# -- the log per actor -------------------------------------------------------------------

def _event(contract: str, outcome: str, cost: float, cycle: str) -> EpisodicEvent:
    return EpisodicEvent(cycle_id=cycle, ts="2026-12-29T00:00:00+00:00", outcome=outcome,
                         contract=contract, cost_usd=cost)


def test_the_log_is_read_per_actor(monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    events = [_event("ca_price_wholesale", "rolled_back", 0.2, "1"),
              _event("ca_price_wholesale_dist", "no_gain", 0.1, "2"),
              _event("stocks_next_week", "rolled_back", 0.4, "3"),
              _event("stocks_next_week", "retrain_started", 0.0, "3"),
              _event("sort", "rolled_back", 9.0, "4")]
    ca, stocks = actor_log.accounts([*events, events[0]], (CA_PRICE, STOCKS),
                                    {"ca_price_wholesale": 3, "ca_price_wholesale_dist": 2})
    assert ca.spent_usd == pytest.approx(0.3) and ca.judgements == 5
    assert ca.verdicts == {"rolled_back": 1, "no_gain": 1}
    assert (stocks.spent_usd, stocks.verdicts, stocks.judgements) == (0.4, {"rolled_back": 1}, 0)
    monkeypatch.setattr("sis.holdout.recorded_events", lambda store: events)
    assert admin.main(["actors"]) == 0
    assert capsys.readouterr().out.startswith("ca_price: spent $0.3000, ")
