"""sis.self_model — the SelfModel / Registry digital twin.

A named, detached Ray actor that keeps a live, queryable model of the
system itself and its substrate — the *first piece of the world the server
models*. It tracks:

- the actor registry (role, state, parent/child, restarts),
- deployment state (blue/green slots, the live version),
- the contract registry (what "correct" and "better" mean, per target),
- the provenance graph (spec → epic/story → branch/PR → deploy → outcome),
- the runtime substrate (Ray cluster resources, platform).

It is load-bearing for error collection, blue/green handling, reasoning
about the org chart, and supervision/placement.
"""

from __future__ import annotations

import datetime
import platform
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import ray

from sis import modelled_actors
from sis.contract import Contract

SELF_MODEL_NAME = "SelfModel"


@dataclass
class ActorInfo:
    name: str
    role: str
    parent: str | None = None
    state: str = "starting"
    restarts: int = 0


@dataclass
class ProvenanceEvent:
    timestamp: str
    kind: str  # spec | epic | story | branch | pr | canary | outcome
    ref: str
    detail: dict[str, Any] = field(default_factory=dict)


# The slot of a PR whose contract cannot be told. It holds every contract.
UNKNOWN_CONTRACT = ""


@dataclass
class DeploySlot:
    """What is deployed for one contract: blue, green, and the PR green waits on."""

    blue: str | None = None
    green: str | None = None
    live_version: str | None = None
    # The PR whose merge would release the current canary. Tracked here
    # rather than parsed back out of the green version string: the version
    # is f"{branch}@{pr_id}" and a branch name may itself contain "@", so
    # recovering the id by splitting is guesswork. The merge watcher needs
    # an exact id, and the SelfModel already knows what is deployed.
    pending_pr: str | None = None

    @property
    def held(self) -> bool:
        return self.green is not None or self.pending_pr is not None


@ray.remote
class SelfModel:
    """Live model of the running system and its substrate."""

    def __init__(self) -> None:
        self._registry: dict[str, ActorInfo] = {}
        self._provenance: list[ProvenanceEvent] = []
        # contract name → its slot, the one held longest first among those held
        # (OMNI-357). UNKNOWN_CONTRACT keys what no contract could be told for.
        self._deploys: dict[str, DeploySlot] = {}
        self._last_live = UNKNOWN_CONTRACT  # the contract promoted last
        # Slots of the develop platform (OMNI-133), which serves one contract.
        self._platform_slots: dict[str, str | None] = {}
        self._contracts: dict[str, Contract] = {}  # target_path → contract
        self._pr_contracts: dict[str, str] = {}  # pr_id → contract name
        # The feature each contract is building (OMNI-130): its branch, the
        # steps committed so far, and what each attempt taught. In memory; a
        # restart rebuilds it from the branch's commits (OMNI-135).
        self._features: dict[str, dict[str, Any]] = {}
        # The plan (spec page, epic, stories) each contract's next step works
        # under, kept until its feature's PR opens: one story per feature, not
        # per cycle (OMNI-135).
        self._plans: dict[str, dict[str, Any]] = {}
        # Feature branches given up because their review never approved them
        # (OMNI-131). No PR was opened from them, so without this the next
        # plan would resume one (OMNI-135) and review it all over again.
        self._given_up: set[str] = set()

    # --- actor registry ---
    def register(self, name: str, role: str, parent: str | None = None) -> None:
        self._registry[name] = ActorInfo(name=name, role=role, parent=parent, state="alive")

    def set_state(self, name: str, state: str) -> None:
        if name in self._registry:
            self._registry[name].state = state

    def note_restart(self, name: str) -> None:
        if name in self._registry:
            self._registry[name].restarts += 1

    def registry(self) -> list[dict[str, Any]]:
        return [asdict(info) for info in self._registry.values()]

    # --- deployment state ---
    # One slot per contract (OMNI-357): each write names the contract it is
    # about and touches no other's. Without one it is the unknown contract's.
    def slot_of(self, pr_id: str | None, version: str | None = None) -> str:
        """The contract whose slot *pr_id* is in; *version* finds it when no PR is named.

        The slot that waits on the PR, else the contract recorded for it, else
        :data:`UNKNOWN_CONTRACT`. By version: the green that is it, else the
        only one there is.
        """
        if pr_id is not None:
            waiting = (k for k, d in self._deploys.items() if d.pending_pr == pr_id)
            return next(waiting, self._pr_contracts.get(pr_id, UNKNOWN_CONTRACT))
        held = [k for k, d in self._deploys.items() if d.held]
        exact = [k for k in held if self._deploys[k].green == version]
        return exact[0] if exact else held[0] if len(held) == 1 else UNKNOWN_CONTRACT

    def _deploy(self, contract: str) -> DeploySlot:
        return self._deploys.setdefault(contract, DeploySlot())

    def _hold(self, contract: str, green: str | None, pending_pr: str | None) -> None:
        slot = self._deploy(contract)
        if not slot.held:  # newly held: last in line, so the oldest hold stays first
            self._deploys[contract] = self._deploys.pop(contract)
        slot.green, slot.pending_pr = green, pending_pr

    def set_slot(self, slot: str, version: str | None,
                 contract: str = UNKNOWN_CONTRACT) -> None:
        if slot == "green":
            self._hold(contract, version, self._deploy(contract).pending_pr)
        elif slot == "blue":
            self._deploy(contract).blue = version
        else:
            self._platform_slots[slot] = version

    def set_live_version(self, version: str, contract: str = UNKNOWN_CONTRACT) -> None:
        slot = self._deploy(contract)
        slot.live_version = slot.blue = version
        self._last_live = contract

    def set_pending_pr(self, pr_id: str | None, contract: str = UNKNOWN_CONTRACT) -> None:
        """Record (or clear) the PR whose merge would release *contract*'s canary."""
        self._hold(contract, self._deploy(contract).green, pr_id)

    def feature(self, contract_name: str) -> dict[str, Any] | None:
        return self._features.get(contract_name)

    def set_feature(self, contract_name: str, feature: dict[str, Any] | None) -> None:
        if feature is None:
            self._features.pop(contract_name, None)
        else:
            self._features[contract_name] = feature

    def give_up_branch(self, branch: str) -> None:
        self._given_up.add(branch)

    def given_up_branches(self) -> list[str]:
        return sorted(self._given_up)

    def plan(self, contract_name: str) -> dict[str, Any] | None:
        return self._plans.get(contract_name)

    def set_plan(self, contract_name: str, plan: dict[str, Any] | None) -> None:
        if plan is None:
            self._plans.pop(contract_name, None)
        else:
            self._plans[contract_name] = plan

    def deployment(self, contract: str | None = None) -> dict[str, Any]:
        """What is deployed for *contract*.

        None is the engine as a whole, in the same shape: the canary held
        longest and what was promoted last. With one contract that is its slot.
        """
        if contract is None:
            held = next((d for d in self._deploys.values() if d.held), DeploySlot())
            live = self._deploys.get(self._last_live, DeploySlot())
        else:
            held = live = self._deploys.get(contract, DeploySlot())
        # The pending PR's contract, so a run of another contract is not held
        # by it on a surviving detached cluster (OMNI-282).
        pending_contract = self._pr_contracts.get(held.pending_pr) if held.pending_pr else None
        platform_slots = self._platform_slots if contract is None else {}
        return {"slots": {"blue": live.blue, "green": held.green, **platform_slots},
                "live_version": live.live_version,
                "pending_pr": held.pending_pr, "pending_contract": pending_contract}

    def deployments(self) -> dict[str, dict[str, Any]]:
        """:meth:`deployment` of each contract that has one, the longest held first."""
        return {name: self.deployment(name) for name in self._deploys}

    # --- contract registry ---
    # The SelfModel already knows what is deployed where; knowing what each
    # target is *judged by* belongs with it rather than in an env var, and it is
    # the same lookup the canary needs to fetch a PR's contract later
    # (docs/SERVE_CANARY.md step 10).
    def register_contract(self, contract: Contract) -> None:
        self._contracts[contract.target_path] = contract

    def contract_for(self, target_path: str) -> Contract | None:
        """The contract governing *target_path*, or None if it has none."""
        return self._contracts.get(target_path)

    def contract_by_name(self, name: str) -> Contract | None:
        """The contract called *name*, or None. How a cycle selects which
        target to optimise (``SIS_CONTRACT``) when there is more than one."""
        return next((c for c in self._contracts.values() if c.name == name), None)

    def contracts(self) -> list[Contract]:
        return list(self._contracts.values())

    def set_pr_contract(self, pr_id: str, contract_name: str) -> None:
        """Remember which contract a PR's candidate was implemented against.

        The engine is multi-target (``sum_of_divisors``, ``sort``, ...), so by
        the time a canary needs the contract — its oracle, entry point, margin,
        route — the PR id is all it has to go on. Set once by ``SWE.implement()``
        right after it resolves the contract and opens the PR; read by
        ``DevOps.canary()``. Adapter-agnostic: this lives here rather than on
        the ``PullRequest`` dataclass or a VCS-specific field, so it works
        identically for every ``VersionControl`` adapter without teaching the
        real GitHub adapter to round-trip custom metadata through a PR.
        """
        self._pr_contracts[pr_id] = contract_name

    def contract_for_pr(self, pr_id: str) -> Contract | None:
        """The contract governing *pr_id*'s candidate, or None if unknown."""
        name = self._pr_contracts.get(pr_id)
        return self.contract_by_name(name) if name else None

    # --- provenance graph ---
    def record(self, kind: str, ref: str, **detail: Any) -> None:
        self._provenance.append(
            ProvenanceEvent(timestamp=_now(), kind=kind, ref=ref, detail=detail)
        )

    def provenance(self) -> list[dict[str, Any]]:
        return [asdict(e) for e in self._provenance]

    # --- substrate (hardware / runtime) ---
    def substrate(self) -> dict[str, Any]:
        try:
            resources = ray.cluster_resources()  # type: ignore[no-untyped-call]
        except Exception:  # pragma: no cover - Ray not initialised
            resources = {}
        return {
            "ray_resources": resources,
            "python": platform.python_version(),
            "platform": platform.platform(),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "registry": self.registry(),
            "deployment": self.deployment(),
            "deployments": self.deployments(),
            "provenance": self.provenance(),
            "substrate": self.substrate(),
        }


def deployment_lines(
    deployments: Mapping[str, Mapping[str, Any]],
    actors: Sequence[modelled_actors.ModelledActor] | None = None,
) -> list[str]:
    """One line per modelled actor: what is live and which PR waits. Pure (OMNI-357).

    A contract no actor declares gets a line of its own once something was
    deployed for it, and so does a PR whose contract is unknown.
    """
    declared = modelled_actors.MODELLED_ACTORS if actors is None else actors
    owned = {c for actor in declared for c in actor.contracts}
    rows = [(actor.name, actor.contracts) for actor in declared]
    rows += [(name or _unknown_label(deployments[name]), (name,))
             for name in deployments if name not in owned and _in_use(deployments[name])]
    return [f"{label}: " + ("; ".join(
        _deployment_text(name if len(names) > 1 else "", deployments[name])
        for name in names if name in deployments and _in_use(deployments[name]))
        or "nothing promoted, no PR waiting") for label, names in rows]


def _unknown_label(deployment: Mapping[str, Any]) -> str:
    waiting = bool(deployment.get("pending_pr") or (deployment.get("slots") or {}).get("green"))
    return "unknown contract (holds every contract)" if waiting else "unknown contract"


def _in_use(deployment: Mapping[str, Any]) -> bool:
    return bool(deployment.get("live_version") or deployment.get("pending_pr")
                or (deployment.get("slots") or {}).get("green"))


def _deployment_text(name: str, deployment: Mapping[str, Any]) -> str:
    live, pending = deployment.get("live_version"), deployment.get("pending_pr")
    green = (deployment.get("slots") or {}).get("green")
    parts = [f"live {live}" if live else "nothing promoted",
             f"PR {pending} waits for a merge or close" if pending
             else f"canary {green} waits, with no PR" if green else "no PR waiting"]
    return (f"{name} " if name else "") + ", ".join(parts)


def _now() -> str:
    """Wall clock, deliberately — provenance is an audit trail, not event time.

    ``sis.clock`` makes event time injectable, and this is the place it should
    *not* be used. A provenance entry records when the **engine** did something;
    an audit trail that can be repositioned is worth less than one that cannot.

    There is a second, mechanical reason a clock would not work here anyway: the
    SelfModel is a named, detached actor created with ``get_if_exists``, so a
    clock passed at construction would be fixed by whichever process created it
    first and silently ignored by every later cycle — the same shape as the
    env-var trap that sis.clock's docstring warns about.
    """
    return datetime.datetime.now(datetime.UTC).isoformat()


def get_self_model() -> Any:
    """Return the named SelfModel handle (a Ray ActorHandle), creating it if necessary.

    Shares the ``sis`` namespace and uses atomic get-or-create so a persistent
    cluster reuses the one SelfModel across runs instead of duplicating it (M2).
    """
    return SelfModel.options(  # type: ignore[attr-defined]
        name=SELF_MODEL_NAME, namespace="sis", lifetime="detached", get_if_exists=True
    ).remote()
