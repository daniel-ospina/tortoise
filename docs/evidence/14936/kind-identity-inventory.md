# Cross-pack kind identity inventory (#15664)

Measured against unified SKOS pack manifests on `main` (`626ea9b0b6`, 2026-12-15).

**Owner rule (2026-12-09, #15664):**
- **Same definition → collapse into one kind** (one survives; the other becomes an alias/`equivalentTo` folded out of the extractor menu).
- **Different definitions → keep both**, even when the bare name or a synonym label is shared.

## 1. Bare kind names declared by more than one pack

| Bare name | Pack A | Definition A (verbatim) | Pack B | Definition B (verbatim) | Verdict |
|---|---|---|---|---|---|
| `issue` | `dev:issue` | `A tracked unit of work (≡ pm:issue)` | `pm:issue` | `A tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:issue` | **Keep separate** (owner-ruled #15664 — definitions differ) |

## 2. Shared `prefLabel` / `altLabels` across packs

| Shared label | Concept A | Definition A (verbatim) | Concept B | Definition B (verbatim) | Verdict |
|---|---|---|---|---|---|
| `initiative` / `workstream` | `dev:theme` | `A strategic investment area that groups epics (e.g. scalability, reliability, developer friction)` | `venture:program` | `A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, platform or brand. Lifecycle: proposed → prioritized → active → paused / deprioritized.` | **Keep separate** (different definitions) |
| `product` | `product-strategy:product` | `A marketable offering the company sells` | `venture:asset` | `A produced or protected thing a programme owns — a product, technology, dataset, patent family or other intellectual property. Lifecycle: idea → developing → validated → protected → licensed.` | **Keep separate** (different definitions) |
| `requirement` | `product-strategy:requirement` | `A stated need a feature must satisfy` | `venture:condition` | `A gating requirement attached to a tranche (or a funding agreement) that must be satisfied before it may advance — for example a spend threshold that unlocks the next parcel. Lifecycle: unmet → met. Satisfaction is recorded as the dated conditionMet event; this Object holds the current position.` | **Keep separate** (different definitions) |
| `task` | `dev:issue` / `pm:issue` | `A tracked unit of work` / `A tracked work item (GitHub Issue, Linear issue, Asana task)` | `venture:actionItem` | `An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-progress → done. Completion is recorded as the dated actionItemCompleted event.` | **Keep separate** (different definitions) |

## 3. Identical-definition check across the live extractor menu

- **0** pairs of kinds offered in the same extractor menu (`build_master_list()`) share an identical normalized definition.
- Enforced continuously by `tests/test_15664_kind_identity.py`.
