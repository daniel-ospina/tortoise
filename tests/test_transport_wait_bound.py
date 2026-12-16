"""#3834 — the transport-level wait bound: ONE bound, a legible refusal, and the
retry signal shipped with it.

Owner ruling 2026-09-20 (issue #3834, comment 5752962331) re-homed the cold/busy
question from the removed ask route onto the TRANSPORT. This file pins the two
properties that ruling actually asks for:

* **one bound, at the transport** — not per-route. The REST routes are bounded
  by ``WaitBoundMiddleware``; MCP tool calls are bounded at the single MCP
  dispatch seam (``mcp.call_tool``), because FastMCP's Streamable-HTTP
  transport starts the SSE response BEFORE dispatching the tool, which makes
  the middleware inert for exactly that population (round-2 P1). Either way the
  bound applies across the surface with no per-tool edit;
* **a readable refusal on breach** — what happened, whether to retry, how long —
  and the retry signal (`Retry-After` / ``error.data.retry_after``) ships in the
  SAME unit, because a bound alone turns an invisible failure into a visible one
  with no recovery.

It also pins the thing most likely to be "tidied" by a later reader: the refusal
REUSES the two formats that already exist (the §6.1 ``{"detail"}`` +
``Retry-After`` shape the rest of this app speaks, and ``mcp_auth._jsonrpc_error``
— the primitive #3851 shipped the auth-plane ``Retry-After`` through). A new
parallel format is a failure of this test, not a refactor.

The cold half of the same ruling (edge ingress queue, readiness gate + client
retry) is a VERIFICATION, not a build — see
``test_cold_half_readiness_gate_holds_or_is_reported`` at the bottom.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from tortoise import hosted_api as ha
from tortoise import mcp_auth as ma
from tortoise.mcp_auth import ERR_TIMEOUT

# ── a minimal ASGI harness ────────────────────────────────────────────────
# The bound is a transport concern, so most cases are pinned against a tiny app
# rather than the 25k-line hosted app: a deterministic slow handler is the whole
# point, and routing the real app's auth/DB would test something else.


def _scope(path="/v1/thing", method="GET", headers=()):
    return {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in headers],
        "scheme": "https",
        "server": ("testserver", 443),
        "client": ("203.0.113.7", 51234),
        "root_path": "",
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


class _Recorder:
    """Collects the ASGI messages a middleware emits."""

    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    # helpers -------------------------------------------------------------
    @property
    def starts(self):
        return [m for m in self.messages if m["type"] == "http.response.start"]

    @property
    def status(self):
        return self.starts[0]["status"] if self.starts else None

    def headers(self):
        return {k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in (self.starts[0].get("headers") or [])} \
            if self.starts else {}

    @property
    def body(self):
        chunks = b"".join(m.get("body", b"") for m in self.messages
                          if m["type"] == "http.response.body")
        return chunks

    @property
    def json(self):
        return json.loads(self.body)


def _slow_app(delay: float, *, started=None, finished=None, status=200):
    """An ASGI app that takes ``delay`` seconds to answer.

    ``started`` / ``finished`` are optional mutable lists the app appends to, so
    a test can observe whether a breached handler was allowed to RUN TO
    COMPLETION rather than cancelled mid-flight.
    """
    async def app(scope, receive, send):
        if started is not None:
            started.append(True)
        await asyncio.sleep(delay)
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})
        if finished is not None:
            finished.append(True)

    return app


async def _drive(mw, scope, recorder=None):
    recorder = recorder or _Recorder()
    await mw(scope, _receive, recorder)
    return recorder


@pytest.fixture
def fast_bound(monkeypatch):
    """A bound small enough to breach in a test without a 10 s wall-clock wait.

    Patches the CANONICAL constant's single home (#3834 F7): both surfaces — the
    REST middleware in ``hosted_api`` and the MCP seam in ``mcp_server`` — read
    ``mcp_auth``'s attribute, so one patch reaches both. There is no second copy
    to forget.
    """
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    return 0.05


# ── the recorded value, and the one exemption ─────────────────────────────

def test_bound_and_retry_signal_are_the_recorded_values():
    """The number is the owner's (10 s under the 15 s client budget), and the
    advertised back-off GREW with the bound (#3834 F3) rather than inviting a
    re-entry into the abandoned work. The constants live in ``mcp_auth`` (#3834
    F7) — both surfaces read ONE home.
    """
    assert ma._TRANSPORT_WAIT_BOUND_S == 10.0
    assert ma._TRANSPORT_WAIT_RETRY_AFTER_S == 10
    # No second copy: hosted_api reads the SAME module, not an imported snapshot.
    assert ha._mcp_auth is ma


def test_retry_signal_is_never_shorter_than_the_bound():
    """#3834 F3: the retry signal must not invite overlap.

    Every breach is caused by work that EXCEEDED the bound, so an advertised
    delay shorter than the bound tells a compliant caller to re-enter the SAME
    slow operation while the abandoned attempt is still running. The SHIPPED
    pair is 10/10, which buys a FLOOR, not an elimination: a compliant caller
    cannot re-enter before the bound elapses, so overlap now requires work that
    outlives ``bound + retry_after`` (≈20 s) — and the measured tail still
    exceeds that (p99 22,476 ms, max 157,116 ms in the population recorded in
    ``mcp_auth.py``), so a retry can still land while the abandoned original
    runs. This record is for the PRE-FIX pair: at the pre-fix bound/retry = 10/2
    the steady-state concurrent copies of ONE logical operation were 5 (measured
    at 1/50 scale: refusals=5, dispatches_started=5, peak_concurrent=5), and for
    a non-idempotent tool the abandoned original can still commit AFTER the
    caller was told to retry — duplicate side effects. A prose caveat cannot
    discharge this: retry middleware acts on status/code/header, not on the
    body. Pinned so a future edit cannot quietly re-open the window — do NOT
    restore retry = 2.
    """
    assert ma._TRANSPORT_WAIT_RETRY_AFTER_S >= ma._TRANSPORT_WAIT_BOUND_S, (
        f"advertised back-off {ma._TRANSPORT_WAIT_RETRY_AFTER_S!r}s is shorter "
        f"than the {ma._TRANSPORT_WAIT_BOUND_S!r}s bound — a compliant retry "
        "re-enters the abandoned operation while it still runs")
    from tortoise import mcp_server as ms
    assert ms._mcp_auth is ma  # the MCP seam reads the same one source


def test_the_only_exemption_is_post_context_and_it_is_method_scoped():
    """The ruling exempts `POST /v1/context` because its fail-open ceiling is a
    recorded decision. `GET /v1/context` is a DIFFERENT handler with no such
    record, so exempting it would widen the ruling past its evidence."""
    assert frozenset({("POST", "/v1/context")}) == ha._TRANSPORT_WAIT_BOUND_EXEMPT
    assert ("GET", "/v1/context") not in ha._TRANSPORT_WAIT_BOUND_EXEMPT


def test_refusal_message_is_readable_and_digit_free():
    """What happened / whether to retry / how long — and no literal number, so
    the advertised delay has exactly one source (`_TRANSPORT_WAIT_RETRY_AFTER_S`)
    and the message stays true on a surface that carries no header."""
    msg = ma._TRANSPORT_WAIT_BOUND_MESSAGE
    assert not re.search(r"\d", msg), f"message carries a literal number: {msg!r}"
    lowered = msg.lower()
    assert "wait budget" in lowered          # what happened
    assert "retry" in lowered                # whether to retry
    assert "advertised delay" in lowered     # how long


# ── breach: the refusal, in the existing formats ──────────────────────────

@pytest.mark.asyncio
async def test_fast_request_is_untouched(fast_bound):
    mw = ha.WaitBoundMiddleware(_slow_app(0.0))
    rec = await _drive(mw, _scope())
    assert rec.status == 200
    assert rec.json == {"ok": True}


@pytest.mark.asyncio
async def test_handler_timeout_error_is_not_rewritten_as_a_wait_breach(fast_bound):
    """A handler that ITSELF raises ``TimeoutError`` must surface to the caller,
    not be converted into a 504 refusal.

    ``asyncio.TimeoutError`` IS builtin ``TimeoutError`` (3.11+), so the
    ``wait_for`` timeout branch is indistinguishable from the awaited dispatch
    raising unless it checks that the task actually finished. Pinned because the
    ``wait_for`` + ``shield`` primitive made the two collide (``asyncio.wait``
    did not propagate the child's exception through the deadline branch).
    """
    async def app(scope, receive, send):
        raise TimeoutError("handler's own deadline")

    mw = ha.WaitBoundMiddleware(app)
    with pytest.raises(TimeoutError, match="handler's own deadline"):
        await _drive(mw, _scope())


@pytest.mark.asyncio
async def test_breach_is_a_504_with_retry_after_and_a_readable_body(fast_bound):
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope())
    assert rec.status == 504
    assert rec.headers()["retry-after"] == str(ma._TRANSPORT_WAIT_RETRY_AFTER_S)
    # Reuses the §6.1 shape — NOT a parallel `{"error": {...}}` vocabulary.
    assert rec.json == {"detail": ma._TRANSPORT_WAIT_BOUND_MESSAGE}


@pytest.mark.asyncio
async def test_mcp_surface_gets_the_jsonrpc_refusal(fast_bound):
    """A `/mcp/…` request that stalls BEFORE its SSE response begins gets the
    #3851 JSON-RPC refusal shape (504 + `error.data.retry_after`).

    ⚠️ This does NOT mean the middleware bounds MCP tool calls — it cannot.
    For a real tool call the SDK has already started the SSE response, so the
    middleware's `response_started` branch lets it finish; that bound lives in
    `mcp_server._await_under_mcp_wait_bound` and is pinned by
    `test_mcp_http_sse_path_delivers_the_refusal`."""
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope("/mcp/", method="POST"))
    assert rec.status == 504
    assert rec.headers()["retry-after"] == str(ma._TRANSPORT_WAIT_RETRY_AFTER_S)
    body = rec.json
    assert body["jsonrpc"] == "2.0"
    assert body["error"]["code"] == ERR_TIMEOUT
    assert body["error"]["data"]["retry_after"] == ma._TRANSPORT_WAIT_RETRY_AFTER_S
    assert body["error"]["message"] == ma._TRANSPORT_WAIT_BOUND_MESSAGE


@pytest.mark.asyncio
async def test_mcp_prefix_is_boundary_exact(fast_bound):
    """`/mcpfoo` is a sibling route, never the MCP surface — the same boundary
    the path canonicalizer uses. It must get the REST refusal, not JSON-RPC."""
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope("/mcpfoo"))
    assert rec.status == 504
    assert set(rec.json) == {"detail"}


@pytest.mark.asyncio
async def test_refusal_carries_cors_headers(fast_bound):
    """The bound is OUTERMOST, so CORSMiddleware never sees its response. Without
    these a browser client reads the refusal as 'CORS blocked' and cannot read
    WHY it was made to wait — the exact illegibility this unit exists to fix
    (#1591 is the same position problem for 500s)."""
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope(headers=[("origin",
                                            "https://app.premiselabs.co")]))
    h = rec.headers()
    assert h["access-control-allow-origin"] == "https://app.premiselabs.co"
    assert h["access-control-allow-credentials"] == "true"
    assert "retry-after" in h["access-control-expose-headers"].lower()


@pytest.mark.asyncio
async def test_refusal_carries_security_headers(fast_bound):
    """The bound is OUTERMOST, so ``HSTSMiddleware`` and
    ``SecurityHeadersMiddleware`` never see its response. They document these
    headers as present on "every response" — a breach response must not be the
    one response missing them (code-review round 2)."""
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope())
    h = rec.headers()
    assert h["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["x-xss-protection"] == "1; mode=block"


@pytest.mark.asyncio
async def test_lifespan_scope_is_passed_through(fast_bound):
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    mw = ha.WaitBoundMiddleware(app)
    await mw({"type": "lifespan"}, _receive, _Recorder())
    assert seen == ["lifespan"]


# ── the exemption ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_post_context_is_exempt(fast_bound):
    mw = ha.WaitBoundMiddleware(_slow_app(0.2, status=200))
    rec = await _drive(mw, _scope("/v1/context", method="POST"))
    assert rec.status == 200, "POST /v1/context must keep its own fail-open path"


@pytest.mark.asyncio
async def test_get_context_is_bounded(fast_bound):
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope("/v1/context", method="GET"))
    assert rec.status == 504


@pytest.mark.asyncio
async def test_internal_cron_route_is_exempt(fast_bound):
    """#4939: `/v1/internal/` is a CLASS the #3834 ruling never reached, not a
    second instance of the `/v1/context` exemption. The ruling is about what a
    USER experiences; every route under this prefix is an operator/cron endpoint
    behind `_check_internal`, and its CRON callers publish their own patience
    (`registry-cron.sh` posts the sweep with `curl -m $SWEEP_TIMEOUT_S` — a
    default of 1500 s, bounded 60-1800 s by #10234; the operator runbook
    curls carry an explicit `--max-time` for the same reason). A user-patience
    bound bounds no user there — it only turns a 600 s batch job into a 10 s
    failure, which is how the DR sweep refused on every hourly run for 12 days
    while the archives aged.

    Driven through the REAL `/status` shape the DR driver depends on: if the
    sweep is refused, nothing backs up and the refusal is what the driver reads
    as `status=error`.
    """
    mw = ha.WaitBoundMiddleware(_slow_app(0.2, status=200))
    rec = await _drive(mw, _scope("/v1/internal/backups/sweep", method="POST"))
    assert rec.status == 200, "the DR sweep must reach its handler, not a 10 s refusal"


@pytest.mark.parametrize("path", [
    "/v1/internalfoo",      # a sibling that merely SHARES the letters
    "/v1/internal",         # the bare prefix: no trailing slash, and no such route
    "/v1/internalX/sweep",
    "/v2/internal/sweep",
])
@pytest.mark.asyncio
async def test_internal_exemption_prefix_is_boundary_exact(fast_bound, path):
    """The MCP arm's boundary test (`test_mcp_prefix_is_boundary_exact`),
    applied to this prefix: the exemption must not spread by spelling."""
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope(path, method="POST"))
    assert rec.status == 504, f"{path} must stay bounded"


def test_the_two_readings_stay_two_constants():
    """The exact-match SET is 'one handler whose OWN record exempts it' and the
    PREFIX is 'a class the ruling never reached'. Folding the prefix into the set
    would silently make the set's exactness test — and the reasoning it pins —
    meaningless, so they are asserted separately."""
    expected_exact = frozenset({("POST", "/v1/context")})
    assert expected_exact == ha._TRANSPORT_WAIT_BOUND_EXEMPT
    assert ha._TRANSPORT_WAIT_BOUND_EXEMPT_PREFIX == "/v1/internal/"


def test_no_internal_route_declares_a_body_parameter():
    """#4939 security: exempting the prefix removed the only cap on an
    UNAUTHENTICATED body read. FastAPI parses a declared `body:` parameter in
    `get_request_handler` BEFORE any dependency or handler body runs, so the
    whole body was buffered before `_check_internal` could reject the caller —
    and the 10 s transport bound used to truncate that read. There is no
    body-size middleware on the hosted app, no Fly edge timeout, and
    `hard_limit = 200`, so a declared body parameter on an internal route means
    an unauthenticated caller can hold connections and grow memory unbounded.

    The five routes that used to take one now call `_read_internal_json_body`
    AFTER the key check. This test is the guard against reintroducing one.
    """
    offenders = []
    for route in ha.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith(ha._TRANSPORT_WAIT_BOUND_EXEMPT_PREFIX):
            continue
        params = getattr(getattr(route, "dependant", None), "body_params", None) or []
        if params:
            offenders.append((path, [getattr(p, "name", "?") for p in params]))
    assert offenders == [], (
        "an internal route must read its body AFTER _check_internal via "
        f"_read_internal_json_body; found declared body params: {offenders}"
    )


async def _read_internal_body(headers, raw, *, required=False):
    """Drive `_read_internal_json_body` through a REAL Starlette `Request`."""
    pending = [{"type": "http.request", "body": raw, "more_body": False}]

    async def receive():
        return pending.pop(0) if pending else {
            "type": "http.request", "body": b"", "more_body": False}

    req = Request(_scope("/v1/internal/x", method="POST", headers=headers), receive)
    return await ha._read_internal_json_body(req, required=required)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,raw,required,expected", [
    # curl -d sends form-urlencoded unless told otherwise — the MIRROR-CHECK
    # shape that regressed. The body must parse anyway.
    ([("content-type", "application/x-www-form-urlencoded")],
     b'{"bucket": "mirror"}', False, {"bucket": "mirror"}),
    ([], b'{"bucket": "mirror"}', False, {"bucket": "mirror"}),
    ([("content-type", "application/json; charset=utf-8")], b'{"a": 1}', False, {"a": 1}),
    ([("content-type", "application/vnd.api+json")], b'{"a": 1}', False, {"a": 1}),
    # absent / empty body mirrors the signature it replaced
    ([("content-type", "application/json")], b"", False, {}),
    ([], b"   ", False, {}),
    ([("content-type", "application/json")], b"null", False, {}),
    # ... and the required signature's 422s
    ([], b"", True, 422),
    ([("content-type", "application/json")], b"null", True, 422),
    ([], b"{}", True, {}),
    # malformed / non-object stay loud, as FastAPI's were
    ([], b"{bad", False, 422),
    ([], b"[1,2]", False, 422),
    ([], b'"str"', False, 422),
    ([], b"grace_days=365", False, 422),
])
async def test_internal_body_parse_is_content_type_agnostic(headers, raw, required, expected):
    """#4939 regression guard. The FIRST version of the helper gated the read on
    `content-type.startswith("application/json")`, which is STRICTER than what
    FastAPI accepted. `curl -d '{"bucket": "<mirror>"}'` without an explicit
    Content-Type header was therefore read as an ABSENT body, and the runbook's
    MIRROR check silently verified the PRIMARY bucket and returned 200 — a loud
    422 turned into a confident false pass on a disaster-recovery step. The same
    gate silently discarded the purge's documented `grace_days` override.

    So: parse whatever body is present, and mirror ONLY the absent-body and
    null-body behaviour of the two signatures this helper replaced.
    """
    if expected == 422:
        with pytest.raises(StarletteHTTPException) as exc:
            await _read_internal_body(headers, raw, required=required)
        assert exc.value.status_code == 422
    else:
        assert await _read_internal_body(headers, raw, required=required) == expected


@pytest.mark.asyncio
async def test_internal_body_route_authenticates_before_reading_the_body():
    """The ORDERING the exemption made load-bearing, asserted by BEHAVIOUR
    rather than by reading the source. `receive` never delivers a complete
    body, so a route that parsed a `body:` parameter first (FastAPI's default,
    and what the five internal body routes used to do) would await forever and
    this test would time out. Authenticating first answers immediately and the
    capped read — which sits after `_check_internal` — is never reached.
    """
    pulls = []

    async def _never_completes():
        pulls.append(1)
        await asyncio.Event().wait()  # a client that never finishes its body

    for path in ("/v1/internal/backups/drill",
                 "/v1/internal/driver/heartbeat",
                 "/v1/internal/backups/re-baseline"):
        rec = _Recorder()
        scope = _scope(path, method="POST",
                       headers=[("content-type", "application/json")])
        await asyncio.wait_for(ha.app(scope, _never_completes, rec), timeout=10.0)
        # 503 when no internal key is configured (fail closed), 401 on a
        # mismatch — never a 422/400 from body parsing, which would prove the
        # body was read before the key check.
        assert rec.status in (401, 503), (
            f"{path} answered {rec.status}; an unauthenticated caller must be "
            "rejected WITHOUT its body being read"
        )


# ── the handler is left running, never cancelled ──────────────────────────

@pytest.mark.asyncio
async def test_breached_handler_runs_to_completion_and_its_late_reply_is_dropped(
        fast_bound):
    """Do NOT cancel. This module's own doctrine (#2988, #3718) is that
    cancelling the await stops the AWAITABLE, not the worker thread, while
    running every `finally:` the handler owns — and 14 handlers here close their
    SDK in a finally. A cancel would tear the projection down under work still
    using it. So the work finishes and the response it no longer owns is DROPPED
    (an ASGI send after response.end is a protocol violation)."""
    finished = []
    mw = ha.WaitBoundMiddleware(_slow_app(0.2, finished=finished))
    rec = await _drive(mw, _scope())
    assert rec.status == 504
    assert len(rec.starts) == 1, "the refusal is the only response start"

    for _ in range(100):
        if finished:
            break
        await asyncio.sleep(0.02)
    assert finished == [True], "the breached handler was cancelled, not abandoned"
    assert len(rec.starts) == 1, "the abandoned handler's late reply leaked out"


@pytest.mark.asyncio
async def test_cancellation_propagates_into_the_handler(monkeypatch):
    """A caller that goes away must reach the handler's OWN cancellation path.

    The middleware runs the handler in a CHILD task (it must, to substitute a
    refusal on breach). Naively awaiting that child under ``asyncio.wait`` sends
    the cancellation no further than the middleware, so a disconnected request
    keeps running unseen — on the app side that is #3129: a capture cancelled
    after its extraction never records the failed attempt, and the next
    same-session request replays it as a silent 0-turn success. The transport
    half of that contract is here: the handler must see ``CancelledError``.
    Cancelling (and awaiting) is correct on THIS path only; the breach path
    above still abandons on purpose.
    """
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 30.0)
    entered = asyncio.Event()
    saw_cancel: list = []

    async def app(scope, receive, send):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            saw_cancel.append(True)
            raise

    job = asyncio.ensure_future(_drive(ha.WaitBoundMiddleware(app), _scope()))
    await entered.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert saw_cancel == [True], (
        "the handler never saw the cancellation — the middleware consumed it, "
        "so app-side abandonment markers (#3129) would never run")


@pytest.mark.asyncio
async def test_cancellation_cleanup_error_propagates(monkeypatch):
    """A REAL error from the handler's cancellation cleanup must surface.

    The middleware suppresses only the child's CancelledError. A broader
    `suppress(BaseException)` would retrieve and discard a genuine cleanup
    failure, where the direct await this middleware replaced surfaced it — so
    the suppression's narrowness is load-bearing and is pinned here.
    """
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 30.0)
    entered = asyncio.Event()

    async def app(scope, receive, send):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup boom") from None

    job = asyncio.ensure_future(_drive(ha.WaitBoundMiddleware(app), _scope()))
    await entered.wait()
    job.cancel()
    with pytest.raises(RuntimeError, match="cleanup boom"):
        await job


@pytest.mark.asyncio
async def test_an_already_started_response_is_never_replaced(monkeypatch):
    """A response that has already begun streaming cannot be substituted — we
    let it finish rather than emit a second, contradictory status."""
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await asyncio.sleep(0.15)
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    rec = await _drive(ha.WaitBoundMiddleware(app), _scope())
    assert len(rec.starts) == 1
    assert rec.status == 200
    assert rec.json == {"ok": True}


# ── the breach is recorded, OFF the request path ──────────────────────────

#: How long the blocking-writer stand-in waits for the TEST's release before it
#: gives up. Only a BROKEN arm pays it — with the writer off the request path the
#: release arrives ~immediately after the refusal, so the wait never nears this.
#: A hard bound rather than an unbounded `wait()` keeps a mutant that puts the
#: writer back on the request path failing in seconds instead of hanging into the
#: leg's watchdog (`--timeout=300`), where the failure would be reported as an
#: INCOMPLETE leg with no attributable identity instead of as this test.
_WRITER_RELEASE_GRACE_S = 10.0


@pytest.mark.asyncio
async def test_breach_is_recorded_off_the_request_path(fast_bound, monkeypatch):
    """`_track_analytics_event` does a BLOCKING httpx POST. On the request path
    it would create the very latency this bound exists to cut, so it is
    dispatched fire-and-forget onto the EXISTING best-effort control-plane
    telemetry seam (`monitoring.control_plane_worker("telemetry")`, #3498 —
    daemon workers, bounded backlog), never the loop's shared default pool.

    ⛔ THE DISCRIMINATOR IS A HANDSHAKE, NOT A STOPWATCH (#14587). This arm used
    to assert `elapsed < 0.3` around a `time.sleep(0.4)` writer, and that
    wall-clock proxy graded the SAME property RED for two different causes. It
    reddened on a loaded CI leg while the property held: at `3a97d573`, test (f)
    reported `assert 1.112717223004438 < 0.3` — `the refusal waited on the
    analytics write (1.11s)` — on a refusal that still arrived ~4 s before the
    5 s handler it replaced. The 0.78 s of slack was the refusal path's OWN work
    (the breach counters, the read-stage snapshot, the warning line) plus
    scheduler jitter on a box running four xdist workers; none of it is the
    writer, and none of it is a defect.

    An absolute budget cannot separate "waited on the writer" from "the box was
    busy", so it is replaced by the question the property actually asks: **did
    the refusal return while the writer was still blocked?** The writer blocks
    on `release`, which ONLY this test sets — so with the writer off the request
    path the refusal must return with `seen` still EMPTY, whatever the load. If
    the writer is back on the request path (called inline, or awaited via
    `to_thread`/`future.result()`), the refusal cannot return until the grace
    expires, by which point it has appended: `seen == []` reds deterministically
    and not because a machine was slow.

    Load-immune by construction and STRICTLY stronger: the old arm could only
    notice a wait dominating a 0.3 s budget, this one notices ANY wait on the
    writer. It also costs nothing when it passes (the old arm paid a fixed
    0.4 s sleep on every run).
    """
    seen = []
    release = threading.Event()

    def _blocking_writer(org_id, event_name, properties):
        # Stand-in for the blocking POST — it does not complete until this test
        # says so, which is what makes "waited on it" observable without a clock.
        release.wait(_WRITER_RELEASE_GRACE_S)
        seen.append((org_id, event_name, properties))

    monkeypatch.setattr(ha, "_track_analytics_event", _blocking_writer)
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope("/v1/points", method="POST"))
    assert rec.status == 504
    assert seen == [], (
        "the refusal waited on the analytics write — the writer is on the "
        "request path")

    release.set()
    for _ in range(200):
        if seen:
            break
        await asyncio.sleep(0.02)
    assert len(seen) == 1
    org_id, event_name, props = seen[0]
    assert event_name == ha._TRANSPORT_WAIT_BOUND_EVENT
    assert props["path"] == "/v1/points"
    assert props["method"] == "POST"
    assert props["latency_ms"] >= 50
    assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS, (
        "prop keys would be silently stripped by the PII filter")
    assert org_id == "", "no org resolved at the transport layer yet"


# ── wiring on the real app ────────────────────────────────────────────────

def test_middleware_is_installed_outermost():
    """OUTERMOST so it covers the middleware stack itself (auth, rate limit) and
    so a short-circuiting middleware cannot escape the bound."""
    outer = ha.app.user_middleware[0].cls
    assert outer is ha.WaitBoundMiddleware


def test_real_app_liveness_route_is_unaffected():
    """The bound must not disturb the paths Fly probes. `/health` is in-memory
    and never gates on the DB, so it cannot approach the bound."""
    with TestClient(ha.app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["db"] is not None


def test_real_app_breach_refusal_is_the_same_shape(monkeypatch):
    """End-to-end through the real stack: a route that breaches returns the same
    §6.1 504 shape and carries the retry signal, CORS included."""
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)

    async def _slow_route(request):
        await asyncio.sleep(0.3)
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/slow", _slow_route)])
    app.add_middleware(ha.WaitBoundMiddleware)
    with TestClient(app) as client:
        r = client.get("/slow", headers={"Origin": "https://app.premiselabs.co"})
    assert r.status_code == 504
    assert r.headers["retry-after"] == str(ma._TRANSPORT_WAIT_RETRY_AFTER_S)
    assert r.headers["access-control-allow-origin"] == "https://app.premiselabs.co"
    assert r.json() == {"detail": ma._TRANSPORT_WAIT_BOUND_MESSAGE}


# ── the MCP surface: the bound is enforced at the DISPATCH ────────────────
# Round-2 P1: the ASGI middleware is INERT for MCP tool calls. FastMCP runs
# Streamable-HTTP in SSE mode and starts the EventSourceResponse BEFORE
# dispatching the tool, so `http.response.start` is already on the wire when
# the deadline fires and the middleware can only let the request finish. These
# tests drive the REAL MCP dispatch — in process and through the mounted SSE
# transport — and are RED for a middleware-only bound (the P1's exact
# failure mode: a bound that reports success while bounding nothing).

_MCP_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}


def _parse_sse(text: str):
    """Parse an MCP Streamable-HTTP body that may be SSE-framed."""
    if text.startswith("event:") or "\ndata: " in text:
        for line in text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[len("data: "):])
        return None
    return json.loads(text)


#: Pre-SSE cost handed to the two ONE-DEADLINE tests (the pair that mounts the
#: real middleware over the MCP sub-app). Shared, not inlined, so the pair's
#: ``pre`` cannot drift and so each test's ``bound`` can be read against it: the
#: STARTUP headroom those tests run on is ``bound - _PRE_SSE_COST_S``, and it
#: must exceed the app's entry-to-``response.start`` latency by a wide margin or
#: the MIDDLEWARE's deadline fires first and the caller gets its 504 instead of
#: the seam's 200 SSE refusal. Measured under load (2026-09-30, load ~54): that
#: latency is p50 11 ms / p90 24 ms / p99 80 ms / **max 260 ms**, so the old
#: 0.3 s bound with a 0.2 s pre-SSE cost left only a 0.1 s window — inside the
#: tail, hence the intermittent ``assert 504 == 200`` (#4883).
#:
#: Live pair: ``bound = 1.5`` (window 1.0 s), ``tool = 1.5`` — a 10x headroom.
#: It is deliberately NOT wider, and the reason is measured: these tests'
#: tolerances are ABSOLUTE (``elapsed <= bound + 0.15``) while post-refusal
#: drift grows with the window. Standalone the drift is small (<= 50 ms over 25
#: probe runs at this pair; <= 13 ms at a 2.5 s window) but in SUITE context on a
#: contended host it is not: this same pair at a 2.5 s window produced drifts of
#: 202-384 ms — ABOVE the 150 ms slack, failing 3 runs in 5. A wider window
#: therefore buys headroom by spending the very slack that absorbs the drift.
#: Residual, stated rather than hidden: on this box (load > 60, 61 pi
#: processes) one in-suite stall exceeded even the 1.0 s headroom and produced
#: the MIDDLEWARE's 504. A dedicated CI runner is not contended that way, and
#: the pre-fix threshold there was 0.1 s. If more headroom is ever needed, scale
#: the tolerance with the window AT THE SAME TIME, keeping the regression margin
#: (``pre``) well above it.
#: ``pre`` is also NOT free to shrink: the sibling test's regression floor is
#: ``0.75 * bound``, so ``pre / bound`` must stay above 1/4 or a seam-local
#: interval would satisfy it and the test would stop discriminating. Both tests
#: ENFORCE a MARGIN over that knife edge (each asserts the cost it PAID is
#: ``>= 0.30 * bound``), keyed to ``bound`` rather than to this constant so the
#: check cannot shrink with the value it polices.
#: COVERAGE NOTE: widening the window also ends this file's INCIDENTAL proximity
#: to the seam's ``remaining = max(0.0, ...)`` clamp — ``remaining`` is now
#: ~1.0 s and never ≤ 0 here. The clamp's flag-UNSET half (production-reachable
#: when the SSE starts inside the window) is therefore covered by no test in
#: this file. That is a pre-existing gap this change does not close; it is
#: recorded so the widening does not hide the loss of that accidental exercise.
_PRE_SSE_COST_S = 0.5


@contextlib.contextmanager
def _slow_tool(seconds: float):
    """Register a slow test tool on the shared mcp instance; remove after.

    Yields a list the tool appends to on completion, so a test can prove the
    breached dispatch was ABANDONED (ran to completion) rather than cancelled.
    """
    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server as ms

    finished: list = []

    async def _bound_slow() -> dict:
        await asyncio.sleep(seconds)
        finished.append(True)
        return {"ok": True}

    ms.mcp.add_tool(FunctionTool.from_function(
        _bound_slow, name="_bound_slow", description="wait-bound test: slow"))
    try:
        yield finished
    finally:
        try:  # noqa: SIM105
            ms.mcp.local_provider.remove_tool("_bound_slow")
        except Exception:
            pass
        # A TestClient's loop closes with the abandoned task still pending;
        # drop the leftover reference so it cannot bleed into a later test.
        ms._pending_mcp_wait_bound.clear()


@pytest.fixture
def mcp_slow_tool():
    with _slow_tool(0.3) as finished:
        yield finished


@pytest.fixture
def mcp_slow_tool_deadline():
    """A tool that OUTLIVES the seam's remaining deadline at a bound wide
    enough to absorb the app-startup tail (see ``_PRE_SSE_COST_S``).

    Only as long as that requires: the seam ABANDONS the task rather than
    cancelling it, so a tool that sleeps past the refusal is still pending when
    ``TestClient``'s loop closes. That is not inert — the abandoned dispatch
    holds ``monitoring.workload_enter()`` (``mcp_server``'s
    ``_hold_mcp_dispatch_after_request``) until its done callback fires at loop
    shutdown — so keep the sleep as short as the deadline requires. Margin =
    ``tool - (bound - pre)`` = 0.5 s plus whatever startup consumed, and it
    GROWS with startup (a slow start shortens the remaining deadline).
    """
    with _slow_tool(1.5) as finished:
        yield finished


@pytest.mark.asyncio
async def test_mcp_dispatch_is_bounded_with_the_shipped_refusal(
        fast_bound, mcp_slow_tool, monkeypatch):
    """The MCP dispatch itself is bounded — this is the function that fires for
    the measured `mcp_tool_call` population. The refusal carries the SHIPPED
    message and the advertised delay (no second vocabulary)."""
    from tortoise import mcp_server as ms

    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: None)
    result = await ms.mcp.call_tool("_bound_slow")
    assert result.is_error is True
    assert result.meta == {ms._WAIT_BOUND_META_KEY: True}
    payload = result.structured_content["error"]
    assert payload["code"] == ERR_TIMEOUT
    assert payload["message"] == ma._TRANSPORT_WAIT_BOUND_MESSAGE
    assert payload["data"]["retry_after"] == ma._TRANSPORT_WAIT_RETRY_AFTER_S
    # Abandoned, never cancelled: the handler runs to completion.
    for _ in range(100):
        if mcp_slow_tool:
            break
        await asyncio.sleep(0.02)
    assert mcp_slow_tool == [True], "the breached dispatch was cancelled, not abandoned"


def test_mcp_http_sse_path_delivers_the_refusal(
        fast_bound, mcp_slow_tool, monkeypatch):
    """END-TO-END through the real mounted Streamable-HTTP app in its default
    SSE mode — the mode in which the middleware is inert. A tool call past the
    bound comes back as a legible refusal carrying the retry signal, not as a
    late success. This is the test the P1 says was missing."""
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_server as ms

    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: None)
    app = ms.create_http_app(auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    with TestClient(parent) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "_bound_slow", "arguments": {}}})
    assert r.status_code == 200, r.text
    body = _parse_sse(r.text)
    assert body is not None, r.text
    payload = body["result"]
    assert payload["isError"] is True, (
        "the MCP call returned a success — the bound did not fire on the SSE "
        "path, which is the round-2 P1")
    assert payload["_meta"][ms._WAIT_BOUND_META_KEY] is True
    err = payload["structuredContent"]["error"]
    assert err["code"] == ERR_TIMEOUT
    assert err["message"] == ma._TRANSPORT_WAIT_BOUND_MESSAGE
    assert err["data"]["retry_after"] == ma._TRANSPORT_WAIT_RETRY_AFTER_S


def test_mcp_sse_wire_refusal_is_recognised_by_the_verdict_contract(
        fast_bound, mcp_slow_tool, monkeypatch):
    """#8590 P1: the REAL SSE frame — not a hand-built one — is the shape the
    verdict contract must recognise.

    The SSE `data:` payload is a JSON-RPC RESPONSE, so the refusal mapping lives
    at `result.structuredContent.error`, one level down. A detector that probes
    only the TOP level reads this frame as "not a refusal" and hands it to the
    caller's own assertion — a false red on a machine-load event, which is the
    rule-1 violation #5049 exists to remove. Pinning it here, against the frame
    the product actually emits, is what stops the contract's fixtures from
    certifying an unemitted shape.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tests._verdict import is_transport_wait_bound_refusal, require_answered
    from tortoise import mcp_server as ms

    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: None)
    app = ms.create_http_app(auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    with TestClient(parent) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "_bound_slow", "arguments": {}}})
    assert r.status_code == 200, r.text
    body = _parse_sse(r.text)
    # The frame is JSON-RPC-framed — the property the detector must descend into.
    assert body["result"]["isError"] is True, r.text
    assert "error" not in body and "structuredContent" not in body, r.text
    assert is_transport_wait_bound_refusal(r) is True, r.text
    with pytest.raises(pytest.skip.Exception):
        require_answered(r, what="MCP SSE tool call answered")


def test_mcp_seam_spends_the_transport_deadline_not_a_fresh_one(
        mcp_slow_tool_deadline, monkeypatch):
    """#3834 F1: ONE deadline, not two.

    The middleware's deadline is abandoned the moment ``http.response.start``
    is on the wire (the SSE refusal can no longer be substituted), and the MCP
    seam used to start its OWN fresh bound at that point — so every pre-SSE cost
    (org resolution, rate limit, routing) went uncounted and the caller-visible
    wait was the SUM. Measured with the real layering (pre-SSE 0.2 s, bound
    0.3 s, tool 0.3 s) the total was 0.522 s for an advertised 0.3 s; a 6 s org
    resolution plus an 11 s tool would exceed the 15 s client budget with NO
    legible refusal — the exact failure this unit exists to eliminate.

    This mounts the REAL parent app (``WaitBoundMiddleware`` included) over the
    MCP sub-app and injects a pre-SSE cost (``_PRE_SSE_COST_S`` — 0.2 s in the
    measurement above), then asserts the caller only waits the bound (+ε). The sibling SSE test mounts the MCP app with NO parent
    middleware, which is precisely why it could not see this.

    ⚠️ The live constants are LARGER than the measurement above (bound 1.5 s,
    pre-SSE ``_PRE_SSE_COST_S`` = 0.5 s, tool 1.5 s) and that is load-bearing,
    not cosmetic. This test can only observe the SEAM if ``http.response.start``
    reaches the wire BEFORE the middleware's deadline, so the app's
    entry-to-``response.start`` latency has to fit inside ``bound - pre-SSE``.
    At 0.3 / 0.2 that window was 0.1 s while the measured startup tail reaches
    260 ms, so a loaded runner intermittently produced the MIDDLEWARE's 504 and
    failed ``assert 504 == 200`` — the flake that reddened main (#4883). The
    window is now 1.0 s — 10x the old one, and ~4x the largest startup tail
    measured — and it is deliberately not wider; see ``_PRE_SSE_COST_S`` for the
    measured reason (drift grows with the window against an absolute slack).
    Only the clock the property is observed on is wider.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_server as ms

    # Wide enough that the middleware deadline cannot win the race with the
    # app's own startup — see the docstring and ``_PRE_SSE_COST_S``.
    bound = 1.5
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", bound)
    monkeypatch.setattr(ha, "_track_analytics_event", lambda *a, **k: None)

    mcp_app = ms.create_http_app(auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    pre_sse_paid_s: list[float] = []

    class _PreSseCost:
        """A realistic pre-SSE cost (org resolution / rate limit / routing)."""

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                _t0 = time.perf_counter()
                await asyncio.sleep(_PRE_SSE_COST_S)
                # Record the interval ACTUALLY paid, not merely that the cost was
                # entered: both tests' discriminating power rests on the
                # MAGNITUDE of this cost.
                pre_sse_paid_s.append(time.perf_counter() - _t0)
            await self.app(scope, receive, send)

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    parent.add_middleware(_PreSseCost)
    # Registered LAST → OUTERMOST, so it wraps _PreSseCost (add_middleware
    # inserts at index 0).
    parent.add_middleware(ha.WaitBoundMiddleware)
    try:
        with TestClient(parent) as client:
            t0 = time.perf_counter()
            # `/mcp/` (trailing slash) on purpose: posting `/mcp` makes Starlette
            # answer 307 → `/mcp/`, and the followed redirect would run this
            # pre-SSE cost TWICE — measuring the redirect, not the deadline.
            r = client.post("/mcp/", headers=_MCP_HEADERS, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "_bound_slow", "arguments": {}}})
            elapsed = time.perf_counter() - t0
    finally:
        ms._pending_mcp_wait_bound.clear()

    assert r.status_code == 200, r.text
    body = _parse_sse(r.text)
    assert body is not None, r.text
    # The RIG must have run before its verdict means anything: with no pre-SSE
    # cost the seam's remaining deadline equals the WHOLE bound, so the upper
    # bound below is satisfied by construction and would stay green even if the
    # seam regressed to a fresh deadline. Exactly once — `/mcp/` avoids the 307
    # that would route through this cost twice.
    # The rig must have run AND paid, and the floor must clear the KNIFE EDGE:
    # it is keyed to ``bound`` — which the test sets independently — never to
    # ``_PRE_SSE_COST_S`` (a threshold derived from the guarded constant shrinks
    # with it and goes green, re-creating the vacuity this guard exists to
    # close), and it sits ABOVE 1/4 of the bound because at exactly 1/4 the
    # sibling's ``0.75 * bound`` floor is satisfied by a seam-local interval and
    # would stop discriminating.
    # Exactly once: `/mcp/` avoids the 307 that would route through it twice.
    assert len(pre_sse_paid_s) == 1 and pre_sse_paid_s[0] >= 0.30 * bound, (
        f"the injected pre-SSE cost ran {len(pre_sse_paid_s)} time(s) for "
        f"{pre_sse_paid_s} s — it must run EXACTLY once and pay at least "
        f"{0.30 * bound:.3f} s, or the seam's remaining deadline approaches the "
        "whole bound and the bounds below stop discriminating")
    assert body["result"]["isError"] is True, (
        "the tool returned success — the seam did not spend the transport's "
        "remaining deadline")
    assert elapsed <= bound + 0.15, (
        f"caller-visible wait {elapsed:.3f}s exceeded the {bound}s bound+ε — "
        "pre-SSE cost is being added to a FRESH MCP deadline (two deadlines)")
    # TWO-sided on purpose. "Too late" (a fresh deadline) and "too early" (a
    # `remaining` collapsed to ~0, i.e. every call refused the moment it
    # arrives) are different defects, and the upper bound alone cannot see the
    # second. Drift only INFLATES the wait, so this side cannot flake.
    # REACH, stated rather than assumed: this floor separates the collapsed case
    # while startup + drift stays under `bound - 0.15 - _PRE_SSE_COST_S` (0.85 s
    # at the live constants). Above that band a collapsed-`remaining` seam would
    # pass here, and the sibling test's floor does NOT cover it — its threshold
    # (`0.75 * bound`) is LOWER than this one, so it goes blind earlier.
    assert elapsed >= bound - 0.15, (
        f"caller-visible wait {elapsed:.3f}s is BELOW the {bound}s bound — the "
        "seam refused on a collapsed remaining deadline instead of spending "
        "the transport's")


def test_mcp_breach_reports_the_caller_visible_interval(
        mcp_slow_tool_deadline, monkeypatch):
    """#3834 F-1: the MCP arm's breach event must report the SAME interval the
    REST arm reports — the CALLER-VISIBLE wait — not this seam's own entry.

    The seam spends only the transport's REMAINING deadline, so a ``t0``-based
    interval under-reports by the entire pre-SSE cost (org resolution, rate
    limit, routing). Measured on the pre-fix head with the real layering at
    bound 0.3 s and pre-SSE 0.2 s: the caller waited ~0.3 s while the event said
    ~0.09 s. A consumer thresholding ``latency_ms >= 10000`` counted ZERO MCP
    breaches on the very surface the bound was justified by.

    ⚠️ As in the sibling one-deadline test, the live constants are larger than
    that measurement (bound 1.5 s, pre-SSE 0.5 s, tool 1.5 s) so the app's
    startup cannot lose the race with the middleware's deadline and mask the
    seam (#4883). ``pre / bound`` is kept at 1/3 so the ``0.75 * bound`` floor
    below still separates the two quantities
    it exists to separate: the seam-local interval (1.0 s here) stays BELOW the
    floor (1.125 s) while the caller-visible one (1.5 s) clears it by 375 ms.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_server as ms

    bound = 1.5
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", bound)
    seen: list = []
    pre_sse_paid_s: list[float] = []
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: seen.append((ev, props)))

    mcp_app = ms.create_http_app(auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    class _PreSseCost:
        """A realistic pre-SSE cost (org resolution / rate limit / routing)."""

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                _t0 = time.perf_counter()
                await asyncio.sleep(_PRE_SSE_COST_S)
                # The interval ACTUALLY paid — see the sibling test's note.
                pre_sse_paid_s.append(time.perf_counter() - _t0)
            await self.app(scope, receive, send)

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    parent.add_middleware(_PreSseCost)
    parent.add_middleware(ha.WaitBoundMiddleware)
    try:
        with TestClient(parent) as client:
            t0 = time.perf_counter()
            r = client.post("/mcp/", headers=_MCP_HEADERS, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "_bound_slow", "arguments": {}}})
            elapsed = time.perf_counter() - t0
        for _ in range(250):
            if seen:
                break
            time.sleep(0.02)
    finally:
        ms._pending_mcp_wait_bound.clear()

    assert r.status_code == 200, r.text
    # Same independent-keyed floor, with the same margin over the 1/4 knife
    # edge, as the sibling test above (see its note).
    assert len(pre_sse_paid_s) == 1 and pre_sse_paid_s[0] >= 0.30 * bound, (
        f"the injected pre-SSE cost ran {len(pre_sse_paid_s)} time(s) for "
        f"{pre_sse_paid_s} s — it must run EXACTLY once and pay at least "
        f"{0.30 * bound:.3f} s, else the seam-local and caller-visible intervals "
        "coincide and the floor below passes vacuously")
    breach = [p for e, p in seen if e == ha._TRANSPORT_WAIT_BOUND_EVENT]
    assert len(breach) == 1, breach
    emitted = breach[0]["latency_ms"]
    # The seam-local interval is ~remaining == ``bound - pre-SSE`` (1.0 s at the
    # live constants); the caller-visible one is ~``bound`` (1.5 s). A
    # regression back to the seam's ``t0`` lands well under the 0.75 * bound
    # floor (1.125 s), while the caller-visible value clears it by 375 ms.
    assert emitted >= 0.75 * bound * 1000, (
        f"the MCP breach reported {emitted} ms for a caller-visible wait of "
        f"{elapsed * 1000:.0f} ms — that is the seam-local interval, not the "
        "interval the bound governs")
    assert abs(emitted - elapsed * 1000) < 150, (
        f"emitted {emitted} ms vs caller-visible {elapsed * 1000:.0f} ms — the "
        "two arms are measuring different intervals")


def test_mcp_breach_is_recorded_exactly_once_on_the_composed_path(
        mcp_slow_tool, monkeypatch):
    """#3834 F-2: ONE logical breach must produce ONE
    ``transport_wait_bound_exceeded`` — and no false ``status=timeout``.

    When the pre-SSE cost ALONE exceeds the bound the middleware refuses (its
    SSE response never starts) and emits; the ABANDONED MCP app then reaches the
    dispatch, where the transport's remaining deadline has collapsed to 0, so
    the seam used to emit a SECOND event plus an ``mcp_tool_call{status:
    "timeout"}`` for a dispatch it never waited on. Reproduced on the pre-fix
    head: one ``tools/call`` → two breach rows + one false timeout row.

    The seam reads the middleware's ``scope["state"]["_wait_bound_refused"]``
    flag, so this test also proves the shared dict crosses Starlette's ``Mount``
    boundary (the F1 test proves the same for ``_wait_bound_t0``). The portal is
    kept alive after the 504 so the abandoned inner task can reach the seam, as
    it would on a real server.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_server as ms

    bound = 0.3
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", bound)
    seen: list = []
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: seen.append((ev, props)))

    mcp_app = ms.create_http_app(auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    class _PreSseCost:
        """Pre-SSE cost alone exceeds the bound → the middleware refuses."""

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                await asyncio.sleep(0.4)
            await self.app(scope, receive, send)

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    parent.add_middleware(_PreSseCost)
    parent.add_middleware(ha.WaitBoundMiddleware)
    try:
        with TestClient(parent) as client:
            r = client.post("/mcp/", headers=_MCP_HEADERS, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "_bound_slow", "arguments": {}}})
            # Keep the portal (and the request loop) alive: the middleware has
            # already answered 504, but the abandoned dispatch keeps running.
            time.sleep(1.5)
        for _ in range(250):
            if seen:
                break
            time.sleep(0.02)
        time.sleep(0.3)
    finally:
        ms._pending_mcp_wait_bound.clear()

    assert r.status_code == 504, r.text
    breach = [p for e, p in seen if e == ha._TRANSPORT_WAIT_BOUND_EVENT]
    assert len(breach) == 1, (
        f"one request recorded {len(breach)} breach events — the seam emitted "
        f"a second one for a refusal the transport already delivered: {breach}")
    # The surviving event is the MIDDLEWARE's (it answered the caller): no
    # ``tool_name``. Its path is the canonical route class (#13173), which /mcp/
    # normalises to so breach and outcome rows join consistently.
    assert "tool_name" not in breach[0], breach
    assert breach[0]["path"] == "/mcp", breach
    timeouts = [p for e, p in seen
                if e == "mcp_tool_call" and p.get("status") == "timeout"]
    assert timeouts == [], (
        "a dispatch the transport had already refused was recorded as a "
        f"timeout: {timeouts}")


@pytest.mark.asyncio
async def test_mcp_wait_bound_fast_path_overhead_is_bounded(monkeypatch):
    """#3834 F2 guard: the seam wraps EVERY tool call, so its fast-path cost
    must stay small.

    WHAT THIS COVERS: the seam's TYPICAL (median) incremental dispatch cost,
    sampled INTERLEAVED against the unwrapped ``_original_call_tool`` on the
    same tool, so host-load drift lands on both arms instead of masquerading as
    seam cost. The cost is the per-call ``ensure_future`` task indirection —
    ABANDON-don't-cancel requires owning the task — measured at p50 ≈ +0.48 ms.
    It is NOT a guard on the waiter: ``wait_for(shield)`` and ``asyncio.wait``
    are cost-neutral (198 µs vs 199 µs p50, same 53.8 µs floor).

    WHAT THIS DOES **NOT** COVER — renamed and re-scoped by #3678. The absolute
    ``p95 < 5ms`` gate that used to sit at
    ``tests/test_mcp_telemetry.py::TestOverhead::test_p95_under_5ms`` is GONE:
    it was not reproducible on a shared host (at load ~150 here the raw
    UNWRAPPED baseline ALONE is 7.6–16.5 ms p95, and the gate read 20–32 ms even
    on unmodified ``origin/main``), so it could not tell a telemetry regression
    from a busy box. ``TestOverhead`` now asserts the WRAPPER-only quantity
    against THIS seam as the baseline — zero added event-loop hops
    (deterministic) plus a median delta of ``mcp.call_tool`` minus
    ``_await_under_mcp_wait_bound``. This guard is the other pair: wrapped vs
    UNWRAPPED ``_original_call_tool``, i.e. the seam PLUS the wrapper — a
    different statistic against a different baseline that contains a different
    cost. Neither substitutes for the other, and this one neither re-derives
    nor substitutes for the seam's own budget. Median, not mean and not p95: a
    single scheduler spike must not decide the verdict on a shared box.
    """
    import statistics

    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server as ms

    def _bound_fast() -> dict:
        return {"ok": True}

    ms.mcp.add_tool(FunctionTool.from_function(
        _bound_fast, name="_bound_fast", description="wait-bound test: fast"))
    monkeypatch.setattr(ha, "_track_analytics_event", lambda *a, **k: None)
    # No-op the telemetry emitter so the delta is the SEAM's cost alone —
    # ``_wrapped_call_tool`` emits one event per call and that is not the seam.
    monkeypatch.setattr(ms, "_emit_mcp_tool_call_telemetry",
                        lambda *a, **k: None)
    try:
        # Interleaved, so load drift hits BOTH arms rather than the second only.
        wrapped: list[float] = []
        raw: list[float] = []
        for _ in range(80):
            t = time.perf_counter()
            await ms.mcp.call_tool("_bound_fast")
            wrapped.append((time.perf_counter() - t) * 1000.0)
            t = time.perf_counter()
            await ms._original_call_tool("_bound_fast")
            raw.append((time.perf_counter() - t) * 1000.0)
        wrapped.sort()
        raw.sort()
        w_med, r_med = statistics.median(wrapped), statistics.median(raw)
        w_p95 = wrapped[int(len(wrapped) * 0.95) - 1]
        r_p95 = raw[int(len(raw) * 0.95) - 1]
        delta = w_med - r_med
        # 1.5 ms bounds the seam's TYPICAL cost (measured p50 ≈ +0.48 ms); the
        # absolute p95 gate above is a different quantity and is deliberately
        # not asserted here (see the docstring). The p95 delta is REPORTED in
        # the failure message for diagnosis, never asserted: on a shared box it
        # is load-dominated (measured +1.0 to +7.3 ms across two runs at load
        # ~150) and would flake.
        assert delta < 1.5, (
            f"the wait-bound seam added {delta:.3f} ms per fast call (median "
            f"wrapped {w_med:.3f} ms, raw {r_med:.3f} ms; p95 delta "
            f"{w_p95 - r_p95:+.3f} ms) — the seam's typical cost grew from the "
            "measured p50 ≈ +0.48 ms (the per-call ``ensure_future`` owns the "
            "task ABANDON-don't-cancel needs)")
    finally:
        try:  # noqa: SIM105
            ms.mcp.local_provider.remove_tool("_bound_fast")
        except Exception:
            pass


@pytest.mark.asyncio
async def test_mcp_breach_emit_imports_hosted_api_off_the_event_loop(
        fast_bound, mcp_slow_tool):
    """#3834 G1: the breach path must not import ``hosted_api`` on the loop.

    ``hosted_api`` imports ``mcp_server`` at module scope, so the MCP seam can
    only reach the shared breach writer through a lazy import — and that import
    builds the whole hosted FastAPI app. DONE ON THE LOOP (as it was), it froze
    the loop and delivered the refusal seconds after the bound: in a fresh
    process against a 0.05 s bound the refusal returned after ~2–4 s with an
    event-loop heartbeat gap of the same span.

    This pin fails on the PROPERTY, not on a proxy. ``hosted_api`` is removed
    from ``sys.modules`` AND from the ``tortoise`` package attribute, so
    ``from tortoise import hosted_api`` CANNOT resolve as a dict lookup, and a
    ``sys.meta_path`` finder records the thread whenever the name is ACTUALLY
    imported (``exec_module``), supplying a stub module that carries only the
    writer. A regression that re-imports on the loop executes the finder on the
    MAIN thread first and this assertion goes red. An earlier version inserted
    the fake into ``sys.modules``, which turned the on-loop import into a dict
    lookup and made the pin unable to fail on the property it names (#3834
    re-review H1).
    """
    import contextlib
    import importlib.abc
    import importlib.util
    import sys
    import threading
    import types

    import tortoise
    from tortoise import mcp_server as ms

    recorded: list = []

    def _record(org_id, route_path, method, latency_ms, *, tool_name=None):
        pass

    class _StubLoader(importlib.abc.Loader):
        def create_module(self, spec):
            return types.ModuleType(spec.name)

        def exec_module(self, module):
            # Recorded at the moment the REAL import would have run, so the
            # thread here is the thread that pays the import cost.
            recorded.append(threading.current_thread())
            module._emit_wait_bound_breach = _record

    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname != "tortoise.hosted_api":
                return None
            return importlib.util.spec_from_loader(fullname, _StubLoader())

    saved_mod = sys.modules.pop("tortoise.hosted_api", None)
    had_attr = hasattr(tortoise, "hosted_api")
    saved_attr = getattr(tortoise, "hosted_api", None)
    if had_attr:
        delattr(tortoise, "hosted_api")
    finder = _Finder()
    sys.meta_path.insert(0, finder)
    try:
        result = await ms.mcp.call_tool("_bound_slow")
        assert result.is_error is True
        for _ in range(200):
            if recorded:
                break
            await asyncio.sleep(0.02)
    finally:
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(finder)
        sys.modules.pop("tortoise.hosted_api", None)
        if saved_mod is not None:
            sys.modules["tortoise.hosted_api"] = saved_mod
        if had_attr:
            tortoise.hosted_api = saved_attr
        elif hasattr(tortoise, "hosted_api"):
            delattr(tortoise, "hosted_api")
    assert recorded, (
        "hosted_api was never actually imported — the shared writer was not "
        "reached, so this pin measured nothing")
    assert recorded[0] is not threading.main_thread(), (
        "hosted_api's import ran ON the event loop (thread "
        f"{recorded[0]!r}) — that is the G1 freeze, which delivers the "
        "refusal seconds late")


@pytest.mark.asyncio
async def test_mcp_abandonment_holds_the_2850_workload_gauge(
        fast_bound, mcp_slow_tool, monkeypatch):
    """#2850 invariant on the MCP seam. Round 1 moved InFlightMiddleware inside
    WaitBoundMiddleware so an abandoned REST handler keeps the gauge non-idle
    until it genuinely finishes. That ordering does NOT cover this seam: the
    abandoned dispatch is a task created inside the MCP app, while the HTTP POST
    the gauge wraps ends as soon as the SSE refusal is written. Without an
    explicit hold, workload_is_idle() reads True while the abandoned tail
    (p99 22.5 s) still runs — the exact #2850 self-kill mis-read, on the
    population this unit measures."""
    from tortoise import mcp_server as ms
    from tortoise import monitoring

    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: None)
    baseline = monitoring.workload_in_flight()
    result = await ms.mcp.call_tool("_bound_slow")
    assert result.meta == {ms._WAIT_BOUND_META_KEY: True}
    assert monitoring.workload_in_flight() > baseline, (
        "the abandoned MCP dispatch released the gauge — the #2850 self-kill "
        "predicate reads idle while it still runs")
    for _ in range(100):
        if mcp_slow_tool:
            break
        await asyncio.sleep(0.02)
    assert mcp_slow_tool == [True]
    for _ in range(100):
        if monitoring.workload_in_flight() == baseline:
            break
        await asyncio.sleep(0.02)
    assert monitoring.workload_in_flight() == baseline, (
        "the gauge leaked after the abandoned dispatch finished")


@pytest.mark.asyncio
async def test_mcp_cancellation_propagates_into_the_tool(monkeypatch):
    """The MCP seam's CANCELLATION path cancels the dispatch and awaits it.

    Same contract as the REST half (``test_cancellation_propagates_into_the_
    handler``) but for the seam that has its own bookkeeping: a regression that
    reverted the MCP branch to abandon-on-cancel would leave a cancelled
    dispatch running and untracked, and no other test would see it.
    """
    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server as ms

    started = asyncio.Event()
    saw_cancel: list = []

    async def _bound_cancel_probe() -> dict:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            saw_cancel.append(True)
            raise
        return {"ok": True}

    ms.mcp.add_tool(FunctionTool.from_function(
        _bound_cancel_probe, name="_bound_cancel",
        description="wait-bound test: cancellation probe"))
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 30.0)
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda *a, **k: None)
    events: list = []
    monkeypatch.setattr(
        ms, "_emit_mcp_tool_call_telemetry",
        # #3675: mirrors the emitter's arity (`result_count` included). An
        # exact-5-arg stub raised TypeError INSIDE the wrapper's own
        # `except Exception` guard, so the event silently vanished and this
        # test failed on an empty list instead of on the signature.
        lambda org, name, status, latency, kind, result_count=None:
            events.append((status, kind)))
    try:
        job = asyncio.ensure_future(ms.mcp.call_tool("_bound_cancel"))
        await asyncio.wait_for(started.wait(), timeout=5)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert saw_cancel == [True], (
            "the tool never saw the cancellation — the MCP seam consumed it")
        assert not ms._pending_mcp_wait_bound, (
            "a cancelled dispatch was booked as an abandoned timeout task")
        # A cancellation must not inflate the "ok" count of the mcp_tool_call
        # series this bound is measured from (CancelledError bypasses
        # `except Exception`, so without the dedicated branch it read "ok").
        assert ("cancelled", "caller_cancelled") in events, (
            f"a cancelled call was not classified: {events!r}")
    finally:
        try:  # noqa: SIM105
            ms.mcp.local_provider.remove_tool("_bound_cancel")
        except Exception:
            pass
        ms._pending_mcp_wait_bound.clear()


@pytest.mark.asyncio
async def test_mcp_cancellation_cleanup_error_propagates(monkeypatch):
    """The MCP seam surfaces a real error from the tool's cancellation cleanup.

    Same load-bearing narrowness as the REST half: `suppress(BaseException)`
    would swallow it.
    """
    from fastmcp.exceptions import ToolError
    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server as ms

    entered = asyncio.Event()

    async def _bound_cleanup_boom() -> dict:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup boom") from None

    ms.mcp.add_tool(FunctionTool.from_function(
        _bound_cleanup_boom, name="_bound_cleanup_boom",
        description="wait-bound test: raising cancellation cleanup"))
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 30.0)
    monkeypatch.setattr(ha, "_track_analytics_event", lambda *a, **k: None)
    try:
        job = asyncio.ensure_future(ms.mcp.call_tool("_bound_cleanup_boom"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        job.cancel()
        # FastMCP wraps a tool-body exception in ToolError; the point is that a
        # REAL error surfaces instead of only the cancellation.
        with pytest.raises(ToolError, match="cleanup boom"):
            await job
    finally:
        try:  # noqa: SIM105
            ms.mcp.local_provider.remove_tool("_bound_cleanup_boom")
        except Exception:
            pass


# ── #4055: one-time process SETUP is not charged to the bound ─────────────
#
# Owner ruling on #4055 (comment 5845912938): Option 2 — lift the one-time
# embedder load out of the bounded section. The bound times the WAITING, not
# the SETTING UP. The collision: the first embedding request after a process
# start runs ``EmbeddingModel.get()``, whose load is sized above this bound
# (``_LOAD_TIMEOUT_S``, 90.0 on the device / 270.0 in the test lane, #6960) and
# measured ~27s cold — so the request was refused 504 while the load still ran,
# order/env dependent (the rotating ``python-ci`` red on ``main``).

def test_cold_setup_probe_reads_the_embedder_clock(monkeypatch):
    """``_cold_setup_ran_during`` = a REQUEST-OWNED load, IN FLIGHT, started at/after ref."""
    from tortoise.embeddings import EmbeddingModel

    ref = time.monotonic()
    owner = object()
    in_progress = threading.Event()
    in_progress.set()
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_in_progress", in_progress)
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", ref + 1.0)
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_owner", owner)

    assert ma._cold_setup_ran_during(ref, owner) is True, (
        "a load this request owns, started after the reference and still "
        "running, belongs to this request's wait")

    # P1: started during the wait but COMPLETED before the deadline. The
    # request is no longer waiting on setup — exempting it would re-arm the
    # full bound for overrun that is entirely the request's own work.
    in_progress.clear()
    assert ma._cold_setup_ran_during(ref, owner) is False, (
        "a load that already finished must not earn the exemption")
    in_progress.set()

    # P2: IN FLIGHT and started since the reference, but OWNED BY ANOTHER
    # request. In a multi-request process a concurrent load is not this
    # request's setup, however recent.
    assert ma._cold_setup_ran_during(ref, object()) is False, (
        "a concurrent request's load must not exempt this request")

    # Started BEFORE the reference: NOT this request's setup — even while still
    # in progress. That is the background pre-warm a request merely overlaps,
    # which must not earn the exemption (#4055).
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", ref - 1.0)
    assert ma._cold_setup_ran_during(ref, owner) is False

    # No owner bound (this wait owns no request): never exempt.
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", ref + 1.0)
    assert ma._cold_setup_ran_during(ref, None) is False

    # No load on record: never exempt.
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", None)
    assert ma._cold_setup_ran_during(ref, owner) is False


def test_embedder_stamps_the_request_owner_from_the_contextvar(monkeypatch):
    """``EmbeddingModel.__init__`` stamps the contextvar-bound owner on the load.

    This is the P2 plumbing: the seam binds ``request_load_owner`` before the
    handler task exists, the task copies it, and the (possibly worker-thread)
    context that runs ``get()`` stamps the SAME token. Without the stamp the
    probe can only compare times, which is the bug.
    """
    from tortoise import embeddings as em

    class _DummyST:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(em, "import_sentence_transformer", lambda: _DummyST)
    em.EmbeddingModel._reset()
    try:
        owner = object()
        with em.request_load_owner(owner):
            em.EmbeddingModel(load_timeout=5.0)
        assert em.EmbeddingModel._one_time_setup_owner is owner, (
            "the request-triggered load did not stamp its owner")

        # Outside any binding the load is ownerless — never exempted.
        em.EmbeddingModel._reset()
        em.EmbeddingModel(load_timeout=5.0)
        assert em.EmbeddingModel._one_time_setup_owner is None
    finally:
        em.EmbeddingModel._reset()


def test_background_prewarm_load_does_not_stamp_the_setup_clock(monkeypatch):
    """A background pre-warm must not stamp the REQUEST-owned setup clock.

    Pinned at the embedder, where the marking actually happens: without this,
    the hosted lifespan pre-warm leaks its one-time load into the next
    request's wait and the seam exempts a genuine breach.
    """
    from tortoise import embeddings as em

    class _DummyST:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(em, "import_sentence_transformer", lambda: _DummyST)
    em.EmbeddingModel._reset()
    try:
        with em.EmbeddingModel.background_load():
            em.EmbeddingModel(load_timeout=5.0)
        assert em.EmbeddingModel.one_time_setup_started_at() is None, (
            "a background pre-warm stamped the request-owned setup clock")
        assert em.EmbeddingModel._one_time_setup_owner is None, (
            "a background pre-warm stamped a request owner")
        assert em.EmbeddingModel.one_time_setup_in_progress() is False

        # A request-triggered load (no marker) DOES stamp.
        em.EmbeddingModel(load_timeout=5.0)
        assert em.EmbeddingModel.one_time_setup_started_at() is not None, (
            "a request-triggered load did not stamp the setup clock")
    finally:
        em.EmbeddingModel._reset()


@pytest.mark.asyncio
async def test_wait_bound_breaches_without_a_cold_setup(monkeypatch):
    """Regression pin for every existing case: no setup → the bound is the bound."""

    async def _never():
        await asyncio.sleep(30)

    task = asyncio.ensure_future(_never())
    try:
        with pytest.raises(TimeoutError):
            await ma.await_under_wait_bound(task, 0.05, reference=time.monotonic())
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_one_time_setup_is_drained_outside_the_wait_budget(monkeypatch):
    """A request that outlives the bound only because it runs the one-time load
    completes: the load is drained OUTSIDE the budget, then the full bound is
    re-armed for the request's own work."""
    drained = []

    monkeypatch.setattr(ma, "_cold_setup_ran_during", lambda ref, owner=None: True)

    async def _drain():
        drained.append(True)
        await asyncio.sleep(0.15)

    monkeypatch.setattr(ma, "_drain_cold_setup", _drain)

    async def _work():
        await asyncio.sleep(0.25)  # outlives the 0.05 bound, within drain+bound
        return "done"

    task = asyncio.ensure_future(_work())
    started = time.monotonic()
    result = await ma.await_under_wait_bound(task, 0.05, reference=started)
    assert result == "done"
    assert drained == [True]
    assert time.monotonic() - started >= 0.25, "the work was cut short"


@pytest.mark.asyncio
async def test_cold_setup_exemption_is_granted_at_most_once(monkeypatch):
    """One extension, never a loop: a request with genuinely slow work still
    breaches after the setup has been drained."""
    monkeypatch.setattr(ma, "_cold_setup_ran_during", lambda ref, owner=None: True)

    async def _drain():
        return None

    monkeypatch.setattr(ma, "_drain_cold_setup", _drain)

    async def _never():
        await asyncio.sleep(30)

    task = asyncio.ensure_future(_never())
    try:
        with pytest.raises(TimeoutError):
            await ma.await_under_wait_bound(task, 0.05, reference=time.monotonic())
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_zero_deadline_never_exempts(monkeypatch):
    """A deadline already spent before this seam (the pre-SSE-stall path, where
    ``remaining`` collapsed to 0) is not a cold-start case — the exactly-once
    refusal contract there must not be reopened."""
    probes = []

    def _probe(ref, owner=None):
        probes.append(ref)
        return True

    monkeypatch.setattr(ma, "_cold_setup_ran_during", _probe)

    async def _never():
        await asyncio.sleep(30)

    task = asyncio.ensure_future(_never())
    try:
        with pytest.raises(TimeoutError):
            await ma.await_under_wait_bound(task, 0.0, reference=time.monotonic())
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert probes == [], "a zero deadline consulted the cold-setup exemption"


@pytest.mark.asyncio
async def test_rest_request_running_a_cold_setup_is_not_refused(fast_bound, monkeypatch):
    """END-TO-END middleware: a handler that itself runs the REAL one-time
    embedder load past the bound gets 200, not the 504 refusal.

    The load is real (a dummy sentence-transformers whose construction sleeps
    past the bound), so this pins the WHOLE P2 chain: the middleware binds the
    request owner before the task exists, ``asyncio.to_thread`` carries the
    token into the worker, ``EmbeddingModel.__init__`` stamps it, and the probe
    matches it. Without the ownership stamp this case regresses to 504.
    """
    from tortoise import embeddings as em

    class _SlowST:
        def __init__(self, *args, **kwargs):
            time.sleep(0.15)  # the one-time load outlives the 0.05 bound

    monkeypatch.setattr(em, "import_sentence_transformer", lambda: _SlowST)
    em.EmbeddingModel._reset()
    try:
        async def app(scope, receive, send):
            # The real blocking load, off-loop — exactly the shape a sync
            # handler (or ``list_packs``-style ``to_thread``) produces.
            await asyncio.to_thread(em.EmbeddingModel.get, 5.0)
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"ok": true}'})

        mw = ha.WaitBoundMiddleware(app)
        rec = await _drive(mw, _scope())
        assert rec.status == 200, "the one-time load was charged to the wait budget"
        assert rec.json == {"ok": True}
    finally:
        em.EmbeddingModel._reset()


@pytest.mark.asyncio
async def test_rest_request_with_a_completed_cold_setup_still_refuses(
        fast_bound, monkeypatch):
    """P1: a load that STARTED during the wait but COMPLETED before the deadline
    is not setup this request is still waiting on. Its overrun is the request's
    own work, so the bound must refuse at 0.05 — re-arming the full bound would
    grant 200 to a request that only overlaps a finished load.

    The load's OWNER is stamped to THIS request (from the handler's bound
    context), so only the in-progress conjunct can decide the case."""
    from tortoise import embeddings as em
    from tortoise.embeddings import EmbeddingModel

    async def _drain():
        return None

    monkeypatch.setattr(ma, "_drain_cold_setup", _drain)
    started = time.monotonic()
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", started + 1.0)
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_in_progress",
                        threading.Event())  # cleared → the load already finished

    async def app(scope, receive, send):
        # The request's OWN load, already complete: stamp its owner from the
        # context the seam bound, then do the request's own (slow) work.
        EmbeddingModel._one_time_setup_owner = em.current_load_owner()
        await asyncio.sleep(0.08)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    mw = ha.WaitBoundMiddleware(app)
    rec = await _drive(mw, _scope())
    assert rec.status == 504, (
        "a load that finished before the deadline exempted the request's own overrun")


@pytest.mark.asyncio
async def test_rest_request_does_not_borrow_a_concurrent_requests_load(
        fast_bound, monkeypatch):
    """P2 end-to-end: request A never calls the embedder, but a concurrent
    request B starts the one-time load inside A's wait. The load is genuinely
    IN FLIGHT at A's breach and started after A arrived — the old time-window
    probe would exempt A. Identity must refuse it."""
    from tortoise import embeddings as em

    class _SlowST:
        def __init__(self, *args, **kwargs):
            time.sleep(0.15)

    monkeypatch.setattr(em, "import_sentence_transformer", lambda: _SlowST)
    em.EmbeddingModel._reset()

    async def _foreign_load():
        # Request B: started from a context with NO owner token bound (B is not
        # the request A's middleware is bounding).
        await asyncio.sleep(0.02)
        await asyncio.to_thread(em.EmbeddingModel.get, 5.0)

    foreign = asyncio.ensure_future(_foreign_load())
    try:
        mw = ha.WaitBoundMiddleware(_slow_app(0.08))
        rec = await _drive(mw, _scope())
        assert rec.status == 504, (
            "A borrowed a concurrent request's one-time load")
    finally:
        # Let B's real load finish before resetting, so the worker thread does
        # not write into a later test's embedder state.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(foreign, timeout=5.0)
        em.EmbeddingModel._reset()


@pytest.mark.asyncio
async def test_rest_request_without_a_cold_setup_still_refuses(fast_bound, monkeypatch):
    """The paired negative: the SAME slow shape with no one-time setup in flight
    is refused at the bound — the exemption is for setup, not for slowness."""
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_in_progress",
                        threading.Event())
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at", None)
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_owner", None)

    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    rec = await _drive(mw, _scope())
    assert rec.status == 504


@pytest.mark.asyncio
async def test_mcp_seam_drains_a_one_time_setup(fast_bound, monkeypatch):
    """The MCP arm shares the same wait: a dispatch that runs the one-time load
    past the bound is not refused. The dispatch stamps the seam-bound owner
    into the faked load, pinning that the MCP seam binds ``request_load_owner``
    the same way the REST middleware does."""
    from tortoise import embeddings as em
    from tortoise import mcp_server as ms
    from tortoise.embeddings import EmbeddingModel

    event = threading.Event()
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_in_progress", event)
    monkeypatch.setattr(EmbeddingModel, "_one_time_setup_started_at",
                        time.monotonic() + 1.0)

    sentinel = object()

    async def _dispatch(name, arguments, *, version, run_middleware):
        event.set()
        # The seam bound the owner before creating THIS task; a real load would
        # read it in ``EmbeddingModel.__init__``.
        EmbeddingModel._one_time_setup_owner = em.current_load_owner()
        await asyncio.sleep(0.15)
        event.clear()
        await asyncio.sleep(0.02)
        return sentinel

    monkeypatch.setattr(ms, "_original_call_tool", _dispatch)

    result = await ms._await_under_mcp_wait_bound(
        "_bound_cold", {}, version=None)
    assert result is sentinel, "the MCP seam refused a one-time setup as a breach"


# ── the cold half: a VERIFICATION, not a build ────────────────────────────

def test_cold_half_readiness_gate_holds_or_is_reported():
    """The ruling's cold half is a verification: cold traffic waits in the edge's
    ingress queue, so an application-level timeout cannot help it — the remedy is
    a readiness gate + client retry, which we already have.

    Verified at this head, from the artifacts:
      * `fly.toml` — `auto_stop_machines = "off"` + `min_machines_running = 1`,
        so the machine-cold case does not arise by construction;
      * `fly.toml` — `[checks.loop_liveness]` (port 9090 `/healthz`, reinstated
        2026-09-17) is present;
      * `tortoise/hosted_api.py` — `@app.get("/health/ready")` exists and is
        fail-closed (503), off-loop and hard-bounded;
      * the readiness behaviour itself is pinned by
        `tests/test_health_ready_nonblocking.py`.

    This test asserts the WIRING so a later edit that silently drops one of them
    is caught here rather than in production. It deliberately asserts nothing
    about the readiness handler's internals — those have their own file.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    fly = (root / "fly.toml").read_text()
    assert 'auto_stop_machines = "off"' in fly
    assert "min_machines_running = 1" in fly
    assert "[checks.loop_liveness]" in fly, "the reinstated liveness check is gone"

    from tortoise.hosted_api import health_ready

    assert callable(health_ready)
    paths = {getattr(r, "path", None) for r in ha.app.routes}
    assert "/health/ready" in paths


# ── honest coverage pins (security + a stated limitation) ────────────────

@pytest.mark.asyncio
async def test_breach_path_is_sanitized_before_the_log_and_the_sink(
        fast_bound, monkeypatch, caplog):
    """The ASGI server percent-DECODES the path, so a request to
    `/v1/x/%0d%0aFORGED` arrives with embedded CR/LF — logged verbatim that
    forges log lines, and stored verbatim it reaches the analytics sink. The
    refusal path sanitizes ONCE, for both. The class is not CR/LF alone
    (code-review round 2): VT/FF/ESC/NUL, DEL, the C1 range (U+0085 NEL and
    U+009B CSI — line-break and escape introducers to Unicode-aware readers)
    and U+2028/U+2029 forge lines or inject terminal escapes too, so the full
    C0/C1 + DEL range is escaped.

    ⚠️ Stated correction (#13173 review): this test used to assert the SINK's
    `path` prop was the sanitized RAW path. #13173 made the breach row carry
    the same bounded route CLASS as its outcome row (`/v1/points`), so the
    caller-controlled path does not reach the sink at all; the sanitized raw
    path is now only on the LOG line. The behaviour defended — no raw control
    character reaches the log or the sink verbatim — is unchanged, so the
    escaping assertion moved to the log line it now guards."""
    seen = []
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: seen.append(props))
    mw = ha.WaitBoundMiddleware(_slow_app(5.0))
    raw = ("/v1/points/foo\r\nFORGED\x1b[31m\x0b\x0c\x00\u2028\u2029"
           "\u0085NEL\u009bCSI\x7f")
    caplog.clear()
    with caplog.at_level("WARNING"):
        rec = await _drive(mw, _scope(raw))
    assert rec.status == 504
    for _ in range(200):
        if seen:
            break
        await asyncio.sleep(0.02)
    assert seen, "breach telemetry never fired"
    stored = seen[0]["path"]
    for ch in ("\r", "\n", "\x1b", "\x0b", "\x0c", "\x00", "\u2028",
               "\u2029", "\u0085", "\u009b", "\x7f"):
        assert ch not in stored, (
            f"raw control char {ch!r} reached the analytics sink: {stored!r}")
    # The sink carries the bounded route CLASS, never the raw caller path.
    assert stored == "/v1/points", f"unexpected sink path: {stored!r}"
    warnings = [r.getMessage() for r in caplog.records
                if "transport wait bound" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert ("/v1/points/foo\\r\\nFORGED\\x1b[31m\\x0b\\x0c\\x00"
            "\\u2028\\u2029\\x85NEL\\x9bCSI\\x7f") in warnings[0], (
        f"unexpected sanitized log form: {warnings[0]!r}")

    # Controls in the first two segments survive into the bounded route class
    # (the fallback label is built from them), so escaping must hold there too.
    raw = ("/v1/foo\r\n\x1b[m\x0b\x0c\x00\u2028\u2029"
           "\u0085NEL\u009bCSI\x7f")
    seen.clear()
    caplog.clear()
    with caplog.at_level("WARNING"):
        rec = await _drive(mw, _scope(raw))
    assert rec.status == 504
    for _ in range(200):
        if seen:
            break
        await asyncio.sleep(0.02)
    assert seen, "breach telemetry never fired"
    stored = seen[0]["path"]
    for ch in ("\r", "\n", "\x1b", "\x0b", "\x0c", "\x00", "\u2028",
               "\u2029", "\u0085", "\u009b", "\x7f"):
        assert ch not in stored, (
            f"raw control char {ch!r} reached the analytics sink: {stored!r}")
    assert stored == (
        "/v1/foo\\r\\n\\x1b[m\\x0b\\x0c\\x00\\u2028\\u2029"
        "\\x85NEL\\x9bCSI\\x7f"), f"unexpected route class: {stored!r}"
    warnings = [r.getMessage() for r in caplog.records
                if "transport wait bound" in r.getMessage()]
    assert len(warnings) == 1, warnings
    for ch in ("\r", "\n", "\x1b", "\x0b", "\x0c", "\x00", "\u2028",
               "\u2029", "\u0085", "\u009b", "\x7f"):
        assert ch not in warnings[0], (
            f"raw control char {ch!r} reached the log: {warnings[0]!r}")


@pytest.mark.asyncio
async def test_mcp_tool_name_is_sanitized_at_the_log_and_the_analytics_sink(
        fast_bound, monkeypatch, caplog):
    """#3834 F-3: the MCP tool name is the client-supplied JSON-RPC
    ``params.name`` and reaches the seam without a registry-membership guarantee
    on the UNscoped path (a scoped key's name is resolved and checked by
    ``_enforce_mcp_tool_scope`` first), so it is untrusted for the same reason the
    REST arm sanitizes its route path. A name
    carrying CR/LF, an ANSI escape, NUL, U+2028/U+2029 and the C1 introducers
    must appear ESCAPED in BOTH the log record and the analytics props.

    ``_original_call_tool`` is replaced so a crafted name reliably reaches the
    breach path (an unregistered name would otherwise fail resolution before the
    bound). The name is the only thing under test.
    """
    import logging

    from tortoise import mcp_server as ms

    raw = "evil\r\nFORGED\x1b[31m\x00\u2028\u2029\u0085NEL\x9bCSI\x7f"
    escaped = ("evil\\r\\nFORGED\\x1b[31m\\x00\\u2028\\u2029\\x85NEL"
               "\\x9bCSI\\x7f")
    seen: list = []
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: seen.append((ev, props)))

    async def _slow_dispatch(name, arguments=None, **kwargs):
        await asyncio.sleep(5.0)

    monkeypatch.setattr(ms, "_original_call_tool", _slow_dispatch)
    try:
        with caplog.at_level(logging.WARNING, logger=ms._log.name):
            result = await ms.mcp.call_tool(raw)
        assert result.meta == {ms._WAIT_BOUND_META_KEY: True}
        for _ in range(250):
            events = {e for e, _ in seen}
            if ha._TRANSPORT_WAIT_BOUND_EVENT in events and "mcp_tool_call" in events:
                break
            await asyncio.sleep(0.02)
    finally:
        ms._pending_mcp_wait_bound.clear()

    # ── the log sink ───────────────────────────────────────────────────
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING
                and "MCP tools/call" in r.getMessage()]
    assert warnings, "the MCP breach warning never fired"
    assert escaped in warnings[0], (
        f"the tool name was not escaped in the log line: {warnings[0]!r}")
    for ch in ("\r", "\n", "\x1b", "\x00", "\u2028", "\u2029",
               "\u0085", "\u009b", "\x7f"):
        assert ch not in warnings[0], (
            f"raw control char {ch!r} reached the log line: {warnings[0]!r}")

    # ── both analytics sinks ───────────────────────────────────────────
    by_event: dict = {}
    for ev, props in seen:
        by_event.setdefault(ev, []).append(props)
    assert ha._TRANSPORT_WAIT_BOUND_EVENT in by_event, seen
    breach_name = by_event[ha._TRANSPORT_WAIT_BOUND_EVENT][0]["tool_name"]
    assert breach_name == escaped, (
        f"the breach prop carried the raw name: {breach_name!r}")
    assert "mcp_tool_call" in by_event, seen
    call_name = by_event["mcp_tool_call"][0]["tool_name"]
    assert call_name == escaped, (
        f"the mcp_tool_call prop carried the raw name: {call_name!r}")


@pytest.mark.asyncio
async def test_synchronous_handler_is_not_bounded_it_is_stated_not_assumed(
        fast_bound):
    """HONEST LIMITATION PIN: an `asyncio` deadline only fires while the loop
    runs, so a handler that blocks the loop synchronously cannot be converted
    into a refusal — it returns 200. This module still runs synchronous work on
    the loop (#3060/#3718), where the bound is strictly additive, never a cure.
    Pinned so the limit is visible rather than assumed; if this ever returns 504
    the bound gained on-loop preemption and the docstring must change."""
    async def app(scope, receive, send):
        time.sleep(0.2)          # blocks the loop — the timer cannot fire
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    mw = ha.WaitBoundMiddleware(app)
    rec = await _drive(mw, _scope())
    assert rec.status == 200, (
        "the loop was blocked, so the bound could not fire")
    assert rec.json == {"ok": True}


# ── #12477 round 4: which traffic the refusal SHARE is computed from ──────
# The liveness verdict is `windowed refusals / attempts`, and these tests pin the
# PARTITION — because both directions were measured wrong before it existed.
#
# Each case drives the real middleware with a real breach (a 0.05 s bound and a
# handler that never answers), then reads the window the 9090 listener derives
# its verdict from.

@pytest.fixture
def refusal_window(monkeypatch):
    """Fresh window per test; restores the global state other tests assert on."""
    from tortoise import monitoring
    monitoring.reset_wait_bound_breach_window()
    yield monitoring
    monitoring.reset_wait_bound_breach_window()


async def _served_ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": b'{"ok": true}'})


async def _breach(mw, path, method="GET"):
    """Drive ONE request to a transport refusal under the fast bound."""
    rec = await _drive(mw, _scope(path, method=method))
    assert rec.status == 504, (path, rec.status)
    return rec


@pytest.mark.asyncio
async def test_control_plane_polls_are_not_in_the_denominator(
        fast_bound, refusal_window):
    """12 served `/health` polls must not dilute 10 refused data requests.

    Measured before the partition: `attempts 22, total 10, share 0.455,
    refusing False` — the check answering **200 while every data request was
    refused**, because a dashboard's health polls outnumbered real traffic. That
    is a fail-open in the exact class this issue exists for.
    """
    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    mw = ha.WaitBoundMiddleware(ok)
    for _ in range(12):
        await _drive(mw, _scope("/health"))
        await _drive(mw, _scope("/liveness"))

    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(10):
        await _breach(hanging, "/v1/search")

    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 10, (
        "the instrument's own polls must not be in the denominator", window)
    assert window["total"] == 10
    assert window["share"] == 1.0
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_a_documented_long_route_is_not_a_refusal_of_the_plane(
        fast_bound, refusal_window):
    """5 legitimate imports beside 5 data requests must stay green.

    Measured before the partition: `share 0.5, refusing True` — a HEALTHY
    deployment failing its own deploy gate, because a 64 MiB restore is supposed
    to exceed a 10 s bound and its refusal is the product working.
    """
    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    mw = ha.WaitBoundMiddleware(ok)
    for _ in range(5):
        await _drive(mw, _scope("/v1/organizations/org-1/import", method="POST"))

    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(5):
        await _breach(hanging, "/v1/organizations/org-1/import", method="POST")

    window = refusal_window.wait_bound_breach_window()
    # ⚠️ BOTH SIDES are excluded for the long class, so an all-import window has
    # no traffic to divide by and decides NOTHING — which the listener treats as
    # green (an idle plane refuses nobody). Asserting "attempts == 5" here would
    # pin the opposite of what makes the term safe.
    assert window["attempts"] == 0, (
        "a long route is excluded from the denominator as well as the "
        "numerator", window)
    assert window["total"] == 0, (
        "an import refusal is the bound working, not the plane failing", window)
    assert window["refusing"] is None
    # …and mixing them in must not let imports carry the share over the bar
    ok = ha.WaitBoundMiddleware(_slow_app(0.002))
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(5):
        await _drive(ok, _scope("/v1/search"))
    for _ in range(5):
        await _breach(hanging, "/v1/organizations/org-1/import", method="POST")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 5 and window["total"] == 0
    # a DECIDED green: five data attempts, none refused
    assert window["refusing"] is False


@pytest.mark.asyncio
async def test_the_cumulative_counter_still_sees_every_refusal(
        fast_bound, refusal_window):
    """The WINDOW is partitioned; the LIFETIME counter is not.

    `/metrics` and `test_10602` read the cumulative total, and narrowing it would
    silently change a published metric. Only the verdict's inputs are filtered.
    """
    before = refusal_window.wait_bound_breach_counts()["total"]
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    await _breach(hanging, "/health")
    await _breach(hanging, "/v1/search")
    counts = refusal_window.wait_bound_breach_counts()
    assert counts["total"] - before == 2
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] == 1, "only the data-route refusal is evidence"


# ── #12477 round 4: which traffic the refusal SHARE is computed from ──────
# The liveness verdict is `windowed refusals / attempts`, and these tests pin the
# PARTITION — because both directions were measured wrong before it existed. Each
# case drives the real middleware to a real breach (a 0.05 s bound and a handler
# that never answers), then reads the window the 9090 listener derives its
# verdict from.


# ── round 5: a REFUSED control poll, and the cold-start carve-out ─────────

@pytest.mark.asyncio
async def test_a_refused_control_poll_is_the_verdict_on_its_own_arm(
        fast_bound, refusal_window):
    """A serving health poll is not evidence of data service — a REFUSED one is.

    Round 4 excluded control traffic from the share to kill a fail-open; round 5
    found that the refusal went with it, so a quiet refusing plane read GREEN.
    Measured: 2 refused data requests + 8 refused `/health` polls →
    `attempts 2, total 2, share 1.0, refusing None` → **200**, on the incident's
    own shape (the issue's `/health` 504'd half the time). The refusal now has its
    own arm, OUT of the data denominator.
    """
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(2):
        await _breach(hanging, "/v1/search")
    for _ in range(8):
        await _breach(hanging, "/health")

    window = refusal_window.wait_bound_breach_window()
    assert window["control_refusals"] == 8
    assert window["min_control_refusals"] == (
        refusal_window.WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS)
    assert window["control_refusing"] is True
    assert window["attempts"] == 2, (
        "control polls must still stay OUT of the data denominator", window)


@pytest.mark.asyncio
async def test_one_refused_control_poll_is_not_yet_the_verdict(
        fast_bound, refusal_window):
    """A cold start can produce one; two in the window is a process failing."""
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    await _breach(hanging, "/health")
    window = refusal_window.wait_bound_breach_window()
    assert window["control_refusals"] == 1
    assert window["control_refusing"] is False


@pytest.mark.asyncio
async def test_attempts_do_not_count_requests_the_plane_never_saw(
        fast_bound, refusal_window):
    """A 401 storm must not dilute the share into a false green.

    Measured before this gate: 40 fast 401s to `/v1/points` beside 7 refused
    `/v1/search` gave `attempts 47, total 7, share 0.149 -> 200` over a refusing
    plane. A public API is scanned continuously, so that is ordinary noise.
    """
    async def unauthorised(scope, receive, send):
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"detail":"no"}'})

    mw = ha.WaitBoundMiddleware(unauthorised)
    for _ in range(40):
        rec = await _drive(mw, _scope("/v1/points"))
        assert rec.status == 401

    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(7):
        await _breach(hanging, "/v1/search")

    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 7, (
        "a 401 never reached the data plane, so it is not demand to divide by",
        window)
    assert window["share"] == 1.0
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_a_404_IS_counted_because_the_plane_answered(
        fast_bound, refusal_window):
    """The negative control for the test above: a plane's "not found" is demand."""
    async def not_found(scope, receive, send):
        await send({"type": "http.response.start", "status": 404,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"detail":"nope"}'})

    mw = ha.WaitBoundMiddleware(not_found)
    rec = await _drive(mw, _scope("/v1/points/p1"))
    assert rec.status == 404
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 1


@pytest.mark.asyncio
async def test_a_refusal_during_a_one_time_embedder_load_is_not_the_verdict(
        fast_bound, refusal_window, monkeypatch):
    """A machine that is merely WARMING must not fail its own deploy.

    The pre-warm holds `EmbeddingModel._lock` for the whole load (~57 s measured,
    300 s cap), so concurrent requests are refused by a bound they never had a
    chance to meet — five of them in a window is `share 1.0` ⇒ red. Fly's
    `grace_period` is 180 s and the load can exceed it.
    """
    monkeypatch.setattr(ha, "_embedder_load_in_flight", lambda: True)
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(6):
        await _breach(hanging, "/v1/search")

    window = refusal_window.wait_bound_breach_window()
    # the refusals are still OBSERVED (cumulative), and kept out of the verdict
    assert refusal_window.wait_bound_breach_counts()["total"] >= 6
    assert window["total"] == 0, (
        "a cold-start refusal is not evidence the plane is failing", window)
    assert window["refusing"] is False, window

    # …and once the load finishes, the very same traffic IS the verdict
    monkeypatch.setattr(ha, "_embedder_load_in_flight", lambda: False)
    for _ in range(6):
        await _breach(hanging, "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] >= 6
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_a_router_miss_is_not_demand_the_plane_saw(monkeypatch, refusal_window):
    """A scanner's stray 404s must not hold the check green.

    Measured before this gate: 40 stray `GET /wp-login-*.php` (404 from the
    router, no route matched) beside 7 refused `/v1/search` gave
    `attempts 47, total 7, share 0.149 -> 200` over a fully refusing plane — the
    same fail-open the 401 filter closed, reached with no credential at all, and
    at no cost to an attacker (the bound itself rate-limits the refused calls).

    The bound is left GENEROUS here: this test is about the denominator, and a
    refused router miss would be a separate (and correct) breach.
    """
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def ok(request):
        return JSONResponse({"ok": True})

    async def missing(request):
        return JSONResponse({"detail": "Point not found"}, status_code=404)

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 60.0)
    app = Starlette(routes=[Route("/v1/search", ok),
                            Route("/v1/points/{point_id}", missing)])
    app.add_middleware(ha.WaitBoundMiddleware)
    client = TestClient(app)
    for i in range(40):
        assert client.get(f"/wp-login-{i}.php").status_code == 404
    assert refusal_window.wait_bound_breach_window()["attempts"] == 0, (
        "router misses never reached the plane, so they are not demand")

    # the control: a MATCHED route answering 404 IS the plane answering, whether
    # or not it was slow — a route that can miss a point needed the plane
    assert client.get("/v1/points/p1").status_code == 404
    assert refusal_window.wait_bound_breach_window()["attempts"] == 1


@pytest.mark.asyncio
async def test_a_long_route_whose_own_timeout_exceeds_the_bound_is_not_the_gate(
        fast_bound, refusal_window):
    """A slow THIRD PARTY must not fail an unrelated deploy.

    `/v1/graphs/trash/{id}/restore` waits up to 300 s on the per-org sweep lock by
    design and answers `503 Retry-After: 300`; signup/claim wait up to 15 s on
    Supabase. Measured before this fix: 5 refused restores in a window gave
    `share 1.0 -> 503`.

    `/v1/session/login` was the member of that family the list missed (#12477
    review round 14): `_session_login_exchange` awaits up to three `timeout=15.0`
    GoTrue calls, and the route is in `SKIP_AUTH`, so any caller reaches it —
    measured, five refused logins gave `share 1.0 -> 503` on the real listener.
    """
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for path, method in (
        ("/v1/graphs/trash/g-1/restore", "POST"),
        ("/v1/agent/signup", "POST"),
        ("/v1/signup/email", "POST"),
        ("/v1/claim/email", "POST"),
        ("/v1/user/identity", "GET"),
        ("/v1/user/identity/link-intent", "POST"),
        ("/v1/user/identity/link-commit", "POST"),
        ("/v1/user/identity/resend-confirmation", "POST"),
        ("/v1/user/identity/unlink", "POST"),
        ("/v1/session/login", "POST"),
        ("/v1/onboarding/github/repos", "GET"),
        ("/v1/onboarding/github/status", "GET"),
        ("/v1/index/github", "POST"),
    ):
        for _ in range(6):
            await _breach(hanging, path, method=method)
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] == 0, (
        "a designed long wait or a slow upstream is not the data plane failing",
        window)
    # NOT DECIDED, not "green by absence": with no data traffic in the window
    # there is nothing for the share to be a share OF (`None`, never False).
    assert window["refusing"] is None


def test_the_cold_start_predicate_reads_the_lock_that_actually_blocks(monkeypatch):
    """The carve-out must read the state that makes requests WAIT.

    Round 6 measured the pre-fix predicate against a real background load: it
    returned False on a machine whose `EmbeddingModel._lock` WAS held and whose
    requests WERE blocking, because the hosted pre-warm runs `get()` inside
    `background_load()` — which SUPPRESSES the one-time Event — and never sets
    `_warm_up_thread` (only `start_warm_up` does). It appeared to work only
    because `TortoiseSDK._get_proj()` happens to call `start_warm_up()`. Remove
    or gate that call and the deploy-gate carve-out silently stops existing,
    with no test to notice.
    """
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "one_time_setup_in_progress",
                        staticmethod(lambda: False))
    monkeypatch.setattr(EmbeddingModel, "_warm_up_thread", None, raising=False)
    lock = EmbeddingModel._lock
    if lock.locked():  # a peer test holds it; the negative half is unmeasurable
        pytest.skip("the embedder lock is held elsewhere")
    assert ha._embedder_load_in_flight() is False
    lock.acquire()
    try:
        assert ha._embedder_load_in_flight() is True, (
            "the lock IS the thing that blocks, so it is the thing to read")
    finally:
        lock.release()
    assert ha._embedder_load_in_flight() is False


@pytest.mark.asyncio
async def test_a_refused_health_ready_probe_is_NOT_a_control_refusal(
        fast_bound, refusal_window):
    """`/health/ready` does a DB round trip, so it is data-plane evidence.

    The control arm's whole justification is "a healthy box cannot fail to run a
    no-I/O poll in 10 s". `/health/ready` runs `_READY_PROBE` and
    `_CONTROL_PLANE_PROBE` — the prefix list matched it anyway, so a merely SLOW
    store red'd the check through an arm that promises it does no I/O, and
    independently of the data plane's own staleness window (#12477 review round
    6). It stays counted as DATA plane evidence, which is what it is.
    """
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(8):
        await _breach(hanging, "/health/ready")
    window = refusal_window.wait_bound_breach_window()
    assert window["control_refusals"] == 0
    assert window["total"] == 8 and window["attempts"] == 8
    assert window["refusing"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/.well-known/oauth-authorization-server",
    "/.well-known/mcp/oauth-protected-resource",
    "/oauth/authorize",
    "/health/ready",
    "/health/security",
    "/v1/version",
    "/mcp",                      # the metadata GET only; a POST there is a tool call
])
async def test_a_lane_free_route_is_not_data_plane_demand(
        path, fast_bound, refusal_window):
    """The round-7 P0: a served 200 on a route that never needs the plane is not demand.

    Measured on the real app before this gate: 7 refusals (the incident shape)
    beside 8 served `GET /.well-known/oauth-authorization-server` gave
    `attempts 15, share 0.467 -> 200` over a fully refusing plane — and RFC
    8414/9728 discovery is public BY CONSTRUCTION, so that dilution needs no
    credential and no attacker at all.

    ⛔ The FIRST fix for this was a LATENCY floor (count a served request only if
    it spent >=10% of the bound in the app) and round 8 measured it wrong in the
    opposite direction, which is why this is a ROUTE rule and not a timing rule:
    since a refusal always stamps its own attempt, the floor degenerated to
    `refusals / (refusals + slow_served)`, so five refusals in 120 s — the
    designed ~2.1% rate reaches that on any busy minute — made a HEALTHY box red,
    and every MCP call (served in ~12 ms, SSE starts before the tool dispatches)
    became a numerator with no denominator. See `_WAIT_BOUND_NO_PLANE_ROUTES`.
    """
    served = ha.WaitBoundMiddleware(_slow_app(0.001))
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(12):
        assert (await _drive(served, _scope(path))).status == 200
    for _ in range(7):
        await _breach(hanging, "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 7, (
        "a route the app serves without the plane is not data-plane demand", window)
    assert window["share"] == 1.0
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_a_FAST_served_data_request_is_still_demand(fast_bound, refusal_window):
    """The other half, and the reason a latency floor was the wrong fix.

    A healthy box serves most data requests in milliseconds. If only slow serves
    counted, the share would be `refusals / (refusals + slow_served)` and any
    minute with five refusals — the designed ~2.1% rate — would red it.
    """
    ok = ha.WaitBoundMiddleware(_slow_app(0.001))
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(200):
        assert (await _drive(ok, _scope("/v1/search"))).status == 200
    for _ in range(5):
        await _breach(hanging, "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 205, window
    assert window["share"] == pytest.approx(5 / 205)
    assert window["refusing"] is False, (
        "a healthy box at the designed breach rate must stay green", window)


@pytest.mark.asyncio
async def test_a_SERVED_mcp_call_enters_the_denominator(fast_bound, refusal_window):
    """Round 8 P0-2: MCP refusals had a numerator and no denominator.

    Streamable-HTTP starts the SSE response BEFORE it dispatches the tool
    (vendored `mcp/server/streamable_http.py`: "Start the SSE response (this will
    send headers immediately)"), so an MCP exchange is SERVED in ~12 ms while the
    dispatch seam counts its breach. With the (removed) latency floor, 500
    refused MCP calls measured `attempts 0, total 500, share None` — `/healthz`
    200 over a door refusing everything, the exact defect #12477 is about.
    """
    served = ha.WaitBoundMiddleware(_slow_app(0.001))
    for _ in range(20):
        # `scope["path"]` is what the outermost layer sees: the canonicalizer
        # COPIES the scope before rewriting `/mcp` -> `/mcp/`
        rec = await _drive(served, _scope("/mcp", method="POST"))
        assert rec.status == 200
    for _ in range(6):
        await _breach(ha.WaitBoundMiddleware(_slow_app(10.0)), "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 26, (
        "an MCP call that was served is data-plane demand", window)
    assert window["refusing"] is False


def test_the_mcp_surface_is_reachable_for_the_denominator():
    """`/mcp` is rewritten from a scope COPY, so `endpoint` never reaches here.

    Measured on the real app: `GET /mcp` -> 200 with `endpoint=None` while
    `GET /mcp/` -> 200 with an endpoint, because
    `McpPathCanonicalizerMiddleware` copies the scope before rewriting it. `/mcp`
    is the canonical connector URL clients are handed, so every real MCP call
    was invisible to the denominator while the dispatch seam counted its
    breaches — a healthy MCP-heavy deployment read `share 1.0` and failed its
    own Fly check (#12477 review round 7).
    """
    # a copied scope (no endpoint, an app that DOES declare routes): only a POST
    # to the mount root is a tool call — round 9 measured `OPTIONS /mcp`,
    # `DELETE /mcp` and `POST /mcp/<junk>` all being admitted by the first
    # version of this escape, 8 free preflights turning 7 refusals into 200.
    scope = {"type": "http", "path": "/mcp", "method": "POST", "app": ha.app}
    assert ha._exchange_reached_a_route(scope) is True
    assert ha._exchange_reached_a_route(dict(scope, path="/mcp/")) is True
    for other in ("GET", "OPTIONS", "DELETE"):
        assert ha._exchange_reached_a_route(dict(scope, method=other)) is False
    assert ha._exchange_reached_a_route(dict(scope, path="/mcp/junk")) is False
    # the sibling is not the surface, and a real router miss stays a miss
    assert ha._exchange_reached_a_route(dict(scope, path="/mcpfoo")) is False
    assert ha._exchange_reached_a_route(dict(scope, path="/wp-login.php")) is False


@pytest.mark.asyncio
async def test_a_CORS_preflight_is_never_demand(fast_bound, refusal_window):
    """`OPTIONS` is answered from configuration — before auth, before routing.

    Measured (#12477 review round 9): 8 × `OPTIONS /mcp` (a browser can be made
    to send them) beside 7 refused `/v1/search` gave `attempts 15, share 0.4667`,
    and the real 9090 listener answered **200** with `reasons: []` over a fully
    refusing plane — the #12477 shape, end to end, at HEAD.
    """
    preflight = ha.WaitBoundMiddleware(_slow_app(0.001))
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(8):
        rec = await _drive(preflight, _scope("/mcp", method="OPTIONS"))
        assert rec.status == 200
    for _ in range(7):
        await _breach(hanging, "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 7, ("a preflight is not data-plane demand", window)
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_a_DELETE_or_a_junk_POST_on_mcp_is_not_demand(fast_bound, refusal_window):
    """`DELETE /mcp` tears down an in-memory stream; `POST /mcp/x` is a sub-app 404."""
    mw = ha.WaitBoundMiddleware(_slow_app(0.001))
    for _ in range(4):
        assert (await _drive(mw, _scope("/mcp", method="DELETE"))).status == 200
    for _ in range(4):
        assert (await _drive(mw, _scope("/mcp/junk", method="POST"))).status == 200
    assert refusal_window.wait_bound_breach_window()["attempts"] == 0


def test_an_MCP_refusal_during_a_cold_start_is_not_the_verdict(refusal_window,
                                                              monkeypatch):
    """The carve-out must reach BOTH counting sites.

    #12477 review round 6 built it into the REST arm only. Round 9 measured the
    MCP arm (`mcp_server`'s dispatch seam) on a warming box — the model lock held
    by a pre-warm — `attempts 5, total 5, share 1.0, refusing True` → 503, while
    the REST arm recorded `total 0` at the same instant. Both arms stamp through
    `monitoring.record_wait_bound_breach`, so the predicate is consulted there.
    """
    from tortoise import monitoring

    monitoring.set_cold_start_source(lambda: True)
    try:
        for _ in range(5):
            monitoring.record_wait_bound_attempt("mcp")
            monitoring.record_wait_bound_breach("mcp")   # the dispatch seam's call
        window = refusal_window.wait_bound_breach_window()
        assert window["total"] == 0, ("a warming machine is not a failing plane", window)
        assert window["attempts"] == 5
        assert window["refusing"] is False
    finally:
        monitoring.set_cold_start_source(None)

    # …and the same refusals DO count once the load is over
    for _ in range(5):
        monitoring.record_wait_bound_attempt("mcp")
        monitoring.record_wait_bound_breach("mcp")
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] == 5 and window["refusing"] is True


@pytest.mark.asyncio
async def test_the_oauth_control_plane_is_not_the_data_plane(fast_bound, refusal_window):
    """A grant waits on a THIRD PARTY, with no seam bound, for longer than the bound.

    `_oauth_token` is awaited WITHOUT a wait bound ("its own httpx phase timeouts
    bound it"), and those phase timeouts sum above it (`cimd.FETCH_MAX_S = 6.0`,
    `supabase_control` 5 s per phase). Measured: five refused `/oauth/token` gave
    `share 1.0 -> 503` with no other traffic.
    """
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for path, method in (("/oauth/token", "POST"), ("/oauth/register", "POST"),
                         ("/register", "POST")):
        for _ in range(5):
            await _breach(hanging, path, method=method)
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] == 0 and window["attempts"] == 0
    assert window["refusing"] is None


def test_the_org_mint_lock_answers_before_the_transport_bound():
    """An invariant nothing pinned (#12477 review round 9).

    The lock's own answer is `503 Retry-After: 5` — "busy, not an outage" — and
    the transport bound measures the SAME request from arrival. At 10 s the two
    deadlines collide and the designed 503 can never be delivered; a mutation
    restoring 10.0 was caught by NOTHING (both tests that touch the constant
    patch it to 0.25). Measured with the lock held: a delivered 503 at 8.08 s.
    """
    from tortoise import mcp_auth as _ma

    assert ha._ORG_MINT_LOCK_TIMEOUT_S < _ma._TRANSPORT_WAIT_BOUND_S, (
        "the mint lock must answer before the transport bound does, or its own "
        "503 is undeliverable and a concurrent mint is scored as a plane breach")


@pytest.mark.asyncio
async def test_a_validation_422_is_not_demand(fast_bound, refusal_window):
    """A `422` never reached the plane: FastAPI validation fails before the handler.

    Measured (#12477 review round 10): 6 unauthenticated `GET /v1/invites/info`
    (no token → `422`) beside 5 refused requests gave
    `attempts 11, share 0.4545` → the real listener answered **200** with
    `reasons: []` over a fully refusing plane. 422 joins the auth/rate-limit
    gates in `_WAIT_BOUND_NON_DATA_STATUSES`.
    """
    # ⚠️ a DATA route with a bad body (`POST /v1/points {}`), not the invite
    # preview — that one is excluded on its own (see the test above), which would
    # make this vacuous and let the mutant through (it did, first attempt)
    invalid = ha.WaitBoundMiddleware(_slow_app(0.001, status=422))
    hanging = ha.WaitBoundMiddleware(_slow_app(10.0))
    for _ in range(6):
        rec = await _drive(invalid, _scope("/v1/points", method="POST"))
        assert rec.status == 422
    for _ in range(5):
        await _breach(hanging, "/v1/search")
    window = refusal_window.wait_bound_breach_window()
    assert window["attempts"] == 5, ("a validation error is not demand", window)
    assert window["refusing"] is True


@pytest.mark.asyncio
async def test_the_invite_preview_is_out_of_the_share_on_BOTH_sides(
        fast_bound, refusal_window):
    """It reads PostgREST, not the graph — and it needs no credential.

    A serving-only exclusion (round 9's shape for `/v1/invites/info`) would leave
    its refusal in the numerator, the one-sidedness round 9 fixed for `/oauth/*`.
    """
    for path, verb in (("/v1/invites/info", "GET"), ("/v1/invites/info", "POST")):
        for _ in range(6):
            await _breach(ha.WaitBoundMiddleware(_slow_app(10.0)), path, method=verb)
    window = refusal_window.wait_bound_breach_window()
    assert window["total"] == 0 and window["attempts"] == 0
    assert window["refusing"] is None
