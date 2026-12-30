"""sis.modelled_actors — which actors of the modelled world the engine forecasts (OMNI-356).

A **modelled actor** is one part of the world the twin models, such as
California's gasoline price. It is not an engineering role: the CEO, SWE and
the others (``sis/roles.py``) build the models, and nothing here is about them.

Each one is declared once, as a :class:`ModelledActor`: the contracts that
answer its question and which of them is live, the series it forecasts and the
unit, and its own thresholds for "wrong enough to act on" (D9: set actor by
actor). A threshold left out is the ``model_error.*`` setting. Scoring after a
capture, the model-error trigger, the futility stop and the worst-weeks list
read the target from here; no other module names it.

Two contracts that answer the same question (a point forecast and its
distribution) are one actor. A run may still name either; the live one is what
is scored and watched when it names none.

The thresholds decide when LLM budget is spent, and what is modelled is a
human's choice (D8), so this file is FORBIDDEN to the loop (``sis/policy.py``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelledActor:
    """One modelled actor's declaration."""

    name: str
    target: str                         # the series it forecasts
    unit: str                           # the target's unit, as its source writes it
    contracts: tuple[str, ...]          # every contract that answers its question
    live: str                           # the one scored and watched by default
    # Its own thresholds, in its own unit; None is the model_error.* setting.
    mae_budget: float | None = None
    skill_floor: float | None = None
    breach_weeks: int | None = None
    # Series that are parts of the target, so they move with every miss of it
    # and explain none (sis.discovery).
    parts: frozenset[str] = frozenset()
    # Its part of a run's spend while another actor has work too, relative to
    # the others' (sis.budget_share, D11). Equal unless a human says otherwise.
    share: float = 1.0

    def __post_init__(self) -> None:
        if not (self.name and self.target and self.unit):
            raise ValueError("a modelled actor needs a name, a target series and a unit")
        if self.live not in self.contracts:
            raise ValueError(f"modelled actor {self.name}: its live contract {self.live!r} is "
                             f"not one of its contracts ({', '.join(self.contracts) or 'none'})")
        if self.mae_budget is not None and not (math.isfinite(self.mae_budget)
                                                and self.mae_budget > 0):
            raise ValueError(f"modelled actor {self.name}: mae_budget must be positive")
        if self.skill_floor is not None and not (math.isfinite(self.skill_floor)
                                                 and self.skill_floor < 1):
            raise ValueError(f"modelled actor {self.name}: skill_floor must be below 1")
        if self.breach_weeks is not None and self.breach_weeks < 1:
            raise ValueError(f"modelled actor {self.name}: breach_weeks must be at least 1")
        if not (math.isfinite(self.share) and self.share > 0):
            raise ValueError(f"modelled actor {self.name}: share must be a number above 0")


# California regular reformulated gasoline, retail.
CALIFORNIA = "PET.EMM_EPMRR_PTE_SCA_DPG.W"

CA_PRICE = ModelledActor(
    name="ca_price",
    target=CALIFORNIA,
    unit="Dollars per Gallon",
    contracts=("ca_price_persistence", "ca_price_wholesale", "ca_price_wholesale_dist"),
    live="ca_price_wholesale",
    # The Los Angeles and San Francisco retail prices average into California's.
    parts=frozenset({"PET.EMM_EPMRR_PTE_Y05LA_DPG.W", "PET.EMM_EPMRR_PTE_Y05SF_DPG.W"}),
)


# Total gasoline stocks on the West Coast (PADD 5), at the end of the week.
WEST_COAST_STOCKS = "PET.WGTSTP51.W"

WC_GASOLINE_STOCKS = ModelledActor(
    name="wc_gasoline_stocks",
    target=WEST_COAST_STOCKS,
    unit="Thousand Barrels",
    contracts=("wc_gasoline_stocks",),
    live="wc_gasoline_stocks",
    # What "no change" missed by on average four weeks ahead, 2011 to 2019: a
    # model that is wrong by more is of no use.
    mae_budget=1500.0,
    # Three windows of four weeks. One jump in the stocks is in four forecasts
    # in a row, so a single window in breach can be one event.
    breach_weeks=12,
)


# Regular gasoline, all formulations, retail, on the West Coast (PADD 5) but California.
OUTSIDE_CALIFORNIA = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"

WC_PRICE_EX_CA = ModelledActor(
    name="wc_price_ex_ca",
    target=OUTSIDE_CALIFORNIA,
    unit="Dollars per Gallon",
    contracts=("wc_price_ex_ca",),
    live="wc_price_ex_ca",
    # California's budget (model_error.mae_budget, $0.10), less by as much as
    # this price moved less in a week on average from 2011 to 2019 ($0.035
    # against $0.051). The breach length and the skill floor are the config's.
    mae_budget=0.07,
)


def declared(*actors: ModelledActor) -> tuple[ModelledActor, ...]:
    """*actors* as a registry. Raises ``ValueError`` if two share a name, target or contract."""
    for what, values in (("name", [a.name for a in actors]),
                         ("target", [a.target for a in actors]),
                         ("contract", [c for a in actors for c in a.contracts])):
        twice = sorted({v for v in values if values.count(v) > 1})
        if twice:
            raise ValueError(f"declared by more than one modelled actor: {what} "
                             f"{', '.join(twice)}")
    return actors


# In order: the first one is what a run that names no forecaster watches.
MODELLED_ACTORS: tuple[ModelledActor, ...] = declared(CA_PRICE, WC_GASOLINE_STOCKS, WC_PRICE_EX_CA)


def of_contract(contract: str,
                actors: Sequence[ModelledActor] | None = None) -> ModelledActor:
    """The modelled actor *contract* forecasts. Raises ``ValueError`` for none."""
    held = MODELLED_ACTORS if actors is None else actors
    for actor in held:
        if contract in actor.contracts:
            return actor
    raise ValueError(f"no modelled actor declares the contract {contract!r} "
                     "(sis/modelled_actors.py)")


def parts_of(target: str, actors: Sequence[ModelledActor] | None = None) -> frozenset[str]:
    """The series that are parts of *target*; none for one no actor forecasts."""
    held = MODELLED_ACTORS if actors is None else actors
    return next((a.parts for a in held if a.target == target), frozenset())


__all__ = ["CALIFORNIA", "CA_PRICE", "MODELLED_ACTORS", "OUTSIDE_CALIFORNIA",
           "WC_GASOLINE_STOCKS", "WC_PRICE_EX_CA", "WEST_COAST_STOCKS", "ModelledActor",
           "declared", "of_contract", "parts_of"]
