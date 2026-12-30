"""Contract-local law and baseline for ``wc_gasoline_stocks`` (OMNI-360).

Total gasoline stocks on the West Coast (PADD 5) four weeks ahead, answered
with 32 seeded samples and scored by CRPS. **Runs in the harness**, beside the
backtest replay and the invariant gate, so this is standard library only and
imports nothing from ``sis/``.

POLICY-FORBIDDEN (``specs/`` is in ``sis.policy.GUARDRAIL_DIRS``).

- ``persistence_samples``, the skill baseline: the latest stocks plus every
  four-week change in the year ``state["readings"]`` shows. A forecast must
  carry real signal to beat it: noise added to "no change" is what it is.
- ``plausible_stocks``, the invariant: every sample is an amount the West
  Coast's tanks could hold. It only refutes (D4).
"""

import datetime
import math
from typing import Any

STOCKS = "PET.WGTSTP51.W"
# The plausible range as the EIA sensor declares it (thousand barrels).
LOW, HIGH = 10_000.0, 60_000.0
HORIZON = datetime.timedelta(weeks=4)


def _stocks(state: dict[str, Any]) -> dict[datetime.date, float]:
    """The latest vintage of each week's stocks in *state*."""
    held: dict[datetime.date, tuple[datetime.datetime, float]] = {}
    for r in state["readings"]:
        if r.get("series") != STOCKS:
            continue
        raw = r.get("value")
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
            continue
        day = datetime.datetime.fromisoformat(str(r["event_time"])).date()
        known = datetime.datetime.fromisoformat(str(r["known_at"]))
        if day not in held or known >= held[day][0]:
            held[day] = (known, float(raw))
    return {day: value for day, (_, value) in held.items()}


def persistence_samples(state: dict[str, Any]) -> list[float]:
    """The baseline: the latest stocks plus each four-week change shown before it.

    The latest stocks alone when no two weeks shown are four weeks apart.
    """
    stocks = _stocks(state)
    if not stocks:
        raise ValueError("no West Coast stocks are known yet")
    latest = stocks[max(stocks)]
    changes = [stocks[day] - stocks[day - HORIZON]
               for day in sorted(stocks) if day - HORIZON in stocks]
    return [latest + change for change in changes] or [latest]


def plausible_stocks(args: tuple[Any, ...], samples: list[float]) -> bool:
    """Every sampled forecast is a finite amount in the plausible range."""
    del args
    return bool(samples) and all(
        isinstance(s, int | float) and not isinstance(s, bool)
        and math.isfinite(s) and LOW <= s <= HIGH for s in samples)
