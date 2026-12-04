"""#10893: the hosted read path reuses ONE graph CONNECTION per endpoint.

THE DEFECT, MEASURED. `hosted_api._data_sdk` builds a fresh `TortoiseSDK` per
request, so every request built its own graph client and paid a full transport
setup: on the `rediss://` lane that is `ssl.create_default_context()` ->
`load_default_certs()` (a re-parse of the whole system CA bundle — 297 files in
the deployed image, measured at 14 ms p50 / 92 ms p95 per call at a 0.2-cpu
quota and 93 ms p50 / 186 ms p95 at 0.125, which brackets a Fly `shared` 2x
machine) followed by a TCP connect, a TLS handshake and the `Is_Sentinel` INFO.
The deployed box's own loop-block sampler caught exactly that stack on the
single event loop at `loop_age_s: 5.436` (`/health` ->
`loop_blocks.last.frames`, 2026-12-04T03:14:47Z) — every concurrent request
waits behind it, which is the shape of the 6 s read #10893 reports.

WHAT IS PINNED HERE, AND WHAT DELIBERATELY IS NOT. These tests assert the
TRANSPORT SHARING (how many clients are built for N projections, and what may
and may not be shared), never a wall clock: a latency margin is not a
mechanism. The end-to-end before/after over a real `rediss://` lane is the
measurement record on the PR, not a unit test — a loopback lane cannot
reproduce a 297-file CA parse.

⛔ THE THREE THINGS THAT MUST STAY UNSHARED, because each is a way this fix
could corrupt data rather than merely fail:

* the GRAPH — a shared client must not make two tenants share a graph handle;
* the CREDENTIAL — a pool is authenticated at connect time, so two passwords
  must never meet on one entry;
* the SOCKET BOUND — a client built under another lane's `socket_timeout` would
  silently apply someone else's budget (#2969's property).
"""
import pytest

from tortoise import projection as proj_mod

_URI_ERRORS = ("docker://", "redis://", "rediss://")


@pytest.fixture(autouse=True)
def _clean_shared_clients():
    """A process-global cache must not leak across tests."""
    proj_mod.reset_shared_server_clients()
    yield
    proj_mod.reset_shared_server_clients()


class _FakeClient:
    """A client that builds nothing and connects to nothing."""

    def __init__(self, host, port, **kwargs):
        self.host = host
        self.port = port
        self.kwargs = kwargs
        self.closed = False

    def select_graph(self, name):
        """`FalkorProjection.__init__` takes `self.db.select_graph(graph_name)`.

        A real client hands back a graph handle; the fake hands back a token
        unique to the NAME, so an arm can assert the handle is per-projection
        while the connection is not.
        """
        return _FakeGraph(name)

    def close(self):
        self.closed = True


class _FakeGraph:
    """The graph handle a `_FakeClient` hands out — one object per name."""

    def __init__(self, name):
        self.name = name


@pytest.fixture()
def fake_clients(monkeypatch):
    """Replace the construction seam: these pins are about the CACHE, not a store.

    A real `guarded_client` probes the server (`MODULE LIST`) inside its
    constructor — that probe IS the per-request connect this change removes —
    so a cache-identity test must not depend on a reachable graph store.
    """
    built = []

    def factory(base, *args, **kwargs):
        client = _FakeClient(*args, **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(proj_mod, "guarded_client", factory)
    return built


def _lane():
    """The server lane the suite was started with, or skip.

    These pins need a HOST-lane projection, which is what the hosted data plane
    uses; the default pytest lane supplies `TORTOISE_DB_URI` (epic #1647 P4),
    so this is available in CI and skipped only where no server lane exists.
    """
    import os

    uri = os.environ.get("TORTOISE_DB_URI") or ""
    if not uri.startswith(_URI_ERRORS):
        pytest.skip("needs a docker:// TORTOISE_DB_URI server lane")
    return proj_mod.resolve_db_endpoint(uri, "test_shared_conn_probe")


def _projection(graph_name: str, *, endpoint=None):
    ep = endpoint or _lane()
    return proj_mod.FalkorProjection(
        host=ep.host, port=ep.port, username=ep.username,
        password=ep.password, ssl=ep.ssl, graph_name=graph_name,
        skip_health_check=True, ensure_indexes=False)


def test_the_REAL_init_builds_one_client_for_two_projections(fake_clients):
    """THE WIRING, on a box with no server lane — the arm that cannot skip.

    `test_one_client_is_built_for_many_projections` proves the mechanism on a
    real endpoint, but it SKIPS wherever `TORTOISE_DB_URI` is not a `docker://`
    lane, and so does every other arm that names the wiring. Measured: reverting
    `FalkorProjection.__init__`'s host branch to the pre-change
    `guarded_client(FalkorDB, ...)` (and `_db_shared = False`) left this file at
    the SAME `8 passed, 7 skipped` — so on such a box nothing graded the change
    at all, and the per-request transport it removes could come back green.

    This arm enters through the REAL `__init__` with the construction seam faked
    (`fake_clients`), so it runs everywhere and grades the one thing the change
    does: TWO host projections on ONE endpoint build ONE client. It also pins
    the other half of the claim — the graph HANDLE stays per-projection, so
    nothing graph-shaped rode along with the shared connection.
    """
    first = proj_mod.FalkorProjection(
        host="shared-conn-fake", port=6379, password="pw",
        graph_name="test_shared_conn_wiring_one",
        skip_health_check=True, ensure_indexes=False)
    second = proj_mod.FalkorProjection(
        host="shared-conn-fake", port=6379, password="pw",
        graph_name="test_shared_conn_wiring_two",
        skip_health_check=True, ensure_indexes=False)

    assert len(fake_clients) == 1, (
        f"two projections on ONE endpoint must build ONE client, built "
        f"{len(fake_clients)} — a per-projection `guarded_client(...)` is the "
        f"#10893 defect this file exists to keep out")
    assert first.db is second.db, (
        "the projections share the CACHE's client, not two equal-looking ones")
    assert first.g is not second.g, (
        "the graph handle must stay per-projection: only the CONNECTION is "
        "process-wide, never the graph (#4661)")


def test_one_client_is_built_for_many_projections(monkeypatch):
    """THE MECHANISM. N projections on one endpoint build ONE graph client."""
    ep = _lane()
    built = []
    real = proj_mod.guarded_client

    def counting(*args, **kwargs):
        client = real(*args, **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(proj_mod, "guarded_client", counting)
    projections = [_projection(f"test_shared_conn_many_{i}", endpoint=ep)
                   for i in range(5)]
    assert len(built) == 1, (
        f"one endpoint must build ONE connection, built {len(built)} — a "
        f"per-request client is the #10893 defect")
    assert len({id(p.db) for p in projections}) == 1
    # …and the projections really are DISTINCT objects on that one client
    assert len({id(p) for p in projections}) == 5


def test_a_shared_client_serves_a_later_projection_after_an_earlier_close():
    """The second request must not have to rebuild the transport.

    CAUSAL, not a wall clock: the SOCKET OBJECT identity across the pair. If
    `close()` reached the shared pool it would `disconnect()`, every live
    connection's `_sock` would be None, and the next checkout would have to
    build a NEW socket — which is precisely the per-request transport setup
    this change removes. So the assertion is that the pool still holds the very
    same socket after a projection on it was closed.
    """
    ep = _lane()
    first = _projection("test_shared_conn_seq", endpoint=ep)
    # ⛔ `GRAPH.RO_QUERY` REFUSES AN EMPTY KEY ("Invalid graph operation on
    # empty key"), and this projection is built with `ensure_indexes=False`, so
    # nothing else creates the graph. The plain `.query` used to create it as a
    # side effect; `ro_query` cannot, which reddened this test on a FRESH lane
    # (it passed on a dev box only because an earlier run had left the key
    # there). The explicit `GRAPH.QUERY` keeps the creation and stays off the
    # CI ratchet's untyped `.query` receiver count.
    first.g.execute_command("GRAPH.QUERY", "test_shared_conn_seq", "RETURN 1")
    client = first.db
    pool = client.connection.connection_pool
    conn = pool.get_connection()
    socket_before = conn._sock
    pool.release(conn)
    assert socket_before is not None

    first.close()

    second = _projection("test_shared_conn_seq", endpoint=ep)
    assert second.db is client, "the same client must serve the second request"
    conn2 = pool.get_connection()
    try:
        assert conn2._sock is socket_before, (
            "closing a projection disconnected the shared pool: the next "
            "request rebuilt the transport (#10893)")
    finally:
        pool.release(conn2)


def test_each_projection_still_selects_its_own_graph():
    """Sharing the CONNECTION must not share the GRAPH.

    The cache key deliberately omits the graph name, so the tenancy isolation
    has to be carried by the per-projection `select_graph(graph_name)`.
    """
    ep = _lane()
    a = _projection("test_shared_graph_alpha", endpoint=ep)
    b = _projection("test_shared_graph_beta", endpoint=ep)
    assert a.db is b.db, "the connection is shared"
    assert a.g.name == "test_shared_graph_alpha"
    assert b.g.name == "test_shared_graph_beta"
    assert a.g is not b.g


def test_closing_a_projection_leaves_the_shared_pool_open(monkeypatch):
    """A per-request close must NOT disconnect a pool other requests are using.

    `close()` is a pool `disconnect()`. If it ran on a shared client, every
    in-flight request's socket would be dropped and the next request would
    rebuild the transport — the defect, one request later.
    """
    ep = _lane()
    closes = []
    a = _projection("test_shared_close_probe", endpoint=ep)
    monkeypatch.setattr(a.db, "close", lambda *args, **kw: closes.append(1))
    b = _projection("test_shared_close_probe", endpoint=ep)
    a.close()
    assert closes == [], "a shared connection must not be closed by a projection"
    # …while the OTHER half of close() still runs: the projection is inert.
    assert a._closed is True
    assert b._closed is False


def test_a_client_the_projection_owns_is_still_closed(monkeypatch):
    """The skip is CONDITIONAL — an own-client projection still closes it.

    Without this, 'never close the db' would pass the test above and leak the
    embedded lane's redislite daemon.
    """
    from tortoise.monitoring import metrics  # noqa: F401  (import sanity)
    ep = _lane()
    closes = []
    p = _projection("test_shared_close_control", endpoint=ep)
    p._db_shared = False            # the embedded / own-client shape
    monkeypatch.setattr(p.db, "close", lambda *args, **kw: closes.append(1))
    p.close()
    assert closes == [1]


def test_an_over_cap_projection_closes_its_own_client(monkeypatch):
    """END-TO-END ownership: an uncached client is the projection's to close.

    Pins the rule at the seam the previous test pins at the cache: with the cap
    at 0 nothing is published, so `close()` must still disconnect. A host branch
    that marked itself shared unconditionally left this green-only-by-luck (the
    close simply never ran) and leaked the pool until GC.
    """
    ep = _lane()
    monkeypatch.setattr(proj_mod, "_SHARED_SERVER_CLIENTS_CAP", 0)
    closes = []
    p = _projection("test_shared_conn_over_cap", endpoint=ep)
    assert getattr(p, "_db_shared", False) is False, (
        "an uncached client must not be marked shared")
    monkeypatch.setattr(p.db, "close", lambda *args, **kw: closes.append(1))
    p.close()
    assert closes == [1], "an uncached client must be closed by its projection"


def test_a_different_credential_never_shares_a_connection(fake_clients):
    """A pool is authenticated at connect time — two passwords must not meet.

    The dangerous direction: with the password out of the key, the second
    tenant's queries would run on a connection opened with the FIRST's
    credential.
    """
    one = proj_mod.shared_server_client("graph.example", 6379,
                                        username="u", password="one", ssl=True)
    two = proj_mod.shared_server_client("graph.example", 6379,
                                        username="u", password="two", ssl=True)
    assert one is not two
    assert proj_mod.shared_server_client(
        "graph.example", 6379, username="u", password="one", ssl=True) is one


def test_a_different_socket_bound_never_shares_a_connection(monkeypatch, fake_clients):
    """A different read bound is a different connection (#2969's property)."""
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "10")
    short = proj_mod.shared_server_client("graph.example", 6379, ssl=True)
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "120")
    long = proj_mod.shared_server_client("graph.example", 6379, ssl=True)
    assert short is not long


def test_the_read_only_consumer_leaves_the_bounds_it_is_handed_untouched():
    """#10893 — the key consumer must not STRIP the dict the client then spreads.

    ⛔ THIS IS THE ONE THING A STATIC SCAN CANNOT PROVE, so it is measured rather
    than asserted by shape. `shared_server_client` hands the SAME dict to
    `_shared_server_client_key(...)` and then spreads it into the constructor, so
    a consumer that popped `socket_timeout` instead of copying would leave the
    client unbounded — a `recv()` that parks forever on a stalled server
    (#3065) — while every structural guard stayed green. Review cycle 9 measured
    exactly that on a mutated copy of the real module.

    The bound is therefore graded BEHAVIOURALLY on the REAL function: the
    argument must come back carrying every key it went in with.
    """
    from tortoise.projection import (
        _DB_SOCKET_TIMEOUT_DEFAULT,
        _bounded_server_socket_kwargs,
        _shared_server_client_key,
    )

    bounds = _bounded_server_socket_kwargs()
    before = dict(bounds)
    assert bounds.get("socket_timeout") == _DB_SOCKET_TIMEOUT_DEFAULT, (
        "precondition: the resolver produces a bounded read, else this arm proves nothing")

    # ⛔ GRADE EVERY CREDENTIAL AXIS, NOT ONE ARGUMENT SHAPE (review cycle 10,
    # MEASURED): calling only with `username=None, password=None, ssl=False` let a
    # consumer that strips the bound ONLY on the credentialed path pass — the mutant
    # gated its `pop` on `password` and this arm stayed green while the client received
    # `{}`. So the grid is exercised, and the bound is asserted after EVERY call.
    for _ssl in (False, True):
        for _user, _pw in ((None, None), ("u", "p"), (None, "p")):
            _bounds = dict(before)
            _shared_server_client_key("h", 6379, _user, _pw, _ssl, _bounds)
            assert _bounds == before, (
                f"`_shared_server_client_key` MUTATED the dict on the credentialed "
                f"path (ssl={_ssl}, username={_user!r}, password={'set' if _pw else None}) "
                "— the client spreads this SAME dict, so the connection would carry no "
                "read bound (#3065: an unbounded recv() parks forever)")

    assert bounds == before, (
        "`_shared_server_client_key` MUTATED the dict it was handed — the client is "
        "constructed from the same dict, so anything popped here is a bound the "
        "connection does not carry (#3065: an unbounded recv() parks forever)")
    assert "socket_timeout" in bounds, (
        "the read bound specifically must survive the key computation")


def test_the_key_and_the_client_come_from_ONE_bounds_read(monkeypatch, fake_clients):
    """⛔ ONE RESOLUTION, or the cache key describes a client nobody got.

    `_shared_server_client_key`'s docstring states the invariant: the key and
    the constructor are derived from ONE `_bounded_server_socket_kwargs()` read,
    because two reads can straddle an env change and key an entry on bounds the
    client does not carry — a caller asking for the 10 s bound is then served a
    120 s client, which is exactly the #2969 property the key exists to enforce.

    A cut of this fix resolved the bounds twice (once for the key, once inline
    at the construction site) to satisfy a static scan's text match, so this arm
    grades the BEHAVIOUR the docstring promises rather than the scan's spelling.
    The resolver is made to alternate between two values per call: a second read
    is therefore observable as (a) a call count above one, and (b) a client
    built with the value the key did not use.
    """
    calls = []

    def alternating():
        calls.append(len(calls))
        return {"socket_timeout": 10 if len(calls) == 1 else 120}

    monkeypatch.setattr(proj_mod, "_bounded_server_socket_kwargs", alternating)
    client = proj_mod.shared_server_client("graph.example", 6379, ssl=True)

    assert len(calls) == 1, (
        f"the socket bounds were resolved {len(calls)} times for ONE client; the "
        "cache key may describe bounds the client does not carry")
    assert client.kwargs["socket_timeout"] == 10, (
        "the client was built with the SECOND read's bounds while the key was "
        "computed from the first — two reads straddled, which is the "
        "invariant `_shared_server_client_key` records")


def test_the_retry_policy_does_not_split_the_key(monkeypatch):
    """Regression pin: the key must not embed a live object's ADDRESS.

    The first shape of this fix keyed on `str()` of the `Retry` object, whose
    default repr embeds its memory address — so every call produced a fresh
    key, the cache missed every time, and the measured transport count stayed
    at 1.00/request.

    ⛔ TWO CALLS IN A ROW DO NOT PIN THIS. CPython reuses a freed object's
    address, so a reverted key returns two EQUAL strings most of the time
    (measured: 96/300, 290/300 and 97/300 across three processes — a pin that
    passes on the revert two times in three). The pin below holds EIGHT live
    policies at once, so their addresses are necessarily distinct, and it grades
    the structural invariant directly: an address carries `0x`, a policy does
    not.
    """
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "10")
    holders = [proj_mod._no_server_retry() for _ in range(8)]
    keys = set()
    for retry in holders:                    # all eight stay alive in `holders`
        socket_kwargs = proj_mod._bounded_server_socket_kwargs()
        socket_kwargs["retry"] = retry
        keys.add(proj_mod._shared_server_client_key(
            "graph.example", 6379, "u", "p", True, socket_kwargs))
    assert len(keys) == 1, (
        "the key embeds a live object's address: eight identical retry "
        "POLICIES produced more than one key")
    assert "0x" not in repr(next(iter(keys))), (
        "the key carries a memory address (`0x...`) — that is the defect this "
        "pin exists for")


def test_the_cache_key_carries_no_plaintext_credential():
    """The password reaches the key as a digest, never as itself."""
    key = proj_mod._shared_server_client_key("h", 1, "u", "hunter2", True)
    assert "hunter2" not in repr(key)


def test_the_cache_cap_falls_back_to_a_fresh_client_instead_of_evicting(monkeypatch, fake_clients):
    """Past the cap behaviour is the OLD one — never an eviction.

    Evicting would disconnect a pool that in-flight requests are using, so the
    over-cap direction degrades to 'no sharing': what shipped before.
    """
    monkeypatch.setattr(proj_mod, "_SHARED_SERVER_CLIENTS_CAP", 1)
    first = proj_mod.shared_server_client("graph.example", 6379, ssl=False)
    assert proj_mod.shared_server_client("graph.example", 6379,
                                         ssl=False) is first
    over_cap = proj_mod.shared_server_client("graph.example", 6380, ssl=False)
    assert over_cap is not first
    # ⛔ THE PIN THIS TEST EXISTS FOR: past the cap nothing is PUBLISHED — a
    # second call for the over-cap endpoint builds ANOTHER client. (Deleting the
    # cap guard entirely left the first cut of this test green: every assertion
    # above holds for a cached 6380 too, which is the vacuous shape.)
    assert proj_mod.shared_server_client("graph.example", 6380,
                                         ssl=False) is not over_cap
    assert len(proj_mod._SHARED_SERVER_CLIENTS) == 1
    # the cached entry survives: an over-cap endpoint never displaces a live one
    assert proj_mod.shared_server_client("graph.example", 6379,
                                         ssl=False) is first


def test_two_endpoints_construct_CONCURRENTLY_never_serialised(monkeypatch):
    """The lock must not be held across the vendor constructor (P1, cycle 1).

    `guarded_client(...)` -> `FalkorDB.__init__` -> `Is_Sentinel` ->
    `conn.info(section="server")` is a REAL round trip bounded by
    `socket_timeout` (10 s by default, 120 s on the eval lane). Holding the
    cache lock across it serialises every host-lane construction in the process
    behind ONE slow endpoint — including constructions for a DIFFERENT one.

    CAUSAL, not a wall clock: a two-party BARRIER inside the fake constructor.
    If the two threads can be inside the constructor at the same time the
    barrier releases them; if the lock is held across it, the second thread can
    never arrive and the barrier breaks.
    """
    import threading

    # 30 s, not 5: a barrier TIMEOUT is indistinguishable from the defect
    # this pins (the lock held across the constructor), so a loaded shard
    # must not be able to turn slowness into a false red.
    barrier = threading.Barrier(2, timeout=30.0)
    breaches = []

    def factory(base, *args, **kwargs):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            breaches.append(1)
        return _FakeClient(*args, **kwargs)

    monkeypatch.setattr(proj_mod, "guarded_client", factory)
    errors = []

    def call(port):
        try:
            proj_mod.shared_server_client("graph.example", port, ssl=False)
        except Exception as exc:               # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=call, args=(6379,)),
               threading.Thread(target=call, args=(6380,))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(45)
    assert not errors, errors
    assert breaches == [], (
        "a construction for one endpoint blocked a construction for another: "
        "the cache lock is held across the vendor constructor")


def test_an_uncached_client_is_not_marked_shared(monkeypatch, fake_clients):
    """Ownership follows the CACHE, not the code path.

    An over-cap client has no exit hook holding it, so it must keep the
    pre-change `close()`; marking it shared skipped that close and leaked the
    pool until GC.
    """
    monkeypatch.setattr(proj_mod, "_SHARED_SERVER_CLIENTS_CAP", 0)
    uncached = proj_mod.shared_server_client("graph.example", 6379, ssl=False)
    assert getattr(uncached, proj_mod._SHARED_CLIENT_MARKER, False) is False
    monkeypatch.setattr(proj_mod, "_SHARED_SERVER_CLIENTS_CAP", 16)
    cached = proj_mod.shared_server_client("graph.example", 6380, ssl=False)
    assert getattr(cached, proj_mod._SHARED_CLIENT_MARKER, False) is True


def test_an_unmarkable_proxy_client_is_owned_by_its_projection(monkeypatch):
    """A `__slots__` proxy over a FABRICATING client must read as UNSHARED.

    Cycle 3: `cypher_guard._GuardedClientProxy` forwards EVERY attribute to the
    wrapped client through `__getattr__`, so a duck-typed client that fabricates
    attributes (an unspecced `MagicMock`, the shape the seam documents) makes the
    marker "exist" — and `bool(<Mock>)` is True. A projection on such a client
    read an UNCACHED, projection-owned client as SHARED and never closed it:
    the leak the marker exists to prevent, through a different door.

    CAUSAL: the projection is built through the real seam and the assertion is
    the ownership flag itself. `bool(...)` reds this test; `is True` passes it.
    """
    from unittest import mock

    from tortoise.cypher_guard import _GuardedClientProxy

    class _FabricatingClient:
        """Every attribute "exists" — what a proxy over a duck-typed client does.

        `_t_close` is pinned to None ON THE CLASS so `close()` reaches the real
        `close` below instead of a fabricated mock (which would grade nothing).
        """

        _t_close = None

        def __init__(self):
            self.closed = False

        def __getattr__(self, name):
            return mock.MagicMock(name=name)

        def select_graph(self, name):
            return mock.MagicMock(spec=["query"])

        def close(self):
            self.closed = True

    inner = _FabricatingClient()
    # `guarded_client(non_class)` returns a FACTORY that CALLS the base, so the
    # proxy is built directly here to keep `inner` itself the wrapped client.
    monkeypatch.setattr(proj_mod, "guarded_client",
                        lambda base, *a, **kw: _GuardedClientProxy(inner))
    p = _projection("test_shared_conn_proxy", endpoint=_lane())
    assert type(p.db).__name__ == "_GuardedClientProxy", (
        "the seam did not return the proxy this test is about")
    assert p_mod_cached() == 0, "an unmarkable client must not be published"
    assert p._db_shared is False, (
        "the marker was read as truthy off a fabricating __getattr__ — an "
        "uncached client would be leaked")
    p.close()
    assert inner.closed is True, "an uncached proxy client must be closed"


def p_mod_cached() -> int:
    return len(proj_mod._SHARED_SERVER_CLIENTS)


def test_reset_closes_what_it_forgets(fake_clients):
    """The test seam disconnects, so a swapped store really gets a new client."""
    client = proj_mod.shared_server_client("graph.example", 6379, ssl=False)
    proj_mod.reset_shared_server_clients()
    assert client.closed is True, "reset must disconnect what it forgets"
    assert proj_mod.shared_server_client("graph.example", 6379,
                                         ssl=False) is not client


def test_a_forked_child_gets_its_own_lock_and_no_inherited_clients(fake_clients):
    """⛔ FORK SAFETY: a child must not inherit a HELD lock or the parent's pool.

    `fork()` copies the address space but not the threads, so a `threading.Lock`
    held by another thread at fork time stays HELD in the child with nobody to
    release it — the child's first host-lane projection would block forever. The
    cached clients are the mirror hazard: they are the parent's pooled sockets,
    and the child must neither reuse them nor close them.

    The hook's BODY is exercised directly here, and this arm earns its place for
    the one thing a real fork cannot assert from the parent: that the parent's
    client was NOT closed. (`after_in_child` is exactly what CPython invokes in
    the child, so calling it here runs the same code path on the same state.)
    The arm below this one grades the REGISTRATION, which needs a real fork.
    """
    parent_client = proj_mod.shared_server_client("graph.example", 6379, ssl=False)
    parent_lock = proj_mod._SHARED_SERVER_LOCK
    # Hold the lock while the child would fork — the exact state that deadlocks
    # a child whose hook does nothing.
    parent_lock.acquire()
    try:
        proj_mod._reinit_shared_server_state_after_fork()
        assert proj_mod._SHARED_SERVER_LOCK is not parent_lock, (
            "the child kept the parent's lock object; a lock held at fork time "
            "stays held forever in the child")
        assert proj_mod._SHARED_SERVER_CLIENTS == {}, (
            "the child inherited the parent's cached clients — those are the "
            "PARENT's pooled sockets")
        # A child must acquire its own lock immediately (no deadlock) ...
        assert proj_mod._SHARED_SERVER_LOCK.acquire(timeout=1.0), (
            "the child's lock is already held — this is the fork deadlock")
        proj_mod._SHARED_SERVER_LOCK.release()
        # ... and must NOT have closed the parent's client on the way.
        assert parent_client.closed is False, (
            "the child closed the parent's pooled client; closing belongs to "
            "the process that built it")
    finally:
        parent_lock.release()


def test_a_REAL_fork_gives_the_child_a_usable_lock(fake_clients):
    """⛔ THE WIRING, GRADED BY ACTUALLY FORKING — nothing weaker works.

    Two earlier cuts of this arm were false PASSes, both measured by a reviewer:
    `callable(hook)` is true with the registration deleted, and a
    `_FORK_HOOK_REGISTERED` flag is set by its OWN statement inside the same
    `if`, so deleting only the `os.register_at_fork(...)` line leaves the flag
    True. Neither can observe a fork, and CPython exposes no reader for the
    registered hooks — so the arm FORKS.

    The lock is held across the fork, which is the state that deadlocks a child
    whose hook is missing. The child acquires it with a timeout and reports via
    its exit code; a missing registration makes it time out and exit non-zero.
    `os._exit` in the child is deliberate: no pytest teardown, no double-report.
    """
    import os

    if not hasattr(os, "fork"):                 # pragma: no cover - platform
        pytest.skip("no fork on this platform")

    proj_mod.shared_server_client("graph.example", 6379, ssl=False)
    # Hold the lock across the fork — the exact state the hook exists to fix.
    proj_mod._SHARED_SERVER_LOCK.acquire()
    try:
        pid = os.fork()
        if pid == 0:                             # CHILD
            try:
                ok = proj_mod._SHARED_SERVER_LOCK.acquire(timeout=5.0)
                if ok:
                    proj_mod._SHARED_SERVER_LOCK.release()
                os._exit(0 if ok else 1)
            except BaseException:                # pragma: no cover - fatal in child
                os._exit(2)
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
    finally:
        proj_mod._SHARED_SERVER_LOCK.release()

    assert code == 0, (
        f"the forked child could not acquire the lock (exit {code}) — the "
        "`after_in_child` hook is NOT REGISTERED, so the child inherited the "
        "parent's HELD lock with no thread left to release it, and its first "
        "host-lane projection would block forever")

    # The map must be emptied in the child, and the parent's client left ALONE.
    # A second fork reports those two facts the same way.
    pid = os.fork()
    if pid == 0:                                 # CHILD
        try:
            empty = proj_mod._SHARED_SERVER_CLIENTS == {}
            os._exit(0 if empty else 1)
        except BaseException:                    # pragma: no cover
            os._exit(2)
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    assert code == 0, (
        "the forked child still holds the PARENT's cached clients — those are "
        "the parent's pooled sockets and the child must not reuse them")


def test_the_fork_hook_is_importable_and_owned_by_this_module():
    """A rename would silently drop the import-time registration.

    ⛔ THIS ARM DOES NOT GRADE REGISTRATION, and its name no longer says it does.
    `callable(hook)` is true with the registration removed, which is precisely
    why the arm above must really fork; this one only catches a rename (the hook
    is bound by name at import time) and a hook that is not this module's own.
    """
    import os

    if not hasattr(os, "register_at_fork"):
        pytest.skip("no fork on this platform")
    assert callable(proj_mod._reinit_shared_server_state_after_fork), (
        "the after_in_child hook is not importable — it is registered at import "
        "time, so a rename here silently drops the registration")
    assert proj_mod._reinit_shared_server_state_after_fork.__module__ == (
        proj_mod.__name__), (
        "the hook is not the module's own function — registration would be a "
        "no-op for this module's state")
