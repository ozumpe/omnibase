"""The optional agent merge of a verified feature into develop (OMNI-132).

Off by default: ``policy.feature_promotion`` is ``human`` and every adapter
refuses, so "the loop never merges" holds unless the host turns it on. On,
it merges only one of the loop's own feature PRs, only into the configured
develop base, only the head its review approved, and never into main.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from sis import config, operator, policy, promotion
from sis.adapters import InMemoryTelemetry, InMemoryVersionControl
from sis.adapters_real import GitHubVersionControl
from sis.ports import RequiresHumanApproval
from sis.settings import GitHubSettings

TARGET = "runtime/target.py"
SOURCE = "def f():\n    return 1\n"
SHA = promotion.content_sha256(SOURCE)


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "ai")


def _vcs(*, default_base: str = "develop", branch_base: str = "develop",
         branch: str = "feature/story-9", source: str = SOURCE
         ) -> tuple[InMemoryVersionControl, str]:
    vcs = InMemoryVersionControl(InMemoryTelemetry(), default_base=default_base)
    vcs.create_branch(branch, base=branch_base)
    vcs.write_file(branch, TARGET, source, "step 1")
    pr = vcs.open_pr(branch, "feature", artifact=source, path=TARGET)
    return vcs, pr.id


def _verified(**over: Any) -> dict[str, Any]:
    return {"status": "verified_awaiting_human_merge", "pr_id": "PR-3",
            "review_approved": True, "head_sha256": SHA, "target_path": TARGET, **over}


# --- the switch ---------------------------------------------------------------


def test_the_default_is_a_human() -> None:
    assert config.key_for(promotion.SETTING).default == "human"
    assert promotion.setting() == "human"


def test_the_switch_is_forbidden_and_not_editable_in_the_operator_ui() -> None:
    key = config.key_for(promotion.SETTING)
    assert key.tier is config.ConfigTier.FORBIDDEN
    with pytest.raises(operator.EditRefused):
        operator.check_editable(key, approval=operator.Approval.human("turn it on"))


def test_config_yml_cannot_turn_it_on(tmp_path: Path) -> None:
    # Only the host's env var or CLI flag may: a committed file, or the loop,
    # never chooses it.
    path = tmp_path / "config.yml"
    with pytest.raises(ValueError, match="SIS_FEATURE_PROMOTION"):
        config.load_text("policy:\n  forbidden_feature_promotion: ai\n", path)
    assert config.load_text("policy:\n  forbidden_feature_promotion: human\n",
                            path)[promotion.SETTING] == "human"


def test_the_env_var_turns_it_on(ai: None) -> None:
    assert promotion.setting() == "ai"


def test_a_typo_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_FEATURE_PROMOTION", "AI")
    with pytest.raises(ValueError, match="not one of"):
        promotion.setting()


def test_the_module_is_a_guardrail() -> None:
    assert policy.classify("sis/promotion.py") is policy.ChangeTier.FORBIDDEN


# --- which cycles are due (pure) -------------------------------------------


def test_due_only_with_ai_for_a_verified_reviewed_pr() -> None:
    assert promotion.due("ai", _verified()) == "PR-3"
    assert promotion.due("human", _verified()) is None
    for status in ("qa_rejected", "canary_rejected", "feature_step", "inconclusive"):
        assert promotion.due("ai", _verified(status=status)) is None
    assert promotion.due("ai", _verified(review_approved=False)) is None
    assert promotion.due("ai", _verified(pr_id=None)) is None
    assert promotion.due("ai", _verified(head_sha256=None)) is None


# --- the in-memory adapter ------------------------------------------------------


def test_by_default_nothing_merges() -> None:
    vcs, pr_id = _vcs()
    with pytest.raises(RequiresHumanApproval, match="'human'"):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)
    assert vcs.get_pr(pr_id, path=None).merged is False


def test_with_ai_a_reviewed_feature_merges_into_develop(ai: None) -> None:
    vcs, pr_id = _vcs()
    merged = vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)
    assert merged.merged and merged.closed
    assert vcs.get_pr(pr_id, path=None).merged
    assert [e["by"] for e in vcs._tel.events() if e["event"] == "pr.merged"] == ["ai"]


@pytest.mark.parametrize("default_base,branch_base", [
    ("main", "main"),        # the local run's base: never
    ("develop", "main"),     # a PR aimed at main
    ("master", "master"),
    ("develop", "release"),  # not the configured base
])
def test_never_main_nor_another_base(ai: None, default_base: str, branch_base: str) -> None:
    vcs, pr_id = _vcs(default_base=default_base, branch_base=branch_base)
    with pytest.raises(RequiresHumanApproval):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)
    assert vcs.get_pr(pr_id, path=None).merged is False


def test_merge_pr_still_raises_with_ai(ai: None) -> None:
    vcs, pr_id = _vcs()
    with pytest.raises(RequiresHumanApproval):
        vcs.merge_pr(pr_id)


def test_not_a_loop_branch(ai: None) -> None:
    vcs, pr_id = _vcs(branch="docs/readme")
    with pytest.raises(RequiresHumanApproval, match="docs/readme"):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)


def test_a_head_other_than_the_reviewed_one(ai: None) -> None:
    vcs, pr_id = _vcs(source=SOURCE + "# pushed later\n")
    with pytest.raises(RequiresHumanApproval, match="not the version the review approved"):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)


def test_a_pr_that_changes_another_file(ai: None) -> None:
    vcs, pr_id = _vcs()
    vcs.write_file("feature/story-9", "sis/policy.py", "x", "sneak")
    with pytest.raises(RequiresHumanApproval, match="sis/policy.py"):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)


def test_a_decided_pr(ai: None) -> None:
    vcs, pr_id = _vcs()
    vcs.simulate_human_close(pr_id)
    with pytest.raises(RequiresHumanApproval, match="no longer open"):
        vcs.merge_feature_pr(pr_id, path=TARGET, sha256=SHA)


@pytest.mark.parametrize("bad_path", ["sis/policy.py", "sis/org.py", "specs/sort.py"])
def test_non_soft_target_is_refused(ai: None, bad_path: str) -> None:
    # OMNI-277: require_ai_merge enforces SOFT tier even if changed == [path]
    # and the head SHA matches.
    vcs = InMemoryVersionControl(InMemoryTelemetry(), default_base="develop")
    vcs.create_branch("feature/story-9", base="develop")
    vcs.write_file("feature/story-9", bad_path, SOURCE, "sneak")
    pr = vcs.open_pr("feature/story-9", "feature", artifact=SOURCE, path=bad_path)
    with pytest.raises(RequiresHumanApproval, match="not soft"):
        vcs.merge_feature_pr(pr.id, path=bad_path, sha256=SHA)
    assert vcs.get_pr(pr.id, path=None).merged is False


# --- the GitHub adapter -----------------------------------------------------------


class _Resp:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload, self.status_code = payload, status_code

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _GitHub:
    def __init__(self, *, base: str = "develop", branch: str = "feature/story-9",
                 files: tuple[str, ...] = (TARGET,),
                 file_entries: list[dict[str, Any]] | None = None,
                 head_repo: str = "o/r", source: str = SOURCE) -> None:
        self.base, self.branch, self.files = base, branch, files
        self.file_entries = file_entries
        self.head_repo, self.source = head_repo, source
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, url: str, params: Any = None) -> _Resp:
        self.calls.append(("GET", url, params))
        if url.endswith("/pulls/7"):
            return _Resp({"number": 7, "title": "feature", "state": "open", "merged": False,
                          "base": {"ref": self.base},
                          "head": {"ref": self.branch, "sha": "abc123",
                                   "repo": {"full_name": self.head_repo}}})
        if url.endswith("/pulls/7/files"):
            if self.file_entries is not None:
                return _Resp(self.file_entries)
            return _Resp([{"filename": f} for f in self.files])
        if "/contents/" in url:
            assert params == {"ref": "abc123"}, "read at the head commit, not the branch"
            return _Resp({"content": base64.b64encode(self.source.encode()).decode()})
        return _Resp({}, status_code=404)

    def put(self, url: str, json: Any = None) -> _Resp:
        self.calls.append(("PUT", url, json))
        return _Resp({"merged": True})


def _github(default_base: str = "develop", **kw: Any) -> tuple[GitHubVersionControl, _GitHub]:
    gh = object.__new__(GitHubVersionControl)  # bypass __init__ (builds a session)
    gh._s = GitHubSettings(token="tok", owner="o", repo="r", default_base=default_base)
    gh._tel = InMemoryTelemetry()
    http = _GitHub(**kw)
    gh._http = http  # type: ignore[assignment]
    return gh, http


def _puts(http: _GitHub) -> list[tuple[str, str, Any]]:
    return [c for c in http.calls if c[0] == "PUT"]


def test_github_by_default_reads_but_never_merges() -> None:
    gh, http = _github()
    with pytest.raises(RequiresHumanApproval):
        gh.merge_feature_pr("7", path=TARGET, sha256=SHA)
    assert not _puts(http)


def test_github_merges_pinned_to_the_reviewed_head(ai: None) -> None:
    gh, http = _github()
    assert gh.merge_feature_pr("7", path=TARGET, sha256=SHA).merged
    [(_, url, body)] = _puts(http)
    assert url.endswith("/repos/o/r/pulls/7/merge")
    assert body["sha"] == "abc123"


@pytest.mark.parametrize("default_base,kw", [
    ("main", {"base": "main"}),
    ("develop", {"base": "main"}),
    ("develop", {"files": (TARGET, ".github/workflows/ci.yml")}),
    ("develop", {"head_repo": "someone/fork"}),
    ("develop", {"branch": "hotfix/x"}),
    ("develop", {"source": "changed after review"}),
    # OMNI-277: renaming a guardrail file onto TARGET must never slip past changed == [path].
    ("develop", {"file_entries": [
        {"filename": TARGET, "previous_filename": "sis/policy.py", "status": "renamed"},
    ]}),
    ("develop", {"file_entries": [{"filename": TARGET, "status": "removed"}]}),
])
def test_github_refuses(ai: None, default_base: str, kw: dict[str, Any]) -> None:
    gh, http = _github(default_base, **kw)
    with pytest.raises(RequiresHumanApproval):
        gh.merge_feature_pr("7", path=TARGET, sha256=SHA)
    assert not _puts(http)


def test_github_refuses_when_the_head_moves_while_its_files_are_read(ai: None) -> None:
    # OMNI-280: the file list is not pinned to a commit; the head is read
    # again after it, and a head that moved is refused before any merge.
    gh, http = _github()
    heads = iter(["abc123", "def456"])
    get = http.get

    def moving(url: str, params: Any = None) -> _Resp:
        response = get(url, params)
        if url.endswith("/pulls/7"):
            payload = dict(response.json())
            payload["head"] = {**payload["head"], "sha": next(heads, "def456")}
            return _Resp(payload)
        return response

    http.get = moving  # type: ignore[method-assign]
    with pytest.raises(RequiresHumanApproval, match="moved"):
        gh.merge_feature_pr("7", path=TARGET, sha256=SHA)
    assert not _puts(http)


def test_github_refuses_when_the_base_changes_while_its_files_are_read(ai: None) -> None:
    # OMNI-280: retargeting the base branch (e.g. develop -> main) leaves head.sha
    # unchanged, so the second PR read must also verify base.ref.
    gh, http = _github()
    bases = iter(["develop", "main"])
    get = http.get

    def retargeting(url: str, params: Any = None) -> _Resp:
        response = get(url, params)
        if url.endswith("/pulls/7"):
            payload = dict(response.json())
            payload["base"] = {"ref": next(bases, "main")}
            return _Resp(payload)
        return response

    http.get = retargeting  # type: ignore[method-assign]
    with pytest.raises(RequiresHumanApproval, match="base changed"):
        gh.merge_feature_pr("7", path=TARGET, sha256=SHA)
    assert not _puts(http)


@pytest.mark.parametrize("status", ["qa_rejected", "canary_rejected"])
def test_rejected_self_reviewed_cycle_does_not_emit_agent_merge_refusal(
    ai: None, tmp_path: Path, status: str, capsys: pytest.CaptureFixture[str],
) -> None:
    # OMNI-280: merge_by_agent must return None for non-VERIFIED cycles even if
    # proposer_model == review_model and pr_id is present.
    from sis import episodic, org

    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    rejected = _verified(status=status, proposer_model="m-1", review_model="m-1")
    assert org.merge_by_agent({}, store, rejected) is None
    assert capsys.readouterr().out == ""


def test_step_model_provenance_survives_branch_recovery_and_blocks_multi_step_self_review() -> None:
    # OMNI-291 (H19):
    # 1. step_message + parse_step + resumable_feature preserve authoring model(s),
    #    and legacy commits without Sis-Model mark proposer_model_unknown=True.
    from sis import feature
    from sis.ports import BranchState

    plan = {"spec_id": "SPEC-1", "epic_id": "EPIC-1", "feature_story_id": "STORY-1"}
    m1 = feature.step_message("sort", plan, 1, 0.10, 0.08, model="claude-opus-4-8")
    m2 = feature.step_message("sort", plan, 2, 0.08, 0.06, model="gemini-2.5-pro")
    recovered = feature.resumable_feature(
        "sort", [BranchState(name="feature/story-1", behind_by=0, messages=(m1, m2))])
    assert recovered is not None
    models, unknown = feature.step_models(recovered["feature"])
    assert models == ("claude-opus-4-8", "gemini-2.5-pro") and not unknown

    # Either step's model reviewing the PR counts as self-reviewed; a third model does not.
    assert promotion.self_reviewed(
        _verified(proposer_models=models, review_model="claude-opus-4-8"))
    assert promotion.self_reviewed(
        _verified(proposer_models=models, review_model="gemini-2.5-pro"))
    assert not promotion.self_reviewed(
        _verified(proposer_models=models, review_model="claude-fable-5-1"))

    # A legacy commit with no Sis-Model trailer fails closed when an LLM reviewer is used.
    legacy = "\n".join(line for line in m1.splitlines() if not line.startswith("Sis-Model:"))
    legacy_rec = feature.resumable_feature(
        "sort", [BranchState(name="feature/story-1", behind_by=0, messages=(legacy,))])
    assert legacy_rec is not None
    leg_models, leg_unknown = feature.step_models(legacy_rec["feature"])
    assert leg_models == () and leg_unknown is True
    assert promotion.self_reviewed(
        _verified(proposer_models=leg_models, proposer_model_unknown=True,
                  review_model="claude-opus-4-8"))
    assert promotion.due(
        "ai", _verified(proposer_models=leg_models, proposer_model_unknown=True,
                        review_model="claude-opus-4-8")) is None

