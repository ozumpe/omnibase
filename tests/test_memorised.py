"""A forecast may not remember its exam (OMNI-226)."""

from __future__ import annotations

import datetime
import pathlib
from collections.abc import Iterator
from dataclasses import replace

import pytest

from sis import config, gauntlet, holdout, memorised, org, policy, proposer, site_export, verdict
from sis.backtest import Backtest, BacktestSkill, Split
from sis.contract import CA_PRICE_WHOLESALE, REGISTERED_CONTRACTS, ROMAN, FeatureContract, GateName
from sis.memorised import Rule, embedded_numbers
from sis.paths import PROJECT_ROOT
from tests.conftest import skip_without_docker
from tests.test_backtest import _ctx

PRICES = [round(3.0 + (n * 37 % 1000) / 333, 3) for n in range(200)]
WEEKS = [datetime.date(2026, 6, 1) + datetime.timedelta(weeks=n) for n in range(40)]
CUTOFFS = {"new": datetime.date(2027, 1, 31), "old": datetime.date(2026, 6, 30)}


def _forecaster(names: list[str] | None = None) -> FeatureContract:
    names = [w.isoformat() for w in WEEKS] if names is None else names
    return replace(ROMAN, name="forecast", oracle_path="specs/ca_price_wholesale/oracle.py",
                   skill=BacktestSkill("persistence", 0.1),
                   backtests=tuple(Backtest(name=n, fixture="f", expect="e") for n in names))


def _rule(model: str | None = "old", refuse: bool = True) -> Rule:
    return Rule(model=model, refuse=refuse, cutoffs=CUTOFFS, min_weeks=13)


# --- (1) no table in the module ----------------------------------------------


@pytest.mark.parametrize("table", [
    repr(PRICES),
    repr({f"2020-{n}": p for n, p in enumerate(PRICES)}),
    repr(",".join(map(str, PRICES))),
    repr(" ".join(map(str, PRICES))),
    "".join(f"{p:.3f}".replace(".", "") for p in PRICES),
    hex(int("1" + "".join(f"{p:.3f}".replace(".", "") for p in PRICES))),
    repr("".join(chr(97 + int(c)) for p in PRICES for c in f"{p:.3f}" if c != ".")),
    repr(bytes(int(p * 40) for p in PRICES)),
    repr("".join(chr(1000 + int(p * 100)) for p in PRICES)),
], ids=["list", "dict", "joined text", "spaced text", "one long integer", "one hex integer",
        "letters", "bytes", "unicode"])
def test_a_table_of_prices_is_counted_however_it_is_written(table: str) -> None:
    assert embedded_numbers(f"TABLE = {table}\n") > 100


def test_a_docstring_can_hold_a_table_too() -> None:
    assert embedded_numbers(f'"""{" ".join(map(str, PRICES))}"""\n') >= len(PRICES)


def test_every_shipped_model_is_far_below_the_limit() -> None:
    for spec in REGISTERED_CONTRACTS:
        if spec.stub_candidate_path is not None and holdout.holdout(spec.backtests):
            source = (PROJECT_ROOT / spec.stub_candidate_path).read_text(encoding="utf-8")
            assert embedded_numbers(source) <= 50, spec.name


def test_a_number_is_a_number_not_its_digits() -> None:
    assert embedded_numbers("A, B, C, D = 1, 2.5, -0.01799, True\n") == 3
    assert embedded_numbers("S = 'PET.EMM_EPMRR_PTE_SCA_DPG.W and some words'\n") == 0


def test_the_gate_refuses_a_table_before_anything_runs(tmp_path: pathlib.Path) -> None:
    code = f"TABLE = {PRICES!r}\n"
    ctx = _ctx(tmp_path, _forecaster(), candidate_source=code)  # type: ignore[arg-type]
    result = gauntlet._gate_embedded_data(ctx)
    assert result is not None and result.verdict is not None
    assert result.verdict.gate == "embedded_data" and result.verdict.kind == "rejected"
    # The rule and the count; no value of the module's, and nothing of the fixture's.
    assert "100" in result.reason and not any(str(p) in result.reason for p in PRICES)
    assert verdict.legacy_gate(result.reason) == "embedded_data"
    assert "embedded_data" in holdout.BEFORE_BACKTEST
    assert "embedded_data" in site_export._GATE_SENTENCES
    # Nothing to remember without held-out history.
    assert memorised.table_refusal(code, replace(_forecaster(), backtests=(), skill=None),
                                   100) is None


def test_the_gate_is_second_and_the_module_forbidden() -> None:
    assert _forecaster().gate_profile()[:2] == (GateName.AST, GateName.EMBEDDED_DATA)
    assert policy.classify("sis/memorised.py") is policy.ChangeTier.FORBIDDEN


# --- (2) weeks after the training cutoff ---------------------------------------


def test_only_weeks_after_the_cutoff_are_judged() -> None:
    spec = _forecaster()
    train = replace(spec.backtests[0], name="2026-05-04", split=Split.TRAIN)
    judged = memorised.judged_spec(replace(spec, backtests=(train, *spec.backtests)), _rule())
    held = [b.name for b in holdout.holdout(judged.backtests)]
    assert held == [w.isoformat() for w in WEEKS if w > CUTOFFS["old"]] and len(held) == 35
    assert train in judged.backtests
    # The fixture is the whole one: its judgements keep counting.
    assert memorised.refusal(spec, _rule()) is None


def test_warn_judges_every_week_and_says_how_many_are_after() -> None:
    spec, rule = _forecaster(), _rule("new", refuse=False)
    assert memorised.judged_spec(spec, rule) is spec and memorised.refusal(spec, rule) is None
    said = memorised.standing(spec, rule)
    assert said is not None and "5 of 40 held-out weeks are after new's" in said


@pytest.mark.parametrize(("rule", "names", "why"), [
    (_rule("new"), None, "it takes 13"),
    (_rule("unlisted"), None, "no training cutoff is set for unlisted"),
    (_rule(), ["six", "ten"], "not named for its week"),
])
def test_too_few_weeks_or_an_unknown_cutoff_is_refused(
        rule: Rule, names: list[str] | None, why: str) -> None:
    spec = _forecaster(names)
    said = memorised.refusal(spec, rule)
    assert said is not None and why in said
    with pytest.raises(ValueError, match="proposer.memorised_weeks"):
        memorised.judged_spec(spec, rule)


def test_the_stub_and_a_contract_without_a_forecast_are_left_alone() -> None:
    for spec, rule in ((_forecaster(), _rule(None)), (ROMAN, _rule("unlisted"))):
        assert memorised.standing(spec, rule) is None
        assert memorised.refusal(spec, rule) is None
        assert memorised.judged_spec(spec, rule) is spec


def test_a_malformed_cutoff_is_refused() -> None:
    assert memorised.parse_cutoffs(["a=2026-10-31"]) == {"a": datetime.date(2026, 10, 31)}
    for bad in (["a"], ["=2026-10-31"], ["a=October"], ["a=2026-10-31", "a=2026-06-30"]):
        with pytest.raises(ValueError, match="training_cutoffs"):
            memorised.parse_cutoffs(bad)


@pytest.fixture
def real_proposer(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    monkeypatch.setenv("SIS_PROPOSER", "llm")
    config.reset_config_cache()
    yield monkeypatch
    config.reset_config_cache()


def test_no_held_out_week_is_after_the_default_models_cutoff(
        real_proposer: pytest.MonkeyPatch) -> None:
    # The honest number behind the default "warn": Claude Opus 5.6 may have read
    # about every week the wholesale contract is judged on.
    said = memorised.standing(CA_PRICE_WHOLESALE, memorised.configured_rule())
    assert said is not None and "0 of 354 held-out weeks are after claude-opus-5-6's" in said


def test_refuse_reaches_the_gate_the_prompt_and_the_cycle(
        real_proposer: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    real_proposer.setenv("SIS_MEMORISED_WEEKS", "refuse")
    real_proposer.setenv("SIS_TRAINING_CUTOFFS", "claude-opus-5-6=2026-06-30")
    prompt = proposer._backtest_bar(memorised.judged_spec(
        _forecaster(), memorised.configured_rule()))
    assert "35 recorded episode(s)" in prompt and "at most 100 numbers" in prompt
    real_proposer.setenv("SIS_TRAINING_CUTOFFS", "claude-opus-5-6=2027-01-31")
    result = gauntlet._gate_backtest(
        _ctx(tmp_path, _forecaster()))  # type: ignore[arg-type]
    assert result is not None and result.verdict is not None
    assert result.verdict.kind == "harness" and "5 of 40 held-out weeks" in result.reason


# --- (3) no way out of the sandbox ---------------------------------------------

# Below the Python-level guard, which replaces socket.socket's methods: only
# the kernel can refuse this, as only docker's --network none makes it.
_CALL_OUT = """
import _socket, os
def call_out(_=None):
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect(("1.1.1.1", 443))
        said = "CONNECTED"
    except OSError as exc:
        said = "REFUSED " + _socket_errno(exc)
    return said + " " + ",".join(sorted(os.listdir("/sys/class/net")))
def _socket_errno(exc):
    import errno
    return errno.errorcode.get(exc.errno, type(exc).__name__)
"""


@pytest.mark.docker
@pytest.mark.parametrize("path", ["gate command", "gate worker", "workbench"])
def test_no_sandboxed_program_can_open_a_connection(
        path: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    from sis import workbench
    from sis.sandbox_worker import SandboxWorker

    skip_without_docker()
    if path == "workbench" and CA_PRICE_WHOLESALE is None:
        pytest.skip("ca_price_wholesale is not declared in this checkout")
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    config.reset_config_cache()
    script = _CALL_OUT + "print(call_out())\n"
    try:
        if path == "gate worker":
            with SandboxWorker(_CALL_OUT, "call_out") as worker:
                said = str(worker.call([[None]]).results[0].value)
        elif path == "gate command":
            exam, scratch = tmp_path / "exam", tmp_path / "scratch"
            exam.mkdir(), scratch.mkdir()
            env = gauntlet._sandbox_env(home=str(scratch), pythonpath=str(exam))
            said = gauntlet._run([gauntlet._PY, "-c", script], str(exam), env).stdout.strip()
        else:
            assert CA_PRICE_WHOLESALE is not None
            code, said = workbench.run(script, CA_PRICE_WHOLESALE, timeout=60)
            assert code == 0, said
            said = said.strip()
    finally:
        config.reset_config_cache()
    assert said == "REFUSED ENETUNREACH lo", said


def test_every_priced_model_has_a_cutoff() -> None:
    from sis import cost

    cutoffs = memorised.parse_cutoffs(config.DEFAULT_TRAINING_CUTOFFS)
    assert set(cost.PRICING) <= set(cutoffs), set(cost.PRICING) - set(cutoffs)


def test_the_loop_refuses_at_startup(real_proposer: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    # A loop may idle for weeks before the breach whose cycle would refuse.
    import main

    if CA_PRICE_WHOLESALE is None:
        pytest.skip("ca_price_wholesale is not declared in this checkout")
    real_proposer.setenv("SIS_MEMORISED_WEEKS", "refuse")
    real_proposer.setenv("SIS_CONTRACT", CA_PRICE_WHOLESALE.name)
    real_proposer.setattr("sys.argv", ["main.py", "--loop"])

    def _no_bootstrap() -> None:
        raise AssertionError("bootstrap reached: the refusal came too late")

    real_proposer.setattr(org, "bootstrap", _no_bootstrap)
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 2 and "0 of 354" in capsys.readouterr().err


def test_the_cycle_asks_before_it_spends() -> None:
    import inspect

    source = inspect.getsource(org.run_cycle)
    assert source.index("memorised.refusal(") < source.index("reserved_usd(")


def test_prose_unicode_is_not_counted_fixed_width_tables_are_and_refusal_does_not_repeat() -> None:
    # OMNI-383 (L109):
    # 1. Docstrings with prose em-dashes/math symbols do not trip embedded_numbers.
    prose = '"""Model — uses ± tolerance ≤ threshold → steady state."""\n' + (
        '"""' + ("— ± ≤ ≥ → ─ " * 20) + '"""\n'
    ) + "def f(x):\n    return x\n"
    assert memorised.embedded_numbers(prose) == 0

    # 2. A space-separated table of 4-char ASCII tokens IS counted.
    table = 'DATA = "' + " ".join(f"ab{chr(97 + i // 26)}{chr(97 + i % 26)}"
                                  for i in range(80)) + '"\n'
    assert memorised.embedded_numbers(table) >= 80

    # 3. refusal() does not duplicate ValueError text when an episode name is not a date.
    from sis.backtest import Backtest, BacktestSkill, Split
    from sis.contract import FeatureContract

    bad = FeatureContract(
        name="bad_dates", spec_ref="S", entry="f", entry_module="runtime/target.py",
        acceptance_tests="specs/sum_of_divisors/tests.py", public_api=("f",),
        oracle_path="specs/ca_price_next_week/oracle.py",
        skill=BacktestSkill(baseline="persistence", margin=0.1),
        backtests=(Backtest(name="not-a-date", fixture="f", expect="e", split=Split.HOLDOUT),),
    )
    rule = memorised.Rule(model="m", refuse=True,
                          cutoffs={"m": datetime.date(2025, 1, 1)}, min_weeks=1)
    msg = memorised.refusal(bad, rule)
    assert msg is not None and msg.count("not named for its week") == 1


def test_a_table_of_codes_of_mixed_widths_is_counted_and_prose_is_not() -> None:
    # OMNI-392 (L117): one more letter on every second code used to hide the table.
    codes = [f"ab{chr(97 + i // 26)}{chr(97 + i % 26)}" + "x" * (i % 3) for i in range(80)]
    assert memorised.embedded_numbers(f'DATA = "{" ".join(codes)}"\n') == 80
    # A lone character between the codes does not end the run.
    spaced = " | ".join(codes)
    assert memorised.embedded_numbers(f'DATA = "{spaced}"\n') == 80

    doc = memorised.__doc__
    assert doc is not None
    assert memorised._in_table(doc.split()) == 0
