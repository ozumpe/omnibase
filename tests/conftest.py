"""Pytest fixtures / environment for the main test suite.

The target's own acceptance tests are no longer collected here: they live in
``specs/<contract>/tests.py`` and run **inside the gauntlet sandbox**, against
whichever candidate is being validated, where ``import target`` resolves to the
candidate. Running them in this suite would only ever re-test the local
``runtime/target.py`` — a different question from the one the gauntlet asks, and
one that needed a ``sys.path`` hack to answer.
"""

import contextlib
import functools
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, MutableMapping
from pathlib import Path
from typing import Any

import pytest

# --- the developer's shell does not reach the suite (OMNI-59, M23) -----------
#
# A shell set up for a real run (SIS_ADAPTERS=real, SIS_PROPOSER=claude, an
# Anthropic key, AWS credentials) used to change what `pytest` exercised, with
# no sign that it had: real adapters, real spend, the real episodic store.
#
# The scrub runs here, at conftest import, not in a fixture: pytest imports
# this file before any test module, so it runs before anything starts Ray. A
# role actor inherits the driver's environment when it is *created* (the trap
# in CLAUDE.md), so a session fixture that ran after a module-level cluster
# would be too late for that cluster. Test modules that set their own SIS_*
# value at import (test_feature_cycles, test_serve_cloud) still do, after this.

# Everything the engine reads as configuration or a credential: every SIS_*
# name (config keys and EnvSecretSource's credentials alike).
SCRUBBED_PREFIXES = ("SIS_",)
# Credentials read outside that prefix: provider SDKs/clients read their keys
# from the environment (sis/llm.py), boto3 its AWS credentials and profile.
SCRUBBED_NAMES = frozenset({
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
})


def scrub_environment(environ: MutableMapping[str, str]) -> dict[str, str]:
    """Remove what :data:`SCRUBBED_PREFIXES`/:data:`SCRUBBED_NAMES` name.

    Returns what was removed, so the run can name it and a test that opts in
    (:func:`real_env`) can put it back.
    """
    removed = {name: value for name, value in environ.items()
               if name in SCRUBBED_NAMES or name.startswith(SCRUBBED_PREFIXES)}
    for name in removed:
        del environ[name]
    return removed


SCRUBBED_FROM_SHELL = scrub_environment(os.environ)


def pytest_report_header() -> str | None:
    """Name (never show) what the scrub took out of the developer's shell."""
    if not SCRUBBED_FROM_SHELL:
        return None
    return ("ignored from your shell (OMNI-59; opt in with the real_env fixture): "
            + ", ".join(sorted(SCRUBBED_FROM_SHELL)))


@pytest.fixture
def real_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Opt in: this test sees the shell's scrubbed variables again.

    For a test that means to reach a real backend. It reaches this process
    only: a Ray actor created earlier in the session kept the scrubbed
    environment, so pass per-test configuration as an argument, as everywhere
    else. Restored when the test ends.
    """
    if "SIS_SECRETS_FILE" not in SCRUBBED_FROM_SHELL:
        monkeypatch.delenv("SIS_SECRETS_FILE", raising=False)
    for name, value in SCRUBBED_FROM_SHELL.items():
        monkeypatch.setenv(name, value)
    yield dict(SCRUBBED_FROM_SHELL)


# Default the suite to the no-op episodic store so cycle tests neither write to
# the real runtime/episodic.jsonl nor persist CEO state across tests (which would
# leak a tripped breaker from one test into another). Tests that exercise a real
# backend construct it directly on a tmp path or set SIS_EPISODIC_STORE themselves.
os.environ.setdefault("SIS_EPISODIC_STORE", "none")
# Point away from any local secrets.local.yml so developer credentials on disk
# never leak into unit tests (OMNI-281); real_env restores the shell's default.
os.environ.setdefault("SIS_SECRETS_FILE", os.devnull + ".nonexistent")


@pytest.fixture(autouse=True)
def llm_calls(tmp_path_factory: pytest.TempPathFactory,
              monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where this test's model calls are recorded (OMNI-346): never the real
    ``runtime/llm_calls.jsonl``, which a run uploads."""
    from sis import llm_log

    path = tmp_path_factory.getbasetemp() / f"llm_calls-{uuid.uuid4().hex}.jsonl"
    monkeypatch.setattr(llm_log, "LLM_CALLS", path)
    return path


# One accepted step per feature: a cycle that passes opens its PR at once, the
# behaviour every cycle test before OMNI-130 was written against. The
# multi-step feature flow sets its own value, before its cluster starts
# (tests/test_feature_cycles.py).
os.environ.setdefault("SIS_FEATURE_MAX_STEPS", "1")


# Modules whose every test needs a live Ray Serve deployment.
SERVE_MODULES = frozenset({
    "test_live_canary", "test_serve_cloud", "test_loadgen", "test_loop_serve",
})

# Root fixtures that start Serve. Used for modules that are *deliberately split*
# — test_serving.py tests its pure helpers without Serve at all and only a
# handful of tests pay for a deployment, so marking that module wholesale would
# quietly drop its fast half from the default run.
#
# Note what is absent: `handles`. Six modules define a fixture by that name and
# only two of them are Serve tests; the rest are plain Ray actors. Matching on it
# would pull most of the suite into the slow half.
SERVE_FIXTURES = frozenset({"slots", "ray_serve", "served"})


# Shared warm-cluster Ray modules: grouped into two xdist_groups so only two
# workers boot a default-env Ray cluster (reusing it across modules via
# fresh_org), leaving the remaining workers free for non-Ray subprocess tests.
_RAY_GROUP_A = frozenset({
    "test_merge_observation", "test_bootstrap_ready", "test_ceo_fail_closed",
    "test_contract_author_actor",
})
_RAY_GROUP_B = frozenset({
    "test_org", "test_org_failures", "test_org_no_change", "test_brake_persistence",
    "test_cycle_errors", "test_ceo_state", "test_resubmission", "test_cut_off_retry",
    "test_agent_merge",
})
# Modules whose own scope="module" fixture should stay on one worker (custom
# Ray env vars or cached module-level gauntlet results).
_OWN_GROUP_MODULES = frozenset({
    "test_class2_cycles", "test_holdout_cycles", "test_feature_cycles",
    "test_invariant", "test_phase_c_demo",
})
# Longest-processing-time-first ordering for xdist loadgroup: starting the
# grouped Ray/gauntlet buckets at t=0 avoids a straggler tail at the end.
_GROUP_PRIORITY = {
    "test_class2_cycles": 0,
    "ray_a": 1,
    "ray_b": 2,
    "test_holdout_cycles": 3,
    "test_invariant": 4,
    "test_feature_cycles": 5,
    "test_phase_c_demo": 6,
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Apply ``serve`` and ``xdist_group`` markers by module or fixture closure.

    Done here rather than with ``pytestmark`` in each module so there is one
    place to read the rule, and so a module can be partly fast and partly slow
    without a decorator on every function. pytest resolves the whole fixture
    closure into ``fixturenames``, so a test reaching Serve through two layers
    of intermediate fixture is still caught.
    """
    priorities: list[tuple[int, int, pytest.Item]] = []
    for idx, item in enumerate(items):
        module = item.module.__name__.rsplit(".", 1)[-1] if item.module else ""
        group: str | None = None
        if module in SERVE_MODULES or (SERVE_FIXTURES & set(item.fixturenames)):
            item.add_marker(pytest.mark.serve)
        elif module in _RAY_GROUP_A:
            group = "ray_a"
        elif module in _RAY_GROUP_B:
            group = "ray_b"
        elif module in _OWN_GROUP_MODULES:
            group = module
        if group is not None:
            item.add_marker(pytest.mark.xdist_group(group))
        priorities.append((_GROUP_PRIORITY.get(group or "", 10), idx, item))
    priorities.sort(key=lambda entry: (entry[0], entry[1]))
    items[:] = [item for _, _, item in priorities]


# --- the docker sandbox (OMNI-247) ---------------------------------------------
#
# A test that needs docker and the sis-gauntlet image is marked `docker` and
# calls skip_without_docker(). On a laptop without the image it skips. In CI's
# sandbox-docker job, which builds the image and runs `-m docker
# --require-docker`, the same missing image fails the run instead: a gate that
# silently skips is the defect this job exists to catch.

_REQUIRE_DOCKER = False


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-docker", action="store_true", default=False,
        help="fail, rather than skip, a docker-marked test when docker or the "
             "sis-gauntlet image is missing (CI's sandbox-docker job)")


def pytest_configure(config: pytest.Config) -> None:
    global _REQUIRE_DOCKER
    _REQUIRE_DOCKER = bool(config.getoption("--require-docker"))


@functools.cache
def docker_ready() -> bool:
    """Docker answers and the configured sandbox image is present."""
    if shutil.which("docker") is None:
        return False
    from sis import config

    image = str(config.get("sandbox.image"))
    probe = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    return probe.returncode == 0


def skip_without_docker() -> None:
    """Skip this test without the docker sandbox, or fail under --require-docker."""
    if docker_ready():
        return
    reason = "docker or the sis-gauntlet image is not available"
    if _REQUIRE_DOCKER:
        pytest.fail(f"{reason}, and --require-docker is set", pytrace=False)
    pytest.skip(reason)


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    """Say out loud when the default run has skipped the Serve or timing tests.

    The default ``-m 'not serve'`` makes the inner loop fast, and it also makes a
    bare ``pytest`` mean something narrower than "the suite passes". Printing
    that on every run is the cheap half of not repeating OMNI-16, where CI's
    trigger filtered on the PR *base* and a stacked branch merged green having
    verified nothing at all. A green tick should never quietly mean less than it
    appears to; the expensive half is CI, which runs both halves explicitly and
    is pinned by tests/test_test_layout.py.
    """
    del exitstatus
    # Match the *exclusion*, not the word "serve" — the default expression is
    # "not serve", so a naive `"serve" in markexpr` check silences the very
    # notice it was written to print. (It did.)
    markexpr = str(config.getoption("markexpr", "") or "")
    for marker, what in EXCLUDED_HALVES:
        if f"not {marker}" not in markexpr:
            continue
        terminalreporter.write_sep(
            "-",
            f"{what} were NOT run (-m 'not {marker}'). Run "
            f"`poetry run pytest -m {marker} -n 0` before pushing, or let CI do it.",
            yellow=True,
        )


# The halves the default run leaves out, each run serially in CI. `timing`
# (OMNI-141): a verdict that rests on a real benchmark is only as good as the
# CPUs it was timed on, and `-n auto` gives every xdist worker two benchmark
# workers, oversubscribing the box about 3x by construction. That made a
# rejection come out `inconclusive` (L58) and a full cycle that should reach
# the merge gate come out `inconclusive` (OMNI-274).
EXCLUDED_HALVES = (
    ("serve", "Ray Serve integration tests"),
    ("timing", "Benchmark timing tests"),
)


# --- shared worker-level Ray cluster for fast actor tests --------------------
#
# Most Ray-backed test modules run under the default scrubbed environment and
# only need a fresh set of detached org actors, not a brand-new GCS + raylet.
# Keeping one cluster alive per pytest worker (without the dashboard) and
# killing only the named actors between modules avoids ~15-25s of repeated
# cluster startup per module.

_ORG_ACTOR_NAMES = (
    "Workspace", "SelfModel", "CEO", "PM", "CTO", "Designer", "SWE", "QA", "DevOps",
)


def ensure_ray_cluster(*, include_dashboard: bool = True) -> None:
    """Start this worker's Ray cluster once if not already up."""
    import ray

    from sis import org

    if not ray.is_initialized():
        ray.init(
            namespace=org.NAMESPACE,
            ignore_reinit_error=True,
            logging_level=logging.ERROR,
            include_dashboard=include_dashboard,
        )


def reset_org_actors() -> None:
    """Kill named detached org actors so the next bootstrap() starts fresh."""
    import ray

    from sis import org

    if not ray.is_initialized():
        return
    killed: list[str] = []
    for name in _ORG_ACTOR_NAMES:
        try:
            actor = ray.get_actor(name, namespace=org.NAMESPACE)
        except ValueError:
            continue
        ray.kill(actor, no_restart=True)
        killed.append(name)
    deadline = time.monotonic() + 10.0
    for name in killed:
        while time.monotonic() < deadline:
            try:
                ray.get_actor(name, namespace=org.NAMESPACE)
            except ValueError:
                break
            time.sleep(0.02)


class ServeResetError(RuntimeError):
    """The shared Serve cluster could not be emptied before the next test."""


def reset_serve_apps(*, modules: Mapping[str, Any] = sys.modules) -> None:
    """Delete every Ray Serve application, leaving Serve and Ray running.

    Nothing to do if Ray or Serve was never started (an unstarted Serve reports
    no applications). Otherwise a status or delete failure, or an application
    still listed after its delete, raises :class:`ServeResetError` with the
    application's name and the original cause: the cluster is shared, so a
    stale application would leak into the next module. Every application is
    still tried before raising. Session-exit cleanup stays best-effort.
    """
    ray = modules.get("ray")
    if ray is None or not ray.is_initialized():
        return
    serve = modules.get("ray.serve")
    if serve is None:
        return
    try:
        apps = list(serve.status().applications)
    except Exception as exc:
        raise ServeResetError(f"Serve status failed before reuse: {exc!r}") from exc
    failed: list[tuple[str, Exception]] = []
    for name in apps:
        try:
            serve.delete(name, _blocking=True)
        except Exception as exc:
            failed.append((name, exc))
    if failed:
        details = "; ".join(f"{name!r}: {exc!r}" for name, exc in failed)
        raise ServeResetError(f"could not delete Serve application(s): {details}") from failed[0][1]
    try:
        left = sorted(serve.status().applications)
    except Exception as exc:
        raise ServeResetError(f"Serve status failed after the reset: {exc!r}") from exc
    if left:
        raise ServeResetError("Serve applications still running after the reset: "
                              + ", ".join(repr(n) for n in left))


def ensure_ray_serve() -> None:
    """Start this worker's Ray + Serve cluster once (dashboard disabled for serve tests)."""
    serve = pytest.importorskip("ray.serve")
    ensure_ray_cluster(include_dashboard=False)
    serve.start(logging_config={"log_level": "ERROR"})
    reset_serve_apps()


@contextlib.contextmanager
def fresh_org() -> Iterator[dict[str, Any]]:
    """Yield a freshly bootstrapped org on this worker's warm Ray cluster."""
    from sis import org

    ensure_ray_cluster()
    reset_org_actors()
    try:
        yield org.bootstrap()
    finally:
        reset_org_actors()


@contextlib.contextmanager
def fresh_serve_org() -> Iterator[dict[str, Any]]:
    """Yield a freshly bootstrapped org on a shared serve-test Ray cluster (no dashboard)."""
    from sis import org

    ensure_ray_cluster(include_dashboard=False)
    reset_serve_apps()
    reset_org_actors()
    try:
        yield org.bootstrap()
    finally:
        try:
            reset_serve_apps()
        finally:
            reset_org_actors()


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """Shut down the worker's shared Ray/Serve cluster cleanly at session end."""
    del session, exitstatus
    serve = sys.modules.get("ray.serve")
    if serve is not None:
        with contextlib.suppress(Exception):
            serve.shutdown()
    ray = sys.modules.get("ray")
    if ray is not None and ray.is_initialized():
        ray.shutdown()
