"""#11092 — a client hang-up must not DELIVER a Sentry event.

It is still BUILT (frames are serialized for it); what makes it cheap is
``data_collection['frame_context_lines'] = 0``, and what stops delivery is
``ignore_errors``.
Read the two guards below that way — either one alone is a single point of
failure, and "not built" is the misconception this PR exists to correct.

The 2026-11-04 outage: a client hanging up mid-request (a closed tab, a dropped
fetch, a probe abandoned mid-flight) arrived at ``_unhandled_exception_handler``
as ``ClientDisconnect`` — an "unhandled" exception — was logged at ERROR and
captured to Sentry. (An aborted RESPONSE reaches no handler at all: uvicorn's
``send`` returns early once the client is gone, so it is the mid-request
hang-up that is the storm's fuel.) Building that event reads and decodes the
source file of EVERY frame (``sentry_sdk``'s ``get_source_context``) in the
logging thread — on the hosted API, the asyncio event loop, GIL held. Under a
probe storm the loop never returned to serving:
measured on ``tortoise-y4mjjq``, three ``py-spy`` dumps in a row parked the
MainThread in that stack, ``loop_age_ms`` reached 43 444, every request hung, and
the machine exited 1 and restarted.

Two independent guards are pinned here, because either one alone is a single
point of failure:

1. ``tortoise/sentry.py::init`` passes ``data_collection['frame_context_lines'] = 0``
   — the per-event cost (sentry-python#8089) is removed for EVERY exception, not
   just the benign ones.
2. ``tortoise/sentry.py::capture_exception`` refuses a benign exception by name,
   and ``hosted_api._unhandled_exception_handler`` short-circuits it before the
   ERROR log — so the storm's fuel is gone even if a future handler forgets.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import sys
import threading
import tomllib
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

import tortoise.sentry as tsentry

_ROOT = Path(__file__).resolve().parent.parent


# A stand-in for starlette.requests.ClientDisconnect: this module exercises the
# NAME arm (tortoise/sentry.py resolves starlette's class lazily), so the real
# class' identity is not what is under test here — the exact name is. A genuine
# starlette subclass is covered by the isinstance arm, pinned separately.
class ClientDisconnect(Exception):
    pass


class _OtherError(Exception):
    pass


@pytest.fixture()
def enabled_sentry(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Inject a fake sentry_sdk and activate tortoise.sentry with a DSN."""
    from sentry_sdk.integrations.logging import LoggingIntegration

    calls: dict[str, list] = {"init": [], "exc": [], "msg": []}
    mod = SimpleNamespace(
        init=lambda **kw: calls["init"].append(kw),
        new_scope=lambda: __import__("contextlib").nullcontext(
            SimpleNamespace(set_tag=lambda *a, **k: None)
        ),
        capture_exception=lambda e: calls["exc"].append(e),
        capture_message=lambda m, level="info": calls["msg"].append((m, level)),
    )
    from types import ModuleType

    integrations_mod = ModuleType("sentry_sdk.integrations")
    logging_mod = ModuleType("sentry_sdk.integrations.logging")
    logging_mod.LoggingIntegration = LoggingIntegration  # type: ignore[attr-defined]
    integrations_mod.logging = logging_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentry_sdk", mod)
    monkeypatch.setitem(sys.modules, "sentry_sdk.integrations", integrations_mod)
    monkeypatch.setitem(sys.modules, "sentry_sdk.integrations.logging", logging_mod)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.delenv("SENTRY_ENV", raising=False)
    monkeypatch.delenv("SENTRY_TRACES_SAMPLE_RATE", raising=False)
    importlib.reload(tsentry)
    assert tsentry.init() is True
    assert len(calls["init"]) == 1
    try:
        yield calls
    finally:
        # ``_enabled`` is module state, which monkeypatch does not unwind; reload it
        # back to OFF so no later test inherits an enabled module whose ``sentry_sdk``
        # was restored to the real one (review round 16, P3). Without this a later
        # test's capture runs the REAL SDK's event builder — the per-event cost this
        # module exists to remove — and ``enabled()`` lies to any later assertion.
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        importlib.reload(tsentry)


def test_init_turns_source_context_off(enabled_sentry: dict[str, list]) -> None:
    """The one option that removes the per-event source-file read (sentry-python#8089)."""
    kwargs = enabled_sentry["init"][0]
    data_collection = kwargs.get("data_collection") or {}
    assert data_collection.get("frame_context_lines") == 0, (
        "sentry init must pass data_collection['frame_context_lines']=0 — with "
        "the 3.x default (5) every captured event re-reads and tokenizes the "
        "source file of every stack frame on the calling thread, which on the "
        "hosted API is the asyncio event loop (#11092)"
    )
    # The #2863 credential/PII fixes must survive alongside it.
    assert data_collection.get("stack_frame_variables") is False
    assert data_collection.get("user_info") is False
    assert kwargs.get("attach_stacktrace") is False, (
        "3.x made attach_stacktrace=True the default; #11092 requires it off so "
        "capture_message() does not build a frame-bearing stacktrace"
    )
    from sentry_sdk.integrations.logging import LoggingIntegration

    integrations = kwargs.get("integrations") or []
    assert len(integrations) == 1, "3.x does not auto-enable the logging integration"
    assert isinstance(integrations[0], LoggingIntegration)
    # REVIEW ROUND 3 (P2): the SDK-side list must be DERIVED from the helper's
    # constant, never re-typed. Two hand-written copies are one silent drift from
    # re-opening the storm — the handler would call a class benign while the SDK
    # still delivered an event for it (or the reverse), and every other test here
    # would stay green.
    #
    # ⛔ What this assertion holds is DERIVATION, and only derivation (review round
    # 5, P3). Editing `BENIGN_EXCEPTION_NAMES` alone does NOT redden it — `init()`
    # derives `ignore_errors` from that same constant, so both sides move together.
    # That is the property we want (one source of truth), not a hole in the pin.
    # The mutation that reddens it is re-typing a literal into `init()`.
    assert set(kwargs.get("ignore_errors") or ()) == set(tsentry.BENIGN_EXCEPTION_NAMES), (
        "init()'s ignore_errors and BENIGN_EXCEPTION_NAMES must be the SAME set — "
        "init derives it, so a difference means one of them was re-typed by hand"
    )
    # REVIEW ROUND 4 (P2): it must be the PROCESS-WIDE set, not a
    # direction-scoped one. A global `ignore_errors` entry is applied to every
    # event from every path, so adding `ConnectionResetError` here would silence a
    # real upstream reset process-wide. (`BrokenResourceError` IS in that set and
    # its direction is not self-evident — `tortoise/sentry.py` carries the
    # measurement for why it is still admitted, which is why "direction-"
    # something is the wrong label for the set as a whole.)
    assert "ConnectionResetError" not in (kwargs.get("ignore_errors") or ()), (
        "ignore_errors is CLIENT-GLOBAL — a direction-ambiguous name here blinds "
        "the process to upstream resets; scope it to the request layer instead"
    )
    assert "BrokenPipeError" not in (kwargs.get("ignore_errors") or ())


def test_capture_exception_refuses_a_client_disconnect(
    enabled_sentry: dict[str, list],
) -> None:
    tsentry.capture_exception(ClientDisconnect())
    assert enabled_sentry["exc"] == [], (
        "a client disconnect is a client-side event, not an application error — "
        "capturing it is what built an event per aborted request (#11092)"
    )


def test_capture_exception_still_reports_a_real_error(
    enabled_sentry: dict[str, list],
) -> None:
    """Non-vacuity: the refusal must be narrow, not a blanket mute."""
    error = _OtherError("boom")
    tsentry.capture_exception(error)
    assert enabled_sentry["exc"] == [error]


def test_capture_exception_uses_the_NARROW_set_not_the_request_layer_one(
    enabled_sentry: dict[str, list],
) -> None:
    """Round 5 (P3): the belt's direction scope was unpinned.

    `capture_exception` is the GLOBAL belt — it is what `oauth._log_and_capture`'s
    "single capture" for the token boundary goes through. If it were changed to
    pass `inbound_request=True`, an OUTBOUND reset would be swallowed there and
    the oauth boundary would log at WARNING and capture nothing. Pinned at the
    composite, not at the predicate.
    """
    error = ConnectionResetError("reset by peer (upstream)")
    tsentry.capture_exception(error)
    assert enabled_sentry["exc"] == [error], (
        "capture_exception must NOT treat a direction-ambiguous class as benign — "
        "this call is the belt behind every capture, including the oauth boundary"
    )


def test_benign_matching_survives_a_rewrapped_subclass() -> None:
    """A re-wrapped SUBclass of starlette's own ClientDisconnect must stay benign.

    ⚠️ This must use the REAL ``starlette.requests.ClientDisconnect``, not the
    module-level stand-in above: the stand-in exists to exercise the NAME arm,
    and a subclass of it matches nothing (its own name is not in the set, and
    dropping the MRO walk removed the walk that used to reach the stand-in's
    name). Subclass coverage is the ``isinstance`` arm's job, so the test has to
    hand it the class that arm compares against.
    """
    from starlette.requests import ClientDisconnect as RealClientDisconnect

    class _Rewrapped(RealClientDisconnect):
        pass

    assert tsentry.is_benign_exception(_Rewrapped()) is True
    assert tsentry.is_benign_exception(_OtherError()) is False


def test_benign_matching_is_exact_by_name_not_by_mro() -> None:
    """Review round 3 (P3): the name arm must NOT walk the MRO.

    A bare MRO walk makes this helper BROADER than the SDK's `ignore_errors`,
    and broadening here silences real faults. ``http.client.RemoteDisconnected``
    is the measured instance: it subclasses ``ConnectionResetError`` but means
    "the UPSTREAM we called reset the connection", so an MRO walk classified a
    dependency outage as a client hang-up — logged at DEBUG, captured nowhere.

    Subclass coverage is ``isinstance(exc, starlette.requests.ClientDisconnect)``'s
    job (see the test above); this one pins the fallback to exact names.
    """

    class _UpstreamHungUp(ConnectionResetError):
        pass

    assert tsentry.is_benign_exception(_UpstreamHungUp()) is False, (
        "a SUBCLASS of a benign name is not itself benign — that is how an "
        "upstream reset gets silenced as if the client had hung up"
    )
    # An EXACT name in the global set still matches, with no library import — the
    # point of the name arm. (BrokenPipeError/ConnectionResetError live in the
    # REQUEST-LAYER set only, pinned by the direction test below.)
    BrokenResourceError = type("BrokenResourceError", (Exception,), {})
    assert tsentry.is_benign_exception(BrokenResourceError()) is True

    # ⛔ ROUND 5 (P3): the fixture above is HARMLESS under an MRO walk, because
    # `ConnectionResetError` is no longer in the GLOBAL set. These two are the
    # ones that actually discriminate, and both were False-but-should-be-True
    # under a walk: `RemoteDisconnected`'s MRO contains `ConnectionResetError` and
    # a subclass of a globally-named class inherits that name in its MRO.
    import http.client

    assert tsentry.is_benign_exception(
        http.client.RemoteDisconnected(), inbound_request=True
    ) is False, (
        "the UPSTREAM-reset class must not be benign even at the request layer — "
        "an MRO walk would classify it benign and silence a dependency outage"
    )
    _SubOfGlobalName = type("_SubOfGlobalName", (BrokenResourceError,), {})
    assert tsentry.is_benign_exception(_SubOfGlobalName()) is False, (
        "a SUBCLASS of a globally-named class is not itself benign — the name arm "
        "is exact, and only the isinstance arm covers subclasses"
    )


def test_direction_ambiguous_names_are_benign_only_on_the_inbound_layer() -> None:
    """Review round 4 (P2) + round 9 (P2): these names are direction-ambiguous.

    At the request layer they are admitted as benign (`inbound_request=True`), and
    that is an ACCEPTED ATTRIBUTION COST, not a claim about which end reset: an
    exact-named reset arriving at the handler is evidence of an app/upstream
    failure, because the caller-hang-up shape arrives as `ClientDisconnect` —
    which the global set already covers. Anywhere else (oauth token exchange, a
    connector): the UPSTREAM we called
    reset us → a real dependency outage that must be captured.

    So the name is benign ONLY with `inbound_request=True`, and it is NOT in the
    client-global set — `ignore_errors` is applied by `Client._should_capture` to
    every event from every path, so a global entry would blind the whole process
    to upstream resets (including `oauth._log_and_capture`'s "single capture").
    """
    for name, cls in (("ConnectionResetError", ConnectionResetError),
                      ("BrokenPipeError", BrokenPipeError)):
        assert name not in tsentry.BENIGN_EXCEPTION_NAMES, (
            f"{name} is direction-ambiguous and must not be a GLOBAL benign name"
        )
        assert tsentry.is_benign_exception(cls()) is False, (
            f"{name} on an OUTBOUND path means the upstream hung up — capturing "
            "it is the whole point"
        )
        assert tsentry.is_benign_exception(cls(), inbound_request=True) is True, (
            f"{name} at the request layer is admitted as benign — an accepted "
            "attribution cost, not a claim about which end reset"
        )
    # The global set is a strict subset, so the request-layer set can never fall
    # behind it (a name added globally but not inbound would be a silent gap).
    assert tsentry.BENIGN_EXCEPTION_NAMES <= tsentry.REQUEST_LAYER_DISCONNECT_NAMES


def test_unhandled_handler_logs_a_disconnect_below_error_and_captures_nothing(
    enabled_sentry: dict[str, list], caplog: pytest.LogCaptureFixture
) -> None:
    """The end-to-end shape of the storm: handler in, no ERROR, no event out."""
    import tortoise.hosted_api as hapi

    captured: list = []
    import tortoise.sentry as sentry_mod

    real_capture = sentry_mod.capture_exception
    sentry_mod.capture_exception = lambda exc, tags=None: captured.append(exc)  # type: ignore[assignment]
    try:
        request = SimpleNamespace(
            url=SimpleNamespace(path="/health"),
            method="GET",
            headers={},
        )
        caplog.set_level(logging.DEBUG, logger="tortoise.api")
        response = asyncio.run(
            hapi._unhandled_exception_handler(request, ClientDisconnect())
        )
    finally:
        sentry_mod.capture_exception = real_capture  # type: ignore[assignment]

    assert captured == [], (
        "the handler must not route a client disconnect into Sentry — that path "
        "built a full event (with a per-frame source read) for every aborted "
        "request and starved the event loop (#11092)"
    )
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records == [], (
        "a client disconnect must not be logged at ERROR — the ERROR level is "
        "what feeds the Sentry logging integration"
    )
    # Review round 6 (P3): the DEBUG line is asserted POSITIVELY, not only as an
    # absence of ERROR. Absence-of-ERROR is equally true when nothing is logged
    # at all, so deleting the `.debug("client disconnected: …")` call in
    # `_unhandled_exception_handler` left all 15 tests green. This pin makes that
    # deletion red, so the line cannot be dropped silently.
    #
    # ⛔ WHAT THIS PIN DOES **NOT** CLAIM (review round 7, P2 — measured): that
    # this line is the production per-abort signal. It is not. The hosted runtime
    # applies uvicorn's `LOGGING_CONFIG`, which configures ONLY the `uvicorn*`
    # loggers and leaves root at WARNING (`Dockerfile.hosted:163` passes no
    # `--log-level`; nothing in `tortoise/` or `entrypoint.sh` sets a level for
    # `tortoise.*`), so `tortoise.api` is effectively WARNING in production and a
    # `.debug()` record is dropped there. The production per-abort signal is
    # uvicorn's own `Exception in ASGI application` ERROR record with traceback
    # (see the ⛔ block in `_unhandled_exception_handler`), which is not ours to
    # silence. So `caplog` observes this record only because the test RAISES the
    # level; the assertion pins the call, not a production emission.
    #
    # The level is asserted as `< ERROR` rather than `== DEBUG` because that is
    # the property this repo DEPENDS on: Sentry's logging integration captures at
    # `event_level=ERROR` (3.x defaults to None; set explicitly in tortoise/sentry.py), so any
    # level below ERROR is guaranteed to build no event. A move to INFO keeps that
    # guarantee and must not red a test that never promised DEBUG specifically.
    assert any(
        r.levelno < logging.ERROR and "client disconnected" in r.getMessage()
        for r in caplog.records
    ), (
        "a benign disconnect must still emit one sub-ERROR record wherever the "
        "level is enabled — below the level Sentry turns into an event"
    )
    # Review round 1 (P3): the response SHAPE is deliberately unchanged. A 204
    # for a request whose body never arrived would tell a slow-but-alive caller
    # "succeeded" for work that did not happen; the 500 tells it the truth, and
    # the status code was never part of the storm.
    assert response.status_code == 500
    assert response.headers.get("access-control-allow-origin") is not None, (
        "#1591: the CORS headers must be on the response whatever the exception"
    )


def test_unhandled_handler_treats_an_inbound_reset_as_a_disconnect(
    enabled_sentry: dict[str, list], caplog: pytest.LogCaptureFixture
) -> None:
    """Review round 4 (P2): the handler passes the `inbound_request` flag.

    `ConnectionResetError` is direction-ambiguous, so it is benign only behind a
    layer that knows the request is inbound. This drives the handler with it and
    asserts that wiring (`inbound_request=True`) is actually passed — without it
    the exception would log at ERROR and be captured. ⛔ What the wiring does and
    does not establish is measured in `REQUEST_LAYER_DISCONNECT_NAMES`' note
    (review round 9, P2): the framework raises neither ambiguous class, a caller
    hang-up arrives as `ClientDisconnect`, so an exact-named reset where this flag
    applies is an app/upstream failure being classified benign.
    """
    import tortoise.hosted_api as hapi
    import tortoise.sentry as sentry_mod

    captured: list = []
    real_capture = sentry_mod.capture_exception
    sentry_mod.capture_exception = lambda exc, tags=None: captured.append(exc)  # type: ignore[assignment]
    try:
        request = SimpleNamespace(
            url=SimpleNamespace(path="/health"), method="GET", headers={}
        )
        caplog.set_level(logging.DEBUG, logger="tortoise.api")
        response = asyncio.run(
            hapi._unhandled_exception_handler(request, ConnectionResetError("reset"))
        )
    finally:
        sentry_mod.capture_exception = real_capture  # type: ignore[assignment]

    assert captured == [], (
        "an exact-named reset at the request layer is admitted as benign — the "
        "handler passes inbound_request=True, so this handler does not capture it. "
        "That is an accepted attribution COST, not a claim about which end reset: "
        "a caller hang-up arrives as ClientDisconnect, so this shape is an "
        "app/upstream failure being classified benign, and the event still goes "
        "out through the Starlette re-raise"
    )
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == [], (
        "and it must not be logged at ERROR — that is what feeds the Sentry "
        "logging integration"
    )
    # Positive half of the same pin (review round 6, P3): the inbound-reset
    # branch keeps the same single sub-ERROR record, so its removal must red HERE
    # too — the two benign branches are reached by different exceptions. Same
    # `levelno < ERROR` rationale as the block above (review round 7, P2): what is
    # pinned is this handler's own sub-ERROR record, not the literal token DEBUG.
    # ⛔ It is NOT the property "no event" for THIS exception: a reset is
    # classified benign here but is NOT in `ignore_errors`, so one event still
    # goes out through the `ServerErrorMiddleware` re-raise. The true cost of the
    # misclassification is this record's ERROR level being lost (round 11), not
    # silence and not the tags: on the BENIGN path (this test) the handler never
    # calls the tagged capture at all, and on the NON-benign path
    # `logger.exception` fires first so `DedupeIntegration` drops it — the tags
    # reach Sentry in neither branch, by two different mechanisms.
    assert any(
        r.levelno < logging.ERROR and "client disconnected" in r.getMessage()
        for r in caplog.records
    ), (
        "an exact-named reset at the request layer must log below ERROR and "
        "not be captured BY THIS HANDLER — it is not in `ignore_errors` though, "
        "so the re-raise still delivers one event. This record is the "
        "TEST-VISIBLE signal only: in the hosted deployment the DEBUG write is "
        "dropped, and the production attribution is uvicorn's own ERROR record "
        "plus the delivered event's `request` interface"
    )
    assert response.status_code == 500


def test_a_broken_classifier_cannot_suppress_the_500(
    enabled_sentry: dict[str, list],
) -> None:
    """Round 5 (P3): the round-3 (d) 500-guarantee was unpinned.

    The classifier import/call sits inside a `try` that fails closed to
    `_benign = False`. Deleting that guard (making the call unguarded in an
    exception HANDLER) would produce NO response at all instead of the promised
    500 — and the suite stayed green without this test.
    """
    import tortoise.hosted_api as hapi
    import tortoise.sentry as sentry_mod

    real = sentry_mod.is_benign_exception
    sentry_mod.is_benign_exception = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("classifier exploded")
    )
    try:
        request = SimpleNamespace(
            url=SimpleNamespace(path="/v1/state"), method="GET", headers={}
        )
        response = asyncio.run(
            hapi._unhandled_exception_handler(request, _OtherError("boom"))
        )
    finally:
        sentry_mod.is_benign_exception = real

    assert response.status_code == 500, (
        "the handler MUST still answer 500 when classification fails — an "
        "exception escaping a handler produces no response at all"
    )
    assert response.headers.get("access-control-allow-origin") is not None, (
        "#1591 CORS headers must survive a classification failure too"
    )


def test_unhandled_handler_still_reports_a_real_error_at_error_level(
    enabled_sentry: dict[str, list], caplog: pytest.LogCaptureFixture
) -> None:
    """Non-vacuity: the benign short-circuit must not swallow genuine failures."""
    import tortoise.hosted_api as hapi
    import tortoise.sentry as sentry_mod

    captured: list = []
    real_capture = sentry_mod.capture_exception
    sentry_mod.capture_exception = lambda exc, tags=None: captured.append(exc)  # type: ignore[assignment]
    try:
        request = SimpleNamespace(
            url=SimpleNamespace(path="/v1/state"),
            method="GET",
            headers={},
        )
        caplog.set_level(logging.DEBUG, logger="tortoise.api")
        response = asyncio.run(
            hapi._unhandled_exception_handler(request, _OtherError("boom"))
        )
    finally:
        sentry_mod.capture_exception = real_capture  # type: ignore[assignment]

    assert [type(e) for e in captured] == [_OtherError]
    assert any(r.levelno >= logging.ERROR for r in caplog.records), (
        "a real unhandled exception must still log at ERROR"
    )
    assert response.status_code == 500


# ── The assertion that catches the P1 review round 1 found ──────────────────
#
# `ServerErrorMiddleware` ALWAYS re-raises after the app's exception handler
# returns, and Sentry's Starlette integration captures that re-raised exception
# itself through `capture_event` — NOT through `tortoise.sentry.capture_exception`.
# A test that only patches our helper therefore stays green while a real event is
# still DELIVERED per aborted request (measured on `origin/main`: THREE
# `capture_event` calls per abort — the handler's ERROR record, its tagged
# capture, and the ASGI re-raise — which `DedupeIntegration` collapses to ONE
# delivered envelope; a capture-CALL count is not a delivered count). This test
# drives a REAL client with a capturing transport through a REAL
# `ServerErrorMiddleware` and asserts on what actually reaches Sentry.

sentry_sdk = pytest.importorskip("sentry_sdk")


class _CaptureTransport(sentry_sdk.transport.Transport):
    def __init__(self, options=None) -> None:
        super().__init__(options)
        self.events: list = []
        self.logs: list = []

    def capture_envelope(self, envelope) -> None:
        # Only EVENT items are errors. A flush also carries a `sessions`
        # envelope in every scenario — including the benign controls — so
        # counting every item would put a background-flush false red inside a
        # window that has no instance today (review round 2, P3). Also record
        # `log`/`logs` items separately so the Sentry Logs off invariant holds.
        for item in envelope.items:
            item_type = item.headers.get("type")
            if item_type == "event":
                self.events.append(item)
            elif item_type in ("log", "logs"):
                self.logs.append(item)


@pytest.fixture()
def live_sentry_client(monkeypatch: pytest.MonkeyPatch):
    """A REAL sentry_sdk client wired through OUR init, capturing to memory."""
    transport = _CaptureTransport()
    real_init = sentry_sdk.init  # captured BEFORE the patch or the wrapper recurses
    # ⛔ The REAL `sentry_sdk.init` is a GLOBAL stdlib side effect, not a local one:
    # `ThreadingIntegration` is a DEFAULT integration, and its `setup_once` does
    # `threading.Thread.start = sentry_start` where `sentry_start` is
    # `functools.wraps`-decorated around the start it found — i.e. around THIS
    # repo's `_thread_start_inherit_stem` stamp (installed by conftest). The
    # wrapper therefore keeps the stamp's `__name__` but not its object identity
    # or its globals, and nothing in the SDK ever undoes it. Left in place, every
    # later test in the process runs on a sentry-wrapped start and
    # `tests/test_redirect_seam.py::test_stem_registry_prod_parity_and_patch_idempotence`
    # reds with a misleading "Thread.start was double-wrapped" — measured, and
    # it is how the required `test (b)` shard went red for every PR. Restoring
    # the pre-fixture start in `finally` is this fixture's isolation contract;
    # pinned by `test_the_real_init_fixtures_restore_thread_start`.
    stamp_before = threading.Thread.start

    def _init_with_transport(**kwargs):
        kwargs["transport"] = transport
        return real_init(**kwargs)

    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.delenv("SENTRY_ENV", raising=False)
    monkeypatch.delenv("SENTRY_TRACES_SAMPLE_RATE", raising=False)
    monkeypatch.setattr(sentry_sdk, "init", _init_with_transport)
    importlib.reload(tsentry)
    transport.deprecations = []  # type: ignore[attr-defined]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        try:
            assert tsentry.init() is True
        except BaseException:
            sentry_sdk.get_global_scope().set_client(None)
            threading.Thread.start = stamp_before
            importlib.reload(tsentry)
            raise
    # No filename filter: sentry_sdk's own `deprecation_warning()` calls
    # `warnings.warn(..., stacklevel=3)` (sentry_sdk/utils.py), so a deprecation
    # emitted when OUR code calls a deprecated SDK entry point is attributed to
    # `tortoise/sentry.py`, not to `sentry_sdk`. Filtering on the filename kept
    # only SDK-internal callers and turned this guard into a false green.
    transport.deprecations.extend(  # type: ignore[attr-defined]
        w for w in caught if issubclass(w.category, DeprecationWarning)
    )
    try:
        yield transport
    finally:
        # ``get_global_scope().set_client`` is the scope-based API (the 3.x
        # replacement for the removed ``Hub.current.bind_client``).
        sentry_sdk.get_global_scope().set_client(None)
        threading.Thread.start = stamp_before
        importlib.reload(tsentry)


@pytest.fixture()
def real_sentry(monkeypatch: pytest.MonkeyPatch):
    """Init the REAL ``tortoise.sentry`` against the REAL pinned SDK, then restore.

    ``enabled_sentry`` above fakes ``sentry_sdk`` so this module's CALL SURFACE can
    be observed with nothing installed; this fixture instead lets it build a
    genuine client, which is the only way to ask the pinned SDK's own event
    builder what the configured value actually does.
    """
    previous_client = sentry_sdk.get_client()
    # Same isolation contract as `live_sentry_client`: the REAL init patches
    # `threading.Thread.start` (default `ThreadingIntegration`) and the SDK never
    # unpicks it, so the fixture must restore what it found.
    stamp_before = threading.Thread.start
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.delenv("SENTRY_ENV", raising=False)
    monkeypatch.delenv("SENTRY_TRACES_SAMPLE_RATE", raising=False)
    importlib.reload(tsentry)
    try:
        assert tsentry.init() is True
        yield sentry_sdk
    finally:
        sentry_sdk.get_global_scope().set_client(previous_client)
        threading.Thread.start = stamp_before
        # ``_enabled`` is module state, which monkeypatch does not unwind; reload it
        # back to OFF so no later test inherits an enabled module with a dead client.
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        importlib.reload(tsentry)


def test_the_real_init_fixtures_restore_thread_start(monkeypatch):
    """The REAL `sentry_sdk.init` is a stdlib side effect, and these fixtures must undo it.

    `ThreadingIntegration` is one of `sentry_sdk`'s DEFAULT integrations, and its
    `setup_once` assigns `threading.Thread.start = sentry_start` where `sentry_start`
    is `functools.wraps`-decorated around whatever start it found — i.e. around
    THIS repo's `_thread_start_inherit_stem` stamp that conftest installs. The
    result is a SECOND object that still reports `__name__ ==
    "_thread_start_inherit_stem"` but whose `__globals__` are sentry's, and the SDK
    never unpicks it. So any later test in the process that asserts what start is
    sees a foreign wrapper.

    Measured on the required `test (b)` shard at `ee19b11646`: this file precedes
    `tests/test_redirect_seam.py`, whose `test_stem_registry_prod_parity_and_patch_idempotence`
    then reds with "Thread.start was double-wrapped (installer re-ran without the
    marker guard)" — a message that names an installer bug it did not measure, on
    a tree where the installer never re-ran. Reproduced deterministically:

        pytest "tests/test_11092_sentry_loop_stall.py::test_the_real_sdk_builds_an_event_with_no_source_context" \
               "tests/test_redirect_seam.py::test_stem_registry_prod_parity_and_patch_idempotence"

    Both real-init fixtures are driven here through `.__wrapped__` (their generator,
    the established spelling in this tree — see
    `tests/test_server_hygiene_gate.py:237`) so the TEARDOWN is what is asserted:
    setup, then `gen.close()`, then the start object must be the one from before.
    The `patched` flag keeps the pin non-vacuous: if a future SDK stops installing
    `ThreadingIntegration` by default, this test says so instead of passing for the
    wrong reason.
    """
    patched = False
    for fixture in (live_sentry_client, real_sentry):
        stamp_before = threading.Thread.start
        gen = fixture.__wrapped__(monkeypatch)
        next(gen)  # setup: OUR `tsentry.init()` runs the REAL `sentry_sdk.init`
        try:
            patched = patched or threading.Thread.start is not stamp_before
        finally:
            gen.close()  # teardown under test — this is the isolation contract
        assert threading.Thread.start is stamp_before, (
            f"{getattr(fixture, '__name__', fixture)!s} left "
            f"`threading.Thread.start` replaced by {threading.Thread.start!r} — the "
            "REAL sentry_sdk.init installs ThreadingIntegration (a DEFAULT "
            "integration), which wraps Thread.start with functools.wraps around the "
            "tortoise stamp, and the SDK never undoes it. Every later test in the "
            "process then runs on a sentry-wrapped start and "
            "test_redirect_seam's stamp assertion reds with a misleading "
            "'double-wrapped' message (the required `test (b)` shard went red "
            "exactly that way)")
    assert patched, (
        "vacuous pin: the real sentry_sdk.init no longer replaces "
        "threading.Thread.start, so this test proves nothing about restoring it "
        "— re-derive it if the SDK drops ThreadingIntegration from its defaults")


def _recorded_event(sdk, client) -> dict:
    """Capture one exception through ``client`` and return the event it built.

    The recording TRANSPORT is the observation point that matters: it sits after
    event construction and serialization, so it sees exactly what the product
    would send — ``before_send`` on the production client is not configurable, and
    ``client.options[...]`` is only an echo of the kwargs.
    """

    class _Recorder(sdk.transport.Transport):
        def __init__(self) -> None:
            super().__init__()
            self.events: list[dict] = []

        def capture_envelope(self, envelope) -> None:
            # Event items only — a flush also carries a `sessions` envelope.
            for item in envelope.items:
                if item.type == "event":
                    self.events.append(item.payload.json)

    recorder = _Recorder()
    previous_transport = client.transport
    client.transport = recorder
    try:
        try:
            raise _OtherError("boom")
        except _OtherError as exc:
            sdk.capture_exception(exc)
    finally:
        client.transport = previous_transport
    assert recorder.events, "the recording transport saw no event"
    return recorder.events[-1]


def _disconnect_app(routes):
    """A Starlette app whose ServerErrorMiddleware uses the real handler."""
    from starlette.applications import Starlette
    from starlette.middleware.errors import ServerErrorMiddleware

    app = Starlette(routes=routes)
    app.add_middleware(ServerErrorMiddleware, handler=_real_handler())
    return app


def _real_handler():
    import tortoise.hosted_api as hapi

    return hapi._unhandled_exception_handler


def test_a_disconnect_delivers_no_event_to_a_real_sentry_client(live_sentry_client) -> None:
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def boom(request):
        raise ClientDisconnect()

    app = _disconnect_app([Route("/boom", boom)])
    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500, "the 500 shape is deliberately unchanged"
    assert live_sentry_client.events == [], (
        "NOTHING may reach Sentry for a client disconnect. If this fails, the "
        "re-raise path is back: ServerErrorMiddleware re-raises and the Starlette "
        "integration captures it via capture_event, so `ignore_errors` in "
        "tortoise/sentry.py::init (and not the helper in this module) is what "
        "guards it (#11092, review round 1 P1)"
    )


def test_a_real_error_does_reach_a_real_sentry_client(live_sentry_client) -> None:
    """Non-vacuity for the test above: the transport is wired and it does fire."""
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def boom(request):
        raise _OtherError("boom")

    app = _disconnect_app([Route("/boom", boom)])
    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500
    assert live_sentry_client.events, (
        "a genuine unhandled exception must still be reported — a filter that "
        "swallows everything would pass the test above vacuously"
    )


def test_an_upstream_connection_reset_still_reaches_a_real_sentry_client(
    live_sentry_client,
) -> None:
    """Review round 4 (P2) — the GLOBAL scope, driven through a REAL client.

    `ignore_errors` is applied by `Client._should_capture` to every event from
    every path, so it must not carry a direction-ambiguous name. Measured both
    ways here: a bare `ConnectionResetError` captured straight through the SDK —
    the shape an outbound call produces when the UPSTREAM resets us — must
    deliver an event, while `ClientDisconnect` (unambiguous: only a caller can
    produce it) must not. Putting `ConnectionResetError` back into
    `BENIGN_EXCEPTION_NAMES` reddens this test and proves the regression it
    guards: the oauth token boundary's "single capture" would go silent.
    """
    before = len(live_sentry_client.events)
    sentry_sdk.capture_exception(ConnectionResetError("reset by peer (upstream)"))
    sentry_sdk.get_client().flush(timeout=2.0)
    assert len(live_sentry_client.events) > before, (
        "an UPSTREAM ConnectionResetError must reach Sentry — a client-global "
        "ignore_errors entry for it blinds the process to dependency outages"
    )

    after_upstream = len(live_sentry_client.events)
    sentry_sdk.capture_exception(ClientDisconnect())
    sentry_sdk.get_client().flush(timeout=2.0)
    assert len(live_sentry_client.events) == after_upstream, (
        "a ClientDisconnect is unambiguously the CALLER leaving — it must still "
        "be filtered globally, otherwise the storm's fuel is back"
    )


def test_the_real_sdk_builds_an_event_with_no_source_context(real_sentry) -> None:
    """Guard 1 must be honoured by the INSTALLED SDK, not merely passed to it.

    ``test_init_turns_source_context_off`` pins a kwarg captured by the FAKE SDK,
    so a ``sentry-sdk`` bump that keeps the key accepted while no longer reading
    it would leave that pin green while the per-frame source read — the outage —
    came back. That is not hypothetical: the SDK has retired an option of exactly
    this kind before (``with_locals``, gone in the 1.x->2.x migration in favour of
    ``include_local_variables``; passing it today raises ``TypeError: Unknown
    option``). The MAJOR window ``sentry-sdk>=3.0,<4`` keeps a future rename from
    reaching a resolving env in silence, and
    ``test_the_pin_keeps_every_option_our_init_passes_inside_the_ceiling`` pins the
    window AND this option set together, so a 4.x env reds instead of degrading.
    The reason to assert on the BUILT event is that a kwarg echo cannot detect a
    removed option if the key is still accepted, nor prove the option is honoured.

    So assert on the BUILT event: the frames a real exception produces must carry
    no ``context_line``/``pre_context``.

    The control below is the falsifier: the same observation point on a client
    built with source context ON must SEE those keys, so a zero is a fact about
    the option and not about the recorder.
    """
    event = _recorded_event(real_sentry, real_sentry.get_client())
    frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
    assert frames, "the event carries no frames — the pin below would be vacuous"
    assert not any("context_line" in f or "pre_context" in f for f in frames), (
        "the installed sentry-sdk still attached source context to an event frame: "
        "building that event re-reads and tokenizes the source file of every frame "
        "on the calling thread, which is the 2026-11-04 outage (#11092, "
        "sentry-python#8089)"
    )

    # Control: same recorder, same exception, source context switched BACK ON.
    previous_client = real_sentry.get_global_scope().get_client()
    real_sentry.init(
        dsn="https://public@example.invalid/1",
        data_collection={"frame_context_lines": 5},
        default_integrations=False,
        integrations=[],
    )
    try:
        control = _recorded_event(real_sentry, real_sentry.get_client())
    finally:
        real_sentry.get_global_scope().set_client(previous_client)
    control_frames = control["exception"]["values"][-1]["stacktrace"]["frames"]
    assert any("context_line" in f for f in control_frames), (
        "falsifier: with frame_context_lines=5 the recorder must SEE "
        "context_line, otherwise the assertion above measures the recorder rather "
        "than the option"
    )


def test_real_sdk_3x_privacy_logging_and_deprecation_contract(
    live_sentry_client,
) -> None:
    """Coarse behavioral proof against the REAL installed sentry-sdk 3.x.

    Covers the migrated guard contract end-to-end through a capturing transport:
    no DeprecationWarning from sentry_sdk, no PII/frame locals/source context, no
    stacktrace on messages, ClientDisconnect filtered, and stdlib ERROR logging
    still delivering events for real faults.
    """
    transport = live_sentry_client
    sdk = sentry_sdk

    def _events() -> list[dict]:
        return [item.payload.json for item in transport.events]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        try:
            raise _OtherError("probe-exception")
        except _OtherError as exc:
            tsentry.capture_exception(exc, tags={"probe": "1"})
        tsentry.capture_message("probe-message")
        sdk.get_client().flush(timeout=2.0)
    # No filename filter: `deprecation_warning()` uses stacklevel=3, so a
    # deprecation raised by an SDK entry point our code calls is attributed to
    # `tortoise/sentry.py` — filtering on "sentry_sdk" in the filename would
    # miss exactly the removals this assertion exists to catch.
    deprecations = [
        str(w.message)
        for w in caught
        if issubclass(w.category, DeprecationWarning)
    ]
    assert deprecations == [], f"sentry_sdk emitted deprecations: {deprecations}"
    assert getattr(transport, "deprecations", []) == [], (
        "sentry_sdk emitted deprecations during init()"
    )

    events = _events()
    assert len(events) == 2, f"expected exception+message events, got {len(events)}"
    exc_event, msg_event = events

    values = exc_event["exception"]["values"]
    frames = values[-1]["stacktrace"]["frames"]
    assert frames, "exception event has no frames"
    assert not any("vars" in f for f in frames), "frame local variables leaked"
    assert not any(
        k in f for f in frames for k in ("pre_context", "context_line", "post_context")
    ), "source context leaked (re-opens the event-loop source-read cost)"
    assert not exc_event.get("user"), "default user PII attached"
    assert not msg_event.get("user"), "default user PII attached to message"
    # Tag propagation and isolation via new_scope(): tag lands on exc_event only.
    assert (exc_event.get("tags") or {}).get("probe") == "1", (
        f"new_scope() tag missing from exception event: {exc_event.get('tags')!r}"
    )
    assert "probe" not in (msg_event.get("tags") or {}), (
        f"new_scope() tag leaked into subsequent message event: {msg_event.get('tags')!r}"
    )
    # Assert resolved data_collection on the real initialized client so any
    # silent fallback to True on a renamed/unknown SDK key fails loudly.
    dc = sdk.get_client().options["data_collection"]
    assert dc["user_info"] is False, dc
    assert dc["stack_frame_variables"] is False, dc
    assert dc["frame_context_lines"] == 0, dc
    assert dc["http_bodies"] == [], dc
    assert dc["cookies"] == {"mode": "off"}, dc
    assert dc["http_headers"]["request"]["mode"] == "off", dc
    assert dc["url_query_params"]["mode"] == "off", dc
    assert dc["graphql"] == {"document": False, "variables": False}, dc
    assert dc["gen_ai"] == {"inputs": False, "outputs": False}, dc
    assert dc["mcp"] == {"inputs": False, "outputs": False}, dc
    assert dc["database_query_data"] is False, dc
    assert dc["queues"] is False, dc

    assert "stacktrace" not in msg_event and "threads" not in msg_event, (
        "attach_stacktrace=False must leave capture_message with no stacktrace"
    )

    # ClientDisconnect is filtered client-globally by ignore_errors.
    before = len(transport.events)
    sdk.capture_exception(ClientDisconnect())
    sdk.get_client().flush(timeout=2.0)
    assert len(transport.events) == before, (
        "ClientDisconnect must deliver 0 envelopes through the SDK ignore_errors"
    )

    # Stdlib logging: INFO produces zero Sentry log items (level=None), and
    # real ERROR+ exception delivers one event; ClientDisconnect delivers 0.
    log = logging.getLogger("tortoise.tests.sentry_11157")
    log.info("probe-info")
    before = len(transport.events)
    try:
        raise _OtherError("logged-fault")
    except _OtherError:
        log.error("real fault", exc_info=True)
    sdk.get_client().flush(timeout=2.0)
    assert transport.logs == [], (
        f"Sentry Logs must remain disabled (level=None), got {transport.logs!r}"
    )
    assert len(transport.events) == before + 1, (
        "logging.ERROR with a real exception must still deliver one envelope "
        "(explicit 3.x LoggingIntegration event_level=ERROR)"
    )

    before = len(transport.events)
    try:
        raise ClientDisconnect()
    except ClientDisconnect:
        log.error("client went away", exc_info=True)
    sdk.get_client().flush(timeout=2.0)
    assert len(transport.events) == before, (
        "logging.ERROR for ClientDisconnect must still deliver 0 envelopes"
    )

    # HTTP PII stripping on a real Starlette error request.
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def _boom(_request):
        raise _OtherError("http-pii-probe")

    http_app = Starlette(routes=[Route("/probe", _boom, methods=["POST"])])
    before = len(transport.events)
    with TestClient(http_app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/probe?token=qs-secret-11157",
            headers={
                "Authorization": "Bearer hdr-secret-11157",
                "Cookie": "session=cookie-secret-11157",
            },
            json={"secret": "body-secret-11157"},
        )
    assert resp.status_code == 500
    sdk.get_client().flush(timeout=2.0)
    assert len(transport.events) >= before + 1
    http_event = transport.events[-1].payload.json
    http_blob = repr(http_event)
    assert not http_event.get("user"), f"HTTP user PII attached: {http_event.get('user')!r}"
    for leaked in ("qs-secret-11157", "hdr-secret-11157", "cookie-secret-11157", "body-secret-11157"):
        assert leaked not in http_blob, f"HTTP secret leaked into event: {leaked}" 


# ── The 3.x major window on `sentry-sdk`, and the option set it protects ─────
#
# #11157 migrated `tortoise/sentry.py` to sentry-sdk 3.x. The declaration now
# pins the validated major (`>=3.0,<4`): a 4.x release that removes/renames an
# option our `init()` passes would otherwise resolve silently and make `init()`
# return False (it catches `TypeError: Unknown option`), leaving hosted error
# capture off with nothing red. The vendor's 2.x→3.x guide removed
# `send_default_pii`, `include_local_variables`, and `include_source_context`
# (migrated to `data_collection`), made `attach_stacktrace=True` the default,
# stopped auto-enabling stdlib logging, and removed `push_scope`.
#
# Probe edges rather than assuming: a `SpecifierSet` cannot be enumerated, so
# check the first release, neighbours, and a far-future minor.
_THIRD_MAJOR_PROBES = tuple(
    Version(f"3.{minor}.0") for minor in (0, 1, 2, 5, 12, 99))
_FOURTH_MAJOR_PROBES = tuple(
    Version(f"4.{minor}.0") for minor in (0, 1, 2, 5, 12, 99))

_REMOVED_2X_OPTIONS = frozenset(
    {"send_default_pii", "include_local_variables", "include_source_context"}
)


def _declared_sentry_specifier() -> SpecifierSet:
    """The ONE requirement `pyproject.toml` declares for `sentry-sdk`.

    Asserted singular on purpose: a second spelling (`sentry_sdk`, or a duplicate
    line under a different case) would let the declaration read bounded while the
    resolver is free — the failure mode is a looser requirement SHADOWING the pinned
    one, not a missing line.
    """
    doc = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = [
        Requirement(entry)
        for entry in doc["project"]["dependencies"]
        if canonicalize_name(Requirement(entry).name) == "sentry-sdk"
    ]
    assert len(declared) == 1, (
        "expected exactly ONE `sentry-sdk` requirement in pyproject.toml, found "
        f"{[str(r) for r in declared]} — a duplicated or respelled line can shadow "
        "the ceiling this row pins"
    )
    return declared[0].specifier


def _init_option_names() -> set[str]:
    """Every keyword `tortoise/sentry.py` passes to `sentry_sdk.init`, read from SOURCE.

    Read rather than restated: a copy of this list would drift the moment an option
    is added, and drift in exactly this list is the failure being guarded against.
    The call site must stay a single literal-kwargs call — `**kwargs` would hide the
    option set from this reader, and a second call site would mean the one that runs
    is not the one pinned.
    """
    tree = ast.parse((_ROOT / "tortoise" / "sentry.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "init"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "sentry_sdk"
    ]
    assert len(calls) == 1, (
        f"expected exactly ONE `sentry_sdk.init(...)` call site in tortoise/sentry.py, "
        f"found {len(calls)}"
    )
    assert not [kw for kw in calls[0].keywords if kw.arg is None], (
        "tortoise/sentry.py passes `**kwargs` to `sentry_sdk.init` — the option set "
        "this row validates would then be invisible to it"
    )
    return {kw.arg for kw in calls[0].keywords if kw.arg}


def test_the_pin_keeps_every_option_our_init_passes_inside_the_ceiling() -> None:
    """The declaration admits 3.x, excludes 4.x, and the installed SDK accepts our options.

    Arms, each with its own mutant:

    1. NO PROBED 4.x release is admitted — the probes span the major, not just its
       first release. Mutant: `">=3.0,<4"` → `">=3.0"` (or `>=2.0`); red, because
       the next breaking major could resolve silently.
    2. Every probed 3.x release IS admitted, and the installed version is inside
       the window. Mutant: an over-tight `==3.1.0` or wrong major bound; red.
    3. Every option name collected from the source is a key of the installed SDK's
       own `DEFAULT_OPTIONS` — the exact predicate `Client`'s validation uses
       (`if key not in rv: raise TypeError("Unknown option %r")`). Mutant: delete
       an option name from `DEFAULT_OPTIONS` while inside the window; red. The
       removed 2.x options must not appear in the source either, so a stray
       legacy kwarg cannot silently disable init.
    """
    import sentry_sdk
    from sentry_sdk.consts import DEFAULT_OPTIONS

    spec = _declared_sentry_specifier()

    admitted_fourth_major = [str(v) for v in _FOURTH_MAJOR_PROBES if v in spec]
    assert not admitted_fourth_major, (
        f"pyproject.toml declares `sentry-sdk{spec}`, which ADMITS 4.x "
        f"({', '.join(admitted_fourth_major)}) — a new major can remove/rename "
        "options `tortoise/sentry.py::init` passes, silently disabling hosted "
        "error capture."
    )
    missing_third = [str(v) for v in _THIRD_MAJOR_PROBES if v not in spec]
    assert not missing_third, (
        f"pyproject.toml declares `sentry-sdk{spec}`, which excludes validated "
        f"3.x releases ({', '.join(missing_third)})."
    )

    imported_option_names = _init_option_names()
    assert not (imported_option_names & _REMOVED_2X_OPTIONS), (
        "tortoise/sentry.py still passes options removed in sentry-sdk 3.x: "
        f"{sorted(imported_option_names & _REMOVED_2X_OPTIONS)}"
    )
    missing = imported_option_names - set(DEFAULT_OPTIONS)
    installed = Version(sentry_sdk.VERSION)
    assert installed in spec, (
        f"the installed sentry-sdk is {installed}, which the declaration `{spec}` "
        "does not admit — this env is OUTSIDE the validated window, so the option "
        "check below would grade a package this repo never pinned"
        + (f". This SDK also no longer accepts {sorted(missing)}, which "
           "`tortoise/sentry.py::init` passes" if missing else "")
    )

    assert not missing, (
        "the installed sentry-sdk "
        f"({installed}) does not accept option(s) {sorted(missing)} that "
        "`tortoise/sentry.py::init` passes. `sentry_sdk.init()` raises "
        "`TypeError: Unknown option …` for each, `tortoise.sentry.init` catches it "
        "and returns False, and the process keeps serving with error capture OFF — "
        "the silent failure #11157 is about. Migrate the options rather than "
        "deleting them: each one is a security guard (#2863 credentials in frame "
        "locals, #11092 source-context cost)."
    )


# ── #16972: CappedBodyMiddleware disconnect + no-linecache formatException ───


def _inner_raise() -> None:
    raise ValueError("inner-cause-probe")


def _outer_raise() -> None:
    try:
        _inner_raise()
    except ValueError as err:
        raise RuntimeError("outer-stall-probe") from err


def test_capped_body_middleware_returns_499_on_client_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#16972: mid-body ClientDisconnect returns 499 instead of unwinding."""
    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.middleware.errors import ServerErrorMiddleware
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Route

    from tortoise.body_limits import CappedBodyMiddleware

    entered: list[bytes] = []

    async def probe(request: Request) -> Response:
        body = await request.body()
        entered.append(body)
        return Response(content=body, status_code=200)

    class _OuterPassthrough(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            return await call_next(request)

    app = Starlette(routes=[Route("/probe", probe, methods=["POST"])])
    app.add_middleware(
        CappedBodyMiddleware,
        default_max_bytes=64,
        default_detail="too large",
    )
    app.add_middleware(_OuterPassthrough)
    app.add_middleware(ServerErrorMiddleware)

    async def _send_raw(messages: list[dict]) -> tuple[int, bytes]:
        queue = iter(messages)
        sent: list[dict] = []

        async def receive() -> dict:
            return next(queue, {"type": "http.disconnect"})

        async def send(msg: dict) -> None:
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/probe",
            "raw_path": b"/probe",
            "query_string": b"",
            "headers": [],
            "root_path": "",
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return int(start["status"]), body

    caplog.set_level(logging.ERROR)
    status_disc, _ = asyncio.run(
        _send_raw(
            [
                {"type": "http.request", "body": b"part", "more_body": True},
                {"type": "http.disconnect"},
            ]
        )
    )
    assert status_disc == 499
    assert entered == []
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    # Controls: normal under-cap body replays into the route; oversized body returns 413.
    status_ok, body_ok = asyncio.run(
        _send_raw([{"type": "http.request", "body": b"hello", "more_body": False}])
    )
    assert status_ok == 200
    assert body_ok == b"hello"
    assert entered == [b"hello"]

    status_413, _ = asyncio.run(
        _send_raw([{"type": "http.request", "body": b"x" * 100, "more_body": False}])
    )
    assert status_413 == 413


def test_disable_traceback_source_reads_formats_without_linecache_and_preserves_formatting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#16972: wrapped hosted formatters emit full chained tracebacks with zero source reads."""
    import io
    import linecache
    import re
    import tokenize

    import uvicorn.logging

    import tortoise.hosted_api as hapi

    class _PrefixMessageFormatter(logging.Formatter):
        def formatMessage(self, record: logging.LogRecord) -> str:
            return f"[CUSTOM] {super().formatMessage(record)}"

    class _WrapFormatFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            return f"WRAP<{super().format(record)}>"

    class _FakePytestHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            pass

    _FakePytestHandler.__module__ = "_pytest.logging"

    class _FakePytestPluginHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            pass

    _FakePytestPluginHandler.__module__ = "pytest_plugin"

    uv_logger = logging.getLogger("uvicorn.error")
    api_logger = logging.getLogger("tortoise.api")
    tortoise_logger = logging.getLogger("tortoise")
    root_logger = logging.getLogger()

    tracked_loggers = (
        root_logger,
        logging.getLogger("uvicorn"),
        uv_logger,
        logging.getLogger("uvicorn.access"),
        tortoise_logger,
        api_logger,
    )
    saved_formatters: list[tuple[logging.Handler, logging.Formatter | None]] = []
    seen_saved: set[int] = set()
    for lg in tracked_loggers:
        for h in lg.handlers:
            if id(h) not in seen_saved:
                seen_saved.add(id(h))
                saved_formatters.append((h, h.formatter))
    if isinstance(logging.lastResort, logging.Handler) and id(logging.lastResort) not in seen_saved:
        saved_formatters.append((logging.lastResort, logging.lastResort.formatter))

    saved_uv_propagate = uv_logger.propagate
    saved_api_propagate = api_logger.propagate
    saved_uv_level = uv_logger.level
    saved_api_level = api_logger.level

    buf_uv = io.StringIO()
    buf_custom = io.StringIO()
    buf_override = io.StringIO()
    buf_none = io.StringIO()
    buf_timed = io.StringIO()

    uv_handler = logging.StreamHandler(buf_uv)
    uv_handler.setFormatter(
        uvicorn.logging.DefaultFormatter(fmt="%(levelprefix)s %(message)s", use_colors=True)
    )
    custom_handler = logging.StreamHandler(buf_custom)
    custom_handler.setFormatter(_PrefixMessageFormatter("%(levelname)s:%(message)s"))
    override_handler = logging.StreamHandler(buf_override)
    override_handler.setFormatter(_WrapFormatFormatter("%(message)s"))
    none_handler = logging.StreamHandler(buf_none)
    none_handler.setFormatter(None)
    timed_handler = logging.StreamHandler(buf_timed)
    timed_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))

    pytest_orig_fmt_1 = logging.Formatter("%(message)s")
    pytest_orig_fmt_2 = logging.Formatter("%(message)s")
    fake_pytest_1 = _FakePytestHandler()
    fake_pytest_1.setFormatter(pytest_orig_fmt_1)
    fake_pytest_2 = _FakePytestPluginHandler()
    fake_pytest_2.setFormatter(pytest_orig_fmt_2)

    try:
        uv_logger.propagate = False
        api_logger.propagate = False
        uv_logger.setLevel(logging.ERROR)
        api_logger.setLevel(logging.ERROR)
        uv_logger.addHandler(uv_handler)
        for h in (custom_handler, override_handler, none_handler, timed_handler,
                  fake_pytest_1, fake_pytest_2):
            api_logger.addHandler(h)
        # Duplicate reference to exercise id(handler) deduplication.
        tortoise_logger.addHandler(none_handler)

        first_wrapped = hapi._disable_event_loop_traceback_source_reads()
        assert first_wrapped >= 5

        assert fake_pytest_1.formatter is pytest_orig_fmt_1
        assert fake_pytest_2.formatter is pytest_orig_fmt_2
        assert not getattr(fake_pytest_1.formatter, "_tortoise_no_source_lines", False)
        assert not getattr(fake_pytest_2.formatter, "_tortoise_no_source_lines", False)

        for h in (uv_handler, custom_handler, override_handler, none_handler, timed_handler):
            assert getattr(h.formatter, "_tortoise_no_source_lines", False) is True
        if isinstance(logging.lastResort, logging.Handler):
            assert getattr(logging.lastResort.formatter, "_tortoise_no_source_lines", False) is True

        wrapped_uv_fmt = uv_handler.formatter
        second_wrapped = hapi._disable_event_loop_traceback_source_reads()
        assert second_wrapped == 0
        assert uv_handler.formatter is wrapped_uv_fmt

        def _trap(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("source read attempted during formatException")

        monkeypatch.setattr(linecache, "getline", _trap)
        monkeypatch.setattr(linecache, "updatecache", _trap)
        monkeypatch.setattr(tokenize, "open", _trap)

        # Non-vacuity falsifier: unwrapped stdlib Formatter must trigger the trap.
        try:
            _outer_raise()
        except RuntimeError:
            ei = sys.exc_info()
            with pytest.raises(AssertionError, match="source read attempted"):
                logging.Formatter().formatException(ei)

            uv_logger.error("Exception in ASGI application", exc_info=True)
            api_logger.error("api fault", exc_info=True)

            assert wrapped_uv_fmt is not None
            override_rec = logging.LogRecord(
                "tortoise.api", logging.ERROR, __file__, 1, "api fault", (), ei
            )
            override_direct = override_handler.format(override_rec)
            if isinstance(logging.lastResort, logging.Handler):
                last_resort_rec = logging.LogRecord(
                    "tortoise.api", logging.ERROR, __file__, 1, "fallback fault", (), ei
                )
                last_resort_out = logging.lastResort.format(last_resort_rec)
            else:
                last_resort_out = ""

        uv_out = buf_uv.getvalue()
        assert "\x1b[" in uv_out
        for expected in (
            "Exception in ASGI application",
            'File "',
            "line ",
            "in _inner_raise",
            "in _outer_raise",
            "ValueError: inner-cause-probe",
            "The above exception was the direct cause of the following exception:",
            "RuntimeError: outer-stall-probe",
        ):
            assert expected in uv_out, f"missing {expected!r} in uvicorn output:\n{uv_out}"

        custom_out = buf_custom.getvalue()
        assert custom_out.startswith("[CUSTOM] ERROR:api fault\n")
        assert "ValueError: inner-cause-probe" in custom_out
        assert "RuntimeError: outer-stall-probe" in custom_out

        assert override_direct.startswith("WRAP<api fault\nTraceback")
        assert override_direct.endswith(">")
        assert "ValueError: inner-cause-probe" in override_direct
        assert "RuntimeError: outer-stall-probe" in override_direct

        none_out = buf_none.getvalue()
        assert none_out.startswith("api fault\nTraceback")
        assert "RuntimeError: outer-stall-probe" in none_out

        timed_out = buf_timed.getvalue()
        assert re.match(r"^\d{2}:\d{2}:\d{2} api fault\n", timed_out), timed_out
        assert "RuntimeError: outer-stall-probe" in timed_out

        if isinstance(logging.lastResort, logging.Handler):
            assert "ValueError: inner-cause-probe" in last_resort_out
            assert "RuntimeError: outer-stall-probe" in last_resort_out

        # Defensive fallback: malformed exc_info never raises out of formatException.
        for bad_ei in (None, (None, None, None), ("bad",), ("not-a-type", "boom", "not-a-tb")):
            assert isinstance(wrapped_uv_fmt.formatException(bad_ei), str)
    finally:
        uv_logger.removeHandler(uv_handler)
        for h in (custom_handler, override_handler, none_handler, timed_handler,
                  fake_pytest_1, fake_pytest_2):
            api_logger.removeHandler(h)
        tortoise_logger.removeHandler(none_handler)
        for h, prev_fmt in saved_formatters:
            h.setFormatter(prev_fmt)
        uv_logger.propagate = saved_uv_propagate
        api_logger.propagate = saved_api_propagate
        uv_logger.setLevel(saved_uv_level)
        api_logger.setLevel(saved_api_level)


def test_hosted_lifespan_disables_traceback_source_reads_on_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#16972: hosted _lifespan wires _disable_event_loop_traceback_source_reads at startup."""
    import contextlib
    import io

    import uvicorn.logging

    import tortoise.consent_token as consent_mod
    import tortoise.hosted_api as hapi

    class _StopAfterStartup(RuntimeError):
        pass

    @contextlib.asynccontextmanager
    async def _stop_mcp_lifespan(_app):
        raise _StopAfterStartup
        yield

    uv_logger = logging.getLogger("uvicorn.error")
    saved_formatters: list[tuple[logging.Handler, logging.Formatter | None]] = []
    seen_saved: set[int] = set()
    for lg in (
        logging.getLogger(),
        logging.getLogger("uvicorn"),
        uv_logger,
        logging.getLogger("uvicorn.access"),
        logging.getLogger("tortoise"),
        logging.getLogger("tortoise.api"),
    ):
        for h in lg.handlers:
            if id(h) not in seen_saved:
                seen_saved.add(id(h))
                saved_formatters.append((h, h.formatter))
    if isinstance(logging.lastResort, logging.Handler) and id(logging.lastResort) not in seen_saved:
        saved_formatters.append((logging.lastResort, logging.lastResort.formatter))

    probe_handler = logging.StreamHandler(io.StringIO())
    probe_handler.setFormatter(uvicorn.logging.DefaultFormatter("%(levelprefix)s %(message)s"))
    uv_logger.addHandler(probe_handler)
    try:
        monkeypatch.setattr(hapi, "_start_liveness", lambda _app: None)
        monkeypatch.setattr(consent_mod, "install_shared_consent_jti_store", lambda: None)
        monkeypatch.setattr(hapi, "mcp_http_app", SimpleNamespace(lifespan=_stop_mcp_lifespan))
        monkeypatch.delenv("SENTRY_DSN", raising=False)

        async def _enter_lifespan() -> None:
            async with hapi._lifespan(SimpleNamespace(state=SimpleNamespace())):
                pass

        with pytest.raises(_StopAfterStartup):
            asyncio.run(_enter_lifespan())

        assert getattr(probe_handler.formatter, "_tortoise_no_source_lines", False) is True
    finally:
        uv_logger.removeHandler(probe_handler)
        for h, prev_fmt in saved_formatters:
            h.setFormatter(prev_fmt)

    tree = ast.parse(Path(hapi.__file__).resolve().read_text(encoding="utf-8"))
    lifespan_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_lifespan"
    )
    calls = [
        node
        for node in ast.walk(lifespan_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_disable_event_loop_traceback_source_reads"
    ]
    assert len(calls) == 1, (
        "expected exactly one _disable_event_loop_traceback_source_reads() call in _lifespan"
    )
