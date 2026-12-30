"""sis.rollback — putting back the previous merged version of one contract's file (OMNI-359).

``python -m sis.admin rollback --contract <name> --reason "..."`` opens a PR;
a human merges it; the engine observes the merge as it does any other. This
module decides, purely, which version goes back and what the PR says, and
reads a merged rollback back out of its PR. The I/O is in :mod:`sis.admin`
(asking) and :mod:`sis.org` (observing).

The PR is the record. Its branch names the contract and the version taken
back, and its body carries who asked and why, so any box can read both from
version control, whichever box the request was made on. Only the branch, which
nobody edits by accident, decides which version is refused from then on; the
body is text for the log.

FORBIDDEN (sis.policy): which model goes live, and which one may never come
back, is not the loop's to rewrite.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from sis import verdict
from sis.episodic import EpisodicEvent
from sis.feature import BRANCH_PREFIX
from sis.ports import PullRequest

# The episodic outcome of a merged rollback. Not "human_merged": no
# improvement was accepted, and it uses no held-out judgement.
OUTCOME = "human_rollback"
NOT_RECORDED = "not recorded"

_BRANCH = re.compile(
    re.escape(BRANCH_PREFIX)
    + r"rollback-(?P<contract>[\w-]+)-(?P<sha>[0-9a-f]{12})(?:-r[0-9a-z]+)?")
_SHA = re.compile(r"[0-9a-f]{12}")
_BLOCK = re.compile(r"<!-- sis-rollback (?P<json>\{.*?\}) -->", re.DOTALL)
_MAX_TEXT = 300


class Refused(ValueError):
    """The rollback cannot be asked for; the message says why."""


@dataclass(frozen=True)
class Version:
    """One version of the file, as a merged PR left it on the base branch."""

    pr_id: str
    source: str

    @property
    def sha(self) -> str:
        return sha_of(self.source)


@dataclass(frozen=True)
class Rollback:
    """One rollback: which version went back, which was taken back, who and why."""

    contract: str
    restored: str       # short sha of the version put back
    taken_back: str     # short sha of the version it replaced
    operator: str
    reason: str


def sha_of(source: str) -> str:
    """The short hash a version is recorded under everywhere else."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]


def _line(text: object) -> str:
    """*text* as one bounded line that cannot end the comment it is kept in."""
    return " ".join(str(text).split()).replace("--", "-").replace(">", "")[:_MAX_TEXT]


def previous(live: str, merged: Iterable[Version], taken_back: Iterable[str]) -> Version:
    """The newest merged version (*merged* is newest first) that may go back.

    Not the live one, and none a person took back before: a second rollback
    goes further back, never forward to a version already found worse.
    """
    if not live:
        raise Refused("nothing is merged on the base branch, so there is nothing to roll back")
    barred = {sha_of(live), *taken_back}
    for version in merged:
        if version.source and version.sha not in barred:
            return version
    raise Refused("there is no earlier merged version to put back")


def branch(rollback: Rollback, *, attempt: str = "") -> str:
    """In the loop's own namespace, so an open rollback holds cycles like any PR.

    An optional alphanumeric *attempt* gives each request a fresh branch name so
    re-asking after closing an earlier rollback PR never reuses a stale branch
    on GitHub (OMNI-396).
    """
    base = f"{BRANCH_PREFIX}rollback-{rollback.contract}-{rollback.taken_back}"
    if not attempt:
        return base
    clean = re.sub(r"[^0-9a-z]", "", attempt.lower())
    if not clean:
        raise ValueError(f"rollback branch attempt must be alphanumeric: {attempt!r}")
    return f"{base}-r{clean}"


def title(rollback: Rollback) -> str:
    """Read back by :func:`sis.feature.contract_from_title`."""
    return (f"Roll back {rollback.contract}: {rollback.taken_back} to {rollback.restored}")


def body(rollback: Rollback, path: str, merged_in: str) -> str:
    kept = {k: _line(v) for k, v in asdict(rollback).items()}
    return "\n".join([
        f"Puts `{path}` back to version `{rollback.restored}`, as PR {merged_in} merged it, "
        f"in place of `{rollback.taken_back}` (OMNI-359). No other file changes.",
        "",
        f"Asked for by {kept['operator']}: {kept['reason']}",
        "",
        "Merging it makes the restored version live: it is scored from the next capture, and "
        f"the next retrain must beat it. `{rollback.taken_back}` is refused if it is proposed "
        "again. The restored version was judged when it was first merged, so this uses no "
        "held-out judgement. Closing this PR leaves everything as it is.",
        "",
        "The loop never merges it: a human merges or closes it.",
        "",
        f"<!-- sis-rollback {json.dumps(kept, sort_keys=True)} -->",
    ])


def read(pr: PullRequest) -> Rollback | None:
    """The rollback *pr* asks for, or None for any other PR.

    The branch decides the contract and the version taken back. The body adds
    the rest, and a body somebody edited away only loses who asked and why.
    """
    if (named := _BRANCH.fullmatch(pr.branch)) is None:
        return None
    said: dict[str, object] = {}
    if (block := _BLOCK.search(pr.body)) is not None:
        try:
            said = dict(json.loads(block["json"]))
        except (ValueError, TypeError):
            said = {}
    restored = str(said.get("restored") or "")
    return Rollback(contract=named["contract"], taken_back=named["sha"],
                    restored=restored if _SHA.fullmatch(restored) else "",
                    operator=_line(said.get("operator") or NOT_RECORDED),
                    reason=_line(said.get("reason") or NOT_RECORDED))


def merged_rollbacks(merged: Sequence[PullRequest]) -> list[tuple[PullRequest, Rollback]]:
    """The rollbacks among the merged PRs, in the order given."""
    return [(pr, found) for pr in merged if pr.merged and (found := read(pr)) is not None]


def taken_back(events: Iterable[EpisodicEvent]) -> list[dict[str, Any]]:
    """What the log says a person took back, as :func:`sis.feature.with_taken_back` reads it."""
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        if event.outcome != OUTCOME or not (event.contract and event.baseline_sha):
            continue
        why = (f"version {event.baseline_sha} was merged and then taken back by a person: "
               f"{event.operator_reason or NOT_RECORDED}")
        entries[(event.contract, event.baseline_sha)] = {
            "contract": event.contract, "candidate": event.baseline_sha, "baseline": "",
            "reason": why, verdict.TAKEN_BACK: True,
            verdict.KEY: verdict.Verdict.of(verdict.TAKEN_BACK, why).to_dict()}
    return list(entries.values())


__all__ = ["NOT_RECORDED", "OUTCOME", "Refused", "Rollback", "Version", "body", "branch",
           "merged_rollbacks", "previous", "read", "sha_of", "taken_back",
           "title"]
