"""OMNI-84 (L40): CI installs the optional groups whose tests would otherwise skip.

A test that ``importorskip``s duckdb or panel passes as "skipped" where the
group is missing, so a CI without the ``analytics`` and ``ui`` groups reported
green on tests it never ran: the duckdb episodic store and the error series it
keeps, the operator UI and the twin viewer among them.
"""

from __future__ import annotations

import re
import tomllib

from sis.paths import PROJECT_ROOT

SETUP = PROJECT_ROOT / ".github" / "actions" / "setup" / "action.yml"
TESTS = PROJECT_ROOT / "tests"


def _installed_groups() -> set[str]:
    installs = [line for line in SETUP.read_text(encoding="utf-8").splitlines()
                if "poetry install" in line and not line.lstrip().startswith("#")]
    assert len(installs) == 1, installs
    found = re.search(r"--with[ =]([\w,-]+)", installs[0])
    return set(found.group(1).split(",")) if found else set()


def _lock_groups() -> dict[str, set[str]]:
    """Each locked package, with the Poetry groups that bring it."""
    lock = tomllib.loads((PROJECT_ROOT / "poetry.lock").read_text(encoding="utf-8"))
    return {package["name"]: set(package.get("groups", [])) for package in lock["package"]}


def _skipped_modules() -> set[str]:
    out: set[str] = set()
    for path in TESTS.glob("test_*.py"):
        out.update(re.findall(r'importorskip\(\s*"([\w.]+)"', path.read_text(encoding="utf-8")))
    return {name.split(".")[0] for name in out}


def test_ci_installs_the_analytics_and_ui_groups() -> None:
    assert {"analytics", "ui"} <= _installed_groups()


def test_every_group_a_test_skips_without_is_installed_in_ci() -> None:
    # A test that importorskips a package only optional groups bring runs only
    # where one of them is installed. requests also comes with the core install
    # (Ray Serve), so its tests run without the real group.
    installed = _installed_groups() | {"main", "dev"}
    locked = _lock_groups()
    missing = {module: sorted(locked[module]) for module in _skipped_modules()
               if module in locked and not locked[module] & installed}
    assert not missing, f"tests skip without these packages, which CI does not install: {missing}"


def test_the_cache_is_keyed_by_the_groups_it_holds() -> None:
    # A cache saved before the groups were added would be restored on an exact
    # key hit and never saved again, so every run would install them afresh.
    key = next(line for line in SETUP.read_text(encoding="utf-8").splitlines()
               if line.strip().startswith("key:"))
    assert all(group in key for group in ("analytics", "ui"))
