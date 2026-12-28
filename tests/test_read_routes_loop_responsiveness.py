"""#3718 residual 2 — the REST graph-READ handlers must not run sync FalkorDB I/O on the loop.

The defect these tests pin (the read half of #3718; the write half shipped in
PR #3772): the read handlers in ``tortoise/hosted_api.py`` are ``async def``
routes that called the SYNCHRONOUS TortoiseSDK in their coroutine bodies.
``TortoiseSDK`` → ``FalkorProjection`` → ``falkordb`` 1.6.2 is a blocking
socket client, and the app runs ONE uvicorn worker, so one slow graph read
froze the process's single event loop — and with it every concurrent request,
the capture path included. The registry reads (``_get_registry().query``) are
the same class: they share the data-plane connection (see
``TortoiseSDK._get_registry``'s docstring).

Measured analogues for the writes (recorded on #3718): 5 inline writes produced
ONE loop tick (max gap 231.4 ms); the identical calls off-loaded produced 120
ticks (p50 1.42 ms). A read is the same ~35 ms embedded round trip.

These tests assert the INVARIANT, not the mechanism: while the read is blocked,
the loop keeps ticking AND a concurrent trivial request is answered INSIDE the
read's blocking window. A future refactor that puts the read back on the loop
fails here regardless of how it is written. The ``ran_on_loop`` assertion is
the direct mechanism check — the call's own view of the loop (a worker thread
has no running loop), not a source grep for ``to_thread``.

Mechanism under test (same as the write handlers): the short (~35 ms) sync
FalkorDB read goes through ``await asyncio.to_thread(...)``, the file's house
style (the ``/v1/search`` / ``/v1/topics/{t}/summary`` precedent), with the
``_get_proj()`` / ``_get_registry()`` attach riding the SAME hand-off so the
first (connect) request is not the one that blocks.

WHY THE PROBE IS REQUEST-SCOPED — ``_get_proj`` is not a request-only seam: the
boot sweeps run it on a daemon worker thread (``run_on_daemon_worker``,
``tortoise-boot-sweep``), and patching the CLASS method naively picked up those
calls, corrupting the measured window (reproduced: ``thread='tortoise-boot-sweep'``
in the recorded state). The probe below therefore records only SDK instances the
REQUEST created WHILE ITS WINDOW WAS OPEN (``state["active"]``, on whichever
thread does the work — the shape the dataplane sibling has used since #4660),
plus main-thread builds, and delegates every other call untouched. Ownership by
main thread alone would stop observing exactly the bodies the #4660 construction
burn-down moves to a worker (#3718), and their attach assertions would pass
vacuously.

A WINDOW ALONE IS NOT ENOUGH, though: the sweeps are armed from ``_lifespan``
at fixture entry and ``_sweep_events`` / ``_sweep_invite_ghosts`` construct AND
attach as ADJACENT statements on their daemon thread, so one firing inside an
open window would be owned — which re-admits exactly the corruption recorded
above for the one caller the probe was scoped to exclude. The window half is
therefore CLOSED to the background sweep lanes by thread name
(``_BACKGROUND_SDK_THREAD_PREFIXES``) and stays open to every thread the
request itself works on (``asyncio.to_thread``'s executor, the ``graph`` pool).
``test_probe_does_not_own_a_background_sweep_built_inside_the_window`` pins
both halves.

SCOPE — the handlers converted in this change (the read-only FalkorDB class):
``list_points``, ``get_point``, ``org_info``, ``list_sessions``,
``get_session_detail``, ``dream_health`` (graph) and ``list_api_keys``,
``list_members``, ``list_pending_invites_for_me`` (registry), plus the hot
onboarding PATCH's read (``patch_onboarding_state``) and the public invite-info
read (``invite_info``, ``GET /v1/invites/info``). ``invite_info``'s reads are
off-loaded too — the registry legs via ``asyncio.to_thread``, the Supabase
control-plane legs via ``_cp_offload`` — so it is no longer in
``_KNOWN_INLINE_ROUTE_RESIDUAL``. ``list_my_orgs`` (``GET /v1/organizations``,
the switcher every client reads on app load) joined it in the #3718 burn-down,
for its LISTING half only: the per-org graph listings now run OFF the loop in
chunks on the MODE's lane — registry → ``_graph_offload``,
``_GRAPH_LIST_OFFLOAD_CHUNK`` orgs per submission, reading the
process-lifetime ``_registry_anchor()`` (no per-org construction in the
worker); Supabase → ``_cp_offload``, ``_GRAPH_LIST_CONTROL_PLANE_CHUNK`` orgs,
a PostgREST read that builds NO graph handle at all. So the route body left the
declared residual for ``_OFFLOADED_ASYNC_BODIES``. The one anchor build on the
REGISTRY path belongs to ``_org_node``, which stays inline and declared here.
Its membership scan and per-org Team read stay inline — #2446 records a
thread-dependence MEASURED on `_membership_role`'s read, and these two are the
same registry-read class by inference (the relay there marks it) — so
``_user_memberships`` and ``_org_node`` REMAIN in
``_KNOWN_INLINE_HELPER_RESIDUAL``. EVERY OTHER async body in
the module that still runs sync FalkorDB I/O inline is enumerated in
``_KNOWN_INLINE_ROUTE_RESIDUAL`` / ``_KNOWN_INLINE_HELPER_RESIDUAL`` below —
that is the declared, non-silent residual (it includes the per-request
``get_current_org`` auth dependency and ``_capture_session_impl`` /
``_report_capture``). The AST pin
fails on a NEW inline site, which is the "the class cannot silently return"
guard; the residual is burned down under #3718 (kept open via #2924).

#4660 — the pin used to see ONE class of seam. ``_GRAPH_SEAM_CALLEES`` covers
the graph reads/attaches, but NOT SDK CONSTRUCTION, which is likewise blocking:
in embedded mode ``_make_sdk`` runs ``_anchor_usable``'s probe query and, on an
anchor miss, an eager ``TortoiseSDK(...)`` connect that holds the socket. The pin
therefore passed while four bodies that PR #4645 claimed to have off-loaded still
built their SDK on the loop — a reviewer reading the module was what caught it.
The scan now reports BOTH classes (``_inline_seam_hits``) as separate lists, and
the construction residual is declared in
``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION``. The behavioural half
(``sdk_built_on_loop``) lives in the dataplane file, because that probe is
window-scoped and so can see the construction a sync wrapper hides from any
source scan — and, since #3718's construction burn-down, in THIS file too
(``test_read_route_construction_is_offloaded``), so every read body converted
**in this #3718 construction burn-down** is pinned behaviourally as well as
structurally (``len(_CONSTRUCTION_OFFLOADED_READS)`` — the count is derived,
not restated here). This is NOT every off-loaded read construction in the
module: ``events_poll`` and the two context-subscription reads also submit
their construction to the ``graph`` pool and sit in none of this file's
declared sets. ``events_poll`` HAS a behavioural pin — construction thread
affinity — in
``tests/test_graph_write_loop_responsiveness.py::test_write_preamble_graph_helpers_run_off_the_loop``
(its ``events`` endpoint). The two context-subscription reads lack a
BEHAVIOURAL (thread-affinity) pin; their construction is still covered
STRUCTURALLY — both are absent from every declared residual set, so
``test_graph_io_is_offloaded`` reds if either goes back inline. See the
`_graph_unavailable` docstring in ``tortoise/hosted_api.py``.

FLAKE NOTE — the embedded-redislite fixture is not hermetic under this harness
(#3653/#3685, the same note the write-responsiveness file carries): a
redislite server's tempdir can vanish while a live client still holds it, so a
run can die with ``redis.ConnectionError: .../redis.socket: No such file``.
Re-run before treating such a failure as a regression.
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import os
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

# Shared nested-def-on-loop walkers (#4625 review) — one home for both guards,
# so Guard A's blindness to an invoked local closure cannot drift back in.
from tests._loop_ast import callee_name as _callee_name
from tests._loop_ast import nested_defs_invoked_on_loop as _nested_defs_invoked_on_loop
from tests._loop_ast import offload_boundary_eager_children as _offload_boundary_eager_children

# The authenticated TestClient fixture (temp-DB SDK patching + the module-level
# env the app needs on import). Imported for the fixture, not for the tests.
from tests.test_hosted_api import TEST_ORG_ID
from tests.test_hosted_api import client as client
from tortoise.sdk import TortoiseSDK

HOSTED_API = Path(__file__).resolve().parent.parent / "tortoise" / "hosted_api.py"
SENSE_MAKING_ROUTES = (
    Path(__file__).resolve().parent.parent / "tortoise" / "sense_making_routes.py"
)

# A stall long enough to be unambiguous, short enough to keep CI quick. It is
# also the TIMEOUT on the condition wait below, so it bounds the run.
STALL_S = 2.0
# The loop's own tick period — the poll interval the driver uses while it waits
# for the request to reach the blocking call. NOT a sample rate for measuring the
# stall: a wall-clock tick count measures the HOST's scheduler as much as this
# code (see `test_read_route_does_not_freeze_the_event_loop`).
TICK_S = 0.02

_SEEDED_POINT = "read-loop-3718-point"
_SEEDED_SESSION = "read-loop-3718-session"
_READ_LANE_SUBSCRIPTION = "read-loop-subscription"
_READ_LANE_TRASH_GRAPH = "read-loop-trash"
# The public invite-info read (#3718): its registry lookup iterates pending
# ``Invitation`` rows and verifies the presented token against ``token_hash``,
# so a seeded pending invite + its Team is what makes the handler reach its
# read at all.
_SEEDED_INVITE_TOKEN = "read-loop-3718-invite-token"
_SEEDED_INVITE_ORG = "read-loop-3718-invite-org"
# The switcher's seeded default graph — asserted on the response's
# `default_graph_id`, which is the ONE field the N+1→batched lookup rewrite
# feeds per row (#3718).
_SEEDED_DEFAULT_GRAPH_ID = f"{_SEEDED_INVITE_ORG}-default"
# Enough extra orgs that the listing spans MORE than one
# `_GRAPH_LIST_OFFLOAD_CHUNK` submission, so the chunk loop is actually walked.
MULTI_ORG_COUNT = 9


def _seed_read_surface():
    """Seed a Point, a Session, a pending invite + its Team, and WARM the
    embedded anchors.

    Warming matters only for EMBEDDED-SERVER liveness: ``_make_sdk`` eagerly
    connects a brand-new keepalive anchor so the redislite server survives
    between requests. That eager connect is NOT observable by the probe below —
    the anchor is a direct ``TortoiseSDK(...)`` inside ``_make_sdk``, never the
    object ``_make_sdk`` returns, so the request-scoped ownership gate already
    excludes it. Warming both namespaces simply keeps the embedded daemon up.
    """
    import tortoise.hosted_api as ha_mod

    sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
    try:
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (p:Point {id:$id, content:'seed', pointKind:'statement'})",
            params={"id": _SEEDED_POINT},
        )
        proj.g.query(
            "CREATE (s:Session {id:$id, created_at:'2026-01-01T00:00:00Z', "
            "turn_count:0})",
            params={"id": _SEEDED_SESSION},
        )
    finally:
        sdk.close()
    reg = ha_mod._make_sdk(namespace="registry")
    try:
        reg._get_registry()  # warm the registry graph + its indexes
        from tortoise.auth import hash_api_key as _hash
        reg._get_registry().query(
            "CREATE (t:Team {id:$tid, name:$tname})",
            params={"tid": _SEEDED_INVITE_ORG,
                    "tname": "read-loop-3718-team"},
        )
        reg._get_registry().query(
            "CREATE (i:Invitation {id:'read-loop-3718-invite', org_id:$tid, "
            "email:'invitee@example.com', role:'member', token_hash:$th, "
            "inviter_email:'owner@example.com', expires_at:null, "
            "accepted_at:null, status:'pending'})",
            params={"tid": _SEEDED_INVITE_ORG,
                    "th": _hash(_SEEDED_INVITE_TOKEN)},
        )
    finally:
        reg.close()


# label, request kwargs — one case per converted READ handler (the onboarding
# PATCH is asserted by the AST pin; its request path needs a full onboarding
# state fixture, a different test's lane). `url` (not `path`) is the httpx kwarg.
_READ_CASES = [
    ("points-list", "list_points",
     lambda: {"method": "GET", "url": "/v1/points"}),
    ("point-get", "get_point",
     lambda: {"method": "GET", "url": f"/v1/points/{_SEEDED_POINT}"}),
    ("dream-health", "dream_health",
     lambda: {"method": "GET", "url": "/v1/dream/health"}),
    ("team", "org_info",
     lambda: {"method": "GET", "url": "/v1/team"}),
    ("sessions-list", "list_sessions",
     lambda: {"method": "GET", "url": "/v1/sessions"}),
    ("session-get", "get_session_detail",
     lambda: {"method": "GET", "url": f"/v1/sessions/{_SEEDED_SESSION}"}),
    ("team-keys", "list_api_keys",
     lambda: {"method": "GET", "url": "/v1/team/keys"}),
    ("members", "list_members",
     lambda: {"method": "GET",
              "url": f"/v1/organizations/{TEST_ORG_ID}/members"}),
    ("invites-pending", "list_pending_invites_for_me",
     lambda: {"method": "GET", "url": "/v1/invites/pending"}),
    ("invite-info", "invite_info",
     lambda: {"method": "GET",
              "url": f"/v1/invites/info?token={_SEEDED_INVITE_TOKEN}"}),
    # #3718 (construction burn-down, second batch): four more DATA-plane read
    # routes that opened their SDK on the loop. `search` and `topic_summary`
    # already off-loaded their ROUND TRIP, so only the construction moved;
    # `session_context` and `issue_insight` called the SDK INLINE, so those two
    # move the round trip as well.
    ("search", "search",
     lambda: {"method": "GET", "url": "/v1/search?q=seed"}),
    ("topic-summary", "topic_summary",
     lambda: {"method": "GET", "url": "/v1/topics/release/summary"}),
    ("session-context", "session_context",
     lambda: {"method": "GET", "url": "/v1/context"}),
    ("issue-insight", "issue_insight",
     lambda: {"method": "GET", "url": "/v1/issue-insight?title=seed"}),
]


#: The read cases whose SDK CONSTRUCTION is off the loop (#3718 burn-down of
#: the #4660 construction residual). Named as a set so the membership assertion
#: below has something to compare against: this class can only GROW by
#: off-loading another body, and the AST pin's residual set is the other half.
_CONSTRUCTION_OFFLOADED_READS = frozenset({
    "points-list", "point-get", "dream-health", "team",
    "sessions-list", "session-get",
    "search", "topic-summary", "session-context", "issue-insight",
})

#: Derived, never re-typed: the request kwargs come from ``_READ_CASES`` so a
#: renamed route cannot leave a stale duplicate here.
_CONSTRUCTION_CASES = [c for c in _READ_CASES
                       if c[0] in _CONSTRUCTION_OFFLOADED_READS]

#: The read cases that pass ``attach_projection=True`` to
#: ``_data_sdk_offloaded`` (#10602 cycle-2 review, P1).
#:
#: These are the four routes that are about to query the DATA plane, so their
#: SDK handle must arrive with its projection ALREADY attached — the cold open
#: (``Projection.__init__``: connect, version probe, ``_ensure_indexes()`` and,
#: on a restored/DR graph, the index BUILD) belongs to the ``graph``
#: construction lane, whose wait bound is the one ``_graph_offload`` resolves for
#: a caller that passes no ``timeout=`` — ``graph_offload_timeout_s()``, i.e.
#: ``probe_setup_timeout()`` + ``CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S`` (30 s by
#: default, up to 310 s at the knob's ceiling) — and NOT inside the read lane's
#: 8 s saturation bound. A route
#: that never touches the projection (registry / control-plane reads: ``team``,
#: ``sessions-*``, ``dream-health``) deliberately does NOT pass it — it must not
#: pay a connect it never uses.
_PROJECTION_ATTACHING_READS = frozenset({
    "points-list", "point-get", "search", "topic-summary",
})

_PROJECTION_READ_CASES = [c for c in _READ_CASES
                          if c[0] in _PROJECTION_ATTACHING_READS]


#: Daemon worker THREAD-name prefixes whose SDK builds are NOT the request's
#: work (#3718 review P2). ``run_on_daemon_worker`` names BOTH sweep lanes
#: ``tortoise-boot-sweep`` — the one-shot ``_run_boot_sweeps`` and the periodic
#: ``_event_retention_loop`` — and ``_sweep_events`` (``sdk = _make_sdk(...)``
#: then ``proj = sdk._get_proj()``) / ``_sweep_invite_ghosts`` construct-and-
#: attach adjacently on that thread, on a schedule the test does not control.
#:
#: Why name, not time: a WINDOW-ONLY ownership rule owns a sweep's SDK whenever
#: the sweep fires while the window is open, which (a) satisfies the new
#: construction test's ``sdk_builds > 0`` guard — whose whole job is "the run
#: actually built a REQUEST SDK, so a short-circuited request cannot pass" —
#: with work the request never did, and (b) in the ``block=True`` freeze test
#: lets that SDK's ``_get_proj`` overwrite ``entered`` / ``exited`` (last-write-
#: wins, ``_make_probe_fn``), rotating the measured stall window. The window is
#: load-bearing for the request's own WORKER-built SDK (#3718 moves the
#: construction there), so it cannot simply be dropped — it is closed to these
#: threads instead. ``workers == 1`` keeps the thread name exact; a multi-worker
#: lane is suffixed (``<name>-<i>``), hence the prefix match.
_BACKGROUND_SDK_THREAD_PREFIXES = ("tortoise-boot-sweep",)


def _is_background_sdk_thread() -> bool:
    """Is the current thread a background lane whose SDK build is not ours?"""
    name = threading.current_thread().name
    return any(name.startswith(p) for p in _BACKGROUND_SDK_THREAD_PREFIXES)


class _RequestScopedProbe:
    """A ``TortoiseSDK._get_proj`` probe that only sees REQUEST-owned SDKs.

    ``_get_proj`` is the graph ATTACH every read handler under test reaches
    (the registry reads get there through ``_get_registry``; ``dream_health``
    reaches it through ``dream_health_check`` -> ``_hydrate_dirty_roots``),
    which makes it the one seam that discriminates off-loop from on-loop for
    the attach without patching each handler's query shape. But it is also used
    by background daemon-thread sweeps, so the probe scopes itself to the SDK
    instances the REQUEST created: those built while its WINDOW was open
    (``state["active"]``, on whichever thread does the work — since #3718 the
    request's own SDK is built on a ``graph``-pool worker), plus main-thread
    builds (the pre-#3718 shape). Owning by the main thread ALONE would stop
    observing exactly the worker-built SDK the #3718 conversion introduces, and
    every attach assertion below would then pass vacuously. A daemon-thread
    sweep owns nothing — with no window open, and by NAME even when a window is
    open (``_BACKGROUND_SDK_THREAD_PREFIXES``: the sweeps construct-and-attach
    adjacently on their own schedule, so a window alone would own them) — and
    is delegated untouched. The window plus that name exclusion, not the
    thread, is the owner.

    LIMIT, stated rather than implied: this observes the ATTACH, not the query
    round trip. A read reverted to inline on an ALREADY-ATTACHED projection
    (e.g. ``get_session_detail``'s four ``proj.g.query(...)`` calls after its
    one off-loaded ``_get_proj``) is NOT caught behaviourally — the AST pin's
    ``.g.query`` rule is the guard for that (and it fails on exactly that
    revert). Reads made through a SYNC helper are outside both gates (the AST
    scan walks async bodies only); those are part of the declared residual.
    """

    def __init__(self, monkeypatch, ha_mod, state: dict, *, block: bool,
                 release: threading.Event | None = None):
        self._state = state
        self._block = block
        # ⛔ WHEN `release` IS GIVEN THE STALL IS A CONDITION WAIT, NOT A SLEEP.
        # The worker returns as soon as the event is set — so the test can release
        # it from the LOOP after a concurrent request has been served, and the
        # measurement stops depending on how much CPU the host grants this
        # process. `STALL_S` is then the timeout (the backstop that keeps a
        # never-released wait from hanging the suite), the same idiom
        # `_stall_the_default_executor` uses below.
        self._release = release
        self._owned: list = state.setdefault("sdks", [])
        self._real_get_proj = TortoiseSDK._get_proj

        real_data_sdk = ha_mod._data_sdk
        real_make_sdk = ha_mod._make_sdk

        def _capture(real):
            def _wrapped(*args, **kwargs):
                # #3718: "this build is the REQUEST's work" — a build inside the
                # window AND not on a background sweep lane. Attribution gates
                # BOTH the construction record below and ownership: a sweep's
                # SDK must not satisfy `sdk_builds > 0` (the short-circuit
                # guard) nor become `_get_proj`-observable.
                request_work = (
                    bool(self._state.get("active"))
                    and not _is_background_sdk_thread())
                # #3718: record the CONSTRUCTION's own view of the loop. This is
                # the behavioural half of the AST pin's construction class — the
                # pin sees `_make_sdk` / `_data_sdk` in an async body, this sees
                # whether the call actually ran on the loop thread.
                if request_work:
                    try:
                        asyncio.get_running_loop()
                        built_on_loop = True
                    except RuntimeError:
                        built_on_loop = False
                    # AGGREGATED, not last-call-wins: a body building several
                    # SDKs must not let a later off-loop construction erase an
                    # on-loop first one.
                    self._state["sdk_built_on_loop"] = (
                        self._state.get("sdk_built_on_loop", False)
                        or built_on_loop)
                    self._state["sdk_builds"] = (
                        self._state.get("sdk_builds", 0) + 1)
                    if built_on_loop:
                        self._state.setdefault("sdk_build_threads", []).append(
                            threading.current_thread().name)
                sdk = real(*args, **kwargs)
                # Owned = built as the request's own work (`request_work`: inside
                # the window and not on a background sweep lane), or on the main
                # thread (the pre-#3718 shape). The window is what keeps the
                # probe honest once a body builds its SDK on a WORKER thread:
                # owning by main thread alone would silently stop observing the
                # SDK the request is about to use, and every attach assertion
                # would pass vacuously. The sweep exclusion is what stops the
                # window from owning a sweep's own SDK when the two overlap
                # (`_BACKGROUND_SDK_THREAD_PREFIXES`).
                if (request_work
                        or threading.current_thread() is threading.main_thread()):
                    self._owned.append(sdk)
                return sdk
            return _wrapped

        monkeypatch.setattr(ha_mod, "_make_sdk", _capture(real_make_sdk))
        monkeypatch.setattr(ha_mod, "_data_sdk", _capture(real_data_sdk))
        # A plain FUNCTION (not a bound method) is required: a function set on
        # the class is a descriptor, so `sdk._get_proj()` passes the SDK as the
        # first argument. A bound method would not, and would raise missing-arg.
        monkeypatch.setattr(TortoiseSDK, "_get_proj", self._make_probe_fn())

    def _make_probe_fn(self):
        def _probe(self_sdk, *args, **kwargs):
            if not any(self_sdk is owned for owned in self._owned):
                return self._real_get_proj(self_sdk, *args, **kwargs)
            try:
                asyncio.get_running_loop()
                on_loop = True
            except RuntimeError:
                on_loop = False
            # AGGREGATED, not last-call-wins: a retry added later must not let
            # a second, off-loop call erase an on-loop first one.
            self._state["ran_on_loop"] = (
                self._state.get("ran_on_loop", False) or on_loop)
            self._state["thread"] = threading.current_thread().name
            if self._block:
                self._state["entered"] = time.perf_counter()
                try:
                    if self._release is None:
                        time.sleep(STALL_S)  # stand-in for a slow round trip
                    elif "released_by_loop_request" not in self._state:
                        # THE FIRST blocking call is the one that measures; a later
                        # one would overwrite the reading (last-write-wins) and, if
                        # the first had timed out, report the loosened state instead.
                        self._state["released_by_loop_request"] = self._release.wait(
                            timeout=STALL_S)
                finally:
                    self._state["exited"] = time.perf_counter()
            return self._real_get_proj(self_sdk, *args, **kwargs)
        return _probe


def _arm_session_endpoints(monkeypatch):
    """Let the session-authed read endpoints run in this harness.

    ``list_members`` / ``list_pending_invites_for_me`` are ``get_current_user``
    session-authed (the shared ``client`` fixture only overrides
    ``get_current_org``), so override it here — the fixture clears overrides.

    ``list_members`` also runs ``_require_owner_admin`` (a registry read)
    BEFORE its own off-loaded read. That helper is a declared on-loop residual
    of this change (``_KNOWN_INLINE_HELPER_RESIDUAL``): leaving it in would put
    a SECOND graph call on the loop and mask the handler's own state. Gate it
    out — this test measures the HANDLER's read, not the auth helper.
    """
    from tortoise.hosted_api import app, get_current_user
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": "read-loop-3718-user",
        "email": "read-loop-3718@example.com",
    }

    async def _allow(*_a, **_k):
        return None

    import tortoise.hosted_api as ha_mod
    monkeypatch.setattr(ha_mod, "_require_owner_admin", _allow)


@pytest.mark.parametrize("label,handler,request_kwargs", _READ_CASES,
                         ids=[c[0] for c in _READ_CASES])
def test_read_route_offloads_graph_io(client, monkeypatch, label, handler,
                                      request_kwargs):
    """#3718 residual 2: the handler's sync FalkorDB read must not run on the loop.

    ``asyncio.get_running_loop()`` succeeds only when the call executes ON the
    loop thread; a worker thread has no running loop. This is the direct
    mechanism assertion and it is behavioural (the call's own view of the
    loop), not a source-grep for ``to_thread`` — a refactor that puts the read
    back on the loop fails here regardless of how it is written.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()
    _arm_session_endpoints(monkeypatch)

    state: dict = {}
    _RequestScopedProbe(monkeypatch, ha_mod, state, block=False)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            state["active"] = True
            try:
                return await ac.request(**request_kwargs())
            finally:
                state["active"] = False

    response = asyncio.run(_run())

    assert "ran_on_loop" in state, (
        f"[{label}] {handler}'s graph seam was never reached — the request "
        f"short-circuited before its read (or errored earlier), so this run "
        f"proves nothing about the off-load (#3718)")
    assert state.get("ran_on_loop") is False, (
        f"[{label}] {handler} ran its synchronous FalkorDB read ON the event "
        f"loop (thread={state.get('thread')!r}) — one slow graph round trip "
        f"freezes every concurrent request (the /v1/search precedent "
        f"off-loads it; #3718)")
    assert response.status_code == 200, (
        f"[{label}] the off-loaded read did not return a real response "
        f"({response.status_code}: {response.text[:200]})")


@pytest.mark.parametrize("label,handler,request_kwargs", _CONSTRUCTION_CASES,
                         ids=[c[0] for c in _CONSTRUCTION_CASES])
def test_read_route_construction_is_offloaded(client, monkeypatch, label,
                                              handler, request_kwargs):
    """#3718 (construction half of #4660): building the per-request SDK must not
    run on the event loop either.

    The read's ROUND TRIP was already off the loop (#4455) — but the SDK that
    owns it was still built inline, and in embedded mode ``_make_sdk`` probes
    the keepalive anchor (``_anchor_usable``) and may eagerly connect with the
    socket held, so the read route froze the loop on its FIRST statement. This
    is the same defect class the write lane closed in #3773; the reads were left
    in ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION``.

    Mechanism assertion, not a source grep: ``asyncio.get_running_loop()``
    succeeds only on the loop thread. Two sides, both required:

    * ``sdk_builds > 0`` — the run actually constructed a request SDK, so a
      route that short-circuited earlier cannot pass this vacuously;
    * ``sdk_built_on_loop is not True`` — the construction did NOT run on the
      loop thread.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()
    _arm_session_endpoints(monkeypatch)

    state: dict = {}
    _RequestScopedProbe(monkeypatch, ha_mod, state, block=False)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            state["active"] = True
            try:
                return await ac.request(**request_kwargs())
            finally:
                state["active"] = False

    response = asyncio.run(_run())

    assert state.get("sdk_builds", 0) > 0, (
        f"[{label}] {handler} built no SDK while the request was live "
        f"({response.status_code}: {response.text[:200]}) — this run proves "
        f"nothing about the construction off-load (#3718)")
    assert state.get("sdk_built_on_loop") is not True, (
        f"[{label}] {handler} CONSTRUCTED its SDK on the event loop "
        f"(threads={state.get('sdk_build_threads')!r}) — in embedded mode "
        f"`_make_sdk` probes the anchor and may eagerly connect with the "
        f"socket held, so the construction freezes every concurrent request "
        f"exactly as the attach did. Route it through `_data_sdk_offloaded` / "
        f"`_graph_offload` (#3773, #4660)")
    assert response.status_code == 200, (
        f"[{label}] the off-loaded construction changed the response "
        f"({response.status_code}: {response.text[:200]})")


def test_probe_does_not_own_a_background_sweep_built_inside_the_window(
        monkeypatch):
    """#3718 review: a sweep's SDK built INSIDE the window is NOT request-owned.

    The ownership rule is "built while the request window was open, on whichever
    thread does the request's work" — but a WINDOW IS NOT A REQUEST. The boot
    sweeps are armed from ``_lifespan`` at fixture entry and ``_sweep_events``
    builds its SDK and attaches it as ADJACENT statements on the
    ``tortoise-boot-sweep`` daemon thread (``_make_sdk`` then
    ``sdk._get_proj()``), so whenever a sweep fires inside an open window a
    window-only rule owns it. That re-admits the very corruption this probe was
    scoped to exclude (header: ``thread='tortoise-boot-sweep'``), and it breaks
    two guards rather than one:

    * ``sdk_builds > 0`` — the construction test's "the run built a REQUEST SDK"
      half — becomes satisfiable by a sweep, so a request that short-circuited
      before its own construction could pass;
    * in the ``block=True`` freeze test that SDK's ``_get_proj`` overwrites
      ``entered`` / ``exited`` (last-write-wins), rotating the measured stall
      window.

    Pre-fix this is RED on both halves: the sweep build increments
    ``sdk_builds`` and lands in ``state["sdks"]``. Post-fix the window keeps
    owning the request's own worker build (``asyncio_0`` here — the shape
    ``asyncio.to_thread`` / the graph pool produce) and refuses the sweep lane.
    """
    import tortoise.hosted_api as ha_mod

    built: list = []

    def _stub_make_sdk(*_args, **_kwargs):
        sdk = object()          # distinct identity per build, so ownership is
        built.append(sdk)       # observable without constructing a real SDK
        return sdk

    monkeypatch.setattr(ha_mod, "_make_sdk", _stub_make_sdk)
    state: dict = {}
    _RequestScopedProbe(monkeypatch, ha_mod, state, block=False)

    state["active"] = True      # the request's window is OPEN ...

    def _build_from(thread_name: str):
        """Construct an SDK from a thread named like the named lane would."""
        done = threading.Event()

        def _run():
            try:
                # Guard-passing namespace, and provably inert here: the SDK is
                # stubbed, and the probe's ownership rule keys on the request
                # WINDOW plus a thread-name exclusion for the sweep lane — never
                # on the namespace (see this test's docstring). `test_markers`'
                # census refuses an un-routed `org-*` literal in a test file, and
                # the hyphenated `test-*` family is SDK-normalized by
                # `_derive_graph_name` (tortoise/sdk.py).
                ha_mod._make_sdk(namespace="test-org-3718")
            finally:
                done.set()

        worker = threading.Thread(target=_run, name=thread_name, daemon=True)
        worker.start()
        assert done.wait(10), f"the {thread_name!r} builder never ran"
        worker.join(10)
        assert not worker.is_alive(), f"the {thread_name!r} builder hung"

    _build_from("tortoise-boot-sweep")     # a background sweep, mid-window
    _build_from("asyncio_0")               # the request's own worker build

    sweep_sdk, request_sdk = built

    assert state["sdks"] == [request_sdk], (
        f"the probe owned {len(state['sdks'])} SDK(s) for a background sweep "
        f"that built one INSIDE the request window (owned={state['sdks']!r}, "
        f"sweep={sweep_sdk!r}) — a sweep's SDK is not the request's work, and "
        f"owning it re-opens the measured `tortoise-boot-sweep` corruption "
        f"(#3718)")
    assert state.get("sdk_builds") == 1, (
        f"the request's construction count is {state.get('sdk_builds')!r}, not "
        f"1 — a background sweep's build was attributed to the request, so "
        f"`sdk_builds > 0` no longer proves the REQUEST built an SDK (#3718)")
    assert state.get("sdk_built_on_loop") is False, (
        f"neither build ran on a loop thread, yet the probe recorded "
        f"sdk_built_on_loop={state.get('sdk_built_on_loop')!r} (#3718)")


class _BrokenSDK:
    """An SDK whose every graph attach fails — the ``#1591`` broken-STORE shape.

    Stands in for ``TortoiseSDK`` in the capacity test below: the construction
    is what that test controls, and its only requirement of the returned object
    is that a later read refuses (so a route that IS allowed to reach its read
    degrades down the fail-soft path).
    """

    def _get_proj(self):
        raise RuntimeError("graph unavailable")

    def _get_registry(self):
        raise RuntimeError("graph unavailable")

    def close(self):
        return None


#: The READ routes for which the #3718 construction off-load adds a
#: fail-CLOSED mode that must be pinned: a saturated/bound-missed ``graph``
#: pool now refuses the request, where the inline construction merely delayed
#: it. This is NOT "the routes with a soft shape" — only some members have one.
#: The third element is that route's own soft-shape keys (a 200 carrying an
#: EMPTY body), which is what would make a refusal indistinguishable from a
#: real empty result; it is the EMPTY tuple for a route with no soft shape.
#: Per-route rather than one shared key list, because the routes do not share a
#: body shape — a list that only matched ``sessions`` would pass a
#: ``/v1/search`` soft body vacuously.
#:
#: ``list_points`` / ``get_point`` / ``dream_health`` were already
#: fail-closed on their read, so the 503 is not a contract change there (and
#: their response has no soft shape to confuse).
_FAIL_SOFT_CONTRACT_CASES = [
    ("team", "/v1/team", ("point_count",)),
    ("sessions-list", "/v1/sessions", ("sessions", "session")),
    ("session-get", f"/v1/sessions/{_SEEDED_SESSION}", ("sessions", "session")),
    # #3718 second construction batch. `search`'s soft shape IS a clean empty
    # (``{"results": [], "count": 0}``), so its capacity refusal is the case
    # the #3892 rule exists for: a busy pool must not answer "nothing matched".
    ("search", "/v1/search?q=seed", ("results", "count")),
    # ``session_context`` / ``issue_insight`` have no soft shape (their failure
    # arm is a 500 with a generic detail), so there is no key to forbid — what
    # these two pin is that a CAPACITY refusal is not served as the route's own
    # 200 body either.
    ("session-context", "/v1/context", ()),
    ("issue-insight", "/v1/issue-insight?title=seed", ()),
    # `topic_summary` is the same 500→503 transition as the two above (its arm
    # is `except Exception → 500 "Topic summary failed"`) — included for the
    # same reason: without a row, a later change could wrap its construction in
    # a swallowing arm and answer 500/`{}` on pool capacity with the suite still
    # green, which is the shape #3892 forbids.
    ("topic-summary", "/v1/topics/release/summary", ()),
]


@pytest.mark.parametrize("label,url,soft_keys", _FAIL_SOFT_CONTRACT_CASES,
                         ids=[c[0] for c in _FAIL_SOFT_CONTRACT_CASES])
def test_graph_pool_capacity_is_fail_closed_not_a_silent_empty(
        client, monkeypatch, label, url, soft_keys):
    """#3718: a graph-pool CAPACITY refusal must never become the soft shape.

    Moving the per-request SDK construction onto the ``graph`` pool gives each
    route in this set a failure mode it did not have: the offload can REFUSE a
    submission (saturated backlog) or miss its wait bound. For the ``#1591``
    FAIL-SOFT routes (``team`` / ``sessions-list`` / ``session-get``) that
    contract is for a MISSING/BROKEN graph — a STORE condition — and
    the empty shape is the honest answer there (``point_count: 0`` /
    ``sessions: []`` / ``session: None``). It is NOT the honest answer for our
    own capacity: serving it would report real data as absent, which is exactly
    the clean-empty-for-a-store-we-could-not-reach shape ``#3892`` forbids. So
    the refusal is fail-CLOSED — a retryable 503 ``graph_unavailable`` — and
    the fail-soft arm below the construction still covers the broken store
    (``test_hosted_api.py::test_sessions_fail_soft_when_graph_unavailable`` &c,
    unchanged). The contract is recorded at each route's construction site; this
    is its behavioural pin.

    The other FOUR members (``search`` / ``session-context`` /
    ``issue-insight`` / ``topic-summary``) carry no ``#1591`` arm; what their
    rows pin is narrower
    and stated by ``soft_keys`` — a capacity refusal is never served as that
    route's own 200 body (``search``'s clean-empty shape is the live ``#3892``
    case here) — and an empty ``soft_keys`` means the route has no soft shape to
    forbid, so the row asserts the 503 alone.

    RED on the pre-#3718 shape, and for the right reason: with the construction
    INLINE the lane's bound is never armed (the slow construction merely delays
    the request) and each of the three ``#1591`` rows returns 200 with its soft
    body. The other FOUR RED on the status code ALONE: ``_BrokenSDK`` defines
    only ``_get_proj`` / ``_get_registry`` / ``close``, so the pre-change inline
    path reaches ``sdk.tortoise_fts_query`` / ``sdk.session_context`` /
    ``sdk.issue_insight`` / ``sdk.topic_summarize``, raises ``AttributeError`` and
    lands in each route's generic 500 arm. So for those four the pre-change
    observation is a 500, not
    a soft 200 — the status CODE is the whole difference. ``search`` still owns
    the soft-shape hazard its ``soft_keys`` row pins (a 200 clean empty is its
    REAL post-change body, which is why that key list is not empty); the 500 is
    only what the pre-change shape happens to show when ``_BrokenSDK`` is what
    got constructed.
    """
    import tortoise.hosted_api as ha_mod

    # The graph lane's own bound, lowered to a bound miss — the lever
    # ``tests/test_control_plane_offload_3498.py`` uses for this pool.
    monkeypatch.setattr(ha_mod, "graph_offload_timeout_s", lambda: 0.05)

    # ⛔ The construction must still be RUNNING when the bound fires — that is
    # the whole row — and a fixed ``time.sleep`` only *hoped* so. On a loaded
    # runner the loop can be descheduled past both the bound and the sleep, and
    # the row then observes the construction's RESULT instead of the capacity
    # refusal it pins: measured on `test (h)` at PR #11936, red first as an
    # unhandled ``TimeoutError`` and, once the seam stopped REPLACING that
    # domain error with the bound's own empty-message ``TimeoutError`` (#11961),
    # as a 500 "Search failed" — the store arm, from a pool that was never
    # saturated. Holding the submission
    # open until this test releases it makes the ordering a guarantee: the bound
    # fires against a submission that is provably in flight, and the worker
    # finishes only after the response is in hand.
    release = threading.Event()

    def _slow_data_plane(real):
        def _wrapped(*args, **kwargs):
            # The REGISTRY plane (auth, membership, invite lookups) is not what
            # this test is about — it runs inline today and must keep working,
            # or the request would 500 before reaching the route's own
            # construction.
            if kwargs.get("namespace") == "registry":
                return real(*args, **kwargs)
            release.wait(10.0)
            return _BrokenSDK()
        return _wrapped

    monkeypatch.setattr(ha_mod, "_data_sdk",
                        _slow_data_plane(ha_mod._data_sdk))
    monkeypatch.setattr(ha_mod, "_make_sdk",
                        _slow_data_plane(ha_mod._make_sdk))

    # Released in a ``finally`` so a failing request still frees the worker: the
    # submission is abandoned (never cancelled) at the bound, and it would keep
    # holding its graph-lane slot for the full 10 s wait otherwise.
    try:
        response = client.get(url)
    finally:
        release.set()

    assert response.status_code == 503, (
        f"[{label}] a graph-pool bound miss returned {response.status_code} "
        f"({response.text[:200]}) — #3718's capacity contract is a retryable "
        f"503, never the #1591 soft shape, which is reserved for a BROKEN "
        f"STORE (#3892: no clean empty for a store we could not reach)")
    body = response.json()
    assert body.get("detail", {}).get("error_code") == "graph_unavailable", body
    leaked = [k for k in soft_keys if k in body]
    assert not leaked, (
        f"[{label}] the capacity refusal came back with the route's soft-body "
        f"key(s) {leaked} ({body}) — a warm pool would then be "
        f"indistinguishable from an empty result")


@pytest.mark.parametrize("label,handler,request_kwargs", _CONSTRUCTION_CASES,
                         ids=[c[0] for c in _CONSTRUCTION_CASES])
def test_read_routes_submit_one_graph_pool_submission(
        client, monkeypatch, label, handler, request_kwargs):
    """#3718 makes the ``graph`` pool a READ lane — pin its per-request occupancy.

    The pool's occupancy disclosure (``tortoise/monitoring.py``,
    ``CONTROL_PLANE_GRAPH_*`` — the #3669 "not hidden" rule) now states that
    each read request in this set submits here exactly ONCE, for its SDK
    construction, and that its graph READS do not come here at all — since
    #10602 they ride the dedicated ``read`` lane (``CONTROL_PLANE_READ_*``,
    through ``hosted_api._read_offload``), and ``dream_health``'s pass rides
    ``_DREAM_EXECUTOR``. The count is ``len(_CONSTRUCTION_CASES)``, derived
    rather than restated. That number is the rule's content, so it is pinned
    here rather than left to prose: a second submission per read changes the
    pool's read pressure, and a ZERO means the construction went back inline.
    (The #10602 read lane is a SEPARATE pool on purpose — a construction is a
    cold open, a read is the hot round trip; see the occupancy block there.)

    RED on the pre-#3718 shape — the inline construction submitted nothing to
    this pool, which is why the disclosure block had no read-plane line at all.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()
    _arm_session_endpoints(monkeypatch)

    real_call = ha_mod.run_control_plane_call
    pools: list[str] = []

    async def _recorder(fn, *, pool="auth", **kwargs):
        pools.append(pool)
        return await real_call(fn, pool=pool, **kwargs)

    monkeypatch.setattr(ha_mod, "run_control_plane_call", _recorder)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            return await ac.request(**request_kwargs())

    response = asyncio.run(_run())

    assert response.status_code == 200, (
        f"[{label}] the request did not complete "
        f"({response.status_code}: {response.text[:200]})")
    graph_submissions = [p for p in pools if p == "graph"]
    assert len(graph_submissions) == 1, (
        f"[{label}] {handler} made {len(graph_submissions)} `graph`-pool "
        f"submission(s) (all pools: {pools!r}) — the occupancy disclosure in "
        f"tortoise/monitoring.py declares exactly ONE per read request (the SDK "
        f"construction). ZERO means the construction went back on the loop; "
        f"more than one means the pool's read pressure changed and the "
        f"disclosure block has to move with it (#3718, #3669)")


def test_construction_offloaded_reads_are_the_declared_ones():
    """The behavioural class and the AST residual set must name the SAME bodies.

    Two guards, one class: the AST pin (``_OFFLOADED_ASYNC_BODIES`` /
    ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION``) and this file's
    behavioural cases. If they can drift, one of them is decoration — a body
    could be converted and still sit in the residual, or leave the residual with
    no behavioural proof that it is off the loop.
    """
    assert len(_CONSTRUCTION_CASES) == len(_CONSTRUCTION_OFFLOADED_READS), (
        "a label in `_CONSTRUCTION_OFFLOADED_READS` has no `_READ_CASES` row — "
        f"the behavioural case was renamed or dropped: "
        f"{sorted(_CONSTRUCTION_OFFLOADED_READS - {c[0] for c in _READ_CASES})}")
    assert frozenset({
        "points-list", "point-get", "dream-health", "team",
        "sessions-list", "session-get",
        "search", "topic-summary", "session-context", "issue-insight",
    }) == _CONSTRUCTION_OFFLOADED_READS, (
        "the construction-off-loaded read set changed shape — re-derive which "
        "read bodies are actually off the loop before trusting the AST pin "
        "(#3718)")
    assert {c[1] for c in _CONSTRUCTION_CASES} <= set(
        _OFFLOADED_ASYNC_BODIES), (
        "a behaviourally-proven off-loaded read body is not in the AST pin's "
        "fully-off-loaded set — the pin would let its construction regress "
        "silently (#3718)")
    assert not ({c[1] for c in _CONSTRUCTION_CASES}
                & _OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION), (
        "a read body is declared BOTH fully off-loaded and a construction "
        "residual — the two declarations disagree (#3718)")


def test_read_route_does_not_freeze_the_event_loop(client, monkeypatch):
    """#3718 residual 2: a blocked graph read must not stall the loop.

    The loop-responsiveness half of the invariant, on one representative read
    (``GET /v1/points`` — the endpoint the issue's measured reproduction used).

    ⛔ THE ASSERTION IS A CONDITION, NOT A TICK COUNT — measured 2026-11-03.
    This case used to sample a 20 ms ticker inside the stall window and require
    `>= 10` of ~100 ticks. That measures the HOST's scheduler as much as this
    code: on a CPU-starved self-hosted runner the process is granted no
    timeslice for the whole window and the count is ZERO with no defect present
    — the sibling `test_dataplane_lane_loop_responsiveness.py` red-ed exactly
    that way (`only 0 tick(s) during a 2.0s blocked graph call`) on PR #10783, a
    branch that changes no hosted code. The stall is now released by the LOOP
    SERVING `/health`, so the signal is "the loop ran while the graph read was
    held", not "the host gave us 10 slices". A frozen loop cannot serve
    `/health`, so the wait can only run to its `STALL_S` timeout and the
    assertion names that — including on the inline shape.

    The user-visible consequence is the same property in the vocabulary of the
    request: a concurrent client is SERVED DURING the read, not queued behind
    it. /health is pure in-memory (#2850), so a delay in it can only come from
    the loop being blocked, never from a saturated executor.

    RESIDUAL, filed rather than silently left (#10815):
    `test_graph_write_loop_responsiveness.py`, `test_capture_loop_responsiveness.py`
    and `test_notify_offloop_4456.py` still count wall-clock ticks the same way.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()
    state: dict = {}
    # Set by the driver FROM THE LOOP once `/health` has been answered; the
    # request's blocking region waits on it with `STALL_S` as its backstop.
    release = threading.Event()
    _RequestScopedProbe(monkeypatch, ha_mod, state, block=True, release=release)
    request_kwargs = {"method": "GET", "url": "/v1/points"}

    async def _drive():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            # The request WINDOW owns the probe's SDKs (#3718): with the
            # construction off the loop the SDK is built on a worker thread, so
            # a main-thread-only ownership rule would silently stop observing
            # the attach this test exists to watch — and the blocking stand-in
            # below would never fire.
            state["active"] = True
            read = asyncio.create_task(ac.request(**request_kwargs))
            for _ in range(2000):  # let the read reach the blocking call
                if "entered" in state:
                    break
                await asyncio.sleep(TICK_S / 2)
            assert "entered" in state, (
                "the request's graph call was never reached — this run proves "
                "nothing")
            # Sampled BEFORE the probe: the assertion below rests on /health
            # being answered while the read is STILL in flight.
            read_in_flight = not read.done()
            health = await ac.get("/health")
            health_done = time.perf_counter()
            # RELEASE THE STALL FROM THE LOOP — this line runs only because the
            # loop scheduled it, which is the measurement.
            release.set()
            response = await read
            state["active"] = False
        return health, health_done, response, read_in_flight

    health, health_done, response, read_in_flight = asyncio.run(_drive())

    assert state.get("ran_on_loop") is False, (
        "list_points ran its synchronous FalkorDB read ON the event loop "
        "(#3718)")

    exited = state["exited"]
    assert state.get("released_by_loop_request") is True, (
        "the /health probe did NOT reach the loop while the graph read was "
        f"blocked: the stall ran its full {STALL_S:.1f}s timeout instead of "
        "being released by a SERVED request — the read is holding the event "
        "loop, so every concurrent request waits for the graph round trip "
        f"(#3718); /health answered {health_done - exited:+.3f}s relative to "
        "the block's release (negative = it queued behind the block)")

    assert health.json()["status"] in {"ok", "degraded"}, health.text
    assert read_in_flight, (
        "the read had already returned before /health was issued, so this run "
        "proves nothing about a request served DURING the blocking window "
        "(#3718)")
    assert response.status_code == 200, response.text[:200]


# ── the org switcher (GET /v1/organizations), #3718 ───────────────────────
#
# The switcher is the FIRST read every client makes (app load). At the shape
# this change started from it issued 2N+1 sync registry reads on the loop for N
# memberships: the membership scan, one Team read per membership (``_org_node``)
# and one ``graph_list`` per membership. The LISTING half is burned down here
# (``ceil(N / the lane's chunk)`` off-loop submissions); the two registry reads
# stay inline as declared residual because #2446 records a thread-dependence
# MEASURED on `_membership_role`'s read, with these two in the same class by
# inference.
# All three reach the registry through ``_get_registry()``,
# so ONE probe on that seam sees the whole path — no per-handler
# instrumentation, and no reliance on how each read is spelled.
#
# BOUNDARY, stated rather than implied (the module header's rule): this pin is
# MECHANISM-scoped, not request-ownership-scoped. ``_RequestScopedProbe`` above
# owns SDKs built during the request WINDOW or on the main thread;
# the listing's registry read is
# off-loaded — it runs on a worker thread through the process-lifetime
# ``_registry_anchor()`` (no construction of its own; in Supabase mode no graph
# handle at all) — so the switcher cannot be a ``_READ_CASES`` entry and cannot
# use the tick-counting harness: the blocking read never happens on the loop, so
# adding it there would fail with "graph seam was never reached" for the correct
# implementation. ``_RegistryReadProbe`` therefore patches ``_get_registry`` at
# CLASS level and records, per query, whether the caller had a running loop.
# That class-level patch also sees daemon-thread sweeps
# (``tortoise-boot-sweep``) — the corruption the header records for
# ``_get_proj`` — but for THIS seam it is harmless: a sweep thread has no
# running loop, so its reads are recorded ``on_loop=False`` and the assertion
# ("the listing did not run on the loop") cannot be softened by them.


def _seed_org_switcher():
    """Seed an active Membership + a default Graph node for the session user.

    Runs after ``_seed_read_surface()``: the Team for ``_SEEDED_INVITE_ORG``
    is already there, so the switcher's per-membership ``_org_node`` resolves
    and the ``graph_list`` leg is actually reached.

    The Graph node uses the CANONICAL writer's shape, ``id:`` (not
    ``graph_id:``) — ``graph_list`` maps ``graph_id = props.get("id")``
    (sdk.py's ``create_graph``), so seeding ``graph_id`` would hand the handler
    a ``graph_id=None`` row and silently make ``default_graph_id``
    unassertable.
    """
    import tortoise.hosted_api as ha_mod

    reg = ha_mod._make_sdk(namespace="registry")
    try:
        g = reg._get_registry()  # warm the registry graph + its indexes
        g.query(
            "CREATE (m:Membership {user_id:$uid, org_id:$oid, "
            "role:'owner', status:'active'})",
            params={"uid": "read-loop-3718-user", "oid": _SEEDED_INVITE_ORG},
        )
        g.query(
            "CREATE (g:Graph {id:$gid, org_id:$oid, name:'main', "
            "kind:'default', status:'active'})",
            params={"gid": _SEEDED_DEFAULT_GRAPH_ID,
                    "oid": _SEEDED_INVITE_ORG},
        )
    finally:
        reg.close()


def _seed_many_orgs(org_ids: list[str]):
    """Seed one Team + Membership + default Graph per id, for the same user.

    Used to walk the switcher's CHUNK loop: with more orgs than
    ``_GRAPH_LIST_OFFLOAD_CHUNK``, a chunk result that OVERWRITES instead of
    accumulating loses every org but the last chunk's (#3718).
    """
    import tortoise.hosted_api as ha_mod

    reg = ha_mod._make_sdk(namespace="registry")
    try:
        g = reg._get_registry()
        for org_id in org_ids:
            g.query(
                "CREATE (t:Team {id:$oid, name:$oid})",
                params={"oid": org_id},
            )
            g.query(
                "CREATE (m:Membership {user_id:$uid, org_id:$oid, "
                "role:'owner', status:'active'})",
                params={"uid": "read-loop-3718-user", "oid": org_id},
            )
            g.query(
                "CREATE (g:Graph {id:$gid, org_id:$oid, name:'main', "
                "kind:'default', status:'active'})",
                params={"gid": f"{org_id}-default", "oid": org_id},
            )
    finally:
        reg.close()


class _RegistryReadProbe:
    """Record every registry graph READ the request makes, and whether it ran
    ON the loop.

    ``asyncio.get_running_loop()`` succeeds only when the call executes on the
    loop thread; a worker thread has no running loop. This is the direct
    mechanism assertion — behavioural, not a source-grep for ``to_thread`` — so
    a refactor that puts any of these reads back on the loop fails here
    however it is written.
    """

    def __init__(self, monkeypatch):
        self.reads: list[tuple[str, bool]] = []
        probe = self
        real = TortoiseSDK._get_registry

        class _RecordingGraph:
            def __init__(self, graph):
                self._graph = graph

            def query(self, statement, *args, **kwargs):
                try:
                    asyncio.get_running_loop()
                    on_loop = True
                except RuntimeError:
                    on_loop = False
                probe.reads.append((statement, on_loop))
                return self._graph.query(statement, *args, **kwargs)

            def __getattr__(self, item):
                return getattr(self._graph, item)

        def _get_registry(self_sdk, *args, **kwargs):
            return _RecordingGraph(real(self_sdk, *args, **kwargs))

        monkeypatch.setattr(TortoiseSDK, "_get_registry", _get_registry)


def test_org_switcher_listing_runs_off_the_loop(client, monkeypatch):
    """#3718: the switcher's per-org graph LISTING must run off the loop.

    Scope, stated rather than implied: this test covers the LISTING half of the
    switcher only. Its membership scan and its per-org Team read stay INLINE as
    declared residual under #2446 — a thread-dependence MEASURED on
    `_membership_role`'s registry read (off-loading THAT produced an EMPTY
    member list in `test_invites_http.py::TestExpiredInviteReMint`), with these
    two helpers in the same read class by inference — so they are asserted
    REACHED here but deliberately NOT asserted off-loop. Pretending otherwise
    would let this pin certify a behaviour the #2446 note records as broken.

    Measured at ``main``: the listing ran ON the loop, once per membership, so
    the first request of every client issued N blocking registry round trips on
    the thread that serves every other request.
    """
    from tortoise.hosted_api import app

    _seed_read_surface()
    _seed_org_switcher()
    _arm_session_endpoints(monkeypatch)
    probe = _RegistryReadProbe(monkeypatch)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            return await ac.get("/v1/organizations")

    response = asyncio.run(_run())

    assert response.status_code == 200, response.text[:300]
    rows = response.json()
    assert any(r.get("org_id") == _SEEDED_INVITE_ORG for r in rows), (
        f"the seeded org is missing from the switcher's answer ({rows!r}) — "
        f"the per-org reads did not run, so this proves nothing (#3718)")
    assert any(r.get("graph_count") == 1 for r in rows), (
        f"the seeded Graph node is not in the answer ({rows!r}) — the "
        f"graph_list leg did not run (#3718)")
    assert any(r.get("default_graph_id") == _SEEDED_DEFAULT_GRAPH_ID
               for r in rows), (
        f"the default graph id is not in the answer ({rows!r}) — the batched "
        f"listing lost the per-row `graph_id` the switcher resolves its "
        f"default from (#3718)")

    # Non-vacuity: the two inline legs must still have RUN, or a short-circuit
    # upstream would make the listing assertion below pass for the wrong reason.
    for label, needle in {"membership scan": "MATCH (m:Membership",
                          "Team read (_org_node)": "MATCH (t:Team"}.items():
        assert [r for r in probe.reads if needle in r[0]], (
            f"the {label} was never executed — the request short-circuited "
            f"before it (or the statement changed), so this run proves "
            f"nothing (#3718)")

    listings = [r for r in probe.reads if "MATCH (g:Graph" in r[0]]
    assert listings, (
        "the graph_list read was never executed — the request short-circuited "
        "before it, so this run proves nothing about the off-load (#3718)")
    on_loop = [stmt for stmt, loop in listings if loop]
    assert not on_loop, (
        f"the graph listing ran ON the event loop ({len(on_loop)} of "
        f"{len(listings)} call(s)) — one slow registry round trip freezes every "
        f"concurrent request; GET /v1/organizations is the first read every "
        f"client makes (the /v1/search precedent off-loads it; #3718)")


def test_org_switcher_listing_is_chunked_and_loses_no_row(client, monkeypatch):
    """#3718: the listing batch is CHUNKED, and every chunk's rows survive.

    The chunk loop exists because one submission must not carry an unbounded
    fan-out. That shape is only reachable for a user with MORE orgs than
    ``_GRAPH_LIST_OFFLOAD_CHUNK``, so a one-membership fixture cannot see it —
    and neither the "last chunk overwrites the earlier ones" regression nor a
    reverted single unbounded submission would fail the single-org pin above.
    """
    import tortoise.hosted_api as ha_mod

    org_ids = [f"read-loop-3718-multi-{i:02d}" for i in range(MULTI_ORG_COUNT)]
    _seed_read_surface()
    _seed_org_switcher()
    _seed_many_orgs(org_ids)
    _arm_session_endpoints(monkeypatch)

    real = ha_mod._graph_offload
    ops: list[str] = []

    async def _counting(fn, *, op, **kwargs):
        ops.append(op)
        return await real(fn, op=op, **kwargs)

    monkeypatch.setattr(ha_mod, "_graph_offload", _counting)

    async def _run():
        transport = httpx.ASGITransport(app=ha_mod.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            return await ac.get("/v1/organizations")

    response = asyncio.run(_run())

    assert response.status_code == 200, response.text[:300]
    expected_chunks = -(-(MULTI_ORG_COUNT + 1)
                        // ha_mod._GRAPH_LIST_OFFLOAD_CHUNK)
    # The expectation is derived from the constant under test, so it moves WITH
    # it — assert the PREMISE too, or raising the constant to "bigger than any
    # real user" would make this pin certify the very unbounded submission it
    # exists to forbid (expected == actual == 1).
    assert expected_chunks >= 2, (
        f"this pin's premise is broken: {MULTI_ORG_COUNT + 1} orgs span only "
        f"{expected_chunks} chunk(s) of {ha_mod._GRAPH_LIST_OFFLOAD_CHUNK} — "
        f"raise MULTI_ORG_COUNT above the chunk size (or lower the chunk "
        f"size) so the loop is actually walked (#3718)")
    listings = ops.count("graph_list")
    assert listings == expected_chunks, (
        f"the listing used {listings} submission(s) for "
        f"{MULTI_ORG_COUNT + 1} healthy orgs, expected {expected_chunks} "
        f"chunk(s) of {ha_mod._GRAPH_LIST_OFFLOAD_CHUNK} — one unbounded "
        f"submission puts an uncapped fan-out under a single wait bound "
        f"(#3718); ops seen: {ops!r}")

    rows = response.json()
    assert len(rows) == MULTI_ORG_COUNT + 1, (
        f"the switcher returned {len(rows)} of {MULTI_ORG_COUNT + 1} orgs "
        f"({rows!r}) (#3718)")
    lost = [r["org_id"] for r in rows
            if r.get("graph_count") != 1
            or r.get("default_graph_id") != f"{r['org_id']}-default"]
    assert not lost, (
        f"these orgs lost their graph row: {lost!r} — a chunk's result was "
        f"overwritten instead of accumulated, so the switcher resolves no "
        f"default graph for them (#3718)")


def test_org_switcher_listing_never_builds_a_graph_handle_in_supabase_mode(
        monkeypatch):
    """#3718: the listing's mode branch must be at the CALL SITE.

    ``_registry_anchor()`` builds (and eagerly attaches) a FalkorDB handle
    BEFORE ``graph_list`` would consult the mode. Leaving the branch to the
    callee therefore made ``GET /v1/organizations`` — the first read every
    client makes — need a live graph server to resolve orgs that live entirely
    in PostgREST, and raise a raw ``ConnectionError`` (a 500, not the lane's
    503) when that server was down. Measured on the anchor shape with
    ``TORTOISE_CONTROL_PLANE=supabase`` and an unreachable graph URI.
    """
    import tortoise.hosted_api as ha_mod
    import tortoise.supabase_control as sb

    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", lambda: "cp")
    monkeypatch.setattr(
        sb, "graph_metadata",
        lambda cp, org_id: [{"graph_id": f"{org_id}-pg"}])

    def _explode():
        raise AssertionError(
            "the listing built a FalkorDB registry handle in Supabase mode — "
            "the mode branch is missing at the call site (#3718)")

    monkeypatch.setattr(ha_mod, "_registry_anchor", _explode)

    assert ha_mod._graph_list_for("org-x") == [{"graph_id": "org-x-pg"}]

    monkeypatch.setattr(
        sb, "user_memberships",
        lambda cp, uid: [{"org_id": "org-x", "role": "owner"}])
    monkeypatch.setattr(
        sb, "org_by_id",
        lambda cp, org_id: {"id": org_id, "name": "X", "tier": "free"})
    monkeypatch.setattr(
        sb, "graph_metadata",
        lambda cp, org_id: [{"graph_id": f"{org_id}-pg", "kind": "default"}])

    # ROUTE level, not just the helper: the contract this pins is the endpoint's
    # ("never touches the registry in Supabase mode"). `_org_node` and
    # `_user_memberships` branch on the mode themselves, and the submission lane
    # is chosen on the loop, so the whole path must stay FalkorDB-free.
    #
    # BOTH lanes are patched with RECORDERS, not one passthrough: `_graph_offload`
    # delegates to `_cp_offload(pool="graph")`, so replacing only the latter
    # makes the graph lane indistinguishable from the control-plane lane at this
    # seam — and the wrong-lane regression this docstring is about (the round-5
    # P2: Supabase listings riding the graph lane under its cold-projection
    # bound) would keep this pin green. Measured: with the lane decision forced
    # to `_graph_offload`, the row assertion alone passes.
    lanes = {"cp": 0, "graph": 0}

    async def _cp_rec(fn, *, op, **_kwargs):
        lanes["cp"] += 1
        return fn()

    async def _graph_rec(fn, *, op, **_kwargs):
        lanes["graph"] += 1
        return fn()

    monkeypatch.setattr(ha_mod, "_cp_offload", _cp_rec)
    monkeypatch.setattr(ha_mod, "_graph_offload", _graph_rec)

    rows = asyncio.run(ha_mod.list_my_orgs({"user_id": "u-3718"}))

    assert [(r["org_id"], r["graph_count"], r["default_graph_id"])
            for r in rows] == [("org-x", 1, "org-x-pg")], (
        f"the Supabase-mode switcher did not answer from the control plane: "
        f"{rows!r} (#3718)")
    # 1 membership scan + 1 Team read (`_org_node`) + 1 listing submission.
    # The scan and the Team read are on THIS lane too (they branch on the mode
    # and enumerate no registry), which is why the count is 3 and not 1.
    assert lanes == {"cp": 3, "graph": 0}, (
        f"the Supabase switcher did not run on the control-plane lane only: "
        f"{lanes!r} (#3718)")

    # And the CHUNK is sized for THIS lane's bound, not the graph lane's: the
    # Supabase read is 3 PostgREST round trips per org under a 10 s bound, so
    # the same count the registry lane uses (8) would budget 24 against it.
    org_count = 9
    monkeypatch.setattr(
        sb, "user_memberships",
        lambda cp, uid: [{"org_id": f"org-{i}", "role": "owner"}
                         for i in range(org_count)])
    monkeypatch.setattr(
        sb, "org_by_id",
        lambda cp, org_id: {"id": org_id, "name": org_id, "tier": "free"})
    monkeypatch.setattr(
        sb, "graph_metadata",
        lambda cp, org_id: [{"graph_id": f"{org_id}-pg", "kind": "default"}])
    lanes.update(cp=0, graph=0)

    rows = asyncio.run(ha_mod.list_my_orgs({"user_id": "u-3718"}))

    expected_chunks = -(-org_count // ha_mod._GRAPH_LIST_CONTROL_PLANE_CHUNK)
    assert expected_chunks >= 2, (
        f"this pin's premise is broken: {org_count} orgs span only "
        f"{expected_chunks} chunk(s) (#3718)")
    assert lanes == {"cp": 1 + org_count + expected_chunks, "graph": 0}, (
        f"{org_count} Supabase orgs used lanes {lanes!r}, expected "
        f"{1 + org_count + expected_chunks} control-plane call(s) (1 scan + "
        f"{org_count} Team reads + {expected_chunks} chunks) and no graph-lane "
        f"call — the lane or the per-lane chunk size regressed (#3718)")
    assert len(rows) == org_count, (rows,)


# ── AST inventory pin: the sync-FalkorDB-on-the-loop class ─────────────────
#
# The #2988 pin in `test_health_ready_nonblocking.py` matches one handler and
# one attribute (`attr == "query"`); the #3498 pin is name-based but covers the
# declared CONTROL-PLANE seam helpers. Neither sees the graph seam this change
# is about: `sdk._get_proj()` / `sdk._get_registry()` and any call on the graph
# handle they return (`proj.g.query(...)`, `reg.query(...)`). This pin is
# NAME-BASED over EVERY async body, so a new route (or helper) that runs sync
# FalkorDB I/O inline fails here — which is the way this defect regrew three
# times (#2988, #3035, #3086) before anyone noticed.
#
# BOUNDARY, stated rather than implied: the scanned names are the DECLARED
# FalkorDB seams — `_get_proj`, `_get_registry`, `dream_health_check`, and any
# `.g.query` on a graph handle. A blocking call reached through some sync helper
# (e.g. `_graph_has_org_namespace` -> `_registry_existing_graphs().list_graphs()`,
# or the onboarding writers) is NOT visible here — the scan walks async bodies
# and a sync helper's own graph I/O is one level down. Those helper-mediated
# sites are part of the declared residual below. Calls inside an offload
# boundary (`asyncio.to_thread`, `run_in_executor`, `_run_off_loop`,
# `_run_with_close`, `_run_dream_on_pool`, `_cp_offload`, ...) are not on the
# loop and are skipped — including a callable REFERENCE argument at any
# position (the callable is arg 0 for `to_thread`, arg 1 for `run_in_executor`).
# A locally defined function is scanned only when it is INVOKED on the loop;
# one handed to a boundary as a reference (possibly wrapped in
# `functools.partial`) runs in the worker and is skipped.
#
# #4660 — a SECOND class of scanned name. The construction seams
# (`_make_sdk` / `_data_sdk`) are scanned by the same walk but RECORDED
# separately (`_inline_seam_hits` returns two lists), because "this body builds
# an SDK on the loop" and "this body runs a graph read/attach on the loop" are
# different defects with different fixes. What the widened scan still does NOT
# see, stated rather than implied: SDK construction reached through a sync
# wrapper (`_open_org_graph_sdk`, `_registry_sdk` — both construct via
# `_make_sdk` one level down), which is the same helper-mediated boundary the
# paragraph above names, and which the behavioural probe extension in
# `tests/test_dataplane_lane_loop_responsiveness.py` (#4660) is the guard for.
_GRAPH_SEAM_CALLEES = frozenset({"_get_proj", "_get_registry", "dream_health_check",
                           # #3718: the org switcher's listing seam. Sync by
                           # design (it returns the rows), and its FalkorDB I/O
                           # is reached through the cached ``_registry_anchor()``
                           # — a name this scan does not otherwise know. Without
                           # this member the switcher's listing was invisible to
                           # the inventory: reverting it to an inline per-org
                           # call left ``_has_inline_graph_io(list_my_orgs)``
                           # EMPTY, so its ``_OFFLOADED_ASYNC_BODIES`` entry
                           # asserted nothing (measured).
                           "_graph_list_for"})
#: SDK CONSTRUCTION seams (#4660) — kept SEPARATE from the graph seams above so
#: the two classes of violation stay distinguishable in the failure message
#: (``test_graph_io_is_offloaded``) instead of merging into one count that hides
#: which of the two regressed.
#:
#: Building an SDK is NOT free, and it is not free of the loop: ``_make_sdk``
#: (which ``_data_sdk`` wraps) runs in embedded mode — no ``TORTOISE_DB_URI``,
#: the fly.toml default —
#:
#: * ``_anchor_usable(anchor, db_path)``, a PROBE QUERY against the keepalive
#:   anchor, and
#: * on an anchor miss, ``with _KEEPALIVE_LOCK: ... anchor = TortoiseSDK(...)``
#:   plus its eager ``_get_proj()`` — an eager connect that HOLDS the socket.
#:
#: Both are blocking FalkorDB socket I/O on whatever thread calls them. This is
#: the gap that let #4645's round-1 P1 through: four of the twelve bodies the PR
#: claimed to have off-loaded still built their SDK on the loop, and BOTH guards
#: passed because this seam set did not exist and the behavioural probe only
#: observed ``_get_proj``. It cost a reviewer reading the module to catch it.
_SDK_CONSTRUCTION_SEAMS = frozenset({
    "_make_sdk", "_data_sdk",
    # #10180: the default-graph resolvers are CONSTRUCTION seams too. They
    # build the SDK through `_make_sdk`, so a body that opens its SDK through
    # one of them constructs on the loop exactly as an inline `_make_sdk` does
    # — scanning only the two spellings below would report the CORRECT shape
    # as clean and make this class blind to every lane the default-graph
    # resolver converted (`patch_onboarding_state` is the one that caught it).
    "_org_sdk", "_org_sdk_for_credential", "_org_sdk_from_name",
})
#: Calls whose callable argument runs in a WORKER. ``_graph_offload`` was the
#: missing member (#4660): it is the #3498 bounded graph-pool seam
#: (``_graph_offload`` -> ``_cp_offload(pool="graph")``) and is how
#: ``_data_sdk_offloaded`` already runs ``_data_sdk`` off the loop — but it was
#: not declared here, so `_data_sdk_offloaded`'s own (correct, off-loop)
#: ``_data_sdk`` call was reported as an on-loop construction. A boundary that
#: is not declared reports the CORRECT shape as a violation, which is how a
#: real finding gets dismissed as noise.
_OFFLOAD_BOUNDARY_CALLEES = frozenset({
    "to_thread", "_run_off_loop", "_submit_off_loop", "_run_dream_on_pool",
    "_run_with_close", "run_in_executor",
    # #4709: the index job's OWN-pool hand-off (``github_indexer``). Same
    # UNBOUNDED semantics as ``_run_off_loop``, but a dedicated pool instead
    # of the loop's shared default executor.
    "_run_index_off_loop",
    # #10602: the READ path's own bounded offload (`hosted_api._read_offload`,
    # the ``read`` pool). Without this member the AST pin cannot see the read
    # routes' round trip at all and reports the CORRECT shape as a violation
    # (measured: ``list_points`` "declared OFF-LOADED but still run sync FalkorDB
    # GRAPH I/O inline") — the same blindness ``_graph_offload`` was added for
    # in #4660.
    "_read_offload", "_write_offload",
    "_cp_offload", "_oauth_offload", "run_control_plane_call",
    "run_on_daemon_worker", "_graph_offload",
    # #3718: the per-MODE lane alias in ``list_my_orgs``
    # (``offload = _cp_offload if is_supabase_enabled() else _graph_offload``).
    # The scan sees the call through the local name, so the alias itself must be
    # declared here for the listing's ``_graph_list_for`` to be recognised as
    # OFF-loop — otherwise the correct shape is reported as a violation (the same
    # failure mode ``_graph_offload`` was added for in #4660).
    "offload",
})

#: Async bodies this change OFF-LOADS. A subset assertion: a rename or a
#: refactor that drops one back onto the loop fails `test_graph_io_is_offloaded`.
#: NOTE: the assertion is about the SEAMS THE SCAN SEES. ``patch_onboarding_state``
#: has them off-loaded — the ``_node_sdk._get_proj()`` read inside the nested
#: ``_read_node`` closure (reached because the closure is INVOKED on the loop)
#: and the ``_graph_has_org_namespace`` probe handed to ``to_thread`` by
#: reference — but its later onboarding WRITES still run through sync helpers
#: the scan cannot see; those are part of the residual, not covered by this set.
#: ⚠️ The same caveat is why ``_run_indexing`` is NOT here. #4709 took its
#: WALK and its two ``_update_onboarding_state`` writes off the loop (the walk
#: inside ``index_repo`` via ``_project_items`` — which also carries the O(file)
#: journal registration read as its first statement — the writes via
#: ``_run_off_loop(_INDEX_EXECUTOR, ...)`` + ``_echo=False``), but the
#: ``_make_sdk`` construction, the attach handed to ``backfill_legacy_closed``
#: and that scan ITSELF still run in the body,
#: and an attach that moved to a worker would resolve the embedded per-test
#: store from a reused pool thread's STALE stem (tortoise#7500, the defect that
#: reverted #4645's hand-offs). This set asserts NO construction and NO graph
#: seam, so membership would still be VACUOUS — the declaration the round-4
#: review removed. It stays in ``_KNOWN_INLINE_HELPER_RESIDUAL`` and
#: ``test_run_indexing_residual_is_named_head_on`` pins its exact remaining
#: sites so the claim cannot drift.
#: Async bodies whose sync FalkorDB I/O is off-loaded with NO residuals the
#: scan can see — neither a graph seam NOR an SDK construction on the loop.
#:
#: ⚠️ ``list_points``, ``get_point``, ``org_info``, ``list_sessions``,
#: ``get_session_detail``, ``dream_health``, ``list_api_keys``, ``list_members``,
#: ``list_pending_invites_for_me``, ``patch_onboarding_state`` and
#: ``invite_info`` were members of the residual until #4660 widened the scan:
#: their graph READS are off-loaded, but their ``_data_sdk`` /
#: ``_make_sdk(namespace="registry")`` CONSTRUCTION ran on the loop. #3718
#: burned down the six DATA-plane bodies of that group — ``list_points``,
#: ``get_point``, ``org_info``, ``list_sessions``, ``get_session_detail`` and
#: ``dream_health`` — and they are members of THIS set because their
#: construction is now off the loop too (``_data_sdk_offloaded`` / the raw
#: ``_graph_offload`` seam). The five that remain construction residuals —
#: ``list_api_keys``, ``list_members``, ``list_pending_invites_for_me``,
#: ``patch_onboarding_state``, ``invite_info`` — live in
#: ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION`` below, each with a
#: recorded reason (registry-plane #2446 / worker-owned close), NOT in this set.
_OFFLOADED_ASYNC_BODIES = frozenset({
    # #3718 residual 3 — the DATA-plane seam outside the REST-converted
    # bodies. These were ``_KNOWN_INLINE_*_RESIDUAL`` until this change
    # off-loaded their projection attach / registry attach / graph round
    # trips. ``commit_session`` and ``delete_session`` each had a whole
    # no-`await` SYNC sequence and move as ONE worker hand-off, so no
    # interleaving point is added; the other ten off-load each sync call at
    # its own site (so they DO gain await points), and `public_demo` — the one
    # whose check-then-act had to stay atomic — is a single hand-off too.
    # Behavioural coverage for the lane lives in
    # ``tests/test_dataplane_lane_loop_responsiveness.py``.
    "_lifespan", "public_demo",
    "commit_session", "delete_session",
    "backups_create", "backups_restore", "backups_sweep",
    "backups_purge", "backups_rebaseline", "backups_drill",
    "backups_drill_scheduled",
    # #3718: the org switcher's LISTING half. On the REGISTRY path its per-org
    # listings build NO handle of their own (they reuse the process-lifetime
    # ``_registry_anchor()``); on the SUPABASE path the read is PostgREST and
    # builds no graph handle at all. Either way the body reaches its FalkorDB
    # seam through the per-mode lane alias (``offload``, declared as a boundary
    # above) and through ``_graph_list_for`` (declared as a graph seam), so the
    # set's "no seam, no construction the scan can see" holds for the right
    # reason — and would fail if either went back inline (verified both ways).
    # The one anchor build on the REGISTRY request path is ``_org_node``'s, and
    # that helper stays INLINE under #2446 — which is why `_user_memberships` /
    # `_org_node` are in ``_KNOWN_INLINE_HELPER_RESIDUAL`` and NOT here.
    # Behavioural pins:
    # ``test_org_switcher_listing_runs_off_the_loop``,
    # ``test_org_switcher_listing_is_chunked_and_loses_no_row`` and
    # ``test_org_switcher_listing_never_builds_a_graph_handle_in_supabase_mode``.
    "list_my_orgs",
    # #3718 (construction half of #4660): the DATA-plane read handlers built
    # their per-request SDK on the loop while already off-loading the read it
    # serves. `_data_sdk_offloaded` (the #3773 twin) returns the identical SDK,
    # so these are one-thread-hand-off conversions with no semantic change;
    # `org_info` builds directly via `_make_sdk`, so it uses the raw
    # `_graph_offload` seam. Behavioural pins:
    # ``test_read_route_construction_is_offloaded`` — the count is
    # ``len(_CONSTRUCTION_CASES)``, derived, not restated here — each one RED on
    # the inline shape (`sdk_built_on_loop` True, thread MainThread).
    "list_points", "get_point", "org_info", "list_sessions",
    "get_session_detail", "dream_health",
    # #3718 (second construction batch): four more DATA-plane read routes whose
    # SDK was built on the loop — NOT the last ones, and this block's examples
    # are illustrations, not the inventory (see ``_KNOWN_INLINE_ROUTE_RESIDUAL``
    # and ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION`` for that).
    # `list_packs`
    # (`_make_sdk(namespace=org_id)`) and `volunteer_context` (`_data_sdk(org)`)
    # still construct inline with an already-`to_thread` round trip, and stay in
    # ``_KNOWN_INLINE_ROUTE_RESIDUAL``; the registry-plane reads (``list_api_keys``,
    # ``list_members``, ``list_pending_invites_for_me``, ``invite_info``) stay in
    # ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION``. `search` (the
    # primary read
    # path) and `topic_summary` already off-loaded the ROUND TRIP; their
    # construction did not. `session_context` (`GET /v1/context`, the memory
    # digest every HOSTED agent session-start hook reads — a local/embedded hook
    # calls `TortoiseSDK.session_context()` directly, `tortoise/__main__.py:3013`) and `issue_insight` called
    # the SDK INLINE, so their round trip moved too. Behavioural pins:
    # ``test_read_route_construction_is_offloaded`` — membership is
    # ``_CONSTRUCTION_OFFLOADED_READS``, derived, so nothing here is restated by
    # position — plus ``test_read_route_offloads_graph_io``, which REDs on the
    # inline shape only for ``session_context`` / ``issue_insight`` (their round
    # trip moved here) and is the ANTI-REGRESSION pin for ``search`` /
    # ``topic_summary`` (their round trip was already off the loop, so they
    # PASS pre-change — do not read that row as a failed conversion).
    "search", "topic_summary", "session_context", "issue_insight",
})

#: Async bodies whose GRAPH I/O is off-loaded but whose SDK CONSTRUCTION is
#: still on the loop (#4660). Declared, visible residual — NOT a claim that
#: these bodies are clean.
#:
#: #3718 burned down the six DATA-plane read bodies that used to be here
#: (``list_points``, ``get_point``, ``org_info``, ``list_sessions``,
#: ``get_session_detail``, ``dream_health``) — they now live in
#: ``_OFFLOADED_ASYNC_BODIES``. The five below are a DIFFERENT class and were
#: deliberately left, each for a recorded reason rather than for effort:
#:
#: * ``list_api_keys`` / ``list_members`` / ``list_pending_invites_for_me`` /
#:   ``invite_info`` construct on the REGISTRY plane (``_make_sdk(namespace=
#:   "registry")``), and registry reads carry the #2446 thread-dependence
#:   measurement: off-loading them made
#:   ``test_invites_http.py::TestExpiredInviteReMint`` see an EMPTY member list
#:   (inline passes 4/4), i.e. an auth-path read whose result depends on which
#:   thread runs it. Reproduce that measurement for THESE queries before
#:   converting them — the reference case lives in
#:   ``_KNOWN_INLINE_HELPER_RESIDUAL`` (``_membership_role``).
#: * ``patch_onboarding_state`` constructs inside a WORKER-OWNED close: its read
#:   closure closes the SDK in the worker's own ``finally`` (CPython #87185), so
#:   moving the construction means moving the close's subject too — a separate
#:   unit with its own proof, not a one-line swap.
#:
#: Two assertions hold for the membership, so this set can only shrink by
#: actually off-loading the construction:
#: * every member is FLAGGED by the widened scan — dropping a name without
#:   converting the body REDS ``test_graph_io_is_offloaded``;
#: * every member's GRAPH-seam hits are empty — re-inlining a read/attach in one
#:   of these bodies is still a failure, not an upgrade to "construction-only".
_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION = frozenset({
    "list_api_keys", "list_members", "list_pending_invites_for_me",
    # The public invite-info read: its READS are off-loaded — the registry legs
    # via ``asyncio.to_thread`` (the sibling registry reads' house style) and the
    # Supabase control-plane legs via ``_cp_offload`` — but its TWO
    # ``_make_sdk(namespace="registry")`` attaches are built on the loop.
    "invite_info",
})

#: FastAPI route handlers STILL running sync FalkorDB I/O inline. Declared,
#: reviewed residual — burn down under #3718 (kept open via #2924). A NAME
#: leaving this set without the handler being off-loaded fails
#: `test_graph_io_is_offloaded`; a NEW inline route fails the same assertion.
_KNOWN_INLINE_ROUTE_RESIDUAL = frozenset({
    "provision_tenant", "register_user", "create_api_key", "revoke_api_key",
    "toggle_api_key_enabled", "delete_graph", "invite_to_org", "accept_invite",
    "invite_otp", "resend_invite", "expire_invite", "decline_invite",
    "remove_member", "change_member_role", "import_org", "reconcile",
    "agent_signup", "session_key", "github_callback", "webhooks_stripe",
    # #4355: the replacement-aware rotate route. Same declared residual as its
    # siblings create_api_key / revoke_api_key — its READS are off-loaded
    # (_rotatable_key_row, api_key_occupies_slot, _claim_key_revocation via
    # asyncio.to_thread) but _mint_key is inline exactly as create_api_key's
    # is, so the mint stays atomic under the same all-sync critical section.
    "rotate_api_key",
    # #4660: the routes the WIDENED scan (SDK-construction seams) newly sees.
    # Their graph I/O was already declared residual by the graph-seam scan —
    # what is new is that their INLINE ``_make_sdk`` / ``_data_sdk`` is now
    # visible and named here rather than passing silently. Same burn-down
    # (#3718 via #2924); the inventory is posted on #3718.
    # `search`, `topic_summary`, `session_context` and `issue_insight` left
    # this set in the #3718 second construction batch — their SDK construction
    # (and, for the latter two, their round trip) is off the loop now, so they
    # live in ``_OFFLOADED_ASYNC_BODIES`` where a regression reds instead of
    # passing as declared debt.
    "accept_invite_by_id", "agent_token_revoke", "create_graph", "create_org",
    "create_org_graph", "list_graphs", "list_invites",
    "list_packs", "rescind_invite",
    "upload_pack_manifest", "volunteer_context",
})

#: Non-route async bodies with inline sync FalkorDB I/O — the per-request auth
#: dependency `get_current_org` (6 sites, the single highest-traffic one), the
#: membership/owner gates, the capture path (`_capture_session_impl` AND the
#: `_report_capture` report half #14232 split out of it) and the
#: registry/backup helpers. `_lifespan` was a member until #3718 residual 3
#: off-loaded its `_control_plane_source` resolve.
#:
#: #14232 — WHY BOTH HALVES ARE NAMED. The ACK split moved the extraction's
#: report half into a NESTED ``async def _report_capture`` inside
#: ``_capture_session_impl``. This scan walks every ``AsyncFunctionDef``
#: including nested ones, so the nested body is enumerated under its OWN name
#: while ``ast.walk`` over the outer body still reports the same two lines —
#: the residual entry above covered the OUTER name only, so the nested one
#: arrived undeclared and this pin reddened (#14261, CI `test (a)`: "async
#: body/bodies [('_report_capture', [22482, 22512])] ... are NOT in the declared
#: residual"). Declaring it is NOT new debt: the two sites are the same two
#: SDK constructions (``_org_sdk`` / ``_org_sdk_from_name``) the outer body
#: was already declared for, and the #7500 constraint is why they cannot move
#: — ``_make_sdk`` may not be constructed in a worker thread, while every
#: graph READ on that path already rides ``_run_off_loop`` /
#: ``_CAPTURE_EXECUTOR``. ``_extract_capture`` (the other half) has ZERO
#: inline hits and is correctly absent from every residual set.
#:
#: `_run_indexing` is here (not in `_OFFLOADED_ASYNC_BODIES`) because, after
#: #4709, sites in its OWN body still run on the loop, and they are declared
#: residuals rather than omissions. Two are the tortoise#7500 constraint: the
#: `_make_sdk` construction, and the `org_sdk._get_proj()` attach passed to
#: `backfill_legacy_closed`. A worker-thread construction/attach resolves the
#: embedded per-test store path from a reused pool thread's STALE inherited
#: stem (epic #1686's currency check then fails closed to the non-per-test
#: path), so the job writes to a store the test's reader never looks at —
#: measured as 3 deterministic reds under #4645, whose hand-offs were
#: reverted for it. The attach can move only once #7500 lands.
#: `_relink_sessions_after_index` (the completion relink pass) is a third,
#: same constraint — a sync helper that builds its own SDK.
#: `backfill_legacy_closed`'s OWN one-time SCAN is the fourth and is NOT
#: #7500-bound: it takes the same `proj` handle, so it CAN move to the index
#: pool; it stays inline because the `github_legacy_backfill_done` marker
#: bounds it to ONE run per org. The WALK (now `index_repo._project_items`,
#: another module — it also carries the O(file) journal registration read as
#: its first statement) and the single cursor persist
#: (`_update_onboarding_state`, shared by the `completed` and `failed` exits,
#: on the index job's own pool — `_run_off_loop(_INDEX_EXECUTOR, ...)` — plus
#: `_echo=False`, and written BEFORE the terminal status)
#: ARE off the loop as of #4709. `test_run_indexing_residual_is_named_head_on`
#: pins exactly which calls may still sit inline here, so the walk or a write
#: cannot silently come back.
#:
#: Same declared residual; same burn-down. Scanned rather than ignored because a
#: dependency body is still ON the loop.
_KNOWN_INLINE_HELPER_RESIDUAL = frozenset({
    # #14895: `get_current_org`'s registry-lane body was extracted verbatim into
    # `_get_current_org_registry` so the claim funnel resolves a pasted key
    # through the SAME auth path. Same inline registry sites as the declared
    # `get_current_org` residual they replaced (now dormant here: the outer
    # function delegates), so the residual follows the extraction (the
    # `_report_capture` precedent, #14232) instead of going vacuous on a rename.
    "_get_current_org_registry",
    "_capture_session_impl", "_report_capture",
    "_user_memberships",
    "_membership_org", "_org_node", "_count_active_free_memberships",
    "_owned_free_org_ids", "_create_org_registry_lane",
    "_apply_graph_recording_override", "_apply_graph_rename", "_graph_row_probe",
    "_rollback_restore_name_race", "_trash_name_conflict",
    "_require_owner_admin", "_require_owner", "_registry_mismatch_accept_v2",
    "_registry_accept_by_id", "_quarantine_import",
    "_run_indexing",
    # #2446: the membership read the owner/admin gate has always performed,
    # extracted into `_membership_role` by the own-key slice. Same read and same
    # class as `_membership_org` / `_require_owner_admin` above, so it belongs
    # here rather than in a new exemption. Off-loading it is measurably unsafe
    # today: both `asyncio.to_thread` and `_graph_offload` made
    # `test_invites_http.py::TestExpiredInviteReMint` see an EMPTY member list
    # (the inline form passes 4/4), i.e. an auth-path read whose result depends on
    # which thread runs it. Declared debt with that evidence attached beats a
    # silent behaviour change on an authorization path.
    "_membership_role",
    # #4660: the helper bodies the WIDENED scan newly sees. Same class as the
    # route block above — inline SDK construction that was invisible to the
    # graph-seam set.
    #
    # ``_run_docs_indexing`` is the concrete instance #4660's thread called out:
    # it keeps an inline ``_make_sdk(namespace=org_id)`` on the loop (two sites)
    # and surfaced only because a round-2 reviewer followed ``_run_indexing``'s
    # sync helper by hand. ``_accept_mismatch_v2`` / ``_create_onboarding_org_lane``
    # / ``_graph_quota_gate`` / ``_restore_trash_graph_locked`` /
    # ``_agent_recover_flow`` are the same shape.
    "_accept_mismatch_v2", "_agent_recover_flow",
    "_create_onboarding_org_lane", "_graph_quota_gate",
    "_restore_trash_graph_locked", "_run_docs_indexing",
    # #4355: the mint's #528 analytics actor resolution, extracted verbatim out
    # of create_api_key so the rotate route shares it (one implementation). It
    # was inline-on-the-loop before the extraction and still is — same residual,
    # now named.
    "_key_created_analytics",
})


def _graph_bound_names(node: ast.AST) -> set[str]:
    """Names bound to a graph handle — when the assigned expression uses a
    ``_get_proj()`` / ``_get_registry()`` / ``dream_health_check`` seam either as
    a CALL (``proj = sdk._get_proj()``) or as a bare ATTRIBUTE REFERENCE
    (``proj = await asyncio.to_thread(sdk._get_proj)``, the shape
    ``get_session_detail`` uses, where the seam is the callable argument and has
    no call parens of its own). The first revision matched only the Call form,
    so the offload-wrapped handle was invisible to the ``base.id in bound`` rule
    and a later inline ``proj.query(...)`` (no ``.g``) could not be flagged
    (#3718 review, reproduced with a mutation).
    """
    names: set[str] = set()
    for n in ast.walk(node):
        if not isinstance(n, ast.Assign):
            continue
        if any(
            (isinstance(sub, ast.Call)
             and _callee_name(sub.func) in _GRAPH_SEAM_CALLEES)
            or (isinstance(sub, ast.Attribute)
                and sub.attr in _GRAPH_SEAM_CALLEES)
            for sub in ast.walk(n.value)
        ):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def _inline_seam_hits(node: ast.AsyncFunctionDef) -> tuple[list[int], list[int]]:
    """``(graph-seam lines, SDK-construction lines)`` NOT inside an offload boundary.

    Two lists, not one (#4660): an SDK built on the loop is a different defect
    from a graph read run on the loop, and a caller that merged them could not
    tell which class a failure was, nor report the counts separately.
    """
    bound = _graph_bound_names(node)
    hits: list[int] = []
    construction: list[int] = []

    # Nested (locally defined) functions. A nested def's body is ON the loop
    # only when it is INVOKED there; one that is merely handed to an offload
    # boundary as a callable REFERENCE runs in the worker and is not scanned.
    # The earlier revision skipped EVERY nested def in both loops, which made
    # this guard vacuous for any handler whose seams sit inside a closure:
    # `patch_onboarding_state`'s `_read_node` is the one that mattered — reverting
    # its offload to a bare `_read_node()` left this function returning []
    # (#4455 review P1, mutation-reproduced).
    nested_names = {
        sub.name
        for sub in ast.walk(node)
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
        and sub is not node
    }
    on_loop_nested = _nested_defs_invoked_on_loop(
        node, nested_names, _OFFLOAD_BOUNDARY_CALLEES)

    def visit(current: ast.AST) -> None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                ast.ClassDef)):
            if getattr(current, "name", None) in on_loop_nested:
                for stmt in current.body:
                    visit(stmt)
            return
        if isinstance(current, ast.Call):
            if _callee_name(current.func) in _OFFLOAD_BOUNDARY_CALLEES:
                for child in _offload_boundary_eager_children(current):
                    visit(child)
                return
            name = _callee_name(current.func)
            if name in _SDK_CONSTRUCTION_SEAMS:
                construction.append(current.lineno)
            elif name in _GRAPH_SEAM_CALLEES:
                hits.append(current.lineno)
            elif isinstance(current.func, ast.Attribute):
                base = current.func.value
                if (name == "query" and isinstance(base, ast.Attribute)
                        and base.attr == "g") or (isinstance(base, ast.Name) and base.id in bound):
                    hits.append(current.lineno)
        for child in ast.iter_child_nodes(current):
            visit(child)

    for stmt in getattr(node, "body", []):
        visit(stmt)
    return hits, construction


def _has_inline_graph_io(node: ast.AsyncFunctionDef) -> list[int]:
    """Line numbers of sync-FalkorDB seams NOT inside an offload boundary.

    BOTH classes (graph seams and SDK construction) merged, ascending — the
    shape the mutation tests assert. Callers that must tell the classes apart
    use :func:`_inline_seam_hits`.
    """
    hits, construction = _inline_seam_hits(node)
    return sorted(hits + construction)


def _inline_construction_lines() -> dict[str, list[int]]:
    """Body name -> on-loop SDK-construction lines only (#4660)."""
    tree = ast.parse(HOSTED_API.read_text())
    out: dict[str, list[int]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            _hits, construction = _inline_seam_hits(node)
            if construction:
                out[node.name] = construction
    return out


def _inline_graph_io_bodies() -> dict[str, list[int]]:
    """Body name -> ALL on-loop seam lines (both classes, ascending)."""
    tree = ast.parse(HOSTED_API.read_text())
    return {
        node.name: lines
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and (lines := _has_inline_graph_io(node))
    }


def _inline_graph_seam_lines() -> dict[str, list[int]]:
    """Body name -> on-loop GRAPH-seam lines only (class 1 of two, #4660)."""
    tree = ast.parse(HOSTED_API.read_text())
    out: dict[str, list[int]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            hits, _construction = _inline_seam_hits(node)
            if hits:
                out[node.name] = hits
    return out


def test_graph_handle_binding_rule_detects_offload_wrapped_binding():
    """The offload-wrapped handle binding must be recorded, so a later INLINE
    call on it that is not spelled ``.g.query`` (e.g. ``proj.query(...)`` or
    ``proj.db.list_graphs()``) is still flagged — the round-1 revision matched
    only the Call form and missed it (#3718 review, mutation-reproduced).
    """
    node = ast.parse(
        "async def _probe():\n"
        "    proj = await asyncio.to_thread(sdk._get_proj)\n"
        "    _rows = proj.query('MATCH (n) RETURN n')\n"
    ).body[0]
    assert _graph_bound_names(node) == {"proj"}, (
        "the offload-wrapped `_get_proj` binding was not recorded as a graph "
        "handle — a later inline call on it would be invisible (#3718 review)")
    assert _has_inline_graph_io(node) == [3], (
        "an inline `proj.query(...)` on an offload-wrapped binding was not "
        "flagged (#3718 review)")

    # The direct and lambda-wrapped forms must keep working.
    direct = ast.parse(
        "async def _probe():\n"
        "    proj = sdk._get_proj()\n"
        "    _rows = proj.query('MATCH (n) RETURN n')\n"
    ).body[0]
    assert _graph_bound_names(direct) == {"proj"}
    # The direct form ALSO has the seam call itself inline (line 2); the
    # offload forms have it inside a boundary, so only the read is flagged.
    assert _has_inline_graph_io(direct) == [2, 3]
    wrapped = ast.parse(
        "async def _probe():\n"
        "    proj = await asyncio.to_thread(lambda: sdk._get_proj())\n"
        "    _rows = proj.g.query('MATCH (n) RETURN n')\n"
    ).body[0]
    assert _graph_bound_names(wrapped) == {"proj"}
    assert _has_inline_graph_io(wrapped) == [3]


def test_nested_closure_invocation_rule():
    """A nested def is scanned only when it is INVOKED on the loop.

    The round-2 revision scans a locally defined function's body when it is
    called bare (``_read()`` — on the loop) and skips it when it is only
    handed to an offload boundary as a callable REFERENCE
    (``asyncio.to_thread(_read)``, ``run_in_executor(pool, _read)``, or a
    ``functools.partial`` wrapping) — which runs in the worker. Before this,
    ``patch_onboarding_state`` returned ``[]`` either way, so its off-load
    assertion was vacuous (#4455 review P1, mutation-reproduced).
    """
    invoked = ast.parse(
        "async def _probe():\n"
        "    def _read():\n"
        "        return sdk._get_proj()\n"
        "    node = _read()\n"
    ).body[0]
    assert _has_inline_graph_io(invoked) == [3], (
        "a nested def invoked bare on the loop was not scanned (#4455 review)")

    offloaded = ast.parse(
        "async def _probe():\n"
        "    def _read():\n"
        "        return sdk._get_proj()\n"
        "    node = await asyncio.to_thread(_read)\n"
    ).body[0]
    assert _has_inline_graph_io(offloaded) == [], (
        "a nested def handed to an offload boundary as a reference was scanned "
        "— the off-load assertion would be wrong (#4455 review)")

    executor = ast.parse(
        "async def _probe():\n"
        "    def _read():\n"
        "        return sdk._get_proj()\n"
        "    node = await loop.run_in_executor(pool, _read)\n"
    ).body[0]
    assert _has_inline_graph_io(executor) == [], (
        "a nested def passed at arg 1 of run_in_executor was scanned as inline "
        "(#4455 review)")

    partial = ast.parse(
        "async def _probe():\n"
        "    def _read():\n"
        "        return sdk._get_proj()\n"
        "    node = await _run_with_close(\n"
        "        _DREAM_EXECUTOR, functools.partial(ctx.run, _read), timeout=1)\n"
    ).body[0]
    assert _has_inline_graph_io(partial) == [], (
        "a nested def wrapped in functools.partial for an offload boundary was "
        "scanned as inline (#4455 review)")

    seam_free = ast.parse(
        "async def _probe():\n"
        "    def _clean():\n"
        "        return 1\n"
        "    return _clean()\n"
    ).body[0]
    assert _has_inline_graph_io(seam_free) == [], (
        "a seam-free nested def invoked on the loop produced a false positive "
        "(#4455 review)")


def test_sdk_construction_seam_is_scanned_and_reported_separately():
    """#4660: an SDK built on the loop is flagged, as its OWN class.

    The pre-#4660 seam set was graph-only, so ``_make_sdk`` / ``_data_sdk`` —
    which is where the embedded-mode anchor probe and eager connect live — were
    INVISIBLE: a body could build its SDK on the loop and both guards stayed
    green (the #4645 round-1 P1). The class must also stay distinguishable from
    the graph-seam class, so a failure says which one regressed.
    """
    inline = ast.parse(
        "async def _probe():\n"
        "    sdk = _data_sdk(org)\n"
        "    return sdk\n"
    ).body[0]
    graph_lines, construction_lines = _inline_seam_hits(inline)
    assert construction_lines == [2], (
        "an inline `_data_sdk(...)` was not reported as an SDK-construction "
        "violation — the #4660 seam set is not wired in")
    assert graph_lines == [], (
        "an inline `_data_sdk(...)` was mis-classified as a GRAPH-seam hit; "
        "the two classes must stay apart so the failure message says which "
        "one regressed (#4660)")
    assert _has_inline_graph_io(inline) == [2], (
        "the merged view must still report the construction site, or every "
        "existing caller silently loses the new class (#4660)")

    # Off-loaded construction is NOT a violation — the `_graph_offload`
    # boundary was the missing member that made `_data_sdk_offloaded` itself
    # report as an on-loop construction (#4660).
    offloaded = ast.parse(
        "async def _probe():\n"
        "    return await _graph_offload(lambda: _data_sdk(org), op='data_sdk')\n"
    ).body[0]
    assert _inline_seam_hits(offloaded) == ([], []), (
        "`_graph_offload` is not declared as an offload boundary — the "
        "CORRECT off-loop shape (`_data_sdk_offloaded`) reports as a "
        "violation, and a real finding gets dismissed as noise (#4660)")

    # A construction seam must not be treated as a graph HANDLE binding either:
    # `sdk = _make_sdk(...)` does not make `sdk.query(...)` a graph-seam hit.
    handle = ast.parse(
        "async def _probe():\n"
        "    sdk = _make_sdk(namespace='registry')\n"
        "    return sdk.query('MATCH (n) RETURN n')\n"
    ).body[0]
    assert _inline_seam_hits(handle) == ([], [2]), (
        "the construction seam leaked into the graph-handle binding rule "
        "(#4660: only `_get_proj` / `_get_registry` / `dream_health_check` "
        "bind a graph handle)")


def test_async_body_inventory_is_visible():
    """The scan must be seeing the surface it claims to guard."""
    bodies = [n for n in ast.walk(ast.parse(HOSTED_API.read_text()))
              if isinstance(n, ast.AsyncFunctionDef)]
    assert len(bodies) > 150, (
        f"only {len(bodies)} async bodies parsed — the scan is not seeing the "
        "hosted surface it is supposed to guard")


def test_sense_making_route_bodies_have_no_inline_graph_io():
    """The sense-making router is mounted on hosted_api and owes its off-load
    discipline too: no async route body may run sync FalkorDB I/O inline.

    The graph calls live inside the ``_do`` closures handed to ``_run_read`` /
    ``_run_write`` (which off-load them); this catches a future route that calls
    a graph seam or SDK construction directly on the event loop.
    """
    tree = ast.parse(SENSE_MAKING_ROUTES.read_text())
    bodies = [
        (node.name, lines)
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and (lines := _has_inline_graph_io(node))
    ]
    assert not bodies, (
        f"sense_making_routes.py runs sync FalkorDB I/O on the event loop: {bodies}"
    )


def test_graph_io_is_offloaded():
    """Every async body with inline sync FalkorDB I/O is either OFF-LOADED or
    an explicitly declared residual — and a declared residual can only shrink
    by actually converting the body.

    The two CLASSES are reported separately (#4660): graph seams
    (``_get_proj`` / ``_get_registry`` / ``dream_health_check`` / ``.g.query``)
    and SDK construction (``_make_sdk`` / ``_data_sdk``). A merged count would
    say how many sites are wrong but not which of the two regressed.
    """
    inline = _inline_graph_io_bodies()
    construction = _inline_construction_lines()
    graph_inline = _inline_graph_seam_lines()
    declared = (_KNOWN_INLINE_ROUTE_RESIDUAL | _KNOWN_INLINE_HELPER_RESIDUAL
                | _OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION)

    # Class 1 — the graph seams. A member of EITHER off-loaded set may not
    # carry one: the graph off-load is the part those bodies DO have, so a
    # graph-seam hit here is a regression for both sets (#4660).
    still_inline = sorted(
        (_OFFLOADED_ASYNC_BODIES
         | _OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION) & set(graph_inline))
    assert not still_inline, (
        f"{still_inline} are declared OFF-LOADED but still run sync FalkorDB "
        f"GRAPH i/o inline at {[(n, graph_inline[n]) for n in still_inline]} — "
        f"the read/attach off-load regressed (#3718)")

    # Class 2 — SDK construction. Only the fully off-loaded set must be free
    # of it; the construction-residual set is exactly the declared exception.
    construction_regressed = sorted(
        _OFFLOADED_ASYNC_BODIES & set(construction))
    assert not construction_regressed, (
        f"{construction_regressed} are declared fully OFF-LOADED but build an "
        f"SDK on the event loop at "
        f"{[(n, construction[n]) for n in construction_regressed]} — in "
        f"embedded mode `_make_sdk` probes the anchor and may eagerly connect, "
        f"which is blocking FalkorDB socket I/O (#4660). Off-load it (the "
        f"`_graph_offload` / `_data_sdk_offloaded` seam) or move the body to "
        f"`_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION`")

    # The construction-residual set can only shrink by actually off-loading: a
    # name whose body no longer builds an SDK on the loop is stale and must come
    # OUT, the same way the fully-off-loaded set is asserted above.
    stale = sorted(_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION
                   - set(construction))
    assert not stale, (
        f"{stale} are declared as ON-LOOP SDK-construction residual but no "
        f"longer construct an SDK on the loop — remove them from "
        f"`_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION` (and from "
        f"this residual entirely if their graph seams are clean too) (#4660)")

    undeclared = sorted(set(inline) - declared)
    assert not undeclared, (
        f"async body/bodies {[(n, inline[n]) for n in undeclared]} run "
        f"synchronous FalkorDB I/O (a graph seam or an SDK construction) on "
        f"the event loop and are NOT in the declared residual — off-load them "
        f"with `await asyncio.to_thread(...)` (short calls), the dedicated "
        f"pool (long/stallable work) or `_graph_offload` (SDK construction), or "
        f"add them to the residual with a tracking note (#3718, #4660)")


#: #4451 — the data-plane pre-write helpers that must not run on the loop.
#: Mirrors `test_health_ready_nonblocking.py::test_no_new_on_loop_control_plane_helper_calls`:
#: a residual site is allowlisted by (async body, callee), and the allowlist is
#: asserted in BOTH directions so a new on-loop call fails and a stale entry
#: fails.
_DATA_PLANE_HELPER_CALLEES = frozenset({"_data_sdk", "_check_org_limit"})
#: Empty after the #4451 burn-down: every `_data_sdk` call runs inside
#: `_data_sdk_offloaded`'s offload boundary, and every `_check_org_limit` call
#: runs inside `_check_org_limit_off_loop` or a sync helper on a worker.
_ON_LOOP_DATA_PLANE_HELPER_RESIDUAL: frozenset[tuple[str, str]] = frozenset()


def _on_loop_dataplane_helper_calls(
        source: str | None = None) -> set[tuple[str, str]]:
    offenders: set[tuple[str, str]] = set()

    def _scan_body(node: ast.AsyncFunctionDef, on_loop_nested: set[str]) -> None:
        def visit(current: ast.AST) -> None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                    ast.ClassDef)):
                if getattr(current, "name", None) in on_loop_nested:
                    for stmt in current.body:
                        visit(stmt)
                return
            if isinstance(current, ast.Call):
                if _callee_name(current.func) in _OFFLOAD_BOUNDARY_CALLEES:
                    for child in _offload_boundary_eager_children(current):
                        visit(child)
                    return
                name = _callee_name(current.func)
                if name in _DATA_PLANE_HELPER_CALLEES:
                    offenders.add((node.name, name))
            for child in ast.iter_child_nodes(current):
                visit(child)

        for stmt in getattr(node, "body", []):
            visit(stmt)

    tree = ast.parse(HOSTED_API.read_text() if source is None else source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        nested_names = {
            sub.name for sub in ast.walk(node)
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
            and sub is not node
        }
        on_loop_nested = _nested_defs_invoked_on_loop(
            node, nested_names, _OFFLOAD_BOUNDARY_CALLEES)
        _scan_body(node, on_loop_nested)
    return offenders


def test_no_on_loop_dataplane_helper_calls():
    """#4451: on-loop `_data_sdk` / `_check_org_limit` calls fail CI.

    Both callees are synchronous blocking FalkorDB work in embedded mode; the
    async doors must route through `_data_sdk_offloaded` /
    `_check_org_limit_off_loop` (or a worker-owned closure).
    """
    offenders = _on_loop_dataplane_helper_calls()
    new = offenders - _ON_LOOP_DATA_PLANE_HELPER_RESIDUAL
    assert not new, (
        "on-loop data-plane helper call(s) in async body (function, callee): "
        f"{sorted(new)} — route them through _data_sdk_offloaded / "
        "_check_org_limit_off_loop, or declare the site in "
        "_ON_LOOP_DATA_PLANE_HELPER_RESIDUAL with a reason (#4451)")
    assert offenders >= _ON_LOOP_DATA_PLANE_HELPER_RESIDUAL, (
        "a declared on-loop data-plane helper residual no longer exists — "
        "delete its entry (#4451)")


def test_dataplane_inventory_detector_flags_on_loop_and_skips_offload():
    """Self-test: the inventory must see an on-loop call and skip a boundary."""
    src = (
        "async def handler():\n"
        "    _check_org_limit(org, 'points')\n"
        "    await _graph_offload(lambda: _check_org_limit(org, 'points'), op='x')\n"
    )
    assert _on_loop_dataplane_helper_calls(src) == {
        ("handler", "_check_org_limit")}


def test_on_loop_sdk_construction_residual_is_named_head_on():
    """#4660: the class the pin was blind to is now DECLARED, not silent.

    The failure this guards is not "a site exists" — the sites are the tracked
    residual — it is that a future refactor could stop seeing the class
    entirely (empty seam set, boundary swallowing it) and every assertion above
    would go vacuously green.
    """
    assert frozenset({"_make_sdk", "_data_sdk", "_org_sdk",
                      "_org_sdk_for_credential", "_org_sdk_from_name"}
                     ) == _SDK_CONSTRUCTION_SEAMS, (
        "the #4660 construction seam set changed shape — re-derive the "
        "inventory before trusting this pin")
    assert "_graph_offload" in _OFFLOAD_BOUNDARY_CALLEES, (
        "`_graph_offload` is no longer declared an offload boundary — "
        "`_data_sdk_offloaded` will report as an on-loop construction and bury "
        "the real findings (#4660)")
    construction = _inline_construction_lines()
    assert len(construction) >= 30, (
        f"the construction scan now sees only {len(construction)} bodies — it "
        f"is not seeing the surface it claims to guard (#4660)")
    assert set(_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION) <= set(construction), (
        "a declared on-loop SDK-construction body is not flagged by the scan "
        "at all — the declaration has gone vacuous (#4660)")


def test_lane_alias_is_only_ever_bound_to_a_real_offload_seam():
    """#3718: the bare name ``offload`` in the boundary set must stay honest.

    ``offload`` is the switcher's per-MODE lane alias and the only
    non-underscore, non-imported member of ``_OFFLOAD_BOUNDARY_CALLEES``.
    Membership is matched on the call's NAME alone, with no scope, so if any
    future body in ``hosted_api`` binds ``offload`` to something that is NOT an
    offload seam, that body's sync I/O is skipped by both scans for free — a
    silent hole in the guard the alias exists to keep honest. Pin the binding
    sites instead of trusting the reader.
    """
    assert "offload" in _OFFLOAD_BOUNDARY_CALLEES, (
        "the switcher's per-mode lane alias is no longer declared a boundary — "
        "its `_graph_list_for` call now reads as on-loop I/O (#3718)")
    seams = {"_cp_offload", "_graph_offload"}
    assigned: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(HOSTED_API.read_text())):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value:
            targets, value = [node.target], node.value
        else:
            continue
        # Target names, POSITIONALLY: the alias is assigned in a tuple
        # (`offload, chunk_size = _cp_offload, <constant>`), so pairing by
        # index is what tells the seam from the chunk constant beside it.
        if len(targets) == 1 and isinstance(targets[0], (ast.Tuple, ast.List)):
            tgt_names = [e.id if isinstance(e, ast.Name) else None
                         for e in targets[0].elts]
        else:
            tgt_names = [t.id if isinstance(t, ast.Name) else None
                         for t in targets]
        if "offload" not in tgt_names:
            continue
        values = (value.elts if isinstance(value, (ast.Tuple, ast.List))
                  else [value])
        if len(values) != len(tgt_names):
            values = [value] * len(tgt_names)
        for name, v in zip(tgt_names, values, strict=True):
            if name == "offload":
                assigned.append((node.lineno, _callee_name(v)))
    assert assigned, (
        "the `offload` alias is gone from hosted_api — if the lane choice was "
        "rewritten, re-derive this pin rather than deleting it (#3718)")
    bad = [(line, name) for line, name in assigned if name not in seams]
    assert not bad, (
        f"`offload` is bound to something that is not an offload seam at "
        f"{bad!r} — the boundary set matches on the bare name, so that body's "
        f"sync I/O would be skipped by BOTH scans (#3718)")


def test_residual_names_still_exist():
    """A rename or deletion must fail HERE, not silently vacate the pin."""
    tree = ast.parse(HOSTED_API.read_text())
    defined = {n.name for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    declared = (_OFFLOADED_ASYNC_BODIES
                | _OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION
                | _KNOWN_INLINE_ROUTE_RESIDUAL
                | _KNOWN_INLINE_HELPER_RESIDUAL)
    ghosts = sorted(declared - defined)
    assert not ghosts, (
        f"{ghosts} are declared residual but no longer defined in "
        f"hosted_api.py — the residual list has rotted (#3718)")


# ── #4709 leg: the index walk + the onboarding writes ─────────────────────
#
# ``_run_indexing`` stays in ``_KNOWN_INLINE_HELPER_RESIDUAL``, so
# ``test_graph_io_is_offloaded`` cannot see a FIXED leg regress inside it —
# that allowlist is exactly why the walk could sit declared while running on
# the loop (#4709's preamble calls the old pass VACUOUS). The pins below are
# per-CALLEE, so they can.

INDEXER = (Path(__file__).resolve().parent.parent
           / "tortoise" / "indexer" / "github_indexer.py")

#: UNBOUNDED worker seams. A bound (`asyncio.wait_for` around the hand-off)
#: cancels only the AWAIT, never the worker thread (CPython #87185), so on a
#: MUTATING region it abandons a mid-write worker and claims a retryable state
#: it cannot observe (#2863) — the reason #4709 pins its walk and its
#: onboarding writes to one of these.
_UNBOUNDED_OFFLOAD_SEAMS = frozenset({
    "to_thread", "_run_off_loop", "_run_index_off_loop"})


def _offload_boundaries(node, callable_name: str) -> list[str]:
    """Names of offload boundaries carrying `callable_name` as a CALLABLE arg.

    Scanned at any position, so ``to_thread`` (callable at 0) and
    ``run_in_executor`` (callable at 1) both match.
    """
    out: list[str] = []
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        boundary = _callee_name(call.func)
        if boundary not in _OFFLOAD_BOUNDARY_CALLEES:
            continue
        for arg in call.args:
            if isinstance(arg, (ast.Name, ast.Attribute)) \
                    and _callee_name(arg) == callable_name:
                out.append(boundary)
    return out


def _boundary_calls_for(node, callable_name: str) -> list[ast.Call]:
    """The offload-boundary CALL nodes that carry `callable_name`."""
    return [
        call for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and _callee_name(call.func) in _OFFLOAD_BOUNDARY_CALLEES
        and any(isinstance(a, (ast.Name, ast.Attribute))
                and _callee_name(a) == callable_name for a in call.args)
    ]


def _carries_index_state_updates(call: ast.Call) -> bool:
    """True for a hand-off passing ``**_index_state_updates(...)`` (#4709).

    That ``**`` expansion is what identifies the CURSOR persist (the single
    ``_update_onboarding_state`` hand-off inside the walk try's ``finally``,
    shared by the `completed`, `failed` and `BaseException` exits). The other
    ``_update_onboarding_state`` hand-off passes the legacy-backfill MARKER
    instead, so it must not be allowed to satisfy the ordering assertion: it
    always precedes the status write, making a "some write is before
    `completed`" check true by construction.
    """
    return any(
        k.arg is None and isinstance(k.value, ast.Call)
        and _callee_name(k.value.func) == "_index_state_updates"
        for k in call.keywords)


#: Timeout wrappers that BOUND a seam. Membership in
#: ``_UNBOUNDED_OFFLOAD_SEAMS`` is by CALLEE NAME only, so
#: ``asyncio.wait_for(_run_off_loop(...), timeout=...)`` reads as the unbounded
#: seam. That is the exact shape the recorded NO-BOUND decision forbids, so the
#: pins check the seam's ANCESTORS too. ``asyncio.timeout`` is an async context
#: manager, so its real shape is ``async with asyncio.timeout(N): await seam`` —
#: the seam is in the ``with`` BODY, never in the call's arguments — and both
#: shapes are detected by ``_bound_wrapper_around`` below (#4709 review P3).
_BOUND_WRAPPER_CALLEES = frozenset({"wait_for", "timeout"})


def _bound_wrapper_around(call: ast.Call, node: ast.AST) -> str | None:
    """The timeout-wrapper callee enclosing ``call``, if any.

    Walks the PARENT chain (AST has no parent pointers) and reports either
    shape a bound can take:

    * a CALL wrapper whose arguments contain ``call`` —
      ``asyncio.wait_for(seam, timeout=...)``; and
    * a ``with``/``async with`` whose context expression is a bound callee and
      whose BODY contains ``call`` — ``async with asyncio.timeout(N): await
      seam`` (``asyncio.timeout`` is a context manager, so the seam is never an
      argument of its call and callee-name membership alone cannot see it).

    A wrapper in the same expression that does NOT enclose the call (e.g. a
    bound on some other await) is ignored.
    """
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(node):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    current: ast.AST = call
    while current in parents:
        parent = parents[current]
        if isinstance(parent, ast.Call) \
                and _callee_name(parent.func) in _BOUND_WRAPPER_CALLEES:
            args = [*parent.args, *(k.value for k in parent.keywords)]
            if any(current in ast.walk(a) for a in args):
                return _callee_name(parent.func)
        if isinstance(parent, (ast.With, ast.AsyncWith)) \
                and any(current in ast.walk(stmt) for stmt in parent.body):
            for item in parent.items:
                if isinstance(item.context_expr, ast.Call) \
                        and _callee_name(item.context_expr.func) \
                        in _BOUND_WRAPPER_CALLEES:
                    return _callee_name(item.context_expr.func)
        current = parent
    return None


def test_bound_wrapper_detects_both_timeout_shapes():
    """#4709 review P3: the NO-BOUND pin must see BOTH bound shapes.

    ``asyncio.wait_for(seam, timeout=...)`` puts the seam in the wrapper's
    ARGUMENTS; ``async with asyncio.timeout(N): await seam`` puts it in the
    ``with`` BODY. The pins' failure text names both, so both must be
    detectable — the pre-fix helper matched only the argument shape and left
    the context-manager spelling (``asyncio.timeout``, the modern one) green
    over a real bound (#2863/CPython #87185).
    """
    module = ast.parse(
        "async def f(seam):\n"
        "    await asyncio.wait_for(seam(), timeout=30)\n"
        "    async with asyncio.timeout(30):\n"
        "        await seam()\n"
        "    await seam()\n"
    )
    func = module.body[0]
    seam_calls = [
        c for c in ast.walk(func)
        if isinstance(c, ast.Call) and _callee_name(c.func) == "seam"]
    assert len(seam_calls) == 3, seam_calls
    assert {
        _bound_wrapper_around(c, func) for c in seam_calls
    } == {"wait_for", "timeout", None}, (
        "the `asyncio.wait_for(seam, ...)` ARGUMENT shape and the `async with "
        "asyncio.timeout(...): await seam` BODY shape must both be detected, "
        "and an unbound `await seam()` must still report None — pre-fix the "
        "`timeout` shape returned None, so the NO-BOUND pin stayed green "
        "over a real bound (#4709 review P3)")


def test_run_indexing_residual_is_named_head_on():
    """#4709: the walk AND the onboarding writes are off the loop, on a
    NO-BOUND seam; whatever is still inline is pinned by name.

    ``_run_indexing`` is a declared residual body, so the inventory scan is
    blind to a fixed leg regressing inside it. This pin is not.
    """
    node = _async_body_named("_run_indexing")

    # (1) the onboarding writes: OFF the loop, NOT behind a bound, and the
    # cursor persist ordered BEFORE the terminal (`completed`/`failed`) status.
    assert _inline_calls_to(
        node, frozenset({"_update_onboarding_state"})) == [], (
        "#4709 regressed: `_run_indexing` writes onboarding state INLINE — a "
        "mutating jsonb compare-and-set on the event loop (the leg #4625 "
        "measured); off-load it on the index job's own pool "
        "(`_run_off_loop(_INDEX_EXECUTOR, ...)`)")
    write_seams = _offload_boundaries(node, "_update_onboarding_state")
    assert len(write_seams) == 2, (
        f"#4709: expected TWO `_update_onboarding_state` hand-offs (the "
        f"legacy-backfill marker; the single cursor persist shared by the "
        f"`completed` and `failed` exits), found {len(write_seams)}")
    assert all(s in _UNBOUNDED_OFFLOAD_SEAMS for s in write_seams), (
        f"#4709: an onboarding write rides a BOUNDED seam {write_seams} — a "
        f"bound cancels only the await, never the worker (CPython #87185), so "
        f"it abandons a worker MID-WRITE (#2863); the recorded decision is "
        f"NO BOUND")
    # `_UNBOUNDED_OFFLOAD_SEAMS` matches by CALLEE NAME, so a bound wrapped
    # AROUND the seam (`asyncio.wait_for(_run_off_loop(...), timeout=...)`)
    # reads as the unbounded seam and passes the check above. Check the
    # seam's ANCESTORS too, or the NO-BOUND decision it claims is unenforced.
    for _write_call in _boundary_calls_for(node, "_update_onboarding_state"):
        _wrapper = _bound_wrapper_around(_write_call, node)
        assert _wrapper is None, (
            f"#4709: an onboarding write is wrapped in `{_wrapper}` — the "
            f"recorded decision is NO BOUND (a bound cancels only the AWAIT, "
            f"never the worker — CPython #87185 — so it abandons a worker "
            f"MID-WRITE, #2863)")

    # #4709 ordering guarantee: the single cursor persist must run BEFORE the
    # terminal status write, for `completed` AND `failed`. Persisting only in
    # the `finally` meant the status was visible to a poller before the cursor
    # was durable — masked while the write ran on the loop (it blocked the
    # poller's GET), a real window once the write is off the loop. A client
    # reading state on a terminal status (the dashboard, and
    # `test_github_index_lifecycle.py`) then sees the PREVIOUS cursor and
    # re-walks the whole backlog.
    completed_lines = [
        c.lineno for c in ast.walk(node)
        if isinstance(c, ast.Call) and _callee_name(c.func) == "_job"
        and any(k.arg == "status" and getattr(k.value, "value", None)
                == "completed" for k in c.keywords)
    ]
    assert len(completed_lines) == 1, (
        f"#4709: expected ONE `_job(status='completed', ...)` write, found "
        f"{len(completed_lines)}")
    # `_echo=False` is part of the off-load, not a style choice: the return is
    # DISCARDED here, and the echo's registry probes are the expensive half of
    # the same loop-blocking leg (#4625).
    write_calls = _boundary_calls_for(node, "_update_onboarding_state")
    assert write_calls and all(
        any(k.arg == "_echo" and getattr(k.value, "value", None) is False
            for k in call.keywords) for call in write_calls), (
        "#4709: an off-loaded onboarding write does not pass `_echo=False` — "
        "the return is discarded, and the echo is "
        "`_get_onboarding_projection`'s blocking registry read (#4625)")
    # #4709 ordering guarantee, pinned on the NAMED calls. It must NOT be
    # satisfiable by the other hand-off: the legacy-backfill marker always
    # precedes the status write, so a "SOME write is before the status" check
    # is true by construction and cannot fail for the regression it names.
    # There is exactly ONE `**_index_state_updates(...)` persist — the cursor
    # one — and it must precede BOTH terminal status writes.
    state_persist_calls = [
        c for c in write_calls if _carries_index_state_updates(c)]
    assert len(state_persist_calls) == 1, (
        f"#4709: expected ONE `_update_onboarding_state(..., "
        f"**_index_state_updates(...))` persist shared by BOTH terminal "
        f"exits, found {len(state_persist_calls)} — a second site means the "
        f"persist was duplicated (or re-split across the `finally`), so the "
        f"completion/failed paths can diverge again")
    persist_line = state_persist_calls[0].lineno
    failed_lines = [
        c.lineno for c in ast.walk(node)
        if isinstance(c, ast.Call) and _callee_name(c.func) == "_job"
        and any(k.arg == "status" and getattr(k.value, "value", None)
                == "failed" for k in c.keywords)
    ]
    assert failed_lines, (
        "#4709: no `_job(status='failed', ...)` write found — the failure "
        "arms regressed or moved somewhere the ordering pin cannot see")
    assert persist_line < completed_lines[0], (
        "#4709 ordering regressed: the CURSOR persist "
        "(`_update_onboarding_state(..., **_index_state_updates(...))`) does "
        "NOT run BEFORE `_job(status='completed', ...)` — the job reports "
        "`completed` while the cursor is still only in the tail, so a "
        "client that reads state on `completed` sees the previous cursor and "
        "re-walks the whole backlog")
    assert persist_line < max(failed_lines), (
        "#4709 ordering regressed: the CURSOR persist runs AFTER the tail "
        "`_job(status='failed', ...)` write — the failure path reports "
        "`failed` before the now-off-loop persist lands, so a poller that "
        "reads state on `failed` (test_midwalk_fetch_error_stamps_indexed_at) "
        "observes the PREVIOUS cursor and re-walks the whole backlog; "
        "pre-#4709 this window was masked because the persist ran ON the loop")

    # (2) what stays on the loop is pinned as an EXACT count so no site can
    # appear or leave unnoticed. Most are the tortoise#7500 constraint (the SDK
    # construction, the attach handed to `backfill_legacy_closed`, the relink
    # pass); `backfill_legacy_closed`'s OWN one-time scan is a declared
    # residual rather than a #7500 site — it can be off-loaded (same `proj`
    # handle) and is only left inline because the
    # `github_legacy_backfill_done` marker bounds it to one run per org.
    # Off-loading or re-siting any of these fails here: update the pin WITH the
    # residual AND the docstring in `hosted_api._run_indexing`.
    inline = _inline_calls_to(node, frozenset({
        "_make_sdk", "_data_sdk", "_org_sdk_from_name", "_get_proj",
        "_relink_sessions_after_index", "backfill_legacy_closed",
    }))
    assert inline.count("_org_sdk_from_name") == 1, (
        f"#4709/#10180: `_run_indexing` has "
        f"{inline.count('_org_sdk_from_name')} on-loop SDK construction(s); "
        "there must be exactly ONE, and it must be CONSTRUCTED here — the "
        "documented tortoise#7500 residual. The #10180 default-graph NAME "
        "read may (and does) run in a worker via `_cp_offload`, but the "
        "construction may not: in a pooled worker `_make_sdk` resolves the "
        "per-test store from a stale pool-thread stem and the job writes "
        "where the test's reader never looks (#7500). A count of 0 means the "
        "construction was off-loaded; 2 means a second site appeared")
    assert inline.count("_make_sdk") == 0, (
        "#4709/#10180: `_run_indexing` builds its SDK inline again — go "
        "through `_org_sdk_from_name` so the default-graph decision and the "
        "#7500 construction constraint stay in ONE place")
    assert inline.count("_data_sdk") == 0, (
        "#4709: `_run_indexing` must not build its SDK through `_data_sdk` — "
        "that is the ROUTE tenancy resolver, not the job's construction seam")
    assert inline.count("_get_proj") == 1, (
        f"#4709: `_run_indexing` has {inline.count('_get_proj')} inline graph "
        "attach(es); the single one is the `backfill_legacy_closed` attach — "
        "the tortoise#7500 residual. The WALK's attach happens inside "
        "`index_repo`; a second attach here means the walk came back")
    assert inline.count("_relink_sessions_after_index") == 1, (
        "#4709: the completion relink pass is still a declared inline "
        "residual (it builds its own SDK — same #7500 constraint); if it was "
        "off-loaded, record that here")
    assert inline.count("backfill_legacy_closed") == 1, (
        f"#4709: `_run_indexing` has {inline.count('backfill_legacy_closed')} "
        "inline `backfill_legacy_closed` scan(s); the single one is a declared "
        "on-loop residual (two full-:Event reads plus a journaled mint per row, "
        "`indexer/github_indexer.py`), bounded to ONE run per org by the "
        "`github_legacy_backfill_done` marker. It is NOT a #7500 site — it "
        "takes the `proj` handle, so it CAN move to the index pool; if it was "
        "off-loaded (or a second site appeared), record that here and in the "
        "`hosted_api._run_indexing` docstring")


def test_index_repo_projection_walk_is_offloaded():
    """#4709: `index_repo` hands its synchronous projection walk to ONE
    unbounded worker seam, and the per-item loop is not in the async body.

    The walk is the dominant graph work #4709 was opened for; it lives one
    module down, where the hosted AST scan cannot see it — hence this pin.
    """
    tree = ast.parse(INDEXER.read_text())
    index_repo = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "index_repo")
    walk = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef)
                 and not isinstance(n, ast.AsyncFunctionDef)
                 and n.name == "_project_items"), None)
    assert walk is not None, (
        "#4709: the walk's sync half (`_project_items`) is missing or is an "
        "`async def` — handing an async def to a worker seam returns an "
        "un-awaited coroutine, so the walk would silently never run")

    assert _offload_boundaries(
        index_repo, "_project_items") == ["_run_index_off_loop"], (
        "#4709 regressed: `_project_items` is not handed to the index job's "
        "own UNBOUNDED pool (`_run_index_off_loop`) — the projection walk runs "
        "on the event loop (the 600-item fixture cannot complete inside the "
        "10 s transport bound), rides a BOUNDED seam that would abandon a "
        "mid-write worker (#2863), or is back on the SHARED default executor "
        "(`asyncio.to_thread`), where it starves the pool's other tenants")
    walk_calls = _boundary_calls_for(index_repo, "_project_items")
    assert walk_calls, (
        "#4709: no offload boundary carries `_project_items` — the bound "
        "check below would be vacuous")
    for _walk_call in walk_calls:
        _wrapper = _bound_wrapper_around(_walk_call, index_repo)
        assert _wrapper is None, (
            f"#4709: the projection walk is wrapped in `{_wrapper}` — "
            f"`_UNBOUNDED_OFFLOAD_SEAMS` matches by CALLEE NAME, so a bound "
            f"around the seam is invisible to it; the recorded decision is "
            f"NO BOUND (#2863/CPython #87185)")
    assert _inline_calls_to(index_repo, frozenset({"_project_items"})) == [], (
        "#4709: `_project_items` is also INVOKED inline in `index_repo` — the "
        "walk would run twice, once on the loop")
    assert _inline_calls_to(
        index_repo, frozenset({"_project_issue", "_project_pr"})) == [], (
        "#4709 regressed: the per-item projection loop is back in the ASYNC "
        "body of `index_repo` — it must live in the sync `_project_items`")
    # #7951 P2-a / #4709: the journal registration read (`EventLog.read_all()`
    # over the WHOLE, unbounded journal) used to run inline on the loop just
    # above the hand-off. It feeds the walk's entity door, so it rides the
    # SAME worker hand-off — pinned both ways (absent from the async body,
    # present in the sync walk) so a re-siting is visible.
    assert _inline_calls_to(
        index_repo, frozenset({"_journal_registered_entities"})) == [], (
        "#4709 regressed: `index_repo` reads the whole journal "
        "(`_journal_registered_entities` -> `EventLog.read_all()`, O(file)) "
        "INLINE on the event loop — it must ride the walk hand-off as the "
        "first statement of the sync `_project_items`")
    assert _inline_calls_to(
        walk, frozenset({"_journal_registered_entities"})) == [
            "_journal_registered_entities"], (
        "#4709: the sync walk no longer reads the journal registrations — the "
        "entity door's pre-fix-binary backfill (#7951 P2-a) would silently "
        "degrade, or the read moved somewhere neither scan can see")
    in_walk = _inline_calls_to(
        walk, frozenset({"_project_issue", "_project_pr"}))
    assert sorted(set(in_walk)) == ["_project_issue", "_project_pr"], (
        f"#4709: the sync walk does not carry the projection calls "
        f"({sorted(set(in_walk))}) — this pin would be vacuous")


# ── #4625 leg 62: the capture read leg, narrowed out of the residual ────────
#
# ``_capture_session_impl`` is a declared residual BODY
# (``_KNOWN_INLINE_HELPER_RESIDUAL``), so ``test_graph_io_is_offloaded`` cannot
# see a FIXED leg regress inside it — that allowlist is exactly why the capture
# read legs could regrow with this guard green (#4625 work order §3). The pins
# below are per-CALLEE, so they can. Leg 12 (the control-plane/onboarding
# helper) is pinned the same way in ``test_health_ready_nonblocking.py``.


def _async_body_named(name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse(HOSTED_API.read_text())
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def _inline_calls_to(node: ast.AsyncFunctionDef,
                     names: frozenset[str]) -> list[str]:
    """Callee names from ``names`` called in ``node`` NOT behind an offload.

    Same boundary semantics as ``_has_inline_graph_io``: a nested def handed to
    an offload boundary as a callable reference runs in the worker and is
    skipped; a nested def INVOKED on the loop is scanned.
    """
    nested_names = {
        sub.name for sub in ast.walk(node)
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
        and sub is not node
    }
    on_loop_nested = _nested_defs_invoked_on_loop(
        node, nested_names, _OFFLOAD_BOUNDARY_CALLEES)
    found: list[str] = []

    def visit(current: ast.AST) -> None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                ast.ClassDef)):
            if getattr(current, "name", None) in on_loop_nested:
                for stmt in current.body:
                    visit(stmt)
            return
        if isinstance(current, ast.Call):
            if _callee_name(current.func) in _OFFLOAD_BOUNDARY_CALLEES:
                for child in _offload_boundary_eager_children(current):
                    visit(child)
                return
            name = _callee_name(current.func)
            if name in names:
                found.append(name)
        for child in ast.iter_child_nodes(current):
            visit(child)

    for stmt in getattr(node, "body", []):
        visit(stmt)
    return found


def test_capture_session_leg62_probe_is_offloaded():
    """#4625 leg 62: the capture's graph attach must not run inline.

    * ``_get_proj`` — the projection attach must be gone from the loop (it now
      rides the off-loop wrapper);
    * ``_capture_session_probe_off_loop`` must be the one caller doing it;
    * the wrapper's OWN SDK open must ride ``_data_sdk_offloaded`` (review F2:
      reverting it to ``_data_sdk`` used to leave every test green — the
      behavioural probe records only ``_get_proj``, and this pin scanned only
      ``_capture_session_impl``);
    * ZERO inline ``_data_sdk``: the leg-72 (``count_org_usage``) site was the
      last one, declared a residual because the required #4282 collision
      pre-flight returned COLLISION. It now reuses the SDK leg 62 already
      opened off-loop and rides ``_graph_offload``, so the residual is closed
      and this pin tightened from ``== 1`` to ``== 0`` — reverting that leg
      re-reds HERE as well as in the behavioural case
      (``test_capture_loop_responsiveness.py::
      test_capture_points_estimate_reads_off_the_event_loop``).
    """
    node = _async_body_named("_capture_session_impl")
    callees = _inline_calls_to(node, frozenset({
        "_data_sdk", "_get_proj", "_capture_session_probe_off_loop",
    }))
    assert callees.count("_capture_session_probe_off_loop") == 1, (
        "#4625 leg 62: `_capture_session_impl` must open the SDK/projection "
        "through `_capture_session_probe_off_loop`"
    )
    assert callees.count("_get_proj") == 0, (
        "#4625 leg 62 regressed: `_capture_session_impl` attaches the "
        "projection inline — it must ride the off-loop wrapper"
    )
    assert callees.count("_data_sdk") == 0, (
        "#4625: `_capture_session_impl` has "
        f"{callees.count('_data_sdk')} inline `_data_sdk` call(s); leg 62 must "
        "use `_data_sdk_offloaded` and leg 72 must reuse the SDK that opened, "
        "not re-resolve tenancy on the loop (the leg-72 residual is closed)"
    )

    probe = _async_body_named("_capture_session_probe_off_loop")
    probe_callees = _inline_calls_to(
        probe, frozenset({"_data_sdk", "_data_sdk_offloaded"}))
    assert probe_callees.count("_data_sdk_offloaded") == 1, (
        "#4625 leg 62: `_capture_session_probe_off_loop` must open the SDK "
        "through `_data_sdk_offloaded` — its tenancy resolver (``_make_sdk`` "
        "+ the ownership query) blocks the loop otherwise"
    )
    assert probe_callees.count("_data_sdk") == 0, (
        "#4625 leg 62 regressed: `_capture_session_probe_off_loop` opens the "
        "SDK inline with `_data_sdk` instead of the off-loop twin"
    )


def test_capture_session_probe_attaches_off_the_loop(monkeypatch):
    """#4625 leg 62: the wrapper's attach runs off the event loop.

    The direct mechanism check — ``_get_proj``'s own view of the loop (a worker
    thread has no running loop). Every ``_get_proj`` in this flow must be
    off-loop: the SDK-open hand-off AND the probe hand-off. Reverting either
    puts one back on ``MainThread`` and fails here.
    """
    import tortoise.hosted_api as ha_mod

    seen: list[str] = []
    real_get_proj = TortoiseSDK._get_proj

    def _probe(sdk_self, *args, **kwargs):
        seen.append(threading.current_thread().name)
        return real_get_proj(sdk_self, *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_get_proj", _probe)

    sdk, _proj, row = asyncio.run(
        ha_mod._capture_session_probe_off_loop(
            {"org_id": TEST_ORG_ID}, "read-loop-4625-session"))
    try:
        assert seen, (
            "the projection attach was never reached — this run proves nothing "
            "(#4625 leg 62)"
        )
        assert all(name != "MainThread" for name in seen), (
            f"the capture probe attached the projection on the event loop: "
            f"{seen} — one slow attach freezes every concurrent request "
            f"(#4625 leg 62)"
        )
        assert row is not None
    finally:
        sdk.close()


# ── #10602: the read path must not queue on the SHARED default executor ─────
#
# The measured defect (comment 6582118507 on #10602): the app answered a search
# in 3.7–14.6 s while a DIRECT_STORE query on the same graph, same second,
# answered in 41–80 ms — and a single-id point read moved with it. The store was
# never the queue: the request was WAITING FOR A WORKER SLOT. `asyncio.to_thread`
# submits to the loop's SHARED default executor (`min(32, cpu+4)` — 6 on prod's
# 2 vCPU), where the module's ~180 other `to_thread` sites run, and its wait is
# UNBOUNDED, so a read whose round trip is 40 ms can still be answered 14 s late
# or not at all.
#
# #3060 gave long/stallable work dedicated pools (`_CAPTURE_EXECUTOR`,
# `_DREAM_EXECUTOR`, …) and #3498/#3773 gave the graph helpers one
# (`CONTROL_PLANE_GRAPH_*`), but the READ PATH's own round trip kept riding the
# shared pool. These tests are the executable claim that it no longer does —
# for the handlers in `_READ_LANE_CASES`. The test fixture bypasses auth.

#: How long a read must answer INSIDE while every default-executor slot is
#: occupied. Every case has this deadline while the blockers hold their slots.
READ_ANSWER_BOUND_S = 3.0
#: How long the blockers hold their slots (released explicitly; this is the
#: backstop that keeps a leaked blocker from hanging the suite).
DEFAULT_EXECUTOR_STALL_S = 30.0

# The additional requests only need the shared-executor occupancy driver.
_PROJECT_GRAPH = "g_one"
_PROJECT_SESSION = "read-loop-project-session"

_BOUNDED_READ_CASES = [
    *_READ_CASES,
    ("project-sessions-list", "list_sessions",
     lambda: {"method": "GET", "url": "/v1/sessions",
              "headers": {"X-Tortoise-Write-Graph": _PROJECT_GRAPH}}),
    ("project-session-get", "get_session_detail",
     lambda: {"method": "GET", "url": f"/v1/sessions/{_PROJECT_SESSION}",
              "headers": {"X-Tortoise-Write-Graph": _PROJECT_GRAPH}}),
    ("events", "events_poll", lambda: {"method": "GET", "url": "/v1/events"}),
    ("subscriptions", "list_context_subscriptions",
     lambda: {"method": "GET", "url": "/v1/context/subscriptions"}),
    ("deliveries", "list_context_deliveries",
     lambda: {"method": "GET",
              "url": f"/v1/context/subscriptions/{_READ_LANE_SUBSCRIPTION}/deliveries"}),
    ("trash", "list_trash",
     lambda: {"method": "GET", "url": f"/v1/graphs/trash?org_id={TEST_ORG_ID}"}),
    ("trash-points", "trash_graph_points",
     lambda: {"method": "GET",
              "url": f"/v1/graphs/trash/{_READ_LANE_TRASH_GRAPH}/points?org_id={TEST_ORG_ID}"}),
    ("export-org", "export_org",
     lambda: {"method": "GET", "url": f"/v1/organizations/{TEST_ORG_ID}/export"}),
    ("export-org-portable", "export_org",
     lambda: {"method": "GET", "url": f"/v1/organizations/{TEST_ORG_ID}/export?format=jsonld"}),
]

_READ_LANE_CASES = frozenset({
    "points-list", "point-get", "search", "topic-summary", "team",
    "sessions-list", "session-get", "session-context", "issue-insight",
    "events", "subscriptions", "deliveries", "trash", "trash-points",
    "export-org", "export-org-portable", "project-sessions-list", "project-session-get",
})


@pytest.fixture
def bounded_read_surface(client, monkeypatch, force_sparse_tfidf):
    import tortoise.hosted_api as ha

    _seed_read_surface()

    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
    try:
        sdk._get_proj().g.query(
            "CREATE (:ContextSubscription {sub_id:$id, url:'https://example.com'})",
            params={"id": _READ_LANE_SUBSCRIPTION},
        )
        sdk._get_proj().g.query(
            "MATCH (s:Session {id:$id}) SET s.actor_user_id = 'read-loop-actor'",
            params={"id": _SEEDED_SESSION},
        )
    finally:
        sdk.close()

    project_namespace = f"org_{TEST_ORG_ID}_{_PROJECT_GRAPH}"
    registry = ha._make_sdk(namespace="registry")
    project = ha._make_sdk(graph_name=project_namespace)
    try:
        registry._get_registry().query(
            "CREATE (:Graph {id:$id, org_id:$org, namespace:$namespace, "
            "name:'Read test project', kind:'custom', status:'active'})",
            params={"id": _PROJECT_GRAPH, "org": TEST_ORG_ID,
                    "namespace": project_namespace},
        )
        project._get_proj().g.query(
            "CREATE (:Session {id:$id, created_at:'2026-01-01T00:00:00Z', turn_count:0})",
            params={"id": _PROJECT_SESSION},
        )
    finally:
        project.close()
        registry.close()

    async def owner():
        from datetime import UTC, datetime
        return {"user_id": "read-loop-owner",
                "auth_time": datetime.now(UTC).isoformat()}

    async def authorized(*args, **kwargs):
        pass

    async def deleted_graph(org_id, graph_id):
        assert (org_id, graph_id) == (TEST_ORG_ID, _READ_LANE_TRASH_GRAPH)
        return {"name": "Trashed graph", "status": "deleted"}

    monkeypatch.setitem(ha.app.dependency_overrides, ha.get_current_user, owner)
    monkeypatch.setattr(ha, "_require_owner", authorized)
    monkeypatch.setattr(ha, "_require_owner_admin_session", authorized)
    real_graph_row_probe = ha._graph_row_probe
    monkeypatch.setattr(ha, "_graph_row_probe", deleted_graph)
    monkeypatch.setenv("TORTOISE_BACKUP_STORAGE", "memory")
    storage = ha.MemoryStorage()
    monkeypatch.setattr(ha, "_MEMORY_BACKUP_STORE", storage)
    storage.upload(
        f"backups/{TEST_ORG_ID}/{_READ_LANE_TRASH_GRAPH}/run/manifest.json",
        b'{"backup_id":"run","node_count":1}',
    )
    return real_graph_row_probe


def _default_executor_width() -> int:
    """The width CPython gives ``loop.run_in_executor(None, …)``.

    ``concurrent.futures`` sizes the default executor at ``min(32, cpu + 4)`` —
    the very ``min(32, cpu+4) — 6 on prod's 2 vCPU`` the #3060 note derives.
    Computed, never hardcoded: the test must occupy EVERY slot to be
    deterministic, and on a 2-vCPU box that is 6, not 32.
    """
    return min(32, (os.cpu_count() or 1) + 4)


def _stall_the_default_executor(loop, width: int):
    """Occupy EVERY default-executor slot with one blocked callable.

    Returns ``(blockers, occupied, release)``: ``blockers`` are the concurrent
    futures, ``occupied`` is a ``threading.Event`` the LAST blocker sets once all
    ``width`` slots are provably running, and ``release`` unblocks them.

    Occupancy is proven by the workers themselves (each increments under a lock
    and the last one sets the event) rather than by sleeping: a test that merely
    QUEUED the blockers would pass on the defect, because the read's own
    submission could be dequeued ahead of them.
    """
    release = threading.Event()
    occupied = threading.Event()
    lock = threading.Lock()
    state = {"running": 0}

    def _block() -> None:
        with lock:
            state["running"] += 1
            if state["running"] >= width:
                occupied.set()
        release.wait(DEFAULT_EXECUTOR_STALL_S)

    blockers = [loop.run_in_executor(None, _block) for _ in range(width)]
    return blockers, occupied, release


_BULK_READ_OPERATIONS = {
    "export_org.snapshot": "export-read",
    "export_org.portable": "export-read",
    "export_org.audit": "export-read",
    "trash_graph_points.list": "artifact-read",
    "trash_graph_points.legacy_index": "artifact-read",
    "trash_graph_points.purge_ghosts": "artifact-read",
    "trash_graph_points.manifest": "artifact-read",
}
_EXPECTED_BULK_SUBMISSIONS = {
    "export-org": {"export_org.snapshot", "export_org.audit"},
    "export-org-portable": {"export_org.portable", "export_org.audit"},
    "trash-points": {op for op, pool in _BULK_READ_OPERATIONS.items()
                     if pool == "artifact-read"},
}


def test_a_read_lane_refusal_keeps_its_503_on_the_read_routes(
    bounded_read_surface, monkeypatch,
):
    """Inject a refusal at each submission reached by the seeded requests."""
    import tortoise.hosted_api as ha

    real_call = ha.run_control_plane_call
    submissions = set()
    refuse_op = None

    async def _call(fn, *, op, pool="auth", **kwargs):
        if pool in {"read", "artifact-read", "export-read"}:
            submissions.add((op, pool))
            if op == refuse_op:
                raise ha.ControlPlaneOffloadError("test capacity refusal", refused=True)
        return await real_call(fn, op=op, pool=pool, **kwargs)

    monkeypatch.setattr(ha, "run_control_plane_call", _call)

    async def _run():
        nonlocal refuse_op
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            for label, _, request_kwargs in _BOUNDED_READ_CASES:
                if label not in _READ_LANE_CASES:
                    continue
                refuse_op = None
                submissions.clear()
                request = request_kwargs()
                baseline = await ac.request(**request)
                assert baseline.status_code == 200, (label, baseline.text)
                assert submissions, label
                expected_bulk = _EXPECTED_BULK_SUBMISSIONS.get(label, set())
                assert {op for op, _ in submissions if op in _BULK_READ_OPERATIONS} == expected_bulk
                for refuse_op, pool in sorted(submissions):
                    assert pool == _BULK_READ_OPERATIONS.get(refuse_op, "read"), (refuse_op, pool)
                    response = await ac.request(**request)
                    assert response.status_code == 503, (
                        label, refuse_op, response.status_code, response.text)
                    expected = ("backup_storage_unavailable" if label == "trash-points"
                                else "graph_unavailable")
                    assert response.json()["detail"]["error_code"] == expected
                    assert response.headers["Retry-After"] == str(
                        ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)

            # The default fixture serves turns from FalkorDB. Force the record
            # branch and refuse it before opening a PostgreSQL connection.
            monkeypatch.setattr(
                ha, "_record_tenant_for_read", lambda org: (TEST_ORG_ID, "record-graph"))
            submissions.clear()
            refuse_op = "get_session_detail.record_turns"
            response = await ac.get(f"/v1/sessions/{_SEEDED_SESSION}")
            assert (refuse_op, "read") in submissions, submissions
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["error_code"] == "record_unavailable"
            assert response.headers["Retry-After"] == str(
                ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)

    asyncio.run(_run())


@contextmanager
def _occupy_workers(pool):
    occupied = threading.Barrier(pool.workers + 1)
    release = threading.Event()

    def occupy():
        occupied.wait(timeout=10)
        # The owning context releases every worker even if the request fails.
        release.wait()

    blockers = [pool.submit(occupy) for _ in range(pool.workers)]
    try:
        occupied.wait(timeout=10)
        yield
    finally:
        release.set()
        for blocker in blockers:
            blocker.result(timeout=5)
        assert pool.drain(timeout=5)


@pytest.mark.parametrize(("label", "op"), [
    ("export-org", "export_org.snapshot"),
    ("export-org-portable", "export_org.portable"),
    ("trash-points", "trash_graph_points.list"),
])
def test_bulk_pool_refusal_keeps_interactive_reads_available(
    bounded_read_surface, monkeypatch, label, op,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring

    expected_pool = _BULK_READ_OPERATIONS[op]
    calls = []
    ran = threading.Event()
    real_call = ha.run_control_plane_call

    async def record(fn, *, op: str, pool="auth", **kwargs):
        if op in _EXPECTED_BULK_SUBMISSIONS[label]:
            calls.append((op, pool))
            original = fn

            def fn():
                ran.set()
                return original()
        return await real_call(fn, op=op, pool=pool, **kwargs)

    monkeypatch.setattr(ha, "run_control_plane_call", record)
    request = next(make() for name, _, make in _BOUNDED_READ_CASES if name == label)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ha.app),
                                     base_url="http://test") as ac:
            response = await asyncio.wait_for(ac.request(**request), timeout=5)
            assert calls == [(op, expected_pool)]
            assert response.status_code == 503, response.text
            assert response.headers["Retry-After"] == str(
                ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
            interactive = await asyncio.wait_for(ac.get("/v1/points"), timeout=5)
            assert interactive.status_code == 200, interactive.text

    with _occupy_workers(monitoring.control_plane_worker(expected_pool)):
        asyncio.run(exercise())
    assert not ran.is_set()


def test_supabase_trash_inspection_does_not_open_a_registry_sdk(
    bounded_read_surface, monkeypatch,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring
    from tortoise import supabase_control as sb

    queried = threading.Event()

    def query(table, *, select, filters):
        assert table == "graphs"
        assert ("id", "eq", _READ_LANE_TRASH_GRAPH) in filters
        assert ("org_id", "eq", TEST_ORG_ID) in filters
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        queried.set()
        return [{"name": "Trashed graph", "status": "deleted"}]

    real_make_sdk = ha._make_sdk

    def unexpected_sdk(*args, **kwargs):
        if _is_background_sdk_thread():
            return real_make_sdk(*args, **kwargs)
        pytest.fail("Supabase trash inspection opened a registry SDK")

    async def org_node(org_id):
        return {"id": org_id}

    monkeypatch.setattr(ha, "_graph_row_probe", bounded_read_surface)
    monkeypatch.setattr(ha, "_org_node", org_node)
    monkeypatch.setattr(ha, "_make_sdk", unexpected_sdk)
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", lambda: SimpleNamespace(query=query))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ha.app),
                                     base_url="http://test") as ac:
            response = await asyncio.wait_for(ac.get(
                f"/v1/graphs/trash/{_READ_LANE_TRASH_GRAPH}/points",
                params={"org_id": TEST_ORG_ID}), timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()["latest_backup"]["backup_id"] == "run"

    with _occupy_workers(monitoring.control_plane_worker("graph")):
        asyncio.run(exercise())
    assert queried.is_set()


@pytest.mark.parametrize(("url", "op"), [
    ("/v1/events", "events_poll.page"),
    (f"/v1/sessions/{_SEEDED_SESSION}", "get_session_detail.session"),
])
def test_read_refuses_a_queued_call_before_the_transport_deadline(
    client, monkeypatch, url, op,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring

    read = threading.Event()
    queue_timeouts = []
    run_control_plane_call = ha.run_control_plane_call
    read_offload = ha._read_offload

    async def record_admission(fn, *, op: str, **kwargs):
        queue_timeouts.append((op, kwargs.get("queue_timeout")))
        return await run_control_plane_call(fn, op=op, **kwargs)

    def unexpected_read(*args, **kwargs):
        read.set()

    async def sdk(org):
        return SimpleNamespace(poll_events=unexpected_read, _get_proj=object)

    async def finish_session_attach(fn, *, op, **kwargs):
        if op == "get_session_detail.attach":
            return SimpleNamespace(g=SimpleNamespace(query=unexpected_read))
        return await read_offload(fn, op=op, **kwargs)

    monkeypatch.setattr(ha, "run_control_plane_call", record_admission)
    monkeypatch.setattr(ha, "_data_sdk_offloaded", sdk)
    monkeypatch.setattr(ha, "_read_offload", finish_session_attach)

    async def request():
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await asyncio.wait_for(ac.get(url), timeout=4)

    with _occupy_workers(monitoring.control_plane_worker("read")):
        response = asyncio.run(request())
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["error_code"] == "graph_unavailable"
        assert response.headers["Retry-After"] == str(
            ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
        assert any(
            recorded_op == op and outcome == "bound_miss_refused"
            for recorded_op, _, outcome, _ in monitoring.control_plane_offload_records()
        )
    assert (op, ha._REST_READ_QUEUE_TIMEOUT_S) in queue_timeouts
    assert not read.is_set()


@pytest.mark.parametrize("url", [
    "/v1/sessions",
    f"/v1/sessions/{_PROJECT_SESSION}",
    "/v1/events",
    "/v1/team",
    "/v1/context?intent=manual",
    "/v1/context/subscriptions",
    f"/v1/context/subscriptions/{_READ_LANE_SUBSCRIPTION}/deliveries",
    "/v1/issue-insight?title=seed",
])
def test_read_refuses_queued_graph_construction(client, monkeypatch, url):
    import tortoise.hosted_api as ha
    from tortoise import monitoring
    from tortoise import supabase_control as sb

    project_request = url.startswith("/v1/sessions")
    headers = {"X-Tortoise-Write-Graph": _PROJECT_GRAPH} if project_request else {}
    metadata_contexts = []
    actor = ContextVar("test_graph_metadata_actor", default=None)
    constructed = threading.Event()

    def graph_metadata(cp, org_id):
        assert org_id == TEST_ORG_ID
        metadata_contexts.append(actor.get())
        return [{"graph_id": _PROJECT_GRAPH, "org_id": TEST_ORG_ID,
                 "namespace": f"org_{TEST_ORG_ID}_{_PROJECT_GRAPH}"}]

    def unexpected_construction(org):
        constructed.set()
        pytest.fail("cancelled SDK construction ran")

    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", object)
    monkeypatch.setattr(sb, "graph_metadata", graph_metadata)
    monkeypatch.setattr(ha, "_data_sdk", unexpected_construction)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", unexpected_construction)

    async def request():
        token = actor.set("actor-A")
        try:
            transport = httpx.ASGITransport(app=ha.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                return await asyncio.wait_for(ac.get(url, headers=headers), timeout=4)
        finally:
            actor.reset(token)

    with _occupy_workers(monitoring.control_plane_worker("graph")):
        response = asyncio.run(request())
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["error_code"] == "graph_unavailable"
        assert response.headers["Retry-After"] == str(
            ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
        expected_op = "org_sdk" if url == "/v1/team" else "data_sdk"
        assert any(
            op == expected_op and outcome == "bound_miss_refused"
            for op, _, outcome, _ in monitoring.control_plane_offload_records()
        )
    assert not constructed.is_set()
    assert metadata_contexts == (["actor-A", "actor-A"] if project_request else [])


@pytest.mark.parametrize("supabase", [True, False], ids=["supabase", "registry"])
@pytest.mark.parametrize("narrowed", [True, False], ids=["narrowed", "plain"])
def test_trash_listing_with_all_graph_workers_occupied(
    bounded_read_surface, monkeypatch, supabase, narrowed,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring
    from tortoise import supabase_control as sb

    constructed = threading.Event()
    allowed = {"graph_id": "g_trash_allowed", "name": "Allowed trashed graph"}
    excluded = {"graph_id": "g_trash_excluded", "name": "Excluded trashed graph"}
    rows = [allowed, excluded]
    metadata = [{**row, "org_id": TEST_ORG_ID, "status": "deleted"} for row in rows]

    real_make_sdk = ha._make_sdk

    def construct_registry(*args, **kwargs):
        if _is_background_sdk_thread():
            return real_make_sdk(*args, **kwargs)
        constructed.set()
        pytest.fail("the saturated graph pool must never open this SDK")

    async def org_node(org_id):
        return {"id": org_id}

    monkeypatch.setattr(ha, "_org_node", org_node)
    monkeypatch.setattr(ha, "_make_sdk", construct_registry)
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: supabase)
    monkeypatch.setattr(sb, "get_control_plane", object)
    monkeypatch.setattr(sb, "trash_graphs", lambda cp, org_id: rows)
    monkeypatch.setattr(sb, "graph_metadata", lambda cp, org_id: metadata)

    if narrowed and not supabase:
        # Isolate the later metadata submission from the earlier trash SDK open.
        # The latter still runs through the real pool in the plain registry case.
        graph_offload = ha._graph_offload

        async def skip_initial_open(fn, *, op, **kwargs):
            if op == "list_trash.registry_sdk":
                return SimpleNamespace(_trash_graphs=lambda org_id: rows)
            return await graph_offload(fn, op=op, **kwargs)

        monkeypatch.setattr(ha, "_graph_offload", skip_initial_open)

    async def request():
        transport = httpx.ASGITransport(app=ha.app)
        headers = {"X-Tortoise-Read-Graphs": allowed["graph_id"]} if narrowed else {}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await asyncio.wait_for(
                ac.get("/v1/graphs/trash", params={"org_id": TEST_ORG_ID}, headers=headers),
                timeout=4)

    with _occupy_workers(monitoring.control_plane_worker("graph")):
        response = asyncio.run(request())
        if supabase:
            assert response.status_code == 200, response.text
            expected = [allowed] if narrowed else rows
            assert response.json() == [
                {**row, "kind": "custom", "deleted_at": None} for row in expected]
        else:
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["error_code"] == "graph_unavailable"
            assert response.headers["Retry-After"] == str(
                ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
            expected_op = "project_narrowing.graphs" if narrowed else "list_trash.registry_sdk"
            assert any(
                op == expected_op and outcome == "bound_miss_refused"
                for op, _, outcome, _ in monitoring.control_plane_offload_records()
            )
    assert not constructed.is_set()


@pytest.mark.parametrize("url", [
    f"/v1/graphs/trash?org_id={TEST_ORG_ID}",
    f"/v1/graphs/trash/{_READ_LANE_TRASH_GRAPH}/points?org_id={TEST_ORG_ID}",
    f"/v1/organizations/{TEST_ORG_ID}/export",
])
def test_owner_reads_refuse_a_queued_control_plane_lookup(
    bounded_read_surface, monkeypatch, url,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring
    from tortoise import supabase_control as sb

    queried = threading.Event()

    def unexpected_query(cp, org_id):
        queried.set()
        pytest.fail("cancelled organization lookup ran")

    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", object)
    monkeypatch.setattr(sb, "org_by_id", unexpected_query)

    async def request():
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await asyncio.wait_for(ac.get(url), timeout=4)

    with _occupy_workers(monitoring.control_plane_worker("auth")):
        response = asyncio.run(request())
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["error_code"] == "control_plane_unavailable"
        assert response.headers["Retry-After"] == str(
            ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
        assert any(
            op == "org_by_id" and outcome == "bound_miss_refused"
            for op, _, outcome, _ in monitoring.control_plane_offload_records()
        )
    assert not queried.is_set()


@pytest.mark.parametrize("saturated", [False, True], ids=["context", "saturation"])
def test_export_audit_has_bounded_admission_and_request_context(
    bounded_read_surface, monkeypatch, saturated,
):
    import tortoise.hosted_api as ha
    from tortoise import monitoring

    actor = ContextVar("test_export_audit_actor", default=None)
    audited = []
    read_offload = ha._read_offload

    async def read(fn, *, op, **kwargs):
        if op == "export_org.snapshot":
            # Isolate the audit from the earlier full snapshot on the same pool.
            return {}, [], [], [], []
        return await read_offload(fn, op=op, **kwargs)

    monkeypatch.setattr(ha, "_read_offload", read)
    monkeypatch.setattr(ha._audit_logger, "append", lambda **kwargs: audited.append(actor.get()))

    async def request():
        token = actor.set("export-actor")
        try:
            transport = httpx.ASGITransport(app=ha.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                return await asyncio.wait_for(
                    ac.get(f"/v1/organizations/{TEST_ORG_ID}/export"), timeout=6)
        finally:
            actor.reset(token)

    if saturated:
        with _occupy_workers(monitoring.control_plane_worker("export-read")):
            response = asyncio.run(request())
            assert response.status_code == 503, response.text
            assert response.headers["Retry-After"] == str(
                ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
            assert any(
                op == "export_org.audit" and outcome == "bound_miss_refused"
                for op, _, outcome, _ in monitoring.control_plane_offload_records()
            )
        assert audited == []
    else:
        response = asyncio.run(request())
        assert response.status_code == 200, response.text
        assert audited == ["export-actor"]


def test_org_export_allows_a_cold_members_lookup(bounded_read_surface, monkeypatch):
    import tortoise.hosted_api as ha

    hot_timeout = 0.05
    members = [{"user_id": "read-loop-owner", "role": "owner", "joined_at": None}]

    def cold_members(org_id):
        assert org_id == TEST_ORG_ID
        time.sleep(3 * hot_timeout)
        return members

    monkeypatch.setattr(ha, "read_offload_timeout_s", lambda: hot_timeout)
    monkeypatch.setattr(ha, "_org_members_sync", cold_members)

    async def request():
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.get(f"/v1/organizations/{TEST_ORG_ID}/export")

    response = asyncio.run(request())
    assert response.status_code == 200, response.text
    assert response.json()["members"] == members


def test_the_anchored_point_read_serves_on_the_read_lane_in_prefer_mode(client):
    """#10602 review cycle 2, finding 3: the ``prefer``/``record`` arm is pinned.

    ``get_point`` has TWO graph round trips: the cache-props read and — when a
    record tenant resolves — the RECORD round trip, ``record_serve.serve_point``.
    Only the first was covered by the route-level cases (they run in the default
    ``off`` mode), so a refactor reverting the second back to
    ``asyncio.to_thread`` would re-park the anchored read on the shared executor
    with the whole suite green. This drives the ``prefer`` arm and asserts BOTH
    real submissions reached the read lane.

    The two lanes the ``prefer`` arm uses, in order (#10602 review, P2):
    ``get_point.serve`` is the RECORD consult (deferred cache), then — because
    this stub makes the record unavailable — ``get_point.cache`` is the hot
    cache query. The cold projection open between them belongs to the
    CONSTRUCTION lane and is pinned by
    ``test_the_prefer_fallback_opens_the_projection_construction_first``.

    ``serve_point`` is stubbed to raise ``RecordUnavailable`` because this test
    is about WHERE the submissions run and which fallback they name, not about
    the record's behaviour (which ``tests/test_record_serve.py`` owns).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()
    record_serve.reset_fallback_counts()

    ops: list[str] = []
    real = ha_mod._read_offload

    async def _recorder(fn, *, op, unavailable=None, timeout=None):
        ops.append(op)
        return await real(fn, op=op, unavailable=unavailable,
                          timeout=timeout)

    def _serve_point(**_kwargs):
        # The real seam's DEFERRED shape: it names the reason and hands the
        # cache read back to the route, which owns the lanes (see
        # `tests/test_record_serve.py` for the seam's own arms).
        raise record_serve.CacheAnswerRequired(
            record_serve.FALLBACK_RECORD_UNAVAILABLE)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "_read_offload", _recorder)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_PREFER)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    monkeypatch.setattr(record_serve, "serve_point", _serve_point)
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
        counts = record_serve.fallback_counts()
    finally:
        monkeypatch.undo()

    assert response.status_code == 200, response.text[:300]
    assert "get_point.serve" in ops, (
        f"the prefer-mode record arm never reached the read lane (ops seen: "
        f"{ops!r}) — it is back on the shared default executor, which is the "
        f"measured #10602 shape for the anchored point read")
    assert ops.index("get_point.serve") < len(ops), ops
    assert ops[-1] == "get_point.cache", (
        f"a record-unavailable fallback did not read the cache on the read lane "
        f"(ops seen: {ops!r}) — the fallback either stopped running on the read "
        f"lane or never happened at all")
    body = response.json()
    assert body["servedFrom"] == "cache"
    assert body["fallbackReason"] == record_serve.FALLBACK_RECORD_UNAVAILABLE
    assert counts == {record_serve.FALLBACK_RECORD_UNAVAILABLE: 1}, (
        f"the deferred fallback was not counted with its named reason ({counts!r}) "
        f"— `answered_by_cache` is the one place that ordering lives")


def test_a_record_served_prefer_read_never_opens_the_projection(client):
    """#10602 review, ISSUE 1 (P2): ``prefer``'s cache open is LAZY.

    ``prefer`` first asks the RECORD, and the record answers most reads. Before
    this fix the route constructed its handle with ``attach_projection=True``
    *before* the record was consulted, so every record-served read paid a graph
    pool slot for a cold open (connect + version probe + ``_ensure_indexes()``,
    budgeted by the ``graph`` lane's own ``graph_offload_timeout_s()`` —
    ``probe_setup_timeout()`` + ``CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S``, 30 s
    by default, up to 310 s) it never used —
    and on a restored/DR graph that open could push an answerable read past the
    10 s transport bound into the 504 -32009 "the work may still complete" body
    this change exists to replace.

    RED on the pre-fix shape: the eager construction reaches
    ``_data_sdk_with_projection`` (and ``_data_sdk_offloaded``) before the record
    is asked, so both probes fire.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()

    touched: list[str] = []

    def _attach(_org):
        touched.append("attach")
        raise AssertionError(
            "a record-served prefer read opened the cache's projection (#10602 "
            "review ISSUE 1) — the open must be lazy")

    async def _build(_org, **_kwargs):
        touched.append("build")
        raise AssertionError(
            "a record-served prefer read constructed a cache handle (#10602 "
            "review ISSUE 1) — the handle must be built only if the record "
            "does not answer")

    def _serve_point(**kwargs):
        # The record answers: no cache is needed at all.
        return record_serve.ServedAnswer(
            read=record_serve.READ_POINT_BY_ID,
            coordinate=f"Point:{_SEEDED_POINT}", served_from="record",
            props={"id": _SEEDED_POINT, "content": "from-record",
                   "pointKind": "statement", "status": "live"},
            matched_label="Point", labels=("Point",))

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "_data_sdk_with_projection", _attach)
    monkeypatch.setattr(ha_mod, "_data_sdk_offloaded", _build)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_PREFER)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    monkeypatch.setattr(record_serve, "serve_point", _serve_point)
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert touched == [], (
        f"a record-served prefer read reached the cache ({touched!r})")
    assert response.status_code == 200, response.text[:300]
    assert response.json()["servedFrom"] == "record"
    assert response.json()["content"] == "from-record"


def test_the_prefer_fallback_opens_the_projection_construction_first(client):
    """The two bounds stay honest: record on the read lane, cold open on graph.

    A ``prefer`` fallback does two things with different legitimate costs: the
    RECORD round trip (bounded by the read lane's 8 s) and the cache's COLD OPEN
    plus hot query. The open is budgeted by the ``graph`` lane's own
    ``graph_offload_timeout_s()`` (``probe_setup_timeout()`` + the offload
    margin: 30 s by default, up to 310 s) on the CONSTRUCTION lane; the query
    alone stays on the read lane.
    This pins the ordering — attach, then the cache read — so a fix that moved
    the open back inside the read submission (re-breaking cycle-2 finding 6) or
    one that skipped the open (leaving the cache unreadable) is red.

    Exactly ONE ``graph``-pool submission is made, on the arm that genuinely
    consulted two stores: the deferred fallback (#10602 review, "the pinned
    occupancy becomes two only on the arm that genuinely consulted two stores").
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()
    record_serve.reset_fallback_counts()

    events: list[str] = []
    real_attach = ha_mod._data_sdk_with_projection
    real_read = ha_mod._read_offload
    real_call = ha_mod.run_control_plane_call
    pools: list[str] = []

    def _attach(org):
        events.append("attach")
        return real_attach(org)

    async def _read(fn, *, op, unavailable=None, timeout=None):
        events.append(f"read:{op}")
        return await real_read(fn, op=op, unavailable=unavailable,
                               timeout=timeout)

    async def _record_call(fn, *, op, timeout=None, pool="auth",
                           cancel_on_timeout=True):
        pools.append(pool)
        return await real_call(fn, op=op, pool=pool, timeout=timeout,
                               cancel_on_timeout=cancel_on_timeout)

    def _serve_point(**_kwargs):
        # The real seam's DEFERRED shape: it names the reason and hands the
        # cache read back to the route, which owns the lanes (see
        # `tests/test_record_serve.py` for the seam's own arms).
        raise record_serve.CacheAnswerRequired(
            record_serve.FALLBACK_RECORD_UNAVAILABLE)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "_data_sdk_with_projection", _attach)
    monkeypatch.setattr(ha_mod, "_read_offload", _read)
    monkeypatch.setattr(ha_mod, "run_control_plane_call", _record_call)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_PREFER)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    monkeypatch.setattr(record_serve, "serve_point", _serve_point)
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert response.status_code == 200, response.text[:300]
    assert "attach" in events, (
        f"the fallback never attached a projection (events: {events!r}) — the "
        f"cache read would run against an unopened projection")
    cache_read = next((i for i, e in enumerate(events)
                       if e == "read:get_point.cache"), None)
    assert cache_read is not None, (
        f"the fallback never read the cache on the read lane (events: "
        f"{events!r})")
    assert events.index("attach") < cache_read, (
        f"the projection open landed INSIDE/after the cache read (events: "
        f"{events!r}) — the 8 s read bound is measuring the cold open again "
        f"(#10602 cycle-2 P1)")
    assert [p for p in pools if p == "graph"] == ["graph"], (
        f"the fallback made {pools.count('graph')} `graph`-pool submission(s) "
        f"(all pools: {pools!r}) — the pinned occupancy is ONE construction per "
        f"read request")


def test_a_record_bound_miss_is_not_reported_as_graph_capacity(client):
    """#10602 review P2: an armed read's REFUSAL names the store that refused it.

    In ``record`` mode the read-lane callable is a RECORD round trip — no graph
    is opened at all. Mapping its bound miss to ``graph_unavailable`` collapses
    the two meanings ``get_point``'s own arms keep apart ("the record could not
    answer" vs "the graph pool had no worker") and sends an operator to look at
    a store the read never touched.

    RED on the pre-fix shape: the seam's default refusal factory answers
    ``graph_unavailable`` here.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import monitoring as mon
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()

    async def _refuse(*_a, **_kw):
        raise mon.ControlPlaneOffloadError("probe: read lane bound miss")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "run_control_plane_call", _refuse)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_RECORD)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert response.status_code == 503, response.text[:300]
    assert response.json()["detail"]["error_code"] == "record_unavailable", (
        f"a record bound miss was reported as "
        f"{response.json()['detail'].get('error_code')!r} ({response.text[:200]}) "
        f"— the refusal must name the store that refused, and in `record` mode "
        f"no graph was opened (#10602 review P2)")


def test_the_anchored_point_read_serves_on_the_read_lane_in_off_mode(client):
    """OFF is unchanged: the cache is the only answer, built EAGERLY.

    The lazy ``prefer`` construction must not leak into the default path: in
    ``off`` mode the handle is constructed with its projection attached before
    any query, so the read lane still measures only the hot round trip.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()

    events: list[str] = []
    real_attach = ha_mod._data_sdk_with_projection
    real_read = ha_mod._read_offload

    def _attach(org):
        events.append("attach")
        return real_attach(org)

    async def _read(fn, *, op, unavailable=None, timeout=None):
        events.append(f"read:{op}")
        return await real_read(fn, op=op, unavailable=unavailable,
                               timeout=timeout)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    monkeypatch.setattr(ha_mod, "_data_sdk_with_projection", _attach)
    monkeypatch.setattr(ha_mod, "_read_offload", _read)
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert response.status_code == 200, response.text[:300]
    assert events[:2] == ["attach", "read:get_point.cache"], (
        f"OFF mode no longer attaches before its query (events: {events!r})")


#: Poll interval for the warm-up's cold-phase-aware wait. The same 50 ms
#: ``mcp_auth._COLD_SETUP_POLL_S`` uses, because the rule below is that seam's
#: rule applied at this bound.
_WARM_UP_POLL_S = 0.05


def _one_time_embedder_load_in_progress() -> bool:
    """Is a one-time embedder load running right now?

    Never raises: the embedder is OPTIONAL (the ``embeddings`` extra may be
    absent), and a wait bound must not fail because a probe's import did — the
    same fail-closed-not-fail-open shape ``mcp_auth._cold_setup_ran_during``
    documents one seam over.

    ⚠️ This is the BARE flag, so it is a predicate STRICTLY WIDER than the one
    ``hosted_api._read_offload`` re-arms on. That seam asks
    ``mcp_auth._cold_setup_ran_during(reference, owner)`` →
    ``EmbeddingModel.one_time_setup_owned_and_started_since(reference, owner)``
    (``embeddings.py:861-889``), which adds two conjuncts this cannot see: the
    load must have STARTED at/after the wait began (a load that finished inside
    the wait is not setup we are still waiting on) and it must be OWNED by this
    request (the owner token is minted per request inside
    ``WaitBoundMiddleware`` and never leaves that task, so it is not reachable
    from here). It also re-arms at most ONCE, where this helper grants a single
    deferral and then rolls it forward one poll at a time (see the helper).

    The width is acceptable HERE and only here: the warm-up issues ONE request
    at a time on one client, and a background pre-warm stamps nothing
    (``EmbeddingModel.background_load``), so the only load this can observe is
    the one its own request triggered. Do not lift this helper to a concurrent
    caller without narrowing it to the seam's own predicate.
    """
    try:
        from tortoise.embeddings import EmbeddingModel
    except Exception:  # noqa: BLE001, RUF100 — the embedder is optional
        return False
    return EmbeddingModel.one_time_setup_in_progress()


def _one_time_embedder_load_deadline() -> float | None:
    """The in-flight load's OWN deadline (mono clock), or ``None``.

    ``started_at + _LOAD_TIMEOUT_S``, read per call — the same number
    ``mcp_auth._drain_cold_setup`` bounds its drain by. This is what keeps the
    warm-up's deferral FINITE: the load cannot outlive its own join timeout.
    """
    try:
        from tortoise.embeddings import EmbeddingModel
    except Exception:  # noqa: BLE001, RUF100 — the embedder is optional
        return None
    return EmbeddingModel.one_time_setup_deadline()


async def _warm_up_paying_the_cold_phases(ac, label: str, handler: str,
                                          request_kwargs: dict,
                                          bound: float):
    """One warm-up request, bounded by ``bound`` — except inside a COLD LOAD.

    ⛔ TWO cold phases can ride a route's FIRST request, and this bound must
    judge NEITHER. That is the whole point of paying them OUTSIDE the
    measurement:

    * the **projection cold open** (connect, version probe, ``_ensure_indexes()``
      and, on a restored/DR graph, the index BUILD) — declared budget the
      ``graph`` lane's own ``graph_offload_timeout_s()``
      (``probe_setup_timeout()`` + ``CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S``,
      30 s by default), which is ``bound``;
    * **``/v1/search``'s one-time embedder load** (#4055). ``sdk.tortoise_fts_query``
      calls ``EmbeddingModel.get()`` synchronously ON THE READ WORKER, so the
      ``attach_projection`` bundling that assigns the cold open to the
      construction lane says NOTHING about it, and its ``huggingface_hub``
      resolve alone can burn a 15 s retry backoff (the hermetic egress guard
      blocks the HEAD; retries at 1/2/4/8 s) BEFORE the cold bge-small load,
      which is measured at ~57 s and budgeted by
      ``EmbeddingModel._LOAD_TIMEOUT_S`` (90 s on a device; 270 s in the test
      lane, #6960).

    A load is SETUP, not the work this test's bounds measure. The read seam
    already says so one layer down — ``hosted_api._read_offload`` drains a
    request-owned in-flight load and RE-ARMS its bound instead of refusing the
    read as a capacity failure — and this applies that rule at this bound.

    ⚠️ IT APPLIES IT WITH A WIDER PREDICATE, deliberately, and the difference is
    named here so nobody reads more into it than it is: the seam asks
    ``_cold_setup_ran_during(reference, owner)`` (in flight AND started after
    the wait began AND owned by this request, re-armed at most ONCE), while this
    polls the bare ``one_time_setup_in_progress()`` flag. See
    :func:`_one_time_embedder_load_in_progress` for why that is sound for a
    ONE-REQUEST-AT-A-TIME warm-up and must not be widened to a concurrent one.

    Measured, and why this exists: a fresh-context review at ``e26d9890``
    redded the WARM-UP itself here —
    ``[search] the WARM-UP search request did not answer within 20.0s`` — and
    the bound's own message reported it as *"a broken read route or a
    cold-open regression"*, which it was not: the route was healthy and the
    cold phase was the embedder's. A bound that does not cover its callee's
    cold phase is the exact class the seam above already fixed twice.

    ``bound`` stays the cold open's declared budget, so a route that is
    genuinely wedged still breaches it and says so. The deferral is granted at
    most ONCE, against the load's OWN deadline (``one_time_setup_deadline()``),
    so the wait is FINITE by construction: total ≤ ``_LOAD_TIMEOUT_S`` + TWO
    ``bound``s. The second one is not slack: the deadline is stamped when the
    load STARTS, which is inside this request and therefore AFTER this wait
    began, so the grant may begin up to one ``bound`` into it (the projection
    cold open's own phase, per the first bullet above). ⚠️ Recorded, not hidden: in the test lane ``_LOAD_TIMEOUT_S`` is
    270 s, so a load that consumed its whole budget would leave this item under
    ``pytest-timeout``'s own 300 s — in that state the ITEM reports the timeout
    rather than the route. That is the outcome ``tests/conftest.py`` chose the
    270 s budget for (the load's budget fires first and names itself a load).
    """
    task = asyncio.create_task(ac.request(**request_kwargs))
    budget = time.monotonic() + bound
    #: Granted at most ONCE and FROZEN to the load's OWN deadline plus one
    #: ``bound``, so a second load — or a flag that never clears — cannot extend
    #: the wait past that cap. Within the cap the ceiling is rolled forward ONE
    #: POLL at a time, so it follows the load's LIFETIME rather than its BUDGET:
    #: a load observed on one poll and gone on the next buys one ``bound``, not
    #: ``_LOAD_TIMEOUT_S``. (Measured on the first version of this helper, which
    #: anchored to the budget instead: with ``bound=0.05`` an instantly-failing
    #: attempt moved the breach from 0.05 s to 0.65 s — 13x.)
    deferral: float | None = None
    #: The last poll that OBSERVED a load in flight. Read by the message below,
    #: and what makes the lifetime anchor legible in a failure: the ceiling the
    #: loop last granted is this stamp plus one ``bound``.
    last_in_flight: float | None = None
    try:
        while True:
            await asyncio.wait({task}, timeout=_WARM_UP_POLL_S)
            if task.done():
                return task.result()
            now = time.monotonic()
            if _one_time_embedder_load_in_progress():
                # The cold phase is SETUP: do not judge it by a bound that was
                # never meant to cover it. The drain is bounded by the load's
                # OWN join timeout, not by this loop.
                last_in_flight = now
                if deferral is None:
                    load_deadline = _one_time_embedder_load_deadline()
                    deferral = ((load_deadline if load_deadline is not None
                                 else now) + bound)
                budget = max(budget, min(deferral, now + bound))
            if now >= budget:
                _state = ("a one-time embedder load was in flight (last seen "
                          f"{now - last_in_flight:.2f}s before this breach) and "
                          "the deferral granted for it has EXPIRED"
                          if last_in_flight is not None
                          else "no one-time embedder load is in flight")
                raise AssertionError(
                    f"[{label}] the WARM-UP {handler} request did not answer "
                    f"within {bound}s ({_state}) with the shared pool FREE — so "
                    f"this is a broken read route or a cold-open regression, "
                    f"NOT the pool (#10602)")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def test_the_warm_up_does_NOT_judge_a_one_time_load_by_the_cold_open_bound(
        monkeypatch):
    """The deferral exists, is BOUNDED, and is granted at most once.

    ⛔ Why this test exists at all: on a lane without the ``embeddings`` extra,
    ``_one_time_embedder_load_in_progress()`` is always ``False``, so the whole
    deferral branch is DEAD in every local run — a regression in it would
    surface only as the very CI red it exists to remove. This exercises the
    branch directly, against a fake client, with the probe monkeypatched.

    Four arms, one per property:

    1. a request SLOWER than ``bound`` is ABSORBED while a load is in flight
       (this is the behaviour the warm-up exists for — measured red in CI as
       ``[search] the WARM-UP ... within 20.0s`` before the deferral landed);
    2. the deferral is FINITE: once the load's own deadline has passed, a
       request that never answers breaches with the route NAMED — a flag that
       never clears cannot extend the wait, which is what "granted at most
       once, against the load's own deadline" has to mean;
    3. with NO load in flight there is no free pass at all: the same slow
       request breaches at ``bound``;
    4. ⛔ the deferral follows the load's LIFETIME, not its BUDGET: an attempt
       observed on ONE poll and gone on the next buys one ``bound``, not the
       whole ``_LOAD_TIMEOUT_S``. The first version of the helper anchored to
       the budget and this arm is what says so — it is the mutant the review
       measured (a 0.05 s bound breaching at 0.65 s).
    """
    module = sys.modules[__name__]

    class _Client:
        """A request the caller controls the LATENCY of, counted."""

        def __init__(self, latency: float) -> None:
            self.latency = latency
            self.calls = 0

        async def request(self, **_kwargs):
            self.calls += 1
            await asyncio.sleep(self.latency)
            return type("_Resp", (), {"status_code": 200, "text": ""})()

    # (1) absorbed while the load is in flight — the request outruns `bound`
    # by 6x and still answers.
    monkeypatch.setattr(module, "_one_time_embedder_load_in_progress",
                        lambda: True)
    monkeypatch.setattr(module, "_one_time_embedder_load_deadline",
                        lambda: time.monotonic() + 0.60)
    slow = _Client(0.30)
    resp = asyncio.run(_warm_up_paying_the_cold_phases(
        slow, "search", "search_route", {}, 0.05))
    assert resp.status_code == 200, resp
    assert slow.calls == 1, f"the warm-up issued {slow.calls} requests, not 1"

    # (2) BOUNDED: the load's deadline passes, the flag never clears, and the
    # wait still ends — with the route named and the state described. The
    # deadline is a FIXED instant (not a per-call lambda), so this arm cannot
    # re-arm itself.
    fixed_deadline = time.monotonic() + 0.05
    monkeypatch.setattr(module, "_one_time_embedder_load_deadline",
                        lambda: fixed_deadline)
    started = time.monotonic()
    with pytest.raises(AssertionError) as exc:
        asyncio.run(_warm_up_paying_the_cold_phases(
            _Client(60.0), "search", "search_route", {}, 0.05))
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, (
        f"the deferral was not bounded — the wait ran {elapsed:.1f}s with a "
        f"load flag that never clears")
    assert "[search]" in str(exc.value) and "EXPIRED" in str(exc.value), (
        f"the breach must name the route and say the deferral expired: "
        f"{exc.value}")

    # (3) no load, no free pass — the same slow request breaches at `bound`.
    monkeypatch.setattr(module, "_one_time_embedder_load_in_progress",
                        lambda: False)
    started = time.monotonic()
    with pytest.raises(AssertionError) as exc:
        asyncio.run(_warm_up_paying_the_cold_phases(
            _Client(60.0), "points-list", "list_points", {}, 0.05))
    assert time.monotonic() - started < 5.0, "the plain bound did not fire"
    assert "no one-time embedder load is in flight" in str(exc.value), (
        f"with no load in flight the breach must not blame one: {exc.value}")

    # (4) ⛔ ANCHORED TO THE LIFETIME, NOT THE BUDGET. The load is seen on ONE
    # poll and gone on the next, and its deadline is deliberately 60 s out: if
    # the ceiling were anchored to that budget the request would sit for a
    # minute; anchored to the lifetime it is named about one `bound` later.
    polls: list[float] = []

    def _one_poll_then_clear() -> bool:
        polls.append(time.monotonic())
        return len(polls) <= 1

    monkeypatch.setattr(module, "_one_time_embedder_load_in_progress",
                        _one_poll_then_clear)
    monkeypatch.setattr(module, "_one_time_embedder_load_deadline",
                        lambda: time.monotonic() + 60.0)
    started = time.monotonic()
    with pytest.raises(AssertionError) as exc:
        asyncio.run(_warm_up_paying_the_cold_phases(
            _Client(60.0), "search", "search_route", {}, 0.05))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, (
        f"the deferral is anchored to the load's BUDGET, not its LIFETIME — a "
        f"load observed on one poll and gone on the next held the wait for "
        f"{elapsed:.1f}s instead of about one bound")
    assert "EXPIRED" in str(exc.value), (
        f"the breach must still name the load state: {exc.value}")


@pytest.mark.parametrize("label,handler,request_kwargs", _PROJECTION_READ_CASES)
def test_the_cold_projection_open_rides_the_construction_lane(
        client, monkeypatch, label, handler, request_kwargs):
    """#10602 review cycle 2, P1: the cold open must NOT be inside the read bound.

    The read lane's bound is 8 s because what it measures is a HOT query against
    an ALREADY-ATTACHED projection (the measured store answer is 41–80 ms). The
    cold half of a read — ``Projection.__init__``'s connect, version probe and
    ``_ensure_indexes()``, which on a restored/DR graph BUILDS the index over the
    whole graph — is budgeted separately by the ``graph`` construction lane's own
    ``graph_offload_timeout_s()`` (``probe_setup_timeout()`` +
    ``CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S``: 30 s by default, up to 310 s).

    If the attach slid back into the read submission, a HEALTHY store's first
    read after a restore would be refused as a capacity failure: the 8 s bound
    would fire during an index build and return a retryable 503 for work that is
    merely slow-but-legitimate. This pins the ORDERING — the attach is observed
    before the route's first read-lane submission — so that regression is red.

    RED on the pre-fix shape: the projection is opened lazily inside the query
    callable, so ``_data_sdk_with_projection`` is never reached at all and there
    is no attach event to order (the assertion reports the empty list).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    _seed_read_surface()
    _arm_session_endpoints(monkeypatch)

    events: list[str] = []
    real_attach = getattr(ha_mod, "_data_sdk_with_projection", None)
    real_read = ha_mod._read_offload

    def _attach(org):
        events.append("attach")
        if real_attach is None:  # pragma: no cover - the pre-fix shape
            raise AssertionError(
                "_data_sdk_with_projection is gone — the projection attach no "
                "longer rides the construction lane (#10602 cycle-2 P1)")
        return real_attach(org)

    async def _read(fn, *, op, unavailable=None, timeout=None):
        events.append(f"read:{op}")
        return await real_read(fn, op=op, unavailable=unavailable,
                               timeout=timeout)

    monkeypatch.setattr(ha_mod, "_data_sdk_with_projection", _attach)
    monkeypatch.setattr(ha_mod, "_read_offload", _read)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            return await ac.request(**request_kwargs())

    response = asyncio.run(_run())

    assert response.status_code == 200, (
        f"[{label}] the request did not complete "
        f"({response.status_code}: {response.text[:200]})")
    first_read = next((i for i, e in enumerate(events)
                       if e.startswith("read:")), None)
    assert first_read is not None, (
        f"[{label}] {handler} made no read-lane submission at all (events: "
        f"{events!r}) — this case no longer exercises the query it pins")
    attach_at = [i for i, e in enumerate(events) if e == "attach"]
    assert attach_at, (
        f"[{label}] {handler} never attached its projection on the "
        f"construction lane (events: {events!r}) — the cold open is back inside "
        f"the read callable, so the 8 s saturation bound is measuring an index "
        f"build and a healthy store's first read after a restore is refused as "
        f"a capacity failure (#10602 cycle-2 P1)")
    assert attach_at[0] < first_read, (
        f"[{label}] {handler} submitted its read BEFORE attaching the "
        f"projection (events: {events!r}) — the cold open rides the read lane's "
        f"8 s bound instead of the construction lane's "
        f"graph_offload_timeout_s() allowance (#10602 cycle-2 P1)")


def test_bounded_rest_read_handlers_do_not_submit_to_the_default_executor():
    handlers = {handler for label, handler, _ in _BOUNDED_READ_CASES
                if label in _READ_LANE_CASES}
    handlers.update({"_ingest_target_row", "_offload_graph_metadata",
                     "_apply_project_narrowing_to_org", "_graph_row_probe"})
    pool_checked = handlers | {"_async_audit"}
    module_nodes = ast.parse(HOSTED_API.read_text()).body
    bodies = {node.name: node for node in module_nodes
              if isinstance(node, ast.AsyncFunctionDef) and node.name in pool_checked}
    assert bodies.keys() == pool_checked
    assert [
        (name, call.lineno) for name in handlers
        for call in ast.walk(bodies[name]) if isinstance(call, ast.Call)
        and _callee_name(call.func) in {"to_thread", "run_in_executor"}
    ] == []
    pool_mismatches = []
    seen_ops = set()
    for name in sorted(pool_checked):
        for call in ast.walk(bodies[name]):
            if not (isinstance(call, ast.Call)
                    and _callee_name(call.func) == "_read_offload"):
                continue
            kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
            op_node = kw.get("op")
            assert isinstance(op_node, ast.Constant) and isinstance(op_node.value, str), (
                name, call.lineno)
            op = op_node.value
            seen_ops.add(op)
            pool_node = kw.get("pool")
            if pool_node is None:
                actual_pool = "read"
            else:
                assert isinstance(pool_node, ast.Constant) and isinstance(pool_node.value, str), (
                    name, call.lineno, op)
                actual_pool = pool_node.value
            expected_pool = _BULK_READ_OPERATIONS.get(op, "read")
            if actual_pool != expected_pool:
                pool_mismatches.append((name, call.lineno, op, actual_pool, expected_pool))
    assert seen_ops >= set(_BULK_READ_OPERATIONS) | {"get_session_detail.record_turns"}
    assert pool_mismatches == []


@pytest.mark.parametrize("refuse", [False, True], ids=["occupied-default", "read-refusal"])
def test_native_record_export_resolves_target_on_the_read_lane(
    bounded_read_surface, monkeypatch, refuse,
):
    import tortoise.hosted_api as ha
    from tortoise import event_record

    submissions = []
    resolved = []
    snapshots = []
    record_id = "g_native_export"
    real_call = ha.run_control_plane_call

    def resolve(org_id):
        resolved.append(org_id)
        return record_id

    def snapshot(graph_name, org_id, *, record_graph_id):
        snapshots.append((org_id, record_graph_id))
        return {}, [], [], [], []

    async def record(fn, *, op, pool, **kwargs):
        if op == "export_org.record_graph":
            submissions.append((op, pool))
            if refuse:
                raise ha.ControlPlaneOffloadError("test capacity refusal", refused=True)
        return await real_call(fn, op=op, pool=pool, **kwargs)

    monkeypatch.setattr(event_record, "reads_from_record", lambda: True)
    monkeypatch.setattr(ha, "_resolve_default_record_graph_id_sync", resolve)
    monkeypatch.setattr(ha, "_export_graph_snapshot", snapshot)
    monkeypatch.setattr(ha, "run_control_plane_call", record)

    async def exercise():
        loop = asyncio.get_running_loop()
        width = _default_executor_width()
        blockers, occupied, release = _stall_the_default_executor(loop, width)
        try:
            async with asyncio.timeout(5):
                while not occupied.is_set():
                    await asyncio.sleep(0.01)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ha.app),
                                             base_url="http://test") as ac:
                    return await ac.get(f"/v1/organizations/{TEST_ORG_ID}/export")
        finally:
            release.set()
            await asyncio.gather(*blockers)

    response = asyncio.run(exercise())
    assert submissions == [("export_org.record_graph", "read")]
    if refuse:
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["error_code"] == "graph_unavailable"
        assert response.headers["Retry-After"] == str(
            ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S)
        assert resolved == snapshots == []
    else:
        assert response.status_code == 200, response.text
        assert resolved == [TEST_ORG_ID]
        assert snapshots == [(TEST_ORG_ID, record_id)]


def test_the_read_path_answers_while_the_default_executor_is_stalled(bounded_read_surface):
    """#10602: a read answers inside its bound while the shared pool is full.

    RED on the pre-#10602 shape, and the RED is a TIMEOUT rather than a wrong
    number: each read route's ``await asyncio.to_thread(...)`` is submitted to
    the shared default executor, whose queue is unbounded, so with every slot
    occupied it never gets one and the read never answers — which is exactly
    what the ticket measured (a 40–80 ms store behind a 3.7–14.6 s answer).

    GREEN only if the read's round trip runs on its OWN bounded lane. A raised
    pool size does not pass: ``_default_executor_width()`` derives the size the
    loop actually builds, so a bigger shared pool is occupied too (a bigger
    shared pool is the same defect with a longer fuse).

    SCOPE — the requests exercise the handlers in `_READ_LANE_CASES`.
    The fixture overrides authentication and the owner/trash authorization
    lookups. The test measures handler reads, including the export and
    artifact lanes, with the default executor occupied.

    Warm each route with the executor free to pay for the projection's first
    attach. The fixture uses sparse retrieval so model loading does not affect
    the occupancy measurement.
    """
    from tortoise import monitoring
    from tortoise.hosted_api import app

    cases = [c for c in _BOUNDED_READ_CASES if c[0] in _READ_LANE_CASES]
    assert len(cases) == len(_READ_LANE_CASES), (
        "a label in `_READ_LANE_CASES` has no `_BOUNDED_READ_CASES` row — the read-lane "
        f"case was renamed or dropped: "
        f"{sorted(_READ_LANE_CASES - {c[0] for c in _BOUNDED_READ_CASES})}")

    width = _default_executor_width()
    warm_up_bound = monitoring.graph_offload_timeout_s()
    failures: list[str] = []

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            # COLD-WARM-UP, with the pool still free and OUTSIDE the
            # measurement (see the docstring). Each route's first request pays
            # the projection cold open, which belongs to the construction lane's
            # `graph_offload_timeout_s()` budget — not to the read-lane bound
            # below;
            # `/v1/search` additionally pays a one-time embedder load, which the
            # helper stops judging while it is in flight.
            for label, handler, request_kwargs in cases:
                warm = await _warm_up_paying_the_cold_phases(
                    ac, label, handler, request_kwargs(), warm_up_bound)
                assert warm.status_code == 200, (
                    f"[{label}] the WARM-UP {handler} request answered "
                    f"{warm.status_code}: {warm.text[:200]} — the read route is "
                    f"broken before any stall, so the measurement below would "
                    f"red for a reason that is not the pool (#10602). Recent offloads: "
                    f"{monitoring.control_plane_offload_records()[-10:]}")

            for label, handler, request_kwargs in cases:
                # Composite routes make several sequential reads. Give them a
                # longer response window while establishing a fresh stall for
                # each request so no earlier case can spend its backstop.
                answer_bound = (READ_ANSWER_BOUND_S if label in {
                    "points-list", "point-get", "search", "topic-summary",
                } else 10.0)
                blockers, occupied, release = _stall_the_default_executor(loop, width)
                try:
                    occupied_deadline = time.monotonic() + READ_ANSWER_BOUND_S
                    while not occupied.is_set():
                        assert time.monotonic() < occupied_deadline, (
                            f"the default executor never reached {width} running blockers")
                        await asyncio.sleep(0.01)
                    try:
                        response = await asyncio.wait_for(
                            ac.request(**request_kwargs()), timeout=answer_bound)
                    except TimeoutError:
                        failures.append(
                            f"[{label}] {handler} did not answer within {answer_bound}s "
                            f"while all {width} default-executor slots were occupied")
                        continue
                    if response.status_code != 200:
                        failures.append(
                            f"[{label}] {handler} answered "
                            f"{response.status_code}: {response.text[:200]}")
                    elif label == "project-sessions-list":
                        assert [row["id"] for row in response.json()["sessions"]] == [
                            _PROJECT_SESSION]
                finally:
                    release.set()
                    await asyncio.gather(*blockers, return_exceptions=True)

    asyncio.run(_run())
    assert not failures, (
        "\n".join(failures)
        + "\n\nThe read path must run its blocking round trip on its own bounded "
          "lane (through `hosted_api._read_offload`), never on the loop's shared default "
          "executor — otherwise a stalled tenant of that pool is a stalled read "
          "(#10602, #3060).")


# ════════════════════════════════════════════════════════════════════════════
# #10602 review P2 — the record leg's OWN bound class, and the lenient mode
# ════════════════════════════════════════════════════════════════════════════

def test_the_record_leg_gets_its_own_bound_not_the_hot_query_bound():
    """The armed read's callable is a RECORD round trip, not the hot query.

    ``record_serve.RECORD_STATEMENT_TIMEOUT_MS`` (15 s) is the ceiling the record
    itself declares legitimate, and ``_read_offload``'s default bound is the hot
    query's 8 s (justified by a 41–80 ms measured graph answer). Judging the
    record leg by the query's bound refuses a record read that is still INSIDE
    its own budget — the same "a bound that does not cover its callee" error the
    cycle-2 review raised for the projection cold open, one arm over.

    The bound can only take what the transport budget allows: the record's 15 s
    ceiling sits ABOVE ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s), so the
    residual is named here rather than asserted away.
    """
    from tortoise import mcp_auth, monitoring
    from tortoise.record_serve import RECORD_STATEMENT_TIMEOUT_MS

    assert monitoring.record_read_timeout_s() > \
        monitoring.read_offload_timeout_s(), (
            "the record leg shares the hot-query bound — a record read inside "
            "its own declared ceiling would be refused (#10602 review P2)")
    assert monitoring.record_read_timeout_s() < \
        mcp_auth._TRANSPORT_WAIT_BOUND_S, (
            "the record leg's bound reached the transport wait bound — the "
            "transport seam would fire first and describe a submission that "
            "never ran as work that may still complete (#10602)")
    # NAMED RESIDUAL, not a claim: the record's own ceiling is above what any
    # read-lane bound may be. Closing it means moving the record's statement
    # timeout, which is a `record_serve` decision.
    assert RECORD_STATEMENT_TIMEOUT_MS / 1000.0 > \
        mcp_auth._TRANSPORT_WAIT_BOUND_S, (
            "the record's declared ceiling now fits inside the transport "
            "budget — the residual in `record_read_timeout_s` can be closed")


def test_read_offload_honours_a_per_call_timeout(monkeypatch):
    """WIRING guard: ``timeout=`` must actually reach the seam.

    Reverting ``_read_offload`` to a hardcoded ``read_offload_timeout_s()``
    leaves every other read test green while silently judging the record leg by
    the hot-query bound again (the same class as the pool-wiring guard below).
    """
    import tortoise.hosted_api as ha_mod

    seen: dict[str, object] = {}

    async def _recorder(fn, *, op, pool="auth", timeout=None,
                        cancel_on_timeout=True, best_effort=False,
                        unavailable=None):
        seen["timeout"] = timeout
        return fn()

    monkeypatch.setattr(ha_mod, "run_control_plane_call", _recorder)

    async def _run():
        return await ha_mod._read_offload(lambda: "rows", op="p", timeout=9.0)

    assert asyncio.run(_run()) == "rows"
    assert seen["timeout"] == 9.0, (
        f"_read_offload passed timeout={seen['timeout']!r} — a per-call bound "
        f"was ignored, so a caller cannot give its callable a bound that "
        f"covers it (#10602 review P2)")


def test_a_prefer_bound_miss_falls_back_to_the_cache(client):
    """#10602 review P2: in ``prefer`` mode a saturated READ LANE is a
    MISS-shaped outcome, not a hard refusal.

    ``prefer`` is the LENIENT mode; its contract (the route docstring) is to fall
    back on "an outage or a miss", and a REFUSED submission never ran — so the
    cache answer is still a legitimate answer to this read. Answering 503 there
    makes the lenient mode STRICTER than the strict one under lane saturation.

    RED before the fix: the refusal factory was ``_record_unavailable`` in both
    modes, so a `prefer` bound miss answered 503 `record_unavailable`.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import monitoring as mon
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()
    real_call = ha_mod.run_control_plane_call
    ops: list[str] = []
    # ⚠️ These counters are MODULE-level and shared by the whole session, so the
    # assertion must be a DELTA — an absolute read is another test's residue.
    before = dict(record_serve.fallback_counts())

    async def _refuse_only_the_record_leg(fn, *, op, **kwargs):
        ops.append(op)
        if op == "get_point.serve":
            raise mon.ControlPlaneOffloadError(
                "probe: read lane bound miss", refused=True)
        return await real_call(fn, op=op, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "run_control_plane_call",
                        _refuse_only_the_record_leg)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_PREFER)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert "get_point.serve" in ops, (
        f"the record leg was never submitted (ops: {ops!r}) — this test would "
        f"pass vacuously")
    assert "get_point.cache" in ops, (
        f"a `prefer` bound miss never fell back to the cache (ops: {ops!r}) — "
        f"the lenient mode answered a refusal instead of a miss "
        f"(#10602 review P2); got {response.status_code} {response.text[:200]}")
    assert response.status_code == 200, response.text[:300]
    # ⛔ The REASON is its own fourth one. `record-unavailable` is the ALERTABLE
    # OUTAGE counter (record_serve's own words), and a refused lane means the
    # record was NEVER ASKED — misfiling it there sends ops to Postgres for a
    # pool condition the database never caused (review P2).
    body = response.json()
    assert body.get("fallbackReason") == record_serve.FALLBACK_RECORD_LANE_REFUSED, (
        f"a refused read lane was recorded as {body.get('fallbackReason')!r} — "
        f"the outage counter must not fire for a record that was never asked "
        f"(#10602 review P2)")
    after = record_serve.fallback_counts()
    assert after.get(record_serve.FALLBACK_RECORD_UNAVAILABLE, 0) == \
        before.get(record_serve.FALLBACK_RECORD_UNAVAILABLE, 0), (
            f"the read-lane refusal incremented the OUTAGE counter "
            f"(before {before!r} -> after {after!r})")
    assert after.get(record_serve.FALLBACK_RECORD_LANE_REFUSED, 0) == \
        before.get(record_serve.FALLBACK_RECORD_LANE_REFUSED, 0) + 1, (
            f"the refused lane was not counted under its own reason "
            f"(before {before!r} -> after {after!r})")


def test_a_record_bound_miss_is_not_reported_as_a_never_asked_lane_refusal(
        client):
    """#10602 review P2-3: ``refused=False`` is a DIFFERENT condition.

    ``_read_offload`` used to drop the ``ControlPlaneOffloadError`` on the
    floor, so the refusal factory could not see the seam's own discriminator
    (``monitoring.ControlPlaneOffloadError.refused``). The ``prefer`` arm then
    hard-coded ``record-read-lane-refused`` — whose contract says the record was
    NEVER ASKED — for a plain bound miss, where the submission is still RUNNING
    and the record WAS asked and was slow. An operator reading that counter
    climb was sent to the read-pool backlog for a record that answered nothing
    yet, which is the same misattribution the fourth reason exists to prevent,
    one arm over.

    RED before the fix: the wire carried ``record-read-lane-refused`` and that
    counter incremented, for a record that was asked.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import monitoring as mon
    from tortoise import record_serve
    from tortoise.hosted_api import app

    _seed_read_surface()
    real_call = ha_mod.run_control_plane_call
    ops: list[str] = []
    # ⚠️ Module-level counters shared by the session: assert a DELTA.
    before = dict(record_serve.fallback_counts())

    async def _bound_miss_only_the_record_leg(fn, *, op, **kwargs):
        ops.append(op)
        if op == "get_point.serve":
            # ``refused=False`` = the bound abandoned only the await; the
            # worker is STILL RUNNING the record callable.
            raise mon.ControlPlaneOffloadError(
                "probe: read lane bound miss", refused=False)
        return await real_call(fn, op=op, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ha_mod, "run_control_plane_call",
                        _bound_miss_only_the_record_leg)
    monkeypatch.setattr(record_serve, "serve_mode",
                        lambda: record_serve.MODE_PREFER)
    monkeypatch.setattr(ha_mod, "_resolve_record_tenant",
                        lambda _org: ("tenant-probe", "graph-probe"))
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                return await ac.get(f"/v1/points/{_SEEDED_POINT}")

        response = asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert "get_point.serve" in ops, (
        f"the record leg was never submitted (ops: {ops!r}) — this test would "
        f"pass vacuously")
    assert response.status_code == 200, response.text[:300]
    body = response.json()
    assert body.get("fallbackReason") == record_serve.FALLBACK_RECORD_BOUND_MISS, (
        f"a RUNNING record bound miss was reported as "
        f"{body.get('fallbackReason')!r} — a record that was ASKED and is slow "
        f"must not be reported as a lane that refused before asking "
        f"(#10602 review P2-3)")
    after = record_serve.fallback_counts()
    assert after.get(record_serve.FALLBACK_RECORD_LANE_REFUSED, 0) == \
        before.get(record_serve.FALLBACK_RECORD_LANE_REFUSED, 0), (
            f"an ASKED record inflated the never-asked counter "
            f"(before {before!r} -> after {after!r})")
    assert after.get(record_serve.FALLBACK_RECORD_BOUND_MISS, 0) == \
        before.get(record_serve.FALLBACK_RECORD_BOUND_MISS, 0) + 1, (
            f"the asked-but-slow record was not counted under its own reason "
            f"(before {before!r} -> after {after!r})")


def test_the_record_read_refusal_is_not_shadowed_by_the_session_one():
    """#10602 review P2, the defect a passing suite could not see.

    ``hosted_api`` carried TWO module-level ``_record_unavailable`` definitions:
    this refusal and #8447's SESSION-detail refusal, defined LATER. The later
    binding won at import, so the point-read bound miss shipped #8447's copy —
    "The record could not answer for this session, and no complete copy could be
    served in its place" — on a POINT read. Both spellings answer
    ``record_unavailable``, so asserting the error_code alone could not detect
    the shadowing; the MESSAGE is what distinguishes them.
    """
    import tortoise.hosted_api as ha_mod

    refusal = ha_mod._record_read_unavailable()
    assert refusal.status_code == 503
    assert refusal.detail["error_code"] == "record_unavailable", refusal.detail
    message = refusal.detail["message"]
    assert "absence is NOT established" in message, (
        f"the point-read refusal lost its own body ({message!r}) — a bound miss "
        f"must not be reported as a finding of absence (the §17.2 rule)")
    assert "session" not in message.lower(), (
        f"the point-read refusal is serving #8447's SESSION-detail copy "
        f"({message!r}) — the two refusals share a name again, and the last "
        f"definition wins at import (#10602 review P2)")


# ════════════════════════════════════════════════════════════════════════════
# #4055 (review P1) — the read lane must not bound the ONE-TIME embedder load
# ════════════════════════════════════════════════════════════════════════════

class TestTheReadLaneExemptsARequestOwnedColdSetup:
    """``/v1/search``'s read-lane callable CONTAINS the embedder cold load.

    ``sdk.tortoise_fts_query`` calls ``EmbeddingModel.get()`` synchronously in
    the worker, and a cold bge-small load is measured at ~57 s (budgeted
    ``_LOAD_TIMEOUT_S`` = 90 s). Judging that by the lane's 8 s answers 503
    ``graph_unavailable`` for a HEALTHY graph while the embedder is merely
    loading — a capacity refusal naming the wrong dependency, and the third
    instance of "a bound that does not cover its callee's cold phase" in this
    change (the projection cold open, the record leg, this).

    The transport seam already refuses to make that mistake
    (``mcp_auth.await_under_wait_bound`` drains a load OWNED BY THIS REQUEST and
    re-arms AT MOST ONCE). The read lane delegates to the SAME helpers, so the
    two bounds cannot disagree about what "setup" means.
    """

    @staticmethod
    def _drive(monkeypatch, *, cold_setup: bool, timeout: float = 0.05):
        import tortoise.hosted_api as ha_mod
        from tortoise import mcp_auth

        calls: list[str] = []
        #: The submission the bound ABANDONS. It is still RUNNING, so the seam
        #: must re-await THIS (never submit a second copy of the callable) —
        #: #10602 review P2. Its result is deliberately a different string from
        #: the callable's, so a test can tell which attempt answered.
        in_flight = concurrent.futures.Future()
        in_flight.set_result("rows-from-the-running-submission")

        async def _refuses_then_succeeds(fn, *, op, pool="auth", timeout=None,
                                         cancel_on_timeout=True):
            calls.append(op)
            if len(calls) == 1:
                raise mon_offload_error()
            return fn()

        def mon_offload_error():
            from tortoise.monitoring import ControlPlaneOffloadError
            return ControlPlaneOffloadError("probe: bound miss", refused=False,
                                            in_flight=in_flight)

        drained: list[bool] = []

        async def _drain():
            drained.append(True)

        monkeypatch.setattr(ha_mod, "run_control_plane_call",
                            _refuses_then_succeeds)
        monkeypatch.setattr(ha_mod, "read_offload_timeout_s", lambda: timeout)
        monkeypatch.setattr(mcp_auth, "_cold_setup_ran_during",
                            lambda *a, **k: cold_setup)
        monkeypatch.setattr(mcp_auth, "_drain_cold_setup", _drain)

        async def _run():
            return await ha_mod._read_offload(lambda: "rows", op="search")

        return _run, calls, drained

    def test_a_request_owned_cold_load_re_arms_the_bound_once(
            self, monkeypatch):
        """RED before the fix: the 8 s bound refused at 8 s and the #4055
        exemption was never consulted, so a healthy graph answered 503.

        ⛔ And it re-arms the submission it ALREADY OWNS (#10602 review P2): the
        answer must come from the abandoned, still-RUNNING submission, and the
        callable must not be submitted a second time. A re-submission would run
        the query twice concurrently, hold two of the lane's slots while it is
        at its bound, and count one read as two in the retrieval ledger.
        """
        _run, calls, drained = self._drive(monkeypatch, cold_setup=True)
        assert asyncio.run(_run()) == "rows-from-the-running-submission", (
            "a read whose own embedder cold load was in flight was not "
            "exempted — the #4055 transport exemption exists for exactly this, "
            "and the read lane must not be the one bound that cannot see it")
        assert len(calls) == 1, (
            f"the read lane made {len(calls)} submission(s) — a request-owned "
            f"cold setup must re-AWAIT the running submission, never submit "
            f"the callable a second time (#10602 review P2)")
        assert drained == [True], (
            f"the in-flight cold load was not drained outside the budget "
            f"(drains: {drained!r})")

    def test_a_bound_miss_with_no_owned_cold_load_still_refuses(
            self, monkeypatch):
        """The other direction, so "always retry" cannot satisfy the test above:
        a load this request did NOT own (a background pre-warm, a concurrent
        request's) is never exempted — then the read really is waiting on init
        it did not trigger."""
        from fastapi import HTTPException

        _run, calls, drained = self._drive(monkeypatch, cold_setup=False)
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(_run())
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail["error_code"] == "graph_unavailable"
        assert len(calls) == 1, (
            f"the read lane re-submitted {len(calls)} times for a bound miss "
            f"with no request-owned cold setup")
        assert drained == [], "a cold drain ran with nothing to drain"

    def test_the_exemption_re_arms_only_once(self, monkeypatch):
        """An exemption that can be re-taken is not a bound: a genuinely slow
        read must still breach rather than being forgiven indefinitely.

        ⛔ #10602 review P2: the re-arm is a RE-AWAIT of the submission already
        in flight, so a second bound miss refuses — it does not submit the
        callable again (that would be a duplicate execution, and the submission
        count is the observable for it).
        """
        from fastapi import HTTPException

        import tortoise.hosted_api as ha_mod
        from tortoise import mcp_auth
        from tortoise.monitoring import ControlPlaneOffloadError

        calls: list[str] = []
        busy = concurrent.futures.Future()   # never resolves: still running

        async def _always_refuses(fn, *, op, pool="auth", timeout=None,
                                  cancel_on_timeout=True):
            calls.append(op)
            raise ControlPlaneOffloadError("probe: bound miss", refused=False,
                                           in_flight=busy)

        async def _drain():
            return None

        monkeypatch.setattr(ha_mod, "run_control_plane_call", _always_refuses)
        monkeypatch.setattr(ha_mod, "read_offload_timeout_s", lambda: 0.05)
        # ALWAYS claims a cold load ran — the loop must still give up.
        monkeypatch.setattr(mcp_auth, "_cold_setup_ran_during",
                            lambda *a, **k: True)
        monkeypatch.setattr(mcp_auth, "_drain_cold_setup", _drain)

        async def _run():
            return await ha_mod._read_offload(lambda: "rows", op="search")

        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(_run())
        assert excinfo.value.status_code == 503
        # ONE submission, ONE re-await. A second submission is the duplicate
        # execution the re-arm must never become, and more than one re-await is
        # an exemption that can be re-taken (i.e. not a bound).
        assert len(calls) == 1, (
            f"the cold-setup exemption submitted the callable {len(calls)} "
            f"time(s) — a re-arm must re-await the RUNNING submission, never "
            f"re-run it (#10602 review P2)")

    def test_the_re_arm_keeps_the_running_submission_instead_of_running_it_twice(
            self, monkeypatch):
        """#10602 review P2-2 — RED before the fix, with the REAL seam.

        The cold-setup case is by construction a ``refused=False`` bound miss:
        the load is triggered INSIDE the callable, so the worker is mid-encode
        when the bound fires, and ``_drain_cold_setup`` returns as soon as the
        load's in-flight flag clears — while the worker may still be inside the
        encode and the search legs.

        The pre-fix re-arm SUBMITTED AGAIN, so the query ran a second time
        concurrently while the first kept running: two of the lane's slots for
        one request at the moment the lane is at its bound, one search counted
        as two retrievals (the tally is a mutable object shared by reference
        through the copied context), and — the symptom that surfaced it first —
        a ``RuntimeError: cannot enter context`` when the first attempt was
        still inside its ``ctx.run``. (That P1 is fixed too: the copy is taken
        per attempt.)

        So the assertion is BOTH halves at once: the answer must come from the
        submission the read already paid for, and the callable must have run
        exactly ONCE.

        ⛔ The sibling tests in this class cannot see it: their
        ``_refuses_then_succeeds`` raises BEFORE invoking ``fn``, so no first
        submission is ever genuinely in flight. This one drives the REAL
        ``run_control_plane_call`` against a callable that blocks.
        """
        import tortoise.hosted_api as ha_mod
        from tortoise import mcp_auth

        started = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _fn():
            calls.append(1)
            if len(calls) == 1:
                started.set()
                # Hold the first attempt INSIDE ``ctx.run`` until the drain has
                # returned: that is the window in which a re-submission would
                # collide with this very context.
                release.wait(30)
                return "the-run-that-was-already-paid-for"
            return "a-second-concurrent-run"

        async def _drain():
            # The REAL helper returns while the load is still in flight; the
            # premise here is only that it does not wait for the callable.
            assert started.wait(10), (
                "the first submission never started — the bound fired while it "
                "was still QUEUED, so this test's premise (a bound miss that "
                "left the callable RUNNING) was never established")
            # The cold load is done; the submission that was running it can now
            # finish. A re-awaiting seam picks up ITS result.
            release.set()

        async def _warm():
            # Dequeue the read pool's worker up front so the first submission
            # starts in microseconds and cannot be cancelled while queued.
            from tortoise.monitoring import run_control_plane_call
            await run_control_plane_call(
                lambda: None, op="warm", pool="read", timeout=10)

        monkeypatch.setattr(ha_mod, "read_offload_timeout_s", lambda: 0.2)
        monkeypatch.setattr(mcp_auth, "_cold_setup_ran_during",
                            lambda *a, **k: True)
        monkeypatch.setattr(mcp_auth, "_drain_cold_setup", _drain)

        async def _run():
            await _warm()
            return await ha_mod._read_offload(_fn, op="search")

        try:
            answer = asyncio.run(_run())
        finally:
            release.set()
        assert answer == "the-run-that-was-already-paid-for", (
            "the re-armed read answered from a SECOND execution — the "
            "exemption re-submitted the callable instead of re-awaiting the "
            "submission it already owned (#10602 review P2-2); got "
            f"{answer!r}")
        assert len(calls) == 1, (
            f"the callable ran {len(calls)} time(s) — a request-owned cold "
            f"setup must RE-AWAIT the running submission, never run the query "
            f"twice concurrently (#10602 review P2-2)")

    def test_a_callable_timeout_error_on_the_re_arm_is_not_our_bound(
            self, monkeypatch):
        """#10602 review P2 (finding 1), end-to-end through the read seam.

        A request-owned cold load puts the read on the RE-ARM path. If the
        callable then fails with a builtin ``TimeoutError`` — a raw
        ``socket.timeout`` escaping the graph driver is the plausible route, and
        it IS ``TimeoutError`` since 3.10 — that error used to be filed as the
        lane's second bound miss and answered **503 ``graph_unavailable``**: a
        dependency saying "the graph pool had no worker" for a callable that ran
        here and failed on its own, which is unfalsifiable from the wire.

        RED before the fix (503 instead of the driver's error), with the REAL
        ``run_control_plane_call`` / ``reawait_control_plane_call`` pair.
        """
        import tortoise.hosted_api as ha_mod
        from tortoise import mcp_auth, monitoring

        started = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _fn():
            calls.append(1)
            started.set()
            # Fail only AFTER the drain, so the bound fires first and the
            # re-await is the arm under test.
            release.wait(30)
            raise TimeoutError("driver socket timeout")

        async def _drain():
            assert started.wait(10), (
                "the first submission never started — the bound fired while it "
                "was still QUEUED, so this test's premise (a bound miss that "
                "left the callable RUNNING) was never established")
            release.set()

        async def _warm():
            await monitoring.run_control_plane_call(
                lambda: None, op="warm", pool="read", timeout=10)

        monkeypatch.setattr(ha_mod, "read_offload_timeout_s", lambda: 0.2)
        monkeypatch.setattr(mcp_auth, "_cold_setup_ran_during",
                            lambda *a, **k: True)
        monkeypatch.setattr(mcp_auth, "_drain_cold_setup", _drain)

        async def _run():
            await _warm()
            return await ha_mod._read_offload(_fn, op="rearm-domain-timeout")

        try:
            with pytest.raises(TimeoutError) as excinfo:
                asyncio.run(_run())
        finally:
            release.set()
        assert "driver socket timeout" in str(excinfo.value), (
            "the driver's own TimeoutError did not reach the caller — the seam "
            "replaced it with its own diagnosis")
        assert len(calls) == 1, (
            f"the callable ran {len(calls)} time(s) — the re-arm must RE-AWAIT "
            f"the submission it already owns (#10602 review P2)")
        outcomes = [r[2] for r in monitoring.control_plane_offload_records()
                    if r[0] == "rearm-domain-timeout"]
        # TWO attempts, honestly labelled: the first bound did genuinely miss
        # (that is what put the read on the re-arm), and the second attempt
        # carried the CALLABLE's error — a domain failure, not a second bound
        # miss. Pre-fix the second entry read `bound_miss_running`, i.e. the
        # saturation child fired twice for one never-saturated lane.
        assert outcomes == ["bound_miss_running", "domain_error"], (
            "the re-armed read recorded "
            f"{outcomes!r} — a callable's own failure is not pool saturation "
            "(`bound_miss_running`) and must not be counted as one")

    def test_a_missing_owner_probe_fails_closed_not_500(self, monkeypatch):
        """The identity probe is GUARDED, like the helpers it pairs with.

        ``mcp_auth._cold_setup_ran_during`` / ``_drain_cold_setup`` both wrap
        their ``tortoise.embeddings`` import in ``except Exception`` ("the
        embedder is optional … a wait-bound seam must not fail because a probe
        did"). ``_read_offload``'s own ``current_load_owner`` import is the
        same probe, so an unimportable embedder must degrade to ``owner=None``
        — which NEVER exempts — and the read must answer its legible 503. RED
        before the guard: the ImportError escapes and the read 500s.
        """
        import sys
        import types

        from fastapi import HTTPException

        # A ``tortoise.embeddings`` module without ``current_load_owner`` makes
        # the ``from … import …`` fail the way a missing/partial install does.
        monkeypatch.setitem(sys.modules, "tortoise.embeddings",
                            types.ModuleType("tortoise.embeddings"))

        _run, calls, drained = self._drive(monkeypatch, cold_setup=False)
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(_run())
        assert excinfo.value.status_code == 503, (
            f"the read answered {excinfo.value.status_code} — a probe import "
            f"failure must fail CLOSED (503), never as a 500")
        assert excinfo.value.detail["error_code"] == "graph_unavailable"
        assert len(calls) == 1, (
            f"the read re-submitted {len(calls)} times with no owner identity "
            f"available — an unreadable probe never exempts")
        assert drained == [], "a cold drain ran with no owner identity to check"
