"""Route-then-refuse resolution for Object/Subject identity reads (#3633).

An ``Object``/``Subject`` identity coordinate reaches a read site in one of two
shapes:

* an **id** — opaque and stable, so it names exactly one node; or
* a **name** — a mutable *natural key* that, after #3590's D2, **two or more
  live entities may hold at the same time** (same-name coexistence is legal and
  is produced by explicit-id writers).

A read that resolves a name as if it were an id therefore has a choice the
caller never expressed: *which* of the live carriers did it mean? The historic
answers were both wrong — ``MATCH`` returning several rows and unioning their
result sets **folds two identities into one value**, and a bare ``LIMIT 1``
**silently picks** one carrier (``result_set[0]`` is backend-order-dependent).

This module is the ONE place that answers that question. It applies the
governing decision record's disposition, *route then refuse*
(``docs/epics/2026-09-10-2835-capability-registry/identity-decision.md`` —
R1 (an id is minted once, never derived), R2 (the name is a mutable natural
key, held in an index) and R8 (the projection never guesses)):

1. **route** — resolve the coordinate to **exactly one id**. An exact id match
   wins outright (an id is an unambiguous identity; a name that happens to equal
   another node's id loses). Otherwise the name is resolved over **live**
   holders only.
2. **refuse** — when a name is held by two or more live entities, do not guess
   and do not union: record a **structured** non-folded entry (see
   :func:`record_non_folded` / :func:`non_folded_entries`) and raise
   :class:`AmbiguousEntityName`. A name held only by TERMINAL carriers (D2's
   ``single_terminal_holder_reference``) is likewise refused — never resolved
   to a terminal id — and recorded (shape ``no-live-holder``) rather than
   silently returning ``None``, so "the holder is terminal" stays
   distinguishable from "no such name". A refusal is a record, never a silently
   passing warning: the decision record R8 requires the refused-event set to be
   asserted on, and the log line is operator visibility *alongside* the entry,
   not the entry itself.

The "live" predicate is ``live._terminal_excluded`` — the same vocabulary every
other read surface uses — so a terminal (superseded/deprecated/archived/
retracted/outdated) holder never resolves a name.

SCOPE BOUNDARY: the plan's Slice 0 owns the *durable* per-projection
non-folded journal (``_record_non_fold`` in ``projection``) and the R9
replay-time assertion over it; that slice is NOT on ``main``. Until it lands,
:func:`non_folded_entries` is a process-level assertable record, and a refusal
that raises is also carried structurally on
:class:`AmbiguousEntityName` / :class:`UnaddressableEntityName`.

Do NOT re-implement this resolution at a call site. A hand-rolled
``id = $x OR name = $x`` disjunction is exactly the defect this module replaces,
and a hand-rolled ``LIMIT 1`` is the silent-pick variant of it.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import NamedTuple

from tortoise.entity_resolver import (
    _is_stale_canonical_name,
    _pre_17487_fold,
    _stored_or_name_fold,
    normalize_entity_name,
)
from tortoise.live import _terminal_excluded

logger = logging.getLogger(__name__)

#: The only labels whose ``name`` is a legal *natural key*. Anything else is
#: refused loudly rather than interpolated into a query (parity with
#: ``resolve_structural_target``'s runtime label defense).
_IDENTITY_LABELS = ("Object", "Subject")

#: The properties a name coordinate may be matched against. ``name`` is the
#: canonical natural key; ``canonical_name`` is the SECOND spelling an Object
#: may be addressed by (``mining``'s reification writes it, ``belief_timeline``
#: reads it). Both are mutable strings — neither is an identity, so both are
#: resolved by the SAME holder-count discipline. A property outside this set is
#: refused (it is interpolated into the statement).
_NAME_PROPERTIES = ("name", "canonical_name")

#: The labels an id-typed edge endpoint is resolved over by the write path
#: (``projection.__init__``'s ``_RESOLVE_BRANCHES``). A resolved id's
#: uniqueness is checked in the CALLER's space: ``create_edge`` resolves by
#: id|eventId|url for BOTH the source and the target (since #15702 slice 2 a
#: `:Source`'s id is opaque, so a target named by its url needs the url branch
#: too), dedupes by the node's own identity property, and MERGEs one edge per
#: resolved endpoint — so
#: an id two endpoints would resolve to silently wires the edge to BOTH, or
#: re-targets it. ``Event`` keys on ``id`` (#15734: ``eventId`` is the mirrored
#: read alias, and the CALLER may still hand one in — it resolves through the
#: same value); a ``Source`` may also key on ``url`` (source side only).
_ID_ENDPOINT_BRANCHES = (("Point", "id"), ("Subject", "id"),
                         ("Object", "id"), ("Source", "id"),
                         ("Event", "id"), ("Event", "eventId"))
_URL_ENDPOINT_BRANCHES = (("Source", "url"),)

#: ``addressing`` modes: which side of an edge the caller is resolving. Since
#: ``#15702`` slice 2 BOTH sides' OR-sets include ``Source.url`` — a `:Source`'s
#: `id` is opaque now, so a target named by its url (`create_edge(target_id=…)`,
#: `create_about_edge`, the `aboutDocument` contract) would otherwise resolve
#: nothing. The mode is kept because the two sides are still separate questions
#: to a caller, and a future OR-set change may move one without the other.
ADDRESSING_SOURCE = "source"
ADDRESSING_TARGET = "target"


class AmbiguousEntityName(ValueError):
    """A name resolves to two or more live carriers — refuse, never guess.

    Carries structured fields so an MCP/HTTP boundary can map it to a 409
    without string-matching the message (the plan's "Open for the implementer"
    shape: ``label``, ``name``, ``candidate_ids``).
    """

    def __init__(self, label: str, name: str, candidate_ids):
        self.label = label
        self.name = name
        self.candidate_ids = tuple(str(c) for c in candidate_ids)
        super().__init__(
            f"{label} {name!r} resolves to {len(self.candidate_ids)} live "
            f"carriers {list(self.candidate_ids)} — refusing to guess "
            f"(route-then-refuse, #3633)")


def _require_identity_label(label: str) -> None:
    if label not in _IDENTITY_LABELS:
        raise RuntimeError(
            f"entity identity: unsafe label {label!r} "
            f"({'/'.join(_IDENTITY_LABELS)} only)")


class NonFoldedEntry(NamedTuple):
    """One structured refusal: the coordinate and the carriers NOT folded.

    This is the record — not the log line. The durable, per-projection
    refused-event set and the R9 invariant that asserts on it live in the
    #3590 plan's Slice 0 (``_record_non_fold`` in ``projection/__init__``),
    which is NOT on ``main``; until it lands, this process-level set is the
    assertable record (see :func:`non_folded_entries`).
    """

    label: str
    name: str
    candidate_ids: tuple
    shape: str  # "ambiguous-name" | "unaddressable-name" | "duplicate-id"
    #            | "endpoint-collision" | "no-live-holder"
    # ⛔ `"unaddressable-name"` has TWO causes in `commit_ops`, and a consumer that
    # reads the shape must not assume the first:
    #  (a) the GONE-SURVIVOR arms — every holder is a carrier of ONE merged entity
    #      whose survivor is deleted (`_ref_is_one_gone_entity` and the `if not
    #      by_name` twins, four of the five sites); `candidate_ids` there holds only
    #      REAL ids and never the `<id-less>` placeholder — but the GUARANTEE IS
    #      PER-ARM, from two different mechanisms, so do not restate it as "falsy ids
    #      are filtered out" (review round 27; that is true of two of the four): the
    #      two `_ref_is_one_gone_entity` sites pass an UNFILTERED comprehension and
    #      are protected by that predicate's own per-row id test, which returns False
    #      for any row whose id is falsy or not in `widened`; the two `if not by_name`
    #      twins are protected by their `if r[1]` filter. An empty tuple is therefore
    #      a legal answer on the twins and is NOT a claim about which cause fired.
    #      ⛔ Those four answer by ENTITY COUNT
    #      (review round 25): two DISTINCT entities holding the ref keep
    #      `"ambiguous-name"`, because telling a consumer to fix ONE dangling
    #      pointer where the graph holds two is the same false repair this note
    #      exists to prevent. So "ONE merged entity" is a PRECONDITION of the
    #      shape on all four, not a description of whatever reaches them.
    #  (b) the ID-LESS arms — a single resolved holder that carries no id, so the
    #      journaled fold cannot address it (`commit_ops` id-less Object arm;
    #      `_record_unaddressable` here, which records `["<id-less>"]`).
    # They differ in cause, not in shape: in both the name cannot be addressed
    # one-of-them, so neither may be silently picked. ⛔ The placeholder HAPPENS to
    # separate them today, but that is incidental, not a contract — take the cause
    # from the call site, never from these fields.


_non_folded: list[NonFoldedEntry] = []
_non_folded_lock = threading.Lock()


def record_non_folded(label: str, name: str, candidate_ids, *,
                      shape: str = "ambiguous-name") -> NonFoldedEntry:
    """Record a refused coordinate as a structured, assertable entry.

    The ENTRY is the record; the log line is operator visibility alongside it.
    (The decision record R8 is explicit that "a refused fold is an assertion
    failure, not a log line" — the durable assertion is Slice 0's, see
    :class:`NonFoldedEntry`. Do not describe the log line as the record.)

    A refusal site that must keep running (a candidate resolver, a batch probe
    that skips one ref) calls this before dropping the ref; a site that must
    fail loud calls :func:`_refuse`, which records and then raises.
    """
    entry = NonFoldedEntry(str(label), str(name),
                           tuple(sorted(str(c) for c in candidate_ids)), shape)
    with _non_folded_lock:
        _non_folded.append(entry)
    logger.warning(
        "entity-identity: refusing a name-keyed read — %s %r resolves to %d "
        "carriers %s (shape=%s); recorded a non-folded entry and refused to "
        "guess (#3633 route-then-refuse)",
        label, name, len(entry.candidate_ids), list(entry.candidate_ids),
        shape)
    return entry


def non_folded_entries() -> tuple[NonFoldedEntry, ...]:
    """Every non-folded entry recorded this process (assertable).

    INTERIM: the plan's Slice 0 makes this per-projection and drives the R9
    invariant; until it lands the harness asserts on this process-level tuple.
    """
    with _non_folded_lock:
        return tuple(_non_folded)


def clear_non_folded_entries() -> None:
    """Drop the recorded entries (test isolation; no production caller)."""
    with _non_folded_lock:
        _non_folded.clear()


def _refuse(label: str, name: str, candidate_ids, *,
            shape: str = "ambiguous-name") -> None:
    """Record the non-folded entry, then refuse.

    Recording before raising keeps the evidence even when a caller catches the
    exception.
    """
    record_non_folded(label, name, candidate_ids, shape=shape)
    raise AmbiguousEntityName(label, name, candidate_ids)


def live_name_holder_ids(g, label: str, name: str, *,
                         case_insensitive: bool = False,
                         name_props: tuple = ("name",),
                         also: tuple = (),
                         alias_of: tuple = (),
                         canonical_also: tuple = (),
                         live_only: bool = True) -> list:
    """Every LIVE holder of ``name`` for ``label``, by ``n.id`` (raw).

    ``live_only=False`` drops the currency predicate from the NAME arm, for a
    caller that addresses a record **regardless of its state** — the position
    axis's own read/write (:mod:`tortoise.pipeline`) must be able to name a
    CLOSED object, or the terminal guard and the explicit reopen become
    unreachable by name. That is design §6's by-name arm ("asking by name is
    itself the request"), not a currency decision, and it is the ONLY shape
    that needs it: `resolve_entity_id`'s exact-ID arm already returns a
    terminal carrier's id.

    The list is **row-per-holder**, so an id-less legacy/hosted-stub holder
    (``MERGE (o:Object {name:$name})`` mints those) contributes an entry whose
    value is ``None``. Refusal MUST count holders, not truthy ids: a name held
    by one id-carrying and one id-less live entity is still TWO live holders
    and must refuse — filtering the ``None`` out would silently pick one.

    ``case_insensitive`` opts into ``toLower`` name matching, needed by read
    surfaces that historically matched names case-insensitively (e.g.
    ``provenance``). It is OFF by default so identity resolution stays an
    exact-key match everywhere else.

    Zero rows is a legal "no live holder"; the caller decides refusal. This is
    the primitive a refusal site uses when it needs the raw holder set (e.g. a
    batch probe that must keep ``id``/``name`` matching apart).
    """
    return _name_holder_ids(g, label, name,
                            case_insensitive=case_insensitive,
                            live_only=live_only,
                            name_props=name_props, also=also,
                            alias_of=alias_of, canonical_also=canonical_also)


def _adopt_idless_holder(g, label: str, names: str | tuple[str, ...],
                         node_id: str, *,
                         name_props: tuple = ("name",),
                         legacy: str | None = None) -> bool:
    """Stamp a freshly minted ``node_id`` onto the single id-less LIVE holder.

    #3590 review F2: ``MERGE (o:Object {name:$name})`` (a legacy / raw /
    foreign writer's construction) mints a row with NO id. A create that merely
    minted a fresh id BESIDE such a row left TWO live carriers of one name —
    after which :func:`resolve_or_mint` refuses the name
    (:class:`AmbiguousEntityName`) and there is no by-name repair path at all:
    the name is create-poisoned, permanently and with nothing recording how it
    got that way.

    ADOPTING keeps ONE carrier: the row that already holds the name becomes
    addressable, the caller's write (which MERGEs on ``id``) folds onto it
    instead of opening a second node, and the name stays create-able. The id is
    MINTED here — never derived from the name (#3590 R1/R2), and not a reuse of
    any other entity's id (R5).

    MUST run with the ``(label, name)`` create lock held — every caller of
    :func:`resolve_or_mint` holds it (:func:`entity_create_lock`, reentrant for
    the resolve), and the write has to land before the lock is released or a
    concurrent create re-mints the very second carrier this prevents.
    """
    _require_identity_label(label)
    # #12047 review F4: match on the SAME spelling that resolved. A folded
    # lookup that found an id-less holder via `canonical_name` used to hand
    # `_adopt_idless_holder` the folded VALUE but let it match `name` — so it
    # adopted nothing and the create minted a twin beside the legacy row.
    if isinstance(names, str):
        names = (names,)
    # ⛔ The holder may have been found through EITHER spelling (the raw surface
    # form or its fold) on EITHER property — the union `_live_holders_same_entity`
    # counts. Matching only one of those pairs is the F4 defect again, one rung
    # out (#12047 review N1): a legacy row named "Legacy" found by the raw arm was
    # matched with the FOLDED value and nothing was adopted.
    spellings = [s for s in dict.fromkeys(names) if s]
    if not spellings:
        return False
    arms = " OR ".join(f"n.{prop} IN $names" for prop in name_props)
    # #12047 round-4 finding 2: the adopted row also GAINS the folded key, in the
    # same `SET`. Without it an adopted legacy row stays invisible to the folded
    # rung and the next variant spelling mints the twin the adoption just avoided
    # (an id-less row is `n.id IS NULL`, so nothing had ever written the key).
    folded = normalize_entity_name(names[0] if isinstance(names, tuple) else names)
    # #17487: the legacy spelling widens the CANDIDATE query only. The row that
    # gets adopted must legitimately hold the requested name (`_row_holds_name`),
    # or a stale canonical (`C++` stored as `c`) would adopt an unrelated row
    # (`C`) and stamp it with the same id. Two distinct id-less rows sharing that
    # stale canonical key (`C++` and `C#` both stored as `c`) must never receive
    # ONE id (duplicate-id corruption) — require exactly one and address it by
    # its own internal id.
    candidate_rows = g.query(
        f"MATCH (n:{label}) "
        f"WHERE ({arms}) "
        f"AND {_terminal_excluded('n.status')} "
        "AND n.id IS NULL "
        "RETURN ID(n), n.name, n.canonical_name, n.aliases",
        params={"names": spellings}).result_set
    requested = tuple(dict.fromkeys(s for s in spellings if s != legacy))
    keep: list = []
    for row in candidate_rows or ():
        if not row:
            continue
        if _row_holds_name(
                row[1] if len(row) > 1 else None,
                row[2] if len(row) > 2 else None,
                row[3] if len(row) > 3 else None,
                spellings=list(requested),
                alias_spellings=[],
                folded=folded,
                case_insensitive=False):
            keep.append(row[0])
    if len(keep) != 1:
        return False
    canonical_set = (
        "    n.canonical_name = CASE WHEN n.canonical_name IS NULL "
        "OR n.canonical_name = $legacy THEN $cn ELSE n.canonical_name END"
        if legacy else
        "    n.canonical_name = coalesce(n.canonical_name, $cn)"
    )
    params = {"iid": keep[0], "id": node_id, "cn": folded}
    if legacy:
        params["legacy"] = legacy
    g.query(
        f"MATCH (n:{label}) WHERE ID(n) = $iid AND n.id IS NULL "
        "SET n.id = $id, "
        f"{canonical_set}",
        params=params)
    return True


#: One lock per ``(label, name)`` for the CREATE-side resolve-or-mint
#: (:func:`resolve_or_mint`) **and the write it authorises**. The resolve is
#: check-then-act and D2 legalises same-name coexistence, so no unique index can
#: close the race — the lock closes it WITHIN A PROCESS. The registry is
#: module-level (mirroring ``sdk._source_merge_locks``), so two processes can
#: still each see zero live holders and each mint; that residual is named in the
#: issue and is bounded by the pre-beta premise (no production Object/Subject
#: graph).
#:
#: ⛔ Every door that can make a name held takes it, not just the create: a door
#: that writes a holder is a door the create's resolve must not pass, or the two
#: interleave and leave two LIVE carriers of one name (create-poisoning it, with
#: a NON-exempt ``ambiguous-entity-name`` fold record, so ``rebuild_all`` stops).
#: The doors are ``sdk.create_entity``, ``sdk._update_entity``'s rename
#: (``_refuse_ambiguous_rename`` + its write) and
#: ``projection.edges._mint_subject_stub`` — the last name-keyed WRITE in the
#: tree, whose two orderings against a create both converge once locked (#9876
#: review).
#:
#: ⛔ It is an ``RLock`` because the critical section is **resolve AND write**, not
#: the resolve alone (#3590 review, finding 1): ``sdk.create_entity`` holds
#: :func:`entity_create_lock` across ``resolve_or_mint`` and the ``MERGE`` that
#: makes the holder visible, so a second thread cannot pass the empty-holder
#: check while the first is still between its resolve and its write. A plain
#: ``Lock`` would deadlock there, because the resolve re-enters for the same key.
#:
#: ⚠️ DECLARED RESIDUAL (same family as ``sdk._source_merge_locks``): the
#: registry gains one lock per distinct ``(label, name)`` and nothing prunes it,
#: so a long-lived hosted process keeps every entity name it has ever created.
#: Pruning is deliberately NOT done here: removing an entry another thread has
#: already fetched but not yet acquired would let a third thread mint a SECOND
#: lock for the same key, which reopens the very race this closes. Bounded
#: memory here is a name-key-lifecycle question, not a lock-plumbing one.
_holder_locks: dict[tuple, threading.RLock] = {}
_holder_locks_guard = threading.Lock()


def _holder_lock(label: str, name: str) -> threading.RLock:
    # #12047: the lock key is the FOLDED name, not the raw spelling. Two spellings
    # of one entity ("the owner" / "owner") resolve to the same holder, so they
    # must serialise on the SAME lock — a raw-name key would let the two spellings
    # pass the empty-holder check concurrently and each mint a carrier, reopening
    # the very race the lock exists to close (#3590 review finding 1).
    folded = normalize_entity_name(name)
    with _holder_locks_guard:
        lock = _holder_locks.get((label, folded))
        if lock is None:
            lock = _holder_locks[(label, folded)] = threading.RLock()
        return lock


@contextlib.contextmanager
def entity_create_lock(label: str, name: str):
    """Hold the ``(label, name)`` create lock across resolve **and** write.

    #3590 review (finding 1): :func:`resolve_or_mint` alone closes nothing — it
    returns a minted id and then RELEASES the lock, so two threads both see zero
    live holders, both mint, and both write a node of their own. The holder
    becomes visible only at the caller's ``MERGE``, so the guard has to span
    that write. ``RLock`` makes the nesting legal for the resolve inside it.

    Reentrant for the same thread, so a writer that calls :func:`resolve_or_mint`
    inside the block (or a helper that re-enters) behaves exactly as before.
    """
    with _holder_lock(label, name):
        yield


def _collapse_resolved_holders(g, label: str, holder_ids, *,
                               drop_retired_survivors: bool = True) -> list:
    """Collapse MERGED-AWAY carriers onto their survivor — one definition.

    #12047 round-4 finding 1, extracted by review F2. ``apply_entity_merge`` is
    NON-DESTRUCTIVE: it leaves both nodes live and stamps the candidate with
    ``resolved_from`` plus the survivor's folded key, so a raw holder read
    counts two carriers for one name. Counting those rows made the verb that
    REPAIRS a name the verb that POISONS it — after ``approve_merge`` every
    later create of that name raised ``AmbiguousEntityName``.

    ⛔ ONE implementation, because the create path and the read path must not
    disagree about who holds a name (review F2): ``_live_holders_same_entity``
    had this collapse and ``resolve_entity_id`` did not, so after a merge the
    create verb accepted the name while every by-name read (and the
    ``roleHolder`` resolution this PR adds) refused it as ambiguous.

    Each carrier maps to its survivor and counts once; an id-less legacy row
    carries no ``resolved_from`` evidence and stays a holder in its own right,
    per-row (F-B's node-exactness).

    ``drop_retired_survivors`` (#12244) — whether the LIVE filter below runs.
    It exists for the WRITE path: a create must not MERGE onto a retired
    incarnation (round 9). The three ``aboutObject`` attachment sites that pass
    ``False`` are STATUS-BLIND by their own recorded disposition
    (``near_dup_merge.apply_merge_union``: "a terminal-only holder IS linked"),
    so they take the hop without the filter — via
    :func:`attachment_target_ids`, which is the only sanctioned caller.
    ⛔ This is PER CALLER, not per "attachment site" (#13724 review P2): the Event
    exact arm (``hosted_api``'s ``_exact_rows`` anchor) is ALSO an attachment
    site and keeps the default ``True`` on purpose — its own DECLARED DIVERGENCE
    note states it is live-only because the resolver it narrows is. Reading this
    paragraph as "attachment ⇒ ``False``" and "correcting" that arm would attach
    a terminal-only survivor the folded arm deliberately refuses.
    ⛔ The filter is ALL-OR-NOTHING for the call and not per entity: it
    drops every collapsed id that is not live once ANY holder hopped, so a
    status-blind caller that used it would silently lose an unrelated terminal
    holder it is supposed to link. That is why the flag exists rather than the
    callers re-deriving the hop.

    ⛔ ``False`` also resolves a DANGLING pointer back to its holder (#12244
    review, P1). ``follow_resolved_from`` returns the hop's target id without
    proving the target still exists (``entity_resolver.follow_resolved_from`` —
    its next read finds no row and it returns ``current``), and the target can
    legitimately be gone: a deleted survivor (``sdk.delete_entity`` does not
    sweep its dependents' ``resolved_from``), or a CROSS-LABEL pointer
    (``apply_entity_merge`` resolves the survivor through ``_identity_row``,
    which tries ``Object`` then ``Subject``). Handing that id to an id-keyed
    attach writes NOTHING — measured: a merge record naming a merged variant
    reported ``linked=0`` with no edge, no ``unresolved`` entry and no warning,
    where the pre-#12244 code wrote the edge to the still-present carrier. A
    silent zero on a channel documented as "what actually LANDED" is the
    false-PASS shape these sites forbid, so the attachment path falls back to
    the holder that DOES exist. The CREATE path must NOT (a create that MERGEd
    onto a retired incarnation is the round-9 defect), which is why the fallback
    is inside the same ``drop_retired_survivors=False`` arm.
    """
    # ⛔ #12047 review round 9: the hop DROPS a terminal survivor. The holders
    # were live-only BEFORE the hop, but a merged-away carrier stays live while
    # carrying `resolved_from`, so once the SURVIVOR is retired the name
    # resolved onto the buried incarnation — `resolve_entity_id` handed back a
    # `superseded` id (contradicting its own D2 rule a few lines below) and a
    # create MERGEd onto it instead of minting the new incarnation R5 requires.
    # The write path must therefore put a survivor through the same terminal
    # test every other read uses.
    from .entity_resolver import follow_resolved_from
    from .live import _terminal_excluded
    pairs: list = []
    hopped = False
    for holder in holder_ids:
        resolved = follow_resolved_from(g, label, holder) if holder else None
        if resolved and holder and str(resolved) != str(holder):
            hopped = True
        pairs.append((holder, resolved))
    if hopped and not drop_retired_survivors:
        # #12244 review P1: a pointer whose target no node of THIS label holds
        # must not DELETE the attachment — see this function's docstring. Only
        # the attachment path is here; the create path keeps dropping (round 9).
        #
        # ⚠️ RESIDUAL, SURVIVOR side (#13724 review P2): the probe compares the
        # hop's answer against `n.id`, and `follow_resolved_from` answers
        # `str(target)` — so a survivor whose STORED id is a legacy NON-STRING is
        # read as ABSENT here, the pair falls back to the retired CARRIER, and the
        # edge lands on the carrier and not on the survivor (the #12244 shape, for
        # that one row). Narrow precondition (a legacy int-id survivor), and the
        # fix is not local: it needs the id-normalisation decision — whether an id
        # IS a string with `int` a legacy rendering — which this attachment fix
        # deliberately does not make. The mirror case (a non-string HOLDER) is
        # stated at the hosted anchor, which is the only site that can address such
        # a row at all (`hosted_api`'s `_raw_addressable` note).
        ids = [str(res) for _holder, res in pairs if res]
        if ids:
            present = {str(row[0]) for row in g.query(
                f"MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id",
                params={"ids": ids}).result_set}
            pairs = [(holder, res if (res and str(res) in present) else holder)
                     for holder, res in pairs]
    collapsed: list = []
    seen: set = set()
    for _holder, resolved in pairs:
        key = resolved if resolved else f"id-less:{len(collapsed)}"
        if key in seen:
            continue
        seen.add(key)
        collapsed.append(resolved)
    if hopped and drop_retired_survivors:
        ids = [str(c) for c in collapsed if c]
        if ids:
            # Entity labels use the entity vocabulary (no `outdated` flag).
            live_pred = _terminal_excluded(
                "n.status",
                ("superseded", "deprecated", "archived", "retracted"),
                include_outdated_flag=False)
            rows = g.query(
                f"MATCH (n:{label}) WHERE n.id IN $ids AND {live_pred} "
                "RETURN n.id",
                params={"ids": ids}).result_set
            live = {str(r[0]) for r in rows}
            collapsed = [c for c in collapsed
                         if not (c and str(c) not in live)]
    try:
        from .ep_visibility import is_id_visible, resolve_visible_ids
        _collapse_vis = resolve_visible_ids()
    except Exception:
        _collapse_vis = frozenset()
    if _collapse_vis is not None:
        collapsed = [
            c for c in collapsed
            if isinstance(c, str) and is_id_visible(c, _collapse_vis)
        ]
    return collapsed


def attachment_target_ids(g, label: str, holder_ids) -> list[str]:
    """The ENTITY ids an ATTACHMENT site writes its ``aboutObject`` edge to.

    #12244: the three ``aboutObject`` attachment sites
    (``near_dup_merge.apply_merge_union``, ``sdk._extract_session_v2``'s
    ``about_entities`` loop and ``hosted_api``'s Point about-anchor) take their
    holder set from :func:`name_key_space_same_entity` — the writer's SPELLING
    space — and then attached to EVERY row it returned. ``apply_entity_merge`` is
    NON-DESTRUCTIVE, so a merged pair is ONE entity with TWO live rows under one
    folded key: the retired carrier keeps its ``name``/``canonical_name`` and
    gains ``resolved_from``, the survivor records the candidate's folded key in
    ``aliases``. So the spelling space matches BOTH and each site wrote TWO edges
    for one entity — one of them onto the node :func:`resolve_or_mint` would
    never return. Measured (lane graph): after
    ``apply_entity_merge(candidate="the team" -> survivor="Acme Holdings")`` a
    merge record naming ``"team"`` reported ``linked=2`` and the Point carried
    edges to BOTH the survivor and ``obj-carrier``.

    ⛔ WHAT THIS DOES NOT DO — the recorded dispositions survive:

    * it does NOT pick an identity among DISTINCT carriers. Every distinct
      entity the spelling space matched is returned, so the sites keep
      attach-to-every-carrier (the disposition recorded in
      ``tests/test_entity_identity.py::_ALLOWED_KEYED`` and in
      ``apply_merge_union``'s docstring), and the objection that made a resolver
      call wrong there — it would REFUSE where capture writes — still does not
      apply. Only rows that are the SAME entity, joined by the merge's own
      ``resolved_from`` pointer, are deduped.
    * it does NOT speak for id-less stubs. An id-less row carries no
      ``resolved_from`` evidence and no id to attach by, so it stays a holder in
      its own right and the CALLER keeps its own id-less arm over the same space
      (``link_entity`` MERGEs on ``{id:…}``; the hosted anchor's single MERGE
      attaches id-less rows). They are simply not represented in this answer.
    * it does NOT answer for a holder id that is not a STRING. The hop is
      string-keyed — ``follow_resolved_from`` does ``str(node_id)`` at its own
      entry — so a non-string ``id`` can never be followed, and answering it
      with ``str(holder)`` names a DIFFERENT row: the writers match on ``id``,
      so ``"4242"`` addresses any node whose id is literally that string (a
      *twin* the writer's name space never matched), which took an edge main
      never wrote. Measured (review of #13724, then the pin
      ``TestThe12244ANonStringHolderIsNotAnswered`` in
      ``tests/test_entity_identity.py``): the pre-fix answer for ``[4242]`` was
      ``['4242']``. Such a row is left to the caller's own
      arm, on the same footing as an id-less stub: the hosted anchor attaches
      it by its RAW value (``_raw_addressable``), and the two local sites
      attached nothing for it before #12244 either (parity, unchanged).
    * it is STATUS-BLIND, like the sites that use it: a terminal-only holder is
      still linked, which is what ``apply_merge_union`` documents. See
      :func:`_collapse_resolved_holders`'s ``drop_retired_survivors`` — the live
      filter is the CREATE path's, not this one's.

    The survivor is returned even when it is NOT among ``holder_ids``: the
    spelling space reaches a survivor through ``aliases`` only for the fold the
    merge recorded, and the ENTITY is the survivor regardless. Both writers match
    on ``id``, so an id that names no node attaches nothing — never a minted node
    (``link_entity`` returns 0 when an endpoint is absent) — and a pointer whose
    target is GONE falls back to the holder that exists, so a dangling
    ``resolved_from`` cannot turn a landed attachment into a silent zero
    (:func:`_collapse_resolved_holders`).

    ``label`` is validated HERE, in this function's own frame: the helper is
    public and a caller may pass anything, and the module's rule is that every
    label reaching a Cypher label position goes through
    :func:`_require_identity_label` (`entity_resolver` does the same for the same
    reason). Borrowing the hop's validation is not enough once the hop is optional
    (an all-id-less holder set never calls it).

    ⚠️ STATED COST, so a later optimisation is a decision and not a surprise:
    ``_collapse_resolved_holders`` issues ONE read per id-carrying holder (the
    hop), plus one batched read per call when a hop occurred. On the capture path
    that is ``1 + H`` reads per attached name (``H`` = holders in the spelling
    space, normally 1-2). Batching the hop would touch the CREATE path's shared
    hop as well, which is not this lane's change; a future lane that batches it
    must keep the presence evidence (it is what the dangling-pointer fallback
    above is built on).
    """
    _require_identity_label(label)
    # ⛔ NON-STRING holder ids are filtered OUT of the hop rather than answered
    # with ``str(holder)``: the hop stringifies at its own entry
    # (``entity_resolver.follow_resolved_from``), so a non-string id can never
    # be followed — and its string spelling is a DIFFERENT row's id, so an
    # answer built from it attaches to a twin the writer's name space never
    # matched. See this function's docstring. The hosted anchor keeps such a row
    # addressable through ``_raw_addressable`` (its raw value); the two local
    # sites attach nothing for it, which is what they did before #12244.
    addressable = [holder for holder in holder_ids
                   if isinstance(holder, str)]
    try:
        from .ep_visibility import is_id_visible, resolve_visible_ids
        _vis = resolve_visible_ids()
    except Exception:
        _vis = frozenset()
    if _vis is not None:
        addressable = [
            h for h in addressable
            if is_id_visible(str(h), _vis)
        ]
    targets = [str(holder) for holder in _collapse_resolved_holders(
        g, label, addressable, drop_retired_survivors=False) if holder]
    if _vis is not None:
        targets = [t for t in targets if is_id_visible(t, _vis)]
    return targets


def _name_holder_ids_same_entity(g, label: str, name: str, *,
                                 any_status: bool = False) -> list:
    """Every holder of ``name`` including the FOLDED spelling — ids, **NO collapse**.

    #12120 (V-GATE finding 1/2): *"which entity does this name land on"* and
    *"is this name held at all, and is any incarnation live?"* are DIFFERENT
    questions, and the second one must not collapse.``_collapse_resolved_holders``
    re-applies a LIVE filter the moment it follows a ``resolved_from`` hop (the
    round-9 fix that stops a create MERGing onto a retired incarnation), so a
    TERMINAL survivor reached through a merged-away carrier disappears entirely —
    and a caller asking ``any_status`` then reads a held name as UNHELD. That is
    the fail-open side: the fold would record a NON-exempt
    ``unregistered-reference`` for a name the SDK itself created, and
    ``rebuild_all`` would refuse its own journal.

    Collapsing callers want :func:`_live_holders_same_entity` (the answer to the
    first question). This is the un-collapsed read.
    """
    folded = normalize_entity_name(name)
    _read = all_name_holder_ids if any_status else live_name_holder_ids
    if not folded:
        return _read(g, label, name)
    # ⛔ ONE query over the UNION predicate — never two queries deduped in Python
    # (review F-B). The two-query form could not dedupe an ID-LESS row: the
    # primitive returns ``n.id``, which is ``None`` for every legacy row, so a
    # Python dedupe collapsed two distinct id-less holders into one, the 2+-holder
    # refusal was skipped, and the adopt stamped ONE id onto BOTH nodes
    # (duplicate-id corruption). A single MATCH visits each node once, so the
    # holder COUNT is the node count and needs no dedupe at all.
    #
    # Which spellings and props: the raw surface form (the #452 exact re-mention),
    # the folded form as a NAME (a legacy row already spelled "owner" when the
    # caller writes "the owner"), and the folded form as `canonical_name` (a row
    # this writer already folded). Review N1: this union is computed ALWAYS — a
    # raw-name HIT must not short-circuit the folded count, or `create("owner")`
    # silently picks one of two live carriers while `create("the owner")` refuses.
    #
    # ⛔ The PRE-#12047 fold shape (`extractor._canonical_name`) is deliberately NOT
    # an arm here (round-4 finding 5). It looked like free compatibility and was a
    # silent WRONG WRITE: that shape strips punctuation without inserting a space,
    # so its key for "a-b" is "ab" — the same key the NEW fold gives "AB", and a
    # write of "a-b" then resolved onto an unrelated "AB" node. A merge the queue
    # can never show (neither fold compares them equal).
    # #17487: a stored `canonical_name` equal to the PRE-#17487 (lossy) fold of the
    # row's name (`C++` stored as `c`) is likewise NOT a legitimate key — the query
    # may still match it, but `_name_holder_ids` drops it unless the row's raw name
    # or an alias genuinely matches (see `_row_holds_name`), and a merge rewrites
    # the stale key to the current fold.
    # One query, through the audited name-keyed primitive (`also=`), so a probe
    # for the lock/probe agreement (#3590) still sees every holder read and an
    # id-less row is counted per NODE (review F-B).
    return _read(
        g, label, name,
        name_props=("name", "canonical_name"),
        also=(folded,),
        alias_of=(folded,),
        canonical_also=((_pre_17487_fold(name),)
                        if _pre_17487_fold(name) not in ("", folded) else ()))


def _live_holders_same_entity(g, label: str, name: str, *,
                              any_status: bool = False) -> tuple[list, tuple]:
    """The holders of ``name`` including the FOLDED spelling — and which props found them.

    #12047 review F1: the +hosted+ pre-flight probe
    (:func:`refuse_ambiguous_create`) and the write (:func:`resolve_or_mint`) must
    answer the same question. They did not: only the write consulted
    ``canonical_name``, so a name held twice by folded spelling passed the probe
    (everything before it had already been journaled) and then RAISED at the
    write — a half-written commit and a retry-forever 500, which is precisely
    what that probe exists to prevent.

    Returns ``(holders, name_props)`` where ``name_props`` names the spelling that
    FOUND them — :func:`_adopt_idless_holder` must match on the key that resolved
    (review F4), or an id-less legacy row found via ``canonical_name`` is never
    adopted and the create mints a twin beside it.

    ⚠️ This COLLAPSES merged-away carriers onto their survivor, so it answers
    "which ENTITY does this name land on". A caller asking "is this name held at
    all / is any incarnation live" must use :func:`_name_holder_ids_same_entity`
    instead — the collapse drops a TERMINAL survivor once it hops, which would
    make a held name read as unheld (#12120 V-GATE finding 1).
    """
    folded = normalize_entity_name(name)
    if not folded:
        _read = all_name_holder_ids if any_status else live_name_holder_ids
        return _read(g, label, name), ("name",)
    # ⛔ A MERGED-AWAY carrier is not an independent holder (round-4 finding 1):
    # `apply_entity_merge` leaves BOTH nodes live (the merge is non-destructive)
    # and stamps the candidate with the same folded key, so counting rows made the
    # verb that REPAIRS a name the verb that POISONS it — after `approve_merge`
    # every later `create` of that name raised `AmbiguousEntityName` and a rename
    # onto the variant raised `NameAlreadyHeld`, because the refusal fires before
    # the `resolved_from` hop. Collapse each carrier onto its survivor and count
    # DISTINCT ids; an id-less row carries no `resolved_from` evidence and stays
    # a holder in its own right, per-row (F-B's node-exactness).
    return (
        _collapse_resolved_holders(
            g, label,
            _name_holder_ids_same_entity(g, label, name,
                                         any_status=any_status)),
        ("name", "canonical_name"))


def live_holder_kinds(g, label: str, name: str) -> list[dict]:
    """Live holders of ``name`` on ``label``, each with its stored kind.

    Uses the writer's own name key space (`_name_key_predicate`: raw name,
    `canonical_name`, the folded spelling and `aliases`), so a kind-conflict
    probe asks about exactly the rows `resolve_or_mint` would resolve onto.
    Merged-away carriers are hopped to their survivor so the survivor's kind is
    the one compared. An id-less live carrier is kept (it is an adoption
    target, so its kind matters too).
    """
    _require_identity_label(label)
    folded = normalize_entity_name(name)
    legacy = _pre_17487_fold(name)
    clause, params = _name_key_predicate(
        "n", name,
        name_props=("name", "canonical_name"),
        also=(folded,) if folded else (),
        alias_of=(folded,) if folded else (),
        canonical_also=((legacy,) if legacy and legacy != folded else ()),
    )
    if not clause:
        return []
    kind_prop = "subjectKind" if label == "Subject" else "objectKind"
    rows = g.query(
        f"MATCH (n:{label}) WHERE {clause} AND {_terminal_excluded('n.status')} "
        f"RETURN n.id, n.name, n.{kind_prop}, n.canonical_name, n.aliases",
        params=params,
    ).result_set
    if rows:
        _allowed = _scope_filter_holder_ids(
            g, label, [r[0] if r else None for r in rows],
            name=name, name_props=("name", "canonical_name"),
            also=(folded,) if folded else (),
            alias_of=(folded,) if folded else (),
        )
        _allowed_set = set(_allowed)
        rows = [
            r for r in rows
            if r and ((r[0] is None and None in _allowed_set)
                      or (r[0] is not None and str(r[0]) in _allowed_set))
        ]
    if not rows:
        return []
    by_id: dict[str, dict] = {}
    idless: list[dict] = []
    spellings = [s for s in dict.fromkeys((name, folded)) if s]
    _alias_spellings = [folded] if folded else []
    for row in rows:
        if not row:
            continue
        if not _row_holds_name(
                row[1] if len(row) > 1 else None,
                row[3] if len(row) > 3 else None,
                row[4] if len(row) > 4 else None,
                spellings=spellings,
                alias_spellings=_alias_spellings,
                folded=folded,
                case_insensitive=False):
            continue
        rid = None if row[0] is None else str(row[0])
        rec = {
            "id": rid,
            "name": "" if row[1] is None else str(row[1]),
            "kind": "" if row[2] is None else str(row[2]),
        }
        if rid is None:
            idless.append(rec)
        else:
            by_id[rid] = rec
    holders: list[dict] = []
    if by_id:
        from .entity_resolver import follow_resolved_from

        final_ids: list[str] = []
        for rid in by_id:
            try:
                fid = follow_resolved_from(g, label, rid) or rid
            except Exception:  # noqa: BLE001, RUF100 — a corrupt chain keeps the raw holder
                fid = rid
            if fid not in final_ids:
                final_ids.append(fid)
        if final_ids:
            _visible_final = _scope_filter_holder_ids(
                g, label, final_ids,
                name=name, name_props=("name", "canonical_name"),
                also=(folded,) if folded else (),
                alias_of=(folded,) if folded else (),
            )
            final_ids = [fid for fid in final_ids if fid in set(_visible_final)]
        # The hop's survivor must pass the SAME live predicate the writer's
        # merge-collapse applies (`_collapse_resolved_holders`: the ENTITY
        # terminal vocabulary, no `outdated` flag — not the Point vocabulary the
        # initial carrier query uses). Retaining a terminal survivor yielded a
        # false hold, and a false `matching` holder could mask a real conflict.
        _entity_live = _terminal_excluded(
            "n.status",
            ("superseded", "deprecated", "archived", "retracted"),
            include_outdated_flag=False,
        )
        live_rows = g.query(
            f"MATCH (n:{label}) WHERE n.id IN $ids "
            f"AND {_entity_live} "
            f"RETURN n.id, n.name, n.{kind_prop}",
            params={"ids": [fid for fid in final_ids if fid]},
        ).result_set
        live_by_id: dict[str, dict] = {}
        for row in live_rows:
            if row and row[0] is not None:
                live_by_id[str(row[0])] = {
                    "id": str(row[0]),
                    "name": "" if row[1] is None else str(row[1]),
                    "kind": "" if row[2] is None else str(row[2]),
                }
        holders = [live_by_id[fid] for fid in final_ids if fid in live_by_id]
    holders.extend(idless)
    return holders


def kind_conflict_holds(g, refs) -> dict[int, dict]:
    """Which classification refs would reclassify a live holder of another kind.

    ``refs`` is a list aligned with a write loop's entity entries (a malformed
    row may be ``None``): ``{"name", "kind", "label"}``. Returns
    ``{index: {"kind", "existing": [holders], "sibling_kinds": [...]}}``.

    A ref conflicts when an existing live holder of the same name on the same
    label carries a DIFFERENT specific kind and no holder carries this one — a
    supplied classification must not overwrite a stored one (#11235 identity is
    `(name, kind)`). A same-name group inside the payload with >1 specific kind
    conflicts for every member that has no matching live holder, so the outcome
    does not depend on payload order (no "choose the type by order"). A holder
    stored as `other`/unclassified is not a competing classification (#9572).
    """
    from .kind_fallbacks import bare_kind, is_specific_kind, kinds_conflict

    out: dict[int, dict] = {}
    groups: dict[tuple[str, str], list[tuple[int, str, str]]] = {}
    for i, ref in enumerate(refs):
        if not isinstance(ref, dict):
            continue
        name = str(ref.get("name") or "").strip()
        kind = str(ref.get("kind") or "").strip()
        label = str(ref.get("label") or "Object")
        # A BLANK kind is a bare re-create (the #9572 path): it writes no
        # discriminator, so it can neither conflict nor be overwritten.
        if not name or not kind:
            continue
        key = (label, normalize_entity_name(name) or name)
        groups.setdefault(key, []).append((i, name, kind))
    for (label, _key), members in groups.items():
        # Union the holder lookup over EVERY distinct raw spelling in the
        # group, not just the first: two members may fold to one key while a
        # legacy raw-name row matches only one of the spellings, and using the
        # first would make the verdict depend on payload order.
        holders: list[dict] = []
        _seen_holders: set[tuple] = set()
        for _spelling in dict.fromkeys(_m for _, _m, _ in members):
            for _h in live_holder_kinds(g, label, _spelling):
                _hk = (_h.get("id"), _h.get("name"), _h.get("kind"))
                if _hk in _seen_holders:
                    continue
                _seen_holders.add(_hk)
                holders.append(_h)
        sibling_kinds = sorted({bare_kind(k) for _, _, k in members
                                if is_specific_kind(k)})
        for i, _name, kind in members:
            if not is_specific_kind(kind):
                # An unstated payload kind (`other`/`unknown`/...) must not
                # overwrite a specific stored kind or a same-name specific
                # sibling — hold it instead (it never competes with a specific
                # sibling, so the specific one still writes order-independently).
                specific_holders = [
                    h for h in holders if is_specific_kind(h.get("kind"))
                ]
                if specific_holders or sibling_kinds:
                    out[i] = {
                        "kind": kind,
                        "existing": specific_holders,
                        "sibling_kinds": sibling_kinds,
                    }
                continue
            conflicting = [
                h for h in holders if kinds_conflict(h.get("kind"), kind)
            ]
            matching = [
                h for h in holders
                if is_specific_kind(h.get("kind"))
                and not kinds_conflict(h.get("kind"), kind)
            ]
            if matching:
                continue
            if conflicting:
                out[i] = {
                    "kind": kind,
                    "existing": conflicting,
                    "sibling_kinds": sibling_kinds if len(sibling_kinds) > 1 else [],
                }
            elif len(sibling_kinds) > 1:
                out[i] = {
                    "kind": kind,
                    "existing": [],
                    "sibling_kinds": sibling_kinds,
                }
    return out


def resolve_or_mint(g, label: str, name: str, *,
                    explicit_id: str | None = None) -> tuple[str, bool]:
    """The CREATE-side resolver: ``(id, created)``. Never derives from the name.

    ``#3590`` R1/R2: an entity's durable identity is an opaque id minted ONCE at
    creation; ``name`` is a mutable natural key. So a create either

    * resolves to the **single live holder** of ``name`` (``created=False``) —
      the idempotent re-mention (#452) — or
    * **adopt** the single LIVE holder that carries NO id (a legacy / raw row)
      — stamping a minted id onto it, so the create lands on ONE carrier
      instead of opening a second one (#3590 review F2), or
    * **mint** a fresh opaque id (``created=True``) when NO live entity holds
      the name. A terminal holder does not block a create: it is a different
      incarnation, and re-using its id would be id reuse (R5).

    Two or more LIVE holders is not a choice a create may make for the caller:
    it refuses with :class:`AmbiguousEntityName` (route-then-refuse, R8), so a
    duplicate-name graph is never create-poisoned by picking one.

    ``explicit_id`` wins outright — an explicit-id channel (a connector's
    ``github-issue-{repo}-{n}``, ``_server_id``) supplies the identity, which is
    exactly what an opaque-id model allows and what ``add_object(id=…)``
    promises. It is never a name derivation.

    Called ONLY from a write surface that can JOURNAL the mint (the SDK's
    ``create_entity`` and ``EventAPI``'s registration emitters). The projection
    never mints: a fold-time mint is not replay-deterministic, so it would make
    ``rebuild != live`` by construction.
    """
    _require_identity_label(label)
    if explicit_id:
        return str(explicit_id), True
    with _holder_lock(label, name):
        # #12047: ONE probe answers both addressable spellings — the helper runs
        # the raw-name query and the folded one, so calling
        # `live_name_holder_ids` here first would repeat the raw query on every
        # create (the 44k re-file this issue unblocks is a write loop, so a
        # duplicated probe per row is real cost), and two copies of one question
        # are a drift site besides.
        #
        # ⛔ The union is computed ALWAYS — never gated on a raw-name miss
        # (review N1). The gate was the same defect one level up from
        # `_live_holders_same_entity`'s own: a raw HIT short-circuited the folded
        # count, so `create_subject("owner")` with two live carriers of the folded
        # identity `owner` ("owner" by name, "an owner" by canonical_name) adopted
        # one of them silently, while "the owner" refused. A create must answer
        # the same question for every spelling of one entity.
        #
        # The FOLDED name is the second addressable spelling
        # (`_NAME_PROPERTIES` already declares `canonical_name` as one, and
        # `mining` writes it). This is the DETERMINISTIC rung only — a similarity
        # score never resolves here (#2730 §6.7: auto-link only on an asserted or
        # unambiguous deterministic transform; the review queue owns the rest).
        # ⛔ NOT guarded on ``folded != name``: creating "owner" after
        # "the owner" was written must find the holder whose FOLDED key is
        # "owner" and whose name is "the owner" — the exact pair #12047 measured
        # on the hosted graphs. That guard made this branch inert for every
        # already-folded spelling, which is the common case.
        # The returned props name the spelling that FOUND the holders, so
        # `_adopt_idless_holder` below matches exactly what resolved (F4/N1).
        holders, _props = _live_holders_same_entity(g, label, name)
        # COUNT holders, REPORT holders (#9876 review, this head): the
        # earlier ``[h for h in holders if h]`` performed exactly the
        # filter `live_name_holder_ids` forbids, so a name held by one
        # id-carrying and one id-less LIVE entity reported "resolves to 1
        # live carriers" for a refusal that happened because there were
        # TWO — the #8018 class (a report false for the record it
        # describes). It also bypassed :func:`_refuse`, so the create
        # side left NO non-folded entry: R8's "a refusal is a record"
        # was unsatisfied at the one door an SDK caller reaches, and
        # ``sdk._connect_issue_objects`` swallows the exception. Routing
        # through ``_refuse`` fixes both halves — it records, and
        # ``display_holder_ids`` labels the id-less carrier instead of
        # dropping it (the same evidence `NameAlreadyHeld` ships).
        # The threshold itself lives in `refuse_if_ambiguous` so the
        # pre-flight probe (`refuse_ambiguous_create`) cannot disagree.
        refuse_if_ambiguous(label, name, holders)
        if holders and holders[0]:
            # #12047: a merged-away carrier (``resolved_from``) is not the entity
            # any more — the merge recorded that this id and its survivor are ONE
            # entity, and a write landing on the retired carrier would grow a
            # third node the next time the merge is re-run. Hop to the survivor.
            from .entity_resolver import follow_resolved_from
            return follow_resolved_from(g, label, str(holders[0])), False
        from .ids import ulid
        if holders:
            # ONE LIVE holder, carrying NO id (a legacy / foreign / raw
            # ``MERGE (n:Label {name:…})`` row). ⛔ ADOPT it, never mint beside
            # it (#3590 review F2): a second live carrier makes every later
            # create of this name refuse `AmbiguousEntityName`, with no
            # by-name repair path — the name create-poisoned for good, and
            # silently. Stamping the id here makes that row addressable, and
            # the caller's write (which MERGEs on `id`) then folds onto it, so
            # ONE carrier remains. `created=True` because the node carries no
            # registration of its own: the caller's journal line is what makes
            # the adopted id replayable.
            adopted = ulid()
            _legacy = _pre_17487_fold(name)
            _names: tuple[str, ...] = (name, normalize_entity_name(name))
            if _legacy and _legacy not in _names:
                _names = (*_names, _legacy)
            _adopted_ok = _adopt_idless_holder(
                g, label, _names,
                adopted, name_props=_props,
                legacy=(_legacy if _legacy and _legacy != normalize_entity_name(name)
                        else None))
            if not _adopted_ok:
                # The holder set named one id-less carrier but the adopt filter
                # did not resolve exactly one row — refuse rather than mint a
                # twin beside it (#17487).
                raise AmbiguousEntityName(label, name, ["<id-less>"])
            return adopted, True
        # Zero live holders: mint an opaque id. The returned id is only half of
        # the contract: the WRITE that makes it visible must happen before this
        # lock is released, or a concurrent create passes the same empty-holder
        # check (#3590 review, finding 1). A caller that cannot write under the
        # lock must wrap resolve+write in :func:`entity_create_lock` —
        # ``sdk.create_entity`` does.
        return ulid(), True


def resolve_fold_name(g, label: str, name: str, *,
                      context: str = "", mention: bool = False) -> str | None:
    """Resolve a NAME to one live id **for a fold** — never mints, never guesses.

    #3590 D9: the projection is not the minter. A fold-time mint cannot be
    journaled, so replay would mint a different id and ``rebuild != live`` by
    construction — the exact defect the whole change exists to remove. So a
    record that references an entity by NAME resolves to the single LIVE holder
    and otherwise is left unfolded:

    * one live holder -> its id (the edge/link is wired on that id);
    * two or more live holders -> ``ambiguous-name`` recorded, nothing folded;
    * no live holder (or only a terminal/id-less one) -> ``unregistered-
      reference`` recorded, nothing folded.

    ``mention=True`` classifies the caller's reference as loose ATTRIBUTION (an
    Event's ``subject``/``object``/``uses[]``, an about-edge name) rather than
    the identity of the record being folded, and records the EXEMPT
    :data:`SHAPE_UNFOLDED_MENTION` instead. The
    distinction is load-bearing: a mention that cannot resolve drops ONE link
    and moves no entity's state, and the live pass and the replay pass drop the
    same one (they run this same resolver) — so it is a producer omission, not a
    live/replay divergence. The IDENTITY shapes stay NON-exempt: a record whose
    own target cannot be resolved (an id-less ``ObjectSuperseded``, a rename/
    delete/restatus miss) must still fail the run rather than silently not
    apply.

    ⛔ **The classification is per USE, not per field** (#3590 review F1/F2).
    The same event field can be both, and the two uses must be resolved
    separately:

    * ``_fold_object_status``'s ``about_entities`` target DOES pass
      ``mention=True``: the fold's own contract says a non-match on that LOOSE
      list is not a violation, and a non-exempt record there made
      ``rebuild_all`` refuse journals that replay on ``main`` — one extracted
      event naming an unregistered subject was enough (the durable-copy
      regression this exemption exists to prevent).
    * the event's EXPLICIT ``object``, once it reaches the same fold, must NOT:
      it is the fold's declared target and the fold ``SET o.status`` on it, so
      its miss is re-resolved WITHOUT ``mention=True`` and fails the run.
      Taking the exemption there left a lifecycle event that folded nothing
      behind a green run.

    Why the mention exemption exists at all: this repo's own journal writers
    reference names they never registered, and the retired fold minted a stub for
    them. Without the exemption every such journal becomes UN-REBUILDABLE — the
    durable copy of the data can no longer be recovered from its journal (#3590
    review P1).

    ⛔ **D1 is RULED (owner, 2026-10-26): a bare mention does not create an
    entity.** So the remedy is NOT "the producer registers what it references" —
    that was this docstring's earlier claim, and it is the minting arm D1
    forbids. The ruling's own sentence: a name written inside a statement is a
    mention, "never a creation, so the entity set grows only from an explicit
    registration … that mints the id; an unresolvable mention drops its link,
    records the miss, and mints nothing." The entity set is grown by
    ``create_entity`` alone; a caller that wants the attribution edge registers
    the target explicitly, and every unregistered mention is dropped here.

    ⚠️ **These live in-repo producers do NOT register every name they mention,
    and they are named here so the cost is recorded rather than silent:**
    ``tortoise.ingest --capture-metadata`` writes ``sessionCaptured`` through
    ``EventAPI.add_event`` with ``subject="pi-agent"`` and
    ``uses=[{"name": "tortoise-capture", "kind": "skill"}]``
    (``tortoise/ingest.py``), and the SDK's own ``create_event`` door leaves its
    ``subject``/``object``/``uses`` names unregistered (D1). Those attribution
    edges are dropped, on the live pass and on replay alike, and recorded as
    exempt :data:`SHAPE_UNFOLDED_MENTION` (bounded and reconstructible: the
    journal still replays, which is the whole point of the exemption).
    ⛔ **The ``uses`` half of the ``--capture-metadata`` record is NOT one of
    them**: that producer WANTS the ``uses→skill`` attribution edge (#125 pins
    it), so it takes D1's own remedy for a wanted edge and registers the target
    explicitly — ``api.add_object("tortoise-capture", "skill")`` before the
    event — and the fold then resolves it. Measured on CI run 40917794096: while
    it did not, the #125 assertion ``uses >= 1`` was red, because nothing in the
    journal ever grew the entity the mention named. What this door keeps losing
    for that producer is its ``subject="pi-agent"`` mention alone.
    ``tests/test_3590_minted_identity_acceptance.py::
    test_a_bare_mention_mints_nothing_and_drops_its_link`` is the pin;
    ``test_the_event_api_door_is_the_recorded_producer_that_loses_its_mentions``
    pins the door-level loss.
    """
    # ⛔ #12047 review F2 (round 8): this THIRD by-name resolver must collapse
    # too. It read the raw holders only, so a merge of a VARIANT spelling left
    # the retired carrier as this name's sole id-carrying holder and the fold
    # resolved the name onto the node the system says is no longer the entity;
    # for the exact-twin case it saw TWO holders and took the NON-EXEMPT
    # `ambiguous-entity-name` shape, which fails `rebuild_all` — i.e. the queue's
    # own repair made the journal un-rebuildable. One collapse, applied on every
    # resolver, is the rule the round-7 commit states.
    # ⛔ #12120 finding 1 (P1): this is the resolver a FOLD uses, and the writer
    # resolves on the FOLDED UNION (`name` · `canonical_name` · `aliases`, over
    # the raw and the folded spelling). A raw-only read here disagreed with the
    # write it describes: `create_object("Acme Corp")` then
    # `create_object("The Acme Corp")` land on ONE node that keeps the ORIGINAL
    # raw name, so an event naming "The Acme Corp" no longer resolved —
    # `_fold_object_status` recorded the NON-EXEMPT `unregistered-reference`
    # and `rebuild_all` raised `NonFoldedEventsError`. `derived ==
    # replay(journal)` was broken by legitimate public writes (clean on `main`,
    # where the variant minted its own node).
    #
    # The RAW arm stays FIRST so nothing that resolves today changes; the
    # writer's union is the fallback when it returns nothing (the
    # raw-arm-then-union-fallback shape; `resolve_role_holder` used a
    # speculative-probe-then-RETRY here until #12047 round 4 replaced it with one
    # call over the writer's union — a retry over `name`/`canonical_name` cannot
    # see the variant spelling a merge records in `aliases`, so it is NOT the
    # shape to copy).
    holders = _collapse_resolved_holders(
        g, label, live_name_holder_ids(g, label, name))
    if not holders:
        holders, _key_props = _live_holders_same_entity(g, label, name)
    ids = [str(h) for h in holders if h]
    if len(holders) == 1 and ids:
        return ids[0]
    from tortoise.projection.nonfolded import (
        SHAPE_AMBIGUOUS_ENTITY_NAME,
        SHAPE_UNFOLDED_MENTION,
        SHAPE_UNREGISTERED_REFERENCE,
        record_non_folded,
    )
    if mention:
        shape = SHAPE_UNFOLDED_MENTION
    else:
        shape = (SHAPE_AMBIGUOUS_ENTITY_NAME if len(holders) > 1
                 else SHAPE_UNREGISTERED_REFERENCE)
    # ``nonfolded.record_non_folded(shape, **fields)`` takes the R8 vocabulary
    # (label / candidates / detail) — NOT the identity module's positional
    # ``(label, name, candidate_ids, shape=)``. Passing ``name=``/``ids=``/
    # ``context=`` raised a TypeError INSIDE the fold (after a rebuild has
    # already wiped the graph), i.e. the fail-closed path crashed instead of
    # recording. Verified against ``nonfolded.NonFoldedEvent``'s fields.
    # ``candidates`` is R8's "the candidates" — so it must name every holder the
    # refusal counted, including the id-less one. ``ids`` (truthy only) stays
    # the local for the resolve arm and the log line, which says "id-carrying";
    # the RECORD uses ``display_holder_ids`` (#9876 review, this head): an
    # id-less LIVE carrier routes to the NON-exempt shapes and would otherwise
    # be recorded as ``candidates=()`` — "refused with no candidates" for a
    # refusal that happened because there was one.
    record_non_folded(shape, label=label,
                      candidates=tuple(display_holder_ids(holders)),
                      detail=f"name={name!r}" + (
                          f" cause={'ambiguous-holders' if len(holders) > 1 else 'no-live-holder'}"
                          if mention else "") + (
                          f" context={context}" if context else ""))
    logger.warning(
        "entity-identity: a journal record references %s %r by NAME and it "
        "resolves to %d live id-carrying holder(s) %s — NOT folding it. The "
        "projection never mints an id (a fold-time mint is not replay-"
        "deterministic), and D1 (RULED: a bare mention does not create an "
        "entity) means NOTHING will register a mention on its behalf — this "
        "reference drops its link and the miss is recorded%s. If the "
        "attribution edge is wanted, register the target explicitly "
        "(create_entity).%s", label, name, len(ids), ids,
        " as the exempt unfolded-mention" if mention else " above",
        f" context={context}" if context else "")
    return None


def _require_name_properties(name_props: tuple) -> tuple:
    """The name properties a coordinate may be matched against, validated."""
    props = tuple(name_props)
    if not props or any(p not in _NAME_PROPERTIES for p in props):
        raise RuntimeError(
            f"entity identity: unsafe name property {name_props!r} "
            f"({'/'.join(_NAME_PROPERTIES)} only)")
    return props


def _name_predicate(case_insensitive: bool,
                    name_props: tuple = ("name",)) -> str:
    """The name-match predicate — ONE copy, shared by every holder probe.

    A second copy is a drift site: the live probe and the all-status probe
    must compare names identically or a name can be live-looking to one and
    terminal-looking to the other.

    ``name_props`` widens the match to every name spelling a caller accepts
    (``{"name", "canonical_name"}`` for ``belief_timeline``). The disjunction
    is PARENTHESISED: it is composed with ``AND`` by every caller, and an
    unparenthesised ``a = $x OR b = $x AND <live>`` would let the status
    predicate bind to the second arm only.
    """
    props = _require_name_properties(name_props)
    arms = [f"toLower(n.{p}) = toLower($name)" if case_insensitive
            else f"n.{p} = $name" for p in props]
    name_pred = " OR ".join(arms)
    return f"({name_pred})" if len(arms) > 1 else name_pred


def _name_key_predicate(var: str, name: str, *,
                        case_insensitive: bool = False,
                        name_props: tuple = ("name",),
                        also: tuple = (),
                        alias_of: tuple = (),
                        canonical_also: tuple = ()) -> tuple[str, dict]:
    """THE key space for "who holds this name": a WHERE clause + its params.

    #12120: one question — *which nodes hold this name* — is asked by readers
    that want ids and by readers that want NODE PROPERTIES. When each spelled
    its own MATCH, a reader could enumerate a narrower key space than the writer
    merges on and silently describe a different node (that is the whole class of
    #12120). The arms therefore live HERE, once, and both shapes consume them:
    :func:`_name_holder_ids` returns ids, and a props-returning reader (the
    onboarding seed's collision guard) asks for ``var``'s properties under the
    same predicate.

    Returns ``("", {})`` when there is nothing to match (a blank name with no
    ``also``/``alias_of``) — a ZERO-ROW answer, never a degenerate ``WHERE ()``
    (which the driver raises on, turning a read into a crash).
    """
    props = _require_name_properties(name_props)  # unknown prop → loud (as _name_predicate)
    spellings = [s for s in dict.fromkeys((name, *also)) if s]
    arms = []
    params: dict = {}
    # #12047 round-4 finding 3: the merge records the variant in the SURVIVOR's
    # `aliases` (that is the non-destructive merge), so the write path must
    # honour it — otherwise the promise "a later write of the variant resolves"
    # holds only while the retired carrier is still LIVE, and dies the moment it
    # is superseded (the terminal exclusion drops it), minting a twin.
    for i, spelling in enumerate([s for s in dict.fromkeys(alias_of) if s]):
        key = f"an{i}"
        params[key] = spelling
        arms.append(f"(typeof({var}.aliases) = 'List' AND ${key} IN {var}.aliases)")
    for i, spelling in enumerate(spellings):
        key = f"n{i}"
        # `case_insensitive` lowercases BOTH sides (mirroring `_name_predicate`):
        # lowercasing only the column made `toLower(n.name) = 'DUP'` — no match,
        # so a two-live-carrier probe returned zero holders and refused nothing.
        params[key] = spelling.lower() if case_insensitive else spelling
        for prop in props:
            col = (f"toLower({var}.{prop})" if case_insensitive
                   else f"{var}.{prop}")
            arms.append(f"{col} = ${key}")
    # #17487: a spelling that matches ONLY `canonical_name` — used to find a row
    # whose stored key is the pre-#17487 fold (`C++` stored as `c`) when the
    # request is its current fold (`c++`). `_name_holder_ids` post-filters these so
    # a stale key can never match a DIFFERENT current entity (`C`).
    for i, spelling in enumerate([s for s in dict.fromkeys(canonical_also) if s]):
        key = f"ck{i}"
        params[key] = spelling.lower() if case_insensitive else spelling
        col = (f"toLower({var}.canonical_name)" if case_insensitive
               else f"{var}.canonical_name")
        arms.append(f"{col} = ${key}")
    if not arms:
        # #12047 review F4: "no spelling to match" is a ZERO-ROW answer, never a
        # degenerate predicate. `spellings` drops falsy names, so a blank `name`
        # with no `also`/`alias_of` left `arms` empty and the query became
        # `WHERE ()` — a raw driver error out of a READ surface that used to
        # answer "no holder" (the pre-change `_name_predicate` always emitted
        # `n.name = $name`). `scan_entities` refuses an empty label set for the
        # same reason: a degenerate read must never masquerade as a measurement.
        return "", {}
    return f"({' OR '.join(arms)})", params


def name_key_space_same_entity(
    var: str,
    name: str,
    *,
    graph: object = None,
    labels: object = None,
) -> tuple[str, dict]:
    """``(WHERE, params)`` for EVERY holder of ``name`` over the WRITER's union.

    #12120: :func:`resolve_entity_id_same_entity` is the right call for a reader
    that needs ONE id. A reader that instead needs the matched **nodes** (to
    attach to every carrier, or to reach an id-less stub no id-keyed write can
    address) cannot use it — and the old remedy, spelling the arms again at the
    call site, is how four readers ended up enumerating a narrower key space
    than the write they describe (``hosted_api``'s ``aboutObject`` anchor,
    ``sdk``'s ``about_entities`` loop, ``near_dup_merge``'s attachment,
    ``commit_ops``' supersession probes). This is the props-returning twin: the
    arms are :func:`_name_key_predicate`'s, the ONE definition of who holds a
    name — never a second copy of the predicate.

    ``var`` is the Cypher variable the WHERE clause is written against (``o``,
    ``s``, …). The returned clause is PARENTHESISED, so a caller composes it
    with ``AND`` directly.

    Returns ``("", {})`` when the name folds away — a ZERO-ROW answer the caller
    must honour (skip the query), never a degenerate ``WHERE ()``.
    ⛔ The twins over the same union (``_name_holder_ids_same_entity`` /
    ``_live_holders_same_entity``) keep a raw ``name`` fallback for a blank fold;
    this helper does not. ⚠️ **They agree TODAY, and not because of the fold.**
    Measured (review round 15): ``create_object("   ")`` DOES mint a node whose
    ``name`` is the whitespace string (three spaces, readable BY ID), while an
    indexed equality filter on that value matches NOTHING — the #9599 backend
    behaviour, and it is the same for a padded non-blank name (``"  Widget  "``
    matches nothing either). So the twins' raw fallback returns zero rows for the
    same reason this arm does, and ``main``'s raw ``{name:$name}`` anchor wrote no
    edge for such a node either (measured: 0 edges). The earlier text here claimed
    the two answers differ, that a blank name is not mintable, and that ``main``
    wrote the edge — all three were wrong, and the last one was measured at 0.
    ⛔ What that means for a caller: the zero-row answer is **engine-contingent**,
    not a fold decision. On a backend whose equality filter can see a
    whitespace-bearing key, this helper would answer zero rows while the twins
    (and the writer, ``resolve_or_mint``) address the node — the very
    reader/writer disagreement this module exists to remove. Nothing in the tree
    relies on the blank arm today, and the durable fix is on the WRITE side (no
    blank-named holder), filed as #12242. Until then a caller must not treat
    ``("", {})`` as "the graph is proven to hold no such name".
    """
    folded = normalize_entity_name(name) or ""
    if not folded:
        # Blank (or all-whitespace) name: the ZERO-ROW answer documented above,
        # NOT a props-only clause. A blank-NAMED holder is real and mintable (see
        # the docstring) but invisible to an indexed equality filter on this
        # backend (#9599), which is why every other name-keyed read misses it too.
        # The answer stays; its ENGINE-DEPENDENCE is stated rather than implied.
        return "", {}
    legacy = _pre_17487_fold(name)
    canonical_also = ((legacy,) if legacy and legacy != folded else ())
    try:
        from .ep_visibility import is_id_visible, resolve_visible_ids
        _vis = resolve_visible_ids()
    except Exception:
        _vis = frozenset()
    if _vis is None:
        return _name_key_predicate(
            var, name, name_props=("name", "canonical_name"),
            also=(folded,), alias_of=(folded,),
            canonical_also=canonical_also)
    # #17495: under an active visibility scope, drop hidden holders and only
    # match aliases whose provenance is caller-visible (no private-alias oracle).
    visible = _vis if isinstance(_vis, frozenset) else frozenset(_vis)
    name_where, params = _name_key_predicate(
        var, name, name_props=("name", "canonical_name"),
        also=(folded,), alias_of=(),
        canonical_also=canonical_also)
    params = dict(params)
    params["__scoped_visible_ids"] = sorted(visible)
    parts: list[str] = []
    if name_where:
        parts.append(f"({name_where})")
    allowed_alias_ids: list[str] = []
    if graph is not None:
        label_list = (
            [labels] if isinstance(labels, str)
            else list(labels) if labels else ["Object", "Subject"]
        )
        try:
            from .entity_visibility import filter_scoped_entity_payload
        except Exception:
            filter_scoped_entity_payload = None  # type: ignore[assignment]
        for lbl in label_list:
            if filter_scoped_entity_payload is None:
                break
            try:
                rows = graph.query(  # type: ignore[attr-defined]
                    f"MATCH (n:{lbl}) WHERE typeof(n.aliases) = 'List' "
                    "AND $folded IN n.aliases "
                    "RETURN n.id, properties(n)",
                    params={"folded": folded},
                ).result_set
            except Exception:
                rows = []
            for row in rows or ():
                if not row or len(row) < 2:
                    continue
                rid, raw_props = row[0], row[1]
                if not isinstance(rid, str) or not is_id_visible(rid, visible):
                    continue
                if not isinstance(raw_props, dict):
                    continue
                try:
                    filtered = filter_scoped_entity_payload(
                        dict(raw_props), visible_ids=visible, entity=True)
                except Exception:
                    continue
                aliases = filtered.get("aliases")
                if isinstance(aliases, str):
                    aliases = [aliases]
                if isinstance(aliases, (list, tuple)) and folded in aliases:
                    allowed_alias_ids.append(rid)
        if allowed_alias_ids:
            parts.append(f"{var}.id IN $__scoped_alias_ids")
            params["__scoped_alias_ids"] = sorted(set(allowed_alias_ids))
    if not parts:
        return "", {}
    return (
        f"(({' OR '.join(parts)}) AND "
        f"({var}.id IN $__scoped_visible_ids))",
        params,
    )


def _scope_filter_holder_ids(
    g,
    label: str,
    holder_ids: list,
    *,
    name: str,
    name_props: tuple = ("name",),
    also: tuple = (),
    alias_of: tuple = (),
    case_insensitive: bool = False,
) -> list:
    """Filter name-holder ids through the active visibility scope (#17495).

    Hidden holders are withheld, and a visible holder matched ONLY through a
    hidden-source alias is dropped (a write-path existence oracle). Fail closed
    when the scope is active and props cannot be read.
    """
    try:
        from .ep_visibility import resolve_visible_ids
    except Exception:
        return []
    try:
        vis = resolve_visible_ids()
    except Exception:
        return []
    if vis is None:
        return list(holder_ids)
    visible = vis if isinstance(vis, frozenset) else frozenset(vis)
    try:
        from .entity_visibility import filter_scoped_entity_payload
        from .ep_visibility import is_id_visible
    except Exception:
        return []
    spellings = [s for s in (name, *also) if isinstance(s, str) and s]
    alias_spellings = [s for s in alias_of if isinstance(s, str) and s]
    id_set = {
        str(h) for h in holder_ids
        if h is not None and is_id_visible(str(h), visible)
    }
    props_by_id: dict[str, dict] = {}
    if id_set:
        try:
            rows = g.query(
                f"MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id, properties(n)",
                params={"ids": sorted(id_set)},
            ).result_set
        except Exception:
            return []
        for row in rows or ():
            if len(row) >= 2 and isinstance(row[0], str) and isinstance(row[1], dict):
                props_by_id[row[0]] = dict(row[1])
    out: list = []
    for holder in holder_ids:
        if holder is None:
            # An id-less holder has no identity to check against the scope;
            # fail closed and drop it while a visibility scope is active.
            continue
        sid = str(holder)
        if not is_id_visible(sid, visible):
            continue
        raw_props = props_by_id.get(sid)
        if raw_props is None:
            continue
        try:
            filtered = filter_scoped_entity_payload(
                raw_props, visible_ids=visible, entity=True)
        except Exception:
            continue
        matched = False
        for prop in name_props:
            val = raw_props.get(prop)
            if not isinstance(val, str):
                continue
            for spelling in spellings:
                if case_insensitive:
                    if val.casefold() == spelling.casefold():
                        matched = True
                        break
                elif val == spelling:
                    matched = True
                    break
            if matched:
                break
        if not matched and alias_spellings:
            vis_aliases = filtered.get("aliases")
            if isinstance(vis_aliases, str):
                vis_aliases = [vis_aliases]
            if isinstance(vis_aliases, (list, tuple)):
                for alias in vis_aliases:
                    if not isinstance(alias, str):
                        continue
                    for spelling in alias_spellings:
                        if alias == spelling:
                            matched = True
                            break
                    if matched:
                        break
        if matched:
            out.append(holder)
    return out


def _row_holds_name(name_row, canonical_row, aliases_row, *,
                    spellings, alias_spellings, folded: str | None = None,
                    case_insensitive: bool) -> bool:
    """Is a matched row a legitimate holder, not a stale-canonical-only hit?

    #17487: a stored ``canonical_name`` written by the pre-#17487 fold matched
    the query for the wrong key (``C++`` stored as ``c`` matched a request for
    ``C``). A row is legitimate when ANY of these holds:

    * its effective fold (:func:`_stored_or_name_fold`) equals the requested
      ``folded`` key — true for a legacy row asked for its CURRENT fold
      (``c++`` matches legacy ``C++``/``c``), false for a different entity
      (``C`` has fold ``c``, legacy ``C++`` has ``c++``);
    * its raw name matches a requested spelling (raw-name arm);
    * one of its aliases matches an ``alias_of`` spelling (alias arm);
    * a NON-stale ``canonical_name`` matches a requested spelling (a
      caller-supplied key).
    """
    target = folded or ""
    current = normalize_entity_name(name_row) if name_row is not None else ""
    if target and (current == target or _stored_or_name_fold(
            name_row, canonical_row) == target):
        return True
    aliases = (list(aliases_row)
               if isinstance(aliases_row, (list, tuple, set)) else [])

    def _eq(a, b) -> bool:
        if case_insensitive:
            return str(a).lower() == str(b).lower()
        return str(a) == str(b)

    if any(_eq(name_row or "", s) for s in spellings):
        return True
    if any(_eq(a, s) for a in aliases for s in alias_spellings):
        return True
    return bool(
        canonical_row
        and not _is_stale_canonical_name(name_row, canonical_row)
        and any(_eq(canonical_row, s) for s in spellings))


def name_space_row_ok(name_row, canonical_row, aliases_row, name: str, *,
                      case_insensitive: bool = False) -> bool:
    """Does a row matched by :func:`name_key_space_same_entity` really hold ``name``?

    #17487: the Cypher clause cannot fold a row's own name, so a row matched only
    through a stale pre-#17487 ``canonical_name`` (``C++`` stored as ``c``, asked
    for as ``C``) is dropped here with the same predicate the id-reading twins
    apply (:func:`_row_holds_name`).
    """
    folded = normalize_entity_name(name) or None
    spellings = [s for s in dict.fromkeys((name, folded)) if s]
    return _row_holds_name(
        name_row, canonical_row, aliases_row,
        spellings=spellings,
        alias_spellings=[folded] if folded else [],
        folded=folded,
        case_insensitive=case_insensitive)


def _name_holder_ids(g, label: str, name: str, *,
                     case_insensitive: bool,
                     live_only: bool,
                     name_props: tuple = ("name",),
                     also: tuple = (),
                     alias_of: tuple = (),
                     canonical_also: tuple = ()) -> list:
    """Raw holder ids for ``name`` (and any ``also`` spelling); ``live_only`` applies D2's.

    ``also`` widens the SAME query to more spellings of one entity's key — the
    folded form beside the caller's raw form (#12047 review F-B/N1). It is one
    MATCH, so each node contributes exactly ONE row: the holder count is the node
    count, and an id-less legacy row (``n.id IS NULL``) can never be collapsed
    into another by a Python dedupe keyed on ``id``.

    The arms come from :func:`_name_key_predicate` — the ONE definition of the
    name key space (#12120). A row whose only match was a pre-#17487 stale
    ``canonical_name`` is dropped unless it is the requested entity
    (:func:`_row_holds_name`, #17487).
    """
    _require_identity_label(label)
    live_pred = f"AND {_terminal_excluded('n.status')} " if live_only else ""
    where, params = _name_key_predicate(
        "n", name, case_insensitive=case_insensitive, name_props=name_props,
        also=also, alias_of=alias_of, canonical_also=canonical_also)
    if not where:
        return []
    rows = g.query(
        f"MATCH (n:{label}) "
        f"WHERE {where} "
        f"{live_pred}"
        "RETURN n.id, n.name, n.canonical_name, n.aliases",
        params=params).result_set
    spellings = [s for s in dict.fromkeys((name, *also)) if s]
    alias_spellings = [s for s in dict.fromkeys(alias_of) if s]
    target = normalize_entity_name(name) or None
    check_canonical = "canonical_name" in name_props or bool(canonical_also)
    out: list = []
    for row in rows:
        row_id = row[0]
        if check_canonical and not _row_holds_name(
                row[1] if len(row) > 1 else None,
                row[2] if len(row) > 2 else None,
                row[3] if len(row) > 3 else None,
                spellings=spellings,
                alias_spellings=alias_spellings,
                folded=target,
                case_insensitive=case_insensitive):
            continue
        out.append(row_id)
    return _scope_filter_holder_ids(
        g, label, out, name=name, name_props=name_props,
        also=also, alias_of=alias_of, case_insensitive=case_insensitive,
    )


def all_name_holder_ids(g, label: str, name: str, *,
                        case_insensitive: bool = False,
                        name_props: tuple = ("name",),
                        also: tuple = (),
                        alias_of: tuple = (),
                        canonical_also: tuple = ()) -> list:
    """Every holder of ``name`` for ``label`` — ANY status (raw ids).

    The complement of :func:`live_name_holder_ids`: used ONLY to tell a
    terminal-only reference (a holder exists, none live) from a genuinely
    absent name, so the former can be recorded as a non-folded
    ``no-live-holder`` refusal instead of silently returning ``None``
    (#3633 §B.1 "refuse + record").

    ``also``/``alias_of`` mirror ``live_name_holder_ids`` so an ANY-status probe
    asks the SAME union question as the write (#12047 review round 9): a
    fold-only match reported no holder at all, so the ingest re-reported
    ``created`` on every re-ingest forever.
    """
    return _name_holder_ids(g, label, name,
                            case_insensitive=case_insensitive, live_only=False,
                            name_props=name_props, also=also,
                            alias_of=alias_of, canonical_also=canonical_also)


def _endpoint_idents(g, value: str, *, include_url: bool) -> set:
    """The distinct endpoint idents ``create_edge`` would resolve for ``value``.

    Mirrors ``projection._resolve_entity``: one indexed lookup per branch, then
    DEDUPE BY THE NODE'S OWN IDENTITY (``id | eventId | url``, in that order) —
    the same dedup the caller applies. Counting NODES instead would over-count
    a Source matched by both its id and its url; counting only ``n.id`` (the
    previous probe) UNDER-counts a Source whose ``url`` equals the value but
    whose ``id`` differs — which MERGEs a SECOND edge.
    """
    branches = list(_ID_ENDPOINT_BRANCHES)
    if include_url:
        branches += list(_URL_ENDPOINT_BRANCHES)
    union = " UNION ".join(
        f"MATCH (n:{label} {{{key}:$v}}) RETURN n.id, n.eventId, n.url"
        for label, key in branches)
    rows = g.query(union, params={"v": value}).result_set
    idents = set()
    for rid, eid, url in rows:
        ident = rid or eid or url
        if ident:
            idents.add(ident)
    return idents


def _require_unique_id(g, label: str, node_id: str, *,
                       addressing: str | None = None,
                       claimant_predicate: str | None = None) -> str:
    """A name resolved to ``node_id`` — but the id itself must be unclaimed.

    TWO independent corruption checks, both required:

    1. **Same-space claimant count** — more than one node in the resolver's own
       candidate space claims the id. This is raw corruption and it is checked
       FIRST, independently of ``addressing``: the endpoint-ident dedup below
       COLLAPSES same-ident claimants, so relying on it alone would let two
       nodes of one label claiming one id through (they would then be folded by
       every downstream ``id = $sid`` leg). ``claimant_predicate`` overrides the
       candidate space (``_DOCUMENT_PREDICATE`` for the document resolver,
       whose space is an Object OR a document Source).
    2. **Caller-space endpoint collision** (``addressing``) — one coordinate
       resolves to TWO DISTINCT endpoints in the caller's OR-set (e.g. a
       ``Source`` whose ``url`` equals the value but whose ``id`` differs),
       because ``create_edge`` MERGEs an edge per resolved endpoint. See
       :func:`_endpoint_idents`.

    The document/approver paths pass ``addressing``; label-narrowed readers do
    not.

    LIMIT (check 2 only): a same-ident cross-label collision (two labels
    claiming one id) is a single endpoint under the caller's own first-branch-
    wins precedence — pre-existing ``create_edge`` semantics, not a fold, and
    not detected here.
    """
    claimant_space = claimant_predicate or f"(n:{label})"
    claimants = g.query(
        f"MATCH (n) WHERE {claimant_space} AND n.id = $id RETURN n.id",
        params={"id": node_id}).result_set
    if len(claimants) > 1:
        _refuse(label, node_id, [node_id] * len(claimants),
                shape="duplicate-id")
    if addressing:
        # ⛔ `include_url=True` for BOTH sides (#15702 slice 2): the resolver's
        # target OR-set gained `Source.url`, so a collision the source side was
        # checked for is now reachable on the target side too.
        idents = _endpoint_idents(g, node_id, include_url=True)
        if len(idents) > 1:
            _refuse(label, node_id, sorted(idents),
                    shape="endpoint-collision")
    return node_id


def display_holder_ids(candidate_ids) -> list:
    """Human/log ids for a refused holder set — an id-less holder is named.

    Public so every refusal site (the resolver, ``assembly``, the onboarding
    seed) records the SAME evidence: a bare ``if c`` filter would drop the
    id-less holder that made the read ambiguous in the first place.
    """
    return [c if c is not None else "<id-less>" for c in candidate_ids]


def is_ambiguous(holders) -> bool:
    """Would a create on this holder set REFUSE? — THE ONE predicate (#9876).

    ``holders`` is the row list the READER produced, id-less LIVE rows INCLUDED
    (a name held by one id-carrying and one id-less entity is still TWO
    holders). Extracted so the refusal sites and the non-fatal PROBES that must
    predict them cannot answer differently — the threshold ``len(holders) > 1``
    used to be spelled inline in :func:`refuse_if_ambiguous` only, and a second
    site re-deriving it is exactly the drift #9876 closed.

    ⛔ ONE predicate is not ONE reader: the threshold is shared here, but the
    QUESTION also includes *which holders were read*. Every refusal and every
    probe of one must therefore go through ``_live_holders_same_entity`` (the
    raw + folded arm over ``name`` and ``canonical_name``) — a caller that pairs
    this threshold with a narrower read (``live_name_holder_ids``) answers a
    different question and lands in the drift this function exists to close
    (see :func:`ambiguous_holder_ids`).
    """
    return len(holders) > 1


def ambiguous_holder_ids(g, label: str, name: str) -> list[str]:
    """The holder ids a create on ``(label, name)`` would REFUSE on — else ``[]``.

    The NON-RAISING, NON-RECORDING twin of :func:`refuse_ambiguous_create`, for
    a caller that has to decide whether to AVOID a refusal rather than make one.
    ``#12060``'s kind guard needs exactly that: it moves the write to the OTHER
    entity label, where two live carriers of the name — perfectly legal on the
    label the caller chose — would turn the guard's own redirect into the
    refusal the feature exists to prevent. It reads, decides nothing, and
    records nothing (there was no refusal to record), and it asks
    :func:`is_ambiguous` for the threshold.

    ⛔ THE SAME TWO READS THE DOOR MAKES — ``_live_holders_same_entity``, the
    raw arm then the FOLDED one, over ``name`` AND ``canonical_name``. This
    function shipped reading only :func:`live_name_holder_ids` (``name`` alone,
    no folded arm), which is NARROWER than both the door and this function's own
    twin: two legacy carriers — one under the folded spelling, or one holding
    the name as ``canonical_name`` — read as unambiguous here and then raise
    ``AmbiguousEntityName`` at the door, i.e. the redirect invented exactly the
    refusal it probes to avoid (measured: ``intent="as_declared"`` lands while
    the same write with the guard ON raises). The probe is only a twin if it
    asks the door's question, so it asks it through the door's helper; the
    threshold stays :func:`is_ambiguous`.
    """
    holders, _props = _live_holders_same_entity(g, label, name)
    return display_holder_ids(holders) if is_ambiguous(holders) else []


def refuse_if_ambiguous(label: str, name: str, holders) -> None:
    """Refuse a CREATE whose name 2+ LIVE entities hold — records and raises.

    ⛔ THE ONE REFUSAL PREDICATE (#9876 review, this head). ``holders`` is the
    row list the READER produced — today :func:`_live_holders_same_entity`
    (``name`` AND ``canonical_name``, plus the folded spelling), i.e. exactly the
    rows :func:`resolve_or_mint` refuses on; it is NOT the narrower
    :func:`live_name_holder_ids` list, and this docstring said it was until the
    #12060 round-5 review read the two call sites (id-less LIVE rows INCLUDED,
    per that reader's own contract), and ``len(holders) > 1`` is the create's
    route-then-refuse (R8) threshold. Two sites ask it and both call here, so
    they cannot answer differently:

    * :func:`resolve_or_mint` — the write door, which already holds the rows;
    * :func:`refuse_ambiguous_create` — the READ-ONLY pre-flight probe a
      caller runs before its first write (``hosted_api``'s commit path), so
      the refusal it predicts is byte-identical to the one the door raises.

    Recording BEFORE raising keeps the R8 evidence (the non-folded entry) even
    though the caller catches the exception — and it is why a pre-flight probe
    that short-circuits the door does not silently lose the record.
    """
    if is_ambiguous(holders):
        _refuse(label, name, display_holder_ids(holders))


def refuse_ambiguous_create(g, label: str, name: str) -> None:
    """The **read-only** pre-flight twin of :func:`resolve_or_mint`'s refusal.

    Same predicate, same evidence, the SAME two reads the door makes (the raw arm
    then the folded arm — ``_live_holders_same_entity``) — no lock, no mint, no
    write:
    a caller that must refuse an ambiguous create BEFORE its first write (the
    hosted commit path, where the create lands at step 6 of the write phase and
    everything before it has already been journaled) probes here instead of
    re-deriving "is this name doubly held?". Re-deriving it is how the two
    answers drift: the count that refuses is LIVE ROWS, id-less included.

    Raises :class:`AmbiguousEntityName` after recording the non-folded entry;
    returns ``None`` when the create would proceed (0 or 1 live holder — a
    terminal holder does not block a create, R5).
    """
    # ⛔ The FOLDED spelling is part of the question (review F1) — the write
    # consults it, so the probe must too or the two disagree. Same helper, same
    # evidence, one answer.
    holders, _props = _live_holders_same_entity(g, label, name)
    refuse_if_ambiguous(label, name, holders)


class UnaddressableEntityName(ValueError):
    """A name resolves to exactly ONE live holder that carries **no id**.

    Unambiguous but unaddressable by an id-keyed read: every post-#3590 write
    path mints an id, so an id-less holder is legacy/raw. Refuse loudly (with a
    recorded non-folded entry) rather than return a vacuous/empty value that is
    indistinguishable from "no data".
    """

    def __init__(self, label: str, name: str):
        self.label = label
        self.name = name
        super().__init__(
            f"{label} {name!r} resolves to exactly one live holder with no id — "
            f"unaddressable by an id-keyed read; refusing (#3633)")


def _record_unaddressable(label: str, name: str) -> None:
    """Record the non-folded entry, then refuse an id-less single holder."""
    record_non_folded(label, name, ["<id-less>"], shape="unaddressable-name")
    raise UnaddressableEntityName(label, name)


def _record_if_any_holder(g, label: str, value: str,
                          case_insensitive_name: bool,
                          *, predicate: str | None = None,
                          name_props: tuple = ("name",),
                          also: tuple = (),
                          alias_of: tuple = (),
                          canonical_also: tuple = ()) -> None:
    """Record a ``no-live-holder`` refusal iff ``value`` has ANY holder.

    Called only on the resolver's "no live holder" path: a name with at least
    one (necessarily terminal) holder is D2's refused terminal-only reference;
    a name with NO holder is simply absent and must NOT be recorded.

    ``also``/``alias_of`` widen the probe to the same spellings the NAME arm
    resolved over (#12120), so the recorded evidence names every holder the
    resolution actually considered.
    """
    if predicate is None:
        holders = all_name_holder_ids(
            g, label, value, case_insensitive=case_insensitive_name,
            name_props=name_props, also=also, alias_of=alias_of,
            canonical_also=canonical_also)
    else:
        holders = [r[0] for r in g.query(
            f"MATCH (n) WHERE {predicate} "
            f"AND {_name_predicate(case_insensitive_name, name_props)} "
            "RETURN n.id",
            params={"name": value}).result_set]
    if holders:
        record_non_folded(label, value, display_holder_ids(holders),
                          shape="no-live-holder")


def resolve_entity_id(g, label: str, value: str | None, *,
                      case_insensitive_name: bool = False,
                      addressing: str | None = None,
                      name_props: tuple = ("name",),
                      record_misses: bool = True,
                      also: tuple = (),
                      alias_of: tuple = (),
                      canonical_also: tuple = (),
                      live_only: bool = True) -> str | None:
    """Route-then-refuse: the single live id for an id-or-name coordinate.

    Exact id match wins (returned regardless of status — an id is unambiguous
    even when its carrier is terminal; if two nodes CLAIM one id, that is
    corruption and refuses). Otherwise a NAME is resolved over live holders:
    exactly one -> its id (verified to be uniquely claimed); none live ->
    ``None`` (a TERMINAL-only holder is refused per D2 and recorded as a
    ``no-live-holder`` non-folded entry, so it is distinguishable from a
    genuinely absent name); **two or more live -> refuse**
    (:class:`AmbiguousEntityName`, non-folded entry recorded).

    ``addressing`` (``ADDRESSING_SOURCE`` / ``ADDRESSING_TARGET``) makes the
    uniqueness check cover the CALLER's full endpoint-resolution space (see
    :func:`_endpoint_idents`).

    ``record_misses=False`` (review N6/N1): a SPECULATIVE probe — one the caller
    will retry with another spelling — must not leave a refusal in the R8 record
    (neither the `no-live-holder` shape nor the `unaddressable` one; an AMBIGUOUS
    lookup still RAISES, it just records nothing, so suppressing the record can
    never turn a refusal into "no holder"). Without it a *successful* folded resolve recorded a phantom
    refusal for the spelling that did not hit, inflating the refused-event set
    with an event that did not happen.

    ``name_props`` names the properties the NAME arm matches (default
    ``("name",)``). A caller whose coordinate may be spelled by a deprecated
    alias (``belief_timeline``'s ``canonical_name``) passes the wider set so the
    holder count — and therefore the refusal — is taken over the SAME key space
    the read used to union, instead of re-implementing a second resolution.

    ``also``/``alias_of`` (#12120) widen the same NAME arm to more SPELLINGS of
    one entity's key — the folded form, and the variants a non-destructive merge
    recorded in ``aliases``. A caller whose write path resolves the folded union
    (``resolve_or_mint``) must pass them here, or its READ enumerates a narrower
    key space than the write and describes a different node. Every guarantee of
    this resolver — the duplicate-id claimant check, the ambiguity refusal
    (recorded before raising), the terminal-only ``no-live-holder`` record — is
    taken over the widened key space, which is why a caller should use THIS
    instead of a bare holder read.

    ``live_only=False`` (#13034) is the by-name arm of design §6: the NAME arm
    stops applying the currency predicate, so a caller that must address a
    record WHATEVER STATE IT IS IN — the position axis reading or moving a
    closed object's stage — can reach it. It is not a currency decision for a
    read surface: those apply the predicate to the ROWS they serve, never to the
    coordinate they are asked about.
    """
    if value is None:
        return None
    _require_identity_label(label)
    by_id = g.query(
        f"MATCH (n:{label} {{id:$value}}) RETURN n.id",
        params={"value": value}).result_set
    id_hits = [r[0] for r in by_id if r[0]]
    if len(id_hits) > 1:
        # Two nodes claiming one id is raw corruption, never a resolvable read.
        _refuse(label, value, id_hits, shape="duplicate-id")
    if id_hits:
        if addressing:
            return _require_unique_id(g, label, id_hits[0],
                                      addressing=addressing)
        return id_hits[0]
    # ⛔ A MERGED-AWAY carrier is not an independent holder (#12047 review F2,
    # COMPLETED in round 8): the collapse must run UNCONDITIONALLY. Gating it on
    # `len(by_name) > 1` fixed only the EXACT-TWIN merge — where both nodes keep
    # the same raw name, so the read returns two rows. For a VARIANT-spelling
    # merge (the fuzzy band, i.e. most of the queue) the retired carrier is the
    # only row matching its own raw name: `len == 1`, the gate never fired, and
    # this returned the CARRIER while `resolve_or_mint` hopped to the survivor —
    # so a write that resolves by name (an approval's approver, a `roleHolder`)
    # landed on the retired node and the survivor never saw it. A single holder
    # collapses to its own survivor, so the ambiguity refusal is unchanged.
    by_name = _collapse_resolved_holders(
        g, label,
        live_name_holder_ids(g, label, value,
                             case_insensitive=case_insensitive_name,
                             name_props=name_props, also=also,
                             alias_of=alias_of, canonical_also=canonical_also,
                             live_only=live_only))
    if len(by_name) > 1:
        # ⛔ `record_misses=False` suppresses the RECORD, never the refusal: an
        # ambiguous lookup is a real answer, and returning None would let a
        # speculative probe read "two live carriers" as "no holder" and let the
        # folded retry silently pick one (#12047 review N6/N1 boundary).
        if record_misses:
            _refuse(label, value, display_holder_ids(by_name))
        raise AmbiguousEntityName(label, value, display_holder_ids(by_name))
    if by_name:
        if by_name[0] is None:
            if record_misses:
                _record_unaddressable(label, value)
            return None
        return _require_unique_id(g, label, by_name[0], addressing=addressing)
    # No LIVE holder. D2's ``single_terminal_holder_reference`` vector refuses
    # a terminal-only reference (a resolver must never hand a caller a terminal
    # id). Record it so "the holder is terminal" is distinguishable from "no
    # such name" — both return None, but only one is a refusal (#3633 §B.1).
    if record_misses:
        _record_if_any_holder(g, label, value, case_insensitive_name,
                              name_props=name_props, also=also,
                              alias_of=alias_of, canonical_also=canonical_also)
    return None


def resolve_entity_id_same_entity(g, label: str, value: str | None, *,
                                  addressing: str | None = None,
                                  record_misses: bool = True,
                                  case_insensitive_name: bool = False,
                                  live_only: bool = True) -> str | None:
    """``resolve_entity_id`` over the WRITER's folded union — one call, one key space.

    #12120: the write path (:func:`resolve_or_mint`) resolves ``name`` ·
    ``canonical_name`` · ``aliases``, over the raw AND the folded spelling. A
    reader that calls the raw resolver is enumerating a narrower key space and
    can describe a different node — and, in the ``docs_miner`` case, mint a twin
    beside a fold-only holder.

    ⛔ Do NOT hand-roll this as a bare holder read: that is how ``docs_miner``
    lost :func:`_require_unique_id`'s duplicate-id claimant check and the R8
    evidence record for an ambiguous name (#12120 V-GATE finding 4). This keeps
    every guarantee of the raw resolver, over the widened space.

    A caller that needs the matched NODES rather than one id (attach to every
    carrier; reach an id-less stub) uses :func:`name_key_space_same_entity` —
    the props-returning twin over the SAME arms. Neither should ever be
    re-spelled at a call site.
    """
    folded = normalize_entity_name(value) if value else ""
    if not folded:
        return resolve_entity_id(g, label, value, addressing=addressing,
                                 record_misses=record_misses,
                                 case_insensitive_name=case_insensitive_name,
                                 live_only=live_only)
    legacy = _pre_17487_fold(value) if value else ""
    return resolve_entity_id(
        g, label, value, addressing=addressing, record_misses=record_misses,
        case_insensitive_name=case_insensitive_name,
        name_props=("name", "canonical_name"), also=(folded,),
        alias_of=(folded,),
        canonical_also=((legacy,) if legacy and legacy != folded else ()),
        live_only=live_only)


#: A document is a ``:Source`` carrying ``documentKind`` (D10, ONTOLOGY v3.15
#: §4.4); the pre-D10 ``:Document`` label is retired.
_DOCUMENT_PREDICATE = "(n:Object OR (n:Source AND n.documentKind IS NOT NULL))"


def resolve_document_target_id(g, value: str | None) -> str | None:
    """Route-then-refuse for an Object **or** document Source coordinate.

    The candidate space is the one ``file_human_approval`` has always probed:
    an ``Object``, or a ``Source`` carrying ``documentKind``. ``url`` is a legal
    coordinate on EITHER (``create_object(..., url=...)`` stores it on an
    Object), so the url arm probes the whole predicate, not just ``Source``.
    Precedence is id > url > name — the two exact identifiers first (an id is
    unambiguous; a document's ``url`` is its identity key), the natural key
    last. A name/url held by two or more live candidates, or an id claimed by
    two nodes, refuses rather than unioning. A resolved id is then verified
    unique across the CALLER's addressing space (``ADDRESSING_LABELS``), since
    the id-keyed write keeps the first label match.

    Returns the resolved node's ``id``, or ``None`` when nothing matches.
    """
    if value is None:
        return None
    id_rows = g.query(
        f"MATCH (n) WHERE {_DOCUMENT_PREDICATE} AND n.id = $value "
        "RETURN n.id",
        params={"value": value}).result_set
    id_hits = [r[0] for r in id_rows if r[0]]
    if len(id_hits) > 1:
        _refuse("Object|document-Source", value, id_hits,
                shape="duplicate-id")
    if id_hits:
        return _require_unique_id(
            g, "Object", id_hits[0], addressing=ADDRESSING_TARGET,
            claimant_predicate=_DOCUMENT_PREDICATE)
    url_rows = g.query(
        f"MATCH (n) WHERE {_DOCUMENT_PREDICATE} AND n.url = $value "
        "RETURN n.id, n.url",
        params={"value": value}).result_set
    # Holder-count refusal first (two candidates sharing a url is ambiguity,
    # not a pick), then addressability: a node carrying a ``url`` but NO ``id``
    # has no id for an id-keyed write to address — `create_edge`'s TARGET OR-set
    # is id|eventId only (`projection/edges.py`), so returning its url would
    # make `file_human_approval` report success while silently dropping the
    # `uses` edge. That is the "vacuous value indistinguishable from no data"
    # this module refuses.
    if len(url_rows) > 1:
        _refuse("Object|document-Source", value,
                display_holder_ids([r[0] for r in url_rows]))
    if url_rows:
        if url_rows[0][0] is None:
            _record_unaddressable("Object|document-Source", value)
        return _require_unique_id(
            g, "Object", url_rows[0][0], addressing=ADDRESSING_TARGET,
            claimant_predicate=_DOCUMENT_PREDICATE)
    name_rows = g.query(
        f"MATCH (n) WHERE {_DOCUMENT_PREDICATE} "
        f"AND {_name_predicate(False)} "
        f"AND {_terminal_excluded('n.status')} "
        "RETURN n.id",
        params={"name": value}).result_set
    # Holder-count refusal (a None entry is an id-less live holder).
    name_hits = [r[0] for r in name_rows]
    if len(name_hits) > 1:
        _refuse("Object|document-Source", value,
                display_holder_ids(name_hits))
    if name_hits:
        if name_hits[0] is None:
            _record_unaddressable("Object|document-Source", value)
        return _require_unique_id(
            g, "Object", name_hits[0], addressing=ADDRESSING_TARGET,
            claimant_predicate=_DOCUMENT_PREDICATE)
    # Same D2 refusal as the label resolver: a terminal-only holder is refused
    # and recorded, so it is distinguishable from an absent name.
    _record_if_any_holder(g, "Object|document-Source", value, False,
                          predicate=_DOCUMENT_PREDICATE)
    return None
