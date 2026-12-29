"""sis.budget_share — which modelled actor's work runs next, and what it may spend (OMNI-358).

Pure. One loop works for several modelled actors under the one global spend
cap (D11). Each has a declared share (``ModelledActor.share``) of what the cap
had left when the run started. :func:`grant` picks the next cycle's actor:

- **While a sibling also has work**, an actor may reserve no more than what is
  left of its own share, whatever the order the work arrives in.
- **Alone with work**, it may use everything left under the cap: a quiet
  actor's share is never held back from a busy one.
- An actor whose next cycle does not fit waits. If that is so for every actor
  with work, :func:`grant` returns None and the run is over: what is left of
  each share is too little for a cycle.

An error budget that is breached goes before a decayed skill, and that before
anything else; among equals, the actor with fewer cycles in this run.

This only ever lowers what a cycle reserves. The hard cap stays the CEO's
(``sis/brakes.py``), global and checked again at the reservation.

FORBIDDEN (``sis.policy.GUARDRAIL_PATHS``): it decides what each actor spends.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# Kept back from every allowance: the ledger reports spend rounded to a millionth
# of a dollar, and a cycle granted the whole rest must not be refused for that.
_ROUNDING_USD = 1e-6


@dataclass(frozen=True)
class Asking:
    """An actor with work, and what its next cycle needs."""

    name: str
    trigger: str        # what started the work, as loop.Work.trigger names it
    cycles: int         # how many cycles it had in this run
    least_usd: float    # the least its next cycle can be run with


@dataclass(frozen=True)
class Grant:
    """The actor whose cycle runs next, and the most that cycle may spend."""

    name: str
    allowance_usd: float


def portions(shares: Mapping[str, float]) -> dict[str, float]:
    """Each actor's part of the whole, from the declared *shares*. Sums to 1."""
    if not shares or not all(math.isfinite(s) and s > 0 for s in shares.values()):
        raise ValueError("every budget share must be a finite number above 0")
    total = math.fsum(shares.values())
    return {name: share / total for name, share in shares.items()}


def allowance(name: str, *, shares: Mapping[str, float], spent: Mapping[str, float],
              pool_usd: float, left_usd: float, contested: bool) -> float:
    """The most *name* may reserve now, never below 0.

    *pool_usd* is what the cap had left when the run started, *spent* what each
    actor has used of it since, and *left_usd* what the cap has left now.
    *contested* says that a sibling has work too.
    """
    most = left_usd
    if contested:
        most = min(most, portions(shares)[name] * pool_usd - spent.get(name, 0.0))
    return max(0.0, most - _ROUNDING_USD) if math.isfinite(most) else 0.0


def urgency(trigger: str) -> int:
    """How soon work that *trigger* started is due: lower goes first."""
    named = trigger.split("+")
    return 0 if "error_budget" in named else 1 if "skill_decay" in named else 2


def grant(asking: Sequence[Asking], *, shares: Mapping[str, float],
          spent: Mapping[str, float], pool_usd: float, left_usd: float) -> Grant | None:
    """The next cycle, or None when no actor in *asking* can run one.

    *asking* is every actor with work it could still afford under the cap, in
    the order they are declared. One the cap can no longer cover holds nothing
    back: what is left only shrinks.
    """
    for one in sorted(asking, key=lambda a: (urgency(a.trigger), a.cycles)):
        most = allowance(one.name, shares=shares, spent=spent, pool_usd=pool_usd,
                         left_usd=left_usd, contested=len(asking) > 1)
        if one.least_usd <= most:
            return Grant(one.name, most)
    return None


__all__ = ["Asking", "Grant", "allowance", "grant", "portions", "urgency"]
