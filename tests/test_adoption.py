"""Adoption step: pick, stage, record (OMNI-325, story 2)."""

from __future__ import annotations

import datetime
import hashlib
import json
import pathlib

import pytest

from sis import adoption, contract_author, fixture_columns, holdout, policy, sensor_sources
from sis.backtest import private_backtests
from sis.episodic import EpisodicEvent
from sis.fixture_builder import FixtureRefused
from sis.ports import RequiresHumanApproval
from sis.scout import AFTER_THE_FACT, WARNS_AHEAD, Candidate
from tests.test_fixture_columns import NEW, RULES, column, episode

NAME = "adopt_demo"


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
    assert fixture_columns.read_lineage(lineage) == {old_digest}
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
    carried = holdout.carried_digests(NAME, lambda p: (root / p).read_bytes())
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
    old = adoption.contract_files(NAME, backtests, root=root)
    digest = holdout.fixture_digest(backtests, lambda p: (root / p).read_bytes())
    assert digest is not None
    new = fixture_columns.add_column_to_contract(old, NEW, column(), [], RULES,
                                                 current_digest=digest)
    for path, bad in ((fixture_columns.LINEAGE_FILE,
                       fixture_columns.lineage_after("f" * 64)),
                      ("private.json", new["private.json"].replace('"schema": 1',
                                                                   '"schema": 1, "x": 1'))):
        tampered = {**new, path: bad}
        with pytest.raises(FixtureRefused):
            fixture_columns.check_contract_change(old, tampered, NEW, RULES,
                                                  current_digest=digest)


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/adoption.py") is policy.ChangeTier.FORBIDDEN


# --- story 3: auto_new_approved, settle and revert -----------------------------


def _staged(env, cls: str = sensor_sources.PUBLIC) -> adoption.Staged:
    root, backtests, ledger = env
    staged = adoption.stage(NAME, backtests, candidates=[cand()], approved=approved(cls),
                            ledger=ledger, staging_dir=root / "staging", root=root)
    assert staged is not None
    return staged


def _auto(env, pages: list[tuple[str, str]] | None = None, **kw) -> adoption.Record:
    root, backtests, ledger = env
    return adoption.auto_promote(
        NAME, backtests, setting=kw.pop("setting", adoption.AUTO),
        approved=kw.pop("approved", approved()), ledger=ledger,
        staging_dir=root / "staging", root=root,
        page=(lambda t, b: pages.append((t, b))) if pages is not None else None)


def _snapshot(root: pathlib.Path) -> dict[pathlib.Path, bytes]:
    return {p: p.read_bytes() for p in (root / "specs").rglob("*") if p.is_file()}


def _event(fixture: str, outcome: str, gate: str | None) -> EpisodicEvent:
    return EpisodicEvent(cycle_id="c1", ts="2026-12-25T00:00:00+00:00", outcome=outcome,
                         contract=NAME, holdout_digest=fixture, reject_gate=gate,
                         candidate_sha="a" * 40)


def test_the_loop_promotes_only_in_auto_new_approved(staged_env) -> None:
    root = staged_env[0]
    _staged(staged_env)
    before = _snapshot(root)
    with pytest.raises(RequiresHumanApproval):
        _auto(staged_env, setting=adoption.HUMAN)
    with pytest.raises(RequiresHumanApproval):
        _auto(staged_env, approved={})
    assert _snapshot(root) == before
    pages: list[tuple[str, str]] = []
    record = _auto(staged_env, pages)
    assert record.state == adoption.PROMOTED and len(pages) == 1
    assert _snapshot(root) != before
    assert adoption.read_ledger(staged_env[2])[-1].state == adoption.PROMOTED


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
    _auto(staged_env, pages)
    live = private_backtests(f"specs/{NAME}/private.json")
    column_digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert column_digest is not None
    lost = _event(column_digest, "rejected", "backtest")
    assert adoption.settle(NAME, live, [], setting=adoption.AUTO, ledger=ledger,
                           staging_dir=root / "staging", root=root) is None
    done = adoption.settle(NAME, live, [lost], setting=adoption.AUTO, ledger=ledger,
                           staging_dir=root / "staging", root=root,
                           page=lambda t, b: pages.append((t, b)))
    assert done is not None and done.state == adoption.REJECTED
    after = _snapshot(root)
    lineage = root / "specs" / NAME / fixture_columns.LINEAGE_FILE
    assert {p: b for p, b in after.items() if p != lineage} == original
    assert fixture_columns.read_lineage(lineage.read_text()) == {column_digest}
    restored = private_backtests(f"specs/{NAME}/private.json")
    assert holdout.fixture_digest(restored, lambda p: (root / p).read_bytes()) == old_digest
    spent = holdout.budget(NAME, restored, 5, 50, [lost],
                           lambda p: (root / p).read_bytes(), carried={column_digest})
    assert spent is not None and spent.used == 1
    assert [r.state for r in adoption.read_ledger(ledger)] == [
        adoption.STAGED, adoption.PROMOTED, adoption.REJECTED, adoption.REVERTED]
    assert len(pages) == 2
    assert adoption.stage(NAME, restored, candidates=[cand()], approved=approved(),
                          ledger=ledger, staging_dir=root / "staging", root=root) is None


def test_a_passed_judgement_adopts_the_series(staged_env) -> None:
    root, _, ledger = staged_env
    _staged(staged_env)
    _auto(staged_env)
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert digest is not None
    before = _snapshot(root)
    done = adoption.settle(NAME, live, [_event(digest, "promoted", None)],
                           setting=adoption.AUTO, ledger=ledger,
                           staging_dir=root / "staging", root=root)
    assert done is not None and done.state == adoption.ADOPTED
    assert _snapshot(root) == before
    assert adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")],
                           setting=adoption.AUTO, ledger=ledger,
                           staging_dir=root / "staging", root=root) is None


def test_in_human_mode_the_revert_waits_for_a_human(staged_env) -> None:
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    loaded = contract_author.load_staged(NAME, staging_dir=root / "staging")
    contract_author.promote(loaded, approved=True, digest=staged.digest,
                            specs_dir=root / "specs")
    live = private_backtests(f"specs/{NAME}/private.json")
    digest = holdout.fixture_digest(live, lambda p: (root / p).read_bytes())
    assert digest is not None
    before = _snapshot(root)
    done = adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")],
                           setting=adoption.HUMAN, ledger=ledger,
                           staging_dir=root / "staging", root=root)
    assert done is not None and done.state == adoption.REJECTED
    assert _snapshot(root) == before
    assert "revert" in contract_author.load_staged(NAME, staging_dir=root / "staging").spec_ref


def test_a_tampered_copy_of_the_old_contract_is_never_restored(staged_env) -> None:
    root, _, ledger = staged_env
    staged = _staged(staged_env)
    _auto(staged_env)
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
        adoption.settle(NAME, live, [_event(digest, "rejected", "backtest")],
                        setting=adoption.AUTO, ledger=ledger,
                        staging_dir=root / "staging", root=root)
    assert _snapshot(root) == before
    assert [r.state for r in adoption.read_ledger(ledger)] == [adoption.STAGED,
                                                               adoption.PROMOTED]
