"""Tests for scripts/aws_secret.py — the OMNI-29 credentials upload (no AWS calls)."""

import http.client
import importlib.util
import json
import pathlib
import sys
from types import ModuleType
from typing import Any

import pytest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "aws_secret.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("aws_secret", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["aws_secret"] = module
    spec.loader.exec_module(module)
    return module


aws_secret = _load()
_REAL_KEY_CHECK = aws_secret.check_anthropic_key  # no_upload stubs it out

_TOKENS = ("ATATT-atlassian-secret-value", "ghp_github-secret-value", "sk-ant-anthropic-secret")


def _secrets(tmp_path: pathlib.Path, *, jira: str = "TES", repo: str = "testrun",
             extra: dict[str, Any] | None = None) -> pathlib.Path:
    data: dict[str, Any] = {
        "atlassian": {"base_url": "https://x.atlassian.net", "email": "a@b.c",
                      "api_token": _TOKENS[0], "jira_project": jira,
                      # Scratch spaces: the defaults point at the real SD space.
                      "spec_space": "TESDOCS", "charter_space": "TESDOCS"},
        "github": {"token": _TOKENS[1], "owner": "ozumpe", "repo": repo},
    }
    data.update(extra or {})
    path = tmp_path / "secrets.local.yml"
    path.write_text(json.dumps(data), encoding="utf-8")  # JSON is valid YAML
    return path


@pytest.fixture
def no_upload(monkeypatch):  # type: ignore[no-untyped-def]
    """Fail the test if anything tries to reach Secrets Manager."""
    calls: list[tuple[dict[str, Any], str, str]] = []

    def fake(payload: dict[str, Any], secret_id: str, region: str) -> str:
        calls.append((payload, secret_id, region))
        return "v-test"

    monkeypatch.setattr(aws_secret, "upload", fake)
    monkeypatch.setattr(aws_secret, "check_anthropic_key", lambda key: None)
    for variable in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(variable, raising=False)
    return calls


def test_payload_nests_the_anthropic_key_without_mutating_the_input() -> None:
    raw = {"github": {"token": "t"}, "anthropic": {"model_hint": "keep me"}}
    payload = aws_secret.build_payload(raw, {"anthropic": "sk-ant-x"})
    # Where the runbook's `jq -r .anthropic.api_key` reads it on the box.
    assert payload["anthropic"] == {"model_hint": "keep me", "api_key": "sk-ant-x"}
    assert payload["github"] == {"token": "t"}
    assert "api_key" not in raw["anthropic"]  # the local file's dict is untouched


def test_an_anthropic_key_already_in_the_file_is_found_nested_or_flat() -> None:
    assert aws_secret.existing_anthropic_key({"anthropic": {"api_key": "k1"}}) == "k1"
    assert aws_secret.existing_anthropic_key({"anthropic_api_key": "k2"}) == "k2"
    assert aws_secret.existing_anthropic_key({}) == ""


@pytest.mark.parametrize(("jira", "repo", "needle"), [
    ("OMNI", "testrun", "planning board"),
    ("omni", "testrun", "planning board"),       # case-insensitive
    ("TES", "omnibase", "engine itself"),
    ("TES", "OmniBase", "engine itself"),
])
def test_routing_at_the_real_board_or_engine_repo_is_refused(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, jira: str, repo: str, needle: str,
) -> None:
    # A run files real issues and PRs; they belong in the scratch tenant.
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    path = _secrets(tmp_path, jira=jira, repo=repo)
    assert aws_secret.main(["--upload", "--secrets-file", str(path)]) == 1
    assert needle in capsys.readouterr().out
    assert no_upload == []  # refused before any AWS call


@pytest.mark.parametrize("space", ["spec_space", "proposal_space", "charter_space"])
@pytest.mark.parametrize("key", ["SD", "sd"])  # case-insensitive
def test_routing_at_the_real_docs_space_is_refused(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, space: str, key: str,
) -> None:
    # L36 (OMNI-81): a run writes real Confluence pages; SD is the engine's own docs.
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    path = _secrets(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["atlassian"][space] = key
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert aws_secret.main(["--upload", "--secrets-file", str(path)]) == 1
    out = capsys.readouterr().out
    assert "real docs space" in out and space in out
    assert no_upload == []  # refused before any AWS call


def test_the_default_confluence_spaces_are_refused(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Leaving the spaces out means SD (sis.settings defaults), so it is refused too.
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    path = _secrets(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    del raw["atlassian"]["spec_space"], raw["atlassian"]["charter_space"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert aws_secret.main(["--upload", "--secrets-file", str(path)]) == 1
    assert "real docs space" in capsys.readouterr().out
    assert no_upload == []


def test_dry_run_is_the_default_and_prints_no_credential(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    assert aws_secret.main(["--secrets-file", str(_secrets(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert "TES" in out and "ozumpe/testrun" in out   # routing is shown…
    assert not any(token in out for token in _TOKENS)  # …credentials never are
    assert no_upload == []


def test_upload_requires_an_anthropic_key(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
) -> None:
    assert aws_secret.main(["--upload", "--secrets-file", str(_secrets(tmp_path))]) == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out
    assert no_upload == []


def test_upload_sends_the_file_plus_the_key_and_prints_no_credential(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    path = _secrets(tmp_path)
    assert aws_secret.main(["--upload", "--secrets-file", str(path),
                            "--secret-id", "sis/x", "--region", "eu-west-1"]) == 0
    [(payload, secret_id, region)] = no_upload
    assert (secret_id, region) == ("sis/x", "eu-west-1")
    assert payload["anthropic"]["api_key"] == _TOKENS[2]
    assert payload["atlassian"]["jira_project"] == "TES"
    assert not any(token in capsys.readouterr().out for token in _TOKENS)


def test_missing_secrets_file_is_reported(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
) -> None:
    assert aws_secret.main(["--secrets-file", str(tmp_path / "nope.yml")]) == 1
    assert "not found" in capsys.readouterr().out


def test_the_shell_key_wins_but_a_different_file_key_is_named() -> None:
    raw = {"anthropic": {"api_key": "sk-ant-from-the-file-AAAA"}}
    key, source, warnings = aws_secret.resolve_anthropic_key(
        raw, {"ANTHROPIC_API_KEY": "sk-ant-from-the-shell-BBBB\n"})
    assert key == "sk-ant-from-the-shell-BBBB"           # trimmed
    assert source == "$ANTHROPIC_API_KEY"
    [warning] = warnings
    assert "…BBBB" in warning and "…AAAA" in warning
    assert "from-the" not in warning                      # only the last four


def test_the_file_key_is_used_when_the_shell_has_none() -> None:
    raw = {"anthropic": {"api_key": "  sk-ant-from-the-file-AAAA  "}}
    key, source, warnings = aws_secret.resolve_anthropic_key(raw, {})
    assert key == "sk-ant-from-the-file-AAAA"
    assert "secrets file" in source and warnings == []


def test_a_key_anthropic_rejects_is_not_uploaded(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    monkeypatch.setattr(aws_secret, "check_anthropic_key",
                        lambda key: "Anthropic rejected it (401 invalid x-api-key)")
    assert aws_secret.main(["--upload", "--secrets-file", str(_secrets(tmp_path))]) == 1
    out = capsys.readouterr().out
    assert "401" in out and "…cret" in out
    assert not any(token in out for token in _TOKENS)
    assert no_upload == []


def test_skip_key_check_uploads_without_asking(
    tmp_path: pathlib.Path, no_upload: list[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])

    def boom(key: str) -> str:
        raise AssertionError("checked despite --skip-key-check")

    monkeypatch.setattr(aws_secret, "check_anthropic_key", boom)
    assert aws_secret.main(["--upload", "--skip-key-check",
                            "--secrets-file", str(_secrets(tmp_path))]) == 0
    assert len(no_upload) == 1


@pytest.mark.parametrize("key", ["not-a-key", "sk-ant-has a space"])
def test_a_malformed_key_is_refused_without_a_request(key: str) -> None:
    assert "does not look like" in str(aws_secret.check_anthropic_key(key))


@pytest.mark.parametrize("error", [
    http.client.RemoteDisconnected("Remote end closed connection without response"),
    ConnectionResetError(104, "Connection reset by peer"),
    http.client.IncompleteRead(b""),
])
def test_a_connection_dropped_mid_response_is_unreachable_not_a_traceback(
    error: Exception, tmp_path: pathlib.Path, no_upload: list[Any],
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def drop(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(aws_secret.urllib.request, "urlopen", drop)
    monkeypatch.setattr(aws_secret, "check_anthropic_key", _REAL_KEY_CHECK)
    reason = aws_secret.check_anthropic_key(_TOKENS[2])
    assert reason is not None and reason.startswith("Anthropic could not be reached")
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    assert aws_secret.main(["--upload", "--secrets-file", str(_secrets(tmp_path))]) == 1
    out = capsys.readouterr().out
    assert "could not be reached" in out
    assert not any(token in out for token in _TOKENS)
    assert no_upload == []


# --- other LLM providers (OMNI-293) -----------------------------------------------


def test_a_gemini_run_uploads_the_gemini_key_and_needs_no_anthropic_one(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value-GGGG")
    checked: list[str] = []
    monkeypatch.setattr(aws_secret, "check_key",
                        lambda provider, key: checked.append(provider))
    assert aws_secret.main(["--upload", "--provider", "gemini",
                            "--secrets-file", str(_secrets(tmp_path))]) == 0
    [(payload, _, _)] = no_upload
    # Where the box's `jq -r .gemini.api_key` reads it.
    assert payload["gemini"] == {"api_key": "gemini-secret-value-GGGG"}
    assert "anthropic" not in payload and checked == ["gemini"]
    out = capsys.readouterr().out
    assert "✓ gemini API key" in out and "✗ anthropic API key" in out
    assert "gemini-secret" not in out and "…GGGG" in out


def test_a_provider_the_run_uses_without_a_key_refuses_the_upload(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    assert aws_secret.main(["--upload", "--provider", "anthropic", "--provider", "openai",
                            "--secrets-file", str(_secrets(tmp_path))]) == 1
    assert "OPENAI_API_KEY is not set" in capsys.readouterr().out
    assert no_upload == []


def test_every_key_found_goes_up_from_the_file_or_the_shell(
    tmp_path: pathlib.Path, no_upload: list[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _TOKENS[2])
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-from-the-shell")
    monkeypatch.setattr(aws_secret, "check_key", lambda provider, key: None)
    path = _secrets(tmp_path, extra={"gemini": {"api_key": "gemini-from-the-file"}})
    assert aws_secret.main(["--upload", "--secrets-file", str(path)]) == 0
    [(payload, _, _)] = no_upload
    assert {p: payload[p]["api_key"] for p in ("anthropic", "gemini", "openai")} == {
        "anthropic": _TOKENS[2], "gemini": "gemini-from-the-file",
        "openai": "sk-openai-from-the-shell"}


def test_a_key_another_provider_rejects_is_not_uploaded(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value-GGGG")

    def reject(*args: Any, **kwargs: Any) -> Any:
        raise aws_secret.urllib.error.HTTPError("u", 400, "bad key", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(aws_secret.urllib.request, "urlopen", reject)
    assert aws_secret.main(["--upload", "--provider", "gemini",
                            "--secrets-file", str(_secrets(tmp_path))]) == 1
    out = capsys.readouterr().out
    assert "Gemini rejected it (HTTP 400)" in out and "gemini-secret" not in out
    assert no_upload == []


def test_a_rejected_unneeded_key_is_skipped_without_blocking_the_needed_provider(
    tmp_path: pathlib.Path, no_upload: list[Any], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-293 follow-up: an expired/stale key for a provider the run does not
    # use must not block uploading a valid --provider key; it is warned and omitted.
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value-GGGG")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-stale-XXXX")
    monkeypatch.setattr(
        aws_secret, "check_key",
        lambda provider, key: None if provider == "gemini" else "OpenAI rejected it (HTTP 401)")
    assert aws_secret.main(["--upload", "--provider", "gemini",
                            "--secrets-file", str(_secrets(tmp_path))]) == 0
    [(payload, _, _)] = no_upload
    assert payload["gemini"] == {"api_key": "gemini-secret-value-GGGG"}
    assert "openai" not in payload
    out = capsys.readouterr().out
    assert "Skipping unneeded openai key" in out
    assert "sk-openai-stale" not in out and "…XXXX" in out


def test_the_key_checks_send_each_providers_own_header(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class _Ok:
        def __enter__(self) -> _Ok:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def record(request: Any, timeout: float) -> _Ok:
        seen.append(request)
        return _Ok()

    monkeypatch.setattr(aws_secret.urllib.request, "urlopen", record)
    assert aws_secret.check_key("gemini", "g-key") is None
    assert aws_secret.check_key("openai", "o-key") is None
    gemini, openai = seen
    assert gemini.full_url.endswith("/models?pageSize=1")
    assert gemini.get_header("X-goog-api-key") == "g-key"
    assert openai.full_url.endswith("/models")
    assert openai.get_header("Authorization") == "Bearer o-key"
