"""#17493 — late-arriving & out-of-order cross-source backfill reconciliation.

The property under test is permutation invariance over the exact 4-event
timeline (Jan CRM → Feb late backfill → Mar meeting → Jun email): every one of
the 24 ingestion orderings must converge to the identical live claim, the
identical chronological CORRECTS chain, the exact verbatim source pointer
(#2684 / #16236), and zero false canonical-drift alerts from the superseded
historical backfill.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import shutil
import tempfile
from pathlib import Path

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
from tortoise.extractor_v2 import _fts_rows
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


@pytest.fixture(autouse=True)
def source_documents(tmp_path, monkeypatch):
    for key, event in _EVENTS.items():
        document = tmp_path / f"{key}.txt"
        text = f"{event['label']}\n{event['quote']}\nEnd of record."
        document.write_text(text)
        monkeypatch.setitem(event, "path", str(document))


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
    document = Path(ev["path"]).read_text()
    start = document.index(ev["quote"])
    sdk.register_source(
        ev["url"],
        ev["kind"],
        tier="T4",
        contentHash=hashlib.sha256(document.encode()).hexdigest(),
        source_path=ev["path"],
        sourceDate=ev["date"],
        title=ev["label"],
    )
    kw = {"validFrom": ev["date"]} if dated else {}
    created = sdk._create_point(
        "statement",
        ev["content"],
        id=point_content_id(ev["content"]),
        quote=ev["quote"],
        span_start=start,
        span_end=start + len(ev["quote"]),
        extractedFrom=[ev["url"]],
        **kw,
    )
    return created["id"]


def _live_prior(sdk, candidates):
    # The extractor's actual S3 point leg excludes terminal statements.
    rows = _fts_rows(sdk, "point", "Acme renewal price", limit=40)
    prior, = [row["id"] for row in rows if row["id"] in candidates]
    return prior


def _ingest_sequence(sdk: TortoiseSDK, order: tuple[str, ...], *, dated: bool = True):
    proj = sdk._get_proj()
    ids: dict[str, str] = {}
    warnings: list[str] = []
    for key in order:
        live = _live_prior(sdk, ids.values()) if ids else None
        pid = _ingest_claim(sdk, key, dated=dated)
        ids[key] = pid
        if live is not None:
            apply_supersessions(
                proj,
                sdk,
                [{"superseded": live, "supersedes_by": pid}],
                session_id="session-17493",
                warn=warnings.append,
            )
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
        officialState=encode_official_state({"mrr": "$1300/mo"}),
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
        raw = sdk._raw_entry_for_point(pid)
        assert raw is not None, key
        assert raw["source_id"] == ev["url"], (key, raw)
        path, = sdk._get_proj().g.query(
            "MATCH (s:Source {url:$url}) RETURN s.sourcePath",
            params={"url": raw["source_id"]},
        ).result_set
        document = Path(path[0]).read_text()
        assert hashlib.sha256(document.encode()).hexdigest() == raw["content_hash"]
        assert document[props["span_start"]:props["span_end"]] == props["quote"]
        idx = _CHRONO.index(key)
        assert props["supersessionBand"] == "settled"
        assert props.get("supersessionCandidateId") == (ids[_CHRONO[idx + 1]] if idx < 3 else None)
        assert props.get("supersessionTargetId") == (ids[_CHRONO[idx - 1]] if idx else None)
        if idx < 3:
            source, = sdk._get_proj().g.query(
                "MATCH (s:Source {url:$url}) RETURN coalesce(s.id,s.url)",
                params={"url": _EVENTS[_CHRONO[idx + 1]]["url"]},
            ).result_set
            assert [item["id"] for item in json.loads(props["supersessionSources"])] == source


@pytest.mark.parametrize(
    "order",
    list(itertools.permutations(_CHRONO)),
    ids=lambda o: "-".join(o),
)
def test_all_24_ingestion_permutations_converge(sdk, order):
    ids, _live, warnings = _ingest_sequence(sdk, order)
    assert not warnings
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
        # Positive control through the same graph read and drift evaluator.
        contradiction = sdk._create_point(
            "statement", "Acme renewal price is $1100/mo", dedup=False,
            id="pt_live_contradiction",
        )["id"]
        proj.g.query(
            "MATCH (p:Point {id:$p}), (e:Object {id:$e}) MERGE (p)-[:aboutObject]->(e)",
            params={"p": contradiction, "e": entity_id},
        )
        control = evaluate_entity_drift(entity_id, node_props, fetch_entity_signals(proj, entity_id))
        assert control["has_drift"]
        assert [sig["id"] for sig in control["contradicting_signals"]] == [contradiction]
    finally:
        reset_canonical_systems()


def test_source_date_is_the_evidence_clock_when_points_are_undated(sdk):
    ids, _live, warnings = _ingest_sequence(sdk, ("jun", "jan", "mar", "feb"), dated=False)
    assert not warnings
    for key, month in zip(_CHRONO, ("01", "02", "03", "06"), strict=True):
        history = sdk.get_historical_knowledge(ids["jun"], f"2026-{month}-20")
        assert history["status"] == "found"
        assert history["valid_point"]["id"] == ids[key]
        assert history["valid_point"]["valid_from_precision"] == "day"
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


def test_historical_insert_transfers_structural_edges_to_live_winner():
    """#17493 review P1: aboutObject/edge wiring converges on the live winner
    regardless of whether the older claim arrived late or chronologically."""
    def run(order):
        db = os.path.join(tempfile.mkdtemp(prefix="tortoise_17493_edges_"), "t.db")
        local = TortoiseSDK(db)
        try:
            proj = local._get_proj()
            target = local.create_entity(
                "object", "Edge Target", objectKind="core:Project"
            )["node"]["id"]
            ids = {}
            seen: list[str] = []
            for key in order:
                pid = _ingest_claim(local, key)
                ids[key] = pid
                proj.g.query(
                    "MATCH (p:Point {id:$p}), (e:Object {id:$e}) "
                    "MERGE (p)-[:aboutObject]->(e)",
                    params={"p": pid, "e": target},
                )
                if seen:
                    live = _live_prior(local, [ids[k] for k in seen])
                    apply_supersessions(
                        proj, local,
                        [{"superseded": live, "supersedes_by": pid}],
                        session_id="session-edges",
                    )
                seen.append(key)
            counts = {
                key: proj.g.query(
                    "MATCH (:Point {id:$p})-[:aboutObject]->(:Object)"
                    " RETURN count(*)",
                    params={"p": ids[key]},
                ).result_set[0][0]
                for key in _CHRONO
            }
            return counts
        finally:
            local.close()
            shutil.rmtree(os.path.dirname(db), ignore_errors=True)

    chrono_counts = run(_CHRONO)
    late_counts = run(("jun", "mar", "feb", "jan"))
    # Same-target edges MERGE rather than duplicate; the live winner holds one
    # aboutObject edge, the superseded historical claims hold none.
    assert chrono_counts == {"jan": 0, "feb": 0, "mar": 0, "jun": 1}, chrono_counts
    assert late_counts == chrono_counts, (late_counts, chrono_counts)


def _replay_snapshot(local: TortoiseSDK, ids: dict[str, str]) -> dict:
    out = {}
    for key, pid in ids.items():
        props = _props(local, pid)
        ef = sorted(
            r[0] for r in local._get_proj().g.query(
                "MATCH (:Point {id:$p})-[:extractedFrom]->(s:Source) "
                "RETURN s.url", params={"p": pid},
            ).result_set
        )
        out[key] = (ef, {k: props.get(k) for k in (
            "status", "validFrom", "validTo", "supersessionBand",
            "supersessionCandidateId", "supersessionTargetId", "supersessionSources",
        )})
    out["edges"] = sorted(_corrects_edges(local, list(ids.values())))
    return out


def test_late_insert_live_and_journal_replay_converge(tmp_path):
    """#17493 review P1: after a late historical insert, a journal rebuild
    reproduces the same live winner, intervals, CORRECTS chain and edge
    convergence (no edges stranded on superseded claims)."""
    for order in (("jun", "mar", "feb", "jan"), ("jan", "mar", "jun", "feb")):
        d = tmp_path / ("-".join(order))
        d.mkdir()
        logdir = d / "events"
        logdir.mkdir()
        local = TortoiseSDK(
            db_path=str(d / "t.db"),
            event_log_path=str(logdir / "events.jsonl"),
        )
        try:
            proj = local._get_proj()
            ids, _live, _warnings = _ingest_sequence(local, order, dated=order[0] != "jun")
            _assert_converged(local, ids)
            before = _replay_snapshot(local, ids)
            proj.rebuild_all(str(logdir), confirm_destructive=True)
            assert _replay_snapshot(local, ids) == before, order
        finally:
            local.close()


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


def test_probabilistic_gate_guards_historical_insert_on_grounded_claim(sdk):
    """The historical-insert path must not let a low-authority newer claim
    terminalize an older grounded claim (same #16672 guard as the forward path)."""
    proj = sdk._get_proj()
    strong_url = "https://strong.example.test/hist-grounded"
    sdk.register_source(
        strong_url, "document", tier="T1", contentHash="strong-hash-2",
        sourceDate="2026-01-01", title="grounded historical claim",
        raw_state="present",
    )
    strong = sdk._create_point(
        "statement", "Grounded historical price is $900/mo",
        id=point_content_id("Grounded historical price is $900/mo"),
        extractedFrom=[strong_url], validFrom="2026-01-01",
    )["id"]
    weak_url = "https://weak.example.test/hist-challenge"
    sdk.register_source(
        weak_url, "agentSession", tier="T4", contentHash="weak-hash-2",
        sourceDate="2026-02-01", title="weak newer claim",
    )
    weak = sdk._create_point(
        "statement", "Grounded historical price is $1200/mo",
        id=point_content_id("Grounded historical price is $1200/mo"),
        extractedFrom=[weak_url], validFrom="2026-02-01",
    )["id"]
    # The older grounded claim arrives paired against the newer live one.
    apply_supersessions(
        proj,
        sdk,
        [{"superseded": weak, "supersedes_by": strong}],
        session_id="session-hist-band",
    )
    assert _props(sdk, strong).get("status") == "live"
    assert _props(sdk, strong).get("supersessionBand") in (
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


def test_equal_evidence_instants_keep_explicit_direction(sdk):
    """Equal evidence instants are legal (zero-length window, #4021) and the
    record's explicit direction is preserved rather than tie-broken across."""
    proj = sdk._get_proj()
    a = sdk._create_point(
        "statement", "Equal-date claim a",
        id=point_content_id("Equal-date claim a"),
        validFrom="2026-04-01", dedup=False,
    )["id"]
    b = sdk._create_point(
        "statement", "Equal-date claim b",
        id=point_content_id("Equal-date claim b"),
        validFrom="2026-04-01", dedup=False,
    )["id"]
    applied = apply_supersessions(
        proj,
        sdk,
        [{"superseded": a, "supersedes_by": b}],
        session_id="session-equal",
    )
    assert applied == 1
    assert _props(sdk, a)["status"] == "superseded"
    assert _props(sdk, a)["validTo"] == "2026-04-01"
    assert _props(sdk, b)["status"] == "live"
    assert _corrects_edges(sdk, [a, b]) == {(b, a)}


def test_equal_instant_chain_direction_survives_later_evidence_time(sdk):
    """A later claim must not re-sort an existing equal-instant pair by id."""
    proj = sdk._get_proj()
    a = sdk._create_point(
        "statement", "Equal-chain a", id="pt_bbbbbbbb",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    b = sdk._create_point(
        "statement", "Equal-chain b", id="pt_aaaaaaaa",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    c = sdk._create_point(
        "statement", "Equal-chain c", id="pt_cccccccc",
        validFrom="2026-06-01", dedup=False,
    )["id"]
    apply_supersessions(
        proj, sdk, [{"superseded": a, "supersedes_by": b}],
        session_id="session-eq-1",
    )
    apply_supersessions(
        proj, sdk, [{"superseded": b, "supersedes_by": c}],
        session_id="session-eq-2",
    )
    assert _props(sdk, c).get("status") == "live"
    assert _props(sdk, b).get("status") == "superseded"
    assert _props(sdk, a).get("status") == "superseded"
    assert _props(sdk, a)["validTo"] == "2026-04-01"
    assert _props(sdk, b)["validTo"] == "2026-06-01"
    assert _corrects_edges(sdk, [a, b, c]) == {(c, b), (b, a)}


def test_equal_instant_explicit_direction_wins_when_old_is_in_chain(sdk):
    """An equal-instant supersession of a chained live claim follows the
    record's explicit old→new direction, not the lexicographic id tie-break."""
    proj = sdk._get_proj()
    older = sdk._create_point(
        "statement", "Equal-chain older", id="pt_mmmmmmmm",
        validFrom="2026-03-01", dedup=False,
    )["id"]
    old = sdk._create_point(
        "statement", "Equal-chain old", id="pt_zzzzzzzz",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    new = sdk._create_point(
        "statement", "Equal-chain new", id="pt_aaaaaaaa",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    apply_supersessions(
        proj, sdk, [{"superseded": older, "supersedes_by": old}],
        session_id="session-eq-chain-1",
    )
    applied = apply_supersessions(
        proj, sdk, [{"superseded": old, "supersedes_by": new}],
        session_id="session-eq-chain-2",
    )
    assert applied == 1
    assert _props(sdk, new)["status"] == "live"
    assert _props(sdk, old)["status"] == "superseded"
    assert _props(sdk, old)["validTo"] == "2026-04-01"
    assert _props(sdk, older)["status"] == "superseded"
    assert _corrects_edges(sdk, [older, old, new]) == {
        (new, old), (old, older),
    }


def test_numeric_when_evidence_instant_bounds_valid_to_directly(sdk):
    """A numeric epoch `when` is a real evidence instant and must not fall
    back to the successor's createdAt as the predecessor's validTo."""
    proj = sdk._get_proj()
    a = sdk._create_point(
        "statement", "Numeric when old",
        id=point_content_id("Numeric when old"),
        when="2026-01-01", dedup=False,
    )["id"]
    b = sdk._create_point(
        "statement", "Numeric when new",
        id=point_content_id("Numeric when new"),
        when=1770000000, dedup=False,
    )["id"]
    applied = apply_supersessions(
        proj,
        sdk,
        [{"superseded": a, "supersedes_by": b}],
        session_id="session-numeric-when",
    )
    assert applied == 1
    assert _props(sdk, a)["validTo"] == 1770000000
    assert _props(sdk, b)["status"] == "live"


def _fold(sdk, *pairs, refused=False):
    warnings, skipped = [], []
    applied = apply_supersessions(
        sdk._get_proj(), sdk,
        [{"superseded": old, "supersedes_by": new} for old, new in pairs],
        session_id="session-regression", warn=warnings.append, skipped=skipped,
    )
    if refused:
        assert applied == 0 and warnings and len(skipped) == len(pairs), (warnings, skipped)
        return skipped[0]["reason"]
    assert applied == len(pairs) and not skipped and not warnings, (warnings, skipped)


@pytest.fixture
def journal(tmp_path):
    directory = tmp_path / "events"
    directory.mkdir()
    client = TortoiseSDK(db_path=str(tmp_path / "test.db"),
                         event_log_path=str(directory / "events.jsonl"))
    try:
        yield client, directory
    finally:
        client.close()


def test_hidden_ancestor_cannot_bound_visible_history(sdk):
    ids, _, _ = _ingest_sequence(sdk, ("mar", "jun"))
    jan = ids["jan"] = _ingest_claim(sdk, "jan")
    before = _replay_snapshot(sdk, ids)
    visible = frozenset({jan, ids["jun"], _EVENTS["jan"]["url"], _EVENTS["jun"]["url"]})
    with ep_visibility_scope(visible):
        reason = _fold(sdk, (ids["jun"], jan), refused=True)
        assert ids["mar"] not in reason
        assert _EVENTS["mar"]["date"] not in str(sdk.get_historical_knowledge(jan, "2026-01-20"))
    assert _replay_snapshot(sdk, ids) == before
    _fold(sdk, (ids["jun"], jan))
    assert _props(sdk, jan)["validTo"] == _EVENTS["mar"]["date"]
    with ep_visibility_scope(visible):
        assert _EVENTS["mar"]["date"] not in str(sdk.get_historical_knowledge(jan, "2026-01-20"))


def test_duplicate_ancestor_never_overwrites_retracted_sibling(sdk):
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    mar = _ingest_claim(sdk, "mar")
    graph = sdk._get_proj().g
    graph.query("CREATE (:Point {id:$id, status:'retracted', outdated:true, "
                "validFrom:'2026-01-01', content:'unrelated'})", params={"id": ids["jan"]})
    assert "ambiguous" in _fold(sdk, (ids["jun"], mar), refused=True)
    assert graph.query("MATCH (p:Point {id:$id, content:'unrelated'}) RETURN p.status, p.validTo",
                       params={"id": ids["jan"]}).result_set == [["retracted", None]]
    assert _props(sdk, mar)["status"] == "live"


def test_changed_source_version_cannot_reverse_winner(sdk):
    jun, jan = [_ingest_claim(sdk, k, dated=False) for k in ("jun", "jan")]
    sdk.register_source(_EVENTS["jan"]["url"], "document", tier="T4",
                        sourceDate="2026-07-01", contentHash="july", title="July")
    assert "version" in _fold(sdk, (jun, jan), refused=True)
    assert _props(sdk, jun)["status"] == "live"
    assert not _corrects_edges(sdk, [jun, jan])


def test_unavailable_evidence_never_uses_arrival_time(sdk, monkeypatch):
    jun, jan = [_ingest_claim(sdk, k, dated=False) for k in ("jun", "jan")]
    graph = type(sdk._get_proj().g)
    query = graph.query

    def unavailable(self, statement, *args, **kwargs):
        if "s.sourceDate" in statement:
            raise RuntimeError("evidence clock timeout")
        return query(self, statement, *args, **kwargs)

    monkeypatch.setattr(graph, "query", unavailable)
    assert "evidence clock timeout" in _fold(sdk, (jun, jan), refused=True)
    assert _props(sdk, jun)["status"] == "live"
    assert _props(sdk, jan)["status"] == "live"


def test_undated_ancestor_preserves_dated_order(sdk):
    old = sdk._create_point("statement", "No date", id="pt_undated", dedup=False)["id"]
    jun, jan = [_ingest_claim(sdk, k, dated=False) for k in ("jun", "jan")]
    _fold(sdk, (old, jun))
    _fold(sdk, (jun, jan))
    assert _corrects_edges(sdk, [old, jan, jun]) == {(jun, jan), (jan, old)}
    assert _props(sdk, jun)["status"] == "live"
    assert _props(sdk, old)["validTo"] == _EVENTS["jan"]["date"]


def test_interrupted_rewire_recovers_on_redelivery(sdk, monkeypatch):
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    mar = ids["mar"] = _ingest_claim(sdk, "mar")
    graph = type(sdk._get_proj().g)
    query = graph.query

    def interrupt(self, statement, *args, **kwargs):
        if "MERGE (a)-[:CORRECTS]->(b)" in statement and kwargs["params"]["older"] == mar:
            raise RuntimeError("rewire timeout")
        return query(self, statement, *args, **kwargs)

    with monkeypatch.context() as scope:
        scope.setattr(graph, "query", interrupt)
        assert "rewire timeout" in _fold(sdk, (ids["jun"], mar), refused=True)
    _fold(sdk, (ids["jun"], mar))
    assert _corrects_edges(sdk, list(ids.values())) == {(ids["jun"], mar), (mar, ids["jan"])}
    assert _props(sdk, ids["jan"])["validTo"] == _EVENTS["mar"]["date"]
    assert _props(sdk, mar)["supersessionCandidateId"] == ids["jun"]


@pytest.mark.parametrize("reject", ["PointSuperseded", "DirectEdgeRepoint", "EntityMutated"])
def test_rejected_journal_leaves_history_replayable(journal, monkeypatch, reject):
    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    before = _replay_snapshot(sdk, ids)
    emit = sdk._emit_event

    def refusing(kind, *args, **kwargs):
        if kind == reject and (kind != "PointSuperseded" or kwargs["id"] == ids["jan"]):
            return False
        return emit(kind, *args, **kwargs)

    with monkeypatch.context() as scope:
        scope.setattr(sdk, "_emit_event", refusing)
        assert "journal rejected" in _fold(sdk, (ids["jun"], ids["mar"]), refused=True)
    assert _replay_snapshot(sdk, ids) == before
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _replay_snapshot(sdk, ids) == before


def test_cache_denial_records_complete_history_without_cache_writes(journal):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope

    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    before = _replay_snapshot(sdk, ids)
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    with cache_fold_denial_scope(denial):
        _fold(sdk, (ids["jun"], ids["mar"]))
    assert _replay_snapshot(sdk, ids) == before
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]), (ids["mar"], ids["jan"]),
    }
    assert _props(sdk, ids["jan"])["supersessionCandidateId"] == ids["mar"]
    assert _props(sdk, ids["mar"])["status"] == "superseded"


def test_unscoped_published_cache_denial_blocks_cache_fold(journal):
    """An unscoped published denial must survive the canonical door's own
    consume and still gate the temporal reconciliation commit."""
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    before = _replay_snapshot(sdk, ids)
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    try:
        _fold(sdk, (ids["jun"], ids["mar"]))
        assert allowance_gate.cache_fold_skipped_denial() is denial
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert _replay_snapshot(sdk, ids) == before
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]), (ids["mar"], ids["jan"]),
    }


def test_point_superseded_change_feed_event_survives_cache_denial(journal):
    """A denied cache fold must not drop the durable PointSuperseded change-feed
    row; record-only/mirror cutover rungs lose the event permanently if it is
    suppressed before append_event picks its home."""
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope

    sdk, _directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")

    def superseded_events() -> int:
        rows = sdk._get_proj().g.query(
            "MATCH (e:GraphEvent) WHERE e.type = 'PointSuperseded' RETURN count(e)",
        ).result_set
        return rows[0][0] if rows else 0

    before = superseded_events()
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    with cache_fold_denial_scope(denial):
        _fold(sdk, (ids["jun"], ids["mar"]))
    assert superseded_events() > before


def test_unscoped_denial_survives_an_aborted_reconciliation_record(journal, monkeypatch):
    """An unscoped published denial must hold across an aborted record and the
    next record in the same apply_supersessions batch, and be disclosed."""
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    before = _replay_snapshot(sdk, ids)
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    try:
        emit = sdk._emit_event
        calls = {"n": 0}

        def rejecting(kind, *args, **kwargs):
            if kind == "PointSuperseded":
                calls["n"] += 1
                if calls["n"] == 1:
                    return False
            return emit(kind, *args, **kwargs)

        warnings: list[str] = []
        skipped: list[dict] = []
        record = {"superseded": ids["jun"], "supersedes_by": ids["mar"]}
        with monkeypatch.context() as scope:
            scope.setattr(sdk, "_emit_event", rejecting)
            apply_supersessions(
                sdk._get_proj(), sdk, [record, record],
                session_id="session-abort-denial",
                warn=warnings.append, skipped=skipped,
            )
        assert any("journal rejected" in item["reason"] for item in skipped)
        assert allowance_gate.cache_fold_skipped_denial() is denial
        assert not allowance_gate.has_cache_fold_denial()
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert _replay_snapshot(sdk, ids) == before
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]), (ids["mar"], ids["jan"]),
    }


@pytest.mark.parametrize("late", [False, True])
def test_nand_and_input_follow_chronological_hops(journal, late):
    sdk, directory = journal
    jan, mar, jun = [_ingest_claim(sdk, k) for k in ("jan", "mar", "jun")]
    op = sdk._create_operator("NAND", jun, [jan], direction="<->")["id"]

    def slots():
        return sorted(tuple(r) for r in sdk._get_proj().g.query(
            "MATCH (o:Point {id:$op})-[r]-(p:Point) RETURN type(r),r.idx,p.id",
            params={"op": op},
        ).result_set)

    if late:
        _fold(sdk, (jan, jun))
        _fold(sdk, (jun, mar))
    else:
        _fold(sdk, (jan, mar))
        _fold(sdk, (mar, jun))
    expected = [("INPUT", 0, jun), ("INPUT", 1, mar), ("NAND", 0, jun), ("NAND", 1, mar)]
    assert slots() == expected
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert slots() == expected


def test_join_both_histories(sdk):
    jan, feb, mar, jun = [_ingest_claim(sdk, k) for k in _CHRONO]
    _fold(sdk, (jan, jun), (feb, mar))
    _fold(sdk, (jun, mar))
    _assert_converged(sdk, dict(zip(_CHRONO, (jan, feb, mar, jun), strict=True)))


def test_same_payload_shared_predecessor_resolves_current_lineage(sdk):
    jan, mar, jun = [_ingest_claim(sdk, k) for k in ("jan", "mar", "jun")]
    _fold(sdk, (jan, jun), (jan, mar))
    assert _corrects_edges(sdk, [jan, mar, jun]) == {(jun, mar), (mar, jan)}
    assert [_props(sdk, p)["status"] for p in (jan, mar, jun)] == ["superseded", "superseded", "live"]


def test_unverified_document_never_falls_back_to_predecessor(sdk):
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) SET s.contentHash='changed'",
        params={"url": _EVENTS["jun"]["url"]},
    )
    assert sdk._raw_entry_for_point(ids["jun"]) is None
    assert sdk._raw_entry_for_point(ids["jan"])["source_id"] == _EVENTS["jan"]["url"]


def test_hidden_reference_source_cannot_ground_visible_target(sdk):
    """Hidden evidence attached to a visible Point must not change its band."""
    jan, mar = _ingest_claim(sdk, "jan"), _ingest_claim(sdk, "mar")
    hidden_url = "https://hidden.example.test/grounding"
    sdk.register_source(hidden_url, "document", tier="T0",
                        contentHash="hidden-hash", sourceDate="2026-01-01")
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$p}), (s:Source {url:$u}) MERGE (s)-[:references]->(p)",
        params={"p": jan, "u": hidden_url},
    )
    visible = frozenset({jan, mar, _EVENTS["jan"]["url"], _EVENTS["mar"]["url"]})
    with ep_visibility_scope(visible):
        _fold(sdk, (jan, mar))
        assert _props(sdk, jan)["status"] == "superseded"
        assert _props(sdk, mar)["status"] == "live"


def test_changed_source_date_cannot_reverse_winner(sdk):
    jun, jan = [_ingest_claim(sdk, k, dated=False) for k in ("jun", "jan")]
    jan_hash = hashlib.sha256(
        Path(_EVENTS["jan"]["path"]).read_text().encode()).hexdigest()
    sdk.register_source(_EVENTS["jan"]["url"], "document", tier="T4",
                        sourceDate="2026-07-01", contentHash=jan_hash,
                        title="January re-registered")
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.sourceDate",
        params={"url": _EVENTS["jan"]["url"]}).result_set
    assert rows[0][0] == _EVENTS["jan"]["date"]
    _fold(sdk, (jun, jan))
    assert _props(sdk, jun)["status"] == "live"
    assert _props(sdk, jan)["status"] == "superseded"
    assert _corrects_edges(sdk, [jun, jan]) == {(jun, jan)}


def test_inherited_predecessor_sources_never_weight_a_sourceless_winner(sdk):
    a_urls = [f"https://session.example.test/a-{i}" for i in range(3)]
    for url in a_urls:
        sdk.register_source(url, "agentSession", tier="T4",
                            contentHash=f"ah-{url}", sourceDate="2026-01-01")
    a = sdk._create_point(
        "statement", "Acme renewal price is $1000/mo",
        id=point_content_id("Acme renewal price is $1000/mo"),
        extractedFrom=a_urls, validFrom="2026-01-15",
    )["id"]
    b = sdk._create_point(
        "statement", "Acme renewal price is $1400/mo",
        id=point_content_id("Acme renewal price is $1400/mo"),
        validFrom="2026-03-15",
    )["id"]
    _fold(sdk, (a, b))
    inherited = sdk._get_proj().g.query(
        "MATCH (:Point {id:$b})-[:extractedFrom]->(s:Source) RETURN count(s)",
        params={"b": b}).result_set
    assert inherited[0][0] == 3
    strong_url = "https://strong.example.test/c"
    sdk.register_source(strong_url, "document", tier="T0",
                        contentHash="strong-hash", sourceDate="2026-02-01")
    c = sdk._create_point(
        "statement", "Acme renewal price is $1200/mo",
        id=point_content_id("Acme renewal price is $1200/mo"),
        extractedFrom=[strong_url], validFrom="2026-02-15",
    )["id"]
    _fold(sdk, (b, c))
    props = _props(sdk, c)
    assert props.get("supersessionBand") == "unverified_challenge"
    assert json.loads(props.get("supersessionSources") or "[]") == []
    assert _props(sdk, b)["status"] == "live"


def test_dedup_folded_multi_source_claim_keeps_its_evidence(sdk):
    a_url = "https://a.example.test/1"
    b_url = "https://b.example.test/2"
    x_url = "https://x.example.test/1"
    sdk.register_source(a_url, "document", tier="T4",
                        contentHash="ha", sourceDate="2026-01-01")
    sdk.register_source(b_url, "document", tier="T4",
                        contentHash="hb", sourceDate="2026-02-01")
    sdk.register_source(x_url, "document", tier="T4",
                        contentHash="hx", sourceDate="2026-01-01")
    x = sdk._create_point(
        "statement", "Acme renewal price is $100/mo", id="pt_old_x",
        extractedFrom=x_url, validFrom="2026-01-15",
    )["id"]
    chal = sdk._create_point(
        "statement", "Acme renewal price is $200/mo", id="pt_chal_p",
        extractedFrom=a_url, validFrom="2026-03-15",
    )["id"]
    sdk._create_point(
        "statement", "Acme renewal price is $200/mo",
        extractedFrom=[b_url],
    )
    props = _props(sdk, chal)
    assert props.get("extractedFrom") == a_url
    assert set(props.get("extractedFromAll") or []) == {a_url, b_url}
    assert {p[0] for p in props.get("sourceVersionTransit") or []} == {a_url, b_url}
    _fold(sdk, (x, chal))
    assert _props(sdk, chal)["status"] == "live"
    assert _props(sdk, x)["status"] == "superseded"


def test_variant_source_url_spelling_still_resolves_evidence_clock(sdk):
    """A Point's raw extractedFrom spelling may normalize to the stored Source
    URL; the evidence clock must resolve that Source, not refuse reconciliation."""
    variant = "https://EXAMPLE.example.test/doc/"
    canonical = "https://example.example.test/doc"
    sdk.register_source(canonical, "document", tier="T4",
                        contentHash="hash-variant", sourceDate="2026-01-15")
    new_url = "https://example.example.test/new"
    sdk.register_source(new_url, "document", tier="T4",
                        contentHash="hash-new", sourceDate="2026-03-15")
    old = sdk._create_point(
        "statement", "Variant source claim", id="pt_variant_old",
        extractedFrom=variant, dedup=False,
    )["id"]
    new = sdk._create_point(
        "statement", "Newer variant claim", id="pt_variant_new",
        extractedFrom=new_url, dedup=False,
    )["id"]
    applied = apply_supersessions(
        sdk._get_proj(), sdk,
        [{"superseded": old, "supersedes_by": new}],
        session_id="session-variant",
    )
    assert applied == 1
    assert _props(sdk, old)["status"] == "superseded"
    assert _props(sdk, old)["validTo"] == "2026-03-15"
    stored, = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.url",
        params={"url": canonical},
    ).result_set
    assert stored  # the Source is stored under its canonical spelling


def test_multi_record_batch_keeps_unscoped_denial_for_every_record(journal):
    """One unscoped denial must deny the cache fold for every record in the
    same apply_supersessions batch, not only the first."""
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    before = _replay_snapshot(sdk, ids)
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    try:
        record = {"superseded": ids["jun"], "supersedes_by": ids["mar"]}
        apply_supersessions(
            sdk._get_proj(), sdk, [record, record],
            session_id="session-multi-denial",
        )
        assert not allowance_gate.has_cache_fold_denial()
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert _replay_snapshot(sdk, ids) == before
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _corrects_edges(sdk, list(ids.values())) == {
        (ids["jun"], ids["mar"]), (ids["mar"], ids["jan"]),
    }


def test_invalidated_point_without_source_hash_keeps_resident_pointer(sdk):
    url = "https://legacy.example.test/doc"
    sdk.register_source(url, "document", tier="T4", sourceDate="2026-01-15")
    old = sdk._create_point(
        "statement", "Legacy document claim", id="pt_legacy_doc",
        extractedFrom=url, validFrom="2026-01-15", dedup=False,
    )["id"]
    new = sdk._create_point(
        "statement", "Replacement claim", id="pt_legacy_repl",
        validFrom="2026-03-15", dedup=False,
    )["id"]
    assert sdk._raw_entry_for_point(old)["source_id"] == url
    sdk._invalidate_point(old, new)
    after = sdk._raw_entry_for_point(old)
    assert after is not None
    assert after["source_id"] == url


def test_historical_point_resolves_canonical_variant_source_pointer(sdk):
    variant = "https://HISTORY.example.test/doc/"
    canonical = "https://history.example.test/doc"
    sdk.register_source(canonical, "document", tier="T4",
                        contentHash="hash-history", sourceDate="2026-01-15")
    new_url = "https://history.example.test/new"
    sdk.register_source(new_url, "document", tier="T4",
                        contentHash="hash-history-new", sourceDate="2026-03-15")
    old = sdk._create_point(
        "statement", "Historical variant claim", id="pt_hist_variant",
        extractedFrom=variant, validFrom="2026-01-15", dedup=False,
    )["id"]
    new = sdk._create_point(
        "statement", "Historical variant successor", id="pt_hist_successor",
        extractedFrom=new_url, validFrom="2026-03-15", dedup=False,
    )["id"]
    _fold(sdk, (old, new))
    entry = sdk._raw_entry_for_point(old)
    assert entry is not None
    assert entry["source_id"] == canonical


def test_journalless_denial_refuses_with_quota_not_journal_error(sdk):
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    warnings: list[str] = []
    skipped: list[dict] = []
    try:
        applied = apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": ids["jun"], "supersedes_by": ids["mar"]}],
            session_id="session-journalless-denial",
            warn=warnings.append, skipped=skipped,
        )
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert applied == 0
    reason = skipped[0]["reason"]
    assert "journal rejected" not in reason
    assert "test cap" in reason



def test_legacy_fallback_ignores_predecessor_refs_in_accumulated(sdk):
    """A historical point with no version carrier must resolve its own scalar
    ref even when extractedFromAll carries a transferred predecessor's link."""
    own = "https://z-own.example.test/doc"
    predecessor = "https://a-pred.example.test/doc"
    folded = "https://m-fold.example.test/doc"
    for url in (own, predecessor, folded):
        sdk.register_source(url, "document", tier="T4", sourceDate="2026-01-15")
    old = sdk._create_point(
        "statement", "Legacy mixed ref claim", id="pt_legacy_mixed",
        extractedFrom=own, validFrom="2026-01-15", dedup=False,
    )["id"]
    replacement = sdk._create_point(
        "statement", "Legacy mixed replacement", id="pt_legacy_mixed_repl",
        validFrom="2026-03-15", dedup=False,
    )["id"]
    g = sdk._get_proj().g
    for url in (predecessor, folded):
        g.query(
            "MATCH (p:Point {id:$p}), (s:Source {url:$u}) "
            "MERGE (p)-[:extractedFrom]->(s)",
            params={"p": old, "u": url},
        )
    g.query(
        "MATCH (p:Point {id:$p}) SET p.extractedFromAll = $all",
        params={"p": old, "all": [predecessor, own, folded]},
    )
    sdk._invalidate_point(old, replacement)
    entry = sdk._raw_entry_for_point(old)
    assert entry is not None
    assert entry["source_id"] == own


def test_unscoped_denial_holds_across_fallback_record_in_batch(sdk):
    """A fallback (non-temporal) record must not consume the batch's denial
    before a later temporal record in the same apply_supersessions call."""
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    a = sdk._create_point(
        "statement", "Fallback dated claim", id="pt_fallback_a",
        validFrom="2026-01-15", dedup=False,
    )["id"]
    u = sdk._create_point(
        "statement", "Fallback undated claim", id="pt_fallback_u",
        dedup=False,
    )["id"]
    c = sdk._create_point(
        "statement", "Fallback june claim", id="pt_fallback_c",
        validFrom="2026-06-15", dedup=False,
    )["id"]
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    warnings: list[str] = []
    skipped: list[dict] = []
    try:
        apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": a, "supersedes_by": u},
             {"superseded": a, "supersedes_by": c}],
            session_id="session-fallback-denial",
            warn=warnings.append, skipped=skipped,
        )
        assert not allowance_gate.has_cache_fold_denial()
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert _props(sdk, a)["status"] == "live"
    assert not _corrects_edges(sdk, [a, c])


def test_equal_instant_new_claim_in_unrelated_chain_follows_explicit_direction(sdk):
    """A successor already chained to an unrelated claim must not invert the
    record's explicit old->new direction at an equal evidence instant."""
    proj = sdk._get_proj()
    a = sdk._create_point(
        "statement", "Equal unrelated a", id="pt_aaaa0001",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    x = sdk._create_point(
        "statement", "Equal unrelated x", id="pt_xxxx0001",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    z = sdk._create_point(
        "statement", "Equal unrelated z", id="pt_zzzz0001",
        validFrom="2026-04-01", dedup=False,
    )["id"]
    apply_supersessions(
        proj, sdk, [{"superseded": a, "supersedes_by": x}],
        session_id="session-eq-unrelated-1",
    )
    applied = apply_supersessions(
        proj, sdk, [{"superseded": z, "supersedes_by": x}],
        session_id="session-eq-unrelated-2",
    )
    assert applied == 1
    assert _props(sdk, x)["status"] == "live"
    assert _props(sdk, z)["status"] == "superseded"
    assert _props(sdk, a)["status"] == "superseded"
    assert _corrects_edges(sdk, [a, x, z]) == {(x, a), (a, z)}


def test_refused_denied_supersession_leaves_no_pointsuperseded_event(sdk):
    """A refused (journalless) denied supersession must not leave a durable
    PointSuperseded change-feed row announcing a transition that never landed."""
    from tortoise import allowance_gate
    from tortoise.allowance_gate import CacheFoldDenial

    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")

    def superseded_events() -> int:
        rows = sdk._get_proj().g.query(
            "MATCH (e:GraphEvent) WHERE e.type = 'PointSuperseded' RETURN count(e)",
        ).result_set
        return rows[0][0] if rows else 0

    before = superseded_events()
    denial = CacheFoldDenial("graph_storage_mb", 201., 150., 100., False, "test cap")
    token = allowance_gate._CACHE_FOLD_DENIED.set(denial)
    warnings: list[str] = []
    skipped: list[dict] = []
    try:
        applied = apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": ids["jun"], "supersedes_by": ids["mar"]}],
            session_id="session-journalless-denial-events",
            warn=warnings.append, skipped=skipped,
        )
    finally:
        allowance_gate._CACHE_FOLD_DENIED.reset(token)
        allowance_gate.clear_cache_fold_skipped()
    assert applied == 0
    assert superseded_events() == before


def test_refused_non_denial_supersession_leaves_no_feed_row(journal, monkeypatch):
    """A record-projection refusal must not leave a PointSuperseded feed row
    for a supersession whose journal and graph state never committed."""
    from tortoise.connectors.analytic_base import StaleSourceRevisionError

    sdk, _directory = journal
    old = sdk._create_point(
        "statement", "Refused feed old", id="pt_refused_feed_old",
        validFrom="2026-01-15", dedup=False,
    )["id"]
    new = sdk._create_point(
        "statement", "Refused feed new", id="pt_refused_feed_new",
        validFrom="2026-03-15", dedup=False,
    )["id"]

    def superseded_events() -> int:
        rows = sdk._get_proj().g.query(
            "MATCH (e:GraphEvent) WHERE e.type = 'PointSuperseded' RETURN count(e)",
        ).result_set
        return rows[0][0] if rows else 0

    before = superseded_events()

    def stale(*_args, **_kwargs):
        raise StaleSourceRevisionError("stale source revision")

    with monkeypatch.context() as scope:
        scope.setattr(sdk, "_write_record_projection", stale)
        warnings: list[str] = []
        skipped: list[dict] = []
        applied = apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": old, "supersedes_by": new}],
            session_id="session-refused-feed",
            warn=warnings.append, skipped=skipped,
        )
    assert applied == 0 and skipped
    assert superseded_events() == before
    assert _props(sdk, old)["status"] == "live"


def test_rejected_multi_hop_plan_leaves_no_feed_row(journal, monkeypatch):
    """A plan whose later hop is rejected must not leave the earlier hop's
    PointSuperseded :GraphEvent row behind after the journal rollback."""
    sdk, _directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")

    def superseded_events() -> int:
        rows = sdk._get_proj().g.query(
            "MATCH (e:GraphEvent) WHERE e.type = 'PointSuperseded' RETURN count(e)",
        ).result_set
        return rows[0][0] if rows else 0

    before = superseded_events()
    emit = sdk._emit_event

    def rejecting(kind, *args, **kwargs):
        if kind == "PointSuperseded" and kwargs.get("id") == ids["mar"]:
            return False
        return emit(kind, *args, **kwargs)

    with monkeypatch.context() as scope:
        scope.setattr(sdk, "_emit_event", rejecting)
        assert "journal rejected" in _fold(
            sdk, (ids["jun"], ids["mar"]), refused=True)
    assert superseded_events() == before


def test_undated_lineage_order_independent_and_preserves_explicit_direction(sdk):
    """An undated member already in a lineage must keep its recorded position
    and must not be moved to -inf by a later claim."""
    for arrival in ("du-then-un", "un-then-du"):
        suffix = arrival.replace("-", "_")
        d = sdk._create_point(
            "statement", f"Undated lineage d {suffix}",
            id=f"pt_undated_d_{suffix}", validFrom="2026-02-01", dedup=False,
        )["id"]
        u = sdk._create_point(
            "statement", f"Undated lineage u {suffix}",
            id=f"pt_undated_u_{suffix}", dedup=False,
        )["id"]
        n = sdk._create_point(
            "statement", f"Undated lineage n {suffix}",
            id=f"pt_undated_n_{suffix}", validFrom="2026-06-01", dedup=False,
        )["id"]
        if arrival == "du-then-un":
            _fold(sdk, (d, u))
            _fold(sdk, (u, n))
        else:
            _fold(sdk, (u, n))
            _fold(sdk, (d, u))
        assert _props(sdk, n)["status"] == "live", arrival
        assert _props(sdk, u)["status"] == "superseded", arrival
        assert _props(sdk, d)["status"] == "superseded", arrival
        assert _props(sdk, u)["validTo"] == "2026-06-01", arrival
        assert _corrects_edges(sdk, [d, u, n]) == {
            (u, d), (n, u),
        }, arrival
        assert _props(sdk, d).get("validTo") == "2026-06-01", arrival
        history = sdk.get_historical_knowledge(n, "2027-01-01")
        assert history["status"] == "found", arrival
        assert history["valid_point"]["id"] == n, arrival
        m = sdk._create_point(
            "statement", f"Undated lineage m {suffix}",
            id=f"pt_undated_m_{suffix}", validFrom="2026-08-01", dedup=False,
        )["id"]
        _fold(sdk, (n, m))
        assert _corrects_edges(sdk, [d, u, n, m]) == {
            (u, d), (n, u), (m, n),
        }, arrival
        assert _props(sdk, u)["validTo"] == "2026-06-01", arrival
        assert _props(sdk, m)["status"] == "live", arrival



def test_undated_successor_unparseable_created_at_uses_writer_clock(sdk):
    """An undated successor with an unorderable createdAt must get the same
    normalised #5360 bound as canonical supersession, keeping history readable."""
    from tortoise.search_engine import _created_sort_key

    for arrival in ("du-then-un", "un-then-du"):
        suffix = arrival.replace("-", "_")
        d = sdk._create_point(
            "statement", f"TBD bound d {suffix}",
            id=f"pt_tbd_d_{suffix}", validFrom="2026-02-01", dedup=False,
        )["id"]
        u = sdk._create_point(
            "statement", f"TBD bound u {suffix}",
            id=f"pt_tbd_u_{suffix}", createdAt="not-a-date", dedup=False,
        )["id"]
        n = sdk._create_point(
            "statement", f"TBD bound n {suffix}",
            id=f"pt_tbd_n_{suffix}", validFrom="2026-06-01", dedup=False,
        )["id"]
        if arrival == "du-then-un":
            _fold(sdk, (d, u))
            _fold(sdk, (u, n))
        else:
            _fold(sdk, (u, n))
            _fold(sdk, (d, u))
        assert _created_sort_key(_props(sdk, d)["validTo"])[0] == 0, arrival
        history = sdk.get_historical_knowledge(n, "2027-01-01")
        assert history["status"] == "found", arrival
        assert history["valid_point"]["id"] == n, arrival
        if arrival == "du-then-un":
            settled = _props(sdk, d)["validTo"]
            warnings: list[str] = []
            skipped: list[dict] = []
            applied = apply_supersessions(
                sdk._get_proj(), sdk,
                [{"superseded": d, "supersedes_by": u}],
                session_id="session-tbd-retry",
                warn=warnings.append, skipped=skipped,
            )
            assert applied == 0 and not warnings and not skipped
            assert _props(sdk, d)["validTo"] == settled



def test_dated_backfill_into_undated_historical_member_merges_chronologically(sdk):
    """A dated claim superseding an undated historical member must merge by
    evidence time, not push its whole component over a newer dated claim."""
    u = sdk._create_point(
        "statement", "Undated historical member", id="pt_undated_hist_u",
        dedup=False,
    )["id"]
    n = sdk._create_point(
        "statement", "Dated June winner", id="pt_undated_hist_n",
        validFrom="2026-06-01", dedup=False,
    )["id"]
    x = sdk._create_point(
        "statement", "Dated March backfill", id="pt_undated_hist_x",
        validFrom="2026-03-01", dedup=False,
    )["id"]
    _fold(sdk, (u, n))
    _fold(sdk, (u, x))
    assert _props(sdk, n)["status"] == "live"
    assert _props(sdk, x)["status"] == "superseded"
    assert _props(sdk, u)["status"] == "superseded"
    assert _corrects_edges(sdk, [u, x, n]) == {(n, x), (x, u)}
    assert _props(sdk, x)["validTo"] == "2026-06-01"


def test_dated_backfill_into_chain_with_undated_member_keeps_recorded_order(sdk):
    """An interior undated member keeps its recorded direction when a dated
    claim arrives at a dated boundary."""
    d = sdk._create_point(
        "statement", "Dated February base", id="pt_undated_mid_d",
        validFrom="2026-02-01", dedup=False,
    )["id"]
    u = sdk._create_point(
        "statement", "Undated middle", id="pt_undated_mid_u",
        dedup=False,
    )["id"]
    n = sdk._create_point(
        "statement", "Dated June top", id="pt_undated_mid_n",
        validFrom="2026-06-01", dedup=False,
    )["id"]
    x = sdk._create_point(
        "statement", "Dated March insert", id="pt_undated_mid_x",
        validFrom="2026-03-01", dedup=False,
    )["id"]
    _fold(sdk, (d, u))
    _fold(sdk, (u, n))
    _fold(sdk, (d, x))
    assert _props(sdk, n)["status"] == "live"
    assert _props(sdk, u)["status"] == "superseded"
    assert _props(sdk, d)["status"] == "superseded"
    # Recorded direction u -> d is preserved; dated x (Mar) inserts before n (Jun).
    assert _corrects_edges(sdk, [d, u, n, x]) == {(n, x), (x, u), (u, d)}
    assert _props(sdk, u)["validTo"] == "2026-03-01"
    assert _props(sdk, x)["validTo"] == "2026-06-01"



def test_undated_successor_branch_preserves_dated_cross_component_order(sdk):
    """A dated claim joining an undated successor's chain must still sort by
    evidence time against the other dated member, never invert its window."""
    from tortoise.search_engine import _created_sort_key

    v = sdk._create_point(
        "statement", "Undated merge v", id="pt_undated_merge_v",
        validFrom="2026-12-01", dedup=False,
    )["id"]
    u = sdk._create_point(
        "statement", "Undated merge u", id="pt_undated_merge_u",
        dedup=False,
    )["id"]
    x = sdk._create_point(
        "statement", "Undated merge x", id="pt_undated_merge_x",
        validFrom="2026-12-15", dedup=False,
    )["id"]
    _fold(sdk, (v, u))
    _fold(sdk, (x, u))
    assert _props(sdk, u)["status"] == "live"
    assert _props(sdk, v)["status"] == "superseded"
    assert _props(sdk, x)["status"] == "superseded"
    assert _corrects_edges(sdk, [v, u, x]) == {(x, v), (u, x)}
    for pid in (v, x):
        props = _props(sdk, pid)
        start, end = props.get("validFrom"), props.get("validTo")
        if start and end and _created_sort_key(start)[0] == 0 and _created_sort_key(end)[0] == 0:
            assert _created_sort_key(start) <= _created_sort_key(end), (pid, props)


def test_conflicting_recorded_edge_defers_to_evidence_time(sdk):
    """A recorded CORRECTS direction that contradicts evidence dates must not
    keep an older dated claim live when reconciliation runs on the lineage."""
    jan, jun = [_ingest_claim(sdk, k, dated=False) for k in ("jan", "jun")]
    mar = _ingest_claim(sdk, "mar", dated=False)
    # Arrival-order canonical supersede records the wrong direction jan->jun
    # and terminalizes jun even though June is the newest evidence date.
    sdk.supersede_knowledge(jun, jan)
    # Evidence-time ordering puts jun (Jun) on top; it is already terminal
    # from the wrong canonical record, so reconciliation refuses rather than
    # silently reinstating the older mar (Mar) as the live winner.
    reason = _fold(sdk, (jan, mar), refused=True)
    assert "no live winner" in reason
    assert _props(sdk, jun)["status"] == "superseded"
    assert _props(sdk, mar)["status"] == "live"


def test_dated_successor_does_not_invert_undated_boundary_component(sdk):
    """An undated boundary with a newer dated member must not be forced above
    that member by an older dated successor (live winner stays the newest)."""
    a = sdk._create_point(
        "statement", "Dated August base", id="pt_aug_base",
        validFrom="2026-08-01", dedup=False,
    )["id"]
    v = sdk._create_point(
        "statement", "Undated boundary", id="pt_undated_boundary_v",
        dedup=False,
    )["id"]
    b = sdk._create_point(
        "statement", "Dated February backfill", id="pt_feb_backfill",
        validFrom="2026-02-01", dedup=False,
    )["id"]
    _fold(sdk, (a, v))
    _fold(sdk, (v, b))
    assert _props(sdk, v)["status"] == "live"
    assert _props(sdk, b)["status"] == "superseded"
    assert _props(sdk, a)["status"] == "superseded"
    assert _props(sdk, b)["validTo"] == "2026-08-01"
    assert _corrects_edges(sdk, [a, v, b]) == {(a, b), (v, a)}
    history = sdk.get_historical_knowledge(b, "2026-09-01")
    assert history["status"] != "ambiguous"



def test_redundant_undated_supersession_orders_converge(sdk):
    """A redundant transitive record with an undated member must not let
    arrival order reverse the explicit direction."""
    for n, arrival in enumerate((
            ("au", "uc", "ac"), ("uc", "ac", "au"), ("ac", "au", "uc"))):
        a = sdk._create_point(
            "statement", f"Redundant undated a {n}",
            id=f"pt_redundant_a_{n}", validFrom="2026-01-15", dedup=False,
        )["id"]
        u = sdk._create_point(
            "statement", f"Redundant undated u {n}",
            id=f"pt_redundant_u_{n}", dedup=False,
        )["id"]
        c = sdk._create_point(
            "statement", f"Redundant undated c {n}",
            id=f"pt_redundant_c_{n}", validFrom="2026-06-15", dedup=False,
        )["id"]
        records = {"au": (a, u), "uc": (u, c), "ac": (a, c)}
        for key in arrival:
            old, new = records[key]
            warnings: list[str] = []
            skipped: list[dict] = []
            apply_supersessions(
                sdk._get_proj(), sdk,
                [{"superseded": old, "supersedes_by": new}],
                session_id="session-redundant",
                warn=warnings.append, skipped=skipped,
            )
            assert not warnings and not skipped, (arrival, key, warnings, skipped)
        assert _props(sdk, c)["status"] == "live", arrival
        assert _props(sdk, u)["status"] == "superseded", arrival
        assert _props(sdk, a)["status"] == "superseded", arrival
        assert _props(sdk, u)["validTo"] == "2026-06-15", arrival
        assert _corrects_edges(sdk, [a, u, c]) == {
            (c, u), (u, a),
        }, arrival



def test_all_undated_redundant_supersessions_converge(sdk):
    """All-undated transitive supersessions must converge to the same chain
    regardless of which order the records arrive in."""
    for n, arrival in enumerate(itertools.permutations(("au", "uc", "ac"))):
        # Create in reverse chain order so creation time cannot encode the
        # final explicit chain.
        c = sdk._create_point(
            "statement", f"All undated c {n}",
            id=f"pt_all_undated_c_{n}", dedup=False,
        )["id"]
        u = sdk._create_point(
            "statement", f"All undated u {n}",
            id=f"pt_all_undated_u_{n}", dedup=False,
        )["id"]
        a = sdk._create_point(
            "statement", f"All undated a {n}",
            id=f"pt_all_undated_a_{n}", dedup=False,
        )["id"]
        records = {"au": (a, u), "uc": (u, c), "ac": (a, c)}
        for key in arrival:
            old, new = records[key]
            warnings: list[str] = []
            skipped: list[dict] = []
            apply_supersessions(
                sdk._get_proj(), sdk,
                [{"superseded": old, "supersedes_by": new}],
                session_id="session-all-undated-redundant",
                warn=warnings.append, skipped=skipped,
            )
            assert not warnings and not skipped, (arrival, key, warnings, skipped)
        assert _props(sdk, c)["status"] == "live", arrival
        assert _props(sdk, u)["status"] == "superseded", arrival
        assert _props(sdk, a)["status"] == "superseded", arrival
        assert _corrects_edges(sdk, [a, u, c]) == {
            (c, u), (u, a),
        }, arrival


@pytest.mark.parametrize("successor_dated", [False, True])
def test_unknown_valid_to_precision_is_not_overwritten(sdk, successor_dated):
    """A point whose end was explicitly declared undatable keeps validTo=None
    and validToPrecision='unknown' through later reconciliation."""
    old = sdk._create_point(
        "statement", f"Unknown end old {successor_dated}",
        id=f"pt_unknown_end_old_{successor_dated}",
        validFrom="2026-01-15", dedup=False,
    )["id"]
    kw = {"validFrom": "2026-02-01"} if successor_dated else {}
    new = sdk._create_point(
        "statement", f"Unknown end new {successor_dated}",
        id=f"pt_unknown_end_new_{successor_dated}",
        dedup=False, **kw,
    )["id"]
    sdk._supersede_point(old, new, valid_to_precision="unknown")
    assert _props(sdk, old).get("validTo") is None
    assert _props(sdk, old)["validToPrecision"] == "unknown"
    x = sdk._create_point(
        "statement", f"Unknown end x {successor_dated}",
        id=f"pt_unknown_end_x_{successor_dated}",
        validFrom="2026-03-15", dedup=False,
    )["id"]
    warnings: list[str] = []
    skipped: list[dict] = []
    apply_supersessions(
        sdk._get_proj(), sdk,
        [{"superseded": old, "supersedes_by": x}],
        session_id="session-unknown-end",
        warn=warnings.append, skipped=skipped,
    )
    assert not warnings and not skipped, (warnings, skipped)
    props = _props(sdk, old)
    assert props.get("validTo") is None
    assert props["validToPrecision"] == "unknown"


def test_undated_successor_of_terminal_dated_claim_keeps_settled_window(sdk):
    """An undated successor arriving over an already-terminal dated claim must
    not extend the predecessor's bound past its settled dated successor."""
    b = sdk._create_point(
        "statement", "Dated June base", id="pt_win_b",
        validFrom="2025-06-01", dedup=False,
    )["id"]
    c = sdk._create_point(
        "statement", "Dated September top", id="pt_win_c",
        validFrom="2025-09-01", dedup=False,
    )["id"]
    u = sdk._create_point(
        "statement", "Undated late successor", id="pt_win_u",
        createdAt="2026-12-28T00:00:00Z", dedup=False,
    )["id"]
    _fold(sdk, (b, c))
    _fold(sdk, (b, u))
    assert _props(sdk, c)["status"] == "live"
    assert _props(sdk, b)["validTo"] == "2025-09-01"
    assert sdk.get_historical_knowledge(c, "2025-10-01")["status"] != "ambiguous"

    # The bound must never invert even when the writer clock is earlier than
    # the base's own start.
    b2 = sdk._create_point(
        "statement", "Dated December base", id="pt_win_b2",
        validFrom="2026-12-31", dedup=False,
    )["id"]
    c2 = sdk._create_point(
        "statement", "Dated March top", id="pt_win_c2",
        validFrom="2027-03-01", dedup=False,
    )["id"]
    u2 = sdk._create_point(
        "statement", "Undated early successor", id="pt_win_u2",
        createdAt="2026-12-28T00:00:00Z", dedup=False,
    )["id"]
    _fold(sdk, (b2, c2))
    reason = _fold(sdk, (b2, u2), refused=True)
    assert "inverted window" in reason
    assert _props(sdk, c2)["status"] == "live"
    assert _props(sdk, b2)["validTo"] == "2027-03-01"


def test_undated_successor_bound_stays_monotone_across_arrival_orders(sdk):
    """An undated successor derives its bound from its own createdAt, capped at
    the next dated hop, so all arrival orders converge with monotone windows."""
    for n, order in enumerate(itertools.permutations(("ab", "bu", "uc"))):
        a = sdk._create_point(
            "statement", f"Monotone a {n}", id=f"pt_mono_a_{n}",
            validFrom="2025-01-01", validFromPrecision="month", dedup=False,
        )["id"]
        u = sdk._create_point(
            "statement", f"Monotone u {n}", id=f"pt_mono_u_{n}",
            createdAt="2025-05-01T00:00:00Z", dedup=False,
        )["id"]
        c = sdk._create_point(
            "statement", f"Monotone c {n}", id=f"pt_mono_c_{n}",
            validFrom="2025-09-01", validFromPrecision="month", dedup=False,
        )["id"]
        records = {"ab": (a, c), "bu": (a, u), "uc": (u, c)}
        for key in order:
            old, new = records[key]
            warnings: list[str] = []
            skipped: list[dict] = []
            apply_supersessions(
                sdk._get_proj(), sdk,
                [{"superseded": old, "supersedes_by": new}],
                session_id="session-monotone",
                warn=warnings.append, skipped=skipped,
            )
            assert not warnings and not skipped, (order, key, warnings, skipped)
        props = _props(sdk, a)
        assert props["validTo"].startswith("2025-05-01"), (order, props)
        assert _props(sdk, u)["validTo"] == "2025-09-01", order
        assert _props(sdk, c)["status"] == "live", order
        assert _props(sdk, a)["status"] == "superseded", order
        assert sdk.get_historical_knowledge(c, "2025-06-01")["status"] != "ambiguous"

    # A dated claim inserted after the undated member keeps bounds monotone.
    b = sdk._create_point(
        "statement", "Monotone insert b", id="pt_mono_i_b",
        validFrom="2025-06-01", dedup=False,
    )["id"]
    c = sdk._create_point(
        "statement", "Monotone insert c", id="pt_mono_i_c",
        validFrom="2025-09-01", dedup=False,
    )["id"]
    u = sdk._create_point(
        "statement", "Monotone insert u", id="pt_mono_i_u",
        createdAt="2026-12-28T00:00:00Z", dedup=False,
    )["id"]
    d = sdk._create_point(
        "statement", "Monotone insert d", id="pt_mono_i_d",
        validFrom="2025-08-01", dedup=False,
    )["id"]
    _fold(sdk, (b, c))
    _fold(sdk, (b, u))
    _fold(sdk, (u, d))
    assert _props(sdk, b)["validTo"] == "2025-08-01"
    assert _props(sdk, u)["validTo"] == "2025-08-01"
    assert _props(sdk, d)["validTo"] == "2025-09-01"
    assert sdk.get_historical_knowledge(c, "2025-08-15")["status"] != "ambiguous"



def test_revival_patch_survives_source_date_validfrom_patch(sdk):
    """A revived top whose evidence clock comes from :Source.sourceDate must
    keep its live status and cleared window after reconciliation."""
    b = sdk._create_point(
        "statement", "Source-date revival claim", id="pt_revival_b",
        extractedFrom="https://revival.example.test/source", dedup=False,
    )["id"]
    sdk.register_source(
        "https://revival.example.test/source", "document",
        tier="T4", sourceDate="2026-06-01", contentHash="revival-hash",
    )
    x = sdk._create_point(
        "statement", "Revival undated claim", id="pt_revival_x", dedup=False,
    )["id"]
    _fold(sdk, (b, x))
    _fold(sdk, (x, b))
    b_props = _props(sdk, b)
    assert b_props["status"] == "live", b_props
    assert b_props.get("outdated") in (None, False), b_props
    assert b_props.get("validTo") is None, b_props
    assert _props(sdk, x)["status"] == "superseded"


def test_revival_cycle_replay_prunes_corrects_and_keeps_moved_edges(journal):
    """A revival that reverses a recorded supersede must replay to the same
    acyclic CORRECTS chain and carry its explicit-destination moved edge."""
    sdk, directory = journal
    sdk.create_entity(
        "object", "Revival Descriptor Target", objectKind="core:Project")
    b = sdk._create_point(
        "statement", "Revival cycle newer claim", id="pt_revcycle_b",
        validFrom="2026-02-15", dedup=False,
    )["id"]
    x = sdk._create_point(
        "statement", "Revival cycle older claim", id="pt_revcycle_x",
        aboutEntities=["Revival Descriptor Target"], dedup=False,
    )["id"]
    _fold(sdk, (b, x))
    _fold(sdk, (x, b))

    def counts():
        g = sdk._get_proj().g
        return {
            pid: g.query(
                "MATCH (:Point {id:$p})-[:aboutObject]->(:Object) "
                "RETURN count(*)",
                params={"p": pid},
            ).result_set[0][0]
            for pid in (b, x)
        }

    assert _props(sdk, b)["status"] == "live"
    assert _props(sdk, x)["status"] == "superseded"
    assert _corrects_edges(sdk, [b, x]) == {(b, x)}
    assert counts() == {b: 1, x: 0}
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _corrects_edges(sdk, [b, x]) == {(b, x)}
    assert counts() == {b: 1, x: 0}


def test_structural_descriptors_only_for_transferred_owner(journal):
    """A structural descriptor must be emitted only for the pending owner that
    live actually transfers, never for edges resident on other lineage nodes."""
    sdk, directory = journal
    ids, _, _ = _ingest_sequence(sdk, ("jan", "jun"))
    ids["mar"] = _ingest_claim(sdk, "mar")
    target = sdk.create_entity(
        "object", "Descriptor Target", objectKind="core:Project"
    )["node"]["id"]
    g = sdk._get_proj().g
    g.query(
        "MATCH (p:Point {id:$p}), (e:Object {id:$e}) "
        "MERGE (p)-[:aboutObject]->(e)",
        params={"p": ids["jan"], "e": target},
    )
    # Insert a late claim; reconciliation runs with pending owner mar (no
    # structural edge) while jan still holds a resident aboutObject edge.
    _fold(sdk, (ids["jun"], ids["mar"]))
    lines = [json.loads(line) for line in
             (directory / "events.jsonl").read_text().splitlines() if line.strip()]
    phantom = [
        event for event in lines
        if event.get("type") == "DirectEdgeRepoint"
        and event.get("edge_type") == "aboutObject"
        and event.get("src") == ids["jan"]
    ]
    assert phantom == []


def test_four_claim_redundant_orders_converge():
    """A 4-claim mixed dated/undated redundant set must converge to one chain
    and bound set across all 24 arrival orders."""
    def run_mixed(order):
        directory = tempfile.mkdtemp(prefix="tortoise_17493_perm_")
        client = TortoiseSDK(os.path.join(directory, "test.db"))
        try:
            proj = client._get_proj()
            a = client._create_point(
                "statement", "perm a", id="pt_perm_a",
                validFrom="2025-01-01", confidence=0.9, dedup=False)["id"]
            u1 = client._create_point(
                "statement", "perm u1", id="pt_perm_u1",
                createdAt="2025-05-01T00:00:00Z", dedup=False)["id"]
            u2 = client._create_point(
                "statement", "perm u2", id="pt_perm_u2",
                createdAt="2025-08-01T00:00:00Z", dedup=False)["id"]
            c = client._create_point(
                "statement", "perm c", id="pt_perm_c",
                validFrom="2025-09-01", dedup=False)["id"]
            records = {"au1": (a, u1), "u1u2": (u1, u2),
                       "u2c": (u2, c), "ac": (a, c)}
            for key in order:
                old, new = records[key]
                warnings, skipped = [], []
                apply_supersessions(
                    proj, client,
                    [{"superseded": old, "supersedes_by": new}],
                    session_id="session-perm", warn=warnings.append,
                    skipped=skipped)
                assert not warnings and not skipped, (order, key, warnings, skipped)
            node_states = tuple(
                (pid, _props(client, pid).get("status"),
                 _props(client, pid).get("validTo"),
                 _props(client, pid).get("validToPrecision"),
                 _props(client, pid).get("supersessionRatio"),
                 _props(client, pid).get("supersessionLockedIn"),
                 _props(client, pid).get("supersessionPriorStatus"),
                 _props(client, pid).get("supersessionPriorConfidence"),
                 _props(client, pid).get("supersessionPriorAlpha"),
                 _props(client, pid).get("supersessionPriorBeta"),
                 _props(client, pid).get("confidence"),
                 _props(client, pid).get("outdated"))
                for pid in sorted((a, u1, u2, c))
            )
            return (
                _props(client, a)["validTo"],
                _corrects_edges(client, [a, u1, u2, c]),
                _props(client, c)["status"],
                node_states,
            )
        finally:
            client.close()
            shutil.rmtree(directory, ignore_errors=True)

    reference = None
    for order in itertools.permutations(("au1", "u1u2", "u2c", "ac")):
        state = run_mixed(order)
        if reference is None:
            reference = state
        assert state == reference, (order, state, reference)
    assert reference[0].startswith("2025-05-01")
    assert reference[2] == "live"


def test_all_undated_revival_clears_supersession_decision_fields():
    """A revived live top carries the same cleared decision state regardless of
    which arrival order built the chain."""
    def run_all_undated(order):
        directory = tempfile.mkdtemp(prefix="tortoise_17493_revive_")
        client = TortoiseSDK(os.path.join(directory, "test.db"))
        try:
            proj = client._get_proj()
            c = client._create_point(
                "statement", "rev c", id="pt_rev_c",
                createdAt="2025-01-01T00:00:00Z", dedup=False)["id"]
            u = client._create_point(
                "statement", "rev u", id="pt_rev_u",
                createdAt="2025-02-01T00:00:00Z", dedup=False)["id"]
            a = client._create_point(
                "statement", "rev a", id="pt_rev_a",
                createdAt="2025-03-01T00:00:00Z", dedup=False)["id"]
            records = {"au": (a, u), "uc": (u, c), "ac": (a, c)}
            for key in order:
                old, new = records[key]
                warnings, skipped = [], []
                apply_supersessions(
                    proj, client,
                    [{"superseded": old, "supersedes_by": new}],
                    session_id="session-revive", warn=warnings.append,
                    skipped=skipped)
                assert not warnings and not skipped, (order, key, warnings, skipped)
            props = _props(client, c)
            assert props["status"] == "live"
            assert props.get("supersessionCandidateId") is None
            node_states = tuple(
                (pid, _props(client, pid).get("status"),
                 _props(client, pid).get("supersessionCandidateId"),
                 _props(client, pid).get("supersessionBand"),
                 _props(client, pid).get("supersessionChallengeId"),
                 _props(client, pid).get("supersessionLLR"),
                 _props(client, pid).get("supersessionTargetId"),
                 _props(client, pid).get("supersessionLockedIn"),
                 _props(client, pid).get("supersessionLockedInBy"),
                 _props(client, pid).get("supersessionPriorStatus"),
                 _props(client, pid).get("confidence"),
                 _props(client, pid).get("posterior_alpha"),
                 _props(client, pid).get("posterior_beta"),
                 _props(client, pid).get("outdated"))
                for pid in sorted((a, u, c))
            )
            return (
                _corrects_edges(client, [a, u, c]),
                props.get("supersessionBand"),
                props.get("supersessionChallengeId"),
                props.get("supersessionLLR"),
                node_states,
            )
        finally:
            client.close()
            shutil.rmtree(directory, ignore_errors=True)

    reference = None
    for order in itertools.permutations(("au", "uc", "ac")):
        state = run_all_undated(order)
        if reference is None:
            reference = state
        assert state == reference, (order, state, reference)
    assert reference[0] == {("pt_rev_c", "pt_rev_u"), ("pt_rev_u", "pt_rev_a")}
    for row in reference[4]:
        (pid, _st, _cand, _band, _chal, _llr, _tgt, locked, by, prior,
         conf, a_, b_, outdated) = row
        assert locked is False, row
        assert by is None, row
        if pid == "pt_rev_c":
            assert conf is None and a_ is None and b_ is None, row
            assert prior is None, row
            assert outdated is None, row


def test_supersession_transition_uses_actual_old_status_and_lock(sdk):
    old = sdk._create_point(
        "statement", "draft prior status claim", id="pt_draft_prior",
        status="draft", validFrom="2025-01-01", dedup=False)["id"]
    new = sdk._create_point(
        "statement", "draft prior status successor", id="pt_draft_prior_new",
        validFrom="2025-02-01", dedup=False)["id"]
    _fold(sdk, (old, new))
    old_props = _props(sdk, old)
    new_props = _props(sdk, new)
    assert old_props.get("supersessionPriorStatus") == "draft", old_props
    assert old_props.get("supersessionLockedIn") is False
    assert old_props.get("supersessionLockedInBy") is None
    assert new_props.get("supersessionLockedIn") is False


def test_revived_top_restores_pre_supersession_belief():
    """A revived live top restores its saved pre-supersession belief instead of
    keeping revoked vacuity decay, across every arrival order."""
    def run_order(order):
        directory = tempfile.mkdtemp(prefix="tortoise_17493_belief_")
        client = TortoiseSDK(os.path.join(directory, "test.db"))
        try:
            proj = client._get_proj()
            c = client._create_point(
                "statement", "belief c", id="pt_belief_c",
                createdAt="2025-01-01T00:00:00Z", confidence=0.9,
                dedup=False)["id"]
            u = client._create_point(
                "statement", "belief u", id="pt_belief_u",
                createdAt="2025-02-01T00:00:00Z", dedup=False)["id"]
            a = client._create_point(
                "statement", "belief a", id="pt_belief_a",
                createdAt="2025-03-01T00:00:00Z", dedup=False)["id"]
            records = {"au": (a, u), "ac": (a, c), "uc": (u, c)}
            for key in order:
                old, new = records[key]
                warnings, skipped = [], []
                apply_supersessions(
                    proj, client,
                    [{"superseded": old, "supersedes_by": new}],
                    session_id="session-belief", warn=warnings.append,
                    skipped=skipped)
                assert not warnings and not skipped, (order, key, warnings, skipped)
            props = _props(client, c)
            assert props["status"] == "live", (order, props)
            assert props.get("confidence") == 0.9, (order, props)
            assert props.get("supersessionPriorConfidence") is None, (order, props)
            return (
                props.get("confidence"),
                props.get("posterior_alpha"),
                props.get("posterior_beta"),
                props.get("outdated"),
            )
        finally:
            client.close()
            shutil.rmtree(directory, ignore_errors=True)

    reference = None
    for order in itertools.permutations(("au", "ac", "uc")):
        state = run_order(order)
        if reference is None:
            reference = state
        assert state == reference, (order, state, reference)
    assert reference[0] == 0.9


def test_canonical_supersession_revival_restores_saved_belief(journal):
    """A canonical-path supersession saves belief for later reconciliation
    revival (live and after a journal rebuild)."""
    sdk, directory = journal
    url = "https://canonical-revival.example.test/doc"
    sdk.register_source(url, "document", tier="T4",
                        sourceDate="2026-06-01", contentHash="canon-revival-hash")
    b = sdk._create_point(
        "statement", "Canonical revival dated claim", id="pt_canon_rev_b",
        extractedFrom=url, confidence=0.9, dedup=False)["id"]
    x = sdk._create_point(
        "statement", "Canonical revival undated claim", id="pt_canon_rev_x",
        dedup=False)["id"]
    _fold(sdk, (b, x))
    assert _props(sdk, b).get("supersessionPriorConfidence") == 0.9
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    assert _props(sdk, b).get("supersessionPriorConfidence") == 0.9
    _fold(sdk, (x, b))
    props = _props(sdk, b)
    assert props["status"] == "live"
    assert props.get("confidence") == 0.9, props
    assert props.get("supersessionPriorConfidence") is None, props


def test_multi_supersede_reference_fold_keeps_original_prior_belief(journal):
    """The consistency reference fold snapshots the pre-decay belief once per
    incarnation, so repeated historical hops do not overwrite it."""
    from tortoise.consistency import check_consistency

    sdk, directory = journal
    jan = sdk._create_point(
        "statement", "ref prior jan", id="pt_refprior_jan",
        validFrom="2026-01-15", confidence=0.9, dedup=False)["id"]
    mar = sdk._create_point(
        "statement", "ref prior mar", id="pt_refprior_mar",
        validFrom="2026-03-15", dedup=False)["id"]
    jun = sdk._create_point(
        "statement", "ref prior jun", id="pt_refprior_jun",
        validFrom="2026-06-15", dedup=False)["id"]
    _fold(sdk, (jan, mar))
    _fold(sdk, (mar, jun))
    result = check_consistency(
        str(directory / "events.jsonl"), sdk._get_proj())
    assert result["ok"] is True, result.get("divergent_points")


def test_historical_hop_extension_keeps_belief_and_prior_parity(journal):
    """A repeated historical hop after a later belief write must not re-decay
    live, the reference fold, or a journal rebuild, and prior belief stays the
    original pre-supersession value."""
    from tortoise.consistency import check_consistency

    sdk, directory = journal
    jan = sdk._create_point(
        "statement", "hop jan", id="pt_hop_jan",
        validFrom="2026-01-15", confidence=0.9, dedup=False)["id"]
    feb = sdk._create_point(
        "statement", "hop feb", id="pt_hop_feb",
        validFrom="2026-02-15", dedup=False)["id"]
    mar = sdk._create_point(
        "statement", "hop mar", id="pt_hop_mar",
        validFrom="2026-03-15", dedup=False)["id"]
    jun = sdk._create_point(
        "statement", "hop jun", id="pt_hop_jun",
        validFrom="2026-06-15", dedup=False)["id"]
    _fold(sdk, (jan, mar))
    _fold(sdk, (mar, jun))
    sdk.update_knowledge(jan, confidence=0.8)
    _fold(sdk, (mar, feb))
    props = _props(sdk, jan)
    assert props.get("confidence") == 0.8, props
    assert props.get("supersessionPriorConfidence") == 0.9, props
    assert check_consistency(
        str(directory / "events.jsonl"), sdk._get_proj())["ok"] is True
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    rebuilt = _props(sdk, jan)
    assert rebuilt.get("confidence") == 0.8, rebuilt
    assert rebuilt.get("supersessionPriorConfidence") == 0.9, rebuilt
    assert check_consistency(
        str(directory / "events.jsonl"), sdk._get_proj())["ok"] is True


def test_revival_then_resupersede_decays_and_saves_prior_on_rebuild(journal):
    """A revived point superseded again is a new live incarnation: replay and
    the reference fold decay it and save its prior belief again."""
    from tortoise.consistency import check_consistency

    sdk, directory = journal
    c = sdk._create_point(
        "statement", "revsup c", id="pt_revsup_c",
        createdAt="2025-01-01T00:00:00Z", confidence=0.9, dedup=False)["id"]
    u = sdk._create_point(
        "statement", "revsup u", id="pt_revsup_u",
        createdAt="2025-02-01T00:00:00Z", dedup=False)["id"]
    a = sdk._create_point(
        "statement", "revsup a", id="pt_revsup_a",
        createdAt="2025-03-01T00:00:00Z", dedup=False)["id"]
    for old, new in ((a, u), (a, c), (u, c)):
        _fold(sdk, (old, new))
    assert _props(sdk, c)["status"] == "live"
    assert _props(sdk, c).get("confidence") == 0.9
    d = sdk._create_point(
        "statement", "revsup d", id="pt_revsup_d",
        createdAt="2025-04-01T00:00:00Z", dedup=False)["id"]
    _fold(sdk, (c, d))
    props = _props(sdk, c)
    assert props["status"] == "superseded", props
    assert props.get("confidence") == 0.5, props
    assert props.get("posterior_alpha") == 1.0, props
    assert props.get("posterior_beta") == 1.0, props
    assert props.get("supersessionPriorConfidence") == 0.9, props
    assert check_consistency(
        str(directory / "events.jsonl"), sdk._get_proj())["ok"] is True
    sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    rebuilt = _props(sdk, c)
    assert rebuilt["status"] == "superseded", rebuilt
    assert rebuilt.get("confidence") == 0.5, rebuilt
    assert rebuilt.get("posterior_alpha") == 1.0, rebuilt
    assert rebuilt.get("posterior_beta") == 1.0, rebuilt
    assert rebuilt.get("supersessionPriorConfidence") == 0.9, rebuilt
    assert check_consistency(
        str(directory / "events.jsonl"), sdk._get_proj())["ok"] is True
