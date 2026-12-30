"""main.py — bootstrap the actor org and run intake→deploy cycle(s).

Usage:
    poetry run python main.py                    # one cycle, then exit (the demo)
    poetry run python main.py --contract sort    # optimise a different target
    poetry run python main.py --canary serve     # judge the canary against real traffic
    poetry run python main.py --loop             # run as a server until Ctrl-C
    poetry run python main.py --show-config      # effective config + where each value came from

Every key in ``config.yml`` also has a ``--section-name`` flag (see
``sis/config.py``), e.g. ``--sandbox-mode docker`` or ``--brakes-budget-usd 0.05``.

The org cycle exercises the whole hierarchy on a simulated intake: a
non-technical user drops a proposal into Confluence → PM writes a spec →
CTO plans a Jira epic/story → SWE implements a validated change on a feature
branch + PR (reusing the proposer + gauntlet) → QA verifies → DevOps
canary-deploys to the green slot. Promotion to live is the human PR merge,
intentionally left pending.

``--loop`` runs the same cycle continuously via :mod:`sis.loop`, stopping
gracefully on SIGINT/SIGTERM (or after ``SIS_LOOP_MAX_CYCLES`` cycles).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import ray

from sis import config, contract, episodic, gauntlet, loop, memorised, org, run_lock


def contract_banner(contract_name: str | None) -> str:
    """The startup line that names the contract this run will optimise. Pure.

    OMNI-121: the first AWS run optimised the default contract instead of the
    planned `sort`, and nothing on screen said which one was active — it had to
    be read back out of `--show-config`'s `contracts.default None`. A defaulted
    contract says so, and how to choose another, before anything is spent.
    """
    if contract_name:
        return f"[sis] contract: {contract_name}"
    return (f"[sis] contract: {contract.default_contract().name} "
            "(the default — pass --contract <name> to choose another)")


def _proposal(contract_name: str | None) -> tuple[str, str]:
    """The intake page a cycle starts from, named for the target it optimises.

    It used to say "divisor-sum" whatever the contract, so a `sort` run on the
    real tenant filed Confluence and Jira artifacts about the wrong function.
    A feature (Class 2) is built, not sped up (L51, OMNI-148).
    """
    target = contract_name or contract.default_contract().name
    spec = next((c for c in contract.REGISTERED_CONTRACTS if c.name == target), None)
    if isinstance(spec, contract.FeatureContract):
        return (f"Build the {target} feature",
                f"Build the {target} feature from its specification: the public API, "
                "the acceptance tests and the laws its contract names.")
    return (f"Speed up the {target} target",
            f"The {target} target is too slow under load. "
            "Please make it faster without changing results.")


def run_org_cycle(contract_name: str | None = None, canary_backend: str | None = None) -> None:
    handles = org.bootstrap()
    print("[main] org bootstrapped:", ", ".join(handles))

    # The single-run counterpart of loop.serve's hold: a PR the last run left
    # for a human is still pending (OMNI-126). Proposing now would open a
    # second PR with the same change, as testrun #11/#12 did on 2026-09-27.
    running = contract_name or org.running_contract()
    per_contract = bool(config.get("loop.hold_per_contract"))
    if (held := loop.holding_canary(ray.get(handles["SelfModel"].deployments.remote()),
                                    running, per_contract=per_contract)):
        print(f"[main] no cycle started: {held} still awaits a human merge or close. "
              "Merge or close it, then run again.")
        return
    # And whatever the VCS says is open, which this process may never have seen:
    # a rebuilt box forgot testrun #13 and opened #14 beside it (OMNI-136).
    hold, line = org.hold_for_open_prs(handles, episodic.get_episodic_store(), running)
    if line:
        print(line)
    if hold:
        print("[main] no cycle started: merge or close the open PR(s), then run again.")
        return

    title, body = _proposal(contract_name)
    result = org.run_cycle(
        handles,
        proposal_title=title,
        proposal_body=body,
        contract_name=contract_name,
        canary_backend=canary_backend,
    )

    # OMNI-123: the status alone was all the first AWS run printed.
    print("\n" + org.cycle_summary(result))
    # `or {}`, not a .get default: a QA-rejected cycle carries canary=None, and
    # None.get() used to crash main.py right after the cycle had finished.
    if (verdict := (result.get("canary") or {}).get("verdict")):
        print(f"  live canary: {'PASS' if verdict['passed'] else 'FAIL'} — {verdict['reason']}")

    print("\n[main] provenance graph:")
    for event in result.get("provenance", []):
        print(f"  {event['kind']:<8} {event['ref']}")

    print("\n[main] actor registry:")
    for info in ray.get(handles["SelfModel"].registry.remote()):
        print(f"  {info['role']:<9} {info['name']:<10} state={info['state']}"
              f" parent={info['parent']}")
    if result.get("status") == "error":
        # The cycle recorded its own failure (OMNI-55); a single run still
        # ends as the failure it was, as when the exception ended it.
        raise SystemExit(1)


@dataclass(frozen=True)
class Intake:
    """What starts each cycle in --loop mode, and what is told each cycle that ran."""

    trigger: Callable[[], loop.Work | None]
    after_cycle: Callable[[loop.Work, Mapping[str, Any]], None] | None = None


def resolve_loop_contract(contract_name: str | None, trigger: str, *,
                          loop_mode: bool = True) -> str | None:
    """The contract ``--loop`` runs on, resolved before :func:`org.bootstrap` (OMNI-288).

    ``model-error`` watches a forecasting contract: with no contract chosen it
    selects the twin (:func:`error_series.forecast_contract`), and an explicit
    non-forecasting ``--contract`` is refused before any actor starts instead of
    watching the twin while running cycles on the non-forecaster.
    """
    if not loop_mode or trigger != "model-error":
        return contract_name
    from sis import error_series

    available = error_series.forecasters()
    if contract_name is not None and contract_name not in {c.name for c in available}:
        shown = ", ".join(c.name for c in available) or "none declared"
        raise ValueError(
            f"--loop-trigger model-error watches a forecasting contract ({shown}), "
            f"not {contract_name!r}")
    return error_series.forecast_contract(contract_name, available=available).name


def loop_contracts(contract_name: str | None, trigger: str) -> tuple[str, ...]:
    """The contracts of a loop for several modelled actors, or none for one (OMNI-358).

    ``model-error`` with no contract chosen watches every declared actor, each
    by its live contract. A named contract is a run of that one alone.
    """
    if contract_name is not None or trigger != "model-error":
        return ()
    from sis import error_series, modelled_actors

    held = error_series.forecasters()
    live = [c.name for actor in modelled_actors.MODELLED_ACTORS
            if (c := error_series.live_contract(actor, held)) is not None]
    return tuple(live) if len(live) > 1 else ()


def _intake(handles: dict[str, Any], contract_name: str | None) -> Intake:
    """``loop.trigger`` (OMNI-197); the model-error one behind the futility stop (OMNI-231)."""
    settings = config.config()
    if settings.loop.trigger != "model-error":
        title, body = _proposal(contract_name)
        return Intake(loop.repeat(title, body))
    return _watch(handles, contract_name or settings.contracts.default)


def _watch(handles: dict[str, Any], contract_name: str | None, *, several: bool = False
           ) -> Intake:
    """The model-error intake of the forecaster *contract_name*, or of the first actor.

    *several* puts the actor's name on what its trigger read: more than one
    writes to the log.
    """
    from sis import error_series, futility, modelled_actors
    from sis.ports import Severity

    settings = config.config()
    store = episodic.get_episodic_store()
    watched = error_series.forecast_contract(contract_name)
    actor = modelled_actors.of_contract(watched.name)
    budget, floor, window = loop.model_error_rules(settings.model_error, actor)
    title, body = _proposal(watched.name)
    print(f"[main] model-error trigger on {watched.name}: MAE budget {budget.mae_budget:g} "
          f"{actor.unit}, skill floor {floor.skill_floor:+g}, {budget.windows} window(s) of "
          f"{window} week(s) in a row (modelled actor {actor.name})")
    workspace: Any = handles.get("Workspace")

    def merged(path: str) -> str:
        # The deployed twin is on the VCS base, as the "already built" check reads it.
        return str(ray.get(workspace.live_target_source.remote(path)))

    def predictor() -> error_series.Predictor:
        if workspace is None:
            return error_series.live_predictor(watched.name)
        return error_series.live_predictor(watched.name, merged=merged)

    def page(alert_title: str, alert_body: str) -> None:
        org.page(handles["Workspace"], store, Severity.WARNING, alert_title, alert_body)

    class Pager:
        """The futility stop's notifier: the same page, through the Workspace."""

        def notify(self, severity: Severity, title: str, body: str) -> str:
            outcome = org.page(handles["Workspace"], store, severity, title, body)
            return outcome.get("delivered", "")

    brakes = settings.brakes
    rule = futility.Rule(retrains=int(brakes.futility_retrains),
                         min_improvement=float(brakes.futility_min_improvement))
    brake = loop.RetrainBrake(futility.Guard(store, Pager(), rule), watched.name,
                              loop.futility_basis(watched), target=actor.target,
                              version=lambda: predictor().version, title=title, body=body)
    print(f"[main] futility stop: {rule.retrains} retrain(s) in a row that cut the error by "
          f"less than {rule.min_improvement:.0%} stop retraining {watched.name}")
    retrain = loop.model_error_trigger(
        loop.scored_steps(store, predictor), budget=budget, floor=floor,
        window_weeks=window, title=title, body=body, page=page,
        may_start=brake.may_start, acted=brake.acted(), resume=brake.resume,
        report=lambda line: print(f"[{actor.name}] {line}" if several else line, flush=True))
    if (line := org.sibling_column(watched)) is not None:
        print(f"[main] {line}", flush=True)
    return Intake(loop.sensor_trigger(
        retrain, lambda done: org.sensor_turn(handles, store, watched, done),
        title=title, body=body), brake.started)


def _run_actors(contracts: tuple[str, ...], canary_backend: str | None) -> None:
    """One loop for several modelled actors, under the one spend cap (OMNI-358)."""
    from sis import modelled_actors

    handles = org.bootstrap(contracts=contracts)
    print(f"[main] server loop starting for {len(contracts)} modelled actors: "
          f"{', '.join(contracts)} (Ctrl-C to stop gracefully)")
    pacing = config.config().loop
    actors = []
    for name in contracts:
        intake = _watch(handles, name, several=True)
        actors.append(loop.ActorIntake(name, intake.trigger, intake.after_cycle,
                                       modelled_actors.of_contract(name).share))
    loop.serve(handles, actors=actors, interval_s=pacing.interval_seconds,
               max_cycles=pacing.max_cycles, canary_backend=canary_backend)


def run_server_loop(
    canary_backend: str | None = None, contract_name: str | None = None
) -> None:
    if several := loop_contracts(contract_name, config.config().loop.trigger):
        return _run_actors(several, canary_backend)
    contract_name = resolve_loop_contract(
        contract_name, config.config().loop.trigger, loop_mode=True)
    if contract_name and config.config().contracts.default != contract_name:
        config.apply_cli_overrides({"contracts.default": contract_name})
    handles = org.bootstrap()
    print("[main] server loop starting (Ctrl-C to stop gracefully)")
    pacing = config.config().loop
    # repeat() never runs dry, so loop.max_cycles is a clean bound and an
    # unbounded run keeps improving until Ctrl-C (rather than idling after one).
    # The contract itself reaches every cycle through contracts.default, which
    # --contract (or resolve_loop_contract) set before bootstrap (OMNI-288).
    # loop.serve prints each cycle's outcome and why it stopped (OMNI-123).
    intake = _intake(handles, contract_name)
    loop.serve(
        handles,
        intake.trigger,
        after_cycle=intake.after_cycle,
        interval_s=pacing.interval_seconds,
        max_cycles=pacing.max_cycles,
        canary_backend=canary_backend,
        contract_name=contract_name,
    )


# main.py's own flags; every other one is a config key's (sis.config.parse_cli).
MODE_FLAGS = ("--loop", "--show-config")


def main() -> None:
    import sys

    # Every config key has a --section-name flag; `--contract` and `--canary`
    # are the two older spellings. Applied BEFORE bootstrap() on purpose: the
    # role actors are separate OS processes that snapshot the environment when
    # they are created, so an override installed after bootstrap would configure
    # this process and silently leave the actors on the old value.
    # Anything else is refused by name: a mistyped flag used to be skipped (OMNI-271).
    overrides = config.parse_cli(sys.argv[1:], own=MODE_FLAGS)
    config.apply_cli_overrides(overrides)

    if "--show-config" in sys.argv:
        for item in config.effective():
            print(f"{item.key.path:<38} {str(item.value):<24} "
                  f"[{item.key.tier.value}, from {item.source.value}]")
        return

    # Still passed down as explicit arguments rather than re-read inside the
    # actors: a per-cycle choice belongs to the cycle, not to a file or an
    # environment that outlives it.
    settings = config.config()
    loop_mode = "--loop" in sys.argv
    several = (loop_contracts(settings.contracts.default, settings.loop.trigger)
               if loop_mode else ())
    try:
        contract_name = None if several else resolve_loop_contract(
            settings.contracts.default, settings.loop.trigger, loop_mode=loop_mode)
    except ValueError as exc:
        print(f"[sis] refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    if loop_mode and contract_name and settings.contracts.default != contract_name:
        config.apply_cli_overrides({"contracts.default": contract_name})
    canary_backend = settings.canary.backend

    # Before bootstrap, not at the first cycle: `--loop` may idle for a long
    # time before a breach starts one, and a refusal belongs at startup (OMNI-49).
    gauntlet.ensure_canary_allows_proposer(canary_backend)
    # Likewise a contract the model may not be judged on (OMNI-226).
    for name in several or (contract_name or settings.contracts.default,):
        judged = next((c for c in contract.REGISTERED_CONTRACTS if c.name == name), None)
        if (why := memorised.refusal(judged, memorised.configured_rule())) is not None:
            print(f"[sis] refused: {why}", file=sys.stderr)
            raise SystemExit(2)
    print("\n".join(contract_banner(name) for name in several or (contract_name,)),
          file=sys.stderr)

    # One loop per box (OMNI-151, M28), before any cluster, actor or spend: two
    # would each enforce the spend cap alone. Held until this function returns.
    try:
        lock = run_lock.acquire()
    except run_lock.AlreadyRunning as exc:
        print(f"[sis] {exc}", file=sys.stderr)
        raise SystemExit(3) from None

    if loop_mode:
        run_server_loop(canary_backend, contract_name)
    else:
        run_org_cycle(contract_name, canary_backend)
    lock.close()


if __name__ == "__main__":
    main()
