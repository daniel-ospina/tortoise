"""#14691 Wave 2 PR-B — additive Event provenance, write_links receipt, and token amplification."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tortoise import mcp_server
from tortoise import record_projection as rp
from tortoise.commit_ops import apply_payload_operators
from tortoise.projection import FalkorProjection
from tortoise.sdk import TortoiseSDK, _merge_write_links, _sanitize_props

REPO = Path(__file__).resolve().parent.parent
BUNDLE = REPO / "docs" / "evidence" / "14691-noise-validation"


def _load_bundle_module(name: str, filename: str):
    path = BUNDLE / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_sdk(tmp_path: Path) -> tuple[TortoiseSDK, Path]:
    events_dir = tmp_path / "events"
    events_dir.mkdir(exist_ok=True)
    log_path = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "test.db"), event_log_path=str(log_path))
    return sdk, log_path


def _event_sources(sdk: TortoiseSDK, eid: str) -> list[tuple[str, str]]:
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source)-[:references]->(e:Event {id:$eid}) "
        "RETURN s.url, s.sourceKind ORDER BY s.url",
        params={"eid": eid},
    ).result_set
    return [(r[0], r[1]) for r in rows]


def _event_props(sdk: TortoiseSDK, eid: str) -> dict:
    rows = sdk._get_proj().g.query(
        "MATCH (e:Event {id:$eid}) RETURN properties(e)",
        params={"eid": eid},
    ).result_set
    assert rows, f"Event {eid} not found"
    return dict(rows[0][0])


# ── Additive Event <- references <- Source provenance & replay parity ────────


def test_event_provenance_source_is_additive_and_survives_rebuild(tmp_path):
    sdk, log_path = _make_sdk(tmp_path)
    try:
        eid = "ev_multi_source_14691"
        sdk._create_event(
            "Launch decision",
            "decision",
            _server_id=eid,
            _provenance_source_url="session:doc-01",
            _provenance_source_kind="agentSession",
            content="We decided to launch.",
            is_episodic=True,
        )
        sdk._create_event(
            "Launch decision",
            "decision",
            _server_id=eid,
            _provenance_source_url="https://example.com/notes.md",
            _provenance_source_kind="document",
            content="We decided to launch.",
            is_episodic=False,
        )

        # Both Source -> Event edges exist (no deletion sweep!)
        sources = _event_sources(sdk, eid)
        assert sources == [
            ("https://example.com/notes.md", "document"),
            ("session:doc-01", "agentSession"),
        ]

        # Carrier keys never land as Event node properties
        props = _event_props(sdk, eid)
        assert "provenance_source_url" not in props
        assert "provenance_source_kind" not in props

        # Journal replay reproduces both edges and keeps node props clean
        proj = sdk._get_proj()
        proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        assert _event_sources(sdk, eid) == []
        proj.rebuild_all(str(log_path.parent), confirm_destructive=True)

        rebuilt_sources = _event_sources(sdk, eid)
        assert rebuilt_sources == [
            ("https://example.com/notes.md", "document"),
            ("session:doc-01", "agentSession"),
        ]
        rebuilt_props = _event_props(sdk, eid)
        assert "provenance_source_url" not in rebuilt_props
        assert "provenance_source_kind" not in rebuilt_props
    finally:
        sdk.close()


def test_record_projection_strips_provenance_keys_and_emits_references_edges():
    assert "provenance_source_url" in rp._RECORD_ONLY_KEYS
    assert "provenance_source_kind" in rp._RECORD_ONLY_KEYS
    assert "provenance_source_url" in FalkorProjection._META_KEYS
    assert "provenance_source_kind" in FalkorProjection._META_KEYS

    columns = {"relation": frozenset({"org_id", "graph_id", "src", "tgt", "edge_type", "source_label", "target_label"})}
    refused: dict[str, frozenset[str]] = {}

    # Pure provenance_source_url record
    stmts = rp._event_source_relation_statements(
        "org_1", "g_1", "EventRecorded",
        {"id": "ev_1", "provenance_source_url": "session:s1", "provenance_source_kind": "agentSession"},
        "ev_1", columns=columns, refused=refused,
    )
    assert any("session:s1" in s.params and "ev_1" in s.params and "references" in s.params for s in stmts)

    # Coexists additively with connector sourceUrl without duplicating when equal
    stmts_both = rp._event_source_relation_statements(
        "org_1", "g_1", "EventRecorded",
        {"id": "ev_2", "sourceUrl": "https://example.com/a", "provenance_source_url": "session:s2"},
        "ev_2", columns=columns, refused=refused,
    )
    refs = {
        p for s in stmts_both for p in s.params
        if isinstance(p, str) and p in ("https://example.com/a", "session:s2")
    }
    assert refs == {"https://example.com/a", "session:s2"}

    stmts_dedup = rp._event_source_relation_statements(
        "org_1", "g_1", "EventRecorded",
        {"id": "ev_3", "sourceUrl": "https://example.com/a", "provenance_source_url": "https://example.com/a"},
        "ev_3", columns=columns, refused=refused,
    )
    adopt_count = sum(1 for s in stmts_dedup if "https://example.com/a" in s.params and "references" not in s.params)
    assert adopt_count == 1


# ── Fail-closed boundary for server-managed provenance carriers ──────────────


@pytest.mark.parametrize(
    "bad_key",
    [
        "provenance_source_url",
        "provenance_source_kind",
        "_provenance_source_url",
        "_provenance_source_kind",
    ],
)
def test_provenance_keys_are_refused_as_caller_props(tmp_path, bad_key):
    assert bad_key in mcp_server._SERVER_MANAGED_PROPS
    with pytest.raises(ValueError, match="server-managed"):
        _sanitize_props({bad_key: "session:forged"})

    sdk, _ = _make_sdk(tmp_path)
    try:
        with pytest.raises(ValueError, match="server-managed"):
            sdk.create_entity("event", "forged", eventKind="occurrence", props={bad_key: "session:forged"})
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_event("forged", "occurrence", props={bad_key: "session:forged"})
        with pytest.raises(ValueError, match="must be a str"):
            sdk.create_entity("event", "bad_type", eventKind="occurrence", _provenance_source_url=123)
        with pytest.raises(ValueError, match="must be a str"):
            sdk.create_entity("event", "bad_kind", eventKind="occurrence", _provenance_source_kind=456)
    finally:
        sdk.close()


# ── write_links receipt surface & operator idempotency ───────────────────────


def test_merge_write_links_deduplicates_and_drops_malformed():
    a = [
        {"src_id": "session:s1", "dst_id": "ev_1", "rel": "references"},
        {"src_id": "", "dst_id": "ev_2", "rel": "references"},
        "bad",
    ]
    b = [
        {"src_id": "session:s1", "dst_id": "ev_1", "rel": "references"},
        {"src_id": "pt_1", "dst_id": "obj_1", "rel": "aboutObject"},
    ]
    assert _merge_write_links(a, b, None) == [
        {"src_id": "session:s1", "dst_id": "ev_1", "rel": "references"},
        {"src_id": "pt_1", "dst_id": "obj_1", "rel": "aboutObject"},
    ]


def test_apply_payload_operators_records_written_links_including_existing_and_mitigates(tmp_path):
    sdk, _ = _make_sdk(tmp_path)
    try:
        p1 = sdk._create_point("statement", "Premise one")["id"]
        p2 = sdk._create_point("statement", "Conclusion two")["id"]
        m1 = sdk._create_point("statement", "Counter-factor")["id"]
        proj = sdk._get_proj()

        ops = [
            {"op_type": "IMPL", "src": p1, "dst": p2},
            {
                "op_type": "MITIGATES",
                "src": m1,
                "target": {"src": p1, "dst": p2, "op_type": "IMPL"},
                "strength": 0.3,
            },
        ]
        first_links: list[dict[str, str]] = []
        created_first = apply_payload_operators(proj, sdk, ops, written_links=first_links)
        assert len(created_first) == 1
        op_id = created_first[0]
        assert {"src_id": op_id, "dst_id": p1, "rel": "IMPL"} in first_links
        assert {"src_id": op_id, "dst_id": p2, "rel": "IMPL"} in first_links
        assert {"src_id": m1, "dst_id": op_id, "rel": "MITIGATES"} in first_links

        # Repeat call: created_ids stays empty (#4936), written_links still reports existing edges
        second_links: list[dict[str, str]] = []
        created_second = apply_payload_operators(
            proj, sdk, [{"op_type": "IMPL", "src": p1, "dst": p2}], written_links=second_links,
        )
        assert created_second == []
        assert {"src_id": op_id, "dst_id": p1, "rel": "IMPL"} in second_links
        assert {"src_id": op_id, "dst_id": p2, "rel": "IMPL"} in second_links
    finally:
        sdk.close()


def test_capture_session_write_links_and_event_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    sdk, _ = _make_sdk(tmp_path)
    try:
        from tortoise import extractor_v2

        obj_res = sdk.create_entity("object", "Wholesale Licence", objectKind="core:agreement")
        subj_res = sdk.create_entity("subject", "Priya Nair", subjectKind="core:naturalPerson")
        oid = obj_res["node"]["id"]
        sid = subj_res["node"]["id"]

        def _fake_extract(model, conv, session_id=None, **kwargs):
            return {
                "payload": {
                    "entities": [
                        {"name": "Wholesale Licence", "kind": "core:agreement"},
                        {"name": "Priya Nair", "kind": "core:naturalPerson"},
                    ],
                    "points": [
                        {
                            "id": "pt_14691_test_a",
                            "content": "Priya Nair manages Wholesale Licence rollout.",
                            "pointKind": "statement",
                            "about_entities": ["Wholesale Licence"],
                            "slots": {
                                "subject": [
                                    {
                                        "name": "Priya Nair",
                                        "kind": "core:naturalPerson",
                                        "confidence": 0.95,
                                    },
                                ],
                            },
                        },
                        {
                            "id": "pt_14691_test_b",
                            "content": "Rollout completes in March.",
                            "pointKind": "statement",
                            "about_entities": [],
                        },
                    ],
                    "events": [
                        {
                            "id": "ev_14691_prb_test",
                            "eventKind": "core:decision",
                            "content": "Team chose Wholesale Licence terms for rollout.",
                            "about_entities": ["Wholesale Licence"],
                        },
                    ],
                    "operators": [
                        {
                            "op_type": "IMPL",
                            "src": "pt_14691_test_a",
                            "dst": "pt_14691_test_b",
                        },
                    ],
                },
                "stats": {},
                "error_census": {},
            }

        monkeypatch.setattr(extractor_v2, "extract_session_v2", _fake_extract)
        conv = [
            {"role": "user", "content": "Priya Nair chose ColdPath for the March rollout."},
            {"role": "assistant", "content": "Recorded."},
        ]
        res = sdk.ingest_knowledge(conversation=conv, session_id="s-prb-1")
        assert res["ok"] is True

        # Extracted Event carries additive Source -> Event provenance and clean node props
        assert ("session:s-prb-1", "agentSession") in _event_sources(sdk, "ev_14691_prb_test")
        ev_props = _event_props(sdk, "ev_14691_prb_test")
        assert "provenance_source_url" not in ev_props
        assert "provenance_source_kind" not in ev_props

        wl = res.get("write_links")
        assert isinstance(wl, list) and wl
        triples = {(row["src_id"], row["dst_id"], row["rel"]) for row in wl}
        assert ("session:s-prb-1", "ev_14691_prb_test", "references") in triples
        assert ("ev_14691_prb_test", oid, "aboutObject") in triples
        assert any(src == "session:s-prb-1" and rel == "references" and dst != "ev_14691_prb_test" for src, dst, rel in triples)
        assert any(dst == oid and rel == "aboutObject" and src.startswith("pt_") for src, dst, rel in triples)
        assert any(dst == sid and rel == "aboutSubject" for src, dst, rel in triples)
        assert any(rel == "IMPL" for _, _, rel in triples)

        # Replay omits write_links
        replay = sdk.ingest_knowledge(conversation=conv, session_id="s-prb-1")
        assert replay["extraction_mode"] == "replayed"
        assert "write_links" not in replay
    finally:
        sdk.close()


# ── Scorer t3() vs t5() and token amplification reporting ────────────────────


def test_score_t3_reads_write_links_while_t5_ignores_them(monkeypatch):
    scorer = _load_bundle_module("prb_score", "score_t1_t5.py")
    corpus = json.loads((BUNDLE / "corpus" / "noise-corpus.json").read_text())
    readback = {
        "entities": [
            {"id": "ev_sess_1", "name": "session_doc-01", "kind": "core:sessionCaptured", "layer": "event"},
            {"id": "ev_dec_1", "name": "Priya Nair confirmed the plan", "kind": "core:decision", "layer": "event"},
        ],
        "neighbours": {
            "ev_sess_1": {"connected_total": 1, "connected_counts": {"documents": 1}},
            "ev_dec_1": {"connected_total": 1, "connected_counts": {"documents": 1}},
        },
    }
    receipt = {
        "passes": [
            {
                "pass": 1,
                "documents": [
                    {
                        "doc_id": "doc-01",
                        "result": {
                            "write_links": [
                                {"src_id": "session:doc-01", "dst_id": "ev_sess_1", "rel": "references"},
                                {"src_id": "session:doc-01", "dst_id": "ev_dec_1", "rel": "references"},
                            ],
                        },
                    },
                ],
            },
        ],
    }
    monkeypatch.setattr(scorer, "load", lambda name: readback)
    t3_row = scorer.t3(receipt, corpus)
    assert t3_row["orphans_by_write_receipt"]["count"] == 0
    assert t3_row["verdict"] == "PASS"

    # t5 strictly reads relation_write, never write_links
    assert scorer.relation_rows(receipt) == []
    assert len(scorer.write_link_rows(receipt)) == 2
    t5_row = scorer.t5(receipt, corpus)
    assert t5_row["sampled"] == 0


def test_compute_token_amplification_reports_exact_ratios_without_cap():
    ingest = _load_bundle_module("prb_ingest", "run_ingest.py")
    receipt = {
        "corpus_chars": 4000,
        "passes": [
            {
                "pass": 1,
                "documents": [
                    {"result": {"stats": {"llm": {"calls": 10, "prompt_tokens": 180000, "completion_tokens": 20000, "cost_usd": 0.02, "calls_without_cost": 0}}}},
                ],
            },
            {
                "pass": 2,
                "documents": [
                    {"result": {"stats": {"llm": {"calls": 12, "prompt_tokens": 220000, "completion_tokens": 30000, "cost_usd": 0.03, "calls_without_cost": 1}}}},
                ],
            },
        ],
    }
    amp = ingest.compute_token_amplification(receipt)
    assert amp["corpus_chars"] == 4000
    assert amp["corpus_tokens_est"] == 1000.0
    assert amp["pass_count"] == 2
    assert amp["calls"] == 22
    assert amp["prompt_tokens"] == 400000
    assert amp["completion_tokens"] == 50000
    assert amp["total_tokens"] == 450000
    assert amp["cost_usd"] == 0.05
    assert amp["calls_without_cost"] == 1
    assert amp["ratio_vs_single_corpus"] == 450.0
    assert amp["ratio_per_pass_avg"] == 225.0
