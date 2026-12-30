"""sis.org — bootstrap the actor org and drive one intake→deploy cycle.

This wires the roles onto the control loop exactly as ACTORS.md maps them:

    budget/goal gate   → CEO
    spec / design      → PM (+ Designer), in Confluence
    plan (epics)       → CTO, in Jira
    propose / implement→ SWE, on a feature branch (reuses proposer+gauntlet)
    verify             → QA + the deterministic gauntlet
    canary deploy      → DevOps via the Cloud port (green slot)
    promote / rollback → human PR merge, observed & applied by DevOps / DevOps
    circuit breaker    → CEO authority

Everything is coordinated through durable artifacts in the shared Workspace,
and every handoff is recorded in the SelfModel provenance graph.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import math
import pathlib
import sys
import traceback
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

import ray

from sis import (
    config,
    cost,
    episodic,
    gauntlet,
    holdout,
    llm,
    memorised,
    parallel,
    promotion,
    review,
    rollback,
    sensor_sources,
    staged_cycle,
    staged_exam,
    verdict,
    workbench,
)
from sis import feature as feature_mod
from sis.brakes import ceo_config_from_env, ensure_brake_persistence, unreadable_brake_state
from sis.contract import REGISTERED_CONTRACTS, FeatureContract, default_contract
from sis.ports import PullRequest, Severity, VersionControl
from sis.proposer import Proposal
from sis.roles import (
    CEO,
    CTO,
    PM,
    QA,
    SWE,
    Designer,
    DevOps,
    Proposer,
)
from sis.self_model import get_self_model
from sis.settings import cached_settings, space_keys
from sis.version import code_version
from sis.workspace import get_workspace

CHARTER_TEXT = (
    "omnibase charter: make the server itself self-improving on a trivial internal "
    "target — receive a spec, generate code, validate it through the gauntlet, deploy "
    "it safely, and roll back on regression — before it models anything external. "
    "Hard constraints: the gauntlet is the only place generated code runs; the loop "
    "never merges to main or promotes to live; spend stays under the CEO's brakes."
)


# All detached actors share one namespace so a persistent/AWS cluster finds them
# across runs instead of duplicating them into fresh anonymous namespaces (M2).
NAMESPACE = "sis"

# The CEO is looked up by name from outside a cycle — the operator console reads
# its brakes (OMNI-28) — so the registered name is a constant rather than a
# literal repeated at each lookup site, which is how the two come to disagree.
CEO_NAME = "CEO"

# What the CEO reserves for one cycle before it spends (OMNI-157), at least.
# It covers a proposal and its review both run to their token limits
# (proposer.output_limit, review.MAX_TOKENS) on the default model, or the last
# cycle under the cap can overshoot it (OMNI-218). A real proposer on a dearer
# model or a higher output_limit reserves its own worst case instead
# (proposal_estimate_usd, OMNI-268).
DEFAULT_ESTIMATE_USD = 0.6

# A generous prompt for each of the two calls a proposal leads to (the
# proposal and its review), billed at the cache-write rate: the input side of
# the reservations below and of DEFAULT_ESTIMATE_USD.
_PROMPT_ALLOWANCE = 2 * 6000 * 1.25


# How long bootstrap waits for the role actors' __init__ to finish (OMNI-268).
# Generous: a cold Ray worker on a small box takes seconds, not minutes.
READY_TIMEOUT_S = 300.0


def wait_ready(handles: Mapping[str, Any], timeout_s: float) -> None:
    """Return once every actor in *handles* has finished its ``__init__``.

    Raises RuntimeError naming the actors still not ready after *timeout_s*,
    and re-raises an exception one of them raised while starting.
    """
    refs = {name: handle.__ray_ready__.remote() for name, handle in handles.items()}
    ready, _ = ray.wait(list(refs.values()), num_returns=len(refs), timeout=timeout_s)
    late = sorted(name for name, ref in refs.items() if ref not in ready)
    if late:
        raise RuntimeError(f"bootstrap: {', '.join(late)} not ready after {timeout_s:g}s; "
                           "see the Ray worker logs for a stuck or crashing __init__")
    ray.get(ready)


def retry_estimate_usd(output_limit: int, model: str | None = None) -> float:
    """What the CEO reserves before retrying a cut-off proposal. Pure (OMNI-219).

    The retry run to *output_limit* and its review to ``review.MAX_TOKENS``,
    on *model* (the one the cut-off call used; None for the default), with a
    generous prompt for each: a cycle of its own, at the retry's limit.
    """
    in_price, out_price = cost.price(model or llm.DEFAULT_ANTHROPIC_MODEL)
    output = output_limit + review.MAX_TOKENS
    return (output * out_price + _PROMPT_ALLOWANCE * in_price) / 1_000_000


def _cross_model_retry_estimate_usd(
    output_limit: int, proposer_model: str | None = None, *, seen_input_tokens: int = 0
) -> float:
    """Retry reservation pricing proposer on *proposer_model* and review on reviewer (OMNI-292).

    At least :func:`retry_estimate_usd` so tests or single-model runs match it
    exactly, while a dearer ``reviewer.llm_model`` (or a large counted prompt
    from the cut-off call) reserves its own worst case.
    """
    base = retry_estimate_usd(output_limit, proposer_model)
    p_in, p_out = cost.price(proposer_model or llm.DEFAULT_ANTHROPIC_MODEL)
    try:
        reviewer = llm.configured_model(role="reviewer")
        r_in, r_out = cost.price(reviewer)
    except (cost.UnpricedModel, ValueError):
        r_in, r_out = p_in, p_out
    proposer_input = max(_PROMPT_ALLOWANCE / 2, seen_input_tokens * 1.25)
    proposer_usd = (output_limit * p_out + proposer_input * p_in) / 1_000_000
    review_usd = (review.MAX_TOKENS * r_out + (_PROMPT_ALLOWANCE / 2) * r_in) / 1_000_000
    return max(base, proposer_usd + review_usd)


def workbench_estimate_usd(spend_usd: float, model: str | None = None) -> float:
    """What the CEO reserves for a cycle whose proposal uses the workbench. Pure.

    The workbench's own spend limit (``proposer.workbench_spend_usd``), which
    it enforces on a worst case before each turn (OMNI-206), plus a review
    run to ``review.MAX_TOKENS`` with a generous prompt.
    """
    in_price, out_price = cost.price(model or llm.DEFAULT_ANTHROPIC_MODEL)
    review_usd = (review.MAX_TOKENS * out_price + _PROMPT_ALLOWANCE / 2 * in_price) / 1_000_000
    return spend_usd + review_usd


def proposal_estimate_usd(estimate_usd: float = DEFAULT_ESTIMATE_USD) -> float:
    """What a one-shot proposal and its review may cost at most. Reads the configuration.

    *estimate_usd*, or for a real proposer the configured model's price at
    ``proposer.output_limit`` if that is larger (OMNI-268): a fixed $0.60
    undershot a dearer model or a raised limit, and the last cycle under the
    cap could overshoot it. The dearer of the proposer's and the reviewer's
    models is used (OMNI-275). The stub spends nothing. A model with no price
    (or none named) keeps *estimate_usd*: ``run_cycle`` refuses it before any
    spend (L25).
    """
    if str(config.get("proposer.backend")) == "stub":
        return estimate_usd
    try:
        models = {llm.configured_model(role=role) for role in llm.CYCLE_ROLES}
    except (cost.UnpricedModel, ValueError):
        return estimate_usd
    limit = int(config.get("proposer.output_limit"))
    return max(estimate_usd, *(retry_estimate_usd(limit, model) for model in models))


def reserved_usd(spec: Any, estimate_usd: float = DEFAULT_ESTIMATE_USD) -> float:
    """What the CEO reserves for a cycle on *spec*. Reads the configuration.

    :func:`proposal_estimate_usd` of *estimate_usd*, or the workbench's
    reservation if a proposal for *spec* uses the workbench (OMNI-206) and
    that is larger. One function for the cycle and for the loop's poll, which
    must not let a cycle start that the cycle's own reservation refuses
    (OMNI-240).
    """
    one_shot = proposal_estimate_usd(estimate_usd)
    backend, runs = str(config.get("proposer.backend")), int(config.get("proposer.workbench_runs"))
    if not workbench.applies(spec, backend, runs):
        return one_shot
    # The workbench caps the proposer's own spend; the review after it is
    # priced at the reviewer's model (OMNI-281). One with no price keeps the
    # one-shot reservation: run_cycle refuses it before any spend (L25).
    try:
        reviewer = llm.configured_model(role="reviewer")
    except (cost.UnpricedModel, ValueError):
        return one_shot
    return max(one_shot, workbench_estimate_usd(
        float(config.get("proposer.workbench_spend_usd")), reviewer))


def least_usd(spec: Any, estimate_usd: float = DEFAULT_ESTIMATE_USD) -> float:
    """The least a cycle on *spec* can be run with (OMNI-358). Reads the configuration.

    A workbench proposal can do with half of ``proposer.workbench_spend_usd``,
    as in a step with several candidates; any other cycle's worst case is
    fixed, so it needs its whole reservation (:func:`reserved_usd`).
    """
    full = reserved_usd(spec, estimate_usd)
    review_usd = _bench_review_usd(spec)
    if review_usd is None:
        return full
    return min(full, float(config.get("proposer.workbench_spend_usd")) / 2 + review_usd)


def _bench_review_usd(spec: Any) -> float | None:
    """The review's part of a workbench cycle's reservation; None for a cycle with none."""
    if not workbench.applies(spec, str(config.get("proposer.backend")),
                             int(config.get("proposer.workbench_runs"))):
        return None
    try:
        return workbench_estimate_usd(0.0, llm.configured_model(role="reviewer"))
    except (cost.UnpricedModel, ValueError):
        return None  # run_cycle refuses it before any spend (L25)


def parallel_slots(spec: Any, wanted: int, *, available_usd: float,
                   judgements_left: int | None,
                   estimate_usd: float = DEFAULT_ESTIMATE_USD) -> parallel.Slots | None:
    """The proposals one step on *spec* asks for at once, or None for one (OMNI-353).

    Reads the configuration for what a proposal and the review may cost. A
    workbench proposal can do with less than ``proposer.workbench_spend_usd``,
    down to half of it; a one-shot proposal's worst case is fixed by its output
    limit. Only a feature contract: a speed contract is timed against the
    source it starts from, one step on another.
    """
    if wanted < 2 or not isinstance(spec, FeatureContract):
        return None
    try:
        reviewer = llm.configured_model(role="reviewer")
        review_usd = workbench_estimate_usd(0.0, reviewer)
    except (cost.UnpricedModel, ValueError):
        return None  # run_cycle refuses it before any spend (L25)
    backend, runs = str(config.get("proposer.backend")), int(config.get("proposer.workbench_runs"))
    if workbench.applies(spec, backend, runs):
        proposal_usd = float(config.get("proposer.workbench_spend_usd"))
        least = proposal_usd / 2
    else:
        proposal_usd = least = proposal_estimate_usd(estimate_usd) - review_usd
    planned = parallel.plan(wanted, available_usd=available_usd, judgements_left=judgements_left,
                            proposal_usd=proposal_usd, least_usd=least, review_usd=review_usd)
    return None if planned is None else dataclasses.replace(planned, contract=spec.name)


def held_model_usd(full_usd: float) -> float:
    """What the CEO reserves for a cycle that brings a held model (OMNI-367).

    Its proposal is paid for, so only the review is left, never more than
    *full_usd*, an ordinary cycle's reservation. Reads the configuration.
    """
    try:
        return min(full_usd, workbench_estimate_usd(0.0, llm.configured_model(role="reviewer")))
    except (cost.UnpricedModel, ValueError):
        return full_usd


def planned_estimate_usd(handles: dict[str, Any], contract_name: str | None = None,
                         estimate_usd: float = DEFAULT_ESTIMATE_USD,
                         available_usd: float | None = None, *, least: bool = False) -> float:
    """What :func:`run_cycle` will reserve for a cycle on *contract_name* (OMNI-240).

    None means the configured default contract, as for ``run_cycle``. Only when
    an ordinary cycle does not fit *available_usd* is it asked whether the next
    one brings a held model, which costs less (OMNI-367). *least* asks for the
    smallest amount the cycle can be run with (:func:`least_usd`) instead.
    """
    named = contract_name or config.get("contracts.default")
    spec = ray.get(handles["SelfModel"].contract_by_name.remote(named)) if named else None
    full = least_usd(spec, estimate_usd) if least else reserved_usd(spec, estimate_usd)
    if available_usd is None or full <= available_usd:
        return full
    turn = next_turn(handles, episodic.get_episodic_store(), spec)
    return (held_model_usd(full) if turn is not None and turn.kind == staged_cycle.BRING
            else full)


def cut_off_retry_limit(impl: Mapping[str, Any], retry_limit: int) -> int | None:
    """The limit to retry a step's proposal at, or None for no retry. Pure.

    Only a proposal cut off at its output limit is retried (OMNI-219), and
    only once, at ``proposer.retry_output_limit``: a retry no larger than the
    call it repeats would be cut off the same way, so there is none then. Nor
    after the workbench's spend limit (OMNI-365): a larger output limit makes
    each turn's worst case dearer, so the retry would meet it sooner.
    """
    if not impl.get("cut_off") or impl.get("cut_off_limit") == "spend":
        return None
    usage = impl.get("usage")
    first = usage.get("output_limit") if isinstance(usage, Mapping) else None
    if isinstance(first, int) and retry_limit <= first:
        return None
    return retry_limit


def cut_off_twice(first_limit: object, retry_limit: int, met: object = "output") -> str:
    """Why the run stops when the retry is cut off too. Pure (OMNI-219).

    A breaker reason a person acts on: the limits are too small for what the
    contract asks, and no number of cycles at them will change that. *met* is
    the limit that stopped the retry; the two need different remedies (OMNI-365).
    """
    if met == "spend":
        first = f" at {first_limit} output tokens" if isinstance(first_limit, int) else ""
        return (f"proposal cut off{first}, and its retry at {retry_limit} reached the "
                "workbench's spend limit; raise proposer.workbench_spend_usd")
    first = f"{first_limit} and then " if isinstance(first_limit, int) else ""
    return (f"proposal cut off twice, at {first}{retry_limit} output tokens; raise "
            "proposer.retry_output_limit (and proposer.output_limit)")


def _get_or_create(name: str, cls: Any, *args: Any) -> Any:
    # get_if_exists is atomic: it returns the existing detached actor or creates
    # it, closing the race where two concurrent bootstraps both create (M2). On an
    # existing actor the constructor *args are ignored — it keeps its live state.
    return cls.options(
        name=name, namespace=NAMESPACE, lifetime="detached", get_if_exists=True
    ).remote(*args)


def page(
    workspace: Any, store: episodic.EpisodicStore, severity: Severity, title: str, body: str
) -> dict[str, str]:
    """Page a human through the Workspace's notifier (OMNI-62). Never raises.

    The notifier already reports its own failures; this adds the durable half —
    a page that could not be sent is recorded in the episodic store, so the
    run's own record says when nobody was told.
    """
    outcome: dict[str, str] = ray.get(workspace.notify.remote(severity, title, body))
    record_page_outcome(store, severity, title, outcome)
    if "delivered" in outcome:
        # On the console too (OMNI-122): on a supervised run it is where the
        # operator is looking, and the first AWS run's page left no trace there.
        print(f"[sis] paged ({severity.value}): {title}", file=sys.stderr)
    return outcome


def record_page_outcome(
    store: episodic.EpisodicStore, severity: Severity, title: str, outcome: dict[str, str]
) -> None:
    """Keep a failed page in the episodic store's state. Never raises."""
    if "error" not in outcome:
        return
    try:
        store.save_state("notifier", {"last_failure": {
            "title": title, "severity": severity.value, "error": outcome["error"]}})
    except Exception:  # noqa: BLE001 - notify() has already printed and emitted it
        pass


# The episodic-state key for the verified PRs still awaiting a human
# (OMNI-126): ``{"by_contract": {contract: record}}``, one per contract, so a
# PR for one contract never replaces another's (OMNI-282). A record a
# contract-less cycle left is kept under "".
PENDING_PR_KEY = "pending_pr"


def _pending_map(store: episodic.EpisodicStore) -> dict[str, dict[str, Any]]:
    """Every remembered PR, by contract. Raises what ``load_state`` raises.

    An older single record (``{"pr_id": ...}``, before OMNI-282) reads as the
    one entry for its contract.
    """
    value = store.load_state(PENDING_PR_KEY) or {}
    if value.get("pr_id"):
        return {str(value.get("contract") or ""): dict(value)}
    held = value.get("by_contract")
    return {str(k): dict(v) for k, v in held.items()
            if isinstance(v, dict) and v.get("pr_id")} if isinstance(held, dict) else {}


def _save_pending_map(store: episodic.EpisodicStore,
                      held: Mapping[str, Mapping[str, Any]]) -> None:
    store.save_state(PENDING_PR_KEY, {"by_contract": {k: dict(v) for k, v in held.items()}})


def remembered_prs(store: episodic.EpisodicStore) -> list[dict[str, Any]]:
    """Every remembered PR still awaiting a human, oldest first. Raises what
    ``load_state`` raises."""
    return sorted(_pending_map(store).values(), key=lambda r: str(r.get("since", "")))


def remembered_pr(store: episodic.EpisodicStore, pr_id: str) -> dict[str, Any] | None:
    """The remembered record of *pr_id*, or None. Raises what ``load_state`` raises."""
    return next((r for r in _pending_map(store).values()
                 if str(r.get("pr_id")) == str(pr_id)), None)


def _earlier_rejections(store: episodic.EpisodicStore) -> list[dict[str, Any]]:
    """What the episodic records say was rejected, and against which baseline.

    This box's records and earlier runs' (:func:`sis.holdout.recorded_events`),
    so a new box does not pay to judge a known-rejected candidate again
    (OMNI-189). A memory only: a log that cannot be read is reported and
    leaves it empty, as a fresh box had it before; the cycle goes on.
    """
    try:
        events = holdout.recorded_events(store)
        return [*feature_mod.earlier_rejections(events), *rollback.taken_back(events)]
    except Exception as exc:  # noqa: BLE001 - the cycle does not depend on it
        print(f"[sis] WARNING: earlier rejections not read ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return []


def durable_vcs() -> str | None:
    """``owner/repo`` when a PR outlives this process, else None.

    Only the real GitHub adapter qualifies. An in-memory PR dies with its
    adapter, and ids restart at PR-1 in the next process, so remembering one
    would only ever restore a hold on nothing.
    """
    if str(config.get("adapters.mode")) != "real":
        return None
    try:
        github = cached_settings().github
    except Exception:  # noqa: BLE001 - no settings means nothing durable to find
        return None
    return f"{github.owner}/{github.repo}" if github and github.owner and github.repo else None


def pending_pr_record(
    result: Mapping[str, Any], *, repo: str | None, now: str
) -> dict[str, Any] | None:
    """What a finished cycle leaves for the next process to wait on, or None. Pure.

    Only a verified candidate leaves a PR for a human, and only a durable
    version-control system (*repo* set) can still show it to the next process.
    The version is kept so the hold can be restored before the PR is checked:
    if that check fails, the hold is already in place (OMNI-126).
    """
    if repo is None or result.get("status") != "verified_awaiting_human_merge":
        return None
    pr_id, version = result.get("pr_id"), (result.get("canary") or {}).get("version")
    if not pr_id or not version:
        return None
    return {"pr_id": str(pr_id), "version": str(version),
            "contract": result.get("contract"), "repo": repo, "since": now}


def remember_pending_pr(
    store: episodic.EpisodicStore, result: Mapping[str, Any], *, repo: str | None
) -> None:
    """Persist a verified cycle's PR so a restart still waits for it. Never raises."""
    now = datetime.datetime.now(datetime.UTC).isoformat()
    if (record := pending_pr_record(result, repo=repo, now=now)) is None:
        return
    try:
        held = _pending_map(store)
        held[str(record.get("contract") or "")] = record
        _save_pending_map(store, held)
    except Exception as exc:  # noqa: BLE001 - like the brake state: loud, never fatal
        print(f"[sis] WARNING: pending PR {record['pr_id']} not persisted; a restart "
              f"will not wait for it: {exc}", file=sys.stderr)


def forget_pending_pr(store: episodic.EpisodicStore, pr_id: str) -> None:
    """Drop the remembered PR once a human has decided it. Never raises.

    Only if it is *pr_id*: a stale caller must not clear a newer PR's hold,
    nor another contract's (OMNI-282).
    """
    try:
        held = _pending_map(store)
        kept = {k: r for k, r in held.items() if str(r.get("pr_id")) != str(pr_id)}
        if kept != held:
            _save_pending_map(store, kept)
    except Exception as exc:  # noqa: BLE001
        print(f"[sis] WARNING: resolved PR {pr_id} not forgotten; the next start "
              f"will check it again: {exc}", file=sys.stderr)


def merge_by_agent(
    handles: Mapping[str, Any], store: episodic.EpisodicStore, result: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Merge a verified feature PR into develop and promote it, or None (OMNI-132).

    Only with ``policy.feature_promotion`` ``ai`` (:func:`sis.promotion.due`);
    by default this returns None and the PR waits for a human, as it always
    has. The adapter checks every rule again and refuses ``main`` whatever
    is asked. A refusal or failure leaves the PR open for a human, and says
    why. A merge is observed at once, as the loop observes a human's: the
    candidate is promoted, green is freed and the hold is forgotten. The
    returned dict is ``DevOps.observe_merge``'s answer plus ``merged_by``, so
    the loop can judge it on develop (OMNI-133). Never raises.
    """
    mode = promotion.setting()
    if (mode == "ai" and result.get("status") == promotion.VERIFIED
            and result.get("pr_id") and result.get("review_approved") is True
            and result.get("head_sha256") and result.get("target_path")
            and promotion.self_reviewed(result)):
        why = ("its branch commits do not record which model wrote them"
               if result.get("proposer_model_unknown") else
               f"its review was by the same model that wrote it ({result.get('review_model')}); "
               "set reviewer.llm_model to another model")
        print(f"[sis] PR {result['pr_id']} not merged by the agent; it waits for a human: {why}",
              flush=True)
        return {"pr": str(result["pr_id"]), "merged": False, "promoted": False,
                "merged_by": None, "reason": why}
    if (pr_id := promotion.due(mode, result)) is None:
        return None
    ws, devops = handles["Workspace"], handles["DevOps"]
    try:
        ray.get(ws.merge_feature_pr.remote(
            pr_id, str(result["target_path"]), str(result["head_sha256"])))
    except Exception as exc:  # noqa: BLE001 - the PR stays for a human, as by default
        why = " ".join(str(getattr(exc, "cause", None) or exc).split())[:300]
        print(f"[sis] PR {pr_id} not merged by the agent; it waits for a human: {why}",
              flush=True)
        return {"pr": pr_id, "merged": False, "promoted": False, "merged_by": None,
                "reason": why}
    _mark_agent_merge(store, pr_id)
    try:
        seen = dict(ray.get(devops.observe_merge.remote(pr_id)))
    except Exception as exc:  # noqa: BLE001 - the loop's next poll observes it again
        print(f"[sis] PR {pr_id} merged into develop by the agent; promotion not yet "
              f"observed: {exc}", flush=True)
        return {"pr": pr_id, "merged": True, "promoted": False, "merged_by": "agent"}
    if not seen.get("merged"):
        # GitHub can answer a read straight after the merge with the PR still
        # open. The hold and the agent's mark stay; the loop's next poll
        # observes the merge and records it as the agent's (OMNI-280).
        print(f"[sis] PR {pr_id} merged into develop by the agent; the merge is not "
              "visible yet, so the loop's next poll promotes it", flush=True)
        return {**seen, "merged": True, "promoted": False, "merged_by": "agent"}
    record_decision(store, seen, merged_by="agent")
    forget_pending_pr(store, pr_id)
    done = "promoted" if seen.get("promoted") else f"not promoted ({seen.get('reason')})"
    print(f"[sis] PR {pr_id} merged into develop by the agent "
          f"({promotion.SETTING} ai): {done}", flush=True)
    return {**seen, "merged_by": "agent"}


def pending_merged_by(store: episodic.EpisodicStore, pr_id: str) -> str:
    """Who merged *pr_id* as the remembered PR says: ``agent`` once the agent
    noted its merge, else ``human``. Never raises."""
    try:
        record = remembered_pr(store, pr_id)
    except Exception:  # noqa: BLE001 - attribution only; a human is the default
        return "human"
    return "agent" if record and record.get("merged_by") == "agent" else "human"


def _mark_agent_merge(store: episodic.EpisodicStore, pr_id: str) -> None:
    """Note on the remembered PR that the agent merged it. Never raises.

    A restart between the merge and its observation then still records the
    agent, not a human, as the one who merged (:func:`restore_pending_pr`).
    """
    try:
        held = _pending_map(store)
        for key, record in held.items():
            if str(record.get("pr_id")) == str(pr_id):
                held[key] = {**record, "merged_by": "agent"}
                _save_pending_map(store, held)
    except Exception as exc:  # noqa: BLE001
        print(f"[sis] WARNING: agent merge of PR {pr_id} not noted for a restart: {exc}",
              file=sys.stderr)


# How a hold ended by a human's decision is recorded (OMNI-57): an outcome of
# its own, never a gauntlet rejection and never a breaker count, because
# declining a change is a judgement on the change, not a failure of the loop.
RELEASE_OUTCOMES = {"closed without merging": "human_declined",
                    "no longer exists": "pr_vanished"}


def release_result(seen: Mapping[str, Any]) -> dict[str, Any] | None:
    """The episodic record of a released hold, as a cycle-result dict, or None. Pure.

    No ``reason`` key on purpose: the episodic log reads ``reason`` as a
    gauntlet rejection, and a human closing a PR is not one.
    """
    if not seen.get("released"):
        return None
    return {"status": RELEASE_OUTCOMES.get(str(seen.get("reason")), "released"),
            "pr_id": seen.get("pr"), "contract": seen.get("contract")}


# A merge a human made, recorded beside a decline (OMNI-185). Not "promoted",
# which is an accepted outcome: the cycle that opened the PR counted the
# improvement already, and the merge is the human's decision on it.
HUMAN_MERGED = "human_merged"


# A merge the loop made itself with policy.feature_promotion 'ai' (OMNI-132),
# kept apart from a human's so the dataset says who decided.
AGENT_MERGED = "agent_merged"


def decision_result(
    seen: Mapping[str, Any], *, merged_by: str = "human"
) -> dict[str, Any] | None:
    """The episodic record of a decision on a held PR, or None. Pure.

    A release as :func:`release_result` gives it, or a merge. Before OMNI-185
    only a release was recorded, so a run's dataset could not tell a merged PR
    from a declined one. *merged_by* ``agent`` records the loop's own merge
    into develop (OMNI-132).
    """
    if (released := release_result(seen)) is not None:
        return released
    # An already-live repeat observation (promoted=False) was recorded when it
    # was first promoted; ignore it so lagging PR lists never duplicate rows (OMNI-372).
    if not (seen.get("merged") and seen.get("promoted")):
        return None
    if isinstance(undone := seen.get("rollback"), Mapping):
        # No "reason" key, as for a release: an operator's note is no rejection.
        return {"status": rollback.OUTCOME, "pr_id": seen.get("pr"),
                "contract": undone["contract"], "candidate_sha": undone["restored"] or None,
                "baseline_sha": undone["taken_back"], "operator": undone["operator"],
                "operator_reason": undone["reason"]}
    status = AGENT_MERGED if merged_by == "agent" else HUMAN_MERGED
    return {"status": status, "pr_id": seen.get("pr"), "contract": seen.get("contract")}


def record_decision(
    store: episodic.EpisodicStore, seen: Mapping[str, Any], *, merged_by: str = "human"
) -> None:
    """Append a merge or release to the episodic log, at no cost. Never raises."""
    if (result := decision_result(seen, merged_by=merged_by)) is None:
        return
    try:
        store.append(episodic.event_from_cycle_result(
            result, proposer="agent" if merged_by == "agent" else "human"))
    except Exception as exc:  # noqa: BLE001 - the log is auxiliary, as in run_cycle
        print(f"[sis] WARNING: {result['status']} for PR {result['pr_id']} not "
              f"recorded: {exc}", file=sys.stderr)


# --- develop blue/green (OMNI-133) -------------------------------------------------


def revert_branch(version: str) -> str:
    """The branch a revert PR for *version* is opened from. Pure."""
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in version)
    return f"revert/{safe or 'unknown'}"


def develop_result(judgment: Any, *, pr_id: str | None, contract: str | None
                   ) -> dict[str, Any]:
    """The episodic record of a develop judgment, as a cycle-result dict. Pure.

    A switch carries no ``reason``: the episodic log reads ``reason`` as a
    rejection. Blue's p95 is the baseline latency, green's the candidate's.
    """
    result: dict[str, Any] = {"status": judgment.outcome, "pr_id": pr_id,
                              "contract": contract, "candidate_sha": judgment.version}
    if not judgment.switched:
        result["reason"] = judgment.reason
        gate = ("harness" if getattr(judgment, "harness", False)
                else judgment.verdict.gate if judgment.verdict is not None else "")
        if gate:
            result[verdict.KEY] = verdict.Verdict.of(gate, judgment.reason).to_dict()
    if judgment.verdict is not None:
        result["baseline_latency"] = judgment.verdict.baseline_p95
        result["candidate_latency"] = judgment.verdict.candidate_p95
    return result


def start_develop_platform(handles: Mapping[str, Any], *, contract_name: str | None = None
                           ) -> tuple[Any | None, str | None]:
    """Serve the head of ``develop`` as blue for the loop's contract (OMNI-133).

    Returns ``(platform, console line)``. None when ``canary.develop_blue_green``
    is off, the contract is a feature (Class 2: no oracle to draw traffic
    from), or blue cannot be served; the line says which. Called before the
    first cycle, so blue is ``develop`` as it was before any merge this run
    observes.
    """
    if not config.get("canary.develop_blue_green"):
        return None, None
    from sis.contract import OptimizationContract, default_contract
    from sis.develop_platform import DevelopPlatform

    sm, ws = handles["SelfModel"], handles["Workspace"]
    named = contract_name or config.get("contracts.default")
    spec = ray.get(sm.contract_by_name.remote(named)) if named else default_contract()
    if not isinstance(spec, OptimizationContract):
        return None, (f"[sis] develop blue/green off for {named}: a feature has no oracle "
                      "to judge a merge with")
    merged = ray.get(ws.live_target_source.remote(spec.target_path))
    source = merged
    if not source:
        try:
            with open(spec.target_file, encoding="utf-8") as fh:
                source = fh.read()
        except OSError:
            source = ""
    if not source:
        return None, f"[sis] develop blue/green off for {spec.name}: no source to serve as blue"
    gauntlet.ensure_sandbox_ready()
    platform = DevelopPlatform(spec, blue_source=source,
                               blue_version="develop" if merged else "local")
    try:
        platform.start()
    except Exception as exc:  # noqa: BLE001 - the loop runs on; merges just go unjudged
        platform.close()
        return None, f"[sis] develop blue/green off for {spec.name}: blue did not start ({exc})"
    ray.get(sm.set_slot.remote("develop_blue", platform.blue_version))
    return platform, (f"[sis] develop blue/green on for {spec.name}: blue serves "
                      f"{platform.blue_version}")


def apply_develop_judgment(
    handles: Mapping[str, Any], store: episodic.EpisodicStore, platform: Any,
    seen: Mapping[str, Any],
) -> str | None:
    """Judge a merge the loop just observed, and act on the verdict (OMNI-133).

    *seen* is ``DevOps.observe_merge``'s answer. Only a promotion is judged,
    and only for the platform's contract. Green passes: blue and green switch.
    Green fails: it is retired, a revert PR is opened against the base branch
    and a human is paged; nothing reverts by itself. Blue's own fault: nothing
    changes and a human is paged. Every outcome lands in the provenance graph
    and the episodic log. Never raises; returns the console line.
    """
    if not seen.get("promoted"):
        return None
    sm, ws = handles["SelfModel"], handles["Workspace"]
    pr_id, version = str(seen.get("pr")), str(seen.get("version"))
    spec = platform.spec
    governing = ray.get(sm.contract_for_pr.remote(pr_id))
    if governing is not None and governing.name != spec.name:
        return (f"[sis] develop: PR {pr_id} is for {governing.name}, blue/green serves "
                f"{spec.name}; not judged")
    from sis.develop_platform import Judgment

    origin = ""
    try:
        source, origin = _merged_green_source(ws, pr_id, spec.target_path)
        if source:
            judgment = platform.judge(version, source)
        else:
            judgment = Judgment(
                version, platform.blue_version, switched=False, harness=True,
                reason=(f"harness: no source to judge: {spec.target_path} is on neither "
                        f"the base branch nor PR {pr_id}'s head"))
    except Exception as exc:  # noqa: BLE001 - a harness fault; blue is untouched
        judgment = Judgment(version, platform.blue_version, switched=False, harness=True,
                            reason=f"harness: the judgment could not run: {exc}")
    detail: dict[str, Any] = {"pr": pr_id, "previous": judgment.previous,
                              "reason": judgment.reason, "contract": spec.name}
    if origin:
        detail["source"] = origin
    revert: str | None = None
    if judgment.switched:
        ray.get(sm.set_slot.remote("develop_blue", version))
        ray.get(sm.record.remote("develop.switch", version, **detail))
        line = (f"[sis] develop: {version} (PR {pr_id}) passed and now serves as blue: "
                f"{judgment.reason}")
    else:
        if not judgment.harness:
            revert, revert_error = _open_revert_pr(ws, platform, judgment, pr_id)
            detail["revert_pr"] = revert
            if revert_error:
                detail["revert_error"] = revert_error
        kind = "develop.unjudged" if judgment.harness else "develop.rollback"
        ray.get(sm.record.remote(kind, version, **detail))
        what = ("could not be judged" if judgment.harness
                else "failed and was retired")
        after = (f"revert PR {revert}" if revert
                 else "no revert PR" if judgment.harness
                 else f"revert PR NOT opened ({detail.get('revert_error')})")
        line = (f"[sis] develop: {version} (PR {pr_id}) {what}; blue still serves "
                f"{judgment.previous}; {after}: {judgment.reason}")
        page(ws, store, Severity.CRITICAL,
             f"develop: {version} {what}",
             f"PR {pr_id} ({spec.name}) was merged into develop and {what}. Blue still "
             f"serves {judgment.previous}. {after}. Reason: {judgment.reason}")
    ray.get(ws.emit.remote(judgment.outcome.replace("_", ".", 1), pr_id=pr_id,
                           version=version, previous=judgment.previous,
                           reason=judgment.reason, revert_pr=revert))
    try:
        store.append(episodic.event_from_cycle_result(
            develop_result(judgment, pr_id=pr_id, contract=spec.name), proposer="develop"))
    except Exception as exc:  # noqa: BLE001 - the log is auxiliary, as in run_cycle
        print(f"[sis] WARNING: develop judgment of PR {pr_id} not recorded: {exc}",
              file=sys.stderr)
    return line


def _merged_green_source(ws: Any, pr_id: str, path: str) -> tuple[str, str]:
    """What ``develop`` serves after the merge, and where it was read.

    The base branch's file, never the PR's head (OMNI-200, M36): the merge can
    differ from the head (another merge first, a resolved conflict, an edited
    squash), and a head branch deleted on merge reads as "". Only a backend
    with no base branch to read (the in-memory adapter answers "") falls back
    to the PR's file, the rule ``serve_cloud.baseline_source`` follows for
    Serve's blue (OMNI-58). ``("", "")`` when neither has it.
    """
    merged = str(ray.get(ws.live_target_source.remote(path)))
    if merged:
        return merged, "merged_base"
    head = str(ray.get(ws.get_pr.remote(pr_id, path)).artifact)
    return (head, "pr_head") if head else ("", "")


def _open_revert_pr(ws: Any, platform: Any, judgment: Any, pr_id: str
                    ) -> tuple[str | None, str | None]:
    """Open a PR that puts blue's source back on the base branch. Never merges it."""
    from sis.settings import version_control_base

    spec = platform.spec
    branch = revert_branch(judgment.version)
    try:
        ray.get(ws.create_branch.remote(branch, version_control_base()))
        pr = ray.get(ws.open_pr.remote(
            branch, f"Revert {judgment.version}: failed its develop judgment",
            platform.blue_source, spec.target_path,
            f"PR {pr_id} was merged into develop, deployed as green and failed its "
            f"judgment against blue ({judgment.previous}):\n\n{judgment.reason}\n\n"
            "Blue kept serving and green was retired. This PR puts blue's "
            f"`{spec.target_path}` back. Nothing reverts automatically: a human "
            "merges or closes it (OMNI-133)."))
    except Exception as exc:  # noqa: BLE001 - reported in the page and the record
        return None, f"{type(exc).__name__}: {' '.join(str(exc).split())[:160]}"
    return str(pr.id), None


def running_contract() -> str:
    """The contract this process runs: ``contracts.default``, or the registry's default."""
    return str(config.get("contracts.default") or default_contract().name)


def restore_pending_pr(
    handles: Mapping[str, Any], store: episodic.EpisodicStore, *, repo: str | None,
    contracts: Collection[str] | None = None,
) -> str | None:
    """Put back the holds the last process left, resolved against each PR as it is now.

    Returns the console lines saying what happened, or None if there was
    nothing to restore. Merged since → promoted; closed or gone → released;
    still open → held, so no cycle proposes the same change again (OMNI-126).
    Each contract's PR is remembered on its own (OMNI-282). *contracts* names
    the active contracts in a multi-actor run (OMNI-397); None falls back to
    :func:`running_contract`.
    """
    if repo is None:
        return None
    try:
        records = remembered_prs(store)
    except episodic.StateUnreadable:
        return None  # the CEO has already booted with its breaker open over this file
    lines = [_restore_one(handles, store, record, repo=repo, contracts=contracts)
             for record in records]
    return "\n".join(lines) if lines else None


def request_rollback(vcs: VersionControl, store: episodic.EpisodicStore, spec: Any, *,
                     operator: str, reason: str, base: str, repo: str | None
                     ) -> tuple[PullRequest, rollback.Rollback]:
    """Open the PR that puts *spec*'s previous merged version back (OMNI-359).

    Raises :class:`sis.rollback.Refused` when there is none, or when a PR that
    may be *spec*'s is still open: two open changes of one file would each be
    decided without the other. Merges nothing.
    """
    names = [c.name for c in REGISTERED_CONTRACTS]
    waiting = feature_mod.holding(feature_mod.awaiting_decision(vcs.open_prs()), spec.name,
                                  names, per_contract=True)
    if waiting:
        raise rollback.Refused(
            f"PR {waiting[0].id} ({waiting[0].title}) is still open; merge or close it first")
    merged = vcs.landed_prs()
    own = [pr for pr in merged if pr.merge_sha
           and feature_mod.contract_from_title(pr.title, names) == spec.name]
    path = spec.target_path
    live = vcs.live_target_source(path)
    undone = [found.taken_back for _, found in rollback.merged_rollbacks(merged)
              if found.contract == spec.name]
    back = rollback.previous(live, (
        rollback.Version(pr.id, vcs.read_file(pr.merge_sha, path)) for pr in own), undone)
    asked = rollback.Rollback(contract=spec.name, restored=back.sha,
                              taken_back=rollback.sha_of(live), operator=operator, reason=reason)
    # Fresh attempt suffix so closing a rollback PR and re-asking never reuses a
    # stale branch on GitHub (OMNI-396).
    branch = vcs.create_branch(
        rollback.branch(asked, attempt=uuid.uuid4().hex[:8]), base=base).name
    pr = vcs.open_pr(branch, rollback.title(asked), artifact=back.source, path=path,
                     body=rollback.body(asked, path, back.pr_id))
    # Remembered like a cycle's own, so a restart on this box resolves it too.
    remember_pending_pr(store, {
        "status": "verified_awaiting_human_merge", "pr_id": pr.id, "contract": spec.name,
        "canary": {"version": f"{branch}@{pr.id}"}}, repo=repo)
    return pr, asked


def settle_rollbacks(handles: Mapping[str, Any], store: episodic.EpisodicStore) -> str | None:
    """Record every merged rollback the log does not hold yet (OMNI-359). Never raises.

    A loop that waits on the PR observes its merge like any other. This finds
    one merged while no loop watched, or asked for from another box: version
    control holds it either way. The contract's latest merge also becomes its
    live version. Returns the console lines, or None.
    """
    try:
        merged = ray.get(handles["Workspace"].landed_prs.remote())
        if not (found := rollback.merged_rollbacks(merged)):
            return None
        held = {(e.pr_id, e.baseline_sha) for e in holdout.recorded_events(store)
                if e.outcome == rollback.OUTCOME}
        names = {c.name for c in REGISTERED_CONTRACTS}
        lines = [_settle_rollback(handles, store, pr, undone, merged)
                 for pr, undone in reversed(found)
                 if undone.contract in names and (pr.id, undone.taken_back) not in held]
    except Exception as exc:  # noqa: BLE001 - the log's own memory still stands
        return f"[sis] WARNING: merged rollbacks not read ({type(exc).__name__}: {exc})"
    return "\n".join(lines) or None


def _settle_rollback(handles: Mapping[str, Any], store: episodic.EpisodicStore,
                     pr: PullRequest, undone: rollback.Rollback,
                     merged: Sequence[PullRequest]) -> str:
    devops, names = handles["DevOps"], [c.name for c in REGISTERED_CONTRACTS]
    latest = next(p.id for p in merged if p.id == pr.id or
                  feature_mod.contract_from_title(p.title, names) == undone.contract)
    if latest == pr.id:
        ray.get(devops.adopt_pending.remote(pr.id, f"{pr.branch}@{pr.id}", undone.contract))
    seen = ray.get(devops.rolled_back.remote(pr.id)) or dataclasses.asdict(undone)
    record_decision(store, {"pr": pr.id, "merged": True, "promoted": True, "rollback": seen})
    forget_pending_pr(store, pr.id)
    return (f"[sis] PR {pr.id} rolled {undone.contract} back from {undone.taken_back} to "
            f"{seen['restored'] or 'its previous version'}; the version taken back is refused "
            "from now on")


def _restore_one(handles: Mapping[str, Any], store: episodic.EpisodicStore,
                 record: Mapping[str, Any], *, repo: str,
                 contracts: Collection[str] | None = None) -> str:
    pr_id, contract = str(record["pr_id"]), record.get("contract")
    label = f"PR {pr_id}" + (f" ({contract})" if contract else "")
    if record.get("repo") != repo:
        forget_pending_pr(store, pr_id)
        return (f"[sis] forgot pending {label}: it is in {record.get('repo')}, "
                f"this run uses {repo}")
    active = tuple(contracts) if contracts else (running_contract(),)
    per_contract = bool(config.get("loop.hold_per_contract"))
    pr_contract = None if not contract else str(contract)
    if not any(feature_mod.holds(pr_contract, name, per_contract=per_contract)
               for name in active):
        # Kept, not forgotten: a later run of its own contract restores it.
        return (f"[sis] {label} from the last run is not held: this run is for "
                f"{', '.join(active)} (loop.hold_per_contract, OMNI-142)")
    try:
        outcome = ray.get(handles["DevOps"].adopt_pending.remote(
            pr_id, str(record["version"]), contract))
    except Exception as exc:  # noqa: BLE001 - an outage keeps the hold; it never releases it
        return (f"[sis] HOLDING for {label} from the last run: could not check it on "
                f"{repo} ({exc}). No cycle starts until it can be checked.")
    if not outcome.get("adopted", False):
        return f"[sis] {label} from the last run not restored: {outcome.get('reason')}"
    if outcome.get("promoted") or outcome.get("merged"):
        record_decision(store, outcome, merged_by=str(record.get("merged_by", "human")))
        forget_pending_pr(store, pr_id)
        detail = "promoted; cycles build on it" if outcome.get("promoted") else "already live"
        return f"[sis] {label} was merged since the last run: {detail}"
    if outcome.get("released"):
        record_decision(store, outcome)
        forget_pending_pr(store, pr_id)
        return f"[sis] {label} from the last run was {outcome.get('reason')}: hold released"
    return (f"[sis] HOLDING: {label} from the last run still awaits a human merge or "
            f"close on {repo}. No cycle starts until then.")


def hold_for_open_prs(
    handles: Mapping[str, Any], store: episodic.EpisodicStore, running: str | None = None
) -> tuple[bool, str | None]:
    """Whether a cycle must wait for a PR the VCS says is open: ``(hold, line)``.

    Asked before every cycle start (OMNI-136), because only the version-control
    system knows every PR still awaiting a human, whichever process or box
    opened it. :func:`restore_pending_pr` reads a file on this box; the third
    AWS run's box was rebuilt, and a second PR opened beside the first.

    Fails closed: a listing that fails holds, since "could not ask" is not
    "nothing open" (as OMNI-61's unreadable brake state is not "no spend"). A
    PR decided between the listing and the check releases as usual, but the
    hold stands while any other of the loop's PRs is still open; the next
    check adopts it. With ``loop.hold_per_contract`` on (OMNI-142), a PR for
    another contract does not hold this run's. *running* is the contract this
    run is for; None means :func:`running_contract` (OMNI-282).
    """
    per_contract = bool(config.get("loop.hold_per_contract"))
    running = running or running_contract()
    try:
        # Off, asked exactly as before OMNI-142; on, for this run's contract only.
        asking = handles["DevOps"].adopt_open_pr
        outcome = ray.get(asking.remote(running, True) if per_contract
                          else asking.remote())
    except Exception as exc:  # noqa: BLE001 - an outage holds; it never lets a cycle through
        detail = " ".join(str(exc).split())[:200]
        return True, (f"[sis] HOLDING: could not list open PRs ({detail}). "
                      "No cycle starts until they can be checked.")
    if outcome is None:
        return False, None
    pr_id = str(outcome.get("pr"))
    others = [str(p) for p in outcome.get("open", []) if str(p) != pr_id]
    also = f" (also open: {', '.join(f'PR {p}' for p in others)})" if others else ""
    if not outcome.get("adopted", False):
        return True, (f"[sis] HOLDING: PR {pr_id} is open but not adopted: "
                      f"{outcome.get('reason')}{also}")
    if outcome.get("released"):
        record_decision(store, outcome)
        forget_pending_pr(store, pr_id)
        return bool(others), f"[sis] PR {pr_id} was {outcome.get('reason')}: not held{also}"
    if outcome.get("promoted") or outcome.get("merged"):
        record_decision(store, outcome, merged_by=pending_merged_by(store, pr_id))
        forget_pending_pr(store, pr_id)
        detail = "promoted; cycles build on it" if outcome.get("promoted") else "already live"
        return bool(others), f"[sis] PR {pr_id} was merged: {detail}{also}"
    return True, (f"[sis] HOLDING: PR {pr_id} is open and awaits a human merge or close"
                  f"{also}. No cycle starts until then.")


def bootstrap(*, contracts: Collection[str] | None = None) -> dict[str, Any]:
    """Start Ray, the shared substrate, and the named role actors."""
    # Before anything starts: brakes that reset on every restart are refused
    # whenever they protect real money or real systems (OMNI-61).
    ensure_brake_persistence()
    if str(config.get("episodic.store")) == "none":
        print("[sis] note: episodic.store=none — brake state is per-process and "
              "resets on restart (fine for the stub + in-memory adapters)", file=sys.stderr)

    ray.init(namespace=NAMESPACE, ignore_reinit_error=True, logging_level=logging.ERROR)

    # Shared substrate first, so role __init__ can register against it.
    workspace = get_workspace()
    self_model = get_self_model()

    # CEO spend brakes are env-configurable (M5). On a *fresh* CEO we also rehydrate
    # persisted brake/spend state from the episodic store (L9), so the spend cap and
    # breaker survive a cluster/actor restart; an already-running detached CEO keeps
    # its live state (get_if_exists ignores these args).
    ceo_cfg = ceo_config_from_env()
    store = episodic.get_episodic_store()
    held_open: str | None = None
    try:
        ceo_state = store.load_state("ceo")
    except episodic.StateUnreadable as exc:
        # Fail closed (OMNI-61): unreadable is not "no state". The CEO boots
        # with the breaker open and says why, instead of at spent=0.
        ceo_state = unreadable_brake_state(str(exc))
        held_open = str(ceo_state["trip_reason"])
        print(f"[sis] BRAKES HELD OPEN: {held_open}", file=sys.stderr)
    reserved = float((ceo_state or {}).get("reserved_usd") or 0.0)
    if reserved > 0:
        # The last run stopped mid-cycle, or could not save its outcome
        # (OMNI-157, H12). A new CEO settles it at once; a live one that
        # outlived its driver, at its next reservation.
        print(f"[sis] the last saved brake state has a cycle in flight: its reservation of "
              f"${reserved:.4f} is counted as spent, and the cycle as a failure",
              file=sys.stderr)

    handles = {
        "Workspace": workspace,
        "SelfModel": self_model,
        "CEO": _get_or_create(
            CEO_NAME, CEO, ceo_cfg.budget_usd, ceo_cfg.breaker_threshold,
            ceo_cfg.max_cost_per_accepted_usd, ceo_cfg.slo_min_spend_usd,
            ceo_cfg.slo_failure_weight, ceo_state),
        "PM": _get_or_create("PM", PM),
        "CTO": _get_or_create("CTO", CTO),
        "Designer": _get_or_create("Designer", Designer),
        "SWE": _get_or_create("SWE", SWE),
        "QA": _get_or_create("QA", QA),
        "DevOps": _get_or_create("DevOps", DevOps),
    }
    # Every role registers with the SelfModel in its __init__, which runs on its
    # own after creation. Waiting for each one here means nothing that reads the
    # registry after bootstrap (the console, `sis.admin status`) sees half an
    # org (OMNI-250), and a role that never comes up stops bootstrap with its
    # name instead of hanging it (OMNI-268).
    wait_ready(handles, READY_TIMEOUT_S)
    # Reconcile a surviving detached CEO actor if offline tools (research,
    # text_signals, admin) advanced the saved brake state on disk (OMNI-379).
    if ceo_state is not None:
        ray.get(handles["CEO"].sync_from_disk.remote(ceo_state))

    # The CEO sets the top-level charter once (idempotent) — the goal the
    # provenance graph roots at: charter → spec → epic → story → outcome.
    ray.get(handles["CEO"].set_charter.remote(CHARTER_TEXT))

    # Register what each target is judged by. Idempotent, keyed by target path,
    # so a detached SelfModel surviving a restart just re-learns the same map.
    for contract in REGISTERED_CONTRACTS:
        ray.get(self_model.register_contract.remote(contract))

    # Name the code this run executes (OMNI-63): the provenance graph and the
    # episodic store both carry it, so a log synced off the box says which
    # commit made its decisions — and whether the tree was dirty.
    version = code_version()
    ray.get(self_model.record.remote("code", version["sha"], describe=version["describe"]))
    try:
        store.save_state("code_version", version)
    except Exception as exc:  # noqa: BLE001 - provenance must not stop a run
        print(f"[sis] WARNING: code version not persisted: {exc}", file=sys.stderr)
    print(f"[sis] running {version['describe']} ({version['sha']})", file=sys.stderr)

    # A PR the last run left for a human is still pending until a human says
    # otherwise (OMNI-126): restored before any cycle can propose it again.
    if (line := restore_pending_pr(
            handles, store, repo=durable_vcs(), contracts=contracts)) is not None:
        print(line, file=sys.stderr)
    if (line := settle_rollbacks(handles, store)) is not None:
        print(line, file=sys.stderr)

    if held_open:
        page(workspace, store, Severity.CRITICAL, "brakes held open at startup",
             f"The CEO booted with its circuit breaker open: {held_open}")
    return handles


def sensor_turn(handles: Mapping[str, Any], store: episodic.EpisodicStore, spec: Any,
                skip: Collection[str] = ()) -> staged_cycle.Turn | None:
    """What the next cycle on *spec* does about a sensor column (OMNI-367), or None.

    Reads the configuration. A ledger or a staged change that cannot be read is
    said and never stops ordinary cycles.
    """
    try:
        return staged_cycle.turn(
            spec, store, default_budget=int(config.get("brakes.holdout_budget")),
            count_repeats=bool(config.get("brakes.holdout_count_repeats")), skip=skip,
            page=lambda title, body: page(handles["Workspace"], store, Severity.WARNING,
                                          title, body))
    except Exception as exc:  # noqa: BLE001 - an ordinary cycle needs none of it
        print(f"[sis] WARNING: the staged sensor column cannot be read: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def sibling_column(spec: Any) -> str | None:
    """:func:`sis.staged_cycle.sibling`; one that cannot be read is said by sensor_turn."""
    try:
        return staged_cycle.sibling(spec)
    except Exception as exc:  # noqa: BLE001 - a log line never stops a run
        return f"WARNING: the staged sensor column cannot be read: {type(exc).__name__}: {exc}"


def next_turn(handles: Mapping[str, Any], store: episodic.EpisodicStore, spec: Any
              ) -> staged_cycle.Turn | None:
    """:func:`sensor_turn`, or None while *spec* has a feature with a committed step.

    That feature is finished first.
    """
    if not isinstance(spec, FeatureContract) or (
            ray.get(handles["SelfModel"].feature.remote(spec.name)) or {}).get("steps"):
        return None
    return sensor_turn(handles, store, spec)


def neutral_cycle_status(impl: Mapping[str, Any]) -> str | None:
    """The neutral status an implementation outcome is recorded under, or None. Pure.

    Neutral means spend recorded, no bug filed, no breaker count: a verdict
    that says nothing against the loop. The gate decides for "no change" and
    "inconclusive" (its typed verdict, OMNI-208); the SWE decides for "no
    gain", because the same "no improvement" is neutral only when no feature
    is in progress (OMNI-138).
    """
    if impl.get("passed"):
        return None
    judged = verdict.read(impl)
    return (judged.neutral if judged else None) or (
        episodic.NO_GAIN if impl.get("no_gain") else None)


def _output_tokens(usage: Mapping[str, Any]) -> str:
    """The output tokens a proposal used, for the cycle line. Pure.

    A limit holds for one call. A proposal made over several turns therefore
    shows its total alone, and its last turn against that turn's limit
    (OMNI-347).
    """
    total, turns = usage.get("output_tokens"), usage.get("turns")
    if isinstance(turns, int):
        last, last_limit = usage.get("last_output_tokens"), usage.get("last_output_limit")
        text = f"out {total} tokens in {turns} turn{'' if turns == 1 else 's'}"
        return (f"{text}, last {last}/{last_limit}"
                if isinstance(last, int) and isinstance(last_limit, int) else text)
    limit = usage.get("output_limit")
    return f"out {total}" + (f"/{limit}" if isinstance(limit, int) else "") + " tokens"


def cycle_summary(result: Mapping[str, Any]) -> str:
    """One console line: what a cycle did, why, and what it cost. Pure (OMNI-123).

    The first AWS run printed ``cycle status: rolled_back`` and nothing else;
    the reason ("no improvement: … ratio 1.3384, 95% interval [1.2271,
    1.4743]") was only in the episodic log synced off the box afterwards. On a
    supervised run the console is what the operator reads, so the gate and
    the reason go there, as the log records them.
    """
    status = str(result.get("status", "unknown"))
    if status == "paused":
        detail = f"paused by an operator: {result.get('pause_reason')}"
    elif status == "circuit_breaker_open":
        detail = "circuit breaker open, no cycle ran (python -m sis.admin status)"
    elif status == "budget_denied":
        detail = ("actor budget share reached, no cycle ran"
                  if result.get("share_denied")
                  else "spend cap reached, no cycle ran")
    elif status == holdout.HOLDOUT_SPENT:
        detail = "holdout budget spent, no cycle ran (a human promotes a new fixture or raises it)"
    elif status == "error":
        detail = " ".join(str(result.get("reason") or "no reason recorded").split())
        detail = detail.removeprefix("error: ")
    elif status == episodic.STAGED_PASS:
        detail = (f"a model passed every gate with the staged column {result.get('column')} in; "
                  "it is held until the column is in specs/")
    elif status in ("verified_awaiting_human_merge", "feature_step"):
        base, cand = result.get("baseline_latency"), result.get("candidate_latency")
        timing = (f" (baseline {base:.6f}s -> candidate {cand:.6f}s)"
                  if isinstance(base, int | float) and isinstance(cand, int | float) else "")
        detail = (f"step {result.get('step')} committed to {result.get('branch')}{timing}"
                  if status == "feature_step"
                  else f"PR {result.get('pr_id')} awaits a human merge{timing}")
    else:
        reason = result.get("reason")
        if isinstance(reason, str) and reason:
            judged = verdict.read(result)
            detail = f"{judged.gate if judged else 'gate unknown'}: {' '.join(reason.split())}"
        else:
            detail = "no reason recorded"
    if result.get("brakes_unpersisted"):
        detail += (f"; brake state NOT saved ({result['brakes_unpersisted']}), "
                   "so the breaker is open")
    money = []
    cost, econ = result.get("cost_usd"), result.get("economics")
    if isinstance(cost, int | float):
        money.append(f"cost ${cost:.4f}")
    if isinstance(econ, Mapping):
        money.append(f"spent ${float(econ['spent_usd']):.4f} of "
                     f"${float(econ['budget_usd']):.2f}")
    usage = result.get("usage")
    if isinstance(usage, Mapping) and isinstance(usage.get("output_tokens"), int):
        money.append(_output_tokens(usage))
    held = result.get("holdout")
    if isinstance(held, Mapping) and status != holdout.HOLDOUT_SPENT:
        money.append(f"holdout {held.get('remaining')} of {held.get('limit')} left")
    if result.get("candidates"):
        money.append(parallel.describe(result["candidates"]))
    return f"[cycle] {status}: {detail}" + (f" ({'; '.join(money)})" if money else "")


# Outcomes whose PR no cycle verified: QA or the live canary turned it down, or
# a re-measurement could not tell (OMNI-70, L22). An ``error`` is not among
# them: it is not the candidate's doing, and its PR is left for a person.
UNVERIFIED_PR_STATUSES = frozenset({"qa_rejected", "canary_rejected",
                                    *episodic.NEUTRAL_STATUSES})


def pr_to_close(result: Mapping[str, Any]) -> str | None:
    """The PR a cycle's *result* opened and did not verify, if any (OMNI-70)."""
    pr_id = result.get("pr_id")
    if not pr_id or result.get("status") not in UNVERIFIED_PR_STATUSES:
        return None
    return str(pr_id)


def close_unverified_pr(ws: Any, result: Mapping[str, Any]) -> bool | None:
    """Close, never merge, the PR of a cycle that did not verify it (OMNI-70).

    Left open, the next start adopted it as a decision to wait for (OMNI-136)
    and the loop stalled on its own rejected PR until a person closed it.
    None when there is nothing to close; False when the close failed, which
    is logged and never fails the cycle: the hold still catches the PR.
    """
    pr_id = pr_to_close(result)
    if pr_id is None:
        return None
    reason = result.get("reason")
    comment = (f"The loop closed this PR without merging it: the cycle ended "
               f"`{result.get('status')}`" + (f": {reason}" if reason else ".") +
               "\n\nNothing was promoted. A later cycle proposes afresh.")
    try:
        ray.get(ws.close_pr.remote(pr_id, comment))
    except Exception as exc:  # noqa: BLE001 - the outcome stands; the hold catches the PR
        print(f"[sis] WARNING: PR {pr_id} not closed after {result.get('status')}: {exc}. "
              "The next start holds on it until a human closes it.", file=sys.stderr)
        return False
    return True


def rejection_bug(
    story_id: str, judged: verdict.Verdict | None, *, pr_id: str | None = None
) -> tuple[str | None, str]:
    """The reject gate of a rejected cycle, and the summary its bug is filed under. Pure.

    One rule for the SWE's rejection and QA's (*pr_id* given), so neither
    loses what the other keeps (OMNI-56, M17): the gauntlet's reason, the gate
    the CEO weighs, and a harness fault filed as what it is (OMNI-37): the
    sandbox broke, the candidate was never judged.
    """
    gate = judged.gate if judged else None
    reason = judged.detail if judged else None
    where = f"QA of {story_id} (PR {pr_id})" if pr_id else story_id
    if gate == "harness":
        headline = f"Infrastructure fault (sandbox) during {where} — the candidate was not judged"
    elif pr_id:
        headline = f"QA rejected {story_id} (PR {pr_id})"
    else:
        headline = f"Cycle failed for {story_id}"
    return gate, f"{headline}: {reason}" if reason else headline


def cycle_outcome(approved: bool, canary: dict[str, Any] | None) -> tuple[str, bool, str | None]:
    """Fold QA's verdict and (if one ran) the canary's into one cycle outcome.

    Pure — no Ray, no I/O — per the project convention that decision logic is
    unit-testable without standing up a cluster (``evaluate_brakes``,
    ``verdict.read``, ``loop.decide``). Returns ``(status, success,
    canary_reason)``.

    Before OMNI-14, QA approval alone decided success; a live canary
    (OMNI-14, ``canary_backend="serve"``) can now reject a candidate QA
    already approved — exactly the failure mode it exists to catch, since it
    sees real concurrency and queueing the offline gauntlet cannot. That
    rejection has to be able to change the outcome, not just ride along in
    the returned dict unread. ``canary`` is None when QA rejected (no canary
    runs) or the legacy backend ran (no ``canary_passed`` key at all, so it
    defaults True and this reduces to the pre-OMNI-14 behaviour exactly).
    """
    canary_passed = True if canary is None else bool(canary.get("canary_passed", True))
    canary_reason = None if canary is None else canary.get("reason")
    success = approved and canary_passed
    status = ("verified_awaiting_human_merge" if success
              else "canary_rejected" if approved else "qa_rejected")
    return status, success, canary_reason


def canary_bug_summary(canary: Mapping[str, Any] | None, story_id: str,
                       pr_id: str) -> str | None:
    """The bug a live-canary rejection still needs filed, or None.

    ``DevOps.deploy_canary`` files its own bug for a rejected verdict and
    returns its id as ``bug_id``; that rejection gets no second bug (OMNI-72).
    An error during the canary returns no ``bug_id``, so the cycle files one.
    """
    if canary and canary.get("bug_id"):
        return None
    reason = canary.get("reason") if canary else None
    return f"Live canary rejected {story_id} (PR {pr_id}): {reason}"


def canary_neutral_status(canary: Mapping[str, Any] | None) -> str | None:
    """The neutral status a canary result maps to, or ``None``. Pure.

    A live canary whose paired latency interval could not tell (OMNI-50) is
    neither a pass nor a rejection; its typed verdict is read like QA's
    inconclusive benchmark, so the two can never disagree about what is benign.
    """
    if canary is None or canary.get("canary_passed", True):
        return None
    judged = verdict.read(canary)
    return judged.neutral if judged else None


def run_cycle(
    handles: dict[str, Any],
    proposal_title: str,
    proposal_body: str,
    *,
    estimate_usd: float = DEFAULT_ESTIMATE_USD,
    contract_name: str | None = None,
    canary_backend: str | None = None,
    retrain: bool = False,
    allowance_usd: float | None = None,
) -> dict[str, Any]:
    """Run one full intake→spec→epic→story→implement→review→canary cycle.

    *contract_name* selects which registered target to optimise or build (see
    ``sis.contract.REGISTERED_CONTRACTS``); None keeps the bootstrap target.
    Passed to BOTH the SWE and QA so they judge the candidate against the
    same oracle — and passed explicitly rather than via ``SIS_CONTRACT``
    because the role actors are separate processes that cannot see an env
    var exported after bootstrap().

    *canary_backend* selects ``DevOps.canary()``'s backend ("serve" for a real
    Ray Serve deployment judged against live traffic; anything else keeps the
    legacy in-memory/real ``Cloud`` recording). Same reasoning as
    *contract_name*: an explicit argument, not ``SIS_CANARY`` alone, because
    DevOps is an already-running actor by the time this runs.

    *retrain* is a cycle the model-error trigger started (OMNI-237). A built
    feature is then not "nothing to build": the already-built shortcut is
    skipped and the SWE proposes from the merged module. The result's
    ``proposed`` says whether a proposal came back (OMNI-254), which is what
    the futility stop counts.

    *allowance_usd* is the most this cycle may spend, below what the spend cap
    has left: a modelled actor's budget share while another has work too
    (:mod:`sis.budget_share`, OMNI-358). A workbench proposal is given less to
    spend to stay within it; a retry that would pass it is not made. None, one
    actor's run, changes nothing.

    **An exception inside a cycle is an outcome, not a crash** (OMNI-55, M16).
    Whatever raises once the cycle has started (a 403 from the VCS, a 500 from
    the work tracker, a role actor's error) is recorded as status ``error``:
    the cost so far charged to the CEO, the failure counted toward the
    breaker, a bug filed, a human paged, a canary set this cycle retired. So
    the spend cap sees every dollar, and ``--loop`` goes on until the breaker
    says stop. Only the refusals above still raise, before anything is spent;
    and if the CEO itself cannot be told, the exception is raised again,
    because a loop that cannot reach its brakes must not go on."""
    # Fail fast, before any spend or artifacts: an untrusted (non-stub) proposer
    # requires the kernel-enforced docker sandbox so its code can't read host
    # credentials (KNOWN_ISSUES.md M1). validate() re-checks as a backstop.
    gauntlet.ensure_sandbox_allows_proposer()
    # A model with no price would spend what the cap cannot count (L25).
    llm.ensure_proposer_priced()
    # Backstop for bootstrap()'s check: configuration can change between the
    # two (a CLI overlay, an edited config.yml), and this is before any spend.
    ensure_brake_persistence()
    # Same moment, same reason: the Serve canary refuses anything but the
    # stub's candidate until a human lifts that (OMNI-49, M19).
    gauntlet.ensure_canary_allows_proposer(canary_backend)

    ws = handles["Workspace"]
    sm = handles["SelfModel"]
    # The Serve canary judges a candidate's latency against a reference, and a
    # Class-2 feature has neither (OMNI-147): refused before any spend.
    if (canary_backend or config.get("canary.backend")) == "serve":
        named = contract_name or config.get("contracts.default")
        if isinstance(ray.get(sm.contract_by_name.remote(named)) if named else None,
                      FeatureContract):
            raise RuntimeError(
                f"canary.backend='serve' cannot judge contract {named!r}: it is a feature "
                "(Class 2), with no reference or benchmark to compare. Leave canary.backend "
                "unset (the in-memory canary) for it.")
    # The workbench runs model-written code on purpose (OMNI-206): only in
    # docker, refused before any spend. Its spend limit is what the cycle
    # reserves then, since a proposal made with it may spend up to that.
    named_spec = (ray.get(sm.contract_by_name.remote(named_bench))
                  if (named_bench := contract_name or config.get("contracts.default"))
                  else None)
    backend, runs = str(config.get("proposer.backend")), int(config.get("proposer.workbench_runs"))
    if (why := workbench.refusal(named_spec, backend, runs, gauntlet.sandbox_mode())) is not None:
        raise RuntimeError(why)
    # Held-out weeks the proposing model may have read about (OMNI-226): said,
    # or refused before any spend, as proposer.memorised_weeks asks.
    rule = memorised.configured_rule()
    if (why := memorised.refusal(named_spec, rule)) is not None:
        raise RuntimeError(why)
    if (standing := memorised.standing(named_spec, rule)) is not None:
        print(f"[sis] {standing}", file=sys.stderr)
    uses_workbench = workbench.applies(named_spec, backend, runs)
    asked_usd, estimate_usd = estimate_usd, reserved_usd(named_spec, estimate_usd)
    full_usd, needed_usd = estimate_usd, 0.0
    if allowance_usd is not None:
        needed_usd = least_usd(named_spec, asked_usd)
        estimate_usd = min(full_usd, allowance_usd)
    bench_review_usd = _bench_review_usd(named_spec)

    def _spend_limit(reserved: float) -> dict[str, float]:
        """What a proposal may spend of *reserved*, where that is less than usual."""
        if bench_review_usd is None or reserved >= full_usd:
            return {}
        return {"spend_usd": max(0.0, reserved - bench_review_usd)}

    ceo, pm, cto, designer, swe, qa, devops = (
        handles["CEO"], handles["PM"], handles["CTO"],
        handles["Designer"], handles["SWE"], handles["QA"], handles["DevOps"],
    )

    proposer = str(config.get("proposer.backend"))
    store = episodic.get_episodic_store()

    # The contract this cycle runs against, as far as it is known yet: the
    # caller's choice until the SWE has resolved it (OMNI-121). _record stamps
    # it on every result, so the episodic log says which target a cycle was
    # about — the first AWS run's log could not.
    known_contract: dict[str, str | None] = {"name": contract_name}
    called: dict[str, Any] = {"model": None, "usage": None, "gauntlet_seed": None,
                              "worst_miss": None}
    # What this cycle has cost and produced so far, for the error path below:
    # whether the CEO has been told of the cost, and a canary to retire.
    # "precharged" is the part of cost_usd the CEO has already counted: the
    # cut-off call before a retry (OMNI-219). "reserved" is what the CEO holds
    # for the call in flight, charged if the SWE's process dies during it.
    # When the step works on several candidates (OMNI-353), "slots" gives the
    # reservations an outcome replaces for what it cost, and "open" holds those
    # not replaced yet. None: an outcome replaces them all.
    seen: dict[str, Any] = {"cost_usd": 0.0, "charged": False, "precharged": 0.0,
                            "reserved": estimate_usd, "slots": None, "open": {}}

    def _slots() -> dict[str, Any]:
        return {} if seen["slots"] is None else {"slots": seen["slots"](_unreported())}

    def _replaced(named: Mapping[str, Any]) -> None:
        """The CEO has the outcome: what it replaced is no longer open."""
        for name in named.get("slots", list(seen["open"])):
            seen["open"].pop(name, None)
        seen["charged"] = True

    def _unreported() -> float:
        """What the cycle cost that the CEO has not counted yet."""
        return max(0.0, float(seen["cost_usd"]) - float(seen["precharged"]))

    def _outcome(*, success: bool, gate: str | None = None,
                 halt: str | None = None) -> str | None:
        """Tell the CEO how the cycle ended and what it cost. Once per cycle."""
        named = _slots()
        trip: str | None = ray.get(ceo.report_outcome.remote(
            success=success, cost_usd=_unreported(), reject_gate=gate, halt=halt, **named))
        _replaced(named)
        return trip

    def _neutral() -> str | None:
        named = _slots()
        trip: str | None = ray.get(ceo.record_neutral.remote(
            cost_usd=_unreported(), **named))
        _replaced(named)
        return trip

    def _file_bug(summary: str) -> str | None:
        """File a bug, or say that it could not be filed. Never ends the cycle:
        the outcome it reports is already decided, and often already charged."""
        try:
            return str(ray.get(devops.file_bug.remote(summary)))
        except Exception as exc:  # noqa: BLE001
            print(f"[sis] WARNING: bug not filed ({type(exc).__name__}: {exc}): {summary}",
                  file=sys.stderr)
            return None

    # The holdout budget of the contract this cycle names (OMNI-207, D5), once
    # _cycle has read it: its fixture digest goes on the record, and the
    # result reports where the budget stands after this cycle.
    held: dict[str, holdout.Budget | None] = {"budget": None}

    def _holdout_budget() -> holdout.Budget | None:
        """The named contract's holdout budget, from the episodic records."""
        named = contract_name or config.get("contracts.default")
        spec = ray.get(sm.contract_by_name.remote(named)) if named else None
        if spec is None:
            return None  # the bootstrap target, or an unknown name the SWE refuses
        repeats = holdout.counts_repeats(
            spec.holdout_count_repeats, bool(config.get("brakes.holdout_count_repeats")))
        return holdout.budget(spec.name, spec.backtests, spec.holdout_budget,
                              int(config.get("brakes.holdout_budget")),
                              holdout.recorded_events(store), count_repeats=repeats)

    def _record(res: dict[str, Any], cost: float = 0.0) -> dict[str, Any]:
        # The id the cycle's episodic record is written under, on the result
        # too: the futility stop records a retrain under it (OMNI-255).
        res.setdefault("cycle_id", seen.get("cycle_id") or episodic.EpisodicEvent.new_cycle_id())
        # A cycle spent on a staged sensor column (OMNI-367): not a retrain of
        # the merged model, and its judgement counts by the held-out weeks.
        if (turn := seen.get("sensor")) is not None:
            res.update(staged=turn.record.digest, column=turn.column, staged_weeks=turn.weeks)
        res.setdefault("contract", known_contract["name"])
        budget = held["budget"]
        if budget is not None and res["contract"] == budget.contract:
            res.setdefault("holdout_digest", budget.digest)
        # The model this cycle called, as the SWE reports it; None when none was
        # (the stub, a pause, an already-built feature). Not the configured one,
        # which the log used to stamp on every cycle (L53, OMNI-150).
        res.setdefault("model", called["model"])
        # The call's token counts and limit, so a cut-off shows in the log and on
        # the console line (OMNI-220). None when no call was made.
        res.setdefault("usage", called["usage"])
        # The seed the SWE's gauntlet ran with, for the private log only
        # (OMNI-338): a verdict can be rerun from it. None when none ran.
        res.setdefault("gauntlet_seed", called["gauntlet_seed"])
        res.setdefault("worst_miss", called["worst_miss"])
        # Whether a proposal came back: the futility stop counts only retrains
        # that got one (OMNI-237, OMNI-254).
        res.setdefault("proposed", bool(seen.get("proposed")))
        # What the cycle cost and where spend stands, on every result — the
        # console line (cycle_summary, OMNI-123) reports both for every exit.
        res.setdefault("cost_usd", cost)
        # Which candidate of which step, when it worked on several (OMNI-353).
        res.setdefault("step_id", seen.get("step_id"))
        res.setdefault("slot", seen.get("slot"))
        res.setdefault("economics", ray.get(ceo.economics.remote()))
        # A PR this cycle opened and did not verify is closed (OMNI-70).
        if (closed := close_unverified_pr(ws, res)) is not None:
            res["pr_closed"] = closed
        # Episodic logging + CEO-state persistence are auxiliary — they must never
        # break a cycle. The driver is the single writer (keeps DuckDB happy).
        try:
            event = episodic.event_from_cycle_result(
                res, cost_usd=cost, proposer=proposer, model=res["model"])
            if seen.get("recorded"):
                # A staged judgement wrote its own row, and is in the budget already.
                res.setdefault("holdout", budget.as_dict() if budget is not None else None)
                return _saved(res)
            if budget is not None and event.holdout_digest == budget.digest:
                # Reported with the outcome: where the budget stands after it,
                # which is where the step's next candidate finds it.
                held["budget"] = standing = budget.after(event)
                res.setdefault("holdout", standing.as_dict())
            store.append(event)
        except Exception:  # noqa: BLE001
            pass
        return _saved(res)

    def _saved(res: dict[str, Any]) -> dict[str, Any]:
        # Persist the CEO's brake/spend state so it survives a restart (L9). A
        # failure opens the breaker (OMNI-157, H12); the cycle's outcome stands.
        if not seen.get("unpersisted") and (unsaved := _persist_brakes()) is not None:
            res["breaker_bug_id"] = _stop_unpersisted(unsaved) or res.get("breaker_bug_id")
            res["brakes_unpersisted"] = str(unsaved)
        return res

    def _persist_brakes() -> Exception | None:
        """Save the CEO's state; the exception if it could not be saved.

        A store that keeps a later version instead (``sis.admin`` saved one
        first, OMNI-158) is no failure: that version includes this one."""
        try:
            store.save_state("ceo", ray.get(ceo.state_snapshot.remote()))
        except Exception as exc:  # noqa: BLE001
            return exc
        return None

    def _stop_unpersisted(exc: Exception) -> str | None:
        """The brake state cannot be saved: open the breaker, file a bug, page.

        A loop that cannot record its spend must not go on spending (OMNI-157,
        H12). It used to warn and go on, so a restart restored the last state
        that had been saved and forgot every dollar since. The state on disk
        still holds the reservation of the last cycle that was saved, which a
        restart counts as spent. A refused save is often the store declining
        to overwrite state it could not read (OMNI-61), which a restart turns
        into an open breaker anyway."""
        seen["unpersisted"] = True
        print(f"[sis] WARNING: brake state not persisted: {exc}", file=sys.stderr)
        ws.emit.remote("brake_state.save_failed", error=str(exc))
        reason = (f"brake state not persisted ({exc}); a restart would not see the spend "
                  "counted since the last save. Make the store writable, then run "
                  "`python -m sis.admin reset-breaker`.")
        ray.get(ceo.trip.remote(reason))
        # Paged even when the breaker was already open (this cycle's outcome
        # may have tripped it): that page did not say the state was not saved.
        return _breaker_alarm(reason)

    def _breaker_alarm(trip: str | None) -> str | None:
        """File the breaker bug and page a human — on a fresh trip only.

        The bug is the audit trail; the page is what reaches a person (OMNI-62).
        One helper for every place the CEO can report a trip, so no path files
        the bug and forgets the page.
        """
        if not trip:
            return None
        bug_id = _file_bug(f"CIRCUIT BREAKER OPEN — human attention required: {trip}")
        econ = ray.get(ceo.economics.remote())
        page(ws, store, Severity.CRITICAL, f"circuit breaker open: {trip}",
             f"The loop has stopped starting cycles: {trip}.\n"
             f"Spent ${econ['spent_usd']:.4f} of ${econ['budget_usd']:.2f}; "
             f"accepted {int(econ['accepted'])}. Filed as {bug_id}.\n"
             "Inspect with `python -m sis.admin status`; clear it deliberately with "
             "`python -m sis.admin reset-breaker --reason \"...\"` (spend is not reset).")
        return bug_id

    def _cycle() -> dict[str, Any]:
        # 1. Budget & goal gate (CEO). Reconcile any newer offline spend on disk
        # (sis.research, sis.text_signals, sis.admin) before checking brakes (OMNI-379).
        was_open = bool(ray.get(ceo.breaker_open.remote()))
        synced_offline = False
        disk_ceo: dict[str, Any] | None = None
        if hasattr(ceo, "sync_from_disk"):
            try:
                disk_ceo = store.load_state("ceo")
            except episodic.StateUnreadable:
                disk_ceo = None
            if disk_ceo is not None:
                synced_offline = bool(ray.get(ceo.sync_from_disk.remote(disk_ceo)))
        # A pause is checked first and recorded as
        # its own status: an operator's decision, not a brake that tripped.
        if (paused := ray.get(ceo.pause_reason.remote())) is not None:
            # "pause_reason", not "reason": the episodic log reads "reason" as a
            # gauntlet rejection, and an operator's note is not one.
            return _record({"status": "paused", "pause_reason": paused})
        if ray.get(ceo.breaker_open.remote()):
            if (synced_offline and not was_open
                    and not (isinstance(disk_ceo, Mapping) and disk_ceo.get("tripped"))):
                why = ray.get(ceo.state_snapshot.remote())["trip_reason"]
                return _record({"status": "circuit_breaker_open",
                                "breaker_bug_id": _breaker_alarm(why)})
            return _record({"status": "circuit_breaker_open"})
        # The holdout budget (OMNI-207, D5), before any spend: a contract whose
        # held-out fixture has judged its limit of candidates runs no more.
        # Neutral, like convergence: nothing is broken, and a human decides.
        if (budget := _holdout_budget()) is not None:
            held["budget"] = budget
            known_contract["name"] = known_contract["name"] or budget.contract
            print(f"[sis] {budget.describe()}", flush=True)
            if budget.exhausted:
                page(ws, store, Severity.WARNING,
                     f"holdout budget spent: {budget.contract}", holdout.refusal(budget))
                return _record({"status": holdout.HOLDOUT_SPENT,
                                "holdout": budget.as_dict()})
        # A rollback merged since the last cycle: this one starts from the
        # restored version and refuses the one taken back (OMNI-359).
        if (line := settle_rollbacks(handles, store)) is not None:
            print(line, file=sys.stderr)
        # A staged sensor column to judge, or its held model to bring (OMNI-367).
        turn = next_turn(handles, store, named_spec)
        if turn is not None and turn.refused:
            print(f"[sis] staged column {turn.column} is not judged this cycle: {turn.refused}",
                  file=sys.stderr)
            turn = None
        if turn is not None and turn.kind == staged_cycle.BRING:
            seen["reserved"] = held_model_usd(estimate_usd)     # its proposal is paid for
        # Several candidates at once (OMNI-353), when asked for and affordable.
        # A feature with a committed step is finished or revised: one candidate.
        slots: parallel.Slots | None = None
        if (turn is None and (wanted := int(config.get("loop.parallel_candidates"))) > 1
                and isinstance(named_spec, FeatureContract)
                and not (ray.get(sm.feature.remote(named_spec.name)) or {}).get("steps")):
            state = ray.get(ceo.state_snapshot.remote())
            available = (float(ray.get(ceo.economics.remote())["budget_usd"])
                         - float(state["spent_usd"]) - float(state["reserved_usd"]))
            slots = parallel_slots(
                named_spec, wanted, estimate_usd=asked_usd,
                available_usd=(available if allowance_usd is None
                               else min(available, allowance_usd)),
                judgements_left=budget.remaining if budget is not None else None)
            if slots is None or slots.width < wanted:
                print(f"[sis] {wanted} candidates at once asked for, "
                      f"{slots.width if slots else 1} fit what is left of the spend cap and "
                      "the holdout budget", file=sys.stderr)
        # Reserved and saved before anything is spent (OMNI-157, H12; OMNI-373, H25):
        # both single-slot and parallel reservations settle any orphaned hold from a
        # killed driver first, so a resulting breaker trip stops the cycle before
        # any LLM spend and pages once.
        before_version = int(ray.get(ceo.state_snapshot.remote())["version"])
        share_refused = False
        if slots is not None:
            approved = ray.get(ceo.reserve_slots.remote(slots.reservations()))
        else:
            # Below what the cycle needs, a share is refused without touching the cap.
            bringing = turn is not None and turn.kind == staged_cycle.BRING
            share_refused = not bringing and estimate_usd < needed_usd
            approved = (not share_refused) and ray.get(
                ceo.reserve.remote(float(seen["reserved"])))
        if not approved:
            if share_refused:
                # Actor share alone refused this cycle; the global cap may still
                # have room for other actors, so do not page CRITICAL (OMNI-398).
                return _record({"status": "budget_denied", "share_denied": True})
            settled = int(ray.get(ceo.state_snapshot.remote())["version"]) != before_version
            if settled and (unsaved := _persist_brakes()) is not None:
                bug_id = _stop_unpersisted(unsaved)
                return _record({"status": "circuit_breaker_open", "breaker_bug_id": bug_id,
                                "brakes_unpersisted": str(unsaved)})
            if ray.get(ceo.breaker_open.remote()):
                # Settling a cycle or step that never reported opened it.
                why = ray.get(ceo.state_snapshot.remote())["trip_reason"]
                return _record({"status": "circuit_breaker_open",
                                "breaker_bug_id": _breaker_alarm(why)})
            econ = ray.get(ceo.economics.remote())
            page(ws, store, Severity.CRITICAL, "spend cap reached: cycle refused",
                 f"A cycle estimated at ${seen['reserved']:.2f} would exceed the budget: "
                 f"spent ${econ['spent_usd']:.4f} of ${econ['budget_usd']:.2f}. No cycle "
                 "runs until the budget (brakes.budget_usd) is raised.")
            return _record({"status": "budget_denied"})
        # Baseline spent_usd after sync_from_disk and orphaned-reservation settlement,
        # so multi-actor share accounting only charges this cycle's own spend (OMNI-399).
        base_spent[0] = float(ray.get(ceo.economics.remote())["spent_usd"])
        if (unsaved := _persist_brakes()) is not None:
            bug_id = _stop_unpersisted(unsaved)
            return _record({"status": "circuit_breaker_open", "breaker_bug_id": bug_id,
                            "brakes_unpersisted": str(unsaved)})

        if turn is not None and turn.kind == staged_cycle.JUDGE:
            # No plan, story or branch: nothing is built until the column is in specs/.
            seen.update(sensor=turn, cycle_id=episodic.EpisodicEvent.new_cycle_id(),
                        story_id=f"staged column {turn.column}")
            held["budget"] = turn.budget
            print(f"[sis] this cycle tries the staged column {turn.column} "
                  f"(digest {turn.record.digest[:12]}); specs/ is not touched", flush=True)
            impl = _try_column(turn, None)
            _implemented(impl)
            return _retried(impl, {"spec_id": "none", "feature_story_id": seen["story_id"]},
                            lambda limit: _try_column(turn, limit))

        # A Class-2 feature already built has nothing to plan (OMNI-149, L52): the
        # check costs nothing, so it comes before any page or issue is filed.
        # A held model must be judged against the merged one, as a retrain is.
        improving = retrain or turn is not None
        built = None if improving else ray.get(swe.already_built.remote(contract_name))
        if built is not None:
            known_contract["name"] = built["contract"]
            trip = _neutral()
            return _record({"status": episodic.NO_GAIN, "reason": built["reason"],
                            verdict.KEY: built.get(verdict.KEY),
                            "candidate_sha": built["candidate_sha"],
                            "breaker_bug_id": _breaker_alarm(trip),
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())})

        # 2–4 happen once per feature (OMNI-135): a step of a feature in progress
        # works under the plan its first step made, so a feature files one spec,
        # one epic and one story rather than one of each per cycle.
        plan = ray.get(cto.open_plan.remote(contract_name))
        if plan is None:
            # 2. Intake: a non-technical user drops a proposal into the proposal space.
            proposal = ray.get(ws.create_page.remote(
                space_keys()["proposal"], proposal_title, proposal_body, None, ["proposal"]))

            # 3. Spec & design (PM + Designer).
            spec_id = ray.get(pm.refine_proposal.remote(proposal.id))
            ray.get(designer.outline.remote(spec_id))

            # 4. Plan (CTO → Jira epic + stories).
            plan = ray.get(cto.plan.remote(spec_id, contract_name))
        elif plan.get("resumed"):
            print(f"[sis] carrying on {plan['resumed']} ({plan['steps']} step(s) committed), "
                  "left unfinished by an earlier run", file=sys.stderr)
        spec_id = str(plan["spec_id"])
        story_id = str(plan["feature_story_id"])
        seen.update(spec_id=spec_id, story_id=story_id)

        # 5. Implement (SWE → validated change on a feature branch + PR).
        # What earlier runs rejected, from this box's log and the logs fetched
        # from earlier boxes: a new box must not pay to judge it again (OMNI-189).
        earlier = _earlier_rejections(store)
        brought: dict[str, Any] = {}    # the held model, in place of a proposal
        if slots is not None or turn is not None:
            asked = ray.get(swe.question.remote(story_id, contract_name, earlier=earlier,
                                                retrain=improving))
            if asked is not None and "ask" in asked and slots is not None:
                return _several(slots, asked["ask"], plan, earlier)
            if asked is not None and "ask" in asked and turn is not None:
                print(f"[sis] the first candidate is the model held for {turn.column}: it "
                      "passed from staging, and its proposal is paid for", flush=True)
                brought["proposal"] = Proposal(turn.held, 0.0, turn.model)
            elif asked is not None:
                _implemented(asked["done"])
                return _conclude(asked["done"], plan)
            # One candidate after all (a branch left by an earlier run holds a
            # step already): what is reserved covers it, and its outcome
            # replaces all of it. Only a held model's review was reserved, and
            # this step may ask for a proposal.
            elif turn is not None and float(seen["reserved"]) < estimate_usd:
                if estimate_usd < needed_usd or not ray.get(
                        ceo.reserve_retry.remote(0.0, estimate_usd)):
                    trip = _neutral()
                    return _record({"status": "budget_denied", "spec_id": spec_id,
                                    "story_id": story_id,
                                    "breaker_bug_id": _breaker_alarm(trip)})
                seen["reserved"] = estimate_usd
                if (unsaved := _persist_brakes()) is not None:
                    bug_id = _stop_unpersisted(unsaved)
                    return _record({"status": "circuit_breaker_open", "breaker_bug_id": bug_id,
                                    "brakes_unpersisted": str(unsaved)})
        pending = swe.implement.remote(story_id, contract_name, earlier=earlier,
                                      retrain=improving, **brought,
                                      **_spend_limit(estimate_usd))
        # From here the SWE may pay for a proposal. Its step reports the cost
        # even when it fails (OMNI-55), unless its process dies: then the
        # cost is unknown, and _failed charges the reservation (OMNI-157).
        seen["implementing"] = True
        impl = ray.get(pending)
        seen["implementing"] = False
        _implemented(impl)

        def _again(limit: int) -> dict[str, Any]:
            pending = swe.implement.remote(story_id, contract_name, limit,
                                           earlier=earlier, retrain=improving,
                                           **_spend_limit(float(seen["reserved"])))
            seen["implementing"] = True
            again: dict[str, Any] = ray.get(pending)
            seen["implementing"] = False
            return again

        return _retried(impl, plan, _again)

    def _try_column(turn: staged_cycle.Turn, limit: int | None) -> dict[str, Any]:
        """A proposal for the staged column, judged from staging (OMNI-367).

        The result is shaped as ``SWE.implement``'s, its cost always on it. A
        process killed on the way leaves what the CEO reserved, saved before
        this, and a column with no verdict.
        """
        spec = named_spec
        assert isinstance(spec, FeatureContract)
        merged = str(ray.get(ws.live_target_source.remote(spec.target_path)) or "")
        local = pathlib.Path(spec.target_file)
        merged = merged or (local.read_text(encoding="utf-8") if local.exists() else "")
        proposers: Any = Proposer
        worker = proposers.remote()
        try:
            with staged_exam.opened(spec, turn.record.digest, approved=sensor_sources.load(),
                                    **staged_cycle.where()) as exam:
                made: Proposal = ray.get(worker.propose.remote(
                    {"current_source": merged, "baseline_latency": 0.0,
                     "contract": exam.contract, "history": turn.notes, "findings": (),
                     "task": turn.task, "output_limit": limit}, number=1,
                    spend_usd=_spend_limit(float(seen["reserved"])).get("spend_usd")))
        except ray.exceptions.RayError as exc:
            # Its process ended: what it spent is unknown, so all of it is charged.
            made = Proposal(None, float(seen["reserved"]), failure="error",
                            reason=episodic.error_reason(exc, "the proposer's process ended"))
        finally:
            ray.kill(worker)
        impl: dict[str, Any] = {
            "passed": False, "pr_id": None, "contract": spec.name, "cost_usd": made.cost_usd,
            "model": made.model, "usage": made.usage, "candidate_sha": made.sha,
            "proposed": made.answered}
        if made.candidate is None:
            cut_off = made.failure == "cut_off"
            reason = f"proposer: {made.reason}" if made.failure != "error" else made.reason
            return {**impl, **verdict.carried(
                        reason, "error" if made.failure == "error" else "proposer"),
                    **({"cut_off": True, "cut_off_limit": made.limit} if cut_off else {})}
        total = float(seen["precharged"]) + made.cost_usd
        try:
            result, after = staged_cycle.judged(
                turn, spec, made.candidate, incumbent=merged or None, store=store,
                default_budget=int(config.get("brakes.holdout_budget")),
                count_repeats=bool(config.get("brakes.holdout_count_repeats")),
                proposer=proposer, cost_usd=total, model=made.model,
                cycle={"cycle_id": seen["cycle_id"], "story_id": seen["story_id"],
                       "usage": made.usage},
                page=lambda title, body: page(ws, store, Severity.WARNING, title, body))
        except Exception as exc:  # noqa: BLE001 - reported with its cost, never lost
            traceback.print_exception(exc, file=sys.stderr)
            return {**impl, **verdict.carried(episodic.error_reason(
                exc, "while judging a staged column, after the proposal"), "error")}
        if after is not None:
            seen["recorded"], held["budget"] = True, after
        return {**impl, **result}

    def _retried(impl: dict[str, Any], plan: Mapping[str, Any],
                 again: Callable[[int], dict[str, Any]]) -> dict[str, Any]:
        """The cycle's end, after *again* where the first proposal was cut off."""
        cost_usd = float(seen["cost_usd"])

        # A proposal cut off at its output limit is retried once, at a larger
        # one (OMNI-219, Olaf's option B). The cut-off call is charged and the
        # retry reserved and saved before it is sent, like a cycle of its own;
        # the spend cap may refuse it. Cut off again, the run stops below. One
        # that met the workbench's spend limit is not retried (OMNI-365).
        halt: str | None = None
        retry_limit = cut_off_retry_limit(
            impl, int(config.get("proposer.retry_output_limit")))
        if impl.get("cut_off") and impl.get("cut_off_limit") == "spend":
            impl.update(verdict.carried(
                f"{impl['reason']}; not retried: if this repeats, raise "
                "proposer.workbench_spend_usd", "proposer"))
        if retry_limit is not None:
            first_usage = impl.get("usage")
            first_limit = (first_usage.get("output_limit")
                           if isinstance(first_usage, Mapping) else None)
            seen_input = (int(first_usage.get("input_tokens", 0) or 0)
                          + int(first_usage.get("cache_creation_tokens", 0) or 0)
                          + int(first_usage.get("cache_read_tokens", 0) or 0)
                          if isinstance(first_usage, Mapping) else 0)
            wb_spend = float(config.get("proposer.workbench_spend_usd"))
            wb_unaffordable = False
            if uses_workbench:
                try:
                    wb_model = str(impl.get("model") or llm.configured_model(role="proposer"))
                    wb_min = workbench.turn_bound_usd(0, retry_limit, wb_model)
                    wb_unaffordable = wb_min > wb_spend
                except (cost.UnpricedModel, ValueError):
                    wb_min = 0.0
            if uses_workbench and wb_unaffordable:
                impl["reason"] = (
                    f"{impl['reason']}; not retried at {retry_limit}: "
                    f"proposer.workbench_spend_usd (${wb_spend:g}) cannot cover "
                    f"{retry_limit} output tokens (${wb_min:.2f})")
            else:
                share_left = (math.inf if allowance_usd is None else allowance_usd - cost_usd)
                retry_estimate = (
                    min(estimate_usd, max(share_left, needed_usd)) if uses_workbench
                    else _cross_model_retry_estimate_usd(
                        retry_limit, impl.get("model"), seen_input_tokens=seen_input))
                if retry_estimate > share_left:
                    impl["reason"] = (f"{impl['reason']}; not retried at {retry_limit}: the "
                                      f"retry's ${retry_estimate:.2f} would pass the "
                                      f"${share_left + cost_usd:.2f} this actor may spend on "
                                      "the cycle")
                elif not ray.get(ceo.reserve_retry.remote(cost_usd, retry_estimate)):
                    impl["reason"] = (f"{impl['reason']}; not retried at {retry_limit}: the "
                                      f"retry's ${retry_estimate:.2f} would breach the spend cap")
                else:
                    seen.update(precharged=cost_usd, reserved=retry_estimate)
                    if (unsaved := _persist_brakes()) is not None:
                        bug_id = _stop_unpersisted(unsaved)
                        seen["charged"] = True  # the cut-off call is counted; nothing else ran
                        return _record({"status": "circuit_breaker_open", "breaker_bug_id": bug_id,
                                        "brakes_unpersisted": str(unsaved)}, cost_usd)
                    print(f"[sis] proposal cut off at {first_limit} output tokens "
                          f"(${cost_usd:.4f}); retrying once at {retry_limit}", file=sys.stderr)
                    impl = again(retry_limit)
                    cost_usd += float(impl.get("cost_usd", 0.0))
                    called["model"] = impl.get("model") or called["model"]
                    called["usage"] = impl.get("usage")
                    called["gauntlet_seed"] = impl.get("gauntlet_seed")
                    called["worst_miss"] = impl.get("worst_miss")
                    seen.update(cost_usd=cost_usd, pr_id=impl.get("pr_id"),
                                candidate_sha=impl.get("candidate_sha"))
                    # The reason stays the retry's own, which the gate and the
                    # neutral statuses are read from; its usage shows the larger limit.
                    if impl.get("cut_off"):
                        halt = cut_off_twice(first_limit, retry_limit,
                                             impl.get("cut_off_limit"))
        return _conclude(impl, plan, halt)

    def _implemented(impl: Mapping[str, Any]) -> None:
        """Take over what the SWE's step reports: its cost, model and candidate."""
        known_contract["name"] = impl.get("contract", contract_name)
        called["model"] = impl.get("model")
        called["usage"] = impl.get("usage")
        called["gauntlet_seed"] = impl.get("gauntlet_seed")
        called["worst_miss"] = impl.get("worst_miss")
        seen.update(cost_usd=float(impl.get("cost_usd", 0.0)), pr_id=impl.get("pr_id"),
                    candidate_sha=impl.get("candidate_sha"), proposed=bool(impl.get("proposed")))

    def _several(slots: parallel.Slots, ask: Mapping[str, Any], plan: Mapping[str, Any],
                 earlier: list[dict[str, Any]]) -> dict[str, Any]:
        """One step with several proposals at once, judged one at a time (OMNI-353).

        Every proposal is made by a process of its own. They are judged here in
        the order they arrive, so no two gates ever overlap, and the step ends
        at the first that passes: the others stop before their next model call
        and are recorded as not judged, at what they cost. The returned result
        is the one that stands for the step, with every candidate listed.

        An error of the step itself, not of a candidate, leaves here as one
        outcome of its own: it is charged what is still reserved, since what
        the proposals still running spent is unknown, and carries nothing of
        the candidate reported last.
        """
        step_id = episodic.EpisodicEvent.new_cycle_id()
        story_id = str(plan["feature_story_id"])
        seen.update(step_id=step_id, open=slots.reservations())
        proposers: Any = Proposer  # Ray's decorator adds .options()
        workers: dict[int, Any] = {}
        results: list[dict[str, Any]] = []

        def _take(number: int, ref: Any) -> Proposal:
            """The proposal of *number*; one whose process died costs its reservation."""
            try:
                made: Proposal = ray.get(ref)
            except ray.exceptions.RayError as exc:
                made = Proposal(None, slots.proposal_usd, failure="error",
                                reason=episodic.error_reason(exc, "the proposer's process ended"))
            seen.update(slot=number, charged=False,
                        slots=lambda cost: slots.replaced_by(
                            number, cost_usd=cost, proposal_usd=made.cost_usd),
                        cost_usd=made.cost_usd, precharged=0.0,
                        # What a judge that dies is charged: a review may have run.
                        reserved=made.cost_usd + slots.review_usd,
                        pr_id=None, canary_version=None, candidate_sha=made.sha,
                        proposed=made.answered)
            called.update(model=made.model, usage=made.usage, gauntlet_seed=None,
                          worst_miss=None)
            return made

        def _keep(result: dict[str, Any]) -> None:
            results.append(result)
            print(f"[sis] candidate {seen['slot']} of {slots.width}: {cycle_summary(result)}",
                  flush=True)

        try:
            print(f"[sis] step {step_id}: {slots.width} proposals at once, at most "
                  f"${slots.proposal_usd:.2f} each", flush=True)
            for n in range(1, slots.width + 1):
                workers[n] = proposers.options(max_concurrency=2).remote()
            pending = {worker.propose.remote(ask, number=n, spend_usd=slots.proposal_usd): n
                       for n, worker in workers.items()}
            if named_spec is not None and named_spec.slo is not None:
                # Its gate measures time, so nothing else may run beside it.
                ray.wait(list(pending), num_returns=len(pending))
            stops: list[str | None] = []   # the limit each cut-off proposal met
            while pending:
                (ref,), _ = ray.wait(list(pending), num_returns=1)
                number = pending.pop(ref)
                made = _take(number, ref)
                if made.failure == "cut_off":
                    stops.append(made.limit)
                try:
                    judging = swe.implement.remote(
                        story_id, contract_name, earlier=earlier, retrain=retrain,
                        proposal=made, rivals=[workers[n] for n in pending.values()])
                    seen["implementing"] = True
                    impl = ray.get(judging)
                    seen["implementing"] = False
                    _implemented(impl)
                    result = _conclude(impl, plan, (
                        parallel.all_cut_off(
                            slots, stops, (made.usage or {}).get("output_limit"))
                        if len(stops) == slots.width else None))
                except Exception as exc:  # noqa: BLE001 - an outcome, as for one candidate
                    result = _failed(exc)
                    seen["implementing"] = False
                result["not_proposed"] = made.candidate is None
                _keep(result)
                spent_out = held["budget"] is not None and held["budget"].exhausted
                if parallel.ends_step(result) or seen.get("unpersisted") or spent_out:
                    break
            for number in pending.values():
                workers[number].stop.remote()
            for ref, number in pending.items():
                made = _take(number, ref)
                trip = _neutral()
                # Being told to stop explains itself; its own failure does not.
                failed = made.failure not in (None, "stopped")
                _keep(_record({"status": episodic.NOT_JUDGED,
                               **(verdict.carried(made.reason, "proposer") if failed else {}),
                               "spec_id": str(plan["spec_id"]), "story_id": story_id,
                               "candidate_sha": made.sha,
                               "breaker_bug_id": _breaker_alarm(trip)}, made.cost_usd))
            # The step is over and settled: only now are the brakes evaluated.
            trip = ray.get(ceo.record_neutral.remote(slots=[parallel.REVIEW, parallel.STEP]))
        except Exception:
            left = math.fsum(seen["open"].values())
            seen.update(slot=None, slots=None, charged=False, implementing=False,
                        cost_usd=left, precharged=0.0, pr_id=None, canary_version=None,
                        candidate_sha=None, proposed=any(r.get("proposed") for r in results))
            called.update(model=None, usage=None, gauntlet_seed=None, worst_miss=None)
            raise
        finally:
            for worker in workers.values():
                ray.kill(worker)
        final = results[parallel.stands_for(results)]
        if (alarm := _breaker_alarm(trip)) is not None:
            final["breaker_bug_id"] = alarm
        if not seen.get("unpersisted") and (unsaved := _persist_brakes()) is not None:
            final["breaker_bug_id"] = _stop_unpersisted(unsaved)
            final["brakes_unpersisted"] = str(unsaved)
        final["proposed"] = any(r.get("proposed") for r in results)
        final["economics"] = ray.get(ceo.economics.remote())
        final["holdout"] = held["budget"].as_dict() if held["budget"] is not None else None
        final["candidates"] = [{"slot": r["slot"], "status": r["status"],
                                "cost_usd": r["cost_usd"]} for r in results]
        return final

    def _conclude(impl: dict[str, Any], plan: Mapping[str, Any],
                  halt: str | None = None) -> dict[str, Any]:
        """Verify what the SWE's step produced, and record how it ended."""
        spec_id, story_id = str(plan["spec_id"]), str(plan["feature_story_id"])
        cost_usd = float(seen["cost_usd"])
        # A "no change" outcome — the candidate is identical to the current baseline
        # — is not a failure: the loop correctly found nothing to improve. Record
        # the spend, but don't file a bug or count it against the circuit breaker
        # (three "nothing to do" cycles must not page a human). See KNOWN_ISSUES M3.
        # An inconclusive benchmark (OMNI-41) is benign the same way: the gate could
        # not tell the candidate from the margin, which says nothing against the
        # candidate. It keeps its own status so the log never calls it "no change".
        # So is a new feature that finds no further gain (OMNI-138): the target has
        # converged. loop.serve stops after loop.converged_after of these in a row.
        neutral_status = neutral_cycle_status(impl)
        if neutral_status:
            trip = _neutral()
            breaker_bug_id = _breaker_alarm(trip)
            return _record({"status": neutral_status, "reason": impl["reason"],
                            verdict.KEY: impl.get(verdict.KEY),
                            "spec_id": spec_id, "story_id": story_id,
                            "candidate_sha": impl.get("candidate_sha"),
                            "baseline_sha": impl.get("baseline_sha"),
                            "resubmitted": impl.get("resubmitted"),
                            "breaker_bug_id": breaker_bug_id,
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        if not impl["passed"]:
            gate, summary = rejection_bug(story_id, verdict.read(impl))
            # The gate is passed so the CEO can weigh a correct-but-over-budget
            # rejection (``slo``, OMNI-24) below a wrong one. A retry cut off
            # too stops the run, with the reason a person needs (OMNI-219).
            trip = _outcome(success=False, gate=gate, halt=halt)
            # Failures become artifacts (ACTORS.md: DevOps files bug/defect Jiras).
            bug_id = _file_bug(summary)
            if gate == "harness":
                # A broken sandbox fails every cycle after this one too, and nothing
                # a proposer does will fix it — worth a person now, not after the
                # breaker has counted three of them (OMNI-62).
                page(ws, store, Severity.WARNING, f"sandbox broken during {story_id}",
                     f"The candidate was not judged: {impl['reason']}\nFiled as {bug_id}.")
            elif gate == "error":
                # The SWE's step raised after its proposal (OMNI-55): not the
                # candidate's doing either, and as likely to repeat.
                page(ws, store, Severity.WARNING, f"cycle error during {story_id}",
                     f"{impl['reason']}\nCost ${cost_usd:.4f}, charged. Filed as {bug_id}."
                     + (f"\nPR {impl['pr_id']} was opened before the error and is left open, "
                        "not verified: review or close it." if impl.get("pr_id") else ""))
            breaker_bug_id = _breaker_alarm(trip)
            return _record({"status": "error" if gate == "error" else "rolled_back",
                            "reason": impl["reason"], verdict.KEY: impl.get(verdict.KEY),
                            "spec_id": spec_id, "story_id": story_id,
                            # Set when the error came after the PR opened (OMNI-390).
                            "pr_id": impl.get("pr_id"),
                            "candidate_sha": impl.get("candidate_sha"),
                            "baseline_sha": impl.get("baseline_sha"),
                            "resubmitted": impl.get("resubmitted"),
                            "bug_id": bug_id, "breaker_bug_id": breaker_bug_id,
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        # Passed on a staged sensor column (OMNI-367): accepted by the gauntlet and
        # held. No branch and no PR, so nothing for a review, QA or a canary yet.
        if impl.get("staged_pass"):
            trip = _outcome(success=True)
            return _record({"status": episodic.STAGED_PASS, "spec_id": spec_id,
                            "story_id": story_id, "candidate_sha": impl.get("candidate_sha"),
                            "breaker_bug_id": _breaker_alarm(trip),
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        # A step committed to a feature branch (OMNI-130): accepted by the gauntlet,
        # but no PR until the feature is finished, so nothing for QA or a canary
        # yet. The feature keeps growing on the next cycle.
        if impl.get("feature_step"):
            trip = _outcome(success=True)
            return _record({"status": "feature_step", "spec_id": spec_id, "story_id": story_id,
                            "branch": impl.get("branch"), "step": impl.get("step"),
                            "candidate_sha": impl.get("candidate_sha"),
                            "baseline_latency": impl.get("baseline"),
                            "candidate_latency": impl.get("candidate_latency"),
                            "breaker_bug_id": _breaker_alarm(trip),
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        # 6. Verify (QA + deterministic gauntlet).
        approved, qa_reason, qa_typed = ray.get(
            qa.review.remote(story_id, impl["pr_id"], contract_name,
                             retrain or bool(impl.get("retrain"))))
        qa_verdict = verdict.from_dict(qa_typed)
        # Preserve QA's own gauntlet_seed and worst_miss on QA rejection or
        # inconclusive runs so stochastic/benchmark failures stay reproducible (OMNI-388).
        if not approved and isinstance(qa_typed, Mapping):
            if qa_typed.get("gauntlet_seed") is not None:
                called["gauntlet_seed"] = qa_typed["gauntlet_seed"]
            if "worst_miss" in qa_typed:
                called["worst_miss"] = qa_typed["worst_miss"]

        # QA re-measures, so it can land on a neutral verdict the SWE's run did not
        # (OMNI-41: an inconclusive benchmark). Same fact, same handling — spend
        # recorded, no bug, no breaker increment — or a noisy re-measurement would
        # file a bug against a candidate the SWE's run had just accepted.
        qa_neutral = None if approved or qa_verdict is None else qa_verdict.neutral
        if qa_neutral:
            trip = _neutral()
            breaker_bug_id = _breaker_alarm(trip)
            return _record({"status": qa_neutral, "reason": qa_reason, verdict.KEY: qa_typed,
                            "spec_id": spec_id, "story_id": story_id,
                            "pr_id": impl["pr_id"],
                            "candidate_sha": impl.get("candidate_sha"),
                            "breaker_bug_id": breaker_bug_id,
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        # 7. Canary deploy to the green slot (DevOps). Promotion to live is the
        #    human PR merge — intentionally NOT performed by the agent. On the
        #    legacy backend the offline latency is recorded as-is (the candidate
        #    is not re-run); on the "serve" backend this is a real deployment
        #    judged against live traffic (OMNI-14) and can itself reject a
        #    candidate QA already approved — the failure mode a canary exists to
        #    catch (real concurrency/queueing the offline gauntlet cannot see).
        canary = (ray.get(devops.canary.remote(
                      impl["pr_id"], impl["candidate_latency"], canary_backend))
                  if approved else None)
        if canary is not None and canary.get("canary_passed", True):
            seen["canary_version"] = canary.get("version")  # green is set: retired on an error

        # A live canary whose paired latency interval could not tell (OMNI-50)
        # is neutral, exactly like QA's inconclusive benchmark above: spend
        # recorded, no bug, no breaker increment. DevOps already retired green.
        canary_neutral = canary_neutral_status(canary)
        if canary is not None and canary_neutral:
            trip = _neutral()
            return _record({"status": canary_neutral, "reason": canary.get("reason"),
                            verdict.KEY: canary.get(verdict.KEY),
                            "spec_id": spec_id, "story_id": story_id,
                            "pr_id": impl["pr_id"],
                            "candidate_sha": impl.get("candidate_sha"),
                            "canary": canary,
                            "breaker_bug_id": _breaker_alarm(trip),
                            "economics": ray.get(ceo.economics.remote()),
                            "provenance": ray.get(sm.provenance.remote())}, cost_usd)

        status, success, canary_reason = cycle_outcome(approved, canary)

        # 8. PM acceptance + CEO records the outcome + spend (drives the brakes).
        # A rejection keeps its reason and gate, as at the SWE stage (OMNI-56).
        reason = (canary_reason if status == "canary_rejected"
                  else qa_reason if status == "qa_rejected" else None)
        judged = (verdict.read(canary) if status == "canary_rejected"
                  else qa_verdict if status == "qa_rejected" else None)
        ray.get(pm.accept.remote(spec_id, satisfied=success))
        trip = _outcome(success=success, gate=judged.gate if judged else None)
        if status == "canary_rejected":
            unfiled = canary_bug_summary(canary, story_id, impl["pr_id"])
            bug_id = _file_bug(unfiled) if unfiled else str((canary or {})["bug_id"])
        elif status == "qa_rejected":
            qa_gate, summary = rejection_bug(story_id, qa_verdict, pr_id=impl["pr_id"])
            bug_id = _file_bug(summary)
            if qa_gate == "harness":
                page(ws, store, Severity.WARNING, f"sandbox broken during QA of {story_id}",
                     f"The candidate was not judged: {qa_reason}\nFiled as {bug_id}.")
        else:
            bug_id = None
        breaker_bug_id = _breaker_alarm(trip)

        result = _record({
            "status": status,
            # The episodic row's reject_reason and, from the typed verdict,
            # its reject_gate (OMNI-208).
            "reason": reason,
            verdict.KEY: judged.to_dict() if judged else None,
            "bug_id": bug_id,
            "breaker_bug_id": breaker_bug_id,
            "spec_id": spec_id,
            "epic_id": plan["epic_id"],
            "story_id": story_id,
            "pr_id": impl["pr_id"],
            "candidate_sha": impl.get("candidate_sha"),
            # The reviewed head an 'ai' promotion is pinned to (OMNI-132).
            "review_approved": impl.get("review_approved") is True,
            "proposer_model": impl.get("model"),
            "proposer_models": impl.get("proposer_models"),
            "proposer_model_unknown": impl.get("proposer_model_unknown", False),
            "review_model": impl.get("review_model"),
            "head_sha256": impl.get("head_sha256"),
            "target_path": impl.get("target_path"),
            "baseline_latency": impl["baseline"],
            "candidate_latency": impl["candidate_latency"],
            "canary": canary,
            "economics": ray.get(ceo.economics.remote()),
            "provenance": ray.get(sm.provenance.remote()),
        }, cost_usd)
        # A verified candidate waits for a human, possibly longer than this
        # process lives: remembered so the next start still waits (OMNI-126).
        # After the record, so its failure cannot cost the cycle its row.
        try:
            remember_pending_pr(store, result, repo=durable_vcs())
        except Exception as exc:  # noqa: BLE001
            print(f"[sis] WARNING: pending PR not remembered across a restart: {exc}",
                  file=sys.stderr)
        # With policy.feature_promotion 'ai', the verified PR is merged into
        # develop here and promoted at once (OMNI-132); by default, nothing.
        if (merge := merge_by_agent(handles, store, result)) is not None:
            result["agent_merge"] = merge
        return result

    def _failed(exc: Exception) -> dict[str, Any]:
        """The ``error`` outcome for an exception raised inside the cycle (M16)."""
        reason = episodic.error_reason(exc)
        # The console log is what an operator reads; the traceback goes there.
        traceback.print_exception(exc, file=sys.stderr)
        trip = None
        retired = None
        if seen.get("implementing") and not isinstance(exc, ray.exceptions.RayTaskError):
            # The SWE's process ended during its step (OMNI-157). A raise of
            # its own arrives as a RayTaskError and, by its contract, before
            # any proposal; anything else may have come after one. What it
            # spent is unknown, so it is charged what was reserved for it.
            seen["cost_usd"] = seen["precharged"] + seen["reserved"]
        if not seen["charged"]:
            # Charged and counted first. If the CEO cannot be told, this raises,
            # and the loop stops: it must not run on without its brakes.
            trip = _outcome(success=False, gate="error")
            # Green set by this cycle is not left attached to a failed one (L30).
            if seen.get("canary_version"):
                try:
                    ray.get(devops.retire_canary.remote(
                        seen["canary_version"], seen.get("pr_id")))
                    retired = seen["canary_version"]
                except Exception as retire_exc:  # noqa: BLE001
                    print(f"[sis] WARNING: canary {seen['canary_version']} not retired: "
                          f"{retire_exc}", file=sys.stderr)
        where = f" during {seen['story_id']}" if seen.get("story_id") else ""
        bug_id = _file_bug(f"Cycle error{where}: {reason}")
        page(ws, store, Severity.WARNING, f"cycle error{where}",
             f"{reason}\nCost ${seen['cost_usd']:.4f}"
             f"{', charged' if seen['cost_usd'] else ''}. "
             f"{'Filed as ' + bug_id + '.' if bug_id else 'The bug could not be filed.'}")
        try:
            breaker_bug_id = _breaker_alarm(trip)
        except Exception as alarm_exc:  # noqa: BLE001
            print(f"[sis] WARNING: breaker alarm not raised: {alarm_exc}", file=sys.stderr)
            breaker_bug_id = None
        return _record({"status": "error", **verdict.carried(reason, "error"),
                        "spec_id": seen.get("spec_id"), "story_id": seen.get("story_id"),
                        "pr_id": seen.get("pr_id"),
                        "candidate_sha": seen.get("candidate_sha"),
                        "bug_id": bug_id, "breaker_bug_id": breaker_bug_id,
                        "canary_retired": retired}, seen["cost_usd"])

    base_spent: list[float | None] = [None]

    def _stamp_cycle_spend(result: dict[str, Any]) -> dict[str, Any]:
        """Record only what this cycle cost the cap, excluding pre-reserve sync/settlement."""
        if base_spent[0] is None:
            result.setdefault("cycle_spend_usd", 0.0)
        else:
            state = ray.get(ceo.state_snapshot.remote())
            after = float(state["spent_usd"]) + float(state.get("reserved_usd", 0.0))
            result.setdefault("cycle_spend_usd", max(0.0, after - base_spent[0]))
        return result

    try:
        return _stamp_cycle_spend(_cycle())
    except Exception as exc:  # noqa: BLE001 - an outcome, not a crash (OMNI-55)
        return _stamp_cycle_spend(_failed(exc))
