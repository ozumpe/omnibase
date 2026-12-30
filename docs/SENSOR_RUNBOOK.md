# Sensor runbook

How to capture EIA data, build fixtures from it, and measure prediction error.
Run every command from the repository root. Bucket used below:
`sis-first-run-artifacts-<account-id>` (the artifacts bucket). Put your AWS
account ID in its place; `tofu -chdir=infra/aws output -raw artifacts_bucket`
prints the whole name.

## Weekly: nothing to do

The weekly AWS run (Thursdays) captures EIA's Wednesday release into the bucket's
`traces/eia.jsonl` (OMNI-214). That file is the canonical trace. A failed
capture leaves it unchanged, pages you over SNS, and the run carries on. A
missed week is not lost: the next capture records it.

The same download also fills `traces/eia_stocks.jsonl` (OMNI-328): regional
gasoline and crude stocks, and `traces/eia_supply.jsonl` (OMNI-329): monthly
movements between regions and the U.S. supply balance. No model reads either.
The first run on a release that has one creates it, with EIA's whole history. A
failure there pages you and touches nothing else.

The same run keeps the scored error series in the bucket's
`series/episodic_scored.jsonl` (OMNI-232): fetched before the capture, so the
box scores only new weeks and revisions and the model-error trigger judges the
whole history, and written back only if it grew. The first run after the
release creates it; nothing to seed. A series that cannot be fetched, read
back or written back pages you, is left as it was, and the run goes on with
this box's rows only. It holds licensed LA spot actuals: like the trace, it
never leaves the bucket and the box. The duckdb backend is not kept this way
(the box uses jsonl). A local `runtime/episodic_scored.jsonl` is a mirror.
Every run's own rows are also in `runs/<run>/episodic_scored.jsonl`.

To get a copy, or restore an earlier version (the bucket is versioned):

```bash
aws s3 cp s3://sis-first-run-artifacts-<account-id>/series/episodic_scored.jsonl runtime/episodic_scored.jsonl
aws s3api list-object-versions --bucket sis-first-run-artifacts-<account-id> --prefix series/episodic_scored.jsonl
```

## Once: seed the bucket

Do this once, from the machine that held the trace until now (your Mac):

```bash
aws s3api put-object --bucket sis-first-run-artifacts-<account-id> --key traces/eia.jsonl --body runtime/sensor_traces/eia.jsonl --if-none-match '*'
aws s3 ls s3://sis-first-run-artifacts-<account-id>/traces/
```

`--if-none-match '*'` refuses if a trace is already there. From then on, never
capture into a local copy by hand, or the two drift apart.

## Get a local copy of the trace

```bash
aws s3 cp s3://sis-first-run-artifacts-<account-id>/traces/eia.jsonl runtime/sensor_traces/eia.jsonl
```

## Capture by hand (only if you must)

Go through the bucket, so nothing is overwritten:

```bash
aws s3api get-object --bucket sis-first-run-artifacts-<account-id> --key traces/eia.jsonl runtime/sensor_traces/eia.jsonl
# note the "ETag" it prints, e.g. "\"abc123...\""
poetry install --with real
poetry run python scripts/capture_sensor.py
aws s3api put-object --bucket sis-first-run-artifacts-<account-id> --key traces/eia.jsonl --body runtime/sensor_traces/eia.jsonl --if-match '"abc123..."'
```

If `put-object` refuses, someone else wrote first: start again from `get-object`.

A hand capture also scores into `runtime/episodic_scored.jsonl`. Those rows
reach the bucket's series only if you fetch it first and write it back the
same way (`--key series/episodic_scored.jsonl`, `--if-match`); otherwise the
next weekly run scores those weeks again, which does no harm.

### What a capture does

- Downloads EIA's bulk file `PET.zip` (about 56 MB, no key), sanitises the
  declared series and appends to `runtime/sensor_traces/eia.jsonl`.
- Takes the regional stocks from the same download into
  `runtime/sensor_traces/eia_stocks.jsonl` (about 9 MB; `--no-stocks` skips
  it). To keep a hand capture of it, fetch it and write it back as above with
  `--key traces/eia_stocks.jsonl`.
- Takes the monthly movements and supply balance from it into
  `runtime/sensor_traces/eia_supply.jsonl` (about 3 MB; `--no-supply` skips
  it), kept by hand the same way with `--key traces/eia_supply.jsonl`.
- Derives the refinery-outage flags into `runtime/sensor_traces/events.jsonl`
  (`--no-events` skips it).
- Scores every modelled actor's live predictor (`sis/modelled_actors.py`), and
  the run's own contract's, on newly scorable weeks into the episodic error
  series, `runtime/episodic_scored.jsonl` (`--no-score` skips it).
- Prints received, appended, reconstructed and refused counts.
- **Exit 0:** no problem reported. **Exit 1:** a refusal, a missing series or a
  vanished period; values may still have been appended, so read the report
  before retrying. Fetch or format errors raise.

### The landing page's sensors view (OMNI-332)

`poetry run python scripts/export_sensors.py` writes `site/data/sensors.json`
from the traces: how old each kind of figure was when first seen, how many
series cover each level, and each series' unit and range. No value goes in.

- Run it after adding or changing a series; a test compares the committed file
  with the adapters. Describe a new series in `FEEDS` (`sis/site_export.py`).
- Run it now and then for newer lags. The Pages workflow can't: its AWS role
  may not read a trace, because the EIA trace holds the licensed spot price.
- For the bucket's traces, fetch all three as above (`eia.jsonl`,
  `eia_stocks.jsonl`, `eia_supply.jsonl`) into one folder and pass the first as
  `--trace`. It refuses to write a page that shows fewer captures, or fewer
  watched values of any feed, than the one there. Never commit a trace.

### Series captured

| Bulk-file series | Observation | Unit |
|---|---|---|
| `PET.WGTSTP51.W` | PADD 5 gasoline stocks | Thousand Barrels |
| `PET.EMM_EPMRR_PTE_SCA_DPG.W` | California retail price | $/gal |
| `PET.EMM_EPMRR_PTE_Y05LA_DPG.W` | Los Angeles retail price | $/gal |
| `PET.EMM_EPMRR_PTE_Y05SF_DPG.W` | San Francisco retail price | $/gal |
| `PET.EMM_EPMRR_PTE_NUS_DPG.W` | US retail price | $/gal |
| `PET.EER_EPMRR_PF4_Y05LA_DPG.D` | Los Angeles RBOB spot, daily (**licensed**) | $/gal |
| `PET.W_NA_YUP_R50_PER.W` | PADD 5 refinery utilisation (events only) | % |

The regional stocks (`EIA_STOCK_SERIES`, OMNI-328) are all in thousand
barrels, for the week ending Friday, and public. A replay knows a week that was
backfilled from the Thursday after it, 5 p.m. Eastern.

| Stocks | Series |
|---|---|
| Total gasoline | U.S., PADD 1 to 5, and PADD 1A, 1B and 1C |
| Crude outside the SPR | U.S., PADD 1 to 5, and Cushing, Oklahoma (part of PADD 2) |
| Crude in the SPR | U.S. |

The supply series (`EIA_SUPPLY_SERIES`, OMNI-329) are the Petroleum Supply
Monthly's, crude oil and products together, in thousand barrels a month, public:

| Monthly | Series |
|---|---|
| Receipts by pipeline, tanker, barge and rail | 17 pairs of PADDs: `MTTMXPaPb1` is what PADD a received from PADD b |
| U.S. balance | field production, biofuel plants, refinery output and input, imports, exports, stock change, EIA's adjustment, product supplied |

A month is dated at its last day. EIA publishes it on the last working day of
the second month after, so a replay knows a backfilled month 65 days after it
ended. EIA also revises months later, a year at a time, and the bulk file keeps
only the latest figure: **a backfilled month is the revised one**, not what was
first published. A backtest that needs first figures can't use the backfill.
EIA leaves out some months in which a small pair moved nothing.

Both stay out of `EIA_SERIES`, because each series there is an input of the
exams built from it. Using one in a model is a decision of its own.

**The LA spot price is Thomson Reuters' data.** Model it, never publish its
values: not in git, a PR, a ticket or a public log. The trace is gitignored,
and a committed fixture shows only `EIA_PUBLIC_SERIES`. A fixture that needs
the spot price is private (below).

Adding a series means reviewing its unit, range and release schedule in
`sis/adapters_real.py`. Generated code cannot extend that list.

## Check connectivity

```bash
poetry run python scripts/check_connections.py --deep
```

This only sends a HEAD request to EIA and summarises the local trace. It does
not download or validate data, so an empty trace passes.

## Build a fixture

A fixture reaches `specs/` only through `promote` with a digest you reviewed.
Every build reads the trace through the sanitising door and refuses a reading
the release calendar does not cover.

### Public: `ca_price_next_week`

```bash
poetry run python scripts/build_fixture.py
poetry run python -m sis.contract_author review ca_price_next_week
poetry run python -m sis.contract_author promote ca_price_next_week --digest <digest from review> --reason "..."
```

Commit the new `specs/` directory through a pull request.

### Public: `wc_gasoline_stocks` (OMNI-360) and `wc_price_ex_ca` (OMNI-364)

The commands are for the first; put the other name in for the second.
The held-out weeks first, then the training split: each build replaces the
staged draft before it.

```bash
poetry run python scripts/build_fixture.py --fixture wc_gasoline_stocks
poetry run python -m sis.contract_author review wc_gasoline_stocks
poetry run python -m sis.contract_author promote wc_gasoline_stocks --digest <digest from review> --reason "..."
poetry run python scripts/build_fixture.py --fixture wc_gasoline_stocks --training
poetry run python -m sis.contract_author review wc_gasoline_stocks
poetry run python -m sis.contract_author promote wc_gasoline_stocks --digest <digest from review> --reason "..."
```

- Commit both through one pull request. All of it is public (about 15 MB of
  episodes before compression).
- The build's own description is `FIXTURE.md`; the hand-written `README.md` stays.
- From then on each capture scores this actor too, and a loop started without
  `--contract` watches every actor.
- `wc_price_ex_ca` needs a trace that holds its series, so capture once first.
  It is unavailable, and says so, until its training split is promoted too.

### Private: `ca_price_wholesale`

```bash
poetry run python scripts/build_fixture.py --fixture ca_price_wholesale
poetry run python -m sis.contract_author review ca_price_wholesale
poetry run python -m sis.contract_author promote ca_price_wholesale --digest <digest from review> --reason "..."
aws s3 sync specs/ca_price_wholesale/private s3://sis-first-run-artifacts-<account-id>/specs/ca_price_wholesale/private/
```

- Commit only `private.json`, `README.md` and the calendar. `private/` is gitignored.
- Once `private.json` is promoted, a plain build rebuilds exactly its weeks.
  New weeks come only by rotation.
- The build stops at the last week the release calendar covers and prints it.
  `--last YYYY-MM-DD` picks an earlier end.
- A week whose answer EIA has since withdrawn is skipped and listed in the
  README, like a week known before its question. A promoted private fixture
  then rebuilds with a different digest, so it needs a review and a promotion.
- On another machine, sync the private files back (AWS_RUN.md step 5a). The
  scheduled AWS run fetches and checks them itself. The backtest gate refuses
  a missing or changed file as a `harness:` fault.

### Rotate the held-out weeks (OMNI-225)

When the held-out judgements run out (`python -m sis.admin holdout`), or earlier:

1. Extend the release calendar past the new weeks (next section).
2. Build, review and promote the one draft:
   ```bash
   poetry run python scripts/build_fixture.py --fixture ca_price_wholesale --rotate
   ```
   It needs at least `brakes.holdout_rotation_min_weeks` fresh weeks that
   become episodes, and with fewer it names the week that makes enough, or the
   weeks that are no episode (a catch-up release, or a withdrawn value).
   It refuses, by name, to lose a series the promoted files show, such as an
   adopted sensor column (OMNI-368); a plain build and `--training` do too.
   An outage event series comes back with `--events`. To lose one on purpose,
   pass `--drop-series <series>`. If a column was ever added on these weeks,
   sync `private/` here first: git does not name a private column.
3. Sync `private/` to the bucket (as above, with `--delete`: the promotion
   removed the old held-out files locally) and open a PR with `private.json`,
   `training.json`, `README.md` and the calendar.

The new weeks become the held-out set and the old ones join the training split.

**Or let the weekly run do it (OMNI-215).** With `--redraft ca_price_wholesale`
([AWS_RUN.md](AWS_RUN.md#scheduled-runs-omni-168-omni-169)) the box drafts the
rotation and AWS signs it, so nobody reviews the files or syncs them. On a
checkout of develop, with keys that can read the bucket:

```bash
poetry run python scripts/adopt_fixture.py --attestation runtime/attestations/<file>.json
```

Then open a PR with `specs/`. CI checks the signature again, and you merge it. The
box refuses, and says why, when:

- there are too few fresh weeks (`not-due`): nothing to do;
- EIA revised a value the draft shows since the last capture: a later run sees it;
- the trace holds, since the approved fixture, a value EIA's file no longer
  gives, or one dated before EIA can have released it: rotate by hand as above.
  An old vintage that EIA revised later is real history, but the box can't tell
  it from an invented one;
- the approved fixture no longer rebuilds, or the series differ: rotate by hand
  as above, and find out why first.

A new fixture, or a new series in this one, is never signed for. You review it,
its licence included.

### Training split (OMNI-205)

```bash
poetry run python scripts/build_fixture.py --fixture ca_price_wholesale --training
```

Then review and promote as above and commit `training.json` through a PR.

- Public series only. The LA spot price is dropped.
- Starts at the calendar's first week (3 December 2018); `--first YYYY-MM-DD` changes it.
- `--events` adds the refinery-outage flags as context.
- The proposer sees it; no gate reads it. A split with a record on or after the
  first held-out week is refused.

### Extend the release calendar (OMNI-190)

The calendar records when each period was really released. CI re-drafts it
from committed source copies and signs it; an unsigned calendar refuses every
build.

```bash
python scripts/draft_release_calendar.py urls --sources DIR --last YYYY-MM-DD
# download each printed URL into DIR (curl -sSL -o DIR/<name> '<url>'), run again for the CSVs
python scripts/draft_release_calendar.py save --sources DIR --last YYYY-MM-DD
python scripts/draft_release_calendar.py draft --sources scripts/data/release_calendar_sources --last YYYY-MM-DD
python scripts/draft_release_calendar.py sign
```

Commit the result through a PR. Keep the raw downloads out of git (bucket).
`save` replaces every CSV value with `x`, because the spot prices are licensed.

## Prediction error

How wrong a predictor is, week by week, and its skill against climatology
(1 − MAE(model) / MAE(climatology); above 0 beats climatology).

```bash
poetry run python scripts/prediction_error.py                    # autumn 2022
poetry run python scripts/prediction_error.py --from 2022-06-01 --to 2023-01-01
poetry run python scripts/prediction_error.py --scenario supply_shock --seed 7
poetry run python scripts/score_capture.py                       # append to the error series
poetry run python scripts/score_capture.py --trace PATH --from 2022-08-01
```

- The question: when California's price for a week first became known, what
  is next week's price? The predictor never sees a value before its `known_at`.
- Error is predicted minus actual, in $/gal. The summary gives bias, MAE, RMSE.
- Each week is asked when the contract's fixture asks it (`ask_after`: a day
  later for `ca_price_wholesale`, once the spot price is out; OMNI-239).
- Climatology is the latest price plus the change, 52 weeks back, from that week to the next.
- `prediction_error.py` asks `runtime/ca_price_persistence.py` (or the shipped
  stub); `--predictor PATH` names another. It runs in the sandbox, never in-process.
- The series scores the deployed twin: the predictor of `--contract` (default
  `contracts.default`) if it forecasts, else of `ca_price_wholesale`. Its source
  is the one merged on the VCS base branch with real adapters, else the one
  built here, else the contract's stub. Each row names its contract; the
  report line says where the source came from (OMNI-230).
- The error series scores each week once per predictor version. A revised
  actual adds a new row; it never overwrites. `main.py --loop --loop-trigger
  model-error` acts on the series (OMNI-197).

## The Phase B demo (OMNI-199)

One command shows the trigger at work, with no credentials, network or LLM:

```bash
poetry run python scripts/phase_b_demo.py                                # shock, then a quiet market
poetry run python scripts/phase_b_demo.py --model-error-mae-budget 0.30  # a looser budget
poetry run python scripts/phase_b_demo.py --cycle                        # also run the cycle (stub proposer, Ray)
```

- It replays a seeded `supply_shock`, then a quiet `national_move`, one week at
  a time, scores the live predictor in the sandbox and ticks the `--loop`
  trigger (`sis.loop.run_loop`) on the series so far.
- With the defaults the shock breaches the error budget in two windows that
  share no week, pages and starts one error-budget cycle; the quiet market
  starts none. The skill trigger stays silent (scenarios have no earlier years).
- The scenario only starts the cycle; the candidate is judged on held-out
  history and promoted only after a human merge (D4).
- Exit 0 when the shock started a cycle and the quiet market none;
  `tests/test_phase_b_demo.py` pins that for the fixed seed.

## The Phase C demo (OMNI-317)

One command shows the stochastic gates at work, with no credentials, network,
LLM or file in `specs/`:

```bash
poetry run python scripts/phase_c_demo.py            # the default seed
poetry run python scripts/phase_c_demo.py --seed 7   # another history and other samples
```

- It writes a seeded synthetic stochastic contract to a temporary folder: 30
  held-out questions whose outcome is the week's level plus a standard normal
  draw, a persistence baseline one week behind, and an invariant on the
  samples.
- Three candidates go through `gauntlet.validate` in the subprocess sandbox:
  a calibrated model is accepted, an always-climatology one is rejected for
  no skill, an over-confident one is rejected as miscalibrated.
- The candidates draw from their seed alone: the gauntlet gives every
  question its own seeds (`backtest.episode_seeds`), so the draws are
  independent across questions.
- Exit 0 when each candidate gets the verdict it demonstrates;
  `tests/test_phase_c_demo.py` pins that for the default seed. The
  calibration band is two standard errors, so a rare seed rejects even the
  calibrated model.

## Weeks the twin can't explain (OMNI-322)

The first step of sensor discovery: a list of the weeks the live predictor
missed badly, and whether a known input moved with them. Offline: it reads the
episodic store, the earlier runs' logs and the two traces, and calls nothing.

```bash
poetry run python -m sis.discovery worklist --contract ca_price_wholesale
```

- A week is listed when its absolute error is above the contract's shock
  threshold, fitted on the training split only, or when the futility stop has
  fired and it is one of the stop's worst weeks.
- It is *explained* when the refinery-outage flag is set in the week forecast
  or an input series moved past its own training-split threshold; otherwise
  it is *unexplained*, the input still to find. The LA and San Francisco
  retail prices are parts of the California average and never explain it.
- New weeks are appended to `runtime/discovery/worklist.jsonl` (gitignored);
  re-running adds nothing. No licensed series is used or written.

## Finding and approving new sources (OMNI-323)

The second step: a model researches the unexplained weeks and files one
proposal in Jira (`discovery.proposal_project`, TES by default) with candidate
sources, a licence pre-scan for each and a licence checklist.

```bash
poetry run python -m sis.research run --contract ca_price_wholesale
```

- It runs only for unexplained weeks it has not researched yet
  (`runtime/discovery/researched.jsonl`), so a second run on the same
  worklist spends nothing. It needs `ANTHROPIC_API_KEY` (search) and the
  Atlassian secrets.
- Only a serious enough change pays for a search: a week's miss must be at
  least `discovery.research_min_ratio` times its shock threshold, or the
  futility stop named the week. A week whose runs got no usable answer
  `discovery.research_max_tries` times is not paid for again.
- Spend: at most `discovery.research_spend_usd` ($5.00) per run, or what the
  hard cap has left if less, model and searches together, reserved under the loop's hard cap before any call.
- It reads documentation and licence pages only; data files are refused.
- A source already proposed gets a comment with the new weeks, not a new issue.

**Approving a source is a human act, done in git.** Read the licence, save the
page as you read it, and add an entry to `specs/sensor_sources.json` in a PR:

```bash
poetry run python -m sis.sensor_sources digest saved-licence.html   # licence_sha256
poetry run python -m sis.sensor_sources list
```

An entry names the source id from the proposal, its publisher, the `hosts`
its data may come from, `licence_url`, `licence_sha256`, `approved_on`,
`approver` and `class` (`public`, or `private` for model-only data kept under
`specs/<name>/private/`). Nothing reads a discovered source that is not in the
file, or one whose licence page no longer hashes to the approved text: that
source is refused and you are paged. Ticking the boxes in Jira records your
reading; it approves nothing by itself.

## Ranking approved sources per week (OMNI-324)

The third step: the scout captures each approved source that has an adapter
and ranks its series against each unexplained week.

```bash
poetry run python -m sis.scout run --contract ca_price_wholesale
```

- A source needs an adapter in `sis.scout.ADAPTERS` (the pages to fetch, how
  to read them, when each period is published). An approved source without
  one is skipped with a log line. Every fetch goes through the licence gate,
  every value through the sensor door, into
  `runtime/sensor_traces/discovered/<source>.jsonl`.
- Each series that moved past its own training-split threshold is tagged
  **warns ahead** (it moved into the week, by values known then) or
  **explains after the fact** (it moved only over the week forecast). The
  two are listed apart; a late publication is never "warns ahead".
- Score: moved, plus or minus half for direction (whether the move fits the
  target's own move over the week forecast, by the training split's
  correlation), minus the share of training weeks it moved alone. Ties break
  by name. The target's move comes from `runtime/sensor_traces/eia.jsonl`;
  when it is missing, unreadable or the target is licensed, the direction is
  0 and the report says why.
- Output: `runtime/discovery/candidates.jsonl` and a report of names, tags
  and scores, never a value. Fetches are capped by
  `discovery.scout_max_fetches` and `discovery.scout_max_fetches_per_source`.
  A failing source is a skip; nothing is adopted here.

Adopting a ranked series as a model input is the next step
(`python -m sis.adoption`, OMNI-325): it stages the series as a new column of
the contract's fixture for your review. The weekly AWS run does this after the
scout when it runs with `--discovery` (OMNI-349). A candidate model can be
judged on the staged column before you promote it (`python -m sis.staged_exam`,
OMNI-350), and a cycle on the contract does it by itself (OMNI-367). See `docs/SENSOR_ADOPTION.md`.

## Text sources to dated flags (OMNI-326)

Causes reported only in words (an unplanned outage, a pipeline break, a
wildfire, a new tax) become weekly 0/1 flags the scout can rank.

```bash
poetry run python -m sis.text_signals run --contract ca_price_wholesale
```

- Only approved sources with a text adapter in
  `sis.text_signals.TEXT_ADAPTERS` are read; none is written yet.
- The model sees each document escaped and quoted as data, with no tools, and
  answers in the contract's fixed schema (`SCHEMAS`: kinds, regions; contracts
  judged on one fixture share it, so `ca_price_wholesale_dist` works too). Code
  keeps an event only if its quote is word for word in the document, names
  the kind's keywords and does not read as an instruction, and its date is
  not after the publication.
- A flag is known at the publication of the first document that reported it;
  it is written to `runtime/sensor_traces/text/<source>.jsonl` and never
  lowered by a later run. No document text is stored, only links and digests
  (`runtime/discovery/text_seen.jsonl`, so nothing is paid for twice).
- A failed model call ends its source for this run and the next source goes on.
  What was already read is kept, also when the run is stopped by its time limit;
  the rest is read next time. The report names the source, and the command
  exits 1.
- Spend: `discovery.text_spend_usd` per run, reserved under the hard cap;
  documents capped by `discovery.text_max_documents`.

## Scenarios

Seeded, reproducible stress inputs (OMNI-34). They can reject a candidate,
never promote one (D4).

```python
from sis import scenarios
generated = scenarios.generate("supply_shock", seed=7,
                               data_events=("missing_week", "republished", "withdrawn"))
sensor = generated.sensor()
```

Kinds: `supply_shock`, `outage`, `national_move`, `demand_shock`.
`stress=True` allows magnitudes beyond what the real series have shown.
`specs/scenarios.py` is the pinned copy the gauntlet uses; `runtime/scenarios.py`
is the loop's working copy and judges nothing.

## Reading the trace from code

```python
from datetime import datetime, timezone
from sis.adapters import make_sensor
from sis.ports import TimeAxis

sensor = make_sensor("real")          # no download
readings = sensor.read(datetime(2026, 10, 1, tzinfo=timezone.utc),
                       datetime(2026, 10, 8, tzinfo=timezone.utc), by=TimeAxis.KNOWN)
```

- Windows are `[start, end)` with timezones. `EVENT` = the period described,
  `KNOWN` = when it became available.
- A read returns every revision. `absent()` returns periods EIA stated no value
  for, including withdrawn ones.
- What a model may see at time `t` is `sis.replay.as_of(readings, absent, t)`:
  per period, the latest vintage known by `t`, minus withdrawals.

## Times

- `event_time` is EIA's period date at midnight New York time. Stocks are weeks
  ending Friday; retail prices are Monday dates; a month is its last day.
- A first capture backfills history marked `reconstructed: true`, with
  `known_at` estimated: Thursday 17:00 ET for stocks, Wednesday 17:00 ET for
  retail, spot prices the first Thursday at least three days later at 17:00 ET.
- Irregular delays can make an estimate too early (week ending 2022-06-17 came
  out 2022-06-29). The release calendar is what fixtures trust, not these estimates.
- After the first capture, a new or changed value is stamped with the fetch
  that saw it (`reconstructed: false`).

## When something goes wrong

- **Capture refused because its time is not after the last capture:** check the
  machine's clock against the last capture's `fetched_at`. Fix the clock and retry.
- **"the trace's hash chain breaks at capture X":** a line in or before that
  capture was edited, deleted or moved after it was written. Restore as below.
- **"is not chained, and the one before it is":** a release from before
  OMNI-192 captured into a chained trace. Restore the version before that
  capture, then capture with the current release. Never capture with an older one.
- **Trace refused on read** (cut-off line, bad JSON, inconsistent block): there
  is no automatic repair.
  1. Stop captures and keep a byte-for-byte copy.
  2. Restore the previous version from the bucket (S3 versioning keeps every write):
     ```bash
     aws s3api list-object-versions --bucket sis-first-run-artifacts-<account-id> --prefix traces/eia.jsonl
     aws s3api get-object --bucket sis-first-run-artifacts-<account-id> --key traces/eia.jsonl --version-id <VersionId> eia-restored.jsonl
     ```
  3. Check it reads back through `sis.sensor_trace.read_back()` before using it.
  4. A fresh backfill is the last resort: it loses every revision seen so far.

Code: `sis/sensor_trace.py`, `EIASensor` in `sis/adapters_real.py`,
`scripts/capture_sensor.py`, `sis/events.py`, `sis/error_series.py`.
