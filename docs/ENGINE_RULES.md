# Engine rules in detail

`CLAUDE.md` states each rule in a line or two; this file keeps the detail and
the reasons behind them. It is not loaded into every session: open it when you
touch the code a rule is about. History (what changed when) belongs in
`CHANGELOG.md` and the Jira ticket, not here.

## Architecture (see also DESIGN.md and ACTORS.md)
- CEO/CTO/PM + SWE/QA/DevOps/Designer = Ray actors (leadership are named & detached);
  `Workspace` + `SelfModel` are named detached actors holding shared state.
- Actors coordinate through durable artifacts (Confluence/Jira/Git), not just in-memory
  messages — the work queue, message bus, audit trail, and long-term memory. Handoffs
  are artifact state changes.
- External subsystems behind ports/adapters (`sis/ports.py`): Document Store=Confluence,
  Work Tracker=Jira, Version Control=GitHub, Cloud=AWS, Telemetry, Notifier=AWS SNS
  (OMNI-62). Default = in-memory
  adapters; real adapters in `sis/adapters_real.py` (`SIS_ADAPTERS=real`).
  **The sixth port is the `Sensor`** (OMNI-31): it reads the modelled world.
  A `Reading` is an artifact with a unit and **two timezone-aware times**,
  `event_time` (the period the value describes) and `known_at` (when it
  became available); a replay that hands a model a value before its
  `known_at` hands it the future. Every read names its `TimeAxis`: there is
  no default. `SimSensor` replays a canned trace and is the default
  (`sensor.backend`, a `forbidden_` key: a loop that could pick the simulator
  would pick its own exam). A consumer is given its sensor as an argument,
  never looks it up inside an actor.
  **Scenarios are generated, seeded and refute only** (OMNI-34): a supply
  shock, an outage, a national price move, a demand shock, plus a missing
  week, a re-publication and a withdrawal, from `specs/scenarios.py` (the
  pinned copy; `runtime/scenarios.py` is the SOFT working copy nothing judges
  with, D7). `sis.scenarios.sensor(kind, seed=...)` replays one through
  `SimSensor` like a trace; the invariant gate draws them
  (`fuel_scenario_states`). Their readings carry source `sim`, which a
  backtest fixture refuses: simulation may reject a candidate, never promote
  one (D4). No adapter may declare it (`SourceRules` refuses it in any case,
  OMNI-167).
  **Prediction error is computed and reported, never acted on** (OMNI-36,
  `sis/prediction_error.py`, POLICY-FORBIDDEN). At the moment each week's
  California price first became known, the predictor is shown the as-of view
  (`replay.as_of`), so never a value before its `known_at`, and asked next
  week's price; the signed error (predicted − actual, the next week's latest
  vintage) goes to telemetry (`prediction.error`, `prediction.summary`) and,
  through `publish(record=...)`, the SelfModel's provenance. A week with no
  value to compare with is skipped, never scored, and so is a week whose next
  value was already known when asked (a skipped capture; M34, OMNI-170). The
  predictor is a SOFT target and runs in a `SandboxWorker`. The baseline is persistence, the
  Class-2 contract `ca_price_persistence` (`specs/ca_price_persistence/`,
  `runtime/ca_price_persistence.py` absent until built); it declares no
  backtest, since persistence would fail one in the jump week.
  `scripts/prediction_error.py` replays autumn 2022 from the EIA trace, or a
  scenario (`--scenario KIND --seed N`), and prints the errors. **Climatology**
  is asked too (OMNI-195), on the host from exactly the readings the predictor
  is shown (the same as-of view, back to the same lookback, L77): the latest
  price plus the mean change from the week 52 weeks back to the next, over up
  to five earlier years that view holds (a contract with a longer
  `horizon_weeks` takes the change over that many weeks). With the default 52-week lookback
  that is one year. Not the same ISO week: after a 53-week ISO year that is 53
  weeks back, and all of 2021 and 2027 had no climatology (OMNI-238).
  The summary carries its MAE and the model's skill,
  1 − MAE(model)/MAE(climatology), over the weeks both were scored; a week with
  no earlier year has no climatology and claims no skill. Phase B's two triggers (D9, epic OMNI-194) are decided
  in `sis/model_error.py` (OMNI-196, pure): **error budget** (a window's MAE
  above the actor's budget: the twin is unfit) and **skill decay** (its skill
  against climatology below the actor's floor: headroom), each with its own
  rule and streak. Both need a sustained breach (`windows` windows in a row
  that share no week, reset on firing: a window overlapping the last one
  counted, such as an outlier still inside it or an unchanged window ticked
  again, adds nothing, OMNI-221) and a minimum of scored weeks; skipped weeks never count,
  and every threshold is an argument, per actor. A week the predictor failed
  (raised, timed out, answered no number) is not a skipped week (OMNI-265): the
  series keeps it as a row with no prediction, asked again after each capture,
  and a window failed on at least half the weeks asked, over at least the
  minimum, is over the error budget, so a twin that starts crashing cannot sit
  behind its last healthy weeks. The series they judge is kept
  after each capture (OMNI-198, `sis/error_series.py`, STRICT): each week
  scored once per predictor version, for every modelled actor's live contract
  and the run's own, appended to the episodic store, a later
  vintage of an actual a revision row, never an overwrite; `as_steps` turns it
  into their steps. **They start cycles in `--loop` only with
  `--loop-trigger model-error`** (OMNI-197, off by default: `loop.trigger`
  is `repeat`). Each tick, `loop.model_error_trigger` reads the live
  predictor's series from the episodic store (its version from its source, so
  a merged predictor is judged on its own fresh series), replays every window
  in order (`model_error.replay`, so the streak is the series' and a restart
  reaches the same verdict) and acts once on each firing that still stands
  (`model_error.standing`: every later window still in breach). An error-budget
  firing pages (WARNING) and starts a cycle; skill decay starts one without a
  page; both at once start one. The cycle's body says which fired and why,
  and `Work.evidence` carries the numbers. The brakes, spend cap, breaker and
  holdout budget apply unchanged. The knobs are config (`model_error.*`,
  STRICT): `mae_budget` (acceptable error) and `breach_weeks` (how long,
  counted in whole windows of `window_weeks` that share no week), plus
  `skill_floor` and `min_weeks`. **Each modelled actor is declared once**, in
  `sis/modelled_actors.py` (OMNI-356, D9, POLICY-FORBIDDEN): its contracts and
  which one is live, the series it forecasts, the unit, and any of
  `mae_budget`, `skill_floor` and `breach_weeks` of its own; one it leaves out
  is the config's. Its budget `share` is there too (OMNI-358). Scoring, the trigger, the futility stop and the worst-weeks
  list take the target from there, and no other module names it (a test holds
  the exceptions: the price viewers, the landing page, the sensor's lists). A
  target in another unit than declared is refused, since the budget is in that
  unit. A "modelled actor" is never an engineering role. **Refine often** while there is no good base:
  a tight budget and a short breach, e.g. `--model-error-mae-budget 0.10
  --model-error-breach-weeks 4 --model-error-window-weeks 2
  --model-error-min-weeks 2`. **Leave it alone** once the model is good: a
  loose budget and a long breach, e.g. `--model-error-mae-budget 0.30
  --model-error-breach-weeks 12`. A firing is acted on once, also across
  boxes (OMNI-252): each retrain's record names the firings it acted on
  (`trigger@window end`, `trigger_firings`), and a new process seeds the
  trigger with those on the same basis since the last futility reset. A new
  input or a reset makes a firing that still stands worth one more retrain.
  Each tick whose reading differs from the last prints one `[loop]
  model-error` line per trigger: the latest window's reason and how far its
  streak got, MAE and skill only (OMNI-286).
  **The real sensor is `EIASensor`** (OMNI-33, `sis/adapters_real.py`): EIA's
  bulk file `PET.zip` (no key), six weekly series (PADD 5 gasoline stocks and
  refinery utilisation; California, Los Angeles, San Francisco and US retail
  prices) and, since OMNI-163, the daily Los Angeles RBOB spot price. The
  utilisation feeds the refinery-outage flag of `sis/events.py` (OMNI-227,
  POLICY-FORBIDDEN): a week whose utilisation fell by at least
  `OUTAGE_DROP_POINTS` from the week before, written to
  `runtime/sensor_traces/events.jsonl`; a training split may show it, no gate
  reads it. **The spot price is
  Thomson Reuters' data under licence to EIA** ("Protected materials", checked
  by Olaf on 2026-10-30): it may be modelled, never redistributed. It is
  `redistributable=False`, the trace is gitignored, and a public fixture shows
  only `EIA_PUBLIC_SERIES`; one that needs spot is private: its episodes in
  `specs/<name>/private/` (gitignored, kept in the artifacts bucket), their
  sha256 in the committed `private.json`, which the backtest gate checks
  (`backtest.private_backtests`).
  `scripts/capture_sensor.py` fetches it and appends to an append-only trace,
  `runtime/sensor_traces/eia.jsonl`, in D12's capture format
  (`sis/sensor_trace.py`, POLICY-FORBIDDEN). From the same download it fills a
  second trace, `eia_stocks.jsonl` (`EIA_STOCK_SERIES`, OMNI-328): gasoline and
  crude stocks by region, at Cushing and in the SPR; and a third,
  `eia_supply.jsonl` (`EIA_SUPPLY_SERIES`, OMNI-329): monthly movements between
  PADDs and the U.S. supply balance. No model or exam reads either, and their
  failure never fails the capture. The landing page's sensors view reads the
  traces' two times, never a value (`site_export.sensors_view`, OMNI-332). `read()` answers from the trace
  alone, through the door again; `absent()` shows what EIA stated no value
  for, so a value it later blanks is visible as withdrawn. A changed value is
  a new line with a later `known_at`, never an overwrite. The first capture of a series backfills
  it, each `known_at` reconstructed from EIA's release schedule and marked
  `reconstructed`: Thursday 17:00 ET for Friday stocks, 65 days after a month's end for
  a monthly figure, Wednesday 17:00 ET for Monday prices, after both the 2022 rule (Monday, Tuesday after a holiday) and
  today's (Tuesday, Wednesday after a holiday; Tuesday was a day early, OMNI-161).
  That schedule is wrong for an irregular delay: the stocks
  for the week ending 2022-06-17 came out 12 days later, and the prices for
  Monday 2022-06-20 on the same day (2022-06-29). So OMNI-35 checks its window
  against EIA's release archive. Later values are known at the fetch that
  first saw them. Read-back also checks each value line against its capture
  (in its block, known no later than the fetch, the block whole), under a
  shared lock, so a read never sees half a capture (OMNI-159). Each capture
  must be fetched after the last, or it is refused: two at one instant, or a
  clock stepped back, would leave revisions a replay cannot order (OMNI-160).
  Captures are hash-chained (OMNI-192): a capture line carries the sha256 of
  the rest of itself, of its own value lines and of the capture line before it, so a line that
  is edited, deleted or reordered fails the read, which names the capture
  where the chain breaks. The first chained capture is marked as the genesis
  and seals everything captured before chains existed; after it, a capture
  without a chain is refused. It cannot
  catch a forgery consistent with itself (the newest captures cut off, or
  everything from some block on written again with new hashes; a signature or
  an outside anchor could, OMNI-191); the human promotion into `specs/`
  is the guard there. No trace is written under `specs/` (checked by inode,
  so `SPECS/` on a Mac is caught too). EIA's terms were
  checked by Olaf on 2026-10-13 (public domain, an acknowledgment dated by
  publication, no modified content labelled EIA's).
  **Sensor input is untrusted, and comes in through one door** (OMNI-32):
  `sensor_input.sanitise`. Generated code was the untrusted thing; a real
  sensor adds data an outside party writes, and it reaches fixtures,
  scenarios and possibly a prompt. Every record a real adapter fetches
  becomes a `Reading`, is stated `Absent` (a marker such as `W` or `NA` is no
  value, never zero), or is refused with a reason: the wrong shape, a series
  the adapter did not declare, a number that is not plainly one, a value
  outside its series' plausible range, a time without a timezone, a value
  known before its period began, a field or a batch over its size. Nothing is
  dropped without a count (`Sanitised.counts()`). A rejection's text shows
  only a few harmless characters of what the source sent. Free text is
  `UntrustedText`, with no raw `str()`: formatted, it is marked and inert,
  so it cannot close a docstring or leave a string; `.literal()` is its
  `repr`, for an expression of its own. A real adapter builds no `Reading`
  itself (pinned by a test).
- SelfModel (digital twin): live actor registry, deploy slots, provenance graph,
  substrate — the first "piece of the world" the system models.
- Episodic store (`sis/episodic.py`): every cycle's outcome behind a port —
  spec → diff → gauntlet verdict → outcome, incl. every rejected diff and the
  gate that caught it. Backends via `SIS_EPISODIC_STORE`: `jsonl` (default),
  `duckdb` (SQL analytics), `none`. This is the dataset the system learns from;
  Postgres+pgvector can drop in later as another backend. A rejected step
  records the `baseline_sha` it was judged against beside its `candidate_sha`.
  Each step is handed every such rejection in this box's log and in
  `runtime/history/` (`feature.earlier_rejections`, OMNI-189), so a step from
  the base remembers what an earlier run, on another box, rejected against the
  same base: an identical candidate is not judged again, and the prompt
  carries the reason.
- Control loop: monitor → budget/goal gate → propose Python on a branch → validation
  gauntlet → canary → promote/rollback → log → circuit breaker.
- **Every prompt and answer is kept** (OMNI-346, `sis/llm_log.py`): each call
  through `get_llm_client`, whatever the provider or role, appends a row to
  `runtime/llm_calls.jsonl`, which syncs to the run's private S3 folder.
  Credentials are stripped before writing, a row that cannot be written warns
  and never fails the call, and the file is gitignored: it never goes public.
  `sis/text_signals.py` passes `record_prompt=False` so raw third-party
  document text is never stored (keeping metadata and answers only), and
  `episodic.store=none` turns off default-path recording.
  A conversation's row holds only the messages new since its last one
  (`messages_from`). The search API's own request is not a row; its query and
  hits are in the researcher's conversation.
- **LLM providers** (OMNI-275): any model from any provider that has an
  adapter. The port is `sis/llm.py`: `LLMClient` (`complete`, `check`) and,
  for the workbench, `ToolLLMClient` (`converse`, `count_input`). Messages and
  tools stay in the Anthropic Messages format; an adapter translates them,
  and maps its stop reasons onto `end_turn` / `max_tokens` / `tool_use`.
  - **Adding a provider** = one adapter class + one line in `_PROVIDERS` +
    its key's variable in `KEY_ENV`, and a fake in `tests/test_llm_contract.py`
    (the test refuses a provider without one). The contract every adapter
    passes: a text answer with its `TokenUsage`, dollar cost and stop reason;
    a cut-off answer marked `truncated`; tool calls that can be sent back
    unchanged; a refused request (HTTP status ≥ 400) re-raised uncharged; a
    call lost after sending raised as `LLMCallFailed` with its worst case; an
    answer whose counts cannot price it charged its worst case, with a
    warning and no usage; tool calls it cannot read still charged
    (`LLMCallFailed` with the turn's cost); no tool fields sent when there are
    no tools; a free `check()`; and an unpriced model refused before any call.
    `_http_transport` asks a 429 or 5xx provider again (`HTTP_ATTEMPTS` in all,
    honouring a capped `Retry-After`), and a Gemini prompt blocked before any
    candidate is a `refusal` (OMNI-281).
  - Shipped: `anthropic` (the SDK); `gemini`, Google's Gemini API
    (`generateContent`, `adapters.gemini_base_url`): thinking tokens count as
    output, function calls go back with their thought signature, and
    `count_input` is the free `countTokens`; and `openai`, any server that
    speaks OpenAI's Chat Completions API (`adapters.openai_base_url`), whose
    `count_input` is bounded by the request's size in bytes, since that API
    has no free counter. The base URLs are forbidden keys: they decide where
    prompts and the key go. Neither has a default model, and both count every
    prompt token at the full input rate (cached ones too).
  - **Per role:** the proposer uses `proposer.llm_provider` / `llm_model`;
    the agent's review uses `reviewer.llm_provider` / `llm_model`, which fall
    back to the proposer's (the model only while the provider is the same).
    The cycle reserves for the dearer of the two; `check_connections.py`
    preflights each distinct choice.
  - **Price:** a model needs a row in `sis/cost.py` (forbidden, so a human
    adds it) or the cycle is refused before spend (L25). No row means no call,
    never a free one; a local server's models are free only if a human writes
    a zero row.
  - **Keys:** each provider's variable (`ANTHROPIC_API_KEY`,
    `GEMINI_API_KEY`, `OPENAI_API_KEY`), else `<provider>: {api_key: ...}` in
    `secrets.local.yml` or the Secrets Manager document (`Settings.llm_keys`).

## Hard rules
- Generated/untrusted code NEVER runs in the main process. The gauntlet sandboxes every
  gate: `SIS_SANDBOX=subprocess` (scrubbed env + in-process egress block, default) or
  `docker` (kernel-enforced `--network none`, no creds, only the temp dir mounted,
  run as the host user's uid — never root; see KNOWN_ISSUES "Resolved"). A
  per-gate timeout kills infinite loops. A real (non-stub) proposer writes untrusted code
  and REQUIRES `SIS_SANDBOX=docker` — the loop refuses otherwise (override:
  `SIS_ALLOW_UNSANDBOXED_LLM=1`); the subprocess sandbox leaves host files readable (M1)
  and cannot confine a benchmark worker to one CPU (H9).
  **A Serve replica never runs the candidate it serves** (OMNI-48, H3 fixed
  2026-10-27): a replica is an ordinary Ray worker, so `TargetDeployment`
  starts a `SandboxWorker` for its source and forwards each request over the
  pipe. The driver's sandbox settings are bound into the deployment
  (`serving.sandbox_settings`), because green's scrubbed environment would
  otherwise fall back to `config.yml`'s mode. Only docker keeps the candidate
  off the cluster: in the soft sandbox Ray's gRPC client bypasses the egress
  block (M1 again). `canary.backend=serve` is **still refused** with any
  non-stub proposer, with **no** override, until a human decides to lift it
  (OMNI-49, M19; `gauntlet.serve_canary_problem`, checked at startup, per
  cycle, and in `ServeCloud.deploy_canary`).
  **Hot deploys go through the sandbox worker** (`sis/sandbox_worker.py`,
  OMNI-129): the candidate is served from the gauntlet's own sandbox over
  stdin/stdout, so it needs no network. The host times each exchange and
  JSON-decodes each answer, so neither can be faked from inside. One deadline
  covers sending a request and reading its answer, so a worker that stops
  reading its input is killed like one that never answers (OMNI-155, H10).
  Its stderr is drained as it comes and only an 8 KiB tail is kept, never a
  host-side file; sandbox containers run with `--log-driver none`, so docker
  keeps no copy either (OMNI-156, H11). The Serve canary's
  replicas serve through it too (OMNI-48).
  **What a sandbox can write is bounded** (OMNI-245, OMNI-259): every gate
  and harness keeps at most 4 MiB of each output stream; in docker the exam
  is read-only and the only writable place is a 256 MiB tmpfs scratch, never
  the host's disk; a timeout kills the whole process group, grandchildren
  included. A candidate that floods the SLO gate's stdout fails that gate
  (`slo_error`), it is not a harness fault.
  **`develop` is a running platform** (OMNI-133, `sis/develop_platform.py`,
  `canary.develop_blue_green`, off by default, `--loop` and Class 1 only).
  Blue is the base branch's head in a sandbox worker; each merge the loop
  observes runs as green beside it. Both get the same oracle inputs, and
  `evaluate_canary` (SHADOW) judges green against the reference and blue,
  then its error rate and latency (total time at most 25% above blue's,
  paired per exchange, OMNI-50; an inconclusive interval is not judged). A pass
  switches them. A failure retires green, so blue never serves a version
  that failed, opens a revert PR (`revert/<version>`) and pages a human;
  nothing reverts by itself. A fault on blue's side is the harness's. See
  `docs/STAGED_DELIVERY.md`.
  **A broken sandbox is never blamed on the candidate** (OMNI-37): when a
  sandboxed gate fails, the gauntlet first runs a trusted self-check in the
  same sandbox (`gauntlet.probe_sandbox`); if that fails too, the verdict is
  `harness:`. Docker exit codes 125–127 are reported but never trusted on
  their own — docker passes a container's exit code through, so a candidate
  could exit 125 to launder its failure. A harness fault still counts in full
  toward the breaker (a broken sandbox fails every cycle); only the bug's
  attribution changed.
- **The contract selects which gates run** (`Contract.gate_profile()`,
  `sis/gauntlet.py`); both task classes flow through one `validate()`:
  - **Class 1** (`OptimizationContract` — make a working function faster):
    `ast.parse` → no-op check → `mypy --strict` → interface → the contract's
    acceptance tests → invariant gate → backtest gate → differential
    correctness on random inputs (anti-gaming) + benchmark vs a freshly
    measured baseline (must clear the contract's margin, ≥10% faster by
    default). **The benchmark never decides on one comparison** (OMNI-41):
    candidate and baseline are timed back-to-back on the *same fresh* input
    (alternating order, seeded, never reused — a replayed workload rewarded
    `functools.cache`, not speed), plus each `BENCH_INPUTS` entry timed at most once
    for shape coverage. **The samples are split over five short runs, each
    on a fresh pair of workers** (OMNI-223, M40;
    `gauntlet._BENCH_RUNS`): a bias that lasts a worker's whole life (code
    and memory layout, hash seed, the core it lands on) moved one run's ratio
    by up to 0.33, and one run's paired bootstrap cannot see it, so a
    candidate 13% slower measured 0.85 in one run in eight and was accepted.
    Odd runs give each side the other's CPU and start with the other side.
    The pair that checked correctness and sized the batches times nothing:
    the first run gets a fresh pair too, and no pair starts after the gate's
    deadline (OMNI-261).
    Each run scores **total cost** — `sum(candidate)/sum(baseline)`
    (`gauntlet.run_score`) — never a per-input median (a candidate fast on
    typical inputs and 4x slower on large ones passed a median rule while ~2x
    slower overall). `gauntlet.benchmark_runs_decision` (pure) combines the
    run scores with a reducer passed in (`median_score`; the minimum would
    mean "best possible time"; deliberately not a config option) and a
    Student-t interval on the log run scores: **accept** if the reduced score
    and the interval's upper bound clear the margin, **reject** if the
    reduced score misses it, else **inconclusive** — reachable only by a
    candidate that *looks* faster, and neutral like a no-op at both the SWE
    and QA stage (`episodic.neutral_status`: no bug, no breaker increment,
    spend recorded). **The candidate never shares a process with the clock,
    the reference or the verdict** (OMNI-45, H2): candidate and
    baseline each run in a `SandboxWorker`, the oracle runs on the host from
    `specs/`, and every exchange is timed on the host and decoded from JSON.
    Exchanges carry a batch of fresh inputs, sized by time so the baseline's
    batch takes ~20 pipe round trips (`_WINDOW_OVER_ROUND_TRIP`; ~20 µs a round
    trip in the subprocess sandbox, ~350 µs in docker on a Mac). The round
    trip is the median of the baseline's empty exchanges only, so the
    candidate cannot steer the batch size (OMNI-261). **No input
    is timed twice, and none is timed after a worker has met it** (OMNI-152,
    H7; `gauntlet._UnusedInputs`, `gauntlet._timed_work`):
    not in another timed batch, a sizing exchange or `BENCH_INPUTS`, and not
    after the candidate met it in the differential phase. Inputs are compared
    with `==`, at least as coarsely as a cache could key them. A fresh draw
    each time was not enough: 99 batches of 1024 from `sum_of_divisors`'
    19,999 values repeated four calls in five, and a cache measured as speed
    (AWS run #7 ran at that size). The timed inputs are set aside before each
    sizing exchange. When the oracle's range cannot fill the batch the timing
    asks for, the batch shrinks (`capped by the oracle's input range` in the
    reason). A range that cannot give every sample one unused input is the
    exam's fault, a `harness:` verdict that pages a human: with 300
    differential trials, a range under about 300 values.
    **A timed batch runs no Python per call in the worker** (OMNI-153, H8). The worker's loop is trusted code in the candidate's
    interpreter, so whatever it did once per call the candidate could make
    cheaper for its own worker: the same algorithm plus a patched `json.dumps`
    measured 0.78. Now the loop decodes the request, runs the calls through
    `itertools.starmap` and encodes the reply, three C calls for the batch
    (`sandbox_worker_main._plain_batch`), and answers `{"id": n, "ok": [...]}`
    when every call returned. Keep it that way: no per-call Python on the
    timed path. The loop's per-call cost is ~0.17 µs (was 1.24). It cannot be
    amortised and dilutes a gain rather than invents one, so differences well
    under a µs are resolved poorly — accepted. **Each benchmark worker has
    one CPU, and a different one** (OMNI-154, H9). The clock
    is a wall clock and a batch is many calls, so a candidate that took over
    its worker's loop spread the batch over several cores: the same algorithm
    measured 0.50, and 0.76 to 0.81 in docker's two CPUs. In docker each
    worker's container is confined by `--cpuset-cpus`, which cannot be left
    from inside (`--cpus` is a quota per 100 ms; a burst of a few hundred µs
    on every core never reaches it). The CPUs come from a trusted container
    (`gauntlet._sandbox_cpus`), differ so a candidate that spins does not take
    the baseline's time (`gauntlet.benchmark_cpus`), and are swapped halfway
    so a busier CPU counts against both sides. **The subprocess sandbox
    confines nothing** and is refused for a real proposer (M1).
    Every timed answer is checked against the baseline's, and differences
    against the reference, so a candidate cannot be wrong only while timed.
    M7 — false-accept above nominal
    under stalls — is won't-fix for now (OMNI-88). Too few usable timings
    (under 10 pairs, or under 3 runs with 3 usable pairs each) is
    `benchmark unmeasurable`, a counted failure, never neutral.
    `gauntlet.benchmark_decision` (one run's paired bootstrap) remains for the
    live canary only.
  - **Class 2** (`FeatureContract` — build what a spec describes, no
    pre-existing version to diff against): `ast.parse` → `mypy --strict` →
    interface → acceptance → invariant gate → pretest gate (OMNI-325) →
    backtest gate → SLO gate. No
    no-op (nothing to be identical to) and no differential/benchmark (no
    reference exists, and "faster" isn't what makes a feature correct).
    **The loop builds one** (OMNI-147; `--contract roman`, or a forecasting
    contract such as `ca_price_wholesale`). The feature is done at its first step that passes every gate:
    that step is committed and the PR (`Build <contract>: 1 step`) opens at
    once. Rejected attempts are notes on the feature even before it has a
    branch, so the next prompt carries every reason. The prompt is built
    from the spec (`proposer._build_prompt`): the public API, the acceptance
    tests, and the laws with the module that defines them; held-out backtest
    fixtures are never shown. A feature already built is judged again at the
    next cycle, before anything is planned (OMNI-149): passing, it is the
    neutral `no_gain` ("already built"), filing nothing, so the loop's
    convergence stop ends the run; failing (its spec changed), the
    reason starts a rebuild. A cycle the model-error trigger started is a
    retrain (OMNI-237): it skips that check, the SWE proposes from the merged
    module, and a proposal that differs from it at most in trailing whitespace
    is `noop` ("no change"), judged by no gate, in a review's revision too
    (OMNI-253). No timings anywhere, and `--canary serve` is
    refused for a Class-2 contract.
  - **SLO gate** (`sis/slo.py`, OMNI-24): an optional latency *budget* from
    the spec (`FeatureContract.slo = DomainSLO(...)`), explicitly **not** a
    correctness gate — it runs last, only on an already-correct candidate, and
    rejects under its own reject gate `slo` ("correct but over budget"). Fixed
    workload (literal `inputs` or a named `workload` function in the
    contract's oracle), best of up to `max_repeats` rounds, stopping once every
    input has a run under budget, nearest-rank percentile vs the budget. **No
    input is timed twice in one process** (OMNI-86): each round is a fresh
    sandbox process with a fresh scratch, times each distinct input once with
    no warm-up call, and starts the workload at the next input, so a cache the
    candidate keeps never answers a timed call. The CEO
    counts an `slo` rejection at `brakes.slo_failure_weight` (default 0.5)
    toward the consecutive-failure breaker; a candidate that *raises* on the
    workload is `slo_error` and counts in full. Class 1 has no SLO — its
    benchmark already answers the performance question. No shipped contract
    declares one yet.
  - **Invariant gate** (`sis/invariant.py`, Hypothesis-generated inputs) and
    **backtest gate** (`sis/backtest.py`, recorded-episode fixtures under
    `specs/<name>/`, held-out split) are the anti-gaming layer for targets with
    no reference oracle to differ against — domain laws over generated inputs,
    and "does it reproduce recorded reality", respectively. **A forecast must
    also beat a baseline on average** (`BacktestSkill`, OMNI-163): a contract
    may name a baseline in its oracle (persistence) and a margin, and the
    candidate's mean absolute error over the held-out episodes must be at least
    that far below the baseline's. A per-episode tolerance cannot separate the
    two, because both miss a jump week alike.
    **Accuracy is judged over all held-out episodes together, safety one strike
    at a time** (OMNI-216). A forecast may be wrong sometimes, so with a
    `TailBudget` no single episode is a veto: at most `share` of them (rounded
    down, but at least one) may miss by more than `beyond`, and the episode's comparator is not
    asked. With `confidence`, `scoring.paired_comparison`'s interval must
    confirm the margin: accept, reject, or `backtest_inconclusive` (the mean
    clears the margin, the interval cannot confirm it), a neutral outcome
    like the Class 1 benchmark's: no bug, no breaker count, not convergence,
    but one holdout judgement, and it neither finishes a feature nor settles
    an adopted column. What is certainly wrong (the tail, the margin, a better
    merged model) is said before "inconclusive". One strike stay: the
    interface, types, determinism, plausible output on generated states,
    tampering, and a held-out answer that raised or is not a plain finite
    number. The worst miss is kept as `worst_miss` in the private episodic log
    and decides nothing; no reason, prompt, ticket or page says it (M31). The
    pretest gate's eight weeks use the means alone. A stochastic contract
    always uses the interval and has no tail budget: CRPS, calibration and
    shock weighting judge its distribution. **Several weeks ahead, neighbouring
    questions overlap** (`horizon_weeks`, OMNI-360): the interval is then over
    blocks of at least 4 x horizon consecutive questions, widened for what the
    blocks still share, and needs 80 questions at four weeks; the
    calibration band counts 2.75 of them as one. The correction depends only
    on the horizon, never on the candidate. A horizon above 1 needs
    `confidence` and dated episodes. One week ahead nothing changes. The
    baseline runs in the harness
    on its own copy of the arguments, and a rejection shows neither error (M31).
    Nor anything the candidate wrote on a held-out episode: its exception's
    message and class name are replaced by a fixed sentence (OMNI-236, H14).
    **A retrain must also beat the model it would replace** (OMNI-237): on a
    model-error cycle the SWE passes the merged module to `validate` as
    `incumbent_source`, and the candidate's held-out error must be strictly
    below the incumbent's on the same episodes, confirmed at the skill's
    `confidence` when it has one (else `backtest_inconclusive`, OMNI-216). A
    merged model that is itself inconclusive stands: a cycle on it is a
    retrain, whoever asked. An inconclusive retrain is tried again like a
    rejected one, within the run's cycles, spend and holdout budget. The incumbent runs in a sandbox
    worker of its own, never in the harness; a worker that will not start, or
    an episode it answers with no number (raised, timed out, not a number), is
    scored as the baseline's answer, so a broken incumbent is never the
    candidate's fault. The rejection shows neither error. The incumbent always
    runs on a retrain, so a tie loses (OMNI-253), and QA's re-run of the
    gauntlet passes it too. Its first user is `ca_price_wholesale` (OMNI-163): next week's California
    price from the LA spot price, stocks and the season, judged on every week
    from 2020 (a mean absolute error at least 10% below persistence's, confirmed
    at 95%, and at most 1% of the weeks off by more than 10%). Its fixture is private, so the contract is registered only
    once `specs/ca_price_wholesale/private.json` is promoted; a malformed one
    makes only this contract unavailable, with the reason (OMNI-176).
  - **A forecast may not remember its exam** (`sis/memorised.py`, OMNI-226).
    The held-out weeks are history a language model may have read. (1) The
    `embedded_data` gate, right after syntax, refuses a module judged on
    held-out history whose literals could hold more than
    `proposer.embedded_numbers_max` numbers (100; the largest stub has 41),
    digits in strings, unbroken text and runs of 16 or more short words of
    similar length included (OMNI-392); one of more than 6 digits
    counts once per 6, and the prompt says so. It looks at the module only
    and never compares it with the fixture, which would say which numbers were
    right. A static count can be evaded, so (2) does not depend on it.
    (2) `proposer.training_cutoffs` holds each model's training cutoff
    (for Gemini, which publishes none on its API pages, the month of its last update).
    Under `proposer.memorised_weeks: warn` (default) the verdict uses every
    held-out week and each cycle prints how many are after the cutoff; under
    `refuse` only those weeks are judged, and a cycle with fewer than
    `brakes.holdout_rotation_min_weeks`, or a model without a cutoff, is
    refused before spend, and at startup by `main.py`. For `claude-opus-5-6` (October 2026) none of
    `ca_price_wholesale`'s 354 weeks is after it, so `refuse` waits for a
    rotation. (3) No sandboxed program can open a connection: docker's
    `--network none`, tested in the gates' worker, a gate command and the
    workbench without the Python-level guard.
  - **A stochastic contract changes only the backtest's comparator** (OMNI-313,
    Phase C 2). With `determinism: stochastic` the gate batches `sampled_runs`
    calls (a contract field, default 32) per episode in the candidate's worker,
    each call receiving its own copy of the arguments; the seeds are drawn from
    the validation's seed (`backtest.sample_seeds`), which a rejection reports,
    fresh for every validation from `secrets` (`gauntlet.validation_seed`,
    OMNI-338) and kept in the private episodic log (`gauntlet_seed`), so no
    two judgements share noise draws; and each episode gets its own set hashed from them and the episode
    (`backtest.episode_seeds`, OMNI-334), so a model drawing from its seed
    alone shows independent noise on every question.
    Every sample must be a finite number; re-asking a middle seed and the first
    seed must give the same samples, or the candidate is rejected as not
    reproducible; a candidate whose held-out samples never vary is rejected as
    ignoring its seed. The per-backtest comparator is not used. With a
    `BacktestSkill` (which requires at least two held-out episodes), each
    held-out episode is scored by CRPS (the exam's own copy of
    `sis/scoring.py`) for the candidate and the baseline (a number or a
    sequence of samples), and `scoring.paired_comparison` must accept the
    candidate at the skill's margin (unmeasurable baseline comparisons fail as
    harness faults, not candidate rejections); on a retrain the incumbent is
    asked with the episode's same seeds and must lose at margin 0, a tie losing. Failures
    of the incumbent and rejections behave as above. A deterministic contract
    runs the script it ran before, byte for byte
    (`tests/test_stochastic_backtest.py`), and the validation is still one
    holdout judgement however many samples it draws.
  - **A stochastic forecast must also be calibrated** (OMNI-314, Phase C 3):
    calibrated without skill is an always-climatology model, skilled without
    calibration is over-confident, so both are checked, calibration first. For
    each held-out episode the outcome's rank among the samples gives a PIT
    (`scoring.pit`, deterministic mid-rank on ties); the share inside each
    central interval (contract field `calibration`, a `scoring.CalibrationCheck`:
    levels 0.5 and 0.9, band `z * sqrt(p * (1 - p) / n)` with z = 2 around the
    discrete rank grid's `scoring.attainable_coverage(sampled_runs, level)` —
    OMNI-335) must lie in its band, or the candidate is rejected as over- or
    under-confident, naming the level, never a coverage. A stochastic contract
    with held-out episodes must name a skill check, hold at least
    `calibration.min_questions` (default 20, floor 5) of them, and use a
    `sampled_runs` whose attainable coverage lies strictly in `(0, 1)` for every
    declared level, or it is refused at declaration.
  - **Shock weeks a known input explains count more** (OMNI-320, Phase C 5a;
    Olaf's decision of 2026-12-19). A stochastic `FeatureContract` may set
    `shocks` (`backtest.ShockWeighting`: an oracle `context` function, a
    `weight` from 1 to 10, a `quantile`). The threshold is that quantile of the
    training split's weekly moves of its target (`backtest.target_changes`,
    `scoring.shock_threshold`), never of held-out answers. A held-out week whose
    outcome moved beyond it from the context's `previous` is a shock; it weighs
    `weight` in the skill and incumbent comparisons only when the context says
    a known input moved with it (`explained`). A shock no input explains keeps
    weight 1, so fitting it earns nothing, and is counted: the result carries
    `unexplained_shocks` and its reason says "likely missing input", counts only
    (M31). Weight 1 judges exactly as without weighting; calibration is never
    weighted.
  - **A stochastic contract's laws judge its samples, and its scenarios state
    bounds** (OMNI-315, Phase C 4). The invariant gate does not branch: for a
    stochastic contract each law's predicate gets the list of `sampled_runs`
    samples (seeds from the validation's seed) instead of one output, and every
    sample must be a finite number. Field `bounds` holds
    `invariant.ScenarioBound`s: an oracle (or `specs/invariants.py`) function
    `scenario(seed) -> {case: args}`, drawn `seeds` times (default 5,
    `invariant.scenario_seeds`), and `scoring.Bound`s on the samples per case
    (median, mean, central-interval lower/upper/width at a level, compared with
    another case or a number; a tie never meets a strict bound). A broken bound
    is an invariant rejection naming the scenario, its scenario seed and the
    bound; a scenario that raises or lacks a case is a harness fault. Bounds
    only refute (D4): a contract with them must be stochastic and have a
    held-out skill check, or it is refused at declaration.
  - **A held-out fixture gives a limited number of judgements** (`sis/holdout.py`,
    OMNI-207, D5). Every accept or reject tells the loop a little about the
    held-out episodes, so a loop that retries until something clears the skill
    margin would clear it by selection, not by skill. Each cycle's episodic
    record carries the digest of the held-out fixture (`holdout_digest`), and
    `holdout.judged_holdout` decides whether the backtest gate gave a verdict:
    a pass, a backtest rejection or anything after it counts; a rejection at an
    earlier gate, a harness fault at or before the backtest, a resubmission
    (the row's `resubmitted` field, never the reason's words, OMNI-236) and
    a cycle with no candidate do not; a timeout, tampering or exception that
    may have reached it counts (an over-count only stops sooner). Where a
    fault happened is the gate its reason names last: `validate` appends
    `[at the <gate> gate]` to any that would name another (OMNI-299). Each
    candidate (`candidate_sha`) counts once per fixture (`holdout.counts`,
    OMNI-224): the same code on the same weeks gets the same verdict, so the
    "already built" re-check of a merged module, run on every cycle after the
    merge, uses no further judgement. New code counts the first time any gate
    judges it, a re-check included. A contract's `holdout_count_repeats`
    (else `brakes.holdout_count_repeats`, off) makes every repeat count, for
    held-out data plentiful enough that the simpler count is wanted. The limit is
    the contract's `holdout_budget`, else `brakes.holdout_budget`. Before any
    spend, a cycle on a contract whose budget is spent is refused as
    `holdout_spent`: no reservation, no breaker count, a WARNING page, and
    `--loop` stops. A re-promoted fixture has a new digest and starts at zero.
    The count reads the episodic records, never actor memory: the scheduled
    AWS run fetches every earlier `runs/*/episodic.jsonl` into
    `runtime/history/` first and refuses to start if it cannot. `sis.admin
    holdout` shows each budget; raising one is a human's edit of the contract
    or the config, which the loop cannot write.
  - **Retraining that does not help stops, and pages "likely missing input"**
    (`sis/futility.py`, OMNI-228). A model-error trigger (OMNI-197) records each
    retrain it starts (`retrain_started`, with the window MAE that started it
    and the contract's input *basis*) and asks `Guard.may_start` before the
    next one. A retrain improved if the error after it (the MAE that started
    the next, or the window's now) is at most `1 - brakes.futility_min_improvement`
    of the error that started it; a retrain whose error after it was measured
    on the predictor version it started from (`trigger_predictor`: rejected,
    or not merged yet) did not improve, whatever the market did (OMNI-299).
    `brakes.futility_retrains` non-improving ones
    in a row stop the trigger for that contract: a `futile_stopped` record, one
    WARNING page naming the weeks with the largest errors (the contract's
    most recently scored predictor's), and no further
    retrain, so no spend. An improving retrain resets the count; so does a new
    basis (a new input) or `sis.admin reset-futility --contract <name> --reason
    "..."`. It is not the breaker: it trips nothing, and the breaker still
    applies. The records are read like the holdout budget's, so a new box
    remembers a stop; none of them costs anything or is a holdout judgement.
    The wiring is `loop.RetrainBrake` (OMNI-231): `main.py --loop --loop-trigger
    model-error` asks it before each firing starts a cycle (a refused firing
    starts nothing and sends no error-budget page, since the stop has paged) and
    records each retrain whose proposal came back through
    `serve(after_cycle=...)`, under the cycle's own id (OMNI-255); a refused
    cycle or a proposer error retrained nothing and is not counted (OMNI-237,
    OMNI-254), so the firing stands for the next box. A retrain a cycle left
    open (`review_requested`, `rolled_back`, `feature_step`) goes on at the
    next tick as the same retrain (`RetrainBrake.resume`, OMNI-256): no new
    record, page or futility check, so a weekly run that stops when idle still
    revises or tries again within `--loop-max-cycles`. It is also recorded
    (`retrain_open`, then `retrain_closed` once a cycle finishes it), so a run
    that ends first hands it to the next box, whose loop carries it on before
    any new firing (`futility.open_retrain`, OMNI-287). Over budget, the
    trigger is not asked at all (OMNI-257): it would page that a cycle starts. The basis is
    the contract's training split, its span and series (`loop.futility_basis`),
    so a rotation or a new input series starts a fresh count. While the held-out
    fixture holds an adopted column its digest is part of the basis too; one
    that lost and was taken out leaves the basis, and an earlier stop, as before.
  - **A held-out set is replaced only by weeks no candidate has seen judged**
    (`holdout.plan_rotation`, OMNI-225, D5's rotation). `scripts/build_fixture.py
    --fixture <name> --rotate` takes the unbroken run of weeks after the
    committed set's last one (`specs/<name>/private.json`) that the trace answers
    and the release calendar covers, and stages them as the new held-out set
    together with a training split that now runs up to them, over the old set.
    One draft, so one review and one promotion move both; the new fixture's
    digest starts its budget at zero. It refuses with fewer than
    `brakes.holdout_rotation_min_weeks` fresh weeks and says which week makes
    enough: a small held-out set lets a lucky candidate clear the skill margin.
    Only weeks the build makes episodes of count (OMNI-298): a catch-up week or
    a withdrawn one is no episode. The new set starts at its first episode.
    A plain build or `--training` of a promoted private fixture keeps its
    committed weeks, because adding fresh weeks to a judged set would give
    judged weeks a new budget. The training split stays public series only.
    No build may lose a series the promoted episodes or training split show,
    such as an adopted column, unless a human names it with `--drop-series`
    (OMNI-368). A private column shows only in the gitignored episodes, so if
    the lineage says one was added on these weeks and they are not here, or
    are out of date, the build is refused too.
  - **A forecasting proposer may run code on its training split, and on
    nothing else** (`sis/workbench.py`, OMNI-206). A real proposer building a
    feature that has a training split (OMNI-205) gets a bounded tool loop: it
    may call `run_python`, one run per turn, and sees what the program printed,
    quoted as data; then it answers with the module as before. Each run is a
    fresh container of the gauntlet's docker sandbox with only `training.json`
    and the program, read-only, plus an empty scratch: no held-out fixture, no
    oracle, no tests, no network. It is refused in the subprocess sandbox, and
    `sandbox.allow_unsandboxed_llm` does not lift that; `run_cycle` refuses
    such a cycle before any spend. The limits are `proposer.workbench_*`
    (FORBIDDEN): runs, seconds per run, characters of output shown, wall time,
    the output limit of a turn that runs code, and spend. Before each turn that
    may run code, the spend limit must hold for that turn and an answer after
    it at their worst (input at the cache-write rate, output at its limit), or
    the turn may only answer; so the cycle reserves the spend limit plus a
    review at the reviewer's model's price (`org.workbench_estimate_usd`), and a cut-off answer's retry
    reserves the same. Every turn's cost is added as soon as it is known, so
    a later turn that raises loses none of it. A turn cut off mid-way is
    discarded and the model told. `proposer.workbench_runs=0` keeps the
    one-shot proposal; the stub and Class 1 always do.
  - **A forecast is screened on its training split's last weeks before a
    held-out judgement is spent** (`sis/pretest.py`, gate `pretest`,
    OMNI-325). The last 8 scored weeks of the split are a validation tail,
    asked as the held-out fixture asks its weeks; the candidate must beat the
    merged model there and be no worse than the baseline, or beat the
    baseline when nothing is merged yet. An episode shows only the series the
    held-out fixture shows, never the split's own context. The proposer's
    prompt and workbench show the split only as known before the tail's first
    question. A rejection is the `pretest` gate's, before the backtest, so it
    spends no holdout judgement. No screen, and nothing hidden, for a stochastic
    contract (eight weeks leave its comparison inconclusive), when the split
    is too short (under 34 scored weeks) or when any held-out episode shows a
    series the split lacks: the licensed LA spot price, a private sensor
    column. A screen, not a verdict: only the held-out judgement promotes.
  - **Candidate output is compared only as plain values, and never shares an
    input object with the other side** (OMNI-46/47). `sis/canonical.py`
    rebuilds output from exact builtins before every `==` — differential,
    acceptance (via a gauntlet-written `conftest.py` wrapping the contract's
    `public_api`), invariant, backtest, and the live canary — because a return
    type with its own `__eq__` passed every gate (H4). Each side gets its own
    `copy.deepcopy` of the input, made outside any timed window, because a
    candidate that emptied a shared list "agreed" with the reference, and one
    that grew it slowed the baseline (M10). Neither stops a candidate that
    tampers with the harness in its own process — that took OMNI-45 and
    OMNI-146.
  - **The exam is the candidate's to read, not to write** (OMNI-45 slice 1,
    M9/M8/M11). The candidate, oracle, baseline, tests, canonicaliser and
    fixtures live in one directory, the sandbox's `HOME`/`TMPDIR`/tool caches in
    another, off `sys.path`; docker mounts the first `:ro`. In both sandboxes
    every trusted file goes through `_GateContext.put`, which records its
    sha256, and after **every** gate — passed or failed — `tampering()`
    compares the directory with that record (modified, added, removed,
    symlinked or special files). A difference rejects the candidate as
    `tampered:` (episodic gate `tampering`) before anything else is concluded:
    the exam is on `sys.path`, so a planted `json.py` would shadow the standard
    library. A zero exit is no verdict: the interface, invariant and backtest
    scripts print a per-run token that the harness must see, and the acceptance
    gate needs pytest's own `N passed` line (`gauntlet._ended_without_verdict`).
    A candidate's own exception (or `sys.exit`) inside the invariant or backtest
    gate is a counted violation (`canonical.guard_exports`), never
    `harness: … crashed`.
  - **No gate shares a process with the candidate it judges, except SLO**
    (OMNI-146, M8). The acceptance, invariant and backtest gates run their
    trusted code (pytest, Hypothesis, the backtest replay) on the host in a
    harness process under the exam (`gauntlet._run_harness`), where `target`
    is a stand-in (`sandbox_worker.install_proxy`) that sends each call to the
    candidate's own `SandboxWorker` and returns the JSON-decoded answer. The
    interface gate asks a worker what the candidate exports. So the token, the
    pytest summary and the exit code come from a process the candidate never
    runs in. The stand-in keeps what an in-process call would show: an
    exception arrives as the nearest builtin in its hierarchy, a changed
    argument list is mirrored back, and a `SystemExit` is a plain failure. Only
    JSON crosses (a returned tuple becomes a list; an argument JSON cannot carry
    is `NotWireable`, the exam's fault). The acceptance tests' own
    `target.<name>` references are served too (`_names_the_tests_use`). **The
    SLO gate** still runs its candidate in the timing process, by design: it
    times one call at a time, and no input is timed twice there (OMNI-86). No
    shipped contract declares an SLO yet.
  - **No feature PR opens without the agent's own approving review**
    (OMNI-131, `sis/review.py`). Deterministic rules always run (a SOFT
    target; against the base, no new import off an allowlist, I/O call or
    indirect reach of a builtin), then,
    with a real proposer, a reviewer model whose reply is schema-checked and
    fails closed, its cost charged with the step. Changes requested send the
    head back for a revision judged against the base (neutral
    `review_requested`); after `loop.review_max_rounds` the feature is given
    up as a counted `review:` failure. See `docs/STAGED_DELIVERY.md`.
    **The rules are hygiene, not the execution boundary** (OMNI-258): they
    keep the easy routes to I/O (an off-list import, a module re-exported
    under another name, reflection with a computed, private or splatted name,
    a module bound to a new name, a `ZoneInfo` key that is a path) out of a
    human's queue. Python offers more routes than a static check can list;
    what stops generated code at run time is the docker sandbox. A new bypass
    is closed when it is cheap to, not chased.
  - Every gate ends in a human PR. Generated code MUST be fully typed. What
    counts as correct/better is per-target — see `sis/contract.py`.
- **Change-authorization policy (`sis/policy.py`) — what the loop may rewrite:**
  - FORBIDDEN (never, no override): guardrail/safety code — the gauntlet,
    what its refusals mean (`sis/verdict.py`, OMNI-208), its output
    canonicaliser (`sis/canonical.py`), the hot-deploy sandbox
    worker (`sis/sandbox_worker.py`, `sis/sandbox_worker_main.py`), what `develop`'s
    blue serves (`sis/develop_platform.py`, OMNI-133), what those judges decide
    with (`sis/canary.py`, `sis/metrics.py`, `sis/paths.py`, `sis/loadgen.py`, OMNI-202; a
    test fails when FORBIDDEN code imports a module that is not, unless the
    import is on its list with a reason), the agent's own review
    (`sis/review.py`, OMNI-131), who may merge a verified feature into
    `develop` (`sis/promotion.py`, OMNI-132), the contract layer (`sis/contract.py`, `sis/backtest.py`, `sis/invariant.py`,
    `sis/slo.py`, `sis/clock.py`), the ports with the `Sensor` and the shape
    of a reading (`sis/ports.py`, OMNI-31), the door sensor data comes in
    through (`sis/sensor_input.py`, OMNI-32), the capture trace
    (`sis/sensor_trace.py`, OMNI-33), the event signal derived from it
    (`sis/events.py`, OMNI-227), which discovered sources a human approved
    and whether their licence still reads as approved (`sis/sensor_sources.py`
    with `specs/sensor_sources.json`, OMNI-323), what a replay shows a model and the
    fixtures built from it (`sis/replay.py`, `sis/fixture_builder.py`,
    OMNI-35), how a sensor column gets into a fixture, which one, and the
    screen on training weeks (`sis/fixture_columns.py`, `sis/adoption.py`,
    `sis/pretest.py`, OMNI-325), the judgement of a candidate on a staged
    column (`sis/staged_exam.py`, OMNI-350) and when a cycle does it
    (`sis/staged_cycle.py`, OMNI-367), how a step with several candidates divides its
    spend (`sis/parallel.py`, OMNI-353), what each modelled actor may spend while
    another has work and whose cycle runs next (`sis/budget_share.py`, OMNI-358), which merged version a rollback restores and bars (`sis/rollback.py`, OMNI-359), what a candidate may remember of its exam and
    which weeks count then (`sis/memorised.py`, OMNI-226), which scenario generator drives a twin (`sis/scenarios.py`,
    OMNI-34; the generator itself is `specs/scenarios.py`), how a predictor's
    error is computed (`sis/prediction_error.py`, OMNI-36), which actors are
    modelled and at what error each is acted on (`sis/modelled_actors.py`,
    OMNI-356), the proper scoring
    rules a stochastic forecast is judged by (`sis/scoring.py`, OMNI-312), how judgements of a
    held-out fixture are counted (`sis/holdout.py`, OMNI-207), when retraining
    stops as futile (`sis/futility.py`, OMNI-228), what the
    proposer's workbench may reach and spend (`sis/workbench.py`, OMNI-206),
    the contract-author approval gate
    (`sis/contract_author.py`), which signed re-draft of a fixture may pass it
    (`sis/fixture_attestation.py`, OMNI-215), the door to the public landing page
    (`sis/site_export.py`, OMNI-229: only public series, a rejection's
    verdict without its reason, and never a line of a run's log),
    `specs/` (the exam itself — oracles, acceptance tests, domain laws, backtest
    fixtures), cost accounting (`sis/cost.py`), the brakes' decision logic
    (`sis/brakes.py`, OMNI-87: which brake trips, how much a failed cycle adds
    to the streak, whether an attempt fits the hard cap; the CEO actor that
    holds the state, `sis/roles.py`, stays STRICT, and the thresholds are
    `brakes.*` keys, `forbidden_` in the operator UI, so only a human edits
    them, by hand, env or CLI), the LLM boundary (`sis/llm.py`, OMNI-275:
    billing of lost calls, keys, transport, the reviewer's client; and
    `sis/llm_log.py`, OMNI-346: what is stripped from the record of its calls),
    settings/secrets, **the configuration
    (`sis/config.py` + `config.yml`, OMNI-27)**, the adapters,
    what a Serve replica runs and with which environment (`sis/serve_cloud.py`,
    `sis/serving.py`, OMNI-243), `Dockerfile.gauntlet` and its
    `gauntlet-requirements.txt` (OMNI-83), and the policy itself.
  - STRICT (off-limits unless `policy.allow_strict_changes` /
    `SIS_ALLOW_STRICT_CHANGES=1`, then needs human approval + justification +
    passing checks): all other engine code.
  - SOFT (optimisable; checks + review): the designated target(s) —
    `runtime/target.py`, `runtime/sort_target.py`, `runtime/roman.py` (Class 2,
    deliberately absent until an implementer writes it), `runtime/scenarios.py`
    (the scenario generator's working copy, OMNI-34, D7),
    `runtime/ca_price_persistence.py` (OMNI-36's predictor, Class 2, absent
    until built), `runtime/ca_price_wholesale.py` (OMNI-163's, likewise),
    `runtime/ca_price_wholesale_dist.py` (OMNI-316's, likewise),
    `runtime/wc_gasoline_stocks.py` (OMNI-360's, likewise),
    `runtime/wc_price_ex_ca.py` (OMNI-364's, likewise),
    extendable via
    `policy.target_paths` / `SIS_TARGET_PATHS`. **Guardrail classification always
    wins** — and that ordering is now load-bearing rather than tidy, because the
    target list is itself a config key: "name the config as a target, then
    rewrite the spend cap" is inert only because `classify` checks the guardrail
    list first. Asserted in `tests/test_config.py`.
- **The one write path into `specs/` is human-approved** (bar one sensor
  column and a signed re-draft, below) (`sis/contract_author.py`,
  OMNI-21/26): a spec drafts into `runtime/contract_staging/` (loop-writable, no
  gate reads it), and `promote()` raises `RequiresHumanApproval` with no
  override. **What is promoted is what was reviewed** (OMNI-68): staging writes
  a manifest of every file's sha256, and a human runs `python -m
  sis.contract_author review <name>`, then `promote <name> --digest <digest>
  --reason "..."` (audited); a digest or file that changed is refused. Worked examples stated in a spec transcribe into real assertions
  (values only, `ast.literal_eval` never `eval`); prose criteria and domain laws
  draft as `NotImplementedError` stubs, because the system cannot invent
  domain laws. A discrimination check runs the drafted exam against a null
  implementation before a human sees it, so an exam that asserts nothing is
  flagged rather than silently approved.
  The exception (OMNI-325, `docs/SENSOR_ADOPTION.md`): with
  `policy.sensor_adoption: auto_new_approved` (host-only), `sis/adoption.py`
  promotes a staged change that is exactly one new input column from an
  approved source, re-checked from disk by `sis/fixture_columns.py`, and only
  after a model passed on it from staging (OMNI-367). A private or licensed series goes
  only into the gitignored fixture. The command holds the run lock, and each
  write is audited and paged. The files, and the lineage that carries the
  spent holdout judgements over, belong to the fixture, so every contract
  judged on it shares them. Anything else stops at a human. The weekly AWS
  run only ever stages (OMNI-349): it passes `human`, keeps the staged change
  in the private bucket and never replaces one that waits for a review.
  A column can also be judged before it is promoted (OMNI-350):
  `sis/staged_exam.py` runs the normal gauntlet on the live contract plus the
  one staged column the caller names by digest, after the same check, on a
  private copy. `specs/` is never written. The judgement carries the held-out
  weeks in the episodic log (`staged_weeks`), and the holdout budget counts it
  by them even when the column is dropped. A model that passed waits beside
  the ledger; no branch or PR is opened for it.
  A cycle does this by itself (OMNI-367, `sis/staged_cycle.py`): while a column
  staged for its contract has no verdict, it proposes on that exam and judges
  there, under the same brakes and holdout budget, both checked before the
  spend. A candidate that never names the series is not judged, and three
  undecided candidates leave the column to a human. Once the column is in
  `specs/`, the held model is the next cycle's first candidate and passes every
  normal step.
  The other exception is a signed re-draft (OMNI-215): `promote_attested()`
  takes a rotation (the approved fixture's question and series over newer
  weeks) without a review. The weekly AWS box drafts it before its loop starts
  (`scripts/redraft_fixture.py`), and refuses unless the trace still starts with
  the approved fixture's lines and those rebuild the committed `private.json` byte
  for byte. The lines after them are not trusted, since the loop's role can write
  the bucket: EIA's file, downloaded again, must give every value they add to the
  new weeks or the training split, none dated before EIA can have released it, and
  no week may show a value that came out no sooner than its answer can have. An SSM document signs
  the digests (`infra/aws/attest_fixture.py`) with a KMS key that only its own role
  may use, and only for a box at most two hours old, never stopped, and told
  nothing but its boot step, so the loop has no path to a signature. `sis/fixture_attestation.py`
  checks the signature against `specs/fixture_signer.pem` and checks again what
  `specs/` can show: the same series, target and training start, every week newer
  than the old set, enough weeks, no other file. A brand-new fixture, a new
  input or a missing key is refused and stops at a human, licence check included.
  A human still merges the PR.
- Branches: `feature/*` → `develop` → `main`. Never push to `develop`/`main` directly
  (see workflow below).
- Secrets: `secrets.local.yml` (gitignored) locally; AWS Secrets Manager in cloud
  (`SIS_ENV=aws`). Never commit tokens.
- Destructive Jira/Confluence/GitHub actions and PR merges require human approval
  (`RequiresHumanApproval` in the adapters). **Canary→live promotion follows an
  *observed* merge** (OMNI-15): `Cloud.promote()` no longer raises, because doing
  so unconditionally made promotion unreachable rather than gated. Its only
  caller is `DevOps.observe_merge()`, which promotes solely when the PR reads
  back as `merged`. The agent cannot manufacture that — `merge_pr()` still raises
  in every adapter, and `Workspace`'s one merge-shaped method,
  `merge_feature_pr`, refuses unless the host set `policy.feature_promotion`
  to `ai` (both asserted by tests). By default it applies a human's decision
  and never makes one.
- **The agent may merge into `develop` only when the host turns it on**
  (OMNI-132, `sis/promotion.py`, FORBIDDEN). `policy.feature_promotion` is
  `human` by default; only `SIS_FEATURE_PROMOTION` or the CLI flag can set
  `ai` (`config.yml` may hold only `human`, the operator UI cannot edit it).
  With `ai`, the driver merges the PR of a cycle that ended
  `verified_awaiting_human_merge` after an approving review, then observes the
  merge as it would a human's (episodic `agent_merged`). Every adapter
  re-checks: base is the configured base and never `main`/`master`, a loop
  `feature/` branch in the same repo, only the target file changed, the head
  file hashes to the reviewed version, merge pinned to that head commit, and
  the head re-read after those checks (a head that moved is refused). A review
  by the proposer's own model never qualifies: the PR waits for a human. A
  merge GitHub does not show yet keeps the hold, and the loop's next poll
  promotes it and records it as the agent's. A refusal leaves the PR for a
  human. Releases to `main` stay human-only.
- Hard LLM spend cap + cost-per-accepted-improvement SLO + circuit breaker (CEO brakes).
  Which brake trips and how much an outcome counts is decided by pure functions
  in `sis/brakes.py` (FORBIDDEN, OMNI-87); the `CEO` actor in `sis/roles.py`
  only holds the state and calls them.
  **Brake state fails closed** (OMNI-61): written atomically (`sis/atomic.py`);
  a state file that exists but cannot be read boots the CEO with the breaker
  *open* and a named reason, and is never overwritten; `episodic.store=none` is
  refused with a real proposer or real adapters (no override — `jsonl` costs
  nothing). Operators pause/resume/reset through `python -m sis.admin`, each
  change with a written `--reason`, audited; a reset never touches spend.
  **Spend is reserved and saved before it is spent** (OMNI-157, H12): after
  the budget gate the CEO reserves the cycle's estimate, and the state is
  saved before the cycle goes on; the outcome replaces the reservation with
  the real cost. The floor (`org.DEFAULT_ESTIMATE_USD`) must cover a
  proposal and its review both run to their token limits
  (`proposer.output_limit`, `review.MAX_TOKENS`) on the default model; a test
  pins it (OMNI-218). A real proposer reserves the larger of the floor and
  that worst case priced for the configured model and `output_limit`
  (`org.proposal_estimate_usd`, OMNI-268), so a dearer model or a raised
  limit reserves what it may spend. A
  workbench cycle reserves more (`org.reserved_usd`); the loop's poll checks
  the same figure, and a refused cycle ends the run with one page (OMNI-240).
  **A cut-off proposal is retried once, reserved like a cycle of its own**
  (OMNI-219): the driver charges the cut-off call, reserves
  `org.retry_estimate_usd` for the retry at `proposer.retry_output_limit`
  (FORBIDDEN) and its review, saves, then sends it; the spend cap may refuse
  it. The retry's verdict decides the cycle. A retry cut off too opens the
  breaker with a reason that names both limits, since no cycle at them will
  do better. A proposal that met `proposer.workbench_spend_usd` instead is not
  retried (OMNI-365): a larger output limit makes each turn dearer, so it would
  meet that limit sooner. The cycle fails with a reason naming that key, and so
  does the breaker when it was the retry that met it. A save that fails, before or after, opens the breaker and
  pages, and a reservation no outcome replaced (found at boot, or still
  outstanding at the next reservation) counts as spent and as a failure. A failed save used to warn and go on, so a restart forgot the
  spend since the last save. **An older snapshot never replaces a newer one**
  (OMNI-158, H13): the loop and `sis.admin` both save the CEO's state, so the
  CEO numbers it (`version`, one more per change, within a `lineage` that a
  CEO started from unreadable state begins afresh) and the store keeps the
  higher version, checking and writing under one lock (jsonl) or transaction
  (DuckDB).
  **A step may work on several candidates** (`loop.parallel_candidates`, 1 by
  default, at most 4, FORBIDDEN; OMNI-212, OMNI-351 to 354; `sis/parallel.py`).
  Only a feature contract with no committed step yet. The proposals are made at
  the same time, each in a Ray process of its own (`roles.Proposer`), and
  judged one at a time in the order they arrive, by the one SWE actor. So no
  two gates share the machine, and with an SLO nothing is judged until every
  proposal is in. The first to pass every gate gets the one PR. The others are
  told to stop before their next model call or workbench run and are recorded as `not_judged`:
  their cost is charged, they are neither a failure nor an acceptance, and they
  use no held-out judgement. One whose proposal failed by itself, or whose
  process died (it costs its whole reservation), is recorded with that reason.
  - The CEO reserves each proposal and one review as separate entries, all or
    none (`CEO.reserve_slots`). An outcome replaces its own entry, and the
    review's too once its cost includes one. An entry worth $0 stays until the
    step is over, and the brakes are evaluated then. A step that never reported
    is settled whole, as one cycle would be; an error of the step itself is one
    outcome of its own, charged what was still reserved.
  - `parallel.plan` gives each proposal an equal share of what is left under
    the cap after one review, at most `proposer.workbench_spend_usd` and at
    least half of it (a one-shot proposal needs its full estimate). Too little
    money, or fewer held-out judgements left than candidates, means fewer
    candidates; the step says so.
  - A candidate's own rejection, or a proposal that failed, lets the next be
    judged. A pass ends the step, and so does a review, policy or harness
    verdict, an unsaved brake state or a spent holdout budget
    (`parallel.ends_step`).
  - A cut-off proposal is not retried inside such a step. If all are cut off,
    the breaker opens and names the limit they met: `proposer.output_limit`, or
    the spend each had, which fewer candidates or a larger budget raises.
  - Each candidate has its own episodic row, with the step's `step_id` and its
    `slot`; the `[cycle]` line lists every candidate's status and cost.

  **One loop works for several modelled actors** (OMNI-358; `loop.serve(actors=...)`,
  `loop.ActorTurns`, `sis/budget_share.py`). `main.py --loop --loop-trigger
  model-error` with no `--contract` watches every declared actor, each by its
  live contract; a named contract is a run of that one alone. With one actor
  declared nothing changes.
  - Every tick asks each actor's trigger. A breached error budget goes before a
    decayed skill, and among equals the actor with fewer cycles in this run.
    Work that has to wait is kept: its trigger is not asked twice.
  - One actor's step runs at a time, and it may work on several candidates as
    above, in slots named for its contract. Two actors' proposals are not in
    flight together.
  - **Stops are per actor**: convergence, a spent holdout budget, a refused
    cycle and the futility stop end that actor's turn. The loop ends when every
    turn is over, or with `loop.stop_when_idle` when none has work.
  - **Budget share** (D11). Each actor has a `share` in `sis/modelled_actors.py`,
    equal unless a human sets it, of what the cap had left when the run started.
    While a sibling also has work, a cycle reserves at most what is left of its
    actor's share, its retry included. Alone with work, an actor may use all
    that is left. A workbench proposal is given less to spend to fit, down to
    half of `proposer.workbench_spend_usd`; a one-shot proposal needs its full
    estimate. If every actor with work has too little share left for a cycle,
    the run ends and says so, even if the cap has money left. Spend is counted
    per run, from what the CEO's ledger lost during the actor's cycles.
  - **Brakes stay global**: the spend cap, the cost per accepted improvement and
    the circuit breaker cover all actors together. Known limit: the breaker
    counts failures in a row over all actors, so one actor's bad streak can
    still end the run for the others.
  - Whether one actor's open PR pauses the others is `loop.hold_per_contract`.
  - `python -m sis.admin actors` reads the episodic log per actor: spend,
    verdicts and held-out judgements used (`sis/actor_log.py`).

  **An exception inside a cycle is an outcome, and its spend is charged**
  (OMNI-55, M16). The cost of a proposal used to reach the
  driver only in `SWE.implement`'s return value, so a 403 at `open_pr` lost
  it: the cap never saw it and `--loop` died. Now the SWE's step never leaves
  by raising once a proposal was asked for; it returns the cost with the
  error. An error the proposer's own call raised (a rejected key, a rate
  limit) is labelled "in the proposer, while asking for the proposal", not
  "after the proposal" (OMNI-175). A model call that fails after it was sent
  (a lost connection, a timeout, a stream broken midway) may have been billed
  for tokens nobody saw, so `sis.llm` raises `LLMCallFailed` with the call's
  worst case (every request byte as an input token at the cache-write rate,
  plus the whole output limit) and the proposal, workbench turn or review
  charges it (OMNI-267); a request refused with an HTTP error status cost
  nothing and is charged nothing. An answer whose token counts cannot price
  it is charged the same worst case, with a stderr warning, and reports no
  usage, so the workbench sizes its next prompt from its own bound
  (OMNI-276): no usage block (some OpenAI-compatible servers leave it out), a
  negative count, no input counted, or no output counted for a reply with
  text or a tool call. Counts that price a turn include its cache tokens. `org.run_cycle` records anything else that raises as status `error`:
  charged, counted toward the breaker in full, a bug filed, a human paged, a
  canary set by that cycle retired. Only the refusals before any spend still
  raise, and a CEO that cannot be told: a loop that cannot reach its brakes
  must not go on.
  **One loop per box** (OMNI-151, M28): `main.py` holds an exclusive `flock` on
  `runtime/loop.lock` for the run, and a second start exits 3 naming the
  holder. Two loops would each restore their own CEO from one state file, so
  neither would enforce the cap for both (AWS run #7).
  **A trip pages a human** (OMNI-62), not only files a TES bug nobody watches:
  the `Notifier` port (SNS topic `adapters.notify_sns_topic_arn`, `sns:Publish`
  on that one topic) pages on a breaker trip, a spend-cap refusal, a broken
  sandbox, a loop that stops, and a boot from unreadable brake state. A failed
  page never breaks the loop; it is printed, emitted, and kept in the episodic
  store. Without a topic a real-adapter run warns, and the AWS preflight fails.


## Repo & GitHub workflow in detail
- Repo: **github.com/ozumpe/omnibase** (public since 2026-08-06). `gh` CLI is
  authenticated (account `ozumpe`, SSH). **Default branch: `develop`.**
- Flow: **`feature/<name>` → `develop` (integration sandbox) → `main` (tested releases).**
  Open PRs with `gh pr create --base develop`. CI must pass before merge; self-merge is
  fine (0 required approvals).
- **Never push to `develop`/`main` directly.** Client-side guard: `git config
  core.hooksPath hooks` enables `hooks/pre-push`, which blocks it (emergency override:
  `git push --no-verify`). Server-side rulesets are also active on both branches
  (GitHub Pro; ruleset ids `17153780` main, `17153781` develop) — the client hook
  is belt-and-suspenders, not the sole enforcement.
- **Every commit needs a Jira key or an explicit opt-out.** Same `core.hooksPath
  hooks` setting enables `hooks/commit-msg`, which rejects a commit message with
  neither an `OMNI-N` key nor a `No-Ticket: <reason>` trailer line (same style as
  `Co-Authored-By:`; emergency override: `git commit --no-verify`). A trailer, not
  free text like `[no-ticket]` — free text collides with prose *about* the marker
  (this hook's own commit needed to document it, which would otherwise trip the
  bypass). Merge commits and `fixup!`/`squash!`/`amend!` commits are exempt
  locally, so they can be made and then squashed with `git rebase -i
  --autosquash`. The hook is client-side, so the `commit-lint` CI job below is
  its server-side backstop for when it is bypassed or not enabled in a clone;
  it exempts merge commits only and fails a `fixup!`/`squash!`/`amend!` commit
  that was pushed unsquashed, whatever its message holds.
- CI (`.github/workflows/ci.yml`): `ruff` + `mypy --strict` + `pytest`. Runs on
  every push to `main`/`develop` and on **any PR regardless of base** (OMNI-16) — the `pull_request` trigger used to filter on `[main,
  develop]`, which matches the PR's *base*, so a PR stacked on a feature branch
  skipped CI entirely and could merge looking green with zero verification
  (what happened to #67/#68). The required status-check context is `test`.
  **Layout (OMNI-60):** `changes` classifies the diff; `lint` (ruff + mypy),
  `fast` (default pytest, then the `timing` tests serially), `serve` (`-m serve -n 0`) and `sandbox-docker`
  (below) then run as parallel
  jobs, all skipped on a **docs-only PR** (only `.md`/`.svg`/`.png` —
  an allowlist, so anything else runs everything), which runs `docs`
  (`pytest -m docs`: the tests that read the repo's Markdown) instead. `test`
  is an aggregator that always reports and passes only if the jobs *this*
  change needed succeeded — skipped counts as missing, not passed. A push to
  `main`/`develop` always gets the full run. No `paths-ignore`: a skipped
  workflow never reports `test`, and the PR waits on it forever. Decisions in
  `scripts/ci_gate.py` (pure, `tests/test_ci_gate.py`); shape pinned by
  `tests/test_test_layout.py`. **A test that reads repo Markdown, or a
  committed `.svg`/`.png`, must be marked `docs`** — the layout test flags an
  unmarked one (images since OMNI-268). Every job installs
  the `analytics` and `ui` groups (`.github/actions/setup`, OMNI-84): a test
  that `importorskip`s duckdb or panel would otherwise pass as skipped.
  `tests/test_ci_groups.py` fails when a test skips without a package only an
  uninstalled group brings.
  **Docker sandbox (OMNI-247):** `sandbox-docker` builds `Dockerfile.gauntlet`
  and runs `pytest -m docker -n 0 --require-docker`. A test that needs the
  image is marked `docker` and calls `tests.conftest.skip_without_docker()`: it
  skips on a laptop without the image and fails in that job, so the sandbox a
  real proposer requires is exercised on every code PR. The layout test flags
  an unmarked docker test or a private docker probe.
- Commit-lint (`.github/workflows/commit-lint.yml`): every non-merge commit newly
  introduced by a PR needs an `OMNI-N` key or a `No-Ticket:` trailer — the
  server-side backstop for the Jira-key convention above, for when
  `hooks/commit-msg` is bypassed or not enabled in a given clone. Runs on a PR
  against any base, same as `ci.yml` now. Required status-check context:
  `commit-lint`. **Except the release PR** (this repo's `develop` → `main`,
  OMNI-63): its commits were checked on the way into `develop`, or predate the
  rule — v0.2.0 carried 25 July commits from before it existed. Same-repo only,
  so a fork's branch named `develop` is still checked.
- After ANY `pyproject.toml` change, run `poetry lock` — CI fails on a stale lock file.
- `pyproject.toml`'s `version` tracks the last git tag (bump it as part of cutting
  a release, e.g. `git tag v0.1.5`); it had drifted to `0.1.0` across five
  releases (OMNI-22) before being corrected to match `v0.1.4`, the last actual
  tag — unreleased work on `develop` has no version number until its own tag.


## Operations in detail
- Run a cycle: `poetry run python main.py` (in-memory, no creds).
- Gates: `poetry run pytest` · `poetry run mypy --strict sis/ main.py scripts/` · `poetry run ruff check .`
- **`pytest` defaults to `-m "not serve and not timing" -n auto`** (fast inner loop, ~50s,
  parallel): it deselects the Ray Serve integration tests
  (`test_live_canary.py`, `test_serve_cloud.py`, `test_serving.py`,
  `test_loadgen.py`, `test_loop_serve.py`, 63 tests), which stand up a real
  cluster/Serve deployment and take minutes serially. **Not a full verification
  by itself** — run `poetry run pytest -m serve -n 0` (serial: they share a
  cluster and a port) before trusting a change touches Serve, or let CI run
  both halves, which it always does explicitly (`tests/test_test_layout.py`
  pins that it must, so the excluded half can never silently run nowhere).
- **A test that runs a real benchmark is marked `timing`**
  (OMNI-141). `-n auto` gives every xdist worker two benchmark workers, about
  3x the CPUs, and a starved run widens the interval until a clear win or loss
  reads `inconclusive` (L58, OMNI-274). The default run leaves them out; run
  `poetry run pytest -m timing -n 0`, as CI's fast job does after its parallel
  run. That includes a full cycle on a Class 1 contract, whose gauntlet runs
  in a Ray actor. To find them, record where `benchmark_runs_decision` is
  reached from the gauntlet (28 tests on 2026-12-09). A test whose verdict
  rests on live latency, such as a develop blue/green judgment that must
  switch or must retire a slower merge, is marked `timing` too (OMNI-310).
- **Writing a Serve test: `deploy_canary` attaches green at
  `DEFAULT_CANARY_WEIGHT` (5%), not 0.** A test that asserts blue answered
  must `shift_traffic(v, 0.0)` first, or it fails one run in twenty.
  `test_promotion_makes_the_candidate_the_new_baseline` did exactly that
  (`'green-answer' == [1, 2, 3]`, three CI failures). It
  looked like a replica race after a redeploy, but Ray's replica logs show
  the failing request going to green through the router that had just
  attached it — check those logs before adding a wait.
- Optional deps: `poetry install --with llm` (anthropic) · `--with real`
  (requests/boto3/pyyaml) · `--with analytics` (duckdb) · `--with ui` (panel).
- Operator UI (OMNI-28): `poetry run python -m sis.frontend`. Locally,
  `SIS_FRONTEND_AUTH=none` on the default loopback bind needs no OAuth app —
  GitHub exempts `localhost` from the HTTPS redirect rule. It refuses to start
  unauthenticated on any non-loopback bind. Panel is only partly annotated, so
  it is `follow_imports = "skip"` in the mypy overrides: otherwise the type
  gate would mean something different on a machine that has the `ui` group
  installed than on one that does not.
- Twin viewer (OMNI-40): `poetry run python -m sis.viewer` replays the
  autumn-2022 fixture (`specs/ca_price_next_week`) week by week; `--trace
  PATH` replays a capture instead (its latest weeks, or `--from`/`--to`),
  asking the predictor of `--contract` (default: `contracts.default`), and a second tab drives generated
  scenarios (hatched, labelled SIMULATED, D4). It draws the chain as a tank
  and pumps, with refineries and demand drawn empty (no adapter yet), and a
  toggle between what was published by then and everything. What to show is
  pure (`sis/twin_view.py`); `sis/viewer.py` only loads and draws. It is
  read-only and never reaches Ray (pinned by `tests/test_viewer.py`), asks
  the predictor in a sandbox worker (docker whenever docker and the image
  are there, unless `SIS_SANDBOX=subprocess` is set; it warns when the
  predictor runs in the subprocess sandbox, OMNI-269), and is served under
  the console's `frontend.*` rules on the console's port plus one. Reach it as
  `localhost`, not `127.0.0.1`: Bokeh's websocket refuses the other origin.
- **Configuration is one file: `config.yml`** (OMNI-27), generated from the
  schema in `sis/config.py` — every key with its default, doc, env var, and CLI
  flag. `poetry run python main.py --show-config` prints the effective values
  **and where each came from**. Don't restate defaults in prose anywhere: this
  list used to be a hand-maintained table in `README.md` and had already drifted.
  - Precedence: **CLI flag > env var > `config.yml` > built-in default.** Every
    legacy `SIS_*` var still works — it is the env layer.
  - Sections: `brakes`, `sandbox`, `policy`, `episodic`, `adapters`, `proposer`,
    `reviewer`, `canary`, `loop`, `model_error`, `sensor`, `contracts`,
    `frontend`. Each key is prefixed `forbidden_` /
    `strict_` / `soft_`.
  - **The prefix gates the human operator UI (OMNI-28), not the loop.** The loop
    is stopped by `config.yml` and `sis/config.py` both being POLICY-FORBIDDEN,
    at every tier. Naming the config as an optimisation target buys nothing —
    guardrail classification is checked first, and `tests/test_config.py` pins it.
  - Add a knob by adding one `Key(...)` to `SCHEMA`, then
    `poetry run python -m sis.config --write` (which re-renders *around the
    values already in the file*, so adding a key doesn't reset operator edits).
    A test re-renders the committed file from its own values and compares, so
    its **structure** cannot drift from the code. Values may now differ from
    their defaults, because the operator UI writes here (OMNI-28) — except for
    `forbidden_` keys, which a separate test pins to their defaults so that
    deleting `config.yml` can never weaken a guardrail.
  - Secrets are **not** here (`config.yml` is committed) — they stay in
    `secrets.local.yml` behind `sis/settings.py`. `ANTHROPIC_API_KEY` is a
    credential, not a config key.
  - `SIS_CONTRACT`/`SIS_CANARY`'s BEFORE-launch caveat still applies to the *env*
    layer only (actors snapshot the environment at creation); the file and CLI
    layers do reach the actors. Prefer `--contract`/`run_cycle(contract_name=)`.
- Real adapters: `cp secrets.example.yml secrets.local.yml`; then
  `poetry run python scripts/check_connections.py --deep` before a real cycle.
- Operate a running loop: `poetry run python -m sis.admin status|pause|resume|reset-breaker
  --reason "..."` (OMNI-61) — acts on the live CEO, audited to
  `runtime/operator_audit.jsonl`. `pause` idles the loop without tripping anything.
  With no loop running it changes the saved state instead, after settling a
  reservation no cycle reported on as the next CEO would (OMNI-301).
- Docker sandbox image: `docker build -t sis-gauntlet:latest -f Dockerfile.gauntlet .`
  It installs the gate tools (mypy, pytest and what they need; not hypothesis,
  whose invariant harness runs on the host since OMNI-146) from
  `gauntlet-requirements.txt`, hash-locked from `poetry.lock` (OMNI-83). After
  `poetry lock` moves one of them, run `poetry run python
  scripts/gauntlet_requirements.py` (`tests/test_gauntlet_requirements.py` fails
  until you do) and rebuild the image. The image carries the file's sha256 as
  a label (`gauntlet.IMAGE_PIN_LABEL`), and `gauntlet.ensure_sandbox_ready`
  refuses an image built from other pins, or from none.
- Confluence specs/docs live in the **"Software Development" (SD)** space (Atlassian MCP,
  cloudId `760ca470-0091-4601-9704-a56633b5e9b6`): Architecture, Validation Gauntlet,
  Codebase Guide, Guardrails & Operations, Milestone Roadmap, Risks & Next Steps.
- **Milestone plan lives in Jira: project `OMNI` ("OmniBase"), same cloudId**
  (<https://olafzumpe.atlassian.net/browse/OMNI>). Epics + stories for the next
  milestone; **this is the source of truth for what to work on next.** Move a story
  to Done as its PR merges, and reference the key in the commit/PR
  (e.g. "OMNI-6: contract-derived proposer prompt"). `docs/KNOWN_ISSUES.md` stays
  the canonical record of *defects* (H/M/L IDs); Jira holds *planned work*.
  Note the scratch project `TES` is where the **loop itself** files artifacts during
  live runs — don't put planning there.


## Gauntlet verdicts, known issues, tests and the loop around a human


**Before trusting a gauntlet verdict:** every gate but SLO judges its candidate
from outside the candidate's process (H2, M8), and the exam files are protected
(M9). **The SLO gate runs its candidate in the timing process** (one fresh
process per round, no input timed twice there,
[OMNI-86](https://olafzumpe.atlassian.net/browse/OMNI-86)); no shipped contract
declares an SLO yet. The Serve canary serves its candidate from a sandbox
worker (OMNI-48), but `--canary serve` is still refused with any non-stub
proposer (OMNI-49, no override) until a human lifts that.

**A refusal is typed, never read from its wording** (`sis/verdict.py`,
OMNI-208). Every failure `gauntlet.validate` returns carries a `Verdict`:
the gate (the episodic `reject_gate` name), the kind (`rejected`, `neutral`,
`harness` or `error`, fixed by the gate) and the sentence for people. The
roles carry it next to `reason` in their result dicts (`verdict.KEY`), and
the probe decision, the neutral statuses, the breaker's gate, the bug's
headline, the end of a feature and the episodic `reject_gate` all read its
fields. A candidate's own text can therefore say "harness:" or "timed out"
without changing whose failure it is (L27, L64). Only records written
before typed verdicts (old episodic rows, stored feature rejections) are
still parsed (`verdict.legacy`), and `tests/test_verdict.py` pins that no
other code calls the parser.

**Known issues:** `docs/KNOWN_ISSUES.md` is the canonical, ID'd list (H/M/L);
its High, Medium and Low sections are the open list. Reference the IDs in
commits and PRs. **Every entry starts with its Jira ticket**, open, won't-fix
and resolved alike, and `tests/test_known_issues.py` fails on an entry without
one. File the ticket first, then the entry; when it is fixed, move it to
"Resolved" and add a line to `CHANGELOG.md`.

**Tests.** `poetry run pytest` runs the fast half; the serve and timing halves run
separately ("Operations in detail" above), and CI runs all three. The suite
ignores your shell's `SIS_*` variables, Anthropic key and AWS credentials
(OMNI-59, `tests/conftest.py`); a test that needs a real backend asks for the
`real_env` fixture. No count is kept here: CI's is the one that matters, and a hand-kept one drifted.
**Known test flakes**: re-run, then file or update the ticket; never call a
failure environment noise.
- Open: L59 (`test_a_feature_is_planned_once_and_carried_on_after_a_restart`,
  OMNI-174), seen once under `-n auto`; its cycles run real benchmarks, so it
  is `timing` now too. L69 (OMNI-186) is fixed: those
  tests build `roman` now, which has no benchmark. L58 (OMNI-141) and
  OMNI-274 are fixed: benchmark-judged tests are marked `timing` and run
  serially.
- `test_correct_but_not_faster_is_rejected` and
  `test_a_candidate_that_breaks_the_clock_breaks_only_its_own` are **not**
  test-only: before the benchmark decided over runs on fresh workers
  (OMNI-223, M40), each accepted its candidate, about 13% slower than the
  baseline, in roughly one run in four to eight. If either goes red again,
  keep the run ratios from the reason before anything else.
- Before touching the benchmark gate, know what shaped it (OMNI-41): **a
  larger timing window makes pairing worse, not better.** Drift cancels in a
  ratio only as far as the two halves are adjacent in time: under 17× CPU
  oversubscription, 9 pairs × 10 inputs gave intervals up to [0.19, 1.18];
  99 pairs × 1 input gave [0.922, 0.934].

**How the loop behaves around a human** (each pinned by a test; the history is
in `CHANGELOG.md`):
- **It closes on a human merge** (`DevOps.observe_merge`, OMNI-15): while a
  canary holds green, `loop.serve(watch_merges=True)` polls the pending PR; a
  merge promotes the candidate and starts the next cycle. A PR closed without
  merging releases the hold as `human_declined`, never a failure (OMNI-57).
  Either decision is printed and logged at no cost, a merge as `human_merged`,
  never as a second accepted improvement (OMNI-185).
- **The VCS is the source of truth for what awaits a human** (OMNI-136):
  before every cycle (`loop.serve` and a single `main.py` run),
  `org.hold_for_open_prs` asks `VersionControl.open_prs()` and holds for the
  oldest open PR on a `feature/` branch. A failed listing holds (fail closed).
  Deliberately not in `bootstrap()`, which tools that never start a cycle also
  call. The real GitHub adapter also keeps the pending PR in the episodic
  state, checked at boot (OMNI-126).
- **Holds per contract, off by default** (OMNI-142, `loop.hold_per_contract`,
  strict). On, a PR holds only runs of its own contract (`feature.holds`),
  read from its title; one whose title names no registered contract still
  holds every run. A process runs one contract (`contracts.default`, or
  `main.py`'s contract) or every modelled actor's (OMNI-358), and the episodic state remembers one pending PR per
  contract (OMNI-282): a run of B neither adopts nor restores A's PR, and A's
  record, merged or closed meanwhile, is still there for A's next run. Off,
  every open `feature/` PR holds every run, as above.
- **One deploy slot per contract** (OMNI-357): blue, green, the live version
  and the pending PR are kept by contract in the `SelfModel`, and
  `Workspace.clouds` has one adapter per contract. A merge, a close or a
  restore touches only the slot its PR is in (`SelfModel.slot_of`), whatever
  `loop.hold_per_contract` says; that setting only decides which slots hold a
  run (`loop.holding_deployments`). A PR whose contract cannot be told has a
  slot of its own, which holds every run. `sis.admin status` and the operator
  console show one line per modelled actor.
- **A person can roll one contract back** (OMNI-359, `sis/rollback.py`,
  `sis.admin rollback`). The command opens a PR from
  `feature/rollback-<contract>-<version taken back>` that restores the previous
  merged version of the contract's target; a human merges it, and
  `DevOps.observe_merge` applies it like any merge. Rules:
  - Merged versions are read at each merged loop PR's merge commit
    (`VersionControl.landed_prs`), never from branch commits: a feature's steps
    were not merged by themselves.
  - The PR is the record. `org.settle_rollbacks` runs at start and before each
    cycle, and records any merged rollback the log does not hold, so one merged
    while nothing ran, or asked for on another box, is not lost.
  - The version taken back is refused against every baseline (gate
    `taken_back`), before the gauntlet runs: no held-out judgement. It is known
    by its exact hash.
  - The restored version is not judged again. An unfinished feature of that
    contract is dropped, because it started from the version taken back.
- **It closes a PR it did not verify** (OMNI-70): a cycle that ends
  `qa_rejected`, `canary_rejected` or neutral after its PR opened closes that
  PR with a comment giving the outcome (`org.close_unverified_pr`,
  `VersionControl.close_pr`), so the next start does not hold on it. Closing
  never merges; a person can reopen the PR. The adapters refuse to close a PR
  outside the loop's `feature/` branches. An `error` outcome leaves its PR
  open for a person. A failed close is a warning, and the hold above still
  catches the PR.
- **A feature is planned once and survives a restart** (OMNI-135): its spec
  page, epic and story are reused until its PR opens (`CTO.open_plan`). Each
  step's commit carries trailers (`feature.step_message`), and a restarted
  process finds a branch no PR was opened from
  (`VersionControl.unproposed_branches`) and rebuilds the feature from it,
  skipping a branch the base has moved past or one with a commit that is not
  a loop step.
- **A converged target stops the loop politely** (OMNI-138):
  `loop.converged_after` no-change or no-gain cycles in a row end `loop.serve`
  with "*contract* has converged" and a WARNING page. An inconclusive
  benchmark is neutral too but resets that count (OMNI-145).
- **The run's dataset syncs itself** (OMNI-140, `sis/artifact_sync.py`) every
  `loop.artifact_sync_every` cycles and when the loop stops for any reason;
  a failed sync warns and never stops the loop. Only `--loop` syncs, and it
  names its folder before the first cycle, so a hand sync after a killed loop
  aims at it rather than a new folder (OMNI-143). On AWS
  the loop runs inside tmux and tees `runtime/loop.log` (OMNI-139), and
  SIGHUP is a graceful stop like SIGTERM.
- **The Serve canary**: Ray Serve has no weighted split, so `CanaryRouter`
  (`sis/serving.py`) is the split and the only place a paired sample can be
  recorded; green is a separate Serve application, because one app restarted
  blue on every canary deploy (`docs/SERVE_CANARY.md`). Its verdict is paired
  (OMNI-50): green's error rate may not exceed blue's, and latency is the
  offline benchmark's bootstrap on total cost; an inconclusive interval
  retires green as a neutral `inconclusive` cycle, no bug and no breaker count.

Two traps L5 surfaced, both worth knowing before writing similar code:
- **Anti-gaming is only as strong as the input distribution.** A candidate that
  was silently wrong above a size threshold passed every gate until the oracle's
  random inputs spanned that range.
- **Env vars don't reach the role actors.** They are detached Ray actors in
  their own processes, inheriting the driver's environment when *created* — so
  anything exported after `bootstrap()` (including `monkeypatch.setenv`) is
  invisible. Per-cycle configuration must be passed as an argument.
