"""Tests for the change-authorization policy (no Ray, no network)."""

import pytest

from sis.policy import (
    ChangeTier,
    Justification,
    _rel,
    authorize_change,
    classify,
)

# --- classification ---

def test_guardrail_code_is_forbidden() -> None:
    for path in ("sis/gauntlet.py", "sis/policy.py", "sis/cost.py", "sis/llm.py", "sis/llm_log.py",
                 "sis/settings.py", "sis/adapters.py", "sis/adapters_real.py",
                 "Dockerfile.gauntlet", "gauntlet-requirements.txt", "sis/sandbox_worker.py",
                 "sis/sandbox_worker_main.py", "sis/site_export.py",
                 "sis/serve_cloud.py", "sis/serving.py"):  # OMNI-243, OMNI-278
        assert classify(path) is ChangeTier.FORBIDDEN, path


def test_the_brakes_are_forbidden_and_their_actor_is_not_where_they_live() -> None:
    """OMNI-87 (L43): the breaker's decision logic used to live in the STRICT
    sis/roles.py, so a human-approved STRICT change could weaken it. It is now
    in the FORBIDDEN sis/brakes.py, and roles.py must not grow it back."""
    import ast

    from sis import brakes
    from sis.paths import PROJECT_ROOT

    assert classify("sis/brakes.py") is ChangeTier.FORBIDDEN
    assert classify("sis/roles.py") is ChangeTier.STRICT
    tree = ast.parse((PROJECT_ROOT / "sis" / "roles.py").read_text(encoding="utf-8"))
    top_level = {node.name for node in tree.body
                 if isinstance(node, ast.FunctionDef | ast.ClassDef)}
    brake_names = {name for name, value in vars(brakes).items()
                   if getattr(value, "__module__", None) == "sis.brakes"}
    assert {"evaluate_brakes", "failure_weight", "streak_after", "within_budget"} <= brake_names
    assert not top_level & brake_names, top_level & brake_names


def test_brake_thresholds_are_human_only() -> None:
    """The thresholds stay config keys (OMNI-87), FORBIDDEN in the operator UI;
    config.py and config.yml are FORBIDDEN to the loop."""
    from sis import config

    keys = [key for key in config.SCHEMA if key.section == "brakes"]
    assert keys
    for key in keys:
        assert key.tier is config.ConfigTier.FORBIDDEN, key
    for path in ("sis/config.py", "config.yml"):
        assert classify(path) is ChangeTier.FORBIDDEN, path


# FORBIDDEN code that imports STRICT code, edge by edge: none of these decides a
# verdict. A new edge is a decision for a person: guard the module, or list it.
_NOT_JUDGING = {
    # Writing a file, and naming who ran a command.
    ("config", "atomic"), ("contract_author", "atomic"), ("contract_author", "operator"),
    ("adoption", "atomic"), ("adoption", "operator"), ("adoption", "run_lock"),
    ("staged_exam", "atomic"), ("staged_exam", "run_lock"),
    # Reading the record of past cycles.
    ("futility", "episodic"), ("holdout", "episodic"), ("site_export", "episodic"),
    ("adoption", "episodic"), ("parallel", "episodic"), ("staged_exam", "episodic"),
    ("staged_cycle", "episodic"), ("rollback", "episodic"),
    # The feature branch's name.
    ("adapters", "feature"), ("promotion", "feature"), ("rollback", "feature"),
    # What is offered for adoption; the staged column is judged by guarded code.
    ("adoption", "scout"), ("adoption", "text_signals"),
}


def _sis_imports(source: str) -> set[str]:
    """The ``sis`` modules (or names) *source* imports, relative imports too."""
    import ast

    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[1] for a in node.names if a.name.startswith("sis.")}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                if module != "sis" and not module.startswith("sis."):
                    continue
                module = module.removeprefix("sis").removeprefix(".")
            names |= {module.split(".")[0]} if module else {a.name for a in node.names}
    return names


def test_every_way_to_import_a_module_is_seen() -> None:
    for line in ("import sis.canary", "from sis import canary", "from sis.canary import x",
                 "from . import canary", "from .canary import x", "import sis.canary.x"):
        assert _sis_imports(line) == {"canary"}, line
    assert _sis_imports("import json\nfrom sister import canary") == set()


def test_everything_a_judge_decides_with_is_forbidden() -> None:
    """OMNI-202 (L74): develop_platform was FORBIDDEN while the canary logic its
    verdict came from was STRICT. FORBIDDEN code imports only FORBIDDEN code,
    but for the edges listed above."""
    from sis.paths import PROJECT_ROOT

    modules = {p.stem for p in (PROJECT_ROOT / "sis").glob("*.py")}
    guarded = {m for m in modules if classify(f"sis/{m}.py") is ChangeTier.FORBIDDEN}
    assert {"gauntlet", "develop_platform", "canary", "metrics", "paths", "loadgen"} <= guarded
    loose = {(m, n) for m in guarded
             for n in _sis_imports((PROJECT_ROOT / "sis" / f"{m}.py").read_text(encoding="utf-8"))
             if n in modules - guarded}
    assert loose == _NOT_JUDGING, loose ^ _NOT_JUDGING


def test_target_is_soft() -> None:
    assert classify("runtime/target.py") is ChangeTier.SOFT


def test_other_engine_code_is_strict() -> None:
    for path in ("sis/roles.py", "sis/org.py", "sis/proposer.py", "main.py"):
        assert classify(path) is ChangeTier.STRICT, path


def test_rel_strips_a_leading_dot_slash_prefix_not_characters() -> None:
    # L4: the fallback (for paths outside the repo root) must strip a leading
    # "./" *prefix*, not `.`/`/` *characters* — otherwise "../x" → "x" and a
    # dotfile like "../.github/ci.yml" gets its leading dot eaten.
    assert _rel("../x") == "../x"
    assert _rel("../.github/ci.yml") == "../.github/ci.yml"


def test_target_paths_are_configurable(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_TARGET_PATHS", "runtime/target.py, runtime/other.py")
    assert classify("runtime/other.py") is ChangeTier.SOFT
    assert classify("runtime/target.py") is ChangeTier.SOFT


def test_guardrail_wins_even_if_listed_as_target(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Mis-configuring a guardrail file as a target must NOT make it writable.
    monkeypatch.setenv("SIS_TARGET_PATHS", "sis/gauntlet.py")
    assert classify("sis/gauntlet.py") is ChangeTier.FORBIDDEN


def test_target_paths_prefix_strip_is_not_char_strip(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # L10: a "./" *prefix* is stripped, but leading dot chars must survive —
    # lstrip("./") would mangle ".github/x" → "github/x". removeprefix must not.
    from sis.policy import target_paths
    monkeypatch.setenv("SIS_TARGET_PATHS", "./runtime/target.py, .github/x.py")
    assert target_paths() == ("runtime/target.py", ".github/x.py")


# --- authorization: FORBIDDEN has no override ---

def test_forbidden_denied_even_with_everything() -> None:
    d = authorize_change("sis/gauntlet.py", checks_passed=True, approved=True,
                         justification=Justification.HUMAN_REQUEST)
    assert not d.allowed
    assert "never modifiable" in d.reason


# --- authorization: SOFT (the target) ---

def test_soft_allowed_when_checks_pass() -> None:
    d = authorize_change("runtime/target.py", checks_passed=True)
    assert d.allowed and d.tier is ChangeTier.SOFT


def test_soft_denied_when_checks_fail() -> None:
    d = authorize_change("runtime/target.py", checks_passed=False)
    assert not d.allowed
    assert "must pass all checks" in d.reason


# --- authorization: STRICT (off-limits by default, strict bar when enabled) ---

def test_strict_off_limits_by_default() -> None:
    d = authorize_change("sis/roles.py", checks_passed=True, approved=True,
                         justification=Justification.HUMAN_REQUEST)
    assert not d.allowed
    assert "off-limits" in d.reason


def test_strict_enabled_still_needs_approval_and_justification(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_ALLOW_STRICT_CHANGES", "1")
    # missing approval + justification
    d = authorize_change("sis/roles.py", checks_passed=True)
    assert not d.allowed
    assert "must be human-approved" in d.reason
    assert "must be justified" in d.reason


def test_strict_enabled_allowed_when_fully_satisfied(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_ALLOW_STRICT_CHANGES", "1")
    d = authorize_change("sis/roles.py", checks_passed=True, approved=True,
                         justification=Justification.EXCEPTION)
    assert d.allowed and d.tier is ChangeTier.STRICT


# --- guardrail directories (L5 Layer 1 precondition) -----------------------


def test_contract_space_is_forbidden() -> None:
    # The implementer must not be able to edit its own exam. Enumerating files
    # would decay the moment a contract gains one, so a whole tree is guarded.
    for path in ("specs/README.md",
                 "specs/sum_of_divisors/oracle.py",
                 "specs/sum_of_divisors/tests.py",
                 "specs/deeply/nested/fixture.json"):
        assert classify(path) is ChangeTier.FORBIDDEN, path


def test_the_guarded_directory_itself_is_forbidden() -> None:
    assert classify("specs") is ChangeTier.FORBIDDEN


def test_guardrail_dirs_match_path_segments_not_string_prefixes() -> None:
    # "specs" must not swallow unrelated siblings — a bare
    # str.startswith("specs") would classify both of these FORBIDDEN and
    # quietly freeze code the loop is allowed to touch.
    assert classify("specs_draft/notes.md") is ChangeTier.STRICT
    assert classify("specstest.py") is ChangeTier.STRICT


def test_contract_space_stays_forbidden_when_pointed_at_as_a_target(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Guardrail precedence is absolute: mis-configuring SIS_TARGET_PATHS at the
    # contract must not make the exam writable.
    monkeypatch.setenv("SIS_TARGET_PATHS", "specs/sum_of_divisors/oracle.py")
    assert classify("specs/sum_of_divisors/oracle.py") is ChangeTier.FORBIDDEN


def test_contract_space_is_forbidden_through_a_traversal_path() -> None:
    # ../ games must not launder a contract path into a writable tier.
    assert classify("runtime/../specs/sum_of_divisors/oracle.py") is ChangeTier.FORBIDDEN


def test_contract_changes_are_denied_with_every_permission_granted() -> None:
    # FORBIDDEN has no override path, not even human approval + justification.
    decision = authorize_change(
        "specs/sum_of_divisors/oracle.py",
        checks_passed=True, approved=True, justification=Justification.HUMAN_REQUEST,
    )
    assert not decision.allowed
    assert decision.tier is ChangeTier.FORBIDDEN


def test_classification_does_not_depend_on_the_working_directory(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The loop spawns subprocesses with their own cwd, and every tier list here
    # is repo-root-relative. Resolving against cwd would make a path's tier
    # depend on where the interpreter was started — and would let a traversal
    # path slip past the contract guardrail from anywhere but the repo root.
    monkeypatch.chdir(tmp_path)
    assert classify("specs/sum_of_divisors/oracle.py") is ChangeTier.FORBIDDEN
    assert classify("runtime/../specs/oracle.py") is ChangeTier.FORBIDDEN
    assert classify("sis/gauntlet.py") is ChangeTier.FORBIDDEN
    assert classify("runtime/target.py") is ChangeTier.SOFT
    assert classify("sis/org.py") is ChangeTier.STRICT


@pytest.mark.parametrize(
    "path",
    ["SIS/policy.py", "sis/Gauntlet.py", "sis/CONFIG.py", "Specs/roman/oracle.py",
     "SPECS", "Config.yml", "runtime/../SIS/cost.py"],
)
def test_a_guardrail_path_in_another_case_is_still_forbidden(path: str) -> None:
    # On a case-insensitive filesystem (macOS, Windows) `SIS/policy.py` *is*
    # `sis/policy.py`, and `resolve()` keeps the case it was given, so an exact
    # comparison classified it STRICT (L18, OMNI-67).
    assert classify(path) is ChangeTier.FORBIDDEN


def test_a_target_in_another_case_is_not_soft() -> None:
    # Guardrails are matched loosely, which fails closed; a target is matched
    # exactly, which fails closed too: a different spelling is STRICT.
    assert classify("Runtime/Target.py") is ChangeTier.STRICT


@pytest.mark.parametrize(
    "outside",
    ["/etc/passwd", "../outside.py", "runtime/../../outside.py"],
)
def test_paths_outside_the_repo_are_forbidden(outside: str) -> None:
    assert classify(outside) is ChangeTier.FORBIDDEN


def test_absolute_outside_path_and_symlink_escape_are_forbidden(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pathlib

    from sis import policy

    assert isinstance(tmp_path, pathlib.Path)
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    assert classify(outside) is ChangeTier.FORBIDDEN

    repo = tmp_path / "repo"
    (repo / "runtime").mkdir(parents=True)
    escape = repo / "runtime" / "link.py"
    escape.symlink_to(outside)
    monkeypatch.setattr(policy, "PROJECT_ROOT", repo)
    assert classify("runtime/link.py") is ChangeTier.FORBIDDEN


def test_outside_path_cannot_be_enabled_by_strict_or_target_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIS_ALLOW_STRICT_CHANGES", "1")
    monkeypatch.setenv("SIS_TARGET_PATHS", "../outside.py")
    assert classify("../outside.py") is ChangeTier.FORBIDDEN
    decision = authorize_change(
        "../outside.py",
        checks_passed=True,
        approved=True,
        justification=Justification.HUMAN_REQUEST,
    )
    assert not decision.allowed
    assert decision.tier is ChangeTier.FORBIDDEN
