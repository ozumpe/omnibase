"""sis.promotion — who may merge a verified feature PR into develop (OMNI-132).

By default nobody but a human: ``policy.feature_promotion`` is ``human``, every
adapter's ``merge_feature_pr`` refuses, and the loop waits for a person as it
always has. Set to ``ai`` (only by the env var or the CLI flag, never by
``config.yml``, the loop or the operator UI), the driver merges a feature PR
that its own cycle opened after an approving review and verified through every
gate, and the existing ``DevOps.observe_merge`` promotes it.

What ``ai`` can never do, whichever caller asks:

- merge into ``main`` (or ``master``), or into any branch but the configured
  base, which must itself not be a release branch;
- merge a PR that is not from the loop's own ``feature/`` namespace, comes
  from a fork, is already closed, or changes anything but the contract's one
  target file;
- merge a head other than the one the review approved: the file at the head
  must hash to what was reviewed, and the merge is pinned to that head commit.

FORBIDDEN in ``sis/policy.py``: a loop able to edit this module could merge
itself into develop with the switch off.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal

from sis import config, policy
from sis.feature import BRANCH_PREFIX
from sis.ports import PullRequest, RequiresHumanApproval

SETTING = "policy.feature_promotion"

# Branches no setting lets the agent merge into: releases are a human's.
RELEASE_BRANCHES: frozenset[str] = frozenset({"main", "master"})

# The cycle outcome every gate passed with (``org.cycle_outcome``).
VERIFIED = "verified_awaiting_human_merge"


def setting() -> Literal["human", "ai"]:
    """The configured promotion mode; anything but ``ai`` means a human merges."""
    return "ai" if config.get(SETTING) == "ai" else "human"


def content_sha256(source: str) -> str:
    """The full hash a reviewed head is pinned by."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def due(mode: str, result: Mapping[str, Any]) -> str | None:
    """The PR a finished cycle may merge into develop itself, or None. Pure.

    Only with ``ai``, only for a cycle that passed every gate (QA and the
    canary), and only for a PR its own review approved, with the reviewed
    head's hash and target path on record.
    """
    if mode != "ai" or result.get("status") != VERIFIED:
        return None
    pr_id = result.get("pr_id")
    if not pr_id or result.get("review_approved") is not True:
        return None
    if not result.get("head_sha256") or not result.get("target_path"):
        return None
    if self_reviewed(result):
        return None
    return str(pr_id)


def self_reviewed(result: Mapping[str, Any]) -> bool:
    """Whether the model that approved the cycle's PR also wrote any step of it. Pure.

    Such an approval is not a second opinion, so it never merges by itself
    (OMNI-280, OMNI-291): set ``reviewer.llm_model`` to another model for
    ``ai``. When an LLM reviewer is used and a recovered branch lacks step-model
    provenance (``proposer_model_unknown``), this fails closed.
    """
    reviewer = result.get("review_model")
    if not reviewer:
        return False
    if result.get("proposer_model_unknown"):
        return True
    models = result.get("proposer_models")
    if isinstance(models, list | tuple | set | frozenset):
        return bool(reviewer in models)
    return bool(reviewer == result.get("proposer_model"))


def require_ai_merge(
    pr: PullRequest, *, base: str, configured_base: str, head_source: str,
    path: str, sha256: str, changed: list[str] | None = None, same_repo: bool = True,
) -> None:
    """Raise :class:`RequiresHumanApproval` unless the agent may merge *pr*.

    Every adapter calls this before it merges, so the switch and the rules
    hold whichever caller reached the adapter. *base* is the PR's base as the
    version-control system reports it; *head_source* the target file at the
    head commit the merge will be pinned to; *changed* the files the PR
    changes, where the backend can list them.
    """
    def refuse(why: str) -> RequiresHumanApproval:
        return RequiresHumanApproval(f"PR {pr.id} waits for a human: {why}")

    if setting() != "ai":
        raise refuse(f"{SETTING} is 'human'")
    if base in RELEASE_BRANCHES or configured_base in RELEASE_BRANCHES:
        raise refuse(f"the agent never merges into {base or configured_base!r}")
    if not base or base != configured_base:
        raise refuse(f"its base {base!r} is not the configured {configured_base!r}")
    if not pr.branch.startswith(BRANCH_PREFIX) or not same_repo:
        raise refuse(f"{pr.branch!r} is not one of the loop's own {BRANCH_PREFIX} branches")
    if pr.merged or pr.closed:
        raise refuse("it is no longer open")
    tier = policy.classify(path)
    if tier is not policy.ChangeTier.SOFT:
        raise refuse(f"{path!r} is {tier.value}, not soft")
    if changed is not None and changed != [path]:
        raise refuse(f"it changes {sorted(changed)}, not only {path!r}")
    if content_sha256(head_source) != sha256:
        raise refuse(f"{path} at its head is not the version the review approved")
