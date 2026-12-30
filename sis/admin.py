"""sis.admin — an operator's hands on the running CEO (OMNI-61).

    python -m sis.admin status
    python -m sis.admin pause         --reason "looking into a spend spike"
    python -m sis.admin resume        --reason "spike explained: one retried call"
    python -m sis.admin reset-breaker --reason "state file repaired; spend checked"
    python -m sis.admin holdout       # each contract's holdout budget; no loop needed
    python -m sis.admin futility      # where each contract's retrain stop stands (OMNI-228)
    python -m sis.admin actors        # each modelled actor's spend, verdicts, judgements
    python -m sis.admin rollback --contract ca_price_wholesale --reason "worse on live weeks"
    python -m sis.admin reset-futility --contract ca_price_wholesale --reason "new input added"

Before this, ``CEO.reset_breaker()`` had no caller outside the tests (KNOWN_ISSUES
L23): clearing a tripped breaker meant editing state by hand or restarting —
and a restart was exactly the path on which corrupt state used to read as
"nothing spent". Each action here needs a written reason, like a ``strict_``
edit in the operator console, and lands in the same audit log
(``runtime/operator_audit.jsonl``): who paused the loop, or reset a safety trip,
and why, is the question that log exists to answer.

With no loop running (OMNI-248), ``pause``, ``resume`` and ``reset-breaker``
change the saved CEO state instead, the same way the CEO would, under the run
lock so a loop cannot start halfway through. ``status`` reads it. A loop that
is running but cannot be reached is refused, never edited around.

Human-only **by convention, not by construction**. Anything that can reach the
named CEO actor can call the same methods — which is why candidate code is kept
off the cluster (OMNI-48/49) rather than this module being treated as a
security boundary.

What each action means is decided by :func:`plan`, which is pure; everything
else here is the I/O around it.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sis import brakes
from sis.operator import (
    MIN_JUSTIFICATION_CHARS,
    OPERATOR_AUDIT_JSONL,
    AuditEntry,
    append_audit,
    local_operator,
)

if TYPE_CHECKING:
    from sis.episodic import EpisodicEvent, EpisodicStore
    from sis.holdout import Budget

ACTIONS = ("status", "pause", "resume", "reset-breaker", "holdout", "futility",
           "actors", "reset-futility", "rollback")


@dataclass(frozen=True)
class Plan:
    """What an action will do: the CEO method to call (None for none), or why not."""

    method: str | None
    message: str
    refused: bool = False


def plan(action: str, snapshot: Mapping[str, Any], reason: str) -> Plan:
    """Decide what *action* does to a CEO in state *snapshot*. Pure.

    Every state-changing action needs a reason of at least
    :data:`sis.operator.MIN_JUSTIFICATION_CHARS` — the same bar a ``strict_``
    config edit clears, for the same reason: it is the part of the audit entry
    that answers "why". An action that would change nothing says so and calls
    nothing, so the log records decisions, not no-ops.
    """
    if action not in ACTIONS:
        return Plan(None, f"unknown action {action!r}; one of {', '.join(ACTIONS)}",
                    refused=True)
    if action == "status":
        return Plan(None, describe(snapshot))
    if action in ("holdout", "futility"):
        return Plan(None, f"{action} is read from the episodic records; it changes "
                          "nothing in the CEO")
    if len(reason.strip()) < MIN_JUSTIFICATION_CHARS:
        return Plan(None, f"{action} needs --reason of at least {MIN_JUSTIFICATION_CHARS} "
                          "characters: it is what the audit log will say about why",
                    refused=True)
    if action == "reset-futility":
        return Plan(None, "reset-futility writes the episodic records (reset_futility); "
                          "it changes nothing in the CEO")
    if action == "rollback":
        return Plan(None, "rollback opens a PR (request_rollback); "
                          "it changes nothing in the CEO")
    paused = snapshot.get("paused")
    if action == "pause":
        verb = "re-paused" if paused else "paused"
        return Plan("pause", f"{verb}: new cycles are refused until `sis.admin resume` "
                             "(breaker, spend and failure streak are untouched)")
    if action == "resume":
        if not paused:
            return Plan(None, "not paused; nothing to resume")
        note = " The breaker is still open." if snapshot.get("tripped") else ""
        return Plan("resume", f"resumed: new cycles may start.{note}")
    # reset-breaker
    if not snapshot.get("tripped"):
        return Plan(None, "the breaker is not open; nothing to reset")
    message = ("breaker reset: the failure streak is cleared; spend is not "
               "(a spend-cap trip re-trips until the budget is raised)")
    if str(snapshot.get("trip_reason") or "").startswith("brake state unreadable"):
        message += (". The CEO booted from unreadable state, so spend restarts from what "
                    "it has counted since — and the store still refuses to overwrite the "
                    "unreadable file: repair it or move it aside, or nothing is persisted.")
    return Plan("reset_breaker", message)


def offline_state(method: str, snapshot: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """The saved CEO state after *method*, when no CEO is running. Pure (OMNI-248).

    The same change as ``CEO.pause``, ``CEO.resume`` and ``CEO.reset_breaker``
    make to a live CEO, version included, so the next CEO restores exactly what
    a live reset would have left. Spend is never touched, as there.
    """
    after = dict(snapshot)
    if method == "pause":
        after["paused"] = reason
    elif method == "resume":
        after["paused"] = None
    elif method == "reset_breaker":
        after.update(tripped=False, trip_reason=None, consecutive_failures=0.0)
    else:
        raise ValueError(f"no offline form of {method!r}")
    version = after.get("version")
    if type(version) is int:
        after["version"] = version + 1
    return after


def describe(snapshot: Mapping[str, Any]) -> str:
    """One human-readable status line for a CEO snapshot. Pure."""
    breaker = (f"OPEN ({snapshot.get('trip_reason') or 'reason not recorded'})"
               if snapshot.get("tripped") else "closed")
    paused = snapshot.get("paused")
    return (f"breaker {breaker}; {'paused (' + str(paused) + ')' if paused else 'running'}; "
            f"spent ${float(snapshot.get('spent_usd', 0.0)):.4f}; "
            f"failure streak {float(snapshot.get('consecutive_failures', 0.0)):g}; "
            f"accepted {int(snapshot.get('accepted', 0))}")


def holdout_lines() -> list[str]:
    """Where each registered contract's holdout budget stands (OMNI-207).

    Read from the episodic records (this box's and the earlier runs' fetched
    into ``runtime/history``), so no running loop is needed. Read-only:
    raising a budget is a human's edit of the contract or of
    ``brakes.holdout_budget``, never an action here.
    """
    from sis import episodic, holdout

    events = holdout.recorded_events(episodic.get_episodic_store())
    return [b.describe() + (" (SPENT: no cycle on it runs)" if b.exhausted else "")
            for b in _holdout_budgets(events)] or [
                "no registered contract has held-out backtests"]


def _holdout_budgets(events: list[EpisodicEvent]) -> list[Budget]:
    """The holdout budget of each registered contract that has held-out backtests."""
    from sis import config, holdout
    from sis.contract import REGISTERED_CONTRACTS

    default = int(config.get("brakes.holdout_budget"))
    held = []
    for spec in REGISTERED_CONTRACTS:
        repeats = holdout.counts_repeats(
            spec.holdout_count_repeats, bool(config.get("brakes.holdout_count_repeats")))
        b = holdout.budget(spec.name, spec.backtests, spec.holdout_budget, default, events,
                           count_repeats=repeats)
        if b is not None:
            held.append(b)
    return held


def actor_lines() -> list[str]:
    """What the episodic log holds for each modelled actor (OMNI-358). Read-only."""
    from sis import actor_log, episodic, holdout, modelled_actors

    events = holdout.recorded_events(episodic.get_episodic_store())
    used = {b.contract: b.used for b in _holdout_budgets(events)}
    return [a.describe() for a in actor_log.accounts(
        events, modelled_actors.MODELLED_ACTORS, used)]


def saved_deployment_lines(store: EpisodicStore) -> list[str]:
    """One line per modelled actor from the remembered PRs, when no loop runs (OMNI-357)."""
    from sis import org
    from sis.self_model import deployment_lines

    # What is live is a running loop's knowledge; a waiting PR is remembered.
    return deployment_lines({
        str(r.get("contract") or ""): {"pending_pr": r["pr_id"],
                                       "slots": {"green": r.get("version")}}
        for r in org.remembered_prs(store)})


def live_deployment_lines(namespace: str) -> list[str]:
    """One line per modelled actor from the running SelfModel (OMNI-357). Never raises."""
    import ray

    from sis.self_model import SELF_MODEL_NAME, deployment_lines

    try:
        model: Any = ray.get_actor(SELF_MODEL_NAME, namespace=namespace)
        return deployment_lines(ray.get(model.deployments.remote()))
    except Exception as exc:  # noqa: BLE001 - the brakes' status above still stands
        return [f"deployments not read ({type(exc).__name__})"]


def futility_lines() -> list[str]:
    """Where each registered contract's futility stop stands (OMNI-228). Read-only."""
    from sis import episodic, futility, holdout
    from sis.contract import REGISTERED_CONTRACTS

    events = holdout.recorded_events(episodic.get_episodic_store())
    return [futility.status(events, spec.name) for spec in REGISTERED_CONTRACTS]


def reset_futility(contract: str, reason: str) -> tuple[int, str]:
    """Record a human's reset of *contract*'s futility stop, and audit it (OMNI-228).

    Written to the episodic records, where the trigger reads it, so no
    running loop is needed. Refused without a contract or a written reason.
    """
    from sis import episodic, futility, holdout
    from sis.contract import REGISTERED_CONTRACTS

    names = {spec.name for spec in REGISTERED_CONTRACTS}
    if contract not in names:
        return 1, (f"reset-futility needs --contract, one of {', '.join(sorted(names))}; "
                   f"got {contract!r}")
    if len(reason.strip()) < MIN_JUSTIFICATION_CHARS:
        return 1, (f"reset-futility needs --reason of at least {MIN_JUSTIFICATION_CHARS} "
                   "characters: it is what the audit log will say about why")
    store = episodic.get_episodic_store()
    before = futility.status(holdout.recorded_events(store), contract)
    futility.reset(store, contract, reason)
    after = futility.status(holdout.recorded_events(store), contract)
    append_audit([AuditEntry(
        at=datetime.datetime.now(datetime.UTC).isoformat(),
        path=f"futility.reset.{contract}", tier="admin",
        before={"status": before}, after={"status": after},
        justification=reason, note="sis.admin", operator=local_operator(),
    )], OPERATOR_AUDIT_JSONL)
    return 0, f"futility reset for {contract}: its retrains count from zero. {after}"


def request_rollback(contract: str, reason: str) -> tuple[int, str]:
    """Open the PR that puts *contract*'s previous merged version back (OMNI-359).

    No running loop is needed: a loop anywhere finds the PR in version
    control. Refused without a contract, a written reason, or a repository.
    """
    from sis import episodic, org, rollback
    from sis.adapters import InMemoryTelemetry
    from sis.adapters_real import GitHubVersionControl
    from sis.contract import REGISTERED_CONTRACTS
    from sis.settings import cached_settings, version_control_base

    known = {spec.name: spec for spec in REGISTERED_CONTRACTS}
    if contract not in known:
        return 1, (f"rollback needs --contract, one of {', '.join(sorted(known))}; "
                   f"got {contract!r}")
    if len(reason.strip()) < MIN_JUSTIFICATION_CHARS:
        return 1, (f"rollback needs --reason of at least {MIN_JUSTIFICATION_CHARS} "
                   "characters: the PR and the log will say it is why")
    repo = org.durable_vcs()
    settings = cached_settings()
    if repo is None or settings.github is None:
        return 1, ("rollback needs the real GitHub adapter (SIS_ADAPTERS=real and a token): "
                   "an in-memory PR would end with this command")
    operator = local_operator()
    try:
        pr, asked = org.request_rollback(
            GitHubVersionControl(settings.github, InMemoryTelemetry()),
            episodic.get_episodic_store(), known[contract], operator=operator, reason=reason,
            base=version_control_base(settings), repo=repo)
    except rollback.Refused as exc:
        return 1, f"{contract} is not rolled back: {exc}"
    append_audit([AuditEntry(
        at=datetime.datetime.now(datetime.UTC).isoformat(),
        path=f"rollback.{contract}", tier="admin",
        before={"version": asked.taken_back}, after={"version": asked.restored, "pr": pr.id},
        justification=reason, note="sis.admin", operator=operator,
    )], OPERATOR_AUDIT_JSONL)
    return 0, (f"PR {pr.id} on {repo} puts {contract} back from {asked.taken_back} to "
               f"{asked.restored}. Nothing changes until a human merges it; closing it "
               "leaves everything as it is.")


def _audit(action: str, before: Mapping[str, Any], after: Mapping[str, Any],
           reason: str, note: str = "sis.admin") -> None:
    append_audit([AuditEntry(
        at=datetime.datetime.now(datetime.UTC).isoformat(),
        path=f"ceo.{action}", tier="admin",
        before=dict(before), after=dict(after),
        justification=reason, note=note, operator=local_operator(),
    )], OPERATOR_AUDIT_JSONL)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sis.admin", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--reason", default="", help="why — recorded in the audit log")
    parser.add_argument("--contract", default="",
                        help="the contract that reset-futility or rollback is for")
    args = parser.parse_args(argv)
    if args.action == "holdout":
        print("\n".join(holdout_lines()))
        return 0
    if args.action == "futility":
        print("\n".join(futility_lines()))
        return 0
    if args.action == "actors":
        print("\n".join(actor_lines()))
        return 0
    if args.action == "reset-futility":
        code, message = reset_futility(args.contract, args.reason)
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if args.action == "rollback":
        code, message = request_rollback(args.contract, args.reason)
        print(message, file=sys.stderr if code else sys.stdout)
        return code

    import ray

    from sis import episodic
    from sis.org import CEO_NAME, NAMESPACE

    try:
        ray.init(address="auto", namespace=NAMESPACE, logging_level=logging.ERROR,
                 ignore_reinit_error=True)
        # Any, like every role handle in sis.org: Ray's stubs type actor
        # methods too loosely to be worth fighting here.
        ceo: Any = ray.get_actor(CEO_NAME, namespace=NAMESPACE)
    except (ConnectionError, ValueError, RuntimeError) as exc:
        # RuntimeError: what Ray raises when no cluster is there to reach.
        return _offline(args.action, args.reason, unreachable=str(exc))

    if hasattr(ceo, "sync_from_disk"):
        with contextlib.suppress(Exception):
            disk_ceo = episodic.get_episodic_store().load_state("ceo")
            if disk_ceo is not None:
                ray.get(ceo.sync_from_disk.remote(disk_ceo))
    before: dict[str, Any] = ray.get(ceo.state_snapshot.remote())
    decided = plan(args.action, before, args.reason)
    if decided.method is None:
        print(decided.message, file=sys.stderr if decided.refused else sys.stdout)
        if args.action == "status":
            print("\n".join(live_deployment_lines(NAMESPACE) + holdout_lines()))
        return 1 if decided.refused else 0

    if decided.method == "pause":
        ray.get(ceo.pause.remote(args.reason))
    else:
        ray.get(getattr(ceo, decided.method).remote())
    after: dict[str, Any] = ray.get(ceo.state_snapshot.remote())
    _audit(args.action, before, after, args.reason)
    print(decided.message)
    print(describe(after))

    # Persisted now, not at the next cycle: a paused loop runs no cycles, and a
    # pause that a restart forgot would be no pause at all.
    try:
        saved = episodic.get_episodic_store().save_state("ceo", after)
    except Exception as exc:  # noqa: BLE001 - live state is changed; say what is not
        print(f"WARNING: the running CEO is updated, but its state was not persisted "
              f"({exc}); a restart before the next cycle would not see this change.",
              file=sys.stderr)
    else:
        if not saved:
            # The loop saved a later version first (OMNI-158, H13). The CEO
            # numbers its changes in order, so that version includes this one.
            print("A later state of the CEO was already saved, and it includes this change.")
    return 0


def _offline(action: str, reason: str, *, unreachable: str) -> int:
    """Act on the saved CEO state: no loop runs on this box (OMNI-248)."""
    from sis import episodic, run_lock

    try:
        lock = run_lock.acquire()
    except run_lock.AlreadyRunning as exc:
        print(f"no running CEO to talk to ({unreachable}), but {exc} Its state is "
              "not changed behind its back: reach its cluster, or stop it first.",
              file=sys.stderr)
        return 2
    with lock:
        store = episodic.get_episodic_store()
        try:
            before = store.load_state("ceo")
        except episodic.StateUnreadable as exc:
            print(f"no loop is running, and the saved CEO state is unreadable ({exc}). "
                  "Repair it or move it aside; a new loop then starts a fresh lineage.",
                  file=sys.stderr)
            return 2
        if before is None:
            print("no loop is running and no CEO state is saved; nothing to change.",
                  file=sys.stderr if action != "status" else sys.stdout)
            return 0 if action == "status" else 1
        # As the next CEO will see it (OMNI-301): a cycle that never reported
        # is spend and a failure, so status shows it and a reset is not undone.
        saved, before = before, brakes.settle_saved(before, brakes.ceo_config_from_env())
        if before != saved and saved.get("reserved_usd"):
            print(f"a cycle never reported on its ${float(saved['reserved_usd']):.4f} "
                  "reservation: counted as spent and as a failure, as the next loop would.")
        decided = plan(action, before, reason)
        if decided.method is None:
            print(f"no loop is running; saved state: {describe(before)}")
            print(decided.message, file=sys.stderr if decided.refused else sys.stdout)
            if action == "status":
                print("\n".join(saved_deployment_lines(store) + holdout_lines()))
            return 1 if decided.refused else 0
        after = offline_state(decided.method, before, reason)
        if not store.save_state("ceo", after):
            print("the saved CEO state changed while this ran; run the command again.",
                  file=sys.stderr)
            return 1
        _audit(action, saved, after, reason, note="sis.admin (offline: saved state)")
    print(f"no loop is running; changed its saved state. {decided.message}")
    print(describe(after))
    return 0


if __name__ == "__main__":
    sys.exit(main())
