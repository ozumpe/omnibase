"""OMNI-147 end to end: the loop builds a Class-2 feature from its spec.

Its own module and a fresh cluster. ``roman`` is registered by bootstrap; the
variants below are registered by the tests themselves, each with its own
target path (the registry's key), so their features never meet.
"""

from __future__ import annotations

import os
import pathlib
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from sis import gauntlet, org, roles  # noqa: E402
from sis.backtest import Backtest, BacktestSkill, TailBudget  # noqa: E402
from sis.contract import ROMAN, FeatureContract  # noqa: E402
from sis.paths import PROJECT_ROOT  # noqa: E402
from sis.policy import DEFAULT_TARGET_PATHS  # noqa: E402
from tests.test_backtest import _write_expect, _write_fixture  # noqa: E402

_STUB = (PROJECT_ROOT / "runtime/candidates/roman.py").read_text(encoding="utf-8")
_BROKEN = _STUB.replace('return "".join(parts)', 'return "".join(parts).lower()')


@pytest.fixture(scope="module")
def workdir() -> Iterator[pathlib.Path]:
    # Temporary targets live inside PROJECT_ROOT/runtime/ so policy.classify()
    # can authorise them as SOFT (paths outside the repo are FORBIDDEN, OMNI-262).
    with tempfile.TemporaryDirectory(
        dir=PROJECT_ROOT / "runtime", prefix="_test_class2_"
    ) as tmp:
        yield pathlib.Path(tmp)


def _target_rel(workdir: pathlib.Path, name: str) -> str:
    return (workdir / f"{name}.py").relative_to(PROJECT_ROOT).as_posix()


@pytest.fixture(scope="module")
def handles(workdir: pathlib.Path) -> Iterator[dict[str, Any]]:
    # The rebuilt variant's target must be SOFT for its PR to open; read by the
    # actors when they are created.
    before = os.environ.get("SIS_TARGET_PATHS")
    os.environ["SIS_TARGET_PATHS"] = ",".join(
        [*DEFAULT_TARGET_PATHS, _target_rel(workdir, "roman_broken"),
         _target_rel(workdir, "roman_retrained"), _target_rel(workdir, "forecast_better")])
    ray.shutdown()
    try:
        yield org.bootstrap()
    finally:
        ray.shutdown()
        if before is None:
            os.environ.pop("SIS_TARGET_PATHS", None)
        else:
            os.environ["SIS_TARGET_PATHS"] = before


def _register(handles: dict[str, Any], workdir: pathlib.Path, name: str, *,
              built: str | None = None, answer: str = _STUB) -> str:
    """A copy of ``roman`` under *name*: its target file holds *built* (or does
    not exist), and the stub proposer answers *answer*."""
    target = workdir / f"{name}.py"
    if built is not None:
        target.write_text(built, encoding="utf-8")
    stub = workdir / f"{name}_stub.py"
    stub.write_text(answer, encoding="utf-8")
    ray.get(handles["SelfModel"].register_contract.remote(
        replace(ROMAN, name=name, entry_module=_target_rel(workdir, name),
                stub_candidate_path=str(stub), invariant_examples=10)))
    return name


def test_a_feature_is_built_from_its_spec_and_proposed_in_one_pr(
    handles: dict[str, Any],
) -> None:
    sm, ws = handles["SelfModel"], handles["Workspace"]
    result = org.run_cycle(handles, "Roman numerals", "Convert to and from roman numerals.",
                           contract_name="roman")
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert result["contract"] == "roman"
    assert result["candidate_latency"] is None, "a built feature has no timings"
    pr = ray.get(ws.get_pr.remote(result["pr_id"], "runtime/roman.py"))
    assert pr.title.startswith("Build roman: 1 step"), pr.title
    assert pr.artifact == _STUB
    assert ray.get(sm.feature.remote("roman")) is None, "the next feature starts fresh"
    assert ray.get(sm.plan.remote("roman")) is None


def test_a_rejected_attempt_is_remembered_for_the_next_one(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # The feature has no branch until an attempt passes, and its reasons are
    # what the next prompt needs most.
    name = _register(handles, workdir, "roman_wrong", answer=_BROKEN)
    sm = handles["SelfModel"]

    first = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert first["status"] == "rolled_back"
    assert first["reason"] == "acceptance tests failed", first["reason"]
    feature = ray.get(sm.feature.remote(name))
    assert feature["steps"] == [] and feature["attempts"] == [
        "rejected: acceptance tests failed"]

    second = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert second["status"] == "rolled_back"
    assert second["story_id"] == first["story_id"], "one plan for the whole feature"
    assert len(ray.get(sm.feature.remote(name))["attempts"]) == 2


def _filed(ws: Any) -> int:
    return sum(1 for e in ray.get(ws.events.remote())
               if e.get("event") in ("issue.created", "page.created"))


def test_a_feature_already_built_is_the_target_converging(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    name = _register(handles, workdir, "roman_built", built=_STUB)
    ws = handles["Workspace"]
    before = _filed(ws)
    result = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert result["status"] == "no_gain", result.get("reason")
    assert result["reason"].startswith("already built:")
    assert result["cost_usd"] == 0.0, "nothing was proposed"
    # OMNI-149 (L52): checked before planning, so nothing is filed for it.
    assert _filed(ws) == before, "a built feature's check filed pages or issues"
    assert ray.get(handles["SelfModel"].plan.remote(name)) is None
    # OMNI-150 (L53): no model was called, so none is recorded.
    assert result["model"] is None


def test_a_plan_made_for_a_built_feature_is_closed_not_left_in_progress(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # A plan can exist before the check sees the feature built (one made by
    # an earlier run, say). Its story is closed and the plan cleared (L52).
    from sis.ports import IssueStatus, IssueType

    name = _register(handles, workdir, "roman_planned", built=_STUB)
    ws, sm = handles["Workspace"], handles["SelfModel"]
    story = ray.get(ws.create_issue.remote(IssueType.STORY, "Implement: roman", None))
    ray.get(sm.set_plan.remote(name, {"spec_id": "SPEC-9", "epic_id": "EPIC-9",
                                      "feature_story_id": str(story.id)}))
    result = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert result["status"] == "no_gain" and result["story_id"] == str(story.id)
    assert ray.get(ws.get_issue.remote(str(story.id))).status == IssueStatus.DONE
    assert ray.get(sm.plan.remote(name)) is None


def test_a_built_feature_that_now_fails_its_spec_is_rebuilt(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # Its spec changed, say: the module that was built fails a gate now. The
    # reason is the first note of the rebuild, and the rebuild is proposed.
    name = _register(handles, workdir, "roman_broken", built=_BROKEN)
    result = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    pr = ray.get(handles["Workspace"].get_pr.remote(result["pr_id"],
                                                    _target_rel(workdir, name)))
    assert pr.title.startswith(f"Build {name}: 1 step") and pr.artifact == _STUB


def test_a_retrain_of_a_built_feature_proposes_rather_than_converging(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # OMNI-237: the model-error trigger asks for a better model. A built one
    # that passes its gates is where the retrain starts, not "nothing to build".
    retrained = _STUB + "\n# retrained\n"
    name = _register(handles, workdir, "roman_retrained", built=_STUB, answer=retrained)
    plain = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert plain["status"] == "no_gain" and plain["proposed"] is False
    result = org.run_cycle(handles, "Roman numerals", "Retrain.", contract_name=name,
                           retrain=True)
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")
    assert result["proposed"] is True
    pr = ray.get(handles["Workspace"].get_pr.remote(result["pr_id"],
                                                    _target_rel(workdir, name)))
    assert pr.artifact == retrained


def test_a_retrain_that_proposes_the_built_module_again_is_no_change(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    name = _register(handles, workdir, "roman_same", built=_STUB)
    result = org.run_cycle(handles, "Roman numerals", "Retrain.", contract_name=name,
                           retrain=True)
    assert result["proposed"] is True
    assert result["reason"].startswith("no change: the retrain proposed the merged module"), \
        result["reason"]
    assert result["status"] not in ("verified_awaiting_human_merge", "error")


def test_a_retrain_that_differs_from_the_built_module_only_in_whitespace_is_no_change(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # OMNI-253: compared unstripped, one trailing newline more was a "new"
    # model that went on to the held-out weeks and could open a PR.
    name = _register(handles, workdir, "roman_newline", built=_STUB, answer=_STUB + "\n\n")
    result = org.run_cycle(handles, "Roman numerals", "Retrain.", contract_name=name,
                           retrain=True)
    assert result["reason"].startswith("no change: the retrain proposed the merged module"), \
        result["reason"]
    assert result["status"] not in ("verified_awaiting_human_merge", "error")


def test_a_retrain_whose_proposer_failed_proposed_nothing(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # OMNI-254: a proposer error (a 429, a 5xx, a dropped connection) returned
    # proposed=True, so it burned a futility strike and marked the firing acted
    # on, which silenced the breach on every later box.
    target = workdir / "roman_no_answer.py"
    target.write_text(_STUB, encoding="utf-8")
    ray.get(handles["SelfModel"].register_contract.remote(
        replace(ROMAN, name="roman_no_answer", entry_module=str(target),
                stub_candidate_path=str(workdir / "never_written.py"))))
    result = org.run_cycle(handles, "Roman numerals", "Retrain.",
                           contract_name="roman_no_answer", retrain=True)
    assert result["status"] == "error", result
    assert result["proposed"] is False


def test_every_cycle_result_carries_the_id_its_record_is_written_under(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # OMNI-255: the futility stop records a retrain under the cycle's own id;
    # the spec id it used is shared by every cycle of an open plan.
    from sis import episodic

    name = _register(handles, workdir, "roman_cycle_id", built=_STUB)
    first = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    second = org.run_cycle(handles, "Roman numerals", "As specified.", contract_name=name)
    assert first.get("cycle_id") and second.get("cycle_id"), (first, second)
    assert first["cycle_id"] != second["cycle_id"]
    assert episodic.event_from_cycle_result(first).cycle_id == first["cycle_id"]


def test_the_serve_canary_is_refused_for_a_feature(handles: dict[str, Any]) -> None:
    with pytest.raises(RuntimeError, match="cannot judge contract 'roman'"):
        org.run_cycle(handles, "Roman numerals", "As specified.", contract_name="roman",
                      canary_backend="serve")


# --- a merged forecast the gate cannot confirm (OMNI-216) -----------------------

# Off by 9 on every third week: a fifth better than the baseline on average, and
# the weeks disagree too much to be sure of a tenth.
_UNSURE = "def forecast(n: int) -> float:\n    return 100.0 + n + (9.0 if n % 3 == 0 else 0.0)\n"


def _register_forecast(handles: dict[str, Any], workdir: pathlib.Path, name: str,
                       answer: str) -> str:
    exam = workdir / name
    exam.mkdir()
    (exam / "oracle.py").write_text(
        "def base(n):\n    return 100.0 + n + (4.5 if n % 2 else 3.5)\n", encoding="utf-8")
    (exam / "tests.py").write_text(
        "from target import forecast\n\n\ndef test_it() -> None:\n"
        "    assert forecast(1) > 0\n", encoding="utf-8")
    (exam / "stub.py").write_text(answer, encoding="utf-8")
    (workdir / f"{name}.py").write_text(_UNSURE, encoding="utf-8")
    weeks = []
    for n in range(40):
        weeks.append(Backtest(name=f"week{n}", fixture=_write_fixture(exam / f"f{n}.json", [n]),
                              expect=_write_expect(exam / f"e{n}.json", 100.0 + n)))
    ray.get(handles["SelfModel"].register_contract.remote(FeatureContract(
        name=name, spec_ref="X", entry="forecast", entry_module=_target_rel(workdir, name),
        acceptance_tests=str(exam / "tests.py"), public_api=("forecast",),
        oracle_path=str(exam / "oracle.py"), stub_candidate_path=str(exam / "stub.py"),
        backtests=tuple(weeks),
        skill=BacktestSkill("base", 0.10, confidence=0.95, tail=TailBudget(0.10, 0.05)))))
    return name


def test_an_unconfirmed_merged_model_is_only_replaced_by_a_better_one(
    handles: dict[str, Any], workdir: pathlib.Path,
) -> None:
    # Steadier, so the interval confirms it against the baseline, but worse on
    # average than the merged model: it used to be accepted in its place.
    name = _register_forecast(handles, workdir, "forecast_worse",
                              "def forecast(n: int) -> float:\n    return 103.3 + n\n")
    result = org.run_cycle(handles, "Forecast", "As specified.", contract_name=name)
    assert result["status"] == "rolled_back", result.get("reason")
    assert "did not beat the merged model" in result["reason"]
    # Still a retrain for a later cycle that does not say so itself.
    assert ray.get(handles["SelfModel"].feature.remote(name))["retrain"] is True

    name = _register_forecast(handles, workdir, "forecast_better",
                              "def forecast(n: int) -> float:\n    return 101.0 + n\n")
    result = org.run_cycle(handles, "Forecast", "As specified.", contract_name=name)
    assert result["status"] == "verified_awaiting_human_merge", result.get("reason")


def test_a_cycle_judges_the_merged_module_once(monkeypatch: pytest.MonkeyPatch) -> None:
    judged: list[str] = []

    def _validate(source: str, **_: Any) -> gauntlet.Result:
        judged.append(source)
        return gauntlet.Result(passed=False, reason="r")

    monkeypatch.setattr(gauntlet, "validate", _validate)
    _SWE = roles.SWE.__ray_metadata__.modified_class
    swe = _SWE.__new__(_SWE)
    swe._standing = (ROMAN.name, roles._sha("a"), gauntlet.Result(passed=False, reason="kept"))
    assert swe._judge_standing(ROMAN, "a").reason == "kept" and judged == []
    assert swe._judge_standing(ROMAN, "a").reason == "r" and judged == ["a"]   # taken once
    swe._standing = (ROMAN.name, roles._sha("a"), gauntlet.Result(passed=False, reason="kept"))
    assert swe._judge_standing(ROMAN, "b").reason == "r"                       # another module
