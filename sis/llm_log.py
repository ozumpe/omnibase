"""sis.llm_log — every prompt and answer, kept with the run's records (OMNI-346).

The episodic log says what a model call cost and how its cycle ended, never
what was asked or answered, and the provider deletes its copy after a while.
:func:`recorded` makes a client append each call to ``runtime/llm_calls.jsonl``,
which :mod:`sis.artifact_sync` uploads to the run's private folder. The file is
gitignored: a prompt or answer never enters the public repo.

``sis.llm.get_llm_client`` wraps every client it hands out, so a new provider
or role is recorded without doing anything. One row per call: when, role,
model, the prompt, the answer or the error, cost and token counts.

**A conversation is not repeated.** Each turn sends all earlier ones again, so
a ``converse`` row holds only the messages that changed since the last row of
the same ``conversation``, from index ``messages_from`` on; the system prompt
and tools are in its first row.

**Secrets are stripped** from the finished row (:func:`redact`): every
credential this process knows
(:func:`sis.settings.known_secrets`), and anything shaped like a common API key.

**Recording never changes a call.** A row that cannot be written is a warning;
the answer, or the call's own exception, reaches the caller either way.
"""

from __future__ import annotations

import dataclasses
import datetime
import fcntl
import json
import math
import os
import re
import sys
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sis import config, settings
from sis.paths import RUNTIME_DIR

if TYPE_CHECKING:
    from sis.llm import LLMClient, LLMResponse, ToolTurn

LLM_CALLS = RUNTIME_DIR / "llm_calls.jsonl"
_DEFAULT_LLM_CALLS = LLM_CALLS

MASK = "[redacted]"
# A shorter value would blank ordinary text wherever it occurs.
_MIN_SECRET_CHARS = 8
# Common key shapes, for a credential this process does not know as one:
# Anthropic/OpenAI, GitHub, AWS access key ids, Google, Atlassian. Matched at the
# start of a word ("risk-..." is not one) or after a JSON escape such as ``\\n``,
# whose letter would otherwise read as part of the word.
_KEY_SHAPES = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[bfnrt]))"
    r"(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])|AIza[A-Za-z0-9_-]{30,}"
    r"|ATATT[A-Za-z0-9_=-]{20,})")


def _clean(value: Any) -> Any:
    """Replace non-finite floats so every recorded line is valid JSON. Pure."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(item) for item in value]
    return value


def redact(row: str, secrets: Iterable[str]) -> str:
    """*row*, a line of JSON, without *secrets* or anything shaped like a key. Pure."""
    for secret in sorted(set(secrets), key=len, reverse=True):
        if len(secret) < _MIN_SECRET_CHARS:
            continue
        forms = (
            json.dumps(secret, ensure_ascii=False)[1:-1],
            json.dumps(repr(secret)[1:-1], ensure_ascii=False)[1:-1],
        )
        for form in dict.fromkeys(forms):
            row = row.replace(form, MASK)
    return _KEY_SHAPES.sub(MASK, row)


def _append(row: Mapping[str, Any]) -> None:
    """Append *row* to :data:`LLM_CALLS`; a failure is a warning, never raised."""
    try:
        path: Path = LLM_CALLS
        if path == _DEFAULT_LLM_CALLS and config.get("episodic.store") == "none":
            return
        line = redact(json.dumps(_clean(row), ensure_ascii=False, default=str, allow_nan=False),
                      settings.known_secrets()) + "\n"
        data = line.encode("utf-8", errors="replace")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Lock and flush: role actors are separate processes, and prompts can be
        # hundreds of KB (larger than any single-write atomicity guarantee).
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(data)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception as exc:  # noqa: BLE001 - the call it records was already paid for
        print(f"[sis] WARNING: an LLM call was not recorded in {LLM_CALLS.name}: "
              f"{type(exc).__name__}", file=sys.stderr)


def _answer(response: LLMResponse) -> dict[str, Any]:
    return {"answer": response.text, "cost_usd": response.cost_usd,
            "stop_reason": response.stop_reason, "truncated": response.truncated,
            "usage": dataclasses.asdict(response.usage) if response.usage else None}


def _error(exc: BaseException) -> dict[str, Any]:
    return {"error": f"{type(exc).__name__}: {exc}", "cost_usd": getattr(exc, "cost_usd", None)}


def unchanged(before: list[str], now: list[str]) -> int:
    """How many leading messages of *now* the last row already covered. Pure."""
    count = 0
    for old, new in zip(before, now, strict=False):
        if old != new:
            break
        count += 1
    return count


class _Recorder:
    """The recording side of one client."""

    def __init__(self, client: LLMClient, role: str, *, record_prompt: bool = True) -> None:
        self._client = client
        self._role = role
        self._record_prompt = record_prompt
        self._complete = client.complete
        self._converse: Any = getattr(client, "converse", None)
        self._conversation = ""
        self._opening = ""
        self._sent: list[str] = []

    def _record(self, call: str, max_tokens: int, prompt: Mapping[str, Any],
                outcome: Mapping[str, Any]) -> None:
        _append({"ts": datetime.datetime.now(datetime.UTC).isoformat(), "role": self._role,
                 "model": self._client.model, "call": call, "max_tokens": max_tokens,
                 **prompt, **outcome})

    def complete(self, *, system: str, user: str, max_tokens: int) -> LLMResponse:
        prompt: dict[str, Any] = ({"system": system, "user": user}
                                  if self._record_prompt else {"prompt_omitted": True})
        try:
            response = self._complete(system=system, user=user, max_tokens=max_tokens)
        except BaseException as exc:
            self._record("complete", max_tokens, prompt, _error(exc))
            raise
        self._record("complete", max_tokens, prompt, _answer(response))
        return response

    def _turn_prompt(self, system: str, messages: list[dict[str, Any]],
                     tools: list[dict[str, Any]]) -> dict[str, Any]:
        """What this turn sends that the conversation's last row did not hold."""
        opening = json.dumps(_clean([system, tools]), default=str, allow_nan=False)
        now = [json.dumps(_clean(message), default=str, allow_nan=False) for message in messages]
        start = unchanged(self._sent, now) if opening == self._opening else 0
        self._opening, self._sent = opening, now
        prompt: dict[str, Any] = {}
        if start == 0:
            self._conversation = uuid.uuid4().hex[:12]
            prompt = {"system": system, "tools": tools}
        return {"conversation": self._conversation, **prompt, "messages_from": start,
                # Read back from the snapshot: the caller goes on adding to its own.
                "messages": [json.loads(message) for message in now[start:]]}

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> ToolTurn:
        if not self._record_prompt:
            prompt: dict[str, Any] = {"prompt_omitted": True}
        else:
            try:
                prompt = self._turn_prompt(system, messages, tools)
            except Exception as exc:  # noqa: BLE001 - recording never stops a call
                prompt = {"unrecorded_prompt": type(exc).__name__}
        prompt = {**prompt, "allow_tools": allow_tools}
        try:
            turn: ToolTurn = self._converse(
                system=system, messages=messages, tools=tools, max_tokens=max_tokens,
                allow_tools=allow_tools)
        except BaseException as exc:
            self._record("converse", max_tokens, prompt, _error(exc))
            raise
        self._record("converse", max_tokens, prompt, {
            **_answer(turn.response),
            "tool_calls": [{"name": call.name, "input": call.input} for call in turn.calls]})
        return turn


def recorded(client: LLMClient, role: str, *, record_prompt: bool = True) -> LLMClient:
    """*client*, appending each of its calls to :data:`LLM_CALLS` from now on.

    The same object, its two calling methods replaced: callers tell clients
    apart by class (``ToolLLMClient``), which a wrapper would hide. Pass
    ``record_prompt=False`` when the prompt carries third-party text that must
    not be stored (e.g. :mod:`sis.text_signals`).
    """
    recorder = _Recorder(client, role, record_prompt=record_prompt)
    setattr(client, "complete", recorder.complete)  # noqa: B010 - mypy refuses an assignment
    if callable(getattr(client, "converse", None)):
        setattr(client, "converse", recorder.converse)  # noqa: B010
    return client


__all__ = ["LLM_CALLS", "MASK", "recorded", "redact", "unchanged"]
