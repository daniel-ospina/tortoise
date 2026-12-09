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
  ``db.idx.fulltext`` leg is still the PRIMARY lexical leg, still runs, still
  ranks. This read is **additive** and only reached when the graph could not
  answer from what it holds. Moving the index is `#13082` phase 2's reopen, argued
  on `#4051` — not a lane's call, and not this change.
* ⛔ **NOT a second ranking authority.** The rows come back in the SHAPE the graph
  FTS leg yields — ``[(id, score), …]``, best first — so the caller's ONE fusion
  pass consumes both and RRF decides. This module embeds no fusion formula.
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
from .sparse import or_query_terms

LOG_NAME = "tortoise.record_lexical"

#: The arming surface. Default OFF — a default deployment pays no extra statement
#: and its reads are byte-identical.
ARMING_ENV = "TORTOISE_RECORD_TEXT_LEG"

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
        "coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')",
        ("t.created_at", "t.updated_at"),
        None,
    ),
    "object": (
        "object",
        "coalesce(t.id, t.node_key)",
        "coalesce(t.name, '') || ' ' || coalesce(t.title, '') "
        "|| ' ' || coalesce(t.canonical_name, '')",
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
        "coalesce(t.name, '')",
        (None, None),
        None,
    ),
    # ``:Event`` is indexed on `subject` + `name` by the graph leg
    # (`_FULLTEXT_INDEX_LABEL_FIELDS`), and the record row carries both columns.
    "event": (
        "event",
        "coalesce(t.event_id, t.node_key)",
        "coalesce(t.subject, '') || ' ' || coalesce(t.name, '')",
        ("t.captured_at", None),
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
    table, key_column, text_expr, recency, extra = mapping
    if limit <= 0:
        return None
    if where is None:
        from .record_vector import _status_predicates

        where = list(_status_predicates(entity_type, None))
        key_params = ()
    if extra:
        # The label's own fixed predicate (the D10 split). Appended to the
        # caller's list rather than replacing it: a label can need both.
        where = [*where, extra]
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
    # population: OR-only ranks **−7.00 pts @3 (p = 0.0005, 28 lost / 7 gained)**
    # against the graph leg. Ranking the exact tier first and the union second
    # gives **1.0000 @3, +3.67 pts (p = 0.001, 11 gained / 0 lost)**.
    #
    # ``score = s_exact + s_union/2`` is the order key itself, so the returned
    # score and the page order cannot disagree (a caller that re-sorts by score
    # gets the same order it was handed).
    terms, _degenerate = or_query_terms(query)
    tsv = f"to_tsvector('{TS_CONFIG}', {text_expr})"
    exact = f"plainto_tsquery('{TS_CONFIG}', %s)"
    if len(terms) > 1:
        orq = " || ".join(
            [f"plainto_tsquery('{TS_CONFIG}', %s)"] * len(terms))
        match = f"{tsv} @@ ({exact} || ({orq}))"
        # ⛔ THE EXACT TIER IS PACKED ABOVE THE UNION TIER, because a plain sum
        # is NOT lexicographic and `ts_rank_cd` has no IDF: on a 12-word prose
        # query MEASURED here, `s0 + s1/2` let a document matching 8 of 12 common
        # terms (`s0 = 0`, `s1` high) outrank the document holding all 12
        # (`s0` high, `s1` low) — 0.47 recall@3 where the exact-tier-first order
        # gives ~0.93. `s1` is bounded by 1, so `0.001` is below any meaningful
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
    sql = (
        f"SELECT {key_column} AS key, {score} AS score "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"AND {match} "
    )
    if where:
        sql += f"AND {' AND '.join(where)} "
    sql += f"ORDER BY score DESC, {', '.join(tail)} LIMIT %s"
    # ⛔ THE PARAM ORDER FOLLOWS THE SQL'S OWN CLAUSE ORDER: SELECT's score, then
    # the WHERE's scope, then the WHERE's match, then the caller's predicates,
    # then LIMIT. Binding them in any other order shifts every later value by one
    # — which reads as an empty result, not as an error (measured, this lane).
    return sql, (
        *score_params, scope.org_id, scope.graph_id, *match_params,
        *key_params, int(limit),
    )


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
    if LABEL_SERVED.get(entity_type) is None:
        raise RecordTextDeclined(
            f"the record serves no lexical set read for `{entity_type}`: "
            f"{LABEL_NOT_SERVED.get(entity_type, 'no record text column')}")
    key_column = LABEL_SERVED[entity_type][1]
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
                where = [f"{key_column} <> ALL(%s)"]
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
