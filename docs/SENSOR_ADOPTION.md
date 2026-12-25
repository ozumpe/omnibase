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
  `auto_new_approved`, `stage` also promotes the column itself, after
  checking the staged files again against the live contract, the
  approved file and the captured trace, and pages. `python -m sis.adoption settle --contract NAME`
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
  in synthetic data; the decoy is adopted first, loses its judgement in the
  real backtest gate and comes out; the driver is adopted and stays; the two
  verdicts use two judgements of one shared budget. The scout's ranking is
  tested on its own (`tests/test_scout.py`), so this test starts from its
  candidates.

Two differences from the flow below, both open for later:
- The column is written to `specs/` and then judged, rather than judged
  from staging (step 4): judging a staged fixture needs the gauntlet to read
  one, and your decision 2 (the loop removes a column that lost) covers the
  write that comes first.
- The AWS box is rebuilt from git and the bucket each run, so an automatic
  write there lasts one run. Nothing in the weekly run calls `sis.adoption`
  yet; that wiring (bucket copy of the private files, a commit for
  `private.json` and `training.json`) is a follow-up.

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
human-approved promote path may do that (`sis/contract_author.py`, OMNI-215).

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
