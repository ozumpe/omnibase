"""OMNI-346: every prompt and answer is kept, without credentials or side effects."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from sis import config, llm, llm_log, settings
from sis.paths import PROJECT_ROOT

USAGE = llm.TokenUsage(input_tokens=5, output_tokens=7)
TOOLS = [{"name": "run_python"}]


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    settings.reset_settings_cache()
    config.reset_config_cache()
    yield
    settings.reset_settings_cache()
    config.reset_config_cache()


class _Client:
    model = "fake-model"

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error

    def _reply(self, text: str) -> llm.LLMResponse:
        if self.error is not None:
            raise self.error
        return llm.LLMResponse(text=text, cost_usd=0.25, model=self.model, usage=USAGE,
                               stop_reason="end_turn")

    def complete(self, *, system: str, user: str, max_tokens: int) -> llm.LLMResponse:
        return self._reply(f"answer to {user}")

    def converse(self, *, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], max_tokens: int,
                 allow_tools: bool) -> llm.ToolTurn:
        call = llm.ToolCall(id="1", name="run_python", input={"code": "print(1)"})
        return llm.ToolTurn(response=self._reply("turn"), calls=(call,), content=())

    def count_input(self, *, system: str, messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]]) -> int:
        return 1

    def check(self) -> str:
        return self.model


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("role", llm.ROLES)
def test_every_role_s_client_is_recorded(role: str, llm_calls: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(llm._PROVIDERS, "anthropic", lambda model: _Client())
    client = llm.get_llm_client(role=role)
    assert client.complete(system="rules", user="q", max_tokens=9).text == "answer to q"
    [row] = _rows(llm_calls)
    assert (row["role"], row["model"], row["call"]) == (role, "fake-model", "complete")
    assert (row["system"], row["user"], row["answer"]) == ("rules", "q", "answer to q")
    assert row["cost_usd"] == 0.25 and row["usage"]["output_tokens"] == 7
    assert row["max_tokens"] == 9 and row["ts"]


def test_a_recorded_client_keeps_its_class() -> None:
    client = llm_log.recorded(_Client(), "proposer")
    assert isinstance(client, _Client) and isinstance(client, llm.ToolLLMClient)


def _say(client: Any, messages: list[dict[str, Any]], system: str = "s") -> None:
    client.converse(system=system, messages=messages, tools=TOOLS, max_tokens=9,
                    allow_tools=True)


def test_a_conversation_is_recorded_whole_but_not_repeated(llm_calls: Path) -> None:
    client = llm_log.recorded(_Client(), "proposer")
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": "go"}]}]
    _say(client, messages)
    messages += [{"role": "assistant", "content": []}, {"role": "user", "content": [{"text": "r"}]}]
    _say(client, messages)
    # The workbench adds to a message already sent when it discards a cut-off turn.
    messages[-1]["content"].append({"text": "shorter"})
    _say(client, messages)
    first, second, third = _rows(llm_calls)
    assert first["system"] == "s" and first["tools"] == TOOLS and "system" not in second
    assert [r["messages_from"] for r in (first, second, third)] == [0, 1, 2]
    assert first["messages"] == messages[:1] and second["messages"][1]["content"] == [{"text": "r"}]
    assert third["messages"] == [messages[-1]]
    assert first["tool_calls"] == [{"name": "run_python", "input": {"code": "print(1)"}}]
    assert first["conversation"] == second["conversation"] == third["conversation"]

    _say(client, [{"role": "user", "content": "another"}])
    assert _rows(llm_calls)[-1]["conversation"] != first["conversation"]


@pytest.mark.parametrize("call", ["complete", "converse"])
def test_a_failed_call_is_recorded_and_still_raises(call: str, llm_calls: Path) -> None:
    lost = llm.LLMCallFailed("lost", cost_usd=0.5, model="fake-model")
    client: Any = llm_log.recorded(_Client(lost), "reviewer")
    with pytest.raises(llm.LLMCallFailed) as raised:
        if call == "complete":
            client.complete(system="s", user="q", max_tokens=9)
        else:
            _say(client, [{"role": "user", "content": "q"}])
    assert raised.value is lost, "the caller charges the original exception"
    [row] = _rows(llm_calls)
    assert row["error"] == "LLMCallFailed: lost" and row["cost_usd"] == 0.5
    assert "q" in json.dumps(row) and "answer" not in row


def test_a_log_that_cannot_be_written_never_costs_the_answer(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(llm_log, "LLM_CALLS", tmp_path / "file" / "llm_calls.jsonl")
    client = llm_log.recorded(_Client(), "proposer")
    assert client.complete(system="s", user="q", max_tokens=9).text == "answer to q"
    assert "not recorded" in capsys.readouterr().err


def test_credentials_never_reach_the_file(llm_calls: Path, tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    held = {"env": "env-credential-1", "llm": "file-credential-2",
            "github": "file-credential-3", "quoted": 'file"credential\\4'}
    source = tmp_path / "secrets.json"
    source.write_text(json.dumps({
        "openai": {"api_key": held["llm"]},
        "github": {"token": held["github"], "owner": "o", "repo": "r"},
        "gemini": {"api_key": held["quoted"]}}))
    monkeypatch.setenv("SIS_SECRETS_FILE", str(source))
    monkeypatch.setenv("SOME_SERVICE_API_KEY", held["env"])
    config.reset_config_cache()
    client = llm_log.recorded(_Client(), "proposer")
    client.complete(system="s", user=" ".join(held.values()), max_tokens=9)
    [row] = _rows(llm_calls)
    assert row["user"] == " ".join([llm_log.MASK] * 4)
    assert row["answer"] == "answer to " + row["user"]


@pytest.mark.parametrize("key", [
    "sk-ant-api03-" + "a" * 30, "ghp_" + "b" * 36, "github_pat_" + "c" * 30,
    "AKIA" + "D" * 16, "AIza" + "e" * 35, "ATATT" + "f" * 30])
@pytest.mark.parametrize("before", ["", "\n", "key=", "\t"])
def test_a_key_this_process_does_not_know_is_stripped_by_its_shape(key: str, before: str) -> None:
    row = llm_log.redact(json.dumps({"user": f"{before}{key} end"}), ())
    assert json.loads(row)["user"] == f"{before}{llm_log.MASK} end"


def test_ordinary_text_is_left_alone() -> None:
    row = json.dumps({"user": "a risk-adjusted-return-of-the-whole-portfolio, 2.665"})
    assert llm_log.redact(row, {"", "a", "2.665"}) == row


def test_the_file_is_private_and_never_committed(llm_calls: Path) -> None:
    llm_log.recorded(_Client(), "proposer").complete(system="s", user="q", max_tokens=9)
    assert llm_calls.stat().st_mode & 0o077 == 0
    ignored = subprocess.run(["git", "check-ignore", "-q", "runtime/llm_calls.jsonl"],
                             cwd=PROJECT_ROOT, check=False)
    assert ignored.returncode == 0
