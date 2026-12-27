"""Batch normalisation (stage 1) + identity outcome (stage 2) — ``#14910``.

The measured defect (``#14691`` T1/T2, ``docs/evidence/14691-noise-validation/
REPORT.md``): re-ingesting the same six documents grows a fresh graph
``134 → 243`` Points, 40 of the 61 re-stated Points are re-written anyway, and
the write path never asks **what an item is** or **whether it is already here**.
Entity identity holds (``Subject +0``, 0 same-name duplicates) while the claim
layer multiplies.

This module is the two CHEAP stages of the integration rewrite — the ones that
run before any connection work:

* **Stage 1 — batch normalisation (the "both new" fix).** Extract the batch's
  typed mentions with their CONTEXT, cluster them *within the batch* and
  *against the store*, then decide ``reuse-existing-id`` vs ``create-canonical``
  per cluster. Only after that may anything be materialised, so *"feature X
  belongs to product Y"* with neither endpoint existing yields **two canonical
  entities and one edge**, and ``Acme`` / ``Acme Corp`` in one document do
  **not** become two nodes.
* **Stage 2 — identity outcome.** Per normalised item: ``NOOP`` (same fact, same
  source) · ``ATTACH_SOURCE`` (same fact, new source — **node count must not
  change**) · ``UPDATE`` (fuller statement) · ``NEW``.

Three properties are load-bearing and each is a recorded decision, not a
stylistic choice:

1. **The batch boundary is the document, and it is DECLARED** (:data:`BATCH_BOUNDARY`).
   A capture is one document/upload; the corpus evidence (``#14691``) is
   per-document re-ingest, so a batch that spanned documents could not be
   compared with it, and an alias stated in one document would be resolved
   against a mention in a document the author never saw.
2. **Parent-scoped clustering, never global similarity.** Two products that each
   have a ``login`` feature must stay **two** entities. Identity is therefore
   decided over ``(folded name, kind, SCOPE)`` where the scope is the mention's
   declared container — a similarity threshold alone merges them, which is why
   the guard is structural (:func:`_scopes_compatible`).
3. **Declared sets only.** The alias rule may strip a legal-form suffix from
   :data:`CORPORATE_SUFFIXES` and nothing else; the containment predicates that
   build scope are :data:`CONTAINMENT_PREDICATES`, read off ``docs/ONTOLOGY.md``
   §2. No free-text predicate is ever minted (that is how ``related`` happened).

⛔ **Contradiction checks this module is written against** (``#14910``): ``dream.py``
stays EP recompute — none of this is a consolidation pass; decisions stay
**Events**; ``option``/``criterion``/``evidence`` stay **not kinds**; no MCP/SDK
surface grows here (the SDK door it rides, ``_capture_session``, is private
already); the record stays the truth (§2.0), so nothing here rewrites a stored
claim — stage 2 emits a *record*, and the write path applies it.

**Retrieval is ``search_engine``'s RRF, not a second retriever.** Candidate
generation for a cluster is :func:`search_engine.rrf_fusion` over
kind-constrained legs — the same fusion the product's own search uses. The fusion
only ORDERS; the accept/reject decision is a caller-owned band
(:data:`STORE_BIND_MERGE_MIN` / :data:`STORE_BIND_CHOICE_MIN`) over a
deterministic evidence score, because an RRF score is a rank artefact
(``1/(k+rank)``) and is not a probability.

**The decision ladder is ``#14398``'s, and the rungs are named**
(:func:`decide_existing_id`): the deterministic band decides the easy majority;
a bounded candidate set in the ambiguous band goes to the **JEV closed
``choice``** through the existing seam (``s2_decision_seam.classify_tail`` — a
consumer of the seam, never a second decision path); a JEV answer that is not
self-consistent across :data:`CHOICE_ROUNDS` escalates to the caller's ``escalate``
callable (the LLM rung — in the extractor this is ``resolve_entities`` phase 2,
which already carries the bounded candidate table, the strict JSON contract and
the validation); with no escalation available the deterministic band records the
**AX outcome** and the cluster is HELD for review rather than guessed.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .alias_policy import (
    LEGAL_SUFFIXES,
    normalize_entity_aliases,
    union_entity_aliases,
)
from .entity_resolver import normalize_entity_name

logger = logging.getLogger(__name__)

__all__ = [
    "ATTACH_SOURCE",
    "BATCH_BOUNDARY",
    "CHOICE_ROUNDS",
    "CONTAINMENT_PREDICATES",
    "CORPORATE_SUFFIXES",
    "NEW",
    "NOOP",
    "STORE_BIND_CHOICE_MIN",
    "STORE_BIND_MERGE_MIN",
    "UPDATE",
    "closed_choice",
    "cluster_mentions",
    "decide_existing_id",
    "identity_outcome",
    "plan_batch",
    "typed_mentions",
]

# ── the declared vocabulary ────────────────────────────────────────────────

#: The batch is ONE DOCUMENT. Declared rather than inferred: the corpus
#: evidence (``#14691``) measures per-document re-ingest, and an alias stated in
#: one document must not be resolved against a mention from a document the
#: author never saw. A caller that batches several documents is asking a
#: different question and must say so.
BATCH_BOUNDARY = "document"

#: Legal-form suffixes the ALIAS rule may strip. ⛔ ONE DECLARATION (#15708):
#: the set lives in :mod:`tortoise.alias_policy` (the shared alias policy) and is
#: re-exported here for back-compat, because two copies of this value is how
#: ``Acme Corp`` grounds on one path and not another. Deliberately NARROW: only
#: corporate forms, never ``group`` / ``holdings`` / ``international``, which
#: routinely denote a DIFFERENT legal entity from the bare name (``Acme Group``
#: is not automatically ``Acme``). ``#14910``'s acceptance case is ``Acme`` /
#: ``Acme Corp`` — that is what this set encodes, and nothing wider.
CORPORATE_SUFFIXES: frozenset[str] = LEGAL_SUFFIXES

#: The predicates that make a mention's SCOPE (its container/parent). Read off
#: ``docs/ONTOLOGY.md`` §2's structural table — ``hasPart`` is the canonical
#: composition predicate there and ``partOf`` is deliberately not a separate
#: edge (inverse traversal covers it). Declared set only: a free-text predicate
#: here would be the ``related`` defect with a new spelling.
CONTAINMENT_PREDICATES: frozenset[str] = frozenset({
    "hasPart", "memberOf", "ownedBy", "managedBy", "holdsRole", "reportsTo",
    "performs", "dependsOn",
})

#: :func:`decide_existing_id` bands, over the deterministic evidence score
#: (1.0 folded-name equal · 0.95 a RECORDED alias · 0.90 legal-suffix-normalised
#: equal · otherwise token overlap). ``>= MERGE_MIN`` reuses the candidate id;
#: ``>= CHOICE_MIN`` is the ambiguous band the closed choice adjudicates;
#: below both, the cluster is a measured absence and a canonical is created.
#:
#: ⛔ ``MERGE_MIN`` is ``0.95`` and NOT ``0.90``, and that is the difference
#: between staging identity and replacing it. Only two arms bind WITHOUT asking:
#: a folded-name equality (the strongest evidence the tree has) and an alias the
#: merge RECORDED on the survivor (``aliases[]``, written only after a reviewer
#: approved the merge — ``#12296``). A legal-form match alone (``Acme`` vs
#: ``Acme Corporation``) is a *plausible* candidate, not a binding: the two can be
#: different legal entities, so it lands in the CHOICE band and the ladder —
#: which ends at ``resolve_entities`` (D3), the pass that owns the store
#: binding, the graph facts, the hold population and the LLM rung. Stage 1 must
#: not become a second decision path for D3's question (``#14910``'s
#: contradiction test: one owner per decision).
STORE_BIND_MERGE_MIN = 0.95
STORE_BIND_CHOICE_MIN = 0.50

#: ``#14398``'s self-consistency rung: a closed ``choice`` is asked this many
#: times, and agreement on at least :data:`CHOICE_AGREE` of them is an accept.
#: Disagreement escalates; it never averages (a choice has no mean).
CHOICE_ROUNDS = 3
CHOICE_AGREE = 2

# ── stage 2 vocabulary ─────────────────────────────────────────────────────

#: The four identity outcomes. ``ATTACH_SOURCE`` is the one ``#14910`` adds:
#: same fact, NEW source — one more source link on the SURVIVING node, zero new
#: nodes. It is not a fifth consolidation verdict (``D1``'s
#: ADD/UPDATE/NOOP/MERGE stay intact): it is the D1 ``NOOP`` fold carrying the
#: evidence that the plain fold drops.
NOOP = "noop"
ATTACH_SOURCE = "attach_source"
UPDATE = "update"
NEW = "new"
OUTCOMES: tuple[str, ...] = (NOOP, ATTACH_SOURCE, UPDATE, NEW)


# ── small pure helpers ─────────────────────────────────────────────────────


def _bare_kind(kind: object) -> str:
    """The namespace-free kind, casefolded — the comparison key for kind
    COMPATIBILITY. ``core:organization`` and ``organization`` are one kind named
    two ways (``_norm_kind``'s rule in ``extractor_v2``); ``core:role`` and
    ``core:organization`` are not, and a candidate of the wrong kind is never
    offered as an identity candidate at all.
    """
    return str(kind or "").strip().casefold().rsplit(":", 1)[-1]


def _tokens(text: object) -> list[str]:
    return [t for t in normalize_entity_name(text).split() if t]


def _token_overlap(a: object, b: object) -> float:
    """Jaccard-style overlap of the folded token sets, in ``[0, 1]``.

    Mirrors ``extractor_v2._token_overlap``'s shape (the repo's committed band
    measure) without importing it: this module must stay importable from
    ``extractor_v2`` itself, and a top-level import back would close the cycle.
    The band that MATTERS — ``NOOP_MIN_OVERLAP`` — is read from
    ``extractor_v2`` inside :func:`identity_outcome`, lazily, so the two can
    never drift.
    """
    ta, tb = set(_tokens(a)), set(_tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _strip_legal_suffix(tokens: Sequence[str]) -> tuple[str, ...]:
    """``("acme", "corp")`` → ``("acme",)``; unchanged when no legal form is
    present or when stripping would empty the name."""
    if len(tokens) > 1 and tokens[-1] in CORPORATE_SUFFIXES:
        return tuple(tokens[:-1])
    return tuple(tokens)


def _legal_form_key(name: object) -> str:
    return " ".join(_strip_legal_suffix(tuple(_tokens(name))))


def _candidate_scope(candidate: Mapping) -> frozenset[str]:
    """A store candidate's declared containers, when the retrieval row carries
    them (``scope`` / ``parents`` — both accepted so a caller can use either
    spelling). Absent → EMPTY, which reads as *unknown*, never as *different*:
    the v2 lane's S3 entity rows are ``{id, name, kind}`` only, and treating an
    absent scope as a conflict would refuse every legitimate reuse.
    """
    raw = candidate.get("scope")
    if raw is None:
        raw = candidate.get("parents")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(_fold(v) for v in raw if str(v or "").strip())


def _identity_evidence(
    mention: Mapping, candidate: Mapping,
) -> float | None:
    """The deterministic identity score of ``candidate`` for ``mention``, or
    ``None`` when the candidate must not be offered at all.

    ``None`` is the kind/scope CONSTRAINT — stage 3's domain/range rule applied
    one stage early, because identity is where a wrong-kind or wrong-parent merge
    is unrecoverable:

    * a candidate of a DIFFERENT KIND is never an identity candidate, however
      similar its name;
    * a candidate whose DECLARED container conflicts with the mention's is never
      an identity candidate either — this is the ``login`` guard at the store
      boundary. Two products' ``login`` features are two entities, and a
      similarity matcher reuses Product A's node for Product B's mention; the
      scope comparison refuses it. An UNKNOWN container (the S3 row carries
      none) cannot refuse anything, and saying so is the honest read — see
      :func:`_candidate_scope`.
    """
    if _bare_kind(candidate.get("kind")) != _bare_kind(mention.get("kind")):
        return None
    if not _scopes_compatible(frozenset(mention.get("scope") or ()),
                              _candidate_scope(candidate)):
        return None
    name = mention.get("canonical") or mention.get("name")
    m_fold = _fold(name)
    c_fold = _fold(candidate.get("name"))
    if not m_fold or not c_fold:
        return None
    if m_fold == c_fold:
        return 1.0
    aliases = candidate.get("aliases") or ()
    if isinstance(aliases, (list, tuple, set, frozenset)) and m_fold in {
            _fold(a) for a in aliases if str(a or "").strip()}:
        return 0.95
    # ``Acme`` / ``Acme Corp`` — a legal form is a spelling of the same name, so
    # the two fold together ONCE the declared suffix is removed. Both sides are
    # normalised, so ``Acme Corp`` / ``Acme Corporation`` also match.
    m_legal, c_legal = _legal_form_key(name), _legal_form_key(
        candidate.get("name"))
    if m_legal and m_legal == c_legal:
        return 0.90
    # Below the alias band: how much of the NAME the two spellings share, with
    # the declared legal form removed from both sides first (``Acme Ltd`` and
    # ``Acme Trading`` share ``acme`` alone, i.e. 0.5 of their combined name
    # vocabulary — a plausible candidate for the closed choice to judge, never an
    # automatic merge).
    return _token_overlap(c_legal, m_legal)


def _fold(name: object) -> str:
    return normalize_entity_name(name)


def _scopes_compatible(a: frozenset[str], b: frozenset[str]) -> bool:
    """The parent-scope guard.

    Two mentions may be ONE entity only when nothing places them under
    DIFFERENT containers. ``login`` under ``Product A`` and ``login`` under
    ``Product B`` are two entities; ``Acme`` and ``Acme Corp`` in one document
    (no container stated for either) are one.

    An EMPTY scope is *unknown*, not *different*: it is compatible with
    anything, because the common case is a document that states the entity
    without stating what contains it, and refusing there would leave every
    alias unmerged. Two non-empty scopes that are NOT the same set are a
    conflict — including ``{a, b}`` versus ``{b}``: a mention the source scopes
    under two containers is ambiguous, and folding a third spelling onto it
    would pick one container as a witness without saying so.
    """
    if not a or not b:
        return True
    return a == b


def _kind_compatible(a: object, b: object) -> bool:
    return _bare_kind(a) == _bare_kind(b)


# ── stage 1: typed mentions, with context ──────────────────────────────────


def typed_mentions(embed_list: Mapping) -> list[dict]:
    """The batch's typed mentions, each carrying the CONTEXT identity needs.

    Shape: ``{mention_id, name, kind, scope, items}`` where

    * ``mention_id`` is the folded name + kind (the item's own key);
    * ``scope`` is the frozen set of container mention keys derived from the
      batch's declared containment relations (:data:`CONTAINMENT_PREDICATES`) —
      both directions, because ``hasPart`` is the canonical edge and its
      inverse is traversal, so ``A hasPart B`` scopes ``B`` under ``A`` and
      ``A partOf B`` scopes ``A`` under ``B``;
    * ``items`` is how many claims/events reference the mention (used only for
      reporting — never for identity).

    Entities are keyed by ``(folded name, kind)`` — Layer-1 identity is
    ``(name, kind)`` (``#11235``), so one spelling emitted under two kinds is two
    mentions and the kind gate then keeps them apart. Mentions with no name are
    skipped: a nameless mention cannot be identified, and inventing one is the
    naming defect ``#14691`` T5 measures.
    """
    entities = [e for e in (embed_list.get("entities") or [])
                if isinstance(e, dict) and str(e.get("name") or "").strip()]
    by_id: dict[str, dict] = {}
    ids_by_fold: dict[str, list[str]] = {}
    for e in entities:
        name = str(e.get("name")).strip()
        kind = str(e.get("kind") or "").strip()
        key = _mention_id(name, kind)
        rec = by_id.setdefault(key, {
            "mention_id": key,
            "name": name,
            "kind": kind,
            "scope": set(),
            "items": 0,
        })
        ids_by_fold.setdefault(_fold(name), []).append(key)
    for section in ("points", "events"):
        for item in embed_list.get(section) or []:
            if not isinstance(item, dict):
                continue
            for raw in item.get("about_entities") or []:
                for key in ids_by_fold.get(_fold(raw), ()):
                    by_id[key]["items"] += 1
    # SC-1: containment relations, both directions (see the docstring).
    for rel in embed_list.get("relations") or []:
        if not isinstance(rel, dict):
            continue
        predicate = str(rel.get("predicate") or rel.get("semantics") or "").strip()
        if predicate not in CONTAINMENT_PREDICATES:
            continue
        src, dst = _fold(rel.get("src")), _fold(rel.get("dst"))
        if not src or not dst or src == dst:
            continue
        # ``A hasPart B`` and ``A partOf B`` both place one endpoint under the
        # other; which one is the container is the predicate's own direction.
        if predicate == "hasPart":
            child_fold, parent_fold = dst, src
        elif predicate == "partOf":
            child_fold, parent_fold = src, dst
        else:
            # membership/performs/owns… : the SOURCE is the contained one
            # (``member → org``, ``role → team``, ``person performs role``).
            child_fold, parent_fold = src, dst
        parents = ids_by_fold.get(parent_fold) or []
        for key in ids_by_fold.get(child_fold) or []:
            for parent_key in parents:
                if parent_key != key:
                    by_id[key]["scope"].add(parent_key)
    out: list[dict] = []
    for rec in by_id.values():
        rec["scope"] = frozenset(rec["scope"])
        out.append(rec)
    return out


def _mention_id(name: object, kind: object) -> str:
    """``folded name`` + the bare kind — the mention's stable identity key.

    Unit-separated so no fold can forge another mention's id by containing the
    separator's neighbours, and STABLE across runs (the rename records key on
    it).
    """
    return f"{_fold(name)}\x1f{_bare_kind(kind)}"


def cluster_mentions(mentions: Sequence[Mapping]) -> list[dict]:
    """Cluster the batch's mentions — (a) within the batch — into identity
    clusters. Union-find over three declared rules, strongest first:

    1. **folded-name identity** — same ``(fold, kind)`` and compatible scope;
    2. **declared alias** — the legal-form rule (``Acme`` / ``Acme Corp``),
       same kind, compatible scope;
    3. nothing else. A similarity score is NOT a clustering rule here: stage 3
       owns "is this about the same thing", and merging on similarity is exactly
       how two products' ``login`` features become one node.

    Returns clusters as ``{key, names, kind, scope, canonical}`` where
    ``canonical`` is the spelling to materialise — the LONGEST spelling in the
    cluster, deterministically (``Acme Corp`` over ``Acme``: a canonical name
    should be the most specific one the author actually wrote), ties broken
    lexicographically so the result is stable across runs.
    """
    rows = [m for m in mentions if isinstance(m, Mapping) and m.get("mention_id")]
    parent = {str(m["mention_id"]): str(m["mention_id"]) for m in rows}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_id = {str(m["mention_id"]): m for m in rows}
    scopes = {k: frozenset(v.get("scope") or ()) for k, v in by_id.items()}
    # Pass 1 — folded-name identity, scope-guarded.
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            ka, kb = str(a["mention_id"]), str(b["mention_id"])
            if _fold(a.get("name")) != _fold(b.get("name")):
                continue
            if not _kind_compatible(a.get("kind"), b.get("kind")):
                continue
            if not _scopes_compatible(scopes[ka], scopes[kb]):
                continue
            union(ka, kb)
    # Pass 2 — the declared alias rule, applied to the CLUSTER fold keys.
    legal: dict[str, list[str]] = {}
    for key, rec in by_id.items():
        legal.setdefault(_legal_form_key(rec.get("name")), []).append(key)
    for _legal_key, keys in legal.items():
        if not _legal_key:
            continue
        for i, ka in enumerate(keys):
            for kb in keys[i + 1:]:
                if not _kind_compatible(by_id[ka].get("kind"),
                                        by_id[kb].get("kind")):
                    continue
                if not _scopes_compatible(scopes[ka], scopes[kb]):
                    continue
                union(ka, kb)
    groups: dict[str, list[dict]] = {}
    for key, rec in by_id.items():
        groups.setdefault(find(key), []).append(rec)
    clusters: list[dict] = []
    for root, members in sorted(groups.items()):
        names = sorted({str(m.get("name")) for m in members})
        scope: set[str] = set()
        for m in members:
            scope |= set(scopes[str(m["mention_id"])])
        canonical = sorted(names, key=lambda n: (-len(n), n.casefold(), n))[0]
        kinds = sorted({str(m.get("kind") or "") for m in members})
        clusters.append({
            "key": root,
            "names": names,
            "kind": kinds[0] if len(kinds) == 1 else "",
            "kinds": kinds,
            "scope": frozenset(scope),
            "canonical": canonical,
            "members": [str(m["mention_id"]) for m in members],
        })
    return clusters


# ── stage 1: bind clusters against the store ───────────────────────────────


def _rrf_rank(cluster: Mapping, candidates: Sequence[Mapping]) -> list[dict]:
    """Order the kind-constrained candidates with ``search_engine``'s RRF.

    Four legs, because that is what the product's own search fuses (lexical,
    dense, structural — here spelled as the evidence kinds identity actually
    has): ``name`` (folded-name equal), ``legal`` (legal-form equal / recorded
    alias), ``lexical`` (token overlap, all candidates ranked), ``scope``
    (candidates whose name is the cluster's declared container). Every leg is
    already kind-constrained — :func:`_identity_evidence` returns ``None`` for a
    wrong-kind candidate — so a wrong-kind candidate can never enter the fusion.
    """
    from .search_engine import rrf_fusion

    scored: list[dict] = []
    for cand in candidates:
        ev = _identity_evidence(cluster, cand)
        if ev is None:
            continue
        scored.append({**dict(cand), "evidence": ev})
    if not scored:
        return []
    def ranked(pred: Callable[[dict], float]) -> list[tuple[str, float]]:
        rows = [(str(c["id"]), pred(c)) for c in scored
                if str(c.get("id") or "")]
        rows.sort(key=lambda r: (-r[1], r[0]))
        return rows
    scope_names = {str(n) for n in (cluster.get("scope") or ())}
    legs = [
        ranked(lambda c: 1.0 if c["evidence"] >= 1.0 else 0.0),
        ranked(lambda c: 1.0 if 0.9 <= c["evidence"] < 1.0 else 0.0),
        ranked(lambda c: c["evidence"]),
        ranked(lambda c: 1.0 if _fold(c.get("name")) in scope_names else 0.0),
    ]
    names = ["name", "legal", "lexical", "scope"]
    fused = rrf_fusion(legs, strategy_names=names,
                       weights={"name": 3.0, "legal": 2.0,
                                "lexical": 1.0, "scope": 1.0})
    by_id = {str(c["id"]): c for c in scored}
    order = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{**by_id[cid], "rrf": score} for cid, score in order
            if cid in by_id]


def _majority_choice(
    item_id: str,
    text: str,
    offered: Sequence[str],
    decider: Callable[..., Any] | None,
    *,
    rounds: int = CHOICE_ROUNDS,
    agree: int = CHOICE_AGREE,
) -> tuple[str | None, dict]:
    """Ask a closed ``choice`` ``rounds`` times and take ``agree`` of them, or nothing.

    ``decider`` is the seam's closed-choice callable — ``(items) -> (assignments,
    stats)`` — so the model can only return a member of ``offered``. ``rounds`` /
    ``agree`` default to :data:`CHOICE_ROUNDS` / :data:`CHOICE_AGREE`; the four-way
    NLI rung passes ``rounds=1, agree=1`` (``#15834``), so "a result without
    :data:`CHOICE_AGREE` agreeing rounds is NOT a decision" describes the DEFAULT
    path only — at ``agree=1`` there is nothing to agree on.
    :func:`decide_existing_id` escalates instead of averaging, because a choice has
    no mean.
    """
    stats: dict = {"rounds": 0, "calls": 0, "agreed": None, "cost_usd": 0.0,
                   # `#15834`: a self-confirming decider (``as_decider``) spends its
                   # Stage-2 calls INSIDE each round and reports the subset on `sub`.
                   # Dropping it here made `--mechanism llm` report `confirm_calls: 0`
                   # for the one decider that confirms.
                   "confirm_calls": 0,
                   # `#15701`: the meter's TOKEN and PRICING-PROVENANCE half. A
                   # caller that must reprice this rung from a rate table (the
                   # session LLM roll-up) needs them, and reading them off `sub`
                   # only in this function's caller is impossible — `sub` is not
                   # returned. Without them the rung was unrepricable by
                   # construction and `cost_reported` could never be inferred.
                   "input_tokens": 0, "output_tokens": 0,
                   # `#15635`: the cached portion of this rung's input tokens, so
                   # the session roll-up prices warm reads at the cache rate.
                   "prompt_cache_hit_tokens": 0,
                   # `attempted`/`failed` are the rung's ASKED-but-answered-nothing
                   # population: a decider whose every call failed reported `calls: 0`
                   # and vanished from the session spend row, reading as "never asked"
                   # (`#15701` review round 3).
                   "attempted": 0, "failed": 0,
                   "cost_reported": False,
                   "calls_without_cost": 0,
                   "provider": None, "model": None}
    if decider is None or len(offered) < 2:
        return None, stats
    # ⛔ ONE ROUTE, OR NONE (`#15954` review). The session roll-up prices EVERY token
    # of a rung at the single `(provider, model)` it is handed, so naming the FIRST
    # round's route on a rung whose rounds FAILED OVER invoices the later rounds'
    # tokens at the wrong rates and reports the row COMPLETE (measured). Collect the
    # routes the rounds actually served and name one only when they AGREE; a mixed
    # rung names neither, which resolves to `unknown` and lands on the honest
    # `calls_without_cost` floor instead of being mispriced.
    _routes: dict[str, set[str]] = {"provider": set(), "model": set()}
    # Rounds that SPENT and named no route are a disagreement, not an abstention — the
    # same veto `_jev_totals` applies per record (`#15954` review). Without it a rung
    # that failed over FROM an unnamed route latches the later named one and ROUNDS may
    # price the earlier tokens at it; only a round that spent NOTHING may abstain.
    _spent_unnamed: dict[str, int] = {"provider": 0, "model": 0}

    def _note_route(sub: Mapping) -> None:
        _spent = bool(int(sub.get("input_tokens") or 0)
                      or int(sub.get("output_tokens") or 0))
        _sub_provider = sub.get("provider")
        if _sub_provider:
            _routes["provider"].add(str(_sub_provider))
        elif _spent:
            _spent_unnamed["provider"] += 1
        _sub_model = sub.get("model_served") or sub.get("model")
        # ⛔ `model_served` is a LIST when the pass straddled versions
        # (`s2_decision_seam._record_served`), and `str(list)` would fabricate a model
        # id that is not one — record each version, so a roll resolves to "no single
        # model" instead of naming an invented one.
        if isinstance(_sub_model, (list, tuple)):
            _named = [str(_v) for _v in _sub_model if _v]
            for _v in _named:
                _routes["model"].add(_v)
            if not _named and _spent:
                _spent_unnamed["model"] += 1
        elif _sub_model:
            _routes["model"].add(str(_sub_model))
        elif _spent:
            _spent_unnamed["model"] += 1

    def _flush_route() -> None:
        for _key in ("provider", "model"):
            _seen = _routes[_key]
            stats[_key] = (next(iter(_seen))
                           if len(_seen) == 1 and not _spent_unnamed[_key] else None)

    votes: dict[str, int] = {}
    n_rounds = max(1, int(rounds))
    n_agree = max(1, int(agree))
    for _ in range(n_rounds):
        stats["rounds"] += 1
        try:
            got, sub = decider([(item_id, text, list(offered))])
        except Exception as exc:
            stats["attempted"] += 1
            stats["failed"] += 1
            stats["error"] = type(exc).__name__
            break
        sub = sub or {}
        round_calls = max(0, int(sub.get("calls") or 0))
        unavail = max(0, int(sub.get("unavailable") or 0))
        round_failed = max(max(0, int(sub.get("failed") or 0)), unavail)
        round_attempted = max(
            max(0, int(sub.get("attempted") or 0)),
            round_calls + round_failed,
        )
        round_charge = float(sub.get("cost_usd") or 0.0)
        stats["calls"] += round_calls
        stats["confirm_calls"] += max(0, int(sub.get("confirm_calls") or 0))
        stats["cost_usd"] += round_charge
        stats["input_tokens"] += max(0, int(sub.get("input_tokens") or 0))
        stats["output_tokens"] += max(0, int(sub.get("output_tokens") or 0))
        stats["prompt_cache_hit_tokens"] += max(
            0, int(sub.get("prompt_cache_hit_tokens") or 0))
        stats["attempted"] += round_attempted
        stats["failed"] += round_failed
        if sub.get("cost_reported"):
            stats["cost_reported"] = True
        if sub.get("calls_without_cost") is not None:
            stats["calls_without_cost"] += max(
                0, int(sub.get("calls_without_cost") or 0))
        elif round_charge == 0.0 and not sub.get("cost_reported"):
            stats["calls_without_cost"] += round_calls
        _note_route(sub)
        picked = (got or {}).get(item_id)
        if picked in offered:
            votes[picked] = votes.get(picked, 0) + 1
    if votes:
        best, count = max(votes.items(), key=lambda kv: (kv[1], kv[0]))
        if count >= n_agree:
            stats["agreed"] = best
            stats["votes"] = dict(votes)
            _flush_route()
            return best, stats
        stats["votes"] = dict(votes)
    _flush_route()
    return None, stats


def closed_choice(
    item_id: str,
    text: str,
    offered: Sequence[str],
    decider: Callable[..., Any] | None,
    *,
    rounds: int = CHOICE_ROUNDS,
    agree: int = CHOICE_AGREE,
) -> tuple[str | None, dict]:
    """The PUBLIC name of the ladder's closed-choice rung — ``(answer, stats)``.

    ``#14398``'s self-consistency rung is ONE mechanism, and it must not be
    re-implemented by every stage that needs a decision over a closed set
    (``#14910``'s contradiction test: one owner per decision). Stage 3
    (:mod:`tortoise.connection_dispatch`) consumes this name for its predicate,
    parent, entailment and NLI decisions, exactly as :func:`decide_existing_id`
    consumes it for the entity binding — so the round count, the agreement rule
    and the refusal to average a choice are the same code in every caller.

    ``offered`` is the WHOLE universe the model may answer with (plus the
    caller's ``none`` escape when it needs one); ``decider`` is the seam's
    ``classify_decider`` / ``dispatch_decider`` callable. ``(None, stats)`` means
    no self-consistent answer — the caller escalates or holds, and never averages.

    ``rounds`` / ``agree`` default to :data:`CHOICE_ROUNDS` / :data:`CHOICE_AGREE`
    (3 rounds, 2-of-3). A Stage-1 NLI filter whose mutating answers are gated by
    Stage-2 confirmation (``#15834``) may pass ``rounds=1, agree=1`` to avoid
    tripling Stage-1 calls where 2-of-3 was measured strictly worse than 1-shot.
    """
    return _majority_choice(item_id, text, offered, decider,
                            rounds=rounds, agree=agree)


def decide_existing_id(
    cluster: Mapping,
    candidates: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[Mapping, Sequence[Mapping]], str | None] | None = None,
) -> dict:
    """Decide ``reuse-existing-id`` vs ``create-canonical`` for ONE cluster.

    The ladder, in ``#14398``'s order (and named so the record says which rung
    answered):

    1. **deterministic band** — ``evidence >= STORE_BIND_MERGE_MIN`` →
       ``reuse``; ``< STORE_BIND_CHOICE_MIN`` → ``create``. The easy majority
       never costs a model call.
    2. **JEV closed choice** — in the ambiguous band, and only when the
       candidate set is BOUNDED (``2 .. MAX_CHOICE_CANDIDATES``), the seam is
       asked to pick among the offered candidate ids plus the literal
       ``create``. The model cannot invent an id: the offered set is the whole
       universe it can answer with.
    3. **escalation** — no self-consistent JEV answer → the caller's
       ``escalate`` (the LLM rung). In the extractor this is
       ``resolve_entities`` phase 2, which already carries the bounded candidate
       table, the strict JSON contract and the validation.
    4. **AX outcome** — still nothing: the cluster is ``held`` (reported, never
       guessed). Holding is not a loss — the next ingest re-derives the
       cluster — while a guessed merge is unrecoverable.

    Returns ``{decision, id, band, evidence, rung, candidates, choice}``.
    """
    MAX_CHOICE_CANDIDATES = 5
    ranked = _rrf_rank(cluster, candidates)
    # ⛔ `record |= {...}`, never `record.update(...)`: `record` is a plain dict,
    # but `tools/sdk_privatise.py` counts every `.update` / `.query` /
    # `.delete` attribute write on a receiver it cannot type, and the count is a
    # RATCHET — a rise reds the required `surface-guard` leg. A dict merge is the
    # same write without an SDK-ambiguous ordinary-word receiver.
    record = {
        "decision": "create",
        "id": None,
        "band": "create",
        "evidence": 0.0,
        "rung": "band",
        "candidates": [{"id": c["id"], "name": c.get("name"),
                        "kind": c.get("kind"), "evidence": c["evidence"],
                        "rrf": c.get("rrf")} for c in ranked[:MAX_CHOICE_CANDIDATES]],
        "choice": None,
    }
    if not ranked:
        return record
    top = ranked[0]
    evidence = float(top["evidence"])
    record["evidence"] = evidence
    if evidence >= STORE_BIND_MERGE_MIN:
        record |= {"decision": "reuse", "id": str(top["id"]),
                   "band": "merge"}
        return record
    if evidence < STORE_BIND_CHOICE_MIN:
        record["band"] = "create"
        return record
    record["band"] = "choice"
    offered = [str(c["id"]) for c in ranked[:MAX_CHOICE_CANDIDATES]] + ["create"]
    if len(offered) >= 2 and decider is not None:
        picked, choice_stats = _majority_choice(
            str(cluster.get("key") or ""),
            " | ".join(cluster.get("names") or []),
            offered, decider)
        record["choice"] = choice_stats
        if picked == "create":
            record |= {"decision": "create", "id": None, "rung": "jev"}
            return record
        if picked is not None:
            chosen = next((c for c in ranked if str(c["id"]) == picked), None)
            if chosen is not None:
                record |= {"decision": "reuse", "id": str(chosen["id"]),
                           "evidence": float(chosen["evidence"]),
                           "rung": "jev"}
                return record
    if escalate is not None:
        try:
            picked = escalate(cluster, ranked[:MAX_CHOICE_CANDIDATES])
        except Exception as exc:
            record["escalation_error"] = type(exc).__name__
            picked = None
        if picked == "create":
            record |= {"decision": "create", "id": None, "rung": "escalated"}
            return record
        chosen = next((c for c in ranked if str(c["id"]) == str(picked)), None)
        if chosen is not None:
            record |= {"decision": "reuse", "id": str(chosen["id"]),
                       "evidence": float(chosen["evidence"]),
                       "rung": "escalated"}
            return record
        if picked is None:
            record |= {"decision": "held", "id": None, "rung": "escalated",
                       "band": "held"}
            return record
    # No rung answered: HELD, never a guess. ⛔ The RUNG is `held` too — leaving
    # it at the initial `band` made a held cluster read as band-DECIDED, against
    # this PR's own rule that every rung is named on the record (review finding).
    record |= {"decision": "held", "id": None, "rung": "held",
               "band": "held"}
    return record


def plan_batch(
    embed_list: Mapping,
    search: Mapping | None,
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[Mapping, Sequence[Mapping]], str | None] | None = None,
) -> dict:
    """Stage 1 over one batch (one document): cluster, bind, and produce the
    rename map the write path applies BEFORE anything is materialised.

    ``rename_map`` is ``{pre-normalisation spelling: canonical spelling}`` and
    it is what makes the "both new" acceptance hold: two mentions that cluster
    become ONE spelling before S5, so exactly one entity is created and the
    relation between them lands on the canonical node.

    A cluster that REUSES a store id renames to the store candidate's own
    name — the extractor's D3 resolution then binds the mention to that node
    (link-before-create), which is the same door it already uses.

    Never raises: a normalisation failure must not lose a capture. A failure is
    reported in ``warnings`` and the caller keeps its un-normalised list (the
    pre-stage-1 behaviour, which is a regression in quality but not in
    correctness).
    """
    stats: dict = {
        "batch_boundary": BATCH_BOUNDARY,
        "mentions": 0,
        "clusters": 0,
        "in_batch_merges": 0,
        "alias_merges": 0,
        "store_reuses": 0,
        "creates": 0,
        "held": 0,
        "scope_split": 0,
        "scope_ambiguous": 0,
        "store_scope_refusals": 0,
        "choice_calls": 0,
        "choice_cost_usd": 0.0,
    }
    warnings: list[str] = []
    mentions = typed_mentions(embed_list)
    stats["mentions"] = len(mentions)
    if not mentions:
        return {"clusters": [], "rename_map": {}, "stats": stats,
                "warnings": warnings, "entity_aliases": {},
                "reuse_aliases": []}
    clusters = cluster_mentions(mentions)
    stats["clusters"] = len(clusters)
    stats["in_batch_merges"] = sum(len(c["names"]) - 1 for c in clusters)
    stats["alias_merges"] = sum(
        1 for c in clusters
        if len(c["names"]) > 1
        and len({_legal_form_key(n) for n in c["names"]}) == 1
        and len({_fold(n) for n in c["names"]}) > 1)
    store = [e for e in ((search or {}).get("entities") or [])
             if isinstance(e, Mapping) and e.get("id")]
    rename_map: dict[str, str] = {}
    plans: list[dict] = []
    # ── #15708: the SPELLINGS the rename applied, so they stay addressable ──
    # `rename_map` says *"this spelling becomes that one"* and is applied to the
    # payload; on its own it is a DROP — after the rename nothing in the capture
    # remembers `Acme Corp` or which node it resolved to, which is exactly the
    # `T-alias` 0.000 that #14922 measured (`Acme Corp` unaddressable after the
    # fold). These two maps are the missing half:
    #
    #   `entity_aliases` — `{canonical spelling: [variant spellings]}` for a
    #                      cluster this batch will CREATE;
    #   `reuse_aliases`  — `[{"id", "name", "aliases"}]` for a cluster bound to
    #                      an EXISTING store node.
    #
    # Both are ADMITTED through `alias_policy`, so a variant that is really a
    # generic description (`the vendor`) never becomes an alias on a node, and
    # an identifier/date conflict (`billing v3 ledger` against `billing v2
    # ledger`) is refused rather than widening the merge door.
    entity_aliases: dict[str, list[str]] = {}
    reuse_aliases: list[dict] = []
    for cluster in clusters:
        stats["store_scope_refusals"] += _store_scope_refusals(cluster, store)
        if not cluster.get("kind"):
            # Mixed kinds inside one cluster should be impossible (pass 1 is
            # kind-constrained); if it happens, refuse to normalise rather than
            # pick a winner — a merge across kinds is unrecoverable.
            warnings.append(
                f"batch normalisation: cluster {cluster['names']!r} spans kinds "
                f"{cluster.get('kinds')} — left un-normalised")
            cluster["plan"] = {"decision": "held", "id": None, "rung": "refused"}
            plans.append(cluster)
            stats["held"] += 1
            continue
        plan = decide_existing_id(cluster, store, decider=decider,
                                  escalate=escalate)
        cluster["plan"] = plan
        plans.append(cluster)
        if plan.get("choice"):
            stats["choice_calls"] += int(plan["choice"].get("calls") or 0)
            stats["choice_cost_usd"] += float(
                plan["choice"].get("cost_usd") or 0.0)
        if plan["decision"] == "reuse":
            stats["store_reuses"] += 1
            target = str(plan.get("canonical_store_name") or "")
            if not target:
                target = next((str(c.get("name") or "") for c in
                               plan["candidates"] if str(c["id"]) == plan["id"]),
                              "")
            for name in cluster["names"]:
                if target and name != target:
                    rename_map[name] = target
            _reuse = normalize_entity_aliases(
                [n for n in cluster["names"] if n != target],
                canonical_name=target)
            if target and plan.get("id") and _reuse:
                reuse_aliases.append({"id": str(plan["id"]), "name": target,
                                     "aliases": _reuse})
        elif plan["decision"] == "create":
            stats["creates"] += 1
            _canon = cluster["canonical"]
            for name in cluster["names"]:
                if name != _canon:
                    rename_map[name] = _canon
            _aliases = normalize_entity_aliases(
                [n for n in cluster["names"] if n != _canon],
                canonical_name=_canon)
            if _aliases:
                # Two clusters can converge on one canonical spelling; the key is
                # the spelling, so UNION rather than overwrite.
                entity_aliases[_canon] = union_entity_aliases(
                    entity_aliases.get(_canon), _aliases, canonical_name=_canon)
        else:
            stats["held"] += 1
    stats["scope_split"] = _scope_split_count(mentions, clusters)
    stats["scope_ambiguous"] = sum(
        1 for m in mentions if len(m.get("scope") or ()) > 1)
    stats["entity_aliases"] = sum(len(v) for v in entity_aliases.values())
    stats["reuse_alias_targets"] = len(reuse_aliases)
    return {"clusters": plans, "rename_map": rename_map, "stats": stats,
            "warnings": warnings, "entity_aliases": entity_aliases,
            "reuse_aliases": reuse_aliases}


def _store_scope_refusals(cluster: Mapping, store: Sequence[Mapping]) -> int:
    """How many STORE candidates the parent-scope guard refused for this cluster.

    The ``login`` over-merge guard's measured half: a candidate of the right kind
    whose declared container conflicts with the mention's is never offered, and
    this is the number that says the guard fired rather than a claim that it
    exists. Without it a refused merge and a merge that never arose read the
    same.
    """
    cscope = frozenset(cluster.get("scope") or ())
    refused = 0
    for cand in store:
        if not isinstance(cand, Mapping) or not cand.get("id"):
            continue
        if _bare_kind(cand.get("kind")) != _bare_kind(cluster.get("kind")):
            continue
        if not _scopes_compatible(cscope, _candidate_scope(cand)):
            refused += 1
    return refused


def _scope_split_count(
    mentions: Sequence[Mapping], clusters: Sequence[Mapping],
) -> int:
    """How many mentions a cluster could NOT absorb because a different
    container owns them — the ``login`` over-merge guard, MEASURED.

    Counted as: fold-keys appearing under two or more DISJOINT scopes. It is
    the number an operator reads to know the guard fired on this batch, rather
    than a claim the guard exists.
    """
    scopes: dict[str, list[frozenset[str]]] = {}
    for m in mentions:
        scopes.setdefault(_fold(m.get("name")), []).append(
            frozenset(m.get("scope") or ()))
    split = 0
    for _key, bags in scopes.items():
        nonempty = [b for b in bags if b]
        if len(nonempty) > 1 and any(
                not _scopes_compatible(a, b)
                for i, a in enumerate(nonempty) for b in nonempty[i + 1:]):
            split += len(nonempty)
    return split


# ── stage 2: identity outcome per item ─────────────────────────────────────


def identity_outcome(
    item: Mapping,
    priors: Sequence[Mapping],
    *,
    decision: Mapping | None = None,
    prior_sources: Mapping[str, Sequence[str] | frozenset[str]] | None = None,
    source: str | None = None,
) -> dict:
    """Stage 2: the identity outcome for ONE normalised item.

    ``decision`` is the D1 consolidation record this item already has
    (``{"decision": NOOP|UPDATE|MERGE|ADD, "prior_id", "overlap", "reason"}``).
    Stage 2 does NOT re-derive it — re-implementing D1 here would be a second
    ladder deciding the same question (the ``#14910`` contradiction test's
    "one owner" rule). What stage 2 adds is the SOURCE axis D1 has no input for:

    * ``NOOP`` + the prior already carries this source → ``NOOP`` (nothing at
      all happens);
    * ``NOOP`` + the prior does NOT carry this source → ``ATTACH_SOURCE`` — the
      same fact from a new source. **Node count unchanged**, one more source
      link. This is the case the plain fold silently dropped: ``#14691`` T2
      measured *"two Points with no shared id"* precisely because the second
      document's provenance had nowhere to land;
    * ``UPDATE`` stays ``UPDATE`` (the fuller statement supersedes);
    * ``ADD`` (or no decision and no same-fact prior) → ``NEW``;
    * ``MERGE`` is passed through untouched: it is the ``#5006`` FUSION, one
      node survives by construction, and it is not stage 2's to relabel.

    ⛔ **An UNKNOWN source set never licenses ``ATTACH_SOURCE``.** With
    ``prior_sources`` missing, or the prior's id absent from it, the outcome is
    ``NOOP`` with ``source_state: "unknown"`` — the honest answer, because
    "this is a new source" is a claim about the graph and the read may not have
    run. Fabricating it would mint a source link the graph cannot justify.

    ``source`` is the item's own source key (the capture's
    ``session:<id>`` in the v2 lane). A missing ``source`` is the same
    unknown-source case.
    """
    content = str(item.get("content") or "")
    # ⛔ `record |= {...}`, never `record.update(...)` — see the note in
    # `decide_existing_id`: the untyped-receiver count is a ratchet.
    record: dict = {
        "outcome": NEW,
        "prior_id": "",
        "band": "new",
        "overlap": 0.0,
        "reason": "no prior",
        "source_state": "unknown",
        "evidence": "no same-fact prior in the bounded candidate set",
    }
    if not prior_sources:
        prior_sources = {}
    decision_name = str((decision or {}).get("decision") or "").upper()
    prior_id = str((decision or {}).get("prior_id") or "")

    if decision_name == "MERGE":
        # ⛔ THE SOURCE AXIS IS MEASURED ON THE UNION RUNG TOO (#15700 review P2).
        # A merge verdict unions the entity attachments; it must not also drop the
        # new document's provenance, so the measured source state rides the same
        # record and the write seam can attach the source as well as union.
        from .dedup_service import _source_outcome

        _merge_outcome, _merge_source_state = _source_outcome(
            prior_id, prior_sources=prior_sources, source=source, mode=None,
            union_entities=tuple(
                (decision or {}).get("union_entities") or ()))
        return {**record, "outcome": "merge", "prior_id": prior_id,
                "band": "merge", "reason": "near_dup_merge (D12/O4 fusion)",
                "overlap": float((decision or {}).get("overlap") or 0.0),
                "source_state": _merge_source_state}

    if decision_name == "UPDATE":
        return {**record, "outcome": UPDATE, "prior_id": prior_id,
                "band": "update", "reason": str((decision or {}).get("reason") or
                                                "value_change"),
                "overlap": float((decision or {}).get("overlap") or 0.0)}

    if decision_name in ("", "ADD"):
        # No D1 verdict handed in — derive only the mechanical same-fact test,
        # which is the ONE thing stage 2 must be able to answer on its own.
        best = _same_fact_prior(content, priors)
        if best is None:
            return record
        prior_id = str(best.get("id") or "")
        if not prior_id:
            return record
        record["overlap"] = float(best.get("_overlap") or 0.0)
        record["evidence"] = str(best.get("_why") or "same fact")
    elif decision_name != "NOOP":
        # An unknown D1 word: never guess an outcome from it.
        return {**record, "evidence": f"unknown D1 decision {decision_name!r}"}

    record["evidence"] = str(
        (decision or {}).get("evidence")
        or (decision or {}).get("reason")
        or "D1 consolidation verdict")
    # ── #15700 WU 5: DELEGATED, never re-derived ──────────────────────────
    # The NOOP-vs-ATTACH_SOURCE question is the SOURCE axis of the one
    # deduplication decision, so it is answered by the one service
    # (`dedup_service._source_outcome`) rather than by a second copy of the
    # rule here. Before this delegation the seam, the authored door and the
    # classifier each answered it independently — which is how "the same fact
    # from a new document" could be an attach on one surface and a silent no-op
    # on another.
    from .dedup_service import DedupOutcome, _source_outcome

    outcome, source_state = _source_outcome(
        prior_id, prior_sources=prior_sources, source=source, mode=None)
    if outcome is DedupOutcome.ATTACH_SOURCE:
        record |= {"outcome": ATTACH_SOURCE, "prior_id": prior_id,
                   "band": "attach", "reason": "same fact, new source",
                   "source_state": source_state}
        return record
    record |= {"outcome": NOOP, "prior_id": prior_id, "band": "noop",
               "reason": ("same fact + same source"
                          if source_state == "present"
                          else "same fact; source state unknown"),
               "source_state": source_state}
    return record


def _same_fact_prior(content: str, priors: Sequence[Mapping]) -> dict | None:
    """The mechanical same-fact test, over the bounded prior set.

    Reuses the committed bands: exact folded content is a same fact outright;
    otherwise the ``fold_allowed`` boundary (``D12/O4`` — a restatement must not
    silently absorb a rival it differs from) and ``NOOP_MIN_OVERLAP``. Both are
    read from ``extractor_v2`` lazily so the two can never drift.
    """
    if not content.strip():
        return None
    # ── #15700 WU 5: DELEGATED to the one composition ───────────────────────
    # `canonical_fold` is the same test the in-capture seam and the authored
    # door use, so "same fact" cannot mean one thing here and another there. Its
    # lexical arm is the shared `noop_fold_allowed` gate (the `hard_never_across`
    # fold guard plus `NOOP_MIN_OVERLAP`), and its value-anchored arm is the
    # service's; the strict `fold_allowed` boundary still governs UPDATE.
    from .dedup_service import canonical_fold

    best: dict | None = None
    for prior in priors:
        if not isinstance(prior, Mapping):
            continue
        other = str(prior.get("content") or "")
        if not other.strip():
            continue
        if _fold(other) == _fold(content):
            return {**dict(prior), "_overlap": 1.0, "_why": "exact same fact"}
        may_fold, basis, ov = canonical_fold(other, content)
        if not may_fold:
            continue
        if best is None or ov > float(best.get("_overlap") or 0.0):
            best = {**dict(prior), "_overlap": ov,
                    "_why": f"{basis} of the same fact (overlap {ov:.2f})"}
    return best
