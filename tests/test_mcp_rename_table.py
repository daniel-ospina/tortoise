"""The MCP rename table must not drift from the maps and code it describes (#4282).

`tools/mcp_rename_table.py` reads every `file:line` straight from the AST and every
count from authored data, so a citation in the generated doc cannot be wrong. What it
CAN still do is go *stale* — someone edits `tool_registry.py`, `tools/bridge_table.py`'s
destination map, or the registry's `RETIRED_USE_INSTEAD` and never regenerates — and
that is the drift the generator's own docstring promises cannot happen. Nothing used
to run `--check`: this test is the matrix's enforcement, and since #4454 the required
`docs` job runs `tools/mcp_rename_table.py --check` on every PR as well.

WHY EVERY EXPECTED VALUE HERE IS A LITERAL OR AN INDEPENDENT WALK
-----------------------------------------------------------------
The sibling 0.1 test was red-green for SEVEN review rounds because an assertion imported
the very constant it was verifying (`from tools.bridge_table import C1_FINDING`, then
`assert rendered == C1_FINDING`): editing the constant moved both sides together, so the
assertion could not fail. The same trap is available here for the redirect map
and for every rendered count. So:

  * the redirects are pinned as LITERALS in this file, never imported from the
    generator — and cross-checked against the live registry module (an oracle that is
    independent of the generator);
  * the registry's tool set and `file:line`s are re-derived here with a second AST walk;
  * every prose count is recomputed from those two independent oracles.

The generator is only ever imported to exercise its BEHAVIOUR (does it exit non-zero on
a disagreement or a truncated citation?), never to supply an expected value.

Registered in `config/ci-surfaces.yml` under both `api` and `core`, mirroring
`test_bridge_table.py`: `api` carries the arm that fires when only the generator is edited
(`tools/mcp_rename_table.py` is named in `SOURCE_PATTERNS["api"]`), `core` is the docs
fallback.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest as _v2_pytest

from tests._docs_drift_step import (
    EXPECTED_DOCS_DRIFT_STEP,
    gate_scope_violations,
)

_v2_pytest.skip(
    "MCP v2 clean break (#17543) retired the pre-v2 flat surface and Phase-0 bridge/rename tables; coverage lives in tests/test_mcp_v2_surface.py and tests/test_13036_capstone_v2.py",
    allow_module_level=True,
)

ROOT = Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "tools" / "mcp_rename_table.py"
DOC = ROOT / "docs" / "product" / "mcp-rename-table.md"
REGISTRY = ROOT / "tortoise" / "tool_registry.py"

# ── LITERAL ORACLES — never imported from the generator under test ───────────
# Read from `tortoise/tool_registry.py::RETIRED_USE_INSTEAD` on `main` after PR
# #4031 merged (e3bb78a14). Main's landed map retires `tortoise_get` and KEEPS
# `tortoise_get_entity` — the reverse of the pre-merge branch copy — because
# retiring the pair the other way is the churn loop the registry's own
# owner-decision comment forbids. If the generator's map drifts from this, the
# doc reds; if the registry drifts from this, the cross-check below reds.
RETIRED_LITERAL: dict[str, str] = {
    "tortoise_get": 'tortoise_get_entity(id, type=...)',
    "tortoise_get_events": 'tortoise_get_entity(None, type="events")',
    "tortoise_get_governance": 'tortoise_get_entity(id, type="governance")',
    "tortoise_get_operator": 'tortoise_get_entity(id, type="operator")',
    "tortoise_get_point": 'tortoise_get_entity(id, type="point")',
    "tortoise_health": 'tortoise_graph_overview(section="health")',
    # #11609 lane C: the three per-kind indexing doors retire into the ONE
    # directory container, each naming the `file_type` that reproduces it. The
    # pointer must land on the LIVE door — a pointer at the retired
    # `tortoise_index_files` is a dead end, and two hops resolve nowhere.
    "tortoise_index_sessions": (
        'tortoise_index_sources_from_directory(directory, file_type="agent_session")'
    ),
    "tortoise_ingest_corpus": (
        'tortoise_index_sources_from_directory(directory, file_type="doc")'
    ),
    "tortoise_index_files": (
        'tortoise_index_sources_from_directory(directory, file_type=..., progress_file=...)'
    ),
    # #11609 lane C: the source-write family retires into the two consolidated
    # source operations — register on the write side, manage_source_trust on the
    # scoring side.
    "tortoise_create_source": 'tortoise_register_source(url, sourceKind, tier=...)',
    "tortoise_assess_source": (
        'tortoise_manage_source_trust(url, score=..., assessor=..., rationale=...)'
    ),
    "tortoise_set_source_tier": 'tortoise_manage_source_trust(url, tier="T0"-"T4")',
    # #11609 lane C: the session/corpus miners retire into the knowledge
    # miners, each naming the `items=`/`conversation=`/`directory=` arm that
    # reproduces it.
    "tortoise_checkpoint": (
        'tortoise_ingest_knowledge(items=..., agent_name=..., threshold=...)'
    ),
    "tortoise_session_capture": (
        'tortoise_ingest_knowledge(conversation=..., harness=..., session_id=..., '
        'machine_id=..., model=...)'
    ),
    "tortoise_mine_conversations": (
        'tortoise_mine_knowledge_from_directory(directory=..., extract_entities=...)'
        ' for a corpus — the single-transcript arm is'
        ' tortoise_ingest_knowledge(conversation=<transcript>, source_id=...)'
    ),
    "tortoise_mine_knowledge_from_session": (
        'tortoise_ingest_knowledge(text=..., conversation=..., items=...)'
    ),
    # #3540 ruling B: the two per-source switches retired into the ONE
    # consolidated source-management operation (net one tool fewer).
    "tortoise_onboarding_github_index":
        'tortoise_manage_sources(action="enable", source="github_issues")'
        ' (no per-repo scope: it indexes every connected repo)',
    "tortoise_onboarding_session_recording":
        'tortoise_manage_sources(action="enable" or "disable", source="agent_sessions")',
    "tortoise_list_pointkinds": 'tortoise_graph_overview(section="pointkinds")',
    "tortoise_list_sources": 'tortoise_graph_overview(section="sources")',
    "tortoise_list_tags": 'tortoise_graph_overview(section="tags")',
    # #4282 — the `graph_overview` container (approved row 6) absorbs these FIVE names
    # here, and `tortoise_overview` itself retires into the container it used to be. Every
    # pointer names the container plus a section it dispatches, so it resolves in ONE hop.
    # (Row 6 names seven: the other two are NOT in this map — `tortoise_check_structure`
    # is absorbed as a SECTION while its door stays live, because it carries the #8482
    # wrap-envelope repair a `-> Any` container cannot, and `issue_insight` is not
    # executed in this batch — its bridge destination is `search_knowledge`.)
    "tortoise_audit": 'tortoise_graph_overview(section="audit", point_kinds=...)',
    "tortoise_dream_health": 'tortoise_graph_overview(section="dream_health")',
    "tortoise_overview": 'tortoise_graph_overview(section=...)',
    "tortoise_summarize_structure": 'tortoise_graph_overview(section="structure")',
    "tortoise_validate_domain": 'tortoise_graph_overview(section="validate_domain", domain=...)',
    # ⛔ #11609 lane P12 ARCHIVED `tortoise_query` (owner ruling 2026-11-12: outside the
    # approved 27 is removed, not forwarded). The pointer had to move with it — a hint
    # naming an archived name resolves in ZERO hops — and it moved onto the container arm
    # that runs the SAME `_paginated_query` accessor, with the discriminator that selects
    # it, so the walk the #11057 F3 note below asks for survives the archive.
    "tortoise_paginated_query":
        'tortoise_search_knowledge(mode="full_text", offset=..., limit=...)',
    # #11057 review F3: the RETIREMENT POINTER is part of the served contract, and the
    # bare tag read is the one this PR bounded at 100 rows with a plain list and no
    # `hasMore`/`total` — pointing a retired caller at it lands them on a truncated answer
    # they cannot distinguish from a complete one. The literal oracle carries the WALK for
    # that reason, not the shortest spelling. ⛔ #11609 lane P12: `mode="tag"` is not a
    # convenience — it is the arm that returns the page (`{results,total,hasMore}`) AND
    # reaches `_query_points_by_tag`, the accessor the tag door ran, so both halves of the
    # walk survive the archive.
    "tortoise_query_points_by_tag":
        'tortoise_search_knowledge(mode="tag", tag=..., offset=..., limit=...)',
    "tortoise_stale": 'tortoise_graph_overview(section="stale", days=..., limit=...)',
    "tortoise_status": 'tortoise_graph_overview(section="status")',
    "tortoise_taxonomy": 'tortoise_graph_overview(section="taxonomy")',
    # #4282 Phase 2 (#11609 / #12915): fourteen WRITE/MUTATE doors retired into SIX
    # approved containers. The oracle below is TYPED on purpose — it is what makes a
    # registry-side edit red — so each container batch has to move it deliberately.
    # 23 + 14 = 37 after #4282 Phase 2's WRITE/MUTATE batch, then 46 after #11609
    # Phase 2's READ/QUERY batch (37 + 9); the container each name points at is
    # one hop, never a chain.
    "tortoise_annotate_operator":
        'tortoise_adjust_relationship(id, bias=..., precision=..., consistency=..., '
        'directness=...)',
    "tortoise_dream": 'tortoise_refresh_confidence(scope="dirty"|"full", ...)',
    "tortoise_file_decision": "tortoise_write_question(options, evidence, choice)",
    "tortoise_file_human_approval":
        "tortoise_record_decision(approver_id, artifact_id, point_ids, decision_content=...)",
    "tortoise_invalidate":
        "tortoise_supersede_knowledge(id, corrected_by_id, transfer_edges=False)",
    "tortoise_mitigate_operator":
        "tortoise_adjust_relationship(id, reason=..., magnitude=..., charge=..., "
        "credibility=...)",
    "tortoise_operator_action":
        'tortoise_adjust_relationship(id, action="mitigate"|"annotate", ...)',
    "tortoise_promote_point": 'tortoise_refresh_confidence(scope="promote", point_id=...)',
    "tortoise_retract_point": "tortoise_update_knowledge(id, invalid_at=...)",
    "tortoise_set_point_baseline":
        'tortoise_refresh_confidence(scope="baseline", point_id=..., alpha=..., beta=...)',
    "tortoise_supersede":
        "tortoise_supersede_knowledge(old_id, new_id, transfer_edges=...)",
    "tortoise_update": "tortoise_update_knowledge(id, props=...)",
    "tortoise_update_entity": "tortoise_update_knowledge(id, props=...)",
    "tortoise_update_point": "tortoise_update_knowledge(id, props=...)",
    # #11609 Phase 2 (PR #12951): the NINE READ/QUERY doors retired into the six
    # READ containers. Same rule as the block above — typed, so a registry-side
    # edit reds. 37 + 9 = 46, which is also `RETIRED_TOOL_REGISTRY`'s size and
    # the row count `docs/product/mcp-rename-table.md` renders.
    "tortoise_belief_timeline": 'tortoise_check_confidence(topic=...)',
    "tortoise_entity_profile": 'tortoise_explore_connections(node_id, hops=...)',
    "tortoise_get_confidence": 'tortoise_check_confidence(claim_id=...)',
    "tortoise_get_source_reliability": 'tortoise_list_knowledge(kind="source_reliability", url=...)',
    "tortoise_list_dedup_candidates": 'tortoise_review_link_candidates(kind="dedup", candidate_type=...)',
    "tortoise_list_topics": 'tortoise_list_knowledge(kind="topic", entity_id=...)',
    "tortoise_provenance": 'tortoise_check_confidence(claim_id, include_provenance=True)',
    "tortoise_review_connections": 'tortoise_review_link_candidates(kind="connections", mode=...)',
    "tortoise_traverse": 'tortoise_explore_connections(node_id, hops=...)',
    # #11609 DOOR-RETIREMENT wave (lane E, #4282 Phase 2): SEVEN doors retired into
    # containers the three Phase 2 waves had already ADVERTISED, so no container row
    # arrives with them and the map grows by exactly the seven retired names —
    # 53 + 7 = 60, which is `RETIRED_TOOL_REGISTRY`'s size and the row count
    # `docs/product/mcp-rename-table.md` renders. Every destination below is a LIVE
    # advertised name (`get_entity`, `review_link_candidates`, `list_knowledge`,
    # `create_entity`), so no pointer here dead-ends.
    "tortoise_get_session": 'tortoise_get_entity(id, type="session")',
    "tortoise_find_cross_lens_candidates": (
        'tortoise_review_link_candidates(kind="cross_lens", limit=..., threshold=...)'
    ),
    "tortoise_list_batch": 'tortoise_list_knowledge(kind="batch", id=...)',
    "tortoise_create_subject": (
        'tortoise_create_entity(type="subject", name=..., props={"subjectKind": ...})'
    ),
    "tortoise_create_object": (
        'tortoise_create_entity(type="object", name=..., props={"objectKind": ...})'
    ),
    "tortoise_create_event": (
        'tortoise_create_entity(type="event", name=..., props={"eventKind": ...})'
    ),
    "tortoise_create_document": (
        'tortoise_create_entity(type="document", name=<title>, '
        'props={"documentKind": ..., ...})'
    ),
    # #11609 lane P1: the two POINT-shaped doors retire into the arms this batch
    # built. `pointKind` is INSIDE props (`tortoise_create_entity(type, name,
    # props=None)` has no such parameter) and it is named rather than implied: an
    # unsent kind DEFAULTS to `statement`, a real kind, so a pointer that dropped
    # it would migrate a `hypothesis` into a `statement` with no error. `name` is
    # the CONTENT on both doors — their second argument — and the parenthetical on
    # the point pointer says the fold still happens, in PROSE: spelling `dedup=`
    # would be a kwarg the container does not accept.
    "tortoise_create_point": (
        'tortoise_create_entity(type="point", name=<content>, '
        'props={"pointKind": ..., ...})  (a repeat folds by content, as this door did)'
    ),
    "tortoise_diary_write": (
        'tortoise_create_entity(type="diary", name=<entry>, '
        'props={"authoredBy": ..., "topic": ..., "wing": ...})'
    ),
    # #11609 P2 — the CONFIDENCE ARMS wave. Two more doors retired forward into
    # `tortoise_check_confidence`, which was already advertised: the container grew a
    # `recompute=` and a `recall=` PARAMETER instead of a row, so no container row
    # arrives and the map grows by exactly the two retired names — 62 + 2 = 64, which
    # is `RETIRED_TOOL_REGISTRY`'s size and the row count the doc renders. Each pointer
    # NAMES the arm: the container's default is a DIFFERENT operation (the stored
    # calibration view), so a pointer without it would look like a successful
    # migration and answer something else.
    "tortoise_compute_confidence": (
        'tortoise_check_confidence(recompute=True, factors=..., evidence=..., anchors=...)'
    ),
    "tortoise_recall": (
        'tortoise_check_confidence(recall=True, query=..., mode="state", '
        'min_confidence=..., limit=...)'
    ),
    # #11609 P6 — TWO units, four more doors, and again NO container row arrives, so the
    # map grows by exactly the retired names: 64 + 2 + 2 = 68, which is
    # `RETIRED_TOOL_REGISTRY`'s size and the row count the doc renders.
    #   · the `rest_spec` pair — `issue_insight` / `session_context` retire into arms
    #     (`search_knowledge(mode="issue_insight")`, `check_confidence(session=True)`) that
    #     their containers already had, once lane P4 had MEASURED that no route is derived
    #     from a registry row;
    #   · the DELETE pair — `delete_point` / `delete_entity` retire into `tortoise_delete`,
    #     the entry the owner's #9660 ruling KEEPS and widens. Its pointer NAMES the
    #     preview/confirm protocol because that entry's DEFAULT is a preview: a pointer at a
    #     bare `tortoise_delete(id)` would leave a migrating caller believing it had deleted
    #     something.
    "tortoise_issue_insight": (
        'tortoise_search_knowledge(title=..., body=..., repo=..., '
        'mode="issue_insight")'
    ),
    "tortoise_session_context": 'tortoise_check_confidence(session=True)',
    # #11609 lane P7: the KEPT delete entry took the approved target's own spelling
    # (`tortoise_delete_knowledge`, row 18), so both absorbed doors re-point ONE hop to it,
    # and `tortoise_delete` itself becomes a forward entry with the same protocol.
    "tortoise_delete_point": (
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)'
    ),
    "tortoise_delete_entity": (
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)'
    ),
    "tortoise_delete": (
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)'
    ),
    # …and the four doors whose recorded reason was "the destination is not live", retired
    # in the SAME change that registered it (`tortoise_link_entities` row 19,
    # `tortoise_poll_events` row 8). The pointers name the arguments their doors took, so a
    # migrating caller keeps the whole call.
    "tortoise_events_poll": 'tortoise_poll_events(after=..., types=..., limit=...)',
    "tortoise_create_edge": (
        'tortoise_link_entities(relation=<predicate>, from_id=..., to_id=...)'
    ),
    "tortoise_create_operator": (
        'tortoise_link_entities(relation=<op_type>, from_id=..., target_ids=..., '
        'direction=..., semantics=...)'
    ),
    "tortoise_list_graphs": 'tortoise_graph_overview(section="graphs")',
    # #11609 lane P11 — the nine envelope doors retired forward once the containers
    # carried the list envelope at the handler (`_row_section_envelope`). The pointers
    # name the container's discriminator, and the container's OWN renamed arguments
    # (`agent_name` -> `agent` / `last_n` -> `limit`, `kind_filter` -> `kind`,
    # `point_id` -> `node_id`), so a migrating caller keeps the whole call.
    "tortoise_search": (
        'tortoise_search_knowledge(query=..., kind=..., limit=..., entity_type=..., '
        'order_by=..., min_confidence=..., threshold=..., relationship_filter=..., '
        'traversal_path=...)'
    ),
    "tortoise_search_sessions": (
        'tortoise_search_knowledge(mode="sessions", query=..., agent=..., topics=..., '
        'after=..., before=..., limit=..., offset=...)'
    ),
    "tortoise_suggest_entry_points": (
        'tortoise_search_knowledge(mode="entry_points", query=..., limit=..., kind=...)'
    ),
    "tortoise_list_batches": 'tortoise_list_knowledge(kind="batch", limit=...)',
    "tortoise_list_namespaces": 'tortoise_list_knowledge(kind="namespace")',
    "tortoise_diary_read": (
        # ⛔ `limit=10` is the DOOR's `last_n` default, named as a VALUE because the
        # container's own default is 20 — a pointer that only renamed the argument
        # would silently double a migrating caller's read (#14645 review P2).
        'tortoise_list_knowledge(kind="diary", agent=..., limit=10, wing=...)'
    ),
    "tortoise_expand_relationships": (
        'tortoise_explore_connections(node_id, include_content=True, hops=...)'
    ),
    "tortoise_check_structure": 'tortoise_graph_overview(section="structure_check")',
    "tortoise_calibrate_summary": 'tortoise_check_confidence(calibrate=True)',
}

# The names whose 0.1 destination differs from the destination of their redirect.
# Recomputed against main's map this is EMPTY — the six disagreements the artifact
# was originally built around were an artefact of the pinned pre-merge copy, and
# #4031 changed `bridge_table.DESTINATION` for exactly those six names. The empty
# set is pinned rather than merely recomputed: a recomputation that inverted would
# otherwise agree with itself.
DISAGREEMENTS_LITERAL: set[str] = set()

# Provenance is ONE fact, pinned as literals: PR #4031 merged as `e3bb78a14`. The
# rendered PR number and SHA must come from the generator's single source, so a
# second typed copy cannot drift with the suite green.
PR_NUMBER_LITERAL = 4031
PR_MERGE_SHA_LITERAL = "e3bb78a14"
# `e3bb78a14` is committed at 2026-09-21 12:06:35 -0500. Pinned as a LITERAL
# because nothing used to read the rendered date: it could be typed as any value
# and the suite stayed green (independent review, P2-1).
PR_MERGED_DATE_LITERAL = "2026-09-21"

# The region each citation NAMES — a (source document, anchor line) pair, pinned
# as LITERALS. The generator derives the rendered quote from these, so a mutation
# of either moves the document away from what `_derived_paragraph` finds here and
# reds `test_rendered_citations_are_the_full_derived_region`.
REGION_LITERAL: dict[str, tuple[str, str]] = {
    "retired_behaviour": (
        "tortoise/tool_registry.py",
        "A name in this mapping is RETIRED: it is not in TOOL_REGISTRY, so it is not",
    ),
    "owner_decision": (
        "tortoise/tool_registry.py",
        "⚠ This direction is an OWNER DECISION, not an implementation preference:",
    ),
}

# The last line of each derived region is the clause a tail-truncation drops.
# Pinned as LITERALS: a tail-drop lands on a line boundary, which the old
# right-edge-only rule accepted, so only an explicit tail pin can see it.
CITATION_TAIL_LITERAL: dict[str, str] = {
    "retired_behaviour": "and tells us who still calls it.",
    "owner_decision":
        "loop — which is why the pointers below name `tortoise_get_entity`.",
}

NO_REPLACEMENT = "**no replacement**"
RETIRE_WARN = "warning shim"
RETIRE_ABSENT = "absent"


def _registry_names() -> dict[str, int]:
    """`ToolDefinition(name=…)` → its call line, from an AST walk of the registry.

    Derived here rather than from `tools.bridge_table._registry_rows` (the
    generator's own source for the same fact), so the citation column is
    compared against an independent oracle instead of a second reading of the
    generator.
    """
    tree = ast.parse(REGISTRY.read_text(encoding="utf-8"))
    out: dict[str, int] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "ToolDefinition":
            continue
        for kw in node.keywords:
            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                out[kw.value.value] = node.lineno
    assert out, "no `ToolDefinition(name=…)` calls found in tool_registry.py"
    return out


def _destination_map() -> dict[str, str]:
    """The authored Phase 0.1 destination map — the table's INPUT, not its output.

    This is data in `tools/bridge_table.py` (reviewed by a human), so importing
    it is comparing the rendered doc against its source, exactly as the sibling
    suite does. It is NOT the generator's render.
    """
    sys.path.insert(0, str(ROOT))
    from tools.bridge_table import DESTINATION

    assert DESTINATION, "the 0.1 destination map is empty"
    return dict(DESTINATION)


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _parse_part_a() -> dict[str, dict]:
    doc = _doc()
    part = doc.split("## Part A")[1].split("### Destination counts")[0]
    rows: dict[str, dict] = {}
    for line in part.splitlines():
        m = re.match(
            r"^\| (\d+) \| `([a-z_][a-z0-9_]*)` \| `tool_registry\.py:(\d+)` \| "
            r"(.+?) \| `([A-Za-z_:]+)` \| (warning shim|absent) \|$",
            line,
        )
        if m:
            idx, name, lineno, instead, dest, retirement = m.groups()
            rows[name] = {
                "idx": int(idx),
                "lineno": int(lineno),
                # The rendered cell escapes a literal `|` (GFM ends a cell there),
                # so the DOC carries `\|` where the registry carries `|`. Undo the
                # escape here: this parser's output is compared to the registry
                # map, which is never escaped.
                "instead": instead.strip().replace("\\|", "|"),
                "destination": dest,
                "retirement": retirement,
            }
    return rows


def _parse_part_b() -> dict[str, dict]:
    doc = _doc()
    part = doc.split("## Part B")[1].split("### B1")[0]
    rows: dict[str, dict] = {}
    for line in part.splitlines():
        m = re.match(
            r"^\| `([a-z_][a-z0-9_]*)` \| `([A-Za-z_:]+)` \| `(.+?)` \| "
            r"(`[A-Za-z_:]+`|—) \| (\*\*DISAGREE\*\*|AGREE) \|$",
            line,
        )
        if m:
            _, d_old, redirect, d_new, verdict = m.groups()
            rows[m.group(1)] = {
                "destination": d_old,
                # Same undo as Part A: the doc escapes a literal `|` for GFM.
                "redirect": redirect.replace("\\|", "|"),
                "redirect_destination": d_new,
                "verdict": verdict,
            }
    return rows


# ── Part A: coverage, citations, and every free-standing column ──────────────

def test_retired_literal_matches_the_live_registry() -> None:
    """The typed literals above must equal the registry's live map.

    One side is typed (so a registry edit reds), one is live (so the generator
    cannot hide behind a private copy), and the assertion is on equality — not
    on a substring, which a prefix would satisfy.
    """
    from tortoise.tool_registry import RETIRED_USE_INSTEAD

    assert dict(RETIRED_USE_INSTEAD) == RETIRED_LITERAL, (
        "the registry's RETIRED_USE_INSTEAD no longer equals the pinned literals:\n"
        f"  only in registry: {sorted(set(RETIRED_USE_INSTEAD) - set(RETIRED_LITERAL))}\n"
        f"  only in literals: {sorted(set(RETIRED_LITERAL) - set(RETIRED_USE_INSTEAD))}"
    )


def test_part_a_covers_exactly_the_registry() -> None:
    """One row per served registry tool, numbered 1..N, citing the tool's real line."""
    truth = _registry_names()
    rows = _parse_part_a()
    assert rows, "Part A rendered no parseable rows — did its column shape change?"
    assert set(rows) == set(truth), (
        "Part A does not render exactly the registry tools.\n"
        f"  only in doc ({len(set(rows) - set(truth))}): {sorted(set(rows) - set(truth))}\n"
        f"  only in registry ({len(set(truth) - set(rows))}): {sorted(set(truth) - set(rows))}"
    )
    assert len(rows) == len(truth)
    idx = [r["idx"] for r in rows.values()]
    assert sorted(idx) == list(range(1, len(rows) + 1)), (
        f"Part A's `#` column is not 1..{len(rows)}: got {sorted(idx)[:5]}…{sorted(idx)[-3:]}"
    )
    wrong = [
        f"{name}: cited tool_registry.py:{rows[name]['lineno']}, defined at :{truth[name]}"
        for name in rows
        if rows[name]["lineno"] != truth[name]
    ]
    assert not wrong, (
        "Part A cites the wrong line for these tools; every citation is supposed to "
        "be read from the AST at build time:\n  " + "\n  ".join(wrong[:10])
    )


def test_part_a_call_instead_and_retirement_are_the_live_map() -> None:
    """The `Call instead today` and `Retirement` columns come from the live map.

    Both are computed from ONE registry dict, so a mutation of the map moves both
    columns together — and neither is read by any other test. The literal oracle
    below is what stops that mutation being free.
    """
    rows = _parse_part_a()
    assert rows, "Part A rendered no parseable rows"

    for name, row in rows.items():
        if name in RETIRED_LITERAL:
            assert row["instead"] == f"`{RETIRED_LITERAL[name]}`", (
                f"Part A says {name} should call {row['instead']!r} instead; the "
                f"registry map says `{RETIRED_LITERAL[name]}`"
            )
            assert row["retirement"] == RETIRE_WARN, (
                f"Part A says {name} retires as {row['retirement']!r}; it is in the "
                f"registry map, so it must be {RETIRE_WARN!r}"
            )
        else:
            assert row["instead"] == NO_REPLACEMENT, (
                f"Part A says {name} should call {row['instead']!r} instead; it is not in "
                f"the registry map, so it must be {NO_REPLACEMENT!r}"
            )
            assert row["retirement"] == RETIRE_ABSENT, (
                f"Part A says {name} retires as {row['retirement']!r}; it is not in the "
                f"registry map, so it must be {RETIRE_ABSENT!r}"
            )

    # The map's keys must be exactly the registry tools that are redirected: a
    # name in the map with no row, or a row marked `warning shim` while not in
    # the literal map, is a drift the per-row loop above cannot see.
    warned = {n for n, r in rows.items() if r["retirement"] == RETIRE_WARN}
    assert warned == set(RETIRED_LITERAL), (
        f"Part A marks {len(warned)} tools `warning shim`; the registry map has "
        f"{len(RETIRED_LITERAL)} entries.\n"
        f"  extra: {sorted(warned - set(RETIRED_LITERAL))}\n"
        f"  missing: {sorted(set(RETIRED_LITERAL) - warned)}"
    )


def test_part_a_destination_column_is_the_0_1_map() -> None:
    """Every `Destination (target surface)` cell equals the 0.1 map, exactly.

    Without this the whole column is free: overwriting every cell with `REMOVED`
    contradicts the doc's own counts table and headline while every other test
    stays green.
    """
    dest = _destination_map()
    rows = _parse_part_a()
    assert rows, "Part A rendered no parseable rows"
    for name, row in rows.items():
        assert row["destination"] == dest.get(name), (
            f"Part A says {name} → {row['destination']!r}; the 0.1 map says "
            f"{dest.get(name)!r}"
        )


def test_destination_counts_table_and_prose_are_arithmetic() -> None:
    """The counts table, its total cell, and every prose count must all agree."""
    dest = _destination_map()
    truth: dict[str, int] = {}
    for v in dest.values():
        truth[v] = truth.get(v, 0) + 1
    n_tools = len(_registry_names())
    assert sum(truth.values()) == n_tools

    doc = _doc()
    table = dict(re.findall(r"^\| `([A-Za-z_:]+)` \| (\d+) \|$", doc, re.M))
    assert table, "the destination-counts table did not parse — the surface is unguarded"
    assert len(table) == len(truth), (
        f"the counts table has {len(table)} rows; the 0.1 map has {len(truth)} destinations"
    )
    for cell, rendered in table.items():
        assert int(rendered) == truth.get(cell), (
            f"the counts table says {cell} has {rendered} sources; the map says "
            f"{truth.get(cell)}"
        )
    total_cell = re.search(r"^\| \*\*total\*\* \| \*\*(\d+)\*\* \|$", doc, re.M)
    assert total_cell, "the destination-counts table has no `**total**` row"
    assert int(total_cell.group(1)) == n_tools, (
        f"the total cell says {total_cell.group(1)}; the registry has {n_tools} tools"
    )

    # Headline sentence 1: "N served MCP tools, M destinations."
    m = re.search(r"^\*\*(\d+) served MCP tools, (\d+) destinations\.\*\*", doc, re.M)
    assert m, "the `N served MCP tools, M destinations` headline is missing or changed shape"
    assert int(m.group(1)) == n_tools, f"headline says {m.group(1)} tools; there are {n_tools}"
    assert int(m.group(2)) == len(truth), (
        f"headline says {m.group(2)} destinations; the map has {len(truth)}"
    )

    # Sentence 2: the retirement split.
    m2 = re.search(
        r"(\d+) retire \*\*with a warning shim\*\*; the other \*\*(\d+)\*\* are simply absent",
        doc,
    )
    assert m2, "the retirement-split sentence is missing or changed shape"
    assert int(m2.group(1)) == len(RETIRED_LITERAL), (
        f"the doc says {m2.group(1)} retire with a warning shim; the registry map has "
        f"{len(RETIRED_LITERAL)}"
    )
    assert int(m2.group(2)) == n_tools - len(RETIRED_LITERAL), (
        f"the doc says {m2.group(2)} are simply absent; "
        f"{n_tools - len(RETIRED_LITERAL)} are"
    )

    # Sentence 3: the destination-bucket breakdown.
    m3 = re.search(
        r"\*\*(\d+)\*\* absorbed into the \*\*(\d+)\*\* MCP targets, "
        r"\*\*(\d+)\*\* into a builder-only SDK method \(not on the MCP\), "
        r"\*\*(\d+)\*\* tenancy \(SDK/REST only\), \*\*(\d+)\*\* removed\.",
        doc,
    )
    assert m3, "the destination-bucket sentence is missing or changed shape"
    on_mcp, n_targets, sdk_only, tenancy, removed = (int(g) for g in m3.groups())
    assert sdk_only == sum(n for d, n in truth.items() if d.startswith("sdk:"))
    assert tenancy == sum(n for d, n in truth.items() if d.startswith("tenancy:"))
    assert removed == truth.get("REMOVED", 0)
    assert on_mcp == n_tools - sdk_only - tenancy - removed, (
        "the bucket sentence's `absorbed into MCP targets` figure does not match the "
        "other four buckets"
    )
    # #3540 ruling B: the owner approved ONE new target name
    # (`manage_sources`, the consolidated source-management operation), so the
    # approved target surface moved 26 -> 27. It is a target ADDITION with a
    # served-surface REDUCTION — the tool count still fell by one.
    # #15147 S9: the owner approved ONE more (`rank_options`, the read-only
    # decision-scoped ranking), so the target moved 27 -> 28 at THIS PR's head.
    # #15195 (owner-approved 2026-12-07, recorded as the amendment in
    # `docs/product/canonical-mcp-tools.md` and relayed by PR #15519) approved a
    # DIFFERENT door, `choices`, taking main 27 -> 28 independently. ⛔ The merged
    # target is therefore 29, not 28: two separately approved additions, each with
    # its own amendment, stack. Neither amendment is re-derived here, and a target
    # added WITHOUT one still reds this row.
    assert n_targets == 29, (
        f"the bucket sentence says {n_targets} MCP targets; the approved target surface is 29 "
        "(27 at #3540 + `choices` at the #15195 amendment + `rank_options` at the "
        "#15147 S9 approval)"
    )
    assert on_mcp + sdk_only + tenancy + removed == n_tools


# ── Part B: the agreement check ──────────────────────────────────────────────

def test_part_b_rows_are_exactly_the_live_map_and_verdicts_recompute() -> None:
    """Part B covers the registry's redirect names, and each verdict is the comparison."""
    dest = _destination_map()
    rows = _parse_part_b()
    assert rows, "Part B rendered no parseable rows — did its column shape change?"
    assert set(rows) == set(RETIRED_LITERAL), (
        "Part B does not render exactly the registry's redirect map.\n"
        f"  only in doc: {sorted(set(rows) - set(RETIRED_LITERAL))}\n"
        f"  only in map: {sorted(set(RETIRED_LITERAL) - set(rows))}"
    )

    for name, row in rows.items():
        assert row["destination"] == dest[name], (
            f"Part B says {name}'s 0.1 destination is {row['destination']!r}; the map says "
            f"{dest[name]!r}"
        )
        assert row["redirect"] == RETIRED_LITERAL[name], (
            f"Part B says {name} redirects to {row['redirect']!r}; the map says "
            f"{RETIRED_LITERAL[name]!r}"
        )
        target = re.match(r"(tortoise_[a-z0-9_]+)", RETIRED_LITERAL[name]).group(1)
        assert row["redirect_destination"] == f"`{dest[target]}`", (
            f"Part B says {name}'s redirect lands on {row['redirect_destination']!r}; "
            f"{target} maps to `{dest[target]}`"
        )
        assert row["verdict"] == ("AGREE" if dest[name] == dest[target] else "**DISAGREE**"), (
            f"Part B's verdict for {name} is {row['verdict']!r}; "
            f"`{dest[name]}` vs `{dest[target]}` says otherwise"
        )

    # The verdict-tally prose is a count, so assert it against the recomputed set.
    agree = {n for n, r in rows.items() if r["verdict"] == "AGREE"}
    m = re.search(r"\*\*(\d+) of (\d+) agree; (\d+) disagree\.\*\*", _doc())
    assert m, "the agreement-tally sentence is missing or changed shape"
    assert int(m.group(1)) == len(agree)
    assert int(m.group(2)) == len(rows)
    assert int(m.group(3)) == len(rows) - len(agree)


def test_b1_states_plainly_that_there_are_no_disagreements() -> None:
    """B1 is zero findings, and it says so — it is not an absent section.

    The expected set is the LITERAL disagreement set, plus an independent
    recomputation — a generator whose comparison logic inverted would render a
    self-consistent Part B, so the literal is the anchor.
    """
    dest = _destination_map()
    recomputed = {
        name for name, expr in RETIRED_LITERAL.items()
        if dest[name] != dest[re.match(r"(tortoise_[a-z0-9_]+)", expr).group(1)]
    }
    assert recomputed == DISAGREEMENTS_LITERAL, (
        "the #4282 disagreement set changed:\n"
        f"  recomputed: {sorted(recomputed)}\n"
        f"  pinned here: {sorted(DISAGREEMENTS_LITERAL)}"
    )
    assert not DISAGREEMENTS_LITERAL, (
        "the pinned disagreement set is not empty — the artifact is back to shipping a finding"
    )

    b1 = _doc().split("### B1")[1].split("## Reproduce")[0]
    # A findings list that is absent is indistinguishable from one nobody wrote,
    # so B1 must carry an EXPLICIT zero, not empty space.
    assert re.search(r"\*\*None — 0 findings\.\*\*", b1), (
        "B1 no longer states plainly that there are no disagreements"
    )
    # And it must not silently list rows: a disagreement reappearing has to be a
    # rendered finding, not a paragraph.
    listed = set(re.findall(r"^\| `([a-z_][a-z0-9_]*)` \|", b1, re.M))
    assert listed == DISAGREEMENTS_LITERAL, (
        "B1 lists rows while its pinned disagreement set is empty — the section "
        "contradicts its own count:\n"
        f"  listed: {sorted(listed)}"
    )
    assert "tortoise #4475" not in _doc(), (
        "the document still names #4475, whose premise (6 disagreements) is false on main"
    )
    # The Part B intro's map size is rendered from the same dict, but nothing read
    # it: `the same 16 names` could drift to any number with the suite green.
    assert f"the same {len(RETIRED_LITERAL)} names" in _doc(), (
        "the Part B intro no longer states the redirect-map size the table covers"
    )
    # 18 after #3540; 23 after #4282's `graph_overview` batch retired five more names

    # into the container (and `tortoise_overview` itself into its target); 37 after
    # #4282 Phase 2 retired fourteen WRITE/MUTATE doors into six approved containers
    # (23 + 14 = 37 — the same arithmetic `config/surface-manifest.yml` derives as
    # 68 live − 14 + 6 = 60, since every retired name stays SERVED through the shim);
    # 46 after #11609 Phase 2 retired nine READ/QUERY doors (37 + 9 = 46 = the
    # manifest's `counts.retired`, derived there as 68 − 9 + 5 − 14 + 6 = 56 live).
    # The pin moves with each landed batch.
    # 53 after the FOUR container batches: 23 at the base + 14 (lane B's WRITE/MUTATE
    # wave) + 9 (#12951's READ/QUERY wave) + 7 (lane C's SOURCES/MINE/SESSION wave).
    # 60 after the #11609 DOOR-RETIREMENT wave's seven — a wave that arrives with NO
    # container row (its destinations were already advertised), so it contributes only
    # retired names: 53 + 7 = 60.
    # 62 after #11609 lane P1: the two POINT-shaped doors (`create_point`,
    # `diary_write`) retire into `create_entity`'s new `type="point"` / `type="diary"`
    # ARMS — again no container row, because the arms are built on a tool that was
    # already advertised. 60 + 2 = 62.
    # 64 after #11609 P2's CONFIDENCE-ARMS wave, which adds two more the same way, into
    # `tortoise_check_confidence`'s `recompute=`/`recall=` PARAMETERS rather than a row:
    # 62 + 2 = 64.
    # 68 at THIS head: #11609 lane P6 retires FOUR more in two units, and neither arrives
    # with a container row — the `rest_spec` pair into arms `search_knowledge` /
    # `check_confidence` already had, and the DELETE pair into `tortoise_delete`, the entry
    # the owner's #9660 ruling KEEPS and widens. 64 + 2 + 2 = 68, which is exactly
    # `counts.retired` in `config/surface-manifest.yml` at this merge.
    # 68 -> 73 at #11609 lane P7, the wave that registered the four approved target names
    # and retired five doors FORWARD in the same change (`create_edge`, `create_operator`,
    # `events_poll`, `delete`, `list_graphs`): four container rows ARRIVE and five doors
    # join this map, which is the first wave since lane C to do both. 68 + 5 = 73, matching
    # `counts.retired` in `config/surface-manifest.yml` at this head.
    # 73 -> 82 at #11609 lane P11: the NINE envelope doors retire forward once the
    # read/query containers carry the list envelope at the handler
    # (`_row_section_envelope`). No container row arrives, so this map gains nine names
    # and `counts.retired` in `config/surface-manifest.yml` gains the same nine.
    # 82 -> 83 at #15761 Option A: `tortoise_mine_knowledge_from_session` retires forward
    # into `tortoise_ingest_knowledge` (live stays 29, Net 0).
    assert len(RETIRED_LITERAL) == 83, (
        f"the redirect map is {len(RETIRED_LITERAL)} names, not the landed 83"
    )


def test_provenance_states_the_merge_and_that_the_column_is_live() -> None:
    """The document must state #4031 MERGED, and that the column is present behaviour.

    The PR number, SHA and merge date are pinned as LITERALS here, and the
    generator renders them from ONE source, so a second typed copy cannot drift
    with the suite green. EVERY rendered mention is pinned: `re.search` saw only
    the first `PR #NNNN`, so a hand-typed second `#40310` (in the Part B heading,
    say) passed. The dead branch ref must be gone: the map is read live, not
    pinned to a branch that no longer exists.
    """
    doc = _doc()
    # The provenance paragraph, derived from the generator's single source.
    assert f"PR #{PR_NUMBER_LITERAL} MERGED as `{PR_MERGE_SHA_LITERAL}`" in doc, (
        f"the document does not state that PR #{PR_NUMBER_LITERAL} MERGED as "
        f"`{PR_MERGE_SHA_LITERAL}` — the paragraph's provenance is not the merged PR"
    )
    # EXACT, not substring: EVERY rendered PR mention must be the one number. A
    # second hand-typed copy is a claim that can drift.
    mentions = re.findall(r"PR #(\d+)", doc)
    assert mentions, "the document no longer records any `PR #NNNN`"
    assert set(mentions) == {str(PR_NUMBER_LITERAL)}, (
        f"the document names PRs {sorted(set(mentions))!r}; every one of its "
        f"{len(mentions)} mentions must be #{PR_NUMBER_LITERAL}"
    )
    # Every backticked short-SHA token must be the one merge SHA.
    shas = re.findall(r"`([0-9a-f]{7,40})`", doc)
    assert set(shas) == {PR_MERGE_SHA_LITERAL}, (
        f"the document renders SHAs {sorted(set(shas))!r}; every one must be "
        f"`{PR_MERGE_SHA_LITERAL}`"
    )
    # The merge DATE is rendered from one source and pinned here: nothing used to
    # read it, so it could be typed as any value with the suite green (P2-1).
    assert f"({PR_MERGED_DATE_LITERAL})" in doc, (
        f"the merge paragraph does not render the date ({PR_MERGED_DATE_LITERAL})"
    )
    # The column is PRESENT behaviour, not a forecast.
    assert "today's behaviour, not a forecast" in doc, (
        "the document no longer says the `Retirement` column is today's behaviour"
    )
    assert "read live from `tortoise.tool_registry.RETIRED_USE_INSTEAD`" in doc, (
        "the document no longer says the map is read live from the registry"
    )
    # The dead branch must not come back: the pre-merge provenance named a branch
    # that was deleted when #4031 merged, and an unverifiable pin is worse than none.
    assert "3883-retired-name-warning" not in doc, (
        "the document names the pre-merge branch again — the map is read live now"
    )
    # The Reproduce block is what a reader runs; nothing read it, so the script name
    # could be renamed in the generator and the document would instruct a reader to
    # run a file that does not exist.
    for cmd in (
        "uv run python tools/mcp_rename_table.py          # regenerate this file",
        "uv run python tools/mcp_rename_table.py --check  # verify, non-zero exit on drift",
    ):
        assert cmd in doc, f"the Reproduce block no longer contains: {cmd!r}"


# ── The citation guard: a region is DERIVED, not typed ──────────────────────

def _comment_lines_of(path: Path) -> list[str]:
    """`path`'s comment content per line, non-comment lines blanked.

    The test's OWN extractor, independent of `tools/mcp_rename_table.py`.
    """
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*#\s?(.*)$", line)
        out.append(m.group(1) if m else "")
    return out


def _derived_paragraph(doc: str, anchor: str) -> str:
    """Independently derive the blank-line-bounded paragraph containing `anchor`.

    The expected citation region is computed from the SOURCE (with the pinned
    anchor), never read back from the generator under test.
    """
    lines = _comment_lines_of(ROOT / doc)
    hits = [i for i, line in enumerate(lines) if line == anchor]
    assert len(hits) == 1, f"anchor {anchor!r} matched {len(hits)} lines of {doc}"
    i = hits[0]
    start = i
    while start > 0 and lines[start - 1] != "":
        start -= 1
    end = i
    while end + 1 < len(lines) and lines[end + 1] != "":
        end += 1
    return "\n".join(lines[start:end + 1])


def test_maximal_rejects_a_truncation_on_either_edge() -> None:
    """`_maximal` (the secondary tripwire) demands BOTH edges be region boundaries.

    The rule is stated inline here in the generator as its own definition, so
    this test pins that definition rather than a cited prior art.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    text = "alpha beta gamma.\ndelta epsilon\n\nzeta | tail\n\nomega\n"
    assert mrt._maximal("alpha beta gamma.\ndelta epsilon", text) is True
    assert mrt._maximal("omega", text) is True  # bounded by the document edge
    # HEAD truncation: the paragraph's first line dropped. The quote still starts
    # at a LINE boundary — which a left-edge-only check would accept.
    assert mrt._maximal("delta epsilon", text) is False, (
        "a head truncation was accepted — dropping the first line leaves a line "
        "boundary on the left, and the dropped line carries the claim"
    )
    # TAIL truncation: stops mid-paragraph, on a line boundary.
    assert mrt._maximal("alpha beta gamma.", text) is False, (
        "a tail truncation was accepted — the next line continues the claim"
    )
    # A sentence end is not a boundary either: the rest of the line continues the
    # claim, and the next sentence is where a contradiction can begin.
    assert mrt._maximal("one. two", "one. two\n\nthree\n") is True
    assert mrt._maximal("one.", "one. two\n\nthree\n") is False, (
        "a sentence end mid-line was accepted — the rest of the line continues the claim"
    )
    assert mrt._maximal("absent text", text) is True, (
        "absent text must pass here: a missing anchor is reported by its own check"
    )


def test_committed_citations_resolve_and_are_maximal() -> None:
    """Every declared region resolves, exactly once, to a maximal paragraph."""
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    assert mrt.REGIONS, "the generator declares no citation — the guard is unarmed"
    assert mrt._citation_errors() == [], (
        "a committed citation failed to resolve or came out truncated"
    )


def test_rendered_citations_are_the_full_derived_region() -> None:
    """The document renders EVERY line of each independently derived region.

    The expected region is computed by this file's OWN extractor from the source
    and the pinned anchors — never read back from the generator. A region cut on
    EITHER edge (the P1-1 head-truncation) is a mismatch. This is the assertion
    the review's P1-1 mutation reds.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    assert mrt.REGIONS == REGION_LITERAL, (
        "the declared regions changed:\n"
        f"  declared: {sorted(mrt.REGIONS.items())}\n"
        f"  pinned:   {sorted(REGION_LITERAL.items())}"
    )
    doc = _doc()
    for key, (src, anchor) in REGION_LITERAL.items():
        assert (ROOT / src).is_file(), f"{key} names a source that does not exist: {src}"
        region = _derived_paragraph(src, anchor)
        rendered = "\n".join(f"> {line}" for line in region.splitlines())
        assert rendered in doc, (
            f"{key}'s derived region is not rendered in full — the document is "
            f"truncated or the region moved:\n{rendered}"
        )
        # The anchor line is the FIRST clause of the claim; a head-truncation
        # drops exactly it while leaving a valid-looking blockquote.
        assert f"> {anchor}" in doc, f"{key}'s anchor line is not rendered in the document"


def test_declared_citations_reach_their_final_clause_in_the_document() -> None:
    """Each region's LAST clause is rendered, so a tail-truncation reds.

    A truncation that lands on a line boundary is what the old right-edge-only
    rule accepted, so an assertion that read the tail from the generator would
    move with the mutation and see nothing. The tails are LITERALS.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    assert set(mrt.REGIONS) == set(CITATION_TAIL_LITERAL), (
        "the declared citation set changed:\n"
        f"  declared: {sorted(mrt.REGIONS)}\n"
        f"  pinned:   {sorted(CITATION_TAIL_LITERAL)}"
    )
    doc = _doc()
    for key, tail in CITATION_TAIL_LITERAL.items():
        assert mrt._region(*mrt.REGIONS[key]).endswith(tail), (
            f"{key}'s derived region no longer reaches its final clause {tail!r}"
        )
        assert f"> {tail}" in doc, (
            f"{key}'s final clause is not rendered in the document — a truncation "
            "drops exactly this clause"
        )


def test_build_fails_on_a_truncated_region(monkeypatch, capsys) -> None:
    """A region that comes out cut on EITHER edge must FAIL the build.

    A derived region cannot be truncated by construction, so the mutation here is
    a derivation BUG — exactly the tripwire's job: `_region` is replaced with one
    that drops a whole line, head and tail in turn.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    real = mrt._region
    for label, cut in (
        ("head", lambda q: q.splitlines()[1:]),
        ("tail", lambda q: q.splitlines()[:-1]),
    ):
        monkeypatch.setattr(
            mrt, "_region",
            lambda doc, anchor, _cut=cut: "\n".join(_cut(real(doc, anchor))),
        )
        errs = mrt._citation_errors()
        assert any("TRUNCATED CITATION" in e for e in errs), (
            f"a {label} truncation was accepted by the guard: {errs!r}"
        )
    # The guard must be WIRED INTO the build, not merely available: `_validate`
    # has to surface it, or the CI form exits 0 with the defect.
    assert any(
        "TRUNCATED CITATION" in e for e in mrt._validate(mrt._registry_rows())
    ), "the citation guard is not wired into `_validate`"
    monkeypatch.setattr(sys, "argv", ["mcp_rename_table.py", "--check"])
    rc = mrt.main()
    err = capsys.readouterr().err
    assert rc == 1, "the generator exited 0 with a truncated region"
    assert "TRUNCATED CITATION" in err, (
        "the build failed, but not for the truncated region — the check is not wired "
        f"into `_validate` (stderr was {err!r})"
    )


def test_build_fails_when_the_declared_source_does_not_resolve(monkeypatch) -> None:
    """The source half of a region is LOAD-BEARING, not decorative.

    It used to appear only in a drift message, so changing it to any path —
    including one that does not exist — left the suite green (P2-5). It is now the
    file the region is EXTRACTED from, so a missing source, a vanished anchor, and
    an ambiguous anchor all fail the build.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    anchor = REGION_LITERAL["owner_decision"][1]
    monkeypatch.setitem(
        mrt.REGIONS, "owner_decision", ("tortoise/does_not_exist.py", anchor)
    )
    errs = mrt._citation_errors()
    assert any("CITATION SOURCE ERROR" in e and "does_not_exist" in e for e in errs), (
        f"a region in a nonexistent source was accepted: {errs!r}"
    )
    # A source that EXISTS but does not contain the anchor is also a fail.
    monkeypatch.setitem(
        mrt.REGIONS, "owner_decision", ("tortoise/sdk.py", "a line sdk.py does not contain")
    )
    errs = mrt._citation_errors()
    assert any("CITATION SOURCE ERROR" in e and "sdk.py" in e for e in errs), (
        f"an anchor absent from the declared source was accepted: {errs!r}"
    )
    # An anchor that matches more than one line must not silently pick one.
    monkeypatch.setitem(mrt.REGIONS, "owner_decision", ("tortoise/tool_registry.py", ""))
    errs = mrt._citation_errors()
    assert any("CITATION SOURCE ERROR" in e and "exactly" in e for e in errs), (
        f"an ambiguous anchor was accepted: {errs!r}"
    )


# ── The generator's failure paths ────────────────────────────────────────────


def test_generator_exits_nonzero_when_the_map_and_registry_disagree(monkeypatch, capsys) -> None:
    """The generator must FAIL, not paper over, a registry/map disagreement.

    Behavioural: `main()` is driven with `--check` and a phantom registry row,
    so the assertion is on the exit code the CI form produces — not on a
    private helper's return value.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    real = mrt._registry_rows()
    phantom = {
        "name": "tortoise_zzz_phantom", "lineno": 1, "sdk_method": "",
        "resolves": False, "read_only": True,
    }
    monkeypatch.setattr(mrt, "_registry_rows", lambda: [*real, phantom])
    monkeypatch.setattr(sys, "argv", ["mcp_rename_table.py", "--check"])
    assert mrt.main() == 1, "the generator exited 0 with an unmapped registry tool"
    err = capsys.readouterr().err
    assert "tortoise_zzz_phantom" in err, (
        "the failure message does not name the offending tool, so it reads like a bug "
        "rather than a fixable finding"
    )


def test_rendezvous_hint_fires_only_for_the_landed_registry_split() -> None:
    """Names moving TOOL_REGISTRY → RETIRED_TOOL_REGISTRY are the rendezvous.

    A red that reads like a bug gets worked around; a red that reads like a
    rendezvous gets acted on. The predicate is driven by the registry's OWN
    partition (the landed shape), not by hand-built fake rows: a reader that
    walks only the current TOOL_REGISTRY sees exactly the retired set as stale.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

    real = mrt._registry_rows()
    current_names = {t.name for t in TOOL_REGISTRY}
    retired_names = {t.name for t in RETIRED_TOOL_REGISTRY}
    assert current_names and retired_names and not (current_names & retired_names), (
        "the registry's current/retired partition is not the shape this test drives"
    )
    # The LANDED shape a TOOL_REGISTRY-only reader has.
    current_only = [r for r in real if r["name"] in current_names]
    hint = mrt._rendezvous_hint(current_only)
    assert hint, "the landed TOOL_REGISTRY-only shape produced no rendezvous hint"
    assert "#4031" in hint and "RETIRED_TOOL_REGISTRY" in hint, (
        f"the rendezvous hint does not name the PR or the fix: {hint!r}"
    )
    # The real, full rows already include the retired names — no rendezvous.
    assert mrt._rendezvous_hint(real) is None, (
        "the full served registry (current + retired) was mislabelled as a rendezvous"
    )
    # An unrelated stale key must NOT be described as the #4031 rendezvous: a
    # current name dropped from the rows leaves the retired set stale PLUS one
    # more, so the stale set is no longer exactly the retired set.
    # Any CURRENT name works as the stray; it had to move twice — when `tortoise_audit`
    # retired into the container (#4282), and again for #11609 lane P1, which retired
    # `tortoise_create_point` (`current_only` no longer contains it, so filtering it out
    # was a NO-OP and the stray case silently became a restatement of the healthy one).
    # `tortoise_create_entity` is the container both point-shaped doors now answer
    # through, so this stays valid as long as the arm-based retirement does.
    with_stray = [r for r in current_only if r["name"] != "tortoise_create_entity"]
    assert len(with_stray) == len(current_only) - 1, (
        "the stray was not removed, so this case no longer tests a stray at all")
    assert mrt._rendezvous_hint(with_stray) is None, (
        "an unrelated stale map key was mislabelled as the #4031 rendezvous"
    )


def test_rendezvous_predicate_does_not_depend_on_the_map_being_validated(
    monkeypatch,
) -> None:
    """The hint must fire on the registry SPLIT, not on the map's own keys.

    The pre-merge copy of the map named the `get` pair the other way (`tortoise_get`
    kept, `tortoise_get_entity` retired), so a predicate written as
    `stale <= set(RETIRED_USE_INSTEAD)` returns `None` for exactly the landing that
    happened — and the red that should read as *two lanes meeting* reads as a wall.
    Replacing the map with that pre-merge direction must not disarm the hint.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt
    from tortoise.tool_registry import TOOL_REGISTRY

    current_only = [
        r for r in mrt._registry_rows() if r["name"] in {t.name for t in TOOL_REGISTRY}
    ]
    monkeypatch.setattr(
        mrt, "RETIRED_USE_INSTEAD",
        {"tortoise_get_entity": 'tortoise_get(id, type="entity")'},
    )
    assert mrt._rendezvous_hint(current_only), (
        "the rendezvous hint depends on RETIRED_USE_INSTEAD, so the pre-merge map "
        "direction would read as a bug instead of a rendezvous"
    )


def test_validate_rejects_a_bad_redirect(monkeypatch) -> None:
    """A redirect that names no registry tool must fail the build.

    The map is live data, so it is the one input nothing else checks; without
    this a typo'd redirect renders an agreement row comparing a destination to
    `None`.
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    assert mrt._validate(mrt._rows(mrt._registry_rows())) == [], (
        "the live map is not internally clean"
    )
    monkeypatch.setitem(mrt.RETIRED_USE_INSTEAD, "tortoise_get_point", "not_a_tool_call")
    errs = mrt._validate(mrt._rows())
    assert any("tortoise_get_point" in e for e in errs), (
        f"a redirect naming no tool was accepted: {errs!r}"
    )


def test_redirect_target_extracts_the_tool_name() -> None:
    """The redirect parser is the comparison's only oracle, so pin it on the map."""
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    for expr, want in [
        ('tortoise_get_entity(id, type="point")', "tortoise_get_entity"),
        ('tortoise_overview(section="tags")', "tortoise_overview"),
        ("tortoise_index_files(directory)", "tortoise_index_files"),
        ("nothing_here", None),
    ]:
        assert mrt._redirect_target(expr) == want, (
            f"_redirect_target({expr!r}) returned {mrt._redirect_target(expr)!r}, "
            f"expected {want!r}"
        )


# ── Every rendered count and provenance claim has an independent oracle ──────


def test_second_warning_shim_count_is_the_map_size() -> None:
    """The `... so the N `warning shim` names are` figure is recomputed, not free.

    One `warning shim` occurrence was guarded; the retirement paragraph's second
    occurrence was not, so it could be typed as any number with the suite green
    (P2-2).
    """
    m = re.search(r"so the (\d+) `warning shim` names are", _doc())
    assert m, (
        "the retirement paragraph's `... so the N `warning shim` names are` clause "
        "is missing"
    )
    assert int(m.group(1)) == len(RETIRED_LITERAL), (
        f"the retirement paragraph says {m.group(1)} names retire with a warning shim; "
        f"the registry map has {len(RETIRED_LITERAL)}"
    )


def test_b1_names_count_is_the_map_size() -> None:
    """B1's own `... for all N names` figure is recomputed, not free (P2-3)."""
    b1 = _doc().split("### B1")[1].split("## Reproduce")[0]
    m = re.search(r"agree on the target for all (\d+) names\.", b1)
    assert m, "B1's `... for all N names` clause is missing or changed shape"
    assert int(m.group(1)) == len(RETIRED_LITERAL), (
        f"B1 says the redirect agrees for all {m.group(1)} names; the map has "
        f"{len(RETIRED_LITERAL)}"
    )


def test_index_row_summary_matches_the_agreement() -> None:
    """`docs/00_index.md` restates the agreement as a count — it must be true.

    A caller reads the index row INSTEAD of the artifact, so a stale
    `(N of N agree, M findings)` there is a false summary (P2-4). The expected
    values come from the pinned literals, not from the row.
    """
    index = (ROOT / "docs" / "00_index.md").read_text(encoding="utf-8")
    rows = [ln for ln in index.splitlines() if "docs/product/mcp-rename-table.md" in ln]
    assert len(rows) == 1, "docs/00_index.md must carry exactly one MCP rename-table row"
    m = re.search(r"\((\d+) of (\d+) agree, (\d+) findings\)", rows[0])
    assert m, "the index row no longer states `(N of N agree, M findings)`"
    agree, total, findings = (int(g) for g in m.groups())
    assert (agree, total) == (len(RETIRED_LITERAL), len(RETIRED_LITERAL)), (
        f"the index row says {agree} of {total} agree; the map has {len(RETIRED_LITERAL)}"
    )
    assert findings == len(DISAGREEMENTS_LITERAL), (
        f"the index row says {findings} findings; the pinned set has "
        f"{len(DISAGREEMENTS_LITERAL)}"
    )


def test_generator_names_only_existing_source_paths() -> None:
    """Every source path the generator's prose names must resolve on this branch.

    The rule's provenance used to cite `tools/sdk_rename_table.py::_maximal` —
    a file that is neither on this branch nor on `main` — and
    `tools/bridge_table.py`, which carries no `_maximal` (P2-6). A provenance
    claim a reader of this branch cannot resolve is the defect class this
    artifact exists to remove.
    """
    src = GENERATOR.read_text(encoding="utf-8")
    named = set(re.findall(r"(?:tools|tortoise)/[a-z0-9_/]+\.py", src))
    assert named, "the generator names no source path — did its prose change shape?"
    missing = sorted(p for p in named if not (ROOT / p).is_file())
    assert not missing, (
        f"the generator cites source paths that do not exist on this branch: {missing}"
    )
    assert "sdk_rename_table" not in src, (
        "the generator cites `tools/sdk_rename_table.py` as its rule's prior art, but "
        "that file is not on this branch or on `main`"
    )
    assert "bridge_table.py`'s `_maximal`" not in src, (
        "the generator cites `tools/bridge_table.py`'s `_maximal`, but that module "
        "carries no `_maximal`"
    )


def test_docs_only_edit_of_the_generated_doc_is_guarded_by_the_docs_job() -> None:
    """The docs-only gap is closed by the required `docs` job; the matrix still cannot close it.

    A docs-only edit of the GENERATED document selects NO surface (#4454), so
    this test file does not run for it. Until #4454 was fixed that was the whole
    story: no workflow ran the generator's `--check` either, so a hand-edit could
    ship stale numbers. The `core` note once claimed the guard was "the `api` arm
    plus the `--check` drift form"; both halves were false for a docs-only
    change (P2-7).

    BOTH halves of the fixed behaviour are pinned, because either one alone makes
    the other a false claim:
      * the matrix STILL skips a docs-only edit — which is precisely why the
        check cannot live there, and why "register it in `core`" does not fix
        #4454; and
      * the standalone check DOES run, from `ci.yml`'s `docs` job — the only home
        that is a required context AND carries no `paths:` filter, so it cannot
        inherit the very skip it exists to close.
    """
    sys.path.insert(0, str(ROOT))
    from tools.ci_selection import load_manifest, select

    sel = select(["docs/product/mcp-rename-table.md"], "pull_request", load_manifest())
    assert sel["surfaces"] == [], (
        f"a docs-only edit now selects {sel['surfaces']!r} — the ci-surfaces note "
        "may need updating"
    )
    assert "test_mcp_rename_table.py" not in sel["test_files"], (
        "the docs-only selection now runs this file — the note can be corrected upward"
    )

    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows, "no workflows found — the standalone `--check` claim cannot be checked"

    def _code(text: str) -> str:
        # Comments are not invocations: a `#`-prefixed command still contains the
        # substring, so matching raw text reports a guard that would never run.
        # Same intent as `_code` in tests/test_ci_selection.py.
        return "\n".join(
            ln for ln in text.splitlines() if not ln.strip().startswith("#")
        )

    runners = [
        w.name
        for w in workflows
        if "mcp_rename_table.py --check" in _code(w.read_text())
    ]
    assert runners == ["ci.yml"], (
        "the standalone check must run, from ci.yml and nowhere else — a second "
        f"home means the guard has drifted, and none means #4454 is open again: {runners}"
    )

    # WHERE it runs is what makes it a guard, so the properties are pinned rather
    # than the file name. A path-gated or conditional home would silently restore
    # the #4454 hole while every assertion above still passed.
    import json

    import yaml

    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    # PyYAML reads a bare `on:` key as the boolean True, not the string "on".
    on_block = ci.get("on") or ci.get(True) or {}
    assert not (on_block.get("pull_request") or {}).get("paths"), (
        "the `docs` job must run on EVERY pull_request — a `paths:` filter would "
        "make the check inherit the docs-PR skip it exists to close"
    )
    docs_job = ci["jobs"]["docs"]
    # The docs job's own `if:` refusal is part of the SHARED scope policy below
    # (`gate_scope_violations`), so it is no longer restated here: a local copy is the one-edit-reds-
    # one-shard drift `tests/_docs_drift_step.py` exists to end (#11412).
    required = json.loads((ROOT / "docs" / "ci" / "required-contexts.json").read_text())
    assert "docs" in required["required_contexts"], (
        "the docs job must be a REQUIRED context, or a skipped check blocks nothing"
    )
    matching = [
        s
        for s in docs_job["steps"]
        if "mcp_rename_table.py --check" in _code(str(s.get("run", "")))
    ]
    assert len(matching) == 1, (
        f"exactly one step may run the drift checks; found {len(matching)} — a "
        "second step carrying the same command can hide a disabled real step, and "
        "a bare `next(...)` lookup would accept the decoy"
    )
    step = matching[0]
    # The step may carry only the keys that cannot silence it. Enumerating
    # silencing keys one at a time is what left the next one open, so the rule is
    # an ALLOW-list instead: `if:`/`continue-on-error:` skip a real failure,
    # `shell:` swallows its exit code, `working-directory:` can point at a stub
    # `tools/` tree, and `env:` (a PATH shim) shadows `python3` so the real
    # `--check` never runs. `id:`/`timeout-minutes:` are allowed because they
    # neither skip nor mask the step (measured GREEN on the enumerated form here
    # for a step-level `env: {PATH: ...}` shim).
    _allowed_step_keys = {"name", "run", "id", "timeout-minutes"}
    _extra_keys = sorted(set(step) - _allowed_step_keys)
    assert not _extra_keys, (
        f"the drift step may carry only {sorted(_allowed_step_keys)}; found "
        f"{_extra_keys}. Any other Actions step key is a silencing vector (#2656)"
    )
    # The scope-level knobs (`defaults.run`, `if:`, `env:`, `container:`) on the workflow and on the
    # `docs` job are ONE policy shared with `tests/test_merge_throughput.py`, so it lives in
    # `tests/_docs_drift_step.py` beside `EXPECTED_DOCS_DRIFT_STEP` for the same #11412 reason: a
    # policy stated twice reds two shards on the next correct edit.
    _scope_violations = gate_scope_violations(ci, docs_job)
    assert not _scope_violations, "\n".join(_scope_violations)
    # A sibling step can install the shim without touching the drift step:
    # appending a directory holding an `exit 0` stub named `python3` to
    # `$GITHUB_PATH` leaves the drift step's own shape pristine. This scan reds
    # on that edit, and on any sibling `$GITHUB_PATH`/`$GITHUB_ENV` write. It
    # does not detect an obfuscated token build, a stub interpreter written to
    # /usr/local/bin, or a generator overwritten under `tools/` — measured GREEN.
    _shim_writers = sorted(
        str(s.get("name") or s.get("uses") or "<unnamed>")
        for s in docs_job.get("steps") or []
        if s is not step
        and (
            "GITHUB_PATH" in _code(str(s.get("run", "")))
            or "GITHUB_ENV" in _code(str(s.get("run", "")))
        )
    )
    assert not _shim_writers, (
        f"a sibling step writes `$GITHUB_PATH`/`$GITHUB_ENV` (found: "
        f"{_shim_writers}) — appending a shim directory makes `python3` resolve "
        "to a stub that exits 0, leaving the drift step's own shape clean (#2656)"
    )
    # THE INVOCATION IS EXACT, as the ci.yml pin asserts and as the sibling
    # required gates already enforce (tests/test_ci_selection.py:3055 —
    # `run.strip() == expected`). Substring matching alone is not enough, and the
    # masking scan used below is not either: `echo "python3 tools/x.py --check"`
    # contains the command text with NO shell operator at all, so it satisfies
    # both while the real check never runs (measured: this exact edit left this
    # pin GREEN). Exactness is what closes the family — `|| true`, `; true`, an
    # `echo` decoy, and a commented-out command alike, since `_code` has already
    # filtered comments.
    # ONE list, shared with `tests/test_merge_throughput.py` (#11412 root 2): the
    # two copies were hand-typed and byte-identical, so an added invocation reded
    # BOTH shards on every PR at once. The list, its order and the reason each
    # command is there live in `tests/_docs_drift_step.py`, so an addition is ONE
    # edit and cannot move one pin without the other — including the map guard's
    # TWO arms, which `#11084` extended the step with.
    #
    # The count is deliberately NOT in this message: saying "the five verify-only
    # commands" is the drift that made the duplicated copies stale, because an
    # invocation added later does not necessarily carry a `--check` flag.
    expected = EXPECTED_DOCS_DRIFT_STEP
    assert _code(str(step.get("run", ""))).strip() == expected, (
        "the drift step must invoke EXACTLY the commands in "
        "`tests/_docs_drift_step.py`, in that order — no shell operator, no "
        "`echo` decoy, no wrapper, no trailing anything, or a real failure "
        f"reports green (#2656); got "
        f"{_code(str(step.get('run', '')))!r}"
    )
    assert not docs_job.get("continue-on-error"), (
        "a job-level continue-on-error on `docs` would let a failing drift check "
        "report success (#2656)"
    )
    _needs = docs_job.get("needs") or []
    assert not (_needs if isinstance(_needs, list) else [_needs]), (
        "the `docs` job must have no `needs:` — an upstream failure would SKIP "
        "the guard instead of failing it (#2656)"
    )

    note = (ROOT / "config" / "ci-surfaces.yml").read_text(encoding="utf-8")
    m = re.search(r"((?:^  #.*\n)+)  - test_mcp_rename_table\.py", note, re.M)
    assert m, "the `core` note above test_mcp_rename_table.py is missing"
    # Strip the comment markers and collapse whitespace FIRST: a re-worded but
    # equivalent false claim must not slip through by being wrapped differently.
    flat = re.sub(
        r"\s+", " ",
        " ".join(re.sub(r"^\s*#\s?", "", ln) for ln in m.group(1).splitlines()),
    )
    assert "#4454" in flat, "the `core` note no longer carries the #4454 docs-only-gap qualifier"
    assert "selects no surface" in flat, (
        "the `core` note no longer states that a docs-only change selects no surface"
    )
    assert "the `api` arm plus the `--check` drift form" not in flat, (
        "the `core` note again claims the `--check` drift form guards a docs-only "
        "change — the drift form runs in ci.yml's docs job, not in a selection"
    )


def test_duration_weight_matches_the_sibling_generator_suite() -> None:
    """The durations weight is a defensible estimate, not a stale reading.

    `test_bridge_table.py` and this suite pay the same shared-conftest + generator
    import cost, so their weights must agree. The comment that shipped claimed
    "254s wall"; measured here, this file runs 7.1-11.6 s in-suite (10.3-15.7 s
    wall incl. interpreter start) across 8 runs on 2026-09-21 at load average
    34-38 (P2-8). The superseded reading must not be restated as fact.
    """
    import yaml

    manifest = yaml.safe_load((ROOT / "config" / "ci-surfaces.yml").read_text())
    durations = manifest.get("durations") or {}
    assert "test_mcp_rename_table.py" in durations, "the durations entry is missing"
    assert durations["test_mcp_rename_table.py"] == durations["test_bridge_table.py"], (
        "the two generator suites pay the same import cost, so their weights must "
        f"agree: {durations['test_mcp_rename_table.py']} vs "
        f"{durations['test_bridge_table.py']}"
    )
    m = re.search(
        r"((?:^  #.*\n)+)  test_mcp_rename_table\.py:",
        (ROOT / "config" / "ci-surfaces.yml").read_text(encoding="utf-8"),
        re.M,
    )
    assert m, "the durations comment above the entry is missing"
    comment = m.group(1)
    assert "load" in comment, (
        "the durations comment must state the condition the measurement was taken "
        "under — a bare wall number is not reproducible"
    )
    assert "254" not in comment, (
        "the superseded `254s` reading is restated; it measures ~10s on this box"
    )


# ── Drift gate ───────────────────────────────────────────────────────────────

def test_mcp_rename_table_not_drifted() -> None:
    """The committed table matches what the generator produces now."""
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(GENERATOR), "--check"],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    assert proc.returncode == 0, (
        "The MCP rename table is stale, or the map disagrees with the registry. "
        "Regenerate with:\n"
        "    uv run python tools/mcp_rename_table.py\n"
        f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_check_exits_nonzero_on_drift(monkeypatch, tmp_path) -> None:
    """`--check` must FAIL on drift, not merely succeed when clean.

    The sibling suite's only `--check` test asserted a zero exit, so a mutation
    making `main()` return 0 unconditionally — disarming the entire drift gate —
    would have passed. This is the negative arm.

    The drift is written to a TEMP copy and `main()` is called IN-PROCESS: the
    earlier version appended `DRIFT` to the tracked generated document and
    restored it only in a `finally`, so a killed or timed-out run left the
    artifact dirty (and a subsequent run then "restored" the dirt).
    """
    sys.path.insert(0, str(ROOT))
    import tools.mcp_rename_table as mrt

    drifted = tmp_path / "mcp-rename-table.md"
    drifted.write_text(_doc() + "\nDRIFT\n", encoding="utf-8")
    monkeypatch.setattr(mrt, "OUT", drifted)
    monkeypatch.setattr(sys, "argv", ["mcp_rename_table.py", "--check"])
    assert mrt.main() != 0, (
        "--check exited 0 on a deliberately drifted document; the drift gate is disarmed"
    )

    clean = tmp_path / "clean.md"
    clean.write_text(_doc(), encoding="utf-8")
    monkeypatch.setattr(mrt, "OUT", clean)
    assert mrt.main() == 0, "--check must still pass on the un-drifted document"
