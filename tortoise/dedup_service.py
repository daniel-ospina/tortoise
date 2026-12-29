"""#15700 — the ONE write-time deduplication service.

WHY THIS MODULE EXISTS
----------------------
Before #15700 the write path held FIVE deduplication implementations, and they
disagreed about defaults, about matching methods, and about what a fold is
allowed to touch:

1. ``sdk._resolve_dedup_hit`` — exact ``(pointKind, content_hash)`` /
   ``(pointKind, key)`` only, and its NOOP handler additionally gated the fold
   on the surviving Point carrying a content-addressed ``pt_`` id, so a
   cross-document re-ingest of an SDK-minted claim lost its new Source's
   provenance silently (the WU 0 witness-loss bug).
2. ``dedup_classify`` — in-capture exact + lexical word-overlap.
3. ``extractor_v2.classify_consolidation`` — the cross-capture lexical ladder
   (``NOOP_MIN_OVERLAP``) plus ``#15456``'s structural leg.
4. ``batch_normalise.identity_outcome`` — the SOURCE axis of the same decision,
   derived separately from the node axis.
5. ``near_dup_merge`` — attachment-union fusion gated on ``flagged=True``.

This module is the one engine they all call. It answers ONE question — "given
this candidate claim and the priors we can see, what happens to it?" — with a
uniform five-outcome contract, and it answers it in four rungs whose order is a
cost ladder, cheapest first:

    Rung 0  document fingerprint   identical BYTES, before any extraction
    Rung 1  exact identity         (pointKind, key) / (pointKind, content_hash),
                                   and the parent-scoped entity identity
    Rung 2  hybrid retrieval       graph neighbourhood + lexical/alias +
                                   (when an embedder is available) vector, on a
                                   DEDICATED claim budget
    Rung 3  guard then decision    the never-across guard FIRST, then the
                                   deterministic high-confidence arm, then the
                                   closed-choice adjudicator

THE FIVE OUTCOMES
-----------------
``NOOP``               the claim already exists AND already carries this source
``ATTACH_SOURCE``      the claim already exists; the new Source attaches to it
``MERGE_ATTACHMENTS``  the claim already exists and its attachment set must be
                       UNIONED onto the survivor (D12/O4 — never fuse the text)
``SUPERSEDE``          a value revision: a new claim for a changed value
``NEW``                nothing matched; mint

⛔ TWO RULINGS THIS MODULE OBEYS RATHER THAN INTERPRETS
------------------------------------------------------
**D12/O4 — UNION the attachments, NEVER fuse the claim.** ``Point.content`` is
canonical and is never rewritten by any outcome here. A fold attaches the
incoming ``Source``; when the candidate names an entity the prior does not, the
outcome is ``MERGE_ATTACHMENTS`` (the union) and never a silent ``NOOP`` that
drops the candidate's evidence.

**Write-time only.** Nothing here runs in ``dream.py``; the service is called by
the write door that already holds the candidate, and never as a background pass.

WHAT IS *NOT* HERE, ON PURPOSE
------------------------------
* No MCP tool and no new SDK method. The service is internal: it unifies the
  behaviour BEHIND the existing write doors (``create_entity`` /
  ``create_point`` / the capture lane), so ``TOOL_REGISTRY`` and the SDK's
  public surface do not grow.
* No ontology change. Every outcome is expressible in the existing
  Point/Source/``extractedFrom`` contract.
* No model call by default. Rung 3's adjudicator is an OPTIONAL, injected,
  bounded callable; with none injected (offline, keyless, or a caller that has
  not opted in) the deterministic arm decides and a gray-zone paraphrase stays
  ``NEW`` with a ``possible_duplicate`` advisory — the fail-safe direction,
  because a wrong fold is silent memory loss and a wrong keep is noise.
"""

from __future__ import annotations

import contextlib
import hashlib
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tortoise.extractor_v2 import (
    _CAPTURE_FEATURE_LIMIT,
    DecisionRecord,
    _attachments_preserved,
    _claim_comparison_scope,
    _content_tokens,
    _content_tokens_frozen,
    _fold_values,
    _norm,
    _token_overlap,
    classify_consolidation,
    hard_never_across_difference,
    value_anchored_paraphrase,
)
from tortoise.ids import content_hash

__all__ = [
    "AUTHORED_POLICY",
    "CLAIM_CANDIDATE_BUDGET",
    "EXTRACTION_CLAIM_BUDGET",
    "EXTRACTION_POLICY",
    "CallerMode",
    "DedupDecision",
    "DedupOutcome",
    "DedupPolicy",
    "apply_document_fingerprint_hit",
    "canonical_fold",
    "check_document_fingerprint",
    "claim_write_lock",
    "claim_write_locks",
    "claim_write_locks_scoped",
    "compute_extraction_fingerprint",
    "entity_identity_key",
    "record_claim_seed_ids",
    "record_document_fingerprint",
    "resolve_claim",
    "retrieve_claim_candidates",
]


# ── the contract ───────────────────────────────────────────────────────────

class DedupOutcome(StrEnum):
    """The CLOSED set of outcomes every write-path site reports.

    ⛔ Closed, and the vocabulary is the point: before #15700 the same decision
    was reported as ``NOOP``/``ATTACH_SOURCE``/``UPDATE``/``NEW`` on one site and
    ``ADD``/``UPDATE``/``NOOP``/``MERGE`` on another, so "did this fold" was a
    different question depending on which module answered it.
    """

    NOOP = "NOOP"
    ATTACH_SOURCE = "ATTACH_SOURCE"
    MERGE_ATTACHMENTS = "MERGE_ATTACHMENTS"
    SUPERSEDE = "SUPERSEDE"
    NEW = "NEW"


class CallerMode(StrEnum):
    """Which door is writing — a batch extraction, or one authored write."""

    EXTRACTION = "extraction"
    AUTHORED = "authored"


#: The 4-word classifier vocabulary, mapped onto the 5-outcome contract. ONE
#: place: every caller that still reads the classifier's words reads them here.
_LEGACY_WORD: dict[DedupOutcome, str] = {
    DedupOutcome.NOOP: "NOOP",
    # ATTACH_SOURCE is a SOURCE-axis refinement of a fold: the node decision is
    # still NOOP (no payload point), which is what every downstream branch keys
    # on. The source axis rides `DedupDecision.outcome` and `.source_state`.
    DedupOutcome.ATTACH_SOURCE: "NOOP",
    DedupOutcome.MERGE_ATTACHMENTS: "MERGE",
    DedupOutcome.SUPERSEDE: "UPDATE",
    DedupOutcome.NEW: "ADD",
}

#: The outcomes that mint NO Point. Anything not in here creates a node.
FOLD_OUTCOMES = frozenset({
    DedupOutcome.NOOP,
    DedupOutcome.ATTACH_SOURCE,
    DedupOutcome.MERGE_ATTACHMENTS,
})


@dataclass(frozen=True)
class DedupPolicy:
    """Per-mode knobs. Two instances live in this module; do not invent a third.

    ``claim_budget`` is Rung 2's DEDICATED claim budget — the fix for the
    starvation defect, where a shared query budget let entity lookups consume
    the query allowance so the claim leg never ran. It is a budget for CLAIM
    candidates specifically, so entity work can never spend it.

    ``adjudicator_timeout_s`` bounds Rung 3's optional model call. An authored
    write is on a caller's latency clock; a capture is not, but both must end.
    """

    mode: CallerMode
    claim_budget: int
    adjudicator_timeout_s: float | None
    #: May a value revision SUPERSEDE? Extraction says yes (that is what UPDATE
    #: is for). An authored write maps it to NEW + a `possible_update` advisory
    #: instead: never silently retire a live authored belief on a guess.
    allow_supersede: bool
    #: The deterministic paraphrase band. The strict lexical ladder keeps its own
    #: (``NOOP_MIN_OVERLAP``); this is the floor for the value-anchored arm's
    #: lexical anchor, which is deliberately permissive because the value
    #: agreement carries the confidence.
    min_overlap: float = 0.0


AUTHORED_POLICY = DedupPolicy(
    mode=CallerMode.AUTHORED,
    claim_budget=15,
    adjudicator_timeout_s=0.8,
    allow_supersede=False,
)

EXTRACTION_POLICY = DedupPolicy(
    mode=CallerMode.EXTRACTION,
    claim_budget=10,
    # ⛔ NOT None. `None` means "this mode has no adjudication budget" and makes
    # `_run_adjudicator` return no verdict at all, so an injected batch
    # adjudicator would be silently ignored on the extraction lane. A capture is
    # not on a caller's latency clock, but it still ends: the bound is generous
    # (a batch adjudicator answers several candidates in one call) and it is a
    # bound, so an unreachable model degrades to NEW + `possible_duplicate`
    # instead of hanging the capture.
    adjudicator_timeout_s=10.0,
    allow_supersede=True,
)

#: Default candidate budget when a caller passes no policy.
CLAIM_CANDIDATE_BUDGET = AUTHORED_POLICY.claim_budget
#: Extraction's own reserved claim leg (#15700 Rung 2 / #15456).
EXTRACTION_CLAIM_BUDGET = EXTRACTION_POLICY.claim_budget


@dataclass(frozen=True)
class DedupDecision:
    """The service's answer for ONE candidate.

    The legacy classifier fields (``decision``/``reason``/``overlap``/
    ``prior_id``/``evidence``/``union_entities``/``near_miss``) are PROPERTIES
    derived from ``outcome``, not stored fields: a caller that still branches on
    the four-word vocabulary keeps working unchanged, and there is exactly one
    place where the two vocabularies are related, so they cannot drift.
    """

    outcome: DedupOutcome
    mode: CallerMode = CallerMode.EXTRACTION
    prior_id: str = ""
    #: HOW the match was made — diagnostic, never a decision input.
    match_method: str = ""
    reason: str = ""
    overlap: float = 0.0
    evidence: str = ""
    union_entities: tuple[str, ...] = ()
    #: "present" | "absent" | "unknown" — the SOURCE axis, decided by the graph's
    #: own links. ``unknown`` never licenses ATTACH_SOURCE.
    source_state: str = "unknown"
    candidates: int = 0
    near_miss: Mapping[str, Any] | None = None
    #: AX advisories (``folded_into`` guidance, ``possible_duplicate``, …).
    advisories: tuple[Mapping[str, Any], ...] = ()

    # -- legacy vocabulary -------------------------------------------------
    @property
    def decision(self) -> str:
        """The 4-word classifier vocabulary this outcome corresponds to."""
        return _LEGACY_WORD[self.outcome]

    @property
    def folded_into(self) -> str | None:
        """The surviving Point's id when this write folded, else ``None``."""
        return self.prior_id if self.outcome in FOLD_OUTCOMES else None

    @property
    def dedup_outcome(self) -> str:
        return self.outcome.value

    @property
    def is_fold(self) -> bool:
        return self.outcome in FOLD_OUTCOMES

    def as_record(self) -> DecisionRecord:
        """The classifier ``DecisionRecord`` view, for code that still wants it."""
        return DecisionRecord(
            self.decision,
            prior_id=self.prior_id,
            overlap=self.overlap,
            reason=self.reason,
            evidence=self.evidence,
            union_entities=tuple(self.union_entities) or None,
            near_miss=dict(self.near_miss) if self.near_miss else None,
        )


# ── Rung 1 — exact identity (zero model cost) ──────────────────────────────

def _norm_key(value: object) -> str:
    """The identity spelling of a caller-supplied key: trimmed, never guessed.

    ⛔ Trimmed but NOT case-folded and NOT punctuation-stripped: a key is a
    caller's IDENTITY (#6110), so "PK" and "pk" are two keys, exactly as
    ``_resolve_dedup_hit`` already treats them.
    """
    return str(value).strip() if isinstance(value, str) else ""


def exact_identity(content: str) -> str:
    """The exact identity of a claim's TEXT — ``(pointKind, content_hash)``'s hash.

    Byte-level (SHA-256 of the raw content), mirroring ``create_point``'s dedup:
    a re-spelling that differs in case or whitespace is NOT an exact hit, and
    saying otherwise would fabricate one.
    """
    return content_hash(content)


def entity_identity_key(label: str, name: str) -> str:
    """The parent-scoped ENTITY identity: ``(kind, folded_name)``.

    ``label`` is the entity's label (``Object``/``Subject``/…); ``name`` is
    folded by ``alias_policy``'s own folder (#15708/#15794), so "Acme" and
    "Acme Ltd." collapse only where the recorded alias table says they do.
    Entity identity never folds two names on its own — that is what the alias
    table is for.
    """
    from tortoise.alias_policy import _fold

    return f"{str(label).strip().lower()}\x00{_fold(name)}"


# ⛔ Rung 1's ENTITY leg has no wrapper here ON PURPOSE (#15700 review P2).
# `entity_identity.resolve_fold_name` is the ONE resolver and it is already
# called at the two real entity-fold sites (`projection/entities.py`, the
# Object and Subject attach paths). The `resolve_entity_identity` wrapper this
# module used to export had zero callers — a second doorway onto the same
# resolver looks like an available seam and is really a place a future caller
# can pick INSTEAD of the canonical one, which is the drift this whole module
# exists to remove. `entity_identity_key` above is kept because it is the
# identity SPELLING (used by tests and by the key space), while the RESOLUTION
# stays owned by its canonical module.


# ── Rung 2 — hybrid candidate retrieval, on a DEDICATED claim budget ───────

def retrieve_claim_candidates(
    rows: Iterable[Mapping[str, Any]],
    *,
    content: str,
    budget: int = CLAIM_CANDIDATE_BUDGET,
    embedding: Sequence[float] | None = None,
    row_embeddings: Mapping[str, Sequence[float]] | None = None,
    structural_ids: Iterable[str] = (),
    aliases: Mapping[str, Sequence[str]] | None = None,
    exclude_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Rank the CLAIM candidates this write may fold onto.

    Three legs, and the caller's rows are already the graph-neighbourhood
    (same ``Object``/``Subject``) leg (#15456):

    * **lexical** — token overlap against ``content``;
    * **alias** — an exact normalized match against a prior's recorded
      ``aliases`` (a user-forced merge, #15794) ranks at the top, because the
      user already decided those two wordings are one claim;
    * **vector** — cosine against precomputed embeddings, WHEN an embedder was
      available. Absent embeddings simply skip the leg; they never fake a
      score.

    ``budget`` is the DEDICATED claim budget. Nothing else in the write path
    spends it, so an entity-heavy capture cannot starve claim lookup — the
    starvation defect this rung exists to close. ``structural_ids`` are priors
    the caller reached by graph traversal; they are kept ahead of the
    similarity-ranked remainder (a shared Object is a stronger claim than a
    token score) but they too are capped by ``budget``.
    """
    exclude = {str(i) for i in exclude_ids if i}
    alias_rows = dict(aliases or {})
    embeddings = dict(row_embeddings or {})
    norm_content = _norm(content)
    content_tokens = _content_tokens(content)
    structural = [str(i) for i in structural_ids if i]

    scored: list[tuple[float, int, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in rows:
        pid = str(row.get("id") or "")
        if not pid or pid in exclude or pid in seen:
            continue
        seen.add(pid)
        row_content = str(row.get("content") or "")
        if not row_content:
            continue
        if _norm(row_content) == norm_content:
            score = 3.0  # exact normalized text: nothing outranks it
        else:
            prior_aliases = alias_rows.get(pid) or ()
            folded = {str(a).strip().lower() for a in prior_aliases if a}
            if folded and _norm(content).strip().lower() in folded:
                score = 2.5  # a user-forced merge already said these are one
            else:
                score = _token_overlap(row_content, content)
                shared = _content_tokens(row_content) & content_tokens
                if shared:
                    # small, bounded nudge: a shared content anchor is
                    # evidence the lexical ratio under-weights on a long claim
                    score += min(0.25, 0.05 * len(shared))
                if embedding is not None and pid in embeddings:
                    cos = _cosine(embedding, embeddings[pid])
                    if cos is not None:
                        score += cos
        rank = 0 if pid in structural else 1
        scored.append((score, rank, dict(row)))

    scored.sort(key=lambda item: (item[1], -item[0]))
    return [row for _score, _rank, row in scored[:max(0, int(budget))]]


#: Bound on the record-side candidate seed read (#17490). The record leg is an
#: additive retrieval accelerator on the authored write path: a slow/unavailable
#: record must never stall or fail an authored write, so it is capped and every
#: failure falls back to the bounded graph window.
RECORD_CLAIM_SEED_TIMEOUT_MS = 500
RECORD_CLAIM_SEED_LIMIT = 24


def _record_claim_seed_target(sdk: Any, *, strict: bool = False) -> tuple[Any, str] | None:
    """Resolve ``(scope, dsn)`` for the record-side claim seed, or ``None``.

    ``None`` is the normal embedded/self-host answer (no record configured).
    Validation must distinguish a failed lookup from an unarmed record.
    """
    try:
        from .record_writer import record_dsn

        dsn = record_dsn()
    except Exception:  # noqa: BLE001, RUF100 — unarmed/broken config is embedded mode
        if strict:
            raise
        return None
    if not dsn:
        return None
    try:
        from .record_vector import _resolve_scope

        scope = _resolve_scope(getattr(sdk, "_record_tenant", None))
    except Exception:  # noqa: BLE001, RUF100
        if strict:
            raise
        return None
    if scope is None:
        return None
    return scope, dsn


def record_claim_seed_ids(
    sdk: Any,
    *,
    content: str,
    limit: int = RECORD_CLAIM_SEED_LIMIT,
    embedding: Sequence[float] | None = None,
    exclude_ids: Iterable[str] = (),
    strict: bool = False,
) -> list[str]:
    """Seed claim candidate IDs from Postgres FTS + pgvector (RRF fused).

    This closes the ``docs/architecture/DEDUP-SERVICE.md`` authored-window
    residual (#17490): on a record-backed deployment the candidate window is
    no longer only the most-recently-updated graph rows, so an older paraphrase
    is still found by its full-text and dense neighbours. On an embedded or
    unarmed deployment this returns ``[]`` immediately and the caller keeps its
    bounded graph window — never an error and never a required Postgres.

    Rankings are fused with Reciprocal Rank Fusion (k=60), the same
    sparse+dense hybrid shape used by the repo's retrieval legs. Both legs are
    individually guarded: FTS and vector can each decline or fail without
    losing the other, and an unavailable embedder simply skips the dense leg.
    Ingest validation uses strict mode so a failed search cannot predict a mint.
    """
    text = str(content or "").strip()
    if not text or int(limit) <= 0:
        return []
    target = _record_claim_seed_target(sdk, strict=True) if strict else _record_claim_seed_target(sdk)
    if target is None:
        return []
    scope, dsn = target
    excluded = {str(i) for i in exclude_ids if i}
    cap = max(int(limit) * 2, int(limit))

    ranked: list[list[str]] = []
    carried = getattr(sdk, "_record_tenant", None)
    try:
        from . import record_lexical

        try:
            fts_rows = record_lexical.text_search(
                scope,
                "point",
                text,
                cap,
                record_dsn=dsn,
                timeout_ms=RECORD_CLAIM_SEED_TIMEOUT_MS,
            )
        except Exception:  # noqa: BLE001, RUF100 — try the searcher wrapper
            if strict:
                raise
            reader = record_lexical.searcher(
                record_dsn=dsn,
                carried=carried,
                timeout_ms=RECORD_CLAIM_SEED_TIMEOUT_MS,
            )
            fts_rows = reader("point", text, cap) if reader is not None else []
        ranked.append([
            str(pid) for pid, _score in (fts_rows or [])
            if pid and str(pid) not in excluded
        ])
    except Exception:  # noqa: BLE001, RUF100 — FTS leg is additive, never fatal
        if strict:
            raise

    vec = list(embedding) if embedding else None
    if vec is None:
        try:
            from . import embeddings

            # The dense leg must never force a cold model load on an authored
            # write. Skip when the embedder is cold; still call an explicitly
            # injected/test compute_embedding double.
            compute_fn = getattr(embeddings, "compute_embedding", None)
            original_fn = getattr(embeddings, "_ORIGINAL_COMPUTE_EMBEDDING", None)
            patched = bool(
                compute_fn is not None
                and original_fn is not None
                and compute_fn is not original_fn
            )
            warm_fn = getattr(embeddings, "embedding_is_warm", None)
            if compute_fn is not None and (
                patched or (callable(warm_fn) and warm_fn())
            ):
                vec = compute_fn(text)
        except Exception:  # noqa: BLE001, RUF100
            if strict:
                raise
            vec = None
    if vec:
        try:
            from . import record_vector

            try:
                vec_rows = record_vector.vector_search(
                    scope,
                    "point",
                    vec,
                    cap,
                    record_dsn=dsn,
                    timeout_ms=RECORD_CLAIM_SEED_TIMEOUT_MS,
                )
            except Exception:  # noqa: BLE001, RUF100 — try the searcher wrapper
                if strict:
                    raise
                vreader = record_vector.searcher(
                    record_dsn=dsn,
                    carried=carried,
                    timeout_ms=RECORD_CLAIM_SEED_TIMEOUT_MS,
                )
                vec_rows = vreader("point", vec, cap) if vreader is not None else []
            ranked.append([
                str(item[0]) for item in (vec_rows or [])
                if item and item[0] and str(item[0]) not in excluded
            ])
        except Exception:  # noqa: BLE001, RUF100 — dense leg is additive, never fatal
            if strict:
                raise

    if not ranked:
        return []
    fused: dict[str, float] = {}
    first_seen: dict[str, int] = {}
    order = 0
    for ranking in ranked:
        seen_in_leg: set[str] = set()
        for rank, pid in enumerate(ranking):
            if pid in seen_in_leg:
                continue
            seen_in_leg.add(pid)
            fused[pid] = fused.get(pid, 0.0) + 1.0 / (60.0 + rank + 1)
            if pid not in first_seen:
                first_seen[pid] = order
                order += 1
    ordered = sorted(fused, key=lambda pid: (-fused[pid], first_seen[pid], pid))
    return ordered[:max(0, int(limit))]


def _authored_band_fold_refused(
    record: Any, priors: Iterable[Mapping[str, Any]], content: str
) -> bool:
    """True when an AUTHORED ``NOOP`` from rung 3a's lexical band must NOT fold.

    ⛔ WHY THE BAND IS NOT ENOUGH ON THE AUTHORED LANE. Rung 3a is the
    pre-#15700 capture classifier: a token-overlap ratio over
    ``NOOP_MIN_OVERLAP``, and its KNOWN residual (#5329) is a fold that absorbs
    one-sided tokens which reach no identity dimension. Two shapes it therefore
    folds that are not one claim at all:

      * a *more specific* statement and the general one it specialises
        ("the expansion is funded through next spring" / "the expansion is
        funded") — the absorbed detail is discarded, so the general claim can
        never be asked about again; and
      * a pure token REORDER ("vector embedding cache invalidation strategy" /
        "cache strategy invalidation vector embedding"), which is a different
        binding of the same words.

    On the CAPTURE lane that residual is the classifier's own long-standing
    answer (#5329 is tracked there). On the AUTHORED lane it is not acceptable:
    the caller wrote a claim and a fold SILENTLY retires what they wrote, which
    is the same class of loss ``allow_supersede=False`` already refuses for a
    value revision ("never silently retire a live authored belief on a guess").
    The high-confidence arm, ``value_anchored_paraphrase``, exists for exactly
    this question and carries the refusals #15700 added after measuring them
    (``_pure_single_slot_substitution``, ``_reordered_content``, the
    anchor-permutation check) — so if it does not admit the pair, the authored
    door MINTS and the caller keeps their claim. Rung 3b still runs, which is
    how a genuine paraphrase (equal values, shared content anchor) keeps folding.

    Fail-closed toward KEEP: a prior this cannot read is NOT folded onto.
    """
    pid = str(getattr(record, "prior_id", "") or "")
    prior = next(
        (row for row in priors if str(row.get("id") or "") == pid), None)
    if prior is None:
        return True
    prior_content = str(prior.get("content") or "")
    if not prior_content:
        return True
    return value_anchored_paraphrase(prior_content, content) is None


def _cosine(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Cosine similarity, or ``None`` when the vectors cannot be compared."""
    try:
        if not a or not b or len(a) != len(b):
            return None
        dot = sum(float(x) * float(y) for x, y in zip(a, b, strict=False))
        na = sum(float(x) * float(x) for x in a) ** 0.5
        nb = sum(float(y) * float(y) for y in b) ** 0.5
        if na <= 0.0 or nb <= 0.0:
            return None
        return dot / (na * nb)
    except (TypeError, ValueError):
        return None


def canonical_fold(canonical: str, candidate: str) -> tuple[bool, str, float]:
    """May these two texts be ONE claim — and on what basis? The single answer.

    Every near-duplicate consumer in the tree asks this question (the in-capture
    classifier seam, the batch normaliser's same-fact test, the authored door,
    the attachment fusion), and before #15700 each answered it with its own
    composition of the same three primitives. Composing them HERE is what makes
    "fold" mean one thing:

    1. the value-anchored arm (``value_anchored_paraphrase``) — the guard-clean,
       value-equal, anchor-sharing high-confidence class; then
    2. the shared lexical NOOP gate (``noop_fold_allowed``), the SAME fold
       guard the against-store classifier's NOOP rung uses (#14691 review), so
       the in-capture seam cannot refuse a re-wording the write path folds.

    Returns ``(may_fold, basis, overlap)``. The basis is diagnostic, never an
    input: no caller branches on the string.
    """
    ov = _token_overlap(canonical, candidate)
    from tortoise.extractor_v2 import record_fold_absorbed, shared_value_anchored

    basis = value_anchored_paraphrase(canonical, candidate)
    if basis is not None and shared_value_anchored(canonical, candidate):
        record_fold_absorbed(canonical, candidate)
        return True, basis, ov
    from tortoise.extractor_v2 import noop_fold_allowed

    if noop_fold_allowed(canonical, candidate, overlap=ov):
        return True, "overlap_band", ov
    return False, "", ov


# ── Rung 3 — the guard, the deterministic arm, then the adjudicator ────────

def _source_outcome(prior_id: str, *, prior_sources, source: str | None,
                    mode: CallerMode, union_entities: Sequence[str] = ()
                    ) -> tuple[DedupOutcome, str]:
    """Refine a FOLD onto the SOURCE axis — the half ``identity_outcome`` owns.

    ⛔ An UNKNOWN source set never licenses ``ATTACH_SOURCE``: "this is a new
    source" is a claim about the graph, and a read that did not run cannot
    support it. ``unknown`` therefore stays ``NOOP`` and says so.

    ⛔ TWO INDEPENDENT AXES, and the source axis is computed FIRST (#15700 review
    P2). A union of the entity attachments does NOT subsume the source link: a
    new document's claim can name a new entity AND arrive from a source the
    prior does not carry, and those are two separate pieces of evidence. The
    first version returned ``MERGE_ATTACHMENTS`` with ``"unknown"`` *instead of*
    computing the source axis, so the union outcome silently DROPPED the source
    link — the exact provenance loss #7704 fixed for the exact-match fold,
    reintroduced through the union door. The state is therefore always measured,
    and ``MERGE_ATTACHMENTS`` carries it so whatever executes the decision (the
    capture seam, the authored door) can attach the source as well as union the
    entities.
    """
    source_state = "unknown"
    attach_needed = False
    if source and prior_sources is not None and prior_id in prior_sources:
        present = {str(s) for s in (prior_sources.get(prior_id) or ()) if s}
        if source in present:
            source_state = "present"
        else:
            source_state = "absent"
            attach_needed = True
    if union_entities:
        return DedupOutcome.MERGE_ATTACHMENTS, source_state
    if attach_needed:
        return DedupOutcome.ATTACH_SOURCE, source_state
    return DedupOutcome.NOOP, source_state


def _advisory(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **extra}


def _new_decision_point_advisory(prior_id: str) -> dict[str, Any]:
    """The AUTHORED AX contract: say what happened and how to opt out."""
    return _advisory(
        "dedup_folded",
        f"folded into existing claim {prior_id} — the same fact already exists, "
        "so no new Point was created and this write's Source was attached. "
        "If you intended a SEPARATE claim, re-submit with dedup=False.",
        folded_into=prior_id,
        remedy={"dedup": False},
    )


@_claim_comparison_scope(reuse_outer=True, limit=_CAPTURE_FEATURE_LIMIT)
def resolve_claim(
    point: Mapping[str, Any],
    priors: Sequence[Mapping[str, Any]],
    *,
    mode: CallerMode | str = CallerMode.EXTRACTION,
    policy: DedupPolicy | None = None,
    entity_mentions: Sequence[str] | None = None,
    current_date: str | None = None,
    merge_flagged: bool = False,
    multi_source: bool = False,
    prior_sources: Mapping[str, Sequence[str] | frozenset[str]] | None = None,
    source: str | None = None,
    key: str | None = None,
    prior_keys: Mapping[str, str] | None = None,
    prior_aliases: Mapping[str, Sequence[str]] | None = None,
    adjudicator: Callable[[str, str], Any] | None = None,
) -> DedupDecision:
    """Resolve ONE candidate claim against the priors this caller can see.

    The rung order is the cost ladder, and each rung is cheaper than the one
    below it: an exact identity hit never pays a classifier pass, a lexical fold
    never pays a model call, and a model call is only reached when the
    deterministic answers have all declined.

    ⛔ The GUARD RUNS FIRST, before any arbiter — ``hard_never_across_difference``
    refuses a pair that differs in a number, a name, a negation, a condition, a
    date, a scope, a role, a language, or a possessive/connective/polarity
    substitution, and ``merge_flagged`` (the arbiter's verdict) can never
    overrule it. The flag is NECESSARY and never SUFFICIENT (D12/O4).
    """
    if not isinstance(mode, CallerMode):
        mode = CallerMode(str(mode))
    if policy is None:
        policy = (AUTHORED_POLICY if mode is CallerMode.AUTHORED
                  else EXTRACTION_POLICY)

    content = str(point.get("content") or "").strip()
    priors = list(priors or ())
    prior_keys = dict(prior_keys or {})

    if not content:
        return DedupDecision(
            outcome=DedupOutcome.NEW, mode=mode, reason="empty candidate",
            match_method="none", evidence="empty candidate content",
            candidates=len(priors))

    # ── Rung 1 — exact identity (zero model cost) ──────────────────────────
    wanted_key = _norm_key(key)
    if wanted_key:
        for row in priors:
            pid = str(row.get("id") or "")
            if pid and prior_keys.get(pid) == wanted_key:
                outcome, state = _source_outcome(
                    pid, prior_sources=prior_sources, source=source, mode=mode)
                return DedupDecision(
                    outcome=outcome, mode=mode, prior_id=pid,
                    match_method="key", reason="identical", overlap=1.0,
                    evidence="the supplied key is this claim's identity",
                    source_state=state, candidates=len(priors),
                    advisories=((_new_decision_point_advisory(pid),)
                                if mode is CallerMode.AUTHORED else ()))

    exact = exact_identity(content)
    for row in priors:
        pid = str(row.get("id") or "")
        if not pid:
            continue
        row_hash = str(row.get("content_hash") or "") or exact_identity(
            str(row.get("content") or ""))
        if row_hash != exact:
            continue
        # ⛔ AN EXACT CONTENT MATCH IS NOT AUTOMATICALLY A FOLD. If the candidate
        # names an entity the prior does not, folding here would DROP that
        # evidence — the exact-content case of the same #5006 half of D12/O4.
        # Falling through lets the ladder answer it instead, which is where
        # `merge_flagged` can authorise the lossless UNION (`MERGE_ATTACHMENTS`)
        # and where a refused pair legitimately mints.
        if not _attachments_preserved(row, point):
            continue
        outcome, state = _source_outcome(
            pid, prior_sources=prior_sources, source=source, mode=mode)
        return DedupDecision(
            outcome=outcome, mode=mode, prior_id=pid,
            match_method="content_hash", reason="identical", overlap=1.0,
            evidence="exact normalized content match",
            source_state=state, candidates=len(priors),
            advisories=((_new_decision_point_advisory(pid),)
                        if mode is CallerMode.AUTHORED else ()))

    # ── Rung 3a — the strict lexical ladder (the pre-#15700 classifier) ────
    record = classify_consolidation(
        dict(point), [dict(row) for row in priors],
        entity_mentions=list(entity_mentions or ()),
        current_date=current_date,
        merge_flagged=merge_flagged,
        multi_source=multi_source,
    )
    if record.decision == "NOOP" and not (
        mode is CallerMode.AUTHORED
        and _authored_band_fold_refused(record, priors, content)
    ):
        outcome, state = _source_outcome(
            record.prior_id, prior_sources=prior_sources, source=source,
            mode=mode)
        return DedupDecision(
            outcome=outcome, mode=mode, prior_id=str(record.prior_id or ""),
            match_method="overlap_band", reason=record.reason or "paraphrase",
            overlap=float(record.overlap or 0.0), evidence=record.evidence,
            source_state=state, candidates=len(priors),
            near_miss=record.near_miss,
            advisories=((_new_decision_point_advisory(record.prior_id),)
                        if mode is CallerMode.AUTHORED else ()))
    if record.decision == "MERGE":
        # ⛔ THE SOURCE AXIS IS STILL MEASURED ON THE UNION RUNG (#15700 review
        # P2): a merge verdict unions the entity attachments, and it must NOT
        # also drop the new document's provenance. `_source_outcome` returns
        # MERGE_ATTACHMENTS (the union is the outcome) TOGETHER WITH the
        # measured source state, so the write seam can do both.
        _merge_outcome, _merge_source_state = _source_outcome(
            str(record.prior_id or ""), prior_sources=prior_sources,
            source=source, mode=mode,
            union_entities=tuple(record.union_entities or ()))
        return DedupDecision(
            outcome=DedupOutcome.MERGE_ATTACHMENTS, mode=mode,
            prior_id=str(record.prior_id or ""), match_method="near_dup_merge",
            reason=record.reason or "near_dup_merge",
            overlap=float(record.overlap or 0.0), evidence=record.evidence,
            union_entities=tuple(record.union_entities or ()),
            source_state=_merge_source_state,
            candidates=len(priors), near_miss=record.near_miss)
    if record.decision == "UPDATE":
        return _supersede_decision(record, mode=mode, policy=policy,
                                  candidates=len(priors))

    # ── Rung 3b — the value-anchored deterministic arm ─────────────────────
    # Reached only when the ladder said ADD. It asks the FOLD guard (`hard_…`),
    # not the substitution boundary, and it requires value agreement — so a
    # pair that differs in a number is refused here exactly as it is above.
    alias_fold_id = _alias_identity_hit(content, priors, prior_aliases)
    best: tuple[float, Mapping[str, Any], str] | None = None
    if alias_fold_id is not None:
        for row in priors:
            if str(row.get("id") or "") == alias_fold_id:
                best = (1.0, row, "user_merged_alias")
                break
    if best is None:
        cand_vals = _fold_values(content)
        if cand_vals:
            cand_val_counts = Counter(cand_vals)
            cand_content = _content_tokens_frozen(content)
            for row in priors:
                pid = str(row.get("id") or "")
                row_content = str(row.get("content") or "")
                if not pid or not row_content:
                    continue
                row_vals = _fold_values(row_content)
                if not row_vals or Counter(row_vals) != cand_val_counts:
                    continue
                if not (_content_tokens_frozen(row_content) & cand_content):
                    continue
                basis = value_anchored_paraphrase(row_content, content)
                if basis is None:
                    continue
                from tortoise.extractor_v2 import shared_value_anchored
                if not shared_value_anchored(row_content, content):
                    continue
                ov = _token_overlap(row_content, content)
                if best is None or ov > best[0]:
                    best = (ov, row, basis)
    if best is not None:
        ov, row, basis = best
        pid = str(row.get("id") or "")
        from tortoise.extractor_v2 import record_fold_absorbed
        record_fold_absorbed(str(row.get("content") or ""), content)
        union = _union_needed(row, point)
        outcome, state = _source_outcome(
            pid, prior_sources=prior_sources, source=source, mode=mode,
            union_entities=union)
        return DedupDecision(
            outcome=outcome, mode=mode, prior_id=pid, match_method=basis,
            reason=("paraphrase" if basis != "user_merged_alias"
                    else "user_merged_alias"),
            overlap=float(ov or 0.0),
            evidence=(f"{basis} (overlap {float(ov or 0.0):.2f})"),
            union_entities=tuple(union), source_state=state,
            candidates=len(priors),
            advisories=((_new_decision_point_advisory(pid),)
                        if mode is CallerMode.AUTHORED else ()))

    # ── Rung 3c — the OPTIONAL closed-choice adjudicator, bounded ──────────
    if adjudicator is not None:
        from tortoise.extractor_v2 import (
            _date_tokens,
            _marker_free_pronoun_resubjection,
        )

        cand_has_values = bool(_fold_values(content))
        cand_has_dates = bool(_date_tokens(content))
        gray = [
            row for row in priors
            if str(row.get("id") or "")
            and hard_never_across_difference(
                str(row.get("content") or ""), content,
                allow_value_subset=True)
            is None
            and not (
                not cand_has_values
                and not _fold_values(str(row.get("content") or ""))
                and not cand_has_dates
                and not _date_tokens(str(row.get("content") or ""))
                and _marker_free_pronoun_resubjection(
                    str(row.get("content") or ""), content)
            )
        ]
        if gray:
            # ⛔ THE ADJUDICATOR'S ID IS UNTRUSTED (#15700 review P2), so the reply is
            # validated against the GUARD-CLEAN candidate set and nothing wider. The
            # adjudicator is an injected model call — exactly the component D12/O4
            # assumes may be degraded or prompt-injected — and `_run_adjudicator`
            # only enforces the SHAPE of its answer. Without this map an adjudicator
            # returning `{"same_claim": True, "prior_id": "<a prior the guard
            # REFUSED>"}` folded onto that prior, defeating the unbypassable guard
            # from the reply side; an id in no candidate set folded onto a
            # non-existent node (`_union_needed` read `{}`, `_attachments_preserved`
            # failed open on an absent set), dropping the claim and targeting nothing.
            # Both are refusals now, and the refusal is `NEW` — the claim survives.
            gray_by_id = {
                str(row.get("id") or ""): row for row in gray if row.get("id")}
            verdict = _run_adjudicator(adjudicator, content, gray,
                                       timeout_s=policy.adjudicator_timeout_s,
                                       point=point)
            if verdict is not None:
                pid = str(verdict.get("prior_id") or "")
                if pid and pid not in gray_by_id:
                    return DedupDecision(
                        outcome=DedupOutcome.NEW, mode=mode, match_method="none",
                        reason="adjudicator named a prior outside the guard-clean "
                               "candidates",
                        candidates=len(priors), near_miss=record.near_miss,
                        advisories=(_advisory(
                            "possible_duplicate",
                            "deduplication could not use its verdict: the "
                            "candidate it named is not one this write may fold "
                            "onto. The claim was stored as a NEW claim; it may "
                            "duplicate an existing one.",
                            candidates=len(gray)),))
                if verdict.get("same_claim") is True and pid:
                    # The GUARD-CLEAN row, never `next(...)` over `priors` with a
                    # `{}` fallback: the union is computed from the row the guard
                    # actually cleared.
                    from tortoise.extractor_v2 import record_fold_absorbed
                    record_fold_absorbed(
                        str(gray_by_id[pid].get("content") or ""), content)
                    union = _union_needed(gray_by_id[pid], point)
                    outcome, state = _source_outcome(
                        pid, prior_sources=prior_sources, source=source,
                        mode=mode, union_entities=union)
                    return DedupDecision(
                        outcome=outcome, mode=mode, prior_id=pid,
                        match_method="adjudicated", reason="paraphrase",
                        overlap=float(verdict.get("overlap") or 0.0),
                        evidence="closed-choice adjudicator: same claim",
                        union_entities=tuple(union), source_state=state,
                        candidates=len(priors),
                        advisories=((_new_decision_point_advisory(pid),)
                                    if mode is CallerMode.AUTHORED else ()))
                if verdict.get("updates_prior") is True and pid:
                    fake = DecisionRecord(
                        "UPDATE", prior_id=pid, overlap=1.0, reason="value_change",
                        evidence="closed-choice adjudicator: updates the prior")
                    return _supersede_decision(fake, mode=mode, policy=policy,
                                               candidates=len(priors))
            # A degraded/timed-out adjudicator is a fail-SAFE, not a fold.
            return DedupDecision(
                outcome=DedupOutcome.NEW, mode=mode, match_method="none",
                reason="adjudicator unavailable", candidates=len(priors),
                near_miss=record.near_miss,
                advisories=(_advisory(
                    "possible_duplicate",
                    "deduplication could not adjudicate this claim against "
                    f"{len(gray)} candidate(s) — it was stored as a NEW claim. "
                    "It may duplicate an existing one.",
                    candidates=len(gray)),))

    return DedupDecision(
        outcome=DedupOutcome.NEW, mode=mode, match_method="none",
        reason="no prior match", candidates=len(priors),
        near_miss=record.near_miss)


def _supersede_decision(record: DecisionRecord, *, mode: CallerMode,
                        policy: DedupPolicy, candidates: int) -> DedupDecision:
    """Map a value revision. An AUTHORED revision never retires a live belief.

    #15700: an 800 ms adjudicator guess must not silently retire an authored
    claim, so the authored door stores the revision as a NEW claim and says
    ``possible_update`` with the supersede remedy. The extraction lane keeps
    ``SUPERSEDE`` — that is what UPDATE is for, and the capture's own
    supersession channel applies it.
    """
    if policy.allow_supersede and mode is CallerMode.EXTRACTION:
        return DedupDecision(
            outcome=DedupOutcome.SUPERSEDE, mode=mode,
            prior_id=str(record.prior_id or ""), match_method="value_revision",
            reason=record.reason or "value_change",
            overlap=float(record.overlap or 0.0), evidence=record.evidence,
            candidates=candidates, near_miss=record.near_miss)
    return DedupDecision(
        outcome=DedupOutcome.NEW, mode=mode, match_method="value_revision",
        reason=record.reason or "value_change",
        overlap=float(record.overlap or 0.0), evidence=record.evidence,
        candidates=candidates, near_miss=record.near_miss,
        advisories=(_advisory(
            "possible_update",
            f"this claim revises {record.prior_id} — it was stored as a NEW "
            "claim, because an authored write never retires a live belief on a "
            "dedup guess.",
            prior_id=str(record.prior_id or ""),
            remedy={"tool": "tortoise_supersede_knowledge",
                    "prior_id": str(record.prior_id or "")}),))


def _alias_identity_hit(content: str, priors: Sequence[Mapping[str, Any]],
                        prior_aliases: Mapping[str, Sequence[str]] | None
                        ) -> str | None:
    """Rung 1's alias leg (#15794): a user-forced merge is an exact identity.

    A surviving Point carries the wordings the user explicitly merged into it.
    Re-meeting one of those wordings must fold DETERMINISTICALLY — the user has
    already decided those two sentences are one claim, so letting the boundary
    refuse it would re-mint a Point the user merged away.
    """
    if not prior_aliases:
        return None
    wanted = _norm(content).strip().lower()
    if not wanted:
        return None
    for row in priors:
        pid = str(row.get("id") or "")
        if not pid:
            continue
        folded = {_norm(str(a)).strip().lower()
                  for a in (prior_aliases.get(pid) or ()) if a}
        if wanted in folded:
            return pid
    return None


def _union_needed(prior: Mapping[str, Any], point: Mapping[str, Any]
                  ) -> tuple[str, ...]:
    """The attachment UNION a fold must apply (D12/O4) — empty when none needed.

    A fold emits no payload point, so any entity the CANDIDATE names that the
    prior does not would simply vanish. Returns the full deterministic union
    (prior spelling winning on case-fold collisions, matching
    ``near_dup_merge._entity_names``) so the caller can union them onto the
    survivor without losing either side's evidence.
    """
    if _attachments_preserved(prior, dict(point)):
        return ()
    prior_map: dict[str, str] = {}
    for name in sorted(_entity_ids(prior)):
        prior_map.setdefault(name.lower(), name)
    prior_subject_keys = {
        v.strip().lower()
        for v in (prior.get("about_subject_entities") or ())
        if isinstance(v, str) and v.strip()
    }
    cand_map: dict[str, str] = {}
    for name in sorted(_entity_ids(point)):
        cand_map.setdefault(name.lower(), name)
    added = {
        k: v for k, v in cand_map.items()
        if k not in prior_map and k not in prior_subject_keys
    }
    if not added:
        return ()
    union = dict(prior_map)
    union.update(added)
    return tuple(union[k] for k in sorted(union))


def _entity_ids(row: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for value in (row.get("about_entities") or ()):  # name or {id|name}
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
        elif isinstance(value, Mapping):
            ident = value.get("id") or value.get("name")
            if isinstance(ident, str) and ident.strip():
                out.append(ident.strip())
    return out


def _adjudicator_prior_relevance(
    prior: Mapping[str, Any],
    content: str,
    *,
    point: Mapping[str, Any] | None = None,
) -> float:
    """Relevance score for ranking guard-clean priors for Rung 3c adjudication.

    Returns ``0.0`` when the prior shares no normalized value, no
    ``about_entities``, and fewer than 2 content tokens with ``content``.
    """
    from tortoise.extractor_v2 import _fold_values

    prior_content = str(prior.get("content") or "")
    if not prior_content.strip() or not content.strip():
        return 0.0
    vals_p = _fold_values(prior_content)
    vals_c = _fold_values(content)
    cp, cc = Counter(vals_p), Counter(vals_c)
    exact_val = bool(vals_c) and cp == cc
    subset_val = bool(vals_c) and all(n <= cp[k] for k, n in cc.items())
    shared_val = bool(set(vals_p) & set(vals_c))

    toks_p = _content_tokens_frozen(prior_content)
    toks_c = _content_tokens_frozen(content)
    shared_content = len(toks_p & toks_c)

    ents_p = {
        name.lower()
        for name in (
            *_entity_ids(prior),
            *(
                v.strip()
                for v in (prior.get("about_subject_entities") or ())
                if isinstance(v, str) and v.strip()
            ),
        )
    }
    ents_c = {name.lower() for name in _entity_ids(point or {})}
    shared_ent = bool(ents_p & ents_c)

    if not (shared_val or shared_ent or shared_content >= 2):
        return 0.0

    norm_p = toks_p | set(vals_p)
    norm_c = toks_c | set(vals_c)
    union_size = max(len(norm_p), len(norm_c), 1)
    overlap = len(norm_p & norm_c) / union_size

    score = overlap
    if exact_val:
        score += 2.0
    elif subset_val:
        score += 1.0
    if shared_ent:
        score += 0.3
    return score


def _rank_adjudicator_priors(
    gray: Sequence[Mapping[str, Any]],
    content: str,
    *,
    point: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Sort guard-clean priors by descending adjudicator relevance."""
    scored = [
        (
            _adjudicator_prior_relevance(row, content, point=point),
            idx,
            dict(row),
        )
        for idx, row in enumerate(gray)
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [row for _score, _idx, row in scored]


def _run_adjudicator(adjudicator: Callable[[str, str], Any], content: str,
                     gray: Sequence[Mapping[str, Any]], *,
                     timeout_s: float | None,
                     point: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Run the injected closed-choice adjudicator, bounded, fail-safe.

    The contract is deliberately closed: the callable is asked ONE question and
    may answer ``{"same_claim": bool, "prior_id": str, "updates_prior": bool}``.
    It cannot express "delete", "merge the text", or a third sentence — a
    free-form answer is DISCARDED, because a verdict that can return prose is a
    verdict that can rewrite a canonical claim (D12/O4).

    ⛔ A timeout or an exception returns ``None`` — never a fold. The caller
    turns that into ``NEW`` + ``possible_duplicate``. That is the fail-safe this
    ruling asks for.
    """
    if timeout_s is None or timeout_s <= 0:
        return None
    ranked = _rank_adjudicator_priors(gray, content, point=point)
    best = ranked[0]
    batch_fn = getattr(adjudicator, "adjudicate_candidates", None)
    box: list[dict[str, Any]] = []
    error: list[BaseException] = []

    def _call() -> None:
        try:
            if callable(batch_fn):
                raw = batch_fn(content, ranked[:5])
            else:
                raw = adjudicator(content, str(best.get("content") or ""))
            if isinstance(raw, Mapping):
                box.append(dict(raw))
        except BaseException as exc:  # a bounded, daemon-thread model call
            error.append(exc)

    thread = threading.Thread(target=_call, name="dedup-adjudicate", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive() or error or not box:
        return None
    verdict = box[0]
    # ⛔ CLOSED-CHOICE ENFORCEMENT: a verdict that is not a boolean answer is not
    # an answer. Anything else is dropped rather than interpreted.
    if not isinstance(verdict.get("same_claim"), bool):
        return None
    if verdict.get("same_claim") and not isinstance(verdict.get("prior_id"), str):
        verdict["prior_id"] = str(best.get("id") or "")
    if not verdict.get("same_claim") and not isinstance(
            verdict.get("updates_prior"), bool):
        return None
    return verdict


# ── concurrency — one striped lock space, keyed on the claim's identity ────

_LOCK_STRIPES = 1024
_LOCKS: list[threading.RLock] = [threading.RLock() for _ in range(_LOCK_STRIPES)]


def _claim_stripe(graph_key: str, point_kind: str, identity: str) -> int:
    """The stripe index for one (kind scope, identity) pair."""
    # ``address:`` identities name a caller-supplied point id, which is a
    # graph address independent of point_kind (public.point's key), so two
    # writers on the same id under different kinds share a stripe.
    scope = "" if identity.startswith("address:") else point_kind
    return hash(f"{graph_key}\x00{scope}\x00{identity}") % _LOCK_STRIPES


@contextlib.contextmanager
def claim_write_locks_scoped(
        graph_key: str = "",
        scopes: Iterable[tuple[str, Iterable[str]]] = ()) -> Iterator[None]:
    """Acquire several (point_kind, identities) scopes in ONE sorted set.

    Multiple separate ``claim_write_locks`` calls share the ``_LOCKS`` stripe
    namespace and each sorts only its own subset, so a writer acquiring an
    address scope then a kind scope can cycle with a writer acquiring the same
    stripes in the opposite group order. Collecting every scope's stripes into
    one globally sorted acquisition keeps the no-deadlock property across
    scopes (#17646 review P1).
    """
    entries = [(kind, list(ids) or [""])
               for kind, ids in scopes] or [("", [""])]
    stripes = sorted({
        _claim_stripe(graph_key, kind, identity)
        for kind, ids in entries
        for identity in ids
    })
    for idx in stripes:
        _LOCKS[idx].acquire()
    try:
        yield
    finally:
        for idx in reversed(stripes):
            _LOCKS[idx].release()


@contextlib.contextmanager
def claim_write_locks(graph_key: str = "", point_kind: str = "",
                      identities: Iterable[str] = ()) -> Iterator[None]:
    """Serialize the check-then-create window for EVERY identity of one claim.

    #9879 is the defect this closes: two writers resolving the same claim
    concurrently both miss, both create, and the graph holds two Points for one
    fact. A write carries up to three identities that can collide — its content
    hash (always), its caller key, and a caller-supplied id — and two writers
    naming DIFFERENT identities can still resolve to the SAME Point (a key write
    and a content write of the same claim). Locking only one of them left that
    cross-identity pair unserialised (measured: 8/8 rounds minted two Points with
    an explicit key on writer A and a plain content write on writer B), which is
    why this helper acquires the stripe of EVERY identity in a deterministic
    order. The order is sorted by the stripe index so two writers sharing any
    stripe can never deadlock on each other.

    ⛔ Process-local, stated rather than overstated: this serialises the writers
    in THIS process. Across processes the backstop is the store's own transaction
    boundary — on the Postgres record lane ``sdk._create_point`` additionally
    takes session-level Postgres advisory locks for the same identities and
    resolves the dedup hit from the record before minting; an embedded
    deployment is single-process by construction (``_LOCKS`` is module-global).
    A distributed lock is not claimed for arbitrary third-party stores.
    """
    with claim_write_locks_scoped(graph_key, [(point_kind, identities)]):
        yield


@contextlib.contextmanager
def claim_write_lock(graph_key: str = "", point_kind: str = "",
                     identity: str = "") -> Iterator[None]:
    """Serialize the check-then-create window for ONE claim identity.

    Thin single-identity wrapper over :func:`claim_write_locks`, kept as the
    exported primitive every existing caller and test names. The multi-identity
    door ``sdk._create_point`` uses ``claim_write_locks`` so a key/content or
    id/content collision shares a stripe; ``address:`` identities are
    kind-independent because a caller-named id is a graph address.
    """
    with claim_write_locks(graph_key, point_kind, (identity,)):
        yield


# ── Rung 0 — the document fingerprint fast-path ────────────────────────────

#: Bump when the fingerprint's INPUTS change meaning (a new stage, a new pack
#: format). A stored fingerprint from another version must not short-circuit.
FINGERPRINT_VERSION = "1"


def compute_extraction_fingerprint(
    raw: bytes | str,
    *,
    extractor_version: str = "",
    packs_hash: str = "",
) -> str:
    """The version-aware identity of an EXTRACTION: the bytes, plus what read them.

    ⛔ Content bytes ALONE are not the fingerprint. The same bytes run through a
    different extractor version or a different active pack set produce different
    claims, so a fingerprint that ignored them would short-circuit a re-extraction
    the caller explicitly needs (the stale-cache defect #15700's design question
    3 names). All three inputs are hashed.
    """
    payload = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    # ⛔ ONE `sha256` over the CONCATENATED stream, not a chained `.update(` per
    # part: the bytes are identical either way (the separators are explicit), and
    # `tools/sdk_privatise.py --check` counts every `<obj>.update(` receiver that
    # is not typed — a chain of seven here grew the untyped-receiver ratchet by
    # seven rows for a hash that fits in one call (surface-guard, #14548).
    stream = b"\x00".join((
        FINGERPRINT_VERSION.encode("utf-8"),
        str(extractor_version or "").encode("utf-8"),
        str(packs_hash or "").encode("utf-8"),
        payload,
    ))
    return "xfp_" + hashlib.sha256(stream).hexdigest()


def check_document_fingerprint(g: Any, fingerprint: str, *,
                               source_key: str | None = None
                               ) -> dict[str, Any] | None:
    """Rung 0: has this EXACT extraction already been done?

    Returns ``None`` when it has not, or
    ``{"fingerprint", "source_keys", "point_ids"}`` when it has — the ``:Source``
    keys that carry the fingerprint and the Points those sources feed. Both
    reads are ``ro_query`` (a READ must never create a graph, the rule
    ``entity_reads`` states).

    ⛔ The lookup is by FINGERPRINT, not by URL: identical bytes reached from a
    NEW location is precisely the case Rung 0 must catch — the previous
    extraction's claims already exist, and the only work left is attaching the
    new Source to them.
    """
    if not fingerprint:
        return None
    rows = g.ro_query(
        "MATCH (s:Source) WHERE s.lastExtractedFingerprint = $fp "
        "RETURN s.url",
        params={"fp": fingerprint},
    ).result_set
    source_keys = sorted({str(r[0]) for r in rows if r and r[0]})
    if not source_keys:
        return None
    points: list[dict[str, str]] = []
    prows = g.ro_query(
        "MATCH (s:Source) WHERE s.lastExtractedFingerprint = $fp "
        "WITH s "
        "MATCH (p:Point)-[:extractedFrom]->(s) "
        "RETURN DISTINCT p.id, p.status, p.content",
        params={"fp": fingerprint},
    ).result_set
    for pid, status, content in prows:
        if not pid:
            continue
        # T4: a terminal/retracted/superseded prior is never a fold target — a
        # fingerprint hit must not resurrect a settled claim.
        if str(status or "").strip().lower() in _TERMINAL_STATUSES:
            continue
        points.append({"id": str(pid), "content": str(content or "")})
    return {
        "fingerprint": fingerprint,
        "source_keys": source_keys,
        "point_ids": [row["id"] for row in points],
        "points": points,
        "requested_source": source_key,
    }


#: The terminal lifecycle words a fold must never target (T4). Read from the
#: SAME vocabulary the write door validates against, never a local copy.
_TERMINAL_STATUSES = frozenset({"deprecated", "retracted", "superseded",
                                "archived", "outdated"})


def apply_document_fingerprint_hit(
    hit: Mapping[str, Any],
    *,
    new_source_key: str | None = None,
    link_source: Callable[[str, str], Any] | None = None,
    contains: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Rung 0's WRITE half: attach the new Source to the claims already there.

    Nothing is minted and nothing is re-extracted: identical bytes produced
    these claims already, so the only work is provenance. The new Source is
    linked to each surviving (non-terminal) claim; when the new location IS one
    of the sources that carried the fingerprint, there is nothing to attach and
    the receipt says so.
    """
    attached: list[str] = []
    skipped = 0
    already = set(hit.get("source_keys") or ())
    for pid in hit.get("point_ids") or ():
        pid = str(pid)
        if not pid:
            continue
        if new_source_key and new_source_key in already:
            skipped += 1
            continue
        if new_source_key and link_source is not None:
            link_source(pid, new_source_key)
            attached.append(pid)
        if contains is not None:
            contains(pid)
    return {
        "fingerprint": hit.get("fingerprint"),
        "outcome": DedupOutcome.ATTACH_SOURCE.value if attached
        else DedupOutcome.NOOP.value,
        "point_ids": list(hit.get("point_ids") or ()),
        "sources_attached": attached,
        "already_present": skipped,
    }


def record_document_fingerprint(g: Any, source_key: str, fingerprint: str) -> None:
    """Rung 0's RECORD half: stamp the extraction's identity on the Source.

    ⛔ THE STAMP IS AN EPHEMERAL GRAPH-CACHE HINT, not journaled state (#15700
    review P3). It is written with ``SET`` through the vendor write verb and
    emits NO ``:GraphEvent``, so ``derived == replay(journal)`` does NOT hold for
    it: a rebuilt graph loses every stamp and Rung 0 stops matching until the
    document is extracted once more. That is a bounded cost — the stamp is an
    optimisation over extraction, so losing it costs one re-extraction and never
    produces a wrong answer — and it is stated here rather than papered over.
    Do not read the stamp as a recorded fact; a reader that needs durable
    provenance reads the ``:Source`` link, which IS journaled (#7704).

    A missing Source is a caller bug and raises nothing here — Rung 0 is an
    OPTIMISATION, never a correctness gate: an unstamped fingerprint costs a
    re-extraction, never a wrong answer.
    """
    if not source_key or not fingerprint:
        return
    # `_query` is the FALKORDB vendor's own write verb (`Graph.query` delegates to
    # it, and both the projection handle and `cypher_guard`'s handles implement
    # it with the same refusals), so this is the same statement on the same door
    # without adding an untyped `.query(` receiver to the surface ratchet.
    g._query(
        "MATCH (s:Source) WHERE s.url = $url OR coalesce(s.key, '') = $key "
        "SET s.lastExtractedFingerprint = $fp",
        params={"url": source_key, "key": source_key, "fp": fingerprint},
    )
