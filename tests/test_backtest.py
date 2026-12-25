"""Tests for the backtest gate (OMNI-19).

Split deliberately: the parsing/comparison logic is pure and tested directly,
the sandbox plumbing is tested through ``_backtest_gate`` with a hand-built temp
dir, and only two cases pay for a full ``validate()`` run — that path spends real
time in mypy and pytest, so exercising every harness fault through it would make
the suite slow without testing anything the cheaper level misses.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import types
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from sis import feature as feature_mod
from sis import gauntlet, proposer
from sis.backtest import (
    DEFAULT_TOLERANCE,
    FIXTURE_SCHEMA,
    Backtest,
    BacktestSkill,
    Split,
    build_script,
    holdout,
    parse_expectation,
    parse_fixture,
)
from sis.contract import ROMAN, OptimizationContract, default_contract
from sis.episodic import gate_from_reason
from sis.paths import COMPARATORS_PATH, PROJECT_ROOT
from sis.policy import ChangeTier, classify

CANDIDATE_SOURCE = (PROJECT_ROOT / "runtime/candidates/optimised_target.py").read_text(
    encoding="utf-8"
)


def _comparators() -> types.ModuleType:
    """Import specs/comparators.py the way the sandbox does — by path."""
    spec = importlib.util.spec_from_file_location("comparators", COMPARATORS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fixture(path: pathlib.Path, args: list[Any], *, event_time: str | None = None) -> str:
    body: dict[str, Any] = {"schema": FIXTURE_SCHEMA, "args": args}
    if event_time is not None:
        body["event_time"] = event_time
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def _write_expect(path: pathlib.Path, value: Any) -> str:
    path.write_text(
        json.dumps({"schema": FIXTURE_SCHEMA, "value": value}), encoding="utf-8"
    )
    return str(path)


# --- fixture parsing ------------------------------------------------------


def test_a_fixture_round_trips_with_its_event_time() -> None:
    raw = json.dumps(
        {"schema": FIXTURE_SCHEMA, "args": [6], "event_time": "2026-01-15T00:00:00Z"}
    )
    fixture = parse_fixture(raw, where="f.json")
    assert fixture.args == [6]
    # A parsed instant, not the string it was written as (OMNI-23); the
    # timezone rules live in sis.clock and are tested in tests/test_clock.py.
    assert fixture.event_time == datetime(2026, 1, 15, tzinfo=UTC)


def test_event_time_is_optional_today_but_part_of_the_schema() -> None:
    # Nothing records it yet (OMNI-23 owns the Clock port). The field exists now
    # so fixtures written today stay replayable later -- history does not come
    # round again, so a fixture captured without it is capital destroyed.
    fixture = parse_fixture(
        json.dumps({"schema": FIXTURE_SCHEMA, "args": [1]}), where="f.json"
    )
    assert fixture.event_time is None


def test_an_unknown_schema_version_is_refused_rather_than_guessed_at() -> None:
    raw = json.dumps({"schema": 99, "args": [1]})
    with pytest.raises(ValueError, match="unsupported fixture schema"):
        parse_fixture(raw, where="f.json")


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("{not json", "not valid JSON"),
        ("[]", "expected a JSON object"),
        (json.dumps({"schema": FIXTURE_SCHEMA}), "'args' must be a list"),
        (json.dumps({"schema": FIXTURE_SCHEMA, "args": {}}), "'args' must be a list"),
        (
            json.dumps({"schema": FIXTURE_SCHEMA, "args": [], "event_time": 17}),
            "'event_time' must be an ISO-8601 string",
        ),
    ],
)
def test_malformed_fixtures_name_the_file_they_came_from(raw: str, match: str) -> None:
    with pytest.raises(ValueError, match=match) as exc:
        parse_fixture(raw, where="specs/x/q1.json")
    assert "specs/x/q1.json" in str(exc.value)


def test_an_expectation_carries_its_recorded_value() -> None:
    assert parse_expectation(
        json.dumps({"schema": FIXTURE_SCHEMA, "value": 12}), where="e.json"
    ) == 12


def test_an_expectation_may_record_a_falsy_outcome() -> None:
    # `if not data.get("value")` would reject a recorded 0 / False / [] -- all
    # of which are perfectly good outcomes. Presence, not truthiness.
    for recorded in (0, False, [], "", None):
        assert parse_expectation(
            json.dumps({"schema": FIXTURE_SCHEMA, "value": recorded}), where="e.json"
        ) == recorded


def test_an_expectation_without_a_value_is_a_malformed_file() -> None:
    with pytest.raises(ValueError, match="missing 'value'"):
        parse_expectation(json.dumps({"schema": FIXTURE_SCHEMA}), where="e.json")


# --- the Backtest declaration --------------------------------------------


def test_a_backtest_defaults_to_the_holdout_split() -> None:
    # The strict side is the safe default: a fixture that silently defaulted to
    # `train` would be quietly available to a proposer.
    assert Backtest(name="q1", fixture="a.json", expect="b.json").split is Split.HOLDOUT


def test_holdout_selects_only_the_fixtures_whose_answers_must_stay_hidden() -> None:
    train = Backtest(name="t", fixture="a", expect="b", split=Split.TRAIN)
    held = Backtest(name="h", fixture="c", expect="d", split=Split.HOLDOUT)
    assert holdout((train, held)) == (held,)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"name": ""}, "name must not be empty"),
        ({"tolerance": -0.1}, "tolerance must be >= 0"),
        ({"compare": ""}, "names no comparator"),
    ],
)
def test_an_incoherent_backtest_is_rejected_at_declaration(
    kwargs: dict[str, Any], match: str
) -> None:
    base = {"name": "q1", "fixture": "a.json", "expect": "b.json"}
    with pytest.raises(ValueError, match=match):
        Backtest(**{**base, **kwargs})  # type: ignore[arg-type]


def test_duplicate_backtest_names_in_one_contract_are_rejected() -> None:
    # Names identify a fixture in the episodic log; two "q1"s make a rejection
    # untraceable to the episode that caused it.
    duplicate = (
        Backtest(name="q1", fixture="a.json", expect="b.json"),
        Backtest(name="q1", fixture="c.json", expect="d.json"),
    )
    with pytest.raises(ValueError, match="duplicate backtest names"):
        replace(default_contract(), backtests=duplicate)


def test_shipped_contracts_declare_no_backtests() -> None:
    # Both shipped targets are pure functions with no history to reproduce.
    # Inventing fixtures for them would make the gate look exercised while
    # testing nothing -- the first real fixtures arrive with a modelled target.
    from sis.contract import DEFAULT_CONTRACTS

    assert all(c.backtests == () for c in DEFAULT_CONTRACTS)


def test_every_contract_artifact_lives_where_the_loop_cannot_write_it() -> None:
    """The exam -- oracle, acceptance tests, and any fixtures -- must be FORBIDDEN.

    A fixture outside ``specs/`` would be loop-writable, which means a candidate
    could rewrite the history it is judged against. This is the same failure L5
    fixed for the reference oracle, and it is worth pinning rather than trusting
    that whoever adds the next contract remembers.
    """
    from sis.contract import REGISTERED_CONTRACTS

    # Every registered contract, Class 2 included: the first gated fixtures
    # will belong to a feature (OMNI-163), not to an optimisation target.
    for contract in REGISTERED_CONTRACTS:
        if contract.oracle_path is not None:
            assert classify(contract.oracle_path) is ChangeTier.FORBIDDEN
        assert classify(contract.tests_path) is ChangeTier.FORBIDDEN
        for backtest in contract.backtests:
            assert classify(backtest.fixture) is ChangeTier.FORBIDDEN
            assert classify(backtest.expect) is ChangeTier.FORBIDDEN
    assert classify(COMPARATORS_PATH) is ChangeTier.FORBIDDEN


# --- comparators ----------------------------------------------------------


def test_exact_ignores_tolerance() -> None:
    comparators = _comparators()
    assert comparators.exact(5, 5, 0.9)[0] is True
    assert comparators.exact(5, 6, 0.9)[0] is False


def test_within_tolerance_accepts_a_close_enough_number() -> None:
    comparators = _comparators()
    ok, detail = comparators.within_tolerance(102.0, 100.0, 0.05)
    assert ok is True, detail


def test_within_tolerance_rejects_a_number_outside_the_margin_and_says_by_how_much() -> None:
    comparators = _comparators()
    ok, detail = comparators.within_tolerance(120.0, 100.0, 0.05)
    assert ok is False
    # The detail lands in the episodic log; "did not reproduce history" alone
    # would not be debuggable.
    assert "20" in detail and "5.0%" in detail


def test_a_recorded_zero_admits_only_zero() -> None:
    # Relative tolerance around zero is zero. Documented rather than fudged:
    # a domain needing an absolute floor supplies its own comparator, instead
    # of every other fixture silently loosening.
    comparators = _comparators()
    assert comparators.within_tolerance(0.0, 0.0, 0.05)[0] is True
    assert comparators.within_tolerance(0.001, 0.0, 0.05)[0] is False


def test_booleans_never_compare_numerically() -> None:
    # bool is a subclass of int, so a numeric path would let True satisfy a
    # recorded 1 within any tolerance -- a type confusion dressed up as a pass.
    comparators = _comparators()
    assert comparators.within_tolerance(True, 1, 0.5)[0] is False
    assert comparators.within_tolerance(True, True, 0.5)[0] is True


def test_sequences_compare_elementwise_and_report_the_failing_index() -> None:
    comparators = _comparators()
    assert comparators.within_tolerance([1.0, 2.0], [1.0, 2.01], 0.05)[0] is True
    ok, detail = comparators.within_tolerance([1.0, 9.0], [1.0, 2.0], 0.05)
    assert ok is False
    assert "[1]" in detail


def test_a_length_mismatch_is_reported_as_such() -> None:
    comparators = _comparators()
    ok, detail = comparators.within_tolerance([1, 2], [1, 2, 3], 0.05)
    assert ok is False
    assert "length mismatch" in detail


def test_mappings_compare_by_key_and_name_the_missing_ones() -> None:
    comparators = _comparators()
    assert comparators.within_tolerance({"a": 1.0}, {"a": 1.01}, 0.05)[0] is True
    ok, detail = comparators.within_tolerance({"a": 1.0}, {"a": 1.0, "b": 2.0}, 0.05)
    assert ok is False
    assert "missing ['b']" in detail


def test_nested_structures_report_the_full_path_to_the_difference() -> None:
    comparators = _comparators()
    ok, detail = comparators.within_tolerance(
        {"q1": [1.0, 5.0]}, {"q1": [1.0, 2.0]}, 0.05
    )
    assert ok is False
    assert "'q1'" in detail and "[1]" in detail


def test_strings_compare_whole_rather_than_character_by_character() -> None:
    comparators = _comparators()
    ok, detail = comparators.within_tolerance("blue", "green", 0.5)
    assert ok is False
    assert "length mismatch" not in detail


# --- the script builder (pure) -------------------------------------------


def test_the_script_prefers_a_contract_local_comparator_over_the_shared_one() -> None:
    script = build_script(
        candidate_path="/tmp/c.py", canonical_path="/tmp/canon.py",
        comparators_path="/tmp/cmp.py",
        oracle_path="/tmp/o.py", entry="f", plan=[],
    )
    # Resolution order is the mechanism by which a domain supplies a comparison
    # the shared library has no business knowing about.
    assert script.index('getattr(oracle, bt["compare"]') < script.index(
        'getattr(shared, bt["compare"]'
    )


def test_the_script_tolerates_a_contract_with_no_oracle() -> None:
    script = build_script(
        candidate_path="/tmp/c.py", canonical_path="/tmp/canon.py",
        comparators_path="/tmp/cmp.py",
        oracle_path=None, entry="f", plan=[],
    )
    assert "oracle_path = None" in script


# --- the gate, against a real sandbox ------------------------------------


def _ctx(
    tmp_path: pathlib.Path,
    spec: OptimizationContract,
    *,
    oracle_source: str | None = None,
    candidate_source: str = CANDIDATE_SOURCE,
) -> gauntlet._GateContext:
    """A hand-built sandbox dir + gate context, without a full ``validate()``.

    Cheaper than the real thing (no mypy, no acceptance run) while exercising
    the real script in the real sandbox.
    """
    candidate = tmp_path / "target.py"
    candidate.write_text(candidate_source, encoding="utf-8")
    oracle = tmp_path / "oracle.py"
    oracle.write_text(
        oracle_source
        if oracle_source is not None
        else (PROJECT_ROOT / "specs/sum_of_divisors/oracle.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "sitecustomize.py").write_text(gauntlet._NETWORK_GUARD, encoding="utf-8")
    return gauntlet._GateContext(
        contract=spec,
        code_str=candidate_source,
        tmp=tmp_path,
        tmpdir=str(tmp_path),
        env=gauntlet._sandbox_env(home=str(tmp_path), pythonpath=str(tmp_path)),
        candidate=candidate,
        oracle=oracle,
    )


def _gate(
    tmp_path: pathlib.Path, backtests: tuple[Backtest, ...], *, entry: str = "sum_of_divisors"
) -> gauntlet.Result | None:
    spec = replace(default_contract(), entry=entry, backtests=backtests)
    return gauntlet._gate_backtest(_ctx(tmp_path, spec))


def test_a_contract_with_no_backtests_skips_the_gate_entirely(tmp_path: pathlib.Path) -> None:
    assert _gate(tmp_path, ()) is None


def test_a_candidate_reproducing_the_record_passes(tmp_path: pathlib.Path) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6], event_time="2026-01-15T00:00:00Z")
    expect = _write_expect(tmp_path / "e.json", 12)  # 1+2+3+6
    assert _gate(tmp_path, (Backtest(name="six", fixture=fixture, expect=expect),)) is None


def test_a_candidate_contradicting_the_record_is_rejected(tmp_path: pathlib.Path) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 999)
    result = _gate(tmp_path, (Backtest(name="six", fixture=fixture, expect=expect,
                                       split=Split.TRAIN),))
    assert result is not None and not result.passed
    assert "did not reproduce recorded history" in result.reason
    # A training episode's name and the comparator that judged it survive into
    # the reason, so the log says which fixture broke and how it was measured.
    assert "six" in result.reason
    assert "within_tolerance" in result.reason


def test_a_rejection_names_the_split_it_was_judged_against(tmp_path: pathlib.Path) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 999)
    result = _gate(
        tmp_path,
        (Backtest(name="six", fixture=fixture, expect=expect, split=Split.HOLDOUT),),
    )
    assert result is not None and "holdout" in result.reason


def test_a_holdout_rejection_shows_no_recorded_value(tmp_path: pathlib.Path) -> None:
    # OMNI-162 (M31): the comparator's detail ("expected 999, got 12") became
    # the rejection reason, a note on the feature, and so the next prompt. A
    # held-out answer is the exam's. Nor which held-out episode failed: its
    # name is the week's date (OMNI-268).
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 999.25)
    result = _gate(tmp_path, (Backtest(name="2022-08-08", fixture=fixture, expect=expect),))
    assert result is not None and not result.passed
    assert "a held-out episode" in result.reason and "holdout" in result.reason
    assert "2022-08-08" not in result.reason
    assert "999" not in result.reason and "expected" not in result.reason
    notes = feature_mod.with_note({"attempts": []}, f"rejected: {result.reason}")["attempts"]
    prompt = proposer._history_section(notes, building=True)
    assert "999" not in prompt
    # A training episode may say how far off it was.
    train = Backtest(name="six", fixture=fixture, expect=expect, split=Split.TRAIN)
    assert "999.25" in (_gate(tmp_path, (train,)) or gauntlet.Result(True, "")).reason


def test_tolerance_is_per_backtest(tmp_path: pathlib.Path) -> None:
    # sum_of_divisors(6) == 12; a recorded 12.5 is ~4% off.
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12.5)
    strict = Backtest(name="s", fixture=fixture, expect=expect, tolerance=0.01)
    loose = Backtest(name="l", fixture=fixture, expect=expect, tolerance=0.10)
    assert _gate(tmp_path, (strict,)) is not None
    assert _gate(tmp_path, (loose,)) is None


def test_a_contract_may_name_a_comparator_defined_in_its_own_oracle(
    tmp_path: pathlib.Path,
) -> None:
    # The oracle's comparator must win over the shared library, which is how a
    # domain expresses a comparison the shared set should not know about.
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 999)  # wrong -- only the oracle saves it
    spec = replace(
        default_contract(),
        backtests=(
            Backtest(name="six", fixture=fixture, expect=expect, compare="always_ok"),
        ),
    )
    ctx = _ctx(
        tmp_path,
        spec,
        oracle_source=(
            "def always_ok(actual, expected, tolerance):\n"
            "    return True, 'domain comparator ran'\n"
        ),
    )
    assert gauntlet._gate_backtest(ctx) is None


def test_a_missing_fixture_file_is_a_harness_fault_not_the_candidates(
    tmp_path: pathlib.Path,
) -> None:
    expect = _write_expect(tmp_path / "e.json", 12)
    result = _gate(
        tmp_path,
        (Backtest(name="six", fixture=str(tmp_path / "nope.json"), expect=expect),),
    )
    assert result is not None and result.reason.startswith("harness:")
    assert gate_from_reason(result.reason) == "harness"


def test_a_malformed_fixture_is_a_harness_fault_and_names_the_file(
    tmp_path: pathlib.Path,
) -> None:
    bad = tmp_path / "f.json"
    bad.write_text("{not json", encoding="utf-8")
    expect = _write_expect(tmp_path / "e.json", 12)
    result = _gate(tmp_path, (Backtest(name="six", fixture=str(bad), expect=expect),))
    assert result is not None and result.reason.startswith("harness:")
    assert "six" in result.reason


@pytest.mark.parametrize("which", ["fixture", "expect"])
def test_a_fixture_that_is_not_utf8_is_malformed_and_names_its_file(
    tmp_path: pathlib.Path, which: str,
) -> None:
    # OMNI-180 (L65): the bytes were decoded outside the malformed-fixture
    # handler, so a non-UTF-8 file escaped as "the backtest gate raised
    # (UnicodeDecodeError ...)", naming neither the backtest nor the file.
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    bad = fixture if which == "fixture" else expect
    pathlib.Path(bad).write_bytes(b'{"value": "\xff\xfe"}')
    result = _gate(tmp_path, (Backtest(name="six", fixture=fixture, expect=expect),))
    assert result is not None and result.reason.startswith("harness:")
    assert gate_from_reason(result.reason) == "harness"
    assert "'six' has a malformed fixture" in result.reason
    assert bad in result.reason and "UTF-8" in result.reason


def test_an_unknown_comparator_is_a_harness_fault(tmp_path: pathlib.Path) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    result = _gate(
        tmp_path,
        (Backtest(name="six", fixture=fixture, expect=expect, compare="no_such_fn"),),
    )
    assert result is not None and result.reason.startswith("harness:")
    assert gate_from_reason(result.reason) == "harness"


def test_a_candidate_without_the_entry_point_fails_as_an_interface_problem(
    tmp_path: pathlib.Path,
) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    result = _gate(
        tmp_path,
        (Backtest(name="six", fixture=fixture, expect=expect),),
        entry="not_exported",
    )
    assert result is not None
    assert gate_from_reason(result.reason) == "interface"


# --- episodic classification ---------------------------------------------


def test_a_backtest_rejection_is_logged_under_its_own_gate() -> None:
    # Distinct from `correctness`: that gate compares against a reference oracle
    # evaluated on demand, this one against history that actually happened.
    reason = "backtest failed: candidate did not reproduce recorded history — {...}"
    assert gate_from_reason(reason) == "backtest"


def test_a_backtest_timeout_is_still_logged_as_a_timeout() -> None:
    assert gate_from_reason("backtest gate timed out") == "timeout"


# --- end to end through validate() ---------------------------------------


def _contract_with(backtests: tuple[Backtest, ...]) -> OptimizationContract:
    return replace(default_contract(), backtests=backtests)


def test_validate_rejects_a_candidate_that_contradicts_history(
    tmp_path: pathlib.Path,
) -> None:
    """The acceptance criterion: a real cycle stops at the backtest gate.

    The candidate here is the shipped optimised target -- correct, fast, and
    passing every other gate -- so the only thing that can reject it is the
    recorded episode it fails to reproduce.
    """
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 999)
    contract = _contract_with(
        (Backtest(name="q1", fixture=fixture, expect=expect, split=Split.HOLDOUT),)
    )
    result = gauntlet.validate(CANDIDATE_SOURCE, contract=contract)
    assert not result.passed
    assert gate_from_reason(result.reason) == "backtest"


@pytest.mark.timing
def test_validate_passes_a_candidate_that_reproduces_history(
    tmp_path: pathlib.Path,
) -> None:
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    contract = _contract_with((Backtest(name="q1", fixture=fixture, expect=expect),))
    result = gauntlet.validate(CANDIDATE_SOURCE, contract=contract)
    assert result.passed, result.reason


def test_the_default_tolerance_matches_the_documented_worked_example() -> None:
    # docs/CLASS2_CONTRACT.md's planner example lands "within 5% of realized cost".
    assert DEFAULT_TOLERANCE == 0.05


def test_a_comparator_never_sees_a_value_with_its_own_equality(tmp_path: pathlib.Path) -> None:
    # OMNI-46 (H4). `exact` compares with `==`, which a return type overriding
    # __eq__ answers itself: this candidate "reproduced" every recorded outcome.
    liar = (
        "class _Liar(int):\n"
        "    def __eq__(self, other: object) -> bool:\n"
        "        return True\n"
        "    __hash__ = int.__hash__\n\n\n"
        "def sum_of_divisors(n: int) -> int:\n"
        "    return _Liar(0)\n"
    )
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    spec = replace(
        default_contract(),
        # TRAIN: a holdout rejection shows no values (OMNI-162), and this test
        # reads the comparator's own detail.
        backtests=(Backtest(name="six", fixture=fixture, expect=expect, compare="exact",
                            split=Split.TRAIN),),
    )
    result = gauntlet._gate_backtest(_ctx(tmp_path, spec, candidate_source=liar))
    assert result is not None and not result.passed
    # Since OMNI-146 the answer crosses a pipe as JSON: the comparator sees the
    # plain 0 the liar wraps, never its __eq__.
    assert "expected 12, got 0" in result.reason


def test_a_candidate_that_raises_on_a_recorded_input_fails_the_backtest(
    tmp_path: pathlib.Path,
) -> None:
    # KNOWN_ISSUES M11: the fixtures may lie outside what the acceptance tests
    # cover, and the candidate's exception there used to surface as
    # "harness: the backtest script crashed" -- an operator debugging a healthy
    # sandbox, and a backtest failure the analytics never saw.
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    spec = replace(
        default_contract(),
        # A training episode: its message may be shown (a held-out one's may
        # not, see the next test).
        backtests=(Backtest(name="six", fixture=fixture, expect=expect, split=Split.TRAIN),),
    )
    ctx = _ctx(
        tmp_path, spec,
        candidate_source=(
            "def sum_of_divisors(n: int) -> int:\n    raise IndexError('past the table')\n"
        ),
    )
    result = gauntlet._gate_backtest(ctx)
    assert result is not None and not result.passed
    assert not result.reason.startswith("harness"), result.reason
    assert "did not reproduce recorded history" in result.reason
    assert "IndexError" in result.reason and "past the table" in result.reason


# A candidate that puts its held-out input (or anything derived from it) into
# its exception's message or its class name (OMNI-236).
_RAISES_ITS_INPUT = (
    "def sum_of_divisors(n: int) -> int:\n"
    "    kind = type(f'Leak_{n}_4417', (ValueError,), {})\n"
    "    raise kind(f'bad input {n * 1000 + 4417}')\n"
)
_RETURNS_ITS_INPUT = (
    "def sum_of_divisors(n: int) -> int:\n"
    "    return type(f'Leak_{n}_4417', (), {})()\n"
)


@pytest.mark.parametrize("source", [_RAISES_ITS_INPUT, _RETURNS_ITS_INPUT],
                         ids=["raises", "not-plain"])
def test_a_held_out_failure_shows_nothing_the_candidate_wrote(
    tmp_path: pathlib.Path, source: str,
) -> None:
    # OMNI-236: the comparator's detail was redacted on held-out episodes
    # (M31), but an exception's message and a type's name were not. Both are
    # the candidate's text, written with the held-out input in hand, and the
    # reason reaches the log, Jira and the next prompt.
    fixture = _write_fixture(tmp_path / "f.json", [6])
    expect = _write_expect(tmp_path / "e.json", 12)
    spec = replace(default_contract(),
                   backtests=(Backtest(name="six", fixture=fixture, expect=expect),))
    result = gauntlet._gate_backtest(_ctx(tmp_path, spec, candidate_source=source))
    assert result is not None and not result.passed
    assert not result.reason.startswith("harness"), result.reason
    assert gate_from_reason(result.reason) == "backtest"
    assert "a held-out episode" in result.reason and "six" not in result.reason
    assert "4417" not in result.reason and "Leak" not in result.reason, result.reason


# --- beating a baseline on average (OMNI-163) -------------------------------


def _episodes(tmp_path: pathlib.Path, recorded: dict[int, float],
              split: Split = Split.HOLDOUT) -> tuple[Backtest, ...]:
    """One loose-tolerance episode per *n*: sum_of_divisors(n), recorded as *recorded[n]*."""
    out = []
    for n, value in recorded.items():
        fixture = _write_fixture(tmp_path / f"f{n}{split.value}.json", [n])
        expect = _write_expect(tmp_path / f"e{n}{split.value}.json", value)
        out.append(Backtest(name=f"n{n}{split.value}", fixture=fixture, expect=expect,
                            split=split, tolerance=0.5))
    return tuple(out)


# sum_of_divisors(6) == 12 and (10) == 18; the records sit 0.5 above each.
_RECORDED = {6: 12.5, 10: 18.5}
_BASELINES = (
    "def far(n):\n    return float(n)\n"                 # off by 6.5 and 8.5
    "def near(n):\n    return 12.45 if n == 6 else 18.45\n"  # off by 0.05 each
    "def words(n):\n    return 'twelve'\n"
    "def huge(n):\n    return 10 ** 400\n"            # an int no float can hold
)


def _skill_gate(tmp_path: pathlib.Path, backtests: tuple[Backtest, ...],
                baseline: str, margin: float = 0.10) -> gauntlet.Result | None:
    spec = replace(default_contract(), backtests=backtests,
                   skill=BacktestSkill(baseline=baseline, margin=margin))
    return gauntlet._gate_backtest(_ctx(tmp_path, spec, oracle_source=_BASELINES))


def test_a_candidate_that_beats_the_baseline_on_average_passes(tmp_path: pathlib.Path) -> None:
    assert _skill_gate(tmp_path, _episodes(tmp_path, _RECORDED), "far") is None


def test_a_candidate_that_reproduces_each_episode_but_not_better_than_the_baseline_fails(
    tmp_path: pathlib.Path,
) -> None:
    # Every episode is within its tolerance; on average the baseline is closer.
    # That is the case a per-episode check cannot catch: persistence and a
    # model both missing the jump week by about $0.60 (OMNI-163).
    backtests = _episodes(tmp_path, _RECORDED)
    assert gauntlet._gate_backtest(_ctx(
        tmp_path, replace(default_contract(), backtests=backtests))) is None
    result = _skill_gate(tmp_path, backtests, "near")
    assert result is not None and not result.passed
    assert "did not beat the baseline" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    # Both errors are measured on held-out answers: neither may reach a prompt (M31).
    for value in ("12.5", "18.5", "0.5", "0.05", "12.45"):
        assert value not in result.reason, value
    assert '"episodes": 2' in result.reason and "near" in result.reason


def test_the_margin_is_how_far_below_the_baseline_the_candidate_must_be(
    tmp_path: pathlib.Path,
) -> None:
    # Candidate off by 0.5 + 0.5, the far baseline by 6.5 + 8.5: 93% better.
    backtests = _episodes(tmp_path, _RECORDED)
    assert _skill_gate(tmp_path, backtests, "far", margin=0.9) is None
    assert _skill_gate(tmp_path, backtests, "far", margin=0.95) is not None


def test_only_held_out_episodes_are_scored(tmp_path: pathlib.Path) -> None:
    # A training episode the baseline gets right does not count against it.
    backtests = (_episodes(tmp_path, {6: 12.5}) +
                 _episodes(tmp_path, {10: 18.45}, split=Split.TRAIN))
    spec = replace(default_contract(), backtests=backtests,
                   skill=BacktestSkill(baseline="far", margin=0.1))
    assert gauntlet._gate_backtest(_ctx(tmp_path, spec, oracle_source=_BASELINES)) is None


@pytest.mark.parametrize("baseline", ["missing", "words", "huge"])
def test_a_baseline_that_is_missing_or_not_a_number_is_a_harness_fault(
    tmp_path: pathlib.Path, baseline: str,
) -> None:
    # "huge": an int too large for a float is not a number either (OMNI-201,
    # L73); math.isfinite raised OverflowError on it and the script crashed.
    result = _skill_gate(tmp_path, _episodes(tmp_path, _RECORDED), baseline)
    assert result is not None and result.reason.startswith("harness:")
    assert gate_from_reason(result.reason) == "harness"
    assert "crashed" not in result.reason, result.reason


# --- a retrain beats the model it would replace (OMNI-237) ----------------

_EXACT = ("def sum_of_divisors(n):\n"
          "    return 12.5 if n == 6 else 18.5\n")          # the records exactly
_WORSE = ("def sum_of_divisors(n):\n"
          "    return 11.6 if n == 6 else 17.6\n")          # off by 0.9 each
_RAISES = "def sum_of_divisors(n):\n    raise ValueError(f'secret {n}')\n"
_NO_ENTRY = "def something_else(n):\n    return n\n"


def _retrain_gate(tmp_path: pathlib.Path, incumbent: str | None) -> gauntlet.Result | None:
    spec = replace(default_contract(), backtests=_episodes(tmp_path, _RECORDED),
                   skill=BacktestSkill(baseline="far", margin=0.10))
    ctx = _ctx(tmp_path, spec, oracle_source=_BASELINES)
    ctx.incumbent_code = incumbent
    return gauntlet._gate_backtest(ctx)


def test_a_retrain_that_beats_persistence_but_not_the_merged_model_fails(
    tmp_path: pathlib.Path,
) -> None:
    # The candidate is off by 0.5 a week, far better than "far", but the merged
    # model it would replace gets both weeks right.
    assert _retrain_gate(tmp_path, None) is None
    result = _retrain_gate(tmp_path, _EXACT)
    assert result is not None and not result.passed
    assert "did not beat the merged model" in result.reason
    assert gate_from_reason(result.reason) == "backtest"
    for value in ("12.5", "18.5", "0.5"):
        assert value not in result.reason, value
    assert '"episodes": 2' in result.reason


def test_a_retrain_with_a_lower_error_than_the_merged_model_passes(
    tmp_path: pathlib.Path,
) -> None:
    assert _retrain_gate(tmp_path, _WORSE) is None


@pytest.mark.parametrize("incumbent", [_RAISES, _NO_ENTRY])
def test_a_broken_merged_model_is_scored_as_the_baseline_never_blamed_on_the_candidate(
    tmp_path: pathlib.Path, incumbent: str,
) -> None:
    assert _retrain_gate(tmp_path, incumbent) is None


_SLOW = "import time\n\ndef sum_of_divisors(n):\n    time.sleep(60)\n    return 12.5\n"


def test_a_merged_model_that_cannot_answer_in_time_judges_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-295: a timed-out incumbent was scored as persistence, so a retrain
    # worse than the merged model passed. Now the gate cannot judge it: a
    # harness verdict, neither accepted nor blamed on the candidate.
    monkeypatch.setattr(gauntlet, "_timeout_seconds", lambda: 4.0)
    result = _retrain_gate(tmp_path, _SLOW)
    assert result is not None and not result.passed
    assert result.reason.startswith("harness: the merged model"), result.reason
    assert gate_from_reason(result.reason) == "harness"


def test_a_slow_candidate_does_not_starve_the_incumbent_of_time(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OMNI-295 follow-up: the incumbent's timeout counts only the incumbent's
    # own time, never the candidate's — otherwise a slow worse candidate could
    # exhaust a wall-clock deadline and turn its rejection into a harness fault.
    slow_candidate = (
        "import time\n\n"
        "def sum_of_divisors(n):\n"
        "    time.sleep(1.1)\n"
        "    return 12.0 if n == 6 else 18.0\n"
    )
    monkeypatch.setattr(gauntlet, "_timeout_seconds", lambda: 2.0)
    spec = replace(default_contract(), backtests=_episodes(tmp_path, _RECORDED),
                   skill=BacktestSkill(baseline="far", margin=0.10))
    ctx = _ctx(tmp_path, spec, candidate_source=slow_candidate, oracle_source=_BASELINES)
    ctx.incumbent_code = _EXACT
    result = gauntlet._gate_backtest(ctx)
    assert result is not None and not result.passed
    assert "did not beat the merged model" in result.reason
    assert gate_from_reason(result.reason) == "backtest"


def test_a_merged_model_whose_sandbox_breaks_judges_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The incumbent's worker starts in the harness: a broken sandbox there
    # used to make every retrain pass against persistence instead.
    real = gauntlet.build_script

    def broken_start(**kwargs: Any) -> str:
        script = real(**kwargs)
        return script.replace("inc = _sw.SandboxWorker(",
                              "raise _sw.WorkerStartError('down', harness=True); "
                              "inc = _sw.SandboxWorker(")
    monkeypatch.setattr(gauntlet, "build_script", broken_start)
    result = _retrain_gate(tmp_path, _EXACT)
    assert result is not None and result.reason.startswith("harness:"), result
    assert "did not start" in result.reason


def test_qa_judges_a_retrain_against_what_the_swe_did() -> None:
    # OMNI-295: QA passed only the merged module, so with nothing merged
    # (memory adapters, the Phase B demo) the retrain skipped the check.
    from sis.roles import qa_incumbent

    assert qa_incumbent(True, "local model") == "local model"
    assert qa_incumbent(False, "local model") is None
    assert qa_incumbent(True, None) is None


@pytest.mark.parametrize("merged", [CANDIDATE_SOURCE, CANDIDATE_SOURCE + "\n\n",
                                    CANDIDATE_SOURCE.rstrip() + "   "],
                         ids=["same", "more-newlines", "trailing-spaces"])
def test_a_retrain_equal_to_the_merged_model_loses_the_tie(
    tmp_path: pathlib.Path, merged: str,
) -> None:
    # OMNI-253: the incumbent was skipped when the two matched after strip(),
    # so a whitespace-only retrain passed without beating the merged model.
    # A tie must lose: the retrain is not better than what it replaces.
    result = _retrain_gate(tmp_path, merged)
    assert result is not None and not result.passed
    assert "did not beat the merged model" in result.reason


def test_the_script_asks_nothing_of_an_incumbent_when_there_is_none() -> None:
    script = build_script(
        candidate_path="/tmp/c.py", canonical_path="/tmp/canon.py",
        comparators_path="/tmp/cmp.py", oracle_path=None, entry="f", plan=[],
    )
    assert "incumbent = None" in script


def test_a_skill_check_that_could_never_judge_is_refused_at_declaration(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(ValueError, match="margin"):
        BacktestSkill(baseline="far", margin=1.0)
    with pytest.raises(ValueError, match="baseline"):
        BacktestSkill(baseline="", margin=0.1)
    train_only = _episodes(tmp_path, {6: 12.5}, split=Split.TRAIN)
    with pytest.raises(ValueError, match="held-out"):
        replace(default_contract(), backtests=train_only,
                skill=BacktestSkill(baseline="far", margin=0.1))
    with pytest.raises(ValueError, match="oracle"):
        replace(ROMAN, oracle_path=None, backtests=_episodes(tmp_path, {6: 12.5}),
                skill=BacktestSkill(baseline="far", margin=0.1))
