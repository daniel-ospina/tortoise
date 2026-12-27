"""#17493 — late-arriving & out-of-order cross-source backfill reconciliation.

The property under test is permutation invariance over the exact 4-event
timeline (Jan CRM → Feb late backfill → Mar meeting → Jun email): every one of
the 24 ingestion orderings must converge to the identical live claim, the
identical chronological CORRECTS chain, the exact verbatim source pointer
(#2684 / #16236), and zero false canonical-drift alerts from the superseded
historical backfill.
"""
from __future__ import annotations

import itertools
import os
import shutil
import tempfile

import pytest

from tortoise.canonical_drift import (
    encode_official_state,
    evaluate_entity_drift,
    fetch_entity_signals,
    register_canonical_system,
    reset_canonical_systems,
)
from tortoise.commit_ops import apply_supersessions
from tortoise.commit_schema import point_content_id
from tortoise.ep_visibility import ep_visibility_scope
from tortoise.sdk import TortoiseSDK

_EVENTS = {
    "jan": {
        "label": "Jan CRM",
        "date": "2026-01-15",
        "content": "Acme renewal price is $1000/mo",
        "quote": "Acme renewal price is $1000/mo per the January CRM export.",
        "url": "https://crm.example.test/acme-renewal-2026-01",
        "kind": "document",
    },
    "feb": {
        "label": "Feb Late Backfill",
        "date": "2026-02-15",
        "content": "Acme renewal price is $1100/mo",
        "quote": "Acme renewal price is $1100/mo per the February backfill export.",
        "url": "https://backfill.example.test/acme-renewal-2026-02",
        "kind": "document",
    },
    "mar": {
        "label": "Mar Meeting",
        "date": "2026-03-15",
        "content": "Acme renewal price is $1200/mo",
        "quote": "Acme renewal price is $1200/mo in the March meeting notes.",
        "url": "https://meeting.example.test/acme-renewal-2026-03",
        "kind": "meeting_minutes",
    },
    "jun": {
        "label": "Jun Email",
        "date": "2026-06-15",
        "content": "Acme renewal price is $1300/mo",
        "quote": "Acme renewal price is $1300/mo in the June confirmation email.",
        "url": "https://email.example.test/acme-renewal-2026-06",
        "kind": "document",
    },
}
_CHRONO = ("jan", "feb", "mar", "jun")


@pytest.fixture
def sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_17493_"), "test.db")
    client = TortoiseSDK(db_path)
    try:
        yield client
    finally:
        client.close()
        shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def _ingest_claim(sdk: TortoiseSDK, key: str, *, dated: bool = True) -> str:
    ev = _EVENTS[key]
    sdk.register_source(
        ev["url"],
        ev["kind"],
        tier="T4",
        contentHash=f"hash-{key}",
        sourceDate=ev["date"],
        title=ev["quote"],
    )
    kw = {"validFrom": ev["date"]} if dated else {}
    created = sdk._create_point(
        "statement",
        ev["content"],
        id=point_content_id(ev["content"]),
        quote=ev["quote"],
        span_start=0,
        span_end=len(ev["quote"]),
        extractedFrom=[ev["url"]],
        **kw,
    )
    return created["id"]


def _ingest_sequence(sdk: TortoiseSDK, order: tuple[str, ...], *, dated: bool = True):
    proj = sdk._get_proj()
    ids: dict[str, str] = {}
    warnings: list[str] = []
    seen: list[str] = []
    for key in order:
        pid = _ingest_claim(sdk, key, dated=dated)
        ids[key] = pid
        # The arriving capture's S3 search sees the current live winner for
        # this claim, which is the newest evidence-time claim ingested so far.
        live = (
            ids[max(seen, key=lambda k: _EVENTS[k]["date"])]
            if seen else None
        )
        if live is not None:
            apply_supersessions(
                proj,
                sdk,
                [{"superseded": live, "supersedes_by": pid}],
                session_id="session-17493",
                warn=warnings.append,
            )
        seen.append(key)
    return ids, live, warnings


def _props(sdk: TortoiseSDK, pid: str) -> dict:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)",
        params={"id": pid},
    ).result_set
    assert rows, f"missing point {pid}"
    return dict(rows[0][0] or {})


def _corrects_edges(sdk: TortoiseSDK, ids: list[str]) -> set[tuple[str, str]]:
    rows = sdk._get_proj().g.query(
        "MATCH (a:Point)-[:CORRECTS]->(b:Point) "
        "WHERE a.id IN $ids AND b.id IN $ids RETURN a.id, b.id",
        params={"ids": sorted(ids)},
    ).result_set
    return {(r[0], r[1]) for r in rows or ()}


def _bind_canonical_entity(sdk: TortoiseSDK, point_ids: list[str]) -> str:
    entity = sdk.create_entity(
        "object",
        "Acme Renewal",
        objectKind="core:Project",
        canonicalSystem="CRM",
        externalId="acme-renewal-1",
        lastSyncedAt="2026-01-01T00:00:00Z",
        officialState=encode_official_state({"renewal_price": "$1300/mo"}),
    )
    entity_id = entity["node"]["id"]
    for pid in point_ids:
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$p}), (e:Object {id:$e}) "
            "MERGE (p)-[:aboutObject]->(e)",
            params={"p": pid, "e": entity_id},
        )
    return entity_id


def _assert_converged(sdk: TortoiseSDK, ids: dict[str, str]) -> None:
    # 1. Identical live winner: the newest evidence-time claim (June email).
    live_keys = [k for k in ids if _props(sdk, ids[k]).get("status") == "live"]
    assert live_keys == ["jun"], live_keys
    for key in ("jan", "feb", "mar"):
        props = _props(sdk, ids[key])
        assert props.get("status") == "superseded"
        assert props.get("outdated") is True

    # 2. Identical chronological CORRECTS chain (newer → older).
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]),
        (ids["mar"], ids["feb"]),
        (ids["feb"], ids["jan"]),
    }

    # 3. Identical historical valid-time intervals bounded by the newer claim.
    assert _props(sdk, ids["jan"])["validTo"] == _EVENTS["feb"]["date"]
    assert _props(sdk, ids["feb"])["validTo"] == _EVENTS["mar"]["date"]
    assert _props(sdk, ids["mar"])["validTo"] == _EVENTS["jun"]["date"]
    assert _props(sdk, ids["jun"]).get("validTo") is None

    # 4. Exact verbatim #2684 source pointer, with zero #16236 mixup: each
    # claim still resolves to its OWN source and its own verbatim span.
    for key in _CHRONO:
        pid = ids[key]
        ev = _EVENTS[key]
        props = _props(sdk, pid)
        assert props["quote"] == ev["quote"]
        assert props["span_start"] == 0
        assert props["span_end"] == len(ev["quote"])
        assert ev["quote"][props["span_start"]:props["span_end"]] == ev["quote"]
        raw = sdk._raw_entry_for_point(pid)
        assert raw is not None, key
        assert raw["source_id"] == ev["url"], (key, raw)
        assert raw["content_hash"] == f"hash-{key}", (key, raw)


@pytest.mark.parametrize(
    "order",
    list(itertools.permutations(_CHRONO)),
    ids=lambda o: "-".join(o),
)
def test_all_24_ingestion_permutations_converge(sdk, order):
    ids, _live, warnings = _ingest_sequence(sdk, order)
    assert not [w for w in warnings if "inverted window" in w], warnings
    _assert_converged(sdk, ids)


@pytest.mark.parametrize("order", [("jan", "mar", "jun", "feb"),
                                   ("jun", "feb", "mar", "jan")])
def test_late_feb_backfill_triggers_zero_false_drift(sdk, order):
    reset_canonical_systems()
    register_canonical_system("CRM")
    try:
        ids, _live, _warnings = _ingest_sequence(sdk, order)
        _assert_converged(sdk, ids)
        entity_id = _bind_canonical_entity(sdk, list(ids.values()))
        proj = sdk._get_proj()
        signals = fetch_entity_signals(proj, entity_id)
        signal_ids = {s["id"] for s in signals}
        # Superseded historical claims (including the late Feb backfill) are
        # lineage, not current contradicting signals.
        assert signal_ids == {ids["jun"]}, signal_ids
        node_row = proj.g.query(
            "MATCH (n) WHERE coalesce(n.id, n.eventId, n.url) = $id "
            "RETURN properties(n) LIMIT 1",
            params={"id": entity_id},
        ).result_set
        node_props = dict(node_row[0][0] or {})
        record = evaluate_entity_drift(entity_id, node_props, signals)
        assert record is not None
        assert record["has_drift"] is False, record
        assert record["contradicting_signals"] == []
        assert record["reality_confidence"] == 1.0
    finally:
        reset_canonical_systems()


def test_source_date_is_the_evidence_clock_when_points_are_undated(sdk):
    ids, _live, warnings = _ingest_sequence(sdk, ("jun", "jan", "mar", "feb"), dated=False)
    assert not [w for w in warnings if "inverted window" in w], warnings
    assert _props(sdk, ids["jun"]).get("status") == "live"
    for key in ("jan", "feb", "mar"):
        assert _props(sdk, ids[key]).get("status") == "superseded"
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]),
        (ids["mar"], ids["feb"]),
        (ids["feb"], ids["jan"]),
    }
    assert _props(sdk, ids["jan"])["validTo"] == _EVENTS["feb"]["date"]
    assert _props(sdk, ids["feb"])["validTo"] == _EVENTS["mar"]["date"]
    assert _props(sdk, ids["mar"])["validTo"] == _EVENTS["jun"]["date"]


def test_undated_claims_keep_the_explicit_direction_precision_honestly(sdk):
    proj = sdk._get_proj()
    old = sdk._create_point(
        "statement",
        "the price is $900/mo",
        id=point_content_id("the price is $900/mo"),
    )["id"]
    new = sdk._create_point(
        "statement",
        "the price is $1200/mo",
        id=point_content_id("the price is $1200/mo"),
    )["id"]
    warnings: list[str] = []
    applied = apply_supersessions(
        proj,
        sdk,
        [{"superseded": old, "supersedes_by": new}],
        session_id="session-undated",
        warn=warnings.append,
    )
    assert applied == 1, warnings
    old_props = _props(sdk, old)
    new_props = _props(sdk, new)
    assert old_props["status"] == "superseded"
    assert new_props.get("status") == "live"
    assert old_props["validTo"] == new_props["createdAt"]
    assert _corrects_edges(sdk, [old, new]) == {(new, old)}


def test_same_payload_out_of_order_pt_records_converge(sdk):
    """#17493 review P1: same-payload pt_ records are ordered by evidence time."""
    proj = sdk._get_proj()
    ids = {}
    for key in ("jan", "feb", "mar"):
        ids[key] = _ingest_claim(sdk, key)
    a, b, c = ids["jan"], ids["feb"], ids["mar"]
    warnings: list[str] = []
    applied = apply_supersessions(
        proj,
        sdk,
        [
            {"superseded": b, "supersedes_by": c},
            {"superseded": a, "supersedes_by": b},
        ],
        session_id="session-batch",
        warn=warnings.append,
    )
    assert applied == 2, warnings
    assert _props(sdk, c).get("status") == "live"
    for pid in (a, b):
        assert _props(sdk, pid).get("status") == "superseded"
    assert _corrects_edges(sdk, [a, b, c]) == {(c, b), (b, a)}


def test_forward_source_date_window_is_not_created_at(sdk):
    """A forward sourceDate-only supersession bounds validTo by the evidence
    clock, never by the successor's createdAt/ingestedAt."""
    proj = sdk._get_proj()
    jan = _ingest_claim(sdk, "jan", dated=False)
    jun = _ingest_claim(sdk, "jun", dated=False)
    applied = apply_supersessions(
        proj,
        sdk,
        [{"superseded": jan, "supersedes_by": jun}],
        session_id="session-sd",
    )
    assert applied == 1
    assert _props(sdk, jan)["validTo"] == _EVENTS["jun"]["date"]
    assert _props(sdk, jun).get("status") == "live"


def test_probabilistic_gate_still_guards_a_grounded_target(sdk):
    """#16672 coordination: a single low-authority dated challenge must not
    terminalize a grounded target through apply_supersessions."""
    proj = sdk._get_proj()
    old_url = "https://strong.example.test/grounded"
    sdk.register_source(
        old_url, "document", tier="T1", contentHash="strong-hash",
        sourceDate="2026-01-01", title="grounded claim",
        raw_state="present",
    )
    old = sdk._create_point(
        "statement", "Grounded price is $900/mo",
        id=point_content_id("Grounded price is $900/mo"),
        quote="Grounded price is $900/mo", span_start=0,
        span_end=len("Grounded price is $900/mo"),
        extractedFrom=[old_url], validFrom="2026-01-01",
    )["id"]
    chal_url = "https://weak.example.test/challenge"
    sdk.register_source(
        chal_url, "agentSession", tier="T4", contentHash="weak-hash",
        sourceDate="2026-02-01", title="weak claim",
    )
    new = sdk._create_point(
        "statement", "Grounded price is $1200/mo",
        id=point_content_id("Grounded price is $1200/mo"),
        extractedFrom=[chal_url], validFrom="2026-02-01",
    )["id"]
    apply_supersessions(
        proj,
        sdk,
        [{"superseded": old, "supersedes_by": new}],
        session_id="session-band1",
    )
    assert _props(sdk, old).get("status") == "live"
    assert _props(sdk, new).get("status") == "live"
    assert _props(sdk, old).get("supersessionBand") in (
        "unverified_challenge", "likely_superseded",
    )


def test_historical_document_entry_respects_caller_visibility(sdk):
    """The recovered historical source pointer must honour ep visibility."""
    old = _ingest_claim(sdk, "jan")
    new = _ingest_claim(sdk, "feb")
    apply_supersessions(
        sdk._get_proj(),
        sdk,
        [{"superseded": old, "supersedes_by": new}],
        session_id="session-vis",
    )
    # Sanity: without a scope, the historical pointer resolves to its source.
    assert sdk._raw_entry_for_point(old)["source_id"] == _EVENTS["jan"]["url"]
    with ep_visibility_scope(frozenset({old})):
        assert sdk._raw_entry_for_point(old) is None


def test_equal_evidence_instants_tie_break_deterministically():
    """Two claims on the same evidence date converge to ONE chain direction in
    both arrival orders, chosen by the stable point id (never arrival order)."""

    results = []
    for order in (("a", "b"), ("b", "a")):
        db = os.path.join(tempfile.mkdtemp(prefix="tortoise_17493_tie_"), "t.db")
        local = TortoiseSDK(db)
        try:
            proj = local._get_proj()
            created = {}
            for tag in order:
                content = f"Tie-break claim {tag}"
                pid = local._create_point(
                    "statement",
                    content,
                    id=point_content_id(content),
                    validFrom="2026-04-01",
                    dedup=False,
                )["id"]
                created[tag] = pid
                if len(created) > 1:
                    prior = created[order[0]]
                    apply_supersessions(
                        proj,
                        local,
                        [{"superseded": prior, "supersedes_by": pid}],
                        session_id="session-tie",
                    )
            results.append(
                (
                    _props(local, created["a"])["status"],
                    _props(local, created["b"])["status"],
                    _corrects_edges(local, [created["a"], created["b"]]),
                )
            )
        finally:
            local.close()
            shutil.rmtree(os.path.dirname(db), ignore_errors=True)
    assert results[0] == results[1], results
    statuses = {results[0][0], results[0][1]}
    assert statuses == {"live", "superseded"}
