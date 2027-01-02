---
title: "Engineering Wiki — Synthesis"
type: synthesis
domain: platform
doc_status: draft
subjects.team: organisation-design-team
created: 2026-07-29
aboutSubjects: tortoise
aboutObjects: tortoise
---

# Engineering Wiki — Synthesis

## Core Thesis

El Dato's engineering platform provides the infrastructure for the epistemic graph (Tortoise), Supabase backend, and agent/SDK operations. The platform must be correct, performant, and debuggable — inference accuracy bugs are P0.

## Key Entities

- **Tortoise EP (Expectation Propagation):** Beta-distributed belief propagation engine for the epistemic graph. Uses natural parameter space messages with Gauss-Jacobi quadrature moment projection.
- **SVBP (Stein Variational Belief Propagation):** Particle-based alternative to EP using SVGD. Handles multi-modal distributions but at 10-50× EP's computational cost.
- **Operator weights:** Graph-derived edge weights for EP factors — source tier, time decay, mitigation status, edge density, context tags.

## Key Concepts

- **Directed vs Bidirectional IMPL:** IMPL edges (A supports B) are semantically directed. Standard EP treats all edges as undirected factor graph edges, sending back-messages that cause false cascades. Making IMPL directional in TortoiseEP fixes the convergent argument bug.
- **Convergent argument bug:** Multiple T0 sources supporting a claim produce LOWER confidence than fewer sources. Root causes: bidirectional IMPL back-messages + edge density penalty using `min()` across all outputs.

## Active Debates

- Should directional IMPL be the default at the cost of losing backward information through IMPL chains? (Resolved: yes — the information loss is semantically correct.)
- Is SVBP a viable refinement for Beta beliefs, or should it be reserved for multi-modal NAND camp detection? (Deferred — revisit when needed.)
- **Stale facts: is a readable flag enough?** Policy B (#5038, 2026-09-24) requires a stale belief to stay *"still there, still readable, and flagged"*. The agent-memory literature measures that a visible revocation label is *not* acted on — five systems return the revoked fact and outrank its replacement (arXiv 2609.08258); new evidence reaches retrieval in 77.5% of cases but only 3.3% of old entries are judged as needing an update (arXiv 2605.06527). **OPEN — the enforcement half is a reopen of Policy B, not an implementer's call.**

## Recent Research

- 2027-01-02 · [Approved visitor analytics decision](https://github.com/daniel-ospina/tortoise/issues/17704#issuecomment-8300811242). Keep separate, reversible choices on the website and at sign-up. A shared cookie would reach other subdomains. Leave home and help unchanged, keep dashboard recording off and skip Clarity. Hold Google publication for separate approval after checking what the live tags send.
- 2026-12-29 · Visitor consent (high confidence for script order, unverified for data delivery). In five offline cases the [consent script](../../../website/consent.js) inserted PostHog before reading the saved preference. It inserted Google Tag Manager only in the two acceptance cases. Check withdrawal and actual requests against the [privacy notice](../../../website/privacy.html) and [processing agreement](../../../website/dpa.html) before extending coverage. The public tag file lacked the expected Google Analytics ID. Private versions and runtime destinations remain unverified. [Microsoft describes Clarity as a controller](https://learn.microsoft.com/en-us/clarity/faq/), so verify its contractual role before considering it. No recording or publication was authorized.

- 2026-09-25: #5038 O3 — where the source-version currency check lives. The placement (read-time comparison on the existing extraction link, no stored `status`, existing read surfaces) is **already decided** by Policy B; withholding stale points is a **reopen**, not an adoption. Anchor delivered as #5256. See `docs/research/2026-09-25-5038-source-currency-read-path.md`.
- 2026-08-07: #338 service-model research — Tortoise already runs as a hosted service (Fly.io, MCP Streamable HTTP at /mcp, 58 tools, tenant tt_ keys); gap is positioning (README/docs library-first) + license consistency (README=BSL vs LICENSE=AGPLv3 vs pyproject=MIT; DEC-002 ranked AGPLv3-dual 0.906 > BSL 0.8875). See `docs/research/2026-08-07-338-service-model.md`.
- 2026-07-29: EP convergent argument fix evaluation (see log.md INGEST entry)
