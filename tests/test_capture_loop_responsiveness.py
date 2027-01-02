"""#3060 (P0) — the capture path must never block the event loop.

The outage this file pins: the v2 extraction ran SYNCHRONOUSLY inside the
``async def`` /v1/sessions handler. On a stalled provider call it blocked in
``extractor_v2._call_once``'s ``t.join(timeout=deadline_s)`` — up to the
token-scaled ``_scaled_deadline(600, max_tokens)`` (~819s at a 16K budget,
per retry). That froze the SINGLE event loop, so:

1. ``/health`` went unanswered → Fly's HTTP check went critical
   (``context deadline exceeded``);
2. ``tortoise-y4mjjq`` runs one machine, so the proxy found no healthy
   candidate and dropped ALL traffic
   (``[PR01] no known healthy instances found for route tcp/443``);
3. every dashboard boot call (``/v1/user/identity``, ``/v1/organizations``,
   ``/v1/onboarding/state``) failed together → the user-visible
   "Failed to fetch".

One slow model call took down the whole product — not just the capture.

Diagnosis evidence (issue #3060): ``py-spy dump`` showed the event-loop
thread itself parked in ``_wait_for_tstate_lock`` ← ``join`` ← ``_call_once``
← … ← ``capture_session``; while hung the process was idle (0% CPU, 3.0 GB
RAM free, 21/10240 fds, 8% disk) and TCP :8000 still accepted, so it was the
app, not the proxy or the network.

The tests below assert the INVARIANT (other requests keep being served while
a capture is stalled) — a future refactor that reintroduces a blocking call on
the loop fails here regardless of shape. (One deliberate exception pins the
implementation the invariant depends on: the capture pool's thread-name prefix
in the mechanism test. The second exception this file used to carry — the
`/health` probe actually running in the liveness test — was REMOVED by #2850,
which made the handler collect NO request-path I/O; asserting the probe ran
would now pin the superseded design rather than the guarantee. See that test.)
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import os
import threading
import time
from contextlib import suppress
from functools import partialmethod
from pathlib import Path

import httpx
import pytest

from tests._verdict import require_answered, verdict_async_client

# Hosted-surface tests reuse test_hosted_api's authenticated TestClient
# fixture (temp-DB SDK patching + the session-recording consent seed), which
# also installs the module-level env (pepper/encryption key) on import.
from tests.test_hosted_api import (
    TEST_ORG_ID,
    TEST_TEAM,
)
from tests.test_hosted_api import (
    client as client,
)
from tortoise.sdk import TortoiseSDK


def _verdict_async_client(app, **kwargs):
    """#8582: the async client seam for this module.

    These responsiveness tests build their own `httpx.AsyncClient` around an
    ASGI transport (so they can drive concurrent requests and tick a loop),
    rather than going through the `client` fixture `tests.test_hosted_api`
    provides. The seam is the construction: a transport wait-bound refusal
    (#3834) reaching ANY read bound from one of these clients is a NON-ANSWER —
    INCONCLUSIVE, never the `assert 504 == 200` FAIL the #8000 lane measured 16
    of in this file.
    """
    return verdict_async_client(app, **kwargs)


# A stall long enough to be unambiguous, short enough to keep CI quick.
STALL_S = 4.0
# Secondary signal: a blocked extraction shows up as one ~STALL_S interval
# inside the stall window. Deliberately loose — the PRIMARY signal (tick count)
# is what discriminates; a red CI from a >2s scheduler/GC gap would cost far
# more than this redundancy is worth (review finding).
LOOP_BUDGET_S = 3.0
# Primary signal: ticks the loop managed INSIDE the stall window. A blocked
# loop yields 0 (the next tick can only happen once the freeze releases); a
# free loop yields ~STALL_S/0.05 ≈ 80.
MIN_TICKS_IN_STALL = 10
# Bound on the wait for the fake to report that the capture entered its stall,
# before the /health probe is issued (the liveness test below). Generous and
# only reached on the failure path: the endpoint's pre-stall synchronous setup
# is legitimately slow on a loaded runner (measured ~4.75s for a max-size
# 500-turn capture, #3086), and a capture that never starts must fail on the
# `"entered" in state` assertion rather than hang the suite.
STALL_START_WAIT_S = 60.0
# NOTE: this endpoint ALSO does bounded synchronous graph work on the event
# loop (turn upserts, session MERGE, tenant-vocab build). That is a SEPARATE,
# tracked defect — measured at ~4.75s for a max-size 500-turn capture (#3086)
# — and is deliberately not what this file measures: these tests pin the
# extraction (unbounded, provider-dependent) and the liveness-pool isolation.

_REPO_ROOT = Path(__file__).resolve().parent.parent

_CONV = [
    {"role": "user",
     "content": "The database schema needs normalization before the release."},
    {"role": "assistant",
     "content": "Agreed — I'll write the migration this week."},
]

# A second, distinct session (the capacity-limit test must not be a replay).
_OTHER_CONV = [
    {"role": "user",
     "content": "We should split the billing service out of the monolith."},
    {"role": "assistant",
     "content": "I'll draft the extraction boundary next week."},
]

# A harness name makes the team-visible last-error key exist (no-harness
# captures register none), so the capacity test can prove a 429 is not
# recorded as a team capture failure.
_HARNESS = "claude"


@pytest.fixture(autouse=True)
def llm_extraction_provider(monkeypatch):
    """Offline mock seam (#822) — no network; the v2 seam is patched per test."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)


@pytest.fixture(autouse=True)
def _reset_capture_in_flight():
    """The in-flight counter is a module global: a leak in one test would make
    the NEXT test's first capture 429 (cross-test ordering coupling)."""
    import tortoise.hosted_api as ha_mod

    ha_mod._CAPTURE_IN_FLIGHT = 0
    ha_mod._CAPTURE_SESSIONS.clear()
    ha_mod._CAPTURE_UNPERSISTED_ABANDONS.clear()
    yield
    ha_mod._CAPTURE_IN_FLIGHT = 0
    ha_mod._CAPTURE_SESSIONS.clear()
    ha_mod._CAPTURE_UNPERSISTED_ABANDONS.clear()


@pytest.fixture(autouse=True)
def _no_background_retention_sweep(monkeypatch):
    """Keep the boot/periodic EVENT-RETENTION sweep out of every row's window.

    ⛔ MEASURED (#14707 rebase): `_run_boot_sweeps` arms `_sweep_events` on a
    `monitoring` daemon worker when an app lifespan starts, and that sweep
    iterates `_iter_registered_orgs()` and opens `_org_sdk(org["org_id"],
    namespace=…)` for EACH one — including the org these rows are counting
    `_org_sdk` calls on. It therefore runs CONCURRENTLY with a capture and lands
    inside a counting window whenever the worker thread gets scheduled there,
    which is what red the two `#14086` checkpoint rows:
    `test_the_capture_completion_gate_reads_the_org_DEFAULT_graph_not_the_capture_graph`
    and `test_a_graph_bound_capture_skips_the_org_level_checkpoint_entirely` read
    the sweep's call as a second DEFAULT-graph request (the stub answers the
    org's id, so the sweeper gets the sentinel handle too).

    ⛔ IT IS TIMING-DEPENDENT, NOT A REGRESSION: both rows pass when this file
    runs alone and red when a long real-engine file (e.g.
    `tests/test_capture_intake.py`) runs first — reproduced on this PR's own
    PRE-rebase head, so the race predates the rebase.

    ⛔ THIS IS NOT A LENIENT ASSERTION. Retention is not what any row in this
    file measures — no needle here asserts on the sweep (grep: zero references
    before this fixture) — and the discrimination the two checkpoint rows exist
    for is untouched: a capture on an ORG-WIDE credential must still ask
    `_org_sdk` exactly once (and get the sentinel), a GRAPH-BOUND one must ask
    NONE, and restoring `proj` in either half of the checkpoint block still reds
    them. What is removed is an UNRELATED CONCURRENT CALLER in the same window.
    """
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(ha_mod, "_sweep_events", lambda: None)


@pytest.mark.parametrize("mode", ["v2", "m2"])
def test_capture_extraction_runs_off_the_event_loop(client, monkeypatch, mode):
    """The mechanism: the extraction runs in a capture worker, not the loop.

    Both extractor branches are covered — the m2 branch
    (`TORTOISE_SESSION_EXTRACTOR=m2`) had no coverage in this file's first
    revision, so a signature/argument regression there would have gone
    unnoticed.

    A worker thread has no running event loop, so `asyncio.get_running_loop()`
    inside the extraction is the discriminator; the thread NAME additionally
    pins that it ran on the dedicated capture pool rather than the shared
    default executor (the #3060-review starvation path).
    """
    seen: dict[str, object] = {}

    if mode == "m2":
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        target = "_extract_session_llm"
    else:
        monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
        target = "_extract_session_v2"

    def _fake_extract(_self, windowed, session_id, now, **kw):
        try:
            asyncio.get_running_loop()
            seen["ran_on_loop"] = True
        except RuntimeError:
            seen["ran_on_loop"] = False
        seen["thread"] = threading.current_thread().name
        return [], {}

    monkeypatch.setattr(TortoiseSDK, target, _fake_extract)
    r = client.post("/v1/sessions", json={"conversation": _CONV})

    # ⛔ The receipt is served inside a BOUNDED join (#14232), so the extraction
    # starting after the POST returned is correct behaviour, not a failure: on a
    # cold process the first capture pays the model seam's init, the join expires
    # and the ACK is `accepted` while the tail keeps working. Asserting at the
    # POST would measure the join window, not the property under test — measured
    # here as a deterministic red when this file runs FIRST in a fresh process
    # (the model seam cold), green when it runs after another capture suite.
    _deadline = time.monotonic() + 180.0
    while "ran_on_loop" not in seen and time.monotonic() < _deadline:
        time.sleep(0.05)

    assert "ran_on_loop" in seen, (
        f"[{mode}] the extraction never ran within 180 s of the receipt "
        f"({r.status_code}: {r.text[:200]})")
    assert seen["ran_on_loop"] is False, (
        f"[{mode}] the capture extraction ran ON the event loop — a stalled "
        f"model call would freeze /health and take the whole service down "
        f"(#3060)")
    assert str(seen["thread"]).startswith("capture-extract"), (
        f"[{mode}] the extraction ran on {seen['thread']!r}, not the dedicated "
        f"capture pool — long stalls there would occupy the SHARED default "
        f"executor's workers and starve every other ``to_thread`` caller out "
        f"of it (#3060)")


def test_capture_points_estimate_reads_off_the_event_loop(client, monkeypatch):
    """#4625 leg 72: the pre-write points estimate must not run on the loop.

    Before it 402-gates a capture, ``_capture_session_impl`` reads
    ``count_org_usage(org, "points")`` — a SYNC full-graph FalkorDB count — and
    resolves the SDK it passes with ``_data_sdk(org)``, which performs tenancy
    resolution and, for a graph-bound key, an ownership query. Called inline
    from an ``async def`` both park the single event loop on EVERY capture that
    is not a replay AND extracts: a cold or large graph then stalls ``/health``,
    every other route, and the auth middleware sharing that loop — the
    #3718/#2988 class this file's siblings already measure. (The store-only
    lanes skip this gate entirely — ``store_only`` short-circuits the estimate —
    so the blast radius is non-replay *extracting* captures.)

    The discriminator is the thread the count ran on: a worker thread has no
    running event loop. ``count_org_usage`` is patched on its SOURCE module
    because the capture path imports it inside the guard, at call time — so a
    patch that the code path silently bypassed would leave ``ran_on_loop``
    absent and fail on the first assertion rather than passing vacuously.
    """
    seen: dict[str, object] = {}

    import tortoise.quota as quota_mod

    def _fake_count(org_id, resource, sdk=None):
        seen["thread"] = threading.current_thread().name
        try:
            asyncio.get_running_loop()
            seen["ran_on_loop"] = True
        except RuntimeError:
            seen["ran_on_loop"] = False
        # Under the cap on purpose: this test measures WHERE the read ran, and
        # a 402 would end the request before any later leg is exercised.
        return 0

    monkeypatch.setattr(quota_mod, "count_org_usage", _fake_count)
    r = client.post("/v1/sessions", json={"conversation": _CONV})

    assert "ran_on_loop" in seen, (
        "the points estimate never ran "
        f"({r.status_code}: {r.text[:200]})")
    assert seen["ran_on_loop"] is False, (
        f"the capture's points-quota count ran ON the event loop "
        f"(thread {seen['thread']!r}) — a cold or large graph parks every "
        f"other request on the single loop (#4625 leg 72)")


def test_capture_sessions_gate_allowance_read_is_off_the_event_loop(
        client, monkeypatch):
    """#9567 D12 (review round 10): the REST capture gate's allowance fill must
    not run its control-plane read ON the event loop.

    ``_check_capture_limits_off_loop`` (#10133 — the capture door's gate,
    which replaced the vacuous ``sessions`` proxy) FILLS any missing allowance
    key from ``quota.resolve_org_limits`` — a SYNC read (``_orgs_row_fail_soft``
    → ``httpx`` with a retry ladder under schema drift, or
    ``_make_sdk(namespace="registry")`` + a ``Team`` query). Pre-change that
    call did NO I/O at all (every resolver supplies ``max_sessions: None``, so
    ``enforce_org_limit`` returned before counting — the file's own #10133
    note), which is why the new read is easy to leave inline: it runs on EVERY
    REST capture, including the store-only (#3892/#4258) and replay lanes that
    reach it having done no other I/O, and it parks the single uvicorn worker
    for a control-plane round-trip (the #2988/#3498 class).

    The discriminator is the thread the resolver ran on: a worker thread has no
    running event loop. ``resolve_org_limits`` is patched on its SOURCE module
    because the path imports it inside ``carry_resolved_allowances``, at call
    time — so a path that stops calling it leaves ``ran_on_loop`` absent and
    fails on the first assertion instead of passing vacuously.
    """
    seen: dict[str, object] = {}

    import tortoise.quota as quota_mod

    def _fake_resolve(org_id):
        seen["thread"] = threading.current_thread().name
        try:
            asyncio.get_running_loop()
            seen["ran_on_loop"] = True
        except RuntimeError:
            seen["ran_on_loop"] = False
        # NO allowance configured — today's only production state. The read
        # still happens (the fill cannot know a key is absent without asking),
        # which is exactly the cost this test pins as OFF the loop.
        return {"org_id": org_id, "tier": "free"}

    monkeypatch.setattr(quota_mod, "resolve_org_limits", _fake_resolve)
    r = client.post("/v1/sessions", json={"conversation": _CONV})

    assert "ran_on_loop" in seen, (
        "the sessions-door allowance fill never ran "
        f"({r.status_code}: {r.text[:200]}) — this run proves nothing")
    assert seen["ran_on_loop"] is False, (
        f"the capture's allowance fill ran ON the event loop "
        f"(thread {seen['thread']!r}) — a control-plane round-trip (laddered "
        f"under schema drift) parks every concurrent request, including the "
        f"/health check, on the single loop (#2988/#3498)")


def test_capture_sessions_gate_carry_rides_its_own_substrate_lane(
        client, monkeypatch):
    """#9567 round 12 + main-repair (2026-11-04): the capture door's allowance
    CARRY must ride its OWN substrate's pool — the control-plane pool in Supabase
    mode, the graph pool in registry mode — and never the loop's default
    executor. (A carry pinned to ``_cp_offload`` in BOTH modes would be the
    #3718 inversion in the other direction: in registry mode the registry IS the
    graph connection, which is why the assertion below expects ``graph`` here.)

    Sibling of the off-the-loop pin above, and the LANE half of the same rule.
    #9567 round 12 split the gate's two reads by substrate — the carry is a
    control-plane read (``quota.resolve_org_limits``), the count is a graph
    read — and every async door must submit each to the pool ITS OWN substrate
    lives in. The capture door used to submit the pair with
    ``asyncio.to_thread(_check_org_limit, org, "sessions", sdk=sdk)``: the
    loop's DEFAULT executor — the lane ``hosted_api._commit_sync`` and
    ``hosted_api._seed_demo_sync`` already use. That satisfies "off the loop"
    and violates "on its own lane", and it is what made one fault answer with
    two bodies — a control-plane stall on ``/v1/sessions`` returned ``500
    "Quota check failed"`` while the identical stall on ``/v1/points`` returned
    ``503``.

    This pin drives the ROUTE (the off-the-loop pin proves the thread, this one
    proves the pool), so a door that stops reaching the shared seam fails here.

    Mutation this REDs: put the capture door back on
    ``asyncio.to_thread(_check_org_limit, org, "sessions", sdk=sdk)`` — the
    route then never reaches ``_carry_allowances_off_loop`` and neither
    submission below is recorded.
    """
    seen: list[tuple[str, str]] = []

    import tortoise.hosted_api as ha
    from tortoise import quota

    async def _cp(fn, *, op, **_kw):
        seen.append(("cp", op))
        return fn()

    async def _graph(fn, *, op, **_kw):
        seen.append(("graph", op))
        return fn()

    monkeypatch.setattr(ha, "_cp_offload", _cp)
    monkeypatch.setattr(ha, "_graph_offload", _graph)
    monkeypatch.setattr(quota, "resolve_org_limits",
                        lambda oid: {"org_id": oid, "tier": "free"})

    resp = client.post("/v1/sessions", json={"conversation": _CONV})
    assert resp.status_code in (200, 201), resp.text[:300]

    # This lane runs registry/self-host mode, where the registry IS the graph
    # connection (#3718), so BOTH halves ride the graph pool — the pin is that
    # the door reaches the seam at all, in one submission per read, with the
    # carry FIRST. In Supabase mode the same code sends the carry to `_cp_offload`,
    # so the control-plane half is pinned at the seam instead of behind a whole
    # route: ``test_the_points_door_carries_the_allowance_on_the_control_plane_lane``
    # and ``test_the_capture_door_carries_the_allowance_on_the_control_plane_lane``
    # (both in ``tests/test_allowance_gate.py``, one per gated door, mode patched).
    relevant = [(pool, op) for (pool, op) in seen
                if op.startswith("check_capture_limits")]
    assert relevant == [("graph", "check_capture_limits.allowance_carry"),
                        ("graph", "check_capture_limits")], (relevant, seen)


def test_the_capture_door_hands_the_carry_its_own_503_factory(client,
                                                             monkeypatch):
    """#10967: the WIRING half — the DOOR passes its factory down.

    The seam half lives in ``tests/test_allowance_gate.py``
    (``test_the_capture_door_gets_a_capture_shaped_503_not_the_sign_in_copy``):
    that the carry HONOURS a factory it is handed. This is the other half.
    Neither half existed before this change: ``_carry_allowances_off_loop`` had
    no ``unavailable`` parameter at all (so no seam-level test COULD have pinned
    the capture copy) and the door therefore had nothing to pass. ``_cp_offload``
    is what already accepted a factory; the carry never handed it one, which is
    why this route kept rendering a quota stall as a sign-in failure.

    Why a spy rather than the response body: this suite runs
    registry/self-host mode, where the carry legitimately rides the GRAPH pool
    and answers ``_graph_unavailable`` — the Supabase-mode carry (the only leg
    that can emit the sign-in copy) is not buildable behind a whole
    authenticated route here. The body the factory produces is pinned by the
    sibling seam test; this one pins that the capture route reaches it.

    Mutation this REDs: drop ``unavailable=_capture_control_plane_unavailable``
    from the door's ``_check_capture_limits_off_loop`` call and
    ``seen["sessions"]`` is ``[None]``.
    """
    import tortoise.hosted_api as ha

    seen: dict[str, list] = {}
    real = ha._carry_allowances_off_loop

    async def _spy(org, resource, **kwargs):
        seen.setdefault(resource, []).append(kwargs.get("unavailable"))
        return await real(org, resource, **kwargs)

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _spy)

    resp = client.post("/v1/sessions", json={"conversation": _CONV})
    assert resp.status_code in (200, 201), resp.text[:300]
    assert seen.get("sessions") == [ha._capture_control_plane_unavailable], seen


def test_stalled_capture_does_not_freeze_the_event_loop(client, monkeypatch):
    """The invariant: while a capture is stalled, the API keeps answering.

    Every signal is order-independent — each reads observed state (tick
    timestamps, or the fake's own entry/exit events) against the stall window
    the fake records, so none can pass by accident of scheduling:

    * ``ticks_in_stall`` — the PRIMARY signal: ticks the loop completed while
      the extraction was stalled. A blocked loop yields 0, because the next
      tick can only run once the freeze releases. This is immune to the
      sub-second synchronous graph work the endpoint legitimately does.
    * the worst tick interval INSIDE the stall window. Only intervals fully
      inside are considered: setup work before the capture reached the
      extraction is legitimately slow (seconds) on a loaded runner and would
      otherwise be misread as a freeze. A call that blocks for part of the
      stall still shows up here as one long interval.
    * the ``/health`` request is answered while the stall is still OPEN. The
      probe is fired only after the fake signals ENTRY (a shared event, not a
      fixed sleep, asserted at the point it matters — so a run whose probe
      would precede the stall fails instead of proving nothing), and the
      answer is read against the fake's EXIT event. This signal needs no
      cross-thread clock ordering (#3581) — unlike the tick filters above,
      which compare the worker's ``state`` timestamps with loop-sampled ticks
      and are sound because ``time.perf_counter()`` is a process-wide
      monotonic clock read only after the worker completed. The probe must
      still complete inside the stall, whose ``STALL_S`` budget is orders of
      magnitude above the in-memory /health path; a probe that merely queues
      behind a blocking capture fails. The endpoint's pre-stall synchronous
      setup can run for seconds on a loaded runner (and #4304 lengthens it),
      so the probe is issued only after the fake reports the stall has
      STARTED — waiting on the fake's own ENTRY event, not a fixed sleep,
      puts it inside the freeze window by construction and keeps both signals
      measuring what they claim to.

    Mutation check (must stay true): calling the extraction inline
    (`return fn(*args, **kwargs)` instead of dispatching to the pool) makes the
    primary assertion fail (0 ticks in the window); with the tick guard
    neutralized, the health-in-stall guard fails too (measured, #3581) — no
    single signal can be satisfied by a blocking capture. The narrower
    regression of moving it back to the SHARED pool via `asyncio.to_thread`
    still runs off-loop and passes HERE — it is pinned by the pool-name
    assertion in `test_capture_extraction_runs_off_the_event_loop`, which
    fails for both branches (measured).
    """
    from tortoise.hosted_api import app

    state: dict[str, float] = {}
    # Shared entry/exit flags (#3581): observed by the event loop, set by the
    # worker thread running the fake. Used to OPEN the window deterministically
    # and to read whether /health was answered while it was still open — never
    # to compare two clocks sampled in different execution contexts.
    entered_evt = threading.Event()
    exited_evt = threading.Event()

    def _stalled_extract(_self, windowed, session_id, now, **kw):
        state["entered"] = time.perf_counter()
        entered_evt.set()
        time.sleep(STALL_S)  # stand-in for a wedged provider call
        state["exited"] = time.perf_counter()
        exited_evt.set()
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled_extract)

    async def _run():
        ticks: list[float] = []
        stop = {"done": False}

        async def _ticker():
            ticks.append(time.perf_counter())
            while not stop["done"]:
                await asyncio.sleep(0.05)
                ticks.append(time.perf_counter())

        async with _verdict_async_client(app, base_url="http://test") as ac:
            tick = asyncio.create_task(_ticker())
            # Tick FIRST: the ticker must already be mid-sleep when the
            # capture blocks, otherwise a frozen loop would not register.
            await asyncio.sleep(0.05)
            capture = asyncio.create_task(
                ac.post("/v1/sessions", json={"conversation": _CONV}))
            # Issue the probe only once the capture is INSIDE its stall. The
            # endpoint does bounded synchronous setup BEFORE the extraction
            # starts (seconds on a loaded runner — and #4304 lengthens it — the
            # very interval the tick-interval check above excludes). Probing
            # concurrently races that setup: on a slow runner the probe is
            # already answered before the stall begins, so the run proves
            # nothing about liveness (#3060). Waiting on the fake's own ENTRY
            # event (not a fixed sleep, and not the worker's ``state`` dict, so
            # no cross-thread clock ordering is read — #3581) makes the probe
            # land inside the freeze window by construction. Bounded, and it
            # also stops as soon as the capture has SETTLED without reaching
            # the extraction (a fast endpoint error), so a failure here stays
            # fast instead of burning the whole bound before the guard below
            # reports it.
            _stall_deadline = time.perf_counter() + STALL_START_WAIT_S
            while (not entered_evt.is_set()
                   and not capture.done()
                   and time.perf_counter() < _stall_deadline):
                await asyncio.sleep(0.05)
            # Asserted HERE, before the probe: on an exhausted wait the request
            # below would be served BEFORE the stall opened and the run would
            # pass vacuously on the exit-event read (#3581 review) — the
            # unconditional run-validity guard the old ordering assert carried.
            assert entered_evt.is_set(), (
                "the capture never reached the extraction within "
                f"{STALL_START_WAIT_S:.0f}s — the stall window never opened, "
                "so this run proves nothing (#3060)"
                + (
                    " — the capture finished without entering the extraction: "
                    f"{capture.exception() or capture.result()!r}"
                    if capture.done()
                    else f" — the capture is still pending after "
                         f"{STALL_START_WAIT_S:.0f}s"
                ))
            health = await ac.get("/health")
            # The invariant, read the moment the response is in hand: the stall
            # must still be OPEN. No clocks compared.
            health_served_in_stall = not exited_evt.is_set()
            cap = await capture
            # ⛔ #14232 — `await capture` IS THE ACK, NOT THE EXTRACTION. The
            # receipt is served inside a bounded join, so on this lane the POST
            # returns WHILE the fake is still sleeping in its stall; the row's
            # own window (`entered < t < exited`) then reads `state["exited"]`
            # before it exists — measured as a hard `KeyError: 'exited'` on a
            # COLD solo run, green only when another capture suite warmed the
            # seam first. So the stall is waited out explicitly and on its own
            # clock (`to_thread`, never on the loop), bounded well above
            # `STALL_S`; the tick collection keeps running for exactly the window
            # the assertions below are about.
            await asyncio.to_thread(exited_evt.wait, STALL_S * 3 + 10)
            assert exited_evt.is_set(), (
                "the stalling extraction never finished after the ACK — the tail "
                "did not run, so the tick window below measures nothing "
                f"(#14232): {capture.exception() if capture.done() else 'pending'}")
            stop["done"] = True
            await tick
        return ticks, health, health_served_in_stall, cap

    ticks, health, health_served_in_stall, cap = asyncio.run(_run())

    assert health.status_code == 200, health.text

    entered, exited = state["entered"], state["exited"]

    in_stall = [t for t in ticks if entered < t < exited]
    assert len(in_stall) >= MIN_TICKS_IN_STALL, (
        f"the event loop completed only {len(in_stall)} tick(s) during a "
        f"{STALL_S:.1f}s capture stall (need {MIN_TICKS_IN_STALL}) — the "
        f"capture is blocking the event loop, so /health goes unanswered, "
        f"Fly drops the machine and the proxy returns nothing at all for "
        f"EVERY request (#3060)")

    # A blocking call also shows up as a long tick interval INSIDE the window.
    # Only intervals fully inside are considered: the synchronous setup this
    # endpoint does before the extraction (bounded graph work, tracked
    # separately — see the module note) can take seconds on a loaded runner,
    # and an interval that merely *starts* before the window would misread
    # that as a freeze.
    inside = [(a, b) for a, b in itertools.pairwise(ticks)
              if a >= entered and b <= exited]
    if inside:
        worst = max(b - a for a, b in inside)
        assert worst < LOOP_BUDGET_S, (
            f"the event loop stalled for {worst:.2f}s inside the stall window "
            f"(budget {LOOP_BUDGET_S}s) while a capture was stalled for "
            f"{STALL_S:.1f}s — a blocked event loop means /health goes "
            f"unanswered, Fly drops the machine and the proxy returns nothing "
            f"at all for EVERY request (#3060)")

    assert health_served_in_stall, (
        f"the /health request did not return inside the {STALL_S:.1f}s stall "
        f"even though the event loop kept ticking ({len(in_stall)} ticks) — "
        "the liveness handler's own request path is blocking or queued behind "
        "the capture, not the event loop (#3060)")

    assert cap.status_code == 200, cap.text


def test_health_answers_while_the_default_executor_is_saturated(
        client, monkeypatch):
    """#3060 review finding: liveness must not queue behind the shared pool.

    The first revision moved the extraction to `asyncio.to_thread`, which uses
    the loop's SHARED default executor — at the time, also the pool /health's DB
    probe rode. Six-plus concurrent
    stalls (prod runs 2 vCPU → `min(32, cpu+4)` workers) would therefore leave
    that probe queued for minutes, miss Fly's 15s check timeout, and drop the
    machine exactly as in the original outage — one level down, with nothing
    blocking the loop at all.

    This test occupies EVERY default-executor worker with a blocking task and
    then requires /health to answer within a short budget. `wait_for` (rather
    than a bare await) is the assertion: if the response is blocked on the
    saturated pool it never arrives, so this fails instead of the suite hanging.

    #2850 (P0) then removed the last request-path I/O: the handler now reads an
    in-memory `_HEALTH_PROBE.snapshot()` and returns, so "does the handler probe
    on the request path?" is the WRONG question — the design answer is "never".
    This test previously asserted the opposite (`assert probed`: the request must
    have run the probe), which pinned the pre-#2850 design and now fails by
    construction. The contract that survives, and is asserted below, is the one
    that actually matters: liveness answers within budget while every shared
    executor worker is saturated. The snapshot's own self-heal probe runs on a
    single bounded daemon thread and is pinned off for this window (see the
    quiesce note below), so it cannot mask or counterfeit a regression here.

    The contract asserted is not "the probe runs on the request path" (the
    pre-#2850 assertion) but "the request path takes no DB I/O and no executor
    hand-off that reaches either witnessed seam, inside the request window".
    Three assertions guard that contract; none covers every shape:

    * BUDGET (``elapsed < HEALTH_BUDGET_S``, via ``wait_for``). Catches a probe
      that runs SYNCHRONOUSLY on the loop and an UNBOUNDED
      ``await asyncio.to_thread(_probe_db)``: both keep the handler from
      returning, so the request times out before either witness below is ever
      consulted.
    * INVOCATION WITNESS (``probe_calls``). ``_HEALTH_PROBE``'s probe function
      resolves ``ha_mod._probe_db`` at CALL time, so replacing that symbol means
      any probe that reaches this seam is recorded, then blocks far past the
      budget and raises. Catches hand-offs that START A WORKER THREAD — the
      module's own ``_HEALTH_PROBE.wait()``/``begin()`` (a raw
      ``HEALTH_PROBE_THREAD_NAME`` thread), a thread that spoofs that name, or a
      direct ``executor.submit(_probe_db)`` on a dedicated executor — because
      the record is taken before the sleep and no thread name is filtered. It is
      NOT timing-independent: a bounded hand-off that times out before its
      worker ever starts leaves no record (see the submission witness, which
      covers that case). The record is only sound because the background
      refresher is QUIESCED for the window (below), so an invocation can only
      come from the request path.
    * SUBMISSION WITNESS (``submissions``). Records every
      ``asyncio.BaseEventLoop.run_in_executor`` submission for the request
      window, whichever executor it targets (the SHARED default pool or a
      DEDICATED one). This is the one that catches the documented pre-#2850
      shape re-introduced with a cached fallback:
      ``await asyncio.wait_for(asyncio.to_thread(_probe_db), timeout=...)``
      (and its ``loop.run_in_executor(None, _probe_db)`` twin) submits to the
      SHARED, fully saturated pool, so the worker NEVER STARTS, the invocation
      witness never fires, the timeout falls back to the cached snapshot, and
      the request still answers inside budget. A dedicated-executor hand-off is
      caught here too, at submit time, before any worker scheduling. The
      submission is recorded at the submit call itself, so it does not depend
      on the worker ever running — which is what makes it independent of how
      promptly that worker would have been scheduled.

    OUT OF SCOPE (not "gaps" in the guard, just its edge): I/O or a hand-off
    that reaches neither seam and does not block the handler — a direct
    ``_get_proj().g.query(...)``, a callable doing its own DB I/O handed to a
    raw thread or a separate executor, or any submission made after the request
    window (the patch is uninstalled). The budget catches those only if the
    handler blocks. The deferred ``loop.call_later(0.5, ...)`` shape escapes
    because its timer does not fire before the loop closes; a post-window
    submit that DOES fire is caught by the INVOCATION witness once the pooled
    hogs are released — an accident of test lifetime, not a guarantee. The
    submission witness records by ENTRY POINT, not callable identity, so a NEW
    callable routed through ``to_thread``/``run_in_executor`` IS caught.

    Recording every caller (rather than
    filtering out the refresher's thread NAME) is deliberate: the one name a
    filter excludes is exactly the worker the module's own ``wait()``/``run()``
    start, so a ``_HEALTH_PROBE.wait()`` in the handler — or a hand-off that
    simply names its thread ``HEALTH_PROBE_THREAD_NAME`` — walked straight
    through the previous revision.

    Finally the response is tied to the PRIMED snapshot by a distinctive
    sentinel (below): a handler returning a hardcoded healthy payload passes
    neither the sentinel nor ``db.ok``.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import _HEALTH_PROBE, app

    # Prime the process-global `_HEALTH_PROBE` with a SENTINEL result BEFORE
    # saturating the pool. The sentinel does two jobs:
    #
    # 1. It makes the response provably the snapshot. `_view_locked` returns a
    #    COPY (`dict(self._result)`) of whatever the probe produced, so a
    #    marker key on that result survives the read and appears verbatim under
    #    `db` in the response. Without it, a handler returning a hardcoded
    #    `{"status":"ok","db":{"ok":True,...},"probe":{...,
    #    "result_age_s":0.0,...}}` satisfies every other assertion while never
    #    touching the probe at all (review finding).
    # 2. It makes the run deterministic rather than order-dependent.
    #    `snapshot()` deliberately NEVER waits (that is its whole point,
    #    #2850), so without a completed result `db.ok` and
    #    `probe.result_age_s` would depend on whether some earlier test in the
    #    file happened to warm the shared probe. Observed directly: a full-file
    #    run answered `{"status":"degraded","db":{"ok":false,
    #    "error":"probe in flight (0.4s)"}}` while the identical test passed in
    #    isolation. `wait()` is the module's own blocking entry point,
    #    documented "for non-async probes/tests".
    #
    # `reset()` first, so a probe the lifespan refresher started with the REAL
    # `_probe_db` cannot be the result `wait()` joins (it would lack the
    # sentinel). `reset()` abandons any such worker as a daemon thread and
    # invalidates its write by sequence, so the `wait()` below is the probe
    # that produces the completed result.
    _PRIMED_SENTINEL = "primed-snapshot-sentinel-3458"

    def _sentinel_probe() -> dict:
        return {"ok": True, "latency_ms": 0.0, "error": None,
                "primed_sentinel": _PRIMED_SENTINEL}

    monkeypatch.setattr(ha_mod, "_probe_db", _sentinel_probe)
    _HEALTH_PROBE.reset()
    primed = _HEALTH_PROBE.wait()
    assert primed.get("ok") is True, primed
    assert primed.get("primed_sentinel") == _PRIMED_SENTINEL, primed

    HOG_WAIT_S = 30.0
    # Derived from the probe's OWN documented worst case — ``PROBE_TIMEOUT``
    # bounds ONE attempt and a transient connect failure retries once after
    # ``PROBE_RETRY_DELAY``, i.e. ``2 * PROBE_TIMEOUT + PROBE_RETRY_DELAY`` —
    # plus 1s slack, so a slow-but-healthy probe can never red the suite and
    # the bound stays honest if those symbols change (review finding: a
    # hardcoded 4.0 sat 0.9s above the design's own worst case). Below the
    # production probe budget (5.6s), so the verdict comes from design, not
    # timer ordering.
    from tortoise.monitoring import (
        PROBE_RETRY_DELAY,
        PROBE_TIMEOUT,
    )
    HEALTH_BUDGET_S = 2 * PROBE_TIMEOUT + PROBE_RETRY_DELAY + 1.0

    # #2850's contract is stronger than "answers fast here": the request path
    # must perform NO I/O and NO thread hand-off at all. Two records guard the
    # seams this test can actually see — an INVOCATION record on the
    # coordinator's `_probe_db` seam, and a SUBMISSION record on the event
    # loop's executor entry point — because neither alone covers every shape
    # (the catch split is stated in the docstring).
    #
    # The invocation record comes from replacing `ha_mod._probe_db`: the
    # coordinator's lambda resolves that symbol at CALL time, so any probe that
    # reaches THIS seam is recorded (every invocation, no thread-name filter),
    # then blocks far past the budget and raises. It does NOT cover DB I/O on
    # the request path that reaches the database by another route (see the
    # docstring's OUT OF SCOPE paragraph).
    #
    # QUIESCE THE REFRESHER — verified, not assumed. This test enters the
    # `client` fixture, and that fixture wraps the app in `TestClient(app)`,
    # which RUNS the lifespan: `_lifespan` arms `_health_probe_loop` as
    # `app.state._health_probe_task`. Instrumented on this very test, that task
    # is live and pending (`<Task pending ... coro=<_health_probe_loop()>>`)
    # throughout the body — so the background refresher IS armed, and its
    # `run()` calls `begin()` UNCONDITIONALLY (`snapshot()`'s read path is the
    # gated one). Neutralise that entry point and pin the refresh budget, so no
    # legitimate non-request caller can start a probe in the window at ANY
    # configured interval. The request path uses `snapshot()` and the prime used
    # `wait()` — never `run()` — so neither is affected. With the refresher
    # quiesced and `primed` above just completing a probe, nothing but the
    # request path can reach the seam, so an empty record is a real guarantee.
    #
    # The stub returns `{}` DELIBERATELY: `_health_probe_loop` discards `run()`'s
    # return value, so `{}` is a sentinel meaning "neutralised", not a probe
    # result. A mutant that surfaces `run()`'s return into the response would
    # serve that `{}` — no `ok`, no sentinel — and is caught by the
    # `db.get("ok")` / sentinel assertions below, which use `.get` so it fails
    # on a described assertion rather than an incidental `KeyError: 'ok'`.
    probe_calls: list[str] = []

    async def _no_refresher_probe(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(ha_mod._HEALTH_PROBE, "run", _no_refresher_probe)
    # Pin the refresh budget far above this window: `snapshot()`'s
    # `begin(if_stale=True)` self-heal must not start a probe either, which at
    # a small operator period it otherwise legitimately could.
    monkeypatch.setattr(ha_mod, "_health_probe_interval", lambda: 3600.0)

    def _blocking_probe(*args, **kwargs):
        # INVOCATION WITNESS — record EVERY invocation BEFORE the sleep. A
        # bounded hand-off that the handler times out of leaves its
        # AssertionError stranded on an unretrieved Future, so the raise alone
        # cannot prove the request path was clean; this record can. No
        # thread-name filter (the refresher is quiesced above), so a hand-off
        # that names its thread `HEALTH_PROBE_THREAD_NAME` is still recorded.
        probe_calls.append(threading.current_thread().name)
        # Any request-path probe that reaches this seam now blocks far past the
        # budget.
        time.sleep(HEALTH_BUDGET_S * 2)
        raise AssertionError(
            "the /health REQUEST PATH invoked the DB probe "
            "(#2850: it must not)")
    monkeypatch.setattr(ha_mod, "_probe_db", _blocking_probe)

    async def _run():
        release = threading.Event()

        def _hog():
            release.wait(timeout=HOG_WAIT_S)

        loop = asyncio.get_running_loop()
        # More hogs than the pool has workers, so every worker is taken.
        workers = max(4, (os.cpu_count() or 1) + 4)
        hogs = [loop.run_in_executor(None, _hog) for _ in range(workers + 4)]

        # SUBMISSION WITNESS — record every executor submission made during the
        # REQUEST window (the hogs above go through this same entry point and
        # must not be recorded, so the patch goes on AFTER they are submitted,
        # and is restored in a `finally` so it can never leak to another test).
        submissions: list[str] = []
        _orig_run_in_executor = asyncio.BaseEventLoop.run_in_executor

        def _record_submission(_self, _ex, _fn, *a, **k):
            submissions.append(getattr(_fn, "__name__", repr(_fn)))
            return _orig_run_in_executor(_self, _ex, _fn, *a, **k)

        try:
            await asyncio.sleep(0.3)  # let the hogs claim every worker
            async with _verdict_async_client(app, base_url="http://test") as ac:
                asyncio.BaseEventLoop.run_in_executor = _record_submission
                try:
                    started = time.perf_counter()
                    try:
                        r = await asyncio.wait_for(ac.get("/health"),
                                                   timeout=HEALTH_BUDGET_S)
                    except TimeoutError:
                        waited = time.perf_counter() - started
                        raise AssertionError(
                            f"/health did not answer within {HEALTH_BUDGET_S}s "
                            f"(still waiting after {waited:.2f}s) while every "
                            f"default-executor worker was busy — /health must "
                            f"serve from the in-memory `_HEALTH_PROBE.snapshot()` "
                            f"and take NO thread hand-off (#2850), so a saturated "
                            f"shared pool must not delay it; a delay here means "
                            f"liveness has been put back on the shared executor, "
                            f"the shape that dropped the machine in #3060"
                        ) from None
                    return r, time.perf_counter() - started, submissions
                finally:
                    asyncio.BaseEventLoop.run_in_executor = _orig_run_in_executor
        finally:
            release.set()
            await asyncio.gather(*hogs, return_exceptions=True)

    r, elapsed, submissions = asyncio.run(_run())

    assert r.status_code == 200, r.text
    # Served from the `_HEALTH_PROBE` snapshot rather than a trivial stub: the
    # probe was primed above, so the response must carry its observability
    # metadata WITH A REAL AGE (`HealthProbe.info()`) AND the sentinel that
    # snapshot's probe result carried.
    #
    # Deliberately stronger than key presence. `info()` emits a `probe` dict
    # whose `result_age_s` stays None until a probe completes, so this cannot be
    # satisfied by a `{"status": "ok", "db": {"ok": True}}` stub with no
    # `probe` key, by the pre-#2850 response shape (which carried no `probe` key
    # at all), or by a `probe` dict that is present but never completed
    # (`result_age_s is None`). A bare `"probe" in r.json()` check would pass
    # the last of those. The SENTINEL is the additional, stronger tie: only a
    # response that echoes `_HEALTH_PROBE`'s completed result can carry
    # `primed_sentinel`, so a handler with a hardcoded healthy payload fails
    # here even with a fabricated `probe` block. `.get` is used so a miss fails
    # on this described assertion, not an incidental `KeyError`.
    assert r.json()["probe"].get("result_age_s") is not None, r.text
    assert r.json()["db"].get("primed_sentinel") == _PRIMED_SENTINEL, r.text
    assert r.json()["db"].get("ok") is True, r.text
    assert not probe_calls, (
        f"/health invoked the DB probe on the request path: {probe_calls} "
        f"(#2850: the request path must take no I/O and no thread hand-off)")
    assert not submissions, (
        f"the /health request path submitted work to an executor: {submissions} "
        f"— the pre-#2850 shape (asyncio.to_thread(_probe_db) or "
        f"run_in_executor(None, _probe_db) with a bounded timeout and a "
        f"cached-snapshot fallback) queues on the SHARED pool, so its worker "
        f"never starts and the invocation witness cannot see it (#3060)")
    assert elapsed < HEALTH_BUDGET_S, (
        f"/health took {elapsed:.2f}s (budget {HEALTH_BUDGET_S}s) while every "
        f"default-executor worker was busy — /health must serve from the "
        f"in-memory `_HEALTH_PROBE.snapshot()` and take NO thread hand-off "
        f"(#2850), so a saturated shared pool must not delay it; a delay here "
        f"means liveness has been put back on the shared executor, the shape "
        f"that dropped the machine in #3060")


def test_capture_capacity_limit_fails_fast_instead_of_queueing(
        client, monkeypatch):
    """#3060 review: a bounded pool with an UNBOUNDED queue is its own outage.

    Four stalled extractions park every capture worker for the token-scaled
    deadline (~800s, retried). Without a cap, every later capture would wait on
    the pool indefinitely while holding its stored-window transcript (MBs) —
    up to fly.toml's hard_limit of connections on a 4GB VM, i.e. an OOM kill,
    which is the same outage class. At capacity the request must therefore fail
    fast (429 + Retry-After), never enqueue without bound.

    ⚠️ #14342 CHANGED WHAT A SATURATED DOOR ANSWERS BY DEFAULT: over the ceiling
    the capture is ACCEPTED into the durable intake queue (202) instead of
    refused in memory, so THIS contract is now the ROLLBACK path's — pinned here
    with `TORTOISE_CAPTURE_INTAKE=0`, exactly as
    `tests/test_12992_capture_capacity_typed_refusal.py` pins the rollback wire
    shape. The bound the rollback protects (nothing is held on the pool for a
    request that cannot run) still holds on the default path: a queued turn is a
    row, not a parked transcript, and the door charges the per-org ingest window
    before it accepts.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    monkeypatch.setattr(ha_mod, "_CAPTURE_MAX_IN_FLIGHT", 1)
    release = threading.Event()
    entered = threading.Event()

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = asyncio.create_task(
                ac.post("/v1/sessions", json={"conversation": _CONV}))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the first capture never reached the extraction"
            try:
                # A different session, so this cannot be a replay of the first.
                second = await asyncio.wait_for(
                    ac.post("/v1/sessions",
                            json={"conversation": _OTHER_CONV,
                                  "harness": _HARNESS}),
                    timeout=10.0)
            except TimeoutError:
                raise AssertionError(
                    "a capture beyond the in-flight cap never returned within "
                    "10s — it queued on the pool instead of failing fast with "
                    "429 (an unbounded queue holds one transcript per waiting "
                    "request: the #3060 OOM path)") from None
            finally:
                release.set()
            first_resp = await first
            return second, first_resp

    second, first_resp = asyncio.run(_run())

    assert second.status_code == 429, (
        f"a capture beyond the in-flight cap returned {second.status_code}, not "
        f"429 — it queued instead of failing fast ({second.text[:200]})")
    assert "Retry-After" in second.headers, second.headers
    assert first_resp.status_code == 200, first_resp.text
    # No leaked slot: the counter must return to zero once the work is done.
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT
    # A capacity 429 is a SERVER condition, not the team's capture failing: it
    # must not land in the team-visible last-error slot (the dashboard sub-line
    # reads it, and the advertised retry would then clear it — misreporting
    # capacity as a team fault and masking any genuine prior error).
    state = ha_mod._get_onboarding_state(TEST_ORG_ID)
    assert state.get(f"session_capture_last_error_{_HARNESS}") in (None, ""), state


def test_capture_admission_is_reserved_before_the_extraction(client, monkeypatch):
    """#3060: the cap must bound ADMISSION, not just running extractions.

    Reserving a slot at admission (rather than only checking the in-flight
    count) is what stops a concurrent burst from all passing the gate and then
    queueing on the pool without bound — the exact post-outage retry-storm
    shape. The first request is parked INSIDE the pipeline but BEFORE any
    extraction (awaiting, so the loop stays free), with the cap at 1: a second
    request must already be refused. A check-only gate admits both.

    ⚠️ As above (#14342): the default answer to a saturated door is now a 202
    acceptance into the durable intake queue, so the fail-fast contract is pinned
    on the ROLLBACK path (`TORTOISE_CAPTURE_INTAKE=0`).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    monkeypatch.setattr(ha_mod, "_CAPTURE_MAX_IN_FLIGHT", 1)
    entered = threading.Event()
    release = threading.Event()

    async def _parked_impl(body, request, team, slot=None, state=None,
                           deferred_resume=False, gate_only=False,
                           ingest_charged=False):
        entered.set()
        await asyncio.to_thread(release.wait, 30)
        return {"ok": True}

    monkeypatch.setattr(ha_mod, "_capture_session_impl", _parked_impl)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = asyncio.create_task(
                ac.post("/v1/sessions", json={"conversation": _CONV}))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the first capture never reached the pipeline"
            try:
                try:
                    second = await asyncio.wait_for(
                        ac.post("/v1/sessions",
                                json={"conversation": _OTHER_CONV}),
                        timeout=10.0)
                except TimeoutError:
                    raise AssertionError(
                        "a concurrent capture was ADMITTED while the first "
                        "still held its reservation (it parked instead of "
                        "429ing) — a check-only gate lets a burst all pass and "
                        "then queue without bound (#3060)") from None
            finally:
                release.set()
            first_resp = await first
            return second, first_resp

    second, first_resp = asyncio.run(_run())

    assert second.status_code == 429, (
        f"a concurrent capture was admitted ({second.status_code}) while the "
        f"first still held its reservation — the cap would not bound the queue "
        f"({second.text[:200]})")
    assert first_resp.status_code == 200, first_resp.text
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT


def test_capture_slot_is_held_until_the_worker_finishes(client, monkeypatch):
    """#3060 review: the slot must track REAL work, not the awaiting task.

    The cap only bounds anything if a cancellation (client disconnect, request
    timeout) does not release the slot while the worker is still parked —
    otherwise the cap is silently exceeded and the unbounded queue returns,
    which is the whole point of the bound. The release is attached to the
    CONCURRENT future and the await is a plain `asyncio.wrap_future(cfut)`: its
    cancellation cannot cancel a running worker, so only `worker_done` frees
    the slot (no shield is used or needed).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    release = threading.Event()
    entered = threading.Event()

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(
                ac.post("/v1/sessions", json={"conversation": _CONV}))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the capture never reached the extraction"
            while_running = ha_mod._CAPTURE_IN_FLIGHT
            task.cancel()  # client goes away mid-extraction
            with suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.2)  # let the cancellation settle
            after_cancel = ha_mod._CAPTURE_IN_FLIGHT
            release.set()
            for _ in range(200):  # the worker finishes and releases
                if ha_mod._CAPTURE_IN_FLIGHT == 0:
                    break
                await asyncio.sleep(0.05)
            return while_running, after_cancel, ha_mod._CAPTURE_IN_FLIGHT

    while_running, after_cancel, after_release = asyncio.run(_run())

    assert while_running == 1, while_running
    assert after_cancel == 1, (
        f"the capture slot was released on cancellation ({while_running} → "
        f"{after_cancel}) while the worker was still running — the cap would "
        f"then be silently exceeded and the unbounded queue returns (#3060)")
    assert after_release == 0, after_release


def test_capture_slot_is_released_when_the_extraction_fails(client, monkeypatch):
    """#3060: an extraction that RAISES must still release its reservation.

    Error paths are where counter leaks hide: the slot is owned by the
    extraction's CONCURRENT future, so a raising worker must run the
    done-callback exactly like a returning one. A leak here ratchets the cap
    down to a permanent 429 after enough provider errors — precisely the
    post-outage retry-storm shape (and on prod the pool is 4 workers, so four
    failed captures would wedge every later one).
    """
    import tortoise.hosted_api as ha_mod

    def _boom(_self, windowed, session_id, now, **kw):
        raise ValueError("provider stalled then failed (simulated)")

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _boom)
    r = client.post("/v1/sessions",
                    json={"conversation": _CONV, "harness": _HARNESS})

    assert r.status_code >= 400, f"{r.status_code}: {r.text[:200]}"
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, (
        f"the capture slot leaked on a FAILED extraction "
        f"(_CAPTURE_IN_FLIGHT={ha_mod._CAPTURE_IN_FLIGHT}) — repeated provider "
        f"errors would ratchet the cap down to a permanent 429 (#3060)")


def test_mcp_capture_path_reserves_admission(client, monkeypatch):
    """#3060 review (P1): the MCP twin must RESERVE the same admission slot.

    ``tortoise_session_capture`` dispatches into the same
    ``_capture_session_impl``/``_CAPTURE_EXECUTOR`` as POST /v1/sessions (the
    MCP app is mounted in the same process), so a path that skips the
    reservation leaves the cap unbound there: the reviewer measured
    ``_CAPTURE_MAX_IN_FLIGHT=2`` with FOUR concurrent extractions when MCP
    called the impl with ``slot=None`` — the unbounded-queue path the cap
    exists to close.

    Behavioral on purpose. A first revision asserted the call's presence in
    the SOURCE and passed under mutation for a commented-out call, a renamed
    callee, and a reserve-then-release refactor (all measured), while only
    re-testing the shared primitive. Here phase A proves an MCP capture HOLDS
    a slot for as long as its extraction runs, and phase B proves it is
    REFUSED when another surface holds the last one.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app
    from tortoise.mcp_auth import (
        _current_graph_id,
        _current_graph_namespace,
        _current_legacy_full_access,
        _current_org_id,
        _current_org_limits,
        _current_scopes,
    )
    from tortoise.mcp_server import tortoise_session_capture

    entered = threading.Event()
    release = threading.Event()
    out: dict = {}

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)

    def _call_mcp(session_id: str) -> None:
        # The MCP tool reads the RESOLVED team from ContextVars (mcp_auth); a
        # fresh thread starts with an empty context, so set them there (same
        # shape as the delivery-tenancy MCP test).
        ctx_vars = [_current_org_id, _current_org_limits, _current_graph_id,
                    _current_graph_namespace, _current_scopes,
                    _current_legacy_full_access]
        toks = [v.set(val) for v, val in zip(
            ctx_vars,
            [TEST_ORG_ID, {"max_points": 100000, "max_sessions": None},
             None, None, ["graphs:read", "graphs:write"],
             False],
            strict=True)]
        try:
            out["result"] = tortoise_session_capture(
                conversation=_CONV, harness=_HARNESS, session_id=session_id)
        except Exception as e:  # pragma: no cover - surfaced by assertions
            out["exc"] = repr(e)
        finally:
            for var, tok in zip(ctx_vars, toks, strict=True):
                var.reset(tok)

    async def _run():
        # Phase A (cap 2): an MCP capture ALONE must hold a slot while its
        # extraction runs — the half that catches "reserve then release",
        # a commented-out call, or a renamed callee.
        monkeypatch.setattr(ha_mod, "_CAPTURE_MAX_IN_FLIGHT", 2)
        a_ctx = contextvars.copy_context()
        a = threading.Thread(
            target=a_ctx.run, args=(_call_mcp, "mcp-holds-a"))
        a.start()
        for _ in range(400):
            if entered.is_set():
                break
            await asyncio.sleep(0.05)
        assert entered.is_set(), "the MCP capture never reached the extraction"
        held_mcp = ha_mod._CAPTURE_IN_FLIGHT
        release.set()
        for _ in range(400):
            if not a.is_alive():
                break
            await asyncio.sleep(0.05)
        a.join(timeout=5)
        first_result = dict(out.get("result") or {})

        # Phase B (cap 1): a REST capture holds the only slot, so the MCP twin
        # must be refused instead of queueing on the shared pool.
        entered.clear()
        release.clear()
        monkeypatch.setattr(ha_mod, "_CAPTURE_MAX_IN_FLIGHT", 1)
        async with _verdict_async_client(app, base_url="http://test") as ac:
            rest = asyncio.create_task(
                ac.post("/v1/sessions", json={"conversation": _CONV}))
            for _ in range(400):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the REST capture never reached the extraction"
            b_ctx = contextvars.copy_context()
            b = threading.Thread(
                target=b_ctx.run, args=(_call_mcp, "mcp-refused-b"))
            b.start()
            for _ in range(400):
                if not b.is_alive():
                    break
                await asyncio.sleep(0.05)
            refused_alive = b.is_alive()
            release.set()
            rest_resp = await rest
        b.join(timeout=5)
        return held_mcp, first_result, dict(out.get("result") or {}), \
            refused_alive, rest_resp

    held_mcp, mcp_ok, mcp_refused, refused_alive, rest_resp = asyncio.run(_run())

    assert not mcp_ok.get("error"), mcp_ok
    assert held_mcp == 1, (
        f"an MCP capture did not hold an admission slot while its extraction "
        f"ran (_CAPTURE_IN_FLIGHT={held_mcp}) — the MCP surface shares the "
        f"capture pool, so the #3060 cap would not bind it and captures would "
        f"queue without bound (measured before the fix: cap=2 with FOUR "
        f"concurrent extractions)")
    assert not refused_alive, (
        "an MCP capture queued instead of being refused while another "
        "surface held the last admission slot — the cap does not bind the "
        "MCP path (#3060)")
    assert mcp_refused.get("status") == 429, mcp_refused
    assert mcp_refused.get("error"), mcp_refused
    assert rest_resp.status_code == 200, rest_resp.text
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT


def test_same_session_retry_during_an_in_flight_capture_is_refused(
        client, monkeypatch):
    """#3129: a retry for a session ALREADY being captured must not claim 200.

    Moving the extraction off the event loop (#3060) made a window reachable
    that the synchronous handler had closed by construction: a second request
    for the same ``session_id`` is now served WHILE the first extraction is
    parked. It reads ``capture_ok = NULL`` (written only at the very end of a
    successful capture), the replay branch treats NULL as "presumed captured",
    and answers **200 + a success receipt with 0 turns extracted** — for a
    capture whose only real attempt then fails. Silent data loss, and the
    client has been told to retry by the very ``Retry-After`` the capacity
    gate advertises.

    The refusal must happen AT ADMISSION (before anything is written), like
    the capacity gate: a later rejection would itself leave a half-created
    Session behind.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    entered = threading.Event()
    release = threading.Event()

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)
    payload = {"conversation": _CONV, "session_id": "s-inflight-3129",
               "harness": _HARNESS}
    receipt_key = f"session_capture_receipt_{_HARNESS}"

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(400):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the first capture never reached the extraction"
            # The registry must be keyed by TENANT+session, not the bare
            # client-chosen session_id (reviewer finding): otherwise one
            # tenant's in-flight capture refuses another tenant's unrelated
            # capture that happens to use the same generic harness name.
            in_flight_keys = list(ha_mod._CAPTURE_SESSIONS)
            assert in_flight_keys == [f"team-001:org_team-001:{payload['session_id']}"], (
                f"the in-flight session registry is not tenant-scoped: "
                f"{in_flight_keys} (#3129)")
            try:
                try:
                    second = await asyncio.wait_for(
                        ac.post("/v1/sessions", json=payload), timeout=10.0)
                except TimeoutError:
                    raise AssertionError(
                        "a same-session request did not return within 10s "
                        "while the first capture was still in flight — it "
                        "must be refused at admission, not queued (#3129)"
                    ) from None
                # Sampled BEFORE the first capture is released, so a receipt
                # written by the second request is unambiguous evidence.
                receipt_during = ha_mod._get_onboarding_state(
                    TEST_ORG_ID).get(receipt_key)
            finally:
                release.set()
            first_resp = await first
            return second, first_resp, receipt_during

    second, first_resp, receipt_during = asyncio.run(_run())

    assert second.status_code == 409, (
        f"a retry for a session that is STILL BEING CAPTURED returned "
        f"{second.status_code} ({second.text[:200]}) — a 2xx here means the "
        f"replay branch claimed success for a capture that had not finished "
        f"(and may still fail): the dashboard gets a receipt + 0 extracted "
        f"turns while the graph stays empty (#3129)")
    assert "Retry-After" in second.headers, second.headers
    assert receipt_during in (None, ""), (
        f"the refused request still wrote a capture receipt ({receipt_during!r}) "
        f"— a receipt for a capture that has not completed is the silent "
        f"data-loss signal (#3129)")
    assert first_resp.status_code == 200, first_resp.text
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, (
        f"the in-flight session registry leaked: {ha_mod._CAPTURE_SESSIONS} — "
        f"a stale entry would refuse every later retry for that session")


def test_in_flight_session_key_outlives_the_extraction(client, monkeypatch):
    """#3129 (reviewer finding): the key must outlive the EXTRACTION, not just it.

    ``capture_ok`` is written only after the event mint, the audit record and
    the receipt — well after the extraction returns. Releasing the session key
    with the extraction future alone left a residual window in which a
    concurrent same-session request was admitted and served 200 + a success
    receipt with 0 turns extracted: the same silent data loss as the primary
    bug, just narrower (reviewer-measured). The key therefore requires BOTH
    the worker and the request's own teardown.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    extraction_entered = threading.Event()
    extraction_release = threading.Event()
    audit_entered = threading.Event()
    audit_release = threading.Event()

    def _stalled_extract(_self, windowed, session_id, now, **kw):
        extraction_entered.set()
        extraction_release.wait(timeout=30)
        return [], {}

    async def _stalled_audit(*_a, **_kw):
        # A post-extraction await: the extraction future has COMPLETED here,
        # but the capture has not (capture_ok is still NULL).
        audit_entered.set()
        await asyncio.to_thread(audit_release.wait, 30)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled_extract)
    monkeypatch.setattr(ha_mod, "_async_audit", _stalled_audit)
    payload = {"conversation": _CONV, "session_id": "s-postextract-3129",
               "harness": _HARNESS}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(400):
                if extraction_entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert extraction_entered.is_set(), "capture never reached the extraction"
            extraction_release.set()
            for _ in range(400):
                if audit_entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert audit_entered.is_set(), (
                "the capture never reached its post-extraction audit — the "
                "residual window this test pins was not reached")
            keys_during = list(ha_mod._CAPTURE_SESSIONS)
            try:
                second = await asyncio.wait_for(
                    ac.post("/v1/sessions", json=payload), timeout=10.0)
            finally:
                audit_release.set()
            first_resp = await first
            return second, first_resp, keys_during

    second, first_resp, keys_during = asyncio.run(_run())

    assert keys_during, (
        "the in-flight session key was released when the EXTRACTION finished, "
        "not when the CAPTURE finished — a concurrent same-session request "
        "in this window is served 200 + a receipt for a capture that may "
        "still fail (#3129)")
    assert second.status_code == 409, (
        f"a same-session request during a capture that had finished "
        f"extracting but was still completing returned {second.status_code} "
        f"({second.text[:200]}) — the #3129 silent-data-loss window (#3129)")
    assert first_resp.status_code == 200, first_resp.text
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, ha_mod._CAPTURE_SESSIONS


def test_cancelled_after_extraction_marks_the_attempt_failed(client, monkeypatch):
    """#3129 (reviewer P1, cycle 3): abandonment covers the WHOLE attempt.

    The first version of this guard hooked only the extraction await, so a
    cancellation delivered at the two post-extraction awaits (`_async_audit`,
    `_abuse_record_points` — both real `asyncio.to_thread` suspensions before
    the `capture_ok` write) fell outside it. The reviewer measured the
    consequence end-to-end: the session stayed at `capture_ok = NULL`, the key
    drained, and the next same-session POST returned 200 +
    `extraction_mode=replayed` + `extracted=0`, permanently. This is that exact
    scenario — the extraction COMPLETES, the cancel lands in the audit, and the
    outcome must still be recorded.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    extraction_entered = threading.Event()
    extraction_release = threading.Event()
    audit_entered = threading.Event()
    audit_release = threading.Event()

    def _stalled_extract(_self, windowed, session_id, now, **kw):
        extraction_entered.set()
        extraction_release.wait(timeout=30)
        return [], {}

    async def _stalled_audit(*_a, **_kw):
        audit_entered.set()
        await asyncio.to_thread(audit_release.wait, 30)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled_extract)
    monkeypatch.setattr(ha_mod, "_async_audit", _stalled_audit)
    payload = {"conversation": _CONV, "session_id": "s-postextract-cancel-3129",
               "harness": _HARNESS}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(400):
                if extraction_entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert extraction_entered.is_set(), "capture never reached the extraction"
            extraction_release.set()
            for _ in range(400):
                if audit_entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert audit_entered.is_set(), (
                "the capture never reached its post-extraction audit — the "
                "window this test pins was not reached")
            task.cancel()  # client goes away AFTER the extraction returned
            with suppress(asyncio.CancelledError):
                await task
            audit_release.set()
            await asyncio.sleep(0.2)
            for _ in range(400):  # the abandoned request's teardown releases
                if not ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)
            return list(ha_mod._CAPTURE_SESSIONS)

    drained = asyncio.run(_run())
    assert drained == [], drained

    rows = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": "s-postextract-cancel-3129"}).result_set
    assert rows, "the capture never merged its Session row"
    capture_ok, lane = rows[0][0], rows[0][1]
    assert capture_ok is False, (
        f"a capture cancelled at the post-extraction audit left the session at "
        f"capture_ok={capture_ok!r} — NULL is read by the replay rule as "
        f"\"presumed captured\", so the next same-session request gets 200 + a "
        f"success receipt with 0 turns extracted, permanently (#3129)")
    assert lane == "v2", lane


def test_session_key_is_held_until_the_marker_write_lands(client, monkeypatch):
    """#3129 (reviewer P2): the marker write is OFF-loop and the key outlives it.

    Two properties of the abandonment marker, neither visible from the state
    assertions: the write must not run on the event loop (it is a teardown-path
    graph call, and the projection's socket timeout is 10s — the #3060 shape on
    the liveness path), and the session's in-flight key must stay held until it
    lands, or a retry admitted in the gap would be served exactly the
    NULL→replay payload the marker exists to prevent.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    entered = threading.Event()
    release = threading.Event()
    marker_entered = threading.Event()
    marker_release = threading.Event()
    marker_threads: list = []

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    def _slow_marker(_proj, session_id, lane):
        # Stands in for the graph write: it must be running OFF the loop thread.
        marker_threads.append(threading.current_thread().name)
        marker_entered.set()
        marker_release.wait(timeout=30)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)
    monkeypatch.setattr(ha_mod, "_capture_abandoned_marker", _slow_marker)
    payload = {"conversation": _CONV, "session_id": "s-marker-hold-3129",
               "harness": _HARNESS}
    key = "team-001:org_team-001:s-marker-hold-3129"

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            # Independent ticker: proves the loop keeps running while the
            # marker is parked in its worker thread (the #3060 invariant).
            ticks = {"n": 0}

            async def _ticker():
                while True:
                    ticks["n"] += 1
                    await asyncio.sleep(0.02)

            ticker = asyncio.create_task(_ticker())
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the capture never reached the extraction"
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            release.set()  # the parked worker finishes (its result is discarded)
            for _ in range(200):
                if marker_entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert marker_entered.is_set(), (
                "the abandonment marker never ran — an abandoned capture leaves "
                "the session at capture_ok=NULL and the next same-session "
                "request replays it (#3129)")
            held = list(ha_mod._CAPTURE_SESSIONS)
            before = ticks["n"]
            await asyncio.sleep(0.3)  # the marker is still parked
            grew = ticks["n"] - before
            try:
                while_marker_pending = await asyncio.wait_for(
                    ac.post("/v1/sessions", json=payload), timeout=10.0)
            except TimeoutError:
                while_marker_pending = None
            marker_release.set()
            for _ in range(400):
                if not ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)
            ticker.cancel()
            with suppress(asyncio.CancelledError):
                await ticker
            return (grew, held, while_marker_pending,
                    list(ha_mod._CAPTURE_SESSIONS))

    grew, held, pending, drained = asyncio.run(_run())

    assert marker_threads and "capture-marker" in marker_threads[0], (
        f"the abandonment marker ran on {marker_threads} — it must run on the "
        f"dedicated off-loop pool, not the event loop (#3129 / #3060)")
    assert grew >= 5, (
        f"the event loop managed only {grew} ticks in 0.3s while the "
        f"abandonment marker was parked — the graph write is running on the "
        f"loop (#3060's shape; the marker must be off-loop)")
    assert held == [key], (
        f"the session key was released while the abandonment marker was still "
        f"pending (registry={held!r}) — a retry admitted in that gap is served "
        f"the NULL→replay payload the marker prevents (#3129)")
    assert pending is not None and pending.status_code == 409, (
        f"a same-session request while the marker was pending returned "
        f"{getattr(pending, 'status_code', 'a timeout')} (#3129)")
    assert drained == [], drained
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT


def test_cancelled_capture_keeps_the_key_and_leaves_a_retryable_attempt(
        client, monkeypatch):
    """#3129 (reviewer P1 + P2): an ABANDONED capture must not become a replay.

    Two contracts, both reachable only by cancelling a session-bearing capture:

    1. **Both sides** (P2) — the in-flight key is released only when the worker
       AND the request teardown are done. A mutant that popped the key from the
       request side alone left this whole file green (reviewer-measured 12/12),
       because no other test cancelled a session-bearing capture.
    2. **No replay of an unfinalized attempt** (P1) — the worker kept running
       after the cancellation, but the impl coroutine was gone, so `capture_ok`
       was never written and the session stayed NULL — which the replay rule
       reads as "legacy, presumed captured". The next same-session request was
       then served 200 + a success receipt with 0 turns extracted, permanently
       (reviewer-measured end-to-end via the retry's own response). The
       endpoint's cancellation handler + `_capture_abandoned_marker` make it a
       FAILED attempt instead, so that retry takes the #2335 TRUE-retry lane
       (the sibling test above pins the post-extraction window; this one pins
       the cancellation DURING the extraction).

       Deliberately NOT extended to failures: a raise-shaped capture keeps its
       documented NULL→legacy-replay shape
       (test_hosted_api.py::TestSessionActorStamp2600 raise-shape (ii)), so a
       re-POST never re-extracts a failed session under another actor's key.

       This asserts the STATE that decides the lane (`capture_ok=False` +
       `capture_extractor=v2`), not a second full capture: the retry lane's own
       behaviour is already pinned by the hosted twin
       (test_hosted_api.py::test_capture_true_retry_failed_session_reattempts),
       and driving a real re-extraction here would pull the embedding model in
       and test the extractor, not this guard.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    entered = threading.Event()
    release = threading.Event()

    def _stalled(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)
    payload = {"conversation": _CONV, "session_id": "s-cancel-3129",
               "harness": _HARNESS}
    key = "team-001:org_team-001:s-cancel-3129"

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the capture never reached the extraction"
            task.cancel()  # client goes away mid-extraction
            with suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.2)  # let the cancellation settle
            held_after_cancel = list(ha_mod._CAPTURE_SESSIONS)
            try:
                while_parked = await asyncio.wait_for(
                    ac.post("/v1/sessions", json=payload), timeout=10.0)
            except TimeoutError:
                while_parked = None
            release.set()  # the worker finishes now
            for _ in range(400):
                if not ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)
            return held_after_cancel, while_parked, list(ha_mod._CAPTURE_SESSIONS)

    held, while_parked, drained = asyncio.run(_run())

    assert held == [key], (
        f"the in-flight session key was released by the REQUEST teardown while "
        f"the worker was still running (registry={held!r}, expected {[key]!r}) "
        f"— a same-session request is then admitted and replayed for a capture "
        f"that has not finished (#3129)")
    assert while_parked is not None and while_parked.status_code == 409, (
        f"a same-session request while the abandoned capture's worker was still "
        f"parked returned "
        f"{getattr(while_parked, 'status_code', 'a timeout')} — it must be "
        f"refused at admission, not queued (#3129)")
    assert drained == [], drained
    rows = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": "s-cancel-3129"}).result_set
    assert rows, "the capture never merged its Session row"
    capture_ok, lane = rows[0][0], rows[0][1]
    assert capture_ok is False, (
        f"an ABANDONED capture left the session at capture_ok={capture_ok!r} — "
        f"a NULL there is read by the replay rule as \"legacy, presumed "
        f"captured\", so the next same-session request gets 200 + a success "
        f"receipt with 0 turns extracted, permanently (#3129)")
    assert lane == "v2", (
        f"the abandoned attempt recorded lane {lane!r} — the #2335 TRUE-retry "
        f"gate requires a v2 prior, and stamping the wrong lane either strands "
        f"the session (m2) or re-runs the non-convergent lane #2473 exists to "
        f"prevent (#3129)")
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, ha_mod._CAPTURE_SESSIONS


def test_cancelled_m2_capture_records_the_m2_lane(client, monkeypatch):
    """#3129 (cycle-4 review): the marker records the ACTUAL lane, m2 included.

    The abandonment marker closes the retry hole on the v2 lane only: the
    #2335 TRUE-retry gate requires `prior_capture_extractor == "v2"` AND the
    retrying request to run v2 (#2473), so an abandoned m2 capture still
    replays on the next same-session POST — and so does an abandoned v2 capture
    re-POSTed after the deployment's lane was switched to m2. That is
    deliberate — re-running m2 over a failed attempt mints duplicate ULIDs, the
    hole #2473 closed. This pins the STATE the marker must leave
    (False + `m2`), i.e. that the fix does not falsely advertise v2 for an m2
    attempt (which would send the retry into the non-convergent re-run).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    entered = threading.Event()
    release = threading.Event()

    def _stalled_m2(_self, windowed, session_id, now, **kw):
        entered.set()
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr(TortoiseSDK, "_extract_session_llm", _stalled_m2)
    payload = {"conversation": _CONV, "session_id": "s-m2-cancel-3129",
               "harness": _HARNESS}
    key = "team-001:org_team-001:s-m2-cancel-3129"

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the m2 capture never reached the extraction"
            held = list(ha_mod._CAPTURE_SESSIONS)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            release.set()
            for _ in range(400):
                if not ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)
            return held, list(ha_mod._CAPTURE_SESSIONS)

    held, drained = asyncio.run(_run())
    assert held == [key], held
    assert drained == [], drained

    rows = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": "s-m2-cancel-3129"}).result_set
    assert rows, "the m2 capture never merged its Session row"
    capture_ok, lane = rows[0][0], rows[0][1]
    assert capture_ok is False, (
        f"an abandoned m2 capture left capture_ok={capture_ok!r} — a NULL there "
        f"is the legacy-replay shape (#3129)")
    assert lane == "m2", (
        f"an abandoned m2 capture was stamped lane={lane!r} — stamping 'v2' "
        f"would route the retry into a NON-CONVERGENT re-extraction (duplicate "
        f"ULID claims, the hole #2473 closed) (#3129)")


def test_in_flight_session_keys_are_scoped_to_their_tenant():
    """#3129 (reviewer finding): the in-flight key is per-TENANT.

    Session ids are client-chosen and often generic, so a process-global bare
    ``session_id`` key would refuse an unrelated tenant's capture (measured
    409). Only the admission COUNTER is global — it bounds a server resource.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import _capture_session_key, _reserve_capture_slot

    team_a = {"org_id": "team-a", "graph_id": None}
    team_b = {"org_id": "team-b", "graph_id": None}
    key_a = _capture_session_key(team_a, "shared-id")
    key_b = _capture_session_key(team_b, "shared-id")
    key_a_g1 = _capture_session_key(
        {"org_id": "team-a", "graph_id": "g_1"}, "shared-id")
    assert _capture_session_key(team_a, None) is None
    assert len({key_a, key_b, key_a_g1}) == 3, (key_a, key_b, key_a_g1)

    baseline = ha_mod._CAPTURE_IN_FLIGHT
    slot_a = _reserve_capture_slot(key_a)
    try:
        slot_b = _reserve_capture_slot(key_b)  # another tenant: admitted
        slot_b.release()
        with pytest.raises(HTTPException) as excinfo:
            _reserve_capture_slot(key_a)  # same tenant: refused
        assert excinfo.value.status_code == 409, excinfo.value
    finally:
        slot_a.release()
    assert baseline == ha_mod._CAPTURE_IN_FLIGHT, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, ha_mod._CAPTURE_SESSIONS


def test_cancelled_extraction_disabled_capture_records_the_disabled_lane(
        client, monkeypatch):
    """#4258 (+ #3129): the abandoned-capture marker is a THIRD writer of the
    Session `capture_extractor` lane. A capture abandoned while extraction is
    turned OFF must leave lane `"disabled"` — NEVER the keyless `"none"` — or
    the M2-replay disclosure later diagnoses a configured-key team as "stored
    WITHOUT a provider key".

    Mutation guard: setting either `state["lane"]` write to `"none"` (or to a
    literal other than the shared `_store_only_lane` derivation) REDs this test
    while leaving the completed-capture tests green — the marker is observable
    only on the cancellation path, which is why it is pinned here.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app
    from tortoise.sdk import _CAPTURE_EXTRACTOR_LANE_DISABLED

    ha_mod._update_onboarding_state(TEST_ORG_ID, capture_extract=False)

    entered = threading.Event()
    release = threading.Event()

    async def _stalled_audit(*a, **kw):
        # the disabled branch reaches the audit seam with `state["lane"]`
        # already set — parking HERE is the window the marker reads.
        entered.set()
        for _ in range(600):
            if release.is_set():
                break
            await asyncio.sleep(0.05)

    monkeypatch.setattr(ha_mod, "_async_audit", _stalled_audit)
    payload = {"conversation": _CONV, "session_id": "s-cancel-disabled",
               "harness": _HARNESS}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            assert entered.is_set(), "the capture never reached the audit seam"
            task.cancel()  # client goes away mid-capture
            with suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.2)  # let the cancellation settle
            release.set()  # the parked audit finishes
            for _ in range(400):
                if not ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)

    asyncio.run(_run())

    rows = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": "s-cancel-disabled"}).result_set
    assert rows, "the capture never merged its Session row"
    capture_ok, lane = rows[0][0], rows[0][1]
    assert capture_ok is False, (
        f"an ABANDONED extraction-disabled capture left capture_ok="
        f"{capture_ok!r} (#3129)")
    assert lane == _CAPTURE_EXTRACTOR_LANE_DISABLED, (
        f"an abandoned extraction-disabled capture recorded lane {lane!r} — "
        f"the M2-replay disclosure would then diagnose a configured-key team "
        f"as keyless (#4258)")
    assert ha_mod._CAPTURE_IN_FLIGHT == 0, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, ha_mod._CAPTURE_SESSIONS


# ── #3365: the admission key's graph component is the graph OPENED ─────────
#
# `_capture_session_key` keyed on the CREDENTIAL's `graph_id` binding. A
# legacy/pre-guard API key bound to the team's DEFAULT graph carries that
# node's real `g_<hex>` id (`sdk._graph_create`; supabase
# `set_graph_recording`/`set_graph_name` mint the same shape) while writing to
# the SAME physical graph a team-wide key writes to — so the two shapes landed
# in different buckets, both passed admission, and the second request read
# `capture_ok = NULL` / was served 200 + `extraction_mode=replayed` + 0
# extracted while the first attempt then FAILED: the #3129 silent-loss window,
# reopened. These tests pin the fix (the key names the graph the data path will
# open), the NEGATIVE case (genuinely different graphs must stay distinct —
# the registry/selfhost `org_{name}` lane), and the drift guards tying the
# gate's resolution to the opener (`_data_sdk`) and to the SDK's own
# namespace→graph-name mapping (`TortoiseSDK._get_proj`).

# The kind='default' Graph node's real gid — the legacy binding's value.
_LEGACY_DEFAULT_GID = "g_legacy_default_3365"


def test_default_bound_and_org_wide_keys_share_one_bucket():
    """#3365: two credentials writing ONE physical graph share ONE bucket.

    The hosted (supabase/production) shape: the default graph's real name is
    `teams.graph_name` = `org_{org_id}` (the `hosted_api.py` writers store
    `f"org_{org_id}"` — parity with the data-plane namespace, #1903 — and
    `_data_sdk` reads the dict's `graph_namespace` as
    `t_graph_name or f"org_{org_id}"`), while an org-wide key opens
    `_make_sdk(namespace=org_id)`, whose `_get_proj` derivation is also
    `org_{org_id}` — the SAME graph. A legacy bound-default key resolving to it
    must therefore REFUSE a concurrent capture of the same session_id instead of
    running beside it. (The registry/selfhost lane mints its default node as
    `org_{name}` via `sdk.org_create` — a DIFFERENT graph from an org-wide
    key's `org_{org_id}`; that lane is the negative case in the next test.)
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import _capture_session_key, _reserve_capture_slot

    org_wide = {"org_id": "team-a"}
    bound_default = {"org_id": "team-a", "graph_id": _LEGACY_DEFAULT_GID,
                     "graph_namespace": "org_team-a"}
    assert _capture_session_key(bound_default, "s") \
        == _capture_session_key(org_wide, "s"), (
            "a legacy default-bound key and an org-wide key over the SAME "
            "physical graph produced different admission buckets — the "
            "#3129 race is reachable for that pair (#3365)")

    baseline = ha_mod._CAPTURE_IN_FLIGHT
    slot = _reserve_capture_slot(_capture_session_key(org_wide, "s"))
    try:
        with pytest.raises(HTTPException) as excinfo:
            _reserve_capture_slot(_capture_session_key(bound_default, "s"))
        assert excinfo.value.status_code == 409, excinfo.value
    finally:
        slot.release()
    assert baseline == ha_mod._CAPTURE_IN_FLIGHT, ha_mod._CAPTURE_IN_FLIGHT
    assert ha_mod._CAPTURE_SESSIONS == {}, ha_mod._CAPTURE_SESSIONS


def test_genuinely_distinct_graphs_keep_distinct_buckets():
    """#3365 NEGATIVE case: the key must still separate DIFFERENT graphs.

    The fix is not "fold every bound key onto the default". In the
    registry/selfhost lane (`sdk.org_create`) the default node's namespace is
    `org_{name}` while an org-wide key opens `org_{org_id}` — TWO different
    physical graphs (`_data_sdk` documents the #2023 divergence) — so folding
    by the binding's `kind` (the `backup_sweep.enumerate_org_graphs` rule for
    its persistent object keys) would refuse a legitimate capture with a false
    409. A ghost binding, a custom graph, and another tenant stay separate too.
    """
    from tortoise.hosted_api import _capture_session_key

    org_wide = _capture_session_key({"org_id": "01ULID"}, "s")
    # registry/selfhost default node: a DIFFERENT physical graph
    registry_default = _capture_session_key(
        {"org_id": "01ULID", "graph_id": "g_def",
         "graph_namespace": "org_acme"}, "s")
    custom_a = _capture_session_key(
        {"org_id": "01ULID", "graph_id": "g_a",
         "graph_namespace": "org_01ULID_g_a"}, "s")
    custom_b = _capture_session_key(
        {"org_id": "01ULID", "graph_id": "g_b",
         "graph_namespace": "org_01ULID_g_b"}, "s")
    # ghost bindings: namespace unresolved → `_data_sdk` 403s before any
    # write, so they must never share a real graph's bucket — NOR each other's
    ghost = _capture_session_key(
        {"org_id": "01ULID", "graph_id": "g_ghost"}, "s")
    ghost_b = _capture_session_key(
        {"org_id": "01ULID", "graph_id": "g_ghost_b"}, "s")
    other_tenant = _capture_session_key({"org_id": "02OTHER"}, "s")

    keys = {org_wide, registry_default, custom_a, custom_b, ghost, ghost_b,
            other_tenant}
    assert len(keys) == 7, sorted(keys)
    # `graph_id=""` is FALSY for `_data_sdk` (`if gid:`) → the org-wide path.
    assert _capture_session_key(
        {"org_id": "01ULID", "graph_id": ""}, "s") == org_wide


def test_capture_graph_name_mirrors_the_sdk_mapping(monkeypatch):
    """#3365 DRIFT GUARD: the gate's restatement must equal `_get_proj`.

    `_graph_name_for_namespace` restates the SDK's namespace→graph-name rule.
    It is deliberately NOT defined in `tortoise/sdk.py`: any added/removed line
    there shifts every `sdk.py:N` citation in
    `docs/product/sdk-rename-table.md` and reds
    `tests/test_sdk_rename_table.py` (MEMORY.md's sdk_rename_table trap). The
    copy is therefore pinned against the REAL `_get_proj` here — driven with a
    recording projection stub, so this does NO graph I/O and cannot depend on
    the test-redirect/lane in which the file runs.

    The probe corpus and the pinned literal set are GENERATED, not
    hand-listed, and both come from `_get_proj`'s own AST rather than from a
    literal SPELLING: every string constant under a CONDITION read by the
    collector — an `if` / `elif` / `while` / conditional-expression test, a
    `match` arm's `case "literal":` pattern or `case other if ...` guard, a
    comprehension's `if` clause, or an `assert` test — is a probe AND must
    equal the pinned set, whatever shape carries it — a comparison
    (`==` / `!=` / `in` / `not in` / `>`, `>=`, …), a `startswith` /
    `endswith` / `__contains__` argument, or a string passed to any other
    call such as `ns.count("zzz")`. A five-literal spot-check was GREEN
    against an added `_get_proj` branch (`startswith("01")` →
    `tenant_{ns}`) because none of its literals was ULID-shaped — exactly
    the "mirror that is nearly right" this guard exists to catch. See the
    corpus construction below.

    The pinned set is a UNION over the TWO places the rule lives: the
    namespace→graph-name derivation was extracted out of `_get_proj` into the
    module-level `_derive_graph_name` (#4240 review F2), and `_get_proj` now
    merely calls it. Scanning `_get_proj` ALONE pins an EMPTY set, so a
    behaviour-preserving extraction reds this guard (it did). Both sources are
    scanned and the union pinned: a pinned literal moved to a THIRD place
    still shrinks the union and reds below, so the guard is NOT relaxed to a
    subset check.
    """
    import ast
    import inspect
    import random
    import textwrap

    import tortoise.embeddings as emb_mod
    import tortoise.hosted_api as ha_mod
    import tortoise.sdk as sdk_mod

    # `_get_proj` warms the embedder on first open (#2952, default ON) — a
    # network/model-bound daemon load the namespace→graph-name mapping cannot
    # depend on. Stub it so the (now much larger) corpus stays cheap: un-stubbed
    # this test cost ~447 s under fleet load, stubbed ~20 s.
    monkeypatch.setattr(emb_mod.EmbeddingModel, "start_warm_up",
                        lambda **kw: None)

    seen: list[str | None] = []
    #: The double INSTANCE of the most recent open — `_opened` returns the
    #: graph name, which is what the mapping parity loop pins, so the binds
    #: `_get_proj` arms on that same instance need their own handle.
    last_proj: list = []
    #: The SDK INSTANCE of the most recent open, for the same reason one level
    #: up: the journal-backed branch must bind THAT object's producer, and
    #: `callable(...)` alone would accept any callable (a lambda, another
    #: method) — the double would be "bound" with the wrong producer while
    #: every structural edge journaled through it.
    last_sdk: list = []

    class _RecordingProj:
        def __init__(self, path=None, graph_name=None, **kw):
            seen.append(graph_name)
            last_proj.append(self)
            self.graph_name = graph_name

        def _bind_journal(self, journal_path):
            """#7951 §17.1: the projection contract `_get_proj` arms.

            Binding is UNCONDITIONAL and fail-closed on the real
            ``FalkorProjection`` (a journal-backed cache refuses an undeclared
            fold), so a double standing in for it must carry the same entry
            point. Recording the path rather than ignoring it keeps this stub
            honest about having been bound, and the caller stays
            non-defensive: a real projection always has this method.
            """
            self.bound_journal = journal_path

        def _bind_structural_edge_recorder(self, recorder):
            """#9553 class 4 (R5): the SECOND contract `_get_proj` arms.

            `_get_proj` binds this beside `_bind_journal`, for the same
            reason — this projection is somebody's live cache — so a double
            standing in for `FalkorProjection` must carry the same entry
            point or `_get_proj` raises `AttributeError` before it can return
            a graph name. Recording it (rather than ignoring it) is what lets
            the mapping test below also pin the bind's CONDITION: `None` when
            no journal is configured, the SDK's own producer when one is
            (#9553's "conditional on the journal" rule, `sdk.py:_get_proj`).
            """
            self.bound_recorder = recorder

    monkeypatch.setattr(sdk_mod, "FalkorProjection", _RecordingProj)

    def _opened(namespace=None, graph_name=None, journal=None):
        sdk = sdk_mod.TortoiseSDK.__new__(sdk_mod.TortoiseSDK)
        last_sdk.append(sdk)
        sdk._proj = None
        sdk._db_uri = None
        sdk._db_path = ":memory:"
        sdk._namespace = namespace
        sdk._graph_name = graph_name
        # #7951 §17.1: ``_get_proj`` binds the journal at construction, so a
        # bare ``__new__`` stand-in must carry the attribute a real ``__init__``
        # always sets — ``None`` = journal-less, the unarmed lane this mapping
        # guard deliberately exercises.
        sdk._event_log_path = journal
        seen.clear()
        last_proj.clear()
        sdk._get_proj()
        return seen[-1]

    # ── probe corpus ──────────────────────────────────────────────────────
    # (a) PREDICATE-DERIVED: every STRING CONSTANT under the CONDITION of
    #     any conditional construct in the SCANNED sources (`_get_proj` and
    #     `_derive_graph_name`) becomes a probe, so a new literal-bearing
    #     branch is exercised — a mirror that does not restate it then fails
    #     the parity loop below. Extraction is
    #     AST-based, not a spelling regex: a constant is collected however
    #     the predicate is spelled — `== "..."`, a single-quoted literal, an
    #     `in` / `not in` test, a tuple/list of literals, an `endswith`, or a
    #     string handed to any other call such as `ns.count("zzz")`.
    #     Scoping to the CONDITION (not the whole construct) is what keeps a
    #     string constant that is NOT a predicate (the URI parse's
    #     `lstrip('/')`) out of the pinned set.
    #     The set of constructs is the LANGUAGE's, not a list of spellings
    #     (rounds 1–3 each closed one more missed spelling: regex `==` /
    #     `startswith`; then an AST operator filter, which still missed
    #     `ns.count("zzz") > 0` / `ns.find("zzz") >= 0`; round 4 found the
    #     `match`/`case` escape below). Every construct that carries a
    #     condition is covered — this is the closed set:
    #       * `if` / `elif` / `while` / `... if ... else ...`
    #         (`ast.If` — `elif` IS a nested `ast.If` — `ast.While`,
    #         `ast.IfExp`) → `.test`
    #       * `match` → each `case`'s PATTERN and its `if` GUARD
    #         (`case "zzz":` is a `MatchValue`, a guard is
    #         `match_case.guard`; NEITHER is an `ast.If`, so both escaped
    #         the round-3 filter: a novel literal in a `match` arm was
    #         invisible to BOTH the probe corpus and the pinned set)
    #       * a comprehension's `if` clauses → `ast.comprehension.ifs`
    #       * `assert` → `.test`
    #     The only conditional construct NOT collected is `except`, whose
    #     "condition" is an exception TYPE — never a string-literal namespace
    #     predicate — so it can carry no literal this guard should pin.
    # The rule lives in TWO places since #4240 review F2: `_get_proj` calls
    # the module-level `_derive_graph_name` for the namespace→graph-name
    # derivation, taking the predicate literals with it. Scan BOTH ASTs and
    # pin the UNION — `_get_proj` alone pins an empty set (reding this guard
    # on a behaviour-preserving extraction), and a literal moved to a THIRD
    # place still shrinks the union and reds below.
    srcs = (
        inspect.getsource(sdk_mod.TortoiseSDK._get_proj),
        inspect.getsource(sdk_mod._derive_graph_name),
    )

    def _string_consts(node: ast.AST) -> set[str]:
        return {n.value for n in ast.walk(node)
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)}

    def _condition_tests(node: ast.AST) -> tuple[ast.AST, ...]:
        """The CONDITION subtrees of a conditional construct; () otherwise.

        One entry per condition the construct evaluates: an `if` / `while` /
        conditional-expression test, every `case` PATTERN + GUARD of a
        `match`, every `if` clause of a comprehension, and an `assert` test.
        """
        if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            return (node.test,)
        if isinstance(node, ast.comprehension):
            return tuple(node.ifs)
        if isinstance(node, ast.Match):
            _conds: list[ast.AST] = []
            for _case in node.cases:
                _conds.append(_case.pattern)
                if _case.guard is not None:
                    _conds.append(_case.guard)
            return tuple(_conds)
        return ()

    predicate_lits: set[str] = set()
    for _src in srcs:
        for _node in ast.walk(ast.parse(textwrap.dedent(_src))):
            for _cond in _condition_tests(_node):
                predicate_lits |= _string_consts(_cond)
    # (b) REAL-CREDENTIAL SHAPES: a production `org_id` is a ULID
    #     ("01"-prefixed Crockford base32) — the shape the old spot-check
    #     lacked — plus the named shapes it carried and a seeded fuzz over the
    #     namespace alphabet.
    corpus: list[str] = ["team-001", "test_x", "tortoise_testing", "test-x",
                         "registry",
                         # #13205: the org arm DELEGATES its composition to
                         # `sdk.org_graph_name`, which strips a leading
                         # `org_`/`team_` before composing so a namespace that
                         # already carries one cannot mint a second (the
                         # measured `team_team_…` production graph). The
                         # stripped literals live in a HELPER, so the AST
                         # collector below — which reads conditions in these
                         # two sources only — cannot see them; these probes are
                         # the deliberate edit that keeps the parity loop
                         # covering the arm. Add a probe whenever the prefix
                         # set changes.
                         "org_x", "team_x", "org_org_x", "team_team_x",
                         "team_test_x", "org_test_x", "team_tortoise_testing",
                         "01J8ZZK4M7HQ3X9Z8R2K6VWPB",
                         "01HZX9K4M7HQ3X9Z8R2K6VWPC", "01ULID"]
    corpus += sorted(predicate_lits)
    # a PREFIX / membership literal only fires with something appended
    corpus += [f"{_lit}{_sfx}" for _lit in sorted(predicate_lits)
               for _sfx in ("x", "01J8ZZK4M7HQ3X9Z8R2K6VWPB")]
    # SUFFIX / INFIX: a literal reused in a non-prefix position is shadowed
    # by an earlier family branch for every `{lit}...` probe above (a
    # namespace beginning `test_` never reaches a later `endswith("test_")`),
    # and the literal is already pinned, so the pinned set is blind to it.
    # `x{lit}` / `x{lit}y` place the literal where no earlier branch owns it,
    # so such a branch reds the PARITY loop instead of hiding.
    corpus += [f"x{_lit}" for _lit in sorted(predicate_lits)]
    corpus += [f"x{_lit}y" for _lit in sorted(predicate_lits)]
    _rng = random.Random(3365)
    _ns_alphabet = "abcdefghijklmnopqrstuvwxyz0123456789-_"
    corpus += ["".join(_rng.choice(_ns_alphabet)
                       for _ in range(_rng.randint(1, 30)))
               for _ in range(48)]
    corpus = list(dict.fromkeys(corpus))

    for ns in corpus:
        opened = _opened(namespace=ns)
        mirrored = ha_mod._graph_name_for_namespace(ns)
        assert opened == mirrored, (
            f"namespace {ns!r}: `_get_proj` opens {opened!r} but the "
            f"admission mirror resolves {mirrored!r} — the gate would bucket "
            f"the request by a graph it never opens (#3365)")

    # Structural half: a NEW predicate in either scanned source must be a
    # deliberate test edit, not silent corpus drift. This pins the UNION of
    # the string literals the TEST conditions carry across BOTH `_get_proj`
    # and `_derive_graph_name`, so a branch introducing a NEW literal reds HERE
    # even when the parity loop cannot see it — e.g. a behaviour-preserving
    # `endswith("zzz")` returning the same `org_{ns}` the else branch would.
    # A branch REUSING an already-pinned literal in a non-prefix position
    # (`endswith("test_")`) adds no new literal, so the pinned set alone is
    # blind to it; the suffix/infix probes in the corpus exercise that
    # position and red parity instead.
    # (Residual, stated precisely — the ONE blind spot left, and it is NOT a
    # spelling. The scan covers `_get_proj` and `_derive_graph_name` only, so
    # a condition whose literal lives OUTSIDE both cannot be seen: a predicate
    # delegating to a helper (`_is_ulid(ns)`) or comparing against a
    # module-level constant (`ns == _TEST_PREFIX`) contributes no string
    # constant here, and a literal-free predicate (`len(ns) == 7`) is the
    # degenerate case of the same thing. Such a branch adds nothing to pin;
    # if it changes the mapping, only the parity loop over the seeded fuzz
    # can catch it, and only when the fuzz names a matching shape. It cannot
    # however move a pinned literal out of BOTH scanned sources unnoticed: the
    # pinned set SHRINKS, and this assertion reds. The collector reads each
    # construct's CONDITION — `if` / `while` / conditional-expression tests,
    # `match` patterns and guards, comprehension `if` clauses, `assert` tests
    # (see the corpus notes above) — so this is a blind spot of REACHABILITY
    # from the scanned ASTs, not an uncollected spelling.)
    # #15956 added this getattr condition inside _get_proj. The corpus above
    # exercises it as a namespace too, although it only controls model warmup.
    assert predicate_lits == {"registry", "test_", "tortoise_test", "test-",
                              "_skip_embed_warmup"}, (
        "_get_proj/_derive_graph_name's namespace predicates changed "
        f"(literals={sorted(predicate_lits)}): re-verify "
        "_graph_name_for_namespace and extend this guard's corpus")
    # explicit graph_name: verbatim, and it wins over the namespace family
    assert _opened(namespace="team-001", graph_name="org_x_g_1") \
        == ha_mod._graph_name_for_namespace("team-001", graph_name="org_x_g_1") \
        == "org_x_g_1"
    # a falsy namespace falls back to the URI's own graph, else "tortoise"
    assert ha_mod._graph_name_for_namespace(None) == "tortoise"
    assert ha_mod._graph_name_for_namespace(None, uri_graph="uri_graph") \
        == "uri_graph"
    # `_data_graph_name` never passes `uri_graph`, so a falsy org_id keys on the
    # literal "tortoise" while `_get_proj` would open the URI's graph — the
    # divergence documented on `_data_graph_name` as unreachable (org_id is a DB
    # key) and benign (all falsy-id requests resolve to one graph).
    assert ha_mod._data_graph_name({"org_id": None}) == "tortoise"

    # #9553 class 4 (R5): the structural-edge recorder is bound beside the
    # journal, CONDITIONAL on one — the same rule the record's own write door
    # applies (a record appended to a scratch buffer must not become a row,
    # because nothing could ever replay it). Pinned here because ACCEPTING the
    # call is not BINDING the right value: a double that only implemented the
    # method would let `_get_proj` hand a journal-less projection the SDK's
    # producer without reding anything.
    assert _opened(namespace="team-001")
    assert last_proj[-1].bound_recorder is None, (
        "a journal-less projection must bind NO structural-edge recorder")
    _opened(journal="x.jsonl")
    assert last_proj[-1].bound_recorder == last_sdk[-1]._record_structural_edge, (
        "a journal-backed projection must bind THE SDK's edge producer — not "
        "merely some callable (bound methods compare by __func__/__self__)")


def test_data_sdk_opens_the_graph_the_gate_keys_on(monkeypatch):
    """#3365 DRIFT GUARD 2: the opener and the admission key agree.

    `_data_sdk` is the only authority on which graph a request opens. For BOTH
    credential branches the gate must bucket by the SAME graph name — and the
    org-wide branch must IGNORE the dict's `graph_namespace`, exactly as
    `_data_sdk` does (the selfhost `org_{name}` divergence it refuses to
    honour), or the gate would key on a graph the request never opens.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as ha_mod

    opened: list[dict] = []
    monkeypatch.setattr(ha_mod, "_make_sdk",
                        lambda **kw: opened.append(kw) or kw)
    monkeypatch.setattr(ha_mod, "_assert_graph_owned", lambda *a, **k: None)

    def _opened_kwargs(org):
        opened.clear()
        ha_mod._data_sdk(org)
        return opened[-1]

    def _opened_name(org):
        """The name the opener will open.

        Load split, stated plainly: for a graph-BOUND org dict this reads the
        verbatim `graph_name=` the opener hands the SDK, so
        `_opened_name(org) == _data_graph_name(org)` is a real cross-check. For
        an ORG-WIDE dict the name is resolved through the same mirror
        `_data_graph_name` calls, so that leg is a CALL-FORM assertion — the
        kwargs checks below carry it — not an independent derivation; the
        value's equality to the real `TortoiseSDK._get_proj` is pinned by
        `test_capture_graph_name_mirrors_the_sdk_mapping`.
        """
        kw = _opened_kwargs(org)
        return (kw["graph_name"] if "graph_name" in kw
                else ha_mod._graph_name_for_namespace(kw["namespace"]))

    # The CALL FORM, asserted non-tautologically: a bound key opens its resolved
    # namespace VERBATIM (`graph_name=`, no namespace resolution), and an
    # org-wide key hands the SDK only `namespace=org_id` — never the dict's
    # `graph_namespace`, which `_data_sdk` deliberately ignores.
    assert _opened_kwargs({"org_id": "team-a", "graph_id": _LEGACY_DEFAULT_GID,
                           "graph_namespace": "org_team-a"}) \
        == {"graph_name": "org_team-a"}
    assert _opened_kwargs({"org_id": "team-a"}) == {"namespace": "team-a"}
    assert _opened_kwargs({"org_id": "01ULID", "graph_namespace": "org_acme"}) \
        == {"namespace": "01ULID"}

    for org in ({"org_id": "team-a"},
                {"org_id": "team-a", "graph_id": _LEGACY_DEFAULT_GID,
                 "graph_namespace": "org_team-a"},
                {"org_id": "team-a", "graph_id": "g_c",
                 "graph_namespace": "org_team-a_g_c"}):
        assert _opened_name(org) == ha_mod._data_graph_name(org), org

    divergent = {"org_id": "01ULID", "graph_namespace": "org_acme"}
    assert ha_mod._data_graph_name(divergent) == "org_01ULID"
    assert _opened_name(divergent) == "org_01ULID"

    # A ghost binding fails closed in BOTH: the opener raises before any write,
    # and the gate keeps it out of every real graph's bucket.
    ghost = {"org_id": "team-a", "graph_id": "g_ghost"}
    with pytest.raises(HTTPException):
        ha_mod._data_sdk(ghost)
    assert ha_mod._data_graph_name(ghost) is None


def test_capture_under_a_legacy_default_bound_key_is_refused(client,
                                                             monkeypatch):
    """#3365 end-to-end: the legacy shape is refused, not served a replay.

    An org-wide capture is in flight when a request carrying a LEGACY key bound
    to the SAME default graph (`graph_id` = that `kind='default'` node's real
    gid, namespace = the org graph name — the production supabase shape) posts
    the same session_id. Before the fix the second request was ADMITTED, read
    `capture_ok = NULL` and was answered 200 + `extraction_mode=replayed` +
    0 extracted while the first attempt then failed — a false success receipt
    (the measured #3129 loss).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    # The default node as `sdk.org_create` mints it and as supabase
    # `set_graph_recording` upserts it: a real gid whose namespace IS the org
    # graph name. Raw registry write so the seed is mode-independent.
    ha_mod._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (g:Graph {id:$gid, org_id:$tid, name:'default', "
        "kind:'default', namespace:$ns, status:'active'})",
        params={"gid": _LEGACY_DEFAULT_GID, "tid": TEST_ORG_ID,
                "ns": "org_team-001"})

    release = threading.Event()

    def _stalled(_self, windowed, session_id, now, **kw):
        release.wait(timeout=30)
        return [], {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _stalled)
    payload = {"conversation": _CONV, "session_id": "s-legacy-shape-3365",
               "harness": _HARNESS}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            # Wait for ADMISSION — the handler's FIRST gate, before any SDK /
            # projection / embedding work — not for the extraction. (Waiting on
            # the extraction entry is cold-start fragile in this file's
            # URI-less lane: pre-extraction warm-up can outlast the transport's
            # wait budget and answer a 504, which is orthogonal to #3365.)
            for _ in range(600):
                if ha_mod._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.05)
            keys = list(ha_mod._CAPTURE_SESSIONS)
            assert keys, "the first capture never reached admission"
            assert keys == [f"{TEST_ORG_ID}:org_team-001:{payload['session_id']}"], (
                f"the admission bucket is not the graph the capture opens: "
                f"{keys} (#3365)")
            # Same GRAPH, different credential SHAPE — the #3365 key pair.
            app.dependency_overrides[get_current_org] = lambda: dict(
                TEST_TEAM, graph_id=_LEGACY_DEFAULT_GID,
                graph_namespace="org_team-001")
            try:
                # The refusal is at admission, so it cannot wait on the first
                # request's (possibly slow) extraction.
                second = await asyncio.wait_for(
                    ac.post("/v1/sessions", json=payload), timeout=30.0)
            finally:
                release.set()
            with suppress(Exception):
                await asyncio.wait_for(first, timeout=30.0)
            return keys, second

    _, second = asyncio.run(_run())

    assert second.status_code == 409, (
        f"a capture under a LEGACY default-bound key returned "
        f"{second.status_code} ({second.text[:200]}) while an org-wide capture "
        f"of the SAME physical graph and session_id was in flight (#3365) — a "
        f"2xx here is the #3129 false receipt with 0 turns extracted")
    assert "Retry-After" in second.headers, second.headers


# ── #3086: the capture WRITE path must not block the loop either ───────────
#
# The tests above pin the EXTRACTION off the loop and deliberately exclude the
# endpoint's own synchronous graph work (the module note at the top: "that is a
# SEPARATE, tracked defect — measured at ~4.75s for a max-size 500-turn
# capture (#3086)"). THESE tests pin that window.
#
# Before #3086 the per-turn store was a loop DUPLICATED between
# `tortoise/sdk.py` and `tortoise/hosted_api.py`, and each iteration issued TWO
# FalkorDB round-trips ON the event loop — a node `MERGE` then a `CONTAINS`
# edge `MERGE` for `{session_id}_t{i}` — i.e. ~1000 blocking calls for a
# 500-turn capture on a single-loop API. The fix is ONE shared writer
# (`_write_capture_turns`) that collapses the store to a single
# `UNWIND $turns` transaction, called from both lanes and run off the loop on
# the capture pool by the hosted lane.
#
# WHY THESE ASSERTIONS AND NOT A WALL-CLOCK GAP: a full-request loop-gap
# budget is not a valid discriminator on a shared/loaded runner. Measured on
# this box, the whole-request worst gap is 6-15s for a 2-TURN capture — a
# floor dominated by per-request setup (projection construction + the
# synchronous capture gates) and by runner scheduling, neither of which
# scales with the turn count and neither of which is this issue's seam. A gap
# budget therefore passes and fails the same way pre- and post-fix, which is
# exactly the "a green test that measures a different window is not evidence"
# trap. These tests instead measure the SAME whole-request window and assert
# the property that actually regressed: the work the capture puts ON the
# event loop must not scale with the number of turns.
#
# (#4465 later removed the largest FIXED contributor to that floor — the
# per-construction schema bootstrap. Re-measured on current main: 12
# projections per 2-turn capture, 7 on the loop, 219 on-loop queries on the
# docker lane / 217 embedded, 182/180 of them that repeated DDL. Post-#4465:
# 44 / 35 on-loop. The wall-clock rationale above is unchanged — the floor is
# still not a turn-count signal — and the numbers here are what
# `test_capture_does_not_repeat_the_schema_bootstrap_on_the_loop` pins.)
CAPTURE_TURNS_LARGE = 500
CAPTURE_TURNS_SMALL = 50
# The on-loop query count is dominated by that fixed per-request setup,
# identical for both sizes. The per-turn loop added ~2 queries per turn, so
# the pre-fix delta between these two sizes was ~900; a batched store adds a
# constant. 60 is generous for a constant and an order of magnitude below the
# per-row shape it must catch.
ON_LOOP_QUERY_DELTA_BUDGET = 60
# Same reasoning as a TIME bound: 900 on-loop round-trips at the ~2.6ms/query
# the issue measured is ~2.3s of hard blocking, versus a constant that is
# ~0 — but the COUNT is what this test asserts (see the note at the assertion
# on why an on-loop TIME budget is not a valid discriminator on this lane).


def _capture_conv(turns: int) -> list[dict]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant",
         "content": f"turn {i} " + ("the database schema needs work " * 3)}
        for i in range(turns)
    ]


def _measure_on_loop_graph_work(monkeypatch, turns: int, sid: str):
    """Run one real hosted capture, returning the GRAPH work the loop did.

    The graph class's ``query`` is wrapped for the duration, so every
    round-trip is attributed to the thread that made it. Only ``MainThread``
    (the event loop — ``TestClient``'s lifespan portal and the monitoring
    threads have their own names) is counted: that is precisely the work a
    stalled loop cannot interleave.
    """
    resp, records, writer_threads = _measure_capture_graph_work(
        monkeypatch, turns, sid)
    on_loop = [d for name, _, d in records if name == "MainThread"]
    return (resp, len(on_loop), sum(on_loop), writer_threads,
            [c for _, c, _ in records])


def _measure_capture_graph_work(monkeypatch, turns: int, sid: str,
                                conversation: list[dict] | None = None,
                                session_gone: bool | int = False):
    """Like ``_measure_on_loop_graph_work``, but returns the per-thread
    ``(thread_name, cypher, duration)`` records so a caller can assert on
    WHICH statements the loop ran, not just how many (#4465).

    ``conversation`` overrides the default turn bodies (#10893 second cycle):
    a test of the entity-linking tail needs turns that actually CARRY a
    reference, and a test that silently ran a reference-free conversation would
    assert a property of code it never reached.

    ``session_gone`` answers the receipt's session-alive probe with "gone"
    (`_session_alive` False) without racing a real DELETE — the only way to
    REACH the delete-race branch, and therefore the orphan sweep, from a
    fixture (`#10893` cycle-4 review, P2 #2: every needle for that branch was
    inert because the ordinary fixture never gets there).

    An INT answers "gone" from that probe ONWARD (1-based), which is what
    reaches the OTHER sweep arm: the handler probes the session TWICE — a
    pre-check before the receipt write and a re-check after it (the receipt
    block's two session-alive probes) — so `2` models the delete landing in that
    window and takes the RE-CHECK arm, while `True` answers the pre-check and
    takes the "already gone" arm. Both arms issue the sweep; measured, they are different lines and
    inlining one of them does not red a test that reaches only the other
    (#14086 review, P2).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import sdk as sdk_mod
    from tortoise.hosted_api import app


    monkeypatch.setattr(
        TortoiseSDK, "_extract_session_v2",
        lambda _self, windowed, session_id, now, **kw: ([], {}))

    graph_cls = type(ha_mod._make_sdk(namespace="registry")._get_proj().g)
    records: list[tuple[str, str, float]] = []
    writer_threads: list[str] = []
    alive_probes = {"n": 0}
    # #3551: the hosted lane now calls the shared SDK primitive, which calls
    # `_write_capture_turns` from `tortoise/sdk.py` — patch the DEFINITION site,
    # not a hosted-module alias (hosted no longer imports it).
    orig_writer = sdk_mod._write_capture_turns

    def _timed_query(self, method, cypher, *args, **kwargs):
        started = time.perf_counter()
        try:
            if " ".join(cypher.split()) == _SESSION_ALIVE:
                alive_probes["n"] += 1
                gone = session_gone is True or (
                    isinstance(session_gone, int)
                    and not isinstance(session_gone, bool)
                    and alive_probes["n"] >= session_gone)
                if gone:
                    return _SessionAliveAnswered(False)
            return method(self, cypher, *args, **kwargs)
        finally:
            records.append((threading.current_thread().name,
                            " ".join(cypher.split()),
                            time.perf_counter() - started))

    def _wrapped_writer(*args, **kwargs):
        writer_threads.append(threading.current_thread().name)
        return orig_writer(*args, **kwargs)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            return await ac.post(
                "/v1/sessions",
                json={"conversation": (conversation if conversation is not None
                                       else _capture_conv(turns)),
                      "session_id": sid})

    # Read-only graph calls can block the event loop just as writes can.
    with monkeypatch.context() as capture:
        for method in ("query", "ro_query"):
            capture.setattr(graph_cls, method, partialmethod(_timed_query, getattr(graph_cls, method)))
        capture.setattr(sdk_mod, "_write_capture_turns", _wrapped_writer)
        resp = asyncio.run(_run())
    # #5049: the capture route is not exempt from the transport wait bound, so a
    # 504 here is a non-answer — INCONCLUSIVE, never the bare FAIL every caller
    # (both `_measure_on_loop_graph_work` and this helper's direct callers)
    # would otherwise read off `resp.status_code`. Converting the LOWER seam
    # covers every caller; converting the wrapper alone left the direct callers
    # reading the refusal as a FAIL.
    require_answered(resp, what=f"POST /v1/sessions answered (capture {sid})")
    return resp, records, writer_threads


def test_capture_write_does_not_scale_loop_blocking_with_turns(
        client, monkeypatch):
    """#3086: the capture's ON-LOOP graph work is constant in turn count.

    Same whole-request window (setup included) for both sizes, so the fixed
    per-request cost — which is NOT this issue's seam — cancels in the delta
    and the remaining signal is exactly the per-turn store.

    Mutation check (must stay true): restoring the per-turn loop (node MERGE +
    CONTAINS MERGE per turn) ON the loop puts ~900 extra on-loop queries on the
    500-turn capture, failing the count delta; and
    keeping a per-row walk but merely moving it into an off-loop writer still
    fails the single-`UNWIND` assertion below (the batching win is lost even
    though the loop stops blocking). No WALL-CLOCK gap budget is asserted: on
    a shared/loaded runner the whole-request gap is dominated by the fixed
    per-request SDK/bootstrap cost (measured 6-15s even for a 2-TURN capture)
    and by runner scheduling, so a gap budget passes and fails identically
    pre- and post-fix — the "measures a different window" trap.
    """
    small_resp, small_q, _, _, _ = _measure_on_loop_graph_work(
        monkeypatch, CAPTURE_TURNS_SMALL, "loop-scale-small-3086")
    assert small_resp.status_code == 200, small_resp.text[:300]
    large_resp, large_q, _, writer_threads, cyphers = \
        _measure_on_loop_graph_work(
            monkeypatch, CAPTURE_TURNS_LARGE, "loop-scale-large-3086")
    assert large_resp.status_code == 200, large_resp.text[:300]

    assert writer_threads, (
        "the hosted capture never called the shared turn writer — the turn "
        "store is forked again or the write did not happen (#3086)")
    assert all(name.startswith(("tortoise-capture-write", "capture-extract"))
               for name in writer_threads), (
        f"the turn writer ran on {writer_threads!r}, not a dedicated capture "
        f"pool — the per-turn graph work is back on the event loop (#3086)")

    # The store is ONE batched transaction whatever thread runs it: exactly one
    # `UNWIND $turns` statement and none of the old per-row node writes. This
    # is what a per-row walk moved off the loop would break (the batching win
    # would be silently lost).
    batched = [c for c in cyphers if "UNWIND $turns AS turn" in c]
    per_row = [c for c in cyphers if "MERGE (t:Point {id:$id})" in c]
    assert len(batched) == 1, (
        f"a {CAPTURE_TURNS_LARGE}-turn capture issued {len(batched)} "
        f"`UNWIND $turns` statement(s) — the turn store is no longer a single "
        f"batched transaction (#3086)")
    assert not per_row, (
        f"the per-row turn write is back ({len(per_row)} statement(s)) — "
        f"batching was reverted to one graph round-trip per turn (#3086)")

    q_delta = large_q - small_q
    assert q_delta < ON_LOOP_QUERY_DELTA_BUDGET, (
        f"a {CAPTURE_TURNS_LARGE}-turn capture put {large_q} graph queries on "
        f"the event loop vs {small_q} for {CAPTURE_TURNS_SMALL} turns "
        f"(delta {q_delta}, budget {ON_LOOP_QUERY_DELTA_BUDGET}) — the turn "
        f"store is per-row again: ~1000 blocking round-trips for 500 turns "
        f"freeze the single event loop and take /health down with it (#3086)")

    # The on-loop TIME delta is deliberately NOT asserted (it is measured and
    # reported in the message above for diagnostics). On this lane the on-loop
    # time is dominated by the fixed per-request SDK/bootstrap cost, which
    # varies by seconds run to run — measured +1.24s between a 50- and a
    # 500-turn capture with ZERO extra queries. A time threshold that reds on a
    # correctly-fixed tree is a bad gate; the COUNT delta is deterministic
    # (pre-fix +876, post-fix constant) and is what actually scales with turns.


def test_capture_turn_store_is_one_batched_implementation(client, monkeypatch):
    """#3086: the SDK and hosted lanes share ONE turn writer, and it is
    idempotent.

    * IDENTITY — the hosted module must call the SDK's writer (the same
      function object), not a private copy. A future re-fork fails here.
    * IDEMPOTENCY — a re-capture of the same session_id must leave exactly one
      turn Point per ``{session_id}_t{i}``. A single ``UNWIND $turns``
      statement means a partial failure can only be a partial BATCH, so
      per-row idempotency on the deterministic ids is what makes a retry
      converge instead of duplicating (#3086).
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import sdk as sdk_mod
    from tortoise.hosted_api import app

    writer = getattr(sdk_mod, "_write_capture_turns", None)
    assert writer is not None, (
        "the shared batched turn writer (_write_capture_turns) is missing "
        "from tortoise/sdk.py (#3086)")
    # #3551: the shared seam the hosted lane must reach is the primitive that
    # owns the :Session MERGE + turn store (it delegates to `_write_capture_turns`
    # in sdk.py). The hosted module re-exports it, and the identity must hold.
    assert getattr(ha_mod, "_write_session_and_turns", None) is \
        sdk_mod._write_session_and_turns, (
            "the hosted capture lane does not call the SDK's shared writer "
            "(_write_session_and_turns) — the capture store is forked again "
            "(the drift class #3086/#3551 deletes)")

    monkeypatch.setattr(
        TortoiseSDK, "_extract_session_v2",
        lambda _self, windowed, session_id, now, **kw: ([], {}))

    sid = "batched-3086"

    async def _post():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            return await ac.post(
                "/v1/sessions",
                json={"conversation": _capture_conv(CAPTURE_TURNS_SMALL),
                      "session_id": sid})

    first = asyncio.run(_post())
    assert first.status_code == 200, first.text[:300]
    second = asyncio.run(_post())
    assert second.status_code == 200, second.text[:300]

    sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
    rows = sdk._get_proj().g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point) "
        "WHERE t.is_episodic = true RETURN count(t)",
        params={"sid": sid}).result_set
    turn_count = rows[0][0] if rows else 0
    assert turn_count == CAPTURE_TURNS_SMALL, (
        f"a re-capture of {CAPTURE_TURNS_SMALL} turns left {turn_count} turn "
        f"Points — the batched writer's per-row MERGE must be idempotent on "
        f"the deterministic {{sid}}_t{{i}} ids (#3086)")

    # The node shape the shared writer produces (the loop it replaced wrote
    # exactly these) — a re-capture that changed any of them would silently
    # break the read path.
    props = sdk._get_proj().g.query(
        "MATCH (t:Point {id:$tid}) RETURN t.content, t.pointKind, t.speaker, "
        "t.is_episodic, t.status, t.is_operator, t.content_hash IS NOT NULL",
        params={"tid": f"{sid}_t0"}).result_set
    assert props, "the shared writer created no turn node"
    content, point_kind, speaker, is_episodic, status, is_operator, has_hash = \
        props[0]
    assert point_kind == "event", point_kind
    assert speaker == "user", speaker
    assert is_episodic is True, is_episodic
    assert status == "draft", status
    assert is_operator is False, is_operator
    assert has_hash is True, "the turn carries no content_hash"
    assert content.startswith("[user] turn 0 "), content


# ── #4465: the capture must not re-run the schema bootstrap per projection ──
#
# Every on-loop `_get_proj()` construction used to re-run the projection's
# whole schema bootstrap (~26 idempotent DDL statements, already satisfied).
# A hosted capture constructs ~12 projections (7 of them on the event loop),
# so the SAME 26 statements ran 7 times ON the loop for a schema that had not
# changed: measured on the docker lane, 182 of the capture's 219 on-loop
# queries (180 of 217 embedded). #3086 fixed what SCALED with turns; this is
# the constant it left behind.
#
# The fix is a one-round-trip completeness probe that lets the sweep run only
# when it has work to do (tortoise/projection/__init__.py::_schema_is_current).
# The assertion below is deliberately about WHICH statements the capture ran,
# not a raw count: a count budget is sensitive to unrelated capture-path
# changes, whereas "the repeated DDL is gone" is the defect itself and is
# lane-stable (0 repeats after, vs once per construction before). It spans ALL
# threads because #4451 moved the write-op metering off the loop, so a
# correct Docker/URI-lane capture now issues ZERO graph queries on MainThread
# — and a per-projection re-bootstrap is the defect on whichever thread it
# lands.
_SCHEMA_SWEEP_PREFIXES = (
    "CREATE INDEX FOR",   # range DDL: Point/Document/entity/Session
    "DROP INDEX ON",      # the #3154 boolean purge
)

#: A capture touches at most TWO graphs that can be cold — the tenant graph
#: and the control-plane registry — so any statement appearing more often than
#: that was a REPEATED sweep, not a second graph's first bootstrap. (In the
#: measured runs both graphs are already warm, so the real count is 0.)
_MAX_GRAPHS_PER_CAPTURE = 2


def _is_schema_sweep(cypher: str) -> bool:
    """Statements that a fully-indexed graph makes redundant.

    The vector-index API probe (`CALL db.idx.vector.createNodeIndex` and its
    Cypher-native fallback) is NOT here: distinguishing the two APIs is 1–2
    round trips that `CALL db.indexes()` cannot answer, and it is not
    *repeated schema* work.
    """
    return (cypher.startswith(_SCHEMA_SWEEP_PREFIXES)
            or "fulltext.createNodeIndex" in cypher
            or "fulltext.drop" in cypher)


def test_capture_does_not_repeat_the_schema_bootstrap_on_the_loop(
        client, monkeypatch):
    """#4465: the capture must not re-run the schema sweep per projection.

    Pre-fix every on-loop projection construction re-ran the full sweep, so
    each of the 26 statements appeared once per construction (7x on the
    docker lane, measured). Post-fix the first construction on a cold graph
    may sweep and every later one probes, so no statement may appear more
    than once per graph the capture actually opened.

    Mutation check (must stay true): removing the `_schema_is_current()`
    guard from `_ensure_indexes` makes this fail — measured 7x repetition,
    168 sweep statements on the loop (182 including the health probes).
    """
    resp, records, _ = _measure_capture_graph_work(
        monkeypatch, CAPTURE_TURNS_SMALL, "loop-bootstrap-4465")
    assert resp.status_code == 200, resp.text[:300]

    all_cyphers = [c for _name, c, _d in records]
    assert all_cyphers, (
        "the capture issued NO graph queries — the graph class's `query` was "
        "not instrumented, so this run proves nothing")

    sweep = [c for c in all_cyphers if _is_schema_sweep(c)]
    repeated = sorted({c for c in sweep
                       if sweep.count(c) > _MAX_GRAPHS_PER_CAPTURE})
    assert repeated == [], (
        f"the capture re-ran already-satisfied schema DDL: "
        f"{repeated[:4]} (each repeated "
        f"{sweep.count(repeated[0])}x; {len(sweep)} sweep statement(s) in "
        f"total, cap {_MAX_GRAPHS_PER_CAPTURE} = one first bootstrap for the "
        f"tenant graph and one for the registry) — every projection "
        f"construction is bootstrapping again (#4465)")


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8582: the deterministic refusal pin for this module's client seams.

    ``POST /v1/sessions`` is the route the #8000 lane measured 16 FAIL reads on
    in this file, and it is not exempt from the bound. No load and no wait: the
    bound is forced to 0 s, so the refusal comes from the REAL
    ``WaitBoundMiddleware``. The plain-client control is the non-vacuity leg —
    it goes RED if the route is ever exempted (the middleware stops refusing),
    so the conversion cannot silently become dead code.
    """
    import asyncio

    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT, app

    assert ("POST", "/v1/sessions") not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)

    async def _plain_client_status() -> int:
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test") as ac:
            return (await ac.post("/v1/sessions", json={})).status_code

    assert asyncio.run(_plain_client_status()) == 504

    async def _through_the_seam() -> None:
        async with _verdict_async_client(app, base_url="http://test") as ac:
            await ac.post("/v1/sessions", json={})

    with pytest.raises(pytest.skip.Exception) as excinfo:
        asyncio.run(_through_the_seam())
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/sessions answered" in message


# ═══════════════════════════════════════════════════════════════════════════════
# #10893 (SECOND CYCLE) — the capture's POST-WRITE TAIL must not run on the loop
# ═══════════════════════════════════════════════════════════════════════════════
# The first cycle removed probe-start work from the request's accounting; after
# the deploy `/v1/search` still reported `pre_handler 5996.5` — six seconds
# BEFORE its handler ran, on a box with a single uvicorn worker. The reopened
# issue's own evidence named the mechanism from outside the process:
# `hosted_api.py in capture_session` -> `graph_ops.py in wrapper` on the loop
# thread, one 5.38 s episode.
#
# Every graph leg OUTSIDE the post-write tail was already offloaded (#4625 legs 62
# and 72); the POST-WRITE TAIL was the residue, and it ran wholly inline: the
# entity-linking pass (two round trips per turn that carries a reference), the
# receipt probes and the bucket count, the delete-race sweep, the onboarding
# state writes, the write-verb enrichment read, and the `capture_ok` stamp.
#
# Measured on the embedded lane at the fixing commit's parent (40 turns, every
# third carrying a `repo#N` reference): 57 graph round trips ON the event loop
# (70-250 ms of loop occupancy across runs here; 105.0 ms on the sample the fix
# was measured on). After the tail moved to the capture pool the on-loop residual
# is 6 statements, ~10-40 ms across runs here — the SCHEMA/BOOTSTRAP PROBE trio,
# 2x each of `MATCH (n) RETURN 1 LIMIT 1`, `CALL db.indexes()` and the
# `search_keys` index MATCH. The COUNT is the stable observation (6/6 runs); the
# millisecond figure is host-dependent and nothing asserts it.
#
# ⛔ THOSE SIX ARE NOT WHAT
# `test_capture_does_not_repeat_the_schema_bootstrap_on_the_loop` PINS. Its
# `_is_schema_sweep` matches the index DDL (`CREATE INDEX FOR` / `DROP INDEX ON` /
# the fulltext API) and deliberately excludes the vector-index PROBE those
# statements are — so it never sees them, and this test's green says nothing about
# them. They are the pre-existing bootstrap this PR does not address.
#
# ⛔ NO WALL-CLOCK BUDGET HERE, for the reason stated at
# `test_capture_write_does_not_scale_loop_blocking_with_turns`: on a shared
# runner a time bound passes and fails identically pre- and post-fix. The
# assertion is WHICH THREAD the tail's statements ran on, which is deterministic.

#: Statements that belong to the capture's post-write tail. Each is matched as a
#: substring of the whitespace-normalised cypher, so a reformat cannot hide one.
_CAPTURE_TAIL_STATEMENTS = {
    # the entity-linking pass — target resolution, per-turn, and its SET
    "o.name ENDS WITH": "entity-link target resolution",
    "s.entity_links_attempted": "entity-link counters",
    # the onboarding state writes (#2002 first-capture checkpoint + receipt)
    "MERGE (n:OnboardingState {org_id: $org_id})": "the onboarding state write",
    "MERGE (s:OnboardingStep {org_id: $org_id, step_id: $step_id})":
        "the first-capture checkpoint",
    # the write-verb enrichment read (raw belief columns)
    "n.posterior_alpha, n.ep_alpha": "the write-verb enrichment read",
    # the recorded outcome
    "SET s.capture_ok=$ok": "the capture_ok stamp",
}

#: Statements that LOOK like this tail and are not, named so their absence from
#: the two sets below is deliberate rather than an oversight.
#:
#: Both spellings of the #4625 leg-62 probe (`_capture_session_probe_off_loop`'s
#: `OPTIONAL MATCH` in `hosted_api.py`) already ran off the loop through
#: `asyncio.to_thread` BEFORE this change, and `TortoiseSDK._capture_session`'s
#: prior-capture read (the `OPTIONAL MATCH (s:Session {id:$sid})` that fills
#: `session_row` in `tortoise/sdk.py`) is not on the hosted path at all — cited by
#: SYMBOL, not by line: the block was `sdk.py:19601-19605` before the `origin/main`
#: `e0accb8fe6` merge and is `sdk.py:19632-19636` after it (+31, re-derived by
#: reading the tree, not computed from the number), which is exactly the rot a
#: numbered cite invites.
#: Pinning them as this PR's tail made two of its assertions INERT: the
#: prohibition half can never fire (those statements cannot appear on
#: ``MainThread``), and the presence half was satisfied by a pre-existing leg the
#: moment ``POST /v1/sessions`` ran, whatever the tail did (cycle-3 review,
#: finding 1).
_PRE_EXISTING_OFFLOAD_LEGS = {
    "count(s) AS n, s.capture_ok AS ok": "the #4625 leg-62 probe",
    "s.capture_extractor AS extractor": "the #4625 leg-62 probe",
}

#: A session-alive probe is `MATCH (s:Session …) RETURN count(s)`; the exact
#: spelling varies with the optional-return shape, so prohibition matches it as
#: a SUBSTRING (a false positive there is a loud test failure, not a silence).
_SESSION_ALIVE = "MATCH (s:Session {id:$sid}) RETURN count(s)"


def _is_a_pre_existing_offload(cypher: str) -> bool:
    """True when the statement belongs to a leg that ALREADY ran off the loop.

    ``_PRE_EXISTING_OFFLOAD_LEGS`` names the #4625 leg-62 probe's two spellings,
    which live in ``_capture_session_probe_off_loop`` and have run through
    ``asyncio.to_thread`` since before this change. They are TAIL-ADJACENT: in
    neither ``_CAPTURE_TAIL_STATEMENTS`` (the prohibition set) nor
    ``_TAIL_MUST_BE_ISSUED`` (the presence set) — they are the statements the
    NEEDLE loop is told to EXEMPT, and no NEEDLE catches an on-loop copy of them
    (they match zero of the six). ⛔ The session-alive arm is a different matter:
    the probe CONTAINS ``_SESSION_ALIVE``, and that arm never consults this
    exemption (`if any(_SESSION_ALIVE in c for c in on_loop)`), so an on-loop
    copy IS caught — by that arm, not by a needle (see the paragraph below).

    ⛔ WHAT THIS EXEMPTION CAN AND CANNOT DO, measured rather than assumed
    (#14086 review, P2). An on-loop copy of the probe is still CAUGHT — by the
    prohibition's `session-alive` leg, which consults no exemption and matches the
    probe's statement as a substring (mutant-verified: inlining `_probe` reds this
    test with `session-alive probe: MATCH (s:Session {id:$sid}) RETURN count(s)`).
    What the exemption covers is the TAIL-NEEDLE legs, which can never see the
    probe anyway: it READS ``s.capture_ok AS ok`` (it never SETs one) and matches
    ZERO of the six tail needles. So the exemption changes no verdict today; it is
    a declared record with a caller, so that a probe which ever matches a tail
    needle is not re-accused as new residue.

    It is a SUBSTRING test for the same reason prohibition is: the probe's query
    is assembled around these fragments and its exact spelling moves.
    """
    return any(needle in cypher for needle in _PRE_EXISTING_OFFLOAD_LEGS)


class _SessionAliveAnswered:
    """The `_session_alive` probe's own result, answered without a graph read.

    `hosted_api._session_alive` reads `.result_set` and returns `count > 0`, so
    `_SessionAliveAnswered(False)` is the delete-race answer — the branch that
    runs `_sweep_orphaned_writes` — produced without racing a real DELETE.
    """

    def __init__(self, alive: bool):
        self.result_set = [[1 if alive else 0]]

#: The thread-name prefixes the dedicated capture pools give their workers
#: (`_CAPTURE_EXECUTOR` and, for record-phase writes, `_CAPTURE_WRITE_EXECUTOR`).
#: The tail must be observed ON one of these, not merely off `MainThread`: the
#: shared default executor (`asyncio_N`) is the #3060 starvation the dedicated
#: pool exists to prevent.
_CAPTURE_POOL_PREFIXES = ("capture-extract", "tortoise-capture-write")

#: Statements the fixture must issue MORE THAN ONCE, matched by EXACT equality
#: on the whitespace-normalised cypher.
#:
#: *Why exact, while prohibition is a substring:* the leg-62 probe's
#: ``OPTIONAL MATCH (s:Session {id:$sid}) RETURN count(s) AS n, …`` CONTAINS
#: ``_SESSION_ALIVE``, so a substring presence needle would again be satisfied by
#: a leg this change never touched — the same inertness, one set over.
#:
#: *Why a count:* the receipt block probes the Session TWICE — the pre-check
#: (write no receipt for a Session already deleted, the T1-P12 orphan guard) and
#: the post-write re-check (compensate when the delete raced the PATCH). Both are
#: fail-open arms, so DELETE one of them and the other still issues the statement:
#: a "present at least once" needle cannot see the edit, and the mutant is exactly
#: the "deleted, not offloaded" failure this test says it catches.
_TAIL_MUST_BE_ISSUED_N_TIMES = {
    _SESSION_ALIVE: ("the receipt's session-alive pre-check and re-check", 2),
}


def _ref_conversation(turns: int) -> list[dict]:
    """Turns where every third carries a `repo#N` reference.

    The reference matters: without one `extract_refs` returns nothing and the
    linking pass does no graph work at all, so the test would pass over an
    on-loop linker that had never been exercised.
    """
    out = []
    for i in range(turns):
        if i % 3 == 0:
            body = (f"turn {i} the database schema needs work on "
                    f"daniel-ospina/tortoise#{100 + i} before the storage "
                    f"migration lands")
        else:
            body = f"turn {i} the database schema needs work " * 3
        out.append({"role": "user" if i % 2 == 0 else "assistant",
                    "content": body})
    return out


def test_the_capture_post_write_tail_never_runs_on_the_event_loop(
        client, monkeypatch):
    """#10893 (second cycle): the tail is capture-pool work, not loop work.

    Mutation check (must stay true) FOR THE LEGS THIS FIXTURE REACHES: restoring
    any one of them inline puts its statements back on ``MainThread`` and fails
    the first assertion. Deleting the work instead fails the second, for the
    rows in ``_TAIL_MUST_BE_ISSUED`` — the ones this fixture actually ISSUES.

    ⛔ THE CLAIM IS SCOPED, NOT UNIVERSAL (#14086 review, P2). Two declared tail
    legs are INERT in THIS fixture: `s.entity_links_attempted` (its SET fires
    only when a link was ATTEMPTED, and `_resolve_targets` never creates an
    Object on an empty graph) and the write-verb enrichment read
    (`n.posterior_alpha, n.ep_alpha` — `_measure_capture_graph_work` stubs the
    extractor to emit nothing, so `if extracted:` is never entered). An inline
    copy of either would NOT red here. The link PASS is still caught by its
    sibling needle (`o.name ENDS WITH`); the enrichment read is UNCOVERED — see
    the residual note on `_TAIL_MUST_BE_ISSUED` below, so nobody reads this
    test's green as evidence about that leg.
    """
    resp, records, _writer = _measure_capture_graph_work(
        monkeypatch, 40, "tail-off-loop-10893",
        conversation=_ref_conversation(40))

    require_answered(resp, what="POST /v1/sessions answered (40-turn tail run)")
    assert resp.status_code == 200, resp.text[:300]

    on_loop = [c for name, c, _d in records if name == "MainThread"]
    all_cyphers = [c for _n, c, _d in records]

    offenders = [
        f"{label}: {c[:110]}"
        for c in on_loop
        if not _is_a_pre_existing_offload(c)
        for needle, label in _CAPTURE_TAIL_STATEMENTS.items()
        if needle in c
    ]
    if any(_SESSION_ALIVE in c for c in on_loop):
        offenders.append(f"session-alive probe: {_SESSION_ALIVE}")
    assert not offenders, (
        "the capture's post-write tail is back on the event loop — every "
        "request behind it on the single uvicorn worker pays that time as "
        "`pre_handler` (#10893):\n  " + "\n  ".join(offenders))

    for needle, label in _TAIL_MUST_BE_ISSUED.items():
        assert any(needle in c for c in all_cyphers), (
            f"{label} was never issued — the tail was deleted, not offloaded "
            f"(expected a statement containing {needle!r})")

    for needle, (label, want) in _TAIL_MUST_BE_ISSUED_N_TIMES.items():
        issued = [c for c in all_cyphers if c == needle]
        assert len(issued) >= want, (
            f"{label} was issued {len(issued)} time(s), expected at least "
            f"{want} — one of the two fail-open guards was DELETED, not "
            f"offloaded (the #4625 leg-62 probe also mentions this statement, "
            f"but as part of a longer query, so it cannot satisfy this): "
            f"{[c[:100] for c in all_cyphers if needle in c]}")

    # ⛔ "not on MainThread" is NECESSARY BUT NOT SUFFICIENT. `asyncio.to_thread`
    # and any `run_in_executor(None, …)` put the tail on the SHARED default
    # executor's `asyncio_N` workers — which is exactly the #3060 starvation the
    # dedicated pool exists to prevent — and that placement satisfies the
    # prohibition above. So the positive half is pinned too, on the thread NAME
    # (the same house check `test_10893_capture_off_loop.py` applies to the
    # mint). The session-alive probe is matched by EXACT equality for the reason
    # `_TAIL_MUST_BE_ISSUED_N_TIMES` records: the #4625 leg-62 probe CONTAINS it
    # and runs on `asyncio_0` BY DESIGN — that is `_PRE_EXISTING_OFFLOAD_LEGS`,
    # not this tail (#14086 cycle-4 review, F3).
    mispooled = [
        f"{label}: ran on {name!r}"
        for name, c, _d in records
        if not str(name).startswith(_CAPTURE_POOL_PREFIXES)
        for needle, label in _CAPTURE_TAIL_STATEMENTS.items()
        if needle in c
    ]
    mispooled += [
        f"session-alive probe: ran on {name!r}"
        for name, c, _d in records
        if not str(name).startswith(_CAPTURE_POOL_PREFIXES) and c == _SESSION_ALIVE
    ]
    assert not mispooled, (
        "the capture's post-write tail ran off the event loop but NOT on the "
        f"capture pool (expected every tail statement on a "
        f"`{_CAPTURE_POOL_PREFIXES}*` thread). The shared default executor's "
        "workers are what every other `to_thread` caller waits behind, so a long "
        "or stalled tail there starves them — `_run_off_loop(_CAPTURE_EXECUTOR, "
        "…)` is the seam (#3060):\n  " + "\n  ".join(mispooled))


#: The tail statements THIS fixture is guaranteed to reach, so their ABSENCE is
#: a real failure ("the work was deleted, not offloaded").
#:
#: The two `_CAPTURE_TAIL_STATEMENTS` members left out are named here rather than
#: silently dropped. Both stay in the PROHIBITION set (an on-loop copy is still a
#: bug), but neither is PRESENT under this fixture, so in this test they are
#: INERT in both directions — and the honest consequence is stated rather than
#: implied (#14086 review, P2):
#:   * `s.entity_links_attempted` — its SET fires only when the linking pass
#:     ATTEMPTED a link, and `_resolve_targets` never creates an Object, so with
#:     an empty graph nothing resolves. The link PASS itself IS covered, by its
#:     sibling needle `o.name ENDS WITH`.
#:   * the write-verb enrichment read (`n.posterior_alpha, n.ep_alpha`) —
#:     `_measure_capture_graph_work` stubs the extractor to emit nothing, so
#:     the write-verb leg's `if extracted:` branch is never entered and
#:     `_enrichment_read`
#:     never runs. ⛔ UNCOVERED RESIDUAL: no test in this tree asserts WHICH THREAD
#:     that leg runs on, so returning it inline would be silent here. The evidence
#:     is a discriminating count, not a bare list of hits. It EXCLUDES this file,
#:     which carries the needle five times — twice in code (the dict row and the
#:     excluded-rows tuple) and three in prose (the tail test's docstring above,
#:     this bullet, and the command below), so an unfiltered `grep -ci thread`
#:     counts this sentence as a hit:
#:         grep -rn 'posterior_alpha, n.ep_alpha' tests/ --include='*.py' \
#:             --exclude=test_capture_loop_responsiveness.py | grep -ci thread
#:         -> 0        (14 rows across 8 files — 12 cypher literals and 2 prose
#:                      quotes — and none is a thread assertion)
#:     The tests that touch the leg assert its ARMS, never its thread: the
#:     non-fatal warning on failure (`tests/test_hosted_api.py`'s
#:     `test_capture_enrichment_failure_never_500s_committed_capture` and
#:     `tests/test_capture_session.py`'s
#:     `test_phase_e_sdk_mirror_verification_fail_open_omits_marker`) and
#:     `ep_updated is True` on success (`tests/test_hosted_api.py`'s
#:     `test_capture_ingest_ep_user_visible_e2e5`).
#:     Making the fixture reach it needs the extractor stub replaced with a
#:     realistic extraction, which is a fixture redesign this change does not carry.
#:
#: ⛔ AND NOT EVERY TAIL LEG CAN BE A NEEDLE AT ALL. The receipt write
#: (`_update_onboarding_state`) keys on an OPERATIONAL field, so it routes to
#: `_write_jsonb_fields_cas` — a registry CAS (`_make_sdk(namespace="registry")`,
#: or `write_operational_state` on the default graph for the selfhost org), or a
#: Supabase jsonb PATCH. NONE of those is an `OnboardingState`/`OnboardingStep`
#: MERGE, so the `MERGE (n:OnboardingState …)` needle beside it is satisfied by a
#: DIFFERENT writer — which is why this table read green over an unwatched third
#: leg (#14086 review, P2). Its statement is also LANE-DEPENDENT (registry Cypher
#: vs a Supabase PATCH that emits none), so a needle would be inert on one lane;
#: it is watched by a RECORDER instead
#: (`test_the_receipt_write_runs_on_the_capture_pool`), on the seam's own
#: calling thread. Same reason `_PRE_EXISTING_OFFLOAD_LEGS` is consulted by
#: `_is_a_pre_existing_offload` rather than left as a declaration.
_TAIL_MUST_BE_ISSUED = {
    k: v for k, v in _CAPTURE_TAIL_STATEMENTS.items()
    if k not in ("s.entity_links_attempted", "n.posterior_alpha, n.ep_alpha")
}


#: The delete-race sweep's own statements (`hosted_api.py`'s
#: `_sweep_orphaned_writes`). ⛔ They are reachable ONLY when the receipt's
#: session-alive pre-check answers "gone", which the ordinary tail fixture never
#: produces — so a needle added for it without a fixture that reaches the branch
#: is INERT in both directions (#10893 cycle-4 review, P2 #2: the mutant that
#: inlines the sweep red nothing). This is the fixture and the needle together.
_SWEEP_STATEMENTS = {
    "MATCH (p:Point) WHERE p.id IN $ids DETACH DELETE p":
        "the delete-race orphan sweep",
    # The sweep deletes THREE kinds of orphan, and all three are reachable under
    # this fixture (measured: all issued on `capture-extract_0`). Pinning only
    # the Point delete left the Event and Source deletes unwatched by both loops
    # below, so an on-loop copy of either was silent (#10893 cycle-5 review, P2):
    # `_SWEEP_EVENT_DELETE_CYPHER` (in `hosted_api.py`, appended to the sweep's
    # own match) and the Source delete.
    "MATCH (e:Event) WHERE e.eventId = $eid DETACH DELETE e":
        "the delete-race Event sweep",
    "MATCH (src:Source {url:$url}) DETACH DELETE src":
        "the delete-race Source sweep",
}


def _assert_the_sweep_never_runs_on_the_loop(records, *, arm: str,
                                            alive_probes: int) -> None:
    """The four assertions every sweep arm owes, shared by both arms.

    Factored out because the delete-race branch has TWO sweep call sites (the
    receipt re-check window, and the session already gone at the pre-check) and
    a test that reaches one of them
    is silent about the other — measured: inlining the sweep in the re-check
    arm only left the "already gone" test GREEN (#14086 review, P2). Both arms
    now call this.

    ⛔ `alive_probes` is what says WHICH arm ran, and it is asserted FIRST. Both
    arms issue the SAME three sweep statements from the SAME pool, so the other
    three assertions cannot tell them apart: forcing `session_gone=True` into
    the re-check row (i.e. collapsing it onto its sibling's branch) left that
    row GREEN before this count existed (#14086 review, P2). The ordinal is the
    only arm-dependent observable the fixture exposes — the pre-check arm
    answers the first `_session_alive` "gone", the re-check arm answers the
    first "alive" and the second "gone".
    """
    # ⛔ WHICH ARM: the session-alive probe count, before anything about threads.
    observed = sum(1 for _n, c, _d in records if c == _SESSION_ALIVE)
    assert observed == alive_probes, (
        f"this row is supposed to drive the {arm} sweep arm, which probes "
        f"`_session_alive` {alive_probes}x, but it probed {observed}x — so the "
        "capture took the OTHER arm (or a new query was added ahead of the "
        "pre-check and shifted the ordinal). The sweep needles below are "
        "identical in both arms, so without this count the row passes on its "
        "sibling's branch and proves nothing about its own")

    on_loop = [c for name, c, _d in records if name == "MainThread"]
    all_cyphers = [c for _n, c, _d in records]

    # ⛔ NON-VACUITY FIRST: "not on the loop" is satisfied by a branch that
    # never ran, and that is exactly how the sweep read as covered before.
    for needle, label in _SWEEP_STATEMENTS.items():
        assert any(needle in c for c in all_cyphers), (
            f"{label} was never issued — the {arm} sweep arm was not "
            f"reached, so this row proves nothing about it (expected a "
            f"statement containing {needle!r}; DETACH statements seen: "
            f"{[c[:90] for c in all_cyphers if 'DETACH' in c]})")

    offenders = [
        f"{label}: {c[:110]}"
        for c in on_loop
        for needle, label in _SWEEP_STATEMENTS.items()
        if needle in c
    ]
    assert not offenders, (
        f"the capture's delete-race orphan sweep ({arm} arm) is back on the "
        "event loop — one capture pays it and every concurrent `/v1/search` on "
        "the single uvicorn worker accrues it as `pre_handler` (#10893):\n  "
        + "\n  ".join(offenders))

    # ⛔ And "off `MainThread`" is NECESSARY BUT NOT SUFFICIENT — the shared
    # default executor's `asyncio_N` workers satisfy it, which is the #3060
    # starvation the dedicated pool exists to prevent (the same reasoning the
    # tail row above applies to its own statements).
    mispooled = [
        f"{label}: ran on {name!r}"
        for name, c, _d in records
        if not str(name).startswith(_CAPTURE_POOL_PREFIXES)
        for needle, label in _SWEEP_STATEMENTS.items()
        if needle in c
    ]
    assert not mispooled, (
        f"the capture's delete-race orphan sweep ({arm} arm) ran off the "
        "event loop but NOT on the capture pool (expected a "
        f"`{_CAPTURE_POOL_PREFIXES}*` thread):\n  " + "\n  ".join(mispooled))


def test_the_delete_race_sweep_never_runs_on_the_event_loop(
        client, monkeypatch):
    """#10893 (second cycle): the orphan SWEEP is tail work, not loop work.

    `test_the_capture_post_write_tail_never_runs_on_the_event_loop` cannot see
    this leg: its Session is never deleted mid-capture, so the delete-race
    branch never runs and a needle for the sweep would be satisfied by nothing.
    Here the session-alive PRE-check answers "gone", so the delete-race arm IS
    taken and the statements are ISSUED — and the assertion
    is WHICH THREAD issued them.

    The OTHER sweep site (the re-check arm, reached when the delete lands
    between the receipt PATCH and the post-write re-check) is covered by the
    sibling below;
    it is a different line and inlining one does not red the other.

    Mutation check (must stay true): `await _run_off_loop(_CAPTURE_EXECUTOR,
    _sweep_orphaned_writes)` -> `_sweep_orphaned_writes()` at
    the delete-race arm puts the sweep's statement back on ``MainThread`` and
    fails the second assertion; deleting the sweep instead fails the first.
    """
    resp, records, _writer = _measure_capture_graph_work(
        monkeypatch, 40, "tail-off-loop-sweep-10893",
        conversation=_ref_conversation(40), session_gone=True)

    require_answered(
        resp, what="POST /v1/sessions answered (delete-race tail run)")
    assert resp.status_code == 200, resp.text[:300]
    _assert_the_sweep_never_runs_on_the_loop(
        records, arm="pre-check", alive_probes=1)


def test_the_delete_race_sweep_never_runs_on_the_event_loop_when_the_delete_wins_the_recheck(
        client, monkeypatch):
    """#10893: the OTHER sweep site — the receipt re-check window.

    The sibling above answers the session-alive PRE-check with "gone" and never
    reaches the ordinary live path's post-PATCH re-check. Here the pre-check and
    the receipt write succeed and the delete wins INSIDE the window the
    off-load itself opened (`session_gone=2` — gone from the second probe), so
    the compensation arm runs and its `_sweep_orphaned_writes` is the one under
    test. Measured before this row existed: inlining the sweep in the re-check
    arm only was GREEN, so that arm was uncovered by every test in this tree and — unlike
    the enrichment read above — not declared as a residual (#14086 review, P2).

    Mutation check (must stay true): inlining `_sweep_orphaned_writes()` in the
    re-check arm reds the off-loop assertion; deleting that call reds the
    non-vacuity one; and collapsing the fixture onto the sibling's branch
    (`session_gone=True`, i.e. ONE alive probe instead of two) reds the
    arm-identity assertion, which is what stops this row passing on the wrong
    branch.
    """
    resp, records, _writer = _measure_capture_graph_work(
        monkeypatch, 40, "tail-off-loop-sweep-recheck-10893",
        conversation=_ref_conversation(40), session_gone=2)

    require_answered(
        resp, what="POST /v1/sessions answered (delete-race re-check run)")
    assert resp.status_code == 200, resp.text[:300]
    _assert_the_sweep_never_runs_on_the_loop(
        records, arm="re-check", alive_probes=2)


# ── the DISPATCH itself can fail, and it is fail-open ───────────────────────

def test_a_shut_down_capture_pool_is_fail_open_and_not_an_exception():
    """⛔ A FAILURE MODE THAT DID NOT EXIST WHILE THE LEG WAS INLINE (#14086 review, P2).

    ``_submit_off_loop`` calls ``executor.submit(...)`` IN THE CALLING TASK, so it
    raises ``RuntimeError`` once the pool is shut down. Inline, the receipt block's
    four ``_run_off_loop`` awaits could not fail that way — and the block's own
    promises are that the response still 200s on a committed capture and that a
    sweep failure never 500s it. ``_run_off_loop_fail_open`` is the arm that keeps
    those promises now that a dispatch can fail.

    Non-vacuity: the second half is the same pool through the PLAIN seam, which
    raises — i.e. the exception the arm exists to absorb, demonstrated rather than
    asserted.
    """
    from concurrent.futures import ThreadPoolExecutor

    import tortoise.hosted_api as ha_mod

    pool = ThreadPoolExecutor(max_workers=1)
    pool.shutdown(wait=True)

    out = asyncio.run(
        ha_mod._run_off_loop_fail_open(lambda: "done", executor=pool))
    assert out is ha_mod._DISPATCH_FAILED, (
        "a failed DISPATCH must be a sentinel the arm can choose a direction "
        f"from, not a value — got {out!r}")

    with pytest.raises(RuntimeError):
        asyncio.run(ha_mod._run_off_loop(pool, lambda: "done"))


def test_a_failed_receipt_probe_dispatch_never_500s_a_committed_capture(
        client, monkeypatch):
    """The receipt's probe arms are fail-open when their own DISPATCH fails.

    Both ``_session_alive`` probe sites are awaited with ``try``-less
    ``_run_off_loop`` in the pre-fix body, which turns a shut-down capture pool —
    a state that can only exist AFTER this change moved them off the loop — into
    a 500 on a capture whose writes already committed. A failed probe reads as
    "the session is alive" (the same direction ``_session_alive`` takes on its own
    failed READ), the receipt is retained, and the failure is announced in
    ``warnings`` ONCE PER SITE.

    Non-vacuity: reverting either site to a bare ``await _run_off_loop(...)``
    drops its warning and reds the count below (measured both ways).
    """
    import tortoise.hosted_api as ha_mod

    real = ha_mod._run_off_loop_fail_open

    async def _dispatch_fails_for_the_receipt_probes(fn, /, *args, **kwargs):
        if getattr(fn, "__name__", "") in ("_session_alive",):
            return ha_mod._DISPATCH_FAILED
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(ha_mod, "_run_off_loop_fail_open",
                        _dispatch_fails_for_the_receipt_probes)

    resp = client.post("/v1/sessions", json={"conversation": _CONV})
    require_answered(resp, what="POST /v1/sessions answered (failed-dispatch arm)")
    assert resp.status_code == 200, (
        "a capture whose probe could not be DISPATCHED 500'd — the arm is not "
        f"fail-open: {resp.text[:300]}")
    warnings = resp.json().get("warnings") or []
    # ⛔ THE WARNING NAMES WHAT IS KNOWN, NOT MORE (#14086 review, round 3 P3):
    # `_run_off_loop_fail_open` has ONE `except`, so it cannot tell a failed
    # dispatch from a leg that ran and raised — the messages say "did not
    # complete (dispatch failed or … raised)" for exactly that reason, and this
    # row matches THAT contract rather than the old "could not be dispatched".
    dispatch_incomplete = [
        w for w in warnings
        if "receipt probe did not complete" in w
        or "receipt re-check did not complete" in w]
    # ⛔ TWO sites, and each says so: the pre-check and the post-write re-check
    # are separate fail-open arms (the same reason the tail test counts the
    # `_SESSION_ALIVE` statement instead of merely finding it). Asserting the
    # COUNT is what makes this row discriminating per site — a revert of either
    # one leaves a single warning and reds this assertion.
    assert len(dispatch_incomplete) == 2, (
        "the receipt's two probe arms must EACH report an incomplete dispatch, "
        "so neither can be reverted to a bare `await _run_off_loop(...)` "
        f"silently (saw {len(dispatch_incomplete)}: {dispatch_incomplete})")


def test_a_failed_EP_pass_dispatch_never_500s_a_committed_capture(
        client, monkeypatch):
    """The FIFTH arm with this failure mode — the one the receipt block's fix missed.

    ⛔ #14086 review (P2), found on this head AFTER the four-arm fix landed. The
    Phase C EP pass is awaited with the plain ``_run_off_loop``, so a shut-down
    pool raises ``RuntimeError`` straight out of the handler — 300 lines past the
    comment that promises *"a promotion/EP hiccup never 500s a committed
    capture"* — and ``capture_session``'s outer handler answers **500** on a
    capture whose writes committed (and writes
    ``session_capture_last_error_<harness>``, flipping the dashboard sub-line).

    No row in this tree reached the branch, which is why it survived: the
    fixtures stub the extractor to emit nothing, so ``if ep_ids or
    operator_ids:`` is never entered. It is forced here at the derivation
    (``_capture_ep_target_ids``) — the guard under test is the DISPATCH, not the
    id derivation — and the seam stubbed is the same
    ``_run_off_loop_fail_open`` the four fixed arms use, so a revert of THIS arm
    cannot be masked by them.

    Non-vacuity: reverting the arm to a bare ``await _run_off_loop(...)`` reds
    this row — the RuntimeError escapes the handler (measured).
    """
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(ha_mod, "_capture_ep_target_ids",
                        lambda extracted, proj: ["ep-target-10893"])
    real = ha_mod._run_off_loop_fail_open

    async def _dispatch_fails_for_the_ep_pass(fn, /, *args, **kwargs):
        if getattr(fn, "__name__", "") == "_capture_ep_pass":
            return ha_mod._DISPATCH_FAILED
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(ha_mod, "_run_off_loop_fail_open",
                        _dispatch_fails_for_the_ep_pass)

    resp = client.post("/v1/sessions", json={"conversation": _CONV})
    require_answered(resp, what="POST /v1/sessions answered (EP dispatch arm)")
    assert resp.status_code == 200, (
        "a committed capture 500'd because its EP pass could not be DISPATCHED "
        f"— the arm is not fail-open: {resp.text[:300]}")
    assert any("EP pass did not complete" in w
               for w in (resp.json().get("warnings") or [])), (
        resp.json().get("warnings"))


# ── the pooled checkpoint must not build a store path (#7500) ───────────────

def test_the_org_projection_is_resolved_on_the_loop_not_in_the_pooled_checkpoint(
        monkeypatch):
    """``_make_sdk`` must not run in a POOLED worker (``#7500``).

    The first-capture checkpoint closure runs on ``_CAPTURE_EXECUTOR``, and it
    called ``_maybe_apply_completion(org_id)``, which resolves the projection
    itself: ``_org_proj`` → ``_org_sdk`` → ``_org_sdk_from_name`` → ``_make_sdk``.
    ``_org_sdk_from_name``'s docstring states the rule this crossed, verbatim —
    *"built in a POOLED worker thread that path comes from the thread's stale
    inherited test-module stamp once the pool reuses it — the job then writes to a
    store the test's reader never looks at"* — and two other sites still split the
    READ off-loop for exactly that reason.

    Non-vacuity: this row reds the moment ``_maybe_apply_completion`` stops
    honouring a supplied ``sdk`` (it calls ``_org_proj``, which raises here).
    """
    import tortoise.hosted_api as ha_mod

    # The gate eval returns False for an org with no onboarding node, without
    # touching the projection at all — which isolates the question this row asks.
    monkeypatch.setattr(ha_mod._os, "read_onboarding_node",
                        lambda proj, org_id: None)

    def _forbidden(_org_id):
        raise AssertionError(
            "_maybe_apply_completion resolved `_org_proj` — that builds an SDK "
            "(`_make_sdk`) and this call is reachable from a POOLED worker, "
            "where the store path comes from a stale inherited stamp (#7500). "
            "SCOPE: this gate covers `_maybe_apply_completion`'s OWN resolution. "
            "The receipt write's registry CAS still constructs `_make_sdk` on "
            "this pool — a DECLARED residual named at its call site in "
            "`_capture_session_impl`, not a licence to resolve one here.")

    monkeypatch.setattr(ha_mod, "_org_proj", _forbidden)
    assert ha_mod._maybe_apply_completion(
        TEST_ORG_ID, sdk=_StubDefaultGraphSdk()) is False

    # …and a caller that supplies nothing keeps the historical shape, so the
    # seam is additive rather than a behaviour change for the other sites.
    resolved: list[str] = []

    def _record(org_id):
        resolved.append(org_id)
        return object()

    monkeypatch.setattr(ha_mod, "_org_proj", _record)
    assert ha_mod._maybe_apply_completion(TEST_ORG_ID) is False
    assert resolved == [TEST_ORG_ID], (
        "passing no `sdk` must still resolve one — the seam is additive")


class _StubDefaultGraphSdk:
    """A stand-in for ``_org_sdk``'s handle — only ``_get_proj()`` is load-bearing."""

    def __init__(self):
        self.proj = object()
        self.proj_threads: list[str] = []

    def _get_proj(self):
        import threading
        self.proj_threads.append(threading.current_thread().name)
        return self.proj


def test_the_first_capture_checkpoint_hands_in_the_DEFAULT_graph_handle():
    """The wiring half: the closure must PASS a handle, not the capture's `proj`.

    A seam nobody uses protects nothing, and the closure is the one caller that
    runs on the pool. Parsed rather than grepped so a reflowed comment cannot
    satisfy it. The keyword must be ``sdk`` and NOT ``proj``: `proj` is the
    CAPTURE graph, which for a graph-bound credential is a CUSTOM graph, and this
    gate is an org-level surface on the DEFAULT graph
    (``_reject_graph_bound_org_surface``) — see the behavioural row below.
    """
    import ast

    src = (_REPO_ROOT / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    keyword_sets = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == "_first_capture_checkpoint":
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call)
                        and getattr(sub.func, "id", "") == "_maybe_apply_completion"):
                    keyword_sets.append({kw.arg for kw in sub.keywords})
    assert keyword_sets, (
        "`_first_capture_checkpoint` no longer calls `_maybe_apply_completion` "
        "— re-point this pin at whatever replaced it")
    assert all("sdk" in kws for kws in keyword_sets), (
        "the pooled checkpoint resolved its own projection instead of being "
        "handed one — `_make_sdk` must not construct a store path on a pooled "
        f"worker (#7500); keyword sets: {keyword_sets}")
    assert not any("proj" in kws for kws in keyword_sets), (
        "the checkpoint handed in the CAPTURE projection — for a graph-bound "
        "key that is a CUSTOM graph, and the completion gate is an org-level "
        f"surface on the org DEFAULT graph (#14086 review, P2); got: {keyword_sets}")


def test_the_capture_completion_gate_reads_the_org_DEFAULT_graph_not_the_capture_graph(
        client, monkeypatch):
    """⛔ THE COMPLETION GATE MUST STAY ON THE ORG **DEFAULT** GRAPH (#14086 review, P2).

    ``_maybe_apply_completion`` is an ORG-LEVEL surface: its siblings in this
    module are guarded by ``_reject_graph_bound_org_surface`` with the reason
    stated verbatim — *"checkpoint writes onboarding FLOW state into the org's
    DEFAULT graph via _org_proj — a graph-bound key writing it would be a
    cross-graph write (org-level surface, like the siblings)"*. The capture route
    carries no such guard, and ``_data_sdk``'s ``if gid:`` branch opens a CUSTOM
    graph for a graph-bound credential, so the capture's own ``proj`` is the WRONG
    handle for this gate.

    The earlier fix for #7500 handed that ``proj`` in, which kept ``_make_sdk``
    off the pool but moved the gate off the default graph. Nothing red: the
    fixtures' credential is org-wide (``graph_id: None``), so ``proj`` and
    ``_org_proj`` name the same graph and no assertion in the tree could tell them
    apart. This row tells them apart by making the default-graph handle a
    SENTINEL that no other seam can produce.

    ⛔ BOTH HALVES OF THE BLOCK, not just the gate. The same closure also WRITES
    the ``capture-disclosed`` step, and ``write_completed_step`` mints its
    ``OnboardingState`` node, ``OnboardingStep`` node and ``COMPLETED_STEP`` edge
    in the graph it is handed — so the write was filing org-level onboarding
    state through the CAPTURE graph while the gate read the default one. For a
    graph-bound key that is a cross-graph write no org-level reader sees, and
    ``first_capture`` fires once per GRAPH instead of once per org. The write's
    handle is recorded below for exactly that reason (#14086 review, P2).

    Mutation check (must stay true): restoring ``proj`` in EITHER half reds an
    assertion here — ``proj`` is a real FalkorProjection, the sentinel is a bare
    ``object()``. Measured for the write half (the half the previous version of
    this row could not see): ``write_completed_step(proj, ...)`` -> the
    capture-disclosed handle assertion reds while the READ assertions stay green.
    """
    import tortoise.hosted_api as ha_mod

    stub = _StubDefaultGraphSdk()
    real_org_sdk = ha_mod._org_sdk
    default_graph_requests: list[str] = []

    def _recording_org_sdk(org_id, **kwargs):
        # Delegate for every OTHER org: this fixture drives a whole request, and
        # a blanket stub would be asserting about seams this row does not judge.
        if org_id != TEST_ORG_ID:
            return real_org_sdk(org_id, **kwargs)
        default_graph_requests.append(org_id)
        return stub

    monkeypatch.setattr(ha_mod, "_org_sdk", _recording_org_sdk)

    seen: list[tuple[object, str]] = []

    def _recording_read(proj, org_id):
        seen.append((proj, threading.current_thread().name))
        return None  # no onboarding node -> the gate is a no-op, as in the seam rows

    monkeypatch.setattr(ha_mod._os, "read_onboarding_node", _recording_read)

    written: list[tuple[object, str]] = []

    def _recording_write_step(graph, org_id, step_id, **kwargs):
        written.append((graph, step_id))
        # The sentinel is a bare ``object()``, so the real writer cannot run on
        # it; the created-signal shape is all this row reads.
        return {"created": True, "step_id": step_id}

    monkeypatch.setattr(ha_mod._os, "write_completed_step",
                        _recording_write_step)

    resp, _records, _writer = _measure_capture_graph_work(
        monkeypatch, 2, "completion-default-graph-14086")
    require_answered(
        resp, what="POST /v1/sessions answered (completion-graph run)")
    assert resp.status_code == 200, resp.text[:300]

    assert default_graph_requests == [TEST_ORG_ID], (
        "the capture checkpoint never asked `_org_sdk` for the org's DEFAULT "
        "graph — it handed `_maybe_apply_completion` the CAPTURE projection, "
        "which for a graph-bound key is a CUSTOM graph (a cross-graph write "
        f"`_reject_graph_bound_org_surface` refuses elsewhere); got "
        f"{default_graph_requests!r}")
    assert stub.proj in [proj for proj, _thread in seen], (
        "the completion gate read onboarding state through a projection that is "
        "NOT the org's default graph — for a graph-bound key it would find no "
        "node and onboarding completion would silently stop firing "
        f"(#14086 review, P2); projections seen: "
        f"{[id(p) for p, _t in seen]} vs default {id(stub.proj)}")
    assert stub.proj_threads and all(
        name.startswith("capture-extract") for name in stub.proj_threads), (
        "the default-graph projection's cold `_get_proj()` open ran on "
        f"{stub.proj_threads!r}, not the capture pool — `_make_sdk`'s store "
        "path must not be resolved on the event loop either (#7500)")

    disclosed_handles = [graph for graph, step in written
                         if step == "capture-disclosed"]
    assert disclosed_handles == [stub.proj], (
        "the capture-disclosed checkpoint wrote its `OnboardingState` node, "
        "`OnboardingStep` node and `COMPLETED_STEP` edge through a projection "
        "that is NOT the org's default graph — `write_completed_step` mints "
        "them IN THE GRAPH IT IS HANDED, so for a graph-bound key this files "
        "org-level onboarding state inside the customer's CUSTOM graph, where "
        "no org-level reader looks and `first_capture` fires once per GRAPH "
        "instead of once per org (#14086 review, P2); handles: "
        f"{[id(g) for g in disclosed_handles]} vs default {id(stub.proj)}")


def test_a_graph_bound_capture_skips_the_org_level_checkpoint_entirely(
        client, monkeypatch):
    """⛔ A PER-GRAPH KEY MUST NOT RUN AN ORG-LEVEL SURFACE (#14086 review, round 3 P2).

    `capture-disclosed` and the completion gate are ORG-LEVEL: their sibling
    checkpoint route REFUSES a graph-bound key outright
    (``_reject_graph_bound_org_surface(org, "onboarding checkpoint")`` — *"a
    graph-bound key writing it would be a cross-graph write"*). The capture route
    cannot refuse (it must keep capturing data), so it must not perform the
    org-level side effect either. Handed the org DEFAULT graph, a per-graph key
    would mint — and the gate could COMPLETE — the org's onboarding: exactly the
    cross-graph leak that guard exists to prevent, on behalf of a credential
    scoped to one graph.

    The fixtures' credential is org-wide, so every other row in this file runs the
    block; this one overrides the org with a CUSTOM `graph_id` and asserts the
    block is never entered.

    Mutation check (must stay true): dropping the `org.get("graph_id")` guard ->
    `_org_sdk` is asked for the org's DEFAULT graph on a graph-bound capture and
    the `capture-disclosed` step is written — both assertions below red.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    org_sdk_calls: list[str] = []
    real_org_sdk = ha_mod._org_sdk

    def _recording_org_sdk(org_id, **kwargs):
        if org_id == TEST_ORG_ID:
            org_sdk_calls.append(org_id)
        return real_org_sdk(org_id, **kwargs)

    monkeypatch.setattr(ha_mod, "_org_sdk", _recording_org_sdk)

    steps_written: list[str] = []
    real_write_step = ha_mod._os.write_completed_step

    def _recording_write_step(graph, org_id, step_id, **kwargs):
        steps_written.append(step_id)
        return real_write_step(graph, org_id, step_id, **kwargs)

    monkeypatch.setattr(ha_mod._os, "write_completed_step",
                        _recording_write_step)

    previous = app.dependency_overrides.get(get_current_org)
    app.dependency_overrides[get_current_org] = lambda: dict(
        TEST_TEAM, graph_id="gid_custom_14086",
        graph_namespace="org_team-001_gid_custom_14086")
    # The graph-ownership probe requires a `Graph` row for the key's graph (403
    # GRAPH_NOT_FOUND otherwise), so the capture itself must be able to succeed —
    # otherwise this row never reaches the checkpoint block it is about.
    ha_mod._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (g:Graph {id:$gid, org_id:$tid, name:$gid, kind:'custom', "
        "namespace:$ns, status:'active'})",
        params={"gid": "gid_custom_14086", "tid": TEST_ORG_ID,
                "ns": "org_team-001_gid_custom_14086"})
    try:
        resp, _records, _writer = _measure_capture_graph_work(
            monkeypatch, 2, "graph-bound-skips-org-surface-14086")
    finally:
        if previous is not None:
            app.dependency_overrides[get_current_org] = previous
        else:
            app.dependency_overrides.pop(get_current_org, None)

    require_answered(
        resp, what="POST /v1/sessions answered (graph-bound run)")
    assert resp.status_code == 200, resp.text[:300]
    assert org_sdk_calls == [], (
        "a GRAPH-BOUND capture resolved the org's DEFAULT-graph SDK — that is the "
        "cross-graph write `_reject_graph_bound_org_surface` refuses for every "
        "sibling org-level surface (#14086 review, round 3 P2)")
    assert "capture-disclosed" not in steps_written, (
        "a GRAPH-BOUND capture wrote the org-level `capture-disclosed` step — and "
        f"with it could complete the org's onboarding; steps: {steps_written!r}")
    assert resp.json().get("first_capture") is False, (
        "a GRAPH-BOUND capture reported `first_capture` — an org-level funnel fact "
        "cannot be derived per graph; got "
        f"{resp.json().get('first_capture')!r}")


def test_a_bound_DEFAULT_key_keeps_the_org_level_checkpoint(client, monkeypatch):
    """⛔ THE SKIP IS FOR CUSTOM BINDINGS, NOT FOR "graph_id is set" (#14086 round 4, P1).

    A legacy/pre-guard key BOUND TO THE DEFAULT node carries a real ``g_<hex>``
    ``graph_id`` while writing to the SAME physical graph an org-wide key writes
    to (``_data_graph_name`` / ``_capture_session_key``, #3365). For that class
    the capture's graph IS the org default, so `main`'s write and gate were on one
    graph and were CORRECT — skipping by ``bool(org["graph_id"])`` would silently
    drop the checkpoint, the completion gate and `first_capture` for a class that
    already had them (`onboarding/SKILL.md`: the capture path is its only AUTOMATIC writer).

    This row is the other half of the pair: the custom-bound row above asserts the
    skip, this one asserts the KEEP. A coarse predicate reds exactly one of them.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    steps_written: list[str] = []
    real_write_step = ha_mod._os.write_completed_step

    def _recording_write_step(graph, org_id, step_id, **kwargs):
        steps_written.append(step_id)
        return real_write_step(graph, org_id, step_id, **kwargs)

    monkeypatch.setattr(ha_mod._os, "write_completed_step",
                        _recording_write_step)

    # ⛔ THE CONSTRUCTION KEEPS `_org_sdk`'s SHAPE FOR AN UNMOVED DEFAULT. The
    # resolved default is `None` here (no control plane in tests), so
    # `_org_sdk_from_name` must be handed `None` and take its historical arm —
    # `_make_sdk(namespace=org_id)`, byte-for-byte what `main` built for this
    # class and what `_org_sdk`'s docstring promises. Handing it a never-`None`
    # graph name instead switches every unmoved default-bound credential to
    # `_make_sdk(graph_name=…)`, which re-keys `_make_sdk`'s keepalive anchor
    # (#1475) and drops the SDK's `namespace=`.
    sdk_builds: list[tuple[str, str | None]] = []
    real_from_name = ha_mod._org_sdk_from_name

    def _recording_from_name(org_id, moved):
        sdk_builds.append((org_id, moved))
        return real_from_name(org_id, moved)

    monkeypatch.setattr(ha_mod, "_org_sdk_from_name", _recording_from_name)

    previous = app.dependency_overrides.get(get_current_org)
    app.dependency_overrides[get_current_org] = lambda: dict(
        TEST_TEAM, graph_id=_LEGACY_DEFAULT_GID, graph_namespace="org_team-001")
    ha_mod._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (g:Graph {id:$gid, org_id:$tid, name:$gid, kind:'default', "
        "namespace:$ns, status:'active'})",
        params={"gid": _LEGACY_DEFAULT_GID, "tid": TEST_ORG_ID,
                "ns": "org_team-001"})
    try:
        resp, _records, _writer = _measure_capture_graph_work(
            monkeypatch, 2, "bound-default-keeps-checkpoint-14086")
    finally:
        if previous is not None:
            app.dependency_overrides[get_current_org] = previous
        else:
            app.dependency_overrides.pop(get_current_org, None)

    require_answered(
        resp, what="POST /v1/sessions answered (bound-default run)")
    assert resp.status_code == 200, resp.text[:300]
    assert "capture-disclosed" in steps_written, (
        "a key BOUND TO THE DEFAULT graph lost the `capture-disclosed` checkpoint "
        "— its graph IS the org default, so the block is not a cross-graph write "
        "for it and `main` wrote it (#14086 review round 4, P1); steps: "
        f"{steps_written!r}")
    assert resp.json().get("first_capture") is True, (
        "a key bound to the DEFAULT graph reported first_capture=False — the "
        "org's first capture is the org's, whatever credential shape carried it; "
        f"got {resp.json().get('first_capture')!r}")
    assert (TEST_ORG_ID, None) in sdk_builds, (
        "the bound-DEFAULT checkpoint did not resolve the org default through "
        "`_org_sdk_from_name(org_id, _org_default_namespace(org_id))` — the ONE "
        f"seam `_org_sdk` uses; builds: {sdk_builds!r}")
    assert all(moved is None for _org, moved in sdk_builds), (
        "this org's default never MOVED, but the checkpoint SDK was constructed "
        "from a resolved graph NAME — that switches `_make_sdk` from "
        "`namespace=` to `graph_name=`, re-keying its keepalive anchor (#1475) "
        "and dropping the SDK's `namespace=`, where `_org_sdk` promises "
        "byte-for-byte `_make_sdk(namespace=org_id)` for an unpromoted org; "
        f"builds: {sdk_builds!r}")


def test_the_graph_bound_default_resolve_rides_the_worker_not_the_loop(client, monkeypatch):
    """⛔ THE ROUND-4 GUARD'S DECISION READ IS A CONTROL-PLANE CALL (#14086 fixer).

    Deciding whether a GRAPH-BOUND credential's own graph IS the org default
    needs the org default's name, and for a graph-bound credential NO auth seam
    publishes the hint (`_publish_default_namespace` is org-wide only) — so
    `_org_default_namespace` takes its `organizations.graph_name` point read.
    Run inline in `_capture_session_impl` that is a synchronous PostgREST round
    trip ON the single uvicorn worker's loop: the same class of stall this PR
    exists to remove (`/v1/search` waiting 8–17 s behind a capture), and one the
    AST guards in `tests/test_health_ready_nonblocking.py` cannot see — they
    match control-plane calls lexically inside an `async def`, and this one sits
    one call away, in a sync helper.

    #7500 is why only the READ moves: `_make_sdk` must stay on the loop, so the
    split is `_run_off_loop(read)` and then `_org_sdk_from_name` — the same
    idiom the indexing lane already uses
    (`_org_sdk_from_name(org_id, await _cp_offload(...))`).

    Mutation check (must stay true): resolving inline again puts every recorded
    resolve back on `MainThread` and reds the assertion below; the sibling rows
    (`..._graph_bound_capture_skips_the_org_level_checkpoint_entirely` and
    `..._a_bound_DEFAULT_key_keeps_the_org_level_checkpoint`) pin that moving
    the read changes WHERE it runs and nothing about the verdict.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    threads: list[str] = []
    real_resolve = ha_mod._org_default_namespace

    def _recording_resolve(org_id):
        threads.append(threading.current_thread().name)
        return real_resolve(org_id)

    monkeypatch.setattr(ha_mod, "_org_default_namespace", _recording_resolve)

    previous = app.dependency_overrides.get(get_current_org)
    app.dependency_overrides[get_current_org] = lambda: dict(
        TEST_TEAM, graph_id="gid_resolve_14086",
        graph_namespace="org_team-001_gid_resolve_14086")
    ha_mod._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (g:Graph {id:$gid, org_id:$tid, name:$gid, kind:'custom', "
        "namespace:$ns, status:'active'})",
        params={"gid": "gid_resolve_14086", "tid": TEST_ORG_ID,
                "ns": "org_team-001_gid_resolve_14086"})
    try:
        resp, _records, _writer = _measure_capture_graph_work(
            monkeypatch, 2, "graph-bound-resolve-off-loop-14086")
    finally:
        if previous is not None:
            app.dependency_overrides[get_current_org] = previous
        else:
            app.dependency_overrides.pop(get_current_org, None)

    require_answered(
        resp, what="POST /v1/sessions answered (graph-bound resolve run)")
    assert resp.status_code == 200, resp.text[:300]
    assert threads, (
        "a GRAPH-BOUND capture never resolved the org default — this row would "
        "prove nothing about WHERE that read runs")
    on_loop = [n for n in threads if n == "MainThread"]
    assert not on_loop, (
        "the graph-bound default resolve — one `organizations.graph_name` "
        "control-plane point read — ran ON the event loop; it must ride the "
        f"capture pool (#10893/#14086); threads: {threads!r}")


def test_the_pre_existing_offload_exemption_is_actually_consumed():
    """The declaration's consumer is real; nothing pins its USE in the verdict.

    ``_PRE_EXISTING_OFFLOAD_LEGS`` names the #4625 leg-62 probe's statements,
    which have run on ``asyncio_0`` BY DESIGN since long before this change.
    Its only consumer in a verdict is the needle loop of
    ``test_the_capture_post_write_tail_never_runs_on_the_event_loop``
    (``if not _is_a_pre_existing_offload(c)``) — and that is the one arm which
    cannot reach these statements: the probe matches ZERO of the six
    ``_CAPTURE_TAIL_STATEMENTS``, so the needle-matched prohibition could never
    have accused the leg that was already off the loop (#14086 review, P2).
    ⛔ It emits NO tail needle (its statement READS ``s.capture_ok AS ok``; it
    never ``SET``s one), so today the exemption changes no verdict — it is a
    declared record with a caller.

    ⛔ WHAT IS PINNED HERE IS THE HELPER, NOT ITS USE IN THE VERDICT (#14086
    review, P3). No row drives an exempt statement through an offenders list, so
    the exemption could be deleted from the verdict computation and this test
    would stay green — and in the fixture that computes that list, the arm which
    DOES match the probe (session-alive) does not consult the exemption at all.
    Pinning the consumption needs a statement the needle loop matches and the
    session-alive arm ignores; this probe is not that statement.

    Both directions ARE pinned for the HELPER: an exempt statement is
    recognised, and the same statement without the exempt fragment is not.
    """
    exempt_key = next(iter(_PRE_EXISTING_OFFLOAD_LEGS))
    tail_needle = "SET s.capture_ok=$ok"
    assert tail_needle in _CAPTURE_TAIL_STATEMENTS, (
        "this row picks a needle that must be a tail statement — re-point it")

    exempt = f"MATCH (s:Session {{id:$sid}}) RETURN {exempt_key} {tail_needle}"
    assert _is_a_pre_existing_offload(exempt), (
        "the declared exemption was not recognised — the leg-62 probe's own "
        "statement would be accused by the prohibition")
    assert not _is_a_pre_existing_offload(f"MERGE (n) {tail_needle}"), (
        "a tail statement with no pre-existing-offload fragment must NOT be "
        "exempted — an over-broad exemption is a hole in the prohibition")

    # …and EVERY declared exemption key is recognised, so a new key cannot join
    # the dict without being consumed.
    for key in _PRE_EXISTING_OFFLOAD_LEGS:
        assert _is_a_pre_existing_offload(f"MATCH (x) RETURN {key}"), (
            f"_PRE_EXISTING_OFFLOAD_LEGS[{key!r}] is declared but not consumed")


def test_the_receipt_write_runs_on_the_capture_pool(client, monkeypatch):
    """The receipt write is a THIRD tail leg, and it is not watched by any needle.

    ⛔ WHY NO NEEDLE CAN SEE IT (#14086 review, P2). The receipt key is an
    OPERATIONAL key, so the router routes the write to its jsonb compare-and-set
    rather than to Cypher: the leg emits no statement of its own, and the
    ``MERGE (n:OnboardingState {org_id: $org_id})`` needle in
    ``_CAPTURE_TAIL_STATEMENTS`` is satisfied by a DIFFERENT writer. Presence and
    prohibition are therefore both silent about it, and a test that reads green
    while this leg sits on the loop is the exact shape ``_TAIL_MUST_BE_ISSUED``
    exists to prevent.

    So the leg is watched by a RECORDER rather than a needle: the seam is the
    module global the block passes to ``_run_off_loop``, and its calling THREAD is
    the observable. Non-vacuity: inlining either receipt call
    (``await _run_off_loop(_CAPTURE_EXECUTOR, _update_onboarding_state, …)`` →
    a direct call) records ``MainThread`` and reds this row.
    """
    import tortoise.hosted_api as ha_mod

    seen: list[str] = []
    real = ha_mod._update_onboarding_state

    def _record(*args, **kwargs):
        # The receipt/clear shape only: `_echo` plus the single receipt key. The
        # other `_update_onboarding_state` callers (onboarding flows) are not
        # this leg and are reached on the loop by design.
        if kwargs.get("_echo") is False and len(kwargs) == 2:
            seen.append(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(ha_mod, "_update_onboarding_state", _record)

    resp = client.post("/v1/sessions", json={"conversation": _CONV})
    require_answered(resp, what="POST /v1/sessions answered (receipt-thread arm)")
    assert resp.status_code == 200, resp.text[:300]

    assert seen, (
        "the receipt write never ran — this row watches a leg that did not "
        "execute, so it would prove nothing (the capture path changed?)")
    on_loop = [name for name in seen
               if not str(name).startswith(_CAPTURE_POOL_PREFIXES)]
    assert not on_loop, (
        "the capture receipt write ran on "
        f"{on_loop} — it is a registry/jsonb CAS and parks the single "
        "uvicorn worker, which every concurrent `/v1/search` pays as "
        "`pre_handler` (#10893). No needle in this table can see this leg (its "
        "statement is lane-dependent, and it is never an `OnboardingState` "
        "MERGE), which is why it is recorded here")


# ── #13722: record writes must not queue behind extractions ─────────────────

def test_capture_record_write_completes_while_extraction_pool_is_saturated(
        client, monkeypatch):
    """#13722: the ACK-critical record write survives a saturated extraction pool.

    Occupies every `_CAPTURE_EXECUTOR` worker with a gate-held task (the shape
    a stalled LLM extraction has), then issues a real `POST /v1/sessions` and
    requires it to answer 200 while those workers are STILL blocked and the
    Session + turns to be readable. If `_write_session_and_turns` (or the
    record-phase mint/`:Source`) were still queued on the extraction pool, the
    request could not return until the gate released.
    """
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(ha_mod, "_capture_ack_grace_s", lambda _request: 0.0)
    gate = threading.Event()
    entered = [threading.Event()
               for _ in range(ha_mod._CAPTURE_EXECUTOR._max_workers)]

    def _block(ev):
        ev.set()
        gate.wait(30.0)

    futures = [ha_mod._CAPTURE_EXECUTOR.submit(_block, ev) for ev in entered]
    try:
        for ev in entered:
            assert ev.wait(5.0), "could not occupy every extraction worker"
        sid = f"s-13722-saturated-{time.monotonic_ns()}"
        result: dict = {}

        def _post():
            try:
                result["resp"] = client.post(
                    "/v1/sessions",
                    json={"conversation": _CONV, "session_id": sid})
            except BaseException as exc:
                result["exc"] = exc

        poster = threading.Thread(target=_post, daemon=True)
        poster.start()
        poster.join(timeout=10.0)
        assert not poster.is_alive(), (
            "POST /v1/sessions blocked while the extraction pool was "
            "saturated — the record write is still queued behind extractions "
            "(#13722)")
        assert "exc" not in result, result
        assert result["resp"].status_code == 200, result["resp"].text[:300]
        detail = client.get(f"/v1/sessions/{sid}")
        assert detail.status_code == 200, detail.text[:300]
        assert detail.json().get("turns") == len(_CONV), detail.text[:300]
    finally:
        gate.set()
        for fut in futures:
            fut.result(timeout=5.0)
    # Let the deferred extraction/tail drain before the next test resets globals.
    deadline = time.monotonic() + 20.0
    while (time.monotonic() < deadline
           and (ha_mod._CAPTURE_IN_FLIGHT or ha_mod._CAPTURE_SESSIONS)):
        time.sleep(0.05)


def test_capture_last_error_recording_runs_off_the_event_loop(
        client, monkeypatch):
    """#13722: the per-capture last-error onboarding write is off the event loop."""
    import tortoise.hosted_api as ha_mod

    key = "session_capture_last_error_claude"
    ha_mod._record_capture_last_error(TEST_ORG_ID, "claude", "prior failure")
    seen = []
    real_write = ha_mod._cas_write_onboarding_state

    def _record(org_id, state, expected_version):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        applied = real_write(org_id, state, expected_version)
        if applied and org_id == TEST_ORG_ID and state.get(key) != "prior failure":
            seen.append(("set" if state.get(key) else "clear", on_loop,
                         threading.current_thread().name))
        return applied

    monkeypatch.setattr(ha_mod, "_cas_write_onboarding_state", _record)
    # 1) successful capture -> the report half clears last-error off the loop.
    ok = client.post("/v1/sessions",
                     json={"conversation": _CONV, "harness": "claude"})
    assert ok.status_code == 200, ok.text[:300]
    deadline = time.monotonic() + 20.0
    while (not any(kind == "clear" for kind, _on_loop, _name in seen)
           and time.monotonic() < deadline):
        time.sleep(0.05)
    # 2) refused capture -> capture_session records last-error off the loop.
    def _refuse(*_a, **_k):
        raise ha_mod.HTTPException(status_code=402, detail="quota boom")

    monkeypatch.setattr(ha_mod, "_capture_session_impl", _refuse)
    refused = client.post(
        "/v1/sessions",
        json={"conversation": _CONV, "harness": "claude",
              "session_id": "s-13722-last-error"})
    assert refused.status_code == 402, refused.text[:300]
    kinds = {kind for kind, _on_loop, _name in seen}
    assert kinds == {"clear", "set"}, seen
    assert all(not on_loop for _kind, on_loop, _name in seen), seen
    lanes = {kind: name for kind, _on_loop, name in seen}
    # #17742 moved the success clear onto the onboarding-write lane; #17817
    # moved the refusal last-error write onto the dedicated refusal lane.
    assert lanes["clear"].startswith("tortoise-onboarding-write"), seen
    assert lanes["set"].startswith(
        ("tortoise-capture-refusal", "tortoise-capture-write")), seen
    assert ha_mod._get_onboarding_state(TEST_ORG_ID).get(
        "session_capture_last_error_claude") == "quota boom"
