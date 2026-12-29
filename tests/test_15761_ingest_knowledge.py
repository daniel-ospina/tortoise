"""End-to-end behavioural tests for #15761 Slice 1: `tortoise_ingest_knowledge` / `sdk.ingest_knowledge`.

Covers the unified row-16 ingestion surface (Net 0 tools at 29; retired forward
from `tortoise_mine_knowledge_from_session` via #3883):
1. Multi-section Markdown AND plain-text (no `## ` headers) ingestion over
   hosted HTTP MCP (`_transport_mode="http"`): `:Source` creation, `extractedFrom`
   provenance, searchability via `tortoise_search_knowledge`, and onboarding
   auto-complete observation.
2. Content-addressed idempotency (`skipped_already_processed`), `#4911` secret
   redaction (`capture_redactions > 0`, raw secret never stored), and `#3892`
   no-provider degradation (`stored_no_extractor` → later extracts cleanly).
3. Input validation, `MAX_INGEST_TEXT_BYTES` sync cap (`ERR_QUOTA`), mutual
   exclusivity across `text=` / `conversation=` / `items=`, and retired shim
   backward compatibility (`tortoise_mine_knowledge_from_session`).
"""

from __future__ import annotations

import json
import operator

import pytest

import tortoise.mcp_server as ms
import tortoise.sdk as sdk_mod
from tortoise.quota import MAX_INGEST_TEXT_BYTES
from tortoise.sdk import TortoiseSDK
from tortoise.tool_registry import RETIRED_USE_INSTEAD, TOOL_REGISTRY


def _install_sdk(monkeypatch, tmp_path, mode="http"):
    """Bind a hermetic journal-backed embedded SDK to mcp_server._get_org_sdk()."""
    log_path = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ingest.db"),
        event_log_path=str(log_path),
    )
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    # Disable quota DB lookup in unit tests (quota cap is tested directly via MAX_INGEST_TEXT_BYTES).
    monkeypatch.setattr(ms, "_quota_gated", lambda fn, *a, **k: fn)
    tok = ms._transport_mode.set(mode)
    return sdk, tok, log_path


def test_ingest_knowledge_markdown_and_plain_text_end_to_end_over_http(monkeypatch, tmp_path):
    """#15761 Slice 1: both structured Markdown and plain text (no ## headers)
    ingest over hosted HTTP MCP, wire `:Source` + `extractedFrom` provenance,
    become searchable via `tortoise_search_knowledge`, and observe onboarding."""
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    observed = []
    monkeypatch.setattr(ms, "_maybe_onboarding_auto_complete", lambda **kw: observed.append(kw))

    try:
        # 1. Multi-section Markdown document with explicit URL & metadata
        md = (
            "# Q4 Product Strategy\n\n"
            "## Pricing Direction\n"
            "Enterprise customers need predictable annual seat pricing with SSO included.\n\n"
            "## Onboarding Focus\n"
            "First-run users must complete a real Tortoise Decide session within ten minutes.\n"
        )
        res_md = ms.tortoise_ingest_knowledge(
            text=md,
            title="Q4 Product Strategy",
            source_url="https://docs.example.com/q4-strategy",
            source_kind="report",
            date="2026-12-10",
            domain="product",
        )
        assert not isinstance(res_md, ms._SafeError), res_md
        assert res_md["status"] == "extracted", res_md
        assert res_md["source_url"] == "https://docs.example.com/q4-strategy"
        assert res_md["title"] == "Q4 Product Strategy"
        assert res_md["sections"] >= 2
        assert res_md["points"] > 0
        assert len(res_md["point_ids"]) == res_md["points"]
        assert res_md["failed_sections"] == []
        assert observed, "ingesting extracted points must observe onboarding auto-complete"

        # Verify :Source exists with full metadata (title, sourceKind, sourceDate, domain,
        # needs_extraction cleared) and every extracted Point links via extractedFrom.
        proj = sdk._get_proj()
        src_rows = proj.g.query(
            "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u "
            "RETURN s.title, s.needs_extraction, s.sourceKind, s.sourceDate, s.domain",
            params={"u": res_md["source_url"]},
        ).result_set
        assert src_rows, "expected materialized :Source node"
        assert src_rows[0][0] == "Q4 Product Strategy"
        assert src_rows[0][1] is False
        assert src_rows[0][2] == "report"
        assert src_rows[0][3] == "2026-12-10"
        assert src_rows[0][4] == "product"

        # Verify §17.1 durability: journal contains SourceCreated, DocumentCreated
        # (including needs_extraction=False), and PointAdded records.
        import json as _json
        journal_events = [
            _json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ev_types = {e.get("type") for e in journal_events}
        assert {"SourceCreated", "DocumentCreated", "PointAdded"} <= ev_types, ev_types
        doc_events = [
            e for e in journal_events
            if e.get("type") == "DocumentCreated" and e.get("id") == res_md["source_url"]
        ]
        assert any(e.get("needs_extraction") is False for e in doc_events), doc_events
        pending_docs = [e for e in doc_events if e.get("needs_extraction") is True]
        completed_docs = [e for e in doc_events if e.get("needs_extraction") is False]
        assert pending_docs and completed_docs, doc_events
        assert pending_docs[-1].get("event_id") != completed_docs[-1].get("event_id"), (
            "pending and completed DocumentCreated records must carry distinct event_id values"
        )

        prov_rows = proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.url = $u OR s.canonicalUrl = $u RETURN p.id",
            params={"u": res_md["source_url"]},
        ).result_set
        assert len(prov_rows) >= res_md["points"], (
            f"expected extractedFrom edges for extracted points, got {prov_rows}"
        )

        # Verify extracted points are searchable via tortoise_search_knowledge
        hits_raw = ms.tortoise_search_knowledge(query="annual seat pricing", mode="hybrid")
        assert not isinstance(hits_raw, ms._SafeError), hits_raw
        if isinstance(hits_raw, dict):
            hits = hits_raw
        elif getattr(hits_raw, "structured_content", None) is not None:
            hits = hits_raw.structured_content
        else:
            import json
            hits = json.loads(hits_raw.content[0].text)
        hit_ids = {
            row.get("id")
            for row in (hits.get("result") or hits.get("results") or hits.get("points") or [])
            if isinstance(row, dict)
        }
        assert hit_ids & set(res_md["point_ids"]), (
            f"extracted points should be searchable via tortoise_search_knowledge: {hits}"
        )

        # 2. Plain text WITHOUT `## ` headers must NOT silently return 0 points
        plain = (
            "Our mobile checkout drop-off spiked 14% after the April release because "
            "Apple Pay was hidden behind an extra confirmation sheet."
        )
        res_plain = ms.tortoise_ingest_knowledge(text=plain, title="Checkout Postmortem")
        assert not isinstance(res_plain, ms._SafeError), res_plain
        assert res_plain["status"] == "extracted", res_plain
        assert res_plain["source_url"].startswith("urn:tortoise:doc:")
        assert res_plain["sections"] == 1
        assert res_plain["points"] > 0

        # 3. Fenced code block containing `## ` must not raise IndexError, and short
        # `## ` notes (<20-char section body) must fall back rather than silently drop.
        fenced = "Here is a bash snippet:\n\n```bash\n## deploy step\necho hello\n```\n"
        res_fenced = ms.tortoise_ingest_knowledge(text=fenced, title="Deploy Note")
        assert not isinstance(res_fenced, ms._SafeError), res_fenced
        assert res_fenced["status"] == "extracted", res_fenced
        assert res_fenced["points"] > 0

        short_md = "## Decision\nUse Postgres."
        res_short = ms.tortoise_ingest_knowledge(text=short_md, title="DB Decision")
        assert not isinstance(res_short, ms._SafeError), res_short
        assert res_short["status"] == "extracted", res_short
        assert res_short["points"] > 0
    finally:
        ms._transport_mode.reset(tok)


def test_ingest_knowledge_idempotency_redaction_and_no_provider_degradation(monkeypatch, tmp_path):
    """#15761: content-addressed idempotency skips duplicate extraction; #4911
    scrubs secrets before storage/extraction; #3892 degrades cleanly without a
    configured LLM provider and extracts once a provider is added."""
    sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    monkeypatch.setattr(ms, "_maybe_onboarding_auto_complete", lambda **kw: None)
    try:
        # 1. No provider configured (#3892) → registers :Source honestly, does not fail
        monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
        monkeypatch.delenv("TORTOISE_EXTRACTOR_PROVIDER", raising=False)
        from tortoise import model_adapters as _model_adapters
        for _env_key in _model_adapters._PROVIDER_KEY_ENV.values():
            monkeypatch.delenv(_env_key, raising=False)

        # Construct synthetic token dynamically so static secret scanners (gitleaks) do not flag the fixture.
        secret = "ghp_" + ("1234567890abcdef" * 2) + "1234"
        body = f"## Security Note\nNever commit token {secret} in docs."
        res_no_llm = ms.tortoise_ingest_knowledge(
            text=body,
            source_url="https://docs.example.com/security-note",
        )
        assert not isinstance(res_no_llm, ms._SafeError), res_no_llm
        assert res_no_llm["status"] == "stored_no_extractor", res_no_llm
        assert res_no_llm["points"] == 0
        assert res_no_llm["capture_redactions"] >= 1
        assert any("no LLM extractor provider" in w for w in res_no_llm["warnings"])

        # 1b. An explicit but invalid TORTOISE_EXTRACTOR_PROVIDER degrades to
        # stored_no_extractor rather than raising out of the SDK/MCP door
        # (#16034 review P3).
        monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "bogus-provider")
        res_bad_env = ms.tortoise_ingest_knowledge(
            text="## Misconfigured env\nBad provider must not raise.",
            source_url="https://docs.example.com/bad-provider-env",
        )
        assert not isinstance(res_bad_env, ms._SafeError), res_bad_env
        assert res_bad_env["status"] == "stored_no_extractor", res_bad_env
        monkeypatch.delenv("TORTOISE_EXTRACTOR_PROVIDER", raising=False)

        # 2. Once an extractor IS configured, re-ingesting the same URL extracts cleanly
        # (because needs_extraction stayed True under stored_no_extractor) and scrubs secrets.
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        res_ext = ms.tortoise_ingest_knowledge(
            text=body,
            source_url="https://docs.example.com/security-note",
        )
        assert not isinstance(res_ext, ms._SafeError), res_ext
        assert res_ext["status"] == "extracted", res_ext
        assert res_ext["points"] > 0
        assert res_ext["capture_redactions"] >= 1

        # Raw secret must NEVER be persisted in any Point content
        proj = sdk._get_proj()
        leaked = proj.g.query(
            "MATCH (p:Point) WHERE p.content CONTAINS $sec RETURN count(p)",
            params={"sec": secret},
        ).result_set[0][0]
        assert leaked == 0, "raw secret leaked into persisted Point content (#4911)"

        # 3. Re-ingesting identical content under a canonicalization variant
        # (uppercase host + trailing slash + UTM query + fragment) skips cleanly
        # and keeps needs_extraction=False.
        res_dup = ms.tortoise_ingest_knowledge(
            text=body,
            source_url="https://Docs.Example.COM/security-note/?utm_source=slack#sec1",
        )
        assert not isinstance(res_dup, ms._SafeError), res_dup
        assert res_dup["status"] == "skipped_already_processed", res_dup
        assert res_dup["points"] == 0

        # 4. #4911 secret in source_url (connection URL password + query token) is scrubbed
        # before storing :Source or extracting Points.
        url_secret = "Super" + "SecretPass123"
        res_url_sec = ms.tortoise_ingest_knowledge(
            text="Internal memo on database rotation.",
            source_url=f"https://alice:{url_secret}@internal.example.com/memo",
        )
        assert not isinstance(res_url_sec, ms._SafeError), res_url_sec
        assert res_url_sec["capture_redactions"] >= 1
        assert url_secret not in res_url_sec["source_url"]
        leaked_url = proj.g.query(
            "MATCH (s:Source) WHERE s.url CONTAINS $sec OR s.canonicalUrl CONTAINS $sec "
            "RETURN count(s)",
            params={"sec": url_secret},
        ).result_set[0][0]
        assert leaked_url == 0, "raw credential in source_url leaked into :Source (#4911)"

        # 5. Total extraction failure reports status="failed" and leaves needs_extraction=True.
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

        class _BoomModel:
            id = "boom-model"

            def complete(self, *, system, user, max_tokens=None):
                raise RuntimeError("upstream 503")

        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _BoomModel)
        res_fail = ms.tortoise_ingest_knowledge(
            text="## Outage\nTotal failure test body with sufficient content length.",
            source_url="https://docs.example.com/outage-fail",
        )
        assert not isinstance(res_fail, ms._SafeError), res_fail
        assert res_fail["status"] == "failed", res_fail
        assert res_fail["points"] == 0
        assert res_fail["failed_sections"], res_fail
        fail_needs = proj.g.query(
            "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u "
            "RETURN s.needs_extraction LIMIT 1",
            params={"u": res_fail["source_url"]},
        ).result_set
        assert fail_needs and fail_needs[0][0] is True
    finally:
        ms._transport_mode.reset(tok)


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion")
def test_ingest_knowledge_validation_bounds_and_retired_shim_compat(monkeypatch, tmp_path):
    """#15761: validates empty text, MAX_INGEST_TEXT_BYTES cap, mutual exclusivity,
    and preserves backward compatibility for retired `tortoise_mine_knowledge_from_session`."""
    sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    try:
        # Empty / whitespace text refused
        err_empty = ms.tortoise_ingest_knowledge(text="   \n\t  ")
        assert isinstance(err_empty, ms._SafeError)
        assert err_empty["code"] == ms.ERR_INVALID

        # Oversized text (> MAX_INGEST_TEXT_BYTES) refused fail-closed with ERR_QUOTA
        err_big = ms.tortoise_ingest_knowledge(text="a" * (MAX_INGEST_TEXT_BYTES + 1))
        assert isinstance(err_big, ms._SafeError)
        assert err_big["code"] == ms.ERR_QUOTA

        # Mutual exclusivity across text / conversation / items
        err_both = ms.tortoise_ingest_knowledge(text="hello", items=[{"content": "x"}])
        assert isinstance(err_both, ms._SafeError)
        assert err_both["code"] == ms.ERR_INVALID

        err_none = ms.tortoise_ingest_knowledge()
        assert isinstance(err_none, ms._SafeError)
        assert err_none["code"] == ms.ERR_INVALID

        # source_id= belongs to raw-transcript arm only
        err_sid = ms.tortoise_ingest_knowledge(text="hello", source_id="s1")
        assert isinstance(err_sid, ms._SafeError)
        assert err_sid["code"] == ms.ERR_INVALID

        # Surface contract: Net 0 tools (tortoise_ingest_knowledge live, old name retired forward)
        by_name = {t.name: t for t in TOOL_REGISTRY}
        assert "tortoise_ingest_knowledge" in by_name
        assert "tortoise_mine_knowledge_from_session" not in by_name
        assert by_name["tortoise_ingest_knowledge"].http_policy is True
        assert by_name["tortoise_ingest_knowledge"].sdk_method == "ingest_knowledge"
        assert "tortoise_ingest_knowledge" in RETIRED_USE_INSTEAD["tortoise_mine_knowledge_from_session"]

        # Retired shim still delegates cleanly on items=
        out = ms.tortoise_mine_knowledge_from_session(items=[{"wing": "w", "room": "r", "content": "compat item"}])
        assert not isinstance(out, ms._SafeError), out
        assert out.get("filed", 0) >= 1

        # Retired SDK attribute raises AttributeError naming `ingest_knowledge`.
        # `operator.attrgetter` goes through the real attribute protocol (`__getattribute__`,
        # then `__getattr__` on the miss), so this still reddens if the door is ever re-added —
        # calling the dunder directly would not. It is also invisible to the privatisation
        # sweep: a typed access (`sdk.<name>`) and the `getattr` family are both read as call
        # sites by its allowance-less typed arm (#15871/#14125), and this shape is neither.
        with pytest.raises(AttributeError, match="ingest_knowledge"):
            operator.attrgetter("mine_knowledge_from_session")(sdk)
    finally:
        ms._transport_mode.reset(tok)


def test_document_mode_long_doc_typed_graph_ep_and_retry(monkeypatch, tmp_path):
    """#16034: document mode wires extractor_v2 into sdk.ingest_knowledge.

    A long (>6,000-char) document is extracted piece-by-piece (no 5,000-char
    session clipping), producing typed :Object/:Subject nodes, a late statement
    Point, a structural relation, an IMPL operator, and aboutObject/aboutSubject
    edges with extractedFrom pointing at the ORIGINAL source (no fabricated
    :Session). Points are promoted live and calibrated (EP) and surface in
    default search_knowledge. An unchanged re-ingest costs 0 LLM calls, a
    mid-extraction failure stays needs_extraction=True and retries with a
    distinct completion event_id, the journal replays into an empty graph, and
    session-mode capture keeps :Session + session:<id> provenance unchanged.
    """
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    monkeypatch.setattr(ms, "_maybe_onboarding_auto_complete", lambda **kw: None)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    piece_one = {
        "entities": [
            {"name": "Billing Strategy", "kind": "core:strategy",
             "lifecycle": "created",
             "note": "annual seat pricing owned by Platform Team"},
            {"name": "Platform Team", "kind": "core:team",
             "lifecycle": "created",
             "note": "owns the Billing Strategy"},
        ],
        "events": [{
            "content": "the billing strategy adopts annual seat pricing",
            "eventKind": "core:decision",
            "about_entities": ["Billing Strategy"],
        }],
        "points": [{
            "content": "Billing Strategy is owned by Platform Team",
            "pointKind": "statement",
            "about_entities": ["Billing Strategy"],
            "quote": "Billing Strategy is owned by Platform Team",
            "slots": {"object": [{"name": "Billing Strategy",
                                    "kind": "core:strategy",
                                    "confidence": 0.95}]},
        }],
        "relations": [{"src": "Billing Strategy", "predicate": "ownedBy",
                       "dst": "Platform Team"}],
        "operators": [], "chain_notes": [], "link_before_create": [],
    }
    piece_two = {
        "entities": [], "events": [],
        "points": [{
            "content": "enterprise customers require SSO included in annual seat pricing",
            "pointKind": "statement",
            "about_entities": ["Billing Strategy"],
            "quote": "LATE-MARKER enterprise customers require SSO included in annual seat pricing.",
            "slots": {
                "subject": [{"name": "Platform Team", "kind": "core:team",
                             "confidence": 0.95}],
                "object": [{"name": "Billing Strategy",
                            "kind": "core:strategy", "confidence": 0.95}],
            },
        }],
        "relations": [],
        "operators": [{
            "src": "enterprise customers require SSO included in annual seat pricing",
            "dst": "the billing strategy adopts annual seat pricing",
            "op_type": "IMPL",
        }],
        "chain_notes": [], "link_before_create": [],
    }
    calls = {"n": 0}

    class _ScriptedDocModel(_OrigV2Mock):
        def complete(self, *, system, user, max_tokens=None):
            calls["n"] += 1
            if "GRAPH MAPPER" in system:
                if "PART-ONE" in user:
                    return json.dumps(piece_one)
                if "PART-TWO" in user:
                    return json.dumps(piece_two)
            return super().complete(
                system=system, user=user, max_tokens=max_tokens)

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _ScriptedDocModel)

    filler = (
        "The billing strategy program maintains predictable annual seat "
        "pricing for enterprise teams across every region. "
    ) * 62
    doc = (
        "# Billing Strategy Brief\n\n"
        "## PART-ONE\n"
        "Billing Strategy is owned by Platform Team.\n"
        + filler + "\n\n"
        "## PART-TWO\n"
        "LATE-MARKER enterprise customers require SSO included in annual "
        "seat pricing.\n"
    )
    assert len(doc) > 6500
    source_url = "https://docs.example.com/billing-strategy-brief"

    proj = sdk._get_proj()
    try:
        res = ms.tortoise_ingest_knowledge(
            text=doc,
            title="Billing Strategy Brief",
            source_url=source_url,
        )
        assert not isinstance(res, ms._SafeError), res
        assert res["status"] == "extracted", res
        assert res["extract_mode"] == "document"
        assert res["sections"] >= 2, res
        assert res["entities_written"] >= 2, res
        assert res["operators"] >= 1, res
        assert res["points"] >= 2, res

        late_content = (
            "enterprise customers require SSO included in annual seat pricing")
        late_rows = proj.g.ro_query(
            "MATCH (p:Point {content:$c}) RETURN p.id, p.status, "
            "p.posterior_alpha, p.ep_alpha",
            params={"c": late_content},
        ).result_set
        assert late_rows, "late-document (post-6,000-char) point must be extracted"
        late_id, late_status = late_rows[0][0], late_rows[0][1]
        assert late_status == "live", late_rows

        # Typed entities + aboutObject/aboutSubject edges.
        obj = proj.g.ro_query(
            "MATCH (o:Object {name:$n}) RETURN o.objectKind",
            params={"n": "Billing Strategy"},
        ).result_set
        assert obj and obj[0][0] == "core:strategy", obj
        subj = proj.g.ro_query(
            "MATCH (s:Subject {name:$n}) RETURN s.subjectKind",
            params={"n": "Platform Team"},
        ).result_set
        assert subj and subj[0][0] == "core:team", subj
        about_obj = proj.g.ro_query(
            "MATCH (p:Point {id:$p})-[:aboutObject]->(o:Object) RETURN o.name",
            params={"p": late_id},
        ).result_set
        assert about_obj, "late point must link aboutObject to Billing Strategy"
        about_subj = proj.g.ro_query(
            "MATCH (p:Point {id:$p})-[:aboutSubject]->(s:Subject) RETURN s.name",
            params={"p": late_id},
        ).result_set
        assert about_subj, "late point must bind aboutSubject to Platform Team"

        # Structural relation + IMPL operator exist.
        rel = proj.g.ro_query(
            "MATCH (a)-[r:ownedBy]->(b) RETURN count(r)").result_set[0][0]
        assert rel >= 1, "structural relation edge missing"
        op_rows = proj.g.ro_query(
            "MATCH (p:Point) WHERE p.is_operator = true AND p.op_type = 'IMPL' "
            "RETURN p.id, p.status").result_set
        assert op_rows, "IMPL operator missing"
        assert any(r[1] == "live" for r in op_rows), op_rows

        # Provenance points at the ORIGINAL document URL; no session node/source.
        prov = proj.g.ro_query(
            "MATCH (p:Point {id:$p})-[:extractedFrom]->(s:Source) RETURN s.url",
            params={"p": late_id},
        ).result_set
        assert prov and prov[0][0] == source_url, prov
        assert proj.g.ro_query("MATCH (s:Session) RETURN count(s)").result_set[0][0] == 0
        bad_src = proj.g.ro_query(
            "MATCH (s:Source) WHERE s.url STARTS WITH 'session:' RETURN count(s)"
        ).result_set[0][0]
        assert bad_src == 0, "document mode must not fabricate a session: Source"

        # Default search_knowledge (entity_type=point) surfaces the late claim.
        hits = sdk.search_knowledge(query="enterprise SSO annual seat pricing",
                                    entity_type="point")
        rows = hits.get("results", hits) if isinstance(hits, dict) else hits
        hit_ids = {row.get("id") for row in rows if isinstance(row, dict)}
        assert late_id in hit_ids, (late_id, hit_ids)

        # Unchanged re-ingest: 0 LLM calls, skipped.
        calls_before = calls["n"]
        res_dup = ms.tortoise_ingest_knowledge(
            text=doc, title="Billing Strategy Brief", source_url=source_url)
        assert res_dup["status"] == "skipped_already_processed", res_dup
        assert calls["n"] == calls_before, "unchanged re-ingest must cost 0 LLM calls"

        # Mid-extraction failure leaves needs_extraction=True; retry succeeds.
        retry_url = "https://docs.example.com/retry-brief"
        retry_doc = (
            "## Retry Note\nA retry document records a durable decision about "
            "audit logging for annual seat pricing.\n"
        )

        class _BoomDocModel(_ScriptedDocModel):
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                raise RuntimeError("upstream 503")

        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _BoomDocModel)
        res_fail = ms.tortoise_ingest_knowledge(
            text=retry_doc, title="Retry Brief", source_url=retry_url)
        assert res_fail["status"] == "failed", res_fail
        assert res_fail["points"] == 0
        assert res_fail["failed_sections"], res_fail
        assert proj.g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN s.needs_extraction",
            params={"u": retry_url},
        ).result_set[0][0] is True

        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _ScriptedDocModel)
        res_retry = ms.tortoise_ingest_knowledge(
            text=retry_doc, title="Retry Brief", source_url=retry_url)
        assert res_retry["status"] == "extracted", res_retry
        assert res_retry["points"] > 0
        assert proj.g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN s.needs_extraction",
            params={"u": retry_url},
        ).result_set[0][0] is False
        journal = [
            json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        retry_docs = [
            e for e in journal
            if e.get("type") == "DocumentCreated" and e.get("id") == retry_url
        ]
        retry_pending = [e for e in retry_docs if e.get("needs_extraction") is True]
        retry_done = [e for e in retry_docs if e.get("needs_extraction") is False]
        assert retry_pending and retry_done
        assert retry_done[-1]["event_id"] not in {
            e["event_id"] for e in retry_pending}

        # JSONL replay into an empty graph preserves the late claim + provenance.
        from tortoise.log import EventLog
        from tortoise.sdk import TortoiseSDK
        replay_sdk = TortoiseSDK(db_path=str(tmp_path / "replay.db"))
        try:
            replay_proj = replay_sdk._get_proj()
            for ev in EventLog(log_path).read_all():
                replay_proj.apply(ev)
            replay_rows = replay_proj.g.ro_query(
                "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
                "WHERE p.id = $p RETURN p.status, s.url",
                params={"p": late_id},
            ).result_set
            assert replay_rows and replay_rows[0][0] == "live"
            assert replay_rows[0][1] == source_url
        finally:
            replay_sdk.close()

        # Session-mode capture keeps :Session + session:<id> provenance unchanged.
        sess_id = "sess-doc-mode-regression"
        captured = sdk._capture_session(
            [{"role": "user", "content": "we decided the new strategy is durable"},
             {"role": "assistant", "content": "the new strategy is durable"}],
            session_id=sess_id,
        )
        assert captured.get("ok") is True, captured
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$sid}) RETURN count(s)",
            params={"sid": sess_id},
        ).result_set[0][0] == 1
        sess_prov = proj.g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.url = $u RETURN count(p)",
            params={"u": f"session:{sess_id}"},
        ).result_set[0][0]
        assert sess_prov >= 1, "session mode must keep session:<id> provenance"
    finally:
        ms._transport_mode.reset(tok)


def test_document_mode_supersession_has_no_synthetic_session_provenance(
        monkeypatch, tmp_path):
    """#16034 review P3: document mode must not persist the synthetic
    ``doc:<hash>`` session id as supersession provenance on journaled
    ``ObjectSuperseded`` / ``EntityMutated`` records."""
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    import tortoise.extractor_v2 as ev2

    payload = {
        "session_id": "ignored", "story_arc": "",
        "entities": [
            {"name": "Old Team", "kind": "core:team"},
            {"name": "New Team", "kind": "core:team"},
        ],
        "events": [], "points": [], "operators": [],
        "supersessions": [{
            "superseded": "Old Team",
            "supersedes_by": "New Team",
            "evidence": "team reorganisation",
        }],
        "client_commit_id": "ccid-doc-supersession",
    }

    def _fake_extract(model, conversation, **kw):
        return {
            "session_id": "ignored", "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": payload, "chain_notes": [], "link_before_create": [],
            "supersessions": [], "warnings": [], "minted_kinds": [],
            "stats": {}, "errors": [],
        }

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    try:
        res = sdk._ingest_document_text(
            "Old Team is replaced by New Team.",
            title="Reorg Brief",
            source_url="https://docs.example.com/reorg",
        )
        assert res["status"] == "extracted", res
        proj = sdk._get_proj()
        rows = proj.g.ro_query(
            "MATCH (s:Subject {name:'Old Team'}) "
            "RETURN s.status, s.supersededBy").result_set
        assert rows and rows[0][0] == "superseded" and rows[0][1] == "New Team", rows
        journal = [
            json.loads(line) for line in
            log_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        mutations = [
            e for e in journal
            if e.get("type") == "EntityMutated" and e.get("label") == "Subject"
        ]
        assert mutations, "subject supersession must journal EntityMutated"
        assert all("session_id" not in e for e in mutations), mutations
    finally:
        ms._transport_mode.reset(tok)


def test_ingest_document_text_preserves_stored_topics_and_forwards_warnings(
        monkeypatch, tmp_path):
    """#16588 review P2/P3: re-ingesting with omitted topics/domain/summary
    preserves stored :Source metadata and _searchText tokens, and
    extract_session_v2 meta['warnings'] propagate into the result warnings."""
    sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path, mode="http")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    import tortoise.extractor_v2 as ev2

    def _fake_extract(model, conversation, **kw):
        return {
            "session_id": "ignored",
            "story_arc": "",
            "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": {
                "session_id": "ignored",
                "story_arc": "",
                "entities": [{"name": "Auth Gateway", "kind": "core:system"}],
                "events": [],
                "points": [],
                "operators": [],
                "supersessions": [],
                "client_commit_id": f"ccid-doc-{len(conversation)}",
            },
            "chain_notes": [],
            "link_before_create": [],
            "supersessions": [],
            "warnings": ["custom-v2-warning"],
            "minted_kinds": [],
            "stats": {},
            "errors": [],
        }

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    url = "https://docs.example.com/auth-plan"
    try:
        res1 = sdk._ingest_document_text(
            "SSO rollout v1.",
            title="Auth Plan",
            source_url=url,
            topics=["oauth", "sso"],
            domain="security",
            summary="Identity overview",
        )
        assert res1["status"] == "extracted", res1
        assert "custom-v2-warning" in res1["warnings"], res1

        proj = sdk._get_proj()
        row1 = proj.g.ro_query(
            "MATCH (s:Source {url:$u}) "
            "RETURN s.topics, s.domain, s.summary, s._searchText",
            params={"u": url},
        ).result_set
        assert row1, "expected :Source after initial ingest"
        assert list(row1[0][0] or []) == ["oauth", "sso"], row1
        assert row1[0][1] == "security", row1
        assert row1[0][2] == "Identity overview", row1
        assert "oauth" in str(row1[0][3] or "").lower(), row1
        assert "sso" in str(row1[0][3] or "").lower(), row1

        # Re-ingest changed text with topics/domain/summary omitted: stored metadata
        # and _searchText tokens must be preserved, and v2 warnings forwarded.
        res2 = sdk._ingest_document_text(
            "SSO rollout v2.",
            title="Auth Plan",
            source_url=url,
        )
        assert res2["status"] == "extracted", res2
        assert "custom-v2-warning" in res2["warnings"], res2

        row2 = proj.g.ro_query(
            "MATCH (s:Source {url:$u}) "
            "RETURN s.topics, s.domain, s.summary, s._searchText",
            params={"u": url},
        ).result_set
        assert row2, "expected :Source after re-ingest"
        assert list(row2[0][0] or []) == ["oauth", "sso"], row2
        assert row2[0][1] == "security", row2
        assert row2[0][2] == "Identity overview", row2
        assert "oauth" in str(row2[0][3] or "").lower(), row2
        assert "sso" in str(row2[0][3] or "").lower(), row2

        # #16588 review P3: when doc_id is passed, skipped_already_processed
        # returns effective_url (source_url), not the raw node id.
        skip_url = "corpus://acme-docs/auth-plan.md"
        first_doc = sdk._ingest_document_text(
            "Skipped-check auth plan v1.",
            title="Skipped Auth Plan",
            source_url=skip_url,
            doc_id="doc_custom_skip_url",
        )
        assert first_doc["status"] == "extracted", first_doc
        res_skip = sdk._ingest_document_text(
            "Skipped-check auth plan v1.",
            title="Skipped Auth Plan",
            source_url=skip_url,
            doc_id="doc_custom_skip_url",
        )
        assert res_skip["status"] == "skipped_already_processed", res_skip
        assert res_skip["source_url"] == skip_url, res_skip
    finally:
        ms._transport_mode.reset(tok)
        sdk.close()
