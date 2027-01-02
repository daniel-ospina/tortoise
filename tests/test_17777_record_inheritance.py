"""Source priors must survive eviction without materialising the graph."""

from __future__ import annotations

import json
import os
from uuid import uuid4

import pytest

from tortoise.sdk import TortoiseSDK


def test_record_sources_merge_once():
    from tortoise.record_inheritance import merge_sources

    one = ("claim", "a", "T1") + (None,) * 22
    two = ("claim", "b", "T1") + (None,) * 22
    rows = [one]
    merge_sources(rows, [one, two, two])
    assert rows == [one, two]


def test_record_only_ranking(tmp_path, monkeypatch):
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _record_db,
        _seed_tenant,
    )
    from tests.test_13829_cache_cap_at_fold import _arm_over_cap_16404
    from tortoise.allowance_gate import clear_cache_fold_denial
    from tortoise.record_writer import RecordWriter

    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        tenant = _new_tenant()
        _seed_tenant(conn, tenant)
    finally:
        conn.close()
    dsn = _app_role_dsn(os.environ["TEST_RECORD_DB_URI"])
    monkeypatch.setenv("TORTOISE_EP_RECENCY_DECAY", "1")
    journal = tmp_path / "events.jsonl"

    def client(name, **kwargs):
        if os.environ.get("TORTOISE_DB_URI"):
            return TortoiseSDK(graph_name=f"test_inheritance_{name}_{uuid4().hex}", **kwargs)
        return TortoiseSDK(str(tmp_path / f"{name}.db"), **kwargs)

    sdk = client("warm", event_log_path=str(journal))
    cold = client("cold")
    try:
        decision = sdk.create_entity("event", "Choose evidence", eventKind="decision")["node"]["id"]
        options = {}
        claims = {}
        urls = {}

        def scores(client):
            ranked = client._rank_options(decision)
            return {row["option_id"]: row["confidence"] for row in ranked["options"]}

        for name in ("T1", "T2", "T3", "neutral", "eight", "assessed", "copy", "fixed", "carrier", "gold", "span"):
            option = sdk.create_entity("object", name, objectKind="WorkItem", status="draft")[
                "node"
            ]["id"]
            options[name] = option
            sdk.link_entities("consideredIn", option, decision)
            source_count = {"eight": 8, "copy": 2, "span": 2}.get(name, 1)
            urls[name] = [
                f"https://example.org/{name}/{i}"
                for i in range(source_count)
            ]
            tier = {"gold": "T2", "T2": "T2", "T3": "T3"}.get(name, "T1")
            for url in urls[name]:
                sdk.register_source(url, "web", tier=tier)
            if name == "carrier":
                urls[name].append("session:carrier")
                sdk.register_source("session:carrier", "agentSession")
            claim = sdk._create_point(
                "statement",
                f"support for {name}",
                status="live",
                credibility="gold" if name == "gold" else None,
                dedup=False,
                extractedFrom=None if name == "neutral" else urls[name][0],
            )["id"]
            claims[name] = claim
            for url in urls[name][1:]:
                sdk._get_proj()._link_source(claim, url)
            sdk._create_operator("IMPL", claim, [option], direction="->")
        for i, url in enumerate(urls["span"]):
            sdk._create_point(
                "statement", f"Citation from source {i}", status="live",
                extractedFrom=url, quote="shared text", span_start=0, span_end=11,
            )
        sdk.link_entities("selectedIn", options["T1"], decision)
        monkeypatch.setattr(sdk, "_compute_reputation", lambda _: {"mean": 0.9})
        sdk._assess_source(urls["assessed"][0], "reviewer", 0.1, "weak support")
        sdk._get_proj().g.query(
            "MATCH (a:Source {url:$a}), (b:Source {url:$b}) CREATE (a)-[:wasDerivedFrom]->(b)",
            params={"a": urls["copy"][0], "b": urls["copy"][1]},
        )
        sdk._get_proj().g.query(
            "MATCH (a:Source {url:$a}), (b:Source {url:$b}) CREATE (b)-[:references]->(a)",
            params={"a": urls["carrier"][0], "b": urls["carrier"][1]},
        )
        sdk._set_point_baseline(claims["fixed"], 2.0, 5.0)
        expected = scores(sdk)
        by_name = {k: expected[v] for k, v in options.items()}
        assert by_name["eight"] > by_name["T1"] > by_name["T2"] > by_name["T3"] > by_name["neutral"]
        assert by_name["copy"] == pytest.approx(by_name["T1"])
        assert by_name["carrier"] == pytest.approx(by_name["T1"])
        assert by_name["assessed"] < by_name["T1"]
        assert by_name["gold"] == pytest.approx(by_name["T2"], abs=1e-6)
        assert by_name["span"] == pytest.approx(by_name["T1"], abs=1e-6)
        assert by_name["fixed"] < by_name["neutral"]
        records = [json.loads(line) for line in journal.read_text().splitlines()]
        write = RecordWriter(dsn=dsn).write(records, org_id=tenant[0], graph_id=tenant[1])
        write.connection.commit()
        write.connection.close()
        conn = _record_db()
        try:
            with conn.cursor() as cur:
                for name in ("eight", "copy", "carrier", "span"):
                    for url in urls[name][1:]:
                        cur.execute(
                            """
                            INSERT INTO public.relation
                            (org_id,graph_id,rel_type,src_label,src_key,tgt_label,tgt_key)
                            SELECT org_id,graph_id,'extractedFrom','Point',%s,'Source',node_key
                            FROM public.source WHERE org_id=%s AND graph_id=%s AND url=%s
                        """,
                            (claims[name], *tenant, url),
                        )
                        assert cur.rowcount == 1
                for edge, (src, dst) in (
                    ("wasDerivedFrom", urls["copy"]),
                    ("references", reversed(urls["carrier"])),
                ):
                    cur.execute(
                        """
                        INSERT INTO public.relation
                        (org_id,graph_id,rel_type,src_label,src_key,tgt_label,tgt_key)
                        SELECT a.org_id,a.graph_id,%s,'Source',a.node_key,'Source',b.node_key
                        FROM public.source a JOIN public.source b USING (org_id,graph_id)
                        WHERE a.org_id=%s AND a.graph_id=%s AND a.url=%s AND b.url=%s
                    """,
                        (edge, *tenant, src, dst),
                    )
                    assert cur.rowcount == 1
        finally:
            conn.close()
        monkeypatch.setenv("TORTOISE_RECORD_DSN", dsn)
        cold._record_tenant = tenant
        _arm_over_cap_16404()
        try:
            assert scores(cold) == pytest.approx(expected, abs=1e-6)
        finally:
            clear_cache_fold_denial()
        assert claims["fixed"] not in cold._apply_source_inheritance(
            point_ids=list(claims.values()), persist=False
        )
        # Keep the point and one of eight edges resident. Evict every source
        # of T2 to exercise the probe independently of point residency.
        sdk._record_tenant = tenant
        sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url IN $urls DETACH DELETE s",
            params={"urls": urls["eight"][1:] + urls["T2"] + urls["gold"] + urls["fixed"] + urls["span"][1:]},
        )
        before = journal.read_bytes()
        assert scores(sdk) == pytest.approx(expected, abs=1e-6)
        assert journal.read_bytes() == before
        assert cold._get_proj().g.ro_query("MATCH (n:Point) RETURN count(n)").result_set == [[0]]
    finally:
        cold.close()
        sdk.close()
