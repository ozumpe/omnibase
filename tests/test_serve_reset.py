"""Resetting the shared Ray Serve cluster between Serve test modules (OMNI-337).

``reset_serve_apps`` used to return on any status error and swallow every
delete error, so a stale application could leak into the next module and
hide the failure that left it there. These doubles stand in for Ray and
Serve; no cluster is started.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import ServeResetError, reset_serve_apps


class _Serve:
    def __init__(self, apps: list[str], *, status_error: Exception | None = None,
                 delete_error: dict[str, Exception] | None = None,
                 sticky: frozenset[str] = frozenset()) -> None:
        self.apps = list(apps)
        self.status_error = status_error
        self.delete_error = delete_error or {}
        self.sticky = sticky
        self.deleted: list[str] = []

    def status(self) -> Any:
        if self.status_error is not None:
            raise self.status_error
        return SimpleNamespace(applications={name: object() for name in self.apps})

    def delete(self, name: str, _blocking: bool = True) -> None:
        if name in self.delete_error:
            raise self.delete_error[name]
        self.deleted.append(name)
        if name not in self.sticky:
            self.apps.remove(name)


def _modules(serve: _Serve | None, *, ray_up: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"ray": SimpleNamespace(is_initialized=lambda: ray_up)}
    if serve is not None:
        out["ray.serve"] = serve
    return out


def test_every_application_is_deleted() -> None:
    serve = _Serve(["canary", "develop"])
    reset_serve_apps(modules=_modules(serve))
    assert serve.deleted == ["canary", "develop"] and serve.apps == []


@pytest.mark.parametrize("modules", [
    {},                                        # Ray never imported
    _modules(None),                            # Serve never imported
    _modules(_Serve(["stale"]), ray_up=False),  # Ray not started
    _modules(_Serve([])),                      # Serve not started: an empty status
])
def test_nothing_to_reset_is_not_an_error(modules: dict[str, Any]) -> None:
    reset_serve_apps(modules=modules)


def test_a_status_failure_fails_setup_with_its_cause() -> None:
    cause = ConnectionError("controller gone")
    with pytest.raises(ServeResetError, match="status") as caught:
        reset_serve_apps(modules=_modules(_Serve(["x"], status_error=cause)))
    assert caught.value.__cause__ is cause


def test_a_delete_failure_names_the_application_and_keeps_its_cause() -> None:
    cause = TimeoutError("replica stuck")
    serve = _Serve(["canary", "develop"], delete_error={"canary": cause})
    with pytest.raises(ServeResetError, match="'canary'") as caught:
        reset_serve_apps(modules=_modules(serve))
    assert caught.value.__cause__ is cause
    assert "develop" in serve.deleted            # the others are still cleaned up


def test_an_application_still_listed_after_its_delete_fails_setup() -> None:
    serve = _Serve(["canary"], sticky=frozenset({"canary"}))
    with pytest.raises(ServeResetError, match="'canary'"):
        reset_serve_apps(modules=_modules(serve))


def test_multiple_delete_failures_name_every_failed_application() -> None:
    first = TimeoutError("canary stuck")
    second = RuntimeError("develop stuck")
    serve = _Serve(["canary", "develop"], delete_error={"canary": first, "develop": second})
    with pytest.raises(ServeResetError) as caught:
        reset_serve_apps(modules=_modules(serve))
    assert "'canary'" in str(caught.value) and "'develop'" in str(caught.value)
    assert caught.value.__cause__ is first


def test_fresh_serve_org_still_resets_org_actors_when_serve_teardown_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tests.conftest as conftest
    from sis import org

    calls: list[str] = []
    reset_calls = 0

    def fake_reset_serve() -> None:
        nonlocal reset_calls
        reset_calls += 1
        calls.append(f"serve:{reset_calls}")
        if reset_calls == 2:
            raise ServeResetError("teardown failed")

    monkeypatch.setattr(conftest, "ensure_ray_cluster", lambda **_: calls.append("cluster"))
    monkeypatch.setattr(conftest, "reset_serve_apps", fake_reset_serve)
    monkeypatch.setattr(conftest, "reset_org_actors", lambda: calls.append("org"))
    monkeypatch.setattr(org, "bootstrap", lambda: {"ok": True})

    with pytest.raises(ServeResetError, match="teardown failed"), conftest.fresh_serve_org():
        pass
    assert calls == ["cluster", "serve:1", "org", "serve:2", "org"]


def test_ensure_ray_serve_resets_stale_apps_after_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tests.conftest as conftest

    events: list[str] = []
    fake_serve = SimpleNamespace(start=lambda **_: events.append("start"))
    monkeypatch.setattr(pytest, "importorskip", lambda name: fake_serve)
    monkeypatch.setattr(conftest, "ensure_ray_cluster", lambda **_: events.append("cluster"))
    monkeypatch.setattr(conftest, "reset_serve_apps", lambda: events.append("reset"))

    conftest.ensure_ray_serve()
    assert events == ["cluster", "start", "reset"]
