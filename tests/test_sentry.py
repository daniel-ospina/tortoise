"""Unit tests for the optional Sentry integration (#2444, tortoise/sentry.py).

Sentry activation is gated on SENTRY_DSN; all capture helpers no-op when
disabled. Tests inject a FAKE sentry_sdk module into sys.modules so they require
no DSN (and no live client); the real ``LoggingIntegration`` class is kept so
its 3.x constructor shape is exercised. The fake models the SDK surface the
module touches (init kwargs, new_scope context manager with scope.set_tag,
capture_exception, capture_message) and records per-call scope-tag snapshots so
the tag-propagation path is observable.
"""

from __future__ import annotations

import importlib
import logging
import sys
from types import SimpleNamespace

import pytest

import tortoise.sentry as tsentry


class _Scope:
    """Context-manager scope fake: records set_tag calls into .tags."""

    def __init__(self, active: dict) -> None:
        self.tags: dict[str, str] = {}
        self._active = active
        self.methods: list[str] = []

    def set_tag(self, k: str, v: str) -> None:
        self.methods.append("set_tag")
        self.tags[k] = v

    def __enter__(self) -> _Scope:
        self._active["scope"] = self
        return self

    def __exit__(self, *a: object) -> bool:
        return False


@pytest.fixture()
def fake_sentry(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Inject a fake sentry_sdk module and reload tortoise.sentry fresh."""
    from sentry_sdk.integrations.logging import LoggingIntegration

    calls: dict[str, list] = {"init": [], "exc": [], "msg": []}
    active: dict = {"scope": None}

    def _snapshot(scope: object) -> dict:
        if scope is None:
            return {"tags": {}, "scope_methods": []}
        return {"tags": dict(scope.tags), "scope_methods": list(scope.methods)}

    mod = SimpleNamespace(
        init=lambda **kw: calls["init"].append(kw),
        new_scope=lambda: _Scope(active),
        capture_exception=lambda e: calls["exc"].append(
            {"exception": e, **_snapshot(active["scope"])}
        ),
        capture_message=lambda m, level="info": calls["msg"].append(
            {"message": m, "level": level, **_snapshot(active["scope"])}
        ),
    )
    monkeypatch.setitem(sys.modules, "sentry_sdk", mod)
    from types import ModuleType

    integrations_mod = ModuleType("sentry_sdk.integrations")
    logging_mod = ModuleType("sentry_sdk.integrations.logging")
    logging_mod.LoggingIntegration = LoggingIntegration  # type: ignore[attr-defined]
    integrations_mod.logging = logging_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentry_sdk.integrations", integrations_mod)
    monkeypatch.setitem(sys.modules, "sentry_sdk.integrations.logging", logging_mod)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.delenv("SENTRY_ENV", raising=False)
    monkeypatch.delenv("SENTRY_TRACES_SAMPLE_RATE", raising=False)
    importlib.reload(tsentry)
    return calls


def test_disabled_without_dsn(fake_sentry: dict[str, list]) -> None:
    assert tsentry.init() is False
    assert tsentry.enabled() is False
    tsentry.capture_exception(RuntimeError("x"), tags={"a": "b"})
    tsentry.capture_message("m", level="warning")
    assert fake_sentry["exc"] == []
    assert fake_sentry["msg"] == []
    assert fake_sentry["init"] == []  # sentry_sdk.init never called


def test_enabled_with_dsn(monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    importlib.reload(tsentry)
    assert tsentry.init() is True
    assert tsentry.enabled() is True
    init_kwargs = fake_sentry["init"][0]
    assert init_kwargs["dsn"] == "https://dsn@example.invalid/1"
    assert init_kwargs["environment"] == "production"  # SENTRY_ENV unset default
    assert init_kwargs["traces_sample_rate"] == 0.0  # default: tracing off
    # #2863 security: 3.x data_collection must disable all PII categories and frame
    # LOCALS, which on the /oauth/token path hold plaintext tokens/verifiers/secrets.
    dc = init_kwargs["data_collection"]
    assert dc["user_info"] is False
    assert dc["stack_frame_variables"] is False
    assert dc["frame_context_lines"] == 0  # #11092: no source-file reads
    assert dc["http_bodies"] == []
    assert dc["cookies"] == {"mode": "off"}
    assert dc["http_headers"] == {"request": {"mode": "off"}}
    assert dc["url_query_params"] == {"mode": "off"}
    assert init_kwargs["attach_stacktrace"] is False  # #11092
    # #11092: 3.x no longer auto-enables stdlib logging; ERROR+ must still become
    # events, INFO+ breadcrumbs, and Sentry Logs stay disabled.
    logging_integration = init_kwargs["integrations"][0]
    assert logging_integration._logs_handler is None
    assert logging_integration._event_handler.level == logging.ERROR
    assert logging_integration._breadcrumb_handler.level == logging.INFO

    # exception capture forwards the exception AND tags onto the scope
    err = RuntimeError("boom")
    tsentry.capture_exception(err, tags={"org_id": "t1"})
    assert fake_sentry["exc"] == [
        {"exception": err, "tags": {"org_id": "t1"}, "scope_methods": ["set_tag"]}
    ]

    # exception capture with NO tags skips the scope.set_tag loop entirely
    tsentry.capture_exception(RuntimeError("no-tags"))
    assert fake_sentry["exc"][-1]["tags"] == {}
    assert fake_sentry["exc"][-1]["scope_methods"] == []  # `if tags:` guard skipped

    # message capture forwards message, explicit level, and tags
    tsentry.capture_message("warn", level="warning", tags={"a": "b"})
    assert fake_sentry["msg"] == [
        {"message": "warn", "level": "warning", "tags": {"a": "b"}, "scope_methods": ["set_tag"]}
    ]

    # default level is "warning" when omitted
    tsentry.capture_message("implicit-level")
    assert fake_sentry["msg"][-1]["message"] == "implicit-level"
    assert fake_sentry["msg"][-1]["level"] == "warning"
    assert fake_sentry["msg"][-1]["tags"] == {}


def test_env_override_flows_into_init(
    monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]
) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENV", "staging")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")
    importlib.reload(tsentry)
    assert tsentry.init() is True
    kw = fake_sentry["init"][0]
    assert kw["environment"] == "staging"
    assert kw["traces_sample_rate"] == 0.25


def test_init_failure_does_not_break(
    monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]
) -> None:
    """A Sentry init failure must never take the API down — init returns False and
    capture helpers stay inert (zero SDK calls), not just non-raising."""
    import sentry_sdk as _fake  # resolves to the injected fake

    def _boom(**kw: object) -> None:
        raise RuntimeError("sentry unavailable")

    monkeypatch.setattr(_fake, "init", _boom)
    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    importlib.reload(tsentry)
    assert tsentry.init() is False
    assert tsentry.enabled() is False
    # capture helpers after a failed init are no-ops: no exception AND no SDK call
    tsentry.capture_exception(RuntimeError("x"), tags={"a": "b"})
    tsentry.capture_message("m")
    assert fake_sentry["exc"] == []
    assert fake_sentry["msg"] == []


def test_capture_failures_are_swallowed(
    monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]
) -> None:
    """Sentry SDK failures inside capture helpers must never propagate to callers."""
    import sentry_sdk as _fake  # resolves to the injected fake

    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    importlib.reload(tsentry)
    assert tsentry.init() is True

    boom_hits: list[str] = []

    def _boom_capture(_e: object) -> None:
        boom_hits.append("capture_exception")
        raise RuntimeError("sentry capture failed")

    def _boom_scope() -> object:
        boom_hits.append("new_scope")
        raise RuntimeError("sentry scope failed")

    monkeypatch.setattr(_fake, "capture_exception", _boom_capture)
    tsentry.capture_exception(RuntimeError("x"), tags={"a": "b"})  # must not raise

    monkeypatch.setattr(_fake, "new_scope", _boom_scope)
    tsentry.capture_exception(RuntimeError("x"))  # new_scope failure also swallowed
    tsentry.capture_message("m")  # message path shares the same guard

    # the booms actually fired — the swallows exercised the real failure paths
    assert boom_hits == ["capture_exception", "new_scope", "new_scope"]


def test_init_is_idempotent(monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]) -> None:
    """init() twice with a DSN initializes the SDK exactly once."""
    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    importlib.reload(tsentry)
    assert tsentry.init() is True
    assert tsentry.init() is True
    assert len(fake_sentry["init"]) == 1


def test_import_failure_when_dsn_set(
    monkeypatch: pytest.MonkeyPatch, fake_sentry: dict[str, list]
) -> None:
    """A missing sentry_sdk package must degrade to disabled, not crash."""
    import builtins

    real_import = builtins.__import__

    def _no_sentry(name: str, *a: object, **kw: object) -> object:
        if name == "sentry_sdk":
            raise ModuleNotFoundError("No module named 'sentry_sdk'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _no_sentry)
    monkeypatch.setenv("SENTRY_DSN", "https://dsn@example.invalid/1")
    importlib.reload(tsentry)
    assert tsentry.init() is False
    assert tsentry.enabled() is False
    tsentry.capture_exception(RuntimeError("x"))  # no-raise with no SDK present
    tsentry.capture_message("m")
