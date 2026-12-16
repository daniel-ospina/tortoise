---
title: "Tortoise — Canonical Index"
type: index
domain: data
status: live
created: 2026-07-09
updated: 2026-08-10
---

# Tortoise — Canonical Documents

> For the complete documentation catalog organized by the Diátaxis framework (Tutorials, How-To Guides, Reference, Explanation, and the Engineering & Fleet Ledger), see the [Documentation Index](docs/00_index.md).

## Architecture

- [MCP Server](tortoise/mcp_server.py) — Agent-facing tools via FastMCP (primary interface; 58 tools)
- [Self-Host Daemon](tortoise/selfhost.py) — thin single-tenant service: MCP Streamable HTTP at /mcp + /health
- [Connectors](tortoise/connectors/) — GitHub, Linear, Slack data ingestion
- [MCP Client](tortoise/mcp_client.py) — thin driver for scripts/integrations (connect, don't import)
- [SDK](tortoise/sdk.py) — Python API for local dev/scripting (connects to a daemon)
- [Projection layer](tortoise/projection/) — JSONL → FalkorDB projection, grounding, belief propagation
- [Extractor](tortoise/extractor.py) — Semantic extraction from documents/transcripts

## Data

- [ONTOLOGY v3.4](docs/ONTOLOGY.md) — Canonical entity & edge spec (co-located with the code it governs)
- [Embedding & Retrieval](data/embedding-retrieval.md) — 3-tier model + query patterns
- [Memory Types Taxonomy](data/MEMORY_TYPES.md) — Canonical 5-type taxonomy

## Operations

- [Backup & Restore](tortoise/backup.py)
- [Graph Scripts](graph-scripts/) — Historical graph operations (pricing, migrations, audit)
- [Multi-Tenancy](tortoise/projection/__init__.py) — graph_name isolation

## Product

- [The three-layer memory model](product/2026-07-31-three-layer-memory-model.md)
- [Agent coordination layer plan](product/2026-07-10-agent-coordination-layer-plan.md)
- [Pricing](product/pricing.json) — what a customer pays
- [Benchmarks vs. comparison systems](docs/benchmarks/comparison-systems.md)
- [Memory-architecture comparison](docs/research/2026-09-09-competitor-memory-architecture.md)

<!-- #15919: `product/strategy/` and `product/competition/` are retired from this repo —
     company strategy and competitive intelligence are private-company documents and live in
     `premise-labs` (see CONTRIBUTING.md -> "May this be committed to a public repo?"). The public
     technical comparisons a reader of this index wants are the two links above. -->

## Testing

- [Test suite](tests/) — 950 tests, 788 passing

<!-- #7919: `[Deprecated SVBP tests](tests/deprecated_svbp/)` was removed — the
     `tests/deprecated_svbp/` directory is not in the tracked tree (the suite was
     superseded by EP), so the link was dead in every checkout CI builds. -->

## License

Business Source License 1.1 (free self-hosted production use under $5,000,000 annual revenue; Mozilla Public License 2.0 conversion after 4 years) — see [LICENSE](LICENSE) and [license notes](docs/license-notes.md)

## Related Repositories

- [eldato](https://github.com/daniel-ospina/eldato) — Main El Dato app
- [eldato-outreach](https://github.com/daniel-ospina/eldato-outreach) — B2B WhatsApp outreach system
- [DMeer](https://github.com/daniel-ospina/DMeer) — Instagram automation daemon with Electron tray app
- [swarm](https://github.com/daniel-ospina/swarm) — Multi-tenant organizational data management (teams, products, roles, features; Supabase-backed, connectors for the Tortoise knowledge graph)
