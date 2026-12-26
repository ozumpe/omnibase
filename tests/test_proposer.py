"""Tests for the proposer (stub default + Claude dispatch, no network)."""

from dataclasses import replace

import pytest

from sis import proposer
from sis.contract import SUM_OF_DIVISORS, default_contract
from sis.paths import OPTIMISED_CANDIDATE_PATH


def test_defaults_to_stub(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("SIS_PROPOSER", raising=False)
    result = proposer.propose("def sum_of_divisors(n): ...", 0.001)
    assert result == OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")


def test_stub_reads_the_contracts_own_candidate() -> None:
    # The stub answer is per-contract, not one hardcoded file: a second target
    # needs its own canned candidate, or the stub would hand every contract
    # sum_of_divisors' answer and fail the interface gate in a confusing way.
    assert SUM_OF_DIVISORS.stub_candidate_path == "runtime/candidates/optimised_target.py"
    assert proposer.propose("x", 0.1, contract=SUM_OF_DIVISORS) == (
        OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8"))


def test_stub_without_a_canned_candidate_fails_loudly() -> None:
    # Fail closed and say why. Silently falling back to another contract's
    # answer would surface much later as a mystifying interface-gate rejection.
    no_stub = replace(default_contract(), name="sortish", stub_candidate_path=None)
    with pytest.raises(RuntimeError, match="no canned candidate"):
        proposer.propose("x", 0.1, contract=no_stub)


def test_non_stub_mode_dispatches_to_llm(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Any non-stub SIS_PROPOSER routes to _llm_proposal — stub it so no API call.
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    captured: dict[str, object] = {}

    def fake(source: str, baseline: float, spec: object, history: object = (),
             output_limit: int | None = None) -> str:
        captured["source"] = source
        captured["baseline"] = baseline
        captured["contract"] = spec
        return "def sum_of_divisors(n: int) -> int: return n\n"

    monkeypatch.setattr(proposer, "_llm_proposal", fake)
    out = proposer.propose("CURRENT", 0.5)
    assert out.startswith("def sum_of_divisors")
    assert captured["source"] == "CURRENT"
    assert captured["baseline"] == 0.5
    assert captured["contract"] == default_contract()  # falls back, not None


# --- the contract-derived prompt (OMNI-6) ---------------------------------


def test_system_prompt_names_no_target() -> None:
    # The whole L5 bug in one assertion: the system prompt used to hardcode
    # "preserve sum_of_divisors(n: int) -> int", so pointing the loop at any
    # other target instructed the model to write the WRONG function. It must
    # also stay contract-free to remain byte-frozen and prompt-cacheable.
    assert "sum_of_divisors" not in proposer._SYSTEM_PROMPT


def test_user_prompt_carries_the_contracts_interface() -> None:
    spec = default_contract()
    prompt = proposer._user_prompt("CURRENT SOURCE", 0.25, spec)

    # The entry point and its real signature, derived from the oracle rather
    # than restated in a field that could drift from it.
    assert "sum_of_divisors(n: int) -> int" in prompt
    # The trusted reference source: ground truth for "identical results".
    assert "def reference(n: int) -> int:" in prompt
    # The acceptance tests verbatim -- this is how the model learns it must also
    # provide benchmark(), which is required by THIS contract's tests and is not
    # a universal rule the engine could state on its own.
    assert "def test_sum_of_divisors_basic()" in prompt
    assert "target.benchmark(" in prompt
    # The source to beat and the margin it must clear.
    assert "CURRENT SOURCE" in prompt
    assert "0.250000s" in prompt
    assert "90%" in prompt  # max_latency_ratio


def test_user_prompt_follows_a_different_contract() -> None:
    # Same code path, different contract -> different required interface. This
    # is the property that unblocks a second target (OMNI-7).
    spec = replace(default_contract(), name="other", entry="totally_different")
    prompt = proposer._user_prompt("SRC", 0.1, spec)
    assert "'other'" in prompt
    assert "totally_different(n: int) -> int" in prompt


def test_user_prompt_reflects_a_stricter_margin() -> None:
    spec = replace(default_contract(), max_latency_ratio=0.5)
    assert "50%" in proposer._user_prompt("SRC", 0.1, spec)


def test_extract_code_strips_fences() -> None:
    fenced = "Here is the code:\n```python\ndef f(x: int) -> int:\n    return x\n```\nDone."
    assert proposer._extract_code(fenced) == "def f(x: int) -> int:\n    return x\n"


def test_extract_code_without_fences() -> None:
    plain = "def f(x: int) -> int:\n    return x"
    assert proposer._extract_code(plain) == "def f(x: int) -> int:\n    return x\n"


# --- building a feature from its spec (Class 2, OMNI-147) ---


def test_the_stub_builds_roman_from_its_own_candidate() -> None:
    from sis.contract import ROMAN
    from sis.paths import PROJECT_ROOT

    assert proposer.propose("", 0.0, contract=ROMAN) == (
        PROJECT_ROOT / "runtime/candidates/roman.py").read_text(encoding="utf-8")


def test_the_build_prompt_is_the_spec_and_nothing_held_out() -> None:
    from sis.backtest import Backtest
    from sis.contract import ROMAN

    spec = replace(ROMAN, backtests=(
        Backtest(name="recorded", fixture="specs/roman/secret.json",
                 expect="specs/roman/secret_expect.json"),))
    prompt = proposer._build_prompt("", spec, ["rejected: acceptance tests failed"])
    assert "to_roman, from_roman" in prompt and "runtime/roman.py" in prompt
    assert "def test_to_roman_produces_the_canonical_numeral" in prompt  # the tests
    assert "round_trip: `round_trip` must hold" in prompt                 # the laws
    assert "def in_range_values" in prompt                                # their module
    assert "1 recorded episode(s), held out and not shown" in prompt
    assert "secret" not in prompt, "a held-out fixture must never reach the prompt"
    assert "write it from scratch" in prompt
    assert "'rejected: acceptance tests failed'" in prompt
    assert "fix what each reason names" in prompt
    assert "no further gain" not in prompt


def test_the_build_prompt_carries_the_module_that_fails() -> None:
    from sis.contract import ROMAN

    prompt = proposer._build_prompt("def to_roman(n: int) -> str: ...\n", ROMAN)
    assert "which fails a gate (fix it)" in prompt and "def to_roman(n: int)" in prompt


def test_a_feature_is_built_with_its_own_system_prompt(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from sis.contract import ROMAN

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    seen: dict[str, str] = {}

    def fake(system: str, user: str, output_limit: int | None = None) -> str:
        seen.update(system=system, user=user)
        return "def to_roman(n: int) -> str:\n    return ''\n"

    monkeypatch.setattr(proposer, "_complete", fake)
    proposer.propose("", 0.0, contract=ROMAN)
    assert seen["system"] == proposer._BUILD_SYSTEM_PROMPT
    assert "optimise" not in seen["system"].lower()


def test_an_answer_cut_off_at_the_token_limit_is_not_judged(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # KNOWN_ISSUES L33 (OMNI-78): a truncated answer was extracted and judged,
    # and the gate that failed it blamed the candidate.
    from sis import llm
    from sis.episodic import gate_from_reason

    class _CutOff:
        model = "m"

        def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
            return llm.LLMResponse(text="def sum_of_div", cost_usd=0.25, model="m",
                                   truncated=True)

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: _CutOff())
    with pytest.raises(proposer.ProposalCutOff, match="token limit"):
        proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert proposer.last_cost_usd() == 0.25, "the call's cost still counts"
    assert gate_from_reason("proposer: the m answer stopped at the token limit") == "proposer"


def test_the_build_prompt_states_the_backtest_bar() -> None:
    # A real proposer was told only that episodes were held out, not what it
    # had to clear on them: within 15% each, and 10% below persistence's mean
    # error over all of them (OMNI-163). It aimed at the wrong target.
    from sis.backtest import Backtest, BacktestSkill
    from sis.contract import ROMAN

    spec = replace(
        ROMAN, oracle_path="specs/ca_price_wholesale/oracle.py", invariants=(),
        backtests=(Backtest(name="2022-09-26", fixture="specs/x/private/secret.json",
                            expect="specs/x/private/secret_expect.json", tolerance=0.15),),
        skill=BacktestSkill(baseline="persistence", margin=0.10))
    prompt = proposer._build_prompt("", spec)
    assert "each answer within 15% of the recorded value" in prompt
    assert "at least 10% below that of the baseline `persistence`" in prompt
    assert "def persistence" in prompt, "the baseline it must beat is shown"
    assert "secret" not in prompt and "2022-09-26" not in prompt


def test_the_build_prompt_states_a_tail_budget_instead_of_a_tolerance_per_week() -> None:
    from sis.contract import CA_PRICE_WHOLESALE

    if CA_PRICE_WHOLESALE is None:
        pytest.skip("ca_price_wholesale is not declared in this checkout")
    prompt = proposer._build_prompt("", CA_PRICE_WHOLESALE)
    assert "at most 3 of the held-out ones off by more than 10%" in prompt
    assert "confirmed by a paired 95% interval" in prompt
    assert "Every episode must be passed" not in prompt and "each answer within" not in prompt


def test_a_sampled_contract_is_told_its_distributional_bar() -> None:
    # Phase C: the deterministic bar ("within 15%", "mean absolute error")
    # would send a real proposer after a point forecast, too narrow to be
    # calibrated. A stochastic contract is told the seed, CRPS, calibration,
    # shock weighting and scenario bounds instead, never a held-out value.
    from sis.contract import CA_PRICE_WHOLESALE_DIST

    if CA_PRICE_WHOLESALE_DIST is None:
        pytest.skip("ca_price_wholesale_dist is not declared in this checkout")
    prompt = proposer._build_prompt("", CA_PRICE_WHOLESALE_DIST)
    assert "ONE random sample" in prompt and "32 times per episode" in prompt
    assert "random.Random(seed)" in prompt
    assert "mean CRPS" in prompt
    assert "10% below that of the baseline `persistence_samples`" in prompt
    assert "central 50%, 90% intervals" in prompt and "3 standard errors" in prompt
    assert "`shock_context`" in prompt and "counts 3 times" in prompt
    assert "`supply_shock` (median(after) > median(before))" in prompt
    assert "within 15% of the recorded value" not in prompt
    assert "mean absolute error" not in prompt.split("held out", 1)[1].split("Training", 1)[0]
    assert "private/" not in prompt


def test_a_build_prompt_without_backtests_states_no_bar() -> None:
    from sis.contract import ROMAN

    assert "recorded value" not in proposer._build_prompt("", ROMAN)


def test_the_proposer_asks_for_the_configured_token_limit(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-218: a fixed 8000 left adaptive thinking too little room; two of three
    # cycles on ca_price_wholesale were cut off. The limit is a config key now.
    from sis import llm

    sent: list[int] = []

    class _Recorder:
        model = "m"

        def __init__(self, truncated: bool) -> None:
            self.truncated = truncated

        def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
            sent.append(max_tokens)
            return llm.LLMResponse(text="def sum_of_divisors(n: int) -> int:\n    return n\n",
                                   cost_usd=0.1, model="m", truncated=self.truncated)

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: _Recorder(False))
    proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert sent == [16000], "the default leaves thinking room for the answer"

    monkeypatch.setenv("SIS_PROPOSER_OUTPUT_LIMIT", "20000")
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: _Recorder(True))
    with pytest.raises(proposer.ProposalCutOff, match="max_tokens=20000"):
        proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert sent[-1] == 20000

    # OMNI-219: the driver's retry of a cut-off passes its larger limit as an
    # argument, which wins over the key; the cut-off names that limit.
    with pytest.raises(proposer.ProposalCutOff, match="max_tokens=32000"):
        proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001,
                         output_limit=32000)
    assert sent[-1] == 32000
    assert proposer.last_usage()["output_limit"] == 32000  # type: ignore[index]


def test_the_cycle_reservation_covers_a_cycle_at_the_token_limits() -> None:
    # OMNI-218: the CEO reserves a cycle's estimate before it spends. A cycle
    # whose proposal and review both run to their limits must still fit, or the
    # hard cap can be overshot by the difference.
    from sis import cost, llm, org, review
    from sis.config import key_for

    in_price, out_price = cost.price(llm.DEFAULT_ANTHROPIC_MODEL)
    output = key_for("proposer.output_limit").default + review.MAX_TOKENS
    prompts = 2 * 6000 * 1.25   # two calls, a generous prompt each, billed as cache writes
    worst = (output * out_price + prompts * in_price) / 1_000_000
    assert worst <= org.DEFAULT_ESTIMATE_USD, f"${worst:.3f} > ${org.DEFAULT_ESTIMATE_USD}"


def test_a_dearer_model_or_a_higher_limit_reserves_its_own_worst_case(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-268: the reservation was a fixed $0.60, which a dearer model or a
    # raised output_limit outspends, so the last cycle under the cap overshot it.
    from sis import cost, org
    from sis.contract import ROMAN

    dear = max(cost.PRICING, key=lambda m: cost.price(m)[1])
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_LLM_MODEL", dear)
    worst = org.retry_estimate_usd(16000, dear)
    assert worst > org.DEFAULT_ESTIMATE_USD
    assert org.reserved_usd(ROMAN) == org.proposal_estimate_usd() == worst
    monkeypatch.setenv("SIS_PROPOSER_OUTPUT_LIMIT", "20000")
    assert org.reserved_usd(ROMAN) == org.retry_estimate_usd(20000, dear) > worst
    # The stub spends nothing; an unpriced model is refused by run_cycle, not here.
    monkeypatch.setenv("SIS_PROPOSER", "stub")
    assert org.reserved_usd(ROMAN) == org.DEFAULT_ESTIMATE_USD
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_LLM_MODEL", "no-such-model")
    assert org.reserved_usd(ROMAN) == org.DEFAULT_ESTIMATE_USD


def test_the_last_call_reports_its_tokens_and_limit(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-220 (L76): the cycle logs these, so a cut-off can be told from the log.
    from sis import llm

    counts = llm.TokenUsage(input_tokens=5210, output_tokens=16000, cache_creation_tokens=1200)

    class _CutOff:
        model = "m"

        def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
            return llm.LLMResponse(text="def sum_of_div", cost_usd=0.4, model="m",
                                   truncated=True, usage=counts, stop_reason="max_tokens")

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: _CutOff())
    with pytest.raises(proposer.ProposalCutOff):
        proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert proposer.last_usage() == {
        "input_tokens": 5210, "output_tokens": 16000, "cache_creation_tokens": 1200,
        "cache_read_tokens": 0, "output_limit": 16000, "stop_reason": "max_tokens"}

    monkeypatch.setenv("SIS_PROPOSER", "stub")
    proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert proposer.last_usage() is None, "the stub calls no model"


def test_a_call_lost_midway_is_charged_to_the_proposal(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-267: the cycle's error path charges last_cost_usd(), which stayed
    # $0.00 when the call raised.
    from sis import llm

    lost = llm.LLMCallFailed("lost", cost_usd=0.42, model="m")

    class _Lost:
        model = "m"

        def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
            raise lost

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: _Lost())
    with pytest.raises(llm.LLMCallFailed):
        proposer.propose("def sum_of_divisors(n: int) -> int: ...", 0.001)
    assert proposer.last_cost_usd() == 0.42
    assert proposer.last_model() == "m"
