"""sis.config — one schema for every knob: YAML file, env var, CLI flag.

Before this module the engine had ~27 ``SIS_*`` environment variables, each read
ad hoc with ``os.getenv()`` at its point of use, each with its own default
spelled inline, and none of them discoverable except by grepping. That is
workable for a handful of flags and stops being workable at this size: the
`README` table drifted from the code, a typo in ``SIS_SANDBOX`` silently
selected the *soft* sandbox, and nothing could enumerate "what is this run
actually configured to do".

**One schema.** :data:`SCHEMA` declares every knob once — its section, its
protection tier, its type, its default, its environment variable, and what it
is for. Everything else in this module is derived from it: the typed config
objects, the committed ``config.yml``, the CLI flags, and the
effective-configuration view an operator UI renders.

**Precedence** (highest first)::

    CLI flag  >  environment variable  >  config.yml  >  built-in default

Each layer is optional and each is reported: :func:`effective` says not just
what a value is but *where it came from*, which is what makes a config
inspectable rather than merely settable.

**Tiers.** Every key is prefixed in YAML by how strongly it is protected —
``forbidden_``, ``strict_``, ``soft_`` — colocating the protection level with
the value instead of keeping a separate allowlist that decays. Two audiences
read that prefix, and they read it very differently:

- *The loop's code-generation path* ignores it entirely. ``config.yml`` and this
  module are both in ``sis.policy.GUARDRAIL_PATHS``, so the loop may not write
  either one, whatever the key says. The prefix grants the loop nothing.
- *A human, through the operator UI* is gated by it: ``forbidden_`` is not
  editable in the UI at all, ``strict_`` is editable behind an explicit
  confirmation, ``soft_`` is editable freely.

So the prefix is a statement about **human** authority. The loop was never
reaching this file either way.

**Reaching the Ray actors.** The role actors are detached Ray actors in their
own OS processes; they inherit the driver's environment *when they are created*
and never see a later change to it. Two consequences, both deliberate:

- The **file** layer works everywhere, because each process reads
  ``config.yml`` from disk itself.
- The **CLI** layer only works if it is applied *before* ``bootstrap()``, which
  is why :func:`apply_cli_overrides` writes the chosen values into
  ``os.environ`` as well as into this process's overlay. Without that,
  ``--sandbox-mode docker`` would configure the driver and quietly leave the
  actor that actually runs the gauntlet on the subprocess sandbox.

**Not re-read mid-run.** The file is parsed once per process and cached, so
editing ``config.yml`` while a loop is running cannot change its behaviour
half-way through a cycle. Operator edits take effect on restart, by design.
Environment variables *are* consulted on each read, which is what they did
before this module existed and what the test suite relies on; nothing in the
engine mutates its own environment after start-up.

Secrets are **not** here. Credentials live in ``secrets.local.yml`` behind
:mod:`sis.settings`, which masks them in ``repr()``; ``config.yml`` is
committed, so anything in it is public by construction.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from sis.atomic import write_text_atomic
from sis.paths import PROJECT_ROOT

# Committed, with the safe defaults, and POLICY-FORBIDDEN. Committed rather than
# gitignored on purpose: a change to a spend brake or the sandbox mode then
# arrives as a reviewable diff instead of as invisible local state. Per-run
# experiments (a deliberately tiny budget, say) belong in the environment layer,
# which overrides this file without touching the tree.
CONFIG_FILE = PROJECT_ROOT / "config.yml"


# Anthropic's training data cutoffs, read on 2026-12-25 from the model pages at
# platform.claude.com/docs/en/models and support article 8114494 (OMNI-226).
DEFAULT_TRAINING_CUTOFFS = (
    "claude-opus-5-6=2026-10-31", "claude-opus-5-5=2026-06-30", "claude-opus-5=2026-05-31",
    "claude-opus-4-8=2026-01-31", "claude-sonnet-5-5=2026-06-30", "claude-sonnet-5=2026-01-31",
    "claude-haiku-5-5=2026-06-30", "claude-fable-5-1=2026-06-30", "claude-fable-5=2026-01-31",
    "claude-sonnet-4-6=2026-01-31", "claude-haiku-4-5=2025-07-31",
    # Google publishes no training cutoff on its API pages: the end of the
    # month each model was last updated, after which it cannot have read.
    "gemini-4-carbon=2026-11-30", "gemini-4-neon=2026-11-30", "gemini-4-hydrogen=2026-11-30",
    "gemini-3.1-pro-preview=2026-02-28", "gemini-3.8-flash=2026-09-30",
    "gemini-3-flash-preview=2025-12-31",
)


class ConfigTier(str, Enum):
    """How strongly a key is protected *from a human operator*.

    Deliberately a separate enum from :class:`sis.policy.ChangeTier`, which
    classifies *files the loop may rewrite*. The names match because the mental
    model matches, and ``tests/test_config.py`` pins that they stay in step —
    but importing one into the other would be a cycle (``policy`` reads its
    target paths from here) and would conflate two different questions.
    """

    FORBIDDEN = "forbidden"
    STRICT = "strict"
    SOFT = "soft"


class Source(str, Enum):
    """Which layer supplied a value. Reported by :func:`effective`."""

    DEFAULT = "default"
    FILE = "file"
    ENV = "env"
    CLI = "cli"


class Kind(str, Enum):
    """A key's type, used to parse the string layers and validate the file one."""

    STR = "str"
    OPT_STR = "opt_str"
    INT = "int"
    OPT_INT = "opt_int"
    FLOAT = "float"
    BOOL = "bool"
    STR_LIST = "str_list"


@dataclass(frozen=True)
class Key:
    """One configuration knob, declared once and never repeated."""

    section: str
    name: str
    tier: ConfigTier
    kind: Kind
    default: Any
    env: str
    doc: str
    # Restrict the accepted values. Used where a typo would otherwise fail
    # *silently and unsafely* — `SIS_SANDBOX=dcoker` used to mean "not docker",
    # i.e. run untrusted code without kernel isolation and say nothing.
    choices: tuple[str, ...] | None = None
    # Numbers are rejected when negative; `positive` additionally rejects zero,
    # for the knobs where zero is not a weaker setting but a broken one (a 0s
    # timeout fails every gate instantly).
    positive: bool = False
    # The largest number accepted, where a larger one is not a stronger
    # setting but a meaningless one (a gain above the whole baseline, OMNI-284).
    maximum: float | None = None
    # An extra CLI spelling, for flags that predate this module.
    alias: str | None = None
    # Only the env var or the CLI flag may change it: the committed file holds
    # the default and nothing else, so turning it on is a choice made on the
    # host that runs the loop, never a committed edit (OMNI-132).
    host_only: bool = False

    @property
    def yaml_key(self) -> str:
        """The key as written in ``config.yml`` — tier prefix included."""
        return f"{self.tier.value}_{self.name}"

    @property
    def flag(self) -> str:
        """The derived CLI flag, e.g. ``sandbox.mode`` → ``--sandbox-mode``."""
        return f"--{self.section}-{self.name}".replace("_", "-")

    @property
    def path(self) -> str:
        """``section.name`` — how a key is addressed in code and in errors."""
        return f"{self.section}.{self.name}"


# --------------------------------------------------------------------------
# The schema — every knob the engine has
# --------------------------------------------------------------------------

# The SOFT-tier optimisation targets. Lives here rather than in sis/policy.py so
# that the default and the config key that overrides it cannot drift apart;
# `policy.DEFAULT_TARGET_PATHS` re-exports it, and both modules are FORBIDDEN,
# so the guarantee is unchanged by the move.
DEFAULT_TARGET_PATHS: tuple[str, ...] = (
    "runtime/target.py",
    "runtime/sort_target.py",
    # The first Class-2 target (contract `roman`). Unlike the two above, this
    # file does not exist yet — that is the point of feature construction, and
    # the tier has to be declared before the implementer may write it.
    "runtime/roman.py",
    # The working copy of the scenario generator (OMNI-34, D7): the simulator
    # the loop may improve. The pinned copy that generates gauntlet inputs is
    # specs/scenarios.py, FORBIDDEN with the rest of specs/.
    "runtime/scenarios.py",
    # The persistence predictor (OMNI-36), a Class-2 target like roman: absent
    # until an implementer writes it from specs/ca_price_persistence/.
    "runtime/ca_price_persistence.py",
    # The wholesale-price predictor (OMNI-163), Class 2: absent until built
    # from specs/ca_price_wholesale/.
    "runtime/ca_price_wholesale.py",
    # Its probabilistic sibling (OMNI-316, Phase C), likewise.
    "runtime/ca_price_wholesale_dist.py",
    # West Coast gasoline stocks four weeks ahead (OMNI-360), likewise.
    "runtime/wc_gasoline_stocks.py",
    # The retail price on the West Coast outside California (OMNI-364), likewise.
    "runtime/wc_price_ex_ca.py",
)

SCHEMA: tuple[Key, ...] = (
    # --- brakes: the CEO's spend authority. All forbidden: these are the only
    # thing standing between a bug and an unbounded API bill. -----------------
    Key("brakes", "budget_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 5.0,
        "SIS_BUDGET_USD", "Hard cap on total LLM spend, in USD."),
    Key("brakes", "breaker_threshold", ConfigTier.FORBIDDEN, Kind.INT, 3,
        "SIS_BREAKER_THRESHOLD",
        "Consecutive failed cycles that trip the circuit breaker."),
    Key("brakes", "max_cost_per_accepted_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 2.0,
        "SIS_MAX_COST_PER_ACCEPTED_USD",
        "Economics SLO: USD per accepted improvement before the loop is frozen."),
    Key("brakes", "slo_min_spend_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 0.50,
        "SIS_SLO_MIN_SPEND_USD",
        "Spend below which the economics SLO is not judged (too little signal)."),
    Key("brakes", "slo_failure_weight", ConfigTier.FORBIDDEN, Kind.FLOAT, 0.5,
        "SIS_SLO_FAILURE_WEIGHT",
        "How much a correct-but-over-budget cycle (reject gate `slo`) adds to the "
        "consecutive-failure streak; a correctness failure adds 1.0. In (0, 1].",
        positive=True),
    Key("brakes", "holdout_budget", ConfigTier.FORBIDDEN, Kind.INT, 50,
        "SIS_HOLDOUT_BUDGET",
        "Candidates a contract's held-out backtests may judge before the loop "
        "stops on it, unless the contract declares its own holdout_budget "
        "(OMNI-207, D5). Counted per held-out fixture from the episodic log; a "
        "new fixture starts at zero. Spent: a neutral stop and a page, no spend.",
        positive=True),
    Key("brakes", "holdout_rotation_min_weeks", ConfigTier.FORBIDDEN, Kind.INT, 13,
        "SIS_HOLDOUT_ROTATION_MIN_WEEKS",
        "Fresh weeks a rotated held-out fixture needs at least (OMNI-225, D5): "
        "weeks after the current held-out set's last, never judged. Fewer, and "
        "scripts/build_fixture.py --rotate refuses and says when enough will be out.",
        positive=True),
    Key("brakes", "holdout_count_repeats", ConfigTier.FORBIDDEN, Kind.BOOL, False,
        "SIS_HOLDOUT_COUNT_REPEATS",
        "Whether a candidate judged again on the same held-out fixture uses "
        "another holdout judgement, unless the contract declares its own "
        "holdout_count_repeats (OMNI-224). Off: each candidate counts once, so "
        "the 'already built' re-check of a merged module is free."),
    Key("brakes", "futility_retrains", ConfigTier.FORBIDDEN, Kind.INT, 3,
        "SIS_FUTILITY_RETRAINS",
        "Retrains in a row that a model-error trigger may start for one contract "
        "without the error improving, before it stops starting them and pages "
        "'likely missing input' (OMNI-228). Reset by `sis.admin reset-futility`, "
        "or by a change of the contract's inputs.",
        positive=True),
    Key("brakes", "futility_min_improvement", ConfigTier.FORBIDDEN, Kind.FLOAT, 0.05,
        "SIS_FUTILITY_MIN_IMPROVEMENT",
        "The fraction a retrain must cut the window's error by to count as an "
        "improvement (OMNI-228): 0.05 means the error after it is at most 95% of "
        "the error that started it. In [0, 1)."),

    # --- sandbox: how untrusted, generated code is contained. ----------------
    Key("sandbox", "mode", ConfigTier.FORBIDDEN, Kind.STR, "subprocess",
        "SIS_SANDBOX",
        "Isolation for generated code: 'subprocess' (soft) or 'docker' "
        "(kernel-enforced, --network none).",
        choices=("subprocess", "docker")),
    Key("sandbox", "image", ConfigTier.FORBIDDEN, Kind.STR, "sis-gauntlet:latest",
        "SIS_SANDBOX_IMAGE", "Container image for the docker sandbox."),
    Key("sandbox", "memory", ConfigTier.FORBIDDEN, Kind.STR, "1g",
        "SIS_SANDBOX_MEMORY", "Memory ceiling for a docker-sandboxed gate."),
    Key("sandbox", "cpus", ConfigTier.FORBIDDEN, Kind.STR, "2",
        "SIS_SANDBOX_CPUS", "CPU ceiling for a docker-sandboxed gate."),
    Key("sandbox", "timeout_seconds", ConfigTier.FORBIDDEN, Kind.FLOAT, 120.0,
        "SIS_GAUNTLET_TIMEOUT",
        "Wall-clock cap per gate — what contains an infinite loop in generated code.",
        positive=True),
    Key("sandbox", "allow_unsandboxed_llm", ConfigTier.FORBIDDEN, Kind.BOOL, False,
        "SIS_ALLOW_UNSANDBOXED_LLM",
        "Override the rule that a real (non-stub) proposer requires the docker "
        "sandbox. Lets untrusted code read host files; for deliberate risk only."),

    # --- policy: what the loop may rewrite. ----------------------------------
    Key("policy", "target_paths", ConfigTier.FORBIDDEN, Kind.STR_LIST,
        DEFAULT_TARGET_PATHS, "SIS_TARGET_PATHS",
        "Repo-relative paths in the SOFT tier — the designated optimisation "
        "targets. Guardrail paths always win over this list."),
    Key("policy", "allow_strict_changes", ConfigTier.FORBIDDEN, Kind.BOOL, False,
        "SIS_ALLOW_STRICT_CHANGES",
        "Let the loop propose changes to STRICT engine code (still requires "
        "human approval and a justification)."),
    # Who merges a verified feature PR into develop (OMNI-132). Never main.
    Key("policy", "feature_promotion", ConfigTier.FORBIDDEN, Kind.STR, "human",
        "SIS_FEATURE_PROMOTION",
        "Who merges a feature PR into develop: 'human' (a person, as always) or "
        "'ai' (the loop merges a PR its own review approved and every gate "
        "verified). Never into main. Set only by the env var or the CLI flag.",
        choices=("human", "ai"), host_only=True),
    # Who writes an adopted sensor's column into specs/ (OMNI-325).
    Key("policy", "sensor_adoption", ConfigTier.FORBIDDEN, Kind.STR, "human",
        "SIS_SENSOR_ADOPTION",
        "Who writes a staged sensor column into specs/: 'human' (a person "
        "promotes it) or 'auto_new_approved' (the loop promotes one new input "
        "column from an approved source, after a model passed on it from "
        "staging). Set only by the env var or the CLI flag.",
        choices=("human", "auto_new_approved"), host_only=True),

    # --- episodic: the dataset the system learns from. -----------------------
    # Forbidden for *every* transition, not merely for switching to 'none'. The
    # episodic log may outlast the target it was collected around and be the
    # most durable thing this project produces, so no backend change happens
    # without a human in the loop — not just no destructive one.
    Key("episodic", "store", ConfigTier.FORBIDDEN, Kind.STR, "jsonl",
        "SIS_EPISODIC_STORE",
        "Episodic/provenance backend: 'jsonl', 'duckdb', or 'none'.",
        choices=("jsonl", "duckdb", "none")),

    # --- adapters: which outside world the engine talks to. ------------------
    Key("adapters", "mode", ConfigTier.FORBIDDEN, Kind.STR, "memory",
        "SIS_ADAPTERS",
        "'memory' for in-process fakes, 'real' for Confluence/Jira/GitHub/AWS.",
        choices=("memory", "real")),
    Key("adapters", "env", ConfigTier.FORBIDDEN, Kind.STR, "local",
        "SIS_ENV", "Deployment: 'local' (file secrets) or 'aws' (Secrets Manager).",
        choices=("local", "aws")),
    Key("adapters", "secrets_file", ConfigTier.FORBIDDEN, Kind.STR,
        "secrets.local.yml", "SIS_SECRETS_FILE",
        "Path to the gitignored local secrets file."),
    Key("adapters", "aws_region", ConfigTier.FORBIDDEN, Kind.STR, "us-east-1",
        "SIS_AWS_REGION", "AWS region for Secrets Manager and cloud adapters."),
    Key("adapters", "aws_secret_id", ConfigTier.FORBIDDEN, Kind.OPT_STR, None,
        "SIS_AWS_SECRET_ID", "Secrets Manager secret id (required when env=aws)."),
    Key("adapters", "http_timeout_seconds", ConfigTier.SOFT, Kind.FLOAT, 30.0,
        "SIS_HTTP_TIMEOUT",
        "Per-request timeout for real-adapter HTTP calls.", positive=True),
    # Where a breaker trip, a spend-cap hit or a broken sandbox pages a human
    # (OMNI-62). Forbidden: a loop, or a console session, able to point it
    # elsewhere could silence the page that says the loop needs stopping.
    Key("adapters", "notify_sns_topic_arn", ConfigTier.FORBIDDEN, Kind.OPT_STR, None,
        "SIS_NOTIFY_SNS_TOPIC_ARN",
        "SNS topic that pages the operator. Unset: pages are only recorded in "
        "memory, and a real-adapter run warns that nobody will be paged."),
    # Where the run's dataset goes when the loop stops (OMNI-140). Forbidden for
    # the same reason as the pager: it decides where the audit trail lands.
    Key("adapters", "artifacts_bucket", ConfigTier.FORBIDDEN, Kind.OPT_STR, None,
        "SIS_ARTIFACTS_BUCKET",
        "S3 bucket that receives the episodic log, the operator audit, the "
        "console log and every LLM prompt and answer under runs/<start time>/, "
        "while the loop runs and when it stops. Unset: nothing is synced and "
        "nothing fails; the box's user_data sets it."),
    # Where the Gemini and OpenAI-compatible providers are reached (OMNI-275).
    # Forbidden: they decide where the prompts, and the key, are sent.
    Key("adapters", "gemini_base_url", ConfigTier.FORBIDDEN, Kind.STR,
        "https://generativelanguage.googleapis.com/v1beta", "SIS_GEMINI_BASE_URL",
        "Base URL of the 'gemini' LLM provider (the Gemini API). Its models "
        "still need a price row in sis/cost.py."),
    Key("adapters", "openai_base_url", ConfigTier.FORBIDDEN, Kind.STR,
        "https://api.openai.com/v1", "SIS_OPENAI_BASE_URL",
        "Base URL of the 'openai' LLM provider's Chat Completions API. Any server "
        "that speaks it may be named here (a local one too); its models still "
        "need a price row in sis/cost.py."),

    # --- proposer: who writes the candidate, and with what model. ------------
    # Strict rather than forbidden: switching proposer changes *who* writes the
    # code, which the sandbox rule already reacts to (a non-stub proposer
    # requires docker), so the dangerous direction is already blocked downstream.
    Key("proposer", "backend", ConfigTier.STRICT, Kind.STR, "stub",
        "SIS_PROPOSER",
        "'stub' for the offline hand-written candidate; anything else is a real "
        "LLM and is treated as untrusted."),
    Key("proposer", "llm_provider", ConfigTier.STRICT, Kind.STR, "anthropic",
        "SIS_LLM_PROVIDER", "LLM vendor backing a real proposer."),
    Key("proposer", "llm_model", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_LLM_MODEL", "Model id; unset uses the provider's default."),
    # Thinking tokens count toward the limit and are billed as output, so it
    # bounds the proposal's cost as well as its length. Above about 21000 the
    # SDK refuses a non-streaming call. The cycle reservation
    # (org.DEFAULT_ESTIMATE_USD) has to cover the default.
    Key("proposer", "output_limit", ConfigTier.STRICT, Kind.INT, 16000,
        "SIS_PROPOSER_OUTPUT_LIMIT",
        "Output token limit of one proposal, thinking included. An answer cut "
        "off at it is not judged.", positive=True),
    # Forbidden like the brakes (OMNI-219): it decides how much one cycle may
    # spend. Above output_limit, or a cut-off proposal is not retried. Above
    # llm.STREAMING_ABOVE the call is streamed.
    Key("proposer", "retry_output_limit", ConfigTier.FORBIDDEN, Kind.INT, 32000,
        "SIS_PROPOSER_RETRY_OUTPUT_LIMIT",
        "Output limit of the one retry a proposal cut off at output_limit gets. "
        "Cut off again, the run stops.", positive=True),
    # What a proposed forecast may remember of its exam (OMNI-226, sis.memorised).
    # Forbidden like the gates: these decide what a verdict is worth.
    Key("proposer", "embedded_numbers_max", ConfigTier.FORBIDDEN, Kind.INT, 100,
        "SIS_EMBEDDED_NUMBERS_MAX",
        "Numbers a module judged on held-out history may carry in its literals, "
        "text included. More is a table of remembered values, refused before it runs. "
        "A number of more than 6 digits counts once per 6.",
        positive=True),
    Key("proposer", "memorised_weeks", ConfigTier.FORBIDDEN, Kind.STR, "warn",
        "SIS_MEMORISED_WEEKS",
        "Held-out weeks from before the proposing model's training cutoff: 'warn' "
        "judges on all weeks and says how many are after it; 'refuse' judges only on "
        "those, and refuses a cycle with fewer than brakes.holdout_rotation_min_weeks.",
        choices=("warn", "refuse")),
    Key("proposer", "training_cutoffs", ConfigTier.FORBIDDEN, Kind.STR_LIST,
        DEFAULT_TRAINING_CUTOFFS, "SIS_TRAINING_CUTOFFS",
        "Training cutoff per model, one model=YYYY-MM-DD each: the last day the model "
        "may have read about. Vendors name a month; its last day is used."),
    # The workbench (OMNI-206): a real proposer building a feature with a
    # training split may run code on it in the docker sandbox before it
    # submits. Forbidden like the sandbox and the brakes: these decide what
    # model-written code may do and what one proposal may spend.
    Key("proposer", "workbench_runs", ConfigTier.FORBIDDEN, Kind.INT, 8,
        "SIS_WORKBENCH_RUNS",
        "Programs the proposer may run on the training split before it submits, "
        "one per turn. 0 turns the workbench off (one-shot proposals)."),
    Key("proposer", "workbench_run_seconds", ConfigTier.FORBIDDEN, Kind.FLOAT, 60.0,
        "SIS_WORKBENCH_RUN_SECONDS",
        "Wall time of one workbench run; a run past it is stopped.", positive=True),
    Key("proposer", "workbench_output_chars", ConfigTier.FORBIDDEN, Kind.INT, 6000,
        "SIS_WORKBENCH_OUTPUT_CHARS",
        "Characters of one run's output the proposer is shown; the rest is cut.",
        positive=True),
    Key("proposer", "workbench_wall_seconds", ConfigTier.FORBIDDEN, Kind.FLOAT, 900.0,
        "SIS_WORKBENCH_WALL_SECONDS",
        "Wall time of a whole workbench conversation; past it, the proposer must "
        "answer.", positive=True),
    # The cycle reserves this plus the review (org.workbench_estimate_usd), so
    # the budget must hold that for a workbench cycle to be approved.
    Key("proposer", "workbench_spend_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 1.5,
        "SIS_WORKBENCH_SPEND_USD",
        "What one proposal with the workbench may spend, its answer included. "
        "Checked on a worst case before each turn.", positive=True),
    Key("proposer", "workbench_turn_limit", ConfigTier.FORBIDDEN, Kind.INT, 8000,
        "SIS_WORKBENCH_TURN_LIMIT",
        "Output limit of a workbench turn that may run code, thinking included. "
        "The answer gets proposer.output_limit.", positive=True),

    # --- reviewer: which model reviews a feature before its PR opens (OMNI-275).
    # Strict like the proposer's: it picks who judges, not what passes.
    Key("reviewer", "llm_provider", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_REVIEWER_LLM_PROVIDER",
        "LLM vendor of the agent's own review. Unset: the proposer's provider."),
    Key("reviewer", "llm_model", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_REVIEWER_LLM_MODEL",
        "Model id of the agent's own review. Unset: the proposer's model if the "
        "provider is the proposer's, otherwise that provider's default."),

    # --- canary: how a candidate is judged against traffic. ------------------
    # Strict despite the asymmetry: turning the live canary *on* only adds rigour,
    # but the same key turns it off, and that removes a check.
    Key("canary", "backend", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_CANARY",
        "Experimental, frozen until omnitrack Phase E (OMNI-209). 'serve' judges "
        "the canary against real Ray Serve traffic; unset uses the legacy "
        "in-memory recording.",
        choices=("serve", "legacy")),
    # Strict: on, it serves every merge into develop as green and judges it
    # before it replaces blue; off removes that check.
    Key("canary", "develop_blue_green", ConfigTier.STRICT, Kind.BOOL, False,
        "SIS_DEVELOP_BLUE_GREEN",
        "Experimental, frozen until omnitrack Phase E (OMNI-209). "
        "In --loop mode, serve the head of develop as blue in a sandbox worker, "
        "deploy each observed merge as green and judge it on shadow traffic from "
        "the contract's oracle: a pass switches blue and green, a failure retires "
        "green, pages a human and opens a revert PR (OMNI-133). Class-1 contracts "
        "only."),

    # --- loop: pacing. Genuinely soft — nothing here weakens a check. --------
    Key("loop", "interval_seconds", ConfigTier.SOFT, Kind.FLOAT, 30.0,
        "SIS_LOOP_INTERVAL", "Seconds between cycles in --loop mode."),
    Key("loop", "max_cycles", ConfigTier.SOFT, Kind.OPT_INT, None,
        "SIS_LOOP_MAX_CYCLES", "Stop after N cycles; unset runs until signalled."),
    Key("loop", "feature_max_steps", ConfigTier.SOFT, Kind.INT, 3,
        "SIS_FEATURE_MAX_STEPS",
        "Accepted steps a feature branch collects before its one PR to the base "
        "branch opens; a step that finds no further gain ends the feature sooner "
        "(OMNI-130)."),
    # OMNI-134: off by default, and off is the fixed rule above word for word.
    Key("loop", "feature_dynamic_size", ConfigTier.SOFT, Kind.BOOL, False,
        "SIS_FEATURE_DYNAMIC_SIZE",
        "Let the steps' gains decide when a feature is finished instead of "
        "loop.feature_max_steps: it goes on while each step gains at least "
        "loop.feature_min_step_gain, stops when three gains in a row shrink, and "
        "never passes loop.feature_hard_cap. Off: the fixed step count."),
    Key("loop", "feature_hard_cap", ConfigTier.SOFT, Kind.INT, 8,
        "SIS_FEATURE_HARD_CAP",
        "Most steps one feature may hold with loop.feature_dynamic_size on, so a "
        "human can still review it in one sitting.", positive=True),
    Key("loop", "feature_min_step_gain", ConfigTier.SOFT, Kind.FLOAT, 0.05,
        "SIS_FEATURE_MIN_STEP_GAIN",
        "With loop.feature_dynamic_size on, a step that makes the target faster by "
        "less than this fraction of its baseline ends the feature.", maximum=1.0),
    # OMNI-142: off by default, and off is today's hold word for word. Strict:
    # it lets a cycle start beside an open PR.
    Key("loop", "hold_per_contract", ConfigTier.STRICT, Kind.BOOL, False,
        "SIS_HOLD_PER_CONTRACT",
        "A feature PR awaiting a human holds only its own contract's cycles, not "
        "every contract's. A PR whose contract its title does not name still "
        "holds them all. Off: any open PR of the loop's holds every cycle."),
    Key("loop", "review_max_rounds", ConfigTier.SOFT, Kind.INT, 3,
        "SIS_REVIEW_MAX_ROUNDS",
        "Reviews a finished feature may have before it is given up (OMNI-131). Its "
        "PR opens only after a review approves it; each review that asks for "
        "changes sends it back for one revision. A feature still not approved after "
        "this many is a counted failure, left on its branch with no PR. At least 1."),
    Key("loop", "converged_after", ConfigTier.SOFT, Kind.INT, 3,
        "SIS_LOOP_CONVERGED_AFTER",
        "Cycles in a row that found nothing to improve (no change, no gain) "
        "after which the loop stops: the target has converged. An inconclusive "
        "benchmark resets the count (OMNI-145). Not a breaker trip; nothing to "
        "reset (OMNI-138)."),
    Key("loop", "artifact_sync_every", ConfigTier.SOFT, Kind.INT, 1,
        "SIS_LOOP_ARTIFACT_SYNC_EVERY",
        "Cycles between syncs of the run's episodic log, audit, console log and LLM "
        "calls to adapters.artifacts_bucket; a killed process or a replaced box loses at "
        "most this many. 0 syncs only when the loop stops (OMNI-140)."),

    Key("loop", "stop_when_idle", ConfigTier.SOFT, Kind.BOOL, False,
        "SIS_LOOP_STOP_WHEN_IDLE",
        "Stop the loop at the first tick that starts no cycle (an operator's "
        "pause still idles): a batch run, such as the weekly AWS run with the "
        "model-error trigger, ends instead of polling for a breach that may be "
        "weeks away (OMNI-242). Off: the loop idles and polls every interval."),

    # Forbidden, unlike the pacing above: it multiplies what a step may spend
    # and how many held-out judgements it may use (OMNI-353).
    Key("loop", "parallel_candidates", ConfigTier.FORBIDDEN, Kind.INT, 1,
        "SIS_LOOP_PARALLEL_CANDIDATES",
        "How many candidates one step of a feature contract proposes at the same "
        "time (OMNI-212). They are judged one at a time, in the order they arrive, "
        "and the first to pass every gate gets the one PR. Fewer when the budget or "
        "the held-out judgements left do not cover that many. 1: one candidate per "
        "step.", positive=True, maximum=4),

    # What starts a cycle in --loop mode (OMNI-197). Strict, unlike the pacing
    # above: the model-error trigger decides when LLM budget is spent.
    Key("loop", "trigger", ConfigTier.STRICT, Kind.STR, "repeat",
        "SIS_LOOP_TRIGGER",
        "What starts a cycle in --loop mode: 'repeat' runs the contract's canned "
        "proposal every interval; 'model-error' runs one only when the predictor's "
        "scored error series is in sustained breach of model_error.* (OMNI-197). "
        "With no contract chosen it watches every declared modelled actor in one "
        "loop, a budget share each (OMNI-358). "
        "The brakes, spend cap and breaker apply either way.",
        choices=("repeat", "model-error")),

    # --- model_error: when the predictor is wrong enough to act (OMNI-197, D9).
    # Read only with loop.trigger model-error. Strict: they decide when LLM
    # budget is spent. Tight early (refine often until there is a good base),
    # loose later (leave the model alone until its errors can't be ignored):
    # docs/ENGINE_RULES.md has the two settings.
    Key("model_error", "mae_budget", ConfigTier.STRICT, Kind.FLOAT, 0.10,
        "SIS_MODEL_ERROR_MAE_BUDGET",
        "Acceptable error: a window's mean absolute error above this, in the "
        "series' unit (dollars per gallon for the California price), is an "
        "error-budget breach. A sustained one pages and starts a cycle.",
        positive=True),
    Key("model_error", "breach_weeks", ConfigTier.STRICT, Kind.INT, 8,
        "SIS_MODEL_ERROR_BREACH_WEEKS",
        "How long: weeks the error may stay out of bounds before a cycle starts, "
        "counted in whole windows that share no week (a spike never starts one).",
        positive=True),
    Key("model_error", "skill_floor", ConfigTier.STRICT, Kind.FLOAT, 0.0,
        "SIS_MODEL_ERROR_SKILL_FLOOR",
        "Skill against climatology below this, sustained for breach_weeks, starts "
        "a cycle without a page: headroom a code change could recover. 0 means "
        "no better than climatology; below 1."),
    Key("model_error", "window_weeks", ConfigTier.STRICT, Kind.INT, 4,
        "SIS_MODEL_ERROR_WINDOW_WEEKS",
        "Weeks in one judged window, skipped weeks included.", positive=True),
    Key("model_error", "min_weeks", ConfigTier.STRICT, Kind.INT, 3,
        "SIS_MODEL_ERROR_MIN_WEEKS",
        "Scored weeks a window needs before it can be in breach; fewer is never "
        "a breach. At most window_weeks.", positive=True),

    # --- sensor: where readings of the modelled world come from (OMNI-31). ---
    # Forbidden, like adapters.mode, and for a sharper reason: real data is the
    # evidence a promotion needs (D4), so a loop that could switch itself to
    # the simulator would be choosing its own exam.
    Key("sensor", "backend", ConfigTier.FORBIDDEN, Kind.STR, "sim",
        "SIS_SENSOR",
        "'sim' replays a canned trace, with no network; 'real' reads EIA's "
        "petroleum data as scripts/capture_sensor.py captured it (OMNI-33). "
        "Passed to a consumer as an argument, never read from the environment "
        "inside an actor.",
        choices=("sim", "real")),

    # --- discovery: the sensor researcher (OMNI-323). ------------------------
    # It searches the web for sources that could explain the weeks the twin
    # can't, pre-scans their licences and files a proposal; it reads no data.
    # Its spend and reach are forbidden like the brakes; where it files is not.
    Key("discovery", "proposal_project", ConfigTier.STRICT, Kind.STR, "TES",
        "SIS_DISCOVERY_PROPOSAL_PROJECT",
        "Jira project key the sensor researcher files its proposals in."),
    Key("discovery", "proposal_assignee", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_DISCOVERY_PROPOSAL_ASSIGNEE",
        "Jira account id a sensor proposal is assigned to, the person who approves "
        "licences. Unset: unassigned."),
    Key("discovery", "research_spend_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 5.0,
        "SIS_DISCOVERY_RESEARCH_SPEND_USD",
        "What one research run may spend on the model and on searches, or what "
        "brakes.budget_usd has left if less, checked on a worst case before each "
        "call. A run that would pass it files what it has and says it stopped on "
        "budget.", positive=True),
    Key("discovery", "research_min_ratio", ConfigTier.FORBIDDEN, Kind.FLOAT, 1.0,
        "SIS_DISCOVERY_RESEARCH_MIN_RATIO",
        "How serious a change must be before a paid search for a new sensor: an "
        "unexplained week is researched only when its miss is at least this many "
        "times its shock threshold. A week the futility stop named is researched "
        "whatever its miss (1.0: every week on the worklist).", positive=True),
    Key("discovery", "research_max_tries", ConfigTier.FORBIDDEN, Kind.INT, 2,
        "SIS_DISCOVERY_RESEARCH_MAX_TRIES",
        "Paid research runs a week may get without a usable answer; after that it "
        "is not paid for again.", positive=True),
    Key("discovery", "research_max_searches", ConfigTier.FORBIDDEN, Kind.INT, 8,
        "SIS_DISCOVERY_RESEARCH_MAX_SEARCHES",
        "Web searches one research run may make."),
    Key("discovery", "research_max_fetches", ConfigTier.FORBIDDEN, Kind.INT, 16,
        "SIS_DISCOVERY_RESEARCH_MAX_FETCHES",
        "Pages (documentation and licence pages, never data) one research run may "
        "fetch."),
    Key("discovery", "research_turn_limit", ConfigTier.FORBIDDEN, Kind.INT, 8000,
        "SIS_DISCOVERY_RESEARCH_TURN_LIMIT",
        "Output token limit of one researcher turn, thinking included; the final "
        "proposal gets twice it.", positive=True),
    Key("discovery", "research_page_chars", ConfigTier.FORBIDDEN, Kind.INT, 8000,
        "SIS_DISCOVERY_RESEARCH_PAGE_CHARS",
        "Characters of a fetched page the researcher is shown; the rest is cut.",
        positive=True),
    Key("discovery", "search_model", ConfigTier.STRICT, Kind.STR, "claude-haiku-4-5",
        "SIS_DISCOVERY_SEARCH_MODEL",
        "Model that runs Anthropic's web search for the researcher's search port. "
        "Needs a price row in sis/cost.py."),
    Key("discovery", "scout_max_fetches", ConfigTier.FORBIDDEN, Kind.INT, 40,
        "SIS_DISCOVERY_SCOUT_MAX_FETCHES",
        "Data pages one scout run may fetch from approved sources, all sources together.",
        positive=True),
    Key("discovery", "scout_max_fetches_per_source", ConfigTier.FORBIDDEN, Kind.INT, 8,
        "SIS_DISCOVERY_SCOUT_MAX_FETCHES_PER_SOURCE",
        "Data pages one scout run may fetch from one approved source.", positive=True),
    Key("discovery", "text_spend_usd", ConfigTier.FORBIDDEN, Kind.FLOAT, 0.5,
        "SIS_DISCOVERY_TEXT_SPEND_USD",
        "Most one text-signals run may spend extracting flags from approved text "
        "sources, reserved under the hard spend cap first.", positive=True),
    Key("discovery", "text_max_documents", ConfigTier.FORBIDDEN, Kind.INT, 20,
        "SIS_DISCOVERY_TEXT_MAX_DOCUMENTS",
        "Documents one text-signals run may send to the model, all sources together.",
        positive=True),
    Key("discovery", "text_doc_chars", ConfigTier.FORBIDDEN, Kind.INT, 12000,
        "SIS_DISCOVERY_TEXT_DOC_CHARS",
        "Characters of a document the extractor is shown; the rest is cut.", positive=True),
    Key("discovery", "text_output_limit", ConfigTier.FORBIDDEN, Kind.INT, 8000,
        "SIS_DISCOVERY_TEXT_OUTPUT_LIMIT",
        "Output token limit of one extraction, thinking included.", positive=True),
    Key("researcher", "llm_provider", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_RESEARCHER_LLM_PROVIDER",
        "LLM vendor of the sensor researcher. Unset: the proposer's provider."),
    Key("researcher", "llm_model", ConfigTier.STRICT, Kind.OPT_STR, None,
        "SIS_RESEARCHER_LLM_MODEL",
        "Model id of the sensor researcher. Unset: the proposer's model if the "
        "provider is the proposer's, otherwise that provider's default."),

    # --- contracts: which target a cycle optimises. --------------------------
    Key("contracts", "default", ConfigTier.SOFT, Kind.OPT_STR, None,
        "SIS_CONTRACT",
        "Default contract name; --contract still overrides it per cycle.",
        alias="--contract"),

    # --- frontend: the operator UI (OMNI-28). --------------------------------
    # Everything that decides *who gets in* is forbidden, because this is the
    # one section describing the tool that edits this file. A login list an
    # authenticated operator could append to is not an allowlist, and an auth
    # mode reachable from inside a session is not authentication.
    Key("frontend", "auth", ConfigTier.FORBIDDEN, Kind.STR, "github",
        "SIS_FRONTEND_AUTH",
        "Operator UI authentication: 'github' (OAuth) or 'none'. 'none' is "
        "refused unless the UI is bound to loopback.",
        choices=("github", "none")),
    Key("frontend", "allowed_logins", ConfigTier.FORBIDDEN, Kind.STR_LIST, (),
        "SIS_FRONTEND_ALLOWED_LOGINS",
        "GitHub logins permitted to use the operator UI. Empty denies everyone: "
        "an allowlist that defaults to 'anyone' only looks like a control."),
    Key("frontend", "bind", ConfigTier.FORBIDDEN, Kind.STR, "127.0.0.1",
        "SIS_FRONTEND_BIND",
        "Interface the operator UI listens on. Loopback by default; a public "
        "bind is what makes 'auth: none' refuse to start."),
    Key("frontend", "port", ConfigTier.SOFT, Kind.INT, 8080,
        "SIS_FRONTEND_PORT",
        "Port the operator UI listens on inside the container. TLS terminates "
        "in front of it (see docs/OPERATOR_FRONTEND.md).", positive=True),
)

SECTIONS: tuple[str, ...] = tuple(dict.fromkeys(key.section for key in SCHEMA))

_BY_PATH: dict[str, Key] = {key.path: key for key in SCHEMA}
_BY_FLAG: dict[str, Key] = {key.flag: key for key in SCHEMA}
_BY_FLAG.update({key.alias: key for key in SCHEMA if key.alias})
# `--canary` predates the derived `--canary-backend` and means the same thing;
# declared here rather than as an `alias` because it collides with its own
# section name, which the derived-flag rule would otherwise produce twice.
_BY_FLAG["--canary"] = _BY_PATH["canary.backend"]


def key_for(path: str) -> Key:
    """The schema entry named ``section.name``. Raises on an unknown path."""
    try:
        return _BY_PATH[path]
    except KeyError:
        raise KeyError(f"unknown config key {path!r}") from None


# --------------------------------------------------------------------------
# Parsing a raw value from any layer
# --------------------------------------------------------------------------

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def label_for(key: Key, origin: Source) -> str:
    """How to name *key* in an error, given which layer supplied the value.

    An operator who typed ``SIS_BUDGET_USD=0.1O`` needs to be told about
    ``SIS_BUDGET_USD`` — naming the internal dotted path would send them looking
    in the wrong place for something they never set.
    """
    if origin is Source.ENV:
        return key.env
    if origin is Source.CLI:
        return key.flag
    if origin is Source.FILE:
        return f"{CONFIG_FILE.name}: {key.section}.{key.yaml_key}"
    return key.path


def _parse_bool(label: str, raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    # Loud, not lenient. The old `== "1"` test made SIS_ALLOW_STRICT_CHANGES=yes
    # mean "disabled", which is the safe direction but an invisible one: the
    # operator believes they enabled something and nothing says otherwise.
    raise ValueError(
        f"{label}={raw!r} is not a boolean "
        f"(use one of {sorted(_TRUE)} / {sorted(_FALSE)})"
    )


def _parse_number(key: Key, label: str, raw: object) -> float | int:
    cast: Any = int if key.kind in (Kind.INT, Kind.OPT_INT) else float
    if isinstance(raw, bool):  # bool is an int subclass; 'true' is not a budget
        raise ValueError(f"{label}={raw!r} is not a number")
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label}={raw!r} is not a valid number") from None
    # A threshold compared with NaN is never crossed, so `nan` turned the spend
    # cap off; an infinite one is the same (L17, OMNI-66).
    if not math.isfinite(value):
        raise ValueError(f"{label}={raw!r} must be a finite number")
    # A mistyped spend cap must never quietly become the permissive default —
    # the reason this validation exists at all (KNOWN_ISSUES.md M5).
    if value < 0:
        raise ValueError(f"{label}={raw!r} must not be negative")
    if key.positive and value == 0:
        raise ValueError(f"{label}={raw!r} must be positive")
    if key.maximum is not None and value > key.maximum:
        raise ValueError(f"{label}={raw!r} must be at most {key.maximum:g}")
    number: float | int = value
    return number


# Unicode categories no config string has a reason to contain: control
# characters (newline, tab, NUL, ESC), lone surrogates, and the two Unicode
# line/paragraph separators, which YAML treats as line breaks. A newline in a
# value is how a `soft_` edit once grew a second `brakes:` section (OMNI-52).
_FORBIDDEN_CHAR_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})


def _reject_control_chars(label: str, text: str) -> str:
    for ch in text:
        if unicodedata.category(ch) in _FORBIDDEN_CHAR_CATEGORIES:
            # The code point, not the value: the value is what was refused.
            raise ValueError(
                f"{label} contains a control character (U+{ord(ch):04X}); "
                "config strings are single-line text"
            )
    return text


def _parse_str_list(label: str, raw: object) -> tuple[str, ...]:
    parts: list[str]
    if isinstance(raw, list | tuple):
        parts = [_reject_control_chars(label, str(item)) for item in raw]
    else:
        parts = _reject_control_chars(label, str(raw)).split(",")
    return tuple(
        # removeprefix, not lstrip("./") — lstrip strips `.`/`/` *characters*,
        # mangling ".github/x" → "github/x" and "../x" → "x".
        part.strip().replace("\\", "/").removeprefix("./")
        for part in parts
        if part.strip()
    )


def parse_value(key: Key, raw: object, origin: Source = Source.DEFAULT) -> Any:
    """Coerce *raw* — a YAML scalar, an env string, or a CLI string — to *key*'s type.

    Raises :class:`ValueError` naming the layer *origin* came from, so a bad
    value points at the thing the operator actually has to fix rather than
    surfacing three frames later as a confusing ``TypeError``.
    """
    label = label_for(key, origin)
    optional = key.kind in (Kind.OPT_STR, Kind.OPT_INT)
    # `null` in YAML and an empty string in the env/CLI layers both mean "not
    # set" for an optional key — and must short-circuit before any type or
    # choices check, since "unset" is not one of the choices.
    if optional and (raw is None or (isinstance(raw, str) and raw == "")):
        return None
    if raw is None:
        raise ValueError(f"{label} has no value (null), and is not optional")

    if key.kind is Kind.BOOL:
        return _parse_bool(label, raw)
    if key.kind in (Kind.INT, Kind.OPT_INT, Kind.FLOAT):
        return _parse_number(key, label, raw)
    if key.kind is Kind.STR_LIST:
        return _parse_str_list(label, raw)

    text = _reject_control_chars(label, str(raw))
    if key.choices is not None and text not in key.choices:
        raise ValueError(f"{label}={raw!r} is not one of {list(key.choices)}")
    return text


# --------------------------------------------------------------------------
# The file layer
# --------------------------------------------------------------------------


def _read_yaml(path: Path, text: str) -> dict[str, Any]:
    try:
        import yaml  # lazy: an optional dep (`poetry install --with real`)
    except ModuleNotFoundError:
        # YAML is a superset of JSON, so a JSON-shaped config still loads
        # without the dependency. Same fallback as sis.settings.
        try:
            data: Any = json.loads(text)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"{path} needs PyYAML to parse (poetry install --with real), "
                "or must be written as JSON"
            ) from None
    else:
        data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a top-level mapping of sections")
    return dict(data)


def load_file(path: Path | None = None) -> dict[str, Any]:
    """Parse a config file into ``{"section.name": raw_value}``.

    Validates as it goes, and every failure is loud:

    - an unknown section or key — a typo'd ``forbidden_budget_used`` that is
      silently ignored is a spend cap that silently does not apply;
    - a **wrong tier prefix** — writing ``soft_budget_usd`` is an attempt to
      relabel how strongly a key is protected, and it must not be possible to
      do that by editing the file the key lives in.
    """
    resolved = CONFIG_FILE if path is None else path
    if not resolved.exists():
        return {}
    return load_text(resolved.read_text(encoding="utf-8"), resolved)


def load_text(text: str, resolved: Path) -> dict[str, Any]:
    """:func:`load_file` on text already in memory; *resolved* names it in errors.

    Exists so a writer can parse what it is about to write *before* writing it
    (:func:`sis.operator.save_edits`, OMNI-52).
    """
    raw = _read_yaml(resolved, text)

    by_yaml_key = {(k.section, k.yaml_key): k for k in SCHEMA}
    known_names = {(k.section, k.name): k for k in SCHEMA}
    out: dict[str, Any] = {}
    for section, body in raw.items():
        if section not in SECTIONS:
            raise ValueError(
                f"{resolved}: unknown section {section!r} (known: {list(SECTIONS)})"
            )
        if not isinstance(body, dict):
            raise ValueError(f"{resolved}: section {section!r} must be a mapping")
        for yaml_key, value in body.items():
            key = by_yaml_key.get((str(section), str(yaml_key)))
            if key is None:
                _reject_unknown_key(resolved, str(section), str(yaml_key), known_names)
            else:
                parsed = parse_value(key, value, Source.FILE)
                if key.host_only and parsed != key.default:
                    raise ValueError(
                        f"{resolved}: {section}.{yaml_key} may only be "
                        f"{key.default!r} here; set it with {key.env} or {key.flag} "
                        "on the host that runs the loop")
                out[key.path] = parsed
    return out


def _reject_unknown_key(
    path: Path, section: str, yaml_key: str, known: Mapping[tuple[str, str], Key]
) -> None:
    """Explain *why* a key is unknown: a typo, or a tier that was changed."""
    for tier in ConfigTier:
        stripped = yaml_key.removeprefix(f"{tier.value}_")
        if stripped == yaml_key:
            continue
        declared = known.get((section, stripped))
        if declared is not None:
            raise ValueError(
                f"{path}: {section}.{yaml_key} has the wrong tier prefix — "
                f"{stripped!r} is declared {declared.tier.value!r}, so it must be "
                f"written {declared.yaml_key!r}. A key's protection level is set "
                "in sis/config.py, not by how it is spelled here."
            )
    expected = sorted(k.yaml_key for (sec, _), k in known.items() if sec == section)
    raise ValueError(
        f"{path}: unknown key {section}.{yaml_key} (known in {section}: {expected})"
    )


_FILE_CACHE: dict[str, Any] | None = None


def file_layer() -> Mapping[str, Any]:
    """The parsed ``config.yml``, read once per process.

    Cached because a running loop must not change behaviour half-way through
    because someone saved the file — operator edits land on restart. Tests and
    tools that need a re-read call :func:`reset_config_cache`.
    """
    global _FILE_CACHE
    if _FILE_CACHE is None:
        _FILE_CACHE = load_file()
    return _FILE_CACHE


def reset_config_cache() -> None:
    """Drop the cached file layer — for tests and tools that rewrite the file."""
    global _FILE_CACHE
    _FILE_CACHE = None


# --------------------------------------------------------------------------
# The CLI layer
# --------------------------------------------------------------------------

_CLI_OVERRIDES: dict[str, Any] = {}


def parse_cli(argv: list[str], own: Collection[str] | None = None) -> dict[str, Any]:
    """Extract ``--section-name value`` (or ``--section-name=value``) overrides from *argv*.

    Every schema key gets a flag for free, plus the two aliases that predate
    this module (``--contract``, ``--canary``).

    *own* names the caller's mode flags (``--loop``, ``--show-config``). Given
    it, any other argument is refused with the nearest flag's name: a
    mistyped ``--brakes-budget-us 0.05`` used to be skipped and the run went
    on with the default (OMNI-271). Without it, unknown arguments are left for
    a caller that parses them itself.

    A flag with nothing after it, or another flag after it, raises rather than
    swallowing the next flag as its value, which is how ``main.py``'s
    hand-rolled parser behaved and is worth keeping.
    """
    out: dict[str, Any] = {}
    index = 0
    while index < len(argv):
        arg = argv[index]
        flag, joined, inline = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        key = _BY_FLAG.get(flag)
        if key is None:
            if own is not None and arg not in own:
                raise SystemExit(_unknown_flag(arg, own))
            index += 1
            continue
        if joined:
            value, index = inline, index + 1
        else:
            if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                raise SystemExit(f"{flag} needs a value")
            value, index = argv[index + 1], index + 2
        out[key.path] = parse_value(key, value, Source.CLI)
    return out


def _unknown_flag(arg: str, own: Collection[str]) -> str:
    """Why *arg* is refused, naming the flag it was most likely meant to be."""
    flag = arg.partition("=")[0]
    near = difflib.get_close_matches(flag, [*_BY_FLAG, *own], n=1, cutoff=0.75)
    hint = f"; did you mean {near[0]}?" if near else ""
    what = "unknown flag" if arg.startswith("-") else "unexpected argument"
    return f"{what} {arg!r}{hint} (every config key's flag: main.py --show-config)"


def apply_cli_overrides(overrides: Mapping[str, Any]) -> None:
    """Install CLI overrides for this process **and for actors created after this**.

    Call before :func:`sis.org.bootstrap`. The role actors are detached Ray
    actors in their own OS processes: they snapshot the driver's environment at
    creation and never see a later change, so an override kept only in this
    module's memory would configure the driver and silently leave the actor that
    runs the gauntlet on the old value. Writing through to ``os.environ`` is
    what makes ``--sandbox-mode docker`` mean what it says.

    The in-process overlay is kept as well, so :func:`effective` can still
    report ``cli`` rather than ``env`` as the source.
    """
    for path, value in overrides.items():
        key = key_for(path)
        _CLI_OVERRIDES[path] = value
        os.environ[key.env] = _to_env_string(value)


def _to_env_string(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return ",".join(str(item) for item in value)
    return "" if value is None else str(value)


def clear_cli_overrides() -> None:
    """Drop the CLI overlay (not the environment) — for tests."""
    _CLI_OVERRIDES.clear()


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    key: Key
    value: Any
    source: Source


def resolve(key: Key, *, env: Mapping[str, str] | None = None) -> Resolved:
    """Apply the precedence chain to one key: CLI > env > file > default."""
    if key.path in _CLI_OVERRIDES:
        return Resolved(key, _CLI_OVERRIDES[key.path], Source.CLI)

    environ = os.environ if env is None else env
    raw = environ.get(key.env)
    if raw is not None and raw != "":
        return Resolved(key, parse_value(key, raw, Source.ENV), Source.ENV)

    layer = file_layer()
    if key.path in layer:
        return Resolved(key, layer[key.path], Source.FILE)

    return Resolved(key, key.default, Source.DEFAULT)


def get(path: str, *, env: Mapping[str, str] | None = None) -> Any:
    """The effective value of one key, by dotted path."""
    return resolve(key_for(path), env=env).value


def effective(env: Mapping[str, str] | None = None) -> list[Resolved]:
    """Every key with its value **and where that value came from**.

    The model an operator UI renders: the tier says whether a key may be
    edited, the source says whether editing ``config.yml`` would even take
    effect — a key currently supplied by an environment variable will keep
    winning until that variable goes away.
    """
    return [resolve(key, env=env) for key in SCHEMA]


# --------------------------------------------------------------------------
# Typed views
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BrakesConfig:
    budget_usd: float
    breaker_threshold: int
    max_cost_per_accepted_usd: float
    slo_min_spend_usd: float
    slo_failure_weight: float
    holdout_budget: int
    holdout_rotation_min_weeks: int
    holdout_count_repeats: bool
    futility_retrains: int
    futility_min_improvement: float


@dataclass(frozen=True)
class SandboxConfig:
    mode: str
    image: str
    memory: str
    cpus: str
    timeout_seconds: float
    allow_unsandboxed_llm: bool


@dataclass(frozen=True)
class PolicyConfig:
    target_paths: tuple[str, ...]
    allow_strict_changes: bool
    feature_promotion: str
    sensor_adoption: str


@dataclass(frozen=True)
class EpisodicConfig:
    store: str


@dataclass(frozen=True)
class AdaptersConfig:
    mode: str
    env: str
    secrets_file: str
    aws_region: str
    aws_secret_id: str | None
    http_timeout_seconds: float
    notify_sns_topic_arn: str | None
    artifacts_bucket: str | None
    gemini_base_url: str
    openai_base_url: str


@dataclass(frozen=True)
class ProposerConfig:
    backend: str
    llm_provider: str
    llm_model: str | None
    output_limit: int
    retry_output_limit: int
    embedded_numbers_max: int
    memorised_weeks: str
    training_cutoffs: tuple[str, ...]
    workbench_runs: int
    workbench_run_seconds: float
    workbench_output_chars: int
    workbench_wall_seconds: float
    workbench_spend_usd: float
    workbench_turn_limit: int


@dataclass(frozen=True)
class ReviewerConfig:
    llm_provider: str | None
    llm_model: str | None


@dataclass(frozen=True)
class CanaryConfig:
    backend: str | None
    develop_blue_green: bool


@dataclass(frozen=True)
class LoopConfig:
    interval_seconds: float
    max_cycles: int | None
    feature_max_steps: int
    feature_dynamic_size: bool
    feature_hard_cap: int
    feature_min_step_gain: float
    hold_per_contract: bool
    review_max_rounds: int
    converged_after: int
    artifact_sync_every: int
    stop_when_idle: bool
    parallel_candidates: int
    trigger: str


@dataclass(frozen=True)
class ModelErrorConfig:
    mae_budget: float
    breach_weeks: int
    skill_floor: float
    window_weeks: int
    min_weeks: int


@dataclass(frozen=True)
class SensorConfig:
    backend: str


@dataclass(frozen=True)
class DiscoveryConfig:
    proposal_project: str
    proposal_assignee: str | None
    research_spend_usd: float
    research_min_ratio: float
    research_max_tries: int
    research_max_searches: int
    research_max_fetches: int
    research_turn_limit: int
    research_page_chars: int
    search_model: str
    scout_max_fetches: int
    scout_max_fetches_per_source: int
    text_spend_usd: float
    text_max_documents: int
    text_doc_chars: int
    text_output_limit: int


@dataclass(frozen=True)
class ResearcherConfig:
    llm_provider: str | None
    llm_model: str | None


@dataclass(frozen=True)
class ContractsConfig:
    default: str | None


@dataclass(frozen=True)
class FrontendConfig:
    auth: str
    allowed_logins: tuple[str, ...]
    bind: str
    port: int


@dataclass(frozen=True)
class Config:
    """The whole effective configuration, frozen."""

    brakes: BrakesConfig
    sandbox: SandboxConfig
    policy: PolicyConfig
    episodic: EpisodicConfig
    adapters: AdaptersConfig
    proposer: ProposerConfig
    reviewer: ReviewerConfig
    canary: CanaryConfig
    loop: LoopConfig
    model_error: ModelErrorConfig
    sensor: SensorConfig
    discovery: DiscoveryConfig
    researcher: ResearcherConfig
    contracts: ContractsConfig
    frontend: FrontendConfig


def _section(name: str, env: Mapping[str, str] | None) -> dict[str, Any]:
    return {
        key.name: resolve(key, env=env).value
        for key in SCHEMA
        if key.section == name
    }


def config(*, env: Mapping[str, str] | None = None) -> Config:
    """Build the typed configuration by resolving every key.

    Not cached: resolution is a handful of dict lookups over an already-parsed
    file layer, and reading the environment at the point of use is exactly what
    the ~27 ``os.getenv`` calls this replaced did. Keeping that means a test
    that sets an environment variable still sees it, and the engine gains one
    schema without gaining a new lifecycle to reason about. The *file* layer is
    the one that is frozen (see :func:`file_layer`).
    """
    return Config(
        brakes=BrakesConfig(**_section("brakes", env)),
        sandbox=SandboxConfig(**_section("sandbox", env)),
        policy=PolicyConfig(**_section("policy", env)),
        episodic=EpisodicConfig(**_section("episodic", env)),
        adapters=AdaptersConfig(**_section("adapters", env)),
        proposer=ProposerConfig(**_section("proposer", env)),
        reviewer=ReviewerConfig(**_section("reviewer", env)),
        canary=CanaryConfig(**_section("canary", env)),
        loop=LoopConfig(**_section("loop", env)),
        model_error=ModelErrorConfig(**_section("model_error", env)),
        sensor=SensorConfig(**_section("sensor", env)),
        discovery=DiscoveryConfig(**_section("discovery", env)),
        researcher=ResearcherConfig(**_section("researcher", env)),
        contracts=ContractsConfig(**_section("contracts", env)),
        frontend=FrontendConfig(**_section("frontend", env)),
    )


# --------------------------------------------------------------------------
# Rendering the committed file
# --------------------------------------------------------------------------


def _render_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    # json.dumps, never f'"{value}"': a JSON string is a valid YAML
    # double-quoted scalar with its quotes, backslashes and control characters
    # escaped. Unescaped, one `"` broke the file and a newline injected a whole
    # section (OMNI-52, M12).
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_quote(str(item)) for item in value) + "]"
    if isinstance(value, str):
        return _quote(value)
    return str(value)


def _quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _wrap(text: str, width: int, prefix: str) -> Iterator[str]:
    words = text.split()
    line = ""
    for word in words:
        candidate = word if not line else f"{line} {word}"
        if line and len(prefix) + len(candidate) > width:
            yield prefix + line
            line = word
        else:
            line = candidate
    if line:
        yield prefix + line


def render_config_file(values: Mapping[str, Any] | None = None) -> str:
    """Render ``config.yml`` from the schema — tiers, docs, and values.

    *values* maps ``section.name`` to the value to write; anything absent falls
    back to the key's built-in default. Passing nothing renders a pristine
    defaults file, which is what ``--write`` does for a fresh checkout.

    The **structure** is generated rather than hand-maintained so it cannot
    drift from the code: ``tests/test_config.py`` re-renders the committed file
    from its own values and compares, which catches an added or removed key, a
    stale doc comment, a wrong tier prefix or reordering. It deliberately does
    not pin the values, because the operator UI (OMNI-28) writes them here.
    What *is* still pinned is that no ``forbidden_`` key may drift from its
    default, so deleting this file can never weaken a guardrail.
    """
    chosen = {} if values is None else values
    lines = [
        "# config.yml — every knob the engine has, with its default.",
        "#",
        "# GENERATED FROM sis/config.py. Do not hand-edit the structure: run",
        "#     poetry run python -m sis.config --write",
        "# after changing SCHEMA. Values may be edited; keys and comments may not.",
        "#",
        "# Precedence: CLI flag > environment variable > this file > built-in default.",
        "#",
        "# The prefix on each key is its protection tier, and it governs what a",
        "# *human* may change through the operator UI — forbidden_ is not editable",
        "# there at all, strict_ needs an explicit confirmation, soft_ is free. The",
        "# self-improvement loop cannot write this file at any tier: it is",
        "# POLICY-FORBIDDEN (sis/policy.py), like the gauntlet and the contracts.",
        "#",
        "# Secrets do NOT belong here — this file is committed. See secrets.example.yml.",
    ]
    for section in SECTIONS:
        lines.append("")
        lines.append(f"{section}:")
        for key in SCHEMA:
            if key.section != section:
                continue
            lines.extend(_wrap(key.doc, 88, "  # "))
            lines.append(f"  # env: {key.env}   flag: {key.flag}")
            value = chosen.get(key.path, key.default)
            lines.append(f"  {key.yaml_key}: {_render_scalar(value)}")
    return "\n".join(lines) + "\n"


def _main() -> None:
    import sys

    if "--write" in sys.argv:
        # Re-render around the values already in the file, so adding a key to
        # SCHEMA does not silently reset every knob an operator has set.
        write_text_atomic(CONFIG_FILE, render_config_file(load_file()))
        print(f"wrote {CONFIG_FILE}")
        return
    for item in effective():
        print(f"{item.key.path:<38} {str(item.value):<24} "
              f"[{item.key.tier.value}, from {item.source.value}]")


if __name__ == "__main__":
    _main()
