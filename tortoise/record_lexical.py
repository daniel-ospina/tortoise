"""The record-served LEXICAL set read — the candidate generator §9.1 says is missing (#13103).

WHY THIS MODULE EXISTS
======================
`docs/architecture/SEARCH-ARCHITECTURE.md` §9.1 records the CONSEQUENCE of a
bounded residency window on the text leg, and it is not a ranking subtlety:

    "The leg that decides it is the text leg, and it is the one §6.2 keeps in
    the graph. A ``db.idx.fulltext`` index covers the nodes the graph holds;
    the record does not serve set-shaped reads (``record_serve.ANCHORED_READS``
    marks ``whole-graph`` and ``anchored-neighbours`` as not served). §7's
    seed-materialisation repair therefore cannot reach a demoted candidate: the
    index cannot mint an id for a node it does not index, so there is nothing to
    materialise."

⇒ A demoted node is **unfindable by search**. The dogfood measurement on
2026-12-06 is that shape end-to-end: the record held 231,543 points, a cold node
was readable by id (``servedFrom: "record"``, full content and provenance), and
**searching for that node's own words did not find it**. Writable, readable, and
not fully searchable is not "working as intended".

§9.1 names three routes out, and only one of them is a build rather than a
reopen: *"every demoted answer is labelled with a reason and repaired from the
record, which needs a record-served set read the record does not have."* **This
module is that set read.** It is the lexical twin of ``record_vector`` (the dense
leg that already moved, #11642/#4051 V1) and it is deliberately built the same
way, so the two candidate generators a window needs cannot drift apart.

WHAT IT IS NOT — the contradiction test, answered in the open
=============================================================
* ⛔ **NOT A SECOND RANKING AUTHORITY, AND SINCE `#15597` NOT A TAIL EITHER.**
  The index HAS moved: the owner's ruling on `#15597` (2026-12-07) moved text
  search to Postgres, `tortoise/graph_text_index.py` stops building the graph's
  ``db.idx.fulltext`` indexes on a store whose reader is armed, and
  ``search_engine.run_fts_query`` asks THIS module FIRST — the graph leg is the
  FALLBACK, one answer per read rather than an interleaving of two. The rows come
  back in the SHAPE the graph leg yields — ``[(id, score), …]``, best first — so
  whichever leg answered, the caller's single RRF pass consumes it identically;
  this module embeds no fusion formula. ⚠️ Whether this read is ASKED at all is
  not this module's decision either: the RESIDENCY ROUTER owns it
  (:func:`set_read_route`, `#15546`), and a ``serve`` route supplies no searcher.
  What `#15597` changed is the ORDER — the record answers before the graph is
  consulted, because it can answer over every row in the tenant rather than only
  the resident ones, so "a saturated resident answer must not hide a record-only
  match" is now unconditional instead of a fusion rule.
* ⛔ **NOT a retention policy.** It deletes nothing, hides nothing, and refuses no
  write. ``#13082``/``#13989``: the record is the source of truth and the graph is
  a bounded projection of it; reading the source is the design, not an exception.
* ⛔ **NOT a new status term.** A faulted-in answer is a COMPLETE answer served
  from the source of truth. It carries the label ``residency: "faulted-in"``
  (``residency.py``'s field, whose own text forbids a fifth *status* term), never
  ``degraded`` — nothing is impaired.

THE INDEX DECISION, AND WHY IT IS NOT THE ONE THE EVIDENCE WARNED ABOUT
======================================================================
``#13103``'s body prices a restore two ways: **0.03 s** with the index dropped,
**1.585 s** with the fulltext index kept — *"and that one blocks other tenants"*.
Both of those are costs of putting the node BACK. This leg pays neither, because
**it does not restore anything**: it answers from the record and returns. That is
also what every comparable system does on a cold-tier miss (Redis ``CLIENT
TRACKING`` refetches rather than repopulating the client cache synchronously;
pgvector/Postgres answers from the heap, ClickHouse from the part, Elasticsearch
from the shard) — and the field's contract is *"return the same semantic result
regardless of residency; expose residency only as telemetry or an
application-level envelope"*. So the repair is a RECORD READ, and the graph's
fulltext index is never rebuilt on a search path — the tenant-blocking 1.585 s
arm cannot be reached from here by construction.

What that costs: a node that is faulted in is **still not resident**, so the next
query for it faults in again. That is the ``fault_in_rate`` M5 measures
(``docs/evidence/14015-m5-miss-rate/``) — 5.7 % ``:Object`` / 1.4 % ``:Point`` at
pro's window on a 150 MB graph — and paying it as IOPS is the priced design.
Warming would trade that for a write on the read path plus an index rebuild, which
is exactly the arm the evidence measured as blocking.

The index that DOES pay is the one on the RECORD, and it is cheap because
`#13099` measured it: Postgres ``ts_rank``/``ts_rank_cd`` is built-in (no
extension, no preload, no worker, no AGPL), its GIN index measured **64 KB** on a
2,000-document corpus against ParadeDB's 3.13 MB, and on our committed corpus it
is **within noise at the head and significantly ahead at depth**
(+9.23 nDCG@100 [+6.68, +11.85], +13.58 recall@100 [+10.46, +16.78] against the
in-graph leg). Since `#15597` this leg is the PRIMARY read (the graph is the
fallback), so the head matters as much as the depth — and the artifact under
``docs/research/2026-12-09-15597-text-move/`` measures exactly that, per label.
The GIN index lives in Postgres, so it costs the graph nothing.

WHICH LABELS ANSWER, AND WHICH DECLINE BY NAME
==============================================
``LABEL_SERVED`` is the registry, and it carries **ALL FIVE** labels the graph's
``db.idx.fulltext`` index declares (``projection._FULLTEXT_INDEX_LABEL_FIELDS``:
``Point``, ``Event``, ``Subject``, ``Object``, ``Source``). Serving fewer than the
index it replaces is a silent capability loss on the rest — the `#15597` review
caught this section still describing the pre-move, three-label fault-in tail.

* ``point`` — ``content`` ∪ ``search_keys`` ∪ ``quote`` (the graph's own
  ``sparse.POINT_INDEX_TEXT_FIELDS``, so retiring the index cannot lose the
  verbatim source text `#11682` added);
* ``object`` — ``name`` ∪ ``title`` ∪ ``canonical_name`` (a superset of the
  graph's ``name``-only index);
* ``subject`` — ``name`` (``public.subject`` has no ``canonical_name`` column);
* ``event`` — ``subject`` ∪ ``name``, the graph's own two fields;
* ``source`` / ``document`` — ``_search_text``, the graph's own field, split by
  the D10 discriminator: the graph carries it as ``props.documentKind`` and the
  record carries it as the REAL COLUMN ``document_kind``, so
  ``document`` ⟺ ``document_kind IS NOT NULL`` and ``source`` ⟺ it IS NULL,
  applied BEFORE ``LIMIT`` exactly as the graph branch applies it. Serving one
  flag without that discriminator is the D10 defect ``search_engine`` documents
  at its own status filter (a ``document`` search returning provenance Sources,
  and the reverse).

⛔ ``operator`` DECLINES, and that is a decision rather than an omission: an
operator's rankable surface is its epistemic scalars, which the record REFUSES
as columns (``chk_point_props_no_derived``). Its branch in ``search_engine`` is
structural (label ``CONTAINS``), so it needs no record leg.
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from typing import Any

from .env_truthy import is_truthy
from .sparse import or_query_terms

LOG_NAME = "tortoise.record_lexical"

# The graph fallback can shorten the caller's wait below the per-statement
# timeout. Only optional expansion spends this remaining wall-clock budget.
record_read_deadline: ContextVar[float | None] = ContextVar(
    "record_read_deadline", default=None)
_BACKFILL_RESERVE_MS = 100  # cancellation, rollback and final eligibility checks

#: The arming surface. Default OFF — a default deployment pays no extra statement
#: and its reads are byte-identical.
#:
#: ⛔ ARMING THIS IS TWO DECISIONS IN ONE, so it is named here and in
#: ``.env.example``. It arms the READ, and ``graph_text_index.record_armed``
#: delegates to :func:`armed` — so the same switch is what lets a store retire
#: its graph ``db.idx.fulltext`` indexes. An unarmed leg is why the graph keeps
#: its index: with nothing to answer from the record, retiring the index would be
#: a silent capability loss on all five labels (the `#15597` review P0).
ARMING_ENV = "TORTOISE_RECORD_TEXT_LEG"

#: #14000 — which PostgreSQL lexical engine serves the record's keyword leg.
#: Default ``tsvector`` (built-in, no extension) so deployments without
#: ParadeDB stay byte-identical and safe. ``pg_search`` opts into ParadeDB's
#: BM25 leg (``@@@`` + ``paradedb.score``) when the extension and the optional
#: BM25 indexes are installed; a missing extension/operator/function falls back
#: to ``tsvector`` and declares the fallback on the leg trace.
ENGINE_ENV = "TORTOISE_RECORD_LEXICAL_ENGINE"
ENGINE_TSVECTOR = "tsvector"
ENGINE_PG_SEARCH = "pg_search"
PG_SEARCH_UNAVAILABLE_FALLBACK = "pg_search_unavailable_fallback_tsvector"
PG_SEARCH_FALLBACK_MECHANISM = "tsvector_fallback"

#: PostgreSQL error codes that mean the pg_search extension/index/operator/
#: function is not available on this database — never a tenant or permission
#: refusal (42501 stays fail-closed). 42883 undefined_function, 42704
#: undefined_object, 42703 undefined_column, 0A000 feature_not_supported,
#: 42809 wrong_object_type, 42P01 undefined_table, 58P01 undefined_file.
#: ``XX000`` is deliberately NOT here: it is pgrx's generic internal_error and
#: is classified only when a pg_search-named message reports a missing/
#: undetermined index (see :func:`_is_pg_search_unavailable_error`).
PG_SEARCH_UNAVAILABLE_CODES = frozenset({
    "42883", "42704", "42703", "0A000", "42809", "42P01", "58P01",
})


def lexical_engine() -> str:
    """Resolve the keyword engine from ``TORTOISE_RECORD_LEXICAL_ENGINE``.

    Read at call time (tests/harnesses flip it in-process). Unset, blank, or
    any invalid value resolves to :data:`ENGINE_TSVECTOR` — fail safe, never a
    silent switch to an extension the deployment may not carry.
    """
    raw = (os.environ.get(ENGINE_ENV) or "").strip().lower()
    if raw in ("", ENGINE_TSVECTOR):
        return ENGINE_TSVECTOR
    if raw == ENGINE_PG_SEARCH:
        return ENGINE_PG_SEARCH
    logging.getLogger(LOG_NAME).warning(
        "%s=%r is not one of tsvector|pg_search — using %s",
        ENGINE_ENV, raw, ENGINE_TSVECTOR,
    )
    return ENGINE_TSVECTOR


#: The ts_rank configuration. ONE declared setting, no per-customer tuning
#: (`#13099` §6). ``simple`` because our corpus is mixed-language and ``english``
#: would stem Spanish/Spanish-English identifiers into collisions that the graph's
#: own leg does not make; the artifact measured both and neither lost at depth.
TS_CONFIG = "simple"

#: ``entity_type -> (table, key_column, text expression, recency columns, extra)``.
#:
#: The text expression is an IMMUTABLE SQL expression so the migration's GIN index
#: can be built on exactly these bytes — an index built on a different expression
#: is an index the planner will not use, which is the silent seq-scan shape
#: `tools/vector_parity_13906.py` exists to catch for the dense leg.
#:
#: ``extra`` is a fixed SQL predicate appended to the read (never caller text),
#: and it is how the two halves of the `:Source` population stay apart: the
#: graph carries the discriminator as `props.documentKind`, and the record carries
#: it as the REAL COLUMN `document_kind` (`20261012000001_record_event_stream.sql`),
#: so the D10 split is expressible in SQL and needs no `props` read.
#:
#: ⛔ ALL FIVE FULLTEXT LABELS ANSWER HERE (#15597). The graph's
#: ``_FULLTEXT_INDEX_LABEL_FIELDS`` declares five; a text surface that serves
#: three of them is a silent capability loss on the other two, and the
#: projection stops building the graph index this leg replaces.
LABEL_SERVED: dict[str, tuple[str, str, str,
                              tuple[str | None, str | None], str | None]] = {
    "point": (
        "point",
        #: ``id`` and ``node_key`` are the same datum for a Point (record_projection
        #: says so in as many words); ``coalesce`` is belt-and-braces for a row
        #: written before the projection filled it.
        "coalesce(t.id, t.node_key)",
        #: ⛔ ``quote`` IS LOAD-BEARING. The graph's ``:Point`` index is
        #: ``sparse.POINT_INDEX_TEXT_FIELDS`` = (content, search_keys, quote) —
        #: the verbatim source text `#11682` added on purpose — so a record
        #: expression without it loses a capability the moment the graph index is
        #: retired (the `#15597` review P1). ``public.point.quote`` is a real
        #: column (`20261012000003_record_epistemic.sql`), so this is the same
        #: field set on both sides.
        "coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '') "
        "|| ' ' || coalesce(t.quote, '') "
        # #15708: the FOURTH graph-side field — the flat mirror of a user-forced
        # merge's preserved `aliases[]`. ⛔ IT MUST BE HERE: the graph index is
        # RETIRED on a record-backed store (`#15597`), so a field the graph
        # declared but the record expression omits is a capability the record
        # silently does not have. The column is `props->>'_aliasText'` (a
        # property, not a real column), so the forward migration's GIN index
        # spells the SAME expression — see
        # `20261211000001_record_text_aliases.sql`.
        "|| ' ' || coalesce(t.props->>'_aliasText', '')",
        ("t.created_at", "t.updated_at"),
        None,
    ),
    "object": (
        "object",
        "coalesce(t.id, t.node_key)",
        "coalesce(t.name, '') || ' ' || coalesce(t.title, '') "
        "|| ' ' || coalesce(t.canonical_name, '') "
        "|| ' ' || coalesce(t.props->>'_aliasText', '')",  # #15708
        ("t.created_at", None),
        None,
    ),
    "subject": (
        "subject",
        "coalesce(t.id, t.node_key)",
        # ⚠️ `public.subject` has NO `canonical_name` column (its columns are
        # `name`, `subject_kind`, `superseded_by`, `superseded_at` — measured on
        # the real schema). Naming a column the table does not have would make the
        # statement raise on every `subject` read, so the expression is `name`
        # alone and the migration's GIN index matches it exactly.
        "coalesce(t.name, '') || ' ' || coalesce(t.props->>'_aliasText', '')",
        ("t.created_at", None),
        None,
    ),
    # ``:Event`` is indexed on `subject` + `name` by the graph leg
    # (`_FULLTEXT_INDEX_LABEL_FIELDS`), and the record row carries both columns.
    "event": (
        "event",
        "coalesce(t.event_id, t.node_key)",
        "coalesce(t.subject, '') || ' ' || coalesce(t.name, '')",
        #: ⛔ ``updated_at`` IS THE PRIMARY TIE KEY, and ``captured_at`` is its
        #: FALLBACK — the shape ``search_engine.recency_tie_clause`` renders
        #: (``updatedAt`` then ``createdAt``): this tuple is (created, updated), so
        #: the tail emits `CASE WHEN coalesce(updated_at,'') = '' THEN
        #: coalesce(captured_at,'') ELSE updated_at END`, which is the same CASE
        #: over the record's own creation clock. This row used to name
        #: ``captured_at`` ALONE under a comment claiming the tie order MIRRORS that
        #: clause — so a never-updated Event (the common one: every EventRecorded is
        #: stamped with ``createdAt``) tied differently on the two legs, at exactly
        #: the ``LIMIT`` boundary `#13103` round 3 requirement 6 exists to protect.
        #: ⚠️ DECLARED RESIDUAL: ``public.event`` has NO ``created_at`` column
        #: (measured: ``captured_at`` / ``updated_at`` / ``mined_at``), so
        #: ``captured_at`` IS the record's creation clock here — the graph falls
        #: back to ``createdAt`` and the record to ``captured_at``, which are the
        #: same datum from the two stores, and ``record_vector``'s event leg names
        #: ``updated_at`` alone (no fallback).
        ("t.captured_at", "t.updated_at"),
        None,
    ),
    # D10: document ⟺ documentKind non-NULL, source ⟺ documentKind NULL — the
    # same predicate the graph branch applies, on the column the record has.
    "source": (
        "source",
        "coalesce(t.url, t.node_key)",
        "coalesce(t._search_text, '')",
        ("t.created_at", "t.updated_at"),
        "t.document_kind IS NULL",
    ),
    "document": (
        "source",
        "coalesce(t.url, t.node_key)",
        "coalesce(t._search_text, '')",
        ("t.created_at", "t.updated_at"),
        "t.document_kind IS NOT NULL",
    ),
}

#: Why each unserved label does not answer. A decision that does not name its
#: exclusions in the same artifact is indistinguishable from an omission.
LABEL_NOT_SERVED: dict[str, str] = {
    "operator": (
        "an operator's rankable surface is its epistemic scalars, which the record "
        "REFUSES as columns (`chk_point_props_no_derived`) — `record_serve`'s "
        "`anchored-ep-scalars` exclusion, unchanged here"),
}


_UNSET: Any = object()


class RecordTextError(RuntimeError):
    """The record did not answer. The caller keeps the graph's answer."""


class RecordTextDeclined(RuntimeError):
    """This leg chose not to answer this read (a bound, not a failure)."""


def armed(record_dsn: str | None = None) -> bool:
    """Is the record-served lexical READ armed?

    Two conjuncts, and the second is not decoration: the flag says an operator
    asked, and a DSN says there is a record to ask. A flag with no record is a
    misconfiguration whose only honest answer is the graph branch — the branch
    that has always answered, because the payload is still in the graph.

    ⛔ ONE PREDICATE, TWO READERS: ``graph_text_index.record_armed`` delegates
    here, because the index must be retired only when THIS function says a reader
    exists. Deriving the placement from the DSN alone retired the graph index on
    stores whose text leg was unarmed — i.e. text search answered "no such index"
    on all five labels (the #15597 review P0).
    """
    if not is_truthy(os.environ.get(ARMING_ENV)):
        return False
    try:
        from .record_writer import record_dsn as _resolve

        return bool(_resolve(record_dsn))
    except Exception:  # noqa: BLE001, RUF100 — a broken arming surface is "unarmed"
        return False


#: What ``declaration_read`` reports when the marker was never READ. ⛔ NOT ``None``
#: and NOT ``absent:no-meta-node``: "read, held nothing" is the latter, and the two
#: have different repairs — one is a flag, the other a `:Meta` node — so collapsing
#: them is the same conflation ``declaration_source`` exists to end, one level up.
#: (``_marker_read`` never returns ``None``: a ``None`` would re-create that fold.)
MARKER_NOT_READ = "unread:TORTOISE_RESIDENCY"


def _marker_read(declared, *, read: bool) -> str:
    """What the MARKER held, in the module's own `source` vocabulary.

    ⛔ ``read`` IS PASSED IN, never re-derived. ``residency_enabled()`` decides once,
    at the top of :func:`set_read_route`; asking it a second time here would be a
    second decision over the same evidence, and if the two disagreed the field
    would report ``absent:no-meta-node`` — *"the marker was read and held
    nothing"* — for a call that never read it.

    ⛔ AND "READ, HELD NOTHING" IS ``declared.source is None``, NOT ``declared is
    None``. ``read_declaration`` returns a real ``ResidencyDeclaration`` when there
    is no ``:Meta`` node (``residency.py``), so keying the sentinel on the object
    would leave it unreachable and leave the fold this field exists to undo.
    """
    if declared is not None:
        return declared.source or _ABSENT_MARKER
    return _ABSENT_MARKER if read else MARKER_NOT_READ


#: The marker WAS read and carried nothing: no `:Meta` node in this graph.
_ABSENT_MARKER = "absent:no-meta-node"


def set_read_route(g, out: dict | None = None):
    """The RESIDENCY route for ONE SET read — the search door's decision (#15546).

    ⛔ **This leg's tail was never a residency decision, and that is the defect.**
    ``run_fts_query`` asked the record only when the GRAPH CAME UP SHORT
    (``len(rows) < limit``), which is a statement about how many rows the query
    returned — never about whether the cache could SEE everything the query
    matched. On a partial cache (``#13082`` P0-a: a ``cache_tier='record_only'``
    row is deliberately not projected, so the graph is a capped projection by
    construction) a query that matches many resident nodes returns ``limit``
    rows, the graph is declared "saturated", and a record-only node whose words
    are IN the query is never even looked for — it is `#7952`'s one wrong answer
    that is indistinguishable from a right one.

    So the decision is the ROUTER's, one level up from the row count:
    :func:`residency_router.route_residency` — the SAME seam
    ``sdk._fault_in_seed`` calls for a traversal seed — fed this module's marker.

    THE MARKER FOR A SET READ. A search names no ``label:key`` coordinate, so the
    per-key question the marker was built for (``mark_residency(…, key=…)``) is
    not askable and ``coordinate`` stays ``None``. The askable question is
    ``ResidencyDeclaration.covers(None)``, which is exactly the set-read arm the
    marker already states: a COMPLETE declaration covers everything, so the
    graph's index covers everything the query can match and the record adds
    nothing; a PARTIAL declaration covers only the keys it ENUMERATES, so
    *"we hold a subset"* is not a claim about any node this query wants.

    ⛔ NO DECLARATION IS NOT "COMPLETE" HERE, and this is the one judgement the
    function makes. ``residency.read_declaration`` fails safe to ``complete``
    because §2.0 holds the FalkorDB limit high, so an ABSENT declaration means
    "the cache was never told it is partial". For THIS leg the operator has
    already said it: arming ``TORTOISE_RECORD_TEXT_LEG`` is the statement *"the
    graph's text index is not the whole answer, ask the record"*, which is what
    the flag is FOR. Reading that arming as ``hot`` would leave the leg built,
    deployed, armed and inert — the ``#13610`` failure mode verbatim.

    ⛔ SO THE ARMING IS EXPRESSED AS A DECLARATION, NEVER AS A SYNTHESISED
    MARKER. The distinction is load-bearing and this function got it wrong once:
    handing ``RESIDENCY_NOT_HOT`` to the router without a declaration read would
    stamp ``residency-miss`` — a claim about the cache — on a read where NOBODY
    ASSESSED the cache, which is the one thing §17.3's vocabulary forbids ("an
    unassessed marker is not a claim"); it would also be a second, unauthorised
    exception to ``TORTOISE_RESIDENCY`` (``residency``'s own text allows exactly
    one, ``#12941``'s record-serve seam, and only because there the verdict is a
    fact about which store was asked). Here the honest form is a REAL
    ``ResidencyDeclaration(coverage=partial)`` whose ``source`` NAMES the arming
    flag: the marker is then computed FROM a declaration, as it is designed to
    be, and the verdict is true of what the operator actually stated.

    Precedence, in one place because two places would disagree:

    1. an explicit ``:Meta`` declaration (``source == "meta:residency"``) WINS,
       both ways — a COMPLETE one says nothing is cold and turns the leg back
       off, which is why this returns a ROUTE rather than a boolean. ⚠️ ONLY WHEN
       ``TORTOISE_RESIDENCY`` IS ARMED: with the marker off no declaration is read
       ANYWHERE in the product (``residency``'s own contract, §2.0), and this leg
       is not an exception — so in that position the off-switch is
       ``TORTOISE_RECORD_TEXT_LEG=0``, not the declaration;
    2. otherwise the arming flag's partial declaration answers;
    3. otherwise (no explicit declaration AND the leg unarmed — a caller that
       skipped the precondition) ``marker=None``: NOT ASSESSED, which the router
       routes ``serve``. It never invents a verdict.

    ⚠️ A MALFORMED or UNREADABLE ``:Meta`` read also falls to (2), deliberately:
    ``read_declaration`` turns all three of absent/malformed/unreadable into
    ``complete``, and for this leg the fail-safe direction is ASK THE RECORD (a
    wasted statement) rather than stay silent (the false absence this module
    exists to end). ``source`` is what separates them, and it is why the check
    below keys on it rather than on ``coverage``.

    Precondition: this is only meaningful for a deployment whose leg is ARMED
    (:func:`armed`), which is what supplies the `DSN` half of that statement.
    The door checks it first; a caller that skips it asks the router a question
    it has not been given the evidence for.

    ``out`` is a CALLER-OWNED SINK (:meth:`ResidencyRoute` carries the reason,
    never the provenance) that receives ``{"declaration_source": …,
    "declaration_read": …}`` — WHAT DECIDED and WHAT THE MARKER HELD — the same
    caller-owned-sink shape ``tortoise_fts_query`` already uses for
    ``read_status_out`` / ``leg_trace`` / ``served_out`` (#3862/#8447/#12941), so
    this adds no method and changes no caller. It exists because the two facts are
    different: ``route.reason == "residency-miss"`` says WHAT was decided, and
    ``declaration_source`` says WHICH declaration decided it — an operator's
    explicit ``:Meta`` node (``meta:residency``) or this leg's own arming
    (``arming:TORTOISE_RECORD_TEXT_LEG``). Without it a measurement cannot tell
    *"the cache was declared partial"* from *"the leg was armed"*, and on an armed
    deployment with no ``:Meta`` node it would read ~100 % miss by construction.
    ``declaration_read`` is the other half: what the MARKER held, verbatim, in this
    module's ``source`` vocabulary. Its sentinels are load-bearing —
    ``absent:no-meta-node`` (read, held nothing: write a ``:Meta`` node) vs
    ``unread:TORTOISE_RESIDENCY`` (never read: arm the flag) — because those two
    have different repairs and ``None`` would fold them.
    """
    from .residency import (
        COVERAGE_PARTIAL,
        DECLARATION_META_KEY,
        ResidencyDeclaration,
        mark_residency,
        read_declaration,
        residency_enabled,
    )
    from .residency_router import route_residency

    marker_on = residency_enabled()
    declared = read_declaration(g) if marker_on else None
    if declared is not None and declared.source == f"meta:{DECLARATION_META_KEY}":
        declaration = declared
    elif is_truthy(os.environ.get(ARMING_ENV)):
        declaration = ResidencyDeclaration(
            coverage=COVERAGE_PARTIAL, source=f"arming:{ARMING_ENV}")
    else:
        # NOT ASSESSED — never a verdict. The router routes `serve` for
        # `marker=None`, which is the pre-existing behaviour.
        if out is not None:
            out["declaration_source"] = None
            out["declaration_read"] = _marker_read(declared, read=marker_on)
        return route_residency(marker=None, coordinate=None)
    if out is not None:
        out["declaration_source"] = declaration.source
        # ⛔ `declaration_source` says what DECIDED; this says what the MARKER
        # HELD. They differ exactly where the paragraph above says `source`
        # separates the cases, and dropping the second would make an operator's
        # typo read as "nothing was ever declared": with residency armed, an
        # unreadable `:Meta` read (`unreadable:ConnectionError`) and a malformed
        # one (`malformed:'partal'`) both fall to this leg's arming, so the sink
        # would report `arming:TORTOISE_RECORD_TEXT_LEG` — identical to a graph
        # with no `:Meta` node at all, and identical to each other.
        out["declaration_read"] = _marker_read(declared, read=marker_on)
    # ⭐ THE SET-READ ARM OF `mark_residency`, and `hits=0` is not a lie about the
    # answer. `hits > 0` exists to let a NON-EMPTY answer prove visibility for a
    # read that NAMED a key; a set read names none, and a non-empty answer proves
    # the cache could see *those rows*, never that it saw everything the query
    # matched. With `key=None` the marker reduces to `covers(None)` — COMPLETE
    # covers everything, PARTIAL covers only what it enumerates — which is the
    # only residency question a search can ask.
    return route_residency(
        marker=mark_residency(declaration, hits=0, key=None),
        coordinate=None)


def _resolve_scope(carried: tuple[str, str] | None = None):
    """The request's tenant, or ``None`` — delegated, never re-decided.

    ``record_vector._resolve_scope`` is the ONE resolver: it reads
    ``record_tenant_effective`` (carried > scope > env), which is the precedence
    ``#10067`` paid for. Restating it here would be a second door into the same
    decision, and the failure mode is silent (a mis-scoped read returns ZERO rows
    under RLS with no error).
    """
    from .record_vector import _resolve_scope as _one_resolver

    return _one_resolver(carried)


# Keep the winning row alongside its search key. Event and Source search
# keys can differ from node_key (#15734/5), so looking up a URL as an id
# can silently return a different row. Never fetch a vector for hydration.
_POINT_FIELDS = {
    # Extracting keys from a scalar, array or JSON null yields SQL NULL for
    # every alias field. Leave required content unresolved on such rows so
    # scoped verification cannot mistake them for healthy alias-free Points.
    "content": "CASE WHEN jsonb_typeof(t.props) = 'object' THEN t.content END",
    "is_operator": "t.is_operator",
    "op_type": "t.op_type",
    "pointKind": "t.point_kind",
    "kindConceptId": "t.kind_concept_id",
    "status": "t.status",
    "outdated": "t.outdated",
    "isClosed": "t.props->'isClosed'",
    "pipelineSlot": "t.props->>'pipelineSlot'",
    "superseded_by": "t.props->>'superseded_by'",
    "claimClass": "t.props->'claimClass'",
    "sessionId": "t.props->'sessionId'",
    "session_id": "t.props->'session_id'",
    "quote": "t.quote",
    # Search can span Spaces. Carry the item's own scope through both hit reads.
    "space_id": "coalesce(nullif(t.props->>'scope_id', ''), nullif(t.props->>'space_id', ''), "
                "nullif(t.props->>'scopeId', ''), nullif(t.props->>'spaceId', ''))",
    "source_turn_id": "t.source_turn_id",
    "span_start": "t.span_start",
    "span_end": "t.span_end",
    "validFrom": "t.valid_from",
    "validTo": "t.valid_to",
    "expiredAt": "t.expired_at",
    "_start": "t.props->'validFrom'",
    "_end": "t.props->'validTo'",
    "_expiry": "t.props->'expiredAt'",
    # Invalidation/supersession patches use snake case. An explicit null
    # clears an earlier marker, so test membership before extracting text.
    "validFromPrecision": "CASE WHEN t.props ? 'valid_from_precision' THEN t.props->>'valid_from_precision' "
                          "ELSE t.props->>'validFromPrecision' END",
    "validToPrecision": "CASE WHEN t.props ? 'valid_to_precision' THEN t.props->>'valid_to_precision' "
                        "ELSE t.props->>'validToPrecision' END",
    # The scoped alias check needs both the indexed spelling and its sources
    # from this same snapshot. Object/Subject already fold the full props map.
    # Keep JSON types. Stringifying a malformed object could make a private
    # alias look like a match in the visible title (#17671).
    "name": "t.props->'name'",
    "canonical_name": "t.props->'canonical_name'",
    "title": "t.props->'title'",
    "aliases": "t.props->'aliases'",
    "_aliasText": "t.props->'_aliasText'",
    "aliasSources": "t.props->'aliasSources'",
    "search_keys": "t.search_keys",
    "_record_quote_allowed": "NULL::boolean",
}
_HIT_FIELDS = {
    "point": _POINT_FIELDS,
    "event": {"name": "t.name", "subject": "t.subject", "eventKind": "t.event_kind",
              "kindConceptId": "t.kind_concept_id",
              "status": "t.props->>'status'", "supersededBy": "t.props->>'supersededBy'"},
    "source": {"id": "t.node_key", "title": "t.title", "sourceKind": "t.source_kind",
               "kindConceptId": "t.kind_concept_id",
               "createdAt": "t.created_at", "updatedAt": "t.updated_at"},
    "document": {"id": "t.node_key", "title": "t.title", "documentKind": "t.document_kind",
                 "genreConceptId": "t.genre_concept_id",
                 "topics": "t.topics", "summary": "t.summary", "sessionId": "t.session_id",
                 "eventId": "t.event_id", "sourcePath": "t.source_path"},
}


def _hit_properties(entity_type: str, values: Sequence) -> dict:
    fields = dict(zip(_HIT_FIELDS[entity_type], values, strict=True))
    if entity_type == "point":
        from .record_projection import _POINT_ADDRESSES, _point_address, _point_bound

        for field in _POINT_ADDRESSES:
            fields[field] = _point_address(fields[field])
        for prop, key in (("validFrom", "_start"), ("validTo", "_end"), ("expiredAt", "_expiry")):
            fields[prop] = _point_bound(fields[prop], fields.pop(key))
    return fields


def _optional_ms(deadline: float, share_ms: int | None) -> int:
    """Time left for one optional statement, including room to unwind."""
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms <= _BACKFILL_RESERVE_MS:
        raise RecordTextDeclined("insufficient time for lexical backfill")
    available = remaining_ms - _BACKFILL_RESERVE_MS
    return min(available, share_ms) if share_ms is not None else available


class _OptionalRead:
    """Bound the fold's current cursor and any cursor opened for nested reads.

    PostgreSQL restarts statement_timeout for every execute. Tighten it in
    the same round trip, including when the lifecycle reader scopes a fresh
    cursor on this transaction. Cleanup must still run in an aborted transaction.
    """

    def __init__(self, raw: Any, deadline: float, share_ms: int) -> None:
        self._raw = raw
        self._deadline = deadline
        self._share_ms = share_ms

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    def cursor(self) -> _OptionalRead:
        return _OptionalRead(self._raw.cursor(), self._deadline, self._share_ms)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        if not sql.startswith(("ROLLBACK TO SAVEPOINT", "RELEASE SAVEPOINT")):
            bound = _optional_ms(self._deadline, self._share_ms)
            sql = f"SET LOCAL statement_timeout = {bound}; " + sql
        return self._raw.execute(sql, *args, **kwargs)


def _statement_error(exc: Exception) -> RecordTextError:
    """Report driver failures without exposing SQL or bound values."""
    pgcode = getattr(exc, "pgcode", None)
    state = f" sqlstate={pgcode}" if pgcode else ""
    return RecordTextError(
        f"the record's search statement failed ({type(exc).__name__}{state})")


def _search_rows(cur: Any, sql: str, params: tuple) -> list:
    """Keep record read failures distinct from an answered empty search."""
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    except Exception as exc:
        raise _statement_error(exc) from exc


def _read_hit_props(entity_type: str, ids: list[str], *, carried: tuple[str, str] | None,
                    timeout_ms: int, source_owners: dict[str, str | None] | None = None) -> dict[str, dict]:
    """Read the bounded set of cold candidates absent from the text response."""
    from .ep_visibility import _bind_record_space_scope
    from .record_projection import scope_connection
    from .record_serve import open_record
    from .record_vector import _space_prefilter
    from .search_engine import _leg_executor

    # Resolve on the request thread. A worker has no ambient tenant.
    scope = _resolve_scope(carried)
    if scope is None:
        raise RecordTextDeclined("No tenant for candidate lookup")
    table, key, _, _, partition = LABEL_SERVED[entity_type]
    if entity_type == "point":
        key = "t.node_key"  # use the indexed primary key for the Point batch
    predicate = f" AND {partition}" if partition else ""
    space_filter = _space_prefilter(scope) if entity_type == "point" else None
    space_params = ()
    if space_filter:
        clause, space_params = space_filter
        predicate += f" AND {clause}"

    @_bind_record_space_scope
    def fetch() -> dict[str, dict]:
        folded = entity_type in ("object", "subject")
        with contextlib.closing(open_record(statement_timeout_ms=timeout_ms, consistent_read=folded)) as conn:
            cur = scope_connection(conn, scope.org_id)
            if source_owners is not None:
                # Check the proposed anchors across both families, including
                # rows outside the text window. A unique graph owner can
                # precede its replay. A legacy ID survives a change of URL.
                rows = _search_rows(
                    cur,
                    "SELECT a.url, a.id FROM unnest(%s::text[], %s::text[]) AS a(url, id) "
                    "WHERE NOT EXISTS (SELECT 1 FROM public.source s "
                    "WHERE s.org_id = %s AND s.graph_id = %s AND s.node_key = a.url) "
                    "AND NOT EXISTS (SELECT 1 FROM public.source s "
                    "WHERE s.org_id = %s AND s.graph_id = %s AND s.url = a.url "
                    "AND s.node_key IS DISTINCT FROM a.id)",
                    (ids, [source_owners[url] for url in ids],
                     scope.org_id, scope.graph_id, scope.org_id, scope.graph_id),
                )
                return {url: {"id": node_id} for url, node_id in rows}
            if folded:
                # A vector-only nomination or a refill race has no lexical
                # snapshot. Fold only the bounded candidate IDs via the PK
                # index rather than prefetching the entire label.
                from .record_vector import _folded_props_for_ids

                props = _folded_props_for_ids(conn, cur, scope, entity_type, ids)
                if props is None:
                    raise RecordTextDeclined("Lifecycle fold over budget")
                return props
            fields = _HIT_FIELDS[entity_type]
            if entity_type in ("source", "document"):
                rows = _search_rows(
                    cur,
                    f"SELECT t.url, {', '.join(fields.values())} FROM public.source AS t "
                    f"WHERE t.org_id = %s AND t.graph_id = %s AND t.node_key = ANY(%s){predicate}",
                    (scope.org_id, scope.graph_id, ids),
                )
                return {row[1]: dict(_hit_properties(entity_type, row[1:]), url=row[0]) for row in rows}
            if entity_type == "event":
                # Use event_pkey (org_id, graph_id, node_key) instead of a
                # coalesce(t.event_id, t.node_key) full sequential scan.
                # Verify the returned search key matches a requested ID.
                wanted = set(ids)
                rows = _search_rows(
                    cur,
                    f"SELECT t.node_key, {key}, {', '.join(fields.values())} "
                    f"FROM public.{table} AS t WHERE t.org_id = %s AND t.graph_id = %s "
                    f"AND t.node_key = ANY(%s){predicate}",
                    (scope.org_id, scope.graph_id, ids),
                )
                return {
                    row[1]: _hit_properties(entity_type, row[2:])
                    for row in rows
                    if row[1] in wanted
                }
            detail, detail_params = _hit_detail(entity_type, True)
            rows = _search_rows(
                cur,
                f"SELECT DISTINCT ON ({key}) {key}{detail} "
                f"FROM public.{table} AS t WHERE t.org_id = %s AND t.graph_id = %s "
                f"AND {key} = ANY(%s){predicate} ORDER BY {key}, t.node_key",
                (*detail_params, scope.org_id, scope.graph_id, ids, *space_params))
            return {row[0]: _hit_properties(entity_type, row[1:]) for row in rows}

    # The statement timeout starts after connection setup. Bound the entire
    # read so a late connection cannot hold up an already available page.
    pending: dict = {}
    with _leg_executor(1, pending) as pool:
        future = pool.submit(fetch)
        pending[future] = f"{entity_type}_content"
        return future.result(timeout=timeout_ms / 1000)


_KIND_COLUMNS = {
    "point": "t.point_kind",
    # Absent named kinds acquire the fold's ON CREATE default. Both
    # candidate windows must agree with the hydrated spelling.
    "object": "coalesce(t.object_kind, 'other')",
    "subject": "coalesce(t.subject_kind, 'other')",
    "event": "t.event_kind",
    "source": "t.source_kind",
    "document": "t.document_kind",
}

_KIND_CONCEPT_COLUMNS = {
    "point": "t.kind_concept_id",
    "object": "t.kind_concept_id",
    "subject": "t.kind_concept_id",
    "event": "t.kind_concept_id",
    "source": "t.kind_concept_id",
    "document": "t.genre_concept_id",
}

#: #16614 — hardened SECURITY DEFINER lexical search RPCs (`20261217010000`).
#: All five GIN-indexed record tables suffer the same PostgreSQL RLS barrier:
#: `to_tsvector`, `@@` (`ts_match_vq`), and `->>` (`jsonb_object_field_text`)
#: are `proleakproof = false`, so under `tortoise_record_app` (`NOBYPASSRLS`)
#: the planner refuses to push FTS predicates into the GIN indexes and scans
#: every row of the tenant. Each RPC enforces `SET search_path = pg_catalog,
#: public`, reads tenant strictly from `app.current_org_id` (fail-closed
#: 42501, zero `org_id` parameter), grants EXECUTE only to
#: `tortoise_record_app`, and runs static parameterized SQL matching its GIN
#: index expression byte-for-byte.
RPC_FUNCTION_FOR_LABEL: dict[str, str] = {
    "point": "record_lexical_search_point",
    "object": "record_lexical_search_object",
    "subject": "record_lexical_search_subject",
    "event": "record_lexical_search_event",
    "source": "record_lexical_search_source",
    "document": "record_lexical_search_source",
}

_RPC_LOG = logging.getLogger(LOG_NAME)


def _point_status_rpc_args(
    excluded_statuses: tuple | None,
) -> tuple[list[str] | None, bool, bool]:
    """Translate ``excluded_statuses`` to the Point RPC's static filter args."""
    if excluded_statuses == ():
        return None, False, False
    from .search_engine import _status_vocab_for

    vocabulary, include_outdated = _status_vocab_for("Point")
    statuses = sorted(excluded_statuses or vocabulary)
    return statuses, bool(include_outdated), True


def rpc_text_statement(
    entity_type: str,
    scope: Any,
    query: str,
    limit: int,
    *,
    allowed_space_ids: Any = _UNSET,
    graph_namespace: Any = _UNSET,
    excluded_keys: Sequence[str] | None = None,
    excluded_statuses: tuple | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    excluded_kinds: Sequence[str] | None = None,
    excluded_kind_concept_ids: Sequence[str] | None = None,
    include_hit_props: bool = False,
    include_node_key: bool = False,
    keep_numeric: bool = False,
    expansion_terms: Sequence[str] | None = None,
    allow_expansion: bool = True,
) -> tuple[str, tuple[Any, ...]] | None:
    """The hardened SECURITY DEFINER RPC lexical SELECT as ``(sql, params)`` (#16614).

    Never passes ``org_id`` to the RPC — tenant scope comes strictly from the
    transaction-local ``app.current_org_id`` GUC set by ``scope_connection``.
    When ``include_hit_props`` is True, joins the bounded RPC hit set (at most
    ``limit`` rows) back to ``public.<table>`` by its primary key under the
    caller's RLS policy for defense-in-depth property hydration.
    """
    mapping = LABEL_SERVED.get(entity_type)
    fn_name = RPC_FUNCTION_FOR_LABEL.get(entity_type)
    if mapping is None or fn_name is None or limit <= 0:
        return None
    table = mapping[0]
    # A NULL p_terms keeps the RPC's exact plainto_tsquery but skips both
    # pairwise and OR backfill, so their cancellation cannot erase exact hits.
    terms = None
    if allow_expansion:
        terms, _ = or_query_terms(
            query, keep_numeric=keep_numeric,
            expansion_terms=list(expansion_terms) if expansion_terms else None)
    kinds_arg = list(kinds) if kinds else None
    kcids_arg = list(kind_concept_ids) if kind_concept_ids else None
    ex_keys_arg = list(excluded_keys) if excluded_keys else None
    ex_kinds_arg = list(excluded_kinds) if excluded_kinds else None
    ex_kcids_arg = list(excluded_kind_concept_ids) if excluded_kind_concept_ids else None

    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    _allowed_spaces = (current_allowed_space_ids()
                       if allowed_space_ids is _UNSET else allowed_space_ids)
    allowed_spaces_arg = (
        list(sorted(_allowed_spaces)) if _allowed_spaces is not None else None
    )
    graph_namespace_arg = (current_graph_namespace()
                           if graph_namespace is _UNSET else graph_namespace)
    if entity_type == "point":
        ex_statuses, ex_outdated, ex_terminal = _point_status_rpc_args(excluded_statuses)
        call_sql = (
            "public.record_lexical_search_point("
            "%s::text, %s::text, %s::text[], %s::integer, "
            "%s::text[], %s::boolean, %s::boolean, %s::text[], %s::text[], "
            "%s::text[], %s::text)"
        )
        call_params: tuple[Any, ...] = (
            scope.graph_id, query, terms, int(limit),
            ex_statuses, ex_outdated, ex_terminal, kinds_arg, kcids_arg,
            allowed_spaces_arg, graph_namespace_arg,
        )
    elif entity_type in ("object", "subject"):
        call_sql = (
            f"public.{fn_name}("
            "%s::text, %s::text, %s::text[], %s::integer, "
            "%s::text[], %s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text)"
        )
        call_params = (
            scope.graph_id, query, terms, int(limit),
            ex_keys_arg, kinds_arg, kcids_arg, ex_kinds_arg, ex_kcids_arg,
            allowed_spaces_arg, graph_namespace_arg,
        )
    elif entity_type == "event":
        call_sql = (
            "public.record_lexical_search_event("
            "%s::text, %s::text, %s::text[], %s::integer, "
            "%s::text[], %s::text[], %s::text[], %s::text[], %s::text)"
        )
        call_params = (
            scope.graph_id, query, terms, int(limit),
            ex_keys_arg, kinds_arg, kcids_arg, allowed_spaces_arg,
            graph_namespace_arg,
        )
    else:  # source / document
        call_sql = (
            "public.record_lexical_search_source("
            "%s::text, %s::text, %s::text[], %s::integer, "
            "%s::boolean, %s::text[], %s::text[], %s::text[], %s::text)"
        )
        call_params = (
            scope.graph_id, query, terms, int(limit),
            entity_type == "document", kinds_arg, kcids_arg, allowed_spaces_arg,
            graph_namespace_arg,
        )

    node_key_col = ", r.node_key AS _node_key" if include_node_key else ""
    if include_hit_props:
        detail, detail_params = _hit_detail(entity_type, True)
        sql = (
            f"SELECT r.hit_key AS key, r.score AS score{detail}{node_key_col} "
            f"FROM {call_sql} WITH ORDINALITY AS r(node_key, hit_key, score, ord) "
            f"JOIN public.{table} AS t "
            f"ON t.org_id = %s AND t.graph_id = %s AND t.node_key = r.node_key "
            f"ORDER BY r.ord"
        )
        return sql, (*detail_params, *call_params, scope.org_id, scope.graph_id)

    sql = (
        f"SELECT r.hit_key AS key, r.score AS score{node_key_col} "
        f"FROM {call_sql} WITH ORDINALITY AS r(node_key, hit_key, score, ord) "
        f"ORDER BY r.ord"
    )
    return sql, call_params


def _is_rpc_missing_error(exc: BaseException) -> bool:
    """True ONLY for PostgreSQL UndefinedFunction (42883) on our lexical RPCs.

    Never returns True for 42501 (missing tenant GUC or missing EXECUTE grant)
    or any other failure — those must fail closed.
    """
    cause = exc.__cause__ if isinstance(exc, RecordTextError) else exc
    if cause is None:
        return False
    if getattr(cause, "pgcode", None) != "42883":
        return False
    return "record_lexical_search_" in str(cause)


def _is_pg_search_unavailable_error(exc: BaseException) -> bool:
    """True when pg_search is absent/unsupported — not a tenant refusal.

    The declared fallback is for a missing extension/index/operator/function:

    * ``42883`` / ``42704`` / ``42703`` / ``0A000`` / … (``PG_SEARCH_UNAVAILABLE_CODES``);
    * a message naming pg_search/paradedb/bm25 as missing;
    * ``XX000`` — pgrx maps a Rust panic to ``ERRCODE_INTERNAL_ERROR``. The
      exact case is ``pg_search`` installed WITHOUT the optional BM25 index:
      ``t.node_key @@@ paradedb.parse(...)`` is planned as a per-row filter and
      ParadeDB panics with ``pg_search: could not determine the index to use
      for this query`` (v0.26.x sequentialscan/mod.rs). Only a pg_search-named
      XX000 that reports a missing/undetermined index is classified; any other
      Postgres internal error stays fail-closed.

    ``42501`` (RLS/GUC/privilege) and unrelated SQL errors always fail closed.
    """
    cause = exc.__cause__ if isinstance(exc, RecordTextError) else exc
    if cause is None:
        return False
    code = getattr(cause, "pgcode", None)
    if code == "42501":
        return False
    if code in PG_SEARCH_UNAVAILABLE_CODES:
        return True
    message = str(cause).lower()
    named = any(token in message for token in ("pg_search", "paradedb", "bm25"))
    if not named:
        return False
    if code == "XX000":
        return any(token in message for token in (
            "could not determine the index",
            "could not determine which index",
            "no index to use",
            "no such index",
            "index not found",
            "missing index",
            "could not access the index",
        ))
    return any(token in message for token in (
        "does not exist", "undefined", "not installed", "unavailable",
        "could not access", "no such", "not found",
    ))


def _pg_search_fallback_entry() -> dict:
    """The declared fallback entry written to ``status_trace`` (#2952)."""
    return {
        "leg": "fts",
        "ran": True,
        "degraded": False,
        "reason": PG_SEARCH_UNAVAILABLE_FALLBACK,
        "count": 0,
        "declined": True,
        "provenance": "record_lexical",
        "mechanism": PG_SEARCH_FALLBACK_MECHANISM,
    }


def _direct_where(
    entity_type: str,
    *,
    where: Sequence[str] | None,
    key_params: Sequence[Any],
    excluded_statuses: tuple | None,
    kinds: Sequence[str] | None,
    kind_concept_ids: Sequence[str] | None,
) -> tuple[list[str], tuple[Any, ...]]:
    """Shared tenant-safe predicates for the direct tsvector and BM25 SQL."""
    mapping = LABEL_SERVED[entity_type]
    extra = mapping[4]
    if where is None:
        from .record_vector import _status_predicates

        where = _status_predicates(entity_type, excluded_statuses)
        key_params = ()
    where = list(where)
    if entity_type == "point" and excluded_statuses != ():
        from .record_projection import _terminal_position_sql

        where = [*where, f"NOT ({_terminal_position_sql('t')})"]
    # A full window of other kinds can displace every matching row.
    # Each side of the Source/Document partition contains multiple kinds.
    kind_col = _KIND_COLUMNS.get(entity_type)
    kcid_col = _KIND_CONCEPT_COLUMNS.get(entity_type)
    if (kinds or kind_concept_ids) and (kind_col or kcid_col):
        k_preds: list[str] = []
        k_params: list[Any] = []
        if kinds and kind_col:
            k_preds.append(f"{kind_col} = ANY(%s)")
            k_params.append(list(kinds))
        if kind_concept_ids and kcid_col:
            k_preds.append(f"{kcid_col} = ANY(%s)")
            k_params.append(list(kind_concept_ids))
        if len(k_preds) == 1:
            where = [*where, k_preds[0]]
        elif k_preds:
            where = [*where, f"({' OR '.join(k_preds)})"]
        key_params = (*key_params, *k_params)
    if extra:
        # The label's own fixed predicate (the D10 split). Appended to the
        # caller's list rather than replacing it: a label can need both.
        where = [*where, extra]
    return where, tuple(key_params)


def _order_tail(entity_type: str, key_column: str, recency: tuple[str | None, str | None]) -> list[str]:
    """The score-tie tail shared by the tsvector and BM25 statements."""
    tail = []
    created, updated = recency
    if updated:
        fallback = created or updated
        tail.append(
            f"CASE WHEN coalesce({updated}, '') = '' "
            f"THEN coalesce({fallback}, '') ELSE {updated} END DESC")
    elif created:
        tail.append(f"coalesce({created}, '') DESC")
    tail.append(f"coalesce({key_column}, '') DESC")
    if entity_type in ("source", "document", "event"):
        tail.append("t.node_key")
    return tail


def _hit_detail(entity_type: str, include_hit_props: bool) -> tuple[str, tuple]:
    if not include_hit_props:
        return "", ()
    if entity_type in ("object", "subject"):
        return ", t.created_at", ()
    fields = _HIT_FIELDS.get(entity_type)
    params = ()
    if entity_type == "point":
        from .ep_visibility import current_graph_namespace, current_visibility_frame

        # A grant for one Space cannot authorize every Point in this page.
        # Use the item's actual binding in the same snapshot as the quote.
        frame = current_visibility_frame()
        if frame and not frame.allow_raw_sources and frame.raw_source_allowed_spaces:
            fields = dict(fields)
            fields["_record_quote_allowed"] = (
                "public.record_item_allowed_by_space(t.org_id, coalesce(t.id, t.node_key), "
                "%s::text[], %s::text)")
            namespace = current_graph_namespace()
            # A blank grant must not match a blank binding via SQL ANY.
            grants = filter(frame.raw_allowed, frame.raw_source_allowed_spaces)
            params = (sorted(grants) if namespace else [], namespace)
    return (f", {', '.join(fields.values())}" if fields else ""), params


def bm25_query_text(
    query: str,
    *,
    keep_numeric: bool = False,
    expansion_terms: Sequence[str] | None = None,
) -> str:
    """The ParadeDB ``paradedb.parse`` query text for OUR tokeniser terms.

    Reuses :func:`or_query_terms` (and therefore the shipped identifier aliases,
    phrases and ``_``-preserving :func:`underscore_run_terms` seam) so the BM25
    leg sees the same terms as the tsvector leg. Terms are OR-joined; phrases
    already carry their own quotes and are kept whole.
    """
    terms, _degenerate = or_query_terms(
        query, keep_numeric=keep_numeric,
        expansion_terms=list(expansion_terms) if expansion_terms else None,
    )

    def _quote(term: str) -> str:
        if len(term) >= 2 and term.startswith('"') and term.endswith('"'):
            return term
        escaped = term.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    parts = [_quote(t) for t in terms if t]
    return " OR ".join(parts) if parts else query


def pg_search_statement(
    entity_type: str,
    scope: Any,
    query: str,
    limit: int,
    *,
    allowed_space_ids: Any = _UNSET,
    graph_namespace: Any = _UNSET,
    where: Sequence[str] | None = None,
    key_params: Sequence[Any] = (),
    excluded_statuses: tuple | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    include_hit_props: bool = False,
    include_node_key: bool = False,
    keep_numeric: bool = False,
    expansion_terms: Sequence[str] | None = None,
) -> tuple[str, tuple[Any, ...]] | None:
    """The opt-in ParadeDB ``pg_search`` BM25 SELECT as ``(sql, params)``.

    Tenant scope, status/kind predicates, the D10 source/document split and the
    recency/id tie order are the SAME contracts as :func:`text_statement`. The
    query side carries our tokeniser terms (identifier aliases, phrases and
    ``underscore_run_terms`` composites) through ``paradedb.parse``, and the
    score is ParadeDB's own BM25 ``paradedb.score(t.node_key)``. The optional
    BM25 indexes are in ``supabase/optional/pg_search_bm25_indexes.sql``.
    """
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None or limit <= 0:
        return None
    table, key_column, _text_expr, recency, _extra = mapping
    where, key_params = _direct_where(
        entity_type, where=where, key_params=key_params,
        excluded_statuses=excluded_statuses, kinds=kinds,
        kind_concept_ids=kind_concept_ids,
    )
    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    _allowed_spaces = (current_allowed_space_ids()
                       if allowed_space_ids is _UNSET else allowed_space_ids)
    if _allowed_spaces is not None:
        where = [
            *where,
            "public.record_item_allowed_by_space("
            "%s, coalesce(t.id, t.node_key), %s::text[], %s::text)",
        ]
        key_params = (*key_params, scope.org_id, sorted(_allowed_spaces),
                      current_graph_namespace() if graph_namespace is _UNSET
                      else graph_namespace)
    order_tail = _order_tail(entity_type, key_column, recency)
    detail, detail_params = _hit_detail(entity_type, include_hit_props)
    node_key_col = ", t.node_key AS _node_key" if include_node_key else ""
    bm25_query = bm25_query_text(
        query, keep_numeric=keep_numeric, expansion_terms=expansion_terms,
    )
    sql = (
        f"SELECT {key_column} AS key, "
        f"paradedb.score(t.node_key) AS score{detail}{node_key_col} "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"AND t.node_key @@@ paradedb.parse(%s::text, lenient => true) "
    )
    if where:
        sql += f"AND {' AND '.join(where)} "
    sql += f"ORDER BY score DESC, {', '.join(order_tail)} LIMIT %s"
    return sql, (
        *detail_params, scope.org_id, scope.graph_id, bm25_query,
        *key_params, int(limit),
    )


def text_statement(
    entity_type: str,
    scope: Any,
    query: str,
    limit: int,
    *,
    allowed_space_ids: Any = _UNSET,
    graph_namespace: Any = _UNSET,
    where: Sequence[str] | None = None,
    key_params: Sequence[Any] = (),
    excluded_statuses: tuple | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    include_hit_props: bool = False,
    include_node_key: bool = False,
    keep_numeric: bool = False,
    expansion_terms: Sequence[str] | None = None,
    engine: str | None = None,
) -> tuple[str, tuple[Any, ...]] | None:
    """The lexical SELECT this module runs, as ``(sql, params)`` — ONE definition.

    ⛔ Named and exported for the same reason ``record_vector.knn_statement`` is:
    the STATEMENT's shape is what the GIN index has to match, so a harness that
    re-spells the SELECT to ``EXPLAIN`` it can only ever prove something about its
    own spelling. ``tools/fault_in_13103.py`` plans **this** string.

    ``where``/``key_params`` let a caller pass a predicate it has already built
    (the folded-status arm's terminal-key exclusion). Omitted, the label's default
    terminal-status predicate is built here.

    ⛔ ``keep_numeric``/``expansion_terms`` ARE THE CALLER'S TOKENISER POLICY and
    they are THREADED, never decided here. The graph leg is called with
    ``build_or_query(query, keep_numeric=…, expansion_terms=…)``, so a record
    read using the defaults while the graph leg used the caller's would tokenise
    ONE query two ways — and since `#15597` the record is the leg that ANSWERS,
    i.e. the coarse policy would be the one that ships.
    """
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None:
        return None
    table, key_column, text_expr, recency, _extra = mapping
    if limit <= 0:
        return None
    resolved_engine = lexical_engine() if engine is None else engine
    if resolved_engine not in (ENGINE_TSVECTOR, ENGINE_PG_SEARCH):
        raise ValueError(f"unknown lexical engine: {resolved_engine!r}")
    if resolved_engine == ENGINE_PG_SEARCH:
        return pg_search_statement(
            entity_type, scope, query, limit,
            allowed_space_ids=allowed_space_ids, graph_namespace=graph_namespace,
            where=where, key_params=key_params,
            excluded_statuses=excluded_statuses, kinds=kinds,
            kind_concept_ids=kind_concept_ids,
            include_hit_props=include_hit_props,
            include_node_key=include_node_key,
            keep_numeric=keep_numeric,
            expansion_terms=expansion_terms,
        )
    where, key_params = _direct_where(
        entity_type, where=where, key_params=key_params,
        excluded_statuses=excluded_statuses, kinds=kinds,
        kind_concept_ids=kind_concept_ids,
    )
    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    _allowed_spaces = (current_allowed_space_ids()
                       if allowed_space_ids is _UNSET else allowed_space_ids)
    if _allowed_spaces is not None:
        where = [
            *where,
            "public.record_item_allowed_by_space("
            "%s, coalesce(t.id, t.node_key), %s::text[], %s::text)",
        ]
        key_params = (*key_params, scope.org_id, sorted(_allowed_spaces),
                      current_graph_namespace() if graph_namespace is _UNSET
                      else graph_namespace)
    # ⛔ THE UNION, NOT EITHER HALF ALONE. Two tokenisers are in play and both
    # are RIGHT about different shapes, so the read asks for both:
    #
    #   * ``plainto_tsquery(query)`` — the STORE'S OWN tokenisation. Postgres
    #     classifies ``tools/test_lane.py`` as ONE ``file`` lexeme, so a query
    #     that splits it on ``/`` and ``.`` addresses terms the index never
    #     holds. MEASURED on `#12298`'s 300-name population: our term list alone
    #     loses **all 30 `path` rows (10 pts) at every width**, because every one
    #     of those 30 is a file path. That is the ``#8933`` defect one store
    #     over: a query-side term list that cannot address the stored lexeme.
    #   * our term list (``or_query_terms``) — the ``#12360`` repair, which
    #     keeps ``web_search`` retrievable and adds partial-term tolerance the
    #     store's AND-joined ``plainto`` does not have.
    #
    # ⛔ AND THE RANKING IS TWO-TIERED FOR THE SAME MEASURED REASON.
    # ``ts_rank_cd`` has NO IDF (`#8488`/`#12350`), so the union's score rewards
    # matching MORE terms — and the split halves of a `_` run are common, so an
    # OR-only ranking pushes the exact record down. MEASURED on the same
    # population, `graph->pg_naive` at k=3 on `:Object`: OR-only ranks
    # **−6.33 pts (p = 0.0026, 28 lost / 9 gained)** against the graph leg — the
    # arm `docs/research/2026-12-09-15597-text-move/artifact.json` records.
    # Ranking the exact tier first and the union second — the arm that SHIPS
    # (`graph->pg_product`) — gives **0.9933 @3, +3.00 pts (p = 0.0039, 9 gained
    # / 0 lost)**. (The `graph->pg_native` arm reaches 1.0000 @3, +3.67 pts,
    # p = 0.001, but it is the `plainto_tsquery(raw)` CEILING — no term list, no
    # tiers — so it is a reference, never the shipped number.)
    #
    # ``score = s_exact + s_union × 0.001`` is the order key itself, so the
    # returned score and the page order cannot disagree (a caller that re-sorts by
    # score gets the same order it was handed). ⛔ The factor is 0.001 — ONE
    # THOUSANDTH, not one half; a maintainer reconciling code to a "s_union/2"
    # reading would restore the additive sum that loses the head.
    terms, _degenerate = or_query_terms(
        query, keep_numeric=keep_numeric,
        expansion_terms=list(expansion_terms) if expansion_terms else None)
    tsv = f"to_tsvector('{TS_CONFIG}', {text_expr})"
    exact = f"plainto_tsquery('{TS_CONFIG}', %s)"
    if len(terms) > 1:
        orq = " || ".join(
            [f"plainto_tsquery('{TS_CONFIG}', %s)"] * len(terms))
        match = f"{tsv} @@ ({exact} || ({orq}))"
        # ⛔ THE EXACT TIER IS PACKED ABOVE THE UNION TIER, because a plain sum
        # is NOT lexicographic and `ts_rank_cd` has no IDF: an additive sum lets a
        # document matching MANY common terms (`s0 = 0`, `s1` high) outrank the
        # document holding ALL of them (`s0` high, `s1` low) — which is the
        # measured `graph->pg_naive` loss above, and the failure the packing
        # removes. `s1` is bounded by 1, so `0.001` is below any meaningful
        # `ts_rank_cd` separation and the total still fits a 0..1 threshold
        # (max ~1.001). The SCORE IS THE ORDER KEY, so a caller that re-sorts by
        # score gets the page it was handed.
        score = (f"ts_rank_cd({tsv}, {exact}) "
                 f"+ ts_rank_cd({tsv}, ({orq})) * 0.001")
        score_params: tuple[Any, ...] = (query, *terms)
        match_params: tuple[Any, ...] = (query, *terms)
    else:
        # Degenerate: our term list IS the raw query, so one predicate. This is
        # the pre-#15597 read byte-for-byte.
        match = f"{tsv} @@ {exact}"
        score = f"ts_rank_cd({tsv}, {exact})"
        score_params = (query,)
        match_params = (query,)
    # Tie order MIRRORS `search_engine.recency_tie_clause` — the CASE (not a
    # plain coalesce) so an empty `updated_at` does not suppress a valid
    # `created_at`, and `coalesce(key, '') DESC` on the identity. The graph leg
    # and this one must break a score tie the same way or the two orders diverge
    # at exactly the window boundary (#13103 round 3, requirement 6).
    tail = _order_tail(entity_type, key_column, recency)
    detail, detail_params = _hit_detail(entity_type, include_hit_props)
    node_key_col = ", t.node_key AS _node_key" if include_node_key else ""
    if not include_hit_props:
        sql = (
            f"SELECT {key_column} AS key, {score} AS score{node_key_col} "
            f"FROM public.{table} AS t "
            f"WHERE t.org_id = %s AND t.graph_id = %s "
            f"AND {match} "
        )
        if where:
            sql += f"AND {' AND '.join(where)} "
        sql += f"ORDER BY score DESC, {', '.join(tail)} LIMIT %s"
        # ⛔ THE PARAM ORDER FOLLOWS THE SQL'S OWN CLAUSE ORDER: SELECT's score,
        # then the WHERE's scope, then the WHERE's match, then the caller's
        # predicates, then LIMIT. Binding them in any other order shifts every
        # later value by one — which reads as an empty result, not as an error
        # (measured, this lane).
        return sql, (
            *score_params, scope.org_id, scope.graph_id, *match_params,
            *key_params, int(limit),
        )
    # #16918: rank on a NARROW key/score row inside a MATERIALIZED CTE, then
    # join the wide payload columns only for the surviving top-K IDs. Ranking
    # the wide row inline carried content/quote/props through the ORDER BY
    # (temp spill under the default 4MB work_mem); dropping `MATERIALIZED`
    # lets the planner inline the CTE into the join, underestimate the outer
    # side and pick a nested loop (the Hindsight #7542 regression). The CTE is
    # fenced explicitly for that reason, and the tie tail is the same one the
    # graph leg uses so the page does not move at the LIMIT boundary.
    sql = (
        f"WITH ranked AS MATERIALIZED ("
        f"SELECT {key_column} AS key, {score} AS score, t.node_key AS _node_key "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"AND {match} "
    )
    if where:
        sql += f"AND {' AND '.join(where)} "
    sql += f"ORDER BY score DESC, {', '.join(tail)} LIMIT %s) "
    ranked_nk = ", ranked._node_key" if include_node_key else ""
    sql += (
        f"SELECT ranked.key AS key, ranked.score AS score{detail}{ranked_nk} "
        f"FROM ranked JOIN public.{table} AS t "
        f"ON t.org_id = %s AND t.graph_id = %s "
        f"AND t.node_key = ranked._node_key "
        f"ORDER BY ranked.score DESC, {', '.join(tail)}"
    )
    # Same clause-order rule as the narrow arm; the outer join's scope binds
    # after the CTE's LIMIT, in the order the SQL text places its placeholders.
    return sql, (
        *score_params, scope.org_id, scope.graph_id, *match_params,
        *key_params, int(limit), *detail_params, scope.org_id, scope.graph_id,
    )


def text_search(
    scope: Any,
    entity_type: str,
    query: str,
    limit: int,
    *,
    allowed_space_ids: Any = _UNSET,
    graph_namespace: Any = _UNSET,
    record_dsn: str | None = None,
    excluded_statuses: tuple | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    hit_props: dict[str, dict] | None = None,
    nominate_resident_tiers: bool = False,
    timeout_ms: int | None = None,
    keep_numeric: bool = False,
    expansion_terms: Sequence[str] | None = None,
    status_trace: list[dict] | None = None,
    source_candidates: dict[str, dict] | None = None,
) -> list[tuple[str, float]]:
    """Lexical candidates from the record, best-first, in the graph leg's shape.

    ``[(id, score), …]`` — the SAME tuple the graph's ``db.idx.fulltext`` leg
    yields, so the caller's ordering pass consumes this leg's answer exactly as
    it consumes the graph's and the ranking cannot drift between them by
    construction (the property ``record_vector`` protects for the dense leg with
    the same discipline). Since `#15597` only ONE of the two answers a read, and
    each is shaped the same, the caller never sees which store it came from.

    ⛔ An empty list is a REAL answer ("the record matched nothing"), and the
    caller distinguishes it from "could not ask" by the exception, never by the
    rows. That is ``#5090`` Q2 at this seam: a leg that could not look and a leg
    that found nothing are opposite findings and must not share a shape.
    """
    started_at = time.monotonic()
    deadline = record_read_deadline.get()
    if timeout_ms is not None:
        local_deadline = started_at + timeout_ms / 1000.0
        deadline = min(deadline, local_deadline) if deadline is not None else local_deadline
    if not query or not query.strip() or limit <= 0:
        return []
    if LABEL_SERVED.get(entity_type) is None:
        raise RecordTextDeclined(
            f"the record serves no lexical set read for `{entity_type}`: "
            f"{LABEL_NOT_SERVED.get(entity_type, 'no record text column')}")
    key_column = LABEL_SERVED[entity_type][1]
    if scope is None:
        raise RecordTextDeclined(
            "no tenant could be resolved, so the record read would return ZERO "
            "rows under RLS with no error — declining instead")

    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    if allowed_space_ids is _UNSET:
        allowed_space_ids = current_allowed_space_ids()
    if graph_namespace is _UNSET:
        graph_namespace = current_graph_namespace()

    from . import record_vector as _rv
    from .record_projection import scope_connection
    from .record_serve import (
        RECORD_STATEMENT_TIMEOUT_MS,
        open_record,
    )

    status_source = _rv._STATUS_COLUMN.get(entity_type)
    # The SDK defers URL selection until it has the resident kinds. This
    # requires the same physical columns as ordinary hit hydration.
    collect_sources = source_candidates is not None and entity_type in ("source", "document")
    if collect_sources and hit_props is None:
        hit_props = {}
    # Event also folds lifecycle status, but uses its own projection and
    # recency keys. Only Object and Subject need named-row hydration.
    named = entity_type in ("object", "subject")
    want_nominate = bool(
        nominate_resident_tiers and (kinds or kind_concept_ids)
        and hit_props is not None and entity_type in _KIND_COLUMNS
        and (named or entity_type == "source")
    )
    folded_props: dict[str, dict] = {}
    folded = (status_source is not None
              and status_source[0] == _rv._FOLDED_STATUS)
    props_status = (status_source is not None
                    and status_source[0] == _rv._PROPS_STATUS)

    try:
        snapshot = {"consistent_read": True} if (folded or props_status) else {}
        if timeout_ms is None:
            conn = open_record(record_dsn, **snapshot)
        else:
            # ⛔ THE DOOR TIGHTENS, NEVER LOOSENS (#11691): a caller's budget is
            # min'd against the door's ceiling inside `open_record`. A non-positive
            # budget is clamped to 1 ms by the door — Postgres reads 0 as NO
            # TIMEOUT, so passing 0 through would grant the unbounded read the
            # constant exists to prevent.
            conn = open_record(
                record_dsn, **snapshot,
                statement_timeout_ms=max(
                    1, min(int(timeout_ms), RECORD_STATEMENT_TIMEOUT_MS)))
    except Exception as e:  # noqa: BLE001, RUF100 — "the record did not answer"
        raise RecordTextError(
            f"the record could not be opened ({type(e).__name__}) — the lexical "
            "fault-in leg did not answer") from e

    # Only Sources share an SQL statement. Objects and Subjects need two
    # independent post-filter loops to fold the status of each candidate.
    prior_tiers: list[str] = []
    if want_nominate and entity_type == "source" and kinds:
        from .source_credibility import TIER_PRIORS

        others = TIER_PRIORS.keys() - set(kinds)
        if len(others) < len(TIER_PRIORS):
            prior_tiers = sorted(others)

    def _source_windows(row) -> tuple[str, ...]:
        fields = _hit_properties("source", row[2:])
        if fields["sourceKind"] not in prior_tiers:
            return ("wanted",)
        if fields["kindConceptId"] in (kind_concept_ids or ()):
            return ("wanted", "prior")
        return ("prior",)

    def _combine_source_tiers(
        primary: tuple[str, tuple[Any, ...]],
        secondary: tuple[str, tuple[Any, ...]] | None,
    ) -> tuple[str, tuple[Any, ...]]:
        if secondary is None:
            return primary
        sql, params = primary
        # #16918 / Hindsight #7542: fence the candidate window MATERIALIZED.
        # It is read twice (SELECT + EXISTS), and inlining
        # it lets the planner flatten the combined ranking into a nested loop.
        return (
            f"WITH wanted AS MATERIALIZED ({sql}) SELECT * FROM ("
            f"SELECT * FROM wanted UNION ALL SELECT * FROM ({secondary[0]}) AS prior "
            "WHERE EXISTS (SELECT 1 FROM wanted)) AS hits "
            "ORDER BY score DESC, coalesce(nullif(updated_at, ''), created_at, '') DESC, "
            "key DESC, node_key",
            (*params, *secondary[1]),
        )

    def _build_rpc_stmt(
        terminal_keys: list[str] | None,
        *,
        batch_limit: int = limit,
        include_node_key: bool = False,
        only_secondary: bool = False,
        allow_expansion: bool,
    ) -> tuple[str, tuple[Any, ...]] | None:
        if only_secondary:
            return rpc_text_statement(
                entity_type, scope, query, batch_limit,
                allowed_space_ids=allowed_space_ids,
                graph_namespace=graph_namespace,
                excluded_keys=terminal_keys,
                excluded_kinds=kinds,
                excluded_kind_concept_ids=kind_concept_ids,
                include_hit_props=True,
                include_node_key=include_node_key,
                keep_numeric=keep_numeric,
                expansion_terms=expansion_terms,
                allow_expansion=allow_expansion,
            )
        stmt = rpc_text_statement(
            entity_type, scope, query, batch_limit,
            allowed_space_ids=allowed_space_ids,
            graph_namespace=graph_namespace,
            excluded_keys=terminal_keys,
            excluded_statuses=excluded_statuses,
            kinds=kinds,
            kind_concept_ids=kind_concept_ids,
            include_hit_props=hit_props is not None,
            include_node_key=include_node_key,
            keep_numeric=keep_numeric,
            expansion_terms=expansion_terms,
            allow_expansion=allow_expansion,
        )
        if stmt is None:
            return None
        if prior_tiers:
            secondary = rpc_text_statement(
                entity_type, scope, query, batch_limit,
                allowed_space_ids=allowed_space_ids,
                graph_namespace=graph_namespace,
                kinds=prior_tiers,
                excluded_statuses=excluded_statuses,
                include_hit_props=True,
                include_node_key=include_node_key,
                keep_numeric=keep_numeric,
                expansion_terms=expansion_terms,
                allow_expansion=allow_expansion,
            )
            stmt = _combine_source_tiers(stmt, secondary)
        return stmt

    def _build_direct_stmt(
        cur_where: list[str] | None,
        cur_key_params: Sequence[Any],
        engine: str = ENGINE_TSVECTOR,
        *,
        batch_limit: int = limit,
        include_node_key: bool = False,
        only_secondary: bool = False,
    ) -> tuple[str, tuple[Any, ...]] | None:
        if only_secondary:
            column = _KIND_COLUMNS[entity_type]
            kcid_col = _KIND_CONCEPT_COLUMNS.get(entity_type)
            neg_preds: list[str] = []
            neg_params: list[Any] = []
            if kinds:
                neg_preds.append(f"{column} <> ALL(%s)")
                neg_params.append(list(kinds))
            if kind_concept_ids and kcid_col:
                neg_preds.append(f"({kcid_col} IS NULL OR {kcid_col} <> ALL(%s))")
                neg_params.append(list(kind_concept_ids))
            if not neg_preds:
                return None
            return text_statement(
                entity_type, scope, query, batch_limit,
                allowed_space_ids=allowed_space_ids,
                graph_namespace=graph_namespace,
                where=[*(cur_where or []), *neg_preds],
                key_params=(*cur_key_params, *neg_params),
                include_hit_props=True,
                include_node_key=include_node_key,
                keep_numeric=keep_numeric,
                expansion_terms=expansion_terms,
                engine=engine,
            )
        stmt = text_statement(
            entity_type, scope, query, batch_limit,
            allowed_space_ids=allowed_space_ids,
            graph_namespace=graph_namespace,
            where=cur_where, key_params=cur_key_params,
            excluded_statuses=excluded_statuses,
            kinds=kinds,
            kind_concept_ids=kind_concept_ids,
            include_hit_props=hit_props is not None,
            include_node_key=include_node_key,
            keep_numeric=keep_numeric,
            expansion_terms=expansion_terms,
            engine=engine,
        )
        if stmt is None:
            return None
        if prior_tiers:
            secondary = text_statement(
                entity_type, scope, query, batch_limit, kinds=prior_tiers,
                allowed_space_ids=allowed_space_ids,
                graph_namespace=graph_namespace,
                excluded_statuses=excluded_statuses, include_hit_props=True,
                include_node_key=include_node_key,
                keep_numeric=keep_numeric, expansion_terms=expansion_terms,
                engine=engine)
            stmt = _combine_source_tiers(stmt, secondary)
        return stmt

    engine = lexical_engine()
    use_direct_tsvector = False
    use_pg_search = engine == ENGINE_PG_SEARCH
    failed_backfill: RecordTextError | RecordTextDeclined | None = None

    def _rollback_optional_read() -> None:
        # No further SQL on this connection. Don't park a broken handle
        # or let a failed rollback erase already verified rows.
        try:
            conn.rollback()
        except Exception:
            from .record_writer import discard_connection

            with contextlib.suppress(Exception):
                discard_connection(conn)

    def _reopen_after(cause: BaseException) -> None:
        """Rollback/reopen through the ONE door after a fallback error.

        The transaction-local statement_timeout and (when folded) the
        REPEATABLE READ snapshot belong to the old transaction, so the fallback
        must re-enter through `open_record`.
        """
        nonlocal conn, cur
        if hasattr(conn, "rollback"):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()
        if timeout_ms is None:
            conn = open_record(record_dsn, **snapshot)
        else:
            conn = open_record(
                record_dsn, **snapshot,
                statement_timeout_ms=max(
                    1, min(int(timeout_ms), RECORD_STATEMENT_TIMEOUT_MS)))
        cur = scope_connection(conn, scope.org_id)
        if folded:
            folded_props.clear()

    def _run_batch(
        *,
        batch_limit: int,
        excluded_keys: list[str] | None,
        include_node_key: bool = False,
        only_secondary: bool = False,
        protect_hits: bool = False,
        share_ms: int | None = None,
        accept: Callable[[list, bool], bool] | None = None,
        stream_exact: set[str] | None = None,
        backfill_deadline: float | None = deadline,
    ) -> tuple[list, bool]:
        """Run one lexical search batch; returns ``(rows, has_node_key)``."""
        nonlocal use_direct_tsvector, use_pg_search, failed_backfill
        cur_where = [f"{key_column} <> ALL(%s)"] if excluded_keys else None
        cur_key_params: Sequence[Any] = (excluded_keys,) if excluded_keys else ()

        def _read(sql: str, params: tuple, *, backfill: bool = False) -> list:
            if (protect_hits or backfill) and backfill_deadline is not None:
                # Measure after any savepoint round trip.
                budget = _optional_ms(backfill_deadline, share_ms)
                bound = min(budget, RECORD_STATEMENT_TIMEOUT_MS)
                sql = f"SET LOCAL statement_timeout = {bound}; " + sql
            return _search_rows(cur, sql, params)

        if use_pg_search:
            try:
                pg_stmt = _build_direct_stmt(
                    cur_where, cur_key_params,
                    engine=ENGINE_PG_SEARCH, batch_limit=batch_limit,
                    include_node_key=include_node_key,
                    only_secondary=only_secondary,
                )
                if pg_stmt is None:
                    return [], False
                return _read(*pg_stmt), include_node_key
            except RecordTextError as pg_err:
                # Reopening would replace the snapshot and clear already
                # verified properties. Stop the optional read instead.
                if protect_hits or not _is_pg_search_unavailable_error(pg_err):
                    raise
                # #14000 / #2952: pg_search unavailable (extension/index/
                # operator/function missing) falls back to tsvector and DECLARES
                # it on the leg trace — never silently pretends BM25 ran.
                _RPC_LOG.warning(
                    "record_lexical pg_search unavailable for %s (%s); falling "
                    "back to tsvector",
                    entity_type, type(pg_err.__cause__ or pg_err).__name__,
                )
                if status_trace is not None:
                    status_trace.append(_pg_search_fallback_entry())
                use_pg_search = False
                _reopen_after(pg_err)
        if not use_direct_tsvector:
            def _rpc(*, allow_expansion: bool, backfill: bool = False) -> list:
                stmt = _build_rpc_stmt(
                    excluded_keys, batch_limit=batch_limit,
                    include_node_key=include_node_key,
                    only_secondary=only_secondary,
                    allow_expansion=allow_expansion,
                )
                if stmt is None:
                    return []
                return _read(*stmt, backfill=backfill)

            exact_rows = []
            try:
                terms, _ = or_query_terms(
                    query, keep_numeric=keep_numeric,
                    expansion_terms=list(expansion_terms) if expansion_terms else None)
                if len(terms) > 1:
                    exact_rows = _rpc(allow_expansion=False)
                    if stream_exact is not None:
                        stream_exact.update(
                            str(
                                row[-1]
                                if include_node_key and len(row) > _base_row_cols
                                else row[0]
                            )
                            for row in exact_rows
                        )
                # The two Source windows rank independently. A Source can
                # match wanted by concept AND prior by tier. Its two copies
                # occupy one slot in each window but yield just one hit.
                slots = {"wanted": batch_limit}
                if prior_tiers:
                    slots["prior"] = batch_limit
                seen = set()

                def _take_unique(rows):
                    for row in rows:
                        # SQL LIMIT counts nodes. Legacy Event ids and Source
                        # URLs may repeat, so collapse only the same node seen
                        # again in another window or in the expansion.
                        identity = row[0]
                        if include_node_key and len(row) > _base_row_cols:
                            identity = row[-1]
                        elif entity_type in ("source", "document") and hit_props is not None:
                            identity = row[2]
                        if identity in seen:
                            continue
                        windows = _source_windows(row) if prior_tiers else ("wanted",)
                        if not any(slots[w] for w in windows):
                            continue
                        for w in windows:
                            slots[w] = max(0, slots[w] - 1)
                        seen.add(identity)
                        yield row

                # A later candidate page can have zero new exact matches
                # while earlier, already verified exact hits still survive.
                if not exact_rows and not stream_exact:
                    rows = _rpc(allow_expansion=True)
                    return (list(_take_unique(rows)) if prior_tiers else rows), include_node_key

                exact_rows = list(_take_unique(exact_rows))
                if not any(slots.values()):
                    return exact_rows, include_node_key
                # Verify exact matches while the full lifecycle budget is
                # still available. Never let optional expansion delay a fold.
                if exact_rows and accept is not None and accept(exact_rows, include_node_key):
                    return exact_rows, include_node_key
                try:
                    if backfill_deadline is not None:
                        _optional_ms(backfill_deadline, share_ms)
                except RecordTextDeclined as skipped:
                    if failed_backfill is None:
                        failed_backfill = skipped
                    return exact_rows, include_node_key

                # Preserve the snapshot only if there can be further SQL.
                # Including terminal Events needs no postfilter or refill.
                if accept is not None:
                    cur.execute("SAVEPOINT lexical_backfill")
                try:
                    backfill = _rpc(allow_expansion=True, backfill=True)
                except (RecordTextError, RecordTextDeclined) as bf_err:
                    _RPC_LOG.warning(
                        "record lexical backfill failed for %s (%s), keeping exact hits: %s",
                        entity_type, type(bf_err.__cause__ or bf_err).__name__, bf_err)
                    if _is_rpc_missing_error(bf_err):
                        use_direct_tsvector = True
                    failed_backfill = bf_err
                    if accept is None:
                        _rollback_optional_read()
                    return exact_rows, include_node_key
                else:
                    extra = list(_take_unique(backfill))
                    if extra and accept is not None:
                        # The optional statement timeout still applies to
                        # lifecycle queries until we restore the savepoint.
                        accept(extra, include_node_key)
                    exact_rows.extend(extra)
                    return exact_rows, include_node_key
                finally:
                    if accept is not None:
                        # This subtransaction is read-only. Restore the original
                        # timeout on success and clear 25P02 on cancellation.
                        # Losing the snapshot invalidates this batch. Let the
                        # caller retain only rows it has already verified.
                        cur.execute("ROLLBACK TO SAVEPOINT lexical_backfill; "
                                    "RELEASE SAVEPOINT lexical_backfill")

            except RecordTextError as rpc_err:
                if protect_hits or not _is_rpc_missing_error(rpc_err):
                    raise
                # Invariant 5 (#16614): graceful migration-skew fallback ONLY on
                # UndefinedFunction (42883) for our lexical RPCs (older DB before
                # `20261217010000_record_lexical_rls_search_rpc.sql` is applied).
                # Never falls back on 42501 (missing GUC / privilege refusal).
                _RPC_LOG.warning(
                    "record_lexical RPC unavailable for %s (migration "
                    "20261217010000_record_lexical_rls_search_rpc.sql not applied); "
                    "falling back to direct RLS table query",
                    entity_type,
                )
                use_direct_tsvector = True
                _reopen_after(rpc_err)
        direct_stmt = _build_direct_stmt(
            cur_where, cur_key_params,
            engine=ENGINE_TSVECTOR, batch_limit=batch_limit,
            include_node_key=include_node_key,
            only_secondary=only_secondary,
        )
        if direct_stmt is None:
            return [], False
        return _read(*direct_stmt), include_node_key

    # Base column count per row BEFORE any trailing `_node_key` column:
    # `(key, score)` + optional hit_props columns.
    if hit_props is not None:
        if entity_type in ("object", "subject"):
            _base_row_cols = 3
        elif entity_type in _HIT_FIELDS:
            _base_row_cols = 2 + len(_HIT_FIELDS[entity_type])
        else:
            _base_row_cols = 2
    else:
        _base_row_cols = 2

    def _run_candidate_postfilter() -> list:
        """Candidate-scoped post-filtering for `folded` (`object`/`subject`) and
        `props_status` (`event`) labels (#13629 parity).

        Runs the indexed GIN lexical search FIRST over a bounded candidate window
        and folds/checks terminal status ONLY for those returned candidates via
        primary-key lookups (`t.node_key = ANY(%s)`), avoiding whole-table
        prefetches that always overflow on large tenants (live-v4: 43k+ objects,
        498 ms full-table `public.event` scan).
        """
        nonlocal failed_backfill
        needs_status_check = excluded_statuses != ()
        needs_folded_props = folded and named and hit_props is not None
        if not needs_status_check and not needs_folded_props:
            batch, has_node_key = _run_batch(
                batch_limit=limit, excluded_keys=None, include_node_key=props_status)
            if has_node_key:
                return [row[:-1] if len(row) > _base_row_cols else row for row in batch]
            return batch

        target_limit = int(limit)
        want_node_key = props_status and needs_status_check
        # One budget across every round and both nominate streams, so the
        # multi-round arm cannot spend the graph branch's reserve (#11691).
        # Connection setup and the graph fallback have already claimed
        # part of the caller's budget when the first page starts.
        fold_ms = (max(1, int((deadline - time.monotonic()) * 1000))
                   if deadline is not None else None)
        primary_rows: list = []
        secondary_rows: list = []
        fold_seconds = 0.0

        class _LexicalArmBudget(_rv._FoldedArmBudget):
            def guard(self) -> None:
                super().guard()
                # A lifecycle read also re-scopes the tenant and manages a
                # nested savepoint. Reserve the longest observed fold for
                # that work, rechecking after each candidate lookup.
                if ((primary_rows or secondary_rows) and backfill_deadline is not None
                        and time.monotonic() + fold_seconds >= backfill_deadline):
                    raise _rv.RecordVectorDeclined("insufficient time for another lifecycle check")

        arm = _LexicalArmBudget(fold_ms)
        backfill_deadline = deadline
        if deadline is not None and fold_ms is not None and arm.share_ms is not None:
            # arm.guard() requires a statement share and the graph reserve
            # before it will even start the mandatory lifecycle check.
            fold_deadline = arm.started_at + (fold_ms - 2 * arm.share_ms) / 1000
            backfill_deadline = min(deadline, fold_deadline)

        def _guard() -> None:
            try:
                arm.guard()
            except _rv.RecordVectorDeclined as decl:
                raise RecordTextDeclined(str(decl)) from decl

        def _collect_stream(survivors: list, *, only_secondary: bool = False) -> None:
            if not needs_status_check and target_limit > _rv._FOLDED_TERMINAL_KEY_BUDGET:
                raise RecordTextDeclined(
                    f"the `{entity_type}` candidate fold limit ({target_limit}) "
                    f"exceeds its {_rv._FOLDED_TERMINAL_KEY_BUDGET}-key bind budget")

            stream_exact: set[str] = set()
            excluded: dict[str, None] = {}
            seen_nodes: set[str] = set()
            round_idx = 0

            def _accept(batch: list, has_node_key: bool) -> bool:
                """Fold each new key once and report whether this stream is full."""
                nonlocal fold_seconds
                new_keys: list[str] = []
                new_node_keys: list[str] = []
                cleaned_batch: list[tuple[str, str, Any]] = []
                for raw_row in batch:
                    try:
                        raw_key = raw_row[0]
                    except (TypeError, IndexError):
                        continue
                    if raw_key is None:
                        continue
                    skey = str(raw_key)
                    if has_node_key and len(raw_row) > _base_row_cols:
                        nkey = str(raw_row[-1]) if raw_row[-1] is not None else skey
                        row_clean = raw_row[:-1]
                    else:
                        nkey = skey
                        row_clean = raw_row
                    if nkey in seen_nodes or skey in excluded:
                        continue
                    seen_nodes.add(nkey)
                    if folded:
                        excluded[skey] = None
                    new_keys.append(skey)
                    new_node_keys.append(nkey)
                    cleaned_batch.append((skey, nkey, row_clean))

                if new_keys:
                    fold_start = time.monotonic()
                    fold_conn, fold_cur = conn, cur
                    if ((primary_rows or secondary_rows) and backfill_deadline is not None
                            and arm.share_ms is not None):
                        fold_share = min(arm.share_ms, RECORD_STATEMENT_TIMEOUT_MS)
                        fold_conn = _OptionalRead(conn, backfill_deadline, fold_share)
                        fold_cur = _OptionalRead(cur, backfill_deadline, fold_share)
                    if folded:
                        try:
                            terminal = _rv._folded_candidate_terminal_keys(
                                fold_conn, fold_cur, scope, entity_type, new_keys,
                                excluded_statuses,
                                arm=arm,
                                folded_props=folded_props if needs_folded_props else None,
                            )
                        except _rv.RecordVectorDeclined as decl:
                            raise RecordTextDeclined(str(decl)) from decl
                        if terminal is None:
                            raise RecordTextDeclined(
                                f"the `{entity_type}` fold prefetch is over its "
                                "event budget")
                    else:
                        _guard()
                        terminal = _rv._props_candidate_terminal_keys(
                            fold_cur, scope, entity_type, new_node_keys, excluded_statuses)

                    fold_seconds = max(fold_seconds, time.monotonic() - fold_start)
                    stream_exact.difference_update(terminal)
                    for skey, nkey, row_clean in cleaned_batch:
                        # The SDK checks resident precedence and discloses
                        # unreadable cold nominations. An ID without a fold
                        # is not evidence of a verified terminal status.
                        unresolved = nominate_resident_tiers and needs_folded_props and skey not in folded_props
                        if nkey in terminal and not unresolved:
                            continue
                        if has_node_key:
                            # RPC exclusions apply to every sibling. Only a live
                            # result can claim the public ID, including on refill.
                            if skey in excluded:
                                continue
                            excluded[skey] = None
                        survivors.append(row_clean)
                        if len(survivors) >= target_limit:
                            break

                return len(survivors) >= target_limit

            while len(survivors) < target_limit:
                remaining = target_limit - len(survivors)
                if not needs_status_check:
                    window = target_limit
                else:
                    mult = _rv._FOLDED_CANDIDATE_OVERFETCH * (2 ** round_idx)
                    window = min(
                        max(
                            remaining,
                            min(
                                max(remaining * mult, _rv._FOLDED_CANDIDATE_MIN_WINDOW),
                                _rv._FOLDED_CANDIDATE_MAX_WINDOW,
                            ),
                        ),
                        _rv._FOLDED_TERMINAL_KEY_BUDGET,
                    )
                if want_node_key and round_idx:
                    # Terminal nodes remain in the SQL window on the next page.
                    window = min(
                        window + len(seen_nodes) - len(excluded), _rv._FOLDED_TERMINAL_KEY_BUDGET
                    )
                # A full page of terminal Events cannot be excluded by ID.
                # At the bind limit a retry would repeat the same page.
                if len(seen_nodes) > _rv._FOLDED_TERMINAL_KEY_BUDGET or (
                    want_node_key
                    and not excluded
                    and len(seen_nodes) == _rv._FOLDED_TERMINAL_KEY_BUDGET
                ):
                    raise RecordTextDeclined(
                        f"the `{entity_type}` candidate post-filter exceeded its "
                        f"{_rv._FOLDED_TERMINAL_KEY_BUDGET}-key bind budget")

                _guard()
                seen_before = len(seen_nodes)
                batch, has_node_key = _run_batch(
                    batch_limit=window,
                    excluded_keys=list(excluded) or None,
                    include_node_key=want_node_key,
                    only_secondary=only_secondary,
                    protect_hits=bool(primary_rows or secondary_rows),
                    share_ms=arm.share_ms, accept=_accept,
                    stream_exact=stream_exact, backfill_deadline=backfill_deadline,
                )
                if not batch or len(survivors) >= target_limit:
                    break

                _accept(batch, has_node_key)

                if not needs_status_check:
                    break
                if len(survivors) >= target_limit:
                    break
                if len(batch) < window:
                    break
                if len(seen_nodes) == seen_before:
                    break
                round_idx += 1

        # Only append survivors after their lifecycle checks. A later
        # failure ends both streams without discarding any verified page.
        phase = "primary refill"
        try:
            _collect_stream(primary_rows)
            if want_nominate:
                phase = "secondary nomination"
                _collect_stream(secondary_rows, only_secondary=True)
        except Exception as exc:
            if not primary_rows and not secondary_rows:
                raise
            if isinstance(exc, (RecordTextError, RecordTextDeclined)):
                failed_backfill = exc
            elif isinstance(exc, OSError) or hasattr(exc, "pgcode"):
                # Savepoints and lifecycle lookups use the cursor directly.
                # A disconnected driver can have a null SQLSTATE.
                failed_backfill = _statement_error(exc)
            else:
                raise
            _RPC_LOG.warning(
                "record lexical %s failed for %s (%s), keeping verified hits: %s",
                phase, entity_type, type(exc.__cause__ or exc).__name__, failed_backfill)
            _rollback_optional_read()
        if not want_nominate:
            return primary_rows
        merged: list = []
        merged_keys: set[str] = set()
        for r in (*primary_rows, *secondary_rows):
            rk = str(r[0]) if r and r[0] is not None else ""
            if not rk or rk in merged_keys:
                continue
            merged_keys.add(rk)
            merged.append(r)
        # Preserve the shared ordering for named entities:
        # `ORDER BY score DESC, coalesce(created_at, '') DESC, key DESC`.
        merged.sort(
            key=lambda r: (
                float(r[1] or 0.0),
                str(r[2] or "") if len(r) > 2 else "",
                str(r[0] or ""),
            ),
            reverse=True,
        )
        return merged

    try:
        cur = scope_connection(conn, scope.org_id)
        if folded or props_status:
            rows = _run_candidate_postfilter()
            if not rows and failed_backfill is not None:
                # Terminal exact hits could not answer the search. A failed
                # expansion cannot establish that the visible page is empty.
                raise failed_backfill
        else:
            rows, _ = _run_batch(
                batch_limit=limit, excluded_keys=None,
                include_node_key=hit_props is None and entity_type in ("source", "document"))
    finally:
        # a failed close is not a read failure
        with contextlib.suppress(Exception):
            conn.close()
    out: list[tuple[str, float]] = []
    seen_sources: set[str] = set()
    for row in rows:
        try:
            key, score = row[0], row[1]
        except (TypeError, IndexError):
            continue
        if key is None:
            continue
        hit = (str(key), float(score or 0.0))
        if collect_sources or prior_tiers:
            # The URL is the public key. Its physical nodes can have different
            # current kinds, so keep each node's score and properties together.
            props = _hit_properties(entity_type, row[2:])
            # Direct SQL uses UNION ALL for both nomination windows.
            # A concept match can also be a prior-tier match. Keep only
            # its first vote, without merging distinct owners of one URL.
            if props["id"] in seen_sources:
                continue
            seen_sources.add(props["id"])
            if collect_sources:
                source_candidates[props["id"]] = dict(props, url=hit[0])
                hit = (props["id"], hit[1])
            else:
                hit_props.setdefault(hit[0], props)
        elif hit_props is not None and key in folded_props:
            hit_props.setdefault(str(key), folded_props[key])
        elif hit_props is not None and entity_type in _HIT_FIELDS:
            # The first occurrence is the highest ranked for this search key.
            hit_props.setdefault(str(key), _hit_properties(entity_type, row[2:]))
        out.append(hit)
    if out and failed_backfill is not None and status_trace is not None:
        status_trace.append({
            "leg": "fts", "ran": True, "degraded": True,
            "reason": "record_text_expansion_incomplete", "count": len(out),
            "provenance": "record_lexical", "error_type": type(failed_backfill).__name__,
        })
    return out


TextSearcher = Callable[..., list[tuple[str, float]]]


def searcher(
    record_dsn: str | None = None,
    carried: tuple[str, str] | None = None,
    timeout_ms: int | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    hit_props: dict[str, dict] | None = None,
    nominate_resident_tiers: bool = False,
    status_trace: list[dict] | None = None,
    source_candidates: dict[str, dict] | None = None,
) -> TextSearcher | None:
    """A lexical searcher bound to this request's tenant, or ``None`` when unarmed.

    The returned callable keeps the dense leg's FOUR-argument shape —
    ``search(entity_type, query, limit, excluded_statuses)`` — plus the caller's
    tokeniser policy as KEYWORD-ONLY arguments, because both candidate generators
    are consumed by one ordering pass and a positional extra is how the two would
    start disagreeing about the population. ``keep_numeric``/``expansion_terms``
    are policy, not population: the graph leg already receives them from the same
    caller (``build_or_query``), and until `#15597` this leg answered only as a
    tail, so its coarser default tokenisation never shipped. It answers first now,
    so the policy is threaded rather than re-decided (the #15597 review P2).

    ⛔ RESOLVE THIS ON THE REQUEST'S THREAD. ``record_tenant_effective`` reads a
    ContextVar, and a ``ThreadPoolExecutor`` worker does not inherit ContextVars —
    so a caller that constructs this inside the worker finds no tenant on EVERY
    request and silently keeps the leg off, with nothing reporting it
    (the ``#11642`` round-2 P1, one module over).
    """
    if not armed(record_dsn):
        return None
    scope = _resolve_scope(carried)
    if scope is None:
        return None
    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    allowed_space_ids = current_allowed_space_ids()
    graph_namespace = current_graph_namespace()
    trace_sink: list[dict] = status_trace if status_trace is not None else []

    from .ep_visibility import _bind_record_space_scope

    @_bind_record_space_scope
    def _search(
        entity_type: str, query: str, limit: int,
        excluded_statuses: tuple | None = None,
        *,
        keep_numeric: bool = False,
        expansion_terms: Sequence[str] | None = None,
    ) -> list[tuple[str, float]]:
        return text_search(
            scope, entity_type, query, limit,
            allowed_space_ids=allowed_space_ids,
            graph_namespace=graph_namespace,
            record_dsn=record_dsn,
            excluded_statuses=excluded_statuses,
            kinds=kinds,
            kind_concept_ids=kind_concept_ids,
            # Only the SDK rechecks each candidate's resident or cold kind.
            nominate_resident_tiers=nominate_resident_tiers,
            hit_props=hit_props,
            source_candidates=source_candidates,
            timeout_ms=timeout_ms,
            keep_numeric=keep_numeric,
            expansion_terms=expansion_terms,
            status_trace=trace_sink,
        )

    # #14000: search_engine.run_fts_query drains entries appended here into the
    # caller's leg_trace, so a pg_search fallback is declared even when the
    # searcher was built without an explicit sink.
    _search.status_trace = trace_sink  # type: ignore[attr-defined]
    _search._trace_consumed = 0  # type: ignore[attr-defined]
    return _search
