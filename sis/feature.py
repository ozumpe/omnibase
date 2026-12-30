"""sis.feature — a feature branch: when it is finished, and what its PR says (OMNI-130).

Pure. A feature is the unit a human reviews: several steps, each a candidate
that passed the gauntlet and was committed to an agent-owned branch, then one
PR to the base branch (``develop``). It is finished after ``N`` accepted steps
(``loop.feature_max_steps``), or sooner, when a step finds no further gain; with
``loop.feature_dynamic_size`` on, the steps' gains decide instead, under a hard
cap (:func:`finished_by_size`, OMNI-134). A
Class-2 feature (OMNI-147) is *built* rather than optimised: it is finished by
its first step, the first candidate that passes every gate, and the attempts
before it are notes the next prompt sees.

The state is a plain dict, so it can cross Ray actor boundaries:
``{"branch", "story", "steps": [...], "attempts": [...], "rejected": [...]}``.
A feature with no step yet holds only notes: the attempts before its first
passing step, for a Class-1 target too (OMNI-127), so a rejection at the base
reaches the next prompt and an identical resubmission is not judged again.

Every step's commit carries the plan it belongs to and its timings as
trailers (:func:`step_message`), so a feature a process left half built can be
rebuilt from its branch alone (:func:`resumable_feature`, OMNI-135).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sis import episodic, verdict
from sis.ports import BranchState, PullRequest
from sis.verdict import Verdict

# How many earlier attempts a proposer is shown. Enough to stop it repeating
# itself (the second AWS run resubmitted byte-identical code, OMNI-127), few
# enough to keep the prompt about the code.
MAX_NOTES = 5

# How many rejected candidates a feature remembers by sha (OMNI-127). A sha is
# small, and a proposer that cycles between a few answers is caught as well.
MAX_REJECTED = 20

# The verdicts that were not the candidate's: a broken sandbox or a machine too
# loaded to finish. The same code deserves another run once the harness is well.
_NOT_THE_CANDIDATES = frozenset({"harness", "timeout"})

# What :func:`resubmitted` puts after a verdict it repeats.
_RESUBMITTED = "[resubmitted:"


BRANCH_PREFIX = "feature/"


def feature_branch(story_id: str) -> str:
    """A feature's branch is named after the story of its first step."""
    return f"{BRANCH_PREFIX}{story_id.lower()}"


def awaiting_decision(prs: Iterable[PullRequest]) -> list[PullRequest]:
    """The open PRs that are the loop's own, in the order given (OMNI-136).

    One of these is a human decision the loop must wait for, whichever
    process or box opened it. Matched on the branch namespace the loop has
    always used (``feature/<story>``, before and after OMNI-130). Erring
    towards holding is the safe side: a human's PR from a ``feature/`` branch
    makes the loop wait, while a missed agent PR is what opened #14 beside
    #13 on ``testrun``.
    """
    return [pr for pr in prs if pr.branch.startswith(BRANCH_PREFIX)]


_TITLE = re.compile(r"(?:Optimise|Build) (?P<contract>[\w-]+): \d+ steps? \("
                    r"|Roll back (?P<rolled>[\w-]+): ")


def contract_from_title(title: str, known: Iterable[str]) -> str | None:
    """The contract a feature PR's title names (see :func:`pr_title`), if *known*.

    A rollback's title (:func:`sis.rollback.title`) names one too.

    Only a registered name comes back: a title is text a human can edit, and
    an unknown name would only be a lookup that finds nothing later.
    """
    match = _TITLE.match(title)
    name = (match["contract"] or match["rolled"]) if match else None
    return name if name in set(known) else None


def holds(pr_contract: str | None, running: str, *, per_contract: bool) -> bool:
    """Whether a PR open for *pr_contract* holds a run of *running* (OMNI-142). Pure.

    Off (``loop.hold_per_contract``, the default) every open PR of the loop's
    holds every contract. On, only its own; a PR whose contract cannot be
    read from its title (:func:`contract_from_title`) still holds them all,
    since erring towards holding is the safe side.
    """
    return not per_contract or not pr_contract or pr_contract == running


def holding(prs: Iterable[PullRequest], running: str, known: Iterable[str], *,
            per_contract: bool) -> list[PullRequest]:
    """The open PRs, in the order given, that hold a run of *running*. Pure.

    Each PR's contract is read from its title; see :func:`holds`.
    """
    names = list(known)
    return [pr for pr in prs
            if holds(contract_from_title(pr.title, names), running, per_contract=per_contract)]


def new_feature(branch: str, story_id: str) -> dict[str, Any]:
    return {"branch": branch, "story": story_id, "steps": [], "attempts": [], "rejected": []}


def ends_feature(judged: Verdict | None) -> bool:
    """Whether a rejection means the feature's head cannot be beaten.

    That is the feature's natural end, not a failure of it: nothing to
    improve (a no-op), no measurable gain (an inconclusive benchmark), or a
    gain below the margin (the benchmark's "no improvement"). An inconclusive
    backtest is not one: it says the held-out history could not confirm this
    forecast, nothing about the head (OMNI-216).
    """
    return (judged is not None and judged.gate != "backtest_inconclusive"
            and (judged.kind == "neutral" or judged.gate == "benchmark"))


def finds_no_gain(feature: dict[str, Any] | None, judged: Verdict | None) -> bool:
    """Whether a rejected step says the *base* cannot be beaten (OMNI-138). Pure.

    With no feature in progress, a step starts from the base branch's head; a
    verdict that would end a feature (:func:`ends_feature`) then means the
    target has converged. That is not a failure of the loop, and filing a bug
    and counting it toward the breaker is how a finished ``sum_of_divisors``
    tripped the breaker in the fourth AWS run. Inside a feature the same
    verdict ends the feature instead, and its PR opens. A feature with no step
    yet only holds notes (OMNI-127): its step started from the base too.
    """
    return (feature is None or not feature["steps"]) and ends_feature(judged)


def is_full(feature: dict[str, Any], max_steps: int) -> bool:
    return len(feature["steps"]) >= max(1, max_steps)


@dataclass(frozen=True)
class Sizing:
    """When a feature has enough steps (``loop.feature_*``, OMNI-134).

    *dynamic* off is the fixed rule: ``max_steps`` accepted steps. On, the
    steps' own gains decide, under a *hard_cap* a human can still review in
    one sitting: a step that gains less than *min_gain* (a fraction of its
    baseline) ends the feature, and so do three gains in a row that shrink.
    """

    max_steps: int
    dynamic: bool = False
    hard_cap: int = 8
    min_gain: float = 0.05


def step_gains(feature: dict[str, Any]) -> list[float] | None:
    """Each step's gain, ``1 - candidate/baseline``; None if a step has no timing. Pure."""
    gains: list[float] = []
    for step in feature["steps"]:
        baseline, candidate = step.get("baseline_s"), step.get("candidate_s")
        if candidate is None or not baseline:
            return None
        gains.append(1 - float(candidate) / float(baseline))
    return gains


def finished_by_size(feature: dict[str, Any], sizing: Sizing) -> str | None:
    """Why *feature* has enough steps now, or None to take another. Pure.

    The reason is the PR's "Finished because". Off, it is today's fixed rule
    word for word. On, a feature whose steps have no timings falls back to
    the fixed rule, and the hard cap holds whatever the gains say.
    """
    n = len(feature["steps"])
    fixed = (f"{n} of {sizing.max_steps} steps" if n >= max(1, sizing.max_steps) else None)
    if not sizing.dynamic:
        return fixed
    cap = max(1, sizing.hard_cap)
    if n >= cap:
        return f"{n} steps, the hard cap (dynamic size)"
    gains = step_gains(feature)
    if gains is None:
        return fixed if n >= min(max(1, sizing.max_steps), cap) else None
    if not gains:
        return None
    if gains[-1] < sizing.min_gain:
        return (f"step {n} gained {gains[-1]:.1%}, under the {sizing.min_gain:.1%} "
                "a step must gain (dynamic size)")
    if len(gains) >= 3 and gains[-1] < gains[-2] < gains[-3]:
        shown = ", ".join(f"{g:.1%}" for g in gains[-3:])
        return f"gains shrinking step after step ({shown}) (dynamic size)"
    return None


def with_step(feature: dict[str, Any], story_id: str, baseline_s: float,
              candidate_s: float | None, *, model: str | None = None,
              model_recorded: bool = True) -> dict[str, Any]:
    """*feature* with one more committed step, and a note the next prompt sees."""
    gain = (f"{(1 - candidate_s / baseline_s) * 100:.1f}% faster"
            if candidate_s is not None and baseline_s else "accepted")
    step = {"story": story_id, "baseline_s": baseline_s, "candidate_s": candidate_s,
            "model": model, "model_recorded": model_recorded}
    # A step that passed the gauntlet is the revision a review asked for, if
    # one was asked for: its findings are answered by the next review, not kept.
    state = review_state(feature)
    revised = ({**feature, "review": {**state, "findings": []}}
               if state["findings"] else feature)
    return with_note({**revised, "steps": [*feature["steps"], step]},
                     f"step {len(feature['steps']) + 1} accepted: {gain}")


def step_models(feature: Mapping[str, Any]) -> tuple[tuple[str, ...], bool]:
    """The models that wrote *feature*'s committed steps, and whether any is unknown. Pure.

    Returns ``(models, unknown)`` (OMNI-291): *models* lists each non-stub model
    recorded on ``feature["steps"]`` in commit order; *unknown* is True when at
    least one committed step came from a commit that recorded no ``Sis-Model``
    trailer at all.
    """
    steps = feature.get("steps") or ()
    models = tuple(dict.fromkeys(str(s["model"]) for s in steps if s.get("model")))
    unknown = bool(steps) and any(not s.get("model_recorded", True) for s in steps)
    return models, unknown


def with_rejection(feature: dict[str, Any], candidate_sha: str, baseline_sha: str,
                   judged: Verdict) -> dict[str, Any]:
    """*feature* remembering a rejected candidate (OMNI-127, L46). Pure.

    A note for the next prompt, and the candidate's sha against the baseline it
    was judged on, so :func:`rejected_before` can answer a resubmission without
    a second run. A verdict that was not the candidate's is only noted.
    """
    noted = with_note(feature, f"rejected: {judged.detail}")
    if judged.gate in _NOT_THE_CANDIDATES:
        return noted
    entry = {"candidate": candidate_sha, "baseline": baseline_sha, "reason": judged.detail,
             verdict.KEY: judged.to_dict()}
    return {**noted, "rejected": _remember(feature, entry)}


def _remember(feature: Mapping[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The last :data:`MAX_REJECTED` rejections, and every version a person took back."""
    kept = [*feature.get("rejected", []), entry]
    judged = [e for e in kept if not e.get(verdict.TAKEN_BACK)]
    return [e for e in kept if e.get(verdict.TAKEN_BACK)] + judged[-MAX_REJECTED:]


def with_taken_back(feature: dict[str, Any], earlier: Iterable[Mapping[str, Any]],
                    contract: str) -> dict[str, Any]:
    """*feature* knowing which merged versions of *contract* a person took back. Pure.

    From the entries :func:`sis.rollback.taken_back` made of the log. Unlike a
    gate's rejection, one holds against every baseline (OMNI-359).
    """
    known = {e["candidate"] for e in feature.get("rejected", []) if e.get(verdict.TAKEN_BACK)}
    for entry in earlier:
        if (not entry.get(verdict.TAKEN_BACK) or entry["contract"] != contract
                or entry["candidate"] in known):
            continue
        known.add(entry["candidate"])
        feature = {**with_note(feature, str(entry["reason"])),
                   "rejected": _remember(feature, dict(entry))}
    return feature


def rejected_before(feature: Mapping[str, Any] | None, candidate_sha: str,
                    baseline_sha: str) -> Verdict | None:
    """Why this candidate was rejected against this baseline before, if it was. Pure.

    The second AWS run paid for, sandboxed and benchmarked byte-identical code
    twice, and rejected it twice for the same reason (OMNI-127). The proposal
    is paid for either way; the second run is not needed. A feature saved
    before OMNI-127 has no record, and so no answer. One saved before
    OMNI-208 has no typed verdict, and its reason is read as a record.
    """
    for entry in reversed((feature or {}).get("rejected", [])):
        if entry["candidate"] == candidate_sha and (
                entry["baseline"] == baseline_sha or entry.get(verdict.TAKEN_BACK)):
            return verdict.read(entry) or Verdict.of("unknown", str(entry["reason"]))
    return None


def earlier_rejections(events: Iterable[episodic.EpisodicEvent]) -> list[dict[str, Any]]:
    """The rejections a log recorded with the baseline they were judged on. Pure.

    What a new box needs from earlier runs' logs (OMNI-189): an ephemeral box
    starts with an empty SelfModel, so the memory :func:`with_rejection` keeps
    is gone, and a converged target would pay to judge last run's candidates
    again.
    Only a record with both shas and a verdict counts, the last
    :data:`MAX_REJECTED` of each contract, oldest first. A verdict that was
    not the candidate's is left out, as :func:`with_rejection` leaves it out,
    and so is a resubmission: the record it repeats is already there. A
    candidate judged on a baseline counts once, at its first record, however
    many logs repeat it.
    """
    by_contract: dict[str, list[dict[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for event in events:
        reason = event.reject_reason
        if not (event.contract and event.candidate_sha and event.baseline_sha and reason):
            continue
        key = (event.contract, event.candidate_sha, event.baseline_sha)
        if key in seen:
            continue
        # A record: its gate as the log wrote it, or as its reason reads.
        gate = event.reject_gate or verdict.legacy_gate(reason)
        if (_RESUBMITTED in reason or gate in _NOT_THE_CANDIDATES
                or gate == verdict.TAKEN_BACK):
            continue
        entry: dict[str, Any] = {"contract": event.contract, "candidate": event.candidate_sha,
                                 "baseline": event.baseline_sha, "reason": reason}
        if gate:
            entry[verdict.KEY] = Verdict.of(gate, reason).to_dict()
        seen.add(key)
        by_contract.setdefault(event.contract, []).append(entry)
    return [entry for entries in by_contract.values() for entry in entries[-MAX_REJECTED:]]


def with_earlier_runs(feature: dict[str, Any], earlier: Iterable[Mapping[str, Any]],
                      contract: str, baseline_sha: str) -> dict[str, Any]:
    """*feature* remembering earlier runs' rejections of *contract* at this baseline. Pure.

    Each one becomes a note the next prompt sees and an entry
    :func:`rejected_before` answers from, as if this run had judged it
    (OMNI-189). One the feature remembers already is not added twice: this
    run's own log is among the records *earlier* is read from.
    """
    known = {(entry["candidate"], entry["baseline"]) for entry in feature.get("rejected", [])}
    for entry in earlier:
        key = (entry["candidate"], entry["baseline"])
        if entry["contract"] != contract or entry["baseline"] != baseline_sha or key in known:
            continue
        known.add(key)
        noted = with_note(feature, f"rejected in an earlier run: {entry['reason']}")
        remembered = {"candidate": key[0], "baseline": key[1], "reason": entry["reason"]}
        if verdict.KEY in entry:
            remembered[verdict.KEY] = entry[verdict.KEY]
        feature = {**noted, "rejected": _remember(feature, remembered)}
    return feature


def resubmitted(judged: Verdict) -> Verdict:
    """The verdict for a resubmission of a candidate rejected with *judged*. Pure.

    The same gate and kind, its sentence marked as a repeat: a converged
    target that keeps proposing the same module must still stop politely
    (OMNI-138), not trip the breaker on duplicates. A version a person took
    back was not rejected by a gate, so its own sentence stands.
    """
    if judged.gate == verdict.TAKEN_BACK:
        return judged
    return Verdict.of(judged.gate, f"{judged.detail} {_RESUBMITTED} identical to a candidate "
                                   "already rejected against this baseline, not judged again]")


def review_state(feature: Mapping[str, Any] | None) -> dict[str, Any]:
    """The feature's review so far (OMNI-131): rounds held, and open findings. Pure.

    ``{"rounds": n, "findings": [...]}``; a feature saved before OMNI-131, or
    rebuilt from its branch after a restart, has none, and is reviewed afresh.
    """
    state = (feature or {}).get("review") or {}
    return {"rounds": int(state.get("rounds", 0)), "findings": list(state.get("findings", []))}


def needs_revision(feature: Mapping[str, Any] | None) -> bool:
    """Whether the feature's head was sent back by its review and not yet revised."""
    return bool(review_state(feature)["findings"])


def with_review(feature: dict[str, Any], *, approved: bool,
                findings: Iterable[str]) -> dict[str, Any]:
    """*feature* after one more review round. Pure.

    A rejection keeps its findings until a revision passes the gauntlet
    (:func:`with_step` clears them), and leaves a note the next prompt sees.
    """
    state = review_state(feature)
    rounds = state["rounds"] + 1
    open_findings = [] if approved else list(findings)
    reviewed = {**feature, "review": {"rounds": rounds, "findings": open_findings}}
    if approved:
        return with_note(reviewed, f"review round {rounds}: approved")
    return with_note(reviewed, f"review round {rounds}: changes requested "
                               f"({len(open_findings)} finding(s))")


def with_note(feature: dict[str, Any], note: str) -> dict[str, Any]:
    """*feature* remembering *note* (the last :data:`MAX_NOTES` only)."""
    notes = [*feature["attempts"], " ".join(note.split())[:300]]
    return {**feature, "attempts": notes[-MAX_NOTES:]}


_TRAILER = re.compile(r"^(Sis-[A-Za-z-]+): (\S+)[ \t]*$", re.MULTILINE)
_ID = re.compile(r"[\w.-]{1,64}")


def step_message(contract_name: str, plan: Mapping[str, Any], step: int,
                 baseline_s: float, candidate_s: float | None, *,
                 building: bool = False, model: str | None = None) -> str:
    """The commit message of a feature's step: a subject, then trailers (OMNI-135).

    The trailers are what :func:`parse_step` reads back after a restart: the
    contract, the plan the step worked under, its timings for the PR's
    evidence table, and the model that authored it (``none`` for the stub,
    OMNI-291). A built feature (*building*) has no timings: its step records a
    baseline of 0 and no candidate time.
    """
    story = plan["feature_story_id"]
    recorded_model = "none" if not model else "".join(model.split())
    return "\n".join([
        f"Step {step}: {'build' if building else 'optimise'} {contract_name} ({story})",
        "",
        f"Sis-Contract: {contract_name}",
        f"Sis-Story: {story}",
        f"Sis-Spec: {plan['spec_id']}",
        f"Sis-Epic: {plan['epic_id']}",
        f"Sis-Baseline-S: {baseline_s!r}",
        f"Sis-Candidate-S: {'none' if candidate_s is None else repr(candidate_s)}",
        f"Sis-Model: {recorded_model}",
    ])


def _seconds(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def parse_step(message: str) -> dict[str, Any] | None:
    """A step commit's trailers (see :func:`step_message`), or None. Pure.

    None for anything else, including a commit a human pushed to the branch:
    a commit message is text anyone with push access writes, so every field
    is checked, and a malformed one means "not a loop step".
    """
    trailers = dict(_TRAILER.findall(message))
    ids = [trailers.get(k, "") for k in ("Sis-Contract", "Sis-Story", "Sis-Spec", "Sis-Epic")]
    if not all(_ID.fullmatch(i) for i in ids):
        return None
    baseline = _seconds(trailers.get("Sis-Baseline-S", ""))
    raw_candidate = trailers.get("Sis-Candidate-S", "")
    candidate = None if raw_candidate == "none" else _seconds(raw_candidate)
    if baseline is None or (candidate is None and raw_candidate != "none"):
        return None
    contract_name, story, spec, epic = ids
    has_model = "Sis-Model" in trailers
    raw_model = trailers.get("Sis-Model", "")
    model = None if raw_model in ("", "none") else raw_model
    return {"contract": contract_name, "story": story, "spec": spec, "epic": epic,
            "baseline_s": baseline, "candidate_s": candidate,
            "model": model, "model_recorded": has_model}


def resumable_feature(
    contract_name: str, branches: Iterable[BranchState]
) -> dict[str, Any] | None:
    """The unfinished feature *contract_name* should carry on with, or None. Pure.

    Returns ``{"feature": ..., "plan": ...}``, rebuilt from the branch's
    commits (OMNI-135). A branch qualifies only if every commit on it is one
    of this contract's steps under one plan, and the base has not moved since
    it forked: those steps were measured against a base that is no longer
    there. Of several, the one with the most steps wins, then the name, so
    the choice does not depend on listing order.
    """
    found: list[tuple[int, str, list[dict[str, Any]]]] = []
    for branch in branches:
        if branch.behind_by or not branch.name.startswith(BRANCH_PREFIX):
            continue
        parsed = [parse_step(m) for m in branch.messages]
        steps = [s for s in parsed if s is not None]
        if not steps or len(steps) != len(parsed):
            continue
        if {(s["contract"], s["story"], s["spec"], s["epic"]) for s in steps} != {
                (contract_name, steps[0]["story"], steps[0]["spec"], steps[0]["epic"])}:
            continue
        found.append((len(steps), branch.name, steps))
    if not found:
        return None
    _, name, steps = max(found, key=lambda f: (f[0], f[1]))
    first = steps[0]
    feature = new_feature(name, first["story"])
    for s in steps:
        feature = with_step(feature, s["story"], s["baseline_s"], s["candidate_s"],
                            model=s.get("model"),
                            model_recorded=bool(s.get("model_recorded", False)))
    plan = {"spec_id": first["spec"], "epic_id": first["epic"],
            "feature_story_id": first["story"]}
    return {"feature": feature, "plan": plan}


def pr_title(contract_name: str, feature: dict[str, Any], *, building: bool = False) -> str:
    n = len(feature["steps"])
    verb = "Build" if building else "Optimise"
    return f"{verb} {contract_name}: {n} step{'s' if n != 1 else ''} ({feature['story']})"


def pr_body(contract_name: str, feature: dict[str, Any], finished_because: str, *,
            building: bool = False, review: str = "") -> str:
    """The evidence a reviewer reads: every step, and why the feature stopped.

    A built feature has no timings to show, so its body says which gates passed
    and what the attempts before it were rejected for. *review* is the agent's
    approving review (OMNI-131), recorded on the PR it let open.
    """
    reviewed = [review, ""] if review else []
    if building:
        earlier = [n for n in feature["attempts"]
                   if not n.startswith(("step ", "review round "))]
        return "\n".join([
            f"Feature for contract `{contract_name}`, built from its spec (OMNI-147). "
            "The module passed every gate the contract names: types, the public API, "
            "the acceptance tests, the domain laws on generated inputs, and any "
            "recorded history.",
            "",
            *([f"Attempts before it ({len(earlier)} shown, most recent last):", "",
               *(f"- {n}" for n in earlier), ""] if earlier else []),
            f"Finished because: {finished_because}.",
            "",
            *reviewed,
            "Automated proposal. Human review and merge required.",
        ])
    rows = [
        f"| {i} | {s['story']} | {s['baseline_s']:.6f}s | "
        + (f"{s['candidate_s']:.6f}s |" if s["candidate_s"] is not None else "– |")
        for i, s in enumerate(feature["steps"], 1)
    ]
    return "\n".join([
        f"Feature for contract `{contract_name}`: {len(feature['steps'])} committed "
        "step(s), each passed the gauntlet before it was committed (OMNI-130).",
        "",
        "| Step | Story | Baseline | Candidate |",
        "|---|---|---|---|",
        *rows,
        "",
        f"Finished because: {finished_because}.",
        "",
        *reviewed,
        "Automated proposal. Human review and merge required.",
    ])
