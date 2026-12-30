"""sis.actor_log — the episodic log read per modelled actor (OMNI-358).

Pure: what each actor of :mod:`sis.modelled_actors` has cost, how its cycles
ended and how many held-out judgements it used, from the one log every cycle
is written to. A cycle belongs to the actor that declares its contract.
``python -m sis.admin actors`` prints it. Nothing decides by it.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import astuple, dataclass

from sis import futility
from sis.episodic import EpisodicEvent
from sis.modelled_actors import ModelledActor


@dataclass(frozen=True)
class Account:
    """One actor's part of the log."""

    actor: str
    spent_usd: float
    verdicts: Mapping[str, int]    # how many records ended in each outcome
    judgements: int                # held-out judgements used on the current fixtures

    def describe(self) -> str:
        ended = ", ".join(f"{n} {outcome}" for outcome, n in sorted(self.verdicts.items()))
        return (f"{self.actor}: spent ${self.spent_usd:.4f}, {self.judgements} held-out "
                f"judgement(s) used; {ended or 'no cycle recorded'}")


def accounts(events: Iterable[EpisodicEvent], actors: Sequence[ModelledActor],
             judgements: Mapping[str, int]) -> list[Account]:
    """One :class:`Account` per actor of *actors*.

    *judgements* is what each contract has used (:func:`sis.holdout.budget`).
    A record that is in *events* twice counts once: a box that kept its own
    log also fetches the copy it uploaded. The futility stop's own records are
    bookkeeping, not verdicts.
    """
    held = list({astuple(e): e for e in events if e.outcome not in futility.OUTCOMES}.values())
    return [Account(
        actor=actor.name,
        spent_usd=math.fsum(e.cost_usd for e in held if e.contract in actor.contracts),
        verdicts=dict(Counter(e.outcome for e in held if e.contract in actor.contracts)),
        judgements=sum(judgements.get(name, 0) for name in actor.contracts),
    ) for actor in actors]


__all__ = ["Account", "accounts"]
