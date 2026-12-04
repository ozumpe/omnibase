"""OMNI-250: bootstrap() returns only once every role actor is ready.

Each role registers with the SelfModel in its own __init__, which runs after
its creation returns. Before the fix, a registry read straight after bootstrap
saw only the roles bootstrap had already called (the CEO, and the PM by luck):
`test_org.py`'s registry check failed whenever it ran first in its worker. Its
own module, so here it always runs first against a fresh bootstrap.
"""

from __future__ import annotations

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
