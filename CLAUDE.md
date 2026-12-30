# Self-Improving Server (Python + Ray) — "omnibase"

Loaded into every session, so short (a test caps it at 200 lines): one line
per rule, detail in `docs/ENGINE_RULES.md`, history in `CHANGELOG.md` and
Jira, never here or in a docstring.

**Read when you need it:**
- `DESIGN.md`: the brief. `ACTORS.md`: roles, ports and the self-model.
- `docs/ENGINE_RULES.md`: every rule below in full. Read the section before changing the code it covers.
- `docs/CODE_TOUR.md`: Python + Ray walkthrough. `CONTRIBUTING.md`: contributor flow.
- `docs/CLASS2_CONTRACT.md`: feature contracts. `docs/STAGED_DELIVERY.md`: feature → develop → main, the sandbox worker, develop blue/green, the agent's own review.
- `docs/OMNITRACK_VISION.md`: what comes next and decisions D0–D12. Read it before designing anything the twin touches.
- `docs/DELIVERY_CONTRACT.md`: design (not built) for delivering a Jira ticket's acceptance criteria as a contract (OMNI-193).
- `docs/SENSOR_RUNBOOK.md`: capture, replay and fixtures. `docs/AWS_RUN.md`: the AWS box. `docs/SERVE_CANARY.md`: the Serve canary.
- `docs/KNOWN_ISSUES.md`: open defects (H/M/L IDs). `CHANGELOG.md`: what each release carried.

**Naming:** *omnibase* = this engine (the `sis/` package). *omnitrack* = the
product it is building toward: a model of an external slice of the world.

## What this is
A server that models a slice of the real world through an actor hierarchy and
extends itself by generating, validating and safely deploying its own code from
specs. The loop: monitor → budget/goal gate → propose on a branch → validation
gauntlet → canary → human merge → promote/rollback → log → circuit breaker.

## Stack (decided, don't relitigate without reason)
- Python 3.14, standard CPython, NOT free-threaded (Ray has no `cp314t` wheels). Poetry.
- Ray for actors, Ray Serve for the opt-in canary. Apache 2.0; never copy Akka source.

## Architecture in one screen
- CEO/CTO/PM + SWE/QA/DevOps/Designer are Ray actors; `Workspace` and `SelfModel` hold shared state.
- Actors coordinate through artifacts (Confluence, Jira, Git).
- External systems sit behind ports in `sis/ports.py`, in-memory by default, real ones in `sis/adapters_real.py` (`SIS_ADAPTERS=real`): Document Store, Work Tracker, Version Control, Cloud, Telemetry, Notifier (SNS), Sensor.
- **LLMs** go through the `sis/llm.py` port: any provider with an adapter (`anthropic`, `gemini`, `openai`-compatible), chosen per role (`proposer.*`, `reviewer.*`); a model without a price row in `sis/cost.py` is refused (OMNI-275).
- **Sensor:** a `Reading` has a unit, `event_time` and `known_at`; every read names its `TimeAxis`. A replay never shows a value before its `known_at`.
- **Sensor input is untrusted.** It enters only through `sensor_input.sanitise`; a real adapter builds no `Reading` itself.
- `EIASensor` captures EIA's bulk file into an append-only trace (`scripts/capture_sensor.py`, `runtime/sensor_traces/eia.jsonl`).
- `sis/events.py` derives a weekly refinery-outage flag from PADD 5 utilisation into `runtime/sensor_traces/events.jsonl` (OMNI-227); training splits may show it as context (`--events`), no gate reads it.
- **The LA spot price is licensed** (Thomson Reuters via EIA): model it, never redistribute it. Fixtures that need it are private (`specs/<name>/private/`, gitignored, sha256 in `private.json`).
- A forecasting contract may have a training split (`specs/<name>/training.json`, OMNI-205): public history known before its first held-out question. The proposer sees it less the pretest gate's 8-week tail (OMNI-325); the backtest gate fits a shock threshold on it (OMNI-320).
- Scenarios (`specs/scenarios.py`) are seeded and can only refute a candidate, never promote one (D4).
- `sis/prediction_error.py` reports error and skill against climatology. A capture appends scored weeks to the episodic store (`sis/error_series.py`). The triggers (`sis/model_error.py`) start cycles only with `--loop-trigger model-error`. Targets and thresholds: `sis/modelled_actors.py`.
- Episodic store (`sis/episodic.py`) records every cycle: spec → diff → verdict → outcome. Backends: jsonl (default), duckdb, none.

## Hard rules
Detail for each: `docs/ENGINE_RULES.md` § Hard rules.
- **Generated code never runs in the main process.** Every gate is sandboxed (`SIS_SANDBOX=subprocess|docker`). A real proposer requires docker.
- **No gate shares a process with the candidate it judges, except SLO** (which times no input twice in one process, OMNI-86). Harnesses run on the host and call a `SandboxWorker` over JSON.
- **A Serve replica never runs its candidate.** It forwards to a sandbox worker. `--canary serve` stays refused with any non-stub proposer until a human lifts it (OMNI-49).
- **The contract picks the gates** (`Contract.gate_profile()`):
  - Class 1 (make it faster): syntax → no-op → mypy → interface → acceptance → invariants → backtest → differential + paired benchmark.
  - Class 2 (a feature): syntax → embedded data (no table of remembered values, `sis/memorised.py`, OMNI-226) → mypy → interface → acceptance → invariants → pretest → backtest → optional SLO.
- **The benchmark decides on total cost over five short runs on fresh workers** (OMNI-223). No input is timed twice. Timed batches run no per-call Python. Each worker gets its own CPU.
- **A forecast must beat its baseline over all held-out history** (`BacktestSkill`, with an interval that can say inconclusive), within a tail budget and never by one week's veto (OMNI-216); a retrain must also beat the merged model (OMNI-237). A rejection shows neither error.
- **A held-out fixture gives a limited number of judgements** (`sis/holdout.py`, D5). Spent: the next cycle is refused before spend, as a neutral stop that pages.
- **Rotation takes only fresh weeks** (`build_fixture.py --rotate`, OMNI-225); the old set joins the training split.
- **A forecasting proposer may run code on its training split only** (`sis/workbench.py`, OMNI-206): docker only, never the held-out fixture, bounded by `proposer.workbench_*`.
- **Output is compared as plain values**, and each side gets its own copy of the input (`sis/canonical.py`).
- **The exam is read-only to the candidate.** Exam files are hashed and checked after every gate, and a gate needs a positive verdict token, not just exit 0.
- **A broken sandbox is never blamed on the candidate** (`gauntlet.probe_sandbox`, `harness:` verdicts).
- **No feature PR opens without the agent's own approving review** (`sis/review.py`).
- **Policy (`sis/policy.py`):**
  - FORBIDDEN (never, no override): gauntlet and verdicts, canonicaliser, canary, metrics, load generator and paths, sandbox worker, review, AI promotion, contract layer, ports, sensor door, trace, approved sources, event signal, replay, fixture builder, columns, adoption, staged exam/cycle, pretest, memorised, scenarios, prediction error, modelled actors, scoring, holdout budget, futility stop, brakes, parallel plan, budget share, rollback, workbench, contract author, fixture attestation, site export, `specs/`, cost, LLM boundary and log, config, settings, adapters, Serve replica code, `Dockerfile.gauntlet` and its pins, the policy.
  - STRICT: other engine code; needs an opt-in plus human approval.
  - SOFT: the `runtime/` targets.
  - The guardrail classification always wins.
- **Only a human writes `specs/`** (`sis/contract_author.py` `promote`, reviewed digest), bar one sensor column under `policy.sensor_adoption: auto_new_approved` (OMNI-325) and a signed re-draft (OMNI-215).
- **The loop never merges, unless the host sets `policy.feature_promotion: ai`** (OMNI-132, env/CLI only). `merge_pr()` raises in every adapter; `merge_feature_pr` merges a reviewed, verified loop PR into develop only, never `main`. Promotion follows only an *observed* merge (`DevOps.observe_merge`).
- **Brakes:** hard spend cap, cost per accepted improvement, circuit breaker.
  - Their logic is FORBIDDEN (`sis/brakes.py`); the CEO actor holding their state is STRICT; only a human sets `brakes.*`.
  - State fails closed; spend is reserved before it is spent; an older snapshot never replaces a newer one; an exception in a cycle is a charged outcome.
  - One loop per box, for all actors (OMNI-358). A step may propose several candidates at once, judged one at a time (`loop.parallel_candidates`, OMNI-212). A trip pages a human through SNS.
  - N retrains in a row without a cut in error stop retraining and page "likely missing input" (`sis/futility.py`) until a new input or `sis.admin reset-futility`.
- **Secrets** live in `secrets.local.yml` (gitignored) or AWS Secrets Manager. Never commit tokens.

## Repo & GitHub workflow
- Repo `github.com/ozumpe/omnibase` (public). Default branch `develop`.
- Flow: `feature/<name>` → `develop` → `main` (releases).
- **Never push to `develop`/`main` directly.** `git config core.hooksPath hooks` installs the guard; server rulesets enforce it too.
- **Every commit needs an `OMNI-N` key or a `No-Ticket: <reason>` trailer.** `hooks/commit-msg` checks it locally; the `commit-lint` CI job is the backstop. The release PR is exempt.
- CI (`ci.yml`) runs on every PR, whatever its base:
  - `lint`, `fast`, `timing`, `serve` and `sandbox-docker` run in parallel;
  - a docs-only PR (only `.md`/`.svg`/`.png`) runs just `docs`;
  - `test` aggregates them and is the required check.
- **A test that reads repo Markdown or docs images must be marked `docs`.** One that needs the sandbox image is marked `docker` and calls `skip_without_docker()`.
- After any `pyproject.toml` change, run `poetry lock`, then `scripts/gauntlet_requirements.py` (the docker sandbox's pins).
- Cutting a release: bump `pyproject.toml`'s version and the infra `repo_ref` defaults (`tests/test_release_ref.py` pins them), add the CHANGELOG section, open a release PR develop → main; Olaf pushes the tag.

## Conventions
- `ruff`, `mypy --strict` and `pytest` are green before a PR.
- Decision logic lives in pure functions; I/O lives in actors.
- Every bug becomes a permanent regression test.
- Keep PRs small. Put the Jira key in each commit and PR title, e.g. `OMNI-6: contract-derived proposer prompt`.
- KNOWN_ISSUES entries start with their Jira ticket (`tests/test_known_issues.py`). File the ticket first. When an entry is fixed, add a CHANGELOG line and a row in the Resolved table.

## Operational quick reference
- One cycle, in-memory: `poetry run python main.py`.
- Gates: `poetry run pytest` (fast half, `-n auto`), `poetry run pytest -m serve -n 0` (Serve half, serial), `poetry run pytest -m timing -n 0` (benchmark timing tests, serial), `poetry run mypy --strict sis/ main.py scripts/`, `poetry run ruff check .`.
- The suite ignores your shell's `SIS_*` variables and credentials. A test that needs a real backend asks for `real_env`.
- Known flake (L59): re-run, then file or update the ticket. Never call a failure noise.
- Optional deps: `poetry install --with llm|real|analytics|ui`.
- **Every setting is in `docs/CONFIG.md`** (engine keys generated from `SCHEMA` in `sis/config.py`). CLI > env > `config.yml` > default; `main.py --show-config` shows each source.
  - New key: add it to `SCHEMA`, run `python -m sis.config --write` and `scripts/config_reference.py`.
- Real adapters: copy `secrets.example.yml` to `secrets.local.yml`, then run `scripts/check_connections.py --deep`.
- Operate a running loop: `python -m sis.admin status|pause|resume|reset-breaker --reason "..."`.
- Operator UI: `python -m sis.frontend`. Twin viewer: `python -m sis.viewer` (reach it as `localhost`).
- Docker sandbox image: `docker build -t sis-gauntlet:latest -f Dockerfile.gauntlet .`
- Planning lives in Jira project `OMNI` (cloudId `760ca470-0091-4601-9704-a56633b5e9b6`), the source of truth for what to work on next. `TES` is the loop's own scratch project. Confluence space SD mirrors the docs.

## Current status
Latest release: **v0.13.0** (2026-12-29); the AWS box runs the latest tag, not
`develop`. Next work is in Jira; defects in `docs/KNOWN_ISSUES.md`.
- omnitrack Phases A and B are done; Phases C (`ca_price_wholesale_dist`, OMNI-316) and D (`wc_gasoline_stocks`, 4 weeks ahead, OMNI-360) are under way.

Two traps worth knowing:
- Anti-gaming is only as strong as the input distribution.
- Env vars don't reach the role actors after `bootstrap()`. Pass per-cycle settings as arguments.
