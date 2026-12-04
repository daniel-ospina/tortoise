# 2026-12-04 — #10893: one graph CONNECTION per process, not per request

## The measured defect

The hosted data plane builds a fresh `TortoiseSDK` per request
(`hosted_api._data_sdk` → `_make_sdk`), so each request built its own graph
client and paid a full TRANSPORT SETUP: `ssl.create_default_context()` →
`load_default_certs()` (re-parsing the 297-file system CA bundle on the TLS
lane), a TCP connect, a TLS handshake and the `Is_Sentinel` INFO — before it
could run a single query.

Two independent measurements, both on this defect:

1. **The deployed box's own loop-block sampler** captured the stack on the single
   event loop: `client.py:718 execute_command` → `connection.py:1006
   connect_check_health` → `connection.py:2015 _wrap_socket_with_ssl` →
   `ssl.py:712 create_default_context` → `ssl.py:534 load_default_certs`, at
   `loop_age_s: 5.436` (`/health` → `loop_blocks.last`, 2026-12-04T03:14:47Z).
   Every concurrent request waits behind one CA re-parse.
2. **The per-connection cost**, measured on the deployed redis version (7.4.1,
   `connection.py:2015`): `create_default_context()` re-parses the bundle per
   connection; there is no `ssl_context` kwarg to inject a cached one. Under CPU
   quotas that bracket a Fly `shared` 2x machine: 6.4 ms at 2.0 cpus, 14.4 p50 /
   92 p95 at 0.2, 93 p50 / 186 p95 at 0.125.

Multiplier, measured on the seam: **one new TLS transport per request** (9
commands per request, but one connect).

## The change

`tortoise/projection/__init__.py`, the ONE client-construction home:

- `shared_server_client(host, port, username, password, ssl)` — a process-wide
  cache of the vendor client (and therefore its connection pool). Key =
  endpoint + credential DIGEST + ssl + resolved socket bounds + retry policy.
  The graph name is deliberately NOT in the key.
- the host branch builds through it and sets `_db_shared` FROM THE CLIENT'S
  MARKER, so only a client the cache actually published outlives its
  projection; `close()` leaves such a pool OPEN (a per-request `disconnect()`
  would drop other requests' sockets). One `atexit` hook drains the map.
- a client whose class cannot hold an attribute (`cypher_guard`'s
  `_GuardedClientProxy` carries `__slots__`, used when the seam is handed a
  duck-typed factory) is NOT cached — the marker is the ownership claim, and
  publishing an unmarkable client would both leak it and raise inside every
  construction.
- the constructor spreads a local named `socket_kwargs`, because the #3065
  static scan recognises a bounded construction only by a literal
  `socket_timeout=` or a `**` spread whose source names `socket_kwargs`; the
  value is still the resolver's single output.
- **the constructor runs OUTSIDE the cache lock.** `guarded_client(...)` →
  `FalkorDB.__init__` → `Is_Sentinel` → `conn.info(section="server")` is a real
  round trip bounded by `socket_timeout` (10 s; 120 s on the eval lane), so a
  lock held across it would serialise every host-lane construction in the
  process behind one slow endpoint — a global stall introduced by a latency
  fix. Racing misses both build and one is discarded.
- cap 16: past it a new endpoint is NOT cached — the pre-change behaviour,
  including OWNERSHIP (an uncached client is closed by its projection) —
  rather than evicting a pool that in-flight requests are using.
- `reset_shared_server_clients()` test seam.

## What is NOT shared (and is pinned)

- **the graph** — each projection still selects its own handle from the shared
  client; a tenancy test asserts two tenants get different handles on one client;
- **the credential** — a pool is authenticated at connect time, so the password
  is a key component (as a digest);
- **the socket bound** — a client built under another lane's `socket_timeout`
  must not serve it (#2969's property).

## Residual this change introduces, stated rather than implied

The pool KEEPS the sockets it opens. Pre-change every request opened one and
dropped it at request end; now one `ConnectionPool` per endpoint retains every
connection up to the process's peak concurrency for the life of the process
(redis-py keeps released connections in `_available_connections`; only the
`atexit` hook disconnects them). `max_connections` is left at redis-py's
default, so the bound is the hosted lane's own concurrency (the `graph` offload
pool width), not a number this change sets. That is a real reduction in
connection churn and a real increase in held sockets, and FalkorDB Cloud plans
cap connections — so if a deployment's concurrency ceiling ever exceeds its
plan's connection allowance, the place to fix it is one `max_connections` in
`shared_server_client`, NOT a narrower cache. Not pinned by a test: no
measurement of the plan's allowance exists here.

## Precedent, not a reversal

This is the discipline #4661 recorded for the registry probe: *"Only the
CONNECTION is cached — the LISTING never is."* No budget is touched
(`VECTOR_LEG_BUDGET_MS` unchanged), no leg is skipped, nothing degrades to
keyword-only (the owner's 2026-12-03 ruling), and #11691/#6851/#10296 are
untouched.

## Measurement (local, real `rediss://` lane)

16 sequential requests and 3 × 16-way concurrent bursts, base `82abff16` vs this
branch: transports per request 1.00 → 0.00 (bursts 2–3), CA parses 16/16 → 0,
burst p50 160–253 ms → 68–73 ms. The CA-parse share of the production saving is
the separately measured 93–186 ms under the prod CPU quota; the end-to-end
production number stays UNMEASURED until this deploys.
