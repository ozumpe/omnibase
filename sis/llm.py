"""sis.llm — a provider-agnostic LLM client (port + adapters).

The proposer builds the prompt and extracts the code; *which* model answers is
chosen here, behind a small port, so the loop never depends on one vendor.

Each role that calls a model picks its own provider and model (OMNI-275):
``proposer.llm_provider`` / ``proposer.llm_model`` for the proposer, and
``reviewer.llm_provider`` / ``reviewer.llm_model`` for the agent's own review,
which fall back to the proposer's. Provider SDKs are optional and imported
lazily, so the default in-memory/stub path needs none of them.

**Adding a provider** is one adapter class plus one line in ``_PROVIDERS`` (and
its key's variable in ``KEY_ENV``); docs/ENGINE_RULES.md § LLM providers says
what an adapter must do, and ``tests/test_llm_contract.py`` refuses a
registered provider that has no contract fake. Every adapter returns an
:class:`LLMResponse` with the generated text *and* the dollar cost of the call,
so the CEO's spend brakes work identically regardless of vendor; a model with
no row in ``sis/cost.py`` is refused before any call.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from sis import config, llm_log

DEFAULT_PROVIDER = "anthropic"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-6"

# Above about 21000 output tokens the anthropic SDK refuses a non-streaming
# call (it expects one that long to run past ten minutes). The proposer's
# first call stays below this and is sent as before; a longer one streams.
STREAMING_ABOVE = 20000


class LLMCallFailed(RuntimeError):
    """A call that failed once it may have been billed (OMNI-267).

    The connection was lost, timed out, or the stream broke after the request
    was sent, so the provider may have generated, and billed, tokens nobody
    saw. ``cost_usd`` is the most the call can have cost; the caller charges
    it, so the spend brakes never count such a call as free. The provider's
    own error is the ``__cause__``.
    """

    def __init__(self, message: str, *, cost_usd: float, model: str) -> None:
        super().__init__(message)
        self.cost_usd = cost_usd
        self.model = model


def refused_before_billing(exc: BaseException) -> bool:
    """Whether *exc* is the provider refusing the request with an error status. Pure.

    A request answered with an HTTP status of 400 or more generated nothing.
    Anything else may have been billed: a lost connection or a timeout carries
    no status, and an error event inside a stream arrives with the stream's 200.
    """
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and status >= 400


def worst_case_usd(request: Mapping[str, Any], model: str, *,
                   input_tokens: int | None = None) -> float:
    """The most a call sending *request* can cost on *model*. Pure.

    Uses *input_tokens* when a pre-counted upper bound is already known (e.g.
    the workbench's ``count_input`` bound, OMNI-292); otherwise each input
    token is at least one byte of the request as JSON, billed at the
    cache-write rate (the dearest), and the output runs to ``max_tokens``.
    """
    from sis.cost import price

    in_price, out_price = price(model)
    size = (input_tokens if input_tokens is not None
            else len(json.dumps(request, default=str).encode()))
    return (size * 1.25 * in_price + int(request["max_tokens"]) * out_price) / 1_000_000


def _send(client: Any, request: dict[str, Any], model: str, *,
          input_tokens: int | None = None) -> Any:
    """Send *request*, streamed if it must be; a call lost after sending raises
    :class:`LLMCallFailed` with its worst-case cost (OMNI-267)."""
    try:
        if needs_streaming(int(request["max_tokens"])):
            # The SDK refuses a non-streaming call this long (OMNI-219): the
            # retry of a cut-off proposal. The final message is the same object.
            with client.messages.stream(**request) as stream:
                return stream.get_final_message()
        return client.messages.create(**request)
    except Exception as exc:
        if refused_before_billing(exc):
            raise
        worst = worst_case_usd(request, model, input_tokens=input_tokens)
        raise LLMCallFailed(
            f"the {model} call failed after it was sent ({type(exc).__name__}: {exc}); "
            f"charged its worst case, ${worst:.4f}", cost_usd=worst, model=model) from exc


def needs_streaming(max_tokens: int) -> bool:
    """Whether a call with this output limit must be streamed. Pure."""
    return max_tokens > STREAMING_ABOVE


@dataclass(frozen=True)
class TokenUsage:
    """The token counts of one completion; counts only, never text."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0

    @classmethod
    def from_anthropic(cls, usage: Any) -> TokenUsage:
        """From an Anthropic ``message.usage`` object (duck-typed, like the cost)."""
        def count(name: str) -> int:
            return int(getattr(usage, name, 0) or 0)

        return cls(input_tokens=count("input_tokens"), output_tokens=count("output_tokens"),
                   cache_creation_tokens=count("cache_creation_input_tokens"),
                   cache_read_tokens=count("cache_read_input_tokens"))


def unmetered(usage: TokenUsage | None, *, answered: bool) -> bool:
    """Whether a reply's token counts cannot price it. Pure.

    True when there are none, when any count is negative, when they count no
    input (every call sends a prompt), or when they count no output for a
    reply that carries text or a tool call.
    """
    if usage is None:
        return True
    counts = (usage.input_tokens, usage.output_tokens,
              usage.cache_creation_tokens, usage.cache_read_tokens)
    if min(counts) < 0:
        return True
    if usage.input_tokens + usage.cache_creation_tokens + usage.cache_read_tokens == 0:
        return True
    return answered and usage.output_tokens == 0


def turn_charge(usage: TokenUsage | None, *, answered: bool, request: Mapping[str, Any],
                max_tokens: int, model: str,
                input_tokens: int | None = None) -> tuple[float, TokenUsage | None]:
    """The cost to charge for one answered turn, and the usage to report (OMNI-276).

    Priced from the reply's token counts, cache tokens included. A reply whose
    counts are :func:`unmetered` is charged the worst case of its request,
    with a warning on stderr, and reports no usage, so neither the spend
    brakes nor the workbench's prompt-size bound take its counts at face value.
    """
    from sis.cost import cost_usd

    if usage is not None and not unmetered(usage, answered=answered):
        return cost_usd(usage.input_tokens, usage.output_tokens,
                        cache_creation_tokens=usage.cache_creation_tokens,
                        cache_read_tokens=usage.cache_read_tokens, model=model), usage
    worst = worst_case_usd({**request, "max_tokens": max_tokens}, model,
                           input_tokens=input_tokens)
    print(f"[sis] WARNING: the {model} reply reported no usable token counts ({usage}); "
          f"charged its worst case, ${worst:.4f}", file=sys.stderr)
    return worst, None


@dataclass(frozen=True)
class LLMResponse:
    """One completion: the text, the model that produced it, and its $ cost.

    ``truncated`` says the answer stopped at the token limit, so it is not the
    whole answer (L33). ``usage`` and ``stop_reason`` are what a provider
    reports about the call, when it reports them.
    """

    text: str
    cost_usd: float
    model: str
    truncated: bool = False
    usage: TokenUsage | None = None
    stop_reason: str | None = None


@dataclass(frozen=True)
class ToolCall:
    """One tool call the model asked for: its id, the tool's name and its input."""

    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ToolTurn:
    """One turn of a conversation with tools (OMNI-206).

    *response* is the turn as a completion: its text, cost, usage and stop
    reason. *calls* are the tools it asked to run. *content* is the turn as the
    provider returned it, to be sent back unchanged in the next request (the
    thinking that led to a tool call must accompany it).
    """

    response: LLMResponse
    calls: tuple[ToolCall, ...]
    content: tuple[dict[str, Any], ...]


@runtime_checkable
class ToolLLMClient(Protocol):
    """A client that can hold a conversation in which the model calls tools.

    *messages* and *tools* are in the Anthropic Messages format, which other
    providers' adapters translate. *allow_tools* False lets the model answer
    only in text (``tool_choice: none``), which ends the conversation.
    """

    model: str

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> ToolTurn: ...

    def count_input(self, *, system: str, messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]]) -> int:
        """The input tokens a turn with this prompt would bill; free, no completion."""
        ...


class LLMClient(Protocol):
    """Turns a (system, user) prompt into text + the cost of the call."""

    model: str

    def complete(self, *, system: str, user: str, max_tokens: int) -> LLMResponse: ...

    def check(self) -> str:
        """Confirm the key and the model without a completion; the model's name.

        Read-only and free: the preflight's (OMNI-82). Raises what the provider
        raises for a key it rejects or a model it does not serve.
        """
        ...


class AnthropicClient:
    """Claude via the ``anthropic`` SDK (adaptive thinking, cached system prompt)."""

    def __init__(self, model: str = DEFAULT_ANTHROPIC_MODEL) -> None:
        from sis.cost import price

        price(model)   # an unpriced model is refused before any call (L25)
        self.model = model
        self._next_input_tokens: int | None = None

    def remember_input_count(self, tokens: int) -> None:
        """Bind a pre-counted input token upper bound to the next ``converse`` turn (OMNI-292)."""
        self._next_input_tokens = tokens

    def _pop_input_tokens(self) -> int | None:
        tokens = self._next_input_tokens
        self._next_input_tokens = None
        return tokens

    def complete(self, *, system: str, user: str, max_tokens: int) -> LLMResponse:
        import anthropic

        client = _anthropic(anthropic)
        request: dict[str, Any] = dict(
            model=self.model,
            max_tokens=max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
        )
        message = _send(client, request, self.model)
        text = "".join(block.text for block in message.content if block.type == "text")
        calls = any(block.type == "tool_use" for block in message.content)
        charged, usage = turn_charge(TokenUsage.from_anthropic(message.usage),
                                     answered=bool(text) or calls, request=request,
                                     max_tokens=max_tokens, model=self.model)
        return LLMResponse(
            text=text, cost_usd=charged, model=self.model,
            truncated=message.stop_reason == "max_tokens", usage=usage,
            stop_reason=None if message.stop_reason is None else str(message.stop_reason))

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> ToolTurn:
        """One turn of a tool conversation (OMNI-206); its cost from the turn's usage."""
        import anthropic

        client = _anthropic(anthropic)
        request: dict[str, Any] = dict(
            model=self.model,
            max_tokens=max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            messages=_cache_last_turn(messages),
        )
        if tools:   # no tools: no tool fields at all
            request["tools"] = tools
            request["tool_choice"] = {"type": "auto" if allow_tools else "none"}
        counted = self._pop_input_tokens()
        message = _send(client, request, self.model, input_tokens=counted)
        text = "".join(block.text for block in message.content if block.type == "text")
        calls = tuple(ToolCall(id=str(block.id), name=str(block.name),
                               input=dict(block.input) if isinstance(block.input, dict) else {})
                      for block in message.content if block.type == "tool_use")
        charged, usage = turn_charge(TokenUsage.from_anthropic(message.usage),
                                     answered=bool(text) or bool(calls), request=request,
                                     max_tokens=max_tokens, model=self.model,
                                     input_tokens=counted)
        response = LLMResponse(
            text=text, cost_usd=charged, model=self.model,
            truncated=message.stop_reason == "max_tokens", usage=usage,
            stop_reason=None if message.stop_reason is None else str(message.stop_reason))
        content = tuple(block.model_dump(exclude_none=True) for block in message.content)
        return ToolTurn(response=response, calls=calls, content=content)

    def count_input(self, *, system: str, messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]]) -> int:
        """``POST /v1/messages/count_tokens``: free, and no completion is made."""
        import anthropic

        request: dict[str, Any] = dict(model=self.model, system=system, messages=messages)
        if tools:
            request["tools"] = tools
        counted = _anthropic(anthropic).messages.count_tokens(**request)
        return int(counted.input_tokens)

    def check(self) -> str:
        """``GET /v1/models/{model}``: a 401 for a bad key, a 404 for an unknown model."""
        import anthropic

        info = _anthropic(anthropic).models.retrieve(self.model)
        return str(getattr(info, "display_name", None) or self.model)


def _cache_last_turn(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*messages* with a cache breakpoint on the first and the last user turn. Pure.

    A tool conversation sends everything again each turn; cached, the
    repeated prefix bills at a tenth of the input rate. The caller's list is
    not changed.
    """
    marked: list[dict[str, Any]] = []
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    points = {users[0], users[-1]} if users else set()
    for i, message in enumerate(messages):
        content = message.get("content")
        if i in points and isinstance(content, list) and content:
            blocks = [dict(block) for block in content]
            blocks[-1]["cache_control"] = {"type": "ephemeral"}
            message = {**message, "content": blocks}
        elif i in points and isinstance(content, str):
            message = {**message, "content": [{"type": "text", "text": content,
                                               "cache_control": {"type": "ephemeral"}}]}
        marked.append(message)
    return marked


def _anthropic(module: Any) -> Any:
    """An ``anthropic.Anthropic`` client with :func:`api_key`'s key; with none
    found, the SDK's own lookup, as before (OMNI-275)."""
    key = api_key("anthropic")
    return module.Anthropic(api_key=key) if key else module.Anthropic()


class ProviderHTTPError(RuntimeError):
    """A provider answered with an HTTP error status: it refused the request,
    so nothing was generated or billed (``refused_before_billing``)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code


# How long one completion request may take (Chat Completions, Gemini); a long answer with
# reasoning can run for minutes.
OPENAI_TIMEOUT_S = 600.0

# finish_reason -> the stop_reason vocabulary the callers read (Anthropic's).
_OPENAI_STOP = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use",
                "function_call": "tool_use", "content_filter": "refusal"}


# A busy (429) or failing (5xx) provider is asked again, a few times, before
# its status is raised; an error status generated nothing, so a retry is free.
HTTP_ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_AFTER_CAP_S = 30.0
_sleep: Callable[[float], None] = time.sleep


def retry_delay_s(attempt: int, retry_after: str | None) -> float:
    """Seconds to wait before attempt *attempt* + 1. Pure.

    The provider's ``Retry-After`` in seconds if it sent one, else 1, 2, 4 ...;
    capped, so a provider cannot park the loop.
    """
    try:
        asked = float(retry_after) if retry_after is not None else None
    except ValueError:
        asked = None
    wait = asked if asked is not None and asked >= 0 else float(2 ** (attempt - 1))
    return min(wait, _RETRY_AFTER_CAP_S)


def _http_transport(method: str, url: str, body: dict[str, Any] | None,
                    headers: dict[str, str], timeout: float) -> dict[str, Any]:
    """One JSON request; redirects and error statuses raise :class:`ProviderHTTPError`.

    A 429 or 5xx answer is retried up to :data:`HTTP_ATTEMPTS` times in all.
    """
    import requests

    for attempt in range(1, HTTP_ATTEMPTS + 1):
        # Never follow redirects: requests strips Authorization across hosts, not
        # custom headers like x-goog-api-key, and redirects widen SSRF (OMNI-278).
        response = requests.request(
            method, url, json=body, headers=headers, timeout=timeout, allow_redirects=False)
        if response.status_code not in RETRY_STATUSES or attempt == HTTP_ATTEMPTS:
            break
        _sleep(retry_delay_s(attempt, (getattr(response, "headers", None) or {}).get(
            "Retry-After")))
    if 300 <= response.status_code < 400:
        raise ProviderHTTPError(
            response.status_code, "redirect refused (allow_redirects=False)")
    if response.status_code >= 400:
        raise ProviderHTTPError(response.status_code, response.text[:300])
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"{url} answered with {type(data).__name__}, not an object")
    return data


def _result_text(content: Any) -> str:
    """A ``tool_result`` block's content as text. Pure."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(block.get("text") or "") for block in content
                       if isinstance(block, dict) and block.get("type") == "text")
    return "" if content is None else str(content)


def to_chat_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic Messages turns as Chat Completions messages. Pure.

    Thinking blocks and cache marks are dropped; a ``tool_use`` becomes a
    ``tool_calls`` entry and each ``tool_result`` a ``tool`` message, which
    must follow the assistant turn that asked for it.
    """
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        blocks = [block for block in content or [] if isinstance(block, dict)]
        if role == "assistant":
            text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
            calls = [{"id": str(b["id"]), "type": "function",
                      "function": {"name": str(b["name"]),
                                   "arguments": json.dumps(b.get("input") or {})}}
                     for b in blocks if b.get("type") == "tool_use"]
            turn: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                turn["tool_calls"] = calls
            out.append(turn)
            continue
        texts: list[str] = []
        for block in blocks:
            if block.get("type") == "tool_result":
                out.append({"role": "tool", "tool_call_id": str(block["tool_use_id"]),
                            "content": _result_text(block.get("content"))})
            elif block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
        if texts:
            out.append({"role": "user", "content": "\n\n".join(texts)})
    return out


def to_chat_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic tool definitions as Chat Completions functions. Pure."""
    return [{"type": "function",
             "function": {"name": str(tool["name"]),
                          "description": str(tool.get("description", "")),
                          "parameters": tool.get("input_schema") or {"type": "object"}}}
            for tool in tools]


def _tool_arguments(raw: Any) -> dict[str, Any]:
    """A Chat Completions call's ``arguments``: JSON text, or an object as some
    servers send it; anything else is no arguments. Pure."""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def chat_tool_calls(raw: Any) -> list[ToolCall]:
    """A Chat Completions message's ``tool_calls`` as tool calls. Pure; a shape
    it cannot read raises."""
    calls: list[ToolCall] = []
    for call in raw or []:
        function = call.get("function") or {}
        calls.append(ToolCall(id=str(call.get("id")), name=str(function.get("name")),
                              input=_tool_arguments(function.get("arguments"))))
    return calls


def _unreadable(response: LLMResponse, exc: Exception) -> LLMCallFailed:
    """A billed reply whose tool calls could not be read: the turn's cost travels
    with the error, so the brakes still charge it (OMNI-281)."""
    return LLMCallFailed(
        f"the {response.model} reply could not be read ({type(exc).__name__}: {exc}); "
        f"charged the turn, ${response.cost_usd:.4f}",
        cost_usd=response.cost_usd, model=response.model)


class OpenAICompatibleClient:
    """Any model served through an OpenAI-style Chat Completions API (OMNI-275).

    ``adapters.openai_base_url`` names the server (OpenAI's by default; a local
    or third-party one speaks the same API). The key is ``$OPENAI_API_KEY`` or
    ``openai.api_key`` in the secrets source; a server that needs none is sent
    none. The cost counts every prompt token at the full input rate (cached
    ones included) so the spend cap never under-counts.
    """

    def __init__(self, model: str, base_url: str | None = None) -> None:
        from sis.cost import price

        price(model)   # an unpriced model is refused before any call (L25)
        self.model = model
        self.base_url = (base_url or str(config.get("adapters.openai_base_url"))).rstrip("/")
        self._next_input_tokens: int | None = None

    def remember_input_count(self, tokens: int) -> None:
        self._next_input_tokens = tokens

    def _pop_input_tokens(self) -> int | None:
        tokens = self._next_input_tokens
        self._next_input_tokens = None
        return tokens

    def _headers(self) -> dict[str, str]:
        key = api_key("openai")
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _turn(self, request: dict[str, Any], max_tokens: int, *,
              input_tokens: int | None = None) -> tuple[LLMResponse, dict[str, Any]]:
        """Send *request*; the completion and the reply's message. A call lost
        after sending raises :class:`LLMCallFailed` with its worst case."""
        try:
            data = _http_transport("POST", f"{self.base_url}/chat/completions", request,
                                   self._headers(), OPENAI_TIMEOUT_S)
            choice = data["choices"][0]
            message = dict(choice.get("message") or {})
            usage = data.get("usage") or {}
            tokens = TokenUsage(input_tokens=int(usage.get("prompt_tokens") or 0),
                                output_tokens=int(usage.get("completion_tokens") or 0))
        except Exception as exc:
            if refused_before_billing(exc):
                raise
            worst = worst_case_usd({**request, "max_tokens": max_tokens}, self.model,
                                   input_tokens=input_tokens)
            raise LLMCallFailed(
                f"the {self.model} call failed after it was sent ({type(exc).__name__}: "
                f"{exc}); charged its worst case, ${worst:.4f}",
                cost_usd=worst, model=self.model) from exc
        finish = choice.get("finish_reason")
        text = str(message.get("content") or "")
        charged, usage = turn_charge(tokens, answered=bool(text) or bool(message.get("tool_calls")),
                                     request=request, max_tokens=max_tokens, model=self.model,
                                     input_tokens=input_tokens)
        response = LLMResponse(
            text=text, cost_usd=charged,
            model=self.model, truncated=finish == "length", usage=usage,
            stop_reason=None if finish is None else _OPENAI_STOP.get(str(finish), str(finish)))
        return response, message

    def complete(self, *, system: str, user: str, max_tokens: int) -> LLMResponse:
        request: dict[str, Any] = {
            "model": self.model, "max_completion_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
        return self._turn(request, max_tokens)[0]

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> ToolTurn:
        """One turn of a tool conversation; *messages* and the returned content
        are in the Anthropic format the workbench keeps."""
        request: dict[str, Any] = {
            "model": self.model, "max_completion_tokens": max_tokens,
            "messages": to_chat_messages(system, messages)}
        if tools:   # an empty list is refused by the real API
            request["tools"] = to_chat_tools(tools)
            request["tool_choice"] = "auto" if allow_tools else "none"
        response, message = self._turn(request, max_tokens,
                                       input_tokens=self._pop_input_tokens())
        try:
            calls = chat_tool_calls(message.get("tool_calls"))
        except Exception as exc:
            raise _unreadable(response, exc) from exc
        content: list[dict[str, Any]] = []
        if response.text:
            content.append({"type": "text", "text": response.text})
        content.extend({"type": "tool_use", "id": c.id, "name": c.name, "input": c.input}
                       for c in calls)
        return ToolTurn(response=response, calls=tuple(calls), content=tuple(content))

    def count_input(self, *, system: str, messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]]) -> int:
        """An upper bound, without a call: the request's size in bytes.

        Chat Completions has no free counting endpoint, and no token is
        shorter than a byte, so a budget checked against this never undershoots.
        """
        request = {"messages": to_chat_messages(system, messages),
                   "tools": to_chat_tools(tools)}
        return len(json.dumps(request).encode())

    def check(self) -> str:
        """``GET /models/{model}``: a 401 for a bad key, a 404 for an unknown model."""
        info = _http_transport("GET", f"{self.base_url}/models/{self.model}", None,
                               self._headers(), 30.0)
        return str(info.get("id") or self.model)


# finishReason -> the stop_reason vocabulary the callers read (Anthropic's).
_GEMINI_STOP = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens", "SAFETY": "refusal",
                "RECITATION": "refusal", "PROHIBITED_CONTENT": "refusal",
                "BLOCKLIST": "refusal", "SPII": "refusal"}


def to_gemini_contents(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic Messages turns as Gemini ``contents``. Pure.

    The assistant is the ``model`` role. A ``tool_use`` becomes a
    ``functionCall`` part, sent back with the ``thought_signature`` Gemini
    gave it; a ``tool_result`` becomes a ``functionResponse`` part, which
    names the function, so the name is looked up by the call's id. Thinking
    blocks and cache marks are dropped.

    A user turn holding both tool results and text (the workbench's closing
    note) folds the text into the last ``functionResponse`` output rather than
    mixing ``text`` and ``functionResponse`` parts or emitting two consecutive
    ``user`` turns — Gemini ``v1beta`` rejects both with HTTP 400 (OMNI-294).
    """
    names: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for message in messages:
        role = "model" if message.get("role") == "assistant" else "user"
        content = message.get("content")
        if isinstance(content, str):
            out.append({"role": role, "parts": [{"text": content}]})
            continue
        parts: list[dict[str, Any]] = []
        for block in content or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                parts.append({"text": str(block["text"])})
            elif kind == "tool_use":
                names[str(block["id"])] = str(block["name"])
                part: dict[str, Any] = {"functionCall": {
                    "id": str(block["id"]), "name": str(block["name"]),
                    "args": block.get("input") or {}}}
                if block.get("thought_signature"):
                    part["thoughtSignature"] = block["thought_signature"]
                parts.append(part)
            elif kind == "tool_result":
                call_id = str(block["tool_use_id"])
                parts.append({"functionResponse": {
                    "id": call_id, "name": names.get(call_id, "tool"),
                    "response": {"output": _result_text(block.get("content"))}}})
        responses = [part for part in parts if "functionResponse" in part]
        if responses and len(responses) < len(parts):
            notes = [part["text"] for part in parts if "text" in part]
            if notes:
                last = responses[-1]["functionResponse"]["response"]
                prefix = f"{last['output']}\n\n" if last.get("output") else ""
                last["output"] = prefix + "\n\n".join(notes)
            out.append({"role": role, "parts": responses})
        elif parts:
            out.append({"role": role, "parts": parts})
    return out


def to_gemini_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic tool definitions as one Gemini ``functionDeclarations`` tool. Pure."""
    if not tools:
        return []
    return [{"functionDeclarations": [
        {"name": str(tool["name"]), "description": str(tool.get("description", "")),
         "parametersJsonSchema": tool.get("input_schema") or {"type": "object"}}
        for tool in tools]}]


def gemini_tool_calls(parts: list[Any]) -> tuple[list[ToolCall], list[dict[str, Any]]]:
    """A Gemini reply's function calls, and their ``tool_use`` blocks; a shape it
    cannot read raises. A call without an id gets one that no other turn shares,
    since the results go back by id."""
    calls: list[ToolCall] = []
    blocks: list[dict[str, Any]] = []
    for part in (p for p in parts if isinstance(p, dict) and "functionCall" in p):
        call = part["functionCall"] or {}
        args = call.get("args")
        tool_call = ToolCall(id=str(call.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                             name=str(call.get("name")),
                             input=dict(args) if isinstance(args, dict) else {})
        calls.append(tool_call)
        block: dict[str, Any] = {"type": "tool_use", "id": tool_call.id,
                                 "name": tool_call.name, "input": tool_call.input}
        if part.get("thoughtSignature"):
            block["thought_signature"] = part["thoughtSignature"]
        blocks.append(block)
    return calls, blocks


class GeminiClient:
    """Google's Gemini models through the Gemini API's ``generateContent`` (OMNI-275).

    ``adapters.gemini_base_url`` names the API; the key is ``$GEMINI_API_KEY``
    or ``gemini.api_key`` in the secrets source, sent as ``x-goog-api-key``.
    Thinking tokens are billed as output, so they count as output here; every
    prompt token counts at the full input rate (cached ones too), so the
    spend cap never under-counts. ``count_input`` uses ``countTokens``, which
    is free.
    """

    def __init__(self, model: str, base_url: str | None = None) -> None:
        from sis.cost import price

        price(model)   # an unpriced model is refused before any call (L25)
        self.model = model
        self.base_url = (base_url or str(config.get("adapters.gemini_base_url"))).rstrip("/")
        self._next_input_tokens: int | None = None

    def remember_input_count(self, tokens: int) -> None:
        self._next_input_tokens = tokens

    def _pop_input_tokens(self) -> int | None:
        tokens = self._next_input_tokens
        self._next_input_tokens = None
        return tokens

    def _headers(self) -> dict[str, str]:
        key = api_key("gemini")
        return {"x-goog-api-key": key} if key else {}

    def _url(self, method: str = "") -> str:
        return f"{self.base_url}/models/{self.model}{method}"

    def _turn(self, request: dict[str, Any], max_tokens: int, *,
              input_tokens: int | None = None) -> tuple[LLMResponse, list[Any]]:
        """Send *request*; the completion and the reply's parts. A call lost
        after sending raises :class:`LLMCallFailed` with its worst case."""
        try:
            data = _http_transport("POST", self._url(":generateContent"), request,
                                   self._headers(), OPENAI_TIMEOUT_S)
            candidates = data.get("candidates") or [{}]
            candidate = candidates[0]
            parts = list((candidate.get("content") or {}).get("parts") or [])
            blocked = (data.get("promptFeedback") or {}).get("blockReason")
            usage = data.get("usageMetadata") or {}
            output = int(usage.get("candidatesTokenCount") or 0) + int(
                usage.get("thoughtsTokenCount") or 0)
            tokens = TokenUsage(input_tokens=int(usage.get("promptTokenCount") or 0),
                                output_tokens=output)
        except Exception as exc:
            if refused_before_billing(exc):
                raise
            worst = worst_case_usd({**request, "max_tokens": max_tokens}, self.model,
                                   input_tokens=input_tokens)
            raise LLMCallFailed(
                f"the {self.model} call failed after it was sent ({type(exc).__name__}: "
                f"{exc}); charged its worst case, ${worst:.4f}",
                cost_usd=worst, model=self.model) from exc
        finish = candidate.get("finishReason")
        calls = any(isinstance(p, dict) and "functionCall" in p for p in parts)
        stop = ("refusal" if blocked and not data.get("candidates")
                else "tool_use" if calls and finish in (None, "STOP")
                else None if finish is None else _GEMINI_STOP.get(str(finish), str(finish)))
        text = "".join(str(p.get("text") or "") for p in parts
                       if isinstance(p, dict) and "text" in p and not p.get("thought"))
        charged, usage = turn_charge(tokens, answered=bool(text) or calls, request=request,
                                     max_tokens=max_tokens, model=self.model,
                                     input_tokens=input_tokens)
        response = LLMResponse(
            text=text,
            cost_usd=charged,
            model=self.model, truncated=finish == "MAX_TOKENS", usage=usage, stop_reason=stop)
        return response, parts

    def _request(self, system: str, contents: list[dict[str, Any]],
                 max_tokens: int) -> dict[str, Any]:
        return {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                "generationConfig": {"maxOutputTokens": max_tokens}}

    def complete(self, *, system: str, user: str, max_tokens: int) -> LLMResponse:
        request = self._request(system, [{"role": "user", "parts": [{"text": user}]}],
                                max_tokens)
        return self._turn(request, max_tokens)[0]

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> ToolTurn:
        """One turn of a tool conversation; *messages* and the returned content
        are in the Anthropic format the workbench keeps."""
        request = self._request(system, to_gemini_contents(messages), max_tokens)
        if tools:   # no tools: no tool fields at all
            request["tools"] = to_gemini_tools(tools)
            request["toolConfig"] = {"functionCallingConfig": {
                "mode": "AUTO" if allow_tools else "NONE"}}
        response, parts = self._turn(request, max_tokens,
                                     input_tokens=self._pop_input_tokens())
        try:
            calls, blocks = gemini_tool_calls(parts)
        except Exception as exc:
            raise _unreadable(response, exc) from exc
        content: list[dict[str, Any]] = []
        if response.text:
            content.append({"type": "text", "text": response.text})
        content.extend(blocks)
        return ToolTurn(response=response, calls=tuple(calls), content=tuple(content))

    def count_input(self, *, system: str, messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]]) -> int:
        """``models/{model}:countTokens``: free, and no completion is made."""
        inner: dict[str, Any] = {
            "model": f"models/{self.model}",
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": to_gemini_contents(messages)}
        if tools:
            inner["tools"] = to_gemini_tools(tools)
        request = {"generateContentRequest": inner}
        counted = _http_transport("POST", self._url(":countTokens"), request,
                                  self._headers(), 30.0)
        total = counted.get("totalTokens")
        if isinstance(total, int) and total > 0:
            return total
        # No count: the request's size in bytes, which no tokeniser exceeds.
        return len(json.dumps(request, default=str).encode())

    def check(self) -> str:
        """``GET models/{model}``: a bad key or an unknown model is an error status."""
        info = _http_transport("GET", self._url(), None, self._headers(), 30.0)
        return str(info.get("displayName") or self.model)


def _make_anthropic(model: str | None) -> LLMClient:
    return AnthropicClient(model or DEFAULT_ANTHROPIC_MODEL)


def _make_openai(model: str | None) -> LLMClient:
    if not model:
        raise ValueError("the 'openai' provider has no default model: name one in "
                         "proposer.llm_model or reviewer.llm_model")
    return OpenAICompatibleClient(model)


def _make_gemini(model: str | None) -> LLMClient:
    if not model:
        raise ValueError("the 'gemini' provider has no default model: name one in "
                         "proposer.llm_model or reviewer.llm_model")
    return GeminiClient(model)


# provider name -> factory(model_override) -> client. Register a new vendor here,
# with the environment variable of its key in KEY_ENV; add its models' prices to
# sis/cost.py so the spend brakes stay accurate.
_PROVIDERS: dict[str, Callable[[str | None], LLMClient]] = {
    "anthropic": _make_anthropic,
    "openai": _make_openai,
    "gemini": _make_gemini,
}

# provider name -> the environment variable that holds its API key. The
# secrets source's ``<provider>: {api_key: ...}`` block is the fallback.
KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

# The roles that call a model, each with its own provider and model (OMNI-275).
ROLES = ("proposer", "reviewer", "researcher")
# The roles a loop cycle calls, which its spend estimate and price check cover.
# The researcher runs outside cycles under its own budget (OMNI-323).
CYCLE_ROLES = ("proposer", "reviewer")


def api_key(provider: str) -> str | None:
    """*provider*'s key: its ``KEY_ENV`` variable, else the secrets source's
    ``<provider>.api_key``; None if neither has one."""
    from sis import settings

    return settings.llm_key(provider, KEY_ENV.get(provider))


def role_choice(role: str = "proposer") -> tuple[str, str | None]:
    """The ``(provider, model)`` configured for *role*; model None means the
    provider's default. Reads the configuration.

    The reviewer's and the researcher's unset keys fall back to the
    proposer's; a model falls back only while its provider is the proposer's,
    since a model id belongs to one provider.
    """
    if role not in ROLES:
        raise ValueError(f"unknown LLM role {role!r} (known: {', '.join(ROLES)})")
    provider = str(config.get("proposer.llm_provider")).lower()
    model = config.get("proposer.llm_model")
    if role == "proposer":
        return provider, model
    own_provider, own_model = config.get(f"{role}.llm_provider"), config.get(f"{role}.llm_model")
    if own_provider and str(own_provider).lower() != provider:
        return str(own_provider).lower(), own_model
    return provider, own_model or model


def get_llm_client(provider: str | None = None, model: str | None = None, *,
                   role: str = "proposer", record_prompt: bool = True) -> LLMClient:
    """The LLM client configured for *role* (``<role>.llm_provider`` / ``<role>.llm_model``).

    Its calls are recorded, prompt and answer (:mod:`sis.llm_log`, OMNI-346);
    pass ``record_prompt=False`` to keep metadata and answers without storing
    raw third-party document text.
    """
    chosen_provider, chosen_model = role_choice(role)
    name = (provider or chosen_provider).lower()
    factory = _PROVIDERS.get(name)
    if factory is None:
        known = ", ".join(sorted(_PROVIDERS))
        env = "SIS_LLM_PROVIDER" if role == "proposer" else f"SIS_{role.upper()}_LLM_PROVIDER"
        raise ValueError(f"Unknown {role}.llm_provider={name!r} ({env}; known: {known})")
    client = factory(model or (chosen_model if name == chosen_provider else None))
    return llm_log.recorded(client, role, record_prompt=record_prompt)


def ensure_proposer_priced() -> None:
    """Refuse a real proposer or reviewer whose model has no price, before any spend (L25).

    The clients are built only when a proposal or a review is asked for,
    inside a cycle whose spend is already reserved; checking here lets
    ``run_cycle`` refuse first.
    """
    if config.get("proposer.backend") == "stub":
        return
    from sis.cost import UnpricedModel

    for role in CYCLE_ROLES:
        try:
            get_llm_client(role=role)
        except UnpricedModel as exc:
            raise UnpricedModel(
                f"{exc}. Set {role}.llm_model to a priced model, or add its published "
                "rates to sis/cost.py.") from None


def configured_model(provider: str | None = None, model: str | None = None, *,
                     role: str = "proposer") -> str:
    """The model ``get_llm_client`` would use for *role* — for the episodic log; makes no call."""
    return get_llm_client(provider, model, role=role).model
