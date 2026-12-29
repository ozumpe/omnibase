"""Judging a candidate on a staged sensor column, with specs/ untouched (OMNI-350)."""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from sis import adoption, contract_author, fixture_columns, gauntlet, holdout, policy, staged_exam
from sis.backtest import BacktestSkill, load_training
from sis.contract import FeatureContract
from sis.episodic import STAGED_PASS, EpisodicEvent, JsonlEpisodicStore
from sis.fixture_builder import FixtureRefused
from sis.ports import RequiresHumanApproval
from sis.scout import AFTER_THE_FACT, WARNS_AHEAD
from tests import test_adoption_end_to_end as e2e

NAME, DRIVER, DECOY = e2e.NAME, e2e.DRIVER, e2e.DECOY


def _model(series: str | None) -> str:
    """A typed model: the latest price, plus the latest value of *series* if it is shown."""
    add = "" if series is None else f"    move = latest(state, {series!r})\n"
    ret = "price" if series is None else "round(price + move, 6)"
    return ("from typing import Any\n\n\n"
            "def latest(state: dict[str, Any], series: str) -> float:\n"
            "    xs = sorted((r for r in state['readings'] if r['series'] == series),\n"
            "                key=lambda r: str(r['event_time']))\n"
            "    return float(xs[-1]['value']) if xs else 0.0\n\n\n"
            "def predict(state: dict[str, Any]) -> float:\n"
            f"    price = latest(state, {e2e.TARGET!r})\n{add}"
            f"    return {ret}\n")


@dataclasses.dataclass
class World:
    root: pathlib.Path
    spec: FeatureContract
    store: JsonlEpisodicStore
    pages: list[tuple[str, str]]

    @property
    def paths(self) -> dict[str, Any]:
        return {"ledger": self.root / "ledger.jsonl", "staging_dir": self.root / "staging",
                "root": self.root}

    def stage(self, series: str = DECOY) -> str:
        pool = [e2e._cand(series, WARNS_AHEAD if series == DECOY else AFTER_THE_FACT, 0.6)]
        staged = adoption.stage(NAME, self.spec.backtests, candidates=pool,
                                approved=e2e._approved(), page=lambda *_: None, **self.paths)
        assert staged is not None
        return staged.digest

    def judge(self, code: str, digest: str, **kw: Any) -> staged_exam.Judgement:
        kw = {"approved": e2e._approved(), "default_budget": 5,
              "incumbent_source": _model(None), **kw}
        return staged_exam.judge(code, self.spec, digest, store=self.store,
                                 history_dir=self.root / "history",
                                 page=lambda t, b: self.pages.append((t, b)), **self.paths, **kw)

    def settle(self) -> adoption.Record | None:
        return adoption.settle(NAME, self.spec.backtests, self.store.events(),
                               page=lambda t, b: self.pages.append((t, b)), **self.paths)

    def budget(self) -> holdout.Budget:
        b = holdout.budget(NAME, self.spec.backtests, None, 5, self.store.events(),
                           lambda p: (self.root / p).read_bytes())
        assert b is not None
        return b

    def specs(self) -> dict[pathlib.Path, bytes]:
        return {p: p.read_bytes() for p in (self.root / "specs").rglob("*") if p.is_file()}

    def states(self) -> list[str]:
        return [r.state for r in adoption.read_ledger(self.root / "ledger.jsonl")]


@pytest.fixture
def world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> World:
    e2e._contract(tmp_path)
    monkeypatch.setattr("sis.backtest.PROJECT_ROOT", tmp_path)
    columns = {DRIVER: e2e._column(DRIVER, e2e.MOVES), DECOY: e2e._column(DECOY, e2e.NOISE)}
    monkeypatch.setattr(adoption, "series_input",
                        lambda contract, source, series, **_: (e2e.RULES, columns[series], []))
    monkeypatch.setattr(adoption, "mode", lambda: adoption.HUMAN)
    exam = tmp_path / "exam"
    exam.mkdir()
    (exam / "oracle.py").write_text(e2e.ORACLE)
    (exam / "tests.py").write_text(
        "from target import predict\n\n\ndef test_it() -> None:\n"
        f"    reading = {{'series': {e2e.TARGET!r}, 'value': 3.0, 'event_time': '2023'}}\n"
        "    assert predict({'readings': [reading]}) == 3.0\n")
    spec = FeatureContract(
        name=NAME, spec_ref="X", entry="predict", entry_module="runtime/adopt_e2e.py",
        acceptance_tests=str(exam / "tests.py"), public_api=("predict",),
        oracle_path=str(exam / "oracle.py"), backtests=e2e._backtests(),
        skill=BacktestSkill(baseline="persistence", margin=0.10))
    return World(tmp_path, spec, JsonlEpisodicStore(tmp_path / "episodic.jsonl"), [])


@pytest.fixture
def verdicts(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], list[FeatureContract]]:
    """The gauntlet stood in for: every candidate gets the given gate's rejection, or a pass."""
    def use(gate: str | None) -> list[FeatureContract]:
        seen: list[FeatureContract] = []

        def validate(code: str, *, contract: FeatureContract, **_: Any) -> gauntlet.Result:
            seen.append(contract)
            return (gauntlet.Result(passed=True, reason="ok") if gate is None
                    else gauntlet._reject(gate, "no"))
        monkeypatch.setattr(gauntlet, "validate", validate)
        return seen
    return use


def test_the_decoy_loses_and_the_driver_passes_with_specs_untouched(world: World) -> None:
    before = world.specs()

    lost = world.judge(_model(DECOY), world.stage(DECOY))
    assert lost.event.reject_gate == "backtest", lost.result.reason
    assert lost.settled is not None and lost.settled.state == adoption.REJECTED
    assert not (world.root / "staging" / NAME).exists() and lost.model is None
    assert world.budget().used == lost.budget.used == 1    # though its fixture is gone

    digest = world.stage(DRIVER)
    won = world.judge(_model(DRIVER), digest)
    assert won.result.passed, won.result.reason
    assert won.event.outcome == STAGED_PASS
    assert won.settled is not None and won.settled.state == adoption.PASSED
    assert world.budget().used == won.budget.used == 2
    assert contract_author.load_staged(NAME, staging_dir=world.root / "staging").digest == digest
    # The model is held beside the ledger, not merged ahead of its column.
    assert won.model == world.root / "adoption_models" / f"{digest}.py"
    assert won.model.read_text() == _model(DRIVER)

    assert world.specs() == before
    assert world.states() == [adoption.STAGED, adoption.REJECTED,
                              adoption.STAGED, adoption.PASSED]
    [(title, body)] = world.pages
    assert "helped a model pass" in title and digest in body

    # A human promotes it: that settles the column, and the budget stays spent.
    contract_author.promote(
        contract_author.load_staged(NAME, staging_dir=world.root / "staging"),
        approved=True, digest=digest, specs_dir=world.root / "specs")
    world.spec = dataclasses.replace(world.spec, backtests=e2e._backtests())
    settled = world.settle()
    assert settled is not None and settled.state == adoption.ADOPTED
    assert world.budget().used == 2
    # The held model may be judged again on the promoted fixture for nothing.
    assert won.event.candidate_sha in world.budget().judged


def _another_column(files: dict[str, str]) -> None:
    for path in [p for p in files if p.endswith("_fixture.json")]:
        data = json.loads(files[path])
        [state] = data["args"]
        state["readings"].append({**state["readings"][-1], "source": "ext", "series": "EXT.X.W"})
        files[path] = json.dumps(data)


def _an_old_value(files: dict[str, str]) -> None:
    path = min(p for p in files if p.endswith("_fixture.json"))
    data = json.loads(files[path])
    next(r for r in data["args"][0]["readings"] if r["series"] == e2e.TARGET)["value"] = 9.9
    files[path] = json.dumps(data)


def _a_new_value(files: dict[str, str]) -> None:
    path = min(p for p in files if p.endswith("_fixture.json"))
    data = json.loads(files[path])
    next(r for r in data["args"][0]["readings"] if r["series"] == DECOY)["value"] = 0.123
    files[path] = json.dumps(data)


def _an_answer(files: dict[str, str]) -> None:
    files[min(p for p in files if p.endswith("_expect.json"))] = '{"schema": 1, "value": 1.0}'


@pytest.mark.parametrize("tamper", [_another_column, _an_old_value, _a_new_value, _an_answer])
@pytest.mark.parametrize("recorded", [False, True])
def test_any_other_change_is_refused_before_a_judgement(
    world: World, verdicts: Callable[..., list[FeatureContract]],
    tamper: Callable[[dict[str, str]], None], recorded: bool,
) -> None:
    ran = verdicts(None)
    digest = world.stage()
    staged = contract_author.load_staged(NAME, staging_dir=world.root / "staging")
    files = {p: (staged.directory / p).read_text() for p in staged.files}
    tamper(files)
    index = json.loads(files["private.json"])
    for episode in index["episodes"]:      # as careful a forger as there can be
        for key in ("fixture", "expect"):
            episode[f"{key}_sha256"] = staged_exam._sha256(files[episode[key]])
    files["private.json"] = json.dumps(index)
    if recorded:        # even with the manifest and the ledger rewritten to match
        digest = contract_author.stage(
            contract_author.ContractDraft(name=NAME, spec_ref="x", files=files),
            staging_dir=world.root / "staging").digest
        ledger = world.root / "ledger.jsonl"
        [row] = adoption.read_ledger(ledger)
        ledger.unlink()
        adoption.append(ledger, dataclasses.replace(
            row, digest=digest, fixture=adoption.fixture_digest(world.spec.backtests, files)))
    else:
        for path, text in files.items():
            (staged.directory / path).write_text(text)
    with pytest.raises(FixtureRefused):
        world.judge(_model(DECOY), digest)
    assert ran == [] and world.store.events() == [] and world.budget().used == 0


def test_a_wrong_digest_or_source_is_refused_before_a_judgement(
    world: World, verdicts: Callable[..., list[FeatureContract]],
) -> None:
    ran = verdicts(None)
    digest = world.stage()
    for wrong in ("", "f" * 64):
        with pytest.raises(FixtureRefused, match="no column was staged"):
            world.judge(_model(DECOY), wrong)
    with pytest.raises(RequiresHumanApproval, match="approved sources"):
        world.judge(_model(DECOY), digest, approved={})
    relicensed = {"ext": dataclasses.replace(e2e._approved()["ext"], licence_sha256="1" * 64)}
    with pytest.raises(RequiresHumanApproval, match="licence"):
        world.judge(_model(DECOY), digest, approved=relicensed)
    assert ran == [] and world.store.events() == []


def test_what_is_judged_is_a_copy_the_loop_cannot_change(world: World) -> None:
    digest = world.stage()
    with staged_exam.opened(world.spec, digest, approved=e2e._approved(), **world.paths) as exam:
        first = exam.contract.backtests[0]
        for path in (world.root / "staging").rglob("*_fixture.json"):
            path.write_text("{}")
        text = pathlib.Path(first.fixture).read_text()
        assert staged_exam._sha256(text) == first.fixture_sha256
        assert DECOY in text
        assert not pathlib.Path(first.fixture).is_relative_to(world.root / "staging")
        # The same questions, and the budget of the fixture in specs/.
        assert exam.weeks == holdout.weeks_key(world.spec.backtests)
        assert world.budget().digest in exam.carried
    assert not pathlib.Path(first.fixture).exists()


def test_a_spent_budget_judges_nothing_from_staging(
    world: World, verdicts: Callable[..., list[FeatureContract]],
) -> None:
    ran = verdicts("interface")
    digest = world.stage()
    world.store.append(EpisodicEvent(
        cycle_id="1", ts="1", outcome="rolled_back", contract=NAME, reject_gate="backtest",
        candidate_sha="a", holdout_digest=world.budget().digest))
    with pytest.raises(FixtureRefused, match="holdout budget"):
        world.judge(_model(DECOY), digest, default_budget=1)
    assert ran == []


@pytest.mark.parametrize("gate", ["interface", "harness", "backtest_inconclusive"])
def test_a_verdict_not_about_the_column_leaves_it_staged(
    world: World, verdicts: Callable[..., list[FeatureContract]], gate: str,
) -> None:
    verdicts(gate)
    digest = world.stage()
    done = world.judge("x = 1\n", digest)
    assert done.settled is None and world.states() == [adoption.STAGED]
    assert contract_author.load_staged(NAME, staging_dir=world.root / "staging").digest == digest
    assert [e.baseline_sha for e in world.store.events()] == [None]


@pytest.mark.parametrize(("gate", "state"), [("backtest", adoption.REJECTED),
                                             (None, adoption.PASSED)])
def test_a_judgement_cut_short_is_settled_from_its_record(
    world: World, verdicts: Callable[..., list[FeatureContract]],
    monkeypatch: pytest.MonkeyPatch, gate: str | None, state: str,
) -> None:
    verdicts(gate)
    before, digest = world.specs(), world.stage()

    def killed(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(adoption, "settle_staged", killed)
        with pytest.raises(KeyboardInterrupt):
            world.judge(_model(DECOY), digest)
    assert world.specs() == before and world.budget().used == 1
    with pytest.raises(FixtureRefused, match="unsettled"):
        world.judge(_model(DRIVER), digest)
    assert world.budget().used == 1
    settled = world.settle()
    assert settled is not None and settled.state == state
    assert (world.root / "staging" / NAME).exists() == (state == adoption.PASSED)
    assert world.settle() is None and world.specs() == before
    with pytest.raises(FixtureRefused, match="already"):
        world.judge(_model(DECOY), digest)


def test_a_column_that_passed_still_waits_for_its_review(
    world: World, verdicts: Callable[..., list[FeatureContract]],
) -> None:
    verdicts(None)
    digest = world.stage()
    world.judge(_model(DECOY), digest)
    with pytest.raises(adoption.NotYet, match="waits for a review"):
        world.stage(DRIVER)
    # Declining a column that passed drops its staging folder on the next settle.
    adoption.conclude(NAME, world.spec.backtests, source="ext", series=DECOY,
                      state=adoption.REJECTED, reason="declined in review",
                      ledger=world.root / "ledger.jsonl")
    assert world.settle() is None and not (world.root / "staging" / NAME).exists()


def test_a_drop_cut_short_is_finished_and_never_takes_a_later_change(
    world: World, verdicts: Callable[..., list[FeatureContract]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdicts("backtest")
    digest = world.stage()
    with monkeypatch.context() as patch:
        patch.setattr(adoption, "_drop_staged", lambda *_: None)
        world.judge(_model(DECOY), digest)
    assert world.settle() is None and not (world.root / "staging" / NAME).exists()
    later = world.stage(DRIVER)
    adoption._drop_staged(NAME, digest, world.root / "staging")
    assert contract_author.load_staged(NAME, staging_dir=world.root / "staging").digest == later


def test_a_staged_judgement_counts_on_its_weeks_only() -> None:
    row = EpisodicEvent(cycle_id="1", ts="1", outcome=STAGED_PASS, contract="c",
                        candidate_sha="a", holdout_digest="gone", staged_weeks="w")
    again = dataclasses.replace(row, cycle_id="2")
    other = dataclasses.replace(row, cycle_id="3", holdout_digest="gone too")
    assert holdout.spent([row, again], "c", "now", weeks="w") == 1     # a repeat is free
    assert holdout.spent([row, other], "c", "now", weeks="w") == 2     # another input is not
    assert holdout.spent([row], "c", "now", weeks="rotated") == 0
    assert holdout.spent([row], "d", "now", weeks="w") == 0
    unmarked = dataclasses.replace(row, staged_weeks=None)
    assert holdout.spent([unmarked], "c", "now", weeks="w") == 0


@pytest.mark.parametrize("private", [False, True])
def test_the_proposer_sees_a_public_column_in_the_training_split_only(
    world: World, private: bool,
) -> None:
    held = e2e._t(e2e.HELD_OUT[0])
    split = {"schema": 1, "target": e2e.TARGET, "first": e2e.START.date().isoformat(),
             "question_at": (held.replace(hour=1)).isoformat(),
             "state": {"as_of": held.isoformat(), "absent": [],
                       "readings": [e2e._record(e2e.TARGET, w, e2e.PRICE[w])
                                    for w in range(40)]}}
    relative = f"specs/{NAME}/{fixture_columns.TRAINING}"
    (world.root / relative).write_text(json.dumps(split))
    world.spec = dataclasses.replace(
        world.spec, training=load_training(relative, root=world.root))
    pool = [dataclasses.replace(e2e._cand(DECOY, WARNS_AHEAD, 0.6), private=private)]
    staged = adoption.stage(NAME, world.spec.backtests, candidates=pool, page=lambda *_: None,
                            approved=e2e._approved(), **world.paths)
    assert staged is not None
    with staged_exam.opened(world.spec, staged.digest, approved=e2e._approved(),
                            **world.paths) as exam:
        assert exam.contract.training is not None
        assert (DECOY in exam.contract.training.series()) is not private
        assert (DECOY in pathlib.Path(exam.contract.training.path).read_text()) is not private
    assert DECOY not in (world.root / relative).read_text()


def test_the_command_refuses_without_a_merged_model(tmp_path: pathlib.Path,
                                                    world: World) -> None:
    import argparse

    args = argparse.Namespace(nothing_merged=False, incumbent=str(tmp_path / "none.py"))
    with pytest.raises(FixtureRefused, match="no merged model"):
        staged_exam._incumbent(args, world.spec)
    args.nothing_merged = True
    assert staged_exam._incumbent(args, world.spec) is None


def test_the_module_is_forbidden_to_the_loop() -> None:
    assert policy.classify("sis/staged_exam.py") is policy.ChangeTier.FORBIDDEN


def test_staged_exam_refuses_memorised_weeks_before_gauntlet_with_no_episodic_row(
    world: World, verdicts: Callable[..., list[FeatureContract]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-384 (L110): under proposer.memorised_weeks=refuse, judge() checks
    # memorised.refusal upfront and writes zero spurious rolled_back rows.
    from sis import memorised

    ran = verdicts(None)
    digest = world.stage()
    monkeypatch.setattr(memorised, "refusal", lambda *a, **k: "too few weeks after cutoff")
    with pytest.raises(FixtureRefused, match="too few weeks after cutoff"):
        world.judge(_model(DECOY), digest)
    assert ran == [] and world.store.events() == []
