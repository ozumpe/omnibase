"""Tests for scripts/aws_scheduled_run.py — a scheduled AWS run (OMNI-168, no AWS calls)."""

import dataclasses
import datetime
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "aws_scheduled_run.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("aws_scheduled_run", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["aws_scheduled_run"] = module
    spec.loader.exec_module(module)
    return module


sr = _load()

RUN = "20261029T150000Z"


def _cfg(**kw: Any) -> Any:
    return sr.RunConfig(contract=kw.pop("contract", "roman"), run_id=RUN, **kw)


# --- configuration: nothing unchecked reaches a shell line --------------------

@pytest.mark.parametrize("contract", ["roman; rm -rf ~", "Roman", "", "a b", "$(id)", "x" * 80])
def test_a_contract_that_is_not_a_name_is_refused(contract: str) -> None:
    with pytest.raises(ValueError):
        _cfg(contract=contract)


@pytest.mark.parametrize("kw", [{"max_cycles": 0}, {"max_cycles": 101}, {"budget_usd": 0.0},
                                {"budget_usd": 50.0}, {"breaker_threshold": 0},
                                {"secret_id": "a'b"}])
def test_limits_out_of_range_are_refused(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _cfg(**kw)


def test_a_run_id_is_a_utc_timestamp() -> None:
    assert sr.run_id_now(0) == "19700101T000000Z"
    with pytest.raises(ValueError):
        sr.RunConfig(contract="roman", run_id="today")


# --- the box-side script ------------------------------------------------------

def test_the_runner_follows_step_5_with_the_docker_sandbox_and_the_cap() -> None:
    script = sr.runner_script(_cfg(breaker_threshold=5, max_cycles=7, budget_usd=0.5))
    assert "SIS_SANDBOX=docker SIS_PROPOSER=claude" in script
    assert "SIS_BUDGET_USD=0.50" in script
    assert ("main.py --contract roman --brakes-breaker-threshold 5 --loop --loop-max-cycles 7"
            in script)
    assert "tee -i -a" in script
    # Phase B on the box (OMNI-242): only a sustained model error starts a
    # cycle, and the run ends at the first tick that starts nothing.
    assert "--loop-trigger model-error --loop-stop-when-idle true" in script
    # check_connections comes before the loop, and its failure ends the run.
    assert script.index("check_connections.py --deep") < script.index("main.py --contract")
    # Its lines reach the report, so a failed preflight says which check failed.
    assert "s/^/[check] /" in script
    assert sr.summary_lines("  noise\n[check]   ✗ Pager  no confirmed subscription\n") == [
        "[check]   ✗ Pager  no confirmed subscription"]
    assert "SIS_ALLOW_UNSANDBOXED_LLM" not in script and "canary" not in script


def test_the_run_is_marked_started_before_anything_appends_to_the_box() -> None:
    # OMNI-251: the capture appends scored weeks and log lines before the loop
    # starts. The mark comes first, the fetched series is re-marked before the
    # capture, and neither failing ends the run.
    script = sr.runner_script(_cfg())
    mark = script.index("python -m sis.artifact_sync mark >")
    assert mark < script.index(sr.start_marker(_cfg().run_id))
    series = script.index("python -m sis.artifact_sync mark episodic_scored.jsonl")
    assert script.index("  fetch_series\n") < series < script.index("  capture_trace\n")
    assert "run.json counts from the loop's start" in script


def test_the_runner_reads_the_key_on_the_box_and_never_prints_it() -> None:
    script = sr.runner_script(_cfg())
    assert "jq -r .anthropic.api_key" in script
    assert "echo $ANTHROPIC_API_KEY" not in script and 'echo "$ANTHROPIC_API_KEY' not in script
    # A secret the box cannot read says why (the CLI's error carries no value),
    # rather than looking like a secret with no key in it.
    assert "could not read the secret" in script and "unset secret" in script
    # Only the key's last four characters are shown, to compare with the console.
    assert "${ANTHROPIC_API_KEY: -4}" in script


# A box cloned from a tag has a private index but not its files (OMNI-177, L62).
_FAKE_AWS = """#!/bin/bash
case "$1 $2" in
  "secretsmanager get-secret-value")
    if [ -n "${FAKE_SECRET:-}" ]; then echo "$FAKE_SECRET"
    else echo '{"anthropic": {"api_key": "sk-test-abcd"}}'; fi ;;
  "s3 sync")
    echo "aws s3 sync $3 $4" >> "$HOME/calls"
    case "$4" in s3://*)
      # An upload: local -> bucket.
      if [ -n "${FAKE_PUT_DENIED:-}" ] && [[ $4 == *"$FAKE_PUT_DENIED"* ]]; then
        echo "upload failed: An error occurred (AccessDenied) when calling PutObject" >&2
        exit 1
      fi
      dst="$FAKE_BUCKET/${4#s3://*/}"
      if [[ " $* " == *" --delete "* ]]; then rm -rf "$dst"; fi
      mkdir -p "$dst"; cp -R "$3/." "$dst"; exit 0 ;;
    esac
    src="$FAKE_BUCKET/${3#s3://*/}"
    if [ -n "${FAKE_SYNC_DENIED:-}" ] && [[ $3 == *"$FAKE_SYNC_DENIED"* ]]; then
      echo "fatal error: An error occurred (AccessDenied) when calling ListObjectsV2" >&2
      exit 1
    fi
    # A prefix with nothing under it syncs nothing, and succeeds, as aws does.
    if [ ! -d "$src" ]; then mkdir -p "$4"; exit 0; fi
    # --exclude '*' --include <pattern>: only the files the patterns name, as aws does.
    include=$(printf '%s\\n' "$@" | sed -n '/^--include$/{n;p}')
    mkdir -p "$4"
    if [ -z "$include" ]; then cp -R "$src/." "$4"; exit 0; fi
    (cd "$src" && find . -type f | sed 's|^\\./||') | while read -r rel; do
      while read -r pattern; do
        # shellcheck disable=SC2053
        if [[ $rel == $pattern ]]; then
          mkdir -p "$4/$(dirname "$rel")" && cp "$src/$rel" "$4/$rel"
        fi
      done <<< "$include"
    done ;;
  "s3api "*)
    # The bucket's trace (OMNI-214): an ETag per content, --if-match honoured.
    op=$2; shift 2; key="" match="" none="" body="" out=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --bucket|--query|--output) shift 2 ;;
        --key) key=$2; shift 2 ;;
        --if-match) match=$2; shift 2 ;;
        --if-none-match) none=$2; shift 2 ;;
        --body) body=$2; shift 2 ;;
        *) out=$1; shift ;;
      esac
    done
    echo "aws s3api $op $key" >> "$HOME/calls"
    obj="$FAKE_BUCKET/$key"
    tag() { echo "\"$(md5sum < "$obj" | cut -c1-32)\""; }
    if [ -n "${FAKE_SERIES_DENIED:-}" ] && [ "$key" = series/episodic_scored.jsonl ]; then
      echo "An error occurred (403) when calling the HeadObject operation: Forbidden" >&2
      exit 254
    fi
    if [ -n "${FAKE_STOCKS_DENIED:-}" ] && [ "$key" = traces/eia_stocks.jsonl ]; then
      echo "An error occurred (403) when calling the HeadObject operation: Forbidden" >&2
      exit 254
    fi
    if [ "$op" = put-object ] && [ -n "$none" ]; then
      mkdir -p "$(dirname "$obj")"
      if [ -n "${FAKE_RACE_NEW:-}" ]; then echo "$FAKE_RACE_NEW" > "$obj"; fi
      if [ -f "$obj" ]; then
        echo "An error occurred (PreconditionFailed) when calling the put-object operation" >&2
        exit 254
      fi
      cp "$body" "$obj"; exit 0
    fi
    if [ ! -f "$obj" ]; then
      echo "An error occurred (404) when calling the HeadObject operation: Not Found" >&2
      exit 254
    fi
    if [ "$op" = put-object ] && [ -n "${FAKE_RACE:-}" ] \\
        && [ "$key" = "${FAKE_RACE_KEY:-traces/eia.jsonl}" ]; then echo "$FAKE_RACE" >> "$obj"; fi
    if [ -n "$match" ] && [ "$match" != "$(tag)" ]; then
      echo "An error occurred (PreconditionFailed) when calling the $op operation" >&2
      exit 254
    fi
    case "$op" in
      head-object) tag ;;
      get-object) cp "$obj" "$out" ;;
      put-object) cp "$body" "$obj" ;;
    esac ;;
  "s3 cp")
    echo "aws s3 cp $3 $4" >> "$HOME/calls"
    dst="$FAKE_BUCKET/${4#s3://*/}"; mkdir -p "$(dirname "$dst")"; cp "$3" "$dst" ;;
  "sns publish") echo "aws $*" >> "$HOME/calls" ;;
  *) echo "unexpected aws $*" >&2; exit 2 ;;
esac
"""
_FAKE_POETRY = """#!/bin/bash
echo "poetry $*" >> "$HOME/calls"
case "$*" in *main.py*)
  # A cycle that judged the staged column (OMNI-367) and passed.
  if [ -n "${FAKE_STAGED_PASS:-}" ] && [ -d runtime/contract_staging/ca_price_wholesale ]; then
    mkdir -p runtime/discovery/adoption_models
    echo "held" > runtime/discovery/adoption_models/d1.py
    echo passed >> runtime/discovery/adoptions.jsonl
  fi
  if [ -n "${FAKE_LOOP_SAYS:-}" ]; then echo "$FAKE_LOOP_SAYS"; fi
  echo "[sis] artifacts synced to s3://the-bucket/runs/20261127-1500/ (loop.log)"
  echo "llm ${SIS_LLM_PROVIDER:-} ${SIS_LLM_MODEL:-} ${SIS_REVIEWER_LLM_PROVIDER:-}\
 anthropic=${ANTHROPIC_API_KEY:-} gemini=${GEMINI_API_KEY:-}" >> "$HOME/calls" ;;
esac
trace=runtime/sensor_traces/eia.jsonl
case "$*" in
  *capture_sensor.py*)
    if [ -z "${FAKE_NOTHING_NEW:-}" ]; then
      echo '{"kind": "capture", "fetched_at": "2026-11-27T15:00:00+00:00"}' >> "$trace"
      echo '{"kind": "reading", "value": 4.321}' >> "$trace"
    fi
    echo "capture: 1 new value"
    if [ -z "${FAKE_NO_STOCKS:-}" ] && [ -z "${FAKE_STOCKS_FAILED:-}" ]; then
      echo '{"kind": "capture"}' >> runtime/sensor_traces/eia_stocks.jsonl
    fi
    if [ -z "${FAKE_NO_SUPPLY:-}" ] && [ -z "${FAKE_SUPPLY_FAILED:-}" ]; then
      echo '{"kind": "capture"}' >> runtime/sensor_traces/eia_supply.jsonl
    fi
    for _ in $(seq "${FAKE_SCORED:-0}"); do
      echo '{"target": "LA", "actual": 4.321}' >> runtime/episodic_scored.jsonl
    done
    if [ -n "${FAKE_SHRINK:-}" ]; then : > runtime/episodic_scored.jsonl; fi
    exit "${FAKE_CAPTURE_EXIT:-0}" ;;
  *"run python -c import sis.research"*)
    if [ -n "${FAKE_OLD_RELEASE:-}" ]; then exit 1; fi ;;
  *"python -m sis.research run"*)
    mkdir -p runtime/discovery; echo '{"week": "w"}' >> runtime/discovery/researched.jsonl
    exit "${FAKE_RESEARCH_EXIT:-0}" ;;
  *"python -m sis.adoption stage"*)
    if [ -n "${FAKE_ADOPTION_EXIT:-}" ]; then exit "$FAKE_ADOPTION_EXIT"; fi
    staged=runtime/contract_staging/ca_price_wholesale
    if [ -f "$staged/MANIFEST.json" ]; then echo "a column waits for a review"
    else mkdir -p "$staged"; echo "$RANDOM$RANDOM" > "$staged/MANIFEST.json"; fi ;;
  *"run python -c"*ScoredWeek*)
    if grep -q torn runtime/episodic_scored.jsonl; then
      echo "JSONDecodeError: Expecting value" >&2; exit 1
    fi
    grep -c . runtime/episodic_scored.jsonl || true ;;
  *"run python -c"*EIA_STOCK_RULES*)
    if [ -n "${FAKE_STOCKS_UNREADABLE:-}" ]; then echo "TraceRefused: line 2" >&2; exit 1; fi
    if [ -n "${FAKE_STOCKS_ISSUES:-}" ]; then echo "$FAKE_STOCKS_ISSUES"; fi ;;
  *"run python -c"*EIA_STOCKS_TRACE*)
    if [ -n "${FAKE_NO_STOCKS:-}" ]; then exit 1; fi ;;
  *"run python -c"*EIA_SUPPLY_RULES*) ;;
  *"run python -c"*EIA_SUPPLY_TRACE*)
    if [ -n "${FAKE_NO_SUPPLY:-}" ]; then exit 1; fi ;;
  *"run python -c"*)
    if [ -n "${FAKE_UNREADABLE:-}" ]; then echo "TraceRefused: line 3 is not JSON" >&2; exit 1; fi
    echo "$(wc -l < "$trace") readings and 0 stated absences read back" ;;
esac
"""


def _box(tmp_path: pathlib.Path, *, uploaded: dict[str, bytes] | None,
         indexed: dict[str, bytes] | None) -> pathlib.Path:
    """A home with a clone holding a private index, a bucket and fake aws/poetry."""
    home = tmp_path / "home"
    spec = home / "omnibase" / "specs" / "ca_price_wholesale"
    spec.mkdir(parents=True)
    if indexed is not None:
        episodes = [{"name": name, "fixture": f"private/{name}.fixture.json",
                     "expect": f"private/{name}.expect.json",
                     "fixture_sha256": hashlib.sha256(body).hexdigest(),
                     "expect_sha256": hashlib.sha256(body + b"!").hexdigest()}
                    for name, body in indexed.items()]
        (spec / "private.json").write_text(json.dumps({"schema": 1, "episodes": episodes}))
    store = tmp_path / "bucket" / "specs" / "ca_price_wholesale" / "private"
    if uploaded is not None:
        store.mkdir(parents=True)
        for name, body in uploaded.items():
            (store / f"{name}.fixture.json").write_bytes(body)
            (store / f"{name}.expect.json").write_bytes(body + b"!")
    # An earlier run's upload (OMNI-140), which the holdout budget reads (OMNI-207).
    earlier = tmp_path / "bucket" / "runs" / "20261113-1500"
    earlier.mkdir(parents=True)
    (earlier / "episodic.jsonl").write_text('{"cycle_id": "c1"}\n')
    (earlier / "episodic_scored.jsonl").write_text('{"target": "LA"}\n')
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in (("aws", _FAKE_AWS), ("poetry", _FAKE_POETRY)):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    (home / "calls").write_text("")
    return home


def _run_box(tmp_path: pathlib.Path, home: pathlib.Path, contract: str = "ca_price_wholesale",
             bucket: str | None = "the-bucket",
             extra: dict[str, str] | None = None, **cfg: Any) -> tuple[int, str, str]:
    script = tmp_path / "runner.sh"
    script.write_text(sr.runner_script(_cfg(contract=contract, **cfg)))
    env = {"HOME": str(home), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
           "FAKE_BUCKET": str(tmp_path / "bucket"), **(extra or {})}
    if bucket is not None:
        env["ARTIFACTS_BUCKET"] = bucket
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True,
                          check=False)
    log = home / "omnibase" / "runtime" / "loop.log"
    return done.returncode, log.read_text(), (home / "calls").read_text()


_EPISODES = {"2020-01-06": b'{"args": [1]}', "2020-01-13": b'{"args": [2]}'}


def test_a_private_fixture_is_fetched_and_checked_before_the_run(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=_EPISODES, indexed=_EPISODES)
    code, log, calls = _run_box(tmp_path, home)
    assert code == 0, log
    assert ("aws s3 sync s3://the-bucket/specs/ca_price_wholesale/private/ "
            "specs/ca_price_wholesale/private/") in calls
    assert "2 episode(s) fetched and checked against private.json" in log
    # The fetch comes before the key is read, the preflight and the loop.
    assert calls.index("aws s3 sync") < calls.index("check_connections.py")
    assert "main.py --contract ca_price_wholesale" in calls
    private = home / "omnibase" / "specs" / "ca_price_wholesale" / "private"
    assert (private / "2020-01-13.fixture.json").read_bytes() == _EPISODES["2020-01-13"]


def test_a_redrafted_fixtures_weeks_come_from_their_own_folder(tmp_path: pathlib.Path) -> None:
    # OMNI-215: the box that drafted them may write only under fixtures/.
    home = _box(tmp_path, uploaded=_EPISODES, indexed=_EPISODES)
    index = home / "omnibase" / "specs" / "ca_price_wholesale" / "private.json"
    digest = hashlib.sha256(index.read_bytes()).hexdigest()
    bucket = tmp_path / "bucket"
    new = bucket / "fixtures" / "ca_price_wholesale" / digest
    new.mkdir(parents=True)
    (bucket / "specs" / "ca_price_wholesale" / "private").rename(new / "private")
    code, log, _ = _run_box(tmp_path, home)
    assert code == 0, log
    assert "2 episode(s) fetched and checked against private.json" in log


@pytest.mark.parametrize("uploaded, bucket, says", [
    (None, "the-bucket", "No such file or directory"),
    ({"2020-01-06": _EPISODES["2020-01-06"]}, "the-bucket", "does not match private.json"),
    ({**_EPISODES, "2020-01-13": b'{"args": [3]}'}, "the-bucket", "does not match private.json"),
    (_EPISODES, None, "ARTIFACTS_BUCKET is not set"),
], ids=["not-uploaded", "one-missing", "one-changed", "no-bucket"])
def test_private_fixtures_that_cannot_be_fetched_or_differ_end_the_run_before_any_spend(
        tmp_path: pathlib.Path, uploaded: dict[str, bytes] | None, bucket: str | None,
        says: str) -> None:
    home = _box(tmp_path, uploaded=uploaded, indexed=_EPISODES)
    code, log, calls = _run_box(tmp_path, home, bucket=bucket)
    assert code == 1
    assert says in log and "nothing was spent" in log
    assert f"[scheduled] {RUN} exit 1" in log
    # No preflight, no loop: only the run-start mark (OMNI-251) ran.
    assert "check_connections" not in calls and "main.py" not in calls
    # What reaches the log names files, never their contents.
    assert '"args"' not in log


def test_private_fixtures_the_box_may_not_read_end_the_run_before_any_spend(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=_EPISODES, indexed=_EPISODES)
    code, log, calls = _run_box(tmp_path, home, extra={"FAKE_SYNC_DENIED": "/specs/"})
    assert code == 1
    assert "could not fetch specs/ca_price_wholesale/private/" in log
    assert "nothing was spent" in log and "main.py" not in calls


def test_a_contract_without_a_private_index_fetches_nothing(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman")
    assert code == 0, log
    assert "specs/" not in calls and "private" not in log
    assert "main.py --contract roman" in calls


def test_earlier_runs_logs_are_fetched_for_the_holdout_budget(tmp_path: pathlib.Path) -> None:
    # OMNI-207: a new box counts the judgements earlier runs made.
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman")
    assert code == 0, log
    assert "aws s3 sync s3://the-bucket/runs/ runtime/history/" in calls
    assert calls.index("runtime/history/") < calls.index("check_connections.py")
    fetched = home / "omnibase" / "runtime" / "history" / "20261113-1500" / "episodic.jsonl"
    assert fetched.is_file()
    assert "1 earlier run log(s) fetched for the holdout budget" in log


def test_earlier_runs_logs_that_cannot_be_fetched_end_the_run_before_any_spend(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={"FAKE_SYNC_DENIED": "/runs/"})
    assert code == 1
    assert "could not fetch earlier runs' episodic logs" in log and "nothing was spent" in log
    assert "check_connections" not in calls and "main.py" not in calls


def test_without_a_bucket_no_earlier_logs_are_fetched(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman", bucket=None)
    assert code == 0, log
    assert "s3 sync" not in calls


# The bucket's trace before this week's capture: a licensed value the log must never show.
_TRACE = b'{"kind": "capture", "fetched_at": "2026-11-20T15:00:00+00:00"}\n' \
         b'{"kind": "reading", "value": 9.876}\n'
_TOPIC = {"SIS_NOTIFY_SNS_TOPIC_ARN": "arn:aws:sns:us-east-1:1:alerts"}


def _seed(tmp_path: pathlib.Path) -> pathlib.Path:
    trace = tmp_path / "bucket" / "traces" / "eia.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(_TRACE)
    return trace


def test_the_weekly_capture_appends_to_the_buckets_trace(tmp_path: pathlib.Path) -> None:
    # OMNI-214: the bucket's trace is canonical; the run captures the week into it.
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra=_TOPIC)
    assert code == 0, log
    assert trace.read_bytes().startswith(_TRACE) and trace.read_bytes().count(b"\n") == 4
    assert (home / "omnibase" / sr.TRACE_PATH).read_bytes() == trace.read_bytes()
    assert "[capture] capture: 1 new value" in log
    assert "4 readings and 0 stated absences read back" in log
    assert "2 -> 4 trace lines, written back to the bucket" in log
    # Fetched with its ETag, written back only if unchanged, before the preflight.
    assert calls.index("s3api get-object traces/eia.jsonl") < calls.index("capture_sensor.py")
    assert calls.index("s3api put-object traces/eia.jsonl") < calls.index("check_connections.py")
    assert "sns publish" not in calls
    # The licensed series stays in the bucket: the log carries counts only.
    assert "9.876" not in log and "4.321" not in log


@pytest.mark.parametrize("extra, says", [
    ({"FAKE_UNREADABLE": "1"}, "the trace does not read back after the capture: TraceRefused"),
    ({"FAKE_NOTHING_NEW": "1"}, "capture_sensor.py (exit 0) appended nothing"),
    ({"FAKE_RACE": "another writer"}, "could not write the trace back"),
], ids=["unreadable", "nothing-appended", "changed-meanwhile"])
def test_a_failed_capture_pages_and_leaves_the_buckets_trace_alone(
        tmp_path: pathlib.Path, extra: dict[str, str], says: str) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra={**_TOPIC, **extra})
    assert says in log and "the bucket's trace is unchanged" in log
    raced = extra.get("FAKE_RACE")
    assert trace.read_bytes() == _TRACE + (f"{raced}\n".encode() if raced else b"")
    assert "aws sns publish --topic-arn arn:aws:sns:us-east-1:1:alerts" in calls
    assert f"Run {RUN}: " in calls
    # The loop's run goes on: its contract judges on its own fixtures.
    assert code == 0, log
    assert "main.py --contract roman" in calls


def test_a_capture_that_exits_1_is_kept_and_still_pages(tmp_path: pathlib.Path) -> None:
    # capture_sensor.py keeps what it accepted when it refuses a value.
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_CAPTURE_EXIT": "1"})
    assert code == 0, log
    assert trace.read_bytes().count(b"\n") == 4
    assert "capture_sensor.py exited 1 (what it accepted was kept and written back)" in log
    assert "sns publish" in calls


def test_an_unseeded_bucket_says_how_to_seed_it(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman")
    assert code == 0, log
    assert "no trace at s3://the-bucket/traces/eia.jsonl yet: seed it once" in log
    assert "capture_sensor.py" not in calls and "put-object" not in calls
    # Without a topic the failure is logged, and nothing tries to page.
    assert "sns publish" not in calls


def test_without_a_bucket_nothing_is_captured(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", bucket=None)
    assert code == 0, log
    assert "s3api" not in calls and "capture_sensor.py" not in calls


# --- the stocks trace outlives the box (OMNI-328) -------------------------------

_STOCKS_KEY = "traces/eia_stocks.jsonl"


def test_the_first_run_seeds_the_stocks_trace_and_the_next_appends(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra=_TOPIC)
    kept = tmp_path / "bucket" / _STOCKS_KEY
    assert code == 0 and kept.read_bytes().count(b"\n") == 1, log
    assert "stocks trace: 0 -> 1 lines, written back to the bucket" in log
    (home / "omnibase" / sr.STOCKS.path).unlink()              # the next box starts empty
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra=_TOPIC)
    assert code == 0 and kept.read_bytes().count(b"\n") == 2, log
    assert "sns publish" not in calls


def test_a_release_without_the_stocks_leaves_them_alone(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_NO_STOCKS": "1"})
    assert code == 0, log
    assert trace.read_bytes().count(b"\n") == 4
    assert f"put-object {_STOCKS_KEY}" not in calls and "sns publish" not in calls


@pytest.mark.parametrize("extra", [
    {"FAKE_STOCKS_UNREADABLE": "1"},
    {"FAKE_STOCKS_FAILED": "1"},
    {"FAKE_RACE": "another writer", "FAKE_RACE_KEY": _STOCKS_KEY},
    {"FAKE_STOCKS_DENIED": "1"},
], ids=["unreadable", "capture-failed", "changed-meanwhile", "denied"])
def test_stocks_that_cannot_be_kept_page_and_touch_nothing_else(
        tmp_path: pathlib.Path, extra: dict[str, str]) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    kept = tmp_path / "bucket" / _STOCKS_KEY
    kept.write_bytes(b'{"kind": "capture"}\n')
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra={**_TOPIC, **extra})
    assert code == 0, log
    raced = extra.get("FAKE_RACE")
    assert kept.read_bytes() == b'{"kind": "capture"}\n' + (f"{raced}\n".encode() if raced else b"")
    assert "[scheduled] stocks trace: " in log and "the bucket's copy is unchanged" in log
    assert calls.count("sns publish") == 1
    # The trace the models read is kept, and the loop's run goes on.
    assert trace.read_bytes().count(b"\n") == 4 and "main.py --contract roman" in calls


def test_stocks_with_capture_issues_write_back_and_page(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    kept = tmp_path / "bucket" / _STOCKS_KEY
    kept.write_bytes(b'{"kind": "capture"}\n')
    code, log, calls = _run_box(
        tmp_path, home, contract="roman",
        extra={**_TOPIC, "FAKE_STOCKS_ISSUES": "2 refused, 1 missing"})
    assert code == 0, log
    assert kept.read_bytes().count(b"\n") == 2
    assert "capture reported 2 refused, 1 missing" in log
    assert calls.count("sns publish") == 1


# --- so does the monthly supply trace (OMNI-329) ---------------------------------


def test_the_supply_trace_is_kept_beside_the_stocks(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    for lines in (1, 2):
        code, log, calls = _run_box(tmp_path, home, contract="roman", extra=_TOPIC)
        assert code == 0, log
        for side in sr.SIDE_TRACES:
            kept = tmp_path / "bucket" / side.key
            assert kept.read_bytes().count(b"\n") == lines, log
            (home / "omnibase" / side.path).unlink()
            assert f"{side.name} trace: {lines - 1} -> {lines} lines" in log
    assert "sns publish" not in calls


@pytest.mark.parametrize("extra, pages", [({"FAKE_NO_SUPPLY": "1"}, 0),
                                          ({"FAKE_SUPPLY_FAILED": "1"}, 1)],
                         ids=["older-release", "capture-failed"])
def test_a_supply_trace_that_is_not_captured_leaves_the_stocks_kept(
        tmp_path: pathlib.Path, extra: dict[str, str], pages: int) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra={**_TOPIC, **extra})
    assert code == 0, log
    assert (tmp_path / "bucket" / sr.STOCKS.key).exists()
    assert not (tmp_path / "bucket" / sr.SUPPLY.key).exists()
    assert calls.count("sns publish") == pages
    assert trace.read_bytes().count(b"\n") == 4 and "main.py --contract roman" in calls


def test_a_side_traces_read_back_reports_what_its_capture_refused(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    # The inline script itself, on a real trace: the fake box only answers for it.
    import sis.adapters_real as eia
    from sis.sensor_trace import Fetched, append, capture_lines

    trace = tmp_path / "eia_supply.jsonl"
    fetched = [Fetched("PET.MTTUPUS1.M", "Thousand Barrels",
                       [(eia.eia_month("202609"), 618_346), (eia.eia_month("202608"), 5.0e9)])]
    append(trace, lambda prior: capture_lines(
        prior, fetched, eia.EIA_SUPPLY_RULES, capture="eia-20261227T000000Z-ab",
        fetched_at=datetime.datetime(2026, 12, 27, tzinfo=datetime.UTC),
        published=lambda name, period: eia.eia_published(name, period, eia.EIA_SUPPLY_SERIES),
        provenance={}))
    monkeypatch.setattr(eia, "EIA_SUPPLY_TRACE", trace)
    exec(compile(sr.SUPPLY.read_back, "read_back", "exec"), {})  # noqa: S102 - our own text
    said = capsys.readouterr().out.strip()
    assert said == f"1 refused, {len(eia.EIA_SUPPLY_SERIES) - 1} missing"


# --- the scored error series outlives the box (OMNI-232) -----------------------

# The bucket's series before this week: rows hold licensed actuals the log must never show.
_SERIES = b'{"target": "LA", "week": "2026-11-09", "actual": 5.555}\n' \
          b'{"target": "LA", "week": "2026-11-16", "actual": 6.666}\n'
_SERIES_KEY_CALL = "s3api get-object series/episodic_scored.jsonl"


def _seed_series(tmp_path: pathlib.Path, body: bytes = _SERIES) -> pathlib.Path:
    series = tmp_path / "bucket" / "series" / "episodic_scored.jsonl"
    series.parent.mkdir(parents=True)
    series.write_bytes(body)
    return series


def test_the_scored_series_is_fetched_before_the_capture_and_kept_after(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    series = _seed_series(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SCORED": "1"})
    assert code == 0, log
    # The capture scores on top of the history, and the history grows by its rows.
    assert series.read_bytes().startswith(_SERIES) and series.read_bytes().count(b"\n") == 3
    assert (home / "omnibase" / sr.SERIES_PATH).read_bytes() == series.read_bytes()
    assert "scored series: 2 row(s) fetched from the bucket" in log
    assert "scored series: 2 -> 3 row(s), written back to the bucket" in log
    assert calls.index(_SERIES_KEY_CALL) < calls.index("capture_sensor.py")
    assert calls.index("capture_sensor.py") < calls.index(
        "s3api put-object series/episodic_scored.jsonl")
    assert calls.index("s3api put-object series/episodic_scored.jsonl") < calls.index(
        "check_connections.py")
    assert "sns publish" not in calls
    # Licensed actuals stay in the bucket and on the box: counts only in the log.
    assert "5.555" not in log and "6.666" not in log and "4.321" not in log


def test_the_first_run_seeds_the_series_without_overwriting_one(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SCORED": "2"})
    assert code == 0, log
    series = tmp_path / "bucket" / "series" / "episodic_scored.jsonl"
    assert series.read_bytes().count(b"\n") == 2
    assert "none at s3://the-bucket/series/episodic_scored.jsonl yet; this run's scoring seeds it" \
        in log
    assert "scored series: 0 -> 2 row(s), written back to the bucket" in log
    assert "sns publish" not in calls


def test_nothing_new_scored_writes_nothing_and_pages_no_one(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    series = _seed_series(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", extra=_TOPIC)
    assert code == 0, log
    assert series.read_bytes() == _SERIES
    assert "scored series: no new row(s), 2 kept" in log
    assert "put-object series/" not in calls and "sns publish" not in calls


@pytest.mark.parametrize("extra, body, says", [
    ({"FAKE_RACE": "another writer", "FAKE_RACE_KEY": "series/episodic_scored.jsonl"}, _SERIES,
     "could not write the series back"),
    ({"FAKE_SHRINK": "1"}, _SERIES, "the series shrank from 2 to 0 row(s)"),
    ({}, _SERIES + b'{"torn\n', "the bucket's series does not read back: JSONDecodeError"),
    ({"FAKE_SERIES_DENIED": "1"}, _SERIES,
     "could not read the bucket's series: An error occurred (403)"),
], ids=["changed-meanwhile", "shrank", "torn", "unreadable-key"])
def test_a_series_that_cannot_be_kept_pages_and_leaves_the_bucket_alone(
        tmp_path: pathlib.Path, extra: dict[str, str], body: bytes, says: str) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    series = _seed_series(tmp_path, body)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SCORED": "1", **extra})
    assert says in log and "the bucket's series is unchanged" in log
    raced = extra.get("FAKE_RACE")
    assert series.read_bytes() == body + (f"{raced}\n".encode() if raced else b"")
    assert "sis: the scored error series was not kept" in calls or "sns publish" in calls
    # Neither this box's rows alone nor a damaged file ever replaces the history.
    assert calls.count("put-object series/") <= (1 if raced else 0)
    # The loop's run goes on.
    assert code == 0, log
    assert "main.py --contract roman" in calls


def test_a_series_that_cannot_be_fetched_says_the_trigger_sees_only_this_box(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    _seed_series(tmp_path)
    code, log, _ = _run_box(tmp_path, home, contract="roman",
                            extra={"FAKE_SERIES_DENIED": "1", "FAKE_SCORED": "1"})
    assert code == 0, log
    assert "the model-error trigger sees only this box's scored weeks" in log


def test_a_series_created_meanwhile_is_not_overwritten(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SCORED": "1",
                                       "FAKE_RACE_NEW": "another box's series"})
    assert code == 0, log
    series = tmp_path / "bucket" / "series" / "episodic_scored.jsonl"
    assert series.read_text() == "another box's series\n"
    assert "could not write the series back" in log and "sns publish" in calls


def test_the_scored_series_never_reaches_the_holdout_history(tmp_path: pathlib.Path) -> None:
    # holdout.history_events reads every episodic*.jsonl under runtime/history/
    # as cycle records: an earlier run's scored rows must not land there.
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    _seed_series(tmp_path)
    code, log, _ = _run_box(tmp_path, home, contract="roman", extra={"FAKE_SCORED": "1"})
    assert code == 0, log
    history = home / "omnibase" / "runtime" / "history"
    assert sorted(p.name for p in history.rglob("*.jsonl")) == ["episodic.jsonl"]
    assert not sr.SERIES_PATH.startswith("runtime/history/")


def test_without_a_bucket_the_series_is_left_alone(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed_series(tmp_path)
    code, log, calls = _run_box(tmp_path, home, contract="roman", bucket=None)
    assert code == 0, log
    assert "series/" not in calls and "scored series" not in log


def test_the_series_read_back_refuses_a_row_that_is_not_a_scored_week(
        tmp_path: pathlib.Path) -> None:
    # The real one-liner, run against the real ScoredWeek: counts rows, refuses damage.
    from dataclasses import asdict

    from sis.episodic import ScoredWeek
    row = ScoredWeek(target="LA", predictor="abc", capture="c", week="2026-11-16",
                     at="2026-11-17", next_week="2026-11-23", predicted=4.0, actual=4.1,
                     actual_known_at="2026-11-24", error=-0.1, climatology=4.2,
                     climatology_error=0.1, skill=0.5)
    path = tmp_path / sr.SERIES_PATH
    path.parent.mkdir(parents=True)
    repo = pathlib.Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo)}

    def read_back() -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-c", sr._SERIES_READ_BACK], cwd=tmp_path,
                              env=env, capture_output=True, text=True, check=False)

    path.write_text(json.dumps({**asdict(row), "later_field": 1}) + "\n\n"
                    + json.dumps(asdict(row)) + "\n")
    done = read_back()
    assert (done.returncode, done.stdout.strip()) == (0, "2"), done.stderr
    assert "4.1" not in done.stdout
    for damaged in ('{"torn', json.dumps({"target": "LA"})):
        path.write_text(json.dumps(asdict(row)) + "\n" + damaged + "\n")
        assert read_back().returncode != 0


def test_the_fixture_fetch_refuses_a_name_that_is_not_a_contract() -> None:
    with pytest.raises(ValueError):
        sr.private_fixture_lines("x; rm -rf ~", "[scheduled] end")


def test_the_start_refuses_a_second_loop_and_writes_a_valid_script(tmp_path: pathlib.Path) -> None:
    lines = sr.start_commands(_cfg())
    joined = "\n".join(lines)
    assert "SIS_REFUSED: a loop is already running" in joined
    assert "tmux has-session" in joined and "tmux new-session -d -s sis" in joined
    path = tmp_path / "start.sh"
    path.write_text(joined + "\n")
    assert subprocess.run(["bash", "-n", str(path)], check=False).returncode == 0


def test_the_tail_shows_only_this_runs_part_of_the_log(tmp_path: pathlib.Path) -> None:
    log = tmp_path / "loop.log"
    log.write_text("[scheduled] 20261022T150000Z start\n[loop] stopped after 3 cycle(s): old\n"
                   f"[scheduled] {RUN} start 2026-10-29T15:00:00Z v0.3.7\n[cycle] new\n")
    cmd = sr.tail_commands(RUN)[1].replace(sr.LOG_PATH, str(log))
    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True).stdout
    assert out.startswith(f"[scheduled] {RUN} start") and "[cycle] new" in out
    assert "old" not in out


def _tail(tmp_path: pathlib.Path, text: str, env: dict[str, str] | None = None) -> str:
    log = tmp_path / "loop.log"
    log.write_text(text)
    cmd = sr.tail_commands(RUN)[1].replace(sr.LOG_PATH, str(log))
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                          check=True, env=env).stdout


def test_a_long_run_is_still_read_once_its_log_passes_the_tail(tmp_path: pathlib.Path) -> None:
    # M35 (OMNI-171): the tail alone dropped the start marker past 20 KB, so a
    # run that had exited read as STARTING and the driver waited out its
    # limit and grace (~75 minutes) before abandoning it.
    cycles = [f"[cycle] {i} rolled_back: benchmark " + "x" * 200 for i in range(400)]
    text = "\n".join(["[scheduled] 20261022T150000Z start", "[loop] crashed: old",
                      f"[scheduled] {RUN} start 2026-10-29T15:00:00Z v0.4.0",
                      "[sis] artifacts synced to s3://b/runs/1", *cycles,
                      "[loop] stopped after 400 cycle(s): converged",
                      "[sis] artifacts synced to s3://b/runs/2",
                      f"[scheduled] {RUN} exit 0"]) + "\n"
    assert len(text) > 4 * sr._TAIL_BYTES
    out = _tail(tmp_path, text)
    assert len(out) < 24_000              # what SSM keeps of a command's output
    state = sr.read_log(out, RUN)
    assert (state.phase, state.exit_code, state.synced, state.crashed) == (
        sr.Phase.EXITED, 0, True, False)
    assert "s3://b/runs/2" in out and "s3://b/runs/1" not in out   # the last of each kind
    lines = sr.summary_lines(sr.log_tail(out))
    assert lines[-1] == f"[scheduled] {RUN} exit 0" and lines.count(lines[-1]) == 1


def test_a_long_status_line_is_cut_and_the_output_stays_under_ssms_limit(
        tmp_path: pathlib.Path) -> None:
    text = "\n".join([f"[scheduled] {RUN} start", "[loop] crashed: " + "y" * 50_000,
                      *(["z" * 999] * 60)]) + "\n"
    out = _tail(tmp_path, text)
    assert len(out) < 24_000
    assert sr.read_log(out, RUN).crashed


def test_the_output_stays_under_ssms_limit_even_if_a_tool_returns_too_much(
        tmp_path: pathlib.Path) -> None:
    # OMNI-188: CI once saw 24393 characters for the input above, where 20357
    # is expected; the re-run on the same commit passed, and the cause was not
    # found. So each part is capped by construction, not by trusting one tool:
    # here `tail` ignores its byte count and `awk` its substr, and the output
    # must still fit what SSM keeps, its status lines first and whole.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_awk = shutil.which("awk")
    assert real_awk
    (bin_dir / "tail").write_text("#!/bin/sh\nfor f; do :; done\n"
                                  'case "$f" in -*|[0-9]*) cat ;; *) cat "$f" ;; esac\n')
    (bin_dir / "awk").write_text(
        "#!/bin/sh\n"
        'for a; do shift; set -- "$@" '
        '"$(printf %s "$a" | sed "s/substr(\\([^,]*\\),[^)]*)/\\1/g")"; done\n'
        f'exec {real_awk} "$@"\n')
    for tool in ("tail", "awk"):
        (bin_dir / tool).chmod(0o755)
    text = "\n".join([f"[scheduled] {RUN} start " + "s" * 3_000,
                      "[loop] crashed: " + "y" * 50_000,
                      "[sis] artifacts synced to s3://b/" + "a" * 9_000,
                      *(["z" * 999] * 60)]) + "\n"
    out = _tail(tmp_path, text, env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"})
    assert len(out) < 24_000
    assert 6 * (sr._STATUS_CHARS + 1) + len(sr.TAIL_SEPARATOR) + 1 + sr._TAIL_BYTES < 24_000
    assert sum(len(line) + 1 for line in out.split(sr.TAIL_SEPARATOR)[0].splitlines()) <= (
        6 * (sr._STATUS_CHARS + 1))
    assert len(sr.log_tail(out)) == sr._TAIL_BYTES
    state = sr.read_log(out, RUN)
    assert state.crashed and state.synced
    assert out.splitlines()[0].startswith(f"[scheduled] {RUN} start")
    assert sr.log_tail(out).endswith("z" * 999 + "\n")   # the newest bytes are kept


# --- reading the log and deciding --------------------------------------------

def _log(*lines: str) -> str:
    return "\n".join([f"[scheduled] {RUN} start", *lines]) + "\n"


def test_read_log_phases() -> None:
    assert sr.read_log("", RUN).phase is sr.Phase.STARTING
    assert sr.read_log(_log("[sis] contract: roman"), RUN).phase is sr.Phase.RUNNING
    assert sr.read_log(_log("[sis] HOLDING: PR 23 is open"), RUN).phase is sr.Phase.HOLDING
    stopped = sr.read_log(_log("[loop] stopped after 3 cycle(s): x"), RUN)
    assert stopped.phase is sr.Phase.STOPPED
    done = sr.read_log(_log("[loop] crashed: KeyError: x", "[sis] artifacts synced to s3://b/r",
                            f"[scheduled] {RUN} exit 1"), RUN)
    assert (done.phase, done.exit_code, done.synced, done.crashed) == (sr.Phase.EXITED, 1,
                                                                       True, True)


def test_a_hold_is_interrupted_at_once_and_a_run_at_its_limit() -> None:
    holding = sr.LogState(sr.Phase.HOLDING)
    running = sr.LogState(sr.Phase.RUNNING)
    kw: dict[str, Any] = {"limit_s": 3600, "interrupted_at": None, "grace_s": 900}
    assert sr.next_action(holding, elapsed_s=60, **kw) is sr.Action.INTERRUPT
    assert sr.next_action(running, elapsed_s=60, **kw) is sr.Action.WAIT
    assert sr.next_action(running, elapsed_s=3600, **kw) is sr.Action.INTERRUPT
    kw["interrupted_at"] = 100.0
    assert sr.next_action(holding, elapsed_s=200, **kw) is sr.Action.WAIT  # never twice
    assert sr.next_action(holding, elapsed_s=1001, **kw) is sr.Action.ABANDON
    assert sr.next_action(sr.LogState(sr.Phase.EXITED, 0), elapsed_s=5, **kw) is sr.Action.DONE


def test_summary_keeps_the_lines_worth_reporting() -> None:
    text = _log("noise", "[cycle] rolled_back: acceptance", "[loop] stopped after 1 cycle(s)")
    assert sr.summary_lines(text) == [f"[scheduled] {RUN} start",
                                      "[cycle] rolled_back: acceptance",
                                      "[loop] stopped after 1 cycle(s)"]


# --- one run, against fakes ---------------------------------------------------

class _Waiter:
    def __init__(self, ec2: _FakeEC2, state: str) -> None:
        self.ec2, self.target = ec2, state

    def wait(self, **_: Any) -> None:
        self.ec2.state = self.target


class _FakeEC2:
    def __init__(self, state: str) -> None:
        self.state, self.calls = state, []

    def describe_instances(self, **_: Any) -> dict[str, Any]:
        return {"Reservations": [{"Instances": [{"InstanceId": "i-1",
                                                 "State": {"Name": self.state}}]}]}

    def start_instances(self, **_: Any) -> None:
        self.calls.append("start")
        self.state = "pending"

    def stop_instances(self, **_: Any) -> None:
        self.calls.append("stop")
        self.state = "stopping"

    def get_waiter(self, name: str) -> _Waiter:
        return _Waiter(self, {"instance_running": "running", "instance_stopped": "stopped"}[name])


class _FakeSSM:
    class exceptions:  # noqa: N801 - boto3's shape
        class InvocationDoesNotExist(Exception):
            pass

    def __init__(self, logs: list[str], start_out: str = f"SIS_STARTED {RUN}") -> None:
        self.logs, self.start_out, self.sent, self._out = logs, start_out, [], ""

    def describe_instance_information(self, **_: Any) -> dict[str, Any]:
        return {"InstanceInformationList": [{"PingStatus": "Online"}]}

    def send_command(self, **kw: Any) -> dict[str, Any]:
        assert kw["DocumentName"] == "sis-first-run-box-step"
        [step] = kw["Parameters"]["Step"]
        self.sent.append(step)
        if step == "start":
            self._out = self.start_out
        elif step == "tail":
            self._out = self.logs.pop(0) if len(self.logs) > 1 else self.logs[0]
        else:
            self._out = ""
        return {"Command": {"CommandId": str(len(self.sent))}}

    def get_command_invocation(self, **_: Any) -> dict[str, Any]:
        return {"Status": "Success", "StandardOutputContent": self._out}


def _run(ec2: _FakeEC2, ssm: _FakeSSM, **kw: Any) -> Any:
    box = sr.Box(ec2, ssm, sleep=lambda s: None)
    ticks = iter(range(0, 10**6, 60))
    return sr.run_once(box, _cfg(), clock=lambda: float(next(ticks)), say=lambda m: None, **kw)


def test_a_run_that_holds_is_stopped_and_the_box_is_stopped() -> None:
    ec2 = _FakeEC2("stopped")
    ssm = _FakeSSM([_log("[sis] HOLDING: PR 23 is open"),
                    _log("[sis] HOLDING: PR 23 is open", "[loop] stopped after 0 cycle(s): x",
                         "[sis] artifacts synced to s3://b/r", f"[scheduled] {RUN} exit 0")])
    out = _run(ec2, ssm)
    assert out.interrupted and out.instance_stopped and out.error is None
    assert out.state.phase is sr.Phase.EXITED and out.state.synced
    assert ec2.calls == ["start", "stop"]
    assert "interrupt" in ssm.sent


def test_a_box_that_is_already_running_is_never_touched() -> None:
    ec2 = _FakeEC2("running")
    with pytest.raises(sr.Refused):
        _run(ec2, _FakeSSM([""]))
    assert ec2.calls == []


def test_a_loop_that_refuses_to_start_still_stops_the_box() -> None:
    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FakeSSM([""], start_out="SIS_REFUSED: a loop is already running"))
    assert not out.started and out.error and "did not start" in out.error
    assert ec2.calls == ["start", "stop"] and out.instance_stopped


def test_a_loop_that_never_stops_is_abandoned_and_the_box_still_stops() -> None:
    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FakeSSM([_log("[cycle] running forever")]), limit_s=120, grace_s=120)
    assert out.interrupted and out.abandoned and out.instance_stopped


class _FlakySSM(_FakeSSM):
    """Its log polls fail *failures* times in a row (OMNI-266), then answer."""

    def __init__(self, logs: list[str], failures: int) -> None:
        super().__init__(logs)
        self.failures = failures

    def get_command_invocation(self, **kw: Any) -> dict[str, Any]:
        polling = self.sent[-1] == "tail"
        if polling and self.failures:
            self.failures -= 1
            raise ConnectionError("Could not connect to the endpoint URL")
        return super().get_command_invocation(**kw)


def test_a_transient_poll_error_does_not_end_the_watch() -> None:
    # OMNI-266: one failed SSM poll ended the watch and stopped the box mid-run.
    ec2 = _FakeEC2("stopped")
    ssm = _FlakySSM([_log("[cycle] 1"), _log("[cycle] 1", "[sis] artifacts synced to s3://b/r",
                                            f"[scheduled] {RUN} exit 0")], failures=2)
    out = _run(ec2, ssm)
    assert out.error is None and out.state.phase is sr.Phase.EXITED and out.state.synced
    assert out.instance_stopped


def test_a_poll_that_keeps_failing_ends_the_run_and_still_stops_the_box() -> None:
    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FlakySSM([_log("[cycle] 1")], failures=10**6))
    assert out.error and "ConnectionError" in out.error and "poll" in out.error
    assert out.instance_stopped and ec2.calls == ["start", "stop"]


def test_sigterm_stops_the_loop_waits_for_its_sync_and_stops_the_box() -> None:
    # OMNI-266: a task killed mid-run left the box up and its logs unsynced.
    ec2 = _FakeEC2("stopped")
    ssm = _FakeSSM([_log("[cycle] 1"), _log("[cycle] 1", "[sis] artifacts synced to s3://b/r",
                                           f"[scheduled] {RUN} exit 130")])
    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 2:
            raise sr.Terminated("SIGTERM")

    box = sr.Box(ec2, ssm, sleep=sleep)
    ticks = iter(range(0, 10**6, 60))
    out = sr.run_once(box, _cfg(), clock=lambda: float(next(ticks)), say=lambda m: None)
    assert out.error and "SIGTERM" in out.error
    assert out.interrupted and "interrupt" in ssm.sent
    assert out.state.synced and out.instance_stopped and ec2.calls == ["start", "stop"]


def test_the_sigterm_handler_raises_once_then_ignores_the_rest() -> None:
    import signal

    before = signal.getsignal(signal.SIGTERM)
    try:
        sr.trap_sigterm()
        with pytest.raises(sr.Terminated):
            os.kill(os.getpid(), signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN, "a second one is ignored"
    finally:
        signal.signal(signal.SIGTERM, before)


def test_the_report_says_when_the_box_was_not_stopped() -> None:
    out = sr.Outcome(started=True, instance_stopped=False)
    assert "instance stopped: NO, take it down by hand" in sr.report(_cfg(), out)


_BOOTSTRAP = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "aws_bootstrap.sh"
_AWS_CLI_KEY = _BOOTSTRAP.parent / "aws_cli_key.asc"
_UV_PINS = _BOOTSTRAP.parent / "uv-requirements.txt"


def _fingerprint(armored: str) -> str:
    """The v4 fingerprint of an armored key's primary key (RFC 4880 12.2)."""
    import base64

    body = armored.split("\n\n", 1)[1].split("\n=", 1)[0]
    data = base64.b64decode("".join(body.split()))
    tag = data[0]
    if tag & 0x40:   # new format
        length, start = (data[1], 2) if data[1] < 192 else (
            ((data[1] - 192) << 8) + data[2] + 192, 3)
    else:            # old format
        size = {0: 1, 1: 2, 2: 4}[tag & 0x03]
        length, start = int.from_bytes(data[1:1 + size], "big"), 1 + size
    packet = data[start:start + length]
    return hashlib.sha1(b"\x99" + len(packet).to_bytes(2, "big") + packet).hexdigest().upper()


def test_the_bootstrap_pipes_nothing_from_the_network_into_a_shell() -> None:
    # OMNI-266: uv came from `curl | sh` and the AWS CLI zip was installed unchecked.
    script = _BOOTSTRAP.read_text(encoding="utf-8")
    assert not re.search(r"curl[^\n]*\|\s*(ba)?sh", script)
    assert "astral.sh/uv/install.sh" not in script


def test_the_aws_cli_is_installed_only_with_a_good_signature_from_its_pinned_key() -> None:
    script = _BOOTSTRAP.read_text(encoding="utf-8")
    fingerprint = re.search(r'AWS_CLI_KEY_FPR=([0-9A-F]{40})', script)
    assert fingerprint, "the key's fingerprint is pinned in the script"
    assert _fingerprint(_AWS_CLI_KEY.read_text(encoding="utf-8")) == fingerprint.group(1)
    verify, install = script.index("gpgv"), script.index("/tmp/aws/install")
    assert verify < install and ".zip.sig" in script and "aws_cli_key.asc" in script


def test_uv_is_installed_from_pinned_hashes() -> None:
    script = _BOOTSTRAP.read_text(encoding="utf-8")
    assert "--require-hashes" in script and "uv-requirements.txt" in script
    pins = [ln for ln in _UV_PINS.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")]
    joined = " ".join(pins)
    assert re.match(r"uv==\d+\.\d+\.\d+ ", joined.replace("\\", " "))
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", joined)) >= 2   # x86_64 and arm64


def test_the_bootstrap_is_valid_shell() -> None:
    result = subprocess.run(["bash", "-n", str(_BOOTSTRAP)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


class _EphemeralEC2:
    """No box until one is launched, and none once it is terminated."""

    def __init__(self, exists: bool = False) -> None:
        self.exists = exists

    def describe_instances(self, **_: Any) -> dict[str, Any]:
        inst = [{"InstanceId": "i-new", "State": {"Name": "running"}}] if self.exists else []
        return {"Reservations": [{"Instances": inst}]}


_DONE = [_log("[loop] stopped after 2 cycle(s): x", "[sis] artifacts synced to s3://b/r",
              f"[scheduled] {RUN} exit 0")]


# --- the base stack ----------------------------------------------------------------

_INFRA = _PATH.parent.parent / "infra" / "aws"


def test_the_base_stack_builds_a_humans_box_from_the_module() -> None:
    base = (_INFRA / "main.tf").read_text()
    assert 'source = "./modules/box"' in base
    assert 'resource "aws_instance"' not in base
    assert "from = aws_instance.sis" in base   # the human's existing state moves, not replaces
    assert "default     = true" in (_INFRA / "variables.tf").read_text().split(
        'variable "create_instance"')[1]


def test_the_box_writes_only_where_a_run_writes() -> None:
    # OMNI-246: never the private fixtures (specs/).
    import re

    base = (_INFRA / "main.tf").read_text()
    write = base.split('Sid    = "WriteRunArtifacts"')[1].split("Sid")[0]
    assert re.search(r'Action = "s3:PutObject"', write)
    keys = set(re.findall(r'artifacts\.arn\}/([^"]*)"', write))
    assert keys == {"runs/*", "traces/*", "series/*", "discovery/*", "fixtures/*"}
    assert sr.REDRAFTS == "fixtures"   # OMNI-215
    assert sr.TRACE_KEY.startswith("traces/") and sr.SERIES_KEY.startswith("series/")
    # It deletes only a staged column that is settled (OMNI-367).
    assert base.count("DeleteObject") == 1
    drop = base.split('Sid      = "DropStagedColumns"')[1].split("Sid")[0]
    assert '"s3:DeleteObject"' in drop
    assert re.findall(r'artifacts\.arn\}/([^"]*)"', drop) == ["discovery/staging/*"]
    read = base.split('Sid      = "ReadArtifacts"')[1].split("Sid")[0]
    assert "PutObject" not in read


def test_the_runner_policy_reaches_the_box_only_through_the_documents() -> None:
    # OMNI-249 (L57): AWS-RunShellScript was a root shell on a box whose role
    # reads the secret, and RunInstances with that role a box with any user_data.
    import json

    policy = json.loads(_policy("012345678901"))
    grants: dict[str, list[dict[str, Any]]] = {}
    for st in policy["Statement"]:
        assert st["Effect"] == "Allow"
        for action in [st["Action"]] if isinstance(st["Action"], str) else st["Action"]:
            grants.setdefault(action, []).append(st)
    assert set(grants) == {
        "ec2:DescribeInstances", "ec2:StartInstances", "ec2:StopInstances",
        "ec2:TerminateInstances", "iam:PassRole", "s3:GetObject", "s3:ListBucket",
        "ssm:DescribeDocument", "ssm:DescribeInstanceInformation",
        "ssm:GetAutomationExecution", "ssm:GetCommandInvocation", "ssm:SendCommand",
        "ssm:StartAutomationExecution"}

    def resources(action: str) -> list[str]:
        return [r for st in grants[action] for r in
                ([st["Resource"]] if isinstance(st["Resource"], str) else st["Resource"])]

    ssm = "arn:aws:ssm:us-east-1:012345678901"
    launch, step = sr.launch_document(sr.DEFAULT_NAME), sr.step_document(sr.DEFAULT_NAME)
    attest = sr.attest_document(sr.DEFAULT_NAME)   # OMNI-215
    assert [r for r in resources("ssm:SendCommand") if ":ssm:" in r] == [f"{ssm}:document/{step}"]
    assert set(resources("ssm:StartAutomationExecution")) == {
        f"{ssm}:automation-definition/{launch}:$DEFAULT", f"{ssm}:document/{launch}",
        f"{ssm}:automation-definition/{attest}:$DEFAULT", f"{ssm}:document/{attest}",
        f"{ssm}:automation-execution/*"}
    # SendCommand has no ssm:DocumentVersion condition, and one there would deny
    # every step; what keeps an old version away is that none exists.
    assert "ssm:DocumentVersion" not in json.dumps(policy)
    # The documents' own roles, to SSM only: never the box's own role, never to EC2.
    assert [p["Resource"].rpartition(":role/")[2] for p in grants["iam:PassRole"]] == [
        "sis-first-run-launcher", "sis-first-run-attester"]
    for passed in grants["iam:PassRole"]:
        assert passed["Condition"]["StringEquals"]["iam:PassedToService"] == "ssm.amazonaws.com"
    for action in ("ec2:StartInstances", "ec2:StopInstances", "ec2:TerminateInstances",
                   "ssm:SendCommand"):
        for st in grants[action]:
            if "instance/*" in str(st["Resource"]):
                assert "sis-first-run" in json.dumps(st["Condition"])   # only the tagged box
    # A run's own box is never stopped and started again: it would outlive the 30
    # days SSM remembers what it was told, which the signer asks (OMNI-215).
    for action in ("ec2:StartInstances", "ec2:StopInstances"):
        for st in grants[action]:
            assert st["Condition"]["StringNotEquals"] == {
                "aws:ResourceTag/sis:created-by": "scheduled-run"}
    [ends] = grants["ec2:TerminateInstances"]   # and never one a human built
    assert ends["Condition"]["StringEquals"]["aws:ResourceTag/sis:created-by"] == "scheduled-run"


# --- the run's two documents (OMNI-249) -------------------------------------------

_DOCUMENTS = (_INFRA / "run_documents.tf").read_text(encoding="utf-8")


def _launch_box() -> ModuleType:
    spec = importlib.util.spec_from_file_location("launch_box", _INFRA / "launch_box.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_EVENTS = {"RepoRef": "v1.2.3", "MinRef": "v1.2.3", "ExecutionId": "e-1", "RunId": RUN,
           "Name": "sis-first-run", "InstanceType": "m7i.xlarge", "VolumeGb": "40",
           "SecurityGroupId": "sg-1", "InstanceProfile": "sis-first-run-instance",
           "UserData": "git clone --branch @REPO_REF@ https://example.invalid/repo"}


class _LaunchAPI:
    """EC2 and SSM as launch_box.py sees them. *beside*: ids that show up meanwhile."""

    def __init__(self, there: tuple[str, ...] = (), beside: tuple[str, ...] = (),
                 blind: bool = False) -> None:
        self.live, self.beside, self.blind = list(there), beside, blind
        self.launched: list[dict[str, Any]] = []

    def client(self, name: str) -> _LaunchAPI:
        return self

    def get_parameter(self, **_: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "ami-1"}}

    def describe_images(self, **_: Any) -> dict[str, Any]:
        return {"Images": [{"RootDeviceName": "/dev/sda1"}]}

    def describe_instances(self, **_: Any) -> dict[str, Any]:
        if self.launched and self.blind:
            raise RuntimeError("throttled")
        return {"Reservations": [{"Instances": [{"InstanceId": i} for i in self.live]}]}

    def run_instances(self, **kw: Any) -> dict[str, Any]:
        self.launched.append(kw)
        self.live += ["i-new", *self.beside]
        return {"Instances": [{"InstanceId": "i-new"}]}

    def terminate_instances(self, InstanceIds: list[str]) -> None:  # noqa: N803 - boto3's
        self.live = [i for i in self.live if i not in InstanceIds]


def _launch(api: _LaunchAPI, monkeypatch: pytest.MonkeyPatch, **events: str) -> Any:
    module = _launch_box()
    monkeypatch.setitem(sys.modules, "boto3", api)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    return module.launch({**_EVENTS, **events}, None)


def test_the_launch_document_builds_one_box_and_only_the_tag_is_the_callers(
        monkeypatch: pytest.MonkeyPatch) -> None:
    api = _LaunchAPI()
    assert _launch(api, monkeypatch) == {"InstanceId": "i-new"}
    [asked] = api.launched
    assert asked["MinCount"] == asked["MaxCount"] == 1 and asked["ClientToken"] == "e-1"
    assert asked["UserData"] == "git clone --branch v1.2.3 https://example.invalid/repo"
    assert asked["MetadataOptions"]["HttpTokens"] == "required"
    [disk] = asked["BlockDeviceMappings"]
    assert disk["Ebs"]["VolumeSize"] == 40 and disk["Ebs"]["VolumeType"] == "gp3"
    assert disk["Ebs"]["Encrypted"] is True
    tags = {t["Key"]: t["Value"] for t in asked["TagSpecifications"][0]["Tags"]}
    assert tags == {"Name": "sis-first-run", "sis:created-by": "scheduled-run",
                    "sis:run-id": RUN}


def test_a_second_box_is_never_launched(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _LaunchAPI(there=("i-human",))
    with pytest.raises(RuntimeError, match="already exists: i-human"):
        _launch(api, monkeypatch)
    assert api.launched == [] and api.live == ["i-human"]


@pytest.mark.parametrize("kw", [{"beside": ("i-other",)}, {"blind": True}])
def test_a_launch_that_may_have_made_a_second_box_takes_its_own_back(
        monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any]) -> None:
    api = _LaunchAPI(**kw)
    with pytest.raises(RuntimeError):
        _launch(api, monkeypatch)
    assert "i-new" not in api.live


@pytest.mark.parametrize("events", [
    {"RepoRef": "develop"}, {"RepoRef": "v1.2.3; curl x"}, {"RepoRef": "v1.2.3\n"},
    {"RunId": "x"}, {"UserData": "git clone --branch v0.0.1"},
    # An older release would run its own bootstrap as root, flaws and all.
    {"RepoRef": "v1.2.2"}, {"RepoRef": "v0.10.1"}, {"MinRef": "v1.10.0", "RepoRef": "v1.9.9"},
    {"MinRef": "develop"}])
def test_the_launch_checks_the_callers_values_again(
        monkeypatch: pytest.MonkeyPatch, events: dict[str, str]) -> None:
    api = _LaunchAPI()
    with pytest.raises(ValueError, match="RepoRef|RunId"):
        _launch(api, monkeypatch, **events)
    assert api.launched == []


def test_a_newer_release_than_the_base_stacks_can_be_launched(
        monkeypatch: pytest.MonkeyPatch) -> None:
    assert _launch(_LaunchAPI(), monkeypatch, RepoRef="v1.10.0") == {"InstanceId": "i-new"}


def test_a_changed_document_leaves_no_old_version_to_ask_for() -> None:
    # Updated in place, SSM would keep the version without the fix, and the
    # runner's keys could name it.
    for name in ("launch_box", "box_step"):
        assert f"replace_triggered_by = [terraform_data.{name}]" in _DOCUMENTS
        assert f"input = sha256(local.{name})" in _DOCUMENTS
    assert re.search(r"MinRef\s+= var\.repo_ref", _DOCUMENTS)


def test_the_launcher_role_caps_the_box_and_only_ssm_may_take_it() -> None:
    role = _DOCUMENTS.split('resource "aws_ssm_document"')[0]
    assert 'Service = "ssm.amazonaws.com"' in role and '"aws:SourceAccount"' in role
    assert '"ec2:VolumeSize" = tostring(var.root_volume_gb)' in role
    assert '"ec2:VolumeType" = "gp3"' in role and '"ec2:Encrypted" = "true"' in role
    assert '"ec2:InstanceType"       = var.instance_type' in role
    # Canonical's AMIs are aliased `amazon`, which is what ec2:Owner sees.
    assert '"ec2:Owner" = ["099720109477", "amazon"]' in role
    assert "secretsmanager" not in role
    # The caller cannot choose the role, and the user_data is the module's own.
    launch = _DOCUMENTS.split("  launch_box = jsonencode(")[1]
    assert "assumeRole = aws_iam_role.launcher.arn" in launch
    assert 'templatefile("${path.module}/modules/box/user_data.sh.tftpl"' in launch
    module = (_INFRA / "modules" / "box" / "main.tf").read_text(encoding="utf-8")
    assert 'templatefile("${path.module}/user_data.sh.tftpl"' in module
    assert f'"{_launch_box().REF_PLACEHOLDER}"' in launch


def _document_pattern(parameter: str) -> str:
    block = _DOCUMENTS.split("  box_step = jsonencode(")[1]
    block = block.split(f"      {parameter} = {{")[1]
    found = re.search(r'allowedPattern = "([^"]+)"', block)
    assert found is not None
    return found.group(1)


def test_the_document_and_the_driver_agree_on_steps_and_options() -> None:
    assert _document_pattern("Options") == sr._OPTIONS.pattern
    assert f"maxChars       = {sr._OPTIONS_CHARS}" in _DOCUMENTS
    steps = re.search(r"allowedValues = \[([^\]]+)\]", _DOCUMENTS)
    assert steps is not None
    assert re.findall(r'"(\w+)"', steps.group(1)) == [s.value for s in sr.Step]
    assert f'run_id   = "{sr._RUN_ID.pattern}"' in _DOCUMENTS
    ref = _DOCUMENTS.split("      RepoRef = {")[1]
    found = re.search(r'allowedPattern = "([^"]+)"', ref)
    assert found is not None
    assert found.group(1).replace("\\\\", "\\") == sr._RELEASE_TAG.pattern
    assert f"timeoutSeconds = {sr.LaunchedBox.SCRIPT_S}" in ref


@pytest.mark.parametrize("options", [
    "--contract=roman;id", "--contract=$(id)", "--contract=`id`", "--contract='x'",
    "--contract=a|b", "--contract=a&b", "--contract=*", "--a=1  --b=2", "id",
    "--contract=a\\b", "--contract=a>b", "--contract=a\nid", "--contract=a\n", "--",
    "--contract=~", "--contract={a,b}", "--contract=a?", "--contract=[a]"])
def test_options_admit_no_shell(options: str) -> None:
    assert not re.fullmatch(_document_pattern("Options"), options)


def test_the_options_say_everything_the_run_was_asked_for(
        monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(sr, "run_step_here", lambda *a: ran.append(a) or 0)
    cfgs = [_cfg(), _cfg(max_cycles=3, budget_usd=1.25, breaker_threshold=5,
                         proposer_provider="gemini", proposer_model="gemini-3-pro",
                         reviewer_provider="openai", reviewer_model="org/m:1",
                         discovery=True, discovery_minutes=45, trigger="repeat",
                         parallel=2)]
    # Every setting but the id and the secret's name must survive the trip.
    default = _cfg()
    assert {f.name for f in dataclasses.fields(default)
            if getattr(cfgs[1], f.name) == getattr(default, f.name)} == {
                "contract", "run_id", "secret_id"}
    for cfg in cfgs:
        assert sr.main(["box", "start", "--run-id", cfg.run_id,
                        *sr.box_options(cfg).split()]) == 0
        assert ran.pop() == (sr.Step.START, cfg.run_id, cfg)


def _step_script(tmp_path: pathlib.Path, step: str, driver: str,
                 options: str = "") -> subprocess.CompletedProcess[str]:
    """box_step.sh as SSM runs it: parameters filled in, then ``sh`` on the file."""
    text = (_INFRA / "box_step.sh").read_text(encoding="utf-8")
    for name, value in (("Step", step), ("RunId", RUN), ("Options", options)):
        text = text.replace("{{ " + name + " }}", value)
    assert "{{" not in text
    copy, script = tmp_path / "driver.py", tmp_path / "step.sh"
    on_box = "driver=/home/ubuntu/omnibase/scripts/aws_scheduled_run.py\n"
    assert on_box in text
    text = text.replace(on_box, f"driver={copy}\n")
    copy.write_text(driver, encoding="utf-8")
    script.write_text(text, encoding="utf-8")
    return subprocess.run(["sh", str(script)], capture_output=True, text=True, check=False)


def test_a_step_runs_the_boxs_own_copy_with_the_options_as_arguments(
        tmp_path: pathlib.Path) -> None:
    done = _step_script(tmp_path, "start", "import sys\nBOX_STEPS = ()\nprint(sys.argv[1:])\n",
                        "--contract=roman --discovery")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == str(["box", "start", "--contract=roman", "--discovery",
                                       "--run-id", RUN])
    # Only start takes options.
    done = _step_script(tmp_path, "tail", "import sys\nBOX_STEPS = ()\nprint(sys.argv[1:])\n",
                        "--contract=roman")
    assert done.stdout.strip() == str(["box", "tail", "--run-id", RUN])
    # The marker the script looks for is in the real one.
    assert re.search(r"^BOX_STEPS = ", _PATH.read_text(encoding="utf-8"), re.M)


def test_a_release_without_the_steps_is_refused_by_name(tmp_path: pathlib.Path) -> None:
    done = _step_script(tmp_path, "tail", "print('old')\n")
    assert done.returncode == 3 and "SIS_REFUSED: the release on this box" in done.stdout


@pytest.mark.parametrize(("status", "state"), [
    ("running", "running"), ("error", "failed"), ("done", "failed")])
def test_the_boot_step_answers_before_there_is_a_clone(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status: str, state: str) -> None:
    # cloud-init may have failed before the bootstrap wrote a log, and a
    # missing log must not end the step before it has answered.
    fake = tmp_path / "bin" / "cloud-init"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\necho 'status: {status}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    done = _step_script(tmp_path, "boot", "")
    assert done.returncode == 0, done.stderr
    assert "SIS_BOOT" in done.stdout and sr.boot_state(done.stdout) == state


def test_a_step_on_the_box_runs_from_a_file_its_own_pgrep_cannot_find(
        monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    # As an argument to sh -c, the start step would hold "main.py" itself and
    # refuse every run as a second loop.
    monkeypatch.setattr(sr, "step_commands", lambda *a: [
        "set -eu", "if tr '\\0' ' ' < /proc/$$/cmdline | grep -q marker-main.py; "
        "then echo FOUND; fi", "exit 3"])
    assert sr.run_step_here(sr.Step.START, RUN, _cfg()) == 3
    assert "FOUND" not in capfd.readouterr().out


class _ClientError(Exception):
    """botocore's ClientError, by its shape."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response: dict[str, dict[str, Any]] = {"Error": {"Code": code}}


@pytest.mark.parametrize(("code", "ready"), [
    (None, True), ("InvalidDocument", False), ("AccessDeniedException", False)])
def test_a_run_needs_both_documents(code: str | None, ready: bool) -> None:
    class SSM:
        def describe_document(self, Name: str) -> None:  # noqa: N803 - boto3's
            if code is not None and Name.endswith("-box-step"):
                raise _ClientError(code)

    assert sr.documents_ready(SSM(), "sis-first-run") is ready


def test_an_unclear_answer_about_the_documents_is_not_a_no() -> None:
    class SSM:
        def describe_document(self, **_: Any) -> None:
            raise _ClientError("ThrottlingException")

    with pytest.raises(_ClientError):
        sr.documents_ready(SSM(), "sis-first-run")


class _DocEC2(_EphemeralEC2):
    def __init__(self) -> None:
        super().__init__()
        self.ended: list[str] = []

    def describe_instances(self, **_: Any) -> dict[str, Any]:
        found = super().describe_instances()
        for i in found["Reservations"][0]["Instances"]:
            i["Tags"] = [{"Key": "sis:run-id", "Value": RUN}]
        return found

    def terminate_instances(self, InstanceIds: list[str]) -> None:  # noqa: N803 - boto3's
        self.ended += InstanceIds
        self.exists = False

    def get_waiter(self, name: str) -> _Waiter:
        assert name == "instance_terminated"
        return _Waiter(self, "terminated")  # type: ignore[arg-type]


class _DocSSM:
    """The base stack's two documents, and nothing that runs a shell line."""

    exceptions = _FakeSSM.exceptions

    def __init__(self, ec2: _DocEC2, launch: str = "Success") -> None:
        self.ec2, self.launch, self.sent = ec2, launch, []
        self._out = ""

    def describe_instance_information(self, **_: Any) -> dict[str, Any]:
        return {"InstanceInformationList": [{"PingStatus": "Online"}]}

    def start_automation_execution(self, **kw: Any) -> dict[str, Any]:
        assert kw == {"DocumentName": "sis-first-run-launch-box", "DocumentVersion": "$DEFAULT",
                      "Parameters": {"RepoRef": ["v1.2.3"], "RunId": [RUN]}}
        self.ec2.exists = True
        return {"AutomationExecutionId": "e-1"}

    def get_automation_execution(self, **_: Any) -> dict[str, Any]:
        return {"AutomationExecution": {"AutomationExecutionStatus": self.launch,
                                        "FailureMessage": "why"}}

    def send_command(self, **kw: Any) -> dict[str, Any]:
        assert kw["DocumentName"] == "sis-first-run-box-step"
        assert kw["DocumentVersion"] == "$DEFAULT"
        assert set(kw["Parameters"]) <= {"Step", "RunId", "Options"}
        [step] = kw["Parameters"]["Step"]
        self.sent.append(step)
        self._out = {"boot": "SIS_BOOT done", "start": f"SIS_STARTED {RUN}",
                     "tail": _DONE[0]}[step]
        return {"Command": {"CommandId": "c"}}

    def get_command_invocation(self, **_: Any) -> dict[str, Any]:
        return {"Status": "Success", "StandardOutputContent": self._out}


def _launched(ec2: _DocEC2, ssm: _DocSSM) -> Any:
    box = sr.Box(ec2, ssm, sleep=lambda s: None)
    ticks = iter(range(0, 10**6, 60))
    return sr.run_once(box, _cfg(), clock=lambda: float(next(ticks)), say=lambda m: None,
                       lifecycle=sr.LaunchedBox(RUN, "v1.2.3"))


def test_a_whole_run_goes_through_the_documents() -> None:
    ec2 = _DocEC2()
    ssm = _DocSSM(ec2)
    out = _launched(ec2, ssm)
    assert out.error is None and out.state.phase is sr.Phase.EXITED
    assert ssm.sent == ["boot", "start", "tail"]
    assert ec2.ended == ["i-new"] and out.instance_stopped


def test_an_existing_box_is_never_adopted() -> None:
    ec2 = _DocEC2()
    ec2.exists = True
    ssm = _DocSSM(ec2)
    with pytest.raises(sr.Refused, match="never adopts"):
        _launched(ec2, ssm)
    assert ssm.sent == [] and ec2.ended == [] and ec2.exists


def test_a_box_whose_bootstrap_fails_is_still_taken_down() -> None:
    class SSM(_DocSSM):
        def get_command_invocation(self, **_: Any) -> dict[str, Any]:
            return {"Status": "Success", "StandardOutputContent": "SIS_BOOT failed\nE: apt"}

    ec2 = _DocEC2()
    out = _launched(ec2, SSM(ec2))
    assert not out.started and "E: apt" in out.error
    assert ec2.ended == ["i-new"] and out.instance_stopped


def test_a_box_that_cannot_be_terminated_is_reported_loudly() -> None:
    class EC2(_DocEC2):
        def terminate_instances(self, InstanceIds: list[str]) -> None:  # noqa: N803 - boto3's
            self.ended += InstanceIds
            raise RuntimeError("denied")

    ec2 = EC2()
    out = _launched(ec2, _DocSSM(ec2))
    assert ec2.ended == ["i-new", "i-new"] and not out.instance_stopped
    assert "failed twice: denied" in out.error
    assert "instance destroyed: NO, take it down by hand" in sr.report(_cfg(), out)


def test_without_the_documents_a_run_is_refused(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # There is no other way to drive a box any more.
    class SSM:
        def describe_document(self, **_: Any) -> None:
            raise _ClientError("AccessDeniedException")

    monkeypatch.setattr(sr, "_clients", lambda region: (None, SSM()))
    assert sr.main(["run", "--contract", "roman", "--box", "ephemeral"]) == 3
    assert "attach the runner policy" in capsys.readouterr().err
    assert "AWS-RunShellScript" not in _PATH.read_text(encoding="utf-8")


def test_dry_run_validates_ephemeral_repo_ref_without_calling_aws(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(region: str) -> Any:
        raise AssertionError(f"dry-run called AWS for {region}")

    monkeypatch.setattr(sr, "_clients", boom)
    assert sr.main(["run", "--contract", "roman", "--box", "ephemeral",
                    "--repo-ref", "develop", "--dry-run"]) == 3
    assert "release tag" in capsys.readouterr().err
    assert sr.main(["run", "--contract", "roman", "--box", "ephemeral",
                    "--repo-ref", "v1.2.3", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"{sr.launch_document(sr.DEFAULT_NAME)} RepoRef=v1.2.3" in out
    assert f"{sr.step_document(sr.DEFAULT_NAME)} Step=start" in out


def test_the_states_of_a_first_boot() -> None:
    assert sr.boot_state("SIS_BOOT done\n") == "done"
    assert sr.boot_state("SIS_BOOT failed\nE: apt") == "failed"
    assert sr.boot_state("") == "running"


def test_a_launch_that_fails_leaves_no_box() -> None:
    ec2 = _DocEC2()
    out = _launched(ec2, _DocSSM(ec2, launch="Failed"))
    assert not out.started and "not launched (Failed): why" in out.error
    assert ec2.ended == ["i-new"] and out.instance_stopped


class _LateSSM(_DocSSM):
    """The driver loses sight of a launch that goes on inside AWS (PR 335 review).

    *start*: what the start call raises, though AWS took it. *blind*: how many
    looks at the execution fail. The box appears at look *lands*, or never.
    """

    def __init__(self, ec2: _DocEC2, *, start: Exception | None = None, blind: int = 0,
                 lands: int | None = None, outputs: bool = True) -> None:
        super().__init__(ec2)
        self.start, self.blind, self.lands, self.outputs = start, blind, lands, outputs
        self.looks = 0

    def start_automation_execution(self, **_: Any) -> dict[str, Any]:
        if self.start is not None:
            raise self.start
        return {"AutomationExecutionId": "e-1"}

    def tick(self) -> None:
        self.looks += 1
        if self.looks == self.lands:
            self.ec2.exists = True

    def get_automation_execution(self, **_: Any) -> dict[str, Any]:
        self.tick()
        if self.looks <= self.blind:
            raise RuntimeError("throttled")
        done = self.lands is not None and self.looks >= self.lands
        return {"AutomationExecution": {
            "AutomationExecutionStatus": "Success" if done else "InProgress",
            "Outputs": {"launch.InstanceId": ["i-new"]} if done and self.outputs else {}}}


@pytest.mark.parametrize("outputs", [True, False])
def test_a_box_that_lands_after_the_polls_failed_is_still_taken_down(outputs: bool) -> None:
    # The tear-down saw no box yet and reported it destroyed; it came up seconds
    # later and stayed.
    ec2 = _DocEC2()
    ssm = _LateSSM(ec2, blind=sr.POLL_RETRIES, lands=sr.POLL_RETRIES + 3, outputs=outputs)
    out = _launched(ec2, ssm)
    assert "throttled" in out.error and not out.started
    assert ec2.ended == ["i-new"] and out.instance_stopped


def test_a_launch_never_seen_to_end_is_not_reported_destroyed() -> None:
    ec2 = _DocEC2()
    out = _launched(ec2, _LateSSM(ec2, blind=10**6))
    assert not out.instance_stopped
    assert "instance destroyed: NO, take it down by hand" in sr.report(_cfg(), out)


@pytest.mark.parametrize("lands", [4, None])
def test_a_start_whose_answer_was_lost_is_looked_for_by_tag(lands: int | None) -> None:
    ec2 = _DocEC2()
    ssm = _LateSSM(ec2, start=TimeoutError("read timed out"), lands=lands)
    box = sr.Box(ec2, ssm, sleep=lambda s: ssm.tick())
    out = sr.run_once(box, _cfg(), say=lambda m: None, lifecycle=sr.LaunchedBox(RUN, "v1.2.3"))
    assert "read timed out" in out.error
    assert ec2.ended == (["i-new"] if lands else [])
    assert out.instance_stopped is (lands is not None)


def test_a_start_that_aws_refused_leaves_nothing_to_wait_for() -> None:
    ec2, refused = _DocEC2(), _ClientError("AccessDeniedException")
    refused.response["ResponseMetadata"] = {"HTTPStatusCode": 400}
    ssm = _LateSSM(ec2, start=refused)
    out = _launched(ec2, ssm)
    assert not out.started and out.instance_stopped and ssm.looks == 0


class _BrokenStepSSM(_DocSSM):
    def __init__(self, ec2: _DocEC2, step: str) -> None:
        super().__init__(ec2)
        self.broken = step

    def get_command_invocation(self, **_: Any) -> dict[str, Any]:
        if self.sent[-1] == self.broken:
            return {"Status": "Failed", "StandardOutputContent": "",
                    "StandardErrorContent": "error: unrecognized arguments: --x"}
        return super().get_command_invocation()


@pytest.mark.parametrize(("step", "asked"), [("boot", sr.POLL_RETRIES), ("start", 1)])
def test_a_step_that_fails_says_why_and_ends_the_run(step: str, asked: int) -> None:
    # stderr was dropped: a broken boot step read as "still booting" for 40 minutes.
    ec2 = _DocEC2()
    ssm = _BrokenStepSSM(ec2, step)
    out = _launched(ec2, ssm)
    assert "unrecognized arguments: --x" in out.error and "(Failed)" in out.error
    assert ssm.sent.count(step) == asked and out.instance_stopped


def test_the_default_release_is_repo_refs_own(tmp_path: pathlib.Path) -> None:
    variables = tmp_path / "variables.tf"
    variables.write_text('variable "repo_ref" {\n  type = string\n}\n\n'
                         'variable "other" {\n  default = "v9.9.9"\n}\n')
    with pytest.raises(RuntimeError, match="no release tag"):
        sr.default_repo_ref(variables)


def test_the_launch_document_takes_no_branch() -> None:
    with pytest.raises(sr.Refused, match="not a release tag"):
        sr.LaunchedBox(RUN, "develop")
    assert sr._RELEASE_TAG.match(sr.default_repo_ref())


# --- the runner policy is a template, filled in locally (OMNI-273) ----------------

_POLICY_SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "runner_policy.py"


def _policy_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runner_policy", _POLICY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _policy(account: str = "012345678901") -> str:
    script = _policy_script()
    return str(script.render(script.TEMPLATE.read_text(encoding="utf-8"), account))


def test_the_committed_policy_names_no_account() -> None:
    # OMNI-273: the account ID sat on 14 lines of a committed file.
    template = (_INFRA / "scheduled_runner_policy.template.json").read_text()
    assert not re.findall(r"\d{12}", template)
    assert not (_INFRA / "scheduled_runner_policy.json").exists()
    rendered = _policy("012345678901")
    assert rendered.count("012345678901") == template.count("${account_id}") >= 10
    assert "${" not in rendered


@pytest.mark.parametrize("account", ["", "12345678901", "1234567890123", "12345678901a"])
def test_an_account_id_that_is_not_twelve_digits_is_refused(account: str) -> None:
    with pytest.raises(ValueError, match="twelve digits"):
        _policy(account)


def test_the_account_comes_from_the_local_secrets_file(tmp_path: pathlib.Path) -> None:
    script = _policy_script()
    secrets, out = tmp_path / "secrets.local.yml", tmp_path / "policy.local.json"
    assert script.main(["--secrets", str(secrets), "--out", str(out)]) == 1, "no file, no ID"
    secrets.write_text("aws:\n  region: us-east-1\n  account_id: ''\n")
    assert script.main(["--secrets", str(secrets), "--out", str(out)]) == 1, "empty, no ID"
    secrets.write_text("aws:\n  account_id: '012345678901'\n")
    assert script.main(["--secrets", str(secrets), "--out", str(out)]) == 0
    assert "arn:aws:iam::012345678901:role/sis-first-run-launcher" in out.read_text()
    assert script.main(["--account-id", "210987654321", "--secrets", str(secrets),
                        "--out", str(out)]) == 0
    assert "210987654321" in out.read_text() and "012345678901" not in out.read_text()


@pytest.mark.parametrize("unquoted", ["012345670123", "123456789012"])
def test_an_unquoted_account_id_is_refused(tmp_path: pathlib.Path, unquoted: str) -> None:
    # YAML reads 012345670123 as an octal number: the ID would come out wrong.
    secrets = tmp_path / "secrets.local.yml"
    secrets.write_text(f"aws:\n  account_id: {unquoted}\n")
    with pytest.raises(ValueError, match="quote aws.account_id"):
        _policy_script().account_from(secrets)
    assert _policy_script().main(["--secrets", str(secrets),
                                  "--out", str(tmp_path / "p.json")]) == 1


# --- SIGTERM reaches the run whatever catches Exception (OMNI-266 review) ------

@pytest.fixture
def sigterm_trapped() -> Any:
    import signal

    before = signal.getsignal(signal.SIGTERM)
    sr.trap_sigterm()
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)
        sr._deferring, sr._term_pending = 0, False


def _sigterm_self() -> None:
    import signal

    os.kill(os.getpid(), signal.SIGTERM)


class _HTTPClientError(Exception):
    """botocore's shape: URLLib3Session.send wraps any Exception into this."""


class _BotocoreSSM(_FakeSSM):
    """SIGTERM arrives while a log poll is inside botocore's ``except Exception``."""

    def __init__(self, logs: list[str]) -> None:
        super().__init__(logs)
        self.polls = 0

    def get_command_invocation(self, **kw: Any) -> dict[str, Any]:
        if self.sent[-1] == "tail":
            self.polls += 1
            if self.polls == 2:
                try:
                    _sigterm_self()
                except Exception as exc:   # what botocore does
                    raise _HTTPClientError(f"wrapped: {exc!r}") from exc
        return super().get_command_invocation(**kw)


def test_terminated_is_not_an_exception() -> None:
    assert issubclass(sr.Terminated, BaseException)
    assert not issubclass(sr.Terminated, Exception)


def test_sigterm_inside_a_botocore_call_still_winds_the_run_down(sigterm_trapped: Any) -> None:
    # The review's case: botocore turned Terminated into HTTPClientError, the
    # poll retried it as a transient error, and every later SIGTERM was ignored.
    ec2 = _FakeEC2("stopped")
    ssm = _BotocoreSSM([_log("[cycle] 1"), _log("[cycle] 1"), _log(
        "[cycle] 1", "[loop] stopped after 1 cycle(s): interrupted",
        "[sis] artifacts synced to s3://b/r", f"[scheduled] {RUN} exit 130")])
    out = _run(ec2, ssm)
    assert out.error and "SIGTERM" in out.error and "HTTPClientError" not in out.error
    assert out.interrupted and out.state.synced and out.instance_stopped
    assert ec2.calls == ["start", "stop"]
    # The report carries the loop's own lines, read while it wound down.
    assert "[loop] stopped after 1 cycle(s): interrupted" in out.lines


def test_sigterm_during_the_check_is_a_refusal_that_changes_nothing(
        sigterm_trapped: Any) -> None:
    class _Life(sr.StoppedBox):
        def check(self, box: Any) -> None:
            _sigterm_self()

    ec2 = _FakeEC2("stopped")
    with pytest.raises(sr.Refused, match="before the run started"):
        _run(ec2, _FakeSSM([""]), lifecycle=_Life())
    assert ec2.calls == []


def test_sigterm_during_the_tear_down_does_not_cut_it_short(sigterm_trapped: Any) -> None:
    class _Life(sr.StoppedBox):
        def tear_down(self, box: Any) -> bool:
            _sigterm_self()
            return super().tear_down(box)

    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FakeSSM([_log("[cycle] 1", "[sis] artifacts synced to s3://b/r",
                                   f"[scheduled] {RUN} exit 0")]), lifecycle=_Life())
    assert out.instance_stopped and ec2.calls == ["start", "stop"] and out.error is None


# --- OMNI-283: the gaps left around SIGTERM --------------------------------


def test_a_sigterm_just_before_the_tear_down_still_takes_the_box_down(
        sigterm_trapped: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # The SIGTERM lands after the run's last line and before the tear-down's
    # deferral has begun: the box must still come down, and the run report.
    real = sr.sigterm_deferred
    fired: list[bool] = []

    def late(*, then_raise: bool = True) -> Any:
        if not then_raise and not fired:
            fired.append(True)
            _sigterm_self()
        return real(then_raise=then_raise)

    monkeypatch.setattr(sr, "sigterm_deferred", late)
    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FakeSSM([_log("[cycle] 1", "[sis] artifacts synced to s3://b/r",
                                   f"[scheduled] {RUN} exit 0")]))
    assert fired and out.instance_stopped and ec2.calls == ["start", "stop"]
    assert out.error and "SIGTERM" in out.error


def test_a_sigterm_inside_an_error_handler_still_reports_the_run(sigterm_trapped: Any) -> None:
    class _Loud(RuntimeError):
        def __str__(self) -> str:
            _sigterm_self()   # lands while run_once formats the error
            return "box would not start"

    class _Life(sr.StoppedBox):
        def bring_up(self, box: Any) -> None:
            raise _Loud()

    ec2 = _FakeEC2("stopped")
    out = _run(ec2, _FakeSSM([""]), lifecycle=_Life())
    assert out.instance_stopped and ec2.calls == ["stop"]
    assert out.error and "SIGTERM" in out.error


def test_a_held_sigterm_is_spent_when_its_deferral_ends(sigterm_trapped: Any) -> None:
    with sr.sigterm_deferred(then_raise=False):   # the tear-down
        _sigterm_self()
    assert not sr._term_pending
    with sr.sigterm_deferred():   # a later deferral raises no stale SIGTERM
        pass


def test_a_sigterm_held_through_a_failed_step_is_spent_too(sigterm_trapped: Any) -> None:
    with pytest.raises(RuntimeError, match="step failed"):
        with sr.sigterm_deferred():
            _sigterm_self()
            raise RuntimeError("step failed")
    assert not sr._term_pending


# --- other LLM providers (OMNI-293) -----------------------------------------------


def test_the_providers_named_here_are_the_engines() -> None:
    from sis import llm

    assert sr.LLM_KEY_ENV == llm.KEY_ENV


def test_a_gemini_run_exports_its_choice_and_its_key_and_needs_no_anthropic_one(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    secret = '{"gemini": {"api_key": "gm-test-wxyz"}}'
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={"FAKE_SECRET": secret},
                                proposer_provider="gemini", proposer_model="gemini-2.5-pro")
    assert code == 0, log
    assert "gemini key from the secret ends ...wxyz" in log and "gm-test" not in log
    assert "llm gemini gemini-2.5-pro  anthropic= gemini=gm-test-wxyz" in calls


def test_a_run_whose_reviewer_has_no_key_in_the_secret_ends_before_any_spend(
        tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, contract="roman", reviewer_provider="gemini")
    assert code == 1
    assert "no gemini key in the secret" in log
    assert "check_connections" not in calls and "main.py" not in calls


def test_the_default_run_is_anthropic_and_sets_no_model() -> None:
    script = sr.runner_script(_cfg())
    assert _cfg().providers == ("anthropic",)
    assert "SIS_LLM_PROVIDER=anthropic" in script and "SIS_LLM_MODEL" not in script
    assert "GEMINI_API_KEY" not in script


@pytest.mark.parametrize("field, value", [
    ("proposer_provider", "mistral"), ("reviewer_provider", "x; rm -rf /"),
    ("proposer_model", "a b"), ("reviewer_model", "$(curl evil)"),
])
def test_a_provider_or_model_that_is_not_one_never_reaches_the_shell(
        field: str, value: str) -> None:
    with pytest.raises(ValueError):
        _cfg(**{field: value})


# --- sensor discovery after the loop (OMNI-321) -----------------------------------


def _discovery_bucket(tmp_path: pathlib.Path) -> None:
    for _, prefix in sr.DISCOVERY_DIRS:
        (tmp_path / "bucket" / prefix).mkdir(parents=True, exist_ok=True)
    (tmp_path / "bucket" / "discovery" / "state" / "researched.jsonl").write_text(
        '{"week": "earlier"}\n')


def test_discovery_is_off_unless_asked_for(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home)
    assert code == 0, log
    assert "sis.research" not in calls and "discovery" not in log


def test_discovery_runs_after_the_loop_and_keeps_its_state(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True)
    assert code == 0, log
    order = [calls.index(f"python -m {m}") for m in
             ("sis.discovery worklist", "sis.research run", "sis.text_signals run",
              "sis.scout run", "sis.adoption settle", "sis.adoption stage")]
    assert calls.index("main.py") < order[0] and order == sorted(order)
    assert calls.index("aws s3 sync s3://the-bucket/discovery/state/") < order[0]
    assert calls.rindex("aws s3 sync runtime/discovery/ s3://the-bucket/discovery/state/") \
        > order[-1]
    kept = (tmp_path / "bucket" / "discovery" / "state" / "researched.jsonl").read_text()
    assert kept.splitlines() == ['{"week": "earlier"}', '{"week": "w"}']
    assert log.rstrip().endswith(f"[scheduled] {RUN} exit 0")
    # The loop's last sync came before discovery: its log goes up again.
    assert calls.index("aws s3 cp runtime/loop.log s3://the-bucket/runs/20261127-1500/"
                       "loop.log") > order[-1]
    synced = (tmp_path / "bucket" / "runs" / "20261127-1500" / "loop.log").read_text()
    assert log.startswith(synced) and synced.endswith("(loop.log)\n")


def test_discovery_state_written_into_the_bucket_is_allowed_by_its_policy() -> None:
    policy = (pathlib.Path(__file__).parents[1] / "infra" / "aws" / "main.tf").read_text()
    for _, prefix in sr.DISCOVERY_DIRS:
        top = prefix.split("/", 1)[0]
        assert f'"${{aws_s3_bucket.artifacts.arn}}/{top}/*"' in policy, prefix


@pytest.mark.parametrize("says", [
    "[loop] stopped after 1 cycle(s): interrupted (Ctrl-C, SIGTERM or a closed terminal); x",
    "[loop] crashed: RuntimeError",
    "[sis] HOLDING the loop",
])
def test_discovery_runs_only_after_a_clean_loop_exit(tmp_path: pathlib.Path, says: str) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True, extra={"FAKE_LOOP_SAYS": says})
    assert "the loop did not end cleanly; skipped" in log, log
    assert "sis.research run" not in calls


def test_a_discovery_write_back_that_fails_pages(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_PUT_DENIED": "discovery/state",
                                       "SIS_NOTIFY_SNS_TOPIC_ARN": "arn:aws:sns:x:1:t"})
    assert code == 0, log
    assert "could not write discovery/state/ back" in log
    assert "sns publish" in calls and "sensor discovery could not keep its state" in calls


def test_a_failing_discovery_step_never_ends_the_run(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_RESEARCH_EXIT": "3"})
    assert code == 0, log
    assert "sis.research failed; the rest goes on" in log
    assert "python -m sis.scout run" in calls
    assert f"[scheduled] {RUN} exit 0" in log


def test_adoption_only_stages_on_the_box(tmp_path: pathlib.Path) -> None:
    # OMNI-349: the mode is passed each time, so nothing on the box sets it.
    script = sr.runner_script(_cfg(contract="ca_price_wholesale_dist", discovery=True))
    for verb in ("settle", "stage"):
        assert (f"python -m sis.adoption {verb} --policy-sensor-adoption human "
                "--contract ca_price_wholesale_dist") in script
    assert "contract_author" not in script and "auto_new_approved" not in script


def test_the_next_box_finds_the_staged_change(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True)
    assert code == 0, log
    kept = tmp_path / "bucket" / "discovery" / "staging" / "ca_price_wholesale" / "MANIFEST.json"
    first = kept.read_text()
    shutil.rmtree(home / "omnibase" / "runtime")     # a new box, from the tag
    code, log, calls = _run_box(tmp_path, home, discovery=True)
    assert code == 0, log
    assert "a column waits for a review" in log and kept.read_text() == first


def _staged_bucket(tmp_path: pathlib.Path) -> pathlib.Path:
    """A bucket in which an earlier run left a staged column."""
    _discovery_bucket(tmp_path)
    kept = tmp_path / "bucket" / "discovery"
    (kept / "staging" / "ca_price_wholesale").mkdir()
    (kept / "staging" / "ca_price_wholesale" / "MANIFEST.json").write_text("m")
    (kept / "state" / "adoptions.jsonl").write_text("staged\n")
    return kept


@pytest.mark.parametrize("ends", ["", "[loop] crashed: RuntimeError"])
def test_the_loop_sees_the_staged_column_and_its_verdict_is_kept(
        tmp_path: pathlib.Path, ends: str) -> None:
    # OMNI-367: kept however the loop ended, though discovery then is skipped.
    home, kept = _box(tmp_path, uploaded=None, indexed=None), _staged_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_STAGED_PASS": "1", "FAKE_LOOP_SAYS": ends})
    assert code == 0, log
    loop_at = calls.index("main.py")
    for prefix in ("staging", "state"):
        assert calls.index(f"aws s3 sync s3://the-bucket/discovery/{prefix}/") < loop_at
    assert (kept / "state" / "adoption_models" / "d1.py").read_text() == "held\n"
    assert (kept / "state" / "adoptions.jsonl").read_text() == "staged\npassed\n"
    assert ("sis.research run" in calls) is not bool(ends)


def test_a_staged_column_that_cannot_be_fetched_is_not_judged_or_overwritten(
        tmp_path: pathlib.Path) -> None:
    home, kept = _box(tmp_path, uploaded=None, indexed=None), _staged_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True, extra={
        "FAKE_SYNC_DENIED": "/discovery/state/", "FAKE_STAGED_PASS": "1"})
    assert code == 0, log
    assert "no column is judged this run" in log
    assert (kept / "staging" / "ca_price_wholesale" / "MANIFEST.json").read_text() == "m"
    assert not (kept / "state" / "adoption_models").exists()
    assert "aws s3 sync runtime/contract_staging/" not in calls


def test_a_verdict_that_cannot_be_kept_pages(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _staged_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True, extra={
        "FAKE_STAGED_PASS": "1", "FAKE_PUT_DENIED": "discovery/state",
        "SIS_NOTIFY_SNS_TOPIC_ARN": "arn:aws:sns:x:1:t"})
    assert code == 0, log
    assert "could not write discovery/state/ back after the loop" in log
    assert "sns publish" in calls


def test_a_failing_adoption_never_ends_the_run(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_ADOPTION_EXIT": "1"})
    assert code == 0, log
    assert "sis.adoption failed; the rest goes on" in log
    assert f"[scheduled] {RUN} exit 0" in log


def test_discovery_without_its_state_runs_nothing(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_SYNC_DENIED": "/discovery/state/"})
    assert code == 0, log
    assert "could not fetch discovery/state/" in log and "sis.research run" not in calls


def test_discovery_on_a_new_bucket_starts_from_empty(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    code, log, calls = _run_box(tmp_path, home, discovery=True)   # no discovery/ yet
    assert code == 0, log
    assert "sis.research run" in calls


def test_discovery_is_skipped_on_a_release_without_it(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    code, log, calls = _run_box(tmp_path, home, discovery=True,
                                extra={"FAKE_OLD_RELEASE": "1"})
    assert code == 0, log
    assert "not in this release; skipped" in log and "sis.research run" not in calls


# --- a Phase C contract on the box ---------------------------------------------

def test_the_distributional_contract_fetches_the_weeks_it_is_judged_on(
        tmp_path: pathlib.Path) -> None:
    # ca_price_wholesale_dist reads ca_price_wholesale's private index: the box
    # must fetch and check those weeks, or every cycle fails in the backtest.
    home = _box(tmp_path, uploaded=_EPISODES, indexed=_EPISODES)
    code, log, calls = _run_box(tmp_path, home, contract="ca_price_wholesale_dist")
    assert code == 0, log
    assert ("aws s3 sync s3://the-bucket/specs/ca_price_wholesale/private/ "
            "specs/ca_price_wholesale/private/") in calls
    assert "2 episode(s) fetched and checked against private.json" in log
    assert "main.py --contract ca_price_wholesale_dist" in calls


def test_the_private_spec_table_matches_the_contracts() -> None:
    # The driver imports no engine code, so its table is written out; each
    # contract that reads a private index from another contract's folder is in it.
    from sis.contract import REGISTERED_CONTRACTS, FeatureContract

    for spec in REGISTERED_CONTRACTS:
        if not isinstance(spec, FeatureContract) or not spec.backtests:
            continue
        folders = {pathlib.PurePosixPath(bt.fixture).parts[1] for bt in spec.backtests}
        if folders == {spec.name}:
            assert spec.name not in sr.PRIVATE_SPEC
        else:
            assert folders == {sr.PRIVATE_SPEC[spec.name]}, spec.name


def test_a_first_build_runs_without_the_model_error_trigger() -> None:
    # Nothing is merged for a new contract, so the model-error trigger would
    # start nothing; --trigger repeat builds it, bounded by the cycles and brakes.
    built = sr.runner_script(_cfg(contract="ca_price_wholesale_dist", trigger="repeat"))
    assert "--loop --loop-max-cycles 10 --loop-trigger repeat 2>&1" in built
    assert "model-error" not in built.split("main.py", 1)[1].split("\n", 1)[0]
    watched = sr.runner_script(_cfg(contract="ca_price_wholesale_dist"))
    assert "--loop-trigger model-error --loop-stop-when-idle true" in watched
    with pytest.raises(ValueError, match="trigger"):
        _cfg(trigger="always")


def test_a_run_may_ask_for_several_candidates_at_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # OMNI-354. One is the default, and nothing about such a run changes: a
    # release from before the flag would refuse it.
    assert "parallel" not in sr.runner_script(_cfg())
    assert "--parallel" not in sr.box_options(_cfg())
    two = _cfg(parallel=2)
    assert "--loop-parallel-candidates 2 2>&1" in sr.runner_script(two)
    assert "--parallel=2" in sr.box_options(two)
    for wrong in (0, 5):
        with pytest.raises(ValueError, match="parallel"):
            _cfg(parallel=wrong)
    assert sr.main(["run", "--contract", "roman", "--parallel", "2", "--dry-run"]) == 0
    assert "--loop-parallel-candidates 2" in capsys.readouterr().out


def test_the_trigger_flag_reaches_the_box(capsys: pytest.CaptureFixture[str]) -> None:
    assert sr.main(["run", "--contract", "ca_price_wholesale_dist", "--trigger", "repeat",
                    "--dry-run"]) == 0
    assert "--loop-trigger repeat" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        sr.main(["run", "--contract", "roman", "--trigger", "always", "--dry-run"])


def test_each_discovery_step_runs_under_the_time_left() -> None:
    script = sr.runner_script(_cfg(discovery=True, discovery_minutes=20))
    assert "local until=$((SECONDS + 1200))" in script
    assert script.count('timeout -k 30 "$left" poetry run python -m sis.') == 6
    assert "ran out of time; the rest goes on" in script and "out of time;" in script


def test_a_discovery_step_that_times_out_never_ends_the_run(tmp_path: pathlib.Path) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _discovery_bucket(tmp_path)
    tools = tmp_path / "bin"
    (tools / "timeout").write_text('#!/bin/bash\n'
                                   'case "$*" in *sis.research*) exit 124 ;; esac\n'
                                   'shift 3; exec "$@"\n')
    (tools / "timeout").chmod(0o755)
    code, log, calls = _run_box(tmp_path, home, discovery=True)
    assert code == 0, log
    assert "sis.research ran out of time; the rest goes on" in log
    assert "python -m sis.scout run" in calls and f"[scheduled] {RUN} exit 0" in log


def test_discovery_needs_the_search_key_whatever_the_proposer() -> None:
    cfg = _cfg(proposer_provider="gemini", discovery=True)
    assert cfg.providers == ("gemini", "anthropic")
    assert _cfg(proposer_provider="gemini").providers == ("gemini",)


def test_the_limit_must_leave_the_loop_time_before_discovery() -> None:
    with pytest.raises(SystemExit):
        sr.main(["run", "--contract", "roman", "--discovery", "--limit-minutes", "40",
                 "--dry-run"])


def test_redraft_rejects_sibling_contract_locally_before_aws(
        capsys: pytest.CaptureFixture[str]) -> None:
    # OMNI-375 (M68): --redraft ca_price_wholesale_dist fails locally with a hint
    # naming ca_price_wholesale instead of booting an ephemeral EC2 box first.
    import importlib.util

    from sis.paths import PROJECT_ROOT

    spec = importlib.util.spec_from_file_location(
        "build_fixture_check", PROJECT_ROOT / "scripts" / "build_fixture.py")
    assert spec is not None and spec.loader is not None
    bf = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bf
    try:
        spec.loader.exec_module(bf)
    finally:
        sys.modules.pop(spec.name, None)
    assert set(sr.ROTATABLE_FIXTURES) == {k for k, v in bf.FIXTURES.items() if v.private}

    with pytest.raises(SystemExit) as raised:
        sr.main(["run", "--contract", "ca_price_wholesale_dist", "--box", "ephemeral",
                 "--redraft", "ca_price_wholesale_dist", "--dry-run"])
    assert raised.value.code == 2
    assert "ca_price_wholesale" in capsys.readouterr().err


def test_discovery_staging_syncs_with_delete_and_trace_fetches_adopted_traces() -> None:
    # OMNI-377 (M70) & OMNI-378 (M71).
    script = sr.runner_script(_cfg(discovery=True))
    # Adopted discovered/text traces are fetched before capture_sensor.py scores.
    call_at = script.index("  capture_trace\n")
    assert script.index("discovery/traces/discovered") < call_at
    assert script.index("discovery/traces/text") < call_at
    # Dropped staged columns are removed from S3 via --delete, while append-only
    # state/traces are synced without --delete.
    assert ('aws s3 sync runtime/contract_staging/ "s3://$ARTIFACTS_BUCKET/discovery/staging/" \\\n'
            '      --delete --only-show-errors') in script
    assert ('aws s3 sync runtime/discovery/ "s3://$ARTIFACTS_BUCKET/discovery/state/" \\\n'
            '      --only-show-errors') in script


def _approve(home: pathlib.Path, sources: str) -> None:
    path = home / "omnibase" / sr.APPROVED_SOURCES
    path.write_text(json.dumps({"sources": json.loads(sources)}))


def test_a_week_is_not_scored_without_an_approved_sources_traces(tmp_path: pathlib.Path) -> None:
    # OMNI-391 (L116): the failed fetch was silent and the week was scored anyway.
    from sis.paths import PROJECT_ROOT
    from sis.sensor_sources import APPROVED_SOURCES

    assert PROJECT_ROOT / sr.APPROVED_SOURCES == APPROVED_SOURCES
    home = _box(tmp_path, uploaded=None, indexed=None)
    trace = _seed(tmp_path)
    _approve(home, '[{"id": "x"}]')
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SYNC_DENIED": "discovery/traces/text"})
    assert code == 0, log
    assert "could not fetch discovery/traces/text/" in log and "AccessDenied" in log
    assert "capture_sensor.py --contract roman --no-score" in calls
    assert "score_capture.py" not in calls
    # EIA's own capture still ran and was kept.
    assert trace.read_bytes().count(b"\n") == 4


@pytest.mark.parametrize("sources, denied", [
    ('[{"id": "x"}]', ""),                   # fetched; nothing under the prefix yet
    ("[]", "discovery/traces"),              # no approved source: nothing to fetch
], ids=["empty-prefix", "none-approved"])
def test_a_week_is_scored_when_no_approved_trace_is_missing(
        tmp_path: pathlib.Path, sources: str, denied: str) -> None:
    home = _box(tmp_path, uploaded=None, indexed=None)
    _seed(tmp_path)
    _approve(home, sources)
    code, log, calls = _run_box(tmp_path, home, contract="roman",
                                extra={**_TOPIC, "FAKE_SYNC_DENIED": denied})
    assert code == 0, log
    assert "--no-score" not in calls and "score_capture.py" in calls
    assert "could not fetch discovery" not in log
    assert ("discovery/traces/discovered/" in calls) is (sources != "[]")
