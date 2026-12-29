"""What a step with several candidates decides by, and the ledger it spends from.

OMNI-351 and OMNI-353, without a Ray cluster: the CEO's own class is driven
directly, with its workspace faked.
"""

from __future__ import annotations

import math
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sis import brakes, config, org, parallel, proposer, roles
from sis.contract import ROMAN, SUM_OF_DIVISORS
from sis.policy import ChangeTier, classify
from sis.verdict import carried

# --- how many fit -----------------------------------------------------------------


def _plan(wanted: int, available: float = 2.5, left: int | None = 25) -> parallel.Slots | None:
    return parallel.plan(wanted, available_usd=available, judgements_left=left,
                         proposal_usd=1.5, least_usd=0.75, review_usd=0.19)


def test_each_proposal_gets_an_equal_share_of_what_one_review_leaves() -> None:
    two, three = _plan(2), _plan(3)
    assert two is not None and two.width == 2
    assert two.proposal_usd == pytest.approx(1.155, abs=3e-4)
    assert three is not None and three.proposal_usd == pytest.approx(0.77, abs=3e-4)
    assert two.reservations().keys() == {"candidate-1", "candidate-2", "review", "step"}
    plenty = _plan(2, available=100.0)
    assert plenty is not None and plenty.proposal_usd == 1.5, "never more than one may spend"


def test_the_width_drops_when_the_share_or_the_judgements_are_too_few() -> None:
    four = _plan(4)
    assert four is not None and four.width == 3
    assert _plan(2, available=1.6) is None
    assert _plan(1) is None
    held = _plan(3, left=2)
    assert held is not None and held.width == 2
    assert _plan(3, left=1) is None and _plan(3, left=0) is None
    free = _plan(3, left=None)
    assert free is not None and free.width == 3, "no held-out episodes, no such limit"


@given(wanted=st.integers(2, 12), available=st.floats(0, 50), spent=st.floats(0, 50),
       review=st.floats(0.001, 2), proposal=st.floats(0.01, 5))
def test_the_reservations_never_exceed_what_is_left(
    wanted: int, available: float, spent: float, review: float, proposal: float,
) -> None:
    slots = parallel.plan(wanted, available_usd=available, judgements_left=None,
                          proposal_usd=proposal, least_usd=proposal / 2, review_usd=review)
    if slots is not None:
        assert proposal / 2 <= slots.proposal_usd <= proposal
        assert brakes.within_budget(
            spent=spent, reserved=0.0, estimate=math.fsum(slots.reservations().values()),
            budget=spent + available)


def test_only_a_feature_contract_works_on_several(real_env: None,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    def slots(spec: Any, wanted: int = 2) -> parallel.Slots | None:
        return org.parallel_slots(spec, wanted, available_usd=5.0, judgements_left=None)

    assert slots(SUM_OF_DIVISORS) is None and slots(ROMAN, 1) is None
    stub = slots(ROMAN)
    assert stub is not None
    # Together a proposal and the review are what one cycle reserves.
    assert stub.proposal_usd + stub.review_usd == pytest.approx(org.reserved_usd(ROMAN))


def test_the_width_is_a_humans_setting_and_one_by_default() -> None:
    key = config.key_for("loop.parallel_candidates")
    assert key.default == 1 and key.maximum == 4 and key.tier is config.ConfigTier.FORBIDDEN
    assert classify("sis/parallel.py") is ChangeTier.FORBIDDEN


# --- when a step is over -------------------------------------------------------------


@pytest.mark.parametrize(("result", "ends"), [
    ({"status": "rolled_back", **carried("mypy: no", "mypy")}, False),
    ({"status": "rolled_back", **carried("backtest: no", "backtest")}, False),
    ({"status": "rolled_back", **carried("proposer: cut", "proposer")}, False),
    ({"status": "no_change", **carried("no change: same", "noop")}, False),
    ({"status": "error", "not_proposed": True, **carried("error: 429", "error")}, False),
    ({"status": "error", "not_proposed": False, **carried("error: 500", "error")}, True),
    ({"status": "verified_awaiting_human_merge", "pr_id": "1"}, True),
    ({"status": "qa_rejected", "pr_id": "1", **carried("backtest: no", "backtest")}, True),
    ({"status": "rolled_back", **carried("harness: docker", "harness")}, True),
    ({"status": "rolled_back", **carried("policy: no", "policy")}, True),
    ({"status": "rolled_back", **carried("review: no", "review")}, True),
    ({"status": "review_requested", **carried("review requested: x", "review_requested")}, True),
    ({"status": "rolled_back"}, True),
])
def test_only_the_candidates_own_failure_lets_the_next_be_judged(
    result: dict[str, Any], ends: bool,
) -> None:
    assert parallel.ends_step(result) is ends


def test_the_step_stands_for_its_pass_then_its_last_failure() -> None:
    bad = {"status": "rolled_back", **carried("mypy: no", "mypy")}
    same = {"status": "no_change", **carried("no change: same", "noop")}
    won = {"status": "verified_awaiting_human_merge", "pr_id": "1"}
    skipped = {"status": "not_judged"}
    assert parallel.stands_for([bad, won, skipped]) == 1
    assert parallel.stands_for([bad, same]) == 0, "one failed: the target has not converged"
    assert parallel.stands_for([same, same]) == 1
    assert parallel.stands_for([bad, bad]) == 1


# --- the ledger ----------------------------------------------------------------------


def _ceo(**kwargs: Any) -> Any:
    """The CEO's own class, outside Ray, its workspace swallowing events."""
    cls = roles.CEO.__ray_metadata__.modified_class  # type: ignore[attr-defined]
    emit = SimpleNamespace(emit=SimpleNamespace(remote=lambda *a, **k: None))

    class Local(cls):  # type: ignore[misc, valid-type]
        pass

    ceo = Local.__new__(Local)
    role_init = roles.Role.__init__

    def init(self: Any, *args: Any) -> None:
        self._ws = self._sm = emit

    roles.Role.__init__ = init  # type: ignore[method-assign, assignment]
    try:
        ceo.__init__(**kwargs)
    finally:
        roles.Role.__init__ = role_init  # type: ignore[method-assign]
    return ceo


@pytest.fixture(autouse=True)
def _no_ray(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roles.ray, "get", lambda value: value)


def test_an_outcome_replaces_only_its_own_reservation() -> None:
    ceo = _ceo(budget_usd=2.5)
    assert ceo.reserve_slots({"candidate-1": 1.0, "candidate-2": 1.0, "review": 0.2})
    assert ceo.state_snapshot()["reserved_usd"] == pytest.approx(2.2)
    assert not ceo.approve_budget(0.5), "what is in flight counts as spent"
    ceo.report_outcome(success=False, cost_usd=0.4, slots=["candidate-1"])
    state = ceo.state_snapshot()
    assert (state["spent_usd"], state["reserved_usd"]) == (0.4, pytest.approx(1.2))
    ceo.record_neutral(cost_usd=0.3, slots=["candidate-2"])
    ceo.record_neutral(slots=["review"])
    state = ceo.state_snapshot()
    assert (state["spent_usd"], state["reserved_usd"]) == (pytest.approx(0.7), 0.0)


def test_a_reservation_that_does_not_fit_reserves_nothing() -> None:
    ceo = _ceo(budget_usd=2.0)
    assert not ceo.reserve_slots({"candidate-1": 1.0, "candidate-2": 1.0, "review": 0.2})
    assert ceo.state_snapshot()["reserved_usd"] == 0.0


def test_the_brakes_wait_until_the_step_is_settled() -> None:
    # A rejection at $0.78 with nothing accepted trips the cost-per-accepted
    # brake. The second candidate is paid for by then: it is judged first.
    def ceo() -> Any:
        made = _ceo(budget_usd=2.5, max_cost_per_accepted_usd=2.0, slo_min_spend_usd=0.5)
        assert made.reserve_slots({"candidate-1": 1.1, "candidate-2": 1.1, "review": 0.19})
        assert made.report_outcome(success=False, cost_usd=0.78, slots=["candidate-1"]) is None
        assert not made.breaker_open()
        return made

    lost = ceo()
    assert lost.report_outcome(success=False, cost_usd=0.7, slots=["candidate-2"]) is None
    assert "cost-per-accepted" in lost.record_neutral(slots=["review"])
    won = ceo()
    won.report_outcome(success=True, cost_usd=0.9, slots=["candidate-2"])
    assert won.record_neutral(slots=["review"]) is None and not won.breaker_open()


def test_a_step_that_never_reported_is_settled_whole_and_once() -> None:
    ceo = _ceo(budget_usd=5.0, slo_min_spend_usd=1e9)
    assert ceo.reserve_slots({"candidate-1": 0.5, "candidate-2": 0.5, "review": 0.2})
    ceo.report_outcome(success=False, cost_usd=0.1, slots=["candidate-1"])
    # The driver dies here: a new CEO on the saved state counts the rest.
    again = _ceo(budget_usd=5.0, slo_min_spend_usd=1e9, state=ceo.state_snapshot())
    state = again.state_snapshot()
    assert (state["spent_usd"], state["reserved_usd"]) == (pytest.approx(0.8), 0.0)
    assert state["consecutive_failures"] == 2
    # So does the CEO that outlived it, at the next step.
    assert ceo.reserve_slots({"candidate-1": 0.5, "review": 0.2})
    assert ceo.state_snapshot()["spent_usd"] == pytest.approx(0.8)


_SHARE = st.floats(0.0, 1.0)


@settings(max_examples=300, deadline=None)
@given(data=st.data(), budget=st.floats(0.5, 5.0))
def test_no_order_of_events_loses_spend_or_passes_the_cap(
    data: st.DataObject, budget: float,
) -> None:
    """Steps of 1 to 4 candidates; each costs at most its reservation. Outcomes come
    in any order, and the driver or the CEO may die between any two of them."""
    def new(state: dict[str, Any] | None = None) -> Any:
        return _ceo(budget_usd=budget, breaker_threshold=10**6,
                    slo_min_spend_usd=1e9, state=state)

    ceo, really_spent = new(), 0.0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(roles.ray, "get", lambda value: value)
        for _ in range(data.draw(st.integers(1, 4), label="steps")):
            slots = {f"candidate-{n}": data.draw(st.floats(0.01, 1.0))
                     for n in range(data.draw(st.integers(1, 4), label="width"))}
            if not ceo.reserve_slots({**slots, "review": 0.0}):
                continue
            order = data.draw(st.permutations(sorted(slots)))
            for name in order:
                fate = data.draw(st.sampled_from(["judged", "judged", "skipped", "ceo died",
                                                  "driver died"]))
                cost = slots[name] * data.draw(_SHARE)
                really_spent += cost   # paid to the provider whatever happens next
                if fate == "ceo died":
                    ceo = new(ceo.state_snapshot())
                    break
                if fate == "driver died":
                    break
                if fate == "judged":
                    ceo.report_outcome(success=data.draw(st.booleans()), cost_usd=cost,
                                       slots=[name])
                else:
                    ceo.record_neutral(cost_usd=cost, slots=[name])
                state = ceo.state_snapshot()
                assert state["spent_usd"] + state["reserved_usd"] <= budget + 1e-9
            else:
                ceo.record_neutral(slots=["review"])
        final = new(ceo.state_snapshot()).state_snapshot()
    assert really_spent - 1e-9 <= final["spent_usd"] <= budget + 1e-9


def test_a_paid_review_is_not_also_reserved() -> None:
    # Review of PR 348: the review stayed reserved after its cost was charged,
    # so the step passed the cap, and a restart charged it twice.
    slots = parallel.plan(2, available_usd=2.5, judgements_left=None,
                          proposal_usd=1.5, least_usd=0.75, review_usd=0.19)
    assert slots is not None
    ceo = _ceo(budget_usd=2.5, slo_min_spend_usd=1e9, breaker_threshold=1)
    assert ceo.reserve_slots(slots.reservations())
    proposal, cost = slots.proposal_usd, slots.proposal_usd + slots.review_usd
    named = slots.replaced_by(1, cost_usd=cost, proposal_usd=proposal)
    assert named == ["candidate-1", "review"]
    assert slots.replaced_by(1, cost_usd=proposal, proposal_usd=proposal) == ["candidate-1"]
    ceo.report_outcome(success=False, cost_usd=cost, slots=named)
    state = ceo.state_snapshot()
    assert state["spent_usd"] + state["reserved_usd"] <= 2.5
    assert not ceo.breaker_open(), "the step is not over"
    again = _ceo(budget_usd=2.5, slo_min_spend_usd=1e9, state=state).state_snapshot()
    assert again["spent_usd"] <= 2.5 and again["reserved_usd"] == 0.0


def test_a_step_whose_end_was_lost_still_has_its_brakes_evaluated() -> None:
    def ended_early() -> Any:
        ceo = _ceo(budget_usd=5.0, breaker_threshold=1, slo_min_spend_usd=1e9)
        assert ceo.reserve_slots({"candidate-1": 0.5, "review": 0.2, "step": 0.0})
        ceo.report_outcome(success=False, cost_usd=0.6, slots=["candidate-1", "review"])
        assert ceo.state_snapshot()["reserved_usd"] == 0.0 and not ceo.breaker_open()
        return ceo

    saved = ended_early().state_snapshot()
    booted = _ceo(budget_usd=5.0, breaker_threshold=1, slo_min_spend_usd=1e9, state=saved)
    assert booted.breaker_open() and booted.state_snapshot()["consecutive_failures"] == 1
    # sis.admin, with no CEO running, sees what that CEO would (OMNI-301).
    cfg = brakes.CEOConfig(budget_usd=5.0, breaker_threshold=1, slo_min_spend_usd=1e9)
    assert brakes.settle_saved(saved, cfg) == booted.state_snapshot()
    outlived = ended_early()
    assert not outlived.reserve_slots({"candidate-1": 0.5, "step": 0.0})
    assert outlived.breaker_open()


def test_a_step_with_no_finished_proposal_names_the_limit_that_was_met() -> None:
    slots = _plan(2)
    assert slots is not None
    tokens = parallel.all_cut_off(slots, ["output", "output"], 16000)
    assert "2 cut off at 16000 output tokens: raise proposer.output_limit" in tokens
    assert "spend" not in tokens
    spent = parallel.all_cut_off(slots, ["spend", "spend"], 16000)
    assert "lower loop.parallel_candidates" in spent and "output_limit" not in spent
    both = parallel.all_cut_off(slots, ["spend", "output"], 16000)
    assert "raise proposer.output_limit" in both and "lower loop.parallel_candidates" in both


# --- a proposal as a value ------------------------------------------------------------


def test_every_way_a_proposal_ends_comes_back_with_its_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ends(exc: Exception) -> proposer.Proposal:
        def propose(*args: Any, **kwargs: Any) -> str:
            proposer._last_cost_usd = 0.3
            raise exc
        monkeypatch.setattr(proposer, "propose", propose)
        return proposer.attempt("", 0.0)

    cut, spent = ends(proposer.ProposalCutOff("too long")), ends(proposer.WorkbenchSpent("$1"))
    assert (cut.failure, cut.limit) == ("cut_off", "output")
    assert (spent.failure, spent.limit) == ("cut_off", "spend")
    assert ends(proposer.ProposalStopped("lost")).failure == "stopped"
    broke = ends(ConnectionError("reset"))
    assert broke.failure == "error" and not broke.answered and broke.cost_usd == 0.3
    assert broke.reason == ("error: ConnectionError: reset "
                            "(in the proposer, while asking for the proposal)")


def test_a_stopped_process_sends_no_further_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    monkeypatch.setattr(proposer, "_stopping", threading.Event())
    monkeypatch.setattr(proposer.llm, "get_llm_client",
                        lambda *a, **k: pytest.fail("a call was sent"))
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    config.reset_config_cache()
    proposer.stop()
    stopped = proposer.attempt("", 0.0, contract=ROMAN)
    assert stopped.failure == "stopped" and stopped.cost_usd == 0.0


def test_only_a_further_proposal_is_asked_for_another_approach() -> None:
    assert proposer._another_approach(1) == ""
    assert "proposal 2 of several" in proposer._another_approach(2)


def test_the_cycle_line_lists_every_candidate() -> None:
    line = org.cycle_summary({
        "status": "verified_awaiting_human_merge", "pr_id": "7", "cost_usd": 0.7,
        "candidates": [{"slot": 2, "status": "rolled_back", "cost_usd": 0.5},
                       {"slot": 1, "status": "verified_awaiting_human_merge", "cost_usd": 0.7},
                       {"slot": 3, "status": "not_judged", "cost_usd": 0.1}]})
    assert "step of 3 candidates, 2 judged, 1 not judged" in line
    assert "#2 rolled_back $0.5000" in line and "#3 not_judged $0.1000" in line


def test_a_rejection_that_is_not_judged_uses_no_held_out_judgement() -> None:
    from sis import episodic, holdout

    event = episodic.event_from_cycle_result(
        {"status": episodic.NOT_JUDGED, "candidate_sha": "c0ffee", "contract": "x",
         "holdout_digest": "d", "step_id": "s1", "slot": 2}, cost_usd=0.4)
    assert (event.step_id, event.slot, event.cost_usd) == ("s1", 2, 0.4)
    assert event.gauntlet_passed is None and not holdout.judged_holdout(event)
    assert holdout.spent([event, replace(event, cycle_id="z")], "x", "d") == 0


# --- OMNI-379 (M72) & OMNI-380 (M73) ------------------------------------------


def test_sync_from_disk_and_superseded_preserve_offline_discovery_spend(
    tmp_path: Any,
) -> None:
    from sis import brakes, episodic

    ceo = _ceo(budget_usd=2.5, slo_min_spend_usd=10.0)
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    initial = ceo.state_snapshot()
    assert store.save_state("ceo", initial) is True

    # Offline research/text_signals advances version on disk (v -> v+2).
    cfg = brakes.CEOConfig(budget_usd=2.5, breaker_threshold=3, max_cost_per_accepted_usd=2.0,
                           slo_min_spend_usd=10.0, slo_failure_weight=0.5)
    reserved = brakes.reserve_saved(store.load_state("ceo"), 0.5, cfg)
    assert reserved is not None and store.save_state("ceo", reserved) is True
    charged = brakes.charge_saved(store.load_state("ceo"), 0.25, cfg)
    assert store.save_state("ceo", charged) is True

    # An un-reconciled stale snapshot at an older version cannot overwrite disk spend.
    stale = {**initial, "version": initial["version"] + 1, "spent_usd": 0.01}
    assert episodic.superseded(charged, stale) is True
    assert store.save_state("ceo", stale) is False
    # Same-version updates remain allowed per OMNI-158.
    assert episodic.superseded(charged, {**charged, "paused": "maintenance"}) is False

    # Reconciling the surviving CEO actor picks up the offline $0.25 spend.
    assert ceo.sync_from_disk(store.load_state("ceo")) is True
    assert ceo.state_snapshot()["spent_usd"] == pytest.approx(0.25)
    assert ceo.state_snapshot()["version"] == charged["version"]


def test_stands_for_prefers_judged_failure_and_retrain_brake_requeues_unproposed(
    tmp_path: Any,
) -> None:
    from sis import episodic, futility, loop
    from sis.adapters import InMemoryNotifier, InMemoryTelemetry

    # OMNI-380 (M73): slot 0 rolled_back, slot 1 transient proposer error.
    results = [
        {"status": "rolled_back", "not_proposed": False},
        {"status": "error", "not_proposed": True},
    ]
    assert parallel.stands_for(results) == 0

    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    guard = futility.Guard(store, InMemoryNotifier(InMemoryTelemetry()),
                           futility.Rule(3, 0.05))
    brake = loop.RetrainBrake(guard=guard, contract="ca_price_wholesale", basis="b")
    work = loop.Work("retrain", "body", trigger="model_error",
                     evidence={"error_budget": {"mae": 0.2, "through": "2026-12-01"}})
    brake.started(work, {"status": "error", "proposed": False})
    resumed = brake.resume()
    assert resumed is not None and resumed.continued is False and resumed.title == "retrain"
