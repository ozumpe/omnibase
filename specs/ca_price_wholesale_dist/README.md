# `ca_price_wholesale_dist`: the first stochastic contract (OMNI-316)

Phase C's first contract (docs/OMNITRACK_VISION.md §3 E2), designed by Olaf on
2026-12-19: `ca_price_wholesale`'s question, answered with a distribution. The
deterministic contract stays as the control.

- **Question and held-out weeks:** the same as `ca_price_wholesale`, read from
  `specs/ca_price_wholesale/private.json` (354 private weeks) and its
  `training.json`. Nothing licensed is in this folder.
- **Answer:** `predict_next_week(state, seed)` returns one sample; the gauntlet
  draws 32, each held-out week with its own seeds (OMNI-334).
- **Skill:** mean CRPS at least 10% below `persistence_samples` (the latest
  price plus each of up to 52 trailing weekly changes in the state the model is
  shown), so noise added to persistence does not pass.
- **Calibration:** coverage of the 50% and 90% intervals within three standard
  errors (z = 3): the weeks are autocorrelated.
- **Shocks:** a held-out week that moved more than the training split's 90th
  percentile weekly move ($0.121) is a shock; it weighs 3 when `shock_context`
  says a known input moved strictly past its cutoff (LA spot five-day mean by
  more than $0.15, US retail by more than $0.08, or PADD 5 stocks down more
  than 3%), otherwise 1 and counted as likely missing input (OMNI-320). The
  OMNI-227 refinery-outage flag is training-only context and is not read by
  this gate.
- **Refute-only checks (D4):** `plausible_prices` (every sample in $0.50 to
  $15.00), and the `supply_shock` scenario bound: after the LA spot price
  jumps, the median forecast must rise. A wider interval after a shock is left
  for a second version.
- **Holdout budget:** 25 judgements, its own (the budget is per contract).
- **Stub:** `runtime/candidates/ca_price_wholesale_dist.py`, the
  `ca_price_wholesale` stub's forecast plus Student-t noise scaled from the
  public training split's weekly persistence errors (`training.json`).

To see the contract judge the stub on the real held-out weeks (needs the
private fixtures; it spends no holdout budget, which only the loop counts):

```bash
poetry run python -c "import pathlib; from sis import gauntlet; \
from sis.contract import CA_PRICE_WHOLESALE_DIST as c; \
print(gauntlet.validate(pathlib.Path(c.stub_candidate_path).read_text(), contract=c).reason)"
```
