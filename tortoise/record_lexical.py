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
* ⛔ **NOT a migration of the text index.** §6.2's decision (the text index stays
  in the graph) is UNCHANGED and this module does not touch it: the graph's
  ``db.idx.fulltext`` leg is still the PRIMARY lexical leg, still runs and still
  ranks, and its top row still leads (equal rank keeps the resident row first).
  This read is ADDITIVE on a SHORT answer; on a SATURATED one it is rank-fused
  into that answer and can displace up to ``FAULT_IN_TAIL_MAX_ROWS`` of the
  graph's lowest-ranked rows — the price ``SEARCH-ARCHITECTURE.md`` records as
  given up deliberately, so "additive" describes the code BEFORE ``#15546`` and
  is not a property of this one. Whether it is asked at all is the RESIDENCY
  ROUTER's decision (:func:`set_read_route`, `#15546`) — never a property of how
  many rows the graph happened to return. Moving the index is `#13082` phase 2's
  reopen, argued on `#4051` — not a lane's call, and not this change.
* ⛔ **NOT a second ranking authority.** The rows come back in the SHAPE the graph
  FTS leg yields — ``[(id, score), …]``, best first — so whichever consumer
  orders them does it in ONE pass: ``run_fts_query`` itself fuses the two lists
  on a saturated answer (``search_engine``, beside ``rrf_fusion``), and on the
  short arm the caller's own pass sees them. This module embeds no fusion
  formula.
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
in-graph leg). Since this leg is a TAIL that fills what the graph could not
answer, being ahead at depth is the relevant half — and the GIN index lives in
Postgres, so it costs the graph nothing.

WHICH LABELS ANSWER, AND WHICH DECLINE BY NAME
==============================================
``LABEL_SERVED`` is the registry. The three labels whose record row carries the
searchable text and whose canonical key is addressable answer: ``point``
(``content`` ∪ ``search_keys``), ``object`` and ``subject`` (``name`` ∪ aliases).

⛔ ``source`` / ``document`` DECLINE, and this is a decision rather than an
omission: the graph's ``:Source`` population holds BOTH a document node
(``documentKind`` non-NULL) and a corpus/provenance Source (``documentKind``
NULL) behind ONE fulltext index, and the discriminator is not a column — it rides
``props``. Serving one flag off the record without that discriminator is the D10
defect ``search_engine`` documents at its own status filter (a ``document`` search
returning provenance Sources, and the reverse), observed filling the pool BEFORE
``LIMIT``. Answering that needs the ``props`` read and its parity check, which is
`#9721`'s subject; naming it here is the "declare your exclusions" rule, not a
gap. ``event`` declines for the colder reason that it carries no indexed text on
this leg at all.
"""
from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Sequence
from typing import Any

from .env_truthy import is_truthy

LOG_NAME = "tortoise.record_lexical"

#: The arming surface. Default OFF — a default deployment pays no extra statement
#: and its reads are byte-identical.
ARMING_ENV = "TORTOISE_RECORD_TEXT_LEG"

#: The ts_rank configuration. ONE declared setting, no per-customer tuning
#: (`#13099` §6). ``simple`` because our corpus is mixed-language and ``english``
#: would stem Spanish/Spanish-English identifiers into collisions that the graph's
#: own leg does not make; the artifact measured both and neither lost at depth.
TS_CONFIG = "simple"

#: ``entity_type -> (table, key_column, text expression, recency columns)``.
#:
#: The text expression is an IMMUTABLE SQL expression so the migration's GIN index
#: can be built on exactly these bytes — an index built on a different expression
#: is an index the planner will not use, which is the silent seq-scan shape
#: `tools/vector_parity_13906.py` exists to catch for the dense leg.
LABEL_SERVED: dict[str, tuple[str, str, str, tuple[str | None, str | None]]] = {
    "point": (
        "point",
        #: ``id`` and ``node_key`` are the same datum for a Point (record_projection
        #: says so in as many words); ``coalesce`` is belt-and-braces for a row
        #: written before the projection filled it.
        "coalesce(t.id, t.node_key)",
        "coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')",
        ("t.created_at", "t.updated_at"),
    ),
    "object": (
        "object",
        "coalesce(t.id, t.node_key)",
        "coalesce(t.name, '') || ' ' || coalesce(t.title, '') "
        "|| ' ' || coalesce(t.canonical_name, '')",
        ("t.created_at", None),
    ),
    "subject": (
        "subject",
        "coalesce(t.id, t.node_key)",
        # ⚠️ `public.subject` has NO `canonical_name` column (its columns are
        # `name`, `subject_kind`, `superseded_by`, `superseded_at` — measured on
        # the real schema). Naming a column the table does not have would make the
        # statement raise on every `subject` read, so the expression is `name`
        # alone and the migration's GIN index matches it exactly.
        "coalesce(t.name, '')",
        (None, None),
    ),
}

#: Why each unserved label does not answer. A decision that does not name its
#: exclusions in the same artifact is indistinguishable from an omission.
LABEL_NOT_SERVED: dict[str, str] = {
    "source": (
        "the `:Source` population holds a document node and a provenance Source "
        "behind one index and the discriminator is `props.documentKind`, not a "
        "column — serving one half off the record without it returns the other "
        "(the D10 defect); parity is #9721's"),
    "document": (
        "same table and same discriminator as `source`; the document half needs "
        "the `props.documentKind` read that #9721 owns"),
    "event": "the record's `event` row carries no indexed text on this leg",
    "operator": (
        "an operator's rankable surface is its epistemic scalars, which the record "
        "REFUSES as columns (`chk_point_props_no_derived`) — `record_serve`'s "
        "`anchored-ep-scalars` exclusion, unchanged here"),
}


class RecordTextError(RuntimeError):
    """The record did not answer. The caller keeps the graph's answer."""


class RecordTextDeclined(RuntimeError):
    """This leg chose not to answer this read (a bound, not a failure)."""


def armed(record_dsn: str | None = None) -> bool:
    """Is the lexical fault-in leg armed?

    Two conjuncts, and the second is not decoration: the flag says an operator
    asked, and a DSN says there is a record to ask. A flag with no record is a
    misconfiguration whose only honest answer is the graph branch — the branch
    that has always answered, because the payload is still in the graph.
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


def text_statement(
    entity_type: str,
    scope: Any,
    query: str,
    limit: int,
    *,
    where: Sequence[str] | None = None,
    key_params: Sequence[Any] = (),
) -> tuple[str, tuple[Any, ...]] | None:
    """The lexical SELECT this module runs, as ``(sql, params)`` — ONE definition.

    ⛔ Named and exported for the same reason ``record_vector.knn_statement`` is:
    the STATEMENT's shape is what the GIN index has to match, so a harness that
    re-spells the SELECT to ``EXPLAIN`` it can only ever prove something about its
    own spelling. ``tools/fault_in_13103.py`` plans **this** string.

    ``where``/``key_params`` let a caller pass a predicate it has already built
    (the folded-status arm's terminal-key exclusion). Omitted, the label's default
    terminal-status predicate is built here.
    """
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None:
        return None
    table, key_column, text_expr, recency = mapping
    if limit <= 0:
        return None
    if where is None:
        from .record_vector import _status_predicates

        where = list(_status_predicates(entity_type, None))
        key_params = ()
    # ⚠️ `plainto_tsquery` and not `to_tsquery`: the caller's text is a user's
    # question, and `to_tsquery` REFUSES a string with no operator between terms
    # (a syntax ERROR, not an empty answer) — the graph leg never had that
    # failure mode, so introducing it here would turn a query the graph answered
    # into a fault-in exception. `plainto_tsquery` is total on arbitrary text.
    tsv = f"to_tsvector('{TS_CONFIG}', {text_expr})"
    tail = []
    for column in recency:
        if column:
            tail.append(f"{column} DESC")
    tail.append(f"{key_column} ASC")
    sql = (
        f"SELECT {key_column} AS key, ts_rank_cd({tsv}, q.query) AS score "
        f"FROM public.{table} AS t, "
        f"plainto_tsquery('{TS_CONFIG}', %s) AS q(query) "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"AND {tsv} @@ q.query "
    )
    if where:
        sql += f"AND {' AND '.join(where)} "
    sql += f"ORDER BY score DESC, {', '.join(tail)} LIMIT %s"
    return sql, (query, scope.org_id, scope.graph_id, *key_params, int(limit))


def text_search(
    scope: Any,
    entity_type: str,
    query: str,
    limit: int,
    *,
    record_dsn: str | None = None,
    excluded_statuses: tuple | None = None,
    timeout_ms: int | None = None,
) -> list[tuple[str, float]]:
    """Lexical candidates from the record, best-first, in the graph leg's shape.

    ``[(id, score), …]`` — the SAME tuple the graph's ``db.idx.fulltext`` leg
    yields, so the caller's ordering pass consumes both and the ranking cannot
    drift between them by construction (the property ``record_vector`` protects
    for the dense leg with the same discipline).

    ⛔ An empty list is a REAL answer ("the record matched nothing"), and the
    caller distinguishes it from "could not ask" by the exception, never by the
    rows. That is ``#5090`` Q2 at this seam: a leg that could not look and a leg
    that found nothing are opposite findings and must not share a shape.
    """
    if not query or not query.strip() or limit <= 0:
        return []
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None:
        raise RecordTextDeclined(
            f"the record serves no lexical set read for `{entity_type}`: "
            f"{LABEL_NOT_SERVED.get(entity_type, 'no record text column')}")
    if scope is None:
        raise RecordTextDeclined(
            "no tenant could be resolved, so the record read would return ZERO "
            "rows under RLS with no error — declining instead")

    from . import record_vector as _rv
    from .record_projection import scope_connection
    from .record_serve import (
        RECORD_STATEMENT_TIMEOUT_MS,
        open_record,
    )

    where: list[str] | None = None
    key_params: Sequence[Any] = ()
    status_source = _rv._STATUS_COLUMN.get(entity_type)
    folded = (status_source is not None
              and status_source[0] == _rv._FOLDED_STATUS)

    try:
        if timeout_ms is None:
            conn = open_record(record_dsn)
        else:
            # ⛔ THE DOOR TIGHTENS, NEVER LOOSENS (#11691): a caller's budget is
            # min'd against the door's ceiling inside `open_record`. A non-positive
            # budget is clamped to 1 ms by the door — Postgres reads 0 as NO
            # TIMEOUT, so passing 0 through would grant the unbounded read the
            # constant exists to prevent.
            conn = open_record(
                record_dsn,
                statement_timeout_ms=max(
                    1, min(int(timeout_ms), RECORD_STATEMENT_TIMEOUT_MS)))
    except Exception as e:  # noqa: BLE001, RUF100 — "the record did not answer"
        raise RecordTextError(
            f"the record could not be opened ({type(e).__name__}) — the lexical "
            "fault-in leg did not answer") from e
    try:
        cur = scope_connection(conn, scope.org_id)
        if folded:
            # ⛔ `object`/`subject` cannot answer a status COLUMN predicate (§2.6
            # refuses `status` as a column); the cage comes from the record's own
            # journal fold, through the ONE home `record_vector` already uses. A
            # leg that skipped this would return exactly the rows `#689` exists
            # to hide — on the tail that is supposed to be strictly a repair.
            fold = _rv._folded_terminal_keys(
                conn, cur, scope, entity_type,
                excluded_statuses if excluded_statuses is not None else None)
            if fold is None:
                raise RecordTextDeclined(
                    f"the `{entity_type}` fold prefetch is over its row/event "
                    "budget")
            terminal_keys, _available = fold
            if terminal_keys:
                where = [f"{mapping[1]} <> ALL(%s)"]
                key_params = (terminal_keys,)
        statement = text_statement(entity_type, scope, query, limit,
                                  where=where, key_params=key_params)
        if statement is None:  # unreachable — LABEL_SERVED was checked above
            return []
        sql, params = statement
        try:
            cur.execute(sql, params)
            rows = cur.fetchall()
        except Exception as e:  # noqa: BLE001, RUF100
            raise RecordTextError(
                f"the record's lexical statement failed "
                f"({type(e).__name__}) — the fault-in leg did not answer") from e
    finally:
        # a failed close is not a read failure
        with contextlib.suppress(Exception):
            conn.close()
    out: list[tuple[str, float]] = []
    for row in rows:
        try:
            key, score = row[0], row[1]
        except (TypeError, IndexError):
            continue
        if key is None:
            continue
        out.append((str(key), float(score or 0.0)))
    return out


TextSearcher = Callable[[str, str, int, "tuple | None"], list[tuple[str, float]]]


def searcher(
    record_dsn: str | None = None,
    carried: tuple[str, str] | None = None,
    timeout_ms: int | None = None,
) -> TextSearcher | None:
    """A lexical searcher bound to this request's tenant, or ``None`` when unarmed.

    The returned callable's FOUR-argument shape
    (``search(entity_type, query, limit, excluded_statuses)``) is deliberate and
    is the dense leg's own contract: both candidate generators are consumed by one
    ordering pass, and a per-call extra argument is how the two would start
    disagreeing about the population.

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

    def _search(
        entity_type: str, query: str, limit: int,
        excluded_statuses: tuple | None = None,
    ) -> list[tuple[str, float]]:
        return text_search(
            scope, entity_type, query, limit,
            record_dsn=record_dsn,
            excluded_statuses=excluded_statuses,
            timeout_ms=timeout_ms,
        )

    return _search
