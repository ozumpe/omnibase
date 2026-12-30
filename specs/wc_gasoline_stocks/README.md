# `wc_gasoline_stocks`: West Coast gasoline stocks, four weeks ahead (OMNI-360)

The second modelled actor (docs/OMNITRACK_VISION.md §4, Phase D) and the first
contract with a horizon above one week.

- **Question:** when a week's total gasoline stocks on the West Coast
  (`PET.WGTSTP51.W`, thousand barrels) become known, what will they be four
  weeks later? Asked every week, so neighbouring questions share three weeks.
- **What the model is shown:** a year of the stocks, of the West Coast's
  refinery utilisation (`PET.W_NA_YUP_R50_PER.W`) and of California's retail
  price (`PET.EMM_EPMRR_PTE_SCA_DPG.W`). All three are EIA's own public data,
  so the episodes are in git. The licensed Los Angeles spot price is left out.
- **Held-out weeks:** from 3 January 2020. `FIXTURE.md` lists them and their
  sources; it arrives with the promotion. Until then the contract is not
  registered and the engine runs without it.
- **Answer:** `forecast(state, seed)` returns one sample; the gauntlet draws 32.
- **Skill:** mean CRPS at least 10% below `persistence_samples` (the latest
  stocks plus each four-week change of the year shown), confirmed by a 95%
  interval over blocks of 16 or more questions, since single questions overlap
  (`sis/scoring.py`).
- **Calibration:** coverage of the 50% and 90% intervals within three standard
  errors, counting overlapping questions as fewer (four weeks ahead: 2.75
  questions count as one).
- **Refute-only check (D4):** `plausible_stocks`, every sample between 10 and
  60 million barrels.
- **Holdout budget:** 25 judgements, its own. A changed horizon is a new exam:
  a new fixture and a new budget.
- **Acting on its error** (`sis/modelled_actors.py`): a mean absolute error
  above 1,500 thousand barrels, or no skill against climatology, for 12 weeks.
  A forecast is scored four weeks later than a price, so this reacts slowly.
- **Stub:** `runtime/candidates/wc_gasoline_stocks.py`, a linear model on the
  stocks' own year and the season.

## Weeks already looked at

The choice of this actor and of the four-week horizon looked at 2010 to 2019: a
linear model trained on 2010 to 2015 had a 23% lower error than "no change"
on 2016 to 2019 (95% range 9% to 35%). One, two, three, four and eight weeks
were tried on those same years, so the figure flatters the choice. The stub and
the error threshold are fitted on 2011 to 2019. No week from 2020 on was
looked at for any of these. The training split starts in December 2018, inside
those years.

**The held-out weeks were used once**, on 2026-12-30, to check that this
contract judges its stub: 356 drafted weeks from 3 January 2020 to 23 October
2026. The stub was calibrated and its mean CRPS cleared the 10% margin, but the
interval could not confirm it, so the verdict was inconclusive. "No change" plus
noise and a copy of the stub with too narrow a spread were both rejected as
over-confident. Nothing was tuned on that result. It is no loop judgement and
does not count against the holdout budget.

## Judging the stub

```bash
poetry run python -c "import pathlib; from sis import gauntlet; \
from sis.contract import WC_GASOLINE_STOCKS as c; \
print(gauntlet.validate(pathlib.Path(c.stub_candidate_path).read_text(), contract=c).reason)"
```

It spends no holdout budget, which only the loop counts.
