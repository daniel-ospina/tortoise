"""Test tool registry: Gate 1 equivalence + adapter cutover tests."""
from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from fastmcp import FastMCP
from fastmcp.tools import FunctionTool
from mcp.types import ToolAnnotations


class TestFastMCPAddToolSpike:
    """Gate 0: Validate FastMCP's add_tool(from_function(annotations=...))."""

    def test_from_function_with_annotations(self):
        """FunctionTool.from_function preserves annotations."""
        def my_tool(x: int) -> int:
            """A test tool."""
            return x + 1

        tool = FunctionTool.from_function(
            my_tool,
            name="my_tool",
            description="A test tool.",
            annotations=ToolAnnotations(
                readOnlyHint=True,
                idempotentHint=True,
                destructiveHint=False,
            ),
        )
        assert tool.name == "my_tool"
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.idempotent_hint is True
        assert tool.annotations.destructive_hint is False

    def test_add_tool_registers_in_list(self):
        """add_tool() makes the tool appear in _list_tools()."""
        async def _check():
            mcp = FastMCP("test_spike")
            mcp.add_tool(FunctionTool.from_function(
                lambda x: x,
                name="spike_echo",
                description="Echo tool for spike.",
                annotations=ToolAnnotations(readOnlyHint=True),
            ))
            tools = await mcp._list_tools()
            tool_names = [t.name for t in tools]
            assert "spike_echo" in tool_names
            # Verify annotations survive the round-trip
            spike = next(t for t in tools if t.name == "spike_echo")
            assert spike.annotations.read_only_hint is True

        asyncio.run(_check())


class TestRegistryEquivalence:
    """Gate 1: Derived HTTP_ALLOWED == literal HTTP_ALLOWED."""

    def test_derived_http_allowed_equals_literal(self):
        """HTTP_ALLOWED stays derived from the registry (#454).

        This is the explicit "HTTP_ALLOWED is registry-derived" pin — it only
        catches a future regression to a hand-maintained literal. The
        *operator-only exclusion* property lives in TestCapabilityModel
        (#4113), keyed on the operation, not on a tool-name string.
        """
        from tortoise.tool_registry import TOOL_REGISTRY  # noqa: I001
        from tortoise.mcp_auth import HTTP_ALLOWED

        derived = frozenset(t.name for t in TOOL_REGISTRY if t.http_policy)
        assert derived == HTTP_ALLOWED, (
            f"Derived HTTP_ALLOWED mismatch:\n"
            f"  In derived but not set: {derived - HTTP_ALLOWED}\n"
            f"  In set but not derived: {HTTP_ALLOWED - derived}"
        )

    def test_registry_count(self):
        """56 live tools = 98 − 16 owner-approved retirements (#3863) − 1 − 5 + 1 − 5 − 4 − 9 + 5 − 14 + 6.

        The −1 is #3540 ruling B: the two per-source switches were consolidated into
        `tortoise_manage_sources`, which is the ruling's own requirement ("the surface
        ends up one tool fewer, not more"). The census is bumped per add — and, here,
        per approved CONSOLIDATION.

        #4282 (this change): the `graph_overview` container absorbs FIVE advertised
        names (`overview`, `summarize_structure`, `validate_domain`, `audit`,
        `dream_health`) and adds itself — 81 − 5 + 1 = 77. `check_structure` is absorbed
        as a SECTION while its door stays live, because it is the one member carrying the
        #8482 wrap-envelope repair that a `-> Any` container cannot. The approved target
        is 27 advertised tools; `tools/surface-target-check.py` is what measures the
        distance to it, and this pin moves with every landed container batch.

        #4282 Phase 3.2 (main): the five `run_onboarding` tools
        (`tortoise_onboarding_state`, `_seed`, `_demo_create`,
        `_github_connect`, `_github_status`) were DELETED from the registry on the
        2026-09-22 owner ruling (`run_onboarding` dropped for `check_connection`),
        so they are neither live nor retired — they have no replacement NAME to
        redirect to. 77 − 5 = 72. The two moves are independent (disjoint name
        sets) and compose: neither side's own figure survives the merge.

        #11609 batch 2 (this change): the SOURCES/MINE/SESSION containers landed —
        `tortoise_register_source`, `tortoise_manage_source_trust`,
        `tortoise_index_sources_from_directory`, `tortoise_mine_knowledge_from_session`,
        `tortoise_mine_knowledge_from_directory` and `tortoise_check_connection` — and
        SEVEN advertised members retired INTO them (`tortoise_create_source`,
        `tortoise_assess_source`, `tortoise_set_source_tier`, `tortoise_index_files`,
        `tortoise_checkpoint`, `tortoise_session_capture`, `tortoise_mine_conversations`).
        Six in, seven out: 68 − 7 + 6 = **67** live, 23 + 7 = 30 retired. The retired
        names keep their shims (#3883), which is why the ADVERTISED count falls while
        the SERVED count does not.

        #11609 batch 1: four no-destination tools were ARCHIVED —
        `tortoise_analyze`, `tortoise_backfill_v25`, `tortoise_packs_list`,
        `tortoise_pack_install` — so they are off the LIVE count and in NEITHER
        registry: an archived name does not resolve at all, and a
        `RETIRED_USE_INSTEAD` forward entry would make it SERVED again, which
        `tools/archive_surface.py check` refuses by design (a forward entry is still
        inside the product). They are the same shape as the five #4282 removals
        above — no replacement NAME to redirect to. 72 − 4 = **68** live, 23 retired;
        the archival is its own move, disjoint from both above, which is why this
        docstring's arithmetic has to name it.

        #11609 Phase 2 (this change): the READ/QUERY container family. FIVE container
        rows arrived — `tortoise_search_knowledge`, `tortoise_list_knowledge`,
        `tortoise_check_confidence`, `tortoise_explore_connections`,
        `tortoise_review_link_candidates` — and NINE member doors retired into them:
        `tortoise_belief_timeline`, `tortoise_list_topics`, `tortoise_provenance`,
        `tortoise_get_confidence`, `tortoise_entity_profile`, `tortoise_traverse`,
        `tortoise_review_connections`, `tortoise_list_dedup_candidates`,
        `tortoise_get_source_reliability`. 68 − 9 + 5 = **64** live, 23 + 9 = **32**
        retired. ⛔ `tortoise_issue_insight` and `tortoise_session_context` are NOT
        in that nine: each carries a `rest_spec` (`GET /v1/issue-insight`,
        `GET /v1/context`), and retiring the registry entry would delete its REST
        route with it — a public API removal, not a rename (the reason is spelled
        out at `tortoise/tool_registry.py:2596-2601`). The membership above is
        re-derived from `RETIRED_USE_INSTEAD`, not typed: `config/surface-order.yml`
        records the same nine.
        ⛔ SIX of the family's members were DELIBERATELY live through the waves above —
        `search_sessions`, `suggest_entry_points`, `list_batches`,
        `list_namespaces`, `diary_read`, `expand_relationships` — because each
        declares a list envelope, which is what carries the #8482 failure repair; they
        answered through their containers from the start and retired in **#11609 lane P11**
        with the envelope, in the batch that gave the containers one.

        #11609 lane P11 (THIS PR): NINE envelope doors retire FORWARD and NO container is
        added — 39 − 9 = **30** live, 73 + 9 = **82** retired. The nine are `search`,
        `search_sessions`, `suggest_entry_points`, `list_batches`, `list_namespaces`,
        `diary_read`, `expand_relationships`, `check_structure` and `calibrate_summary`.
        The enabling change is NOT an annotation: `_row_section_envelope` is applied at
        four container boundaries, so a LIST arm ships the door's own
        `{"result": [...]}` bytes and a MAPPING arm is returned untouched — which is why
        the `list[dict] | dict` union (and its customer-visible re-wrap of
        `list_knowledge(kind="claim")`) was not needed. What is left off-target is THREE:
        `tortoise_query` (the paged destination of two already-retired pointers) plus
        `tortoise_org_create` and `tortoise_ingest` (no MCP destination — archive batches).

        #11609 lane B (#4282 Phase 2, the WRITE/MUTATE containers): FOURTEEN advertised
        names retire into SIX approved containers and the six containers arrive —
        64 − 14 + 6 = **56** live, 32 + 14 = **46** retired. The move is a net −8 and it
        is the approved direction; every retired name still ANSWERS through the #3883
        shim, so the SERVED set rises 96 → 102 with the six container rows and no
        capability is lost.

        ⛔ MERGED (#12951 re-cut): every wave figure above was derived against ITS OWN
        base, and the branch was then re-cut four times as main landed the sibling
        lanes. The pins below are therefore re-derived on the MERGED tree — neither
        side's number survives the merge, and inheriting either one silently mis-pins
        the surface. The composition, in the order the waves landed on main:

            68 − 14 + 6 = 60   lane B (WRITE/MUTATE containers)
            60 −  7 + 6 = 59   lane C (SOURCES/MINE/SESSION)
            59 −  9 + 5 = 55   #12951 (READ/QUERY)              = origin/main @ 486f5ca
            55 −  7 + 0 = 48   #13052 (door retirement, lane E)
            48 −  2 + 0 = 46   #11609 lane P1 (the two POINT-shaped doors)
            46 −  2 + 0 = 44   #11609 lane P2 (confidence arms)
            44 −  2 + 0 = 42   #11609 lane P6 (the two `rest_spec` doors)
            42 −  2 + 0 = 40   #11609 lane P6 (the two DELETE doors)

        Retired composes the same way, and it is a UNION — no wave drops another's
        rows: 23 + 7 + 14 = 44 at main, + 9 = **53** after #12951, + 7 = **60** after
        #13052, + 2 = **62** after #11609 lane P1, + 2 = **64** after lane P2, + 2 =
        **66** after lane P6's `rest_spec` pair, + 2 = **68** after its DELETE pair. Neither door-retirement wave adds a container row: they
        remove doors whose containers were already advertised by the three Phase 2
        waves, so each live delta is a bare `− n` with no `+ n` term.

        #11609 lane P1: `tortoise_create_point` and `tortoise_diary_write` retire FORWARD
        into `create_entity`'s new `type="point"` / `type="diary"` arms. That batch made
        their recorded reason false — the `PROTECTED` table in
        `tests/test_11609_door_retirement.py` held them as *"create_entity has no point
        arm"* / *"…no diary arm"*, and a door may only leave that table in the change that
        makes its reason false. No container arrived: the two arms are built on a tool
        that was already live, so the live delta is exactly −2.

        #11609 P2: `tortoise_compute_confidence` and `tortoise_recall` retire
        FORWARD the same way, into `check_confidence`'s new `recompute=True` /
        `recall=True` arms — again on a tool that was already live, so again exactly −2
        live and +2 retired-forward, with no container row in either term.

        #11609 lane P6 (THIS PR) does this in TWO units. First `tortoise_issue_insight` and
        # `tortoise_session_context`
        retire FORWARD into `search_knowledge`'s `mode="issue_insight"` arm and
        `check_confidence`'s `session=True` arm. Their recorded reason was a SURFACE one
        (`rest_spec` — *retiring the registry entry deletes its REST route with it*), and
        lane P4 measured it FALSE: no product module derives a route from a registry row,
        and both routes are hand-written decorators that reach the SDK. So again exactly
        −2 live, +2 retired-forward, no container row. Then the DELETE pair —
        `tortoise_delete_point` / `tortoise_delete_entity` — retire into the entry the owner's
        #9660 ruling KEEPS (`tortoise_delete`, whose `TortoiseSDK.delete` dispatches by label),
        so again −2 live and +2 retired-forward.
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        # lane C composes on top of lane B (59), then the READ/QUERY wave (55), then the
        # door-retirement wave (48), then lane P1 (46), then lane P2's confidence arms
        # (44), then lane P6's `rest_spec` pair (42), then its DELETE pair: 42 - 2 + 0 = 40.
        # #11609 lane P7: 40 -> 39 — FOUR approved target names were registered
        # (`link_entities`, `poll_events`, `delete_knowledge`,
        # `get_historical_knowledge`) and FIVE off-target doors retired forward in
        # the same change (`create_edge`, `create_operator`, `events_poll`, `delete`,
        # `list_graphs`). The count is a derived fact; the pins that matter are in
        # `tests/test_11609_door_retirement.py` and `…_p7_target_registration.py`.
        # #11609 lane P11: 39 -> 30 — nine envelope doors retired forward once the
        # CONTAINERS carried the envelope (`_row_section_envelope` at four boundaries),
        # with no container row added in either term.
        # #11609 lane P12: 30 -> 29 — `tortoise_org_create` ARCHIVED (tenancy is not on the
        # MCP, settled 2026-09-22; the door was already excluded from tenant HTTP), then
        # 29 -> 28 — `tortoise_query` ARCHIVED after its two retired pointers moved onto
        # `tortoise_search_knowledge`'s `mode=` arms. ⛔ An ARCHIVED door leaves the
        # ADVERTISED count and does NOT enter `RETIRED_TOOL_REGISTRY` either: it has no
        # forwarding pointer, so it is neither live nor retired — that is the shape this
        # chain's every earlier step did not have, which is why the two counts now move
        # in the same direction instead of opposite ones.
        # ⛔ #14919: 28 -> 27 — `tortoise_ingest` ARCHIVED, after its destination was
        # BUILT (`POST /v1/graphs/{graph_id}/ingest`) and its only product caller
        # (`tools/curate_graph.py`) moved onto it. This is the owner's target count
        # reached: 27 MCP tools, 40 SDK methods.
        # ⛔ #15147 S6/S7/S9: 27 -> 28 — `tortoise_rank_options` is ADDED (the
        # read-only, decision-scoped what-if; owner-approved 2026-12-04, recorded
        # in `docs/product/canonical-mcp-tools.md`). No door is retired in that
        # change: `tortoise_write_question` and `tortoise_record_decision` are
        # RESHAPED in place and `tortoise_belief_timeline` was already retired
        # into `check_confidence(topic=...)` by #11609 Phase 2.
        # ⛔ #15195 (2026-12-07, PR #15519): 27 -> 28 — the owner approved ONE new
        # door, `tortoise_choices`, raising the target the way #3540 did. The
        # amendment and its counts are recorded in
        # `docs/product/canonical-mcp-tools.md`, and `high_water_counts` is raised
        # explicitly in the same change — a re-cut cannot raise that pin alone.
        # ⛔ THE MERGE: both raises are real and they STACK, so this tree derives 29
        # rather than either side's 28. Two separately approved doors from two
        # branches — `choices` (main) and `rank_options` (this PR) — not two
        # spellings of one, and neither was dropped to make the merge clean.
        assert len(TOOL_REGISTRY) == 29, f"Expected 29, got {len(TOOL_REGISTRY)}"
        names = {t.name for t in TOOL_REGISTRY}
        # The 16 #3863 retirements, the 2 per-source switches #3540 ruling B
        # consolidated, the 5 #4282 container members, the 14 #11609 lane B
        # WRITE/MUTATE members, the 7 lane C members and this PR's 9 READ/QUERY
        # members are NOT live, and each one is declared retired (#3883).
        retired = {t.name for t in RETIRED_TOOL_REGISTRY}

        # #11609 lane P7: 68 -> 73 — FIVE doors retired forward in the change that
        # registered their destinations (`create_edge`, `create_operator`,
        # `events_poll`, `delete`, `list_graphs`).
        # #11609 lane P11: 73 -> 82 — the nine envelope doors (see the paragraph above).
        # #15761 Option A: 82 -> 83 — `tortoise_mine_knowledge_from_session` retired forward
        # into `tortoise_ingest_knowledge` (live stays 29, Net 0).
        assert len(retired) == 83, f"Expected 83 retired, got {len(retired)}"
        assert not (retired & names), f"Retired names still live: {retired & names}"
        # #405's `validate_domain` capability is not lost: #4282 retired the door into the
        # `graph_overview` container, which dispatches `section="validate_domain"`. Asserting
        # the NAME would re-assert the surface shape the approved target removes, so the
        # assertion follows the capability.
        assert "tortoise_graph_overview" in names, "Missing the graph_overview container"
        from tortoise.tool_registry import RETIRED_USE_INSTEAD
        assert "validate_domain" in RETIRED_USE_INSTEAD["tortoise_validate_domain"]
        # ⛔ `tortoise_packs_list` is ARCHIVED in #11609 batch 1 (no destination in
        # the approved surface): the name is GONE, not retired, so there is no
        # forward entry to assert. Packs are still served by REST (`GET /v1/packs`).
        assert "tortoise_packs_list" not in names
        assert "tortoise_packs_list" not in RETIRED_USE_INSTEAD
        assert "tortoise_graph_set_recording" in names, "Missing #2302 graph_set_recording tool"
        onboarding = {
                      # #3540 ruling B: ONE consolidated operation carries the
                      # sources; the two per-source switches retired into it.
                      # #4282 Phase 3.2: it is now the ONLY live onboarding-group
                      # tool — the five dropped `run_onboarding` members moved off
                      # the MCP (owner ruling 2026-09-22) and their REST routes
                      # survive in `tortoise/hosted_api.py`.
                      "tortoise_manage_sources",
                      }
        assert onboarding <= names, f"Missing onboarding tools: {onboarding - names}"
        for gone in ("tortoise_onboarding_demo_create", "tortoise_onboarding_state",
                     "tortoise_onboarding_seed", "tortoise_onboarding_github_connect",
                     "tortoise_onboarding_github_status"):
            assert gone not in names, (
                f"{gone} is back on the served surface — #4282 Phase 3.2 removed it and "
                "the owner's 2026-09-22 ruling keeps `run_onboarding` off the MCP")
        # #531's human-approval write, reached through its #11609 lane B container:
        # the door retired (into the #3883 shim) and `tortoise_record_decision` is the
        # name that resolves now.
        assert "tortoise_record_decision" in names, "Missing the record_decision container"
        from tortoise.tool_registry import RETIRED_USE_INSTEAD as _rui
        assert "tortoise_file_human_approval" not in names, (
            "tortoise_file_human_approval retired into tortoise_record_decision but is "
            "still live")
        assert "record_decision" in _rui["tortoise_file_human_approval"], (
            "#531's human-approval write must point at record_decision — a retired name "
            "with no resolvable replacement is the #3836 (c) failure")
        # #11609 Phase 2: #913's `review_connections` door retired into the
        # `review_link_candidates` container (kind="connections"). As with
        # `validate_domain` above, the assertion follows the CAPABILITY rather than
        # re-asserting the name the approved target removes.
        assert "tortoise_review_link_candidates" in names, (
            "Missing the review_link_candidates container that #913's review_connections "
            "read now answers through")
        assert "review_link_candidates" in _rui["tortoise_review_connections"]
        # #11609 lane P7: the LIVE name is the approved target spelling; the door
        # it replaced is a forward entry beside it (`RETIRED_USE_INSTEAD`).
        assert "tortoise_poll_events" in names, "Missing #432 poll_events tool"
        # #432's retraction, reached through `tortoise_update_knowledge`: retraction is a
        # TEMPORAL FIELD on the revise verb (#11609 lane B), so the door retired and the
        # container is what resolves.
        assert "tortoise_update_knowledge" in names, "Missing the update_knowledge container"
        # `tortoise_find_cross_lens_candidates` retired FORWARD into the container as
        # `kind="cross_lens"` (#11609 lane E) — same treatment as `review_connections`
        # above: the assertion follows the CAPABILITY, because asserting the NAME would
        # re-assert the surface shape the approved target removes.
        assert "review_link_candidates" in _rui["tortoise_find_cross_lens_candidates"], (
            "the retired cross-lens door must name the review_link_candidates container")
        assert "cross_lens" in _rui["tortoise_find_cross_lens_candidates"], (
            "#438's capability is `kind=\"cross_lens\"`; a pointer without it sends the "
            "caller to the connections arm, which is a different read")
        # #348's audit capability, reached through the #4282 container: the door retired and
        # `graph_overview(section="audit")` is the name that resolves now.
        from tortoise.tool_registry import RETIRED_USE_INSTEAD as _RUI
        assert 'section="audit"' in _RUI["tortoise_audit"], "Missing #348 audit capability"
        # W1–W4 consolidated tools (#888): recall (W1), update/delete/
        # operator_action/create_edge (W2), overview/get_entity (W3), ingest (W4).
        # W3's fetch tool is `tortoise_get_entity` — `tortoise_get` retires into it
        # (owner decision, docs/product/canonical-mcp-tools.md @ approval_pr 4120).
        # `tortoise_overview` left this set when #4282 retired it into
        # `tortoise_graph_overview` — the container is the W3 consolidation now.
        # #11609 P2: W1's `tortoise_recall` left the same way — the confidence
        # container grew a `recall=True` arm and the door retires FORWARD into it, so
        # the capability assertion follows the container (asserting the NAME would
        # re-assert the surface shape the approved target removes).
        # #11609 lane P7: W2's `delete` and `create_edge` likewise moved onto the approved
        # target spelling — `tortoise_delete_knowledge` (the kept entry, #9660) and
        # `tortoise_link_entities` (row 19) are the containers now, and both old names are
        # forward entries to them.
        # ⛔ #14919: W4's `tortoise_ingest` LEFT this set, and NOT because the capability
        # went away — it left the MCP surface entirely. Its destination is
        # `POST /v1/graphs/{graph_id}/ingest` in `tortoise/hosted_api.py`, which calls
        # `TortoiseSDK.write_knowledge_batch`; the door was ARCHIVED once its only caller
        # (`tools/curate_graph.py`) moved onto that route. Asserting the NAME here would
        # re-assert the surface shape the approved target removes, which is exactly the
        # reason W1's `recall` and W2's `delete`/`create_edge` left this set the same way.
        # The route leg below keeps the capability assertion honest — without it, "W4 is
        # consolidated" would be a claim about a name nothing serves.
        w_consolidations = {"tortoise_check_confidence", "tortoise_delete_knowledge",
                            "tortoise_link_entities",
                            "tortoise_graph_overview", "tortoise_get_entity",
                            # #11609 lane B: W2's update/operator_action arms moved
                            # into the approved WRITE/MUTATE containers.
                            "tortoise_update_knowledge",
                            "tortoise_adjust_relationship"}
        assert w_consolidations <= names, (
            f"Missing W1–W4 tools: {w_consolidations - names}")
        # …and W4's capability, which left the MCP surface for a REST route: assert the
        # route EXISTS and still calls the approved method, so removing the name from the
        # set above cannot quietly drop the capability this test is about.
        from pathlib import Path as _Path

        _hosted = (_Path(__file__).resolve().parent.parent
                   / "tortoise" / "hosted_api.py").read_text()
        assert "/v1/graphs/{graph_id}/ingest" in _hosted, (
            "#888 W4's ingest capability is no longer on a route OR a tool — the door was "
            "archived in #14919 ON the route existing, so this missing means the capability "
            "was dropped, not moved")
        assert "write_knowledge_batch" in _hosted, (
            "the W4 ingest route no longer reaches `TortoiseSDK.write_knowledge_batch` — it "
            "grew a second write implementation, which is the drift this leg exists for")
        # …and the arm that keeps W1's recall capability reachable by name.
        assert "recall=True" in _rui["tortoise_recall"], (
            "#888 W1's recall capability must name the arm that serves it — a pointer "
            "without `recall=True` lands the caller on the calibration view, a "
            "different read")
        # #454-era surface tools covered by this PR's tests. ⛔ `tortoise_query` LEFT this
        # pair in #11609 lane P12 (ARCHIVED with the two pointers it held); the capability is
        # asserted at its container instead — `tortoise_search_knowledge(mode="full_text")`
        # is the read the door answered, and `tests/test_11609_p12_query_destination.py`
        # drives that arm rather than checking that a name is advertised.
        for name in ("tortoise_search_knowledge", "tortoise_graph_overview"):
            assert name in names, f"Missing tool: {name}"
        # #11609 lane P11: `tortoise_suggest_entry_points` retired FORWARD into the
        # `search_knowledge` container's `mode="entry_points"` arm, so the assertion
        # follows the CAPABILITY rather than re-asserting a name the approved target
        # removes (the same treatment `validate_domain` and `review_connections` get).
        assert "entry_points" in _rui["tortoise_suggest_entry_points"], (
            "a pointer without `mode=\"entry_points\"` lands the caller on the hybrid "
            "relevance read, which is a different question")

        # Phase-4 mining/promotion/dedup/timeline surface (#787). `tortoise_promote_point`
        # retired into the `tortoise_refresh_confidence` container (#11609 lane B,
        # `scope="promote"`) — the capability assertion follows the container.
        # #11609 Phase 2 (this PR) retired the other two doors the same way:
        # `tortoise_list_dedup_candidates` → `tortoise_review_link_candidates`
        # (`kind="dedup"`) and `tortoise_belief_timeline` →
        # `tortoise_check_confidence` (`topic=`). Both keep their #3883 shims, so the
        # CAPABILITY is served either way; asserting the retired NAME would re-assert
        # the surface shape the approved target removes.
        phase4 = {"tortoise_review_link_candidates",
                  "tortoise_approve_merge", "tortoise_refresh_confidence",
                  "tortoise_check_confidence"}
        assert phase4 <= names, f"Missing #787 tools: {phase4 - names}"
        # `tortoise_mine_conversations` is no longer ADVERTISED: #11609 lane C retired
        # it into the SESSION container, and the capability assertion follows the
        # container (the retired name still ANSWERS — #3883 — so it stays served).
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY as _RETIRED
        served_names = {t.name for t in (*TOOL_REGISTRY, *_RETIRED)}
        assert "tortoise_mine_conversations" in served_names, "still-served retired shim left the registry"
        assert "tortoise_ingest_knowledge" in names, "Missing #787 / #15761 container destination"

    def test_no_duplicate_names(self):
        """No two registry entries share the same name."""
        from tortoise.tool_registry import TOOL_REGISTRY
        names = [t.name for t in TOOL_REGISTRY]
        assert len(names) == len(set(names)), f"Duplicates: {[n for n in names if names.count(n) > 1]}"

    def test_http_policy_exclusions(self):
        """Operator-only/FS operation bindings are http_policy=False (#4113).

        Keyed on the operation (sdk_method), not a tool-name string — a rename
        or merge keeps the binding resolvable.
        """
        from tool_surface_capabilities import (  # noqa: I001
            HTTP_EXCLUDED_SDK_METHODS, registry_entries_by_method,
            sdk_filesystem_methods, sdk_operator_only_mutators,
        )

        by_method = registry_entries_by_method()
        operator_only = (sdk_filesystem_methods() | sdk_operator_only_mutators()
                         | set(HTTP_EXCLUDED_SDK_METHODS))
        # Non-vacuity sentinel: the derived set really matched something.
        # #11609 batch 2 renamed the walker to `_index_directory` and put the public
        # door `index_sources_from_directory` in front of it, so the sentinel names
        # BOTH: the private door proves the AST walk still descends into the renamed
        # method, and the public name proves the exclusion follows the LIVE binding.
        assert {"_ingest_corpus", "_index_directory",
                "index_sources_from_directory", "_org_create"} <= operator_only
        for method in sorted(operator_only):
            for entry in by_method.get(method, []):
                assert entry.http_policy is False, (
                    f"{entry.name} binds operator-only/filesystem operation "
                    f"{method!r} but is HTTP-exposed")


class TestCapabilityMapLiteralIntegrity:
    """A duplicate LITERAL key in a capability map is SILENT to Python — the last one wins.

    #14038's fold of `origin/main` (`ff2218b6a7`) produced exactly that: both sides had added
    `"link_entities": "tortoise_link_entities"` to `DECLARED_WRITE_SURFACE_MAP`, the merge kept
    both pairs, and EVERY arm that reads the map stayed green — the binding still resolved, so
    `test_tool_registry.py`, `test_consumed_sdk_binding_3904.py`, `test_11609_read_containers.py`
    and `test_tool_risk_tiers.py` all passed. The only instrument that saw it was `ruff`'s `F601`
    (`agent-infra-ci / lint`), and `lint` is NOT one of `main`'s required contexts (required:
    `pricing-artifact`, `docs`, `test-isolation`, `license-surface`, `legal-e2e`,
    `python-ci-gate`, `ai-review-gate`, `secrets (gitleaks)`, `dependencies (dependency-review)`). So a duplicate that carried a WRONG value would win
    silently at merge time and no REQUIRED job would red: the guard would still report on the
    name the last pair happened to hold. This pins the class in the required `python-ci-gate`.
    """

    def test_no_capability_map_declares_a_duplicate_literal_key(self):
        import ast
        from pathlib import Path

        import tool_surface_capabilities as caps

        source_path = Path(caps.__file__)
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        duplicates: list[str] = []
        keys: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            # Per-DICT: the same string key in two DIFFERENT maps is legal and intended.
            first_line: dict[str, int] = {}
            for key in node.keys:
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    continue
                keys.add(key.value)
                if key.value in first_line:
                    duplicates.append(
                        f"{source_path.name}:{key.lineno}: {key.value!r} repeats "
                        f"the key declared at line {first_line[key.value]}"
                    )
                else:
                    first_line[key.value] = key.lineno
        # Non-vacuity sentinel: the walk really reached `DECLARED_WRITE_SURFACE_MAP`, the map
        # the #14038 fold broke. A walk that found no dict literals would otherwise "pass"
        # this pin while checking nothing at all.
        assert "link_entities" in keys, (
            "the AST walk did not reach DECLARED_WRITE_SURFACE_MAP — the pin checked nothing"
        )
        assert not duplicates, (
            "duplicate literal key(s) in a capability map — Python keeps the LAST and the "
            "reader's guard then grades a name nobody declared:\n" + "\n".join(duplicates)
        )


class TestCurationGroups:
    """Epic #888 no-regret: GROUP_BY_NAME coherence fixes (#888 item 3).

    retract_point and poll_events previously fell through to the implicit
    "memory" default via GROUP_BY_NAME.get(t.name, "memory") — poll_events is
    a CDC/subscription tool that belongs in "sessions", and retract_point
    belongs explicitly with the lifecycle tools in "memory" (#432).
    """

    def test_retract_point_explicitly_in_memory(self):
        """#432's retraction stays in "memory" through its #11609 lane B container.

        The DOOR retired (retraction is a temporal field on the revise verb), so
        this follows the capability rather than re-asserting the removed name: the
        container that now answers for it carries the same group, and the retired
        entry keeps it too (a shim serving a name the role-filter dropped would be a
        capability loss wearing a rename).
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
        entry = next(t for t in TOOL_REGISTRY
                     if t.name == "tortoise_update_knowledge")
        assert entry.group == "memory", f"got {entry.group}"
        retired = next(t for t in RETIRED_TOOL_REGISTRY
                       if t.name == "tortoise_retract_point")
        assert retired.group == "memory", f"got {retired.group}"

    def test_poll_events_in_sessions_group(self):
        """#11609 lane P7: the LIVE name is the target spelling; the retired
        declaration keeps the same group so its #3883 warning stays coherent."""
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
        entry = next(t for t in TOOL_REGISTRY if t.name == "tortoise_poll_events")
        assert entry.group == "sessions", f"got {entry.group}"
        retired = next(t for t in RETIRED_TOOL_REGISTRY
                       if t.name == "tortoise_events_poll")
        assert retired.group == entry.group, (
            "the retired name and its replacement must render in the same group, "
            "or a group-scoped surface shows one and hides the other")

    def test_session_capture_tool_grouped_sessions(self):
        """#1727 (Task 13): the session-capture surface groups under "sessions"
        (else it falls to the implicit "memory" default and is filtered out
        of sessions-group surfaces).

        #11609 batch 2: `tortoise_session_capture` is RETIRED into
        `tortoise_mine_knowledge_from_session` (row 16), so the LIVE assertion moves
        to the container — that is the name a sessions-group surface now offers. The
        retired shim keeps the same group, so the warning it serves stays coherent.
        """
        from tortoise.tool_registry import (
            RETIRED_TOOL_REGISTRY,
            TOOL_REGISTRY,
            tools_by_group,
        )
        entry = next(t for t in TOOL_REGISTRY
                     if t.name == "tortoise_ingest_knowledge")
        assert entry.group == "sessions", f"got {entry.group}"
        assert entry.http_policy is True, "must be exposed on HTTP surfaces"
        assert any(t.name == "tortoise_ingest_knowledge"
                   for t in tools_by_group("sessions"))
        shim = next(t for t in RETIRED_TOOL_REGISTRY
                    if t.name == "tortoise_session_capture")
        assert shim.group == "sessions", f"the retired shim moved group: {shim.group}"

    def test_graph_set_recording_tool_grouped_sessions(self):
        """#2302: tortoise_graph_set_recording groups under "sessions" with
        capture + graph listing (per-graph recording is session-capture
        management state) — pinned so a future edit can't silently drop it
        to the "memory" default and filter it off sessions-group surfaces."""
        from tortoise.tool_registry import TOOL_REGISTRY, tools_by_group
        entry = next(t for t in TOOL_REGISTRY
                     if t.name == "tortoise_graph_set_recording")
        assert entry.group == "sessions", f"got {entry.group}"
        assert entry.http_policy is True, "must be exposed on HTTP surfaces"
        assert entry.annotations is not None \
            and entry.annotations.read_only_hint is False, \
            "override writes are mutations (write-classified)"
        assert any(t.name == "tortoise_graph_set_recording"
                   for t in tools_by_group("sessions"))

    def test_groups_reachable_via_helpers(self):
        """tools_by_group / tool_groups expose the corrected groups (#523)."""
        from tortoise.tool_registry import tools_by_group, tool_groups  # noqa: I001
        memory = {t.name for t in tools_by_group("memory")}
        # #432's retraction is a temporal field on the revise verb (#11609 lane B):
        # the DOOR retired, so the capability assertion follows the container that
        # now serves it rather than re-asserting the removed name.
        assert "tortoise_update_knowledge" in memory
        groups = tool_groups()
        # #11609 lane P7 renamed the live door to the approved target spelling.
        # `tool_groups()` reads TOOL_REGISTRY only, so the RETIRED declaration is not
        # in it — its group is asserted beside the live entry, in
        # `test_poll_events_in_sessions_group`.
        assert "tortoise_poll_events" in groups["sessions"]


# ── #3540 — agent-addressable integrations (epic #1714 R6) ────────────────
# "Thin UI, capable backend, agent-addressable": every integration the epic
# ships must be enable/connectable AND state-readable FROM THE TOOL SURFACE,
# so the dashboard only PRESENTS what exists and the wiring never grows a
# bespoke per-integration UI flow.
#
# ⛔ ONE RECORDED EXCEPTION, and it is deliberate (owner ruling 2026-09-22,
# #4282 Phase 3.2): the GitHub CONNECT leg is human/dashboard-side
# (`POST /v1/onboarding/github/connect`) and is NOT agent-callable — credentials
# never pass through the model. For `github-issues` the invariant therefore
# holds on the ENABLE and STATE-READ legs only, and only AFTER a human has
# connected: `tortoise_manage_sources(action="enable")` refuses with a pointer
# to that route while the team has no connection (see
# `tests/test_manage_sources_3540.py::test_enabling_a_github_source_without_a_connection_is_refused`).
# Never describe GitHub as connectable from an agent.
#
# This table is the HAND-MAINTAINED registry of the integrations this file
# tracks. It is parametrized, so a row IN it cannot go stale silently: a row
# whose tool path is missing fails `test_existing_integrations_agent_settable`,
# and a row declared `blocked` fails the moment its tool lands — forcing the row
# to be flipped, never left stale.
#
# What it does NOT do — stated here because the earlier wording implied
# otherwise: the table does not ENUMERATE the product's integrations. A new
# integration added with no row here is not detected by this file, so
# "a NEW integration cannot silently ship UI-only" holds only for integrations
# this table already names. Adding the row is a review obligation, and a
# product-level enumerator is the missing piece (#3540).
#
# `github-documents` WAS the tracked gap: its enable route
# (`POST /v1/index/docs`) and its job status (`GET /v1/index/docs/{job_id}`)
# had NO MCP tool. #3540's owner ruling B closed it WITHOUT a per-source tool:
# one consolidated `tortoise_manage_sources` carries all three sources, so the
# tool count went DOWN by one (the two per-source switches retired into it,
# #3883) while the number of agent-settable sources went UP. That shape is the
# ruling's own requirement — "not one tool per source" — so a future
# per-source tool reappearing here is a regression, not an improvement.
_INTEGRATIONS: dict[str, dict] = {
    "github-issues": {
        # `github_connect` (the OAuth handshake) was NEVER folded into the
        # consolidated operation — credentials never pass through the model — and
        # #4282 Phase 3.2 removed it from the MCP surface entirely. Its only door
        # is now `POST /v1/onboarding/github/connect`, so the integration is
        # enabled and read through `tortoise_manage_sources` alone on the agent
        # surface.
        "enable": ("tortoise_manage_sources",),
        "state_read": ("tortoise_manage_sources",),
        "blocked": None,
    },
    "agent-session-recording": {
        "enable": ("tortoise_manage_sources",),
        "state_read": ("tortoise_manage_sources",),
        "blocked": None,
    },
    "github-documents": {
        "enable": ("tortoise_manage_sources",),
        "state_read": ("tortoise_manage_sources",),
        "blocked": None,
    },
}


def _live_registry():
    """The ADVERTISED registry (retired names live in `RETIRED_TOOL_REGISTRY`).

    Kept as a function so a test asserting "count went down" reads the same
    surface a client's `tools/list` sees, never a cached snapshot.
    """
    from tortoise.tool_registry import TOOL_REGISTRY
    return TOOL_REGISTRY


class TestAgentAddressableIntegrations:
    """#3540 (epic #1714 R6): each existing integration is enable/connectable
    AND state-readable from the tool surface, asserted by a named test.

    Parametrized over the three integrations the epic ships. A live row
    asserts registry presence, onboarding-group membership (an ungrouped tool
    falls to the 'memory' default and is filtered off group-scoped surfaces)
    and HTTP exposure.

    Scope of the claim, stated so it is not read wider than it holds: the
    CONNECT leg of `github-issues` is dashboard-side by ruling (see the table's
    recorded exception above), so what these rows prove is that the ENABLE and
    STATE-READ legs are agent-settable."""

    @staticmethod
    def _registry():
        from tortoise.tool_registry import TOOL_REGISTRY, tools_by_group
        by_name = {t.name: t for t in TOOL_REGISTRY}
        return by_name, {t.name for t in tools_by_group("onboarding")}

    @staticmethod
    def _docs_index_routes(by_name):
        return {
            (t.rest_spec.method, t.rest_spec.path)
            for t in by_name.values() if t.rest_spec is not None
        }

    @pytest.mark.parametrize("integration", sorted(_INTEGRATIONS))
    def test_existing_integrations_agent_settable(self, integration):
        spec = _INTEGRATIONS[integration]
        by_name, grouped = self._registry()
        if spec["blocked"]:
            # The gap is OPEN. Assert it from the REGISTRY, never from the
            # table, so the row cannot stay stale: when the enable tool
            # lands, this fails and forces the row to be flipped.
            assert ("POST", "/v1/index/docs") not in self._docs_index_routes(by_name), (
                "the github-documents enable tool landed — flip the "
                f"'github-documents' row and drop the xfail docs test. {spec['blocked']}"
            )
            assert not {n for n in by_name if "docs" in n}, (
                "a docs-named tool appeared — confirm it is the github-documents "
                f"enable/state path and flip the row. {spec['blocked']}"
            )
            return
        assert spec["enable"], f"{integration}: no enable path declared"
        assert spec["state_read"], f"{integration}: no state read declared"
        for name in (*spec["enable"], *spec["state_read"]):
            entry = by_name.get(name)
            assert entry is not None, (
                f"{integration}: {name} is not in TOOL_REGISTRY — the "
                "integration is not agent-settable")
            assert entry.group == "onboarding", (
                f"{integration}: {name} groups under {entry.group!r}; an "
                "ungrouped tool falls to the 'memory' default and is filtered "
                "off group-scoped surfaces")
            assert name in grouped, (
                f"{integration}: {name} is not reachable via "
                "tools_by_group('onboarding')")
            assert entry.http_policy is True, (
                f"{integration}: {name} is not exposed on HTTP surfaces")

    def test_the_consolidated_tool_carries_the_docs_source(self):
        """#3540 ruling B: the docs gap closed by the SHARED operation, not a tool.

        The ruled shape is "one operation, not one tool per source". So this
        asserts the coverage exists AND that no per-source docs tool was added
        on the side — an addition there would undo the count reduction the
        same ruling requires.
        """
        by_name, grouped = self._registry()
        assert "tortoise_manage_sources" in by_name, (
            "the consolidated source-management tool is not registered")
        assert "tortoise_manage_sources" in grouped, (
            "the consolidated tool is not reachable via tools_by_group('onboarding')")
        assert ("POST", "/v1/index/docs") not in self._docs_index_routes(by_name), (
            "a per-source docs tool appeared — ruling B requires ONE shared "
            "operation, and the tool count is meant to be falling")

    def test_the_two_per_source_switches_are_retired_not_deleted(self):
        """#3883: a retired name still RESOLVES and names its replacement.

        Deleting them would answer "tool not found" to a caller that worked
        yesterday — the exact failure #3883 exists to prevent.
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY
        retired = {t.name: t for t in RETIRED_TOOL_REGISTRY}
        advertised = {t.name for t in _live_registry()}
        for name, replacement_arg in (
            ("tortoise_onboarding_github_index", 'source="github_issues"'),
            ("tortoise_onboarding_session_recording", 'source="agent_sessions"'),
        ):
            assert name not in advertised, (
                f"{name} must be OUT of the advertised surface (the count must fall)")
            entry = retired.get(name)
            assert entry is not None, f"{name} is neither live nor retired (#3883)"
            assert entry.retired_use_instead, (
                f"{name} is retired with no replacement named")
            assert "tortoise_manage_sources" in entry.retired_use_instead, (
                f"{name} points at {entry.retired_use_instead!r}, not the "
                "consolidated tool")
            assert replacement_arg in entry.retired_use_instead, (
                f"{name} does not name the argument that reproduces its behaviour")

    def test_the_consolidated_tool_replaces_both_switches_one_for_one(self):
        """The ruling's arithmetic: two switches become one — net one FEWER.

        Pinned as a relationship, not a magic number, so adding a source later
        cannot be mistaken for licence to add a tool.
        """
        advertised = {t.name for t in _live_registry()}
        assert "tortoise_manage_sources" in advertised
        for retired_switch in ("tortoise_onboarding_github_index",
                              "tortoise_onboarding_session_recording"):
            assert retired_switch not in advertised
        # The OAuth handshake is NOT on the MCP: credentials never pass through
        # the model, and #4282 Phase 3.2 removed the tool. Its only door is
        # `POST /v1/onboarding/github/connect`.
        assert "tortoise_onboarding_github_connect" not in advertised

    def test_the_new_tool_is_write_gated(self):
        """Ruling B's permission condition rests on the registry flag.

        `_enforce_mcp_tool_scope` requires graphs:write for a `writes=True`
        entry and DENIES an unresolvable name, so this flag is the enforcement
        seam — flipping it would silently make source configuration readable
        by a read-only key.
        """
        by_name, _ = self._registry()
        entry = by_name["tortoise_manage_sources"]
        assert entry.writes is True
        assert entry.http_policy is True


def _served_description(name: str) -> str:
    """The description an agent reads for `name` — LIVE first, then the shim.

    #11609 batch 2 retired several names whose description IS the agent-facing
    contract (the session-capture consent basis is the load-bearing one), and a
    retired name still answers with its original body and description (#3883),
    so looking only at `TOOL_REGISTRY` would make the contract unassertable the
    moment it went off the advertised surface.

    Module-level because TWO gates read it (#15147: the AX copy rules and the
    length cap) and a second copy of this lookup is how one of them quietly stops
    reading the thing it claims to read.
    """
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
    for entry in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY):
        if entry.name == name:
            return entry.description
    raise AssertionError(f"{name} is neither live nor retired")


class TestDescriptionImprovements:
    """Epic #888 no-regret item 4: sharpened descriptions for the top-confused
    tools (query family, search, entity_profile vs list_topics) so agents can
    pick the right tool from the tools/list descriptions alone.
    """

    _desc = staticmethod(_served_description)

    def test_query_description_covers_merged_params(self):
        """The EXACT read still advertises its paging, at the door that now carries it.

        ⛔ #11609 lane P12 ARCHIVED `tortoise_query` (this test's subject), so the
        assertions read the container that performs the same two jobs: `_full_text` for
        the paged exact read and `tag` for the tag arm. The claims are unchanged —
        `offset`/`limit` paging, `tag`, and a pointer at the semantic alternative — because
        those were never about the spelling.
        """
        d = self._desc("tortoise_search_knowledge")
        # The two arms the archived door owned must be DISCOVERABLE from the description a
        # model actually receives — the paged exact read and the tag read — plus the
        # pointer at the semantic alternative, which is the `hybrid` default here.
        assert "full_text" in d and "paged" in d.lower(), (
            f"the exact paged read is not advertised on the container: {d}")
        assert "tag" in d, d
        assert "hybrid" in d.lower(), (
            "must point at the semantic alternative (the hybrid default)")

    def test_search_description_distinguishes_from_query(self):
        """⛔ The pointer must RESOLVE, and this row used to PIN the dead one (#11609 lane
        P12 review, finding 4). It asserted `"tortoise_query" in d` — and P12 ARCHIVED
        `tortoise_query` (neither registry, no shim), so the test went on demanding a name
        no client can call: the assertion was the reason the stale sentence SURVIVED, not
        the gate that would have caught it. The structural alternative is now the container
        arm the archived name's own forwarders name, and the assertion reads that spelling.
        """
        d = self._desc("tortoise_search")
        assert "semantic" in d.lower(), d
        assert "tortoise_search_knowledge" in d and "full_text" in d, (
            "must point at the structural alternative that RESOLVES (the container's "
            f"`full_text` arm), not at a name the archive removed: {d}")

    def test_entity_profile_distinguished_from_list_topics(self):
        """#11609 Phase 2 moved BOTH doors into containers, so the distinction the pair
        existed to carry is now a distinction between two container ARMS. The property
        is not "these two names are described distinctly" — it is "a caller can still
        tell a BFS neighbourhood walk from a topic profile", so it is asserted on the
        containers that now answer for them."""
        walk = self._desc("tortoise_explore_connections")
        topics = self._desc("tortoise_list_knowledge")
        assert "neighbor" in walk.lower() or "hops" in walk.lower(), walk
        assert "topic" in topics.lower(), topics
        from tortoise.tool_registry import RETIRED_USE_INSTEAD
        assert "explore_connections" in RETIRED_USE_INSTEAD["tortoise_entity_profile"]
        assert "list_knowledge" in RETIRED_USE_INSTEAD["tortoise_list_topics"]

    def test_query_aliases_retired(self):
        """The two query aliases are RETIRED (#3883), keeping their DEPRECATED
        description and naming a LIVE container as the replacement.

        ⛔ #11609 lane P12: they used to name `tortoise_query`, which that lane ARCHIVED,
        so both pointers were re-pointed at the container arm that runs the SAME accessor
        the door bound to. The assertions are deliberately on the FULL form — a live name
        plus the discriminator that selects the arm — because a pointer that drops
        `mode="tag"` lands the caller on the ranked hybrid read, which is a different
        operation answering a different question.
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        live = {t.name for t in TOOL_REGISTRY}
        by_name = {t.name: t for t in RETIRED_TOOL_REGISTRY}
        pq = by_name["tortoise_paginated_query"]
        qt = by_name["tortoise_query_points_by_tag"]
        assert "DEPRECATED" in pq.description and "tortoise_search_knowledge" in pq.description, (
            pq.description)
        assert "DEPRECATED" in qt.description and "tortoise_search_knowledge" in qt.description, (
            qt.description)
        expectations = {pq: 'mode="full_text"', qt: 'mode="tag"'}
        for entry, discriminator in expectations.items():
            target = entry.retired_use_instead.split("(", 1)[0].strip()
            assert target in live, (
                f"{entry.name} points at {target!r}, which is not advertised (#3883: a "
                "retirement must name a live replacement)")
            assert discriminator in entry.retired_use_instead, (
                f"{entry.name}'s pointer omits {discriminator}: without it the container's "
                "DEFAULT is a different operation, so the migrating caller gets another "
                f"answer with no error — {entry.retired_use_instead!r}")

    def test_session_capture_description_states_the_settled_consent_contract(self):
        """#3662 (Option 1): the hosted MCP capture tool's ``tools/list``
        description is the surface the recording agent reads, so the consent
        basis and the disclosure obligation must live there — the owner's own
        remedy was to move them "where the agent actually reads it … rather
        than a code comment".

        Option 1 ("connecting the agent is the agreement") is a deliberate
        departure from the per-session-opt-in default (``OVERRIDES:`` on
        #3662); this test is what stops it silently regressing into an
        undocumented behaviour.
        """
        # The LIVE surface is now the row-16 container, so it carries the contract
        # too: the shim keeps answering, but it is no longer ADVERTISED, and a
        # consent basis that only ships on a retired name is a basis the next agent
        # never sees (#11609 batch 2 review).
        for name in ("tortoise_ingest_knowledge", "tortoise_session_capture"):
            d = self._desc(name)
            assert "consent" in d.lower(), (name, d)
            assert "agreement" in d.lower(), (name, d)
            assert "before you call" in d.lower(), (
                f"{name}: the disclosure obligation must be stated where the agent "
                f"reads it (#3662)")


class TestDescriptionCap:
    """#15147 AX — a description is a cost EVERY agent pays on EVERY session.

    Owner ruling (#9660): *"every agent that ever connects the mcp has to read
    the list of tools on every single session"* — so a description's LENGTH is a
    cost, not a style preference. Measured at this head the live surface's
    descriptions were median 245, p90 838, max 1576 characters.

    The cap is 300 for every NEW or CHANGED description. The entries that were
    already over it when the cap landed are recorded **by name with their measured
    length** — `OVER_CAP` below — so they cannot grow and a new one cannot join.
    ⛔ Shrinking one of them (or retiring it) means REMOVING its row here: the
    ledger is a baseline, not an exemption list, and
    `test_the_baseline_measures_only_real_exceptions` reds on a stale row.
    """

    CAP = 300

    #: LIVE descriptions above the cap at the change that introduced it (#15147
    #: S6/S7/S9), with the length measured then. ⛔ ADD NOTHING HERE — a new or
    #: changed description must fit the cap; these are pre-existing incumbents
    #: whose rewrite is not this issue's work.
    #:
    #: That rule is why `tortoise_choices` IS here and is not a violation of it: it
    #: landed on `main` (#15540) while this branch was open, so it is a pre-existing
    #: incumbent at the merge rather than a description this change added or
    #: reshaped. Its row carries the length MEASURED on the merged tree. Shortening
    #: it is a change to another issue's served copy, not this one's.
    #:
    #: `tortoise_choices` moved again for the same reason: #15641 ("three words, one
    #: per belief") reshaped its served copy on `main` and left this ceiling stale at
    #: 1723, so the row read as a GROWTH rather than as the incumbent it is (#15644).
    #: Re-measured at the merged tree: 2167. Shortening it is still #15195's copy to
    #: change, not this lane's — and the ceiling above still stops any further growth.
    #:
    #: `tortoise_adjust_relationship` moved for the same reason, and it is the same
    #: reading: #14936/#15666 (`7b1d2983c5`) renamed the modulation vocabulary on the
    #: served copy — `strength` → `magnitude`/`charge`, "this verb is the one for
    #: RELEVANCE" — and left this ceiling stale at 630, so the row read as a GROWTH
    #: rather than as the incumbent it is. Re-measured on the merged tree: 756.
    #: Shortening it is #14936's served copy to change, not this lane's — and the
    #: ceiling still stops any further growth. (The surface baseline was re-cut in the
    #: same change: `config/surface-manifest.yml`, via `tools/surface_manifest.py cut`.)
    OVER_CAP: ClassVar[dict[str, int]] = {
        "tortoise_mine_knowledge_from_directory": 324,
        "tortoise_refresh_confidence": 363,
        "tortoise_review_link_candidates": 406,
        "tortoise_manage_source_trust": 418,
        "tortoise_delete_knowledge": 422,
        "tortoise_check_connection": 441,
        "tortoise_get_historical_knowledge": 469,
        "tortoise_poll_events": 470,
        "tortoise_graph_overview": 501,
        "tortoise_graph_set_recording": 522,
        "tortoise_update_knowledge": 541,
        "tortoise_adjust_relationship": 756,
        "tortoise_list_knowledge": 633,
        "tortoise_link_entities": 637,
        "tortoise_get_entity": 737,
        "tortoise_explore_connections": 805,
        "tortoise_supersede_knowledge": 838,
        "tortoise_index_sources_from_directory": 842,
        "tortoise_create_entity": 868,
        "tortoise_check_confidence": 929,
        "tortoise_manage_sources": 1079,
        "tortoise_search_knowledge": 4077,
        "tortoise_choices": 2167,
    }

    def test_no_description_is_over_the_cap_unless_it_is_a_named_exception(self):
        """The gate. A new over-cap description fails HERE, by name.

        An exception ledger that silently absorbed every offender would be the
        no-op gate the cap exists to prevent, so membership is asserted as a
        SUBSET (nothing new can join) and the recorded length is asserted as a
        CEILING (nothing can grow).
        """
        from tortoise.tool_registry import TOOL_REGISTRY

        over = {t.name: len(t.description) for t in TOOL_REGISTRY
                if len(t.description) > self.CAP}
        unknown = sorted(set(over) - set(self.OVER_CAP))
        assert not unknown, (
            f"description(s) over the {self.CAP}-character cap with no recorded "
            f"exception: {unknown}. Shorten the text (sentence 1: what it does; "
            "sentence 2: when to call it; one clause: the neighbour you might "
            "confuse it with) — or, if this is a genuinely pre-existing "
            "incumbent, record it in OVER_CAP with its length")
        for name, length in over.items():
            assert length <= self.OVER_CAP[name], (
                f"{name} grew from {self.OVER_CAP[name]} to {length} characters — "
                "the cap applies to CHANGED descriptions too")

    def test_the_baseline_measures_only_real_exceptions(self):
        """A stale ledger row is a lie the other test cannot see.

        Once a text shrinks under the cap (or its tool retires) the recorded
        exception no longer describes anything, and leaving it behind would let a
        future edit grow that description back to the recorded ceiling unnoticed.
        """
        from tortoise.tool_registry import TOOL_REGISTRY

        by_name = {t.name: t for t in TOOL_REGISTRY}
        for name in self.OVER_CAP:
            assert name in by_name, (
                f"{name} is no longer live — drop its OVER_CAP exception")
            actual = len(by_name[name].description)
            assert actual > self.CAP, (
                f"{name} is now {actual} characters, under the {self.CAP} cap — "
                "drop its OVER_CAP exception so the ledger measures only real "
                "exceptions")

    def test_the_descriptions_this_change_reshaped_are_inside_the_cap(self):
        """The four #15147 S6/S7/S9 descriptions, asserted by NAME.

        "Not in the ledger" is not enough on its own: the ledger could be edited
        in the same change, and these four are the surface this issue is
        accountable for. `tortoise_belief_timeline` is RETIRED into
        `check_confidence(topic=...)` and still SERVED through the #3883 shim, so
        it is read from the union of both registries.
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        everything = {t.name: t for t in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY)}
        for name in ("tortoise_write_question", "tortoise_record_decision",
                     "tortoise_rank_options", "tortoise_belief_timeline"):
            assert name in everything, f"{name} is neither live nor retired"
            length = len(everything[name].description)
            assert length <= self.CAP, (name, length, everything[name].description)
            assert name not in self.OVER_CAP, f"{name} must not be an exception"

    def test_rank_options_description_distinguishes_from_check_confidence(self):
        """S9's boundary clause, asserted on the served text alone.

        The two tools are the pair an agent can confuse: one returns this
        graph's BELIEF (and its `recompute=True` arm PERSISTS), the other returns
        a read-only WHAT-IF for one decision. The description must therefore

          * name `tortoise_check_confidence` as the belief path,
          * state the what-if basis (that the number came from a scenario), and
          * ⛔ NOT claim to return a belief — a caller who reads "belief" and
            then treats the number as stored confidence has been misled by the
            one string it read before calling.
        """
        d = _served_description("tortoise_rank_options")
        assert "tortoise_check_confidence" in d, (
            f"the confusable neighbour must be NAMED, not implied: {d}")
        assert "what-if" in d.lower(), d
        assert "basis" in d.lower(), (
            f"the what-if basis must be stated in the description: {d}")
        lowered = d.lower()
        for over_claim in ("returns a belief", "returns the belief",
                           "its confidence", "ranked by confidence"):
            assert over_claim not in lowered, (
                f"the ranking description claims to return belief ({over_claim!r}): {d}")
        assert "not this graph's belief" in lowered, (
            f"the negation is what makes the number safe to read: {d}")


class TestFastMCPAdapter:
    """Gate 2: MCP adapter emits correct tools from registry."""

    def test_adapter_registers_all_tools(self):
        """Every registry entry becomes a registered MCP tool."""
        async def _check():
            from tortoise.tool_registry import TOOL_REGISTRY, FastMCPAdapter  # noqa: I001
            from fastmcp import FastMCP

            mcp = FastMCP("test_adapter")
            adapter = FastMCPAdapter(mcp)
            # Build a handler map: tool_name → dummy function
            handlers = {}
            for entry in TOOL_REGISTRY:
                # Create a unique callable per tool (no **kwargs — FastMCP rejects it)
                def _make_handler(name=entry.name):
                    def _handler(x: int = 0) -> dict:
                        return {"tool": name}
                    return _handler
                handlers[entry.name] = _make_handler()

            adapter.register_all(TOOL_REGISTRY, handlers)

            tools = await mcp._list_tools()
            registered = {t.name for t in tools}
            expected = {t.name for t in TOOL_REGISTRY}
            missing = expected - registered
            assert not missing, f"Tools not registered: {missing}"
            extra = registered - expected
            assert not extra, f"Unexpected tools: {extra}"

        asyncio.run(_check())

    def test_adapter_preserves_annotations(self):
        """ToolAnnotations from registry appear on registered tools."""
        async def _check():
            from tortoise.tool_registry import TOOL_REGISTRY, FastMCPAdapter  # noqa: I001
            from fastmcp import FastMCP

            mcp = FastMCP("test_annotations")
            adapter = FastMCPAdapter(mcp)
            handlers = {}
            for entry in TOOL_REGISTRY:
                def _make_handler():
                    def _handler(x: int = 0) -> dict:
                        return {}
                    return _handler
                handlers[entry.name] = _make_handler()

            adapter.register_all(TOOL_REGISTRY, handlers)

            # Spot-check: a WRITE that carries the idempotency hint, i.e. the
            # annotation triple that used to be read off `tortoise_create_point`.
            # ⛔ The spot-check moved off that door in #11609 lane P1, when it
            # retired forward into `create_entity` (its `type="point"` arm): the
            # row above derives `handlers` from `TOOL_REGISTRY`, so naming a
            # retired tool here is a `KeyError` on the retirement rather than on
            # an annotation — the same failure #13052 fixed one door over.
            # `tortoise_register_source` is live, `risk="write"`,
            # `idempotent=True`, so all three hints are still exercised.
            tools = await mcp._list_tools()
            by_name = {t.name: t for t in tools}
            cp = by_name["tortoise_register_source"]
            assert cp.annotations.read_only_hint is False
            assert cp.annotations.idempotent_hint is True
            assert cp.annotations.destructive_hint is False

            # Spot-check: a pure READ is readOnly=True. ⛔ #11609 lane P12: the
            # archived `tortoise_query` was this row, and neither of its successors
            # (`search_knowledge` / `list_knowledge`) can stand in for it here — both are
            # `risk="maintenance"` because their reads record a ledger entry, so
            # `readOnlyHint` is DELIBERATELY False on them (#4122). The spot-check moves
            # to a tool that really is `read`, which is the property this arm is about.
            q = by_name["tortoise_get_entity"]
            assert q.annotations.read_only_hint is True

        asyncio.run(_check())

    def test_adapter_excluded_tool_still_registered(self):
        """Excluded tools (http_policy=False) are still registered in MCP."""
        async def _check():
            from tortoise.tool_registry import TOOL_REGISTRY, FastMCPAdapter  # noqa: I001
            from fastmcp import FastMCP
            from tool_surface_capabilities import (
                HTTP_EXCLUDED_SDK_METHODS, registry_entries_by_method,
                sdk_filesystem_methods, sdk_operator_only_mutators,
            )

            # Derive the excluded names BY CAPABILITY — no literal tool name.
            by_method = registry_entries_by_method()
            operator_only = (sdk_filesystem_methods() | sdk_operator_only_mutators()
                             | set(HTTP_EXCLUDED_SDK_METHODS))
            excluded = {e.name for m in operator_only for e in by_method.get(m, [])}
            # `by_method` covers the SERVED set (#3883), but the adapter registers the
            # LIVE registry — a retired name is served through the warning shim instead,
            # which the two assertions below pin. So compare against the live half.
            excluded &= {e.name for e in TOOL_REGISTRY}
            # ⛔ Non-vacuity sentinel. It named `tortoise_org_create` until #11609 lane
            # P12 ARCHIVED that door — a sentinel over a name the registry no longer
            # carries is vacuously true and would let the derivation stop covering
            # anything. `tortoise_index_sources_from_directory` is the live member the
            # capability derivation still reaches (a HOST filesystem walk).
            assert "tortoise_index_sources_from_directory" in excluded

            mcp = FastMCP("test_excluded")
            adapter = FastMCPAdapter(mcp)
            handlers = {}
            for entry in TOOL_REGISTRY:
                def _make_handler():
                    def _handler(x: int = 0) -> dict:
                        return {}
                    return _handler
                handlers[entry.name] = _make_handler()

            adapter.register_all(TOOL_REGISTRY, handlers)

            tools = await mcp._list_tools()
            registered = {t.name for t in tools}
            # Excluded tools should still be registered (HTTP filter handles hiding them)
            missing = excluded - registered
            assert not missing, f"excluded tools not registered: {missing}"
            # The two legacy bulk writers are RETIRED (#3883): off the advertised
            assert "tortoise_ingest_corpus" not in registered
            assert "tortoise_index_sessions" not in registered

        asyncio.run(_check())


class TestFastAPIRouterAdapter:
    """Gate 3: REST adapter generates correct routes from registry."""

    def test_adapter_registers_all_rest_routes(self):
        """Every SERVED entry with a `rest_spec` becomes a route.

        ⛔ The SERVED set, not the advertised one: a RETIRED entry keeps its `rest_spec`
        because the route it names is still served by a hand-written decorator, and the
        adapter — which is dead code today — would derive from the row wherever the row
        lives (#11609 lane P6 retired `issue_insight` / `session_context` and this probe is
        how the row→route coupling stays measured after they left `tools/list`).
        """
        from tortoise.tool_registry import (  # noqa: I001
            FastAPIRouterAdapter, RETIRED_TOOL_REGISTRY, TOOL_REGISTRY)
        from fastapi import APIRouter

        served = (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY)
        router = APIRouter()
        adapter = FastAPIRouterAdapter(router)

        def _dummy():
            return {}

        handlers = {t.name: _dummy for t in served if t.rest_spec}
        adapter.register_all(served, handlers)

        route_paths = set()
        for r in router.routes:
            methods = sorted(m for m in getattr(r, "methods", set()) if m != "HEAD")
            if methods:
                route_paths.add((methods[0], getattr(r, "path", "")))

        assert ("POST", "/v1/points") in route_paths, route_paths
        assert ("POST", "/v1/dream") in route_paths
        assert ("GET", "/v1/search") in route_paths
        assert ("GET", "/v1/context") in route_paths
        # raw-Cypher ops NOT registered (no rest_spec) — drift documented
        assert ("GET", "/v1/sessions") not in route_paths


# ── #4113: capability-not-name guards ───────────────────────────────────────
#
# The guards above/below this class used to assert safety properties with
# hardcoded tool-name strings; a rename or merge in the #3863/#3994 surface
# cutover made them vacuous. These guards key on the OPERATION and carry a
# falsifiability test per declared threat class (T1–T4), so they cannot
# silently pass.

_PROBE_SRC = '''
def _get_org_sdk():
    ...

def _safe(fn, *a, **k):
    ...

def _quota_gated(fn, *a, **k):
    ...

def _http_excluded_error():
    ...

def tortoise_probe_reader():
    return _safe(_quota_gated(_get_org_sdk()._create_point, "points"))

def tortoise_probe_alias():
    sdk = _get_org_sdk()
    return _safe(_quota_gated(sdk._create_point, "points"))

def tortoise_probe_fs():
    return _safe(_get_org_sdk()._ingest_corpus, "/tmp")

def tortoise_probe_org():
    return _safe(_get_org_sdk()._org_create, "team")

def tortoise_probe_guarded_excluded():
    if _transport_is_http():
        return _http_excluded_error()
    return _safe(_quota_gated(_get_org_sdk()._create_point, "points"))

def tortoise_probe_unguarded_excluded():
    return _safe(_quota_gated(_get_org_sdk()._create_point, "points"))

def tortoise_probe_dynamic_table():
    handlers = {}
    return handlers["_create_point"]()

def tortoise_probe_wrap_dynamic():
    return _safe(_quota_gated(dispatch["x"], "points"))

def tortoise_probe_resolve_then_call():
    h = _TABLE["_create_point"]
    return h()

def tortoise_probe_getattr_then_call():
    fn = getattr(_get_org_sdk(), "_create_point")
    return fn()

def tortoise_probe_conditional_guard(n):
    if n == 0:
        return _http_excluded_error()
    return _safe(_quota_gated(_get_org_sdk()._create_point, "points"))

def tortoise_probe_dead_guard():
    if False:
        return _http_excluded_error()
    return _safe(_quota_gated(_get_org_sdk()._create_point, "points"))

def _transport_is_http():
    ...

def _require_stdio():
    return _http_excluded_error()

def tortoise_probe_helper_guard():
    if _transport_is_http():
        return _require_stdio()
    return _safe(_get_org_sdk()._ingest_corpus, "/tmp")

def tortoise_probe_get_dispatch():
    h = _HANDLERS.get("_create_point")
    return h()

def _probe_helper():
    return _get_org_sdk()._create_point

_probe_alias = _probe_helper

def tortoise_probe_alias_helper():
    return _probe_alias()

def _passed_handle_do(client):
    return client._create_point

def tortoise_probe_passed_handle():
    return _passed_handle_do(_get_org_sdk())

def tortoise_probe_inverted_guard():
    if not _transport_is_http():
        return _http_excluded_error()
    return _safe(_get_org_sdk()._create_point, "x")
'''

_BARE_IMPORT_SRC = '''
from tortoise.sdk import _create_point
import tortoise.sdk as sdk

def _get_org_sdk():
    ...

def tortoise_probe_bare_import():
    return _create_point("x")

def tortoise_probe_module_alias():
    return sdk._create_point("x")
'''

_SDK_HELPER_DELEGATION_SRC = '''
def _mod_mut():
    conn.query("CREATE (n:X)")

def _mod_mut_2():
    return _mod_mut()

class TortoiseSDK:
    def via_mod_mut(self):
        return _mod_mut()

    def chain(self):
        return _mod_mut_2()
'''

# A synthetic ledgered entry.  The ledger tests monkeypatch
# DECLARED_BINDING_DIVERGENCES with this tool instead of using the REAL ledger
# keys, because the real ledger is emptied as its two entries are repaired — and a
# test bound to a live ledger would red the build on exactly the action the guard
# itself instructs ("delete the ledger entry").
_LEDGER_TOOL = "tortoise_probe_ledgered"
_LEDGER_DECLARED = "_query"
# ⛔ `_LEDGER_OTHER` MUST BE A **PUBLIC** METHOD, and #12901 forced this choice: the
# ledger's reached half is compared against the PUBLIC reach set (`public_reached` — a
# private helper call is not a binding claim), so a private spelling here makes the
# reached comparison vacuously equal an empty recorded set and
# `test_T3_divergence_ledger_records_the_reached_set` would pass over a dead conjunct.
# `recall_state` held this slot until the batch privatised it to `_recall_state`; the
# slot now takes an approved method, which is what a real binding claim always is.
_LEDGER_OTHER = "list_knowledge"


def _ledger_src(reaches: str) -> str:
    """Source whose handler for `_LEDGER_TOOL` reaches `reaches`."""
    return (
        "def _get_org_sdk():\n"
        "    ...\n\n"
        f"def {_LEDGER_TOOL}(id):\n"
        f"    return _get_org_sdk().{reaches}(id)\n"
    )


def _probe(name: str, sdk_method: str, *, annotations, http_policy: bool,
           risk: str | None = None):
    """A synthetic registry entry for the capability guards.

    `risk` defaults to the tier the annotations describe, so a probe is
    COHERENT unless a test deliberately passes a disagreeing tier — that is how
    `test_exemption_set_is_exact` proves the drift guard can still fire. The
    tier also drives the synthetic `writes` permission (#4122: `writes` is
    derived from `risk`, never declared).
    """
    from tortoise.tool_registry import ToolDefinition
    if risk is None:
        risk = "read" if annotations.read_only_hint is True else "write"
    return ToolDefinition(
        name=name, id=f"surface.probe.{name.removeprefix('tortoise_')}",
        description="probe", annotations_override=annotations, risk=risk,
        http_policy=http_policy, sdk_method=sdk_method,
    )


class TestCapabilityModel:
    """#4113 — guards derived from operation capability, not tool names."""

    def test_derived_sets_are_non_vacuous(self):
        """Sentinels: the derivations really matched (and did not over-match)."""
        from tool_surface_capabilities import (  # noqa: I001
            sdk_filesystem_methods, sdk_graph_mutators, sdk_operator_only_mutators,
        )
        mutators = sdk_graph_mutators()
        assert {"_create_point", "_delete", "_update"} <= mutators
        assert not ({"_query", "_get_point", "_list_pointkinds"} & mutators)
        # over-inclusion sentinel: control-plane READS are not mutators. `apikey_list`
        # was here until #4282 deleted it; `apikey_verify` was the surviving read in the
        # same family until #12901 wave 2 privatised it, so the sentinel now names the
        # SEAMS that carry those bodies (`_apikey_verify`, `_org_get`) rather than going
        # vacuous — the derivation walks every class member, private ones included.
        assert not ({"org_list", "graph_list", "_apikey_verify", "_org_get"} & mutators)
        fs = sdk_filesystem_methods()
        # #11609 batch 2: the walker is `_index_directory` and its public door is
        # `index_sources_from_directory`; the sentinel names both so the derivation
        # cannot go vacuous by following only one of them.
        assert {"_ingest_corpus", "_index_directory",
                "index_sources_from_directory"} <= fs
        assert not ({"_probe_embedded_busy", "_session_index_health"} & fs)
        op = sdk_operator_only_mutators()
        # #12901 wave 2 closed the public control-plane doors; each body survives as the
        # private seam its hosted caller now uses, so the sentinel names the SEAMS.
        assert {"_org_create", "_membership_create", "_apikey_revoke",
                "_invitation_revoke"} <= op
        assert not ({"org_list", "graph_list", "_apikey_verify"} & op)

    def test_handler_operations_reads_value_passed_and_alias_forms(self):
        """`_get_org_sdk().<m>` as a passed value and via an alias are both seen."""
        from tool_surface_capabilities import handler_operations
        assert "_create_point" in handler_operations("tortoise_create_point").operations
        assert "_compute_confidence" in handler_operations("tortoise_compute_confidence").operations

    def test_operator_only_and_filesystem_capabilities_are_http_excluded(self):
        from tool_surface_capabilities import (
            privileged_exposure_violations,
            served_registry,
        )

        assert privileged_exposure_violations(served_registry()) == []

    def test_write_capability_is_classified(self):
        from tool_surface_capabilities import (
            served_registry,
            write_classification_violations,
        )

        assert write_classification_violations(served_registry()) == []

    def test_bindings_resolve(self):
        from tool_surface_capabilities import (
            binding_resolution_violations,
            served_registry,
        )

        assert binding_resolution_violations(served_registry()) == []

    def test_declared_sets_are_live(self):
        """Every declared set entry resolves — a rename fails loudly, it does
        not silently drop out of its check."""
        from tool_surface_capabilities import declared_set_violations, served_registry

        assert declared_set_violations(served_registry()) == []

    def test_every_non_sdk_writer_is_still_served(self):
        """`NON_SDK_WRITER_TOOLS` says "Kept exact" — so assert liveness.

        #3540 review P3: the two retired onboarding switches stay in the set
        (they still resolve and still WRITE), but nothing checked that a
        member's name still exists — a rename would leave the entry pointing at
        nothing while `declared_set_violations` (which iterates live ENTRIES)
        stayed silent.  This is the missing arm.
        """
        from tool_surface_capabilities import NON_SDK_WRITER_TOOLS, served_registry

        served = {e.name for e in served_registry()}
        stale = sorted(NON_SDK_WRITER_TOOLS - served)
        assert stale == [], (
            f"NON_SDK_WRITER_TOOLS names no served tool: {stale} — delete or "
            f"rename the entry")
        writers = {e.name for e in served_registry() if e.writes}
        assert writers >= NON_SDK_WRITER_TOOLS, (
            "a NON_SDK_WRITER_TOOLS member is not writer-annotated: "
            f"{sorted(NON_SDK_WRITER_TOOLS - writers)}")

    def test_every_non_sdk_reader_is_still_served(self):
        """`NON_SDK_READ_TOOLS` is "Kept exact" too, so its liveness needs the same arm.

        #10914 review P3: the writer set got
        `test_every_non_sdk_writer_is_still_served` for exactly this reason and the read
        set got nothing, so a rename on the read side would leave the declaration
        pointing at a name that resolves nowhere while every other check stayed silent —
        `declared_set_violations` iterates live ENTRIES, never the declared names.

        The two extra arms pin what makes the set *mean* "handler-served read": an
        empty `sdk_method` (the binding is in hosted_api, outside the sdk.py
        derivation) and no `writes` flag. A member that gains either belongs in
        `NON_SDK_WRITER_TOOLS` — inheriting the reader exemption would let an
        empty-binding WRITE escape the writer guards by being declared read.
        """
        from tool_surface_capabilities import NON_SDK_READ_TOOLS, served_registry

        served = served_registry()
        names = {e.name for e in served}
        stale = sorted(NON_SDK_READ_TOOLS - names)
        assert stale == [], (
            f"NON_SDK_READ_TOOLS names no served tool: {stale} — delete or rename "
            f"the entry")
        rows = {e.name: e for e in served if e.name in NON_SDK_READ_TOOLS}
        bound = sorted(n for n, e in rows.items() if e.sdk_method)
        assert bound == [], (
            f"a NON_SDK_READ_TOOLS member declares an sdk_method: {bound}")
        writers = sorted(n for n, e in rows.items() if e.writes)
        assert writers == [], (
            f"a NON_SDK_READ_TOOLS member is writer-annotated: {writers} — it "
            f"belongs in NON_SDK_WRITER_TOOLS")

    def test_guards_cover_the_served_set_not_only_the_live_one(self):
        """#3883: a retired name is still resolvable and callable by name, so the
        capability guards must see it. A live-only default left a retired entry's
        handler and binding outside every guard — the exact hole that let a
        retired writer's `writes` flag go unchecked."""
        from tool_surface_capabilities import (
            all_handler_operations,
            registry_entries_by_method,
            served_registry,
        )

        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
        retired = {e.name for e in RETIRED_TOOL_REGISTRY}
        live = {e.name for e in TOOL_REGISTRY}
        assert retired, "the retirement set is empty — this test would be vacuous"
        served = {e.name for e in served_registry()}
        assert served == live | retired

        # The guard defaults must cover the retired half, not just the live half.
        assert retired <= set(all_handler_operations())
        by_method = registry_entries_by_method()
        bound = {e.name for entries in by_method.values() for e in entries}
        assert retired & bound, (
            "no retired entry is reachable through the binding index — the guards "
            "would not see a retired entry's declared binding")

    # ── falsifiability — each declared threat class must be able to fail ──

    def test_T1_inverted_self_guard_fails(self):
        """A guard whose transport test is NEGATED lets HTTP through — it must
        not count as a self-guard."""
        from tool_surface_capabilities import (
            handler_self_guards,
            write_classification_violations,
        )

        from tortoise.tool_registry import _rw
        entry = _probe("tortoise_probe_inverted_guard", "_create_point",
                       annotations=_rw(), http_policy=False)
        assert not handler_self_guards("tortoise_probe_inverted_guard", _PROBE_SRC)
        assert write_classification_violations([entry], _PROBE_SRC)

    def test_T1_bare_import_and_module_alias_fail(self):
        """`from tortoise.sdk import _create_point` and `import tortoise.sdk as s;
        s._create_point` are both statically resolvable writes."""
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import _ro
        for probe in ("tortoise_probe_bare_import", "tortoise_probe_module_alias"):
            entry = _probe(probe, "_query", annotations=_ro(), http_policy=True)
            assert write_classification_violations([entry], _BARE_IMPORT_SRC), probe

    def test_T4_per_site_duplicate_weight_fails(self):
        """T4: a per-METHOD model would collapse this; per-site must catch one
        weighted and one unweighted site for the same method."""
        from tool_surface_capabilities import wrap_site_violations
        src = (
            "def _get_org_sdk(): ...\n"
            "def _safe(fn, *a, **k): ...\n"
            "def _quota_gated(fn, *a, **k): ...\n"
            "def a(): return _quota_gated(_get_org_sdk()._create_point, abuse_weight=1)\n"
            "def b(): return _quota_gated(_get_org_sdk()._create_point)\n"
        )
        assert wrap_site_violations(src)

    def test_T1_read_labelled_tool_reaching_a_write_fails(self):
        """T1: a merged tool labelled read-only whose handler writes."""
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import _ro
        for probe in ("tortoise_probe_reader", "tortoise_probe_alias"):
            entry = _probe(probe, "_query", annotations=_ro(), http_policy=True)
            assert write_classification_violations([entry], _PROBE_SRC), probe

    def test_T1_exempted_tool_without_self_guard_fails(self):
        """T1 variant: HTTP-excluded is NOT enough — the handler must self-guard."""
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import _rw
        unguarded = _probe("tortoise_probe_unguarded_excluded", "_create_point",
                           annotations=_rw(), http_policy=False)
        guarded = _probe("tortoise_probe_guarded_excluded", "_create_point",
                         annotations=_rw(), http_policy=False)
        assert write_classification_violations([unguarded], _PROBE_SRC)
        assert not write_classification_violations([guarded], _PROBE_SRC)

    def test_T1_self_guarding_writer_on_a_reading_tier_fails(self):
        """T1 (2a-prime, #4122 review): the SELF-GUARD must not excuse the TIER.

        The `http_policy is False` exemption is about the SURFACE (the tool is not
        reachable over HTTP), and the arm below it accepts a self-guarding
        HTTP-excluded writer.  Neither says anything about the `risk` RUNG, so a
        later lane could demote `dream` / `backfill_v25` / `index_files` /
        `ingest_corpus` to `read` (or `maintenance`) and every other arm would stay
        green: the handler self-guards, so 2a passes; the annotation is `read`, so
        2b passes.  The tier therefore needs its OWN arm, and this is the
        falsifiability test for it — a DELETED arm leaves every other test green.

        `tortoise_probe_guarded_excluded` is exactly that shape: it self-guards
        (the T1 test above asserts the entry is otherwise clean) AND its handler
        reaches `create_point`, a `sdk_graph_mutators()` member.
        """
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import MAINTENANCE_TIER, _ro, _rw
        # Same handler as the clean entry above — the self-guard is real.
        for tier, ann in (("read", _ro()), (MAINTENANCE_TIER, _rw())):
            demoted = _probe("tortoise_probe_guarded_excluded", "_create_point",
                             annotations=ann, http_policy=False, risk=tier)
            violations = write_classification_violations([demoted], _PROBE_SRC)
            assert any("but its handler reaches write(s)" in v for v in violations), (
                f"a self-guarding HTTP-excluded entry demoted to risk={tier!r} whose "
                f"handler reaches a graph mutation was NOT reported — the 2a-prime "
                f"arm is gone or unreachable: {violations}")
            # …and nothing ELSE is wrong with it (this pins the arm, not a pile-up).
            assert violations == [v for v in violations
                                  if "but its handler reaches write(s)" in v]
        # The writing tiers are what the same handler is SUPPOSED to carry.
        for tier in ("destructive", "write"):
            kept = _probe("tortoise_probe_guarded_excluded", "_create_point",
                          annotations=_rw(), http_policy=False, risk=tier)
            assert not [v for v in write_classification_violations([kept], _PROBE_SRC)
                        if "but its handler reaches write(s)" in v], (
                f"risk={tier!r} is a writing tier — the reading-tier arm must not "
                f"fire on it")

    def test_T2_http_tool_reaching_privileged_capability_fails(self):
        """T2: filesystem and control-plane legs."""
        from tool_surface_capabilities import privileged_exposure_violations

        from tortoise.tool_registry import _ro
        for probe in ("tortoise_probe_fs", "tortoise_probe_org"):
            entry = _probe(probe, "_query", annotations=_ro(), http_policy=True)
            assert privileged_exposure_violations([entry], _PROBE_SRC), probe

    def test_T3_stale_binding_and_missing_handler_fail(self):
        """T3: a renamed/removed operation or handler must fail, not vanish."""
        from tool_surface_capabilities import binding_resolution_violations

        from tortoise.tool_registry import _ro
        stale = _probe("tortoise_create_point", "no_such_method_xyz",
                       annotations=_ro(), http_policy=True)
        assert any("does not resolve" in v
                   for v in binding_resolution_violations([stale]))
        handlerless = _probe("tortoise_no_handler_at_all", "_query",
                             annotations=_ro(), http_policy=True)
        assert any("no module-level handler" in v
                   for v in binding_resolution_violations([handlerless]))
        dynamic = _probe("tortoise_probe_dynamic_table", "_query",
                         annotations=_ro(), http_policy=True)
        assert any("dispatch" in v
                   for v in binding_resolution_violations([dynamic], _PROBE_SRC))

    def test_T1_resolve_then_call_dispatch_fails_closed(self):
        """T1: a name-keyed dispatch table bound then called (`h = _TABLE[k]; h()`)
        must fail closed, not silently yield no operations."""
        from tool_surface_capabilities import binding_resolution_violations

        from tortoise.tool_registry import _ro
        for probe in ("tortoise_probe_resolve_then_call",
                      "tortoise_probe_getattr_then_call"):
            entry = _probe(probe, "_query", annotations=_ro(), http_policy=True)
            violations = binding_resolution_violations([entry], _PROBE_SRC)
            assert any("dispatch" in v for v in violations), (probe, violations)

    def test_T3_divergence_ledger_checked_when_declaration_does_not_resolve(self, monkeypatch):
        """A ledgered entry whose declaration drifts to an already-exempt dangling
        name (a `DANGLING_SDK_DECLARATIONS` member, which does not resolve) must
        still be reported.  Skipping non-resolving declarations — correct for
        unledgered entries — would leave a stale ledger entry green forever."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import _ro
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {
            _LEDGER_TOOL: tsc.DeclaredBindingDivergence(
                _LEDGER_DECLARED, frozenset({_LEDGER_OTHER}), "synthetic"),
        })
        drifted = _probe(_LEDGER_TOOL, "upsert_tenant_manifest",
                         annotations=_ro(), http_policy=True)
        violations = tsc.binding_resolution_violations(
            [drifted], _ledger_src(_LEDGER_OTHER))
        assert any("update the entry" in v for v in violations), violations

    def test_T3_handlerless_entry_is_not_a_binding_divergence(self):
        """An entry with no module-level handler is already reported by the
        handler-existence arm.  Asserting it *also* \"never reaches\" its
        declaration is noise — it names a handler that does not exist."""
        from tool_surface_capabilities import binding_resolution_violations

        from tortoise.tool_registry import _ro
        handlerless = _probe("tortoise_no_handler_at_all", "_query",
                             annotations=_ro(), http_policy=True)
        violations = binding_resolution_violations([handlerless])
        assert any("no module-level handler" in v for v in violations), violations
        assert not any("never" in v for v in violations), violations

    def test_T3_declared_binding_must_be_reached_not_merely_resolvable(self):
        """#4337: a declared `sdk_method` that RESOLVES but is never called must
        fail. `query` is a real method on TortoiseSDK, so the resolution arm
        passes it; only reading the handler body can see that this handler calls
        `create_point` instead."""
        from tool_surface_capabilities import binding_resolution_violations

        from tortoise.tool_registry import _ro
        diverged = _probe("tortoise_probe_reader", "_query",
                          annotations=_ro(), http_policy=True)
        violations = binding_resolution_violations([diverged], _PROBE_SRC)
        assert any("never" in v and "_query" in v for v in violations), violations

    def test_T3_divergence_ledger_cannot_outlive_its_defect(self, monkeypatch):
        """The ledger is exact in BOTH directions: a repaired divergence must red
        the build until its entry is deleted.  Run on a SYNTHETIC ledger so the
        test survives the repair of the real entries."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import _ro
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {
            _LEDGER_TOOL: tsc.DeclaredBindingDivergence(
                _LEDGER_DECLARED, frozenset({_LEDGER_OTHER}), "synthetic"),
        })
        repaired = _probe(_LEDGER_TOOL, _LEDGER_DECLARED,
                          annotations=_ro(), http_policy=True)
        violations = tsc.binding_resolution_violations(
            [repaired], _ledger_src(_LEDGER_DECLARED))
        assert any("delete the ledger entry" in v for v in violations), violations

    def test_T3_divergence_ledger_records_the_declared_method(self, monkeypatch):
        """A ledger keyed on the tool name alone is a blanket exemption: the entry
        could re-diverge to a DIFFERENT declared method and stay green.  This
        covers the declared half of the recorded divergence."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import _ro
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {
            _LEDGER_TOOL: tsc.DeclaredBindingDivergence(
                _LEDGER_DECLARED, frozenset({_LEDGER_OTHER}), "synthetic"),
        })
        drifted = _probe(_LEDGER_TOOL, "_get_point",
                         annotations=_ro(), http_policy=True)
        violations = tsc.binding_resolution_violations(
            [drifted], _ledger_src(_LEDGER_OTHER))
        assert any("update the entry" in v for v in violations), violations

    def test_T3_declared_private_method_counts_as_reached(self, monkeypatch):
        """Presence of the declared method is asked of the RAW reach set.  A
        declared PRIVATE SDK method is a real binding: filtering it out first would
        report it unreached, and a ledgered one could never clear its entry."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import _ro
        private = _probe(_LEDGER_TOOL, "_get_proj",
                         annotations=_ro(), http_policy=True)
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {})
        assert not any("never" in v for v in tsc.binding_resolution_violations(
            [private], _ledger_src("_get_proj")))

    def test_T3_divergence_ledger_records_the_reached_set(self, monkeypatch):
        """The REACHED half of the recorded divergence, on its own.  Without this
        the reached comparison is dead weight — the declared-drift test exercises
        only the other conjunct, so deleting the reached check leaves the suite
        green."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import _ro
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {
            _LEDGER_TOOL: tsc.DeclaredBindingDivergence(
                _LEDGER_DECLARED, frozenset(), "synthetic"),
        })
        same_declared = _probe(_LEDGER_TOOL, _LEDGER_DECLARED,
                               annotations=_ro(), http_policy=True)
        violations = tsc.binding_resolution_violations(
            [same_declared], _ledger_src(_LEDGER_OTHER))
        assert any("update the entry" in v for v in violations), violations

    def test_T1_partial_or_dead_self_guard_fails(self):
        """T1: presence of `_http_excluded_error` is not enough — a conditional
        or dead guard does not dominate the write, so it must fail."""
        from tool_surface_capabilities import (
            handler_self_guards,
            write_classification_violations,
        )

        from tortoise.tool_registry import _rw
        for probe in ("tortoise_probe_conditional_guard",
                      "tortoise_probe_dead_guard"):
            entry = _probe(probe, "_create_point", annotations=_rw(), http_policy=False)
            assert not handler_self_guards(probe, _PROBE_SRC), probe
            assert write_classification_violations([entry], _PROBE_SRC), probe
        # a helper-delegated guard DOES count (no false-red)
        assert handler_self_guards("tortoise_probe_helper_guard", _PROBE_SRC)

    def test_exemption_set_is_exact(self):
        """2b: an entry's MCP hints and its declared `risk` tier must be the same
        statement — measured over the SERVED set, retired names included (#3883):
        a retired writer is still callable by name, so it is not exempt from the
        guard. Two directions are checked (#4122): `readOnlyHint` must be True
        exactly for `risk == "read"` (a hint set that disagrees changes client
        auto-approval behaviour), and `writes` must be True exactly for the
        writing tiers. The rogue probes below prove both can still fire."""
        from tool_surface_capabilities import exemption_set_violations, served_registry

        from tortoise.tool_registry import _ro, _rw
        served = served_registry()
        assert served, "served registry is empty — the check would be vacuous"
        assert exemption_set_violations(served) == []
        # A read tier carrying a writer annotation — exactly the #4474 defect —
        # is caught on the readOnlyHint half.
        rogue = _probe("tortoise_rogue_writer", "_query", annotations=_rw(),
                       http_policy=False, risk="read")
        assert exemption_set_violations([rogue])
        # The reverse direction: a declared writer behind a read annotation.
        reverse = _probe("tortoise_rogue_reader", "_query", annotations=_ro(),
                         http_policy=False, risk="write")
        assert exemption_set_violations([reverse])
        # `maintenance` is the third state and must NOT be read as either: the
        # writer annotation is correct there (it does refresh stored state), so
        # a maintenance probe with the derived hints is clean …
        maint_ok = _probe("tortoise_probe_maint", "_query", annotations=_rw(),
                          http_policy=True, risk="maintenance")
        assert exemption_set_violations([maint_ok]) == []
        # … while a `writes` permission that disagrees with the tier is caught on
        # its own half. `writes` is a DERIVED property on the real dataclass, so
        # the arm is proven against a duck-typed entry — if `writes` ever goes
        # back to being a declared field, this is the check that keeps it honest.
        import types
        forged = types.SimpleNamespace(
            name="tortoise_probe_forged",
            risk="maintenance",
            writes=True,          # needs graphs:write — but maintenance must not
            annotations=_rw(),
        )
        assert any("`writes` disagrees with the risk tier" in v
                   for v in exemption_set_violations([forged]))

    def test_guard4_rename_simulation_fails_loudly(self):
        """A stale write-surface map (renamed/removed tool, or a declared write
        whose wrap site vanished) must fail — never silently pass."""
        from tool_surface_capabilities import (
            DECLARED_WRITE_SURFACE_MAP,
            write_surface_map_violations,
        )
        # a renamed tool name is no longer live → dead-name violation
        renamed = dict(DECLARED_WRITE_SURFACE_MAP)
        renamed["_create_point"] = "tortoise_create_point_RENAMED"
        assert any("non-existent" in v
                   for v in write_surface_map_violations(renamed))
        # a declared method whose wrap site is gone → inverse violation
        dropped = dict(DECLARED_WRITE_SURFACE_MAP)
        dropped["no_such_wrapped_method"] = "tortoise_create_point"
        assert any("stale map" in v
                   for v in write_surface_map_violations(dropped))
        # ⛔ THE VALUE IS GRADED TOO, and this mutation is the one that proves it
        # (`#14249` review P2-1). The clause it exercises had NO arm: the assertion
        # above points a value at a DEAD name (the `dead` clause), and the one above
        # THAT adds a key with no wrap site (the `inverse` clause — which also happens
        # to trip the reach clause, because no handler reaches a method that does not
        # exist). Neither ASSERTS the wrong-door message, so neither can red if that
        # clause is deleted — which is how `link_entities -> tortoise_create_point`
        # stayed green while the entry's own comment claimed the pair is what makes the
        # wrap site checkable.
        # The pair below is measured wrong against the source (the arm builds the tool's
        # own handler reach), and `tortoise_create_point` is live and write-typed, so
        # only the reach clause can red it — deleting that clause reds this line.
        wrong_door = dict(DECLARED_WRITE_SURFACE_MAP)
        wrong_door["link_entities"] = "tortoise_create_point"
        assert any("wrong door" in v
                   for v in write_surface_map_violations(wrong_door)), (
            "a method pointed at a live write tool whose handler never reaches it "
            "must red — otherwise the map's VALUE is ungraded"
        )
        # FORWARD: a wrap site with no map entry is reported (no KeyError)
        # #4282 Phase 2: the dropped key must be a method that really HAS a wrap
        # site in `tortoise/mcp_server.py` — this mutation is only non-vacuous
        # while the key it deletes exists in the map AND in the AST scan.
        # `update_point` retired into the container, so deleting it became a
        # no-op and the assertion could never fire; `update_knowledge` is the
        # live site (three of them: `tortoise_update_point` 5578,
        # `tortoise_update` 6529, `tortoise_update_entity` 6832 — #12915 review F1
        # added the middle one when the container's `props` arm was re-routed).
        assert "update_knowledge" in DECLARED_WRITE_SURFACE_MAP
        omitted = {k: v for k, v in DECLARED_WRITE_SURFACE_MAP.items()
                   if k != "update_knowledge"}
        assert any("unmapped" in v
                   for v in write_surface_map_violations(omitted))

    def test_T1_dict_get_dispatch_fails_closed(self):
        """T1: `h = _HANDLERS.get(k); h()` (the idiomatic dispatch table) must
        fail closed, not silently yield no operations."""
        from tool_surface_capabilities import binding_resolution_violations

        from tortoise.tool_registry import _ro
        entry = _probe("tortoise_probe_get_dispatch", "_query",
                       annotations=_ro(), http_policy=True)
        violations = binding_resolution_violations([entry], _PROBE_SRC)
        assert any("dispatch" in v for v in violations), violations

    def test_T1_alias_helper_and_passed_handle_fail(self):
        """T1: a module-level function alias and an SDK handle passed to a
        helper are both statically resolvable and must be caught."""
        from tool_surface_capabilities import (
            handler_operations,
            write_classification_violations,
        )

        from tortoise.tool_registry import _ro
        for probe in ("tortoise_probe_alias_helper", "tortoise_probe_passed_handle"):
            assert "_create_point" in handler_operations(probe, _PROBE_SRC).operations
            entry = _probe(probe, "_query", annotations=_ro(), http_policy=True)
            assert write_classification_violations([entry], _PROBE_SRC), probe

    def test_sdk_mutator_closure_follows_module_helpers(self):
        """sdk_graph_mutators() must propagate through a module-level helper."""
        from tool_surface_capabilities import sdk_graph_mutators
        mutators = sdk_graph_mutators(_SDK_HELPER_DELEGATION_SRC)
        assert {"mod:_mod_mut", "via_mod_mut", "chain"} <= mutators

    def test_leading_benign_statement_does_not_false_red_self_guard(self):
        """A benign assignment before the HTTP guard is still a valid guard."""
        from tool_surface_capabilities import handler_self_guards
        src = (
            "def _transport_is_http(): ...\n"
            "def _http_excluded_error(): ...\n"
            "def _get_org_sdk(): ...\n"
            "def _safe(fn, *a, **k): ...\n"
            "def tortoise_probe_benign():\n"
            "    x = 1\n"
            "    if _transport_is_http():\n"
            "        return _http_excluded_error()\n"
            "    return _safe(_get_org_sdk()._create_point, 'x')\n"
        )
        assert handler_self_guards("tortoise_probe_benign", src)

    def test_T4_dynamic_wrap_site_fails(self):
        """T4: a wrap site whose target cannot be resolved statically fails."""
        from tool_surface_capabilities import quota_gated_wrap_sites
        unresolved = quota_gated_wrap_sites(_PROBE_SRC).unresolved
        assert unresolved, "dynamic wrap site not detected"
        assert any("unresolvable" in u for u in unresolved)

    def test_declared_set_violations_can_fail(self):
        """The declared-set liveness predicate is itself falsifiable."""
        from tool_surface_capabilities import declared_set_violations

        from tortoise.tool_registry import TOOL_REGISTRY
        without_dream = [e for e in TOOL_REGISTRY if e.sdk_method != "_dream"]
        assert any("no tool binding" in v or "does not resolve" in v
                   for v in declared_set_violations(without_dream))
        # a synthetic SDK lacking a declared method fails resolution
        assert any("does not resolve" in v
                   for v in declared_set_violations(TOOL_REGISTRY,
                                                   sdk_src="class TortoiseSDK:\n    pass\n"))

    def test_read_through_non_sdk_binding_is_checked_by_tool_name(
            self, monkeypatch):
        """#4035 review (P1): the READ_THROUGH read-classification property must
        survive a blanked declaration.  A handler-served read-through op declares no
        `sdk_method`, so the `by_method` loop in declared_set_violations can never
        key on it; the property is asserted per TOOL NAME via NON_SDK_READ_BINDINGS.

        The live ledger declares ONE handler-served read-through door since #12951
        (`check_confidence` → `tortoise_provenance`: blanked `sdk_method`, reach inside
        the `_check_confidence_provenance` helper), so the premise is no longer
        "empty" — it is "exactly that one". The probe below still drives the SAME arm
        over a SECOND live handler-served row, so the check is exercised for a door the
        live declaration does not name.

        Mutation: re-classify the bound tool as a pure `read` and the guard must go
        red — #4122 moved the required posture from "readOnlyHint is True" to
        `risk == "maintenance"`, so the mutation that must be caught is a return to
        the tier the ruling retired.  Deleting the TOOL-NAME arm from
        `declared_set_violations` also reds this test, which is the point.
        """
        import dataclasses

        import tool_surface_capabilities as tsc
        from tool_surface_capabilities import declared_set_violations, served_registry

        # The real registry is clean — the violation below is caused by the probe.
        assert declared_set_violations(served_registry()) == []
        # ... and the live ledger declares exactly the #12951 door, whose tool is
        # handler-served (`sdk_method=""`) — the premise of the finding, restated.
        # ⚠ The live intersection alone would be a statement about the state; the
        # probe below is what proves the invariant has a false branch.
        assert not any(e.sdk_method == "get_tenant_packs" for e in served_registry())
        assert tsc.NON_SDK_READ_BINDINGS == {
            "check_confidence": "tortoise_provenance"}, tsc.NON_SDK_READ_BINDINGS
        assert set(tsc.READ_THROUGH_WRITE_METHODS) & set(tsc.NON_SDK_READ_BINDINGS) \
            == {"check_confidence"}

        probe_op, probe_tool = "probe_read_through", "tortoise_entity_profile"
        monkeypatch.setitem(tsc.READ_THROUGH_WRITE_METHODS, probe_op,
                            "synthetic self-heal refresh (probe)")
        monkeypatch.setitem(tsc.NON_SDK_READ_OPERATIONS, probe_op,
                            "synthetic handler-served read (probe)")
        monkeypatch.setitem(tsc.NON_SDK_READ_BINDINGS, probe_op, probe_tool)

        # Non-vacuity of the invariant above: for a read-through op bound to a
        # handler-served tool the SAME expression is false, so it is not a tautology
        # that can never red.
        assert set(tsc.READ_THROUGH_WRITE_METHODS) & set(tsc.NON_SDK_READ_BINDINGS) \
            == {probe_op, "check_confidence"}

        # Non-vacuity: the probe binds a LIVE handler-served row with no sdk_method,
        # i.e. exactly the shape the `by_method` loop cannot see.
        bound = [e for e in served_registry() if e.name == probe_tool]
        assert bound and not bound[0].sdk_method, (
            f"{probe_tool} must be a live, handler-served row for this probe")
        # The probe row is a `read` today, so the declaration reds IMMEDIATELY — that
        # IS the property (#4122: a read-through write must declare `maintenance`).
        violations = declared_set_violations(served_registry())
        assert any(probe_op in v and "non-maintenance HTTP tool" in v
                   for v in violations), violations

        # ... and the same declaration is CLEAN once the row carries the posture the
        # ruling requires, so the red above is about the tier and nothing else.
        repaired = [dataclasses.replace(e, risk="maintenance")
                    if e.name == probe_tool else e
                    for e in served_registry()]
        assert declared_set_violations(repaired) == [], (
            "the probe declaration must be clean at the required tier")

        # The converse direction: the arm is TOOL-NAME keyed, so deleting the binding
        # quietly retires the check — this is the #4035 shape, and the `by_method`
        # loop cannot see a handler-served row at all.
        assert not bound[0].sdk_method
        monkeypatch.delitem(tsc.NON_SDK_READ_BINDINGS, probe_op)
        assert any(
            f"NON_SDK_READ_OPERATIONS entry {probe_op!r} has no tool binding" in v
            for v in declared_set_violations(served_registry()))

    def test_read_through_non_sdk_binding_is_live(self, monkeypatch):
        """#4035 review (P1): the op→tool binding is live, in BOTH directions.

        The guard refuses `bound_tool is None or bound_tool not in by_name` — an op
        with no binding AND an op bound to a tool that has vanished from the served
        set. Both halves exist because a rename drops the check silently otherwise.

        Driven by probes, since the LIVE ledger's only entry (#12951's
        `tortoise_provenance`) names a tool that does resolve. Deleting EITHER half of
        the guard's condition leaves one of the two assertions green: measured by the
        reviewer as a surviving mutant when only the `None` half was covered.
        """
        import tool_surface_capabilities as tsc
        from tool_surface_capabilities import declared_set_violations, served_registry

        assert declared_set_violations(served_registry()) == []
        # (a) an op declared with NO binding at all.
        monkeypatch.setitem(tsc.NON_SDK_READ_OPERATIONS,
                            "probe_unbound_op", "synthetic unbound read (probe)")
        assert any(
            "NON_SDK_READ_OPERATIONS entry 'probe_unbound_op' has no tool binding" in v
            for v in declared_set_violations(served_registry()))
        # (b) an op bound to a tool that is not SERVED (a rename): the binding is
        # present, so only the `not in by_name` half of the condition can catch it.
        monkeypatch.setitem(tsc.NON_SDK_READ_BINDINGS,
                            "probe_unbound_op", "tortoise_probe_renamed_away")
        assert any(
            "NON_SDK_READ_OPERATIONS entry 'probe_unbound_op' has no tool binding" in v
            for v in declared_set_violations(served_registry()))
        # ...and the same for the writer ledger, whose liveness arm is separate.
        monkeypatch.setitem(tsc.NON_SDK_WRITER_OPERATIONS,
                            "probe_unbound_write", "synthetic unbound write (probe)")
        monkeypatch.setitem(tsc.NON_SDK_WRITER_BINDINGS,
                            "probe_unbound_write", "tortoise_probe_renamed_away")
        assert any(
            "NON_SDK_WRITER_OPERATIONS entry 'probe_unbound_write' has no tool binding" in v
            for v in declared_set_violations(served_registry()))

    def test_a_non_read_row_never_claims_read_only_in_its_description(self):
        """#9575: the description is the OTHER string an agent reads before calling.

        A tool that is not a read may not advertise itself as read-only.
        `tortoise_packs_list` fronts `get_tenant_packs`, whose
        `ensure_tenant_packs` MERGEs a missing starter `:PackInstall` activation.
        PR #9573 (#4122) fixed that entry's HINT channel for exactly that reason
        (it no longer declares `readOnlyHint: true`) but deliberately left the
        description asserting "Read-only;" (#9575).  A hint a client
        auto-approves on and the prose an agent reads must agree about whether the
        call can write — and since #9573 landed, BOTH halves are checkable here:
        the hint is `risk == read`, so the prose is held to the same axis.

        The offender set is keyed on `risk != "read"` — the axis #9575's
        acceptance clause names ("no entry whose `risk` is not `read` carries a
        'Read-only;' claim in its description") — NOT on a derivation
        (`writes or in READ_THROUGH_WRITE_METHODS`).  A derivation-keyed filter has
        a real hole: post-#9573 the only class that is `risk != read` AND
        `writes == False` is `maintenance`, and nothing pins
        `maintenance ⊆ READ_THROUGH_WRITE_METHODS`, so a NEW `maintenance` row
        outside both declared dicts would be skipped and could carry
        "Read-only;" with every gate green (the exact defect #9575 exists to
        prevent).  A probe row below pins that hole shut.

        The declaration-derived set is still computed and asserted, but as a
        COVERAGE cross-check rather than as the predicate: every declared
        read-through writer must still resolve to a live tool (so a read-through
        writer that gains a tool without a derivable binding fails loudly instead
        of silently dropping out — `declared_set_violations` skips an op whose
        binding is absent, which is how the #4035 shape disappears), and it must
        land in the `risk != read` set.

        Mutation: restore "Read-only;" to `tortoise_packs_list` and this goes red.
        """
        import re
        from types import SimpleNamespace

        import tool_surface_capabilities as tsc
        from tool_surface_capabilities import served_registry

        # A read-only CLAIM.  Negation-aware: `tortoise_get_source_reliability`
        # says "so not read-only", which is the opposite claim.  There is
        # deliberately NO attributive exemption (the form "a read-only key" is
        # used only in docs and comments, never in a registry description), because
        # a lookahead would exempt the whole occurrence — "safe for a read-only
        # client" describes the TOOL and must be caught.  If a future row genuinely
        # needs one, record it in a ledger with its exact phrasing, the way
        # `tool_surface_capabilities.READ_THROUGH_WRITE_METHODS` records its
        # decisions, rather than widening this pattern.
        claim = re.compile(r"(?<!not )(?<!never )read[\s\-]?only", re.IGNORECASE)

        def offenders_in(rows: dict) -> list[str]:
            """Every non-read row whose description claims read-only (#9575)."""
            return sorted(
                f"{name}: {claim.search(e.description).group(0)!r} in a "
                f"risk={e.risk!r} row"
                for name, e in rows.items()
                if e.risk != "read" and claim.search(e.description)
            )

        entries = {e.name: e for e in served_registry()}
        by_method = {e.sdk_method: e.name for e in entries.values() if e.sdk_method}
        unbound = set(tsc.READ_THROUGH_WRITE_METHODS) - set(by_method) - set(
            tsc.NON_SDK_READ_BINDINGS)
        assert unbound == set(), (
            "a read-through writer has NO derivable tool binding, so the coverage "
            f"cross-check below would silently skip it: {sorted(unbound)}")
        self_heal_writers = {
            by_method[method]
            for method in tsc.READ_THROUGH_WRITE_METHODS
            if method in by_method
        } | {
            tool
            for operation, tool in tsc.NON_SDK_READ_BINDINGS.items()
            if operation in tsc.READ_THROUGH_WRITE_METHODS
        }

        # Coverage cross-check: the declaration is live, and every declared
        # read-through writer is in the risk-keyed set the predicate uses — so the
        # two derivations cannot drift apart without this failing.
        assert self_heal_writers <= set(entries), (
            f"a declared read-through writer binds no live tool: "
            f"{sorted(self_heal_writers - set(entries))}")
        # ⛔ The handler-served half is NOT empty any more: #12951 declared
        # `tortoise_provenance` by TOOL NAME, because its binding is blanked
        # (`sdk_method=""`) and its reach to `check_confidence` sits inside the
        # `_check_confidence_provenance` HELPER — the exact #4035 blind spot. Pinned
        # LITERALLY so a second name-keyed declaration is a decision, not a diff.
        name_keyed = {
            tool for operation, tool in tsc.NON_SDK_READ_BINDINGS.items()
            if operation in tsc.READ_THROUGH_WRITE_METHODS
        }
        assert name_keyed == {"tortoise_provenance"}, (
            "the handler-served read-through declaration changed: "
            f"{sorted(name_keyed)}")
        # The TOOL-NAME arm that reads it is exercised against a probe in
        # `test_read_through_non_sdk_binding_is_checked_by_tool_name`.
        assert self_heal_writers == {
            by_method[m] for m in tsc.READ_THROUGH_WRITE_METHODS if m in by_method
        } | name_keyed
        assert "tortoise_compute_confidence" in self_heal_writers
        assert self_heal_writers <= {
            name for name, e in entries.items() if e.risk != "read"}, (
            "a declared read-through writer is classified as a READ, so the prose "
            "lint would skip it: "
            + str(sorted(n for n in self_heal_writers
                         if entries[n].risk == "read")))

        # Non-vacuous: the risk-keyed set is live and names the #4122 row.
        maintenance_rows = {
            name for name, e in entries.items() if e.risk != "read"}
        assert maintenance_rows, "no non-read row exists — the predicate checks nothing"
        assert "tortoise_compute_confidence" in maintenance_rows

        # The predicate itself is falsifiable in both directions.
        assert claim.search("Read-only; empty result when nothing is installed")
        assert not claim.search("a write-through projection, so not read-only")
        # ... and a claim about the TOOL is caught even when a client noun follows.
        assert claim.search("safe for a read-only client — it refreshes a cache")

        # ... and it is keyed on `risk`, not on a derivable writer set: a
        # `maintenance` row that is in NEITHER declared dict (`writes=False`, no
        # derivable binding) is still caught — the hole a derivation-keyed filter
        # leaves open.
        probe = dict(entries)
        probe["tortoise_probe_maintenance"] = SimpleNamespace(
            name="tortoise_probe_maintenance", risk="maintenance", writes=False,
            description="Read-only; synthetic probe, declared in no ledger.")
        assert not probe["tortoise_probe_maintenance"].writes
        assert "tortoise_probe_maintenance" not in self_heal_writers
        assert offenders_in(probe) == [
            "tortoise_probe_maintenance: 'Read-only' in a risk='maintenance' row"]
        # ... while a genuine READ row claiming read-only is not an offender.
        probe["tortoise_probe_read"] = SimpleNamespace(
            name="tortoise_probe_read", risk="read", writes=False,
            description="Read-only; a pure read is allowed to say so.")
        assert offenders_in(probe) == [
            "tortoise_probe_maintenance: 'Read-only' in a risk='maintenance' row"]

        offenders = offenders_in(entries)
        assert offenders == [], (
            "an entry whose `risk` is not `read` advertises itself as read-only — an "
            "agent that reads the description (not the hint) will call it expecting "
            "no writes:\n  "
            + "\n  ".join(offenders))

    def test_read_through_non_sdk_op_is_not_a_resolution_exemption(self):
        """#4035 review (P1 consequence 2): `get_tenant_packs` must NOT stay in
        DANGLING_SDK_DECLARATIONS.  Its only declaration was blanked, so keeping
        it there would exempt a *future* row that re-declares it from the
        resolution arm — the re-declaration is the defect, not an exemption.
        Mutation: a synthetic entry declaring it must fail resolution.
        """
        from tool_surface_capabilities import (
            DANGLING_SDK_DECLARATIONS,
            binding_resolution_violations,
        )

        from tortoise.tool_registry import _ro
        assert "get_tenant_packs" not in DANGLING_SDK_DECLARATIONS
        assert "health" in DANGLING_SDK_DECLARATIONS  # the legitimately-declared row

        redeclared = _probe("tortoise_probe_redeclared_packs", "get_tenant_packs",
                            annotations=_ro(), http_policy=True)
        assert any("does not resolve" in v
                   for v in binding_resolution_violations([redeclared]))

    def test_second_nonsdk_writer_declarer_is_checked(self, monkeypatch):
        """#4035 review (P2d): the writer-op check keeps its OP-KEYED arm.  The
        name-keyed NON_SDK_WRITER_BINDINGS arm alone checked one named tool; a
        SECOND entry declaring the op read-annotated passed both that arm and the
        resolution exemption.  Mutation: it must now go red.

        The live ledger is EMPTY since #11609 batch 1 archived every MCP door onto a
        non-SDK writer helper (`upsert_tenant_manifest`'s was
        `tortoise_pack_install`, which is now under `archive/mcp-tools/`), so this
        drives the SAME arm with a probe declaration: emptying the ledger must not
        retire the #4035 check it pays for.
        """
        import tool_surface_capabilities as tsc
        from tool_surface_capabilities import (
            served_registry,
            write_classification_violations,
        )

        from tortoise.tool_registry import _ro
        probe_op = "probe_helper_write"
        monkeypatch.setitem(tsc.NON_SDK_WRITER_OPERATIONS, probe_op,
                            "synthetic handler-reached write (probe)")
        monkeypatch.setitem(tsc.NON_SDK_WRITER_BINDINGS, probe_op,
                            "tortoise_probe_writer_door")
        second = _probe("tortoise_probe_second_manifest_writer",
                        probe_op, annotations=_ro(), http_policy=True)
        assert any("non-SDK writer operation" in v
                   for v in write_classification_violations(
                       [*served_registry(), second])), (
            "a SECOND read-annotated declarer of a non-SDK writer op must go red")

    def test_declared_binding_divergence_ledger_is_live(self, monkeypatch):
        """#4337: a ledger key whose registry entry is gone must fail, not persist
        unexamined — the name-goes-stale vacuity #4113 exists to remove. The
        divergence arm iterates ENTRIES, so it cannot see a key with no entry."""
        import tool_surface_capabilities as tsc

        from tortoise.tool_registry import TOOL_REGISTRY
        monkeypatch.setattr(tsc, "DECLARED_BINDING_DIVERGENCES", {
            "tortoise_probe_absent_ledger_key": tsc.DeclaredBindingDivergence(
                _LEDGER_DECLARED, frozenset(), "synthetic"),
        })
        assert any("no registry entry" in v
                   for v in tsc.declared_set_violations(TOOL_REGISTRY))

    def test_guard1_declared_and_unguarded_branches_fail(self):
        """Guard 1 must fire on the declared-binding leg and on an HTTP-excluded
        tool that reaches a privileged op without self-guarding."""
        from tool_surface_capabilities import privileged_exposure_violations

        from tortoise.tool_registry import _ro, _rw
        declared = _probe("tortoise_probe_fs", "_ingest_corpus",
                          annotations=_ro(), http_policy=True)
        assert privileged_exposure_violations([declared], _PROBE_SRC)
        unguarded = _probe("tortoise_probe_unguarded_excluded", "_ingest_corpus",
                           annotations=_rw(), http_policy=False)
        assert privileged_exposure_violations([unguarded], _PROBE_SRC)

    def test_guard2_undeclared_and_nonsdk_branches_fail(self, monkeypatch):
        """Guard 2's 2c (empty sdk_method) and non-SDK-writer branches fail.

        The non-SDK-writer branch is probed through the ledger seam: since #11609
        batch 1 no live MCP row reaches a non-SDK writer helper, and an arm with no
        live subject would otherwise report clean forever.
        """
        import tool_surface_capabilities as tsc
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import _ro
        undeclared = _probe("tortoise_undeclared_empty", "", annotations=_ro(),
                            http_policy=True)
        assert any("empty sdk_method" in v
                   for v in write_classification_violations([undeclared], _PROBE_SRC))
        probe_op = "probe_helper_write"
        monkeypatch.setitem(tsc.NON_SDK_WRITER_OPERATIONS, probe_op,
                            "synthetic handler-reached write (probe)")
        non_sdk = _probe("tortoise_probe_pack_install", probe_op,
                         annotations=_ro(), http_policy=True)
        assert any("non-SDK writer" in v
                   for v in write_classification_violations([non_sdk], _PROBE_SRC))

    def test_read_through_write_is_not_flagged(self):
        """The read-through subtraction: a read-only HTTP tool reaching
        `compute_confidence` is deliberately NOT a violation."""
        from tool_surface_capabilities import write_classification_violations

        from tortoise.tool_registry import _ro
        src = (
            "def _get_org_sdk(): ...\n"
            "def _safe(fn, *a, **k): ...\n"
            "def tortoise_probe_readthrough():\n"
            "    return _safe(_get_org_sdk()._compute_confidence)\n"
        )
        entry = _probe("tortoise_probe_readthrough", "_compute_confidence",
                       annotations=_ro(), http_policy=True)
        assert write_classification_violations([entry], src) == []

    def test_T1_nested_stub_guard_and_wrapper_dispatch_fail(self):
        """A nested stub named like the HTTP check is not a guard; a wrapped
        dynamic lookup (`h = TABLE.get(k) or DEFAULT; h()`) fails closed."""
        from tool_surface_capabilities import (
            binding_resolution_violations,
            handler_self_guards,
            write_classification_violations,
        )

        from tortoise.tool_registry import _ro, _rw
        stub_src = (
            "def _http_excluded_error(): ...\n"
            "def _get_org_sdk(): ...\n"
            "def _safe(fn, *a, **k): ...\n"
            "def tortoise_excl_writer():\n"
            "    def _transport_http_stub():\n"
            "        return False\n"
            "    if _transport_http_stub():\n"
            "        return _http_excluded_error()\n"
            "    return _safe(_get_org_sdk()._create_point, 'x')\n"
        )
        assert not handler_self_guards("tortoise_excl_writer", stub_src)
        excl = _probe("tortoise_excl_writer", "_create_point", annotations=_rw(),
                      http_policy=False)
        assert write_classification_violations([excl], stub_src)

        wrapper_src = (
            "def _get_org_sdk(): ...\n"
            "def _safe(fn, *a, **k): ...\n"
            "def tortoise_merged_read():\n"
            "    h = _TABLE.get('cp') or _get_org_sdk()._update_point\n"
            "    return h()\n"
        )
        merged = _probe("tortoise_merged_read", "_query", annotations=_ro(),
                        http_policy=True)
        assert binding_resolution_violations([merged], wrapper_src)

    def test_synthetic_source_drives_filesystem_and_operator_only(self):
        """Every derivation reflects an injected source, not just real data."""
        from tool_surface_capabilities import (
            sdk_filesystem_methods,
            sdk_operator_only_mutators,
        )
        fs_src = (
            "class TortoiseSDK:\n"
            "    def walker(self, directory):\n"
            "        from pathlib import Path\n"
            "        return list(Path(directory).rglob('*.md'))\n"
        )
        assert "walker" in sdk_filesystem_methods(fs_src)
        op_src = (
            "class TortoiseSDK:\n"
            "    def tenant_write(self):\n"
            "        self._get_registry().query('MERGE (t:Graph {id:$i})')\n"
            "    def control_write(self):\n"
            "        self._get_registry().query('MERGE (t:Team {id:$i})')\n"
        )
        op = sdk_operator_only_mutators(op_src)
        assert "control_write" in op and "tenant_write" not in op

    def test_module_level_cypher_constant_is_a_mutator(self):
        """Cypher held in a module-level constant is still a graph mutation."""
        from tool_surface_capabilities import sdk_graph_mutators
        src = (
            "CREATE_X = 'CREATE (n:Point {id: $id})'\n"
            "class TortoiseSDK:\n"
            "    def create_via_const(self):\n"
            "        return self._graph_query(CREATE_X)\n"
        )
        assert "create_via_const" in sdk_graph_mutators(src)


class TestReadTierCannotHideAnOutOfBoundaryWrite:
    """#9576 (the #4122 defect class): `tortoise_poll_events` is `read` — a
    `readOnlyHint: true` entry a client auto-approves and a `graphs:read` key may
    call — while its handler path runs an interval-gated `DETACH DELETE` of
    expired-or-over-cap `:GraphEvent` rows (`poll_events` -> `_maybe_purge_events` ->
    `event_store.purge_expired`/`purge_overflow`).

    That mutation lives OUTSIDE the `sdk.py` derivation boundary, so
    `sdk_graph_mutators()` cannot see it, `reached_writes` is empty and every
    capability arm reports a clean surface while the read tool deletes rows. THE
    MEASUREMENT (before this family existed):

        handler_operations("tortoise_events_poll").operations == {'poll_events'}
        "poll_events" in sdk_graph_mutators()          -> False
        write_classification_violations(served)        -> []      # clean, and wrong

    The RULING is recorded, not enforced by silence: it stays `read` (see the
    `OVERRIDES:` line at the registry entry and RETENTION_CARVEOUTS), and these
    tests are what make the record load-bearing — a tool on a READING TIER
    (`read | maintenance`) that reaches an out-of-boundary mutation must be
    DECLARED, and the declaration must still describe the code.
    """

    def test_the_purge_is_invisible_to_the_derivation(self):
        """The premise, pinned: the structural derivation cannot see this DELETE.

        If this ever goes GREEN the other way (the purge becomes a derived
        mutation), the carve-out stops being a hole in the analysis and becomes a
        plain `READ_THROUGH_WRITE_METHODS` row — and this test says so rather than
        letting the entry sit there unexamined.
        """
        import tool_surface_capabilities as tsc

        # #11609 lane P7: the LIVE door is the approved target spelling. The
        # retired `tortoise_events_poll` is a forwarder with no SDK call in its own
        # body, so the reach signal must be read off the body that HAS the purge.
        assert tsc.handler_operations("tortoise_poll_events").operations \
            == frozenset({"poll_events"})
        assert "poll_events" not in tsc.sdk_graph_mutators()
        assert "poll_events" in tsc.OUT_OF_BOUNDARY_MUTATORS

    def test_the_declared_carveout_is_the_only_one(self):
        import tool_surface_capabilities as tsc

        declared = set(tsc.RETENTION_CARVEOUTS)
        # #11609 lane P7: the carve-out follows the live door to the approved target
        # spelling, and its RETIRED declaration is still served (#3883) — so the
        # ledger names both, one per served name, and nothing else.
        assert declared == {"tortoise_poll_events", "tortoise_events_poll"}, \
            sorted(declared)
        # and the real registry is clean under the new arm
        assert tsc.write_classification_violations(tsc.served_registry()) == []
        assert tsc.declared_set_violations(tsc.served_registry()) == []

    def test_an_undeclared_read_tool_reaching_one_fails(self, monkeypatch):
        """Mutation 1: an undeclared tool on a READING TIER reaching an
        out-of-boundary mutation is caught — the arm is not vacuous just because the
        one real carve-out is declared."""
        import tool_surface_capabilities as tsc

        # Pretend the accessor the paged read reaches were an out-of-boundary
        # mutator: it is NOT declared, so it must fire. #10602 moved the tool off
        # `sdk.query` (no LIMIT in its Cypher) onto `paginated_query`, which is the
        # accessor it actually reaches — probing `query` would test a binding that no
        # longer exists and pass vacuously.
        # ⛔ #11609 lane P12: the tool that reaches it is now the SERVED alias
        # `tortoise_paginated_query` (the door that used to reach it is archived), so the
        # probe asserts on THAT name. The arm's property is unchanged — an undeclared
        # reading-tier tool reaching an out-of-boundary mutation is reported.
        monkeypatch.setitem(
            tsc.OUT_OF_BOUNDARY_MUTATORS, "_paginated_query",
            "probe: pretend a mutation lives outside sdk.py")
        violations = tsc.write_classification_violations(tsc.served_registry())
        assert any("out-of-boundary mutation" in v and "tortoise_paginated_query" in v
                   for v in violations), violations
        # …and a WRITE-classified tool is not what this arm is for: a writer is
        # already refused a `graphs:read` key and has no read hint to misuse. The
        # op is chosen to be one a WRITER-ANNOTATED tool really reaches, so this
        # half can fail — probing a read-only op and asserting a writer is absent
        # would be vacuous (review P2: it was, on the first cut).
        monkeypatch.setitem(
            tsc.OUT_OF_BOUNDARY_MUTATORS, "_create_point",
            "probe: pretend a mutation lives outside sdk.py")
        violations = tsc.write_classification_violations(tsc.served_registry())
        assert not any("out-of-boundary mutation" in v
                       and "tortoise_create_point" in v for v in violations), (
            "a writer-annotated tool was reported by the reading-tier arm — the arm "
            "must be keyed on the reading TIERS (read | maintenance), not on "
            "reaching an operation")
        # probe premise: the tool the arm must ignore really is a WRITING tier
        create = next(e for e in tsc.served_registry()
                      if e.name == "tortoise_create_point")
        assert create.risk not in ("read", "maintenance")

    def test_a_maintenance_tier_purger_is_still_caught(self, monkeypatch):
        """#4122 makes `maintenance` a REAL third state: it derives
        `readOnlyHint: false` (it refreshes stored state on purpose) while staying
        callable by a `graphs:read` key. So an arm keyed on the HINT misses it, and
        the arm must key on the TIER — `read | maintenance` is exactly the set of
        tiers a read-only key can reach, and it is what the arm now uses.

        (Round 3 found the same hole as a hint-UNSET entry, which was reachable
        before #4122 landed: `ToolAnnotations()` defaults `readOnlyHint` to None. On
        the risk model the hint cannot be unset, and `maintenance` is the state that
        plays that role — this test pins the arm against it.)"""
        import dataclasses

        import tool_surface_capabilities as tsc

        # #10602: the paged read now reaches `paginated_query`, not `query` — the
        # probe must name the accessor the handler ACTUALLY reaches, or the arm
        # looks vacuous while the binding it was written for is gone.
        monkeypatch.setitem(tsc.OUT_OF_BOUNDARY_MUTATORS, "_paginated_query",
                            "probe: pretend a mutation lives outside sdk.py")
        # A REAL entry (so the handler resolution is real) moved to the
        # `maintenance` tier — exactly the re-tiering a lane might attempt.
        real = next(e for e in tsc.served_registry()
                    if e.name == "tortoise_paginated_query")
        maint = dataclasses.replace(real, risk="maintenance")
        # the premise: the hint does NOT say read, and the permission says read
        assert maint.annotations.read_only_hint is False
        assert maint.writes is False
        violations = tsc.write_classification_violations([maint])
        assert any("out-of-boundary mutation" in v
                   and "tortoise_paginated_query" in v for v in violations), violations
        # …and with the carve-out declared, the same entry is clean.
        monkeypatch.setitem(tsc.RETENTION_CARVEOUTS, "tortoise_paginated_query",
                            "probe: declared")
        assert not any("out-of-boundary" in v for v in
                       tsc.write_classification_violations([maint])), (
            "a declared carve-out must silence the arm")

    def test_a_maintenance_retier_keeps_the_ledger_satisfiable(self):
        """The LEDGER must have a green state for every reading tier (review round
        7): the retention arm demands a declaration for `read | maintenance`, so the
        liveness arm must not ALSO refuse one on `maintenance` — otherwise the two
        messages prescribe each other ("delete the carve-out" → "declare it") and the
        next lane concludes the guard is broken.

        What refuses a silent re-tier is the RULING pin, not the ledger: see
        `test_the_read_classification_this_issue_asked_about` below, which reds on
        `maintenance` and names #9576/#4122.
        """
        import dataclasses

        import tool_surface_capabilities as tsc

        maint = [dataclasses.replace(e, risk="maintenance")
                 if e.name == "tortoise_poll_events" else e
                 for e in tsc.served_registry()]
        assert tsc.declared_set_violations(maint) == [], (
            "the liveness arm refused the carve-out on a READING tier — the two "
            "arms are then unsatisfiable together")
        assert tsc.write_classification_violations(maint) == [], (
            "the retention arm demands a declaration the liveness arm refuses")

    def test_the_carveout_is_stale_when_the_reach_signal_disappears(self, monkeypatch):
        """Mutation 3 (arm non-vacuity): the LIVENESS arm fires when the reach
        signal it reads disappears.

        Scope, stated so the label is not over-claimed (review P2): this stubs
        `handler_operations`, so it proves the ARM, not the code. Deleting
        `self._maybe_purge_events(proj)` from `poll_events` would NOT move this
        signal — `handler_operations` derives from the MCP handler's SDK-handle
        references, so it would still report `{'poll_events'}`. The code-level pin
        is `test_poll_events_really_runs_the_retention_delete` (runtime) plus
        `test_the_poll_body_still_calls_the_purge` (source) below; this one keeps
        the liveness arm from being dead.
        """
        import tool_surface_capabilities as tsc

        real = tsc.handler_operations
        monkeypatch.setattr(
            tsc, "handler_operations",
            lambda name, source=None: type(
                "H", (), {"operations": frozenset(), "unresolved": ()})()
            if name == "tortoise_poll_events" else real(name, source))
        assert any("no longer reaches" in v
                   for v in tsc.declared_set_violations(tsc.served_registry()))

    def test_the_poll_body_still_calls_the_purge(self):
        """The CODE half of the record, read from the source: `TortoiseSDK.
        poll_events` must still call `_maybe_purge_events`.

        The reach signal the liveness arm reads cannot see this (it stops at the
        MCP handler), and the runtime test proves the behaviour end to end — this
        is the cheap tripwire for the one edit that would quietly drop the purge
        while every other test stayed green (it is `try`-wrapped, so a silent
        removal costs nothing at runtime).
        """
        import ast
        import inspect
        import textwrap

        from tortoise.sdk import TortoiseSDK

        # ONE HOP IS FOLLOWED, not just the direct call (review round 2): moving
        # the purge behind a `self._purge_if_due()` helper is a legitimate refactor
        # and must not be reported as "the deletion no longer happens" while the
        # runtime test says it still does. Anything deeper than one hop stops being
        # a readable pin, so it fails closed with the message below.
        cls = ast.parse(textwrap.dedent(inspect.getsource(TortoiseSDK)))
        methods = {n.name: n for n in ast.walk(cls)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

        def _self_calls(node) -> set[str]:
            return {n.func.attr for n in ast.walk(node)
                    if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "self"}

        reached = _self_calls(methods["poll_events"])
        for name in list(reached):  # the one hop
            if name in methods:
                reached |= _self_calls(methods[name])
        assert "_maybe_purge_events" in reached, (
            "poll_events does not reach the retention purge (directly or via one "
            "self.<helper> hop) — if this was a deeper refactor, update this pin; "
            "otherwise the carve-out and its OVERRIDES line describe a deletion "
            "that does not happen")
        # …and the purge itself still performs the DELETE the record names.
        from tortoise import event_store

        purged = inspect.getsource(event_store.purge_expired)
        assert "DETACH DELETE" in purged
        assert "_refresh_first_seq" in purged, (
            "the carve-out's reason also names the :GraphEventMeta watermark SET")

    def test_a_filtered_subset_does_not_report_the_carveout_as_dead(self, monkeypatch):
        """The subset-skip branch, pinned (review round 4): `declared_set_violations`
        is handed filtered sets by other tests (`served set minus one tool`), so an
        absent carve-out target there is a filtered call, NOT a dead declaration.
        Both directions matter — a genuinely removed target must still red."""
        import tool_surface_capabilities as tsc

        subset = [e for e in tsc.served_registry()
                  if e.name != "tortoise_events_poll"]
        assert tsc.declared_set_violations(subset) == []

        # …but if the tool is really gone from the SERVED set, the record is dead.
        monkeypatch.setattr(tsc, "served_registry", lambda: subset)
        violations = tsc.declared_set_violations(subset)
        assert any("names no served tool" in v and "tortoise_events_poll" in v
                   for v in violations), violations

    def test_the_carveout_is_stale_when_the_entry_becomes_a_writer(self):
        """Mutation 3 (declaration moves): if `tortoise_events_poll` is ever
        re-tiered to a WRITING tier, the carve-out becomes an excuse for a WRITE
        tool's deletion — it must be deleted deliberately at the same time, and this
        arm is what refuses to let the two drift apart (#9576's "do not silently
        reclassify", read in the other direction).

        A move to `maintenance` is NOT this case: it keeps the deletion declared
        (see `test_a_maintenance_retier_keeps_the_ledger_satisfiable`) and is refused
        by the ruling pin instead."""
        import dataclasses

        import tool_surface_capabilities as tsc

        # `risk` is the axis (#4122): replacing it re-derives the hints, so this is
        # the one edit a re-tiering lane would actually make.
        flipped = [dataclasses.replace(e, risk="write")
                   if e.name == "tortoise_events_poll" else e
                   for e in tsc.served_registry()]
        assert any("now a WRITING tier" in v
                   for v in tsc.declared_set_violations(flipped))

    def test_the_read_classification_this_issue_asked_about(self):
        """The RULING, pinned: the poll keeps `readOnlyHint: true`, needs only
        `graphs:read`, and is not a declared writer.

        Re-tiering it is a surface decision (#4122 / #9576) — not something a
        later lane gets to do as tidying — so the three facts that make it a read
        are asserted here, and a `graphs:read`-only key is proven to be admitted.
        """
        from tool_surface_capabilities import served_registry

        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import WRITE_TOOL_NAMES, _enforce_mcp_tool_scope

        entry = next(e for e in served_registry() if e.name == "tortoise_events_poll")
        assert entry.annotations is not None
        assert entry.annotations.read_only_hint is True, (
            "tortoise_events_poll must keep the read hint (#9576 ruling) — a "
            "confirmation prompt per poll is the cost of dropping it")
        assert entry.writes is False
        assert entry.name not in WRITE_TOOL_NAMES

        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            _enforce_mcp_tool_scope("tortoise_events_poll")  # must NOT raise
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_poll_events_really_runs_the_retention_delete(self, monkeypatch):
        """The behaviour the record is ABOUT, proven at runtime (not inferred from
        a docstring): `poll_events` reaches the interval-gated purge on the normal
        read path, so the carve-out covers a real DELETE.

        Same gate-opening technique as
        `test_event_retention_interval_rejects_nonpositive_in_sdk` (#3416): the
        monotonic clock is simulated and the gate is seeded monotonic-relative, so
        this is deterministic on a fresh CI runner.
        """
        import time

        import tortoise.event_store as es
        from tortoise.monitoring import event_retention_interval
        from tortoise.sdk import TortoiseSDK

        uptime = 300.0
        monkeypatch.setattr(time, "monotonic", lambda: uptime)
        purges: list[str] = []
        monkeypatch.setattr(es, "purge_expired",
                            lambda *a, **k: purges.append("expired"))
        monkeypatch.setattr(es, "purge_overflow",
                            lambda *a, **k: purges.append("overflow"))
        monkeypatch.setattr(es, "degraded", lambda proj: None)
        monkeypatch.setattr(es, "read_after", lambda *a, **k: [])
        monkeypatch.setattr(TortoiseSDK, "_get_proj", lambda self: object())
        interval = event_retention_interval()
        monkeypatch.setattr(TortoiseSDK, "_EVENT_PURGE_LAST", uptime - interval - 1.0)

        # A bare instance (no __init__: this test needs the METHOD, not a store)
        # so the patched `_get_proj` resolves on the class as a bound method.
        sdk = TortoiseSDK.__new__(TortoiseSDK)
        out = sdk.poll_events()
        assert set(purges) == {"expired", "overflow"}, (
            "the poll's read path did not reach the retention DELETE — the "
            "carve-out and its OVERRIDES line would then be covering nothing")
        # …and the call is still a POLL: the reply shape is the read contract.
        assert set(out) >= {"events", "next_cursor"}


class TestToolIdentity:
    """#4170: the write permission lives on the entry, on a stable `id`.

    The parallel name list `WRITE_TOOL_NAMES` is now DERIVED from the entries,
    so a rename or a merge cannot leave the permission behind. These are
    tripwires, not an analyser.
    """

    def test_ids_are_non_empty_and_unique(self):
        """Every entry carries an immutable, unique id (the rename-free key)."""
        import dataclasses

        from tortoise.tool_registry import TOOL_REGISTRY
        ids = [t.id for t in TOOL_REGISTRY]
        assert all(ids), f"entry with empty id: {[t.name for t in TOOL_REGISTRY if not t.id]}"
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        assert not dupes, f"duplicate ids: {dupes}"
        # the permission and the id are FIELDS on the entry: a rename keeps both
        writer = next(t for t in TOOL_REGISTRY if t.writes)
        renamed = dataclasses.replace(writer, name="tortoise_renamed_probe")
        assert renamed.writes is True and renamed.id == writer.id

    def test_write_names_are_derived_from_the_entries(self):
        """WRITE_TOOL_NAMES is the derivation, not a parallel list.

        Derived over the SERVED set (#3883), exactly like `get_write_tool_names`:
        a retired name still answers, so a write under a retired name must still
        count as a write. Since #4474 two retired shims are writers, so the
        served census (47) differs from the live census (45) — the served-set
        derivation is what keeps a retired writer from being recorded as a
        read."""
        from tortoise.mcp_server import WRITE_TOOL_NAMES
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
        derived = frozenset(
            t.name for t in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY) if t.writes
        )
        assert derived == WRITE_TOOL_NAMES
        # The write census is HARD-CODED, not derived from the registry: an
        # assertion whose expected value comes from the thing under test is not
        # an assertion. #4474 moved it 42 -> 47. The issue predicted 45 because
        # it counted the LIVE surface only; `get_write_tool_names` covers the
        # SERVED set (#3883), and two of the five names #4474 flipped
        # (`tortoise_ingest_corpus`, `tortoise_index_sessions`) are retired
        # shims that still call the original handler, so they are writers too.
        # A change to either number is a permission change and needs the
        # owner's eye, not a test edit. #3540 ruling B added one live writer
        # (`tortoise_manage_sources`) and retired two live writers into it, so
        # LIVE writers move 45 → 44 and retired writer shims move 2 → 4; the
        # SERVED number (get_write_tool_names covers both, #3883) therefore
        # moves 47 → 48 while the ADVERTISED surface falls by one.
        # #4282 Phase 3.2 then removed THREE served writers (81 -> 76 live):
        # `tortoise_onboarding_github_connect` (admin) plus
        # `tortoise_onboarding_seed` / `tortoise_onboarding_demo_create` (write),
        # so SERVED 48 -> 45 and LIVE 44 -> 41.
        # #11609 batch 1 then ARCHIVED two served writers — `tortoise_pack_install`
        # and `tortoise_backfill_v25` — with no destination (owner ruling), so
        # SERVED 45 -> 43 and LIVE 41 -> 39.

        # #11609 lane B (#4282 Phase 2): the WRITE/MUTATE containers add SIX
        # destructive rows and retire FOURTEEN (twelve destructive, two write) into
        # them. get_write_tool_names covers TOOL_REGISTRY **and**
        # RETIRED_TOOL_REGISTRY (a shim still WRITES, #3883), so the SERVED number
        # moves 43 → 49 (43 + 6) while the ADVERTISED (live) number moves 38 → 30
        # (38 − 14 + 6). A change to either is a permission change and needs the
        # owner's eye, not a test edit.
        # #11609 lane C (SOURCES/MINE/SESSION), composed onto the tree lane B is
        # already on: SEVEN advertised writers retire into the containers (they stay
        # SERVED as shims, #3883) and FIVE new writers arrive (the four re-ingesting
        # containers + `register_source`). So SERVED 49 -> 54 and LIVE 31 -> 29
        # (−7 + 5), i.e. 29 live + 25 retired writer shims = 54 served.
        # #11609 Phase 2 (this PR, MERGED): the READ/QUERY family retires NINE doors and
        # exactly ONE of them was a WRITER — `tortoise_get_source_reliability`
        # (`risk="write"`: it refreshes the reliability cache on the Source node). It
        # keeps its #3883 shim, so SERVED stays 54 (28 live + 26 retired writer shims)
        # while LIVE falls 29 -> 28. None of the five NEW containers writes
        # (`check_confidence` / `list_knowledge` / `search_knowledge` are tiered
        # `maintenance`, `explore_connections` / `review_link_candidates` are `read`),
        # so the live move is exactly −1 and the served move is zero.
        # #11609 DOOR RETIREMENT (lane E): FOUR of the seven doors this wave retires are
        # WRITERS — `create_subject`/`create_object`/`create_event`/`create_document`
        # (`risk="write"`, absorbed by `create_entity`) — and the other three are reads
        # (`get_session`, `list_batch`, `find_cross_lens_candidates`). They keep their
        # #3883 shims, so SERVED stays 54 (24 live + 30 retired writer shims) while LIVE
        # falls 28 -> 24 with NO container row arriving (the container was already live).
        # #11609 lane P1 then retires TWO MORE writers — `tortoise_create_point` and
        # `tortoise_diary_write` (both `risk="write"`, absorbed by `create_entity`'s
        # point-shaped arms). Both keep their #3883 shims, so the SERVED census does not
        # move at all: 54 (22 live + 32 retired writer shims) while LIVE falls 24 -> 22.
        # #11609 lane P6 then retired FOUR more writers in two units: the `rest_spec` pair
        # (`issue_insight`, `session_context`) are READS and move no writer count, but the
        # DELETE pair (`tortoise_delete_point` / `tortoise_delete_entity`, both
        # `risk="destructive"`) does — both keep their #3883 shims, so SERVED stays 54
        # (20 live + 34 retired writer shims) while LIVE falls 22 -> 20.
        # #11609 lane P7 registered TWO writers by the approved target names —
        # `tortoise_link_entities` (absorbing two write doors, which keep their shims)
        # and `tortoise_delete_knowledge` (the kept delete entry under the target
        # spelling, beside the retired `tortoise_delete` shim) — so the SERVED census
        # rises 54 -> 56 while LIVE falls 20 -> 19: the two write doors that retired
        # (`create_edge`, `create_operator`) and `tortoise_delete` left the advertised
        # surface, and the two arrivals are one net new writer on each side. No
        # capability was added — every one of the four was already reachable through
        # the doors and the SDK.
        # ⛔ #14919: the SERVED census 55 -> 54 and the LIVE write half 18 -> 17 —
        # `tortoise_ingest` is ARCHIVED, so it leaves BOTH: an archive has no forwarding
        # pointer, so unlike a retirement it does not swap a live writer for a shim.
        # #15195 (2026-12-07, PR #15519): SERVED 54 -> 55 and LIVE 17 -> 18 —
        # `tortoise_choices` is a LIVE writer that arrives with no shim, so BOTH
        # halves move by one (a retirement swaps a live writer for a shim and moves
        # only LIVE). The capability is new: membership had no writer the fold could
        # see before it (§8.0 of the design).
        # #15761 Option A: SERVED 55 -> 56, LIVE stays 18 — `tortoise_ingest_knowledge`
        # replaces `tortoise_mine_knowledge_from_session` on the live surface while the
        # retired name stays served as a #3883 shim (+1 retired writer, Net 0 live).
        assert len(WRITE_TOOL_NAMES) == 56, f"write census moved: {len(WRITE_TOOL_NAMES)}"
        live = frozenset(t.name for t in TOOL_REGISTRY if t.writes)
        assert len(live) == 18, f"live write census moved: {len(live)}"

    def test_gate_refuses_read_scope_for_every_writer_annotated_entry(self):
        """#4474: a `graphs:read`-only key is REFUSED for EVERY entry that writes.

        The CASE LIST is DERIVED from the entry's permission (`writes`), not
        hand-typed: a future writer is covered the moment it lands. A test over a
        hand-typed list of names would re-create the very defect it exists to
        catch. The five #4474 flipped are pinned by name so the derivation cannot
        silently stop covering them, and the derived count is pinned so the loop
        cannot become vacuous.

        #4122: this used to derive the list from the writer ANNOTATION
        (`readOnlyHint is False`), which conflated two different facts. The
        annotation now has a third state — `risk="maintenance"` tools refresh
        stored state (so no read hint) while remaining callable by a `graphs:read`
        key (so no write permission) — and they must NOT be in this list. Keying
        on `writes` is the stricter statement anyway: it is the value the gate
        actually reads.
        """
        from fastmcp.exceptions import AuthorizationError

        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        served = [*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY]
        writers = sorted(e.name for e in served if e.writes)

        # 56 = the served writer census (19 live + 37 retired shims) at this head,
        # MEASURED from this list rather than subtracted from the previous number:
        # #11609 lane B moved the advertised number and left the served one larger
        # than 43; lane C then retired SEVEN advertised writers into its containers
        # (still served, #3883) and added FIVE writing containers (+5 served, -2 live);
        # lane P7 retired five advertised DOORS — THREE of them writers
        # (`delete`, `create_edge`, `create_operator`; `events_poll` and
        # `list_graphs` are reads) — and registered four targets, TWO of which write
        # (`delete_knowledge`, `link_entities`), so the retiring half added three
        # writer shims (34 -> 37) and the LIVE half fell 20 -> 19 (-3 +2) while the
        # SERVED census rose 54 -> 56. The sibling arm ABOVE
        # (`test_write_names_are_derived_from_the_entries`) states that pair, and this
        # header used to read `54 / 29 live / 25 retired` — refuted by the assert four
        # lines down.
        # Pinned here so the derived loop below can never pass by covering nothing.
        # ⛔ #11609 lane P12: `tortoise_org_create` was ARCHIVED (not retired forward), so
        # it leaves the SERVED census outright — 56 -> 55 (and the LIVE write half 19 -> 18).
        # ⛔ #14919: 55 -> 54, the same archive (`tortoise_ingest`) — it was a WRITER, so
        # its departure leaves the derived case list one shorter; the loop below covers
        # every remaining writer, and this pin is what stops the loop covering nothing.
        # ⛔ #15195 (2026-12-07, PR #15519): 54 -> 55 — `tortoise_choices` is a LIVE
        # writer arriving with no shim, so the derived case list below covers one
        # more writer. The sibling census arm above states the same pair from the
        # other direction.
        # #15761 Option A: 55 -> 56 served writers (live stays 18, +1 retired shim
        # `tortoise_mine_knowledge_from_session` alongside live `tortoise_ingest_knowledge`).
        assert len(writers) == 56, writers
        for name in ("tortoise_index_files", "tortoise_dream",
                     "tortoise_index_sessions", "tortoise_ingest_corpus"):
            assert name in writers, f"#4474 case dropped: {name}"
        # #4122: the read-through pair is NOT write-permissioned — the drift the
        # ruling retires would show up here as an availability loss. (The third,
        # `tortoise_packs_list`, was ARCHIVED in #11609 batch 1; `GET /v1/packs`
        # still serves the read-through.)
        for name in ("tortoise_get_confidence", "tortoise_compute_confidence"):
            assert name not in writers, f"#4122: {name} must keep graphs:read"

        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            for name in writers:
                with pytest.raises(AuthorizationError):
                    _enforce_mcp_tool_scope(name)
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_gate_admits_read_scope_for_a_genuine_read_tool(self):
        """#4474: the refusal above is not an over-correction — a `graphs:read`
        key still succeeds for a tool that declares `writes=False`."""
        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope
        from tortoise.tool_registry import TOOL_REGISTRY

        reads = sorted(
            e.name for e in TOOL_REGISTRY
            if e.annotations is not None and e.annotations.read_only_hint is True
        )
        assert reads, "no read-annotated tool in the live registry"

        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            for name in reads:
                _enforce_mcp_tool_scope(name)  # must NOT raise
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_quota_gated_tools_are_declared_writers(self):
        """Every _quota_gated wrap site's bound tool carries the write permission.

        `writes` is DERIVED from `risk` since #4122, so this asserts the derived
        permission: a quota-gated (data-mutating) tool must be in a writing tier.
        """
        from tool_surface_capabilities import (  # noqa: I001
            quota_gated_wrap_sites, registry_entries_by_method,
        )
        sites = quota_gated_wrap_sites()
        assert sites.sites, "wrap-site scan is vacuous"
        by_method = registry_entries_by_method()
        for method, lineno, _weight in sites.sites:
            for entry in by_method.get(method, []):
                assert entry.writes, (
                    f"{entry.name} bound to _quota_gated({method})@{lineno} "
                    f"but its risk tier ({entry.risk!r}) derives writes=False")

    def test_gate_reads_the_entry_writes_flag(self):
        """The gate's decision IS the entry's derived `writes` permission: a writer
        needs graphs:write, a read tool is satisfied by graphs:read."""
        from fastmcp.exceptions import AuthorizationError

        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope

        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            with pytest.raises(AuthorizationError):
                _enforce_mcp_tool_scope("tortoise_create_point")  # risk="write"
            _enforce_mcp_tool_scope("tortoise_paginated_query")   # risk="read"
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_unknown_tool_is_denied_not_served_as_read(self):
        """An unresolvable name is fail-closed — never served as a read."""
        from fastmcp.exceptions import AuthorizationError

        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope

        scopes_tok = _current_scopes.set(["graphs:read", "graphs:write"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            with pytest.raises(AuthorizationError):
                _enforce_mcp_tool_scope("tortoise_definitely_not_a_tool")
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)
