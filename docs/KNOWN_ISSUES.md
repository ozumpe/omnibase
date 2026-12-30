# Known issues & limitations

The canonical defect list. IDs (H/M/L) are stable: reference them in commits
and PRs. **Every entry starts with its Jira ticket**, open, won't-fix and
resolved alike; file the ticket first. `tests/test_known_issues.py` fails on an
entry without one, and on a ticket reference with no link target below.

When an issue is fixed, replace its entry with a one-line row under
"Resolved", add a CHANGELOG line, and leave the detail in the Jira ticket and
the PR. Entries resolved before 2026-11-10 were cut to one line then; their
full text is in git history (`git show 0a86c58:docs/KNOWN_ISSUES.md`).

## High

None open.

## Medium

None open.

## Low

- [OMNI-174] **L59** — `tests/test_feature_cycles.py::
  test_a_feature_is_planned_once_and_carried_on_after_a_restart` failed once
  in a full `pytest -n auto` run *(seen 2026-10-26; the output was not
  kept)*. It did not fail again in three full parallel runs or six runs of its
  module with `-n 2`. Ordering and shared state are ruled out by reading the
  code: `feature.resumable_feature` picks deterministically, the in-memory VCS
  lists branches in insertion order, each xdist worker starts its own Ray
  cluster, and the suite runs with `episodic.store=none`. The suspect, not
  proven, is a sandboxed gate timing out under heavy load in the first cycle.
  Its cycles run real benchmarks, so since OMNI-141 it is marked `timing`
  and runs serially, which should remove that cause if it is the one.
  Next time it fails, keep the assertion's `reason` before changing anything.

## Won't fix

- [OMNI-88] **M7 — The benchmark's false-accept rate at the margin is a few times the
  nominal** *(found 2026-09-26 by the statistics-lens review of the OMNI-41
  gate, like H2; verified by simulation)* —
  `benchmark_decision` bootstraps a ratio of raw wall-clock sums. Scheduler
  stalls are not symmetric noise: a stall landing in a few pairs moves the sum,
  and a percentile bootstrap over ~109 heavy-tailed pairs undercovers, so a
  candidate sitting exactly at the margin is accepted ~3–4x more often than the
  nominal 2.5%. The human PR merge still follows every accept. Fix direction:
  read process CPU time alongside `perf_counter` per timing and re-draw a pair
  whose wall-minus-CPU gap marks a stall (keep the verdict on wall time, since
  `thread_time` alone is gameable by offloading work), or use a trimmed /
  Winsorized ratio. Natural to do together with H2, which rebuilds the
  measurement anyway.
  **Disposition (2026-09-26):** not fixed for now. The harm is bounded — a
  near-margin candidate is still correct and genuinely faster, and it still
  goes through the canary and human review — and the obvious fix (trimming
  the ratio) would reopen the size-conditional gaming hole OMNI-41 closed.
  Re-measure once [OMNI-45] rebuilds the measurement, before deciding to fix.
  **Seen in CI (2026-10-08, PR #159):** on a loaded runner (`-n auto`) the gate
  accepted a candidate that is not at the margin. The naive sum written as a
  generator, which measures 1.06 to 1.09 times the baseline on a quiet
  machine, came out at 0.84 with its whole interval under 0.90. The same
  candidate under 18 busy processes on a Mac ranged from 0.92 to 1.21 over 60
  runs, with intervals about 0.22 wide, before and after OMNI-152 alike. So the
  harm is no longer limited to a near-margin candidate when the machine is
  heavily loaded. The AWS box runs one loop and little else (M28), and a human
  merge still follows every accept. The two tests whose candidates sat that
  close to the baseline for another reason (a forged verdict, a cache) now use
  a candidate half the baseline's speed; `test_correct_but_not_faster_is_rejected`
  keeps the near-baseline one, and is the test that fails when this happens.

- [OMNI-89] **L6 — Preflight doesn't verify the PAT's Pull-requests scope.** Not fixable
  in our code. `check_connections.py::check_github` confirms repo access
  (`GET /repos/{owner}/{repo}`), but a real cycle needs two distinct
  fine-grained-PAT permissions — **Contents: read/write** (`_put_file`) and
  **Pull requests: read/write** (`POST /pulls`) — and GitHub gives no reliable,
  read-only way to check them: the classic `X-OAuth-Scopes` header isn't
  populated for fine-grained tokens, and the `permissions` block on
  `GET /repos` reports only coarse `admin/push/pull` booleans that don't map to
  the Contents-vs-PR split. The only definitive test is to attempt a write,
  which a side-effect-free preflight must not do (no branches/commits/PRs). A
  probe-write hack (e.g. a deliberately-invalid `POST /pulls` and discriminating
  403-vs-422) is more fragile than the failure it guards against. **Disposition:**
  leave it — an under-scoped PAT fails loudly at `open_pr` with a 403 that
  points straight at the token, once, on first setup. Mitigation stays in the
  runbook: grant the PAT **Contents: read/write + Pull requests: read/write** up
  front.

## Resolved (Low)

- [OMNI-399] **L120** — multi-actor `loop.serve` charged the full global CEO spend delta across `org.run_cycle` to whichever actor ran first, attributing unrelated `CEO.sync_from_disk` or orphaned-reservation spend to that actor's share; `org.run_cycle` now records `cycle_spend_usd` measured from post-reserve `spent_usd` and `loop.serve` bills only that delta to `ActorTurns`
- [OMNI-398] **L119** — a per-actor budget-share refusal in `org.run_cycle(..., allowance_usd=...)` fell through to paging CRITICAL `"spend cap reached: cycle refused"` even when the global cap still had room; share refusals now return `budget_denied` with `share_denied=True` without paging CRITICAL, and `cycle_summary` / `budget_stop_note` distinguish them
- [OMNI-393] **L118** — the `ca_price_wholesale_dist` README and a comment in `sis/contract.py` still described the baseline as the training split's 56 weekly changes after OMNI-375; both now say up to 52 trailing changes from the state
- [OMNI-392] **L117** — `sis/memorised.py` counted a table of short codes only when every word had the same length; 16 or more words whose lengths differ by at most 2 now count too
- [OMNI-391] **L116** — `scripts/aws_scheduled_run.py` discarded a failed fetch of the discovered and text traces, so a week could be scored, for good, without its adopted column; the failure is now logged and paged, and nothing is scored that run
- [OMNI-390] **L115** — `org._conclude` dropped the `pr_id` an error result carried (OMNI-387), so the log and the page never named a PR opened just before the error; both now do
- [OMNI-388] **L114** — `QA.review` discarded its re-run `gauntlet.validate` `seed` and `worst_miss`, leaving SWE's passing `gauntlet_seed` on `qa_rejected` and QA `inconclusive` episodic events; `QA.review` now carries `gauntlet_seed` and `worst_miss` on its verdict dict and `org.run_cycle` records them on QA rejections/inconclusives
- [OMNI-387] **L113** — a transient Jira `transition` error right after `open_pr` in `SWE._finish_feature` dropped `pr_id` and restored the finished feature in `SelfModel`; `pr_id` and `SelfModel` updates are now recorded immediately after `open_pr` before `transition`
- [OMNI-386] **L112** — `site/supply.js` `drawBalance` rendered `–` for Year-over-Year deltas whenever `stock_change` or `adjustment` flipped sign vs. 12 months earlier; `sides()` now tags items with stable keys and `drawBalance` compares against the signed opposite-side entry on sign flips
- [OMNI-385] **L111** — `sis/review.py` `rule_findings` falsely flagged local variables shadowing safe module names (`copy`, `time`) while missing `ZoneInfo.no_cache`, aliased `ZoneInfo`, and variable-split `.format` dunders; it now tracks local scope shadowing, validates `ZoneInfo.no_cache` and bare `ZoneInfo` aliases, and flags non-constant `.format()`/`.format_map()` strings
- [OMNI-384] **L110** — `sis/staged_exam.py` `judge` skipped `memorised.refusal` upfront, writing a spurious `rolled_back` (`reject_gate="harness"`) episodic row under `proposer.memorised_weeks=refuse`; it now checks `memorised.refusal` before `gauntlet.validate` and raises `FixtureRefused`
- [OMNI-383] **L109** — `sis/memorised.py` counted ordinary prose Unicode punctuation (`—`, `±`, `≤`) in docstrings as embedded numbers, scored `0` on space-separated 4-char ASCII tables, and duplicated `standing()` text on `_after` `ValueError`; prose punctuation is now allowlisted, runs of 16+ fixed-width tokens are counted, and `refusal()` no longer repeats the error
- [OMNI-370] **L107** — one failed model call in `sis/text_signals.py` threw away every flag read so far and marked no document read, so the next run paid for them all again; each source is now written and marked read before the next, also when a call fails or the run is stopped, and a failure ends its own source only
- [OMNI-369] **L106** — the scout never scored direction, because no caller gave it the target's own moves, so a series that moved the wrong way ranked as high as one that explains the price, and each wrong try costs a held-out judgement; `sis.scout` now reads the target's move over the week forecast from its captured trace, and reports why when it cannot
- [OMNI-371] **L108** — the text-signal step refused `ca_price_wholesale_dist`, the contract the weekly run names, and the scout ranked no text flags for it, because the schema was looked up by contract name alone; both now find the schema of the contract whose fixture it is judged on
- [OMNI-368] **L105** — `build_fixture.py --rotate`, `--training` and a plain build left an adopted sensor column out of the new draft without saying so, so the merged model would have been judged without an input it reads; a draft that loses a series the promoted fixture shows is now refused by name unless `--drop-series` names it
- [OMNI-366] **L104** — `test_a_dead_proposer_costs_its_own_reservation_only` failed when Ray reported the death later than the other candidate's 2 seconds, and a death noticed that late was recorded at its whole reservation with no reason; the tests now wait for the event, and the row names the failure
- [OMNI-365] **L103** — a proposal that met `proposer.workbench_spend_usd` was retried once at a larger output limit, which made it dearer, and the breaker then said to raise the output limits; it is no longer retried, and each message names the limit that was met
- [OMNI-249] **L57** — the scheduled run's AWS keys had a root shell on the box, and could launch one with any user data and the box's role, so they could read every run credential; they now start two fixed SSM documents and nothing else, tried on AWS on 2026-12-25
- [OMNI-202] **L74** — `sis/canary.py` and `sis/metrics.py` were STRICT, though the FORBIDDEN `develop` judge takes its verdict from them, so a human approving an engine change could loosen it unawares; both are FORBIDDEN, with `sis/paths.py` (where the exam's files are) and `sis/loadgen.py` (which drives Serve canary inputs), and a test walks what every FORBIDDEN module imports
- [OMNI-347] **L102** — the `[cycle]` line and the episodic log set a workbench proposal's output tokens, summed over every turn, against the limit of one call (`out 25155/16000 tokens`), a false overrun; both now give the number of turns and the last turn's tokens with its own limit
- [OMNI-338] **L101** — the loop's validations drew their seed from the process's `random`, and `backtest.sample_seeds` promised fresh seeds without a test pinning it; `gauntlet.validation_seed` now draws each from `secrets`, every `Result` carries it, and the episodic log records it as `gauntlet_seed`
- [OMNI-337] **L100** — `reset_serve_apps` in `tests/conftest.py` ignored failures to list or delete Serve applications, so a stale application could leak into the next module on the shared cluster; setup now fails with the application's name and the cause, and checks the cluster is empty before reuse
- [OMNI-336] **L99** — `sis/scoring.py`'s `crps` subtracted adjacent samples before multiplying by the interval weight, overflowing to infinity on finite spans with a representable score (e.g. `[-1e308, 1e308]` at `1e308`); weighted spans now fall back to `weight * high - weight * low` only on overflow, preserving precision for nearby large values
- [OMNI-309] **L97** — the viewer's `--trace` mode asked only autumn 2022 with the persistence predictor and drew every reading since 1990, a malformed fixture episode escaped as a raw `KeyError`; it now replays the trace's latest weeks (or `--from`/`--to`) with `--contract`'s predictor, and STAGED_DELIVERY/ENGINE_RULES caught up with the reviewer model, `self_reviewed`, config sections, PADD 5 utilisation and the FORBIDDEN list
- [OMNI-306] **L94** — the Anthropic adapter sent `tools: []` and a `tool_choice` on a turn without tools, and its and Gemini's token counts sent `tools: []`; no tool fields go out now when there are no tools, as the contract says
- [OMNI-310] **L98** — two develop blue/green tests judge live latency and failed under `-n auto` when the loaded box made green look 5x slower; they are now marked `timing` and run serially
- [OMNI-307] **L95** — `GitHubVersionControl._put_file` took a 403 or 5xx on its read for "file absent" and sent a write without the sha, which failed as a misleading 422; the read now retries a 5xx and raises on any failure but a 404, as `_get_file` does
- [OMNI-304] **L92** — the review rules missed `locals()`, dunders built from constant pieces, `string.Formatter` and modules reached through two allowlisted modules, and `parse_reply` read braces in prose as part of the answer; all are now findings, and each JSON object is tried in turn
- [OMNI-305] **L93** — a promotion that replaced a contract's episodes (a rotation) left the superseded episode files under `specs/<name>/`, and staging over a symlink named for the contract failed; superseded episodes are now removed and the symlink is replaced
- [OMNI-308] **L96** — a gate's harness that ended on a worker timeout or crash (`os._exit`, which runs no atexit hook) left every worker it had opened, the backtest's incumbent too, and their `/tmp/sis-worker-*` directories behind; `_end` now closes them first
- [OMNI-286] **L90** — a model-error trigger that did not fire left no reading in the run log; each tick that reads a new window now prints each trigger's reason and how far its streak got (MAE and skill only)
- [OMNI-87] **L43** — CLAUDE.md called "cost/brakes" FORBIDDEN, but the breaker's decision logic lived in the STRICT `sis/roles.py`; it now lives in `sis/brakes.py`, which is FORBIDDEN, and CLAUDE.md says which part is which
- [OMNI-276] **L89** — a reply with no usage block, or counts that cannot price it, was charged what its counts said ($0 or less); it is now charged its worst case, with a warning and no usage
- [OMNI-74] **L28** — a live canary unpickled the candidate's return values in the router and DevOps; since OMNI-48 a replica gets them from its sandbox worker as JSON (errors as a builtin exception with a message), and a test now pins that only plain data leaves a replica
- [OMNI-76] **L31** — promotion served the source snapshotted when the canary started, even if the PR was amended and merged as amended; blue now serves what was merged, and a promotion whose merged source the canary never judged says so
- [OMNI-77] **L32** — canary routing fell back to the legacy path in silence on a release without a `pr_id` or after a DevOps restart; when a Serve canary may hold it, the fallback is now reported in the result, the self-model, telemetry and a warning line
- [OMNI-75] **L29** — a live canary awaited green in full before answering the caller, so a slow or hung candidate stalled every live client; the router now bounds each green call with its own timeout and counts a late answer as a green error
- [OMNI-72] **L26** — a live-canary rejection filed two bugs for one event, one from DevOps and one from the cycle; the cycle now reuses the bug DevOps filed
- [OMNI-86] **L42** — The SLO gate's warm-up call and repeated runs of the same input let a memoising candidate answer its timed calls from a cache; each round is now a fresh process and scratch that times each distinct input once
- [OMNI-183] **L68** — three small cleanups from OMNI-163: one sha256 helper (`backtest.sha256_hex`) for the private index and its check, `build_fixture.py` states a fixture's last week once, and `private_backtests` lost its unused `root=`
- [OMNI-143] **L48** — the runbook's hand sync after a `--loop` copied the run again under a folder named for the time of the copy; the loop now names its folder before its first cycle, and the runbook aims at it
- [OMNI-85] **L41** — `commit-lint` exempted `fixup!`/`squash!` commits from the key rule on the assumption they are squashed before merge; it now fails any `fixup!`/`squash!`/`amend!` commit that reaches CI
- [OMNI-83] **L38** — `Dockerfile.gauntlet` installed `mypy`/`pytest`/`hypothesis` unpinned; it now installs `mypy`/`pytest` from `gauntlet-requirements.txt`, hash-locked from `poetry.lock` (`hypothesis` dropped: no gate uses it in the container), and the gauntlet refuses an image built from other pins
- [OMNI-141] **L58** — `test_fast_on_typical_inputs_but_slower_in_total_is_rejected` (and OMNI-274's full cycle) came out `inconclusive` under `-n auto`, which oversubscribes the benchmark's CPUs; such tests are now marked `timing` and run serially
- [OMNI-81] **L36** — `scripts/aws_secret.py` uploaded a run's secrets whose Confluence spaces pointed at the real `SD` docs space
- [OMNI-80] **L35** — `ConfluenceDocumentStore.create_page` overwrote a same-title page without approval, even one a person had edited
- [OMNI-69] **L20** — the operator audit log's path depended on the working directory, and entries did not say who made the change
- [OMNI-70] **L22** — PRs from QA-rejected, inconclusive and canary-rejected cycles stayed open, and the next start held the loop on them
- [OMNI-84] **L40** — CI never installed the `analytics` (duckdb) or `ui` (panel) groups, so their tests skipped without a word
- [OMNI-144] **L49** — a run's S3 folder carried every earlier run on the box, with nothing to say which part was its own
- [OMNI-222] **L77** — climatology averaged up to five years of seasons while the predictor is shown 52 weeks, so its skill counted history no code change could use
- [OMNI-166] **L55** — an atomic write left the file readable by its owner only (0600), so the first save made `config.yml` unreadable to another user
- [OMNI-220] **L76** — a cycle recorded its cost but not the proposer's token counts, output limit or stop reason
- [OMNI-181] **L66** — `scripts/aws_secret.py`'s `check_anthropic_key` ended in a traceback when the connection dropped mid-response
- [OMNI-182] **L67** — an error in the proposal cut-off handler was labelled the proposer's
- [OMNI-203] **L75** — the agent review's "no new I/O" rule was a denylist and missed `codecs`, `gzip`, `runpy` and reaching a builtin through `__builtins__`, a dunder attribute or `getattr`
- [OMNI-179] **L64** — `gauntlet._attribute` treated `"timed out"` anywhere in a reason as a timeout and skipped the sandbox probe
- [OMNI-186] **L69** — Four `tests/test_merge_observation.py` tests that run a real cycle came out `inconclusive` under `-n auto`
- [OMNI-180] **L65** — A backtest fixture that is not UTF-8 is reported as a generic gate error
- [OMNI-201] **L73** — `prediction_error.score` crashed on a predictor answer too large for a float
- [OMNI-185] **L72** — a PR merged while `--loop` ran left no trace in `loop.log` or the episodic log
- [OMNI-187] **L70** — `sis/fixture_builder.build` wrote a public fixture (`private=False`) from whatever series `question.inputs` named, and from every series in the trace…
- [OMNI-188] **L71** — `scripts/aws_scheduled_run.tail_commands` trusted `awk`'s `substr` and `tail -c` on a pipe to keep its output under the 24,000 characters SSM keeps
- [OMNI-177] **L62** — The AWS box never fetches `ca_price_wholesale`'s private fixtures
- [OMNI-176] **L61** — A malformed `private.json` stops the loop and every role actor, not just its contract
- [OMNI-178] **L63** — The default `ca_price_wholesale` build is refused on a trace captured after the release calendar ends
- [OMNI-73] **L27** — `episodic.gate_from_reason` matches `"timed out"`/`"timeout"` anywhere in the reject reason, including text a candidate itself printed, so a counted…
- [OMNI-82] **L37** — `scripts/check_connections.py` doesn't preflight the Anthropic API key/model; a bad `SIS_LLM_MODEL` or key only fails inside `SWE.implement`, after…
- [OMNI-127] **L46** — The proposer is not told which candidates were already rejected, so it resubmits identical code and is billed again
- [OMNI-145] **L50** — An inconclusive candidate counted toward "converged" and was never measured again
- [OMNI-65] **L16** — The OMNI-37 sandbox self-check (`probe_sandbox`) loaded `sitecustomize.py` from the same writable directory a failing candidate can also write to…
- [OMNI-173] **L60** — `tests/test_gauntlet.py:: test_docker_args_confine_to_a_cpu_only_when_asked` called `gauntlet._docker_args` without the `ordinary_user` fixture its…
- [OMNI-67] **L18** — `policy.classify()` was case-sensitive, so on a case-insensitive filesystem a different-case path to guardrail code (`SIS/policy.py`, `Specs/…`)…
- [OMNI-71] **L25** — Unknown/unpriced Anthropic model ids were silently billed at `claude-opus-4-8` rates in `cost.py`, which under-counts a pricier model's spend against…
- [OMNI-66] **L17** — `NaN` passed `config.py`'s number validation and silently disabled the spend cap and cost-per-accepted SLO (a threshold compared against `NaN` is…
- [OMNI-167] **L56** — "no real adapter may declare source `sim`" was documented on `SIMULATED_SOURCE` but not enforced: `SourceRules("sim", …)` constructed and `sanitise`…
- [OMNI-68] **L19** — `contract_author.promote()` copied whatever was in the loop-writable staging directory at promotion time, not necessarily the content a human…
- [OMNI-42] **L39** — `tests/test_contract_author.py:: test_a_drafted_skeleton_stages_without_touching_specs` had a second cause beyond the `specs/__pycache__` race: two…
- [OMNI-55] **L30** — An exception after the green deploy during a live canary leaves green attached and the PR pending with no verdict, bug, or spend recorded — the…
- [OMNI-79] **L34** — The real GitHub adapter's `_get_file` treats any error (including a transient 5xx) the same as "file absent" and silently falls back to the stale…
- [OMNI-148] **L51** — A Class-2 feature is proposed as "Speed up the <target> target"
- [OMNI-149] **L52** — A built feature's convergence check files a new plan and leaves its story In Progress
- [OMNI-150] **L53** — The episodic log names a model for cycles that made no model call
- [OMNI-64] **L15** — `validate()` can be made to raise instead of returning a `Result` (a gate script crash that escapes the harness's own exception handling), losing the…
- [OMNI-78] **L33** — `AnthropicClient.complete` never checks `stop_reason`; output truncated by `max_tokens` (8000, shared with adaptive thinking at `effort=high`) is…
- [OMNI-1] **L5 — The gauntlet is hardwired to `sum_of_divisors`.**

## Resolved

- [OMNI-397] **M79** — in multi-actor mode (`main.py:_run_actors`) with `loop.hold_per_contract=True`, `org.bootstrap()` restored remembered `pending_pr` records against `running_contract()` (`sum_of_divisors`) and skipped every modelled actor's between-run merge or close; `bootstrap()` and `restore_pending_pr()` now accept active `contracts` and `_run_actors` passes them
- [OMNI-396] **M78** — closing a rollback PR and re-running `sis.admin rollback` reused the fixed `feature/rollback-<contract>-<taken_back>` branch on GitHub (422 reuse without resetting to `develop` HEAD); `sis.rollback.branch()` now accepts a unique `-r<attempt>` suffix parsed back by `rollback.read()` and `org.request_rollback()` generates a fresh attempt per request
- [OMNI-395] **M77** — `GitHubVersionControl.landed_prs()` capped pagination at 1,000 closed PRs (`_MAX_PR_PAGES = 10`) and re-scanned every closed PR on every cycle via `settle_rollbacks()`; it now raises the safety bound to 50,000 (`_MAX_LANDED_PAGES = 500`), queries `sort=updated&direction=desc`, and caches merged PRs incrementally with `ETag` (`If-None-Match` / `304`) and an `updated_at` watermark
- [OMNI-389] **M76** — `sis/review.py` excused a module name bound anywhere in a function, so a function-local `import random` followed by a second binding of `random` hid `random._os.system` from the review rules (since OMNI-385); a name imported inside a function or class, or declared `global`, is now always checked, and a comprehension's target no longer counts as the function's own
- [OMNI-382] **M75 — `scripts/export_site_data.py` crashed with `403 AccessDenied` in `pages.yml` when `series/episodic_scored.jsonl` did not exist yet because `infra/aws/site.tf` only allowed `s3:ListBucket` on `runs/*`; `site.tf` now includes `"series/*"` and `fetch()` treats `NoSuchKey`/`404` on `SERIES_KEY` as an empty series**
- [OMNI-381] **M74 — `_workbench_complete` skipped adding `_WORKBENCH_CLOSED` to `size` on Turn 0 (`turns == 0`), and `workbench.may_run_code` under-bounded JSON/UTF-8 tool-result framing + `_WORKBENCH_CLOSED`; Turn 0 now counts `_WORKBENCH_CLOSED`, `tool_result_text` bounds JSON-encoded bytes to `limit`, and `may_run_code` budgets `2 * _RESULT_OVERHEAD`**
- [OMNI-380] **M73 — `parallel.stands_for` picked a trailing `not_proposed` proposer error over an earlier `rolled_back` judgement (prematurely closing/dropping model-error retrains), and `RetrainBrake.started` dropped unproposed first-cycle single-slot errors; `stands_for` now prefers judged failures and `RetrainBrake.started` re-queues unproposed first-cycle `"error"` work**
- [OMNI-379] **M72 — offline `sis.research`/`sis.text_signals` spend split-brained against a surviving detached `CEO` actor, and `text_signals.run` refused when `< $0.50` remained even with zero text adapters; `CEO.sync_from_disk` reconciles newer disk state across `bootstrap`, `run_cycle`, and `sis.admin`, and `text_signals.run` returns early without adapters and clamps remaining budget via `affordable()`**
- [OMNI-378] **M71 — `scripts/aws_scheduled_run.py` synced `runtime/contract_staging/` to S3 without `--delete`, resurrecting dropped staged columns on the next ephemeral box, and `adoption.settle_staged` filtered only by its own contract name; staging write-back now uses `--delete` and `settle_staged` / `staged_verdict` match across sibling contracts sharing a fixture home**
- [OMNI-377] **M70 — live capture scoring (`error_series.score_trace` and `aws_scheduled_run.py`) read `eia.jsonl` alone, omitting adopted discovered/text sensor columns; `score_trace` now merges approved discovered/text traces through the sensor door (`adopted_traces`) and `aws_scheduled_run.py` syncs them before `capture_sensor.py` scores**
- [OMNI-376] **M69 — `scripts/score_capture.py --predictor` omitted `samples` (causing `TypeError` rows on `ca_price_wholesale_dist`) and `sis/viewer.py` omitted `ca_price_wholesale_dist` and `samples`; both now resolve all forecasters and thread `error_series.samples(contract)`**
- [OMNI-375] **M68 — `specs/ca_price_wholesale_dist/oracle.py` hardcoded 2018–2019 `TRAINING_CHANGES` and `tests/test_ca_price_wholesale_dist.py` pinned `354` / `0.121` / `TRAINING_CHANGES`, breaking on the first `ca_price_wholesale` rotation, and `aws_scheduled_run.py --redraft ca_price_wholesale_dist` booted EC2 before failing; `persistence_samples` now uses up to 52 trailing weekly changes from `state["readings"]` (Option B), tests survive rotation, and `--redraft` validates against `ROTATABLE_FIXTURES` locally**
- [OMNI-374] **M67 — `sis/research.py` left `record_prompt=True` on its researcher LLM client, persisting raw unapproved third-party web pages from `fetch_page` into `runtime/llm_calls.jsonl` and S3; it now passes `record_prompt=False` like `sis/text_signals.py`**
- [OMNI-373] **H25 — `CEO.reserve` on a surviving detached `CEO` did not stop when settling an orphaned reservation tripped the circuit breaker, letting a single-slot cycle spend LLM budget and open/merge a PR while suppressing the breaker alarm; `CEO.reserve` and `CEO.reserve_slots` now settle first and refuse when tripped or over budget, and `org.run_cycle` persists the settled state and fires `_breaker_alarm` before any spend**
- [OMNI-372] **H24 — `DevOps.observe_merge`'s `"already live"` early return left `SelfModel`'s deploy slot held after `adopt_open_pr` saw a lagging PR list, deadlocking `loop.serve` and duplicating merge decisions; `"already live"` now releases only its own hold, `loop.serve` clears stale merged holds, and `org.decision_result` ignores repeat `"already live"` observations**
- [OMNI-344] **H23 — the backtest gate passed its script to Python as one argument, which Linux caps at 128 KiB; `ca_price_wholesale_dist`'s (354 weeks, 32 seeds each) is 218 KB, so every candidate ended as a harness fault after its proposal was paid for; a harness script now goes in on standard input**
- [OMNI-334] **H22 — the stochastic backtest sampled every episode with the run's same seeds, so a model drawing from its seed alone showed identical noise on every question and an exact model failed calibration on some runs; each episode now gets its own seeds (`backtest.episode_seeds`).**
- [OMNI-335] **H21 — `scoring.calibration` now centers each central-interval check and its binomial band on `attainable_coverage(samples, level)` for finite discrete PIT rank grids (threaded from `backtest._stochastic_script` via `samples=len(seeds)`), and `check_stochastic` refuses both degenerate extremes (`attainable_coverage` 0 or 1)**
- [OMNI-292] **H20 — Spend reservation & workbench retry gaps: cross-model `retry_estimate_usd` priced the review at the proposer's model, `_workbench_complete` skipped the `spend_usd` bound on the closed final turn and charged raw JSON bytes on pre-counted turns, and a cut-off retry above `workbench_spend_usd` crashed into a cycle `"error"`**
- [OMNI-291] **H19 — `promotion.self_reviewed` failed open on resumed or multi-step features across models, and a multi-step Class-1 feature ending on `"no further gain"` stamped the rejected candidate's `candidate_sha` onto the PR**
- [OMNI-290] **H18 — `_gate_slo` mounted `ctx.tmpdir` (with held-out and licensed backtest fixtures) into an in-process candidate script with no verdict nonce, and `_gate_backtest` could run `TRAIN` episodes after `HOLDOUT` in one worker**
- [OMNI-289] **H17 — `prediction_error.ask_in_sandbox` let non-harness `WorkerError`s escape, writing zero failed-week rows so `model_error`'s crashing/hanging-predictor breach never fired**
- [OMNI-288] **H16 — `main.py --loop --loop-trigger model-error` watched `ca_price_wholesale` while running retrain cycles on `sum_of_divisors` and burning the twin's firing and futility strike**
- [OMNI-287] **L91 — A retrain still open when the weekly box run ended was lost with the box, and the next box read its firing as acted on**
- [OMNI-257] **L88 — Over budget, the loop still asked the model-error trigger, which paged "an improvement cycle starts" and spent the firing before the loop stopped**
- [OMNI-256] **L87 — A weekly retrain run stopped as idle after one cycle, so a review's revision or a second attempt never ran**
- [OMNI-255] **L86 — A retrain was recorded under its plan's spec id, so a second retrain on the same open plan read as a copy and was dropped**
- [OMNI-254] **L85 — A proposer error counted as a retrain: a futility strike, and the firing marked acted on for every later box**
- [OMNI-253] **L84 — A retrain equal to the merged model up to whitespace skipped the "must beat the incumbent" check, and QA never made it**
- [OMNI-252] **L83 — Each weekly AWS box acted again on the same standing model-error firing, because the firings acted on lived only in memory**
- [OMNI-251] **L82 — `run.json` counted this run's part of each file from the loop's start, so the capture's scored weeks and log lines read as an earlier run's**
- [OMNI-250] **L81 — `bootstrap()` returned before every role actor had registered, so a registry read straight after it saw half the org**
- [OMNI-248] **L80 — Four small gaps: `sis.admin` could not reset a tripped breaker with no loop running; a forecast note reached the viewer as Markdown; the release calendar left out PADD 5 utilisation, so a fixture rebuild was refused; the docs named the AWS account and a personal email**
- [OMNI-247] **L79 — CI never built the sandbox image, so every docker test skipped**
- [OMNI-283] **M51 — The scheduled runner could skip the tear-down on a SIGTERM that landed just before it or inside an error handler, kept a held SIGTERM for a later step, and let a process-group SIGTERM reach tofu**
- [OMNI-280] **M52 — AI promotion: a merge GitHub did not show yet dropped the hold, a self-review could approve, and a head that moved after the checks could merge**
- [OMNI-281] **M53 — Provider adapters: object tool arguments, unreadable tool calls uncharged, Gemini blocked prompts and duplicate tool ids, no retry on 429/5xx, workbench review priced at the proposer's model**
- [OMNI-282] **M54 — Holds per contract: one pending-PR record for all contracts, a surviving canary held other contracts' runs, and `main.py --contract` asked the VCS for the default contract**
- [OMNI-284] **M55 — Serve canary: a hung green worker outlived the router's timeout, an unread merged file promoted silently, a release dropped its fallback, and the minimum step gain had no upper bound**
- [OMNI-293] **M56 — `aws_secret.py` and the scheduled runner required an Anthropic key and could not upload, export or choose a Gemini or OpenAI one**
- [OMNI-294] **M57 — The workbench's closing note shared a Gemini turn with function responses, which Gemini refuses with a 400**
- [OMNI-295] **M58 — A retrain passed against persistence when the merged model's worker timed out or would not start, and QA skipped the merged-model check with nothing merged or on a revision**
- [OMNI-296] **M59 — The refinery-outage flags skipped the two weeks across each daylight-saving change, and a flag stayed set after EIA blanked its utilisation**
- [OMNI-297] **M60 — The training split's declaration check refused a sound split or let one reach past the first held-out question, and loading did not refuse a licensed series**
- [OMNI-299] **M62 — Benchmark and SLO harness faults that named no gate were left out of the holdout count, and a market dip after a rejected retrain reset the futility streak**
- [OMNI-301] **M64 — With no loop running, `sis.admin` ignored a reservation no cycle reported on, so status under-reported spend and the next boot undid a reset; it also crashed when Ray raised `RuntimeError`**
- [OMNI-300] **M63 — A save replaced saved state whose own key `load_state` refused (the DuckDB store raised a raw JSON error instead), and DuckDB returned records sharing a timestamp in no fixed order**
- [OMNI-298] **M61 — `build_fixture.py --rotate` counted catch-up and withdrawn weeks toward the rotation minimum, and a skipped first fresh week made a later `--training` rebuild move `held_out_from`**
- [OMNI-303] **M66 — The landing page counted every feature step and every PR record as an accepted improvement, showed no persistence baseline on a new model's first week, and always said 10%**
- [OMNI-302] **M65 — The operator UI compared every save with the page as first loaded, so a saved `strict_` key or an unset choice blocked later `soft_` saves and a revert read as no change; two saves at once could overwrite each other**
- [OMNI-246] **M50 — The box's instance role could write anywhere in the artifacts bucket, the private fixtures and the box stack's state included**
- [OMNI-244] **M49 — The review rules missed six ways to I/O: `dataclasses.sys`, `random._os`, `attrgetter('__class__…')`, an aliased `open`, a relative import and a dunder in a format string**
- [OMNI-245] **M48 — A gate kept all of a candidate's output in memory, and a docker sandbox had no swap or file-size limit**
- [OMNI-243] **M47 — `sis/serving.py` (the replica env scrub, sandbox settings and CanaryRouter) was only STRICT, while `sis/serve_cloud.py` was FORBIDDEN**
- [OMNI-241] **M46 — The futility stop counted a retrain in the log twice, so a box that fetched its own uploaded log could stop retraining early**
- [OMNI-210] **L78 — The docs contradicted the code: the vision doc's status and first-contract section, the loop's trigger in README/DESIGN/RUNBOOK, two stale comments in `sis/gauntlet.py`**
- [OMNI-237] **H15 — A model-error retrain of a built twin ended as "already built" and still counted toward the futility stop**
- [OMNI-223] **M40 — The benchmark accepted a candidate no faster than the baseline; one run's interval missed a bias that differs from run to run**
- [OMNI-236] **H14 — A candidate's exception text on a held-out episode reached the log, Jira and the next prompt, and could keep it out of the holdout count**
- [OMNI-240] **M43 — Once a workbench cycle no longer fit the budget, the loop polled on and paged CRITICAL on every tick**
- [OMNI-238] **M44 — After a 53-week ISO year (2020, 2026) a whole year had no climatology, so the skill trigger went silent**
- [OMNI-239] **M45 — The live error series asked the wholesale twin a day before its fixture does, without that week's spot price**
- [OMNI-231] **M42 — The futility stop was never called, so a model-error breach could start retrains without end**
- [OMNI-224] **M41 — Each "already built" re-check of an unchanged, merged module used up a holdout judgement**
- [OMNI-218] **M37 — The proposer's output limit was too small for its own thinking**
- [OMNI-221] **M39 — One outlier week fired the "sustained" model-error trigger, because consecutive windows overlap**
- [OMNI-219] **M38 — A cut-off proposal counted as a full breaker failure and was repeated with the same limit**
- [OMNI-200] **M36 — develop blue/green judged the PR's head file, not what `develop` serves after the merge**
- [OMNI-50] **M20 — The live canary's p95/p99 gate is close to a coin flip for targets where dispatch overhead dominates compute**
- [OMNI-50] **M21 — The live canary never judges error rate, and SHADOW mode drops any pair where green failed**
- [OMNI-48] **H3 — A Serve-canary candidate runs as a full Ray control-plane worker, not in any sandbox**
- [OMNI-53] **M13 — GitHub OAuth is never actually installed on the operator console; the server runs unauthenticated**
- [OMNI-171] **M35 — A scheduled AWS run lost track of its loop once the run's log passed 20 KB**
- [OMNI-165] **M33 — `contract_author promote` trusted the loop-writable manifest's name and could write outside `specs/<name>/`**
- [OMNI-59] **M23 — The test suite inherits real `SIS_*` environment variables from the developer's shell**
- [OMNI-58] **M22 — The Serve baseline (blue) is the local target file, not the merged base, and reverts to it whenever `ServeCloud` is rebuilt**
- [OMNI-170] **M34 — The prediction-error report could show a predictor the week it is scored on**
- [OMNI-164] **M32 — A fixture episode could show the model an earlier vintage of the week it must predict**
- [OMNI-52] **M12 — A `soft_` operator config edit can rewrite `forbidden_` keys through unescaped YAML rendering**
- [OMNI-54] **M14 — A worked example in a spec page can name any callable, so spec prose becomes executed code**
- [OMNI-162] **M31 — A held-out backtest's recorded answer reached the next proposer prompt through the rejection reason**
- [OMNI-161] **M30 — The backfilled `known_at` of a retail price was a day early in a holiday week**
- [OMNI-155] **H10 — A candidate could block the host past the worker timeout by not reading its input**
- [OMNI-156] **H11 — A candidate's stderr was stored and read back without a bound, on the host**
- [OMNI-157] **H12 — A failed brake-state save let a restart undo spend that was charged**
- [OMNI-158] **H13 — An admin command could overwrite newer brake state with an older snapshot**
- [OMNI-159] **M29 — Reading a sensor trace while a capture appended to it reported the trace as corrupt**
- [OMNI-160] **L54 — Two captures at the same instant left a restored sensor value looking withdrawn**
- [OMNI-55] **M16 — Any exception after the LLM call loses that call's spend from the CEO ledger and the episodic log, strands the branch/PR, and can kill `--loop`**
- [OMNI-154] **H9 — A candidate can run a timed batch on several cores, so the same algorithm measures twice as fast**
- [OMNI-153] **H8 — A candidate can make its own worker's reply encoding cheaper, so the same speed measures as faster**
- [OMNI-152] **H7 — The benchmark timed repeated inputs once its batches outgrew the oracle's input range, so a memoised candidate could pass**
- [OMNI-151] **M28 — A second loop can start on the same box, and the two do not share the spend cap**
- [OMNI-56] **M17 — A QA-stage rejection drops the gauntlet's reject reason**
- [OMNI-45] **H2 — The benchmark verdict could be forged from inside the measured process**
- [OMNI-45] **M8 — Every non-benchmark gate accepted exit code 0 as a pass, with no positive verdict token**
- [OMNI-45] **M11 — A candidate's own exception inside the invariant or backtest gate was filed as a harness fault**
- [OMNI-45] **M9 — The per-validation temp directory was shared, writable, and reused across every gate, so a candidate could rewrite the exam files later gates trust**
- [OMNI-138] **M27 — A converged target files bug tickets and trips the circuit breaker**
- [OMNI-137] **L47** — `tofu apply` with a new release tag stopped and started the box instead of installing the tag
- [OMNI-136] **M26 — A replaced box forgets the PR awaiting review, so the loop opens a second, conflicting PR**
- [OMNI-126] **M25 — A verified PR awaiting merge is forgotten when the process exits, so the next run proposes the same change again**
- [OMNI-57] **M18 — A PR a human closes without merging holds the canary — and, under `loop.serve(watch_merges=True)`, the whole loop — open indefinitely**
- [OMNI-125] **L45** — commit-lint reported a commit that had a key as keyless when its message was larger than the pipe buffer: under `pipefail`, `echo "$msg" | grep -q`…
- [OMNI-123] **M24 — `main.py` is silent where it matters**
- [OMNI-124] **L44** — The run box does not know its artifacts bucket: the runbook's sync step reads `s3://<artifacts-bucket>/…`, and in the first AWS run (2026-09-27) it…
- [OMNI-121] **H5 — The first AWS run optimised the default contract, and nothing showed or recorded which**
- [OMNI-122] **H6 — The pager preflight passed with 0 confirmed SNS subscriptions**
- [OMNI-62] **L24** — Budget exhaustion stops `--loop` silently; `loop.decide()`'s own comment says a human is paged, but nothing files anything
- [OMNI-61] **L21** — CEO brake-state persistence fails open: a corrupt, unwritable, or newly-switched state store silently resets `spent=0` and clears the breaker trip…
- [OMNI-61] **L23** — `CEO.reset_breaker()` has no caller anywhere outside tests; in practice the only reset is deleting the state file, which also zeroes spend
- [OMNI-51] **M15 — The real GitHub adapter and the SWE's policy check both hardcode `runtime/target.py`, so every non-default contract is judged against the wrong baseline on real adapters**
- [OMNI-49] **M19 — On the AWS run box, a `--canary serve` green replica can reach IMDS instance-role credentials and read other processes' environment via `/proc`**
- [OMNI-46] **H4 — An output type that overrides `__eq__`/`__ne__` defeats every correctness gate, offline and online**
- [OMNI-47] **M10 — Candidate and reference/baseline share mutable argument objects, so a candidate can sabotage its own comparison**
- [OMNI-41] **The benchmark gate measured a cache, not an algorithm — a memoised naive candidate passed every gate**
- [OMNI-37] **The docker sandbox could not read its own temp dir on native Linux — so it blamed every candidate**
- [OMNI-110] **The AWS box could not start the operator console**
- [OMNI-14] **Serve replica CPU reservation deadlocked CI — `serve.run()` blocked forever on a constrained runner**
- [OMNI-14] **The L5 noise floor, third appearance: Serve dispatch overhead swamps the target's own compute**
- [OMNI-111] **Flaky Serve tests: per-test app churn blew `serve.delete`'s own timeout**
- **Minor batch** — *(2026-08-05)* The six unnumbered items from the 2026-07-28 review, each with a regression test that fails without its fix: - [OMNI-112]…
  - [OMNI-112] **`candidate_sha` dropped on the policy-block path**
  - [OMNI-113] **A missing `tests/test_target.py` was blamed on the candidate.**
  - [OMNI-114] **Settings re-read per call.**
  - [OMNI-115] **Jira `children()` built JQL by f-string.**
  - [OMNI-116] **`transition()` was undone by a failed comment.**
  - [OMNI-117] **Duplicate gate numbering**
- [OMNI-92] [OMNI-93] **M2 + L9** *(2026-07-29)* Detached actors now share the `sis` Ray namespace and are created with …
- **L10–L14** — *(2026-07-28, one batch)* Five low-severity fixes, each with a regression test: - [OMNI-104] **L10** — `policy.target_paths()` used `lstrip("./")`…
  - [OMNI-104] **L10**
  - [OMNI-105] **L11**
  - [OMNI-106] **L12**
  - [OMNI-107] **L13**
  - [OMNI-108] **L14**
- [OMNI-97] **M6** — *(2026-07-28)* No HTTP timeouts on real-adapter calls — `requests` defaults to *no* timeout, so a wedged Confluence/Jira/GitHub API would hang a…
- [OMNI-96] **M5** — *(2026-07-28)* The CEO budget/brakes had no config knob — the docs said "set a tiny budget for the first run" but the only path was editing source,…
- [OMNI-118] *(2026-07-25, PR #32)* Confluence duplicate-title 400 crashed re-runs → `create_page` updates the existing …
- [OMNI-119] *(2026-07-25, PR #32)* Cross-space `parentId` 404 crashed the spec page → parent dropped, provenance in the…
- [OMNI-120] *(2026-07-25, PR #31)* Cycles baselined on the stale local file for the *proposer input* → `live_target_sou…
- [OMNI-90] **H1** — *(2026-07-25)* `gauntlet.validate()` benchmarked against the local `runtime/target.py` instead of the cycle's baseline → after a merge a no-op…
- [OMNI-94] **M3** — *(2026-07-25)* No identical-source short-circuit
- [OMNI-109] **"No change" was treated as a failure**
- [OMNI-91] **M1** — *(2026-07-25)* Subprocess sandbox let untrusted LLM code read host files
- [OMNI-95] **M4** — *(2026-07-25)* `SWE.implement` forked feature branches from a hardcoded `"main"` while `live_target_source` read `settings.default_base` —…
- [OMNI-100] **L3** — *(2026-07-25)* Verified `cost.py`'s `PRICING` against published rates: `claude-opus-4-8` $5/$25 (the model the loop prices spend with),…
- [OMNI-99] **L2** — *(2026-07-25)* The idempotent `create_page` fallback PUT a new version every run
- [OMNI-101] **L4** — *(2026-07-25)* `policy._rel()` used `lstrip("./")`, which strips `.`/`/` characters rather than a `"./"` prefix (mangling `"../x"` → `"x"`)
- [OMNI-102] **L7** — *(2026-07-25)* `measure_baseline()` fell back to `0.0` silently
- [OMNI-103] **L8** — *(2026-07-25)* Re-running a cycle for an existing story 422'd on `create_branch`
- [OMNI-98] **L1** — *(2026-07-25)* The labels the roles tag pages with (charter/spec/ proposal/outline) were never written

[OMNI-1]: https://olafzumpe.atlassian.net/browse/OMNI-1
[OMNI-14]: https://olafzumpe.atlassian.net/browse/OMNI-14
[OMNI-37]: https://olafzumpe.atlassian.net/browse/OMNI-37
[OMNI-41]: https://olafzumpe.atlassian.net/browse/OMNI-41
[OMNI-42]: https://olafzumpe.atlassian.net/browse/OMNI-42
[OMNI-45]: https://olafzumpe.atlassian.net/browse/OMNI-45
[OMNI-46]: https://olafzumpe.atlassian.net/browse/OMNI-46
[OMNI-47]: https://olafzumpe.atlassian.net/browse/OMNI-47
[OMNI-48]: https://olafzumpe.atlassian.net/browse/OMNI-48
[OMNI-49]: https://olafzumpe.atlassian.net/browse/OMNI-49
[OMNI-50]: https://olafzumpe.atlassian.net/browse/OMNI-50
[OMNI-51]: https://olafzumpe.atlassian.net/browse/OMNI-51
[OMNI-52]: https://olafzumpe.atlassian.net/browse/OMNI-52
[OMNI-53]: https://olafzumpe.atlassian.net/browse/OMNI-53
[OMNI-54]: https://olafzumpe.atlassian.net/browse/OMNI-54
[OMNI-55]: https://olafzumpe.atlassian.net/browse/OMNI-55
[OMNI-56]: https://olafzumpe.atlassian.net/browse/OMNI-56
[OMNI-57]: https://olafzumpe.atlassian.net/browse/OMNI-57
[OMNI-58]: https://olafzumpe.atlassian.net/browse/OMNI-58
[OMNI-59]: https://olafzumpe.atlassian.net/browse/OMNI-59
[OMNI-61]: https://olafzumpe.atlassian.net/browse/OMNI-61
[OMNI-62]: https://olafzumpe.atlassian.net/browse/OMNI-62
[OMNI-64]: https://olafzumpe.atlassian.net/browse/OMNI-64
[OMNI-65]: https://olafzumpe.atlassian.net/browse/OMNI-65
[OMNI-66]: https://olafzumpe.atlassian.net/browse/OMNI-66
[OMNI-67]: https://olafzumpe.atlassian.net/browse/OMNI-67
[OMNI-68]: https://olafzumpe.atlassian.net/browse/OMNI-68
[OMNI-69]: https://olafzumpe.atlassian.net/browse/OMNI-69
[OMNI-70]: https://olafzumpe.atlassian.net/browse/OMNI-70
[OMNI-71]: https://olafzumpe.atlassian.net/browse/OMNI-71
[OMNI-72]: https://olafzumpe.atlassian.net/browse/OMNI-72
[OMNI-73]: https://olafzumpe.atlassian.net/browse/OMNI-73
[OMNI-74]: https://olafzumpe.atlassian.net/browse/OMNI-74
[OMNI-75]: https://olafzumpe.atlassian.net/browse/OMNI-75
[OMNI-76]: https://olafzumpe.atlassian.net/browse/OMNI-76
[OMNI-77]: https://olafzumpe.atlassian.net/browse/OMNI-77
[OMNI-78]: https://olafzumpe.atlassian.net/browse/OMNI-78
[OMNI-79]: https://olafzumpe.atlassian.net/browse/OMNI-79
[OMNI-80]: https://olafzumpe.atlassian.net/browse/OMNI-80
[OMNI-81]: https://olafzumpe.atlassian.net/browse/OMNI-81
[OMNI-82]: https://olafzumpe.atlassian.net/browse/OMNI-82
[OMNI-83]: https://olafzumpe.atlassian.net/browse/OMNI-83
[OMNI-84]: https://olafzumpe.atlassian.net/browse/OMNI-84
[OMNI-85]: https://olafzumpe.atlassian.net/browse/OMNI-85
[OMNI-86]: https://olafzumpe.atlassian.net/browse/OMNI-86
[OMNI-87]: https://olafzumpe.atlassian.net/browse/OMNI-87
[OMNI-88]: https://olafzumpe.atlassian.net/browse/OMNI-88
[OMNI-89]: https://olafzumpe.atlassian.net/browse/OMNI-89
[OMNI-90]: https://olafzumpe.atlassian.net/browse/OMNI-90
[OMNI-91]: https://olafzumpe.atlassian.net/browse/OMNI-91
[OMNI-92]: https://olafzumpe.atlassian.net/browse/OMNI-92
[OMNI-93]: https://olafzumpe.atlassian.net/browse/OMNI-93
[OMNI-94]: https://olafzumpe.atlassian.net/browse/OMNI-94
[OMNI-95]: https://olafzumpe.atlassian.net/browse/OMNI-95
[OMNI-96]: https://olafzumpe.atlassian.net/browse/OMNI-96
[OMNI-97]: https://olafzumpe.atlassian.net/browse/OMNI-97
[OMNI-98]: https://olafzumpe.atlassian.net/browse/OMNI-98
[OMNI-99]: https://olafzumpe.atlassian.net/browse/OMNI-99
[OMNI-100]: https://olafzumpe.atlassian.net/browse/OMNI-100
[OMNI-101]: https://olafzumpe.atlassian.net/browse/OMNI-101
[OMNI-102]: https://olafzumpe.atlassian.net/browse/OMNI-102
[OMNI-103]: https://olafzumpe.atlassian.net/browse/OMNI-103
[OMNI-104]: https://olafzumpe.atlassian.net/browse/OMNI-104
[OMNI-105]: https://olafzumpe.atlassian.net/browse/OMNI-105
[OMNI-106]: https://olafzumpe.atlassian.net/browse/OMNI-106
[OMNI-107]: https://olafzumpe.atlassian.net/browse/OMNI-107
[OMNI-108]: https://olafzumpe.atlassian.net/browse/OMNI-108
[OMNI-109]: https://olafzumpe.atlassian.net/browse/OMNI-109
[OMNI-110]: https://olafzumpe.atlassian.net/browse/OMNI-110
[OMNI-111]: https://olafzumpe.atlassian.net/browse/OMNI-111
[OMNI-112]: https://olafzumpe.atlassian.net/browse/OMNI-112
[OMNI-113]: https://olafzumpe.atlassian.net/browse/OMNI-113
[OMNI-114]: https://olafzumpe.atlassian.net/browse/OMNI-114
[OMNI-115]: https://olafzumpe.atlassian.net/browse/OMNI-115
[OMNI-116]: https://olafzumpe.atlassian.net/browse/OMNI-116
[OMNI-117]: https://olafzumpe.atlassian.net/browse/OMNI-117
[OMNI-118]: https://olafzumpe.atlassian.net/browse/OMNI-118
[OMNI-119]: https://olafzumpe.atlassian.net/browse/OMNI-119
[OMNI-120]: https://olafzumpe.atlassian.net/browse/OMNI-120
[OMNI-121]: https://olafzumpe.atlassian.net/browse/OMNI-121
[OMNI-122]: https://olafzumpe.atlassian.net/browse/OMNI-122
[OMNI-123]: https://olafzumpe.atlassian.net/browse/OMNI-123
[OMNI-124]: https://olafzumpe.atlassian.net/browse/OMNI-124
[OMNI-125]: https://olafzumpe.atlassian.net/browse/OMNI-125
[OMNI-126]: https://olafzumpe.atlassian.net/browse/OMNI-126
[OMNI-127]: https://olafzumpe.atlassian.net/browse/OMNI-127
[OMNI-136]: https://olafzumpe.atlassian.net/browse/OMNI-136
[OMNI-137]: https://olafzumpe.atlassian.net/browse/OMNI-137
[OMNI-138]: https://olafzumpe.atlassian.net/browse/OMNI-138
[OMNI-141]: https://olafzumpe.atlassian.net/browse/OMNI-141
[OMNI-143]: https://olafzumpe.atlassian.net/browse/OMNI-143
[OMNI-144]: https://olafzumpe.atlassian.net/browse/OMNI-144
[OMNI-145]: https://olafzumpe.atlassian.net/browse/OMNI-145
[OMNI-148]: https://olafzumpe.atlassian.net/browse/OMNI-148
[OMNI-149]: https://olafzumpe.atlassian.net/browse/OMNI-149
[OMNI-150]: https://olafzumpe.atlassian.net/browse/OMNI-150
[OMNI-151]: https://olafzumpe.atlassian.net/browse/OMNI-151
[OMNI-152]: https://olafzumpe.atlassian.net/browse/OMNI-152
[OMNI-153]: https://olafzumpe.atlassian.net/browse/OMNI-153
[OMNI-154]: https://olafzumpe.atlassian.net/browse/OMNI-154
[OMNI-155]: https://olafzumpe.atlassian.net/browse/OMNI-155
[OMNI-156]: https://olafzumpe.atlassian.net/browse/OMNI-156
[OMNI-157]: https://olafzumpe.atlassian.net/browse/OMNI-157
[OMNI-158]: https://olafzumpe.atlassian.net/browse/OMNI-158
[OMNI-159]: https://olafzumpe.atlassian.net/browse/OMNI-159
[OMNI-160]: https://olafzumpe.atlassian.net/browse/OMNI-160
[OMNI-161]: https://olafzumpe.atlassian.net/browse/OMNI-161
[OMNI-162]: https://olafzumpe.atlassian.net/browse/OMNI-162
[OMNI-164]: https://olafzumpe.atlassian.net/browse/OMNI-164
[OMNI-165]: https://olafzumpe.atlassian.net/browse/OMNI-165
[OMNI-166]: https://olafzumpe.atlassian.net/browse/OMNI-166
[OMNI-167]: https://olafzumpe.atlassian.net/browse/OMNI-167
[OMNI-170]: https://olafzumpe.atlassian.net/browse/OMNI-170
[OMNI-171]: https://olafzumpe.atlassian.net/browse/OMNI-171
[OMNI-172]: https://olafzumpe.atlassian.net/browse/OMNI-172
[OMNI-249]: https://olafzumpe.atlassian.net/browse/OMNI-249
[OMNI-247]: https://olafzumpe.atlassian.net/browse/OMNI-247
[OMNI-248]: https://olafzumpe.atlassian.net/browse/OMNI-248
[OMNI-250]: https://olafzumpe.atlassian.net/browse/OMNI-250
[OMNI-251]: https://olafzumpe.atlassian.net/browse/OMNI-251
[OMNI-173]: https://olafzumpe.atlassian.net/browse/OMNI-173
[OMNI-174]: https://olafzumpe.atlassian.net/browse/OMNI-174
[OMNI-176]: https://olafzumpe.atlassian.net/browse/OMNI-176
[OMNI-177]: https://olafzumpe.atlassian.net/browse/OMNI-177
[OMNI-178]: https://olafzumpe.atlassian.net/browse/OMNI-178
[OMNI-179]: https://olafzumpe.atlassian.net/browse/OMNI-179
[OMNI-180]: https://olafzumpe.atlassian.net/browse/OMNI-180
[OMNI-181]: https://olafzumpe.atlassian.net/browse/OMNI-181
[OMNI-182]: https://olafzumpe.atlassian.net/browse/OMNI-182
[OMNI-183]: https://olafzumpe.atlassian.net/browse/OMNI-183
[OMNI-185]: https://olafzumpe.atlassian.net/browse/OMNI-185
[OMNI-186]: https://olafzumpe.atlassian.net/browse/OMNI-186
[OMNI-187]: https://olafzumpe.atlassian.net/browse/OMNI-187
[OMNI-188]: https://olafzumpe.atlassian.net/browse/OMNI-188
[OMNI-200]: https://olafzumpe.atlassian.net/browse/OMNI-200
[OMNI-201]: https://olafzumpe.atlassian.net/browse/OMNI-201
[OMNI-202]: https://olafzumpe.atlassian.net/browse/OMNI-202
[OMNI-203]: https://olafzumpe.atlassian.net/browse/OMNI-203
[OMNI-218]: https://olafzumpe.atlassian.net/browse/OMNI-218
[OMNI-219]: https://olafzumpe.atlassian.net/browse/OMNI-219
[OMNI-220]: https://olafzumpe.atlassian.net/browse/OMNI-220
[OMNI-221]: https://olafzumpe.atlassian.net/browse/OMNI-221
[OMNI-222]: https://olafzumpe.atlassian.net/browse/OMNI-222
[OMNI-223]: https://olafzumpe.atlassian.net/browse/OMNI-223
[OMNI-224]: https://olafzumpe.atlassian.net/browse/OMNI-224
[OMNI-231]: https://olafzumpe.atlassian.net/browse/OMNI-231
[OMNI-236]: https://olafzumpe.atlassian.net/browse/OMNI-236
[OMNI-240]: https://olafzumpe.atlassian.net/browse/OMNI-240
[OMNI-237]: https://olafzumpe.atlassian.net/browse/OMNI-237
[OMNI-210]: https://olafzumpe.atlassian.net/browse/OMNI-210
[OMNI-241]: https://olafzumpe.atlassian.net/browse/OMNI-241
[OMNI-243]: https://olafzumpe.atlassian.net/browse/OMNI-243
[OMNI-245]: https://olafzumpe.atlassian.net/browse/OMNI-245
[OMNI-244]: https://olafzumpe.atlassian.net/browse/OMNI-244
[OMNI-246]: https://olafzumpe.atlassian.net/browse/OMNI-246
[OMNI-238]: https://olafzumpe.atlassian.net/browse/OMNI-238
[OMNI-239]: https://olafzumpe.atlassian.net/browse/OMNI-239
[OMNI-252]: https://olafzumpe.atlassian.net/browse/OMNI-252
[OMNI-253]: https://olafzumpe.atlassian.net/browse/OMNI-253
[OMNI-254]: https://olafzumpe.atlassian.net/browse/OMNI-254
[OMNI-255]: https://olafzumpe.atlassian.net/browse/OMNI-255
[OMNI-256]: https://olafzumpe.atlassian.net/browse/OMNI-256
[OMNI-257]: https://olafzumpe.atlassian.net/browse/OMNI-257
[OMNI-276]: https://olafzumpe.atlassian.net/browse/OMNI-276
[OMNI-283]: https://olafzumpe.atlassian.net/browse/OMNI-283
[OMNI-280]: https://olafzumpe.atlassian.net/browse/OMNI-280
[OMNI-281]: https://olafzumpe.atlassian.net/browse/OMNI-281
[OMNI-282]: https://olafzumpe.atlassian.net/browse/OMNI-282
[OMNI-284]: https://olafzumpe.atlassian.net/browse/OMNI-284
[OMNI-293]: https://olafzumpe.atlassian.net/browse/OMNI-293
[OMNI-294]: https://olafzumpe.atlassian.net/browse/OMNI-294
[OMNI-295]: https://olafzumpe.atlassian.net/browse/OMNI-295
[OMNI-296]: https://olafzumpe.atlassian.net/browse/OMNI-296
[OMNI-297]: https://olafzumpe.atlassian.net/browse/OMNI-297
[OMNI-299]: https://olafzumpe.atlassian.net/browse/OMNI-299
[OMNI-286]: https://olafzumpe.atlassian.net/browse/OMNI-286
[OMNI-287]: https://olafzumpe.atlassian.net/browse/OMNI-287
[OMNI-288]: https://olafzumpe.atlassian.net/browse/OMNI-288
[OMNI-289]: https://olafzumpe.atlassian.net/browse/OMNI-289
[OMNI-290]: https://olafzumpe.atlassian.net/browse/OMNI-290
[OMNI-291]: https://olafzumpe.atlassian.net/browse/OMNI-291
[OMNI-292]: https://olafzumpe.atlassian.net/browse/OMNI-292
[OMNI-298]: https://olafzumpe.atlassian.net/browse/OMNI-298
[OMNI-300]: https://olafzumpe.atlassian.net/browse/OMNI-300
[OMNI-301]: https://olafzumpe.atlassian.net/browse/OMNI-301
[OMNI-302]: https://olafzumpe.atlassian.net/browse/OMNI-302
[OMNI-303]: https://olafzumpe.atlassian.net/browse/OMNI-303
[OMNI-304]: https://olafzumpe.atlassian.net/browse/OMNI-304
[OMNI-305]: https://olafzumpe.atlassian.net/browse/OMNI-305
[OMNI-306]: https://olafzumpe.atlassian.net/browse/OMNI-306
[OMNI-307]: https://olafzumpe.atlassian.net/browse/OMNI-307
[OMNI-308]: https://olafzumpe.atlassian.net/browse/OMNI-308
[OMNI-309]: https://olafzumpe.atlassian.net/browse/OMNI-309
[OMNI-310]: https://olafzumpe.atlassian.net/browse/OMNI-310
[OMNI-334]: https://olafzumpe.atlassian.net/browse/OMNI-334
[OMNI-335]: https://olafzumpe.atlassian.net/browse/OMNI-335
[OMNI-336]: https://olafzumpe.atlassian.net/browse/OMNI-336
[OMNI-337]: https://olafzumpe.atlassian.net/browse/OMNI-337
[OMNI-338]: https://olafzumpe.atlassian.net/browse/OMNI-338
[OMNI-344]: https://olafzumpe.atlassian.net/browse/OMNI-344
[OMNI-347]: https://olafzumpe.atlassian.net/browse/OMNI-347
[OMNI-365]: https://olafzumpe.atlassian.net/browse/OMNI-365
[OMNI-366]: https://olafzumpe.atlassian.net/browse/OMNI-366
[OMNI-368]: https://olafzumpe.atlassian.net/browse/OMNI-368
[OMNI-369]: https://olafzumpe.atlassian.net/browse/OMNI-369
[OMNI-370]: https://olafzumpe.atlassian.net/browse/OMNI-370
[OMNI-371]: https://olafzumpe.atlassian.net/browse/OMNI-371
[OMNI-372]: https://olafzumpe.atlassian.net/browse/OMNI-372
[OMNI-373]: https://olafzumpe.atlassian.net/browse/OMNI-373
[OMNI-374]: https://olafzumpe.atlassian.net/browse/OMNI-374
[OMNI-375]: https://olafzumpe.atlassian.net/browse/OMNI-375
[OMNI-376]: https://olafzumpe.atlassian.net/browse/OMNI-376
[OMNI-377]: https://olafzumpe.atlassian.net/browse/OMNI-377
[OMNI-378]: https://olafzumpe.atlassian.net/browse/OMNI-378
[OMNI-379]: https://olafzumpe.atlassian.net/browse/OMNI-379
[OMNI-380]: https://olafzumpe.atlassian.net/browse/OMNI-380
[OMNI-381]: https://olafzumpe.atlassian.net/browse/OMNI-381
[OMNI-382]: https://olafzumpe.atlassian.net/browse/OMNI-382
[OMNI-383]: https://olafzumpe.atlassian.net/browse/OMNI-383
[OMNI-384]: https://olafzumpe.atlassian.net/browse/OMNI-384
[OMNI-385]: https://olafzumpe.atlassian.net/browse/OMNI-385
[OMNI-386]: https://olafzumpe.atlassian.net/browse/OMNI-386
[OMNI-387]: https://olafzumpe.atlassian.net/browse/OMNI-387
[OMNI-388]: https://olafzumpe.atlassian.net/browse/OMNI-388
[OMNI-389]: https://olafzumpe.atlassian.net/browse/OMNI-389
[OMNI-390]: https://olafzumpe.atlassian.net/browse/OMNI-390
[OMNI-391]: https://olafzumpe.atlassian.net/browse/OMNI-391
[OMNI-392]: https://olafzumpe.atlassian.net/browse/OMNI-392
[OMNI-393]: https://olafzumpe.atlassian.net/browse/OMNI-393
[OMNI-395]: https://olafzumpe.atlassian.net/browse/OMNI-395
[OMNI-396]: https://olafzumpe.atlassian.net/browse/OMNI-396
[OMNI-397]: https://olafzumpe.atlassian.net/browse/OMNI-397
[OMNI-398]: https://olafzumpe.atlassian.net/browse/OMNI-398
[OMNI-399]: https://olafzumpe.atlassian.net/browse/OMNI-399
