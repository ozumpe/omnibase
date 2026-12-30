"""sis.adapters — default in-memory adapters implementing the ports.

These are the bootstrap substrate: real, in-process implementations of the
capability ports that hold artifact state in memory. They make the
whole org runnable locally with no external credentials, and they serve as
the shared artifact bus + audit trail.

Swapping in Confluence/Jira/GitHub/AWS later means writing classes with the
same method signatures (the ports in :mod:`sis.ports`) that call the
respective MCP/CLI/SDK — the roles do not change.

Destructive / irreversible actions raise :class:`RequiresHumanApproval`
rather than performing them, per the project's hard rules.
"""

from __future__ import annotations

import dataclasses
import datetime
import itertools
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

from sis import config, promotion
from sis.clock import ReplayClock
from sis.feature import BRANCH_PREFIX
from sis.metrics import summarise
from sis.ports import (
    Branch,
    BranchState,
    DeployRecord,
    Issue,
    IssueStatus,
    IssueType,
    Page,
    PageRefused,
    Proposal,
    PullRequest,
    PullRequestNotFound,
    Reading,
    RequiresHumanApproval,
    SearchHit,
    SearchResult,
    Sensor,
    Severity,
    TimeAxis,
    WebPage,
)
from sis.sensor_input import Absent


class InMemoryTelemetry:
    """Captures every emitted event — the audit trail / long-term memory."""

    def __init__(self) -> None:
        self._events: list[dict[str, object]] = []

    def emit(self, event: str, **fields: object) -> None:
        record: dict[str, object] = {"event": event, **fields}
        self._events.append(record)

    def events(self) -> list[dict[str, object]]:
        return list(self._events)


class InMemoryNotifier:
    """Records pages instead of sending them — the default, and what tests read."""

    def __init__(self, telemetry: InMemoryTelemetry) -> None:
        self._tel = telemetry
        self._ids = itertools.count(1)
        self._sent: list[dict[str, str]] = []

    def notify(self, severity: Severity, title: str, body: str) -> str:
        delivery = f"N-{next(self._ids)}"
        self._sent.append({"id": delivery, "severity": severity.value,
                           "title": title, "body": body})
        self._tel.emit("notify.sent", id=delivery, severity=severity.value, title=title)
        return delivery

    def sent(self) -> list[dict[str, str]]:
        return list(self._sent)


class InMemoryDocumentStore:
    """Confluence stand-in: pages keyed by id, with spaces and labels."""

    def __init__(self, telemetry: InMemoryTelemetry) -> None:
        self._pages: dict[str, Page] = {}
        self._ids = itertools.count(1)
        self._tel = telemetry

    def create_page(
        self, space: str, title: str, body: str, *, parent_id: str | None = None,
        labels: list[str] | None = None,
    ) -> Page:
        page_id = f"PAGE-{next(self._ids)}"
        page = Page(id=page_id, space=space, title=title, body=body,
                    labels=list(labels or []), parent_id=parent_id)
        self._pages[page_id] = page
        self._tel.emit("page.created", page_id=page_id, space=space, title=title)
        return page

    def get_page(self, page_id: str) -> Page:
        return self._pages[page_id]

    def list_pages(self, *, space: str | None = None, label: str | None = None) -> list[Page]:
        out = list(self._pages.values())
        if space is not None:
            out = [p for p in out if p.space == space]
        if label is not None:
            out = [p for p in out if label in p.labels]
        return out

    def archive_page(self, page_id: str) -> None:
        raise RequiresHumanApproval(f"archiving page {page_id} requires human approval")


class InMemoryWorkTracker:
    """Jira stand-in: issues with a status workflow and parent/child links."""

    def __init__(self, telemetry: InMemoryTelemetry) -> None:
        self._issues: dict[str, Issue] = {}
        self._ids = itertools.count(1)
        self._tel = telemetry

    def create_issue(
        self, issue_type: IssueType, summary: str, *, parent_id: str | None = None
    ) -> Issue:
        issue_id = f"{issue_type.name}-{next(self._ids)}"
        issue = Issue(id=issue_id, type=issue_type, summary=summary, parent_id=parent_id)
        self._issues[issue_id] = issue
        self._tel.emit("issue.created", issue_id=issue_id, type=issue_type.value,
                       summary=summary, parent_id=parent_id)
        return issue

    def transition(
        self, issue_id: str, status: IssueStatus, *, comment: str | None = None
    ) -> Issue:
        issue = self._issues[issue_id]
        previous = issue.status
        issue.status = status
        if comment:
            issue.comments.append(comment)
        self._tel.emit("issue.transition", issue_id=issue_id,
                       **{"from": previous.value, "to": status.value}, comment=comment)
        return issue

    def get_issue(self, issue_id: str) -> Issue:
        return self._issues[issue_id]

    def children(self, parent_id: str) -> list[Issue]:
        return [i for i in self._issues.values() if i.parent_id == parent_id]

    def delete_issue(self, issue_id: str) -> None:
        raise RequiresHumanApproval(f"deleting issue {issue_id} requires human approval")


PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "develop"})


def require_writable_branch(branch: str, *, base: str = "") -> None:
    """Refuse direct agent work on main, develop, or the configured default base (OMNI-263)."""
    protected = PROTECTED_BRANCHES | ({base} if base else set())
    if branch in protected:
        raise RequiresHumanApproval(
            f"the agent must not work directly on {branch!r} (protected base branch)")


def require_loop_pr(pr: PullRequest) -> None:
    """Raise unless *pr* comes from the loop's own branch namespace (OMNI-70).

    The loop may close a PR its own cycle turned down. Any other PR is a
    person's to decide, whatever a cycle concluded about it.
    """
    if not pr.branch.startswith(BRANCH_PREFIX):
        raise RequiresHumanApproval(
            f"PR {pr.id} is from {pr.branch!r}, not the loop's {BRANCH_PREFIX}: "
            "closing it is a human's decision")


class InMemoryVersionControl:
    """GitHub stand-in. Refuses commits to protected base branches and PR merges (human gate)."""

    # No merged base branch is kept: live_target_source's "" says nothing (OMNI-284).
    keeps_base_branch = False

    def __init__(self, telemetry: InMemoryTelemetry, *, default_base: str = "develop") -> None:
        self._branches: dict[str, Branch] = {}
        self._prs: dict[str, PullRequest] = {}
        self._files: dict[tuple[str, str], str] = {}  # (branch, path) -> content
        self._messages: dict[str, list[str]] = {}  # branch -> its commit messages
        self._ids = itertools.count(1)
        self._tel = telemetry
        self._default_base = default_base
        self._merged: list[str] = []  # PR ids, in the order they were merged

    def create_branch(self, name: str, *, base: str = "main") -> Branch:
        require_writable_branch(name, base=self._default_base)
        branch = Branch(name=name, base=base)
        self._branches[name] = branch
        self._tel.emit("branch.created", name=name, base=base)
        return branch

    def commit(self, branch: str, message: str) -> str:
        require_writable_branch(branch, base=self._default_base)
        sha = f"sha-{next(self._ids):06d}"
        self._tel.emit("commit", branch=branch, sha=sha, message=message)
        return sha

    def open_pr(
        self, branch: str, title: str, *, artifact: str = "", path: str, body: str = ""
    ) -> PullRequest:
        pr_id = f"PR-{next(self._ids)}"
        pr = PullRequest(id=pr_id, branch=branch, title=title, artifact=artifact, path=path,
                         body=body)
        self._prs[pr_id] = pr
        self._tel.emit("pr.opened", pr_id=pr_id, branch=branch, title=title, path=path)
        return pr

    def write_file(self, branch: str, path: str, content: str, message: str) -> None:
        require_writable_branch(branch, base=self._default_base)
        self._files[(branch, path)] = content
        self._messages.setdefault(branch, []).append(message)
        self._tel.emit("commit", branch=branch, path=path, message=message)

    def read_file(self, ref: str, path: str) -> str:
        return self._files.get((ref, path), "")

    def get_pr(self, pr_id: str, *, path: str | None) -> PullRequest:
        # Mirrors the real adapter, which fetches *path* at the PR's head: the
        # artifact comes back only for the file it was written to. Returning it
        # for any path would let a caller asking for the wrong file pass every
        # in-memory test and fail only against GitHub (OMNI-51).
        if (pr := self._prs.get(pr_id)) is None:
            # A remembered PR can outlive its adapter (OMNI-126): this one dies
            # with its process, and ids restart at PR-1 in the next.
            raise PullRequestNotFound(f"no PR {pr_id!r} in this in-memory adapter")
        if path == pr.path:
            return pr
        return dataclasses.replace(pr, artifact="", path=path or "")

    def open_prs(self) -> list[PullRequest]:
        # Insertion order is creation order. Status only, like get_pr(path=None).
        return [dataclasses.replace(pr, artifact="", path="")
                for pr in self._prs.values() if not pr.closed]

    def landed_prs(self) -> list[PullRequest]:
        return [dataclasses.replace(self._prs[pr_id], artifact="", path="")
                for pr_id in reversed(self._merged)]

    def _merge(self, pr: PullRequest) -> None:
        """*pr* is merged: closed, and its file readable at its merge from now on."""
        pr.merged = pr.closed = True
        pr.merge_sha = f"merge-{pr.id}"
        self._files[(pr.merge_sha, pr.path)] = self._files.get((pr.branch, pr.path), pr.artifact)
        self._merged.append(pr.id)

    def close_pr(self, pr_id: str, *, comment: str) -> PullRequest:
        if (pr := self._prs.get(pr_id)) is None:
            raise PullRequestNotFound(f"no PR {pr_id!r} in this in-memory adapter")
        require_loop_pr(pr)
        if not pr.closed:
            pr.closed = True
            self._tel.emit("pr.closed", pr_id=pr_id, by="loop", comment=comment)
        return dataclasses.replace(pr, artifact="", path="")

    def unproposed_branches(self, prefix: str) -> list[BranchState]:
        # No base branch history in memory, so nothing is ever behind it.
        proposed = {pr.branch for pr in self._prs.values()}
        return [BranchState(name=name, behind_by=0, messages=list(self._messages.get(name, [])))
                for name in self._branches
                if name.startswith(prefix) and name not in proposed]

    def live_target_source(self, path: str) -> str:
        # No merged base branch in memory; the local file is the source of
        # truth, so the SWE falls back to it.
        return ""

    def merge_pr(self, pr_id: str) -> PullRequest:
        raise RequiresHumanApproval(
            f"merging {pr_id} to main is the mandatory human-review gate (gauntlet step 6)"
        )

    def merge_feature_pr(self, pr_id: str, *, path: str, sha256: str) -> PullRequest:
        if (pr := self._prs.get(pr_id)) is None:
            raise PullRequestNotFound(f"no PR {pr_id!r} in this in-memory adapter")
        branch = self._branches.get(pr.branch)
        promotion.require_ai_merge(
            pr, base=branch.base if branch else "", configured_base=self._default_base,
            head_source=self._files.get((pr.branch, path), pr.artifact if pr.path == path
                                        else ""),
            path=path, sha256=sha256, changed=sorted(
                {p for (b, p) in self._files if b == pr.branch} | ({pr.path} if pr.path
                                                                   else set())))
        self._merge(pr)
        self._tel.emit("pr.merged", pr_id=pr_id, by="ai")
        return dataclasses.replace(pr, artifact="", path="")

    def simulate_human_merge(self, pr_id: str) -> PullRequest:
        """Model a human merging out of band. **Not** on the ``VersionControl``
        port, and not reachable from any role.

        The in-memory adapter has no GitHub to observe, so something has to
        stand in for the human action that ``merged`` reports — the same shape
        as :meth:`InMemoryCloud.observe`, which lets a load generator feed
        metrics a real cloud would report by itself. The real adapter has no
        counterpart: there, ``merged`` comes from GitHub's API and the only way
        it becomes true is a person clicking merge.

        Deliberately absent from :class:`~sis.workspace.Workspace`'s delegating
        surface too, so a role cannot reach it even by accident — the whole
        promotion gate rests on the agent being unable to set this flag.
        """
        pr = self._prs[pr_id]
        self._merge(pr)  # closed too, as on GitHub
        self._tel.emit("pr.merged", pr_id=pr_id, by="human")
        return pr

    def simulate_human_close(self, pr_id: str) -> PullRequest:
        """Model a human closing a PR *without* merging it (OMNI-57).

        The other human decision a canary can wait on, with the same caveats
        as :meth:`simulate_human_merge`: not on the port, not on the
        ``Workspace``, unreachable from any role.
        """
        pr = self._prs[pr_id]
        pr.closed = True
        self._tel.emit("pr.closed", pr_id=pr_id, by="human")
        return pr


class InMemoryCloud:
    """AWS + Ray Serve canary stand-in. Blue is live; green is the canary.

    Unlike the other in-memory adapters this one is a working *model* of a
    weighted canary, not just a recorder: it tracks a traffic weight per version
    and summarises observed requests into percentile windows. That is deliberate
    — it is what lets the canary flow (``DevOps.canary`` and the load generator)
    be built and tested with no Ray Serve running at all, the same "fake first,
    real adapter after" pattern as every other port here. ``ServeCloud`` later
    implements the same two methods against real Serve metrics.

    ``clock`` is injectable so window filtering is testable without sleeping.
    """

    def __init__(
        self, telemetry: InMemoryTelemetry, *, clock: Callable[[], float] | None = None
    ) -> None:
        self._tel = telemetry
        self._live: str | None = None
        self._records: list[DeployRecord] = []
        self._clock = clock if clock is not None else time.monotonic
        self._weights: dict[str, float] = {}
        # version -> [(observed_at, latency_seconds, is_error)]
        self._observations: dict[str, list[tuple[float, float, bool]]] = {}

    def deploy_canary(
        self, version: str, *, metrics: dict[str, float] | None = None
    ) -> DeployRecord:
        record = DeployRecord(
            version=version, slot="green", live=False, metrics=dict(metrics or {})
        )
        self._records.append(record)
        self._weights.setdefault(version, 0.0)
        self._tel.emit("canary.deployed", version=version, slot="green", metrics=record.metrics)
        return record

    def shift_traffic(self, version: str, fraction: float) -> None:
        if not 0.0 <= fraction <= 1.0:
            raise ValueError(f"traffic fraction must be in 0.0..1.0, got {fraction}")
        self._weights[version] = fraction
        self._tel.emit("canary.traffic_shifted", version=version, fraction=fraction)

    def traffic_weights(self) -> dict[str, float]:
        """Current split (test/inspection helper — not part of the Cloud port)."""
        return dict(self._weights)

    def observe(self, version: str, latency_seconds: float, *, error: bool = False) -> None:
        """Record one served request (test/load-gen helper, not on the port).

        This is the seam the load generator writes through, so ``live_metrics``
        summarises real observations rather than numbers a test made up.
        """
        self._observations.setdefault(version, []).append(
            (self._clock(), latency_seconds, error)
        )

    def live_metrics(self, version: str, window_s: float) -> dict[str, float]:
        cutoff = self._clock() - window_s
        recent = [(lat, err) for at, lat, err in self._observations.get(version, [])
                  if at >= cutoff]
        return summarise([lat for lat, _ in recent],
                         errors=sum(1 for _, err in recent if err)).as_metrics()

    def promote(self, version: str) -> DeployRecord:
        # Deliberately does NOT raise (see Cloud.promote): the human gate is the
        # observed PR merge, checked by the only caller. Raising here again
        # would just restore the state where promotion can never happen at all.
        self._live = version
        self._weights[version] = 1.0
        record = DeployRecord(version=version, slot="blue", live=True)
        self._records.append(record)
        self._tel.emit("canary.promoted", version=version, slot="blue")
        return record

    def rollback(self, version: str) -> None:
        self._weights[version] = 0.0
        self._tel.emit("canary.rolledback", version=version)

    def live_version(self) -> str | None:
        return self._live


# --- Sensor (OMNI-31) -----------------------------------------------------------


def _aware(moment: datetime.datetime, where: str) -> datetime.datetime:
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise ValueError(f"{where}: {moment.isoformat()!r} has no timezone; a window "
                         "over readings needs one, as the readings do")
    return moment


class SimSensor:
    """Replays a canned trace of readings. Deterministic, no network: the default.

    The simulated half of the Sensor port. What it holds is given to it, so it
    is as good as that trace and no better: simulation is for refutation, real
    data is for acceptance (docs/OMNITRACK_VISION.md, D4). A generated scenario
    (OMNI-34, :func:`sis.scenarios.sensor`) is replayed through it like any
    other trace, its stated absences included.
    """

    def __init__(self, readings: Iterable[Reading] = (), absent: Iterable[Absent] = ()) -> None:
        self._readings = tuple(readings)
        self._absent = tuple(absent)

    @classmethod
    def from_records(cls, records: Iterable[Mapping[str, Any]]) -> SimSensor:
        """From plain records (:meth:`Reading.as_record`), e.g. a JSON trace."""
        return cls(Reading.from_record(record, where=f"trace record {index}")
                   for index, record in enumerate(records))

    def read(
        self, start: datetime.datetime, end: datetime.datetime, *, by: TimeAxis,
    ) -> list[Reading]:
        start, end = _aware(start, "SimSensor.read start"), _aware(end, "SimSensor.read end")
        other = TimeAxis.EVENT if by is TimeAxis.KNOWN else TimeAxis.KNOWN
        return sorted(
            (reading for reading in self._readings if start <= reading.at(by) < end),
            key=lambda reading: (reading.at(by), reading.at(other),
                                 reading.source, reading.series))

    def absent(
        self, start: datetime.datetime, end: datetime.datetime, *, by: TimeAxis,
    ) -> list[Absent]:
        """The periods the trace states no value for, ordered as :meth:`read` orders
        readings: the same answer ``EIASensor.absent`` gives for a capture."""
        start, end = _aware(start, "SimSensor.absent start"), _aware(end, "SimSensor.absent end")

        def at(item: Absent, axis: TimeAxis) -> datetime.datetime:
            return item.known_at if axis is TimeAxis.KNOWN else item.event_time

        other = TimeAxis.EVENT if by is TimeAxis.KNOWN else TimeAxis.KNOWN
        return sorted((item for item in self._absent if start <= at(item, by) < end),
                      key=lambda item: (at(item, by), at(item, other), item.source, item.series))


def replay(
    sensor: Sensor, clock: ReplayClock, start: datetime.datetime, end: datetime.datetime,
    *, by: TimeAxis,
) -> Iterator[Reading]:
    """Yield a window's readings in *by*'s order, moving *clock* to each one first.

    Event time comes from the trace, not from the machine: whoever consumes a
    reading sees ``clock.now()`` at that reading's time. The axis is named here
    so that it is always a decision; the one OMNI-35 made for a model is
    ``TimeAxis.KNOWN``, and series of different cadence are not merged onto a
    grid. What a model may see at a moment, revisions and withdrawals resolved,
    is :func:`sis.replay.as_of`.
    """
    for reading in sensor.read(start, end, by=by):
        clock.advance_to(reading.at(by))
        yield reading


def make_sensor(backend: str | None = None) -> Sensor:
    """The sensor ``sensor.backend`` names: the simulated one unless told otherwise.

    Built by whoever starts a consumer and passed to it as an argument. Not
    looked up from inside an actor, which keeps the environment it was created
    with (the ``SIS_CONTRACT`` trap).
    """
    chosen = backend if backend is not None else str(config.get("sensor.backend"))
    if chosen == "sim":
        return SimSensor()
    if chosen == "real":
        # EIA's data as captured (OMNI-33). Imported here: the real adapters'
        # module is not needed for the simulated default.
        from sis.adapters_real import EIASensor

        return EIASensor()
    raise ValueError(f"sensor.backend={chosen!r} is not a sensor backend (sim, real)")



class RecordedWeb:
    """The web as recorded: canned searches and pages (OMNI-323).

    *searches* maps a query to its hits, *pages* a URL to its text. A query or
    URL that was not recorded finds nothing or is refused, so a replay never
    reaches the network. Each search costs *search_cost_usd*.
    """

    def __init__(self, searches: Mapping[str, Sequence[SearchHit]] | None = None,
                 pages: Mapping[str, str] | None = None, *,
                 search_cost_usd: float = 0.0) -> None:
        self._searches = {k: tuple(v) for k, v in (searches or {}).items()}
        self._pages = dict(pages or {})
        self._cost = search_cost_usd
        self.queries: list[str] = []
        self.fetched: list[str] = []

    def search(self, query: str, *, limit: int) -> SearchResult:
        self.queries.append(query)
        return SearchResult(self._searches.get(query, ())[:limit], self._cost)

    def fetch(self, url: str) -> WebPage:
        self.fetched.append(url)
        if url not in self._pages:
            raise PageRefused(f"{url}: not recorded")
        return WebPage(url=url, text=self._pages[url])


class InMemoryProposalTracker:
    """A stand-in for the Jira project that takes sensor proposals (OMNI-323)."""

    def __init__(self) -> None:
        self.filed: list[tuple[str, Proposal, str, tuple[str, ...]]] = []
        self.comments: dict[str, list[str]] = {}
        self._ids = itertools.count(1)

    def proposals(self, project: str, label: str) -> list[Proposal]:
        return [p for proj, p, _, labels in self.filed if proj == project and label in labels]

    def file_proposal(self, project: str, summary: str, body: str, *,
                      labels: Sequence[str], source_ids: Sequence[str]) -> Proposal:
        proposal = Proposal(key=f"{project}-{next(self._ids)}", summary=summary,
                            source_ids=tuple(source_ids))
        self.filed.append((project, proposal, body, tuple(labels)))
        return proposal

    def comment(self, key: str, body: str) -> None:
        self.comments.setdefault(key, []).append(body)

    def body(self, key: str) -> str:
        return next(b for _, p, b, _ in self.filed if p.key == key)
