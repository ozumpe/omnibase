"""sis.site_export — what the public landing page may show (OMNI-229).

The landing page (``site/``) is public, so this module is the door between
what the engine records and what anyone on the web can read. It decides what
goes through in pure functions and is POLICY-FORBIDDEN: a loop able to edit it
could publish its own exam, or a licensed value.

- **Only public series reach the page.** A scoreboard is built only for a
  target that EIA lets us redistribute (:data:`PUBLIC_TARGETS`), from the rows
  scored for the page's own contract; the licensed
  LA spot price is modelled, never shown. The finished page data is checked
  once more for any licensed series id (:func:`check_public`).
- **A rejection shows neither error.** What the loop tried is published as
  its verdict and a fixed plain sentence for the gate that stopped it, never
  the gate's own reason text, which may carry numbers from the held-out exam.
- **The price map shows only its own areas** (:data:`MAP_AREAS`, OMNI-318):
  EIA's public retail survey, read for the page alone, never the trace.
- **Every field is named here.** Nothing from a record is copied through
  wholesale, so a field added to the episodic log later stays private until
  someone adds it below.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sis.adapters_real import EIA_PUBLIC_SERIES, EIA_SERIES
from sis.contract import REGISTERED_CONTRACTS
from sis.episodic import ScoredWeek
from sis.ports import Reading
from sis.sensor_input import SeriesRule, SourceRules

PUBLIC_TARGETS: frozenset[str] = EIA_PUBLIC_SERIES
LICENSED_SERIES: frozenset[str] = frozenset(EIA_SERIES) - EIA_PUBLIC_SERIES

# How many weeks the scoreboard's chart shows.
WEEKS_SHOWN = 13

# What each contract asks, in words a visitor understands. A contract missing
# here is not shown: the page never guesses what a contract is about.
QUESTIONS: Mapping[str, str] = {
    "ca_price_wholesale": "What will California's average retail gasoline price be next week?",
    "ca_price_persistence": "What will California's average retail gasoline price be next week?",
}

# The plain sentence shown for each verdict, keyed by the gate that stopped a
# cycle as the episodic log records it (``EpisodicEvent.reject_gate``). The
# gate's own reason is never shown.
_GATE_SENTENCES: Mapping[str, str] = {
    "ast": "The code did not parse.",
    "embedded_data": "It carried a table of numbers instead of a model.",
    "noop": "It changed nothing that matters.",
    "mypy": "It failed the type check.",
    "interface": "It did not keep the contract's interface.",
    "acceptance": "It failed the contract's acceptance tests.",
    "pytest": "It failed the contract's acceptance tests.",
    "invariant": "It broke a rule every answer must keep.",
    "backtest": "It did not beat the baseline on history it had never seen.",
    "backtest_inconclusive": "Its history could not tell whether it beat the baseline.",
    "pretest": "It did not beat the merged model on training weeks it was not shown.",
    "correctness": "Its answers differed from the reference.",
    "benchmark": "It was not measurably faster.",
    "benchmark_inconclusive": "The timing could not tell whether it was faster.",
    "benchmark_unmeasurable": "Its speed could not be measured.",
    "benchmark_malformed": "Its speed could not be measured.",
    "benchmark_worker": "It crashed while being timed.",
    "timeout": "It ran out of time.",
    "slo": "It missed its service level.",
    "slo_error": "It failed while its service level was measured.",
    "tampering": "It tried to change its own exam.",
    "policy": "It changed code it is not allowed to change.",
    "review": "Its own review did not approve it.",
    "review_requested": "Its own review asked for changes.",
    "built": "Nothing left to improve: the merged version already passes every gate.",
}
_OUTCOME_WORDS: Mapping[str, str] = {
    "verified_awaiting_human_merge": "passed every gate",
    "human_merged": "merged by a human",
    "agent_merged": "merged by the agent",
    "promoted": "promoted",
    "feature_step": "passed every gate",
    "rolled_back": "rejected",
    "no_gain": "nothing to improve",
    "inconclusive": "inconclusive",
    "error": "failed to run",
}


# What makes one accepted improvement on the page: a pull request that passed
# every gate (or a merge of one), counted once per PR, and none a human closed
# without merging (OMNI-303). A feature's steps are not: its PR counts once.
_IMPROVED = frozenset({"verified_awaiting_human_merge", "promoted", "human_merged",
                       "agent_merged"})
_DECLINED = frozenset({"human_declined", "pr_vanished"})


class ExportRefused(ValueError):
    """The page data would show something it must not. Nothing is written."""


@dataclass(frozen=True)
class Week:
    """One scoreboard week: what the engine said, what persistence said, what happened."""

    week: str             # ISO: the last week the predictor was shown
    next_week: str        # ISO: the week it forecast
    predicted: float
    baseline: float | None  # persistence: the value of ``week`` (the previous row's actual)
    actual: float | None

    @property
    def beat_baseline(self) -> bool | None:
        if self.actual is None or self.baseline is None:
            return None
        return abs(self.predicted - self.actual) < abs(self.baseline - self.actual)


def weeks(series: Iterable[ScoredWeek], *, target: str, contract: str | None = None,
          predictor: str | None = None) -> list[Week]:
    """The scored weeks of one predictor on one public target, oldest first.

    With *contract*, only rows scored for that contract's predictor count.
    Each week's latest revision wins. With no *predictor*, the one scored most
    recently is shown. Persistence's forecast for ``next_week`` is the actual
    of ``week``, read from the row that forecast ``week``.
    """
    if target not in PUBLIC_TARGETS:
        raise ExportRefused(f"{target}: not a public series, so the page never shows it")
    rows = [row for row in series if row.target == target
            and (contract is None or row.contract == contract)]
    if predictor is None and rows:
        predictor = max(rows, key=lambda row: (row.ts, row.week)).predictor
    latest: dict[str, ScoredWeek] = {}
    for row in rows:
        if row.predictor != predictor:
            continue
        held = latest.get(row.week)
        if held is None or row.revision >= held.revision:
            latest[row.week] = row
    # A week's actual is the world's, not the predictor's: read from every row
    # of this target and contract, its latest revision, so the first week a new
    # predictor is scored still has persistence beside it (OMNI-303).
    known: dict[str, ScoredWeek] = {}
    for row in rows:
        if row.actual is None:
            continue
        held = known.get(row.next_week)
        if held is None or (row.ts, row.revision) >= (held.ts, held.revision):
            known[row.next_week] = row
    value_at = {week: row.actual for week, row in known.items()}
    return [Week(week=row.week, next_week=row.next_week, predicted=row.predicted,
                 baseline=value_at.get(row.week), actual=row.actual)
            for row in sorted(latest.values(), key=lambda row: row.week)
            if row.predicted is not None]  # a week the predictor failed shows nothing


def streak(shown: Sequence[Week]) -> int:
    """How many of the latest judged weeks in a row the engine beat persistence."""
    count = 0
    for week in reversed(shown):
        verdict = week.beat_baseline
        if verdict is None:
            continue
        if not verdict:
            break
        count += 1
    return count


def tried(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What the loop tried, oldest first: verdict and a fixed sentence, never the reason."""
    out: list[dict[str, Any]] = []
    for record in records:
        outcome = str(record.get("outcome") or "")
        if outcome not in _OUTCOME_WORDS:
            continue
        gate = record.get("reject_gate")
        if outcome == "verified_awaiting_human_merge":
            sentence = "It passed every gate and opened a pull request for a human to merge."
        elif outcome == "human_merged":
            sentence = "A human read the pull request and merged it."
        elif outcome == "agent_merged":
            sentence = ("Its own review approved it and every gate passed, so the agent "
                        "merged it into develop.")
        elif isinstance(gate, str) and gate in _GATE_SENTENCES:
            sentence = _GATE_SENTENCES[gate]
        elif isinstance(gate, str) and gate:
            sentence = "A gate stopped it."
        else:
            sentence = ""
        pr = record.get("pr_id")
        out.append({
            "ts": str(record.get("ts") or ""),
            "contract": str(record.get("contract") or ""),
            "verdict": _OUTCOME_WORDS[outcome],
            "why": sentence,
            "cost_usd": round(float(record.get("cost_usd") or 0.0), 2),
            "pr": str(pr) if pr else None,
        })
    return out


def cost(records: Iterable[Mapping[str, Any]], *, budget_usd: float) -> dict[str, Any]:
    """Spend in these records, the budget, and the cost of each accepted improvement."""
    listed = list(records)
    spent = sum(float(record.get("cost_usd") or 0.0) for record in listed)
    accepted = improvements(listed)
    return {
        "spent_usd": round(spent, 2),
        "budget_usd": round(budget_usd, 2),
        "accepted": accepted,
        "per_accepted_usd": round(spent / accepted, 2) if accepted else None,
    }


def improvements(records: Iterable[Mapping[str, Any]]) -> int:
    """How many accepted improvements *records* show: one per pull request. Pure."""
    prs: set[str] = set()
    declined: set[str] = set()
    unnamed = 0
    for record in records:
        outcome, pr = record.get("outcome"), record.get("pr_id")
        if outcome in _DECLINED and pr:
            declined.add(str(pr))
        elif outcome in _IMPROVED:
            if pr:
                prs.add(str(pr))
            else:
                unnamed += 1
    return len(prs - declined) + unnamed


def margin_pct(contract: str) -> int:
    """The margin *contract*'s skill check asks over its baseline, in percent."""
    declared = next((c for c in REGISTERED_CONTRACTS if c.name == contract), None)
    skill = getattr(declared, "skill", None)
    if skill is None:
        raise ExportRefused(f"{contract}: no skill check, so the page cannot say what it "
                            "must beat")
    return round(float(skill.margin) * 100)


def page_data(*, records: Sequence[Mapping[str, Any]], series: Iterable[ScoredWeek],
              contract: str, target: str, budget_usd: float, generated_at: str,
              code_version: str, repo_url: str, test_repo_url: str) -> dict[str, Any]:
    """Everything the landing page shows, checked to be public."""
    if contract not in QUESTIONS:
        raise ExportRefused(f"{contract}: no plain question for it, so the page does not show it")
    shown = weeks(series, target=target, contract=contract)[-WEEKS_SHOWN:]
    ours = [record for record in records if record.get("contract") == contract]
    data: dict[str, Any] = {
        "generated_at": generated_at,
        "code_version": code_version,
        "repo_url": repo_url,
        "test_repo_url": test_repo_url,
        "contract": contract,
        "question": QUESTIONS[contract],
        "baseline": "persistence: next week's price will be the same as this week's",
        "margin_pct": margin_pct(contract),
        "scoreboard": {
            "weeks": [{"week": w.week, "next_week": w.next_week,
                       "predicted": round(w.predicted, 3),
                       "baseline": None if w.baseline is None else round(w.baseline, 3),
                       "actual": None if w.actual is None else round(w.actual, 3),
                       "beat_baseline": w.beat_baseline} for w in shown],
            "streak": streak(shown),
        },
        "tried": tried(ours),
        "cost": cost(ours, budget_usd=budget_usd),
    }
    check_public(data)
    return data


def check_public(data: Mapping[str, Any]) -> None:
    """Refuse page data that names a licensed series anywhere."""
    text = json.dumps(data, sort_keys=True)
    named = sorted(series for series in LICENSED_SERIES if series in text)
    if named:
        raise ExportRefused(f"{', '.join(named)}: licensed, never shown on the public page")


# --- the price map (OMNI-318) ------------------------------------------------------
#
# Where retail gasoline costs what, for the page's map. Display only: these
# series are read from EIA's bulk file through the sanitising door, never
# written to the sensor's trace and never a model's input, so no fixture,
# training split or exam changes with them. All are EIA's own weekly retail
# survey (regular, all formulations), which EIA lets anyone redistribute. A
# series outside this table is refused, so the licensed spot price cannot
# reach the map whatever the bulk file holds.


@dataclass(frozen=True)
class MapArea:
    """One area EIA prices: its name, what kind of place it is, and the states it covers.

    ``states`` are postal codes. A city covers none: it is a dot, not a shade.
    """

    name: str
    kind: str       # national | region | subregion | state | city
    states: tuple[str, ...] = ()


_PADD1A = ("CT", "ME", "MA", "NH", "RI", "VT")
_PADD1B = ("DE", "DC", "MD", "NJ", "NY", "PA")
_PADD1C = ("FL", "GA", "NC", "SC", "VA", "WV")
_PADD2 = ("IL", "IN", "IA", "KS", "KY", "MI", "MN", "MO", "NE", "ND", "SD", "OH", "OK",
          "TN", "WI")
_PADD3 = ("AL", "AR", "LA", "MS", "NM", "TX")
_PADD4 = ("CO", "ID", "MT", "UT", "WY")
_PADD5_EX_CA = ("AK", "AZ", "HI", "NV", "OR", "WA")

# EIA's area codes, as they appear in ``PET.EMM_EPMR_PTE_<code>_DPG.W``.
MAP_AREAS: Mapping[str, MapArea] = {
    "NUS": MapArea("United States", "national"),
    "R10": MapArea("East Coast", "region", _PADD1A + _PADD1B + _PADD1C),
    "R1X": MapArea("New England", "subregion", _PADD1A),
    "R1Y": MapArea("Central Atlantic", "subregion", _PADD1B),
    "R1Z": MapArea("Lower Atlantic", "subregion", _PADD1C),
    "R20": MapArea("Midwest", "region", _PADD2),
    "R30": MapArea("Gulf Coast", "region", _PADD3),
    "R40": MapArea("Rocky Mountain", "region", _PADD4),
    "R50": MapArea("West Coast", "region", _PADD5_EX_CA + ("CA",)),
    "R5XCA": MapArea("West Coast except California", "subregion", _PADD5_EX_CA),
    "SCA": MapArea("California", "state", ("CA",)),
    "SCO": MapArea("Colorado", "state", ("CO",)),
    "SFL": MapArea("Florida", "state", ("FL",)),
    "SMA": MapArea("Massachusetts", "state", ("MA",)),
    "SMN": MapArea("Minnesota", "state", ("MN",)),
    "SNY": MapArea("New York", "state", ("NY",)),
    "SOH": MapArea("Ohio", "state", ("OH",)),
    "STX": MapArea("Texas", "state", ("TX",)),
    "SWA": MapArea("Washington", "state", ("WA",)),
    "YBOS": MapArea("Boston", "city"),
    "YORD": MapArea("Chicago", "city"),
    "YCLE": MapArea("Cleveland", "city"),
    "YDEN": MapArea("Denver", "city"),
    "Y44HO": MapArea("Houston", "city"),
    "Y05LA": MapArea("Los Angeles", "city"),
    "YMIA": MapArea("Miami", "city"),
    "Y35NY": MapArea("New York City", "city"),
    "Y05SF": MapArea("San Francisco", "city"),
    "Y48SE": MapArea("Seattle", "city"),
}
MAP_SERIES: Mapping[str, str] = {f"PET.EMM_EPMR_PTE_{code}_DPG.W": code for code in MAP_AREAS}
MAP_RULES = SourceRules("eia", {series: SeriesRule("Dollars per Gallon", 0.5, 15.0)
                                for series in MAP_SERIES})
# How many weeks the map's slider covers: a year and the week before it, so
# the first week shown still has a change on the week.
WEEKS_MAPPED = 53
# A finer area wins the shade of a state it covers.
_SPECIFICITY = {"state": 3, "subregion": 2, "region": 1}


def shading() -> dict[str, str]:
    """For each state, the area whose price shades it: the most specific one covering it."""
    best: dict[str, tuple[int, str]] = {}
    for code, area in MAP_AREAS.items():
        rank = _SPECIFICITY.get(area.kind)
        if rank is None:
            continue
        for state in area.states:
            if state not in best or rank > best[state][0]:
                best[state] = (rank, code)
    return {state: code for state, (_, code) in sorted(best.items())}


def price_map(readings: Iterable[Reading], *, generated_at: str, attribution: str,
              weeks_shown: int = WEEKS_MAPPED) -> dict[str, Any]:
    """The map's data: the latest *weeks_shown* weeks of every mapped area, checked public.

    Weeks are the national series' own, so every area lines up on one slider;
    an area silent in a week shows nothing for it. Each week's latest vintage
    (by ``known_at``) wins.
    """
    latest: dict[tuple[str, datetime.date], Reading] = {}
    for reading in readings:
        if reading.series not in MAP_SERIES:
            raise ExportRefused(f"{reading.series}: not a mapped public series, so the map "
                                "never shows it")
        key = (MAP_SERIES[reading.series], reading.event_time.date())
        held = latest.get(key)
        if held is None or reading.known_at >= held.known_at:
            latest[key] = reading
    national = sorted(week for code, week in latest if code == "NUS")[-weeks_shown:]
    if not national:
        raise ExportRefused("no national price, so the map has no weeks to show")
    areas = []
    for code, area in MAP_AREAS.items():
        values = [latest.get((code, week)) for week in national]
        areas.append({"code": code, "name": area.name, "kind": area.kind,
                      "states": list(area.states),
                      "values": [None if r is None else round(r.value, 3) for r in values]})
    data: dict[str, Any] = {
        "generated_at": generated_at,
        "attribution": attribution,
        "unit": "Dollars per Gallon",
        "what": "Retail regular gasoline, all formulations, weekly (Monday)",
        "weeks": [week.isoformat() for week in national],
        "areas": areas,
        "shading": shading(),
    }
    check_map(data)
    return data


def check_map(data: Mapping[str, Any]) -> None:
    """Refuse map data that names a licensed series or an area outside :data:`MAP_AREAS`."""
    check_public(data)
    unknown = sorted(str(area.get("code")) for area in data.get("areas", ())
                     if area.get("code") not in MAP_AREAS)
    unknown += sorted(code for code in data.get("shading", {}).values() if code not in MAP_AREAS)
    if unknown:
        raise ExportRefused(f"{', '.join(unknown)}: not a mapped public area")
