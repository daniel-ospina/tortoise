"""#15389 — the part-whole deprecation cascade, over the choice-set engine.

**Issue of record:** #15389. **Design of record:** the issue's own owner rulings
(2026-12-04) and `docs/architecture/CHOICE-SETS.md` §6.1 / §6.2 / §9.

THE RULES THIS IMPLEMENTS (owner, 2026-12-04):

1. **Objects cascade; arguments never do.** A `:Point` is an argument, so a
   cascade never ends one — a claim that argued about a deprecated product may
   become moot, and that is the reader's judgement, not the cascade's.
2. **A part survives while ANY whole above it is live.** Two products use one
   API; one product is deprecated and the API is still in use — so the API stays.
3. **So the cascade is a PRUNING to a fixpoint, not a tree walk.** A part is
   ended only when **all** of its live wholes are being ended, and a part it
   ends this way can itself be the last whole above something further down.
4. **Un-ending does not cascade** — raising a whole again raises nothing below it.
5. **Cycles terminate** — `hasPart` is `<->` and nothing forbids a cycle, so the
   traversal carries a visited set AND a depth bound that is reported when it
   truncates the walk (a silently truncated cascade would leave parts live for no
   visible reason).
6. **`superseded` cascades too** (owner ruling on the issue), and a part mirrors
   the word of the wholes that justify it **where it can**: `superseded` names a
   successor (`ONTOLOGY` §4.3, enforced by `update_knowledge`), and a cascade
   cannot know a part's replacement, so a part is ended `deprecated` unless the
   caller supplies a successor for it. Mixing the two words inside one cascade is
   explicitly the implementation's decision, left open by the ruling.

⛔ **A DEPRECATION IS NOT BELIEF-NEUTRAL FOR SETS** (the #15195 obligation relayed
onto #15389). A set prices one 2-input operator per expected-value pair, and when
a member **or the set's source** stops being current the projection re-derives and
those operators are deleted — taking the mitigation history hanging off them with
them. So the preview counts, per affected set, the pair couplings the cascade
removes and the distinct mitigations lost (counted once), and it says **which arm**
did it: ending a **source** empties the whole set's pricing; ending a **member**
removes only that member's pairs. The count is not computed by a second copy of
the arithmetic: the preview asks the same three helpers the currency hook uses
(`choice_sets.desired_pairs` / `owned_pair_index` / `stale_operators`), so
"the preview's number matches what actually happens" holds by construction and is
pinned by a test.

TWO CALLS, like `delete_knowledge` (#9660's protocol, which this copies rather
than inventing): the first call **writes nothing** and returns the exact tree —
what would end, what would NOT end and why, the set impacts, and the arguments
that are deliberately untouched — plus a token bound to that exact plan; the
second carries the token and performs exactly it. A plan that no longer matches
the graph is REFUSED, never applied silently.

WHY THIS IS NOT AN MCP TOOL (and not a public SDK method): both are surface
changes needing the owner's approval and a `config/surface-manifest.yml` cut
(`CONTRIBUTING.md`), and this lane has neither. The doors are underscore-private
methods on `TortoiseSDK` (`_deprecation_cascade_preview` /
`_deprecation_cascade_apply`) and this module's two functions, exactly as the
choice-set engine's doors are.

TWO CARRIERS OF COMPOSITION, both writable on today's surface:

* a **`hasPart` choice set** (#15195) — source = the whole, live members = the
  parts, priced as `IMPL` pairs;
* a **bare `hasPart` edge** — `link_entities(relation="hasPart")`, ONTOLOGY §3.6's
  structural spelling (`whole -[:hasPart]-> part`).

⛔ A legacy part/whole **operator** is deliberately NOT a carrier: an operator's
inputs carry no whole/part direction, so reading one would mean guessing which
endpoint is the whole — and the operator writer is retired from the approved
surface (`create_operator` → `link_entities`).

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import deletion
from .choice_sets import (
    SetState,
    _currency,
    _current_member_ids,
    _member_buckets,
    _mitigations_of,
    _plural,
    _resolve_reference,
    desired_pairs,
    fold_journal,
    owned_pair_index,
    read_journal,
    read_nodes,
    stale_operators,
)
from .lifecycle_vocabulary import is_lifecycle_ending, read_caller_status

_logger = logging.getLogger(__name__)

#: The lifecycle word a cascade applies when the caller does not name one.
DEFAULT_WORD = "deprecated"

#: How deep the walk may go. A chain deeper than this is NOT cascaded and the
#: preview says so, naming the bound: a silently truncated cascade would leave
#: parts live with no visible reason, which is the failure mode this feature
#: exists to remove.
DEFAULT_MAX_DEPTH = 16

#: How many argued-about Points a preview NAMES (the count is always exact; the
#: list is capped so a heavily-argued object cannot bury the rest of the tree).
ARGUMENT_LIST_LIMIT = 20

#: The kinds that are STRUCTURE, and therefore the kinds that cascade. An
#: `:Object` is a product / market / feature / epic; a `:Subject` is an actor.
#: `:Point` is an argument (rule 1) and `:Event` is a deliberation, which ends
#: through the decision state table (`endedAt` + `outcome`) — a cascade must not
#: invent an end time for one.
STRUCTURE_LABELS: frozenset[str] = frozenset({"Object", "Subject"})

#: The `hasPart` word — one spelling, read from the choice-set grammar.
HAS_PART_WORD = "hasPart"

TOKEN_KIND = "deprecation-cascade"

# ── refusals: state · exactly what failed · what to do ─────────────────────
REFUSAL_NOT_AN_ENDING = "not an ending"
REFUSAL_ENTITY_UNRESOLVED = "entity unresolved"
REFUSAL_ENTITY_AMBIGUOUS = "entity ambiguous"
REFUSAL_NOT_STRUCTURE = "not structure"
REFUSAL_SUCCESSOR_REQUIRED = "successor required"
REFUSAL_CONFIRMATION_REQUIRED = "confirmation required"
REFUSAL_CONFIRMATION_STALE = "not the previewed plan"
REFUSAL_CASCADE_INCOMPLETE = "cascade incomplete"
REFUSAL_MAX_DEPTH_INVALID = "not a depth the walk can honour"


def _refusal(state: str, detail: str, repair: str) -> str:
    """One refusal line: the state, what failed, and the performable repair."""
    return f"{state}: {detail} — {repair}"


class CascadeRefused(ValueError):
    """A cascade that did not run. Every subclass is a REFUSAL, never a write."""


class CascadeIncomplete(ValueError):
    """Applied PART of the plan, then a door refused one node — reported, never silent."""


# ── the plan ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CascadeRow:
    """One entity the cascade would end, with the reason it is in the tree."""

    id: str
    kind: str
    display: str
    word: str
    reason: str
    depth: int
    successor: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "kind": self.kind,
                               "display": self.display, "word": self.word,
                               "reason": self.reason, "depth": self.depth}
        if self.successor:
            out["successor"] = self.successor
        return out


@dataclass(frozen=True)
class SetImpact:
    """One set this cascade changes the pricing of, and by which arm."""

    set_id: str
    source: str
    word: str
    charge: str
    arm: str                      # "source" | "member"
    members: tuple[str, ...]      # the membership set the line DISCLOSES as the
                                  # one that STILL RENDERS once this call is done:
                                  # the RENDER set (fold-live and current, so a
                                  # draft counts — it renders but prices no pairs)
                                  # minus the members this call itself ends; the
                                  # ending members for a member arm
    #: Memberships that render NOW and that THIS call ends — the source arm
    #: retires no membership edge (§6.1), but a member that ends as a part stops
    #: rendering as a member, so the line must not count it as staying. For a
    #: member arm these ARE the disclosed endings, so the field equals `members`.
    ending_members: tuple[str, ...]
    operators: tuple[str, ...]    # the pair operators the projection will delete


@dataclass(frozen=True)
class CascadePlan:
    root: str
    root_rendered: str
    root_word: str
    rows: tuple[CascadeRow, ...]
    spared: tuple[tuple[str, str, str], ...]      # (id, rendered kind:name, reason)
    impacts: tuple[SetImpact, ...]
    #: (ended node id, its rendered kind:name, ((Point id, its text), …))
    arguments: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...]
    operators: tuple[str, ...]
    mitigations: tuple[str, ...]
    #: (predicted operator id, the distinct mitigations reached FROM it) — the
    #: attribution the CONFIRMED call needs to report the loss that happened
    #: rather than the loss the preview predicted, because a deleted operator
    #: takes its `mitigated_by` edges with it and cannot be asked afterwards.
    mitigations_by_operator: tuple[tuple[str, tuple[str, ...]], ...]
    digest: str
    bounded: bool

    @property
    def empty(self) -> bool:
        return not self.rows


# ── graph readers (the two composition carriers) ───────────────────────────

def _label_kind(node) -> str:
    """The node's display kind: its declared kind, else its label."""
    if node is None:
        return "entity"
    kind = node.kind
    if kind:
        return kind
    for label in node.labels:
        if label in STRUCTURE_LABELS:
            return label.lower()
    return "entity"


def _rendered(node, node_id: str) -> str:
    """``kind:display`` for a human line; the bare id when the node is gone."""
    if node is None:
        return node_id
    return f"{_label_kind(node)}:{node.display or node_id}"


def _is_structure(node) -> bool:
    return node is not None and any(lbl in STRUCTURE_LABELS for lbl in node.labels)


_CASCADE_OP_ANCHOR_LABELS = ("Object", "Subject", "Point", "Event")


def _bare_children_op_query(lbl: str) -> str:
    from tortoise.live import _live_only

    return (
        f"MATCH (w:{lbl}) WHERE w.id IN $ids "
        "AND coalesce(w.is_operator, false) = false "
        "WITH w "
        "MATCH (w)-[ri:INPUT]->(op:Point {is_operator: true})-[ro:IMPL]->(p) "
        "WHERE ri.idx = 0 AND ro.idx > 0 "
        "AND op.op_type = 'coherence' "
        "AND coalesce(p.is_operator, false) = false "
        f"AND {_live_only('op.status')} "
        "AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.isClosed, false) = false "
        "RETURN DISTINCT w.id, p.id, op.direction, op.label, op.semantics"
    )


def _bare_parents_op_query(lbl: str) -> str:
    from tortoise.live import _live_only

    return (
        f"MATCH (p:{lbl}) WHERE p.id IN $ids "
        "AND coalesce(p.is_operator, false) = false "
        "WITH p "
        "MATCH (w)-[ri:INPUT]->(op:Point {is_operator: true})-[ro:IMPL]->(p) "
        "WHERE ri.idx = 0 AND ro.idx > 0 "
        "AND op.op_type = 'coherence' "
        "AND coalesce(w.is_operator, false) = false "
        f"AND {_live_only('op.status')} "
        "AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.isClosed, false) = false "
        "RETURN DISTINCT p.id, w.id, op.direction, op.label, op.semantics"
    )


def _bare_children(proj, ids: Iterable[str]) -> list[tuple[str, str]]:
    """``(whole, part)`` from bare `hasPart` edges or live `coherence` operators out of ``ids``.

    ⛔ ``coalesce(w.is_operator, false) = false`` is load-bearing: a legacy
    part/whole OPERATOR writes ``(op)-[:hasPart]->(input)`` for EACH input, so
    without this every operator would read as a whole and both its endpoints as
    its parts.
    """
    from tortoise.live import is_neutral_direction, operator_semantics_matches

    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    rows = proj.g.query(
        "MATCH (w)-[:hasPart]->(p) WHERE w.id IN $ids "
        "AND coalesce(w.is_operator, false) = false "
        "RETURN w.id, p.id",
        params={"ids": wanted},
    ).result_set
    op_pairs: list[tuple[str, str]] = []
    for lbl in _CASCADE_OP_ANCHOR_LABELS:
        lbl_rows = proj.g.query(
            _bare_children_op_query(lbl),
            params={"ids": wanted},
        ).result_set
        for w, p, op_dir, op_label, op_sem in lbl_rows or []:
            if (
                w
                and p
                and not is_neutral_direction(op_dir)
                and operator_semantics_matches(
                    op_sem,
                    wanted="hasPart",
                    stored_label=op_label,
                    fallback_labels=("hasPart", "decomposesInto"),
                )
            ):
                op_pairs.append((str(w), str(p)))
    return list(dict.fromkeys(
        [(str(w), str(p)) for w, p in (rows or []) if w and p] + op_pairs
    ))


def _bare_parents(proj, ids: Iterable[str]) -> list[tuple[str, str]]:
    """``(part, whole)`` from bare `hasPart` edges or live `coherence` operators into ``ids``."""
    from tortoise.live import is_neutral_direction, operator_semantics_matches

    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    rows = proj.g.query(
        "MATCH (w)-[:hasPart]->(p) WHERE p.id IN $ids "
        "AND coalesce(w.is_operator, false) = false "
        "RETURN p.id, w.id",
        params={"ids": wanted},
    ).result_set
    op_pairs: list[tuple[str, str]] = []
    for lbl in _CASCADE_OP_ANCHOR_LABELS:
        lbl_rows = proj.g.query(
            _bare_parents_op_query(lbl),
            params={"ids": wanted},
        ).result_set
        for p, w, op_dir, op_label, op_sem in lbl_rows or []:
            if (
                p
                and w
                and not is_neutral_direction(op_dir)
                and operator_semantics_matches(
                    op_sem,
                    wanted="hasPart",
                    stored_label=op_label,
                    fallback_labels=("hasPart", "decomposesInto"),
                )
            ):
                op_pairs.append((str(p), str(w)))
    return list(dict.fromkeys(
        [(str(p), str(w)) for p, w in (rows or []) if w and p] + op_pairs
    ))


def _has_part_sets(sets: dict[str, SetState]) -> list[SetState]:
    return [s for s in sets.values() if s.word == HAS_PART_WORD]


def _set_parts(states: list[SetState], whole: str) -> list[str]:
    out: list[str] = []
    for state in states:
        if state.source == whole:
            out.extend(state.live)
    return out


def _set_parents(states: list[SetState], part: str) -> list[str]:
    return [state.source for state in states if part in state.live]


def _live_below(proj, states: list[SetState], nodes: dict, load, start: str) -> list[str]:
    """The LIVE structure nodes at the bottom of ``start``'s ended subtree.

    ⛔ THIS IS THE WHOLE QUESTION — “does it have parts” is not the same as “could a
    deeper walk end something below it”, and the descent answers the second one for
    free. A subtree of ended nodes ending in parts that a LIVE whole holds up is one
    no deeper bound can do anything about — the same question the `live_wholes`
    branch asks one level up, asked through the ended spine instead of assumed.
    Descends only through NON-current structure (that is the only way an ended part
    can hide a live orphan), so the cost is bounded by the ended subtree under ONE
    boundary candidate, not by the graph.

    ⛔ IT IS ALSO WHY THERE IS NO CHEAPER GUARD IN FRONT OF IT: an earlier revision
    called a `_has_parts` check before this one, on the theory that a leaf is the
    common case and the check saves queries. For a leaf this descent IS a single
    `_bare_children` call — the same one `_has_parts` made — so the guard saved
    nothing and cost one query per boundary candidate. It was deleted, and nothing
    depends on its absence: the row and `bounded` are both gated on this returning a
    non-empty list.
    """
    seen = {start}
    found: list[str] = []
    stack = [start]
    while stack:
        current = stack.pop()
        kids = [p for _w, p in _bare_children(proj, [current])]
        kids.extend(_set_parts(states, current))
        load(kids)
        for kid in dict.fromkeys(kids):
            if not kid or kid in seen:
                continue
            seen.add(kid)
            node = nodes.get(kid)
            if node is None or not _is_structure(node):
                continue
            if _currency(node)[0]:
                found.append(kid)
            else:
                stack.append(kid)
    return found


def _bounds_live_whole(proj, states: list[SetState], nodes: dict, load, planned: dict,
                       part: str, cut: frozenset[str] | set[str] = frozenset()
                       ) -> tuple[bool, str | None]:
    """``(a deeper walk would end it, the live whole holding it)`` for one part.

    The `live_wholes` predicate of the bound branch, factored out so the ended
    spine can be judged by the SAME rule rather than a second one: a part nothing
    live holds up (or held only by wholes that are themselves ending) is one a
    deeper walk WOULD end; a part a live, unplanned whole holds is one it cannot.

    ⛔ `load(wholes)` IS LOAD-BEARING: `nodes` holds only what THIS round
    candidated and its wholes, so a descendant's holding whole is usually absent
    and would be filtered out as “not live” — which reads as “nothing holds it”
    and restores the very over-claim this exists to remove (measured: without it,
    `mid`/`leaf`/live `gamma` still reported `bounded=True`).

    ⛔ `cut` IS THE ROUND'S BOUND-CUT SET, and it is not decoration: a whole that
    THIS round spares as bound-cut is one a deeper walk ENDS, so a part held by it
    is a part a deeper walk reaches — judging it against `planned` alone reported
    the bound withheld and that whole named as “(live)” while the receipt one row
    above disclosed that same whole as cut (measured: `mid` held by a
    bound-cut `wholesaler` read “still used by feature:wholesaler (live)” at
    `max_depth=1`, when `max_depth=3` ends `wholesaler` AND the part).
    """
    wholes = [w for _p, w in _bare_parents(proj, [part])]
    wholes.extend(_set_parents(states, part))
    wholes = list(dict.fromkeys(w for w in wholes if w))
    load(wholes)
    live = [w for w in wholes if w in nodes and _currency(nodes[w])[0]]
    if not live or all(w in planned or w in cut for w in live):
        return True, None
    return False, next(w for w in live if w not in planned and w not in cut)


# ── the walk ───────────────────────────────────────────────────────────────

def _successors_map(sdk, proj, successors: dict[str, str] | None
                    ) -> dict[str, str]:
    """Resolve the caller's ``{part: successor}`` to ``{part id: successor id}``."""
    out: dict[str, str] = {}
    for part, successor in (successors or {}).items():
        part_id, ambiguous = _resolve_reference(sdk, proj, part)
        if part_id is None:
            raise CascadeRefused(_refusal(
                REFUSAL_ENTITY_UNRESOLVED,
                f"`successors` names {part!r}, which matched "
                + ("more than one entity" if ambiguous else "no entity"),
                "pass the part's id as the key, or drop it and let the part end "
                "`deprecated`"))
        successor_id, successor_ambiguous = _resolve_reference(
            sdk, proj, successor)
        if successor_id is None:
            raise CascadeRefused(_refusal(
                REFUSAL_ENTITY_UNRESOLVED,
                f"`successors[{part!r}]` names {successor!r}, which matched "
                + ("more than one entity" if successor_ambiguous else "no entity"),
                "name the replacement by id"))
        out[part_id] = successor_id
    return out


def _part_word(justifying: list[CascadeRow],
               successors: dict[str, str],
               part_id: str,
               requested: str) -> tuple[str, str | None]:
    """The ending word a part takes, and the successor it names when it can.

    The owner's stated preference is that a part MIRRORS the word of the wholes
    that justify it. `superseded` is only sayable with a named successor
    (`ONTOLOGY` §4.3 — the door refuses the word alone), and a cascade cannot
    invent one, so the mirror applies where the caller supplied a successor for
    this part; otherwise the part takes `deprecated` ("ended, nothing replaced
    it"), which is what is true.
    """
    words = {row.word for row in justifying}
    if words == {"superseded"} and part_id in successors:
        return "superseded", successors[part_id]
    if requested == "superseded" and part_id in successors:
        return "superseded", successors[part_id]
    return "deprecated", None


def _build_plan(sdk, entity: str, *, word: str | None = None,
                max_depth: int = DEFAULT_MAX_DEPTH,
                successor: str | None = None,
                successors: dict[str, str] | None = None) -> CascadePlan:
    """Read the graph and decide the exact set — no writes, ever."""
    # ⛔ A NEGATIVE BOUND IS REFUSED, NEVER INTERPRETED. `range(1, -1 + 2)` is
    # empty, so the walk would end the root, evaluate no part and report
    # `bounded=False` — the SILENT truncation this bound exists to make loud.
    # `0` is meaningful (end only the root, every part reported as beyond the
    # bound); anything below it gets a refusal naming that writable answer.
    try:
        bound = int(max_depth)
    except (TypeError, ValueError) as exc:
        raise CascadeRefused(_refusal(
            REFUSAL_MAX_DEPTH_INVALID,
            f"max_depth={max_depth!r} is not a whole number of levels",
            "pass `0` to end only the root, or a positive number of levels")) from exc
    if bound < 0:
        raise CascadeRefused(_refusal(
            REFUSAL_MAX_DEPTH_INVALID,
            f"max_depth={max_depth!r} is negative, so the walk would truncate "
            "before it starts and report nothing as truncated",
            "pass `0` to end only the root (every part reported as beyond the "
            "bound), or a positive number of levels"))

    proj = sdk._get_proj()
    requested = read_caller_status(word if word is not None else DEFAULT_WORD,
                                   kind="an entity", count=False)
    if not is_lifecycle_ending(requested):
        raise CascadeRefused(_refusal(
            REFUSAL_NOT_AN_ENDING,
            f"`{requested}` does not end anything, so there is nothing below it "
            "to prune",
            "pass `deprecated` (or its synonyms `archived` / `retracted`) or "
            "`superseded`; to raise ONE entity use "
            "`update_knowledge(<id>, status=\"live\")` — un-ending does not "
            "cascade, by design"))

    root_id, ambiguous = _resolve_reference(sdk, proj, entity)
    if root_id is None:
        raise CascadeRefused(_refusal(
            REFUSAL_ENTITY_UNRESOLVED if not ambiguous else REFUSAL_ENTITY_AMBIGUOUS,
            f"{entity!r} matched "
            + ("more than one entity" if ambiguous else "no entity"),
            "pass the entity's id (or a name that matches exactly one entity)"))

    nodes = read_nodes(proj, [root_id], sdk=sdk)
    root_node = nodes.get(root_id)
    if not _is_structure(root_node):
        raise CascadeRefused(_refusal(
            REFUSAL_NOT_STRUCTURE,
            f"{_rendered(root_node, root_id)} is not structure, so nothing is "
            "part of it",
            "end an argument with `update_knowledge(<id>, status=\"deprecated\")`; "
            "end a decision through its own state (an ending needs `endedAt` and, "
            "when it settled something, `outcome`)"))

    root_successor: str | None = None
    if requested == "superseded":
        if not successor:
            raise CascadeRefused(_refusal(
                REFUSAL_SUCCESSOR_REQUIRED,
                "`superseded` MEANS replaced, so it names the replacement and "
                "this call names none",
                "pass `successor=<the id that replaced it>` — or use "
                "`deprecated`, which is the ending that means nothing replaced it"))
        root_successor, successor_ambiguous = _resolve_reference(
            sdk, proj, successor)
        if root_successor is None:
            raise CascadeRefused(_refusal(
                REFUSAL_ENTITY_UNRESOLVED,
                f"`successor` {successor!r} matched "
                + ("more than one entity" if successor_ambiguous else "no entity"),
                "name the replacement by id"))
    successors_by_id = _successors_map(sdk, proj, successors)

    sets = fold_journal(read_journal(proj))
    has_part = _has_part_sets(sets)

    def load(ids: Iterable[str]) -> None:
        missing = [i for i in dict.fromkeys(ids) if i and i not in nodes]
        if missing:
            nodes.update(read_nodes(proj, missing, sdk=sdk))

    planned: dict[str, CascadeRow] = {}
    if _currency(root_node)[0]:
        # ⛔ An ALREADY-ENDED root is not planned, which is what makes a second
        # run a genuine no-op (no status re-write, no re-derivation, no journal
        # row). Its parts are still traversed: a run interrupted between the root
        # and its parts must be completable, and that is the only way it can be.
        planned[root_id] = CascadeRow(
            id=root_id, kind=_label_kind(root_node),
            display=root_node.display, word=requested,
            reason="you asked", depth=0, successor=root_successor)
    spared: dict[str, tuple[str, str]] = {}
    bounded = False

    # ⛔ THE FRONTIER IS CARRIED, NOT DERIVED FROM `planned`. An already-ended
    # node that the walk reaches is TRAVERSED (its parts are examined) rather
    # than skipped: the repair this feature promises — "re-run the preview, the
    # cascade is idempotent" — must finish a run interrupted at ANY depth, not
    # only at the root. `expanded` keeps a cycle from re-expanding a node.
    expanded: set[str] = set()
    frontier: list[str] = [root_id]
    for depth in range(1, bound + 2):
        frontier = sorted({n for n in frontier if n and n not in expanded})
        if not frontier:
            break
        expanded |= set(frontier)
        children = [(whole, part) for whole, part in
                    _bare_children(proj, frontier)]
        for whole in frontier:
            children.extend((whole, part) for part in _set_parts(has_part, whole))
        beyond_bound = depth > bound
        # ⛔ A PART SPARED IN AN EARLIER ROUND IS RE-JUDGED IN THE BOUNDARY ROUND.
        # `cut_here` is round-local; the receipt is not. A part spared at depth d
        # with “still used by W (live)” is only re-candidated when W gets PLANNED —
        # and a W the boundary round CUTS never is, so the stale reason survived into
        # a receipt that reports W as “deeper than the cascade bound”. Measured
        # (`R → P`, `R → A`, `A → W`, `W → P`, all live, `max_depth=1`): `W` was cut by
        # the bound and `P` still said “still used by feature:W (live)” in the same
        # receipt — the contradiction `_no_live_reason_names_a_bound_cut` says cannot
        # happen. Reconsidering them here is what lets the boundary round's own
        # predicate decide, rather than a picker that never saw `cut_here`.
        reconsider = ({p for p in spared if p not in planned}
                      if beyond_bound else set())
        candidates = sorted({part for _whole, part in children if part}
                            | reconsider)
        parents: dict[str, list[str]] = {c: [] for c in candidates}
        for whole, part in children:
            parents.setdefault(part, []).append(whole)
        for part, whole in _bare_parents(proj, candidates):
            parents.setdefault(part, []).append(whole)
        for candidate in candidates:
            parents[candidate].extend(_set_parents(has_part, candidate))
        load(candidates)
        load([w for ws in parents.values() for w in ws])

        next_frontier: list[str] = []
        # ⛔ WHICH CANDIDATES THIS ROUND CUTS BY THE BOUND IS DECIDED BEFORE ANY
        # REASON IS WRITTEN, because one row's reason reads another row's fate.
        # `P` held up by `W2` — where `W2` is itself spared as bound-cut in this
        # same round — used to be told "still used by W2 (live)", naming as live
        # the very whole the receipt one line above reports as cut. Raising the
        # bound DOES end something new there (`W2`, and then `P`), so the bound is
        # the true reason. The predicate is transitive (a whole that is itself
        # cut by the bound is one a deeper walk ends), so it is closed to a
        # fixpoint rather than evaluated once in candidate order — an
        # order-dependent answer would make the same graph report differently by id.
        cut_here: set[str] = set()
        if beyond_bound:
            grew = True
            while grew:
                grew = False
                for candidate in candidates:
                    if candidate in planned or candidate in cut_here:
                        continue
                    node = nodes.get(candidate)
                    if node is None or not _is_structure(node):
                        continue
                    if not _currency(node)[0]:
                        continue      # the ended-part arm owns that disclosure
                    wholes = [w for w in dict.fromkeys(parents.get(candidate) or ())
                              if w in nodes and _currency(nodes[w])[0]]
                    if not wholes or all(w in planned or w in cut_here
                                         for w in wholes):
                        cut_here.add(candidate)
                        grew = True
        for part in candidates:
            if part in planned:
                continue
            node = nodes.get(part)
            if node is None:
                continue                      # a dangling journal/edge row
            if not _is_structure(node):
                spared[part] = (
                    _rendered(node, part),
                    "an argument — arguments never cascade" if _is_point(node)
                    else "not structure — it ends through its own door")
                continue
            # ⛔ The currency check is ABOVE the bound branch on purpose: an
            # already-ended part can never be “ended by this call” at ANY bound,
            # so the bound is not what spared the PART — calling it “deeper than
            # the bound” would name a cut that never happened to it. It is
            # TRAVERSED (not planned, not spared) while the walk may still
            # descend, so a deeper interrupted run heals.
            #
            # ⛔ BUT a bound that stops the walk AT an ended part still truncates
            # it: the part's own parts are below, and a live orphan down there is
            # exactly what the heal walk exists to find. So beyond the bound the
            # truncation is DISCLOSED (and `bounded` set, because raising
            # `max_depth` genuinely can end something new) with a reason that
            # speaks about its PARTS, never about the ended part itself.
            #
            # ⛔ AND THE DISCLOSURE IS ONLY TRUE WHERE THE WALK ACTUALLY STOPPED
            # SHORT. Three guards, all measured:
            #   * `part not in expanded` — the node's parts were NOT examined.
            #     An ended node is often a candidate in the SAME round its own
            #     parts are being candidated (it is both a frontier member and a
            #     part of something planned at the boundary: `acme → beta`,
            #     `acme → feat`, `beta → feat` with `feat` ended, at
            #     `max_depth=1`). Its parts own that round's disclosure, so
            #     claiming “stopped … before its parts” claims a truncation of
            #     parts the walk is enumerating RIGHT NOW, and the `bounded` it
            #     sets invites a retry that ends exactly the same entities. The
            #     cycle spelling is the same rule: `root <-> bee` at `max_depth=1`
            #     sends the ROOT back past the bound, and the root is always in
            #     `expanded` (it opens the walk), so no cut is claimed about a
            #     node whose parts were walked or about itself.
            #   * `_live_below` FINDS a live node below that a deeper walk would
            #     end. An ended LEAF yields nothing, so the sentence would name a cut
            #     that did not happen and `bounded` would promise a retry that can end
            #     nothing new — the very over-claim the `live_wholes` branch below
            #     exists to refuse.
            #   * …and that live node is NOT one this call already ends (`planned`).
            #     A planned row is ended whatever the bound is, so it is no evidence
            #     of a deeper walk's reach: `root` live, `n1` ended, `root <-> n1`, at
            #     `max_depth=0` the only live row below `n1` is the ROOT itself, and
            #     `max_depth=1` ends the identical set (measured). Counting it set
            #     `bounded=True` and printed “stopped at the depth bound” over a retry
            #     that ends nothing new.
            # Pinned by, per guard (measured, one mutant at a time):
            #   * first   — ::test_an_ended_part_is_not_disclosed_as_bound_cut_when
            #               _nothing_was_cut reddens on its own. The CYCLE spelling
            #               (::test_a_node_already_walked_that_returns_through_a
            #               _cycle_is_not_reported_as_cut) is refused by this guard
            #               where it applies and by the THIRD otherwise — it reddens
            #               only with BOTH removed.
            #   * second  — ::test_an_ended_part_whose_parts_are_held_up_is_not
            #               _reported_as_bound_cut, and ::test_an_ended_part_whose
            #               _only_child_is_an_argument_claims_no_cut for the
            #               `_is_structure` half of `_live_below`.
            #   * third   — ::test_a_live_part_below_an_ended_part_is_not_a_bound
            #               _claim_when_this_call_ends_it.
            if not _currency(node)[0]:
                if beyond_bound:
                    if part not in expanded:
                        # ⛔ …AND only where a deeper walk could actually END something
                        # below. An ended subtree whose bottom rows are held up
                        # by a LIVE, unplanned whole is one no deeper bound can do
                        # anything about — exactly the shape the `live_wholes` branch
                        # below refuses for a live part, and refusing it only one level
                        # up was this branch's remaining over-claim: `mid` ended with
                        # `leaf` below it held by a live `gamma` reported
                        # “stopped … before its parts” AND `bounded=True`, while every
                        # deeper bound ended the same entities. So the ended spine is
                        # descended and judged by the SAME predicate:
                        #   * something below is endable  -> the truncation is real
                        #   * nothing is                   -> name the live whole that
                        #                                    holds a PART BELOW IT (never
                        #                                    "still used by X": the spared
                        #                                    node is itself already ended
                        #                                    and X does not hold it — X holds
                        #                                    something under it, so the row
                        #                                    would state a relation that
                        #                                    does not exist), and do not bound
                        below = [b for b in
                                 _live_below(proj, has_part, nodes, load, part)
                                 if b not in planned]
                        verdicts = [_bounds_live_whole(proj, has_part, nodes, load,
                                                       planned, b, cut_here)
                                    for b in below]
                        if any(endable for endable, _ in verdicts):
                            spared[part] = (
                                _rendered(node, part),
                                "already ended — the walk stopped at the depth bound "
                                f"(max_depth={max_depth}) before its parts")
                            bounded = True
                        elif below:
                            holding = next(h for _e, h in verdicts if h)
                            spared[part] = (
                                _rendered(node, part),
                                "already ended; a part below it is still used by "
                                f"{_rendered(nodes.get(holding), holding)} (live)")
                else:
                    next_frontier.append(part)
                continue
            # Computed AFTER the currency check and BEFORE the bound branch, which
            # needs it to name the reason correctly (a live whole that nothing is
            # ending is not the bound's fault), and reused by the rules below.
            live_wholes = [w for w in dict.fromkeys(parents.get(part) or ())
                           if w in nodes and _currency(nodes[w])[0]]
            if beyond_bound:
                # ⛔ The BOUND is the reason only when the bound is what spared it.
                # A part whose every live whole is ending — or which has no live
                # whole left at all — is one this walk WOULD have ended at this
                # depth, so the bound is exactly what stopped it. A part still held
                # up by a whole that nothing is ending is not cut by the bound at
                # all: raising `max_depth` would end nothing new, because the live
                # whole holds it regardless. Naming the bound there reports the
                # wrong one of the issue's three reasons AND sets `bounded`, which
                # invites a retry that cannot help (and, one level up, a second
                # walk of the whole graph).
                if part in cut_here:
                    spared[part] = (
                        _rendered(node, part),
                        f"deeper than the cascade bound (max_depth={max_depth})")
                    bounded = True
                else:
                    # ⛔ The bookkeeping that keeps this row's reason TRUE: a whole
                    # this round CUTS BY THE BOUND is not “(live)” in the sense
                    # this sentence means — a deeper walk ends it, and the part
                    # with it. `part not in cut_here` is what guarantees a
                    # non-empty `planned`-free, `cut`-free whole exists here.
                    holding = next(w for w in live_wholes
                                   if w not in planned and w not in cut_here)
                    spared[part] = (
                        _rendered(node, part),
                        f"still used by {_rendered(nodes.get(holding), holding)} "
                        "(live)")
                continue
            if not live_wholes:
                # Every whole above it is ALREADY ended (an interrupted earlier
                # run, or a whole ended by hand): nothing live holds it up, so it
                # is the leftover this pruning exists to catch.
                part_word, part_successor = _part_word(
                    [], successors_by_id, part, requested)
                spared.pop(part, None)
                planned[part] = CascadeRow(
                    id=part, kind=_label_kind(node), display=node.display,
                    word=part_word, reason="no live whole is left",
                    depth=depth, successor=part_successor)
                next_frontier.append(part)
            elif all(w in planned and planned[w].depth < depth
                     for w in live_wholes):
                # ⛔ `planned[w].depth < depth` is load-bearing: a whole that was
                # planned in THIS round has not ended before this part, so the
                # part waits one round and takes 1 + its deepest whole's depth.
                # Without it the part's depth (and, under a bound, whether it is
                # ended at all) depended on whether its whole's id sorted before
                # its own — the same graph could plan it at depth d or d+1.
                justifying = [planned[w] for w in live_wholes]
                part_word, part_successor = _part_word(
                    justifying, successors_by_id, part, requested)
                words = {row.word for row in justifying}
                spoken = sorted(words)[0] if len(words) == 1 else requested
                spared.pop(part, None)
                planned[part] = CascadeRow(
                    id=part, kind=_label_kind(node), display=node.display,
                    word=part_word,
                    reason=f"all {len(live_wholes)} of its wholes are being {spoken}",
                    depth=depth, successor=part_successor)
                next_frontier.append(part)
            else:
                # ⛔ Nothing lands in `spared` for good here: every blocking whole
                # is planned at THIS depth, so the part is re-candidated on the
                # next pass and takes 1 + that whole's depth. The row is kept
                # honest for the case the walk stops before then.
                blocking = next(
                    (w for w in live_wholes
                     if w not in planned or planned[w].depth >= depth),
                    live_wholes[-1])
                blocking_rendered = _rendered(nodes.get(blocking), blocking)
                if blocking in planned:
                    reason = (f"its whole {blocking_rendered} is ending at this "
                              "depth — it follows on the next pass")
                else:
                    reason = f"still used by {blocking_rendered} (live)"
                spared[part] = (_rendered(node, part), reason)
        if beyond_bound:
            break
        frontier = next_frontier

    rows = tuple(sorted(planned.values(), key=lambda r: (r.depth, r.id)))
    planned_ids = {row.id for row in rows}
    impacts, operators, mitigations, mitigations_by_operator = _impacts(
        sdk, planned_ids)
    arguments = _referenced_arguments(sdk, proj, planned_ids, nodes)
    digest = _digest(root_id, requested, rows, impacts, mitigations)
    spared_rows = tuple(sorted(
        ((part, rendered, reason) for part, (rendered, reason) in spared.items()
         if part not in planned_ids), key=lambda r: (r[2], r[0])))
    return CascadePlan(root=root_id,
                       root_rendered=_rendered(root_node, root_id),
                       root_word=requested, rows=rows,
                       spared=spared_rows, impacts=impacts, arguments=arguments,
                       operators=operators, mitigations=mitigations,
                       mitigations_by_operator=mitigations_by_operator,
                       digest=digest, bounded=bounded)


def _is_point(node) -> bool:
    return node is not None and "Point" in node.labels


# ── the set half: what this cascade costs in belief ────────────────────────

def _mitigations_by_operator(proj, operator_ids: Iterable[str]
                            ) -> dict[str, tuple[str, ...]]:
    """WHICH mitigation loss belongs to WHICH predicted coupling.

    The edge shape is `choice_sets._mitigations_of`'s own —
    ``(operator)-[:mitigated_by]->(mitigation)``, the operator as SOURCE — but
    projected per operator instead of collapsed into one distinct set. §6.2's
    distinct total is the PREVIEW's number (what would be lost if the whole
    predicted set went); the CONFIRMED call has to report the loss that
    actually happened, and after a delete its ``mitigated_by`` edges are gone,
    so the attribution has to be carried in the plan rather than re-read.
    """
    wanted = [i for i in dict.fromkeys(operator_ids) if i]
    if not wanted:
        return {}
    rows = proj.g.query(
        "MATCH (o:Point)-[:mitigated_by]->(m:Point) WHERE o.id IN $ids "
        "RETURN DISTINCT o.id, m.id",
        params={"ids": wanted},
    ).result_set
    out: dict[str, list[str]] = {}
    for operator_id, mitigation_id in rows or []:
        if operator_id and mitigation_id:
            out.setdefault(str(operator_id), []).append(str(mitigation_id))
    return {op_id: tuple(sorted(set(ids))) for op_id, ids in out.items()}


def _impacts(sdk, planned_ids: set[str]
             ) -> tuple[tuple[SetImpact, ...], tuple[str, ...], tuple[str, ...],
                        tuple[tuple[str, tuple[str, ...]], ...]]:
    """Per-set couplings this cascade deletes, plus the distinct totals.

    ⛔ THE ARITHMETIC IS THE CURRENCY HOOK'S OWN (see the module docstring): the
    member list the projection will see AFTER the cascade is fed to
    `desired_pairs`, the set's own operators come from `owned_pair_index`, and the
    DIFF comes from `stale_operators` — the same three calls
    `rederive_for_currency` makes. The only thing added here is the SIMULATION of
    the cascade: a planned source projects no pairs at all (§6.1), and a planned
    member is dropped from the member list.
    """
    proj = sdk._get_proj()
    sets = fold_journal(read_journal(proj))
    impacts: list[SetImpact] = []
    operators: set[str] = set()
    mitigations: set[str] = set()
    per_operator: dict[str, tuple[str, ...]] = {}
    for state in sorted(sets.values(), key=lambda s: s.set_id):
        source_ending = state.source in planned_ids
        members_ending = sorted(m or "" for m in state.live
                                if m in planned_ids)
        if not source_ending and not members_ending:
            continue
        if source_ending:
            after: list[str] = []            # §6.1: a non-current source prices nothing
        else:
            # ⛔ The PRICING set, `_current_member_ids()`: it is the only correct
            # input to `desired_pairs` (a draft renders but prices no pairs,
            # §6.3). It is NOT the set the source arm discloses — it drops drafts
            # and would under-report what still renders.
            after = [m for m in _current_member_ids(sdk, proj, state)
                     if m not in planned_ids]
        if source_ending:
            # ⛔ The disclosed count is the POST-CASCADE render set, taken from the
            # read's OWN browse split (`_member_buckets`, §6.1/§9: fold-live AND
            # current, so a DRAFT counts — it renders, it just prices no pairs —
            # while an ended member does not). Two things this must get right:
            #
            # * a membership edge is NOT retired by a source ending (§6.1 — no
            #   `memberRetired` row, the members stay live), and
            # * a member that this SAME call ends as a part below (`hasPart` over
            #   the product's own features — the canonical cascade), or the root
            #   itself because the caller asked for it, stops rendering as a
            #   member, so it must not be counted as staying.
            #
            # ⛔ The split is TAKEN from `_member_buckets`, never re-implemented:
            # a second copy of the browse arithmetic drifts the moment the read
            # gains a bucket, and an under-reported count is exactly that drift.
            rendered, _hidden = _member_buckets(sdk, proj, state)
            disclosed = tuple(m for m in rendered if m not in planned_ids)
            ending = tuple(m for m in rendered if m in planned_ids)
        else:
            disclosed, ending = tuple(members_ending), tuple(members_ending)
        stale = stale_operators(desired_pairs(state, after),
                                owned_pair_index(proj, state))
        if stale:
            mitigations |= _mitigations_of(proj, stale)
            per_operator.update(_mitigations_by_operator(proj, stale))
            operators.update(stale)
        impacts.append(SetImpact(
            set_id=state.set_id, source=state.source, word=state.word,
            charge=state.charge,
            arm="source" if source_ending else "member",
            members=disclosed, ending_members=ending,
            operators=tuple(stale)))
    return (tuple(impacts), tuple(sorted(operators)),
            tuple(sorted(mitigations)), tuple(sorted(per_operator.items())))


def _referenced_arguments(sdk, proj, planned_ids: set[str], nodes: dict
                          ) -> tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...]:
    """Points that ARGUE about an ending entity — never ended, only reported.

    Excluded on purpose: the composition and membership carriers (`hasPart`,
    `hasMember` — those Points are parts/candidates, and the tree already says
    what happens to them) and `mitigated_by` (a mitigation argues about an
    operator, not about the entity). Operator nodes are not arguments.
    """
    if not planned_ids:
        return ()
    rows = proj.g.query(
        "MATCH (p:Point)-[r]-(n) WHERE n.id IN $ids "
        "AND coalesce(p.is_operator, false) = false AND p.id <> n.id "
        "AND type(r) <> 'hasMember' AND type(r) <> 'hasPart' "
        "AND type(r) <> 'mitigated_by' "
        "RETURN DISTINCT p.id, n.id",
        params={"ids": sorted(planned_ids)},
    ).result_set
    by_node: dict[str, list[str]] = {n: [] for n in planned_ids}
    for point_id, node_id in rows or []:
        if point_id and node_id:
            by_node.setdefault(str(node_id), []).append(str(point_id))
    load = [p for points in by_node.values() for p in points if p not in nodes]
    if load:
        nodes.update(read_nodes(proj, load, sdk=sdk))
    out = []
    for node_id, points in sorted(by_node.items()):
        if not points:
            continue
        out.append((node_id, _rendered(nodes.get(node_id), node_id),
                    tuple((point_id,
                           (nodes.get(point_id).display
                            if nodes.get(point_id) is not None else point_id))
                          for point_id in sorted(points))))
    return tuple(out)


# ── the plan's identity: what the token is bound to ────────────────────────

def _digest(root: str, word: str, rows: tuple[CascadeRow, ...],
            impacts: tuple[SetImpact, ...],
            mitigations: tuple[str, ...]) -> str:
    """A stable fingerprint of the EXACT plan, token-bound at the preview.

    The predicted operator ids are part of it, not only the node set: a graph that
    gains a coupling between the two calls would otherwise be confirmed against a
    preview that never counted it, and the confirmed call would delete a coupling
    the human never saw.

    ⛔ The distinct MITIGATIONS are part of it for the same reason, and they are
    the unrecoverable half: a mitigation attached to an operator the cascade
    deletes dies with it, so a mitigation added between the two calls would be
    destroyed by a call whose preview promised the human the loss was zero. The
    node set and the coupling ids cannot see that change — the operator ids are
    unchanged — so without this the token binds to a plan that is not the loss
    the human confirmed (#15195's obligation).
    """
    payload = {
        "root": root,
        "word": word,
        "rows": [[row.id, row.word, row.successor or ""] for row in rows],
        "sets": [[impact.set_id, impact.arm, list(impact.operators)]
                 for impact in impacts],
        "mitigations": list(mitigations),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ── rendering ───────────────────────────────────────────────────────────────

def _word_banner(word: str) -> str:
    return "WOULD SUPERSEDE" if word == "superseded" else "WOULD DEPRECATE"


def _render(plan: CascadePlan, token: str | None) -> list[str]:
    """The three-part tree the issue pins: would / would-not / arguments."""
    lines: list[str] = []
    if plan.empty:
        # ⛔ State only what is KNOWN. "no live part below it is left to prune" is
        # false the moment a part is merely SPARED (held up by another live whole,
        # an argument, or the depth bound), and the same reply prints that row a
        # few lines down — a headline the body contradicts.
        lines.append(f"nothing to cascade — {plan.root_rendered} is already ended")
        if plan.spared:
            cut = (" (the walk stopped at the depth bound)"
                   if plan.bounded else "")
            lines.append(
                f"{len(plan.spared)} "
                f"{_plural(len(plan.spared), 'entity', 'entities')} "
                f"below it {_plural(len(plan.spared), 'is', 'are')} NOT ended "
                f"by this call{cut} — see below")
    else:
        label = "superseding" if plan.root_word == "superseded" else "deprecating"
        if any(row.id == plan.root for row in plan.rows):
            lines.append(
                f"{label} {plan.root_rendered} — {len(plan.rows)} "
                f"{_plural(len(plan.rows), 'entity', 'entities')}, "
                f"{len(plan.operators)} {_plural(len(plan.operators), 'coupling')}, "
                f"{len(plan.mitigations)} {_plural(len(plan.mitigations), 'mitigation')}")
        else:
            # ⛔ The HEAL path: `apply` does not re-write an already-ended root, so
            # the root is not in `rows` and nothing this call does touches it.
            # Heading the receipt "deprecating <root>" there names a write that
            # will not happen — the one thing a two-call confirmation cannot
            # afford, because the receipt IS the contract the human confirms.
            lines.append(
                f"{plan.root_rendered} is already ended — {label} the "
                f"{len(plan.rows)} {_plural(len(plan.rows), 'entity', 'entities')} "
                f"below it: {len(plan.operators)} "
                f"{_plural(len(plan.operators), 'coupling')}, "
                f"{len(plan.mitigations)} "
                f"{_plural(len(plan.mitigations), 'mitigation')}")
        lines.append("")
        lines.append(_word_banner(plan.root_word))
        for row in plan.rows:
            reason = row.reason
            if row.word != plan.root_word:
                reason = f"{row.word} — {reason}"
            lines.append(f"{'  ' * (row.depth + 1)}{row.kind}:{row.display}"
                         f"  ({reason})")

    if plan.spared:
        lines.append("")
        lines.append("WOULD NOT DEPRECATE")
        for _part, rendered, reason in plan.spared:
            lines.append(f"  {rendered}  ({reason})")

    if plan.impacts:
        lines.append("")
        lines.append("CHOICE SETS — the pair couplings this cascade removes")
        for impact in plan.impacts:
            clauses = [f"{impact.set_id} · {impact.word} ({impact.charge})"]
            if impact.arm == "source":
                # ⛔ §6.1's own distinction, in TWO numbers when they differ. A
                # source ending retires NO membership edge: no `memberRetired` row
                # is written, the members stay live, and the set still renders —
                # so neither "close" nor "read as ended" is true. BUT a member
                # that THIS call ends (a part of a `hasPart` set — the canonical
                # cascade — or the root itself, which ends because the caller
                # asked) stops rendering as a member, so the surviving count is the
                # render set MINUS the membership this cascade ends, and the line
                # says both numbers. This is the one line a human reads before
                # confirming: counting an ended member as "still renders"
                # over-states what survives exactly as badly as calling a
                # surviving membership "closed".
                #
                # ⛔ "with this call", NOT "as a part below this call": the ending
                # member can be the ROOT (`_choice_set_write(word=…, source=<root's
                # own part>, members=[root, …])` — measured), whose own row says
                # `you asked`, not "part below". The count is the same; the relation
                # would be invented, and an invented relation in the confirming line
                # is the same defect as the count this block exists to fix.
                n = len(impact.members)
                ending = len(impact.ending_members)
                _prefix = ("source ending — the whole set stops pricing; it "
                           "retires no membership (§6.1)")
                if ending and n:
                    clauses.append(
                        f"{_prefix}; {n} {_plural(n, 'membership')} still "
                        f"{_plural(n, 'renders', 'render')}, and {ending} more "
                        f"{_plural(ending, 'ends', 'end')} with this call")
                elif ending:
                    clauses.append(
                        f"{_prefix}; its {ending} {_plural(ending, 'membership')} "
                        f"{_plural(ending, 'ends', 'end')} with this call, "
                        "so none still renders")
                elif n:
                    clauses.append(
                        "source ending — the whole set stops pricing "
                        f"(its {n} {_plural(n, 'membership')} "
                        f"{_plural(n, 'is', 'are')} not retired — §6.1: a "
                        "non-current source still renders them)")
                else:
                    # ⛔ NOTHING renders — every member is already ended, or the
                    # memberships were retired before this call. Claiming they
                    # "are not retired / still render" would be vacuous in the
                    # first state and false in the second, so the sentence claims
                    # only what THIS call does: it retires no membership edge.
                    clauses.append(
                        f"{_prefix}; no membership renders (every member is "
                        "already non-current or retired)")
            else:
                clauses.append(f"member ending — {', '.join(impact.members)}")
            clauses.append(
                f"{len(impact.operators)} "
                f"{_plural(len(impact.operators), 'coupling')} removed")
            lines.append("  " + " · ".join(clauses))
        lines.append(
            f"  {len(plan.impacts)} "
            f"{_plural(len(plan.impacts), 'set')} · "
            f"{len(plan.operators)} {_plural(len(plan.operators), 'coupling')} "
            f"removed · {len(plan.mitigations)} "
            f"{_plural(len(plan.mitigations), 'mitigation')} lost")

    if plan.arguments:
        lines.append("")
        lines.append("REFERENCED ARGUMENTS — NOT deprecated, review for mootness")
        # ⛔ The argued-about entity comes from THIS row, never from a loop
        # variable left over by the spared block above: naming the last spared
        # entity is wrong, and an empty spared list made it an
        # `UnboundLocalError` — so the block worked only when something happened
        # to be spared, which is exactly when it is least needed.
        for _node_id, argued_about, points in plan.arguments:
            count = len(points)
            lines.append(f"  {count} "
                         f"{'Point argues' if count == 1 else 'Points argue'}"
                         f" about {argued_about}")
            for point_id, text in points[:ARGUMENT_LIST_LIMIT]:
                lines.append(f"  {point_id} \"{text}\"")
            if count > ARGUMENT_LIST_LIMIT:
                lines.append(f"  … and {count - ARGUMENT_LIST_LIMIT} more")

    lines.append("")
    if token is None:
        lines.append("Nothing has changed yet.")
    else:
        lines.append("Nothing has changed yet — call again with "
                     "`confirmation=<the token in `confirmation`>` to perform "
                     "exactly this set.")
    return lines


# ── the two doors ──────────────────────────────────────────────────────────

def preview_cascade(sdk, entity: str, *, word: str | None = None,
                    max_depth: int = DEFAULT_MAX_DEPTH,
                    successor: str | None = None,
                    successors: dict[str, str] | None = None) -> dict:
    """The PREVIEW: writes nothing, returns the exact set plus a token."""
    plan = _build_plan(sdk, entity, word=word, max_depth=max_depth,
                       successor=successor, successors=successors)
    token = deletion.issue(plan.digest, kind=TOKEN_KIND)
    lines = _render(plan, token)
    return {
        "ok": True,
        "preview": True,
        "changed": False,
        "confirmation": token,
        "expires_in": deletion.DEFAULT_TTL_SECONDS,
        "word": plan.root_word,
        "root": plan.root,
        "would_end": [row.as_dict() for row in plan.rows],
        "would_not": [{"id": part, "entity": rendered, "reason": reason}
                      for part, rendered, reason in plan.spared],
        "sets": [{"set_id": impact.set_id, "source": impact.source,
                  "word": impact.word, "charge": impact.charge,
                  "arm": impact.arm, "members": list(impact.members),
                  "ending_members": list(impact.ending_members),
                  "couplings": len(impact.operators),
                  "operators": list(impact.operators)}
                 for impact in plan.impacts],
        "arguments": [{"entity": node_id, "rendered": rendered,
                       "points": [{"id": point_id, "text": text}
                                  for point_id, text in points]}
                      for node_id, rendered, points in plan.arguments],
        "couplings_removed": len(plan.operators),
        "mitigations_lost": len(plan.mitigations),
        "bounded": plan.bounded,
        "receipt": "\n".join(lines),
        "lines": lines,
    }


def apply_cascade(sdk, entity: str, *, word: str | None = None,
                  confirmation: str | None = None,
                  max_depth: int = DEFAULT_MAX_DEPTH,
                  successor: str | None = None,
                  successors: dict[str, str] | None = None) -> dict:
    """The CONFIRMED call: performs exactly the previewed set, or refuses."""
    plan = _build_plan(sdk, entity, word=word, max_depth=max_depth,
                       successor=successor, successors=successors)
    _require_confirmation(plan, confirmation)

    proj = sdk._get_proj()
    ended: list[str] = []
    for row in sorted(plan.rows, key=lambda r: (r.depth, r.id)):
        extra = {"supersededBy": row.successor} if row.successor else {}
        try:
            sdk.update_knowledge(row.id, status=row.word, **extra)
        except Exception as exc:  # noqa: BLE001, RUF100 — a door refusal on ONE
            # node is reported as a partial cascade, never swallowed: the caller
            # has to know which entities are already ended and why the rest is not.
            raise CascadeIncomplete(_refusal(
                REFUSAL_CASCADE_INCOMPLETE,
                f"{row.id} was refused by the lifecycle door ({exc}); the "
                f"{len(ended)} entities before it are already ended",
                "end the rest with `update_knowledge(<id>, status=...)` and "
                "re-run the preview — the cascade is idempotent")) from exc
        ended.append(row.id)

    # ⛔ VERIFY the promise: every coupling the preview named must be GONE. A
    # preview whose number does not match what happened is decorative (#15195's
    # verification row), so a survivor is reported, never rounded away.
    still_there = read_nodes(proj, plan.operators, sdk=sdk)
    survivors = [op_id for op_id in plan.operators if op_id in still_there]
    removed = len(plan.operators) - len(survivors)
    gone = {op_id for op_id in plan.operators if op_id not in still_there}
    # ⛔ Count the loss that HAPPENED, never the loss the preview predicted. A
    # mitigation dies with the operator it damps, so an operator that survived
    # took no mitigation with it — and reporting the predicted total beside
    # "N couplings NOT removed" claims a loss the same line says did not happen.
    # The mitigation is the unrecoverable half of the write (#15195), so
    # overstating it is worse than saying nothing about it.
    mitigations_lost = sorted({
        mitigation_id
        for operator_id, mitigation_ids in plan.mitigations_by_operator
        if operator_id in gone
        for mitigation_id in mitigation_ids})

    clauses: list[str] = []
    if ended:
        clauses.append(f"ended {len(ended)}")
        if removed:
            clauses.append(f"{removed} "
                           f"{'coupling' if removed == 1 else 'couplings'} removed")
        if mitigations_lost:
            clauses.append(f"{len(mitigations_lost)} "
                           f"{'mitigation' if len(mitigations_lost) == 1 else 'mitigations'} lost")
        if survivors:
            clauses.append(f"{len(survivors)} couplings NOT removed")
        # ⛔ The same defect as the preview's header, in the receipt the confirmed
        # call returns: on the heal path the root is not in `rows` and this call
        # did not touch it, so naming it as the thing deprecated claims a write
        # that did not happen.
        if any(row.id == plan.root for row in plan.rows):
            clauses.append(("superseding" if plan.root_word == "superseded"
                            else "deprecating") + f" {plan.root_rendered}")
        else:
            clauses.append(
                f"below {plan.root_rendered}, which was already ended")
    else:
        clauses.append(f"nothing to cascade · {plan.root_rendered}")
    receipt = " · ".join(clauses)
    if survivors:
        _logger.warning(
            "deprecation cascade: %s left %d predicted coupling(s) alive: %s",
            plan.root, len(survivors), survivors)
    return {
        "ok": True,
        "preview": False,
        "changed": bool(ended),
        "root": plan.root,
        "word": plan.root_word,
        "applied": [row.as_dict() for row in plan.rows],
        "couplings_removed": removed,
        "couplings_survived": survivors,
        "mitigations_lost": len(mitigations_lost),
        "receipt": receipt,
    }


def _require_confirmation(plan: CascadePlan, confirmation: str | None) -> None:
    """The token must match THIS graph's plan — a changed graph is refused."""
    if not confirmation:
        raise CascadeRefused(_refusal(
            REFUSAL_CONFIRMATION_REQUIRED,
            f"this call would end {len(plan.rows)} entities and remove "
            f"{len(plan.operators)} couplings, and it carries no token",
            "call once without `confirmation` to see the exact set and the "
            "token, then call again with `confirmation=<that token>`"))
    try:
        deletion.verify(confirmation, target=plan.digest)
    except deletion.ConfirmationExpired:
        raise CascadeRefused(_refusal(
            REFUSAL_CONFIRMATION_STALE,
            "the confirmation has expired",
            "run the preview again and confirm the token it returns")) from None
    except deletion.ConfirmationInvalid:
        raise CascadeRefused(_refusal(
            REFUSAL_CONFIRMATION_STALE,
            "the plan this token confirms is not the plan this graph would end "
            "now — the graph changed since the preview (a membership, a part, a "
            "status or a coupling moved), or the token is for another item",
            "run the preview again and confirm the token it returns; nothing "
            "was written by this call")) from None
