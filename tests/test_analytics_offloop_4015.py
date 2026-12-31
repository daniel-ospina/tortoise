"""#4015 — the analytics emit must run OFF the event loop, and the Stripe
webhook's emit must be fail-soft.

``_track_analytics_event`` is a synchronous ``httpx.Client`` POST and
``hosted_api`` runs a SINGLE uvicorn worker, so an inline call from an
``async def`` handler stalls every concurrent request for the duration of a
Supabase round-trip (the #2988/#3498 class). #3498 built the offload seam
(``monitoring.run_control_plane_call`` → ``_cp_offload``); this issue is the
analytics lane's five call sites plus the Stripe webhook's failure path.

These tests are behavioural where it matters:

* the emit's HTTP call is recorded from a pool thread, never ``MainThread``
  (delete the offload and the site test fails — the mutation that matters);
* an offload failure is swallowed (telemetry never gates a request);
* the strict-mode registration guard still escapes (the #3821 contract is not
  weakened by routing through the shared entry point);
* a RAISING analytics emit cannot 500 the Stripe webhook nor drop the billing
  notification — asserted as an ORDER (notify before telemetry), because the
  notification is unrecoverable once ``webhook_event_marker`` has claimed the
  event (a retry sees ``is_first=False``).

The structural pin for "no async body calls the blocking helper directly"
lives in ``tests/test_health_ready_nonblocking.py``
(``test_no_on_loop_control_plane_helper_calls``, inventory includes
``_track_analytics_event``); the ``best_effort`` op-set invariant lives in
``tests/test_control_plane_offload_3498.py``
(``test_best_effort_offload_sites_carry_the_flag``). This file adds the shape
pin that no direct call site of that helper sits ON the event loop — every
one lives in a declared lane, each bound to its dispatch mechanism.
"""

from __future__ import annotations

import ast
import asyncio
import json
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest

import tortoise.hosted_api as ha
import tortoise.monitoring as monitoring

REPO = Path(__file__).resolve().parent.parent
HOSTED_API = REPO / "tortoise" / "hosted_api.py"


# ── the emit runs off the loop ─────────────────────────────────────────────


class _ThreadRecordingClient:
    """Stands in for ``httpx.Client`` — records the THREAD of every POST.

    ``_track_analytics_event`` imports ``httpx`` lazily and resolves its client
    through the process-wide pool (``_analytics_http_client``, #4462), so
    patching the class is enough to observe WHERE the network call ran. A
    ``MainThread`` record is the defect.
    """

    call_threads: ClassVar[list[str]] = []
    posts: ClassVar[list[tuple[str, dict | None]]] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        type(self).call_threads.append(threading.current_thread().name)
        type(self).posts.append((url, kwargs.get("json")))

        class _Resp:
            status_code = 201  # 2xx → the delivered arm

        return _Resp()


# The sink every pooled-client test points at. ONE definition: `_prod_env`
# sets the env from it, and the reuse assertions scope their read to it — a
# second literal would let a drift empty the set they assert on, and then the
# failure message would blame POST counting instead of the drift (#13374).
_SINK_4015 = "https://analytics4015.supabase.co"


def _prod_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", _SINK_4015)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-4015")
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_TELEMETRY_STRICT", raising=False)


def test_analytics_emit_post_runs_off_main_thread(monkeypatch):
    """#4015 falsifier: the emit's HTTP call is not on ``MainThread``.

    Without the offload (the pre-#4352/#4015 shape — the helper called inline)
    the POST records ``MainThread`` and this fails. The record also pins WHICH
    pool: telemetry, never the auth-critical one.
    """
    _prod_env(monkeypatch)
    _ThreadRecordingClient.call_threads = []
    _ThreadRecordingClient.posts = []
    monkeypatch.setattr("httpx.Client", _ThreadRecordingClient)

    asyncio.run(ha._emit_analytics_off_loop(
        "org-4015", "artifact_copied", {"harness": "claude", "section": "a"}))

    threads = _ThreadRecordingClient.call_threads
    assert threads, "the analytics POST was never issued"
    assert all(t != "MainThread" for t in threads), (
        f"the analytics write ran on the event loop: {threads} (#4015)"
    )
    assert all(
        t.startswith(monitoring.CONTROL_PLANE_TELEMETRY_WORKER_NAME)
        for t in threads
    ), (
        f"the analytics emit used {threads} — it must use the dedicated "
        f"telemetry pool ({monitoring.CONTROL_PLANE_TELEMETRY_WORKER_NAME}), "
        "never an auth slot (#3498 review P1)"
    )
    url, payload = _ThreadRecordingClient.posts[-1]
    assert url.endswith("/rest/v1/analytics_events")
    assert payload["event_name"] == "artifact_copied"


def test_analytics_emit_is_never_raise_on_an_offload_failure(monkeypatch):
    """A missed wait bound (a saturated/wedged telemetry pool) is swallowed —
    telemetry must never gate the request path."""
    monkeypatch.setattr(monitoring, "CONTROL_PLANE_OFFLOAD_TIMEOUT_S", 0.05)

    def _slow(org_id, event_name, properties=None):
        time.sleep(0.4)

    monkeypatch.setattr(ha, "_track_analytics_event", _slow)

    async def _run():
        return await ha._emit_analytics_off_loop("org-4015", "event")

    assert asyncio.run(_run()) is None


def test_strict_registration_guard_still_escapes_the_entry_point(monkeypatch):
    """#3821 is preserved through the shared entry point: strict mode exists so
    a misregistered prop cannot be silently swallowed."""
    _prod_env(monkeypatch)
    monkeypatch.setenv("TORTOISE_TELEMETRY_STRICT", "1")

    async def _run():
        await ha._emit_analytics_off_loop(
            "org-4015", "not_a_registered_event", {"nope": 1})

    with pytest.raises(ha.UnregisteredTelemetryKey):
        asyncio.run(_run())


# ── the Stripe webhook's failure path ──────────────────────────────────────


def _stripe_request(payload: dict):
    """A real Starlette ``Request`` over a one-shot body — no TestClient, no
    lifespan, no DB: the webhook's seams are monkeypatched below."""
    from starlette.requests import Request

    raw = json.dumps(payload).encode()
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": "/webhooks/stripe",
        "raw_path": b"/webhooks/stripe", "query_string": b"",
        "headers": [(b"stripe-signature", b"t=1,v1=deadbeef"),
                    (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 443),
        "root_path": "",
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request(scope, receive)


class _Boom(RuntimeError):
    """A helper failure that is NOT an offload failure — it propagates
    through ``best_effort=True`` (which swallows only the seam's own
    ``ControlPlaneOffloadError``)."""


class _Rows:
    """The bare ``.result_set`` shape the registry queries are read through."""

    def __init__(self, rows):
        self.result_set = rows


class _FakeRegistry:
    """The selfhost lane's registry twin, keyed on the CYPHER the handler
    actually issues — so it records the real call order instead of assuming
    it. The tier read fails on demand."""

    def __init__(self, order: list[str], tier_raises: bool):
        self.order = order
        self.tier_raises = tier_raises

    def query(self, cypher, params=None):
        c = " ".join(cypher.split())
        if "t.tier" in c:
            self.order.append("tier")
            if "t.subscription_id" in c:
                # #17903 pre-state read (_stored_billing_state_for_webhook)
                # selects both columns; keep tier_raises bound to the
                # handler's own tier read so its before-the-claim ordering
                # stays falsifiable.
                return _Rows([("pro", None)])
            if self.tier_raises:
                raise _Boom("registry tier read failed")
            return _Rows([("pro",)])
        if c.startswith("MATCH (w:WebhookEvent"):
            self.order.append("claim")
            return _Rows([])  # never seen → first processing
        if c.startswith("CREATE (w:WebhookEvent"):
            self.order.append("claim-create")
            return _Rows([])
        raise AssertionError(f"unexpected registry cypher: {cypher!r}")


class _FakeRegistrySDK:
    def __init__(self, registry: _FakeRegistry):
        self._registry = registry

    def _get_registry(self):
        return self._registry


def _wire_stripe_webhook(monkeypatch, order: list[str], *,
                         analytics_raises=False, audit_raises=False,
                         tier_raises=False, registry_mode=False):
    """Drive ``webhooks_stripe`` to its first-processing block, with every
    seam stubbed and recorded into ``order``.

    Supabase mode is the default; ``registry_mode=True`` swaps the seam for a
    fake registry SDK (``ha._make_sdk``) so the SELFHOST branch is exercised
    instead — the lane whose ordering the Supabase tests cannot pin (#4459
    review P3)."""
    import tortoise.billing as billing
    import tortoise.notify as nt
    import tortoise.supabase_control as sc

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_4015")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")

    event = {
        "type": "checkout.session.completed",
        "id": "evt_4015",
        "data": {"object": {"client_reference_id": "org-4015",
                            "customer": "cus_4015", "subscription": "sub_4015"}},
    }
    monkeypatch.setattr(billing.StripeClient, "verify_webhook_signature",
                        lambda self, payload, sig: event)

    class _Cp:
        def query(self, *args, **kwargs):
            return []

    monkeypatch.setattr(sc, "get_control_plane", lambda: _Cp())
    monkeypatch.setattr(billing.StripeClient, "get_subscription",
                        lambda self, sub_id: {})
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: not registry_mode)

    def _marker(cp, event_id, etype):
        order.append("claim")
        return True  # first processing

    monkeypatch.setattr(sc, "webhook_event_marker", _marker)

    def _tier(cp, org_id):
        order.append("tier")
        if tier_raises:
            raise _Boom("orgs row read failed")
        return "pro"

    monkeypatch.setattr(sc, "org_tier", _tier)

    def _apply(sdk, org_id, event):  # sync: the handler to_threads it
        return ("billing_upgrade", org_id)

    monkeypatch.setattr(ha, "_webhook_apply_event", _apply)

    async def _audit(*a, **k):
        order.append("audit")
        if audit_raises:
            raise _Boom("audit DSN malformed")

    monkeypatch.setattr(ha, "_async_audit", _audit)

    def _notify(kind, org, details=None):
        order.append("notify")

    monkeypatch.setattr(nt, "notify_billing_event", _notify)

    def _emit(org_id, event_name, properties=None):
        order.append("analytics")
        if analytics_raises:
            raise _Boom("supabase unreachable")

    monkeypatch.setattr(ha, "_track_analytics_event", _emit)

    if registry_mode:
        # The registry (selfhost) branch reads the tier from the Teams node
        # and claims via the WebhookEvent node on the SAME registry handle,
        # so one fake covers the ordering question the test asks.
        registry = _FakeRegistry(order, tier_raises)
        monkeypatch.setattr(
            ha, "_make_sdk",
            lambda *, namespace=None, graph_name=None: _FakeRegistrySDK(registry))
    return event


def test_stripe_webhook_analytics_failure_does_not_500_or_drop_the_notification(
        monkeypatch):
    """#4015 AC3: a raising analytics emit must neither 500 the webhook nor
    drop the billing notification.

    The event is CLAIMED inside the handler, so a 500 is retried into
    ``is_first=False`` and every ``is_first``-gated side effect is lost
    forever. The ORDER assertion is the load-bearing one: the notification
    fires before the (failing) telemetry — reverting either the reorder or the
    fail-soft guard reddens this test (mutation-verified).
    """
    order: list[str] = []
    _wire_stripe_webhook(monkeypatch, order, analytics_raises=True)

    resp = asyncio.run(ha.webhooks_stripe(_stripe_request({})))

    assert resp.status_code == 200, (
        f"a telemetry failure 500'd the webhook: {resp.status_code} "
        f"{getattr(resp, 'body', b'')!r} (#4015)"
    )
    assert order.index("notify") < order.index("analytics"), (
        f"expected the billing notification BEFORE the telemetry attempt, "
        f"observed {order} — the notification is unrecoverable once the "
        "webhook event is claimed (#4015)"
    )
    assert "analytics" in order, (
        "the failing emit was never attempted — the guard is untested"
    )


def test_stripe_webhook_audit_failure_cannot_strand_the_notification(
        monkeypatch):
    """The sibling drop path the same reorder closes: ``_async_audit`` used to
    run BETWEEN the claim and the notification, so a raise there (e.g. a
    malformed ``TORTOISE_AUDIT_DSN``) 500'd the webhook and stranded the
    notification exactly as the analytics call did (#4015 review)."""
    order: list[str] = []
    _wire_stripe_webhook(monkeypatch, order, audit_raises=True)

    resp = asyncio.run(ha.webhooks_stripe(_stripe_request({})))

    assert resp.status_code == 200
    assert order.index("notify") < order.index("audit")
    assert order.index("audit") < order.index("analytics")


def test_stripe_webhook_tier_read_failure_leaves_the_event_unclaimed(
        monkeypatch):
    """The other post-claim drop path: a read taken AFTER the claim turns a
    transient control-plane blip into a permanent loss. The tier read now
    precedes the claim, so a failure leaves the event UNCLAIMED and Stripe's
    retry reprocesses it (the 500 itself is honest and retryable)."""
    order: list[str] = []
    _wire_stripe_webhook(monkeypatch, order, tier_raises=True)

    resp = asyncio.run(ha.webhooks_stripe(_stripe_request({})))

    assert resp.status_code == 500  # retryable, and nothing was consumed
    assert "claim" not in order, (
        f"the tier read failed but the event was already CLAIMED: {order} — a "
        "retry would see is_first=False and the notification is lost (#4015)"
    )
    assert "notify" not in order


def test_stripe_webhook_registry_tier_read_failure_leaves_the_event_unclaimed(
        monkeypatch):
    """The SELFHOST (registry) twin of the test above — the same reorder, in
    the OTHER branch (``is_supabase_enabled()`` false), which the Supabase
    seam wiring cannot reach (#4459 review P3).

    Both branches take the tier read BEFORE the claim; a passing Supabase
    test says nothing about the registry one, so moving the registry tier
    query back BELOW the ``seen_rows`` claim left every test green while
    reintroducing the defect: the ``WebhookEvent`` node is created, the tier
    read then raises, the route 500s, and Stripe's retry sees the event as
    already-seen — the notification is dropped permanently.

    The ``_FakeRegistry`` lets the #17903 pre-state billing read succeed and
    raises only on the handler's own tier read, so the ordering under test
    stays the one that can regress.

    RED (mutation): reorder the registry branch's tier query below the claim
    → ``claim``/``claim-create`` appear in ``order`` before the failure.
    """
    order: list[str] = []
    _wire_stripe_webhook(monkeypatch, order, tier_raises=True,
                         registry_mode=True)

    resp = asyncio.run(ha.webhooks_stripe(_stripe_request({})))

    assert resp.status_code == 500, (
        f"the registry-lane tier-read failure must surface as an honest, "
        f"retryable 500: {resp.status_code} {getattr(resp, 'body', b'')!r}"
    )
    assert "tier" in order, (
        "the registry-lane tier read was never attempted — the branch under "
        "test is not the one being exercised"
    )
    assert "claim" not in order and "claim-create" not in order, (
        f"the tier read failed but the event was already CLAIMED in the "
        f"registry lane: {order} — Stripe's retry would see it as seen and "
        f"the billing notification is lost forever (#4015)"
    )
    assert "notify" not in order, (
        f"no notification may fire off a failed tier read: {order}"
    )


def test_stripe_webhook_analytics_offload_failure_does_not_500(monkeypatch):
    """An OFFLOAD failure (missed bound / saturated telemetry pool) is
    swallowed by the seam itself (``best_effort=True``), so the webhook stays
    200 and the notification still fires. This pins the SEAM contract; the
    handler's own guard is falsified by the raising-emit test above.

    Deterministic: the worker signals an Event BEFORE it blocks, so the test
    never races thread-pool start-up against the 0.05 s bound (#4015 review).
    """
    order: list[str] = []
    started = threading.Event()
    _wire_stripe_webhook(monkeypatch, order)

    def _slow(org_id, event_name, properties=None):
        order.append("analytics")
        started.set()
        time.sleep(0.4)

    monkeypatch.setattr(ha, "_track_analytics_event", _slow)
    monkeypatch.setattr(monitoring, "CONTROL_PLANE_OFFLOAD_TIMEOUT_S", 0.05)

    resp = asyncio.run(ha.webhooks_stripe(_stripe_request({})))

    assert resp.status_code == 200
    # The offloaded worker genuinely STARTED (so this is the bound path, not a
    # refused submission) — asserted BEFORE the ordering check, because the
    # worker appends its marker on entry: waiting here is what makes the order
    # read deterministic under a loaded pool.
    assert started.wait(5.0), "the telemetry worker never started"
    assert order.index("notify") < order.index("analytics"), (
        f"the notification must fire before the telemetry attempt: {order}"
    )


# ── the shape pin: no direct call site may sit ON the event loop ───────────


def test_track_analytics_event_is_only_called_from_the_off_loop_entry_point():
    """#4015 AC1 (shape): every **direct-call** site of the blocking helper in
    ``hosted_api`` sits in a DECLARED off-loop lane, each bound to the dispatch
    mechanism that takes it off the loop — so the site is off-loop by
    construction rather than by argument. A direct call in any other function
    (the regression this issue exists for) fails here.

    Two lanes are declared (``declared_lanes`` below):

    * ``_emit_analytics_off_loop`` — the #4015 entry point, whose direct call
      must live INSIDE the callable the ``_cp_offload`` seam is handed, with
      ``best_effort=True``;
    * ``_write`` (nested in ``_emit_wait_bound_breach``) and
      ``_write_outcome`` (nested in ``_emit_wait_bound_outcome``) — main's #4412
      transport-wait-bound breach emit and #13173's abandoned-dispatch outcome
      emit. Both are SYNC and fire-and-forget, so they cannot await the async
      entry point; each dispatches to the SAME telemetry control-plane pool
      directly, which puts them off the request path by another route. The pin
      VERIFIES each lane's dispatch rather than trusting the lane's name.
    * ``_demand_record_write`` — #3514's coming-soon demand record. It cannot
      use the #4015 entry point because that seam is ``best_effort`` and returns
      ``None``, while R2 requires the write's OUTCOME (a failed record must
      answer 503 and send no ping). So it hands ``_cp_offload`` its own
      ``pool="telemetry"`` callable and awaits the result — a third off-loop
      route, and one whose dispatch is VERIFIED below exactly like ``_write``'s
      (the direct call must sit inside the ``_cp_offload`` callable).

    The two halves are BOUND (#4015 review): asserting only that the helper
    contains SOME ``_cp_offload(..., best_effort=True)`` call left a mutation
    green — moving the direct call out of the lambda while keeping a dummy
    ``_cp_offload(lambda: None, ...)`` put the blocking POST back on the loop.

    The lane CHECK itself is not a bare name-based escape hatch: declaring
    ``_write`` only admits a direct call there, and the lane's own dispatch to
    the telemetry pool is asserted separately below. main's #4412 added that
    second OFF-loop lane; this pin forbids an ON-loop direct call, which is the
    defect #4015 names — it does not forbid a second off-loop route.

    Out of this pin's scope by design: the remaining partial-application lane —
    ``mcp_server``'s retained emitter — which carries its own off-loop
    guarantee and is pinned by its own test. #4468 moved the capture-cost lane
    onto the shared entry point above, so it is covered by this pin now.

    The ``best_effort=True`` half is co-owned by
    ``tests/test_control_plane_offload_3498.py::test_best_effort_offload_sites_carry_the_flag``
    (which also pins the op-set invariant); this one additionally binds the
    flag to the same call site.
    """
    tree = ast.parse(HOSTED_API.read_text())
    parents = {child: parent for parent in ast.walk(tree)
               for child in ast.iter_child_nodes(parent)}

    def _nearest_func(node):
        cur = parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return cur
            cur = parents.get(cur)
        return None

    # ONE walk of the module: a call nested in an inner def is attributed to
    # that inner def exactly once (the previous double walk counted it twice).
    direct = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Name)
              and n.func.id == "_track_analytics_event"]
    assert direct, "_track_analytics_event is no longer called at all?"

    # Declared off-loop lanes (see the docstring). A direct call whose
    # ENCLOSING function is not one of these is an undeclared emit — the
    # on-loop regression #4015 exists for.
    declared_lanes = {"_emit_analytics_off_loop", "_write",
                      "_write_outcome", "_demand_record_write"}
    sites_by_lane: dict = {}
    for _node in direct:
        sites_by_lane.setdefault(
            getattr(_nearest_func(_node), "name", None), []).append(_node)
    undeclared = sorted(set(sites_by_lane) - declared_lanes)
    assert not undeclared, (
        "analytics emit(s) outside every declared off-loop lane — "
        "_track_analytics_event is called from: "
        f"{[(name, [n.lineno for n in nodes]) for name, nodes in sites_by_lane.items()]}"
        f"; undeclared lane(s): {undeclared} (#4015)"
    )
    assert "_emit_analytics_off_loop" in sites_by_lane, (
        "the #4015 off-loop entry point no longer emits at all (#4015)"
    )
    assert len(sites_by_lane["_emit_analytics_off_loop"]) == 1, (
        "_emit_analytics_off_loop must contain exactly ONE direct "
        "_track_analytics_event call: "
        f"{[n.lineno for n in sites_by_lane['_emit_analytics_off_loop']]}"
    )
    site = sites_by_lane["_emit_analytics_off_loop"][0]
    enclosing = _nearest_func(site)
    assert enclosing is not None and enclosing.name == "_emit_analytics_off_loop", (
        f"the direct call site is in {getattr(enclosing, 'name', 'module')!r} "
        f"(line {site.lineno}) — it must be the off-loop entry point (#4015)"
    )

    # ... and it must be INSIDE the callable the seam is handed.
    offloads = [
        n for n in ast.walk(enclosing)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name) and n.func.id == "_cp_offload"
    ]
    assert len(offloads) == 1, (
        "_emit_analytics_off_loop must offload EXACTLY one call — the blocking "
        f"POST is otherwise back on the event loop (#4015): {len(offloads)} found"
    )
    offload = offloads[0]
    assert offload.args and isinstance(offload.args[0], (ast.Lambda, ast.Name)), (
        "the _cp_offload argument is not an offloaded callable (#4015)"
    )
    assert any(node is site for node in ast.walk(offload.args[0])), (
        "the direct _track_analytics_event call is NOT inside the _cp_offload "
        "callable — an inline emit plus a dummy _cp_offload would leave the "
        "blocking POST on the event loop (#4015)"
    )
    kwargs = {kw.arg: kw.value for kw in offload.keywords}
    assert (isinstance(kwargs.get("best_effort"), ast.Constant)
            and kwargs["best_effort"].value is True), (
        "the analytics emit lost best_effort=True — telemetry would be able "
        "to fail a request (#3498 review P1)"
    )

    # The second declared lane's off-loop guarantee (main's #4412): its direct
    # call must be SUBMITTED to the telemetry control-plane worker pool. Without
    # this, `declared_lanes` would be a bare name-based escape hatch.
    for lane in ("_write", "_write_outcome"):
        if lane not in sites_by_lane:
            continue
        assert len(sites_by_lane[lane]) == 1, (
            f"the `{lane}` telemetry lane must hold exactly one direct call: "
            f"{[n.lineno for n in sites_by_lane[lane]]}"
        )
        write_fn = _nearest_func(sites_by_lane[lane][0])
        lane_fn = parents.get(write_fn)
        while lane_fn is not None and not isinstance(
                lane_fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lane_fn = parents.get(lane_fn)
        assert lane_fn is not None, (
            f"the `{lane}` telemetry lane is not nested in a lane function "
            "(#4015)"
        )
        submit_calls = [
            c for c in ast.walk(lane_fn)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute) and c.func.attr == "submit"
        ]
        assert any(
            isinstance(c.func.value, ast.Call)
            and isinstance(c.func.value.func, ast.Name)
            and c.func.value.func.id == "control_plane_worker"
            and c.func.value.args
            and isinstance(c.func.value.args[0], ast.Constant)
            and c.func.value.args[0].value == "telemetry"
            for c in submit_calls
        ), (
            f"the `{lane}` analytics lane in {lane_fn.name!r} is not dispatched "
            "to the telemetry control-plane pool — the blocking POST could be "
            "back on the event loop (#4015)"
        )

    # The third declared lane's off-loop guarantee (#3514): like the first, its
    # direct call must sit INSIDE the callable the offload seam is handed — an
    # inline emit plus a dummy `_cp_offload(lambda: None, ...)` would put the
    # blocking POST back on the loop while the lane name still read as declared.
    if "_demand_record_write" in sites_by_lane:
        assert len(sites_by_lane["_demand_record_write"]) == 1, (
            "the `_demand_record_write` lane must hold exactly one direct "
            f"call: {[n.lineno for n in sites_by_lane['_demand_record_write']]}"
        )
        demand_site = sites_by_lane["_demand_record_write"][0]
        demand_lane = _nearest_func(demand_site)
        demand_offloads = [
            n for n in ast.walk(demand_lane)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name) and n.func.id == "_cp_offload"
        ]
        assert len(demand_offloads) == 1, (
            "`_demand_record_write` must offload EXACTLY one call — the "
            f"blocking POST is otherwise back on the event loop: "
            f"{len(demand_offloads)} found (#3514)"
        )
        assert any(node is demand_site
                   for node in ast.walk(demand_offloads[0].args[0])), (
            "the demand record's direct _track_analytics_event call is NOT "
            "inside the _cp_offload callable (#3514)"
        )


# ── #4462: the pooled client is REUSED, not rebuilt per emit ────────────────
#
# `_track_analytics_event` used to build a fresh `httpx.Client(timeout=5)` per
# event. These tests assert the property that makes the change REAL — the SAME
# client instance serves every later emit, and is never closed underneath them
# — rather than merely that some client exists. Revert the pooling (construct
# per call) and the first reddens with two constructions; put a `with` around
# the shared client and it reddens with a close between emits.


class _PooledRecordingClient:
    """Records construction, POST and close separately, so a test can tell
    "one client built and KEPT" from "one client built and closed" (what a
    ``with`` around a shared client would do), and keeps ONE record per POST —
    its url, payload, thread and the client that served it — in a single
    append, so a concurrent poster cannot leave one entry's fields describing
    three different POSTs (#13374).

    ⛔ ``instances`` is a PROCESS-GLOBAL list, and the pooled client is a
    process-wide cache (``ha._ANALYTICS_HTTP_CACHE``): any OTHER emitter alive
    in the same shard process that builds a client inside a test's window
    appends to it. Gating on ``len(instances)`` therefore reds a HEALTHY pool
    and blames reuse for a construction the test never made — three distinct
    shard reds on main, each passing serially and locally (#13374). The reuse
    gates read ``calls`` instead; ``instances`` is kept because the cache-key
    tests assert on it and because the construction count is still useful
    DIAGNOSTIC evidence in a failure message.

    ⚠️ WHY THESE GATES PIN THE CACHE KEY. The pool's cache is SINGLE-SLOT
    (``_ANALYTICS_HTTP_CACHE`` is ``{"key", "client"}`` and a different key
    REPLACES the entry), so a foreign emitter with a DIFFERENT sink key landing
    BETWEEN the two emits supersedes this test's client and makes the second
    emit legitimately build a new one. From inside the test that is
    indistinguishable from a per-emit rebuild — both give two clients for two
    POSTs — so no read of the POSTs can attribute it. The two reuse tests
    therefore pin ``_analytics_http_key`` for their window, which removes the
    supersede path entirely: the key cannot change, so a second client can only
    mean the pool rebuilt. Key derivation is not what those two tests measure
    (the sibling ``test_pooled_client_rebuilds_on_cache_key_change…`` pins it),
    and the output-shaped reuse pin
    (``test_pooled_client_reuses_one_tcp_connection_across_emits``, which counts
    accepted TCP connections to its own loopback server) does not pin the key
    either — so a key regression still reds there.
    """

    instances: ClassVar[list] = []
    # One record per POST, appended as a SINGLE tuple — (url, payload, thread,
    # client). The client is the OBJECT, never ``id()``: ids are only distinct
    # while both objects are alive, so an id-based gate would silently pass a
    # per-emit rebuild if nothing else retained the earlier clients.
    calls: ClassVar[list] = []
    closes: ClassVar[int] = 0
    exits: ClassVar[int] = 0

    def __init__(self, *args, **kwargs):
        type(self).instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        type(self).exits += 1
        return False

    def post(self, url, **kwargs):
        # ONE append: a concurrent poster cannot split the record.
        type(self).calls.append(
            (url, kwargs.get("json"), threading.current_thread().name, self))

        class _Resp:
            status_code = 201

        return _Resp()

    def close(self):
        type(self).closes += 1


def _record_pooled_client(monkeypatch):
    _PooledRecordingClient.instances = []
    _PooledRecordingClient.calls = []
    _PooledRecordingClient.closes = 0
    _PooledRecordingClient.exits = 0
    monkeypatch.setattr("httpx.Client", _PooledRecordingClient)
    return _PooledRecordingClient


def _pin_cache_key(monkeypatch):
    """Pin the pool's cache key for this test's window (#13374).

    The pool's cache is single-slot, so a foreign emitter with a different sink
    key landing between two emits SUPERSEDES this test's client and makes the
    next emit build a new one — a healthy pool that reads, from the POSTs
    alone, exactly like a per-emit rebuild. Pinning the key removes that
    supersede path, so "a second client" can only mean "the pool rebuilt".

    This deliberately does not weaken what the reuse tests pin: the key
    derivation has its own test
    (``test_pooled_client_rebuilds_on_cache_key_change_*``), and the
    output-shaped reuse pin counts TCP connections without pinning the key.
    """
    monkeypatch.setattr(ha, "_analytics_http_key",
                        lambda _url, _key: ("pinned-by-13374",))


def _own_emits(rec, event_name, org_id="org-4462"):
    """This test's own POSTs — this org, this event, this sink — as
    ``[(thread, client)]``.

    The scoping is what makes the read attributable: a construction that never
    POSTs is not an emit at all, and another emitter's POST differs in its sink
    (a straggler carrying its own url), in its event name, or in its org (the
    ``__sink_canary__`` tick) — so it is not counted as one of the two
    (#13374). An emit that IS this org/event/sink yet was served by another
    client still shows up here: that is the regression these tests catch.

    ⚠️ The one shape this cannot separate: a foreign emit of the SAME org, the
    SAME event name and the SAME sink inside the window is, by every field a
    POST carries, one of ours. Nothing in the payload distinguishes it, so it
    would be counted — narrow, and unobserved to date.
    """
    return [(thread, client) for (url, payload, thread, client) in rec.calls
            if url.startswith(_SINK_4015)
            and (payload or {}).get("org_id") == org_id
            and (payload or {}).get("event_name") == event_name]


def test_pooled_client_is_reused_and_not_closed_between_emits(monkeypatch):
    """#4462 falsifier: ONE client, kept across emits.

    Mutation 1 (construct per call, the pre-#4462 shape) → the two POSTs are
    served by TWO DIFFERENT clients.
    Mutation 2 (wrap the shared client in ``with``) → ``exits`` is 1 after the
    first emit and the second pays a fresh handshake.

    The gate is per-POST client identity, not ``len(instances)``: the latter
    also counts a client built by any other emitter alive in the same shard
    process, which reds a healthy pool (#13374). The cache key is pinned for
    this window (``_pin_cache_key``), so the single-slot cache cannot be
    superseded under the test either.
    """
    _prod_env(monkeypatch)
    _pin_cache_key(monkeypatch)
    rec = _record_pooled_client(monkeypatch)

    first = ha._track_analytics_event("org-4462", "capture_cost", {"calls": 1})
    second = ha._track_analytics_event("org-4462", "capture_cost", {"calls": 2})

    assert first == second == "supabase", (first, second)
    mine = _own_emits(rec, "capture_cost")
    assert len(mine) == 2, (
        f"each emit must still issue exactly one POST: {rec.calls}")
    clients = {client for _thread, client in mine}
    assert len(clients) == 1, (
        f"the two emits were served by {len(clients)} different clients — the "
        "client is being rebuilt per event, which is the defect #4462 fixes "
        f"(constructions seen in this process: {len(rec.instances)})"
    )
    assert rec.exits == 0, (
        "the shared client was used as a context manager, so the first emit "
        "CLOSED it — every later emit would pay a fresh handshake (#4462)"
    )
    assert rec.closes == 0, "the shared client was closed between emits (#4462)"


def test_pooled_emit_reuses_one_client_off_the_event_loop(monkeypatch):
    """The two properties together: two off-loop emits share ONE client, and
    both POSTs run on the dedicated telemetry pool, never ``MainThread``.

    Pins that reuse did not come at the cost of the #4015 off-loop contract.
    The reuse half is per-POST client identity (not ``len(instances)``, which
    any other emitter in this process inflates), with the cache key pinned for
    the window so the single-slot cache cannot be superseded under it.
    """
    _prod_env(monkeypatch)
    _pin_cache_key(monkeypatch)
    rec = _record_pooled_client(monkeypatch)

    async def _twice():
        await ha._emit_analytics_off_loop(
            "org-4462", "artifact_copied", {"harness": "claude", "section": "a"})
        await ha._emit_analytics_off_loop(
            "org-4462", "artifact_copied", {"harness": "claude", "section": "b"})

    asyncio.run(_twice())

    mine = _own_emits(rec, "artifact_copied")
    assert len(mine) == 2, (
        f"each off-loop emit must issue exactly one POST: {rec.calls}")
    # Per-POST client identity, not ``len(instances)``: the pool is a
    # process-wide cache, so a construction by any OTHER emitter alive in this
    # shard process inflates a global count while both of these POSTs were
    # still served by one client (#13374 — the red this replaced).
    clients = {client for _thread, client in mine}
    assert len(clients) == 1, (
        f"the two off-loop emits were served by {len(clients)} different "
        "clients — the pool is not being reused across the telemetry workers "
        f"(#4462); constructions seen in this process: {len(rec.instances)}"
    )
    threads = [thread for thread, _client in mine]
    assert all(t != "MainThread" for t in threads), (
        f"the pooled analytics emit ran on the event loop: {threads}"
    )
    assert all(
        t.startswith(monitoring.CONTROL_PLANE_TELEMETRY_WORKER_NAME)
        for t in threads
    ), (
        f"the pooled emit ran on {threads} — it must stay on the "
        f"telemetry pool ({monitoring.CONTROL_PLANE_TELEMETRY_WORKER_NAME})"
    )


def test_half_configured_env_builds_no_pooled_client(monkeypatch, tmp_path):
    """The lifecycle is lazy and gated on ``configured``: a HALF-configured env
    (URL but no key) must build NO client at all and still degrade to the JSONL
    (#3677/#3820).

    Mutation: construct the client unconditionally → ``instances`` is non-empty
    (and a process with no Supabase key holds a pool it can never use).
    """
    monkeypatch.setenv("SUPABASE_URL", "https://analytics4462.supabase.co")
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    rec = _record_pooled_client(monkeypatch)

    outcome = ha._track_analytics_event("org-4462", "capture_cost", {"calls": 1})

    assert rec.instances == [], (
        "a pooled client was constructed for a half-configured env — the "
        "client must be lazy and gated on `configured` (#3677/#3820)"
    )
    assert outcome == "fallback", outcome
    assert (tmp_path / "analytics_fallback.jsonl").exists(), (
        "the half-configured event did not reach the JSONL fallback"
    )


def test_pooled_client_post_failure_is_never_raise(monkeypatch):
    """A POOLED client whose POST raises must still not escape the sink: the
    never-raise contract survives the lifetime change (#4462).

    Mutation: drop the ``except Exception`` around the pooled call → this
    raises instead of returning a terminal outcome.
    """
    _prod_env(monkeypatch)

    class _Boom(_PooledRecordingClient):
        def post(self, url, **kwargs):
            raise RuntimeError("supabase unreachable")

    monkeypatch.setattr("httpx.Client", _Boom)

    outcome = ha._track_analytics_event("org-4462", "capture_cost", {"calls": 1})

    assert outcome == "fallback", outcome
    assert outcome in ha._ANALYTICS_OUTCOMES


def test_analytics_http_reset_closes_and_drops_the_cached_client(monkeypatch):
    """The test/ops lifetime seam actually closes AND drops — the property
    that makes it a reset rather than a leak.

    Mutation: clear the cache without closing → ``closes`` stays 0.
    """
    _prod_env(monkeypatch)
    rec = _record_pooled_client(monkeypatch)

    first = ha._analytics_http_client("https://analytics4462.supabase.co", "k")
    ha._analytics_http_reset()

    assert rec.closes == 1, "reset did not close the cached client (#4462)"
    second = ha._analytics_http_client("https://analytics4462.supabase.co", "k")
    assert second is not first, "reset did not drop the cached client (#4462)"


def test_pooled_client_rebuilds_on_cache_key_change_without_closing_the_superseded(
        monkeypatch):
    """Each cache-key element forces a FRESH client on its own, and the
    superseded one is DROPPED, never closed — an in-flight emitter may still
    hold it, and closing a pool under a live request is the #4608 class.

    Mutation A: return the cached client regardless of key → one construction
    instead of four (a pool warmed for the old configuration serves the new).
    Mutation B: drop ``url``, ``key`` OR the timeout from
    ``_analytics_http_key`` → that element no longer forces a rebuild.
    Mutation C: close the superseded client → ``closes`` is 3 (one per
    supersession), not 0.
    """
    _prod_env(monkeypatch)
    rec = _record_pooled_client(monkeypatch)

    first = ha._analytics_http_client("https://a4462.supabase.co", "k1")
    same = ha._analytics_http_client("https://a4462.supabase.co", "k1")
    # Vary each element while the OTHERS are held constant, so a regression
    # that drops one from ``_analytics_http_key`` cannot be masked by a change
    # to another (varying the key only after a URL change would still rebuild).
    by_key = ha._analytics_http_client("https://a4462.supabase.co", "k2")
    by_url = ha._analytics_http_client("https://b4462.supabase.co", "k2")
    # The remaining cache-key element is the POST timeout (a module constant,
    # so a test is the only place it can change).
    monkeypatch.setattr(ha, "_ANALYTICS_POST_TIMEOUT_S", 3.5)
    by_timeout = ha._analytics_http_client("https://b4462.supabase.co", "k2")

    assert same is first, "an unchanged key must reuse the cached client"
    assert len(rec.instances) == 4, (
        f"changing the url, the service key or the timeout built "
        f"{len(rec.instances)} clients — each element must force exactly one "
        "rebuild")
    assert (by_key is not first and by_url is not by_key
            and by_timeout is not by_url), (by_key, by_url, by_timeout)
    assert rec.closes == 0, (
        "the superseded client was CLOSED while an in-flight emitter may "
        "still hold it — the #4608 class, not re-derived here (#4462)"
    )


def test_pooled_client_reuses_one_tcp_connection_across_emits(monkeypatch):
    """#4462 MEASURED: five sequential emits open ONE real TCP connection.

    This is the mechanism the change buys, counted on a real loopback socket
    rather than asserted about an object — a per-call client opens five. It
    also documents the bound the plan states honestly: reuse holds because the
    emits arrive inside httpx's 5 s ``keepalive_expiry`` window (a burst);
    sparser emits pay a handshake each. No external network is touched.

    Mutation: revert to a per-call client → ``accepted`` is 5.
    """
    import http.server
    import socketserver

    accepted: list = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # else the server closes per request

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    class _Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        # A client that is NOT reused leaves its connection open; without these
        # the handler thread blocks in readline() and server_close() joins it,
        # turning the mutation's assertion failure into a HANG. Daemon threads
        # plus no block-on-close keeps teardown prompt either way.
        daemon_threads = True
        block_on_close = False

        def get_request(self):
            conn, addr = super().get_request()
            accepted.append(addr)
            return conn, addr

    server = _Server(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv(
            "SUPABASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-4462")
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        for i in range(5):
            assert ha._track_analytics_event(
                "org-4462", "capture_cost", {"calls": i}) == "supabase"
        assert len(accepted) == 1, (
            f"{len(accepted)} TCP connections for 5 sequential emits — the "
            "pooled client is not reusing its connection (#4462)"
        )
    finally:
        ha._analytics_http_reset()
        server.shutdown()
        server.server_close()
