---
title: "Hosted Record projection parity"
type: data
domain: data
doc_status: draft
ownedBy: epistemic-team
subjects:
  team: epistemic-team
created: 2026-12-29
governingAgreement: "#17738"
aboutSubjects: epistemic-team
aboutObjects: Record, Session, onboarding
audience: public
---
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17738#issuecomment-8175201281 -->
# Hosted Record projection parity

**Team:** epistemic-team
**Goal:** Preserve the facts written by hosted onboarding and session capture when serving or rebuilding from Postgres. See [research for #17738](https://github.com/daniel-ospina/tortoise/issues/17738#issuecomment-8175201281) for evidence on f5980d3f578d.

## Confirmed problem

The signup RPC can leave the starter seed without a stable graph ID. Terminal capture writes omit the outcomes from the journal. The hosted extractor discards the story before reporting. Commit counters are a separate partial update. A fresh dual-store test that already retains these facts would falsify the corresponding diagnosis. Confidence is high for the producer gaps. Historical failure causes require per-tenant evidence.

## Alternatives considered

Fix the producers together. A projector default cannot recover an unstated outcome, count or story. Reading back arbitrary cache state at rebuild risks copying stale values across retries. The per-graph lock serializes local commits, but delayed delivery can still regress Record. The graph already restores these counters from its session snapshot in `_rebuild_all_replay`. Adding a new graph writer for journal-only restoration would change Ontology §4.8 ownership and is outside this Postgres fix. A production backfill requires a separate audit of original journal positions, graph ownership and deletions. Leave existing data intact.

## Integration Surface Map

| Boundary | Contract and main risk | Check |
| --- | --- | --- |
| Signup to default graph | Resolve one active namespace and ID before seed, never guess a tenant | Both seed runners with a missing default or unresolved credential hint, promotion and refusal tests |
| Capture to journal and Record | Partial events retain creator and prior diagnostics across cancellation and retry | Real POST, abandonment and replay checks |
| Extractor to narrative | Only validated, nonblank S1 prose reaches the existing encrypted Record path | Read Postgres and scan graph properties |
| Commit to session | Snapshot actual totals, never increment on replay or invent totals for ordinary capture | Compare graph and Record after commit and retry |

## Verification Plan

Complex architecture, standard ontology, low UX. Use the existing both-store suite with a disposable Postgres 16 database and private FalkorDB. Run `uv run python tools/test_lane.py run -- tests/test_13337_cache_graph_declaration.py -k 17738` with TEST_RECORD_DB_URI set, first red then green. Run the related identity, diagnostics, cancellation, commit and narrative suites. No schema, user interface, public method or tool changes.

## Wiring

| Producer | Consumer | Change |
| --- | --- | --- |
| `_run_starter_seed` and `_run_onboarding_seed` | `_OrgSeedSurface` → SDK → subject and relation | Reuse a complete admitted pair. Re-resolve incomplete hints and provision only on a readable miss with Supabase enabled, using `_default_graph_row_with_status`. Re-read the active pair before binding. Keep self-host offline. Refuse unresolved hosted seed before graph writes, without minting on read failure. |
| `_capture_session_impl` and its completion callbacks | `_run_capture_terminal_write` and `_capture_abandoned_marker` → SessionRecorded | Keep the bound SDK with the attempt. Journal outcome and lane once after a successful terminal SET, including direct callers. Preserve cancellation-only semantics and optional diagnostics. |
| `sdk._extract_session_v2` | Hosted report → SessionNarrated | Pass the checked session payload story through a per-call private output, reuse the nonblank carrier and delivery reporting off the event loop. No document or receipt prose. |
| `_execute_commit_writes` | SessionRecorded → Postgres | Return absolute commit_count, draft_count and value_nodes_created from the guarded counter update. Apply GREATEST in Postgres for these cumulative counters only. Keep the existing graph owners under Ontology §4.8. |

## Task 1 — Seed

**Intent:** Close the gap between signup and credential self-healing.
**Acceptance:** Both starter and interactive seed write both Subjects and memberOf in both stores with the correct graph ID.
**Files:** `tortoise/hosted_api.py`, `tests/test_13337_cache_graph_declaration.py`.
Test missing, refused, raised and unreadable default lookups. Return the existing 503 on refusal or failure. For each entry point, reproduce a missing default, resolve it before the first SDK write and re-run the integration test.

## Task 2 — Capture

**Intent:** Keep outcome and optional narrative across rebuilds.
**Acceptance:** Both stores agree on success and abandonment. A genuine story is readable only in Record. Replay does no extra work.
**Files:** `tortoise/hosted_api.py`, `tortoise/sdk.py`, `tests/test_13337_cache_graph_declaration.py`.
Exercise the HTTP route and cancellation marker before changing either writer. Carry the attempt facts as described above and repeat with absent diagnostics and blank prose.

## Task 3 — Commit

**Intent:** Keep the existing commit-only counter semantics.
**Acceptance:** Both stores have identical absolute counts after retry. Capture alone leaves them unset.
**Files:** `tortoise/hosted_api.py`, `tortoise/record_projection.py`, `tests/test_13337_cache_graph_declaration.py`.
Reproduce missing totals, journal the guarded result and test Record replay. Preserve first-writer fields and avoid stale overwrites from concurrent commits.

## Review Scope Contract

**Class:** code

### Risk surface

- R1 Wrong graph or missing seed → compare organization, creator and membership by tenant and verify promotion, self-host and unreadable control plane behavior.
- R2 Missing or duplicate terminal events → assert the outcome, extractor and diagnostics after capture, replay and cancellation. Check failed writes and phase cleanup.
- R3 Narrative loss or exposure → assert the S1 text in Record, absence on graph nodes, SDK metadata and HTTP receipts, and no carrier for blank text. Check existing encryption and blank-ID guards.
- R4 Counter duplication or regression → compare totals after commit, retry, repeated fold and reversed snapshot delivery to Record against the graph's final values. Verify ordinary capture leaves counts absent.

**Threat classes** (not adversarial)

**Out of scope** — unrelated scheduling, eviction policy, new schema, production data repair and cosmetic changes.

**Acceptance:** Each risk has passing behavioral evidence and no unresolved defect on this surface.
