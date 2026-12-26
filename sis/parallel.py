"""sis.parallel — how one step works on several candidates (OMNI-212, OMNI-353).

Pure. A step of a feature contract may ask for several proposals at the same
time, each in a process of its own (:class:`sis.roles.Proposer`). Judging stays
one at a time, in the order they arrive, and stops at the first candidate that
passes, so N candidates look at the held-out weeks no more often than N steps
in a row would. :func:`sis.org.run_cycle` does the work; here is what it
decides by: how many proposals fit (:func:`plan`), when a step is over
(:func:`ends_step`), and which outcome stands for it (:func:`stands_for`).

FORBIDDEN (``sis.policy.GUARDRAIL_PATHS``): it divides the spend cap and
bounds the held-out judgements a step may use.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sis import episodic, verdict

# The ledger entry for the one review a step may pay for.
REVIEW = "review"

# A share is rounded down to this many dollars, so the shares and the review
# never add up to more than was left, whatever floating point does.
_CENT_FRACTION = 1e-4


@dataclass(frozen=True)
class Slots:
    """The reservations of a step with *width* proposals at once."""

    width: int
    proposal_usd: float   # the most one proposal may spend
    review_usd: float     # the most the step's review may cost

    def name(self, number: int) -> str:
        """The ledger entry of proposal *number*, counted from 1."""
        return f"candidate-{number}"

    def reservations(self) -> dict[str, float]:
        return {**{self.name(n): self.proposal_usd for n in range(1, self.width + 1)},
                REVIEW: self.review_usd}


def plan(wanted: int, *, available_usd: float, judgements_left: int | None,
         proposal_usd: float, least_usd: float, review_usd: float) -> Slots | None:
    """How many proposals to ask for at once, or None for one, as without this.

    At most *wanted*, and at most the held-out judgements left (None: the
    contract has no held-out episodes). Each gets an equal share of what is
    left after one review, up to *proposal_usd*. While a share is below
    *least_usd*, too little for a proposal worth having, there is one fewer.
    """
    width = wanted if judgements_left is None else min(wanted, judgements_left)
    while width >= 2:
        share = (available_usd - review_usd) / width
        share = (math.floor(share / _CENT_FRACTION) - 1) * _CENT_FRACTION
        if share >= least_usd > 0:
            return Slots(width, min(share, proposal_usd), review_usd)
        width -= 1
    return None


def ends_step(result: Mapping[str, Any]) -> bool:
    """Whether no further candidate of the step is judged after *result*.

    Only a verdict against the candidate itself, or a proposal with nothing in
    it to judge, lets the next one be judged. A pass ends the step, and so does
    everything after one (the review, QA, the canary): the feature then has a
    committed step, which the next cycle revises. So does a fault that is not
    the candidate's, which the next one would meet too. An unknown outcome
    ends it as well.
    """
    judged = verdict.read(result)
    status = result.get("status")
    if status == episodic.NOT_JUDGED:
        return False
    if status == "error":
        # The proposer's own error (a rate limit, a process that died) says
        # nothing about the other proposals; any later one may.
        return not result.get("not_proposed")
    if status not in ("rolled_back", *episodic.NEUTRAL_STATUSES) or result.get("pr_id"):
        return True
    return judged is None or judged.gate in ("harness", "policy", "review", "review_requested")


def stands_for(results: Sequence[Mapping[str, Any]]) -> int:
    """The index of the result that stands for the whole step.

    The one that ended it, else the last failure, else the last one judged: a
    step in which one candidate failed has not converged, whatever the others
    came back with.
    """
    judged = [i for i, r in enumerate(results) if r.get("status") != episodic.NOT_JUDGED]
    ended = [i for i in judged if ends_step(results[i])]
    failed = [i for i in judged if results[i].get("status") not in episodic.NEUTRAL_STATUSES]
    return (ended or failed or judged or [len(results) - 1])[-1]


def all_cut_off(width: int, limit: object) -> str:
    """Why the run stops when every proposal of a step was cut off."""
    at = f" at {limit} output tokens" if isinstance(limit, int) else ""
    return f"all {width} proposals of a step cut off{at}; raise proposer.output_limit"


def describe(candidates: Sequence[Mapping[str, Any]]) -> str:
    """A step's candidates for the cycle line: how many were judged, and each cost."""
    judged = sum(c["status"] != episodic.NOT_JUDGED for c in candidates)
    each = ", ".join(f"#{c['slot']} {c['status']} ${float(c['cost_usd']):.4f}"
                     for c in candidates)
    return (f"step of {len(candidates)} candidates, {judged} judged, "
            f"{len(candidates) - judged} not judged: {each}")
