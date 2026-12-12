---
title: "The unified write-time deduplication service"
type: engineering
domain: platform
doc_status: live
created: 2026-12-11
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: dedup_service.py, write path, D12/O4, Rung 0-3
---

# The unified write-time deduplication service (`#15700`)

> **Status:** implemented in `tortoise/dedup_service.py`. This document is the
> design record: what the service decides, in what order, what constrains it, and
> what it does **not** claim.

## 1. Why one service

Before `#15700` the write path held five deduplication implementations, and they
disagreed about defaults, about matching, and about what a fold may touch:

| site | what it matched | its problem |
|---|---|---|
| `sdk._resolve_dedup_hit` | `(pointKind, key)` / `(pointKind, content_hash)` | exact only, and its NOOP handler gated the fold on the surviving Point's `pt_` id, so a cross-document re-ingest of an SDK-minted claim **lost the new Source** |
| `dedup_classify` | in-capture exact + word overlap | a second composition of the same primitives, so it could disagree with the classifier about the same pair |
| `extractor_v2.classify_consolidation` | cross-capture lexical ladder | the conservative two-way content arm refused every genuine re-wording |
| `batch_normalise.identity_outcome` | the SOURCE axis of a fold | derived separately from the node axis |
| `near_dup_merge` | attachment-union fusion, gated on `flagged` | off by default |

One engine, one vocabulary, one guard. Every site above now calls
`dedup_service` (or `canonical_fold`, its single fold test), and
`tests/test_15700_unified_dedup.py` pins the behaviours;
`tools/measure_reingest_dedup.py` measures them.

## 2. The five outcomes

| outcome | mints a Point? | what happens |
|---|---|---|
| `NOOP` | no | the claim exists **and already carries this source** |
| `ATTACH_SOURCE` | no | the claim exists; the new `Source` is linked to it |
| `MERGE_ATTACHMENTS` | no | the claim exists and its attachment set must be **unioned** onto the survivor |
| `SUPERSEDE` | yes | a value revision: a new claim for a changed value |
| `NEW` | yes | nothing matched |

`DedupDecision.decision` maps these onto the legacy four-word classifier
vocabulary in exactly one place (`_LEGACY_WORD`), so a caller that still branches
on `NOOP`/`MERGE`/`UPDATE`/`ADD` keeps working and the two vocabularies cannot
drift.

## 3. The four rungs

The order is a **cost ladder**: each rung is more expensive than the one above.

**Rung 0 — document fingerprint (extraction mode).** `compute_extraction_fingerprint`
hashes the document bytes **together with** the extractor version and the active
packs' hash. Identical bytes shipped under a new extractor or a new pack set do
**not** match, because those change the claims the bytes produce — a
bytes-only fingerprint is a stale cache, and a stale cache silently drops
knowledge. A hit means the extraction already happened: the new `Source` is
attached to the surviving (non-terminal) claims and no model call is made.

*Availability:* `sdk._extract_session_v2(..., document_fingerprint=False)`.
**Off by default**, deliberately: the fast path replaces the extractor's own
per-capture receipt (the money abstention, the §4.7 value-without-instant
notice), and the re-capture receipt-parity contract is pinned by
`test_capture_session.py`. A caller that wants "+0 claims, +0 model calls" asks
for it; `force_reextract=True` overrides even that.

**Rung 1 — exact identity (zero model cost).** `(pointKind, key)`,
`(pointKind, content_hash)`, the user-forced `aliases[]` fold (`#15794`), and the
parent-scoped entity identity. The entity leg **delegates** to
`entity_identity.resolve_fold_name` and never mints (a fold-time mint cannot be
journaled, so replay would produce a different id).

⛔ An exact content match is **not automatically a fold**: if the candidate names
an entity the prior does not, folding would drop that evidence, so the decision
falls through to the ladder where `merge_flagged` can authorise the lossless
union.

**Rung 2 — hybrid candidate retrieval, on a dedicated claim budget.**
`retrieve_claim_candidates` ranks the graph-neighbourhood rows (`#15456`) by
lexical overlap, by an exact alias match (a user-forced merge ranks above any
similarity), and by cosine similarity **when the caller has embeddings**.
`budget` is a budget for **claim** candidates specifically, so entity work can
never spend it. In the extractor, `_leg_order` serves the claim leg first and
`_LEG_RESERVED` caps each leg, because either half alone reintroduces starvation
from the other side.

**Rung 3 — the guard, then the decision.** In this order, and the order is the
safety property:

1. **`hard_never_across_difference`** — the unbypassable guard. It keeps every
   dimension D12/O4 names (numbers, names, negations, conditions, dates, scopes,
   role inversions, language, possessive/connective/polarity substitutions) and
   drops only the generic two-way content arm, which is the arm that made a
   re-wording indistinguishable from a substitution.
2. **`value_anchored_paraphrase`** — the deterministic high-confidence arm: same
   value **sequence**, same absolute dates, a shared content anchor. This is the
   "deterministic semantic-threshold auto-fold" the issue names as the
   offline/keyless alternative to a model call.
3. **the adjudicator** — an OPTIONAL injected closed-choice callable, bounded by
   `DedupPolicy.adjudicator_timeout_s`. It may answer only a boolean
   `same_claim` (with a `prior_id`) or `updates_prior`; a free-form verdict is
   **discarded**, because a verdict that can return prose is a verdict that can
   rewrite a canonical claim. A timeout, an exception or an absent adjudicator
   degrades to `NEW` + `possible_duplicate` — the fail-safe direction.

## 4. What constrains it

**D12/O4 — union the attachments, never fuse the claim.** `Point.content` is
canonical and no outcome here rewrites it. A fold attaches the incoming `Source`;
when the candidate names an entity the prior does not, the outcome is
`MERGE_ATTACHMENTS` carrying the union, never a `NOOP` that silently drops the
candidate's evidence.

**Write-time only.** Nothing here runs in `dream.py`, which stays Belief
recomputation. The service is called by the write door that already holds the
candidate.

**No public surface growth.** The service is internal: it unifies behaviour
*behind* the existing write doors, so `TOOL_REGISTRY`, the SDK's public method
set and `docs/ONTOLOGY.md` are untouched.

**Authored writes.** `dedup=True` is the default for `create_entity(type="point")`
and `create_point`. A fold returns `folded_into`, `dedup_outcome`, `dedup_match`
and a `dedup_folded` advisory naming the `dedup=False` bypass. A value revision
is deliberately stored as a **new** claim with `possible_update` instead of
superseding: an 800 ms adjudicator guess must never retire a live authored
belief.

## 5. The residuals, stated rather than hidden

1. **A multi-slot predicate substitution** between two value-equal, name-free
   statements still folds. "The deploy succeeded under load at 3pm" and "the
   deploy failed under stress at 3pm" differ in two content positions, carry the
   same values and no name — nothing in the deterministic vocabulary can read the
   predicate swap. The arm is bounded by the value-agreement precondition (the
   first dimension D12/O4 names) and by the shared anchor; a variant differing in
   **one** content position is refused (`_pure_single_slot_substitution`), a
   re-ordering is refused (`_reordered_content`), and a re-bound value pair is
   refused (the anchor-permutation check). Measured against the whole committed
   `#5080` corpus: **0 of 77** rows are folded by the arm.
2. **The authored candidate window** is the most recently updated live claims of
   the same `pointKind`, capped by the policy budget's fan-out. A paraphrase
   whose prior falls outside it is minted, not folded — the fail-safe direction
   — and the miss is visible as a duplicate rather than as silence. On a
   Postgres-backed deployment the claim text is full-text indexed
   (`record_lexical`) and the FTS/vector leg should seed the window.
3. **`claim_write_lock` is process-local.** It serialises the check-then-create
   window inside one process (`#9879`); across processes the backstop is the
   identity itself (a content-addressed id makes the duplicate impossible) and
   the caller's idempotent merge. A distributed lock is not claimed.
4. **Rung 0 is opt-in** (see §3), so the "+0 model calls" indicator is delivered
   to callers that ask for it rather than to every existing capture.

## 6. How the change was graded

`tools/measure_reingest_dedup.py` is the instrument (`#15770`). Before and after
this change, on the same tree family:

| metric | before | after |
|---|---|---|
| `paraphrase_duplicate_points` | 2 | **0** |
| `paraphrase_source_attachments` | 0 | **2** |
| `exact_minted_id_skipped_folds` (witness lost) | 3 | **0** |
| `exact_minted_id_source_link_delta` | 0 | **3** |
| `paraphrase_narrow_folded` | False | **True** |
| `authored_paraphrase_folded` | False | **True** |
| `never_across_unsafe_folds` / hostile / collapsed / rivals closed | 0 | **0** |

`precision_clean=True recall_clean=True`, `improvements=6 regressions=none`.

⛔ The instrument grades the **strict** ladder on axis 3 while the new arm's
precision is pinned by `tests/test_15700_unified_dedup.py`; both readings are
published in the receipt's `coverage`, and neither is a substitute for the other.
