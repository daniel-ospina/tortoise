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
        monkeypatch.setattr(sdk_mod, "_build_session_llm_extractor", lambda: None)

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

        # 2. Once an extractor IS configured, re-ingesting the same URL extracts cleanly
        # (because needs_extraction stayed True under stored_no_extractor) and scrubs secrets.
        from tortoise.extractor import MockModel
        monkeypatch.setattr(
            sdk_mod,
            "_build_session_llm_extractor",
            lambda: sdk_mod._session_llm_extractor(MockModel("mock-point"), MockModel("mock-relation")),
        )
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
        class _BoomModel:
            id = "boom-model"

            def complete(self, *a, **k):
                raise RuntimeError("upstream 503")

        monkeypatch.setattr(
            sdk_mod,
            "_build_session_llm_extractor",
            lambda: sdk_mod._session_llm_extractor(_BoomModel(), _BoomModel()),
        )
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
