"""#14219 (F4): the `/v1/batches` REST surface — route shape, ACK latency, the
acknowledgement gate, per-item status and cancel.

The layer's own semantics are proved in `tests/test_14219_batch_ingest.py`
(no FastAPI). These tests pin the WIRE: what a client gets back, in
what order, and that acceptance does no work.

No DB is touched: the tenant store is replaced with the in-memory one and the
batch worker's `submit` is stubbed, so a test observes the handler's own
behaviour (the ordering of write-then-dispatch) rather than a worker's.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

from tortoise import batch_ingest as bi
from tortoise import hosted_api as ha

ORG_ID = "org-14219-wire"


@pytest.fixture()
def store():
    return bi.InMemoryBatchStore()


@pytest.fixture()
def client(store, monkeypatch):
    """A TestClient whose batch routes touch only the in-memory store."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    # The worker is stubbed: a test must observe that the handler HANDED OFF
    # the work, not race a worker thread doing it.
    dispatched: list[str] = []

    def _hand_off(fn, *a, **k):
        # ⛔ THE ORDER IS ASSERTED AT HAND-OFF TIME, NOT AFTER THE RESPONSE
        # (#14415 recut review, LOW — measured). Both assertions used to run
        # after the response over a stub that only recorded `a[1]`, so any order
        # producing both events before the response satisfied them — including a
        # dispatch issued from INSIDE `_submit_rows`, between `put_items` and
        # `put_batch_if_absent`, which is precisely the "a worker sees a batch id
        # whose row is not yet durable" case the docstring says cannot happen.
        # Observing the store HERE is the only place that can tell the two
        # orders apart.
        bid = a[1]
        assert store.get_batch(ORG_ID, bid) is not None, (
            f"the batch row {bid} was not durable when the worker was handed it "
            "— a worker can now drain a batch the ACK has not recorded")
        assert store.items(ORG_ID, bid), (
            f"the item rows for {bid} were not durable at hand-off")
        dispatched.append(bid)
        return True

    monkeypatch.setattr(ha._BATCH_WORKER, "submit", _hand_off)

    async def _no_allowance(org, resource, **kwargs):
        return {}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _no_allowance)

    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: {
        "org_id": ORG_ID, "key_id": None, "legacy_full_access": True,
        "tier": "free", "max_points": 100000, "max_sessions": None,
        "graph_id": None,
    }
    try:
        with TestClient(ha.app) as c:
            c.dispatched = dispatched  # type: ignore[attr-defined]
            yield c
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_gated, None)


def test_post_batches_accepts_and_returns_an_accepted_receipt(client, store):
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/docs/a.md"}, {"ref": "/docs/b.md", "name": "b.md"},
    ]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["protocol_version"] == "memory_write_v1"
    assert body["status"] == "accepted"
    assert body["batch_id"].startswith("batch_")
    assert body["status_url"] == f"/v1/batches/{body['batch_id']}"
    assert body["items_total"] == 2
    # The proactive estimate the owner requires (§4 of #14275).
    est = body["estimate"]
    assert est["tokens_per_item"] == bi.TOKENS_PER_MEDIAN_DOCUMENT
    assert est["estimated_tokens"] == 2 * bi.TOKENS_PER_MEDIAN_DOCUMENT
    # …and the copy rule: batch-processed wording, no provider mechanics.
    assert "batch processed" in body["message"]
    assert "cancel any time" in body["message"]
    for word in bi.PROVIDER_MECHANICS_WORDS:
        assert word not in body["message"].lower()
    # Durable rows exist for every item, all queued, none worked yet.
    rows = store.items(ORG_ID, body["batch_id"])
    assert len(rows) == 2
    assert all(i.state is bi.BatchItemState.QUEUED for i in rows)


def test_a_read_only_key_can_read_batches_but_not_create_or_cancel_them(
        store, monkeypatch):
    """#14415 recut review (MEDIUM): the WRITE routes' scope gate was unpinned.

    `create_batch` and `cancel_batch` require `graphs:write` and the two GETs
    require `graphs:read`, which is the correct matrix — but the shared fixture
    authenticates with `legacy_full_access: True`, and `_require_scope` returns
    immediately on that flag, so NO batch test ever executed the check. Measured:
    changing both write routes to `graphs:read` left the whole suite green, i.e.
    a read-only key could create work and cancel a customer's in-flight batch
    with nothing in the tree noticing.

    Here the dependency carries a real key (`legacy_full_access: False`), so the
    scope matrix is what decides — the read routes must stay readable, and the
    write routes must refuse.
    """
    from fastapi.testclient import TestClient

    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha._BATCH_WORKER, "submit", lambda fn, *a, **k: True)

    async def _no_allowance(org, resource, **kwargs):
        return {}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _no_allowance)
    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: {
        "org_id": ORG_ID, "key_id": "key-14219-readonly",
        "legacy_full_access": False, "scopes": ["graphs:read"],
        "tier": "free", "max_points": 100000, "max_sessions": None,
        "graph_id": None,
    }
    try:
        with TestClient(ha.app) as c:
            post = c.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
            assert post.status_code == 403, (
                "a read-only key CREATED a batch — the acceptance route's scope "
                f"gate is missing or wrong: {post.status_code} {post.text[:200]}")
            assert post.json()["detail"]["error_code"] == "INSUFFICIENT_SCOPE"

            cancel = c.post("/v1/batches/batch_ffffffffffff/cancel")
            assert cancel.status_code == 403, (
                "a read-only key reached the cancel route's body: "
                f"{cancel.status_code} {cancel.text[:200]}")
            assert cancel.json()["detail"]["error_code"] == "INSUFFICIENT_SCOPE"

            # …and the READ routes must still be readable: `graphs:read` is the
            # scope they are declared with, so a gate that refused these would be
            # the opposite defect.
            listed = c.get("/v1/batches")
            assert listed.status_code == 200, listed.text[:200]
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_gated, None)


def test_a_write_key_can_create_cancel_and_list(store, monkeypatch):
    """The other half of the matrix: `graphs:write` satisfies read AND cancel.

    ⛔ AND THE CANCEL CALL IS THE POINT (#14415 recut review, LOW — measured).
    This test used to assert only POST + list while its name and docstring claimed
    the CANCEL cell, so "`graphs:write` permits cancel" was untested: raising
    `cancel_batch`'s gate to a scope a write key lacks left BOTH scope tests green
    (the read-only one still 403s, and this one never reached cancel at all).
    """
    from fastapi.testclient import TestClient

    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha._BATCH_WORKER, "submit", lambda fn, *a, **k: True)

    async def _no_allowance(org, resource, **kwargs):
        return {}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _no_allowance)
    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: {
        "org_id": ORG_ID, "key_id": "key-14219-write",
        "legacy_full_access": False, "scopes": ["graphs:write"],
        "tier": "free", "max_points": 100000, "max_sessions": None,
        "graph_id": None,
    }
    try:
        with TestClient(ha.app) as c:
            post = c.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
            assert post.status_code == 201, (
                f"a graphs:write key was refused acceptance: {post.text[:300]}")
            bid = post.json()["batch_id"]

            cancel = c.post(f"/v1/batches/{bid}/cancel")
            assert cancel.status_code == 200, (
                "a graphs:write key could not CANCEL — the cancel route's gate "
                "requires a scope that write does not imply: "
                f"{cancel.status_code} {cancel.text[:200]}")
            assert cancel.json()["status"] == "cancelled", cancel.json()

            listed = c.get("/v1/batches")
            assert listed.status_code == 200, (
                "write must imply read for the list route: " + listed.text[:200])
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_gated, None)


def test_acceptance_does_no_work_and_hands_off_after_the_rows_land(client, store):
    """Decision (a): the request must not wait for any extraction.

    The order is the property: the rows are written BEFORE the worker is
    handed the batch, so a worker can never see a batch id whose items are not
    yet durable — and the ack never waits for the worker. The `client` fixture
    asserts that ordering AT HAND-OFF TIME (a post-hoc check cannot tell the two
    orders apart — see its comment).
    """
    r = client.post("/v1/batches", json={"items": [{"ref": "/docs/a.md"}]})
    body = r.json()
    assert store.items(ORG_ID, body["batch_id"]), (
        "the rows must exist before the hand-off")
    assert client.dispatched == [body["batch_id"]]


def test_a_large_batch_is_refused_with_the_estimate_until_acknowledged(client):
    """Owner §4: the overage is shown BEFORE the work, and must be confirmed."""
    # 100 items ≈ 6.5M tokens, past the acknowledgement threshold (3M, one solo
    # month's included amount).
    items = [{"ref": f"/docs/{n}.md"} for n in range(100)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "BATCH_ACKNOWLEDGEMENT_REQUIRED"
    assert detail["estimate"]["estimated_tokens"] == 100 * bi.TOKENS_PER_MEDIAN_DOCUMENT
    assert detail["estimate"]["acknowledgement_required"] is True
    # The remedy is named, and the numbers are in the refusal itself.
    assert "acknowledge_overage" in detail["message"]

    acked = client.post("/v1/batches",
                        json={"items": items, "acknowledge_overage": True})
    assert acked.status_code == 201, acked.text


def test_the_estimate_reports_the_same_allowance_sessions_draw_on(client,
                                                                  monkeypatch):
    """Decision (b): ONE budget. The estimate reads the token dimension."""
    async def _with_allowance(org, resource, **kwargs):
        return {"max_extraction_tokens": 3_000_000}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _with_allowance)

    async def _offload(fn, **kwargs):
        return {"capture_tokens_total": 2_900_000}

    monkeypatch.setattr(ha, "_cp_offload", _offload)

    r = client.post("/v1/batches", json={"items": [{"ref": f"/d/{n}.md"}
                                                   for n in range(10)]})
    assert r.status_code == 201, r.text
    est = r.json()["estimate"]
    assert est["included_tokens"] == 3_000_000
    assert est["tokens_already_used"] == 2_900_000
    assert est["overage_tokens"] == 10 * bi.TOKENS_PER_MEDIAN_DOCUMENT - 100_000


def test_an_unreadable_allowance_does_not_refuse_the_batch(client, monkeypatch):
    """#3981: never refuse a paying org over our own bookkeeping fault."""
    async def _boom(org, resource, **kwargs):
        raise RuntimeError("control plane down")

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _boom)
    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert r.status_code == 201, r.text
    assert r.json()["estimate"]["included_tokens"] is None


def test_status_returns_every_item_with_a_reason_for_non_success(client, store):
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/d/a.md"}, {"ref": "/d/b.md"}, {"ref": "/d/c.md"}]})
    batch_id = r.json()["batch_id"]
    items = store.items(ORG_ID, batch_id)
    coord = bi.BatchCoordinator(store)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.INDEXED)
    coord.advance(ORG_ID, items[1], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[1], bi.BatchItemState.FAILED,
                  reason="non-UTF-8 content (decode failure)")

    s = client.get(f"/v1/batches/{batch_id}")
    assert s.status_code == 200, s.text
    body = s.json()
    assert body["counts"]["indexed"] == 1
    assert body["counts"]["failed"] == 1
    assert body["counts"]["queued"] == 1
    by_ref = {i["ref"]: i for i in body["items"]}
    assert by_ref["/d/b.md"]["reason"].startswith("non-UTF-8")
    # The status surface states the worker's own bound, so "why is nothing
    # moving" has an answer that is not "we do not know".
    assert body["worker"]["ceiling"] >= 1
    # Nothing claims completion: 2 of 3 items are terminal.
    assert body["complete"] is False


def test_status_is_404_for_an_unknown_batch(client):
    assert client.get("/v1/batches/batch_nope").status_code == 404


def test_cancel_stops_new_work_and_keeps_completed_work(client, store):
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/d/done.md"}, {"ref": "/d/todo.md"}]})
    batch_id = r.json()["batch_id"]
    items = store.items(ORG_ID, batch_id)
    coord = bi.BatchCoordinator(store)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.INDEXED,
                  tokens_in=40_000, tokens_out=20_000)

    c = client.post(f"/v1/batches/{batch_id}/cancel")
    assert c.status_code == 200, c.text
    body = c.json()
    assert body["status"] == "cancelled"
    by_ref = {i["ref"]: i for i in body["items"]}
    assert by_ref["/d/done.md"]["status"] == "indexed"
    assert by_ref["/d/done.md"]["tokens_total"] == 60_000
    assert by_ref["/d/todo.md"]["status"] == "cancelled"
    assert by_ref["/d/todo.md"]["tokens_total"] == 0
    assert "not charged" in body["message"]


def test_cancel_is_404_for_an_unknown_batch(client):
    assert client.post("/v1/batches/batch_nope/cancel").status_code == 404


def _stamped_init(real_init, clock):
    """Give every coordinator the next stamp, so two submissions differ."""
    def __init__(self, *a, **kw):
        kw["now"] = lambda: next(clock)
        real_init(self, *a, **kw)
    return __init__


def test_list_batches_is_newest_first_and_scoped(client, store, monkeypatch):
    """⛔ BOTH halves of the name, each pinned (#14415 review round 6, P3).

    The earlier cut asserted only `set(ids) == {…}` over ONE tenant, so it held
    with the ordering reversed (`reverse=True` → ascending) and with the org
    filter deleted — a set does not see either. The dashboard's whole reason for
    this route is order, and the whole reason for the filter is tenancy.
    """
    # Two DISTINCT created_at stamps: a real clock can put both submissions in
    # the same instant, and then the ordering test cannot see a reversal at all
    # (equal keys are stable under either direction — measured: the ascending
    # mutation stayed green until the stamps were separated).
    clock = iter(["2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00",
                  "2026-01-01T00:00:03+00:00"])
    # `_now` is an INSTANCE seam (`now` is a constructor argument), so the route's
    # own coordinator is what has to be patched.
    monkeypatch.setattr(bi.BatchCoordinator, "__init__",
                        _stamped_init(bi.BatchCoordinator.__init__, clock))
    first = client.post("/v1/batches", json={"items": [{"ref": "/a.md"}]}).json()
    second = client.post("/v1/batches", json={"items": [{"ref": "/b.md"}]}).json()
    # A batch belonging to ANOTHER tenant, in the same store.
    bi.BatchCoordinator(store).submit("org-someone-else", ["/theirs.md"])

    listed = client.get("/v1/batches")
    assert listed.status_code == 200
    ids = [b["batch_id"] for b in listed.json()["batches"]]
    assert ids == [second["batch_id"], first["batch_id"]], (
        f"newest first, and only this tenant's: {ids}")


def test_the_route_family_is_batches_never_packs(client):
    """/v1/packs is the ONTOLOGY pack surface and must stay untouched.

    A "pack" is a business/kind pack in this product (#318/#9583, #1935/epic
    #1891). Overloading that live public noun for a bundle of documents would
    confuse every generated client, so the bulk surface is `/v1/batches` and
    this test fails the day someone renames it back.
    """
    paths = {r.path for r in ha.app.routes if hasattr(r, "path")}
    assert "/v1/batches" in paths
    assert "/v1/batches/{batch_id}" in paths
    assert "/v1/batches/{batch_id}/cancel" in paths
    # The existing pack routes are still exactly the pack routes.
    assert "/v1/packs" in paths
    assert "/v1/packs/manifests" in paths
    assert not any(p.startswith("/v1/packs/") and "batch" in p for p in paths)


def test_an_empty_batch_is_refused_by_the_boundary(client):
    r = client.post("/v1/batches", json={"items": []})
    assert r.status_code == 422


def test_a_batch_over_the_item_cap_is_refused_at_the_boundary(client):
    """#14415 recut review (LOW): `max_length=_BATCH_MAX_ITEMS` had NO test.

    The BYTE bound is thoroughly pinned (the 413 detail, the env override, its
    reachability) and the LOWER bound is pinned above — but the item COUNT bound
    was enforced and unobserved, so deleting `max_length=_BATCH_MAX_ITEMS` left
    the suite green. That matters because the gap is not cosmetic: a path item is
    ~20 bytes, so inside the 4 MiB body cap one request could create ~200 000
    item rows and as many runner calls with nothing reddening.

    The cap is asserted as a BOUNDARY — `_BATCH_MAX_ITEMS` accepted, one more
    refused — so it cannot pass by the route refusing everything.
    """
    cap = ha._BATCH_MAX_ITEMS
    # A batch at the cap is large enough to need the owner's §4 acknowledgement,
    # which is a DIFFERENT refusal (402) and would mask the count bound.
    at_cap = client.post("/v1/batches", json={
        "acknowledge_overage": True,
        "items": [{"ref": f"/d/{i}.md"} for i in range(cap)]})
    assert at_cap.status_code == 201, (
        f"a batch at the cap ({cap}) was refused: "
        f"{at_cap.status_code} {at_cap.text[:200]}")

    over = client.post("/v1/batches", json={
        "acknowledge_overage": True,
        "items": [{"ref": f"/d/{i}.md"} for i in range(cap + 1)]})
    assert over.status_code == 422, (
        f"a batch of {cap + 1} items — one over the cap — was answered "
        f"{over.status_code}, so the count bound is not enforced: "
        f"{over.text[:200]}")


def test_the_item_cap_is_read_from_the_environment():
    """The cap is an operator lever, not a literal buried in the model.

    ⛔ RUN IN A SUBPROCESS, NOT BY `importlib.reload` (#14415 recut review).
    Reloading `hosted_api` in-process would build a SECOND `app` and a second set
    of route objects while every other test module in this session holds the
    first one — a cross-test hazard far worse than the unpinned constant it would
    be checking. A subprocess observes the lever with no shared state at all.
    """
    import os as _os
    import subprocess
    import sys

    code = (
        "import tortoise.hosted_api as ha; "
        "print(ha._BATCH_MAX_ITEMS)"
    )
    env = dict(_os.environ, TORTOISE_BATCH_MAX_ITEMS="7")
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env,
        check=False)
    assert out.returncode == 0, (
        "the item cap could not be read in a subprocess: " + out.stderr[-400:])
    assert out.stdout.strip() == "7", (
        "TORTOISE_BATCH_MAX_ITEMS did not reach the cap: "
        f"{out.stdout.strip()!r} (stderr: {out.stderr[-200:]})")


# ── read-path isolation (brief item 5) ─────────────────────────────────────
def test_a_batch_drain_takes_no_capture_slot_and_uses_its_own_pool(store,
                                                                   monkeypatch):
    """The isolation BOUND, as a property rather than a promise.

    Batch work must not consume the capture lane's admission slots (a saturated
    batch would then refuse customer captures with `capture_capacity_saturated`)
    and must not run on the capture pool (a slow item would sit ahead of a
    capture in the same queue).

    Stated with the number this relies on: **2 concurrent batch items**
    (`batch_ingest.BATCH_ITEMS_IN_FLIGHT`), on a pool that is not
    `_CAPTURE_EXECUTOR`, so the extra concurrent graph pressure a batch can add
    is bounded at 2 statements in flight while the capture ceiling (8, up to 16)
    and the read path's own pool stay entirely available. The failure mode that
    bound exists for is measured, not hypothetical: a second instance on the
    shared graph produced a **1,505 ms DB probe timeout** and 9/12 failed probes
    (#14219 item 5).
    """
    slots_taken: list[str] = []
    monkeypatch.setattr(ha, "_reserve_capture_slot",
                        lambda key: slots_taken.append(key))
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_batch_item_runner", lambda sdk, corpus, org_id: (
        lambda item: bi.ItemOutcome(bi.BatchItemState.INDEXED)))

    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md", "/d/b.md"])
    in_flight_before = ha._CAPTURE_IN_FLIGHT

    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    rows = store.items(ORG_ID, batch.batch_id)
    assert [i.state for i in rows] == [bi.BatchItemState.INDEXED] * 2
    assert slots_taken == [], "batch work must never take a capture slot"
    assert in_flight_before == ha._CAPTURE_IN_FLIGHT
    assert ha._BATCH_EXECUTOR is not ha._CAPTURE_EXECUTOR
    assert bi.BATCH_ITEMS_IN_FLIGHT <= ha._CAPTURE_MAX_IN_FLIGHT, (
        "the batch ceiling is a SMALL share of the capture lane's, so batch "
        "work can never out-schedule captures")


def test_a_drain_that_raises_leaves_the_rows_recoverable(store, monkeypatch):
    """An escaped worker failure must not lose work: `recover()` requeues it."""
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())

    def _explode(sdk, corpus, org_id):
        def _run(item):
            raise RuntimeError("the indexer pool is gone")
        return _run

    monkeypatch.setattr(ha, "_batch_item_runner", _explode)
    coord = bi.BatchCoordinator(store)
    batch, _ = coord.submit(ORG_ID, ["/d/a.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    # An escaped RUNNER exception is a FAILED ITEM, not a lost row (AX): the
    # reason names the cause and the batch stays usable.
    rows = store.items(ORG_ID, batch.batch_id)
    assert rows[0].state is bi.BatchItemState.FAILED
    assert "indexer pool" in rows[0].reason


def test_a_drain_that_dies_mid_item_leaves_it_recoverable(store, monkeypatch):
    """A KILLED process (not a raised exception) leaves `extracting` rows —
    which is exactly what `recover()` exists to requeue."""
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    rows = store.items(ORG_ID, batch.batch_id)
    assert rows[0].state is bi.BatchItemState.EXTRACTING
    # A killed process leaves the claim looking LIVE for one window; a restart
    # by definition has no process worth honouring, so it takes it back at once.
    assert bi.BatchCoordinator(store).recover(ORG_ID, stale_after_s=0) == [
        batch.batch_id]
    assert store.items(ORG_ID, batch.batch_id)[0].state is bi.BatchItemState.QUEUED


# ── the production runner, driven through the REAL indexer ──────────────────
def _corpus(tmp_path):
    """``(deployment_base, org_root)`` — the batch reads ONLY the org's subtree.

    The deployment base is shared by every tenant (``/data/ingest``) and its
    layout is ``<base>/<org>/…``; a batch resolves every path under
    ``<base>/<THIS org>``, so the fixture has to build that shape or it would be
    testing a boundary that does not exist.
    """
    base = tmp_path / "corpus"
    root = base / ORG_ID
    root.mkdir(parents=True)
    (root / "a.md").write_text("# Doc A\n\nbody one\n", encoding="utf-8")
    (root / "b.md").write_text("# Doc B\n\nbody two\n", encoding="utf-8")
    return base, root


def test_the_production_runner_indexes_through_the_existing_per_file_door(
        sdk_factory, tmp_path, monkeypatch):
    """End-to-end at the ITEM level, on a real graph: accept → indexed.

    This is the runner `_drain_batch` uses. It is `sdk._index_process_unit`, the
    per-file body of the `index_sources_from_directory` walk, so a batch item is
    filed through the SAME door as any other document — not a second pipeline.
    """
    base, root = _corpus(tmp_path)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219a")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)

    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)
    _batch, items = coord.submit(ORG_ID, [str(root / "a.md")])
    out = coord.run_item(ORG_ID, items[0], runner)

    assert out.state is bi.BatchItemState.INDEXED, out.reason
    assert out.tokens_in == 0 and out.tokens_out == 0, (
        "indexing spends no extraction tokens — the layer must not claim any")


def test_a_re_submitted_file_is_a_no_op_through_the_real_gate(
        sdk_factory, tmp_path, monkeypatch):
    """ACCEPTANCE, on the real indexer: duplicate-submit costs nothing.

    The indexer's own gate (stored `contentHash` vs the file's) reports
    `unchanged`, which this layer surfaces as `skipped-duplicate` — one meaning
    of "duplicate" across the two layers.
    """
    base, root = _corpus(tmp_path)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219b")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)

    _, first = coord.submit(ORG_ID, [str(root / "a.md")])
    assert coord.run_item(ORG_ID, first[0], runner).state is (
        bi.BatchItemState.INDEXED)

    # A DIFFERENT batch, the same bytes.
    _, second = coord.submit(ORG_ID, [str(root / "a.md")])
    dup = coord.run_item(ORG_ID, second[0], runner)
    assert dup.state is bi.BatchItemState.SKIPPED_DUPLICATE, dup.reason
    assert dup.tokens_in == 0 and dup.tokens_out == 0
    assert "no tokens spent" in dup.reason


def test_a_changed_file_is_re_written_not_skipped(sdk_factory, tmp_path,
                                                  monkeypatch):
    """#13451's trap, on the real gate: CHANGED text must not be called a dup.

    The indexer takes its WRITE path (status `updated`), which re-writes the
    Source and re-embeds — the stale vector is refreshed rather than left
    describing text that no longer exists.
    """
    base, root = _corpus(tmp_path)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219c")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)

    _, first = coord.submit(ORG_ID, [str(root / "a.md")])
    assert coord.run_item(ORG_ID, first[0], runner).state is (
        bi.BatchItemState.INDEXED)

    (root / "a.md").write_text("# Doc A\n\nbody ONE CHANGED\n", encoding="utf-8")
    _, second = coord.submit(ORG_ID, [str(root / "a.md")])
    changed = coord.run_item(ORG_ID, second[0], runner)
    assert changed.state is bi.BatchItemState.INDEXED, changed.reason
    assert changed.state is not bi.BatchItemState.SKIPPED_DUPLICATE


def test_one_bad_file_does_not_fail_the_batch_on_the_real_indexer(
        sdk_factory, tmp_path, monkeypatch):
    """ACCEPTANCE, AX: one unreadable file leaves the rest of the batch usable."""
    base, root = _corpus(tmp_path)
    (root / "bad.md").write_bytes(b"# Bad\n\n\xff\xfe not utf-8\n")
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219d")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)

    batch, items = coord.submit(ORG_ID, [str(root / "a.md"),
                                         str(root / "bad.md"),
                                         str(root / "b.md")])
    for it in items:
        coord.run_item(ORG_ID, it, runner)
    settled = coord.settle(ORG_ID, batch.batch_id)
    rows = {i.ref: i for i in store.items(ORG_ID, batch.batch_id)}

    assert rows[str(root / "a.md")].state is bi.BatchItemState.INDEXED
    assert rows[str(root / "b.md")].state is bi.BatchItemState.INDEXED
    bad = rows[str(root / "bad.md")]
    assert bad.state is bi.BatchItemState.FAILED
    assert bad.reason, "a failure must carry a reason a customer can act on"
    assert settled.state is bi.BatchState.PARTIAL


def test_a_ref_outside_the_ingest_base_is_refused_before_any_read(
        sdk_factory, tmp_path, monkeypatch):
    """#329: the path bound is a REFUSAL, never a read (and never a loss)."""
    base, _root = _corpus(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("# Nope\n\nsecret\n", encoding="utf-8")
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219e")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)
    _, items = coord.submit(ORG_ID, [str(outside)])
    out = coord.run_item(ORG_ID, items[0], runner)
    assert out.state is bi.BatchItemState.FAILED
    assert "refused before any read" in out.reason


def test_a_second_drain_of_the_same_batch_does_not_double_run_items(
        store, monkeypatch):
    """The one race this layer can cause: two drains of one batch.

    Without the claim both would see a `queued` row and both call the runner —
    double work and double spend. The claim is process-local and that limit is
    declared (see `_BATCH_DRAINING`).
    """
    calls: list[str] = []

    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())

    def _runner(sdk, corpus, org_id):
        def _run(item):
            calls.append(item.item_id)
            # The second drain, if it were allowed, would enter here too.
            ha._drain_batch({"org_id": ORG_ID}, item.batch_id)
            return bi.ItemOutcome(bi.BatchItemState.INDEXED)
        return _run

    monkeypatch.setattr(ha, "_batch_item_runner", _runner)
    coord = bi.BatchCoordinator(store)
    batch, _ = coord.submit(ORG_ID, ["/d/a.md", "/d/b.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)
    assert len(calls) == 2, f"each item must run exactly once, got {calls}"
    assert len(set(calls)) == 2


def test_a_graph_bound_key_is_refused_on_every_batch_surface(client, store,
                                                            monkeypatch):
    """The batch rows live on the tenant's DEFAULT graph, so a per-graph key
    must be refused rather than read a different graph's absence as 404."""
    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: {
        "org_id": ORG_ID, "key_id": None, "legacy_full_access": True,
        "tier": "free", "graph_id": "graph-other",
    }
    for method, path in (("post", "/v1/batches"),
                         ("get", "/v1/batches"),
                         ("get", "/v1/batches/batch_x"),
                         ("post", "/v1/batches/batch_x/cancel")):
        call = getattr(client, method)
        r = call(path) if method == "get" and path == "/v1/batches" else (
            call(path, json={"items": [{"ref": "/a.md"}]})
            if path == "/v1/batches" else call(path))
        assert r.status_code == 403, f"{method} {path} -> {r.status_code}"
        assert r.json()["detail"]["error_code"] == "GRAPH_SCOPED_TEAM_SURFACE"


def test_inline_text_is_accepted_and_staged_under_the_ingest_base(client, store,
                                                                 tmp_path,
                                                                 monkeypatch):
    base = tmp_path / "corpus"
    base.mkdir()
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    r = client.post("/v1/batches", json={"items": [
        {"ref": "contract.md", "text": "# Contract\n\nterms\n"}]})
    assert r.status_code == 201, r.text
    batch_id = r.json()["batch_id"]
    row = store.items(ORG_ID, batch_id)[0]
    # ⛔ Under THIS ORG's subtree, never the deployment root: the staged file is
    # the tenant's own document and another tenant must not be able to name it.
    assert row.staged_path.startswith(str(base / ORG_ID))
    from pathlib import Path

    assert Path(row.staged_path).read_text(encoding="utf-8") == (
        "# Contract\n\nterms\n")
    # …and the identity was derived from the text at acceptance, so a duplicate
    # is visible before any read (no tokens spent on it later).
    assert row.content_key == bi.content_key("# Contract\n\nterms\n")


def test_inline_text_without_configured_storage_is_a_503_not_a_fake_ack(
        client, monkeypatch):
    """A server missing its storage config is 503, never a 400 that a client
    with a valid body would retry for ever (#14219 review, NB5)."""
    monkeypatch.delenv("TORTOISE_INGEST_BASE_DIR", raising=False)
    r = client.post("/v1/batches", json={"items": [
        {"ref": "contract.md", "text": "# Contract\n\nterms\n"}]})
    assert r.status_code == 503, r.text
    assert "storage" in r.json()["detail"].lower()
    assert "paths under" in r.json()["detail"]


# ── the review's BLOCKING findings, pinned ─────────────────────────────────
def test_a_ref_naming_another_tenants_file_is_refused(client, store, tmp_path,
                                                      monkeypatch):
    """BLOCKING 1: the ingest base is deployment-wide; the BOUND is per org.

    `TORTOISE_INGEST_BASE_DIR` is one directory for every tenant (its documented
    layout is `<base>/<org>/…`), so resolving a caller's `ref` against it would
    let any tenant index any other tenant's file — a cross-tenant read with an
    ordinary write key. Both the org's own file and another org's are laid out
    here, and only the first may be read.
    """
    base = tmp_path / "corpus"
    (base / ORG_ID).mkdir(parents=True)
    (base / "victim-org").mkdir(parents=True)
    (base / ORG_ID / "mine.md").write_text("# Mine\n\nmine\n", encoding="utf-8")
    (base / "victim-org" / "secret.md").write_text(
        "# Victim\n\nsecret\n", encoding="utf-8")
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))

    r = client.post("/v1/batches", json={"items": [
        {"ref": str(base / ORG_ID / "mine.md")},
        {"ref": str(base / "victim-org" / "secret.md")},
    ]})
    assert r.status_code == 201, r.text
    batch_id = r.json()["batch_id"]

    from tortoise import hosted_api as _ha
    sdk = object()  # never reached: both items are settled by the path bound
    runner = _ha._batch_item_runner(sdk, "corpus", ORG_ID)
    coord = bi.BatchCoordinator(store)
    out = [coord.run_item(ORG_ID, i, runner) for i in store.items(ORG_ID, batch_id)]

    assert out[0].state is bi.BatchItemState.FAILED, (
        "an object() sdk cannot index — the first item's refusal is the sdk, "
        "not the bound")
    assert out[1].state is bi.BatchItemState.FAILED
    assert "this team's document storage" in out[1].reason, (
        f"the other tenant's path must be refused by the TENANCY bound, not by "
        f"accident (got {out[1].reason!r})")


def test_bookkeeping_does_not_queue_behind_a_running_drain(client, store,
                                                           monkeypatch):
    """BLOCKING 3: the status surface must not wait for a drain (~15 h/batch).

    Two drains hold every worker of the DRAIN pool for the whole batch; a status
    read that shared that pool would wait behind them and the 10 s transport
    bound would turn it into a 504 for a handler that had already done its work.
    """
    import time

    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    batch_id = r.json()["batch_id"]

    release = __import__("threading").Event()
    try:
        held = [ha._BATCH_EXECUTOR.submit(release.wait, 10)
                for _ in range(ha._BATCH_EXECUTOR._max_workers)]
        started = time.monotonic()
        s = client.get(f"/v1/batches/{batch_id}")
        elapsed = time.monotonic() - started
    finally:
        release.set()
        for f in held:
            f.result(timeout=5)

    assert s.status_code == 200, s.text
    assert elapsed < 3.0, (
        f"the status route waited {elapsed:.2f}s behind the drain pool — it must "
        "run on its own pool")
    assert ha._BATCH_DB_EXECUTOR is not ha._BATCH_EXECUTOR


def test_a_deferred_batch_is_remembered_and_retried(client, store, monkeypatch):
    """BLOCKING 4: an ACKed batch the ceiling/gate deferred must not be orphaned.

    `submit` returning False (ceiling full, or the off-peak window closed) used
    to be discarded: the batch was ACKed with an ETA and never worked. The
    deferral is now remembered, and the retry tick hands it over once it can.
    """
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda *a, **k: False),
    })())

    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert r.status_code == 201
    batch_id = r.json()["batch_id"]
    deferred = [bid for _org, bid in ha._BATCH_RETRY]
    assert batch_id in deferred, (
        "a refused submit must be REMEMBERED, not dropped on the floor")

    # The window opens: the retry tick hands it to the worker and forgets it.
    submitted: list[str] = []
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda fn, *a, **k: submitted.append(a[1]) or True),
    })())
    ha._batch_retry_once()

    assert submitted == [batch_id]
    assert [bid for _org, bid in ha._BATCH_RETRY] == []


def test_the_first_batch_touch_after_a_boot_resumes_unfinished_work(
        client, store, monkeypatch):
    """BLOCKING 5: `recover()` needs a CALLER, or "a restart resumes" is prose."""
    monkeypatch.setattr(ha, "_BATCH_SCAN", {})
    # The claim the dead process left behind is older than the reclaim window.
    monkeypatch.setattr(bi, "BATCH_RECLAIM_AFTER_S", 0.0)
    submitted: list[str] = []
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda fn, *a, **k: submitted.append(a[1]) or True),
    })())
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    # …the process died mid-item.
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)

    listed = client.get("/v1/batches")
    assert listed.status_code == 200, listed.text

    rows = store.items(ORG_ID, batch.batch_id)
    assert rows[0].state is bi.BatchItemState.QUEUED, (
        "the interrupted item must be requeued by the tenant's first touch")
    assert batch.batch_id in submitted, (
        "resumed work must be handed to a worker, not just relabelled")
    recovered = store.get_batch(ORG_ID, batch.batch_id)
    assert recovered.state is bi.BatchState.RESUMING


def test_the_advertised_inline_bound_is_reachable(client, store, tmp_path,
                                                  monkeypatch):
    """BLOCKING 6: the route's body cap and its own bound are ONE number.

    The default 256 KiB body cap made the handler's 4 MiB bound dead code, so a
    customer uploading real documents got the generic cap message and the
    "send it as several batches" guidance could never fire.
    """
    from tortoise import body_limits

    assert bi.BATCH_MAX_INLINE_BYTES > body_limits.BODY_MAX_BYTES

    base = tmp_path / "corpus"
    (base / ORG_ID).mkdir(parents=True)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    # 400 KiB of text: past the DEFAULT cap, inside the batch route's own.
    big = "# Doc\n\n" + ("x" * 400_000)
    r = client.post("/v1/batches", json={"items": [{"ref": "big.md", "text": big}]})
    assert r.status_code == 201, (
        f"a 400 KiB document must be accepted on this route (got "
        f"{r.status_code}: {r.text[:200]})")

    # …and past the batch's own bound it is a 413 that says what to do.
    huge = "# Doc\n\n" + ("x" * (bi.BATCH_MAX_INLINE_BYTES + 1024))
    too_big = client.post("/v1/batches",
                          json={"items": [{"ref": "huge.md", "text": huge}]})
    assert too_big.status_code == 413, too_big.text


def _age_claim(store, org_id, batch_id, item_id,
               seconds=bi.BATCH_RECLAIM_AFTER_S + 1):
    """Age a row's claim clock so the reclaim window treats it as DEAD.

    ⛔ Aged, not switched off: `BATCH_RECLAIM_AFTER_S` is the rule under test, and
    a test that sets the window to 0 is testing a different rule (and would pass
    even if the guard did not exist). This leaves the real window in place and
    makes the claim genuinely old.
    """
    from datetime import UTC, datetime, timedelta

    item = store.get_item(org_id, batch_id, item_id)
    item.updated_at = (
        datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    store.put_item(org_id, item)
    return item


def test_an_embedded_item_can_be_finished_not_re_claimed(store):
    """NB10: `embedded` is a legal starting point, not an illegal re-entry.

    The claim is AGED, not switched off: a FRESH `embedded` row belongs to a live
    runner and is left alone (`test_a_fresh_claim_is_never_re_claimed_by_the_drain`);
    the one whose runner is gone must still be finishable.
    """
    coord = bi.BatchCoordinator(store)
    _batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EMBEDDED)
    # The claim must be OLD before this pass may re-enter it (a fresh one may
    # belong to a live peer — #14415 review round 5).
    _age_claim(store, ORG_ID, items[0].batch_id, items[0].item_id)
    out = coord.run_item(ORG_ID, items[0],
                         lambda i: bi.ItemOutcome(bi.BatchItemState.INDEXED))
    assert out.state is bi.BatchItemState.INDEXED


def test_the_list_surface_reports_real_item_counts(client, store):
    """NB3: a list saying `items_total: 0` for a 500-item batch is a lie."""
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/d/a.md"}, {"ref": "/d/b.md"}]})
    batch_id = r.json()["batch_id"]
    items = store.items(ORG_ID, batch_id)
    coord = bi.BatchCoordinator(store)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.INDEXED)

    listed = client.get("/v1/batches").json()["batches"]
    row = next(b for b in listed if b["batch_id"] == batch_id)
    assert row["items_total"] == 2
    assert row["counts"]["indexed"] == 1
    assert row["counts"]["pending"] == 1
    assert "items" not in row, "the list must not ship every item payload"


def test_a_staged_path_is_never_put_on_the_wire(client, store, tmp_path,
                                               monkeypatch):
    """NB4: the server's absolute filesystem path is not a customer field."""
    base = tmp_path / "corpus"
    base.mkdir()
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    r = client.post("/v1/batches", json={"items": [
        {"ref": "x.md", "text": "# X\n\nx\n"}]})
    assert r.status_code == 201
    batch_id = r.json()["batch_id"]
    detail = client.get(f"/v1/batches/{batch_id}").json()
    assert all("staged_path" not in it for it in detail["items"])
    assert str(base) not in str(detail)


def test_the_estimate_reads_the_door_that_declares_the_token_dimension():
    """NB7: pin the resource label, or the regression it fixed returns silently.

    `capture_extraction` DECLARES `resources={"sessions"}`, and
    `_carry_allowances` returns the org UNCHANGED for a label no dimension
    declares — so an estimate carrying any other label silently reports "no
    included amount" for ever.
    """
    from tortoise.allowance_gate import DIMENSIONS

    dim = next(d for d in DIMENSIONS if d.dimension == "capture_extraction")
    assert ha._BATCH_ALLOWANCE_RESOURCE in dim.resources, (
        f"the estimate reads {ha._BATCH_ALLOWANCE_RESOURCE!r} but the dimension "
        f"is declared on {sorted(dim.resources)} — the carry would return the org "
        "unchanged and the estimate would report 'no included amount'")


# ── #14415 review round 1: the caller halves of B1/B2/B4 ──────────────────
def test_the_first_touch_does_not_requeue_a_batch_a_live_drain_owns(
        client, store, monkeypatch):
    """⛔ B1 (caller half): "on boot" must not claim a LIVE drain's batch.

    `_recover_org_batches` runs on the first touch of the tenant's batch surface,
    and in the documented flow that touch is the customer's status poll — mid
    drain. The live set is passed to `recover()` so a claim belonging to a
    process that is still running is not treated as a dead one. Without this the
    live runner's `indexed` outcome became an illegal edge and was discarded.
    """
    monkeypatch.setattr(ha, "_BATCH_SCAN", {})
    submitted: list[str] = []
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda fn, *a, **k: submitted.append(a[1]) or True),
    })())
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)

    # The drain for THIS batch is live in this process.
    ha._BATCH_DRAINING.add(batch.batch_id)
    try:
        assert ha._recover_org_batches({"org_id": ORG_ID}) == []
    finally:
        ha._BATCH_DRAINING.discard(batch.batch_id)

    row = store.items(ORG_ID, batch.batch_id)[0]
    assert row.state is bi.BatchItemState.EXTRACTING, (
        "a live drain's claim must survive the first status poll")
    assert submitted == [], "a live batch must not be re-submitted by recovery"

    # With no live drain the same row IS recoverable — the hook still works.
    # (The org was marked recovered by the first call, so it must be cleared:
    # that idempotence is `recover()`'s own one-scan-per-tenant contract.) The
    # claim must also be STALE: `BATCH_RECLAIM_AFTER_S` is what stops a poll from
    # taking a claim a PEER process holds, so a dead-in-this-process claim that is
    # one second old is deliberately left alone by default.
    monkeypatch.setattr(bi, "BATCH_RECLAIM_AFTER_S", 0.0)
    ha._BATCH_SCAN.pop(ORG_ID, None)
    assert ha._recover_org_batches({"org_id": ORG_ID}) == [batch.batch_id]
    assert store.items(ORG_ID, batch.batch_id)[0].state is (
        bi.BatchItemState.QUEUED)


def test_a_drain_that_leaves_an_item_non_terminal_re_drives_it(store,
                                                              monkeypatch):
    """⛔ B2 (caller half): nothing re-scheduled a non-terminal leftover.

    `_BATCH_RETRY` is filled only when a SUBMIT is refused, and `recover()` runs
    once per org per process — so an item left `queued` by a retryable skip (or
    `extracting` by a swallowed `IllegalTransition`) sat non-terminal for the
    process lifetime: the customer's status surface read `pending > 0` with no
    error and no progress.
    """
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_item_runner",
                        lambda sdk, corpus, org_id: (
                            lambda item: bi.ItemOutcome(
                                bi.BatchItemState.QUEUED,
                                reason="index lock held")))

    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert [bid for _org, bid in ha._BATCH_RETRY] == [batch.batch_id], (
        "the leftover must be queued for another pass, not stranded")
    assert store.items(ORG_ID, batch.batch_id)[0].state is (
        bi.BatchItemState.QUEUED)

    # ⛔ …and the loop is BOUNDED: once the ceiling is spent the same drain
    # settles the item FAILED, so the retry stops instead of spinning for ever.
    for _ in range(bi.BATCH_MAX_ATTEMPTS):
        ha._BATCH_RETRY.clear()
        ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)
    assert store.items(ORG_ID, batch.batch_id)[0].state is (
        bi.BatchItemState.FAILED)
    assert [bid for _org, bid in ha._BATCH_RETRY] == []


def test_both_suites_are_selected_by_a_hosted_api_only_diff():
    """⛔ B4: registration that no diff class reaches is a guard that never runs.

    Selection is surface -> membership. Both suites pin the `/v1/batches`
    handlers in `tortoise/hosted_api.py` (an EXACT `api` SOURCE_PATTERNS match,
    which REPLACES the `core` fallback), so registering them on `core` alone left
    a `hosted_api.py`-only diff running NEITHER — the route layer could regress
    behind a green required check. `--integrity` reads classification, not
    reachability, so it stayed green over the gap.
    """
    from tools.ci_selection import load_manifest, select

    selected = set(select(["tortoise/hosted_api.py"], "pull_request",
                          load_manifest())["test_files"])
    for name in ("test_14219_batch_ingest.py", "test_14219_batches_api.py"):
        assert name in selected, (
            f"{name} is not selected by a tortoise/hosted_api.py diff — the "
            "suite that pins the route layer would not run on the change it "
            "guards")

    layer = set(select(["tortoise/batch_ingest.py"], "pull_request",
                       load_manifest())["test_files"])
    for name in ("test_14219_batch_ingest.py", "test_14219_batches_api.py"):
        assert name in layer, (
            f"{name} is not selected by a tortoise/batch_ingest.py diff")


# ── #14415 review round 2: the caller halves, pinned ──────────────────────
def test_a_drain_that_fails_before_it_can_read_the_rows_still_re_drives(store,
                                                                      monkeypatch):
    """⛔ ROUND-2 BLOCKING 1 arm 1: the re-drive was the try block's last line.

    One transient failure BEFORE it — `_batch_store_for`, a `store.items()`,
    `settle()` — and nothing re-drove the batch: `_BATCH_RETRY` stayed empty and
    `recover()` is one-shot per org, so the status surface reported
    `pending > 0` for the process lifetime with no error and no progress. The
    re-drive lives in `finally` now, and a pass that cannot even build a store
    still re-drives blind — the next tick re-reads the rows.
    """
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])

    def _no_store(org):
        raise RuntimeError("credential refresh failed")

    monkeypatch.setattr(ha, "_batch_store_for", _no_store)
    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md"])

    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert [bid for _org, bid in ha._BATCH_RETRY] == [batch.batch_id], (
        "a pass that failed before it could read the rows must still re-drive")
    assert batch.batch_id not in ha._BATCH_DRAINING, (
        "the process-local claim must be released even on that path, or the "
        "batch could never be worked again")


def test_cancelling_an_already_finished_batch_does_not_claim_it_was_stopped(
        client, store, monkeypatch):
    """⛔ ROUND-2 NB5: the copy contradicted the payload.

    The message was set unconditionally, so cancelling a settled batch returned
    `status: completed` beside "Cancelled. … not charged" over work that
    completed and WAS charged — the same lie B3 exists to prevent, one layer up.
    """
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    for it in items:
        coord.advance(ORG_ID, it, bi.BatchItemState.EXTRACTING, attempt=True)
        coord.advance(ORG_ID, it, bi.BatchItemState.INDEXED, tokens_in=9)
    coord.settle(ORG_ID, batch.batch_id)

    r = client.post(f"/v1/batches/{batch.batch_id}/cancel")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed"
    assert not body["cancelled_at"]
    assert "Cancelled." not in body["message"], (
        "the copy must not tell the customer work was stopped and not charged "
        f"over a completed batch: {body['message']!r}")
    assert "already finished" in body["message"]


# ── #14415 review round 3: the three blocking findings, pinned ────────────
def test_a_breakdown_that_hides_the_leftover_still_re_drives(store,
                                                            monkeypatch):
    """⛔ ROUND-3 BLOCKING 1: the re-drive was conditional on the read that broke.

    One graph outage spans `settle()`'s read and the `finally`'s own read
    back-to-back, so `any(not item.terminal ...)` never evaluated and nothing was
    enqueued — the round-2 wedge, restored. An unreadable leftover is not
    evidence of completion: it re-drives blind.
    """
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_batch_item_runner",
                        lambda sdk, corpus, org_id: (
                            lambda item: bi.ItemOutcome(bi.BatchItemState.QUEUED,
                                                        reason="index lock held")))

    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md"])
    # The batch's first read succeeds and every LATER one fails: the drain claims
    # the item, then its settle read and the finally's read both blow up.
    real_items = store.items
    calls = {"n": 0}

    def flaky_items(org_id, batch_id):
        calls["n"] += 1
        if calls["n"] <= 1:
            return real_items(org_id, batch_id)
        raise RuntimeError("graph outage")

    monkeypatch.setattr(store, "items", flaky_items)
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert [bid for _org, bid in ha._BATCH_RETRY] == [batch.batch_id], (
        "a leftover we could not READ must be re-driven, never assumed finished")
    assert batch.batch_id not in ha._BATCH_DRAINING


def test_a_persistent_read_fault_stops_being_re_driven_at_the_ceiling(
        store, monkeypatch):
    """#14415 review round 22 (MEDIUM): the loop the ceiling claims to bound.

    `_drain_batch`'s own comment says "`BATCH_MAX_ATTEMPTS` is what bounds the
    loop", and its re-drive decision was `any(not item.terminal)`. For the fault
    class `_note_failed_pass` names first — "an unreadable row, a graph timeout on
    the read" — NOTHING was written (no attempt counted, no `failed` settle), so
    the row stayed `queued` and every retry tick re-drove it for the life of the
    process. This pins the bound the comment claims: the drain stops.
    """
    bi._reset_failed_passes()
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_batch_item_runner", lambda sdk, corpus, org_id: (
        lambda item: bi.ItemOutcome(bi.BatchItemState.INDEXED)))

    reads = {"n": 0}
    enqueues: list[str] = []

    def unreadable(org_id, batch_id, item_id):
        reads["n"] += 1
        raise RuntimeError("graph probe timeout")

    real_enqueue = ha._batch_retry_enqueue

    def counting_enqueue(org, bid):
        enqueues.append(bid)
        return real_enqueue(org, bid)

    monkeypatch.setattr(store, "get_item", unreadable)
    monkeypatch.setattr(ha, "_batch_retry_enqueue", counting_enqueue)
    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md"])

    for _ in range(bi.BATCH_MAX_ATTEMPTS + 5):
        ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    reads_at_ceiling = reads["n"]
    enqueues_at_ceiling = len(enqueues)
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert reads["n"] == reads_at_ceiling, (
        "the drain kept attempting an item whose passes cannot read the row — "
        "the ceiling does not bound the loop")
    assert len(enqueues) == enqueues_at_ceiling, (
        "an exhausted item was re-driven again after the ceiling "
        f"({enqueues_at_ceiling} -> {len(enqueues)} enqueues)")

    assert bi.failed_pass_count(
        ORG_ID, batch.batch_id, _items[0].item_id) == bi.BATCH_MAX_ATTEMPTS, (
        "the passes that could not read the row were not counted to the ceiling")
    assert not bi.passes_exhausted(ORG_ID, batch.batch_id, "another-item"), (
        "an unrelated item inherited an exhausted item's count")


def test_a_settle_write_that_failed_leaves_the_row_repaired_not_lagging(
        store, monkeypatch):
    """⛔ ROUND-3 BLOCKING 1 arm B: all items terminal, `settle()` lost.

    `any(not item.terminal)` is False, so nothing re-drove and nothing repaired:
    the row sat `accepted` over finished, charged work for the process lifetime —
    `complete: false`, `pending: 0` — while ONE pass repairs it to `completed`.
    """
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_batch_item_runner",
                        lambda sdk, corpus, org_id: (
                            lambda item: bi.ItemOutcome(bi.BatchItemState.INDEXED,
                                                        tokens_in=5)))

    coord = bi.BatchCoordinator(store)
    batch, _items = coord.submit(ORG_ID, ["/d/a.md"])
    # Every item lands; only the batch row's write fails. Both writers are
    # faulted: `settle()` writes through `put_batch_if_state` (the batch row's
    # compare-and-set, #14415 review round 5), so faulting `put_batch` alone
    # would let the settle land and the test would prove nothing.
    real_put_batch = store.put_batch
    real_put_batch_if_state = store.put_batch_if_state
    state = {"fail": True}

    def flaky_put_batch(row):
        if state["fail"]:
            raise RuntimeError("put_batch timeout")
        return real_put_batch(row)

    def flaky_put_batch_if_state(row, expected):
        if state["fail"]:
            raise RuntimeError("put_batch_if_state timeout")
        return real_put_batch_if_state(row, expected)

    monkeypatch.setattr(store, "put_batch", flaky_put_batch)
    monkeypatch.setattr(store, "put_batch_if_state", flaky_put_batch_if_state)
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)
    state["fail"] = False
    # The pass could not write the row, so it must remember the batch…
    assert [bid for _org, bid in ha._BATCH_RETRY] == [batch.batch_id]
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    # …and the repair pass, with the write working again, settles it.
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)
    row = store.get_batch(ORG_ID, batch.batch_id)
    assert row.state is bi.BatchState.COMPLETED, (
        f"a lagging row over finished work must be repaired, not left {row.state}")
    assert [bid for _org, bid in ha._BATCH_RETRY] == []


def test_a_retry_pass_never_runs_work_on_a_cancelled_batch(store, monkeypatch):
    """⛔ ROUND-3 BLOCKING 2: the re-drive could spend AFTER a cancel.

    A drain whose terminal write failed left an item `extracting` with
    attempts=1; `cancel()` leaves such a row alone (it may be a live runner); the
    retry tick then re-entered the drain and started a THIRD runner call after
    the cancel the customer was told would not be charged — measured: three
    runner calls, 3,000 tokens, row `cancelled`, both items `indexed`.
    """
    calls: list[str] = []

    # `_BATCH_RETRY` is a module global shared with every other test in this
    # module; isolate it so the assertion below is about THIS batch.
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())

    def _runner(sdk, corpus, org_id):
        def _run(item):
            calls.append(item.item_id)
            return bi.ItemOutcome(bi.BatchItemState.INDEXED, tokens_in=1000)
        return _run

    monkeypatch.setattr(ha, "_batch_item_runner", _runner)
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md", "/d/b.md"])
    # Item 2 is mid-flight when the process's bookkeeping write fails and the
    # customer, seeing a stuck batch, cancels.
    coord.advance(ORG_ID, items[1], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.cancel(ORG_ID, batch.batch_id, reason="stuck, stop it")
    # ⛔ THE CLAIM IS AGED, because the reclaim window now applies to EVERY caller
    # (#14415 review round 10): a 0 s claim may belong to a live runner — on a
    # rolling deploy the old replica's work is still in flight — so it is left
    # alone and a later pass settles it once stale. This test is about the cancel
    # STOPPING work and the row not stranding; the stale claim is what proves the
    # second half.
    dead = store.get_item(ORG_ID, batch.batch_id, items[1].item_id)
    dead.updated_at = "2000-01-01T00:00:00+00:00"
    store.put_item(ORG_ID, dead)
    before = list(calls)

    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert calls == before, (
        f"the retry tick ran {len(calls) - len(before)} runner call(s) after a "
        "cancel — nothing may run and nothing may be charged after it")
    after = store.items(ORG_ID, batch.batch_id)
    assert all(i.terminal for i in after), (
        f"the dead claim must be settled, not stranded non-terminal: "
        f"{[(i.ref, str(i.state)) for i in after]}")
    assert all(i.state is bi.BatchItemState.CANCELLED for i in after)
    assert store.get_batch(ORG_ID, batch.batch_id).state is bi.BatchState.CANCELLED
    assert [bid for _org, bid in ha._BATCH_RETRY] == [], (
        "a cancelled batch must not be re-driven at all")


def test_a_claim_re_entered_from_extracting_counts_towards_the_ceiling(store,
                                                                     monkeypatch):
    """⛔ ROUND-3 BLOCKING 3: the ceiling never fired on a re-entered claim.

    It lived inside `if fresh.state is QUEUED`, so an item re-driven from a dead
    `extracting` claim never incremented `attempts`: every retry tick called the
    runner again, spending real tokens the failed advance never recorded.
    """
    calls: list[int] = []

    def _runner(item):
        calls.append(item.attempts)
        return bi.ItemOutcome(bi.BatchItemState.INDEXED, tokens_in=7)

    # The claim this re-entry inherits is STALE: a live one belongs to a runner
    # and is never re-claimed at all (`BATCH_RECLAIM_AFTER_S`).
    monkeypatch.setattr(bi, "BATCH_RECLAIM_AFTER_S", 0.0)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)

    # The terminal write keeps failing, so the item stays `extracting` and is
    # re-entered by each pass. The ceiling must bound it. ⛔ BOTH write paths are
    # faulted (#14415 review round 4): the terminal write is a COMPARE-AND-SET
    # (`put_item_if_state`) now, so patching `put_item` alone injected the fault
    # into a path this test no longer exercises — the item reached `indexed` and
    # the ceiling was never asked the question.
    real_put_item = store.put_item
    real_put_item_if_state = store.put_item_if_state

    def failing_terminal_write(org_id, item):
        if item.state in (bi.BatchItemState.INDEXED,):
            raise RuntimeError("put_item timeout")
        return real_put_item(org_id, item)

    def failing_terminal_write_if_state(org_id, item, expected,
                                        expected_attempts=None,
                                        token_delta=None):
        if item.state in (bi.BatchItemState.INDEXED,):
            raise RuntimeError("put_item_if_state timeout")
        return real_put_item_if_state(org_id, item, expected)

    monkeypatch.setattr(store, "put_item", failing_terminal_write)
    monkeypatch.setattr(store, "put_item_if_state",
                        failing_terminal_write_if_state)
    for _ in range(bi.BATCH_MAX_ATTEMPTS + 2):
        row = store.items(ORG_ID, batch.batch_id)[0]
        if row.state in (bi.BatchItemState.EXTRACTING, bi.BatchItemState.EMBEDDED):
            _age_claim(store, ORG_ID, batch.batch_id, row.item_id)
            row = store.items(ORG_ID, batch.batch_id)[0]
        # The drain's own per-item guard: a bookkeeping failure must not
        # abandon the rest, and the item keeps whatever state it reached.
        with contextlib.suppress(RuntimeError):
            coord.run_item(ORG_ID, row, _runner)

    assert len(calls) <= bi.BATCH_MAX_ATTEMPTS, (
        f"the runner was called {len(calls)} times for a bound of "
        f"{bi.BATCH_MAX_ATTEMPTS} — an unbounded re-entry spends invisibly")
    final = store.items(ORG_ID, batch.batch_id)[0]
    assert final.state is bi.BatchItemState.FAILED
    assert "gave up" in final.reason


def test_a_relative_ref_resolves_under_the_org_root_not_the_server_cwd(
        sdk_factory, tmp_path, monkeypatch):
    """⛔ ROUND-4 REVIEW P1: the documented `ref` form was UNREACHABLE.

    The model's own docstring promised a path "under TORTOISE_INGEST_BASE_DIR",
    which every ordinary caller supplies relative (`a.md`) — but the resolver
    resolved a relative candidate against the process CWD and refused it, so no
    customer could use it (they cannot spell an absolute server path, and the API
    never tells them the base). Measured on the pre-fix tree: `a.md` -> refused.

    The join under the ORG root must not weaken the tenancy bound: `..` still
    escapes the root and is still refused before any read.
    """
    base, _root = _corpus(tmp_path)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    sdk = sdk_factory(namespace="test_suite_batch14219rel")
    runner = ha._batch_item_runner(sdk, "corpus", ORG_ID)
    store = bi.InMemoryBatchStore()
    coord = bi.BatchCoordinator(store)

    _, items = coord.submit(ORG_ID, ["a.md"])
    out = coord.run_item(ORG_ID, items[0], runner)
    assert out.state is bi.BatchItemState.INDEXED, (
        f"a relative ref must resolve under <base>/<org_id>; got {out.reason}")

    # The bound still holds: a traversal out of the org root is refused, and
    # (victim org file exists) it is refused BEFORE any read.
    victim = base / "org_victim"
    victim.mkdir()
    (victim / "secret.md").write_text("another tenant\n", encoding="utf-8")
    _, escaped = coord.submit(ORG_ID, ["../org_victim/secret.md"])
    bad = coord.run_item(ORG_ID, escaped[0], runner)
    assert bad.state is bi.BatchItemState.FAILED
    assert "not a path under this team's document storage" in bad.reason


def test_an_unreadable_usage_ledger_refuses_the_estimate_instead_of_zeroing_it(
        client, monkeypatch):
    """⛔ ROUND-4 REVIEW P2: an unreadable ledger used to read as "nothing spent".

    `get_capture_usage` never raises — it degrades to a zero view and NAMES the
    fault (`read_error`/`period_error`), whose contract says those must REFUSE
    while `absent` is a real zero. Reading `capture_tokens_total or 0` therefore
    UNDERSTATED the overage: the one outcome owner §4 forbids ("so the overage is
    never discovered on the bill"). A fault now refuses with a retryable 503
    rather than inventing a zero; `absent` still prices as a zero.
    """
    async def _with_allowance(org, resource, **kwargs):
        return {"max_extraction_tokens": 3_000_000}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _with_allowance)

    async def _fault(fn, **kwargs):
        return {"measured": False, "unmeasured_reason": "read_error",
                "capture_tokens_total": 0}

    monkeypatch.setattr(ha, "_cp_offload", _fault)
    items = [{"ref": f"/docs/{n}.md"} for n in range(100)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error_code"] == "BATCH_ESTIMATE_UNAVAILABLE"

    async def _absent(fn, **kwargs):
        return {"measured": False, "unmeasured_reason": "absent",
                "capture_tokens_total": 0}

    monkeypatch.setattr(ha, "_cp_offload", _absent)
    ok = client.post("/v1/batches", json={"items": items})
    assert ok.status_code == 402, (
        "an ABSENT ledger is a legitimate zero, not a fault — it must still be "
        f"priced and refused for acknowledgement, got {ok.status_code}")
    assert ok.json()["detail"]["estimate"]["tokens_already_used"] == 0


def test_the_acknowledgement_copy_does_not_invent_an_overage_it_cannot_price(
        client, monkeypatch):
    """⛔ ROUND-4 REVIEW P2: the 402 told the customer to confirm an overage the
    same payload reports as $0.00 (no tier publishes `max_extraction_tokens`).

    The owner's disclosure stands — the batch is still refused until
    acknowledged — but the sentence must say which situation it is: an unpriced
    allowance is not a $0.00 overage, and an instruction nobody can act on is how
    a spend surface loses its credibility.
    """
    async def _with_allowance(org, resource, **kwargs):
        return {}          # no published included amount, the real production shape

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _with_allowance)
    items = [{"ref": f"/docs/{n}.md"} for n in range(100)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail["estimate"]["included_tokens"] is None
    assert detail["estimate"]["overage_usd"] == 0.0
    assert "confirm the expected overage" not in detail["message"], (
        "the copy names an expected overage beside a $0.00 estimate")
    assert "not priced against your plan yet" in detail["message"]
    assert "acknowledge_overage" in detail["message"]


# ── round 2 blockers ───────────────────────────────────────────────────────
def test_a_failed_acceptance_leaves_NO_rows_for_a_resume_to_adopt(
        client, store, monkeypatch):
    """BLOCKING 2: a 503 that says "nothing was accepted" must be TRUE.

    The items are written before the batch row, so a graph timeout mid-loop used
    to leave them behind: `pending_batches()` listed them and `recover()` adopted
    them ("the items ARE the record of accepted work") — so documents the
    customer was told were refused got ingested and paid for, and the retry the
    503 invited ingested them a second time.
    """
    # ⛔ INJECT THE FAILURE AT THE BATCH ROW, NOT AT THE ITEMS (#14415 review
    # cycle 2, MEDIUM). The item set is written in ONE `UNWIND` statement now, so
    # patching `put_items` fails the FIRST write: no item row lands, and
    # `pending_batches() == []` below is true by construction. MEASURED: with that
    # seam, deleting `submit`'s `self._store.discard(org_id, bid)` left every test
    # green. Failing the SECOND write is also the real shape — items landed, the
    # ACK row did not — so the rollback is pinned where it does work.
    def _flaky(row):
        raise TimeoutError("the graph did not answer")

    # The ACK row is created through the CREATE-IF-ABSENT (round 17), so the
    # failure has to be injected there: patching `put_batch` would now inject into
    # a call the acceptance no longer makes, leaving the rollback untested.
    monkeypatch.setattr(store, "put_batch_if_absent", _flaky)

    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/docs/{n}.md"} for n in range(5)]})
    assert r.status_code == 503, r.text
    assert "nothing was accepted" in r.text

    assert store.pending_batches(ORG_ID) == [], (
        "the rejected batch's rows survived — the resume scan would adopt and "
        "drain documents the customer was told were not accepted")


def test_the_drain_charges_the_one_meter_when_an_item_reports_tokens(
        store, monkeypatch):
    """BLOCKING 1: a batch that spends must move `capture_extraction`."""
    from tortoise import metering

    charged: list[dict] = []
    monkeypatch.setattr(metering, "record_capture_usage",
                        lambda org_id, **kw: charged.append({"org": org_id, **kw}))
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())

    def _runner(sdk, corpus, org_id, *_a, **_k):
        return lambda item: bi.ItemOutcome(bi.BatchItemState.INDEXED,
                                           tokens_in=700, tokens_out=30)

    monkeypatch.setattr(ha, "_batch_item_runner", _runner)
    coord = bi.BatchCoordinator(store)
    batch, _ = coord.submit(ORG_ID, ["/d/a.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert charged == [{"org": ORG_ID, "calls": 0, "tokens_in": 700,
                        "tokens_out": 30}], (
        "an item that spent tokens did not reach the capture meter — the budget "
        "the owner mandated would be reported as unused forever")


def test_a_zero_token_item_makes_no_ledger_call(monkeypatch):
    """The current indexer spends nothing: a call would mint a phantom capture.

    `capture_calls` is the denominator that keeps a genuinely-free capture
    distinguishable from an unmeasured one (#3359), so a no-op item must not
    burn it.
    """
    from tortoise import metering

    called: list[dict] = []
    monkeypatch.setattr(metering, "record_capture_usage",
                        lambda org_id, **kw: called.append(kw))
    assert bi.record_item_spend(ORG_ID, tokens_in=0, tokens_out=0) == 0
    assert bi.record_item_spend("", tokens_in=500, tokens_out=0) == 0
    assert called == []


def test_a_metred_item_reports_the_sum_it_charged(monkeypatch):
    """The SUCCESS path returns the figure it charged.

    ⛔ A `NameError` on this return — `spent_in + spent_out` against parameters
    named `tokens_in`/`tokens_out` — is a drain that dies on its FIRST real
    spend. It is invisible to the tests around it because the caller that meters
    a spend wraps it in `except Exception`, so the ledger row it already wrote
    stands while the item is logged as failed.
    """
    from tortoise import metering

    seen: list[dict] = []
    monkeypatch.setattr(metering, "record_capture_usage",
                        lambda org_id, **kw: seen.append(kw))
    assert bi.record_item_spend(ORG_ID, tokens_in=7, tokens_out=3) == 10
    assert seen == [{"calls": 0, "tokens_in": 7, "tokens_out": 3}], (
        "a metered item did not reach the capture ledger with its own figures")


def test_a_drain_that_leaves_an_item_queued_is_put_back_on_the_retry_tick(
        store, monkeypatch):
    """BLOCKING 3: a retryable verdict must not strand the batch forever."""
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_batch_item_runner",
                        lambda *a, **k: (lambda item: bi.ItemOutcome(
                            bi.BatchItemState.QUEUED, reason="lock-held")))
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_BATCH_RETRY_THREAD", None)

    coord = bi.BatchCoordinator(store)
    batch, _ = coord.submit(ORG_ID, ["/d/a.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    rows = store.items(ORG_ID, batch.batch_id)
    assert rows[0].state is bi.BatchItemState.QUEUED, "retryable, so still work"
    assert [bid for _org, bid in ha._BATCH_RETRY] == [batch.batch_id], (
        "the drain left pending work and queued no re-sweep — the batch would "
        "sit `running` until the process restarted")
    assert store.get_batch(ORG_ID, batch.batch_id).state is bi.BatchState.RUNNING


def test_the_402_sentence_matches_the_numbers_beside_it(client):
    """NB9: with no configured allowance there IS no overage to confirm."""
    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/d/{n}.md"} for n in range(100)]})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    est = detail["estimate"]
    assert est["included_tokens"] is None
    assert est["overage_usd"] == 0.0
    assert "expected spend" in detail["message"], detail["message"]
    assert "expected overage" not in detail["message"]
    assert "usage_measured" in est, (
        "the receipt must say whether the spend figure beside it is measured")


def test_a_published_allowance_that_COVERS_the_batch_is_not_called_an_overage(
        client, monkeypatch):
    """⛔ RECUT REVIEW P2: `included_tokens is not None` is not the same as
    "the estimate exceeds it".

    `acknowledgement_required` fires on the ESTIMATE alone (>= the 3M floor),
    while `overage_tokens` is `max(0, estimate - headroom)`. So the moment a
    tier publishes `max_extraction_tokens` with headroom over the estimate, the
    refusal told the customer to confirm "about 0 tokens (about $0.00)" — the
    same unactionable instruction round 4 removed, reintroduced through the
    sibling branch it did not add.

    47 items x 64,799 = 3,045,553 tokens: over the 3M acknowledgement floor, and
    fully inside a 10M allowance, so the overage is exactly ZERO. This test FAILS
    on the pre-fix code, which printed "Expected overage: about 0 tokens".
    """
    async def _with_allowance(org, resource, **kwargs):
        return {"max_extraction_tokens": 10_000_000}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _with_allowance)
    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/docs/{n}.md"} for n in range(47)]})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    est = detail["estimate"]
    # The premise of the test, asserted rather than assumed: a published
    # allowance with zero overage is the state the fix exists for.
    assert est["included_tokens"] == 10_000_000, est
    assert est["estimated_tokens"] >= 3_000_000, est
    assert est["overage_tokens"] == 0, est
    assert est["overage_usd"] == 0.0, est
    assert "about 0 tokens" not in detail["message"], (
        "the copy names a zero overage the payload reports as $0.00: "
        f"{detail['message']}")
    assert "$0.00" not in detail["message"], detail["message"]
    assert "no overage is expected" in detail["message"], detail["message"]
    # The refusal itself is unchanged: owner §4 still requires the ack.
    assert "acknowledge_overage" in detail["message"]


def test_the_money_arm_of_the_402_never_prints_a_false_zero(client,
                                                           monkeypatch):
    """⛔ RECUT REVIEW P2: the arm that prints MONEY is the only untested one.

    The overage is priced at $1.50/1M, so any overage below ~3,333 tokens rounds
    to `$0.00` — and the two neighbouring arms exist precisely because an exact
    zero beside a real figure is an instruction nobody can act on. It also said
    `about 1 tokens`, and a generated sentence with a broken plural is how a
    customer learns it was never read.

    Both ends are measured here, because the low end is the one the branch above
    could not reach: an overage of 500 tokens must read `under $0.01`, and an
    overage of one token must read `1 token`, not `1 tokens`.
    """
    from tortoise import metering

    monkeypatch.setattr(metering, "get_capture_usage",
                        lambda org_id, **kw: {"measured": True,
                                        "capture_tokens_total": 0})

    async def _allowance(tokens):
        async def _inner(org, resource, **kwargs):
            return {"max_extraction_tokens": tokens}
        return _inner

    import asyncio

    # ── low end: 3,045,553 estimated against a 3,045,053 allowance = 500 over.
    monkeypatch.setattr(ha, "_carry_allowances_off_loop",
                        asyncio.run(_allowance(3_045_053)))
    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/d/{n}.md"} for n in range(47)]})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail["estimate"]["overage_tokens"] == 500, detail["estimate"]
    assert "$0.00" not in detail["message"], (
        f"a real 500-token overage was priced as an exact zero: "
        f"{detail['message']}")
    assert "under $0.01" in detail["message"], detail["message"]
    assert "about 500 tokens" in detail["message"], detail["message"]

    # ── singular: 3,045,553 against 3,045,552 = exactly one token over.
    monkeypatch.setattr(ha, "_carry_allowances_off_loop",
                        asyncio.run(_allowance(3_045_552)))
    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/d/{n}.md"} for n in range(47)]})
    assert r.status_code == 402, r.text
    msg = r.json()["detail"]["message"]
    assert "about 1 token " in msg, msg
    assert "1 tokens" not in msg, f"the copy pluralised a count of one: {msg}"

    # ── the arm's high end still states the real money.
    monkeypatch.setattr(metering, "get_capture_usage",
                        lambda org_id, **kw: {"measured": True,
                                        "capture_tokens_total": 2_900_000})
    monkeypatch.setattr(ha, "_carry_allowances_off_loop",
                        asyncio.run(_allowance(3_000_000)))
    r = client.post("/v1/batches",
                    json={"items": [{"ref": f"/d/{n}.md"} for n in range(100)]})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    est = detail["estimate"]
    assert est["overage_tokens"] == 6_379_900, est
    assert "about 6,379,900 tokens" in detail["message"], detail["message"]
    assert "about $9.57" in detail["message"], detail["message"]


def test_a_refused_usage_read_does_not_refuse_the_batch(client, monkeypatch):
    """⛔ ROUND-13 REVIEW P2: a registry read must not borrow the SIGN-IN 503.

    The usage read went through `_cp_offload` with its defaults — FAIL-CLOSED
    **and** on the `"auth"` pool. A bound miss, a saturated pool or
    `_ContextNotReproduced` raises `control_plane_unavailable`, copy "Sign-in is
    temporarily unavailable", and `create_batch`'s `except HTTPException: raise`
    (written for the estimate's own 503) re-raised it: a metering blip refused a
    legitimate POST on the strength of a message about SIGN-IN, even when no
    `max_extraction_tokens` is published and the spend figure cannot change the
    answer. It also spent sign-in capacity on a registry read, which #3718's
    contract forbids. `_graph_offload` is the documented lane; its refusal is
    caught and becomes the UNKNOWN the two-case policy already weighs.
    """
    from tortoise import hosted_api as ha

    real = ha._graph_offload
    seen: list[str] = []

    async def _refuse(fn, *, op, **kw):
        seen.append(op)
        if op == "batch_usage":
            raise ha._graph_unavailable()
        return await real(fn, op=op, **kw)

    monkeypatch.setattr(ha, "_graph_offload", _refuse)

    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert "batch_usage" in seen, (
        "the usage read is not going through the graph lane at all")
    assert r.status_code == 201, (
        "a refused metering read refused the whole batch, in the sign-in copy: "
        f"{r.status_code} {r.text[:200]}")
    assert r.json()["estimate"]["usage_measured"] is False, r.json()["estimate"]


def test_an_unmeasured_usage_read_is_reported_not_read_as_zero(client,
                                                              monkeypatch):
    """NB3: `get_capture_usage` never raises — a fault is a ZERO view.

    Reading that zero as "this team has spent nothing" under-reports the spend in
    the exact figure the owner mandated, so the receipt carries the flag.
    """
    from tortoise import metering

    monkeypatch.setattr(metering, "get_capture_usage",
                        lambda org_id, **kw: {"measured": False, "capture_tokens_total": 0,
                                        "unmeasured_reason": "read_error"})
    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert r.status_code == 201, r.text
    assert r.json()["estimate"]["usage_measured"] is False


# ── the two interval knobs are FLOORED, not silently clamped (#14415 CI) ───
def test_a_non_positive_batch_interval_falls_back_to_its_default():
    """⛔ `TORTOISE_BATCH_RETRY_S=0` used to reach `time.sleep(0)` verbatim.

    A 0 s interval does not tighten the retire thread, it SPINS it (a full
    drain per loop, no wait), and `-1` never arrived at all because
    `_int_env`'s `isdigit()` gate returned the default. The local `max(5, ...)`
    / `max(30, ...)` clamps then substituted a value the operator never chose,
    silently — the fail-open shape `_window_env` exists to remove, which is why
    `tests/test_abuse.py::TestWindowFloor::test_no_window_is_read_with_int_env`
    scans every `_S`-suffixed knob for it.

    That scan is a STATIC one (it grades the call shape); this observes the
    READ. Both constants are bound at IMPORT time, so it runs in a fresh
    interpreter: re-importing a 53k-line module in-process would re-create its
    executors. Mutant evidence (measured on this tree): restoring `_int_env` at
    either site observes `5 30` — the clamp — and reds this pin.
    """
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-c",
         "from tortoise import hosted_api as ha;"
         "print(ha._BATCH_RETRY_INTERVAL_S, ha._BATCH_RESCAN_S)"],
        env={**os.environ, "TORTOISE_BATCH_RETRY_S": "0",
             "TORTOISE_BATCH_RESCAN_S": "0"},
        capture_output=True, text=True, timeout=300, check=False)
    assert out.returncode == 0, out.stderr[-2000:]
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    assert lines and lines[-1].split() == ["60", "900"], (
        "a non-positive interval must fall back to its DEFAULT, not to a "
        f"silent clamp; got {lines!r}")


# ── #14415 review round 5: the reclaim window's two holes, pinned ─────────
def test_a_restart_defers_a_fresh_claim_instead_of_discarding_it(store,
                                                                monkeypatch):
    """⛔ ROUND-5 BLOCKING 1: a fresh claim deferred is fine; DISCARDED is not.

    The staleness window's premise is "a young claim may belong to a live peer".
    Applying it by SKIPPING the whole batch threw the decision away: an item in
    flight when the process died is SECONDS old at the restart that recovers it —
    the ordinary redeploy — so the batch must still be REPORTED (and revisited),
    or the claim is stranded until the window expires with nothing looking again.
    """
    monkeypatch.setattr(ha, "_BATCH_SCAN", {})
    monkeypatch.setattr(ha, "_BATCH_RESCAN_S", 0)
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    submitted: list[str] = []
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda fn, *a, **k: submitted.append(a[1]) or True),
    })())
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)

    resumed = ha._recover_org_batches({"org_id": ORG_ID})

    assert resumed == [batch.batch_id], (
        "a batch holding only a FRESH claim must still be resolved, or the claim "
        "is stranded for ever")
    assert batch.batch_id in submitted, (
        "the batch must be handed to a worker, which re-checks the window per "
        "ITEM and leaves the fresh claim alone")
    assert store.get_item(ORG_ID, batch.batch_id,
                          items[0].item_id).state is bi.BatchItemState.EXTRACTING, (
        "the fresh claim itself must NOT be requeued — a peer may hold it")

    # …and once the claim is genuinely OLD it is requeued: the window is AGED,
    # not switched off (see `_age_claim`).
    _age_claim(store, ORG_ID, batch.batch_id, items[0].item_id)
    assert bi.BatchCoordinator(store).recover(ORG_ID) == [batch.batch_id]
    assert store.get_item(ORG_ID, batch.batch_id,
                          items[0].item_id).state is bi.BatchItemState.QUEUED


# ── round 4: ONE liveness rule, a re-scan, a rotating window, one charge ───
def test_a_fresh_claim_is_never_re_claimed_by_the_drain(store, monkeypatch):
    """⛔ BLOCKING 3: `recover()`'s care is worthless if the DRAIN ignores it.

    A drain iterates every non-terminal item of a batch, so after `recover()`
    correctly declined to touch a peer's fresh `extracting` row, the very next
    drain re-claimed it — a second extraction of a document another process was
    inside, whose outcome then landed as an illegal edge on top. The rule now
    lives in the CLAIM ARM, which every claim goes through.
    """
    calls: list[str] = []
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(ha, "_batch_item_runner",
                        lambda *a, **k: (lambda i: calls.append(i.item_id)
                                         or bi.ItemOutcome(
                                             bi.BatchItemState.INDEXED,
                                             tokens_in=1000)))

    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/peer.md", "/d/ours.md"])
    # A peer is INSIDE the first item right now; the second is ours to work.
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)

    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)

    assert calls == [items[1].item_id], (
        f"the drain re-claimed a live claim: {calls}")
    peer = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)
    assert peer.state is bi.BatchItemState.EXTRACTING
    assert peer.attempts == 1, "a live claim must not be re-counted as an attempt"


def test_a_claim_the_row_has_moved_past_is_not_run(store, monkeypatch):
    """⛔ BLOCKING 3, second half: the CAS verdict must be BINDING.

    `advance` refuses to write over a newer state, but its return value was
    ignored, so a row that moved between the read and the claim write was still
    handed to the runner — a second extraction of a completed document.
    """
    calls: list[str] = []
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    stale = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)

    # The row settles between `run_item`'s read and its claim write. The seam is
    # `_advance_landed` — the claim calls it DIRECTLY (it needs the `landed`
    # flag), so patching `advance` no longer intercepts the claim and the test
    # would pass while proving nothing.
    real_advance = coord._advance_landed

    def _advance(org_id, item, new_state, **kw):
        if new_state is bi.BatchItemState.EXTRACTING and not calls:
            # A peer settles the row through its OWN copy, so the row in the
            # store moves while the caller still holds `queued`.
            peer = store.get_item(org_id, item.batch_id, item.item_id)
            other = bi.BatchCoordinator(store)
            other.advance(org_id, peer, bi.BatchItemState.EXTRACTING,
                          attempt=True)
            other.advance(org_id, peer, bi.BatchItemState.INDEXED)
        return real_advance(org_id, item, new_state, **kw)

    monkeypatch.setattr(coord, "_advance_landed", _advance)
    out = coord.run_item(ORG_ID, stale,
                         lambda i: calls.append(i.item_id) or bi.ItemOutcome(
                             bi.BatchItemState.INDEXED, tokens_in=500))

    assert calls == [], "the runner ran on a row that had already settled"
    assert out.state is bi.BatchItemState.INDEXED
    assert out.charge_in == 0, "nothing landed here, so nothing may be charged"


def test_a_retried_item_is_charged_ONCE(store, monkeypatch):
    """⛔ BLOCKING 4: the meter must sum what was SPENT, not what the row says.

    Pass 1 returns a retryable verdict carrying 100 tokens (the row records
    them); the retry tick drives pass 2, which lands `indexed` with 100. Charging
    the row on each pass billed 200 for one 100-token spend, while the status
    surface reported 100 — the bill and the receipt disagreeing about the same
    document.
    """
    charged: list[int] = []
    monkeypatch.setattr(bi, "record_item_spend",
                        lambda org_id, *, tokens_in=0, tokens_out=0:
                        charged.append(tokens_in + tokens_out) or tokens_in)
    monkeypatch.setattr(ha, "_batch_store_for", lambda org: store)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda org: object())
    monkeypatch.setattr(ha, "_BATCH_RETRY", [])
    monkeypatch.setattr(bi, "BATCH_RECLAIM_AFTER_S", 0.0)

    verdicts = [bi.ItemOutcome(bi.BatchItemState.QUEUED, reason="lock-held",
                               tokens_in=100),
                bi.ItemOutcome(bi.BatchItemState.INDEXED, tokens_in=100)]
    monkeypatch.setattr(ha, "_batch_item_runner", lambda *a, **k: (
        lambda i: verdicts.pop(0)))

    coord = bi.BatchCoordinator(store)
    batch, _ = coord.submit(ORG_ID, ["/d/a.md"])
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)   # pass 1 → queued
    ha._drain_batch({"org_id": ORG_ID}, batch.batch_id)   # pass 2 → indexed

    assert charged == [100, 100], (
        "each runner call's own spend is charged exactly once — the row's "
        f"cumulative figure must not be re-charged: {charged}")


def test_an_item_that_names_a_url_is_refused_at_acceptance(client):
    """⛔ ROUND-5 REVIEW P2: the URL refusal was a claim with no code.

    The docstring promised a fetch, then promised a refusal; neither existed.
    `ref` was copied verbatim into `submit`, so `https://…` became a relative path
    under the org root — ACCEPTED with 201, then dead inside the indexer with a
    storage message the customer could not act on. A refusal has to be an HTTP
    answer at acceptance, and it must name the reason.
    """
    r = client.post("/v1/batches",
                    json={"items": [{"ref": "https://evil.example/x.md"}]})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "BATCH_REF_URL_NOT_SUPPORTED"
    assert detail["refs"] == ["https://evil.example/x.md"]
    assert "does not fetch URLs" in detail["message"]
    assert "nothing was charged" in detail["message"]

    # A relative PATH is still accepted — the refusal is about the scheme, not
    # about "looks unusual".
    ok = client.post("/v1/batches", json={"items": [{"ref": "contracts/a.md"}]})
    assert ok.status_code == 201, ok.text


def test_a_settle_racing_a_cancel_never_overwrites_the_cancellation(store,
                                                                   monkeypatch):
    """⛔ ROUND-5 REVIEW P2: the BATCH row had no compare-and-set.

    `settle()` reads the batch, derives a state from the items, then writes — so a
    `cancel()` landing in that window was overwritten by `partial`, which is
    TERMINAL: `pending_batches()` no longer selected the row, so nothing ever
    repaired it and the customer's `cancelled_at`/`cancel_reason` were erased on a
    billing-visible surface, permanently.
    """
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/done.md", "/todo.md"])
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    coord.advance(ORG_ID, items[0], bi.BatchItemState.INDEXED, tokens_in=10)

    real_items = store.items
    state = {"cancel": True}

    def items_then_cancel(org_id, batch_id):
        rows = real_items(org_id, batch_id)
        if state["cancel"]:
            state["cancel"] = False
            # The customer cancels EXACTLY between settle's row read and its
            # derived write — the window the row-level CAS closes.
            bi.BatchCoordinator(store).cancel(org_id, batch_id,
                                              reason="cancelled by the customer")
            return real_items(org_id, batch_id)
        return rows

    monkeypatch.setattr(store, "items", items_then_cancel)
    settled = coord.settle(ORG_ID, batch.batch_id)
    monkeypatch.undo()

    row = store.get_batch(ORG_ID, batch.batch_id)
    assert row.state is bi.BatchState.CANCELLED, (
        "a derived terminal state overwrote a customer cancel — the batch now "
        f"reads {row.state} with cancelled_at={row.cancelled_at!r}")
    assert row.cancelled_at, "the cancellation timestamp was erased"
    assert settled.state is bi.BatchState.CANCELLED


def test_the_413_detail_names_the_configured_cap_not_the_default(monkeypatch):
    """⛔ ROUND-5 REVIEW P3: the refusal lied about the number it enforced.

    The cap is env-overridable, but the detail was a static "(4 MiB)" — so an org
    running a 1 MiB cap was told its 2 MiB body exceeded 4 MiB, and an 8 MiB cap
    was understated. The message must name the RESOLVED bound.
    """
    from tortoise import batch_ingest as bi_mod

    assert "4 MiB" in bi_mod.inline_413_detail(4 * 1024 * 1024)
    assert "1 MiB" in bi_mod.inline_413_detail(1024 * 1024)
    assert "8 MiB" in bi_mod.inline_413_detail(8 * 1024 * 1024)
    assert "1024 bytes" in bi_mod.inline_413_detail(1024)

    # ⛔ READ THE REGISTERED ENTRY, NOT THE HELPER (#14415 review round 5, P3).
    # Asserting `_batch_cap_bytes()` re-computes the value the middleware was
    # supposed to have used: a middleware still registered with the STATIC
    # constant — the exact regression the env-aware fix exists to prevent —
    # leaves that assertion green.
    registered = None
    for mw in ha.app.user_middleware:
        caps = getattr(mw, "kwargs", {}).get("path_caps") or {}
        if "/v1/batches" in caps:
            registered = caps["/v1/batches"]
            break
    assert registered is not None, "no body-cap entry for /v1/batches"
    cap, detail = registered
    assert cap == bi.BATCH_MAX_INLINE_BYTES, (
        "the registered cap must be the shipped constant at import time")
    assert "4 MiB" in detail, detail

    # ⛔ THE HALF ABOVE CANNOT FAIL ON ITS OWN (#14415 review round 17, P3). The
    # middleware stack is built at IMPORT, so with the env var unset both sides of
    # that equality are 4 MiB whether the registration consults `_batch_cap_bytes()`
    # or the static constant — MEASURED: replacing both calls with
    # `_batch_ingest.BATCH_MAX_INLINE_BYTES` left the whole suite green, i.e. the
    # env override could have become the silent no-op round 4 killed.
    #
    # So the env override is proved where it can actually be observed: a FRESH
    # INTERPRETER with the variable set, which is the only configuration a deployed
    # process ever sees. The registration is read back from `app.user_middleware`.
    import subprocess
    import sys as _sys

    probe = (
        "import tortoise.hosted_api as h\n"
        "caps = {}\n"
        "for mw in h.app.user_middleware:\n"
        "    caps.update(getattr(mw, 'kwargs', {}).get('path_caps') or {})\n"
        "cap, detail = caps['/v1/batches']\n"
        "print(cap)\n"
        "print(detail)\n"
    )
    env = dict(os.environ, TORTOISE_BATCH_MAX_INLINE_BYTES=str(1024 * 1024))
    env.pop("TORTOISE_DB_URI", None)
    out = subprocess.run([_sys.executable, "-c", probe], capture_output=True,
                         text=True, env=env, cwd=str(Path(__file__).resolve().parent.parent))
    assert out.returncode == 0, out.stderr[-400:]
    env_cap, env_detail = out.stdout.splitlines()[:2]
    assert int(env_cap) == 1024 * 1024, (
        "TORTOISE_BATCH_MAX_INLINE_BYTES did not reach the registered body cap "
        f"({env_cap}) — the env override is a silent no-op")
    assert "1 MiB" in env_detail, (
        f"the 413 copy still names the default: {env_detail!r}")


def test_the_acceptance_copy_says_one_hour_not_1_hours(client):
    """⛔ ROUND-5 REVIEW P3: the string a single-document customer actually gets."""
    body = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]}).json()
    message = body.get("message") or body.get("copy") or ""
    assert "in 1 hour," in message, body
    assert "1 hours" not in message, body

def test_recovery_reaches_batches_past_the_per_call_window(client, store,
                                                           monkeypatch):
    """⛔ BLOCKING 2: a bounded PREFIX strands every batch past the bound.

    `pending_batches()` order is stable, so `[:50]` re-scanned the same 50 for
    ever while 51+ were never reached by any scan — non-terminal for life.
    """
    monkeypatch.setattr(ha, "_BATCH_SCAN", {})
    monkeypatch.setattr(ha, "_BATCH_RESCAN_S", 0)
    monkeypatch.setattr(ha, "_BATCH_RECOVER_LIMIT", 5)
    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(lambda fn, *a, **k: True),
    })())
    coord = bi.BatchCoordinator(store)
    ids = [coord.submit(ORG_ID, [f"/d/{n}.md"])[0].batch_id for n in range(12)]

    seen: set[str] = set()
    for _ in range(6):
        seen.update(ha._recover_org_batches({"org_id": ORG_ID}))

    assert set(ids) <= seen, (
        f"{sorted(set(ids) - seen)} of {len(ids)} batches were never reached by "
        "any scan — the window must rotate, not repeat its prefix")


def test_a_peer_settling_the_same_state_is_not_charged_by_this_pass(store,
                                                                   monkeypatch):
    """⛔ ROUND-5 REVIEW P2/HIGH: "landed" cannot be inferred from the row.

    The peer's first cut tested `landed.state is outcome.state` — a PEER's write
    to the SAME state satisfies that too, so a settlement this process did not
    make was still charged. The landing flag is explicit (`_advance_landed`).

    ⛔ AND THE PEER MUST WIN THE *SETTLE*, NOT THE CLAIM (#14415 review round 9,
    MEDIUM). The first version of this test wrote the peer row on EVERY advance,
    so the CLAIM lost and `run_item` returned before the runner ever ran
    (`runner calls: 0`) — the assertions then held because nothing was spent, and
    the test stayed green with the `landed` flag and the `_bill` path deleted.
    This version lets the claim succeed and only steals the settlement, which is
    the interleaving the finding is about; it also asserts the set did not come
    back empty, so the vacuous shape cannot return.
    """
    charged: list[int] = []
    monkeypatch.setattr(bi, "record_item_spend",
                        lambda org_id, *, tokens_in=0, tokens_out=0:
                        charged.append(tokens_in + tokens_out) or 0)
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    # ⛔ NOT pre-claimed: `run_item` leaves a FRESH claim alone (the one liveness
    # rule), so pre-claiming here would make the runner never run and the test
    # vacuous again. The claim is this call's to win; only the settle is stolen.
    real_advance = coord._advance_landed
    calls: list[str] = []

    def losing_advance(org_id, item, new_state, **kw):
        calls.append(str(new_state))
        if new_state is bi.BatchItemState.EXTRACTING:
            return real_advance(org_id, item, new_state, **kw)  # the claim wins
        # A PEER settles it to the SAME state the runner is about to write…
        store.put_item(org_id, bi.BatchItem(
            batch_id=item.batch_id, item_id=item.item_id, ref=item.ref,
            state=new_state, tokens_in=0, tokens_out=0,
            attempts=item.attempts, updated_at=item.updated_at))
        # …so this pass's compare loses while the row looks exactly as intended.
        return real_advance(org_id, item, new_state, **kw)

    monkeypatch.setattr(coord, "_advance_landed", losing_advance)
    out = coord.run_item(
        ORG_ID, store.get_item(ORG_ID, batch.batch_id, items[0].item_id),
        lambda i: bi.ItemOutcome(bi.BatchItemState.INDEXED, tokens_in=700))
    assert str(bi.BatchItemState.INDEXED) in calls, (
        "the runner's settlement never reached the store — the peer stole the "
        f"CLAIM instead of the settle ({calls}), so this test proves nothing")
    # The row moved on, so the outcome could not be applied — but the tokens are
    # a real spend of THIS call, so the row total and the charge mark both carry
    # them (round 8's rule) and `_bill` is the arm that does it. The METER call is
    # the drain's (it reads `charge_in/charge_out`), so assert the mark here and
    # bill it the way `_drain_batch` does.
    assert out.state is bi.BatchItemState.INDEXED
    assert (out.charge_in, out.charge_out) == (700, 0), (
        "this pass lost the settle, so it must mark exactly its own spend for "
        f"the meter — got {(out.charge_in, out.charge_out)}")
    # ⛔ AND THE ROW CARRIES IT TOO (#14415 review round 10, MEDIUM). Without this
    # line the suite stays green when `if landed:` is replaced by the state
    # inference the test's own docstring refutes: measured under that mutation the
    # row reads 0/0 while the meter bills 700 — the round-8 bill/receipt
    # disagreement, restored and unnoticed.
    row = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)
    assert row.tokens_in + row.tokens_out == 700, (
        f"the row reports {row.tokens_in + row.tokens_out} while the meter bills "
        "700 — receipt and bill disagree")
    if out.charge_in or out.charge_out:
        bi.record_item_spend(ORG_ID, tokens_in=out.charge_in,
                            tokens_out=out.charge_out)
    assert charged == [700], (
        f"the spend was not billed exactly once: {charged}")


def test_a_status_poll_cannot_erase_a_cancellation(store, monkeypatch):
    """⛔ ROUND-5 REVIEW P1: `recover()`'s resume write had no compare-and-set.

    `_resume_batch` reads the batch row, then the items, then wrote `resuming` —
    so a `cancel()` landing in that gap was erased WITH its `cancelled_at`, and
    `settle()`'s own compare could then no longer save it (RESUMING is in that
    compare's expected set), so the derived `partial`/`completed` landed and
    `pending_batches()` stopped selecting the row: the cancellation was gone for
    good, and the cancelled document could be re-driven and billed.

    ⛔ THE CANCEL MUST FIRE AT THE BATCH-ROW WRITE (#14415 review round 5, P2).
    The first cut fired it inside `items()`, which left every item TERMINAL — so
    `_resume_batch` skipped the `resuming` write entirely and the assertions held
    over code that never ran (reverting the CAS left the test green). Item 2 is
    still `queued` here, so the resume write IS attempted and the cancel lands
    first.
    """
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/a.md", "/b.md"])
    # ⛔ A DEAD CLAIM, because the `resuming` write now requires the scan to have
    # MOVED a row (round 13, LOW): a batch whose items are merely `queued` is
    # reported, never relabelled, so an interleaving fired at the batch-row write
    # needs a real requeue first. Item 2 stays `queued`, so `cancel()` still has
    # something to stop and lands its own write.
    coord.advance(ORG_ID, items[0], bi.BatchItemState.EXTRACTING, attempt=True)
    dead = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)
    dead.updated_at = "2000-01-01T00:00:00+00:00"
    store.put_item(ORG_ID, dead)

    attempted: list[str] = []
    real_cas = store.put_batch_if_state
    fired = {"cancel": False}

    def polling_batch_cas(row, expected):
        attempted.append(str(row.state))
        if not fired["cancel"]:
            fired["cancel"] = True
            bi.BatchCoordinator(store).cancel(
                row.org_id, row.batch_id, reason="cancelled by the customer")
        return real_cas(row, expected)

    monkeypatch.setattr(store, "put_batch_if_state", polling_batch_cas)
    coord.recover(ORG_ID)
    monkeypatch.undo()

    assert fired["cancel"], "the interleaving never fired — the test proves nothing"
    row = store.get_batch(ORG_ID, batch.batch_id)
    assert row.state is bi.BatchState.CANCELLED, (
        f"a status poll's resume write erased the cancel — row reads {row.state}")
    assert row.cancelled_at, "the cancellation timestamp was erased"


def test_the_retry_tick_cannot_drop_a_handoff_that_re_enqueued(monkeypatch):
    """⛔ ROUND-5 REVIEW P3: the tick's remove ran AFTER the work it triggered.

    `_batch_retry_once` submitted first and removed afterwards. `submit` enqueues
    before returning, so a worker entering `_drain_batch` takes the
    "already draining" arm — which re-appends the entry BECAUSE the tick is about
    to remove it — and the tick then removed that re-append. Measured: the batch
    sat `queued` with `_BATCH_RETRY == []` until the throttled tenant re-scan
    (900 s). The entry is now taken out first and only put back when the hand-off
    was refused.
    """
    monkeypatch.setattr(ha, "_BATCH_RETRY", [(ORG_ID, "batch_x")])

    def synchronously_draining(fn, org, batch_id):
        # Exactly the ordering a real pool permits: the work runs before submit
        # returns, and while it runs it re-enqueues itself.
        ha._batch_retry_enqueue(org, batch_id)
        return True

    monkeypatch.setattr(ha, "_BATCH_WORKER", type("W", (), {
        "ceiling": 2,
        "submit": staticmethod(synchronously_draining),
    })())
    assert ha._batch_retry_once() == 1
    assert [bid for _org, bid in ha._BATCH_RETRY] == ["batch_x"], (
        "the tick dropped the re-enqueue its own hand-off caused — the batch "
        f"waits out the re-scan: {ha._BATCH_RETRY}")


def test_two_stale_passes_both_accumulate_their_spend(store):
    """⛔ ROUND-5 REVIEW P3: `_bill`'s accumulation must be additive in the STORE.

    `_bill` writes tokens with NO state change, so the state compare that
    serialises `advance` does not serialise it: two replicas whose settles both
    lost their compare each hold a STALE copy of the row. A read-modify-write —
    `item.tokens_in = row.tokens_in + d`, then `put_item` — makes each compute
    `0 + 700` and write 700, so 1 400 spent is recorded as 700 and `tokens_spent`
    sits below the ledger (the bill/receipt disagreement round 8 closed). The
    addition happens where the row lives, so both increments apply.
    """
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    stale_a = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)
    stale_b = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)

    coord._bill(ORG_ID, stale_a, 700, 0)
    coord._bill(ORG_ID, stale_b, 700, 0)

    row = store.get_item(ORG_ID, batch.batch_id, items[0].item_id)
    assert row.tokens_in == 1400, (
        "a lost accumulation: 1 400 tokens were spent and the row records "
        f"{row.tokens_in} — the receipt under-reports the bill")


def test_a_failed_hand_off_still_answers_accepted(client, monkeypatch):
    """⛔ ROUND-6 REVIEW P2: the hand-off is not part of "nothing was accepted".

    The rows are durable and `submit()` has returned by the time work is
    dispatched, so a raise from there (starting the retry thread under thread
    pressure) answered 500 for a batch that WAS accepted — and the customer's
    retry ingested every item twice, the duplicate-ingestion class `submit()`'s
    rollback exists to prevent and cannot help with. The ACK must stand: the
    items are `queued` and both the recovery scan and the retry tick select them.
    """
    def boom(org, batch_id):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(ha, "_submit_or_defer", boom)
    r = client.post("/v1/batches", json={"items": [{"ref": "/a.md"}]})
    assert r.status_code == 201, (
        f"an accepted batch was reported as failed: {r.status_code} {r.text}")
    body = r.json()
    assert body["batch_id"]
    row = client.get(body["status_url"]).json()
    assert row["items"][0]["status"] == "queued", (
        "the item must still be queued for the recovery scan to find")


def test_a_body_of_urls_is_refused_before_the_acknowledgement_gate(client):
    """⛔ ROUND-6 REVIEW P3: validation order decides which refusal the customer sees.

    The URL refusal ran AFTER the 402 acknowledgement gate, so a 47-item body of
    URLs — large enough to require an acknowledgement — was refused with "re-send
    with acknowledge_overage=true to confirm the expected spend", beside an
    estimate for a batch that cannot be accepted. The re-send then 422s. A
    request that cannot be accepted is refused for THAT reason first, and no
    acknowledgement is collected for work that will never run.
    """
    items = [{"ref": f"https://example.test/{i}.md"} for i in range(60)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 422, (
        f"a URL body must be refused for being a URL body: {r.status_code} "
        f"{r.text[:200]}")
    assert r.json()["detail"]["error_code"] == "BATCH_REF_URL_NOT_SUPPORTED"


def test_a_vanished_item_row_is_not_resurrected_by_a_settlement(store):
    """⛔ ROUND-6 REVIEW P2: a MERGE recreates the row it failed to match.

    `_advance_landed`'s "no row" arm fell back to `put_item` — a `MERGE` — and
    reported `landed=True`. The premise was false: `submit()` writes the item rows
    BEFORE the batch row, so a mid-loop acceptance failure leaves orphan rows, a
    concurrent recovery scan adopts and drains them, and the acceptance rollback
    deletes them under the drain. The MERGE then recreated an item belonging to a
    batch the customer was told was NOT accepted, the drain reported a settlement,
    and the spend was metered against it. A vanished row is a lost compare.
    """
    coord = bi.BatchCoordinator(store)
    batch, items = coord.submit(ORG_ID, ["/d/a.md"])
    row = items[0]
    # The rollback's `discard()`: the row is gone, the drain still holds a copy.
    store.discard(ORG_ID, batch.batch_id)

    _settled, landed = coord._advance_landed(
        ORG_ID, row, bi.BatchItemState.EXTRACTING, attempt=True)

    assert landed is False, "a write that landed on no row must not report landed"
    assert store.get_item(ORG_ID, batch.batch_id, row.item_id) is None, (
        "the settlement MERGE-recreated a row whose batch was discarded")


def test_a_text_item_may_name_a_url_as_its_identity(client, monkeypatch):
    """⛔ ROUND-8 REVIEW P2: the URL refusal must not refuse a TEXT upload.

    For a text item `ref` is only the item's identity as the customer knows it
    ("echoed back verbatim"), and it is never resolved as a path: the runner uses
    `item.staged_path or item.ref`, and a text item always has a staged path. So
    `{"ref": "https://acme.example/contract.pdf", "text": "…"}` — the natural way
    to upload a document and name its source — was refused 422 by a message whose
    own remedy is "a path … **or carry its text**", which the request does.

    ⛔ The staging root is stubbed, because WITHOUT one the handler answers 503
    before the URL check and this test would pass over code it never reached —
    measured: the first cut asserted only `!= 422` and stayed GREEN under the
    mutation that restores the unconditional refusal.
    """
    monkeypatch.setattr(ha, "_batch_org_root",
                        lambda org_id, create=False: "/tmp/batch-org-root")

    def _stage(org_id, ref, text, batch_id):  # pragma: no cover - seam shape
        return f"/tmp/batch-org-root/_batches/{batch_id}/{ref}"

    with contextlib.suppress(AttributeError):
        monkeypatch.setattr(ha, "_stage_inline_text", _stage, raising=False)

    r = client.post("/v1/batches", json={"items": [
        {"ref": "https://acme.example/contract.pdf", "text": "hello"}]})
    assert r.status_code != 422, (
        "a text item that names its source as a URL was refused as a URL item: "
        f"{r.status_code} {r.text[:200]}")


def test_a_path_item_that_names_a_url_is_still_refused(client):
    """The refusal the previous test must not weaken: NO text, so the ref IS a path."""
    r = client.post("/v1/batches", json={"items": [
        {"ref": "https://acme.example/contract.pdf"}]})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "BATCH_REF_URL_NOT_SUPPORTED"


def test_a_configured_but_unwritable_root_is_refused_before_the_ack_gate(
        client, monkeypatch, tmp_path):
    """⛔ ROUND-17 REVIEW P2: a mkdir proves nothing when the root already exists.

    `_batch_org_root(create=True)` is a NO-OP for an existing root, so on a
    read-only volume / a root whose owner changed / a full disk / an exhausted
    quota it returned a path happily while `stage_text` could not write a byte.
    A ≥47-item inline body was then answered `402 BATCH_ACKNOWLEDGEMENT_REQUIRED`
    ("re-send with acknowledge_overage=true"), and the acknowledged re-send died in
    staging with a 503 — an acknowledgement collected for work that can never run,
    which is precisely what moving this check in front of the gate exists to
    prevent. The earlier cut of this pin could not see it: its fake returned the
    same writable path for `create=False` and `create=True`.

    This drives the REAL resolution against a root made genuinely unwritable (the
    probe write raises `OSError`, which is what a read-only mount or a full disk
    does), and asserts the refusal happens with NO acknowledgement collected.
    """
    base = tmp_path / "ingest"
    (base / ORG_ID).mkdir(parents=True)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))

    real = ha.os.makedirs

    def _deny(path, *a, **kw):
        # The ROOT exists (that is the trap); anything BELOW it is unwritable.
        if str(path).rstrip("/").endswith("_batches"):
            raise OSError(30, "Read-only file system")
        return real(path, *a, **kw)

    monkeypatch.setattr(ha.os, "makedirs", _deny)

    items = [{"ref": f"/d/{i}.md", "text": "hello"} for i in range(60)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 503, (
        "a body whose bytes cannot be written was answered "
        f"{r.status_code} — an acknowledgement for work that can never run: "
        f"{r.text[:200]}")
    assert r.json()["detail"].startswith("Batch storage is unavailable"), r.json()


def test_a_maybe_accepted_fault_is_told_to_check_not_to_resend(client, monkeypatch):
    """⛔ THE COPY THAT CARRIES THE P1 FIX WAS UNPINNED (round 26, P2 — measured).

    `_BatchMaybeAccepted` subclasses `_BatchStoreFault`, so removing (or REORDERING)
    its route arm silently regresses the wire copy to "nothing was accepted; retry
    shortly" — the exact lie the type exists to avoid, over item rows the recovery
    scan will adopt and bill. Measured: deleting the whole arm left this suite green.
    """
    def _fault(*a, **kw):
        raise ha._batch_ingest._BatchMaybeAccepted("graph probe timeout")

    monkeypatch.setattr(ha._batch_ingest.BatchCoordinator, "submit", _fault)

    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert r.status_code == 503, r.text[:200]
    detail = r.json()["detail"]
    assert "GET /v1/batches" in detail, (
        "a maybe-accepted fault invited a resend instead of a check: "
        f"{detail}")
    assert "nothing was accepted" not in detail, detail


def test_a_store_fault_at_acceptance_answers_retry_not_a_misconfiguration(
        client, monkeypatch):
    """⛔ A STORE FAULT IS NOT A MISCONFIGURATION (round 23, P2 — measured).

    Every non-`ValueError` fault reaches the generic 503 "retry" arm, but a store
    READ fault raised through `_BatchIdConflict` (a `ValueError`) rendered as *"Batch
    storage is unavailable on this server — send items as paths under the configured
    document storage instead"*: advice that cannot fix a graph timeout, for a body
    that was perfectly valid, with nothing telling the customer to retry. Same class
    as the round-13 P2 in `hosted_api.py` (a metering blip whose copy talked about
    SIGN-IN).
    """
    def _fault(*a, **kw):
        raise ha._batch_ingest._BatchStoreFault("graph probe timeout")

    monkeypatch.setattr(ha._batch_ingest.BatchCoordinator, "submit", _fault)

    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md"}]})
    assert r.status_code == 503, r.text[:200]
    detail = r.json()["detail"]
    assert detail.startswith("Batch could not be recorded"), (
        f"a store fault was answered with the storage-misconfiguration copy: {detail}")
    assert "send items as paths" not in detail, detail
    # ⛔ THE ARM MUST BE DISTINGUISHABLE FROM THE GENERIC ONE (round 24, P2): both
    # used to emit a BYTE-IDENTICAL detail, so deleting this arm left the pin green
    # — it could not see the arm it named. A fault is the retry-soon case.
    assert detail.endswith("retry shortly."), (
        "the store-fault arm is indistinguishable from the generic fault arm, so "
        f"nothing pins it: {detail}")
    assert r  # (kept explicit: the negative below is what proves the ValueError arm)


def test_a_storage_misconfiguration_still_gets_its_own_copy(
        client, monkeypatch):
    """The negative half of the pair above: a `ValueError` (no storage configured for
    inline text) must still say so — the fault copy must not swallow it."""
    r = client.post("/v1/batches", json={"items": [{"ref": "/d/a.md", "text": "hi"}]})
    assert r.status_code == 503, r.text[:200]
    assert r.json()["detail"].startswith("Batch storage is unavailable"), r.json()


def test_a_root_that_can_be_created_but_not_written_is_refused_before_the_ack_gate(
        client, monkeypatch, tmp_path):
    """⛔ ROUND-18 REVIEW P2: the round-17 pin never reached the WRITE it exists for.

    `test_a_configured_but_unwritable_root_is_refused_before_the_ack_gate` makes
    `os.makedirs` raise, so `_batch_staging_writable` fails at the DIRECTORY and
    never reaches `mkstemp` / `os.write`. Deleting those two lines — i.e. removing
    "prove a byte can be written", the whole point of the round-17 fix — left that
    pin GREEN, so the half that motivated the fix was unpinned.

    It matters because `exist_ok=True` makes the mkdir succeed on exactly the
    conditions the check exists for: a full disk, an exhausted quota, a read-only
    mount whose root already exists. In all three the mkdir is a no-op and it is
    the WRITE that is refused. Here the directory is created first (mkdir a no-op)
    and only the probe's own 1-byte payload raises ENOSPC.
    """
    base = tmp_path / "ingest"
    (base / ORG_ID / "_batches").mkdir(parents=True)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))

    real_write = ha.os.write

    def _no_space(fd, data):
        # ONLY the probe's payload: everything else in the request still writes, so
        # this cannot pass by breaking the response rather than the check.
        if data == b"p":
            raise OSError(28, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(ha.os, "write", _no_space)

    items = [{"ref": f"/d/{i}.md", "text": "hello"} for i in range(60)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 503, (
        "a root that can be created but not written was answered "
        f"{r.status_code} — the write probe was skipped or its refusal ignored: "
        f"{r.text[:200]}")
    assert r.json()["detail"].startswith("Batch storage is unavailable"), r.json()


def test_inline_text_with_no_storage_is_refused_before_the_ack_gate(client,
                                                                   monkeypatch):
    """⛔ ROUND-11 REVIEW P2: the staging check ran AFTER the acknowledgement gate.

    A body of ≥47 inline-text items is large enough to need an acknowledgement, so
    on a server with `TORTOISE_INGEST_BASE_DIR` unset it was answered 402 "re-send
    with acknowledge_overage=true" — and the re-send then 503'd, because there is no
    org root to stage the bytes under. An acknowledgement collected for work that
    can never run is the same defect the URL check was moved in front of that gate
    to close. The existing 503 test uses a ONE-item body, so the gate never ran and
    the ordering was unpinned.
    """
    monkeypatch.setattr(ha, "_batch_org_root", lambda org_id, create=False: None)
    items = [{"ref": f"/d/{i}.md", "text": "hello"} for i in range(60)]
    r = client.post("/v1/batches", json={"items": items})
    assert r.status_code == 503, (
        "a body that cannot be staged was answered "
        f"{r.status_code} instead of being refused for its own reason: "
        f"{r.text[:200]}")


def test_a_mixed_cancel_says_a_document_is_still_running_and_being_charged(
        client, store):
    """#14415 round 21 (MEDIUM): the two cancel facts are not exclusive.

    `cancel()` stops the `queued` set and stamps the batch `cancelled` while an
    item that had already been claimed keeps running — and `cancelled` is a
    TERMINAL batch state, so the payload also said `complete: true` beside
    `counts.pending: 1`. Measured before the fix: a client that stops polling on
    `complete` never saw that document's `indexed` status nor the charge for it,
    and the sentence it read never mentioned the document at all.
    """
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/d/todo.md"}, {"ref": "/d/live.md"}]})
    batch_id = r.json()["batch_id"]
    coord = bi.BatchCoordinator(store)
    by_ref = {i.ref: i for i in store.items(ORG_ID, batch_id)}
    # A LIVE claim: `attempt=True` stamps it now, so it is inside the reclaim
    # window and the cancel is not allowed to call it dead.
    coord.advance(ORG_ID, by_ref["/d/live.md"], bi.BatchItemState.EXTRACTING,
                  attempt=True)

    body = client.post(f"/v1/batches/{batch_id}/cancel").json()

    assert body["status"] == "cancelled"
    assert body["counts"]["cancelled"] == 1          # the queued one was stopped
    assert body["counts"]["pending"] == 1            # the in-flight one may move
    assert body["complete"] is False, (
        "`complete` said the batch was done while a document could still be "
        "indexed and charged")
    assert "being processed" in body["message"], (
        f"the cancel copy never mentions the in-flight document: {body['message']}")
    assert "charged" in body["message"]

    # …and once that document lands, the honest answer flips to complete.
    coord.advance(ORG_ID, store.get_item(ORG_ID, batch_id,
                                         by_ref["/d/live.md"].item_id),
                  bi.BatchItemState.INDEXED, tokens_in=1, tokens_out=1)
    after = client.get(f"/v1/batches/{batch_id}").json()
    assert after["complete"] is True
    assert after["counts"]["pending"] == 0


def test_the_list_route_complete_agrees_with_the_counts_it_reports(client, store):
    """#14415 round 22 (MEDIUM): `as_dict()` derived `counts` AND `complete`.

    This route passes no `items`, so `complete` collapsed to "the label is
    terminal" while the real per-batch counts were pasted in afterwards. Measured
    on the real routes, same batch (one item cancelled, one in flight):

        cancel route: status=cancelled complete=False counts.pending=1
        LIST route  : status=cancelled complete=True  counts.pending=1

    — two fields of one payload derived from DIFFERENT inputs, on the entry point
    a list consumer polls.
    """
    r = client.post("/v1/batches", json={"items": [
        {"ref": "/d/todo.md"}, {"ref": "/d/live.md"}]})
    batch_id = r.json()["batch_id"]
    coord = bi.BatchCoordinator(store)
    by_ref = {i.ref: i for i in store.items(ORG_ID, batch_id)}
    coord.advance(ORG_ID, by_ref["/d/live.md"], bi.BatchItemState.EXTRACTING,
                  attempt=True)
    client.post(f"/v1/batches/{batch_id}/cancel")

    listed = client.get("/v1/batches").json()["batches"]
    row = next(b for b in listed if b["batch_id"] == batch_id)
    assert row["counts"]["pending"] == 1
    assert row["complete"] is False, (
        "the LIST surface said the batch was complete beside counts.pending=1")


@pytest.mark.parametrize(("monthly", "expected"), [(False, 402), (True, 503)])
def test_batch_drop_condition_degrades_only_when_price_cannot_change(
        client, monkeypatch, monthly, expected):
    from tortoise import metering

    async def carry(*args, **kwargs):
        return {"max_extraction_tokens": 500_000, "_extraction_is_monthly": monthly}

    def usage(oid, *, lifetime, check_drops):
        assert lifetime is not monthly and check_drops
        return {"measured": False, "unmeasured_reason": "unmetered_increment",
                "capture_tokens_total": 0}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", carry)
    monkeypatch.setattr(metering, "get_capture_usage", usage)
    items = [{"ref": f"/docs/{n}.md"} for n in range(100)]
    response = client.post("/v1/batches", json={"items": items})
    assert response.status_code == expected, response.text
    if monthly:
        detail = response.json()["detail"]
        assert detail["error_code"] == "BATCH_ESTIMATE_UNAVAILABLE"
        assert "billing window resets" in detail["message"]
    else:
        assert response.json()["detail"]["estimate"]["usage_measured"] is False


@pytest.mark.parametrize("monthly", [False, True])
def test_batch_uses_armed_window_and_only_prices_paid_overage(client, monkeypatch, monthly):
    from tortoise import metering

    async def carry(*args, **kwargs):
        return {"max_extraction_tokens": 500_000, "_extraction_is_monthly": monthly}

    def usage(oid, *, lifetime, check_drops):
        assert lifetime is not monthly and check_drops
        return {"measured": True, "capture_tokens_total": 500_000}

    monkeypatch.setattr(ha, "_carry_allowances_off_loop", carry)
    monkeypatch.setattr(metering, "get_capture_usage", usage)
    items = [{"ref": f"/docs/{n}.md"} for n in range(100)]
    response = client.post("/v1/batches", json={"items": items})
    assert response.status_code == 402, response.text
    detail = response.json()["detail"]
    assert (detail["estimate"]["overage_usd"] > 0) is monthly
    assert ("$" in detail["message"]) is monthly
