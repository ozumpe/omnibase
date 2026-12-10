"""OMNI-250: bootstrap() returns only once every role actor is ready.

Each role registers with the SelfModel in its own __init__, which runs after
its creation returns. Before the fix, a registry read straight after bootstrap
saw only the roles bootstrap had already called (the CEO, and the PM by luck):
`test_org.py`'s registry check failed whenever it ran first in its worker. Its
own module, so here it always runs first against a fresh bootstrap.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
import ray

from sis import org

ROLES = {"CEO", "PM", "CTO", "Designer", "SWE", "QA", "DevOps"}


@pytest.fixture(scope="module")
def handles() -> Iterator[dict[str, Any]]:
    if ray.is_initialized():
        ray.shutdown()   # a cluster another module left running has its roles registered
    h = org.bootstrap()
    yield h
    ray.shutdown()


def test_the_whole_org_is_registered_when_bootstrap_returns(handles: dict[str, Any]) -> None:
    registry = ray.get(handles["SelfModel"].registry.remote())
    assert ROLES <= {info["role"] for info in registry}


@ray.remote(num_cpus=0)
class _Slow:
    def __init__(self, seconds: float) -> None:
        time.sleep(seconds)


@ray.remote(num_cpus=0)
class _Broken:
    def __init__(self) -> None:
        raise ValueError("cannot start")


def test_a_role_that_never_comes_up_stops_bootstrap_by_name(handles: dict[str, Any]) -> None:
    # OMNI-268: the wait had no timeout, so a stuck __init__ hung bootstrap forever.
    slow = _Slow.remote(60)  # type: ignore[attr-defined]
    try:
        with pytest.raises(RuntimeError, match=r"bootstrap: Slow not ready after 0\.5s"):
            org.wait_ready({"CEO": handles["CEO"], "Slow": slow}, 0.5)
    finally:
        ray.kill(slow)


def test_a_role_that_fails_to_start_is_reported(handles: dict[str, Any]) -> None:
    broken = _Broken.remote()  # type: ignore[attr-defined]
    with pytest.raises(ray.exceptions.RayActorError):
        org.wait_ready({"Broken": broken}, 60)
