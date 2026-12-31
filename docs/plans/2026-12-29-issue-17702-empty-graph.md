---
title: "First ingest guidance on empty MCP reads"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-29
ownedBy: epistemic-team
aboutSubjects: tortoise-memory, empty workspace onboarding
aboutObjects: "mcp-tool-surface, #17702, tortoise/mcp_server.py"
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17702#issuecomment-8170255450 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
# First ingest guidance on empty MCP reads

## Scope + Plan for #17702

1. **Confirmed problem**. Repeated searches can return nothing before first ingest. The issue reports three of five connected workspaces with zero or one Point. Confidence is high in the missing guidance and limited in its effect on activation. If a live Point outside the query, an active capture or an unavailable read triggers a hint, the condition is wrong.
2. **Alternatives considered**. A synthetic result would be mistaken for evidence. A generic tool description would charge every read. Attach one optional `nextStep` to successful structured results. Preserve the text because clients can join all blocks and parse them as one JSON value. Offer to ingest one user-approved document or decision using `tortoise_ingest`. Never perform a write.
3. **Complexity and domains**. Standard MCP and storage work. UX review found no dashboard decision in this server patch. The separate seeded-map proposal changes layout and messaging. Owner approval is pending. Preserve the setup order, website field, four dash-free prompts and both final choices under #1976, #14907, #15763, #16018, #16989 and #17067.
4. **Integration Surface Map**. Exercise real MCP conversion for lists, mappings and errors, real database reads with synthetic data for Point lifecycle, and unit tests for recording state and restricted callers.
5. **Research**. [Findings and source excerpts](https://github.com/daniel-ospina/tortoise/issues/17702#issuecomment-8170255450) support conditional guidance and a separate check for live data.

MCP v2 (#17543) serves these reads as `tortoise_search` and `graph_overview`, through `tortoise_read_tool` or the workspace toolset. Keep the retired names retired.

### Wiring

| Boundary | Change and evidence at 24f245cb1935 |
| --- | --- |
| Search and graph overview | Use their common bounded worker in `tortoise/mcp_server.py:16680` after conversion. Keep `result`, paging, existing links, metadata and first content block. Preserve refusals and deadline handling. |
| Selected graph | Check for one live non-operator Point. Use `tortoise/sdk.py:21436` and scoped PostgreSQL with `tortoise/record_projection.py:7455` and draft exclusion. For projection-backed reads use `tortoise/live.py:798`. Check record configuration separately (`tortoise/record_writer.py:810`). With PostgreSQL configured, an unresolved tenant or failed read must never use the cache. Skip if scope or freshness is uncertain. |
| Capture | Read only after verified zero. Use `tortoise/hosted_api.py:56678` for hosted workspace state and the effective recording rule at `tortoise/hosted_api.py:56502` only for a current receipt. Without a receipt, capture is unobserved for either setting. With a receipt and recording enabled, override lookup failures inherit enabled at `tortoise/hosted_api.py:56499`, suppressing the hint. Follow the receipt and later stop logic in `website/apps/dashboard/src/captureStatus.js:243`. Suppress for restricted visibility, unavailable state or non-workspace transports. |
| Verification | Record both fields per `CONTRIBUTING.md:99` in `config/surface-manifest.yml`, render `docs/product/mcp-sdk-surface.md` and run surface checks. Register the focused test in `config/ci-surfaces.yml`. Cover both tools and preserve current result fields, error status and unrelated tools. |

### Implementation steps

1. Reproduce the missing hint through MCP search and overview. Include an empty query page in a populated graph as a negative control.
2. Exercise storage and receipt checks independently. A waiting install has no capture yet. Historical receipts count until recording is disabled or a later local stop is observed.
3. Add guidance in the existing offloaded path. Verify additive output and failure isolation. Check the CI manifest, scoped suites and independent review.

**Rounds:** 3 (verifiers: 1, class: code)

Round 1 added field registration and clarified recording lookup failure. Round 2 added the unresolved tenant control. Round 3 returned NO ISSUES FOUND.

### Review Scope Contract

**Class:** code

- R1. Incorrect eligibility. Check zero, live, ended, draft and record-only Points and active, stopped, disabled and missing capture data. Simulate override failure with a current receipt.
- R2. Answer corruption. Exercise list and mapping responses, history notes, default and explicit overview, refusal and structured and text content through MCP. Verify both response field records and generated output.
- R3. Scope or latency regression. Check restricted and unavailable contexts, deadlines, unrelated tools and no capture read on populated graphs. With PostgreSQL configured, force missing tenant resolution and an empty projection. Assert no hint, projection query or capture lookup.

**Out of scope** includes dashboard changes, other tools and pre-existing failures unrelated to the diff. **Acceptance** requires evidence for all three risks and no unresolved defect on these paths.
