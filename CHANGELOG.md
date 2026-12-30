# Changelog

What each release of omnibase carried, newest first. A release is a git tag on
`main`, cut from `develop` through a release PR; the AWS box runs the latest
tag, never `develop`. `OMNI-N` is a Jira key
([board](https://olafzumpe.atlassian.net/browse/OMNI)); H/M/L IDs are defects
in [`docs/KNOWN_ISSUES.md`](docs/KNOWN_ISSUES.md) (open ones in full,
resolved ones as one line; the write-up is in the Jira ticket). Until 2026-10-31 this history lived in `CLAUDE.md`'s "Current status"
(OMNI-184).

When a change merges to `develop`, add a line under **Unreleased**; cutting a
release renames that heading to the new tag.

## Unreleased

- OMNI-364: a modelled actor for the retail price on the West Coast outside
  California, one week ahead (`specs/wc_price_ex_ca/`), on public EIA data, with
  its own holdout budget and an error budget of $0.07 a gallon. The sensor
  captures its series (`PET.EMM_EPMR_PTE_R5XCA_DPG.W`), which no other fixture
  shows: `ca_price_next_week` now names its inputs instead of taking every
  public series. The contract is registered once a human promotes its held-out
  weeks and its training split. On drafted ones its stub passes every gate.
- OMNI-360: a forecasting contract says how many weeks ahead it asks
  (`FeatureContract.horizon_weeks`, default 1, set by a human). The question
  and fixture builders, scoring, climatology and the pretest tail follow it.
  Above one week the questions overlap, so the skill interval works on blocks
  of neighbouring questions and the calibration band counts overlapping ones
  as fewer. One-week contracts keep their fixtures, scripts and verdicts. New
  second modelled actor: West Coast gasoline stocks four weeks ahead
  (`specs/wc_gasoline_stocks/`), on public EIA data, with its own holdout
  budget and an error budget of 1,500 thousand barrels. Its contract is
  registered once a human promotes its held-out weeks. On drafted ones its stub
  is calibrated, but its gain over "no change" is inconclusive.
- OMNI-395 to OMNI-399 (M77–M79, L119–L120): five follow-ups to the multi-actor
  loop and per-actor rollback (PR #358): `GitHubVersionControl.landed_prs()`
  no longer fails past 1,000 closed PRs and uses `sort=updated` with `ETag`
  (`304`) and an `updated_at` watermark so steady-state cycles stop on page 1;
  re-requesting a rollback after closing an earlier PR opens a fresh
  `feature/rollback-<contract>-<sha>-r<attempt>` branch; multi-actor
  `bootstrap()` restores remembered `pending_pr` holds for all watched actors
  under `loop.hold_per_contract=True`; per-actor budget-share refusals no
  longer page CRITICAL `"spend cap reached"`; and unrelated pre-reserve disk
  sync or orphaned-reservation spend is excluded from an actor's share via
  `cycle_spend_usd`.
- OMNI-394: the acceptable model error that starts a retrain
  (`model_error.mae_budget`) is $0.10 a gallon, down from $0.15. Both merged
  California price models stay under it in every scored window so far. The
  held-out exam's own $0.15 tolerance is unchanged.
- OMNI-359: `sis.admin rollback --contract <name> --reason "..."` opens a PR
  that puts the previous merged version of that contract's one file back
  (`sis/rollback.py`, FORBIDDEN). A human merges it. The engine then shows the
  restored version as live, scores it and compares the next retrain with it,
  records who asked, why and both versions (`human_rollback`), and refuses the
  version taken back before any gate runs. It costs nothing, uses no held-out
  judgement and touches no other actor. A rollback merged while nothing ran is
  found in version control at the next start.
- OMNI-358: one loop works for several modelled actors (`loop.ActorTurns`).
  Every declared actor's trigger is asked, a breached error budget before a
  decayed skill. Convergence, a spent holdout budget and the futility stop end
  that actor's turn, not the loop; the spend cap, the cost per accepted
  improvement and the breaker stay global. While two actors have work, each may
  reserve no more than its budget share (`sis/budget_share.py`, FORBIDDEN,
  equal by default); an unused share goes to whoever has work. `sis.admin
  actors` shows spend, verdicts and judgements per actor. With one actor
  declared, as today, nothing changes.

## v0.13.0 — 2026-12-29

Second Phase C release, cut before the 2026-12-31 AWS run, the first weekly one
with `--discovery`. Sensor discovery now goes all the way: the run settles and
stages columns (OMNI-349), a candidate can be judged on a staged column before
`specs/` changes (OMNI-350), and the loop does so by itself (OMNI-367). A
forecast is judged over all held-out weeks together (OMNI-216), with a gate
against remembered values (OMNI-226) and a hash-chained sensor trace (OMNI-192).
Several candidates can be proposed at once, off by default (OMNI-212). Each
modelled actor is declared once and has its own deploy slot (OMNI-356, 357).
Fixture re-drafts can be signed without a review by hand, off by default
(OMNI-215). The landing page refreshes itself and shows stocks, supply and
sensor lags (OMNI-348, 328, 329, 332). Also: the weekly review's fixes
(OMNI-368..393). Two things need the base stack applied: signed re-drafts, and
the box's right to delete a dropped column under `discovery/staging/`.

- OMNI-367: the loop judges a staged sensor column by itself
  (`sis/staged_cycle.py`, FORBIDDEN). While a column waits for a verdict, a
  cycle on its contract proposes with the column in and judges it from staging:
  reserved, charged and counted like any other, with no story, branch or PR.
  With the model-error trigger a waiting column also starts one cycle by
  itself. A model that passed is the first candidate once the column is in
  `specs/`, without a second proposal. `auto_new_approved` promotes a column
  only after a model passed on it, in `sis.adoption settle`; it used to write
  the column first. The `--discovery` run fetches the staged column, the ledger
  and the held models before the loop and writes them back after it. The box's
  role may delete under `discovery/staging/` only (base stack apply needed), so
  a column that lost leaves the bucket.
- OMNI-393 (L118): the `ca_price_wholesale_dist` README and the comment in
  `sis/contract.py` describe the baseline as it is since OMNI-375: up to 52
  trailing weekly changes from the state shown.
- OMNI-392 (L117): the embedded-data gate also counts a table of short codes
  whose lengths vary: 16 or more words in a row within 2 characters of each
  other. A single character between them does not end the run.
- OMNI-391 (L116): when an approved sensor source's traces cannot be fetched,
  the AWS run logs and pages it and scores nothing, instead of scoring a week
  without its adopted column. The EIA capture still runs.
- OMNI-390 (L115): a cycle that fails after its PR opened now names that PR in
  its result, its episodic event and its page.
- OMNI-389 (M76): the review rules check a module name in a function that
  imports it even if the function binds the name a second time. OMNI-385 had
  excused it, which hid `random._os.system` from the rules.
- OMNI-388 (L114): `QA.review` now returns its re-run `gauntlet_seed` and
  `worst_miss` on rejections and inconclusive results, and `org.run_cycle`
  records them on the episodic event instead of keeping SWE's passing seed.
- OMNI-387 (L113): `SWE._finish_feature` now records `pr_id` and updates
  `SelfModel` (`set_pr_contract`, clearing active feature/plan) immediately
  after `open_pr` succeeds, before `transition`, so a transient Jira error
  cannot lose the opened PR or restore the finished feature.
- OMNI-386 (L112): `site/supply.js` `drawBalance` now computes Year-over-Year
  deltas across both sides of the balance sheet when `stock_change` or
  `adjustment` flips sign vs. 12 months earlier instead of showing `–`.
- OMNI-385 (L111): `sis/review.py` `rule_findings` now respects local variable
  shadowing of safe module names (`copy`, `time`), validates
  `ZoneInfo.no_cache` and bare `ZoneInfo` aliases, and flags `.format()` /
  `.format_map()` on non-constant strings.
- OMNI-384 (L110): `sis/staged_exam.py` `judge` now checks `memorised.refusal`
  upfront before `gauntlet.validate`, refusing cleanly without writing a
  spurious `rolled_back` harness row.
- OMNI-383 (L109): `sis/memorised.py` allowlists prose Unicode punctuation in
  docstrings, counts space-separated fixed-width ASCII token tables (16+
  consecutive equal-length tokens), and stops duplicating `standing()` text in
  `refusal()` on non-date episode names.
- OMNI-382 (M75): `infra/aws/site.tf` now permits `s3:ListBucket` on
  `series/*` alongside `runs/*`, and `scripts/export_site_data.py` treats a
  missing `series/episodic_scored.jsonl` (`NoSuchKey`/`404`) as an empty scored
  series instead of aborting GitHub Pages deploys.
- OMNI-381 (M74): `_workbench_complete` now counts `_WORKBENCH_CLOSED` bytes on
  Turn 0 as well as later turns, `workbench.tool_result_text` bounds
  JSON-encoded output bytes to `limit`, and `workbench.may_run_code` budgets
  both tool-result framing and `_WORKBENCH_CLOSED` so a permitted code turn
  still fits its final answer.
- OMNI-380 (M73): `sis.parallel.stands_for` now prefers judged failures over
  `not_proposed` proposer errors so a transient proposer error cannot close an
  open model-error retrain, and `RetrainBrake.started` re-queues unproposed
  first-cycle `"error"` work instead of dropping the firing as idle.
- OMNI-379 (M72): a surviving detached `CEO` actor now reconciles newer
  disk-persisted brake state from offline commands (`CEO.sync_from_disk` in
  `org.bootstrap`, `org.run_cycle`, and `sis.admin`), firing the breaker alarm
  if settling an orphaned offline reservation newly opens the breaker, and
  `sis.text_signals.run` exits early before reserving when no approved source
  has a registered adapter (and clamps reservations with `affordable()`).
- OMNI-378 (M71): `scripts/aws_scheduled_run.py` now syncs
  `runtime/contract_staging/` to S3 with `--delete` so settled/dropped staged
  columns are not resurrected on the next ephemeral box, and
  `sis.adoption.settle_staged` matches staged digests across sibling contracts
  sharing a fixture home.
- OMNI-377 (M70): `sis.error_series.score_trace` now loads and merges approved
  discovered and text sensor traces (`adopted_traces`) through the sensor door
  alongside `eia.jsonl`, and `scripts/aws_scheduled_run.py` syncs them from S3
  before `scripts/capture_sensor.py` scores live predictors.
- OMNI-376 (M69): `scripts/score_capture.py --predictor` and `sis/viewer.py` now
  support stochastic contracts (`ca_price_wholesale_dist`) and pass
  `error_series.samples(contract)` to the sandboxed predictor.
- OMNI-375 (M68): `specs/ca_price_wholesale_dist/oracle.py`'s
  `persistence_samples` now derives up to 52 trailing weekly changes directly
  from `state["readings"]` instead of hardcoding 2018–2019 `TRAINING_CHANGES`,
  `tests/test_ca_price_wholesale_dist.py` drops rotation-breaking equality pins,
  and `scripts/aws_scheduled_run.py --redraft` validates rotatable private
  fixtures locally before launching EC2.
- OMNI-374 (M67): `sis/research.py` now opens its researcher LLM client with
  `record_prompt=False`, matching `sis/text_signals.py`, so raw third-party web
  pages from `fetch_page` are never persisted to `llm_calls.jsonl` or S3.
- OMNI-373 (H25): `CEO.reserve` and `CEO.reserve_slots` now settle an orphaned
  reservation before checking the breaker and hard cap, and `CEO.reserve`
  returns `bool` so a single-slot cycle on a surviving detached `CEO` halts,
  persists the settled state, and files/pages the breaker alarm before any LLM
  spend if settling the dead cycle tripped a brake.
- OMNI-372 (H24): `DevOps.observe_merge` now frees its own deploy-slot hold on
  its `"already live"` return path (without touching another PR's hold),
  `loop.serve` clears stale holds on already-live PRs instead of deadlocking,
  and `org.decision_result` ignores repeat `"already live"` observations so
  lagging VCS PR listings never write duplicate merge rows.
- OMNI-370 (L107): a failed model call no longer throws away the text flags already
  paid for. Each source's flags are written and its documents marked read before
  the next source, also when a call is lost or refused, or the run hits its time
  limit. The other sources are still read, and the command exits 1. No text source
  is approved yet.
- OMNI-369 (L106): the scout scores which way a series moved. It never read the
  target's own move, so a series that moved the wrong way ranked as high as one
  that explains the price, and could be staged first. The move now comes from the
  captured EIA trace; when it cannot be known, the report says why. No source has
  an adapter yet, so no ranking changes today.
- OMNI-371 (L108): text signals and the scout find the text schema of the contract
  whose fixture a contract is judged on, so the weekly run's
  `ca_price_wholesale_dist` is no longer refused. No text source is approved yet.
- OMNI-368 (L105): `scripts/build_fixture.py` refuses, by name, a draft that would
  lose a series the promoted fixture shows, such as an adopted sensor column. A
  rotation used to drop it in silence. `--drop-series` loses one on purpose. If a
  column was added on the current weeks and the private episodes are missing here,
  the build is refused until they are synced. No column has been adopted yet, so
  no build changes today.
- OMNI-215: the weekly AWS box can re-draft an approved fixture and have it signed,
  so a rotation needs no review by hand (`aws_scheduled_run.py run --redraft`,
  off by default). It drafts before the loop starts, checks the approved fixture
  still rebuilds byte for byte and that EIA's file agrees, and an SSM document
  signs with a KMS key neither the box nor the run's keys can use
  (`infra/aws/fixture_signer.tf`). `scripts/adopt_fixture.py` promotes it
  through `sis/fixture_attestation.py` (new, FORBIDDEN), which refuses a new
  fixture, a new series or any other file. Needs the base stack applied, the new
  runner policy, and the public key in `specs/fixture_signer.pem`; without the key
  every attestation is refused. A human still merges the PR. After review, before
  the first use: the box checks every line the trace gained since the approval
  against EIA's file and its release times, so a trace the loop edited is not
  signed for; the signer allows only the boot step on a box under two hours old;
  and the runner policy can no longer stop or start a scheduled run's own box.
- OMNI-215: the wholesale fixture's recipe names its six series. It took every series the trace
  holds, so the next rotation would have added PADD 5 refinery utilisation, which
  the approved fixture does not show.
- OMNI-332: the landing page has a fourth tab, "Sensors & Lag": how old each
  kind of figure is when we first see it, beside the release date a backfill
  assumes; how many series we hold for each level from nation to city; and
  every series with its report, unit and accepted range
  (`scripts/export_sensors.py`, `site/data/sensors.json`). Lags come from the
  trace's two times, and no value reaches the file. The licensed spot price is
  one line without its id. The file is rebuilt by hand from a trace: the Pages
  workflow may not read one.
- OMNI-329: monthly movements of crude and products between the five PADDs and
  the U.S. supply balance (26 public EIA series, `EIA_SUPPLY_SERIES`, from the
  Petroleum Supply Monthly). The weekly capture takes them from the same
  download into their own trace, `eia_supply.jsonl`, kept in the bucket like the
  stocks'; no model or exam reads it. A month is dated at its last day and taken
  as known 65 days later. The landing page's map tab has a "Where the oil moves"
  card with flow arrows and the balance (`scripts/export_supply.py`,
  `site/data/supply.json`); totals that don't add up are refused.
- OMNI-350: a candidate can be judged on a staged sensor column before `specs/`
  is written (`python -m sis.staged_exam judge`, `sis/staged_exam.py`,
  FORBIDDEN). The change is checked first, as before an automatic promotion,
  and a copy of it is judged by the contract's normal gates. A column that helped
  a model pass stays staged for a human, with the model held beside the ledger;
  one that lost is recorded as rejected and dropped. The judgement counts
  against the contract's holdout budget either way (`staged_weeks` in the
  episodic log). The loop does not call it by itself yet.
- OMNI-366 (L104): a parallel step's proposer whose death is noticed only after
  another candidate passed is recorded with the reason; it was charged its whole
  reservation (which was right) as `not_judged: no reason recorded`. The tests
  of the order of candidates wait for what they depend on, not for 1 or 2
  seconds.
- OMNI-328: weekly gasoline and crude stocks by PADD, at Cushing and in the SPR
  (17 public EIA series, `EIA_STOCK_SERIES`). The weekly capture takes them
  from the download it already makes into a trace of their own,
  `eia_stocks.jsonl`, kept in the bucket; the trace the models read and every
  exam stay as they were. The landing page's map tab has a "Fuel stocks" panel
  (`scripts/export_stocks.py`, `site/data/stocks.json`), refreshed with the map.
- OMNI-349: with `--discovery`, the weekly AWS run also settles the last sensor
  column and stages the next one for a human's review, always in mode `human`.
  The staged change is kept in the private bucket (`discovery/staging/`) and
  pages once, without values. `sis.adoption stage` no longer replaces a column
  that waits for a review, and waiting is a log line, not a failure. The box
  needs a release with this change; an older one skips discovery.
- OMNI-357: each contract has its own deploy slot: blue, green, live version and
  pending PR in the `SelfModel`, and one deploy adapter in the `Workspace`.
  Merging or closing one contract's PR no longer touches another's, and after a
  restart both are held. A PR whose contract cannot be told still holds every
  contract. Which PRs hold a run is still `loop.hold_per_contract`, off by
  default. `sis.admin status` and the operator console show one line per
  modelled actor.
- OMNI-356: each modelled actor is declared once, in `sis/modelled_actors.py`
  (FORBIDDEN): its contracts and the live one, the series it forecasts, the
  unit, and its own error budget, skill floor and breach length, with
  `model_error.*` as the default. Scoring, the model-error trigger, the futility
  stop and the worst-weeks list read the target from there. A capture scores
  every declared actor, not only the run's contract. Only California's price is
  declared, without thresholds of its own, so the trigger decides as before.
- OMNI-365 (L103): a proposal that stopped at the workbench's spend limit is no
  longer retried at a larger output limit, which only made it dearer. The
  cycle's reason, and the breaker's when a retry stops there, name
  `proposer.workbench_spend_usd` instead of the output limits. An answer cut off
  at its output limit is still retried once.
- OMNI-212 (OMNI-351 to 354): a step of a feature contract can ask for several
  proposals at the same time (`loop.parallel_candidates`, at most 4; the AWS
  run's `--parallel`). They are judged one at a time in the order they arrive,
  the first to pass gets the one PR, and the rest stop and are recorded as
  `not_judged`. Each has its own reservation under the same spend cap. Off by
  default: with 1, a step works as before.
- OMNI-209: the Serve canary (`canary.backend=serve`) and develop blue/green
  (`canary.develop_blue_green`) are marked experimental and frozen until
  omnitrack Phase E. No code is removed and their tests keep running.
- OMNI-348: the landing page shows every recorded run, not a hand-made export of
  November's: each idea and what stopped it, quiet runs, and the total cost. Its
  scoreboard separates weeks after the merge (live) from weeks before it. The
  Pages workflow rebuilds both daily from the private run records through
  `sis/site_export.py`, as an AWS role that can read only those files
  (`infra/aws/site.tf`; needs one apply and the `SITE_ROLE_ARN` secret, else the
  committed data is shown). A run for another contract also scores the page's
  own predictor, so its scoreboard keeps moving.
- OMNI-249 (L57): the scheduled run has only the locked-down way left. The
  runner policy was swapped and a watched run passed on 2026-12-25, so
  `infra/aws/box`, the OpenTofu download and `AWS-RunShellScript` are gone,
  with `--allow-branch-ref`, `--bucket` and `--tofu`. A run whose keys can't
  see the two documents is refused.
- OMNI-346: every LLM prompt and answer is kept (`sis/llm_log.py`): each call is
  appended to `runtime/llm_calls.jsonl`, credentials stripped, and uploaded to
  the run's private S3 folder. Before, a run kept only counts, cost and verdict,
  and a rejected candidate's code was lost.
- OMNI-347 (L102): the `[cycle]` line no longer compares a workbench
  proposal's output tokens over all turns with the limit of one call
  (`out 25155/16000 tokens`). It prints the total, the number of turns and the
  last turn against its own limit, and the episodic log records all three.
- OMNI-202 (L74): `sis/canary.py`, `sis/metrics.py`, `sis/paths.py` and
  `sis/loadgen.py` are FORBIDDEN, like the judges that decide with them; a
  test walks what all FORBIDDEN code imports.
- OMNI-192: captures in the sensor trace are hash-chained. A past value that
  is edited, deleted or reordered fails the read, naming the capture where the
  chain breaks. An existing trace still reads; its next capture starts the
  chain and seals what came before. After that, never capture into it with an
  older release.
- OMNI-216: a forecast is judged over all held-out weeks together. For
  `ca_price_wholesale` a paired 95% interval must confirm the 10% margin over
  persistence, else the verdict is `backtest_inconclusive` (neutral, but it
  uses a holdout judgement), and a tail budget (at most 1% of weeks off by
  more than 10%) replaces the 15% tolerance on every week. The same
  inconclusive verdict applies to `ca_price_wholesale_dist`, which used to call
  it a rejection. A retrain must beat the merged model at the same
  confidence, an inconclusive one is tried again, and a merged model that is
  itself inconclusive is only replaced by one that beats it. The worst miss is
  recorded as `worst_miss` in the private episodic log only.
- OMNI-226: a new `embedded_data` gate refuses a forecast that carries more
  than 100 numbers in its literals (`proposer.embedded_numbers_max`). Each
  cycle says how many held-out weeks are after the proposing model's training
  cutoff (`proposer.training_cutoffs`); `proposer.memorised_weeks=refuse`
  judges on those alone. For Claude Opus 5.6 that is 0 of 354 today, so the
  default is `warn`. Docker tests check that neither a gate nor the workbench
  can open a connection.

## v0.12.0 — 2026-12-25

First Phase C release (epic OMNI-311), cut before the 2026-12-25 AWS run.
New: stochastic contracts are judged on CRPS, calibration and shock-weighted
weeks (OMNI-314, 315, 320), and the first one, `ca_price_wholesale_dist`
(OMNI-316), can be built and judged on the weekly AWS run (OMNI-341,
OMNI-344). Sensor discovery (OMNI-321) has a worklist, a web researcher, a
scout, text flags and an adoption step (OMNI-322..326); discovery on the AWS
run is off by default, and adopting a series still needs a human by default.
The default Anthropic model is Claude Opus 5.6 (OMNI-343), with a larger
token limit for text signals to match (OMNI-345). The scheduled run's AWS
keys can be locked to two fixed documents (OMNI-249), which changes nothing
until the base stack is applied and the runner policy swapped. Also: the
post-v0.11.0 review's fixes (OMNI-288..309) and `docs/CONFIG.md`, a reference
for every setting (OMNI-339).

- OMNI-345: raise `discovery.text_output_limit` from 1000 to 8000 so
  `claude-opus-5-6`'s always-on thinking does not truncate text-signal JSON
  extractions (matches `review.MAX_TOKENS` and `discovery.research_turn_limit`).
- OMNI-249 (L57): the scheduled run's AWS keys no longer need a shell on the
  box or the right to launch one. The base stack gains two SSM documents:
  one launches the box from a release tag, none older than the base stack's
  (one box, one size, one encrypted 40 GB `gp3` disk), the other runs a
  named step of the box's own release. The runner policy allows only those.
  The driver keeps the old way until the policy is swapped
  (`docs/AWS_RUN.md`, "Moving to the locked-down keys").
- OMNI-344 (H23): the backtest gate can judge `ca_price_wholesale_dist`. Its
  script was longer than Linux allows for one command-line argument, so the
  gate never started; harness scripts now go in on standard input.
- OMNI-342: a sandbox kill after a timeout waits until docker reports the
  container stopped, sending the kill again if needed, and warns if it
  still runs after 15 s (fixes a CI flake where the worker reported a
  container stopped that was still running).
- OMNI-325 (sensor adoption, story 1): `sis/fixture_columns.py` (FORBIDDEN)
  adds one input series to a held-out fixture, as known by each episode, and
  refuses any other difference; `holdout_lineage.json` beside it lets
  the new fixture inherit the old one's used holdout judgements.
- OMNI-325 (story 2): `sis/adoption.py` (FORBIDDEN) picks the best approved
  candidate series for a contract, stages it as a new input in
  `runtime/contract_staging/` for a human to promote, and records staged,
  rejected and adopted series per held-out weeks.
- OMNI-325 (story 3): `policy.sensor_adoption` (host-only, `human` by
  default). `auto_new_approved` lets the loop promote a staged column from an
  approved source and page; `python -m sis.adoption settle` records the first
  holdout verdict on it and, after a failed one, restores the contract (in
  `human`, stages the restore), keeping the spent judgements.
- OMNI-325 (story 4): a `pretest` gate before the backtest screens a forecast
  on its training split's last 8 weeks, which the proposer's prompt and
  workbench no longer show; a rejection there spends no holdout judgement.
  Skipped, hiding nothing, when the held-out episodes show a series the
  split lacks (so not for `ca_price_wholesale`, whose fixture shows the LA
  spot price).
- OMNI-325 (story 5): an end-to-end test on synthetic data adopts a planted
  driver and takes a decoy out again, judged by the real backtest gate.
- OMNI-325 (review of PR 333): contracts sharing a fixture share its holdout
  lineage; a private source's series never reaches a git-tracked file; new
  absences and extra fields go through the sensor door; only a backtest
  rejection or a merge settles a column; promotion writes each file whole and
  the index last; `sis.adoption` takes the run lock and audits each write; an
  adopted private column resets the futility stop; `pretest` skips stochastic
  contracts and shows only the held-out fixture's series.
- OMNI-325 (second review of PR 333): a passed feature step or one declined PR
  no longer blocks a column's verdict; taking a losing column out leaves an
  earlier futility stop standing (the lineage records its `origin`); a column
  is promoted only if the captured trace gives the same values; a sibling
  contract passes over a series its fixture already holds.
- OMNI-321: `discovery.research_spend_usd` is $5.00 (was $1.00), and a run
  spends at most what the hard spend cap has left, where before a cap that
  did not fit whole refused the run.
- OMNI-343: the default Anthropic model is `claude-opus-5-6` ($4 / $20 per
  MTok, was `claude-opus-4-8` at $5 / $25) for the proposer, the agent's
  review, the sensor researcher and text signals. It needs an organization
  without zero data retention. The review's token limit is 8000 (was 4000),
  since thinking counts toward it and this model always thinks.
  `discovery.search_model` stays on Haiku 4.5.
- OMNI-341: the weekly AWS run can build `ca_price_wholesale_dist` (Phase C).
  It is a forecaster for the model-error trigger (after the twin, which stays
  the default); a stochastic predictor is scored by the median of its
  contract's seeded draws per week; the driver fetches the private weeks the
  contract is judged on (`ca_price_wholesale`'s) and takes `--trigger repeat`
  for a first build; a sampled contract's proposer is told its real bar
  (seed, CRPS, calibration, shock weighting, scenario bounds), not the
  deterministic one.
- OMNI-321: `scripts/aws_scheduled_run.py run --discovery` runs the worklist,
  research, text signals and the scout after a clean loop exit, keeping their
  state in the bucket under `discovery/` (the base stack must be re-applied
  for the box's write access); off by default, and no step can end the run.
  Discovery has its own time limit (`--discovery-minutes`, 30), a page read
  stops at its deadline even from a server that trickles bytes, and research
  pays only for weeks whose miss is `discovery.research_min_ratio` times the
  shock threshold, at most `discovery.research_max_tries` times per week.
  `docs/SENSOR_ADOPTION.md` is the design for OMNI-325 (not built).
- OMNI-326 (sensor discovery 5): `python -m sis.text_signals run` reads
  licence-approved text sources, has the researcher model extract a fixed
  schema per contract, keeps only events whose verbatim quote checks out, and
  writes weekly 0/1 flags known at publication time into
  `runtime/sensor_traces/text/`. No text stored; spend capped by
  `discovery.text_spend_usd` under the hard cap. No text adapters yet.
- OMNI-324 (sensor discovery 3): `python -m sis.scout run` captures each
  approved source that has an adapter (through the licence gate and the sensor
  door, into `runtime/sensor_traces/discovered/`) and ranks its series per
  unexplained week, tagged "warns ahead" or "explains after the fact" by
  `known_at`, into `runtime/discovery/candidates.jsonl`. Bounded by
  `discovery.scout_max_fetches*`; a failing source is a logged skip. No
  adapters are written yet. `HttpDataFetch` reads text data as sent.
- OMNI-323 (sensor discovery 2): `python -m sis.research run` has a model
  search the web for sources that could explain the worklist's unexplained
  weeks, pre-scan each licence and file one proposal in Jira
  (`discovery.proposal_project`, TES) with a licence checklist; new weeks
  only, a source already proposed gets a comment. Spend is capped per run
  (`discovery.research_spend_usd`, $1.00) and reserved under the hard cap
  (`brakes.reserve_saved`/`charge_saved`). Web search and page fetch sit behind
  a new `WebResearch` port (replay by default; Anthropic's search tool and an
  https text-only fetch for real). No discovered source's data is read unless
  a human lists it in `specs/sensor_sources.json` with its licence's sha256
  (`sis/sensor_sources.py`, FORBIDDEN; a changed licence refuses and pages).
- OMNI-339: `docs/CONFIG.md` documents every setting: engine keys (tables
  generated from `sis.config.SCHEMA` by `scripts/config_reference.py`), other
  env vars, secrets, contract fields and Terraform variables.
  `tests/test_config_reference.py` fails when one is missing.
- OMNI-338 (L101, Olaf's option A): every loop validation runs with a fresh
  seed from `secrets` (`gauntlet.validation_seed`), every gauntlet `Result`
  carries it, and the cycle's episodic record keeps it as `gauntlet_seed`
  (private log only), so a stochastic candidate is never judged twice on the
  same noise draws and any verdict can be rerun. An unchanged resubmission is
  still not judged again.
- OMNI-333: the landing page's map tab no longer overflows a 390px screen
  (`.map-controls` wraps and may shrink), and each deploy stamps `style.css`
  and the scripts with their content hash (`scripts/stamp_assets.py`, run by
  the Pages workflow), so a returning visitor never pairs new HTML with a
  cached old stylesheet.
- OMNI-337 (L100): Serve test setup (`tests/conftest.py`'s
  `reset_serve_apps`) fails with the application's name and the original
  cause when Serve's status or a delete fails, or an application is still
  listed afterwards, instead of reusing a cluster that may hold a stale
  application. An unstarted Serve still has nothing to reset; session-exit
  cleanup stays best-effort.
- OMNI-322 (Phase C 7, sensor discovery 1): `python -m sis.discovery worklist
  --contract <name>` lists the weeks the live predictor missed by more than the
  training split's shock threshold (or that a futility stop named), tags each
  explained (refinery-outage flag, or an input past its own training
  threshold) or unexplained, and appends new ones to
  `runtime/discovery/worklist.jsonl`. Offline; licensed series are never used
  or written. Proposed STRICT.
- OMNI-316 (Phase C 5): the first stochastic contract, `ca_price_wholesale_dist`,
  after Olaf's design: `ca_price_wholesale`'s held-out weeks and training split
  answered with 32 seeded samples, CRPS skill against persistence plus the
  training split's weekly changes (margin 10%), calibration within z = 3,
  explained shocks (LA spot jump, US retail move, or PADD 5 stocks drop)
  weighted 3, a plausible-prices invariant, a supply-shock bound (the median
  rises), its own holdout budget of 25 and a stub whose spread is derived from
  the public training split. `runtime/ca_price_wholesale_dist.py` joins the SOFT
  targets.
- OMNI-334 (H22): a stochastic backtest samples each episode with its own
  seeds, hashed from the run's seeds and the episode
  (`backtest.episode_seeds`); the incumbent gets the same set. Before, every
  question got the same seeds, so a model drawing from its seed alone showed
  the same noise on every week, and an exact model failed calibration on some
  runs. The Phase C demo's candidates now draw from their seed alone.
- OMNI-335 (H21): `scoring.calibration` accounts for discrete rank-grid
  `attainable_coverage(samples, level)` in both the expected coverage and
  binomial band when `samples` is given (passed by the stochastic backtest from
  `sampled_runs`), preserving deterministic mid-rank tie handling and refusing
  sample counts whose attainable coverage is 0 or 1 at declaration.
- OMNI-336 (L99): `scoring.crps` avoids intermediate overflow in weighted
  adjacent-sample spans (e.g. `crps([-1e308, 1e308], 1e308) == 5e307`) while
  keeping full precision for nearby large values.
- OMNI-317 (Phase C 6): `scripts/phase_c_demo.py`, a credential-free demo of
  the stochastic gates on a seeded synthetic contract: a calibrated model is
  accepted, an always-climatology one rejected for no skill, an over-confident
  one rejected as miscalibrated, all through `gauntlet.validate` in the
  subprocess sandbox (SENSOR_RUNBOOK.md).
- OMNI-315 (Phase C 4): distributional invariants and scenario bounds for
  stochastic contracts. The invariant gate hands a stochastic contract's laws
  the N seeded samples (each a finite number), and new contract field `bounds`
  (`invariant.ScenarioBound` with `scoring.Bound`s) states expected bounds on a
  seeded scenario's forecast, e.g. after a shock the median rises and the 90%
  interval widens. Seeds ride in the reject reason; bounds only refute, so a
  contract with them needs a held-out skill check.
- OMNI-320 (Phase C 5a): shock-weighted held-out scoring for stochastic
  contracts. New `FeatureContract.shocks` (`ShockWeighting`): a held-out week
  that moved beyond a quantile of the training split's weekly moves is a shock;
  it weighs more in the skill and incumbent comparisons only when the
  contract's oracle says a known input moved with it. Unexplained shocks keep
  weight 1 and are counted (`Result.unexplained_shocks`, "likely missing input"
  in the reason). `scoring.paired_comparison` takes optional weights.
- OMNI-314 (Phase C 3): a stochastic forecast must be calibrated as well as
  skilled. The held-out coverage of central intervals (PIT from ranks; levels
  0.5 and 0.9, band of two binomial standard errors) is checked before skill;
  an over- or under-confident candidate is rejected with its own reason. New
  contract field `calibration` (`scoring.CalibrationCheck`). A stochastic
  contract with held-out episodes must name a skill check and hold at least
  `calibration.min_questions` (default 20) of them.
- OMNI-327: the landing page is restyled as a dark dashboard after Olaf's
  OmniTrack mock-up: a sticky header with three views (forecast and
  scoreboard, regional price map, attempts, cost and loop; `#map` and
  `#tried` open one directly), a KPI strip, an area inspector beside the map
  and the attempts as a table. Every value it showed before is still shown;
  mock-up sections with no data source are filed as OMNI-328..332 under
  OMNI-321. No web fonts or third-party scripts.
- OMNI-309 (L97): `python -m sis.viewer --trace` replays the trace's latest
  weeks (or `--from`/`--to`) with the predictor of `--contract` (default
  `contracts.default`), draws only the readings from a little before that
  window, and refuses a malformed fixture episode by name instead of crashing.
  STAGED_DELIVERY and ENGINE_RULES now name the reviewer's own model,
  `self_reviewed`, every config section, PADD 5 utilisation with
  `sis/events.py`, and `sis/promotion.py`, `sis/futility.py`, `sis/events.py`
  and `sis/llm.py` as FORBIDDEN.
- OMNI-306 (L94): a conversation turn or token count without tools sends no
  tool fields to Anthropic (`tools`, `tool_choice`) or to Gemini's
  `countTokens` (`tools`), as the OpenAI-compatible adapter and Gemini's
  turns already did.
- OMNI-310: the two develop blue/green tests whose verdict rests on live
  latency (a merge that must switch, a slower merge that must be retired) are
  marked `timing`, so they run serially after the parallel run instead of on a
  loaded box.
- OMNI-313 (Phase C 2): the backtest gate's stochastic comparator. A contract
  with `determinism: stochastic` is sampled in one worker batch of
  `sampled_runs` seeds per episode (new contract field, default 32) drawn from
  the validation's seed; a candidate not reproducible under its seed (including
  period-N cycling), or one whose held-out samples ignore it, is rejected;
  held-out episodes (at least 2 when `BacktestSkill` is set) are scored by CRPS
  and must beat the baseline by the skill's margin and, on a retrain, the
  merged model, each by a paired t-interval on the margin-adjusted contrast
  (a tie loses; unmeasurable baselines are harness faults). Also hardens
  `sis/scoring.py` (OMNI-312): exact non-negative empirical-CDF integral for
  CRPS (no `inf - inf → 0.0` overflow or large-offset cancellation), exact
  paired margin contrast `c_i - (1 - m) * r_i`, `t_quantile` bounds validation,
  and strict `bool` checks on `brier`/`log_score`. Deterministic contracts run
  a byte-identical script.
- OMNI-307 (L95): the GitHub adapter's write reads the file first through the
  same check as `_get_file` (a 5xx retried, any failure but a 404 raised), so
  a 403 or an outage on the read no longer turns into a write without the
  file's sha and a misleading 422.
- OMNI-304 (L92): the agent's review rules find `locals()`, a dunder built
  from constant pieces (`'__' + 'class' + '__'`, `'_' * 2`, `''.join`,
  f-strings), `string.Formatter`, and a module reached through other modules
  (`re.enum.bltns`, `collections.abc.sys`, `from re import enum`). The
  reviewer's reply is read object by object, so braces in its prose no longer
  hide the answer, and two different answers are not an approval.
- OMNI-305 (L93): a promotion that brings episodes (a rotation, a rebuild)
  removes the episode files under `specs/<name>/backtests/` and
  `private/backtests/` that it does not name; one that brings none (a
  training split alone) leaves them. Staging removes a symlink named for the
  contract instead of following it.
- OMNI-308 (L96): a gate's harness that ends on a worker timeout or crash
  closes every sandbox worker it opened before `os._exit`, the backtest's
  incumbent included, so none keeps running and no `/tmp/sis-worker-*`
  directory is left behind (`sandbox_worker._OPEN`).
- OMNI-319 (Phase C): the price map refreshes itself. The Pages workflow
  rewrites `site/data/prices.json` from EIA's public bulk file at every
  deploy and on Tuesdays and Thursdays, with no commit or merge; a refresh
  that fails, or whose newest week is over 15 days old
  (`export_price_map.py --max-age-days`), deploys nothing. The scoreboard
  still comes from the run's records.
- OMNI-318 (Phase C): the landing page has a price map. EIA's weekly retail
  regular gasoline for the U.S., its regions, nine states and ten cities
  shades each state by the finest area covering it, with a ranking, the
  change on the week and a slider over the last year.
  `scripts/export_price_map.py` writes `site/data/prices.json` from the bulk
  file through the sanitising door and `sis.site_export` (its own allowlist;
  never the trace, never a model input); `scripts/build_us_map.py` made the
  shapes from us-atlas (ISC).
- OMNI-312 (Phase C 1): `sis/scoring.py` (FORBIDDEN), proper scoring rules for
  a forecast given as samples: CRPS (energy form, exact for the samples'
  empirical distribution), Brier, log score and `exceedance_probability`, all
  lower-is-better; non-finite or empty input is refused, never scored as 0.
  `paired_comparison` decides per-question score differences against a
  reference by a margin with a Student-t interval (a tie loses). The Student-t
  quantile the benchmark uses moved here unchanged.
- OMNI-293 (M56): `scripts/aws_secret.py` uploads every LLM key it finds
  (`$GEMINI_API_KEY`, `$OPENAI_API_KEY` or the file's blocks, as well as
  Anthropic's), checks each with its provider (refusing on a rejected
  `--provider` key and skipping a rejected unneeded one with a warning), and
  requires the ones `--provider` names (Anthropic by default).
  `aws_scheduled_run.py run` takes
  `--proposer-provider/--proposer-model/--reviewer-provider/--reviewer-model`,
  exports them and each provider's key on the box, and ends before any spend
  if the secret lacks one.
- OMNI-294 (M57): a user turn holding tool results and text folds the text
  into the last `functionResponse` output for Gemini, avoiding both mixed
  parts and consecutive `user` turns so the workbench's closing note no longer
  draws a 400.
- OMNI-295 (M58): when the merged model a retrain must beat cannot be asked
  (its worker breaks, hangs starting, or a call times out or dies), the
  backtest gate ends as a harness fault instead of scoring persistence for it.
  It gets as long as the candidate, and the harness twice the gate's time. Its
  own failures (code that does not load, an answer that is not a number)
  still score as the baseline. QA judges a retrain against what the SWE did
  (the local module when nothing is merged), and a revision of a retrain is
  judged as one.
- OMNI-296 (M59): the outage flag's week before is the previous week on
  record within two hours of seven days, so the weeks across a daylight-saving
  change are flagged; a blanked utilisation now withdraws the flags made from
  it with an absence in `events.jsonl`.
- OMNI-297 (M60): `build_training` records `question_at`; the declaration
  check bounds every `known_at` by it (and it by the first held-out week), so
  a Monday capture before a Tuesday question is kept and a record after a
  Thursday question is refused. A split without it is checked as before.
  `load_training` refuses the licensed series the contract names.
- OMNI-299 (M62): a harness fault, timeout or tampering is counted against
  the holdout budget by the gate it happened at: `validate` ends its reason
  with `[at the <gate> gate]` unless it already names that gate last, so the
  benchmark and SLO faults that named no gate (or a candidate's words naming
  an earlier one) count. A futility retrain is recorded with the predictor
  version it started from (`trigger_predictor`); one whose error after was
  measured on that same version (rejected, or not merged yet) counts as no
  cut in error, so a market dip no longer resets the streak.
- OMNI-301 (M64): with no loop running, `sis.admin` settles a reservation no
  cycle reported on (`brakes.settle_saved`) before it shows or changes the
  saved CEO state, as the next CEO would on boot: `status` counts it as spent
  and as a failure, and a `reset-breaker` it saves is not undone by that
  charge. A `RuntimeError` from `ray.init` falls back to the saved state too.
- OMNI-300 (M63): `save_state` refuses, with `StateUnreadable`, to replace a
  key whose saved state `load_state` would refuse (not an object, or in
  DuckDB not JSON), as it already did for an unreadable file. DuckDB's
  `episodes` gets a `seq` column, so records sharing a timestamp come back in
  the order written, as the jsonl store gives them.
- OMNI-298 (M61): `build_fixture.py --rotate` counts only the fresh weeks the
  build makes episodes of toward `brakes.holdout_rotation_min_weeks`: a
  catch-up week known before its question, or one withdrawn since, no longer
  counts, and the refusal names them. The new held-out set and its training
  split start at the first episode, so a later `--training` rebuild after
  promotion gives the same `held_out_from`. The weeks the trace answers are
  dated in the release calendar's timezone, as the build dates them.
- OMNI-303 (M66): the landing page counts one accepted improvement per pull
  request that passed every gate (or was merged), none for a feature's
  intermediate steps, a second record of the same PR, or a PR a human closed
  without merging (`site_export.improvements`). Persistence reads each week's
  actual from every row of the contract, so a new model's first scored week
  keeps its baseline. The margin shown is the contract's own skill margin.
- OMNI-302 (M65): the operator UI's config panel re-reads `config.yml` after
  each save and clears the `strict_` confirmation, so the next save compares
  against what is on disk: a saved `strict_` key is not resubmitted, and
  putting a value back is a change. An unset choice (`canary.backend`) offers
  "(unset)" instead of showing its first choice, which made every save submit
  a `strict_` change. `operator.save_edits` reads, writes and audits under an
  exclusive lock (`runtime/config.lock`).
- OMNI-288..292 (H16..H20): five High fixes from the post-v0.11.0 review.
  `main.py --loop --loop-trigger model-error` now resolves the watched
  forecaster before `bootstrap()` (and refuses an explicit non-forecasting
  `--contract`) instead of running cycles on `sum_of_divisors` (OMNI-288).
  `prediction_error.ask_in_sandbox` converts non-harness `WorkerError`s
  (import failures, exits, crashes, timeouts) into failed-week answers so the
  error series and `model_error` trigger record them, while re-raising
  `harness=True` sandbox faults (OMNI-289). `_gate_slo` runs in an isolated
  code directory (never mounting `ctx.tmpdir`'s backtest fixtures), protects
  its report pipe and `perf_counter` with a per-round nonce and `BaseException`
  handling, redacts held-out exception messages, and `_gate_backtest` runs
  `TRAIN` episodes strictly before `HOLDOUT` episodes (OMNI-290). Step commits
  record `Sis-Model:` so `promotion.self_reviewed` covers resumed and
  multi-step features (failing closed on unattributed legacy commits), and
  finishing a multi-step feature on `"no further gain"` records the branch
  head's `candidate_sha` rather than the rejected step's (OMNI-291). Cut-off
  retry reservation prices the review on `reviewer.llm_model`, workbench turns
  check `spend_usd` before the closed final turn and bound worst-case charges
  by pre-counted input tokens, and an unaffordable workbench retry refuses
  cleanly instead of crashing as a cycle `"error"` (OMNI-292).
- OMNI-287 (L91): a retrain still open when the weekly box run ends (its
  cycle limit, the spend cap, the runner's time limit) is carried over to the
  next box. The brake records it in the episodic log (`retrain_open`, closed
  by `retrain_closed`, `sis/futility.py`), and the next box's loop carries it
  on before reading any new firing, as the same retrain: no new page,
  futility count or firing. Before, it was lost with the box and nothing
  retried it for about 8 weeks.
- OMNI-286 (L90): with `--loop-trigger model-error`, a tick that reads a
  new window prints one `[loop] model-error <trigger> (window to <date>): …`
  line per trigger, giving its reason and `k of N window(s) in a row` (or
  `fired`), and a series shorter than one window says nothing was judged.
  It prints only when the reading changes, and carries MAE and skill only.
- OMNI-285: `sis/cost.py` prices six Gemini models (4 Carbon, 4 Neon,
  4 Hydrogen, 3.1 Pro preview, 3.8 Flash, 3 Flash preview), so the Gemini
  adapter can be used; each at its higher rate where Google lists two.
- OMNI-87 (L43): the brakes' decision logic (`evaluate_brakes`,
  `failure_weight`, the streak and budget checks, the brake config and the
  fail-closed boot state) moved from `sis/roles.py` (STRICT) into the new
  `sis/brakes.py`, which is FORBIDDEN. The CEO actor stays in `sis/roles.py`
  and calls it. CLAUDE.md and ENGINE_RULES now say which part is which; the
  `brakes.*` thresholds stay `forbidden_` config keys only a human changes.

## v0.11.0 — 2026-12-17

Last batch of the hardening cycle (epic OMNI-233), cut before the 2026-12-17
Thursday AWS run so it soaks on the box. New, all off by default: the loop
can approve a verified feature into develop by AI (OMNI-132), size a feature
by itself (OMNI-134) and hold a PR to its contract (OMNI-142); any model from
any provider with an adapter (Anthropic, Gemini, OpenAI-compatible) can sit
behind the LLM port (OMNI-275). Fixes: the Serve canary Lows (OMNI-72, 74,
75, 76, 77), the docker sandbox image (OMNI-83), the AWS runner's SIGTERM
handling (OMNI-266, OMNI-283), unmetered answers charged their worst case
(OMNI-276), and review findings on AI merge, the LLM port, the canary router
and test secrets (OMNI-277..282, OMNI-284), plus KNOWN_ISSUES bookkeeping
(OMNI-85/86).

- OMNI-280 (M52): AI promotion follow-ups. A merge GitHub did not show yet
  was recorded as not merged and dropped the hold; it now stays held and the
  loop's next poll promotes it, recorded as the agent's merge. A review by the
  proposer's own model no longer lets the agent merge. `merge_feature_pr`
  re-reads the head after its checks and refuses one that moved. The log no
  longer says "promoted" for a merge that was not.
- OMNI-284 (M55): Serve canary follow-ups. Green's replica gets the router's
  timeout and kills a hung sandbox worker at it, instead of keeping it (and
  the calls queued behind it) for the worker's own timeout; an infinite or
  NaN `green_timeout_s` is refused. A merged file GitHub cannot read back is
  promoted with an `unverified` warning instead of silently. A release on the
  legacy path reports its `fallback`. `loop.feature_min_step_gain` above 1 is
  refused (config keys may now declare a `maximum`).
- OMNI-282 (M54): holds per contract (OMNI-142) follow-ups. The episodic
  state remembers one pending PR per contract, so a PR for another contract
  no longer replaces it and a merge or close made meanwhile is still recorded
  on the contract's next run; an older single record still reads. A surviving
  detached cluster's green canary for another contract's PR no longer holds a
  run, and `main.py --contract` asks the VCS for its own contract's PRs.
- OMNI-281 (M53): provider adapter follow-ups. Tool-call arguments that are
  already an object are accepted and unreadable ones are charged; Gemini's
  blocked prompt is a refusal, a missing text is empty, and tool calls get
  unique ids; a request with no tools sends no tool fields; 429 and 5xx
  replies are retried up to three times; the workbench reserves its review
  at the reviewer's price.
- OMNI-283 (M51): the scheduled runner's SIGTERM gaps. A SIGTERM that landed
  between the run's last line and the tear-down's deferral, or inside an
  error handler, escaped `run_once` and could leave the box up while `main`
  said it was taken down; it is now caught wherever it lands, the box comes
  down, and the run reports. A held SIGTERM is spent when its deferral ends,
  so a later `tofu` step never raises a stale one. `tofu` runs in its own
  session, so a SIGTERM to the runner's process group no longer reaches it.
- OMNI-276 (L89): an answer whose token counts cannot price it (no usage
  block, a negative count, no input counted, or no output counted for a reply
  with text or a tool call) is charged the call's worst case, as a call lost
  after sending is, with a `[sis] WARNING` line, instead of what the counts
  said. It reports no usage, so the workbench's bound on the next prompt is
  not reset to zero. All three adapters (Anthropic too) share the check, and a
  metered turn's price includes its cache tokens.
- OMNI-266 (review): `Terminated` is a `BaseException`, so a SIGTERM that
  lands inside a boto3 call is no longer wrapped by botocore into an
  `HTTPClientError` and retried as a failed poll while later SIGTERMs are
  ignored. SIGTERM during the opening check is a refusal (exit 3, nothing
  changed); it waits for a running `tofu` step and for the tear-down instead of
  killing them; the report keeps the loop's lines read while it wound down; the
  wind-down grace is 1 minute (was 3).
- OMNI-83 (review): the docker sandbox image no longer installs `hypothesis`
  (and `sortedcontainers`): no gate uses it in the container since the
  invariant harness moved to the host (OMNI-146). Rebuild the image. The
  rebuild hint names the configured `sandbox.image`, and the image's pin label
  is read afresh on each check instead of cached per process, so an image
  rebuilt (or docker started) after the first check is seen.
- OMNI-132: optional AI approval of a feature into `develop`, off by default.
  `policy.feature_promotion` (FORBIDDEN, `human` by default) can be set to
  `ai` only by `SIS_FEATURE_PROMOTION` or `--policy-feature-promotion`;
  `config.yml` may hold only `human` (new host-only keys) and the operator UI
  cannot edit it. With `ai`, the driver merges a PR whose cycle ended
  `verified_awaiting_human_merge` after an approving review, through the new
  `VersionControl.merge_feature_pr`, and promotes it as it does a human's
  merge (episodic `agent_merged`). The adapters refuse `main`/`master`, any
  base but the configured one, other branches, forks, a PR that changes more
  than the target, and a head that is not the reviewed version; the GitHub
  merge is pinned to the reviewed head commit. A refusal leaves the PR for a
  human. `merge_pr` still raises everywhere. `sis/promotion.py` is FORBIDDEN.
- OMNI-142: holds per contract, off by default. With `loop.hold_per_contract`
  on, a feature PR awaiting a human holds only runs of its own contract; a PR
  whose title names no registered contract still holds every run
  (`feature.holds`, `feature.holding`). Off, any open PR of the loop's holds
  every run, as before.

- OMNI-134: dynamic feature size, off by default. With
  `loop.feature_dynamic_size` on, a feature ends when a step gains less than
  `loop.feature_min_step_gain` or three gains in a row shrink, never past
  `loop.feature_hard_cap`; the reason is the PR's "Finished because". Off, the
  fixed `loop.feature_max_steps` rule is unchanged (`feature.finished_by_size`).

- OMNI-275: any AI model from any provider that has an adapter. `sis/llm.py`
  gains a Gemini adapter (`gemini`, the Gemini API at
  `adapters.gemini_base_url`) and an OpenAI-compatible Chat Completions
  adapter (`openai`, at `adapters.openai_base_url`), and every adapter passes
  one contract test
  (`tests/test_llm_contract.py`). The agent's review can use its own
  provider and model (`reviewer.llm_provider` / `reviewer.llm_model`,
  defaulting to the proposer's); the cycle reserves for the dearer model and
  the preflight checks each. A provider's key comes from its variable or its
  block in the secrets source. An unpriced model is still refused before
  spend. Unset, nothing changes.
- OMNI-72 (L26): a live-canary rejection files one bug, not two. The cycle
  reuses the bug DevOps filed for the verdict, and files its own only when
  the canary ended in an error.
- OMNI-85/86: KNOWN_ISSUES listed L41 and L42 as open again after a develop
  merge, though both were fixed; the open copies are gone, and
  `tests/test_known_issues.py` fails on an ID that is both open and resolved.
- OMNI-75 (L29): the live canary's router bounds every call to green with
  its own timeout (`DEFAULT_GREEN_TIMEOUT_S`, 2 s). A slower answer is a green
  error, and in `SHADOW` the caller gets blue's answer without waiting for a
  slow or hung candidate.
- OMNI-77 (L32): when DevOps cannot tell which backend holds a canary (a
  release without a PR, or a PR a restarted DevOps never canaried) and Serve
  may hold it, the legacy fallback is reported: a `fallback` reason in the
  result, a `canary_route_fallback` self-model record and
  event, and a warning line (`roles.canary_route`).
- OMNI-76 (L31): a Serve promotion serves what a human merged, read back from
  the base branch, not the source the canary started with. When they differ,
  the result carries `not_canaried`, the self-model and telemetry get
  `promoted_not_canaried`, and a warning line is printed
  (`serve_cloud.promotion_source`).
- OMNI-74 (L28): closed by OMNI-48's sandbox worker, now pinned. A Serve
  replica gets the candidate's answer as JSON and an error as a builtin
  exception with a message, so the router and DevOps never unpickle candidate
  objects; `tests/test_canary.py` plants a return value and an exception whose
  unpickling runs code and checks that only plain data leaves the replica.

## v0.10.2 — 2026-12-10

Second batch of the hardening cycle (epic OMNI-233), cut before the
2026-12-10 Thursday AWS run so it soaks on the box. A retrain the model-error
trigger starts is judged against the merged model, not just persistence
(OMNI-237, OMNI-253..257), and the weekly run now starts cycles only on a
sustained model error and stops when idle (OMNI-242). The gauntlet's
containment is tighter (OMNI-259), a lost model call is charged its worst
case (OMNI-267), the AWS run survives a failed log read and verifies its
downloads (OMNI-266), and the docker sandbox's gate tools are hash-locked
(OMNI-83: rebuild `sis-gauntlet:latest` after updating). The SLO gate times
no input twice in one process (OMNI-86), plus the mid-point review's
follow-ups and Lows.

- OMNI-86 (L42): the SLO gate no longer lets a memoising candidate answer its
  timed calls from a cache. It made a warm-up call on the first input and
  re-timed the same input up to `max_repeats` times, so a candidate 20 ms per
  call passed a 5 ms budget. Each round is now a fresh sandbox process with a
  fresh scratch that times each distinct input once, with no warm-up, starting
  the workload at the next input each round; the best over rounds is judged,
  and a round runs only while some input has no run under budget.
- OMNI-183 (L68): three cleanups, with no change in behaviour. The fixture
  builder, the gauntlet and the contract author take their sha256 from one
  function, `sis.backtest.sha256_hex`, so the digest written into
  `private.json` and the one the gate checks cannot drift apart.
  `scripts/build_fixture.py` states a fixture's last week once
  (`Fixture.last`, None for the trace's last week) and builds its `Question`
  from it, with no placeholder date. `private_backtests` lost its unused
  `root=`, and its docstring says how an absolute index path is read.
- OMNI-143 (L48): the loop prints where its artifacts go (`[sis] artifacts go
  to s3://…/runs/<start time>/ …`) before its first cycle; only the last sync
  named the folder, so a killed loop never did. AWS_RUN.md's hand sync after a
  killed `--loop` now aims at that folder; the dated folder is for a single
  `main.py` run only, so a hand sync no longer leaves a second copy that reads
  as a run that never happened.
- OMNI-85 (L41): the `commit-lint` CI job no longer exempts `fixup!` and
  `squash!` commits from the key rule. A `fixup!`, `squash!` or `amend!`
  commit that reaches CI was never squashed, so it fails whatever its message
  holds; the local hook still lets one be made, for `git rebase --autosquash`.
- OMNI-273: no AWS account ID and no personal email in the repository. The
  scheduled runner's IAM policy is now
  `infra/aws/scheduled_runner_policy.template.json` with `${account_id}`;
  `scripts/runner_policy.py` writes the filled-in policy to
  `infra/aws/scheduled_runner_policy.local.json` (gitignored) from
  `--account-id` or `aws.account_id` in `secrets.local.yml`. For the same ID
  it is byte for byte the file it replaces. `pyproject.toml`'s author is a
  name only. The weekly AWS run reads neither: it asks STS for the account,
  and the pager email stays in the gitignored `terraform.tfvars`.
- OMNI-271: `main.py` (and the console and the Phase B demo) refuse a
  mistyped flag, naming the nearest one, where it used to be skipped and the
  run went on with the default. `--flag=value` works, and a flag followed by
  another flag has no value instead of taking it.
  The Atlassian and GitHub adapters retry a read that meets a 429, a 5xx, a
  dropped connection or a timeout (three tries, the server's `Retry-After`
  capped at 30 s, else 2 s then 4 s); a write is repeated only on 429, so an
  issue or page is never opened twice. Confluence `list_pages` follows the
  v2 cursor, Jira `children` reads every page of `/search/jql`, and the
  loop's branches are read past the first hundred. A page body is escaped
  as storage XHTML and read back as written, so an `&` or `<` in an intake
  proposal no longer breaks the page or turns into markup.
  The DuckDB episodic store opens the file for each call and closes it, and
  waits up to 10 s for another process's lock: `sis.admin` beside a running
  loop no longer fails on the lock, and stores no longer leak connections.
- OMNI-268: six small follow-ups from the 2026-12-09 mid-point review.
  `bootstrap()` waits for the role actors at most 300 s and then names the
  ones not ready (`org.wait_ready`), instead of hanging on a stuck
  `__init__`. The 2021-22 release calendar lists the PADD 5 utilisation
  series (OMNI-227) under the weekly report, with no date changed, so
  `build_fixture.py ca_price_next_week` builds again; the committed fixture
  is unchanged. `scripts/score_capture.py --predictor` asks each week when
  its contract does (`ask_after`, OMNI-239). A real proposer's cycle
  reserves the larger of $0.60 and its model's price at
  `proposer.output_limit` (`org.proposal_estimate_usd`); a dearer model
  used to outspend the reservation. A rejection on a held-out episode no
  longer names the episode (its name is the week's date). The test that
  checks the committed brand marks is marked `docs`, and the layout test
  now flags any unmarked test that reads a committed `.svg` or `.png`.
- OMNI-253..257 (L84-L88), the Phase B retrain seams from the 2026-12-09
  mid-point review: a retrain is always judged against the merged model (a
  tie loses; one that differs only in whitespace is `noop` before any gate,
  in a revision too) and QA checks it again; the incumbent's sandbox worker
  closes on every exit; `proposed` means a proposal came back, so a proposer
  error is no futility strike and leaves the firing for the next box; each
  retrain is recorded under its cycle's own id (`cycle_id` on every cycle
  result); a retrain left open (`review_requested`, `rolled_back`,
  `feature_step`) goes on at the next tick as the same retrain
  (`RetrainBrake.resume`, `Work.continued`); over budget the loop no longer
  asks the trigger.
- OMNI-270: four data and reporting fixes. The fixture builder answers each
  week from its latest vintage, so a value the publisher withdrew after it was
  captured is no longer a held-out answer: the week is skipped and listed in
  the README. The landing page's rejection sentences use the gate names the
  episodic log records (`ast`, `invariant`, `correctness`, and the rest, not
  `syntax`, `invariants`, `differential`), and its scoreboard shows only rows
  scored for the page's contract (rows from before OMNI-230 carry no contract
  and are left out). `feature.earlier_rejections` keeps a candidate judged on
  a baseline once however many history logs repeat it, so copies no longer
  push distinct rejections out of the cap. The futility page's worst weeks
  are one contract's, from its most recently scored predictor, and the page
  names that predictor.
- OMNI-272: the docs contradictions OMNI-210 left are fixed. CONTRIBUTING no
  longer calls the fixed OAuth defect (OMNI-53) open; OPERATOR_FRONTEND no
  longer calls the fixed YAML defect (OMNI-52) open, nor promises deployment
  files it later says not to write; the RUNBOOK's Serve note says a replica
  forwards to a sandbox worker (OMNI-48); OMNITRACK_VISION's capability table,
  E1 note and Phase B row match what is built; README says domain modelling
  has started; DESIGN names the rulesets and push guard, not a CODEOWNERS file
  that does not exist. `tests/test_doc_references.py` now also fails on a
  plain-word repository file that does not exist and on a resolved
  KNOWN_ISSUES key called open, and reports true line numbers past fenced
  blocks.
- OMNI-83 (L38): the docker sandbox image installs its gate tools (mypy,
  pytest, hypothesis and their dependencies) from `gauntlet-requirements.txt`,
  generated from `poetry.lock` by `scripts/gauntlet_requirements.py` and
  installed with `pip --require-hashes --no-deps`, instead of `>=` ranges. The
  image is labelled with the file's sha256 and `ensure_sandbox_ready` refuses
  an image built from other pins: rebuild an older image before the next
  docker run.
- OMNI-269: `python -m sis.viewer` asks its predictor (merged, model-written
  code) in the docker sandbox whenever docker and the image are there, and
  warns when it runs in the subprocess sandbox instead. A docker-marked test
  now runs `workbench.run()` in the real sandbox image (training split
  readable, work directory read-only, no network).
- OMNI-261: three benchmark follow-ups to OMNI-223. The pipe's round trip,
  which sizes the timed batches, is the median of the baseline worker's empty
  exchanges only (over both workers the median was always the candidate's);
  the first timed run gets a fresh worker pair like the others instead of the
  pair that checked correctness and sized the batches; and no worker pair
  starts once the gate's deadline has passed, nor may take longer to start
  than is left of it.
- OMNI-141 (L58), OMNI-274: tests whose verdict rests on a real benchmark are
  marked `timing`. The default `pytest` run leaves them out, since `-n auto`
  gives every xdist worker two benchmark workers and starves the runs until a
  clear win or loss reads `inconclusive`; CI's fast job runs them serially
  after the parallel run (`pytest -m timing -n 0`; 28 tests, about 3 minutes).
- OMNI-266: the scheduled AWS run survives a failed log read (retried, five in
  a row end the run) and, on SIGTERM, presses Ctrl-C in the loop's pane, gives
  it 3 minutes to sync, then takes the box down. The box's bootstrap installs
  the AWS CLI only with a good signature from AWS's CLI key (committed, its
  fingerprint pinned) and `uv` pinned and hash-checked
  (`scripts/uv-requirements.txt`) instead of `curl | sh`.
- OMNI-259: the gauntlet's containment closes three gaps the mid-point review
  found. Harness output (acceptance, invariants, backtest) is now bounded like
  every gate's; a docker sandbox's scratch, the sandbox worker's included, is a
  256 MiB tmpfs instead of a host directory, so a candidate cannot fill the
  host's disk file by file; a timeout kills the whole process group, so forked
  grandchildren no longer survive their gate. A candidate that floods the SLO
  gate's stdout fails as `slo_error` instead of a neutral `harness:` verdict.
  The sandbox self-check now reads its token back on stdout.
- OMNI-265: a predictor that starts crashing now breaches the error budget
  instead of freezing the model-error trigger on its last healthy weeks. The
  error series keeps a week the predictor failed as a row with no prediction
  (`ScoredWeek.predicted` may be None), asks it again after each capture, and
  writes an answer at last as the next revision, noted `retried`. A window
  failed on at least half the weeks asked, over at least `min_scored`, is over
  the budget; the landing page skips failed weeks.
- OMNI-267: a model call that fails after it was sent (a lost connection, a
  timeout, a stream broken midway) is charged its worst case against the spend
  brakes instead of $0.00. `sis.llm` raises `LLMCallFailed` carrying that cost
  and the provider's error as its cause; the proposal, a workbench turn and the
  review each charge it. A request refused with an HTTP error status is still
  charged nothing.
- OMNI-258: the review rules close the bypasses the 2026-12-09 mid-point
  review found: a module re-exported under another name (`enum.bltns`),
  `getattr`/`hasattr` reaching a private or foreign-module member, splatted
  or keyword arguments to them, `getattr` and friends bound to another name,
  a module bound to a new name or passed as a value, `attrgetter`/
  `methodcaller` imported under an alias, and a `ZoneInfo` key that is not a
  plain zone name (or `from_file`/`reset_tzpath`). ENGINE_RULES now states
  the rules are hygiene and the docker sandbox is the boundary.
- OMNI-81 (L36): `scripts/aws_secret.py` refuses to upload secrets whose
  `spec_space`, `proposal_space` or `charter_space` is the real `SD` docs space,
  as it already did for the `OMNI` board and the engine repo. The defaults are
  `SD`, so a run's `secrets.local.yml` now has to name a scratch space.
- OMNI-252 (L83): a model-error firing is acted on once across boxes. Each
  `retrain_started` record names the firings it acted on (new episodic field
  `trigger_firings`), and `main.py` seeds the trigger with those
  (`RetrainBrake.acted`), on the same basis since the last futility reset. A
  weekly box with no new breach no longer starts another paid cycle or pages
  again on last week's evidence.
- OMNI-80 (L35): on a duplicate title, `ConfluenceDocumentStore.create_page`
  only refreshes a page whose latest version the engine's own Atlassian account
  wrote. A page someone else edited last, or whose last editor can't be read,
  raises `RequiresHumanApproval` and emits `page.overwrite_refused`; an
  unchanged body is still left alone.
- OMNI-69 (L20): the operator audit log is always `runtime/operator_audit.jsonl`
  under the project root, whatever the working directory, and each entry has
  an `operator` field: `github:<login>` for a console save by a signed-in
  user, else `local:<account>` (`sis.admin`, `contract_author promote`, a
  console served without sign-in). Older entries read back with it empty.
- OMNI-70 (L22): a cycle that ends `qa_rejected`, `canary_rejected` or
  neutral after its PR opened closes that PR, never merging it, with a
  comment giving the outcome (`VersionControl.close_pr`, refused for a PR
  outside the loop's `feature/` branches). The next start no longer holds
  the loop on its own rejected PR. A failed close is logged as a warning,
  and the hold still catches the PR. The result carries `pr_closed`.
- OMNI-251 (L82): the weekly run marks its start before the EIA capture
  (`python -m sis.artifact_sync mark`, and again for the scored series once
  it is fetched), and `run.json` counts from that mark. The capture's scored
  weeks and log lines are now this run's. A mark is used once and ignored
  after six hours.
- OMNI-250 (L81): `bootstrap()` waits until every role actor is ready, so the
  SelfModel's registry holds the whole org when it returns.

- OMNI-248 (L80): `sis.admin pause|resume|reset-breaker|status` work with no
  loop running: they change or read the saved CEO state, under the run lock,
  as the CEO would. The viewer shows a forecast note as plain text. The
  2018-2026 release calendar dates PADD 5 utilisation with the rest of the
  Weekly Petroleum Status Report, so a fixture rebuild or rotation is no
  longer refused. The docs no longer name the AWS account or a personal email.

- OMNI-247 (L79): CI has a `sandbox-docker` job. It builds `Dockerfile.gauntlet`
  and runs the 39 docker-marked tests with `--require-docker`, so a missing
  image fails the job instead of skipping every docker test as before. The
  `test` check now waits for it. Ruff moves from 0.6 to 0.17 (target py314;
  UP042 stays off because StrEnum would change how enum values print).

- OMNI-246 (M50): the box's instance role may write only under `runs/`,
  `traces/` and `series/` in the artifacts bucket, never `specs/` (the private
  fixtures) or `tofu/` (the box stack's state). It reads as before. Takes
  effect when the base stack is applied from your Mac.

- OMNI-244 (M49): the agent review's rules also flag a private or unsafe
  module member (`dataclasses.sys`, `random._os`, `from random import _os`),
  `attrgetter`/`methodcaller` with a private or computed name, an I/O builtin
  named without a call (`g = open`), a relative import, and a dunder named in
  a string outside a docstring (`"{0.__class__}".format`).

- OMNI-245 (M48): a gate keeps the first 4 MiB of each output stream and
  drains the rest, so a candidate's output cannot fill the host's memory. A
  docker sandbox gets `--memory-swap` equal to `--memory` and a 64 MiB
  file-size limit on its one writable mount.

- OMNI-243 (M47): `sis/serving.py` is FORBIDDEN, like `sis/serve_cloud.py`: it
  holds the replica's env scrub, its sandbox settings and the CanaryRouter.

- OMNI-241 (M46): the futility stop counts each record once by `cycle_id`,
  as the holdout tally does, so a retrain in the log twice no longer brings
  the stop forward.

- OMNI-242: the weekly AWS run starts cycles only on a sustained model error
  (`--loop-trigger model-error`), and ends at the first tick that starts
  nothing (new `loop.stop_when_idle`, off by default) instead of polling
  until its time limit. A week without a breach runs capture and scoring
  only.

- OMNI-210 (L78): a docs drift pass. The docs no longer contradict the code
  or each other on the loop's trigger, the first gated contract, Phase A/B
  status or the benchmark rule; `docs/SERVE_CANARY.md` and
  `docs/AWS_RUN.md` are cut to their current state.
  `tests/test_doc_references.py` fails when a doc names a repo file, a `sis`
  module attribute or a config key that does not exist.

- OMNI-172: the scheduled runner's policy launches only the box's size
  (`ec2:InstanceType` `m7i.xlarge`), and `docs/AWS_RUN.md` and the runner's
  docstring say what its keys can still reach through SSM. The rest of L57
  (a custom SSM document) is OMNI-249. The policy is applied by hand.

- OMNI-237 (H15): a cycle the model-error trigger starts is a retrain. It
  skips the "already built" shortcut, and the SWE proposes from the merged
  twin; a proposal identical to it is "no change" and spends no held-out
  judgement. The futility stop counts only retrains that asked for a
  proposal, not refused or short-cut cycles. A retrain must also beat the
  merged model it would replace on the same held-out weeks, not only
  persistence (chosen 2026-12-02): the backtest gate runs the
  incumbent in a sandbox worker of its own and scores whatever it cannot
  answer as the baseline's answer.

## v0.10.1 — 2026-12-02

First batch of the hardening cycle (epic OMNI-233): the benchmark decides over
short runs on fresh workers (OMNI-223), and four fixes from the 2026-12-02
external review. A held-out failure no longer shows the candidate's own text,
and a resubmission is a typed field (OMNI-236). A refused cycle ends the loop
instead of paging on every tick (OMNI-240). Climatology survives the 53-week
2026 (OMNI-238). The live error series asks when the fixture asks
(OMNI-239).

- OMNI-223 (M40): the benchmark decides over five short runs, each on a fresh
  pair of sandbox workers, instead of one run's paired bootstrap. Each run
  scores its total-time ratio; the median run score must clear the margin, and
  a Student-t interval over the run scores must confirm it. One run's
  worker-lifetime bias had let a candidate about 13% slower pass in roughly one
  run in four to eight. The reducer is a pure function passed in (median now,
  minimum later if wanted); no config option. Same total sample budget.
- OMNI-236 (H14): on a held-out episode the backtest gate no longer shows what
  the candidate wrote. An exception's message and class name, and the type named
  in a "not a plain value" failure, are replaced by a fixed sentence, as the
  comparator's detail already was (M31): the candidate wrote them with the
  held-out input in hand, and the reason reaches the episodic log, Jira and the
  next proposer prompt. A resubmission (OMNI-127) is now a field on the cycle's
  episodic row (`resubmitted`), and the holdout budget reads that field instead
  of looking for "[resubmitted:" in a reason the candidate can write. Rows from
  before the field are still read from their reason.
- OMNI-240 (M43): the loop's poll checks the budget against what the next cycle
  will reserve (`org.planned_estimate_usd`, the workbench's reservation
  included), not a flat $0.60, and a cycle the spend cap refuses ends the run.
  Before, with less than a workbench cycle (about $1.6) left of the weekly
  budget, every tick was refused and paged CRITICAL until `max_cycles`.
- OMNI-238 (M44): climatology finds "the same week last year" 52 weeks back
  (`prediction_error.SEASON`), not by ISO week. ISO 2026 has 53 weeks, so from
  2027-01-04 last year's ISO week would be 53 weeks back, outside the 52-week
  view the predictor and climatology share: all of 2027 would have had no
  climatology and no skill, and the skill trigger would have gone silent (as
  2021 did after 53-week 2020). Skill figures for weeks after a 53-week year
  change; others are the same.
- OMNI-239 (M45): the live error series asks each week when the contract's
  fixture does (`FeatureContract.ask_after`, a day after the retail price for
  `ca_price_wholesale`, once the LA spot price is out). It asked at once, so
  since OMNI-230 it scored the twin without that week's spot price, its error
  looked worse than on the exam, and it could trip the breach trigger. A test
  holds the contract and `scripts/build_fixture.py` to the same delay.

## v0.10.0 — 2026-12-02

Phase B (epic OMNI-194) is complete on the box: the error series scores the
deployed twin (OMNI-230) and outlives each ephemeral AWS box (OMNI-232), the
futility stop is wired into the model-error trigger (OMNI-231), and the
milestone runs as one command (OMNI-199). Also: CI runs the analytics and ui
tests (OMNI-84), the public landing page (OMNI-229), the operator console's
brand (OMNI-217) and the delivery-contract design (OMNI-193, docs only).

- OMNI-232: the scored error series outlives the AWS box. The Friday run fetches
  `series/episodic_scored.jsonl` from the artifacts bucket before the capture
  and writes it back after, only if it grew, with `--if-match` (or
  `--if-none-match` on the first run), after every row reads back as a
  `ScoredWeek`. So the model-error trigger and the futility stop judge the
  whole history, not one box's. A failure pages, leaves the bucket's copy
  alone and the run goes on; the log carries counts only.
- OMNI-84 (L40): CI installs the `analytics` (duckdb) and `ui` (panel) groups,
  so the tests that `importorskip` them run instead of passing as skipped:
  the duckdb episodic store and error series, the operator UI and the twin
  viewer. `tests/test_ci_groups.py` keeps it so.
- OMNI-231 (M42): the futility stop is wired. `--loop --loop-trigger
  model-error` asks `sis.futility.Guard` before each retrain and records each
  one that ran (`loop.RetrainBrake`, `serve(after_cycle=...)`), so a breach no
  retrain can fix starts `brakes.futility_retrains` cycles, pages "likely
  missing input" once and starts no more. `sis.admin futility` now counts
  them. The basis is the contract's training split (span and series).
- OMNI-217: the operator console and the twin viewer wear the "Twin, teal" brand
  (`sis/brand.py`, `frontend.themed`). The header carries the mark and the restart note,
  each section is a white card, and tier badges are in words (`locked here`,
  `needs a reason`, `free`). Warnings are amber and controls are 44 px. Fonts are
  Newsreader, Instrument Sans and IBM Plex Mono. The marks, favicon, avatar and the
  1280x640 social preview are under `docs/brand/`, written by
  `scripts/brand_assets.py`. A restyle only: no behaviour or copy changed.
- OMNI-230: the error series scores the deployed twin, not the persistence
  stub. The predictor is the forecasting contract the run names (`--contract`
  on `capture_sensor.py` and `score_capture.py`; the AWS run passes its own),
  else the twin `ca_price_wholesale`, and its source is the one merged on the
  VCS base branch, the source the "already built" check judges; else the one
  built in the checkout, else the stub. A failed read of the base raises
  instead of scoring the stub. Each scored row names its contract (a new
  `contract` field; older rows read back with none). The model-error trigger
  reads the same predictor through the Workspace, so it follows a new merge.
- OMNI-229: a public landing page (`site/`, GitHub Pages): scoreboard, what the loop tried, what it cost. Its data goes through `sis/site_export.py` (FORBIDDEN), which refuses a licensed series and never copies a gate's reason.
- OMNI-199: Phase B's milestone runs as one command,
  `scripts/phase_b_demo.py`. A seeded supply shock breaches the error budget
  for two windows, pages and starts a cycle through the `--loop` trigger; a
  quiet market starts none. No credentials or LLM; `--cycle` also runs the
  cycle with the stub proposer. `tests/test_phase_b_demo.py` pins the outcome.

## v0.9.0 — 2026-11-27

Phase B (epic OMNI-194) reaches the box: the Friday run captures EIA's weekly
data itself (OMNI-214), prediction error can start a cycle (OMNI-197), and
two Phase B parts arrive unwired: the retrain stop rule (OMNI-228; the
trigger does not call it yet) and the refinery-outage event signal
(OMNI-227). Gate verdicts are typed (OMNI-208). Not in this release: the
OMNI-199 demo and wiring OMNI-228 into the trigger.

- OMNI-214: the weekly EIA capture runs unattended. The scheduled AWS run
  fetches the canonical trace from the artifacts bucket (`traces/eia.jsonl`),
  runs `scripts/capture_sensor.py`, reads the trace back and writes it back
  with a conditional write (`--if-match`), before its preflight. Only line
  counts reach the log; the licensed LA spot series stays in the bucket. A
  failed, empty or raced capture leaves the bucket's trace as it was and
  pages through SNS; the loop's run goes on. The bucket needs seeding once
  (docs/SENSOR_RUNBOOK.md).
- OMNI-197 (Phase B 3): prediction error can start a cycle. With
  `--loop-trigger model-error` (`loop.trigger`, default `repeat`), `--loop`
  reads the live predictor's scored error series each tick and replays the
  two D9 triggers over it: a sustained error-budget breach pages (WARNING)
  and starts a cycle, sustained skill decay starts one without a page, a
  spike starts none. A firing starts one cycle; the cycle's body and
  `Work.evidence` say which trigger fired and the numbers. New STRICT keys
  `model_error.mae_budget` (acceptable error), `breach_weeks` (how long),
  `skill_floor`, `window_weeks` and `min_weeks`; docs/ENGINE_RULES.md has a
  tight "refine often" and a loose "leave it alone" setting.
- OMNI-208: a rejection is typed, not read from its wording. Every failure
  the gauntlet returns carries a `Verdict` (gate, kind, sentence;
  `sis/verdict.py`, FORBIDDEN), and the SWE, QA, the canary, the review and
  the cycle's own errors carry one next to their reason. The sandbox probe,
  the neutral statuses, the breaker's gate, the bug headline, the end of a
  feature and the episodic `reject_gate` read its fields, so a candidate's
  text can no longer decide whose failure it was (the class of bug behind L27
  and L64). Old episodic rows and stored rejections are still read by the
  former parser, and only they. The benchmark's worker crashes are now
  recorded as `benchmark_worker` (they had no gate before), and QA's
  `review()` returns the verdict as a third value.
- OMNI-228 (Phase B): retraining that does not help stops. `sis/futility.py`
  (FORBIDDEN) decides, from the episodic records, whether the last
  `brakes.futility_retrains` (3) retrains a model-error trigger started for a
  contract each failed to cut the window's error by
  `brakes.futility_min_improvement` (5%). If so, the trigger starts no more
  retrains for it (no spend), records `futile_stopped`, and pages once
  (WARNING, "likely missing input", with the weeks of largest error). A new
  input (a new basis) or `python -m sis.admin reset-futility --contract <name>
  --reason "..."` resets it; `sis.admin futility` shows where each contract
  stands. The breaker is untouched. New episodic fields `trigger`,
  `trigger_mae`, `trigger_basis`. OMNI-197 calls `Guard.may_start` and
  `Guard.started` when it wires the triggers.
- OMNI-227 (Phase B): a free event signal for price shocks. The EIA sensor
  now also captures West Coast (PADD 5) refinery utilisation
  (`PET.W_NA_YUP_R50_PER.W`, public domain, same release), and
  `scripts/capture_sensor.py` derives from it a weekly refinery-outage flag (a
  fall of 4 points or more) into its own append-only trace,
  `runtime/sensor_traces/events.jsonl`, through the sanitising door, never
  known before the values it rests on (`sis/events.py`, FORBIDDEN).
  `scripts/build_fixture.py --training --events` shows it in a training split
  as context; no gate reads it and no episode shows it. No recurring cost.
- OMNI-189: a new box remembers what earlier runs rejected. A rejected step's
  episodic record now carries `baseline_sha`, and each step is handed the
  rejections in this box's log and in `runtime/history/`. A step from the same
  base no longer re-judges a candidate an earlier run rejected (the
  2026-11-06 run of `sort` paid to judge one again), and its prompt carries
  the earlier reasons. Records from before this change have no
  `baseline_sha` and are not matched.
- OMNI-198 (Phase B 4): the predictor's error series is kept. After each
  capture, `scripts/capture_sensor.py` scores the live predictor on the weeks
  that became scorable (`--no-score` skips it; `scripts/score_capture.py`
  scores a trace on its own) and appends one row per week to the episodic
  store (`runtime/episodic_scored.jsonl`, or duckdb's `scored_weeks`), with
  the predictor version, capture, errors and running skill. Each week is
  scored once per predictor version; a later vintage of its actual is a
  revision row, never an overwrite. `sis/error_series.py` (STRICT);
  `as_steps` feeds `sis.model_error`. `capture_sensor.py --help` now prints
  help instead of capturing.
- OMNI-225 (D5): held-out rotation. `scripts/build_fixture.py --rotate` stages
  the weeks after the held-out set as the new one and a training split that
  now covers the old one, as one draft for one promotion; its budget starts at
  zero. New config `brakes.holdout_rotation_min_weeks` (13). A plain rebuild
  of a promoted private fixture now keeps its committed weeks.
- OMNI-224 (M41): a candidate judged again on the same held-out fixture no
  longer uses another holdout judgement. The "already built" check after a
  merge re-judges the merged module every cycle; the 2026-11-21 run used 4 of
  its 50 judgements where 1 was due. Each `candidate_sha` now counts once per
  contract and fixture; new code still counts the first time it is judged.
  A contract's `holdout_count_repeats` (else `brakes.holdout_count_repeats`,
  off by default) brings back counting every repeat.
- OMNI-144 (L49): every artifact sync now also uploads `run.json`, which says
  which part of the box's cumulative files is this run's (byte offsets, first
  and last `cycle_id`, contracts, cost, code version, carried spend at the start
  and now). A run's S3 folder read as one run no longer double-counts.
- Docs: `docs/KNOWN_ISSUES.md` listed M37 (OMNI-218) as open after #235 fixed
  it; it is now a Resolved row.

## v0.8.0 — 2026-11-21

Epic OMNI-204, the proposer's honest homework: a training split it may see
(OMNI-205), a limited number of judgements per held-out fixture (OMNI-207),
and a workbench to test its model on the training split before it answers
(OMNI-206). The scheduled AWS run's budget rises to $2.50.

- OMNI-206 (epic OMNI-204): the proposer's workbench. A real proposer
  building a forecasting contract may run Python on its training split in the
  docker sandbox before it answers, one run per turn, and see what it printed:
  it can measure its own error against the baseline on history it may see.
  Nothing held out is mounted. Limits and a spend cap in
  `proposer.workbench_*`; a cycle that uses it reserves the cap plus a review
  (about $1.64 at the defaults), so the scheduled AWS run's budget is now
  $2.50 (was $1.00, Olaf's choice).
- OMNI-205: a forecasting contract may have a training split
  (`specs/<name>/training.json`): public history known before its first
  held-out question, shown to the proposer as compact tables so it can fit a
  model instead of writing blind. No gate reads it; the contract refuses a
  split that reaches into the held-out weeks. Built with
  `scripts/build_fixture.py --training` and promoted like any spec file.
- OMNI-207: the holdout budget (D5). Each cycle's record names the held-out
  fixture it was judged on, and a contract's fixture gives at most
  `holdout_budget` judgements (default `brakes.holdout_budget`, 50). When
  they are spent the next cycle is refused before any spend, pages a WARNING,
  and the loop stops; a new fixture starts at zero. Each cycle prints the
  budget left; `python -m sis.admin holdout` shows every contract's. The
  scheduled AWS run fetches earlier runs' episodic logs first, so the count
  survives a new box.

## v0.7.0 — 2026-11-19

Phase B's model-error triggers (OMNI-196, OMNI-221) and climatology fix
(OMNI-222), the proposer's configurable output limit with one retry when cut
off (OMNI-218, OMNI-219), token logging (OMNI-220), and the fixes since v0.6.0.

- OMNI-222 (L77): climatology is computed from exactly the readings the
  predictor is shown (the same as-of view, back to the same lookback), not
  the whole history. With the default 52 weeks it learns from last year
  alone, and has nothing in reach after a 53-week ISO year (2021, 2027), so
  no skill is claimed for those weeks. The skill no longer counts a lead
  built on seasons the predictor never sees. The autumn-2022 figure in
  `docs/SENSOR_RUNBOOK.md` was measured with five years and needs a re-run.
- OMNI-221 (M39): the model-error triggers count a breaching window toward
  their streak only when it shares no week with the last window counted.
  One outlier week used to fire the "sustained" error budget twice, and a
  tick on unchanged data counted as a new breach. `error_budget` and
  `skill_decay` take `counted_through` and return it on the `Decision`.
- OMNI-219 (M38): a proposal cut off at its output limit is retried once in
  the same cycle, at the new `proposer.retry_output_limit` (32000, FORBIDDEN),
  instead of the next cycle repeating the same call at the same limit. The
  cut-off call is charged and the retry reserved and saved before it is sent;
  the spend cap may refuse it. The retry's verdict decides the cycle, which
  counts once toward the breaker. Cut off again, the breaker opens with
  "proposal cut off twice, at N and then M output tokens; raise
  proposer.retry_output_limit", and a human is paged. A call above 20000
  output tokens is streamed, which the SDK requires.
- OMNI-166 (L55): an atomic write (`sis/atomic.py`) keeps the file's
  permissions, and a new file gets what a plain write would (`0o666` less the
  umask). It used to create its temporary file 0600 and put it in place of the
  original, so the first operator save or `python -m sis.config --write` made
  `config.yml` unreadable to a console or CI step under another uid. Brake
  state and `config.yml` hold no secret, so no caller asks for less.
- OMNI-220 (L76): each cycle now records the proposer call's token counts
  (input, output, cache written and read), its output limit and why it
  stopped, on the episodic record and as `out N/LIMIT tokens` on the
  `[cycle]` line. The weekly run's cut-offs showed only their cost, so how
  close a call came to the limit had to be worked back from the price list.
  Counts only, never prompt or answer text; older episodic rows and DuckDB
  files still load.
- OMNI-218: the proposer's output limit, thinking included, is now the
  `proposer.output_limit` config key and defaults to 16000 instead of a fixed
  8000. In the weekly run of 2026-11-14 two of three `ca_price_wholesale`
  cycles were cut off at 8000 and thrown away unjudged. The per-cycle spend
  reservation rises from $0.50 to $0.60 so it still covers a proposal and its
  review at their limits.
- OMNI-181 (L66): `scripts/aws_secret.py` now says "Anthropic could not be
  reached" and refuses the upload when the connection drops mid-response
  (`RemoteDisconnected`, a reset socket, a cut-off read), instead of ending in
  a traceback. It catches `OSError` and `http.client.HTTPException`.
- OMNI-182 (L67): when the proposer's answer is cut off at the token limit
  and recording that then fails (the Workspace unreachable, say), the error is
  labelled the SWE step's, not the proposer's: the proposer had answered. The
  cost and the breaker count were right before and are unchanged.
- OMNI-203 (L75): the agent review's deterministic rules allow only imports
  from a list of pure-computation modules (`review.SAFE_MODULES`) instead of
  refusing a list of I/O ones, which had missed `codecs`, `gzip`, `zipfile`,
  `runpy`, `inspect` and others. They also flag `__builtins__`, dunder
  attributes such as `__globals__` and `__subclasses__`, `getattr`/`hasattr`
  with a computed or dunder name, and `setattr`/`delattr`. Every shipped stub
  candidate still passes, pinned by a test.
- OMNI-179 (L64): the gauntlet skips its sandbox self-check only for the
  harness's own timeout words (`gauntlet.is_harness_timeout`), the same test
  the episodic store files a timeout by. A candidate whose failure merely
  quotes "timed out" is probed like any other failure, so a broken sandbox is
  no longer missed on that path.
- OMNI-186 (L69): the `test_merge_observation.py` tests that need a real cycle
  ending in a PR now build `roman` (Class 2, no benchmark) instead of speeding
  up `sum_of_divisors`, so an oversubscribed CI box can no longer make them
  `inconclusive`. They are about observing a merge, not timing.
- OMNI-211: `CLAUDE.md`, loaded into every session, is cut from 733 lines plus
  two `@`-included files to 122 lines with no includes; the detail moved to
  `docs/ENGINE_RULES.md`, and `tests/test_claude_md.py` caps it at 200 lines.
  `docs/KNOWN_ISSUES.md` keeps open and won't-fix entries in full and each
  resolved one as a line (2,320 to about 500 lines); `docs/AWS_RUN.md` drops
  its run-by-run history. Both full texts are in git at `0a86c58`.
  `docs/SENSOR_RUNBOOK.md` now says the capture is weekly and by hand
  (OMNI-214) and that only promotion still needs a person (OMNI-215).
- OMNI-196 (Phase B 2): the two model-error triggers as pure decisions,
  `sis/model_error.py`. The error budget fires on a window's MAE above the
  actor's budget, skill decay on its skill against climatology below the
  actor's floor; each needs a sustained breach and a minimum of scored weeks,
  keeps its own streak and names its reason. Nothing calls them yet
  (OMNI-197 wires them into `--loop`).
- OMNI-180 (L65): a backtest fixture or expectation file that is not UTF-8 is
  reported as a malformed fixture naming the backtest and the file, not as
  "the backtest gate raised (UnicodeDecodeError ...)".

## v0.6.0 — 2026-11-10

The first gated omnitrack contract (`ca_price_wholesale`, OMNI-163) and its
private fixtures, Phase B's first story (OMNI-195), signed CI (OMNI-190),
and the fixes since v0.5.0.

- OMNI-163: a real proposer building a contract with backtests is told the bar
  it must clear on the held-out episodes: each answer's tolerance and, with a
  skill check, how far its mean absolute error must fall below the named
  baseline, whose source it is shown. It was told only that episodes were held
  out. No fixture's name, path or value reaches the prompt.
- OMNI-201 (L73): a predictor answer too large for a float (an int JSON can
  carry, such as `10**400`) is "not a number" for its week in the
  prediction-error report, instead of an `OverflowError` that lost the whole
  report; a backtest baseline returning one is a harness fault, not a crash.
- OMNI-195 (Phase B 1): a climatology baseline and the skill against it in the
  prediction-error report. Climatology is the latest price plus the mean
  change from that ISO week to the next over up to five earlier years, from
  the as-of view, on the host. The summary (and `prediction.summary`
  telemetry) adds `climatology_mae`, `skill` and `skill_weeks`;
  `scripts/prediction_error.py` prints both. Autumn 2022: persistence's skill
  is about −0.03.
- OMNI-200 (M36): develop blue/green judges what `develop` serves after a
  merge (the base branch's file), not the PR's head. A head branch deleted on
  merge no longer earns a good merge a revert PR and a CRITICAL page, and a
  merge that differs from its head is judged as merged. Nothing to judge is a
  harness fault, never green's.
- OMNI-185 (L72): a human merge seen by the running loop is printed and logged
  (`human_merged`, at no cost) like a decline, so a run's `loop.log` and
  episodic log say when a PR was merged; a restart or the open-PR check logs
  one too.
- OMNI-190: CI checks the release calendar, in place of a person's sign-off.
  The sources it is drafted from are committed, reduced to dates (every value
  in a CSV is `x`: the spot prices are licensed) and pinned by sha256 in
  `scripts/data/release_calendar_sources/sources.json`. The fast suite
  re-drafts the calendar from them and fails on any difference, naming a date
  earlier than the sources as the leak it would be; a changed copy fails
  rather than re-drafting. `checked_by` is now `CI, sources sha256:…`, a claim
  `scripts/build_fixture.py` checks again before building, and a workflow
  attests the checked calendar with a Sigstore signature on `develop` and
  `main`. Retail dates have a second source, FRED's `GASREGW` vintages, and
  where sources disagree the later date wins; it reproduces the 2026-09-14
  correction by itself. The re-drafted calendar adds one spot day,
  2026-10-28 (released 2026-11-04).
- OMNI-187 (L70): a public fixture refuses to show a licensed series. The
  rule was only `scripts/build_fixture.py`'s choice of inputs; now
  `SourceRules.licensed` names the series (the LA spot price for EIA) and
  `fixture_builder.build` refuses one unless the fixture is private.
- OMNI-188 (L71): the scheduled run's log tail is capped by construction, each
  part bounded by `cut`, `head` and an offset `dd` read of a snapshot, so it
  stays under the 24,000 characters SSM keeps even if one tool returns too
  much; CI once saw 24,393 where 20,357 were expected.
- OMNI-50 (M20, M21): the live canary decides latency on paired samples, the
  offline benchmark's paired bootstrap on total cost, with an inconclusive
  interval neutral; an equal-speed candidate is rejected in about 2% of
  simulated windows, not 56%. It also judges error rate (green may fail no
  more often than blue), and a request green failed is a disagreement, not a
  dropped sample. `develop`'s blue/green uses the same paired rule.
- **OMNI-163: the first gated omnitrack contract.** `ca_price_wholesale`
  predicts next week's California retail price and must beat persistence: a
  `BacktestSkill` on the backtest gate requires a mean absolute error at least
  10% below the baseline's over the held-out episodes, with the baseline run
  in the trusted harness on its own copy of the arguments. `EIASensor` also
  captures the Los Angeles spot price, which is licensed: a fixture that shows
  it is private, its episodes kept in the artifacts bucket and checked by the
  sha256 in a committed `specs/<name>/private.json`. The contract registers
  once that index is promoted.
- OMNI-163: a fixture week whose answer was public before its question could
  be asked (a catch-up release: 2022-06-27 and 2026-09-21 in EIA's record) is
  skipped and listed in the staged README instead of refusing the whole build
  (M32's guard, unchanged otherwise). A build with every week skipped still
  refuses.
- OMNI-163: `ca_price_wholesale`'s private fixture is promoted (354 weekly
  episodes, 2020-01-06 to 2026-10-26), so the contract is registered. Git holds
  `private.json`, the README and the calendar; the episodes are in S3.
- OMNI-175: a proposer API error (a 401, say) is named as the proposer's, not
  as "in the SWE's step, after the proposal".
- OMNI-73 (L27): only the harness's own words (`<gate> gate timed out`) make a
  timeout; a candidate's text that says "timed out" no longer does.
- OMNI-176 (L61): a malformed `private.json` makes only `ca_price_wholesale`
  unavailable, with a reason naming the file and the episode; before, it stopped
  `import sis.contract`, and with it the loop and every role actor.
- OMNI-177 (L62): a scheduled AWS run of a contract with a committed
  `private.json` fetches its private fixtures from the artifacts bucket and
  checks each against its sha256 before anything is spent; before, every
  cycle would have failed the backtest gate as a `harness:` fault.
- OMNI-178 (L63): `scripts/build_fixture.py --fixture ca_price_wholesale`, with
  no `--last`, stops at the last week the release calendar covers and says so,
  instead of refusing a trace captured after the calendar ends.
- `scripts/aws_secret.py` checks the Anthropic key against the API before it
  uploads the run secret, and a scheduled run's log shows the key's last four
  characters.
- OMNI-59 (M23): the test suite ignores `SIS_*` variables, the Anthropic key
  and AWS credentials exported in the shell, so a shell set up for a real run
  no longer points `pytest` at real adapters or real spend; a test opts in with
  the `real_env` fixture.
- OMNI-58 (M22): the Serve canary's blue serves the target as merged on the
  base branch, not the local file, so a `ServeCloud` rebuilt after a restart
  no longer falls back to code older than what was merged.
- OMNI-184: this changelog; the 2026-10-31 code and documentation review
  recorded as L61–L68 (OMNI-176–183); the empty `identifier.db` removed and
  `*.tfplan` ignored.
- **OMNI-131: the agent reviews its own feature before its PR opens.**
  `sis/review.py` (POLICY-FORBIDDEN) reviews the whole diff against the base.
  Deterministic rules always run: the target must be a SOFT path, and the
  diff may add no I/O or egress import or call. With a real proposer, a
  reviewer model runs too, behind its own LLM interface, with a
  schema-checked reply that fails closed. No PR opens without an approving
  review, which is recorded on the PR and in the provenance graph. A review
  that asks for changes sends the head back: the next cycle revises it
  against the base (neutral `review_requested`). After
  `loop.review_max_rounds` (default 3) the feature is given up as a counted
  `review:` failure, with no PR. The review's cost is charged with the step.
- OMNI-53 (M13): the operator console's GitHub OAuth is installed. The
  provider, credentials, a cookie secret and signed sessions are passed to
  `pn.serve` as arguments; setting `pn.config` had left the server on
  `NullAuth`, where an unsigned websocket session skipped the login. The
  session also re-checks its user against the allowlist when the page is
  built and before every save.

## v0.5.0 — 2026-10-30

omnitrack Phase A's milestone (epic OMNI-30, closed), and the fixes since
v0.4.0.

- **OMNI-35: the first recorded fixture**, `specs/ca_price_next_week`:
  California, autumn 2022, built from a real capture with the release calendar
  checked by a human, two captures agreeing (PR #182).
- **OMNI-36: the autumn-2022 errors against persistence**, from that capture:
  18 weeks, bias +$0.050, MAE $0.179, RMSE $0.232 a gallon. Reported, never
  acted on (that is Phase B).
- **OMNI-40: the twin viewer**, slices 1 and 2 (`python -m sis.viewer`):
  replay in time and the scenario views. The geo heat map is the deferred
  third slice.
- **OMNI-48 (H3): the Serve canary serves its candidate from a sandbox
  worker**, not as a Ray worker with control-plane access. `--canary serve`
  is still refused with a non-stub proposer (OMNI-49) until a human lifts it.
- Fixes: OMNI-66 (L17, a `nan` spend cap), OMNI-67 (L18, a guardrail path in
  another case), OMNI-170 (M34, a predictor shown the value it was asked for),
  OMNI-171 (M35, a scheduled run losing its loop's lines in a long log),
  OMNI-173 (L60, a docker test that failed as root), OMNI-71 (L25, an unpriced
  model billed at another's rate), OMNI-65 (L16, a sandbox self-check a
  candidate could break through the scratch), OMNI-145 (L50, an inconclusive
  cycle counted toward "converged"), OMNI-127 (L46, an identical resubmission
  judged and billed twice), OMNI-82 (L37, a preflight that passed a rejected
  Anthropic key).

## v0.4.0 — 2026-10-26

omnitrack Phase A's sensor work: the first code that reads the outside world.

- OMNI-31: the `Sensor` port and `SimSensor`; a reading carries a unit and
  two times, `event_time` and `known_at`.
- OMNI-32: sensor input is untrusted and comes in through one door,
  `sensor_input.sanitise`.
- OMNI-33: `EIASensor` and its append-only capture trace (D12), with
  reconstructed `known_at` for backfilled history.
- OMNI-35: the fixture tooling: a replay ordered by `known_at`
  (`sis/replay.py`), the fixture builder, and the release-calendar check.
- OMNI-34: seeded scenarios (`specs/scenarios.py` pinned, `runtime/scenarios.py`
  the working copy); simulated data may refute a candidate, never promote one.
- OMNI-36: the prediction-error report and the persistence baseline
  `ca_price_persistence`.
- OMNI-168, OMNI-169: scheduled AWS runs, on a stopped box or on an ephemeral
  one the task builds and always destroys.
- Fixes from the review after v0.3.7: OMNI-155 (H10, a worker that stops
  reading its input), OMNI-156 (H11, unbounded candidate stderr), OMNI-157
  (H12, spend lost when a brake-state save failed), OMNI-158 (H13, an older
  brake snapshot replacing a newer one), OMNI-159 (M29, a trace read during a
  capture), OMNI-160 (L54, two captures at one instant), OMNI-161 (M30, a
  retail `known_at` a day early), OMNI-162 (M31, a held-out answer reaching
  the next prompt).
- Also: OMNI-54 (M14), OMNI-68 (L19, what is promoted is what was reviewed),
  OMNI-42 (L39), OMNI-52 (M12, a `soft_` config edit rewriting `forbidden_`
  keys), OMNI-164 (M32, a fixture showing an earlier vintage of the week it
  predicts), OMNI-165 (M33, a staged name placing an exam outside
  `specs/<name>/`), OMNI-167 (L56, an adapter declaring the simulated source).

## v0.3.7 — 2026-10-08

Hardening after the seventh AWS run, most of it gate integrity.

- OMNI-151 (M28): one loop per box (`runtime/loop.lock`); a second start exits 3.
- OMNI-152 (H7): no benchmark input is timed twice, nor after a worker met it.
- OMNI-153 (H8): a timed batch runs no Python per call in the worker.
- OMNI-154 (H9): each benchmark worker gets one CPU, and a different one.
- OMNI-55 (M16, L30): an exception inside a cycle is an outcome, and its spend
  is charged.

## v0.3.6 — 2026-09-30

Fixes from the sixth AWS run, the first Class-2 run (`roman`, built at the
first attempt).

- OMNI-149 (L52): a built feature's convergence check comes before planning,
  so it files nothing.
- OMNI-148 (L51): a feature's intake says "Build", not "Speed up".
- OMNI-150 (L53): the log names only a model that was called.
- OMNI-79 (L34): a GitHub read fails loudly unless the file is truly absent.

## v0.3.5 — 2026-09-29

The two blockers before omnitrack Phase A.

- OMNI-146 (M8): the interface, acceptance, invariant and backtest gates judge
  the candidate from outside its process.
- OMNI-147: the loop builds a Class-2 feature from its spec (`--contract roman`).
- Also OMNI-56 (M17), OMNI-64 (L15), OMNI-78 (L33).

## v0.3.4 — 2026-09-29

- OMNI-45, gate integrity: the Class-1 benchmark times its candidate from
  outside the candidate's process (H2), the exam files are protected (M9), a
  zero exit is no longer a verdict (M8, in part), and a candidate's own
  exception counts against it (M11).

## v0.3.3 — 2026-09-29

What the fifth AWS run called for.

- OMNI-140: the loop syncs the run's dataset to S3 itself, every cycle and
  when it stops. A box replaced ahead of a hand sync had taken run #3's log and
  the first cycle of run #5.
- OMNI-139: the runbook runs the loop inside tmux and tees the console, so a
  dropped SSM session no longer kills it; SIGHUP is a graceful stop.

## v0.3.2 — 2026-09-29

Fixes from the fourth AWS run.

- OMNI-138 (M27): a converged target stops the loop politely instead of
  tripping the breaker; the run's finished `sum_of_divisors` had filed three
  bugs.
- OMNI-135: a feature is planned once (one spec, epic and story; the run filed
  22 TES issues for six cycles), and a restart or a new box carries on a
  half-built feature from its branch.
- OMNI-137: a new release tag builds a new box.

## v0.3.1 — 2026-09-29

- OMNI-136 (M26), from the third AWS run: the loop asks GitHub which of its
  PRs are still open before every cycle, so a rebuilt box no longer opens a
  second, conflicting PR (testrun #14 beside #13).
- OMNI-29: the restructured runbook, with a working rehearsal.

## v0.3.0 — 2026-09-27

Staged delivery, phases 0 and 1 (epic OMNI-128, `docs/STAGED_DELIVERY.md`).

- OMNI-129: the sandbox worker serves a candidate hot from the sandbox, over a
  pipe, in both sandbox modes.
- OMNI-130: passing steps are committed to an agent-owned feature branch, and
  one PR opens per finished feature.
- OMNI-126, OMNI-57 (M25, M18), from the second AWS run's duplicate PR: the
  hold for a PR survives a restart, and a PR closed without merging releases
  it as `human_declined`.

## v0.2.1 — 2026-09-27

Fixes from the first AWS run (OMNI-29, 2026-09-27). The box ran v0.2.0 end to
end: a real Claude proposer in the docker sandbox, real Confluence, Jira and
GitHub artifacts (`TES-43`…`TES-53`), three cycles all rejected by the
benchmark gate with tight intervals (ratios 1.34 / 0.93 / 1.04), the breaker
tripping on the third, $0.107 of a $1.00 budget. Artifacts in
`s3://sis-first-run-artifacts-<account-id>/runs/20260927-0007/`.

- OMNI-121 (H5): the run optimised the default contract, not `sort`.
- OMNI-122 (H6): the pager preflight passed with 0 confirmed SNS
  subscriptions, so the page reached nobody.
- OMNI-123 (M24): the console now says why a cycle rolled back and why the
  loop stopped.
- OMNI-124 (L44): the box knows its artifacts bucket.
- OMNI-125 (L45): commit-lint handles a large commit message.

## v0.2.0 — 2026-09-26

The first release since v0.1.4 (OMNI-63), carrying everything below through
the prerequisites of the first AWS run.

**Validated on real systems.**
- Level 2 (2026-07-25): real cycles ran end to end against a live tenant
  (scratch Jira project `TES`, throwaway repo `ozumpe/testrun`), re-runs
  included. Live-tenant fixes: a duplicate Confluence title updates the page
  in place; a cross-space parent is dropped (provenance lives in the
  SelfModel); a cycle starts from the target as merged on the base branch
  (`VersionControl.live_target_source`), so a merged optimisation is built on,
  not re-proposed.
- First real-life test (2026-07-28): cycle `cb4f6fe13ed7`, a real Claude
  proposer, real adapters and the docker sandbox. `claude-opus-4-8` proposed
  the O(√n) `isqrt` form; the gauntlet passed inside docker (192.4 µs →
  1.6 µs) and the cycle filed Confluence spec `6356994`, Jira `TES-20` and
  `testrun` PR #4, stopping at `verified_awaiting_human_merge`. Cost
  $0.014375, reconciled against the Anthropic console.

**After the 2026-07-25 full review.** H1: the benchmark runs against the
cycle's baseline source, and a candidate identical to it is the neutral
`no_change`. M1: a real proposer requires the docker sandbox. M4: the SWE
forks from the configured base branch. M5: the spend brakes are configurable.
L3: the pricing table is checked against published rates.

**A target-agnostic engine** (OMNI-1, L5, 2026-08-06; OMNI-4–7). Each target
is a contract (`sis/contract.py`) and an exam under `specs/<name>/`, which is
POLICY-FORBIDDEN; the proposer prompt is derived from the contract. Two
targets ship: `sum_of_divisors` and `sort_numbers`.

**The Ray Serve canary** (OMNI-2, 2026-08-09; OMNI-8, 9, 11–15).
- OMNI-11: blue and green served over HTTP with different source.
- OMNI-12: a load generator drawing inputs from the contract's oracle. The
  candidate measured ~5x faster alone but ~30% faster at p95 under 8-way load;
  that gap is why the canary exists.
- OMNI-13: `ServeCloud`, with a real weighted split (`CanaryRouter`, since Ray
  Serve has none), shadow dispatch and per-version windows. Green is a
  separate Serve application, because one app restarted blue on every canary
  deploy, and green's environment is scrubbed of credentials.
- OMNI-14: `DevOps.canary(canary_backend="serve")`; a live rejection changes
  the cycle's outcome.
- OMNI-15: the loop closes on a human merge (`DevOps.observe_merge`).

**Class 2, feature construction** (OMNI-3, done 2026-08-11, epic closed
2026-08-27; `docs/CLASS2_CONTRACT.md`).
- OMNI-19: the backtest gate, with held-out splits and named comparators.
- OMNI-23: the `Clock` port, so a fixture's `event_time` is a real instant.
- OMNI-17: `FeatureContract`, the contract-selected gate profile, and the
  determinism axis; the first Class-2 target is `roman`.
- OMNI-18: the invariant gate (Hypothesis, seeded).
- OMNI-21, OMNI-26: the contract-author write path into `specs/`, human
  promotion only. Its review found a discrimination check that read pytest's
  exit code, spec prose that could break out of a docstring, and a check that
  bypassed the sandbox precondition; all fixed before merge.
- OMNI-24: the SLO gate (2026-09-25). OMNI-20 (`ToolchainAdapter`) is parked.

**omnitrack decided.** D0 (OMNI-25): regional air traffic (2026-08-14),
revised on 2026-09-24 to the California gasoline market first and Iowa's
spirits supply chain second. The whole register, D0–D12, was settled on
2026-08-28 (`docs/OMNITRACK_VISION.md`).

**Operations.**
- OMNI-27 (PR #92, 2026-08-16): one configuration schema, `config.yml`, with
  CLI > env > file > default. `SIS_SANDBOX=dcoker` and
  `SIS_ALLOW_STRICT_CHANGES=yes` used to fail silently; both now raise.
- OMNI-28 (PRs #93, #97, #98, 2026-08-28): the operator console, its tier gate
  in `sis/operator.py`, the `strict_` justification and the audit log
  (`docs/OPERATOR_FRONTEND.md`).
- OMNI-29, prepared: designed 2026-08-16 (PR #94), pre-flighted 2026-08-30
  (PR #99; `user_data` raced `unattended-upgrades`, SSM landed as `ssm-user`),
  rehearsed 2026-09-23 on a local Ubuntu box (the docker sandbox could not read
  its temp dir on Linux; the bootstrap lacked the `ui` group).
- OMNI-37 (PR #106, 2026-09-25): a broken sandbox is never blamed on the
  candidate.
- OMNI-41 (2026-09-26): the benchmark decides on paired fresh inputs and total
  cost, with an inconclusive verdict. It closed a hole where a naive
  implementation under `functools.cache` measured 25 ns and passed every gate.
- From the 2026-09-26 multi-dimension review: OMNI-46 (H4), OMNI-47 (M10),
  OMNI-49 (M19), OMNI-51 (M15).
- Prerequisites of the first AWS run (2026-09-26): OMNI-60 (the CI fast path),
  OMNI-61 (L21, L23: brake state fails closed, `sis.admin`), OMNI-62 (L24: the
  SNS pager), OMNI-63 (the box runs a release tag).
- #110: the Serve test that failed one run in twenty asserted blue answered
  while green held its 5% default weight.

## v0.1.4 — 2026-07-05

- The legacy `--loop` micro-loop retired.
- A docker sandbox timeout no longer leaks its container; resource caps added.
- The real-adapter seam survives a failing adapter; the `anthropic` pin
  unfrozen.

## v0.1.3 — 2026-07-04

- Failures become artifacts: every rejected cycle and every breaker trip files
  a bug (`DevOps.file_bug`), and the CEO writes the charter once at bootstrap.
- One episodic store for every log.

## v0.1.2 — 2026-07-04

- Jira `children()` uses the enhanced search (`POST /search/jql`).

## v0.1.1 — 2026-07-03

- Candidate code never runs in the main process: the baseline measurement is
  sandboxed too.

## v0.1.0 — 2026-06-20

The bootstrap skeleton: the actor org (CEO, CTO, PM, SWE, QA, DevOps,
Designer, plus `Workspace` and `SelfModel`), one intake → deploy cycle that
stops at the human PR merge, the validation gauntlet in a subprocess or docker
sandbox, a stub and a Claude proposer, ports and adapters, the CEO's spend
brakes, the change-authorization policy, the episodic store (`jsonl`,
`duckdb`, `none`), and the branch-workflow guard.
