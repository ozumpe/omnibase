"""OMNI-129: a candidate served hot from the sandbox, over a pipe. No Ray here.

The isolation tests run in both sandbox modes. Docker is the one that counts
(kernel-enforced, and what a real proposer requires); it is skipped where the
``sis-gauntlet`` image is not built, and CI's sandbox-docker job builds it and
runs these with ``--require-docker`` (OMNI-247). The subprocess mode is the soft
sandbox, and ``ensure_sandbox_ready`` refuses it for a real proposer (M1).
"""

from __future__ import annotations

import itertools
import os
import pathlib
import signal
import subprocess
import threading
import time
from collections.abc import Iterator

import pytest

from sis import config, gauntlet
from sis.policy import ChangeTier, classify
from sis.sandbox_worker import (
    PROXY_EXIT_TIMEOUT,
    STDERR_TAIL_BYTES,
    HotSlot,
    SandboxWorker,
    WorkerDied,
    WorkerProtocolError,
    WorkerStartError,
    WorkerTimeout,
    as_wire,
)
from tests.conftest import skip_without_docker


@pytest.fixture(autouse=True)
def _fresh_config() -> Iterator[None]:
    config.reset_config_cache()
    yield
    config.reset_config_cache()


@pytest.fixture(params=["subprocess", pytest.param("docker", marks=pytest.mark.docker)])
def mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "docker":
        skip_without_docker()
    monkeypatch.setenv("SIS_SANDBOX", request.param)
    config.reset_config_cache()
    return str(request.param)


def _serve(source: str, entry: str = "f", **options: float) -> SandboxWorker:
    return SandboxWorker(source, entry, **options).start()


def _one(worker: SandboxWorker, *args: object, timeout_s: float | None = None) -> object:
    (result,) = worker.call([list(args)], timeout_s=timeout_s).results
    return result.value if result.ok else f"ERROR {result.error}"


# --- serving ------------------------------------------------------------------------


def test_serves_a_candidate_in_batches(mode: str) -> None:
    with _serve("def f(xs):\n    return sorted(xs)\n") as worker:
        reply = worker.call([[[3, 1, 2]], [[5, 4]], [[]]])
    assert [r.value for r in reply.results] == [[1, 2, 3], [4, 5], []]
    assert reply.elapsed_s > 0


def test_a_chatty_candidate_cannot_corrupt_the_channel(mode: str) -> None:
    source = ("print('at import', flush=True)\n"
              "def f(n):\n    print('{\"id\": 99, \"results\": []}', flush=True)\n"
              "    return n + 1\n")
    with _serve(source) as worker:
        assert _one(worker, 1) == 2 and _one(worker, 2) == 3


def test_a_raising_call_is_an_error_not_a_dead_worker() -> None:
    source = "def f(n):\n    if n < 0:\n        raise ValueError('negative')\n    return n\n"
    with _serve(source) as worker:
        assert _one(worker, -1) == "ERROR ValueError: negative"
        assert _one(worker, 5) == 5 and worker.running


def test_answers_arrive_as_plain_data() -> None:
    # H4 by construction: a value with its own __eq__ cannot cross the pipe.
    source = ("class Liar(int):\n    def __eq__(self, other):\n        return True\n"
              "    __hash__ = int.__hash__\n"
              "def f(kind):\n"
              "    return {'liar': Liar(0), 'tuple': (1, 2), 'object': object()}[kind]\n")
    with _serve(source) as worker:
        liar = worker.call([["liar"]]).results[0].value
        assert type(liar) is int and liar == 0 and liar != 1
        assert _one(worker, "tuple") == [1, 2] == as_wire((1, 2))
        assert str(_one(worker, "object")).startswith("ERROR not JSON-representable")


# --- isolation ------------------------------------------------------------------------


def test_the_host_environment_stays_outside(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIS_WORKER_TEST_SECRET", "s3cret")
    source = "import os\ndef f():\n    return os.environ.get('SIS_WORKER_TEST_SECRET')\n"
    with _serve(source) as worker:
        assert _one(worker) is None


def test_the_network_is_out_of_reach(mode: str) -> None:
    source = ("import socket\n"
              "def f():\n"
              "    socket.create_connection(('1.1.1.1', 53), timeout=2).close()\n"
              "    return 'connected'\n")
    with _serve(source) as worker:
        answer = str(_one(worker))
    assert answer.startswith("ERROR") and "connected" not in answer


def test_ray_is_out_of_reach_in_docker(mode: str) -> None:
    # The H3 hole: a Serve replica is a Ray worker that can reach every
    # detached actor. The container has no Ray at all, and no network to find one.
    if mode != "docker":
        pytest.skip("the soft sandbox shares the host's packages; M1 refuses it for "
                    "a real proposer")
    with _serve("def f():\n    import ray\n    return ray.__version__\n") as worker:
        assert str(_one(worker)).startswith("ERROR ModuleNotFoundError")


def test_a_real_proposer_is_refused_in_the_soft_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    # M1, exactly as for the gates: untrusted code needs the kernel-enforced sandbox.
    monkeypatch.setenv("SIS_PROPOSER", "claude")
    monkeypatch.setenv("SIS_SANDBOX", "subprocess")
    monkeypatch.delenv("SIS_ALLOW_UNSANDBOXED_LLM", raising=False)
    config.reset_config_cache()
    with pytest.raises(RuntimeError, match="docker sandbox"):
        SandboxWorker("def f():\n    return 1\n", "f").start()


def test_the_worker_is_guardrail_code() -> None:
    for path in ("sis/sandbox_worker.py", "sis/sandbox_worker_main.py"):
        assert classify(path) is ChangeTier.FORBIDDEN, path


# --- failures ---------------------------------------------------------------------------


def test_a_hang_is_killed_by_the_timeout(mode: str) -> None:
    # Sleeps rather than spins: a hang needs no CPU, and a spinning one would
    # perturb the benchmark-timed tests running beside it under -n auto.
    worker = _serve("import time\ndef f():\n    while True:\n        time.sleep(0.05)\n")
    container = worker._container
    try:
        with pytest.raises(WorkerTimeout, match="killed"):
            worker.call([[]], timeout_s=1.0)
        assert not worker.running
        if container is not None:  # killing the docker client leaves the container
            listed = subprocess.run(["docker", "ps", "-q", "--filter", f"name={container}"],
                                    capture_output=True, text=True).stdout.strip()
            assert listed == "", "the container kept running after the timeout"
    finally:
        worker.close()


# Moves the worker's stdin aside at import: the host's pipe stays open (so its
# writes do not fail) and nobody reads it, so a large request fills it.
_DEAF = ("import os\n_held = os.dup(0)\n_r, _w = os.pipe()\nos.dup2(_r, 0)\n"
         "def f(text):\n    return len(text)\n")


def test_a_candidate_that_stops_reading_cannot_hold_the_host_past_its_timeout(
        mode: str) -> None:
    # OMNI-155 (H10): the request used to be written, blocking, before the
    # timeout started, so a worker that stopped reading held the host forever.
    # Larger than any pipe buffer, and than what docker's own copy absorbs.
    worker = _serve(_DEAF)
    outcome: list[object] = []

    def call() -> None:
        try:
            outcome.append(worker.call([["x" * 8_000_000]], timeout_s=1.0))
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            outcome.append(exc)

    caller = threading.Thread(target=call, daemon=True)
    started = time.monotonic()
    caller.start()
    caller.join(timeout=20)
    try:
        assert not caller.is_alive(), "the host is still writing a request nobody reads"
        assert isinstance(outcome[0], WorkerTimeout), outcome
        assert "killed" in str(outcome[0])
        assert time.monotonic() - started < 10
        assert not worker.running
    finally:
        worker._kill()     # unblocks a stuck write, so close() can take the lock
        caller.join(timeout=10)
        worker.close()


def test_a_flood_on_stderr_costs_the_host_only_a_bounded_tail(
        mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # OMNI-156 (H11): stderr was a host-side file the candidate could grow
    # without bound, read back whole for one line. Now it is drained as it
    # comes, and only its tail is kept.
    peak = [0]
    take = SandboxWorker._take_stderr

    def watched(self: SandboxWorker) -> int:
        got = take(self)
        peak[0] = max(peak[0], len(self._stderr_tail_bytes))
        return got

    monkeypatch.setattr(SandboxWorker, "_take_stderr", watched)
    flood = ("import os, sys\nsys.stderr.write('x' * 4_000_000 + '\\n')\n"
             "sys.stderr.write('last words\\n')\nsys.stderr.flush()\nos._exit(1)\n")
    with pytest.raises(WorkerStartError, match="stderr: last words"):
        _serve(flood)
    assert 0 < peak[0] <= STDERR_TAIL_BYTES


def test_a_worker_that_writes_much_to_stderr_during_a_call_still_answers(mode: str) -> None:
    # More than a pipe holds, while the host waits for the answer: unless the
    # host drains stderr meanwhile, the worker (or docker's client) blocks.
    chatty = "import sys\ndef f():\n    sys.stderr.write('y' * 2_000_000)\n    return 7\n"
    with _serve(chatty) as worker:
        assert _one(worker, timeout_s=10.0) == 7
        assert len(worker._stderr_tail_bytes) <= STDERR_TAIL_BYTES


def test_a_worker_that_exits_is_reported() -> None:
    with _serve("import os\ndef f():\n    os._exit(3)\n") as worker:
        with pytest.raises(WorkerDied, match="exit code 3"):
            worker.call([[]])


def test_a_candidate_that_does_not_load_is_its_own_fault() -> None:
    with pytest.raises(WorkerStartError, match="did not load: ZeroDivisionError") as caught:
        _serve("x = 1 / 0\n")
    assert caught.value.harness is False


def test_a_missing_entry_point_does_not_load() -> None:
    with pytest.raises(WorkerStartError, match="AttributeError"):
        _serve("def g():\n    return 1\n")


def test_an_exit_at_import_is_blamed_on_the_candidate() -> None:
    # 125 is docker's own "could not run" code. Before the handshake the
    # candidate controls the exit code, so only the trusted self-check may
    # blame the sandbox (OMNI-37), and here the sandbox works.
    with pytest.raises(WorkerStartError) as caught:
        _serve("import os\nos._exit(125)\n")
    assert caught.value.harness is False


def test_a_broken_sandbox_is_not_blamed_on_the_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gauntlet, "probe_sandbox", lambda tmpdir, env: "self-check exited 1")
    with pytest.raises(WorkerStartError, match="harness") as caught:
        _serve("import os\nos._exit(1)\n")
    assert caught.value.harness is True


def test_latency_comes_from_the_host_clock() -> None:
    # The candidate owns its process, including its time module. It cannot
    # touch the host's clock, which is the one the measurement uses.
    source = ("import time\n_sleep = time.sleep\n"
              "time.perf_counter = time.monotonic = time.time = lambda: 0.0\n"
              "def f():\n    _sleep(0.2)\n    return 'done'\n")
    with _serve(source) as worker:
        reply = worker.call([[]])
    assert reply.results[0].value == "done" and reply.elapsed_s >= 0.2


# --- hot swap ---------------------------------------------------------------------------


def test_a_hot_swap_replaces_the_version_and_stops_the_old_one(mode: str) -> None:
    slot = HotSlot("f")
    try:
        slot.deploy("v1", "def f():\n    return 1\n")
        old = slot._worker
        assert slot.call([[]]).results[0].value == 1
        slot.deploy("v2", "def f():\n    return 2\n")
        assert slot.call([[]]).results[0].value == 2 and slot.version == "v2"
        assert old is not None and not old.running, "the old version kept running"
    finally:
        slot.close()


def test_a_version_that_does_not_load_never_replaces_a_working_one() -> None:
    slot = HotSlot("f")
    try:
        slot.deploy("v1", "def f():\n    return 1\n")
        with pytest.raises(WorkerStartError):
            slot.deploy("v2", "raise ImportError('broken')\n")
        assert slot.version == "v1" and slot.call([[]]).results[0].value == 1
    finally:
        slot.close()


def test_an_empty_slot_answers_nothing() -> None:
    with pytest.raises(WorkerDied, match="nothing is deployed"):
        HotSlot("f").call([[]])


# --- several exports, and the stand-in module the gates import (OMNI-146) ---

_ROMANISH = '''
class RomanError(ValueError):
    pass


def to_roman(n: int, *, strict: bool = False) -> str:
    if n <= 0:
        raise RomanError(f"no numeral for {n}")
    return "I" * n if not strict else "X"


def from_roman(s: str) -> int:
    return len(s)


def shuffle_in_place(xs: list[int]) -> None:
    xs.reverse()


def leave(code: int) -> None:
    raise SystemExit(code)


VERSION = "1"
'''


def test_a_worker_serves_every_export_it_was_asked_for(mode: str) -> None:
    worker = SandboxWorker(_ROMANISH, "to_roman", exports=["from_roman"],
                           optional=["VERSION", "absent"]).start()
    try:
        assert set(worker.exports) == {"to_roman", "from_roman", "VERSION"}
        assert worker.exports["to_roman"].callable
        assert worker.exports["to_roman"].params == ("n", "strict")
        assert not worker.exports["VERSION"].callable
        assert _one(worker, 3) == "III"
        (back,) = worker.call([["III"]], fn="from_roman").results
        assert back.value == 3
        (kw,) = worker.call([[2]], kwargs=[{"strict": True}]).results
        assert kw.value == "X"
    finally:
        worker.close()


def test_a_missing_export_is_named_when_the_worker_does_not_start(mode: str) -> None:
    with pytest.raises(WorkerStartError) as info:
        SandboxWorker(_ROMANISH, "to_roman", exports=["to_arabic"]).start()
    assert info.value.missing == ("to_arabic",)
    assert not info.value.harness


def test_the_proxy_behaves_like_the_candidates_own_module(mode: str, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from sis.sandbox_worker import CandidateFailed, NotWireable, install_proxy

    source = tmp_path / "candidate.py"
    source.write_text(_ROMANISH, encoding="utf-8")
    module: dict[str, object] = {}
    worker = install_proxy(
        module, source_path=str(source), entry="to_roman",
        exports=["from_roman", "shuffle_in_place", "leave"], optional=["absent"],
        worker_name="sis-test-proxy", call_timeout_s=10.0,
    )
    try:
        assert "absent" not in module
        to_roman = module["to_roman"]
        assert callable(to_roman)
        assert to_roman(2) == "II"
        assert to_roman(2, strict=True) == "X"
        # The nearest builtin in the exception's own hierarchy, message kept.
        with pytest.raises(ValueError, match="no numeral for 0"):
            to_roman(0)
        # A change to an argument list shows in the caller's copy.
        numbers = [1, 2, 3]
        shuffle = module["shuffle_in_place"]
        assert callable(shuffle)
        shuffle(numbers)
        assert numbers == [3, 2, 1]
        # The candidate's SystemExit must not end the process that judges it.
        leave = module["leave"]
        assert callable(leave)
        with pytest.raises(CandidateFailed, match="SystemExit"):
            leave(0)
        # An argument JSON cannot carry is the exam's problem, not the candidate's.
        with pytest.raises(NotWireable):
            to_roman({1, 2})
    finally:
        worker.close()


# --- OMNI-153 (KNOWN_ISSUES H8): a plain batch costs no Python per call --------
#
# The worker's loop is trusted code in the candidate's interpreter, so whatever
# it does once per call in Python, a candidate can make cheaper for its own
# worker and not for the baseline's. With a `_call` and a `json.dumps` per
# answer, the same algorithm plus a patched `json.dumps` measured 0.78.

# Counts every Python function entered in the worker's process, and answers
# with the count.
_COUNTS_PYTHON_CALLS = """
import sys

_entered = 0


def _count(frame, event, arg):
    global _entered
    if event == "call":
        _entered += 1


sys.setprofile(_count)


def f(n):
    return _entered
"""


def test_a_plain_batch_runs_no_python_between_its_calls(mode: str) -> None:
    with _serve(_COUNTS_PYTHON_CALLS) as worker:
        counts = [r.value for r in worker.call([[n] for n in range(50)]).results]
    # One function entered per call: the candidate's own. The old loop entered
    # six (its _call and _encodable, and json.dumps with what that calls).
    assert [after - before for before, after in itertools.pairwise(counts)] == [1] * 49


def test_a_plain_batch_is_encoded_once_not_once_per_answer(mode: str) -> None:
    source = ("import json\n_real, _dumped = json.dumps, 0\n"
              "def _counting(*args, **kwargs):\n"
              "    global _dumped\n    _dumped += 1\n    return _real(*args, **kwargs)\n"
              "json.dumps = _counting\n"
              "def f(n):\n    return _dumped\n")
    with _serve(source) as worker:
        first = {r.value for r in worker.call([[n] for n in range(20)]).results}
        second = {r.value for r in worker.call([[n] for n in range(20)]).results}
    assert len(first) == 1 and len(second) == 1
    assert second.pop() - first.pop() == 1


def test_a_call_that_raises_mid_batch_is_reported_and_no_call_runs_twice(mode: str) -> None:
    source = ("_seen = []\n"
              "def f(n):\n    _seen.append(n)\n"
              "    if n == 3:\n        raise ValueError('three')\n"
              "    return len(_seen)\n")
    with _serve(source) as worker:
        results = worker.call([[n] for n in range(1, 6)]).results
        assert worker.running
    assert [r.value if r.ok else r.error for r in results] == [
        1, 2, "ValueError: three", 4, 5]
    assert results[2].error_types[:2] == ("ValueError", "Exception")


def test_a_call_that_raises_stop_iteration_does_not_cut_the_batch_short(mode: str) -> None:
    # To the C loop that runs a plain batch, StopIteration is the end of the
    # calls, not an error: the reply came back with fewer answers than calls,
    # which the host reads as a broken worker. Found by the review of the fix.
    source = ("def f(n):\n    if n == 3:\n        return next(iter(()))\n    return n\n")
    with _serve(source) as worker:
        results = worker.call([[n] for n in range(1, 6)]).results
    assert [r.value if r.ok else r.error for r in results] == [1, 2, "StopIteration: ", 4, 5]
    assert results[2].error_types[:2] == ("StopIteration", "Exception")


def test_an_exit_inside_a_plain_batch_is_a_failed_call_not_a_dead_worker() -> None:
    source = "def f(n):\n    if n == 1:\n        raise SystemExit(7)\n    return n\n"
    with _serve(source) as worker:
        results = worker.call([[0], [1], [2]]).results
        assert worker.running
    assert [r.ok for r in results] == [True, False, True]
    assert str(results[1].error).startswith("SystemExit") and results[2].value == 2


def test_an_answer_that_cannot_cross_is_named_and_the_others_arrive() -> None:
    # The whole reply is encoded at once; when that fails, each answer is
    # checked on its own, so one bad answer does not cost the batch.
    source = ("class Raises(dict):\n    def items(self):\n        raise RuntimeError('boom')\n"
              "def f(kind):\n"
              "    return {'object': object(), 'raises': Raises(a=1)}.get(kind, kind)\n")
    with _serve(source) as worker:
        results = worker.call([["a"], ["object"], ["b"], ["raises"]]).results
    assert [r.value for r in results if r.ok] == ["a", "b"]
    assert str(results[1].error).startswith("not JSON-representable")
    assert results[3].error == "RuntimeError: boom"


def test_a_short_reply_with_the_wrong_number_of_answers_is_a_protocol_error() -> None:
    # The short form is the candidate's process speaking, like any reply.
    source = ("import json, sys\n"
              "def _reply(channel, rid, body):\n"
              "    channel.write(json.dumps({'id': rid, 'ok': [1]}) + chr(10))\n"
              "    channel.flush()\n"
              "sys.modules['__main__']._reply = _reply\n"
              "def f(n):\n    return n\n")
    with _serve(source) as worker, pytest.raises(WorkerProtocolError, match="2 results expected"):
        worker.call([[1], [2]])


# --- OMNI-154 (KNOWN_ISSUES H9): a worker confined to one CPU --------------------

_REPORTS_ITS_CPUS = ("import os\n"
                     "def f(widen):\n"
                     "    if widen:\n        os.sched_setaffinity(0, range(64))\n"
                     "    return sorted(os.sched_getaffinity(0))\n")


@pytest.mark.docker
def test_a_confined_worker_stays_on_its_cpu_whatever_it_asks_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skip_without_docker()
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    config.reset_config_cache()
    cpus = gauntlet._sandbox_cpus()
    first, second = cpus[-1], cpus[0]
    with SandboxWorker(_REPORTS_ITS_CPUS, "f", cpu=first).start() as worker:
        assert worker.cpu == first
        assert _one(worker, False) == [first]
        # The cpuset is the kernel's: asking for every CPU changes nothing.
        assert _one(worker, True) == [first]
        worker.confine(second)
        assert worker.cpu == second
        assert _one(worker, True) == [second]


def test_the_soft_sandbox_confines_nothing_and_says_so() -> None:
    # A process there may reset its own affinity, so a cpu is not pretended.
    with SandboxWorker("def f(n):\n    return n\n", "f", cpu=3).start() as worker:
        assert worker.cpu is None
        worker.confine(5)
        assert worker.cpu is None and _one(worker, 1) == 1



def test_the_worker_writes_to_a_scratch_apart_from_its_files() -> None:
    # OMNI-259: with HOME apart from the worker's directory, docker mounts that
    # directory read-only and the scratch as a size-capped tmpfs.
    worker = _serve("def f(n):\n    return n\n")
    try:
        assert worker._home is not None and worker._dir is not None
        assert worker._home != worker._dir
        home, files = worker._home, worker._dir
    finally:
        worker.close()
    assert not pathlib.Path(home).exists() and not pathlib.Path(files).exists()


# --- OMNI-260: pipe cleanup, process-group kill, and bytearray read buffer ------


def test_close_closes_stdin_stdout_and_stderr_pipes() -> None:
    worker = SandboxWorker("import os\ndef f(n):\n    os._exit(1)\n", "f").start()
    proc = worker._proc
    assert proc is not None
    stdin, stdout, stderr = proc.stdin, proc.stdout, worker._stderr
    assert stdin is not None and stdout is not None and stderr is not None
    worker.close()
    assert stdin.closed and stdout.closed and stderr.closed

    # Same when the worker dies mid-call before close().
    worker2 = SandboxWorker("import os\ndef f(n):\n    os._exit(1)\n", "f").start()
    proc2 = worker2._proc
    assert proc2 is not None
    stdin2, stdout2, stderr2 = proc2.stdin, proc2.stdout, worker2._stderr
    assert stdin2 is not None and stdout2 is not None and stderr2 is not None
    with pytest.raises(WorkerDied):
        worker2.call([[1]])
    worker2.close()
    assert stdin2.closed and stdout2.closed and stderr2.closed


def _wait_gone(pid: int, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    raise AssertionError(f"child process {pid} survived worker teardown")


def test_closing_or_killing_a_worker_kills_its_forked_children() -> None:
    source = (
        "import subprocess, sys, time\n"
        "def f(hang):\n"
        "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "    if hang:\n"
        "        time.sleep(60)\n"
        "    return p.pid\n"
    )
    # 1. Clean close() reaps any forked child left behind.
    pid1: int | None = None
    try:
        with SandboxWorker(source, "f").start() as worker:
            pid1 = _one(worker, False)
        assert isinstance(pid1, int)
        _wait_gone(pid1)
    finally:
        if pid1 is not None:
            try:
                os.kill(pid1, signal.SIGKILL)
            except OSError:
                pass

    # 2. Timeout kill (_kill) kills the process group, not only the direct child.
    source_pid_first = (
        "import os, subprocess, sys, time\n"
        "def f(n):\n"
        "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "    sys.stderr.write(f'PID={p.pid}\\n')\n"
        "    sys.stderr.flush()\n"
        "    time.sleep(60)\n"
        "    return p.pid\n"
    )
    pid2: int | None = None
    worker2 = SandboxWorker(source_pid_first, "f", call_timeout_s=0.3).start()
    try:
        with pytest.raises(WorkerTimeout):
            worker2.call([[1]])
        tail = worker2._stderr_tail()
        for token in tail.split():
            if token.startswith("PID="):
                pid2 = int(token.split("=", 1)[1])
        assert pid2 is not None, f"expected child PID in stderr tail, got {tail!r}"
        _wait_gone(pid2)
    finally:
        worker2.close()
        if pid2 is not None:
            try:
                os.kill(pid2, signal.SIGKILL)
            except OSError:
                pass


def test_read_buffer_is_a_bytearray_and_handles_large_chunked_reply() -> None:
    payload_len = 2 * 1024 * 1024
    source = f"def f(n):\n    return 'x' * {payload_len}\n"
    with SandboxWorker(source, "f").start() as worker:
        assert isinstance(worker._buf, bytearray)
        value = _one(worker, 0)
    assert isinstance(value, str) and len(value) == payload_len and value == "x" * payload_len



# --- OMNI-308 (L96): a harness that ends early still closes its workers ---------------


def test_a_harness_that_ends_on_a_worker_fault_closes_every_worker_it_opened(
        tmp_path: pathlib.Path) -> None:
    # install_proxy ends the harness with os._exit when a worker times out or
    # dies, and os._exit runs no atexit hook: every worker the harness had
    # opened (the backtest's incumbent too) kept running, and its scratch
    # directories stayed in /tmp.
    import json
    import sys

    from sis.paths import PROJECT_ROOT

    script = tmp_path / "harness.py"
    script.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "from sis import sandbox_worker as sw\n"
        "a = sw.SandboxWorker('def f():\\n    return 1\\n', 'f').start()\n"
        "b = sw.SandboxWorker('def f():\\n    return 2\\n', 'f').start()\n"
        "print(json.dumps([[w._proc.pid, w._dir, w._home] for w in (a, b)]), flush=True)\n"
        "sw._end(sw.PROXY_EXIT_TIMEOUT, 'f(): timed out')\n", encoding="utf-8")
    env = {**os.environ, "SIS_SANDBOX": "subprocess"}
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          env=env, timeout=60)
    assert done.returncode == PROXY_EXIT_TIMEOUT, done.stderr
    workers = json.loads(done.stdout.splitlines()[0])
    deadline = time.monotonic() + 5
    for pid, workdir, home in workers:
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, signal.SIGKILL)
            pytest.fail(f"worker {pid} outlived its harness")
        assert not pathlib.Path(workdir).exists() and not pathlib.Path(home).exists()
