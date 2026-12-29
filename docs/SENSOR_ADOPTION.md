# Sensor adoption (OMNI-325): design, built

Built so far (`sis/fixture_columns.py`, `sis/adoption.py` and `sis/pretest.py`,
all FORBIDDEN):
- Story 1: the column step and its check (`sis/fixture_columns.py`), and the
  budget carried over through `holdout_lineage.json` beside the fixture
  (`sis/holdout.py`). Contracts judged on one fixture (`ca_price_wholesale`
  and `ca_price_wholesale_dist`) share it; it counts only for the held-out
  weeks it names, so a rotation starts fresh.
- Story 2: `python -m sis.adoption stage --contract NAME` picks a candidate,
  adds it to the fixture (and the training split unless the source is
  private or licensed), checks the whole change and stages it; a human
  promotes it with `python -m sis.contract_author promote`. `reject` and
  `adopted` record the outcome in `runtime/discovery/adoptions.jsonl`, keyed
  by the held-out weeks, so a rejected series is not tried again on them.
- Story 3: `policy.sensor_adoption` (host-only, default `human`). With
  `auto_new_approved`, `settle` promotes the column itself once a model has
  passed on it from staging (OMNI-367), after checking the staged files again
  against the live contract, the approved file and the captured trace, and pages. `python -m sis.adoption settle --contract NAME`
  reads the holdout judgements on the column's fixture. A model that passed
  and was merged records the series as adopted. A candidate the backtest gate
  refused records it as rejected; a fault, a review or a declined PR decides
  nothing. A rejection restores the
  contract from the copy kept at staging (refused unless it is exactly the
  live contract less the column), keeping the spent judgements in the
  lineage. In `human` the revert is staged for you to promote. No second
  column is staged until the first is settled.

- Story 4: the `pretest` gate (`sis/pretest.py`) screens a candidate on the
  training split's last 8 weeks, which the proposer is not shown, before a
  held-out judgement is spent. It does not screen a stochastic contract
  (`ca_price_wholesale_dist`), nor `ca_price_wholesale` today:
  its held-out fixture shows the licensed LA spot price, which the split
  lacks, so the tail could not judge a model that reads it. The same goes
  for a private sensor column.
- Story 5: `tests/test_adoption_end_to_end.py` plants a driver and a decoy
  in synthetic data; the decoy is promoted first, loses its judgement in the
  real backtest gate and comes out; the driver is adopted and stays; the two
  verdicts use two judgements of one shared budget. The scout's ranking is
  tested on its own (`tests/test_scout.py`), so this test starts from its
  candidates.

- Judging from staging (step 4, OMNI-350, `sis/staged_exam.py`): a candidate
  can be judged on the staged column while `specs/` stays as it is. See
  "Judging a column before it is promoted" below.

- The loop does it by itself (OMNI-367, `sis/staged_cycle.py`): see "What a
  cycle does with a staged column" below.

One difference from the flow below: the AWS box is rebuilt from git and
the bucket each run, so an automatic write there would last one run. The box
therefore stages and judges, whatever the setting says; you promote from your
own machine.

## What a cycle does with a staged column (OMNI-367)

- **It tries the column.** While a column staged for the contract has no
  verdict, a cycle proposes a model on the contract with the column in. The
  prompt names the series, and shows it in the training split unless the source
  is private. `sis.staged_exam` gives the verdict, as described in the next
  section.
- **Only the contract it was staged for judges it.** Another contract on the
  same fixture waits until it is settled; the loop names it when it starts.
- **What starts it.** Any cycle on the contract. With the model-error trigger,
  a waiting column also starts one cycle per process without a breach, so a
  weekly run spends up to one proposal on it, inside the run's budget. That
  cycle is not a retrain: the futility stop does not count it, and a breach
  that led to it still gets its retrain, unless a model passed.
- **Checked before the spend:** the staged change, the source's approval and the
  holdout budget. What fails there is said in the log, and the cycle is an
  ordinary one.
- **Brakes.** The proposal is reserved, saved and charged like any other. A run
  killed on the way leaves the reservation counted and the column staged. A pass
  counts as an accepted improvement, a loss as a failure.
- **Nothing is built.** No Confluence page, story, branch or PR; the record is
  the episodic row, the ledger and the page. A loss files a bug.
- **A candidate that never names the series is not judged**, since its result
  would say nothing about the column. After three candidates that left the
  column undecided, cycles leave it to you.
- **The held model comes first.** Once you have promoted the column, the next
  cycle takes the model that passed as its candidate, for no proposal cost. It
  goes through the gauntlet, the review and QA (only the review's cost is reserved), must beat the merged model, and
  ends in a normal PR. If that turns it down, cycles are ordinary again.

## Judging a column before it is promoted (OMNI-350)

```bash
poetry run python -m sis.staged_exam judge --contract ca_price_wholesale \
  --digest <staged digest> --candidate <module.py>
```

It runs every gate of the contract on the module, with the staged column in
the fixture. Without `--incumbent FILE` the merged model to beat is the
contract's module in your checkout; `--nothing-merged` says there is none.

- **Checked first:** exactly one new column, from a source still approved
  under the same licence, and the values the captured trace gives. Two
  columns, a changed old value, another digest or an unapproved source is
  refused, and no judgement is spent.
- **Judged on a copy:** the checked text is copied out of the staging area,
  which the loop may write to, and only the copy is judged.
- **Passed:** the column stays staged and you are paged to promote it. The
  model waits in `runtime/discovery/adoption_models/<digest>.py`. No branch or
  PR is opened, so it cannot be merged ahead of the column it reads. Once the
  column is in `specs/`, `settle` records the series as adopted, and judging
  the same model again there uses no further judgement.
- **Failed the held-out weeks:** the series is recorded as rejected for these
  weeks and the staged change is dropped. `specs/` was never touched, so there
  is nothing to revert.
- **Any other result** (a broken sandbox, a type error) decides nothing about
  the column, and it stays staged.
- **Budget:** each judgement counts against the contract's holdout budget,
  also after its column is dropped. A spent budget refuses the judgement.

If the command is cut short, `python -m sis.adoption settle` finishes from the
episodic record.

## In the weekly AWS run (OMNI-349)

With `--discovery`, after the scout and inside `--discovery-minutes`, the run
calls `sis.adoption settle` and then `stage` for its contract, always in mode
`human`. Nothing on the box writes `specs/`, pushes or merges.

A column staged one week is judged by the loop of the next week's run
(OMNI-367): the staged change, the ledger and the held models are fetched before
the loop and written back after it, however it ended. If they can't be fetched,
no column is judged that run, and the bucket's copy stays as it is.

- The staged change goes to the private bucket under `discovery/staging/`, in
  a folder named for the fixture's contract (`ca_price_wholesale`, also for a
  run of `ca_price_wholesale_dist`). The ledger and the kept copies travel
  under `discovery/state/`.
- A newly staged column, or a newly staged removal of one that lost its
  judgement, pages you once with the contract, source, series, tag, score and
  digest, never a value.
- While a column waits for your review, for its release or for its verdict,
  later runs stage nothing over it and say so in one log line. A column built
  for other held-out weeks (after a rotation) no longer waits.
- With no approved source or no candidate, each command prints one line and
  changes nothing. That is the case today: `specs/sensor_sources.json` and
  `sis.scout.ADAPTERS` are both empty.

### Reviewing a change the AWS run staged

On your own machine, in a clean checkout of `develop`, while no run is
active. The staged episodes hold licensed values: keep them out of commits,
PRs and pastes.

1. Fetch it. `$BUCKET` is the artifacts bucket, `$TAG` the release the run used.
   Fetch `MANIFEST.json` first and only the files it lists (the S3 prefix is
   additive, so older pre-rotation episode files may still sit beside it).

   ```bash
   name=ca_price_wholesale
   git diff --stat "$TAG" -- "specs/$name"      # must print nothing
   rm -rf "runtime/contract_staging/$name"
   aws s3 cp "s3://$BUCKET/discovery/staging/$name/MANIFEST.json" \
     "runtime/contract_staging/$name/MANIFEST.json"
   jq -r '.files | keys[]' "runtime/contract_staging/$name/MANIFEST.json" | while read -r f; do
     aws s3 cp "s3://$BUCKET/discovery/staging/$name/$f" "runtime/contract_staging/$name/$f"
   done
   ```

   If the diff prints a file because the exam changed on the **same** held-out
   weeks, don't promote it: decline it (below). If the diff is a holdout
   rotation to new weeks, skip declining — the next run on the rotated release
   replaces the stale staging on its own without banning the series on the new
   weeks.
2. Review it, comparing the digest with the one in the page. The `diff` shows
   licensed values on your screen, and needs your copy of `specs/$name/private/`.

   ```bash
   poetry run python -m sis.contract_author review "$name"
   diff -r "specs/$name" "runtime/contract_staging/$name" | less
   ```
3. Promote it with that digest, then open a PR with the tracked files that
   changed: `private.json`, `training.json` and `holdout_lineage.json`.

   ```bash
   poetry run python -m sis.contract_author promote "$name" --digest <digest> --reason "..."
   git add "specs/$name/private.json" "specs/$name/training.json" "specs/$name/holdout_lineage.json"
   ```
4. Upload the private episodes **when the release that carries the PR is
   tagged, before the next run**. A box on the older tag checks them against
   its own `private.json` and ends before any spend if they are newer.

   ```bash
   aws s3 sync "specs/$name/private/" "s3://$BUCKET/specs/$name/private/"
   ```

**To decline a column**, record it, so that later runs may stage another one:

```bash
aws s3 cp "s3://$BUCKET/discovery/state/adoptions.jsonl" runtime/discovery/adoptions.jsonl
poetry run python -m sis.adoption reject --contract <contract in the page> \
  --source <source> --series <series> --reason "..."
aws s3 cp runtime/discovery/adoptions.jsonl "s3://$BUCKET/discovery/state/adoptions.jsonl"
```

The first copy replaces your local ledger.

Sensor discovery 4. Steps 1 to 3 and 5 (OMNI-322, 323, 324, 326) find weeks
the twin can't explain, propose sources, check their licences, capture them
and rank their series. This note covers the last step: how a ranked series
becomes an input of the merged model. It needs your review before anything
is built, because it changes what may write the exam.

## Questions only you can answer

1. **What may the first automatic write to `specs/` do?** Proposed: in mode
   `auto_new_approved`, add exactly one input column, from a source in
   `specs/sensor_sources.json`, to the training split and the held-out
   fixture, with the held-out weeks and every existing column byte-identical
   (checked by FORBIDDEN code). Nothing else: no change to an existing input,
   no new weeks, no contract rule. **Decided (you, 2026-12-24): one new input
   column, as proposed; it may later depend on the use case and sensor.**
2. **After a failed judgement**, should the loop remove the column again
   itself, or leave that to you? **Decided (you, 2026-12-24): the loop removes
   it.**
3. **Holdout budget:** may a column change keep the fixture's remaining
   judgements (proposed below), rather than start a fresh budget? Today
   `sis/holdout.py` keys the budget by the fixture's file digest, so as built
   a column change would start a fresh one. **Decided (you, 2026-12-24):
   carry it over, with the concern that the model gets enough tuning: tuning
   on the training split is free, and a training-split pre-check (story 4)
   must pass before a held-out judgement is spent.** A contract with no
   judgements left still needs a rotation (`build_fixture.py --rotate`)
   before an adopted sensor can be judged: carrying over zero gives zero.

## The problem

The gauntlet judges a forecast on the contract's held-out fixture under
`specs/<contract>/` (private for `ca_price_wholesale`). That fixture shows
each episode only the series the contract declares. A model that reads a new
series cannot be judged on it until the fixture also carries that series,
with each value's `known_at`, so that no episode shows a value before it was
published. Rebuilding the fixture writes `specs/`, and today only the
human-approved promote path may do that (`sis/contract_author.py`). A signed
re-draft (OMNI-215) shows the approved series only, so it never adds one.

## Proposed flow

1. **Pick.** From `runtime/discovery/candidates.jsonl`, take the best "warns
   ahead" series for the contract, else the best "explains after the fact".
   Only sources in `specs/sensor_sources.json` qualify; a series tried and
   rejected for the same contract and weeks is skipped (episodic record, as
   OMNI-189 does for proposals).
2. **Stage a contract change.** A new contract version names the series as
   an input, its class (public or private, from the approved source), and the
   trace it comes from. The fixture builder builds the training split and
   the held-out fixture with the extra series into `runtime/contract_staging/`
   (never `specs/` directly). The held-out *weeks* do not change: only a
   column is added, so the exam stays the same questions. A private series
   (a licensed one) goes only into the gitignored `specs/<contract>/private/`
   files, never into the git-tracked `training.json`: FORBIDDEN code refuses
   it, as the fixture builder already refuses the LA spot price (OMNI-187).
3. **Gate the staged change.** Before any model is judged, a check confirms
   that the staged fixture differs from the current one only by the new
   series, that every new value passes the sensor door and the replay rule,
   and that the old columns are byte-identical. This check is FORBIDDEN code,
   next to the fixture builder.
4. **Judge from staging, then write `specs/`.** The candidate is judged
   against the staged fixture in `runtime/contract_staging/`, so a crash or a
   SIGTERM mid-judgement leaves `specs/` untouched (the AWS box can't write
   `specs/` at all). Only a pass writes it. In mode `human` (default) this is
   the existing promote step with a reviewed digest. In mode
   `auto_new_approved` the loop may do it itself, but only when the change is
   a new input from an approved source and step 3 passed. A change to an existing input, a source not in
   the approved file, or any other difference stops at promote in every
   mode. The adoption is recorded in the episodic store and announced through
   the Notifier.
5. **Retrain and judge.** The proposer gets the new series on the training
   split (workbench, docker only) and the candidate goes through the normal
   gauntlet: it must beat the baseline and the merged model (`BacktestSkill`,
   OMNI-237), and cut the count of unexplained shocks (OMNI-320's shock
   threshold).
6. **Keep or drop.** On a pass the model is promoted as any other (observed
   merge). On a fail the staged change is dropped (and, where `specs/` was
   already written, reverted by step 4 in reverse, same rules), and the series is recorded as rejected for those weeks. An adopted
   input resets the futility counter (OMNI-228).

## Holdout budget

The budget (D5) is per held-out fixture. Adding a column must **not** start a
fresh budget, or rebuilding the fixture would be a way to get unlimited
judgements on the same weeks. Proposal: the budget is keyed by the fixture's
held-out weeks and contract, not by its file digest, so a column change
inherits what is left.

## Mode key

`policy.sensor_adoption`: `human` (default) or `auto_new_approved`. Host-only,
like `policy.feature_promotion`: env or CLI, never `config.yml` or the loop.
An ephemeral AWS box has no earlier local config to compare with, so the
runner passes it on the command line each run.

## Proposed stories

1. Fixture builder: add one input series to a staged contract version, and
   the "only a new column" check (FORBIDDEN code). Holdout budget keyed by
   weeks.
2. Adoption step: pick a candidate, stage the change, write `specs/` through
   promote (mode `human` only), record tried-and-rejected.
3. Mode `auto_new_approved`: the narrow automatic `specs/` write, its
   episodic record and Notifier message, and revert on a failed judgement.
4. Training-split pre-check: a candidate must beat the merged model on a
   time-ordered split of the training weeks before any held-out judgement
   (FORBIDDEN gate code). The split's last weeks are a validation tail the
   proposer's workbench never sees, so the check is out of sample, not an
   in-sample sanity filter; with 56 training weeks it is a cheap screen, not
   a verdict, and only the held-out judgement promotes.
5. End-to-end test on synthetic data: a planted driver is found, adopted and
   beats the model; a decoy is rejected; one holdout judgement per verdict.
