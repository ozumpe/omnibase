"""Tests for the provider-agnostic LLM port (sis.llm). No network, no keys."""

import pytest

from sis import cost, llm, proposer


class _FakeClient:
    """Stands in for a real provider client — records the prompt, returns canned text."""

    model = "fake-model-1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
        self.calls.append((system, user, max_tokens))
        return llm.LLMResponse(
            text="```python\ndef f(x: int) -> int:\n    return x\n```",
            cost_usd=0.02, model=self.model)


def test_default_provider_is_anthropic(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("SIS_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("SIS_LLM_MODEL", raising=False)
    client = llm.get_llm_client()
    assert isinstance(client, llm.AnthropicClient)
    assert client.model == llm.DEFAULT_ANTHROPIC_MODEL


def test_model_override(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-sonnet-5")
    assert llm.get_llm_client().model == "claude-sonnet-5"
    assert llm.configured_model() == "claude-sonnet-5"  # no API call


def test_an_unpriced_model_is_refused_before_any_call(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # L25 (OMNI-71): the client is built only to make a call, so refusing here
    # means an unpriced model never spends a dollar the cap cannot see.
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-opus-9")
    with pytest.raises(cost.UnpricedModel, match="claude-opus-9"):
        llm.get_llm_client()


def test_a_real_proposer_with_an_unpriced_model_is_refused_up_front(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-opus-9")
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    with pytest.raises(cost.UnpricedModel, match="proposer.llm_model"):
        llm.ensure_proposer_priced()
    monkeypatch.setenv("SIS_PROPOSER", "stub")
    llm.ensure_proposer_priced()   # the stub calls no model, so nothing to price
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_LLM_MODEL", "claude-opus-5-5")
    llm.ensure_proposer_priced()


def test_unknown_provider_fails_loudly(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_LLM_PROVIDER", "acme")
    with pytest.raises(ValueError, match="SIS_LLM_PROVIDER"):
        llm.get_llm_client()


def test_proposer_uses_the_configured_client(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The proposer is vendor-agnostic: it calls whatever sis.llm hands back, and
    # records that call's cost + model for the CEO brakes / episodic log.
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    fake = _FakeClient()
    monkeypatch.setattr(llm, "get_llm_client", lambda *a, **k: fake)

    out = proposer.propose("CURRENT SOURCE", 0.5)

    assert out == "def f(x: int) -> int:\n    return x\n"   # fences stripped
    assert proposer.last_cost_usd() == 0.02
    assert proposer.last_model() == "fake-model-1"
    assert "CURRENT SOURCE" in fake.calls[0][1]              # source went into the prompt


def test_the_anthropic_client_says_when_the_answer_was_cut_off(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # L33 (OMNI-78): stop_reason "max_tokens" means the text is not the whole answer.
    import sys
    from types import SimpleNamespace

    def fake_create(**kwargs):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="def f(")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=8000,
                                  cache_creation_input_tokens=0, cache_read_input_tokens=0),
            stop_reason=kwargs["_stop"],
        )

    for stop, cut in (("max_tokens", True), ("end_turn", False)):
        fake = SimpleNamespace(Anthropic=lambda stop=stop: SimpleNamespace(
            messages=SimpleNamespace(create=lambda **kw: fake_create(**kw, _stop=stop))))
        monkeypatch.setitem(sys.modules, "anthropic", fake)
        response = llm.AnthropicClient().complete(system="s", user="u", max_tokens=8000)
        assert response.truncated is cut, stop


def test_the_anthropic_client_reports_its_token_counts(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-220 (L76): only the cost came back, so a cut-off could not be told
    # from a long answer in the logs.
    import sys
    from types import SimpleNamespace

    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="def f(): ...")],
        usage=SimpleNamespace(input_tokens=5210, output_tokens=7570,
                              cache_creation_input_tokens=1200, cache_read_input_tokens=None),
        stop_reason="end_turn")
    fake = SimpleNamespace(Anthropic=lambda: SimpleNamespace(
        messages=SimpleNamespace(create=lambda **kw: message)))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    response = llm.AnthropicClient().complete(system="s", user="u", max_tokens=8000)
    assert response.usage == llm.TokenUsage(input_tokens=5210, output_tokens=7570,
                                            cache_creation_tokens=1200, cache_read_tokens=0)
    assert response.stop_reason == "end_turn"


def test_a_call_over_the_sdks_non_streaming_limit_is_streamed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-219: the SDK refuses a non-streaming call much above 21000 output
    # tokens, and the retry of a cut-off proposal asks for more. The first
    # call is sent as before.
    import sys
    from types import SimpleNamespace

    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="def f(): ...")],
        usage=SimpleNamespace(input_tokens=10, output_tokens=25000,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0),
        stop_reason="end_turn")
    how: list[tuple[str, int]] = []

    class _Stream:
        def __enter__(self) -> _Stream:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_final_message(self) -> SimpleNamespace:
            return message

    def create(**kw):  # type: ignore[no-untyped-def]
        how.append(("create", kw["max_tokens"]))
        return message

    def stream(**kw):  # type: ignore[no-untyped-def]
        how.append(("stream", kw["max_tokens"]))
        return _Stream()

    fake = SimpleNamespace(Anthropic=lambda: SimpleNamespace(
        messages=SimpleNamespace(create=create, stream=stream)))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    for limit in (16000, 32000):
        response = llm.AnthropicClient().complete(system="s", user="u", max_tokens=limit)
        assert response.text == "def f(): ..." and not response.truncated
    assert how == [("create", 16000), ("stream", 32000)]


def test_a_tool_turn_is_sent_back_as_the_sdk_returned_it(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # OMNI-206: the thinking before a tool call must go back with it, and every
    # turn's cost comes from that turn's usage. Blocks shaped like the SDK's
    # (a type and model_dump), so the test needs no anthropic package.
    import sys
    from types import SimpleNamespace

    def block(**fields: object) -> SimpleNamespace:
        return SimpleNamespace(**fields, model_dump=lambda exclude_none=True: dict(fields))

    sent: dict[str, object] = {}
    message = SimpleNamespace(
        content=[block(type="thinking", thinking="fit it", signature="sig"),
                 block(type="text", text="running"),
                 block(type="tool_use", id="t1", name="run_python", input={"code": "print(1)"})],
        stop_reason="tool_use",
        usage=SimpleNamespace(input_tokens=1000, output_tokens=200,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0))

    def create(**kwargs: object) -> SimpleNamespace:
        sent.update(kwargs)
        return message

    fake = SimpleNamespace(Anthropic=lambda: SimpleNamespace(
        messages=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    turn = llm.AnthropicClient("claude-opus-4-8").converse(
        system="s", messages=[{"role": "user", "content": "go"}],
        tools=[{"name": "run_python"}], max_tokens=8000, allow_tools=False)

    assert turn.calls == (llm.ToolCall("t1", "run_python", {"code": "print(1)"}),)
    assert [b["type"] for b in turn.content] == ["thinking", "text", "tool_use"]
    assert turn.content[0]["signature"] == "sig"
    assert turn.response.cost_usd > 0 and turn.response.text == "running"
    assert sent["tool_choice"] == {"type": "none"}
    first = sent["messages"][0]  # type: ignore[index]
    assert first["content"][-1]["cache_control"] == {"type": "ephemeral"}


class _Lost(Exception):
    """Like the SDK's APIConnectionError: no HTTP status, the answer never arrived."""


class _Status(Exception):
    """Like the SDK's APIStatusError: the request was answered with *status_code*."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def _sdk(monkeypatch, *, create=None, final=None):  # type: ignore[no-untyped-def]
    """A fake ``anthropic`` module whose create() or stream's final message raise."""
    import sys
    from types import SimpleNamespace

    class _Stream:
        def __enter__(self) -> _Stream:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_final_message(self) -> None:
            assert final is not None
            raise final

    def _create(**kw):  # type: ignore[no-untyped-def]
        assert create is not None
        raise create

    fake = SimpleNamespace(Anthropic=lambda: SimpleNamespace(
        messages=SimpleNamespace(create=_create, stream=lambda **kw: _Stream())))
    monkeypatch.setitem(sys.modules, "anthropic", fake)


@pytest.mark.parametrize("error", [_Lost("connection reset mid-stream"),
                                   _Status(200)])  # an error event inside a 200 stream
def test_a_stream_lost_midway_is_charged_its_worst_case(monkeypatch, error) -> None:  # type: ignore[no-untyped-def]
    # OMNI-267: the call raised, so nothing was charged and the spend brakes
    # undercounted a call that had already generated tokens.
    _sdk(monkeypatch, final=error)
    client = llm.AnthropicClient("claude-opus-4-8")
    with pytest.raises(llm.LLMCallFailed) as raised:
        client.complete(system="s" * 4000, user="u" * 2000, max_tokens=32000)
    failed = raised.value
    assert failed.__cause__ is error, "the SDK's error stays readable"
    assert failed.model == "claude-opus-4-8"
    _, out_price = cost.price("claude-opus-4-8")
    assert failed.cost_usd >= 32000 * out_price / 1_000_000, "the whole output limit"
    assert failed.cost_usd < 1.0
    assert "charged" in str(failed)


def test_a_lost_one_shot_call_and_a_lost_tool_turn_are_charged(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _sdk(monkeypatch, create=_Lost("read timed out"))
    client = llm.AnthropicClient("claude-opus-4-8")
    with pytest.raises(llm.LLMCallFailed) as one_shot:
        client.complete(system="s", user="u", max_tokens=8000)
    with pytest.raises(llm.LLMCallFailed) as turn:
        client.converse(system="s", messages=[{"role": "user", "content": "go"}],
                        tools=[{"name": "run_python"}], max_tokens=8000, allow_tools=True)
    assert one_shot.value.cost_usd > 0 and turn.value.cost_usd > 0


@pytest.mark.parametrize("status", [400, 401, 429, 529])
def test_a_request_refused_with_an_error_status_is_not_charged(monkeypatch, status) -> None:  # type: ignore[no-untyped-def]
    # Refused before any token was generated: the SDK's own error, uncharged.
    refused = _Status(status)
    _sdk(monkeypatch, create=refused)
    with pytest.raises(_Status) as raised:
        llm.AnthropicClient("claude-opus-4-8").complete(system="s", user="u", max_tokens=8000)
    assert raised.value is refused


def test_the_worst_case_covers_every_request_byte_and_the_output_limit() -> None:
    request = {"max_tokens": 1000, "system": "x" * 3000}
    in_price, out_price = cost.price("claude-opus-4-8")
    bound = llm.worst_case_usd(request, "claude-opus-4-8")
    assert bound >= (3000 * 1.25 * in_price + 1000 * out_price) / 1_000_000


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_http_transport_disables_and_refuses_redirects(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    # OMNI-278: requests does not strip custom headers like x-goog-api-key on
    # redirects, and redirects widen SSRF.
    from types import SimpleNamespace

    import requests

    seen: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs: object) -> SimpleNamespace:
        seen["method"] = method
        seen["url"] = url
        seen.update(kwargs)
        return SimpleNamespace(
            status_code=status,
            text='{"ok": true}',
            headers={"Location": "http://169.254.169.254/secret"},
            json=lambda: {"ok": True},
        )

    monkeypatch.setattr(requests, "request", fake_request)
    with pytest.raises(llm.ProviderHTTPError, match="redirect refused") as raised:
        llm._http_transport(
            "POST", "https://api.example/v1", {"a": 1}, {"x-goog-api-key": "top-secret"}, 30.0)
    assert seen["allow_redirects"] is False
    assert raised.value.status_code == status
    assert "top-secret" not in str(raised.value)
    assert "169.254.169.254" not in str(raised.value)
