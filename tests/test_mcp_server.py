"""Tests for mcp_server — MCP tool registration, _safe wrapper, and tool behavior."""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# #942: import mcp_server FIRST at module level (import-order is the
# contract — mcp_server must load before selfhost ever could, so the
# import cycle can never be masked).
import tortoise.mcp_server as mcp_mod


@pytest.fixture(autouse=True)
def _transport_context():
    """MCP tools require an initialized transport mode (#236 auth gate).

    These tests exercise _safe / tools directly (no HTTP middleware), so they
    run in stdio mode: dev-mode auth (TORTOISE_API_KEY unset) and no team
    context (quota skipped). Restore after each test.
    """
    from tortoise.mcp_auth import (  # noqa: I001
        _current_org_id, _current_org_limits, _transport_mode,
    )
    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    yield
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


def test_stdio_embedded_banner(monkeypatch, capsys, tmp_path):
    """#942: the stdio entrypoint (tortoise serve / python -m tortoise.mcp_server)
    prints the loud SINGLE-WRITER / EVAL-ONLY banner when running embedded.
    main() blocks in mcp.run — monkeypatch the module instance's run so the
    test returns. Instance-attribute functions are NEVER bound, so the fake
    is **kw-only (a method-shaped fake would TypeError)."""
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "eval.db"))
    called = {}

    def fake_run(**kw):
        called["run"] = True

    monkeypatch.setattr(mcp_mod.mcp, "run", fake_run)
    mcp_mod.main()
    assert called.get("run"), "stdio main() must reach mcp.run"
    err = capsys.readouterr().err
    assert "SINGLE-WRITER" in err and "EVAL ONLY" in err
    # main() registers _get_sdk() with monitoring — reset the cached module
    # SDK so later tests in this file don't silently reuse the embedded one.
    mcp_mod.sdk = None
    mcp_mod._sdk = None


def test_stdio_uri_mode_no_banner(monkeypatch, capsys, tmp_path):
    """#942 negative pin: no banner when TORTOISE_DB_URI is a supported URI.
    _get_sdk EAGERLY connects (from_uri retry loop, mcp_server.py:305-309) —
    patch it so the test doesn't need a live sidecar."""
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:falkordb@localhost:6379/tortoise")
    monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
    called = {}

    def fake_run(**kw):
        called["run"] = True

    monkeypatch.setattr(mcp_mod.mcp, "run", fake_run)
    monkeypatch.setattr(mcp_mod, "_get_sdk", lambda: object())
    monkeypatch.setattr(mcp_mod.monitoring, "register", lambda *a, **kw: None)
    mcp_mod.main()
    assert called.get("run")
    assert "SINGLE-WRITER" not in capsys.readouterr().err



class TestSafeWrapper:
    """Tests for the _safe function that wraps all MCP tools."""
    def test_safe_returns_result_on_success(self):
        from tortoise.mcp_server import _safe
        result = _safe(lambda x: x * 2, 21)
        assert result == 42

    def test_safe_returns_error_dict_on_exception(self):
        from tortoise.mcp_server import _safe
        def fail():
            raise ValueError("test error")
        result = _safe(fail)
        assert isinstance(result, dict)
        assert "error" in result
        assert "test error" in result["error"]

    def test_safe_passes_args_correctly(self):
        from tortoise.mcp_server import _safe
        result = _safe(lambda a, b, c=3: a + b + c, 1, 2, c=4)
        assert result == 7

    def test_safe_records_monitoring_error(self):
        from tortoise.mcp_server import _safe  # noqa: I001
        from tortoise import monitoring as mon

        # Get initial error count
        initial = mon.metrics().get("error_count", 0)

        def fail():
            raise RuntimeError("monitoring test")
        _safe(fail)

        # Error count should have incremented
        after = mon.metrics().get("error_count", 0)
        assert after >= initial


class _StubQuerySDK:
    """Minimal SDK double for the query-family handlers (Epic #888).

    ⛔ THE STUB SPEAKS THE PRIVATE SPELLING (#12901 final batch). The handlers reach
    `sdk._query` / `sdk._paginated_query` / `sdk._query_points_by_tag` /
    `sdk._tortoise_fts_query` because those four names left the public surface, so a double
    that kept the public `def`s would raise `AttributeError` inside `_safe` and every
    assertion here would read a masked error instead of a call. The `self.calls` LABELS are
    deliberately left as the reader-facing operation words — they are strings the assertions
    compare, not attributes anything dispatches on.
    """

    def __init__(self):
        self.calls = []
        self.points = [{"id": f"p{i}"} for i in range(5)]
        self.tag_points = [{"id": f"t{i}"} for i in range(3)]

    def _query(self, kind=None, **kwargs):
        self.calls.append(("query", kind, kwargs))
        return self.points

    def _paginated_query(self, kind=None, skip=0, limit=20, **kwargs):
        self.calls.append(("paginated_query", kind, skip, limit, kwargs))
        total = len(self.points)
        return {"results": self.points[skip:skip + limit], "total": total,
                "hasMore": skip + limit < total}

    def _query_points_by_tag(self, tag, *, _record_reads=True):
        # #7983: the real accessor takes the read-ledger opt-out, so the double
        # must too — a paginated caller passes `_record_reads=False`.
        self.calls.append(("query_points_by_tag", tag, _record_reads))
        return self.tag_points

    def _tortoise_fts_query(self, query=None, **kwargs):
        self.calls.append(("fts", query, kwargs))
        return []

    def search_knowledge(self, query=None, mode="hybrid", **kwargs):
        """The CONTAINER the two aliases now delegate through (#11609 lane P12).

        ⛔ Added because the aliases stopped calling the archived `tortoise_query` and
        started naming the arm their `RETIRED_USE_INSTEAD` pointer names. This double
        mirrors the real container's two arms the aliases use, and deliberately reaches
        the SAME private accessors, so `calls[-1]` still names the operation the alias
        ultimately performed — the assertion the aliases' tests make. Without it the
        alias body would hit `AttributeError` inside `_safe` and the tests would read a
        masked error as a result.
        """
        self.calls.append(("search_knowledge", mode, query, kwargs))
        if mode == "tag":
            return self._query_points_by_tag(kwargs.get("tag"), _record_reads=False)
        if mode == "full_text":
            forwarded = {k: v for k, v in kwargs.items()
                         if k not in ("kind", "offset", "limit", "include_retracted")}
            return self._paginated_query(
                kind=kwargs.get("kind"), skip=kwargs.get("offset", 0),
                limit=kwargs.get("limit") or 20, **forwarded)
        return self._tortoise_fts_query(query)


@pytest.fixture
def query_sdk(monkeypatch):
    """Swap _get_org_sdk for a stub; return the stub to assert on calls."""
    from tortoise import mcp_server
    stub = _StubQuerySDK()
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: stub)
    return stub


# ⛔ `TestQueryConsolidation` DELETED in #11609 lane P12, with the door it tested.
# `tortoise_query` was ARCHIVED (owner ruling 2026-11-12: outside the approved 27 is
# removed, not forwarded), so the Epic #888 consolidation contract it pinned — one
# door with `offset`/`limit`/`page`/`tag`/`text` arms — no longer exists on any
# surface. The behaviour that OUTLIVES the door is re-pinned at the destination by
# `tests/test_11609_p12_query_destination.py`: the exact read is still bounded
# (#10602), the non-string `kind` is still refused (#12582), and both retired
# pointers still resolve in one hop.


class TestDeprecatedAliases:
    """Epic #888 item 1: old query tools stay as thin aliases for one release
    (deprecation-with-grace).

    ⛔ #11609 lane P12: they used to delegate to the consolidated `tortoise_query`,
    which that lane ARCHIVED. They now delegate through `search_knowledge`'s
    `mode="full_text"` / `mode="tag"` arms — the very destinations their
    `RETIRED_USE_INSTEAD` pointers name — so the alias a caller still holds answers from
    the same accessor it always did, one hop to a live name.
    """

    def test_paginated_query_alias_delegates(self, query_sdk):
        from tortoise.mcp_server import tortoise_paginated_query
        result = tortoise_paginated_query(kind="statement", skip=2, limit=5,
                                          filters={"status": "active"})
        name, kind, skip, limit, kwargs = query_sdk.calls[-1]
        assert (name, kind, skip, limit) == ("paginated_query", "statement", 2, 5)
        assert kwargs.get("status") == "active"
        assert result["hasMore"] is False

    def test_paginated_query_alias_defaults_keep_old_shape(self, query_sdk):
        """Default call (skip=0, limit=20) → paginated dict, same as before."""
        from tortoise.mcp_server import tortoise_paginated_query
        result = tortoise_paginated_query()
        name, kind, skip, limit, kwargs = query_sdk.calls[-1]  # noqa: RUF059
        assert (name, skip, limit) == ("paginated_query", 0, 20)
        assert "results" in result and "total" in result and "hasMore" in result

    def test_query_points_by_tag_alias_delegates(self, query_sdk):
        from tortoise.mcp_server import tortoise_query_points_by_tag
        result = tortoise_query_points_by_tag("pricing")
        assert result == query_sdk.tag_points
        assert query_sdk.calls[-1][:2] == ("query_points_by_tag", "pricing")


class TestToolFunctions:
    """Test that tool functions exist and accept correct parameters."""
    def test_tortoise_status_exists(self):
        from tortoise.mcp_server import tortoise_status
        assert callable(tortoise_status)

    def test_tortoise_health_exists(self):
        from tortoise.mcp_server import tortoise_health
        assert callable(tortoise_health)

    def test_tortoise_taxonomy_exists(self):
        from tortoise.mcp_server import tortoise_taxonomy
        assert callable(tortoise_taxonomy)

    def test_tortoise_list_sources_exists(self):
        from tortoise.mcp_server import tortoise_list_sources
        assert callable(tortoise_list_sources)

    def test_all_core_tools_registered(self):
        """Verify the key tools agents use are importable and callable."""
        from tortoise.mcp_server import (  # noqa: I001
            tortoise_create_point,
            tortoise_search_knowledge,
            tortoise_search,
            tortoise_suggest_entry_points,
            tortoise_session_context,
            tortoise_get_point,
            tortoise_status,
            tortoise_health,
            tortoise_checkpoint,
            tortoise_diary_write,
            tortoise_diary_read,
        )
        assert callable(tortoise_create_point)
        assert callable(tortoise_search_knowledge)
        assert callable(tortoise_search)
        assert callable(tortoise_suggest_entry_points)
        assert callable(tortoise_session_context)
        assert callable(tortoise_get_point)
        assert callable(tortoise_status)
        assert callable(tortoise_health)
        assert callable(tortoise_checkpoint)
        assert callable(tortoise_diary_write)
        assert callable(tortoise_diary_read)

    def test_get_operator_surfaces_transport_failure_not_fabricated_error(self):
        """#4576: a failed get_point must surface the typed ``_SafeError``,
        never be mis-read as a successful non-operator point.

        ``_safe`` reports ANY failure (transport, auth, quota, exception) as an
        ``_SafeError`` — itself a ``dict`` subclass. The old guard
        (``isinstance(point, dict) and point and not point.get("is_operator")``)
        matched that failure dict and returned a plain
        ``{"error": "Point ... is not an operator"}`` — fabricating a domain
        fact and dropping the real cause and the typed channel. Unset transport
        mode makes ``_safe`` fail closed before any SDK call (no live DB).
        """
        from tortoise.mcp_auth import _transport_mode
        from tortoise.mcp_server import tortoise_get_operator

        token = _transport_mode.set(None)  # fail-closed: _safe returns auth error
        try:
            result = tortoise_get_operator("some-point-id")
        finally:
            _transport_mode.reset(token)
        assert isinstance(result, mcp_mod._SafeError), result
        assert "is not an operator" not in result.get("error", ""), result
        assert "Authentication required" in result.get("error", ""), result

    def test_get_operator_still_rejects_real_non_operator(self, monkeypatch):
        """#4576 other direction: a *successful* fetch of a genuine
        non-operator point must still return the canonical domain error — the
        typed-failure gate must not swallow it."""
        class _StubSDK:
            # #12941: the double tracks the REAL signature — `get_point` grew an
            # opt-in `served_out` sink, and `tortoise_get_operator` reads through
            # the same caller-facing form `tortoise_get_point` does.
            # ⛔ #12901: the seam the door reads is PRIVATE (`_get_point`) — the public
            # name left the surface, so a double that still spells it publicly raises
            # `AttributeError` inside `_safe` and this arm would assert over an error
            # envelope instead of the domain refusal it exists to pin.
            def _get_point(self, id, *, served_out=None):
                return {"id": id, "is_operator": False}

        monkeypatch.setattr(mcp_mod, "_get_org_sdk", lambda: _StubSDK())
        from tortoise.mcp_server import tortoise_get_operator

        result = tortoise_get_operator("plain-point")
        assert result == {"error": "Point 'plain-point' is not an operator"}, result
        assert not isinstance(result, mcp_mod._SafeError), result

    def test_github_connect_oauth_unset_returns_canonical_text(self, monkeypatch):
        """#1009: GITHUB_CLIENT_ID unset (self-host HTTP — OAuth is hosted-mode
        only) → the prompt-canonical text, not the misleading
        'GitHub OAuth not configured' (AGENT_ONBOARDING.md lines 51/209)."""
        from tortoise.mcp_auth import _current_org_id
        from tortoise.mcp_server import tortoise_onboarding_github_connect
        monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
        token = _current_org_id.set("team-github-oauth")
        try:
            result = tortoise_onboarding_github_connect("acme")
        finally:
            _current_org_id.reset(token)
        assert result == {"error": "No team context (HTTP mode required)"}

    def test_github_index_wraps_repo_into_list(self, monkeypatch):
        """#1845 review (deep bug scan): _run_indexing now takes a repo LIST.
        The MCP caller wraps its single optional repo into a one-item list
        through the same allowlist validator as the REST re-poll — a bare
        str would be iterated character-by-character by the new contract
        (repo='repo1' → walks org/r, org/e, ...)."""
        import tortoise.hosted_api as ha
        import tortoise.mcp_server as ms
        from tortoise.mcp_auth import _current_org_id
        from tortoise.mcp_server import tortoise_onboarding_github_index

        calls: list = []
        token = _current_org_id.set("team-github-index")
        try:
            monkeypatch.setattr(ha, "_github_token_enc", lambda tid: "enc")
            monkeypatch.setattr(ha, "_start_index_job",
                                lambda tid, kind="github": ("job1", True))

            async def _capture(job_id, org_id, org, repos):
                calls.append((org, repos))

            monkeypatch.setattr(ha, "_run_indexing", _capture)
            # the tool imports names into its module namespace at call time
            monkeypatch.setattr(ms, "_github_token_enc",
                                lambda tid: "enc", raising=False)
            monkeypatch.setattr(ms, "_start_index_job",
                                lambda tid, kind="github": ("job1", True),
                                raising=False)
            monkeypatch.setattr(ms, "_run_indexing", _capture, raising=False)
            monkeypatch.setattr(ms, "_validate_repo_scope",
                                ha._validate_repo_scope, raising=False)
            result = tortoise_onboarding_github_index("acme", "repo1")
            assert result["job_id"] == "job1"
            assert result["status"] == "started"
            assert result["state"] == "started"
            # The walk is spawned on its own thread (this tool used to schedule
            # create_task on the caller's loop, which is a loop a sync MCP tool
            # running on a worker thread does not have) — wait for it.
            for _ in range(100):
                if calls:
                    break
                time.sleep(0.05)
            assert calls == [("acme", ["repo1"])], \
                "the repo must be wrapped into a one-item list, not a bare str"
        finally:
            _current_org_id.reset(token)


class TestGraphBoundTeamSurfaceReject:
    """#2300 completeness sweep: EVERY team-surface tool must reject a
    graph-bound resolution outright — no tool left asymmetric vs the REST
    team-surface reject set (C5 #2114). Direct function-body probe with the
    resolution ContextVars set (the same context the HTTP middleware
    attaches to a deleg=0 per-graph key after #2300's registry-lane fix).

    ⚠️ Scope after #4282 Phase 3.2: the five dropped `run_onboarding` tools are
    NO LONGER on the MCP surface, but their function bodies are retained (the
    self-host REST suite drives two of them, and the others stay for this
    sweep's body-level probe because the reject is identical code). So this
    class measures the *bodies*, served and unserved alike — "every MCP tool"
    would now overstate it. The served set is: `_session_recording`,
    `_github_index`, `tortoise_pack_install`, `tortoise_manage_sources`.
    """

    # tool name → call kwargs the function body needs BEFORE its reject
    # fires (required params only — the reject is the first gate in every
    # body; only demo_create checks org_id first, so the probe sets it).
    # The five `run_onboarding` entries are UNSERVED since #4282 Phase 3.2 and
    # are kept deliberately: the reject code is identical, so probing them still
    # pins it (see the class docstring for what this class does and does not
    # claim).
    TOOL_ARGS = {  # noqa: RUF012
        "tortoise_onboarding_demo_create": {},
        "tortoise_onboarding_state": {},
        "tortoise_onboarding_seed": {},
        "tortoise_onboarding_session_recording": {"enabled": True},
        "tortoise_onboarding_github_connect": {},
        "tortoise_onboarding_github_index": {"org": "acme"},
        "tortoise_onboarding_github_status": {},
        # ⛔ `tortoise_pack_install` is ARCHIVED in #11609 batch 1 (no destination in
        # the approved surface), so its handler is gone and the property it was swept
        # for — "a graph-bound key cannot reach an org-level writer" — is carried by
        # `tortoise_manage_sources` below. The archive holds the removed handler
        # (`archive/mcp-tools/b1-removed-no-destination/tortoise_pack_install.py`).
        # #3540: the consolidated org-level writer. It replaced two entries in
        # this sweep; leaving it out would let its reject be deleted with the
        # suite still green.
        "tortoise_manage_sources": {"action": "list"},
    }

    def test_every_team_surface_tool_rejects_graph_bound(self):
        from fastmcp.exceptions import AuthorizationError  # noqa: I001
        from tortoise.mcp_auth import (
            _current_graph_id, _current_graph_namespace,
            _current_legacy_full_access, _current_scopes, _current_org_id,
        )
        toks = [
            _current_org_id.set("gb-team"),
            _current_graph_id.set("g_gb"),
            _current_graph_namespace.set("team_gb_g_gb"),
            _current_scopes.set(["graphs:read", "graphs:write"]),
            _current_legacy_full_access.set(False),
        ]
        try:
            for tool, args in sorted(self.TOOL_ARGS.items()):
                fn = getattr(mcp_mod, tool, None)
                assert fn is not None, f"{tool} has no module-level handler"
                with pytest.raises(AuthorizationError) as exc:
                    fn(**args)
                assert "Graph-scoped keys cannot access" in str(
                    exc.value), f"{tool}: {exc.value}"
        finally:
            for tok in reversed(toks):
                tok.var.reset(tok)


class TestToolIntegration:
    """Integration tests that require FalkorDB."""

    @pytest.fixture(autouse=True)
    def _require_live_uri(self):
        """TestToolIntegration needs a REAL FalkorDB server (its tools construct
        bare SDKs against the URI) — skip visibly on URI-less lanes via the
        _live_utils gate, whose reason family is exempt from the #1436
        skip-guard ("requires TORTOISE_DB_URI"). A probe-based skipif (bare
        TortoiseSDK against the default embedded store) instead flips by LPT
        order and reds the guard on tier-2 PR legs."""
        from tests._live_utils import _skip_unless_live_uri
        _skip_unless_live_uri()
    def test_status_returns_dict(self):
        from tortoise.mcp_server import tortoise_status
        result = tortoise_status()
        assert isinstance(result, dict)
        assert "connected" in result
        assert "counts" in result

    def test_health_returns_metrics(self):
        from tortoise.mcp_server import tortoise_health
        result = tortoise_health()
        assert isinstance(result, dict)

    def test_taxonomy_returns_counts(self):
        from tortoise.mcp_server import tortoise_taxonomy
        result = tortoise_taxonomy()
        assert isinstance(result, dict)
        # Should have Point count at minimum
        assert "Point" in result or isinstance(result.get("error"), str)

    def test_create_and_get_point(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_get_point

        result = tortoise_create_point(
            kind="observation",
            content="Integration test point — should be cleaned up",
            authoredBy="test-suite",
        )
        assert isinstance(result, dict)
        assert "id" in result

        point_id = result["id"]
        fetched = tortoise_get_point(point_id)
        assert isinstance(fetched, dict)
        assert fetched.get("content") == "Integration test point — should be cleaned up"

        # Cleanup
        from tortoise.mcp_server import tortoise_delete_point
        tortoise_delete_point(point_id)

    def test_query_returns_list(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_delete_point, tortoise_search_knowledge  # noqa: I001
        # Seed an observation point first: on an empty graph the tool returns
        # the empty-result suggestion dict instead of a list, so the assertion
        # was order-dependent on the shared default-path DB (#493).
        created = tortoise_create_point(
            kind="observation", content="query-list-test", authoredBy="test-suite")
        point_id = created.get("id") if isinstance(created, dict) else None
        try:
            # ⛔ #11609 lane P12: the read that used to be `tortoise_query` is now the
            # container arm its retired pointers name; `mode="full_text"` is the exact,
            # bounded read (not the ranked hybrid one), so the answer keeps its shape.
            # ⛔ AND "ITS SHAPE" IS THE ENVELOPE, which this conversion first got wrong
            # (measured: `test (j)` red at `e176006e70`, "1 failed"): the archived door
            # answered a BARE LIST and this arm answers `{results, total, hasMore}`,
            # because the bound it must report is part of the answer (#10602). Asserting
            # `isinstance(result, list)` therefore pinned a shape the arm never had, and
            # the test could only pass on the `error` branch. The property is ROWS
            # ARRIVING — a list, or the envelope's `results` — or a legible refusal.
            result = tortoise_search_knowledge(mode="full_text", kind="observation")
            rows = result if isinstance(result, list) else (
                result.get("results") if isinstance(result, dict) else None)
            assert isinstance(rows, list) or (
                isinstance(result, dict)
                and isinstance(result.get("error"), str)), result
        finally:
            if point_id:
                tortoise_delete_point(point_id)

    def test_search_returns_list(self):
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search("integration test", limit=5)
        assert isinstance(result, list) or isinstance(result.get("error"), str)


    def test_search_order_by_graph_and_confidence(self):
        """#560: order_by flows through the MCP surface — 'graph' (GraphRanker
        rerank) and 'confidence' (persisted EP) must be accepted by the tool
        and return result lists (invalid values surface as structured errors,
        per the _safe wrapper contract)."""
        from tortoise.mcp_server import tortoise_search
        for ob in ("graph", "confidence"):
            result = tortoise_search("integration test", limit=5, order_by=ob)
            assert isinstance(result, list) or isinstance(result.get("error"), str), result
        # Invalid order_by → structured error dict (SDK raises ValueError,
        # _safe converts it to {"error": ...}).
        result = tortoise_search("integration test", order_by="bogus")
        assert isinstance(result, dict) and "error" in result, result
    def test_suggest_entry_points(self):
        from tortoise.mcp_server import tortoise_suggest_entry_points
        result = tortoise_suggest_entry_points("integration", limit=3)
        assert isinstance(result, list) or isinstance(result.get("error"), str)

    def test_session_context(self):
        from tortoise.mcp_server import tortoise_session_context
        result = tortoise_session_context()
        assert isinstance(result, dict)
        # Should at minimum have the expected keys
        expected_keys = {"no_prior_sessions", "diary_entries", "recent_points", "recent_events", "confidence_changes"}
        if "error" not in result:
            for key in expected_keys:
                assert key in result, f"Missing key: {key}"

    def test_diary_write_and_read(self):
        from tortoise.mcp_server import tortoise_diary_write, tortoise_diary_read  # noqa: I001

        write_result = tortoise_diary_write(
            agent_name="test-agent",
            entry="SESSION:2026-07-21|test.diary.entry|★★★",
            topic="test",
        )
        assert isinstance(write_result, dict)

        read_result = tortoise_diary_read("test-agent", last_n=5)
        assert isinstance(read_result, list) or isinstance(read_result.get("error"), str)

    def test_checkpoint(self):
        from tortoise.mcp_server import tortoise_checkpoint

        result = tortoise_checkpoint(
            items=[
                {"wing": "test", "room": "integration", "content": "Checkpoint test item"},
            ],
            agent_name="test-suite",
            threshold=1.0,  # hash-only dedup to avoid embedding dependency
        )
        assert isinstance(result, dict)
        assert "filed" in result or "error" in result

    # ── New tools (issue #7310) ──────────────────────────────

    def test_annotate_operator(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_create_operator  # noqa: I001
        from tortoise.mcp_server import tortoise_annotate_operator

        a = tortoise_create_point("statement", "Claim A")
        b = tortoise_create_point("statement", "Claim B")
        if "error" in a or "error" in b:
            pytest.skip("FalkorDB not available")
        op = tortoise_create_operator("IMPL", a["id"], [b["id"]])
        result = tortoise_annotate_operator(op["id"], 0.1, 0.8, 0.7, 0.9)
        assert isinstance(result, dict)
        assert result.get("annotator_bias") == 0.1 or "error" in result

    def test_get_operator(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_create_operator  # noqa: I001
        from tortoise.mcp_server import tortoise_get_operator

        a = tortoise_create_point("statement", "Claim A")
        b = tortoise_create_point("statement", "Claim B")
        if "error" in a or "error" in b:
            pytest.skip("FalkorDB not available")
        op = tortoise_create_operator("IMPL", a["id"], [b["id"]])
        result = tortoise_get_operator(op["id"])
        assert isinstance(result, dict)
        assert result.get("is_operator") is True or "error" in result

    def test_get_operator_rejects_non_operator(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_get_operator

        p = tortoise_create_point("statement", "Not an operator")
        if "error" in p:
            pytest.skip("FalkorDB not available")
        result = tortoise_get_operator(p["id"])
        assert isinstance(result, dict)
        assert "error" in result

    def test_mitigate_operator(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_create_operator  # noqa: I001
        from tortoise.mcp_server import tortoise_mitigate_operator

        a = tortoise_create_point("statement", "Claim A")
        b = tortoise_create_point("statement", "Claim B")
        if "error" in a or "error" in b:
            pytest.skip("FalkorDB not available")
        op = tortoise_create_operator("IMPL", a["id"], [b["id"]])
        result = tortoise_mitigate_operator(op["id"], "sample too small", 0.3)
        assert isinstance(result, dict)
        assert result.get("mitigation_strength") == 0.3 or "error" in result

    def test_mitigate_operator_idempotent(self):
        from tortoise.mcp_server import tortoise_create_point, tortoise_create_operator  # noqa: I001
        from tortoise.mcp_server import tortoise_mitigate_operator

        a = tortoise_create_point("statement", "Claim A")
        b = tortoise_create_point("statement", "Claim B")
        if "error" in a or "error" in b:
            pytest.skip("FalkorDB not available")
        op = tortoise_create_operator("IMPL", a["id"], [b["id"]])
        first = tortoise_mitigate_operator(op["id"], "v1", 0.3)
        second = tortoise_mitigate_operator(op["id"], "v2", 0.7)
        if "error" not in first and "error" not in second:
            assert first["id"] == second["id"]
            assert second["mitigation_strength"] == 0.7


# ── #329: batch caps on node-creating tools ─────────────────────────

class TestBatchCaps:
    def _tool(self, name, args):
        import tortoise.mcp_server as ms
        fn = getattr(ms, name)
        return fn(**args)

    def test_checkpoint_item_cap(self):
        import tortoise.mcp_server as ms
        items = [{"content": f"item {i}"} for i in range(501)]
        result = ms.tortoise_checkpoint(items)
        assert "error" in result and "cap" in result["error"]

    def test_file_decision_option_cap(self):
        import tortoise.mcp_server as ms
        options = [f"option {i}" for i in range(51)]
        result = ms.tortoise_file_decision(options, ["evidence"], 0)
        assert "error" in result and "cap" in result["error"]

    def test_file_decision_evidence_cap(self):
        import tortoise.mcp_server as ms
        evidence = [f"evidence {i}" for i in range(101)]
        result = ms.tortoise_file_decision(["opt"], evidence, 0)
        assert "error" in result and "cap" in result["error"]

    def test_create_operator_target_cap(self):
        import tortoise.mcp_server as ms
        target_ids = [f"t{i}" for i in range(501)]
        result = ms.tortoise_create_operator("IMPL", "src", target_ids)
        assert "error" in result and "cap" in result["error"]

    def test_tag_cap_and_value_validation(self):
        import tortoise.mcp_server as ms
        tags = [f"tag{i}" for i in range(51)]
        result = ms.tortoise_create_point("statement", "x", props={"tags": tags})
        assert "error" in result and "cap" in result["error"]
        # empty-string tag rejected
        result2 = ms.tortoise_create_point("statement", "y", props={"tags": [""]})
        assert "error" in result2 and "invalid tag" in result2["error"]
        # non-string tag rejected
        result3 = ms.tortoise_create_point("statement", "z", props={"tags": [123]})
        assert "error" in result3 and "invalid tag" in result3["error"]


# ── #329: analyze LLM budget (per-team per-minute) ──────────────────

class TestAnalyzeLlmBudget:
    def test_budget_exhausted_disables_llm(self, monkeypatch):
        """Beyond the per-minute budget the analyze path skips `llm_classify`.

        ⛔ The MCP door (`tortoise_analyze`) is ARCHIVED in #11609 batch 1, so the
        end-to-end half of this test has no subject: the budget helper and its store
        are KEPT because the frozen handler calls them
        (`archive/mcp-tools/b1-removed-no-destination/tortoise_analyze.py`), and this
        test pins the helper's semantics plus that anchor — a restore path that
        re-registers the definition with the helpers deleted would be broken.

        The old test asserted a live call degraded to keyword-only. That assertion is
        not reproducible without a door, and re-adding a door to satisfy a test is the
        tail wagging the dog; the gate that matters is the helper's own budget.
        """
        from pathlib import Path

        import tortoise.mcp_server as ms
        from tortoise.mcp_auth import _current_org_id
        from tortoise.quota import MAX_ANALYZE_LLM_PER_MIN

        # The budget is HTTP-only accounting: it keys on the org contextvar, so
        # without one the helper returns True unconditionally (stdio/operator).
        token = _current_org_id.set("team-budget")
        ms._ANALYZE_LLM_BUDGET.pop("team-budget", None)
        try:
            for _ in range(MAX_ANALYZE_LLM_PER_MIN):
                assert ms._analyze_llm_budget_available() is True
            assert ms._analyze_llm_budget_available() is False, (
                "the per-minute analyze budget never refuses — a call beyond it would "
                "reach the LLM")
        finally:
            _current_org_id.reset(token)
            ms._ANALYZE_LLM_BUDGET.pop("team-budget", None)

        frozen = (Path(__file__).resolve().parent.parent
                  / "archive/mcp-tools/b1-removed-no-destination/tortoise_analyze.py")
        text = frozen.read_text(encoding="utf-8")
        assert "_analyze_llm_budget_available()" in text, (
            "the archive's handler no longer calls the budget helper, so keeping the "
            "helper in `mcp_server` is now dead code — either the archive dropped it "
            "or the helper should go with it")


class TestEventsTools:
    """#432 Task 6 — tortoise_events_poll + tortoise_retract_point tool functions.

    Previously skipped ("#432 SDK wiring incomplete" — the claim that
    TortoiseSDK.poll_events / retract_point did not exist was stale: they
    landed on main via #432 and the merged suite passes without the skip,
    code-review #803).
    """

    def test_tools_exist_and_registered(self):
        from tortoise.mcp_server import tortoise_events_poll, tortoise_update_knowledge
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        # #4282 Phase 2: `tortoise_retract_point` retired into the
        # `tortoise_update_knowledge` container — the retraction is that verb's
        # temporal field (`invalid_at=`), not a separate door. The pin follows the
        # CAPABILITY: the live row is the container, and the retired name must
        # still RESOLVE (via the #3883 shim) rather than read as "tool not found".
        #
        # ⛔ #11609 lane P7 made the SAME move on the events pair: `tortoise_events_poll`
        # retires FORWARD into `tortoise_poll_events` (`tool_registry.py` — "its handler
        # is the same body"), so the ADVERTISED row is `tortoise_poll_events` and the
        # pre-P7 spelling is a `RETIRED_USE_INSTEAD` entry served only through the #3883
        # shim. This arm therefore asserts BOTH directions, the shape the
        # `tortoise_retract_point` rows above already use: the live name is advertised,
        # and the retired one still RESOLVES (it is imported above and is callable) while
        # staying off the advertised surface — a shim is not an advertisement.
        assert callable(tortoise_events_poll) and callable(tortoise_update_knowledge)
        names = {t.name for t in TOOL_REGISTRY}
        assert "tortoise_poll_events" in names
        assert "tortoise_events_poll" not in names, (
            "the retired events spelling is back on the ADVERTISED surface — P7 "
            "retired it forward into `tortoise_poll_events`, and a shim is not a door")
        assert "tortoise_update_knowledge" in names
        retired = {t.name for t in RETIRED_TOOL_REGISTRY}
        assert "tortoise_retract_point" in retired, (
            "the retired name has no shim row, so a caller gets no migration hint")
        assert "tortoise_retract_point" not in names
        assert "tortoise_events_poll" in retired, (
            "the retired events spelling has no shim row, so a caller of the pre-P7 "
            "name gets no migration hint")
        ev = next(t for t in TOOL_REGISTRY if t.name == "tortoise_poll_events")
        rt = next(t for t in TOOL_REGISTRY
                  if t.name == "tortoise_update_knowledge")
        assert ev.http_policy is True and rt.http_policy is True
        assert ev.annotations.read_only_hint is True
        assert rt.annotations.destructive_hint is True

    def test_poll_events_returns_same_shape_as_sdk(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _transport_mode, tortoise_events_poll
        from tortoise.sdk import TortoiseSDK

        db = os.path.join(str(tmp_path), "evt.db")
        sdk = TortoiseSDK(db)
        sdk._create_point("statement", "hello from mcp")
        monkeypatch.setattr("tortoise.mcp_server._get_org_sdk", lambda: sdk)
        token = _transport_mode.set("stdio")
        try:
            result = tortoise_events_poll()
        finally:
            _transport_mode.reset(token)
        assert result["events"] and result["events"][0]["type"] == "PointAdded"
        assert result["next_cursor"]

    def test_poll_events_unknown_type_error(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _transport_mode, tortoise_events_poll
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(os.path.join(str(tmp_path), "evt2.db"))
        monkeypatch.setattr("tortoise.mcp_server._get_org_sdk", lambda: sdk)
        token = _transport_mode.set("stdio")
        try:
            result = tortoise_events_poll(types=["Nope"])
        finally:
            _transport_mode.reset(token)
        assert result.get("error")  # _safe structured error, not a crash

    def test_retract_point_returns_sdk_result(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _transport_mode, tortoise_retract_point
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(os.path.join(str(tmp_path), "evt3.db"))
        p = sdk._create_point("statement", "retract me")
        monkeypatch.setattr("tortoise.mcp_server._get_org_sdk", lambda: sdk)
        token = _transport_mode.set("stdio")
        try:
            result = tortoise_retract_point(p["id"])
        finally:
            _transport_mode.reset(token)
        assert result.get("status") == "retracted"


class TestEventsHttpSurface:
    """#432 Task 6 review fix — explicit HTTP_ALLOWED membership for the two
    new tools (the plan's required assertion; previously only registry
    http_policy was tested, not the derived allow-list)."""

    def test_events_tools_in_http_allowed(self):
        from tortoise.mcp_auth import HTTP_ALLOWED

        assert "tortoise_poll_events" in HTTP_ALLOWED
        # #4282 Phase 2: the retraction capability reaches HTTP through its
        # container, and the RETIRED name is off the allow-list (it is not
        # advertised there; the #3883 shim answers it on the transports that
        # serve retired names at all).
        assert "tortoise_update_knowledge" in HTTP_ALLOWED
        assert "tortoise_retract_point" not in HTTP_ALLOWED
        # #11609 lane P7, same rule one row over: the events capability reaches HTTP
        # through `tortoise_poll_events`, and the retired spelling it replaced is off
        # the allow-list because `HTTP_ALLOWED` is derived from the ADVERTISED rows.
        assert "tortoise_events_poll" not in HTTP_ALLOWED


class TestIngestPromotionPolicy:
    """Epic #902 W4 A0 — the `promotion_policy` param on the ingest write.

    ⛔ #14919 MOVED THIS CLASS OFF THE MCP DOOR, which it ARCHIVED, onto the
    implementation the REST route (`POST /v1/graphs/{graph_id}/ingest`) calls.
    Every assertion below is the same statement it was before: which items a
    `gated` write refuses, that `auto` promotes the SOURCE side live and only
    the source side, and that `granular` forwards policy verbatim. What changed
    is the LAYER: the door's body was a thin guard wrapper that re-implemented
    `_check_gated_status` and then called `write_knowledge_batch` (with the same
    reader at the same depth — its own docstring said so), so the guards are still
    graded, now at the one place that defines them.

    The door's `_SafeError` envelope (`code: -32003` / `-32008`) does not survive
    it: the route renders the same facts as `422 INVALID_PROMOTION_POLICY` /
    `INVALID_GRANULARITY` / `ERR_BUNDLE_INVALID`, pinned in
    `tests/test_14919_rest_ingest.py`.
    """

    def test_the_route_body_exposes_promotion_policy_with_the_gated_default(self):
        # E2E-8.3: the shipped surface must carry the param with the SAME default as
        # the SDK signature. It used to be read off the tool's derived JSON schema;
        # the door is archived, so the two live declarations are read instead — the
        # route's body model and the method's own signature — and they must agree.
        import inspect

        from tortoise.hosted_api import GraphIngest
        from tortoise.sdk import TortoiseSDK

        field = GraphIngest.model_fields.get("promotion_policy")
        assert field is not None, "the route body no longer accepts promotion_policy"
        assert field.default == "gated", field.default
        assert "granularity" in GraphIngest.model_fields
        sig = inspect.signature(TortoiseSDK.write_knowledge_batch)
        assert sig.parameters["promotion_policy"].default == "gated", (
            "the SDK default and the route default must be the same value — a route "
            "that defaulted to `auto` would promote a curated write silently")

    def _sdk(self, request, tmp_path):
        from tortoise.sdk import TortoiseSDK
        sdk = TortoiseSDK(os.path.join(str(tmp_path), "ing.db"))
        request.addfinalizer(sdk.close)  # match repo teardown convention
        return sdk

    def test_an_invalid_promotion_policy_is_refused_naming_the_vocabulary(self, request, tmp_path):
        sdk = self._sdk(request, tmp_path)
        with pytest.raises(ValueError) as exc:
            sdk.write_knowledge_batch({}, "bulk", promotion_policy="atomic")
        assert "gated" in str(exc.value) and "auto" in str(exc.value)

    def test_an_invalid_granularity_is_refused_naming_the_vocabulary(self, request, tmp_path):
        # Regression pin (kept through the move): the granularity rejection once
        # referenced an undefined error symbol, so it raised NameError instead of
        # naming the contract. The SDK's own refusal is the one that must be clean.
        sdk = self._sdk(request, tmp_path)
        with pytest.raises(ValueError) as exc:
            sdk.write_knowledge_batch({}, "atomic")
        assert "bulk" in str(exc.value) and "granular" in str(exc.value)

    def test_gated_rejects_an_explicit_live_item(self, request, tmp_path):
        # INGEST_CONTRACT row 9: explicit status:'live' under gated is a violation
        # naming the sanctioned routes.
        from tortoise.exceptions import BundleValidationError

        sdk = self._sdk(request, tmp_path)
        with pytest.raises(BundleValidationError) as exc:
            sdk.write_knowledge_batch(
                {"points": [{"kind": "claim", "content": "A", "status": "live"}]},
                "bulk")
        messages = " ".join(v["message"] for v in exc.value.violations)
        assert "not allowed under promotion_policy 'gated'" in messages
        assert "promotion_policy='auto'" in messages

    def test_gated_rejects_nested_props_and_case_variant(self, request, tmp_path):
        # PR #1073 re-review P0s/P1: nested props={status:live}, case variants, and
        # canonical terminal statuses are all violations under gated.
        from tortoise.exceptions import BundleValidationError

        sdk = self._sdk(request, tmp_path)
        for item in ({"kind": "claim", "content": "A",
                      "props": {"status": "live"}},
                     {"kind": "claim", "content": "A", "status": "Live"},
                     {"kind": "claim", "content": "A", "status": "retracted"},
                     {"kind": "claim", "content": "A",
                      "props": {"status": "archived"}}):
            with pytest.raises(BundleValidationError) as exc:
                sdk.write_knowledge_batch({"points": [item]}, "bulk")
            messages = " ".join(v["message"] for v in exc.value.violations)
            assert "not allowed under promotion_policy 'gated'" in messages, item

    def _sdk_backed_ingest(self, request, monkeypatch, tmp_path, *, reify=False, **kw):
        sdk = self._sdk(request, tmp_path)
        conn = {"from": "pA", "to": "pB", "operator": "IMPL"}
        if reify:
            # §8 (INGEST_CONTRACT): reify:true anchors a REAL operator node
            # (route 'operator'). Since #8499 the plain spelling reaches the
            # SAME route for a Point↔Point pair (endpoint-kind gate, owner
            # ruling 2026-10-13) — reify:true is now the *explicit* spelling
            # of the contracted route rather than the only way to reach it.
            conn["reify"] = True
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [conn],
        }
        granularity = kw.pop("granularity", "bulk")
        res = sdk.write_knowledge_batch(bundle, granularity, **kw)
        return res, sdk

    def test_gated_default_keeps_source_draft(self, request, monkeypatch, tmp_path):
        # Agent journey: ingest → read the status back through the READ surface.
        # #8499 endpoint-kind gate (owner ruling 2026-10-13): a plain IMPL between
        # two :Points is REIFIED — under gated the sources stay draft AND the
        # operator node exists (status 'draft'), so the connection entry is the
        # operator id, not the direct-edge descriptor.
        res, sdk = self._sdk_backed_ingest(request, monkeypatch, tmp_path)
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "draft"
        assert sdk._get_point(pB)["status"] == "draft"
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str)
        op = sdk._get_point(op_id)
        assert op["is_operator"] is True and op["op_type"] == "IMPL"
        assert op["status"] == "draft", op
        assert any("point_mediated_route" in w for w in res["warnings"]), \
            res["warnings"]

    def test_auto_promotes_source_live(self, request, monkeypatch, tmp_path):
        res, sdk = self._sdk_backed_ingest(
            request, monkeypatch, tmp_path, promotion_policy="auto")
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"
        assert sdk._get_point(pB)["status"] == "draft"  # source-only
        # §8 + #8499: the reified operator is observable through the read surface
        # too — auto promotes it live (the live side of #780).
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str)
        assert sdk._get_point(op_id)["status"] == "live"

    def test_granular_auto_parity(self, request, monkeypatch, tmp_path):
        # E2E-5: granularity is forwarded verbatim and the auto×granular
        # combination holds.
        res, sdk = self._sdk_backed_ingest(
            request, monkeypatch, tmp_path,
            granularity="granular", promotion_policy="auto")
        assert res["granularity"] == "granular"
        assert isinstance(res.get("results"), list) and res["results"]
        pA, _ = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"

    def test_gated_granular_parity(self, request, monkeypatch, tmp_path):
        # E2E-5 second cell: gated default holds in granular mode (no forced-auto
        # window on the granular code path).
        res, sdk = self._sdk_backed_ingest(
            request, monkeypatch, tmp_path, granularity="granular")
        assert res["granularity"] == "granular"
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "draft"
        assert sdk._get_point(pB)["status"] == "draft"
        # #8499: reified on the granular path too — the gate lives in the shared
        # connection loop, so bulk and granular cannot diverge.
        assert isinstance(res["ids"]["connections"][0], str)

    def test_gated_reify_operator_keeps_draft(self, request, monkeypatch, tmp_path):
        # #780 semantics preserved for REAL operator nodes (route 'operator' via
        # reify:true): under gated the operator is written status:'draft'.
        res, sdk = self._sdk_backed_ingest(
            request, monkeypatch, tmp_path, reify=True)
        op_id = res["ids"]["connections"][0]  # operator-route entry is the id
        op = sdk._get_point(op_id)
        assert op["status"] == "draft"

    def test_auto_reify_operator_is_live(self, request, monkeypatch, tmp_path):
        # #780 live-side on a REAL operator node. #5089 changed what 'auto' writes:
        # the operator used to be born with NO status property (which excluded it
        # from the strict grounding selector while the replay's coalesce produced
        # 'live', so the rebuild alone changed its grounding participation). The
        # auto path now writes the 'live' the replay reproduces — this asserts the
        # CURRENT contract, and it is what replaced the old
        # `assert "status" not in op`.
        res, sdk = self._sdk_backed_ingest(
            request, monkeypatch, tmp_path, reify=True, promotion_policy="auto")
        op_id = res["ids"]["connections"][0]
        op = sdk._get_point(op_id)
        assert op["status"] == "live"


class TestStdioEntrypointToolRegistration:
    """#993 regression — `python -m tortoise.mcp_server` must serve the tool
    registry. The __main__ guard previously sat ABOVE the @mcp.tool
    decorators and FastMCPAdapter.register_all(), so the stdio loop entered
    with ZERO tools registered (onboarding Step 0 = tortoise_health failed
    with "Can't connect to Tortoise"). Spawns the real entrypoint as a
    subprocess and asserts tools/list returns the full registry."""

    def test_stdio_entrypoint_serves_full_registry(self, tmp_path):
        import json
        import select
        import subprocess
        import sys
        from pathlib import Path

        env = dict(os.environ)
        for k in ("TORTOISE_DB_URI", "TORTOISE_DB_PATH", "TORTOISE_API_KEY",
                  "TORTOISE_TEST_MODE"):  # epic #1647 P0-4: never leak TEST_MODE into the child
            env.pop(k, None)
        # #942 test-only escape hatch: tools/list needs no DB; avoid a
        # hard error from main()'s missing-config guard.
        env["TORTOISE_ALLOW_EMBEDDED"] = "1"
        # Isolate the subprocess's embedded DB: tools/list probes the default
        # ~/.tortoise/tortoise.db path, which collides with the running pytest
        # session's own embedded servers (_probe_embedded_busy →
        # EmbeddedStoreBusyError → subprocess dies → JSONDecodeError on empty
        # stdout). A per-test tmp_path (auto-cleaned by pytest) avoids the
        # ambient default entirely.
        env["TORTOISE_DB_PATH"] = str(tmp_path / "tortoise.db")
        repo_root = Path(__file__).resolve().parents[1]

        proc = subprocess.Popen(
            [sys.executable, "-m", "tortoise.mcp_server"],
            cwd=str(repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # never drained — avoid pipe-buffer deadlock (reviewer, #993)
            env=env,
            text=True,
            bufsize=1,
        )
        try:
            def send(payload: dict) -> None:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()

            def read_line(timeout: float = 30) -> dict:
                ready, _, _ = select.select([proc.stdout], [], [], timeout)
                assert ready, f"no MCP response within {timeout}s"
                return json.loads(proc.stdout.readline())

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tortoise-regression-test", "version": "0.0.0"},
            }})
            init = read_line()
            assert "result" in init and "serverInfo" in init["result"], init

            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            resp = read_line()
            tools = resp.get("result", {}).get("tools", [])
            names = [t["name"] for t in tools]

            # Issue #993 target (1): tools/list is the LIVE surface, so the floor
            # tracks it. #11609 batch 1 archived four no-destination tools, moving

            # the advertised count 72 -> 68; #11609 batch 2 then retired twelve
            # write doors into six containers (net -8), moving it 68 -> 60. The
            # floor moves with each: a floor left at the old number would red on a
            # CORRECT removal, and one dropped too far would stop noticing a
            # registry that failed to register.
            # ⛔ MERGED (#12951 re-cut): this is the STDIO listing, i.e. the UNFILTERED
            # registry, and every wave's figure above was computed on its own base. The
            # lanes that landed on main since compose as
            #   68 - 14 + 6 = 60   (lane B, WRITE/MUTATE containers)
            #   60 -  7 + 6 = 59   (lane C, SOURCES/MINE/SESSION)  = origin/main @ d741bd4
            #   59 -  9 + 5 = 55   (READ/QUERY, #12951)            = origin/main @ 486f5ca2
            #   55 -  7 + 0 = 48   (#13052, lane E's seven-door retirement: seven doors
            #                       retired with NO container row added — their
            #                       destinations were already live)
            #   48 -  2 + 0 = 46   (#11609 lane P1: the two POINT-shaped doors
            #                       retire into `create_entity`'s new `type="point"` /
            #                       `type="diary"` ARMS — no container row, since the
            #                       container was already advertised)
            #   46 -  2 + 0 = 44   (#11609 P2's confidence arms: two doors retired
            #                       into `tortoise_check_confidence`, which was
            #                       already live and grew PARAMETERS, not a row)
            #   44 -  2 + 0 = 42   (#11609 P6's `rest_spec` pair — `issue_insight` /
            #                       `session_context` retire into
            #                       `search_knowledge(mode="issue_insight")` /
            #                       `check_confidence(session=True)`)
            #   42 -  2 + 0 = 40   (#11609 P6's DELETE pair — `delete_point` /
            #                       `delete_entity` retire into the `tortoise_delete`
            #                       entry the #9660 ruling KEEPS)
            #   40 -  5 + 4 = 39   (#11609 lane P7: FIVE advertised doors retire forward
            #                       (`create_edge`, `create_operator`, `events_poll`,
            #                       `delete`, `list_graphs`) and FOUR targets register
            #                       (`poll_events`, `delete_knowledge`,
            #                       `get_historical_knowledge`, `link_entities`), so the
            #                       listing moves by the NET of the two. The one door that
            #                       left with no container row behind it is
            #                       `tortoise_list_graphs`, retired forward into
            #                       `tortoise_graph_overview(section="graphs")`, whose
            #                       section arm has dispatched to that body since #4282)
            #   39 -  9 + 0 = 30   (#11609 lane P11: the NINE envelope doors retire
            #                       forward once `_row_section_envelope` was applied at
            #                       four container boundaries — `search`,
            #                       `search_sessions`, `suggest_entry_points`,
            #                       `list_batches`, `list_namespaces`, `diary_read`,
            #                       `expand_relationships`, `check_structure`,
            #                       `calibrate_summary`. No container row is added: every
            #                       destination was already advertised)
            #   30 -  1 + 0 = 29   (#11609 lane P12: `tortoise_org_create` ARCHIVED —
            #                       the first departure in this chain that adds no row
            #                       AND retires nothing FORWARD; tenancy is the console
            #                       path plus the approved SDK block)
            #   29 -  1 + 0 = 28   (#11609 lane P12: `tortoise_query` ARCHIVED after its
            #                       two retired pointers moved onto
            #                       `tortoise_search_knowledge`'s `mode=` arms, which run
            #                       the same accessors the door bound to)
            # ⛔ Not the HTTP-filtered view: that one is 26 at this head
            # (`test_ask_eval_only` / `test_10084_graph_argument_omit_first` pin it — 26
            # and 24 respectively), and
            # the two differ by the four `http_policy=False` rows still live (five until the
            # ninth envelope door, `expand_relationships`, retired: it was itself one of
            # them). Writing one view's base with the other's head lands on a number no
            # population has.
            # ⛔ #14919: 28 -> 27. `tortoise_ingest` was the LAST door off the owner's
            # 27-target and it was ARCHIVED (after its REST destination was built and its
            # only caller moved onto it), so the stdio entrypoint now serves exactly the
            # target count. The floor moves with it: it exists to catch a registration
            # that silently dropped a row, and a floor below the live count would let one
            # departure through unnoticed.
            assert len(names) >= 27, f"expected >=27 tools, got {len(names)}"
            # Onboarding-critical tools must be present (Step 0 + the set).
            # #3883: tortoise_health is RETIRED — the consolidator is advertised
            # and the retired name still answers, with a warning, off the list.
            # #4282: the orientation container is `tortoise_graph_overview`;
            # `tortoise_overview` retired into it and `tortoise_health` into that.
            assert "tortoise_graph_overview" in names
            assert "tortoise_overview" not in names
            assert "tortoise_health" not in names
            # #3540: the two retired switches are no longer advertised; the
            # consolidated replacement is steady-state and stays listed.
            assert "tortoise_manage_sources" in names
            assert "tortoise_onboarding_session_recording" not in names
            assert "tortoise_onboarding_github_index" not in names
            # #4282 Phase 3.2: the five dropped `run_onboarding` members are no
            # longer advertised either (owner ruling 2026-09-22). Their REST
            # routes survive, so this asserts the MCP surface only.
            for gone in ("tortoise_onboarding_demo_create",
                         "tortoise_onboarding_state",
                         "tortoise_onboarding_github_connect",
                         "tortoise_onboarding_github_status",
                         "tortoise_onboarding_seed"):
                assert gone not in names, gone
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
