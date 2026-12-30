"""sis.ports — capability interfaces (the "ports") and the artifacts they carry.

The *capability* is required; the *product* is replaceable. Each external
subsystem (Document Store, Work Tracker, Version Control, Cloud, Telemetry,
and the Sensor that reads the modelled world)
sits behind a ``typing.Protocol`` defined here. The default in-memory
adapters live in :mod:`sis.adapters`; real MCP-backed adapters (Confluence,
Jira, GitHub, AWS) can be dropped in later without touching the roles, as
long as they satisfy these protocols.

The artifacts (pages, issues, branches, PRs, deploy records) are the
durable substrate the actors coordinate through — simultaneously the work
queue, the inter-actor message bus, the audit trail, and long-term memory.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from sis.clock import parse_event_time


class IssueType(str, Enum):
    EPIC = "Epic"
    STORY = "Story"
    SPIKE = "Spike"
    BUG = "Bug"


class IssueStatus(str, Enum):
    BACKLOG = "Backlog"
    TODO = "To Do"
    IN_PROGRESS = "In Progress"
    READY_FOR_REVIEW = "Ready for Review"
    TBD = "TBD"  # QA bounced it back with feedback
    DONE = "Done"


@dataclass
class Page:
    id: str
    space: str
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    parent_id: str | None = None


@dataclass
class Issue:
    id: str
    type: IssueType
    summary: str
    status: IssueStatus = IssueStatus.BACKLOG
    parent_id: str | None = None
    comments: list[str] = field(default_factory=list)


@dataclass
class Branch:
    name: str
    base: str


@dataclass
class PullRequest:
    id: str
    branch: str
    title: str
    # The proposed file content rides in the PR until a human merges it.
    # The agent never writes this to the live target itself (human PR gate).
    artifact: str = ""
    merged: bool = False
    # Repo-relative file the artifact is for — the contract's target, never a
    # constant (OMNI-51). Empty when the PR was read without asking for a file.
    path: str = ""
    # No longer open: merged, or closed by a human without merging. ``merged``
    # says which. Without it a declined PR looked exactly like one still
    # under review, and held the canary forever (OMNI-57).
    closed: bool = False
    # Where a merged PR's result is on the base branch, for reading the file as
    # it was then; and the PR's text, which carries a rollback's record (OMNI-359).
    merge_sha: str = ""
    body: str = ""


@dataclass
class BranchState:
    """A branch no PR was ever opened from, as the version-control system sees it.

    How a restarted process finds a feature its predecessor left half built
    (OMNI-135). ``messages`` are the branch's own commits, oldest first;
    ``behind_by`` counts the base branch's commits since the branch forked.
    """

    name: str
    behind_by: int
    messages: list[str] = field(default_factory=list)


class PullRequestNotFound(LookupError):
    """The version-control system has no PR with that id (OMNI-126).

    A pending PR is remembered across restarts, so it can outlive the PR
    itself: deleted, or opened by an in-memory adapter that died with its
    process. Distinct from a network failure, which says nothing about the
    PR and must not release the hold it keeps.
    """


@dataclass
class DeployRecord:
    version: str
    slot: str  # "blue" (live) | "green" (canary)
    live: bool
    metrics: dict[str, float] = field(default_factory=dict)


class RequiresHumanApproval(RuntimeError):
    """Raised when a destructive/irreversible action is attempted by the agent.

    Deleting issues, archiving pages, merging to ``main``, and promoting a
    canary to live all require a human — the agent surfaces them, it does
    not perform them.
    """


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------


@runtime_checkable
class DocumentStore(Protocol):
    """Designs/specs + the intake channel. Default adapter: Confluence."""

    def create_page(
        self, space: str, title: str, body: str, *, parent_id: str | None = None,
        labels: list[str] | None = None,
    ) -> Page: ...

    def get_page(self, page_id: str) -> Page: ...

    def list_pages(self, *, space: str | None = None, label: str | None = None) -> list[Page]: ...

    def archive_page(self, page_id: str) -> None:  # destructive
        ...


@runtime_checkable
class WorkTracker(Protocol):
    """Epics/stories/spikes/bugs + status workflow. Default adapter: Jira."""

    def create_issue(
        self, issue_type: IssueType, summary: str, *, parent_id: str | None = None
    ) -> Issue: ...

    def transition(
        self, issue_id: str, status: IssueStatus, *, comment: str | None = None
    ) -> Issue: ...

    def get_issue(self, issue_id: str) -> Issue: ...

    def children(self, parent_id: str) -> list[Issue]: ...

    def delete_issue(self, issue_id: str) -> None:  # destructive
        ...


@runtime_checkable
class VersionControl(Protocol):
    """Branches, commits, PRs. Default adapter: GitHub. Never commits to main."""

    def create_branch(self, name: str, *, base: str = "main") -> Branch: ...

    def commit(self, branch: str, message: str) -> str: ...

    def open_pr(
        self, branch: str, title: str, *, artifact: str = "", path: str, body: str = ""
    ) -> PullRequest:
        """Open a PR proposing *artifact* as the new content of *path*.

        *path* is the contract's repo-relative target. It is a parameter, not an
        adapter constant, because every contract has its own target: a
        hardcoded ``runtime/target.py`` made a ``sort`` cycle read and overwrite
        the ``sum_of_divisors`` file on real adapters (OMNI-51, M15).
        """
        ...

    def get_pr(self, pr_id: str, *, path: str | None) -> PullRequest:
        """Read a PR back; with *path*, its artifact is that file at the PR's head.

        Required, with ``None`` meaning "the status only, no file": a default
        would let a caller that needs the artifact forget to say which one and
        silently get an empty string.
        """
        ...

    def open_prs(self) -> list[PullRequest]:
        """Every PR still open against the base branch, oldest first; status only.

        The pending human decisions, as the version-control system itself knows
        them (OMNI-136). A process's memory of the PR it waits on dies with its
        box; the PR does not. No artifacts: callers only need to know what is
        still open, and fetching a file per PR would cost a call each.
        """
        ...

    def landed_prs(self) -> list[PullRequest]:
        """Every PR merged into the base branch, latest merge first; status only.

        The merged versions of a file are read through them: ``read_file`` at
        each one's ``merge_sha`` (OMNI-359). The branch's commits would also
        list a feature's steps, which were never merged by themselves. A
        failure to list raises.
        """
        ...

    def close_pr(self, pr_id: str, *, comment: str) -> PullRequest:
        """Close one of the loop's own PRs without merging it; *comment* says why.

        For a cycle that did not verify its candidate: QA or the live canary
        rejected it, or a re-measurement could not tell. Left open, such a PR
        held every later cycle as a decision still to make. A human can reopen
        it. Refused for a PR whose branch is not the loop's own; a PR already
        merged or closed comes back unchanged. Status only, as ``open_prs``.
        """
        ...

    def unproposed_branches(self, prefix: str) -> list[BranchState]:
        """Every branch under *prefix* that no PR was ever opened from.

        A feature's steps are committed before its PR opens (OMNI-130), so
        these are the features a process started and did not finish, whichever
        box it ran on (OMNI-135). A branch with a PR in any state is left out:
        merged or declined, a human has decided it. A failure to list raises.
        """
        ...

    def write_file(self, branch: str, path: str, content: str, message: str) -> None:
        """Commit *content* to *path* on *branch*, an agent-owned feature branch.

        How a feature collects its steps (OMNI-130): one commit per step that
        passed, and no PR until the feature is finished.
        """
        ...

    def read_file(self, ref: str, path: str) -> str:
        """*path* at *ref* (a branch or a ``merge_sha``), or "" if it is not there."""
        ...

    def live_target_source(self, path: str) -> str:
        """*path* as merged on the live base branch ("" if absent).

        Lets a cycle start from a previously-merged optimisation instead of
        the stale local file, so it builds on prior work rather than
        re-proposing it. Empty when the base has no such file yet (or for the
        in-memory adapter, which keeps no merged state).
        """
        ...

    def merge_pr(self, pr_id: str) -> PullRequest:  # to main → human-gated
        ...

    def merge_feature_pr(self, pr_id: str, *, path: str, sha256: str) -> PullRequest:
        """Merge one of the loop's feature PRs into the configured develop base.

        Refused (``RequiresHumanApproval``) unless ``policy.feature_promotion``
        is ``ai``, and always for ``main``: :func:`sis.promotion.require_ai_merge`
        holds every rule (OMNI-132). *path* is the one file the PR may change
        and *sha256* the hash of the version its review approved; the merge is
        pinned to the head commit that holds it.
        """
        ...


@runtime_checkable
class Cloud(Protocol):
    """Compute + deploy targets. Default adapter: AWS + Ray Serve canary."""

    def deploy_canary(
        self, version: str, *, metrics: dict[str, float] | None = None
    ) -> DeployRecord: ...

    def shift_traffic(self, version: str, fraction: float) -> None:
        """Route ``fraction`` (0.0–1.0) of traffic to ``version``.

        The weighted split is the whole mechanism of a real canary and the one
        thing the recording placeholders never needed. See docs/SERVE_CANARY.md.
        """
        ...

    def live_metrics(self, version: str, window_s: float) -> dict[str, float]:
        """Observed metrics for ``version`` over the last ``window_s`` seconds.

        Keys are :data:`sis.metrics.METRIC_KEYS`. Feeds both the canary verdict
        and the loop's real (non-simulated) SLO-breach trigger.
        """
        ...

    def promote(self, version: str) -> DeployRecord:
        """Make ``version`` live (green → blue).

        **The human gate is upstream of this call, not inside it.** Until
        OMNI-15 every adapter raised ``RequiresHumanApproval`` here
        unconditionally, which made promotion unreachable — the rule was
        enforced by the feature not existing rather than by a check. It is now
        enforced where the evidence actually is: the only caller is
        ``DevOps.observe_merge()``, which promotes solely after reading
        ``PullRequest.merged`` back from the version-control port.

        That state cannot be manufactured by the agent, because ``merge_pr()``
        still raises ``RequiresHumanApproval`` in every adapter — so the only
        way a PR becomes merged is a human merging it. Promotion applies a
        decision a human already made; it never makes one.
        """
        ...

    def rollback(self, version: str) -> None: ...

    def live_version(self) -> str | None: ...


class Severity(str, Enum):
    """How urgently a human must look (OMNI-62)."""

    CRITICAL = "critical"   # the loop has stopped, or must not be trusted to run
    WARNING = "warning"     # it runs, but something a human should know broke


@runtime_checkable
class Notifier(Protocol):
    """Pages a human. Default adapter: in-memory; real adapter: AWS SNS.

    The TES bug a breaker trip files stays the audit trail. This is the part
    that reaches a person: nobody watches a scratch Jira project in real time,
    so on an unattended box a trip used to be silent until someone happened to
    look (OMNI-62). Returns a delivery id.
    """

    def notify(self, severity: Severity, title: str, body: str) -> str: ...


@runtime_checkable
class Telemetry(Protocol):
    """Logs/metrics/traces + the audit trail of every artifact state change."""

    def emit(self, event: str, **fields: object) -> None: ...

    def events(self) -> list[dict[str, object]]: ...


# --- the Sensor port: what the twin is shown of the world (OMNI-31) -----------


class TimeAxis(str, Enum):
    """Which of a reading's two times a question is about.

    Never defaulted. "Readings from last week" by ``EVENT`` is what happened
    last week; by ``KNOWN`` it is what was published last week, which includes
    revisions of older weeks and leaves out last week's own figures if they are
    not out yet. A caller that does not say which it means is how a backtest
    comes to show a model the future.
    """

    EVENT = "event_time"   # the period a value describes
    KNOWN = "known_at"     # when the value became available


def _instant(value: object, where: str) -> datetime.datetime:
    """A timezone-aware instant from a datetime or an ISO-8601 string."""
    if isinstance(value, datetime.datetime):
        value = value.isoformat()
    if not isinstance(value, str):
        raise ValueError(f"{where}: {value!r} is not an instant")
    return parse_event_time(value, where=where)


@dataclass(frozen=True)
class Reading:
    """One observation of the world: an artifact, like a page or an issue.

    **It has two times**, both timezone-aware, neither defaulted:

    - ``event_time``: the period the value describes, e.g. the week ending
      Friday 30 September 2022;
    - ``known_at``: when the value became available. Published, or failing
      that, fetched.

    EIA's weekly figures appear days after the week they describe. A replay
    that hands a model a value before its ``known_at`` is handing it the
    future, and a trace recorded without ``known_at`` can never be replayed
    honestly: history does not come round again to be recorded properly.
    Nothing here orders the two. Which one drives a replay is the replay's
    decision (OMNI-35); a reading only has to carry both.

    ``value`` is a finite number in ``unit``. A source's markers for "withheld"
    or "not available" are not readings, and turning them into one is the
    sanitising boundary's job (OMNI-32), not a quiet ``nan`` here.
    """

    source: str      # who published it, e.g. "eia"
    series: str      # which series of theirs, by their own id
    value: float
    unit: str        # e.g. "USD/gal"; a number without one is not a measurement
    event_time: datetime.datetime
    known_at: datetime.datetime

    def __post_init__(self) -> None:
        where = f"Reading({self.source!r}, {self.series!r})"
        for name in ("source", "series", "unit"):
            text = getattr(self, name)
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{where}: {name} must be a non-empty string, got {text!r}")
        if isinstance(self.value, bool) or not isinstance(self.value, int | float) \
                or not math.isfinite(self.value):
            raise ValueError(f"{where}: value must be a finite number, got {self.value!r}")
        object.__setattr__(self, "value", float(self.value))
        for name in ("event_time", "known_at"):
            object.__setattr__(self, name, _instant(getattr(self, name), f"{where}.{name}"))

    def at(self, axis: TimeAxis) -> datetime.datetime:
        """This reading's time on *axis*."""
        return self.known_at if axis is TimeAxis.KNOWN else self.event_time

    def as_record(self) -> dict[str, Any]:
        """Plain JSON data: what a fixture stores and what crosses to a sandbox worker."""
        return {"source": self.source, "series": self.series, "value": self.value,
                "unit": self.unit, "event_time": self.event_time.isoformat(),
                "known_at": self.known_at.isoformat()}

    @classmethod
    def from_record(cls, record: Mapping[str, Any], *, where: str = "reading") -> Reading:
        """The reading a record describes. A missing field is an error, never a default."""
        fields = ("source", "series", "value", "unit", "event_time", "known_at")
        missing = [name for name in fields if name not in record]
        if missing:
            raise ValueError(f"{where}: missing {', '.join(missing)}")
        return cls(**{name: record[name] for name in fields})


@runtime_checkable
class Sensor(Protocol):
    """Reads the modelled world. Default adapter: ``SimSensor``, a canned trace.

    The sixth port. The real adapter is ``EIASensor`` in
    :mod:`sis.adapters_real` (OMNI-33), and what it reads is untrusted input:
    an outside party writes it (OMNI-32).

    Which sensor a consumer reads is passed to it as an argument, never looked
    up from the environment inside an actor: actors keep the environment they
    were created with, as for ``SIS_CONTRACT`` and the ``Clock`` port.
    """

    def read(
        self, start: datetime.datetime, end: datetime.datetime, *, by: TimeAxis,
    ) -> list[Reading]:
        """The readings whose time on *by* lies in ``[start, end)``, in that
        time's order. Ties are ordered by the other time, then source and
        series, so the same world read twice gives the same list."""
        ...



# --- sensor discovery: the web, read for research only (OMNI-323) ------------


@dataclass(frozen=True)
class SearchHit:
    """One web search result: what a search engine says is at a URL."""

    title: str
    url: str
    snippet: str = ""


@dataclass(frozen=True)
class WebPage:
    """A fetched page reduced to text. *text* is an outsider's words: untrusted."""

    url: str
    text: str
    content_type: str = "text/html"


@dataclass(frozen=True)
class SearchResult:
    """The hits of one search and what the search cost (a paid search API bills it)."""

    hits: tuple[SearchHit, ...]
    cost_usd: float = 0.0


class PageRefused(RuntimeError):
    """A page was not fetched: not https, not text, too large, or the server said no."""


@runtime_checkable
class WebResearch(Protocol):
    """Searches the web and fetches pages, for the sensor researcher only.

    Default adapter: a replay of recorded searches and pages
    (``RecordedWeb``). Real adapters in :mod:`sis.adapters_real`. A fetch
    returns text pages only (documentation and licence pages): data files are
    refused, so before a human approves a source the engine cannot read its
    data through this port.
    """

    def search(self, query: str, *, limit: int) -> SearchResult: ...

    def fetch(self, url: str) -> WebPage: ...


@dataclass(frozen=True)
class Proposal:
    """A sensor-source proposal filed in the work tracker, and the sources it names."""

    key: str
    summary: str
    source_ids: tuple[str, ...]


@runtime_checkable
class ProposalTracker(Protocol):
    """Where the sensor researcher files its proposals (OMNI-323). Default adapter: Jira.

    The project is an argument, not the tracker's own default project, so the
    proposals' project is a setting of its own (``discovery.proposal_project``).
    """

    def proposals(self, project: str, label: str) -> list[Proposal]: ...

    def file_proposal(self, project: str, summary: str, body: str, *,
                      labels: Sequence[str], source_ids: Sequence[str]) -> Proposal: ...

    def comment(self, key: str, body: str) -> None: ...
