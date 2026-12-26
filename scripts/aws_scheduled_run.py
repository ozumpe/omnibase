"""scripts/aws_scheduled_run.py — one AWS test run, started and stopped by a task.

OMNI-168 (docs/AWS_RUN.md, "Scheduled runs"). The run box of OMNI-29 is
driven through AWS APIs only, so a scheduled task needs neither SSH nor the
SSM plugin: start the stopped instance, start the loop on it in tmux with
``ssm send-command``, watch ``runtime/loop.log``, stop the loop when it holds
for a PR, stops by itself or runs past a wall-clock limit, wait for its S3
sync, and stop the instance. The instance is stopped on every way out.

This script never handles the run's credentials: the box reads each LLM
provider's key from Secrets Manager with its instance role, inside the tmux session, as
in step 5a. Nothing here prints a secret, and none reaches SSM's output.

Nor can the caller's keys reach them (OMNI-249): under the runner policy they
start two SSM documents of the base stack and nothing else. ``<name>-launch-box``
builds the box from a release tag; ``<name>-box-step`` runs one named step of
the box's own copy of this script (``box start|tail|interrupt``). The keys hold
no shell and can launch nothing themselves. Where the documents can't be seen
(an older base stack or runner policy), the run takes the old way: tofu and
``AWS-RunShellScript``. That way goes once the policy is swapped.

Two ways to have a box (``--box``):

- ``stopped`` (OMNI-168): a box a human built with ``infra/aws`` and left
  stopped. It is started for the run and stopped after. A box that is already
  running is refused, never touched: a human may be using it.
- ``ephemeral`` (OMNI-169): the run builds its own box through the launch
  document (the old way: ``tofu apply`` on ``infra/aws/box``, state in the
  artifacts bucket), waits for its bootstrap, and terminates it after, on every
  way out. The base it stands on
  (``infra/aws`` with ``create_instance = false``) stays human, so the secret
  keeps its value and the pager its confirmed subscription. Any box already
  carrying the Name tag is refused: the run never adopts a box it did not build.

Merging the loop's PR and the base stack's ``tofu apply`` stay human.

Usage:
    python scripts/aws_scheduled_run.py run --contract roman --box ephemeral
    python scripts/aws_scheduled_run.py run --contract X --box ephemeral --trigger repeat
    python scripts/aws_scheduled_run.py run --contract roman            # a stopped box
    python scripts/aws_scheduled_run.py run --contract sum_of_divisors --dry-run
    python scripts/aws_scheduled_run.py status

Decisions (what the log says, what to do next) are pure functions; the AWS
calls are in :class:`Box`.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import enum
import hashlib
import os
import pathlib
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Protocol

DEFAULT_REGION = "us-east-1"
DEFAULT_NAME = "sis-first-run"  # infra/aws variables.tf name_prefix, the instance's Name tag
DEFAULT_SECRET_ID = "sis/first-run/credentials"  # infra/aws variables.tf secret_name
TMUX_SESSION = "sis"
RUNNER_PATH = "/home/ubuntu/sis-scheduled-run.sh"
LOG_PATH = "/home/ubuntu/omnibase/runtime/loop.log"

BOX_STACK = pathlib.Path(__file__).resolve().parent.parent / "infra" / "aws" / "box"
STATE_KEY = "tofu/box.tfstate"

# The one OpenTofu a run downloads, checked against its release's SHA256SUMS
# (1.10 is the first with S3's own state lock, ``use_lockfile``).
TOFU_VERSION = "1.10.6"
TOFU_SHA256 = {
    "amd64": "15b7bed76420b50da3e121769c43341df8cd57d751ca14e6dbe9c850124c6dac",
    "arm64": "a32f653d686a8cad9b9be82101eb5b5e834fbfa8d095842fa1820c5d27fad967",
}

# Every value that reaches a shell line is checked against one of these first.
_CONTRACT = re.compile(r"^[a-z_][a-z0-9_]{0,63}$")
_RUN_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
_SECRET_ID = re.compile(r"^[A-Za-z0-9/_+=.@-]{1,512}$")
# ...and every value that reaches a tofu -var.
_RELEASE_TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
_GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")
# The LLM providers a run may use, each with the variable its key is exported
# as. sis.llm.KEY_ENV, written out: the box runs a release tag (OMNI-293); a
# test holds the two equal.
LLM_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
               "openai": "OPENAI_API_KEY"}

# A contract judged on another contract's private weeks, by the folder that
# holds them: sis.contract's index paths, written out (the driver imports no
# engine code); a test holds the two equal.
PRIVATE_SPEC = {"ca_price_wholesale_dist": "ca_price_wholesale"}
# What starts a cycle on the box (main.py --loop-trigger). model-error watches
# a merged model's scored errors (OMNI-242); repeat builds one that has
# nothing merged yet, such as a new contract's first build.
TRIGGERS = ("model-error", "repeat")

# SSM keeps 24,000 characters of a command's output; stay under it: the
# status lines (at most 300 characters each) and the tail together.
_TAIL_BYTES = 20_000
_STATUS_CHARS = 300

# The lines read_log decides on. A tail alone loses them once the run's part
# of the log passes _TAIL_BYTES (M35, OMNI-171), so the last of each kind is
# printed apart from the tail, wherever it is.
_SYNCED = "[sis] artifacts synced to"
_CRASHED = "[loop] crashed:"
_STOPPED = "[loop] stopped after"
_HOLDING = "[sis] HOLDING"
_INTERRUPTED = "interrupted (Ctrl-C, SIGTERM or a closed terminal)"
# Between the status lines and the tail in tail_commands' output.
TAIL_SEPARATOR = "----- SIS_TAIL -----"


# Sensor discovery's whole time after the loop (OMNI-321): --limit-minutes
# must cover the loop and this.
DEFAULT_DISCOVERY_MINUTES = 30
# What a discovery step needs at least to be worth starting.
_DISCOVERY_STEP_FLOOR_S = 60


@dataclasses.dataclass(frozen=True)
class RunConfig:
    """What one run does, all of it checked before anything starts."""

    contract: str
    run_id: str
    max_cycles: int = 10
    budget_usd: float = 2.50
    breaker_threshold: int | None = None
    secret_id: str = DEFAULT_SECRET_ID
    # Who proposes and who reviews (OMNI-293): proposer.llm_* and
    # reviewer.llm_*; None leaves the key at its default on the box.
    proposer_provider: str = "anthropic"
    proposer_model: str | None = None
    reviewer_provider: str | None = None
    reviewer_model: str | None = None
    # Sensor discovery after the loop (OMNI-321): off unless asked for, and
    # never longer than discovery_minutes in all.
    discovery: bool = False
    discovery_minutes: int = DEFAULT_DISCOVERY_MINUTES
    # What starts a cycle (TRIGGERS).
    trigger: str = "model-error"

    @property
    def providers(self) -> tuple[str, ...]:
        """The providers whose keys the run needs, the proposer's first.

        Discovery's web search is Anthropic's, whatever the proposer is.
        """
        roles: tuple[str, ...] = (self.proposer_provider,
                                  self.reviewer_provider or self.proposer_provider)
        if self.discovery:
            roles += ("anthropic",)
        return tuple(dict.fromkeys(roles))

    def __post_init__(self) -> None:
        if not _CONTRACT.match(self.contract):
            raise ValueError(f"contract {self.contract!r} is not a contract name")
        if not _RUN_ID.match(self.run_id):
            raise ValueError(f"run id {self.run_id!r} is not YYYYMMDDTHHMMSSZ")
        if not _SECRET_ID.match(self.secret_id):
            raise ValueError(f"secret id {self.secret_id!r} is not a Secrets Manager name")
        if not 5 <= self.discovery_minutes <= 120:
            raise ValueError("discovery_minutes must be between 5 and 120")
        if self.trigger not in TRIGGERS:
            raise ValueError(f"trigger {self.trigger!r} is not one of {', '.join(TRIGGERS)}")
        if not 1 <= self.max_cycles <= 100:
            raise ValueError("max_cycles must be between 1 and 100")
        if not 0 < self.budget_usd <= 10:
            raise ValueError("budget_usd must be above 0 and at most 10")
        if self.breaker_threshold is not None and not 1 <= self.breaker_threshold <= 20:
            raise ValueError("breaker_threshold must be between 1 and 20")
        for role, provider in (("proposer", self.proposer_provider),
                               ("reviewer", self.reviewer_provider)):
            if provider is not None and provider not in LLM_KEY_ENV:
                raise ValueError(f"{role} provider {provider!r} is not one of "
                                 f"{', '.join(sorted(LLM_KEY_ENV))}")
        for role, model in (("proposer", self.proposer_model),
                            ("reviewer", self.reviewer_model)):
            if model is not None and not _MODEL.match(model):
                raise ValueError(f"{role} model {model!r} is not a model id")


def run_id_now(now: float | None = None) -> str:
    """A run id from the UTC time, the marker that finds this run in the log."""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def start_marker(run_id: str) -> str:
    return f"[scheduled] {run_id} start"


def exit_marker(run_id: str) -> str:
    return f"[scheduled] {run_id} exit"


# --------------------------------------------------------------------------
# Box-side shell (pure): the box runs a release tag, so nothing here may rely
# on a script that is newer than the box. Each is sent inline.
# --------------------------------------------------------------------------

def private_fixture_lines(contract: str, end: str) -> str:
    """Shell that fetches *contract*'s private fixtures and checks them (OMNI-177, L62).

    A contract whose fixture is licensed keeps its episodes out of git, in
    the artifacts bucket under ``specs/<contract>/private/`` (OMNI-163); a box
    cloned from a tag has only the committed ``private.json``. Without the
    files every cycle would fail in the backtest gate as a ``harness:`` fault,
    counted in full and paged. So when the index is committed, the files are
    synced from the bucket and each is checked against its sha256 in the index
    before anything is spent; a failure ends the run with *end*. The messages
    name files and digests only, never a value from them. A contract with no
    private index does nothing here. A contract judged on another's weeks
    (:data:`PRIVATE_SPEC`) fetches that one's.
    """
    if not _CONTRACT.match(contract):
        raise ValueError(f"contract {contract!r} is not a contract name")
    spec = f"specs/{PRIVATE_SPEC.get(contract, contract)}"
    digests = ('.episodes[] | "\\(.fixture_sha256)  \\(.fixture)", '
               '"\\(.expect_sha256)  \\(.expect)"')
    return f"""if [ -f {spec}/private.json ]; then
  refuse() {{
    echo "[scheduled] $1; nothing was spent" | tee -a "$log"
    echo "{end} 1" | tee -a "$log"; exit 1
  }}
  [ -n "${{ARTIFACTS_BUCKET:-}}" ] \\
    || refuse "{spec}/private.json is committed, but ARTIFACTS_BUCKET is not set"
  aws s3 sync "s3://$ARTIFACTS_BUCKET/{spec}/private/" {spec}/private/ \\
      --only-show-errors 2>"$HOME/.sis-private.err" \\
    || refuse "could not fetch {spec}/private/ from the artifacts bucket: \\
$(tr '\\n' ' ' < "$HOME/.sis-private.err" | tail -c 400)"
  (cd {spec} && jq -r '{digests}' private.json \\
      | sha256sum --check --strict --quiet) >"$HOME/.sis-private.err" 2>&1 \\
    || refuse "{spec}/private/ does not match private.json: \\
$(head -n 5 "$HOME/.sis-private.err" | tr '\\n' ' ' | tail -c 400)"
  episodes=$(jq '.episodes | length' {spec}/private.json)
  echo "[scheduled] {spec}/private/: $episodes episode(s) fetched and checked" \\
    "against private.json" | tee -a "$log"
fi
"""


def history_lines(end: str) -> str:
    """Shell that fetches earlier runs' episodic logs into ``runtime/history/`` (OMNI-207).

    The holdout budget counts every judgement a held-out fixture has given,
    across runs, from the episodic records (``sis.holdout``). A new box starts
    with an empty log, so without this each weekly run would count from zero
    and the budget would never stop anything. Every ``runs/<run>/episodic.jsonl``
    the artifact sync uploaded (OMNI-140) is fetched, and nothing else; below
    ``runtime/``, so the sync never uploads them again. Fails closed: a box
    that cannot read them could count too few, so the run ends with *end*
    before anything is spent. Without ARTIFACTS_BUCKET (not an AWS box) it does
    nothing.
    """
    return f"""if [ -n "${{ARTIFACTS_BUCKET:-}}" ]; then
  mkdir -p runtime/history
  if ! aws s3 sync "s3://$ARTIFACTS_BUCKET/runs/" runtime/history/ --exclude '*' \\
      --include '*/episodic.jsonl' --only-show-errors 2>"$HOME/.sis-history.err"; then
    why=$(tr '\\n' ' ' < "$HOME/.sis-history.err" | tail -c 400)
    echo "[scheduled] could not fetch earlier runs' episodic logs for the holdout" \\
      "budget: $why; nothing was spent" | tee -a "$log"
    echo "{end} 1" | tee -a "$log"; exit 1
  fi
  echo "[scheduled] runtime/history/: $(find runtime/history -name episodic.jsonl | wc -l)" \\
    "earlier run log(s) fetched for the holdout budget" | tee -a "$log"
fi
"""


# Where the canonical EIA trace lives once captures are scheduled (OMNI-214).
TRACE_KEY = "traces/eia.jsonl"
TRACE_PATH = "runtime/sensor_traces/eia.jsonl"

# Whose scoreboard the landing page shows (scripts/export_site_data.py). Its
# merged predictor is scored every week, whichever contract the run is for.
SITE_CONTRACT = "ca_price_wholesale"

# Reads the trace back through the door after a capture; inline, because the
# box runs a release tag and this must not need a script newer than it.
_READ_BACK = ("from sis import sensor_trace; from sis.adapters_real import EIA_RULES, EIA_TRACE; "
              "r, a = sensor_trace.read_back(sensor_trace.load(EIA_TRACE), EIA_RULES); "
              "print(len(r), 'readings and', len(a), 'stated absences read back')")

# Where the canonical scored error series lives (OMNI-232). Fetched to the
# jsonl store's own file, never into runtime/history/: holdout.history_events
# reads every episodic*.jsonl there as cycle records.
SERIES_KEY = "series/episodic_scored.jsonl"
SERIES_PATH = "runtime/episodic_scored.jsonl"

# Reads every row of the series back as a ScoredWeek (unknown keys dropped, as
# the store does) and prints the count only: the rows hold licensed actuals.
# Unlike the store's own reader it refuses a torn line, so a damaged file is
# never written back. Inline for the same reason as _READ_BACK.
_SERIES_READ_BACK = (
    "import dataclasses, json, pathlib; from sis.episodic import ScoredWeek; "
    "names = {f.name for f in dataclasses.fields(ScoredWeek)}; "
    f"lines = [x for x in pathlib.Path('{SERIES_PATH}').read_text(encoding='utf-8')"
    ".splitlines() if x.strip()]; "
    "[ScoredWeek(**{k: v for k, v in json.loads(x).items() if k in names}) for x in lines]; "
    "print(len(lines))")


def trace_lines(run_id: str, contract: str) -> str:
    """Shell that captures EIA's week into the bucket's trace (OMNI-214). Never ends the run.

    The canonical trace lives in the artifacts bucket under :data:`TRACE_KEY`
    and holds the licensed LA spot series, so it never leaves the bucket and
    the box: the log gets counts only. The trace is fetched with its ETag,
    ``scripts/capture_sensor.py`` appends the week (and, from the release that
    has OMNI-198, scores it: the deployed predictor of *contract* if it
    forecasts, else of the twin, OMNI-230), the trace is read back through the door, and it
    is written back only if the bucket still holds the version that was read
    (``--if-match``), so two writers cannot interleave. Any failure leaves the
    bucket's trace as it was, says why in the log and pages through the SNS
    topic: the loop's run goes on, since its contract judges on its own
    fixtures. Without ARTIFACTS_BUCKET (not an AWS box) it does nothing.

    The scored error series the capture appends to (OMNI-232) is kept the same
    way under :data:`SERIES_KEY`: fetched with its ETag before the capture, so
    a new box scores only new weeks and revisions and the model-error trigger
    judges the whole history; read back row by row; written back only if it
    grew and the bucket still holds what was read, or created with
    ``--if-none-match`` on the first run. A series that cannot be fetched is
    never written back (this box's rows alone would replace the history), and
    any failure pages and leaves the bucket's copy as it was. The landing
    page's own contract (:data:`SITE_CONTRACT`) is scored too when the run is
    for another, or its scoreboard would stand still (OMNI-348).
    """
    if not _RUN_ID.match(run_id):
        raise ValueError(f"run id {run_id!r} is not YYYYMMDDTHHMMSSZ")
    if not _CONTRACT.match(contract):
        raise ValueError(f"contract {contract!r} is not a contract name")
    also = "" if contract == SITE_CONTRACT else f"""
  if ! poetry run python scripts/score_capture.py --contract {SITE_CONTRACT} 2>&1 \\
      | sed -u 's/^/[capture] /' | tee -a "$log"; then
    echo "[scheduled] scored series: {SITE_CONTRACT} was not scored; the landing page's" \\
      "scoreboard misses this week" | tee -a "$log"
  fi"""
    return f"""if [ -n "${{ARTIFACTS_BUCKET:-}}" ]; then
  capture_failed() {{
    echo "[scheduled] sensor capture: $1; the bucket's trace is unchanged" | tee -a "$log"
    if [ -n "${{SIS_NOTIFY_SNS_TOPIC_ARN:-}}" ]; then
      aws sns publish --topic-arn "$SIS_NOTIFY_SNS_TOPIC_ARN" \\
          --subject "sis: the weekly EIA capture failed" \\
          --message "Run {run_id}: $1. The loop's run goes on." >/dev/null 2>&1 \\
        || echo "[scheduled] sensor capture: the page could not be sent" | tee -a "$log"
    fi
  }}
  capture_trace() {{
    local err="$HOME/.sis-trace.err" etag before code
    mkdir -p "$(dirname {TRACE_PATH})"
    if ! etag=$(aws s3api head-object --bucket "$ARTIFACTS_BUCKET" --key {TRACE_KEY} \\
        --query ETag --output text 2>"$err"); then
      if grep -qE "Not Found|404" "$err"; then
        capture_failed "no trace at s3://$ARTIFACTS_BUCKET/{TRACE_KEY} yet: \\
seed it once from the canonical trace (docs/SENSOR_RUNBOOK.md)"
      else
        capture_failed "could not read the bucket's trace: $(tr '\\n' ' ' < "$err" | tail -c 300)"
      fi
      return 0
    fi
    if ! aws s3api get-object --bucket "$ARTIFACTS_BUCKET" --key {TRACE_KEY} \\
        --if-match "$etag" {TRACE_PATH} >/dev/null 2>"$err"; then
      capture_failed "could not fetch the trace: $(tr '\\n' ' ' < "$err" | tail -c 300)"
      return 0
    fi
    before=$(wc -l < {TRACE_PATH})
    poetry run python scripts/capture_sensor.py --contract {contract} 2>&1 \\
      | sed -u 's/^/[capture] /' | tee -a "$log"
    code=${{PIPESTATUS[0]}}
    if ! poetry run python -c "{_READ_BACK}" >"$err" 2>&1; then
      capture_failed "the trace does not read back after the capture: \\
$(tail -n 1 "$err" | tail -c 300)"
      return 0
    fi
    echo "[scheduled] sensor capture: $(cat "$err")" | tee -a "$log"
    if [ "$(wc -l < {TRACE_PATH})" -le "$before" ]; then
      capture_failed "capture_sensor.py (exit $code) appended nothing"
      return 0
    fi
    if ! aws s3api put-object --bucket "$ARTIFACTS_BUCKET" --key {TRACE_KEY} \\
        --body {TRACE_PATH} --if-match "$etag" >/dev/null 2>"$err"; then
      capture_failed "could not write the trace back (changed in the bucket since it was read?): \\
$(tr '\\n' ' ' < "$err" | tail -c 300)"
      return 0
    fi
    echo "[scheduled] sensor capture: $before -> $(wc -l < {TRACE_PATH}) trace lines," \\
      "written back to the bucket" | tee -a "$log"
    if [ "$code" -ne 0 ]; then
      capture_failed "capture_sensor.py exited $code (what it accepted was kept and written back)"
    fi
  }}
  series_failed() {{
    echo "[scheduled] scored series: $1; the bucket's series is unchanged" | tee -a "$log"
    if [ -n "${{SIS_NOTIFY_SNS_TOPIC_ARN:-}}" ]; then
      aws sns publish --topic-arn "$SIS_NOTIFY_SNS_TOPIC_ARN" \\
          --subject "sis: the scored error series was not kept" \\
          --message "Run {run_id}: $1. The loop's run goes on." >/dev/null 2>&1 \\
        || echo "[scheduled] scored series: the page could not be sent" | tee -a "$log"
    fi
  }}
  series_etag="" series_before=0 series_kept=0
  fetch_series() {{
    local err="$HOME/.sis-series.err"
    mkdir -p "$(dirname {SERIES_PATH})"
    if ! series_etag=$(aws s3api head-object --bucket "$ARTIFACTS_BUCKET" --key {SERIES_KEY} \\
        --query ETag --output text 2>"$err"); then
      series_etag=""
      if grep -qE "Not Found|404" "$err"; then
        series_kept=1
        echo "[scheduled] scored series: none at s3://$ARTIFACTS_BUCKET/{SERIES_KEY} yet;" \\
          "this run's scoring seeds it" | tee -a "$log"
      else
        series_failed "could not read the bucket's series: \\
$(tr '\\n' ' ' < "$err" | tail -c 300); the model-error trigger sees only this box's scored weeks"
      fi
      return 0
    fi
    if ! aws s3api get-object --bucket "$ARTIFACTS_BUCKET" --key {SERIES_KEY} \\
        --if-match "$series_etag" {SERIES_PATH} >/dev/null 2>"$err"; then
      series_failed "could not fetch the series: $(tr '\\n' ' ' < "$err" | tail -c 300); \\
the model-error trigger sees only this box's scored weeks"
      return 0
    fi
    if ! series_before=$(poetry run python -c "{_SERIES_READ_BACK}" 2>"$err"); then
      series_failed "the bucket's series does not read back: $(tail -n 1 "$err" | tail -c 300)"
      return 0
    fi
    series_kept=1
    echo "[scheduled] scored series: $series_before row(s) fetched from the bucket" | tee -a "$log"
  }}
  keep_series() {{
    local err="$HOME/.sis-series.err" after
    [ "$series_kept" = 1 ] || return 0
    if [ ! -f {SERIES_PATH} ]; then
      echo "[scheduled] scored series: nothing scored" | tee -a "$log"; return 0
    fi
    if ! after=$(poetry run python -c "{_SERIES_READ_BACK}" 2>"$err"); then
      series_failed "the series does not read back after the capture: \\
$(tail -n 1 "$err" | tail -c 300)"
      return 0
    fi
    if [ "$after" -lt "$series_before" ]; then
      series_failed "the series shrank from $series_before to $after row(s)"
      return 0
    fi
    if [ "$after" -eq "$series_before" ]; then
      echo "[scheduled] scored series: no new row(s), $after kept" | tee -a "$log"
      return 0
    fi
    if [ -n "$series_etag" ]; then
      set -- --if-match "$series_etag"
    else
      set -- --if-none-match '*'
    fi
    if ! aws s3api put-object --bucket "$ARTIFACTS_BUCKET" --key {SERIES_KEY} \\
        --body {SERIES_PATH} "$@" >/dev/null 2>"$err"; then
      series_failed "could not write the series back (changed in the bucket since it was read?): \\
$(tr '\\n' ' ' < "$err" | tail -c 300)"
      return 0
    fi
    echo "[scheduled] scored series: $series_before -> $after row(s), written back to the bucket" \\
      | tee -a "$log"
  }}
  fetch_series
  # What the bucket's series held is earlier runs' rows (OMNI-251).
  poetry run python -m sis.artifact_sync mark {SERIES_PATH.rsplit("/", 1)[-1]} >/dev/null 2>&1 \\
    || echo "[scheduled] scored series: its fetched rows are not marked as earlier runs'" \\
      | tee -a "$log"
  capture_trace{also}
  keep_series
fi
"""


# Sensor discovery's state, kept in the bucket between ephemeral boxes
# (OMNI-321): the worklist, the researched and read ledgers, the ranked
# candidates and the discovered sources' traces. Local dir -> bucket prefix.
DISCOVERY_DIRS = (("runtime/discovery", "discovery/state"),
                  ("runtime/sensor_traces/discovered", "discovery/traces/discovered"),
                  ("runtime/sensor_traces/text", "discovery/traces/text"))
_DISCOVERY_MODULES = "import sis.research, sis.scout, sis.text_signals"
# In order: text signals before the scout, which ranks their flags too.
DISCOVERY_STEPS = (("sis.discovery", "worklist", "worklist"),
                   ("sis.research", "run", "research"),
                   ("sis.text_signals", "run", "text"),
                   ("sis.scout", "run", "scout"))
# What discovery adds to after the loop's last sync: the log, the spend and its
# own model calls.
_RESYNCED = ("loop.log", "episodic.jsonl", "episodic_state.json", "llm_calls.jsonl")


def discovery_lines(contract: str, run_id: str,
                    minutes: int = DEFAULT_DISCOVERY_MINUTES) -> str:
    """Shell for sensor discovery after the loop (OMNI-321). Never ends the run.

    Runs only after a clean loop exit: code 0, and no crash, interrupt
    (SIGTERM, Ctrl-C, the run's time limit) or HOLDING line since the run's
    start marker, so a box being taken down never starts paid research.
    Worklist, research, text signals and scout run in that order on the
    contract (the scout ranks the text flags too), each one's failure a log
    line, never the run's. Their state is fetched from the bucket first and
    written back after, so a new box neither re-proposes a source nor pays
    twice for a document. If the state cannot be fetched, nothing runs: this
    box alone would start from empty. A failed write-back pages. The log and
    the spend state are synced to the run's folder again afterwards, since
    the loop's own last sync came before discovery. Spend comes out of the
    run's hard cap after the loop, so research and text signals run only
    with what the loop left. A release without the modules skips the step.
    All the steps share *minutes*: each runs under ``timeout`` with what is
    left (killed 30 s after its TERM), and one that would start with less
    than a minute is skipped, so a slow server can't hold the run past its
    limit and cost it its exit marker.
    """
    if not _CONTRACT.match(contract):
        raise ValueError(f"contract {contract!r} is not a contract name")
    if not _RUN_ID.match(run_id):
        raise ValueError(f"run id {run_id!r} is not YYYYMMDDTHHMMSSZ")
    fetch = "".join(f"""    mkdir -p {local}
    if ! aws s3 sync "s3://$ARTIFACTS_BUCKET/{prefix}/" {local}/ --only-show-errors \\
        2>"$err"; then
      echo "[scheduled] sensor discovery: could not fetch {prefix}/: \\
$(tr '\\n' ' ' < "$err" | tail -c 300); skipped" | tee -a "$log"
      return 0
    fi
""" for local, prefix in DISCOVERY_DIRS)
    keep = "".join(f"""  if ! aws s3 sync {local}/ "s3://$ARTIFACTS_BUCKET/{prefix}/" \\
      --only-show-errors 2>"$err"; then
    discovery_page "could not write {prefix}/ back: $(tr '\\n' ' ' < "$err" | tail -c 300)"
  fi
""" for local, prefix in DISCOVERY_DIRS)
    steps = "".join(f"""  left=$((until - SECONDS))
  if [ "$left" -lt {_DISCOVERY_STEP_FLOOR_S} ]; then
    echo "[scheduled] sensor discovery: out of time; {module} skipped" | tee -a "$log"
  else
    timeout -k 30 "$left" poetry run python -m {module} {command} --contract {contract} 2>&1 \\
      | sed -u 's/^/[{tag}] /' | tee -a "$log"
    status=${{PIPESTATUS[0]}}
    if [ "$status" -eq 124 ] || [ "$status" -eq 137 ]; then
      echo "[scheduled] sensor discovery: {module} ran out of time; the rest goes on" \\
        | tee -a "$log"
    elif [ "$status" -ne 0 ]; then
      echo "[scheduled] sensor discovery: {module} failed; the rest goes on" | tee -a "$log"
    fi
  fi
""" for module, command, tag in DISCOVERY_STEPS)
    unclean = "|".join(re.escape(m) for m in (_CRASHED, _INTERRUPTED, _HOLDING))
    resync = " ".join(_RESYNCED)
    return f"""discovery_page() {{
  echo "[scheduled] sensor discovery: $1" | tee -a "$log"
  if [ -n "${{SIS_NOTIFY_SNS_TOPIC_ARN:-}}" ]; then
    aws sns publish --topic-arn "$SIS_NOTIFY_SNS_TOPIC_ARN" \\
        --subject "sis: sensor discovery could not keep its state" \\
        --message "Run {run_id}: $1. The next box may repeat work or pay twice." \\
        >/dev/null 2>&1 \\
      || echo "[scheduled] sensor discovery: the page could not be sent" | tee -a "$log"
  fi
}}
discover() {{
  local err="$HOME/.sis-discovery.err" dest f left status
  local until=$((SECONDS + {minutes * 60}))
  if [ -z "${{ARTIFACTS_BUCKET:-}}" ]; then
    echo "[scheduled] sensor discovery: no ARTIFACTS_BUCKET; skipped" | tee -a "$log"
    return 0
  fi
  if [ "$code" -ne 0 ]; then
    echo "[scheduled] sensor discovery: the loop ended with $code; skipped" | tee -a "$log"
    return 0
  fi
  if awk -v m='{start_marker(run_id)}' 'index($0, m) == 1 {{p = 1; next}} p' "$log" \\
      | grep -qE '{unclean}'; then
    echo "[scheduled] sensor discovery: the loop did not end cleanly; skipped" | tee -a "$log"
    return 0
  fi
  if ! poetry run python -c "{_DISCOVERY_MODULES}" >/dev/null 2>&1; then
    echo "[scheduled] sensor discovery: not in this release; skipped" | tee -a "$log"
    return 0
  fi
{fetch}{steps}{keep}  dest=$(awk -v m='{start_marker(run_id)}' -v s='{_SYNCED} ' \\
      'index($0, m) == 1 {{p = 1; next}} p && index($0, s) == 1 \\
       {{split(substr($0, length(s) + 1), w, " "); d = w[1]}} END {{print d}}' "$log")
  case "$dest" in
    "s3://$ARTIFACTS_BUCKET/runs/"*/) ;;
    *) echo "[scheduled] sensor discovery: the run's folder is unknown; log not re-synced" \\
         | tee -a "$log"; return 0 ;;
  esac
  for f in {resync}; do
    [ -f "runtime/$f" ] || continue
    aws s3 cp "runtime/$f" "$dest$f" --only-show-errors 2>"$err" \\
      || echo "[scheduled] sensor discovery: could not re-sync $f: \\
$(tr '\\n' ' ' < "$err" | tail -c 300)" | tee -a "$log"
  done
}}
discover
"""


def llm_lines(cfg: RunConfig, end: str) -> str:
    """Shell that picks the run's models and exports each one's key from ``$secret``.

    Every provider the run uses must have ``<provider>.api_key`` in the
    secret, or the run ends before any spend (OMNI-293). Only a key's last
    four characters reach the log.
    """
    chosen = [("SIS_LLM_PROVIDER", cfg.proposer_provider),
              ("SIS_LLM_MODEL", cfg.proposer_model),
              ("SIS_REVIEWER_LLM_PROVIDER", cfg.reviewer_provider),
              ("SIS_REVIEWER_LLM_MODEL", cfg.reviewer_model)]
    lines = "".join(f"export {name}={value}\n" for name, value in chosen if value is not None)
    for provider in cfg.providers:
        variable = LLM_KEY_ENV[provider]
        lines += f"""{variable}=$(printf '%s' "$secret" | jq -r .{provider}.api_key)
export {variable}
if [ -z "${variable}" ] || [ "${variable}" = null ]; then
  echo "[scheduled] no {provider} key in the secret ({provider}.api_key)" | tee -a "$log"
  echo "{end} 1" | tee -a "$log"; exit 1
fi
echo "[scheduled] {provider} key from the secret ends ...${{{variable}: -4}}" | tee -a "$log"
"""
    return lines


def runner_script(cfg: RunConfig) -> str:
    """The script tmux runs as ``ubuntu``: AWS_RUN.md steps 5a to 5c.

    The LLM keys are read inside it, so they are never on disk and never in
    SSM's output. ``check_connections.py --deep`` failing ends the run before
    any spend.
    """
    flags = f"--contract {cfg.contract}"
    if cfg.breaker_threshold is not None:
        flags += f" --brakes-breaker-threshold {cfg.breaker_threshold}"
    flags += f" --loop --loop-max-cycles {cfg.max_cycles}"
    if cfg.trigger == "model-error":
        # Phase B on the box (OMNI-242): a cycle starts only on a sustained model
        # error, and the run ends at the first tick that starts nothing.
        flags += " --loop-trigger model-error --loop-stop-when-idle true"
    else:
        # A first build: nothing is merged, so there are no errors to watch.
        # The loop builds until a step passes every gate (its PR then holds
        # the run), the breaker trips or the max cycles run out.
        flags += " --loop-trigger repeat"
    start, end = start_marker(cfg.run_id), exit_marker(cfg.run_id)
    fetch = (private_fixture_lines(cfg.contract, end) + history_lines(end)
             + trace_lines(cfg.run_id, cfg.contract))
    discovery = (discovery_lines(cfg.contract, cfg.run_id, cfg.discovery_minutes)
                 if cfg.discovery else "")
    return f"""#!/bin/bash
# Written by scripts/aws_scheduled_run.py (OMNI-168) for run {cfg.run_id}. No secrets.
set -o pipefail
cd ~/omnibase || exit 1
mkdir -p runtime
log=runtime/loop.log
# The run starts here, before the capture appends (OMNI-251): run.json counts
# from this mark. A release without the command leaves the loop's own start.
if poetry run python -m sis.artifact_sync mark >/dev/null 2>"$HOME/.sis-mark.err"; then
  marked="run start marked"
else
  marked="run start not marked ($(tail -n 1 "$HOME/.sis-mark.err" | tail -c 200));\
 run.json counts from the loop's start"
fi
echo "{start} $(date -u +%FT%TZ) $(git describe --tags --always --dirty)" | tee -a "$log"
echo "[scheduled] $marked" | tee -a "$log"
export SIS_ENV=aws SIS_ADAPTERS=real SIS_AWS_SECRET_ID={cfg.secret_id}
export SIS_SANDBOX=docker SIS_PROPOSER=claude
export SIS_BUDGET_USD={cfg.budget_usd:.2f}
{fetch}if ! secret=$(aws secretsmanager get-secret-value --secret-id {cfg.secret_id} \\
    --query SecretString --output text 2>"$HOME/.sis-secret.err"); then
  why=$(tr '\\n' ' ' < "$HOME/.sis-secret.err" | tail -c 400)
  echo "[scheduled] could not read the secret: $why" | tee -a "$log"
  echo "{end} 1" | tee -a "$log"; exit 1
fi
{llm_lines(cfg, end)}unset secret
if ! poetry run python scripts/check_connections.py --deep 2>&1 | sed -u 's/^/[check] /' \\
    | tee -a "$log"; then
  echo "[scheduled] check_connections failed; nothing was spent" | tee -a "$log"
  echo "{end} 1" | tee -a "$log"; exit 1
fi
poetry run python -u main.py {flags} 2>&1 | tee -i -a "$log"
code=$?
{discovery}echo "{end} $code" | tee -a "$log"
"""


def start_commands(cfg: RunConfig) -> list[str]:
    """``AWS-RunShellScript`` lines (run as root) that start the loop in tmux.

    Refuses, with ``SIS_REFUSED``, if a loop or the tmux session already
    exists: two loops would not share the spend cap (M28).
    """
    script = runner_script(cfg)
    return [
        "set -eu",
        "if pgrep -f 'python.*main.py' >/dev/null; then "
        "echo 'SIS_REFUSED: a loop is already running'; pgrep -af 'main.py'; exit 3; fi",
        f"if sudo -iu ubuntu tmux has-session -t {TMUX_SESSION} 2>/dev/null; then "
        f"echo 'SIS_REFUSED: tmux session {TMUX_SESSION} exists'; exit 3; fi",
        f"cat > {RUNNER_PATH} <<'SIS_RUNNER_EOF'\n{script}SIS_RUNNER_EOF",
        f"chown ubuntu:ubuntu {RUNNER_PATH} && chmod 700 {RUNNER_PATH}",
        f"sudo -iu ubuntu tmux new-session -d -s {TMUX_SESSION} 'bash -l {RUNNER_PATH}'",
        f"echo 'SIS_STARTED {cfg.run_id}'",
    ]


def tail_commands(run_id: str) -> list[str]:
    """Print this run's part of the log: its status lines, then its tail.

    The status lines are the start marker and the last line of each kind
    :func:`read_log` decides on, found anywhere after the marker; then
    :data:`TAIL_SEPARATOR`; then the last ``_TAIL_BYTES`` of the run's part.
    A tail alone dropped the marker once a run's log passed it, and the
    driver waited out its limit and grace for a loop that had stopped (M35).
    """
    if not _RUN_ID.match(run_id):
        raise ValueError(f"run id {run_id!r} is not YYYYMMDDTHHMMSSZ")
    kinds = [exit_marker(run_id), _STOPPED, _HOLDING, _SYNCED, _CRASHED]
    keys = "|".join(kinds)
    # index(), not a regex: the markers' brackets would need escaping.
    status = (f"awk -v m='{start_marker(run_id)}' -v ks='{keys}' "
              "'BEGIN {n = split(ks, k, \"|\")} "
              f"index($0, m) == 1 {{p = 1; print substr($0, 1, {_STATUS_CHARS}); next}} "
              "p {for (i = 1; i <= n; i++) if (index($0, k[i])) last[i] = $0} "
              f"END {{for (i = 1; i <= n; i++) if (i in last) "
              f"print substr(last[i], 1, {_STATUS_CHARS})}}' {LOG_PATH}")
    # Each part is capped by construction, not by trusting one tool's count
    # (OMNI-188: CI once saw 24393 characters where 20357 were expected, and
    # the re-run passed): cut and head bound the status lines, and the tail is
    # read from a snapshot of the run's part at an offset worked out from its
    # size, then bounded again by head. POSIX dd, so it also runs on a Mac.
    status += f" | cut -b 1-{_STATUS_CHARS} | head -n {len(kinds) + 1}"
    tail = (f"t=$(mktemp) && "
            f"awk -v m='{start_marker(run_id)}' 'index($0, m) == 1 {{p = 1}} p' {LOG_PATH}"
            f' > "$t"; n=$(wc -c < "$t"); '
            f'dd if="$t" bs=1 skip=$(( n > {_TAIL_BYTES} ? n - {_TAIL_BYTES} : 0 )) 2>/dev/null'
            f' | head -c {_TAIL_BYTES}; rm -f "$t"')
    return [
        f"test -f {LOG_PATH} || exit 0",
        f"{status}; echo '{TAIL_SEPARATOR}'; {tail}",
    ]


def log_tail(text: str) -> str:
    """The tail part of :func:`tail_commands`' output, for the report's lines."""
    head, sep, tail = text.partition(TAIL_SEPARATOR + "\n")
    return tail if sep else head


def interrupt_commands() -> list[str]:
    """Ctrl-C in the loop's pane: the graceful stop of step 6 (finish, sync)."""
    return [
        f"sudo -iu ubuntu tmux send-keys -t {TMUX_SESSION} q 2>/dev/null || true",
        f"sudo -iu ubuntu tmux send-keys -t {TMUX_SESSION} C-c 2>/dev/null || true",
    ]


def bootstrap_commands() -> list[str]:
    """Where a new box's first boot is: ``SIS_BOOT done``, ``failed`` or ``running``.

    ``cloud-init status`` covers user_data; the bootstrap's own last line is
    what says the repo, poetry and the sandbox image are all there.
    """
    return [
        "st=$(cloud-init status 2>/dev/null | sed -n 's/^status: //p')",
        "if grep -q '^sis bootstrap complete' /var/log/sis-bootstrap.log 2>/dev/null; then "
        "echo SIS_BOOT done; "
        "elif [ \"$st\" = error ] || [ \"$st\" = done ] || [ \"$st\" = degraded ]; then "
        "echo SIS_BOOT failed; tail -n 20 /var/log/sis-bootstrap.log 2>/dev/null; "
        "else echo SIS_BOOT running; fi",
    ]


class Step(enum.Enum):
    """What the driver may have the box do; the box-step document's own list."""

    BOOT = "boot"
    START = "start"
    TAIL = "tail"
    INTERRUPT = "interrupt"


# The steps ``box <step>`` knows. The box-step document (infra/aws/box_step.sh)
# looks for this line in the box's copy of the script, which is a release's.
BOX_STEPS = (Step.START, Step.TAIL, Step.INTERRUPT)


def step_commands(step: Step, run_id: str = "", cfg: RunConfig | None = None) -> list[str]:
    """The shell of one step, whoever runs it: the box itself, or the old way."""
    if step is Step.BOOT:
        return bootstrap_commands()
    if step is Step.TAIL:
        return tail_commands(run_id)
    if step is Step.INTERRUPT:
        return interrupt_commands()
    if cfg is None:
        raise ValueError("the start step needs the run's settings")
    return start_commands(cfg)


# The Options parameter's pattern and length in infra/aws/run_documents.tf; a
# test holds them equal.
_OPTIONS = re.compile(r"^(--[a-z][a-z-]*(=[A-Za-z0-9._:/@-]+)?"
                      r"( --[a-z][a-z-]*(=[A-Za-z0-9._:/@-]+)?)*)?$")
_OPTIONS_CHARS = 1000


def box_options(cfg: RunConfig) -> str:
    """*cfg* as the flags of ``box start``, for the document's Options parameter.

    The box parses them with its release's copy of :func:`add_run_options`, so a
    flag newer than that release would be refused: only what differs from the
    default is sent, beside the contract and the budget.
    """
    given: list[tuple[str, object]] = [
        ("--contract", cfg.contract), ("--budget-usd", cfg.budget_usd)]
    optional: list[tuple[str, object, object]] = [
        ("--max-cycles", cfg.max_cycles, 10),
        ("--breaker-threshold", cfg.breaker_threshold, None),
        ("--proposer-provider", cfg.proposer_provider, "anthropic"),
        ("--proposer-model", cfg.proposer_model, None),
        ("--reviewer-provider", cfg.reviewer_provider, None),
        ("--reviewer-model", cfg.reviewer_model, None),
        ("--trigger", cfg.trigger, "model-error"),
        ("--discovery-minutes", cfg.discovery_minutes, DEFAULT_DISCOVERY_MINUTES)]
    given += [(flag, value) for flag, value, default in optional if value != default]
    flags = [f"{flag}={value}" for flag, value in given]
    if cfg.discovery:
        flags.append("--discovery")
    options = " ".join(flags)
    if not _OPTIONS.fullmatch(options) or len(options) > _OPTIONS_CHARS:
        raise ValueError(f"options {options!r} are not what the box-step document takes")
    return options


def run_step_here(step: Step, run_id: str, cfg: RunConfig | None = None) -> int:
    """On the box: run *step*'s shell, its output to SSM through ours.

    From a file, as SSM runs its own: as an argument, the start step's text
    would hold ``main.py`` and its ``pgrep`` would find itself.
    """
    script = "\n".join(step_commands(step, run_id, cfg)) + "\n"
    with tempfile.TemporaryDirectory(prefix="sis-step-") as tmp:
        path = pathlib.Path(tmp) / "step.sh"
        path.write_text(script, encoding="utf-8")
        return subprocess.run(["sh", str(path)], check=False).returncode


def boot_state(stdout: str) -> str:
    """``done``, ``failed`` or ``running``, from the boot step's output."""
    m = re.search(r"SIS_BOOT (done|failed|running)", stdout)
    return m.group(1) if m else "running"


# --------------------------------------------------------------------------
# Reading the log (pure)
# --------------------------------------------------------------------------

class Phase(enum.Enum):
    STARTING = "starting"   # no marker yet
    RUNNING = "running"
    HOLDING = "holding"     # waits for a human merge; stop it, nothing will change
    STOPPED = "stopped"     # the loop printed its stop line
    EXITED = "exited"       # the runner finished: nothing left to wait for


@dataclasses.dataclass(frozen=True)
class LogState:
    phase: Phase
    exit_code: int | None = None
    synced: bool = False
    crashed: bool = False


def read_log(text: str, run_id: str) -> LogState:
    """Where the run is, from its part of ``runtime/loop.log``."""
    if start_marker(run_id) not in text:
        return LogState(Phase.STARTING)
    synced = _SYNCED in text
    crashed = _CRASHED in text
    end = re.search(re.escape(exit_marker(run_id)) + r" (-?\d+)", text)
    if end:
        return LogState(Phase.EXITED, int(end.group(1)), synced, crashed)
    if _STOPPED in text:
        return LogState(Phase.STOPPED, None, synced, crashed)
    if _HOLDING in text:
        return LogState(Phase.HOLDING, None, synced, crashed)
    return LogState(Phase.RUNNING, None, synced, crashed)


class Action(enum.Enum):
    WAIT = "wait"
    INTERRUPT = "interrupt"
    DONE = "done"
    ABANDON = "abandon"     # the loop did not stop in time; stop the box anyway


def next_action(state: LogState, *, elapsed_s: float, limit_s: float,
                interrupted_at: float | None, grace_s: float) -> Action:
    """What the driver does next. Interrupt once; then give the loop its grace."""
    if state.phase is Phase.EXITED:
        return Action.DONE
    if interrupted_at is not None:
        return Action.ABANDON if elapsed_s - interrupted_at > grace_s else Action.WAIT
    if state.phase is Phase.HOLDING or elapsed_s >= limit_s:
        return Action.INTERRUPT
    return Action.WAIT


_SUMMARY = ("[sis] contract", "[sis] running", "[sis] HOLDING", "[sis] carrying on",
            "[cycle]", "[loop]", "[sis] artifacts", "[sis] WARNING", "[scheduled]",
            "[check]")


def summary_lines(text: str, limit: int = 60) -> list[str]:
    """The lines worth reporting, in order, the last *limit* of them."""
    lines = [ln.rstrip() for ln in text.splitlines() if ln.startswith(_SUMMARY)]
    return lines[-limit:]


# --------------------------------------------------------------------------
# The box (AWS I/O)
# --------------------------------------------------------------------------

class Refused(RuntimeError):
    """The run did not start, and nothing was changed."""


class Terminated(BaseException):
    """This process was told to stop (SIGTERM): wind the run down, take the box down.

    A BaseException, like KeyboardInterrupt: botocore wraps any Exception raised
    during an HTTP call into an HTTPClientError, which a retried poll would
    swallow while every later SIGTERM is ignored, stranding the box (OMNI-266).
    """


# While a step must not be cut short (tofu holding its state lock, the box
# coming down), SIGTERM is noted here instead of raised.
_deferring = 0
_term_pending = False


def _on_sigterm(signum: int, frame: object) -> None:
    global _term_pending
    # Once: a second SIGTERM while the box comes down must not cut that short.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if _deferring:
        _term_pending = True
        return
    raise Terminated("SIGTERM")


@contextlib.contextmanager
def sigterm_deferred(*, then_raise: bool = True) -> Iterator[None]:
    """Hold off a SIGTERM until the block ends, then raise it (*then_raise*).

    Around ``tofu``: raising inside :func:`subprocess.run` kills tofu mid-apply
    and can leave its S3 state lock held for the ``tofu destroy`` that follows.
    Around the tear-down, with ``then_raise=False``: nothing is left to stop.
    A held SIGTERM is spent when the outermost block ends, raised or not, so a
    later block never raises a stale one; an error out of the block ends the
    run anyway, so it is not replaced.
    """
    global _deferring, _term_pending
    _deferring += 1
    held = False
    try:
        yield
    finally:
        _deferring -= 1
        if not _deferring:
            held, _term_pending = _term_pending, False
    if then_raise and held:
        raise Terminated("SIGTERM (held until tofu finished)")


def trap_sigterm() -> None:
    """Turn SIGTERM into :class:`Terminated`, so :func:`run_once` still stops the
    loop, waits for its sync and takes the box down (OMNI-266)."""
    signal.signal(signal.SIGTERM, _on_sigterm)


class Box:
    """The run instance, through EC2 and SSM. *ec2* and *ssm* are boto3 clients."""

    def __init__(self, ec2: Any, ssm: Any, *, name: str = DEFAULT_NAME,
                 sleep: Callable[[float], None] = time.sleep,
                 documents: bool = False) -> None:
        self.documents = documents   # through the box-step document (OMNI-249)
        self.ec2, self.ssm, self.name, self.sleep = ec2, ssm, name, sleep
        self._id: str | None = None

    @property
    def instance_id(self) -> str:
        if self._id is None:
            found = self._describe()
            if len(found) != 1:
                raise Refused(f"expected one instance tagged Name={self.name}, found {len(found)}")
            self._id = str(found[0]["InstanceId"])
        return self._id

    def _describe(self) -> list[dict[str, Any]]:
        resp = self.ec2.describe_instances(Filters=[
            {"Name": "tag:Name", "Values": [self.name]},
            {"Name": "instance-state-name",
             "Values": ["pending", "running", "stopping", "stopped"]},
        ])
        return [i for r in resp["Reservations"] for i in r["Instances"]]

    def state(self) -> str:
        resp = self.ec2.describe_instances(InstanceIds=[self.instance_id])
        return str(resp["Reservations"][0]["Instances"][0]["State"]["Name"])

    def start(self) -> None:
        self.ec2.start_instances(InstanceIds=[self.instance_id])
        self.ec2.get_waiter("instance_running").wait(InstanceIds=[self.instance_id])

    def stop(self) -> None:
        self.ec2.stop_instances(InstanceIds=[self.instance_id])
        self.ec2.get_waiter("instance_stopped").wait(InstanceIds=[self.instance_id])

    def wait_stopped(self) -> None:
        self.ec2.get_waiter("instance_stopped").wait(InstanceIds=[self.instance_id])

    def wait_online(self, timeout_s: float = 600, every_s: float = 10) -> None:
        waited = 0.0
        while waited < timeout_s:
            resp = self.ssm.describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": [self.instance_id]}])
            info = resp.get("InstanceInformationList", [])
            if info and info[0].get("PingStatus") == "Online":
                return
            self.sleep(every_s)
            waited += every_s
        raise TimeoutError(f"{self.instance_id} not online in SSM after {timeout_s:.0f}s")

    def wait_bootstrapped(self, timeout_s: float = 2400, every_s: float = 30) -> None:
        """A new box's user_data: ~10 minutes, mostly poetry and the sandbox image.

        A step that gives no answer is asked again, :data:`POLL_RETRIES` times in
        a row at most: it is broken, not a box still booting.
        """
        waited, unanswered = 0.0, 0
        while waited < timeout_s:
            status, stdout = self.step(Step.BOOT, timeout_s=60)
            state = boot_state(stdout)
            unanswered = 0 if "SIS_BOOT" in stdout else unanswered + 1
            if unanswered >= POLL_RETRIES:
                raise RuntimeError(f"the boot step gave no answer {unanswered} times in a row "
                                   f"({status}): {stdout.strip()[-1500:]}")
            if state == "done":
                return
            if state == "failed":
                raise RuntimeError("the box's bootstrap failed: " + stdout.strip()[-1500:])
            self.sleep(every_s)
            waited += every_s
        raise TimeoutError(f"{self.instance_id} not bootstrapped after {timeout_s:.0f}s")

    def gone(self) -> bool:
        """No instance with the Name tag left, other than terminated ones."""
        return not self._describe()

    def of_run(self, run_id: str) -> list[str]:
        """Ids of the boxes tagged with *run_id*, other than terminated ones."""
        return [str(i["InstanceId"]) for i in self._describe()
                if {"Key": "sis:run-id", "Value": run_id} in i.get("Tags", [])]

    def terminate(self, ids: Sequence[str]) -> None:
        self.ec2.terminate_instances(InstanceIds=list(ids))
        self.ec2.get_waiter("instance_terminated").wait(InstanceIds=list(ids))

    def step(self, step: Step, run_id: str = "", cfg: RunConfig | None = None,
             timeout_s: int = 300) -> tuple[str, str]:
        """Have the box do *step*; return (status, output) as :meth:`_send` does."""
        if not self.documents:
            return self.run(step_commands(step, run_id, cfg), timeout_s)
        parameters = {"Step": [step.value]}
        if run_id:
            parameters["RunId"] = [run_id]
        if cfg is not None:
            parameters["Options"] = [box_options(cfg)]
        return self._send(step_document(self.name), parameters, timeout_s,
                          DocumentVersion=DEFAULT_VERSION)

    def run(self, commands: Sequence[str], timeout_s: int = 300) -> tuple[str, str]:
        """The old way: run *commands* as root; return (status, output)."""
        return self._send("AWS-RunShellScript", {
            "commands": list(commands), "executionTimeout": [str(timeout_s)]}, timeout_s)

    def _send(self, document: str, parameters: dict[str, list[str]],
              timeout_s: int, **version: str) -> tuple[str, str]:
        """Send it, wait for it; return (status, output): stdout, and stderr too
        when the command failed or stdout is empty, since it then says why."""
        sent = self.ssm.send_command(
            InstanceIds=[self.instance_id], DocumentName=document, Parameters=parameters,
            TimeoutSeconds=60, Comment="OMNI-168 scheduled run", **version)
        command_id = sent["Command"]["CommandId"]
        for _ in range(timeout_s // 2 + 30):
            self.sleep(2)
            try:
                inv = self.ssm.get_command_invocation(
                    CommandId=command_id, InstanceId=self.instance_id)
            except self.ssm.exceptions.InvocationDoesNotExist:
                continue
            if inv["Status"] not in ("Pending", "InProgress", "Delayed"):
                status, output = str(inv["Status"]), str(inv.get("StandardOutputContent", ""))
                errors = str(inv.get("StandardErrorContent", ""))
                if errors and (status != "Success" or not output.strip()):
                    output = "\n".join(filter(None, (output.rstrip("\n"), errors)))
                return status, output
        raise TimeoutError(f"SSM command {command_id} did not finish")


# --------------------------------------------------------------------------
# The base stack's two documents (OMNI-249)
# --------------------------------------------------------------------------

DEFAULT_VERSION = "$DEFAULT"   # SSM's own name for a document's default version


def launch_document(name: str) -> str:
    return f"{name}-launch-box"


def step_document(name: str) -> str:
    return f"{name}-box-step"


def documents_ready(ssm: Any, name: str) -> bool:
    """Whether the run can go through the documents.

    No if either is missing (the base stack is older) or may not be seen (the
    caller still has the old runner policy, which doesn't grant it). So swapping
    the policy is what moves a run to the documents, and swapping it back undoes
    that. Any other error is raised: it says nothing about either.
    """
    for document in (launch_document(name), step_document(name)):
        try:
            ssm.describe_document(Name=document)
        except Exception as exc:  # noqa: BLE001 - botocore's ClientError, told apart by code
            response = getattr(exc, "response", None) or {}
            if response.get("Error", {}).get("Code") in ("InvalidDocument",
                                                         "AccessDeniedException"):
                return False
            raise
    return True


def default_repo_ref(variables: pathlib.Path = BOX_STACK.parent / "variables.tf") -> str:
    """The release tag of ``infra/aws``'s ``repo_ref`` default."""
    block = variables.read_text(encoding="utf-8").partition('variable "repo_ref"')[2]
    block = block.partition("\n}\n")[0]   # never a later variable's default
    found = re.search(r'^  default\s*=\s*"([^"]+)"$', block, re.M)
    if found is None or not _RELEASE_TAG.match(found.group(1)):
        raise RuntimeError(f"{variables} has no release tag as repo_ref's default")
    return found.group(1)


# --------------------------------------------------------------------------
# OpenTofu (OMNI-169)
# --------------------------------------------------------------------------

def tofu_arch(machine: str | None = None) -> str:
    m = (machine or platform.machine()).lower()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    raise RuntimeError(f"no OpenTofu build pinned for {m}")


def install_tofu(cache: pathlib.Path,
                 fetch: Callable[[str], bytes] | None = None) -> pathlib.Path:
    """The pinned ``tofu``, downloaded once and refused if its checksum differs."""
    arch = tofu_arch()
    target = cache / f"tofu-{TOFU_VERSION}-{arch}" / "tofu"
    if target.exists():
        return target
    name = f"tofu_{TOFU_VERSION}_linux_{arch}.zip"
    url = f"https://github.com/opentofu/opentofu/releases/download/v{TOFU_VERSION}/{name}"
    data = (fetch or _fetch)(url)
    digest = hashlib.sha256(data).hexdigest()
    if digest != TOFU_SHA256[arch]:
        raise RuntimeError(f"{name}: sha256 {digest} is not the pinned {TOFU_SHA256[arch]}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        zpath = pathlib.Path(tmp) / name
        zpath.write_bytes(data)
        with zipfile.ZipFile(zpath) as zf:
            zf.extract("tofu", tmp)
        extracted = pathlib.Path(tmp) / "tofu"
        extracted.chmod(0o755)
        extracted.replace(target)
    return target


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 - a fixed https URL
        return bytes(resp.read())


@dataclasses.dataclass(frozen=True)
class BoxVars:
    """What ``infra/aws/box`` is applied with; each value is checked first."""

    run_id: str
    region: str = DEFAULT_REGION
    name_prefix: str = DEFAULT_NAME
    repo_ref: str | None = None          # None: the stack's default release tag
    allow_branch_ref: bool = False

    def __post_init__(self) -> None:
        if not _RUN_ID.match(self.run_id):
            raise ValueError(f"run id {self.run_id!r} is not YYYYMMDDTHHMMSSZ")
        if not re.match(r"^[a-z]{2}-[a-z]+-[0-9]$", self.region):
            raise ValueError(f"region {self.region!r} is not an AWS region")
        if not re.match(r"^[a-z][a-z0-9-]{0,40}$", self.name_prefix):
            raise ValueError(f"name {self.name_prefix!r} is not a name prefix")
        if self.repo_ref is not None:
            if not _GIT_REF.match(self.repo_ref) or ".." in self.repo_ref:
                raise ValueError(f"repo ref {self.repo_ref!r} is not a git ref")
            if not _RELEASE_TAG.match(self.repo_ref) and not self.allow_branch_ref:
                raise ValueError(f"repo ref {self.repo_ref!r} is not a release tag; "
                                 "a branch needs --allow-branch-ref (OMNI-63)")

    def args(self) -> list[str]:
        out = [f"-var=region={self.region}", f"-var=name_prefix={self.name_prefix}",
               f"-var=run_id={self.run_id}"]
        if self.repo_ref is not None:
            out.append(f"-var=repo_ref={self.repo_ref}")
        if self.allow_branch_ref:
            out.append("-var=allow_branch_ref=true")
        return out


def tofu_commands(vars_: BoxVars, bucket: str) -> dict[str, list[str]]:
    """init, apply and destroy for ``infra/aws/box`` (argv tails, after the binary)."""
    if not re.match(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", bucket):
        raise ValueError(f"bucket {bucket!r} is not an S3 bucket name")
    common = ["-input=false", "-no-color"]
    return {
        "init": ["init", *common, "-reconfigure", f"-backend-config=bucket={bucket}",
                 f"-backend-config=key={STATE_KEY}", f"-backend-config=region={vars_.region}"],
        "apply": ["apply", *common, "-auto-approve", *vars_.args()],
        "destroy": ["destroy", *common, "-auto-approve", *vars_.args()],
    }


class Tofu:
    """``tofu`` on the box stack. *run* is :func:`subprocess.run`'s shape."""

    def __init__(self, binary: pathlib.Path, vars_: BoxVars, bucket: str, *,
                 stack: pathlib.Path = BOX_STACK, data_dir: pathlib.Path | None = None,
                 run: Callable[..., Any] = subprocess.run,
                 say: Callable[[str], None] = print) -> None:
        self.binary, self.stack, self.run_, self.say = binary, stack, run, say
        self.commands = tofu_commands(vars_, bucket)
        self.env = {**os.environ, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0",
                    "TF_DATA_DIR": str(data_dir or pathlib.Path(tempfile.mkdtemp(
                        prefix="sis-box-tofu-")))}
        self._initialised = False

    def _do(self, step: str, timeout_s: int) -> None:
        argv = [str(self.binary), f"-chdir={self.stack}", *self.commands[step]]
        # Never kill tofu while it holds the state lock: SIGTERM is held off
        # here, and tofu runs in its own session, so a signal sent to this
        # process's group (timeout(1), a terminal) does not reach it either.
        with sigterm_deferred():
            done = self.run_(argv, env=self.env, capture_output=True, text=True,
                             timeout=timeout_s, check=False, start_new_session=True)
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-15:])
        if done.returncode != 0:
            raise RuntimeError(f"tofu {step} failed ({done.returncode}):\n{tail}")
        self.say(f"[scheduled] tofu {step}: ok")

    def init(self) -> None:
        if not self._initialised:
            self._do("init", 600)
            self._initialised = True

    def apply(self) -> None:
        self.init()
        self._do("apply", 1200)

    def destroy(self) -> None:
        self.init()
        self._do("destroy", 1200)


# --------------------------------------------------------------------------
# Having a box: started and stopped, or built and destroyed
# --------------------------------------------------------------------------

class Lifecycle(Protocol):
    gone_word: str   # how the report says the box is down

    def check(self, box: Box) -> None: ...
    def bring_up(self, box: Box) -> None: ...
    def tear_down(self, box: Box) -> bool: ...


class StoppedBox:
    """OMNI-168: a box a human built, left stopped; started and stopped again."""

    gone_word = "stopped"

    def check(self, box: Box) -> None:
        state = box.state()
        if state != "stopped":
            raise Refused(f"{box.instance_id} is {state}; a scheduled run starts only a "
                          "stopped box (a human may be using it)")

    def bring_up(self, box: Box) -> None:
        box.start()
        box.wait_online()

    def tear_down(self, box: Box) -> bool:
        box.stop()
        return box.state() == "stopped"


def _refuse_beside_another(box: Box) -> None:
    if not box.gone():
        raise Refused(f"an instance tagged Name={box.name} already exists; an ephemeral "
                      "run builds its own box and never adopts one (a human may be "
                      "using it, or an earlier run could not destroy it)")


class EphemeralBox:
    """OMNI-169: the run's own box, ``tofu apply``-ed for it and destroyed after."""

    gone_word = "destroyed"

    def __init__(self, tofu: Tofu) -> None:
        self.tofu = tofu
        self.applied = False

    def check(self, box: Box) -> None:
        _refuse_beside_another(box)

    def bring_up(self, box: Box) -> None:
        self.applied = True   # from here on, a failure is torn down: apply may half-succeed
        self.tofu.apply()
        box.wait_online(timeout_s=900)
        box.wait_bootstrapped()

    def tear_down(self, box: Box) -> bool:
        if not self.applied:
            return True
        last: Exception | None = None
        for _ in range(2):   # one retry: a destroy right after a failed apply can race
            try:
                self.tofu.destroy()
                break
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                last = exc
        else:
            raise RuntimeError(f"tofu destroy failed twice: {last}")
        return box.gone()


class LaunchedBox:
    """OMNI-249: the run's own box, built by the launch document, terminated after.

    The document launches at most one box, and only from a release tag. It runs
    inside AWS, so it goes on when this process loses sight of it: until it is
    known to have ended, no box is not yet proof that none is coming.
    """

    gone_word = "destroyed"
    # How the Automation can end. Anything else, "Cancelling" too, may still launch.
    ENDED = frozenset({"Success", "Failed", "TimedOut", "Cancelled", "Rejected", "Exited",
                       "CompletedWithSuccess", "CompletedWithFailure"})
    SETTLE_S = 15   # describe_instances lags a launch by a few seconds
    SCRIPT_S = 300  # the launch step's timeoutSeconds (run_documents.tf)

    def __init__(self, run_id: str, repo_ref: str) -> None:
        if not _RUN_ID.match(run_id):
            raise ValueError(f"run id {run_id!r} is not YYYYMMDDTHHMMSSZ")
        if not _RELEASE_TAG.match(repo_ref):
            raise Refused(f"repo ref {repo_ref!r} is not a release tag, and the launch "
                          "document builds a box from nothing else (OMNI-249); to run a "
                          "branch, build the box yourself (docs/AWS_RUN.md step 1)")
        self.run_id, self.repo_ref = run_id, repo_ref
        self.launched = False                    # asked for, whether or not it worked
        self._execution: str | None = None       # the Automation, once AWS names it
        self._ended = False                      # it can launch nothing any more
        self._instance: str | None = None        # the box it says it launched

    def check(self, box: Box) -> None:
        _refuse_beside_another(box)

    def bring_up(self, box: Box) -> None:
        # A SIGTERM waits for the launch to end: taken in the middle, the box
        # could appear after the tear-down had looked for it.
        with sigterm_deferred():
            self.launched = True   # from here on, a failure is torn down: it may have launched
            self._launch(box)
        box.wait_online(timeout_s=900)
        box.wait_bootstrapped()

    def _launch(self, box: Box, timeout_s: float = 420, every_s: float = 5) -> None:
        try:
            self._execution = str(box.ssm.start_automation_execution(
                DocumentName=launch_document(box.name), DocumentVersion=DEFAULT_VERSION,
                Parameters={"RepoRef": [self.repo_ref], "RunId": [self.run_id]},
            )["AutomationExecutionId"])
        except Exception as exc:
            # AWS said no (4xx): nothing started. A lost answer says nothing.
            meta = (getattr(exc, "response", None) or {}).get("ResponseMetadata", {})
            self._ended = 400 <= int(meta.get("HTTPStatusCode", 0)) < 500
            raise
        waited, failures = 0.0, 0
        while waited < timeout_s:
            box.sleep(every_s)
            waited += every_s
            try:
                now = self._look(box)
            except Exception:  # noqa: BLE001 - a poll may fail for a moment, as in _poll
                failures += 1
                if failures >= POLL_RETRIES:
                    raise
                continue
            failures = 0
            status = str(now["AutomationExecutionStatus"])
            if status == "Success":
                return
            if status not in ("Pending", "InProgress", "Waiting"):
                raise RuntimeError(f"the box was not launched ({status}): "
                                   f"{str(now.get('FailureMessage', ''))[-1000:]}")
        raise TimeoutError(f"the launch document did not finish in {timeout_s:.0f}s")

    def _look(self, box: Box) -> dict[str, Any]:
        """The Automation as it is now; notes its end and the box it names."""
        now: dict[str, Any] = box.ssm.get_automation_execution(
            AutomationExecutionId=self._execution)["AutomationExecution"]
        self._ended = str(now["AutomationExecutionStatus"]) in self.ENDED
        named = (now.get("Outputs") or {}).get("launch.InstanceId") or []
        if named and str(named[0]).startswith("i-"):
            self._instance = str(named[0])
        return now

    def _settle(self, box: Box, every_s: float = 5) -> bool:
        """Wait until the launch can bring no further box; False if that is unknown."""
        waited = 0.0
        while not self._ended and waited < self.SCRIPT_S + 60:
            try:
                if self._execution is not None:
                    self._look(box)
                elif box.of_run(self.run_id):
                    return True   # no id to ask by, but the one box it makes is here
            except Exception:  # noqa: BLE001 - asked again until the time is up
                pass
            if not self._ended:
                box.sleep(every_s)
                waited += every_s
        if self._ended and self._instance is None:
            box.sleep(self.SETTLE_S)
        return self._ended

    def tear_down(self, box: Box) -> bool:
        """Terminate the run's box; True only if none is left and none can follow."""
        if not self.launched:
            return True
        settled = self._settle(box)
        last: Exception | None = None
        for _ in range(2):   # one retry, as for tofu destroy
            try:
                ours = set(box.of_run(self.run_id))
                if self._instance is not None:   # its tag may not show yet
                    ours.add(self._instance)
                if ours:
                    box.terminate(sorted(ours))
                return settled and not box.of_run(self.run_id)
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                last = exc
        raise RuntimeError(f"terminating the box failed twice: {last}")


# --------------------------------------------------------------------------
# One run
# --------------------------------------------------------------------------

@dataclasses.dataclass
class Outcome:
    started: bool = False
    state: LogState = dataclasses.field(default_factory=lambda: LogState(Phase.STARTING))
    interrupted: bool = False
    abandoned: bool = False
    instance_stopped: bool = False
    lines: list[str] = dataclasses.field(default_factory=list)
    error: str | None = None
    gone_word: str = "stopped"


# Log polls that may fail in a row before the watch gives up (OMNI-266): an SSM
# call can fail for a moment (throttling, a dropped connection) mid-run.
POLL_RETRIES = 5
# After SIGTERM: how long the loop gets to stop and sync its logs. Short, because
# the box must still come down (an ephemeral box's tofu destroy takes a minute
# or two) before whatever sent SIGTERM loses patience and sends SIGKILL.
TERM_GRACE_S = 60.0


def _poll(box: Box, run_id: str, say: Callable[[str], None], poll_s: float) -> str:
    """The loop's log, the poll retried up to :data:`POLL_RETRIES` times in a row."""
    for attempt in range(1, POLL_RETRIES + 1):
        try:
            return box.step(Step.TAIL, run_id, timeout_s=60)[1]
        except Exception as exc:  # noqa: BLE001 - retried, then raised with its cause
            if attempt == POLL_RETRIES:
                raise RuntimeError(f"the log poll failed {attempt} times in a row: "
                                   f"{type(exc).__name__}: {exc}") from exc
            say(f"[scheduled] log poll failed ({type(exc).__name__}), retrying")
            box.sleep(poll_s)
    raise AssertionError("unreachable")


def _wind_down(box: Box, cfg: RunConfig, out: Outcome, text: str, *, grace_s: float,
               poll_s: float, say: Callable[[str], None]) -> str:
    """On SIGTERM: stop the loop as step 6 does, and wait up to *grace_s* for it to
    exit, which is when its logs are synced. Returns the last log read (*text* if
    none). Never raises: the box comes down next."""
    try:
        if not out.interrupted:
            box.step(Step.INTERRUPT, cfg.run_id, timeout_s=60)
            out.interrupted = True
        waited = 0.0
        while waited < grace_s:
            box.sleep(poll_s)
            waited += poll_s
            text = _poll(box, cfg.run_id, say, poll_s)
            out.state = read_log(text, cfg.run_id)
            if out.state.phase is Phase.EXITED:
                return text
        out.abandoned = True
    except Exception as exc:  # noqa: BLE001 - reported; the box is taken down regardless
        say(f"[scheduled] could not wind the loop down: {type(exc).__name__}: {exc}")
    return text


def run_once(box: Box, cfg: RunConfig, *, limit_s: float = 3600, grace_s: float = 900,
             poll_s: float = 60, clock: Callable[[], float] = time.monotonic,
             say: Callable[[str], None] = print,
             lifecycle: Lifecycle | None = None, term_grace_s: float = TERM_GRACE_S) -> Outcome:
    """Bring the box up, run the loop, stop the loop, take the box down: always the last.

    A transient failure to read the log is retried (:data:`POLL_RETRIES`). On
    :class:`Terminated` (SIGTERM, see :func:`trap_sigterm`) a started loop is
    stopped and given *term_grace_s* to sync before the box is taken down.
    """
    life = lifecycle or StoppedBox()
    out = Outcome(gone_word=life.gone_word)
    text = ""
    try:
        life.check(box)   # Refused here leaves everything as it was, the box untouched
    except Terminated as exc:   # before anything changed: the same as a refusal
        raise Refused(f"terminated ({exc}) before the run started") from exc
    # SIGTERM raises Terminated at most once (see _on_sigterm), wherever it
    # lands; each place it can land below is caught, so the box always comes
    # down and the run always reports.
    try:
        try:
            say(f"[scheduled] bringing the box up for run {cfg.run_id}")
            life.bring_up(box)
            say(f"[scheduled] {box.instance_id} is up")
            status, stdout = box.step(Step.START, cfg.run_id, cfg)
            if "SIS_STARTED" not in stdout:
                out.error = f"the loop did not start ({status}): {stdout.strip()[-500:]}"
                return out
            out.started = True
            say(f"[scheduled] loop started: --contract {cfg.contract}")
            began = clock()
            interrupted_at: float | None = None
            while True:
                box.sleep(poll_s)
                text = _poll(box, cfg.run_id, say, poll_s)
                out.state = read_log(text, cfg.run_id)
                elapsed = clock() - began
                action = next_action(out.state, elapsed_s=elapsed, limit_s=limit_s,
                                     interrupted_at=interrupted_at, grace_s=grace_s)
                if action is Action.DONE:
                    break
                if action is Action.ABANDON:
                    out.abandoned = True
                    say("[scheduled] the loop did not stop in its grace period; stopping the box")
                    break
                if action is Action.INTERRUPT:
                    why = "it holds for a PR" if out.state.phase is Phase.HOLDING else "time limit"
                    say(f"[scheduled] stopping the loop ({why})")
                    box.step(Step.INTERRUPT, cfg.run_id, timeout_s=60)
                    out.interrupted, interrupted_at = True, elapsed
            out.lines = summary_lines(log_tail(text))
            return out
        except Terminated as exc:
            out.error = f"terminated ({exc}) before the run finished"
            say(f"[scheduled] {exc}: stopping the loop and taking the box down")
            if out.started:
                text = _wind_down(box, cfg, out, text, grace_s=term_grace_s,
                                  poll_s=min(poll_s, 15.0), say=say)
                out.lines = summary_lines(log_tail(text))
            return out
        except Exception as exc:  # noqa: BLE001 - reported, and the box is still stopped below
            out.error = f"{type(exc).__name__}: {exc}"
            return out
    except Terminated as exc:   # it landed in a handler above, between its lines
        out.error = f"{out.error}; terminated ({exc})" if out.error else f"terminated ({exc})"
    finally:
        for _ in range(2):   # a second try only if SIGTERM beat the deferral
            try:
                with sigterm_deferred(then_raise=False):   # the box comes down whatever
                    out.instance_stopped = life.tear_down(box)
            except Terminated as exc:
                out.error = (f"{out.error}; terminated ({exc})" if out.error
                             else f"terminated ({exc}) as the run ended")
                continue
            except Exception as exc:  # noqa: BLE001 - say so loudly: the box costs money
                out.error = (out.error or "") + f"; could not take the box down: {exc}"
            break
        word = life.gone_word
        say(f"[scheduled] instance {word if out.instance_stopped else 'NOT ' + word}")
    return out


def report(cfg: RunConfig, out: Outcome) -> str:
    """The text a task posts after a run."""
    head = [f"run {cfg.run_id}, contract {cfg.contract}: "
            f"{out.state.phase.value}, exit code {out.state.exit_code}",
            f"loop synced to S3: {'yes' if out.state.synced else 'NO'}; "
            f"instance {out.gone_word}: "
            f"{'yes' if out.instance_stopped else 'NO, take it down by hand'}"]
    if out.interrupted:
        head.append("the loop was interrupted (a hold or the time limit)")
    if out.abandoned:
        head.append("the loop did not stop within its grace period")
    if out.state.crashed:
        head.append("the loop CRASHED, see the log")
    if out.error:
        head.append(f"error: {out.error}")
    return "\n".join(head + [""] + out.lines)


def _clients(region: str) -> tuple[Any, Any]:
    import boto3

    return boto3.client("ec2", region_name=region), boto3.client("ssm", region_name=region)


def _account(region: str) -> str:
    import boto3

    return str(boto3.client("sts", region_name=region).get_caller_identity()["Account"])


def add_run_options(run: argparse.ArgumentParser) -> None:
    """The flags that say what the loop does; the box's ``box start`` takes the same."""
    run.add_argument("--contract", required=True)
    run.add_argument("--max-cycles", type=int, default=10)
    run.add_argument("--budget-usd", type=float, default=2.50)
    run.add_argument("--breaker-threshold", type=int, default=None)
    run.add_argument("--proposer-provider", choices=sorted(LLM_KEY_ENV), default="anthropic",
                     help="proposer.llm_provider on the box; its key must be in the secret")
    run.add_argument("--proposer-model", default=None, help="proposer.llm_model on the box")
    run.add_argument("--reviewer-provider", choices=sorted(LLM_KEY_ENV), default=None,
                     help="reviewer.llm_provider on the box (default: the proposer's)")
    run.add_argument("--reviewer-model", default=None, help="reviewer.llm_model on the box")
    run.add_argument("--discovery", action="store_true",
                     help="after the loop, run sensor discovery (OMNI-321) with what the "
                          "budget has left")
    run.add_argument("--trigger", choices=TRIGGERS, default="model-error",
                     help="what starts a cycle on the box: model-error (a merged model's "
                          "sustained error, OMNI-242) or repeat (build a contract that has "
                          "nothing merged yet)")
    run.add_argument("--discovery-minutes", type=int, default=DEFAULT_DISCOVERY_MINUTES,
                     help="with --discovery: its whole time after the loop (5 to 120)")


def run_config(args: argparse.Namespace, run_id: str) -> RunConfig:
    return RunConfig(contract=args.contract, run_id=run_id,
                     max_cycles=args.max_cycles, budget_usd=args.budget_usd,
                     breaker_threshold=args.breaker_threshold,
                     proposer_provider=args.proposer_provider,
                     proposer_model=args.proposer_model,
                     reviewer_provider=args.reviewer_provider,
                     reviewer_model=args.reviewer_model, discovery=args.discovery,
                     discovery_minutes=args.discovery_minutes, trigger=args.trigger)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--name", default=DEFAULT_NAME, help="the instance's Name tag")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="one run: start, loop, stop")
    add_run_options(run)
    run.add_argument("--limit-minutes", type=float, default=60,
                     help="the run's whole time; with --discovery it must cover the loop "
                          "and --discovery-minutes")
    run.add_argument("--dry-run", action="store_true",
                     help="print what would be sent to the box; call no AWS API")
    run.add_argument("--box", choices=("stopped", "ephemeral"), default="stopped",
                     help="start and stop a human's stopped box (OMNI-168), or build one "
                          "with tofu and destroy it after (OMNI-169)")
    run.add_argument("--repo-ref", default=None,
                     help="ephemeral: the release tag the new box clones (default: the "
                          "stack's)")
    run.add_argument("--allow-branch-ref", action="store_true",
                     help="ephemeral: let --repo-ref name a branch (OMNI-63)")
    run.add_argument("--bucket", default=None,
                     help="ephemeral: the state bucket (default: the artifacts bucket, "
                          "<name>-artifacts-<account>)")
    run.add_argument("--tofu", type=pathlib.Path, default=None,
                     help=f"ephemeral: a tofu binary (default: download {TOFU_VERSION}, "
                          "checksum-verified)")
    sub.add_parser("status", help="the instance's state")
    on_box = sub.add_parser("box", help="on the box only, by the box-step document: one step")
    steps = on_box.add_subparsers(dest="step", required=True)
    for known in BOX_STEPS:
        one = steps.add_parser(known.value)
        one.add_argument("--run-id", required=True)
        if known is Step.START:
            add_run_options(one)
    args = parser.parse_args(argv)

    if args.command == "box":
        asked = Step(args.step)
        return run_step_here(asked, args.run_id,
                             run_config(args, args.run_id) if asked is Step.START else None)

    if args.command == "run":
        cfg = run_config(args, run_id_now())
        if cfg.discovery and args.limit_minutes < cfg.discovery_minutes + 30:
            parser.error(f"--limit-minutes {args.limit_minutes:g} leaves the loop less than 30 "
                         f"minutes before --discovery-minutes {cfg.discovery_minutes}")
        box_vars = BoxVars(run_id=cfg.run_id, region=args.region, name_prefix=args.name,
                           repo_ref=args.repo_ref, allow_branch_ref=args.allow_branch_ref)
        if args.dry_run:
            if args.box == "ephemeral":
                bucket = args.bucket or f"{args.name}-artifacts-000000000000"
                for step, tail in tofu_commands(box_vars, bucket).items():
                    line = f"tofu -chdir={BOX_STACK} {' '.join(tail)}"
                    print(f"# tofu {step}: {line.replace('000000000000', '<account>')}")
            print(f"# through the documents (OMNI-249): {step_document(args.name)} "
                  f"Step=start RunId={cfg.run_id} Options={box_options(cfg)}")
            print("\n".join(start_commands(cfg)))
            return 0
        ec2, ssm = _clients(args.region)
        documents = documents_ready(ssm, args.name)
        print("[scheduled] driving the box through " + (
            f"{launch_document(args.name)} and {step_document(args.name)}" if documents else
            "AWS-RunShellScript: the run documents are missing, or these keys still have "
            "the old runner policy (OMNI-249)"))
        box = Box(ec2, ssm, name=args.name, documents=documents)
        life: Lifecycle = StoppedBox()
        if args.box == "ephemeral" and documents:
            try:
                life = LaunchedBox(cfg.run_id, args.repo_ref or default_repo_ref())
            except Refused as exc:
                print(f"[scheduled] refused: {exc}", file=sys.stderr)
                return 3
        elif args.box == "ephemeral":
            bucket = args.bucket or f"{args.name}-artifacts-{_account(args.region)}"
            binary = args.tofu or install_tofu(pathlib.Path.home() / ".cache" / "sis")
            life = EphemeralBox(Tofu(binary, box_vars, bucket))
        trap_sigterm()
        try:
            out = run_once(box, cfg, limit_s=args.limit_minutes * 60, lifecycle=life)
        except Refused as exc:
            print(f"[scheduled] refused: {exc}", file=sys.stderr)
            return 3
        except Terminated as exc:   # before run_once could catch it
            print(f"[scheduled] {exc} before the run could report; check that the box "
                  "is down", file=sys.stderr)
            return 1
        print(report(cfg, out))
        ok = out.started and out.instance_stopped and out.error is None
        return 0 if ok and out.state.phase is Phase.EXITED else 1

    ec2, ssm = _clients(args.region)
    box = Box(ec2, ssm, name=args.name)
    if box.gone():
        print(f"no instance tagged Name={args.name}")
        return 0
    print(f"{box.instance_id} {box.state()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
