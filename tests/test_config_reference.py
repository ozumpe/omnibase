"""``docs/CONFIG.md`` names every setting the engine has.

The engine-settings tables are generated from ``sis.config.SCHEMA`` and must be
current. Everything else on the page is hand-written, so each check below
derives the list from the code and fails on a name the page lacks: a ``SIS_*``
or ``*_API_KEY`` variable in the code, a secrets key, a contract field, a
Terraform variable.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import re
import sys

import pytest
import yaml

from sis import backtest, contract, invariant, scoring, settings, slo
from sis.config import SCHEMA
from sis.paths import PROJECT_ROOT

# Reads docs/CONFIG.md, so a docs-only PR still runs it (OMNI-60).
pytestmark = pytest.mark.docs

DOC = PROJECT_ROOT / "docs" / "CONFIG.md"

_SPEC = importlib.util.spec_from_file_location(
    "config_reference", PROJECT_ROOT / "scripts" / "config_reference.py")
assert _SPEC is not None and _SPEC.loader is not None
cr = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = cr
_SPEC.loader.exec_module(cr)

# Where the engine and its tooling read settings. tests/ is left out: its
# variables are fakes.
_CODE = ("sis", "scripts", "infra")
# Not settings: markers in the scheduled runner's output, and a variable
# sis/clock.py explains it does not have.
_NOT_SETTINGS = {"SIS_BOOT", "SIS_REFUSED", "SIS_STARTED", "SIS_TAIL", "SIS_RUNNER_EOF",
                 "SIS_CLOCK"}
_VARIABLE = re.compile(r"\b(SIS_[A-Z][A-Z0-9_]*[A-Z0-9]|[A-Z]+_API_KEY)\b")


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _missing(names: set[str], text: str) -> list[str]:
    return sorted(n for n in names if not re.search(rf"(?<![\w.]){re.escape(n)}(?![\w])", text))


def test_the_engine_settings_tables_are_current() -> None:
    assert cr.updated(_doc()) == _doc(), "run: poetry run python scripts/config_reference.py"


def test_every_schema_key_has_a_row() -> None:
    assert not _missing({f"`{k.path}`" for k in SCHEMA} | {k.env for k in SCHEMA}, _doc())


def code_variables() -> set[str]:
    found: set[str] = set()
    for top in _CODE:
        for path in (PROJECT_ROOT / top).rglob("*"):
            if path.suffix in {".py", ".tf", ".sh"} and path.is_file():
                found.update(_VARIABLE.findall(path.read_text(encoding="utf-8")))
    found.update(_VARIABLE.findall((PROJECT_ROOT / "main.py").read_text(encoding="utf-8")))
    return found


def test_every_variable_in_the_code_is_documented() -> None:
    missing = _missing(code_variables() - _NOT_SETTINGS, _doc())
    # SIS_<BLOCK>_<KEY> secrets are covered by one row and the secrets table.
    missing = [n for n in missing if not n.startswith(("SIS_ATLASSIAN_", "SIS_GITHUB_"))]
    assert not missing, f"add these to docs/CONFIG.md: {missing}"


def _secret_keys() -> set[tuple[str, str]]:
    keys = {(block, f.name)
            for block, cls in (("atlassian", settings.AtlassianSettings),
                               ("github", settings.GitHubSettings),
                               ("aws", settings.AwsSettings),
                               ("frontend", settings.FrontendSettings))
            for f in dataclasses.fields(cls)}
    example = yaml.safe_load((PROJECT_ROOT / "secrets.example.yml").read_text(encoding="utf-8"))
    keys |= {(block, key) for block, body in example.items() for key in body}
    return keys


def test_every_secret_has_a_row() -> None:
    rows = set(re.findall(r"^\| ([\w, ]+) \| (\w+) \|", _doc(), re.M))
    documented = {(block, key) for blocks, key in rows for block in blocks.split(", ")}
    missing = sorted(_secret_keys() - documented)
    assert not missing, f"add these secrets to docs/CONFIG.md: {missing}"


_CONTRACT_TYPES = (contract.OptimizationContract, contract.FeatureContract,
                   backtest.Backtest, backtest.BacktestSkill, backtest.ShockWeighting,
                   backtest.TrainingSplit, invariant.Invariant, invariant.ScenarioBound,
                   scoring.Bound, scoring.CalibrationCheck, slo.DomainSLO)


def test_every_contract_field_has_a_row() -> None:
    cells = {name.strip() for row in re.findall(r"^\|([^|\n]+)\|([^|\n]+)\|", _doc(), re.M)
             for cell in row for name in cell.split(",")}
    missing = sorted(f"{cls.__name__}.{f.name}" for cls in _CONTRACT_TYPES
                     for f in dataclasses.fields(cls) if f.name not in cells)
    assert not missing, f"add these contract fields to docs/CONFIG.md: {missing}"


def test_every_terraform_variable_has_a_row() -> None:
    names: set[str] = set()
    for stack in ("infra/aws/variables.tf", "infra/aws/box/variables.tf"):
        text = (PROJECT_ROOT / stack).read_text(encoding="utf-8")
        names.update(re.findall(r'^variable "(\w+)"', text, re.M))
    rows = set(re.findall(r"^\| (\w+) \| [\w, ]*(?:base|box)", _doc(), re.M))
    missing = sorted(names - rows)
    assert not missing, f"add these Terraform variables to docs/CONFIG.md: {missing}"


def test_the_checks_see_an_undocumented_name() -> None:
    # Negative control: a check that never fires proves nothing.
    assert _missing({"SIS_NEW_KNOB", "SIS_BUDGET_USD"}, "`SIS_BUDGET_USD_X` SIS_BUDGET_USD") \
        == ["SIS_NEW_KNOB"]
    assert cr.updated(cr.BEGIN + "\nstale\n" + cr.END) != cr.BEGIN + "\nstale\n" + cr.END
