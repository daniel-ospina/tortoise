"""Entity CRUD handlers for FalkorProjection — Point, Subject, Object, Document, Event, Source.

#2490 rebuild-decay note (APPLIED, then MOVED by #2884 A3): the terminalizing
folds must decay the claim's belief (``decay_clause('n')``) or INVALIDATED /
SUPERSEDED claims resurrect their frozen posterior post-rebuild (the ghost
class #2490 eliminates). Both decays now fold INLINE in pass-1b via
``_decay_point_belief`` — at the event's own journal seq — rather than riding
``_fold_point_invalidated`` / ``_fold_point_superseded``: those run in the
trailing sweep AFTER the whole pass-1b loop, so a decay applied there
clobbered every later inline belief writer (replay != live). The two folds
below own the status/flag/stamp/CORRECTS half only.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from operator import methodcaller
from typing import Any, NamedTuple
from uuid import uuid4

from tortoise.ep_visibility import internal_ep_props_to_strip

# #2795: cycle-free helper (tortoise/ids.py is stdlib-only). sdk.py imports
# projection at module top, so the sdk-private `_content_hash` is NOT
# importable here.
# #7936: the same leaf supplies the CANONICAL entity id for a `(label, name)` —
# the name stubs this file mints must carry the identity the entity path
# registers, or a node's IDENTITY is not a pure function of the journal (a
# random stub id moved on every replay) and the reference fold cannot model
# the stub at all.
from tortoise.ids import content_hash as _content_hash
from tortoise.live import (
    decay_clause,  # #2490: rebuild folds decay terminal posteriors
    epistemic_disjunction,  # #5380: the target-position widening
    epistemic_label_queries,  # #7853: id-anchored reads sweep labels, one query per label
)

# #2782: the money value's declared sibling fields. `tortoise/money.py` is a
# stdlib-only leaf, so this import cannot cycle — and declaring them from the
# ONE constant keeps the projection's declared set from drifting away from the
# shape `money_props` builds (a field added there is declared here by
# construction). #11915: the same rule for the percent shape — one declared
# set per shape, single-sourced from its own module.
from tortoise.money import MONEY_VALUE_FIELDS

# The store's NUMERIC domain (INT64 / non-finite reject) — a leaf module, so
# this cannot cycle. `_annotator_value_ok` answers the shape + `#7369`
# parameter-parse half; the numeric axis is added to BOTH questions (write and
# comparison — `_store_holds_prop_value`), because a value the domain alters or
# refuses is not held as stated: FalkorDB 4.16–4.20 CLAMPS an int outside INT64
# while FalkorDB 6.x REFUSES it at parameter parse, so writing it would abort a
# replay after the wipe on 6.x and comparing it would report a divergence no
# journal value can explain.
from tortoise.numeric_domain import numeric_alteration_reason
from tortoise.percent import PERCENT_VALUE_FIELDS

# #7719: the SHARED terminalizer-miss classifier and the non-folded recorder.
# ``nonfolded`` is a stdlib-only leaf module, so this import cannot cycle.
from tortoise.projection.nonfolded import (
    SHAPE_EDGE_MESSAGE_UNREPLAYED,
    classify_terminalizer_miss,
    record_non_folded,
)
from tortoise.quantity import QUANTITY_VALUE_FIELDS
from tortoise.skos_kind_resolver import kind_alias_spellings
from tortoise.source_identity import (
    SourceEditIdentity,
    SourceKey,
    _SourceDelivery,
    deterministic_source_id,
    normalize_source_url,
    resolve_source,
    session_delivery_tokens,
    session_edit_identity,
)

# #8933: the identifier ALIAS derivation shares ONE implementation with the
# query path (`tortoise/sparse.py` is stdlib-only + env_truthy, so this cannot
# cycle). Deriving the write-side alias from anywhere else is how the two
# halves of the mechanism drift and every identifier query silently returns
# nothing — the ruling's load-bearing invariant.
from tortoise.sparse import (
    MAX_ALIASES_PER_POINT,
    identifier_aliases,
    identifier_tokens_enabled,
    index_text,
)
from tortoise.vector_write import (
    clear_embedding,
    clear_stale_embedding,
    clear_then_set_prefix,
    set_embedding_clause,
)

logger = logging.getLogger(__name__)


def _defer_derived_embedding_allowed(text: object) -> bool:
    """#16529: can this DERIVED text be deferred to the async write queue?

    Mirrors the two guards `encode_for_row` applies before encoding — the
    `#5008` EMBED gate and the replay-window suppression — so a deferred encode
    never writes a vector the synchronous seam would refuse and a replay stays
    deterministic. Arms only when ``TORTOISE_EMBED_WRITE_ASYNC=1`` (the default
    is OFF, leaving every write path synchronous). A failed check is answered
    ``False`` (fail-closed: keep the synchronous encode).
    """
    if not (isinstance(text, str) and text):
        return False
    try:
        from tortoise import embed_seam
        from tortoise.embeddings import embed_gate_allows

        if not embed_seam.resolve_write_async_enabled():
            return False
        if not embed_gate_allows(text):
            return False
        from tortoise.projection import replay_window_open

        return not replay_window_open()
    except Exception:
        return False


def _submit_deferred_entity_embedding(
        proj: object, *, label: str, key_value: str, text: str,
        width: int | None, label_kind: str, generation: int) -> bool:
    """#16529: queue a derived entity vector AFTER the node's MERGE.

    Submits only after the node exists, so the deferred ``MATCH (n:Label ...)``
    the worker runs finds it. ``generation`` is the write token the fold claimed
    BEFORE its clear/MERGE (via :func:`deferred_generation`), so a newer write
    makes this item skip at landing. The callback lands the vector through the
    canonical writer under the caller's write scope, and RAISES on an empty or
    width-dropped vector so the queue counts it as ``failed`` (with the repair
    hint) instead of ``completed``.

    Returns ``True`` only when the queue accepted the item (its callbacks then
    own releasing the generation ref). On ``False`` the ref is KEPT: the fold's
    synchronous fallback uses the same token and releases it. A submit-time
    ``on_decline`` (queue full/stopped) also keeps the ref for that fallback; an
    ACCEPTED item's later decline releases it.
    """
    from tortoise import embed_seam
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        release_deferred_generation,
    )
    from tortoise.embeddings import _degrade_to_width
    from tortoise.projection import _CACHE_WRITE_AUTHORIZED

    graph = getattr(proj, "g", None)
    if graph is None:
        return False
    scope_reason = _CACHE_WRITE_AUTHORIZED.get() or "derived-entity-fold"
    # The generation ref is released exactly once: when the accepted deferred
    # landing runs, or when an accepted item is declined (possibly before the
    # submitter observes acceptance). A submit-time decline is answered by the
    # fold's synchronous fallback, which owns the release; the accept/decline
    # handoff is checked under a lock so a fast worker decline cannot leak it.
    released: list[bool] = [False]
    state: dict[str, object] = {"accepted": None, "early_decline": False}
    state_lock = threading.Lock()

    def _release_once() -> None:
        if released[0]:
            return
        released[0] = True
        release_deferred_generation(label, key_value, generation=generation)

    def _on_vectors(rows) -> None:
        try:
            if not rows:
                raise ValueError(
                    f"deferred {label} embed produced no vector for {key_value}")
            vec = _degrade_to_width([list(rows[0])], width)[0]
            if not vec:
                raise ValueError(
                    f"deferred {label} vector dropped by store width guard "
                    f"(#4280)")
            apply_deferred_embedding(
                graph, label=label, key_value=key_value, vector=list(vec),
                generation=generation, scope_reason=scope_reason)
        finally:
            _release_once()

    def _on_decline(_reason: str) -> None:
        with state_lock:
            accepted_now = state["accepted"]
            if accepted_now is None:
                state["early_decline"] = True
                release_now = False
            elif accepted_now is True:
                release_now = True
            else:      # submit-time decline: the fold fallback owns the ref
                release_now = False
        if release_now:
            _release_once()

    accepted = embed_seam.submit_write_async(
        [text], on_vectors=_on_vectors, on_decline=_on_decline,
        label=label_kind)
    with state_lock:
        state["accepted"] = accepted
        # A worker that declined the accepted item before we observed the
        # acceptance must release now; the fold will treat it as accepted.
        release_now = bool(accepted) and bool(state["early_decline"])
    if release_now:
        _release_once()
    return accepted


def _derived_mirror_required(entity_type: str, *,
                             require_substantive: bool = False) -> bool:
    """Must this fold still write the GRAPH copy of the derived vector? (#13610)

    One question, asked through ONE function, and the answer is ``True`` in every
    unknown: an unarmed deployment, an unresolvable DSN, no tenant scope on this
    request, a label nobody has verified, and an unimportable `record_vector` all
    keep the graph write. Writing the mirror costs storage; skipping it on a guess
    costs the row, and a row in neither store is the one outcome `#11395`
    `6956793300` forbids.

    ⛔ NOT A SECOND PREDICATE. `record_vector.mirror_required` owns the decision
    (and `record_vector.coverage` owns the count behind it); this only keeps the
    fold from crashing if the record's arming module cannot be imported, which is
    a WRITE-path fault and must never take a write down.

    ⛔ AND THIS GUARDS THE **DERIVED** ENTITY VECTORS, PLUS THE `:Point` MIRROR AT THE TWO
    WRITERS WHERE THAT COPY IS REDUNDANT (#13971). A `:Point`'s vector IS record truth
    (`#5004`), and the test that decides which writers ask is **"is this copy the redundant
    one?"**: `sdk::_update_entity` and `hosted_backup.restore_graph` both stop when
    coverage measures true, because the graph property is unread (`#13330` retired the
    in-graph `:Point` index) and re-writing it would undo a strip (`#13610` option 2's
    "write it back on the next call" race).

    ⚠️ AND WHY THE LABEL AGGREGATE IS STILL PART OF THE TEST FOR THESE TWO DOORS, WHEN IT
    IS EXACTLY THE TEST THAT WAS WRONG FOR THE TWO WRITERS `#14552` TOOK OFF IT (#13971
    review, P2) — because for `:Point` since `#13971` the aggregate is no longer ALONE.
    Both doors ask the ROW question for a `:Point` id too, and the aggregate answer is only
    the first of three conjuncts. ⛔ SCOPE, so this is not read as a claim about the other
    four labels: `Object`/`Subject`/`Event`/`Source` are still aggregate-only on both
    doors, and the graph-only-id risk that comes with that is `#13632` part 3 (the contract
    compares SIZES, so it cannot prove membership):

      * `sdk::_update_entity` is a caller-prop write on the ENTITY path, and it sets the
        property with `SET n += $p` — so an EXISTING graph vector survives a pop untouched;
        it now asks `require_substantive=True` on both `:Point` types AND
        `_record_holds_point_vector(id_val)` before popping.
      * `hosted_backup.restore_graph` targets a graph whose record is the same graph (that
        is the premise of a DR restore, and it refuses a non-empty target); it takes ONE
        bounded `record_read.point_vector_keys` read for the dump's `:Point` ids and pops
        only where the node's id is in that answer.

    ⛔ WHAT THE AGGREGATE DOES NOT BOUND IS A GRAPH-ONLY `:Point` ID, and since `#13971`
    neither door acts on the aggregate alone. On the restore door that shape is
    `CREATE (n:{labels}) SET n = $p` into a required-empty graph, so a popped vector has
    no stored value behind it: an id the record has no row for loses its only copy, and
    `#5004` forbids re-encoding it. On the SDK door this door journals no embedding record
    at all (`#4094`), so a popped caller vector reaches NEITHER store while the call still
    returns success. ⚠️ WHAT THE PER-ID ASK PROVES IS NARROWER THAN THAT: it proves the
    record SERVES a vector for THIS id, so a pop cannot leave the row with NO copy
    anywhere — it does NOT make the caller's NEW value land, and on a record-held id a
    replacement vector handed to `update_entity` is still discarded (the record's existing
    value is what survives; pinned at `tests/test_14560_operator_vectors.py`). That
    residual is the `#4094` exemption's, not this ask's, and it is stated rather than
    claimed closed. ⛔ THREE THINGS HOLD/RESTRAIN EACH DOOR now:

      * the `require_substantive` verdict on a TRIVIAL count — because `operator` is no
        longer "held back STRUCTURALLY": `#14560` made the denominator KIND-AWARE, so the
        empty operator slice now verifies (``0 >= 0``, marked ``trivial``), where before
        its denominator was the whole `:Point` label and no count could ever satisfy it; a
        vacuous count may not license an irreversible drop (`record_vector.mirror_verdict`'s
        ``require_substantive``, `#13798`'s marker);
      * the substantively-verified `point` and `operator` aggregates themselves;
      * the PER-ID ask — `record_read.point_vector_keys`, "does the record SERVE a vector
        for THIS id" — which is the row evidence an aggregate cannot supply.

    The per-id ask this paragraph used to leave as `#13971`'s remaining work LANDED in
    `#14552` (`record_read.point_vector_keys`, read by
    `projection::_rebuild_all_replay`), and `#13971` wired the SAME ask into the two
    `:Point` doors that still acted on the aggregate: the restore door asks it once for the
    dump's ids and keeps an id it does not hold, and the SDK door asks it for the id it is
    writing. ⛔ SO A `:Point` DROP NOW NEEDS ALL THREE, and NOTHING looser: a SUBSTANTIVE
    `point` verdict, a SUBSTANTIVE `operator` verdict, and a record answer that holds THIS
    row. `require_substantive` is not a redundant belt on the per-ID ask — on a deployment
    whose operator slice is structurally empty the pair is TRIVIAL (``0 >= 0``), so the door
    answers keep at that conjunct and the per-ID ask is never reached. Both doors therefore
    still refuse to drop on that deployment, deliberately: the copy it would delete is one
    `#5004` forbids re-encoding.

    ⛔ TWO `:Point` DECLARED WRITERS ASK PER ROW RATHER THAN ONLY PER LABEL (`#14552`, on
    `#13971` review P1's finding), IN TWO DIFFERENT SHAPES — and conflating them is how a lane
    concludes the CAPTURE is protected by a per-turn record read, which it is NOT. On their
    lanes the copy is NOT redundant unless the record holds that specific row:
    `sdk::_write_capture_turns` writes the graph batch on exactly the lanes where the record
    cannot hold the turn (no journal, no tenant, an open connect breaker, or a record write
    that REFUSED it), and `projection::_rebuild_all_replay` restores a snapshot vector only
    for ids the journal wrote none for. Gating either on the label aggregate ALONE put those
    vectors in NEITHER store, so neither does — but each asks in its own shape:

      * the PASS-1B SNAPSHOT RESTORE asks the RECORD per id — `record_read.point_vector_keys`,
        "do you SERVE a vector for THIS id" — and only when it answers yes,
        `mirror_required("point")` (a LABEL predicate, asked about the id the record
        answered);
      * the CAPTURE asks the LABEL predicate per ROW, on the lane where
        `record_writer.record_holds_turns(...)` (a DEPLOYMENT predicate, not a per-turn one)
        says the record is expected to hold the turns, and RE-ATTACHES the vector per turn
        for any turn the record then REFUSES. It has NO per-turn record read, and does not
        need one: on that lane the graph batch does not run, so the blank is only observable
        through the rescue — which re-attaches.

    `tools/strip_graph_entity_vectors.py`'s census is therefore EMPTY for `:Point` — the
    writer arm no longer refuses it.

    ⛔ AND THE JOURNAL FOLD IS THE ONE `:Point` WRITER THAT DOES NOT ASK, and it is OUTSIDE that
    declared population, and still must not ask: `_upsert_point_props`
    is the journal's own record truth — its vector is what makes
    `derived == replay(journal)` hold, and `MIRROR_RETIRED_LABELS` must not contain `point`
    so that fold keeps writing the dense leg a named fallback.

    ⛔ ``require_substantive`` IS THE DESTRUCTIVE CALLER'S FORM (`#14560`), and the TWO
    destructive doors pass it (`sdk::_update_entity` and `hosted_backup.restore_graph`): a
    TRIVIAL coverage verdict — the count compared two zeroes (`#13798`) — is not evidence
    about any row, and a dropped vector cannot be re-encoded (`#5004`). Before this flag,
    `:Point` was protected on the restore door by an ACCIDENT rather than by a rule:
    `operator`'s denominator was its parent `:Point` label, so the `operator` conjunct
    could never answer stop. `#14560` made the denominator kind-aware (the operator slice is
    now satisfiable, which is what lets `:Point`'s strip gate open) and that accident went
    with it — so the doors ask for evidence instead of inheriting a blocked comparison.
    `#13971` closed the remaining per-ID gap those doors had: a vector for an id the record
    holds no row for is now KEPT, because both doors ask `point_vector_keys` about the row.

    ⛔ IT IS ALSO THE ASK FOR THE WRITERS OUTSIDE THIS MODULE (#13626), and that is
    why it is imported rather than re-spelled: `sdk::_update_entity`,
    `sdk::_event_raw_write_door`, `sdk::_session_event_write`,
    `sdk::_embedding_repair_attempt`, `sdk::_ingest_corpus`,
    `session_indexer::main` and `hosted_backup::restore_graph` all write the same
    derived `embedding` property, so each must ask the SAME predicate — the one
    `record_vector.mirror_required` owns — and each has the same reason to survive an
    unreadable gate rather than take its write down. A second spelling in each of
    those modules would be a second predicate, and `#13610` forbids exactly that.
    """
    try:
        from tortoise.record_vector import mirror_required

        return bool(mirror_required(entity_type,
                                    require_substantive=require_substantive))
    except Exception:  # noqa: BLE001, RUF100 — unarmed is the safe answer
        logger.debug(
            "#13610: the dense cutover's arming predicate could not be read — "
            "keeping the graph copy of the `%s` vector", entity_type,
            exc_info=True)
        return True


#: ⛔ The fold's MERGE-key decision used to live here: ``_name_holder_count``
#: counted every carrier of a name (any status) so ``_upsert_object`` could
#: choose between the ``name`` key (#7369) and the ``id`` key when 2+ carriers
#: shared one name (#8864 — a name ``MERGE`` matched EVERY carrier and the
#: ``ON MATCH`` write stamped ONE id onto ALL of them, so two entities then
#: answered every ``MATCH (n {id:$x})`` read as one).
#:
#: **#3590 removed the branch, and the count with it.** Both labels now MERGE on
#: ``id`` unconditionally, so no write path makes a key decision from a carrier
#: count and the helper had no production caller left. The read-side models that
#: still report same-name coexistence (``journal_epistemic_existence``,
#: ``journal_object_surviving_keys``) build their own ``by_name`` maps from the
#: journal and never called this. The ANY-status vs live-only distinction it
#: documented is preserved where it still decides something:
#: ``entity_identity.all_name_holder_ids`` is the ANY-status probe, and
#: ``live._terminal_excluded`` is the read-side predicate — do not swap them.


# #6239: live's TWO ``PointPromoted`` emitters are both gated on the Point's
# status at the instant they fire, so a replay that re-applies the snapshot's
# ``status='live'`` unconditionally can re-liven a Point live never re-livened:
#
#   * ``sdk.promote_point`` promotes through a ``WHERE n.status = 'draft'`` CAS
#     (the reviewer-gated draft→live door);
#   * the capture auto-promotion's candidate query is
#     ``n.status IS NULL OR n.status = 'draft'``.
#
# ``None`` therefore answers BOTH "the node carries no status" and "the node
# does not exist yet" — the #2256 shape where a ``PointPromoted`` snapshot is
# the node's ONLY durable record and the replay must materialize it live.
_PROMOTE_LEGAL_PRIOR_STATUS: frozenset = frozenset({"draft"})


def promote_status_applies(prior_status) -> bool:
    """#6239: may a ``PointPromoted``'s ``status='live'`` be written over
    ``prior_status``?

    ``True`` only where live itself could have emitted the record — see
    ``_PROMOTE_LEGAL_PRIOR_STATUS``. Anything else (``superseded`` — a supersede
    is status-TERMINAL — ``retracted``, ``archived``, a legacy word, the empty
    string) is a status the promote could not have overwritten live, so the
    record's status write is a NO-OP on every replay engine.

    This is the ONE predicate shared by the graph replay engines
    (``apply()``, ``rebuild_all``'s inline pass and its post-supersede re-fold)
    and by the reference fold (``consistency._fold_journal``), so the promoted
    status cannot drift between them — before #6239 ``rebuild_all`` kept the
    terminal ``superseded`` while the chronological ``apply()`` arm re-livened
    it, and neither engine agreed with the other.

    The rest of the snapshot still folds (content/embedding/…), exactly as
    ``rebuild_all``'s inline pass has always applied it; only the status column
    is withheld.
    """
    return prior_status is None or prior_status in _PROMOTE_LEGAL_PRIOR_STATUS


def gated_promote_payload(p: dict, prior_status) -> dict:
    """``p`` with its ``status`` withheld when
    :func:`promote_status_applies` is False.

    The withheld form is ``{"status": None}``, which the shared Point writer
    reads as ``n.status=coalesce($st, n.status, 'live')`` — i.e. it PRESERVES
    the existing terminal status instead of re-livening it. A copy is returned
    only when something is withheld, so the un-gated path stays byte-identical
    to the pre-#6239 payload.
    """
    if promote_status_applies(prior_status):
        return p
    return {**p, "status": None}


def is_non_operator_payload(payload: dict) -> bool:
    """True when a journal Point payload states its OWN non-operator identity.

    ONE home for that identity, because the record's replay is split across two
    modules: ``_upsert_point_props`` (here) decides what the node IS, and
    ``edges._create_edges`` decides whether to rebuild the canonical reverse
    ``(op)-[:mitigated_by]->(m)``. Two hand-spelled copies of it would drift —
    and did. ``consistency._canonical_point_fields`` spells the same one-line
    rule on the journal side and must keep matching it.

    The polarity is load-bearing. ``not payload.get("is_operator")`` is ALSO
    true when the key is ABSENT, and the EventAPI / extractor / ingest producer
    (``api.py::_point``) emits an ``OperatorAdded`` with no flag at all — that
    form would re-type every generic IMPL operator on the main write path.

    This is the IDENTITY half only. Whether the record also authorises the
    canonical reverse edge is a separate question — see
    ``has_usable_mitigation_strength``.
    """
    return payload.get("is_operator") is False


def has_usable_mitigation_strength(payload: dict) -> bool:
    """True when the payload carries a strength ``mitigate_operator`` could write.

    A mitigation is a NON-operator Point that carries the mitigation's own
    ``mitigation_strength`` and an ``operator`` EDGE descriptor (``#4937``)
    solely so the rebuild fold can restore its ``(m)-[:IMPL]->(op)`` half. The
    descriptor alone does NOT make one: ``EventAPI.add_point(content, prov,
    **fields)`` forwards arbitrary fields, and ``_create_edges`` is the SHARED
    live+replay edge writer, so a low-level producer can attach a descriptor to
    a non-operator point. Minting ``(op)-[:mitigated_by]->(m)`` for such a
    payload dampens that operator by the fallback strength (measured ``w_eff``
    1.0 -> 0.7) — a belief change the producer never asked for.

    Nor is mere PRESENCE enough. The writer's own accepted domain is what the
    fold must mirror, and ``_persist_extra_props`` decides what actually
    reaches the node:

    * a map/list/``None`` strength is dropped by that passthrough (the Point
      layer's ``_POINT_LIST_PROPS`` is EMPTY), so the node ends up with no
      strength and a fabricated edge dampens at the fallback anyway;
    * a non-numeric value is persisted. It used to make
      ``weights.compute_operator_weight`` RAISE on every read of that operator;
      since #6151 that read degrades an unreadable strength to the fallback, so
      the value is merely useless rather than poisonous — but the fold below
      still refuses it, because admitting it would persist a strength nothing
      can ever read.
    * an out-of-band value (``-0.5``, ``5.0``, ``2**62``) is refused by the
      writer's own band check (``sdk.mitigate_operator``: ``if not 0 <=
      strength <= 1: raise ValueError``), so admitting it would authorise a
      dampening at the read-clamped band edge that no record ever asked for —
      a belief change with no writer behind it.

    That band IS the writer's own accepted domain, and the fold mirrors it
    exactly. A ``bool`` is accepted on purpose, because the writer accepts one:
    ``mitigate_operator``'s range check passes for ``False``/``True``,
    ``weights.legacy_strength_grade`` clamps it to the band edge, and the
    node stores it — so refusing it here would silently drop a REAL
    mitigation's edge (measured ``w_eff`` 0.9 live -> 1.0 rebuilt for ``False``).
    Rejecting it belongs at the writer, as its own decision.

    A rejection must also be safe for a corrupt/hand-edited journal, which is
    the input this whole fold exists to tolerate: refusing never raises, so one
    hand-edited record can never abort the rebuild after the wipe. Refusal is
    TOTAL — any exception out of the band comparison is a refusal, not an
    abort, because ``isinstance`` also admits a hostile ``int``/``float``
    SUBCLASS whose comparison methods raise, and ``_create_edges`` is the live
    writer too (``EventAPI.add_point(**fields)`` forwards caller objects).
    Refusal is fail-safe — no edge, no fabricated dampening — so a hand-edited
    record keeps the PRE-#5048 behaviour (no reconstructed edge) rather than
    acquiring a dampening no writer asked for.
    """
    value = payload.get("mitigation_strength")
    if not isinstance(value, (int, float)):
        return False
    # The band check IS the finiteness check, and it must come FIRST. A
    # comparison on an ``int``/``float`` does not convert, so a value past
    # float range (``10**400``) is refused by the comparison itself — no
    # ``OverflowError`` — and ``nan``/``inf`` fail it too. ``math.isfinite``
    # here would be a second, unreachable opinion.
    try:
        # ``bool(...)``: a numpy scalar (``np.True_``) or an ``int`` subclass
        # with a truthy comparison would otherwise leak through this ``-> bool``
        # annotation, and the predicate is used as a value by ``consistency``.
        return bool(0 <= value <= 1)
    except Exception:  # total refusal — see the docstring
        return False


def _terminal_object_statuses() -> list:
    """The canonical Object TERMINAL status list, for a Cypher ``excluded``
    parameter (#3309).

    ONE source of truth: ``commit_ops.OBJECT_TERMINAL_STATUSES``, which is also
    what ``recall_state``'s default view filters on. Imported at call time to
    keep ONE source of truth rather than restating the literal here — the defect
    #3309 fixes. (Cycle-freedom is a property, not the motive: ``commit_ops``
    imports only ``tortoise.live``, which never reaches ``projection``, so there
    is no path back. The supersede fold below does the same import for the same
    reason.)

    Returned as a ``list`` because that is what the engine accepts for an ``IN``
    parameter (a ``frozenset`` reaches it as an unserialisable type).
    """
    from tortoise.commit_ops import OBJECT_TERMINAL_STATUSES

    return list(OBJECT_TERMINAL_STATUSES)


# #2729 review P2: the last successfully compiled set of declared-lifecycle
# kind spellings. `_status_fold_index` fails open (an empty index) when the
# pack registry is unavailable, but an empty index also empties the built-in
# fold's `$declared` ownership guard — so a lifecycle-owning kind would take
# the connector fold again (`github.issue.closed` → `completed`, a status
# outside its declared vocabulary). Retaining the last-good forms keeps the
# OWNERSHIP half through an outage; only the declared folds go silent (the
# registry, their source, is gone), which is the honest degradation.
_LAST_GOOD_KIND_FORMS: frozenset = frozenset()


def _status_fold_index():
    """#2729: the compiled pack-declared fold surface, or an EMPTY index.

    Reads the process pack registry (``domain_loader._get_registry``) at CALL
    time — a function-level import keeps the projection free of a module-level
    cycle, and a registry that is unavailable (packs missing, load degraded)
    yields an empty index so the built-in compatibility folds keep working
    rather than raising on the write/replay hot path.

    Never raises: the fold is a state cache and a pack-resolution failure must
    not take down an event write (the #1930 ponytail contract).

    ⚠️ The EMPTY index is not fully empty: its ``kind_forms`` carries the
    last-good declared-lifecycle spellings (see `_LAST_GOOD_KIND_FORMS`), so
    an outage does not re-open the connector-fold collision for a kind that
    owns its state. What IS lost is the declared folds themselves — they are
    compiled FROM the unavailable registry — and the registry-unavailable
    warn-once is the only signal. A warm process keeps the ownership guard; a
    cold process with no registry cannot know the catalog and degrades to the
    pre-#2729 behaviour.
    """
    global _LAST_GOOD_KIND_FORMS
    from tortoise.status_folds import StatusFoldIndex

    try:
        from tortoise.domain_loader import _get_registry

        reg = _get_registry()
        if reg is None:
            empty = StatusFoldIndex()
            empty.kind_forms = _LAST_GOOD_KIND_FORMS
            return empty
        index = reg.status_fold_index
        _LAST_GOOD_KIND_FORMS = index.kind_forms
        return index
    except Exception as e:  # fail-open: pack resolution never breaks a write
        # Warn-ONCE (#1930): this runs per event, and an unavailable registry
        # must not spam the log on the write/replay hot path.
        from tortoise.pack_registry import _warn_packs_once

        _warn_packs_once(
            ("status-fold-index", "unavailable"),
            "status-fold index unavailable; built-in folds only: %s", e)
        empty = StatusFoldIndex()
        empty.kind_forms = _LAST_GOOD_KIND_FORMS
        return empty


def _emit_fold_violation(target_kind: str, event_kind: str, name: str) -> None:
    """#2729: a declared fold's explicit ``object`` target names no Object.

    The kind's #1934 enforcement level (``warn | retry | block``) is RESOLVED
    and recorded in the violation detail, then reported through the shared
    ``enforcement.emit_violation`` seam. ⚠️ The level does not currently
    CHANGE behaviour: ``emit_violation`` logs every violation at WARNING and
    nothing reads the emitted ``status_fold_unapplied`` code, so ``warn``,
    ``retry`` and ``block`` are identical here. There is no retry loop on the
    projection write path, and the one real retry consumer
    (``kind_classifier``) retries near-miss kind CLASSIFICATION, not a status
    fold — so this is a recorded level, not a routed ladder. Making it
    level-aware (or giving the code a consumer) is a separate change; do not
    describe it here as if the ladder already routes it.

    Fail-open: the reporter never raises into the fold.
    """
    try:
        from tortoise.enforcement import emit_violation, resolve_enforcement

        level = resolve_enforcement(kind=target_kind)
        emit_violation(
            code="status_fold_unapplied",
            kind=target_kind,
            detail=(f"declared fold for event kind {event_kind!r} on Object "
                    f"{name!r} found no Object of kind {target_kind!r} "
                    f"(enforcement={level})"),
        )
    except Exception:  # a report never breaks the fold
        logger.debug("status-fold violation reporting failed", exc_info=True)

# #2894: FalkorDB stores scalars and arbitrarily NESTED arrays of scalars (a
# tuple is encoded as an array); a map/dict-valued property — including an
# array that contains one at any depth — raises on `SET n += $extra`.
# Verified empirically against the docker lane (#2958 review): `[[1, 2], [3, 4]]`,
# `[[[['deep']]]]` and `(1, 2)` are accepted and stored, while `{'k': 1}`,
# `[1, {'a': 1}]`, bytes and sets are rejected. Shared predicate used by every
# `_persist_extra_props` layer (Subject/Object/Document/Event/Source) and by
# the Point open-set writer (#2795).
_PERSISTABLE_SCALAR_TYPES: tuple = (str, bool, int, float)
# Depth cap for the recursive array check — a self-referential structure must
# not recurse without bound (a JSON payload cannot contain one, but the props
# passthrough accepts a plain Python object).
_PERSISTABLE_MAX_DEPTH: int = 32


def _is_persistable_prop_value(value, _depth: int = 0) -> bool:
    """True for values FalkorDB accepts as node properties (#2894, #2795).

    Scalars and arbitrarily nested arrays of scalars (lists AND tuples) are
    stored. Maps/dicts — including any array that contains one, at any depth —
    and bytes/sets are rejected by the engine, so they are filtered before
    the SET rather than crashing it. `bool` is a subclass of `int`, so it is
    covered by `_PERSISTABLE_SCALAR_TYPES`.
    """
    if isinstance(value, _PERSISTABLE_SCALAR_TYPES):
        return True
    if _depth >= _PERSISTABLE_MAX_DEPTH:
        return False
    if isinstance(value, (list, tuple)):
        return all(_is_persistable_prop_value(x, _depth + 1) for x in value)
    return False


def _store_holds_prop_value(value) -> bool:
    """True when the store holds ``value`` EXACTLY as the payload states it.

    ⛔ This is the bar for BOTH questions the `tags` fix asks — *does the writer
    put the property on the node?* (``_stated_tags``, ``_revise_point``) and
    *may the journal's value be compared against the node's?*
    (``consistency._uncarried``) — because the OUTCOME for a value the numeric
    domain refuses is NOT uniform across ENGINE VERSIONS (and a "lane" is not
    an engine identity — ``FalkorProjection.__init__`` redirects a path-based
    projection onto ``TORTOISE_DB_URI`` when that variable is set, so an
    "embedded lane" run can be measuring docker): FalkorDB 4.16–4.20 — the
    embedded ``falkordblite 0.10.0`` build and ``falkordb-server:v4.20.6`` —
    CLAMP a Python ``int`` outside INT64 (the ``numeric_alteration_reason``
    reason says "would be SILENTLY clamped"), while FalkorDB 6.x
    (``falkordb-server:latest``) RAISES ``Failed to parse the value of parameter
    'tags'`` (all measured — #8317 review round 5). Writing it would therefore
    ABORT a ``rebuild_all`` after the wipe on a 6.x engine — the class the
    content and dim
    clauses above refuse to crash on (#325/#3689 review P1) — so a recovery fold
    must contribute NO property for it and a comparison must not compare it.
    "The store holds it exactly as stated" is the only bar safe everywhere,
    which is why the WRITE question is answered here rather than by the
    transport gate alone (#8317 review rounds 3-4).

    On top of the shape allowlist ``_is_persistable_prop_value`` and the write
    gate, the numeric domain is the second test — a value either gate would
    ALTER (or refuse to parse) is carried in a different form than the journal
    states (or not at all), so it must not be written or compared:

      * the ``#7369`` transport gate nulls anything ``_value_ok`` refuses — a
        non-finite float, a NUL/lone-surrogate string, a null inside an array,
        a map/bytes/set;
      * a 4.16–4.20 engine CLAMPS a Python ``int`` outside INT64 (``2**70``
        reads back ``9223372036854775807``) while a 6.x engine refuses to parse
        it (both measured — ``tortoise/numeric_domain.py``), so the journal's
        value is not the graph's either way.

    Callers — ``_stated_tags`` and ``_revise_point`` (the write decision) and
    ``consistency._uncarried`` (the comparison decision) — i.e. the SAME bar for
    both questions, for the engine-divergence reason stated above. Declaring
    "the graph holds the journal's value" for something an engine alters
    (4.16–4.20 clamps it; 6.x refuses it at parameter parse) contradicts the
    graph that was just read — reproduced with a hand-written
    ``PointAdded(tags=[nan])`` and with ``tags=[2**70]``.

    ``_annotator_value_ok`` lives in the package ``__init__`` — this module is
    imported BY that package, so the import is function-local; by the time any
    replay calls this, the package is fully initialised.
    """
    from tortoise.projection import _annotator_value_ok
    return (_annotator_value_ok(value)
            and numeric_alteration_reason("tags", value) is None)


def _stated_tags(payload) -> tuple[bool, object]:
    """``(writes_property, value)`` for a payload's ``tags`` key (#2897).

    The ONE rule for *"the payload states a ``tags`` value this writer must
    apply"* to the Point create/upsert fold (``_upsert_point_props``) and the
    pass-1b boundary report that reads its outcome — never re-spelled at either
    site (#5048).

    A value ``_store_holds_prop_value`` accepts is written VERBATIM (a
    non-list scalar included — live stores one, and only the EDGE half is
    list-only). ``None``/absent, and any value the transport gate refuses (a
    map, a non-finite float, a NUL string) or the numeric domain would alter or
    reject, states NO property. The predicate is the store-EXACTNESS gate the
    comparison also uses, deliberately: a value whose fate is not uniform across
    engine versions (4.16–4.20 CLAMP an over-range int; 6.x refuses it at
    parameter parse) contributes no
    property rather than aborting the rebuild after the wipe (#8317 review
    rounds 3-4). The same gate answers ``_revise_point``'s property clause, so
    the add and edit arms cannot disagree.

    ⚠️ Three corrections to an earlier version of this paragraph, all MEASURED
    on the embedded engine — the helper's ANSWERS were right, its reasoning was
    not, and a wrong reason is what the next lane copies:

      * a create here builds the node from a ``CREATE (n:Point {…})`` property
        MAP; it is ``update_point`` whose write is ``SET n += $props`` (the
        post-CREATE passthrough loop was removed in #2952). The rule is the same
        either way — the payload's value IS the property — but do not attribute
        the create path to ``SET``.
      * ``SET n += {tags: null}`` does NOT "leave the node's own value alone":
        it REMOVES the property. That is why ``None`` is a create-side no-op
        (a fresh node has nothing to remove) while the EDIT path must spell the
        clear explicitly — ``_revise_point`` emits ``n.tags = NULL``.
      * a value the driver cannot send (a dict) is degraded to null by the
        ``#7369`` guard BEFORE dispatch, so live ALSO ends with no property
        (measured: ``update_point(tags={"a": 1})`` → ``'tags' IN keys(n)`` is
        False). Answering ``(False, None)`` here therefore matches live on the
        create path; the edit path's clear is ``_revise_point``'s, which spells
        it explicitly for exactly this case.

    A LIST-only reading was a live/replay divergence, not a safety property: a
    scalar ``tags`` is stored live and the replayed node kept nothing — which
    ``check_consistency`` then reported as a ``tags`` divergence (#8317 review
    P1, reproduced).

    Total, deliberately: this reads a possibly hand-edited journal line, and a
    raise here would abort a replay whose wipe has already run — the recovery
    path's own rule. A non-dict payload, a missing key, a ``None`` and a value
    this store cannot persist all answer ``(False, None)``.
    """
    if not isinstance(payload, dict) or "tags" not in payload:
        return False, None
    value = payload.get("tags")
    if value is None or not _store_holds_prop_value(value):
        return False, None
    return True, value


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _usable_instant(val) -> bool:
    """True when a journal record states an instant a replay may write.

    #5048: an instant read from a record rides as a Cypher parameter, so it
    needs the same ``_writable_id`` gate the ``id`` does — ungated, a corrupt
    line raises ``ResponseError: Property values can only be of primitive
    types`` from inside a replay that has ALREADY wiped the graph, and pass-1b
    has no per-event try/except (measured end-to-end: a ``PointRetracted``
    carrying ``ts={"evil": 1}`` aborted ``rebuild_all`` and left the claim
    LIVE).

    The extra non-empty test is for the FALSEY half: the ``or _now_iso()``
    this replaces treated ``""`` as "no instant stated", so an empty string
    must keep falling back rather than become a written ``updatedAt``.

    ⛔ This is the gate for an INSTANT (``updatedAt``/``ts``), NOT for a WINDOW
    BOUND — see `_storable_bound`, which is the same test minus the falsy half.
    """
    from tortoise.projection import _writable_id
    return bool(val) and _writable_id(val)


def _storable_bound(val) -> bool:
    """True when a journal record states a WINDOW BOUND a replay may write.

    A bound is not an instant, and the difference is the falsy half above. An
    end that names no instant is a LEGAL, STORED end: ``validTo = ""`` /
    ``"TBD"`` reads as END_UNKNOWN (``tortoise/validity.py``, #9202), and the
    write path stores it verbatim. `_usable_instant` answers a different
    question — "may this be written as an ``updatedAt``, or must the fold fall
    back to its clock?" — so gating a BOUND on it DROPPED ``""`` on replay
    while the producer wrote it: ``update_knowledge(p, valid_until="")`` left
    the live node holding the end and the rebuilt node with none, and
    `check_consistency`'s reference fold reported a content divergence that no
    replay could clear (#10053 review).

    The DRIVER half is kept, and for the #5048 reason: a value this store cannot
    hold exactly (`_store_holds_prop_value`, the #8317 bar — a map, a NUL/lone-
    surrogate string, a value an engine would clamp) states no bound rather than
    aborting a replay that has already wiped the graph. ``None`` is "the record
    states no end", which is symmetric-absent with the producer, which writes no
    column for it. The producer writes every OTHER non-None value, and for one
    this store cannot hold it DEFERS to the same bar instead of writing it — the
    #7369 degradation drops the unstorable ``valid_to`` to null before dispatch
    (with a warning) — so the two predicates agree on every value a write can
    land. ⛔ Measured, not assumed (#10053 review's UNVERIFIED item):
    ``update_knowledge(p, valid_until="a\\x00b")`` left LIVE ``validTo=None``,
    ``rebuild_all`` left ``None``, and `check_consistency` answered
    ``divergence=None`` — the producer does NOT raise at the parameter boundary,
    it degrades; the agreement is what this predicate relies on, and
    `tests/test_4282_dated_retraction_durability.py`
    ::test_an_end_the_store_cannot_hold_exactly_never_becomes_a_divergence pins it.
    """
    return val is not None and _store_holds_prop_value(val)


def _journal_instant(ev: dict, key: str = "ts") -> str:
    """The record's instant when it states a usable one, else the writer's
    clock.

    Byte-identical to the ``ev.get(key) or _now_iso()`` it replaces for every
    value that expression accepted AND that `_usable_instant` accepts: a
    truthy, driver-writable **string**. The differing family is the TRUTHY
    values `_usable_instant` rejects — any non-string, a string carrying a NUL
    or lone surrogate, and an ARRAY of primitive strings (which FalkorDB would
    have written, but which is not an instant this schema stores). A FALSY
    value (``""``, ``None``, ``0``) is NOT a difference from the predecessor:
    the replaced expression fell back to the clock for it too. For those the
    difference is between this helper and ``_retract`` (see the NOTE below),
    which is the case this PR turns on.

    Also NOT covered here, and measured: a live caller that folds an event dict
    it built itself (``commit_ops``'s ``fold_ev`` for ``ObjectSuperseded``)
    passes no ``ts``, so the live write, the record's envelope ``ts`` and this
    helper each hold a different read. Journal-derived values still ride
    parameters ungated elsewhere (``valid_to``) — #7369.

    NOTE the policy difference from ``_retract``, which is deliberate and not
    an oversight: when a record states NO usable instant this helper writes the
    clock (these arms have always stamped ``updatedAt`` as part of their SET),
    while ``_retract`` writes no column at all, because it has a ``#330`` twin
    in ``_apply_one`` and neither may invent a value the journal never stated.
    """
    val = ev.get(key)
    return val if _usable_instant(val) else _now_iso()


# ── #2884 D3: the belief-state value gate ─────────────────────────────────
# The four properties the EP/dream write-backs carry. ONE gate, shared by
# BOTH replay folds (`_fold_confidence_changed` here and `_apply_one` in
# `tortoise/projection/__init__.py`), so a corrupt journal line cannot be
# admitted by one dispatcher and rejected by the other — the #330 parity
# contract, and the reason this is a single helper rather than two copies.
BELIEF_PROPS: tuple = ("confidence", "posterior_alpha", "posterior_beta",
                       "lastDreamedAt", "ep_conflict",
                       "ep_support_pressure", "ep_attack_pressure")
# #2884 A5: the terminalizing flag that rides the SAME record. `assess_source`
# flags a stale assessment EP-dead in the one live statement that decays it
# (`SET p.outdated = true, {decay_clause}`), so the ConfidenceChanged record
# must carry the flag too — otherwise a rebuilt graph treats the superseded
# assessment as EP-active while live treats it as dead (`_apply_source_
# inheritance` filters its factor query on `outdated`). It is a STRICT BOOL:
# `isinstance(True, int)` is exactly why it cannot go through the numeric
# gate, which would persist `1` where every lifecycle reader expects a flag.
BELIEF_BOOL_PROPS: tuple = ("outdated",)
#: #13207: the AUTHOR-SET prior's own pair — the record's PRIMARY "baseline"
#: triple's numeric half (`baseline_source` is the token that gives it meaning).
#: NOT belief state: `set_point_baseline` writes it as its own `PointRevised`
#: (never a `ConfidenceChanged`), so it is folded by the revision arms rather
#: than by `_apply_belief_props`. Shared by BOTH folds and by the consistency
#: comparison, so no reader can disagree about which names carry the prior.
AUTHOR_BASELINE_PROPS: tuple = ("baseline_alpha", "baseline_beta")
# The numeric keys these two folds gate: a REAL FINITE number, and `None` for
# the journaled clear. ``bool`` is rejected EXPLICITLY: ``True`` is an ``int`` to
# Python, but it is not a belief, and persisting it verbatim poisons the next EP
# run's ``float(...)`` read.
#
# #13207: `baseline_alpha`/`baseline_beta` are here rather than in
# ``BELIEF_PROPS`` because they are NOT belief state — they are the author-set
# prior's own node names, folded from a ``PointRevised`` (the producer's
# ``set_point_baseline`` write) instead of a ``ConfidenceChanged``. What they
# share with the three numeric belief keys is the GATE, which is the only thing
# this tuple decides: a non-numeric, boolean, or non-finite operand would be
# persisted verbatim by the driver and then raise inside every ``float()``
# reader.
_BELIEF_NUMERIC_PROPS: tuple = ("confidence", "posterior_alpha",
                                "posterior_beta",
                                "ep_conflict", "ep_support_pressure",
                                "ep_attack_pressure",
                                "baseline_alpha", "baseline_beta")


def _belief_bool_value_ok(value) -> bool:
    """True when a boolean belief flag (``outdated``) may be folded.

    STRICT bool: ``1``/``0`` and every other truthy value are dropped rather
    than coerced — the lifecycle writers read a boolean, and a coerced int
    would round-trip into a graph state no live write produces. ``None`` is
    valid (the journaled clear, mirroring the numeric gate). A corrupt line
    degrades to a dropped flag, never an engine error.
    """
    return value is None or isinstance(value, bool)


def _belief_prop_value_ok(key: str, value) -> bool:
    """True when ``value`` may be folded as the belief property ``key``.

    ``None`` is VALID for every key — it is the journaled CLEAR (the EP
    run-evidence pre-write and ``set_point_baseline`` both write JSON null),
    and dropping it would leave a stale prior in place across a rebuild.

    The numeric keys (``_BELIEF_NUMERIC_PROPS``) accept ``int``/``float`` but NOT ``bool`` and NOT
    a non-finite float (NaN/±Inf). FalkorDB's parameter parse does NOT reject
    a string/list/bool for a numeric prop — it persists it verbatim — and the
    next EP run then raises ``ValueError`` from ``float(rows[0][0])``,
    bricking the EP lane until a hand repair. ``lastDreamedAt`` is an ISO
    TIMESTAMP string and takes its own string gate, rejecting a NUL or
    lone-surrogate value the driver cannot encode as a parameter. A corrupt
    line degrades to a DROPPED value, never an aborted recovery AFTER the
    wipe — the guard's own documented purpose (#2884).

    The numeric branch is TOTAL: an ``int`` no double can hold must return
    ``False``, not raise. ``json.loads`` parses an integer literal of ANY
    magnitude as an arbitrary-precision ``int``, and ``math.isfinite``
    coerces its argument to a C double, so a >308-digit journaled posterior
    raised ``OverflowError`` — inside pass-1b, AFTER ``DETACH DELETE`` —
    which is the exact abort-after-the-wipe failure this guard exists to
    prevent. A belief no double can hold is not a belief (the JSON
    reader would read it as ``Infinity``); the same rule `hook_install`
    applies to an over-large ``timeout`` int (#3808 R16).
    """
    if value is None:
        return True
    if key in _BELIEF_NUMERIC_PROPS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:
            # int too large to convert to float — a value no double holds.
            # Reject (drop the key), never abort the recovery pass.
            return False
    # lastDreamedAt (and any future non-numeric belief key): an encodable str.
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False  # lone surrogate (driver rejects at encode)
    return True


#: #5380: the four edge-resident EP message slots, paired by the direction
#: each pair is written by. Read by the edge-message fold below. The producer
#: constant ``TortoiseEP.EDGE_MESSAGE_SLOTS`` lives in ``tortoise/ep.py``,
#: which this module cannot import (import cycle), and the census tool has a
#: third copy in ``tools/edge_census.py`` — so this tuple and those two are
#: pinned equal by ``tests/test_4503_edge_relationship_accounting.py``. That
#: pin is the ONLY thing that reds when a fifth slot is added to one copy and
#: not the others: the emit-site assertion compares the journaled RECORDS to
#: ``EP_EDGE_SLOTS``, never to this fold's tuple.
EDGE_MESSAGE_PROPS: tuple = ("msg_alpha", "msg_beta",
                             "back_msg_alpha", "back_msg_beta")


def _edge_message_value_ok(value) -> bool:
    """True when ``value`` may be folded as an EP edge message slot.

    Mirrors ``_belief_prop_value_ok``'s numeric branch EXACTLY, and for the
    same reasons (#2884): ``None`` is VALID — it is the journaled CLEAR, which
    the live ``SET r.x = null`` also performs — while ``bool`` and a
    non-finite float are refused, because the driver persists them verbatim
    and the next EP run's ``float(rows[0][0])`` read then raises, bricking the
    EP lane until a hand repair. A non-numeric (str/list) value is refused for
    the same reason. A corrupt line degrades to a DROPPED slot, never an
    aborted recovery pass AFTER the wipe.

    The numeric branch is TOTAL: an ``int`` no double can hold returns
    ``False``, never raises (``json.loads`` parses an integer literal of ANY
    magnitude as an arbitrary-precision ``int``; ``math.isfinite`` coerces to a
    C double), which is the exact abort-after-the-wipe failure the guard in
    ``_belief_prop_value_ok`` documents.
    """
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


# #388: connector sourceKinds eligible for choke-point Source materialization in
# _upsert_event. Pinned explicitly (NOT SOURCE_KIND_DEFAULTS registry membership,
# which also contains 'document' + T0-T4 tier forms) so the mining.py exclusion is
# precise: mining events carry bare `source` without sourceKind/sourceUrl and must
# never materialize a Source node.
_CONNECTOR_SOURCE_KINDS: frozenset = frozenset({
    "github_issue", "github_pr",
    "linear_card", "slack_message",
    # #388: linear_cycle rides BOTH legs — the explicit container-level
    # fallback sourceUrl (linear.py) and the kind leg (belt-and-suspenders,
    # mirroring the github.py wiring comment): a cycle event missing
    # sourceUrl must still materialize via its registered kind.
    "linear_cycle",
    # #18082: Notion connector kinds (page + database item).
    "notion_page", "notion_database_entry",
    # #18052: Trello cards mirrored as core:WorkItem with a real card URL.
    "trello_card",
})


def _ordinary_source(previous, event):
    """Only an ordinary Source's vector describes the registration text."""
    from tortoise.cache_projection import is_episodic_source_node

    # Registration only assigns sourceKind and URL on creation. A retry
    # by ID can name a different kind without changing either property.
    return not ((previous or {}).get("documentKind") or event.get("documentKind")
                or is_episodic_source_node(previous or event))


def _registration_text(event):
    if event.get("_preserveSearchText"):
        return None
    return event.get("_searchText") or event.get("title")


def _is_real_source_url(url: str) -> bool:
    """#388 conf-60: a REAL web URL (http(s) permalink / resource) vs a
    container-level fallback key (`slack:{channel}`, `linear:{team_key}`,
    bare `source` string). The stale-sweep direction guard keys off this:
    fallback keys are never authoritative over a real URL (see
    ``_materialize_connector_source``)."""
    return url[:8].lower().startswith(("http://", "https://"))


def _connector_source_ref(inner: dict) -> str | None:
    """The address the Event writer will materialize, including a fallback."""
    url = inner.get("sourceUrl")
    if url or inner.get("sourceKind") in _CONNECTOR_SOURCE_KINDS:
        return url or inner.get("source")
    return None


# #5214: the keys of a materialized connector payload that are NOT item content.
#
# The connector Source's `contentHash` is the digest of the payload the
# projection was handed for that item (`_connector_content_hash` below), so what
# is EXCLUDED here decides what a "new version" means. Two classes go:
#
#   1. ENVELOPE — `type`/`projection_version`/`version` are the record's own
#      shape, and the SDK/journal keys (`event_id`, `ts`, `initiated_by`,
#      `agent_id`, `actor_user_id`, `corrects`, `_merge_run_id`, `__runId`) are
#      stamped on the journal line rather than by the connector. A change to any
#      of them is a change to how we WRITE, never to what we hold, and folding
#      them in would advance a version on a journal-format bump.
#
#   2. IDENTITY of the graph record — `eventId`/`id`. This exclusion is the one
#      that carries weight: ONE item state is materialized by MORE than one
#      producer with DIFFERENT ids. GitHub's poll path mints
#      `github-issue-{repo}-{n}-created` for an already-closed issue, while the
#      webhook path mints `…-closed` for the same closed state
#      (`github_map.issue_to_event`), and `github.py`'s entity path re-emits the
#      same event again. Hashing the id would give one unchanged item two
#      different digests depending on which producer ran last — a version
#      transition with no content change, i.e. a FALSE stale on every other
#      poll. The digest is defined over the item's materialized content, so
#      the record that carried it is deliberately not part of it.
#
#   3. IDENTITY of the SOURCE NODE — `source`/`sourceUrl`. Both are the node's
#      own MERGE key, resolved to ONE node by `resolve_source_key` /
#      `normalize_source_url` (`tortoise/source_identity.py`) BEFORE this
#      digest is computed: those collapse spelling variants (trailing slash,
#      host case, tracking params) onto the same `:Source`. Hashing the raw
#      spelling would give two records of one UNCHANGED item two digests — a
#      version bump on a respelled URL, the same false stale the id exclusion
#      prevents for a producer switch. The digest is over item CONTENT; the
#      node's identity is not content.
#
# `embedding` is excluded for the same reason in a different medium: it is a
# DERIVED vector, so re-encoding (or an embedding-model change) would advance
# the version with no item change.
_CONNECTOR_HASH_EXCLUDED: frozenset = frozenset({
    "type", "projection_version", "version",
    "id", "eventId",
    "source", "sourceUrl",
    "embedding",
    "event_id", "ts", "initiated_by", "agent_id", "actor_user_id",
    # #15707 axis 3: the recording-audit trailer is envelope METADATA — a
    # re-published connector item whose harness/model changed is the SAME item,
    # so its content digest must not move (the same rule `actor_user_id` and
    # `ts` follow one line up). `recording_context` is its writer-side alias.
    "recorded_by", "recording_context", "_skos_inferred",
    "corrects", "_merge_run_id", "__runId",
})


def _connector_content_hash(inner: dict) -> str:
    """#5214: the connector Source's `contentHash` — sha256 over the
    MATERIALIZED CONNECTOR PAYLOAD.

    Why this is the honest digest (ONTOLOGY §4.6: *"the digest of the content
    read"*, *"a re-fetched source whose content differs is a new version"*): for
    a connector item the graph IS the only copy we hold — §9.6 bounds a version
    at *"windows and hashes only, never content copies"* — so the payload the
    projection materialized for that item is exactly the content read. That is
    also why this is NOT per-sourceKind code: each connector emits its own
    payload shape (`github_map`'s single vocabulary for GitHub, the connector's
    own mapper for Slack/Linear), so keying the digest to the payload scopes it
    per kind by construction, with no registry to keep in sync.

    Determinism is a requirement, not a nicety: this is the input to a version
    transition, so two records of ONE item state must hash equal (see
    ``_CONNECTOR_HASH_EXCLUDED`` — the excluded id and the node identity are
    the cases that make it true). Canonical form: sorted keys, no insignificant
    whitespace, UTF-8.

    THE INPUT IS A CANONICAL PROJECTION, NOT THE PRODUCER'S PAYLOAD. When the
    event carries the shared mapper's ``itemState`` projection
    (``github_map._item_state``), that projection is the ENTIRE hashed body.
    The producer-shaped envelope — the record id it minted, the action label it
    stamped on ``eventKind``, the extra keys it happened to include — is
    structurally excluded, so no producer can diverge from another by carrying
    a different envelope. `eventKind` is why this matters: the poll mints
    `github.issue.open` for the open state a webhook's `reopened` action mints
    as `github.issue.reopened`, and hashing the label made one unchanged item
    two versions. The projection carries `state` (and, for PRs, `merged`)
    instead, so the signal the label used to hold survives the exclusion.
    Producers that declare no projection (Slack, Linear) keep the generic
    payload path — their `eventKind` may be the only carrier of a state change.

    The encoder is STRICT — deliberately no ``default=str``. Falling back to
    ``str()`` for an arbitrary object makes the digest process-dependent: a
    `set` iterates in hash order, so `PYTHONHASHSEED` alone changes the digest
    and mints a version bump on every restart with no content change. A payload
    we cannot canonicalize is one we cannot honestly anchor.

    Returns `""` (never raises) when the payload cannot be canonicalized — a
    connector Source with no computable digest stays honestly unanchored, the
    same state as a `_mint_source_stub`. A raise here would abort a connector
    poll mid-ingest.
    """
    import hashlib
    import json
    projection = inner.get("itemState")
    if isinstance(projection, dict):
        body = {"itemState": projection}
    else:
        body = {k: v for k, v in inner.items() if k not in _CONNECTOR_HASH_EXCLUDED}
    try:
        blob = json.dumps(body, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        return ""


def _build_search_text(title, summary=None, topics=None) -> str:
    """#125: compute the Document FTS search surface.

    Concatenates title + summary + topics (None-safe). Always includes title
    so every Document has a search floor.
    """
    parts = [title, summary] + list(topics or [])  # noqa: RUF005
    return " ".join(filter(None, parts))


def _seq_events(events):
    """Yield ``(journal_seq, record)`` for a deferred-fold batch (#3722 P2).

    ``rebuild_all``/``rebuild``/``recover_from_log`` buffer the deferred
    records as ``(seq, record)`` pairs so the hard-delete staleness rule can
    compare against the faithful journal order; a bare record is also
    accepted (its list index is the seq), so a caller holding no envelope
    still works and an older call site does not have to change shape.
    """
    for idx, item in enumerate(events):
        if (isinstance(item, tuple) and len(item) == 2
                and isinstance(item[1], dict)):
            yield item[0], item[1]
        else:
            yield idx, item


#: Defensive bound on a journalled vector's length. The writer emits exactly
#: `EMBEDDING_DIM`; a hand-edited/corrupt record must not make a rebuild
#: materialise an unbounded list. Far larger than any real width.
_MAX_JOURNALLED_VECTOR_LEN = 8192


def _writable_journalled_vector(value) -> list[float] | None:
    """#5004: normalise a journal-carried vector, or None if unusable.

    A journal record is a FILE — it can be hand-edited, truncated, or written
    by an older/newer code path. Mirrors the #19/#4305 recovery-path rule: an
    unusable value must DEGRADE to "not restored", never raise after the wipe
    and strand the rebuilt graph.

    ``float`` alone is NOT sufficient, which an earlier version of this helper
    got wrong (verified): ``float('nan')`` and ``float('inf')`` succeed, and
    ``json`` round-trips ``NaN``/``Infinity`` by default, so a crafted line
    reached ``vecf32()`` and raised AFTER the wipe on every retry. A huge JSON
    integer raises ``OverflowError``, which is not a ``TypeError``; both are
    handled here. Non-finite and non-numeric values are refused, and an
    implausibly long list is refused before it is materialised.
    """
    if not isinstance(value, (list, tuple)) or not value:
        return None
    if len(value) > _MAX_JOURNALLED_VECTOR_LEN:
        return None
    out: list[float] = []
    for x in value:
        try:
            f = float(x)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(f):
            return None
        out.append(f)
    return out or None


def _record_embedding_identity(p: dict, warned: set) -> None:
    """#5004: record (do not silence) a journalled vector's identity mismatch.

    The decision required by the design is that the journal carries the vector
    AS WRITTEN — the past cannot be recomputed — so it is restored verbatim,
    and the divergence from the configured embedder is RECORDED here. A model
    change therefore becomes explicit: the operator re-embeds deliberately, or
    not at all. It must never be resolved by silently re-encoding, which is
    exactly how a changed embedder yielded a different graph from the same
    journal. (The canonical durability authority is
    `docs/durability-posture.md` — this docstring deliberately makes no
    competing source-of-truth claim.)

    ``warned`` is the caller's per-rebuild-pass de-dup set (the `#2958`
    `_deny_drop_warned` pattern): a swap would otherwise emit one line per
    Point and bury the signal in O(N) identical warnings. The mismatch is
    keyed by the identity pair, so every DISTINCT divergence still reports.
    """
    try:
        from tortoise.embeddings import embedding_identity
        cur_model, cur_rev = embedding_identity()
    except Exception:  # noqa: BLE001, RUF100
        # #5119/#5148 review: this is an ADVISORY warning path, and it runs
        # inside the recovery replay (`_upsert_point_props` -> here, once per
        # journalled vector). Letting it raise aborted EVERY replayed event, so
        # `recover_from_log` counted zero applied and refused the DB with
        # "replay produced an empty graph" — the #5119 failure shape,
        # re-entered through the identity CHECK rather than the write. A
        # replay must never fail on a warning: with no configured identity
        # there is nothing to compare the record against, so say nothing.
        return
    j_model = p.get("embedding_model")
    j_rev = p.get("embedding_revision")
    if j_model is None and j_rev is None:
        # No identity on the record. That is EXPECTED for a re-emitted snapshot
        # (`stamp_journal_embedding(creating=False)` deliberately omits it, since
        # the vector may predate a model change) and for a hand-built/foreign
        # record. Restore verbatim — the journal is still the truth — and stay
        # silent: warning here would fire on every routine promote, which is the
        # false-alarm class the design's "record which" is not asking for. The
        # creating record, where one exists, owns the attestation and WILL warn
        # on a genuine mismatch.
        return
    if j_model != cur_model or j_rev != cur_rev:
        key = ("identity", j_model, j_rev)
        if key not in warned:
            warned.add(key)
            logger.warning(
                "replay: journaled embedding was computed by %s@%s but this "
                "store's embedder is %s@%s — restoring the JOURNALED vector "
                "verbatim (the past cannot be recomputed); re-embed "
                "deliberately to change it (#5004)",
                j_model, j_rev, cur_model, cur_rev)
    j_text = p.get("embedding_text_hash")
    # #8488 scope 1: the hash attests the text the VECTOR describes — which is
    # ``embeddingText`` on an enriched turn and ``content`` otherwise, exactly
    # as `stamp_journal_embedding` mints it. Comparing against ``content`` on
    # an enriched Point reported a false divergence on every faithful rebuild
    # (#4194 is satisfied there: the node HOLDS the text the vector describes).
    content = p.get("embeddingText") or p.get("content")
    if not (isinstance(j_text, str) and isinstance(content, str)):
        return
    # #5004 round-3: `_content_hash` is `text.encode("utf-8")`, which RAISES
    # `UnicodeEncodeError` on a lone surrogate. This runs INSIDE `rebuild_all`,
    # after the wipe and before the graph write, so an unguarded call would
    # destroy the graph and strand every retry on one foreign/hand-edited line
    # — the same after-the-wipe class the NaN/Overflow guard closes for the
    # vector. `_revise_point` already wraps the same call (#19); a hash that
    # cannot be computed simply cannot be compared.
    try:
        cur_text_hash = _content_hash(content)
    except Exception:  # noqa: BLE001, RUF100
        return
    if j_text != cur_text_hash:
        key = ("text", j_text, cur_text_hash)
        if key not in warned:
            warned.add(key)
            logger.warning(
                "replay: a journaled embedding's text-hash does not match "
                "its content (Point %s: %s != %s) — the vector was computed "
                "from different text (#5004)",
                p.get("id"), j_text, cur_text_hash)


def _warned_set(handler) -> set:
    """Per-handler de-dup set for the #5004 replay warnings (the `#2958`
    `_deny_drop_warned` pattern). Reset by `rebuild_all` alongside it, so each
    rebuild pass reports every distinct divergence once."""
    warned = getattr(handler, "_embed_identity_warned", None)
    if warned is None:
        warned = handler._embed_identity_warned = set()
    return warned


def _valid_transit_pairs(value):
    """#5256: the ONE shape check for the `extractedFrom` read-version carrier.

    Returns the value when it is a non-empty list/tuple of 2-element
    ``[str, str]`` pairs whose members are BOTH non-empty/non-blank, else
    ``None``. BOTH the node-prop clause (`_upsert_point_props`) and the edge
    fold (`_upsert_point_edges`) call THIS through the shared
    `_point_source_transit` selector (which adds the own-ref gate/filter) — an
    all-or-nothing predicate shared by both writers.

    Why one predicate and all-or-nothing: the two writers must agree on a
    corrupt payload. With a partial filter on the edge side, a
    partially-malformed carrier (``[[DOC,'h9'], {"bad":1}]``) stamped
    ``r.sourceVersion`` from the one valid pair while the node clause wrote NO
    carrier — an edge anchor with no gate-compared record, the exact opposite
    of "a corrupt journal contributes no anchor". A body value that is a dict
    (or a list containing one) is also what would make Falkor raise mid-replay.

    Why the non-empty member rule: an empty (or blank) hash is an ABSENT read
    version, and ``resolve_source_versions`` now omits both (``h.strip()``),
    while ``_anchor_on_create`` nulls ``''`` on the edge — so a blank member is
    never a legitimate value. Enforcing it here keeps the two writers in
    lockstep even on a hand-written or foreign journal line: without the rule,
    ``[[DOC, '']]`` left the node carrier claiming a per-link pair for DOC
    while the authoritative edge carried NULL (and a blank ``'   '`` stamped
    garbage on the edge, since the CASE only matches ``''``) — a gate-invisible
    disagreement between the two writers, re-derived from the same journal line
    so `check_consistency` saw no divergence. (Note: only the SDK
    ``create_point`` CREATE-map write bypasses this predicate; the EventAPI lane
    sets the carrier and then emits ``PointAdded``, which reaches
    ``_upsert_point_props`` and so runs the SAME predicate as replay does. The
    agreement is a property of both sides applying the same absent rule, which is
    why ``resolve_source_versions`` must strip-test too.)
    """
    if not isinstance(value, (list, tuple)) or not value:
        return None
    for pair in value:
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2
                and isinstance(pair[0], str) and pair[0].strip()
                and isinstance(pair[1], str) and pair[1].strip()):
            return None
    return value


def _point_source_refs(extracted_from) -> list:
    """The Point's OWN ``extractedFrom`` refs, normalized exactly as
    ``_link_source`` fans them out: a bare ``str`` is ONE ref (never iterated
    character-wise), a ``list``/``tuple`` is that series, falsy members are
    skipped, and **any other container fans out to NOTHING** (#8171). ``[]``
    when the Point has no ``extractedFrom`` at all.

    That last clause is `_link_source`'s CONTAINER gate, restated rather than
    left to the choke point — because this function runs BEFORE it. ``list()``
    on a mapping yields its KEYS, each a legal-looking string, so a
    ``{"url": ..., "kind": ...}`` value became ``["url", "kind"]`` and each
    key was minted as its own ``:Source`` — INVENTED provenance, which is
    "worse than none" (design contract #3). `_upsert_point_edges` hands
    `_link_source` the result of THIS function, so the gate at the choke point
    never sees the container it would have refused; the replay/apply lane lost
    the guarantee `origin/main` still had (it passed the payload value through
    unmodified). ``record_projection._point_raw_refs`` carries the identical
    gate for the record lane, which is why only that lane was safe."""
    if isinstance(extracted_from, str):
        refs = [extracted_from]
    elif isinstance(extracted_from, (list, tuple)):
        refs = list(extracted_from)
    else:
        return []
    return [r for r in refs if r]


def _point_all_source_refs(p: dict) -> list:
    """The Point's FULL held ref set for a journal payload (#7704).

    A dedup fold keeps the convenience property a SCALAR (the survivor's own
    creating source) and carries the folded set on ``extractedFromAll``, so the
    writers that must see every ref — the ``#5256`` carrier filter and the edge
    fold — read THIS, and a payload from before that split (no
    ``extractedFromAll``) still reads its refs off ``extractedFrom``. Returning
    the convenience refs as the fallback rather than ``[]`` is what keeps a
    scalar-prop record whose carrier is intact from silently losing it.
    """
    all_refs = p.get("extractedFromAll")
    if isinstance(all_refs, (list, tuple)) and all_refs:
        return [r for r in all_refs if r]
    return _point_source_refs(p.get("extractedFrom"))


def _point_source_transit(p: dict):
    """#5256: the carrier to WRITE for a journal payload — the shape-validated
    ``sourceVersionTransit`` pairs, gated on the Point OWNING an
    ``extractedFrom`` and filtered to that Point's own raw refs.

    ``None`` when there is nothing to record. The gate matters because the
    carrier is a transit for an edge that will be written: without it a
    hand-written/foreign journal line plants a stray carrier with no
    ``extractedFrom`` edge at all. (Before this gate the stray made the node equal
    its own journal payload, so the #5011 gate stayed GREEN and the corruption was
    invisible; after it the graph is unfaithful to that line and the gate REPORTS
    the divergence — a deliberate behaviour change, pinned by
    ``test_carrier_without_an_extractedfrom_is_not_written``.) The filter matters
    because the pairs are keyed by the RAW ref (see ``resolve_source_versions``),
    so a pair whose key is not one of the Point's own refs is not one the edge
    fold can consume — writing it would record an anchor for an edge this Point
    never has. BOTH writers (``_upsert_point_props`` and ``_upsert_point_edges``)
    use THIS selector, so the two writers always select the same pair SET. (That
    is a claim about the SET, not about per-pair VALUES: a foreign/hand-written
    carrier may list two raw refs that resolve to ONE Source node with different
    hashes, and the edge fold stamps the resolved-first value while the node keeps
    both pairs.)
    """
    pairs = _valid_transit_pairs(p.get("sourceVersionTransit"))
    if pairs is None:
        return None
    refs = _point_all_source_refs(p)
    if not refs:
        return None
    kept = [[k, h] for k, h in pairs if any(k == r for r in refs)]
    return kept or None


#: #8006: the declared payload-LIST props whose canonical GRAPH form is a
#: space-joined STRING. ONE declaration, read by ``_upsert_point_props`` (which
#: applies the flatten rule before the list policy can deny them), by
#: ``flatten_search_keys_prop`` below, and by ``consistency.py`` (which must not
#: call a value "uncarried" that the writer in fact carries — its tables are
#: read from the writer's own declarations precisely so a change here cannot
#: silently desync it).
#: ⛔ NOT a substitute for ``_POINT_LIST_PROPS``: these keys are NOT written as
#: arrays. They are flattened to a string, the only form the fulltext index can
#: match (#5482/#5444).
#: ⛔ AND IT FOLLOWS THE INDEXED SET, not a list of keys someone remembered:
#: ``quote`` joined it with ``#11682`` — the SAME widening that made it a
#: FULLTEXT field. Leaving it out was MEASURED as a live disagreement: a Point
#: written with a LIST quote stored ``typeof = 'List'``, the graph FTS leg
#: returned NOTHING for a term that is in the quote, and BOTH in-process
#: mirrors (BM25 corpus, snapshot lane) returned the point, because they join
#: ``sparse.point_index_text``, which flattens. The predicate for membership is
#: *a declared FULLTEXT field a write door can receive as a list* — ``content``
#: is the counter-example (a string by contract, never flattened, so NOT here).
#: The projection's one-time array fixup MIRRORS this declaration —
#: ``_FLATTEN_FIXUPS`` in ``projection/__init__.py`` is a hand-maintained literal
#: table (each row's ``(key, rows, set)`` statement is spelled out, never built
#: from the key name, so a property name is never spliced into Cypher), so it does
#: not READ this frozenset at runtime. What makes the two agree is the parity pin
#: in ``tests/test_11682_quote_indexed.py``, which reds a key added here WITHOUT
#: a fixup row instead of pre-existing rows being silently skipped.
_POINT_FLATTEN_LIST_PROPS: frozenset = frozenset({"search_keys", "quote"})

#: #11239 — the Point props whose PAYLOAD form is a list of RECORDS and whose
#: GRAPH form is ONE compact JSON scalar. A second declaration, not a member of
#: the frozenset above, because the two rules carry different shapes and only
#: one of them is a fulltext surface: `_POINT_FLATTEN_LIST_PROPS` keys flatten
#: to a space-joined STRING and feed the FTS index (`sparse.POINT_INDEX_TEXT_
#: FIELDS`), while these keys ENCODE to JSON and are read back as records. A
#: space-join of `{"surface": "it", …}` would store prose no reader can parse,
#: and adding a key here does NOT widen the search surface.
#:
#: Why an encoded SCALAR at all (and not the declared list the payload carries):
#: on the PROJECTION path `_persist_extra_props` rejects any array containing a
#: dict at ANY depth (`_is_persistable_prop_value`), and `_POINT_LIST_PROPS` is
#: deliberately EMPTY; on a raw `SET n += $p` (the generic entity door, the graph
#: fold) the driver instead degrades a value it cannot send to `null` BEFORE
#: dispatch — the same degrade the tree documents for `tags` (#7369). Both are
#: silent: a list of mention records never reaches the node either way.
#:
#: ⛔ WHICH CALL IS LOAD-BEARING, MEASURED (review P2 on PR #11795, twice) — the
#: placement is stated here because the prose inverted it once and then
#: under-stated it once.
#:
#: * The SDK doors call `encode_json_record_props` THEMSELVES: `create_point`
#:   (`sdk.py`, before the write and before its dedup fold forwards the props to
#:   `update_point`), `update_point`, and `_update_entity`. Commenting
#:   `create_point`'s out leaves `p.mentions` UNSET.
#: * `_upsert_point_props` — the REPLAY door — is **load-bearing for a LIVE door
#:   too, and that is not a corner case**: `EventAPI.add_point` (`tortoise/api.py`)
#:   updates the point dict and journals `PointAdded(point=p)` with the
#:   payload's LIST spelling, and it calls no encoder of its own — this call is
#:   the only one on its path. Neutering it was measured to make that same live
#:   call store `None` (the record silently denied), live AND replay. So
#:   "deleting the replay call changes no test" is true only of the SDK doors
#:   below and false of `add_point`: do not delete it.
#: * For a journal a live SDK door wrote, the call is a no-op (the helper is a
#:   no-op for a `str`, which is also what lets `create_point`'s dedup fold hand
#:   the encoded value straight to `update_point`). It has real work on a
#:   NON-canonical record — a hand-written journal, an older emitter's snapshot,
#:   or `add_point`'s — which it normalises to the same scalar instead of handing
#:   `_persist_extra_props` an undeclared array of dicts that it DENIES SILENTLY.
#:   That arm is pinned behaviourally by
#:   `tests/test_mention_write_11239.py::test_the_replay_door_normalises_a_non_canonical_record`;
#:   `add_point`'s own arm by
#:   `tests/test_mention_write_11239.py::test_the_event_api_door_carries_a_mention_to_the_point`.
#: The parity claim (#330) rests on every door emitting a pure function of the
#: payload — which is why the encode lives in ONE helper and not per door.
#: ⚠️ THE RECORD LANE HAS NO COUNTERPART TO THIS DECLARATION — the Postgres
#: record's Point snapshot keeps the PAYLOAD spelling (a list of records), so the
#: record side of `record_reconcile` and a record-sourced `rebuild_from_record`
#: see a value the graph writer encodes. `#11815` tracks the record-boundary
#: encoder and the parity pin that would make this class visible; until it lands,
#: a deployment on that lane holds two spellings of one record.
_POINT_JSON_RECORD_PROPS: frozenset = frozenset({"mentions"})


def encode_json_record_props(props: dict) -> None:
    """`_POINT_JSON_RECORD_PROPS` — THE ONE HOME of the list→JSON encode.

    `mentions` is DM1's home for a held phrase (``05-plan.md``; ``#11021``,
    persisted by ``#11239``): the claim Point carries the surfaces it POINTED
    with, so a reader can see what the sentence meant without an ``:Object``
    being minted for a pronoun. The payload form is a list of records; the
    graph form is one compact JSON string.

    **Determinism is the parity condition** (``#330``): the bytes must be a
    pure function of the payload, so the value is emitted with sorted keys, no
    spaces and ``ensure_ascii=False`` — a rebuild replaying the same record
    re-derives byte-identical output, and a reordering of a record's FIELDS
    cannot produce a spurious live/replay difference.

    Accepts dicts (the extraction payload), model objects (``Mention``, which a
    commit-payload validator hands us), or a string already in canonical form
    (a replay of a graph/record payload). An empty/blank list POPS the key —
    the same ``or None`` convention `flatten_search_keys_prop` uses, so a blank
    list never clears an existing value with an empty JSON array.

    This is deliberately NOT a policy that DROPS a RECORD — a record the
    producer could not shape is kept by taking its ``str()`` for the surface
    rather than dropped (a lost mention is the memory loss the channel exists to
    prevent — ``value_gate``'s asymmetry, cited at `extractor_v2`).

    ⛔ **It is NOT field-preserving, and the narrowing is DM1's, not this
    helper's.** DM1 (`05-plan.md` §4: *"a property on the claim Point that
    carried it"*, with no ``claim_id`` because the owning point IS the claim)
    declares the node's record shape as ``surface``, ``span_start``,
    ``span_end``, ``kind_guess`` — that decision is why the node does not
    carry the model's other four fields, and it is the ONLY reason. The
    payload's ``Mention`` model carries four MORE that this encode deliberately
    does not write to the node:

    - ``claim_ref`` — the claim's own content; the node's identity already IS
      that claim;
    - ``quote`` and ``span_source`` — the mention's own quoted text and **the
      name of the haystack its offsets index into**. ⛔ They are NOT
      interchangeable with the Point's own ``quote``/``span_start``/
      ``span_end``, which are the CLAIM's span in a different space, and
      ``Point`` has no ``span_source`` field at all. So the node's
      ``span_start``/``span_end`` are a BARE OFFSET PAIR with no haystack
      label (``Mention.span_source``'s own docstring: *"A bare offset that
      does not say which space it is in is not an address"*) — a consumer that
      needs that label must read ``span_source`` from the PAYLOAD/evidence
      block, ``result["mentions"]``;
    - ``rule_id`` — which rule held it. That is the audit channel on the
      PAYLOAD/evidence block (``result["mentions"]``, S2.1), not on the node.

    A reader must not conclude those four reached the node: **promoting any of
    them onto the Point is a reopen of DM1 in DM1's own home, not an edit
    here.** ⚠️ Because ``consistency._canonical_point_fields`` applies this
    SAME encode to BOTH sides, the field loss is invisible to the drift
    detector by construction — this docstring is the only guard, so it has to
    be true.
    """
    import json

    for key in _POINT_JSON_RECORD_PROPS:
        value = props.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            # Already canonical (a rebuild reading a graph/record payload).
            continue
        if not isinstance(value, (list, tuple)):
            props.pop(key, None)
            continue
        records: list[dict] = []
        for item in value:
            if isinstance(item, dict):
                rec = dict(item)
            elif hasattr(item, "model_dump"):
                rec = item.model_dump()
            else:
                rec = {"surface": str(item)}
            # DM1's declared field row (not the model's eight): a record
            # always carries `surface`, `span_start` and `span_end` — the
            # offsets are `None` when the producer supplied no usable int, so
            # `{"surface": "the thing"}` encodes to
            # `[{"span_end":null,"span_start":null,"surface":"the thing"}]`
            # — and `kind_guess` only when it carries a value. The MODEL makes it
            # optional (`commit_schema.Mention.kind_guess: str | None = None`);
            # DM1 itself declares a four-field row with no optionality, so what
            # permits the drop is the model, not the declaration. There is no
            # producer that must invent one. A
            # reader parses one schema rather than a per-call variant. The
            # fields DM1 excludes are listed in the docstring above.
            surface = rec.get("surface")
            out = {"surface": "" if surface is None else str(surface)}
            for offset in ("span_start", "span_end"):
                raw = rec.get(offset)
                if isinstance(raw, int) and not isinstance(raw, bool):
                    out[offset] = raw
                else:
                    out[offset] = None
            kind = rec.get("kind_guess")
            if kind is not None:
                out["kind_guess"] = str(kind)
            records.append(out)
        if not records:
            props.pop(key, None)
            continue
        props[key] = json.dumps(
            records, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False)


def stated_json_record_prop(payload, key: str) -> tuple[str, object]:
    """``(disposition, value)`` for one `_POINT_JSON_RECORD_PROPS` key.

    The ONE rule for *"what does this writer dispatch for this key"* — the
    create/upsert writer (`_upsert_point_props`, which encodes before
    `_persist_extra_props` can consult the list policy) and the pure replay fold
    (`_apply_one`) — never re-spelled at either site (#5048).

    The disposition IS the writer's outcome, spelled against every gate that
    sits between the payload and the property. ``value`` carries the bytes to
    store when the disposition is ``"set"`` (the encoder's output, not the
    payload's raw spelling), and ``None`` otherwise:

      * ``"set"`` — the payload states a value the writer stores: a ``str``
        already in canonical form, or a non-empty ``list``/``tuple`` normalised
        through `encode_json_record_props` (THE encoder);
      * ``"skip"`` — the payload states nothing the writer puts in its SET: an
        absent key, an explicit ``None`` (`_persist_extra_props` drops those),
        an empty list (the encoder POPS it), or any shape the encoder POPS (a
        map, bytes, a set, an int — everything that is neither a ``str`` nor a
        ``list``/``tuple``). ⛔ NOT "whatever `_is_persistable_prop_value`
        refuses": that filter refutes the payload's OWN list spelling (any array
        containing a dict), which the encoder turns into a storable scalar, so
        consulting it would misclassify the primary shape as "skip" (measured,
        review P1 on PR #11795). On a MERGE'd node a "skip" value SURVIVES,
        untouched;
      * ``"null"`` — the payload states a value the store cannot hold EXACTLY
        (#7369 nulls it before dispatch — measured with an embedded NUL string:
        the writer dispatches a null and the property is REMOVED). Distinct from
        ``"skip"`` on purpose: the provenance fold spells the same split, and
        conflating them is a live/replay divergence in the direction that
        resurrects state. ⚠️ A LONE-SURROGATE string is a different failure and is
        NOT this arm on the live path: it fails the journal append (invalid
        utf-8) and the write raises ``WriteNotLandedError`` instead of dispatching
        anything (measured) — the disposition still describes what a JOURNAL
        carrying that value folds to, which is why the rule is stated over the
        payload and not over one door's outcome.

    Written for `_apply_one`'s two arms (`#11239`): the creation arm carries a
    ``"skip"`` value forward (the graph MERGE keeps it) and drops a ``"null"``
    one, while the revision arm folds ``"set"`` and treats ``"skip"``/``"null"``
    as the absence the graph fold's ``n.<key> = NULL`` produces.
    """
    if not isinstance(payload, dict) or key not in payload:
        return "skip", None
    value = payload.get(key)
    if value is None:
        return "skip", None
    if isinstance(value, str):
        return ("set", value) if _store_holds_prop_value(value) else ("null", None)
    # ⛔ THE LIST/TUPLE CASE IS DECIDED BY THE ENCODER, NOT BY
    # `_is_persistable_prop_value` (review P1 on PR #11795, measured). The
    # payload's OWN spelling — a list of mention dicts — is exactly what that
    # filter REFUSES (`_is_persistable_prop_value` rejects any array containing
    # a dict), so consulting it first classified the primary shape as "skip":
    # the creation fold then carried the PREVIOUS incarnation's record forward
    # while the live write and `rebuild_all` stored the NEW one, and the
    # revision fold DROPPED what `_revise_point` SET. Two arms, two opposite
    # outcomes, one journal record — the #5048/#5256 unclearable-red class this
    # prop exists to remove, on a faithful graph. The writer never asks that
    # question for this key: it encodes first, and the encode's OUTPUT is a
    # JSON string the store holds.
    if isinstance(value, (list, tuple)):
        view = {key: value}
        encode_json_record_props(view)
        encoded = view.get(key)
        if encoded is None:
            return "skip", None
        if not _store_holds_prop_value(encoded):
            return "null", None
        return "set", encoded
    # Any other shape: `encode_json_record_props` POPS it (`entities.py`, the
    # non-list arm), so the writer stores nothing and a MERGE keeps what the
    # node holds.
    return "skip", None


def stated_point_aliases(payload: dict) -> tuple[list[str], str | None]:
    """The Point alias array a payload actually WRITES, and its derived mirror.

    ``(#15708)`` ONE reader for ``_upsert_point_props`` (the writer) and
    ``projection._apply_one`` (the journal view's carry-forward). They must agree
    on "is an alias array STATED?", and spelling the rule twice is how a
    carry-forward manufactures an unclearable ``check_consistency`` divergence:
    a payload stating ``aliases: [""]`` is non-empty (so a naive gate calls it
    stated) while the writer drops the blank entry and writes nothing — the fold
    view then keeps a value the node never had, and the checker's advice ("replay
    the journal") reproduces the graph it already reported as divergent (the
    ``#8317`` class, whose fix was ``_stated_tags`` for exactly this reason).

    Returns ``([], None)`` when the payload states nothing this writer would
    write. The mirror is DERIVED, never read back from the payload: ``_aliasText``
    is a single function of the array (``alias_policy.derive_alias_text``), and a
    payload carrying its own value would let a record's ordering disagree with
    every other derivation of the same array.
    """
    value = payload.get("aliases")
    if not isinstance(value, (list, tuple)):
        return [], None
    aliases = [a for a in value if isinstance(a, str) and a.strip()]
    if not aliases:
        return [], None
    from tortoise.alias_policy import derive_alias_text

    return aliases, derive_alias_text(aliases)


#: `#15707` slice 2 & `#16632` — the `:Subject` / `:Object` entity layer's
#: analogue of `_POINT_JSON_RECORD_PROPS`: the properties whose PAYLOAD form is
#: a list of RECORDS and whose GRAPH form is ONE compact JSON scalar.
#:
#: Today's single member is ``externalIds``: the owner ruling of 2026-12-09 (4C)
#: added it to `:Subject` so actors reconcile against external IAM directories
#: (Entra Agent ID, Okta AI Agent Identity, OIDC ``iss``+``sub``, GitHub/Slack),
#: and `#16632` extends the identical contract to `:Object` so cross-tool
#: objects (HubSpot deals, Linear issues, Stripe subscriptions, Notion pages,
#: GitHub repos) store structured external handles without changing their opaque
#: ``id``.
#:
#: **Why it cannot be stored as the payload's list.** FalkorDB silently drops an
#: array of maps: the driver degrades the value to ``null`` before dispatch
#: (#7369), and the projection's own `_persist_extra_props` refuses it outright
#: (`_is_persistable_prop_value`). Measured on this tree for ``tags``/``mentions``
#: alike, so the shape is the defect, not the driver version: a ``list[dict]``
#: property is never the right answer here.
#:
#: The encode is a pure function of the payload (sorted keys, no spaces, no ASCII
#: escaping) so a rebuild replaying the same record re-derives byte-identical
#: bytes — the #330 parity condition, the same one `encode_json_record_props`
#: states for ``mentions``.
_ENTITY_JSON_RECORD_PROPS: frozenset = frozenset({"externalIds"})
_SUBJECT_JSON_RECORD_PROPS: frozenset = _ENTITY_JSON_RECORD_PROPS
_OBJECT_JSON_RECORD_PROPS: frozenset = _ENTITY_JSON_RECORD_PROPS

#: One `externalIds` entry's bound set (#15707). Bounded because every entry
#: rides the node, the journal line and the record row: an unbounded caller list
#: is a tenancy-wide payload, not a fact. The cap is generous next to a real
#: actor (a person has a handful of handles), and refusing past it beats
#: silently truncating the mapping — a dropped handle is an identity that can
#: never be reconciled again.
EXTERNAL_ID_MAX_ENTRIES = 32
EXTERNAL_ID_MAX_CHARS = 512

#: The `permanence` vocabulary the ruling names. It answers "can this handle be
#: re-minted under the same subject?" — a durable directory id (Entra object id,
#: GitHub login) versus one that dies with a session (an ephemeral agent id).
EXTERNAL_ID_PERMANENCE: frozenset = frozenset({"permanent", "temporary"})

#: Accepted keys on one `externalIds` entry (#15707). Refusing unknown keys at
#: the write door prevents silent field loss before the journal is written
#: (`normalize_external_ids` narrows to this exact triple).
EXTERNAL_ID_FIELDS: frozenset = frozenset({"provider", "id", "permanence"})


def validate_external_ids(value: object, *, door: str = "create_entity") -> None:
    """Refuse a malformed ``externalIds`` payload with a 3-part AX message.

    The door-level gate (`docs/ax/ax-principles.md`, #10183): *what is wrong*,
    *why it matters*, *what to do*. It runs at the SDK write doors ONLY — the
    replay fold is lenient by design (`normalize_external_ids`), because a
    journal line is already-written history and a rebuild must not fail on one
    entry the door of the day accepted differently.

    ``provider`` and ``id`` are REQUIRED: without them the entry names no
    external handle, so storing it would be storing a claim with no referent.
    ``permanence`` is OPTIONAL and is never defaulted — an absent value means
    "the caller did not say", and coercing it to ``permanent`` would assert a
    durability the caller never claimed (the AX rule's "never silently guess
    meaning").
    """
    if value is None:
        return
    if not isinstance(value, (list, tuple)):
        raise ValueError(
            f"{door} refused externalIds: expected a list of records, got "
            f"{type(value).__name__}. "
            "Each record is {\"provider\": str, \"id\": str, "
            "\"permanence\": \"permanent\" | \"temporary\" (optional)}. "
            "Pass one record per external directory that names this Subject; "
            "the Subject's own id stays opaque and unchanged."
        )
    if len(value) > EXTERNAL_ID_MAX_ENTRIES:
        raise ValueError(
            f"{door} refused externalIds: it carries {len(value)} entries; the bound is "
            f"{EXTERNAL_ID_MAX_ENTRIES}. A mapping that large is not an "
            "identity map — split it across the Subjects it actually describes. "
            f"Send at most {EXTERNAL_ID_MAX_ENTRIES} handles for this Subject."
        )
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValueError(
                f"{door} refused externalIds[{index}]: expected a record, got "
                f"{type(entry).__name__}. "
                'Each record is {"provider": str, "id": str, "permanence": '
                '"permanent" | "temporary" (optional)}. '
                f"Fix entry {index} or drop it."
            )
        unknown = sorted(set(entry.keys()) - EXTERNAL_ID_FIELDS)
        if unknown:
            raise ValueError(
                f"{door} refused externalIds[{index}]: unknown field(s) {unknown}; "
                f"the accepted fields are {sorted(EXTERNAL_ID_FIELDS)}. "
                "The door persists only the canonical (provider, id, permanence?) "
                "triple — accepting extra keys would silently discard them before "
                "the journal is written, making them unrecoverable on replay. "
                "Drop the unknown field(s) or store extra metadata on the Subject "
                "itself."
            )
        for field in ("provider", "id"):
            raw = entry.get(field)
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(
                    f"{door} refused externalIds[{index}].{field}: it is required and must be a "
                    f"non-empty string, got {raw!r}. "
                    "The pair (provider, id) is what makes the entry findable "
                    "when an IAM layer later resolves this actor — without it "
                    "the record names nothing. "
                    f'Supply e.g. {{"provider": "entra", "id": "<object-id>"}}.'
                )
            if len(raw) > EXTERNAL_ID_MAX_CHARS:
                raise ValueError(
                    f"{door} refused externalIds[{index}].{field}: it is {len(raw)} characters; "
                    f"the bound is {EXTERNAL_ID_MAX_CHARS}. "
                    "A directory identifier is short and opaque — an oversized "
                    "value is a payload, not an id. "
                    f"Truncate or re-derive entry {index}'s {field}."
                )
        permanence = entry.get("permanence")
        if permanence is not None \
                and (not isinstance(permanence, str)
                     or permanence.strip().lower() not in EXTERNAL_ID_PERMANENCE):
            raise ValueError(
                f"{door} refused externalIds[{index}].permanence: it is {permanence!r}; the "
                f"vocabulary is {sorted(EXTERNAL_ID_PERMANENCE)}. "
                "It records whether the handle can be re-minted under this "
                "subject (a durable directory id) or dies with a session (an "
                "ephemeral agent id); a third value would make that question "
                "unanswerable. "
                "Omit the field when you do not know, or use one of the two "
                "words."
            )


def normalize_external_ids(value: object) -> list[dict] | None:
    """The canonical RECORD form of an ``externalIds`` payload, or ``None``.

    ``None`` means "nothing storable": absent, empty, not a list, or a list whose
    every entry was unusable. A partial result keeps the entries that carry a
    usable ``(provider, id)`` pair — this is the REPLAY-side normaliser, and
    dropping one malformed historical entry must not take a whole node's
    identity map (or the rebuild) down with it.

    Already-canonical input (a compact JSON string, the graph/record spelling)
    is parsed rather than re-encoded, so the function is idempotent on its own
    output — the property the doors rely on when a create forwards its props to
    an update.
    """
    import json

    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return None
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except Exception:
            return None
    if not isinstance(value, (list, tuple)):
        return None
    records: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in value:
        if not isinstance(entry, dict):
            continue
        provider = entry.get("provider")
        ext = entry.get("id")
        if not isinstance(provider, str) or not provider.strip():
            continue
        if not isinstance(ext, str) or not ext.strip():
            continue
        provider = provider.strip()[:EXTERNAL_ID_MAX_CHARS]
        ext = ext.strip()[:EXTERNAL_ID_MAX_CHARS]
        # The pair is the entry's identity: a second copy of one handle states
        # nothing new, and keeping it would make the stored bytes a function of
        # the payload's ORDER rather than of its content (#330).
        if (provider, ext) in seen:
            continue
        seen.add((provider, ext))
        record: dict = {"id": ext, "provider": provider}
        permanence = entry.get("permanence")
        if isinstance(permanence, str) \
                and permanence.strip().lower() in EXTERNAL_ID_PERMANENCE:
            record["permanence"] = permanence.strip().lower()
        records.append(record)
        if len(records) >= EXTERNAL_ID_MAX_ENTRIES:
            break
    if not records:
        return None
    records.sort(key=lambda r: (r["provider"], r["id"]))
    return records


def encode_entity_json_record_props(props: dict) -> None:
    """`_ENTITY_JSON_RECORD_PROPS` — THE ONE HOME of the Subject/Object list→JSON encode.

    Same contract as `encode_json_record_props`, one layer over: turns the
    payload's list of records into ONE compact JSON scalar so FalkorDB stores it
    (#7369), and leaves an already-canonical string untouched (so the SDK doors,
    the dedup fold and the replay fold can all call it without re-encoding).

    An empty/blank list POPS the key — the ``or None`` convention
    `flatten_search_keys_prop` uses, so a blank list never clears a stored value
    with an empty array. A non-list is popped rather than persisted: the store
    cannot hold it, and the door has already refused it loudly
    (`validate_external_ids`), so by here it is a non-canonical record and the
    honest disposition is "store nothing".
    """
    import json

    for key in _ENTITY_JSON_RECORD_PROPS:
        value = props.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            # Already canonical, or a malformed scalar the door refused. Leave a
            # canonical string alone; a malformed one is not ours to invent.
            if normalize_external_ids(value) is not None:
                continue
            props.pop(key, None)
            continue
        records = normalize_external_ids(value)
        if records is None:
            props.pop(key, None)
            continue
        props[key] = json.dumps(
            records, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False)


def decode_entity_json_record_props(props: dict) -> dict:
    """Return ``props`` with every `_ENTITY_JSON_RECORD_PROPS` key back in RECORD form.

    The read half of the encode: a graph read hands back the compact JSON scalar,
    and a consumer asked for ``externalIds`` means the list of
    ``{provider, id, permanence?}`` records, not a string it has to know how to
    parse. Non-mutating — the caller keeps its own bag — and a value that will
    not parse is left EXACTLY as stored rather than dropped, because a reader
    that silently discards a malformed identity map is the silent-drop class this
    slice exists to end.
    """
    if not props:
        return props
    out = None
    for key in _ENTITY_JSON_RECORD_PROPS:
        if key not in props:
            continue
        parsed = normalize_external_ids(props.get(key))
        if parsed is None:
            continue
        if out is None:
            out = dict(props)
        out[key] = parsed
    return props if out is None else out


# Backwards-compatible aliases from #15707 slice 2 (extended to :Object in #16632).
encode_subject_json_record_props = encode_entity_json_record_props
decode_subject_json_record_props = decode_entity_json_record_props


def flatten_search_keys_prop(props: dict) -> None:
    """R2 (#1541) D3 — THE ONE HOME of the flatten rule for
    ``_POINT_FLATTEN_LIST_PROPS`` keys (today: ``search_keys`` and, since
    ``#11682``, ``quote``).

    Those props must be FLAT space-joined STRINGS in the graph: FalkorDB's
    fulltext index (``db.idx.fulltext.createNodeIndex``, over
    ``sparse.POINT_INDEX_TEXT_FIELDS`` — ``content``/``search_keys``/``quote``
    since #11682) does NOT index array-valued
    properties (verified on server v4.16.7: a list-valued ``search_keys`` never
    matches, the flat string does). E3's canonical PAYLOAD keeps the list
    (``commit_schema`` pins ``list[str]``); the GRAPH value is derived here.

    #8006: this lives in the PROJECTION, not on the SDK write doors, because
    the projection's Point writer is the SHARED door every write reaches —
    ``TortoiseSDK.create_point``/``update_point``/``update_entity`` flatten on
    their way in, and ``EventAPI.add_point`` (the E3 producer seam, whose
    payload the SDK never touches) reaches the node only through
    ``_upsert_point_props``. Keeping the rule on the doors alone left that
    third door storing NOTHING: the list policy in ``_persist_extra_props``
    drops undeclared lists/arrays BEFORE the declared-key check, and
    ``_POINT_LIST_PROPS`` is deliberately EMPTY — an ARRAY is never the right
    answer here, it is the #5482/#5444 shape (unfindable by FTS).
    ``_upsert_point_props`` therefore applies this rule on the payload, so the
    live write and the rebuild replay agree by construction (#330 parity).

    No-op for str values, None, and absent keys (absent search_keys → no prop
    written, the pre-E3 shape). An empty/blank list POPS the key (E3's
    ``or None`` convention), so a blank list never clears an existing value.
    """
    for key in _POINT_FLATTEN_LIST_PROPS:
        value = props.get(key)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            flat = " ".join(str(s).strip() for s in value if str(s).strip())
            if flat:
                props[key] = flat
            else:
                props.pop(key, None)


def point_identifier_aliases(props: dict) -> list[str]:
    """#8933 Stage 2 — the identifier aliases this Point's INDEXED TEXT implies.

    Derived from ``content`` ∪ ``search_keys`` — the identifier channel the
    ``Point`` fulltext index already holds (two of its declared fields,
    ``sparse.POINT_INDEX_TEXT_FIELDS``, ``projection/__init__.py``) — and
    written into ``search_keys``, which is already one of its fields. So the
    alias needs **no schema change, no new indexed property and no DDL**: it is
    additive text in a channel that is already indexed.

    ⛔ ``quote`` is deliberately NOT an alias source (#11682). It is indexed
    now, but it is the speaker's PROSE, and the write-side extractor
    (``space_separated=False``) mints an alias from any explicit ``-``/``_``
    spelling whose segments include a digit run of at least
    ``MIN_DIGIT_SEGMENT_LEN`` — so prose would contribute ``iso9001`` from
    "ISO-9001" and ``q32024`` from "Q3-2024" (measured), i.e. composites that
    belong to nobody's identifier vocabulary. The alias channel is the
    extractor's own keys; the verbatim quote is the index's. (Pure-word
    hyphenations mint nothing — ``cost-effective`` and ``end-to-end`` both
    produce ``[]`` — and ``sprint2024`` from "sprint 2024" is already refused by
    the whitespace rule; this exclusion is about the digit-bearing prose
    spellings that DO mint.)

    Two properties this function deliberately has, both from the ruling:

    * **The write side is the PRECISE half.** ``space_separated=False``, so a
      document's prose cannot mint an alias ("sprint 2024" must not spend
      index space on ``sprint2024``). The read side accepts the space form
      because a person typed it, and its noise is bounded to one query.
    * **It is derived, never recorded.** The journal keeps E3's ``search_keys``
      list unchanged; a replay re-derives the same aliases from ``content``,
      so the backfill for records written before this change is the EXISTING
      rebuild path (pass 1a → ``_upsert_point_props``), not new code — and it
      is idempotent by construction.

    Returns ``[]`` when the mechanism is switched off
    (``TORTOISE_IDENTIFIER_TOKENS``) or nothing identifier-shaped is present —
    in which case the writer takes no copy and writes byte-identically to
    before. Redaction is not re-litigated here: the capture path scrubs BEFORE
    the payload reaches the projection (``sdk._redact_turn_contents``), and a
    scrub REPLACES the whole matched value (``security._REDACTION_VALUE``), so
    no secret bytes survive into the source text.
    """
    if not identifier_tokens_enabled():
        return []
    return _derive_point_identifier_aliases(props)


def _derive_point_identifier_aliases(props: dict) -> list[str]:
    """The alias derivation WITHOUT the ``TORTOISE_IDENTIFIER_TOKENS`` gate.

    Split out for the CANONICALISER only (:func:`strip_identifier_aliases`),
    and the split is load-bearing rather than tidiness (#10203 review round 7,
    F2). The switch is the ruling's fail-safe BISECT lever: an operator flips
    it to measure the feature off. A verifier whose verdict depends on the
    verifier's own environment is not a verifier — with the gate in the strip,
    `check_consistency` run under ``TORTOISE_IDENTIFIER_TOKENS=0`` against a
    graph written with it ON (the shipped default) compared the alias
    un-stripped, reported `divergence="content"` on a faithful graph, and moved
    `db_hash` (`_graph_fingerprint` reads the same canonical view), so a stored
    baseline read back as `unrecorded-mutation`. Both answers were a function of
    the process env on an unchanged journal+graph pair.

    The alias's SHAPE does not depend on whether the writer was enabled — it is
    a pure function of the view's own ``content``/``search_keys`` — so the
    canonical form must be computed unconditionally. Never call this from a
    write path; the gate belongs there.
    """
    keys = props.get("search_keys")
    if isinstance(keys, (list, tuple)):
        keys = " ".join(str(s) for s in keys)
    return identifier_aliases(
        index_text(props.get("content"), keys), space_separated=False)


def append_identifier_aliases(props: dict, aliases: list[str]) -> bool:
    """#8933 Stage 2 — write the aliases into ``search_keys`` (already FLAT).

    ``search_keys`` must already be in its canonical flat STRING form — every
    caller runs :func:`flatten_search_keys_prop` first, on the same copy. The
    append is a set difference against the tokens already present, so applying
    it twice (a replay, a re-derivation, a caller that pre-computed the alias)
    is a NO-OP rather than a growth loop, and it is capped at
    ``MAX_ALIASES_PER_POINT`` so a pathological input cannot mint an unbounded
    index value.

    Returns ``True`` when a write happened (the caller uses it only for
    diagnostics; the copy it must take is decided BEFORE this is called).
    """
    if not aliases:
        return False
    current = props.get("search_keys")
    current = current if isinstance(current, str) else ""
    present = set(current.split())
    fresh = [a for a in aliases if a and a not in present]
    if not fresh:
        return False
    if len(fresh) > MAX_ALIASES_PER_POINT:
        fresh = fresh[:MAX_ALIASES_PER_POINT]
    props["search_keys"] = " ".join([current, *fresh]).strip()
    return True


def strip_identifier_aliases(view: dict, extra=None) -> bool:
    """#8933 Stage 2 — remove the DERIVED aliases from a canonical view.

    The alias is a PURE function of the view's own ``content``/``search_keys``
    (:func:`point_identifier_aliases`), so it states nothing the view does not
    already state. Two views that agree on ``content`` and on the payload-owned
    keys are the same point whether or not the node's ``search_keys`` carries
    the derived token — which makes REMOVING it the canonical form that is
    exact on BOTH sides of a journal-replay comparison.

    Deriving it on the JOURNAL side instead (the first shape of this change,
    ``_canonical_point_fields(..., derive_identifier_aliases=True)``) measured
    as a P0 at #10203 review round 6: the revise door never derives. A content
    edit (``PointRevised`` / ``update_point``) writes ``n.content`` and does not
    touch ``search_keys`` — the ruling writes the alias AT CAPTURE — so the node
    kept the creation's tokens while the reference view minted the alias of the
    NEW content and reported ``divergence="content"`` on ``search_keys``, with
    an action ("reconcile by replaying the journal") that reproduces the same
    red. An unclearable false red on a faithful graph is the #5048/#8006/#8317
    class this checker exists to refuse. Under the strip both directions are
    clean: a MISSING alias is not a divergence (it is derived, not independent
    evidence) and neither is a stale one — the last clause is what ``extra``
    below carries, because round 9's revise door DOES retract the stale half
    from the node while the record keeps it.

    The same reasoning removes the need for a ``_PROJECTION_STATE_FORMAT``
    bump: ``db_hash`` is computed from a view this function has already
    canonicalised, so a rebuild or backfill that only ADDS aliases cannot move
    a recorded baseline into ``unrecorded-mutation``.

    ⛔ The derivation here is UNCONDITIONAL — it deliberately does NOT go
    through :func:`point_identifier_aliases`, whose ``TORTOISE_IDENTIFIER_TOKENS``
    gate is a WRITE-side switch. A canonical form that honoured the checker's own
    env would make ``check_consistency`` and ``db_hash`` answer differently about
    an unchanged journal+graph pair when an operator flips the bisect lever
    (#10203 review round 7, F2).

    ⛔ ``extra`` is the OTHER half of the same canonical form, and it is
    required for the write path to be comparable at all (#10203 review, P1).
    The strip above removes the alias of the view's CURRENT content, but a
    CONTENT EDIT also RETRACTS the aliases the PREVIOUS content derived
    (:func:`revise_identifier_aliases`), and a token the caller happened to
    supply itself is in both sets — ``create(search_keys="err4032 release")``
    over ``content="error ERR-4032 on deploy"``, then an edit to
    ``"deploy failed"``: the node keeps ``release`` while the journal side (the
    create payload, which owns the caller's keys) keeps ``err4032 release``.
    The token was invisible while it was derivable and became DECISIVE the
    moment it went stale, so ``check_consistency`` reported
    ``fields=['search_keys']`` on a FAITHFUL graph and its advice ("replay the
    journal") reproduced exactly that graph — the unclearable false red of
    #5048/#8006/#8317, reintroduced on the previous-content edge of the same
    ambiguity the current-content strip already resolves.

    The caller passes the tokens the write path retracted for THAT point,
    derived from the journal's own content history (``consistency``), so this
    stays a pure function and stays env-invariant: whether a stale alias is
    still on the node is a fact about the WRITER's ``TORTOISE_IDENTIFIER_TOKENS``
    gate at edit time, not about the graph's faithfulness — an operator
    bisecting with the switch flipped must not move the verdict.

    Returns ``True`` when the view changed.
    """
    keys = view.get("search_keys")
    if not isinstance(keys, str) or not keys:
        return False
    derived = set(_derive_point_identifier_aliases(view))
    if extra:
        derived |= set(extra)
    if not derived:
        return False
    tokens = keys.split()
    kept = [t for t in tokens if t not in derived]
    if len(kept) == len(tokens):
        return False
    if kept:
        view["search_keys"] = " ".join(kept)
    else:
        view.pop("search_keys", None)
    return True


#: The node's ``search_keys`` seen as the FLAT STRING the fulltext index needs,
#: without ever handing a LIST to a string operator.
#:
#: ``NULL`` views as the empty string (the ordinary "no vocabulary yet"
#: case). ``String`` passes through untouched, so the emitted clause is
#: byte-identical to the pre-guard one for every node this repo writes today.
#: ``List`` is flattened with the rule :func:`flatten_search_keys_prop` applies
#: to a payload, so the vocabulary it holds survives instead of being dropped:
#: ``['a','b']`` views as ``' a b'``, which ``trim(...)`` normalises in the ELSE
#: arm. Any OTHER scalar views as its own text (``7`` -> ``' 7'``), so a shape
#: no writer produces is still not silently discarded.
#:
#: ⛔ The inner ``CASE`` around the ``reduce`` source is NOT decoration. Both
#: engines evaluate/type-check a ``CASE`` arm for EVERY row, so the moment the
#: reduce's ``IN`` source is the raw property, a STRING row raises
#: ``Type mismatch: expected List or Null but was String`` even though its
#: ``WHEN`` is false (measured on the embedded lane — the naive
#: ``THEN reduce(_sk = '', _v IN n.search_keys | …)`` reds every string node).
#: Feeding ``IN`` a list-typed expression in every branch is what makes the
#: guard safe. ``typeof``/``reduce``/``toString`` and ``IS NULL`` in a searched
#: ``CASE`` were verified on the embedded lane (FalkorDBLite 4.18.3) against
#: array-, empty-array-, string-, absent- and integer-valued nodes, and
#: ``typeof(n.search_keys) = 'List'`` is already load-bearing here on BOTH
#: engines (``_array_valued_fts_prop_exists``). Idempotence re-checked by
#: applying each clause twice (#10203 review round 8, F3).
_NODE_SEARCH_KEYS_VIEW = (
    "CASE WHEN n.search_keys IS NULL THEN '' "
    "WHEN typeof(n.search_keys) = 'String' THEN n.search_keys "
    "ELSE reduce(_sk = '', _v IN (CASE WHEN typeof(n.search_keys) = 'List' "
    "THEN n.search_keys ELSE [n.search_keys] END) "
    "| _sk + ' ' + toString(_v)) END"
)


def identifier_alias_append_clauses(aliases: list[str]) -> tuple[list[str], dict]:
    """#10203 — Cypher `SET` clauses that APPEND ``search_keys``, never replace it.

    ``SET n += $extra`` can only ASSIGN, and a payload that does not carry its
    own ``search_keys`` list used to materialise the derived alias as the WHOLE
    value. Measured (review round 6, P1): `PointAdded{content: "error
    ERR-4032…", search_keys: []}` — the E3 ``PointPayload`` default spelling —
    replaced a node's stored ``"release deploy rollout"`` with ``"err4032"``,
    silently destroying the retrieval vocabulary the A4/#2070 expansion leg
    reads. The pre-#8933 writer popped the blank list and wrote NOTHING, so the
    node kept its value; this restores that outcome while still landing the
    alias.

    Each clause is the same set difference :func:`append_identifier_aliases`
    does in Python, evaluated against the NODE's own value, so it is idempotent
    (a replay, a re-derivation, a repeated emit) and needs no read. The
    containment test pads with spaces: a bare ``CONTAINS`` would treat
    ``err4032`` as present inside ``xerr40321``.

    ⛔ The NODE side is TYPE-GUARDED (:data:`_NODE_SEARCH_KEYS_VIEW`), because
    ``search_keys`` can be an ARRAY in a graph this repo maintains and
    ``' ' + <list>`` is not a string expression (#10203 review round 8, F3).
    Measured on the embedded lane at the previous head: the whole
    ``_persist_extra_props`` statement raised ``Type mismatch: expected String
    or Null but was List``, so a write whose only job was to add one alias
    ABORTED. :func:`flatten_search_keys_prop` flattens the PAYLOAD, never a node
    value that predates the flatten rule, and
    ``_array_valued_fts_prop_exists``/``_array_fts_prop_rows`` exist
    precisely because such rows can be present at any time.

    Returns ``(clauses, params)`` for ``_persist_extra_props``.
    """
    clauses: list[str] = []
    params: dict = {}
    for i, token in enumerate(aliases):
        if not token:
            continue
        name = f"alias{i}"
        params[name] = token
        clauses.append(
            "SET n.search_keys = CASE "
            f"WHEN (' ' + {_NODE_SEARCH_KEYS_VIEW} + ' ') "
            f"CONTAINS (' ' + ${name} + ' ') "
            "THEN n.search_keys "
            f"ELSE trim({_NODE_SEARCH_KEYS_VIEW} + ' ' + ${name}) "
            "END")
    return clauses, params


def _flat_search_keys_value(value) -> str:
    """#10203 — ANY ``search_keys`` value a NODE can hand back, as one string.

    A node's value crosses the driver boundary as a ``list`` whenever the array
    shape is present, and that state is reachable at any time —
    :data:`_NODE_SEARCH_KEYS_VIEW` and ``_array_valued_fts_prop_exists`` exist
    for exactly that reason (a later ``update_entity``'s ``SET n += $props`` has
    no flatten, #5482; a RESTORE/DR graph carries them). ``str(value)`` on a list
    is NOT the value — it is ``"['alpha', 'beta']"`` — so joining it directly
    silently REPLACED the whole stored vocabulary with the new alias, which is
    the loss ``revise_identifier_aliases``'s own docstring forbids (#10203
    review round 9, F1).

    ``None``/absent flattens to ``""``; a string is returned as-is; a sequence
    is space-joined token-wise (the same rule
    :func:`_derive_point_identifier_aliases` applies to the node value for the
    ``stale`` half), and any other scalar contributes its own text rather than
    disappearing.

    This is the read-side counterpart of :func:`flatten_search_keys_prop`, which
    applies the same rule to a PAYLOAD: an array is never a legal stored form,
    so flattening it on the way in loses nothing.
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set, frozenset)):
        return " ".join(str(v).strip() for v in value if str(v).strip())
    return str(value)


def revise_identifier_aliases(*, new_content, old_content, old_search_keys,
                              caller_search_keys=None) -> str | None:
    """#10203 — the ``search_keys`` value a CONTENT EDIT must store.

    A content edit is not a capture: the ruling writes the alias AT CAPTURE, so
    a revision has to RECOMPUTE the derived part rather than leave the creation's
    token on the node. Without this, an edit that introduces an identifier never
    indexes it, and an edit that REMOVES one leaves a stale alias behind that
    still matches the old code — measured both ways at review round 6.

    The rule, in the same shape the SDK already applies to the OTHER derived
    fields on a content edit (``content_hash`` #1904, the vector #4208):

      * ``base`` = what the caller supplied now, else the node's own value
        MINUS the aliases its PREVIOUS content derived (those are the stale
        ones; a non-alias key is never touched, so the retrieval vocabulary an
        earlier write established survives);
      * ...plus the aliases THIS content derives (``space_separated=False`` —
        the write side stays precise, per ``point_identifier_aliases``).

    Returns the flat value, or ``None`` when nothing is left — the caller must
    REMOVE the property (``SET n.search_keys = null``), never store ``""``.

    One read is owed: the node's previous ``content``/``search_keys`` is what
    says which tokens are stale, and it is not in the event. The caller passes
    it in, so this stays a pure function (the ``_revise_point``/``update_point``
    doors read it in the SAME round trip as the write).

    ⛔ ``old_search_keys`` is a NODE VALUE, so it can be a LIST (see
    :func:`_flat_search_keys_value`). Both callers pass the raw column —
    ``MATCH (n:Point {id:$id}) RETURN n.content, n.search_keys`` — and FalkorDB
    hands an array property back as a Python ``list``. Treating a non-``str`` as
    empty discarded every stored token and returned the new content's alias
    alone (or ``None``, which both doors write as ``SET n.search_keys = null``),
    destroying the retrieval vocabulary the A4/#2070 expansion leg reads — the
    same loss the ADD door's append-vs-assign fix prevents, through the door it
    did not cover (#10203 review round 9, F1).
    """
    if caller_search_keys is not None:
        # The caller OWNS the list in this call: replace rather than merge, so a
        # removed key really goes away. The old aliases cannot leak into it.
        base = _flat_search_keys_value(caller_search_keys)
    else:
        stale = set(point_identifier_aliases(
            {"content": old_content, "search_keys": old_search_keys}))
        current = _flat_search_keys_value(old_search_keys)
        base = " ".join(t for t in current.split() if t not in stale)
    base = " ".join(base.split())
    tokens = base.split()
    for alias in identifier_aliases(
            index_text(new_content, base), space_separated=False):
        if alias and alias not in tokens:
            tokens.append(alias)
    return " ".join(tokens) or None


def _or_absent(value: Any, default: Any) -> Any:
    """``value`` unless it is ``None`` — the ONLY shape this fold treats as silence.

    `#9721` review cycles 2 and 9. ``dict.get(k, default)`` fires on an ABSENT key
    only, so a producer that sends an explicit ``null`` used to put ``None`` in
    the Event ``props`` map, and ``SET e += $props`` REMOVES a null-valued key —
    one record shape (a ``NULL`` column) produced two different live nodes. But a
    bare ``value or default`` over-corrects in the OTHER direction: ``""`` is
    falsy, so an explicit empty ``classificationLevel``/``format`` would be
    rewritten to ``'internal'``/``'jsonl'`` while the record stores ``''``, which
    is a STATED value and therefore a warm/cold divergence of its own.
    """
    return default if value is None else value


# Both live writes and snapshot restores merge only explicit type IDs into
# the disconnected metadata node. The entity's properties stay on n.
_MERGE_TYPE_PINS = "MERGE (p:Meta {key:pinKey}) SET p += $pins "


def _other_source_owns_url(g: Any, document_id: str, raw_url: str,
                           canonical_url: str) -> bool:
    """Does another Source (or its recovery pin) own this URL spelling?

    Mirrors `record_projection`'s DocumentCreated ownership guard: a supplied
    `url` owned by a different Source must not reclassify that Source onto this
    document, so the document falls back to its own id as its lookup address.
    """
    rows = g.query(
        # In Cypher `s.id <> $id` is NULL (not TRUE) for an id-less legacy
        # :Source, so the IS NULL arm is load-bearing (see the same trap at
        # `_event_plain_merge`'s survivor sweep).
        "MATCH (s:Source) WHERE (s.id IS NULL OR s.id <> $id) "
        "AND (s.url IN [$raw, $cu] OR s.canonicalUrl IN [$raw, $cu]) "
        "RETURN s.id LIMIT 1",
        params={"id": document_id, "raw": raw_url, "cu": canonical_url},
    ).result_set
    if rows:
        return True
    rows = g.query(
        "MATCH (p:Meta) WHERE p.key STARTS WITH 'skos:Source:' AND p.key <> $own "
        "AND (p.sourceUrl IN [$raw, $cu] OR p.sourceCanonicalUrl IN [$raw, $cu]) "
        "RETURN p.key LIMIT 1",
        params={"own": "skos:Source:" + document_id,
                "raw": raw_url, "cu": canonical_url},
    ).result_set
    return bool(rows)


def _restore_source_owner(g: Any, owner: str) -> bool:
    """Recover both raw axes and effective IDs before any writer supplies defaults."""
    # Only a surviving pin permits rehydration. Deletion removes it.
    restored = _EntityHandlers._exec_skos_cypher(
        g,
        "MATCH (p:Meta {key:'skos:Source:' + $id}) WHERE p.sourceUrl IS NOT NULL "
        "MERGE (s:Source {id:$id}) ON CREATE SET s.url=p.sourceUrl, "
        "s.sourceKind=coalesce(s.sourceKind, p.sourceKind, 'document'), s.documentKind=p.sourceDocumentKind, "
        "s.canonicalUrl=p.sourceCanonicalUrl, s.kindConceptId=coalesce(p.kind,p.sourceKindId), "
        "s.genreConceptId=coalesce(p.genre,p.sourceGenreId), s.ingestedAt=coalesce(s.ingestedAt, $now) RETURN s.id",
        {"id": owner, "now": _now_iso()},
    ).result_set
    return bool(restored)


# Registration and reference mints must agree on retired identities.
_SOURCE_OCCUPANCY = (
    "OPTIONAL MATCH (p:Meta {key:'skos:Source:' + $id}) "
    "OPTIONAL MATCH (s:Source {id:$id}) "
    "OPTIONAL MATCH (b:Meta {owner:$id}) WHERE b.key STARTS WITH 'skos:SourceEdit:' "
    "WITH s,p,count(b) AS bindings, collect(b.releasedSessionUrl) AS released "
)


# Registration and document writes fill missing kinds without inferring
# from a different raw value. Explicit assignments are applied separately.
_SOURCE_KIND_UPDATE = (
    "s.kindConceptId = coalesce(s.kindConceptId, CASE WHEN coalesce(s.sourceKind, '') IN ['', $sk] "
    "THEN $kcid END), "
    "s.sourceKind = CASE WHEN coalesce(s.sourceKind, '') = '' THEN coalesce($sk, s.sourceKind) "
    "ELSE s.sourceKind END, "
)


class _SourceType(NamedTuple):
    """A retained raw value and its effective assignment, which may be absent."""

    raw: str | None = None
    concept: str | None = None

    def raw_or(self, default: str | None) -> str | None:
        # An empty genre is a metered document. An empty kind is not
        # a license for a reference to supply an inferred assignment.
        return self.raw if self.raw is not None else default


def _resolve_source_stub(
    g: Any, ref: str, *, document: bool = False, registration: bool = False, restore_document: bool = False,
) -> tuple[SourceKey, str, _SourceType, _SourceType]:
    """Recover a cold Source's identity, canonical address and effective types for reference-only writes.

    A reference supplies no Source assignments. In particular, the enclosing
    Event's own kind must never pin the Source. Read the surviving metadata
    before MERGE so even a URL-only reference can reuse an opaque id.
    """
    from tortoise.projection import _writable_id

    if not _writable_id(ref):
        source = resolve_source(g, ref)
        return source, normalize_source_url(source.url), _SourceType(), _SourceType()

    # Resolve current addresses before IDs. Only p.kind and p.genre
    # override later revisions. Inferred IDs are for rehydration alone.
    fields = (
        "RETURN p.key, p.sourceUrl, p.sourceCanonicalUrl, "
        "coalesce(p.kind, p.sourceKindId), coalesce(p.genre, p.sourceGenreId), "
        "p.sourceKind, p.sourceDocumentKind "
    )
    # Mirror resolve_source: canonical matches win, ordered by stored URL.
    # A raw-only match is usable only if there is a single owner.
    normalized = normalize_source_url(ref)
    rows = _EntityHandlers._exec_skos_cypher(
        g,
        "MATCH (p:Meta) WHERE p.key STARTS WITH 'skos:Source:' AND "
        "(p.sourceUrl = $ref OR p.sourceCanonicalUrl IN [$ref, $cu] OR "
        "(p.sourceCanonicalUrl IS NULL AND p.sourceUrl = $cu) OR p.key = $stable) "
        "WITH p ORDER BY CASE WHEN p.sourceCanonicalUrl = $cu THEN 0 "
        "WHEN p.sourceCanonicalUrl = $ref THEN 1 "
        "WHEN p.sourceCanonicalUrl IS NULL AND p.sourceUrl IN [$ref, $cu] THEN 2 "
        "WHEN p.key = $stable THEN 3 ELSE 4 END, p.sourceUrl, p.key LIMIT 2 "
        + fields,
        {"ref": ref, "cu": normalized, "stable": "" if registration else f"skos:Source:{ref}"},
    ).result_set
    # Already registered owners win. A legacy spelling can be adopted before
    # a raw match registered elsewhere. Between two legacy spellings the
    # live resolver adopts both and takes the first URL in byte order.
    # Two unregistered owners with identical URLs remain ambiguous.
    legacy = bool(rows and rows[0][2] is None and rows[0][1] in (ref, normalized))
    if legacy and len(rows) == 2 and rows[1][2] is None and rows[0][1] == rows[1][1]:
        return SourceKey(id="", url=ref), normalized, _SourceType(), _SourceType()
    stable = bool(rows and not registration and rows[0][0] == f"skos:Source:{ref}")
    if legacy or stable:
        rows = rows[:1]
    compare_owner = legacy or bool(rows and rows[0][2] in (normalized, ref))
    source = resolve_source(g, ref, canonical_only=compare_owner)
    if source.exists and (not _writable_id(source.id) or not _writable_id(source.url)):
        return source, "", _SourceType(), _SourceType()
    # A live canonical match wins unless an earlier owner was evicted.
    # An ID-only hit can instead be a retired URL with a new current owner.
    live_address = source.exists and (source.id != ref or (source.url == ref and not rows))
    if live_address and (
        not compare_owner
        or (source.url, "skos:Source:" + source.id) <= (rows[0][1] or ref, rows[0][0])
    ):
        if rows and rows[0][0] == "skos:Source:" + source.id:
            _, _, _, kind, genre, sk, dk = rows[0]
            return source, normalized, _SourceType(sk, kind), _SourceType(dk, genre)
        return source, normalized, _SourceType(), _SourceType()
    if not rows:
        if registration:
            # An ID spelling that resolves to the live owner addresses that
            # owner directly: keep its stored url instead of re-filing the id
            # as a new URL spelling. A URL spelling still names an address, so
            # a former owner's literal or deterministic ID is not evidence
            # that it still owns the URL.
            if source.exists and source.id == ref:
                return source, normalize_source_url(source.url), _SourceType(), _SourceType()
            return SourceKey(id=source.id, url=ref, alias=ref), normalized, _SourceType(), _SourceType()
        if source.exists:
            return source, normalize_source_url(source.url), _SourceType(), _SourceType()
        # Literal IDs were already considered above. A mint's derived
        # key may still belong to a Source that moved. In that case this
        # address has no current endpoint, even if the owner is evicted.
        if not document:
            occupied = _EntityHandlers._exec_skos_cypher(
                g,
                _SOURCE_OCCUPANCY
                + "RETURN s.id, p.key, bindings - size([url IN released WHERE url = $ref])",
                {"id": source.id, "ref": ref},
            ).result_set
            if occupied and any(occupied[0]):
                return SourceKey(id="", url=ref), normalized, _SourceType(), _SourceType()
    if len(rows) == 1 or (rows and rows[0][2] in (normalized, ref)):
        key, url, canonical, kind, genre, sk, dk = rows[0]
        if canonical is None and url and (legacy or stable):
            canonical = normalize_source_url(url)
            # The same adoption as resolve_source, for a retained owner that
            # need not be resident. Never replace a concurrent registration.
            _EntityHandlers._exec_skos_cypher(
                g,
                "MATCH (p:Meta {key:$key}) WHERE p.sourceUrl = $url "
                "AND p.sourceCanonicalUrl IS NULL SET p.sourceCanonicalUrl = $cu",
                {"key": key, "url": url, "cu": canonical},
            )
        sid = key.removeprefix("skos:Source:")
        if restore_document and url and (not source.exists or source.id != sid):
            _restore_source_owner(g, sid)
        url = url or ref
        source = SourceKey(id=sid, url=url, exists=True, alias=url if ref == sid else ref)
        return source, canonical or normalize_source_url(url), _SourceType(sk, kind), _SourceType(dk, genre)
    if rows:
        # Several raw matches without a canonical winner. Do not mint a
        # third owner or fan out an edge to the candidates.
        return SourceKey(id="", url=ref), normalized, _SourceType(), _SourceType()
    # Only an unambiguous assignment can identify a missing Source. A
    # document's own id is authoritative when minting a genuinely new stub.
    if document:
        source = SourceKey(id=ref, url=ref, alias=ref)
    return source, normalize_source_url(source.url), _SourceType(), _SourceType()


# The position belongs to the binding, including a refused binding. A live
# write must not spend a second graph node just to retain a journal ordinal.
_SOURCE_POSITIONS = (
    "SET b.sourceAlias=coalesce(b.sourceAlias, $sourceAlias), "
    "b.sourcePositions=CASE WHEN $position < 0 OR $position IN coalesce(b.sourcePositions, []) "
    "THEN b.sourcePositions ELSE coalesce(b.sourcePositions, []) + [$position] END "
)


# Set by `live_write.write` around `projection.apply` so callers can tell
# whether the `:Point` `MERGE` query already persisted the node before
# post-MERGE edge/link writes raised, and whether `apply` returned via `_skip()`.
_POINT_PROPS_PERSISTED_OBSERVER: ContextVar[Callable[[str], None] | None] = ContextVar(
    "tortoise_projection_point_props_persisted_observer",
    default=None,
)
_FOLD_SKIPPED_OBSERVER: ContextVar[Callable[[object], None] | None] = ContextVar(
    "tortoise_projection_fold_skipped_observer",
    default=None,
)


def _live_write_note_point_props_persisted(point_id: str) -> None:
    obs = _POINT_PROPS_PERSISTED_OBSERVER.get()
    if obs is not None:
        obs(point_id)


def _live_write_note_fold_skipped(event: object) -> None:
    obs = _FOLD_SKIPPED_OBSERVER.get()
    if obs is not None:
        obs(event)


class _EntityHandlers:
    """Mixin: entity upsert/delete methods for FalkorProjection."""

    # #2958/#5004: the per-rebuild-pass warning de-dup sets. Declared HERE so
    # mypy does not have to infer them from the runtime
    # `getattr(...)`/chained-assignment sites below: leaving them undeclared
    # built a PARTIAL type that never resolved and surfaced as a spurious
    # `Cannot determine type of "_deny_drop_warned" [has-type]` at its OTHER
    # assignment (`rebuild_all` in `projection/__init__.py`) — verified by
    # bisecting the mypy failure to this file.
    _deny_drop_warned: set
    _embed_identity_warned: set

    # Event dict keys that are never stored as node properties (#228).
    _META_KEYS: frozenset = frozenset({
        "type",              # event type
        "projection_version",# internal version tracking
        "version",           # event format version
        "about_entities",    # handled as graph edges
        "authoredBy",        # handled as authoredBy edge
        "ownedBy",           # handled as ownedBy edge
        "managedBy",         # handled as managedBy edge
        "aboutSubject",      # handled as aboutSubject edge
        "aboutObject",       # handled as aboutObject edge
        "aboutEvent",        # handled as aboutEvent edge
        "aboutPoint",        # handled as aboutPoint edge
        "aboutDocument",     # handled as aboutDocument edge
        # #3947 review (security): the capture turn loop's session-container
        # link. A structural EDGE carrier exactly like the `about*` keys above
        # — never a node property. The replay reads it from the RAW envelope
        # before `_norm` (`{**ev, **ev["point"]}`) can splice the payload over
        # it, so a point key of the same name cannot shadow (or forge) it; this
        # entry makes `_persist_extra_props` drop an IN-PAYLOAD forgery (its
        # `skip` set is `_META_KEYS | handled_keys`), which is the only way the
        # key can reach a node at all — the envelope half never enters the
        # payload dict the extra-props walk reads. It sits here rather than in
        # `_POINT_DENY` because that list is for payload keys the replay
        # DELIBERATELY drops, and a forgery is not a policy-drop; the boundary
        # rejects in `sdk._sanitize_props` / mcp `_SERVER_MANAGED_PROPS` are
        # where a tenant is told no.
        "contains_session",
        # #14691 Wave 2 PR-B: additive Event provenance source carrier
        # (`(Source)-[:references]->(Event)` on both live write and replay,
        # without triggering `_materialize_connector_source`'s edge sweep).
        "provenance_source_url",
        "provenance_source_kind",
        # #15707 axis 3: the recording audit trail is ENVELOPE metadata (beside
        # `actor_user_id`, which is not here because `#2600` scopes it to the
        # event payload). It must never become a node property: a per-node copy
        # would be a second home for one fact, would have to be folded through
        # live/replay/record, and would drift. Owners' ruling 2026-12-09 is
        # explicit — envelope + `audit_events.detail`, never `recordedBy` on a
        # node.
        "recorded_by", "_skos_inferred",
        "recording_context",
        # #10017 R2: the cache TIER is a placement declaration, never a node
        # property. Same shape as `contains_session` above — it rides a record
        # envelope, and `_persist_extra_props`' skip set is the only thing
        # stopping a `PointAdded` that carries it from putting it on a `:Point`
        # while a record-sourced rebuild (which drops it via the record's props
        # strip) does not: the two rebuild routes would then diverge on a
        # property, which is the failure #10017 exists to remove.
        "cache_tier",
        # #11821 P0: the journal payload's vector WIDTH (`f32` / `f64`). It is a
        # description of the journal's ENCODING, so no label may carry it: the
        # point fast-path owns it in `_POINT_HANDLED`, and this entry is what
        # stops the OTHER payload shapes that now stamp it — an `EventRecorded`
        # from `_journal_event_raw_write`, whose props reach `_upsert_event`'s
        # extra-props walk — from putting a live-only-ish property on a `:Event`
        # a record-sourced rebuild would not reproduce.
        "embedding_width",
        "embedding_omitted",
        # Lane L5 (#5097): the `SourceCreated` record's OWN discriminator, set by
        # the one producer whose record COMPLETES an existing stub instead of
        # creating a Source (`sdk._materialize_session_source`'s trailing
        # record). `_upsert_source` reads it as a PARAMETER, never as a node
        # property: it selects the ON CREATE arm's non-creator form and admits
        # the capture writer's replay-only props. It sits here so
        # `_persist_extra_props` can never put it on a `:Source` — the same
        # reason `_stub` (the Event stub discriminator) is in `_SUBJECT_HANDLED`
        # / `_OBJECT_HANDLED`, and it is not a declared node prop.
        "_stub_completion",
        # #9710: the record-only column spelling / camelCase alias of the same
        # discriminator — never a node property (same home as `_stub_completion`).
        "stub_completion", "stubCompletion",
        # #9451: the SIBLING discriminator on the same `SourceCreated` record, and
        # for the same reason it belongs here — a payload key that decides replay
        # behaviour is server-managed, not a node property. Only
        # `sdk._materialize_session_source` (this version) sets it; it says "the
        # record's `ingestedAt` is the instant the live write STORED, read back
        # from the node", which is what licenses `_upsert_source`'s ON MATCH arm
        # to apply that value. A record written before #9451 carries no marker, so
        # the arm stays the no-op it always was for those lines (a legacy `now`
        # must not start MOVING an instant the pre-fix replay reproduced
        # faithfully — #9451 review round 3, ISSUE 2).
        "_ingestedAtStored",
        # journal meta keys (epic #900 T3, §4.2 cycle-16/17): the SDK's
        # _emit_event style-3 lines carry event_id/ts/initiated_by (+agent_id
        # on api._emit) + corrects — structural, never node properties. One
        # global skip-set keeps live/replay consistent across entity types.
        # #2600: actor_user_id rides every SDK journal envelope (_emit_event
        # stamps it inline) — rebuild replay must NOT leak it as a node
        # property (the live apply-dict is built from sanitized props that
        # exclude it).
        "event_id",
        "ts",
        "initiated_by",
        "agent_id",
        "actor_user_id",
        "corrects",
        # #16224: the connector event's stable Object id (`targetObjectId`) is
        # a replay coordinate the live fold and record replay READ; it is not
        # Event content. A payload key that decides replay behaviour is
        # server-managed, not a node property — same home as `_stub_completion`.
        # It must stay in the durable journal payload (`_LIFECYCLE_EVENTS_SQL`
        # reads it), so it is deliberately NOT in `ENVELOPE_KEYS`.
        "targetObjectId",
    })

    # Keys explicitly handled by each _upsert_* method.
    _SUBJECT_HANDLED: frozenset = frozenset({
        "id", "name", "subject_kind", "subjectKind", "createdAt", "embedding",
        # #7936: the event-stub discriminator is projection-owned — an
        # EventRecorded replay must NOT persist a caller-forged `_stub` via
        # _persist_extra_props (it would then be read back by the
        # first-registration probe). Mirrors the Object set below.
        "_stub",
        # #12047 review F-A: projection-owned, ON CREATE only (see the MERGE
        # clause), exactly like `name` — this set is what keeps a caller prop off
        # the `SET n += $extra` lane, which applies ON MATCH.
        "canonical_name",
        "status",  # #1423: status is projection-owned — a SubjectAdded replay
        # must NOT rewrite it via _persist_extra_props (the clobber guard ported
        # from #1350's Object clause: a re-mention of a superseded team/role/
        # person cannot reset superseded→live). Mirrors _OBJECT_HANDLED below.
        # #15708: `aliases`/`_aliasText` are written by their OWN union clause
        # below (never by the raw extra-props lane), so a replay restores the
        # exact array the live write unioned. `_aliasText` is the derived flat
        # mirror RediSearch can index (#5444); it is never caller-supplied.
        "aliases", "_aliasText",
        "kindConceptId", "kind_concept_id",
    })
    _OBJECT_HANDLED: frozenset = frozenset({
        "id", "name", "object_kind", "objectKind", "createdAt", "title",
        # #7936: the event-stub discriminator (see _SUBJECT_HANDLED): kept out
        # of the extra-props persistence lane so a caller prop can never seed
        # the first-registration probe's exclusion.
        "_stub",
        "canonical_name",  # #12047 review F-A: ON CREATE only (see _upsert_subject)
        "embedding", "status",  # #1350: status is projection-owned — an
        # ObjectRegistered replay must NOT rewrite it via _persist_extra_props
        # (the clobber guard: superseded stays superseded on re-mention).
        # #15708: own union clause, exactly as on :Subject above.
        "aliases", "_aliasText",
        "kindConceptId", "kind_concept_id",
    })
    _DOCUMENT_HANDLED: frozenset = frozenset({
        "id", "title", "document_kind", "documentKind", "content",
        "topics", "summary", "session_id", "event_id", "doc_status",
        "source_path", "format", "embedding", "updatedAt",
        "about_entities", "objectKind", "status",
        # epic #900 T3 (§4.1 route pin): the indexer's source_url override
        # (→ the #205 auto-wire target) and the embedding-suppression flag
        # ride the journaled DocumentCreated event but must NEVER persist as
        # node props (_persist_extra_props skip-set membership).
        "source_url",
        "suppress_embedding",
        "kindConceptId", "kind_concept_id", "genreConceptId", "genre_concept_id",
    })
    _EVENT_HANDLED: frozenset = frozenset({
        "id", "eventId", "eventKind", "event",
        "subject", "object", "startedAt", "endedAt",
        "parentEvent", "participants", "classificationLevel",
        "format", "embedding",
        "kindConceptId", "kind_concept_id",
        "aboutSubject", "aboutObject", "aboutEntities", "objectType", "uses",
        "childEvents", "scopedFacts",
        # #8019: the connector content carrier. `itemState` is the canonical
        # projection the version digest reads — it is a dict, so
        # `_is_persistable_prop_value` would drop it anyway; naming it here
        # declares that it is an envelope field, not Event content. `labels`
        # and `assignees` are declared for the same reason (a connector event
        # that ever emits them top-level must not grow the Event surface).
        # `title` is deliberately NOT added: meeting Events persist their
        # title through this same skip set (`sdk._meeting_event_write` →
        # `_event_guarded_merge`), and `backfill_sources` reads it back — the
        # connector content fields ride `itemState` instead of the envelope.
        "itemState", "labels", "assignees",
        # #8398 (review P2-2): `aboutLinks` is the ``EventRecorded`` record's
        # edge DATA, never Event content — the links are wired as graph edges
        # and must not become node properties. It was dropped only
        # incidentally, by ``_is_persistable_prop_value`` filtering a list of
        # dicts; a FLAT list is a persistable value, and measured, replaying
        # such a record yielded ``node aboutLinks = [['aboutObject:obj-1']]``
        # — a property live never had. DECLARING it here makes the drop a
        # property of the skip set rather than of a value's shape.
        "aboutLinks",
        # #8010: the Slack/Linear connectors' full-text hash. It is an EDIT
        # SIGNAL, not node content — the raw text it hashes must not reach the
        # graph, and an undeclared digest string would be a persistable prop
        # (the open passthrough the #3998 note below closes for :Source).
        # Declared here so it rides the version digest without growing the
        # Event surface.
        "textDigest",
        # #2788: `name` / `eventStatus` / `createdAt` are deliberately NOT in
        # this skip set — the omission is what lets `_persist_extra_props`
        # carry them onto the node (its skip is `_META_KEYS |
        # _EVENT_HANDLED`). This is a PROP lane, never a projection-owned STATE
        # lane: an Event is a dated fact (§4.5), so no fold reads any of the
        # three back into Event state. `status` is still not in this skip set —
        # and since #15147 (which reverses #13100) it is PROJECTION-OWNED STATE
        # that rides this lane by DESIGN: the record's `event` table has no
        # `status` column, so the extras lane is the only place a projection-owned
        # Event field can land. The write DOORS enforce it (the four words plus the
        # decision state table, `live.refuse_event_lifecycle_state`) and the
        # consistency gate compares it (`consistency._STATUS_COMPARED_LABELS` now
        # names `Event`). Of the three omitted
        # keys, only `name` has a reader (what `sdk.backfill_about_entities` did
        # — that reader was deleted by #4282, so today nothing reads it);
        # `eventStatus` is an INGEST marker
        # (`pending` → `indexed`, written by the session/meeting indexers), not a
        # state read and not a lifecycle word. The typed commit path cannot populate the lane at
        # all — `CommitEvent` is `extra="forbid"` (`commit_schema.py`) — so
        # only in-tree SDK/indexer writers reach it. The pack-declared fold
        # generalization is Object-scoped and does NOT extend to Events
        # (#2729); #2725 answered the Event-carries-state question "no".
        #
        # #10000 / D1 (§9.1): `story_arc` is NOT Event content either, and this
        # skip set is the `EventRecorded` fold's ONLY write filter
        # (`_persist_extra_props` skips `_META_KEYS | _EVENT_HANDLED`, and the
        # same fold is the live writer AND the replay writer — `rebuild_all`
        # calls it), so the entry is what denies the route on BOTH sides at
        # once. MEASURED at #10389's review head, before this entry: one SDK
        # call `create_event("probe-event-door5", "AgentSession",
        # story_arc=<prose>, project="kept-228")` (the door behind the MCP tool
        # `tortoise_create_event`) left `e.story_arc` = the PROSE on the node,
        # `e.project` = `kept-228`. MEASURED after it: `e.story_arc` reads back
        # `None` and `e.project` still lands, so the entry is ONE key and not a
        # blanket refusal of the passthrough (#228). ⚠️ That narrows `#228` on
        # this fold deliberately; the departure is marked ON `#228` with an
        # `OVERRIDES:` line (`#issuecomment-6544613785`).
        # ⛔ ONTOLOGY §4.4 declares `story_arc` on `:Source` only, so on
        # `:Event` it was an UNDECLARED property riding the open passthrough —
        # the same #3998/D30 shape this change closes for the document fold.
        # Do NOT cite this entry as evidence a legacy `:Event` cannot be READ:
        # `:Event` has no read filter, so a node that already carries the key
        # still reads it back.
        "story_arc",
        # #1843 (Slice 1a): the connector event's SOURCE reference target
        # (`sourceObjectId`) is a replay coordinate the materializer READS to
        # wire `(Source)-[:references]->(Object)` — the same envelope-routing
        # shape as `targetObjectId` (#16224, which lives in `_META_KEYS`).
        # Declared here (the Event's own handled set) so the extra-props lane
        # can never put it on an `:Event` node; the durable journal payload
        # still keeps it (it is deliberately NOT in `ENVELOPE_KEYS`).
        "sourceObjectId",
    })
    # #3998 (D30): the DECLARED extra-property surface of a :Source. The graph
    # is the INDEX of the raw, not its store — so this is a CLOSED set, not an
    # open passthrough (mirroring `_POINT_LIST_PROPS`' undeclared-list denial).
    #
    # ⛔ A blocklist of payload KEY NAMES is not a fix and cannot be one:
    # measured on the open passthrough, `text`, `snippet`, `excerpt`,
    # `transcript`, `bodyText`, `rawText`, `raw_text`, `data`, `blob`, `bytes`,
    # `payloadText`, `contentText`, `content_text`, `fullText`, `full_text` AND
    # a list-valued `chunks` ALL persisted a 2 KB raw body verbatim on the node,
    # so "0 raw payload bytes" was false for every name nobody had thought of
    # yet. Declaring the surface is what makes the criterion a property of the
    # WRITE PATH rather than of a list someone must keep extending.
    #
    # ⛔ Enforced HERE, not only in the SDK: `create_source` is not the only
    # producer — `rebuild_all` replays `SourceCreated` through this same method,
    # so a journal written while the passthrough was open would otherwise
    # re-materialise its payload on every rebuild, the documented recovery path
    # restoring the exact bytes the contract forbids.
    # #3998 (D30): the full DECLARED node-property surface of a :Source — the
    # single source of truth for "what may be on this node". Three things read
    # it: the closed passthrough below (:data:`_SOURCE_EXTRA_PROPS` is its
    # extra-props subset), the generic entity write in `sdk._update_entity`
    # (which reaches `:Source` too and would otherwise bypass the declaration),
    # and the provenance read, which filters the returned bag to it rather than
    # handing back whatever a pre-#3998 writer left behind.
    #
    # ⚠️ WHAT THIS DOES AND DOES NOT ESTABLISH. It establishes that the node's
    # property surface is DECLARED: a caller-supplied property map cannot carry
    # an undeclared key onto a `:Source` — and so no un-named-in-advance spelling
    # of a raw payload can reach the node — on the caller-prop write paths
    # (`create_source`/`_upsert_source`, `_update_entity`) and on journal replay
    # (the `EntityMutated` fold arm below). It does NOT bound the VALUES of the
    # declared metadata fields: a caller who deliberately writes a 2 KB body
    # into `title` still stores 2 KB under `title`. Bounding those is a value
    # policy for short metadata (what IS the maximum title?), which is a product
    # decision this change does not take — stated here rather than implied away.
    #
    # This is the set of properties that may APPEAR on the node, which is why it
    # is what the READ filter and the fold consult. It is deliberately BROADER
    # than `_SOURCE_EXTRA_PROPS` (what a CALLER may set through the passthrough):
    # `reliability*` is minted by an in-tree producer, not by a caller, so it
    # must survive the read filter and must still be refused on the write side.
    # `test_the_declaration_covers_every_in_tree_source_writer` enforces that
    # this stays a superset of what the in-tree writers actually produce — the
    # check whose absence let `reliability*` be dropped from the read bag.
    _SOURCE_NODE_PROPS: frozenset = frozenset({
        # identity
        "id", "url", "canonicalUrl", "urlAliases", "sourceKind", "externalId",
        # version
        "contentHash", "version", "ingestedAt", "updatedAt", "sourceDate",
        # #3644 (§4.6 window half): the CURRENT version's valid-time start.
        # Declared because it IS written to the node now, and the declaration is
        # the read filter's contract (an undeclared property is dropped from
        # every read bag — the #3998 'declared vs dropped' class). `validTo` /
        # `expiredAt` are deliberately NOT declared yet: no writer writes them
        # on a `:Source` (the removal field is #3590 S2's decision), so
        # declaring them would open a read/write surface with nothing behind
        # it. The PRIOR version's close is a journal fact on the
        # `SourceVersioned` record (`previousValidTo`), not a node property.
        "validFrom",
        # availability (#3998 — the third value on the source record)
        "rawState", "rawStateAt",
        # transient merge token (`_index_source_merge`'s `s.__runId = $rid`).
        # Declared because the declaration is "the single source of truth for
        # what may be on this node" and this IS written to the node: measured,
        # `create_source(url, k, _merge_run_id="RID")` leaves `__runId` on the
        # node. It is read back only by raw Cypher and removed best-effort, so
        # declaring it is what keeps the coverage invariant true (#5196
        # review round 3, P2).
        "__runId",
        # declared metadata
        "title", "format", "name", "team", "credibilityTier", "is_episodic",
        "sourcePath", "_searchText", "provenance_spans",
        # copy-aware evidence dependence (#17492, AD-3): explicit origin
        # coordinates + email provenance + per-source speaker for the
        # derivative-overlap disclosure. Provenance metadata only — never a
        # new ontology entity or belief mechanism (§6.1).
        "originEventId", "originSourceUrl", "messageId", "inReplyTo",
        "emailReferences", "speaker",
        # #18051: erasure/tenancy scope properties. The connector event-feed
        # path already writes these on materialized Sources; declared here so
        # the document/Drive Source path can carry them too (erase_customer_pii
        # sweeps :Source by externalCoordinate).
        "externalCoordinate", "orgId", "graphId", "connectorId",
        "logicalSourceKey", "admissionScope",
        # the session-capture writer (`sdk._materialize_session_source`)
        "sessionId", "capturedAt", "summary", "topics", "eventId",
        # the reliability cache (`sdk.get_source_reliability`) — an in-tree
        # producer, so these must survive the read filter. Omitting them made
        # `get_provenance_chain` silently drop the cache it had just returned.
        "reliability", "reliabilityComponents", "reliability_derived_at",
        # #1843 (Slice 2a): issue impact-analysis fingerprint / stamp written
        # by `indexer.github_impact._record_analysis_hash` on the issue Source.
        "issueAnalysisHash", "issueAnalysisAt",
        # D10 B6 non-over-reach (#228, #5026): a document IS a :Source, and
        # these ride either the document fixed clause or a deliberate
        # main-side allowance — `domain` is written through `update_entity` and
        # read back by the B6 non-over-reach pin, and the rest are exactly the
        # keys main's deny-set was pinned NOT to retire. They MUST be declared
        # here: the read filter drops anything undeclared, so omitting one
        # silently loses a property that is on the node.
        "domain", "status", "embedding", "about_entities",
        "documentKind", "document_kind",
        "kindConceptId", "genreConceptId",
        # #3998: the DOCUMENT writer's own payload (`api.DocumentCreated` →
        # `_upsert_document`, whose passthrough passes no `allow_keys`, so every
        # one of these lands on the document `:Source`). They are the same
        # undeclared-drop class as the line above and were found by reading what
        # that writer actually emits rather than what this declaration assumed:
        # `needs_extraction` is read back by `ingest` RAW — absent is not
        # `false`, #5140 — as the extraction signal, and `authored_by`/`owned_by`/
        # `managed_by`/`governing_agreement`/`document_knowledge_domain`/`createdAt`
        # are the document's own provenance metadata. Both spellings are listed
        # for the session/source pair because the document writer emits the
        # snake_case forms while the session-capture writer mints the camelCase.
        # ⛔ `story_arc` is NOT one of them and is declared for the OPPOSITE
        # reason (#10000 / §9.1/D1, #10389 review P3): it is here so a legacy
        # node's prose still READS BACK, and it is in `_DOC_PASSTHROUGH_HANDLED`
        # precisely so no payload can write it (declared ⇒ readable, listed in
        # the passthrough reserve ⇒ never written) — `_upsert_source`'s closed
        # set already denied it, so this is the two folds agreeing rather than
        # the document route landing it. Do not cite this line as evidence the
        # key reaches a node.
        "needs_extraction", "document_knowledge_domain",
        "authored_by", "owned_by", "managed_by", "governing_agreement",
        "createdAt", "session_id", "event_id", "source_path",
        "story_arc",
    })
    _SOURCE_EXTRA_PROPS: frozenset = frozenset({
        "credibilityTier",   # create_source(tier=)
        "sourceDate",        # create_source(sourceDate=) — the evidence-age clock
        "is_episodic",       # create_source(is_episodic=) — the quota discriminator
        "name", "team", "format", "provenance_spans",  # in-tree callers
        # D10 B6 non-over-reach (#228): a document IS a :Source, so a Source
        # may legitimately carry keys the document fixed clause owns but does
        # NOT retire. They MUST stay declared here — the closed surface denies
        # anything undeclared, so omitting one silently drops it —
        # `test_projection.py` pins `domain`/`summary`/`topics`/`status`.
        # `source_url` and `suppress_embedding` are deliberately ABSENT: they
        # ride the DocumentCreated event and must never persist as node props.
        "domain", "summary", "topics", "status", "embedding", "about_entities",
        "document_kind", "documentKind", "session_id", "event_id",
        "source_path",
        # #17492 copy-aware evidence dependence provenance (AD-3): explicit
        # structural origin coordinates + email headers + speaker.
        "originEventId", "originSourceUrl", "messageId", "inReplyTo",
        "emailReferences", "speaker",
    })
    # Lane L5 (#5097): the CAPTURE COMPLETION record's own props — admitted to
    # the `:Source` passthrough ONLY for a record that declares itself one
    # (`_stub_completion`, set by `sdk._materialize_session_source`).
    #
    # They are minted by an IN-TREE PRODUCER (the session-capture writer), not by
    # a caller, which is exactly the shape the comment above `_SOURCE_NODE_PROPS`
    # says belongs on the READ surface and must still be REFUSED on the write
    # side (`reliability*` is the sibling case). Declared on the read surface
    # since #1352, so they survive the read filter either way.
    #
    # ⛔ NOT `_SOURCE_EXTRA_PROPS` (the #3998 D30 caller allowlist). That set is
    # also the CALLER-writable one — `create_source(**props)` rides the same
    # replay passthrough — so putting them there would make
    # `create_source(url, k, sessionId=…)` persist provenance a caller could
    # forge (it was DENIED with a warning before #5097 and is again), and would
    # let ONE call carry both spellings (`session_id` IS caller-settable, a
    # pre-existing asymmetry) instead of one.
    #
    # ⚠️ The journal is trusted: a hand-written record carrying
    # `_stub_completion` can still set them. That is the same boundary every
    # record-carried fact has (a forged `contentHash` replays too); the door this
    # closes is the PUBLIC caller surface, not the journal. The DISCRIMINATOR is
    # itself refused on every caller surface — `sdk.create_source`'s `**props`
    # guard, `sdk._sanitize_props` (the direct-SDK backstop) and
    # `mcp_server._SERVER_MANAGED_PROPS` (#5097 review P1: it rode in through
    # `create_source(**props)` and made this whole set caller-writable again,
    # while also suppressing the ON CREATE identity props) — so the capture
    # writer is its only legitimate producer.
    _SOURCE_CAPTURE_REPLAY_PROPS: frozenset = frozenset({
        "sessionId", "capturedAt", "eventId",
    })
    _SOURCE_HANDLED: frozenset = frozenset({
        "id", "url", "sourceKind", "contentHash",
        "title", "ingestedAt", "version", "externalId", "updatedAt",
        "kindConceptId", "kind_concept_id", "genreConceptId", "genre_concept_id",
        # #5024: the version-transition record's own key. It describes the
        # TRANSITION (which version this one superseded), never a node property
        # — it is the fact that keeps the prior version addressable from the
        # record alone, and `_persist_extra_props` must not also write it (the
        # #330/#3312 one-sided-property class).
        "previousContentHash",
        "_preserveSearchText",  # replay only: the accepted title is display-only
        # #3644 (§4.6 window half): the `SourceVersioned` record's PRIOR-window
        # close. Like `previousContentHash`, it describes the TRANSITION, not
        # the node — the node holds the CURRENT version's window (open end), so
        # `_persist_extra_props` must not also write this one. Same #330/#3312
        # one-sided-property class.
        "previousValidTo",
        # #3644: the window start is owned by the fixed SET clauses above (ON
        # CREATE + the hash-diff ON MATCH gate), never by the open-set
        # passthrough — a payload must not be able to move a version's window
        # without moving the version (see `_SOURCE_SERVER_MANAGED_PROPS`). The
        # `_upsert_document` lane mints no window of its own (a document IS a
        # `:Source`, but its window belongs to the versioned `create_source`
        # lane), so a `validFrom` in a `DocumentCreated` payload is skipped
        # there rather than persisted: before this key was handled it landed as
        # an UNDECLARED node property, which `filter_source_props` then dropped
        # from every read bag — i.e. it was never served on any surface, and
        # adding it to the declaration is what makes that explicit.
        "validFrom",
        # S0a/S0b (#5012): server-managed source-identity props.  They are
        # written by `_upsert_source`'s fixed SET clauses, never by the
        # open-set passthrough (which would let a payload clobber the
        # canonical identity).
        "canonicalUrl", "urlAliases",
        # D10 (ONTOLOGY v3.15 §4.4/§9.5 Q3): a document is a :Source, and
        # `format` moves onto :Source. It belongs to the fixed clause so a
        # caller-supplied `format` lands as a node property here instead of
        # riding the open passthrough.
        "format",
        # #3998 (D30): the ABSENT-RAW state — the THIRD value on the source
        # record (identity = url/canonicalUrl, version = contentHash,
        # availability = rawState; STORAGE §9.4 ③ "a third value on that
        # record, not a fourth kind of source").  Like the identity props
        # above, these are owned by the fixed SET clauses and never by the
        # open-set passthrough, and for the same reason plus one more: a
        # payload must not be able to CLEAR a recorded absence, and an upsert
        # that carries no state must PRESERVE the stored one (the contentHash
        # anchor rule, applied to availability).
        "rawState", "rawStateAt",
        # `raw_state` (snake_case) is a DEFENSIVE ALIAS: `create_source` maps the
        # sanctioned `raw_state=` keyword to the camelCase ev key, so no writer
        # emits it today — but a future or out-of-tree producer building a
        # SourceCreated payload by hand must not be able to persist the
        # snake_case spelling verbatim, which would put the state in TWO places
        # and make the read-side default ambiguous.
        "raw_state",
        # #18051: connector erasure/tenancy ownership props. Server-managed:
        # written by the internal `_create_source(_scope_props=...)` route
        # through the fixed MERGE clause (never the open-set passthrough).
        "externalCoordinate", "orgId", "graphId", "connectorId",
        "logicalSourceKey", "admissionScope",
        # epic #900 T3 (§4.1): the ev keys `source_path` (→ s.sourcePath via
        # the MERGE clause, never persisted verbatim snake_case) and
        # `_searchText` (set by the write path, coalesce-on-create /
        # overwrite-on-hash-diff — §4.1 cycle-4 merge semantics).
        "source_path",
        "_searchText",
    })
    # D10 B6 (#5135): the RETIRED document fields — THE single declaration of
    # the retirement for the write/replay doors THAT CONSULT IT. Those are:
    #   * `sdk._update_entity`'s target-aware guard, which reads it directly;
    #   * `_upsert_document`'s open passthrough and its promotion scrub, which
    #     both compose with it at CALL time (see below) — so a member added
    #     here is denied and scrubbed in this class without a second edit.
    # (The historical `_DOCUMENT_HANDLED` overlap on three of these keys is
    # incidental: `object_kind`/`docStatus` reach the document passthrough ONLY
    # through the registry union at the call site, not through that set.)
    # ⛔ Two further graph-side doors deny the retirement by a DIFFERENT route
    # and so do NOT consult this set. They are named here so the next member is
    # not assumed covered:
    #   * `_upsert_source`'s open passthrough denies by its CLOSED ALLOWLIST
    #     (`_SOURCE_HANDLED` ∪ `_SOURCE_EXTRA_PROPS`). Every retired key is
    #     outside both today, so the denial holds — but a key added here that is
    #     ALSO declared in `_SOURCE_EXTRA_PROPS` would pass that door. Widen
    #     that allowlist check; do not assume this set covers it.
    #   * the `EntityMutated` fold drops by the DECLARED SURFACE: the keys are
    #     absent from `_SOURCE_NODE_PROPS`, the surface every replay filters to
    #     (`filter_source_props`). That is a different question from the
    #     retirement, answered by a different set.
    # NOT in this module's reach, and therefore NOT consolidated by this change:
    # the record mirror in `record_projection.py` spells the same five keys as a
    # literal `drop` on its `DocumentCreated` mutation (that layer imports no
    # graph projection, by design), and `log.py`'s tear-immunity note lists them
    # in prose. A member added HERE must be added THERE too.
    # ⛔ ONE list — for this class. The divergence between this set and the
    # per-path copies it used to have is what let the #5135 third door
    # (`update_entity`) and the promotion fourth door exist at all: a writer
    # that consults a stale copy silently misses the newest member.
    # BOTH spellings are denied: the projection normalizes to camelCase for
    # the FIXED clauses, but a raw journal payload (a hand-written JSONL line,
    # `EventAPI.add_document`, or a producer's `create_source(**props)`) can
    # carry the snake_case spelling, which would otherwise persist verbatim as
    # a node property no reader owns — a B6 re-entry through the snake door.
    # ``object_kind`` (synonym of ``objectKind``) and ``docStatus`` (synonym of
    # ``doc_status``) are the two the write path can actually produce;
    # ``content`` has no second spelling.
    _DOC_RETIRED_KEYS: frozenset = frozenset({
        "content", "doc_status", "docStatus", "objectKind", "object_kind",
    })
    # D10 (ONTOLOGY v3.15 §4.4): the document write path now targets a :Source,
    # so its passthrough skip-set is
    # ``_SOURCE_HANDLED | _DOC_PASSTHROUGH_HANDLED | _DOC_RETIRED_KEYS``. This
    # keeps every fixed-clause key off the passthrough. It carries no
    # INDEPENDENT copy of the retirement: the three registry keys it holds do
    # so only as historical `_DOCUMENT_HANDLED` members, while the registry is
    # unioned at the call site — which is the only thing that can cover a key
    # added to it (e.g. `object_kind`/`docStatus` are not in
    # `_DOCUMENT_HANDLED`), so the two cannot drift (#5135).
    # The historical `_DOCUMENT_HANDLED` set is retained as the base so no
    # previously-handled key becomes an accidental passthrough key.
    # ⛔ Distinct from the registry: a SUPERSET of the historical
    # `_DOCUMENT_HANDLED` is only safe on the document path (there,
    # `_upsert_document`'s fixed clause owns every other key). Applying the
    # full `_DOCUMENT_HANDLED` union to a Source write would ALSO deny
    # `summary` / `topics` / `embedding` / `status` / `about_entities`, which
    # `_upsert_source`'s fixed clause does NOT write and which a Source
    # legitimately carries (a `SourceCreated` passthrough write of `summary` or
    # an `embedding` — read by the vector retrieval leg — would be silently
    # dropped). Deny the retirement, not the history.
    _DOC_PASSTHROUGH_HANDLED: frozenset = _DOCUMENT_HANDLED | frozenset({
        "needs_extraction",
        # #5422: the snake_case spelling of the version anchor. The fixed
        # clause above writes `contentHash` from `ev["content_hash"]`; the
        # raw journal spelling must therefore ALSO be denied by the
        # passthrough, or it would persist verbatim as a second, unread
        # `s.content_hash` property beside the camelCase the readers use
        # (the same snake-door class as `needs_extraction` below).
        "content_hash",
        # #10000 / D1 (§9.1): §9.1's S1 NARRATIVE is text in Postgres — "not in
        # the graph, not a `Document` node, not a `Point`" — and this passthrough
        # is the one route that could still put it on a node. MEASURED at
        # #10389's review head, before this entry: `create_document(url, kind,
        # story_arc=<narrative>)` (the SDK door behind the MCP tool
        # `tortoise_create_document`) left `s.story_arc` = the PROSE on the
        # `:Source` node verbatim, because this call deliberately passes NO
        # `allow_keys` and `story_arc` is in none of `_SOURCE_HANDLED`, this set
        # or `_DOC_RETIRED_KEYS`. MEASURED after it: the same call reads back
        # `s.story_arc` = None while `project="kept-228"` still lands.
        #
        # ⛔ IT STAYS DECLARED in `_SOURCE_NODE_PROPS` (legacy nodes must still
        # read back) — declared ⇒ readable, listed HERE ⇒ never written from a
        # payload. That is the #3998/D30 posture exactly, and it ALSO ends a
        # disagreement: `_upsert_source`'s closed set already DENIED this key,
        # so the two folds answered the same question differently, which is the
        # drift class a shared key must not have.
        #
        # ⚠️ This NARROWS #228 on this route, deliberately, and the departure is
        # marked on the issue (an `OVERRIDES:` line, `#issuecomment-6540959107`)
        # so a later reader cannot mistake it for legacy and tidy it away.
        # Scope: ONE key. #228's passthrough is intact — `_upsert_document`
        # still passes NO `allow_keys` and every OTHER arbitrary prop lands
        # (`tests/test_projection.py -k "arbitrary_props or document"`, and this
        # key's own pin also asserts `project="kept-228"` survives).
        #
        # ⚠️ Deliberate trade, stated: a legacy JOURNAL whose `DocumentCreated`
        # carried `story_arc` now replays without it, so a rebuild of a graph
        # holding that property no longer reproduces it. Accepted because the
        # owner rule says the property must not exist, no in-tree producer ever
        # emitted the key on this event (`api.add_document` takes no such
        # parameter), and no shipped route clears the PROPERTY **on either ANCHOR**
        # while KEEPING the entity: `tortoise_delete` reaches the node only by REMOVING it, and
        # journals the delete that drops its record row. What DOES exist is
        # removed destructively by a full restore's whole-graph wipe — which
        # clears it where the L2 name rule admits the target
        # (`test_`/`tortoise_test`-prefixed, or an embedded `path=` DB), and is
        # refused pre-wipe on an unconfirmed production name (`org_<org_id>`, its
        # child, a legacy `team_…`) unless the operator confirms the exact
        # resolved name (`--confirm-production-graph <EXACT_GRAPH_NAME>` /
        # `allow_production_graph`, #16802) — ⚠️ and it cannot be row-scoped
        # (`MATCH (n) DETACH DELETE n`), so a graph holding ANY row whose PROSE
        # the record does not carry must NOT be restored at all: copy that prose
        # out first, because the wipe destroys the only copy (§17.2, `#11325`);
        # a graph-side `REMOVE n.story_arc` is issued by nobody;
        # `update_entity(…, story_arc=None)` is REFUSED here as server-managed
        # (the `:Point` half DOES have an in-place clear,
        # `update_point(<id>, story_arc=None)` — #11325, and only on the rows where
        # the record still holds the text: `public.session_narrative.narrative` —
        # ⛔ NOT the point's own `props` tail, which the clear's OWN record write
        # consumes (`point` has no `story_arc` column, so the projection tails the
        # key and the patch merges RIGHT-HAND, `props = props || '{"story_arc":
        # null}'`, OVERWRITING the prose) — where the narrative row does not carry it
        # the node's copy is
        # the only one no SHIPPED route can put back on a production graph, and that
        # clear deletes the prose); `#10017`'s purge is
        # the legacy turn `:Point` population and never matches a `:Source`
        # (`#11325`).
        #
        # ⛔ Scope, so this is not read as more than it is: it denies the KEY.
        # Another spelling (`storyArc`) still lands, exactly as any unknown key
        # does — that is #228's passthrough contract, not a narrative route, and
        # no reader or restore lane reads it: the RECORD → CACHE restore is
        # denied by `cache_projection.CACHE_FORBIDDEN_COLUMNS` as well (#10394
        # door 2), so THAT route cannot materialise the key. ⛔ Scoped to that
        # route on purpose — the `:Point` REPLAY half of the same door is still
        # open (`_upsert_point_props`, #10429), and a `storyArc` spelling lands on
        # any passthrough route, as the sentence above says.
        "story_arc",
    })
    # #2795 (D2): every key owned by the fixed SET clauses of
    # `_upsert_point_props` (plus the MERGE key and the structural/edge-carried
    # keys). The open-set passthrough skips these so the declared writers keep
    # precedence — `updatedAt`/`embedding` must never be reloaded from a
    # payload. `content_hash` is NOT here: it is recomputed (see _POINT_DENY).
    _POINT_HANDLED: frozenset = frozenset({
        "id",  # MERGE key (n:Point {id:$id}) — not a SET clause
        "content", "is_operator", "op_type", "pointKind", "status",
        "kindConceptId", "kind_concept_id",
        # #16467: the snake_case kind alias spellings are NEVER node props on
        # a Point, and a snapshot must not map them onto canonical keys either
        # (only state patches accept the alias — #16191 pin). Keeping them here
        # makes the open-set passthrough skip them, so a legacy
        # PointAdded/PointPromoted snapshot cannot write or resurrect a stale
        # `point_kind` beside the canonical property.
        *kind_alias_spellings(),
        # #8488 scope 1 (schema A′): the enriched text a captured turn's vector
        # describes, stored on the node beside ``content`` (which stays raw and
        # keyword-searchable). Own clause in ``_upsert_point_props``, so the
        # open-set passthrough must not also write it.
        "embeddingText",
        "authoredBy", "confidence", "createdAt", "created_at",
        "validFrom", "validTo", "updatedAt", "embedding",
        # #5004: the embedding's IDENTITY travels with the vector in the journal
        # payload (R1: STORE, do not regenerate). `_upsert_point_props` reads it
        # to tell a faithful verbatim restore from a recorded model change, and
        # it must NEVER become a node property: the design puts the identity in
        # the PAYLOAD, and the live writer sets it only on the journal copy, so
        # persisting it here would make replay diverge from live by three
        # properties (caught by the #3312 round-trip guard before this entry).
        "embedding_model", "embedding_revision", "embedding_text_hash",
        # #5004 round-3: a DECLARED node property (own SET clause below), not
        # journal-payload metadata. It marks a CALLER-supplied vector stored
        # verbatim (`$embedding`, not `vecf32` — `create_point`'s recorded
        # PR #3018 decision), so it must live on the NODE for a later re-emit
        # (`promote_point` &c., which read the point back through `get_point`)
        # to carry it; a payload-only flag was lost there and the replay then
        # narrowed the vector to float32. In `_POINT_HANDLED` because its own
        # clause owns it — the open-set passthrough must not also write it.
        "embedding_verbatim",
        # #5004 round-3: journal-payload metadata (
        # `_write_capture_turns`): this capture did NOT encode a vector, it
        # PRESERVED the node's existing one, so the record must not attest the
        # ACTIVE model as its origin (`stamp_journal_embedding`). Never a node
        # property — the node's vector identity is not a fact about the node.
        "embedding_preserved",
        # #11821 P0: journal-payload metadata — the WIDTH the payload's vector
        # text was written at (`f32` for a vector our embedder produced, `f64`
        # for a caller-owned / preserved one that must keep its raw form). It
        # describes the JOURNAL's encoding, exactly like the three identity
        # stamps above: the node holds the engine's `vecf32` (or the raw value)
        # and has no width to declare, so persisting it would be a live-only
        # property a rebuild never restores. Own-clause-free on purpose — the
        # point is that NOTHING writes it, which is what `_POINT_HANDLED`
        # (the open-set passthrough's skip list) guarantees.
        "embedding_width",
        # #17426: journal-payload metadata — a re-emitted snapshot
        # (`PointPromoted`) omits the duplicate vector and tells replay to
        # preserve the existing node's vector instead of re-encoding it.
        "embedding_omitted",
        # #10010 review P1: journal-payload metadata (`_fold_source_evidence`).
        # States that this creation-shaped record FOLDED evidence into an
        # EXISTING Point instead of creating one, which is what the replay's
        # recreate anchor reads (`projection.record_is_evidence_fold`). Never a
        # node property: the flag describes the RECORD, and a node carrying it
        # would be live state the fold never wrote.
        "evidence_fold",
        # A10 operator-scoped replay extension
        "direction", "label",
        # #7852 W1: the basis the direction chain used. Written by
        # `create_operator` beside `direction`; handled here (its own clause
        # below) so replay restores it instead of the open passthrough, exactly
        # as `direction` is.
        "direction_basis",
        # structural / edge-carried — never node props via passthrough
        "operator", "provenance", "about_entities", "aboutEntities",
        "extractedFrom", "extractedFromAll", "is_episodic",
        "_nid", "_graph_id",
        # #2897 (OD-4 disposition #3856: ADOPT — a Tag is first-class data by
        # construction: a SHARED, MERGEd node is data. The ontology specifies
        # an `:Object` subclass while the code creates a bare `:Tag`; that
        # doc-vs-code gap is filed as #8325, and the durability argument rests
        # on "shared and MERGEd", not on the label). Its own clause
        # (`_upsert_point_props`) owns the raw-list node property; pass 2
        # (`_upsert_point_edges` → `_sync_tags`) reconciles the `:Tag`/`TAGGED`
        # half from the NODE'S FINAL value — never from this payload, which
        # holds only the creation list and would resurrect a removed tag (the
        # `#3299`/`#2488` class) — the `extractedFrom` split (#2489). Handled
        # also keeps the undeclared-list drop report from firing for a prop the
        # fold restores.
        "tags",
        # #15708: a Point's `aliases[]` (a USER-FORCED merge's preserved wording)
        # and its derived flat `_aliasText` mirror. Own conditional clause below,
        # gated on the payload's own value exactly as `tags` is: automatic
        # extraction never writes a Point alias, so on those records the clause
        # is a no-op and the node keeps whatever the forced merge wrote. In
        # `_POINT_HANDLED` so the open-set list passthrough does not ALSO write
        # the array raw (`_POINT_LIST_PROPS` stays empty for exactly that
        # reason).
        "aliases", "_aliasText",
        # #5256: a DECLARED node property (own conditional clause below), the
        # extractedFrom READ-VERSION transit. It rides on the NODE because
        # `extractedFrom` is a replay-derived projection (the `#4042` recreate
        # wipe clears only node props, and pass 2 boots edges from scratch) —
        # the edge is authoritative, but the value must survive in the Point's
        # own journaled snapshot for pass 2 to re-stamp it without reading the
        # Source (whose in-place contentHash bump is unjournalled, #5024).
        # Handled because its own clause owns it — the open-set passthrough
        # must not also write it.
        # DELIBERATELY NAMED `sourceVersionTransit`, not `sourceVersion`: the
        # latter is the EDGE scalar (ONTOLOGY §4.6). A Point read returns this
        # list-of-pairs carrier, so reusing the canonical name would hand a
        # consumer a value of a different TYPE than §4.6 documents. The name
        # states the role: the edge is the model, this is the replay carrier.
        "sourceVersionTransit",
        # #2958 review: written by its own explicit clause in
        # `_upsert_point_props` (`SET n.provenanceSource=$sid`), gated on
        # provenance.source_id — the open passthrough must not supply it when
        # that gate is closed.
        "provenanceSource",
        # Phase 2 #49: context was removed and is never written as a node
        # prop — the old closed writer enforced this by omission; the open
        # passthrough must keep it dropped.
        "context", "new_context",
    })
    # #2795 (D2): recompute / non-persistable deny-list — the passthrough must
    # never copy these from a payload. `embedding`/`content_hash`/`updatedAt`
    # are recomputed by `_upsert_point_props`; `_nid`/`_graph_id` are replay
    # bookkeeping. EP-owned props are denied because they are written only by
    # ep.py/dream.py — an open-set passthrough would let a caller-supplied
    # `posterior_alpha` overwrite EP state (D1 `payload_writable=False`).
    # `reason` is deny-listed per D4. All of these were dropped by the old
    # closed writer, so denying them preserves existing behaviour.
    _POINT_DENY: frozenset = frozenset({
        "embedding", "content_hash", "updatedAt", "_nid", "_graph_id",
        "reason",
        "c_cal", "posterior_alpha", "posterior_beta",
        "ep_alpha", "ep_beta", "baseline_set", "baseline_source",
        # ⛔ #13207: `baseline_alpha`/`baseline_beta` are DELIBERATELY NOT here,
        # and the reason is the live/replay contract rather than tidiness. They
        # are the author-set prior's own node names, and since #13207 the
        # producer JOURNALS them (the `PointAdded` snapshot carries the pair), so
        # denying them broke `live == replay`: `_create_point` wrote the pair
        # LIVE and `test_7951_create_point_outbox.py::
        # test_the_journaled_payload_matches_the_live_node_and_replays` measured
        # the replayed map 2 keys short. A name the journal carries is
        # RESTORABLE by definition — deny-listing it is the #5166 mistake (drop
        # the payload's last word instead of deciding whether the journal states
        # it).
        #
        # The CLEAR now HAS a journal event too (#13207, review cycle 5): the
        # producer appends a `PointRevised` carrying the statement's outcome
        # (`baseline_alpha`/`baseline_beta` as `None` for a clear), so the
        # journal's last word IS the live value and the consistency gate
        # compares the pair UNCONDITIONALLY — the per-point exclusion this note
        # used to describe is deleted, because the missing record was its only
        # reason. Denying them here would still red a faithful graph AND break
        # live/replay.
        "inherited_at", "lastDreamedAt", "expiredAt", "outdated",
    })
    # #2795 (D2): D1's declared payload/capture props (contract.py has not
    # landed yet) — known passthrough keys that must NOT trip the drift
    # warning. NOTE (#2958 review): a LIST-valued entry here is INERT for that
    # warning — the list policy in `_persist_extra_props` filters lists out
    # BEFORE they can reach the extras dict the drift warning inspects.
    # `search_keys` is the case that does NOT reach that policy: its list form
    # is flattened to the canonical graph STRING by `_upsert_point_props`
    # before the list rule can be consulted (#8006). (`tags` was the other
    # case this NOTE described until #2897 landed: it is replayed now, so it
    # is in `_POINT_HANDLED` and needs no entry here.)
    _POINT_DECLARED_PROPS: frozenset = frozenset({
        "quote", "when", "search_keys", "speaker", "source_turn_id",
        # E4 (#5007): the verbatim span POINTER — offsets into the Source's raw
        # text, declared so the replay open-set passthrough does not log a
        # FALSE undeclared-prop drift warning on every rebuild.
        "span_start", "span_end",
        # #11239 (DM1's home, #11021): the phrases this claim POINTED with but
        # did not NAME, as ONE compact JSON scalar (`_POINT_JSON_RECORD_PROPS`,
        # encoded by `encode_json_record_props` on this shared writer). Declared
        # for the same reason as the two above — without it every capture that
        # records a mention logs a FALSE "Point prop 'mentions' is not declared"
        # drift warning on the live write and again on every rebuild, which is
        # the noise that hides a GENUINE undeclared prop. Declaration is
        # warning-suppression only here too: the encode above, not this entry,
        # is what makes the value persistable.
        "mentions",
        # #1724: the STABLE external anchor carried by extractor-minted
        # statement Points (``github:issue:*`` from the GitHub indexer's
        # dormant statement path, ``docs:<doc_id>#<claim key>`` from the docs
        # miner). Both are IN-TREE producers, so the reason the two entries
        # above carry applies verbatim: without this, the live write and every
        # rebuild log a false "not declared" drift warning for a prop that is
        # part of the documented statement contract.
        "externalId",
        # #3689 review P2 (A): the four canonical annotator dims are legitimately
        # carried on a PointAdded snapshot by `create_point(annotator_*=…)` /
        # `_update_entity` — declaring them keeps the replay open-set
        # passthrough from logging a FALSE `"Point prop %r is not declared"`
        # drift warning on every rebuild.
        "annotator_bias", "annotator_precision",
        "annotator_consistency", "annotator_directness",
        # #7856: the goal ACHIEVEMENT state (a validated closed vocabulary,
        # `sdk.GOAL_STATE_VALUES` — separate from the `status` lifecycle). A
        # legacy goal POINT carries it via the Point write path; declaring it
        # keeps the replay open-set passthrough from logging a FALSE
        # `"Point prop %r is not declared"` drift warning on every rebuild.
        "goalState",
        # #6110/#8400: the per-kind dedup IDENTITY supplied to
        # `create_point(key=…)`. It rides the `PointAdded` snapshot and is
        # restored through this same open-set passthrough — declaring it keeps
        # the shared live+replay writer from logging a FALSE `"Point prop %r
        # is not declared"` drift warning for a documented identity prop (and
        # removes the one-warning-per-keyed-point rebuild noise the #6110
        # review measured). Declaration is warning-suppression only: the
        # passthrough persists `key` either way.
        "key",
        # #398 (owner ruling 2026-10-12): the author's declared credibility
        # WORD, persisted by `create_point(credibility=…)` as a validated
        # LABEL (it no longer sets the claim's strength). `_apply_source_
        # inheritance` reads it to treat the authored assertion as ONE weak
        # evidence body and to keep recomputing an authored baseline as real
        # sources arrive. Declared so the replay open-set passthrough does not
        # log a FALSE `"Point prop %r is not declared"` drift warning on every
        # rebuild.
        "credibility",
        # #2350 (E-prec): the per-end validity precision declaration. It rides
        # the PointAdded snapshot as a plain string prop and the open-set
        # passthrough restores it, so declaring it is warning-suppression only
        # — but without it a rebuild logs a FALSE `"Point prop %r is not
        # declared"` drift warning for a documented part of the window
        # contract. ``validToPrecision='unknown'`` is the 3-state end's
        # closed-unknown marker and must survive rebuild verbatim.
        "validFromPrecision", "validToPrecision",
        # #17125: `semantics` rides the open-set passthrough for both operator
        # Points (`OperatorAdded`/`OperatorPromoted`) and ordinary Points
        # (`PointAdded`/`PointPromoted`) so rebuild restores it uniformly,
        # suppresses false undeclared-prop warnings, reports it in
        # `persisted_extra_keys`, and keeps `consistency._uncarried` accurate.
        "semantics",
        # #2351 (epic #2349 E-derived): the asserted-vs-derived CLAIM CLASS
        # (`sdk.create_point(claim_class=…)`, ``tortoise/claim_class.py``).
        # Written on the node ONLY for ``derived`` (absence IS ``asserted``, so
        # the marker is migration-free), carried on the PointAdded snapshot and
        # restored through this same open-set passthrough. Declared so the
        # shared live+replay writer does not log a FALSE `"Point prop %r is not
        # declared"` drift warning for every derived claim on every rebuild.
        "claimClass",
        # #6151 defect 2: the #2199 system-default provision, recorded on a
        # decide part BORN live (no explicit status). `_apply_source_
        # inheritance` re-injects the default ONLY where this marker says one
        # was granted, so a decide part created with an EXPLICIT status never
        # gets an unearned default. Declared so the replay open-set passthrough
        # does not log a FALSE `"Point prop %r is not declared"` drift warning
        # on every rebuild.
        "baseline_system_default",
        # #13207: the AUTHOR-SET prior's own pair. Journal-carried at creation
        # (so replay restores it and `live == replay` holds — the #7951 outbox
        # round-trip is the test that measured the alternative wrong) AND on
        # every later transition (`set_point_baseline` journals its own outcome,
        # clear included), and declared so the shared live+replay writer logs no
        # FALSE `"Point prop %r is not declared"` drift warning on every rebuild
        # of every authored claim. Nothing about them is excluded from the
        # consistency comparison any more — the record states them.
        "baseline_alpha", "baseline_beta",
        # #11822: the JUDGEMENT claim's own properties — the comparator's inputs
        # and the state they produced, carried by a `statement` Point with
        # `claimClass: 'derived'` (`tortoise/goal_judgement.py`).
        # `judgementState` / `judgementReason` are what `latest_judgement`
        # reads to find the LIVE judgement after a flip (the superseded one is
        # excluded by `status`), and `goalId` / `indicatorId` / `targetId` are
        # the scope it reads them by — so without these declarations a rebuild
        # would log a FALSE `"Point prop %r is not declared"` drift warning for
        # the whole judgement contract, on every judged goal, and the scope the
        # read depends on would look undeclared rather than persisted. The
        # remaining three (`comparator`/`threshold`/`dwell`) restate the target
        # the judgement was taken against, so a superseded judgement still says
        # what bar it was measured against after the target is revised.
        # #11935 L6: `judgementStrength` is the strength the judgement's prior
        # was derived from (`prior_for`), carried so a rebuild can re-derive
        # `ep_alpha`/`ep_beta` exactly instead of falling back to the default —
        # which would leave a non-default-strength judgement's belief changed by
        # the replay. Declared for the same measured reason as the row above:
        # undeclared, every rebuild of every judged point logs a FALSE
        # "Point prop %r is not declared" drift warning.
        "judgementState", "judgementReason", "judgementStrength",
        "comparator", "threshold", "dwell",
        # #16631: the two optional bar fields copied onto the claim alongside
        # comparator/threshold/dwell so a later target revision of either is
        # detectable by `derived_invalidation._drift`. Declared for the same
        # measured reason as the row above (undeclared Point props log a FALSE
        # `"Point prop %r is not declared"` drift warning on every rebuild).
        "unit", "maxAgeSeconds",
        "goalId", "indicatorId", "targetId", "readingId", "readingValue",
        "evaluatedAt",
        # #11926: the instant the reading this judgement consumed was taken — the
        # fact that decides which DEFINITION it was measured under, so a claim
        # minted after a back-dated definition change is still caught. Declared
        # for the same measured reason as the row above: undeclared, every
        # rebuild of every judged point logs a FALSE "Point prop %r is not
        # declared" drift warning. ⛔ The RETIREMENT's own props
        # (`invalidatedBy`/`invalidationReason`/`invalidatedAt`) are deliberately
        # NOT here: they would be live-only (neither replay fold carries an
        # arbitrary `PointRevised` prop), which reds `check-consistency` on a
        # faithful graph — `derived_invalidation` records that measurement and
        # returns the reason to its caller instead.
        "readingAsOf",
        # #11926: the OLDEST reading instant a `dwell` window consumed, written only
        # when the window decided the flip. Same declared-for-replay reason as the
        # row above: undeclared, every rebuild of a dwell-flipped judgement logs a
        # FALSE "Point prop %r is not declared" drift warning.
        "readingWindowFrom",
        # #11827: `asOf` is RETIRED — a value carries no temporal slot of its
        # own, its instant is the carrier's `validFrom` — but it is still
        # DECLARED here, deliberately, for one reason: legacy nodes hold the
        # stored prop and `rebuild_all` replays it verbatim (replay is
        # ungated by design), so without this row every rebuild of every
        # legacy money node logs a FALSE "Point prop 'asOf' is not declared"
        # drift warning. Declaration is warning-suppression only — it grants
        # no write door and no reader: `MONEY_VALUE_FIELDS` no longer carries
        # it, `money_props` cannot emit it, and nothing in the tree reads it.
        "asOf",
        # #14936: a mitigation's DECLARED modulator (`sdk.mitigate_operator(
        # charge=…, magnitude=…)` → `weights.compute_operator_weight`). Both are
        # plain scalar strings carrying the closed vocabularies
        # `weights.MITIGATION_CHARGES` / `weights.MITIGATION_MAGNITUDES`, and
        # they ride the `PointAdded` snapshot plus the `SET n += $props`
        # re-mitigation write, so the open-set passthrough restores them —
        # declared so the shared live+replay writer does not log a FALSE
        # `"Point prop %r is not declared"` drift warning for them. Declaration
        # is warning-suppression only here too: the passthrough persists them
        # either way. ⛔ Losing them is NOT cosmetic — the read would fall back
        # to the derived `mitigation_strength` projection, so a rebuilt boost
        # would silently become a moderate dampening (the #5048 class).
        "mitigation_charge", "mitigation_magnitude",
        # #16006: the source identity stamped by the shipped producers
        # (extractor v1, docs miner, ingest). Stored on the Point node beside
        # extractedFrom/provenanceSource; declared so replay's open-set
        # passthrough persists it without a false undeclared-prop warning.
        "source_ref",
    }) | frozenset(MONEY_VALUE_FIELDS) | frozenset(PERCENT_VALUE_FIELDS) \
        | frozenset(QUANTITY_VALUE_FIELDS)
    # #2782 / WS-C design (`docs/plans/2026-09-10-ws-c-numeric-normalization.md`)
    # §7.1, §7.2 step 2: a money value is a FLAT structural field
    # (`money_props` in `tortoise/money.py`: amountMinor, currency,
    # minorUnitExponent, verbatim — `asOf` was the fifth until #11827 retired
    # it), and the Point lane's declaration is what §7.1 calls "declaration,
    # not permission" — the open-set passthrough already PERSISTS these keys
    # (#2795), and it does so live and on every replay. Without the declaration
    # a point that carries an amount logs a FALSE "Point prop 'amountMinor' is
    # not declared" drift warning on the live write and again on every rebuild
    # (measured at 180fe6fd3: all five keys warn), which is exactly the noise
    # that hides a GENUINE undeclared prop. Declaration is warning-suppression
    # only: it grants no new write door and widens no contract — the HTTP
    # `Point` model stays `extra="forbid"` and the field remains
    # server-written (§7.1/S3).
    # #2795 (D2 mechanic 1): list-valued props are persisted ONLY when their
    # key is declared here. Arrays are not fulltext-indexed and the canonical
    # form is the declared `flatten=list` STRING (`search_keys` -> space-joined
    # by `flatten_search_keys_prop`, applied on the SHARED Point writer so all
    # three doors agree — #8006); `tags` (the one such prop in practice) is
    # reconciled by its own clause plus the pass-2 edge sync, which reads the
    # NODE's final value rather than the payload (#2897), so it never reaches
    # the generic filter. Empty
    # pre-D1: no other list prop passes through the generic Point filter today.
    # Replaced by contract.py's declared set in D1.
    # ⛔ NOT the fix for `search_keys`: populating this set stores an ARRAY,
    # which the FTS index cannot match — it re-mints #5482. `search_keys` is
    # populated as a flattened STRING instead (module-level
    # `_POINT_FLATTEN_LIST_PROPS`, #8006).
    _POINT_LIST_PROPS: frozenset = frozenset()

    def _persist_extra_props(self, match_clause: str, match_params: dict,
                              ev: dict, handled_keys: frozenset,
                              list_props: frozenset | None = None,
                              allow_keys: frozenset | None = None,
                              extra_set_clauses: list[str] | None = None,
                              extra_params: dict | None = None) -> dict:
        """Persist arbitrary caller-supplied props not explicitly handled.

        Computes the set difference between event dict keys and the union of
        _META_KEYS + handled_keys, then applies SET n += $extra on the
        matched node.  Skips the query entirely when there are no extra props.

        None values are excluded — Cypher null semantics in SET maps are
        unreliable (coalesce-based updates use explicit per-field clauses).
        #2894: non-persistable values (maps/dicts at ANY depth, bytes, sets)
        are filtered by `_is_persistable_prop_value` — the engine rejects them
        on a SET, so dropping is the only non-crashing option. Nested scalar
        ARRAYS (lists/tuples) ARE accepted by the engine and pass the filter
        (#2958 review — the earlier flat-list-only rule silently dropped them).
        #2795 (D2 mechanic 1): when `list_props` is supplied, a flat LIST is
        # persisted only when its key is declared there; an undeclared list is
        # denied, never written raw. `None` keeps the pre-existing permissive
        # behaviour for the non-Point layers.
        #3998 (D30): when `allow_keys` is supplied the passthrough becomes a
        CLOSED set — a key not in it is denied, whatever its name. This is the
        only form that can carry a "no raw payload" guarantee, because the
        payload-bearing name space is unbounded. Used by the `:Source` layer.

        Returns the dict of props actually persisted (empty when none) so the
        caller can report unrecognised keys (#2795 drift warning).

        ``extra_set_clauses`` are extra ``SET`` statements spliced into the SAME
        query (with ``extra_params``), for a value the map-assign form cannot
        express — #10203's ``search_keys`` alias APPEND, which must read the
        node's own value rather than replace it. A query is issued when either
        the map or the clauses carry work, so a clause-only call still runs.
        """
        skip = self._META_KEYS | handled_keys
        extra = {}
        for k, v in ev.items():
            # ⛔ TWO RENDERINGS, because the skip set is literal names and the
            # WRITE is not (#12869 review round 3, P0). `skip` is a frozenset of
            # plain `str`, so `k in skip` HASHES the raw key: a `str` SUBCLASS
            # whose `__hash__` is overridden (or whose `__str__` renders
            # `status`) is not found, so it fell through to `SET n += $extra`
            # — and the live transport inlines `str(key)`, so it was written
            # under `status` on the ON MATCH lane, AFTER the door's guard had
            # declined to look at it. MEASURED: `create_object(name, kind,
            # **{KHash("status"): ['live']})` on an EXISTING node stored
            # `['live']` and made the row unaddressable by every SDK status
            # write — the exact poison #12869 removes, through the merge branch
            # the guard skips by design. TWO tests: `k in skip` (content, via
            # hash/eq) and `str(k)` (live). A key that ALSO overrides `__hash__`
            # misses both — live=`__str__`, journal=content, replay poisons (#13149).
            if (k in skip or str(k) in skip) or v is None \
                    or not _is_persistable_prop_value(v):
                continue
            if allow_keys is not None and k not in allow_keys:
                continue
            # #2958 review: a TUPLE is persisted by the engine as an array
            # exactly like a list, so the list policy must cover both —
            # otherwise a tuple-valued key bypasses the undeclared-list denial.
            if isinstance(v, (list, tuple)) and list_props is not None \
                    and k not in list_props:
                continue
            if k in ("semantics", "validFromPrecision", "validToPrecision") and not _store_holds_prop_value(v):
                continue
            extra[k] = v
        if extra or extra_set_clauses:
            self.g.query(
                match_clause + " SET n += $extra"
                + "".join(" " + c for c in (extra_set_clauses or [])),
                params={**match_params, "extra": extra, **(extra_params or {})},
            )
        return extra

    def _upsert_point_props(
            self, p: dict, *,
            from_prewipe_snapshot: bool = False,
            inferred: object = None,
            skip_kind_resolution: bool = False,
            source_overrides: dict | None = None,
    ) -> tuple[bool, bool, frozenset]:
        """Write all Point node properties (no edges).

        Single source of truth for Point property parity between apply() and
        rebuild_all() (#330): rebuild pass 1a calls this so a rebuilt graph can
        never drift from the incrementally-applied graph on node properties.

        Returns ``(embedding_written, content_hash_written,
        persisted_extra_keys)``. The first two are the CONDITIONAL derived
        writes. The fixed SET list writes them as
        ``n.embedding = CASE WHEN $embedding IS NOT NULL … ELSE n.embedding
        END`` and ``n.content_hash = coalesce($ch, …)``, and computes neither
        for an operator, falsy content, an unavailable embedder, or a raising
        ``_content_hash`` — so in those cases the existing value is PRESERVED.
        #4042's pass-1b content boundary needs that outcome exactly, never a
        ``bool(content)`` guess.

        ``from_prewipe_snapshot`` says WHERE this payload came from, because
        the deny-drop report below has to name the right cause: ``False`` (the
        default, and every journal arm — live ``apply``/``_upsert``, rebuild
        pass 1a's journal records, the promote folds) means the payload IS the
        journal record, so the key it carries was journaled and only the policy
        refuses it. ``True`` means the payload is a SYNTHETIC event built from
        the #548 pre-wipe GRAPH snapshot rather than from a journal record, so
        the snapshot — not a journal record — is what carried the key into this
        pass (#8018 review round 2: the flag proves the payload's source, NOT
        that the journal lacks the key for that id; an id whose only record is a
        ``PointPromoted`` snapshot or a ``ConfidenceChanged`` belief fold
        carries EP state in the journal too, so the report must not assert the
        stronger claim).

        ``persisted_extra_keys`` is the key set ``_persist_extra_props``
        actually handed to the engine (a ``None``, a non-persistable value, and
        an undeclared list/tuple — ``_POINT_LIST_PROPS`` is EMPTY — are all
        dropped). #5048's open-set boundary needs it for the same reason as the
        two flags above: whether a creation WROTE ``mitigation_strength`` is
        the writer's own outcome, and a second hand-spelled copy of the
        writer's condition drifts from it. The report also includes the
        explicit source fields written here. On promotion replay,
        ``source_overrides`` suppresses a superseded field (None) or restores
        a later fold lost to deletion. The original payload stays intact
        so version validation always sees the snapshot's own refs.
        #8006: the declared flatten-list prop (``search_keys``) is normalized
        to its canonical GRAPH form at the top of this function, so the
        ``EventAPI``/extractor seam — which never passes through an SDK write
        door — reaches the node with the SAME value the SDK doors write, live
        and on replay alike. A blank list is popped there, so it is a
        non-persisted key, never a write.

        #4457: when a NEW embedding is written, the ``REMOVE n.embedding``
        clause rides in the SAME query ahead of the SET list. On the embedded
        engine (falkordblite/redislite) a ``vecf32`` overwrite of an existing
        vector property can be SILENTLY DISCARDED — measured there as landing
        only once some component moves by ~1.0, which real embedder output
        never does (the server lane lands the same write, which is why only
        the embedded lane reddened). So the node kept its OLD vector and a
        rebuilt Point's ``embedding`` no longer derived from its ``content``.
        ``REMOVE``-first is the workaround this repo's own test helper
        documents (``tests/test_precision_leak_4028.py``); the sibling entity
        seams in THIS file (``Subject``/``Object``/``Document``/plain
        ``Event``) carried the same overwrite shape and are cleared the same
        way by #4524, while the vector writers in OTHER files still carry it
        (tracked in #4520). On the server lane the final state is
        unchanged, and because the clause is emitted ONLY when a new vector is
        being written, the preserve-on-None semantics above are untouched.
        See the query below.

        The parity tests exercise this with REAL embedder output, whose
        per-component deltas are well below the threshold. A probe whose
        per-component delta reaches ~1.0 — a plain 0/1 one-hot swap, exactly
        1.0 — LANDS and therefore MISSES the discard; the engine defect is
        tracked separately (#4520).
        """
        # #8006: the declared flatten-list prop (``search_keys``) is normalized
        # to its canonical GRAPH form HERE — on the SHARED Point writer, which
        # is the door every write reaches — rather than on the SDK write doors
        # alone. ``EventAPI.add_point`` (the E3 producer seam, plus every
        # extractor/mining/CLI caller that mirrors its signature) never passes
        # through ``create_point``/``update_point``, so with the rule on the
        # doors only, its list-valued ``search_keys`` was dropped outright by
        # the ``_persist_extra_props`` list policy and the node held NOTHING
        # (``_POINT_LIST_PROPS`` stays EMPTY on purpose: an ARRAY is not
        # indexed by FTS — that is the #5482/#5444 shape, not a fix). Applying
        # it on the payload here also fixes the REPLAY "for free": rebuild
        # pass 1a calls this same function (#330 parity), so the live write and
        # the rebuilt node hold the same value.
        #
        # A conditional SHALLOW COPY, never an in-place mutation: on the live
        # path ``p`` IS the journal record, and the journal must keep E3's
        # list spelling — the graph value is DERIVED from it, not recorded, so
        # a rebuild re-derives it. The copy is taken only when a list/tuple is
        # actually present (the SDK doors already flattened theirs), and the
        # blank-list pop is visible to the drop-report loop below, which would
        # otherwise log a false "list prop dropped" for a key that was
        # deliberately normalized away.
        #
        # #8933 Stage 2: the SAME copy carries the derived IDENTIFIER ALIASES —
        # `ERR-4032` -> `err4032` in `search_keys`, the alias channel already in
        # the Point fulltext field set. Derived from the payload's own
        # `content`/`search_keys` on every write (live, replay, promote), so the
        # value is a pure function of the journal record and a rebuild
        # re-derives it identically. The alias list is computed ONCE, before the
        # copy, because that is also the condition that decides whether a copy
        # is needed at all: a point with no identifier takes the pre-#8933 path
        # and writes byte-identically.
        # #11239: encode BEFORE the list policy can consult the payload —
        # `_persist_extra_props` denies an undeclared array of dicts silently,
        # and a silent drop is the failure mode this prop exists to end. The
        # copy is unconditional-when-needed so the caller's dict is never
        # mutated (the same rule `flatten_search_keys_prop` follows).
        # The gate is `key in payload`, NOT `isinstance(…, list|tuple)`: the
        # encoder itself is the arbiter (it no-ops on a canonical `str` and POPS
        # any other shape), and gating on the list type let a non-list value
        # through unencoded — measured: `EventAPI.add_point(mentions=5)` stored
        # `mentions: 5` while `sdk.create_point(mentions=5)` stored nothing, and
        # `stated_json_record_prop` called it a "skip" (review P3 on PR #11795).
        _needs_json_encode = any(
            k in p for k in _POINT_JSON_RECORD_PROPS)
        alias_tokens = point_identifier_aliases(p)
        # #10203 review round 6 (measured P1): whether the payload OWNS
        # `search_keys` decides REPLACE vs APPEND. It owns it only when it
        # carries a non-blank list of its own; the pre-#8933 writer popped a
        # blank list and wrote NOTHING (the node kept what it held), so
        # materialising the alias alone would be a silent DOWNGRADE of the
        # stored vocabulary — the E3 `PointPayload` default spelling
        # (`search_keys: []`) turned `"release deploy rollout"` into
        # `"err4032"`. Owned: the whole value is rewritten from the payload, so
        # an earlier content's aliases go with it. Not owned: the alias is
        # APPENDED to the node's own value below (`identifier_alias_append_
        # clauses`), which is also why a repeat stays a no-op.
        _pk = p.get("search_keys")
        if isinstance(_pk, (list, tuple)):
            owns_search_keys = any(str(_s).strip() for _s in _pk)
        elif isinstance(_pk, str):
            owns_search_keys = bool(_pk.strip())
        else:
            owns_search_keys = False
        if (_needs_json_encode or alias_tokens
                or any(isinstance(p.get(k), (list, tuple))
                       for k in _POINT_FLATTEN_LIST_PROPS)):
            p = dict(p)
            encode_json_record_props(p)
            flatten_search_keys_prop(p)
            append_identifier_aliases(p, alias_tokens)
        op = p.get("operator")
        if not isinstance(op, dict):
            # #331 (review r5): parity with _create_edges' r4 guard — a
            # truthy non-dict operator (e.g. a bare string) must degrade
            # to no-operator, not AttributeError in op.get("op_type").
            op = None
        prov = p.get("provenance")
        if not isinstance(prov, dict):
            # #331 (review r3): explicit null / string provenance must not
            # crash the Falkor path (parity with _apply_one's guard).
            prov = {}

        # Compute OR RESTORE the embedding for non-operator Points (#7778).
        # #5004: the journal is PRIMARY for this field. When the payload carries
        # a vector — the journal recorded it with its model identity — restore
        # it VERBATIM and do NOT re-encode. R1 (`docs/durability-posture.md`
        # → *Derived properties that are STORED*; design source
        # `docs/architecture/STORAGE-ARCHITECTURE.md` §3/§14.1
        # O1, landed via #5016): the embedding STORES, it is not regenerated, because a re-embed
        # is a RE-RUN, not a replay. Re-encoding here was the defect: a replay
        # under a changed embedder silently produced a different graph from the
        # same journal.
        embedding = None
        embedding_clear = False
        # PRESENCE IS OWNERSHIP (#5004 round-3). A producer that owns this field
        # ALWAYS writes the key — the vector, or an explicit None when it
        # genuinely has none (`stamp_journal_embedding` guarantees it). So the
        # key being present means "the journal has spoken about this field; do
        # NOT recompute". The absent case is a pre-#5004 strip-era record,
        # where recomputation is the only behaviour available.
        from tortoise.embeddings import JOURNAL_EMBEDDING_OMITTED_KEY
        embedding_omitted = p.get(JOURNAL_EMBEDDING_OMITTED_KEY) is True
        owns_embedding = "embedding" in p or embedding_omitted
        journalled = (None if embedding_omitted
                      else _writable_journalled_vector(p.get("embedding")))
        if not op and journalled is not None:
            # Guard the width exactly as `encode_for_store` does for the
            # recompute path: a vector of the wrong width is not a near-miss,
            # it is a broken leg the HNSW index cannot hold (#4194/#4280).
            dim = self.required_embedding_dim
            if dim is not None and len(journalled) != dim:
                # DELIBERATE refusal, not an oversight (#5004 review). Writing
                # the journalled vector is impossible at this width, and
                # RECOMPUTING it would store a vector whose model the journal
                # never recorded — which is exactly how `derived =
                # replay(journal)` goes false again. Refusing keeps the store a
                # pure function of (journal, config); the operator re-embeds
                # deliberately. Recorded once per (width, store-dim) pair.
                warned = _warned_set(self)
                key = ("width", len(journalled), dim)
                if key not in warned:
                    warned.add(key)
                    logger.warning(
                        "replay: a journaled embedding has width %d but this "
                        "store holds %d — leaving it unset rather than writing "
                        "a vector the index cannot hold, or recomputing one "
                        "the journal never recorded (#5004)",
                        len(journalled), dim)
            else:
                embedding = journalled
                _record_embedding_identity(p, _warned_set(self))
        elif not op and owns_embedding:
            # The journal owns the field and carries NO usable vector — either
            # an explicit None (the live write had no embedder) or a value the
            # guard refused. Never recompute: re-encoding here is the round-3
            # defect (on a re-capture made while the embedder was down, the
            # live write PRESERVED-or-CLEARED the node's vector, and re-encoding
            # would produce a vector the live graph does not have).
            #
            # #5004 round-6 — an explicit None is a CLEAR, not just a refusal
            # to write. Live's turn write has an `ELSE NULL` arm for exactly
            # this case (`_TURN_WRITE_CYPHER`: "a preserved vector for changed
            # text would rank the turn by text no longer on the node"). An
            # owned None that merely left `n.embedding` alone therefore
            # RESURRECTED the vector an EARLIER record had set — on the
            # highest-volume producer, under the same embedder. `pass` cannot
            # express a clear; only an explicit arm can (see `$embedding_clear`
            # in the SET clause).
            # #17426: an explicitly omitted vector (`embedding_omitted`, no
            # `embedding` key) is NOT a clear — it preserves the existing
            # node's embedding, including for a promote-only record with no
            # prior PointAdded (leaving it unset rather than re-encoding).
            if "embedding" in p and p.get("embedding") is None:
                embedding_clear = True
        # No journalled vector (a pre-#5004 strip-era log): there is nothing to
        # restore, so recompute — the previous behaviour, kept deliberately so
        # an old journal still replays and still yields vectors.
        # #331 (review r4): only embed real content — an empty string
        # produced a junk vector in the HNSW index.
        # ⛔ AND THIS ARM DELIBERATELY DOES **NOT** ASK THE MIRROR GATE (#13971). A
        # `:Point`'s vector is JOURNAL RECORD TRUTH (`#5004`): this fold is what makes
        # `derived == replay(journal)` hold, and dropping the restore breaks it the moment
        # the record is the only copy. Two shipped pins state the decision —
        # `record_vector.MIRROR_RETIRED_LABELS` must NOT contain `point`
        # (`test_13610_graph_vector_copy.py::
        # test_a_verified_label_whose_fold_still_writes_the_graph_keeps_the_fallback`), and
        # that set must equal the labels the folds stop writing. The consequence is stated
        # rather than hidden: a `rebuild_all` re-materialises the journal's vectors, so
        # `tools.strip_graph_entity_vectors.py` must be re-run after a rebuild. Two OTHER
        # `:Point` writers also keep their copy on lanes where it is the sole carrier — the
        # capture turn write, the pass-1b snapshot restore in `projection::_rebuild_all_replay`
        # (`#13971` review P1) — and since `#14552` each asks the gate PER ROW rather than only
        # per label, in two DIFFERENT shapes (conflating them is how a lane concludes the
        # capture is protected by a per-turn record read, which it is NOT): the capture asks the
        # LABEL predicate on the lane where `record_writer.record_holds_turns(...)` says the
        # record is expected to hold the turns and re-attaches the vector per turn for any turn
        # the record then REFUSES; the pass-1b restore asks the RECORD per ID (does the record
        # SERVE a vector for THIS id). The SDK door and `restore_graph` keep asking about the
        # label.
        elif not op and p.get("content"):
        # #5008: through the EMBED gate — an identifier-only text earns no vector.
            try:
                from tortoise.embeddings import encode_for_row
                embedding = encode_for_row(
                    p.get("content", ""), self.required_embedding_dim)
            except Exception:
                pass

        # #2795 (D2): content_hash is DERIVED, not payload — recompute it from
        # the content being written (mirrors create_point's `_content_hash`,
        # #80). The old closed writer never wrote it, so every replayed node
        # had content_hash=NULL and the indexed dedup MATCH degraded. Operators
        # store no content (#548) — the writer synthesizes a fallback for them,
        # so a hash would match nothing (noise): skip, mirroring the embedding
        # carve-out above.
        point_content_hash = None
        if not op and p.get("content"):
            try:
                point_content_hash = _content_hash(p["content"])
            except Exception:
                # #2958 review: truthiness is not a type check — a truthy
                # non-str content (int/list/dict) from a malformed or
                # hand-edited JSONL line would raise inside
                # sha256(text.encode). Rebuild is the RECOVERY path: leave the
                # hash unset (the coalesce preserves any existing value)
                # rather than crash the whole pass.
                point_content_hash = None

        # Build SET clauses + params; context is optional (Phase 1 stop-writes, #49)
        set_clauses = [
            "n.content=$content",
            # #8488 scope 1: ABSOLUTE, not coalesce — ``$et`` is None when the
            # record carries no enriched text, and ``SET …=NULL`` REMOVES it, so
            # a rebuild of an ON→OFF re-capture reverts to the raw-only node
            # exactly as the live `_TURN_WRITE_CYPHER` does (a stale enriched
            # text a vector no longer describes would be the #4194 lie).
            "n.embeddingText=$et",
            "n.is_operator=$isop",
            "n.op_type=$opt",
            "n.pointKind=coalesce($pk, n.pointKind)",
            # #9974 R1 changed the ENTITY folds (`_upsert_object`/`_upsert_subject`)
            # to `status=$st`, derived-or-absent; the POINT fold keeps this
            # default DELIBERATELY — `create_point`'s born-live contract (#7856)
            # is the Point's own, and a status-less Point storing `live` is what
            # every `_live_only` reader already assumes. Do not "align" the two
            # without moving that contract.
            "n.status=coalesce($st, n.status, 'live')",
            "n.authoredBy=coalesce($ab, n.authoredBy)",
            "n.embedding=CASE WHEN $embedding_clear THEN NULL "
            "    WHEN $embedding IS NULL THEN n.embedding "
            "    WHEN $embedding_verbatim THEN $embedding "
            "    ELSE vecf32($embedding) END",
            # #5004 round-3: a CALLER-owned vector's storage FORM, as its own
            # clause (mirroring `is_episodic`). `CASE … ELSE n.embedding_verbatim`
            # keeps the property ABSENT for a server-vectored point: writing an
            # explicit `false` there would make live (absent) and replay
            # (false) disagree. Set only when truthy, so it survives the later
            # re-emits that read the point back through `get_point`.
            "n.embedding_verbatim=CASE WHEN $evb THEN true "
            "    ELSE n.embedding_verbatim END",
            "n.content_hash=coalesce($ch, n.content_hash)",
            "n.confidence=coalesce($cf, n.confidence)",
            "n.createdAt=coalesce($ca, n.createdAt, $now)",
            "n.validFrom=coalesce($vf, n.validFrom)",
            "n.validTo=coalesce($vt, n.validTo)",
            "n.updatedAt=$now",
        ]
        # #5048: the payload's OWN ``is_operator`` wins when it explicitly says
        # FALSE. A mitigation Point is a NON-operator that carries an
        # ``operator`` EDGE descriptor (`#4937`), so deriving identity from
        # ``bool(op)`` re-typed it as an operator on replay — live
        # ``is_operator=false/op_type=NULL``, rebuild ``true/'IMPL'`` on every
        # mitigation: a systematic ``derived = replay(journal)`` divergence, and
        # the identity half of the record this PR's edge fold repairs. Scoped to
        # the explicit-False case, so every operator record (and every legacy
        # record that omits the flag) is byte-for-byte unchanged. The
        # IDENTITY rule is shared with ``edges._create_edges`` AND with
        # ``consistency._canonical_point_fields`` (``is_non_operator_payload``)
        # so the node's identity cannot disagree with the checker's view of it.
        # Whether the record ALSO authorises the reverse edge is the separate,
        # stricter ``has_usable_mitigation_strength`` — identity is not gated on
        # the strength, because re-typing a non-operator as an operator is a
        # divergence whether or not that record can rebuild an edge.
        _mitigation_record = is_non_operator_payload(p) and bool(op)
        _vf_val = p.get("validFrom") if _storable_bound(p.get("validFrom")) else None
        _vt_val = p.get("validTo") if _storable_bound(p.get("validTo")) else None
        params = {
            "id": p["id"], "content": p.get("content", ""),
            # #8488 scope 1: the enriched text (None for a non-enriched Point —
            # the absolute clause above then leaves/clears the property).
            "et": p.get("embeddingText"),
            # Preserve flat operator identity when no nested descriptor
            # exists. Otherwise a rebuild makes an IMPL Point eligible as
            # a statement target (#17200). A mitigation remains a non-operator.
            "isop": not _mitigation_record and (bool(op) or p.get("is_operator") is True),
            "opt": None if _mitigation_record else (op or p).get("op_type"),
            "pk": p.get("pointKind"),
            "st": p.get("status"),
            "ab": p.get("authoredBy"),
            "embedding": embedding,
            # #5004 round-3: a caller-supplied vector is restored RAW — the
            # same form `create_point` stored it in (`$embedding`, not
            # `vecf32`, per the recorded PR #3018 decision). Casting it here
            # would narrow an explicitly caller-owned float64 list to float32
            # and the rebuild would disagree with live by ~1e-8 on every
            # component (`0.1` -> `0.10000000149011612`).
            "embedding_verbatim": bool(p.get("embedding_verbatim")),
            "evb": bool(p.get("embedding_verbatim")),
            # #5004 round-6: an owned None CLEARS — see `embedding_clear` above.
            "embedding_clear": embedding_clear,
            "ch": point_content_hash,
            "cf": p.get("confidence"),
            "ca": p.get("createdAt") or p.get("created_at"),
            "vf": _vf_val, "vt": _vt_val,
            "now": _now_iso(),
        }
        # #5256: the extractedFrom read-version transit. Written ONLY when the
        # Point OWNS an `extractedFrom` AND the payload carries a well-formed
        # non-empty list of [raw_ref, contentHash] pairs whose two members are
        # non-blank strings, kept to that Point's own refs — the SAME shape
        # check + own-ref filter (the SHARED `_point_source_transit` selector)
        # `_upsert_point_edges` uses.
        # An un-sourced Point, or one whose Source has no recorded hash, carries
        # NO property (never '' and never []: honest-absent, because '' compares
        # equal to a Source's '' and reads as a false CURRENT). A payload that
        # carries a shape-valid carrier but NO `extractedFrom` ALSO carries
        # nothing: the carrier is a transit for an edge, and without the edge it
        # is a stray record (the node would otherwise equal its own journal
        # payload and `check_consistency` would stay green). `coalesce` is
        # deliberately NOT used: the value is a recorded FACT of the reading,
        # not a derived value to preserve across re-emits.
        # The shape guard is the SHARED `_valid_transit_pairs` predicate (via
        # `_point_source_transit`), the same one the edge fold uses — so a
        # corrupt/foreign journal line
        # contributes NO anchor on EITHER writer rather than one of them. This
        # clause is the only writer of a value that came off a journal line, and
        # a malformed one (a dict/set/bytes, or a list containing one) would
        # otherwise reach `SET n.sourceVersionTransit=$sv` and raise a Falkor
        # ResponseError — which, mid-`rebuild_all`, leaves the graph WIPED. A
        # corrupt/foreign journal must contribute NO anchor, not abort the
        # recovery path.
        source_overrides = source_overrides or {}
        if source_overrides:
            # Restore displaced evidence in this same node write, even if
            # the promotion itself supplied no references.
            restored = {key: value for key, value in source_overrides.items() if value is not None}
            if restored:
                set_clauses.append("n += $restored_sources")
                params["restored_sources"] = restored
        _sv_transit = _point_source_transit(p)
        if _sv_transit is not None and "sourceVersionTransit" not in source_overrides:
            set_clauses.append("n.sourceVersionTransit=$sv")
            params["sv"] = _sv_transit
        # A10 operator-scoped replay extension (cycle-22/23): the OperatorAdded
        # point snapshot carries `direction` (stored ALWAYS) + `label` (stored
        # when truthy) on the node — the fixed SET list above drops them,
        # which post-rebuild (a) leaves direction=NULL (a direction-omitting
        # bundle's resubmission MISSES its run-1 operator → duplicate +
        # exactly-once violated), (b) re-opens the label cross-absorption
        # class (a label-absent retry matches rebuilt label-NULL operators),
        # and (c) flips every unidirectional operator to bidirectional in EP
        # (ep.py coalesce default). Write them from the payload (ZERO new
        # record fields — the carrier already exists).
        if op:
            set_clauses.append("n.direction=$dir")
            params["dir"] = p.get("direction")
            # #7852 W1: `direction_basis` rides the same operator-scoped
            # extension — written only when the payload carries it, so a legacy
            # or foreign record leaves the property absent (never a fabricated
            # 'default').
            if p.get("direction_basis") is not None:
                set_clauses.append("n.direction_basis=$dbasis")
                params["dbasis"] = p["direction_basis"]
            if p.get("label") is not None:
                set_clauses.append("n.label=$label")
                params["label"] = p["label"]
        # #3947: `is_episodic` is a SERVER-MANAGED node property — the
        # points-quota discriminator (#1486, quota.py counts only
        # `is_episodic IS NULL OR = false` Points). `create_point` writes it
        # from its explicit kwarg on the LIVE path, but it sits in
        # `_POINT_HANDLED`, so the open-set passthrough never carried it and
        # every REPLAY silently dropped it: a rebuilt turn Point came back as
        # a plain Point — counted against quota, invisible to the episodic
        # reads. Live/replay parity gap, fixed here as an explicit clause
        # gated on the payload's own value (the `provenanceSource` shape).
        # The property stays unreachable from the generic passthrough, and
        # the payload is a server-authored journal snapshot: a
        # tenant-supplied `is_episodic` is rejected at the SDK
        # (`_sanitize_props`) and MCP (`_SERVER_MANAGED_PROPS`) boundaries.
        if p.get("is_episodic") is not None:
            set_clauses.append("n.is_episodic=$episodic")
            params["episodic"] = bool(p["is_episodic"])
        # #2897 (OD-4 disposition #3856 — ADOPT): re-apply the `tags` PROPERTY
        # half from the payload. The `PointAdded` snapshot already carries it
        # (`get_point` returns raw `properties(n)`); the fold simply never wrote
        # it, so a rebuilt graph answered no tag query. The `:Tag`/`TAGGED` half
        # is reconciled in pass 2 (`_upsert_point_edges`), and `tags` is in
        # `_POINT_HANDLED`, so the open-set passthrough does not also write it.
        # PRESENCE-based (`_stated_tags`) — the live writer's own rule, so a
        # scalar value is restored rather than silently dropped (#8317 P1).
        wrote_tags, tags_value = _stated_tags(p)
        if wrote_tags:
            set_clauses.append("n.tags=$tags")
            params["tags"] = tags_value
        # ── #15708: a USER-FORCED merge's preserved wording ──
        # PRESENCE-based on the SNAPSHOT (a PointAdded/PointPromoted record), never
        # a union: the record is the authority for what this node said at write
        # time, and `projection._apply_one` carries an omitted key forward on a
        # re-emit — the union path is `_fold_entity_mutation` (an `EntityMutated`
        # revise), which is how the forced merge journals the value in the first
        # place. An automatic capture's Point snapshot carries no `aliases`, so
        # this clause writes nothing and the claim stays free of paraphrase bloat.
        _aliases, _alias_text = stated_point_aliases(p)
        if _aliases:
            set_clauses.append("n.aliases=$aliases")
            params["aliases"] = _aliases
            if _alias_text:
                set_clauses.append("n._aliasText=$alias_text")
                params["alias_text"] = _alias_text
        from tortoise.skos_kind_resolver import explicit_type_ids

        _pk_cid = None if skip_kind_resolution else self._resolve_live_kind_concept_id(
            p.get("pointKind"),
            table="point",
            explicit_id=explicit_type_ids(p).get("kind"),
            fallback_to_other=False,
        )
        if isinstance(_pk_cid, str) and _pk_cid.strip():
            set_clauses.append("n.kindConceptId=coalesce($kcid, n.kindConceptId)")
            params["kcid"] = _pk_cid
        # Phase 2 #49: context removed — never written
        # #4457/#4520: the shared clear-then-set seam (`tortoise/vector_write.py`)
        # clears the property FIRST, in the same atomic query, so the
        # conditional `vecf32` write below actually lands on the embedded
        # engine (the overwrite there can be silently discarded). The Cypher
        # guard fires only when a real vector is written, so the CASE's
        # preserve-the-existing-value branch is unaffected and a `MERGE`-created
        # node simply has nothing to remove.
        # A retry recaptures partially restored Points. Make the explicit
        # assignment visible in the same statement as its graph-only Point
        # so a retry cannot mistake a half-written assignment for inference.
        restore_pin = ""
        if from_prewipe_snapshot:
            pin = explicit_type_ids(p, inferred).get("kind")
            if pin is not None:
                restore_pin = f" WITH n, {self._type_pin_key('Point')} AS pinKey " + _MERGE_TYPE_PINS
                params["pins"] = {"kind": pin}
        _pt_res = self.g.query(
            "MERGE (n:Point {id:$id}) " + clear_then_set_prefix("n")
            + "SET " + ", ".join(set_clauses) + restore_pin + " RETURN n.kindConceptId",
            params=params,
        )
        _live_write_note_point_props_persisted(p["id"])
        _pt_rows = getattr(_pt_res, "result_set", None) or ()
        _eff_pk_cid = _pt_rows[0][0] if _pt_rows and _pt_rows[0] else _pk_cid
        self._sync_entity_kind_concept_edges(
            "Point", "id", p["id"], kind_concept_id=_eff_pk_cid,
            supplied=None if restore_pin else p, inferred=inferred,
        )
        # Ontology v2.1: also store extractedFrom as property for query convenience.
        # #3263: many-to-many — the EDGES are authoritative (see
        # _upsert_point_edges). This scalar/array prop is a query convenience
        # ONLY, and its rule is: a STRING when a single string was passed
        # (including the inference path), and an ARRAY whenever a SEQUENCE was
        # passed — even a one-element one, which is NOT collapsed. Arrays are
        # not equality-matchable (`WHERE n.extractedFrom = '<url>'` will not hit
        # them), so exact-match callers must pass the scalar or traverse the
        # edge. (Wording aligned with sdk.py `list_drafts` and ONTOLOGY v3.11;
        # an earlier version of this comment said "the single-source case",
        # which wrongly implied one-element sequences collapse.)
        source_ref = p.get("extractedFrom")
        # #7704: the folded ref SET, beside the convenience scalar — a LIST by
        # contract, so it is written by an explicit clause here rather than by
        # the open-set passthrough (`_POINT_LIST_PROPS` is deliberately EMPTY,
        # and the list policy would drop it before the declared-key check).
        all_refs = p.get("extractedFromAll")
        _ef_clauses: list[str] = []
        _ef_params: dict = {"id": p["id"]}
        if source_ref and "extractedFrom" not in source_overrides:
            _ef_clauses.append("n.extractedFrom = $ref")
            _ef_params["ref"] = source_ref
        if (isinstance(all_refs, (list, tuple)) and all_refs
                and "extractedFromAll" not in source_overrides):
            _ef_clauses.append("n.extractedFromAll = $all")
            _ef_params["all"] = list(all_refs)
        if _ef_clauses:
            self.g.query("MATCH (n:Point {id:$id}) SET " + ", ".join(_ef_clauses),
                         params=_ef_params)
        # P1-2: Temporal — also store provenance source_id
        if prov.get("source_id"):
            self.g.query(
                "MATCH (n:Point {id:$id}) SET n.provenanceSource=$sid",
                params={"id": p["id"], "sid": prov["source_id"]},
            )
        # #2795 (D2): open-set passthrough — parity with create_point's
        # `SET n += $props` and with every other layer's _persist_extra_props.
        # This is the shared live+replay writer, so door 3's live drop and
        # rebuild's replay drop are fixed together. Handled + deny-listed keys
        # are excluded (precedence: the fixed clauses above already wrote
        # updatedAt/embedding/content_hash), and only persistable values
        # survive the shared type filter (#2894).
        # #10203 (P1): the alias is APPENDED when the payload did not own
        # `search_keys` — see the ownership note at `alias_tokens` above. The
        # key is dropped from the map (`SET n += $extra` can only assign) and
        # re-stated as a guarded append in the same query.
        alias_append_clauses: list[str] = []
        alias_append_params: dict = {}
        if alias_tokens and not owns_search_keys:
            p = dict(p)
            p.pop("search_keys", None)
            alias_append_clauses, alias_append_params = \
                identifier_alias_append_clauses(alias_tokens)
        extras = self._persist_extra_props(
            "MATCH (n:Point {id:$id})", {"id": p["id"]}, p,
            self._POINT_HANDLED | self._POINT_DENY,
            list_props=self._POINT_LIST_PROPS,
            extra_set_clauses=alias_append_clauses,
            extra_params=alias_append_params,
        )
        for key in extras:
            if key not in self._POINT_DECLARED_PROPS:
                logger.warning(
                    "Point prop %r is not declared — persisted via open-set "
                    "passthrough (#2795); declare it in POINT_PROPS for parity",
                    key)
        # #2795 indicator 4 / D4: a prop that genuinely cannot be restored
        # from the payload must be REPORTED, not dropped silently. The
        # recompute keys (`embedding`/`updatedAt`/`_nid`/`_graph_id`) are
        # fixed-clause/handled and excluded here to avoid noise; the genuinely
        # payload-hostile set is `_POINT_DENY - _POINT_HANDLED`.
        # #2958 review: warn ONCE per (source, key) per rebuild pass (the
        # `_deny_drop_warned` set, reset by `rebuild_all`) — the #548 synthetic
        # snapshot carries EP-owned state for every dreamed graph-only point, so
        # a per-row warning emitted O(N) lines and buried genuine violations. On
        # the live path the set persists for the process, which is the right
        # cadence for a policy-level signal.
        # #8018 review: the de-dup key carries the SOURCE and the text is chosen
        # by it, because two sources feed this report and they are NOT the same
        # event. On the journal arm the payload IS a journal record that carries
        # the key, so only the writer's policy refuses it. On the #548 arm the
        # payload is the pre-wipe GRAPH snapshot rather than a journal record,
        # so the snapshot carried the value into this pass.
        # Keying the de-dup on the bare key let the arm that happened to run
        # first (synthetic events sort first) speak for the other, which
        # re-minted the very misattribution #8018 removed.
        # ⛔ Neither arm may claim what this writer cannot see. "The journal never
        # carries EP state" is FALSE (`consistency.py::_JOURNAL_RESTORABLE_DENY`:
        # `posterior_alpha`/`posterior_beta`/`lastDreamedAt` fold from
        # `ConfidenceChanged`, `outdated`/`expiredAt` from the
        # PointSuperseded/PointInvalidated folds), and "this id has NO journal
        # record" is FALSE whenever the only record is a promote snapshot or a
        # revise (#6239's promote-only shape), and a promote-only id gets BOTH
        # a synthetic event and a promoting fold in the same pass (#8018
        # review round 3). Both claims are therefore made about the PAYLOAD's
        # source only — the snapshot arm names the snapshot as the carrier and
        # says NOTHING about the id's journal coverage.
        for key in self._POINT_DENY - self._POINT_HANDLED:
            if p.get(key) is None:
                continue
            warned = getattr(self, "_deny_drop_warned", None)
            if warned is None:
                warned = self._deny_drop_warned = set()
            if (from_prewipe_snapshot, key) in warned:
                continue
            warned.add((from_prewipe_snapshot, key))
            if from_prewipe_snapshot:
                # #8018 review round 3: this says what the flag PROVES — the
                # payload's source — and nothing about the id's journal
                # coverage. "(the id has no journaled creation)" was false in
                # exactly the shapes this branch must support: a promote-only
                # id (`_JOURNAL_CREATING_EVENT_TYPES` counts `PointPromoted`
                # as a creation) gets a synthetic event AND a promoting fold in
                # one pass, and the persisted-sidecar union (`synthetic_events`
                # in `rebuild_all`) is not re-checked against `log_point_ids`,
                # so an id can be BOTH synthetic and journal-created. In both
                # the sibling message below says the journal record carries the
                # key, so an id-level denial would be contradicted beside it.
                logger.warning(
                    "Point prop %r dropped — deny-listed (recompute/EP-owned, "
                    "#2795): this payload is the #548 pre-wipe graph SNAPSHOT, "
                    "not a journal record, so the snapshot is what carried the "
                    "key into this pass and the writer refuses it by policy — "
                    "a different case from the journal arm, where a record "
                    "does carry it (#8018)", key)
                continue
            logger.warning(
                "Point prop %r dropped — deny-listed (recompute/EP-owned, "
                "#2795): this payload IS the journal record and it carries "
                "the key, so only the writer's policy refuses it — a policy "
                "drop, not a journal gap. The #548 snapshot arm reports the "
                "other case, where the payload is the pre-wipe graph snapshot "
                "rather than a journal record (#8018)", key)
        # (b) a policy-denied list is also reported: the live SDK writer stores
        # raw lists, but replay refuses an UNDECLARED one, so the drop MUST be
        # visible (#2795 indicator 4 / D7). `tags` was this branch's exemplar
        # until #2897 landed — it is `_POINT_HANDLED` now and replayed by its
        # own clause, so a `custom_list`-shaped prop is what the branch
        # actually covers. The message below names the POLICY as the cause, because
        # the journal DOES carry such a key and the drop is the replay writer's
        # refusal — not missing data (#2897 states the mechanism; #8018 fixed the
        # attribution here, which had misled a real reader of #3817).
        # #2958 review: tuples count as arrays here too (engine parity).
        for key, val in p.items():
            if not (isinstance(val, (list, tuple)) and val):
                continue
            if key in self._POINT_LIST_PROPS or key in self._POINT_HANDLED \
                    or key in self._POINT_DENY or key in self._META_KEYS:
                continue
            logger.warning(
                "Point list prop %r dropped — undeclared list props are never "
                "written raw (#2795): the payload DOES carry it and replay "
                "refuses it by policy (`_POINT_LIST_PROPS` is empty), so this "
                "is a policy drop, not a journal gap (#2897, #8018)", key)
        # #4042: report which conditional derived writes actually landed (see
        # the docstring). `embedding`/`point_content_hash` are exactly the
        # values the `CASE`/`coalesce` clauses above gate on, plus the open-set
        # key set the passthrough ACTUALLY persisted (#5048).
        # #2897: `tags` rides the same report even though its own clause — not
        # the passthrough — wrote it. The pass-1b tag boundary reads the
        # WRITER'S OUTCOME rather than re-spelling its condition (the same rule
        # `mitigation_strength` follows, #5048); the drift warning above has
        # already run, so adding it here cannot produce a false "not declared".
        if wrote_tags:
            extras["tags"] = tags_value
        # Replay needs the writes this snapshot supplied, independent of
        # any older values retained by MERGE or an explicit pin.
        if "restored_sources" in params:
            extras.update(params["restored_sources"])
        if "sv" in params:
            extras["sourceVersionTransit"] = params["sv"]
        if "ref" in _ef_params:
            extras["extractedFrom"] = _ef_params["ref"]
        if "all" in _ef_params:
            extras["extractedFromAll"] = _ef_params["all"]
        if params["pk"] is not None:
            extras["pointKind"] = params["pk"]
        if "kcid" in params:
            extras["kindConceptId"] = params["kcid"]
        if _vf_val is not None:
            extras["validFrom"] = _vf_val
        if _vt_val is not None:
            extras["validTo"] = _vt_val
        return (embedding is not None, point_content_hash is not None,
                frozenset(extras))

    def _upsert_point_edges(self, p: dict, contains_session: str | None = None, *,
                            deferred_refs: list | None = None,
                            sync_tags: bool = True,
                            pinned_about: list[tuple[str, str, str]] | None = None) -> None:
        """Wire all Point edges (provenance + about + operator + session).

        Single source of truth for Point edge parity between apply() and
        rebuild_all() pass 2 (#330) — same role as _upsert_point_props for
        node properties.

        ``contains_session`` (#3947) is the CONTAINS-container link of an
        episodic turn Point, and arrives on the EVENT envelope rather than in
        the point payload: it is a capture-write structural fact, not a
        Point property. The replay reads it from the **raw** envelope BEFORE
        `_norm` (`{**ev, **ev["point"]}`) can splice the payload over it, so
        a point key of the same name cannot shadow it; `_META_KEYS` is the
        writer-side backstop that keeps the key out of the node, and the
        SDK/MCP boundary rejects are the fail-closed backstop for tenants.
        """
        # Ontology v2.1: link Point → Source via extractedFrom edge.
        # #3263: many-to-many — one edge per source. _link_source fans a list
        # out to N edges (ontology §3.3 amended to many→many).
        # #5256: the read-version anchor travels in the SAME payload as the
        # ref, on the node's own `sourceVersionTransit` carrier list. We hand it
        # to the writer as a {raw_ref: hash} map (the journal-stable key — see
        # `resolve_source_versions`) — this fold NEVER reads
        # `s.contentHash` (the Source may have advanced since live time). A
        # malformed/falsy payload contributes NO anchor rather than crashing
        # `dict(...)` or stamping a non-str value.
        source_ref = _point_all_source_refs(p) if deferred_refs is None else deferred_refs
        if source_ref:
            # The SHARED `_point_source_transit` selector: the all-or-nothing
            # `_valid_transit_pairs` shape check — a non-empty list of
            # 2-element `[str, str]` pairs whose members are BOTH non-blank —
            # PLUS the Point's own-ref filter, so a
            # partially-malformed carrier cannot stamp an edge while the node
            # clause writes no record, and a pair for a source this Point does
            # not reference is dropped by BOTH writers alike.
            _svlist = _point_source_transit(p)
            source_versions = (
                {pair[0]: pair[1] for pair in _svlist}
                if _svlist is not None else None)
            self._link_source(p["id"], source_ref,
                              source_versions=source_versions)
        # #3947: the episodic turn stream is `(:Session)-[:CONTAINS]->(:Point)`
        # (ONTOLOGY §4.5, the session container's one structural edge). NOT a
        # member of the generic direct-edge replay (#1048; the journaled
        # `DirectEdgeCreated`/`DirectEdgeRepoint` descriptors ARE replayed since
        # #8499, but this CONTAINS link is carried by the capture TURN LOOP's
        # PointAdded, not by a descriptor): it carries no caller attrs, and it
        # is the capture TURN LOOP ALONE that journals the link, on the turn's
        # own PointAdded (the only two `contains_session=` emission sites are
        # the SDK and hosted turn loops). The extractor-minted points are wired into the Session by
        # OTHER, raw CONTAINS writes scattered through the capture/extraction
        # path — every one of them unjournaled — so a journal-only `rebuild()`
        # still drops those edges; only `rebuild_all`'s `:Session` snapshot
        # restores them. That gap is #3664/#3722's scope. Do NOT read this fold
        # as covering it: the list of unjournaled writers is deliberately not
        # enumerated here, because line-number inventories rot (an earlier
        # draft of this comment cited three and missed two).
        if isinstance(contains_session, str) and contains_session:
            self._link_session(contains_session, p["id"])
        # aboutEntities → per-type about edges (Ontology v2.1 Phase 1).
        # Keep the snake_case spelling for legacy journals (#9833). When pass-2b
        # has pinned DirectEdgeCreated about-descriptors for this Point, replay
        # must NOT re-run the name cascade against the final graph — that would
        # contradict the pinned rel/target (live != rebuild). The only endpoint
        # live minted without a creation record is the name-keyed Subject stub,
        # so restore that from the snapshot mention when the descriptor names it.
        about = p.get("aboutEntities") or p.get("about_entities")
        if about and isinstance(about, list):
            if pinned_about:
                from .edges import _mint_subject_stub

                about_names = {str(n) for n in about if isinstance(n, str)}
                for _rel, _label, _tgt in pinned_about:
                    if _label != "Subject" or not isinstance(_tgt, str):
                        continue
                    if _tgt not in about_names:
                        continue
                    exists = self.g.query(
                        "MATCH (s:Subject {id:$id}) RETURN 1 LIMIT 1",
                        params={"id": _tgt},
                    ).result_set
                    if not exists:
                        _mint_subject_stub(self.g, _tgt)
            else:
                for entity_name in about:
                    self._create_about_edges(p["id"], str(entity_name))
        # #2897 (OD-4 disposition #3856 — ADOPT): the `:Tag`/`TAGGED` half — a
        # SNAPSHOT-DERIVABLE edge of exactly the kind #2489 established for
        # `extractedFrom`/`about*`: the point property determines the edge, so
        # it is never journaled separately and live/replay share ONE
        # reconciliation routine (the projection's `_sync_tags`; the SDK live
        # path delegates to it).
        # The value is read from the NODE, not from `p`: pass 1 has already
        # folded every `PointRevised` (including a tag EDIT and its explicit
        # clear), so the node holds the journal's FINAL tag value — while the
        # `PointAdded` payload this pass iterates holds only the point's
        # CREATION list. Syncing from the payload would resurrect a tag the
        # journal removed (the #3299/#2488 class;
        # `test_a_removed_tag_is_not_resurrected`). One indexed read per point,
        # and idempotent when the same id is added more than once.
        # The `isinstance(..., list)` test is `_sync_tags`' own list-only rule
        # (the live rule too), so a payload that stated a scalar `tags` restores
        # the PROPERTY without inventing edges on either path.
        if sync_tags:
            _tag_row = self.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.tags", params={"id": p["id"]},
            ).result_set
            if _tag_row and isinstance(_tag_row[0][0], list):
                self._sync_tags(p["id"], _tag_row[0][0])
        if p.get("operator"):
            self._create_edges(p)

    # #3664: the `EntityLinked` record's validated vocabulary. The record is
    # replayed from a journal FILE, so its label / relationship-type strings
    # must never be interpolated into Cypher unvalidated. Mirrors
    # ``session_link.ENTITY_LINKED_*`` EXACTLY (kept local so the projection
    # stays self-contained and import-free) — pinned by
    # tests/test_capture_entity_attachment_3664.py::test_entity_linked_vocabulary_drift,
    # because a silent divergence (writer accepts a predicate the fold
    # rejects, or vice versa) loses the edge with no error.
    _ENTITY_LINKED_RELS: frozenset = frozenset({
        "aboutSubject", "aboutObject", "aboutEvent", "aboutPoint",
        "aboutDocument", "aboutAction", "aboutSource",
    })
    _ENTITY_LINKED_LABELS: frozenset = frozenset({
        "Session", "Point", "Event", "Object", "Subject",
        "Source",
    })
    # ONTOLOGY §3.2 triples — the field sets above are their projections, but
    # membership in each set does NOT imply the COMBINATION is legal
    # (``(Session)-[:aboutSubject]->(Subject)`` is in all three sets and in no
    # triple). Mirrored EXACTLY from ``session_link.ENTITY_LINKED_TRIPLES`` and
    # pinned by the drift test.
    _ENTITY_LINKED_TRIPLES: frozenset = frozenset({
        ("aboutSubject", "Point", "Subject"),
        ("aboutSubject", "Event", "Subject"),
        ("aboutObject", "Point", "Object"),
        ("aboutObject", "Event", "Object"),
        ("aboutObject", "Session", "Object"),
        ("aboutEvent", "Point", "Event"),
        ("aboutPoint", "Event", "Point"),
        # D10: aboutDocument targets a :Source; the Document-source triples are
        # dropped (§3.2 does not permit a Source as an aboutSubject/Object/
        # Event source). Mirrored EXACTLY from session_link.ENTITY_LINKED_TRIPLES.
        ("aboutDocument", "Event", "Source"),
        ("aboutSource", "Point", "Source"),
        ("aboutSource", "Event", "Source"),
        ("aboutAction", "Point", "Point"),
    })

    def _fold_session_membership(self, raw: dict) -> int:
        """Only an explicit, flat capture record can add a session member."""
        from tortoise.projection import _writable_container_id
        from tortoise.session_link import link_session_point

        if (raw.get("type") != "EntityLinked" or "point" in raw
                or raw.get("source_label") != "Session" or raw.get("target_label") != "Point"
                or raw.get("edge_type") != "CONTAINS" or raw.get("op") not in (None, "link")
                or not _writable_container_id(raw.get("source_id"))
                or not _writable_container_id(raw.get("target_id"))):
            return 0
        return link_session_point(self, raw["source_id"], raw["target_id"])

    def _fold_entity_linked(self, ev: dict) -> int:
        """#3664: fold an ``EntityLinked`` record into its live edge.

        The capture entity-linking pass (``session_link.link_entity``) writes
        ``(Session)-[:aboutObject]->(Object)`` / ``(Point)-[:aboutObject]->
        (Object)`` edges LIVE and journals the flat logical identities. This
        fold is the replay consumer: an idempotent MERGE keyed on the two
        logical ids, so a JSONL wipe+rebuild reproduces the attachment
        (live == rebuild). Returns 1 when the edge exists after the fold, 0
        when the record is malformed or EITHER endpoint is absent (honest —
        neither was re-created by any journaled event).

        It MATCHes BOTH endpoints, so a 0-row fold is NOT target-specific: a
        missing Session/Point SOURCE 0-rows exactly like a missing target.

        Back-compat wrapper over :meth:`_fold_entity_linked_reason`, which
        additionally distinguishes a MALFORMED record from an ABSENT endpoint
        so the trailing sweeps can make the malformed case observable without
        letting an honestly absent endpoint flood the log (review P2, #3722).
        """
        matched, _reason = self._fold_entity_linked_reason(ev)
        return matched

    def _fold_entity_linked_reason(self, ev: dict) -> tuple[int, str]:
        """Fold one ``EntityLinked`` record; return ``(edge_present, reason)``.

        ``reason`` is ``"ok"`` (the edge exists after the fold), ``"absent"``
        (a well-formed link whose endpoint was not re-created — silent: an
        absent entity is normal, not a defect), or ``"malformed"`` (unknown
        ``edge_type``/label, a non-string field, or an unwritable id — the
        record is a journal DEFECT). The malformed case WARNs here, and only
        here, so EVERY consumer (``apply()``, ``rebuild_all``'s sweep, and
        ``fold_deferred_entity_links``) gets the signal from one place, while
        the absent case stays quiet.

        The two ids come from a journal FILE and ride as Cypher parameters,
        so they get the SAME ``_writable_id`` gate the sibling folds use
        (``_revise_point`` / ``_apply_annotator`` / PointRetracted): a NUL or
        lone-surrogate id raises at parameter parse, and ``rebuild_all``'s
        sweep has no try/except — that raise would abort the rebuild AFTER
        the wipe. A malformed id is a NO-OP here.
        """
        from tortoise.projection import _writable_id

        def _malformed(why: str) -> tuple[int, str]:
            logger.warning(
                "EntityLinked fold dropped a MALFORMED record (%s): id=%r "
                "source_id=%r source_label=%r target_id=%r target_label=%r "
                "edge_type=%r — the journal line is not a replayable link",
                why, ev.get("id") if isinstance(ev, dict) else None,
                ev.get("source_id") if isinstance(ev, dict) else None,
                ev.get("source_label") if isinstance(ev, dict) else None,
                ev.get("target_id") if isinstance(ev, dict) else None,
                ev.get("target_label") if isinstance(ev, dict) else None,
                ev.get("edge_type") if isinstance(ev, dict) else None,
            )
            return 0, "malformed"

        if not isinstance(ev, dict):
            return 0, "malformed"
        rel = ev.get("edge_type", "aboutObject")
        # Type-check BEFORE the membership test: ``edge_type`` /
        # ``source_label`` / ``target_label`` come from a journal FILE and a
        # list/dict value raises ``TypeError: unhashable type`` on the frozen
        # -set lookup. ``rebuild_all``'s sweep has no try/except, so that
        # raise would abort the whole rebuild AFTER the wipe — a malformed
        # line must be a NO-OP, exactly as this fold's docstring promises.
        # #12211: resolve to the base-str content before the allowlist test so
        # a str subclass __str__ cannot render a different interpolated value.
        if not isinstance(rel, str):
            return _malformed("unknown/non-string edge_type")
        rel = str.__str__(rel)
        if rel not in self._ENTITY_LINKED_RELS:
            return _malformed("unknown/non-string edge_type")
        src_label = ev.get("source_label")
        if not isinstance(src_label, str):
            return _malformed("unknown/non-string source_label")
        src_label = str.__str__(src_label)
        if src_label not in self._ENTITY_LINKED_LABELS:
            return _malformed("unknown/non-string source_label")
        tgt_label = ev.get("target_label", "Object")
        if not isinstance(tgt_label, str):
            return _malformed("unknown/non-string target_label")
        tgt_label = str.__str__(tgt_label)
        if tgt_label not in self._ENTITY_LINKED_LABELS:
            return _malformed("unknown/non-string target_label")
        sid = ev.get("source_id") or ev.get("id")
        tid = ev.get("target_id")
        if not _writable_id(sid) or not _writable_id(tid):
            return _malformed("unwritable/NUL-surrogate endpoint id")
        # The COMBINATION must be a permitted ONTOLOGY §3.2 triple. Checking
        # each field alone admits (Session)-[:aboutSubject]->(Subject) and
        # (Point)-[:aboutPoint]->(Point), which the table forbids — and the
        # fold would faithfully replay an edge the ontology does not have.
        if (rel, src_label, tgt_label) not in self._ENTITY_LINKED_TRIPLES:
            return _malformed("not a permitted ONTOLOGY §3.2 triple")
        # #16552 review P2: `op="unlink"` is the retraction half of the
        # record. A body edit that moves a PR's closing keyword deletes the
        # stale edge live and journals this record, so replay must DELETE the
        # same concrete edge instead of MERGEing it back (the stale link would
        # otherwise be resurrected from the older create record). Unknown op
        # values are malformed — never silently treated as a link.
        op = ev.get("op")
        if op is not None and op not in ("link", "unlink"):
            return _malformed("unknown/non-string op")
        # #1370: the binding confidence is OPTIONAL on the record. It is SET
        # only when present, mirroring the live writer's conditional SET — so
        # a later no-confidence EntityLinked for the same edge cannot clear a
        # confident one on replay (the live pre-probe short-circuits, and this
        # fold must agree). The value is coerced fail-closed by the SHARED
        # helper: non-numeric, bool, NaN/±inf, overflow (10**400) and
        # out-of-[0,1] values all become None — no SET, no FalkorDB parameter
        # rejection (a raise here would abort rebuild_all AFTER the wipe).
        from tortoise.session_link import coerce_confidence
        if op == "unlink":
            r = self.g.query(
                f"MATCH (s:{src_label} {{id:$sid}})-[e:{rel}]->"
                f"(t:{tgt_label} {{id:$tid}}) "
                "DELETE e RETURN count(*)",
                params={"sid": sid, "tid": tid},
            )
            n = int(r.result_set[0][0]) if r.result_set else 0
            return (1, "ok") if n else (0, "absent")
        conf = coerce_confidence(ev.get("confidence"))
        if conf is None:
            r = self.g.query(
                f"MATCH (s:{src_label} {{id:$sid}}), (t:{tgt_label} {{id:$tid}}) "
                f"MERGE (s)-[:{rel}]->(t) RETURN count(s)",
                params={"sid": sid, "tid": tid},
            )
        else:
            r = self.g.query(
                f"MATCH (s:{src_label} {{id:$sid}}), (t:{tgt_label} {{id:$tid}}) "
                f"MERGE (s)-[e:{rel}]->(t) SET e.confidence=$conf "
                "RETURN count(s)",
                params={"sid": sid, "tid": tid, "conf": float(conf)},
            )
        n = int(r.result_set[0][0]) if r.result_set else 0
        return (1, "ok") if n else (0, "absent")

    def fold_deferred_entity_links(self, events,
                                   hard_delete_seqs=None) -> int:
        """Fold a trailing batch of ``EntityLinked`` records (#3664).

        ``apply()`` is a ONE-record API, so it folds the type inline — correct
        on the live path, where both endpoints already exist. The whole-journal
        apply()-based replay engines (``rebuild()``, ``recover_from_log``,
        ``backup.restore``'s JSONL fallback) buffer the records and call this
        AFTER every creation event has applied, so a link whose endpoint is
        created LATER in the journal still folds — the same forward-reference
        treatment ``rebuild_all`` gives the type. Without this the engines
        disagree on a forward-reference journal. The fold is an idempotent
        MERGE, so deferral changes nothing else.

        ``events`` is a sequence of ``(journal_seq, record)`` pairs — the seq
        is what makes the HARD-DELETE staleness rule below possible. A bare
        record is also accepted (its list index is its seq) so a caller with
        no envelope still works.

        ``hard_delete_seqs`` (``{id: {label: max_hard_delete_seq}}``, built
        by ``projection.journal_hard_delete_seqs``) makes the fold HARD-DELETE
        aware. ``_fold_entity_linked`` is an unconditional MATCH…MERGE, and
        ids are reused routinely (name-deterministic for Object/Subject,
        content-addressed for Points), so without this boundary a link whose
        endpoint was deleted and later re-created under the SAME id came back
        on replay while live had no such edge — the deleted link RESURRECTED.
        A link at seq L whose source OR target has a hard delete at a seq
        AFTER L **that can remove that endpoint's LABEL** is therefore
        skipped. The label test is load-bearing (#3722 review cycle 5 P2):
        ``EntityMutated`` replays ``_delete_entity_by_id`` (the six canonical
        labels only) and ``PointsMerged`` removes Points only, so a journaled
        hard delete can NEVER remove a ``:Session`` node — an id-only test
        wrongly suppressed a live ``(Session)-[:aboutObject]->(Object)`` edge
        whenever any other-label entity with the same id was deleted later.
        The boundary is EXACT per ``(id, label)`` (#3722 review cycle 6 P2):
        each label carries the max seq of a delete that can remove IT, so a
        later ``PointsMerged`` never suppresses an ``Object``-side link whose
        same-id ``Object`` was re-created after an earlier delete.
        A later re-link (its own seq > the delete) is judged on its own seq
        and survives, so the rule needs no extra state.

        Returns the number of links APPLIED (the edge exists after the fold) —
        the honest count: a MALFORMED record, an ABSENT endpoint, and a STALE
        link are all DROPPED and never counted as applied (review P2, #3722).
        """
        # #3722 review (cycle 5): the label-aware staleness helper lives next
        # to the reader that now publishes per-delete label sets (lazy import
        # mirrors ``_writable_id`` — avoids the import cycle).
        from tortoise.projection import _hard_delete_suppresses

        hard_delete_seqs = hard_delete_seqs or {}
        applied = 0
        for seq, raw in _seq_events(events):
            ev = self._norm(raw) if isinstance(raw, dict) else raw
            if isinstance(ev, dict):
                sid = ev.get("source_id") or ev.get("id")
                tid = ev.get("target_id")
                if (_hard_delete_suppresses(
                        hard_delete_seqs, sid, ev.get("source_label"), seq)
                        or _hard_delete_suppresses(
                            hard_delete_seqs, tid,
                            ev.get("target_label", "Object"), seq)):
                    # Stale: the live endpoint was hard-deleted AFTER this
                    # link, and its re-creation does not bring the edge back.
                    continue
            matched, _reason = self._fold_entity_linked_reason(ev)
            applied += matched
        return applied

    def _session_delivery_decide(self, ev: dict, kind: str) -> tuple[bool, int | None]:
        """Decide whether one Session lifecycle delivery may fold here.

        A deleted Session is a tombstone that outlives its node: a retried old
        SessionRecorded may not revive it, and a retried old SessionDeleted may
        not remove a replacement.  Numbered journal positions order deliveries;
        unpositioned/allocated deliveries fall back to the deterministic
        delivery digest.
        """
        from tortoise.source_identity import _session_delivery

        if not isinstance(ev, dict):
            return True, None
        sid = ev.get("id")
        if not isinstance(sid, str) or not sid:
            return True, None
        identity = session_edit_identity(ev)
        digest = identity.digest
        receipt = _session_delivery.get()
        receipt_position = None
        if (receipt is not None and receipt.projection is self
                and receipt.digest == digest
                and receipt.session_id in (None, sid)
                and receipt.kind in (None, "", kind)):
            if receipt.applied is False:
                return False, receipt.position
            if receipt.applied is True:
                # The record's effective decision is authoritative: a stale
                # marker left by an upgrade/restore must not override an
                # applied fold or refuse an applied deletion.
                return True, receipt.position
        seq = getattr(self, "_replay_seq", -1)
        if receipt_position is not None:
            seq = receipt_position
        has_seq = isinstance(seq, int) and seq >= 0
        rows = self._exec_skos_cypher(
            self.g,
            "OPTIONAL MATCH (s:Meta {key:$key}) "
            "RETURN s.state, s.seq, s.digest, s.positioned, s.unpositioned_seen",
            {"key": "skos:SessionState:" + sid},
        ).result_set
        state_seq = None
        state_kind = None
        state_digest = None
        state_unpositioned = False
        state_unpositioned_seen = False
        if rows and rows[0]:
            state_kind = rows[0][0]
            state_digest = rows[0][2]
            if len(rows[0]) > 3 and rows[0][3] is not None and not rows[0][3]:
                state_unpositioned = True
            if len(rows[0]) > 4 and rows[0][4]:
                state_unpositioned_seen = True
            if rows[0][1] is not None:
                try:
                    state_seq = int(rows[0][1])
                except (TypeError, ValueError):
                    state_seq = None
        identified = bool(ev.get("event_id"))
        positional_only = identity.instant is None and not identified
        tokens = session_delivery_tokens(identity, identified=identified)
        alias_tokens = session_delivery_tokens(identity, identified=False)
        precise_keys = {"skos:SessionDelivery:" + t for t in tokens}
        if has_seq:
            if state_seq is not None and seq < state_seq:
                return False, seq
            # A delivery already marked at another position is a retry of
            # that delivery: position ordering alone would let it revive a
            # deleted Session or remove a later incarnation.
            marked = self._exec_skos_cypher(
                self.g,
                "MATCH (d:Meta) WHERE d.key IN $keys "
                "RETURN d.key, d.seq, d.journal_only, d.applied",
                {"keys": ["skos:SessionDelivery:" + t for t in alias_tokens]},
            ).result_set
            marker_info = self._session_marker_info(
                marked, precise_keys, identified)
            marker_seqs = [ms for ms, _ in marker_info]
            refused_markers = [ms for ms, applied in marker_info if not applied]
            if positional_only:
                # An anonymous undated payload has no identity beyond its
                # position: a later position is a legitimate re-capture
                # (#7951) while the state is positioned. Once an unpositioned
                # delivery is the latest state, any already-seen delivery is
                # older than it — a renumbered retry is refused. A sticky
                # unpositioned_seen refuses only a renumbered retry (a marker
                # at another position), never the own-position replay.
                if any(ms == seq for ms in refused_markers):
                    return False, seq
                if state_unpositioned and marker_seqs:
                    return False, seq
                if any(ms is None for ms in marker_seqs):
                    return False, seq
                if (state_unpositioned_seen
                        and any(ms is not None and ms != seq
                                for ms in marker_seqs)):
                    return False, seq
                if ((state_unpositioned or state_unpositioned_seen)
                        and not any(ms == seq for ms in marker_seqs)):
                    # Mirror the record's earlier-journal-with-unpositioned
                    # guard: the journal drops ts/event_id, so an anonymous
                    # undated payload matching ANY earlier delivery of this
                    # session after an unpositioned delivery is a retry.
                    payload_marker = self._exec_skos_cypher(
                        self.g,
                        "MATCH (d:Meta) WHERE d.key STARTS WITH $prefix "
                        "AND d.journal_only = true "
                        "RETURN d.key LIMIT 1",
                        {"prefix": "skos:SessionDelivery:" + identity.prefix},
                    ).result_set
                    if payload_marker:
                        return False, seq
                return True, seq
            # A previously refused delivery stays refused (the record keeps
            # its binding row at applied=false).
            if refused_markers:
                return False, seq
            # The latest fold was unpositioned: a delivery already seen is
            # older than it, never a new numbered incarnation. A sticky
            # unpositioned_seen refuses a marker at another position, not the
            # own-position replay.
            if marker_seqs:
                if (state_unpositioned
                        or any(ms is None or ms != seq
                               for ms in marker_seqs)):
                    return False, seq
            elif (state_unpositioned and state_seq is not None
                    and seq <= state_seq):
                return False, seq
            return True, seq
        if receipt is not None and receipt.applied is True:
            return True, None
        markers = self._exec_skos_cypher(
            self.g,
            "MATCH (d:Meta) WHERE d.key IN $keys "
            "RETURN d.key, d.seq, d.journal_only, d.applied",
            {"keys": ["skos:SessionDelivery:" + t for t in alias_tokens]},
        ).result_set
        marker_info = self._session_marker_info(
            markers, precise_keys, identified)
        if any(not applied for _, applied in marker_info):
            return False, None
        if marker_info:
            # A repeated delivery of the operation the session already
            # records is idempotent (and still runs its cleanup); a retry that
            # would switch state — revive a delete or remove a replacement —
            # is refused.
            if ((state_kind == kind and state_digest in (None, digest))
                    or (kind == "deleted" and state_kind is None)):
                return True, None
            return False, None
        return True, None

    @staticmethod
    def _session_marker_info(
        rows: Any, precise_keys: set[str], identified: bool,
    ) -> list[tuple[int | None, bool]]:
        """Seq and applied evidence from Session delivery markers.

        An identified delivery trusts its precise digest markers; a journal-
        only (pre-binding, unbound) alias marker is also evidence because the
        journal dropped event_id before any binding row existed. A binding-
        backed alias marker belongs to a known event and must not refuse a
        genuinely new identified incarnation. A missing `applied` property is
        treated as applied (markers written before refusal evidence existed).
        """
        info: list[tuple[int | None, bool]] = []
        for row in rows or []:
            key = row[0] if len(row) > 0 else None
            unbound = bool(row[2]) if len(row) > 2 else False
            applied = True if len(row) < 4 or row[3] is None else bool(row[3])
            if identified and key not in precise_keys and not unbound:
                continue
            try:
                seq = (None if len(row) < 2 or row[1] is None
                       else int(row[1]))
            except (TypeError, ValueError):
                seq = None
            info.append((seq, applied))
        return info

    def _session_marker_keys(self, identity: Any) -> list[str]:
        """Delivery marker keys for this event plus any receipt alias spelling."""
        from tortoise.source_identity import _session_delivery

        tokens = session_delivery_tokens(identity)
        keys = ["skos:SessionDelivery:" + t for t in tokens]
        receipt = _session_delivery.get()
        if (receipt is not None and receipt.projection is self
                and receipt.digest == identity.digest):
            for alias in getattr(receipt, "alias_digests", ()):
                key = "skos:SessionDelivery:" + alias
                if key not in keys:
                    keys.append(key)
        return keys

    def _session_delivery_refuse(self, ev: dict, kind: str, seq: int | None) -> None:
        """Persist refusal evidence without overwriting an applied marker."""
        if not isinstance(ev, dict):
            return
        sid = ev.get("id")
        if not isinstance(sid, str) or not sid:
            return
        from tortoise.source_identity import _session_delivery

        identity = session_edit_identity(ev)
        receipt = _session_delivery.get()
        if (receipt is not None and receipt.projection is self
                and receipt.applied is False
                and receipt.persisted is False
                and receipt.digest == identity.digest):
            # A transient record-side failure left no persisted decision;
            # persisting a graph refusal would poison a later successful retry
            # that the record did not refuse.
            return
        keys = self._session_marker_keys(identity)
        self._exec_skos_cypher(
            self.g,
            "UNWIND $keys AS k MERGE (d:Meta {key:k}) "
            "SET d.applied = coalesce(d.applied, false), "
            "d.session = coalesce(d.session, $sid), "
            "d.kind = coalesce(d.kind, $kind), "
            # An applied marker is evidence of a DIFFERENT delivery that shares
            # an alias key (e.g. an older unpositioned fold); never stamp this
            # refused delivery's seq onto it or its own-position replay would
            # match the corrupted marker and apply. Only a fresh/refused marker
            # records this position.
            "d.seq = CASE WHEN coalesce(d.applied, false) THEN d.seq "
            "ELSE coalesce(d.seq, $seq) END, "
            # A numbered refusal writes a binding row at its seq, so a restored
            # pre-binding marker at THAT seq is no longer unbound upgrade
            # evidence; leaving journal_only=true would refuse a later genuinely
            # new delivery that the record accepts.
            "d.journal_only = CASE WHEN d.seq = $seq THEN false "
            "ELSE coalesce(d.journal_only, false) END",
            {"keys": keys, "sid": sid, "kind": kind, "seq": seq},
        )
        if seq is not None:
            # Restore writes BOTH the dated journal spelling and the undated
            # payload alias as markers at this seq; clearing only the refused
            # event's own token keys leaves the sibling spelling flagged as
            # unbound upgrade evidence, refusing a later genuinely new
            # delivery that the record accepts.
            self._exec_skos_cypher(
                self.g,
                "MATCH (d:Meta) WHERE d.key STARTS WITH 'skos:SessionDelivery:' "
                "AND d.seq = $seq AND d.session = $sid "
                "SET d.journal_only = false",
                {"seq": seq, "sid": sid},
            )

    def _session_delivery_mark(self, ev: dict, kind: str, seq: int | None) -> None:
        """Persist the delivery evidence and the session's latest tombstone."""
        if not isinstance(ev, dict):
            return
        sid = ev.get("id")
        if not isinstance(sid, str) or not sid:
            return
        identity = session_edit_identity(ev)
        keys = self._session_marker_keys(identity)
        if seq is None:
            # Only THIS delivery's precise digest may establish that it is an
            # already-positioned replay: the journal-alias token is shared by
            # distinct event_ids with the same payload and timestamp.
            positioned_already = self._exec_skos_cypher(
                self.g,
                "MATCH (d:Meta {key:$key}) "
                "WHERE d.seq IS NOT NULL AND d.applied = true RETURN d.key",
                {"key": "skos:SessionDelivery:" + identity.digest},
            ).result_set
            if positioned_already:
                # An idempotent unpositioned replay of an already-positioned
                # delivery must not erase its seq or downgrade the state pin.
                return
        self._exec_skos_cypher(
            self.g,
            "UNWIND $keys AS k MERGE (d:Meta {key:k}) "
            "SET d.applied=true, d.session=$sid, d.kind=$kind, d.seq=$seq, "
            "d.journal_only=false",
            {"keys": keys, "sid": sid, "kind": kind, "seq": seq},
        )
        if seq is None:
            self._exec_skos_cypher(
                self.g,
                "MERGE (s:Meta {key:$key}) SET s.state=$kind, s.digest=$digest, "
                "s.positioned=false, s.unpositioned_seen=true",
                {"key": "skos:SessionState:" + sid, "kind": kind,
                 "digest": identity.digest},
            )
        else:
            self._exec_skos_cypher(
                self.g,
                "MERGE (s:Meta {key:$key}) SET s.state=$kind, s.seq=$seq, "
                "s.digest=$digest, s.positioned=true",
                {"key": "skos:SessionState:" + sid, "kind": kind,
                 "seq": seq, "digest": identity.digest},
            )

    def _fold_session_recorded(self, ev: dict) -> int:
        """#3664: fold a ``SessionRecorded`` record into the :Session node.

        The capture path MERGEs the Session with a raw graph write; this
        record is its journal carrier, so the node (and any ``EntityLinked``
        edge from it) replays. Idempotent MERGE keyed on ``id``; ``created_at``,
        ``source``, ``actor_user_id`` and ``capture_lane`` are coalesce-preserved
        (first writer wins, mirroring the live merge), ``turn_count`` tracks the
        latest journaled capture. Returns 1 when the node exists after the fold,
        0 on a malformed record.

        BOTH the id and every journal-derived property value are gated for
        WRITABILITY, not just type (review P1): a NUL / lone-surrogate id and
        a map-valued ``created_at`` / ``turn_count`` / ``harness`` /
        ``actor_user_id`` / ``capture_lane`` payload are each REJECTED by
        ``_annotator_value_ok`` BEFORE the bind — a malformed id is a NO-OP
        (return 0), a malformed field is OMITTED, never bound, so neither can
        reach parameter parse. That matters because ``rebuild_all`` folds this
        record INLINE (no try/except) AFTER the wipe.

        ``entity_links_attempted`` / ``entity_links_created`` are carried by a
        ``SessionRecorded`` the capture emits after the link pass
        (``sdk.capture_session``, whose public name #4282 retired — the body survives as
        `_capture_session` and emits the same four stamps the hosted lane does) —
        the THIRD of the four, after the turn
        write's own trailing record (#4911) — so the counters the live raw SET
        writes are durable too — ``recover_from_log`` / a journal-only
        ``rebuild()`` otherwise came back with them null (review P2, #3722).

        ``capture_ok`` / ``capture_extractor`` ride the last, TRAILING
        ``SessionRecorded`` the capture emits right after the live
        ``SET s.capture_ok / s.capture_extractor`` — the FOURTH record. Without it those two came
        back null on a journal-only rebuild, and null is CONSUMED by the
        #2335 WI-2b TRUE-retry gate as the legacy "presumed captured" case — a
        session whose capture FAILED stopped retrying (review P2, #3722).
        Same overwrite semantics as the live SET (these are not
        coalesce-preserved); a NUL-laden string is OMITTED by the shared value
        gate, never bound.

        ``capture_redactions`` (#4911) rides the trailing record
        ``sdk._write_capture_turns`` emits after its live
        ``SET s.capture_redactions`` — the SECOND of the four, emitted right
        after the capture's opening record and BEFORE the link pass, same
        reason as the pair below: a
        journal-only rebuild must not restore the Session as though nothing
        was ever redacted. Overwrite semantics, like ``turn_count``.
        """
        from tortoise.projection import (
            _annotator_value_ok,
            _log_identity_skip,
            _writable_container_id,
        )

        if not isinstance(ev, dict):
            return 0
        sid = ev.get("id")
        # #9599: a BLANK id is not an identity, and this is the REPLAY half of
        # the refusal the capture doors make. The rule is `_writable_container_id`
        # — the SAME gate `_link_session` applies to `contains_session`, one
        # owner for both journal carriers. `_writable_id` deliberately still
        # admits a blank (#9599) because it is shared with entity NAMES, whose
        # fold must not be widened. Without the extra clause a journal written
        # before the doors refused resurrects a `:Session {id:'   '}` on
        # rebuild — an indexed key the engine cannot serve back to an equality
        # seek, so the container is invisible and every later capture mints a
        # duplicate on it. An ABSENT id is ordinary here: `_log_identity_skip`
        # stays silent for it (no identity was named at all).
        # ⛔ `drops_record=True` (#8840/#8702): this `return` IS the record's
        # death — the container is not written at all — so the replay accounting
        # must count it as a DROPPED record, not as an identity refused INSIDE a
        # record that still replayed (that clause states the record IS in the
        # graph, which is false here, and it hides a missing `:Session` from the
        # operator). Same convention as the Point creation anchors
        # (`FalkorProjection.apply`). The sibling `_link_session` arm
        # deliberately does NOT pass it: an edge is lost there, not a record.
        if not _writable_container_id(sid):
            _log_identity_skip("Session", sid, "id (MERGE key)",
                               event_id=ev.get("event_id"),
                               where="FalkorProjection._fold_session_recorded",
                               drops_record=True)
            return 0
        sets: list[str] = []
        params: dict = {"sid": sid}
        created_at = ev.get("created_at")
        if created_at is not None and _annotator_value_ok(created_at):
            sets.append("s.created_at=coalesce(s.created_at, $created_at)")
            params["created_at"] = created_at
        # #3516 §B: the producer lane. Folded with coalesce (first writer wins)
        # to MATCH the live capture write, which is also first-writer-wins.
        # #9206: this arm is LIVE, not a guard — the hosted capture lane passes
        # `capture_lane` to the shared writer, and that writer now journals it
        # itself in `SessionRecorded` (measured: `capture_lane="hook"` restores
        # across a journal-only rebuild). No caller passes `on_session_merged`
        # any more: the writer IS the journal carrier, so the coalesce below is
        # the live/replay parity rule, not a future guard.
        lane = ev.get("capture_lane")
        if lane is not None and _annotator_value_ok(lane):
            sets.append("s.capture_lane=coalesce(s.capture_lane, $v_capture_lane)")
            params["v_capture_lane"] = lane
        # #3516 §B: the client-timestamp floor's inputs, with the SAME guard
        # status as `capture_lane` above — no producer journals these yet, so
        # this is a GUARD for the first journaling lane rather than a parity
        # property that holds today. Without it a journal-only rebuild restores
        # a Session whose floor reads DISABLED where live it was evaluable, and
        # the two legs would disagree about the same session.
        _cap_at = ev.get("client_captured_at")
        if _cap_at is not None and _annotator_value_ok(_cap_at):
            # #3516 §B: the instant and its clock are ONE PAIR. The `CASE` — not
            # the clause order — is what makes it correct: MEASURED on FalkorDB,
            # every `SET` right-hand side is evaluated against the row as it was
            # at the START of the `SET` clause, so `s.client_captured_at` still
            # reads the PRE-update value either way. Independent coalescing would
            # let a replayed event hang a later event's clock on an earlier
            # event's instant, flipping the floor from PASSED to DISABLED.
            #
            # The guard is TRUTHINESS, matching the sink it mirrors
            # (`sdk._write_session_and_turns`) — `""`/`0`/`False` must be absent
            # on replay exactly as they are live, or a rebuild disagrees with the
            # thing it is rebuilding.
            _cap_src = ev.get("client_captured_at_source")
            if _cap_src and _annotator_value_ok(_cap_src):
                sets.append(
                    "s.client_captured_at_source=CASE WHEN s.client_captured_at IS NULL "
                    "THEN $v_client_captured_at_source ELSE s.client_captured_at_source END")
                params["v_client_captured_at_source"] = _cap_src
            sets.append(
                "s.client_captured_at=coalesce(s.client_captured_at, $v_client_captured_at)")
            params["v_client_captured_at"] = _cap_at
        # #3516 §D: the transcript stem the capture came from. Set-if-absent
        # (coalesce), the SAME semantics as the live raw SET
        # (`sdk._write_session_and_turns`): the store-sync backstop ships the
        # SAME session after the hook, and an absent/different stem from the
        # later writer must never relabel what the hook observed. The
        # truthiness guard matches the sink too — `""`/`0`/`False` stay absent
        # on replay exactly as they are live. Without this arm a journal-only
        # rebuild loses `source` and live/replay diverge (review P2).
        _src = ev.get("source")
        if _src and _annotator_value_ok(_src):
            sets.append("s.source=coalesce(s.source, $v_source)")
            params["v_source"] = _src
        for prop in ("turn_count", "harness", "entity_links_attempted",
                     "entity_links_created", "capture_ok",
                     "capture_extractor", "capture_redactions",
                     # #15541: the capture diagnostic (#15473), as JSON TEXT.
                     # It is in this list for the reason the comment above gives
                     # for `capture_redactions`: the live write is a raw graph
                     # SET on the capture path, so without the mirror a
                     # journal-only rebuild restores the Session with the
                     # diagnostic absent — and a diagnostic that expires on a
                     # rebuild is the same "read it at write time or lose it"
                     # defect the property exists to end. The event is emitted
                     # ONLY when a value was collected, and the live SET uses
                     # coalesce, so replay and live agree on "not collected".
                     "capture_diagnostics"):
            val = ev.get(prop)
            if val is not None and _annotator_value_ok(val):
                sets.append(f"s.{prop}=$v_{prop}")
                params[f"v_{prop}"] = val
        # #10000: the turn ID-SPACE end. It is NOT `turn_count`'s sibling
        # (`turn_count` is a WINDOW LENGTH: an APPEND at `turn_offset=2` writes
        # `_t2`/`_t3` while the count reads 2), and the stale-turn sweep is
        # bounded by it — so a journal-only rebuild that dropped it left
        # `_rebuild_all_replay`'s `coalesce(s.turn_max_index, s.turn_count, 0)`
        # fallback substituting a WINDOW LENGTH for the mark, i.e. re-opening the
        # #1920 residue this property exists to close (#10000 review P1).
        #
        # The fold MIRRORS the live clause exactly — a PLAIN assignment, and that
        # is the point: the live write stores the session's LIVE id-space end
        # (`sdk._write_session_and_turns`, which LOWERS it on a shorter
        # re-capture after sweeping the surplus that re-capture leaves behind), so
        # a replay in journal order must leave the same value the live node has.
        # A monotone-up CASE here was the first shape and it DIVERGES: replaying
        # `tmi=3` then `tmi=0` put 3 on a node the live write left at 0 — the
        # reader's tail witness (`record_read._shortfall`) then reports a healthy
        # shrunk session as truncated, but only after a rebuild (#10000 review P2).
        _tmi = ev.get("turn_max_index")
        if _tmi is not None and _annotator_value_ok(_tmi):
            sets.append("s.turn_max_index=$v_turn_max_index")
            params["v_turn_max_index"] = _tmi
        # #9206 (review P1): the two ATTRIBUTION props the same session MERGE
        # writes. Set-if-absent on BOTH sides (the live clause is a `coalesce`),
        # so a later producer cannot relabel the machine/model that captured the
        # session — and a journal-only rebuild keeps them instead of restoring
        # the node without either (measured before this arm).
        for _prop, _param in (("machine_id", "v_machine_id"),
                              ("model", "v_model")):
            _val = ev.get(_prop)
            if _val is not None and _annotator_value_ok(_val):
                sets.append(f"s.{_prop}=coalesce(s.{_prop}, ${_param})")
                params[_param] = _val
        sets.append("s.is_episodic=true")
        if ev.get("actor_user_id") is not None:
            uid = ev["actor_user_id"]
            if _annotator_value_ok(uid):
                sets.append("s.actor_user_id=coalesce(s.actor_user_id, $uid)")
                params["uid"] = uid
        # A recovery can race with deletion after updating the live Session.
        # Its terminal record may update an existing Session during replay.
        # Both clauses stay literal so the :Session writer inventory
        # (tools/session_retrofit_audit.py) still attributes this site.
        if ev.get("recovery_terminal") is True:
            r = self.g.query(
                f"MATCH (s:Session {{id:$sid}}) SET {', '.join(sets)} "
                "RETURN count(s)",
                params=params,
            )
        else:
            r = self.g.query(
                f"MERGE (s:Session {{id:$sid}}) SET {', '.join(sets)} "
                "RETURN count(s)",
                params=params,
            )
        return int(r.result_set[0][0]) if r.result_set else 0

    def _link_session(self, session_id: str, point_id: str) -> None:
        """Recreate the capture Session + its CONTAINS edge to one turn (#3947).

        The `:Session` node is itself part of the unjournaled capture write
        (the live loop MERGEs it raw, right before the turn loop), so a
        replay has to recreate it here — carrying `is_episodic: true`, the
        flag the ontology pins on the session container (ONTOLOGY §4.5: "The
        capture graph's :Session node (session container, CONTAINS → turn
        Points) also carries is_episodic: true").

        Ordering mirrors the live loop: the node MERGE runs BEFORE the edge
        MERGE — a full-path MERGE with a missing edge makes FalkorDB create
        the whole path from scratch, duplicating the Point node (#490 review
        P2-2).

        FALLBACK (originally review F6): this recreates a MINIMAL Session —
        `id` + `is_episodic` only. It is the path for a journal that carries
        NO `SessionRecorded` for the session: a pre-#3664 journal, or a
        journal-less/hosted lane whose live capture never journaled the node.
        For such a journal a journal-only `rebuild()` has nothing to replay,
        so `capture_ok`, `turn_count` and `created_at` come back absent, and a
        later capture may read `capture_ok=None` as the legacy "presumed
        captured" case (#2335) instead of retrying.

        The durable JOURNAL carrier now exists (#3664, this change): the SDK
        capture emits `SessionRecorded` (node props + the entity-link outcome
        counters, and a trailing record carrying `capture_ok` /
        `capture_extractor`), folded by `_fold_session_recorded` — so for any
        post-#3664 journal `rebuild()` restores the full container and this
        method's `SET s.is_episodic=true` is a harmless re-assertion. For
        `rebuild_all` the pre-wipe `:Session` snapshot restore loop runs
        BEFORE pass 2 (this method's only call site, reached via
        `_upsert_point_edges`), so the full container is written FIRST and
        this minimal MERGE is a no-op on properties — the stub is never
        written, hence never overwritten. So the durability split is now:
        `rebuild_all` carries the container (and its CONTAINS links) via the
        pre-wipe sidecar; a journaled capture carries it via `SessionRecorded`;
        only a journal with no `SessionRecorded` still yields the stub.
        """
        # #7369: `session_id` is the Session MERGE key (`MERGE (s:Session
        # {id:$sid})`), reached from `PointAdded.contains_session` off the raw
        # journal envelope — an unwritable one aborts after the wipe.
        #
        # #9553 review P2: the gate is `_writable_container_id`, which adds the
        # BLANK refusal to `_writable_id` — measured, because an indexed graph
        # cannot match a whitespace-only key at all, so this method would both
        # mint a DUPLICATE `:Session` and land no edge (see that predicate's
        # docstring). The record projection refuses the same ids, and the two
        # gates are pinned equal, so a whitespace-only `contains_session` is
        # dropped by BOTH routes instead of by one. ⛔ ONE owner, both carriers
        # (#9599 review): this is the `contains_session` arm, and
        # `_fold_session_recorded` above applies the SAME predicate to its
        # `SessionRecorded` id — a pre-fix journal can name the blank session
        # through either one. An earlier revision of this branch stacked a
        # THIRD predicate (`tortoise.ids.session_id_refusal`) here in front of
        # this gate; it is removed, because two predicates for one identity
        # rule is how the pins and the code drift apart.
        from tortoise.projection import _log_identity_skip, _writable_container_id
        if not _writable_container_id(session_id):
            _log_identity_skip("Session", session_id, "id (MERGE key)")
            return
        # #7951 R2-P2: mirror `_link_source`'s pre-delete gate. A `CONTAINS`
        # edge derived from a `PointAdded` that precedes a later
        # `SessionDeleted` was severed live by the delete's `DETACH DELETE`;
        # a re-capture's fresh Session must not inherit the old incarnation's
        # edge. Only active during `rebuild_all` pass 2.
        _replay_del = self._replay_session_deleted_seq
        if (_replay_del is not None
                and _replay_del.get(session_id, -1) > self._replay_seq):
            return
        self.g.query(
            "MERGE (s:Session {id:$sid}) SET s.is_episodic=true",
            params={"sid": session_id},
        )
        self.g.query(
            "MATCH (s:Session {id:$sid}), (t:Point {id:$tid}) "
            "MERGE (s)-[:CONTAINS]->(t)",
            params={"sid": session_id, "tid": point_id},
        )

    def _fold_session_deleted(self, ev: dict, *, remove_session: bool = True,
                              remove_source: bool = True) -> int:
        """#7951: the ``:Session`` node's hard-delete carrier.

        ``hosted_api._delete_session_sync`` removes the ``:Session`` with a raw
        ``DETACH DELETE``. The node is NOT a canonical entity label
        (``_CANONICAL_ENTITY_ID_PROPS`` has no ``Session``), so no
        ``EntityMutated`` record can delete it — that fold would fall back to
        the id-wide canonical delete and leave the Session standing while
        ``SessionRecorded`` re-materialised it on replay. Without a carrier the
        whole session deletion is invisible to ``derived = replay(journal)`` and
        the next rebuild RESURRECTS it (with its ``CONTAINS`` edges re-wired).

        The fold removes the ``:Source`` the session delete removes in the same
        step — its agentSession stub, ``url = session:{id}`` — because that
        node is re-materialised by ``rebuild_all``'s pass-2 ``_link_source``
        from the deleted Points' own payloads, so it must be re-asserted
        together with the container. Both nodes are keyed off the SAME
        re-creation anchor (a later ``SessionRecorded`` for the id), so one
        carrier cannot drift from the other.

        Idempotent: a 0-row delete is the record's END STATE (a retried delete,
        or a replay onto a graph the record already cleared), so it is NEVER a
        fold-miss and must not be refused. ``DETACH`` drops the ``CONTAINS``
        edges; the owned Points and Events themselves are removed by their own
        ``EntityMutated`` op=delete records, which the same delete site emits.

        ``remove_session`` / ``remove_source`` (#7951 P1-a) let the caller
        suppress ONE of the two removals. They exist for ``rebuild_all``'s
        DEFERRED re-apply: the Source has a SECOND journal re-creation path
        the container anchor cannot see — ``_link_source`` mints
        ``session:{id}`` from ANY journaled ``PointAdded`` carrying
        ``extractedFrom=session:{id}`` — so a deferred re-apply carried out
        after pass 2 must not delete a Source a LATER record re-materialised
        while still deleting a container no later record re-materialised.
        Both default ``True``: the inline folds (``apply`` / ``rebuild`` /
        ``rebuild_all`` pass 1b) are chronology-ordered, so a later record's
        own fold re-creates whatever the delete removed and no suppression is
        needed.

        Returns the number of Session nodes deleted (0 when ``remove_session``
        is False, whatever the Source removal did).
        """
        from tortoise.projection import _writable_id

        if not isinstance(ev, dict):
            return 0
        sid = ev.get("id")
        if not _writable_id(sid):
            return 0
        if remove_source:
            self._delete_typed_entity("Source", "url", f"session:{sid}", delete_missing=True)
        if not remove_session:
            return 0
        r = self.g.query(
            "MATCH (s:Session {id:$sid}) DETACH DELETE s RETURN count(s)",
            params={"sid": sid},
        )
        return int(r.result_set[0][0]) if r.result_set else 0

    def _upsert(self, p: dict, contains_session: str | None = None, *,
                inferred: object = None) -> None:
        """Upsert a Point: node properties via _upsert_point_props, then edges."""
        self._upsert_point_props(p, inferred=inferred)
        self._upsert_point_edges(p, contains_session=contains_session)

    def _point_status(self, pid: str):
        """The replayed ``status`` of a Point, or ``None`` when the node does
        not exist or carries no ``status``.

        #6239: the ONE reader for the promote gate. Every replay engine asks the
        same question — "was this Point ``draft``/status-less at the record's
        position?" — of its own graph state, so the gate cannot drift between
        them. A missing node and a status-less node are deliberately the SAME
        answer: the capture path promotes an unset status, and the #2256
        promote-only journal materializes the node from the snapshot itself, so
        both must read as "promote legal" (see ``promote_status_applies``).
        """
        row = self.g.query(
            "MATCH (n:Point {id:$id}) RETURN n.status",
            params={"id": pid}).result_set
        return row[0][0] if row else None

    def _delete(self, pid: str) -> None:
        self._delete_typed_entity("Point", "id", pid, delete_missing=True)

    def _retract(self, pid: str, now: str | None = None,
                 valid_to: str | None = None) -> int:
        """Mark a Point as retracted instead of hard-deleting (#689).

        Retracted points are hidden from normal reads (get_point, query,
        paginated_query all filter status='retracted') but remain queryable via
        raw Cypher. This preserves data integrity — retraction is reversible.

        Historical note: prior to #689, retraction hard-deleted points via
        DETACH DELETE. Points retracted before this change are irrecoverably
        lost (the content existed only in the projection, and the projection
        deleted it). Future retractions leave this tombstone.
        Returns the number of Points matched (#3585): a 0-row retract is a
        fold-miss the caller records as a non-folded event, since the
        mutation is otherwise lost on replay.

        ``now`` (#5048, recorded from #4666) is the record's own ``ts`` — the
        instant the producer minted and wrote to the node. The fold must
        REPLAY it, not read its own clock: ``updatedAt`` is RECORDED —
        docs/durability-posture.md declares that for ``:Source.updatedAt``
        ("minted once by the producer and carried on the record"), and this is
        the same field under the same rule, not a Point row the doc already
        carries. A rebuild that called ``_now_iso()`` here stamped the
        rebuild's wall-clock onto every retracted point and agreed with
        neither the live node nor the producer's record.

        ``now`` is gated by ``_usable_instant`` — the SAME gate the id below
        and the sibling folds' ``updated_at`` use. Without it a corrupt journal
        line (a dict/list/int ``ts``) rides a Cypher parameter and aborts
        ``rebuild_all`` AFTER the wipe, leaving the claim LIVE — the pre-fix
        code never read ``ts`` at all, so this hole only appears with the
        recorded instant. A record that states no USABLE instant writes NO
        column, rather than inventing one.

        RESIDUAL, measured and NOT fixed by the no-column choice: it does not
        make the two ``#330`` engines agree for a ts-less record.
        ``_apply_one`` keeps the value the ``PointAdded`` snapshot carried,
        while this arm leaves whatever pass-1a's ``_upsert_point_props`` just
        wrote — and that is the REPLAY's clock (``n.updatedAt=$now`` with
        ``now=_now_iso()``). Closing that needs pass-1a to stop re-clocking
        ``updatedAt``, which is the wider #5048 residual for EVERY
        never-retracted Point, not this arm's to invent.
        ``valid_to`` (#4282) is the WINDOW END the producer named, replayed
        verbatim as ``validTo`` — the same exact-stamp contract ``now`` follows
        above, and for the same reason: a rebuild that invented an end (or
        dropped the caller's) would disagree with the live node. Gated by
        ``_storable_bound`` — the BOUND's gate, NOT the instant predicate above:
        an end that names no instant (``""`` / ``"TBD"``) is a legal STORED
        END_UNKNOWN (#9202) the producer writes, so the falsy half of
        ``_usable_instant`` dropped it here and made live ≠ rebuild for
        ``update_knowledge(p, valid_until="")``. The driver half is kept, so a
        corrupt record states no end rather than aborting the replay.
        """
        stamp = ", n.updatedAt = $now" if _usable_instant(now) else ""
        params: dict = {"id": pid}
        if stamp:
            params["now"] = now
        window = ", n.validTo = $valid_to" if _storable_bound(valid_to) else ""
        if window:
            params["valid_to"] = valid_to
        r = self.g.query(
            f"MATCH (n:Point {{id:$id}}) SET n.status = 'retracted'{stamp}{window}, "
            f"{decay_clause('n')} RETURN count(n)",
            params=params,
        )
        return (r.result_set[0][0] if r.result_set else 0) or 0

    def _fold_point_restamp(self, ev: dict, *,
                            skip_updated_at: bool = False,
                            decay: bool = True,
                            stamp: bool = True,
                            edge: bool = True) -> int:
        """#3305: ONE home for the Point-lifecycle terminalizer fold body.

        Two replay engines must reach the same graph fold for a journaled
        Point terminalizer, and before this method the fold SELECTION lived in
        only one of them:

          * ``rebuild_all``'s pass-1b trailing sweep (``point_re_stamp_folds``)
            — the path ``tortoise rebuild`` uses, and ``recover_from_log``'s
            pre-wipe-sidecar route; and
          * ``apply()`` — the ONE-RECORD engine behind ``rebuild()``,
            ``recover_from_log()`` and the backup JSONL restore. It had NO
            branch for either type: the record fell through to the
            ``unrecognized event type`` warning, so an apply()-based replay
            re-materialized a superseded Point as ``status='live'`` (and an
            invalidated Point with no ``outdated`` flag) — a dead claim served
            as current, with the CORRECTS edge and the belief decay gone too.

        The SELECTION (survivor rule + supersede canonicalization + both
        belief anchors) is shared through ``plan_point_restamp_folds``; this
        method is the shared BODY it drives.

        ``stamp`` folds the status/flag/validity/CORRECTS half.
        ``PointSuperseded`` → ``_fold_point_superseded`` (status='superseded'
        + outdated + validTo/expiredAt + successor CORRECTS).
        ``PointInvalidated`` → ``_fold_point_invalidated`` (outdated +
        validTo/expiredAt + corrector CORRECTS; status deliberately stays
        live). The DIVERGENCE between the two is deliberate — see each fold.

        ``decay``: the terminalizers' BELIEF half (``_decay_point_belief``)
        folds at the event's OWN journal position (#2884 A3). ``apply()``
        replays chronologically, so it folds here (the default). The
        ``rebuild_all`` sweep passes ``decay=False``: pass-1b already applied
        the decay inline at the surviving event's seq, and re-applying it in
        the trailing sweep would clobber every later same-id belief writer.
        A record the plan rejects for the STAMP half can still decay (a bare
        same-id re-emit advances the recreate boundary but not the
        delete/recreate one), which is why the two halves are separate flags.

        ``skip_updated_at`` is the BOTH families' seq gate (see
        ``_fold_point_superseded`` / ``_fold_point_invalidated``): it suppresses
        only the ``updatedAt`` column when a later same-id inline writer exists,
        so a trailing sweep cannot clobber a newer revision's stamp. A
        chronological replay never needs it — a later same-id revision simply
        folds later.

        Returns the fold's matched-row count (the #2164/#2423 fold-miss
        signal). 0 for an inapplicable record: an empty id, an id the driver
        cannot take as a query parameter, a ``PointSuperseded`` with no
        ``new_id``, or a ``stamp=False`` call (the decay-only half). The id
        gate is ``_writable_id`` — the gate ``_decay_point_belief`` /
        ``_fold_confidence_changed`` already use — so a corrupt line degrades
        to a dropped fold instead of aborting a post-wipe recovery at
        parameter encode.
        """
        from tortoise.projection import _writable_id
        rid = ev.get("id")
        if not rid or not _writable_id(rid):
            return 0
        t = ev.get("type")
        if t == "PointSuperseded" and not ev.get("new_id"):
            # The fold's OWN applicability guard (``_fold_point_superseded``
            # returns 0 without ``new_id``) — and the belief decay must not
            # fire for an event the fold ignores: live never decayed for one.
            # Checked BEFORE the decay so the one-record default (``decay=True``)
            # cannot clobber the target's belief for an ignored event; the
            # plan already yields ``(decay=False, stamp=False)`` for it.
            return 0
        matched = 0
        if stamp:
            if t == "PointSuperseded":
                matched = self._fold_point_superseded(
                    ev, skip_updated_at=skip_updated_at, edge=edge)
            elif t == "PointInvalidated":
                matched = self._fold_point_invalidated(
                    ev, skip_updated_at=skip_updated_at, edge=edge)
            else:
                # Unreachable while ``_POINT_RESTAMP_EVENT_TYPES`` and these
                # arms agree (pinned by tests). Warn rather than no-op: a
                # vocabulary member with no arm must be audible, not a fresh
                # silent drop.
                logger.warning(
                    "_fold_point_restamp: no fold arm for %r — skipped", t)
                return 0
        if decay:
            if t == "PointSuperseded":
                self._save_supersession_belief(rid)
            self._decay_point_belief(rid)
        return matched

    def apply_journal_point_restamp(
            self, ev: dict, seq: int,
            plan: dict[int, tuple[bool, bool]], *,
            hard_deleted: dict) -> tuple[int, str, str] | None:
        """#3305: apply the shared whole-journal plan to ONE terminalizer.

        The apply()-based whole-journal engines (``rebuild(EventLog)``,
        ``consistency.recover_from_log``, ``backup.restore``) replay a journal
        record at a time, so they cannot call ``apply()``'s inline branch for
        these two types — that branch folds EVERY terminalizer, which is not
        ``rebuild_all``'s selection (see ``plan_point_restamp_folds``). They
        call this instead, with the record's journal ``seq`` and the plan, so
        both engines obey one selection.

        ``plan`` is keyed by the SAME ``enumerate`` seq the caller passes. The
        plan NEVER omits a terminalizer seq: an id it cannot write maps to
        ``(False, False)`` (both halves skipped, and the plan already logged the
        warning). A seq ABSENT from the plan therefore means the record is not a
        planned terminalizer at all — a non-terminalizer type, or an ``events``
        list the plan was not built from — and both halves are skipped here.
        The belief half folds here, at the record's own
        position — chronological, so it cannot clobber a later writer.

        A fold that matches NO Point is now RECORDED as a ``NonFoldedEvent``
        carrying the SHARED classifier's shape (``classify_terminalizer_miss``),
        so a WHOLE-JOURNAL caller running inside a ``collect_non_folded()``
        boundary (``rebuild``, ``recover_from_log``, ``backup.restore``) fails
        closed — ``NonFoldedEventsError`` — on exactly the journal
        ``rebuild_all`` refuses. R8 makes the fail-closed set ONE set, and #7719
        closed the gap where this arm was merely loud (#3299). The
        ``logger.warning`` is KEPT: a caller reached OUTSIDE that boundary —
        ``apply()``'s one-record live path, or a bare/test call — has no run to
        fail and still needs the audible line. Before #7719 the whole-journal
        apply() arm was quieter than both, so a ``rebuild(EventLog)`` replay of
        a terminalizer whose target was never created said nothing while
        ``rebuild_all`` refused.

        The record is NORMALIZED here (``self._norm``) because the fold body
        reads the flat ``id``/``new_id``, and ``_norm`` tolerates a nested
        payload (``{"type": ..., "point": {...}}``) — the plan normalizes when
        it decides and ``rebuild_all`` normalizes before folding, so an
        unnormalized call here would make the engines disagree on a
        supported-by-``_norm`` record (#325/#3722's raw-vs-normalized class).

        Returns the ``(seq, old_id, successor_id)`` CORRECTS endpoints when a
        STAMP was applied and the record names a NON-EMPTY writable successor
        for ITS OWN type — ``PointSuperseded``'s ``new_id`` /
        ``PointInvalidated``'s ``corrected_by``, each read ALONE, matching the
        fold dispatch and ``rebuild_all``'s sweep — else ``None``. So every
        returned element is a writable ``str`` and the callers'
        ``list[tuple[int, str, str]]`` buffers are accurate.
        The caller BUFFERS the triple and re-applies it after every creation —
        this pass is chronological, so the inline MERGE no-ops when the
        successor is created LATER in the journal, and only the trailing
        ``fold_deferred_corrects_edges`` sweep can resolve it (the same
        forward-reference treatment ``EntityLinked`` gets; ``rebuild_all``'s
        sweep already runs after its pass-1a hoist, which is why the two
        engines disagreed). The ``seq`` rides along because the sweep needs it
        for the hard-delete staleness rule.

        ``hard_deleted`` is the anchor-gated ``hard_deleted_pairs`` map, and it
        is keyword-only and REQUIRED: it is the only way this consumer can tell
        a genuine terminalizer miss from the named
        ``supersede-target-deleted`` exemption, and a defaulted value would
        re-open the fail-OPEN it closes.
        """
        if hard_deleted is None:
            raise TypeError(
                "apply_journal_point_restamp requires hard_deleted=...")
        ev = self._norm(ev)
        apply_decay, apply_stamp = plan.get(seq, (False, False))
        if not apply_decay and not apply_stamp:
            # Ineligible (a non-non-empty-writable id): the plan already warned.
            return None
        matched = self._fold_point_restamp(
            ev, decay=apply_decay, stamp=apply_stamp)
        rid = ev.get("id")
        if apply_stamp and matched == 0:
            # #7719: the fold could not resolve the target. The SHAPE is the
            # SHARED classifier's — the same value `rebuild_all`'s deferred
            # sweep and `check_consistency`'s reference fold record for this
            # journal — and it is now RECORDED, so a whole-journal run through
            # this consumer fails closed (R8) instead of passing on a merely
            # loud warning. KEEP the warning: the #3299 contract is that a
            # dropped fold must be AUDIBLE, and a caller reached outside a
            # `collect_non_folded` boundary (a bare or test call) still needs
            # the log line — the record fails the RUN, the warning names it.
            # `target_deleted` reads the anchor-gated map; `has_successor`
            # (`new_id`, NEVER `corrected_by`) is REQUIRED at this
            # PointSuperseded site — the classifier's False default would
            # mislabel a target-miss as the EXEMPT
            # `point-superseded-no-new-id`.
            # Function-local on purpose: `projection/__init__` imports this
            # module, so a module-top import of `_hard_deleted_any` would cycle.
            from tortoise.projection import _hard_deleted_any
            record_non_folded(
                classify_terminalizer_miss(
                    ev.get("type"),
                    has_successor=bool(ev.get("new_id")),
                    target_deleted=_hard_deleted_any(
                        hard_deleted, "Point", rid)),
                event_id=ev.get("event_id"), event_type=ev.get("type"),
                seq=seq, id=rid if isinstance(rid, str) else None,
                candidates=(ev.get("new_id"), ev.get("corrected_by")),
                detail="terminalizer fold matched no Point",
            )
            logger.warning(
                "apply_journal_point_restamp: %s fold matched no Point "
                "(event_id=%s id=%r new_id=%r) — the target was never "
                "created, or the record carries no successor",
                ev.get("type"), ev.get("event_id"), ev.get("id"),
                ev.get("new_id"))
        if not apply_stamp:
            return None
        from tortoise.projection import _writable_id
        # Scope the successor field to the NORMALIZED type, exactly as the fold
        # dispatch and ``rebuild_all``'s sweep do: ``_fold_point_superseded``
        # reads ``new_id`` ONLY and ``_fold_point_invalidated`` reads
        # ``corrected_by`` ONLY, so taking ``new_id or corrected_by`` would let
        # a record mint an edge its own fold arm never creates — a phantom
        # CORRECTS on the apply() engines that ``rebuild_all`` does not
        # produce (e.g. a ``PointSuperseded`` carrying only ``corrected_by``).
        successor = (ev.get("corrected_by")
                     if ev.get("type") == "PointInvalidated"
                     else ev.get("new_id"))
        # Gate the BUFFERED triple to non-empty writable strs so the declared
        # ``tuple[int, str, str]`` is the value actually handed back: the
        # successor is read raw from the record, and a truthy non-str / NUL /
        # lone-surrogate one would otherwise ride into the callers' buffers
        # typed as ``str``. Nothing is lost by skipping it — the inline fold
        # already refused the edge through ``_merge_corrects_edge`` with a
        # warning, and the sweep would refuse it again.
        if (not rid or not successor or not _writable_id(rid)
                or not _writable_id(successor)):
            return None
        return (seq, rid, successor)

    def _merge_corrects_edge(self, old_id: str, new_id: str) -> int:
        """#3305: the ONE home for a terminalizer fold's CORRECTS edge MERGE.

        Both lifecycle folds (``_fold_point_superseded``,
        ``_fold_point_invalidated``) and the deferred re-apply
        (``fold_deferred_corrects_edges``) merge the SAME edge, so the query
        lives here rather than in three copies.

        Best-effort by construction: the MERGE only binds when BOTH endpoints
        exist, so a missing successor no-ops the edge without failing the fold
        (the fold's status/validity stamp needs only the target). Returns 1
        when the edge was merged, 0 when an endpoint was absent.

        An endpoint that is empty or that ``_writable_id`` rejects (NUL / lone
        surrogate) is REFUSED here, with a warning, before it reaches the
        query: the plan's gate covers the terminalizer's target, not this
        successor, so a corrupt successor would otherwise reach parameter
        encode and raise — aborting a post-wipe replay at the trailing sweep
        (the same class the target gate exists to prevent). Returns 0 for it;
        nothing is merged.

        The edge names the SUCCESSOR, which a chronological replay may not
        have materialized yet — the caller is responsible for the trailing
        re-apply in that case (see ``fold_deferred_corrects_edges``).
        """
        from tortoise.projection import _writable_id
        if (not old_id or not new_id or not _writable_id(old_id)
                or not _writable_id(new_id)):
            logger.warning(
                "_merge_corrects_edge: refusing an unwritable endpoint "
                "(old_id=%r new_id=%r) — CORRECTS edge not merged",
                old_id, new_id)
            return 0
        # ``RETURN a.id`` is load-bearing: without it FalkorDB yields an empty
        # ``result_set`` even when the MERGE CREATES the edge, so the merged-1
        # contract below would always report 0 (a swallowed signal for any
        # caller that reports a dropped edge).
        # #17493: a revival can legitimately reverse a recorded supersede
        # direction; drop the opposite edge so replay never forms a CORRECTS
        # cycle beside the new chronological edge.
        self.g.query(
            "MATCH (a:Point {id:$old_id})-[r:CORRECTS]->(b:Point {id:$new_id}) "
            "DELETE r",
            params={"new_id": new_id, "old_id": old_id},
        )
        result = self.g.query(
            "MATCH (a:Point {id:$new_id}), (b:Point {id:$old_id}) "
            "MERGE (a)-[:CORRECTS]->(b) RETURN a.id LIMIT 1",
            params={"new_id": new_id, "old_id": old_id},
        )
        return 1 if result.result_set else 0

    def fold_deferred_corrects_edges(self, edges, hard_delete_seqs=None) -> int:
        """#3305: re-apply a replayed terminalizer's CORRECTS edge AFTER every
        creation has applied.

        The SIBLING arm of the target-existence gate. ``plan_point_restamp_folds``
        gates each fold on the id it TERMINALIZES, but the fold's CORRECTS edge
        names the SUCCESSOR (``PointSuperseded.new_id`` /
        ``PointInvalidated.corrected_by``) — a second endpoint the record may
        name before it exists. On a chronological replay of
        ``[PointAdded a, PointSuperseded a→s2, PointAdded s2]`` the inline
        MERGE finds no ``s2`` and no-ops, so the apply()-based engines lost the
        edge while ``rebuild_all``'s trailing sweep (which runs after pass-1a
        hoists every creation) created it — the mirror of #3305's own symptom.
        The edge MERGE is idempotent and order-free, so the fix is the SAME
        forward-reference treatment ``fold_deferred_entity_links`` gives
        ``EntityLinked``: buffer the endpoints during the pass and re-apply
        them here. Deferring the flags instead would drag the invalidate
        family's ``updatedAt`` seq-gate along and risk a NEW divergence.

        ``edges`` is a sequence of ``(journal_seq, old_id, new_id)`` triples.

        ``hard_delete_seqs`` (``projection.journal_hard_delete_seqs``) is the
        SAME staleness rule ``fold_deferred_entity_links`` applies, and it is
        REQUIRED for parity rather than a nicety: a sweep that ran purely on
        node existence would re-merge an edge onto a successor that was
        hard-deleted (``EntityMutated op=delete`` / ``PointsMerged``) AFTER the
        terminalizer and later re-created under the same id — an edge live does
        not have, and one ``rebuild_all`` does not produce. Ids are reused
        routinely, so without the rule the deferred sweep RESURRECTS a deleted
        edge and puts the engines back into disagreement. An edge is skipped
        when EITHER endpoint was hard-deleted after this record's seq.

        Returns the number of edges actually merged.
        """
        from tortoise.projection import _hard_delete_suppresses

        hard_delete_seqs = hard_delete_seqs or {}
        applied = 0
        for seq, old_id, new_id in edges:
            if not old_id or not new_id:
                continue
            if (_hard_delete_suppresses(
                    hard_delete_seqs, old_id, "Point", seq)
                    or _hard_delete_suppresses(
                        hard_delete_seqs, new_id, "Point", seq)):
                # Stale: the endpoint was hard-deleted after this terminalizer
                # and its re-creation does not bring the edge back (live parity).
                continue
            applied += self._merge_corrects_edge(old_id, new_id)
        return applied

    def _fold_point_superseded(self, ev: dict,
                               skip_updated_at: bool = False,
                               edge: bool = True) -> int:
        """#2423: fold a PointSuperseded event into Point.status/validity +
        CORRECTS edge.

        Projection-owned cache of the event stream (same §11 role as the
        Object-side ``_fold_object_superseded``): a superseded Point is
        re-stamped status='superseded' + outdated=true + validTo/expiredAt
        (the E6 bi-temporal window END, replayed verbatim from the journaled
        payload — a JSONL wipe+rebuild must reproduce the ORIGINAL stamps,
        not rebuild time), and the CORRECTS edge (successor → superseded old)
        is re-merged.

        Idempotent (a replayed/duplicate event re-applies the same SET/MERGE);
        a chain A→B→C leaves A superseded-by-B and B superseded-by-C (each
        event folds its own target — live semantics, mirror Object).

        #2884 A3: the BELIEF-decay half of the live ``supersede_point`` SET is
        NOT here — it folds INLINE in pass-1b via ``_decay_point_belief`` (at
        the surviving event's own journal seq; see that method's docstring and
        the ``supersede_decay_seq`` pre-pass). This fold owns the status flag,
        the validity stamps and the CORRECTS edge only. Keeping ``decay_clause``
        here was the write≠read defect: this fold runs in the TRAILING sweep,
        after the whole pass-1b loop, so it clobbered every later inline belief
        writer (replay ended at 0.5 while live ended at the later writer's
        value). Mirrors ``_fold_point_invalidated``, whose decay also moved
        inline.

        Returns the MATCHED-ROW count (#2164 Task 2 additive fold-miss
        signal): 1 = the target Point was found and folded, 0 = no Point
        matched (missing Point / stale id) or the event lacks id+new_id. The
        SET…RETURN form yields a row only when the MATCH bound a node, so a
        fold-miss is distinguishable from a successful fold without a separate
        existence pre-query. The CORRECTS MERGE is best-effort (a missing
        successor no-ops the edge arm without failing the fold).
        """
        oid = ev.get("id")
        new_id = ev.get("new_id")
        if not oid or not new_id:
            return 0
        # The journaled payload carries the ORIGINAL supersede-time stamps
        # (valid_to = the successor's validFrom — contiguous window END;
        # expired_at = transaction-time expiry). Replay them verbatim — the
        # #2164-P4 drift class (rebuild-time vs original-time) applies here
        # too. updatedAt mirrors the live stamp block (supersede-time now,
        # journaled on the line via the ts fallback).
        valid_to = ev.get("valid_to")
        # #2350 (E-prec): the journaled per-end precision rides the SAME record.
        # ``None`` when the record predates the field — writing it clears the
        # property, which is the legacy node's own state, so a pre-#2350
        # journal replays byte-identically.
        valid_to_precision = ev.get("valid_to_precision")
        expired_at = _journal_instant(ev, "expired_at")
        updated_at = _journal_instant(ev)
        # ``skip_updated_at`` is the SAME seq-gate ``_fold_point_invalidated``
        # applies. Without it the trailing sweep is the id's LAST writer and
        # writes the journaled supersede ts, while the chronological apply()
        # arm leaves the LATER PointRevised's replay-now stamp (measured) — the
        # engines would disagree. status/outdated/validTo/expiredAt/CORRECTS
        # always fold; the gate suppresses ONLY the updatedAt column. (Live
        # ``update_point`` on a plain Point does not itself advance updatedAt;
        # the replay-now value is the separate, pre-existing replay-vs-live
        # class, not claimed here.) ``edge=False`` suppresses the CORRECTS arm
        # for a successor the journal hard-deleted after this record (see
        # ``fold_deferred_corrects_edges`` / the pass-1b sweep).
        if skip_updated_at:
            set_clause = ("SET n.status='superseded', n.outdated=true, "
                          "n.validTo=$vt, n.validToPrecision=$vtp, "
                          "n.expiredAt=$ea ")
            params = {"id": oid, "vt": valid_to, "vtp": valid_to_precision,
                      "ea": expired_at}
        else:
            set_clause = ("SET n.status='superseded', n.outdated=true, "
                          "n.validTo=$vt, n.validToPrecision=$vtp, "
                          "n.expiredAt=$ea, n.updatedAt=$ua ")
            params = {"id": oid, "vt": valid_to, "vtp": valid_to_precision,
                      "ea": expired_at,
                      "ua": updated_at}
        result = self.g.query(
            "MATCH (n:Point {id:$id}) " + set_clause + "RETURN n.id LIMIT 1",
            params=params,
        )
        if result.result_set and edge:
            self._merge_corrects_edge(oid, new_id)
        return len(result.result_set)

    def _save_supersession_belief(self, oid) -> int:
        """Preserve the pre-decay belief triple before terminalizing a point.

        Revival restores this saved state so a claim terminalized at different
        arrival orders converges with a never-superseded claim (#17493).
        """
        from tortoise.projection import _writable_id
        if not _writable_id(oid):
            return 0
        result = self.g.query(
            "MATCH (n:Point {id:$id}) "
            "SET n.supersessionPriorConfidence = n.confidence, "
            "    n.supersessionPriorAlpha = n.posterior_alpha, "
            "    n.supersessionPriorBeta = n.posterior_beta "
            "RETURN n.id LIMIT 1",
            params={"id": oid},
        )
        return len(result.result_set)

    def _decay_point_belief(self, oid) -> int:
        """#2884 A3: the BELIEF half of a PointInvalidated fold, applied INLINE.

        ``invalidate_point`` decays the claim to vacuity in the SAME live SET
        that raises the outdated flag (``decay_clause`` — crash-atomic). The
        replay fold must reproduce that decay at the EVENT'S OWN journal
        position, NOT in the trailing sweep: the sweep runs after the whole
        pass-1b loop, so applying a journaled decay there clobbers every
        LATER inline belief writer for the id — replay ended at
        ``confidence=0.5`` while live ended at the later writer's value
        (write != read). Inline application lets chronological order decide,
        exactly as it does live; the deferred ``_fold_point_invalidated``
        keeps only the outdated/stamp/CORRECTS half, which no belief writer
        touches.

        Returns the MATCHED-ROW count (0 = the id was never re-created, so
        live's decay hit no node either). The invalidate fold's own 0-row
        warning still fires from the sweep, so a miss is audible exactly once.
        """
        from tortoise.projection import _writable_id
        if not _writable_id(oid):
            return 0
        result = self.g.query(
            f"MATCH (n:Point {{id:$id}}) SET {decay_clause('n')} "
            "RETURN n.id LIMIT 1",
            params={"id": oid},
        )
        return len(result.result_set)

    def _fold_point_invalidated(self, ev: dict, skip_updated_at: bool = False,
                                edge: bool = True) -> int:
        """#2488: fold a PointInvalidated event into the outdated flag +
        validity stamps + CORRECTS edge (NO status write).

        Rebuild-time mirror of ``_fold_point_superseded`` (the sweep replays
        both families over the journal); the DIVERGENCE is deliberate — do
        NOT blind-copy the superseded fold:
          - superseded: status='superseded' (terminal) + successor ``new_id``
          - invalidated: outdated=true flag ONLY (status stays live — the
            point remains a normal live node, just excluded from EP/reads via
            the outdated flag), ``corrected_by`` is the corrector (not a
            status successor), and neither status nor validFrom is written.
        Live ``invalidate_point`` (sdk.py) writes exactly this SET + CORRECTS
        MERGE, so replaying the journaled stamps verbatim reproduces the live
        node (same #2164-P4 drift class as supersede: stamps come from the
        journaled payload ts — the ORIGINAL invalidate time — never rebuild
        time).

        #2884 A3: the BELIEF-decay half of the live SET is NOT here — it folds
        INLINE in pass-1b via ``_decay_point_belief`` (see its docstring for
        why the sweep would clobber a later belief writer). This fold owns the
        outdated flag, the validity stamps and the CORRECTS edge only.

        updatedAt is seq-gated, NOT clock-conditional: pass-1a's
        ``_upsert_point_props`` stamps every replayed node with rebuild-time
        updatedAt BEFORE the trailing sweep runs, and rebuild-now always
        postdates the journaled invalidate ts — a ``$ts >= n.updatedAt`` CASE
        could never fire (the ELSE arm would win every time, pinning rebuilt
        updatedAt to rebuild-now). The sweep fold is the LAST writer on the
        id, so it writes the journaled ts UNCONDITIONALLY (exact live parity,
        the superseded fold's precedent) UNLESS ``skip_updated_at=True`` — a
        LATER same-id PointRevised/PointPromoted (inline event, pass-1b) is a
        legitimate newer writer whose rebuild-now stamp must not be clobbered
        by the older invalidate ts. outdated/validTo/expiredAt/CORRECTS fold
        ALWAYS — the gate suppresses ONLY the updatedAt column.

        Idempotent (replayed/duplicate events re-apply the same SET/MERGE).
        Returns the MATCHED-ROW count (the #2164/#2423 additive fold-miss
        signal): 1 = the target Point was found and folded, 0 = no Point
        matched (missing Point / stale id). A missing/deleted ``corrected_by``
        endpoint no-ops ONLY the CORRECTS MERGE arm (best-effort, like the
        superseded fold's missing successor) without failing the fold or
        warning — parity with #2423. A raw producer omitting ``corrected_by``
        entirely still gets the outdated flag + stamps (needs only oid); only
        the edge arm is gated (code-review P2-2).
        """
        oid = ev.get("id")
        if not oid:
            return 0
        corrected_by = ev.get("corrected_by")
        # Journaled payload stamps (invalidate-time ts = the live SET clock,
        # replayed verbatim). validTo/expiredAt fall back like supersede;
        # updatedAt reads the ts key (the emit passes ts=now).
        valid_to = ev.get("valid_to")
        # #2350 (E-prec): the journaled per-end precision, replayed verbatim
        # (None on a pre-#2350 record — clearing a property the legacy node
        # never had, so the replay stays exact).
        valid_to_precision = ev.get("valid_to_precision")
        expired_at = _journal_instant(ev, "expired_at")
        updated_at = _journal_instant(ev)
        if skip_updated_at:
            # A later same-id PointRevised/PointPromoted already stamped
            # updatedAt (inline, pass-1b) — omit the column so this fold
            # cannot clobber the newer stamp with the older invalidate ts.
            set_clause = ("SET n.outdated=true, n.validTo=$vt, "
                          "n.validToPrecision=$vtp, n.expiredAt=$ea ")
            params = {"id": oid, "vt": valid_to, "vtp": valid_to_precision,
                      "ea": expired_at}
        else:
            # Unconditional updatedAt write: this sweep fold is the id's last
            # journal writer → exact live parity (supersede's precedent).
            set_clause = ("SET n.outdated=true, n.validTo=$vt, "
                          "n.validToPrecision=$vtp, "
                          "n.expiredAt=$ea, n.updatedAt=$ua ")
            params = {"id": oid, "vt": valid_to, "vtp": valid_to_precision,
                      "ea": expired_at,
                      "ua": updated_at}
        result = self.g.query(
            "MATCH (n:Point {id:$id}) " + set_clause + "RETURN n.id LIMIT 1",
            params=params,
        )
        if result.result_set and corrected_by and edge:
            # Best-effort edge arm: a missing/deleted corrected_by point
            # (never re-created, hard-deleted) silently no-ops the MERGE.
            # A RAW producer omitting corrected_by entirely still gets the
            # outdated flag + stamps (the #2488 fix needs only oid) — only
            # the CORRECTS arm is gated on it (P2-2, code-review). A
            # corrected_by created LATER in the journal is re-applied by the
            # trailing ``fold_deferred_corrects_edges`` sweep (#3305).
            self._merge_corrects_edge(oid, corrected_by)
        return len(result.result_set)

    def _fold_confidence_changed(self, ev: dict) -> int:
        """#2884 D3: fold a journaled EP/dream belief-state write-back.

        ``ConfidenceChanged`` is the durability record for the four properties
        the EP/dream write-backs mutate directly (``confidence``,
        ``posterior_alpha``, ``posterior_beta``, ``lastDreamedAt``). Before
        this fold it was listed in ``_NO_PROJECTION_FOLD`` as an "audit-only,
        no graph effect" no-op, so a JSONL wipe+rebuild silently discarded
        every posterior and reset the dream schedule.

        PRESENCE-CONDITIONAL: only the keys the record actually carries are
        applied. An EP flush journals ``confidence`` + both posteriors; a
        dream stamp journals ``confidence`` (+ ``lastDreamedAt`` when the run
        converged); the run-evidence pre-write journals the posteriors AS
        JSON null (the clear). A key absent from the record is never written —
        so a dream record cannot clobber the posteriors the flush recorded,
        and a record cannot invent a value its writer never set. A key present
        with null writes null (removes the property), mirroring the live SET.

        Returns the MATCHED-ROW count (the #2164/#2423 additive fold-miss
        signal): 0 = no such node matched (hard-deleted / never re-created) or
        the record carries no foldable value; 1 = the target epistemic node
        (:Point, :Subject, :Object or :Event — #7853) was found and folded on
        its single label; >1 when one id is carried by a node under several
        epistemic labels (each label's query returns at most one row), which is
        the live writers' multi-label sweep. Idempotent — a replayed/duplicate
        event re-applies the same SET.

        #7853: the target is NOT always a Point. The EP write-back journals a
        ``ConfidenceChanged`` for every node it writes, and the widening makes
        that any of the four epistemic labels — so a ``:Point``-only MATCH left
        a non-Point belief write permanently unreplayable (``rebuild`` /
        ``recover_from_log`` refused the journal with ``point-belief-miss``).
        The id is index-anchored by keeping ONE label per query and sweeping
        the four labels (``epistemic_label_queries``) — the same shape
        ``tortoise/ep.py`` uses for its id-anchored reads, and the rule stated
        at ``tortoise/live.py``: a label predicate over a bare ``MATCH (n)``
        has no per-(label, property) index anchor, so it full-scans EVERY
        ``ConfidenceChanged`` fold (and regresses the common ``:Point`` case
        that ``origin/main`` served from the ``Point(id)`` index).
        """
        oid = ev.get("id")
        # #2884 review P1: the SAME id gate the sibling folds use. A bare
        # ``isinstance(oid, str)`` admits a NUL / lone-surrogate id that
        # ``_writable_id`` rejects; such an id reaches ``params={"id": oid}``
        # and the driver raises at encode — during pass-1b recovery, AFTER
        # the graph was wiped. Lazy import mirrors the sibling folds
        # (``_fold_entity_linked_reason`` / ``_apply_annotator``) and avoids
        # the module cycle (``tortoise.projection`` imports this module).
        from tortoise.projection import _writable_id
        if not _writable_id(oid):
            return 0
        set_parts: list[str] = []
        params: dict = {"id": oid}
        for key in BELIEF_PROPS:
            if key not in ev:
                continue
            value = ev[key]
            # ONE value gate shared with the pure fold (``_apply_one``) so
            # the two dispatchers cannot disagree on a corrupt line (#330
            # parity). A non-finite / bool / string "posterior" persists
            # verbatim through the param parse and brick the next EP run's
            # ``float(...)`` read — drop it. ``None`` is valid: the clear.
            if not _belief_prop_value_ok(key, value):
                continue
            set_parts.append(f"n.{key} = ${key}")
            params[key] = value
        # #2884 A5: the boolean flag carried by the same record
        # (`assess_source`'s `outdated=true`). Its OWN strict gate — the
        # numeric gate would admit `1`/`0` for an int and re-derive a flag
        # type no live writer produces.
        for key in BELIEF_BOOL_PROPS:
            if key not in ev:
                continue
            value = ev[key]
            if not _belief_bool_value_ok(value):
                continue
            set_parts.append(f"n.{key} = ${key}")
            params[key] = value
        if not set_parts:
            return 0
        # #7853 P2 divergence: the LIVE writers (``TortoiseEP._write_node`` /
        # ``_flush_cache``, ``TortoiseSDK.compute_confidence``,
        # ``Dreamer._ep_run_batch``) all sweep ALL FOUR labels and never stop
        # at the first match, so TWO SEPARATE NODES sharing one ``id`` — a
        # ``:Point`` and a distinct ``:Object``, the shape the regression test
        # builds — are both written. The replay fold used to ``break`` after the
        # first non-empty result, so replay updated only the first label and
        # silently disagreed with live on exactly that pair. (A SINGLE node
        # carrying both labels is matched by each label's ``MATCH`` and written
        # identically either way, so it is not the shape that diverges.) The SET
        # is idempotent, so sweep them all and ACCUMULATE the count (never
        # overwrite with a later empty label's 0, which would manufacture a
        # false ``point-belief-miss``).
        matched = 0
        for _q in epistemic_label_queries(
                "MATCH (n:{label} {id:$id}) SET " + ", ".join(set_parts) +
                " RETURN n.id LIMIT 1"):
            r = self.g.query(_q, params=params)
            if r.result_set:
                matched += len(r.result_set)
        return matched

    def _fold_edge_message_changed(self, ev: dict) -> int:
        """#5380: fold a journaled EP edge-message write-back or invalidation.

        The EDGE half of ``_fold_confidence_changed``. Before this, the four
        edge-resident message slots (``msg_alpha``/``msg_beta``,
        ``back_msg_alpha``/``back_msg_beta``) were written by every EP run and
        journaled NOWHERE — so a JSONL wipe+rebuild discarded the entire
        edge-level belief state while the #2884 node half was restored, leaving
        a graph that was only half restored and a next EP run warm-starting
        from a different state than the graph it replaced.

        ``op`` discriminates the two legs (the ``EntityMutated`` precedent):

        * ``set`` — ONE edge's committed slot pair. ``src``/``tgt``/``rel``
          identify the edge (an edge has no node id of its own; the flat
          composite is the ``DirectEdgeCreated`` convention). Presence-
          conditional, like the node fold: only the keys the record carries
          are written, and ``None`` is the journaled CLEAR.

        * ``clear`` — the committed effect of one live
          ``invalidate_messages`` / ``invalidate_factor_messages`` call, as a
          BULK record. ``scope`` names the live query replayed here verbatim
          (``all`` / ``touching`` / ``operator-neighbourhood``), so a replay
          re-derives the same edge set from the graph the journal just built
          rather than from an enumerated id list the record would have to
          carry. Without this leg the ``set`` leg would RESURRECT seeds the
          live graph dropped on a prior/topology change (#1242's stale-seed
          class), i.e. the fix would trade a loss for a divergence.

        Returns the matched-edge count for ``set`` (0 = no such edge) and the
        dropped-edge count for ``clear``. A ``set`` miss is NOT a refusal: the
        edge was hard-deleted live (the ``set`` fold runs after every
        edge-creating pass), or — for the one-record ``apply()`` engine, which
        has no pass-2b and still does not fold ``DirectEdgeCreated`` — the
        plain direct edge was never re-created at all. Since #8499
        ``rebuild_all`` DOES replay ``DirectEdgeCreated``, so on that leg a
        miss is no longer explained by a missing creation path.

        #5380 R8: a miss is still a non-folded event and is RECORDED, never
        silently dropped. The ``set`` miss is recorded by its two callers
        (they own ``seq``); a ``clear`` the fold cannot map to a live query is
        recorded here, at the fall-through. Both shapes are EXEMPT
        (``edge-message-miss`` / ``edge-message-unreplayed``) with their
        degraded guarantees written down in ``nonfolded.EXEMPT_SHAPES``.
        """
        from tortoise.projection import _writable_id
        op = ev.get("op")
        if op == "set":
            src, tgt, rel = ev.get("src"), ev.get("tgt"), ev.get("rel")
            # The relation type is INTERPOLATED into the query (Cypher cannot
            # parameterize a relationship type), so it is gated to the closed
            # set the live writers use — a hand-edited record must not inject.
            if rel not in ("IMPL", "NAND"):
                return 0
            if not (_writable_id(src) and _writable_id(tgt)):
                return 0
            set_parts: list[str] = []
            params: dict = {"src": src, "tgt": tgt}
            for key in EDGE_MESSAGE_PROPS:
                if key not in ev:
                    continue
                value = ev[key]
                if not _edge_message_value_ok(value):
                    continue
                set_parts.append(f"r.{key} = ${key}")
                params[key] = value
            if not set_parts:
                return 0
            # Source label SWEEP, target widened — the same index-preserving
            # shape ``ep._write_back_message`` and ``_flush_cache`` use
            # (#7853/#7902): the source keeps its ``(label, id)`` anchor and
            # the target position takes the disjunction, so a non-Point edge
            # endpoint still folds.
            matched = 0
            for _q in epistemic_label_queries(
                    "MATCH (o:{label} {id:$src})-[r:" + rel + "]->(c) "
                    f"WHERE {epistemic_disjunction('c')} AND c.id = $tgt "
                    "SET " + ", ".join(set_parts) + " RETURN c.id"):
                r = self.g.query(_q, params=params)
                if r.result_set:
                    matched += len(r.result_set)
            return matched

        if op == "clear":
            scope = ev.get("scope")
            if scope == "all":
                rows = self.g.query(
                    "MATCH ()-[r:IMPL|NAND]->() "
                    "REMOVE r.msg_alpha, r.msg_beta, "
                    "       r.back_msg_alpha, r.back_msg_beta "
                    "RETURN count(r)").result_set
                return int(rows[0][0]) if rows else 0
            # #5380 (R8): an unrecognised ``scope``, or a known scope with no
            # usable ``point_ids``, falls through every arm below and would
            # otherwise return 0 INDISTINGUISHABLY from a legitimate empty
            # drop — a silent no-op that resurrects the seeds the live graph
            # dropped (#1242/#330). Recorded (and exempt) rather than refused:
            # a future producer's fourth scope must not make a recovery run
            # un-runnable. The `set` arm's callers record their own miss.
            if scope not in ("touching", "operator-neighbourhood"):
                record_non_folded(
                    SHAPE_EDGE_MESSAGE_UNREPLAYED,
                    event_id=ev.get("event_id"),
                    event_type="EdgeMessageChanged",
                    op=op, detail=f"unrecognised clear scope {scope!r}",
                )
                logger.warning(
                    "EdgeMessageChanged: unrecognised clear scope %r — the "
                    "invalidation was NOT replayed (#5380)", scope)
                return 0
            point_ids = ev.get("point_ids")
            ids = ([p for p in point_ids if _writable_id(p)]
                   if isinstance(point_ids, list) else [])
            if not ids:
                record_non_folded(
                    SHAPE_EDGE_MESSAGE_UNREPLAYED,
                    event_id=ev.get("event_id"),
                    event_type="EdgeMessageChanged",
                    op=op,
                    detail=(f"clear scope {scope!r} carries no usable "
                            "point_ids"),
                )
                logger.warning(
                    "EdgeMessageChanged: clear scope %r carries no usable "
                    "point_ids — the invalidation was NOT replayed (#5380)",
                    scope)
                return 0
            if scope == "touching":
                rows = self.g.query(
                    "MATCH (p)-[r:IMPL|NAND]-() "
                    f"WHERE {epistemic_disjunction('p')} AND p.id IN $ids "
                    "REMOVE r.msg_alpha, r.msg_beta, "
                    "       r.back_msg_alpha, r.back_msg_beta "
                    "RETURN count(DISTINCT r)",
                    params={"ids": ids}).result_set
                return int(rows[0][0]) if rows else 0
            if scope == "operator-neighbourhood":
                rows = self.g.query(
                    "MATCH (op:Point)-[conn:IMPL|NAND]->(p) "
                    f"WHERE {epistemic_disjunction('p')} AND p.id IN $ids "
                    "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
                    "WITH DISTINCT op "
                    "MATCH (op)-[r:IMPL|NAND]->(x) "
                    f"WHERE {epistemic_disjunction('x')} "
                    "REMOVE r.msg_alpha, r.msg_beta, "
                    "       r.back_msg_alpha, r.back_msg_beta "
                    "RETURN count(DISTINCT r)",
                    params={"ids": ids}).result_set
                return int(rows[0][0]) if rows else 0
        return 0

    # ── Entity nodes ───────────────────────────────────────────────

    def _union_entity_aliases(self, label: str, node_id: str,
                             ev: dict) -> None:
        """Union a projection record's ``aliases`` onto its node — never a
        clobber UNDER THE CALLER'S LOCK (see the atomicity note at the end).

        ``#15708``: ``Object``/``Subject`` folds used to write caller props through
        the open extra-props lane, which meant a re-upsert carrying an alias list
        REPLACED whatever the survivor already answered to (and a re-upsert
        carrying none left it alone by luck, not by rule). Both halves are wrong
        in a way that only shows up after a merge: the folded spelling vanishes on
        the next mention of the canonical one, and the entity that was supposed to
        be addressable by both names stops being so.

        So the rule is mechanical and stated once, here:
          * no incoming aliases → **zero queries** (the common case; a re-mention
            costs nothing);
          * incoming aliases → read the node's current array, union with
            :func:`tortoise.alias_policy.union_entity_aliases` (which also repairs
            a legacy array that predates the policy), and write the array plus its
            derived ``_aliasText`` mirror.

        The union is computed in PYTHON rather than Cypher on purpose: the policy
        (dedupe on the fold, cap, generic refusal) is one function shared with the
        live write path, and a Cypher expression would be a second implementation
        of it.

        ⛔ THE READ AND THE WRITE ARE TWO STATEMENTS, and the window between them
        is REAL — this is "never a clobber" UNDER THE CALLER'S LOCK, not
        unconditionally. Two folds that read the same array both write their own
        union and the second one drops the first's alias (a lost update). What
        bounds it is upstream, and the bound is narrower than "it cannot happen":
        `create_entity` holds `entity_identity.entity_create_lock(label, name)`
        around its resolve-and-write, so two writers of the SAME NAME are
        serialised. Two writers that reach ONE id under DIFFERENT names take
        different locks and can lose an alias: explicit-id adoption, and
        `sdk._extract_session_v2`'s `reuse_entity_aliases` loop ->
        `update_knowledge`, which reads the stored array and writes the union
        through the open-props lane rather than here. That loop applies THIS
        rule (the same `union_entity_aliases(stored, incoming,
        canonical_name=…, filter_generic=False)` call, then `_aliasText` derived
        by the same function) — it is a second WRITER of one rule, not a second
        rule — and its read-then-write window has the same shape as this one's.
        Closing either needs a
        single-statement union (a second implementation of the policy, and of an
        ordering that IS `_aliasText`'s value) or a compare-and-retry on the read
        value; neither is worth a fork of the rule, so the residual is stated
        instead of implied.
        """
        from tortoise.alias_policy import derive_alias_text, union_entity_aliases

        incoming = ev.get("aliases")
        if not incoming:
            return
        name = str(ev.get("name") or "")
        existing_rows = self._ro_query(
            f"MATCH (n:{label} {{id: $id}}) RETURN n.aliases",
            params={"id": node_id},
        ).result_set
        existing = existing_rows[0][0] if existing_rows else None
        aliases = union_entity_aliases(
            existing, incoming, canonical_name=name, filter_generic=False)
        if not aliases:
            return
        # The WRITE goes through the layer's own extra-props lane rather than a
        # second hand-rolled `SET`: it is the projection's one home for writing
        # props the fold does not declare, and a private `SET` here would be a
        # second writer of the same rule (and an untyped receiver the
        # `sdk_privatise` ratchet counts). `aliases`/`_aliasText` are neither
        # meta nor handled keys, and a list of strings is persistable, so the
        # lane writes exactly the two names this rule owns.
        self._persist_extra_props(
            f"MATCH (n:{label} {{id: $id}})", {"id": node_id},
            {"aliases": aliases,
             "_aliasText": derive_alias_text(aliases)},
            frozenset())

    def _upsert_subject(self, ev: dict) -> None:
        """MERGE the Subject by its opaque ``id``; ``name`` is a property."""
        sid = ev.get("id")
        name = ev.get("name", "")
        # #3590: `id` is the MERGE KEY. The name is a mutable NATURAL KEY — a
        # property a rename rewrites, never the identity. This replaced the
        # #8864 name/id dual key, which existed only to stop one id being
        # stamped onto every same-name carrier produced by NAME-DERIVED ids;
        # with a minted id there is exactly one node per id, so the dual key
        # has no job left.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not sid:
            return
        if not _writable_id(sid):
            _log_identity_skip("Subject", sid, "id (MERGE key)")
            return
        if not _writable_id(name):
            _log_identity_skip("Subject", name, "name")
            return
        # Compute embedding for Subject name (#7845)
        # #5008: through the EMBED gate — an identifier-only text earns no vector.
        #
        # ⛔ #13610: AND NOT AT ALL ONCE THE RECORD OWNS THE VECTOR. This fold used
        # to encode `name` unconditionally, mirroring the record's own derivation
        # into the graph — two stores for one datum, one of which is rent. Now that
        # the record serves `subject` on the dense leg (`#13422`) and holds the
        # column (`#13220`), the graph copy is RETIRED on the armed path and
        # RETAINED while the record's coverage is unverified — option 2 of #13610,
        # where double-storage is a transitional state that ends per-deployment the
        # moment the record proves it holds every vector, and no deployment is ever
        # left with neither copy.
        #
        # ⚠️ SKIPPING THE ENCODE IS THE WHOLE OF THE WRITE REMOVAL, and that is not
        # a shortcut: `set_embedding_clause` preserves a stored vector against an
        # incoming NULL, and the `clear_embedding` pre-REMOVE above is emitted only
        # when a NEW vector is being written — so `embedding = None` means "write
        # none, delete none". The `#4524` vecf32 hazard stays shut and an existing
        # node's vector is untouched (this issue deletes nothing).
        embedding = None
        _deferred_text: str | None = None
        _encode_attempted = False
        if _derived_mirror_required("subject"):
            _encode_attempted = True
            try:
                # ⛔ THE SEAM (#13447), not `embeddings.encode_for_row` directly:
                # `derived_embedding.encode` IS that call — same #5008 gate, same
                # #13224 `bounded`, same #4280 width — plus the per-write memo that
                # makes the RECORD's identical encode (`record_writer.
                # derived_embedding_columns`, #13220) a second FREE call instead of
                # a second model call. Both halves run inside one
                # `derived_embedding.write_scope()` opened by the live door.
                from tortoise import derived_embedding
                # #13224: `bounded=True` — a DERIVED entity vector, recomputed from
                # the payload text on replay, so it is repairable from the graph
                # and a live request may decline to wait for a cold embedder.
                # Scoped here and to the three sibling entity folds ONLY: a Point's
                # vector is record truth (#5004) and is never dropped. The bound is
                # suppressed under a replay scope, so a rebuild stays deterministic.
                #
                # #16529 (opt-in, sync default untouched): with
                # TORTOISE_EMBED_WRITE_ASYNC=1 the derived encode is DEFERRED to
                # the bounded background queue and lands through the canonical
                # `set_embedding_clause` writer AFTER this fold's MERGE (below).
                # Only a DERIVED row is deferrable: it is repairable via
                # `graph-scripts/backfill_embeddings.py`; `_defer_derived_embedding_allowed`
                # mirrors the #5008 gate and replay suppression, and a queue
                # decline falls back to the synchronous encode.
                _deferred_text = (
                    name if _defer_derived_embedding_allowed(name) else None)
                # Unconditional store statement inside the #13610 mirror gate
                # (`tools/strip_graph_entity_vectors.py::_fold_consults_gate`
                # must see the gated branch STORE the vector).
                embedding = (
                    None if _deferred_text is not None
                    else derived_embedding.encode(
                        name, self.required_embedding_dim, bounded=True))
            except Exception:
                pass
        # #1918: canonical id must win on MATCH too — parity with the #1155
        # Object fix (_upsert_object ON MATCH o.id=coalesce($id, o.id)). The
        # webhook name-stub path (_event_plain_merge) can mint a Subject stub
        # before this entity path's SubjectAdded lands (since #7936 under the
        # canonical `sub-<sha256>` id — a no-op here; a pre-fix or foreign
        # graph may still carry a random ulid);
        # without the ON MATCH id write, the MERGE below adopts the stub by
        # NAME and the canonical id never lands on any node — MATCH
        # (s:Subject {id:$sid}) wiring (participatesIn, aboutSubject) silently
        # matches nothing. coalesce($id, s.id) makes the incoming id win on
        # MATCH; this function early-returns when the caller sends no id, so
        # entities without ids never fire the clause. Accepted trade-off
        # (same as #1155 for Objects): a LATE random-ulid SubjectAdded from a
        # producer without a deterministic id (api.add_subject, which unlike
        # add_object has no id= override) can re-id a canonical node — blast
        # radius is id-based wiring only (about* edges match by name).
        # #4524: the embedded engine's ``vecf32`` overwrite hazard, same as
        # the Point seam above (#4457): writing a vector onto a property that
        # already holds one can be SILENTLY DISCARDED by falkordblite, leaving
        # the stale vector in place with no error. This write sits inside the
        # MERGE's ON CREATE/ON MATCH clauses, where the dialect will not accept
        # an interleaved REMOVE — so clear the property in a SEPARATE query
        # first (the shape tests/test_precision_leak_4028.py documents;
        # atomicity is not required). Emitted ONLY when a new embedding is being
        # written, so the ``ELSE s.embedding`` preserve branch is untouched and
        # a fresh MERGE has nothing to remove. The pattern carries the SAME key
        # the MERGE below uses (``merge_key``), or this misses its own node.
        #
        # ⛔ #3590: the MERGE key is the id — ONE node per id, always. The
        # pre-#3590 key was `name` (while exactly ONE carrier held it, #8864),
        # and a name held by N nodes made `MERGE (s:Subject {name:$name})`
        # match ALL of them and the `ON MATCH` id write stamp ONE id onto EVERY
        # one: duplicate-id corruption, after which every id-keyed read folds
        # two distinct entities into one result set. The record's id IS the
        # identity (R1), so a name never has to be resolved to fold the record
        # — it is not a key at all any more. (`carriers` is gone with the
        # branch that chose between the keys: `sid` still takes the same
        # `_writable_id` gate below, on the id that is now the only key.)
        #
        # #12047 F-A & round-4 finding 2 supersede #8919's overwrite proposal:
        # `ON MATCH SET` fills absent `s.name` / `s.canonical_name` only via
        # `coalesce(s.name, $name)` and `coalesce(s.canonical_name, $cn)`. That
        # keeps name-less stub adoption working while ensuring a `SubjectAdded`
        # mention or merged-alias re-registration NEVER overwrites an existing
        # live entity's name or folded `canonical_name`. Explicit renames move
        # via `EntityMutated(op="rename")`, matching both read-side carrier
        # models (`journal_epistemic_existence` and `journal_object_surviving_keys`).
        # #3590: the MERGE key is the id — ONE node per id, always. `name` is a
        # mutable natural key (R2): a rename is a journaled mutation on this id
        # (`EntityMutated op=rename`), never a re-key, so it does not have to be
        # part of the identity to survive replay.
        merge_key = "id"
        merge_value = sid
        _embed_generation: int | None = None
        _embed_token_transferred = False
        _embed_key_guard = None
        # Claim a write token only when this fold actually writes or defers a
        # vector (#16529 review). A gate-refused / declined sync encode writes
        # NO vector and leaves a stored name intact (`coalesce(s.name, $name)`),
        # so claiming a newer token would make an ALREADY-ACCEPTED deferred
        # landing for the same node skip — leaving a NULL vector with no
        # failure and no repair hint even though the stored text is embeddable.
        _writes_embedding = _deferred_text is not None or embedding is not None
        if _encode_attempted:
            # Serialize this fold's claim + clear + MERGE + enqueue with any
            # other fold or worker landing for the same node: claim order and
            # MERGE-completion order must agree, else an older fold's MERGE
            # could overwrite a newer fold's text and then skip its own vector.
            from tortoise.embed_write_queue import key_guard

            _embed_key_guard = key_guard("Subject", sid)
            _embed_key_guard.acquire()
        try:
            if _writes_embedding:
                # Claim the write token BEFORE the clear/MERGE: any older
                # deferred landing then sees a newer token and skips, and the
                # claim and landing's check+write share the per-key lock.
                from tortoise.embed_write_queue import deferred_generation

                _embed_generation = deferred_generation("Subject", sid)
            clear_embedding(self.g, f"(s:Subject {{{merge_key}:$key}})", "s",
                            {"key": merge_value}, embedding)
            if _deferred_text is not None:
                # #16529/#13451: ONLY on the deferred (opt-in) arm — the sync
                # default must stay byte-for-byte unchanged (its stored vector
                # is preserved on a declined encode). If this deferred write
                # moves the encoded text, clear the old vector now so a
                # failed/abandoned deferred item leaves the node at NULL (the
                # population the shipped repair reads) instead of holding a
                # stale vector for the old text.
                clear_stale_embedding(
                    self.g, f"(s:Subject {{{merge_key}:$key}})", "s",
                    {"key": merge_value, "name": name}, embedding,
                    moved="coalesce(s.name, $name, '') "
                          "<> coalesce(s.name, '')")
            _set_emb = set_embedding_clause("s")
            _sk = ev.get("subject_kind") or ev.get("subjectKind")
            _sk_cid = self._resolve_live_kind_concept_id(
                _sk,
                table="subject",
                explicit_id=ev.get("kindConceptId") or ev.get("kind_concept_id"),
                fallback_to_other=False,
            )
            _subj_res = self.g.query(
                f"MERGE (s:Subject {{{merge_key}:$key}}) "
                "ON CREATE SET s.id=$id, s.name=$name, "
                # #9572: the discriminator is written ON MATCH as
                # ``coalesce($sk, s.subjectKind)`` — which preserves a stored kind
                # ONLY if "the caller named none" arrives as NULL. So the DEFAULT
                # is applied here, on CREATE, and never at the door: this arm used
                # to read ``s.subjectKind=$sk`` with ``ev.get("subject_kind",
                # "other")``, so a fabricated door default and a caller value were
                # indistinguishable and a bare re-create reset a stored `team` to
                # `other` (the Object arm already coalesced here — the Subject twin
                # was the gap).
                "s.subjectKind=coalesce($sk, 'other'), "
                "s.kindConceptId=$kcid, "
                "s.createdAt=coalesce($ca, $now), "
                # #1423: status ON CREATE only — the Subject twin of the #1350
                # Object clause. Before this, `status` rode the extra-props lane
                # (`_SUBJECT_HANDLED` lacked it, #2295), which applies on MATCH as
                # well — so ANY SubjectAdded replayed over a superseded node reset
                # it to 'live' (measured), and a re-mention clobbered the live node
                # while replay kept the supersession: the #2193 live≠replay class.
                # With status projection-owned, this clause SEEDS a fresh/
                # re-created Subject and ON MATCH never touches it.
                #
                # #9974 R1: the seed is DERIVED-OR-ABSENT, never defaulted. It used
                # to read ``coalesce($st, 'live')``, which FABRICATED the one value
                # §2.6 says this projection must COMPUTE: the record-sourced route
                # (``cache_projection``) derives ``status`` from the carriers and
                # leaves it ABSENT where they are silent (#10189's no-fabrication
                # rule, pinned there by mutation), so the fold's fabricated `live`
                # made the two rebuild routes materialise two different graphs for
                # the same record — the §2.0 divergence. ``$st`` is the creation
                # record's own payload (the caller's status, or nothing); a NULL
                # write leaves the property ABSENT, which ``live._terminal_excluded``
                # reads as LIVE by its documented legacy rule — so no read surface
                # changes meaning, and the fabricated claim is gone.
                "            s.status=$st, "
                # #12047 review F-A & round-4 finding 2: `canonical_name` is the
                # FOLD of `name`, so it follows `name`'s discipline — written ON
                # CREATE, filled ON MATCH only when absent (`coalesce(s.canonical_name,
                # $cn)` alongside `coalesce(s.name, $name)`), never overwriting an
                # existing survivor on a later mention or alias re-registration.
                # Only an explicit RENAME moves them, through `EntityMutated`.
                "            s.canonical_name=$cn, "
                "            " + _set_emb + " "
                "ON MATCH SET s.id=coalesce($id, s.id), "
                "            s.name=coalesce(s.name, $name), "
                "            s.canonical_name=coalesce(s.canonical_name, $cn), "
                # #7936: adoption CLEARS the event-stub discriminator the
                # first-registration probe excludes. `SET ... = NULL` REMOVES the
                # property (not `false`), so an adopted live node's property set
                # stays byte-identical to the one replay's ON CREATE builds (which
                # never writes `_stub`). A legacy random-ulid stub carries no
                # `_stub`, so this is a no-op there.
                "            s._stub=NULL, "
                "            s.subjectKind=coalesce($sk, s.subjectKind), "
                "            s.kindConceptId=coalesce($kcid, s.kindConceptId), "
                # #2295: ON MATCH createdAt ADOPTS only when absent
                # (coalesce(s.createdAt, $ca) — existing value wins): mirrors the
                # #2194 Object clause (_upsert_object) for the Subject stub-
                # adoption path. A name-stub minted by a raw/connector producer
                # (no createdAt) adopted by a journaled SDK create (or any
                # EventAPI add_subject mention) must carry the journaled/mention
                # createdAt so live == journal == replay (the #2164-P4 drift
                # class). Byte-identity is guaranteed only for createdAt-LESS
                # stubs — a createdAt-CARRYING EventAPI-first node keeps its own
                # value under existing-wins (accepted divergence, #2295 plan).
                "            s.createdAt=coalesce(s.createdAt, $ca), "
                "            " + _set_emb + " RETURN s.kindConceptId",
                params={"key": merge_value, "id": sid, "name": name,
                        # #9572: NULL default — see the ON CREATE clause above. A
                        # fabricated default here is the defect, not the fix.
                        "sk": ev.get("subject_kind"),
                        "kcid": _sk_cid,
                        "ca": ev.get("createdAt"), "now": _now_iso(),
                        "cn": ev.get("canonical_name"),  # #12047 F-A: ON CREATE / fill-only ON MATCH
                        "st": ev.get("status"),  # #1423: status ON CREATE only
                        "embedding": embedding},
            )
            if _deferred_text is not None:
                try:
                    from tortoise import derived_embedding
                    from tortoise.embed_write_queue import (
                        apply_deferred_embedding,
                        note_repair_hint,
                    )
                    from tortoise.embeddings import _degrade_to_width
                    from tortoise.projection import _CACHE_WRITE_AUTHORIZED

                    if not _submit_deferred_entity_embedding(
                            self, label="Subject", key_value=sid,
                            text=_deferred_text,
                            width=self.required_embedding_dim,
                            label_kind="subject",
                            generation=_embed_generation):
                        # Queue declined (full/stopped): fall back to the synchronous
                        # encode now that the node exists — never leave it unembedded.
                        _vec = derived_embedding.encode(
                            _deferred_text, self.required_embedding_dim,
                            bounded=True)
                        if _vec is not None:
                            _vec = _degrade_to_width(
                                [list(_vec)], self.required_embedding_dim)[0]
                        if _vec:
                            apply_deferred_embedding(
                                self.g, label="Subject", key_value=sid,
                                vector=list(_vec),
                                generation=_embed_generation,
                                scope_reason=(_CACHE_WRITE_AUTHORIZED.get()
                                              or "derived-entity-fold"))
                        else:
                            note_repair_hint(
                                "Subject",
                                "synchronous fallback encode produced no vector",
                                hint_key="sync_fallback_empty")
                    else:
                        _embed_token_transferred = True
                except Exception as exc:
                    logger.warning(
                        "#16529: async Subject embedding deferral failed for %s "
                        "(%s: %s) — the node may remain without a vector",
                        sid, type(exc).__name__, exc, exc_info=True)
                    with contextlib.suppress(Exception):
                        from tortoise.embed_write_queue import note_repair_hint

                        note_repair_hint(
                            "Subject",
                            f"synchronous fallback raised {type(exc).__name__}",
                            hint_key="sync_fallback_failed")
        finally:
            if _embed_generation is not None and not _embed_token_transferred:
                with contextlib.suppress(Exception):
                    from tortoise.embed_write_queue import release_deferred_generation

                    release_deferred_generation(
                        "Subject", sid, generation=_embed_generation)
            if _embed_key_guard is not None:
                _embed_key_guard.release()
        _subj_rows = getattr(_subj_res, "result_set", None) or ()
        _eff_sk_cid = _subj_rows[0][0] if _subj_rows and _subj_rows[0] else _sk_cid
        self._sync_entity_kind_concept_edges(
            "Subject", "id", sid, kind_concept_id=_eff_sk_cid,
            supplied=ev, inferred=ev.get("_skos_inferred"),
        )
        # #228: persist arbitrary caller-supplied props. The anchor is the
        # entity's id (#3590) — the same node the MERGE above keyed, so the
        # caller's props land on exactly one entity.
        self._union_entity_aliases("Subject", sid, ev)
        #
        # #15707 slice 2: `externalIds` is a list of identity RECORDS on the
        # payload and ONE compact JSON scalar on the node. This is the REPLAY
        # door for a `SubjectAdded` line — and it is PROTECTIVE-ONLY on this
        # tree today: no in-tree producer journals the LIST spelling.
        # `EventAPI.add_subject` takes no `**props` at all, and the one door
        # that emits `SubjectAdded` with props (`sdk.create_entity`) encodes
        # them before it writes, so this call is a no-op for every producer we
        # ship. The claim is deliberately narrowed to that, because it was
        # previously stated as "load-bearing for a live door too" and the
        # equivalent producer it named (`EventAPI.add_point`) has no Subject
        # twin — a justification nobody can test is how a no-op gets deleted
        # later. What it DOES protect is the shape a future/hand-written
        # producer would otherwise hand `_persist_extra_props`, which denies an
        # array of maps silently (`_is_persistable_prop_value`) — the #7369
        # drop, not a refusal. `tests/test_15707_provenance_ax_ux.py` pins this
        # door by driving it directly with a list-form payload.
        encode_subject_json_record_props(ev)
        self._persist_extra_props(
            "MATCH (n:Subject {id: $id})",
            {"id": sid},
            ev, self._SUBJECT_HANDLED,
        )

    def _upsert_object(self, ev: dict) -> None:
        """MERGE the Object by its opaque ``id``; ``name`` is a property.

        Objects are encoded via the Source→references→Object chain —
        embedding from name provides direct vector search capability
        while the provenance chain traces back to source content (#7845).
        """
        oid = ev.get("id")
        name = ev.get("name", "")
        # #3590: `id` is the MERGE KEY; `name` is a mutable natural key. The
        # #8864 name/id dual key existed only because a NAME-DERIVED id made
        # same-name carriers share one id; a minted id is one node, always.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not oid:
            return
        if not _writable_id(oid):
            _log_identity_skip("Object", oid, "id (MERGE key)")
            return
        if not _writable_id(name):
            _log_identity_skip("Object", name, "name")
            return
        title = ev.get("title")  # None default — coalesce needs NULL, not ""
        ok = ev.get("object_kind")  # None default — same issue
        # Compute embedding from name (#7845)
        # #5008: through the EMBED gate — an identifier-only text earns no vector.
        # ⛔ #13610: the Object twin of `_upsert_subject`'s gate — the graph copy is
        # retired on the armed path and retained while the record's coverage is
        # unverified. See that method for why skipping the ENCODE is the whole of
        # the write removal (`set_embedding_clause` writes no property for a NULL
        # vector, and the pre-REMOVE is emitted only for one that will be written).
        embedding = None
        _deferred_text_obj: str | None = None
        _encode_attempted = False
        if _derived_mirror_required("object"):
            _encode_attempted = True
            try:
                # ⛔ THE SEAM (#13447) — see `_upsert_subject` for the scope and
                # for why the record's identical encode is free rather than a
                # second call.
                from tortoise import derived_embedding
                # #13224: DERIVED vector — see `_upsert_subject` for the scope.
                # #1843 (Slice 1a): the Object text is name + distinct title,
                # composed through the ONE rule (`compose`) so this graph copy
                # and the record's column (#13220) encode the SAME text (the
                # `write_scope` memo makes the second call free).
                _object_text = derived_embedding.compose(
                    "ObjectRegistered", ev).text
                # #16529 — the Object twin of `_upsert_subject`'s opt-in async
                # hook (sync default untouched; submits AFTER the MERGE below).
                _deferred_text_obj = (
                    _object_text
                    if _defer_derived_embedding_allowed(_object_text) else None)
                # Unconditional store statement inside the #13610 mirror gate
                # (see `_upsert_subject`).
                embedding = (
                    None if _deferred_text_obj is not None
                    else derived_embedding.encode(
                        _object_text, self.required_embedding_dim,
                        bounded=True))
            except Exception:
                pass
        # #1155-P1: canonical id must win on MATCH too. The produces-edge
        # wiring in _event_plain_merge can mint a name-stub Object when a
        # poll/webhook event lands BEFORE this entity path's first
        # ObjectRegistered — since #7936 under the canonical `obj-<sha256>` id
        # (making this clause a no-op for the generic path), while a pre-fix or
        # foreign graph may still carry a random ulid. Without the ON MATCH id
        # write, the MERGE
        # below adopts the stub by NAME and the canonical id never lands on
        # any node — aboutSubject wiring (MATCH by o.id) silently matches
        # nothing. `coalesce($id, o.id)` is idempotent: $id is always the
        # same deterministic id for a given name across producers (this
        # function early-returns when the caller sends no id, so entities
        # without ids never fire the clause).
        # #4524: as for Subject above — the embedded engine can silently
        # discard a ``vecf32`` overwrite, and this embedding sits inside
        # ON CREATE/ON MATCH, so PRE-REMOVE it in a separate query. Emitted
        # only when a new vector is being written; key ``merge_key`` below — the
        # SAME key the MERGE uses, or this misses its own node.
        #
        # ⛔ #3590: the MERGE key is the id — ONE node per id, always. The
        # pre-#3590 key was `name` (while exactly ONE carrier held it, #8864):
        # a shared name made `MERGE (o:Object {name:$name})` match ALL the
        # carriers and the `ON MATCH` id write stamp ONE id onto EVERY one of
        # them, i.e. duplicate-id corruption — two distinct entities then answer
        # every id-keyed read as one. See `_upsert_subject` for the shared
        # rationale. (`carriers` is gone with the branch that chose between the
        # keys; `oid` still takes the same `_writable_id` gate below, on the id
        # that is now the only key.)
        #
        # #12047 F-A & round-4 finding 2 supersede #8919's overwrite proposal:
        # `ON MATCH SET` fills absent `o.name` / `o.canonical_name` only via
        # `coalesce(o.name, $name)` and `coalesce(o.canonical_name, $cn)`. That
        # keeps name-less stub adoption working while ensuring an `ObjectRegistered`
        # mention or merged-alias re-registration NEVER overwrites an existing
        # live entity's name or folded `canonical_name`. Explicit renames move
        # via `EntityMutated(op="rename")`, matching both read-side carrier
        # models (`journal_epistemic_existence` and `journal_object_surviving_keys`).
        # #3590: the MERGE key is the id — ONE node per id, always.
        merge_key = "id"
        merge_value = oid
        _embed_generation: int | None = None
        _embed_token_transferred = False
        _embed_key_guard = None
        # Same scoping as the Subject fold above: only a fold that actually
        # writes or defers a vector invalidates older pending vectors.
        _writes_embedding = (
            _deferred_text_obj is not None or embedding is not None)
        if _encode_attempted:
            from tortoise.embed_write_queue import key_guard

            _embed_key_guard = key_guard("Object", oid)
            _embed_key_guard.acquire()
        try:
            if _writes_embedding:
                from tortoise.embed_write_queue import deferred_generation

                _embed_generation = deferred_generation("Object", oid)
            clear_embedding(self.g, f"(o:Object {{{merge_key}:$key}})", "o",
                            {"key": merge_value}, embedding)
            if _deferred_text_obj is not None:
                # #16529/#13451: the Object twin of the Subject move-clear, on
                # the deferred (opt-in) arm only — a re-write can move `title`
                # (`o.title=coalesce($title, o.title)`), so clear the old vector
                # before the deferred item is queued; sync default untouched.
                clear_stale_embedding(
                    self.g, f"(o:Object {{{merge_key}:$key}})", "o",
                    {"key": merge_value, "name": name, "title": title},
                    embedding,
                    moved="(coalesce($title, o.title, '') "
                          "<> coalesce(o.title, '')) "
                          "OR (coalesce(o.name, $name, '') "
                          "<> coalesce(o.name, ''))")
            _set_emb = set_embedding_clause("o")
            _ok_eff = ok if ok is not None else ev.get("objectKind")
            _ok_cid = self._resolve_live_kind_concept_id(
                _ok_eff,
                table="object",
                explicit_id=ev.get("kindConceptId") or ev.get("kind_concept_id"),
                fallback_to_other=False,
            )
            _obj_res = self.g.query(
                f"MERGE (o:Object {{{merge_key}:$key}}) "
                "ON CREATE SET o.id=$id, o.name=$name, o.objectKind=coalesce($ok, 'other'), o.kindConceptId=$kcid, o.createdAt=coalesce($ca, $now), o.title=coalesce($title, ''), "
                # #9974 R1: DERIVED-OR-ABSENT, never defaulted — the Object twin of
                # the Subject clause above (``$st`` is the creation record's own
                # payload; NULL leaves the property absent, which reads LIVE).
                "            o.status=$st, "
                # #12047 review F-A & round-4 finding 2: the Object twin of the Subject
                # clause above — ON CREATE, and fill-only ON MATCH (`coalesce(o.name,
                # $name)` / `coalesce(o.canonical_name, $cn)`), so a re-mention or
                # alias registration cannot overwrite a survivor's name or fold.
                "            o.canonical_name=$cn, "
                "            " + _set_emb + " "
                "ON MATCH SET o.id=coalesce($id, o.id), "
                "            o.name=coalesce(o.name, $name), "
                "            o.canonical_name=coalesce(o.canonical_name, $cn), "
                # #7936: adoption CLEARS the event-stub discriminator the
                # first-registration probe excludes (see _upsert_subject).
                "            o._stub=NULL, "
                "            o.objectKind=coalesce($ok, o.objectKind), "
                "            o.kindConceptId=coalesce($kcid, o.kindConceptId), "
                "            o.createdAt=coalesce(o.createdAt, $ca), "
                "            o.title=coalesce($title, o.title), "
                "            " + _set_emb + " RETURN o.kindConceptId",
                params={"key": merge_value, "id": oid, "name": name,
                        "ok": ok,
                        "kcid": _ok_cid,
                        "cn": ev.get("canonical_name"),  # #12047 F-A: ON CREATE / fill-only ON MATCH
                        "st": ev.get("status"),  # #1350: status ON CREATE only —
                        # ON MATCH never touches it (the clobber guard: a
                        # re-mention cannot reset superseded→live).
                        # #2194: ON MATCH createdAt ADOPTS only when absent
                        # (coalesce(o.createdAt, $ca) — existing value wins, so a
                        # canonical re-mention's fresh $ca is a no-op; the clause
                        # exists for the stub-adoption path, where the SDK
                        # journals a synthesized createdAt that must land on the
                        # adopted live node so live == journal == replay — the
                        # #2164-P4 drift class). Shared with the EventAPI lane:
                        # api.add_object always sends a fresh createdAt →
                        # canonical re-mentions keep their existing value
                        # (idempotent); a createdAt-less stub adopted by an
                        # EventAPI mention now gets stamped (previously stayed
                        # absent) — benign, more consistent.
                        "ca": ev.get("createdAt"), "now": _now_iso(),
                        "title": title,
                        "embedding": embedding},
            )
            if _deferred_text_obj is not None:
                try:
                    from tortoise import derived_embedding
                    from tortoise.embed_write_queue import (
                        apply_deferred_embedding,
                        note_repair_hint,
                    )
                    from tortoise.embeddings import _degrade_to_width
                    from tortoise.projection import _CACHE_WRITE_AUTHORIZED

                    if not _submit_deferred_entity_embedding(
                            self, label="Object", key_value=oid,
                            text=_deferred_text_obj,
                            width=self.required_embedding_dim,
                            label_kind="object",
                            generation=_embed_generation):
                        _vec = derived_embedding.encode(
                            _deferred_text_obj, self.required_embedding_dim,
                            bounded=True)
                        if _vec is not None:
                            _vec = _degrade_to_width(
                                [list(_vec)], self.required_embedding_dim)[0]
                        if _vec:
                            apply_deferred_embedding(
                                self.g, label="Object", key_value=oid,
                                vector=list(_vec),
                                generation=_embed_generation,
                                scope_reason=(_CACHE_WRITE_AUTHORIZED.get()
                                              or "derived-entity-fold"))
                        else:
                            note_repair_hint(
                                "Object",
                                "synchronous fallback encode produced no vector",
                                hint_key="sync_fallback_empty")
                    else:
                        _embed_token_transferred = True
                except Exception as exc:
                    logger.warning(
                        "#16529: async Object embedding deferral failed for %s "
                        "(%s: %s) — the node may remain without a vector",
                        oid, type(exc).__name__, exc, exc_info=True)
                    with contextlib.suppress(Exception):
                        from tortoise.embed_write_queue import note_repair_hint

                        note_repair_hint(
                            "Object",
                            f"synchronous fallback raised {type(exc).__name__}",
                            hint_key="sync_fallback_failed")
        finally:
            if _embed_generation is not None and not _embed_token_transferred:
                with contextlib.suppress(Exception):
                    from tortoise.embed_write_queue import release_deferred_generation

                    release_deferred_generation(
                        "Object", oid, generation=_embed_generation)
            if _embed_key_guard is not None:
                _embed_key_guard.release()
        _obj_rows = getattr(_obj_res, "result_set", None) or ()
        _eff_ok_cid = _obj_rows[0][0] if _obj_rows and _obj_rows[0] else _ok_cid
        self._sync_entity_kind_concept_edges(
            "Object", "id", oid, kind_concept_id=_eff_ok_cid,
            supplied=ev, inferred=ev.get("_skos_inferred"),
        )
        # #228: persist arbitrary caller-supplied props on the entity the MERGE
        # above addressed by id (#3590).
        self._union_entity_aliases("Object", oid, ev)
        # #16632 (twin of #15707 slice 2 on _upsert_subject): normalize list-form
        # `externalIds` to one compact JSON scalar before `_persist_extra_props`
        # so direct/replay ObjectRegistered payloads never hit the #7369 array-of-
        # maps silent drop. Idempotent when already encoded by the SDK door.
        encode_entity_json_record_props(ev)
        self._persist_extra_props(
            "MATCH (n:Object {id: $id})",
            {"id": oid},
            ev, self._OBJECT_HANDLED,
        )

    def _fold_object_superseded(self, ev: dict, *,
                               cas: bool = False) -> tuple:
        """#1350: fold an ObjectSuperseded event into Object.status.

        Projection-owned cache of the event stream (§11 'derived values may
        be CACHED'): a superseded Object is marked status='superseded' with
        the successor name + timestamp. A chain A→B→C leaves A superseded by
        B and B superseded by C (each event folds its own target).

        #2242 (CAS): the fold is CONDITIONAL when ``cas=True`` — the LIVE
        path (apply_supersessions, which passes cas=True explicitly) — via a
        single atomic statement computing ``live = (o.status IS NULL OR NOT
        (o.status IN $excluded))`` before a ``CASE WHEN live`` SET. The
        atomicity guarantee is SERVER-mode (single-statement serialization
        on FalkorDB server — metering.py doctrine); embedded self-host
        threads share one process and can still race the read-modify-write
        (documented out-of-scope in the plan). Returns (folded, matched):
        folded = rows actually flipped (were live), matched = rows bound —
        (0, 0) = no node (fold-miss), (0, N) = node exists but ALREADY
        terminal: under the live path that is the keep-first loser (a
        concurrent commit folded it between this record's gate probe and the
        fold); direct fold callers can also produce it as an idempotent
        re-fold. folded > 0 = claimed. First-fold stamps are kept on a
        terminal re-fold (never re-SET). ⛔ #3590 RETIRED the id→name fallback
        (#2164 ISSUE B legacy) that this paragraph used to describe as firing
        "ONLY on matched == 0": there is no such fallback left to fire, because
        under same-name coexistence a name-keyed re-resolution supersedes a
        DIFFERENT incarnation (#3573's burial class). What replaced it is the
        unified miss classifier described at the end of this docstring.

        ``cas=False`` (the DEFAULT — replay/rebuild surfaces: the pass-1b
        sweep, the apply dispatch, backup restore, consistency, migrate,
        CLI) is the legacy UNCONDITIONAL SET, byte-identical to pre-CAS —
        returning (matched, matched) so the sweep's folded == 0 warn
        condition ≡ today's matched == 0 (the legacy query keeps its
        ``RETURN o.id LIMIT 1`` — matched ≤ 1 per fold, exactly the pre-CAS
        count; a multi-node dup-name match folds every bound node but the
        LIMIT caps the reported row). Replay MUST stay blind last-wins:
        incarnation-reuse shapes (delete→recreate→re-supersede — two fold
        lines for one name belonging to DIFFERENT incarnations) resolve
        LAST-wins (the #2423 point-sweep precedent); a first-wins replay
        would regress currently-correct rebuilds (plan-review P1). The live
        path is the ONLY caller that opts in.

        #2164 (Task 2): the return is the tuple (folded, matched) — (0, 0)
        = no Object matched (missing Object / stale id / no id+name
        supplied), distinct from a successful fold without a separate
        existence pre-query.

        #3590 RETIRED the id→name fallback: the fold addresses the target's ID
        only. A legacy/stale id that matches nothing is NOT re-resolved by name
        (under same-name coexistence a name-keyed fold supersedes a DIFFERENT
        incarnation — #3573's burial class), and an id-less record is
        unaddressable. Neither arm fabricates an address here: the miss is
        recorded by ONE shared classifier — ``classify_terminalizer_miss``
        driven by ``_supersede_name_unregistered`` — which exempts the bounded
        ``object-superseded-unregistered`` case (D2, adopted on #3590: the
        journal established NEITHER limb, so live and replay agree by
        construction) and refuses ``object-superseded-miss`` whenever the name
        WAS established (a reachable target was genuinely missed).
        """
        oid = ev.get("id")
        name = ev.get("name")
        if not oid and not name:
            return (0, 0)
        # #5370: store the successor name VERBATIM — no 200-char cap. A cap
        # here is LOSSY: a successor named >200 chars is stored on its
        # Object in full (identity is the id — `_upsert_object` MERGEs on it
        # since #3590 — and `create_entity` has never capped), but the fold would
        # record only its 200-char prefix — a value that names NO Object.
        # The ask path's name-keyed successor probe
        # (assembly._probe_visible_successors — MATCH (o:Object) WHERE
        # o.name IN $names) then matches nothing and the renderer reports
        # "no successor record found" for a successor that exists and is
        # live. The old comment claimed this cap MIRRORED a writer cap in
        # sdk.py `_connect_issue_objects`; that writer-side surface is a
        # separate, session-indexing-only concern (still capped on main;
        # #3574/#5314 removes it) and the fold must not truncate to it.
        supersedes_by = str(ev.get("supersedes_by") or "")
        # #2164 final-review P4: prefer the journaled event's ORIGINAL ts —
        # rebuild pass-1b replays the raw journaled event (sdk._emit_event
        # stamps ts on the JSONL line) — without this a JSONL wipe+rebuild
        # drifted supersededAt to rebuild time. Live callers (apply_super-
        # sessions' fold_ev carries no ts) fall back to now.
        superseded_at = _journal_instant(ev)
        # #3644: the predecessor's valid-time window end, resolved by the
        # producer (contiguous with the successor's start) and carried on the
        # record so a replay reproduces it rather than re-deriving a clock.
        # Absent on legacy records — then the fold leaves any stored bound
        # untouched.
        valid_to = ev.get("valid_to")
        valid_to_precision = ev.get("valid_to_precision")
        # #2242: the exclusion tuple is imported from commit_ops at function
        # level (commit_ops has no module-level tortoise imports → no cycle;
        # single source of truth — the keep-first gate tuple).
        from tortoise.commit_ops import _RECALL_OBJECT_EXCLUDED_STATUS
        excluded = list(_RECALL_OBJECT_EXCLUDED_STATUS)

        def _classify(result) -> tuple:
            rows = result.result_set or []
            if cas:
                # RETURN live per row: folded = rows actually flipped
                folded = sum(1 for r in rows if r and r[0])
                return (folded, len(rows))
            # cas=False (blind legacy SET): every matched row folded
            return (len(rows), len(rows))

        _vt_cas = ""
        _vt_set = ""
        _has_valid_to = "valid_to" in ev
        if _has_valid_to:
            # #3644: the bound and its precision annotation move together —
            # writing a dated end with no precision must CLEAR a stale token
            # (e.g. a prior END_UNKNOWN 'unknown' marker) rather than leave
            # the pair incoherent; an explicit null valid_to writes the
            # closed-unknown END_UNKNOWN pair (no bound + 'unknown').
            _vt_cas += (", o.validTo = CASE WHEN live THEN $vt "
                        "ELSE o.validTo END, "
                        "o.validToPrecision = CASE WHEN live THEN $vtp "
                        "ELSE o.validToPrecision END ")
            _vt_set += ", o.validTo=$vt, o.validToPrecision=$vtp"
        if cas:
            # Engine-verified form (#2242 round-1 probe): FalkorDB rejects a
            # bare `NOT IN $param`; `NOT (o.status IN $excluded)` parses and
            # executes. `live` computed in a WITH BEFORE the CASE WHEN SET;
            # RETURN the per-row live flag.
            live = ("WITH o, (o.status IS NULL OR NOT "
                    "(o.status IN $excluded)) AS live "
                    "SET o.status = CASE WHEN live THEN 'superseded' "
                    "                   ELSE o.status END, "
                    "    o.supersededBy = CASE WHEN live THEN $sb "
                    "                          ELSE o.supersededBy END, "
                    "    o.supersededAt = CASE WHEN live THEN $sa "
                    "                          ELSE o.supersededAt END "
                    + _vt_cas +
                    "RETURN live")
        else:
            live = ("SET o.status='superseded', o.supersededBy=$sb, "
                    "    o.supersededAt=$sa" + _vt_set +
                    " RETURN o.id LIMIT 1")
        common_params = {"sb": supersedes_by, "sa": superseded_at}
        if _has_valid_to:
            common_params["vt"] = valid_to
            common_params["vtp"] = valid_to_precision
        if cas:
            common_params["excluded"] = excluded
        if not oid:
            # #3590: ID-KEYED ONLY. The name-keyed fallback (#2164 ISSUE B) is
            # RETIRED: it is the one remaining fold that reached a node by NAME,
            # and under same-name coexistence a name-keyed fold can supersede a
            # DIFFERENT incarnation (#3573's burial class). It also forced
            # `_update_entity` to WITHHOLD rename records (#3377/#4769): a
            # journaled rename moves the name before this fold's deferred sweep
            # runs, so the fallback stopped matching.
            # ⛔ Fold NOTHING here and record NOTHING here: the miss is
            # classified ONE level up, by the same predicate the sweep and
            # `check_consistency` use (`classify_terminalizer_miss` +
            # `_supersede_name_unregistered`). Recording a non-exempt
            # `unregistered-reference` at this site — an earlier draft of this
            # branch did — refuses a journal the recorded D2 exemption covers
            # (`object-superseded-unregistered`: the journal established
            # NEITHER limb, so live and replay agree by construction) and that
            # `rebuild()` folds, i.e. one journal, two engines, opposite
            # verdicts. The classifier keeps the refusal where it belongs: a
            # name the journal DID establish still records the non-exempt
            # `object-superseded-miss`.
            return (0, 0)
        result = self.g.query(
            "MATCH (o:Object {id:$id}) " + live,
            params={"id": oid, **common_params})
        return _classify(result)

    def _upsert_document(self, ev: dict) -> None:
        """MERGE the document node as a ``:Source`` (D10, ONTOLOGY §4.4).

        A document is a ``:Source`` keyed ``url = <document id>``; there is no
        ``:Document`` graph label. Node TOPOLOGY is preserved: the document
        node stays distinct from the corpus ``#205`` Source (``url =
        source_url``), which keeps its ``references`` edge — the
        index-completeness gate's ``edge`` clause depends on it, so collapsing
        the two into one node would make the edge a dropped self-loop and every
        doc unit permanently incomplete. **That is the index path's guarantee,
        and it is scoped to it**: the index path's document id is
        ``doc_<rel-path>`` and its ``source_url`` is ``corpus://…``, so the two
        are never one identity. A caller that supplies a NETWORK URL as the
        document id and the SAME url's variant as ``source_url`` IS one
        identity — the resolver below (S0a, #5012/#5053) folds it onto one node,
        which is the correct outcome for a document that is its own corpus
        source, not a topology regression. The self-loop is then suppressed by
        ``link_source_to_entity``'s own #5151 guard, NOT by this method's
        ``#205`` test: ``ref != did`` compares the RAW ref to the RESOLVED id,
        so BETWEEN TWO SPELLINGS OF ONE IDENTITY it is TRUE for the variant and
        false only for the identically-spelled one (it is also TRUE for every
        genuinely distinct source, which is what wires the legitimate
        ``references`` edge) — the variant case is the caller-side guard
        ``projection/edges.py`` records as defeated by resolution, and the
        reason #5151 keeps the guard inside the callee. `content`, `doc_status` and
        `objectKind` are RETIRED and are never written (nor re-admissible via
        the open passthrough).

        #5082: ``sourceKind`` is written ``'document'`` on CREATE ONLY
        (``coalesce``), completing §4.6's REQUIRED field set for this node and
        agreeing with the sibling ``_mint_source_stub`` default. It is the
        TYPE axis; ``documentKind`` stays the GENRE axis (§4.4).

        #5422: ``contentHash`` is the node's **version anchor** on the
        extraction path (ONTOLOGY §4.6 — the hash identifies a version;
        identity is ``url``). It is written by the fixed clause above, gated
        so a hash-less write preserves it, and stays out of the open
        passthrough because BOTH spellings (``contentHash`` via
        ``_SOURCE_HANDLED``, ``content_hash`` via
        ``_DOC_PASSTHROUGH_HANDLED``) are denied. ``version`` is advanced in
        the same clause, per §4.6.
        """
        did = ev.get("id")
        # #7369/#15702: `doc_id` is the Source MERGE key
        # (`MERGE (s:Source {id:$id})`); `did_url` is the `url` lookup property,
        # so an unwritable one aborts the replay AFTER the wipe.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(did):
            _log_identity_skip("Document", did, "id (MERGE key)")
            return
        # #5140 finding 12: the document MERGE key adopts the SAME S0a/S0b
        # canonical-identity resolver (`resolve_source_key`, #5012/#5053) as
        # every other `:Source` write path (`_upsert_source`,
        # `_mint_source_stub`, `link_source_to_entity`). Before this the RAW
        # event id was the MERGE key, so a caller-supplied URL variant minted a
        # SECOND `:Source` for one identity (measured: `create_source(
        # 'https://example.com/a/b')` then `DocumentCreated` on
        # `'https://Example.COM/a/b/?utm_source=x#frag'` → two nodes) — the
        # S0a/S0b invariant D10 made load-bearing when it folded the document
        # node into `:Source`. Non-network document ids (`doc_<rel-path>` from
        # `derive_document_id`, and the BARE FILENAME the CLI passes as
        # `args.transcript.name` — `corpus://…` is the index path's SOURCE URL,
        # not a document id) are returned
        # UNCHANGED by the resolver (identity there), so the index and CLI
        # paths are unaffected; the fold stamps `canonicalUrl`/`urlAliases`
        # exactly as `_upsert_source` does. The resolved key is re-checked
        # because it is a DIFFERENT value from the one checked above.
        # ⚠️ WHAT IT DOES CHANGE, stated because it is a consequence of the
        # identity rule rather than an accident: a NETWORK document id is
        # canonicalised by S0a, so two ids differing only in
        # fragment/query/trailing-slash are ONE document `:Source` (S0a's own
        # rule — a fragment never selects a different document). Two "documents"
        # a caller named that way therefore become one node, and the `documents`
        # meter counts one. ⚠️ And like every other resolving writer, the MERGE
        # key here is a RESOLUTION: if the stored `url` moves between the live
        # write and its replay (an unjournaled writer touching the node in
        # between), live and replay can land on different keys — the exposure
        # `edges.py::resolve_source_versions` names, already present on
        # `_upsert_source`/`_mint_source_stub`, not introduced here.
        # ⚠️ AND THE COLLISION IT MAKES REACHABLE, which is NOT limited to
        # another document: a document id whose canonical form equals an
        # EXISTING `:Source` — including a non-document provenance source —
        # folds onto that source and overwrites its `title`/`documentKind`. The
        # node then leaves `list_sources()` (`documentKind IS NULL`) and enters
        # the `documents` meter. Measured: `create_source(url,'web')` + a
        # `DocumentCreated` for a VARIANT of that url → ONE node
        # (`sourceKind='web'`, `documentKind='report'`, promoted title),
        # `list_sources()` 1 → 0. It is not a new RULE — the identically
        # spelled form already behaves this way on `main` (measured there) —
        # but a variant now reaches it, and `EventAPI.add_document(doc_id=…)`
        # takes a caller-supplied id. Whether promotion should also move
        # `sourceKind` to `'document'` is #9536's contract, not this fold's;
        # pinned by `test_document_id_that_canonicalises_onto_a_web_source`.
        # #15702 slice 2: resolve BOTH halves -- the immutable id the MERGE keys
        # on and the mutable ``url`` lookup property. A document's own id (`did`)
        # is already an opaque, caller-minted identity (`doc_<rel-path>` from
        # ``file_indexer.derive_document_id``, or the ULID ``_create_document``
        # mints), so it IS the id this record creates the node under; a stub that
        # got there first (an `extractedFrom` from a Point, whose mint has no
        # record to carry an id) is adopted by ITS id instead, so a replay can
        # never mint a second node beside the one the graph already has.
        _resolved, canonical, _, _ = _resolve_source_stub(
            self.g, did, document=True, restore_document=True,
        )
        did_url = _resolved.url
        # #16488: a DocumentCreated's record row keeps a free caller-supplied
        # `url` as the lookup property (record_projection's DocumentCreated arm
        # applies the same ownership guard). The graph fold must agree with it:
        # when the supplied URL belongs to ANOTHER Source (or one of its recovery
        # pins), the document's own id remains the address; otherwise the
        # supplied URL is the document's url on create. The existing-node
        # `coalesce` below still preserves a stored address on a re-write.
        supplied_url = ev.get("url")
        if (isinstance(supplied_url, str) and supplied_url and supplied_url != did
                and not _other_source_owns_url(
                    self.g, did, supplied_url, normalize_source_url(supplied_url))):
            did_url = supplied_url
            canonical = normalize_source_url(supplied_url)
        # ⛔ #15735 — a node that already owns this identity IS the identity, so
        # its id is the key.
        # ⛔ AND THE RESIDUAL IS STATED RATHER THAN PAPERED OVER (review, P0): a
        # FOLD-MINTED STUB (`_mint_source_stub`, which carries no record of its
        # own) can get here first, and it keys the node on its own derivation
        # while the record keys this `DocumentCreated`'s row on `did`. For that
        # ONE ordering — a Point's `extractedFrom=<doc url>` BEFORE the document
        # write — the live graph and a `rebuild_all` disagree about the node's
        # id, and `rebuild_all` (which folds this record in pass 1b, before pass
        # 2 mints the stub) is the authoritative shape.
        # ⛔ THE OBVIOUS REPAIR IS UNSOUND, and it was tried: an earlier cut of
        # this branch re-keyed the existing node to `did` whenever its id had the
        # derivation's SHAPE. An id's shape cannot prove "no record exists" —
        # `_upsert_source` mints the SAME derivation for an id-less
        # `SourceCreated`, whose record row IS keyed on it — so that re-key moved
        # the graph off the key the record and its `relation` rows already held:
        # the class this slice exists to remove, traded for a worse one. Reverted;
        # the divergence is DISCLOSED here and in the PR instead.
        doc_id = _resolved.id
        if not _writable_id(did_url) or not _writable_id(doc_id):
            _log_identity_skip("Document", did_url or doc_id,
                               "id/url (resolved MERGE key)")
            return
        # #8419 (D10 residual): the embedding derives from the SAME surface the
        # node actually HOLDS — `_searchText` — and never from `content`.
        #
        # `content` is not a graph property post-D10 (ONTOLOGY §4.4: the same
        # statement `REMOVE`s it and `_DOC_RETIRED_KEYS` denies it on write), so
        # `title + content` composed the vector from callers-supplied text that
        # was then DISCARDED: the vector was not reproducible from the node, and
        # the dense and sparse legs described different text (the `:Source` FTS
        # index is declared on `_searchText`, built from title+summary+topics).
        # Measured before this change: a document with `content='long body text'`
        # stored `_searchText='My doc'` while its vector encoded
        # `'My doc long body text'`; the same document via the #900 index path
        # (`suppress_embedding=True`) carried NO vector at all, and a
        # `--force-re-embed` run silently replaced the vector with the
        # `_searchText` one (a composition change attributed to the model in
        # #1349's T16 evidence).
        # ⛔ #8419's open question — whether the document fold should embed AT
        # ALL — is NOT decided here: `suppress_embedding` and the unconditional
        # call below are unchanged. Only the INPUT TEXT is reconciled.
        topics = ev.get("topics")
        summary = ev.get("summary")
        # _searchText computed only when the event carries meaningful text. ONE
        # computation, read by both the vector and the FTS surface (#8419), so
        # the two cannot drift apart again.
        has_text = bool(ev.get("title") or summary or topics)
        st = (_build_search_text(ev.get("title", ""), summary, topics)
              if has_text else None)
        # Epic #900 T3 cycle-19: the NEW index path carries a suppress flag in
        # the ev dict (suppress_embedding) — the doc path computes the call
        # UNCONDITIONALLY today (title is always present on new-path docs), an
        # undeclared prop + unbounded network call on every new-path write,
        # repair, and DocumentCreated REPLAY. The legacy branch is unchanged
        # (flag absent → compute as today, SC4).
        embedding = None
        # Re-cut resolution (#13290 × #13224) — NOT a side pick. This PR's
        # composition (`st`, the `_searchText` surface) and main's write bound
        # (`bounded=True`, the #13224 DERIVED-vector scope) are orthogonal and
        # both are load-bearing:
        #   * take main's side alone -> discards #8419's whole deliverable (the
        #     vector and the `_searchText` FTS leg must describe the SAME text);
        #   * take this PR's side alone -> silently restores an UNBOUNDED embedder
        #     wait on every document write, repair and `DocumentCreated` replay,
        #     which is the exact stall #13224/#13229 removed. Nothing in this
        #     PR's test set would red on that loss, because this PR replaced the
        #     code path, so no test on either side pins `bounded` on `st`.
        # #13626: NOT AT ALL ONCE THE RECORD OWNS THE `document` VECTOR — unless the `source`
        # half still wants one (#13854 below). This fold still writes the `:Source` ROW — the
        # vector is omitted only when BOTH halves answer stop — because the `:Source` node is
        # the document's identity and `set_embedding_clause`'s preserve-on-null leaves a stored
        # vector alone. The conjunct sits in the TEST rather than around the block so the write-stop
        # is the encode itself, the same shape `_upsert_subject` / `_upsert_object` use.
        # ⛔ AND IT ASKS THE `:Source` HALF TOO (#13854 review). ONE `:Source` vector serves
        # both halves of the node, and `LABEL_SERVED` splits those halves on `document_kind`
        # — so a node this fold writes need not belong to the `document` population at all.
        # `_update_entity`'s `:Source` arm and `hosted_backup.restore_graph` therefore retire
        # the vector only when BOTH `document` and `source` answer stop; asking `document`
        # alone here wrote NO vector when the `document` half was covered but the `source`
        # half was not, i.e. the "vector in neither store" state (#11395) the conservative
        # arm exists to forbid.
        _text_ready = bool(not ev.get("suppress_embedding") and st and st.strip())
        # ⛔ TWO ARMS, NOT ONE `or`, AND SIBLING `if`s, NOT `if`/`elif`. The suppression in each
        # test is load-bearing, and the census (`…strip_graph_entity_vectors.py::_asks_the_gate`)
        # is why these are two tests: it reads gate calls as `and` CONJUNCTS (an `or` test is
        # "masked", so the fold would count as still emitting) and it SKIPS an `if` whose
        # `orelse` STORES — which an `elif` is, so the `document` ask went uncredited (#13854
        # review C1, measured False at `9550359714`). The 2nd arm runs only if the 1st did not
        # STORE (the flag), so a document write still pays exactly ONE encode — an `embedding is
        # None` guard would re-enter it on `#5008`'s refusal and meter the decline twice
        # (#13854 review P3).
        # ⛔ AND THE SEAM (#13447) IS SPELLED INLINE IN THIS FUNCTION, NOT THROUGH A MODULE HELPER.
        # The TEXT is `st` (`_build_search_text(title, summary, topics)`), and it is ALSO the
        # record's text: `#13412` LANDED in main and the seam's `DocumentCreated` rule CALLS
        # `_upsert_document` itself (`derived_embedding._document_embedding_parts`), so the record
        # column and this fold compose ONE string and the text-keyed memo serves the second leg at
        # zero model calls. The CALL has to sit in THIS function's body: the `#5008` seam census
        # (`test_dod_5090_probe`) and `tortoise.embed_writer_register`'s seam-CALL population
        # attribute an encode to the writer that PERFORMS it, so a shared `_encode_document_mirror`
        # helper made this fold read as a writer that embeds OUTSIDE the gate — the `#13826` CI
        # reds in `test (b)`, `(c)` and `(e)` (`test_11641_runtime_vector_label`,
        # `test_dod_5090_probe`).
        # `#5008` (an identifier-only text earns no vector) and `#13224`'s `bounded=True` live inside
        # `derived_embedding.encode` / its `encode_for_row` primitive, so each arm gets the same
        # refusals by construction rather than by a second copy here.
        _vector_written = False
        #: Did an arm actually ATTEMPT an encode? The stale-vector guard below is
        #: gated on this rather than on `embedding is None`, and the difference is
        #: `#13610`: on the record-owns-the-vector arm no encode is attempted and
        #: `embedding` stays None by design, so a guard reading the value alone
        #: would delete a graph copy that decision says to leave alone ("retires
        #: the WRITE, not the property").
        _encode_attempted = False
        if _text_ready and _derived_mirror_required("document"):
            _encode_attempted = True
            try:
                from tortoise import derived_embedding
                embedding = derived_embedding.encode(
                    st, self.required_embedding_dim, bounded=True)
            except Exception:
                pass
            _vector_written = True
        if _text_ready and not _vector_written and _derived_mirror_required("source"):
            _encode_attempted = True
            try:
                from tortoise import derived_embedding
                embedding = derived_embedding.encode(
                    st, self.required_embedding_dim, bounded=True)
            except Exception:
                pass
        # ── #13451: the STALE-vector guard ──
        # The clause at the bottom of the SET list below preserves a stored vector
        # against a NULL incoming one, which is right for a re-write that leaves the
        # text alone and WRONG for one that moves it: a bounded decline inside a cold
        # window would leave this row holding a vector for `_searchText` it no longer
        # carries, and `backfill_embeddings.py`'s NULL-only arm (`embedding IS NULL`)
        # can never collect it — the repair §17.2 names as the reconciliation would
        # read CLEAN over a live divergence (#13451). So when an encode was attempted,
        # produced nothing, and the text this vector was encoded from is MOVING, clear
        # it: NULL is the one state the shipped repair does collect.
        # ⛔ The predicate needs no `$st IS NOT NULL` guard of its own: the reachability
        # of this block IS that guard, because `_encode_attempted` is only set by an arm
        # whose test includes `_text_ready` (a truthy `st`). A re-emit carrying no text
        # never gets here, and `coalesce($st, s._searchText, s.title)` would have kept the
        # stored text anyway — pinned by the text-less arm of the "does NOT move" test.
        # ⚠️ THE COST of that coupling: `suppress_embedding` (the #900 index path) also
        # makes `_text_ready` False, yet the MERGE below STILL rewrites `_searchText` — so
        # a suppressed re-index of a row an earlier sweep embedded keeps a vector for the
        # old text. That arm is #15945 (the fold is meant to leave the row vectorless and
        # let the sweep produce the vector: see `graph-scripts/backfill_embeddings.py`).
        # ⛔ AND COMPARE AGAINST THE EXPRESSION THE REPAIR READS, not the raw property:
        # `backfill_embeddings.py`'s Document surface embeds `coalesce(n._searchText,
        # n.title)`. BOTH halves of the two-sided coalesce below are load-bearing, and a
        # "simplification" loses a real case in each direction (both measured on the
        # embedded lane, #15942 review):
        #   * `$st <> s._searchText` is NULL-FALSY against a NULL property, so on a PRE-#125
        #     `:Source` (`_searchText` NULL, vector encoded from the title) a re-write that
        #     MOVES the title would NOT clear — the stale vector survives, which is
        #     #13451's false PASS. The `coalesce(s._searchText, s.title, '')` right-hand
        #     side is what makes that move visible;
        #   * `coalesce($st, '') <> coalesce(s._searchText, '')` — the form this replaced —
        #     compares against the raw property, so a SAME-title re-write on that row reads
        #     as a move (`'Doc' <> ''`) and clears a vector that still describes the row.
        # The two-sided form therefore clears exactly when the text the repair would read
        # has changed, in both directions. The reachability of this block guarantees `$st`
        # is truthy (see above), so the post-write text is `$st` and the right-hand side is
        # the text BEFORE the write.
        if _encode_attempted:
            clear_stale_embedding(
                self.g, "(s:Source {url:$id})", "s", {"id": did, "st": st},
                embedding,
                moved="coalesce($st, s._searchText, s.title) "
                      "<> coalesce(s._searchText, s.title, '')")
        # #125 capture fields — use ev.get(field) with NO default so None →
        # Cypher null, letting coalesce fall through to existing on partial
        # updates. CRITICAL: "" is non-null in Cypher — coalesce("", d.f, ...)
        # returns "" and WIPES existing. Never use "" defaults in SET clauses.
        sid = ev.get("session_id")
        eid = ev.get("event_id")
        # #133: needs_extraction — explicit signal for --upgrade-all discovery.
        # coalesce-null sentinel: None default so partial updates preserve.
        nx = ev.get("needs_extraction")
        # #5140 P1: the clause below DROPS a demotion instead of applying it
        # (see its comment — the same statement is the replay fold, so it must
        # stay total). Dropping a value the caller supplied in silence is the
        # #2795 "a declaration rots into a mystery" class, so name it. The read
        # is gated on the ONLY demoting value, so the fingerprint path pays
        # nothing: `document_kind` is `'transcript'` on ~no document write.
        if ev.get("document_kind") == "transcript":
            # ⛔ EVERY node the MERGE can reach, through the ONE reader — not
            # `rows[0]` of an inline query. A first-row read here reproduced the
            # very defect review cycle 4 removed from the guard: with a
            # non-metered sibling listed first the advisory went missing, so a
            # dropped demotion went back to being silent (#5140 cycle 5).
            from tortoise.quota import is_metered_document_kind, stored_source_document_kinds
            _metered_dks = [k for k in stored_source_document_kinds(self.g, did)
                            if is_metered_document_kind(k)]
            if _metered_dks:
                logger.warning(
                    "#5140: `document_kind='transcript'` on %s DROPPED — the "
                    "node is a metered document (documentKind=%r) and its "
                    "genre cannot be demoted out of the `documents` cap. "
                    "Delete the document and re-ingest it if it really is a "
                    "transcript.", did, _metered_dks[0])
        # #5422: the document's contentHash — the version anchor on the
        # extraction path. None (absent key, or a metadata-only re-emit) is
        # the preserve sentinel: the clause below must never clear an anchor
        # a prior write established, so a hash-less DocumentCreated is a
        # no-op on it (the same back-compat shape #5256's anchor reader and
        # the corpus index path already depend on). BOTH spellings are read:
        # the journal contract is snake_case (§4.3, matching every sibling
        # field on this event) while hand-written JSONL and older producers
        # may carry camelCase, and either must land on the node rather than
        # one of them silently no-opping the anchor.
        _ch_snake = ev.get("content_hash")
        ch = _ch_snake if _ch_snake is not None else ev.get("contentHash")
        # #8419: `_searchText` was computed with the embedding above (ONE
        # surface, read twice) — see the block before the `#125` fields.
        # #167: sourcePath — coalesce-null sentinel (no "" default) so
        # partial updates preserve existing value
        sp = ev.get("source_path")
        # #4524: the embedded engine's ``vecf32`` overwrite hazard (#4457).
        # This one is a plain MERGE + SET list (no ON CREATE/ON MATCH), so the
        # conditional REMOVE rides in the SAME atomic query exactly as
        # _upsert_point_props does — emitted only when a new embedding is being
        # written, so the ``ELSE s.embedding`` preserve branch is untouched.
        # #5026/D10: the node is the document ``:Source`` (retired ``:Document``),
        # so the REMOVE and the SET list both bind ``s``.
        _dk_eff = ev.get("document_kind")
        if _dk_eff is None:
            _dk_eff = ev.get("documentKind")
        _doc_gcid = self._resolve_live_kind_concept_id(
            _dk_eff,
            table="document",
            explicit_id=ev.get("genreConceptId") or ev.get("genre_concept_id"),
            fallback_to_other=False,
        )
        from tortoise.skos_kind_resolver import explicit_type_ids

        _doc_kcid = self._resolve_live_kind_concept_id(
            "document",
            table="source",
            explicit_id=explicit_type_ids(ev, ev.get("_skos_inferred")).get("kind"),
            fallback_to_other=False,
        )
        _doc_res = self.g.query(
            "MERGE (s:Source {id:$id}) " + clear_then_set_prefix("s") +
            # #15702 slice 2: `url` is a LOOKUP property, written on CREATE and
            # never moved by a re-write (a rename is the one write that DOES move
            # it, and it must not be undone by the next metadata re-emit).
            "SET s.url=coalesce(s.url, $url), "
            # S0a/S0b (#5012/#5053) identity, parity with `_upsert_source`'s
            # clauses (#5140 finding 12): without them this node is INVISIBLE
            # to the shared resolver, so the SAME identity in the other ORDER
            # still minted a second `:Source` — a `DocumentCreated` on a URL
            # variant, then `create_source` on the plain url, produced two
            # nodes because `resolve_source_key` had no `canonicalUrl` to match
            # on (measured). `coalesce` = never overwrite a stored identity.
            "    s.canonicalUrl=coalesce(s.canonicalUrl, $cu), "
            "    s.urlAliases=CASE WHEN $raw_url IN coalesce(s.urlAliases, []) "
            "        THEN coalesce(s.urlAliases, []) "
            "        ELSE coalesce(s.urlAliases, []) + [$raw_url] END, "
            # ⛔ `_searchText` is written BEFORE `s.title` (#8870): its
            # last-resort fallback READS `s.title`, and on the server engine a
            # same-clause read observes the value an earlier item just wrote.
            # With this item below the title write, a text-less re-emit fell
            # back to the title THAT SAME WRITE had just installed
            # (`'https://example.test/doc-title2'`) on the server engine while
            # the embedded engine fell back to the stored `'stub title'` — one
            # clause, two answers, decided by the backend. Above the title
            # write, both engines use the stored title.
            "    s._searchText=coalesce($st, s._searchText, s.title), "
            "    s.title=coalesce($title, s.title), "
            # #5082 (ONTOLOGY §4.6 + #5013 Q2): a document IS a `:Source`, and
            # §4.6 marks `sourceKind` REQUIRED (✅) on every `:Source` — it is
            # the TYPE axis, distinct from `documentKind`'s genre axis (§4.4:
            # "`documentKind` is not `sourceKind` … neither absorbs the
            # other"). This writer wrote none, so a document node carried
            # `sourceKind = NULL` — a declared-but-unwritten REQUIRED field —
            # while the sibling mint path `_mint_source_stub`
            # (`projection/edges.py`) already defaults any non-`session:` url
            # to exactly `'document'`: two writers of one node, disagreeing on
            # a REQUIRED field. `'document'` is the registered §5 vocabulary
            # term and `SOURCE_KIND_DEFAULTS` registers it NEUTRAL, so no
            # credibility inheritance moves (#398).
            # SET-ON-CREATE-ONLY via `coalesce`: #398's never-overwrite
            # contract — a node that already carries an authoritative
            # `sourceKind` (a stub, a connector Source, a session Source)
            # keeps it, and a partial re-write cannot change it. Order keeps
            # `s.kindConceptId` reading pre-write `s.sourceKind` (server SET).
            "    s.kindConceptId=coalesce(s.kindConceptId, "
            "        CASE WHEN coalesce(s.sourceKind, '') IN ['', $sk] THEN $kcid END), "
            "    s.sourceKind=CASE WHEN s.sourceKind = '' THEN 'document' "
            "        ELSE coalesce(s.sourceKind, 'document') END, "
            # #5422: the document :Source's version anchor (ONTOLOGY §4.6 —
            # the hash names a version, identity is `url`). Gated so a write
            # that CARRIES no hash ($ch IS NULL) or an EMPTY one ($ch = '' —
            # the spelling `_mint_source_stub`/`_materialize_session_source`/
            # `hosted_api` use for "no hash") PRESERVES the stored value: a
            # metadata-only re-emit and the #900 index path's `_doc_write`
            # cannot un-anchor a document. An empty STORED hash (a
            # `_mint_source_stub` stub, or a pre-#5422 document node) is
            # COMPLETED by a real hash; a DIFFERING hash REPLACES it on the
            # SAME node (never a second `:Source`).
            # `version` advances with the hash exactly as §4.6 specifies
            # ("1 at creation, +1 on each content-hash change") and exactly
            # as `_upsert_source` does — so the pair is never half-written,
            # and because the gate can only move the hash to a value it does
            # not already hold, running BOTH folds over one url cannot
            # double-bump (the second sees stored == $ch).
            # ⛔ ORDER IS LOAD-BEARING (#8870, #7362 class). TWO ENGINES READ A
            # `SET` LIST DIFFERENTLY and only ONE order is correct on BOTH:
            #   * a SERVER engine (falkordb/falkordb:6.0.1 — the production
            #     `TORTOISE_DB_URI` backend) applies the items LEFT TO RIGHT,
            #     each item seeing what the EARLIER ones just wrote. Writing
            #     `contentHash` first made this clause's own
            #     `s.contentHash <> $ch` guard read the hash the clause had
            #     just installed — always false — so the ordinal froze at its
            #     first value (`['sha-v2', 1]`, measured).
            #   * the EMBEDDED engine (falkordblite, the carve-out lane) and
            #     falkordb-server v4.20.6 (the CI docker lane) evaluate every
            #     right-hand side against the PRE-write record, so the order is
            #     a no-op there — which is WHY a green CI lane was never
            #     evidence about production. MEASURED 2026-10-18, same
            #     statement + node: 6.0.1 gives `['sha2', 1]` (hash first) vs
            #     `['sha2', 2]` (version first); v4.20.6 and embedded give 2
            #     either way.
            # `version` therefore goes FIRST — that one order is correct on
            # both engines — and, generally, every SET item whose expression
            # READS `s.contentHash` must precede the item that WRITES it
            # (pinned order-only and engine-independently by
            # `tests/test_source_version_set_order_7362.py`). Pinned
            # behaviourally here by
            # `test_document_version_counter_advances_with_the_hash`.
            "    s.version=CASE "
            "        WHEN $ch IS NULL OR $ch = '' THEN coalesce(s.version, 1) "
            "        WHEN s.contentHash IS NULL OR s.contentHash = '' "
            "             OR s.contentHash <> $ch "
            "             THEN coalesce(s.version, 0) + 1 "
            "        ELSE coalesce(s.version, 1) END, "
            "    s.contentHash=CASE "
            "        WHEN $ch IS NULL OR $ch = '' THEN s.contentHash "
            "        WHEN s.contentHash IS NULL OR s.contentHash = '' "
            "             OR s.contentHash <> $ch THEN $ch "
            "        ELSE s.contentHash END, "
            # ⛔ #5140/#8870 order: `s.genreConceptId` reads `s.documentKind`, so it
            # MUST precede the `s.documentKind` write below (left-to-right SET on
            # FalkorDB server) to honor the same metered-genre demotion guard.
            "    s.genreConceptId=CASE "
            "        WHEN s.documentKind IS NOT NULL "
            "             AND s.documentKind <> 'transcript' "
            "             AND $dk = 'transcript' "
            "        THEN s.genreConceptId "
            "        ELSE coalesce($gcid, s.genreConceptId) END, "
            # D10 B3 (adversarial): the three-argument coalesce gives a
            # document node a NON-NULL kind on CREATE. `$dk` is Cypher null
            # for an explicit `document_kind: null` (ingest's YAML `type:`
            # decodes to None; `EventAPI.add_document(document_kind=None)`; a
            # null field in a replayed JSONL line) AND for an omitted key, so
            # the old two-argument form left `documentKind` NULL on CREATE —
            # and the documents meter (`documentKind IS NOT NULL`) then read
            # 0, letting the document escape the cap. The trailing `''` is the
            # SAME non-null CREATE default the sibling clauses already use
            # (topics/summary/sessionId/eventId/needs_extraction); on a
            # re-write that OMITS the kind the middle term preserves the
            # stored value (#125 coalesce semantics).
            #
            # ⛔ #5140 P1 (review cycle 2): this clause is what made the
            # `documents` meter escapable from THIS writer too. `documentKind`
            # is the METER key (`quota.DOCUMENT_METER_PREDICATE`), and the
            # plain coalesce OVERWROTE an existing document's genre with
            # whatever `$dk` carried — `EventAPI.add_document(<doc id>,
            # document_kind='transcript')` and `_doc_write(frontmatter
            # type='transcript', <doc id>)` (the `/v1/index/docs`
            # re-index path) both demoted a metered document to `transcript`
            # and dropped it out of the cap: MEASURED, 3 seeded documents,
            # meter 3 -> 2 -> 1, one call each. A metered document therefore
            # KEEPS its genre: `$dk` may ADD a kind where none is stored, and
            # RETARGET one metered genre to another (report -> brief — both
            # are counted), but it cannot move the node out of the metered
            # class. Enforced in THIS clause rather than in the Python caller
            # because the same statement is the REPLAY fold: a journal that
            # already holds a pre-guard demotion must re-materialise to the
            # metered genre, not abort the rebuild (a raise here would make
            # `rebuild_all` fail on an existing log). The PRODUCERS that take a
            # genre from a TENANT (`EventAPI.add_document`, `_doc_write`)
            # REFUSE BEFORE the journal append
            # (`quota.refuse_document_writer_demotion`), and the two `:Source`
            # surfaces (`create_source`/`update_entity`) raise
            # (`sdk._refuse_document_kind_demotion`) — neither is replay, and a
            # silent no-op would leave the caller believing it wrote. So a LIVE
            # write reaches this CASE only when nothing metered is stored.
            "    s.documentKind=CASE "
            "        WHEN s.documentKind IS NOT NULL "
            "             AND s.documentKind <> 'transcript' "
            "             AND $dk = 'transcript' "
            "        THEN s.documentKind "
            "        ELSE coalesce($dk, s.documentKind, '') END, "
            "    s.format=coalesce($fmt, s.format), "
            "    s.topics=coalesce($topics, s.topics, []), "
            "    s.summary=coalesce($summary, s.summary, ''), "
            "    s.sessionId=coalesce($sid, s.sessionId, ''), "
            "    s.eventId=coalesce($eid, s.eventId, ''), "
            "    s.needs_extraction=coalesce($nx, s.needs_extraction, false), "
            "    s.sourcePath=coalesce($sp, s.sourcePath), "
            "    s.ingestedAt=coalesce(s.ingestedAt, $now), "
            "    " + set_embedding_clause("s") + ", "
            "    s.updatedAt=$now "
            # D10 B6 (fourth door, review round 3): the retired fields must be
            # SCRUBBED on promotion, not merely refused on write. A PRE-RULING
            # node can still carry `content`/`objectKind` — the write paths no
            # longer produce one (ruling B on #3998 refuses them on EVERY
            # `:Source`), but legacy and raw-Cypher nodes do — and a document
            # creator MERGEs onto that SAME node by `url`, inheriting the
            # retired values live AND on replay. The deny-sets above (and in
            # `_upsert_source`) stop NEW writes; this REMOVE clears an
            # INHERITED one.
            # ⛔ GENERATED from the ONE registry (#5135) rather than spelled
            # again: the previous hand-written literal was a fourth copy of
            # the retirement, so a member added to `_DOC_RETIRED_KEYS` would
            # not have been scrubbed here.
            "REMOVE " + ", ".join(
                f"s.{k}" for k in sorted(self._DOC_RETIRED_KEYS)) + " "
            "RETURN s.kindConceptId, s.genreConceptId",
            params={"id": doc_id, "url": did_url,
                    "title": ev.get("title", did),
                    # S0a/S0b: the identity form and the RAW spelling this
                    # record named (the alias set `_upsert_source` keeps), from
                    # the event's own id — deterministic on replay.
                    "cu": canonical,
                    # `_resolved.alias`, not the raw id: an identity is not a
                    # spelling (see `source_identity.SourceKey.alias`).
                    "raw_url": _resolved.alias,
                    # NO "" default here: a present null and an omitted key
                    # both stay Cypher null and fall to the third coalesce
                    # term ("") only on CREATE, so a partial re-write cannot
                    # wipe the stored kind (see the clause comment above).
                    "dk": _dk_eff,
                    "sk": "document", "kcid": _doc_kcid,
                    "gcid": _doc_gcid,
                    "fmt": ev.get("format", "markdown"),
                    "topics": topics, "summary": summary, "sid": sid,
                    "eid": eid, "nx": nx, "st": st, "sp": sp,
                    "ch": ch,
                    "embedding": embedding,
                    "now": _now_iso()},
        )
        _doc_rows = getattr(_doc_res, "result_set", None) or ()
        _eff_kcid = _doc_rows[0][0] if _doc_rows and _doc_rows[0] else _doc_kcid
        _eff_gcid = _doc_rows[0][1] if _doc_rows and _doc_rows[0] else _doc_gcid
        self._sync_entity_kind_concept_edges(
            "Source", "id", doc_id,
            supplied=ev, inferred=ev.get("_skos_inferred"),
            kind_concept_id=_eff_kcid if isinstance(_eff_kcid, str) and _eff_kcid.strip() else None,
            genre_concept_id=_eff_gcid if isinstance(_eff_gcid, str) and _eff_gcid.strip() else None,
        )
        # #228: persist arbitrary caller-supplied props (before edge wiring
        # so that extra props land on the Source node regardless of edge
        # success). D10 retired keys (content/doc_status/objectKind) are denied
        # here — the fixed clause above already covers every other doc key.
        # ⚠️ The skip-set reached by this call is the FULL
        # `_SOURCE_HANDLED | _DOC_PASSTHROUGH_HANDLED | _DOC_RETIRED_KEYS`
        # reserve, not only the retired keys: server-managed keys such as
        # `version` and `ingestedAt` are owned by the fixed clause (version is
        # the §4.6 ordinal — 1 at creation, +1 on a content-hash change — and
        # advances off `content_hash`, never off the caller), so a caller-
        # supplied `version=` / `ingestedAt=` on a `DocumentCreated` is DROPPED
        # rather than persisted verbatim. `documentKind` is skipped for the
        # same reason (#5140 finding 7): the fixed clause above owns it. That is
        # deliberate, and it is why this call needs no `allow_keys` closed set
        # (#228).
        #
        # ⛔ This call passes NO `allow_keys` DELIBERATELY: `test_create_document_
        # persists_arbitrary_props` (#228) pins the document route as a caller
        # passthrough. It is therefore NOT the same contract as `_upsert_source`
        # (which passes `_SOURCE_EXTRA_PROPS`), and the disagreement between the
        # two is resolved on the READ side, where #3998/D30 is authoritative:
        # every read path filters through `_SOURCE_NODE_PROP_NAMES` — including
        # the ROOT bag, which used to bypass it (#5196, P1).
        self._persist_extra_props(
            "MATCH (n:Source {id: $id})", {"id": doc_id},
            ev,
            self._SOURCE_HANDLED
            | self._DOC_PASSTHROUGH_HANDLED
            # The retirement is the ONE registry, unioned HERE at call time
            # (#5135): `_DOC_PASSTHROUGH_HANDLED` deliberately carries no
            # copy, so a member added to the registry is denied without a
            # second edit.
            | self._DOC_RETIRED_KEYS,
        )
        # #205 — wire references edge (Source → document Source) for provenance
        # chain. D10: only when the corpus Source is DISTINCT from the document
        # node; the legacy fallback (no source_url) would otherwise be a
        # degenerate self-loop. The index path always passes the corpus
        # `source_url`, so the index-completeness gate's `edge` clause holds.
        # The legacy no-`source_url` path (every `tortoise/ingest.py` site)
        # therefore mints NO `references` hop — the document node IS the
        # Source — and `get_provenance_chain` serves that path from the
        # `extractedFrom` target itself (ONTOLOGY §3.4 layering truncated at
        # its first hop), so the chain still resolves.
        ref = ev.get("source_url")
        if ref and ref != did_url:
            # "Document" is the RELATION's spelling, not a node label: D10 retired
            # `:Document` and the writer remaps it onto `:Source` for identity, but it is
            # what marks this link a DERIVATION — and only a derivation link takes the
            # `sourceVersion` anchor (#5199, STORAGE-ARCHITECTURE.md 9.6). Switching this
            # to "Source" keeps the edge and silently drops the anchor.
            self.link_source_to_entity(ref, did_url, "Document", document_id=doc_id)
        # #125 — aboutSubject edges when about_entities present (Task 1
        # self-contained: label-agnostic generalization lives in edges.py)
        about = ev.get("about_entities") or []
        if about:
            for ent in about:
                self._create_about_edges(did, ent)

    def _upsert_event(self, event: dict, *, guard: bool = False,
                      guard_source_file: str | None = None,
                      _source_keys: list[str] | None = None,
                      _wrote: list[bool] | None = None,
                      _rejected: list[bool] | None = None) -> "tuple[str, bool] | None":  # noqa: UP037
        """MERGE Event node with all ONTOLOGY §3.1 properties.

        Handles both nested ({type:EventRecorded, event:{eventId:...}}) and
        flat (eventId at top level) formats transparently.

        Auto-creates structural edges:
          - (Subject)-[:performs]->(Event) from event.subject
          - (Event)-[:produces]->(Object) from event.object
          - (Event)-[:access]->(Object) from event.uses (list or single; the
            `uses` alias maps onto `access(read)`, #15674)
          - (Subject)-[:participatesIn]->(Event) from event.participants,
            falling back to event.subject when no explicit participants (#212)

        Epic #900 T3 extension (§4.2 meeting collision rule, cycle-12/13/
        17/18): when ``guard=True`` (the NEW meeting branch's call), the
        eventId write implements the dialect-verified THREE-STATEMENT
        construction — (1) MERGE candidate ON CREATE SET (creates if absent,
        no-op if present); (2) guarded classification ``MATCH ... WHERE
        e.eventKind='meeting' AND e.source_file = $sf`` — HIT = the eventId
        is OURS → in-place update; MISS = taken by a DIFFERENT-source
        meeting → GUARD-REJECTED → (3) suffix follow-up MERGE on
        ``<candidate>-<sha256(source_file)[:8]>`` (per-file-deterministic ⇒
        concurrent writers converge; [:12]/[:16] capped escalation on a
        suffixed-id collision — never a silent clobber). Returns
        ``(resolved_event_id, guard_rejected)``; the caller's wiring, journal
        emission and counter attribution bind to the RESOLVED id.

        Unparameterized calls (legacy ingest_corpus, rebuild replay) execute
        the plain MERGE path byte-identically (SC4) and return None.

        ⛔ ``_wrote`` EXISTS BECAUSE THIS RETURN VALUE CANNOT SAY IT (#12943
        review cycle 6, P1). The plain path returns ``None`` AFTER
        ``_event_plain_merge`` has written, so ``None`` means both "no statement
        was issued" (the unwritable-`eventId` guard below) and "the Event MERGEd,
        plain path". A caller that treated a falsy return as "nothing landed"
        therefore skipped counting EVERY landed event. This list is the same
        convention ``FalkorProjection._apply_event`` already threads: a caller
        passes ``[True]`` and any guard that issues nothing sets it to ``False``.
        """
        inner = event.get("event", event)  # unwrap nested format
        eid = inner.get("id") or inner.get("eventId")
        # #7369/#15734: `eid` is the MERGE KEY (`MERGE (e:Event {id:$eid})`);
        # `eventId` is written beside it as the mirrored read alias.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(eid):
            _log_identity_skip("Event", eid, "id (MERGE key)")
            if _wrote is not None:
                _wrote[0] = False     # no MERGE key ⇒ no statement
            return
        # Embedding: the journaled EventRecorded payload carries the live
        # value (epic #900 cycle-18/19 — the sanctioned replay carrier for the
        # session heal); consume inner["embedding"] when present. Otherwise
        # compute from event content (legacy path, #7845) — EXCEPT meetings
        # (cycle-16: the meeting branch suppresses the unconditional
        # computation — no subject/object ⇒ a junk vector + an undeclared
        # network call on every meeting write/repair/replay; e.embedding stays
        # NULL).
        embedding = inner.get("embedding")
        #: Did this fold TRY to derive a vector (as opposed to ``#13610``'s
        #: record-owns-the-vector arm, which deliberately derives none)? The
        #: stale-vector guard in `_event_plain_merge` is gated on this, not on
        #: ``embedding is None``, because that arm must leave a stored vector on
        #: the node untouched ("retires the WRITE, not the property").
        _encode_attempted = False
        if embedding is None and inner.get("eventKind") != "meeting":
            # Stored vecf32 (#244): the QUERY param must be cast (a plain-list
            # param is rejected there), and the STORED side goes through the
            # typed write seam so every server-owned vector has the shape every
            # other writer produces. Event has NO vector index — the only vector
            # index is on Point (#8429 is Point-scoped) — so the Event dense leg
            # is always the brute-force scan, where #8316 normalises a
            # right-width stored List at the READ boundary and #8430 drops a
            # value that boundary cannot read (a wrong-width or non-numeric
            # List) instead of aborting the MATCH. Align with the Point pattern.
            event_content = " ".join(filter(None, [
                inner.get("subject", ""),
                inner.get("eventKind", ""),
                inner.get("object", ""),
            ]))
            # #13626: the DERIVED half of this fold's write-stop. The carried half
            # (`inner["embedding"]`, the journal's replay carrier) is gated where it is
            # actually stored — `_event_plain_merge`, which is declared as a writer of
            # `:Event` in its own right — so one ask covers the payload and this conjunct
            # covers the encode. `mirror_required("event")` answering False means the
            # record proved it holds this label's vectors, so a second copy on the graph
            # is rent and `e.embedding` stays as it was (`set_embedding_clause`'s
            # preserve-on-null); the ROW is written either way.
            if event_content.strip() and _derived_mirror_required("event"):
                _encode_attempted = True
                # #5008: through the EMBED gate — an identifier-only text earns no vector.
                try:
                    # ⛔ THE SEAM (#13447) — see `_upsert_subject`. The text is
                    # this fold's own `" ".join(filter(None, [...]))`, which is
                    # byte-identical to the record's `EventRecorded` rule, so a
                    # live event write dedupes (1 model call, measured).
                    from tortoise import derived_embedding
                    # #13224: DERIVED vector — see `_upsert_subject` for the scope.
                    embedding = derived_embedding.encode(
                        event_content, self.required_embedding_dim, bounded=True)
                except Exception:
                    pass
        _event_kind = inner.get("eventKind")
        if inner.get("eventKind") is None:
            # #16297 review 2: a re-emit of an EXISTING measurement Event that
            # OMITS `eventKind` must not strip `measurement` — the reading
            # immutability gate keys on it, so stripping it would unlock a
            # subsequent ordinary-Event value overwrite. Read the stored kind
            # once; the fixed "" default still applies to a fresh node or a
            # non-reading kind, and a read failure degrades to that default
            # rather than aborting the fold.
            # #16297 review 3: an explicit `eventKind: None` is the SAME
            # silence as an absent key (matching `_journal_event_value_state`),
            # and EVERY row the OR probe returns is scanned — a legacy
            # eventId-only node and a canonical id node can both match, and
            # `measurement` on ANY of them is preserved. Read through
            # `_ro_query` (test doubles fall back to `query`).
            try:
                _stored_rows = self._ro_query(
                    "MATCH (e:Event) WHERE e.id = $id OR e.eventId = $id "
                    "RETURN e.eventKind", params={"id": eid}).result_set
                _stored_kind = (
                    "measurement"
                    if any(row and row[0] == "measurement"
                           for row in _stored_rows)
                    else None)
            except Exception:  # noqa: BLE001, RUF100
                _stored_kind = None
            _event_kind = "measurement" if _stored_kind == "measurement" else ""
        props = {
            "id": eid,  # ensure Event node has id for edge matching (#122)
            # ⛔ #15734 — `id` is the Event's CANONICAL identity and `eventId`
            # is its mirrored read alias; the two are written together on
            # EVERY arm of this fold so no `:Event` can exist with only one of
            # them. Before this, the plain path happened to agree (the MERGE
            # key was `eventId`, so the pattern supplied it and `id` came from
            # this dict) while the guard's SUFFIX branch did not — see
            # `_event_guarded_merge`.
            "eventId": eid,
            # ⛔ ONE IDIOM FOR ALL SEVEN DEFAULTS: `_or_absent(inner.get(k), d)`.
            # It exists because BOTH simpler spellings were measured wrong here,
            # in opposite directions (#9721 review cycles 2 and 9; also keeps
            # #13451's guarantee that `eventKind`/`subject`/`object` never
            # drop to Cypher NULL on explicit `None`):
            #   * `inner.get(k, d)` fires its default on an ABSENT key only, so a
            #     producer sending an explicit `null` put `None` in the map and
            #     `SET e += $props` REMOVED the property — while the journaled
            #     record landed as `NULL` in BOTH cases. One shape the record
            #     calls silence produced two different live nodes, the
            #     absent-vs-present-null split #9572/`#7936` removed for
            #     `:Subject`.
            #   * `value or d` fixes that but over-corrects: `""` is falsy, so it
            #     coerced an explicit EMPTY `classificationLevel`/`format` to
            #     `'internal'`/`'jsonl'` while the record stored `''` — a STATED
            #     value, not silence — recreating the same divergence one shape
            #     over.
            # `_or_absent` treats `None` — and only `None` — as silence, which is
            # the #9572/`#7936` rule the record→cache fill in
            # `cache_projection.FOLD_ON_CREATE_DEFAULTS` depends on. ⛔ Do NOT
            # "simplify" any of these seven back to either spelling.
            "eventKind": _or_absent(_event_kind, ""),
            "subject": _or_absent(inner.get("subject"), ""),
            "object": _or_absent(inner.get("object"), ""),
            "startedAt": _or_absent(inner.get("startedAt"), ""),
            "endedAt": inner.get("endedAt"),
            "parentEvent": inner.get("parentEvent"),
            "participants": _or_absent(inner.get("participants"), []),
            "classificationLevel": _or_absent(
                inner.get("classificationLevel"), "internal"),
            "format": _or_absent(inner.get("format"), "jsonl"),
        }
        _ev_kind = inner.get("eventKind")
        _ev_kcid = self._resolve_live_kind_concept_id(
            _ev_kind,
            table="event",
            explicit_id=inner.get("kindConceptId") or inner.get("kind_concept_id"),
            fallback_to_other=False,
        )
        if isinstance(_ev_kcid, str) and _ev_kcid.strip():
            props["kindConceptId"] = _ev_kcid
        if not guard:
            # ── PLAIN path — legacy/replay calls, byte-identical (SC4) ──
            # #5140: the record's OWN instant, for the document `:Source` this
            # fold can mint (§4.6 marks `ingestedAt` REQUIRED). It rides the
            # RECORD, not the nested payload — ``EventAPI._emit`` stamps ``ts``
            # on every line IT writes — so a replay reads the value the live
            # write recorded instead of re-stamping a replay clock (#5024's
            # rule for `updatedAt`, applied to the same slot).
            _merged = self._event_plain_merge(
                eid, props, embedding, inner,
                record_ts=event.get("ts"),
                encode_attempted=_encode_attempted,
            )
            if _merged is False:
                if _rejected is not None:
                    _rejected[0] = True
                return None
            self._sync_entity_kind_concept_edges(
                "Event", "id", eid, kind_concept_id=_ev_kcid,
                supplied=inner, inferred=event.get("_skos_inferred"),
            )
            # #388: connector Source materialization at the choke point (all
            # connector events flow here via proj.apply; the guarded meeting
            # path never carries connector metadata, so the gate is plain-path
            # scoped). Fire only on a registered connector sourceKind or an
            # explicit sourceUrl — never on bare `source`.
            materialized = self._materialize_connector_source(inner, eid)
            if _source_keys is not None and materialized is not None:
                _source_keys.extend(materialized)
            prov_materialized = self._materialize_provenance_source(
                event, inner, eid, record_ts=event.get("ts"),
            )
            if _source_keys is not None and prov_materialized is not None:
                _source_keys.extend(prov_materialized)
            return None
        # ── MEETING GUARD path (cycle-12/13/17/18; the ONLY guard consumer) ──
        _g_res = self._event_guarded_merge(inner, eid, props, guard_source_file)
        _g_eid = _g_res[0] if isinstance(_g_res, tuple) and _g_res else eid
        self._sync_entity_kind_concept_edges(
            "Event", "id", _g_eid, kind_concept_id=_ev_kcid,
            supplied=inner, inferred=event.get("_skos_inferred"),
        )
        return _g_res

    def _object_id_exists(self, object_id: str) -> bool:
        """True when an :Object with this id exists (ANY status).

        #16224: the gate a carried ``targetObjectId`` must clear before the fold
        trusts it. An exact-id address is unambiguous even when the carrier is
        terminal; the only way it fails is when the producer's id is stale (an
        Object that was never registered, or deleted). Returning False there
        routes the caller back to the name-resolve path, which refuses an
        ambiguous name rather than guessing.
        """
        rows = self.g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN count(o) AS n",
            params={"id": object_id},
        ).result_set
        return bool(rows and rows[0][0])

    def _fold_object_status(self, name: str | None, event_kind: str, *,
                            about_names=(), object_id: str | None = None,
                            object_is_entity: bool = True) -> None:
        """#2729 — THE ONE Object-status fold dispatcher.

        Two halves, applied in this order:

        1. **Pack-declared folds** for this event kind. Each is guarded to the
           Object whose ``objectKind`` is the DECLARING pack's namespaced kind
           (``venture:tranche``) — dispatching on the namespaced kind is what
           stops two packs that share a bare kind name from colliding at the
           fold, and it is why the fold needs no per-event ``if``. The lookup
           and the guard are case-folded and form-widened (``venture:tranche``
           OR bare ``tranche``) because the write gate admits both spellings
           and the extraction commit strips the event namespace.
        2. **The built-in connector compatibility fold**
           (``status_folds.BUILTIN_CONNECTOR_FOLDS``), guarded to Objects whose
           kind declares NO lifecycle. A kind that declares ``statuses`` OWNS
           its state: ``github.issue.closed`` must not silently re-label a
           venture Object with the connector's ``completed`` (#2725 conflict
           check).

        ``name`` is the event's explicit ``object`` property — the event's
        declared target, whose absence is reported. ``about_names`` are the
        event's ``about_entities``: a LOOSE list of entities the event
        concerns, so a declared fold is applied to any of them that is an
        Object of the declaring kind, but a non-match is NOT a violation (the
        extraction pipeline emits events with ``about_entities`` and no
        ``object``; reporting per-non-match would spam every unrelated
        entity).

        The terminal-status guard is unchanged in both halves (#2164/#3309):
        a superseded / deprecated / archived / retracted Object is never
        resurrected into ``recall_state``'s default view.

        A declared fold whose explicit ``object`` target is absent is a real
        signal (a mis-named object in the event, or a kind that drifted) — it
        is emitted at the kind's #1934 enforcement level rather than
        swallowed.

        ⚠️ **#3590 narrowed when that signal can fire.** The report rides on the
        resolved ID: an explicit target whose name resolves to no single live
        entity is not folded AND is not reported through
        ``_emit_fold_violation``, because the resolver
        (`entity_identity.resolve_fold_name`) records it instead — as the
        NON-exempt ``unregistered-reference`` / ``ambiguous-entity-name``
        identity miss (see the re-resolve below). So a name that matches TWO
        carriers (the #8864 shape) — which the pre-#3590 name-keyed probe used
        to report — now produces the resolver's record instead of a
        ``status_fold_unapplied`` violation, and the run still fails.

        ⛔ **The two targets are classified in OPPOSITE directions (#3590
        review F1/F2), and the distinction is the fold's own contract:**

        * the explicit ``object`` is the fold's DECLARED target, and the fold
          may MOVE its state, so an unresolved one is a NON-exempt identity
          miss — it fails the run. Taking the attribution exemption here would
          leave a lifecycle event that folded nothing behind a green run;
        * ``about_entities`` is a LOOSE list ("a non-match is NOT a
          violation" — the extraction pipeline emits events with
          ``about_entities`` and no ``object``), so an unresolved entry keeps
          the EXEMPT ``unfolded-mention`` shape: the miss is recorded and
          named, and a journal that replays on ``main`` stays rebuildable.
        """
        index = _status_fold_index()
        from tortoise.status_folds import (
            BUILTIN_CONNECTOR_PIPELINE,
            BUILTIN_CONNECTOR_PIPELINE_KEY,
            FOLD_AXIS_STAGE,
            builtin_fold_reopens,
            builtin_fold_stage,
        )

        excluded = _terminal_object_statuses()
        live_cc = self._active_concept_cache()
        declared = index.folds_for_event(event_kind)
        builtin_stage = builtin_fold_stage(event_kind)
        # #3590: the fold addresses an ENTITY, so it addresses the entity's id.
        # `object_id` is the id `_event_plain_merge` resolved for the event's
        # explicit `object`; `about_entities` are loose names, resolved here to
        # their single live holder. A name-keyed status write under same-name
        # coexistence would move EVERY carrier's status — the harm class the
        # identity change exists to remove — so an unresolved name is left
        # unfolded and recorded rather than written by name.
        from tortoise.entity_identity import resolve_fold_name

        def _targets() -> list[tuple[str, str, bool, str]]:
            """``(key_prop, key_value, report, display_name)`` per fold target.

            The key prop is always ``id``: the fold addresses an ENTITY. An
            unresolved name has no id and is NOT folded by name — the caller's
            ``resolve_fold_name`` already recorded it as an
            ``unregistered-reference`` non-fold (a name-keyed status write
            would move every same-name carrier, and folding a guess is the
            class #3590 removes).
            """
            out: list[tuple[str, str, bool, str]] = []
            if name and object_id:
                out.append(("id", str(object_id), True, name))
            for about in about_names or ():
                if not (isinstance(about, str) and about and about != name):
                    continue
                # #3590 review F2: `mention=True` IS right here, and round 3's
                # removal of it is reverted. `about_entities` is the LOOSE list
                # — this fold's own contract says "a non-match is NOT a
                # violation (the extraction pipeline emits events with
                # `about_entities` and no `object`)" — so a miss is a producer
                # omission on a best-effort list, not the record's identity.
                # A non-exempt record here made `rebuild_all` REFUSE journals
                # that replay on `main` (one extracted event naming an
                # unregistered subject was enough), which is the durable-copy
                # regression the exemption exists to prevent. The miss stays
                # visible: it is recorded and named by the run boundary.
                # The EXPLICIT `object` above is the opposite case — see the
                # re-resolve below.
                about_id = resolve_fold_name(self.g, "Object", about,
                                             context="status fold about",
                                             mention=True)
                if about_id:
                    out.append(("id", about_id, False, about))
            return out

        matched_any = False
        if declared:
            # The explicit target is REPORTED on a miss — as long as it has a
            # resolved id to miss on (#3590): an unresolved name is recorded by
            # the non-exempt re-resolve below, and `_targets()` drops it rather
            # than reporting twice. A RESOLVED `about_entities` target is folded
            # silently (`report=False`); an unresolved one keeps the exempt
            # mention shape (`mention=True` there). `name` wins when it is also
            # present in the list — one write, one report.
            targets = _targets()
            # #2729 review P2: the event-kind key is form-widened (namespaced
            # AND bare), so two packs that declare the same bare event name
            # share it. A declared target that MISSES because its kind has no
            # such Object is only a real signal when NO declared fold for this
            # event folded anything — otherwise it is a false
            # `status_fold_unapplied` for a correctly-folding write (the other
            # pack's kind simply is not this Object's kind).
            missed: list[tuple[str, str]] = []
            for _key_prop, key_value, report, target_name in targets:
                for fold_target in declared:
                    target_kind = fold_target.kind
                    kinds = index.kind_forms_for(
                        target_kind, concept_cache=live_cc, include_descendants=True,
                    )
                    _target_kcid = getattr(index, "concept_ids_by_kind", {}).get(target_kind)
                    _target_kcids = (
                        index.concept_ids_for(target_kind, concept_cache=live_cc)
                        if hasattr(index, "concept_ids_for")
                        else ([_target_kcid] if _target_kcid else [])
                    )
                    if fold_target.axis == FOLD_AXIS_STAGE:
                        # ── #11824 S0: the POSITION axis ──
                        # A migrated kind's words are its pipeline stages, so
                        # the fold advances a stage instead of writing a status.
                        # The declaration the target resolves in is the kind's
                        # own `pipeline` (carried on the index — the fold's
                        # validation already refused a stage that is not in it),
                        # and the move goes through
                        # `pipeline.apply_stage_fold` so the fold and the
                        # `advance_stage` verb share ONE decision.
                        applied = self._fold_object_stage(
                            key_value, kinds,
                            pipeline_key=target_kind,
                            decl=index.pipeline_for(
                                target_kind,
                                kind_concept_id=_target_kcid,
                                concept_cache=live_cc,
                            ),
                            stage_ref=fold_target.target,
                            reopen=False, excluded=excluded,
                            concept_id=_target_kcid,
                            concept_ids=_target_kcids,
                            fold_index=index,
                            concept_cache=live_cc)
                        if applied:
                            matched_any = True
                            continue
                        if not report:
                            continue
                        # No write: the terminal guard refused (correct,
                        # silent) or no Object of the declaring kind exists
                        # (a fold violation) — the same split the status arm
                        # makes below.
                        present = self.g.query(
                            "MATCH (o:Object {id:$n}) "
                            "WHERE ( "
                            "  (size($kcids) > 0 AND o.kindConceptId IN $kcids) "
                            "  OR ((size($kcids) = 0 OR o.kindConceptId IS NULL) "
                            "      AND toLower(toStringOrNull(o.objectKind)) IN $kinds) "
                            ") "
                            "RETURN count(o) AS n",
                            params={"n": key_value, "kinds": kinds, "kcids": _target_kcids},
                        ).result_set
                        if not (present and present[0][0]):
                            missed.append((target_kind, target_name))
                        continue
                    rows = self.g.query(
                        "MATCH (o:Object {id:$n}) "
                        "WHERE ( "
                        "  (size($kcids) > 0 AND o.kindConceptId IN $kcids) "
                        "  OR ((size($kcids) = 0 OR o.kindConceptId IS NULL) "
                        "      AND toLower(toStringOrNull(o.objectKind)) IN $kinds) "
                        ") "
                        "  AND (o.status IS NULL OR NOT (o.status IN $excluded)) "
                        "SET o.status = $status "
                        "RETURN count(o) AS n",
                        params={"n": key_value, "kinds": kinds,
                                "kcids": _target_kcids,
                                "status": fold_target.target,
                                "excluded": excluded},
                    ).result_set
                    if rows and rows[0][0]:
                        matched_any = True
                        continue
                    if not report:
                        continue
                    # No write: either the terminal guard refused (correct,
                    # silent) or no Object of the declaring kind exists (a
                    # fold violation).
                    present = self.g.query(
                        "MATCH (o:Object {id:$n}) "
                        "WHERE ( "
                        "  (size($kcids) > 0 AND o.kindConceptId IN $kcids) "
                        "  OR ((size($kcids) = 0 OR o.kindConceptId IS NULL) "
                        "      AND toLower(toStringOrNull(o.objectKind)) IN $kinds) "
                        ") "
                        "RETURN count(o) AS n",
                        params={"n": key_value, "kinds": kinds, "kcids": _target_kcids},
                    ).result_set
                    if not (present and present[0][0]):
                        missed.append((target_kind, target_name))
            if not matched_any:
                for target_kind, target_name in missed:
                    _emit_fold_violation(target_kind, event_kind, target_name)
        # ── the EXPLICIT target's own disposition (#3590 review F1) ──
        # `_event_plain_merge` resolved this name with `mention=True` for the
        # `produces` edge — ATTRIBUTION, where the exemption is correct — and
        # handed us the id, or its absence. The same name is this fold's
        # DECLARED target, and the fold MOVES its state, so an absence may not
        # ride on that exempt record: `EXEMPT_SHAPES[SHAPE_UNFOLDED_MENTION]`'s
        # recorded bound is "attribution only … a fold that must MOVE an
        # entity's state can never take this exemption". Re-resolving WITHOUT
        # `mention=True` re-classifies the SAME name for THIS use, so a miss is
        # recorded as the non-exempt `unregistered-reference` /
        # `ambiguous-entity-name` identity miss and the run fails — instead of a
        # lifecycle event that moved nothing behind a GREEN run (the pre-#3590
        # fold minted a name stub, so this arm was reachable and at least
        # wrote).
        #
        # Gated two ways, because a refusal is a real cost:
        #   * `object_is_entity` — the `objectType='Document'` arm carries a
        #     :Source URL, not an entity name; resolving it would manufacture an
        #     `unregistered-reference` for a document on every such event;
        #   * `declared or builtin_status` — a kind that declares NO status fold
        #     has no state to move, and refusing there would turn every event
        #     that merely mentions an unregistered object into a failed run.
        #
        # ⛔ `not matched_any` is deliberately NOT a gate here (#3590 review,
        # finding 1 — fail-OPEN). The #2729 rule above is about the
        # `status_fold_unapplied` REPORT for a kind mismatch, and it is
        # per-target by construction; borrowing it for this re-resolve inverted
        # its meaning. When this branch is reached `object_id is None`, so
        # `_targets()` never added the EXPLICIT target — every row that could
        # set `matched_any` came from an `about_entities` target. An ATTRIBUTION
        # target that happened to fold therefore silenced the identity miss of
        # the record's OWN declared target: no status write, no
        # `status_fold_unapplied` (it never entered `targets`/`missed`), no
        # non-exempt record (the only record left was `_event_plain_merge`'s
        # EXEMPT `unfolded-mention`) — a state-moving fold that moved NOTHING
        # behind a green run, i.e. exactly what the exemption's recorded bound
        # forbids. Pinned by
        # `tests/test_3590_minted_identity_acceptance.py::
        # test_an_about_target_that_folds_cannot_mask_the_explicit_targets_miss`.
        #
        # ⛔ …and the miss is classified by WHY it missed (#3590 round-5 review
        # F2), because the two causes are different defects with different
        # owners:
        #   * **no carrier at all** — the producer referenced a name nothing
        #     registered. The non-exempt `unregistered-reference` is right, and
        #     the run fails: the SDK doors register before appending (D9), so
        #     such a journal is a producer bug, and a green pass would fold
        #     nothing while claiming success.
        #   * **carriers exist, none LIVE** (superseded / id-less) — the entity
        #     IS registered; the incarnation it names is simply buried, and this
        #     fold may not resurrect it (R5). That is a deliberate, bounded
        #     NO-OP, not a missing creation event, so it takes the recorded
        #     `unfolded-mention` exemption with `cause=no-live-holder`: still
        #     recorded and named by the run boundary, and — the reason it must
        #     not be fatal — the door CANNOT make it resolvable without minting
        #     a ghost (that was review F2), so a non-exempt class here would
        #     turn every journal with a post-supersede lifecycle event into one
        #     `rebuild_all` refuses. Measured before this split: such a journal
        #     raised `NonFoldedEventsError` on replay while replaying cleanly on
        #     the tree that minted the ghost.
        if (name and object_is_entity and not object_id
                and (declared or builtin_stage is not None)):
            # ⛔ The exemption is decided by the LIVE count, not by "any
            # holder exists" (#3590 review, finding 1 — fail-open).
            # `all_name_holder_ids` is ANY-status, so `mention=bool(_held)` was
            # TRUE for a name held by TWO OR MORE LIVE carriers — the exact
            # case the recorded bound forbids taking the exemption on
            # (`identity-decision.md`: "a fold that must MOVE an entity's state
            # can never take this exemption"). It left a lifecycle event that
            # moved NOTHING behind a green run: `object_id` stayed None, no
            # target was built, no `status_fold_unapplied` fired, and the only
            # record was the EXEMPT `unfolded-mention`.
            # So `mention=True` — the bounded, non-fatal NO-OP — is granted
            # ONLY to the terminal-only arm (carriers exist, none live: the
            # entity IS registered, this fold may not resurrect it, R5). With
            # any LIVE holder the re-resolve is NON-exempt and records the
            # identity miss (`ambiguous-entity-name` for 2+, or
            # `unregistered-reference` for a live-but-id-less carrier), which
            # fails the run.
            from tortoise.entity_identity import (
                _live_holders_same_entity,
                _name_holder_ids_same_entity,
            )
            # #12120 finding 1: the mention / non-exempt classification must be
            # taken over the SAME key space `resolve_fold_name` resolves on (the
            # writer's folded union) — otherwise a fold-only TERMINAL carrier
            # read as "no holder at all", the miss was recorded NON-exempt, and
            # `rebuild_all` failed a journal the union could have folded.
            #
            # ⛔ TWO reads, because they answer TWO different questions, and the
            # pair must agree with the resolver `mention` describes:
            #   * `_held` — "is this name REGISTERED at all" — UN-COLLAPSED and
            #     ANY-status. Collapsing drops a terminal survivor reached
            #     through a `resolved_from` hop, which would make a held name
            #     read as unheld (#12120 V-GATE finding 1).
            #   * `_live_holders` — "can this name resolve to a LIVE entity" —
            #     COLLAPSED, because that is exactly what `resolve_fold_name`
            #     does. Judging it on raw nodes contradicts the resolver: a
            #     merged-away carrier stays live while its survivor is retired,
            #     so the raw read said "a live holder exists, fail" for a name
            #     the resolver could not resolve to any live entity — recording
            #     a NON-exempt miss and making the SDK's own journal
            #     un-rebuildable (#12120 review round 1, P2). `mention=True` is
            #     the bounded no-op for "registered, but no live incarnation may
            #     be resurrected" (R5), and this shape is that case.
            _held = _name_holder_ids_same_entity(
                self.g, "Object", name, any_status=True)
            _live_holders = _live_holders_same_entity(
                self.g, "Object", name)[0]
            # ⛔ #11824 S0: A **REOPENING** FOLD MUST BE REACHABLE BY NAME.
            # S0 moved the closing connector fold onto a TERMINAL STAGE, so a
            # closed work item now has `isClosed=True` and a terminal current
            # slot — and the currency read below correctly says it has no LIVE
            # holder. That made `github.issue.reopened` INERT: the name resolved
            # to nothing, the fold never ran, and the durable close was never
            # cleared (measured: after open/close/reopened the row stays
            # `done`, `isClosed=True`; the rebuilt path DOES reopen, because the
            # replay arm folds by `object_name` — so live and rebuild
            # disagreed).
            #
            # The narrow exception is the position axis's own by-name arm
            # (`live_name_holder_ids(..., live_only=False)`): *"the position
            # axis's own read/write must be able to name a CLOSED object, or the
            # terminal guard and the explicit reopen become unreachable by
            # name"* (entity_identity, design §6). It is taken ONLY for the
            # declared reopening fold, and ONLY for a single registered
            # incarnation — the decision to move is still `apply_stage_fold`'s,
            # which refuses unless `reopen` is requested AND the target is
            # non-terminal, and `_fold_object_stage` still refuses a row whose
            # `status` is terminal (a superseded/deprecated Object is not
            # resurrected by a passing mention).
            _reopen_targets_closed = (
                bool(builtin_fold_reopens(event_kind))
                and not _live_holders
                and len(_held) == 1
                and isinstance(_held[0], str))
            if _reopen_targets_closed:
                object_id = _held[0]
            else:
                object_id = resolve_fold_name(
                    self.g, "Object", name, context="status fold object",
                    mention=bool(_held) and not _live_holders)
        if builtin_stage is not None and object_id:
            # ── #11824 S0: the compatibility fold is a STAGE move now ──
            # It used to write `in_progress` / `completed` as `Object.status`,
            # which the four-word lifecycle axis can no longer hold. It advances
            # the explicit target through the CORE default work-item pipeline
            # instead (`status_folds.BUILTIN_CONNECTOR_PIPELINE`), guarded by the
            # SAME two conditions as before: the Object's kind must declare no
            # state of its own (the `$declared` ownership guard — a migrated
            # kind's words are its own stages), and an Object whose STATUS is
            # terminal is never moved (the latch this fold has always applied;
            # `apply_stage_fold` adds the durable `isClosed` half).
            _builtin_applied = self._fold_object_stage(
                object_id, None,
                pipeline_key=BUILTIN_CONNECTOR_PIPELINE_KEY,
                decl=BUILTIN_CONNECTOR_PIPELINE,
                stage_ref=builtin_stage,
                reopen=builtin_fold_reopens(event_kind),
                excluded=excluded,
                declared_kinds=sorted(index.kind_forms),
                fold_index=index,
                concept_cache=live_cc)
            _ = _builtin_applied

    def _fold_object_stage(self, object_id: str, kinds: list[str] | None, *,
                           pipeline_key: str, decl: dict | None,
                           stage_ref: str, reopen: bool,
                           excluded, declared_kinds: list[str] | None = None,
                           concept_id: str | None = None,
                           concept_ids: list[str] | None = None,
                           fold_index=None,
                           concept_cache=None,
                           ) -> bool:
        """Advance ONE Object's pipeline stage for a fold — ``True`` if written.

        #11824 S0. The DECISION is `pipeline.apply_stage_fold`'s (the same
        function the `advance_stage` verb calls, so a fold and a verb cannot
        drift); this method only does the graph mechanics round it:

        * read the Object's current stage props and its ``status``;
        * refuse silently when the Object's KIND is not the declaring one
          (``kinds``) or when the kind OWNS its state (``declared_kinds`` — the
          built-in fold's ownership guard, contract 2);
        * refuse silently when the Object's ``status`` is TERMINAL — the latch
          this fold has always applied, now spelled once. A dead Object is not
          revived by a passing connector event (#2164/#3309), and `deprecated`
          is final, so the status half must survive the axis moving;
        * write the props the decision returned, and nothing on a refusal.

        ⚠️ ``kinds`` is the DECLARING kind's admissible spellings (the status
        arm's ``$kinds`` test, so a bare-spelled ``objectKind`` folds like its
        namespaced twin); it is ``None`` for the built-in arm, which instead
        applies when the Object's kind is NOT in ``declared_kinds`` (or is
        absent — the pre-#2729 shape, which always folded).
        """
        from tortoise.pipeline import apply_stage_fold

        row = self.g.query(
            "MATCH (o:Object {id:$n}) "
            "RETURN o.pipelineStageId, o.pipelineStageKey, o.isClosed, "
            "       o.status, o.objectKind, o.kindConceptId",
            params={"n": object_id},
        ).result_set
        if not row or row[0] is None:
            return False
        stage_id, cur_key, is_closed, status, object_kind, obj_kcid = row[0]
        if status is not None and status in excluded:
            return False
        kind_text = None if object_kind is None else str(object_kind).lower()
        accepted_cids = set(concept_ids or ())
        if concept_id:
            accepted_cids.add(concept_id)
        if obj_kcid:
            if accepted_cids and obj_kcid not in accepted_cids:
                return False
            if not accepted_cids and kinds is not None and (kind_text is None or kind_text not in kinds):
                return False
        elif kinds is not None and (kind_text is None or kind_text not in kinds):
            return False
        # The built-in arm's ownership guard, verbatim in behaviour: apply when
        # the kind is absent, non-string, or NOT a state-declaring kind. A
        # non-string can never be a declared kind, which is why the coercion
        # above is exact. (The two arms are mutually exclusive at every call
        # site — a caller passes one of `kinds`/`declared_kinds` — and both
        # refuse the same way, so they share one body.)
        if declared_kinds is not None and (
            (object_kind is not None and kind_text in declared_kinds)
            or (
                fold_index is not None
                and fold_index.owns_state(
                    kind_text, kind_concept_id=obj_kcid, concept_cache=concept_cache,
                )
            )
        ):
            return False
        effective_decl = decl
        if fold_index is not None and obj_kcid:
            resolved_decl = fold_index.pipeline_for(
                pipeline_key, kind_concept_id=obj_kcid, concept_cache=concept_cache,
            )
            if resolved_decl is not None:
                effective_decl = resolved_decl
        cur = {
            "stageId": stage_id,
            "pipelineKey": cur_key,
            "isClosed": is_closed,
        }
        _reason, props = apply_stage_fold(
            cur, pipeline_key, effective_decl, stage_ref, reopen=reopen)
        if not props:
            return False
        self.g.query("MATCH (o:Object {id:$n}) SET o += $props",
                     params={"n": object_id, "props": props})
        return True

    def _event_plain_merge(self, eid: str, props: dict, embedding,
                           inner: dict,
                           record_ts: str | None = None,
                           *, encode_attempted: bool = False) -> bool:
        """The legacy single-statement Event MERGE (+ edges + extra props).

        ``encode_attempted`` is `_upsert_event`'s own record of whether it TRIED to
        derive this event's vector (the `#13451` stale-vector guard below is gated on
        it). It is a separate fact from ``embedding is None``, and the difference is
        `#13610`: the record-owns-the-vector arm derives nothing ON PURPOSE, so a
        guard reading the value alone would delete the graph copy that decision keeps.

        ``record_ts`` is the JOURNAL RECORD's own instant (``ts`` on the
        envelope, never on the nested payload). It is the transaction-time
        value the document `:Source` below is stamped with (#5140), so live and
        replay agree on when Tortoise first saw that source — §4.6's
        `ingestedAt`, which the record — not the fold — is the authority for.

        That agreement holds for the doors that STAMP ``ts`` on the record they
        fold (`EventAPI._emit`), not for every door. TWO doors had the opposite
        shape, and each minted the envelope ``ts`` a SECOND time — so both are
        named here rather than the one this contract used to exempt:

        * `TortoiseSDK._apply_and_journal` appends through `_emit_event`, which
          minted ``ts`` on a COPY of the record, and then folded the caller's own
          dict;
        * `TortoiseSDK._create_entity` (the public ``create_entity`` /
          ``create_event`` — the ``tortoise_create_entity`` /
          ``tortoise_create_event`` tools) folded the caller's event at
          ``proj.apply`` and journaled it AFTER the fold, so the record it
          folded had no ``ts`` to read (``ts`` is a reserved ENVELOPE prop,
          stripped at prop intake) and `_emit_event` minted one at append time.

        A caller setting ``objectType='Document'`` through either door stamped
        the write clock live and the envelope ``ts`` on replay; measured through
        ``create_event(objectType='Document')`` — live ``ingestedAt``
        ``…56.356835`` vs rebuilt ``…56.421082`` — the #5024 divergence class, on
        this field. Latent rather than live today in BOTH cases: no producer in
        this repo sets ``objectType`` on either door (`EventAPI.add_event` is the
        shipped one and it goes through ``_emit``).

        The fix is the same for each and belongs to those doors, not to this
        contract: stamp ``ts`` on the record BEFORE the fold and hand the SAME
        instant to the append — the ``createdAt`` VALUE-SYNTHESIS in
        ``_apply_and_journal`` already does exactly that for that field (it
        stamps ``event["createdAt"]`` before the append so the record and the
        fold carry one instant), and ``_emit_event(recorded_ts=…)`` is the
        parameter `retract_point` uses for this purpose; `_journal_record_payload`
        shares only the payload-KEY rule and would not close it.

        ✅ ``_create_entity`` IS FIXED (#9419): it now stamps ``event["ts"]``
        before ``proj.apply`` and passes that same instant as
        ``_emit_event(recorded_ts=…)``, so this fold reads one clock and live ≡
        rebuilt (``test_document_source_ingested_at_5140.py`` pins it).
        ✅ ``_apply_and_journal`` IS FIXED TOO (#9434): it stamps ``event["ts"]``
        before its append and hands the same instant to ``_emit_event`` through
        ``_journal_entity_event(recorded_ts=…)``, so the dict it folds after the
        append carries the record's own instant instead of none. Both halves are
        pinned in ``test_document_source_ingested_at_5140.py``; neither door has
        an in-repo producer that sets ``objectType`` today, so this is a residual
        closed, not a live defect fixed.
        """
        # ── #13626: the WRITE-STOP for this fold's vector (#13610 option 2) ──
        # The vector is a PARAMETER here (the caller encoded it, or the journal carried
        # it), so the stop is not a skipped encode but a skipped STORE: `embedding` is
        # what the two clauses below are handed, and on the stop verdict it is None.
        # "Write none" is exactly what `set_embedding_clause`'s preserve-on-null CASE and
        # `clear_embedding`'s null guard already do, so a stored vector is left untouched
        # rather than deleted — this issue retires the WRITE, not the property.
        # ⛔ The ROW is still written: every other property in `$props`, the edges and the
        # document `:Source` below are untouched by this answer.
        caller_vector = embedding
        embedding = None
        if _derived_mirror_required("event"):
            embedding = caller_vector
        # #4524: the ON MATCH embedding write below can be a SILENT no-op on
        # the embedded engine — a ``vecf32`` overwrite of an existing vector is
        # discarded (#4457). It sits inside ON CREATE/ON MATCH, so clear the
        # property in a separate query first. Emitted ONLY when a new embedding
        # is being written, leaving the ``ELSE e.embedding`` preserve branch
        # untouched.
        import sys as _sys_fence
        _sdk_mod = _sys_fence.modules.get("tortoise.sdk")
        _repair_fence = (
            _sdk_mod._analytic_cache_apply_fence.get()
            if _sdk_mod is not None and hasattr(_sdk_mod, "_analytic_cache_apply_fence")
            else None
        )
        _is_guarded_repair = bool(
            isinstance(_repair_fence, dict)
            and _repair_fence.get("allow_same_id_repair")
            and _repair_fence.get("event_id") in ("", eid)
        )
        _is_exclusive_create = bool(
            isinstance(_repair_fence, dict)
            and _repair_fence.get("exclusive_create")
            and not _is_guarded_repair
            and _repair_fence.get("event_id") in ("", eid)
        )
        _eff_inner = inner
        _clear_stale_atomic = bool(
            encode_attempted and not _is_guarded_repair and not _is_exclusive_create and embedding is None
        )
        # ── #13451: the STALE-vector guard ──
        # The `ON MATCH` clause below hands `set_embedding_clause` a NULL vector inside a
        # cold window (the bounded encode declined), and that clause PRESERVES the stored
        # one — correct for a re-write that leaves the text alone, wrong for one that moves
        # it, because `e += $props` just rewrote `subject`/`eventKind`/`object`, i.e. the
        # very text the stored vector encodes. Left alone, that row holds a vector for text
        # it no longer carries AND is invisible to the repair §17.2 names as the
        # reconciliation (`backfill_embeddings.py`'s default arm selects
        # `embedding IS NULL`, and this row's embedding is non-NULL) — #13451's false PASS.
        # Clearing makes the row the state that repair already collects.
        # ⚠️ COMPARE THE INPUTS, not a re-composed string: a part can move without moving
        # the join (`['ab']` vs `['a','b']`-style), which costs one re-encode of identical
        # text and never leaves a stale vector. The opposite bias — missing a move — is the
        # defect, so the coalesce makes a NULL stored part compare equal to an empty one
        # (the composition drops both) rather than dropping out of the test.
        # ⛔ AND THIS FOLD NEEDS NO "text is non-empty" GUARD for the same reason the block is
        # reachable at all: `encode_attempted` is set only inside
        # `event_content.strip() and _derived_mirror_required("event")`, so the three parts
        # written by `props` compose NON-EMPTY text on every path that gets here.
        # ⛔ EMITTED ONLY when an encode was ATTEMPTED (see `encode_attempted`), so the
        # `#13610` retirement arm is untouched, and only on the plain path — the guarded
        # (meeting) merge writes NO embedding clause at all (`_event_guarded_merge` is a
        # bare `SET e += $props`), so it never stores a vector of its own and there is
        # nothing for it to clear.
        # ⚠️ That is NOT the same as "it cannot go stale": a node that ALREADY carries a
        # vector (a plain-path write with a payload `embedding`, later re-emitted as a
        # meeting) keeps it across the guarded rewrite, because no clause touches it. That
        # third shape is the same class and is tracked with #15945.
        # ⚠️ AND `encode_attempted` is False when the composed text is EMPTY, while `props`
        # below writes "" over the stored parts — so a partial re-emit that WIPES
        # subject/eventKind/object still keeps the old vector. Measured, and #15945 (not
        # covered here) is that arm; do not read this guard as closing the whole class.
        # Stale-vector clearing is folded atomically into the guarded Event UPDATE below.
        # ⛔ #15734 — the MERGE KEY is `id`, the Event's CANONICAL identity; the
        # `eventId` in `$props` is the mirrored read alias (`_upsert_event`
        # writes both, and `_heal_event_identity` makes a legacy `eventId`-only
        # node addressable by it BEFORE this key can be used). `clear_embedding`
        # above stays on `eventId` on purpose: that alias is present on every
        # node of either vintage, so the clear reaches the same node the MERGE
        # will, including across the heal boundary.
        if _is_guarded_repair:
            from tortoise.connectors.analytic_base import (
                _cypher_effective_event_source_revision,
                _cypher_event_not_terminal,
                _cypher_iso_utc_us_expr,
                _cypher_pos_int_expr,
                _cypher_run_sr_expr,
                _iso_utc_us,
                _parse_run_source_revision,
            )

            _rf_rev = int(_repair_fence.get("fencing_revision") or 0)
            _rf_coord = str(_repair_fence.get("fencing_coordinate") or "").strip()
            if "snapshotCoordinate" in inner and inner["snapshotCoordinate"] is not None:
                _rf_in_coord = str(inner["snapshotCoordinate"]).strip()
                if _rf_coord and _rf_in_coord != _rf_coord:
                    if isinstance(_repair_fence, dict):
                        _repair_fence["repair_rejected"] = True
                    return False
            _skip_ext = self._META_KEYS | self._EVENT_HANDLED
            _obs_names = ("observedAt", "lastVerifiedObservedAt", "retractedObservedAt")
            _rev_names = ("sourceRevision", "lastVerifiedSourceRevision")
            _run_names = ("snapshotRunId", "retractedByRunId")
            _base_ext: dict = {}
            _raw_mono_create: dict = {}
            _obs_ext_parts: list[str] = []
            _ext_params: dict = {}
            for _k, _v in inner.items():
                if (_k in _skip_ext or str(_k) in _skip_ext) or _v is None or not _is_persistable_prop_value(_v):
                    continue
                if _k in _obs_names:
                    _raw_mono_create[_k] = _v
                    _in_us = _iso_utc_us(_v)
                    _pk = f"__obs_{_k}"
                    _ext_params[_pk] = _v
                    if _in_us is None:
                        _obs_ext_parts.append(
                            f"e.{_k} = CASE WHEN e.{_k} IS NULL THEN ${_pk} ELSE e.{_k} END"
                        )
                    else:
                        _pk_us = f"__obs_us_{_k}"
                        _ext_params[_pk_us] = _in_us
                        _ex_us_expr = _cypher_iso_utc_us_expr(f"e.{_k}")
                        _obs_ext_parts.append(
                            f"e.{_k} = CASE WHEN e.{_k} IS NULL OR ({_ex_us_expr}) IS NULL "
                            f"OR ${_pk_us} > ({_ex_us_expr}) THEN ${_pk} ELSE e.{_k} END"
                        )
                elif _k in _rev_names:
                    _raw_mono_create[_k] = _v
                    _ex_int_expr = _cypher_pos_int_expr(f"e.{_k}")
                    if isinstance(_v, int) and not isinstance(_v, bool) and _v > 0:
                        _pk = f"__rev_{_k}"
                        _ext_params[_pk] = _v
                        _obs_ext_parts.append(
                            f"e.{_k} = CASE WHEN ({_ex_int_expr}) = 0 "
                            f"OR ${_pk} > ({_ex_int_expr}) THEN ${_pk} ELSE e.{_k} END"
                        )
                    else:
                        _pk = f"__rev_raw_{_k}"
                        _ext_params[_pk] = _v
                        _obs_ext_parts.append(
                            f"e.{_k} = CASE WHEN ({_ex_int_expr}) = 0 THEN ${_pk} ELSE e.{_k} END"
                        )
                elif _k in _run_names:
                    _raw_mono_create[_k] = _v
                    _in_sr = _parse_run_source_revision(_v)
                    _pk = f"__run_{_k}"
                    _pk_sr = f"__run_sr_{_k}"
                    _ext_params[_pk] = _v
                    _ext_params[_pk_sr] = _in_sr
                    _ex_sr_expr = _cypher_run_sr_expr(f"e.{_k}")
                    _obs_ext_parts.append(
                        f"e.{_k} = CASE WHEN ({_ex_sr_expr}) > 0 "
                        f"AND ${_pk_sr} < ({_ex_sr_expr}) THEN e.{_k} ELSE ${_pk} END"
                    )
                elif _k == "snapshotCoordinate":
                    _v_coord = str(_v).strip()
                    if _rf_coord and _v_coord != _rf_coord:
                        if isinstance(_repair_fence, dict):
                            _repair_fence["repair_rejected"] = True
                        return False
                    _base_ext[_k] = _rf_coord or _v_coord
                else:
                    _base_ext[_k] = _v
            _rf_create_props = {
                **props,
                **_base_ext,
                **_raw_mono_create,
                **({"snapshotCoordinate": _rf_coord} if _rf_coord else {}),
            }
            _rf_set_props = {**props, **_base_ext}
            _rf_where_e = (
                f"WHERE {_cypher_effective_event_source_revision('e')} <= $__frev "
                f"AND {_cypher_event_not_terminal('e')} "
                "AND coalesce(e.supersededBy, '') = '' "
                "AND ($__coord = '' OR coalesce(e.snapshotCoordinate, '') = $__coord) "
            )
            _other_live_rf = _cypher_event_not_terminal("other")
            _other_eff_rf = _cypher_effective_event_source_revision("other")
            _rf_conflict_opt = (
                "OPTIONAL MATCH (other:Event) "
                "WHERE $__coord <> '' AND other.snapshotCoordinate = $__coord "
                "AND coalesce(other.id, other.eventId, '') <> $eid "
                f"AND (({_other_live_rf} AND coalesce(other.supersededBy, '') = '') "
                f"OR ({_other_eff_rf} > $__frev) "
                f"OR ({_other_eff_rf} = $__frev AND coalesce(other.supersededBy, '') <> $eid)) "
            )
            if isinstance(_repair_fence, dict):
                _repair_fence["resolved_event_id"] = eid
                _repair_fence["graph_write_attempted"] = True
            _m_set_clauses = ["e += $props", set_embedding_clause("e"), *_obs_ext_parts]
            _m_params = {
                "eid": eid,
                "props": _rf_set_props,
                "embedding": embedding,
                "__frev": _rf_rev,
                "__coord": _rf_coord,
                **_ext_params,
            }
            _rf_emb_preclear = "SET e.embedding = NULL WITH e " if embedding is not None else ""
            _m_res = self.g.query(
                "MATCH (e:Event {id: $eid}) " + _rf_where_e
                + _rf_conflict_opt
                + "WITH e, count(other) AS conflict_cnt "
                + "WHERE conflict_cnt = 0 "
                + _rf_emb_preclear
                + "SET " + ", ".join(_m_set_clauses)
                + " RETURN count(e)",
                params=_m_params,
            )
            if not _m_res.result_set or int(_m_res.result_set[0][0] or 0) == 0:
                _rc_res = self.g.query(
                    "OPTIONAL MATCH (same:Event) WHERE same.id = $eid OR same.eventId = $eid "
                    "WITH count(same) AS same_cnt "
                    + _rf_conflict_opt
                    + "WITH same_cnt, count(other) AS conflict_cnt "
                    + "WHERE same_cnt = 0 AND conflict_cnt = 0 "
                    + "CREATE (e:Event {id: $eid}) "
                    + "SET e += $create_props, " + set_embedding_clause("e", preserve_on_null=False)
                    + " RETURN e.id",
                    params={
                        "eid": eid,
                        "__coord": _rf_coord,
                        "__frev": _rf_rev,
                        "create_props": _rf_create_props,
                        "embedding": embedding,
                    },
                )
                if not _rc_res.result_set or not _rc_res.result_set[0] or not _rc_res.result_set[0][0]:
                    if isinstance(_repair_fence, dict):
                        _repair_fence["repair_rejected"] = True
                    return False
            if isinstance(_repair_fence, dict):
                _repair_fence["graph_mutation_landed"] = True
        elif _is_exclusive_create:
            from tortoise.connectors.analytic_base import (
                _cypher_effective_event_source_revision,
                _cypher_event_not_terminal,
            )

            _ec_coord = str(_repair_fence.get("fencing_coordinate") or "").strip()
            _ec_rev = int(_repair_fence.get("fencing_revision") or 0)
            _ec_rev_min = max(1, _ec_rev)
            _ec_pred = str(_repair_fence.get("supersedes_id") or "").strip()
            _skip_ext = self._META_KEYS | self._EVENT_HANDLED
            _extra_create = {
                _k: _v
                for _k, _v in inner.items()
                if (_k not in _skip_ext and str(_k) not in _skip_ext)
                and _v is not None
                and _is_persistable_prop_value(_v)
            }
            if "snapshotCoordinate" in _extra_create:
                _ec_v_coord = str(_extra_create["snapshotCoordinate"]).strip()
                if _ec_coord and _ec_v_coord != _ec_coord:
                    if isinstance(_repair_fence, dict):
                        _repair_fence["create_rejected"] = True
                    return False
                _extra_create["snapshotCoordinate"] = _ec_coord or _ec_v_coord
            _create_props = {**props, **_extra_create}
            _pred_live_expr = _cypher_event_not_terminal("pred")
            _other_live_expr = _cypher_event_not_terminal("other")
            _other_rev_expr = _cypher_effective_event_source_revision("other")
            if isinstance(_repair_fence, dict):
                _repair_fence["resolved_event_id"] = eid
                _repair_fence["graph_write_attempted"] = True
            _ec_res = self.g.query(
                "OPTIONAL MATCH (same:Event) WHERE same.id = $eid OR same.eventId = $eid "
                "WITH count(same) AS same_cnt "
                "OPTIONAL MATCH (pred:Event) "
                "WHERE $__pred_id <> '' "
                "AND (pred.id = $__pred_id OR pred.eventId = $__pred_id) "
                f"AND {_pred_live_expr} "
                "AND coalesce(pred.supersededBy, '') = '' "
                "AND ($__coord = '' OR coalesce(pred.snapshotCoordinate, '') = $__coord) "
                "WITH same_cnt, count(pred) AS pred_live_cnt "
                "OPTIONAL MATCH (other:Event) "
                "WHERE $__coord <> '' AND other.snapshotCoordinate = $__coord "
                f"AND (({_other_live_expr} AND coalesce(other.supersededBy, '') = '' "
                "AND coalesce(other.id, other.eventId, '') <> $__pred_id) "
                f"OR ({_other_rev_expr} >= $__frev_min)) "
                "WITH same_cnt, pred_live_cnt, count(other) AS conflict_cnt "
                "WHERE same_cnt = 0 "
                "AND ($__pred_id = '' OR pred_live_cnt > 0) "
                "AND conflict_cnt = 0 "
                "CREATE (e:Event {id: $eid}) "
                "SET e += $props, " + set_embedding_clause("e", preserve_on_null=False)
                + " RETURN e.id",
                params={
                    "eid": eid,
                    "__pred_id": _ec_pred,
                    "__coord": _ec_coord,
                    "__frev": _ec_rev,
                    "__frev_min": _ec_rev_min,
                    "props": _create_props,
                    "embedding": embedding,
                },
            )
            if not _ec_res.result_set or not _ec_res.result_set[0] or not _ec_res.result_set[0][0]:
                if isinstance(_repair_fence, dict):
                    _repair_fence["create_rejected"] = True
                return False
            if isinstance(_repair_fence, dict):
                _repair_fence["graph_mutation_landed"] = True
        else:
            from tortoise.connectors.analytic_base import _build_atomic_event_monotonic_cypher

            _skip_ext = self._META_KEYS | self._EVENT_HANDLED
            _extra_persistable = {
                _k: _v
                for _k, _v in _eff_inner.items()
                if (_k not in _skip_ext and str(_k) not in _skip_ext)
                and _v is not None
                and _is_persistable_prop_value(_v)
            }
            _full_props = {**props, **_extra_persistable}
            _with_c, _set_c, _mono_p = _build_atomic_event_monotonic_cypher(
                "e",
                _full_props,
                is_replay=True,
                allow_zero_in_eff_stale=True,
            )
            _text_moved_expr = (
                "(coalesce(e.subject, '') <> coalesce($__mv_subj, '') "
                "OR coalesce(e.eventKind, '') <> coalesce($__mv_kind, '') "
                "OR coalesce(e.object, '') <> coalesce($__mv_obj, ''))"
            )
            _emb_atomic_set = (
                "e.embedding = CASE WHEN _allow_full THEN "
                "(CASE WHEN $embedding IS NOT NULL THEN vecf32($embedding) "
                f"WHEN $__clear_stale AND {_text_moved_expr} THEN NULL "
                "ELSE e.embedding END) ELSE e.embedding END"
            )
            _emb_preclear = (
                "SET e.embedding = CASE WHEN _allow_full THEN NULL ELSE e.embedding END "
                "WITH e, _cur_term, _cur_ev_status_term, _guard_active, _allow_full "
                if embedding is not None
                else ""
            )
            for _attempt in range(2):
                _u_res = self.g.query(
                    "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
                    + _with_c
                    + _emb_preclear
                    + "SET " + ", ".join([*_set_c, _emb_atomic_set])
                    + " RETURN count(e), sum(CASE WHEN _allow_full THEN 1 ELSE 0 END)",
                    params={
                        "eid": eid,
                        "embedding": embedding,
                        "__clear_stale": _clear_stale_atomic,
                        "__mv_subj": props.get("subject"),
                        "__mv_kind": props.get("eventKind"),
                        "__mv_obj": props.get("object"),
                        **_mono_p,
                    },
                )
                _matched_u = int(_u_res.result_set[0][0] or 0) if _u_res.result_set else 0
                if _matched_u > 0:
                    if int(_u_res.result_set[0][1] or 0) == 0:
                        return False
                    break
                _cr_res = self.g.query(
                    "OPTIONAL MATCH (same:Event) WHERE same.id = $eid OR same.eventId = $eid "
                    "WITH count(same) AS same_cnt "
                    "WHERE same_cnt = 0 "
                    "MERGE (e:Event {id: $eid}) "
                    "ON CREATE SET e += $create_props, " + set_embedding_clause("e", preserve_on_null=False)
                    + " RETURN count(e)",
                    params={"eid": eid, "create_props": _full_props, "embedding": embedding},
                )
                if _cr_res.result_set and int(_cr_res.result_set[0][0] or 0) > 0:
                    break
            else:
                return False
        # ── Auto-create structural edges (#122) ──
        # Subject -[:performs]-> Event
        subj = inner.get("subject", "")
        # #7369: `subj`/`obj`/`use_name` are MERGE keys; function-local import
        # (no module-level binding — the cycle-avoidance pattern this file uses).
        from tortoise.projection import _log_identity_skip, _writable_id
        # The RESOLVED performer id, reused by the `participatesIn` fallback
        # below (#3590 round-5 review F2) so one reference cannot be refused in
        # one arm and broadcast to every same-name carrier in another.
        _performer_id: str | None = None
        if not _writable_id(subj):
            _log_identity_skip("Event subject", subj, "subject (MERGE key)")
        else:
            # #3590: the fold never MINTS the Subject a mention names. A
            # fold-time mint is not replay-deterministic (replay would mint a
            # different id and `rebuild != live`), and an id derived from the
            # name is the very defect this change removes. So the name resolves
            # to the single LIVE holder and otherwise stays unwired with a
            # fail-closed record.
            # ⛔ It is NOT discharged upstream: since #3590 D1 (RULED
            # 2026-10-26) a bare mention does not create an entity and NO door
            # registers `about*`/`subject`/`object`/`uses[]` on a mention's
            # behalf, so this resolve-only arm is where the link is dropped and
            # the miss is recorded — never "the producer registers what it
            # references" (``entity_identity``'s D1 note retires that claim;
            # #9876 review P2).
            from tortoise.entity_identity import resolve_fold_name
            stub_id = resolve_fold_name(self.g, "Subject", subj,
                                        context="EventRecorded.subject",
                                        mention=True)
            if stub_id:
                _performer_id = stub_id
                self.g.query(
                    "MATCH (s:Subject {id:$id}), (e:Event {eventId:$eid}) "
                    "MERGE (s)-[:performs]->(e)",
                    params={"id": stub_id, "eid": eid},
                )
        # Event -[:produces]-> Object (or Document when objectType='document', #125)
        obj = inner.get("object", "")
        # #3590: the RESOLVED id of the event's explicit `object`, when it has
        # one — the status fold below addresses the entity by id rather than by
        # name (a name-keyed status write moves every same-name carrier).
        stub_id: str | None = None
        object_type = inner.get("objectType", "")  # 'Document' | 'Object' | '' (legacy)
        # #7369: `obj` becomes a Source/Object MERGE key below.
        if not _writable_id(obj):
            _log_identity_skip("Event object", obj, "object (MERGE key)")
        elif object_type == "Document":
            # #329: the minted document id is tenant-influenced (event
            # props passthrough) — validate it so it can never be a host
            # path (the read side also fails closed via resolve_under_base).
            from tortoise.security import validate_document_id
            validate_document_id(str(obj))
            # D10 (ONTOLOGY §4.4): a document is a :Source keyed by url.
            # #5082 (second writer): the SAME document `:Source` shape the
            # `DocumentCreated` fold writes — §4.6 marks `sourceKind` REQUIRED
            # on every `:Source`, and #5013 Q2 keeps the TYPE axis here while
            # the genre rides `documentKind` (the two are different questions,
            # §4.4). Written on BOTH arms: create stamps 'document', match
            # FILLS a NULL — which is exactly the effect of
            # `_upsert_document`/`_execute_commit_writes`' plain-`SET` +
            # `coalesce` (#398's never-overwrite contract). An authoritative
            # kind (a `_mint_source_stub` stub, a connector/session Source) is
            # kept, and a document node minted by THIS writer before the fix
            # (or replayed from an old journal line) is repaired by the next
            # fold instead of staying NULL forever.
            # #5140 (P2 finding 5): `ingestedAt` — §4.6 marks it REQUIRED on
            # EVERY `:Source`, and this clause wrote none, so every D10
            # requirement sweep read a document minted here as a violation
            # (`MATCH (s:Source) WHERE … OR s.ingestedAt IS NULL …` → 1). Same
            # class #5082 closed for `sourceKind` on this exact clause: two
            # writers of one node disagreeing on a REQUIRED field, while the
            # sibling `_upsert_document` stamps
            # `s.ingestedAt=coalesce(s.ingestedAt, $now)`.
            # `coalesce` on MATCH, a plain stamp on CREATE: a node minted by
            # this writer before the fix (or replayed from an old journal line)
            # is repaired by the next fold, while an instant a writer already
            # recorded is never overwritten (#398's never-overwrite contract;
            # the field means when Tortoise FIRST saw this source). The value is
            # the record's own `ts` when it carries a USABLE one — deterministic
            # on replay — falling back to the write clock only for a record that
            # states none. Not every live door states one, and the one still
            # remaining is latent rather than live today (no in-repo producer
            # sets `objectType` on it): the miner's own envelope carries no
            # `ts`. The TWO doors that used to head this list are FIXED and
            # named so a census does not read them as still-broken —
            # `_apply_and_journal` (#9434) now stamps `ts` before its append and
            # folds a dict that carries the record's own instant, and
            # `_create_entity` (behind `create_entity` / `create_event`) folded
            # BEFORE it journals, so the append's `ts` never reached the fold —
            # FIXED in #9419: it now stamps `ts` before the fold and hands the
            # same instant to `_emit_event`.
            # For the remaining door the fallback is what keeps `ingestedAt`
            # REQUIRED rather than NULL, and the value is not
            # replay-deterministic.
            # "Usable" is `_usable_instant` — the policy `_journal_instant`
            # wraps, and the form to copy. It is a choice made HERE, not a
            # guarantee inherited from the file: `valid_to` (the
            # supersede/invalidate folds) and `_upsert_source`'s
            # `ingestedAt`/`updatedAt`/`rawStateAt` still ride ungated (#7369), so
            # nothing else gates this slot for you. Cited by NAME, never by line
            # — a number here is stale the next time anything above it moves
            # (this branch has already paid for that twice).
            #
            # The reason is NOT a raise: `self.g`'s parameter boundary
            # (`_journal_safe_params`) DEGRADES an unwritable value to `None`
            # rather than aborting the replay. `None` in this DIRECT SET is a
            # CLEAR, so an ungated corrupt `ts` leaves a §4.6-REQUIRED field
            # absent — silently, with only a WARNING logged — which is exactly
            # the D10 sweep red (#5140) this clause exists to close. The gate
            # is the only place that loss becomes a stated instant instead of a
            # driver-dependent null.
            # #15702 slice 2: a legacy document `:Source` may pre-exist under
            # its `url` with NO id (this writer's own pre-slice-2 shape). The
            # MERGE keys on the canonical id, so that node has to be resolved
            # AND healed first — otherwise the write mints a SECOND node beside
            # it and the repair this clause exists for lands on the new one
            # while the old keeps `sourceKind = NULL`.
            _evt_doc, canonical, pinned_kind, pinned_genre = _resolve_source_stub(
                self.g, obj, document=True,
            )
            # Ambiguous legacy owners have no writable target. Preserve
            # the Event and its other folds without minting an empty ID.
            if _evt_doc.id:
                _evt_doc_id = _evt_doc.id
                from tortoise.skos_kind_resolver import resolve_kind_concept_id

                _evt_doc_kcid = pinned_kind.concept or resolve_kind_concept_id(
                    pinned_kind.raw_or("document"), table="source", fallback_to_other=False)
                _evt_doc_gcid = pinned_genre.concept or resolve_kind_concept_id(
                    pinned_genre.raw_or("transcript"), table="document", fallback_to_other=False)
                _evt_res = self.g.query(
                    "MERGE (s:Source {id:$id}) "
                    "ON CREATE SET s.url=$url, s.title=$id, "
                    "              s.canonicalUrl=$cu, s.urlAliases=[$raw_url], "
                    "              s.sourceKind=$sk, "
                    "              s.kindConceptId=coalesce(s.kindConceptId, $kcid), "
                    "              s.documentKind=$dk, "
                    "              s.genreConceptId=coalesce(s.genreConceptId, $gcid), "
                    "              s.ingestedAt=$iat "
                    "ON MATCH SET s.sourceKind=coalesce(s.sourceKind, 'document'), "
                    "             s.kindConceptId=coalesce(s.kindConceptId, $kcid), "
                    # Mirror _upsert_document (#5140/#8870): preserve existing non-transcript genre.
                    "             s.genreConceptId=CASE "
                    "                 WHEN s.documentKind IS NOT NULL "
                    "                      AND s.documentKind <> 'transcript' "
                    "                 THEN s.genreConceptId "
                    "                 ELSE coalesce(s.genreConceptId, $gcid) END, "
                    "             s.ingestedAt=coalesce(s.ingestedAt, $iat) "
                    "RETURN s.kindConceptId, s.genreConceptId",
                    params={"id": _evt_doc_id, "url": _evt_doc.url,
                            "cu": canonical, "raw_url": _evt_doc.alias,
                            "sk": pinned_kind.raw_or("document"), "dk": pinned_genre.raw_or("transcript"),
                            "kcid": _evt_doc_kcid,
                            "gcid": _evt_doc_gcid,
                            "iat": record_ts if _usable_instant(record_ts) else _now_iso()},
                ).result_set
                _evt_eff_kcid = (_evt_res[0][0] if _evt_res else None) or _evt_doc_kcid
                _evt_eff_gcid = _evt_res[0][1] if _evt_res else None
                self._sync_entity_kind_concept_edges(
                    "Source", "id", _evt_doc_id,
                    kind_concept_id=_evt_eff_kcid,
                    genre_concept_id=_evt_eff_gcid,
                )
                self.g.query(
                    "MATCH (s:Source {id:$id}), (e:Event {eventId:$eid}) "
                    "MERGE (e)-[:produces]->(s)",
                    params={"id": _evt_doc_id, "eid": eid},
                )
        else:
            # #3590: RESOLVE the mention's Object — the fold never mints it.
            # A fold-time mint is not replay-deterministic, and a name-derived
            # id is the defect this change removes. No live holder ⇒ the edge
            # stays unwired and a fail-closed record is entered; the producer
            # registers what it references (D9).
            from tortoise.entity_identity import resolve_fold_name
            # #16224: a producer that KNOWS the stable id carries it as
            # `targetObjectId` (the id `issue_to_object` registers). Honor it so
            # the produces edge and the status fold address that Object by id —
            # never by display name, which a same-named manual `pm:issue`
            # shares. The id wins ONLY when it names an existing Object; a stale
            # or absent id falls back to `resolve_fold_name`, which refuses an
            # ambiguous LIVE name (#3590 D9). Its known boundary: in the
            # import-first order (the imported Object is terminal, a same-named
            # manual one is live) only one live holder exists, so the fallback
            # resolves to that manual item — the pre-existing name-resolution
            # semantics, not changed by the id-pinned path.
            target_object_id = inner.get("targetObjectId")
            if (_writable_id(target_object_id)
                    and isinstance(target_object_id, str)
                    and self._object_id_exists(target_object_id)):
                stub_id = target_object_id
            else:
                stub_id = resolve_fold_name(self.g, "Object", obj,
                                            context="EventRecorded.object",
                                            mention=True)
            if stub_id:
                self.g.query(
                    "MATCH (o:Object {id:$id}), (e:Event {eventId:$eid}) "
                    "MERGE (e)-[:produces]->(o)",
                    params={"id": stub_id, "eid": eid},
                )
        # #1350: work-item status fold — GitHub/Linear lifecycle events derive
        # the Object's status (decision 2a: in_progress/completed, completed
        # stays NON-terminal — history recallable, not presented as current).
        # Both producer vocabularies map (#1155 divergence).
        _wk = (inner.get("eventKind") or "")
        _obj_name = inner.get("object")
        # #1725: `github.issue.reopened` folds back to in_progress — a reopen
        # is a lifecycle Event whose ONLY projection is Object.status (the
        # indexer's decision table: lifecycle never mutates statement points).
        # M3-P1 guard (#2164): the fold MATCHes only NON-TERMINAL Objects —
        # a dual-tracked Object (connector work item conversationally
        # superseded via the capture fold) must NOT be silently resurrected
        # into recall_state's default view by a later connector lifecycle
        # event. Aligns with the #1350 clobber doctrine (a re-mention cannot
        # reset superseded→live). Objects NOT in a terminal status still fold
        # normally — that is `status IS NULL` (a bare stub created by this
        # MERGE), the canonical `'live'` a writer sets on create, or
        # `in_progress`/`completed`.
        #
        # #3309: the exclusion set is the CANONICAL Object terminal vocabulary
        # (``commit_ops.OBJECT_TERMINAL_STATUSES`` — superseded, deprecated,
        # archived, retracted), not the single hand-typed ``'superseded'``
        # literal this guard carried. The narrow literal contradicted the
        # guard's own stated purpose: it protects recall_state's DEFAULT VIEW,
        # and that view excludes all four (``tests/test_status_projection.py``
        # says so in `..._does_not_clobber_superseded`'s docstring). It was
        # also wrong on the merits — #2977 makes a ``retracted`` Object a
        # REMOVED Object (``assembly.py``: unresolvable, nothing to report), so
        # a connector event that resurrected it to in_progress/completed made a
        # removed Object visible again, while the same event correctly skipped
        # only ``superseded``.
        #
        # Imported at function level for the same reason the supersede fold
        # does it (#2242): no module-level cycle, and ONE source of truth —
        # never a restated literal.
        #
        # #2729: the fold vocabulary is no longer a hand-typed ``if/elif``.
        # Both halves — the built-in connector compatibility folds AND every
        # pack-declared per-kind fold — dispatch through `_fold_object_status`,
        # which compiles its index from `status_folds.py` (the ONE home). The
        # built-in behaviour is preserved VERBATIM for any Object whose kind
        # declares no lifecycle; a kind that declares one OWNS its state and
        # the connector fold no longer applies to it.
        #
        # The event's `object` prop is its declared target; `about_entities`
        # is the loose list the extraction pipeline emits instead (`sdk.py`
        # passes the payload's `about_entities` through, and the projection
        # folds a declared rule onto any of them that is an Object of the
        # declaring kind — without reporting a miss, which is scoped to the
        # explicit `object`).
        _about = inner.get("about_entities") or inner.get("aboutEntities") or []
        if isinstance(_about, str):
            _about = [_about]
        if _wk and (_obj_name or _about):
            # #3590: pass the RESOLVED id of the event's explicit `object`, so
            # the status fold addresses one entity rather than every carrier of
            # a name. An unresolved name is NOT silently dropped: `object_is_entity`
            # tells the fold that this arm carried an entity NAME at all (a
            # Document carries a :Source url), and the fold re-resolves a
            # missing id itself, NON-exemptly, so the state-moving miss is
            # recorded as the identity miss and fails the run (#3590 review F1).
            # ⛔ The Document arm is the ONLY arm without an entity name: its
            # `object` is a :Source url, not an entity (the branch above writes
            # the Source), and `stub_id` is None there by construction. Keying
            # this on `not object_type` instead — as an earlier revision did —
            # discarded the id for a DECLARED `objectType='Object'`: both halves
            # of `_fold_object_status` are guarded on the id, so the work-item
            # status fold silently stopped and reported nothing (fail-open, the
            # opposite direction to the rest of the change). `objectType` is
            # reachable from a public door (`EventAPI.add_event(object_type=…)`).
            self._fold_object_status(
                _obj_name, _wk, about_names=_about,
                object_id=(None if object_type == "Document" else stub_id),
                object_is_entity=(object_type != "Document"))
        # Event -[:access]-> Object (input entities, #122; #125 structured
        # dicts). #15674: `uses` is an alias of `access(read)`, so the stored
        # edge is `access` — never a separate `:uses` edge.
        uses = inner.get("uses")
        if uses:
            if isinstance(uses, str):
                uses = [uses]
            elif isinstance(uses, dict):
                uses = [uses]  # bare dict → normalize to list
            for use_item in uses:
                if isinstance(use_item, dict):
                    # #125 structured uses: {name, kind} → objectKind from kind.
                    # #9572: an ABSENT kind stays absent — a fabricated
                    # `"other"` here becomes a real kind on a node that may
                    # already exist, and the ON MATCH arm would then overwrite
                    # a stored `capability`.
                    use_name = use_item.get("name", "")
                    use_kind = use_item.get("kind") or None
                else:
                    # legacy string uses name no kind at all (#9572)
                    use_name = str(use_item)
                    use_kind = None
                # #7369: `use_name` is the Object MERGE key.
                if not _writable_id(use_name):
                    _log_identity_skip(
                        "Event use", use_name, "name (MERGE key)")
                else:
                    # #3590: RESOLVE a `uses[]` Object — never mint it in the
                    # fold (see the subject/object mentions above).
                    from tortoise.entity_identity import resolve_fold_name
                    stub_id = resolve_fold_name(self.g, "Object", use_name,
                                                context="EventRecorded.uses",
                                                mention=True)
                    if stub_id:
                        # #9572: coalesce, not a hard SET — a `uses[]` entry
                        # that names no kind must not reset a stored
                        # discriminator.
                        self.g.query(
                            "MATCH (o:Object {id:$id}) "
                            "SET o.objectKind=coalesce($kind, o.objectKind)",
                            params={"id": stub_id, "kind": use_kind},
                        )
                        self.g.query(
                            "MATCH (o:Object {id:$id}), (e:Event {eventId:$eid}) "
                            "MERGE (e)-[:access]->(o)",
                            params={"id": stub_id, "eid": eid},
                        )
                        # #15674: one fact, one edge — retire a legacy `:uses`
                        # edge for the same pair so a re-captured Event does not
                        # hold both spellings.
                        self.g.query(
                            "MATCH (e:Event {eventId:$eid})-[old:uses]->(o:Object {id:$id}) "
                            "DELETE old",
                            params={"id": stub_id, "eid": eid},
                        )
        # ── Auto-create participatesIn edges (#212) ──
        # (Subject)-[:participatesIn]->(Event) for each participant id,
        # falling back to the event.subject field when no explicit participants.
        participants = inner.get("participants") or []
        if isinstance(participants, str):
            participants = [participants]
        if participants:
            for pid in participants:
                self.g.query(
                    "MATCH (s:Subject {id: $sid}), (e:Event {eventId: $eid}) "
                    "MERGE (s)-[:participatesIn]->(e)",
                    params={"sid": pid, "eid": eid},
                )
        elif subj:
            # Fallback: performer is an implicit participant, wired on the SAME
            # resolved id as the `performs` arm (#3590 round-5 review F2).
            # ⛔ The retired form was `MATCH (s:Subject {name: $name}) … MERGE`
            # — a NAME-keyed write that wired EVERY live carrier of the name from
            # one reference, and that contradicted the arm above, which refuses
            # to guess between carriers (route-then-refuse, D2/#8864). One
            # reference must not be simultaneously refused and broadcast.
            # Unresolved (`_performer_id is None`) ⇒ nothing is wired, and the
            # resolver's own non-fold record already names the miss (D9: the
            # fold never mints; and since D1 — RULED 2026-10-26 — no door
            # registers a mention either, so nothing discharges it upstream;
            # #9876 review P2).
            self.g.query(
                "MATCH (s:Subject {id: $sid}), (e:Event {eventId: $eid}) "
                "MERGE (s)-[:participatesIn]->(e)",
                params={"sid": _performer_id, "eid": eid},
            )

        # #228: persist arbitrary caller-supplied props (iterate inner dict
        # so nested {event:{...}} and flat formats both work)
        # #10389 review P3-1(a): a DENIED key is DROPPED here, and that drop was
        # SILENT — `_persist_extra_props` filters `_META_KEYS | _EVENT_HANDLED`
        # and returns nothing about the filtered keys, so
        # `create_event(..., story_arc=<prose>)` answered SUCCESS and discarded
        # the key. Named instead, because silence is the failure shape this
        # change closes elsewhere: `_upsert_source` WARNS on its allowlist
        # refusal and the commit path reports `narrative_not_recorded` rather
        # than a quiet 200. A LEGACY journal line reaching this same fold replays
        # to the same warning, which states the declared trade (the key stays
        # READABLE on a node that already carries it, and is never WRITTEN)
        # rather than absorbing it.
        _managed_dropped = sorted(
            k for k in inner
            if k in _EVENT_SERVER_MANAGED_PROPS and inner[k] is not None)
        if _managed_dropped:
            logger.warning(
                "Event %r supplied %s — DROPPED, not written to the node "
                "(#10000/D1, §9.1: the S1 narrative lives in "
                "`public.session_narrative`, never on a node). No error is "
                "raised and nothing is stored for the key, so a caller that "
                "reads it back of this Event gets None.",
                eid, _managed_dropped)
        # Extra properties were persisted atomically in all three Event write branches above.
        return True

    def _materialize_provenance_source(
        self,
        event: dict,
        inner: dict,
        eid: str,
        *,
        record_ts: str | None = None,
    ) -> tuple[str, str] | None:
        """#14691 Wave 2 PR-B: additively wire ``(Source)-[:references]->(Event)``.

        Unlike :meth:`_materialize_connector_source`, this helper never sweeps
        or deletes existing ``(old:Source)-[:references]->(Event)`` edges, so
        an Event referenced by multiple sessions or documents accumulates every
        provenance edge cleanly on both live writes and replay.
        """
        raw_url = inner.get("provenance_source_url") or event.get("provenance_source_url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            return None
        raw_kind = inner.get("provenance_source_kind") or event.get("provenance_source_kind")
        prov_kind = raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else None
        from tortoise.projection.edges import _mint_source_identity
        src = _mint_source_identity(self.g, raw_url.strip(), prov_kind, now=record_ts)
        if src is None:
            return None
        self.link_source_to_event(src.url, eid)
        return (src.url, src.id)

    def _materialize_connector_source(self, inner: dict, eid: str) -> tuple[str, str] | None:
        """#388: materialize a Source and return its address and ID only on success.

        The single choke point through which 100% of connector events flow
        (github/linear/slack poll + webhook + entity paths all converge on
        ``proj.apply`` → ``_upsert_event``). Connectors already emit
        ``source``/``sourceKind`` (and now ``sourceUrl``) on every EventRecorded;
        this materializes ``(Source)-[:references]->(Event)`` so the
        ``(Point)-[:extractedFrom]->(Source)-[:references]->(Entity)``
        provenance chain (ONTOLOGY §3.4) resolves for connector entities.

        Gate: fires ONLY on a registered connector ``sourceKind`` or an
        explicit ``sourceUrl`` field — never on bare ``source``. The second
        choke-point producer ``mining.py`` emits EventRecorded with ``source``
        but NO sourceKind/sourceUrl (mining.py:417-440) and must stay excluded
        (spurious non-URL Source nodes otherwise).

        Merge semantics (idempotent, no churn on re-poll):
          - ``sourceKind`` is set ONLY on CREATE — a pre-existing Source's kind
            is authoritative (#398 never-overwrite contract; ON MATCH uses
            coalesce so an existing kind is never re-stamped, and a stub
            without kind still gets one);
          - no version bump on re-materialization (unlike ``_upsert_source``,
            which bumps on hash-diff — TypeGraph churn pitfall) — EXCEPT the
            #5214 content version below, which is gated on a REAL change and
            writes nothing when the item is unchanged.

        #5214 — the connector content version. Before this, the Source was
        created with ``contentHash = ''`` and never had one written, so the
        #5199 derivation anchor on ``(Source)-[:references]->(Event)`` was
        ``NULL`` for 100% of connector-derived Events: *"are these entities
        about the content we currently hold?"* was unanswerable on this path,
        and §9.6 recorded it as an open boundary. This is the SOURCE half of
        the pair §9.6's known limitation already assumes exists ("a connector
        re-poll that bumps the Source with no target rebuild"): the version
        advances on a content-changing re-fetch, the ON CREATE-only edge anchor
        deliberately does NOT, and the earlier derivation therefore reads
        ``stale`` — the conservative direction the model prefers (``stale !=
        wrong``, §4.6).

        The digest is `_connector_content_hash(inner)` — sha256 over the
        materialized connector payload, i.e. the content we actually read
        (see that function for why the payload, and not a per-kind registry, is
        the honest input).

        Gate — TWO conditions, both derived from the writer's own contracts:

        1. **A REAL per-item URL** (``_is_real_source_url``, the same
           discriminator the conf-60 direction guard uses). A container-level
           fallback key (``slack:{channel}``, ``linear:{team_key}``) names no
           item — every message in the channel shares that one Source — so
           stamping it with one message's digest would advance the version on
           every poll and mark every sibling derivation stale. Those Sources
           keep ``contentHash = ''`` and stay honestly unanchored, as before.
        2. **The node's OWN ``sourceKind`` is a registered connector kind** —
           i.e. this choke point materialized it. The choke point already
           treats an existing ``sourceKind`` as authoritative (#398: "an
           EXISTING Source's kind is authoritative", never re-stamped), so the
           writer that OWNS the kind owns this node — and it is the same
           ownership question for the version. Without the gate, a connector
           event whose URL names a node another writer owns (a document
           ``:Source``, a ``_link_source`` stub) would CLOBBER that writer's
           ``contentHash`` — silently re-versioning a document against a
           connector poll, and contradicting the sweep below ("the survivor's
           own [metadata] wins — inheritance only fills a gap").

        ⚠️ **The consequence of gate 2 is deliberate: a node whose kind belongs
        to another writer stays UNVERSIONED.** That node reads ``unknown`` (no
        recorded version), never ``current`` — the honest state, and the same
        one it had before #5214. The alternative — stamping it anyway — buys an
        anchor at the price of a false current on a node whose content this
        path does not own, which is the one direction §4.6 forbids. It also
        heals in place: a connector ``:Source`` that a pre-#5214 writer left at
        ``contentHash = ''`` is completed on the next poll, with no backfill.

        The write is gated in the query (``WHERE`` the stored hash differs), so
        an unchanged re-poll performs NO write at all — no property moves, no
        version bumps, no churn. On a real transition the pair moves together
        (``contentHash`` + the §4.6 ordinal ``version``), using the clause
        ``_upsert_document`` already uses for the document path: half-writing
        the pair is the #7362 bug class (*the hash advances, the counter does
        not*), so the two columns share one predicate.

        ``(Source)-[:references]->(Object {id})`` is wired ONLY when the event
        carries an explicit ``sourceObjectId`` (set exclusively by the github
        entity path). ``event.object`` is NEVER used as an Object key — on
        poll/webhook paths it is the entity TITLE string and
        ``_event_plain_merge`` already stubs ``Object {name: title}`` under its
        own name-keyed id; using it would wire references to the wrong stub.
        """
        sk = inner.get("sourceKind")
        url = _connector_source_ref(inner)
        if not url:
            return None
        # S0b (#5012): connector events are 100% of this choke point — resolve
        # the inbound spelling to the ONE node its canonical identity names, so
        # the connector registration path cannot mint a second :Source either.
        _src, canonical, pinned_kind, pinned_genre = _resolve_source_stub(self.g, url)
        key, sid = _src.url, _src.id
        # #7369/#15702: `sid` is the Source MERGE key (`MERGE (s:Source {id:
        # $id})`); `key` is the `url` LOOKUP property written beside it.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(key) or not _writable_id(sid):
            _log_identity_skip("Connector source", key or sid,
                               "id/url (MERGE key)")
            return None
        # #388 conf-60 direction guard: NEVER let a fallback key displace a
        # real URL. chat_getPermalink returns None on ANY exception (rate
        # limits, transient outages), so a failed permalink poll emits the
        # container-level fallback (`slack:{channel}`) for an event that
        # already carries a real-permalink Source. Without this guard the
        # sweep below would DELETE the real-URL Source (and its accumulated
        # credibilityTier / sourcePath / title) + references edge — churning
        # provenance, and the next successful poll re-creating it →
        # oscillation. When the incoming url is a fallback key and the event
        # already has a real-URL Source, skip materialization entirely (the
        # fallback adds nothing; the real URL stays authoritative).
        if not _is_real_source_url(url):
            existing = self.g.query(
                "MATCH (s:Source)-[:references]->(e:Event {eventId: $eid}) "
                "RETURN s.url",
                params={"eid": eid},
            ).result_set
            if any(_is_real_source_url(row[0]) for row in existing):
                return None
        _conn_sk = pinned_kind.raw_or(sk or "document")
        _conn_kcid = pinned_kind.concept or self._resolve_live_kind_concept_id(
            _conn_sk, table="source", fallback_to_other=False,
        )
        # Connector event-feed records carry erasure-scope coordinates; copy
        # them onto the implicitly materialized Source so the erasure sweep can
        # find and delete it too (an ordinary connector event carries none, so
        # its Source keeps its exact existing surface).
        _scope_keys = ("externalCoordinate", "orgId", "graphId",
                       "connectorId", "logicalSourceKey", "admissionScope")
        _scope_extra = {
            k: inner.get(k) for k in _scope_keys
            if inner.get(k) is not None
        }
        # Analytic readings share a snapshot URL across customers. The
        # coordinate owns the measurement, not the snapshot it references.
        if inner.get("eventKind") == "measurement" and inner.get("originKey"):
            _scope_extra.pop("externalCoordinate", None)
        _scope_clause = ""
        _scope_params: dict = {}
        if _scope_extra:
            params: dict = {}
            conds: list[str] = []
            if "externalCoordinate" in _scope_extra:
                conds.append(
                    "(s.externalCoordinate IS NULL "
                    "OR s.externalCoordinate = '' "
                    "OR s.externalCoordinate = $scope_ext)")
                params["scope_ext"] = _scope_extra["externalCoordinate"]
            if "connectorId" in _scope_extra:
                conds.append(
                    "(s.connectorId IS NULL "
                    "OR s.connectorId = $scope_conn)")
                params["scope_conn"] = _scope_extra["connectorId"]
            if "logicalSourceKey" in _scope_extra:
                conds.append(
                    "(s.logicalSourceKey IS NULL "
                    "OR s.logicalSourceKey = $scope_lsk)")
                params["scope_lsk"] = _scope_extra["logicalSourceKey"]
            guard = " AND ".join(conds) or "true"
            assignments: list[str] = []
            for idx, (k, v) in enumerate(_scope_extra.items()):
                pname = f"scope_p{idx}"
                params[pname] = v
                assignments.append(
                    f"s.{k} = CASE WHEN {guard} THEN ${pname} ELSE s.{k} END")
            _scope_clause = "SET " + ", ".join(assignments) + " "
            _scope_params = params
        _conn_res = self.g.query(
            "MERGE (s:Source {id: $id}) "
            "ON CREATE SET s.url = $url, s.sourceKind = $sk, s.kindConceptId = $kcid, "
            "    s.documentKind = $dk, s.genreConceptId = $gcid, s.title = $url, "
            "    s.canonicalUrl = $cu, s.urlAliases = [$raw_url], "
            # #5214: the placeholder stays — the real content version, when one
            # exists, is written by the gated statement below (ONE home for the
            # hash+ordinal pair, so the create and the transition cannot
            # disagree).
            "    s.contentHash = '', s.ingestedAt = $now "
            "ON MATCH SET s.url = coalesce(s.url, $url), "
            "    s.sourceKind = coalesce(s.sourceKind, $sk), "
            "    s.kindConceptId = coalesce(s.kindConceptId, $kcid), "
            "    s.canonicalUrl = coalesce(s.canonicalUrl, $cu), "
            "    s.ingestedAt = coalesce(s.ingestedAt, $now), "
            "    s.urlAliases = CASE WHEN $raw_url IN coalesce(s.urlAliases, []) "
            "        THEN s.urlAliases "
            "        ELSE coalesce(s.urlAliases, []) + [$raw_url] END "
            + _scope_clause +
            "RETURN s.kindConceptId, s.genreConceptId",
            params={"id": sid, "url": key, "raw_url": _src.alias,
                    "cu": canonical,
                    "sk": _conn_sk, "kcid": _conn_kcid, "dk": pinned_genre.raw,
                    "gcid": pinned_genre.concept, "now": _now_iso(),
                    **_scope_params},
        ).result_set
        _conn_eff_kcid = (_conn_res[0][0] if _conn_res else None) or _conn_kcid
        _conn_eff_gcid = _conn_res[0][1] if _conn_res else None
        self._sync_entity_kind_concept_edges(
            "Source", "id", sid,
            kind_concept_id=_conn_eff_kcid,
            genre_concept_id=_conn_eff_gcid,
        )
        # #5214: the connector content version — see the docstring. `ch` is
        # `''` for a container-level fallback key (no per-item identity → no
        # version), so those Sources never reach the statement at all.
        ch = _connector_content_hash(inner) if _is_real_source_url(url) else ""
        if ch:
            # Gate 2 of the docstring: the node must be one THIS writer
            # materialized (`sourceKind` a registered connector kind — the
            # choke point's own ownership contract, #398). `IN $ck` is the
            # NODE's kind, never the incoming `$sk`: a node another writer owns
            # keeps its own `contentHash` untouched.
            #
            # The rest of the predicate is repeated in the `WHERE` and mirrored
            # in the `SET`'s CASE pair: the WHERE is what makes an unchanged
            # re-poll a true no-op (nothing is written, nothing is dirtied), and
            # the CASE pair is what keeps the two columns moving together if the
            # query is ever run without it. The two readers do NOT agree on
            # WHEN they read, and that asymmetry is the whole defect:
            #   * the `WHERE` is evaluated on the MATCH — always the PRE-write
            #     `s.contentHash`, on every engine;
            #   * the `SET`'s CASE pair is NOT, on a server engine. falkordb 6.x
            #     (the production `TORTOISE_DB_URI` backend) applies the items
            #     LEFT TO RIGHT and each sees the earlier writes, so a
            #     `contentHash`-first list made this clause's own
            #     `s.contentHash <> $ch` guard read the hash it had just
            #     installed. The embedded engine (falkordblite) and
            #     falkordb-server v4.20.6 (the CI docker lane) read PRE-write
            #     values and are order-insensitive — which is why three green
            #     pins sat on a broken production path (#8870).
            #
            # ⛔ ORDER IS LOAD-BEARING: `s.version` is computed BEFORE
            # `s.contentHash` is written, so its guard still sees the STORED
            # hash — the one order that is correct on BOTH engines. MEASURED
            # 2026-10-18 on falkordb/falkordb:6.0.1: the `contentHash`-first
            # order left the ordinal at 1 through EVERY content change
            # (`['sha2', 1]`, expected 2); this order gives 2. Pinned
            # behaviourally by
            # `test_a_content_changing_repoll_advances_the_hash_and_the_ordinal`
            # (on the live engine, and `tests/test_8870_version_anchor_write_
            # order.py` pins it there explicitly) and order-only,
            # engine-independently, by
            # `tests/test_source_version_set_order_7362.py`.
            self.g.query(
                "MATCH (s:Source {id: $id}) "
                "WHERE s.sourceKind IN $ck "
                "  AND (s.contentHash IS NULL OR s.contentHash = '' "
                "       OR s.contentHash <> $ch) "
                "SET s.version=CASE "
                "        WHEN s.contentHash IS NULL OR s.contentHash = '' "
                "             OR s.contentHash <> $ch "
                "             THEN coalesce(s.version, 0) + 1 "
                "        ELSE coalesce(s.version, 1) END, "
                "    s.contentHash=CASE "
                "        WHEN s.contentHash IS NULL OR s.contentHash = '' "
                "             OR s.contentHash <> $ch THEN $ch "
                "        ELSE s.contentHash END",
                params={"id": sid, "ch": ch,
                        "ck": list(_CONNECTOR_SOURCE_KINDS)},
            )
        # (Source)-[:references]->(Event) — always, when the event exists, and
        # anchored ON CREATE by the shared derivation writer (#5199) from the
        # Source's current `contentHash`. Since #5214 that hash EXISTS on this
        # path for a real per-item URL (written just above), so the anchor
        # lands here instead of reading NULL — and because the edge anchors ON
        # CREATE only while the Source's version may advance, a re-fetch whose
        # content differs leaves this edge reading `stale`. That is the
        # intended pair (§9.6), not a bug.
        self.link_source_to_event(key, eid)
        # #388 conf-62/conf-60: a fallback-key materialization (`slack:{channel}` /
        # `linear:{team_key}` / bare `source`) can predate the real URL (a
        # permalink becomes available later, or a later poll resolves the
        # container key). The new materialization wires a SECOND Source to the
        # same event → duplicated provenance entries. Clean up: drop every
        # `(Source)-[:references]->(Event)` edge whose url differs from the
        # now-authoritative url, and delete the Source node outright if that
        # edge was its ONLY relationship (deg=1 → orphaned). Shared Sources
        # (still referencing other events / extractedFrom by Points) keep the
        # node — only the superseded edge goes. Direction-guarded by conf-60
        # above: this sweep runs only when the incoming url is a real URL (or
        # no real-URL Source references the event), so a fallback key can
        # never supersede a real permalink Source. EP-neutral for an untiered
        # pair; a deleted node's accumulated tier is inherited (never
        # overwritten — the survivor's own value wins).
        #
        # The survivor is chosen by canonical identity, not by which node was
        # materialized first, so a node that is ABOUT to be deleted (deg = 1)
        # hands its accumulated tier/hash/title to the survivor rather than
        # losing it. The copy is scoped to the deletion branch: a superseded
        # node that survives (deg > 1, still shared) must not graft its
        # metadata onto an unrelated live node.
        #
        # ⛔ `IS NULL OR` IS LOAD-BEARING, NOT DEFENSIVE (#15735 review, P2).
        # In Cypher a comparison against NULL is NULL — not TRUE — so a bare
        # `old.id <> $id` silently EXCLUDES every id-less `:Source`. That is
        # exactly the population this slice heals, and it is the population
        # that reaches this sweep: a pre-slice `link_source_to_event` MERGE
        # wrote no `id` on the node it minted, and only the INBOUND node is
        # healed by `resolve_source` — `old` never is. Filtering it out left
        # the duplicate's pointer in place, its `references` edge undeleted,
        # and its `contentHash`/`sourcePath` un-grafted onto the survivor — a
        # behavioural regression on the very duplicates #388/#5214 exist to
        # clean, with nothing failing to say so.
        # A container stub can have its own vocabulary links. Those do
        # not represent another consumer of this fallback. Keep counting
        # every other relationship, including incoming evidence links.
        # The ownership row also exists for registered Sources with no
        # explicit classification. A registration may adopt the fallback
        # ID. Only detach its old Event link, never transfer its metadata.
        container = inner.get("source")
        if not _writable_id(container):
            container = None
        fallback_id = (
            deterministic_source_id(container)
            if container and _is_real_source_url(url)
            and not _is_real_source_url(container) and sk in _CONNECTOR_SOURCE_KINDS
            else None
        )
        import sys as _sys_mcs_fence

        _mcs_sdk = _sys_mcs_fence.modules.get("tortoise.sdk")
        _mcs_fence = (
            _mcs_sdk._analytic_cache_apply_fence.get()
            if _mcs_sdk is not None and hasattr(_mcs_sdk, "_analytic_cache_apply_fence")
            else None
        )
        _mcs_guard_sql = ""
        _mcs_params: dict = {
            "id": sid, "eid": eid, "fallback_id": fallback_id,
            "container": container, "sk": sk,
        }
        if (
            isinstance(_mcs_fence, dict)
            and _mcs_fence.get("allow_same_id_repair")
            and _mcs_fence.get("event_id") in ("", eid)
        ):
            from tortoise.connectors.analytic_base import (
                _cypher_effective_event_source_revision,
                _cypher_event_not_terminal,
            )

            _mcs_params["__frev"] = int(_mcs_fence.get("fencing_revision") or 0)
            _mcs_params["__coord"] = str(_mcs_fence.get("fencing_coordinate") or "").strip()
            _mcs_guard_sql = (
                f"AND {_cypher_effective_event_source_revision('e')} <= $__frev "
                f"AND {_cypher_event_not_terminal('e')} "
                "AND coalesce(e.supersededBy, '') = '' "
                "AND ($__coord = '' OR coalesce(e.snapshotCoordinate, '') = $__coord) "
            )
        self.g.query(
            "MATCH (old:Source)-[r:references]->(e:Event {eventId: $eid}) "
            "WHERE (old.id IS NULL OR old.id <> $id) "
            + _mcs_guard_sql
            + "MATCH (s:Source {id: $id}) "
            "WITH old, r, s, 'skos:Source:' + coalesce(old.id, old.url) AS pinKey "
            "OPTIONAL MATCH (pin:Meta {key:pinKey}) "
            "WITH old, r, s, pin, size([(old)-[x]-(y) | x]) "
            "- CASE WHEN old.id = $fallback_id AND old.url = $container "
            "AND old.sourceKind = $sk AND coalesce(old.contentHash, '') = '' "
            "THEN size([(old)-[:HAS_KIND|HAS_GENRE]->(:Concept) | 1]) "
            "ELSE 0 END AS deg "
            "DELETE r "
            "WITH old, s, pin, deg "
            "WHERE deg = 1 AND pin IS NULL "
            # A manually tiered channel can predate registration metadata.
            # Preserve that owner even if this poll omitted the container.
            # Real URL duplicates can still consolidate their metadata.
            "AND (old.credibilityTier IS NULL OR old.url IS NULL "
            "OR toLower(old.url) STARTS WITH 'https://' OR toLower(old.url) STARTS WITH 'http://') "
            "SET s.credibilityTier = coalesce(s.credibilityTier, old.credibilityTier), "
            "    s.title = coalesce(s.title, old.title), "
            "    s.sourcePath = coalesce(s.sourcePath, old.sourcePath), "
            "    s.ingestedAt = coalesce(s.ingestedAt, old.ingestedAt), "
            "    s.contentHash = CASE WHEN coalesce(s.contentHash, '') = '' "
            "        THEN coalesce(old.contentHash, '') ELSE s.contentHash END "
            "DELETE old",
            params=_mcs_params,
        )
        # (Source)-[:references]->(Object {id}) — only on explicit
        # sourceObjectId (github entity path; event.object is never an Object
        # key — see docstring).
        obj_id = inner.get("sourceObjectId")
        if obj_id:
            self.g.query(
                "MATCH (s:Source {id: $id}), (o:Object {id: $oid}) "
                "MERGE (s)-[:references]->(o)",
                params={"id": sid, "oid": obj_id},
            )
        return url, sid

    def _event_guarded_merge(self, inner: dict, candidate: str, props: dict,
                             sf: str | None) -> "tuple[str, bool]":  # noqa: UP037
        """The meeting-scoped source_file-aware guard (§4.2 cycle-12/13/17/18).

        THREE-statement construction (dialect-supported — no ``ON MATCH
        WHERE`` in the FalkorDB dialect): (1) MERGE candidate ON CREATE SET;
        (2) guarded classification WHERE eventKind='meeting' AND
        source_file=$sf — HIT ⇒ in-place update, MISS ⇒ guard-rejected;
        (3) suffix follow-up MERGE on the deterministic suffixed id
        (``sha256(source_file)[:8]``) with the same classification guard and a
        capped [:12]/[:16] escalation on suffixed-id collisions (E2E-12 grind).

        Statement 1 carries the FULL prop set — including ``source_file``, the
        guard's comparison property (cycle-18 threading pin): a concurrent
        same-file writer must HIT its own classification (source_file present)
        instead of suffix-forking on a mid-write window.
        """
        import hashlib
        # FULL prop set: the fixed keys + the extras (title/topics/
        # content_metadata/file_hash/source_file/eventStatus/…) — the same
        # surface the plain path persists via _persist_extra_props.
        full = dict(props)
        skip = self._META_KEYS | self._EVENT_HANDLED
        for k, v in inner.items():
            # #2962: this inline site builds its own extras, so it must apply
            # the SAME `_is_persistable_prop_value` filter `_persist_extra_props`
            # uses — a dict/nested-valued unknown prop would otherwise reach
            # the engine and crash `SET e += $props` (no crash, dropped).
            if k not in skip and v is not None and k not in full \
                    and _is_persistable_prop_value(v):
                full[k] = v
        # (1) MERGE candidate — creates if absent, no-op if present (ON CREATE
        # SET is the supported directive; the props NEVER land on a colliding
        # node). #15734: keyed on `id`; `eventId` rides `$props` as the mirror.
        self.g.query(
            "MERGE (e:Event {id: $eid}) ON CREATE SET e += $props",
            params={"eid": candidate, "props": full},
        )
        # (2) guarded classification — is the candidate OURS?
        hit = self.g.query(
            "MATCH (e:Event {eventId: $eid}) "
            "WHERE e.eventKind = 'meeting' AND e.source_file = $sf "
            "RETURN e.id",
            params={"eid": candidate, "sf": sf},
        ).result_set
        if hit:
            self.g.query(
                "MATCH (e:Event {eventId: $eid}) SET e += $props",
                params={"eid": candidate, "props": full},
            )
            return (candidate, False)
        # (3) GUARD-REJECTED → suffix follow-up (per-file-deterministic ⇒
        # concurrent writers converge on the same id; first creates, second
        # no-ops).
        for width in (8, 12, 16):
            suffixed = f"{candidate}-{hashlib.sha256((sf or '').encode('utf-8')).hexdigest()[:width]}"
            # ⛔ #15734 — THE SPLIT-BRAIN, and this is where it was minted.
            # `full["id"]` still holds the CANDIDATE here, so the suffix MERGE
            # wrote `eventId = <suffixed>` while `id` kept `<candidate>`: two
            # DISTINCT `:Event` nodes then shared one `id`. Everything keyed on
            # `id` (the belief fold's `_fold_confidence_changed`, Postgres
            # `public.event`, the identity registries) then addressed whichever
            # of the pair it happened to hit, and `consistency._graph_view`
            # documented the collision as a known residual (#8879) that no
            # in-tree writer was supposed to be able to mint. This branch did.
            #
            # Both identity properties therefore FOLLOW THE RESOLVED ID, and
            # they are stamped BEFORE the write rather than after it, because
            # `ON CREATE SET e += $props` is the only statement that carries
            # them on a first write. The MERGE key and the props can never now
            # disagree, so `e.id == e.eventId == suffixed` is an invariant of
            # every node this branch can produce.
            sfull = {**full, "id": suffixed, "eventId": suffixed}
            held = self.g.query(
                "MATCH (e:Event {eventId: $eid}) RETURN e.source_file",
                params={"eid": suffixed},
            ).result_set
            if held and held[0][0] != sf:
                continue  # suffixed id taken by a DIFFERENT source — escalate
            hit2 = self.g.query(
                "MATCH (e:Event {eventId: $eid}) "
                "WHERE e.eventKind = 'meeting' AND e.source_file = $sf "
                "RETURN e.id",
                params={"eid": suffixed, "sf": sf},
            ).result_set
            if hit2:
                self.g.query(
                    "MATCH (e:Event {eventId: $eid}) SET e += $props",
                    params={"eid": suffixed, "props": sfull},
                )
            else:
                self.g.query(
                    "MERGE (e:Event {id: $eid}) ON CREATE SET e += $props",
                    params={"eid": suffixed, "props": sfull},
                )
            # extra-props tail re-targets to the RESOLVED id (never the
            # candidate when it exists as the colliding file's Event).
            self._persist_extra_props(
                "MATCH (n:Event {eventId: $eid})", {"eid": suffixed},
                inner, self._EVENT_HANDLED,
            )
            return (suffixed, True)
        # [:16] also taken — never a silent clobber; return the candidate with
        # the rejected flag so the caller records an errors[] warning (the
        # MERGE above is a no-op and no props were written anywhere).
        return (candidate, True)

    def _resolve_source_event_genre_concept_id(self, ev: dict) -> str | None:
        """Resolve an optional document genre concept id for ``_upsert_source``."""
        src_genre = ev.get("documentKind") or ev.get("document_kind")
        return self._resolve_live_kind_concept_id(
            src_genre,
            table="document",
            explicit_id=ev.get("genreConceptId") or ev.get("genre_concept_id"),
            fallback_to_other=False,
        )

    def _upsert_source(self, ev: dict, *, merge_run_id: str | None = None) -> "QueryResult | None":  # noqa: F821, UP037
        """MERGE Source node for layered provenance (Ontology v2.1).

        Source properties: url (permalink), sourceType, contentHash, title,
        ingestedAt, version, externalId. Creates stub if missing.

        Epic #900 T3 extensions (all inside the single statement — pin d,
        write-path containment):
          - the ON MATCH version bump is CONDITIONAL on a stored-hash
            difference (§5.1 pin b — ON MATCH bumps version/updatedAt/
            contentHash/title/_searchText ONLY when ``s.contentHash`` differs
            from the incoming ``$hash``; a stub Source with NULL contentHash
            is completed — the JOINT-E2E sweep's stub-handling);
          - ``s.sourcePath = coalesce($sp, s.sourcePath)`` (§4.1 — the
            sanctioned source_path route maps to camelCase on the node);
          - ``s.rawState``/``s.rawStateAt`` (#3998, D30): the ABSENT-RAW state
            — the third value on the source record, after identity (url) and
            version (contentHash). Written ON CREATE only when the caller
            carries one, and PRESERVED ON MATCH whenever the incoming
            ``$rawState`` is NULL — the contentHash anchor rule applied to
            availability, so a re-ingest cannot resurrect a raw that was
            deleted between the two writes. Deliberately INDEPENDENT of the
            hash-diff gate above: a state change with an unchanged body must
            still land;
          - ``s._searchText`` — coalesce ON CREATE, and on a hash-diff MERGE
            overwrite only when the incoming text is present (``coalesce($st,
            s._searchText)``, #3518: a text-less write must never NULL the
            value a prior capture/index write established); E2E-5 retitle
            refresh still overwrites.
          - ``s.__runId = $rid`` on the ON CREATE branch ONLY when
            ``merge_run_id`` is given — the creator's per-run token. The
            embedded FalkorDBLite reports ``Nodes created: 1`` for BOTH of two
            concurrent same-key MERGEs (server-side parallel-executor quirk),
            so ``nodes_created`` is NOT a race-safe creator discriminator on
            the embedded backend: the index path detects the CREATE by
            re-reading ``__runId`` (== its own token ⇒ IT created) and removes
            it immediately. Non-index callers (legacy create_source paths)
            never pass a run id → the clause is omitted entirely (no prop).

        Returns the QueryResult (the caller uses ``nodes_created`` for the
        counter-authority outcome); ``proj.apply`` threads it for
        ``create_source``'s index-path consumers. #5024 P1-A: the result's
        sole row carries ``previousProps`` — the node's properties as the
        statement found them (``null`` for a create), captured inside the
        write so the SDK's record decision cannot use a stale snapshot.
        """
        sid = ev.get("id")
        url = ev.get("url", "")
        # #7369: the Source MERGE key is a RESOLVED key, but a truthy yet
        # unwritable `url`/`sid` would still become it (`$id = sid or key`),
        # and the engine refuses such a key. Require at least one WRITABLE
        # identity, then make sure the truthy winner is not the unwritable one.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(url) and not _writable_id(sid):
            _log_identity_skip("Source", url or sid, "url/id")
            return None
        raw_key = url or sid
        if not _writable_id(raw_key):
            raw_key = sid if _writable_id(sid) else url
        # ── S0a/S0b (#5012): canonical source identity ──
        # S0a runs FIRST and is mechanical (no model, no graph).  S0b then
        # resolves the inbound spelling to the ONE node its canonical identity
        # names (adopting a pre-canonical node on the way).  The MERGE key
        # STAYS ``url`` so every existing by-url read/mutation site keeps
        # working; ``canonicalUrl``/``urlAliases`` are the new identity props.
        # Identity is a canonicalised URL — NEVER an embedding (STORAGE §9.4).
        # The resolver is shared with the stub/link writers (edges.py) so a
        # URL variant cannot mint a second ``:Source`` on ANY write path.
        #
        # #15702 slice 2: the resolver yields BOTH halves. `key` is the mutable
        # ``url`` LOOKUP property (what every by-url reader and every journal
        # field still names); `sid` is the IMMUTABLE canonical id every
        # ``:Source`` MERGE now keys on. `resolved.exists` says whether a row for
        # this identity is ALREADY there — if it is, its id wins over whatever
        # this record carries, so a replay cannot mint a second node beside a
        # node the graph already has (the duplicate-`:Source` class #5012
        # closed for url variants, reopened here from the id side).
        from tortoise.source_identity import (
            deterministic_source_id,
            source_edit_identity,
        )

        _scope_keys = ("externalCoordinate", "orgId", "graphId",
                       "connectorId", "logicalSourceKey", "admissionScope")
        _scope_vals = {
            k: ev.get(k) for k in _scope_keys
            if isinstance(ev.get(k), str) and ev.get(k)
        }
        _scope_params = {
            f"sc_{i}": v for i, (k, v) in enumerate(_scope_vals.items())
        }
        _scope_param_by_key = {
            k: f"sc_{i}" for i, k in enumerate(_scope_vals)
        }
        _scope_create_clause = "".join(
            f", s.{k} = coalesce(${_scope_param_by_key[k]}, s.{k})"
            for k in _scope_vals
        )
        _scope_match_clause = "".join(
            f", s.{k} = CASE WHEN ${_scope_param_by_key[k]} IS NULL THEN s.{k} "
            f"ELSE ${_scope_param_by_key[k]} END"
            for k in _scope_vals
        )

        # A URL-only registration adopts the current address before
        # deriving an ID. Only an explicit ID can outrank that owner.
        sid = ev.get("id")
        explicit_id = _writable_id(sid)
        if not explicit_id:
            sid = deterministic_source_id(raw_key)
        resolved, _, _, _ = _resolve_source_stub(self.g, raw_key, registration=True)
        if resolved.exists and (not _writable_id(resolved.id) or not _writable_id(resolved.url)):
            field = "id" if not _writable_id(resolved.id) else "url"
            _log_identity_skip("Source", getattr(resolved, field), f"{field} (resolved MERGE key)")
            return None
        # An empty resolved ID denotes an ambiguous address. Store that
        # rejection too, so a retry after one owner moves cannot adopt it.
        identity = source_edit_identity(ev, registration=True)
        token, alias = self._source_binding_keys(identity, ev)
        candidate = resolved.id if resolved.exists else sid if resolved.id else None
        # URL-only creation may follow several moves from this address.
        # Choose the first free suffix in journal order, independent of any
        # envelope fields a durable journal round trip adds or discards.
        vacant = not explicit_id and not resolved.exists and bool(resolved.id)
        ordinal = 1
        while True:
            probe = sid if ordinal == 1 else f"{sid}-{ordinal}"
            prior = self._exec_skos_cypher(
                self.g,
                _SOURCE_OCCUPANCY + "WHERE NOT $vacant OR (s IS NULL AND p IS NULL AND bindings=0) "
                "WITH CASE WHEN $explicit AND (s IS NOT NULL OR p IS NOT NULL) THEN $id "
                "ELSE $candidate END AS target "
                "MERGE (b:Meta {key:$token}) ON CREATE SET b.owner=target "
                + _SOURCE_POSITIONS + "WITH b OPTIONAL MATCH (owner:Source {id:b.owner}) "
                "OPTIONAL MATCH (pin:Meta {key:'skos:Source:' + b.owner}) "
                "RETURN b.owner, coalesce(owner.url,pin.sourceUrl)",
                {"id": probe, "candidate": probe if vacant else candidate, "explicit": explicit_id,
                 "vacant": vacant, "token": token, "position": self._replay_seq,
                 "sourceAlias": None if ev.get("event_id") else "skos:SourceEdit:" + identity.digest},
            ).result_set
            if prior:
                break
            if not vacant:
                return None
            ordinal += 1
        sid, stored = prior[0]
        if alias:
            self._remember_source_alias(alias, sid)
        if not sid:
            return None
        key = stored or raw_key
        # #7369 review r8: `resolve_source_key` returns the STORED ``s.url``
        # read back from the graph, and ``url`` is this statement's MERGE key
        # (``MERGE (s:Source {id: $id})``), so ``_journal_safe_params``
        # deliberately forwards it — an unwritable resolved key would abort the
        # replay AFTER the wipe. The three sibling source writers guard the
        # resolved key exactly here (``edges.py:129`` ``_mint_source_stub``,
        # ``edges.py:777`` ``link_source_to_entity``, ``entities.py``
        # ``_materialize_connector_source``); this site is the fourth.
        if not _writable_id(key) or not _writable_id(sid):
            _log_identity_skip("Source", key or sid, "id/url (resolved MERGE key)")
            return None
        canonical = ev.get("canonicalUrl") or normalize_source_url(raw_key)
        search_text = _registration_text(ev)
        run_clause = ", s.__runId = $rid" if merge_run_id is not None else ""
        # ── #5024 P1-A: the pre-write state, captured ATOMICALLY ───────────
        # `create_source`'s record DECISION needs the state the write found,
        # not a snapshot read before it: the ON MATCH bump below is gated on
        # the STORED hash, so a concurrent writer between a separate pre-read
        # and this MERGE made the decision compare against a hash the write
        # never saw (measured: a h-1->h-0 transition suppressed as a no-op
        # while the live node moved to h-0 — fail-OPEN toward suppression).
        # `OPTIONAL MATCH` + `WITH` run BEFORE the `MERGE` in the SAME
        # statement, so `_prev_props` IS the committed pre-write state and no
        # other statement can interleave (null when the node did not exist),
        # and the `RETURN` hands it back on the write's own QueryResult. The
        # written node is untouched by this prefix — the ON CREATE/ON MATCH
        # clauses are byte-identical to before.
        # Only a new identity gets the legacy creation default. A partial
        # registration must leave an existing blank open for a later kind.
        _src_kind = ev.get("sourceKind", "document" if stored is None else None)
        _src_kcid = self._resolve_live_kind_concept_id(
            _src_kind,
            table="source",
            explicit_id=ev.get("kindConceptId") or ev.get("kind_concept_id"),
            fallback_to_other=False,
        )
        _src_gcid = self._resolve_source_event_genre_concept_id(ev)
        r = self.g.query(
            "OPTIONAL MATCH (_prev:Source {id: $id}) "
            "OPTIONAL MATCH (_pin:Meta {key: $pinKey}) "
            "WITH _prev, properties(_prev) AS _prev_props, properties(_pin) AS _prev_pins "
            "MERGE (s:Source {id: $id}) "
            # Lane L5 (#5097): the two CREATOR-ONLY defaults below (`version`,
            # `externalId`) are suppressed for a record that COMPLETES a stub
            # instead of creating a Source (`$stub_completion`, set only by
            # `sdk._materialize_session_source`). Its live node was created by a
            # stub MINT, and no mint writes either — `_link_source` on every
            # non-capture path, or, since #8501, that same `_mint_source_stub`
            # called by `_materialize_session_source` itself (the capture path
            # mints the stub it completes). So an ON CREATE arm that wrote them
            # would make a replay GAIN `version=1`/`externalId=''` the live node
            # never had, and (worse) restart a version ordinal for a writer that
            # does not advance one. `NULL` is the removal/no-op value, so the
            # property simply stays absent, exactly as live has it. Every other
            # record is byte-identical to before (`$stub_completion` is false).
            #
            # ⛔ #15702 slice 2 REMOVED the third member of that list, `id`. It
            # was suppressed here because a stub mint wrote NO id — so `id` was
            # the identity NOBODY had, which is the defect this slice removes.
            # `id` is now the MERGE KEY (it cannot be NULL: the pattern above
            # supplies it), and the stub mint stamps it deterministically
            # (``_mint_source_stub``), so live and replay hold the same value on
            # both arms and there is nothing left to suppress.
            "ON CREATE SET s.url = $url, "
            "              s.canonicalUrl = coalesce(_prev_pins.sourceCanonicalUrl, $cu), "
            "              s.urlAliases = [$raw_url], "
            "              s.sourceKind = CASE WHEN coalesce(_prev_pins.sourceKind, '') = '' "
            "                  THEN coalesce($sk, _prev_pins.sourceKind) ELSE _prev_pins.sourceKind END, "
            "              s.documentKind = _prev_pins.sourceDocumentKind, "
            "              s.kindConceptId = coalesce(_prev_pins.sourceKindId, "
            "                  CASE WHEN coalesce(_prev_pins.sourceKind, '') IN ['', $sk] "
            "                  THEN $kcid END), "
            "              s.genreConceptId = coalesce($gcid, _prev_pins.sourceGenreId), "
            "              s.contentHash = coalesce($hash, ''), "
            # `coalesce($title, $url)`, not `$title`: a record that carries no
            # title (every producer but the capture's — `create_source` defaults
            # it to the key, and the capture passes an explicit null) creates the
            # node with the SAME title the `_link_source` stub writes (`title=url`)
            # rather than none. Without it a `rebuild_all` — which folds this
            # record BEFORE pass 2 mints the stub — left the session `:Source`
            # with no title at all, i.e. a property live HAD and the recovery
            # path lost (#5097 review P1).
            "              s.title = coalesce($title, $url), "
            "              s.sourceDate = $sourceDate, "
            # #5024: the RECORDED ingest instant, not the replay's clock. The
            # payload has carried `ingestedAt` since #398, but the fold set it
            # from `_now_iso()` at REPLAY time, so `derived = replay(journal)`
            # was FALSE for the field (measured: live ...56.751580 vs rebuilt
            # ...57.047168 on the same 12-instance run). `coalesce` keeps a
            # legacy/foreign record without the key working exactly as before.
            "              s.ingestedAt = coalesce($ingestedAt, $now), "
            # Lane L5 (#5097): ON CREATE wrote NO `updatedAt` while the ON MATCH
            # arm gates it on the hash — so a record that created the node (the
            # `rebuild_all` order) rebuilt the session `:Source` with no update
            # instant where live had one. `coalesce($updatedAt, s.updatedAt)` is
            # a no-op for every record that carries none (so no producer gains a
            # replay-clock stamp it never wrote) and reproduces the recorded one
            # when it is there.
            "              s.updatedAt = coalesce($updatedAt, s.updatedAt), "
            # ── #3644 (§4.6 window half) ────────────────────────────────
            # The CURRENT version's valid-time start. Written from the
            # RECORDED instant (`$vf`, minted once by `create_source` and
            # carried on the record) — never `coalesce($vf, $now)`, which would
            # stamp the REPLAY clock on a record that carries no window (every
            # legacy journal line, and every stub-targeted write). A legacy
            # record therefore replays to a source with NO `validFrom`: an
            # ABSENT start is an open/unbounded start (§4.1/#3654), which is
            # both the honest value and byte-identical to what the pre-change
            # live write produced. There is no ON CREATE `validTo`: the current
            # version's window is OPEN while it is current, and Cypher cannot
            # write a NULL property anyway — absent IS the open end.
            "              s.validFrom = $vf, "
            "              s.version = CASE WHEN $stub_completion THEN NULL "
            "                               ELSE 1 END, "
            "              s.externalId = CASE WHEN $stub_completion THEN NULL "
            "                                  ELSE $ext END, "
            "              s.format = coalesce($fmt, s.format), "
            "              s.sourcePath = coalesce($sp, s.sourcePath), "
            # #3998: the absent-raw state.  Written only when the caller
            # supplies one — a null leaves the property UNWRITTEN, so "nothing
            # recorded" stays the read-side default (present) and no source
            # gains a noise property it never needed.
            "              s.rawState = $rawState, "
            "              s.rawStateAt = $rawStateAt, "
            "              s._searchText = $st" + run_clause
            + _scope_create_clause + " "
            # JOINT-E2E (epic #900 #1032): when the caller carries NO
            # contentHash ($hash IS NULL — the bundle ingest source-item
            # path; the INDEX path owns contentHash), the ON MATCH preserves
            # the stored hash/version/title — the ingest must never clobber
            # an index-created Source's contentHash to '' or bump its version
            # (the joint convergence contract: ONE Source, original
            # contentHash/references survive, version unchanged). Stubs
            # (NULL stored hash) are still COMPLETED by a real $hash, and the
            # hash-diff bump is unchanged for callers that DO carry a hash.
            # ⛔ THE GUARDED COLUMN IS WRITTEN LAST (#8870/#7362). On a SERVER
            # engine (falkordb 6.x — the production `TORTOISE_DB_URI` backend)
            # the `SET` items of one clause apply LEFT TO RIGHT and each item
            # observes the values the earlier items just wrote; the EMBEDDED
            # engine (falkordblite) and falkordb-server v4.20.6 (the CI docker
            # lane) read PRE-write values instead. Every item below tests
            # `s.contentHash` against `$hash` to decide "is this a NEW
            # version?", so the hash must not be installed until ALL of them
            # have read it — otherwise each comparison reads the hash this same
            # clause just wrote, sees "unchanged", and `title`, `version`,
            # `updatedAt`, `validFrom` and `_searchText` are silently skipped on
            # the only engine that can see it: the #7362 class ("the hash
            # advances, the counter does not") on the very writer §4.6's
            # `stale`/`current` anchor reads. MEASURED 2026-10-18 on
            # falkordb/falkordb:6.0.1, h1→h2: `contentHash`-first left
            # `version=1, title='t1'`; last gives `version=2, title='T2'` — a
            # content-changing repoll with the hash moving `bf64f552…` →
            # `01c54ed4…` and `version` stuck at 1. Placed LAST rather than
            # swapped forward so the next guarded field added here cannot
            # reintroduce the defect. Pinned order-only, engine-independently,
            # by `tests/test_source_version_set_order_7362.py`; behaviourally by
            # `tests/test_8870_version_anchor_write_order.py` and
            # `test_a_rebuild_reproduces_the_source_field_for_field`
            # (`version == 6` on the server engine).
            "ON MATCH SET s.title = CASE WHEN $hash IS NULL THEN s.title "
            "                   WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                   THEN coalesce($title, s.title) ELSE s.title END, "
            # Lane L5 (#5097 review P1): the bump is GATED ON THE SAME
            # DISCRIMINATOR as the ON CREATE suppression above. The capture
            # writer's live raw MERGE never touches `s.version`, so a replayed
            # capture record must not advance the ordinal either — on EITHER
            # arm. Ungated, a session `:Source` that already carried a version
            # (e.g. one a caller created with `create_source` before capturing)
            # sat at `version = 1` live while `rebuild()`/`rebuild_all()` folded
            # this record's differing `contentHash` through the hash-diff arm to
            # `version = 2` — the same ordinal this PR's ON CREATE suppression
            # exists to avoid restarting, just one arm over. With the ordinary
            # M2 stub the bump is invisible (`null + 1` stays absent), which is
            # why only a whole-bag comparison over a versioned node sees it.
            "           s.version = CASE WHEN $stub_completion THEN s.version "
            "                    WHEN $hash IS NULL THEN s.version "
            "                    WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                    THEN s.version + 1 ELSE s.version END, "
            # #5024: same rule as `ingestedAt` above — the recorded instant,
            # never the replay clock (measured divergence: ...57.016262 live vs
            # ...57.079810 rebuilt). A re-materialisation now emits
            # `SourceVersioned` (which carries its own `updatedAt`), so this
            # branch is the LEGACY path for journals written before that record
            # existed; keeping `coalesce($updatedAt, $now)` makes both records
            # replay to the same node.
            #
            # Lane L5 (#5097 review, head f16638e6b): the SAME-HASH (last) arm
            # must REPRODUCE the instant the record carries when the node has
            # none — `_materialize_session_source`'s live clause is
            # `ELSE coalesce(s.updatedAt, $now)`, i.e. it STAMPS a node that
            # lacked one, while `ELSE s.updatedAt` kept the absence. The two
            # part company on the one state where both conditions hold: the M2
            # stub (`contentHash=''`, no `updatedAt`) receiving a capture whose
            # derived transcript is empty (`content_hash` is `''` then) —
            # measured live `updatedAt='2099-…'` / rebuilt `None`, a recovery
            # path LOSING a value the write stored. `coalesce(s.updatedAt,
            # $updatedAt)` is a no-op for a record that carries none (legacy /
            # foreign journals) and for a node already stamped (the first stamp
            # still wins), so no other producer moves.
            "           s.updatedAt = CASE WHEN $hash IS NULL THEN s.updatedAt "
            "                     WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                     THEN coalesce($updatedAt, $now) "
            "                     ELSE coalesce(s.updatedAt, $updatedAt) END, "
            # #9451: the RECORDED ingest instant, applied on the arm that has a
            # node to land on. The capture writer keeps its `coalesce(s.ingestedAt,
            # $now)` live SET (#398's never-overwrite contract) but now states in
            # its `SourceCreated` payload the instant it READ BACK from the node —
            # the earlier writer's when the stub already existed. This clause did
            # not exist, so on the arm where the node is present when the record
            # folds (`rebuild()`, whose per-record replay re-mints the stub from a
            # `PointAdded` record at the REPLAY clock first) the node kept a
            # replay-clock value while live held the recorded one. Measured on a
            # stub minted earlier by `create_point(session_id=…)`: live
            # `...468430` vs rebuilt `...471988` — the recovery path silently
            # re-ordering session Sources in the recency computation.
            #
            # ⛔ GATED ON `$stub_completion`, exactly like `version` above, and for
            # the same reason in the other direction: this writer's live ON MATCH
            # never touches `ingestedAt`, so an UNGATED clause would make a
            # replayed `create_source`/index record (whose live write preserved
            # the node's first instant) OVERWRITE it, i.e. trade one
            # live≠replay divergence for another. `coalesce($ingestedAt, …)` keeps
            # a legacy/foreign capture record without the key a no-op.
            # `ingestedAt` does not test `s.contentHash`, so its position inside
            # this clause is free of the #8870/#7362 write-order rule (only items
            # that READ the hash must precede the guarded write, which stays LAST).
            #
            # ⛔ ALSO GATED ON `$ingestedAtStored` (#9451 review round 3,
            # ISSUE 2), and that second gate is load-bearing: `$stub_completion`
            # alone is true on PRE-#9451 capture records too, whose `ingestedAt`
            # is the capture clock the live write never stored. Applying one of
            # those would MOVE a node the pre-fix replay reproduced faithfully —
            # shape: `create_source("session:S1")` created the node at T0 and
            # journaled it, a pre-change capture completed it (record states
            # `now`), live keeps T0 via the coalesce, and pre-fix both engines
            # replayed T0 = live. With only the `$stub_completion` gate the
            # replay would land the never-stored `now` and manufacture the exact
            # live≠replay divergence this issue exists to remove. The marker is
            # set by the ONE producer that journals what the write stored, so a
            # legacy line stays a no-op.
            # Evidence time is version-scoped: a re-registration with the SAME
            # contentHash must not move it (that would retroactively re-date
            # every claim already extracted from this version), while a new
            # contentHash opens a new version and takes the new date.
            "           s.sourceDate = CASE WHEN $sourceDate IS NULL THEN s.sourceDate "
            "                             WHEN s.sourceDate IS NULL THEN $sourceDate "
            "                             WHEN $hash IS NULL THEN s.sourceDate "
            "                             WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                             THEN $sourceDate "
            "                             ELSE s.sourceDate END, "
            "           s.ingestedAt = CASE WHEN $stub_completion AND $ingestedAtStored "
            "                             THEN coalesce($ingestedAt, s.ingestedAt) "
            "                             ELSE coalesce(s.ingestedAt, $now) END, "
            "           s.sourcePath = coalesce($sp, s.sourcePath), "
            # #3644: the window start moves ONLY on the same hash-diff gate as
            # `version`/`updatedAt` — a create/stub-completion (stored hash
            # NULL) or a real version transition. A same-hash write leaves it
            # untouched (there is no new version to open a window for), and a
            # hash-less write (`$hash IS NULL`, the preserve-everything arm)
            # never moves it either. On the gate, the value is `$vf` ITSELF —
            # deliberately NOT `coalesce($vf, s.validFrom)`: a transition whose
            # record carries no window start (a foreign or pre-#3644 journal
            # line) leaves the new version's start UNKNOWN, and `$vf = null`
            # clears the property (verified: the ON CREATE arm relies on the
            # same `SET … = $vf` removal, pinned by the legacy-replay test).
            # Inheriting the PRIOR version's start would be a false claim about
            # the current version — the old window's open is not the new one's,
            # and the prior close is exactly what the record could not state.
            # #3644 review P1: `$vf` is STRICTLY monotone by construction —
            # `create_source` mints it through `_mint_source_window_instant`,
            # which clamps above the prior mint, so this unconditional SET
            # cannot move the window backward or leave it zero-width under a
            # stalled/stepped wall clock.
            "           s.validFrom = CASE WHEN $hash IS NULL THEN s.validFrom "
            "                       WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                       THEN $vf "
            "                       ELSE s.validFrom END, "
            "           s.canonicalUrl = coalesce(s.canonicalUrl, $cu), "
            "           s.urlAliases = CASE WHEN $raw_url IN coalesce(s.urlAliases, []) "
            "               THEN coalesce(s.urlAliases, []) "
            "               ELSE coalesce(s.urlAliases, []) + [$raw_url] END, "
            # #3998: availability is PRESERVED by an upsert that carries no
            # state — the same rule the contentHash anchor follows above.  The
            # gate is the incoming STATE, not the hash diff: re-fetching the
            # same version must not resurrect a raw that was deleted between
            # the two writes.  A caller that DOES carry a state moves it
            # (``raw_state='present'`` is the "the raw came back" write).
            "           s.rawState = CASE WHEN $rawState IS NULL THEN s.rawState "
            "                        ELSE $rawState END, "
            # #5196 review round 3, P2: a SAME-state write must not move the
            # stamp. `_source_payload_is_noop` ignores `rawStateAt` (it is
            # minted per call), so bumping it here mutated the live node while
            # journalling nothing — `rebuild_all` then reverted the stamp and
            # live != replay, the divergence this lane exists to remove.
            # `_prev_props` is the PRE-WRITE state captured atomically above,
            # so this comparison cannot be perturbed by the `s.rawState`
            # assignment in the previous line.
            "           s.rawStateAt = CASE WHEN $rawState IS NULL THEN s.rawStateAt "
            "                         WHEN $rawState = _prev_props.rawState "
            "                              THEN s.rawStateAt "
            "                         ELSE coalesce($rawStateAt, $now) END, "
            "           s._searchText = CASE WHEN $hash IS NULL THEN s._searchText "
            "                        WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            # #3518: coalesce — a hash-diff write that carries NO searchable
            # text ($st IS NULL, the commit path's session Source) must not
            # ERASE the text a prior capture/index write established. A write
            # that does carry text (the indexer's retitle) still overwrites,
            # so the #900 T3 cycle-4 retitle-refresh semantics are unchanged.
            "                        THEN coalesce($st, s._searchText) "
            "                        ELSE s._searchText END, "
            # D10 (§4.4/§9.5 Q3): `format` is a Source property now; a caller
            # supplying it must land on the node, overwriting an existing value
            # (parity with the old open-passthrough write it replaces).
            + _SOURCE_KIND_UPDATE +
            # Recognized genres supersede earlier inference. Unknown
            # inputs retain it. _apply_type_pins restores explicit overrides.
            "           s.genreConceptId = coalesce($gcid, s.genreConceptId), "
            "           s.format = coalesce($fmt, s.format), "
            # ⛔ LAST, and it must stay last — see the ORDER note at the head of
            # this ON MATCH clause (#8870).
            "           s.contentHash = CASE WHEN $hash IS NULL THEN s.contentHash "
            "                             WHEN s.contentHash IS NULL OR s.contentHash <> $hash "
            "                             THEN $hash ELSE s.contentHash END"
            + _scope_match_clause + " "
            # A registration can adopt a connector fallback. Publish its
            # ownership with the Source write, before a concurrent permalink
            # can retire the channel during classification synchronization.
            "WITH s, _prev_props, _prev_pins "
            "MERGE (owner:Meta {key:$pinKey}) "
            "SET owner.sourceUrl = s.url, owner.sourceCanonicalUrl = s.canonicalUrl "
            # #5024 P1-A: the atomic pre-write capture above rides the write's
            # own result. `null` (a create) is a REAL value here, not a
            # swallowed failure — the caller no longer has a pre-read that can
            # fail and be mistaken for "no node".
            "RETURN _prev_props AS previousProps, "
            "       s.kindConceptId AS kindConceptId, "
            "       s.genreConceptId AS genreConceptId, _prev_pins AS previousPins, s.title, s._searchText",
            params={
                "url": key, "id": sid,
                "pinKey": f"skos:Source:{sid}",
                "cu": canonical,
                "raw_url": key if raw_key == sid else raw_key,
                "sk": _src_kind,
                "kcid": _src_kcid,
                "gcid": _src_gcid,
                "hash": ev.get("contentHash"),
                "sourceDate": ev.get("sourceDate"),
                "title": ev.get("title", key),
                "now": _now_iso(),
                # #5024: the recorded instants (None for a legacy record —
                # `coalesce` falls back to `$now`, the pre-#5024 behaviour).
                "ingestedAt": ev.get("ingestedAt"),
                # #3644: the record's own window start (None for a legacy
                # record — the clause above then leaves the node's window
                # alone rather than synthesizing one from `$now`).
                "vf": ev.get("validFrom"),
                "updatedAt": ev.get("updatedAt"),
                # Lane L5 (#5097): the capture COMPLETION discriminator (see
                # `_SOURCE_CAPTURE_REPLAY_PROPS`). Read as a parameter, never
                # persisted — `_META_KEYS` keeps it off the node.
                "stub_completion": bool(ev.get("_stub_completion")),
                # #9451: the record states the instant the live write STORED
                # (`sdk._materialize_session_source` reads it back off the node),
                # rather than the capture clock. Absent on every record written
                # before that change — `bool(None)` is False, so those keep the
                # pre-#9451 behaviour on the ON MATCH arm instead of being moved
                # onto a `now` the live write never stored.
                "ingestedAtStored": bool(ev.get("_ingestedAtStored")),
                "ext": ev.get("externalId", ""),
                "fmt": ev.get("format"),
                "sp": ev.get("source_path"),
                "st": search_text,
                # #3998: None (not a default string) so the ON CREATE clause
                # LEAVES THE PROPERTY UNWRITTEN and the ON MATCH clause
                # PRESERVES — see both clauses above.
                "rawState": ev.get("rawState"),
                "rawStateAt": ev.get("rawStateAt"),
                **_scope_params,
                **({"rid": merge_run_id} if merge_run_id is not None else {}),
            },
        )
        # #228: persist arbitrary caller-supplied props — CLOSED to the
        # declared :Source surface since #3998 (see _SOURCE_EXTRA_PROPS). An
        # undeclared key is DENIED rather than written, so no spelling of a raw
        # payload can reach the node and no journal replay can restore one.
        # The DENIAL is logged (#2795's drift warning, applied to this layer):
        # silently dropping a prop a caller sent is how a declaration rots into
        # a mystery, and the return value exists precisely to feed this.
        # Lane L5 (#5097): a record that declares itself a CAPTURE COMPLETION
        # also admits `_SOURCE_CAPTURE_REPLAY_PROPS` — the capture writer's own
        # spellings, which are NOT caller-settable (see that set). Every other
        # record keeps the plain #3998 allowlist, so `create_source(**props)`
        # still DENIES them.
        _allow = self._SOURCE_EXTRA_PROPS
        if ev.get("_stub_completion"):
            _allow = _allow | self._SOURCE_CAPTURE_REPLAY_PROPS
        # ── #13626: the WRITE-STOP for the caller-supplied vector ──
        # `embedding` is on `_SOURCE_EXTRA_PROPS` (declared beside `domain`/`summary`),
        # so the passthrough below is a REAL store of a vector this fold never encodes
        # — `create_source(url, props={"embedding": [...]})` lands it, which is why
        # `:Source` could not open while this fold was ungated. The stop is a `pop` on a
        # COPY of the event, so the vector is absent from the SET and the ROW (identity,
        # version, `_searchText`, every other extra) is written exactly as before; the
        # caller's own dict is left alone because the live door journals it. ⛔ BOTH labels
        # are asked, not `source` alone (#13854 review): this is `_upsert_document`'s
        # `:Source {url}` key space, so one counter's stop is evidence about half the node.
        # That does not cross the census's union rule (`_fold_consults_gate`'s
        # ⛔ COVERAGE IS A UNION ACROSS WRITERS): it requires each served type to be asked
        # about by SOME writer, never a cross-product, and asking MORE can only under-strip
        # (a graph copy the record no longer serves), never lose one the record keeps.
        _extra = ev
        _src_rows = getattr(r, "result_set", None) or ()
        previous = _src_rows[0][0] if _src_rows else None
        if not _derived_mirror_required("document") and not _derived_mirror_required("source"):
            _extra = dict(ev)
            _extra.pop("embedding", None)
        elif previous and _ordinary_source(previous, ev):
            accepted = _src_rows[0][-1]
            if search_text is not None and search_text != accepted:
                # The hash gate rejected this text and its companion vector.
                _extra = dict(ev)
                _extra.pop("embedding", None)
            elif previous.get("embedding") is not None and previous.get("_searchText") != accepted:
                # This fold writes caller vectors as extras after the MERGE.
                # Its atomic pre-image tells us whether that copy is stale.
                clear_stale_embedding(
                    self.g, "(s:Source {id:$id})", "s", {"id": sid, "text": accepted},
                    ev.get("embedding"), moved="s._searchText = $text")
        if "sourceDate" in _extra:
            _extra = dict(_extra)
            _extra.pop("sourceDate", None)
        _persisted = self._persist_extra_props(
            "MATCH (n:Source {id: $id})", {"id": sid},
            _extra, self._SOURCE_HANDLED, allow_keys=_allow,
        )
        _denied = {
            k for k in ev
            if k not in _persisted and k not in self._META_KEYS
            and k not in self._SOURCE_HANDLED and k not in _allow
            and ev.get(k) is not None
        }
        if _denied:
            logger.warning(
                "#3998: denied %d undeclared :Source prop(s) on %s: %s — the "
                "graph INDEXES the raw and is not the raw store (D30). Add the "
                "key to _SOURCE_EXTRA_PROPS if it is genuine metadata.",
                len(_denied), key, sorted(_denied),
            )
        _eff_kcid = _src_rows[0][1] if _src_rows and len(_src_rows[0]) > 1 else _src_kcid
        _eff_gcid = _src_rows[0][2] if _src_rows and len(_src_rows[0]) > 2 else _src_gcid
        self._sync_entity_kind_concept_edges(
            "Source", "id", sid,
            supplied=ev, inferred=ev.get("_skos_inferred"),
            kind_concept_id=_eff_kcid if isinstance(_eff_kcid, str) and _eff_kcid.strip() else None,
            genre_concept_id=_eff_gcid if isinstance(_eff_gcid, str) and _eff_gcid.strip() else None,
        )
        return r

    def _fold_source_versioned(self, ev: dict) -> None:
        """#5024 — replay a `:Source` VERSION TRANSITION (T6).

        THE DEFECT THIS FOLDS. `_upsert_source` bumps `updatedAt` / `version` /
        `contentHash` on a hash-differing `ON MATCH`, and `create_source`
        journaled a plain `SourceCreated` for **every** write. Two consequences,
        both measured on 12 real re-materialisations before this record existed::

            DIFF updatedAt: live='...57.016262' rebuilt='...57.079810'
            DIFF ingestedAt: live='...56.751580' rebuilt='...57.047168'

        (the replay's clock, not the recorded instant), and a NO-OP re-check
        (identical hash) still appended a journal line — 12 -> 13 — which is
        the unbounded-growth cost §9.6 requires the re-check to avoid.

        The ontology's own model (`ONTOLOGY.md` v3.15 §4.6 *Versioning*, and
        `STORAGE-ARCHITECTURE.md` §9.6) is: identity is `url`, `contentHash`
        identifies a VERSION, **one node per url**, and *"a version transition
        appends a journal record ... the prior version's window is a journal
        fact, recoverable by replay"*. So the record carries
        `previousContentHash` — which version this one superseded, the fact that
        makes the prior version addressable once the single node has moved on.
        The transition instant is NOT a separate ``at`` key: the record carries
        it as its own ``updatedAt`` (minted by the producer with the same single
        clock the live write used), and the fold reads exactly that.
        In-place by design: a second `:Source` per version is explicitly ruled
        out, so the history lives in the record and the node holds the CURRENT
        version.

        THE FOLD IS THE LIVE WRITER, DELIBERATELY. The first cut of this method
        re-stated `_upsert_source`'s SET clauses by hand and drifted from it in
        three fields — `urlAliases`, `sourcePath`, `canonicalUrl` — every one a
        live != replay divergence, found by the review gate rather than by the
        tests. Delegating makes apply/replay parity true **by construction**:
        there is no second clause list to fall out of sync. It is safe because
        `_upsert_source`'s ON MATCH is already hash-diff-gated and already reads
        the RECORDED instants (`coalesce($updatedAt, $now)`,
        `coalesce($ingestedAt, $now)`), and its `version` ordinal is
        `s.version + 1` on that same gate — exactly how the live path produced
        it — so replaying create -> transition reproduces the ordinal.
        """
        self._upsert_source(ev)

    def _fold_set_journal(self, ev: dict) -> None:
        """#15195 — replay ONE choice-set journal record (§6.4 precondition 3).

        Membership is a bare ``hasMember`` edge per member plus a journal row that
        says WHICH set it belongs to and whether it is still live. A rebuild
        restores the edges (``DirectEdgeCreated``) and the pair operators
        (``OperatorAdded``) — but the ``:GraphEvent`` store is the one store a
        rebuild wipes and does NOT replay, so without this fold the rows that make
        a set a set are gone: every set would read empty, permanently, and
        `browse` would answer "no sets recorded" over a graph full of memberships.

        ⛔ THE FOLD IS THE LIVE WRITER, DELIBERATELY. It re-appends the record
        through ``event_store.append_event`` at its own journal position rather
        than re-deriving the row by hand — the same reason
        ``_fold_source_versioned`` delegates to ``_upsert_source``: a second clause
        list is a second thing to keep in sync, and the `(seq, ts, type,
        event_id, payload)` shape of a store row is the store's to write.

        The payload is rebuilt from the RECORD's top-level fields, because that is
        what survives a JSONL round trip: ``_emit_event`` writes the domain dict to
        the graph and the same names (plus ``id=<setId>``) to the journal. The
        ``event_id`` is carried too, so a replay of an already-replayed journal
        cannot append the same record twice (the store's own dedup keys on it).
        """
        from ..choice_sets import JOURNAL_FIELDS

        kind = ev.get("type")
        fields = JOURNAL_FIELDS.get(kind)
        if not fields:
            return
        set_id = ev.get("id") or ev.get("setId")
        if not set_id:
            # A record with no setId names no set: the emit path always writes
            # `id=<setId>`, so its absence is a malformed line rather than a
            # set. Recording it as a miss would fail a run over a record that
            # cannot be folded on either side.
            return
        payload = {"setId": set_id,
                   "recordKind": (ev.get("recordKind")
                                  or kind[:1].lower() + kind[1:])}
        for field_name in fields:
            value = ev.get(field_name)
            # Projection skips describe the old cache. Never carry them
            # into a rebuilt graph or mutate the original journal record.
            if field_name == "choiceBinding" and isinstance(value, dict):
                value = {k: v for k, v in value.items() if k != "unprojectedMembers"}
            payload[field_name] = value
        from ..event_store import append_event, next_seq

        append_event(self, next_seq(self), kind, payload,
                     str(ev.get("event_id") or ""), ts=ev.get("ts"))

    def _fold_entity_merged(self, ev: dict) -> int:
        """#16644 — replay an ``EntityMerged`` edge-repoint receipt.

        Node properties (``aliases``, ``externalIds``, ``resolved_from``,
        ``merge_receipt``, ``merge_history``) already replay via pass-1b
        ``EntityMutated`` records. This fold replays the incident-edge transfer
        from ``merged_id`` onto ``survivor_id`` AFTER pass-2/2b edge creation so
        ``rebuild_all`` reproduces live edge state identically.
        """
        from ..entity_resolver import ENTITY_LABELS, _repoint_entity_edges

        merged_label = ev.get("merged_label")
        survivor_id = ev.get("survivor_id")
        merged_id = ev.get("merged_id")
        if (merged_label not in ENTITY_LABELS
                or not isinstance(survivor_id, str) or not survivor_id
                or not isinstance(merged_id, str) or not merged_id):
            return 0
        repointed_edges = ev.get("repointed_edges") or []
        if isinstance(repointed_edges, list) and repointed_edges:
            _repoint_entity_edges(
                self.g, merged_label, merged_id, survivor_id,
                repointed_edges, reverse=False)
        return 1

    def _fold_entity_merge_reversed(self, ev: dict) -> int:
        """#16644 — replay an ``EntityMergeReversed`` edge-restoration receipt.

        Node properties (status restoration, ``resolved_from``/supersession
        clearing, ``dedup_rejected_targets``, survivor delta removal, updated
        receipts) already replay via pass-1b ``EntityMutated`` records. This
        fold restores ``repointed_edges`` back onto ``merged_id`` (deleting only
        repointed copies created on ``survivor_id``) in journal seq order.
        """
        from ..entity_resolver import ENTITY_LABELS, _repoint_entity_edges

        merged_label = ev.get("merged_label")
        survivor_id = ev.get("survivor_id")
        merged_id = ev.get("merged_id")
        if (merged_label not in ENTITY_LABELS
                or not isinstance(survivor_id, str) or not survivor_id
                or not isinstance(merged_id, str) or not merged_id):
            return 0
        repointed_edges = ev.get("repointed_edges") or []
        if isinstance(repointed_edges, list) and repointed_edges:
            _repoint_entity_edges(
                self.g, merged_label, survivor_id, merged_id,
                repointed_edges, reverse=True)
        return 1

    # ── SKOS ConceptScheme & Concept folds (#15781, #15705 Phase 1) ──────────

    @staticmethod
    def _exec_skos_cypher(graph: Any, cypher: str, params: dict[str, Any]) -> Any:
        return methodcaller("query", cypher, params=params)(graph)

    def _link_entity_kind_concept(
        self,
        entity_label: str,
        id_prop: str,
        entity_key: str,
        rel_type: str,
        concept_id: str,
    ) -> int:
        """Create a ``(Entity)-[:HAS_KIND|HAS_GENRE]->(:Concept)`` link if Concept exists."""
        from tortoise.projection import _canonical_entity_label
        from tortoise.security import validate_rel_type

        entity_label = _canonical_entity_label(entity_label)
        if entity_label is None:
            return 0
        if rel_type not in ("HAS_KIND", "HAS_GENRE"):
            return 0
        validate_rel_type(rel_type)
        cypher = (
            f"MATCH (ent:{entity_label} {{{id_prop}: $eid}}), (c:Concept {{id: $cid}}) "
            f"MERGE (ent)-[:{rel_type}]->(c) "
            "RETURN count(ent)"
        )
        res = self._exec_skos_cypher(
            self.g, cypher, {"eid": entity_key, "cid": concept_id},
        )
        rows = getattr(res, "result_set", None) or ()
        matched = int(rows[0][0]) if rows and rows[0] else 0
        if matched == 0:
            logger.warning(
                "_link_entity_kind_concept: skipped %s edge for :%s {%s=%r} -> :Concept {id=%r} "
                "(entity or Concept node not present in graph)",
                rel_type,
                entity_label,
                id_prop,
                entity_key,
                concept_id,
            )
        return matched

    @staticmethod
    def _type_pin_key(label: str) -> str:
        # Bind to the entity, including when a Source was addressed by URL.
        # A raw node ID is local to the cache and can be recycled on delete.
        key = {"Source": "coalesce(n.id, n.url)", "Event": "coalesce(n.eventId, n.id)"}.get(label, "n.id")
        return f"'skos:{label}:' + {key}"

    def _apply_type_pins(self, label: str, key: str, value: str, pins: dict):
        """Apply explicit assignments independently of Concept seeding (#16191).

        Sources also retain current ownership without an assignment.
        Disconnected metadata stays out of public properties and degrees.
        """
        query = (f"MATCH (n:{label} {{{key}:$id}}) "
                 f"WITH n, {self._type_pin_key(label)} AS pinKey ")
        params: dict[str, Any] = {"id": value}
        if pins or label == "Source":
            query += _MERGE_TYPE_PINS
            query += "WITH n, p "
            params["pins"] = pins
        else:
            query += "MATCH (p:Meta {key:pinKey}) "
        if label == "Source":
            # A reference can arrive after an eviction. Retain even an
            # inferred replacement at an address a former owner once held.
            query += (
                "SET p.sourceUrl = n.url, p.sourceCanonicalUrl = n.canonicalUrl, "
                "p.sourceKind = coalesce(n.sourceKind,p.sourceKind), "
                "p.sourceDocumentKind = coalesce(n.documentKind,p.sourceDocumentKind), "
                "p.sourceKindId = n.kindConceptId, p.sourceGenreId = n.genreConceptId "
            )
        return self._exec_skos_cypher(
            self.g, query
            + "SET n.kindConceptId = coalesce(p.kind, n.kindConceptId), "
              "n.genreConceptId = coalesce(p.genre, n.genreConceptId) "
              "RETURN n.kindConceptId, n.genreConceptId",
            params,
        ).result_set

    def _delete_typed_entity(self, label: str, match_prop: str, key: str, *,
                             delete_missing: bool = False, legacy_only: bool = False):
        """Delete an entity and its explicit assignments in one statement.

        A journaled delete ends the lifetime even after cache eviction. A
        speculative SDK lookup that misses does not commit a deletion.
        """
        if delete_missing and label == "Point":
            return self.g.query(
                "OPTIONAL MATCH (n:Point {id:$id}) DETACH DELETE n "
                "WITH count(n) AS removed OPTIONAL MATCH (p:Meta {key:'skos:Point:' + $id}) "
                "DELETE p RETURN removed",
                params={"id": key},
            )
        match = "OPTIONAL MATCH" if delete_missing else "MATCH"
        pin_key = self._type_pin_key(label)
        if delete_missing and match_prop != "url":
            pin_key = f"coalesce({pin_key}, 'skos:{label}:' + $id)"
        pin_match = "OPTIONAL MATCH (p:Meta {key:pinKey}) "
        guard = ""
        if label == "Source" and match_prop == "url":
            if legacy_only:
                # A replayed delete names the stable ID. Only an ID-less
                # legacy node uses its URL as that identity. On retry a
                # different Source might now own the same address.
                guard = "WHERE n.id IS NULL " + _UNIQUE_SOURCE_MATCH
            elif delete_missing:
                # SessionDeleted targets an address directly. Include evicted
                # owners when checking that this address is unambiguous.
                pin_match = (
                    "OPTIONAL MATCH (p:Meta) WHERE p.key = pinKey OR p.sourceUrl = $id "
                    "WITH n, p, pinKey LIMIT 2 WITH collect(n) AS nodes, collect(p) AS pins, "
                    "collect(pinKey) AS keys WHERE size(nodes) <= 1 AND size(pins) <= 1 "
                    "WITH nodes[0] AS n, pins[0] AS p, keys[0] AS k "
                    "WHERE n IS NULL OR p IS NULL OR p.key = k "
                    # Preserve edit receipts for retry detection. Only this
                    # deleted address may reuse its former stub identity.
                    "OPTIONAL MATCH (b:Meta) WHERE b.key STARTS WITH 'skos:SourceEdit:' "
                    "AND 'skos:Source:' + b.owner = coalesce(k, p.key) "
                    "SET b.releasedSessionUrl = $id WITH DISTINCT n, p "
                )
            else:
                guard = _UNIQUE_SOURCE_MATCH
        return self.g.query(
            f"{match} (n:{label} {{{match_prop}:$id}}) {guard}"
            f"WITH n, {pin_key} AS pinKey "
            f"{pin_match}DETACH DELETE n, p RETURN count(n)",
            params={"id": key},
        )

    def _sync_entity_kind_concept_edges(
        self,
        entity_label: str,
        id_prop: str,
        entity_key: str,
        *,
        kind_concept_id: str | None = None,
        genre_concept_id: str | None = None,
        supplied: dict | None = None,
        inferred: object = None,
    ) -> None:
        """Replace stale ``HAS_KIND``/``HAS_GENRE`` edges and merge current ones."""
        from tortoise.projection import _canonical_entity_label

        entity_label = _canonical_entity_label(entity_label)
        if entity_label is None:
            return
        # A cold node can be rematerialized with an unrecognized raw kind.
        # Its explicit assignment survives eviction even if inference misses.
        if supplied is not None:
            from tortoise.skos_kind_resolver import explicit_type_ids

            pins = explicit_type_ids(supplied, inferred)
            if entity_label != "Source":
                pins.pop("genre", None)
            rows = self._apply_type_pins(entity_label, id_prop, entity_key, pins)
            if rows:
                kind_concept_id, genre_concept_id = rows[0]
        if isinstance(kind_concept_id, str) and kind_concept_id.strip():
            self._exec_skos_cypher(
                self.g,
                f"MATCH (e:{entity_label} {{{id_prop}: $eid}})-[r:HAS_KIND]->(c:Concept) "
                "WHERE c.id <> $cid DELETE r",
                {"eid": entity_key, "cid": kind_concept_id},
            )
            self._link_entity_kind_concept(
                entity_label, id_prop, entity_key, "HAS_KIND", kind_concept_id,
            )
        if entity_label == "Source" and isinstance(genre_concept_id, str) and genre_concept_id.strip():
            self._exec_skos_cypher(
                self.g,
                f"MATCH (e:Source {{{id_prop}: $eid}})-[r:HAS_GENRE]->(c:Concept) "
                "WHERE c.id <> $cid DELETE r",
                {"eid": entity_key, "cid": genre_concept_id},
            )
            self._link_entity_kind_concept(
                "Source", id_prop, entity_key, "HAS_GENRE", genre_concept_id,
            )

    def _attach_source_capture(self, receipt: _SourceDelivery, identity: SourceEditIdentity,
                               identified: bool) -> None:
        """Annotate only the binding made by this fold. Never recreate a dropped cache."""
        key, alias = receipt.binding(identity, identified)
        rows = self._exec_skos_cypher(
            self.g,
            "MATCH (b:Meta {key:$key}) WHERE $position IN coalesce(b.sourcePositions, []) "
            "SET b.sourceCaptures=CASE WHEN $alias IN coalesce(b.sourceCaptures, []) "
            "THEN b.sourceCaptures ELSE coalesce(b.sourceCaptures, []) + [$alias] END "
            "RETURN b.owner",
            {"key": key, "position": receipt.position, "alias": alias},
        ).result_set
        if rows and rows[0][0] != receipt.owner:
            # A queue disagreement cannot authorize a bare retry against
            # either owner. Preserve the identified decision independently.
            self._remember_source_alias(alias, None)

    def _source_binding_keys(self, identity: SourceEditIdentity, event: dict) -> tuple[str, str | None]:
        """Use only the rebuild's own ordinal, never a payload's seq.

        Separate journal positions may carry identical payloads and capture
        times. Retain their independent decisions and an unnumbered alias.
        A partial replay has no authoritative starting position.
        """
        key = "skos:SourceEdit:" + identity.digest
        seq = getattr(self, "_replay_seq", -1)
        identified = bool(event.get("event_id"))
        from tortoise.source_identity import _source_delivery

        delivery = _source_delivery.get()
        if (delivery is not None and delivery.projection is self and delivery.position == seq
                and identity.digest == delivery.digest):
            # One immutable decision per anonymous position, or per ID.
            # The timestamp alias lives on the same node so live registration
            # still consumes only one metadata node for the delivery.
            token, alias = delivery.binding(identity, identified)
            self._exec_skos_cypher(
                self.g,
                "MERGE (b:Meta {key:$key}) ON CREATE SET b.owner=$owner "
                "SET b.sourceCaptures=CASE WHEN $alias IN coalesce(b.sourceCaptures, []) "
                "THEN b.sourceCaptures ELSE coalesce(b.sourceCaptures, []) + [$alias] END",
                {"key": token, "owner": delivery.owner, "alias": alias},
            )
            return token, None
        if seq >= 0 or identified:
            prefix = "skos:SourceEdit:" + identity.prefix
            position = f"{prefix}position:{seq}"
            missing = (f"{prefix}missing:{seq}" if seq >= 0
                       else "skos:SourceEdit:legacy:" + (identity.journal_alias or identity.undated_alias))
            rows = self._exec_skos_cypher(
                self.g,
                "MATCH (b:Meta) WHERE b.key IN [$key, $position, $missing] "
                "OR ($seq >= 0 AND b.key STARTS WITH $prefix AND $seq IN coalesce(b.sourcePositions, [])) "
                "RETURN b.key, $seq IN coalesce(b.sourcePositions, [])",
                {"key": key, "position": position, "missing": missing, "seq": seq, "prefix": prefix},
            ).result_set
            known = dict(rows)
            if seq >= 0:
                # A later ID binding cannot fill an earlier gap. A known
                # position, however, also identifies a replay whose original
                # event ID was absent from the first (journal-only) fold.
                if missing in known:
                    return missing, key if identified and key not in known else None
                # Rebuilds store a position node. Live writes keep the
                # same evidence on the original binding instead.
                token = position if position in known else next(
                    (name for name, recorded in rows if recorded), None)
                if token is not None:
                    # Preserve an existing ID's own decision. A recovered
                    # ID or journal-generated timestamp can learn the owner
                    # here, before a later delivery loses the ordinal.
                    learn = key not in known if identified else identity.instant is not None
                    return token, key if learn and key != token else None
                if identified:
                    return key, None
                return position, None
            if missing in known and key not in known:
                # Like the record, bind an unpositioned refusal to this ID.
                self._remember_source_alias(key, None)
        else:
            self._bind_anonymous_source(key, identity)
        return key, None

    def _bind_anonymous_source(self, key: str, identity: SourceEditIdentity) -> None:
        # Only an agreed owner can be recovered without an ID. Aggregate
        # before the server cap, including any previous explicit refusal.
        rows = self._exec_skos_cypher(
            self.g,
            "MATCH (b:Meta) WHERE b.key=$key OR b.sourceAlias=$key OR b.key STARTS WITH $prefix "
            "OR $key IN coalesce(b.sourceCaptures, []) "
            "RETURN count(b), count(b.owner), collect(DISTINCT b.owner)",
            {"key": key, "prefix": key + ":event:"},
        ).result_set
        if rows and rows[0][0]:
            total, resolved, owners = rows[0]
            self._remember_source_alias(key, owners[0] if resolved == total and len(owners) == 1 else None)
        elif identity.digest == identity.undated_alias:
            # A bare undated copy could be any of the prior positions.
            prefix = "skos:SourceEdit:" + identity.prefix
            seen = self._exec_skos_cypher(
                self.g, "MATCH (b:Meta) WHERE b.key STARTS WITH $position OR b.key STARTS WITH $missing "
                "OR (b.key STARTS WITH $prefix AND size(coalesce(b.sourcePositions, [])) > 0) "
                "RETURN b.key LIMIT 1",
                {"prefix": prefix, "position": prefix + "position:", "missing": prefix + "missing:"},
            ).result_set
            if seen:
                self._remember_source_alias(key, None)

    def _remember_source_alias(self, key: str, owner: str | None) -> None:
        # A subsequent unpositioned replay cannot distinguish conflicting
        # resolutions. Once rejected, the alias stays rejected.
        self._exec_skos_cypher(
            self.g,
            "MERGE (b:Meta {key:$key}) ON CREATE SET b.owner=$owner "
            "ON MATCH SET b.owner=CASE WHEN b.owner=$owner THEN b.owner END",
            {"key": key, "owner": owner},
        )

    def _source_edit_owner(self, ev: dict, key: str) -> str | None:
        """Resolve once, including misses. A retry cannot transfer ownership.

        Edit bindings outlive Source deletion. Unlike a reference, an edit
        names a stable ID first (even if evicted), then a unique raw URL.
        """
        from tortoise.source_identity import source_edit_identity

        identity = source_edit_identity(ev)
        token, alias = self._source_binding_keys(identity, ev)
        rows = self._exec_skos_cypher(
            self.g,
            "OPTIONAL MATCH (n:Source {id:$id}) "
            "OPTIONAL MATCH (p:Meta {key:'skos:Source:' + $id}) "
            "WITH CASE WHEN $bound THEN $id ELSE coalesce(n.id, substring(p.key, size('skos:Source:'))) END AS stable "
            "OPTIONAL MATCH (u:Source {url:$id}) "
            "WITH stable, collect(coalesce(u.id, u.url)) AS live "
            "OPTIONAL MATCH (m:Meta {sourceUrl:$id}) WHERE m.key STARTS WITH 'skos:Source:' "
            "WITH stable, live, collect(substring(m.key, size('skos:Source:'))) AS cold "
            "WITH stable, live + cold AS owners "
            "WITH coalesce(stable, CASE WHEN all(x IN owners WHERE x=owners[0]) "
            "THEN owners[0] END) AS candidate "
            "MERGE (b:Meta {key:$token}) ON CREATE SET b.owner=candidate "
            + _SOURCE_POSITIONS + "WITH b OPTIONAL MATCH (s:Source {id:b.owner}) RETURN b.owner,s.id",
            {"id": key, "bound": ev.get("_source_id_bound") is True, "token": token,
             "position": self._replay_seq,
             "sourceAlias": None if ev.get("event_id") else "skos:SourceEdit:" + identity.digest},
        ).result_set
        if alias:
            self._remember_source_alias(alias, rows[0][0] if rows else None)
        if not rows or not rows[0][0]:
            return None
        owner, live = rows[0]
        if live:
            return owner
        if owner == key and ev.get("_source_id_bound") is not True:
            # Pre-ID rows use their own URL as ID. Never heal a shadow
            # after the original Source has moved or been deleted.
            healed = self._exec_skos_cypher(
                self.g, "MATCH (n:Source {url:$id}) WHERE n.id IS NULL "
                + _SOURCE_URL_WRITE + "RETURN n.id", {"id": owner},
            ).result_set
            if healed:
                return owner
        return owner if _restore_source_owner(self.g, owner) else None

    def _fold_entity_kind_set(self, ev: dict) -> int:
        """Fold an ``EntityKindSet`` journal event onto the graph entity + Concept edge."""
        from tortoise.projection import _canonical_entity_label
        from tortoise.skos_kind_resolver import resolve_kind_concept_id

        if not isinstance(ev, dict):
            return 0
        entity_id = (
            ev.get("entity_id")
            or ev.get("entityId")
            or ev.get("id")
            or ev.get("key")
        )
        entity_label = (
            ev.get("entity_label")
            or ev.get("entityLabel")
            or ev.get("label")
        )
        entity_label = _canonical_entity_label(entity_label)
        if (
            not isinstance(entity_id, str)
            or not entity_id.strip()
            or entity_label is None
        ):
            return 0
        table = entity_label.lower()
        _active_cc = self._active_concept_cache()
        from tortoise.skos_kind_resolver import explicit_type_ids

        type_ids = explicit_type_ids(ev)
        kcid = type_ids.get("kind")
        if not (isinstance(kcid, str) and kcid.strip()):
            raw_kind = (
                ev.get("kind")
                or ev.get("objectKind")
                or ev.get("subjectKind")
                or ev.get("pointKind")
                or ev.get("eventKind")
                or ev.get("sourceKind")
            )
            kcid = (
                resolve_kind_concept_id(
                    raw_kind, table=table, concept_cache=_active_cc,
                    fallback_to_other=False,
                )
                if isinstance(raw_kind, str)
                else None
            )
        gcid = type_ids.get("genre")
        if entity_label == "Source" and not (isinstance(gcid, str) and gcid.strip()):
            raw_genre = ev.get("genre") or ev.get("documentKind") or ev.get("document_kind")
            gcid = (
                resolve_kind_concept_id(
                    raw_genre, table="document", concept_cache=_active_cc,
                    fallback_to_other=False,
                )
                if isinstance(raw_genre, str)
                else None
            )
        if not kcid and not (entity_label == "Source" and gcid):
            return 0
        set_parts: list[str] = []
        params: dict[str, Any] = {"eid": entity_id}
        if kcid:
            set_parts.append("e.kindConceptId = $kcid")
            params["kcid"] = kcid
        if gcid and entity_label == "Source":
            set_parts.append("e.genreConceptId = $gcid")
            params["gcid"] = gcid
        if entity_label == "Source":
            owner = self._source_edit_owner(ev, entity_id)
            if not owner:
                return 0
            params["eid"] = entity_id = owner
        res = self._exec_skos_cypher(
            self.g, f"MATCH (e:{entity_label} {{id: $eid}}) SET {', '.join(set_parts)} RETURN count(e)", params,
        )
        rows = getattr(res, "result_set", None) or ()
        matched = int(rows[0][0]) if rows and rows[0] else 0
        if matched > 0:
            self._sync_entity_kind_concept_edges(
                entity_label,
                "id",
                entity_id,
                kind_concept_id=kcid,
                genre_concept_id=gcid, supplied=ev,
            )
        return matched

    def _materialize_rebuild_kind_concept_edges(self) -> None:
        """Materialize ``HAS_KIND``/``HAS_GENRE`` edges once all entities and Concepts exist."""
        self._exec_skos_cypher(
            self.g,
            "MATCH (n) WHERE n.kindConceptId IS NOT NULL "
            "AND (n:Object OR n:Subject OR n:Point OR n:Event OR n:Source) "
            "MATCH (c:Concept {id: n.kindConceptId}) "
            "MERGE (n)-[:HAS_KIND]->(c)",
            {},
        )
        self._exec_skos_cypher(
            self.g,
            "MATCH (s:Source) WHERE s.genreConceptId IS NOT NULL "
            "MATCH (c:Concept {id: s.genreConceptId}) "
            "MERGE (s)-[:HAS_GENRE]->(c)",
            {},
        )

    def _write_taxonomy(self, graph: Any, cypher: str, params: dict[str, Any]) -> Any:
        # A random revision also distinguishes two rebuilds with equal event counts.
        return self._exec_skos_cypher(
            graph,
            "MERGE (rev:Meta {key:'skos_revision'}) SET rev.token=$revision WITH rev "
            + cypher,
            {**params, "revision": uuid4().hex},
        )

    @staticmethod
    def _skos_alt_labels(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, str):
            s = raw.strip()
            return [s] if s else []
        if isinstance(raw, (list, tuple)):
            out: list[str] = []
            seen: set[str] = set()
            for item in raw:
                if isinstance(item, str):
                    s = item.strip()
                    if s and s not in seen:
                        seen.add(s)
                        out.append(s)
            return out
        return []

    def _invalidate_graph_concept_cache(self) -> None:
        self._graph_concept_cache = None
        self._merged_concept_cache = None
        self._topic_snapshot = None
        self._unresolved_kind_misses = set()
        try:
            from tortoise.projection.edges import _clear_source_kind_concept_cache

            _clear_source_kind_concept_cache(getattr(self, "g", None))
        except Exception:
            pass

    def _active_concept_cache(self, *, refresh: bool = False):
        """Return a merged ConceptCache covering loaded packs and graph :Concept nodes.

        Projection-backed reads go through ``snapshot_for_projection`` so the cache
        is keyed on the graph's ``Meta {key:'skos_revision'}.token`` and therefore
        refreshes when another worker writes taxonomy state. ``refresh=True`` drops
        the local snapshot first and forces a fresh load.
        """
        reg_cc = None
        try:
            from tortoise.domain_loader import _get_registry

            reg = _get_registry()
            if reg is not None:
                reg_cc = reg.concept_cache
        except Exception:
            reg_cc = None
        graph_cc = None
        if getattr(self, "g", None) is not None:
            try:
                from tortoise.concept_cache import ConceptCache

                if refresh:
                    self._topic_snapshot = None
                    self._merged_concept_cache = None
                try:
                    graph_cc = ConceptCache.snapshot_for_projection(self)
                except Exception:
                    # Minimal fake graphs in unit tests may not answer the Meta
                    # token query; preserve the direct-load fallback there.
                    graph_cc = None if refresh else getattr(
                        self, "_graph_concept_cache", None,
                    )
                    if graph_cc is None:
                        graph_cc = ConceptCache.load_from_graph(self.g)
                self._graph_concept_cache = graph_cc
            except Exception:
                graph_cc = None
        if graph_cc is None or not graph_cc._concepts:
            return reg_cc
        if reg_cc is None or not reg_cc._concepts:
            return graph_cc
        merged_key = (id(reg_cc), id(graph_cc))
        cached_pair = getattr(self, "_merged_concept_cache", None)
        if cached_pair is not None and cached_pair[0] == merged_key:
            return cached_pair[1]
        if (
            set(graph_cc._concepts).issubset(reg_cc._concepts)
            and all(
                graph_cc._broader.get(cid, set()).issubset(reg_cc._broader.get(cid, set()))
                for cid in graph_cc._broader
            )
            and all(
                graph_cc._exact_match.get(cid, set()).issubset(reg_cc._exact_match.get(cid, set()))
                for cid in graph_cc._exact_match
            )
        ):
            self._merged_concept_cache = (merged_key, reg_cc)
            return reg_cc
        from tortoise.concept_cache import ConceptCache

        merged = ConceptCache()
        for src_cache in (reg_cc, graph_cc):
            for sid, sch in src_cache._schemes.items():
                merged._schemes[sid] = sch
                merged._schemes_by_slug[sch.slug] = sid
            for cid, rec in src_cache._concepts.items():
                merged._concepts[cid] = rec
                merged._concepts_by_scheme_slug[(rec.scheme_id, rec.slug)] = cid
            for src_id, tgts in src_cache._broader.items():
                for tgt_id in tgts:
                    merged._broader.setdefault(src_id, set()).add(tgt_id)
                    merged._narrower.setdefault(tgt_id, set()).add(src_id)
            for src_id, tgts in src_cache._related.items():
                for tgt_id in tgts:
                    merged._related.setdefault(src_id, set()).add(tgt_id)
            for src_id, tgts in src_cache._exact_match.items():
                for tgt_id in tgts:
                    merged._exact_match.setdefault(src_id, set()).add(tgt_id)
        self._merged_concept_cache = (merged_key, merged)
        return merged

    def _resolve_live_kind_concept_id(
        self,
        raw_kind: str | None,
        *,
        table: str | None = None,
        entity_label: str | None = None,
        explicit_id: str | None = None,
        fallback_to_other: bool = False,
    ) -> str | None:
        if isinstance(explicit_id, str) and explicit_id.strip():
            return explicit_id.strip()
        if not isinstance(raw_kind, str) or not raw_kind.strip():
            return None
        from tortoise.skos_kind_resolver import resolve_kind_concept_id

        miss_key = (table, entity_label, raw_kind.strip().lower())
        misses = getattr(self, "_unresolved_kind_misses", None)
        if misses is None:
            misses = set()
            self._unresolved_kind_misses = misses

        cc = self._active_concept_cache()
        res = resolve_kind_concept_id(
            raw_kind, table=table, entity_label=entity_label,
            concept_cache=cc, fallback_to_other=False,
        )
        if res is not None:
            misses.discard(miss_key)
            return res
        cc_for_fallback = cc
        if miss_key not in misses:
            cc2 = self._active_concept_cache(refresh=True)
            cc_for_fallback = cc2
            if cc2 is not cc:
                res = resolve_kind_concept_id(
                    raw_kind, table=table, entity_label=entity_label,
                    concept_cache=cc2, fallback_to_other=False,
                )
                if res is not None:
                    misses.discard(miss_key)
                    return res
            misses.add(miss_key)
        if fallback_to_other:
            return resolve_kind_concept_id(
                raw_kind, table=table, entity_label=entity_label,
                concept_cache=cc_for_fallback, fallback_to_other=True,
            )
        return None

    def _upsert_concept_scheme(self, ev: dict) -> int:
        """MERGE a SKOS ``:ConceptScheme`` node by canonical ``id``."""
        from tortoise.ids import deterministic_scheme_id
        from tortoise.projection import _writable_id

        slug = ev.get("slug")
        sid = ev.get("id") or (deterministic_scheme_id(slug) if isinstance(slug, str) and slug.strip() else None)
        if not _writable_id(sid) or not _writable_id(slug):
            return 0
        role = ev.get("role") or "topic"
        gov = ev.get("governance_mode") or ev.get("governanceMode") or "open"
        title = ev.get("title") or slug
        desc = ev.get("description")
        r = self._write_taxonomy(
            self.g,
            "MERGE (s:ConceptScheme {id:$id}) "
            "SET s.id=$id, s.slug=$slug, s.role=$role, "
            "    s.governanceMode=$gov, s.title=$title, s.description=$desc "
            "RETURN s.id",
            {
                "id": sid, "slug": slug, "role": role,
                "gov": gov, "title": title, "desc": desc,
            },
        )
        if r.result_set:
            self._invalidate_graph_concept_cache()
            return 1
        return 0

    def _upsert_concept(self, ev: dict) -> int:
        """MERGE a SKOS ``:Concept`` node by canonical ``id`` (ZERO embedding stored)."""
        from tortoise.ids import concept_id_for_origin
        from tortoise.projection import _writable_id

        scheme_id = ev.get("scheme_id") or ev.get("schemeId")
        slug = ev.get("slug")
        origin = ev.get("origin") or "runtime"
        scheme_slug = ev.get("scheme_slug") or ev.get("schemeSlug") or ""
        cid = ev.get("id")
        if not cid and isinstance(slug, str) and slug.strip() and isinstance(scheme_slug, str) and scheme_slug.strip():
            cid = concept_id_for_origin(origin, scheme_slug, slug)
        if not _writable_id(cid) or not _writable_id(scheme_id) or not _writable_id(slug):
            return 0
        pref_label = ev.get("pref_label") or ev.get("prefLabel") or slug
        if not _writable_id(pref_label):
            return 0
        # ⛔ Both ON CREATE and ON MATCH respect the scheme's role (#16015, #16039).
        # When `scheme_role` / `schemeRole` is omitted, derive it on ON CREATE
        # from the existing `:ConceptScheme {id: $scheme_id}` node's `role`
        # (falling back to "topic" only when the scheme has no role / does not
        # exist), matching `ConceptCache.apply_event` so `load_from_graph` and
        # `from_events` agree on first create. On MATCH, only a STATED value may
        # overwrite an existing concept's `schemeRole`.
        scheme_role_stated = ev.get("scheme_role") or ev.get("schemeRole") or None
        alt_labels = self._skos_alt_labels(ev.get("alt_labels", ev.get("altLabels")))
        status = ev.get("status") or "live"
        pack_id = ev.get("pack_id") or ev.get("packId")
        definition = ev.get("definition")
        scope_note = ev.get("scope_note") or ev.get("scopeNote")
        behavior = ev.get("behavior")
        behavior_json = (
            json.dumps(behavior, sort_keys=True)
            if isinstance(behavior, dict) and behavior
            else None
        )
        # Note: deliberately NEVER set `embedding` on FalkorDB :Concept nodes (#15781).
        r = self._write_taxonomy(
            self.g,
            "OPTIONAL MATCH (s:ConceptScheme {id:$scheme_id}) "
            "WITH coalesce($scheme_role_stated, s.role, 'topic') AS resolved_role "
            "MERGE (c:Concept {id:$id}) "
            "ON CREATE SET c.id=$id, c.schemeId=$scheme_id, c.schemeRole=resolved_role, "
            "              c.slug=$slug, c.prefLabel=$pref_label, c.altLabels=$alt_labels, "
            "              c.status=$status, c.origin=$origin, c.packId=$pack_id, "
            "              c.definition=$definition, c.scopeNote=$scope_note, "
            "              c.behaviorJson=$behavior_json "
            "ON MATCH SET c.id=$id, c.schemeId=$scheme_id, "
            "             c.schemeRole=coalesce($scheme_role_stated, c.schemeRole), "
            "             c.slug=$slug, c.prefLabel=$pref_label, c.altLabels=$alt_labels, "
            "             c.status=coalesce($status, c.status), "
            "             c.origin=coalesce($origin, c.origin), "
            "             c.packId=coalesce($pack_id, c.packId), "
            "             c.definition=coalesce($definition, c.definition), "
            "             c.scopeNote=coalesce($scope_note, c.scopeNote), "
            "             c.behaviorJson=coalesce($behavior_json, c.behaviorJson) "
            "RETURN c.id",
            {
                "id": cid,
                "scheme_id": scheme_id,
                "scheme_role_stated": scheme_role_stated,
                "slug": slug,
                "pref_label": pref_label,
                "alt_labels": alt_labels,
                "status": status,
                "origin": origin,
                "pack_id": pack_id,
                "definition": definition,
                "scope_note": scope_note,
                "behavior_json": behavior_json,
            },
        )
        if r.result_set:
            self._invalidate_graph_concept_cache()
            return 1
        return 0

    def _update_concept(self, ev: dict) -> int:
        """Apply partial field updates to an existing ``:Concept`` node."""
        from tortoise.projection import _writable_id

        cid = ev.get("id")
        if not _writable_id(cid):
            return 0
        pref_label = ev.get("pref_label", ev.get("prefLabel"))
        has_alts = "alt_labels" in ev or "altLabels" in ev
        alt_labels = (
            self._skos_alt_labels(ev.get("alt_labels", ev.get("altLabels")))
            if has_alts else None
        )
        status = ev.get("status")
        definition = ev.get("definition")
        scope_note = ev.get("scope_note") or ev.get("scopeNote")
        behavior = ev.get("behavior")
        behavior_json = (
            json.dumps(behavior, sort_keys=True)
            if isinstance(behavior, dict)
            else None
        )
        r = self._write_taxonomy(
            self.g,
            "MATCH (c:Concept {id:$id}) "
            "SET c.prefLabel = CASE WHEN $pref_label IS NOT NULL THEN $pref_label ELSE c.prefLabel END, "
            "    c.altLabels = CASE WHEN $has_alts THEN $alt_labels ELSE c.altLabels END, "
            "    c.status = CASE WHEN $status IS NOT NULL THEN $status ELSE c.status END, "
            "    c.definition = CASE WHEN $definition IS NOT NULL THEN $definition ELSE c.definition END, "
            "    c.scopeNote = CASE WHEN $scope_note IS NOT NULL THEN $scope_note ELSE c.scopeNote END, "
            "    c.behaviorJson = CASE WHEN $behavior_json IS NOT NULL THEN $behavior_json ELSE c.behaviorJson END "
            "RETURN c.id",
            {
                "id": cid,
                "pref_label": pref_label,
                "has_alts": has_alts,
                "alt_labels": alt_labels if alt_labels is not None else [],
                "status": status,
                "definition": definition,
                "scope_note": scope_note,
                "behavior_json": behavior_json,
            },
        )
        if r.result_set:
            self._invalidate_graph_concept_cache()
            return 1
        return 0

    def _repoint_superseded_concept_tags(
        self,
        source_id: str,
        target_id: str,
        *,
        absorbed_alt_labels: Any = None,
    ) -> None:
        """Absorb aliases onto *target_id* and re-point ``TAGGED`` edges (#15782)."""
        from tortoise.projection import _writable_id

        if not _writable_id(source_id) or not _writable_id(target_id) or source_id == target_id:
            return
        _t_row = self.g.ro_query(
            "MATCH (t:Concept {id:$tid}) RETURN count(t)",
            params={"tid": target_id},
        ).result_set
        if not _t_row or not _t_row[0][0]:
            return
        extra_alts = self._skos_alt_labels(absorbed_alt_labels)
        # Update target altLabels if explicit absorbed_alt_labels are provided.
        if extra_alts:
            cur_rows = self.g.ro_query(
                "MATCH (t:Concept {id:$tid}) RETURN t.prefLabel, t.altLabels",
                params={"tid": target_id},
            ).result_set
            if cur_rows:
                t_pref = " ".join(str(cur_rows[0][0] or "").strip().lower().split())
                existing_alts = self._skos_alt_labels(cur_rows[0][1])
                merged: list[str] = []
                seen: set[str] = set()
                for lbl in (*existing_alts, *extra_alts):
                    norm = " ".join(lbl.strip().lower().split())
                    if norm and norm != t_pref and norm not in seen:
                        seen.add(norm)
                        merged.append(lbl)
                self._write_taxonomy(
                    self.g,
                    "MATCH (t:Concept {id:$tid}) SET t.altLabels = $alts RETURN t.id",
                    {"tid": target_id, "alts": merged},
                )
        # Re-point TAGGED edges from source_id -> target_id without duplicate edges.
        self._write_taxonomy(
            self.g,
            "MATCH (e)-[r:TAGGED]->(c:Concept {id:$cid}), (t:Concept {id:$tid}) "
            "MERGE (e)-[:TAGGED]->(t) "
            "DELETE r "
            "RETURN count(e)",
            {"cid": source_id, "tid": target_id},
        )
        # Re-point BROADER hierarchy edges with transitive [:BROADER*1..16] cycle prevention
        # (matching _fold_concept_linked) before unconditionally deleting victim BROADER edges.
        anc_rows = self._exec_skos_cypher(
            self.g,
            "MATCH (t:Concept {id:$tid})-[:BROADER*1..16]->(anc:Concept) "
            "RETURN collect(DISTINCT anc.id)",
            {"tid": target_id},
        ).result_set
        blocked_parents = {
            x for x in (anc_rows[0][0] if anc_rows and anc_rows[0] else ())
            if isinstance(x, str)
        } | {target_id}
        self._write_taxonomy(
            self.g,
            "MATCH (c2:Concept)-[r:BROADER]->(c:Concept {id:$cid}), (t:Concept {id:$tid}) "
            "WHERE NOT c2.id IN $blocked "
            "MERGE (c2)-[:BROADER]->(t) "
            "RETURN count(c2)",
            {"cid": source_id, "tid": target_id, "blocked": sorted(blocked_parents)},
        )
        self._write_taxonomy(
            self.g,
            "MATCH (:Concept)-[r:BROADER]->(c:Concept {id:$cid}) "
            "DELETE r RETURN count(r)",
            {"cid": source_id},
        )
        desc_rows = self._exec_skos_cypher(
            self.g,
            "MATCH (desc:Concept)-[:BROADER*1..16]->(t:Concept {id:$tid}) "
            "RETURN collect(DISTINCT desc.id)",
            {"tid": target_id},
        ).result_set
        blocked_children = {
            x for x in (desc_rows[0][0] if desc_rows and desc_rows[0] else ())
            if isinstance(x, str)
        } | {target_id}
        self._write_taxonomy(
            self.g,
            "MATCH (c:Concept {id:$cid})-[r:BROADER]->(c2:Concept), (t:Concept {id:$tid}) "
            "WHERE NOT c2.id IN $blocked "
            "MERGE (t)-[:BROADER]->(c2) "
            "RETURN count(c2)",
            {"cid": source_id, "tid": target_id, "blocked": sorted(blocked_children)},
        )
        self._write_taxonomy(
            self.g,
            "MATCH (c:Concept {id:$cid})-[r:BROADER]->(:Concept) "
            "DELETE r RETURN count(r)",
            {"cid": source_id},
        )
        # Re-point symmetric association edges (RELATED, EXACT_MATCH) avoiding self-loops.
        for rel in ("RELATED", "EXACT_MATCH"):
            self._write_taxonomy(
                self.g,
                f"MATCH (c2:Concept)-[r:{rel}]->(c:Concept {{id:$cid}}), (t:Concept {{id:$tid}}) "
                "WHERE c2.id <> $tid "
                f"MERGE (c2)-[:{rel}]->(t) "
                "DELETE r "
                "RETURN count(c2)",
                {"cid": source_id, "tid": target_id},
            )
            self._write_taxonomy(
                self.g,
                f"MATCH (c2:Concept {{id:$tid}})-[r:{rel}]->(c:Concept {{id:$cid}}) "
                "DELETE r RETURN count(r)",
                {"cid": source_id, "tid": target_id},
            )
            self._write_taxonomy(
                self.g,
                f"MATCH (c:Concept {{id:$cid}})-[r:{rel}]->(c2:Concept), (t:Concept {{id:$tid}}) "
                "WHERE c2.id <> $tid "
                f"MERGE (t)-[:{rel}]->(c2) "
                "DELETE r "
                "RETURN count(c2)",
                {"cid": source_id, "tid": target_id},
            )
            self._write_taxonomy(
                self.g,
                f"MATCH (c:Concept {{id:$cid}})-[r:{rel}]->(c2:Concept {{id:$tid}}) "
                "DELETE r RETURN count(r)",
                {"cid": source_id, "tid": target_id},
            )

    def _fold_concept_superseded(self, ev: dict, *, repoint_edges: bool = True) -> int:
        """Fold ``ConceptSuperseded`` onto an existing ``:Concept`` node."""
        from tortoise.projection import _writable_id

        cid = ev.get("id")
        if not _writable_id(cid):
            return 0
        merged_into = ev.get("merged_into") or ev.get("mergedInto")
        sup_by = (
            ev.get("superseded_by", ev.get("supersededBy"))
            or merged_into
        )
        r = self._write_taxonomy(
            self.g,
            "MATCH (c:Concept {id:$id}) "
            "SET c.status='superseded', "
            "    c.supersededBy=coalesce($sup_by, c.supersededBy) "
            "RETURN c.id",
            {"id": cid, "sup_by": sup_by},
        )
        matched = 1 if r.result_set else 0
        has_merge_fields = (
            merged_into is not None
            or "absorbed_alt_labels" in ev
            or "absorbedAltLabels" in ev
        )
        if matched and repoint_edges and sup_by and has_merge_fields:
            self._repoint_superseded_concept_tags(
                cid,
                str(sup_by),
                absorbed_alt_labels=ev.get("absorbed_alt_labels", ev.get("absorbedAltLabels")),
            )
        if matched:
            self._invalidate_graph_concept_cache()
        return matched


#: #3998 (D30): the declared `:Source` node-property surface, exposed at module
#: level so the OTHER write path that reaches `:Source` — the generic
#: `sdk._update_entity` tenant surface — and the provenance READ can enforce
#: and filter against the SAME declaration. Two copies of this set would be two
#: contracts, and the one that drifts is the one that stops being true.
_SOURCE_NODE_PROP_NAMES: frozenset = _EntityHandlers._SOURCE_NODE_PROPS
# The SERVER-MANAGED subset of the declaration: written only by `_upsert_source`'s
# fixed clauses (and validated by `raw_state.validate_raw_state`), never by a
# caller-supplied property map. `_update_entity` refuses these on a `:Source` —
# its allowlist is the whole declaration (which MUST admit `rawState`, or the
# state could not be written at all), so without this second set the documented
# tenant route could CLEAR a recorded absence by passing `rawState=None`, or
# persist an unvalidated `rawState='banana'` (#3998 review round 4).
#
# Put this IN FRONT of the declaration, never instead of it: the declaration is
# the read filter's contract (what may appear), this is the write filter's
# (what a caller may set).
_SOURCE_SERVER_MANAGED_PROPS: frozenset = frozenset({
    "rawState", "rawStateAt",
    # #3644: a version's valid-time window is minted by the writer (one clock,
    # shared with `updatedAt`) and journalled — it is never a caller-asserted
    # property. Declaring it on the node makes it readable and makes the read
    # filter keep it; listing it HERE is what stops
    # `tortoise_update_entity(url, validFrom=...)` from writing a window no
    # transition produced (the same "declared ⇒ writable" trap #5196 round 3
    # found for `__runId`). The transition facts (`previousValidTo`,
    # `previousContentHash`) and the remove-side spelling (`validTo`,
    # `valid_to`) are the same class — PR #8016 code-review ISSUE 1: a caller
    # `previousValidTo` collided with the explicit keyword on the journal emit.
    "validFrom", "validTo", "valid_to", "previousValidTo",
    "previousContentHash",
    # #18051: connector erasure/tenancy ownership props are minted by the
    # connector admission path via the internal scope route, never caller-set.
    "externalCoordinate", "orgId", "graphId", "connectorId",
    "logicalSourceKey", "admissionScope",
    "providerProperty_driveFolderIds",
    "providerProperty_driveSourceVersion",
    "providerProperty_driveFolderRetired",
    # `__runId` is DECLARED (it is written to the node by `_upsert_source`'s
    # `run_clause`) but must stay CALLER-UNSETTABLE. `_update_entity` uses the
    # declaration as its WRITE allowlist, so declaring it without listing it here
    # made it writable through the MCP tool `tortoise_update_entity`: measured,
    # `update_entity(url, __runId="TENANT_FORGED")` was accepted, journalled into
    # the EntityMutated record and SURVIVED `rebuild_all` (#5196 round 3, P2).
    # This is the "put this IN FRONT of the declaration, never instead of it"
    # rule the comment below states.
    "__runId",
    # Lane L5 (#5097): the session-capture writer's provenance spellings. They are
    # DECLARED (read surface, #1352) and REPLAYED (only for a record that declares
    # itself a capture completion — `_SOURCE_CAPTURE_REPLAY_PROPS`), but they are
    # minted by the writer, never asserted by a caller: without this entry the
    # generic tenant route would persist a forged `eventId`/`sessionId` on the
    # node AND into the `EntityMutated` record, where a rebuild restores it — the
    # same `__runId` hole (#5196 round 3, P2) one line up.
    "sessionId", "capturedAt", "eventId",
    # #10000: the S1 narrative is NOT a node property at all. §9.1/D1 places it
    # in Postgres (`public.session_narrative`, #9555), and the commit writer's
    # raw `SET s.story_arc` is deleted — but the property stays DECLARED (legacy
    # nodes read back; ONTOLOGY §4.4 lists it), so without this entry the
    # generic tenant route can put the prose back: measured,
    # `update_entity(<source url>, story_arc=<narrative>)` is accepted, journalled
    # into an `EntityMutated` record, and SURVIVES `rebuild_all` — the `__runId`
    # hole one property over (#5196 round 3). Declared ⇒ readable; listed HERE ⇒
    # caller-unsettable.
    "story_arc",
})
# The SERVER-MANAGED subset for `:Event` — the write filter's counterpart of
# `_SOURCE_SERVER_MANAGED_PROPS`, consumed by the generic tenant route
# (`sdk._update_entity`, the surface behind the MCP tool `tortoise_update_entity`)
# where it reaches an `:Event` target. `:Event` has no read DECLARATION (no
# `filter_*_props` over it), so this set is the whole contract: it names the keys
# a caller may NOT set through that route. It is a SET rather than a single key
# for the same reason as the Source one — the next such key must not need a
# second guard, and two copies of one contract is how the copy that drifts stops
# being true.
_EVENT_SERVER_MANAGED_PROPS: frozenset = frozenset({
    # #10000 / D1 (§9.1): the S1 narrative is text in Postgres
    # (`public.session_narrative`, #9555), never a node property. The commit
    # writer stops writing it, `_EVENT_HANDLED` stops the `EventRecorded` fold
    # from restoring it, and without this entry the generic tenant route still
    # puts it back: MEASURED at #10389's review head, before this entry,
    # `update_entity(<agentSession eventId>, story_arc=<prose>)` was ACCEPTED,
    # persisted live, journalled into an `EntityMutated` record, and SURVIVED a
    # `rebuild_all` — the `__runId` hole (#5196 round 3) one property over, on
    # the label whose prose-free state this change's own pin asserts.
    # `_EVENT_HANDLED` alone does NOT close it: that skip set is consulted by the
    # FOLD, and this route writes caller props straight through `SET n += $props`.
    "story_arc",
})

# The label → server-managed-set TABLE (#10389 review P2, the #3860 one-table
# rule this change already invokes elsewhere). TWO consumers, ONE contract:
#   * the LIVE tenant route (`sdk._update_entity`, behind the MCP tool
#     `tortoise_update_entity`), which writes caller props with a live
#     `SET n += $props` and consults no label skip-set; and
#   * the REPLAY fold (`projection._FalkorProjection__fold_entity_mutation`,
#     reached by `apply`, `rebuild_all`, `recover_from_log` and
#     `backup.restore`), which applies a JOURNALLED state map verbatim.
# ⛔ Both halves are load-bearing and neither implies the other. A live-writer
# fix cannot retire bytes already in a journal — the same argument the `:Source`
# arm has carried since #3998 ("the bytes are already in the journal on any
# deployment that ran one"). Measured at #10389's review head: the `:Source`
# side was defended on BOTH arms while `:Event` was defended on ONE, so
# `update_entity(<agentSession eventId>, story_arc=…)` on ANY pre-fix head left
# an `EntityMutated {label: "Event", state: {story_arc: …}}` line that the next
# `rebuild_all` re-materialised on the anchor §9.1(b) calls prose-free.
# Keyed by label, so the next label that grows a managed set (or the next key on
# one of these) cannot leave one arm behind: an arm reading the table is
# automatically covered, and an arm NOT reading it is the visible defect.
_SERVER_MANAGED_PROPS_BY_LABEL: dict[str, frozenset] = {
    "Source": _SOURCE_SERVER_MANAGED_PROPS,
    "Event": _EVENT_SERVER_MANAGED_PROPS,
}

# The IDENTITY keys of a `:Source` — NOT refused to a caller-supplied map.
# `create_source` treats these as server-managed (it MERGEs on `url` and mints
# `canonicalUrl`/`urlAliases`), and an earlier revision of the `_update_entity`
# `:Source` guard refused them there. That refusal was WRONG and left this branch
# red: #5438 (`58cd62ed3`, merged, an ancestor of this branch's base) made a
# url-keyed `:Source` WRITABLE through the generic entity surface, and main pins
# it (`tests/test_url_keyed_source_write_4649.py`, both
# `TestUrlKeyedSourceIsWritable` and `TestTheStateReadBackIsTheSameStatement`), so
# `url` MUST stay writable through that route. The measured consequence the
# refusal was aimed at is real and PRE-EXISTING to #3998: `update_entity(url,
# url=<2 KB body>)` rewrites the MERGE key and, after a rebuild, yields DUPLICATE
# `:Source` nodes and an EMPTY provenance chain for the Point. That is #4649's
# structural issue (the outer label loop takes the FIRST matching label), not a
# licence to refuse a write main requires; it is recorded there. (`id` is
# separately refused by `_sanitize_props(reject_id=True)` at the SDK boundary.)
_SOURCE_IDENTITY_PROPS: frozenset = frozenset({
    "url", "canonicalUrl", "urlAliases",
})


# A legacy URL can identify a mutation only if exactly one Source owns it.
# Check in the write itself, before changing the lookup key. A retained
# stable ID or another evicted owner still rules out this URL fallback.
_UNIQUE_SOURCE_MATCH = (
    "WITH n LIMIT 2 WITH collect(n) AS owners WHERE size(owners) = 1 "
    "WITH owners[0] AS n "
    "OPTIONAL MATCH (byId:Meta {key:'skos:Source:' + $id}) "
    "WITH n, byId WHERE byId IS NULL OR (n.id IS NULL AND byId.sourceUrl = $id) "
    "OPTIONAL MATCH (other:Meta {sourceUrl:$id}) "
    "WHERE other.key <> 'skos:Source:' + coalesce(n.id, n.url) "
    "WITH n, other WHERE other IS NULL "
)
# Heal an ID-less legacy node before its URL can move, just as
# source_identity._heal_source_id does on reference resolution.
_SOURCE_URL_WRITE = _UNIQUE_SOURCE_MATCH + "SET n.id = coalesce(n.id, n.url) "



def _source_revision_props(props: dict) -> dict:
    """Keep URL-only revisions coherent on live writes and in older journals."""
    if "url" in props and not props.get("canonicalUrl"):
        return {**props, "canonicalUrl": normalize_source_url(props["url"])}
    return props


def filter_source_props(props: dict) -> tuple[dict, list[str]]:
    """Split a property map for a `:Source` into (declared, denied). #3998.

    ONE filter for the READ paths and for a REPLAYED property map. The live write
    paths enforce the same declaration through two deliberately DIFFERENT sets,
    because a caller may set less than may appear on the node:

      * `_upsert_source` (the caller passthrough) uses `_SOURCE_EXTRA_PROPS` —
        the narrow set a caller is allowed to ADD via `create_source(...)`.
      * `_update_entity` uses `_SOURCE_NODE_PROP_NAMES`, minus the server-managed
        subset it refuses outright. It does NOT refuse the identity keys: main
        requires a url-keyed `:Source` to stay writable through that route
        (#5438 / `tests/test_url_keyed_source_write_4649.py`).
      * the replay fold and the read paths (this function) use
        `_SOURCE_NODE_PROP_NAMES` — a replayed map is already-persisted state, so
        the question is what may APPEAR, not what a caller may set.

    Stated plainly because an earlier revision of this docstring claimed a single
    uniform enforcer, which the code does not do — and the two-set shape is the
    design, not a slip.
    """
    denied = sorted(k for k in props if k not in _SOURCE_NODE_PROP_NAMES)
    kept = {k: v for k, v in props.items() if k in _SOURCE_NODE_PROP_NAMES}
    return kept, denied

#: Which labels' WHOLE property map a read surface may publish. ⛔ Graded as a
#: SET, never as a node's first label: a node may carry several
#: (``(:Object:Source)``, ``(:Subject:Source)``, ``(:Object:Event)`` are named
#: production shapes elsewhere in this tree), and the read side sees only the
#: branch it resolved through — so a rule keyed on one label is only as strong as
#: that label's position. Lives HERE, not in a route module, because the decision
#: is shared by the REST by-id routes, the ``/belief`` provenance arm, the SDK
#: entity accessor (``TortoiseSDK._get_entity``) and the MCP auto-detect arm
#: (``mcp_server._get_auto_detect``); a second copy is a second rule.
#: ⛔ The RECORD-served arm (``TortoiseSDK.get_entity`` → ``_get_entity_served``
#: in an ARMED ``prefer``/``record`` deployment) is graded through the same
#: predicate: ``record_serve.ServedAnswer`` carries the answer's ``labels``
#: (internal only — never serialized by ``as_wire()``/``absent_wire()``) and the
#: door applies :func:`publishable_payload` before publishing (#14655). The
#: typed point door (``TortoiseSDK._get_point`` on its caller-facing
#: ``served_out`` arm) fetches ``labels(n)`` alongside ``properties(n)`` and
#: grades the same way; its INTERNAL accessor (``served_out=None``) stays raw for
#: mid-write callers.
#: ⛔ ``Session`` is in the set because it is a READ ROOT and its props are not a
#: payload. ``navigation._ROOT_BRANCHES`` carries it as "the one deliberate
#: addition (a legacy root outside ``_CANONICAL_ENTITY_ID_PROPS``)", so
#: ``entityProfile`` / ``tortoise_traverse`` / ``entity_relations``' root preview
#: all resolve through it — and while it was OUTSIDE this set a session root
#: published ``{id, type}`` alone (measured: ``turn_count``, ``harness``,
#: ``model``, ``machine_id`` and ``created_at`` dropped) while the SAME node as a
#: NEIGHBOUR under a DIFFERENT root on the same surface came back whole, because the
#: neighbour path (``_parse_node_with_identity``) filters ``:Source`` rather than
#: allow-listing. The figures are not secret and are already served by the session
#: doors themselves — ``hosted_api``'s ``GET /v1/sessions`` (``list_sessions``'
#: query) and ``GET /v1/sessions/{id}`` (the detail query) both ``RETURN s.id,
#: s.created_at, s.turn_count, …, s.harness, s.machine_id, s.model``, and
#: ``activation_scorecard.FUNNEL_QUERY`` returns the same three scalar columns — so
#: denying them here made one surface contradict the door beside it. ⛔ Cited by
#: NAME, not by line: this very lane's review had to re-derive three rotted
#: ``hosted_api.py:<n>`` cites, and a line number in a permanent rationale is the
#: next one to rot. ⛔ NOT ``LIFETIME_MEMORY_QUERY``: that one aggregates
#: (``min(s.created_at)``, ``count(DISTINCT s)``) and returns none of these columns;
#: citing it here was a review finding against this comment's first cut.
#: ⛔ This is NOT a widening beyond the pre-#14593
#: behaviour: the root used to publish ANY label's map unfiltered, so including
#: ``Session`` is strictly narrower than what shipped. And it opens no ``:Source``
#: leak — the grading is a SET and deny-by-default, so a hybrid
#: ``(:Session:Source)`` still fails on the ``Source`` half (measured).
PUBLISHABLE_PAYLOAD_LABELS: frozenset = frozenset(
    {"Point", "Object", "Subject", "Event", "Session"})


def label_set_publishable(labels) -> bool:
    """May a read surface publish this node's whole property map?

    ⛔ DENY BY DEFAULT INCLUDES ABSENCE. An empty set is NOT publishable:
    ``all(... for lbl in [])`` is vacuously True, which would let a label-less
    node through — a mutant measured passing an earlier version of this rule.

    Accepts the label list the resolution returns additively (``labels``), and
    callers that only have the older single spelling pass a one-element list; the
    pair is deliberately the same decision either way.
    """
    if not labels:
        return False
    if isinstance(labels, str):
        labels = [labels]
    kept = [lbl for lbl in labels if lbl]
    if not kept:
        return False
    return all(lbl in PUBLISHABLE_PAYLOAD_LABELS for lbl in kept)


def publishable_payload(props: dict, labels) -> dict:
    """One property map under the ``#3998`` disclosure rule, graded as a SET.

    The COMPOSITION of the two halves that live here — the decision
    (:func:`label_set_publishable`) and the filter (:func:`filter_source_props`) —
    so a read surface that publishes a resolved node's map has ONE call to make
    and cannot get the pair wrong.

    ⛔ THIS EXISTS BECAUSE THE PAIR WAS RE-ASSEMBLED PER DOOR AND ONE DOOR WAS
    MISSED (#14593 review P1). By the time of that finding, four surfaces already
    spelled out the same two lines (the REST by-id routes via
    ``hosted_api._layer_payload``, the ``/belief`` provenance arm, the SDK entity
    accessor, the MCP auto-detect arm) — and ``entity_reads.list_layer``, the
    read behind ``GET /v1/objects`` and ``GET /v1/subjects``, spelled out neither,
    so a hybrid ``(:Object:Source)`` / ``(:Subject:Source)`` published its stored
    ``text``/``content`` on the LIST routes while the by-id routes withheld it.
    A door that has to remember two calls is a door that can forget both; a door
    that has to remember one is the shape this function makes possible.

    ``labels`` is the label SET (``labels(n)``), never a single branch label — the
    resolution's ``label`` field is the branch that MATCHED, which is only as
    strong as that branch's position in the union. Callers holding solely the
    older single spelling pass a one-element list and keep exactly the previous
    behaviour.

    Returns a NEW dict in both arms: a caller must not be able to mutate the
    resolved entry's own map through this.
    """
    if label_set_publishable(labels):
        drop = internal_ep_props_to_strip()
        return {k: v for k, v in props.items() if k not in drop}
    return filter_source_props(props)[0]
