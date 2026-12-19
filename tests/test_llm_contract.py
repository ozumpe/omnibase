"""OMNI-275: the contract every LLM provider adapter passes. No network, no keys.

Each provider registered in ``sis.llm._PROVIDERS`` (Anthropic, OpenAI-compatible,
Gemini) has a fake transport here
and goes through the same checks: a text answer with its usage, cost and stop
reason; an answer cut off at its limit; a tool call that can be sent back; a
refused request re-raised as it is; a call lost after sending charged at its
worst case (``LLMCallFailed``); the free preflight; and an unpriced model
refused before any call. A provider registered without a fake fails the first
test, so adding one means adding its fake too.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from sis import config, cost, llm, settings

ANSWER, IN_TOKENS, OUT_TOKENS = "hello", 100, 20
# Replies whose token counts cannot price them (OMNI-276): scenario -> (input, output),
# or None for a reply with no usage block at all.
UNMETERED: dict[str, tuple[int, int] | None] = {
    "no-usage": None, "zero-usage": (0, 0), "no-input": (0, 20), "no-output": (12, 0),
    "negative": (12, -5)}
TOOL_INPUT = {"code": "print(1)"}
TOOL = {"name": "run_python", "description": "run code",
        "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}}}


class _Refused(Exception):
    """What a provider raises for a request it rejects: an HTTP status."""

    status_code = 401


@dataclass
class _Recorded:
    requests: list[dict[str, Any]] = field(default_factory=list)


# --- Anthropic: a fake ``anthropic`` module ---------------------------------


class _Block(SimpleNamespace):
    def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v is not None or not exclude_none}


def _anthropic_message(scenario: str) -> SimpleNamespace:
    counts = UNMETERED.get(scenario, (IN_TOKENS, OUT_TOKENS))
    usage = None if counts is None else SimpleNamespace(
        input_tokens=counts[0], output_tokens=counts[1],
        cache_creation_input_tokens=0, cache_read_input_tokens=0)
    if scenario == "tool":
        content = [_Block(type="tool_use", id="call_1", name="run_python", input=TOOL_INPUT)]
        return SimpleNamespace(content=content, usage=usage, stop_reason="tool_use")
    stop = "max_tokens" if scenario == "cutoff" else "end_turn"
    return SimpleNamespace(content=[_Block(type="text", text=ANSWER)], usage=usage,
                           stop_reason=stop)


def _install_anthropic(monkeypatch: pytest.MonkeyPatch, scenario: str) -> _Recorded:
    recorded = _Recorded()

    def create(**request: Any) -> Any:
        recorded.requests.append(request)
        if scenario == "refused":
            raise _Refused("invalid x-api-key")
        if scenario == "lost":
            raise ConnectionError("connection reset")
        return _anthropic_message(scenario)

    client = SimpleNamespace(
        messages=SimpleNamespace(
            create=create,
            count_tokens=lambda **request: SimpleNamespace(input_tokens=42)),
        models=SimpleNamespace(retrieve=lambda model: SimpleNamespace(display_name=model)))
    monkeypatch.setitem(sys.modules, "anthropic",
                        SimpleNamespace(Anthropic=lambda **kwargs: client))
    return recorded


# --- OpenAI-compatible: a fake HTTP transport -------------------------------


def _openai_reply(scenario: str) -> dict[str, Any]:
    usage = {"prompt_tokens": IN_TOKENS, "completion_tokens": OUT_TOKENS}
    if scenario == "tool":
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "run_python", "arguments": json.dumps(TOOL_INPUT)}}]}
        return {"choices": [{"message": message, "finish_reason": "tool_calls"}],
                "usage": usage}
    finish = "length" if scenario == "cutoff" else "stop"
    reply: dict[str, Any] = {"choices": [{"message": {"role": "assistant", "content": ANSWER},
                                          "finish_reason": finish}], "usage": usage}
    if scenario in UNMETERED:
        counts = UNMETERED[scenario]
        if counts is None:
            del reply["usage"]
        else:
            reply["usage"] = {"prompt_tokens": counts[0], "completion_tokens": counts[1]}
    return reply


def _install_openai(monkeypatch: pytest.MonkeyPatch, scenario: str) -> _Recorded:
    recorded = _Recorded()

    def transport(method: str, url: str, body: dict[str, Any] | None,
                  headers: dict[str, str], timeout: float) -> dict[str, Any]:
        recorded.requests.append({"method": method, "url": url, "body": body,
                                  "headers": headers})
        if scenario == "refused":
            raise llm.ProviderHTTPError(401, "invalid api key")
        if scenario == "lost":
            raise ConnectionError("connection reset")
        if method == "GET":
            return {"id": url.rsplit("/", 1)[-1]}
        return _openai_reply(scenario)

    monkeypatch.setattr(llm, "_http_transport", transport)
    monkeypatch.setitem(cost.PRICING, "gpt-contract-test", (1.0, 4.0))
    return recorded


# --- Gemini: a fake HTTP transport ------------------------------------------


def _gemini_reply(scenario: str) -> dict[str, Any]:
    # Gemini bills thinking as output: 15 visible + 5 thought tokens = OUT_TOKENS.
    usage = {"promptTokenCount": IN_TOKENS, "candidatesTokenCount": OUT_TOKENS - 5,
             "thoughtsTokenCount": 5}
    if scenario == "tool":
        parts: list[dict[str, Any]] = [{"functionCall": {
            "id": "call_1", "name": "run_python", "args": TOOL_INPUT},
            "thoughtSignature": "sig-1"}]
        finish = "STOP"
    else:
        parts = [{"text": "thinking...", "thought": True}, {"text": ANSWER}]
        finish = "MAX_TOKENS" if scenario == "cutoff" else "STOP"
    reply: dict[str, Any] = {"candidates": [{"content": {"role": "model", "parts": parts},
                                             "finishReason": finish}], "usageMetadata": usage}
    if scenario in UNMETERED:
        counts = UNMETERED[scenario]
        if counts is None:
            del reply["usageMetadata"]
        else:
            reply["usageMetadata"] = {"promptTokenCount": counts[0],
                                      "candidatesTokenCount": counts[1]}
    return reply


def _install_gemini(monkeypatch: pytest.MonkeyPatch, scenario: str) -> _Recorded:
    recorded = _Recorded()

    def transport(method: str, url: str, body: dict[str, Any] | None,
                  headers: dict[str, str], timeout: float) -> dict[str, Any]:
        recorded.requests.append({"method": method, "url": url, "body": body,
                                  "headers": headers})
        if scenario == "refused":
            raise llm.ProviderHTTPError(400, "API key not valid")
        if scenario == "lost":
            raise ConnectionError("connection reset")
        if method == "GET":
            return {"displayName": "Gemini contract test"}
        if url.endswith(":countTokens"):
            return {"totalTokens": 42}
        return _gemini_reply(scenario)

    monkeypatch.setattr(llm, "_http_transport", transport)
    monkeypatch.setitem(cost.PRICING, "gemini-contract-test", (1.0, 4.0))
    return recorded


# provider -> (installer, a priced model). Every registered provider needs one.
FAKES: dict[str, tuple[Callable[[pytest.MonkeyPatch, str], _Recorded], str]] = {
    "anthropic": (_install_anthropic, "claude-opus-4-8"),
    "openai": (_install_openai, "gpt-contract-test"),
    "gemini": (_install_gemini, "gemini-contract-test"),
}


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in llm.KEY_ENV.values():
        monkeypatch.delenv(name, raising=False)
    settings.reset_settings_cache()
    config.reset_config_cache()
    yield
    settings.reset_settings_cache()
    config.reset_config_cache()


def test_every_registered_provider_has_a_contract_fake() -> None:
    assert set(FAKES) == set(llm._PROVIDERS)
    assert set(llm.KEY_ENV) == set(llm._PROVIDERS), "each provider names its key's variable"


def _client(monkeypatch: pytest.MonkeyPatch, provider: str, scenario: str) -> tuple[
        Any, _Recorded]:
    install, model = FAKES[provider]
    recorded = install(monkeypatch, scenario)
    return llm.get_llm_client(provider, model), recorded


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_a_text_answer_carries_its_usage_cost_and_stop_reason(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, provider, "text")
    response = client.complete(system="be brief", user="hi", max_tokens=64)
    assert response.text == ANSWER and response.model == client.model
    assert response.usage == llm.TokenUsage(input_tokens=IN_TOKENS, output_tokens=OUT_TOKENS)
    assert response.cost_usd == pytest.approx(cost.cost_usd(IN_TOKENS, OUT_TOKENS,
                                                            model=client.model))
    assert response.cost_usd > 0, "a call is never free"
    assert response.stop_reason == "end_turn" and not response.truncated


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_an_answer_cut_off_at_its_limit_says_so(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, provider, "cutoff")
    response = client.complete(system="s", user="u", max_tokens=64)
    assert response.truncated and response.stop_reason == "max_tokens"


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_a_tool_call_comes_back_and_can_be_sent_back(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, recorded = _client(monkeypatch, provider, "tool")
    assert isinstance(client, llm.ToolLLMClient)
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"type": "text",
                                                                    "text": "go"}]}]
    turn = client.converse(system="s", messages=messages, tools=[TOOL], max_tokens=64,
                           allow_tools=True)
    assert [(c.id, c.name, c.input) for c in turn.calls] == [("call_1", "run_python",
                                                              TOOL_INPUT)]
    assert turn.response.stop_reason == "tool_use" and turn.response.cost_usd > 0
    uses = [b for b in turn.content if b.get("type") == "tool_use"]
    assert uses and uses[0]["id"] == "call_1", "the turn as sent back names its call"
    messages += [{"role": "assistant", "content": list(turn.content)},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1",
                                               "content": "1"}]}]
    client.converse(system="s", messages=messages, tools=[TOOL], max_tokens=64,
                    allow_tools=False)
    assert len(recorded.requests) == 2
    assert client.count_input(system="s", messages=messages, tools=[TOOL]) > 0


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_a_refused_request_is_not_charged(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, provider, "refused")
    with pytest.raises(Exception) as caught:
        client.complete(system="s", user="u", max_tokens=64)
    assert not isinstance(caught.value, llm.LLMCallFailed)
    assert llm.refused_before_billing(caught.value)


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_a_call_lost_after_sending_is_charged_its_worst_case(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, provider, "lost")
    with pytest.raises(llm.LLMCallFailed) as caught:
        client.complete(system="s", user="u", max_tokens=1000)
    _, out_price = cost.price(client.model)
    assert caught.value.cost_usd >= 1000 * out_price / 1_000_000
    assert caught.value.model == client.model
    assert isinstance(caught.value.__cause__, ConnectionError)


@pytest.mark.parametrize("scenario", sorted(UNMETERED))
@pytest.mark.parametrize("provider", sorted(FAKES))
def test_an_answer_without_usable_token_counts_is_charged_its_worst_case(
        provider: str, scenario: str, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    # OMNI-276: a reply with no usage block, or counts that cannot price it, was
    # charged what its counts said ($0 for none, less than nothing for a negative one).
    client, recorded = _client(monkeypatch, provider, scenario)
    response = client.complete(system="s", user="u", max_tokens=1000)
    body = recorded.requests[-1].get("body", recorded.requests[-1])
    assert body is not None
    assert response.cost_usd == llm.worst_case_usd({**body, "max_tokens": 1000}, client.model)
    _, out_price = cost.price(client.model)
    assert response.cost_usd >= 1000 * out_price / 1_000_000
    assert response.text == ANSWER
    assert response.usage is None, "counts that cannot price a turn cannot size the next one"
    warning = capsys.readouterr().err
    assert "[sis] WARNING" in warning and client.model in warning
    assert "worst case" in warning


def test_a_tool_call_with_no_output_counted_is_unmetered() -> None:
    usage = llm.TokenUsage(input_tokens=12, output_tokens=0)
    assert llm.unmetered(usage, answered=True)
    assert not llm.unmetered(usage, answered=False), "an empty answer may count no output"
    assert not llm.unmetered(llm.TokenUsage(input_tokens=0, output_tokens=5,
                                            cache_read_tokens=900), answered=True)


def test_a_metered_turn_is_priced_with_its_cache_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cost.PRICING, "gpt-contract-test", (1.0, 4.0))
    usage = llm.TokenUsage(input_tokens=10, output_tokens=5, cache_creation_tokens=100,
                           cache_read_tokens=1000)
    charged, reported = llm.turn_charge(usage, answered=True, request={"max_tokens": 9},
                                        max_tokens=9, model="gpt-contract-test")
    assert reported == usage
    assert charged == pytest.approx(cost.cost_usd(10, 5, cache_creation_tokens=100,
                                                  cache_read_tokens=1000,
                                                  model="gpt-contract-test"))


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_the_preflight_names_the_model_without_a_completion(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, provider, "text")
    assert client.check()


@pytest.mark.parametrize("provider", sorted(FAKES))
def test_an_unpriced_model_is_refused_before_any_call(
        provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    install, _ = FAKES[provider]
    recorded = install(monkeypatch, "text")
    with pytest.raises(cost.UnpricedModel):
        llm.get_llm_client(provider, "no-such-model-0")
    assert recorded.requests == []


# --- the OpenAI-compatible adapter's own translation ------------------------


def test_openai_sends_tools_and_results_in_chat_completions_form(
        monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_openai(monkeypatch, "text")
    client = llm.get_llm_client("openai", "gpt-contract-test")
    assert isinstance(client, llm.ToolLLMClient)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": "go",
                                      "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "x"},
            {"type": "text", "text": "running"},
            {"type": "tool_use", "id": "call_1", "name": "run_python", "input": TOOL_INPUT}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call_1",
             "content": [{"type": "text", "text": "1"}]},
            {"type": "text", "text": "now answer"}]},
    ]
    client.converse(system="sys", messages=messages, tools=[TOOL], max_tokens=64,
                    allow_tools=False)
    body = recorded.requests[0]["body"]
    assert recorded.requests[0]["url"] == "https://api.openai.com/v1/chat/completions"
    assert body["max_completion_tokens"] == 64 and body["tool_choice"] == "none"
    assert body["tools"] == [{"type": "function", "function": {
        "name": "run_python", "description": "run code", "parameters": TOOL["input_schema"]}}]
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "running", "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "run_python", "arguments": json.dumps(TOOL_INPUT)}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "1"},
        {"role": "user", "content": "now answer"},
    ]


def test_gemini_sends_calls_results_and_signatures_in_its_own_form(
        monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_gemini(monkeypatch, "tool")
    client = llm.get_llm_client("gemini", "gemini-contract-test")
    assert isinstance(client, llm.ToolLLMClient)
    first = client.converse(system="sys", messages=[{"role": "user", "content": "go"}],
                            tools=[TOOL], max_tokens=64, allow_tools=True)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": list(first.content)},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call_1",
             "content": [{"type": "text", "text": "1"}]},
            {"type": "text", "text": "now answer"}]},
    ]
    client.converse(system="sys", messages=messages, tools=[TOOL], max_tokens=64,
                    allow_tools=False)
    request = recorded.requests[-1]
    assert request["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/"
                              "gemini-contract-test:generateContent")
    body = request["body"]
    assert body["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert body["generationConfig"] == {"maxOutputTokens": 64}
    assert body["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}
    assert body["tools"] == [{"functionDeclarations": [{
        "name": "run_python", "description": "run code",
        "parametersJsonSchema": TOOL["input_schema"]}]}]
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "go"}]},
        {"role": "model", "parts": [{"functionCall": {
            "id": "call_1", "name": "run_python", "args": TOOL_INPUT},
            "thoughtSignature": "sig-1"}]},
        # Trailing text is folded into the last functionResponse: Gemini
        # rejects both mixed functionResponse+text parts and consecutive user
        # turns with HTTP 400 (OMNI-294).
        {"role": "user", "parts": [
            {"functionResponse": {"id": "call_1", "name": "run_python",
                                  "response": {"output": "1\n\nnow answer"}}}]},
    ]


def test_gemini_turns_hold_function_responses_or_text_never_both() -> None:
    # OMNI-294: the workbench adds its closing note, or the note on a cut-off
    # turn, to the user turn that holds the tool results. Folding the text into
    # the last functionResponse keeps both parts pure and user/model alternating.
    calls = {"role": "assistant", "content": [
        {"type": "tool_use", "id": "a", "name": "run_python", "input": {}},
        {"type": "tool_use", "id": "b", "name": "run_python", "input": {}}]}
    results = [{"type": "tool_result", "tool_use_id": "a", "content": "1"},
               {"type": "tool_result", "tool_use_id": "b", "content": "not run"}]
    mixed = llm.to_gemini_contents([
        {"role": "user", "content": "go"}, calls,
        {"role": "user", "content": [*results, {"type": "text", "text": "closed"},
                                     {"type": "text", "text": "answer now"}]}])
    for turn in mixed:
        kinds = {next(iter(part)) for part in turn["parts"]}
        assert kinds <= {"functionResponse"} or "functionResponse" not in kinds, turn
    assert [turn["role"] for turn in mixed] == ["user", "model", "user"]
    assert len(mixed[2]["parts"]) == 2
    assert mixed[2]["parts"][0]["functionResponse"]["response"]["output"] == "1"
    assert (mixed[2]["parts"][1]["functionResponse"]["response"]["output"]
            == "not run\n\nclosed\n\nanswer now")
    # A turn of results only, or of text only, stays one turn.
    plain = llm.to_gemini_contents([{"role": "user", "content": "go"}, calls,
                                    {"role": "user", "content": results}])
    assert len(plain) == 3


def test_gemini_counts_thinking_as_output_and_hides_it_from_the_answer(
        monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_gemini(monkeypatch, "text")
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    client = llm.get_llm_client("gemini", "gemini-contract-test")
    response = client.complete(system="s", user="u", max_tokens=8)
    assert response.text == ANSWER
    assert response.usage == llm.TokenUsage(input_tokens=IN_TOKENS, output_tokens=OUT_TOKENS)
    assert recorded.requests[-1]["headers"] == {"x-goog-api-key": "g-key"}
    assert client.count_input(system="s", messages=[], tools=[]) == 42


def test_gemini_has_no_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_LLM_PROVIDER", "gemini")
    monkeypatch.delenv("SIS_LLM_MODEL", raising=False)
    with pytest.raises(ValueError, match="no default model"):
        llm.get_llm_client()


def test_openai_key_comes_from_the_env_then_the_secrets_source(
        monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_openai(monkeypatch, "text")
    client = llm.get_llm_client("openai", "gpt-contract-test")
    client.complete(system="s", user="u", max_tokens=8)
    assert recorded.requests[-1]["headers"] == {}, "a keyless server is sent no key"
    monkeypatch.setattr(settings, "cached_settings",
                        lambda: settings.Settings(llm_keys={"openai": "sk-file"}))
    client.complete(system="s", user="u", max_tokens=8)
    assert recorded.requests[-1]["headers"] == {"Authorization": "Bearer sk-file"}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    client.complete(system="s", user="u", max_tokens=8)
    assert recorded.requests[-1]["headers"] == {"Authorization": "Bearer sk-env"}


def test_openai_base_url_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_openai(monkeypatch, "text")
    monkeypatch.setenv("SIS_OPENAI_BASE_URL", "http://localhost:11434/v1/")
    llm.get_llm_client("openai", "gpt-contract-test").check()
    assert recorded.requests[0]["url"] == "http://localhost:11434/v1/models/gpt-contract-test"


def test_openai_has_no_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_LLM_PROVIDER", "openai")
    monkeypatch.delenv("SIS_LLM_MODEL", raising=False)
    with pytest.raises(ValueError, match="no default model"):
        llm.get_llm_client()


def test_secrets_source_blocks_give_each_provider_its_key() -> None:
    built = settings._build_settings("local", "memory", {
        "anthropic": {"api_key": "sk-ant-x"}, "openai": {"api_key": " sk-o "},
        "gemini": {"api_key": "g-1"},
        "atlassian": {"api_token": "not-an-llm-key"}, "mistral": {"api_key": ""}})
    assert dict(built.llm_keys) == {"anthropic": "sk-ant-x", "openai": "sk-o", "gemini": "g-1"}
    assert "sk-" not in repr(built)
    assert settings.settings_summary(built)["llm_keys_configured"] == ["anthropic", "gemini",
                                                                     "openai"]


# --- choosing a provider and model per role ---------------------------------


@pytest.fixture
def _clean_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SIS_LLM_PROVIDER", "SIS_LLM_MODEL", "SIS_REVIEWER_LLM_PROVIDER",
                 "SIS_REVIEWER_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_unset_the_reviewer_uses_the_proposers_choice(
        _clean_roles: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert llm.role_choice("reviewer") == llm.role_choice("proposer") == ("anthropic", None)
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-sonnet-5")
    assert llm.configured_model(role="reviewer") == "claude-sonnet-5"


def test_the_reviewer_can_use_another_model_or_provider(
        _clean_roles: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-sonnet-5")
    monkeypatch.setenv("SIS_REVIEWER_LLM_MODEL", "claude-haiku-5-5")
    assert llm.configured_model(role="reviewer") == "claude-haiku-5-5"
    assert llm.configured_model() == "claude-sonnet-5"
    monkeypatch.setenv("SIS_REVIEWER_LLM_PROVIDER", "openai")
    monkeypatch.delenv("SIS_REVIEWER_LLM_MODEL")
    # The proposer's model belongs to another provider, so it is not borrowed.
    assert llm.role_choice("reviewer") == ("openai", None)
    monkeypatch.setitem(cost.PRICING, "gpt-contract-test", (1.0, 4.0))
    monkeypatch.setenv("SIS_REVIEWER_LLM_MODEL", "gpt-contract-test")
    client = llm.get_llm_client(role="reviewer")
    assert isinstance(client, llm.OpenAICompatibleClient)


def test_an_unpriced_reviewer_model_is_refused_up_front(
        _clean_roles: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_REVIEWER_LLM_MODEL", "claude-opus-9")
    with pytest.raises(cost.UnpricedModel, match="reviewer.llm_model"):
        llm.ensure_proposer_priced()


def test_an_unknown_role_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown LLM role"):
        llm.role_choice("designer")


def test_the_review_asks_the_reviewers_client(
        _clean_roles: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import review

    asked: list[str] = []

    class _Approver:
        model = "claude-haiku-5-5"

        def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
            return llm.LLMResponse(text="APPROVE", cost_usd=0.01, model=self.model)

    def factory(*args: Any, role: str = "proposer", **kwargs: Any) -> Any:
        asked.append(role)
        return _Approver()

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setattr(llm, "get_llm_client", factory)
    from sis.contract import default_contract

    base = ("def sum_of_divisors(n: int) -> int:\n"
            "    return sum(d for d in range(1, n + 1) if n % d == 0)\n")
    review.review(review.Subject(default_contract(), base, base.replace("n + 1", "n+1")))
    assert asked == ["reviewer"]


def test_the_cycle_reserves_for_the_dearer_of_proposer_and_reviewer(
        _clean_roles: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import org

    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-haiku-5-5")
    cheap = org.proposal_estimate_usd(0.0)
    monkeypatch.setenv("SIS_REVIEWER_LLM_MODEL", "claude-fable-5-1")
    limit = int(config.get("proposer.output_limit"))
    assert org.proposal_estimate_usd(0.0) == pytest.approx(
        org.retry_estimate_usd(limit, "claude-fable-5-1"))
    assert org.proposal_estimate_usd(0.0) > cheap


# --- OMNI-281: follow-ups to the provider adapters ---------------------------


def _client_with(monkeypatch: pytest.MonkeyPatch, provider: str,
                 reply: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """A *provider* client whose every POST answers *reply*; the bodies sent."""
    install, model = FAKES[provider]
    install(monkeypatch, "text")   # prices the model
    sent: list[dict[str, Any]] = []

    def transport(method: str, url: str, body: dict[str, Any] | None,
                  headers: dict[str, str], timeout: float) -> dict[str, Any]:
        sent.append({"url": url, "body": body})
        return reply

    monkeypatch.setattr(llm, "_http_transport", transport)
    return llm.get_llm_client(provider, model), sent


_COUNTS = {"usage": {"prompt_tokens": IN_TOKENS, "completion_tokens": OUT_TOKENS},
           "usageMetadata": {"promptTokenCount": IN_TOKENS, "candidatesTokenCount": OUT_TOKENS}}


def test_openai_tool_arguments_sent_as_an_object_are_used(
        monkeypatch: pytest.MonkeyPatch) -> None:
    message = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "run_python", "arguments": TOOL_INPUT}}]}
    client, _ = _client_with(monkeypatch, "openai", {
        "choices": [{"message": message, "finish_reason": "tool_calls"}],
        "usage": _COUNTS["usage"]})
    turn = client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                           tools=[TOOL], max_tokens=64, allow_tools=True)
    assert [c.input for c in turn.calls] == [TOOL_INPUT]


@pytest.mark.parametrize("provider,reply", [
    ("openai", {"choices": [{"message": {"role": "assistant", "content": None,
                                         "tool_calls": "garbled"},
                             "finish_reason": "tool_calls"}], "usage": _COUNTS["usage"]}),
    ("gemini", {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": "garbled"}]}, "finishReason": "STOP"}],
        "usageMetadata": _COUNTS["usageMetadata"]}),
])
def test_tool_calls_that_cannot_be_read_still_charge_the_turn(
        monkeypatch: pytest.MonkeyPatch, provider: str, reply: dict[str, Any]) -> None:
    client, _ = _client_with(monkeypatch, provider, reply)
    with pytest.raises(llm.LLMCallFailed) as caught:
        client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                        tools=[TOOL], max_tokens=64, allow_tools=True)
    assert caught.value.cost_usd == pytest.approx(
        cost.cost_usd(IN_TOKENS, OUT_TOKENS, model=client.model))
    assert caught.value.cost_usd > 0


def test_a_gemini_prompt_blocked_before_any_candidate_is_a_refusal(
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client_with(monkeypatch, "gemini", {
        "promptFeedback": {"blockReason": "SAFETY"},
        "usageMetadata": {"promptTokenCount": IN_TOKENS}})
    response = client.complete(system="s", user="u", max_tokens=64)
    assert response.text == "" and response.stop_reason == "refusal"


_TOOL_FIELDS = {"tools", "tool_choice", "toolConfig"}


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_a_turn_without_tools_sends_no_tool_fields(
        monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    reply = (_openai_reply("text") if provider == "openai" else _gemini_reply("text"))
    client, sent = _client_with(monkeypatch, provider, reply)
    client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                    tools=[], max_tokens=64, allow_tools=False)
    body = sent[-1]["body"]
    assert body is not None
    assert not _TOOL_FIELDS & set(body)


def _anthropic_client(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _Recorded, _Recorded]:
    """An Anthropic client; what it sent to create and to count_tokens."""
    created = _install_anthropic(monkeypatch, "text")
    counted = _Recorded()
    sdk = sys.modules["anthropic"].Anthropic()

    def count_tokens(**request: Any) -> Any:
        counted.requests.append(request)
        return SimpleNamespace(input_tokens=42)

    sdk.messages.count_tokens = count_tokens
    return llm.get_llm_client("anthropic", FAKES["anthropic"][1]), created, counted


def test_an_anthropic_turn_without_tools_sends_no_tool_fields(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-306: it sent tools=[] and a tool_choice with them.
    client, created, _ = _anthropic_client(monkeypatch)
    client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                    tools=[], max_tokens=64, allow_tools=False)
    assert not _TOOL_FIELDS & set(created.requests[-1])


def test_an_anthropic_turn_with_tools_still_sends_them(monkeypatch: pytest.MonkeyPatch) -> None:
    client, created, counted = _anthropic_client(monkeypatch)
    client.count_input(system="s", messages=[{"role": "user", "content": "u"}], tools=[TOOL])
    client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                    tools=[TOOL], max_tokens=64, allow_tools=True)
    assert created.requests[-1]["tools"] == [TOOL]
    assert created.requests[-1]["tool_choice"] == {"type": "auto"}
    assert counted.requests[-1]["tools"] == [TOOL]


def test_a_count_without_tools_sends_no_tool_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-306: Gemini's countTokens and Anthropic's count_tokens got tools: [].
    client, _, counted = _anthropic_client(monkeypatch)
    client.count_input(system="s", messages=[{"role": "user", "content": "u"}], tools=[])
    assert not _TOOL_FIELDS & set(counted.requests[-1])
    gemini, sent = _client_with(monkeypatch, "gemini", {"totalTokens": 7})
    assert gemini.count_input(system="s", messages=[{"role": "user", "content": "u"}],
                              tools=[]) == 7
    body = sent[-1]["body"]
    assert body is not None and not _TOOL_FIELDS & set(body["generateContentRequest"])


def test_a_missing_text_is_empty_not_none() -> None:
    messages = [{"role": "assistant", "content": [{"type": "text", "text": None}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "c1",
                     "content": [{"type": "text", "text": None}]},
                    {"type": "text", "text": None}]}]
    rendered = json.dumps(llm.to_chat_messages("s", messages))
    assert "None" not in rendered and "null" not in rendered.replace('"content": null', "")


def test_a_gemini_text_part_of_none_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client_with(monkeypatch, "gemini", {
        "candidates": [{"content": {"role": "model", "parts": [{"text": None}, {"text": "ok"}]},
                        "finishReason": "STOP"}],
        "usageMetadata": _COUNTS["usageMetadata"]})
    assert client.complete(system="s", user="u", max_tokens=64).text == "ok"


def test_gemini_calls_without_an_id_get_ids_unique_across_turns(
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client_with(monkeypatch, "gemini", {
        "candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "run_python", "args": TOOL_INPUT}}]},
            "finishReason": "STOP"}],
        "usageMetadata": _COUNTS["usageMetadata"]})
    ids = [call.id for _ in range(3)
           for call in client.converse(system="s", messages=[{"role": "user", "content": "u"}],
                                       tools=[TOOL], max_tokens=64, allow_tools=True).calls]
    assert len(ids) == 3 and len(set(ids)) == 3


def test_gemini_count_without_a_total_falls_back_to_a_bound(
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client_with(monkeypatch, "gemini", {})
    counted = client.count_input(system="s" * 500, messages=[{"role": "user", "content": "u"}],
                                 tools=[TOOL])
    assert counted >= 500


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_http_transport_retries_a_busy_or_failing_provider(
        monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    import requests

    answers = [SimpleNamespace(status_code=status, text="busy", headers={"Retry-After": "2"},
                               json=lambda: {}),
               SimpleNamespace(status_code=200, text="{}", headers={},
                               json=lambda: {"ok": True})]
    slept: list[float] = []
    monkeypatch.setattr(requests, "request", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(llm, "_sleep", slept.append)
    assert llm._http_transport("POST", "https://api.example/v1", {}, {}, 30.0) == {"ok": True}
    assert slept == [2.0]


def test_http_transport_gives_up_after_its_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    calls: list[int] = []

    def busy(*a: Any, **k: Any) -> SimpleNamespace:
        calls.append(1)
        return SimpleNamespace(status_code=503, text="down", headers={}, json=lambda: {})

    monkeypatch.setattr(requests, "request", busy)
    monkeypatch.setattr(llm, "_sleep", lambda s: None)
    with pytest.raises(llm.ProviderHTTPError) as raised:
        llm._http_transport("POST", "https://api.example/v1", {}, {}, 30.0)
    assert raised.value.status_code == 503 and len(calls) == llm.HTTP_ATTEMPTS
    assert llm.refused_before_billing(raised.value)


def test_gemini_malformed_prompt_feedback_is_charged_as_failed_call(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-281: promptFeedback parsing runs inside _turn's try block so a
    # non-dict promptFeedback still charges worst-case cost via LLMCallFailed.
    client, _ = _client_with(monkeypatch, "gemini", {"promptFeedback": "blocked"})
    with pytest.raises(llm.LLMCallFailed) as caught:
        client.complete(system="s", user="u", max_tokens=64)
    assert caught.value.cost_usd > 0
