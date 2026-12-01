"""The ADMISSION TEST (``#14910`` stage 4) — a mention becomes a graph entity
only if it types into a kind the active core/pack declares.

**The rule, and why it is the anti-noise rule.** ``#14911``'s ``T-minutiae`` tier
is a build log: `build #812`, `TICKET-4471`, `14:32:07`, `210 ms`, `214 tests`,
`lint ok`. Every one of those is *about* something real and none of them is
knowledge about the business — they are **evidence about a run**. The research
rule this stage encodes is the packs' own reason to exist: *model only what your
questions require.* The pack is the competency-question set, so a kind only the
pack declares is a kind some question needs; a mention that types into none of
them answers no question the graph is asked.

So: **typed into a declared kind → node. Everything else → evidence** (the quote,
its source, and what it supports), never a node.

⚠️ **"Nothing is discarded" is true of what this module RETURNS, not of the
graph.** The evidence record rides the capture receipt (``result["admission"]`` →
``sdk._capture_session``'s ``meta``/``resp``); nothing journals it, so a caller
that drops the response drops the mention with it. That is the honest boundary,
named here rather than implied, and journalling demotions as Events is the
follow-up (it is a write-path addition, not a change to this rule).

**What "declared" means here, exactly** (the boundary is the whole gate, so it is
spelled rather than implied):

* **The active packs' declared kinds** — ``ontology.objectKinds`` /
  ``pointKinds`` / ``eventKinds`` / ``documentKinds`` / ``actionKinds`` (and the
  ``kindDefs`` that name them), both as the namespaced spelling
  (``product-strategy:feature``) and its local half (``feature``), because the
  classifier emits either.
* **Core's declared CONCEPT kinds** — ``pack_registry``'s canonical object / point
  / event / document / action sets and the §5 Subject kinds. Core is a pack like
  any other: it declares what the base vocabulary can type.
* **NOT the six layer labels** (``Object``, ``Subject``, ``Point``, ``Event``,
  ``Source``, ``Document``, ``Action``). ⛔ A layer label is not a kind — it is
  which TABLE a row lives in. A mention the classifier could only place as
  ``Object`` has not been typed at all; that is precisely the admission failure
  this test exists to catch, and admitting it because a table name matched would
  make the gate unable to say no to anything.
* **NOT the NIL buckets** (``""``, ``other``, ``unknown``, ``none``). ``other`` is
  the documented nil bucket (``pack_registry``: *"the NIL bucket"*), i.e. an
  explicit "I could not type this" — the one answer that must never be read as a
  typing.

**⛔ Abstain, never destroy — the direction matters more than the rule's reach.**
The admission test runs on a premise: that the declarations were readable and
that *something* in the batch WAS typed. If the declarations cannot be read, or
if NOT ONE entity in the batch carries a declared concept kind, then the premise
is absent and the test says nothing — it returns every entity unchanged, records
``applied: False`` and the reason, and the capture lands as it would have. That
is the fail-open direction every gate in this repo takes, and here it is also the
non-destructive one: a gate that cannot distinguish "untyped garbage" from "this
box's kind vocabulary did not load" must not delete the graph.

⛔ **Contradiction checks** (``#14910``): no kind is minted here — that is the
whole point, so ``option``/``criterion``/``evidence`` stay not-kinds and a
demoted mention becomes an *evidence record*, not a new node type. No MCP/SDK
surface grows (the record rides the capture's own result). ``dream.py`` is
untouched. THE RECORD IS THE TRUTH (§2.0): this module never rewrites or deletes
a stored claim — it filters what THIS capture proposes to create and keeps the
rejected proposals in the record.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "ADMITTED",
    "DECLARED",
    "LAYER_LABELS",
    "NIL_KINDS",
    "NOT_DECLARED",
    "NOT_TYPED",
    "admission_test",
    "admit_entities",
    "classify_kind",
    "declared_kind_universe",
]

# ── the vocabulary ─────────────────────────────────────────────────────────

#: The three outcomes of :func:`classify_kind`. ``NOT_TYPED`` and
#: ``NOT_DECLARED`` are kept apart on purpose (``docs/ax/ax-principles.md`` §2:
#: never flatten different failures into one label): "you typed this as a table"
#: and "you typed it into a kind no pack declares" are different facts about the
#: extractor, and an operator reading the record needs to tell them apart.
DECLARED = "declared"
NOT_TYPED = "not_typed"
NOT_DECLARED = "not_declared"
ADMITTED = DECLARED

#: Which TABLE a row lives in — never a kind. See the module docstring.
LAYER_LABELS: frozenset[str] = frozenset({
    "object", "subject", "point", "event", "source", "document", "action",
    "entity", "node",
})

#: The documented NIL buckets — an explicit "could not type this".
NIL_KINDS: frozenset[str] = frozenset({
    "", "other", "unknown", "none", "n/a", "null", "nil", "unclassified",
})


class KindUniverse(frozenset):
    """The admission universe, carrying whether the PACK catalog was readable.

    ⛔ The attribute is the whole reason this is a type rather than a bare
    ``frozenset``. Core's concept kinds are compiled in, so the universe is never
    EMPTY even when ``domain_loader._get_registry`` fails — which meant the
    "unreadable vocabulary ⇒ abstain" arm could not fire for the one failure that
    matters: a failed pack read silently narrowed the universe to core-only, every
    pack-typed mention was demoted as ``not_declared``, and the receipt blamed the
    extractor's typing for a vocabulary this module never saw. Measured with the
    registry forced to raise: ``applied: True``, one core-typed entity kept, one
    pack-typed entity demoted ``not_declared``.
    """

    packs_read: bool

    def __new__(cls, items: object = (), *,
                packs_read: bool = True) -> KindUniverse:
        self = super().__new__(cls, items)  # type: ignore[arg-type]
        self.packs_read = packs_read
        return self


def _local(kind: object) -> str:
    """The namespace-free, casefolded spelling — ``product-strategy:feature`` →
    ``feature``; ``core:organization`` → ``organization``."""
    return str(kind or "").strip().casefold().rpartition(":")[2]


def _spellings(kind: object) -> tuple[str, str]:
    full = str(kind or "").strip().casefold()
    return full, full.rpartition(":")[2]


# ── the declared universe ──────────────────────────────────────────────────


def _core_concept_kinds() -> frozenset[str]:
    """Core's declared CONCEPT kinds, in both spellings the classifier emits.

    Read from ``pack_registry``'s canonical sets — the same constants the pack
    reference universe is built from (``CORE_KINDS`` / ``CORE_ALIASED_KINDS``,
    which adds the §5 Subject kinds ``CORE_KINDS`` omits: ``organization``,
    ``team``, ``role``, ``naturalPerson``, ``legalPerson``). The layer labels are
    removed here rather than at the comparison, so a caller reading the universe
    sees the thing the test actually uses.
    """
    try:
        from .pack_registry import CORE_ALIASED_KINDS
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        logger.debug("admission: core kind vocabulary unreadable", exc_info=True)
        return frozenset()
    out: set[str] = set()
    for kind in CORE_ALIASED_KINDS:
        local = _local(kind)
        if local in LAYER_LABELS or local in NIL_KINDS:
            continue
        out.add(local)
        out.add(f"core:{local}")
    return frozenset(out)


def declared_kind_universe(
    active: Sequence[str] | frozenset[str] | None = None,
    *,
    registry: Any = None,
) -> frozenset[str]:
    """Every kind the active core/pack set DECLARES — the admission universe.

    ``active`` is the graph's pack-approval set (``pack_state.
    graph_installed_namespaces``' return): a frozenset of namespaces narrows the
    universe to core + those packs; ``None`` means the graph has no records, so
    the catalog union applies (the same fallback ``extractor_v2`` makes for the
    classifier's kind index — one resolver, one meaning). An EMPTY frozenset is a
    graph deliberately pinned to core alone, and it is honoured as such.

    Returns both spellings of each kind (``feature`` and
    ``product-strategy:feature``), because the classifier emits either and a
    universe that matched only one spelling would demote a correctly-typed
    mention — a false block on the exact path this test protects.
    """
    universe: set[str] = set(_core_concept_kinds())
    #: ⛔ The read outcome is part of the ANSWER, not a log line: a caller that
    #: only sees a non-empty set cannot tell "no pack declares this kind" from
    #: "the declarations did not load", and demoting on the second is the
    #: destructive direction this gate must never take.
    packs_read = True
    try:
        if registry is None:
            from .domain_loader import _get_registry

            registry = _get_registry()
        if registry is None:
            # No catalog at all: the core half is real, the pack half is absent.
            packs_read = False
            packs, rows = {}, {}
        else:
            packs = getattr(registry, "packs", None) or {}
            rows = registry.list_all_kinds() or {}
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        logger.debug("admission: pack kind vocabulary unreadable", exc_info=True)
        packs, rows = {}, {}
        packs_read = False
    if active is not None:
        wanted = {str(a).strip() for a in active if str(a or "").strip()}
        packs = {ns: p for ns, p in packs.items() if ns in wanted}
    for field_name in ("objectKinds", "pointKinds", "eventKinds",
                       "documentKinds", "actionKinds"):
        for kind in (rows or {}).get(field_name) or ():
            full = str(kind or "").strip().casefold()
            if not full:
                continue
            namespace = full.rpartition(":")[0]
            if active is not None and namespace and namespace not in {
                    str(a).strip() for a in active}:
                # The catalog union lists every LOADABLE pack; an `active` set
                # narrows the admission universe to what this graph allows, and
                # `list_all_kinds()` cannot narrow by itself.
                continue
            universe.add(full)
            universe.add(full.rpartition(":")[2])
    # `kindDefs` names the kinds the pack's OWN vocabulary defines; a kind there
    # but not in the `objectKinds`-style lists is still declared (some packs
    # define a kind only to describe it).
    for namespace, pack in (packs or {}).items():
        for field_name in ("object_kinds", "point_kinds", "event_kinds",
                           "document_kinds", "action_kinds"):
            for kind in getattr(pack, field_name, ()) or ():
                local = _local(kind)
                if not local:
                    continue
                universe.add(local)
                universe.add(f"{namespace}:{local}".casefold())
        definitions = getattr(pack, "kind_defs", None) or {}
        for kind in definitions:
            local = _local(kind)
            if not local:
                continue
            universe.add(local)
            universe.add(f"{namespace}:{local}".casefold())
    return KindUniverse(universe, packs_read=packs_read)


def classify_kind(kind: object, universe: frozenset[str]) -> str:
    """``DECLARED`` / ``NOT_TYPED`` / ``NOT_DECLARED`` for one mention's kind.

    The order is the rule: a NIL bucket is ``NOT_TYPED`` (the extractor said it
    could not type this), a layer label is ``NOT_TYPED`` (a table is not a kind),
    and only then is the declaration consulted. A kind absent from ``universe`` is
    ``NOT_DECLARED`` — a real typing into something no pack's questions require.
    """
    full, local = _spellings(kind)
    if not full or full in NIL_KINDS or local in NIL_KINDS:
        return NOT_TYPED
    if full in LAYER_LABELS or local in LAYER_LABELS:
        return NOT_TYPED
    if full in universe or local in universe:
        return DECLARED
    return NOT_DECLARED


# ── the test over one batch ────────────────────────────────────────────────


def admission_test(
    embed_list: Mapping,
    *,
    universe: frozenset[str] | None = None,
    source: str | None = None,
) -> dict:
    """Run the admission test over one batch's entities.

    Returns::

        {
          "admitted": [ entity rows, unchanged ],
          "evidence": [ {name, kind, verdict, quote, source, supports} ],
          "stats":    {entities, admitted, demoted, not_typed, not_declared, …},
          "applied":  bool,     # False = the test abstained (see below)
          "warnings": [...],
        }

    **Each demoted mention becomes an EVIDENCE record** carrying three things, so
    the knowledge is kept rather than dropped:

    * ``quote`` — the verbatim source text the mention came from (the item's own
      ``quote`` when the extractor captured one, otherwise the item's content,
      truncated to :data:`QUOTE_MAX`). Never a paraphrase: the evidence's value is
      that it is what the source said.
    * ``source`` — the capture's own source key (``session:<id>`` in the v2 lane),
      when the caller supplies one. Absent stays absent; this module does not
      invent a provenance.
    * ``supports`` — WHICH of this batch's claims/events mention it, by content.
      That is the "what it supports" the acceptance asks for: a demoted mention is
      attached to the statements it appeared in, so a reader can find the
      statement and read the mention in place.
    """
    rows = [e for e in (embed_list.get("entities") or ())
            if isinstance(e, Mapping)]
    stats: dict = {
        "entities": len(rows), "admitted": 0, "demoted": 0,
        "not_typed": 0, "not_declared": 0, "abstained": None,
    }
    warnings: list[str] = []
    if not rows:
        stats["abstained"] = "the batch named no entities"
        return {"admitted": [], "evidence": [], "stats": stats,
                "applied": False, "warnings": warnings}
    if universe is None:
        universe = declared_kind_universe()
    if not universe:
        stats["abstained"] = "the declared kind universe could not be read"
        warnings.append(
            "admission test abstained: no declared kind universe could be read, "
            "so every entity was kept — a gate that cannot see the declarations "
            "must not delete the graph")
        return {"admitted": list(rows), "evidence": [], "stats": stats,
                "applied": False, "warnings": warnings}
    if getattr(universe, "packs_read", True) is False:
        # ⛔ THE ONE FAILURE THE EMPTY-SET ARM CANNOT SEE. Core's kinds are
        # compiled in, so an unreadable PACK catalog still yields a non-empty
        # universe — and grading against it would demote every pack-typed mention
        # as `not_declared`, i.e. blame the extractor for a read that failed.
        stats["abstained"] = ("the pack catalog could not be read — only core "
                              "kinds were visible")
        warnings.append(
            "admission test abstained: the PACK catalog could not be read, so "
            "only core kinds were visible — every entity was kept, because "
            "'no installed pack declares this kind' is not a claim this run can "
            "make")
        return {"admitted": list(rows), "evidence": [], "stats": stats,
                "applied": False, "warnings": warnings}
    admitted: list[Mapping] = []
    demoted: list[tuple[Mapping, str]] = []
    for entity in rows:
        verdict = classify_kind(entity.get("kind"), universe)
        if verdict == DECLARED:
            admitted.append(entity)
            stats["admitted"] += 1
        else:
            demoted.append((entity, verdict))
            stats["demoted"] += 1
            stats[verdict] += 1
    if not admitted:
        # ⛔ THE PREMISE IS ABSENT: not one entity in this batch types into a
        # declared kind. Either the vocabulary did not load or the whole batch is
        # untyped, and from here the two are indistinguishable — so the test
        # ABSTAINS (keeps everything, says why) instead of deleting a capture.
        stats["abstained"] = (
            "not one entity in this batch types into a declared kind")
        warnings.append(
            "admission test abstained: no entity in this batch carried a "
            "declared concept kind, which is indistinguishable from an "
            "unreadable kind vocabulary — every entity was kept and the "
            "demotion share is reported")
        return {"admitted": list(rows), "evidence": [], "stats": stats,
                "applied": False, "warnings": warnings}
    evidence = [_evidence(entity, verdict, embed_list, source)
                for entity, verdict in demoted]
    if demoted:
        warnings.append(
            f"admission test: {len(demoted)} of {len(rows)} mention(s) typed "
            f"into no declared kind and were kept as EVIDENCE, not nodes: "
            + ", ".join(sorted(str(e.get("name")) for e, _v in demoted
                               if e.get("name"))[:8]))
    return {"admitted": admitted, "evidence": evidence, "stats": stats,
            "applied": True, "warnings": warnings}


#: How much of a quote an evidence record keeps. 200 is the capture's own
#: `quote` bound (``OUTPUT_CONTRACT``: "verbatim source text, <=200 chars"), so
#: an evidence record is never longer than the quote it came from.
QUOTE_MAX = 200


def _evidence(
    entity: Mapping, verdict: str, embed_list: Mapping, source: str | None,
) -> dict:
    """One demoted mention as an evidence record — quote, source, what it supports."""
    name = str(entity.get("name") or "").strip()
    quote = ""
    supports: list[dict] = []
    for section in ("points", "events"):
        for item in embed_list.get(section) or ():
            if not isinstance(item, Mapping):
                continue
            mentions = {str(n).strip().casefold()
                        for n in (item.get("about_entities") or ())}
            if name.casefold() not in mentions:
                continue
            content = str(item.get("content") or "").strip()
            if not quote:
                quote = str(item.get("quote") or content)[:QUOTE_MAX]
            if content:
                supports.append({"section": section,
                                 "content": content[:QUOTE_MAX],
                                 "point_id": item.get("id") or item.get("point_id")})
    return {
        "name": name,
        "kind": str(entity.get("kind") or ""),
        "verdict": verdict,
        "quote": quote,
        "source": source,
        "supports": supports,
    }


def admit_entities(
    embed_list: Mapping,
    *,
    universe: frozenset[str] | None = None,
    source: str | None = None,
) -> dict:
    """Stage 4's entry point: the test, plus the entity list to materialise.

    Returns the same record shape as :func:`admission_test` plus
    ``entities`` — the list the write path should use. When the test abstained,
    ``entities`` is the batch's own list, unchanged (see the module docstring's
    "abstain, never destroy").
    """
    result = admission_test(embed_list, universe=universe, source=source)
    result["entities"] = result["admitted"]
    return result
