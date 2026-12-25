---
name: tortoise-file-finding
title: "tortoise-file-finding"
created: 2026-07-18
updated: 2026-12-25
description: Ingest a research finding into the Tortoise graph. Creates a statement Point with source provenance, checks for existing related claims, and surfaces connection candidates.
type: capability
domain: capability
status: live
allowed-tools: mcp__tortoise__tortoise_create_entity, mcp__tortoise__tortoise_register_source, mcp__tortoise__tortoise_link_entities, mcp__tortoise__tortoise_search_knowledge, mcp__tortoise__tortoise_graph_overview
---

# tortoise:file-finding

Ingest a research finding into the epistemic graph.

## Which Tortoise are you on?

- **Hosted (cloud):** your agent reaches the graph through the Tortoise MCP server (`tortoise_*` tools) — no local database or SDK needed. If you installed the skills via the onboarding wizard, the MCP server is already wired. Configuring it by hand? Use the equivalent project-scoped `.mcp.json` entry: `{"type": "http", "url": "https://api.premiselabs.co/mcp/", "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}` — that file is **committable**, so it carries the env reference, never the key. A project-scope server stays **⏸ Pending approval** until you approve it once — start `claude` in the project and allow the prompt, or run `/mcp`.
- **Self-hosted:** you run your own FalkorDB + local MCP server (or the Python SDK). The MCP tool names below are the same; SDK callers use `sdk.create_entity(...)`, `sdk.register_source(...)`, `sdk.link_entities(...)`, `sdk.search_knowledge(...)`, and `sdk.graph_overview(...)`.

The steps below use the live advertised MCP tools, which work for both audiences when an MCP server is configured.

## Steps

1. Accept finding content and source (URL, document reference, or `"session:<id>"`) from the user or calling agent.
2. Call `tortoise_graph_overview(section="sources")` to see what sources already exist in the graph.
3. Register the source if needed with `tortoise_register_source(url=<source_url>, sourceKind=<kind>, tier=<tier>)` (`tier` is optional: `T0`–`T4`). ⛔ Use a `sourceKind` from the canonical vocabulary (`docs/ONTOLOGY.md` §5): `document`, `conversation`, `agentSession`, `github_issue`, `github_pr`, `slack_message`, `linear_card`, `linear_cycle`, `meeting_transcript`, `meeting_minutes`, `meeting_summary`. Never put a credibility tier (`T0`–`T4`) in `sourceKind`. An unregistered kind (`"report"`, `"web"`) is stored neutrally without inheriting a tier.
4. Call `tortoise_create_entity(type="point", name=<finding>, props={"pointKind": "statement", "credibility": "high|medium|low", "extractedFrom": <source_url>})` to create the Point **with its provenance** (content-deduped automatically). `extractedFrom` is a props field, not a link relation: it creates the `:Source` and the `extractedFrom` edge in the same write. ⛔ `tortoise_link_entities(relation="extractedFrom", ...)` is REFUSED (`Unknown predicate: extractedFrom`).
5. Call `tortoise_search_knowledge(query=<finding>, kind="statement")` to find existing related Points and check for duplicates. When enumerating instead, pass a bound and page: `tortoise_search_knowledge(mode="full_text", kind="statement", limit=100, offset=0)`, check `hasMore`, and advance `offset` (`100`, `200`, ...) until `hasMore` is `false`.
6. If related Points are found, surface them as connection candidates and offer to wire `IMPL`, `NAND`, or `coherence` links via `tortoise_link_entities(relation="IMPL"|"NAND"|"coherence", from_id=<point_id>, target_ids=[<target_id>], operator=True)`.

## Quality Gates

- **G1 (Static):** Content must be non-empty. Source must be a valid identifier (URL, document ref, or `session:<id>`).
- **G2 (Semantic):** If the finding is near-identical to an existing Point, warn about potential duplicate rather than fragmenting EP propagation.

## Error Handling

- If `tortoise_create_entity` fails, report the error and do not proceed to search.
- If `tortoise_search_knowledge` returns empty on a `full_text` page, check `hasMore` and walk remaining `offset` pages before concluding nothing exists. Report "no existing related Points found" only after `hasMore` is `false` (or a `hybrid` query returns empty) — that is a valid success state.
