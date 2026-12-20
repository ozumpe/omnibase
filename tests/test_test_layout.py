"""The test suite's own configuration is load-bearing, so it gets tests.

The default ``pytest`` run excludes the ``serve`` marker to keep the inner loop
fast. That makes a bare ``pytest`` narrower than "the suite passes" — fine for a
developer mid-change, dangerous as a merge gate. This repo has been bitten by
that exact shape once: OMNI-16, where the CI trigger filtered on the PR's *base*
branch, so a PR stacked on a feature branch skipped CI entirely and could merge
looking green having verified nothing.

So the arrangement is pinned rather than trusted: the marker is registered, the
rule that applies it covers every module that starts Serve, and CI runs the
half the default run skips.
"""

from __future__ import annotations

import tomllib

import pytest

from sis.paths import PROJECT_ROOT
from tests import conftest
from tests.conftest import SERVE_FIXTURES, SERVE_MODULES

CI_WORKFLOW = PROJECT_ROOT / ".github/workflows/ci.yml"
PYPROJECT = PROJECT_ROOT / "pyproject.toml"
TESTS_DIR = PROJECT_ROOT / "tests"

# Built at runtime rather than written literally, so this file does not match
# its own detector below. (It did, first time.)
_SERVE_CALLS = tuple(f"serve.{verb}(" for verb in ("start", "run"))


def _pytest_config() -> dict[str, object]:
    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    tool = data["tool"]
    assert isinstance(tool, dict)
    config = tool["pytest"]["ini_options"]
    assert isinstance(config, dict)
    return config


def test_the_serve_marker_is_registered() -> None:
    # An unregistered marker is a warning, not an error, so a typo in
    # `pytest.mark.serve` would silently mark nothing and slow nothing down.
    markers = _pytest_config()["markers"]
    assert isinstance(markers, list)
    assert any(str(m).startswith("serve:") for m in markers)


def test_the_default_run_excludes_the_serve_marker_and_parallelises() -> None:
    addopts = str(_pytest_config()["addopts"])
    assert "not serve" in addopts
    assert "-n auto" in addopts


def test_every_module_that_starts_serve_is_covered_by_the_marking_rule() -> None:
    """A new Serve module must join the rule, not quietly rejoin the fast run.

    Static rather than collection-based on purpose: this has to fail when the
    module is *added*, not only when someone happens to run the slow half.
    """
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == "test_test_layout.py":
            continue
        source = path.read_text(encoding="utf-8")
        if not any(call in source for call in _SERVE_CALLS):
            continue
        module = path.stem
        defines_serve_fixture = any(f"def {name}(" in source for name in SERVE_FIXTURES)
        assert module in SERVE_MODULES or defines_serve_fixture, (
            f"{path.name} starts Ray Serve but nothing marks it: add it to "
            "SERVE_MODULES in tests/conftest.py, or give it one of the "
            f"{sorted(SERVE_FIXTURES)} fixtures"
        )


def test_the_split_module_keeps_its_fast_half_in_the_default_run() -> None:
    """test_serving.py is deliberately part-fast, part-slow.

    Marking it wholesale would be the easy mistake and would silently drop its
    pure helper tests — the ones worth running on every save — out of the
    default run.
    """
    assert "test_serving" not in SERVE_MODULES
    source = (TESTS_DIR / "test_serving.py").read_text(encoding="utf-8")
    assert "def slots(" in source, "the fixture the marking rule keys on has moved"


def test_ci_runs_the_half_the_default_run_skips() -> None:
    """The expensive half of not repeating OMNI-16.

    If this fails, the Serve tests run *nowhere*: not locally (excluded by
    default) and not in CI. That is worse than having no marker at all, because
    the tick still goes green.
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "-m serve" in workflow, (
        "CI must run the serve-marked tests explicitly; the default addopts "
        "exclude them, so without this step they run nowhere"
    )


def test_the_serve_gate_in_ci_is_serial_via_a_flag_xdist_understands() -> None:
    """They bind a fixed port and share one Ray cluster, so workers fight.

    Specifically ``-n 0`` and not ``-p no:xdist``: disabling the plugin leaves
    ``addopts``' own ``-n auto`` unparsed, and pytest exits on an unrecognised
    argument instead of running anything. That failure looks like a broken CI
    config rather than a broken test, so it is worth pinning the working form.
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    serve_line = next(line for line in workflow.splitlines() if "-m serve" in line)
    assert "-n 0" in serve_line
    assert "no:xdist" not in serve_line


def test_the_fast_shards_form_a_complete_partition() -> None:
    """Every fast module runs in exactly one shard, including future ones."""
    fast_job = _job_block(CI_WORKFLOW.read_text(encoding="utf-8"), "fast")
    assert "shard: [actors, unit]" in fast_job
    actors_line = next(line for line in fast_job.splitlines() if "ACTORS=" in line)
    actors = actors_line.split('ACTORS="', 1)[1].rstrip('"').split()
    assert actors, "actors shard must name at least one test module"
    for rel in actors:
        assert (PROJECT_ROOT / rel).is_file(), f"fast actors shard names missing file {rel}"
    assert "--ignore=$f" in fast_job, (
        "the unit shard must ignore the exact ACTORS list so any new test module runs there"
    )


def test_the_timing_shards_form_a_complete_partition() -> None:
    """Every timing module runs in exactly one shard, including future ones."""
    timing_job = _job_block(CI_WORKFLOW.read_text(encoding="utf-8"), "timing")
    targets = [
        line.split("target:", 1)[1].strip()
        for line in timing_job.splitlines()
        if "target:" in line
    ]
    assert len(targets) == 2
    included = set(targets[0].split())
    ignored = {tok.removeprefix("--ignore=") for tok in targets[1].split()
               if tok.startswith("--ignore=")}
    assert included and included == ignored, (
        "the second timing shard must ignore exactly the files the first shard runs, "
        "so any newly added timing module automatically runs in the second shard"
    )
    for rel in included:
        assert (PROJECT_ROOT / rel).is_file(), f"timing shard names missing file {rel}"


def test_the_serve_shards_form_a_complete_partition() -> None:
    """Every Serve module runs in exactly one shard, including future ones."""
    serve_job = _job_block(CI_WORKFLOW.read_text(encoding="utf-8"), "serve")
    targets = [
        line.split("target:", 1)[1].strip()
        for line in serve_job.splitlines()
        if "target:" in line
    ]
    assert len(targets) == 2
    included = set(targets[0].split())
    ignored = {tok.removeprefix("--ignore=") for tok in targets[1].split()
               if tok.startswith("--ignore=")}
    assert included and included == ignored, (
        "the second serve shard must ignore exactly the files the first shard runs, "
        "so any newly added Serve module automatically runs in the second shard"
    )


def test_the_files_this_module_asserts_about_exist() -> None:
    # Without this, every assertion above could pass vacuously if a path moved.
    assert CI_WORKFLOW.is_file()
    assert PYPROJECT.is_file()


def test_the_marking_rule_actually_selects_the_serve_modules() -> None:
    """The rule in conftest is what does the work, so check it, not just config.

    Deliberately *not* a serve-marked canary that fails if it ever executes:
    such a test can only pass by never running, which means it fails in the very
    CI gate that runs the slow half. Asserting the rule's inputs is the same
    guarantee without the contradiction.
    """
    assert SERVE_MODULES, "no module is marked slow; the fast run is not fast"
    for module in SERVE_MODULES:
        assert (TESTS_DIR / f"{module}.py").is_file(), (
            f"SERVE_MODULES names {module}, which no longer exists — the rule is "
            "silently covering nothing"
        )
    for fixture in SERVE_FIXTURES:
        assert any(
            f"def {fixture}(" in path.read_text(encoding="utf-8")
            for path in TESTS_DIR.glob("test_*.py")
        ), f"SERVE_FIXTURES names {fixture}, which no test module defines"


# --- OMNI-60: parallel jobs and the docs-only fast path -------------------------


def _job_block(workflow: str, job: str) -> str:
    """The text of one top-level job in ci.yml (no YAML parser in the dev deps)."""
    lines = workflow.splitlines()
    start = lines.index(f"  {job}:")
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("  ") and not lines[i].startswith("   ")
                and lines[i].strip().endswith(":") and not lines[i].strip().startswith("#")),
               len(lines))
    return "\n".join(lines[start:end])


def test_the_required_check_waits_for_every_job_and_always_reports() -> None:
    """`test` is the one required context, so its shape is the whole guarantee.

    It must depend on every job (or a failure there could not fail it), and run
    even when they were skipped or failed (or it would not report at all, and
    the PR would wait on a required check that never comes).
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    gate = _job_block(workflow, "test")
    assert "needs: [changes, lint, fast, timing, serve, sandbox-docker, docs]" in gate
    assert "if: always()" in gate
    assert "scripts/ci_gate.py verdict" in gate


def test_the_workflow_is_never_skipped_by_path_filters() -> None:
    # paths-ignore skips the *whole* run, so the required `test` never reports.
    # Comments may explain why it is absent; only configuration counts.
    config = [line.split("#", 1)[0] for line in
              CI_WORKFLOW.read_text(encoding="utf-8").splitlines()]
    assert not any("paths-ignore" in line or "paths:" in line for line in config)


def test_the_suites_run_on_code_changes_and_the_docs_gate_on_docs_changes() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    for job in ("lint", "fast", "timing", "serve", "sandbox-docker"):
        assert "if: needs.changes.outputs.docs_only != 'true'" in _job_block(workflow, job)
    docs = _job_block(workflow, "docs")
    assert "if: needs.changes.outputs.docs_only == 'true'" in docs
    assert "-m docs" in docs


DOCS_SUFFIXES = ('.md"', '.svg"', '.png"')


def test_the_docs_marker_is_registered() -> None:
    markers = _pytest_config()["markers"]
    assert isinstance(markers, list)
    assert any(str(m).startswith("docs:") for m in markers)


def test_every_test_that_reads_the_repos_markdown_is_marked_docs() -> None:
    """A docs-only PR runs only `-m docs`, so an unmarked reader goes unrun there.

    Heuristic, and deliberately so: a module that globs for Markdown, or joins a
    `.md`, `.svg` or `.png` path (what a docs-only PR may change) onto
    PROJECT_ROOT, reads the repository's docs (OMNI-268: test_brand checks the
    committed marks). A generated README in a temp directory does not, and is
    not flagged.
    """
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == "test_test_layout.py":
            continue
        source = path.read_text(encoding="utf-8")
        reads_docs = '"*.md"' in source or any(
            "PROJECT_ROOT" in line and any(ext in line for ext in DOCS_SUFFIXES)
            for line in source.splitlines())
        if reads_docs:
            assert "mark.docs" in source, (
                f"{path.name} reads the repo's docs but is not marked `docs`, so a "
                "docs-only PR would skip it in CI"
            )


# --- OMNI-247: the docker sandbox gate -----------------------------------------


def test_the_docker_marker_is_registered() -> None:
    markers = _pytest_config()["markers"]
    assert isinstance(markers, list)
    assert any(str(m).startswith("docker:") for m in markers)


def test_ci_builds_the_sandbox_image_and_requires_the_docker_tests() -> None:
    """A docker-marked test that skips in CI is the defect, so the job must not."""
    job = _job_block(CI_WORKFLOW.read_text(encoding="utf-8"), "sandbox-docker")
    assert "docker build -t sis-gauntlet:latest -f Dockerfile.gauntlet ." in job
    run = next(line for line in job.splitlines() if "-m docker" in line)
    assert "--require-docker" in run
    assert "-n 0" in run


@pytest.mark.parametrize("required", [False, True])
def test_a_missing_sandbox_skips_unless_docker_is_required(
    required: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conftest, "docker_ready", lambda: False)
    monkeypatch.setattr(conftest, "_REQUIRE_DOCKER", required)
    expected = pytest.fail.Exception if required else pytest.skip.Exception
    with pytest.raises(expected, match="sis-gauntlet image"):
        conftest.skip_without_docker()


def test_every_docker_test_is_marked_and_uses_the_one_probe() -> None:
    """A module that skips without docker must mark those tests `docker`.

    Unmarked, `-m docker` never selects them and CI's sandbox job runs nothing
    of theirs. And the probe lives once, in conftest: a private copy would skip
    where --require-docker should have failed.
    """
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == "test_test_layout.py":
            continue
        source = path.read_text(encoding="utf-8")
        assert "def _docker_ready(" not in source, (
            f"{path.name} probes docker itself; use tests.conftest.skip_without_docker")
        if "skip_without_docker()" in source:
            assert "mark.docker" in source, (
                f"{path.name} needs docker but marks no test `docker`")


def test_commit_lint_lets_only_this_repos_release_pr_through() -> None:
    """OMNI-63: develop -> main is not re-judged, and nothing else escapes.

    The exemption is keyed on head *and* base *and* the head repository — on a
    public repo a fork can name its branch `develop`, and that PR must be
    checked like any other.
    """
    workflow = (PROJECT_ROOT / ".github/workflows/commit-lint.yml").read_text(encoding="utf-8")
    lines = workflow.splitlines()
    at = next(i for i, line in enumerate(lines) if '"$HEAD_REF" = "develop"' in line)
    condition = " ".join(lines[at:at + 2])  # the if spans two lines
    assert '"$BASE_REF" = "main"' in condition
    assert '"$HEAD_REPO" = "$THIS_REPO"' in condition


# --- OMNI-141 (L58) and OMNI-274: benchmark timing runs serially ---------------
#
# A verdict that rests on a real benchmark is only as good as the CPUs it was
# timed on. Under `-n auto` every xdist worker starts two benchmark workers, so
# the default run oversubscribes the box about 3x by construction: a rejection
# came out `inconclusive` instead of `no improvement` (L58), and a full cycle
# that should reach the merge gate came out `inconclusive` (OMNI-274). Those
# tests are marked `timing`, left out of the parallel run, and run serially.

# Tests a parallel run has made flaky, by the ticket that saw it.
TIMING_FLAKES = {
    "OMNI-141": ("test_adversarial", "test_fast_on_typical_inputs_but_slower_in_total_is_rejected"),
    "OMNI-274": ("test_org", "test_full_cycle_reaches_human_merge_gate"),
    "OMNI-141 (comment of 2026-12-04)": (
        "test_gauntlet", "test_improvement_over_provided_baseline_passes"),
    # The develop blue/green judge times live calls the same way.
    "OMNI-310": ("test_develop_platform", "test_a_merge_that_passes_switches_blue_and_green"),
    "OMNI-310 (the slower merge)": ("test_develop_platform", "test_a_slower_merge_is_retired"),
}


def _marks_of(module: str, test: str) -> set[str]:
    import importlib

    mod = importlib.import_module(f"tests.{module}")
    marks = list(getattr(mod, "pytestmark", []))
    marks += getattr(getattr(mod, test), "pytestmark", [])
    return {mark.name for mark in marks}


def test_the_timing_marker_is_registered() -> None:
    markers = _pytest_config()["markers"]
    assert isinstance(markers, list)
    assert any(str(m).startswith("timing:") for m in markers)


def test_the_default_run_excludes_the_timing_marker() -> None:
    addopts = str(_pytest_config()["addopts"])
    assert "not timing" in addopts


def test_ci_runs_the_timing_tests_serially_in_the_timing_job() -> None:
    """Excluded by default, so without this job they would run nowhere."""
    timing = _job_block(CI_WORKFLOW.read_text(encoding="utf-8"), "timing")
    line = next((ln for ln in timing.splitlines() if "-m \"timing" in ln), None)
    assert line is not None, "the timing job must run the timing-marked tests"
    assert "-n 0" in line and "no:xdist" not in line


@pytest.mark.parametrize("ticket", sorted(TIMING_FLAKES))
def test_the_tests_a_parallel_run_made_flaky_are_marked_timing(ticket: str) -> None:
    module, test = TIMING_FLAKES[ticket]
    assert "timing" in _marks_of(module, test), (
        f"{module}::{test} ({ticket}) judges a real benchmark; mark it "
        "@pytest.mark.timing so it runs serially")
