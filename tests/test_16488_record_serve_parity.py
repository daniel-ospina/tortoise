"""#16488/#15517 — fault-in parity: Source/Document URLs and Point window fields."""
from __future__ import annotations

from types import SimpleNamespace

from tortoise import record_projection, record_serve
from tortoise import sdk as sdk_mod


def test_document_created_record_plan_keeps_the_supplied_url():
    """A Document row whose id differs from its URL keeps the URL key."""
    plan = record_projection.replay_plan(
        [{"type": "DocumentCreated", "ts": "2026-12-18T00:00:00Z",
          "id": "guide", "url": "https://example.org/guide",
          "title": "windlass handbook", "documentKind": "research"}],
        org_id="o", graph_id="g", position=False)
    source_insert, = [s for s in plan if "INSERT INTO public.source " in s.sql]
    # The url/canonical_url CASE expressions expand to 9 parameters each:
    # 7 for the ownership EXISTS guard, then the THEN (id-fallback) and ELSE
    # (supplied) branch values. A dict(zip(...)) keeps only the LAST of the
    # nine, so assert both branch values explicitly.
    url_params = [value for column, value in
                  zip(source_insert.param_columns, source_insert.params, strict=True)
                  if column == "url"]
    canonical_params = [value for column, value in
                        zip(source_insert.param_columns, source_insert.params, strict=True)
                        if column == "canonical_url"]
    assert len(url_params) == 9, url_params
    assert url_params[-2:] == ["guide", "https://example.org/guide"]
    assert len(canonical_params) == 9, canonical_params
    assert canonical_params[-2:] == ["guide", "https://example.org/guide"]
    assert "CASE WHEN EXISTS (SELECT 1 FROM public.source" in source_insert.sql


def test_healthy_keyword_query_forwards_caller_timeout_and_trace():
    """The live-test wrapper must not duplicate kwargs on the nested decision leg."""
    from tests.test_record_serve_live import _healthy_keyword_query

    seen: list[dict] = []

    class _FakeSDK:
        def _tortoise_fts_query(self, query, **options):
            seen.append((query, options))
            return [{"id": "p1"}]

    healthy = _healthy_keyword_query(_FakeSDK())
    trace: list[dict] = []
    assert healthy("windlass", _elevated_timeout_ms=123,
                   leg_trace=trace) == [{"id": "p1"}]
    assert seen == [("windlass", {"_elevated_timeout_ms": 123,
                                  "leg_trace": trace})]
    assert healthy("windlass") == [{"id": "p1"}]
    assert seen[-1][1]["_elevated_timeout_ms"] == 5000
    assert isinstance(seen[-1][1]["leg_trace"], list)


def test_point_fault_in_keeps_validity_window_and_event_identity(monkeypatch):
    """#15517: the Point hit entry preserves read_node's dropped window fields."""
    props = {
        "content": "dated claim", "pointKind": "claim", "status": "live",
        "validFrom": 0, "validTo": 4070908800,
        "expiredAt": "2025-01-01", "eventId": "evt-15517",
        "quote": "keelhaul anchor",
    }

    class _Conn:
        def close(self):
            return None

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _Conn())
    monkeypatch.setattr(record_projection, "scope_connection",
                        lambda conn, org: object())
    monkeypatch.setattr(record_serve, "read_node",
                        lambda conn, **kw: dict(props))
    monkeypatch.setattr(sdk_mod, "_enqueue_rehydration", lambda *a, **k: None)

    sdk = SimpleNamespace(_record_tenant=("org1", "g1"))
    out = sdk_mod._fault_in_missing(sdk, "point", ["p-window"])
    entry = out["p-window"]
    assert entry["residency"] == "faulted-in"
    assert entry["validFrom"] == 0
    assert entry["validTo"] == 4070908800
    assert entry["expiredAt"] == "2025-01-01"
    assert entry["eventId"] == "evt-15517"

    props.pop("eventId")
    monkeypatch.setattr(record_serve, "read_node", lambda conn, **kw: dict(props))
    assert sdk_mod._fault_in_missing(sdk, "point", ["p-window"])[
        "p-window"]["eventId"] == ""
