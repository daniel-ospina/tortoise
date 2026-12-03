"""Declared RELATION cardinality — the pack's own answer to "one value or many".

⭐ Why this module exists. `packs/*/manifest.yaml` has declared `cardinality` on a
relation since the manifest format was written (`one_to_one`, `one_to_many`,
`many_to_one`, `many_to_many`), the registry validates it at load and `list_relations()`
carries it — and **nothing read it for a decision**. Meanwhile the NAND seam was asking
a MODEL, once per candidate pair, the question those declarations already answer once
per relation: *can this thing hold one value, or many?*

That is not a stylistic duplication. `ownedBy: many_to_one` means an account has ONE
owner, so a second owner is a disagreement; `hasPart: one_to_many` means a parent has
MANY parts, so a second part is an addition and nothing follows. A model that guesses
"one" where the pack declared "many" fabricates exactly the conflict #14924 is about,
and a model that guesses "many" where the pack declared "one" silences a real
disagreement. The declaration is the business rule; the model is the fallback.

⛔ **Scope, stated rather than implied.** This is the READER plus the claim-side
consumer, which is what this change can measure today. The structural write path
(`plan_relation_edges`, `admissible_predicates`) has the same question and does not
consult this yet — an edge whose relation is `many_to_one` should REPLACE rather than
add, and that path needs its own measurement before it changes what it writes.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MANY_VALUED",
    "ONE_VALUED",
    "RelationDeclaration",
    "cardinality_for_entities",
    "cardinality_for_predicate",
    "declared_relations",
]

#: The declaration vocabulary, as `pack_registry` validates it.
ONE_VALUED: frozenset[str] = frozenset({"one_to_one", "many_to_one"})
MANY_VALUED: frozenset[str] = frozenset({"one_to_many", "many_to_many"})


@dataclass(frozen=True)
class RelationDeclaration:
    """One declared relation, with the fields a decision actually needs."""

    predicate: str
    pack: str = ""
    from_kind: str = ""
    to_kind: str = ""
    mechanism: str = ""
    semantics: str = ""
    cardinality: str = ""
    direction: str = ""
    near_misses: tuple[str, ...] = ()

    @property
    def slot(self) -> str | None:
        """``"one"``/``"many"`` — the declaration's answer, or ``None`` when silent."""
        if self.cardinality in ONE_VALUED:
            return "one"
        if self.cardinality in MANY_VALUED:
            return "many"
        return None


def _rows(registry: Any) -> Sequence[Mapping] | None:
    """The declared relations, from the ONE process-wide catalog.

    ``None`` means the catalog could not be read, which is NOT "no declarations" — a
    caller must be able to tell "this deployment declares none" from "I could not find
    out", the same discipline the constraint reader keeps.
    """
    try:
        if registry is None:
            from .domain_loader import _get_registry

            registry = _get_registry()
            if registry is None:
                return None
        return list(registry.list_relations())
    except Exception:
        return None


def declared_relations(registry: Any = None) -> list[RelationDeclaration] | None:
    rows = _rows(registry)
    if rows is None:
        return None
    out: list[RelationDeclaration] = []
    for row in rows:
        predicate = str(row.get("predicate") or "")
        if not predicate:
            continue
        out.append(RelationDeclaration(
            predicate=predicate,
            pack=str(row.get("pack") or ""),
            from_kind=str(row.get("fromKind") or row.get("from") or ""),
            to_kind=str(row.get("toKind") or row.get("to") or ""),
            mechanism=str(row.get("mechanism") or ""),
            semantics=str(row.get("semantics") or ""),
            cardinality=str(row.get("cardinality") or ""),
            direction=str(row.get("direction") or row.get("effective_direction") or ""),
            near_misses=tuple(str(n) for n in (row.get("nearMisses") or ())),
        ))
    out.sort(key=lambda d: (d.predicate, d.pack))
    return out


def cardinality_for_predicate(predicate: str,
                              declarations: Sequence[RelationDeclaration] | None,
                              ) -> str | None:
    """The declared slot for ONE predicate, or ``None`` when nothing declares it.

    Two packs disagreeing about one predicate is not an answer: the caller must fall
    back to asking, never to picking. That is the same fail-closed rule the constraint
    reader keeps.
    """
    if not predicate or not declarations:
        return None
    answers = {d.slot for d in declarations
               if d.predicate == predicate and d.slot is not None}
    if len(answers) == 1:
        return answers.pop()
    return None


def _bare(kind: str) -> str:
    return kind.split(":")[-1].replace("_", " ").lower()


def cardinality_for_entities(names: Iterable[str],
                             kinds: Mapping[str, str] | None,
                             declarations: Sequence[RelationDeclaration] | None,
                             ) -> str | None:
    """The declared slot for a pair of assertions, resolved through their ENTITY KINDS.

    An assertion pair names entities, not a predicate, so the bridge is the kind: a
    declared relation whose ``fromKind``/``toKind`` both appear among the pair's shared
    entities' kinds answers for that pair. ``None`` — no kind in common with any
    declaration — means the pack said nothing about this pair, and the caller asks.

    ⛔ The resolution is deliberately strict, and a wrong ``many`` is the expensive
    direction: it silences a real disagreement, which is the recall loss #14924 exists
    to fix. Two rules follow from that:

    * **BOTH ends must be present**, so a scope naming one kind resolves nothing.
    * **The two ends must be DISTINCT KINDS.** A SELF-referencing declaration says how
      two instances of a kind relate to each other — the shipped catalog has one,
      ``blocks pm:card -> pm:card many_to_many`` — and reading it as "a card's slot is
      many-valued" silences every contradiction about a card. Measured before the guard:
      "The Vendor Card is approved by legal" against "… was rejected by legal" became a
      declared-many addition and wrote nothing, on a declaration about BLOCKING.
    """
    if not names or not kinds or not declarations:
        return None
    present = {_bare(kinds[name]) for name in names if kinds.get(name)}
    if not present:
        return None
    slots: set[str] = set()
    for decl in declarations:
        if decl.slot is None:
            continue
        ends = {_bare(k) for k in (decl.from_kind, decl.to_kind) if k}
        # ⛔ TWO DISTINCT kinds, both present. `len(ends) == 2` drops a self-relation
        # (a kind against itself), which says something about two instances of it and
        # nothing about whether one instance's slot is single-valued.
        if len(ends) == 2 and ends <= present:
            slots.add(decl.slot)
    if len(slots) == 1:
        return slots.pop()
    return None
