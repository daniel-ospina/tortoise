---
title: "Keyword search after eviction (#15546)"
type: engineering
domain: platform
doc_status: live
subjects.team: epistemic-team
aboutSubjects: tortoise-infra
aboutObjects: falkordb, postgres, search
created: 2026-12-13
---

<!-- research-path: #research -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
# Keyword search after eviction · #15546

## Research

<!-- research: v1 -->
**Basis:** [Staged rollout decision](https://github.com/daniel-ospina/tortoise/issues/15546#issuecomment-7677442851) under [#13989](https://github.com/daniel-ospina/tortoise/issues/13989). Keep automatic eviction enabled. Use Postgres for keyword recovery and explicitly retain graph full-text search during rollout.

**FALSIFIER:** An evicted high-ranking point is missing from the SDK page, a cross-tenant point appears, or a Postgres failure loses a resident match. Any of these blocks rollout.

**Gaps:** Live latency and actual production eviction volume remain unmeasured. The [local searcher drill](https://github.com/daniel-ospina/tortoise/issues/15546#issuecomment-7677784278) stops before SDK ranking and hydration.

## Plan

Path: decided-ruling ([#15546](https://github.com/daniel-ospina/tortoise/issues/15546#issuecomment-7677442851))

Keep the existing residency router and retrieval order. First reproduce the missing hit with the deployed configuration in an isolated SDK test. Enable the existing record text reader and pin graph indexing together in Fly's versioned environment. Register both with deployment drift checks. Repeat the search through the final page, including empty results and a failed record read. Roll back by disabling the reader while retaining the graph index. That rollback loses keyword access to evicted rows until the reader returns.

The empty-result check reproduced [#15555](https://github.com/daniel-ospina/tortoise/issues/15555) on a populated graph. The SDK filled a miss with zero-score rows. For record-backed Point searches only, preserve the graph's successful empty fallback when no other strategy returns hits. Leave the existing recovery path available if graph search fails. Use the current request's retrieval trace even when a caller omits diagnostics.

For a missing residency declaration, carry the router's partial-cache verdict into read status so a failed record lookup stays degraded. When graph indexing is enabled, reserve a third of the keyword deadline for graph fallback. This covers a stall during connection setup as well as a slow query. Each such search uses an extra worker. Late record reads can finish after the response and hold a connection until they exit. Discard their results.

Apply the requested Point kinds and the graph's lifecycle exclusions before limiting the record page. Preserve record matches that passed the kind filter when checking graph candidates. Verify that current results exclude retracted, outdated, closed and terminal-stage points. Under `scope="all"`, carry each marker through hydration so consumers can distinguish ended points.

Where a matching resident point has closed or changed kind since the record snapshot, check the graph before a page cut and recheck the hydrated result. Use successor IDs for superseded points. A fully hydrated record-only page expects no graph state, so an empty graph state map alone does not degrade that answer.

Read the Point display and lifecycle fields alongside the ranked IDs in the same scoped statement. This transfers more data for resident candidates but keeps a cold hit usable if the connection fails after ranking. Use these fields only for missing graph IDs from a successful record read.

### Wiring

| Setting | Consumer | Effect |
| --- | --- | --- |
| `TORTOISE_RECORD_TEXT_LEG` | `record_lexical.armed` and `sdk._record_lexical_searcher` | A scoped reader can answer partial-cache queries through `run_fts_query`. The SDK hydrates missing hits through `_fault_in_missing`. |
| `TORTOISE_GRAPH_FULLTEXT_INDEX` | `graph_text_index.enabled` and projection setup | Preserve the graph indexes for complete caches and fallback. |
| Both | Fly secret drift and machine environment checks | Detect shadowing and missing runtime values. |

### Review Scope Contract

**Class:** code

**Rounds:** 1 (verifiers: 1, class: code)

#### Risk surface

- R1 · A full graph page hides the record match. Verify a labelled cold result with content through the SDK using the Fly environment.
- R2 · Graph index retirement or record failure loses resident results. Exercise fallback and distinguish a failed miss from a genuine empty answer.
- R3 · A request can see another tenant's content. Run concurrent searches with isolated local tenants.
- R4 · Deployment settings drift. Exercise the machine and secret checks against synthetic input.

**Out of scope** · Live changes, census, eviction policy, alternative ranking designs, public API changes and prose preferences.

**Acceptance:** All four risks have passing evidence and no open findings on this surface.
