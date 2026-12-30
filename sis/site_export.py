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
- **Every run is shown, and none twice** (OMNI-348): a folder of run records
  is read for its cycles, its release tag and whether it found no work; a cycle
  an earlier folder already held counts once. No line of a log is copied.
- **The price map shows only its own areas** (:data:`MAP_AREAS`, OMNI-318):
  EIA's public retail survey, read for the page alone, never the trace.
- **The stocks panel shows only its own places** (:data:`STOCK_PLACES`,
  OMNI-328): EIA's public weekly stocks.
- **The supply card shows only its own flows and totals** (:data:`FLOWS`,
  :data:`BALANCE`, OMNI-329): EIA's public monthly figures.
- **The sensors view shows how a value arrives, never a value** (:data:`FEEDS`,
  OMNI-332): days, counts and declared rules. A licensed series is one line
  without its id.
- **Every field is named here.** Nothing from a record is copied through
  wholesale, so a field added to the episodic log later stays private until
  someone adds it below.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sis import sensor_trace
from sis.adapters_real import (
    EASTERN,
    EIA_PUBLIC_SERIES,
    EIA_SERIES,
    EIA_STOCK_SERIES,
    EIA_SUPPLY_SERIES,
    EIASeries,
    eia_attribution,
    eia_published,
    read_eia_bulk,
)
from sis.clock import parse_event_time
from sis.contract import REGISTERED_CONTRACTS
from sis.cost import PRICING
from sis.episodic import ScoredWeek
from sis.ports import Reading
from sis.sensor_input import SeriesRule, SourceRules, sanitise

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

# What an attempt was working on, in words a visitor understands. A contract
# missing here is shown as OTHER_PROBLEM: the attempt counts, its name does not
# reach the page.
PROBLEMS: Mapping[str, str] = {
    "ca_price_wholesale": "California gas price, next week",
    "ca_price_wholesale_dist": "California gas price, with its uncertainty",
    "ca_price_persistence": "California gas price, next week",
    "wc_gasoline_stocks": "West Coast gasoline stocks, four weeks ahead",
    "wc_price_ex_ca": "West Coast gas price outside California, next week",
    "sort": "Practice: make a sort faster",
    "sum_of_divisors": "Practice: make a number routine faster",
    "roman": "Practice: write a Roman numeral converter",
}
OTHER_PROBLEM = "Another problem"
UNNAMED_PROBLEM = "Not recorded"  # a record from before contracts were logged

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
    "backtest": "It did not beat the baseline on held-out history.",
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
    "taken_back": "A human had already taken this version back.",
    "review": "Its own review did not approve it.",
    "review_requested": "Its own review asked for changes.",
    "proposer": "The model gave no finished answer, so there was nothing to judge.",
    "error": "The run itself failed before any code could be judged.",
    "harness": "The exam itself could not run, so nothing was judged.",
    "built": "Nothing left to improve: the merged version already passes every gate.",
}
# Each outcome's verdict, and its kind: pass | merge | close | reject |
# neutral | check (no code was judged) | error. The page colours and counts by kind.
_OUTCOMES: Mapping[str, tuple[str, str]] = {
    "verified_awaiting_human_merge": ("passed every gate", "pass"),
    "feature_step": ("step passed", "pass"),
    "human_merged": ("merged by a human", "merge"),
    "agent_merged": ("merged by the agent", "merge"),
    "human_rollback": ("rolled back by a human", "merge"),
    "promoted": ("promoted", "merge"),
    "human_declined": ("closed by a human", "close"),
    "rolled_back": ("rejected", "reject"),
    "qa_rejected": ("rejected", "reject"),
    "no_gain": ("no improvement", "neutral"),
    "inconclusive": ("inconclusive", "neutral"),
    "error": ("failed to run", "error"),
    "not_judged": ("not judged", "check"),
    "passed_on_staged": ("passed on staged column", "pass"),
}
# The sentence of an outcome that no gate explains.
_OUTCOME_SENTENCES: Mapping[str, str] = {
    "verified_awaiting_human_merge":
        "It passed every gate and opened a pull request for a human to merge.",
    "feature_step": "One step of a larger change passed every gate.",
    "human_merged": "A human read the pull request and merged it.",
    "agent_merged": ("Its own review approved it and every gate passed, so the agent "
                     "merged it into develop."),
    "human_rollback": "A human put the previous merged version back.",
    "human_declined": "A human read the pull request and closed it without merging.",
    "not_judged": ("Several candidates were written at the same time, and the step ended "
                   "before this one's turn."),
    "passed_on_staged": ("It passed every gate on a staged sensor column, waiting for a human "
                         "to promote it."),
}
# An idea is a cycle that proposed code: everything but merges, checks and failures.
_IDEA_KINDS = frozenset({"pass", "reject", "neutral"})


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
    baseline: float | None  # persistence: the published price of ``week``
    actual: float | None
    live: bool = False      # the predictor was merged before this week began

    @property
    def beat_baseline(self) -> bool | None:
        if self.actual is None or self.baseline is None:
            return None
        return abs(self.predicted - self.actual) < abs(self.baseline - self.actual)


def weeks(series: Iterable[ScoredWeek], *, target: str, contract: str | None = None,
          predictor: str | None = None, prices: Mapping[str, float] | None = None,
          merged_at: str | None = None) -> list[Week]:
    """The scored weeks of one predictor on one public target, oldest first.

    With *contract*, only rows scored for that contract's predictor count.
    Each week's latest revision wins. With no *predictor*, the one scored most
    recently is shown. Persistence's forecast for ``next_week`` is the actual
    of ``week``, read from the row that forecast ``week``, else from *prices*:
    the target's published price by ISO date, for a week no row holds. A week
    that began after *merged_at* is ``live``: the code was fixed before it.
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
    value_at: dict[str, float | None] = dict(prices or {})
    value_at.update({week[:10]: row.actual for week, row in known.items()})
    return [Week(week=row.week, next_week=row.next_week, predicted=row.predicted,
                 baseline=value_at.get(row.week[:10]), actual=row.actual,
                 live=merged_at is not None and row.week[:10] >= merged_at[:10])
            for row in sorted(latest.values(), key=lambda row: row.week)
            if row.predicted is not None]  # a week the predictor failed shows nothing


def live_record(shown: Sequence[Week]) -> dict[str, Any]:
    """How the merged predictor did on weeks that began after its merge.

    Only these are news: the weeks before the merge were in the exam it was
    chosen by.
    """
    judged = [(week.predicted, week.actual, week.baseline) for week in shown if week.live
              and week.actual is not None and week.baseline is not None]
    count = len(judged)
    return {
        "judged": count,
        "beat": sum(1 for predicted, actual, baseline in judged
                    if abs(predicted - actual) < abs(baseline - actual)),
        "error_usd": round(sum(abs(p - a) for p, a, _ in judged) / count, 3) if count else None,
        "baseline_error_usd":
            round(sum(abs(b - a) for _, a, b in judged) / count, 3) if count else None,
    }


def merged_at(records: Iterable[Mapping[str, Any]], contract: str) -> str | None:
    """When *contract*'s latest merge was seen, as the records say. Pure."""
    seen = [str(record.get("ts") or "") for record in records
            if record.get("contract") == contract
            and record.get("outcome") in ("human_merged", "agent_merged", "promoted",
                                          "human_rollback")]
    return max(seen, default=None)


def tried(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What the loop tried, oldest first: verdict and a fixed sentence, never the reason.

    Checks and failures that repeat back to back become one row with a ``count``.
    """
    out: list[dict[str, Any]] = []
    for record in records:
        outcome = str(record.get("outcome") or "")
        if outcome not in _OUTCOMES:
            continue
        verdict, kind = _OUTCOMES[outcome]
        gate = record.get("reject_gate")
        if outcome in _OUTCOME_SENTENCES:
            sentence = _OUTCOME_SENTENCES[outcome]
        elif outcome == "no_gain" and gate in (None, "built"):
            verdict, kind, sentence = "nothing to improve", "check", _GATE_SENTENCES["built"]
        elif isinstance(gate, str) and gate:
            sentence = _GATE_SENTENCES.get(gate, "A gate stopped it.")
        else:
            sentence = ""
        pr, model = str(record.get("pr_id") or ""), record.get("model")
        row = {
            "ts": str(record.get("ts") or ""),
            "problem": (PROBLEMS.get(str(record["contract"]), OTHER_PROBLEM)
                        if record.get("contract") else UNNAMED_PROBLEM),
            "verdict": verdict,
            "kind": kind,
            "why": sentence,
            "cost_usd": round(float(record.get("cost_usd") or 0.0), 2),
            "pr": pr if pr.isdigit() else None,
            "model": model if model in PRICING else None,
            "count": 1,
        }
        if out and kind in ("check", "error") and all(
                out[-1][key] == row[key] for key in ("problem", "verdict", "why")):
            out[-1]["count"] += 1
            out[-1]["cost_usd"] = round(out[-1]["cost_usd"] + row["cost_usd"], 2)
            continue
        out.append(row)
    return out


@dataclass(frozen=True)
class RunFolder:
    """One run's folder in the artifacts bucket, as it was synced (``runs/<name>/``)."""

    name: str                                # YYYYMMDD-HHMM, UTC
    records: Sequence[Mapping[str, Any]]     # episodic.jsonl
    log: str = ""                            # loop.log; read for two facts, never copied


_FOLDER = re.compile(r"^(\d{8}-\d{4})$")
_RELEASE = re.compile(r"^\[sis\] running (v\d+\.\d+\.\d+) ", re.MULTILINE)
_NO_WORK = re.compile(r"^\[loop\] stopped after 0 cycle\(s\): no further work", re.MULTILINE)


def runs(folders: Iterable[RunFolder]) -> tuple[list[dict[str, Any]], list[Mapping[str, Any]]]:
    """Every run the page shows, oldest first, and the distinct records behind them.

    A box used to keep its log between runs, so a later folder can hold an
    earlier run's cycles again: a record counts once, in the first folder that
    has it. A folder with nothing new is shown only if its log says the loop
    looked and found no work (``quiet``).
    """
    shown: list[dict[str, Any]] = []
    kept: list[Mapping[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for folder in sorted(folders, key=lambda f: f.name):
        if not _FOLDER.match(folder.name):
            continue
        new = []
        for record in folder.records:
            key = (str(record.get("cycle_id") or ""), str(record.get("outcome") or ""),
                   str(record.get("ts") or ""))
            if key not in seen:
                seen.add(key)
                new.append(record)
        attempts = tried(new)
        # The box's latest run: a log kept between runs names each run's release.
        releases = list(_RELEASE.finditer(folder.log))
        tail = folder.log[releases[-1].start():] if releases else folder.log
        quiet = not new and bool(_NO_WORK.search(tail))
        kept.extend(new)
        if not attempts and not quiet:
            continue
        started = datetime.datetime.strptime(folder.name, "%Y%m%d-%H%M").replace(
            tzinfo=datetime.UTC)
        shown.append({
            "ts": attempts[0]["ts"] if attempts else started.isoformat(),
            "release": releases[-1].group(1) if releases else None,
            "quiet": quiet,
            "cost_usd": round(sum((float(r.get("cost_usd") or 0.0) for r in new), 0.0), 2),
            "attempts": attempts,
        })
    return shown, kept


def record_totals(shown: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The whole record in five numbers: runs, quiet runs, ideas, and what became of them."""
    kinds = [a["kind"] for run in shown for a in run["attempts"]]
    return {
        "runs": len(shown),
        "quiet_runs": sum(1 for run in shown if run["quiet"]),
        "ideas": sum(1 for kind in kinds if kind in _IDEA_KINDS),
        "passed": kinds.count("pass"),
        "stopped": kinds.count("reject") + kinds.count("neutral"),
    }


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


def page_data(*, folders: Iterable[RunFolder], series: Iterable[ScoredWeek],
              contract: str, target: str, budget_usd: float, generated_at: str,
              repo_url: str, test_repo_url: str,
              prices: Mapping[str, float] | None = None) -> dict[str, Any]:
    """Everything the landing page shows, checked to be public.

    The scoreboard is *contract*'s; the runs and the cost are every contract's.
    *prices* are *target*'s own published values (:func:`weeks`).
    """
    if contract not in QUESTIONS:
        raise ExportRefused(f"{contract}: no plain question for it, so the page does not show it")
    shown_runs, records = runs(folders)
    merged = merged_at(records, contract)
    scored = weeks(series, target=target, contract=contract, prices=prices, merged_at=merged)
    shown = scored[-WEEKS_SHOWN:]
    data: dict[str, Any] = {
        "generated_at": generated_at,
        "repo_url": repo_url,
        "test_repo_url": test_repo_url,
        "contract": contract,
        "question": QUESTIONS[contract],
        "baseline": "persistence: next week's price will be the same as this week's",
        "margin_pct": margin_pct(contract),
        "scoreboard": {
            "weeks": [{"week": w.week[:10], "next_week": w.next_week[:10],
                       "predicted": round(w.predicted, 3),
                       "baseline": None if w.baseline is None else round(w.baseline, 3),
                       "actual": None if w.actual is None else round(w.actual, 3),
                       "beat_baseline": w.beat_baseline, "live": w.live} for w in shown],
            "merged_at": merged,
            "live": live_record(scored),
        },
        "runs": shown_runs,
        "totals": record_totals(shown_runs),
        "cost": cost(records, budget_usd=budget_usd),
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


# --- the stocks panel (OMNI-328) ----------------------------------------------------
#
# How much gasoline and crude is in storage, and where. EIA's own weekly
# survey, public. Values go out as EIA states them; the page does the
# arithmetic (the change on the week and on the year) and says so.


@dataclass(frozen=True)
class StockPlace:
    """One place stocks are counted. ``part_of`` names the row that already includes it."""

    name: str
    product: str    # gasoline | crude
    part_of: str | None = None


STOCK_PLACES: Mapping[str, StockPlace] = {
    "PET.WGTSTUS1.W": StockPlace("United States", "gasoline"),
    "PET.WGTSTP11.W": StockPlace("East Coast", "gasoline", "United States"),
    "PET.WGTST1A1.W": StockPlace("New England", "gasoline", "East Coast"),
    "PET.WGTST1B1.W": StockPlace("Central Atlantic", "gasoline", "East Coast"),
    "PET.WGTST1C1.W": StockPlace("Lower Atlantic", "gasoline", "East Coast"),
    "PET.WGTSTP21.W": StockPlace("Midwest", "gasoline", "United States"),
    "PET.WGTSTP31.W": StockPlace("Gulf Coast", "gasoline", "United States"),
    "PET.WGTSTP41.W": StockPlace("Rocky Mountain", "gasoline", "United States"),
    "PET.WGTSTP51.W": StockPlace("West Coast", "gasoline", "United States"),
    "PET.WCESTUS1.W": StockPlace("United States, commercial", "crude"),
    "PET.WCESTP11.W": StockPlace("East Coast", "crude", "United States, commercial"),
    "PET.WCESTP21.W": StockPlace("Midwest", "crude", "United States, commercial"),
    "PET.W_EPC0_SAX_YCUOK_MBBL.W": StockPlace("Cushing, Oklahoma", "crude", "Midwest"),
    "PET.WCESTP31.W": StockPlace("Gulf Coast", "crude", "United States, commercial"),
    "PET.WCESTP41.W": StockPlace("Rocky Mountain", "crude", "United States, commercial"),
    "PET.WCESTP51.W": StockPlace("West Coast", "crude", "United States, commercial"),
    "PET.WCSSTUS1.W": StockPlace("Strategic Petroleum Reserve", "crude"),
}
_US_GASOLINE = "PET.WGTSTUS1.W"
# A year and the week before it: the first week shown is the latest one's year-ago week.
WEEKS_STOCKED = 53


def stock_panel(readings: Iterable[Reading], *, generated_at: str, attribution: str,
                weeks_shown: int = WEEKS_STOCKED) -> dict[str, Any]:
    """The panel's data: the latest *weeks_shown* weeks of every place, checked public.

    Weeks are the U.S. gasoline series' own; a place silent in a week shows
    nothing for it. Each week's latest vintage (by ``known_at``) wins.
    """
    latest: dict[tuple[str, datetime.date], Reading] = {}
    for reading in readings:
        if reading.series not in STOCK_PLACES:
            raise ExportRefused(f"{reading.series}: not a stock series, so the panel never "
                                "shows it")
        key = (reading.series, reading.event_time.date())
        held = latest.get(key)
        if held is None or reading.known_at >= held.known_at:
            latest[key] = reading
    shown = sorted(week for series, week in latest if series == _US_GASOLINE)[-weeks_shown:]
    if not shown:
        raise ExportRefused("no U.S. gasoline stocks, so the panel has no weeks to show")
    places = []
    for series, place in STOCK_PLACES.items():
        values = [latest.get((series, week)) for week in shown]
        places.append({"series": series, "name": place.name, "product": place.product,
                       "part_of": place.part_of,
                       "values": [None if r is None else round(r.value) for r in values]})
    data: dict[str, Any] = {
        "generated_at": generated_at,
        "attribution": attribution,
        "unit": "Thousand Barrels",
        "what": "Stocks at the end of the week (Friday)",
        "weeks": [week.isoformat() for week in shown],
        "places": places,
    }
    check_stocks(data)
    return data


def check_stocks(data: Mapping[str, Any]) -> None:
    """Refuse panel data that names a licensed series or one outside :data:`STOCK_PLACES`."""
    check_public(data)
    unknown = sorted(str(place.get("series")) for place in data.get("places", ())
                     if place.get("series") not in STOCK_PLACES
                     or place.get("series") not in EIA_STOCK_SERIES)
    if unknown:
        raise ExportRefused(f"{', '.join(unknown)}: not a stock series")


# --- the supply card (OMNI-329) ------------------------------------------------------
#
# What moved between the five regions in a month, and where the country's oil
# came from and went. Crude and products together, EIA's own monthly figures.
# Values go out as EIA states them; the page works out the refinery gain, the
# totals and the changes on the year.

REGIONS: Mapping[int, str] = {1: "East Coast", 2: "Midwest", 3: "Gulf Coast",
                              4: "Rocky Mountain", 5: "West Coast"}
# Every pair EIA has a series for: series -> (from, to), as PADD numbers.
FLOWS: Mapping[str, tuple[int, int]] = {
    f"PET.MTTMXP{to}P{source}1.M": (source, to)
    for source, to in ((2, 1), (3, 1), (5, 1), (1, 2), (3, 2), (4, 2), (5, 2), (1, 3), (2, 3),
                       (4, 3), (5, 3), (2, 4), (3, 4), (1, 5), (2, 5), (3, 5), (4, 5))}


@dataclass(frozen=True)
class BalanceItem:
    """One total of the national balance. ``sign`` is +1 for supply and -1 for its use."""

    key: str
    sign: int


BALANCE: Mapping[str, BalanceItem] = {
    "PET.MTTFPUS1.M": BalanceItem("field_production", 1),
    "PET.MTTIMUS1.M": BalanceItem("imports", 1),
    "PET.M_EP00_YNP_NUS_MBBL.M": BalanceItem("biofuels", 1),
    "PET.MTTRPUS1.M": BalanceItem("refinery_output", 1),
    "PET.MTTRIUS1.M": BalanceItem("refinery_input", -1),
    "PET.MTTUA_NUS_1.M": BalanceItem("adjustment", 1),
    "PET.MTTUPUS1.M": BalanceItem("product_supplied", -1),
    "PET.MTTEXUS1.M": BalanceItem("exports", -1),
    "PET.MTTSCUS1.M": BalanceItem("stock_change", -1),
}
# The latest month and the same month a year before it.
MONTHS_SUPPLIED = 13
# Thousand barrels the totals may miss each other by: EIA rounds each one.
# Every month from 2009 to 2026-09 closed within 3.
BALANCE_TOLERANCE = 10


def supply_card(readings: Iterable[Reading], *, generated_at: str, attribution: str,
                months_shown: int = MONTHS_SUPPLIED) -> dict[str, Any]:
    """The card's data: the latest *months_shown* months of every flow and total.

    Months are product supplied's own, dated at their last day. A flow EIA gave
    no figure for shows nothing. A month whose totals are incomplete or do not
    add up is refused: the card says they do.
    """
    latest: dict[tuple[str, datetime.date], Reading] = {}
    for reading in readings:
        if reading.series not in FLOWS and reading.series not in BALANCE:
            raise ExportRefused(f"{reading.series}: not a supply series, so the card never "
                                "shows it")
        key = (reading.series, reading.event_time.date())
        held = latest.get(key)
        if held is None or reading.known_at >= held.known_at:
            latest[key] = reading
    shown = sorted(month for series, month in latest
                   if series == "PET.MTTUPUS1.M")[-months_shown:]
    if not shown:
        raise ExportRefused("no U.S. product supplied, so the card has no months to show")

    def values(series: str) -> list[int | None]:
        found = [latest.get((series, month)) for month in shown]
        return [None if r is None else round(r.value) for r in found]

    data: dict[str, Any] = {
        "generated_at": generated_at,
        "attribution": attribution,
        "unit": "Thousand Barrels",
        "what": "Crude oil and petroleum products, the month's total",
        "months": [month.isoformat() for month in shown],
        "flows": [{"series": series, "from": source, "to": to, "values": values(series)}
                  for series, (source, to) in FLOWS.items()],
        "regions": {str(number): name for number, name in REGIONS.items()},
        "balance": [{"series": series, "key": item.key, "values": values(series)}
                    for series, item in BALANCE.items()],
    }
    check_supply(data)
    return data


def check_supply(data: Mapping[str, Any]) -> None:
    """Refuse card data naming another series, or whose totals do not add up."""
    check_public(data)
    rows = [*data.get("flows", ()), *data.get("balance", ())]
    unknown = sorted(str(row.get("series")) for row in rows
                     if row.get("series") not in EIA_SUPPLY_SERIES
                     or (row["series"] not in FLOWS and row["series"] not in BALANCE))
    if unknown:
        raise ExportRefused(f"{', '.join(unknown)}: not a supply series")
    totals = {row["series"]: row["values"] for row in data["balance"]}
    for index, month in enumerate(data["months"]):
        parts = {series: totals[series][index] if series in totals else None
                 for series in BALANCE}
        absent = sorted(series for series, value in parts.items() if value is None)
        if absent:
            raise ExportRefused(f"{month}: no figure for {', '.join(absent)}")
        gap = sum(BALANCE[series].sign * int(value or 0) for series, value in parts.items())
        if abs(gap) > BALANCE_TOLERANCE:
            raise ExportRefused(f"{month}: supply and its use differ by {gap} thousand barrels")


# --- what all of them take from EIA's bulk file -------------------------------------

# Values read per series: enough for the page, with room for a missing week or month.
_VALUES_READ = max(WEEKS_MAPPED, WEEKS_STOCKED) + 8


def bulk_readings(bulk: pathlib.Path, fetched_at: datetime.datetime,
                  declared: Collection[str], rules: SourceRules) -> tuple[list[Reading], str]:
    """The *declared* series' recent values, through the door, and the attribution EIA asks for.

    Each value is taken as known when it was fetched: the page shows what is
    out now, and no replay reads it.
    """
    fetched, updated = read_eia_bulk(bulk, declared)
    missing = sorted(set(declared) - {f.series for f in fetched})
    if missing:
        raise ExportRefused(f"missing from the bulk file: {', '.join(missing)}")
    known_at = fetched_at.isoformat()
    out: list[Reading] = []
    for series in fetched:
        dated = [(period, value) for period, value in series.values
                 if isinstance(period, datetime.datetime)]
        recent = sorted(dated, key=lambda pair: pair[0])[-_VALUES_READ:]
        result = sanitise([{"series": series.series, "value": value,
                            "event_time": period.isoformat(), "known_at": known_at,
                            "unit": series.unit} for period, value in recent], rules)
        if result.rejections:
            first = result.rejections[0]
            raise ExportRefused(f"{series.series}: {len(result.rejections)} value(s) refused, "
                                f"first: {first.reason}: {first.detail}")
        out.extend(result.readings)
    return out, eia_attribution(updated, fetched_at)


def check_fresh(dates: list[str], now: datetime.datetime, max_age_days: int) -> None:
    """Refuse page data whose newest date is more than *max_age_days* before *now* (OMNI-319).

    A scheduled refresh that keeps deploying the same old week would look
    alive; failing makes the job red, so a human hears of it.
    """
    newest = datetime.date.fromisoformat(dates[-1])
    age = (now.date() - newest).days
    if age > max_age_days:
        raise ExportRefused(f"the newest figure, for {newest}, is {age} days old "
                            f"(more than {max_age_days}): has EIA stopped publishing?")


# --- the sensors view (OMNI-332) ------------------------------------------------------
#
# How late each number arrives, which places we have numbers for, and what the
# door accepts. Computed from the adapters' own declarations and the traces'
# two times. No value of any series is read into the page data.

LEVELS: Mapping[str, str] = {"national": "Nation", "region": "Region", "subregion": "Subregion",
                             "state": "State", "city": "City or hub"}
# What a feed is for: the exams, the outage signal, our record alone, or this page alone.
EXAMS, EVENTS, RECORD, PAGE = "exams", "events", "record", "page"


@dataclass(frozen=True)
class Feed:
    """One kind of figure from one report: its series, and what each one covers."""

    key: str
    name: str
    report: str                                  # the publication it comes from
    cadence: str                                 # daily | weekly | monthly
    use: str                                     # EXAMS | EVENTS | RECORD | PAGE
    series: Mapping[str, tuple[str, str]]        # id -> (name, a key of LEVELS)


_WEEKLY_REPORT = "Weekly Petroleum Status Report"
_WEST_COAST_GASOLINE = "PET.WGTSTP51.W"          # in both traces; the exams read EIA's own
_OUTSIDE_CALIFORNIA = "PET.EMM_EPMR_PTE_R5XCA_DPG.W"   # on the map too; counted once, here
_BALANCE_NAMES: Mapping[str, str] = {
    "field_production": "Field production", "imports": "Imports", "biofuels": "Biofuel plants",
    "refinery_output": "Refinery output", "refinery_input": "Refinery input",
    "adjustment": "EIA's adjustment", "product_supplied": "Product supplied",
    "exports": "Exports", "stock_change": "Stock change"}


def _stock_level(place: StockPlace) -> str:
    if place.name == "Cushing, Oklahoma":
        return "city"
    if place.part_of is None or place.name.startswith("United States"):
        return "national"
    return "region" if place.part_of.startswith("United States") else "subregion"


FEEDS: tuple[Feed, ...] = (
    Feed("retail", "Gasoline at the pump", "Gasoline and Diesel Fuel Update", "weekly", EXAMS, {
        "PET.EMM_EPMRR_PTE_NUS_DPG.W": ("United States", "national"),
        "PET.EMM_EPMRR_PTE_SCA_DPG.W": ("California", "state"),
        _OUTSIDE_CALIFORNIA: ("West Coast except California", "subregion"),
        "PET.EMM_EPMRR_PTE_Y05LA_DPG.W": ("Los Angeles", "city"),
        "PET.EMM_EPMRR_PTE_Y05SF_DPG.W": ("San Francisco", "city")}),
    Feed("spot", "Wholesale gasoline, spot", "Spot Prices", "daily", EXAMS, {
        "PET.EER_EPMRR_PF4_Y05LA_DPG.D": ("Los Angeles", "city")}),
    Feed("refineries", "Refinery use", _WEEKLY_REPORT, "weekly", EVENTS, {
        "PET.W_NA_YUP_R50_PER.W": ("West Coast", "region")}),
    Feed("west_coast_stocks", "West Coast gasoline stocks", _WEEKLY_REPORT, "weekly", EXAMS, {
        _WEST_COAST_GASOLINE: ("West Coast", "region")}),
    Feed("stocks", "Fuel stocks elsewhere", _WEEKLY_REPORT, "weekly", RECORD, {
        series: (f"{place.name}, {place.product}", _stock_level(place))
        for series, place in STOCK_PLACES.items() if series != _WEST_COAST_GASOLINE}),
    Feed("supply", "Movements and supply", "Petroleum Supply Monthly", "monthly", RECORD, {
        **{series: (f"{REGIONS[source]} to {REGIONS[to]}", "region")
           for series, (source, to) in FLOWS.items()},
        **{series: (_BALANCE_NAMES[item.key], "national") for series, item in BALANCE.items()}}),
    Feed("map", "Prices on the map", "Gasoline and Diesel Fuel Update", "weekly", PAGE, {
        series: (MAP_AREAS[code].name, MAP_AREAS[code].kind)
        for series, code in MAP_SERIES.items() if series != _OUTSIDE_CALIFORNIA}),
)
# Every series a trace keeps, as its adapter declares it.
KEPT_SERIES: Mapping[str, EIASeries] = {**EIA_SUPPLY_SERIES, **EIA_STOCK_SERIES, **EIA_SERIES}


@dataclass(frozen=True)
class FirstSeen:
    """When a trace's captures ran, and how old each value was when one first saw it."""

    captures: tuple[datetime.datetime, ...]
    days: Mapping[str, tuple[float, ...]]        # series -> days, one per watched period


def _days(later: datetime.datetime, earlier: datetime.datetime) -> float:
    return (later - earlier).total_seconds() / 86_400


def first_seen(lines: Sequence[Mapping[str, Any]], rules: SourceRules) -> FirstSeen:
    """How long after its period each value of a trace was first seen. Pure.

    Only values a capture watched arrive: one with a reconstructed ``known_at``
    says what we assume, not what we saw. A revision is not a first sight.
    """
    sensor_trace.read_back(lines, rules)         # refuses a trace the door would not pass
    captures = tuple(parse_event_time(line["fetched_at"], where="fetched_at")
                     for line in lines if line["kind"] == "capture")
    met: set[tuple[str, datetime.datetime]] = set()
    days: dict[str, list[float]] = {}
    for line in lines:
        if line["kind"] != "reading":
            continue
        period = parse_event_time(line["event_time"], where="event_time")
        if (line["series"], period) in met:
            continue
        met.add((line["series"], period))
        if not line["reconstructed"]:
            known = parse_event_time(line["known_at"], where="known_at")
            days.setdefault(line["series"], []).append(_days(known, period))
    return FirstSeen(captures, {series: tuple(found) for series, found in days.items()})


def assumed_lag(series: str, cadence: str) -> tuple[float, float]:
    """The shortest and longest time after its period a value is taken to be out, in days."""
    # A daily price's wait depends on its weekday. January: no clock change.
    monday = datetime.datetime(2026, 1, 5, tzinfo=EASTERN)
    periods = [monday + datetime.timedelta(days=n) for n in range(5 if cadence == "daily" else 1)]
    lags = [_days(eia_published(series, period, KEPT_SERIES), period) for period in periods]
    return round(min(lags), 1), round(max(lags), 1)


def _seen(feed: Feed, traces: Sequence[FirstSeen]) -> dict[str, Any] | None:
    days = [day for trace in traces for series in feed.series
            for day in trace.days.get(series, ())]
    if not days:
        return None
    return {"values": len(days), "min": round(min(days), 1),
            "median": round(statistics.median(days), 1), "max": round(max(days), 1)}


def _feed_row(feed: Feed, traces: Sequence[FirstSeen]) -> dict[str, Any]:
    rows = []
    for series, (name, level) in feed.series.items():
        rule = MAP_RULES.series[series] if feed.use == PAGE else KEPT_SERIES[series].rule
        rows.append({"id": None if series in LICENSED_SERIES else series, "name": name,
                     "level": level, "unit": rule.unit, "low": rule.minimum,
                     "high": rule.maximum})
    lags = [assumed_lag(series, feed.cadence) for series in feed.series if feed.use != PAGE]
    return {"key": feed.key, "name": feed.name, "report": feed.report, "cadence": feed.cadence,
            "use": feed.use, "licensed": any(series in LICENSED_SERIES for series in feed.series),
            "assumed": [min(low for low, _ in lags), max(high for _, high in lags)]
            if lags else None,
            "seen": _seen(feed, traces), "series": rows}


def sensors_view(eia: FirstSeen, beside: Sequence[FirstSeen] = (), *,
                 generated_at: str) -> dict[str, Any]:
    """The sensors view's data: every feed, its lag, and how many series cover each level.

    *eia* is the exams' trace and *beside* the others. A series two traces hold
    counts once, from the exams' trace.
    """
    shown = [series for feed in FEEDS for series in feed.series]
    declared = set(KEPT_SERIES) | set(MAP_SERIES)
    if len(shown) != len(set(shown)) or set(shown) != declared:
        wrong = {series for series in shown if shown.count(series) > 1} | declared ^ set(shown)
        raise ExportRefused(f"{', '.join(sorted(wrong))}: each declared series belongs to "
                            "exactly one feed of the sensors view")
    if not eia.captures:
        raise ExportRefused("the trace holds no capture, so there is no lag to show")
    others = [FirstSeen(trace.captures, {series: days for series, days in trace.days.items()
                                         if series not in EIA_SERIES}) for trace in beside]
    feeds = [_feed_row(feed, [eia, *others]) for feed in FEEDS]
    data: dict[str, Any] = {
        "generated_at": generated_at,
        "captures": {"count": len(eia.captures),
                     "first": min(eia.captures).date().isoformat(),
                     "last": max(eia.captures).date().isoformat()},
        "levels": [{"name": name, **{side: sum(
            1 for feed in FEEDS if (feed.use == PAGE) == (side == "page")
            for _, at in feed.series.values() if at == level) for side in ("kept", "page")}}
            for level, name in LEVELS.items()],
        "feeds": feeds,
    }
    check_public(data)
    return data
