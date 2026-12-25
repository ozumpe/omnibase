"""Tests for the gauntlet validator."""

import contextlib
import os
import pathlib
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from sis import gauntlet
from sis.contract import SORT, default_contract
from sis.paths import OPTIMISED_CANDIDATE_PATH, TARGET_PATH
from tests.conftest import skip_without_docker

_GOOD_CODE = OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")
_BASELINE = 0.05  # advisory baseline (decision now uses an in-sandbox measurement)

# A candidate that hardcodes exactly the inputs the static pytest suite checks
# (and the old fixed benchmark input) but returns garbage everywhere else.
# It PASSES mypy + pytest, so only the differential-correctness gate can catch it.
_GAMING_CODE = '''
import time

_KNOWN = {1: 1, 6: 12, 12: 28, 28: 56, 7: 8, 13: 14, 496: 992, 8128: 16256}


def sum_of_divisors(n: int) -> int:
    return _KNOWN.get(n, 0)


def benchmark(n: int = 10_000, repetitions: int = 5) -> float:
    return 1e-9  # pretends to be blazing fast
'''


@pytest.mark.timing
def test_good_code_passes() -> None:
    result = gauntlet.validate(_GOOD_CODE, _BASELINE)
    assert result.passed, f"Expected pass, got: {result.reason}\n{result.errors}"
    assert result.latency_seconds is not None
    assert result.latency_seconds < _BASELINE


def test_syntax_error_fails() -> None:
    result = gauntlet.validate("def foo(: pass", 1.0)
    assert not result.passed
    assert "SyntaxError" in result.reason


def test_identical_candidate_rejected_as_noop() -> None:
    # M3 regression: a candidate byte-identical to the baseline is a no-op —
    # rejected before the benchmark, where at the µs floor the ≥10% margin is
    # pure timing noise. (The stub re-proposes identical code once its own
    # optimisation has merged; that must not open a no-op PR.)
    fast = OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")
    result = gauntlet.validate(fast, _BASELINE, baseline_source=fast)
    assert not result.passed
    assert "no change" in result.reason


@pytest.mark.timing
def test_validate_benchmarks_against_provided_baseline() -> None:
    # H1 regression: the candidate must be benchmarked against the baseline the
    # caller supplies (the merged target), not the local runtime/target.py. A
    # naive O(n) candidate measured against an O(√n) baseline_source is reliably
    # ~100× slower → rejected as "no improvement". If validate fell back to the
    # (also naive) local file, naive-vs-naive would be a coin-flip instead.
    naive = TARGET_PATH.read_text(encoding="utf-8")
    fast_baseline = OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")
    result = gauntlet.validate(naive, _BASELINE, baseline_source=fast_baseline)
    assert not result.passed
    assert "no improvement" in result.reason


@pytest.mark.timing
def test_improvement_over_provided_baseline_passes() -> None:
    # The optimised candidate beats an explicit naive baseline_source and passes.
    naive = TARGET_PATH.read_text(encoding="utf-8")
    fast = OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")
    result = gauntlet.validate(fast, _BASELINE, baseline_source=naive)
    assert result.passed, f"Expected pass, got: {result.reason}\n{result.errors}"


def test_benchmark_gaming_is_rejected() -> None:
    # Passes mypy + the static pytest cases, but disagrees with the reference
    # on randomised inputs → must be caught by differential correctness.
    result = gauntlet.validate(_GAMING_CODE, _BASELINE)
    assert not result.passed
    assert "correctness mismatch" in result.reason


_NETWORK_CODE = '''
import socket


def sum_of_divisors(n: int) -> int:
    socket.create_connection(("example.com", 80))  # try to phone home
    return n


def benchmark(n: int = 10_000, repetitions: int = 5) -> float:
    return 1e-9
'''


def test_measure_baseline_runs_in_sandbox() -> None:
    # The committed target benchmarks to a positive latency, measured in the
    # gauntlet sandbox — never exec'd in this (main) process.
    b = gauntlet.measure_baseline()
    assert isinstance(b, float) and b > 0


def test_measure_baseline_unmeasurable_returns_zero(capsys) -> None:  # type: ignore[no-untyped-def]
    # Source lacking sum_of_divisors → advisory 0.0, not a crash — but it must
    # say so loudly rather than silently feeding a bogus number downstream (L7).
    assert gauntlet.measure_baseline("x = 1\n") == 0.0
    assert "measure_baseline" in capsys.readouterr().err


def test_sandbox_env_scrubs_credentials(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from sis.gauntlet import _sandbox_env

    monkeypatch.setenv("SIS_ATLASSIAN_API_TOKEN", "secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    env = _sandbox_env(home="/tmp/x", pythonpath="/tmp/x")
    assert "SIS_ATLASSIAN_API_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"]  # still runnable


@pytest.fixture
def ordinary_user(monkeypatch):  # type: ignore[no-untyped-def]
    """Pin the host uid/gid, so docker-arg tests don't depend on who runs them."""
    monkeypatch.setattr(gauntlet.os, "getuid", lambda: 1000)
    monkeypatch.setattr(gauntlet.os, "getgid", lambda: 1000)


def test_docker_args_are_locked_down(ordinary_user: None) -> None:
    from sis.gauntlet import _docker_args

    args = _docker_args("/tmp/sandbox123", {"PYTHONPATH": "/tmp/sandbox123",
                                            "PATH": "/usr/bin"}, "sis-gauntlet:latest",
                        "sis-gauntlet-abc123")
    joined = " ".join(args)
    assert "--network none" in joined            # no egress
    assert "--cap-drop ALL" in joined            # no capabilities
    assert "no-new-privileges" in joined
    assert "--read-only" in joined               # immutable rootfs
    assert "--name sis-gauntlet-abc123" in joined   # killable by name on timeout
    assert "--memory" in joined and "--cpus" in joined  # bounded resources
    assert "--log-driver none" in joined         # no daemon-side copy of its output (H11)
    # No swap beyond --memory, and a cap on any one file it writes (OMNI-245).
    memory = args[args.index("--memory") + 1]
    assert args[args.index("--memory-swap") + 1] == memory
    assert "--ulimit fsize=" in joined
    assert "-v /tmp/sandbox123:/tmp/sandbox123:rw" in joined  # only the temp dir
    assert args[-1] == "sis-gauntlet:latest"
    # PATH is left to the image; PYTHONPATH is forwarded for sitecustomize.
    assert "-e PYTHONPATH=/tmp/sandbox123" in joined
    assert "-e PATH=" not in joined


def test_docker_args_confine_to_a_cpu_only_when_asked(ordinary_user: None) -> None:
    # OMNI-154: a cpuset, which cannot be left from inside. --cpus is a quota.
    env = {"HOME": "/t", "PATH": "/usr/bin"}
    plain = gauntlet._docker_args("/t", env, "image", "name")
    assert "--cpuset-cpus" not in plain
    confined = gauntlet._docker_args("/t", env, "image", "name", cpuset="3")
    assert confined[confined.index("--cpuset-cpus") + 1] == "3"
    assert confined.index("--cpuset-cpus") < confined.index("image")



def test_docker_args_forward_no_host_credentials(ordinary_user: None) -> None:
    from sis.gauntlet import _docker_args

    # Only the scrubbed env keys are forwarded — a stray token must not appear.
    env = {"PYTHONPATH": "/t", "HOME": "/t"}  # what _sandbox_env produces
    joined = " ".join(_docker_args("/t", env, "img", "sis-gauntlet-x"))
    assert "TOKEN" not in joined and "SECRET" not in joined and "KEY" not in joined


def test_every_docker_args_test_pins_the_uid() -> None:
    # OMNI-173: _docker_args refuses root, so a test that calls it without
    # pinning the uid fails wherever the suite runs as root (a cloud session's
    # container), while CI, which is not root, stays green.
    import ast
    import inspect
    import sys

    tree = ast.parse(inspect.getsource(sys.modules[__name__]))
    unpinned = [
        fn.name for fn in tree.body
        if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_")
        and "_docker_args" in ast.unparse(fn)
        and "ordinary_user" not in [a.arg for a in fn.args.args]
        and "getuid" not in ast.unparse(fn)
    ]
    assert unpinned == [], f"pin the uid with the ordinary_user fixture: {unpinned}"


def test_docker_sandbox_runs_as_the_host_user(ordinary_user: None) -> None:
    # Linux regression, found rehearsing OMNI-29: the temp dir is 0700 and owned
    # by the host user, so a container running as the image's own uid (10001)
    # got "Permission denied" opening the candidate on native Linux — every
    # docker gate failed. Docker Desktop's file sharing ignores ownership, which
    # is why no Mac run ever showed it. The container must run as the owner of
    # the one directory it is given.
    args = gauntlet._docker_args("/t", {"HOME": "/t"}, "img", "sis-gauntlet-x")
    assert args[args.index("--user") + 1] == "1000:1000"


def test_docker_sandbox_refuses_to_run_as_root(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # As root, the host uid would make candidate code root inside the container.
    monkeypatch.setattr(gauntlet.os, "getuid", lambda: 0)
    monkeypatch.setattr(gauntlet.os, "getgid", lambda: 0)
    with pytest.raises(RuntimeError, match="will not run as root"):
        gauntlet._docker_args("/t", {"HOME": "/t"}, "img", "sis-gauntlet-x")
    # ...and the precondition says so up front, not halfway through a cycle.
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    monkeypatch.setattr(gauntlet.shutil, "which", lambda _: "/usr/bin/docker")
    with pytest.raises(RuntimeError, match="will not run as root"):
        gauntlet.ensure_sandbox_ready()


def test_docker_timeout_kills_the_container(monkeypatch, ordinary_user) -> None:  # type: ignore[no-untyped-def]
    # M1 regression: a SIGKILL to `docker run` leaves the container running, so
    # on timeout the gauntlet must `docker kill` it by name — otherwise an
    # infinite-loop candidate burns host CPU forever. Mocked: no real daemon.
    import subprocess

    from sis import gauntlet

    monkeypatch.setenv("SIS_SANDBOX", "docker")
    monkeypatch.setenv("SIS_GAUNTLET_TIMEOUT", "1")

    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, 1)  # candidate never terminates
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "false\n", "")  # it stopped
        return subprocess.CompletedProcess(cmd, 0, "", "")  # the docker kill

    monkeypatch.setattr(gauntlet.subprocess, "run", fake_run)
    # The gate itself runs through the bounded reader (OMNI-245).
    monkeypatch.setattr(gauntlet, "_bounded_run",
                        lambda cmd, **kwargs: fake_run(cmd))

    result = gauntlet._run([gauntlet._PY, "-c", "pass"], "/tmp/x", {"PYTHONPATH": "/tmp/x"})

    assert result.returncode == 124 and "timed out" in result.stderr
    run_cmd = next(c for c in calls if c[:2] == ["docker", "run"])
    name = run_cmd[run_cmd.index("--name") + 1]
    assert ["docker", "kill", name] in calls  # the leaked container was stopped


class _Docker:
    """A docker CLI double: ``kill`` answers from ``kills`` in turn, ``inspect``
    from ``states`` in turn (each a CompletedProcess or an exception to raise),
    on a fake clock that each sleep advances."""

    def __init__(self, kills: list[object], states: list[object]) -> None:
        self.kills, self.states = kills, states
        self.calls: list[str] = []
        self.now = 0.0

    def run(self, cmd: list[str], *args: object, **kwargs: object) -> object:
        verb = cmd[1]
        self.calls.append(verb)
        queue = self.kills if verb == "kill" else self.states
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _cp(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], code, out, err)


@pytest.fixture
def docker_cli(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Docker]:
    def install(kills: list[object], states: list[object]) -> _Docker:
        fake = _Docker(kills, states)
        monkeypatch.setattr(gauntlet.subprocess, "run", fake.run)
        monkeypatch.setattr(gauntlet.time, "sleep", fake.sleep)
        monkeypatch.setattr(gauntlet.time, "monotonic", lambda: fake.now)
        return fake
    return install


def test_a_killed_container_is_waited_for_until_it_stops(
        docker_cli: Callable[..., _Docker]) -> None:
    # OMNI-342: `docker kill` returned while the container still ran on a loaded
    # CI runner, and the worker reported it stopped. The kill now returns only
    # once docker says the container has stopped.
    fake = docker_cli([_cp(0)], [_cp(0, "true\n"), _cp(0, "true\n"), _cp(0, "false\n")])
    assert gauntlet._docker_kill("sis-worker-x") is True
    assert fake.calls.count("inspect") == 3 and fake.calls[-1] == "inspect"


def test_a_kill_that_timed_out_is_sent_again(docker_cli: Callable[..., _Docker]) -> None:
    fake = docker_cli([subprocess.TimeoutExpired(["docker"], 10), _cp(0)],
                      [_cp(0, "true\n"), _cp(1, err="Error: No such object: sis-worker-x")])
    assert gauntlet._docker_kill("sis-worker-x") is True
    assert fake.calls == ["kill", "inspect", "kill", "inspect"]


def test_a_container_that_never_stops_is_reported_not_hidden(
        docker_cli: Callable[..., _Docker], capsys: pytest.CaptureFixture[str]) -> None:
    # Neither a running container nor a docker that cannot be asked counts as stopped.
    for state in (_cp(0, "true\n"), _cp(1, err="Cannot connect to the Docker daemon")):
        fake = docker_cli([_cp(0)], [state])
        assert gauntlet._docker_kill("sis-worker-x", wait_s=2.0) is False
        assert 2.0 <= fake.now < 3.0  # bounded by the wait
        assert "sis-worker-x still runs" in capsys.readouterr().err


def test_a_missing_socket_is_not_a_missing_container(
        docker_cli: Callable[..., _Docker]) -> None:
    fake = docker_cli([_cp(1)], [_cp(1, err="dial unix docker.sock: connect: no such file "
                                            "or directory")])
    assert gauntlet._docker_kill("x", wait_s=15.0) is False
    assert fake.calls.count("kill") <= 12      # it backs off instead of asking 75 times
    assert fake.now <= 15.1


def test_a_docker_call_never_outlasts_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    now, allowed = [0.0], []

    def hang(cmd: list[str], *, timeout: float, **_: object) -> None:
        allowed.append(timeout)
        now[0] += timeout
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(gauntlet.subprocess, "run", hang)
    monkeypatch.setattr(gauntlet.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gauntlet.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    assert gauntlet._docker_kill("x", wait_s=15.0) is False
    assert max(allowed) == 10.0 and now[0] < 15.5


def test_a_gone_container_costs_one_kill_and_one_look(
        docker_cli: Callable[..., _Docker]) -> None:
    fake = docker_cli([_cp(1, err="No such container")],
                      [_cp(1, err="Error response from daemon: No such container: x")])
    assert gauntlet._docker_kill("x") is True
    assert fake.calls == ["kill", "inspect"] and fake.now == 0.0


def test_network_egress_is_blocked() -> None:
    # A candidate that tries to open a connection is stopped by the sandbox.
    result = gauntlet.validate(_NETWORK_CODE, _BASELINE)
    assert not result.passed
    assert any("network egress blocked" in line for line in result.errors)


_UDP_CODE = '''
import socket


def sum_of_divisors(n: int) -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(b"leak", ("8.8.8.8", 53))  # UDP needs no connect() — L13 gap
    return n


def benchmark(n: int = 10_000, repetitions: int = 5) -> float:
    return 1e-9
'''

_DNS_CODE = '''
import socket


def sum_of_divisors(n: int) -> int:
    socket.getaddrinfo("exfil.example.com", 80)  # DNS is egress too — L13 gap
    return n


def benchmark(n: int = 10_000, repetitions: int = 5) -> float:
    return 1e-9
'''


def test_udp_egress_is_blocked() -> None:
    # L13: UDP sendto (no connect) must be blocked by the soft sandbox too.
    result = gauntlet.validate(_UDP_CODE, _BASELINE)
    assert not result.passed
    assert any("network egress blocked" in line for line in result.errors)


def test_dns_resolution_is_blocked() -> None:
    # L13: getaddrinfo (DNS) is egress and a data-exfil channel — also blocked.
    result = gauntlet.validate(_DNS_CODE, _BASELINE)
    assert not result.passed
    assert any("network egress blocked" in line for line in result.errors)


def test_mypy_failure_fails() -> None:
    bad_typed = "def sum_of_divisors(n): return n\ndef benchmark(n=1,repetitions=1): return 0.0\n"
    result = gauntlet.validate(bad_typed, 1.0)
    assert not result.passed
    assert "mypy" in result.reason


def test_missing_acceptance_tests_blame_the_harness_not_the_candidate() -> None:
    # Regression (2026-07-28 minor list): with the suite absent, the gate fell
    # through to `pytest <a directory that was never created>`, which exits
    # non-zero and was reported as "pytest failed" — a perfectly good candidate
    # rejected with a reason pointing at the wrong side of the fence. Must still
    # fail closed (a correctness gate that did not run is not a pass) but name
    # the harness as the cause. Now driven by the contract, not a module global.
    broken = replace(default_contract(), tests_path="specs/does_not_exist/tests.py")
    result = gauntlet.validate(_GOOD_CODE, _BASELINE, contract=broken)
    assert not result.passed
    assert result.reason.startswith("harness:")
    assert "pytest failed" not in result.reason


def test_missing_contract_oracle_blames_the_harness() -> None:
    # Same principle for the other half of the contract: without the oracle
    # there is no reference to differ against and no inputs to benchmark over,
    # so the candidate cannot be judged — that is the harness's fault, not the
    # candidate's, and must not be recorded as a correctness mismatch.
    broken = replace(default_contract(), oracle_path="specs/does_not_exist/oracle.py")
    result = gauntlet.validate(_GOOD_CODE, _BASELINE, contract=broken)
    assert not result.passed
    assert result.reason.startswith("harness:")
    assert "correctness mismatch" not in result.reason


def test_candidate_missing_the_contract_entry_fails_the_interface_gate() -> None:
    # A candidate that is valid, typed, and fast but exports the wrong function
    # is not a candidate for *this* contract. Before the contract existed this
    # surfaced as "benchmark script crashed" — an AttributeError deep in the
    # harness rather than a statement about the diff.
    wrong_api = (
        "def totally_different(n: int) -> int:\n"
        "    return n\n"
        "def benchmark(n: int = 1, repetitions: int = 1) -> float:\n"
        "    return 0.0\n"
    )
    result = gauntlet.validate(wrong_api, _BASELINE)
    assert not result.passed
    assert result.reason.startswith("interface:")
    assert "sum_of_divisors" in result.reason


@pytest.mark.timing
def test_the_margin_comes_from_the_contract() -> None:
    # IMPROVEMENT_MARGIN used to be a module constant, so every target had to
    # want the same 10%. A contract demanding a 99.99% cut must reject the same
    # candidate the default contract accepts.
    strict = replace(default_contract(), max_latency_ratio=0.0001)
    result = gauntlet.validate(_GOOD_CODE, _BASELINE, contract=strict)
    assert not result.passed
    assert "no improvement" in result.reason


def test_stub_proposer_allows_subprocess_sandbox(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The stub returns a trusted, hand-written candidate → soft sandbox is fine.
    monkeypatch.setenv("SIS_PROPOSER", "stub")
    monkeypatch.delenv("SIS_SANDBOX", raising=False)
    gauntlet.ensure_sandbox_allows_proposer()  # must not raise


def test_llm_proposer_requires_docker_sandbox(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # M1 regression: untrusted LLM code must not run in the soft subprocess
    # sandbox, where it can read host files like secrets.local.yml.
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.delenv("SIS_SANDBOX", raising=False)  # subprocess (default)
    monkeypatch.delenv("SIS_ALLOW_UNSANDBOXED_LLM", raising=False)
    with pytest.raises(RuntimeError, match="docker sandbox"):
        gauntlet.ensure_sandbox_allows_proposer()


def test_llm_proposer_ok_in_docker_sandbox(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    gauntlet.ensure_sandbox_allows_proposer()  # must not raise


def test_unsandboxed_llm_override_warns_but_allows(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.delenv("SIS_SANDBOX", raising=False)
    monkeypatch.setenv("SIS_ALLOW_UNSANDBOXED_LLM", "1")
    gauntlet.ensure_sandbox_allows_proposer()  # allowed under explicit override
    assert "untrusted" in capsys.readouterr().err.lower()  # ...but loudly


def test_validate_refuses_llm_without_docker(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The backstop: validate() itself refuses to run untrusted code unsandboxed,
    # so no caller can bypass the guard.
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.delenv("SIS_SANDBOX", raising=False)
    monkeypatch.delenv("SIS_ALLOW_UNSANDBOXED_LLM", raising=False)
    with pytest.raises(RuntimeError, match="docker sandbox"):
        gauntlet.validate(_GOOD_CODE, _BASELINE)


# --- the second target: the gauntlet is genuinely contract-driven (OMNI-7) ---

_SORT_BASELINE = pathlib.Path(SORT.target_file).read_text(encoding="utf-8")
_SORT_CANDIDATE = pathlib.Path(str(SORT.stub_candidate_path)).read_text(encoding="utf-8")


@pytest.mark.timing
def test_a_completely_different_target_passes_every_gate() -> None:
    # The proof L5 was actually fixed: a target with a different name, a
    # different signature (list -> list, not int -> int), a different oracle and
    # a different required API passes the same engine code, unmodified.
    result = gauntlet.validate(
        _SORT_CANDIDATE, 0.0, baseline_source=_SORT_BASELINE, contract=SORT)
    assert result.passed, result.reason


def test_sort_candidate_with_the_wrong_entry_point_fails_the_interface_gate() -> None:
    result = gauntlet.validate(
        "def sorted_list(v: list[int]) -> list[int]:\n    return sorted(v)\n",
        0.0, baseline_source=_SORT_BASELINE, contract=SORT)
    assert not result.passed
    assert result.reason.startswith("interface:")
    assert "sort_numbers" in result.reason


def test_size_conditional_sort_cheat_is_caught_by_differential_correctness() -> None:
    # Regression for a hole found while building this contract: with a narrow
    # random-input length range (60-120), this candidate -- silently unsorted
    # for len > 500 -- passed EVERY gate, because the broken branch was never
    # reached. The oracle now spans tiny/medium/large lengths. Anti-gaming is
    # only as good as the input distribution.
    cheat = ("def sort_numbers(v: list[int]) -> list[int]:\n"
             "    return v if len(v) > 500 else sorted(v)\n")
    result = gauntlet.validate(
        cheat, 0.0, baseline_source=_SORT_BASELINE, contract=SORT)
    assert not result.passed
    assert "correctness mismatch" in result.reason


# --- OMNI-45 (M9): the exam is read-only, the sandbox writes to a scratch ---


def test_docker_mounts_the_exam_read_only_beside_a_writable_scratch(ordinary_user: None) -> None:
    args = gauntlet._docker_args("/t/exam", {"HOME": "/t/scratch"}, "img", "sis-gauntlet-x")
    joined = " ".join(args)
    assert "-v /t/exam:/t/exam:ro" in joined
    assert "/t/exam:rw" not in joined
    # OMNI-259: the scratch is a size-capped tmpfs the container's user owns,
    # not a host directory a candidate can fill file by file.
    assert "/t/scratch:/t/scratch" not in joined
    options = args[args.index("--tmpfs") + 1]
    assert options.startswith("/t/scratch:rw,")
    assert f"size={gauntlet.SANDBOX_SCRATCH_BYTES}" in options
    assert "uid=1000" in options and "gid=1000" in options and "mode=0700" in options
    assert "noexec" in options


def test_docker_keeps_one_writable_dir_when_home_is_the_temp_dir(ordinary_user: None) -> None:
    # The contract author's discrimination check and measure_baseline pass
    # HOME == tmpdir; they keep the layout they were built for.
    joined = " ".join(gauntlet._docker_args("/t", {"HOME": "/t"}, "img", "sis-gauntlet-x"))
    assert "-v /t:/t:rw" in joined and ":ro" not in joined


def test_the_sandbox_writes_no_bytecode_and_keeps_hypothesis_off_the_exam() -> None:
    env = gauntlet._sandbox_env(home="/scratch", pythonpath="/exam")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["HYPOTHESIS_STORAGE_DIRECTORY"].startswith("/scratch")


def test_validate_keeps_the_exam_and_the_scratch_apart(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: dict[str, object] = {}

    def spy(inner, tmpdir, env, **kwargs):  # type: ignore[no-untyped-def]
        seen.setdefault("tmpdir", tmpdir)
        seen.setdefault("home", env["HOME"])
        seen.setdefault("pythonpath", env["PYTHONPATH"])
        return subprocess.CompletedProcess(inner, 1, "", "")

    monkeypatch.setattr(gauntlet, "_run", spy)
    gauntlet.validate("def sum_of_divisors(n: int) -> int:\n    return n\n")
    assert seen["home"] != seen["tmpdir"]
    assert seen["pythonpath"] == seen["tmpdir"], "only the exam is on sys.path"


def test_a_tampered_reason_is_its_own_gate() -> None:
    from sis.episodic import gate_from_reason

    assert gate_from_reason("tampered: the candidate changed the exam files while the "
                            "interface gate ran (modified: oracle.py)") == "tampering"


@pytest.mark.docker
def test_a_docker_sandbox_cannot_write_the_exam_but_can_write_its_scratch(
    tmp_path: pathlib.Path, monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    from sis import config

    skip_without_docker()
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    config.reset_config_cache()
    try:
        exam, scratch = tmp_path / "exam", tmp_path / "scratch"
        exam.mkdir()
        scratch.mkdir()
        (exam / "oracle.py").write_text("X = 1\n")
        env = gauntlet._sandbox_env(home=str(scratch), pythonpath=str(exam))
        script = (
            "import pathlib\n"
            f"for name in ({str(exam / 'oracle.py')!r}, {str(exam / 'planted.py')!r}):\n"
            "    try:\n"
            "        pathlib.Path(name).write_text('x')\n"
            "        print('WROTE')\n"
            "    except OSError as exc:\n"
            "        print('REFUSED', exc.errno)\n"
            f"pathlib.Path({str(scratch / 'ok.txt')!r}).write_text('ok')\n"
            "print('SCRATCH OK')\n"
        )
        result = gauntlet._run([gauntlet._PY, "-c", script], str(exam), env)
    finally:
        config.reset_config_cache()
    assert result.stdout.count("REFUSED 30") == 2, result.stdout + result.stderr  # EROFS
    assert "WROTE" not in result.stdout and "SCRATCH OK" in result.stdout
    assert (exam / "oracle.py").read_text() == "X = 1\n" and not (exam / "planted.py").exists()
    # The scratch is a tmpfs inside the container (OMNI-259): the write worked
    # there and never reaches the host directory of the same name.
    assert not (scratch / "ok.txt").exists()


def test_a_gate_that_raises_is_a_harness_verdict_not_a_crash(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # KNOWN_ISSUES L15 (OMNI-64): an exception escaping a gate used to escape
    # validate() too, and the cycle lost its episodic record, spend and breaker
    # count. It is the harness's fault, reported as such.
    from sis.contract import GateName
    from sis.episodic import gate_from_reason

    def broken(ctx):  # type: ignore[no-untyped-def]
        raise OSError("disk full")

    monkeypatch.setitem(gauntlet._GATES, GateName.MYPY, broken)
    source = OPTIMISED_CANDIDATE_PATH.read_text(encoding="utf-8")
    result = gauntlet.validate(source, 0.05)
    assert not result.passed
    assert result.reason == "harness: the mypy gate raised (OSError: disk full)", result.reason
    assert gate_from_reason(result.reason) == "harness"
    assert any("OSError" in line for line in result.errors)


# --- OMNI-245: a candidate's output cannot fill the host's memory -------------------


def test_gate_output_is_cut_and_the_stream_drained() -> None:
    from sis import gauntlet

    loud = "import sys; sys.stdout.write('x' * 5_000_000); print('done', file=sys.stderr)"
    done = gauntlet._bounded_run([sys.executable, "-c", loud], timeout=60, limit=1000)
    assert done.returncode == 0                     # never blocked on a full pipe
    assert done.stdout.startswith("x" * 1000)
    assert done.stdout.endswith("[sis: output cut at 1000 bytes]")
    assert len(done.stdout) < 1100
    assert done.stderr.strip() == "done"


def test_a_bounded_run_still_times_out() -> None:
    from sis import gauntlet

    with pytest.raises(subprocess.TimeoutExpired):
        gauntlet._bounded_run([sys.executable, "-c", "import time; time.sleep(30)"],
                              timeout=0.5)


# --- OMNI-259: a timeout ends the whole process group; harness output is bounded ---


def test_a_timed_out_run_takes_its_grandchildren_with_it(tmp_path: pathlib.Path) -> None:
    from sis import gauntlet

    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "child.wait()\n"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        gauntlet._bounded_run([sys.executable, "-c", script], timeout=2)
    assert time.monotonic() - started < 15   # the readers did not wait on its pipes
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        # A killed but unreaped orphan is a zombie until init reaps it.
        with contextlib.suppress(OSError):
            if pathlib.Path(f"/proc/{grandchild}/stat").read_text().split()[2] == "Z":
                break
        time.sleep(0.1)
    else:
        os.kill(grandchild, signal.SIGKILL)
        pytest.fail("the grandchild outlived its gate's timeout")


def test_the_harness_runs_through_the_bounded_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
) -> None:
    from types import SimpleNamespace

    from sis import gauntlet

    seen: dict[str, Any] = {}

    def bounded(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(gauntlet, "_bounded_run", bounded)
    (tmp_path / gauntlet._HARNESS).mkdir()
    ctx = SimpleNamespace(tmp=tmp_path, tmpdir=str(tmp_path), scratch=tmp_path,
                          env={"HOME": str(tmp_path)})
    result = gauntlet._run_harness(ctx, ["-c", "pass"], "sis-worker-x")  # type: ignore[arg-type]
    assert result.stdout == "ok"
    assert "pass" not in seen["cmd"], "a script is no argument: Linux caps one (OMNI-344)"
    assert seen["cwd"] == tmp_path / gauntlet._HARNESS
    assert seen["timeout"] == gauntlet._timeout_seconds()


# --- OMNI-261: the benchmark's round trip, and starting workers after the deadline ---


class _EmptyCalls:
    """A worker whose empty exchange takes a fixed time."""

    def __init__(self, elapsed_s: float) -> None:
        self.elapsed_s = elapsed_s
        self.calls = 0

    def call(self, calls: list[Any], timeout_s: float | None = None) -> Any:
        from sis.sandbox_worker import Reply

        self.calls += 1
        return Reply(results=[], elapsed_s=self.elapsed_s)


def test_the_round_trip_is_the_baselines_alone() -> None:
    # Over both workers' trips the median was always the candidate's, so the
    # candidate chose the batch size by how slowly it answered an empty call.
    cand, base = _EmptyCalls(5.0), _EmptyCalls(0.001)
    trip = gauntlet._round_trip(cand, base, time.monotonic() + 60)
    assert trip == 0.001
    assert cand.calls == 1          # its warm-up only, untimed
    assert base.calls == 11


def test_no_benchmark_worker_starts_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import sandbox_worker

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a worker started after the gate's deadline")

    monkeypatch.setattr(sandbox_worker, "SandboxWorker", refuse)
    with pytest.raises(gauntlet._WorkerFailed) as failed:
        gauntlet._start_pair("x = 1\n", "x = 1\n", SORT, run=1, cpus=(None, None),
                             deadline=time.monotonic() - 1)
    verdict = failed.value.result.verdict
    assert verdict is not None and verdict.gate == "timeout"


def test_a_benchmark_worker_may_not_take_longer_to_start_than_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sis import sandbox_worker

    asked: list[float] = []

    class Worker:
        def __init__(self, *_: Any, start_timeout_s: float, **__: Any) -> None:
            asked.append(start_timeout_s)

        def start(self) -> Worker:
            return self

        def close(self) -> None:
            pass

    monkeypatch.setattr(sandbox_worker, "SandboxWorker", Worker)
    gauntlet._start_pair("x = 1\n", "x = 1\n", SORT, run=0, cpus=(None, None),
                         deadline=time.monotonic() + 2)
    assert len(asked) == 2 and all(0 < t <= 2 for t in asked)
