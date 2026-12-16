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
| `requirement` | `product-strategy:requirement` | `A stated need a feature must satisfy` | `venture:condition` | ``A gating requirement attached to a tranche (or a funding agreement) that must be satisfied before it may advance — for example a spend threshold that unlocks the next parcel. Lifecycle: unmet → met. Satisfaction is recorded as the dated `conditionMet` event; this Object holds the current position.`` | **Keep separate** (different definitions) |
| `task` | `dev:issue` / `pm:issue` | `A tracked unit of work (≡ pm:issue)` / `A tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:issue` | `venture:actionItem` | ``An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-progress → done. Completion is recorded as the dated `actionItemCompleted` event.`` | **Keep separate** (different definitions) |
| `issue` (`prefLabel`) / `ticket` (`altLabel`) | `dev:issue` | `A tracked unit of work (≡ pm:issue)` | `pm:issue` | `A tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:issue` | **Keep separate** (same pair as §1 — owner-ruled #15664) |

## 3. Identical-definition check across the live extractor menu

- **0** pairs among the **78** kinds offered in the extractor chooser (`build_master_list()` sections `objects` 18 + `subjects` 6 + `points` 1 + `events` 7 + `pack_kinds` 46, compared as ONE menu) share an identical normalized definition. `document_kinds` (2) is excluded by #14936 (document kinds are not in the chooser).
- Enforced continuously by `tests/test_15664_kind_identity.py`.

## 4. Near-identical same-concept pair (follow-up)

| Pair | Definitions (verbatim) | Same concept? | Verdict |
|---|---|---|---|
| `core:workflow` (`objects`) vs `product-strategy:workflow` (`pack_kinds`) | `A reusable procedural sequence` / `A reusable procedural sequence (core kind; chain step 4)` | **Yes** — `tortoise/skos_kind_resolver.py` maps both spellings to the same deterministic concept id `cpt_ee92caae4b85d1b7` (keyed on `core:objectTypes:core:workflow`), and the pack's `scopeNote` reads "Core procedural sequence kind customized with product-strategy prompt disambiguation (chain step 4)" | **Collapse candidate** — the definitions differ only by an editorial parenthetical, so both names offer one concept in the live menu. **Not collapsed here:** folding one out of the menu changes the shipped `product-strategy` pack vocabulary (and `tests/test_kind_vocabulary_consistency.py` / `tests/test_15784_pack_manifests_skos.py` assert its declaration), so it is a follow-up; the guard's exact-normalized comparison does not flag it. |

## Pending

- #15664's first Done-when bullet — `docs/ONTOLOGY.md` carries the kind-identity rule — is **not done here**: `docs/ONTOLOGY.md` is owner-gated (no modification without Daniel Ospina's explicit approval of the exact diff). This PR lands the inventory + the test and leaves #15664 open (`Refs #15664`) for that bullet.
