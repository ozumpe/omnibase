"""Rolling one modelled actor back to its previous merged version (OMNI-359).

Two actors over one version-control system that keeps a base branch. The real
Workspace, SelfModel, DevOps and SWE classes run in this process, so a restart
is a new set of them over the same repository and the same log.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("ray")

from sis import (  # noqa: E402
    actor_log,
    admin,
    episodic,
    error_series,
    feature,
    gauntlet,
    holdout,
    org,
    proposer,
    roles,
    rollback,
    site_export,
    verdict,
)
from sis.adapters import InMemoryTelemetry, InMemoryVersionControl  # noqa: E402
from sis.contract import REGISTERED_CONTRACTS  # noqa: E402
from sis.modelled_actors import ModelledActor  # noqa: E402
from sis.ports import PullRequest  # noqa: E402
from sis.self_model import SelfModel  # noqa: E402
from sis.workspace import Workspace  # noqa: E402

A, B = "ca_price_wholesale", "ca_price_wholesale_dist"
SPEC = {c.name: c for c in REGISTERED_CONTRACTS}
WHY = "worse than the version before it on live weeks"


class Repo(InMemoryVersionControl):
    """The in-memory adapter with a base branch: a merge lands on it."""

    keeps_base_branch = True

    def live_target_source(self, path: str) -> str:
        return next((text for pr_id in reversed(self._merged)
                     if (text := self._files.get((f"merge-{pr_id}", path)))), "")


def _handle(obj: Any) -> Any:
    class _Handle:
        def __getattr__(self, name: str) -> Any:
            return types.SimpleNamespace(remote=getattr(obj, name))
    return _Handle()


def _source(contract: str, n: int) -> str:
    return f'"""{contract}, version {n}."""\nVERSION = {n}\n'


def _sha(contract: str, n: int) -> str:
    return rollback.sha_of(_source(contract, n))


class Engine:
    def __init__(self, tmp_path: Path) -> None:
        self.vcs = Repo(InMemoryTelemetry())
        self.store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
        self.boot()

    def boot(self) -> None:
        """A new process: only the repository and the log are kept."""
        self.ws = Workspace.__ray_actor_class__()  # type: ignore[attr-defined]
        self.ws.vcs = self.vcs
        self.sm = SelfModel.__ray_actor_class__()  # type: ignore[attr-defined]
        for spec in REGISTERED_CONTRACTS:
            self.sm.register_contract(spec)
        self.devops = object.__new__(roles.DevOps.__ray_actor_class__)  # type: ignore[attr-defined]
        self.swe = object.__new__(roles.SWE.__ray_actor_class__)  # type: ignore[attr-defined]
        for role in (self.devops, self.swe):
            role._ws, role._sm = _handle(self.ws), _handle(self.sm)
        self.devops._serve_clouds, self.devops._pr_backend = {}, {}
        self.handles = {"Workspace": _handle(self.ws), "SelfModel": _handle(self.sm),
                        "DevOps": _handle(self.devops)}

    def open(self, contract: str, n: int) -> str:
        """A cycle's verified PR, held as the loop holds it."""
        branch = self.vcs.create_branch(f"feature/{contract}-{n}", base="develop").name
        pr = self.vcs.open_pr(branch, f"Build {contract}: 1 step (T-{n})",
                              artifact=_source(contract, n), path=SPEC[contract].target_path)
        self.sm.set_pr_contract(pr.id, contract)
        self.devops.canary(pr.id, None)
        return pr.id

    def observe(self, pr_id: str) -> dict[str, Any]:
        seen = dict(self.devops.observe_merge(pr_id))
        org.record_decision(self.store, seen)
        return seen

    def merge(self, contract: str, n: int) -> str:
        pr_id = self.open(contract, n)
        self.vcs.simulate_human_merge(pr_id)
        self.observe(pr_id)
        return pr_id

    def ask(self, contract: str = A) -> tuple[PullRequest, rollback.Rollback]:
        return org.request_rollback(self.vcs, self.store, SPEC[contract], operator="local:op",
                                    reason=WHY, base="develop", repo="o/r")

    def live(self, contract: str) -> str:
        return rollback.sha_of(self.vcs.live_target_source(SPEC[contract].target_path))

    def rollbacks(self) -> list[episodic.EpisodicEvent]:
        return [e for e in self.store.events() if e.outcome == rollback.OUTCOME]

    def earlier(self) -> list[dict[str, Any]]:
        return org._earlier_rejections(self.store)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Engine:
    monkeypatch.setattr(roles.ray, "get", lambda value: value)
    monkeypatch.setattr(holdout, "history_events", lambda history_dir=None: [])
    return Engine(tmp_path)


def _two_versions(engine: Engine) -> None:
    for contract in (A, B):
        for n in (1, 2):
            engine.merge(contract, n)


def _state(engine: Engine, contract: str) -> dict[str, Any]:
    """Everything the ticket says a rollback of the other actor may not change."""
    actor = ModelledActor(name=contract, target="t", unit="u", contracts=(contract,),
                          live=contract)
    path = SPEC[contract].target_path
    return {
        "file": engine.vcs.live_target_source(path),
        "slot": engine.sm.deployment(contract),
        "live_version": engine.ws.live_version(contract),
        "scored": error_series.live_predictor(contract, merged=engine.vcs.live_target_source),
        "account": actor_log.accounts(engine.store.events(), [actor], {contract: 1}),
        "share": actor.share,
        "open": [(pr.id, pr.branch, engine.vcs.get_pr(pr.id, path=path).artifact)
                 for pr in engine.vcs.open_prs()
                 if feature.contract_from_title(pr.title, SPEC) == contract],
        "refused": [e for e in engine.earlier() if e["contract"] == contract],
    }


# --- the milestone: one actor goes back, the other carries on -----------------


@pytest.mark.parametrize("restarted", [False, True])
def test_rolling_a_back_changes_nothing_of_b(engine: Engine, restarted: bool) -> None:
    _two_versions(engine)
    waiting = engine.open(B, 3)
    before = _state(engine, B)

    pr, asked = engine.ask()
    assert (asked.taken_back, asked.restored) == (_sha(A, 2), _sha(A, 1))
    assert engine.live(A) == _sha(A, 2), "asking changes nothing"
    assert _state(engine, B) == before

    if restarted:
        engine.boot()
        engine.devops.adopt_pending(waiting, f"feature/{B}-3@{waiting}", B)
        before = _state(engine, B)       # a restart forgets what was live, as it always has
        assert org.restore_pending_pr(engine.handles, engine.store, repo="o/r")
    else:
        engine.devops.adopt_pending(pr.id, f"{pr.branch}@{pr.id}", A)
    assert engine.sm.deployment(A)["pending_pr"] == pr.id, "it holds A's cycles like any PR"
    assert _state(engine, B) == before

    engine.vcs.simulate_human_merge(pr.id)
    seen = engine.observe(pr.id)
    assert seen["promoted"] is True
    assert engine.live(A) == _sha(A, 1)
    assert engine.sm.deployment(A)["live_version"] == f"{pr.branch}@{pr.id}"
    assert engine.ws.live_version(A) == f"{pr.branch}@{pr.id}"
    assert engine.sm.deployment(A)["pending_pr"] is None
    assert error_series.live_predictor(
        A, merged=engine.vcs.live_target_source).version == _sha(A, 1)
    assert _state(engine, B) == before


def test_the_pr_touches_the_contracts_one_file(engine: Engine) -> None:
    _two_versions(engine)
    pr, asked = engine.ask()
    held = engine.vcs.get_pr(pr.id, path=SPEC[A].target_path)
    assert held.artifact == _source(A, 1)
    assert pr.path == SPEC[A].target_path
    assert feature.contract_from_title(pr.title, SPEC) == A
    assert WHY in pr.body and "local:op" in pr.body
    assert rollback.read(pr) == asked


def test_the_log_says_who_why_and_both_versions_at_no_cost_or_judgement(engine: Engine) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    engine.devops.adopt_pending(pr.id, f"{pr.branch}@{pr.id}", A)
    org.settle_rollbacks(engine.handles, engine.store)
    (event,) = engine.rollbacks()
    assert (event.contract, event.pr_id, event.candidate_sha, event.baseline_sha) == (
        A, pr.id, _sha(A, 1), _sha(A, 2))
    assert (event.operator, event.operator_reason) == ("local:op", WHY)
    assert event.cost_usd == 0 and event.reject_reason is None
    assert not holdout.judged_holdout(event)
    # The public page counts weeks as live from the rollback on.
    assert site_export.merged_at([{"ts": event.ts, "contract": A, "outcome": event.outcome}],
                                 A) == event.ts


# --- nothing is lost between the request and the merge --------------------------


def test_merged_while_nothing_ran_is_found_on_the_next_start(engine: Engine) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    engine.boot()
    line = org.restore_pending_pr(engine.handles, engine.store, repo="o/r")
    assert line and "was merged since the last run" in line
    assert engine.sm.deployment(A)["live_version"] == f"{pr.branch}@{pr.id}"
    assert org.settle_rollbacks(engine.handles, engine.store) is None, "recorded once"
    assert len(engine.rollbacks()) == 1


def test_a_box_that_never_heard_of_it_finds_it_in_version_control(
        engine: Engine, tmp_path: Path) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    engine.store = episodic.JsonlEpisodicStore(tmp_path / "another-box.jsonl")
    engine.boot()
    line = org.settle_rollbacks(engine.handles, engine.store)
    assert line and _sha(A, 2) in line and _sha(A, 1) in line
    assert engine.sm.deployment(A)["live_version"] == f"{pr.branch}@{pr.id}"
    (event,) = engine.rollbacks()
    assert (event.operator, event.operator_reason) == ("local:op", WHY)
    assert org.settle_rollbacks(engine.handles, engine.store) is None
    assert len(engine.rollbacks()) == 1


def test_an_older_rollback_is_recorded_but_not_shown_as_live(
        engine: Engine, tmp_path: Path) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    engine.merge(A, 3)
    engine.store = episodic.JsonlEpisodicStore(tmp_path / "another-box.jsonl")
    engine.boot()
    engine.sm.set_feature(A, feature.new_feature("feature/t-9", "T-9"))
    org.settle_rollbacks(engine.handles, engine.store)
    assert engine.sm.deployment(A)["live_version"] is None
    assert engine.sm.feature(A) is not None, "started from version 3, which stands"
    assert [e.baseline_sha for e in engine.rollbacks()] == [_sha(A, 2)]


def test_version_control_that_cannot_be_read_stops_nothing(
        engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine.vcs, "landed_prs", lambda: 1 / 0)
    line = org.settle_rollbacks(engine.handles, engine.store)
    assert line and "WARNING" in line


def test_a_closed_request_changes_nothing(engine: Engine) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.devops.adopt_pending(pr.id, f"{pr.branch}@{pr.id}", A)
    engine.vcs.simulate_human_close(pr.id)
    assert engine.observe(pr.id)["released"] is True
    assert engine.live(A) == _sha(A, 2) and engine.rollbacks() == []
    assert rollback.taken_back(engine.store.events()) == []
    again, _ = engine.ask()                       # and it can be asked for again
    assert again.id != pr.id


# --- what is refused --------------------------------------------------------------


def test_refused_without_an_earlier_merged_version(engine: Engine) -> None:
    with pytest.raises(rollback.Refused, match="nothing is merged"):
        engine.ask()
    engine.merge(A, 1)
    engine.merge(B, 1)
    with pytest.raises(rollback.Refused, match="no earlier merged version"):
        engine.ask()
    assert engine.vcs.open_prs() == []


def test_refused_while_the_contracts_pr_is_open_and_not_for_anothers(engine: Engine) -> None:
    _two_versions(engine)
    engine.open(B, 3)
    mine = engine.open(A, 3)
    with pytest.raises(rollback.Refused, match=f"PR {mine} .* still open"):
        engine.ask()
    engine.vcs.close_pr(mine, comment="declined")
    pr, _ = engine.ask()
    with pytest.raises(rollback.Refused, match=f"PR {pr.id} .* still open"):
        engine.ask()


def test_a_second_rollback_goes_further_back_never_forward(engine: Engine) -> None:
    for n in (1, 2, 3):
        engine.merge(A, n)
    for restored in (2, 1):
        pr, asked = engine.ask()
        assert asked.restored == _sha(A, restored)
        engine.vcs.simulate_human_merge(pr.id)
        engine.devops.adopt_pending(pr.id, f"{pr.branch}@{pr.id}", A)
    with pytest.raises(rollback.Refused, match="no earlier merged version"):
        engine.ask()


@pytest.mark.parametrize(("contract", "reason", "says"), [
    ("nope", WHY, "needs --contract"), (A, "bad", "needs --reason"),
    (A, WHY, "needs the real GitHub adapter")])
def test_the_command_refuses_before_it_asks_anyone(
        contract: str, reason: str, says: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert admin.main(["rollback", "--contract", contract, "--reason", reason]) == 1
    assert says in capsys.readouterr().err


def test_the_command_opens_the_pr_and_is_audited(
        engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    from sis import adapters_real, settings

    _two_versions(engine)
    monkeypatch.setattr(org, "durable_vcs", lambda: "o/r")
    monkeypatch.setattr(settings, "cached_settings", lambda: types.SimpleNamespace(
        github=types.SimpleNamespace(default_base="develop")))
    monkeypatch.setattr(adapters_real, "GitHubVersionControl", lambda *_: engine.vcs)
    monkeypatch.setattr(episodic, "get_episodic_store", lambda: engine.store)
    monkeypatch.setattr(admin, "OPERATOR_AUDIT_JSONL", tmp_path / "audit.jsonl")
    assert admin.main(["rollback", "--contract", A, "--reason", WHY]) == 0
    (pr,) = engine.vcs.open_prs()
    assert f"PR {pr.id} on o/r" in capsys.readouterr().out
    audit = (tmp_path / "audit.jsonl").read_text()
    assert WHY in audit and _sha(A, 1) in audit and _sha(A, 2) in audit
    assert [r["pr_id"] for r in org.remembered_prs(engine.store)] == [pr.id]


# --- the next retrain ---------------------------------------------------------------


def _rolled_back(engine: Engine) -> None:
    _two_versions(engine)
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    org.settle_rollbacks(engine.handles, engine.store)


def _retrain(engine: Engine, monkeypatch: pytest.MonkeyPatch, candidate: str,
             contract: str = A) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One retrain that proposes *candidate*; its result, and what the gauntlet was asked."""
    judged: list[dict[str, Any]] = []

    def validate(source: str, *args: Any, **kwargs: Any) -> gauntlet.Result:
        judged.append({"source": source, **kwargs})
        if "incumbent_source" not in kwargs:      # the merged module, judged as it stands
            return gauntlet.Result(passed=True, reason="ok")
        no = verdict.Verdict.of("backtest", "not better")
        return gauntlet.Result(passed=False, reason=no.detail, verdict=no)

    monkeypatch.setattr(gauntlet, "validate", validate)
    monkeypatch.setattr(proposer, "attempt", lambda **_: proposer.Proposal(candidate, 0.2, "m"))
    story = engine.ws.create_issue(roles.IssueType.STORY, "retrain").id
    result = engine.swe.implement(story, contract, earlier=engine.earlier(), retrain=True)
    return result, [j for j in judged if "incumbent_source" in j]


def test_the_version_taken_back_is_refused_without_a_gate_or_a_judgement(
        engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _rolled_back(engine)
    result, judged = _retrain(engine, monkeypatch, _source(A, 2))
    assert judged == [] and result["passed"] is False
    assert result[verdict.KEY]["gate"] == verdict.TAKEN_BACK
    assert WHY in result["reason"] and result["resubmitted"] is True
    event = episodic.event_from_cycle_result({**result, "status": "rolled_back"})
    assert not holdout.judged_holdout(event)
    engine.store.append(event)
    again, judged = _retrain(engine, monkeypatch, _source(A, 2))
    assert judged == [] and again[verdict.KEY]["gate"] == verdict.TAKEN_BACK


def test_another_proposal_is_compared_with_the_restored_version(
        engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _rolled_back(engine)
    _, judged = _retrain(engine, monkeypatch, _source(A, 3))
    assert [(j["source"], j["incumbent_source"]) for j in judged] == [
        (_source(A, 3), _source(A, 1))]


def test_an_unfinished_feature_built_on_the_taken_back_version_is_dropped(
        engine: Engine) -> None:
    _two_versions(engine)
    for contract in (A, B):
        engine.sm.set_feature(contract, {**feature.new_feature(f"feature/{contract}-9", "T-9"),
                                         "steps": [{"story": "T-9"}]})
        engine.sm.set_plan(contract, {"spec_id": "s"})
    pr, _ = engine.ask()
    engine.vcs.simulate_human_merge(pr.id)
    org.settle_rollbacks(engine.handles, engine.store)
    assert engine.sm.feature(A) is None and engine.sm.plan(A) is None
    assert engine.sm.given_up_branches() == [f"feature/{A}-9"]
    assert engine.sm.feature(B) is not None and engine.sm.plan(B) is not None


def test_a_taken_back_version_is_refused_on_any_baseline_and_never_forgotten() -> None:
    event = episodic.EpisodicEvent(cycle_id="c", ts="t", outcome=rollback.OUTCOME, contract=A,
                                   candidate_sha="1" * 12, baseline_sha="2" * 12)
    known = feature.with_taken_back(feature.new_feature("b", "s"),
                                    rollback.taken_back([event, event]), A)
    assert len(known["rejected"]) == 1
    for n in range(feature.MAX_REJECTED + 5):
        known = feature.with_rejection(known, f"c{n}", "base", verdict.Verdict.of("mypy", "no"))
    assert len(known["rejected"]) == feature.MAX_REJECTED + 1
    found = feature.rejected_before(known, "2" * 12, "any baseline")
    assert found is not None and found.gate == verdict.TAKEN_BACK
    assert feature.with_taken_back(feature.new_feature("b", "s"),
                                   rollback.taken_back([event]), B)["rejected"] == []


# --- what the PR carries -------------------------------------------------------------


def test_a_body_edited_away_loses_only_who_and_why() -> None:
    asked = rollback.Rollback(A, "1" * 12, "2" * 12, "local:op", "because --> of <b>this</b>\nx")
    pr = PullRequest(id="7", branch=rollback.branch(asked), title=rollback.title(asked),
                     body=rollback.body(asked, "p.py", "3"))
    assert pr.body.count("-->") == 1, "a reason cannot close the comment early"
    found = rollback.read(pr)
    assert found is not None and found.operator == "local:op" and "because" in found.reason
    for text in ("", "<!-- sis-rollback {broken} -->", '<!-- sis-rollback {"restored": "x"} -->'):
        found = rollback.read(PullRequest(id="7", branch=pr.branch, title="t", body=text))
        assert found == rollback.Rollback(A, "", "2" * 12, rollback.NOT_RECORDED,
                                          rollback.NOT_RECORDED)
    assert rollback.read(PullRequest(id="8", branch="feature/omni-1", title="t",
                                     body=pr.body)) is None


def test_github_lists_merged_prs_by_merge_time_over_every_page() -> None:
    from sis.adapters_real import GitHubVersionControl
    from sis.settings import GitHubSettings

    def row(n: int, merged_at: str | None) -> dict[str, Any]:
        return {"number": n, "title": f"t{n}", "head": {"ref": f"feature/{n}"}, "body": None,
                "merged_at": merged_at, "merge_commit_sha": f"m{n}"}

    pages = [[row(n, None) for n in range(99)] + [row(200, "2026-12-01T00:00:00Z")],
             [row(201, "2026-12-03T00:00:00Z"), row(202, "2026-12-02T00:00:00Z")]]

    class Http:
        def get(self, url: str, params: Any = None) -> Any:
            assert params["base"] == "develop" and params["state"] == "closed"
            return types.SimpleNamespace(raise_for_status=lambda: None,
                                         json=lambda: pages[params["page"] - 1])

    vcs = object.__new__(GitHubVersionControl)
    vcs._s = GitHubSettings(token="t", owner="o", repo="r", default_base="develop")
    vcs._tel, vcs._http = InMemoryTelemetry(), Http()  # type: ignore[assignment]
    assert [(pr.id, pr.merge_sha, pr.merged, pr.body) for pr in vcs.landed_prs()] == [
        ("201", "m201", True, ""), ("202", "m202", True, ""), ("200", "m200", True, "")]


def test_github_landed_prs_handles_over_1000_closed_prs_and_stops_incrementally() -> None:
    """OMNI-395: >1,000 closed PRs succeed, 304 reuses cache, updates stop on page 1."""
    from sis.adapters_real import GitHubVersionControl
    from sis.settings import GitHubSettings

    def row(n: int, updated_at: str, merged_at: str | None = None) -> dict[str, Any]:
        return {"number": n, "title": f"t{n}", "head": {"ref": f"feature/{n}"}, "body": "",
                "updated_at": updated_at, "merged_at": merged_at, "merge_commit_sha": f"m{n}"}

    # 12 pages = 1,150 closed PRs (past the old 1,000-PR cliff), newest updated_at first.
    all_rows = [
        row(2000 - i, f"2026-12-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
            merged_at=f"2026-12-01T00:00:{i:02d}Z" if i in (0, 500, 1149) else None)
        for i in range(1150)
    ]
    # Reverse updated_at so index 0 is newest (2026-12-01T00:19:09Z -> 00:00:00Z).
    for idx, item in enumerate(all_rows):
        rem = 1149 - idx
        item["updated_at"] = f"2026-12-01T00:{rem // 60:02d}:{rem % 60:02d}Z"
    all_rows[0]["merged_at"] = "2026-12-01T00:19:09Z"
    all_rows[500]["merged_at"] = "2026-12-01T00:10:00Z"
    all_rows[1149]["merged_at"] = "2026-12-01T00:00:00Z"

    calls: list[tuple[int, str | None]] = []
    state = {"etag": '"v1"', "rows": list(all_rows)}

    class Http:
        def get(self, url: str, params: Any = None, headers: Any = None) -> Any:
            assert params["base"] == "develop" and params["state"] == "closed"
            assert params["sort"] == "updated" and params["direction"] == "desc"
            page = int(params["page"])
            inm = (headers or {}).get("If-None-Match")
            calls.append((page, inm))
            if page == 1 and inm == state["etag"]:
                return types.SimpleNamespace(status_code=304, headers={"ETag": state["etag"]},
                                             raise_for_status=lambda: None, json=lambda: [])
            start = (page - 1) * 100
            chunk = state["rows"][start:start + 100]
            return types.SimpleNamespace(status_code=200, headers={"ETag": state["etag"]},
                                         raise_for_status=lambda: None, json=lambda: chunk)

    vcs = GitHubVersionControl(
        GitHubSettings(token="t", owner="o", repo="r", default_base="develop"),
        InMemoryTelemetry(),
    )
    vcs._http = Http()  # type: ignore[assignment]

    # 1. Cold scan crosses all 12 pages (>1,000 PRs) without raising.
    first = vcs.landed_prs()
    assert [pr.id for pr in first] == ["2000", "1500", "851"]
    assert len(calls) == 12

    # 2. Unchanged scan gets 304 on page 1 in a single request.
    calls.clear()
    second = vcs.landed_prs()
    assert [pr.id for pr in second] == ["2000", "1500", "851"]
    assert calls == [(1, '"v1"')]

    # 3. A newly merged PR advances ETag and updated_at: stops after page 1.
    calls.clear()
    state["etag"] = '"v2"'
    state["rows"] = [row(2001, "2026-12-01T00:25:00Z", "2026-12-01T00:25:00Z")] + state["rows"]
    third = vcs.landed_prs()
    assert [pr.id for pr in third] == ["2001", "2000", "1500", "851"]
    assert calls == [(1, '"v1"')]


def test_rerequesting_rollback_after_closing_uses_a_fresh_branch(engine: Engine) -> None:
    """OMNI-396: closing a rollback PR and asking again uses a fresh branch name."""
    _two_versions(engine)
    pr1, asked1 = engine.ask()
    assert rollback.read(pr1) == asked1
    engine.vcs.close_pr(pr1.id, comment="not yet")

    pr2, asked2 = engine.ask()
    assert pr2.branch != pr1.branch
    assert rollback.read(pr2) == asked2

    # Even a 12-hex attempt suffix cannot confuse contract and taken_back parsing.
    suffixed = rollback.branch(asked2, attempt="abcdef012345")
    parsed = rollback.read(PullRequest(id="99", branch=suffixed, title=rollback.title(asked2),
                                       body=rollback.body(asked2, "p.py", "1")))
    assert parsed == asked2
