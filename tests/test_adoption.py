"""Adoption step: pick, stage, record (OMNI-325, story 2)."""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import shutil
from types import SimpleNamespace

import pytest

from sis import (
    adoption,
    contract_author,
    fixture_columns,
    holdout,
    loop,
    policy,
    run_lock,
    sensor_sources,
)
from sis.backtest import private_backtests
from sis.episodic import EpisodicEvent
from sis.fixture_builder import FixtureRefused
from sis.ports import RequiresHumanApproval
from sis.scout import AFTER_THE_FACT, WARNS_AHEAD, Candidate
from sis.sensor_input import SourceRules
from tests.test_fixture_columns import NEW, RULES, column, episode

NAME = "adopt_demo"
WEEKS = ("2024-01-08", "2024-01-15")


def cand(series: str = NEW, *, source: str = "ext", tag: str = WARNS_AHEAD, score: float = 0.5,
         contract: str = NAME, false_alarms: float = 0.1) -> Candidate:
    return Candidate(contract=contract, week="2024-01-08", source=source, series=series,
                     tag=tag, direction=1, false_alarms=false_alarms, score=score,
                     private=False)


def approved(cls: str = sensor_sources.PUBLIC) -> dict[str, sensor_sources.ApprovedSource]:
    return {"ext": sensor_sources.ApprovedSource(
        id="ext", publisher="Ext", hosts=("ext.example",),
        licence_url="https://ext.example/licence", licence_sha256="0" * 64,
        approved_on=datetime.date(2026, 12, 24), approver="you", cls=cls)}


def contract_dir(root: pathlib.Path) -> pathlib.Path:
    """A private-index contract with two held-out weeks under *root*/specs."""
    base = root / "specs" / NAME
    (base / "private" / "backtests").mkdir(parents=True)
    episodes = []
    for day in (8, 15):
        fixture = json.dumps(episode(day), indent=1)
        expect = json.dumps({"schema": 1, "value": day})
        stem = f"private/backtests/2024-01-{day:02d}"
        (base / f"{stem}_fixture.json").write_text(fixture)
        (base / f"{stem}_expect.json").write_text(expect)
        episodes.append({"name": f"2024-01-{day:02d}", "fixture": f"{stem}_fixture.json",
                         "expect": f"{stem}_expect.json",
                         "fixture_sha256": hashlib.sha256(fixture.encode()).hexdigest(),
                         "expect_sha256": hashlib.sha256(expect.encode()).hexdigest()})
    (base / "private.json").write_text(json.dumps({"schema": 1, "episodes": episodes}))
    return base


@pytest.fixture
def staged_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
               ) -> tuple[pathlib.Path, tuple, pathlib.Path]:
    contract_dir(tmp_path)
    monkeypatch.setattr("sis.backtest.PROJECT_ROOT", tmp_path)
    backtests = private_backtests(f"specs/{NAME}/private.json")
    monkeypatch.setattr(adoption, "series_input",
                        lambda contract, source, series, **_: (RULES, column(), []))
    monkeypatch.setattr(adoption, "mode", lambda: adoption.AUTO)
    return tmp_path, backtests, tmp_path / "ledger.jsonl"


def test_pick_prefers_a_warning_then_the_score_and_skips_what_was_tried() -> None:
    later = cand("B", tag=AFTER_THE_FACT, score=0.9)
    ahead = cand("A", score=0.4)
    better = cand("C", score=0.6)
    other = cand("D", source="unapproved", score=0.99)
    pool = [later, ahead, better, other, cand("E", contract="else", score=1.0)]
    assert adoption.pick(pool, contract=NAME, approved={"ext"}) == better
    assert adoption.pick(pool, contract=NAME, approved={"ext"},
                         skip={("ext", "C")}) == ahead
    assert adoption.pick(pool, contract=NAME, approved={"ext"},
                         skip={("ext", "A"), ("ext", "C")}) == later
    assert adoption.pick(pool, contract=NAME, approved=set()) is None


def test_staging_adds_the_column_and_never_writes_specs(staged_env) -> None:
    root, backtests, ledger = staged_env
    before = {p: p.read_bytes() for p in (root / "specs").rglob("*") if p.is_file()}
    staged = adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(),
                            ledger=ledger, staging_dir=root / "staging", root=root)
    assert staged is not None and staged.candidate.series == NEW
    assert {p: p.read_bytes() for p in (root / "specs").rglob("*") if p.is_file()} == before
    assert fixture_columns.LINEAGE_FILE in staged.files
    index = json.loads((staged.directory / "private.json").read_text())
    for e in index["episodes"]:
        text = (staged.directory / e["fixture"]).read_bytes()
        assert hashlib.sha256(text).hexdigest() == e["fixture_sha256"]
    old_digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    lineage = (staged.directory / fixture_columns.LINEAGE_FILE).read_text()
    assert fixture_columns.read_lineage(lineage)[1] == {old_digest}
    [row] = adoption.read_ledger(ledger)
    assert (row.state, row.series, row.digest) == (adoption.STAGED, NEW, staged.digest)
    assert contract_author.load_staged(NAME, staging_dir=root / "staging").digest \
        == staged.digest


def test_promoting_the_staged_change_carries_the_budget(staged_env) -> None:
    root, backtests, ledger = staged_env
    staged = adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(),
                            ledger=ledger, staging_dir=root / "staging", root=root)
    assert staged is not None
    loaded = contract_author.load_staged(NAME, staging_dir=root / "staging")
    contract_author.promote(loaded, approved=True, digest=staged.digest,
                            specs_dir=root / "specs")
    after = private_backtests(f"specs/{NAME}/private.json")
    old = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    carried = holdout.carried_digests(after, lambda p: (root / p).read_bytes())
    assert carried == {old}
    assert holdout.fixture_digest(after, lambda p: (root / p).read_bytes()) != old
    assert adoption.weeks_key(after) == adoption.weeks_key(backtests)


def test_a_rejected_series_is_not_tried_again_on_the_same_weeks(staged_env) -> None:
    root, backtests, ledger = staged_env
    adoption.conclude(NAME, backtests, source="ext", series=NEW, state=adoption.REJECTED,
                      reason="lost to the merged model", ledger=ledger)
    assert adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(),
                          ledger=ledger, staging_dir=root / "staging", root=root) is None
    with pytest.raises(ValueError):
        adoption.conclude(NAME, backtests, source="ext", series=NEW, state=adoption.STAGED,
                          reason="x", ledger=ledger)


def test_a_tampered_private_file_is_refused_before_staging(staged_env) -> None:
    root, backtests, ledger = staged_env
    path = root / backtests[0].fixture
    path.write_text(path.read_text() + " ")
    with pytest.raises(FixtureRefused, match="index"):
        adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(),
                       ledger=ledger, staging_dir=root / "staging", root=root)
    assert adoption.read_ledger(ledger) == []


def test_a_contract_change_with_anything_more_is_refused(staged_env) -> None:
    root, backtests, _ = staged_env
    old = adoption.contract_files(backtests, root=root)
    digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    assert digest is not None
    new = fixture_columns.add_column_to_contract(old, NEW, column(), [], RULES,
                                                 current_digest=digest, weeks=WEEKS,
                                                 private=False)
    for path, bad in ((fixture_columns.LINEAGE_FILE,
                       fixture_columns.lineage_after("f" * 64, weeks=WEEKS)),
                      ("private.json", new["private.json"].replace('"schema": 1',
                                                                   '"schema": 1, "x": 1'))):
        tampered = {**new, path: bad}
        with pytest.raises(FixtureRefused):
            fixture_columns.check_contract_change(old, tampered, NEW, RULES,
                                                  current_digest=digest, weeks=WEEKS,
                                                  private=False)


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/adoption.py") is policy.ChangeTier.FORBIDDEN


# --- story 3: auto_new_approved, settle and revert -----------------------------


def _staged(env, cls: str = sensor_sources.PUBLIC) -> adoption.Staged:
    root, backtests, ledger = env
    staged = adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(cls),
                            ledger=ledger, staging_dir=root / "staging", root=root)
    assert staged is not None
    return staged


def _passed(ledger: pathlib.Path) -> None:
    """A model passed on the staged column, as sis.staged_exam records it."""
    last = adoption.read_ledger(ledger)[-1]
    if last.state == adoption.STAGED:
        adoption.append(ledger, dataclasses.replace(last, state=adoption.PASSED))


def _by_hand(env) -> None:
    """A human promotes the staged column before any model was judged on it."""
    root = env[0]
    loaded = contract_author.load_staged(NAME, staging_dir=root / "staging")
    contract_author.promote(loaded, approved=True, digest=loaded.digest,
                            specs_dir=root / "specs")


def _auto(env, pages: list[tuple[str, str]] | None = None, **kw) -> adoption.Record:
    root, backtests, ledger = env
    _passed(ledger)
    return adoption.auto_promote(
        NAME, backtests, approved=kw.pop("approved", approved()), ledger=ledger,
        staging_dir=root / "staging", root=root,
        page=(lambda t, b: pages.append((t, b))) if pages is not None else None)


def _snapshot(root: pathlib.Path) -> dict[pathlib.Path, bytes]:
    return {p: p.read_bytes() for p in (root / "specs").rglob("*") if p.is_file()}


def _event(fixture: str, outcome: str, gate: str | None) -> EpisodicEvent:
    return EpisodicEvent(cycle_id="c1", ts="2026-12-25T00:00:00+00:00", outcome=outcome,
                         contract=NAME, holdout_digest=fixture, reject_gate=gate,
                         candidate_sha="a" * 40)


def test_the_loop_promotes_only_in_auto_new_approved(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    root = staged_env[0]
    _staged(staged_env)
    before = _snapshot(root)
    with monkeypatch.context() as patch:
        patch.setattr(adoption, "mode", lambda: adoption.HUMAN)
        with pytest.raises(RequiresHumanApproval):
            _auto(staged_env)
    with pytest.raises(RequiresHumanApproval):
        _auto(staged_env, approved={})
    assert _snapshot(root) == before
    pages: list[tuple[str, str]] = []
    record = _auto(staged_env, pages)
    assert record.state == adoption.PROMOTED and len(pages) == 1
    assert _snapshot(root) != before
    assert adoption.read_ledger(staged_env[2])[-1].state == adoption.PROMOTED


def test_auto_promotes_only_after_a_pass_from_staging(staged_env) -> None:
    # OMNI-367: the loop used to write the column first and take a loser out again.
    root, backtests, ledger = staged_env
    before = _snapshot(root)
    kw = {"approved": approved(), "ledger": ledger, "staging_dir": root / "staging",
          "root": root, "page": lambda t, b: None}
    assert adoption.promote_passed(NAME, backtests, **kw) is None   # nothing staged
    _staged(staged_env)
    with pytest.raises(RequiresHumanApproval, match="no model has passed"):
        adoption.auto_promote(NAME, backtests, **kw)
    assert adoption.promote_passed(NAME, backtests, **kw) is None
    assert _snapshot(root) == before
    with pytest.raises(adoption.NotYet):        # nor is it replaced before its verdict
        _staged(staged_env)
    _passed(ledger)
    assert adoption.promote_passed("another", backtests, **kw) is None
    done = adoption.promote_passed(NAME, backtests, **kw)
    assert done is not None and done.state == adoption.PROMOTED and _snapshot(root) != before
    live = private_backtests(f"specs/{NAME}/private.json")
    assert adoption.promote_passed(NAME, live, **kw) is None    # once


def test_a_staged_file_changed_after_staging_is_never_promoted(staged_env) -> None:
    root = staged_env[0]
    staged = _staged(staged_env)
    path = next(staged.directory.rglob("*_fixture.json"))
    body = json.loads(path.read_text())
    body["args"][0]["readings"][0]["value"] = 9.9
    path.write_text(json.dumps(body))
    before = _snapshot(root)
    with pytest.raises(FixtureRefused):
        _auto(staged_env)
    assert _snapshot(root) == before


def test_a_failed_judgement_takes_the_column_out_and_keeps_the_spend(staged_env) -> None:
    root, backtests, ledger = staged_env
    original = _snapshot(root)
    old_digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    _staged(staged_env)
    pages: list[tuple[str, str]] = []
    _by_hand(staged_env)
    live = private_backtests(f"specs/{NAME}/private.json")
    column_digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert column_digest is not None
    lost = _event(column_digest, "rejected", "backtest")
    assert adoption.settle(NAME, live, [], ledger=ledger,
                           staging_dir=root / "staging", root=root) is None
    done = adoption.settle(NAME, live, [lost], ledger=ledger,
                           staging_dir=root / "staging", root=root,
                           page=lambda t, b: pages.append((t, b)))
    assert done is not None and done.state == adoption.REJECTED
    after = _snapshot(root)
    lineage = root / "specs" / NAME / fixture_columns.LINEAGE_FILE
    assert {p: b for p, b in after.items() if p != lineage} == original
    assert fixture_columns.read_lineage(lineage.read_text())[1] == {column_digest}
    restored = private_backtests(f"specs/{NAME}/private.json")
    assert holdout.fixture_digest(restored, lambda p: (root / p).read_bytes()) == old_digest
    spent = holdout.budget(NAME, restored, 5, 50, [lost],
                           lambda p: (root / p).read_bytes())
    assert spent is not None and spent.used == 1
    assert [r.state for r in adoption.read_ledger(ledger)] == [
        adoption.STAGED, adoption.REJECTED, adoption.REVERTED]
    assert len(pages) == 1
    assert adoption.stage(NAME, restored, candidates=[cand()], approved=approved(),
                          ledger=ledger, staging_dir=root / "staging", root=root) is None


def test_a_passed_judgement_adopts_the_series(staged_env) -> None:
    root, _, ledger = staged_env
    _staged(staged_env)
    _by_hand(staged_env)
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert digest is not None
    before = _snapshot(root)
    done = adoption.settle(NAME, live, [_event(digest, "promoted", None)], ledger=ledger,
                           staging_dir=root / "staging", root=root)
    assert done is not None and done.state == adoption.ADOPTED
    assert _snapshot(root) == before
    assert adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")], ledger=ledger,
                           staging_dir=root / "staging", root=root) is None


def test_in_human_mode_the_revert_waits_for_a_human(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adoption, "mode", lambda: adoption.HUMAN)
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    loaded = contract_author.load_staged(NAME, staging_dir=root / "staging")
    contract_author.promote(loaded, approved=True, digest=staged.digest,
                            specs_dir=root / "specs")
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert digest is not None
    before = _snapshot(root)
    done = adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")], ledger=ledger,
                           staging_dir=root / "staging", root=root)
    assert done is not None and done.state == adoption.REJECTED
    assert _snapshot(root) == before
    assert "revert" in contract_author.load_staged(NAME, staging_dir=root / "staging").spec_ref


def test_a_tampered_copy_of_the_old_contract_is_never_restored(staged_env) -> None:
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    _by_hand(staged_env)
    backup = ledger.parent / adoption.BACKUPS.name / NAME / f"{staged.digest}.json"
    data = json.loads(backup.read_text())
    path = next(p for p in data["files"] if p.endswith("_expect.json"))
    data["files"][path] = json.dumps({"schema": 1, "value": 1234})
    backup.write_text(json.dumps(data))
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert digest is not None
    before = _snapshot(root)
    with pytest.raises(FixtureRefused):
        adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")], ledger=ledger,
                        staging_dir=root / "staging", root=root)
    assert _snapshot(root) == before
    # The verdict stands, and the revert is tried again until it goes through.
    assert [r.state for r in adoption.read_ledger(ledger)] == [
        adoption.STAGED, adoption.REJECTED]


# --- the PR 333 review ---------------------------------------------------------


def _read(root: pathlib.Path):
    return lambda p: (root / p).read_bytes()


def _live(root: pathlib.Path) -> tuple[tuple, str]:
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, _read(root))
    assert digest is not None
    return live, digest


def _settle(env, events: list[EpisodicEvent]) -> adoption.Record | None:
    root, _, ledger = env
    return adoption.settle(NAME, _live(root)[0], events, ledger=ledger,
                           staging_dir=root / "staging", root=root, page=lambda t, b: None)


def test_a_contract_on_another_ones_fixture_adopts_into_that_fixture(staged_env) -> None:
    # H1: ca_price_wholesale_dist is judged on ca_price_wholesale's files.
    root, backtests, ledger = staged_env
    before = holdout.fixture_digest(backtests, _read(root))
    other = f"{NAME}_dist"
    staged = adoption.stage(other, backtests, candidates=[cand(contract=other)],
                            approved=approved(), ledger=ledger,
                            staging_dir=root / "staging", root=root)
    assert staged is not None and staged.directory.name == NAME
    _passed(ledger)
    adoption.auto_promote(other, backtests, approved=approved(), ledger=ledger,
                          staging_dir=root / "staging", root=root)
    live, _ = _live(root)
    assert [p.name for p in (root / "specs").iterdir()] == [NAME]
    assert holdout.carried_digests(live, _read(root)) == {before}


def test_a_source_made_private_or_relicensed_after_staging_is_not_promoted(
        tmp_path: pathlib.Path, staged_env) -> None:
    # H2: the class was read at staging only.
    root = staged_env[0]
    training = {"schema": 1, "target": "PET.OLD.W", "first": "2024-01-01", "question_at": None,
                "state": {**episode(7)["args"][0]}}
    (root / "specs" / NAME / "training.json").write_text(json.dumps(training))
    staged = _staged(staged_env)
    assert NEW in (staged.directory / "training.json").read_text()
    before = _snapshot(root)
    with pytest.raises(FixtureRefused, match="private source"):
        _auto(staged_env, approved=approved(sensor_sources.PRIVATE))
    moved = {"ext": dataclasses.replace(approved()["ext"], licence_sha256="1" * 64)}
    with pytest.raises(RequiresHumanApproval, match="licence"):
        _auto(staged_env, approved=moved)
    assert _snapshot(root) == before


def _seq(*steps: tuple[str, str | None, str | None]) -> list[EpisodicEvent]:
    return [EpisodicEvent(cycle_id=f"c{i}", ts=f"2026-12-25T00:00:{i:02d}+00:00",
                          outcome=outcome, contract=NAME, reject_gate=gate, pr_id=pr,
                          holdout_digest=None if outcome.startswith("human_") else "f",
                          candidate_sha=str(i))
            for i, (outcome, gate, pr) in enumerate(steps)]


PASSED = ("verified_awaiting_human_merge", None, "7")
OTHER = ("verified_awaiting_human_merge", None, "8")


@pytest.mark.parametrize(("steps", "expected"), [
    ([("rolled_back", "backtest", None)], adoption.REJECTED),
    ([("rolled_back", "pretest", None)], None),
    ([("rolled_back", "harness", None)], None),
    ([("rolled_back", "timeout", None)], None),
    ([("rolled_back", "slo", None)], None),
    ([("no_gain", "built", None)], None),
    ([("review_requested", "review_requested", None)], None),
    ([("error", "error", None)], None),
    ([("feature_step", None, None)], None),
    ([("feature_step", None, None), ("rolled_back", "backtest", None)], adoption.REJECTED),
    ([PASSED, OTHER, ("human_declined", None, "7"), ("human_merged", None, "8")],
     adoption.ADOPTED),
    ([PASSED, OTHER, ("human_declined", None, "7"), ("rolled_back", "backtest", None)], None),
    ([PASSED], None),
    ([PASSED, ("human_merged", None, "7")], adoption.ADOPTED),
    ([PASSED, ("human_merged", None, "8")], None),
    ([PASSED, ("human_declined", None, "7")], None),
    ([PASSED, ("rolled_back", "backtest", None)], None),
    ([PASSED, ("human_declined", None, "7"), ("rolled_back", "backtest", None)],
     adoption.REJECTED),
])
def test_only_the_backtest_or_a_merge_settles_a_column(
        steps: list[tuple[str, str | None, str | None]], expected: str | None) -> None:
    # H5: any cycle that used a holdout judgement was read as a verdict.
    events = _seq(*steps)
    assert adoption.verdict(events, NAME, "f") == expected
    # The records of several runs come file by file, and some come twice.
    assert adoption.verdict([*reversed(events), *events], NAME, "f") == expected


def test_a_revert_cut_short_is_finished_by_the_next_settle(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    # H6: the verdict was recorded after the revert, so a crash between them
    # let the losing series be tried again.
    root, _, ledger = staged_env
    original = _snapshot(root)
    _staged(staged_env)
    _by_hand(staged_env)
    live, digest = _live(root)
    lost = _event(digest, "rolled_back", "backtest")

    def crash(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(contract_author, "promote", crash)
        with pytest.raises(KeyboardInterrupt):
            _settle(staged_env, [lost])
    assert adoption.read_ledger(ledger)[-1].state == adoption.REJECTED
    with pytest.raises(FixtureRefused, match="revert is pending"):
        adoption.stage(NAME, live, candidates=[cand()], approved=approved(), ledger=ledger,
                       staging_dir=root / "staging", root=root)
    done = _settle(staged_env, [])
    assert done is not None and done.state == adoption.REJECTED
    lineage = root / "specs" / NAME / fixture_columns.LINEAGE_FILE
    assert {p: b for p, b in _snapshot(root).items() if p != lineage} == original
    states = [r.state for r in adoption.read_ledger(ledger)]
    assert states == [adoption.STAGED, adoption.REJECTED, adoption.REVERTED]


def test_a_second_column_waits_for_the_first_ones_verdict(staged_env) -> None:
    root, _, ledger = staged_env
    _staged(staged_env)
    _by_hand(staged_env)
    live, _ = _live(root)
    with pytest.raises(FixtureRefused, match="no verdict yet"):
        adoption.stage(NAME, live, candidates=[cand("EXT.B.W")], approved=approved(),
                       ledger=ledger, staging_dir=root / "staging", root=root)


def test_a_human_verdict_settles_the_staged_column(staged_env) -> None:
    root, backtests, ledger = staged_env
    staged = _staged(staged_env)
    record = adoption.conclude(NAME, backtests, source="ext", series=NEW,
                               state=adoption.REJECTED, reason="not wanted", ledger=ledger)
    assert record.digest == staged.digest and record.fixture
    with pytest.raises(RequiresHumanApproval, match="settled"):
        _auto(staged_env)
    assert NEW not in "".join(p.read_text() for p in (root / "specs").rglob("*.json"))


def test_each_automatic_write_is_audited_and_a_missing_pager_is_said(
        staged_env, capsys: pytest.CaptureFixture[str]) -> None:
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    _auto(staged_env)
    assert "nobody is paged" in capsys.readouterr().err
    # Taken out again: the last word was a loss, as when a human says so.
    adoption.append(ledger, dataclasses.replace(
        next(r for r in adoption.read_ledger(ledger) if r.digest == staged.digest),
        state=adoption.REJECTED))
    _settle(staged_env, [])
    rows = [json.loads(line) for line in
            (ledger.parent / "operator_audit.jsonl").read_text().splitlines()]
    assert [r["path"] for r in rows] == [f"specs/{NAME}"] * 2
    assert rows[0]["before"]["fixture"] == rows[1]["after"]["fixture"]
    assert {r["operator"] for r in rows} == {"loop:auto_new_approved"}


@pytest.mark.parametrize("digest", ["", "../../x", "A" * 64, "a" * 63])
def test_a_backup_is_named_by_a_digest_only(tmp_path: pathlib.Path, digest: str) -> None:
    with pytest.raises(FixtureRefused):
        adoption._backup_path(tmp_path / "ledger.jsonl", NAME, digest)


def test_a_backup_is_never_read_through_a_symlink(tmp_path: pathlib.Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / adoption.BACKUPS.name).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(FixtureRefused, match="symlink"):
        adoption._backup_path(tmp_path / "ledger.jsonl", NAME, "a" * 64)


def test_a_running_loop_keeps_the_command_out(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    # H6: specs/ must not change while a gate reads it.
    real, lock = run_lock.acquire, tmp_path / "loop.lock"
    monkeypatch.setattr(run_lock, "acquire", lambda path=None: real(lock))
    monkeypatch.setattr(adoption, "_command", lambda *a: 0)
    argv = ["settle", "--contract", "ca_price_persistence"]
    held = real(lock)
    assert adoption.main(argv) == 1
    assert "running loop" in capsys.readouterr().err
    held.close()
    assert adoption.main(argv) == 0


def test_the_mode_flag_is_taken_and_a_mistyped_one_is_not(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import config

    real = run_lock.acquire
    monkeypatch.setattr(run_lock, "acquire", lambda path=None: real(tmp_path / "loop.lock"))
    monkeypatch.setenv("SIS_SENSOR_ADOPTION", "human")
    seen: list[str] = []
    monkeypatch.setattr(adoption, "_command", lambda *a: seen.append(adoption.mode()) or 0)
    argv = ["stage", "--contract", "ca_price_persistence"]
    try:
        assert adoption.main([*argv, "--policy-sensor-adoption", "auto_new_approved"]) == 0
    finally:
        config.clear_cli_overrides()
    assert seen == [adoption.AUTO]
    with pytest.raises(SystemExit):
        adoption.main([*argv, "--policy-sensor-adoptoin", "human"])


def test_a_promotion_writes_the_index_last_and_can_be_completed(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    root = staged_env[0]
    staged = _staged(staged_env)
    order: list[str] = []
    real = contract_author.write_bytes_atomic

    def cut(path: pathlib.Path, data: bytes) -> None:
        if path.name == "private.json":
            raise OSError("power cut")
        order.append(path.name)
        real(path, data)

    loaded = contract_author.load_staged(NAME, staging_dir=root / "staging")
    kw = {"approved": True, "digest": staged.digest, "specs_dir": root / "specs"}
    with monkeypatch.context() as patch:
        patch.setattr(contract_author, "write_bytes_atomic", cut)
        with pytest.raises(OSError, match="power cut"):
            contract_author.promote(loaded, **kw)
    assert order[0] == fixture_columns.LINEAGE_FILE and len(order) == 5
    contract_author.promote(loaded, **kw)
    adoption.contract_files(_live(root)[0], root=root)   # every digest matches again


def test_a_decoy_taken_out_leaves_the_futility_stop_standing(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    # Second review: the lineage stays after a revert, and the basis read it as
    # a new input, so a stop on the unchanged inputs was forgotten.
    root = staged_env[0]
    monkeypatch.setattr(holdout, "_read_repo_file", _read(root))

    def basis() -> str:
        return loop.futility_basis(SimpleNamespace(  # type: ignore[arg-type]
            training=None, backtests=_live(root)[0]))

    before = basis()
    assert before == "training=none"
    _staged(staged_env)
    _by_hand(staged_env)
    assert basis().startswith(f"{before};fixture=")
    _settle(staged_env, [_event(_live(root)[1], "rolled_back", "backtest")])
    assert (root / "specs" / NAME / fixture_columns.LINEAGE_FILE).is_file()
    assert basis() == before


def test_a_series_a_sibling_contract_adopted_is_passed_over(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _, ledger = staged_env
    _staged(staged_env)
    _by_hand(staged_env)
    live, digest = _live(root)
    _settle(staged_env, _seq_on(digest))
    second = "EXT.B.W"
    rules = SourceRules(source="ext", series={second: RULES.series[NEW]})
    readings = [dataclasses.replace(r, series=second) for r in column()]
    monkeypatch.setattr(adoption, "series_input", lambda *a, **_: (rules, readings, []))
    other = f"{NAME}_dist"
    staged = adoption.stage(other, live, approved=approved(), ledger=ledger, root=root,
                            candidates=[cand(contract=other, score=0.9),
                                        cand(second, contract=other, score=0.1)],
                            staging_dir=root / "staging")
    assert staged is not None and staged.candidate.series == second


def _seq_on(digest: str) -> list[EpisodicEvent]:
    events = _seq(PASSED, ("human_merged", None, "7"))
    events[0].holdout_digest = digest
    return events


def test_a_staged_value_the_trace_does_not_hold_is_not_promoted(
        staged_env, monkeypatch: pytest.MonkeyPatch) -> None:
    root = staged_env[0]
    _staged(staged_env)
    other = [dataclasses.replace(r, value=r.value - 1) for r in column()]
    monkeypatch.setattr(adoption, "series_input", lambda *a, **_: (RULES, other, []))
    before = _snapshot(root)
    with pytest.raises(FixtureRefused, match="captured trace"):
        _auto(staged_env)
    assert _snapshot(root) == before


@pytest.mark.parametrize("text", ["{", "[]", "{}", '{"files": []}', '{"files": {"a": 1}}',
                                  '{"files": {"a": "b"}}'])
def test_a_malformed_backup_is_refused_not_a_crash(staged_env, text: str) -> None:
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    _by_hand(staged_env)
    adoption._backup_path(ledger, NAME, staged.digest).write_text(text)
    with pytest.raises(FixtureRefused):
        _settle(staged_env, [_event(_live(root)[1], "rolled_back", "backtest")])


def test_a_promotion_cut_short_says_how_to_finish_it(staged_env) -> None:
    root, backtests, _ = staged_env
    path = root / backtests[0].fixture
    path.write_text(path.read_text() + " ")
    with pytest.raises(FixtureRefused, match=f"contract_author review {NAME}"):
        adoption.contract_files(backtests, root=root)


def test_the_last_word_on_a_column_stands() -> None:
    staged = adoption.Record(contract=NAME, source="ext", series=NEW, weeks="w", at="t",
                             state=adoption.STAGED, digest="d", fixture="f")
    log = [staged, dataclasses.replace(staged, state=adoption.REJECTED),
           dataclasses.replace(staged, state=adoption.ADOPTED)]
    for n, state in ((1, adoption.STAGED), (2, adoption.REJECTED), (3, adoption.ADOPTED)):
        assert adoption.live(log[:n], "f") == (staged, state)


def test_a_text_schema_is_found_under_the_fixtures_contract(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import text_signals

    monkeypatch.setitem(text_signals.TEXT_ADAPTERS, "wire", object())
    [name] = text_signals.SCHEMAS
    with pytest.raises(FixtureRefused, match="no captured trace"):
        adoption.series_input(f"{name}_dist", "wire", "X", home=name, text=tmp_path)
    with pytest.raises(FixtureRefused, match="no adapter"):
        adoption.series_input(f"{name}_dist", "wire", "X", text=tmp_path)


# --- between ephemeral boxes, in human mode (OMNI-349) ---------------------------


@pytest.fixture
def human_env(staged_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(adoption, "mode", lambda: adoption.HUMAN)
    pages: list[tuple[str, str]] = []
    return staged_env, pages, lambda title, body: pages.append((title, body))


def _stage(env, backtests, page=None, pool=None, name: str = NAME):
    root, _, ledger = env
    return adoption.stage(name, backtests, candidates=[cand()] if pool is None else pool,
                          approved=approved(), ledger=ledger, staging_dir=root / "staging",
                          root=root, page=page)


def test_a_staged_column_pages_what_to_review_and_never_a_value(human_env) -> None:
    env, pages, page = human_env
    staged = _stage(env, env[1], page)
    assert staged is not None
    [(title, body)] = pages
    for part in (NAME, "ext", NEW, WARNS_AHEAD, "0.50", staged.digest):
        assert part in title + body, part
    for reading in column():
        assert repr(reading.value) not in (title + body).replace(staged.digest, "")


def test_nothing_to_stage_pages_nobody(human_env) -> None:
    env, pages, page = human_env
    assert _stage(env, env[1], page, pool=[]) is None
    assert pages == [] and not (env[0] / "staging").exists() and not env[2].exists()


def test_a_second_box_does_not_replace_a_column_that_waits_for_review(
        human_env, tmp_path: pathlib.Path) -> None:
    # The box is rebuilt from the tag: all it has is the ledger and the
    # staging folder the first one kept, whichever contract asks.
    env, pages, page = human_env
    staged = _stage(env, env[1], page)
    assert staged is not None
    better = cand("EXT.B.W", score=0.99)
    for name in (NAME, f"{NAME}_dist"):
        with pytest.raises(adoption.NotYet, match="waits for a review"):
            _stage(env, env[1], page, name=name,
                   pool=[dataclasses.replace(better, contract=name)])
    assert contract_author.load_staged(NAME, staging_dir=env[0] / "staging").digest \
        == staged.digest
    assert len(pages) == 1 and len(adoption.read_ledger(env[2])) == 1
    # Nor is there anything to settle while the ledger is ahead of specs/.
    assert adoption.settle(NAME, env[1], [], ledger=env[2], staging_dir=env[0] / "staging",
                           root=env[0], page=page) is None


def test_a_declined_column_makes_room_for_the_next(human_env, monkeypatch) -> None:
    env, _, _ = human_env
    _stage(env, env[1])
    adoption.conclude(NAME, env[1], source="ext", series=NEW, state=adoption.REJECTED,
                      reason="not wanted", ledger=env[2])
    second = "EXT.B.W"
    rules = SourceRules(source="ext", series={second: RULES.series[NEW]})
    monkeypatch.setattr(adoption, "series_input", lambda *a, **_: (
        rules, [dataclasses.replace(r, series=second) for r in column()], []))
    staged = _stage(env, env[1], pool=[cand(second)])
    assert staged is not None and staged.candidate.series == second


def test_a_lost_staging_folder_is_staged_again(human_env) -> None:
    env, _, _ = human_env
    first = _stage(env, env[1])
    shutil.rmtree(env[0] / "staging")
    again = _stage(env, env[1])
    assert first is not None and again is not None and again.digest == first.digest


def test_a_staged_revert_pages_once_and_is_kept(human_env) -> None:
    env, pages, page = human_env
    root, _, ledger = env
    staged = _stage(env, env[1], page)
    assert staged is not None
    contract_author.promote(contract_author.load_staged(NAME, staging_dir=root / "staging"),
                            approved=True, digest=staged.digest, specs_dir=root / "specs")
    live, digest = _live(root)
    pages.clear()
    for _ in range(2):      # two weekly runs before you promote the revert
        done = adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")],
                               ledger=ledger, staging_dir=root / "staging", root=root, page=page)
        assert done is not None and done.state == adoption.REJECTED
        with pytest.raises(adoption.NotYet, match="revert is pending"):
            _stage(env, live, page, pool=[cand("EXT.B.W")])
    revert = contract_author.load_staged(NAME, staging_dir=root / "staging")
    [(title, body)] = pages
    for part in (NAME, "ext", NEW, WARNS_AHEAD, "0.50", revert.digest):
        assert part in title + body, part


def test_waiting_is_a_line_not_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    real = run_lock.acquire
    monkeypatch.setattr(run_lock, "acquire", lambda path=None: real(tmp_path / "loop.lock"))

    def waits(*_: object) -> int:
        raise adoption.NotYet("x waits for a review")

    monkeypatch.setattr(adoption, "_command", waits)
    assert adoption.main(["stage", "--contract", "ca_price_persistence"]) == 0
    assert "waits for a review" in capsys.readouterr().out


def test_a_ledger_line_from_before_the_tag_was_kept_still_reads(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "ledger.jsonl"
    path.write_text(json.dumps({"contract": NAME, "source": "ext", "series": NEW, "weeks": "w",
                                "state": "staged", "at": "2026-12-25T00:00:00+00:00"}) + "\n")
    [record] = adoption.read_ledger(path)
    assert record.tag == "" and record.score is None


def test_settle_staged_matches_sibling_contract_on_shared_fixture(human_env) -> None:
    # OMNI-378 (M71): a column staged under NAME settles and drops when
    # settle_staged is invoked under sibling NAME_dist (and vice versa).
    env, _, page = human_env
    root, backtests, ledger = env
    staged = _stage(env, backtests, page, name=NAME)
    assert staged is not None
    staging_dir = root / "staging"
    assert (staging_dir / NAME).is_dir()

    sibling = f"{NAME}_dist"
    [record] = adoption.read_ledger(ledger)
    evt = _event(record.fixture, "rolled_back", "backtest")
    evt.contract = sibling
    evt.staged_weeks = adoption.weeks_key(backtests)
    done = adoption.settle_staged(sibling, backtests, [evt], ledger=ledger,
                                  staging_dir=staging_dir, root=root, page=page)
    assert done is not None and done.state == adoption.REJECTED
    assert not (staging_dir / NAME).exists()
    # Neither NAME nor sibling re-stages the series that just lost on these weeks.
    assert _stage(env, backtests, page, name=sibling) is None
    assert _stage(env, backtests, page, name=NAME) is None
