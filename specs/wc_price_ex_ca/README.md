# `wc_price_ex_ca`: the pump price on the West Coast outside California (OMNI-364)

A modelled actor of Phase D (docs/OMNITRACK_VISION.md §4), in the style of
`ca_price_wholesale_dist`, on public data only.

- **Question:** when a Monday's average price of regular gasoline on the West
  Coast outside California (`PET.EMM_EPMR_PTE_R5XCA_DPG.W`, $/gal) becomes
  known, what will next Monday's be?
- **What the model is shown:** a year of that price, of California's and the
  United States' retail prices, and of West Coast gasoline stocks and refinery
  utilisation. All are EIA's own public data, so the episodes are in git. The
  licensed Los Angeles spot price is left out.
- **Held-out weeks:** from 6 January 2020. `FIXTURE.md` lists them; it arrives
  with the promotion. The contract is registered once both the held-out weeks
  and `training.json` are promoted, since its shock threshold is fitted on the
  split.
- **Answer:** `predict_next_week(state, seed)` returns one sample; the gauntlet
  draws 32.
- **Skill:** mean CRPS at least 10% below `persistence_samples` (the latest
  price plus each weekly change of the year shown), confirmed by a 95% interval.
- **Calibration:** coverage of the 50% and 90% intervals within three standard
  errors.
- **Shocks:** a week that moved more than the training split's 90th percentile
  weekly move weighs 3 when `shock_context` says a known input moved: California
  by more than $0.11, the United States by more than $0.08, or stocks down more
  than 3%. Otherwise it weighs 1 and counts as likely missing input.
- **Refute-only check (D4):** `plausible_prices`, every sample between $0.50 and
  $15.00.
- **Holdout budget:** 25 judgements, its own.
- **Acting on its error** (`sis/modelled_actors.py`): a mean absolute error above
  $0.07 a gallon, or no skill against climatology, for as long as
  `model_error.breach_weeks` says.
- **Stub:** `runtime/candidates/wc_price_ex_ca.py`, last week's changes carried
  on in part, with a spread that follows the year's usual weekly move.

## Weeks already looked at

The choice of this actor looked at 2010 to 2019: a simple model trained on 2010
to 2015 had a 47% lower error than "no change" on 2016 to 2019 (95% range 37% to
56%). Pump prices follow through slowly, so part of that is easy to get. The
stub, the cutoffs and the error budget are fitted on 2011 to 2019. The training
split starts in December 2018, inside those years.

**The held-out weeks were used once**, on 2026-12-30, to check that this
contract tells models apart: 355 drafted weeks from 6 January 2020 to 26 October
2026. The stub passed every gate. The stub without its expected change failed on
skill, and a copy with too narrow a spread was over-confident. No known input
explained 41 shock weeks. Nothing was tuned on that result. It is no loop
judgement and does not count against the holdout budget.

## Judging the stub

```bash
poetry run python -c "import pathlib; from sis import gauntlet; \
from sis.contract import WC_PRICE_EX_CA as c; \
print(gauntlet.validate(pathlib.Path(c.stub_candidate_path).read_text(), contract=c).reason)"
```

It spends no holdout budget, which only the loop counts.
