"""OMNI-83 (L38): the docker sandbox runs the gate tools poetry.lock pins.

``Dockerfile.gauntlet`` used to install ``mypy>=1.8``, ``pytest>=8.0`` and
``hypothesis>=6.0``: whatever was newest when the image was built, which need
not be what CI and the subprocess sandbox run. It now installs a hash-locked
file generated from ``poetry.lock``, carries that file's sha256 as a label,
and ``gauntlet.ensure_sandbox_ready`` refuses an image built from other pins.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
import sys
import tomllib

import pytest

from sis import gauntlet
from sis.paths import PROJECT_ROOT

_SPEC = importlib.util.spec_from_file_location(
    "gauntlet_requirements", PROJECT_ROOT / "scripts" / "gauntlet_requirements.py")
assert _SPEC is not None and _SPEC.loader is not None
gr = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = gr
_SPEC.loader.exec_module(gr)


def _lock() -> dict[str, object]:
    with (PROJECT_ROOT / "poetry.lock").open("rb") as fh:
        return tomllib.load(fh)


def test_the_requirements_file_is_what_poetry_lock_gives() -> None:
    assert gr.main(["--check"]) == 0, "run scripts/gauntlet_requirements.py and rebuild the image"


def test_each_gate_tool_is_pinned_at_the_locked_version_with_its_hashes() -> None:
    text = (PROJECT_ROOT / "gauntlet-requirements.txt").read_text(encoding="utf-8")
    locked = {p["name"]: p for p in _lock()["package"]}  # type: ignore[union-attr, index]
    for tool in gr.TOOLS:
        version = locked[tool]["version"]
        assert re.search(rf"^{tool}=={re.escape(version)} \\$", text, re.M), tool
    requirements = [line for line in text.splitlines() if "==" in line]
    hashed = text.count("--hash=sha256:")
    assert requirements and hashed >= len(requirements)


def test_the_closure_follows_only_dependencies_that_apply_on_the_image() -> None:
    packages = {
        "a": {"dependencies": {
            "b": ">=1",
            "c": {"version": "*", "markers": 'sys_platform == "win32"'},
            "d": {"version": "*", "optional": True}}},
        "b": {"dependencies": {"e": {"version": "*", "markers": 'python_version < "3.15"'}}},
        "c": {}, "d": {}, "e": {},
    }
    assert gr.closure(packages, ("a",)) == ["a", "b", "e"]


def test_the_dockerfile_installs_only_the_hash_locked_file() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile.gauntlet").read_text(encoding="utf-8")
    installs = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert len(installs) == 1
    assert "--require-hashes" in installs[0] and "--no-deps" in installs[0]
    steps = [line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")]
    assert not any(">=" in line or "~=" in line for line in steps)  # nothing floats


def test_the_image_label_names_the_requirements_file() -> None:
    text = (PROJECT_ROOT / "gauntlet-requirements.txt").read_bytes()
    dockerfile = (PROJECT_ROOT / "Dockerfile.gauntlet").read_text(encoding="utf-8")
    expected = hashlib.sha256(text).hexdigest()
    assert f"LABEL {gauntlet.IMAGE_PIN_LABEL}={expected}" in dockerfile
    assert gauntlet._pinned_requirements() == expected


@pytest.mark.parametrize(("label", "refused"), [
    (None, False),          # not inspectable: probe_sandbox reports that
    ("abc", False),         # the pinned file's sha256
    ("", True),             # an image built before the pins
    ("def", True),          # built from other pins
])
def test_an_image_from_other_pins_is_refused(label: str | None, refused: bool) -> None:
    fault = gauntlet.image_pin_fault(label, "abc", "sis-gauntlet:latest")
    assert (fault is not None) == refused
    if refused:
        assert fault is not None and "rebuild it" in fault


def test_ensure_sandbox_ready_refuses_a_stale_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gauntlet.os, "getuid", lambda: 1000)   # not root
    monkeypatch.setattr(gauntlet.os, "getgid", lambda: 1000)
    monkeypatch.setenv("SIS_SANDBOX", "docker")
    monkeypatch.setattr(gauntlet.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(gauntlet, "_image_label", lambda _image: "")
    with pytest.raises(RuntimeError, match="rebuild it"):
        gauntlet.ensure_sandbox_ready()
    monkeypatch.setattr(gauntlet, "_image_label", lambda _image: gauntlet._pinned_requirements())
    gauntlet.ensure_sandbox_ready()


def test_the_rebuild_hint_names_the_configured_image() -> None:
    fault = gauntlet.image_pin_fault("", "abc", "registry.example/sandbox:7")
    assert fault is not None
    assert "docker build -t registry.example/sandbox:7 -f Dockerfile.gauntlet ." in fault


def test_no_gate_tool_in_the_container_is_hypothesis() -> None:
    # The invariant harness generates inputs on the host (OMNI-146); the image
    # carries only what a gate runs inside it.
    assert "hypothesis" not in gr.TOOLS
    text = (PROJECT_ROOT / "gauntlet-requirements.txt").read_text(encoding="utf-8")
    assert not re.search(r"^hypothesis==", text, re.M)


def _docker_answers(monkeypatch: pytest.MonkeyPatch,
                    answers: list[subprocess.CompletedProcess[str] | Exception]) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gauntlet.subprocess, "run", run)
    return calls


def _done(returncode: int, stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], returncode, stdout, "")


@pytest.mark.parametrize(("answer", "label"), [
    (_done(0, "abc123\n"), "abc123"),                         # the pin label
    (_done(0, "<no value>\n"), ""),                           # built before the pins
    (_done(1, ""), None),                                     # no such image
    (FileNotFoundError("docker"), None),                      # no docker CLI
    (subprocess.TimeoutExpired(["docker"], 30), None),        # docker not answering
])
def test_image_label_reads_docker_inspect(monkeypatch: pytest.MonkeyPatch,
                                          answer: subprocess.CompletedProcess[str] | Exception,
                                          label: str | None) -> None:
    calls = _docker_answers(monkeypatch, [answer])
    assert gauntlet._image_label("sis-gauntlet:latest") == label
    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert calls[0][-1] == "sis-gauntlet:latest"
    assert gauntlet.IMAGE_PIN_LABEL in calls[0][4]


def test_image_label_is_asked_afresh_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # Docker down at the first check, then an old image, then a rebuild: each
    # check sees the image as it is now, never an answer kept from before.
    _docker_answers(monkeypatch, [_done(1, ""), _done(0, "old\n"), _done(0, "new\n")])
    assert gauntlet._image_label("sis-gauntlet:latest") is None
    assert gauntlet._image_label("sis-gauntlet:latest") == "old"
    assert gauntlet._image_label("sis-gauntlet:latest") == "new"
