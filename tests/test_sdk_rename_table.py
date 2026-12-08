"""The SDK rename table must not drift from the code and docs it describes (#4282).

`tools/sdk_rename_table.py` reads the public method set and the `def` count straight
from the AST, parses the 40 target names out of `docs/product/beta-sdk-surface.md`, and
parses the R/W/N group partition out of `docs/product/canonical-sdk-methods.md`. It
commits **no `sdk.py:N` line offsets**: a derived offset is a fact about a *moving*
source, and committing one reddened this gate on correct PRs (5 of them, #4813) — every
sdk.py insertion, or merely being behind a main that had one, invalidated all 153.
What it can still do is go *stale* — someone edits `sdk.py` or either doc and never
regenerates. This is the enforcement.

What this file deliberately does NOT do is import the generator's data and compare it to
itself. The sibling Phase 0.1 PR was red-green for rounds because a test did
`from tools.bridge_table import C1_FINDING` and then asserted the rendered doc equalled
that imported constant: both sides moved together, so the assertion proved nothing. Here
every expected value is either a **literal** or derived from an **independent oracle** —
a fresh AST walk, or a fresh parse of the source doc.

Registered in `config/ci-surfaces.yml` (`manifest-integrity` fails on an unregistered
test file; `test_bridge_table.py` is the precedent for the dual `api` + `core` entry).
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "tools" / "sdk_rename_table.py"
# The generator's default output path. It is NO LONGER COMMITTED (#5373) — every
# reader below goes through the session fixture, which rebinds this to a freshly
# rendered temp copy. Keeping the name `DOC` means the ~40 existing readers are
# unchanged; the artifact they read is now guaranteed current instead of
# guaranteed-possibly-stale.
DOC = ROOT / "docs" / "product" / "sdk-rename-table.md"
BETA = ROOT / "docs" / "product" / "beta-sdk-surface.md"
CANON = ROOT / "docs" / "product" / "canonical-sdk-methods.md"
# The owner-approved MCP menu — a THIRD cited doc, for the journal rows (whose evidence
# is the canonical absorption row, per the owner's 2026-10-09 ruling on #4282).
MCP_CANON = ROOT / "docs" / "product" / "canonical-mcp-tools.md"

_DOC_PATH: Path | None = None


def _render_doc() -> Path:
    """Render the rename table into a temp dir, once per session.

    The file is generated ON DEMAND because committing it was the defect (#5373): it
    is a function of `sdk.py` line numbers, so any two concurrent `sdk.py` PRs
    conflicted on it — 8 of the 44 unclean PRs measured 2026-09-26, and normalising
    `sdk.py:\\d+` made the two sides byte-identical. Rendering here is STRONGER than
    reading a committed copy: the asserted content cannot be a stale artifact, and
    the ~40 independent AST/doc oracles below still check every row.
    """
    global _DOC_PATH
    if _DOC_PATH is None:
        import tempfile

        from tests._embedded import register_session_tmpdir

        tmpdir = tempfile.mkdtemp(prefix="sdk-rename-table-")
        # #4096: the tree is session-scoped (this is a once-per-session cache), so it
        # is reclaimed by the session reclaimer, not by a local finalizer that would
        # run before the session's own teardown. Same primitive as `conftest.py`'s
        # `_shared_embedded_path`.
        register_session_tmpdir(tmpdir)
        out = Path(tmpdir) / "sdk-rename-table.md"
        proc = subprocess.run(
            [sys.executable, str(GENERATOR), "--out", str(out)],
            cwd=ROOT, capture_output=True, text=True,
        )
        assert proc.returncode == 0, f"the generator failed:\n{proc.stderr}"
        _DOC_PATH = out
    return _DOC_PATH


@pytest.fixture(scope="session", autouse=True)
def _generated_doc() -> None:
    """Point `DOC` at the rendered copy before any test in this module reads it."""
    global DOC
    DOC = _render_doc()

# One Part A row: `| 1 | \`name\` | R1 | \`target\` | stated | citation |`.
# The citation cell is captured greedily to the final pipe so escaped (`\|`) pipes
# inside a quoted markdown row do not split it. The Target cell is either a backticked
# method name or an em-dash; the three axis cells (Lifecycle/Visibility/Delete) are a
# single lowercase word or an em-dash, and Basis is one of the four evidence values.
# There is deliberately no `sdk.py:N` Source cell — an offset into a moving source is
# not a fact this artifact may commit (#4813).
ROW_RE = re.compile(
    r"^\| \d+ \| `([a-z_][a-z0-9_]*)` \| ([A-Z]\d+|ARCHIVE) \| "
    r"(`([a-z_][a-z0-9_]*)`|—) \| ([a-z]+|—) \| ([a-z]+|—) \| "
    r"(stated|derived|unbacked|contested) \| ([a-z]+|—) \| (.*) \|$"
)
CITE_RE = re.compile(r"^`([a-z-]+\.md)` — “(.*)”$")


# ─────────────────────────────────────────────────────────────────────
# INDEPENDENT ORACLES — derived here, not imported from the generator
# ─────────────────────────────────────────────────────────────────────
def public_methods_independently() -> dict[str, int]:
    """Public method name -> `def` line, by walking `tortoise/sdk.py` here."""
    tree = ast.parse((ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "TortoiseSDK":
            return {
                s.name: s.lineno
                for s in node.body
                if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not s.name.startswith("_")
            }
    raise AssertionError("no `class TortoiseSDK` found in tortoise/sdk.py")


def targets_independently() -> list[str]:
    """The 40 target names, parsed here from the beta doc's surface table."""
    out: dict[int, str] = {}
    for line in BETA.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0].isdigit():
            continue
        out[int(cells[0])] = re.sub(r"\(.*\)$", "", cells[1].strip("`").strip())
    return [out[i] for i in sorted(out)]


def part_a_rows() -> list[dict]:
    rows = []
    for line in DOC.read_text(encoding="utf-8").splitlines():
        m = ROW_RE.match(line)
        if m:
            rows.append({
                "name": m.group(1), "group": m.group(2),
                "target": m.group(4) or "",
                "lifecycle": m.group(5), "visibility": m.group(6),
                "basis": m.group(7), "delete": m.group(8),
                "cite": m.group(9),
            })
    return rows


# Every citation's QUOTE TEXT, keyed by citation key. Pinning only `{method: target}`
# left the evidence free: a row could keep its target and swap in ANY other real
# sentence from the same document and stay `stated`, because `basis` is computed from
# the authored `named` set rather than from the quote itself. Row 68 then quoted
# `test_guard`'s disposition while claiming `update_memory_graph` — suite green.
CITES_ANCHOR_LITERAL: dict[str, tuple[str, str]] = {
    'maintenance': ('beta-sdk-surface.md', '| `trash_graphs`, `migrate_orgs_to_registry`, `cleanup_expired_invitations`, `sweep_invite_ghost_memberships` | 4 | **Our maintenance.** Never product surface. |'),
    'n1_account': ('beta-sdk-surface.md', '| 28 | `get_organisation_account` | Read the account and the plan it is on |'),
    'n1_console': ('beta-sdk-surface.md', "| `org_update`, `org_delete`, `membership_get`, `membership_update_role`, `apikey_verify` | 5 | Console plumbing. `org_delete` is **settled**: an end-customer must never be able to delete the builder's account. **The builder's own account closure is a console operation** — not in the SDK. |"),
    'n2_count': ('beta-sdk-surface.md', '| `count_memory_graphs` | The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. |'),
    'n2_keys': ('beta-sdk-surface.md', '| `graph_key_ids`, `graph_active_key_count` | 2 | Console diagnostics. Both fold into `list_keys`. |'),
    'n2_list': ('beta-sdk-surface.md', "| 31 | `list_memory_graphs` | List the account's memory graphs | — | admin, builder |"),
    'n2_recording': ('beta-sdk-surface.md', "| ~~`graph_set_recording`~~ (SDK method) | 1 | **Discarded as an SDK method, KEPT as an MCP tool.** It is a per-field setter, the same shape as `set_memory_graph_name`/`set_memory_graph_backend`, which were deleted so that fields go on create plus one partial update. The override therefore folds into **`update_memory_graph`** (row 30) — while the **MCP tool** `graph_set_recording` survives, because it is an agent's only in-MCP recovery from the capture 409. |"),
    'n2_rename': ('beta-sdk-surface.md', '| `graph_delete`, `graph_restore`, `graph_list`, `graph_set_name` | → rows 30–33 `*_memory_graph*`. |'),
    'n2_restore': ('beta-sdk-surface.md', '| 33 | `restore_memory_graph` | Undo a recoverable delete. **Refuses on a purged graph** | — | builder |'),
    'n2_update': ('beta-sdk-surface.md', '| 30 | `update_memory_graph` | **The one partial update a memory graph has** — rename it, or set/clear its session-recording override. A graph is created with its fields; this is the single place they change | `graph_set_recording` (recording only) | builder |'),
    'n3_members': ('beta-sdk-surface.md', '| 37 | `add_member` | Grant a person access to the account |'),
    'n4_keys': ('beta-sdk-surface.md', '| 34 | `create_key` | Mint a credential scoped to one memory graph. **The credential carries the tenant** — the client does not pass a graph id | — | builder |'),
    'n5_invite': ('beta-sdk-surface.md', '| `invitation_*` (6) | 6 | The invite **UX** belongs to the console, where a human clicks it. |'),
    'n6_signup': ('beta-sdk-surface.md', '| `signup_token_*` (3) | 3 | Operator-side agent self-signup — our provisioning, not product surface. |'),
    'p_graph_count': ('beta-sdk-surface.md', '| `count_memory_graphs` | The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. |'),
    'p_set_name': ('beta-sdk-surface.md', '| `set_memory_graph_name`, `set_memory_graph_backend`, `count_memory_graphs` | 3 | See "Provisioning" above. |'),
    'p_withdraw': ('beta-sdk-surface.md', '| `withdraw_knowledge` | 1 | **Never existed** — removed from the plan. Retraction is a field on `update_knowledge`. |'),
    'r1': ('beta-sdk-surface.md', '| `search_sessions`, `suggest_entry_points`, `topic_summarize`, `issue_insight`, `annotate_ask_hits` | 5 | → `search_knowledge`. |'),
    'r1_canon': ('canonical-sdk-methods.md', '| R1 | `search_knowledge` | #1 |'),
    'r2': ('beta-sdk-surface.md', '| `query`, `paginated_query`, `query_points_by_tag` | 3 | → `list_knowledge`. |'),
    'r3': ('beta-sdk-surface.md', '| `recall_gaps`, `recall_subgraph`, `recall_state`, `recall_legs`, `calibrate_summary`, `calibration_passed` | ~6 | → `check_confidence` for the confidence view; **`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". |'),
    'r3_canon': ('canonical-sdk-methods.md', '| R3 | `recall_beliefs` | #3 |'),
    'r3_context': ('beta-sdk-surface.md', '| `provenance`, `belief_timeline`, `session_context`, `volunteer_context` | 4 | → `check_confidence` where they are confidence context; `poll_events` where they are a timeline. |'),
    'r3_drop_subgraph': ('beta-sdk-surface.md', '**`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". |'),
    'r3_restore': ('beta-sdk-surface.md', '| `restore_point_at` | → row 7 **`get_historical_knowledge`**. A **read**, not a write — it returns the version of a claim valid on a date and mutates nothing. |'),
    'r4': ('beta-sdk-surface.md', '| narrow readers (`get_session`, `get_events`, `get_owned_entities`, `get_provenance_chain`, …) | ~8 | → `get_entity`, except where a genuinely different shape is returned. |'),
    'r4_canon': ('canonical-sdk-methods.md', '| R4 | `get_entity` | #4 | `get_point`, `get_entity`, `get_session`, `get_events`, `resolve_id` |'),
    'r5': ('beta-sdk-surface.md', '| `traverse`, `expand_relationships`, `get_org_structure` | 3 | → `explore_connections`. |'),
    'r6': ('beta-sdk-surface.md', '| `audit`, `validate_domain`, `summarize_structure`, `dream_health_check`, `dream_health_state` | ~5 | → `graph_overview` where they are orientation. The diagnostics are the held question above. |'),
    'r6_aliases': ('beta-sdk-surface.md', 'narrow aliases absorbed by `graph_overview` — `taxonomy`, `list_pointkinds`, `list_tags`, `list_namespaces`, `list_graphs`, `status`, `stale`, `check_structure`, `list_topics` | **Deleted, not folded.** The approved list contains the container and not the aliases; shipping both is the merge failing at its own goal. |'),
    'r6_canon': ('canonical-sdk-methods.md', '| R6 | `graph_overview` | #6 |'),
    'r6_list_sources': ('beta-sdk-surface.md', "| `list_sources` | **Not discarded.** Present at `tortoise/sdk.py` with an MCP tool and a CLI command (`tortoise/__main__.py`), and it is covered by `tests/test_enumeration_surfaces.py` and `tests/test_connector_sources.py`. It folds into **row 4 `list_knowledge(kind='source')`** — the *question* it asks stays first-class and gains the credibility tier; it no longer needs its own method. |"),
    'r6_test_guard': ('beta-sdk-surface.md', '| `test_guard` | **Kept and relocated.** It guards the production-wipe incident, so the code must survive — but it is *test infrastructure* and moves out of the product SDK. |'),
    'r7': ('beta-sdk-surface.md', '| `review_connections`, `get_cross_lens_candidates`, `list_dedup_candidates` | 3 | → `review_link_candidates`. |'),
    'r8': ('beta-sdk-surface.md', '| `events_poll` | → row 11 `poll_events`. |'),
    'r9': ('beta-sdk-surface.md', "| `list_batch`, `list_batches` | 2 | → `list_knowledge(kind='batch')`. The batch contents come back inline in the bounded, paged page. |"),
    't_n2': ('canonical-sdk-methods.md', '| N2 | `graph` | `list_memory_graphs`, `restore_memory_graph`, `update_memory_graph`'),
    't_r3': ('canonical-sdk-methods.md', '| R3 | `recall_beliefs` | #3 |'),
    't_r5': ('canonical-sdk-methods.md', '| R5 | `explore_connections` | #5 |'),
    't_r6': ('canonical-sdk-methods.md', '| R6 | `graph_overview` | #6 |'),
    't_w15': ('canonical-sdk-methods.md', '| W15 | `adjust_relationship` | #21 |'),
    't_w8': ('canonical-sdk-methods.md', '| W8 | `manage_source_trust` | #14 |'),
    'unchanged4': ('beta-sdk-surface.md', '> **Every name here is a target, not a description of today.**'),
    'w1': ('beta-sdk-surface.md', '| `create_subject`, `create_object`, `create_event`, `create_document`, `create_point` | 5 | Collapsed into `create_entity(type=)`. The ontology models all of them as entities. |'),
    'w10': ('beta-sdk-surface.md', '| `file_human_approval` | 1 | → `record_decision`. |'),
    'w10_file_decision': ('beta-sdk-surface.md', '| `file_decision` | → rows 20/21 **`write_question`** + **`record_decision`**. It was filing a *question* and calling it a decision. |'),
    'w11': ('beta-sdk-surface.md', '| `update_point`, `update_entity` | 2 | → `update_knowledge`. |'),
    'w11_canon': ('canonical-sdk-methods.md', '| W11 | `revise_knowledge` | #17 |'),
    'w11_lifecycle': ('beta-sdk-surface.md', "| `promote_point`, `set_point_baseline`, `list_drafts`, `quarantine_batch` | 4 | Lifecycle and confidence **state** — a **field on `update_knowledge`** (promote, baseline, quarantine), selected by a **filter on `list_knowledge(kind=…, status=…)`** (drafts). No separate verb. `promote_point` also promotes its incident operators and carries the approval gate, so it is not `update_point(status='live')`. |"),
    'w11_retract': ('beta-sdk-surface.md', "| `retract_point`, `invalidate_point` | 2 | → fields on `update_knowledge`. **Zep's shape:** retraction is `invalid_at`/`expired_at` on the existing update, not a separate verb. |"),
    'w11_supersede': ('beta-sdk-surface.md', '| `supersede`, `supersede_point` | 2 | → `supersede_knowledge`. They also **disagree** — `supersede_point` carries a `valid_from` the other silently drops. |'),
    'w12': ('beta-sdk-surface.md', '| `delete_point`, `delete_point_wrapped` | 2 | → `delete_knowledge`. |'),
    'w12_canon': ('canonical-sdk-methods.md', '| W12 | `delete_knowledge` | #18 | `delete_knowledge`, `delete`, `delete_point`, `delete_entity`, `delete_point_wrapped` | keep, collapse |'),
    'w13_canon': ('canonical-sdk-methods.md', '| W13 | `stabilize_beliefs` | #19 |'),
    'w15': ('beta-sdk-surface.md', '| `mitigate_operator`, `operator_action`, `annotate_operator` | 3 | → `adjust_relationship` for strength, `update_knowledge` for annotation. `operator_action(**kwargs)` **accepted and silently ignored** `credibility` — a bug that #4282 rendered moot by DELETING the method (with `mitigate_operator`/`annotate_operator` surviving as the writes, neither of which takes `credibility` through a `**kwargs` funnel). |'),
    'w17_ulid': ('beta-sdk-surface.md', '| `ulid` | 1 | A ULID generator. Not a memory operation. |'),
    'w1_batch': ('beta-sdk-surface.md', '| `batch_create_points` | 1 | → `write_knowledge_batch`. |'),
    'w1_coup': ('canonical-sdk-methods.md', '| `create_or_update_point` → `create_point` |'),
    'w2': ('canonical-sdk-methods.md', '| W2 | `write_knowledge_batch` | #13 |'),
    'w2_rename': ('canonical-sdk-methods.md', '> ⛔ **The SDK target is `docs/product/beta-sdk-surface.md` (40 methods), not this document.**'),
    'w3': ('canonical-sdk-methods.md', '| W3 | `register_source` | #11 |'),
    'w3_cut': ('beta-sdk-surface.md', '| `complete_source` | 1 | **Cut.** Its entire body populates `contentHash`, `version`, `externalId` — fields `register_source` already writes — and it has **zero callers in the repo**. |'),
    'w4': ('beta-sdk-surface.md', '| `ingest_corpus`, `index_file`, `session_index_health` | 3 | → `index_sources_from_directory`. |'),
    'w4_canon': ('canonical-sdk-methods.md', '| W4 | `index_files` | #12 |'),
    'w4_index_sessions': ('canonical-sdk-methods.md', '| `index_sessions` / `ingest_corpus` → `index_directory` |'),
    'w4_mine': ('beta-sdk-surface.md', '| `mine_corpus` | 1 | → `mine_knowledge_from_directory`. It is the **batch form of `mine_knowledge_from_session`**, not a kind of indexing. |'),
    'w4_rename': ('beta-sdk-surface.md', '| `index_sources` (bare) | 1 | Renamed → `index_sources_from_directory`, so the index/mine distinction is unmissable. |'),
    'w5_checkpoint': ('canonical-mcp-tools.md', '| 13 | `capture_knowledge` | session_capture, ingest, checkpoint |'),
    'w5_diary_read': ('canonical-mcp-tools.md', '| `diary_read` | dissolves into `list_knowledge(kind="diary")` |'),
    'w5_diary_write': ('canonical-mcp-tools.md', '| 10 | `create_entity` | create_point, create_entity, create_event, create_object, create_subject, create_document, diary_write |'),
    'w6': ('beta-sdk-surface.md', "| `capture_session` / `commit_session` | → row 16 `mine_knowledge_from_session`, one method. The backend is the target graph's configuration. |"),
    'w8': ('beta-sdk-surface.md', '| `assess_source`, `set_source_tier`, `get_source_reliability` | 3 | → `manage_source_trust` for the setter; reads via `list_sources`. |'),
    'w8_backfill': ('beta-sdk-surface.md', '| `backfill_v25`, `backfill_sources`, `backfill_about_entities`, `reconcile_sessions` | 4 | One-shot migrations. Run once, then dead code carrying a public promise. |'),
    'w9': ('beta-sdk-surface.md', '| `create_operator`, `create_direct_edge`, `create_derivation`, `link_source_to_entity` | 4 | → `link_entities`, which dispatches on the relation. |'),
    'w9_canon': ('canonical-sdk-methods.md', '| W9 | `link_entities` | #15 | `link_entities`, `create_edge`, `create_derivation`, `link_source_to_entity`, `create_operator`, `create_direct_edge` |'),
}
CITATION_REGION_LITERAL: dict[str, str] = {
    'maintenance': '| `trash_graphs`, `migrate_orgs_to_registry`, `cleanup_expired_invitations`, `sweep_invite_ghost_memberships` | 4 | **Our maintenance.** Never product surface. |',
    'n1_account': '| 28 | `get_organisation_account` | Read the account and the plan it is on | — | admin |',
    'n1_console': "| `org_update`, `org_delete`, `membership_get`, `membership_update_role`, `apikey_verify` | 5 | Console plumbing. `org_delete` is **settled**: an end-customer must never be able to delete the builder's account. **The builder's own account closure is a console operation** — not in the SDK. |",
    'n2_count': '| `count_memory_graphs` | The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. |',
    'n2_keys': '| `graph_key_ids`, `graph_active_key_count` | 2 | Console diagnostics. Both fold into `list_keys`. |',
    'n2_list': "| 31 | `list_memory_graphs` | List the account's memory graphs | — | admin, builder |",
    'n2_recording': "| ~~`graph_set_recording`~~ (SDK method) | 1 | **Discarded as an SDK method, KEPT as an MCP tool.** It is a per-field setter, the same shape as `set_memory_graph_name`/`set_memory_graph_backend`, which were deleted so that fields go on create plus one partial update. The override therefore folds into **`update_memory_graph`** (row 30) — while the **MCP tool** `graph_set_recording` survives, because it is an agent's only in-MCP recovery from the capture 409. |",
    'n2_rename': '| `graph_delete`, `graph_restore`, `graph_list`, `graph_set_name` | → rows 30–33 `*_memory_graph*`. |',
    'n2_restore': '| 33 | `restore_memory_graph` | Undo a recoverable delete. **Refuses on a purged graph** | — | builder |',
    'n2_update': '| 30 | `update_memory_graph` | **The one partial update a memory graph has** — rename it, or set/clear its session-recording override. A graph is created with its fields; this is the single place they change | `graph_set_recording` (recording only) | builder |',
    'n3_members': '| 37 | `add_member` | Grant a person access to the account | — | admin |',
    'n4_keys': '| 34 | `create_key` | Mint a credential scoped to one memory graph. **The credential carries the tenant** — the client does not pass a graph id | — | builder |',
    'n5_invite': '| `invitation_*` (6) | 6 | The invite **UX** belongs to the console, where a human clicks it. |',
    'n6_signup': '| `signup_token_*` (3) | 3 | Operator-side agent self-signup — our provisioning, not product surface. |',
    'p_graph_count': '| `count_memory_graphs` | The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. |',
    'p_set_name': '| `set_memory_graph_name`, `set_memory_graph_backend`, `count_memory_graphs` | 3 | See "Provisioning" above. |',
    'p_withdraw': '| `withdraw_knowledge` | 1 | **Never existed** — removed from the plan. Retraction is a field on `update_knowledge`. |',
    'r1': '| `search_sessions`, `suggest_entry_points`, `topic_summarize`, `issue_insight`, `annotate_ask_hits` | 5 | → `search_knowledge`. |',
    'r1_canon': "| R1 | `search_knowledge` | #1 | `search_knowledge`, `tortoise_fts_query`, `issue_insight`, `topic_summarize`, `annotate_ask_hits` | keep, collapse — `suggest_entry_points` and `search_sessions` were re-privatised into this container by #11609's READ/QUERY family A (#12951) |",
    'r2': '| `query`, `paginated_query`, `query_points_by_tag` | 3 | → `list_knowledge`. |',
    'r3': '| `recall_gaps`, `recall_subgraph`, `recall_state`, `recall_legs`, `calibrate_summary`, `calibration_passed` | ~6 | → `check_confidence` for the confidence view; **`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". |',
    'r3_canon': '| R3 | `recall_beliefs` | #3 | `check_confidence`, `recall_state`, `recall_gaps`, `recall_subgraph`, `volunteer_context`, `session_context`, `get_confidence`, `calibrate_summary`, `belief_timeline`, `get_historical_knowledge` | keep, collapse — absorbs the confidence reads (`check_confidence` is the approved name they resolve to, and it landed in #11609 family A); `provenance` was re-privatised into this container by #12951; `retrieval_legs` and `get_provenance_chain` were deleted on 2026-10-27 (#4282 — see *Removed from the surface*) |',
    'r3_context': '| `provenance`, `belief_timeline`, `session_context`, `volunteer_context` | 4 | → `check_confidence` where they are confidence context; `poll_events` where they are a timeline. |',
    'r3_drop_subgraph': '| `recall_gaps`, `recall_subgraph`, `recall_state`, `recall_legs`, `calibrate_summary`, `calibration_passed` | ~6 | → `check_confidence` for the confidence view; **`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". |',
    'r3_restore': '| `restore_point_at` | → row 7 **`get_historical_knowledge`**. A **read**, not a write — it returns the version of a claim valid on a date and mutates nothing. |',
    'r4': '| narrow readers (`get_session`, `get_events`, `get_owned_entities`, `get_provenance_chain`, …) | ~8 | → `get_entity`, except where a genuinely different shape is returned. |',
    'r4_canon': '| R4 | `get_entity` | #4 | `get_point`, `get_entity`, `get_session`, `get_events`, `resolve_id` | keep, collapse |',
    'r5': '| `traverse`, `expand_relationships`, `get_org_structure` | 3 | → `explore_connections`. |',
    'r6': '| `audit`, `validate_domain`, `summarize_structure`, `dream_health_check`, `dream_health_state` | ~5 | → `graph_overview` where they are orientation. The diagnostics are the held question above. |',
    'r6_aliases': '| narrow aliases absorbed by `graph_overview` — `taxonomy`, `list_pointkinds`, `list_tags`, `list_namespaces`, `list_graphs`, `status`, `stale`, `check_structure`, `list_topics` | **Deleted, not folded.** The approved list contains the container and not the aliases; shipping both is the merge failing at its own goal. |',
    'r6_canon': "| R6 | `graph_overview` | #6 | `graph_overview`, `list_graphs`, `stale_points`, `summarize_structure`, `check_structure`, `audit`, `dream_health_check`, `dream_health_state`, `test_guard` | keep, collapse — `test_guard` is test infrastructure kept for the safety guard, not a capability. `status`, `taxonomy`, `list_pointkinds`, `list_sources`, `list_tags`, `list_namespaces`, `list_topics` and `validate_domain` were re-privatised into this container's `section=` arm by #11609 family A (#12951) |",
    'r6_list_sources': "| `list_sources` | **Not discarded.** Present at `tortoise/sdk.py` with an MCP tool and a CLI command (`tortoise/__main__.py`), and it is covered by `tests/test_enumeration_surfaces.py` and `tests/test_connector_sources.py`. It folds into **row 4 `list_knowledge(kind='source')`** — the *question* it asks stays first-class and gains the credibility tier; it no longer needs its own method. |",
    'r6_test_guard': '| `test_guard` | **Kept and relocated.** It guards the production-wipe incident, so the code must survive — but it is *test infrastructure* and moves out of the product SDK. |',
    'r7': '| `review_connections`, `get_cross_lens_candidates`, `list_dedup_candidates` | 3 | → `review_link_candidates`. |',
    'r8': '| `events_poll` | → row 11 `poll_events`. |',
    'r9': "| `list_batch`, `list_batches` | 2 | → `list_knowledge(kind='batch')`. The batch contents come back inline in the bounded, paged page. |",
    't_n2': '| # | Namespace | Members |\n|---|---|---|\n| N1 | `org` | `org_create`, `get_organisation_account`, `check_connection` |\n| N2 | `graph` | `list_memory_graphs`, `restore_memory_graph`, `update_memory_graph`, `create_memory_graph`, `delete_memory_graph` |\n| N3 | `membership` | `add_member`, `list_members`, `remove_member` — the three approved rows #11609 P3 landed. The wave-2 removals below are the OFF-SURFACE members, which stay private |\n| N4 | `apikey` | `create_key`, `list_keys`, `revoke_key` — the three approved rows #11609 P3 landed. Same note: the wave-2 removals below are the off-surface members |\n| N5 | `invitation` | — (every member left the surface; see the wave-2 removals below) |\n| N6 | `signup_token` | — (every member left the surface; see the wave-2 removals below) |',
    't_r3': '| R3 | `recall_beliefs` | #3 | `check_confidence`, `recall_state`, `recall_gaps`, `recall_subgraph`, `volunteer_context`, `session_context`, `get_confidence`, `calibrate_summary`, `belief_timeline`, `get_historical_knowledge` | keep, collapse — absorbs the confidence reads (`check_confidence` is the approved name they resolve to, and it landed in #11609 family A); `provenance` was re-privatised into this container by #12951; `retrieval_legs` and `get_provenance_chain` were deleted on 2026-10-27 (#4282 — see *Removed from the surface*) |',
    't_r5': '| R5 | `explore_connections` | #5 | `explore_connections`, `get_owned_entities` | keep, collapse — `expand_relationships` was re-privatised into this container by #11609 family A (#12951); `traverse` and `get_org_structure` were deleted on 2026-10-27 (#4282 — see *Removed from the surface*) |',
    't_r6': "| R6 | `graph_overview` | #6 | `graph_overview`, `list_graphs`, `stale_points`, `summarize_structure`, `check_structure`, `audit`, `dream_health_check`, `dream_health_state`, `test_guard` | keep, collapse — `test_guard` is test infrastructure kept for the safety guard, not a capability. `status`, `taxonomy`, `list_pointkinds`, `list_sources`, `list_tags`, `list_namespaces`, `list_topics` and `validate_domain` were re-privatised into this container's `section=` arm by #11609 family A (#12951) |",
    't_w15': '| W15 | `adjust_relationship` | #21 | `mitigate_operator`, `annotate_operator`, `adjust_relationship` | keep, collapse — the approved row-25 name landed in #11609 P3 and delegates to `annotate_operator` for the graded terms, so a partial adjust reads the current annotation instead of resetting it |',
    't_w8': '| W8 | `manage_source_trust` | #14 | `manage_source_trust`, `get_source_reliability` | keep — **`get_source_reliability` writes**. `assess_source` and `set_source_tier` were retired into `manage_source_trust` in #4282 Phase 2 (`#11609`), which dispatches on the argument (`score=` vs `tier=`) |',
    'unchanged4': '> **Every name here is a target, not a description of today.** **39** of the 40 method rows already\n> exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close`\n> (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself,\n> declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here.\n> The **SDK** half of the old→new mapping is **generated on demand** — `uv run python\n> tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3\n> owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed\n> (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one\n> AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which\n> `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations\n> that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs\n> in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by\n> `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to\n> its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.',
    'w1': '| `create_subject`, `create_object`, `create_event`, `create_document`, `create_point` | 5 | Collapsed into `create_entity(type=)`. The ontology models all of them as entities. |',
    'w10': '| `file_human_approval` | 1 | → `record_decision`. |',
    'w10_file_decision': '| `file_decision` | → rows 20/21 **`write_question`** + **`record_decision`**. It was filing a *question* and calling it a decision. |',
    'w11': '| `update_point`, `update_entity` | 2 | → `update_knowledge`. |',
    'w11_canon': '| W11 | `revise_knowledge` | #17 | `update_knowledge`, `update`, `update_point`, `supersede_knowledge`, `supersede_point`, `invalidate_point`, `retract_point`, `promote_point`, `set_point_baseline` | keep, collapse — **the widest group; see Open items**. `update_entity` and `supersede` were retired on 2026-11-16 (#11609 Phase 2) into `update_knowledge` and `supersede_knowledge`; `quarantine_batch` left in `#12901` wave 1 |',
    'w11_lifecycle': "| `promote_point`, `set_point_baseline`, `list_drafts`, `quarantine_batch` | 4 | Lifecycle and confidence **state** — a **field on `update_knowledge`** (promote, baseline, quarantine), selected by a **filter on `list_knowledge(kind=…, status=…)`** (drafts). No separate verb. `promote_point` also promotes its incident operators and carries the approval gate, so it is not `update_point(status='live')`. |",
    'w11_retract': "| `retract_point`, `invalidate_point` | 2 | → fields on `update_knowledge`. **Zep's shape:** retraction is `invalid_at`/`expired_at` on the existing update, not a separate verb. |",
    'w11_supersede': '| `supersede`, `supersede_point` | 2 | → `supersede_knowledge`. They also **disagree** — `supersede_point` carries a `valid_from` the other silently drops. |',
    'w12': '| `delete_point`, `delete_point_wrapped` | 2 | → `delete_knowledge`. |',
    'w12_canon': '| W12 | `delete_knowledge` | #18 | `delete_knowledge`, `delete`, `delete_point`, `delete_entity`, `delete_point_wrapped` | keep, collapse |',
    'w13_canon': '| W13 | `stabilize_beliefs` | #19 | `dream`, `compute_confidence`, `compute_reputation`, `refresh_confidence` | keep — **`compute_confidence` mislabelled read**; `refresh_confidence` is the approved row-26 name for the recompute and delegates to it (#11609 P3) |',
    'w15': '| `mitigate_operator`, `operator_action`, `annotate_operator` | 3 | → `adjust_relationship` for strength, `update_knowledge` for annotation. `operator_action(**kwargs)` **accepted and silently ignored** `credibility` — a bug that #4282 rendered moot by DELETING the method (with `mitigate_operator`/`annotate_operator` surviving as the writes, neither of which takes `credibility` through a `**kwargs` funnel). |',
    'w17_ulid': '| `ulid` | 1 | A ULID generator. Not a memory operation. |',
    'w1_batch': '| `batch_create_points` | 1 | → `write_knowledge_batch`. |',
    'w1_coup': '| `create_or_update_point` → `create_point` | `dedup` — a `**props` key popped with default **`False`** (not a declared parameter) | single-statement delegate |',
    'w2': '| W2 | `write_knowledge_batch` | #13 | `ingest`, `write_knowledge_batch` | keep — **SDK-only name.** The batch call: one bundle writes points + entities + sources + connections atomically, with local `ref` labels so connections can address nodes created in the same call. #11609 P3 landed `write_knowledge_batch` as the approved spelling of this capability (it delegates to `ingest`, so there is one implementation). Not to be called `ingest_bundle` (jargon) or `write_graph` (collides with `graph_overview` and the graph admin namespace) |',
    'w2_rename': '> ⛔ **The SDK target is `docs/product/beta-sdk-surface.md` (40 methods), not this document.**\n> Where the two disagree, that doc governs. They really do disagree: this sketch says\n> `write_knowledge` and `stabilize_beliefs` where the current target says\n> `write_knowledge_batch` and `refresh_confidence`. Note also that this file\'s second table\n> ("What we have that competitors do not") reuses the R/W/N labels for *different* groups —\n> cross-reference by method name, never by label.',
    'w3': '| W3 | `register_source` | #11 | `register_source` | keep — **not foldable**: the URL is the node identity. `create_source` was retired into this name in #4282 Phase 2 (`#11609`): same signature, same body, one surface name |',
    'w3_cut': '| `complete_source` | 1 | **Cut.** Its entire body populates `contentHash`, `version`, `externalId` — fields `register_source` already writes — and it has **zero callers in the repo**. |',
    'w4': '| `ingest_corpus`, `index_file`, `session_index_health` | 3 | → `index_sources_from_directory`. |',
    'w4_canon': "| W4 | `index_files` | #12 | `index_sources_from_directory`, `mine_knowledge_from_directory`, `ingest_corpus`, `reconcile_sessions`, `session_index_health` | keep — **1 self-declared DEPRECATED** (`ingest_corpus`; measured over the five members this row lists). `index_directory`, `index_sessions` and `mine_corpus` were retired in #4282 Phase 2 (`#11609`): the first into `index_sources_from_directory` (itself renamed), the second into that same name with `file_type='agent_session'`, the third into `mine_knowledge_from_directory` — the beta row's own split, since mining is not a kind of indexing. The two legacy names remain reachable through their RETIRED MCP tools |",
    'w4_index_sessions': '| `index_sessions` / `ingest_corpus` → `index_directory` | `file_type` | both self-declared DEPRECATED in their own docstrings |',
    'w4_mine': '| `mine_corpus` | 1 | → `mine_knowledge_from_directory`. It is the **batch form of `mine_knowledge_from_session`**, not a kind of indexing. |',
    'w4_rename': '| `index_sources` (bare) | 1 | Renamed → `index_sources_from_directory`, so the index/mine distinction is unmissable. |',
    'w5_checkpoint': '| 13 | `capture_knowledge` | session_capture, ingest, checkpoint |',
    'w5_diary_read': '| `diary_read` | dissolves into `list_knowledge(kind="diary")` |',
    'w5_diary_write': '| 10 | `create_entity` | create_point, create_entity, create_event, create_object, create_subject, create_document, diary_write |',
    'w6': "| `capture_session` / `commit_session` | → row 16 `mine_knowledge_from_session`, one method. The backend is the target graph's configuration. |",
    'w8': '| `assess_source`, `set_source_tier`, `get_source_reliability` | 3 | → `manage_source_trust` for the setter; reads via `list_sources`. |',
    'w8_backfill': '| `backfill_v25`, `backfill_sources`, `backfill_about_entities`, `reconcile_sessions` | 4 | One-shot migrations. Run once, then dead code carrying a public promise. |',
    'w9': '| `create_operator`, `create_direct_edge`, `create_derivation`, `link_source_to_entity` | 4 | → `link_entities`, which dispatches on the relation. |',
    'w9_canon': '| W9 | `link_entities` | #15 | `link_entities`, `create_edge`, `create_derivation`, `link_source_to_entity`, `create_operator`, `create_direct_edge` | keep, collapse — **one call, dispatching internally on `kind=`**: epistemic relations build a reified operator node, structural ones a bare edge. The caller never sees the split |',
}


# The COMPLETE row → (target, citation text) binding, for all 118 rows. Pinning the
# quotes by citation KEY was not enough: nothing pinned WHICH key a row selected, and
# where two keys share a `named` member (`w3`/`w3_cut`, `w4`/`w4_index_sessions`) a
# key swap kept the target, the basis AND the pinned quote set intact — so row 23
# could cite the `register_source` grouping as evidence for a DISCARDED disposition.
# Binding the rendered citation text per row closes the evidence-swap in both
# directions.
ROW_CITE_LITERAL: dict[str, tuple[str, str]] = {
    'add_member': ('add_member', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'adjust_relationship': ('adjust_relationship', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'approve_merge': ('approve_merge', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'check_confidence': ('check_confidence', '`beta-sdk-surface.md` — “\\| `recall_gaps`, `recall_subgraph`, `recall_state`, `recall_legs`, `calibrate_summary`, `calibration_passed` \\| ~6 \\| → `check_confidence` for the confidence view; **`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". \\|”'),
    'check_connection': ('check_connection', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'close': ('close', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'create_entity': ('create_entity', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'create_key': ('create_key', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'create_memory_graph': ('create_memory_graph', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'delete_knowledge': ('delete_knowledge', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'delete_memory_graph': ('delete_memory_graph', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'explore_connections': ('explore_connections', '`beta-sdk-surface.md` — “\\| `traverse`, `expand_relationships`, `get_org_structure` \\| 3 \\| → `explore_connections`. \\|”'),
    'get_entity': ('get_entity', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'get_historical_knowledge': ('get_historical_knowledge', '`beta-sdk-surface.md` — “\\| `restore_point_at` \\| → row 7 **`get_historical_knowledge`**. A **read**, not a write — it returns the version of a claim valid on a date and mutates nothing. \\|”'),
    'get_organisation_account': ('get_organisation_account', '`beta-sdk-surface.md` — “\\| 28 \\| `get_organisation_account` \\| Read the account and the plan it is on \\| — \\| admin \\|”'),
    'graph_overview': ('graph_overview', '`beta-sdk-surface.md` — “\\| `audit`, `validate_domain`, `summarize_structure`, `dream_health_check`, `dream_health_state` \\| ~5 \\| → `graph_overview` where they are orientation. The diagnostics are the held question above. \\|”'),
    'index_sources_from_directory': ('index_sources_from_directory', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'link_entities': ('link_entities', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'list_keys': ('list_keys', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'list_knowledge': ('list_knowledge', '`beta-sdk-surface.md` — “\\| `query`, `paginated_query`, `query_points_by_tag` \\| 3 \\| → `list_knowledge`. \\|”'),
    'list_members': ('list_members', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'list_memory_graphs': ('list_memory_graphs', "`beta-sdk-surface.md` — “\\| 31 \\| `list_memory_graphs` \\| List the account's memory graphs \\| — \\| admin, builder \\|”"),
    'manage_source_trust': ('manage_source_trust', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'mine_knowledge_from_directory': ('mine_knowledge_from_directory', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'mine_knowledge_from_session': ('mine_knowledge_from_session', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'poll_events': ('poll_events', '`beta-sdk-surface.md` — “\\| `events_poll` \\| → row 11 `poll_events`. \\|”'),
    'record_decision': ('record_decision', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'refresh_confidence': ('refresh_confidence', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'register_source': ('register_source', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'remove_member': ('remove_member', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'restore_memory_graph': ('restore_memory_graph', '`beta-sdk-surface.md` — “\\| 33 \\| `restore_memory_graph` \\| Undo a recoverable delete. **Refuses on a purged graph** \\| — \\| builder \\|”'),
    'review_link_candidates': ('review_link_candidates', '`beta-sdk-surface.md` — “\\| `review_connections`, `get_cross_lens_candidates`, `list_dedup_candidates` \\| 3 \\| → `review_link_candidates`. \\|”'),
    'revoke_key': ('revoke_key', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'search_knowledge': ('search_knowledge', '`beta-sdk-surface.md` — “\\| `search_sessions`, `suggest_entry_points`, `topic_summarize`, `issue_insight`, `annotate_ask_hits` \\| 5 \\| → `search_knowledge`. \\|”'),
    'supersede_knowledge': ('supersede_knowledge', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'update_knowledge': ('update_knowledge', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'update_memory_graph': ('update_memory_graph', '`beta-sdk-surface.md` — “\\| 30 \\| `update_memory_graph` \\| **The one partial update a memory graph has** — rename it, or set/clear its session-recording override. A graph is created with its fields; this is the single place they change \\| `graph_set_recording` (recording only) \\| builder \\|”'),
    'write_knowledge_batch': ('write_knowledge_batch', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
    'write_question': ('write_question', '`beta-sdk-surface.md` — “> **Every name here is a target, not a description of today.** **39** of the 40 method rows already > exist as live public methods — among them `create_entity`, `get_entity`, `approve_merge` and `close` > (`uv run python tools/sdk_surface.py --check` → 39; row 1, `Tortoise`, is the class itself, > declared in `tortoise/__all__.py`). The MCP column names the *target* tool. None of the **28** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix, so a target\'s served name is `tortoise_<target>`. ⚠️ **The hand-kept "only 5 of 27 have a prefixed equivalent / the other 22 have neither" enumeration that used to sit here is GONE, and it was already false before #15195:** measured over `TARGET_MCP` and `TOOL_REGISTRY`, **every** target has a live `tortoise_<target>` door. A hand count cannot be kept true, so the mapping is read from the generated `docs/product/mcp-rename-table.md` instead of restated here. > The **SDK** half of the old→new mapping is **generated on demand** — `uv run python > tools/sdk_rename_table.py` prints the Phase 0.3b table (`vision-mcp-sdk-surface.md` §Phase table: 0.3 > owns the *MCP* table, 0.3b the SDK per-method pair) — and its `.md` is deliberately NOT committed > (#5373), which is why there is no file to open. The DEPENDENCY runs the other way: the one > AST walk of the SDK surface lives in `tools/bridge_table.py` (`_sdk_targets`), which > `tools/sdk_rename_table.py` imports — and `bridge_table` carries the two contested destinations > that table determined, in `CONTESTED_DESTINATION`. A new or changed SDK determination belongs > in `bridge_table`\'s walk (a second copy would be a second answer). The MCP half IS a committed artifact — `docs/product/mcp-rename-table.md`, kept current by > `tools/mcp_rename_table.py --check` — and `docs/product/bridge-table.md` maps every *current* tool to > its destination; neither names the SDK method\'s replacing name, which is exactly what 0.3b owes.”'),
}

def _doc() -> str:
    """The generated document, read fresh — never cached across tests."""
    return DOC.read_text(encoding="utf-8")


def _find_quote(text: str, quote: str) -> re.Match | None:
    """Locate `quote` in `text`, tolerating the source's line wrapping.

    A quoted markdown bullet wraps across source lines; the rendered cell collapses
    that whitespace to single spaces, so an exact substring test would miss it. The
    lookup is whitespace-flexible but every other character must still match, so a
    reworded source still fails to resolve.
    """
    return re.compile(r"\s+".join(re.escape(t) for t in quote.split())).search(text)


def row_destination(r: dict) -> str:
    """A row's destination on one vocabulary: the target name, or its disposition key.

    Mirrors the generator's `_destination`: an UNCHANGED row carries its own name as the
    target; a no-destination row is identified by the disposition its axes express.
    """
    if r["target"]:
        return r["target"]
    if r["basis"] == "unbacked":
        return "UNBACKED"
    if r["basis"] == "contested":
        return "CONTESTED"
    if r["visibility"] == "unlisted":
        return "UNLISTED"
    if r["delete"] == "delete":
        return "DISCARDED"
    return "RELOCATED"


def _section(name: str) -> str:
    """The text of the `## {name}` / `### {name}` section up to the next heading."""
    text = DOC.read_text(encoding="utf-8")
    marker = f"## {name}"
    assert marker in text, f"the generated doc has no `{marker}` section"
    body = text.split(marker, 1)[1]
    return re.split(r"\n###? ", body)[0]


def _first_column(section: str) -> list[str]:
    out = []
    for line in section.splitlines():
        m = re.match(r"^\| `([A-Za-z_][A-Za-z0-9_]*)` \|", line)
        if m:
            out.append(m.group(1))
    return out


def canonical_groups_independently() -> dict[str, list[str]]:
    """The canonical inventory partition, parsed here from the source doc.

    Scoped to the `## The groups (the earlier sketch)` section: the doc reuses the
    R/W labels for a second, differently-shaped table further down.
    """
    text = CANON.read_text(encoding="utf-8")
    body = text[text.index("## The groups (the earlier sketch)"):text.index(
        "## What each group does")]
    out: dict[str, list[str]] = {}
    for line in body.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not re.fullmatch(r"[RW]\d+|N\d+", cells[0]):
            continue
        idx = 2 if cells[0].startswith("N") else 3
        out[cells[0]] = (re.findall(r"`([a-z_][a-z0-9_]*)`", cells[idx])
                         if len(cells) > idx else [])
    return out


@pytest.fixture(scope="module")
def generator_module():
    """Import the generator once, for the validation-path tests only.

    The constants that describe the surface are never imported: they are exactly what
    these tests exist to check.
    """
    sys.path.insert(0, str(ROOT))
    from tools import sdk_rename_table

    return sdk_rename_table


# ─────────────────────────────────────────────────────────────────────
# THE VOCABULARY GUARD — a malformed declaration must fail LOUD, at its one home
# (#4722: `basis` was a declared axis the guard did not name, so a `basis`-less file
# walked past it and died as a bare `KeyError` in the `AXIS_VALUES` comprehension —
# at import, with no readable message, while the legend renders a `Basis` row from it).
# ─────────────────────────────────────────────────────────────────────
def _declared_axes() -> tuple[str, ...]:
    """The axes the VOCABULARY FILE declares — read here, never from the generator."""
    return tuple(_vocabulary_doc()["axes"])


def _vocabulary_doc() -> dict:
    """A fresh parse of the real declaration, as the oracle for the tests below."""
    import yaml

    return yaml.safe_load(
        (ROOT / "config" / "disposition-vocabulary.yml").read_text(encoding="utf-8")
    )


def _write_vocabulary(tmp_path: Path, doc: dict) -> Path:
    import yaml

    path = tmp_path / "disposition-vocabulary.yml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


# Parametrised over the axes THE FILE declares, not a literal triple: a declared axis is
# exactly the unit the guard must cover, so a fourth one is checked the moment it is
# declared. A literal here would pin today's three and re-arm the very omission the
# reported defect was (`lifecycle`/`visibility` were named while `basis` was not).
DECLARED_AXES = _declared_axes()


@pytest.mark.parametrize("axis", DECLARED_AXES)
def test_every_declared_axis_without_values_fails_loud(
    generator_module, monkeypatch, tmp_path: Path, axis: str
) -> None:
    """A declared axis with no `values` must raise the guard, naming the axis.

    Reproduced before the fix (#4722): `_load_vocabulary()` returned CLEANLY for a
    vocabulary with `axes.basis.values` removed, and the failure surfaced one line later
    as `KeyError: 'values'` in `AXIS_VALUES = {axis: tuple(spec["values"]) …}` — the
    intended `SystemExit` never fired. The message must name the axis, because the file
    is the only thing that knows which axis is wrong.
    """
    doc = _vocabulary_doc()
    del doc["axes"][axis]["values"]
    monkeypatch.setattr(generator_module, "VOCAB_PATH", _write_vocabulary(tmp_path, doc))
    with pytest.raises(SystemExit) as excinfo:
        generator_module._load_vocabulary()
    assert f"`{axis}`" in str(excinfo.value), (
        f"the guard fired but did not name the axis it rejected: {excinfo.value}"
    )


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param("values-empty", id="axis-values-empty"),
        pytest.param("axes-not-a-mapping", id="axes-not-a-mapping"),
        pytest.param("axes-empty", id="axes-empty"),
        pytest.param("axis-missing", id="axis-missing"),
        pytest.param("axis-spec-not-a-mapping", id="axis-spec-not-a-mapping"),
        pytest.param("axis-question-missing", id="axis-question-missing"),
        pytest.param("delete-values-missing", id="delete-instruction-values-missing"),
        pytest.param("delete-question-missing", id="delete-instruction-question-missing"),
        pytest.param("dispositions-empty", id="dispositions-empty"),
    ],
)
def test_a_structurally_malformed_vocabulary_fails_loud(
    generator_module, monkeypatch, tmp_path: Path, broken: str
) -> None:
    """Every block the guard reads must raise `SystemExit`, never a bare exception.

    The reported defect's SHAPE is a guard that skips a block the module then reads, so
    the neighbouring blocks are checked rather than just the one that was reported: an
    empty `values` (an empty legend cell and `AXIS_VALUES[axis] == ()` — no crash at
    all), a non-mapping `axes` or axis spec (an `AttributeError` where the guard should
    have spoken), `delete_instruction.values` — the `DELETE_VALUES` read one line below
    `AXIS_VALUES`, with the identical hole — and an empty `dispositions`, where every row
    would silently fall through to the implicit UNCHANGED/RENAMED pair in `_disposition`
    and the `—` caveat would render an empty list of unstaked axes.

    Four more cover the blocks `render()` reads BY NAME rather than iterating: an empty
    `axes` table, an axis the legend renders but the file omits, and a missing `question`
    on an axis and on `delete_instruction` (render reads both `values` and `question`).
    Before the fix each of these returned CLEANLY from `_load_vocabulary()` and died as
    `KeyError: 'lifecycle'` / `'basis'` / `'question'` in `render()` — the identical
    fail-silently-then-crash shape, one level up from the reported defect.
    """
    doc = _vocabulary_doc()
    if broken == "values-empty":
        doc["axes"]["basis"]["values"] = {}
    elif broken == "axes-not-a-mapping":
        doc["axes"] = list(doc["axes"])
    elif broken == "axes-empty":
        doc["axes"] = {}
    elif broken == "axis-missing":
        del doc["axes"]["basis"]
    elif broken == "axis-spec-not-a-mapping":
        doc["axes"]["basis"] = "stated"
    elif broken == "axis-question-missing":
        del doc["axes"]["basis"]["question"]
    elif broken == "delete-values-missing":
        del doc["delete_instruction"]["values"]
    elif broken == "delete-question-missing":
        del doc["delete_instruction"]["question"]
    elif broken == "dispositions-empty":
        doc["dispositions"] = {}
    else:  # pragma: no cover — a param added without a mutation
        raise AssertionError(f"no mutation is defined for {broken!r}")
    monkeypatch.setattr(generator_module, "VOCAB_PATH", _write_vocabulary(tmp_path, doc))
    with pytest.raises(SystemExit) as excinfo:
        generator_module._load_vocabulary()
    assert str(excinfo.value), "the guard exited without a message"


def test_every_legend_axis_the_render_reads_is_required(
    generator_module, monkeypatch, tmp_path: Path
) -> None:
    """A legend axis the FILE omits must raise the guard, for every name render reads.

    `LEGEND_AXES` is the tuple `render()` iterates and `_load_vocabulary()` requires, so
    looping over the module's own tuple keeps the test in step with the renderer: a name
    added to the legend is checked here without editing this test. The reported defect's
    shape was a guard that skipped a block the module then reads; the previous guard
    iterated the file's axes, so removing one was invisible to it until `render()` died
    as a bare `KeyError`. Reproduced pre-fix: `_load_vocabulary()` returned CLEANLY for
    `axes` with any legend axis deleted.
    """
    assert generator_module.LEGEND_AXES, "the renderer names no axes to check"
    for axis in generator_module.LEGEND_AXES:
        doc = _vocabulary_doc()
        del doc["axes"][axis]
        monkeypatch.setattr(
            generator_module, "VOCAB_PATH", _write_vocabulary(tmp_path, doc)
        )
        with pytest.raises(SystemExit) as excinfo:
            generator_module._load_vocabulary()
        assert axis in str(excinfo.value), (
            f"the guard did not name the deleted legend axis `{axis}`: {excinfo.value}"
        )


# ─────────────────────────────────────────────────────────────────────
# THE GATE — `--check` must be clean, and must RED on drift
# ─────────────────────────────────────────────────────────────────────
def test_check_mode_is_clean() -> None:
    """`--check` must be clean against the render it just produced, and stable.

    It no longer compares a COMMITTED copy (there is none, #5373) — it asserts the
    render is DETERMINISTIC, which is what makes `--check` meaningful for a local
    copy at all. The drifted-copy test below still proves `--check` reds.
    """
    proc = subprocess.run(
        [sys.executable, str(GENERATOR), "--check", "--out", str(_render_doc())],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, (
        "the generated SDK rename table is stale — run "
        f"`uv run python tools/sdk_rename_table.py`.\n{proc.stderr}"
    )
    assert "is current" in proc.stdout


def test_check_mode_detects_a_drifted_copy(tmp_path: Path) -> None:
    """A deliberately drifted copy must give a NON-ZERO exit.

    Without this, a mutation that makes `main()` return 0 unconditionally disarms the
    whole drift gate while `test_check_mode_is_clean` stays green. Run in-process (not
    as a second subprocess) purely to avoid paying a second ~16s `tortoise.sdk` import;
    it exercises the same `--check` branch.

    The drift is a **count in the prose** — the mutation class the sibling PR's review
    found unguarded (the table's rows were checked; its sentences were not).
    """
    sys.path.insert(0, str(ROOT))
    from tools import sdk_rename_table

    drifted = tmp_path / "sdk-rename-table.md"
    text = DOC.read_text(encoding="utf-8")
    # The anchor moves with the surface (#12901 FINAL batch: 105 -> 39). What must not
    # move is that there IS a prose count here to drift: the assertion is on the
    # current literal, so a future re-cut that forgets this anchor reds instead of
    # silently turning the mutation below into a no-op `str.replace` miss.
    assert "39 public methods" in text
    drifted_text = text.replace("39 public methods", "49 public methods")
    assert drifted_text != text, "the drift mutation became a no-op string replace"

    drifted.write_text(drifted_text, encoding="utf-8")

    rc = sdk_rename_table.main(["--check", "--out", str(drifted)])
    assert rc != 0, "a drifted copy passed `--check` — the drift gate is disarmed"


# The COMPLETE derived surface: every public method → its destination. Pinned in
# full because the representative-pin test below covers group DEFAULTS only — an
# `OVERRIDE` exception could be reassigned and the suite stayed green, with the row
# then contradicting the very citation it carries (58 of the 80 overrides were
# unpinned). A literal here is the anchor: any change to the mapping reds.
#
# ⛔ RE-CUT by #12901 FINAL batch: 105 rows -> 39. The 66 dropped entries were
# PRIVATISED, not re-targeted — each now has `_name` on `TortoiseSDK` and is recorded
# in the canonical doc's *Removed from the surface* section, so it has no migration row
# at all. Nothing was re-pointed: every one of the 39 surviving names maps to ITSELF
# (the approved surface is now the live surface). This is a snapshot of the fact the
# retirement created; it is not a threshold that was lowered, and it still reds on any
# future reassignment, drop, or addition.
TARGETS_LITERAL: dict[str, str] = {
    'add_member': 'add_member',
    'adjust_relationship': 'adjust_relationship',
    'approve_merge': 'approve_merge',
    'check_confidence': 'check_confidence',
    'check_connection': 'check_connection',
    'close': 'close',
    'create_entity': 'create_entity',
    'create_key': 'create_key',
    'create_memory_graph': 'create_memory_graph',
    'delete_knowledge': 'delete_knowledge',
    'delete_memory_graph': 'delete_memory_graph',
    'explore_connections': 'explore_connections',
    'get_entity': 'get_entity',
    'get_historical_knowledge': 'get_historical_knowledge',
    'get_organisation_account': 'get_organisation_account',
    'graph_overview': 'graph_overview',
    'index_sources_from_directory': 'index_sources_from_directory',
    'link_entities': 'link_entities',
    'list_keys': 'list_keys',
    'list_knowledge': 'list_knowledge',
    'list_members': 'list_members',
    'list_memory_graphs': 'list_memory_graphs',
    'manage_source_trust': 'manage_source_trust',
    'mine_knowledge_from_directory': 'mine_knowledge_from_directory',
    'mine_knowledge_from_session': 'mine_knowledge_from_session',
    'poll_events': 'poll_events',
    'record_decision': 'record_decision',
    'refresh_confidence': 'refresh_confidence',
    'register_source': 'register_source',
    'remove_member': 'remove_member',
    'restore_memory_graph': 'restore_memory_graph',
    'review_link_candidates': 'review_link_candidates',
    'revoke_key': 'revoke_key',
    'search_knowledge': 'search_knowledge',
    'supersede_knowledge': 'supersede_knowledge',
    'update_knowledge': 'update_knowledge',
    'update_memory_graph': 'update_memory_graph',
    'write_knowledge_batch': 'write_knowledge_batch',
    'write_question': 'write_question',
}

# Same re-cut as `TARGETS_LITERAL`: the four axes for the 39 live methods (all
# `stable / public / derived / retain` — an approved target needs no migration).
AXES_LITERAL: dict[str, tuple[str, str, str, str]] = {
    'add_member': ('stable', 'public', 'derived', 'retain'),
    'adjust_relationship': ('stable', 'public', 'derived', 'retain'),
    'approve_merge': ('stable', 'public', 'stated', 'retain'),
    'check_confidence': ('stable', 'public', 'stated', 'retain'),
    'check_connection': ('stable', 'public', 'derived', 'retain'),
    'close': ('stable', 'public', 'stated', 'retain'),
    'create_entity': ('stable', 'public', 'stated', 'retain'),
    'create_key': ('stable', 'public', 'derived', 'retain'),
    'create_memory_graph': ('stable', 'public', 'derived', 'retain'),
    'delete_knowledge': ('stable', 'public', 'derived', 'retain'),
    'delete_memory_graph': ('stable', 'public', 'derived', 'retain'),
    'explore_connections': ('stable', 'public', 'stated', 'retain'),
    'get_entity': ('stable', 'public', 'stated', 'retain'),
    'get_historical_knowledge': ('stable', 'public', 'stated', 'retain'),
    'get_organisation_account': ('stable', 'public', 'stated', 'retain'),
    'graph_overview': ('stable', 'public', 'stated', 'retain'),
    'index_sources_from_directory': ('stable', 'public', 'derived', 'retain'),
    'link_entities': ('stable', 'public', 'derived', 'retain'),
    'list_keys': ('stable', 'public', 'derived', 'retain'),
    'list_knowledge': ('stable', 'public', 'stated', 'retain'),
    'list_members': ('stable', 'public', 'derived', 'retain'),
    'list_memory_graphs': ('stable', 'public', 'stated', 'retain'),
    'manage_source_trust': ('stable', 'public', 'derived', 'retain'),
    'mine_knowledge_from_directory': ('stable', 'public', 'derived', 'retain'),
    'mine_knowledge_from_session': ('stable', 'public', 'derived', 'retain'),
    'poll_events': ('stable', 'public', 'stated', 'retain'),
    'record_decision': ('stable', 'public', 'derived', 'retain'),
    'refresh_confidence': ('stable', 'public', 'derived', 'retain'),
    'register_source': ('stable', 'public', 'derived', 'retain'),
    'remove_member': ('stable', 'public', 'derived', 'retain'),
    'restore_memory_graph': ('stable', 'public', 'stated', 'retain'),
    'review_link_candidates': ('stable', 'public', 'stated', 'retain'),
    'revoke_key': ('stable', 'public', 'derived', 'retain'),
    'search_knowledge': ('stable', 'public', 'stated', 'retain'),
    'supersede_knowledge': ('stable', 'public', 'derived', 'retain'),
    'update_knowledge': ('stable', 'public', 'derived', 'retain'),
    'update_memory_graph': ('stable', 'public', 'stated', 'retain'),
    'write_knowledge_batch': ('stable', 'public', 'derived', 'retain'),
    'write_question': ('stable', 'public', 'derived', 'retain'),
}


# The C3 tensions: method → (what Part A carries, what the other doc implies).
# Pinned because deleting the tensions list renders "None." and, before this test,
# the suite stayed green — the section's whole content was unread.
C3_TENSIONS_LITERAL = {
    "get_owned_entities": ("get_entity", "explore_connections"),
    "get_historical_knowledge": ("get_historical_knowledge", "check_confidence"),
    "test_guard": ("RELOCATED", "graph_overview"),
    "get_source_reliability": ("list_knowledge", "manage_source_trust"),
    "annotate_operator": ("update_knowledge", "adjust_relationship"),
}


def test_part_c3_tensions_are_read() -> None:
    """C3 is a findings table; emptying it must red, and its cells must stay true."""
    doc = _doc()
    c3 = doc.split("### C3 — cross-doc tensions")[1].split("### C3b")[0]
    rows = re.findall(
        r"^\| `([a-z_][a-z0-9_]*)` \| `?([A-Za-z_][A-Za-z0-9_ ,-]*)`? \| "
        r"`?([A-Za-z_][A-Za-z0-9_ ,-]*)`? \|",
        c3, re.M,
    )
    parsed = {n: (a.strip(), b.strip()) for n, a, b in rows}
    assert parsed == C3_TENSIONS_LITERAL, (
        "C3's cross-doc tensions changed, or the section emptied itself.\n"
        f"  parsed: {parsed}\n  pinned: {C3_TENSIONS_LITERAL}"
    )
    # The 4th column is C3's EVIDENCE, and it was read by nothing: it could be swapped
    # for another real sentence from the same doc while the tension stayed as claimed.
    for name, marker in (
        ("get_owned_entities", r"\| R5 \| `explore_connections`"),
        ("get_historical_knowledge", r"\| R3 \| `recall_beliefs`"),
        ("test_guard", r"\| R6 \| `graph_overview`"),
        ("get_source_reliability", r"\| W8 \| `manage_source_trust`"),
        ("annotate_operator", r"\| W15 \| `adjust_relationship`"),
    ):
        row = next(
            (ln for ln in c3.splitlines() if ln.startswith(f"| `{name}` |")), None
        )
        assert row, f"C3 has no row for {name}"
        assert marker in row, (
            f"C3's evidence for {name} is no longer the {marker!r} grouping — "
            f"the tension is now backed by a different doc's table:\n  {row}"
        )


# C3b — the cross-artifact divergences with the sibling Phase 0.1 `bridge-table.md`.
# Pinned so the section cannot empty itself, and so a *silent* re-merge of the two
# artifacts (harmonising by picking one) reds. The 4th column is the sibling tool; the
# 5th is the determination, and every one must name the sibling as the dissenting
# source or the divergence is not being reported, only listed.
# NOTE (#10602): a SORTED LIST of (method, Part A dest, bridge dest, bridge tool), not a
# dict keyed by method. `tortoise_query` and `tortoise_paginated_query` both bind
# `paginated_query`, so §C3b renders TWO rows for that method (13 rows, 12 methods) —
# and a `dict[method, …]` collapsed them, silently discarding one. Review round 6
# reproduced it: rewriting the `tortoise_paginated_query` row's destination, or making it
# agree so the row disappeared, both left the pinned dict unchanged and the gate green.
# ⛔ #12901 FINAL batch: C3b is EMPTY. Every method the two artifacts could disagree
# about was privatised, so no shared method remains for them to diverge on — the section
# now renders its agreement marker instead of a table. The pin is kept, at empty, so a
# re-emptied section cannot pass silently: the marker is asserted by name below, and the
# divergence MECHANISM (`_bridge_divergences`) is exercised non-vacuously against a
# synthetic re-pointed Part A in
# `test_the_bridge_divergences_are_computed_from_the_sibling_artifact`.
C3B_DIVERGENCES_LITERAL: list[tuple[str, str, str, str]] = []


C4_EVIDENCE_LITERAL: dict[str, str] = {
    'stale': ('`stale_points`', 'beta-sdk-surface.md', '\\| narrow aliases absorbed by `graph_overview` — `taxonomy`, `list_pointkinds`, `list_tags`, `list_namespaces`, `list_graphs`, `status`, `stale`, `check_structure`, `list_topics` \\| **Deleted, not folded.** The approved list contains the container and not the aliases; shipping both is the merge failing at its own goal. \\|'),
    'count_memory_graphs': ('`list_memory_graphs`', 'beta-sdk-surface.md', '\\| `count_memory_graphs` \\| The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. \\|'),
    'set_memory_graph_name': ('`update_memory_graph`', 'beta-sdk-surface.md', '\\| `set_memory_graph_name`, `set_memory_graph_backend`, `count_memory_graphs` \\| 3 \\| See "Provisioning" above. \\|'),
    'set_memory_graph_backend': ('**none**', 'beta-sdk-surface.md', '\\| `set_memory_graph_name`, `set_memory_graph_backend`, `count_memory_graphs` \\| 3 \\| See "Provisioning" above. \\|'),
    'index_sources': ('`index_directory`', 'beta-sdk-surface.md', '\\| `index_sources` (bare) \\| 1 \\| Renamed → `index_sources_from_directory`, so the index/mine distinction is unmissable. \\|'),
    'withdraw_knowledge': ('**none**', 'beta-sdk-surface.md', '\\| `withdraw_knowledge` \\| 1 \\| **Never existed** — removed from the plan. Retraction is a field on `update_knowledge`. \\|'),
}


# Same re-cut as `C3B_DIVERGENCES_LITERAL`: no rendered rows, so no determinations to
# pin. `BRIDGE_DETERMINATION` keeps the nine entries as the RECORD of disagreements that
# were decided (the validator exempts a departed method from the staleness check by the
# ledger's own list, never by a second copy), and
# `test_validate_rows_requires_a_determination_for_every_bridge_divergence` still proves
# the validator fails a real, undetermined divergence.
C3B_DETERMINATIONS_LITERAL: dict[str, str] = {}


def test_part_c3b_bridge_divergences_are_read() -> None:
    """C3b is the cross-artifact reconciliation; emptying or re-merging it must red.

    The point of C3b is that the two artifacts may disagree, and the disagreement is
    RECORDED rather than resolved by picking one. A test that only asserted the section
    exists would let a later edit delete the rows and leave the two artifacts silently
    disagreeing again.
    """
    doc = _doc()
    c3b = doc.split("### C3b")[1].split("### C4")[0]
    rows = re.findall(
        r"^\| `([a-z_][a-z0-9_]*)` \| `([^`]+)` \| `([^`]+)` \| `([a-z_]+)` \| "
        r"(.*) \|$",
        c3b, re.M,
    )
    # A LIST, not a dict: two tools once bound `paginated_query`, so this section
    # rendered two rows for one method and a method-keyed dict would have silently kept
    # only one. That is why the pin is a list even now that it is empty.
    parsed = sorted((n, a, b, tool) for n, a, b, tool, _det in rows)
    assert parsed == C3B_DIVERGENCES_LITERAL, (
        "C3b's cross-artifact divergences changed, or the section emptied itself.\n"
        f"  parsed: {parsed}\n  pinned: {C3B_DIVERGENCES_LITERAL}"
    )
    # An EMPTY section and a DELETED section must not look alike: the render states the
    # agreement in words, and that sentence is pinned so deleting it reds here.
    assert "the two artifacts agree on every shared method" in c3b, (
        "C3b rendered no rows and no agreement statement — the section emptied itself "
        "silently, which is the failure its own docstring says it guards"
    )
    assert len(rows) == len(C3B_DIVERGENCES_LITERAL), (
        f"C3b rendered {len(rows)} rows but the pin holds "
        f"{len(C3B_DIVERGENCES_LITERAL)} — a row collapsed or was duplicated"
    )
    # P1-2: the DETERMINATION column was read only for the substring "bridge"/"sibling",
    # so all four "Genuinely contested — no owner ruling." rows could be rewritten to
    # "Part A is right; the bridge is wrong." — inverting the claim about which rows are
    # settled — with 43 tests green. The complete rendered determination is pinned per
    # row, exactly as Part A/B pin their authored cells.
    det_parsed = {n: det for n, _a, _b, _tool, det in rows}
    assert det_parsed == C3B_DETERMINATIONS_LITERAL, (
        "a C3b determination changed, or a row's determination was swapped.\n"
        f"  changed: {sorted(k for k in det_parsed if C3B_DETERMINATIONS_LITERAL.get(k) != det_parsed[k])}\n"
        f"  added:   {sorted(set(det_parsed) - set(C3B_DETERMINATIONS_LITERAL))}\n"
        f"  dropped: {sorted(set(C3B_DETERMINATIONS_LITERAL) - set(det_parsed))}"
    )
    for name, _a, _b, _tool, det in rows:
        assert "bridge" in det.lower() or "sibling" in det.lower(), (
            f"C3b's determination for {name} no longer names the sibling as the "
            f"dissenting source: {det!r}"
        )


def test_structural_counts_and_the_summary_sentence_are_read() -> None:
    """The summary sentence and the structural counts were rendered but never asserted.

    The summary sentence's numbers can be made self-contradictory ("1 are target
    methods with no def ... 34 are target methods that already exist") with the
    suite green, so each is pinned here.
    """
    doc = _doc()
    m = re.search(
        r"Distinct destinations: \*\*(\d+)\*\* — \*\*(\d+)\*\* are target "
        r"methods with no `def` today \(Part C1 lists all (\d+) "
        r"Phase-2 methods\), \*\*(\d+)\*\* are target methods that already exist, "
        r"and \*\*(\d+)\*\* are the no-destination dispositions",
        doc,
    )
    assert m, "the 'Distinct destinations' summary sentence is missing or changed shape"
    distinct, no_def, c1_total, exists, non_target = (int(g) for g in m.groups())
    # The summary counts DISTINCT DESTINATIONS; C1 lists METHODS. They differ by the
    # targets that have no `def` but are never a destination (`Tortoise`,
    # `create_memory_graph`, `list_members`, `remove_member`) — so 21 vs 17 is correct,
    # and the sentence must say which is which rather than attributing 17 to C1.
    # `list_members` and `remove_member` are never-a-destination
    # only since #4282: the `membership_list` / `membership_delete` rows that reached

    # them were deleted with the methods.
    # 27 -> 24: #11609 Phase 2 gave three approved targets their `def`
    # (`supersede_knowledge`, `write_question`, `record_decision`), so the C1 finding
    # — targets with NO `def` — loses exactly those three. The summary sentence's own
    # arithmetic still composes: 19 distinct no-`def` destinations + 5 non-destination
    # rows = 24 Phase-2 methods.
    # 24 -> 18: the SOURCES/MINE/SESSION wave gave six more approved targets their `def`
    # (`check_connection`, `index_sources_from_directory`, `manage_source_trust`,
    # `mine_knowledge_from_directory`, `mine_knowledge_from_session`, `register_source`),
    # so the C1 finding — targets with NO `def` — loses exactly those six.
    # #12901 wave 2 retired the control-plane rows, so the no-`def` DESTINATIONS the
    # summary counts fell 19 -> 9 while C1 (targets with no `def`, destinations or not)
    # stayed 18: the 9 that are never a destination are `Tortoise`, `create_memory_graph`,
    # `list_members`, `remove_member`, and the five the retired control-plane rows used to
    # reach. The relation below is the invariant, not the old constant.
    assert c1_total == 1, f"Part C1 lists {c1_total} Phase-2 methods, expected 1"
    assert c1_total == no_def + 1, (
        f"C1's {c1_total} and the summary's {no_def} destinations should differ by exactly "
        f"the 1 target that is never a destination"
    )
    assert distinct == no_def + exists + non_target, (
        f"the summary's parts ({no_def}+{exists}+{non_target}) do not sum to its "
        f"distinct-destination count ({distinct})"
    )
    # Each part is pinned, not just the sum. `exists` is 19 because an UNCHANGED
    # row's Target is the method's own name (`create_entity`, `get_entity`,
    # `approve_merge`, `close`, `poll_events`, `get_historical_knowledge`,
    # `list_memory_graphs`, `restore_memory_graph`, `update_memory_graph`, — since
    # #4282 Phase 2.2 — `link_entities`, `update_knowledge`, `delete_knowledge`,
    # since #10015 — `get_organisation_account`, and since #11609 lane C —
    # `register_source`, `manage_source_trust`, `index_sources_from_directory`,
    # `mine_knowledge_from_session`, `mine_knowledge_from_directory`,
    # `check_connection`) rather
    # than the old `UNCHANGED` token.

    # #11609 Phase 2 moved three counts and left the other two alone: three approved
    # targets gained a `def` (`supersede_knowledge`, `write_question`, `record_decision`),
    # so the no-`def` half drops 22 -> 19 and the "already exists" half rises 13 -> 16,
    # while the destination count (38) and the non-destination dispositions (3) are
    # untouched — 38 = 19 + 16 + 3 either way.
    # lane C then gave six more approved targets a `def` and added `register_source` as a
    # destination (it was `create_source`'s target and is now a row of its own), so
    # 38 -> 39 distinct, 19 -> 14 no-`def`, 16 -> 22 already-existing; 39 = 14 + 22 + 3.
    # #12901 FINAL batch: every row is now an approved target, so the two non-target
    # halves collapse — 42 distinct destinations = 0 no-`def` + 39 existing + 3 other
    # becomes 39 = 0 + 39 + 0. The three pinned parts are NOT dropped: each is pinned
    # at its new value, and the arithmetic invariant below still binds them.
    assert (distinct, no_def, exists, non_target) == (39, 0, 39, 0), (
        "the destination summary moved: "
        f"{distinct} destinations = {no_def} no-def + {exists} existing + {non_target} other"
    )
    assert "**32 groups** over **105** named members" in doc, (
        "the structural note's canonical-group counts are gone"
    )
    # The reconciliation sentence is the guard against the note claiming that every
    # partition member is a live method — true before the FINAL batch, FALSE after it
    # (66 of the 105 are recorded departures). So the pin is the ARITHMETIC, not a
    # token: the three numbers must appear together and must add up.
    import re as _re
    m = _re.search(
        r"\*\*32 groups\*\* over \*\*(\d+)\*\* named members.*?"
        r"\*\*(\d+)\*\* of them are live methods today and \*\*(\d+)\*\* are recorded",
        doc, _re.S)
    assert m, "the structural note no longer reconciles its members to the live surface"
    total, live, departed = (int(g) for g in m.groups())
    assert (total, live + departed) == (105, 105), (
        f"the structural note's partition no longer reconciles: {total} named members, "
        f"{live} live + {departed} departed = {live + departed}"
    )
    assert live == len(part_a_rows()), (
        f"the note claims {live} live members but Part A carries {len(part_a_rows())} rows"
    )
    # C6 sits between C5 and the structural notes; terminate the C5 slice at C6 so a
    # `W11` mention in the contested section cannot leak into the group set.
    c5 = doc.split("### C5")[1].split("### C6")[0]
    # #12901 wave 2 emptied N3–N6 too: their whole membership left the public surface, so
    # the C5 finding — a group with no live member — now names those four as well.
    # #11609 P3 gave N3 and N4 live members again (`add_member`/`list_members`/
    # `remove_member` and `create_key`/`list_keys`/`revoke_key`), so the C5 finding —
    # a group with no live member — no longer names them. W6/W7/W16 and N5/N6 stay:
    # those groups were never emptied by an inability to name their members.
    # ⛔ #12901 FINAL batch added R9: `list_batch` and `list_batches` were both
    # privatised, so the group has no live member even though the canonical doc still
    # NAMES its two members — a different emptiness from W6/W7/W16/N5/N6 (whose member
    # cells are `—`), and the one the earlier `unfilled` computation missed. The regex
    # now covers R as well, so dropping a group from the list still reds.
    assert set(re.findall(r"`([RWN]\d+)`", c5)) == {"N5", "N6", "R9", "W6", "W7", "W16"}, (
        "C5 no longer names exactly the groups with no live member "
        "(N5, N6, R9, W6, W7, W16)"
    )


def test_every_citation_anchor_and_region_is_pinned() -> None:
    """The LOCATOR and the DERIVED REGION are pinned, not merely the citation key.

    A citation is a locator plus an extracted region, so both halves are pinned here.
    Pinning only the anchor would let the extraction rule move under it (a region could
    shrink to a prefix); pinning only the region would let two locators swap. Without
    either, a citation could be re-keyed to a different real row of the same document
    and the row would keep its Target and its `stated` basis while its evidence changed.
    """
    import tools.sdk_rename_table as gen
    from tools.sdk_rename_table import Region, _derive_region, _doc_text

    actual_anchors: dict[str, tuple[str, str]] = {}
    for src in (gen.CITES, gen.PHANTOM_CITES or {}, gen.TENSION_CITES or {}):
        actual_anchors.update({k: (v[0], v[1]) for k, v in src.items()})
    assert actual_anchors == CITES_ANCHOR_LITERAL, (
        "a citation anchor changed, or cites were re-keyed.\n"
        f"  changed: {sorted(k for k in actual_anchors if CITES_ANCHOR_LITERAL.get(k) != actual_anchors[k])}\n"
        f"  added:   {sorted(set(actual_anchors) - set(CITES_ANCHOR_LITERAL))}\n"
        f"  dropped: {sorted(set(CITES_ANCHOR_LITERAL) - set(actual_anchors))}"
    )
    actual_regions = {
        k: _derive_region(_doc_text(doc), Region(anchor))
        for k, (doc, anchor) in actual_anchors.items()
    }
    assert actual_regions == CITATION_REGION_LITERAL, (
        "the extracted region changed, or a region no longer renders whole.\n"
        f"  changed: {sorted(k for k in actual_regions if CITATION_REGION_LITERAL.get(k) != actual_regions[k])}\n"
        f"  added:   {sorted(set(actual_regions) - set(CITATION_REGION_LITERAL))}\n"
        f"  dropped: {sorted(set(CITATION_REGION_LITERAL) - set(actual_regions))}"
    )


def test_every_row_is_bound_to_its_own_evidence() -> None:
    """Each row's Target AND its rendered citation text equal the pinned pair.

    This subsumes the per-key quote pin for Part A: swapping which citation key a row
    uses changes the text it renders, so the swap reds. Without it, a row could cite
    another method's grouping as the evidence for its own disposition.
    """
    rows = part_a_rows()
    actual = {r["name"]: (r["target"], r["cite"]) for r in rows}
    assert actual == ROW_CITE_LITERAL, (
        "a row's target or its citation text moved.\n"
        f"  changed: {sorted(k for k in actual if ROW_CITE_LITERAL.get(k) != actual[k])[:10]}\n"
        f"  added:   {sorted(set(actual) - set(ROW_CITE_LITERAL))}\n"
        f"  dropped: {sorted(set(ROW_CITE_LITERAL) - set(actual))}"
    )


# ─────────────────────────────────────────────────────────────────────
# PART A — the table
# ─────────────────────────────────────────────────────────────────────
def test_part_a_covers_exactly_the_public_surface() -> None:
    """One row per public method, and nothing else.

    Expected values come from a fresh AST walk here, so a generator change that drops,
    duplicates or invents a method fails even though `--check` would agree with itself.
    """
    rows = part_a_rows()
    names = [r["name"] for r in rows]

    # 105 -> 39 by #12901 FINAL batch, which PRIVATISED 66 public methods (`def name` ->
    # `def _name`, bodies byte-identical) without re-targeting any of them: 105 - 66 = 39,
    # the count `docs/product/beta-sdk-surface.md` approves (40 target NAMES, of which
    # row 1 is the `Tortoise` class, not a method — hence 39 METHOD rows).
    #
    # The number is an EQUALITY against the artifact, and the AST cross-check on the
    # next line is what makes it more than self-agreement: `public_methods_independently()`
    # walks `tortoise/sdk.py` here, so a generator that drops or invents a row fails even
    # though `--check` would agree with its own wrong answer.
    assert len(rows) == 39, f"Part A has {len(rows)} rows, expected the 39-method surface"
    assert len(set(names)) == len(names), (
        "Part A lists a method twice — `--check` cannot see a duplicated row because the "
        "duplicate is in the constant too"
    )
    assert sorted(names) == sorted(public_methods_independently())


def test_the_whole_mapping_is_pinned() -> None:
    """Every one of the 118 `method → destination` pairs equals the pinned literal.

    The representative-pin test guards group defaults; this guards the exceptions.
    Without it a row can be reassigned to a different target while its citation
    still quotes the ORIGINAL target's sentence — a self-contradicting row that
    passes every substring check.
    """
    actual = {r["name"]: r["target"] for r in part_a_rows()}
    assert actual == TARGETS_LITERAL, (
        "the method → destination mapping moved.\n"
        f"  changed: {sorted(k for k in actual if TARGETS_LITERAL.get(k) != actual[k])}\n"
        f"  added:   {sorted(set(actual) - set(TARGETS_LITERAL))}\n"
        f"  dropped: {sorted(set(TARGETS_LITERAL) - set(actual))}"
    )


def test_no_committed_line_number_citation_exists() -> None:
    """The doc must commit NO `sdk.py:N` offset — the derived fact stays gone (#4813).

    The removed `Source` columns were a committed snapshot of a line offset into a
    MOVING `tortoise/sdk.py`, and the old `test_part_a_line_numbers_point_at_the_right_
    method` re-derived the same offsets from a fresh AST walk of that same moving file.
    So the [doc, generator, test] triple agreed with itself and reddened on any PR that
    inserted a line upstream of a `def` — or was merely behind a main that did. #5125
    and #5189 each regenerated the table and main was stale again within days; the fix
    is to stop committing the fact, not to regenerate it a third time.

    This is the mutation gate for that removal: re-introducing the column, a stray
    `sdk.py:<line>` in prose, or a copied citation anywhere in the artifact all red here.
    A bare `sdk.py` mention with no offset (prose, the Reproduce block) is not a
    citation and stays allowed — the pattern requires the `:<digits>`.
    """
    text = DOC.read_text(encoding="utf-8")
    hits = re.findall(r"sdk\.py:\d+", text)
    assert not hits, (
        "the SDK rename table commits derived `sdk.py:N` line offsets again. They are "
        "facts about a moving source: every sdk.py insertion invalidates them and reds "
        "the gate on correct, unrelated PRs. Derive the offset where it is needed; do "
        f"not commit it (#4813). Found {len(hits)}: {hits[:5]}"
    )


def test_every_target_is_on_the_approved_surface() -> None:
    """The Target column names a target method, or is empty (no destination)."""
    approved = set(targets_independently())
    assert len(approved) == 40, (
        f"parsed {len(approved)} target names from beta-sdk-surface.md, expected 40"
    )
    bad = sorted({r["target"] for r in part_a_rows()} - (approved | {""}))
    assert not bad, f"Part A names destinations that are not on the approved surface: {bad}"


def test_every_citation_still_resolves_in_the_doc_it_names() -> None:
    """A citation is a claim; the quote must still be in the cited doc.

    The generator validates this too, but a mutation that drops that check would leave
    every row pointing at prose that has since been reworded — and `--check` would not
    notice, because both sides are stale together.
    """
    docs = {
        "beta-sdk-surface.md": BETA.read_text(encoding="utf-8"),
        "canonical-sdk-methods.md": CANON.read_text(encoding="utf-8"),
        "canonical-mcp-tools.md": MCP_CANON.read_text(encoding="utf-8"),
    }
    bad = []
    for r in part_a_rows():
        if r["basis"] == "unbacked":
            assert r["cite"] == "—", (
                f"{r['name']}: an unbacked row must not carry a citation"
            )
            continue
        m = CITE_RE.match(r["cite"])
        assert m, f"{r['name']}: unparseable citation cell: {r['cite']!r}"
        doc, quote = m.group(1), m.group(2).replace("\\|", "|")
        assert doc in docs, f"{r['name']}: cites an unknown doc {doc!r}"
        if not _find_quote(docs[doc], quote):
            bad.append(f"{r['name']} → {doc}: {quote[:60]!r}")
    assert not bad, "Part A cites text that is no longer in the cited doc:\n  " + \
                    "\n  ".join(bad)


def test_every_rendered_citation_quote_is_maximal() -> None:
    """Every quote in the RENDERED doc must reach a REGION boundary.

    Re-derived here from the rendered document plus the source docs — the generator's
    own `_maximal` is not imported — so dropping the guard from `_validate` still reds
    here. A quote cut mid-clause can hide the clause that contradicts its row, and a
    substring test cannot see it because a truncated prefix of a real sentence is still
    a real substring. Boundaries: a cell/row `|`, a line end, or the document end. A
    SENTENCE end does NOT qualify: the next sentence is exactly where the contradicting
    clause sits (the journal bullet's `… `diary_read`.` was accepted while the next
    sentence said `live in the MCP server … unlisted until then.`).
    """
    docs = {
        "beta-sdk-surface.md": BETA.read_text(encoding="utf-8"),
        "canonical-sdk-methods.md": CANON.read_text(encoding="utf-8"),
        "canonical-mcp-tools.md": MCP_CANON.read_text(encoding="utf-8"),
    }
    bad = []
    for r in part_a_rows():
        if r["basis"] == "unbacked":
            continue
        m = CITE_RE.match(r["cite"])
        assert m, f"{r['name']}: unparseable citation cell: {r['cite']!r}"
        doc, quote = m.group(1), m.group(2).replace("\\|", "|")
        text = docs[doc]
        found = _find_quote(text, quote)
        assert found, f"{r['name']}: quote is not in {doc}"
        # BOTH edges are checked. The generator's `_maximal` used to check only the
        # right, so a quote could begin mid-cell; and the left edge is exactly where a
        # region that was cut at its start would show. A region must begin at a line
        # start and end at a `|`, a line end, or the document end.
        before_ok = found.start() == 0 or text[found.start() - 1] == "\n"
        after = text[found.end():]
        after_ok = after == "" or after.startswith("\n") or quote.endswith("|")
        if before_ok and after_ok:
            continue
        bad.append(
            f"{r['name']} → begins {text[max(0, found.start()-30):found.start()][-30:]!r}, "
            f"ends …{quote[-50:]!r} continues {after[:50]!r}"
        )
    assert not bad, (
        "citation regions are cut at an edge — the part that was cut is exactly where a "
        "contradiction hides:\n  " + "\n  ".join(bad)
    )


def test_maximal_rejects_a_sentence_boundary_truncation() -> None:
    r"""A quote that stops at a full stop is NOT maximal — the next sentence can bite.

    This is the #4282 w5 defect, replayed on the *rule itself*. `_maximal` used to
    accept a sentence boundary, so `**The journal capability** — `checkpoint`,
    `diary_write`, `diary_read`.` was a legal quote for a `DISCARDED` row while the
    very next sentence — `They are **live in the MCP server** today … **Filed
    post-beta** … and **unlisted** until then.` — said the opposite. The generator's
    `_maximal` IS imported here on purpose: this is a unit test of the rule (the test
    above re-derives the same rule independently, from the rendered doc).
    """
    sys.path.insert(0, str(ROOT))
    from tools import sdk_rename_table as gen

    beta = BETA.read_text(encoding="utf-8")
    first_sentence = ("**The journal capability** — `checkpoint`, `diary_write`, "
                      "`diary_read`.")
    assert first_sentence in beta, "the fixture is stale — the journal bullet changed"
    assert not gen._maximal(first_sentence, beta), (
        "a quote ending at sentence boundary was accepted — the next sentence is "
        "exactly where the contradiction hid"
    )
    full_bullet = beta[beta.index("- **The journal capability**"):].split("\n\n", 1)[0]
    assert gen._maximal(full_bullet, beta), (
        "the widened full bullet (ending at a line end) must be maximal"
    )


def test_the_w8_read_clause_is_present_in_the_evidence() -> None:
    """The w8 row must carry the read/write split the old truncation cut off.

    `get_source_reliability` is the read and the beta row routes reads via
    `list_sources` (which folds into `list_knowledge(kind='source')`); `assess_source`
    and `set_source_tier` were the writes, and #4282 Phase 2 (#11609 lane C) retired
    them into `manage_source_trust` — which is why the write half is now asserted on
    THAT name: the clause has to survive the rename, not just the original row.
    The defect was keeping the target and dropping the clause, so this pins that the
    clause is now IN the quote, not merely that the target moved.
    """
    rows = {r["name"]: r for r in part_a_rows()}
    # ⛔ #12901 FINAL batch privatised `get_source_reliability`, so the READ half has no
    # row left and the clause can no longer be asserted on one. The claim moves to where
    # the evidence now lives and can still be false: the name is a recorded DEPARTURE
    # (a resurrection reds), and the beta W8 region below still carries the read/write
    # split — which is the truncation this test exists to catch. `manage_source_trust`
    # survives and is still asserted in place.
    sys.path.insert(0, str(ROOT))
    from tools.sdk_rename_table import DEPARTED_METHODS

    assert "get_source_reliability" not in rows and (
        "get_source_reliability" in DEPARTED_METHODS), (
        "get_source_reliability is neither a row nor a recorded departure — its w8 "
        "evidence now has no referent at all"
    )
    assert rows["manage_source_trust"]["target"] == "manage_source_trust"
    # The W8 quote that carries the read/write split is the BETA row, and it is the
    # evidence of the one live member left in that group (`get_source_reliability`,
    # asserted above). The canonical W8 row is the WRITE half's home: it must still
    # name the live target and record that the two writes moved into it, which is the
    # claim #11609 has to keep true.
    from tools import sdk_rename_table as gen
    from tools.sdk_rename_table import Region, _derive_region, _doc_text

    doc_name, anchor = gen.CITES["w8"]
    region = _derive_region(_doc_text(doc_name), Region(anchor))
    assert "reads via `list_sources`" in region, (
        f"the beta W8 row dropped the read clause — the truncation is back:\n{region}"
    )
    canonical_doc, canonical_anchor = (gen.TENSION_CITES or {})["t_w8"]
    canonical = _derive_region(_doc_text(canonical_doc), Region(canonical_anchor))
    assert "`manage_source_trust`" in canonical, (
        f"the canonical W8 row no longer names the write target:\n{canonical}"
    )
    assert "`assess_source`" in canonical and "`set_source_tier`" in canonical, (
        "the canonical W8 row no longer records which writes were retired into it — "
        f"the retirement is then invisible to every reader of this document:\n{canonical}"
    )


def test_the_axes_are_consistent_with_the_declared_vocabulary() -> None:
    """The three axes + delete instruction are a DECLARED combination, never ad hoc.

    `config/disposition-vocabulary.yml` is the oracle here, not the generator: the
    rendered cells must match one of its `dispositions` combinations. This is what stops
    the flat enum from creeping back — a mutation that gave an `unbacked` row a
    visibility, or an `unlisted` row a `delete`, would no longer be a declared combo.
    """
    import yaml

    vocab = yaml.safe_load(
        (ROOT / "config" / "disposition-vocabulary.yml").read_text(encoding="utf-8")
    )
    combos = {
        (spec.get("lifecycle") or "", spec.get("visibility") or "",
         spec.get("delete") or "")
        for spec in vocab["dispositions"].values()
    }

    def norm(cell: str) -> str:
        return "" if cell == "—" else cell

    for r in part_a_rows():
        axes = (norm(r["lifecycle"]), norm(r["visibility"]), norm(r["delete"]))
        assert axes in combos, (
            f"{r['name']}: axes {axes} are not a declared disposition combination"
        )
        if r["basis"] == "unbacked":
            assert r["target"] == "" and axes == ("", "", ""), (
                f"{r['name']}: an unbacked row must state no destination and no axis"
            )
        if r["basis"] == "contested":
            assert r["target"] == "", f"{r['name']}: a contested row states no destination"


def test_the_em_dash_caveat_states_the_cells_the_declaration_leaves_unstaked() -> None:
    """The legend's `—` caveat must claim exactly the cells the DECLARATION leaves null.

    The sentence it replaced said a `—` marks "an `unbacked` or `contested` row", and the
    prose test above pinned it VERBATIM — so the pin held the wording still while the
    wording contradicted the rendering: `contested` states `basis: contested` and
    `delete: retain`, so only its `Lifecycle` and `Visibility` cells render `—`. A
    wording pin cannot catch that, and did not. This derives the unstaked cells from
    `config/disposition-vocabulary.yml` and requires the rendered claim to name exactly
    them, so the caveat is checked against the file that decides it rather than against
    what someone last typed (#4722).
    """
    vocab = _vocabulary_doc()
    # The three axes the legend renders as cells a `—` can occupy. `Basis` is not one:
    # a row's basis is declared by its disposition or computed from its citation, so it
    # always carries an evidence value. The clauses below must claim these three axes
    # and NO others — including not `Basis`, which is the over-statement that was filed.
    state_axes = ("lifecycle", "visibility", "delete")
    expected = {
        spec.get("basis", key.lower()): {
            a.capitalize() for a in state_axes if spec.get(a) is None
        }
        for key, spec in vocab["dispositions"].items()
    }
    expected = {name: cells for name, cells in expected.items() if cells}
    assert expected, (
        "no disposition leaves an axis unstaked — the caveat describes nothing and this "
        "check is inert"
    )
    claimed = {
        name: set(re.findall(r"`([A-Za-z_]+)`", cells))
        for name, cells in re.findall(r"`([a-z_]+)` leaves ([^;(]+)", _doc())
    }
    assert claimed == expected, (
        "the `—` caveat does not match what the declaration leaves unstaked:\n"
        f"  caveat claims: {claimed}\n  declaration:   {expected}"
    )
    assert "`Basis` is never `—`" in _doc(), (
        "the caveat no longer states that the `Basis` cell never renders `—`"
    )
    assert all(r["basis"] != "—" for r in part_a_rows()), (
        "a row renders `—` in its `Basis` cell — the caveat's claim is now false"
    )


def test_the_axes_are_pinned() -> None:
    """Every row's lifecycle/visibility/basis/delete cells equal the pinned literal.

    The Target pin guards the destination; this guards the three axes and the delete
    instruction, which are what replaced the old flat enum. Without it a row could keep
    its target and silently flip `retain` to `delete`.
    """
    actual = {
        r["name"]: (r["lifecycle"], r["visibility"], r["basis"], r["delete"])
        for r in part_a_rows()
    }
    assert actual == AXES_LITERAL, (
        "a row's axes moved.\n"
        f"  changed: {sorted(k for k in actual if AXES_LITERAL.get(k) != actual[k])[:10]}\n"
        f"  added:   {sorted(set(actual) - set(AXES_LITERAL))}\n"
        f"  dropped: {sorted(set(AXES_LITERAL) - set(actual))}"
    )


def test_every_stated_row_names_its_method_in_the_quote() -> None:
    """A `stated` row must be backed by a quote that actually NAMES the method.

    The Basis legend defines `stated` as "the cited quote names this method". That was
    a hand-authored property (`named`, a frozenset beside each citation) rather than a
    computed one, and three rows contradicted their own legend while every other test
    stayed green: `delete_entity` cited a `W12` row that named only `delete`;
    `graph_set_recording` and `list_sources` cited prose that named no method at all.
    `basis` is now computed from the quote (`_names`), and THIS test is the independent
    check — it re-parses the rendered document and re-derives the invariant, so a
    regression that reintroduces an authored basis reds here even if `--check` agrees
    with itself. Method names are matched on token boundaries: `delete` appears inside
    `delete_entity`, so a substring test would pass the very row this test exists for.
    """
    bad = []
    for r in part_a_rows():
        if r["basis"] != "stated":
            continue
        m = CITE_RE.match(r["cite"])
        assert m, f"{r['name']}: a stated row has an unparseable citation: {r['cite']!r}"
        quote = m.group(2).replace("\\|", "|")
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(r['name'])}(?![A-Za-z0-9_])",
                         quote):
            bad.append(f"{r['name']} → {quote[:70]!r}")
    assert not bad, (
        "rows render Basis=stated but their quoted evidence does not name the method, "
        "contradicting the Basis legend:\n  " + "\n  ".join(bad)
    )


def test_the_resolved_partition_never_emits_the_wildcard_group() -> None:
    """`W16` is the canonical doc's wildcard spelling of N1–N6; it has no own members."""
    groups = {r["group"] for r in part_a_rows()}
    assert "W16" not in groups, (
        "a row carries group W16 — its members are wildcards that duplicate N1–N6, so the "
        "partition must resolve each method to its family group"
    )
    assert groups <= {f"R{i}" for i in range(1, 10)} | {f"W{i}" for i in range(1, 18)} \
        | {f"N{i}" for i in range(1, 7)} | {"ARCHIVE"}


# ─────────────────────────────────────────────────────────────────────
# THE PROSE COUNTS — every one is a claim
# ─────────────────────────────────────────────────────────────────────
def test_prose_counts_are_the_literals_the_doc_claims() -> None:
    text = DOC.read_text(encoding="utf-8")
    # Digit-BOUNDED, not substring: `"124 public methods" in text` also passes when the
    # render produces `1124 public methods`, so the pin did not hold the number.
    # ⛔ #12901 FINAL batch: the surface these counts describe is now the APPROVED one —
    # 39 methods, every one of them already a target — so the migration counts collapse
    # to "nothing left to migrate". That is the truth, not a loosening: each number is
    # still pinned, and each one that moved is pinned at its NEW value (not dropped),
    # so an edit that changes any of them still reds here. The class this file exists
    # for — a prose count that drifts from the artifact — is unchanged.
    for pattern in (
        r"(?<![\d])39 public methods",
        r"(?<![\d])40 target methods",

        r"(?<![\d])0 of the 39 are renames",
        r"\*\*39\*\* are already targets \(unchanged\)",
        r"\*\*0\*\* are discarded with a rationale \(lifecycle `removed` · "
        r"visibility `internal` · delete `delete`\)",
        r"\*\*0\*\* are live but \*\*unlisted\*\* \(visibility `unlisted` — NOT deleted\)",
        r"\*\*0\*\* is \*\*relocated\*\* out of the product SDK \(visibility `internal`\)",
        r"\*\*0\*\* are \*\*contested\*\* \(the docs name conflicting destinations\)",
        r"\*\*0\*\* have no destination",

        r"only \*\*39\*\* of them exist on `TortoiseSDK` today",
        r"\*\*1\*\* are Phase 2 work",
    ):
        assert re.search(pattern, text), f"the headline no longer says {pattern!r}"


def test_the_unread_cells_and_the_row_ordinals_are_pinned() -> None:
    """Cells that render facts but were read by no test, plus Part A's numbering.

    Each of these was mutable with the whole suite green: the ordinals could become
    `100, 101, …`, C1's status cell could state the opposite of its own heading, and
    C4's referent could name a method that does not exist. A cell that states a fact is
    a claim; unread, it is a claim that can be false. (C2's own Reason column
    is pinned separately, in `test_part_c2_reasons_are_read`.)
    """
    text = DOC.read_text(encoding="utf-8")
    part_a = text.split("## Part A")[1].split("## Part B")[0]
    ordinals = [int(m) for m in re.findall(r"^\| (\d+) \|", part_a, re.M)]
    # #12901 FINAL batch: Part A carries one row per LIVE public method, and the surface
    # is the approved 39 — so the ordinals run 1..39. The pin is still an EQUALITY over
    # the whole list: an ordinal that skips, repeats or renumbers still reds.
    assert ordinals == list(range(1, 40)), (
        f"Part A's row ordinals are {ordinals[:5]}…{ordinals[-2:]}, expected 1..39"
    )
    c1 = text.split("### C1")[1].split("### C2")[0]

    assert c1.count("| no `def` on `TortoiseSDK` today |") == 1, (
        "C1's status column no longer repeats its one true statement on its one row"
    )
    c4 = text.split("### C4")[1].split("### C5")[0]
    for name, referent in (
        ("stale", "`stale_points`"),
        ("count_memory_graphs", "`list_memory_graphs`"),
        ("set_memory_graph_name", "`update_memory_graph`"),
        ("set_memory_graph_backend", "**none**"),
        ("index_sources", "`index_directory`"),
        ("withdraw_knowledge", "**none**"),
    ):
        assert re.search(rf"^\| `{name}` \| {re.escape(referent)} \|", c4, re.M), (
            f"C4's referent for {name} is no longer {referent}"
        )

    rows = part_a_rows()
    # The old flat enum is gone: a row is now classified by its AXES, so these counts are
    # read off lifecycle/visibility/delete rather than a single token. The UNCHANGED
    # rows carry their own name as the target (they are already on the target surface).

    # 13 -> 16 by #11609 Phase 2: the three targets that gained a `def` are their own
    # destination, so each contributes one UNCHANGED row.
    assert sum(1 for r in rows if r["target"] == r["name"]) == 39
    # ⛔ #12901 FINAL batch: EVERY row is now an approved target, so the four
    # "this row is not a clean target" classes are all empty — the last three
    # `removed`+`delete` rows (`reconcile_sessions`, `ulid`, `org_create`) and the one
    # `internal`+`retain` row were privatised with their bodies, and the two `unbacked`
    # rows became targets (`invalidate_point` → `update_knowledge`, `retract_point` →
    # `delete_knowledge`). The counts are still PINNED at their new value rather than
    # deleted: the property each one guards ("no row is left without a destination")
    # remains checkable, and a future row that classifies this way reds here.
    assert sum(1 for r in rows if r["lifecycle"] == "removed"
               and r["delete"] == "delete") == 0
    assert sum(1 for r in rows if r["visibility"] == "unlisted") == 0
    assert sum(1 for r in rows if r["visibility"] == "internal"
               and r["delete"] == "retain") == 0
    assert sum(1 for r in rows if r["basis"] == "unbacked") == 0
    assert sum(1 for r in rows if r["basis"] == "contested") == 0
    # The contested rows of the old enum are now the C6 FOLD record: each names a
    # destination and the authority for it, so a re-classification cannot silently
    # revert to "no destination". The names are pinned here. `list_drafts` is no longer
    # one of them — the method was deleted (#4282), so it has no row to fold.
    c6 = _section("C6 — the lifecycle/confidence fold (the former `CONTESTED` rows)")
    fold = dict(re.findall(r"^\| `([a-z_][a-z0-9_]*)` \| `([a-z_][a-z0-9_]*)` \| ", c6, re.M))
    # ⛔ #12901 FINAL batch: both folded names (`promote_point`, `set_point_baseline`)
    # were PRIVATISED, so neither has a Part A row to compare against — but the fold is
    # the RECORD of where that capability went, and it is deliberately kept (the
    # generator's `C6_FOLD` still renders both rows; `_validate_rows` exempts a departed
    # name from the Part A comparison instead of deleting the entry). So the expectation
    # does NOT move: deleting these rows would delete the answer to "what absorbs the
    # draft-promotion and baseline setters?", which is the whole point of the record.
    assert fold == {
        "promote_point": "update_knowledge",
        "set_point_baseline": "update_knowledge",
    }, f"C6's fold record changed: {fold}"


def test_part_a_rows_are_well_formed_markdown() -> None:
    r"""Every Part A row must carry exactly 9 cells when split on UNESCAPED pipes.

    The citation column quotes markdown table rows, so their `|` must be escaped as
    `\|` — otherwise the row silently grows extra columns and the quoted evidence
    renders as table syntax. Nothing else in the suite can see that: the row regex is
    greedy to the final pipe, so a broken table still parses and still round-trips.
    """
    bad = []
    for line in _section("Part A — every public method and its migration row").splitlines():
        if not re.match(r"^\| \d+ \| ", line):
            continue
        cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
        if len(cells) != 9:
            bad.append((line[:80], len(cells)))
    assert not bad, (
        "Part A rows have the wrong number of markdown cells (escaped pipes are "
        f"required in the citation column): {bad}"
    )


def test_group_column_matches_the_canonical_inventory() -> None:
    """Each row's Group must be the canonical group that names the method.

    Expected values come from a fresh parse of `canonical-sdk-methods.md` here.
    `W16` is the doc's wildcard spelling of N1–N6, so it contributes no distinct
    member. ⛔ The `backfill_v25` -> ARCHIVE assignment this oracle used to add is GONE:
    `#12901` wave 1 retired `backfill_v25`, the only method that ever took the
    generator's `ARCHIVE` default, so every live method is now grouped by the canonical
    doc itself and the group set is exactly the doc's (`test_every_group_has_a_pinned_
    representative` holds the two-way equality).
    """
    group_of = {m: g for g, ms in canonical_groups_independently().items() for m in ms}
    wrong = {
        r["name"]: (r["group"], group_of.get(r["name"]))
        for r in part_a_rows() if r["group"] != group_of.get(r["name"])
    }
    assert not wrong, f"Part A's Group column disagrees with the inventory: {wrong}"


def test_part_b_counts_match_the_rows_they_list() -> None:
    """Part B's counts must equal the members it lists, and the total must be 124."""
    rows = []
    total = None
    for line in _section("Part B — destination counts").splitlines():
        if not line.startswith("|") or "---" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 3:
            continue
        dest, names, count = cells
        if not count.strip("*").isdigit():
            continue  # the header row: `| Destination | Current methods | Count |`
        if dest.startswith("**total**"):
            total = int(count.strip("*"))
            continue
        rows.append((dest.strip("`"), re.findall(r"`([a-z_][a-z0-9_]*)`", names),
                     int(count)))
    assert rows, "parsed no Part B rows"
    # #12901 FINAL batch: one destination row per surviving method (39). Both the total
    # AND the induced sum below are pinned, so a row dropped from the table still reds
    # even though the total would otherwise be the only witness.
    assert total == 39, f"Part B's total row says {total}, expected 39"
    bad = [(d, len(ms), c) for d, ms, c in rows if len(ms) != c]
    assert not bad, f"Part B counts disagree with the members listed: {bad}"
    assert sum(c for _, _, c in rows) == total, (
        f"Part B's rows sum to {sum(c for _, _, c in rows)} but its total says {total}"
    )

    by_target: dict[str, set[str]] = {}
    for r in part_a_rows():
        by_target.setdefault(row_destination(r), set()).add(r["name"])
    assert {d: set(ms) for d, ms, _ in rows} == by_target, (
        "Part B and Part A disagree about which methods reach each destination"
    )


def test_basis_split_is_the_literal() -> None:
    """`derived` is the 14 rows backed only by a wildcard/namespace statement.

    `stated` vs `derived` is the column that says *how strongly* a mapping is backed.
    A mutation that forces every row to `stated` leaves every other test green, so
    the split is pinned here by name.
    """
    def by_basis(basis: str) -> set[str]:
        return {r["name"] for r in part_a_rows() if r["basis"] == basis}

    # ⛔ #12901 FINAL batch re-cut: 23 rows are `derived`, 16 are `stated`.
    #   * `stated` = a beta collapse sentence names this destination explicitly
    #     (the eleven `UNCHANGED` targets the beta doc lists by name, plus the
    #     memory-graph and query verbs its groups name verbatim);
    #   * `derived` = the method IS its own destination and no sentence needs to name
    #     it, so the beta preamble is the only statement that does.
    # The two names below are the OLD union minus the 66 privatised rows; nothing was
    # reclassified, so this is a re-cut of a literal, not a relaxed threshold. Both
    # halves are pinned by NAME, and the `unbacked`/`contested` classes are pinned as
    # empty (in `test_the_axes_are_pinned`), so forcing every row to one basis reds.
    assert by_basis("derived") == {
        "add_member", "adjust_relationship", "check_connection", "create_key",
        "create_memory_graph", "delete_knowledge", "delete_memory_graph",
        "index_sources_from_directory", "link_entities", "list_keys", "list_members",
        "manage_source_trust", "mine_knowledge_from_directory",
        "mine_knowledge_from_session", "record_decision", "refresh_confidence",
        "register_source", "remove_member", "revoke_key", "supersede_knowledge",
        "update_knowledge", "write_knowledge_batch", "write_question",
    }, f"the `derived` half moved: {sorted(by_basis('derived'))}"
    assert by_basis("stated") == {
        "approve_merge", "check_confidence", "close", "create_entity",
        "explore_connections", "get_entity", "get_historical_knowledge",
        "get_organisation_account", "graph_overview", "list_knowledge",
        "list_memory_graphs", "poll_events", "restore_memory_graph",
        "review_link_candidates", "search_knowledge", "update_memory_graph",
    }, f"the `stated` half moved: {sorted(by_basis('stated'))}"
    assert by_basis("derived") | by_basis("stated") == {
        r["name"] for r in part_a_rows()
    }, "a row carries a basis that is neither `derived` nor `stated`"


def test_part_c1_lists_exactly_the_targets_with_no_def() -> None:
    """C1 is the finding Part A exists to produce; it must not empty itself silently.

    Expected values are recomputed here from the beta doc + a fresh AST walk.
    """
    expected = set(targets_independently()) - set(public_methods_independently())

    assert len(expected) == 1
    listed = set(_first_column(_section("C1 — target methods with no `def` on `TortoiseSDK`")))
    assert listed == expected, (
        "Part C1 does not list exactly the target methods with no `def`.\n"
        f"  listed but has a def: {sorted(listed - expected)}\n"
        f"  missing from C1 ({len(expected - listed)}): {sorted(expected - listed)}"
    )


def test_part_c2_is_exactly_the_unbacked_rows() -> None:
    """C2 lists exactly the live unbacked rows — and says so when there are none.

    A mutation that makes the section render "None." while rows DO exist would leave the
    tests above green, so the empty marker is checked on both sides: the listed set must
    equal the derived one, AND the section must state which case it is in. The one thing
    a pass is not allowed to be is silent.

    #12901 FINAL batch: the last two unbacked rows (`org_create`, `compute_reputation`)
    were PRIVATISED, so no live row is unbacked and the list is empty — pinned at empty
    rather than deleted, and cross-checked against the retirement record below so the
    names cannot vanish from history with the section.
    """
    section = _section("C2 — rows with NO doc backing")
    listed = set(_first_column(section))
    unbacked_in_table = {r["name"] for r in part_a_rows() if r["basis"] == "unbacked"}
    assert listed == unbacked_in_table, (
        f"C2 lists {sorted(listed)} but the table has {sorted(unbacked_in_table)} unbacked"
    )
    assert listed == set(), (
        f"C2 lists unbacked rows again ({sorted(listed)}) — pin the new set deliberately"
    )
    assert "None." in section, (
        "C2 emptied itself without stating it — an empty section and a missing section "
        "must not look alike"
    )
    # The emptiness is a RETIREMENT fact, not a resolution: both names must still be
    # recorded as departed, so deleting the C2 rows cannot delete the history either.
    sys.path.insert(0, str(ROOT))
    from tools.sdk_rename_table import DEPARTED_METHODS

    for name in ("org_create", "compute_reputation"):
        assert name in DEPARTED_METHODS, (
            f"{name} is neither an unbacked row nor a recorded departure — its "
            "capability now has no record at all"
        )


def test_part_c2_reasons_are_read() -> None:
    """C2's Reason column was rendered but read by no test.

    The finding *is* the reason: a reason that drifts from its finding is a false claim
    nothing else in the suite can see. The reasons are pinned literally here; the names
    are checked against a fresh AST walk. C2 no longer carries a `Source` line-offset
    column — the offset was the row's own key under another name, and committing it
    coupled the doc to `sdk.py` line movement (#4813; see
    `test_no_committed_line_number_citation_exists`).
    """
    sys.path.insert(0, str(ROOT))
    from tools.sdk_rename_table import UNBACKED_REASON

    section = _section("C2 — rows with NO doc backing")
    rows = re.findall(r"^\| `([a-z_][a-z0-9_]*)` \| (.*) \|$", section, re.M)
    parsed = {n: reason for n, reason in rows}
    # #12901 FINAL batch privatised both former unbacked rows, so the section renders
    # its empty marker and the reason COLUMN has nothing to carry. The pin therefore
    # moves to the two facts that still exist and can still be false:
    #   1. no row renders without a reason (the mechanism below cannot go vacuous), and
    #   2. the reason TEXT for a departed unbacked name is still held in the generator's
    #      record — a capability that had no destination must keep its explanation even
    #      after it leaves the surface, or the finding is silently deleted with the row.
    assert parsed == {}, f"C2 renders rows again — pin their reasons deliberately:\n  {parsed}"
    assert "None." in section, "C2 emptied itself without stating it"
    # The reason TEXT is pinned LITERALLY (the test's own snapshot, not a value read
    # back out of the artifact) because C2 no longer renders it: this is the only place
    # left that can hold it, and a capability that had no destination must keep its
    # explanation after it leaves the surface.
    assert UNBACKED_REASON == {
        "org_create": (
            "No target method creates an organisation account. The tenancy block reads "
            "one (`get_organisation_account`) and files account *closure* as a console "
            "operation, but no row covers creation."
        ),
        "compute_reputation": (
            "The canonical `stabilize_beliefs` group lists it, but that group's beta "
            "target is `refresh_confidence` — “Recompute confidence after changes”. "
            "Reputation scoring is not confidence recomputation, and no other target "
            "absorbs it."
        ),
    }, f"the unbacked REASON record changed:\n  {UNBACKED_REASON}"
    # A live unbacked row must always carry a written reason, so the render path stays
    # exercised even while the set is empty.
    live_unbacked = {r["name"] for r in part_a_rows() if r["basis"] == "unbacked"}
    assert all(m in UNBACKED_REASON for m in live_unbacked), (
        f"a live unbacked row has no reason: {sorted(live_unbacked - set(UNBACKED_REASON))}"
    )


def test_part_c4_lists_the_doc_code_name_mismatches() -> None:
    """Six names the docs use that are not `def`s, two with no referent at all."""
    section = _section("C4 — names the disposition docs use that are NOT SDK methods")
    names = re.findall(r"^\| `([a-z_][a-z0-9_]*)` \|", section, re.M)
    assert set(names) == {
        "stale", "count_memory_graphs", "set_memory_graph_name",
        "set_memory_graph_backend", "index_sources", "withdraw_knowledge",
    }
    public = set(public_methods_independently())
    assert not (set(names) & public), (
        "a C4 'phantom' is now a real method — the finding is resolved and the row must go"
    )
    no_referent = re.findall(r"^\| `[a-z_]+` \| \*\*none\*\* \|", section, re.M)
    assert len(no_referent) == 2, (
        "exactly two of the doc's names have no referent: `set_memory_graph_backend` and "
        "`withdraw_knowledge`"
    )


def test_load_bearing_mappings_are_literal() -> None:
    """A handful of rows pinned by hand — the ones a rename must not silently reverse."""
    got = {r["name"]: r["target"] for r in part_a_rows()}
    # ⛔ #12901 FINAL batch: the load-bearing list SPLITS. Twenty-three of these were
    # the names a caller greps for, and 17 of them were privatised — their rows are gone,
    # so a "must not be re-pointed" pin has nothing left to guard. A pin that keeps
    # asserting a destination for a method with no row is a pin on a claim the artifact
    # no longer makes; the guard that DOES still bind is the opposite one — the name must
    # not return to the public surface, and it must be recorded as departed (so nothing
    # can quietly re-add it with a different destination).
    live_expected = {
        "close": "close",
        # Rows where the two docs disagree, or a capricious rewrite is easy.
        "get_historical_knowledge": "get_historical_knowledge",
        "write_question": "write_question",
        "record_decision": "record_decision",
        "supersede_knowledge": "supersede_knowledge",
        "list_memory_graphs": "list_memory_graphs",
    }
    departed_expected = {
        "create_point", "create_operator", "create_event", "get_point", "ingest",
        "recall_state", "promote_point", "mitigate_operator", "compute_confidence",
        "retract_point", "dream", "tortoise_fts_query", "test_guard", "recall_subgraph",
        "supersede_point", "invalidate_point", "list_batches",
    }
    assert set(live_expected) <= set(got), (
        f"missing rows: {sorted(set(live_expected) - set(got))}"
    )
    wrong = {k: (got[k], v) for k, v in live_expected.items() if got[k] != v}
    assert not wrong, f"load-bearing mappings changed: {wrong}"

    sys.path.insert(0, str(ROOT))
    from tools.sdk_rename_table import DEPARTED_METHODS

    resurrected = sorted(set(departed_expected) & set(got))
    assert not resurrected, (
        f"a privatised load-bearing method is back on the public surface: {resurrected} "
        "— re-exposing one of these is a surface change, not a rename-table fix"
    )
    unrecorded = sorted(set(departed_expected) - DEPARTED_METHODS)
    assert not unrecorded, (
        f"a load-bearing method is neither a row nor a recorded departure: {unrecorded} "
        "— its capability now has no record at all"
    )


def test_every_group_has_a_pinned_representative() -> None:
    """One non-overridden member per canonical group, pinned by target.

    A mutation that flips a whole group's default target changes every one of its
    un-overridden members at once — the readable load-bearing list above only covers
    the names a caller is most likely to grep for, so it can miss a group whose
    members are all "quiet". This closes that hole for every group in the partition.
    """
    got = {r["name"]: r["target"] for r in part_a_rows()}
    # ⛔ #12901 FINAL batch re-cut. SIX groups have no live member and their pin cannot be
    # "this member maps to this target" — there is no member and no row. They move to
    # `emptied` below, where the pin is the fact that survives: the group IS empty, which
    # is what §C5 reports. ⛔ FIVE OF THE SIX PREDATE THIS BATCH, and NOT for one reason —
    # so do not compress them into one: W6 and W7 lost their only member to `#4282`
    # (`capture_session` retired, `commit_session` deleted, 2026-10-27); N5 and N6 lost
    # their whole membership to `#12901`'s WAVE 2 (`invitation_list` and
    # `signup_token_lookup` privatised, 2026-11-16, `archive/sdk-methods/12901-wave-2/`);
    # W16 never had members of its own at all — it is the canonical doc's WILDCARD spelling
    # of N1–N6, so nothing could be deleted from it. This batch's only contribution is R9
    # (`list_batch`/`list_batches` privatised while the doc still NAMES both members — a
    # different emptiness from the other five, and the one the earlier `unfilled`
    # computation missed). ⛔ An earlier cut of this comment said "ten representatives were
    # privatised, so TEN groups have no live member" (refuted by the `emptied` literal
    # below, which holds six), and the cut after it attributed all five inherited groups to
    # `#4282`; both were record defects found by the #13899 re-cut review, P2. The count
    # that matters here is GROUPS, it is six, and the reasons are three.
    # Nothing was dropped: every group in the partition is still pinned to exactly one of
    # the two sets, and the two-way closure at the end still reds on a group that escapes
    # both.
    representatives = {
        # Every entry below is a group whose LIVE member set is non-empty, pinned to the
        # representative that was already the pin where it survived, else to the one
        # member that did. All 26 live groups are covered — the two-way closure at the
        # end of this test is what forbids a group being skipped.
        "N1": ("get_organisation_account", "get_organisation_account"),
        "N2": ("list_memory_graphs", "list_memory_graphs"),
        "N3": ("list_members", "list_members"),
        "N4": ("list_keys", "list_keys"),
        "R1": ("search_knowledge", "search_knowledge"),
        "R2": ("list_knowledge", "list_knowledge"),
        "R3": ("check_confidence", "check_confidence"),
        "R4": ("get_entity", "get_entity"),
        "R5": ("explore_connections", "explore_connections"),
        "R6": ("graph_overview", "graph_overview"),
        "R7": ("review_link_candidates", "review_link_candidates"),
        "R8": ("poll_events", "poll_events"),
        "W1": ("create_entity", "create_entity"),
        "W2": ("write_knowledge_batch", "write_knowledge_batch"),
        "W3": ("register_source", "register_source"),
        "W4": ("index_sources_from_directory", "index_sources_from_directory"),
        "W5": ("mine_knowledge_from_session", "mine_knowledge_from_session"),
        "W8": ("manage_source_trust", "manage_source_trust"),
        "W9": ("link_entities", "link_entities"),
        # W10's representative moves with its members: `file_human_approval` retired
        # (#11609 Phase 2) into `record_decision`, which is now a public `def` and the
        # group's default target — the clearest non-ambiguous pin the group has.
        "W10": ("record_decision", "record_decision"),
        "W11": ("supersede_knowledge", "supersede_knowledge"),
        "W12": ("delete_knowledge", "delete_knowledge"),
        "W13": ("refresh_confidence", "refresh_confidence"),
        "W14": ("approve_merge", "approve_merge"),
        "W15": ("adjust_relationship", "adjust_relationship"),
        "W17": ("close", "close"),
    }
    wrong = {
        g: (got.get(m), want) for g, (m, want) in representatives.items()
        if got.get(m) != want
    }
    assert not wrong, f"a group's default target changed: {wrong}"

    # The groups whose representative left the surface (#12901 FINAL batch). The pin is
    # two-way: each named member must be ABSENT from Part A (a resurrection reds), and
    # each group must therefore be one of the ones §C5 reports as having no live member.
    # The six groups with NO live member left after the #12901 FINAL batch. The pin is
    # two-way: each must be ABSENT from Part A (a resurrection reds), and each must be
    # reported by §C5 (an unreported empty group reds). R9 is the one the batch created
    # and the section did not name until `unfilled` was computed over live members
    # instead of over the canonical doc's member cells — the section's own prose
    # promises "a group with no live member", so the gap was the render, not the claim.
    emptied = {"N5", "N6", "R9", "W6", "W7", "W16"}
    partition = canonical_groups_independently()
    populated = {g for g, members in partition.items() if any(m in got for m in members)}
    assert set(representatives) == populated, (
        "the representative pins and the live group set disagree: "
        f"unpinned {sorted(populated - set(representatives))}, "
        f"stale {sorted(set(representatives) - populated)}"
    )
    assert set(representatives) | emptied == set(partition), (
        "the partition's group set changed — a group left Part A or a new one appeared"
    )
    c5_emptied = set(re.findall(
        r"`([RWN]\d+)`", _section("C5 — canonical groups with no live member")))
    not_reported = sorted(emptied - c5_emptied)
    assert not not_reported, (
        f"a group has no live member but §C5 does not report it: {not_reported} — the "
        "emptiness finding and the representative pin disagree"
    )


# ─────────────────────────────────────────────────────────────────────
# THE GENERATOR MUST FAIL, NOT PAPER OVER
# ─────────────────────────────────────────────────────────────────────
def test_validate_rejects_an_unmapped_method(generator_module) -> None:
    """A public method with no disposition must FAIL the build."""
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites.update(generator_module.TENSION_CITES)
    cites.update(generator_module.PHANTOM_CITES)
    assert generator_module._validate(methods, groups, targets, cites) == []

    methods["a_brand_new_method"] = 99999
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("UNMAPPED public method" in e and "a_brand_new_method" in e for e in errs), (
        f"a method with no map entry did not fail the build: {errs}"
    )


def test_validate_rejects_a_resolved_phantom(generator_module) -> None:
    """If a doc's phantom name becomes a real method, the build must fail."""
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites.update(generator_module.TENSION_CITES)
    cites.update(generator_module.PHANTOM_CITES)

    methods["set_memory_graph_backend"] = 88888
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("PHANTOM RESOLVED" in e for e in errs), (
        f"a resolved phantom did not fail the build: {errs}"
    )


def test_validate_rejects_a_drifted_citation(generator_module) -> None:
    """A citation whose quote is no longer in its doc must FAIL the build."""
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites["drift"] = ("beta-sdk-surface.md", "this sentence is in no doc at all")
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("CITATION DRIFT" in e and "drift" in e for e in errs), (
        f"a drifted citation did not fail the build: {errs}"
    )


def test_a_truncated_anchor_cannot_shorten_the_region() -> None:
    r"""P1-1: the anchor only LOCATES; the region is EXTRACTED whole.

    The w8 defect was a quote cut at an inner cell boundary (`| 3 |`), dropping
    "; reads via `list_sources`"; the journal defect was a quote cut at a source LINE
    WRAP, dropping "Filed post-beta … unlisted until then." Under the region design
    those same truncated anchors derive the WHOLE row / WHOLE bullet, so the dropped
    clause is restored by construction. There is no authored extent left to cut — which
    is why this is a positive guarantee rather than a check that can have a hole.
    """
    sys.path.insert(0, str(ROOT))
    from tools.sdk_rename_table import Region, _derive_region

    beta = BETA.read_text(encoding="utf-8")

    # P1-1b: a row anchor truncated at an inner cell boundary.
    cell_truncated = ("| `assess_source`, `set_source_tier`, `get_source_reliability` "
                      "| 3 |")
    assert cell_truncated in beta, "the fixture is stale — the w8 row changed"
    assert cell_truncated.endswith("|")
    region = _derive_region(beta, Region(cell_truncated))
    assert region.endswith("|") and "reads via `list_sources`" in region, (
        "a cell-truncated row anchor did not derive the whole row — the read clause "
        "is gone, which is exactly the w8 truncation"
    )

    # P1-1a: a bullet anchor truncated at a source line wrap.
    bullet_anchor = "- **The journal capability**"
    full_bullet = _derive_region(beta, Region(bullet_anchor))
    assert "Post-beta" in full_bullet and "unlisted" in full_bullet
    line_wrapped = (
        "- **The journal capability** — `checkpoint`, `diary_write`, `diary_read`. "
        "They arrived in the\n  **initial codebase commit** (`a02ab48c7`) with no "
        "design record, and their `wing` / `room`\n  parameters appear **nowhere in "
        "`docs/ONTOLOGY.md`**. They are **live in the MCP server**"
    )
    assert line_wrapped in beta, "the fixture is stale — the journal bullet changed"
    assert line_wrapped.endswith("server**")
    assert _derive_region(beta, Region(line_wrapped)) == full_bullet, (
        "a line-wrap-truncated bullet anchor derived something shorter than the whole "
        "bullet — the truncation survived"
    )


def test_a_region_that_cannot_be_rendered_whole_is_refused(generator_module) -> None:
    r"""A row anchor that does not resolve to a table row must be REFUSED, not cut.

    The derivation returns the whole region or raises — never a prefix and never a
    silently-shortened region. `_maximal` is the secondary tripwire for the derived
    text; both edges are asserted here on the rule itself.
    """
    from tools.sdk_rename_table import Region, _derive_region

    beta = BETA.read_text(encoding="utf-8")
    # A `|`-terminated anchor that resolves into a non-table line cannot be a row.
    with pytest.raises(ValueError):
        _derive_region("this line is prose, not a table |\n", Region("prose, not a table |"))
    # An absent anchor raises rather than returning the anchor text.
    with pytest.raises(KeyError):
        _derive_region(beta, Region("an anchor that is in no doc at all |"))
    # `_maximal` rejects EITHER edge being cut.
    full_row = "| `ulid` | 1 | A ULID generator. Not a memory operation. |"
    assert generator_module._maximal(full_row, beta)
    assert not generator_module._maximal(full_row[:-1], beta), (
        "a right-truncated row was accepted — the right edge must be a boundary"
    )
    assert not generator_module._maximal("ULID generator. Not a memory operation. |",
                                         beta), (
        "a left-truncated row was accepted — the left edge must begin at a line start"
    )


def test_validate_rejects_an_ambiguous_anchor(generator_module) -> None:
    """An anchor that locates more than one region locates NOTHING — refuse it.

    `quote in text` could never see this: a common token was fine as long as it was a
    substring. A region locator must resolve to exactly one region.
    """
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites.update(generator_module.TENSION_CITES)
    cites.update(generator_module.PHANTOM_CITES)
    assert generator_module._validate(methods, groups, targets, cites) == []

    cites["ambiguous"] = ("beta-sdk-surface.md", "create_entity")
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("AMBIGUOUS CITATION ANCHOR" in e and "ambiguous" in e for e in errs), (
        f"an anchor locating several regions did not fail the build: {errs}"
    )


def test_validate_rejects_a_broken_partition(generator_module) -> None:
    """If a doc claims a method the code does not have, the build must fail."""
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    # Simulate the canonical doc growing a member that is not a public def.
    groups["R1"] = groups["R1"] + ["a_method_the_code_lacks"]
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites.update(generator_module.TENSION_CITES)
    cites.update(generator_module.PHANTOM_CITES)
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("STALE canonical member" in e for e in errs), (
        f"a canonical member with no `def` did not fail the build: {errs}"
    )


def _departed_row(generator_module, name: str) -> dict:
    """A single-row fixture for a method that has LEFT the surface.

    #12901 FINAL batch privatised the fixtures these validator arms were written against
    (`reconcile_sessions`, `test_guard`, `promote_point`, `set_point_baseline`, `ulid`),
    so `next(r for r in rows if r["name"] == ...)` now raises `StopIteration` and the
    rule each arm guards would go UNTESTED rather than failing. The generator's own
    `_rows` still knows how to classify a departed name — its disposition, citation and
    group are all still in the tables — so the fixture is BUILT from those tables instead
    of being borrowed from a live row. The arm then tests the rule, not the presence of
    a particular method on the surface.
    """
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    built = generator_module._rows({name: 1}, groups)
    assert len(built) == 1, f"{name} produced {len(built)} rows"
    return built[0]


def _rows_for_validation(generator_module) -> tuple[list[dict], list[str]]:
    """Fresh rows + targets for the row-level validator tests (no shared mutation)."""
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    return generator_module._rows(methods, groups), targets


def test_validate_rows_rejects_a_target_the_quote_never_names(generator_module) -> None:
    """A `stated` row whose quote never names its Target must fail the build.

    Basis computes `stated` from whether the quote names the METHOD; nothing checked
    that the same quote named the DESTINATION, so a row could point at a target its
    evidence never mentions. `annotate_ask_hits`'s quote is the `search_sessions … →
    `search_knowledge`` cell; retargeting the row to `list_knowledge` leaves the
    citation untouched and used to stay green.
    """
    rows, targets = _rows_for_validation(generator_module)
    assert generator_module._validate_rows(rows, targets) == []
    # `annotate_ask_hits` is DEPARTED (#12901 FINAL batch), so the fixture is built from
    # the generator's own tables — see `_departed_row`. The rule under test ("a `stated`
    # row's quote must name its Target") is unchanged.
    rows.append(_departed_row(generator_module, "annotate_ask_hits"))
    victim = next(r for r in rows if r["name"] == "annotate_ask_hits")
    assert victim["target"] == "search_knowledge"
    victim["target"] = "list_knowledge"
    errs = generator_module._validate_rows(rows, targets)
    assert any("TARGET NOT IN EVIDENCE" in e and "annotate_ask_hits" in e for e in errs), (
        f"a stated row pointing at a target its quote never names did not fail: {errs}"
    )


def test_validate_rows_rejects_a_disposition_cited_from_the_wrong_section(
        generator_module) -> None:
    """A disposition must cite the beta section that rules it — and only that section.

    Two real defects in one rule. The journal's bullet was filed under "Named but not
    solved" ("live in the MCP server … filed post-beta … unlisted"), and `test_guard`'s
    is filed under the sibling "### Renamed, relocated" table ("**Kept and
    relocated**") — DISCARDED is Phase 2's signal to DELETE, and both were rendered
    with it. Narrowing DISCARDED to `### Removed` (not the whole "Discarded" section)
    is what makes "kept" mechanically distinguishable from "deleted".

    The UNLISTED half is exercised on a SYNTHETIC row on purpose: the journal was the
    only UNLISTED row, and after the owner's 2026-10-09 ruling reconciled it to the
    canonical menu (#4282) no live row is UNLISTED — so the rule would otherwise be
    left unguarded, and an unguarded rule is how the misfiling happened the first time.
    """
    rows, targets = _rows_for_validation(generator_module)
    assert generator_module._validate_rows(rows, targets) == []

    # No live row is UNLISTED any more — pin that, so the synthetic row below cannot
    # silently become a live row's real disposition.
    assert not [r for r in rows if r["disposition"] == generator_module.UNLISTED]

    rows.append(_departed_row(generator_module, "reconcile_sessions"))
    row = next(r for r in rows if r["name"] == "reconcile_sessions")
    assert row["disposition"] == generator_module.DISCARDED
    assert row["doc"] == generator_module.BETA, (
        "the UNLISTED rule only fires on a beta citation; this fixture must cite beta"
    )
    row["disposition"] = generator_module.UNLISTED  # cites "### Removed", not "Named but not solved"
    errs = generator_module._validate_rows(rows, targets)
    assert any("DISPOSITION MISFILED" in e and "reconcile_sessions" in e for e in errs), (
        f"an UNLISTED row cited from '### Removed' did not fail: {errs}"
    )

    rows2, targets2 = _rows_for_validation(generator_module)
    rows2.append(_departed_row(generator_module, "test_guard"))
    guard = next(r for r in rows2 if r["name"] == "test_guard")
    assert guard["disposition"] == generator_module.RELOCATED
    guard["disposition"] = generator_module.DISCARDED  # "Kept and relocated" is not "Removed"
    errs = generator_module._validate_rows(rows2, targets2)
    assert any("DISPOSITION MISFILED" in e and "test_guard" in e for e in errs), (
        f"a 'Kept and relocated' row rendered DISCARDED did not fail: {errs}"
    )


def test_validate_rows_rejects_a_discarded_row_whose_clause_says_reachable(
        generator_module) -> None:
    r"""P1-4: a DISCARDED region must SAY removal — sitting under "### Removed" is not enough.

    beta's w11 row sits under "### Removed" but its rationale names the capability as
    *state* folded onto `update_knowledge` / `list_knowledge` with "No separate verb" —
    a FOLD, not a delete. `quarantine_batch` was rendered DISCARDED
    (Phase 2's DELETE signal) with no contested flag at all, while
    `promote_point`/`set_point_baseline` were surfaced only because the BRIDGE happens
    to bind them. The guard must reject rendering that row DISCARDED, and the remaining
    C6 fold rows are the ones the C6 fold record now names. (`list_drafts` was the
    fourth; #4282 deleted the method, so it has no row left to fold.)
    """
    rows, targets = _rows_for_validation(generator_module)
    assert generator_module._validate_rows(rows, targets) == []
    # ⛔ `quarantine_batch` was the third member of this set and is GONE on purpose:
    # `#12901` wave 1 retired the method, so it has no row left to fold — the same
    # treatment the docstring above records for `list_drafts` (#4282). The validator
    # arm it exercised is unchanged; the surviving members still drive it.
    # Both fold rows are DEPARTED (#12901 FINAL batch privatised them), so the fixture is
    # built from the generator's own tables — see `_departed_row`. Their C6 record is
    # still rendered and still pinned, which is what the fold rule below tests.
    for name in ("promote_point", "set_point_baseline"):
        rows.append(_departed_row(generator_module, name))
    folds = {
        r["name"]: (r["disposition"], r["target"]) for r in rows
        if r["name"] in {"promote_point", "set_point_baseline"}
    }
    assert folds == {
        "promote_point": (generator_module.RENAMED, "update_knowledge"),
        "set_point_baseline": (generator_module.RENAMED, "update_knowledge"),
    }, f"the fold rows are no longer folds to a target: {folds}"
    for name in ("promote_point", "set_point_baseline"):
        victim = next(r for r in rows if r["name"] == name)
        victim["disposition"] = generator_module.DISCARDED  # the old, wrong disposition
        errs = generator_module._validate_rows(rows, targets)
        assert any("DISCARDED BUT RETAINED" in e and name in e for e in errs), (
            f"{name} rendered DISCARDED from a clause that says it is reachable did "
            f"not fail: {errs}"
        )
        victim["disposition"] = generator_module.RENAMED  # restore for the next name
    # The inverse: CONTESTED on a region with no retention clause is refused too, so the
    # classification is mechanically derivable from the region, not a free choice.
    rows2, targets2 = _rows_for_validation(generator_module)
    rows2.append(_departed_row(generator_module, "ulid"))
    plain = next(r for r in rows2 if r["name"] == "ulid")
    assert plain["disposition"] == generator_module.DISCARDED
    plain["disposition"] = generator_module.CONTESTED
    errs = generator_module._validate_rows(rows2, targets2)
    assert any("CONTESTED WITHOUT A RETENTION CLAUSE" in e and "ulid" in e for e in errs), (
        f"a CONTESTED row whose clause states no retention did not fail: {errs}"
    )


def test_validate_rejects_phantom_evidence_that_does_not_name_the_phantom(
        generator_module) -> None:
    r"""P1-3: a C4 finding IS "the doc uses this name" — its evidence must contain it.

    `test_part_c4_lists_the_doc_code_name_mismatches` pinned the name set and the
    referents, but nothing read the evidence column, so a phantom could cite a row that
    never contains its name and the row would render evidence that does not support it.
    The build must refuse that. The `recall_legs` phantom that first caught this is gone
    — #4282 deleted `retrieval_legs`, so the doc name lost its referent and its row — so
    the rule is exercised on `withdraw_knowledge`, whose phantom row survives.
    """
    methods = dict(public_methods_independently())
    groups = generator_module._groups(CANON.read_text(encoding="utf-8"))
    targets = targets_independently()
    cites = dict(generator_module.CITES)
    cites.update(generator_module.TENSION_CITES)
    cites.update(generator_module.PHANTOM_CITES)
    assert generator_module._validate(methods, groups, targets, cites) == []

    # r1's region names `search_sessions …` and never `withdraw_knowledge`.
    cites["p_withdraw"] = cites["r1"]
    errs = generator_module._validate(methods, groups, targets, cites)
    assert any("PHANTOM EVIDENCE DOES NOT NAME IT" in e and "withdraw_knowledge" in e
               for e in errs), (
        f"phantom evidence that does not contain the phantom name did not fail: {errs}"
    )


def test_part_c4_evidence_names_every_phantom() -> None:
    """The C4 evidence column is pinned, and must contain the name it is evidence for."""
    section = _section("C4 — names the disposition docs use that are NOT SDK methods")
    rows = re.findall(r"^\| `([a-z_][a-z0-9_]*)` \| ([^|]*) \| `([a-z-]+\.md)` — “(.*)” \|$",
                      section, re.M)
    parsed = {n: (ref.strip(), doc, ev) for n, ref, doc, ev in rows}
    assert parsed == C4_EVIDENCE_LITERAL, (
        "C4's evidence column changed.\n"
        f"  changed: {sorted(k for k in parsed if C4_EVIDENCE_LITERAL.get(k) != parsed[k])}\n"
        f"  added:   {sorted(set(parsed) - set(C4_EVIDENCE_LITERAL))}\n"
        f"  dropped: {sorted(set(C4_EVIDENCE_LITERAL) - set(parsed))}"
    )
    for name, (_ref, _doc, evidence) in parsed.items():
        assert re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", evidence), (
            f"C4's evidence for {name} does not contain the name it is evidence for: "
            f"{evidence[:90]!r}"
        )


def test_part_c6_records_the_fold_for_exactly_the_two_rows() -> None:
    """P1-4: the fold-not-delete rows carry a destination and an AUTHORITY.

    The remaining w11 members are the only rows whose "Removed" clause says the
    capability is reachable — there were four until #4282 deleted `list_drafts`, which
    leaves it no row to fold. C6 must name each surviving one's destination AND the
    authority for it, and the destinations must agree with Part A (the generator's
    check 10 enforces the same). Nothing here is silently fixed: the AUTHORITY column is
    what says how much the fold rests on — the owner-approved MCP list, or only beta's
    row clause.
    """
    section = _section("C6 — the lifecycle/confidence fold (the former `CONTESTED` rows)")
    rows = re.findall(r"^\| `([a-z_][a-z0-9_]*)` \| `([a-z_][a-z0-9_]*)` \| (.*) \|$",
                      section, re.M)
    parsed = {n: (dest, why) for n, dest, why in rows}
    # `quarantine_batch` retired in `#12901` wave 1, so C6 has two rows today.
    assert set(parsed) == {"promote_point", "set_point_baseline"}
    for n in ("promote_point", "set_point_baseline"):
        assert parsed[n][0] == "update_knowledge", f"C6's destination for {n} changed"
    for name, (_dest, authority) in parsed.items():
        assert authority.strip(), f"C6's authority for {name} is empty"
    # The AUTHORITY column must say which rows rest on the owner-approved MCP list and
    # which only on beta's row clause — that distinction is the whole finding. The
    # rendered split is what `C6_MCP_BACKED` declares, so a change to either reds here.
    assert "owner-approved MCP list" in parsed["promote_point"][1]
    assert "same approved absorption" in parsed["set_point_baseline"][1]
    # The rendered table and the generator's record must be the SAME set, and the
    # declared MCP-backed split is what the C6 intro's sentence counts — so neither can
    # move silently. (`list_drafts` used to be a third member of the split.)
    from tools.sdk_rename_table import C6_FOLD, C6_MCP_BACKED
    assert set(parsed) == set(C6_FOLD), (
        "C6's rendered rows and the generator's fold record disagree"
    )
    assert C6_MCP_BACKED == ("promote_point", "set_point_baseline"), (
        f"the declared MCP-backed split changed: {C6_MCP_BACKED}"
    )
    # ⛔ #12901 FINAL batch privatised both folded methods, so neither has a Part A row
    # to cross-check against any more. The written record is unchanged and still pinned
    # above; what changes is the cross-check's referent — the fold must now name a
    # DEPARTED method (so the record cannot be re-pointed at a live row that says
    # something else), and its destination must still be the approved absorber.
    from tools.sdk_rename_table import DEPARTED_METHODS
    part_a = {r["name"]: r["target"] for r in part_a_rows()}
    for name, (dest, _why) in parsed.items():
        assert name in DEPARTED_METHODS, (
            f"C6 folds {name}, but {name} is not a recorded departure — the fold record "
            "and the retirement ledger disagree"
        )
        assert name not in part_a, (
            f"C6 folds {name}, which is back on the public surface — re-cut this "
            "cross-check against Part A deliberately"
        )
        assert dest == "update_knowledge", (
            f"C6 says {name} → {dest}; the approved absorber is `update_knowledge`"
        )


def test_validate_rows_requires_a_determination_for_every_bridge_divergence(
        generator_module, monkeypatch) -> None:
    """Every cross-artifact divergence carries a determination, and none is stale.

    Without this, `BRIDGE_DETERMINATION` could be emptied and the C3b rows would
    render with a `KeyError` at build time — or, worse, the divergence would be
    silently dropped from the doc while the two artifacts still disagreed.
    """
    rows, targets = _rows_for_validation(generator_module)
    assert generator_module._validate_rows(rows, targets) == []

    # ⛔ #12901 FINAL batch emptied the REAL divergence set, so the old scenario —
    # "delete one entry from BRIDGE_DETERMINATION and the build must red" — no longer
    # diverges on its own and the assertion became unreachable. Both arms below
    # therefore CONSTRUCT the condition they test:
    #   * arm 1 re-points one shared method so it genuinely disagrees with the bridge,
    #     with no determination for it — the validator must refuse it;
    #   * arm 2 leaves the table agreeing and injects a determination for a method that
    #     does not diverge — the validator must call it stale.
    # Neither arm depends on the batch's emptiness, so neither can go quietly vacuous.
    shared = [m for m, _t, _raw in _bridge_rows()
              if m in {r["name"] for r in rows}]
    assert shared, "the bridge table shares no method with the rows — nothing can diverge"
    probe = shared[0]
    victim = next(r for r in rows if r["name"] == probe)
    original = victim["target"]
    victim["target"] = "__no_such_target__"
    try:
        assert generator_module._bridge_divergences(rows), (
            f"re-pointing {probe} produced no divergence, so the arm below tests nothing"
        )
        assert probe not in generator_module.BRIDGE_DETERMINATION
        errs = generator_module._validate_rows(rows, targets)
        assert any("BRIDGE DIVERGENCE UNDETERMINED" in e and probe in e for e in errs), (
            f"an undetermined bridge divergence did not fail the build: {errs}"
        )
    finally:
        victim["target"] = original

    stale = dict(generator_module.BRIDGE_DETERMINATION)
    stale["approve_merge"] = "this method no longer diverges"
    monkeypatch.setattr(generator_module, "BRIDGE_DETERMINATION", stale)
    errs = generator_module._validate_rows(rows, targets)
    assert any("STALE BRIDGE DETERMINATION" in e and "approve_merge" in e for e in errs), (
        f"a determination with no divergence did not fail the build: {errs}"
    )


_BRIDGE_ROW_RE = re.compile(
    r"^\| \d+ \| `(tortoise_[a-z0-9_]+)` \| `tool_registry\.py:\d+` \| (.*?) \| "
    r"(?:yes|no) \| (.*?) \|$"
)


def _bridge_rows() -> list[tuple[str, str, str]]:
    """`(sdk_method, tool, raw_destination)` for every resolvable bridge-table row.

    Keyed by TOOL as well as method: two tools once bound `paginated_query`, and a
    method-keyed map silently dropped one (review round 6 reproduced exactly that with
    the gate green).
    """
    bridge = ROOT / "docs" / "product" / "bridge-table.md"
    out: list[tuple[str, str, str]] = []
    for line in bridge.read_text(encoding="utf-8").splitlines():
        m = _BRIDGE_ROW_RE.match(line)
        if not m:
            continue
        tool, cell = m.group(1), m.group(2).strip()
        if not (cell.startswith("`") and cell.endswith("`")):
            continue  # `**none declared**` / a binding that does not resolve
        out.append((cell.strip("`"), tool, m.group(3).strip()))
    return out


def _normalise_destination(raw: str) -> str:
    """The bridge's destination on Part A's vocabulary.

    `bridge-table.md` appends ` ⚠️` to a destination the sibling records as WRONG; the
    marker is rendering, not part of the destination, and it must come off BEFORE the
    backtick strip or the closing backtick survives. A `sdk:`/`tenancy:` namespace
    prefix is the bridge's way of saying "this destination lives over there", not a
    different name.
    """
    dest = re.sub(r"\s*⚠️\s*$", "", raw).strip().strip("`")
    if dest == "REMOVED":
        return "DISCARDED"
    for ns in ("sdk:", "tenancy:"):
        if dest.startswith(ns):
            return dest[len(ns):]
    return dest


def _diverged_against_bridge(part_a: dict[str, str]) -> dict[tuple[str, str], str]:
    """`{(method, tool): raw_bridge_destination}` for every shared method they disagree on."""
    out: dict[tuple[str, str], str] = {}
    for method, tool, raw in _bridge_rows():
        if method not in part_a:
            continue
        if _normalise_destination(raw) != part_a[method]:
            out[(method, tool)] = raw
    return out


def test_the_bridge_divergences_are_computed_from_the_sibling_artifact() -> None:
    """C3b's rows equal the divergences recomputed here from `bridge-table.md`.

    Part A's `method → target` is re-derived from the rendered doc (an independent
    oracle), and the bridge's `sdk_method → destination` straight from the sibling
    artifact — so a hand-typed C3b row cannot drift from what the two documents
    actually say.

    ⛔ #12901 FINAL batch left the real divergence set EMPTY, which would make
    `listed == diverged` a comparison of two empty maps — green without proving
    anything. So the oracle is ALSO run against a synthetic Part A in which one shared
    method is re-pointed: it must then report that method. That is the half that keeps
    this test able to fail; without it, an oracle broken into `return {}` would pass.
    """
    part_a = {r["name"]: row_destination(r) for r in part_a_rows()}
    diverged = _diverged_against_bridge(part_a)

    doc = _doc()
    c3b = doc.split("### C3b")[1].split("### C4")[0]
    listed: dict[tuple[str, str], str] = {}
    for line in c3b.splitlines():
        m = re.match(r"^\| `([a-z_][a-z0-9_]*)` \| `([^`]+)` \| `([^`]+)` \| "
                     r"`([a-z_]+)` \|", line)
        if m:
            listed[(m.group(1), m.group(4))] = m.group(3)
    assert listed == diverged, (
        "C3b does not equal the divergences recomputed from `bridge-table.md`.\n"
        f"  in doc only: {sorted(set(listed) - set(diverged))}\n"
        f"  in bridge only: {sorted(set(diverged) - set(listed))}\n"
        f"  different destination: "
        f"{sorted(k for k in set(listed) & set(diverged) if listed[k] != diverged[k])}"
    )

    # The oracle's own non-vacuity. Pick a method both artifacts carry, re-point it in
    # the synthetic Part A, and require the recomputation to name it.
    shared = [m for m, _t, _raw in _bridge_rows() if m in part_a]
    assert shared, "the bridge table shares no method with Part A — the oracle is dead"
    probe = shared[0]
    repointed = {**part_a, probe: "__no_such_target__"}
    synth = _diverged_against_bridge(repointed)
    assert {m for m, _t in synth} == {probe}, (
        f"re-pointing {probe} produced {sorted({m for m, _t in synth})}, not exactly "
        f"{{{probe}}} — the oracle that C3b is compared against can no longer see a "
        "disagreement"
    )


def test_section_prose_paragraphs_are_read() -> None:
    """The section intros and footers are claims, and every one was unread.

    Mutation testing found all seven of these paragraphs mutable with the whole suite
    green: Part A's "earlier sketch" note, C1's Phase-2 intro and constructor footer,
    C2's "open question" intro and "finding, not a gap" footer, C3's "different
    destinations" intro, and C4's "doc→code mismatch" intro. They are pinned verbatim
    here so the document's own explanation cannot quietly invert.
    """
    doc = _doc()
    paragraphs = [
        "**This table commits no `sdk.py:N` citation.** A line offset is a fact derived "
        "from a **moving source**, so committing one made every PR that inserted a line "
        "into `tortoise/sdk.py` — or was merely behind a main that did — red on correct "
        "content (5 PRs). An offset is derived only where a diagnostic needs one, never "
        "written down. The method set and the `def` count are **read from the AST at "
        "build time**, so they cannot drift from the code they describe. The 40 target "
        "names are **parsed out of "
        "`docs/product/beta-sdk-surface.md`** (owner-approved 2026-09-21), and the "
        "R/W/N group partition out of `docs/product/canonical-sdk-methods.md`; every "
        "count below is arithmetic over those, never a typed number. Each row's citation "
        "**names a REGION of the doc — a table row, a bullet, or a paragraph — and the "
        "generator EXTRACTS that whole region verbatim**; the anchor only locates, so an "
        "anchor truncated at a line wrap or a mid-row cell still renders the region "
        "whole and cannot drop the clause that contradicts the row. A citation whose "
        "region cannot be resolved, or cannot be rendered whole, fails the build.",
        "The canonical inventory's group names are an **earlier sketch** "
        "(`revise_knowledge`, `stabilize_beliefs`, `write_knowledge`, `index_files`). "
        "The `Target` column always carries the **beta** target name "
        "(`update_knowledge`, `refresh_confidence`, `write_knowledge_batch`, "
        "`index_sources_from_directory`) — the canonical doc itself says beta governs "
        "where the two disagree, and records the renames.",
        "beta's `### Removed` row filed these as *reachable* without NAMING a destination,\n"
        "so they were an open finding — and the project's\n"
        "own docs disagreed about the fold (the approved MCP list absorbed two into\n"
        "`revise_knowledge`; beta then SPLIT `revise_knowledge` into `update_knowledge` +\n"
        "`supersede_knowledge`, so the approved absorber's name no longer exists; the\n"
        "bridge asserted `refresh_confidence`, which §C3b records as wrong). The fold is\n"
        "the convergent shape — lifecycle/confidence **state as a field** on the general\n"
        "update, selected by a **filter** on the general list — and it agrees with the\n"
        "owner's recorded ruling that retraction “is a temporal FIELD on update, not a\n"
        "separate verb”. Each row names its AUTHORITY: 2 rest on the owner-approved MCP\n"
        "list's own absorption, 0 only on beta's row clause — which is what decides\n"
        "whether the item is still genuinely owner-open.",
        "A rename whose destination does not exist yet is **Phase 2 work**, not a rename.",
        "The plan listed the whole table as renames; this is what Part A exists to catch.",
        "`Tortoise` is row 1 of the target table (the constructor), not a method; the "
        "class today is `TortoiseSDK`, so the approved surface also renames the type.",
        "No document states a destination for these; the row is an open question, not an",
        "answer. Each needs an owner ruling before Phase 2 implements it.",
        # ⛔ C2's footer is CONDITIONAL on at least one unbacked row existing, and the
        # #12901 FINAL batch left none — so it is NOT pinned against this artifact (it
        # would fail on prose that correctly does not render). `test_table_header_rows_
        # are_read` pins it against a synthetic unbacked render instead, which is the
        # only place the claim can be false while the section is empty.
        "Two docs name **different** destinations for the same method. The row in Part A",
        "carries the `beta-sdk-surface.md` destination, because that is the owner-approved",
        'surface and the canonical inventory itself says so ("Where the two disagree, that',
        'doc governs"). The conflict is recorded here rather than resolved silently.',
        "This table and `docs/product/bridge-table.md` answer **different questions** — "
        "here, current SDK *method* → target *method*; there, current MCP *tool* → target "
        "*tool* — so a tool and the method it binds to can legitimately reach different "
        "targets, and where they do the divergence is recorded rather than harmonised by "
        "picking one. The sibling is named as the **dissenting source** on every row. The "
        "list is **computed from `bridge-table.md` at build time**; each row's "
        "determination is authored, because the reason IS the finding. The build fails if "
        "a divergence carries no determination, or a determination carries no divergence.",
        "A doc→code name mismatch. Where a referent is named, the Part A row for that",
        "referent cites the doc under its *doc* name; where no referent exists, the",
        "doc's statement is about a method that was never there.",
        "A group carries no distinct member in one of two ways, and neither is a mapping\n"
        "gap. Either its members are expressed as WILDCARDS (`org_*`, `graph_*`, …) that\n"
        "expand to the same methods as the control-plane families, or its only member has\n"
        "LEFT the public surface — a deletion recorded in the canonical doc's *Removed from\n"
        "the surface* section, which keeps the group row as the design record of where that\n"
        "capability went rather than deleting the rationale with the name. Either way the\n"
        # The tail is sorted by the generator, so `R9` (#12901 FINAL batch: `list_batch`
        # and `list_batches` both privatised) now leads the list. The claim the
        # paragraph makes is unchanged; a new name appearing here reds.
        "partition here resolves each method to its family group: `N5`, `N6`, `R9`, `W16`, `W6`, `W7`.",
        "- Every group collapse above is checked against the AST walk at build time: a "
        "method the docs know and the code does not (or the reverse) **fails the build**.",
    ]
    missing = [p for p in paragraphs if p not in doc]
    assert not missing, (
        "section prose changed or was dropped — each paragraph is a claim:\n  "
        + "\n  ".join(m[:90] for m in missing)
    )


def test_doc_header() -> None:
    """The doc must announce what it is and that editing it by hand is a mistake."""
    text = DOC.read_text(encoding="utf-8")
    assert text.startswith("# Phase 0.3b — the SDK rename table\n")
    assert "**GENERATED — do not edit.**" in text


def test_legend_structural_prose_and_reproduce_block_are_read() -> None:
    """The header prose, the Basis legend and the Reproduce block were unread.

    The legend is load-bearing: `stated`/`derived`/`unbacked` in Part A mean only what
    these sentences say, so if the legend drifts while the Basis values do not, the
    table contradicts its own definition in silence. The Reproduce block is the
    promise that the document can be regenerated; both commands are pinned.
    """
    doc = _doc()
    assert (
        "A disposition is **three orthogonal axes plus a delete instruction** — never "
        "one flat value. The vocabulary is **declared in "
        "`config/disposition-vocabulary.yml`**; this legend names it and does not "
        "restate it:"
    ) in doc, "the axes legend intro changed"
    for row in (
        "| `Lifecycle` | What happens to the method? | `stable`, `experimental`, "
        "`deprecated`, `removed` |",
        "| `Visibility` | On which surface is the capability reachable? | `public`, "
        "`unlisted`, `internal` |",
        "| `Basis` | How strong is the evidence for this row? | `stated`, `derived`, "
        "`unbacked`, `contested` |",
        "| `Delete` | Must Phase 2 delete the implementation? | `delete`, `retain` |",
    ):
        assert row in doc, f"an axis legend row changed or was dropped: {row}"
    assert (
        "The axes are independent, and that is the point: `DISCARDED` used to mean both "
        "“not on the public surface” and “DELETE this” at once, so one word carried a "
        "visibility fact and a delete COMMAND. Now the visibility is `internal` **and** "
        "the delete instruction is `delete`, each in its own cell. A `—` in an axis cell "
        "means the declared disposition leaves that axis unstaked:"
    ) in doc, "the axes-independence rationale changed or was dropped"
    assert (
        "`Target` names the destination method; `—` means no destination is stated."
    ) in doc, "the Target-cell legend line changed"
    assert "**This is the SDK half of the rename table.**" in doc
    assert "`docs/product/bridge-table.md` (Phase 0.1)" in doc
    assert "## Reproduce" in doc
    assert "uv run python tools/sdk_rename_table.py          # regenerate this file" in doc
    assert ("uv run python tools/sdk_rename_table.py --check  # verify, non-zero on "
            "drift") in doc

    # The structural reconciliation must name its 32 groups and 105 members, AND split
    # them — the partition is HISTORICAL, so "every canonical member is a live method"
    # stopped being true when the #12901 FINAL batch privatised 66 of them. The sentence
    # now states the split (39 live + 66 departed); `test_structural_counts_and_the_
    # summary_sentence_are_read` pins the three numbers, and this asserts the wording is
    # present at all, so the reconciliation cannot be removed from the notes.
    assert "partitions the surface into **32 groups** over **105** named members" in doc
    assert "**39** of them are live methods today and **66** are recorded departures" in doc
    assert "Total: 105 = 39 live + 66 departed, over the 39-method surface" in doc


def test_table_header_rows_are_read() -> None:
    """The six table header rows are labels, and every one was mutable unread.

    A header that no longer names its column makes the table ambiguous while every
    parser — which reads data rows, not labels — stays green. Pinned verbatim.
    """
    doc = _doc()
    headers = [
        "| # | Method | Group | Target | Lifecycle | Visibility | Basis | "
        "Delete | Citation |",
        "| Destination | Current methods | Count |",
        "| Target method | Status |",
        # ⛔ C2's header is CONDITIONAL: it renders only when at least one unbacked row
        # exists, and the #12901 FINAL batch left none (both were privatised), so the
        # section renders its "None." marker instead of a table. The header is therefore
        # checked against the GENERATOR's render path, not against the artifact — a
        # header that stopped naming its column still reds the moment a row returns.
        "| Method | Part A carries | The other doc implies | Other doc's grouping |",
        "| Doc's name | Real method (if any) | Where the doc uses it |",
    ]
    missing = [h for h in headers if h not in doc]
    assert not missing, f"a table header row changed or was dropped: {missing}"

    # The one header that cannot appear while C2 is empty. It is pinned against a
    # SYNTHETIC unbacked row so the label is still held to its column, which is what
    # this test is for — dropping the label from the render would otherwise be invisible
    # until the next unbacked row appears, and by then the drift is already shipped.
    import tools.sdk_rename_table as gen
    conditional = "| Method | Why it has no destination |"
    probe_row = {
        "name": "probe_method", "group": "N1", "target": "",
        "disposition": gen.UNBACKED, "lifecycle": "stable", "visibility": "public",
        "delete": "retain", "basis": gen.BASIS_UNBACKED,
        "doc": "beta-sdk-surface.md", "quote": "no doc names a destination",
    }
    probe_groups = {"N1": ["probe_method"]}
    rendered_with_row = gen.render(
        [probe_row], [],
        probe_groups,
        gen._findings([probe_row], {"probe_method": 1}, [], probe_groups),
    )
    assert conditional in rendered_with_row, (
        f"C2's header {conditional!r} is gone from the render — an unbacked row now "
        "renders under a table with no column labels"
    )
    # The footer is conditional on the same branch, so it is held the same way: the
    # sentence exists in the render path, and would be invisible against the empty
    # artifact alone.
    footer = ("**An unbacked row is a finding, not a gap to fill by analogy.** Rolling "
              "these ")
    assert footer in rendered_with_row, (
        "C2's 'a finding, not a gap' footer is gone from the render — an unbacked row "
        "would now be presented as a gap to fill by analogy"
    )


# ─────────────────────────────────────────────────────────────────────
# COMMENT CITATION ANCHORS (#4748)
# ─────────────────────────────────────────────────────────────────────
# Six test/helper COMMENTS cited `sdk.py:<N>` at a line that did not point at the
# code the comment claimed. Nothing failed, because a comment's target can drift
# with any docstring insertion — and by the time #4748 was worked, all six had
# rotted AGAIN (e.g. `sdk.py:744` was a blank line at the issue's commit and
# unrelated prose at the work commit). The fix is a SYMBOL (`file.py::symbol`),
# which a line shift cannot invalidate. A rename can still dangle an anchor, so
# this is its liveness guard: each must resolve to a real def in the file it
# names. It pins NO line numbers — that is the thing proven to rot.
# Every anchor is fully QUALIFIED (`Class.method`): a bare method name would let a
# rename pass this gate whenever any other def of the same name survived anywhere
# in the file — including a helper nested inside another function (#4748 review).
# Requiring the real qualified path makes the check exact by construction.
# ⛔ #12901 FINAL batch: the anchor names the symbol a comment must LAND ON, so where
# a method was privatised the anchor is the private `def` and the citing comment was
# updated to match — anchoring the old public spelling would point a reader at a
# tombstone that raises `AttributeError`. `register_source` never left the surface, so
# its entry is unchanged.
_CITATION_ANCHORS: tuple[tuple[str, str], ...] = (
    ("tortoise/sdk.py", "TortoiseSDK._create_point"),            # test_ingest_mode.py
    ("tortoise/sdk.py", "TortoiseSDK.register_source"),         # test_ingest_mode.py
    ("tortoise/sdk.py", "TortoiseSDK._ingest"),                  # test_ingest_mode.py
    ("tortoise/sdk.py", "TortoiseSDK._extract_session_v2"),      # test_no_tests_imports…
    ("tortoise/sdk.py", "TortoiseSDK._tortoise_fts_query"),      # eval/retrieval/run.py
    ("tortoise/sdk.py", "TortoiseSDK.record_decision"),          # test_ranking.py
    ("tortoise/hosted_api.py", "_capture_session_impl"),         # test_ingest_v2_parallel.py
    ("tortoise/projection/entities.py", "_EntityHandlers._event_plain_merge"),
    ("tortoise/ranking.py", "GraphRanker._fetch_event_signals"),
)


def _defined_symbols(path: Path) -> set[str]:
    """Function/method symbols defined in `path`, by a fresh AST walk.

    Module-level functions and the direct methods of a top-level class are
    collected. A function nested INSIDE another function is deliberately not
    added under its bare name: the anchor exists so a reader can land on the
    real symbol, and a nested helper that happens to share a name would let a
    RENAMED method keep this gate green while the comment's referent is gone
    (#4748 review). Class-qualified anchors are likewise collision-proof.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in tree.body:  # module level only — nested defs do not qualify
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(node.name)
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.add(f"{node.name}.{sub.name}")
    return out


def test_citation_anchors_resolve_to_real_symbols() -> None:
    """Every symbol a test/helper comment cites must still exist (#4748)."""
    for rel, symbol in _CITATION_ANCHORS:
        assert symbol in _defined_symbols(ROOT / rel), (
            f"{rel}::{symbol} no longer exists — a test-suite comment anchor "
            f"dangles. Update the comment(s) citing it (issue #4748)."
        )
