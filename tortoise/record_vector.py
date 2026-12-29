"""The dense (vector) retrieval leg, served from the RECORD — #11642, #4051 V1.

THE DECISION THIS MODULE IS THE EXECUTING HALF OF, not one it makes:
`docs/architecture/SEARCH-ARCHITECTURE.md` (owner, 2026-11-07, PR #11481) item 1
— **the vector index and its payload live in Postgres** (`pgvector`). Items 2-4
are untouched here: the TEXT index stays in FalkorDB (a measured regression,
deferred behind M3), and traversal, writes and EP stay in the graph, so the
~1,900-statement Cypher surface is not in this module's scope.

WHAT THIS REPLACES, exactly. `search_engine.run_vector_query` reached FalkorDB's
`CALL db.idx.vector.queryNodes` in two engine signatures (A and B, #1359). Those
two calls were the whole executing surface of the move. This module is what they
become when a record tenant is armed; the graph branches remain, unchanged, as
the named fallback — because the payload is still IN the graph (writes stay
there, and that is why erasure has to span both stores).

THE THREE THINGS THIS MODULE REFUSES TO DO
==========================================

1. **It never invents a tenant.** The record's RLS policies read
   ``app.current_org_id`` (R6, #9554), so a read with no tenant is *zero rows*,
   not an error — i.e. a silent, total loss of the dense leg reported as
   "no matches". The scope comes from
   :func:`tortoise.record_writer.record_tenant`, the ONE declaration both
   credential lanes install (:func:`tortoise.record_writer.use_record_tenant`);
   this module resolves nothing itself and answers "not armed" rather than
   guessing. That is also why it is a *searcher factory*: the leg is only
   supplied when the scope is known.
2. **It never reports a partial answer as a complete one.** A filtered ANN with
   pgvector's default ``hnsw.iterative_scan = off`` returns FEWER rows than it
   owes — measured on 0.8.7 against a 20,000-row corpus: a filter matching 152
   rows returned **0** with the setting off and **150** with
   ``strict_order``, for a ``LIMIT 500``. The scan setting is therefore set
   explicitly per read, and the row count is compared against the material the
   filter selects, so a shortfall is visible (:class:`VectorShortfall`) rather
   than presented as the whole answer.
3. **It never changes the ranking silently.** The graph index it replaces was
   created with ``similarityFunction: 'cosine'``, and `run_vector_query`
   converts its ``1 - cosine`` distance back to a similarity; the Postgres
   indexes use cosine for candidate selection and this module returns the
   same **distance** shape the engine's YIELD produced, and the caller's ONE
   ordering pass (``#6214``/``#10121``) then runs over it unchanged. Measured
   top-10 parity against an exact scan on a 20,000 x 384 clustered corpus:
   25/25 probes identical, 250/250 members overlapping.

WHY A SEPARATE MODULE RATHER THAN A BRANCH IN `search_engine`
=============================================================
The connection, the tenant prologue and the fail-closed posture are
`record_serve`'s, and re-deriving them inside a search module is how two readers
of one record start disagreeing about which database they are reading.
:func:`tortoise.record_serve.open_record` is reused verbatim (bounded connect +
a transaction-local ``statement_timeout``), and the tenant prologue is
`record_projection.scope_connection` — the ONE function both record doors use.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "ARMING_DEFAULT",
    "ARMING_ENV",
    "COVERAGE_CONTRACT_TABLE",
    "COVERAGE_GATED_LABELS",
    "COVERAGE_LOAD_SQL",
    "COVERAGE_SAMPLE_LIMIT",
    "COVERAGE_TTL_SECONDS",
    "COVERAGE_UPSERT_SQL",
    "GRAPH_KIND_FILTER",
    "HNSW_ITERATIVE_SCAN",
    "LABEL_SERVED",
    "LOG_NAME",
    "MIRROR_RETIRED_LABELS",
    "READINESS_TTL_SECONDS",
    "RECORD_JOURNAL_ENV",
    "Coverage",
    "RecordAnswer",
    "RecordVectorDeclined",
    "RecordVectorError",
    "RecordVectorWithoutFallback",
    "VectorShortfall",
    "arm_is_explicit",
    "armed",
    "coverage",
    "coverage_verified",
    "cutover_armed",
    "graph_kind_filter",
    "halfvec_enabled",
    "journal_ready",
    "knn_statement",
    "mirror_required",
    "mirror_verdict",
    "reset_coverage_cache",
    "score_record_dense_similarity",
    "searcher",
]

LOG_NAME = "tortoise.record_vector"

#: The pgvector session setting every read here installs, and WHY it is not left
#: at the default. `hnsw.iterative_scan` (pgvector 0.8.0+) decides what a
#: FILTERED index scan does when the filter is selective enough that the
#: `ef_search` window holds no match: ``off`` (the default) STOPS and returns
#: short. Measured on 0.8.7, 20,000 x 384, `ef_search` 40, a filter matching 152
#: rows and ``LIMIT 500``:
#:
#:   * ``off``          -> **0 rows** (the whole dense leg silently vanished)
#:   * ``strict_order`` -> 150 rows, still in distance order
#:   * ``relaxed_order``-> 150+ rows, possibly OUT of distance order
#:
#: ``strict_order`` rather than ``relaxed_order``: the caller already performs
#: one ordering pass over whatever it is handed, so ``relaxed_order`` would be
#: safe — but it is only safe *because of that pass*, and this module should not
#: depend on a detail two modules away for its correctness. Strict order costs a
#: re-sort inside pgvector and removes the question.
HNSW_ITERATIVE_SCAN = "strict_order"

#: ``entity_type -> (table, id column, kind filter, recency columns)``.
#:
#: ⛔ `object`/`subject` ARE SERVED, AND THE GATE THAT HELD THEM BACK IS NOW
#: PAID (#13422) — the record leg applies `#689`'s terminal-status cage through
#: the RECORD'S OWN FOLD, not through a status column. The history matters
#: because the shape of the old refusal is what the next reader will re-derive:
#:
#:   * `search_engine._STATUS_FILTERED_LABELS` is ``("Point", "Object", "Subject")``,
#:     so BOTH graph branches drop a superseded/deprecated/archived/retracted
#:     entity out of the dense leg, and :func:`_status_predicates` exists precisely
#:     so the record leg is not a loophole around that;
#:   * the RECORD has no `status` COLUMN for these two labels — it is a
#:     projection-owned CACHE (`OpDispatch.never_store`, §2.6) and
#:     `chk_object_props_no_derived` refuses it in the props tail;
#:   * the SQL view (`public.object_current_status`) answers only
#:     `live`/`superseded` — **and the leg does not read it.** `#13335` is still
#:     open, and it is a gap in that VIEW; it was never a gap in the record.
#:
#: ⇒ WHAT ACTUALLY OPENS THE GATE, and why it is not a two-dict-entry change.
#: The record's status fold already expresses all four terminal words, because
#: the fold is not the view: `cache_projection.apply_event_stream_folds` replays
#: `public.journal_event` — the record's own append-only truth — through the SAME
#: `status_folds` vocabulary and the same per-event guard the live graph fold
#: applies (`projection/entities.py::_fold_object_status`), including the
#: `EntityMutated` `state.status` carrier `#9974` restored. So the set of keys a
#: label's fold calls TERMINAL is computable from the record WITHOUT a status
#: column, without a grant on the procedural views (`#10193` — the layer tables
#: carry their own SELECT policy, which is what this leg reads), and without
#: restating the predicate here.
#:
#: ⚠️ THE TWO PATHS ARE NOT THE SAME QUESTION, so `#13335`/`#10193` are NOT
#: preconditions of this entry. They are preconditions of serving these labels
#: from the SQL VIEW — the two-value fold — which is the path a lane would take if
#: it tried to answer the cage in SQL. This leg takes the fold instead, which is
#: why the gate closes here and those two issues stay open on their own merits.
#: `docs/architecture/SEARCH-ARCHITECTURE.md` carries the same correction.
#:
#: WHAT IT COSTS, named rather than implied: two tenant-scoped record reads
#: (the label's rows, then its status-bearing journal events) before the kNN — THREE
#: data statements where the column arm issues two. Two consequences, both taken
#: deliberately rather than inherited:
#:
#:   * **the shortfall `count(*)` is not issued.** The prefetch already returns the
#:     exact `available` figure (:func:`_folded_terminal_keys` returns both), so a
#:     fourth statement would re-ask a question this leg has answered.
#:   * **the read budget is divided by FOUR, not by
#:     :data:`RECORD_LEG_STATEMENTS_PER_READ`.** The divisor counts the statements
#:     the leg may issue PLUS the one share it must leave for the graph branch; with
#:     three statements a divisor of three would let this leg spend the whole read
#:     and hand the graph a floored `1 ms` — the `#11691` reserve, which is exactly
#:     what `record_statement_ms`'s ``statements`` argument exists for.
#:
#: ⛔ AND THE STATEMENT BOUND DOES NOT REACH THE FOLD'S PYTHON HALF — which is
#: why this module bounds it itself. ``statement_timeout`` is a SERVER-side
#: per-statement bound (`record_serve.open_record` applies ``min(
#: RECORD_STATEMENT_TIMEOUT_MS, record_statement_ms)``); ``node_from_row`` per row
#: and ``apply_event_stream_folds`` over every event run in the CLIENT process,
#: where nothing can cancel them and the caller has no outer wall clock
#: (``search_engine`` reads ``remaining_read_ms`` only after this leg returns). So
#: the prefetch is bounded by two row budgets
#: (:data:`_FOLDED_PREFETCH_ROW_BUDGET`, :data:`_FOLDED_PREFETCH_EVENT_BUDGET`):
#: past either, :func:`_folded_terminal_keys` returns ``None`` and the leg raises
#: :class:`RecordVectorDeclined`, so the caller NAMES the fallback and its graph
#: branch applies the identical cage in Cypher — while a TRUNCATED fold would have
#: served the terminal keys it dropped.
#:
#: ⚠️ ONE COST THE BUDGETS DO NOT REMOVE: ``read_lifecycle_events`` has no
#: ``target`` here, so it reads the TENANT's whole status-bearing journal subset,
#: not this label's — reading ``object`` parses the ``subject`` birth records too.
#: Materialising the fold, so the prefetch disappears, is the follow-up.
#:
#: The ``id column`` mirrors `search_engine`'s ``id_field`` derivation exactly
#: (#448): ``source``/``document`` answer the canonical key ``url``, ``event``
#: answers ``event_id``, everything else ``id``.
#:
#: The ``kind filter`` discriminates the two rows one table can hold — operators
#: are Points (``#172``), and a Document IS a Source (``D10``, §4.4) whose
#: counterpart is told apart by ``document_kind``.
#:
#: ⛔ THE OPERATOR FILTER IS THE CANONICAL IDENTITY, NOT ``is_operator IS TRUE``
#: (PR #11660 review F6). The repo's one definition of an operator is
#: ``is_operator = true OR op_type IS NOT NULL`` — the ``#943`` parity every
#: other operator read uses (``ep.py``, ``sdk.py``, ``search_engine.py``) — so a
#: HYBRID operator (``op_type`` set, the flag absent) is an operator everywhere
#: except in a leg that tests the flag alone. That miss is invisible rather than
#: loud: the graph branch keeps finding the node, so only a comparison between
#: the two legs sees the divergence, and the record leg is the one that now
#: carries production traffic. Pinned against a real Postgres in
#: ``tests/test_11642_vector_move_live.py::test_a_hybrid_operator_is_served_by_
#: the_canonical_identity``.
#:
#: ⚠️ THE THIRD DIVERGENCE, stated rather than fixed here: the GRAPH branch for
#: ``entity_type="operator"`` applies NO operator predicate at all (measured at
#: ``search_engine.py``'s two vector branches — only the ``scope_kinds`` probe
#: filters ``is_operator``), so on a box with no record armed an operator query
#: returns the nearest Points of ANY kind. That is a pre-existing defect on the
#: fallback path, not something this move introduced, and it is filed rather than
#: silently widened: until it lands, a hybrid operator is served by the RECORD
#: leg and missed by the graph leg, and a claim can be served by the graph leg
#: and never by the record leg. The record leg's answer is the correct one.
#:
#: The ``recency`` pair is ``(updated, created)``, applied by
#: :func:`_recency_sql` with the same CASE `search_engine.recency_key_expr`
#: uses. ``event`` has no ``created_at`` column, so its "created" half is
#: ``None`` and the expression degrades to ``coalesce(updated_at, '')`` — stated
#: here rather than left to be discovered as a divergence.
LABEL_SERVED: dict[str, tuple[str, str, str, tuple[str | None, str | None]]] = {
    "point": ("point", "id", "", ("updated_at", "created_at")),
    "operator": ("point", "id",
                 "(is_operator IS TRUE OR op_type IS NOT NULL)",
                 ("updated_at", "created_at")),
    "source": ("source", "url", "document_kind IS NULL",
               ("updated_at", "created_at")),
    "document": ("source", "url", "document_kind IS NOT NULL",
                 ("updated_at", "created_at")),
    "event": ("event", "event_id", "", ("updated_at", None)),
    # ⛔ `object`/`subject` carry NO `updated_at` column (`table_columns()`), so
    # the recency half is `created_at` alone. It is placed in the UPDATED slot on
    # purpose: `_recency_sql` renders that slot as ``coalesce(t.created_at, '')``,
    # which is exactly what `search_engine.recency_key_expr`'s CASE degrades to
    # when `updatedAt` is absent — the same key the graph leg hands the caller's
    # ONE sort. Writing it in the CREATED slot instead would emit a bare
    # literal from `_recency_sql`'s ``updated is None`` arm, i.e. no recency at
    # all, and every Object would sort as oldest.
    "object": ("object", "id", "", ("created_at", None)),
    "subject": ("subject", "id", "", ("created_at", None)),
}


#: The GRAPH-side twin of ``LABEL_SERVED[label][2]``: for the entity types whose
#: record numerator is KIND-FILTERED, the predicate that narrows the graph's node
#: population to the same kind — so :func:`coverage` compares like with like.
#:
#: ⛔ WHY THIS EXISTS, and it is a MEASUREMENT, not a preference (`#14560`). Two
#: entity types are not graph labels: `operator` ⊂ `:Point` and `document`/`source`
#: both ⊂ `:Source`. The RECORD numerator has always applied the kind predicate
#: (`#13630`: a plain-point surplus must not verify the operator slice). The GRAPH
#: denominator did not — `projection._label_vector_count` resolved the entity type to
#: its parent LABEL and counted every vector-bearing node of it — so
#: ``record_vectors >= graph_vectors`` was not "harder" for `operator`, it was
#: IMPOSSIBLE: 17,899 operator rows can never be >= the whole `:Point` population,
#: and no backfill can change that. The gate was unsatisfiable by arithmetic, which
#: is a false block on the one action it gates (`tools/strip_graph_entity_vectors`).
#:
#: The predicate is the repo's ONE operator identity — `is_operator = true OR
#: op_type IS NOT NULL` (`#943`; `ep.py`, `sdk.py`, `search_engine.py` all read it
#: this way), i.e. the Cypher twin of ``LABEL_SERVED["operator"][2]``'s SQL. A
#: HYBRID operator (`create_point(op_type=…)`: `is_operator = false` WITH `op_type`)
#: is therefore an operator on BOTH sides, which matters because that is the only
#: operator shape that carries a vector at all — measured on a scratch graph
#: (`tests/test_14560_operator_vectors.py`, with the docker lane's URI): a
#: `create_operator` Point lands NO
#: VECTOR in either store (operators store no content, `#548`), while a hybrid
#: Point lands one in the graph AND journals it, so its record row is filled by the
#: same write.
#:
#: ⚠️ `document`/`source` SHARE THE SAME SHAPE and are deliberately NOT narrowed
#: here: their graph discriminator is `documentKind`, and the pair is not measured as
#: blocking anything today (`#14552` measured `:Source` at 0 vector-bearing nodes, so
#: that gate is trivially satisfied). Adding them is one line in this dict when a
#: measurement asks for it — what must NOT happen is the reverse, a reader inverting
#: the one-sided comparison "because the denominator is unfixable". It was not; it was
#: unmeasured.
GRAPH_KIND_FILTER: dict[str, str] = {
    "operator": "(n.is_operator = true OR n.op_type IS NOT NULL)",
}


def graph_kind_filter(entity_type: str) -> str:
    """The graph-node predicate narrowing ``entity_type``'s LABEL, or ``""``.

    ``""`` for the entity types that ARE their own label (`point`, `object`, `subject`,
    `event`) — a whole-label count is the right population there, so the caller splices
    nothing. ⛔ `source` and `document` also return ``""``, but for the OPPOSITE reason: they
    are not their own population, they are an UNDECLARED SLICE. :data:`tortoise.security.ENTITY_TYPE_LABELS`
    maps BOTH to the one `Source` label, and the discriminator that WOULD narrow them —
    `documentKind` — is deliberately absent from :data:`GRAPH_KIND_FILTER` (see the note
    above that dict: the pair is not measured as blocking anything, `#14552` read `:Source`
    at 0 vector-bearing nodes, and adding them is one line when a measurement asks). So
    ``""`` here is a stated GAP, not a population claim — reading it as "the whole label is
    this type's population" is the inversion these notes exist to prevent (see
    :data:`Coverage`).

    ⛔ THE RETURNED STRING IS CYPHER SPLICED INTO A STATEMENT, so it must only ever
    come from :data:`GRAPH_KIND_FILTER` — a closed dict keyed by a validated entity
    type. Never accept a filter from a caller, a plan file or an environment
    variable: this is the reason the declaration is a module constant and not a
    parameter.
    """
    return GRAPH_KIND_FILTER.get(entity_type, "")


#: The arming surface for the CUTOVER, **default ON since `#13610`** (an explicit
#: falsy value is the ROLLBACK — see :data:`ARMING_DEFAULT`).
#:
#: ⛔ WHY IT IS STILL A SWITCH, and the hazard below is a measured gap rather than
#: caution (#11660 review round 3, P1). The record is a journal fold with NO backfill, so it
#: holds a vector only for content written AFTER the move is deployed. A
#: cutover that made the record the dense leg's only source would therefore DROP
#: every pre-existing point out of the dense pool — silently, with the trace
#: reporting `mechanism=pgvector, reason=ok, degraded=False`, because the
#: shortfall assertion counts `available` with the record's own predicate and so
#: cannot see material that only the graph holds. That is `#5090` Q2 ("nothing is
#: silently invisible") on the branch that would carry production traffic.
#:
#: The infrastructure this module is — the column, the index, the reader, the
#: residual scan — is complete and measured. What is NOT done is getting the
#: existing vectors INTO the record, and until that exists the graph is the only
#: source that holds the whole corpus, so it stays the source. Arming this is a
#: deliberate act, taken when the record's coverage is known — the same posture
#: `TORTOISE_EMBED_GATE` and `record_serve.SERVE_MODE` take, and for the same
#: reason: a correctness change to the read path is measured before it is trusted.
#:
#: ⚠️ Rolled BACK, nothing regresses: the graph branches answer exactly as they
#: did before this change (they are the fallback they always were), AND the
#: in-graph vector index is not retired either — an unarmed store keeps an index it
#: has and still gains one it lacks, which is `main`'s posture (#11660 review round
#: 7, P2-2: the arm gate governs the CREATE as well as the DROP, so a store can
#: never be left with neither).
#:
#: ⛔ WHAT THE DEFAULT FLIP DOES **NOT** CLAIM (and an earlier cut of this change
#: got wrong in its own prose): being armed is not the same as the record ANSWERING.
#: The record still has no backfill, so `point`/`source`/`event` are served from it
#: only for rows written after the move — which is why the READ is gated per label
#: on :func:`coverage` (`COVERAGE_GATED_LABELS` is every served label, not two) and
#: why the in-graph index is not retired on the strength of the arm alone — the
#: DROP asks for an EXPLICIT arm (`arm_is_explicit`, `#13631`) AND a record DSN,
#: and ⛔ NOT the request's record tenant: that cut was wrong twice over, because
#: the decision is STORE-scoped and one-shot while a tenant is REQUEST-scoped (see
#: :func:`tortoise.projection.vector_index_retired`'s block comment). ⚠️ The arm is
#: a deployment STATEMENT, not a coverage proof, so the residual is stated rather
#: than implied: an EXPLICITLY armed store whose coverage has not verified DOES
#: drop the index while every gated label is still declining to the graph.
#: Getting the existing corpus into the record remains the thing to do, and it is
#: what the coverage count is measured on.
ARMING_ENV = "TORTOISE_RECORD_VECTOR_LEG"

#: Is the arm ON when :data:`ARMING_ENV` is not set at all? **YES, since #13610.**
#:
#: ⛔ THE DEFAULT IS THE POINT OF #13610, and it is the one thing the earlier
#: posture could not stay. While the record was the OPT-IN, the target design was
#: reachable only by an env var a customer had to discover, and the graph kept
#: storing and serving its own copy on every deployment that had not — i.e. the
#: move was deployed and never taken. #13610 step 2 is the switch of the default,
#: and #11660's requirement is kept by the switch's OTHER direction being a real
#: one: an explicit falsy (``0``/``false``/``no``/``off``) is the ROLLBACK, and it
#: restores the pre-#13610 posture whole — the graph write resumes, the graph arms
#: answer the dense read, and no stored vector is dropped.
#:
#: ⛔ WHY A DEFAULT-ON SWITCH IS SAFE TO SHIP — and it is NOT because the arm is
#: trusted. `ARMING_ENV`'s comment above states the hazard that kept it off: the
#: record is a fold with no backfill, so a deployment whose vectors exist only in
#: the graph would lose them silently. Flipping the default without answering that
#: would be the defect, not the fix. :func:`coverage` answers it: the arm is not
#: served until a COUNT proves the record holds a vector for every graph node that
#: has one, and while that count is short the graph arm answers and the graph write
#: is retained (option 2 of #13610). So the default decides WHICH STORE ANSWERS first, never
#: WHICH ONE IS TRUSTED.
#:
#: ⚠️ `env_truthy.env_flag` is the resolver (`#4097`): unset/blank/garbage -> this
#: default, explicit truthy -> armed, explicit falsy -> unarmed. A typo therefore
#: leaves the arm ON rather than silently rolling the deployment back — the
#: documented behaviour of a default-ON knob in this tree, and the direction that
#: keeps ONE store authoritative instead of two divergent ones.
ARMING_DEFAULT = True

#: How many data statements the COLUMN-FILTERED arm actually ISSUES — the kNN
#: read, and on the SHORT path the shortfall ``count(*)``.
#: ⛔ A WRITTEN LITERAL ON PURPOSE, for the reason :data:`FOLD_ARM_STATEMENTS`
#: gives below: the dependency runs FROM this count TO the divisor, never the
#: other way, so a pin can red when the two drift instead of deriving both from
#: one declaration (``#13466`` cycle 5, P2).
COLUMN_ARM_STATEMENTS = 2

#: How many SHARES the COLUMN-FILTERED arm divides the read's budget into — its
#: TWO data statements (the kNN read, and on the SHORT path the shortfall
#: ``count(*)``) plus the ONE share left behind for the graph branch — and
#: therefore ITS divisor (#11691). ⛔ The divisor is NOT the statement count: this
#: arm ISSUES two and divides by three, for the same reason the folded arm issues
#: :data:`FOLD_ARM_STATEMENTS` (four) per round and divides by
#: :data:`FOLD_ARM_DIVISOR` (five) — conflating the two is the defect that pair of
#: constants exists to stop. ⛔ NOT the folded arm's either: `object`/`subject`
#: issue :data:`FOLD_ARM_STATEMENTS` (four) and divide by :data:`FOLD_ARM_DIVISOR`
#: (five) — see `vector_search`, which picks the divisor per arm before any
#: statement runs.
#:
#: ⛔ WHY THE LEG DOES NOT SIMPLY GET THE WHOLE BUDGET. ``statement_timeout``
#: bounds EACH STATEMENT, not the transaction (Postgres semantics), and this
#: COLUMN-FILTERED arm
#: may issue TWO of them: the kNN read, and — on the SHORT path, which is the
#: COMMON one, because a live tenant legitimately holds fewer rows than the limit
#: — the shortfall ``count(*)``. Handing each the read's full budget would let the
#: leg spend 2x it. And even ONE statement at the full budget is too much, for a
#: reason that is about the caller rather than the SQL: the fused read's collector
#: (`search_engine.degradation_chain`) takes only futures that are ALREADY done
#: when its own deadline expires and records the rest as ``reason="timeout"``,
#: discarding their rows. The record leg's timer starts at the STATEMENT, which is
#: strictly after the pool borrow, the connect and the two ``set_config`` round
#: trips — so a leg bound to the whole budget is cancelled AT the deadline, the
#: GRAPH branch that must answer after it has no time left, and the read still
#: pays a ``timeout`` with no rows. With a third of the budget per statement, two
#: statements spend at most two thirds and the remaining third is the reserve the
#: graph fallback is answered from — which is what makes the named
#: ``scan_fallback`` land INSIDE the read's budget instead of after it. ⚠️ That
#: reserve is HANDED OVER, not merely left on the clock: on a fall-through,
#: ``search_engine.run_vector_query`` queries the graph branches with
#: ``search_engine.remaining_read_ms(<the record leg's start>, read budget)``
#: rather than the whole budget again (#11691 review P2). Without that half the
#: division would buy nothing: a leg cancelled at a third of the read could then
#: spend the WHOLE budget in the graph branch and end past the collector's
#: deadline, which is the ``reason="timeout"``-with-no-rows outcome this
#: constant exists to prevent.
#:
#: ⛔ THIS DIVIDES, and the acceptance as written on #11691 says
#: ``min(<record door bound>, the read's own budget)`` — so the implemented bound is
#: STRICTER than the written one, deliberately, and the difference is stated here
#: rather than left for a reader to discover from the arithmetic (#11691 review,
#: P3). The consequence to know before diagnosing a fallback: a record leg that
#: would answer in 200–500 ms *inside* a 500 ms read is cancelled at ~166 ms, its
#: rows are discarded, and the trace records the SAME ``scan_fallback`` a genuinely
#: wedged store produces — so ``leg_trace.reason`` alone does NOT distinguish "too
#: slow for its share" from "the store did not answer". The whole-budget
#: alternative is not available (it is the defect this change fixes: the graph
#: fallback then misses its own deadline), so what a reader needs is the bound the
#: leg was given: it is ``min(RECORD_STATEMENT_TIMEOUT_MS,
#: record_statement_ms(read budget))`` — :func:`record_statement_ms` is that
#: division WITH its ``max(1, …)`` floor, and the floor is not decoration: written
#: as a bare ``read budget // RECORD_LEG_STATEMENTS_PER_READ`` the bound reads
#: ``0`` for a 1–2 ms budget, which Postgres takes as NO TIMEOUT AT ALL — the exact
#: trap this change exists to close, so a reader diagnosing a fallback must not be
#: sent to the unfloored form (#11691 review, P2). That bound is computable from
#: the read's configured budget, and it is NOT recorded in the trace today — that
#: gap is named here rather than implied to be observable.
RECORD_LEG_STATEMENTS_PER_READ = COLUMN_ARM_STATEMENTS + 1

#: How many data statements the folded arm issues PER ROUND — the kNN read, the
#: candidate PK fetch, the `#16224` carrier-population fetch (`carrier_population_nodes`)
#: and the candidates' lifecycle-event read.
#: ⛔ THIS IS A WRITTEN LITERAL ON PURPOSE, and the dependency runs FROM it TO
#: :data:`FOLD_ARM_DIVISOR` — never the other way. Spelled as
#: ``FOLD_ARM_DIVISOR - 1`` it was an EXPECTED VALUE DERIVED FROM THE SAME
#: DECLARATION AS THE ACTUAL ONE, so the reserve pin could not fail for any
#: divisor (`#13466` cycle 5, P2 — the third recurrence of this class): with
#: ``statements := divisor - 1`` the inequality
#: ``budget - share*statements >= share`` reduces to ``budget mod divisor >= 0``,
#: which is true for every value. A written ``4`` is a datum the source cannot
#: move, so `tests/test_13422_object_subject_dense_leg.py` can derive the REAL
#: per-round count from the folded path's statement sites and red when the two
#: disagree — which is the drift a constant merely related to the divisor cannot
#: see.
FOLD_ARM_STATEMENTS = 4

#: What the FOLDED arm DIVIDES the read by — one MORE than the
#: :data:`FOLD_ARM_STATEMENTS` it issues per round, giving each statement its
#: share and the graph branch its reserve share.
#: ⚠️ The divisor and the statement count are DIFFERENT numbers and conflating them
#: is the defect this pair of constants exists to stop (``#13466`` cycle 4, P3):
#: the folded arm ISSUES four data statements per round and therefore divides by
#: FIVE, because a divisor equal to the count spends the whole read and leaves
#: nothing. The arm's multi-round loop is bounded separately by
#: :class:`_FoldedArmBudget`, which declines before a statement that would eat the
#: graph's reserve.
FOLD_ARM_DIVISOR = FOLD_ARM_STATEMENTS + 1


def record_statement_ms(read_budget_ms: int | None,
                        statements: int = RECORD_LEG_STATEMENTS_PER_READ,
                        ) -> int | None:
    """The per-statement bound for this leg inside a read of ``read_budget_ms``.

    ``None`` (an unbudgeted caller: health, replay, backup, restore — the reads
    that legitimately take seconds) stays ``None``, which leaves the door's own
    ceiling untouched. A budget is divided by ``statements`` and never rounds down
    to ``0``: Postgres reads ``statement_timeout = 0`` as NO TIMEOUT AT ALL, so the
    floor is 1 ms and :func:`tortoise.record_serve.open_record` clamps again on its
    side.

    ⛔ ``statements`` EXISTS SO THE RESERVE SURVIVES A LEG THAT ISSUES MORE THAN TWO,
    and it is not a tuning knob (`#13466` review P3). The constant counts the DATA
    statements a leg may issue *and the one share it must leave behind*: a
    column-filtered label issues two (the kNN read, the shortfall ``count(*)``) and
    a folded one issues :data:`FOLD_ARM_STATEMENTS` (its kNN, candidate PK fetch,
    carrier population, and lifecycle events) per round, so passing the raw
    statement count would let the folded leg spend the WHOLE read and hand the
    graph branch a floored ``1 ms`` — turning the label's real path into an empty
    result on exactly the labels whose graph branch is a brute-force scan. The
    folded arm therefore divides by its count + 1, and `_FoldedArmBudget` guards
    the reserve across rounds.
    """
    if read_budget_ms is None:
        return None
    return max(1, int(read_budget_ms) // max(1, int(statements)))


class RecordVectorError(RuntimeError):
    """The record could not answer the dense leg. NOT an absence."""


class RecordVectorDeclined(RecordVectorError):
    """The record DECLINED this read — a bound, not a failure and not an absence.

    ⛔ RAISED RATHER THAN RETURNED AS ``None`` (`#13466` review P3). ``None`` is the
    contract's *"this label is not served from the record at all"*, and the caller's
    two consequences are OPPOSITE for the two cases: a not-served label falls
    through SILENTLY (its graph branch is its real path and always was), while a
    DECLINED leg has already spent this read's prefetch and must report the
    fallback (`#4999`: *a fallback must report the fallback*) and hand the graph
    branch only the remainder of the budget (`#11691`). Returned as ``None``, the
    decline was recorded as a plain ``scan`` — indistinguishable from "no record
    serves this label" — which is the one trace signal an operator would use to
    see the bound firing, and it gave the graph the full budget again.

    Subclassing :class:`RecordVectorError` is deliberate: an unaware caller keeps
    the correct behaviour (take the graph branch), and only a caller that wants to
    tell the two apart has to look.
    """


class VectorShortfall(RecordVectorError):
    """The record answered with FEWER rows than the filter selects.

    Raised into the caller rather than returned as a result: a short dense leg
    is exactly the ``#5090`` Q2 failure — *"nothing is silently invisible; a
    search finds a claim or says it could not look"* — and a caller that got a
    short list back has no way to tell it from a corpus that holds that many.
    """


class RecordVectorWithoutFallback(RecordVectorError):
    """The record is this label's ONLY dense source, and it did not answer (#13610).

    ⛔ THE SECOND HALF OF THE CUTOVER, and it is a DIFFERENT ANSWER from
    :class:`RecordVectorDeclined` on purpose. While the record's coverage is
    unproven (see :func:`coverage`) the graph branch IS a complete copy — the
    graph write is retained for exactly that window — so a decline hands the read
    to the graph and the caller NAMES the fallback (`#4999`). Once the count
    proves the record holds a vector for every graph node that has one, the graph
    copy stops being maintained: it is frozen at the contract, so a graph branch
    answering after it would return a SMALLER cohort and report it as the answer.
    That is the `#5090` Q2 defect on the branch that carries production traffic.
    ⛔ AND THAT PREMISE IS PER LABEL, not universal: only the labels in
    :data:`MIRROR_RETIRED_LABELS` have folds that stop writing, so only they
    raise this. `point` and `operator` are still mirrored after their count
    verifies, because the JOURNAL FOLD never stops writing (a `:Point`'s vector is
    record TRUTH and no fold derives it), so the graph leg stays fed on the primary
    retrieval label and a graph answer for them is a complete copy — it keeps the
    named fallback even though the SDK update door and the DR restore DO stop.

    So post-contract the leg does not fall back: it reports that it could not look
    (`degraded`, ``reason="query_failed"``), which is the honest answer and the
    one an operator can alert on. Raising rather than returning ``[]`` keeps the
    two consequences tellable apart at the caller, exactly as
    :class:`RecordVectorDeclined` does — ``[]`` is a legitimate EMPTY answer.

    ⚠️ The consequence to know before diagnosing: after the contract a record
    blip (a timeout, a cancel at the arm's per-statement share, a prefetch over
    its bound) makes goals/people dense retrieval answer NOTHING for that read,
    where before it answered from a stale graph copy. Keyword/structural legs are
    untouched, and the read declares itself degraded — this is a deliberate trade
    (`#11395` `6956793300`'s "graph removal second"), not an oversight.
    """


@dataclass(frozen=True)
class Coverage:
    """Does the RECORD hold this label's derived vectors? A COUNT, not a diff (#13610).

    The verification step of expand -> backfill -> **verify** -> contract, and the
    whole reason the arm could become the default. The question it answers is the
    one `ARMING_ENV`'s own comment says the cutover needs before the graph copy is
    retired: *"a store that arms it needs the record backfilled FIRST"*.

    ⛔ THE UNIT IS A VECTOR-BEARING NODE, ON BOTH SIDES, and both halves of that
    choice are load-bearing:

    * the DENOMINATOR is the graph's nodes **that carry an embedding**, not the
      label's node count. A node with no vector in the graph is not a row the
      graph's dense leg can serve either, so counting it would make a store that
      can never contract: `#5008`'s designed absence (identifier-only text earns
      no vector) exists in BOTH stores, and a name-stub minted by
      `_event_plain_merge` is vectorless by construction. Counting it would leave
      the deployment in double-storage for ever with no defect to point at;
    * the NUMERATOR is the record's rows with a vector (`embedding_vec IS NOT
      NULL`), so a row the record holds without one is the DEFICIT — which is the
      exact population `monitoring` publishes as `record_derivation`
      (`#13417`) and the population this gate refuses to serve.

    ``verified`` is ``record_vectors >= graph_vectors``. While the arm is
    unverified BOTH stores keep every vector (the graph write is retained,
    :func:`mirror_required`), so the two counts grow together and a deficit can
    only close by a BACKFILL — never by new traffic, which is what makes the
    comparison safe rather than an accident of when it happened to be asked. Once
    verified the graph copy is frozen and the record's count only grows, so the
    verdict stays true.

    ⛔ WHAT IT IS NOT: a MEMBERSHIP proof. The two numbers are SIZES, and the
    comparison is a coverage CLAIM of the size kind — deliberately, because the
    alternative is shipping every id across the wire on a path that runs inside a
    dense read. Two residual shapes follow, and they are stated rather than hidden:

    * a cardinality-preserving mismatch (a graph node whose record row is missing,
      offset by a record row whose graph node is gone) verifies;
    * the two keys are not identical — the graph MERGEs on `id`, the record keys on
      `name` (`chk_object_node_key_is_contract_key`) — so two nodes sharing a name
      can hold the coverage verdict below what the record can ever reach, in which
      case the deployment double-stores for ever with no defect to point at.

    Neither of those two is introduced by this gate (they are properties of comparing
    two stores by size) and closing either is a repair sweep or an identity-aware
    comparison, filed from this change rather than pretended away.

    ⛔ THE KIND HALF IS NOW TWO-SIDED (`#14560`), which is what makes `operator`
    reachable at all. Until it landed, the NUMERATOR applied the label's kind predicate
    (`#13630`) while the DENOMINATOR was the whole parent label, so for the three entity
    types that are not their own label (`operator` ⊂ `point`, and `source`/`document`
    both ⊂ `:Source`) ``record_vectors >= graph_vectors`` was not "harder" — it was
    IMPOSSIBLE, and no backfill could change it. Measured on the production record:
    17,899 operator rows against a graph denominator of 39,662 (`:Point`'s whole
    vector-bearing population), so the operator slice could never verify and the
    `:Point` strip it gates could never run. The denominator now applies the same
    population the numerator counts (`GRAPH_KIND_FILTER`, one declaration, the Cypher
    twin of the SQL), so the comparison is like with like and three reachable states
    remain: a slice that is empty in BOTH stores verifies as ``trivial`` (and its
    reason NAMES why there is nothing to copy rather than implying a backfill is
    behind), a slice the graph holds and the record lacks stays UNVERIFIED, and a
    slice the record covers verifies substantively.

    ⚠️ `source`/`document` are the same shape and are NOT narrowed yet: their graph
    discriminator is `documentKind` and nothing measures that pair as blocking today
    (`#14552` measured `:Source` at 0 vector-bearing nodes, which satisfies that gate
    trivially). The declaration makes it one line when a measurement asks; what must
    not recur is a reader inverting the one-sided comparison "because the graph cannot
    answer a kind-aware denominator" — it could, and the count simply did not ask.

    What the count proves, unchanged, is
    the thing the retirement needs: the record holds at least as many vectors as the
    graph can serve, so retiring the graph's copy loses no row that the record has
    not got.

    ⚠️ A FOURTH residual is the ``trivial`` verdict's own, and it is the SAME one-way
    contract rather than a new one: a trivially-verified label is cached exactly like
    any other VERIFIED verdict — stickily, for the life of the process
    (``_cached_coverage``) — so a label that was empty when it was measured inherits
    the gain-case residual above (a graph that later gains vector-bearing nodes is
    not re-measured until a restart). It is stated here because the marker is what
    makes that state visible: an operator who sees ``trivial`` on a label they are
    about to populate should not read the verdict as a backfill certificate.

    ⚠️ ``reason`` is the one-line account for the trace/log, never a substitute
    for the counts.

    ⛔ ``trivial`` IS THE NON-VACUITY MARKER, and it exists because
    ``record_vectors >= graph_vectors`` has a degenerate TRUE (#13798): ``0 >= 0``
    holds for a label that holds nothing in EITHER store, so an unseeded deployment
    reported the SAME ``verified`` as a fully backfilled one — and *"the record
    caught up"* became a finding the count never established
    (`tools/claim_dense_leg_13732.py` hit it first: an unseeded population PASSES
    the gate, and WHICH leg then serves it depends on the label — for the two the
    contract retired (``MIRROR_RETIRED_LABELS``: ``object``/``subject``) the
    record's sealed-empty arm answers ``mechanism=pgvector, reason=empty_results,
    degraded=False``, the SAME token a backfilled label's empty read records, so
    nothing said WHICH; for every other gated label the empty record answer FALLS
    THROUGH to the graph, which records ``mechanism=scan_fallback,
    reason=no_embeddings, degraded=True``). So the
    two-zero case is reported **``verified=True, trivial=True``** — the RELATION
    holds, the EVIDENCE does not — while every other satisfied count is
    ``verified=True, trivial=False``. A gate that compares two things needs a
    non-vacuity witness; this field is that witness, defaulted and additive so no
    consumer's verdict moves.

    ⛔ ADDITIVE ON PURPOSE, and the reason is not politeness: the two-zero state is
    a REAL state this gate must keep serving. With nothing in either store the two
    stores answer identically, so refusing it would change deployment behaviour for
    a harmless state (`#13798`), and the consumer that must refuse — a MEASUREMENT —
    already does, on its own terms. What changes here is that the state is
    TELLABLE: a consumer that may not read a vacuous pass as evidence asks
    ``verdict.verified and not verdict.trivial``.

    The invariant is **``trivial`` ⇒ ``verified``** — three reachable states, not
    four: SUBSTANTIVE (verified, not trivial), TRIVIAL (verified, trivial) and
    UNVERIFIED (not verified, never trivial, because one side being unmeasurable is
    ``None`` and never ``0``). It is enforced at this module's ONE construction site
    (:func:`coverage`) and the dataclass does not police a hand-built verdict — a
    direct ``Coverage(verified=False, trivial=True)`` is nonsense this type does not
    raise on, and no in-tree site builds one. The unmeasurable arms are pinned NOT
    to be swallowed by the marker.
    """

    label: str
    verified: bool
    record_vectors: int | None
    graph_vectors: int | None
    reason: str
    #: Did ``verified`` come from a comparison with nothing on either side?
    #: ``0 >= 0`` is arithmetically true and evidentially empty (#13798).
    trivial: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "verified": self.verified,
            "record_vectors": self.record_vectors,
            "graph_vectors": self.graph_vectors,
            "reason": self.reason,
            "trivial": self.trivial,
        }


#: The labels this gate decides for: EVERY label the record serves.
#:
#: ⛔ IT IS NOT {object, subject}, and the earlier two-label cut was wrong for the
#: reason the gate exists. The gate is not `#7845`-specific: since the arm became
#: the DEFAULT (#13610) the record is the dense leg's first source for every label
#: in :data:`LABEL_SERVED`, and the record is a journal fold with **no backfill**
#: (`ARMING_ENV`'s hazard, `#11660` P1). So the question "which labels can be
#: served short?" has one answer — all seven — and gating only the two the graph
#: DERIVES would leave `point` (the primary retrieval label), `operator`, `event`
#: and `document` answered from a possibly-short record with the trace reporting
#: ``mechanism=pgvector, reason=ok, degraded=False``. That is `#5090` Q2 verbatim.
#:
#: The old justification ("only object/subject are derived in BOTH stores") is
#: also false on the tree: `_upsert_event` and `_upsert_document` derive their
#: graph vector with `derived_embedding.encode` exactly as the two folds do
#: (measured: `projection/entities.py:5524`, `:5905`). Gating a label costs it a
#: count and DECLINES it to the graph while the count is short — the graph branch
#: is complete precisely because :func:`mirror_required` keeps writing it — so the
#: wide set is the safe direction, and the narrow one is the silent one.
#:
#: ⛔ THE WRITE HALF IS NOW EVERY WRITER OF A COVERAGE-GATED LABEL (#13626). Option
#: 2's transitional double-storage was produced by the READ gating a label before the
#: WRITES did, and it is over: the folds (`_upsert_subject`, `_upsert_object`,
#: `_upsert_event`, `_upsert_document`, `_upsert_source`, `_event_plain_merge`) and the
#: writers outside them (`sdk::_update_entity`, `sdk::_event_raw_write_door`,
#: `sdk::_session_event_write`, `sdk::_embedding_repair_attempt`, `sdk::_ingest_corpus`,
#: `session_indexer::main`, `hosted_backup::restore_graph`) each ask this same predicate
#: before they store `embedding`. A single ungated writer would re-add the vector on its
#: next call and make :mod:`tools.strip_graph_entity_vectors`'s strip pointless — which
#: is why that tool's census, not this comment, is the authority on whether a label may be
#: stripped: it reads every declared writer's own source and refuses a label while one of
#: them still stores unconditionally.
#: ⚠️ AND THE CONTRACT IS NARROWER STILL — :data:`MIRROR_RETIRED_LABELS`, the next
#: declaration. This set answers "may the record decline to the graph"; the
#: no-fallback arm asks the stronger question and must not be read off this one.
COVERAGE_GATED_LABELS: frozenset[str] = frozenset(LABEL_SERVED)

#: The labels whose GRAPH copy the folds actually STOP writing once coverage
#: verifies — and therefore the only labels the read's NO-FALLBACK arm may cover.
#:
#: ⛔ WHY THIS IS A SECOND, NARROWER SET, and what conflating the two costs
#: (`#13617` review F1). :data:`COVERAGE_GATED_LABELS` above is correctly WIDE:
#: while the count is short the graph is a complete copy, so declining to it loses
#: nothing. The CONTRACT claims something stronger — *the graph copy has been
#: FROZEN since coverage verified, so a graph answer would be a SMALLER cohort
#: presented as the answer* (:class:`RecordVectorWithoutFallback`) — and that
#: premise is produced by exactly ONE thing: the writer consulting
#: :func:`mirror_required` before it stores. `#13626` wired that for every writer of
#: `object`, `subject`, `event`, `document` and `source`, so those five are here; a
#: `:Point`'s vector is RECORD TRUTH (`#5004`) and its JOURNAL FOLD never stops writing,
#: and `operator` (a `:Point` subset, `#13630`) has no fold of its own — so the dense leg
#: keeps the graph as a named fallback on `point`, the primary retrieval label, exactly as
#: `main` answered (`#13617` review F1). ⛔ `#13971` retires the STORED `:Point` vectors and
#: gates the two writers that place a redundant copy (`sdk::_update_entity` and
#: `hosted_backup.restore_graph`), and it deliberately does NOT gate the journal fold — and
#: since `#14552` the OTHER two declared `:Point` writers ask too, PER ROW but in two
#: different shapes (conflating them is how a lane concludes the CAPTURE is protected by a
#: per-turn record read, which it is NOT): the CAPTURE answers `mirror_required("point")` per
#: row on the lane where `record_writer.record_holds_turns(...)` — a DEPLOYMENT predicate —
#: says the record is expected to hold the turns, and RE-ATTACHES the vector per turn for any
#: turn the record then REFUSES; the PASS-1B snapshot restore is the one that asks the RECORD
#: per ID (`record_read.point_vector_keys` — does it SERVE a vector for THIS id). So
#: `tools/strip_graph_entity_vectors.py`'s census no longer refuses `:Point` on its writers.
#: This set still stays without `point`, which
#: `test_13610_graph_vector_copy.py::
#: test_a_verified_label_whose_fold_still_writes_the_graph_keeps_the_fallback` pins.
#:
#: ⛔ AND THE SET NOW COVERS BOTH HALVES OF `:Source` (`document` AND `source`), which
#: is not a re-cut of the union rule: each half is written by its own fold (`_upsert_document`
#: / `_upsert_source`), and BOTH ask BOTH types — one `:Source` vector serves both
#: readings, so either KEEP keeps it and only an agreeing stop retires it. ⛔ THAT STOP IS
#: A PROPERTY OF THE LABEL, not of one `entity_type`, so this set alone does not decide the
#: read's no-fallback arm — :func:`label_frozen` is the conjunct that does (`#13854` review).
#:
#: ⛔ THE MEMBERSHIP IS PINNED AGAINST THE FOLDS THEMSELVES rather than restated
#: here: `tests/test_13610_graph_vector_copy.py::
#: test_the_no_fallback_arm_covers_exactly_the_labels_the_folds_stop_writing`
#: parses `projection/entities.py` for every write-gate call site — the
#: `_derived_mirror_required(<label>)` folds AND a direct
#: `record_vector.mirror_required(<label>)` (the helper's own delegation of its
#: parameter is the one non-literal call, and it is exempted by name) — so wiring
#: a third fold WIDENS this set by test failure rather than
#: leaving that label with a fallback it no longer has — or, in the other
#: direction, silently taking away a fallback it still has.
MIRROR_RETIRED_LABELS: frozenset[str] = frozenset(
    {"object", "subject", "event", "document", "source"})

#: How long one tenant's UNVERIFIED coverage verdict is trusted (seconds).
#:
#: Both verdicts are cached, and they are cached differently on purpose:
#:
#: * an UNVERIFIED verdict expires after this window, so a deployment that has just
#:   backfilled starts being served from the record within 30 s of catching up —
#:   and until then the graph branch answers, which is CORRECT (the mirror is still
#:   written). A stale negative costs latency, never a row;
#: * a VERIFIED verdict NEVER expires (see :func:`_cached_coverage`): the contract
#:   is one-way, and re-taking it would let a transient read error hand the next
#:   read a FROZEN graph copy as if it were whole.
#:
#: ⛔ The window bounds the CACHE, never the measurement: the two aggregates are
#: taken on a MISS only, and the graph side's count is the caller's supplier asked
#: at that moment — a dense read on a cached verdict takes no count at all.
COVERAGE_TTL_SECONDS = 30.0

#: `(dsn fingerprint, org, graph, label) -> (checked_at, Coverage)`.
_COVERAGE: dict[tuple[str, str, str, str], tuple[float, Coverage]] = {}
#: `(dsn fingerprint, org, graph) -> monotonic checked_at` for persisted-table
#: hydration so a missing/unreachable `public.record_vector_coverage` table or
#: unverified tenant costs at most one read per `COVERAGE_TTL_SECONDS`.
_PERSISTED_CHECKED: dict[tuple[str, str, str], float] = {}
_COVERAGE_LOCK = threading.Lock()

#: Persisted coverage contract table and SQL (#13632).
COVERAGE_CONTRACT_TABLE = "record_vector_coverage"
#: Bounded sample size for identity-aware membership checks (#13632 Part 3).
COVERAGE_SAMPLE_LIMIT = 256
COVERAGE_LOAD_SQL = (
    "SELECT label, record_vectors, graph_vectors, trivial, reason "
    "FROM public.record_vector_coverage "
    "WHERE org_id = %s AND graph_id = %s"
)
COVERAGE_UPSERT_SQL = (
    "INSERT INTO public.record_vector_coverage "
    "(org_id, graph_id, label, record_vectors, graph_vectors, trivial, reason, "
    "verified_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now()) "
    "ON CONFLICT (org_id, graph_id, label) DO UPDATE SET "
    "record_vectors = GREATEST(public.record_vector_coverage.record_vectors, "
    "EXCLUDED.record_vectors), "
    "graph_vectors = EXCLUDED.graph_vectors, "
    "trivial = EXCLUDED.trivial, "
    "reason = EXCLUDED.reason, "
    "updated_at = now()"
)


def reset_coverage_cache() -> None:
    """Forget every coverage verdict — for tests, and for an operator who has
    just finished a backfill and does not want to wait out the TTL.

    ⚠️ In production a restart re-hydrates substantive verified verdicts from
    ``public.record_vector_coverage`` (#13632); this clears the process-local
    caches only."""
    with _COVERAGE_LOCK:
        _COVERAGE.clear()
        _PERSISTED_CHECKED.clear()


def _open_coverage_connection(record_dsn: str | None, *,
                              timeout_ms: int | None = None) -> Any:
    """Open a tightly bounded connection for persisted coverage I/O (#13632).

    Note: ``statement_timeout_ms`` bounds the SQL statement; if Postgres is
    unreachable on a cold-cache write miss, the pooled connect still pays
    ``record_writer.CONNECT_TIMEOUT_SECONDS`` (10 s) once per
    ``COVERAGE_TTL_SECONDS`` before ``_PERSISTED_CHECKED`` suppresses retries.
    """
    from .record_serve import open_record

    stmt_ms = (None if timeout_ms is None
               else record_statement_ms(timeout_ms, statements=2))
    bound = 1000 if stmt_ms is None else min(1000, stmt_ms)
    try:
        return open_record(record_dsn, statement_timeout_ms=bound)
    except TypeError:
        return open_record(record_dsn)


def _hydrate_persisted_coverage(scope: _Scope, record_dsn: str | None, *,
                                timeout_ms: int | None = None,
                                now: float | None = None) -> bool:
    """Batch-load all substantive persisted verdicts for ``scope`` (#13632).

    Fail-soft with a ``COVERAGE_TTL_SECONDS`` negative-miss TTL so write paths
    and cold workers never hammer Postgres when no row exists or before the
    migration is applied. Strict 5-tuple row validation prevents fake test
    cursors holding kNN 3-tuples from polluting ``_COVERAGE``.
    """
    from .record_writer import dsn_fingerprint
    from .record_writer import record_dsn as _resolve

    try:
        dsn = _resolve(record_dsn) or ""
    except Exception:  # noqa: BLE001, RUF100 — unresolvable DSN is unmeasured
        return False
    if not dsn:
        return False
    fp = dsn_fingerprint(dsn)
    scope_key = (fp, scope.org_id, scope.graph_id)
    now_ts = time.monotonic() if now is None else now
    with _COVERAGE_LOCK:
        last = _PERSISTED_CHECKED.get(scope_key)
        if last is not None and 0.0 <= (now_ts - last) <= COVERAGE_TTL_SECONDS:
            return False
        _PERSISTED_CHECKED[scope_key] = now_ts

    conn = None
    cur = None
    try:
        from .record_projection import scope_connection

        conn = _open_coverage_connection(record_dsn, timeout_ms=timeout_ms)
        cur = scope_connection(conn, scope.org_id)
        cur.execute(COVERAGE_LOAD_SQL, (scope.org_id, scope.graph_id))
        rows = cur.fetchall() or ()
    except Exception:  # noqa: BLE001, RUF100 — fail soft when table absent/unreachable
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: could not hydrate persisted coverage for %s/%s",
            scope.org_id, scope.graph_id, exc_info=True)
        return False
    finally:
        if cur is not None:
            with contextlib.suppress(Exception):
                cur.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    hydrated = False
    with _COVERAGE_LOCK:
        for row in rows:
            if not (isinstance(row, (tuple, list)) and len(row) == 5):
                continue
            lbl, rv, gv, triv, rsn = row
            if lbl not in COVERAGE_GATED_LABELS:
                continue
            if (not isinstance(rv, int) or isinstance(rv, bool) or rv < 0
                    or not isinstance(gv, int) or isinstance(gv, bool) or gv < 0
                    or not isinstance(triv, bool) or not isinstance(rsn, str)):
                continue
            # Never promote a vacuous 0/0 verdict to a persisted contract.
            if triv:
                continue
            verdict = Coverage(
                label=lbl,
                verified=True,
                record_vectors=rv,
                graph_vectors=gv,
                reason=rsn or (
                    f"persisted coverage contract measured {rv} vector(s) in "
                    f"the record for {lbl} against {gv} in the graph"),
                trivial=False,
            )
            _COVERAGE[(fp, scope.org_id, scope.graph_id, lbl)] = (now_ts, verdict)
            hydrated = True
    return hydrated


def _persist_coverage(scope: _Scope, verdict: Coverage,
                      record_dsn: str | None, *,
                      timeout_ms: int | None = None) -> bool:
    """Upsert a substantive verified verdict into ``public.record_vector_coverage``."""
    if not (verdict.verified and not verdict.trivial
            and verdict.record_vectors is not None
            and verdict.graph_vectors is not None):
        return False
    conn = None
    cur = None
    try:
        from .record_projection import scope_connection

        conn = _open_coverage_connection(record_dsn, timeout_ms=timeout_ms)
        cur = scope_connection(conn, scope.org_id)
        cur.execute(
            COVERAGE_UPSERT_SQL,
            (scope.org_id, scope.graph_id, verdict.label,
             int(verdict.record_vectors), int(verdict.graph_vectors),
             False, verdict.reason),
        )
        if hasattr(conn, "commit"):
            conn.commit()
        return True
    except Exception:  # noqa: BLE001, RUF100 — fail soft if table absent/readonly
        if conn is not None and hasattr(conn, "rollback"):
            with contextlib.suppress(Exception):
                conn.rollback()
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: could not persist coverage for %s/%s/%s",
            scope.org_id, scope.graph_id, verdict.label, exc_info=True)
        return False
    finally:
        if cur is not None:
            with contextlib.suppress(Exception):
                cur.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _safe_vector_ids(
    graph_vector_ids: Callable[[str, int], Sequence[str] | None],
    entity_type: str,
    limit: int = COVERAGE_SAMPLE_LIMIT,
) -> list[str] | None:
    """Sample vector-bearing graph IDs; ``None`` on error or any unkeyed node."""
    try:
        raw = graph_vector_ids(entity_type, int(limit))
    except Exception:  # noqa: BLE001, RUF100 — unmeasurable fails closed
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: graph vector id sample for `%s` raised — "
            "coverage stays unverified", entity_type, exc_info=True)
        return None
    if raw is None:
        return None
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            # Unkeyed vector-bearing graph node cannot be matched in Postgres.
            return None
        if item not in seen:
            seen.add(item)
            out.append(item)
            if len(out) >= int(limit):
                break
    return out


def _record_missing_vector_ids(
    label: str,
    scope: _Scope,
    sample_ids: Sequence[str],
    *,
    record_dsn: str | None,
    timeout_ms: int | None,
) -> list[str] | None:
    """Return sampled graph IDs lacking a usable record vector (PK anti-join)."""
    if not sample_ids:
        return []
    table, _id_column, kind_filter = LABEL_SERVED[label][:3]
    conn = None
    cur = None
    try:
        from .record_projection import scope_connection
        from .record_serve import open_record

        conn = (open_record(record_dsn) if timeout_ms is None
                else open_record(
                    record_dsn,
                    statement_timeout_ms=record_statement_ms(timeout_ms, statements=2)))
        cur = scope_connection(conn, scope.org_id)
        kind_clause = f" AND {kind_filter}" if kind_filter else ""
        sql = (
            "SELECT g.id "
            "FROM unnest(%s::text[]) AS g(id) "
            "WHERE NOT EXISTS ("
            f"  SELECT 1 FROM public.{table} AS t "
            "  WHERE t.org_id = %s AND t.graph_id = %s "
            "    AND t.node_key = g.id "
            "    AND t.embedding_vec IS NOT NULL"
            f"{kind_clause}"
            ")"
        )
        cur.execute(sql, (list(sample_ids), scope.org_id, scope.graph_id))
        rows = cur.fetchall() or ()
        return [str(r[0]) for r in rows if r and isinstance(r[0], str)]
    except Exception:  # noqa: BLE001, RUF100 — unmeasurable fails closed
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: identity membership check for `%s` failed — "
            "coverage stays unverified", label, exc_info=True)
        return None
    finally:
        if cur is not None:
            with contextlib.suppress(Exception):
                cur.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _coverage_key(label: str, scope: _Scope,
                  record_dsn: str | None) -> tuple[str, str, str, str] | None:
    """The cache key, or ``None`` when the DSN cannot be resolved.

    Keyed by the DSN's FINGERPRINT, never by value (#2903/#2796): this dict is
    process-global and a raw DSN is secret material — the same rule
    :func:`_readiness_key` follows.
    """
    from .record_writer import dsn_fingerprint
    from .record_writer import record_dsn as _resolve

    try:
        dsn = _resolve(record_dsn) or ""
    except Exception:  # noqa: BLE001, RUF100 — an unreadable DSN is "unmeasured"
        return None
    return (dsn_fingerprint(dsn) if dsn else "", scope.org_id,
            scope.graph_id, label)


def _cached_coverage(label: str, scope: _Scope,
                     record_dsn: str | None) -> Coverage | None:
    key = _coverage_key(label, scope, record_dsn)
    if key is None:
        return None
    with _COVERAGE_LOCK:
        entry = _COVERAGE.get(key)
    if entry is None:
        return None
    checked_at, verdict = entry
    if (time.monotonic() - checked_at) > COVERAGE_TTL_SECONDS and not verdict.verified:
        # An UNVERIFIED verdict simply expires — it costs one count to re-take and
        # the graph branch answered correctly meanwhile. A VERIFIED one does not:
        # the contract is one-way (see `Coverage`'s docstring on why the count can
        # only grow once the mirror is off), and expiring it would let a transient
        # read error hand the next read a FROZEN graph copy as if it were whole.
        return None
    return verdict


def coverage(label: str, scope: _Scope, *, graph_vectors: int | None = None,
             graph_population: Callable[[str], int | None] | None = None,
             graph_vector_ids: Callable[[str, int], Sequence[str] | None] | None = None,
             record_dsn: str | None = None,
             timeout_ms: int | None = None,
             now: float | None = None) -> Coverage:
    """Take (or reuse) this tenant's coverage verdict for ``label`` (#13610).

    ``graph_population`` is the caller's own SUPPLIER — a callable answering the
    number of nodes of ``label`` that carry an `embedding` ON THIS GRAPH (the graph
    is the tenant's, so no further scoping is needed), because only the caller
    holds a graph handle — and it is asked **on a cache MISS only**. ⛔ That
    placement is the whole cost model: called from the read path BEFORE this
    function, the supplier's `MATCH (n:{label}) … count(n)` is a full-label
    aggregate on EVERY dense read, which is the #13108 cost class and would be
    paid even after the contract, when the answer cannot change (#13610 review:
    measured 3 reads -> 3 graph counts with `coverage` called afterwards). Handed
    in as a callable, a read on a cached verdict takes NO count at all.

    ``graph_vectors`` is the same measurement supplied already taken; either form
    is accepted, and ``None`` from both (unmeasurable) is NOT a verdict: the answer
    is unverified, which keeps the graph branch and the graph write.

    One statement: the record's vector-bearing rows for the label, over the whole
    table (no status fold) EXCEPT the label's own KIND predicate (#13630 —
    `kind_filter` is applied
    for `operator`/`source`/`document` and is `""` for the other four, exactly as
    :func:`_record_vector_count` does it and as :func:`vector_search` serves it), so
    it is comparable with the graph's count for the SAME population — and the graph side
    is kind-narrowed too since `#14560` (:data:`GRAPH_KIND_FILTER`, applied by
    `projection._label_vector_count`), because a one-sided predicate is not a harder
    comparison, it is an unsatisfiable one: `operator`'s numerator is the operator slice
    while its parent label's whole vector-bearing population was the denominator.
    That is cheaper than :func:`vector_search`'s arm by design —
    the verification must not cost as much as the read it gates — and it is the
    COUNT the pattern asks for rather than a row-by-row diff, because the question
    is *"does the record hold as many vectors as the graph serves?"* and not
    *"are the two sets equal"* (`#11395`'s step 2 is a coverage claim; the two
    stores' vectors are the same function of the same datum, pinned by
    `tests/test_13220_record_label_embeddings.py`).

    ⛔ A SATISFIED COUNT FROM TWO ZEROES IS MARKED ``trivial`` (#13798), because
    ``0 >= 0`` is a vacuous pass: an unseeded population satisfies this gate just as
    a backfilled one does, and before the marker both read as ``verified=True``. The
    verdict still comes back VERIFIED — refusing would change deployment behaviour
    for a state where the two stores answer identically — but the reason and
    :attr:`Coverage.trivial` now say the evidence was two zeroes, so *"the record
    caught up"* is not a reading this count can be given by mistake.
    """
    cached = _cached_coverage(label, scope, record_dsn)
    if cached is not None:
        # BOTH verdicts are served from the cache while it is valid (a verified one
        # forever — see `_cached_coverage`). Serving only the verified one made the
        # unverified state pay the record's aggregate on EVERY read, which is the
        # state every deployment starts in.
        return cached
    if _hydrate_persisted_coverage(scope, record_dsn, timeout_ms=timeout_ms, now=now):
        cached = _cached_coverage(label, scope, record_dsn)
        if cached is not None:
            return cached
    identity_checked = False
    if graph_population is not None:
        graph_vectors = _safe_population(graph_population, label)
    if graph_vectors is None:
        verdict = Coverage(label=label, verified=False, record_vectors=None,
                           graph_vectors=None,
                           reason="the graph's vector count could not be measured")
    else:
        at_least = max(int(graph_vectors), 1) if timeout_ms is not None else None
        record_vectors = _record_vector_count(
            label, scope, record_dsn=record_dsn, timeout_ms=timeout_ms,
            at_least=at_least)
        if record_vectors is None:
            verdict = Coverage(label=label, verified=False, record_vectors=None,
                               graph_vectors=graph_vectors,
                               reason="the record's vector count could not be measured")
        else:
            verified = record_vectors >= graph_vectors
            # ⛔ 0 >= 0 IS TRUE, AND IT IS NOT EVIDENCE (#13798). The comparison is
            # kept — with nothing in either store the two stores answer
            # identically, so there is nothing here to refuse — and the vacuity is
            # MARKED instead, so "verified because both sides are zero" cannot be
            # read as "the record caught up". Both sides zero is the only way to
            # reach it: a zero record against a non-zero graph is a genuine
            # shortfall, and an unmeasurable side is ``None`` above, never ``0``.
            trivial = verified and record_vectors == 0 and graph_vectors == 0
            # ⛔ THE COUNT IS A MEASUREMENT, AND THE PROSE SAYS SO (#13812 review P2).
            # `reason` outlives the instant it describes: a VERIFIED verdict is
            # served from `_cached_coverage` stickily for the life of the process
            # (`#13799`), and an UNVERIFIED one for `COVERAGE_TTL_SECONDS`. Every
            # consumer renders this string LATER — the TRIVIALLY trace line, the
            # unverified DECLINE line and its `RecordVectorDeclined` text,
            # `tools/claim_dense_leg_13732.py`'s `coverage_unverified` refusal (which
            # lands in that run's artifact and on stderr), and
            # `Coverage.as_dict()`, which a caller may render — so a present-tense
            # "the record holds N, the graph serves M" is read as a
            # claim about NOW while the read answering with it may return rows the
            # count never saw (the normal fresh-tenant lifecycle: measure 0/0,
            # then write). Past tense plus "measured" dates the number, which is
            # what the TRIVIALLY trace's own measurement-time framing
            # (`searcher()`'s `if verdict.trivial` block) already promises.
            bounded = at_least is not None and record_vectors >= at_least
            count_phrase = f"at least {record_vectors}" if bounded else str(record_vectors)
            reason = (f"the count measured {count_phrase} vector(s) in the "
                      f"record for {label} against {graph_vectors} in the graph")
            if graph_kind_filter(label):
                # ⛔ `operator` IS NOT A GAP TO BACKFILL, AND BOTH COUNTS SAY SO
                # (`#14560`, measured). Operators store no content (`#548`), so a
                # `create_operator` Point carries NO vector in EITHER store; the only
                # operator shape that has one is a HYBRID (`create_point(op_type=…)`),
                # which journals its vector on the same write, so its record row is
                # filled at write time and no copy is owed.
                #
                # ⛔ THE BOTH-ZERO ARM IS THE ONLY ONE THAT MAY SAY "nothing to copy"
                # (review finding, reproduced): `graph_vectors == 0` alone is ALSO the
                # post-strip steady state — a record holding this slice's vectors (the
                # production row cohort is 17,899) against a graph holding none — and a
                # clause claiming "no vector in either store" over a line that reads
                # "measured 17899 … against 0" falsifies itself in the one place an
                # operator reads after a strip.
                if graph_vectors == 0 and record_vectors == 0:
                    reason += (
                        " — NOTHING TO COPY: this slice carries no vector in either "
                        "store, because an operator stores no content to embed (#548) "
                        "and the only operator shape that has a vector (a hybrid "
                        "`create_point(op_type=…)`) journals it on the same write, so "
                        "its record row is filled at write time")
                elif record_vectors < graph_vectors:
                    reason += (
                        " — the graph holds this slice's vectors and the record does "
                        "not: copy them with `tools/entity_vector_backfill.py "
                        "--label Point`, whose population is the whole `:Point` label "
                        "and therefore already addresses this slice")
            if trivial:
                reason += (
                    " — BOTH SIDES ARE EMPTY, so this verification is TRIVIAL: the "
                    "count compared two zeroes and did not show the record holds "
                    "anything")
            if (verified and not trivial and graph_vectors > 0
                    and graph_vector_ids is not None):
                sample = _safe_vector_ids(
                    graph_vector_ids, label, COVERAGE_SAMPLE_LIMIT)
                if sample is None or not sample:
                    verified = False
                    reason += (
                        " — identity check failed: graph vector ids could not "
                        "be sampled or included an unkeyed node")
                else:
                    missing = _record_missing_vector_ids(
                        label, scope, sample,
                        record_dsn=record_dsn, timeout_ms=timeout_ms)
                    if missing is None:
                        verified = False
                        reason += (
                            " — identity check failed: record membership could "
                            "not be measured")
                    elif missing:
                        verified = False
                        reason += (
                            f" — identity check failed: {len(missing)} of "
                            f"{len(sample)} sampled graph vector id(s) missing "
                            f"from record (e.g. {missing[0]!r})")
                    else:
                        identity_checked = True
            elif verified and not trivial and graph_vectors == 0:
                # No graph vector-bearing nodes exist to mismatch by id.
                identity_checked = True
            verdict = Coverage(
                label=label, verified=verified, record_vectors=record_vectors,
                graph_vectors=graph_vectors, reason=reason, trivial=trivial)
    key = _coverage_key(label, scope, record_dsn)
    if key is not None:
        # ⛔ A VERIFIED VERDICT IS STICKY — both in memory and (when persisted
        # below) in `public.record_vector_coverage` (#13632). Restarting or
        # calling `reset_coverage_cache()` re-hydrates a persisted substantive
        # row rather than re-measuring it; invalidating a persisted contract
        # row requires a privileged DELETE from `public.record_vector_coverage`
        # (the app role holds SELECT/INSERT/UPDATE only).
        with _COVERAGE_LOCK:
            _COVERAGE[key] = (time.monotonic() if now is None else now, verdict)
    # Persist only when identity was actually proved (or graph_vectors == 0 so
    # no graph id exists to mismatch): aggregate-only callers must never persist
    # a verified row that could hide a cardinality-preserving mismatch.
    if verdict.verified and not verdict.trivial and identity_checked:
        _persist_coverage(scope, verdict, record_dsn, timeout_ms=timeout_ms)
    return verdict


def _record_vector_count(label: str, scope: _Scope, *,
                         record_dsn: str | None,
                         timeout_ms: int | None,
                         at_least: int | None = None) -> int | None:
    """How many rows of ``label`` carry a usable record vector? One aggregate.

    ``at_least`` caps the aggregate with ``LIMIT max(at_least, 1)`` (#17203) so
    latency-bounded request reads (``timeout_ms is not None``) prove
    ``record_vectors >= graph_vectors`` and distinguish empty ``0/0`` from
    non-empty ``>=1 / 0`` without scanning the entire table inside the read
    budget (measured on ``live-v4``: ``2.1s -> 36.8 ms`` object,
    ``0.7s -> 13.1 ms`` event, ``5.1s -> 16.0 ms`` point). Offline/CLI callers
    passing ``timeout_ms=None`` (e.g. ``tools/claim_dense_leg_13732.py``) pass
    ``at_least=None`` and keep the exact full count.

    ``None`` for every failure, never ``0``: a count that could not be taken is
    not evidence of an empty table, and reporting it as one would be the exact
    "an absence is not a verdict" error this module's readers exist to avoid.

    ⛔ THE KIND PREDICATE IS APPLIED (#13630). `operator` ⊂ `public.point` and
    `document` ⊂ `public.source`, and the SERVE applies `LABEL_SERVED[label][2]`
    (`if kind_filter: where.append(kind_filter)` in :func:`vector_search`) — so a
    numerator taken over the whole table would let a record holding only plain
    points verify `operator` on a SURPLUS of plain points, and the record's
    kind-filtered answer would hold zero rows of that kind while the COUNT called the
    label covered (the graph answers the read, `search_engine.py:4179`, so nothing on
    the record leg reports its shortfall). For `document`/`source` the graph
    DENOMINATOR is still the whole `:Source` label — the graph's kind discriminator is
    `documentKind` and no declaration narrows it yet — so the comparison there is not
    merely HARDER to pass: it is UNREACHABLE whenever the other kind carries an
    embedding, because one `public.source` table splits into two labels while the
    graph's `:Source` label holds BOTH kinds and the denominator counts all of it.
    ⛔ `operator` IS NO LONGER IN THAT POSITION: it was, until `#14560` gave it a
    kind-aware denominator too (`GRAPH_KIND_FILTER`), and that correction is what lets
    `:Point`'s strip gate open at all.

    ⛔ SO THE TRANSITION IS NOT AUTOMATIC FOR THOSE TWO, and that is stated rather
    than implied: a deployment whose only shortfall is the other kind's rows stays
    UNVERIFIED and keeps double-storing that label until an operator acts (or
    `document`/`source` get the same one-line declaration — the graph CAN answer a
    kind-aware count; it is simply not asked to yet). The cost is
    a longer double-storage and never a short answer, which is the direction this
    gate is allowed to fail in (`#13610` review; `Coverage`'s docstring carries the
    same residual).
    """
    table, _id_column, kind_filter = LABEL_SERVED[label][:3]
    try:
        from .record_projection import scope_connection
        from .record_serve import open_record

        conn = (open_record(record_dsn) if timeout_ms is None
                else open_record(
                    record_dsn,
                    # One aggregate statement + one graph reserve share (#11691):
                    # avoids needlessly clipping a one-shot startup coverage check
                    # to 1/3 (167ms) while still leaving half the budget for fallback.
                    statement_timeout_ms=record_statement_ms(timeout_ms, statements=2)))
    except Exception:  # noqa: BLE001, RUF100 — unmeasurable, not zero
        return None
    try:
        cur = scope_connection(conn, scope.org_id)
        try:
            where_sql = (
                f"FROM public.{table} AS t "
                "WHERE t.org_id = %s AND t.graph_id = %s "
                "  AND t.embedding_vec IS NOT NULL")
            if kind_filter:
                # Verbatim, exactly as :func:`vector_search` appends it: the
                # predicates are written against the unqualified columns of the
                # one table in the statement (`document_kind IS NULL`,
                # `(is_operator IS TRUE OR op_type IS NOT NULL)`).
                where_sql += f" AND {kind_filter}"
            if at_least is not None:
                cap = max(1, int(at_least))
                sql = (
                    f"SELECT count(*) FROM "
                    f"(SELECT 1 {where_sql} LIMIT %s) AS _cov_bound"
                )
                params: tuple[Any, ...] = (scope.org_id, scope.graph_id, cap)
            else:
                sql = f"SELECT count(*) {where_sql}"
                params = (scope.org_id, scope.graph_id)
            cur.execute(sql, params)
            row = cur.fetchone()
            return int(row[0]) if row else None
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    except Exception:  # noqa: BLE001, RUF100 — unmeasurable, not zero
        return None
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def arm_is_explicit() -> bool:
    """Did this deployment SPELL the arm, or is it the default? (#13631)

    `#13610` made :data:`ARMING_DEFAULT` true, so an unset switch is ARMED. That is
    the right answer for the READ (the coverage gate decides per label what the
    record may answer), but it is the WRONG answer for the in-graph index
    RETIREMENT: at setup time no coverage exists, every served label is declining to
    the graph, and dropping the index would take it off the leg that is answering —
    `#4997`'s defect with its alarm downgraded.

    So the drop asks this instead: an explicit truthy :data:`ARMING_ENV` is the
    operator's statement that the record is expected to serve the dense read. A
    default-armed deployment keeps its index (and `#4997`'s WARNING) until someone
    says otherwise. ⚠️ NOT `cutover_armed()` — that answers "may the record answer",
    which is true by default and is the fact this function exists to distinguish.

    A malformed value answers ``False`` (`env_flag`'s typo rule): a typo'd arm is
    not an operator statement, and the safe direction here is keeping the index.
    """
    try:
        from .env_truthy import env_flag

        return bool(env_flag(ARMING_ENV, False))
    except Exception:  # noqa: BLE001, RUF100 — unreadable is not "explicit"
        return False


def coverage_verified(label: str, scope: _Scope | tuple[str, str] | None = None,
                      record_dsn: str | None = None) -> bool:
    """Is this label's coverage VERIFIED for ``scope``? Read-only, CACHE-ONLY.

    ⛔ **IT IS A VIEW, NOT A DECISION — do not decide anything from it.** It answers only
    "was a verified verdict already taken for this (dsn, tenant, label)", and it applies
    NONE of :func:`mirror_verdict`'s two DECISION gates: `COVERAGE_GATED_LABELS` (does the
    record even serve this label?) and :func:`cutover_armed` (is the arm still on?). Those
    are the two that can make a cached ``verified`` verdict survive into a permission it no
    longer licenses — a rolled-back deployment, or a label nobody gates — so a caller that
    reads this as *the* predicate would act on exactly those two stale states. It DOES
    apply the tenant and record-leg resolution, conservatively
    (:func:`_declared_scope` returning ``None``, or an unresolvable DSN inside
    :func:`_coverage_key`, both answer ``False``), so it never answers ``True`` for a
    tenant or a record it could not scope.

    That is why the WRITE path asks :func:`mirror_required` — which is
    :func:`mirror_verdict`'s boolean — and why it is `mirror_verdict`'s cache-only arm that
    repeats this function's two-line body rather than calling it: the arm needs the
    verdict's ``reason`` too, and a second read of the cache to fetch it would be a second
    chance to disagree (`#13796`).

    ⛔ IT NEVER MEASURES, so it answers ``False`` for a process that has taken no verdict
    yet — correct for a WRITE (the mirror stays) and wrong for an operator tool that holds
    the handle and its own tenant. That caller must ask :func:`mirror_verdict` and pass a
    ``graph_population`` supplier (`#13796`).

    ``scope`` may be declared by a caller that holds its own tenant: no scope given means
    "resolve the ambient one", and :func:`_declared_scope` is the ONE resolver both doors
    use, so a declared tenant and a request's tenant cannot be read two ways.
    """
    resolved = _declared_scope(scope)
    if resolved is None:
        return False
    cached = _cached_coverage(label, resolved, record_dsn)
    return bool(cached is not None and cached.verified)


def label_frozen(entity_type: str, scope: _Scope | tuple[str, str] | None = None, *,
                 graph_population: Callable[[str], int | None] | None = None,
                 graph_vector_ids: Callable[[str, int], Sequence[str] | None] | None = None,
                 record_dsn: str | None = None,
                 timeout_ms: int | None = None) -> bool:
    """Has the GRAPH copy of ``entity_type``'s **LABEL** been frozen? (`#13854` review)

    The no-fallback arm (:class:`RecordVectorWithoutFallback`) claims something the
    per-type :func:`coverage` verdict cannot establish on its own: *the graph copy
    has been FROZEN since the contract, so a graph answer would be a SMALLER cohort
    presented as the answer*. That premise is produced by the WRITERS, and **a writer
    stops for a LABEL, not for an `entity_type`** — the four writers of `:Source`
    (`_upsert_document`, `_upsert_source`, `hosted_backup.restore_graph` and
    `sdk._update_entity`) each ask BOTH halves of the one shared node and store while
    EITHER answers KEEP, so the graph is only frozen once **every** type addressing
    the label has verified.

    ⛔ WHAT THIS FUNCTION EXISTS TO STOP. Reading the contract off the current type
    alone claimed a freeze the writers had not performed. `:Source` is served by two
    `entity_type`s (`LABEL_SERVED`: `document` is `document_kind IS NOT NULL`,
    `source` is `IS NULL`) against ONE graph label whose count has no kind predicate,
    so the two halves verify INDEPENDENTLY — and the ordinary deployment verifies one
    of them. In that state `contracted("document")` was ``True`` while the `:Source`
    copy was still being written by the `source`-KEEP arm (and the strip, which asks
    the same AND, had not run), so a record blip turned a COMPLETE graph answer into
    `RecordVectorWithoutFallback`: an availability regression on the default posture
    for the two types that share the label, in the one direction the contract must
    never take.

    The consequence is deliberately not a hard-coded exclusion. While the graph
    denominator is label-wide for `:Source`, `record_vectors >= graph_vectors` cannot be
    satisfied
    by both halves at once (:func:`_record_vector_count`: one `public.source` table
    splits into two kind-filtered numerators against the whole-label denominator), so
    this answers ``False`` for `:Source` — which is CORRECT, because that is exactly
    the state where a writer is still storing. A kind-aware denominator for that label,
    when one is declared, widens the answer without touching this rule — that is exactly
    what `#14560` did for `operator`, and it confirms the rule rather than perturbing
    it.

    Conservative in every unknown: an unmeasurable sibling answers unverified, which
    keeps the named fallback (the graph is complete while a writer still writes).
    """
    served = LABEL_SERVED[entity_type][0]
    for sibling, (sibling_served, *_rest) in LABEL_SERVED.items():
        if sibling_served != served:
            continue
        if not coverage(sibling, scope, graph_population=graph_population,
                        graph_vector_ids=graph_vector_ids,
                        record_dsn=record_dsn, timeout_ms=timeout_ms).verified:
            return False
    return True


def _declared_scope(scope: _Scope | tuple[str, str] | None) -> _Scope | None:
    """The scope a caller DECLARED, else the ambient one this process carries.

    ``None`` is "nobody declared one, so resolve it the way the request lanes do",
    never "no tenant": a caller that wants the ambient resolution omits the
    argument, and a caller that holds its own tenant passes it. That distinction is
    the whole reason this function exists — :func:`mirror_required`'s scope question
    is *"which tenant's record is this process talking about?"*, and an operator
    tool that declared its tenant on the command line must not be answered with the
    ambient `None` (see :func:`mirror_verdict`).

    A malformed declaration (a one-element tuple, a non-string, an empty string) is
    answered ``None`` — the same "half a tenant is refused" rule
    :func:`_resolve_scope` applies, because a mis-scoped read returns ZERO rows under
    RLS with no error (#10024).
    """
    if scope is None:
        return _resolve_scope()
    if isinstance(scope, _Scope):
        return scope
    if isinstance(scope, tuple) and len(scope) == 2:
        org_id, graph_id = scope
        if isinstance(org_id, str) and org_id and isinstance(graph_id, str) and graph_id:
            return _Scope(org_id=org_id, graph_id=graph_id)
    return None


def mirror_verdict(entity_type: str, *,
                   scope: _Scope | tuple[str, str] | None = None,
                   record_dsn: str | None = None,
                   graph_population: Callable[[str], int | None] | None = None,
                   graph_vectors: int | None = None,
                   graph_vector_ids: Callable[[str, int], Sequence[str] | None] | None = None,
                   require_substantive: bool = False) -> tuple[bool, str]:
    """``(mirror_required, reason)`` — the predicate AND the account behind it.

    :func:`mirror_required` is this function's first element; this is the one place
    the answer is decided, so the write path and an operator tool cannot hold two
    readings of one verdict.

    ⛔ WHY THE ACCOUNT IS PART OF THE ANSWER (#13796). The question *"may the graph copy
    be stripped?"* has an answer AND a reason, and they were only separable by
    re-deriving the gate's own internals — which is how a second predicate is born. A
    caller that must PRINT why (the stripper's plan, and its refusal when the record is
    short) reads the reason here instead, and the measured arm below names both counts.

    ⛔ THE TWO OPTIONAL DOORS, and why each is needed rather than convenient:

    * ``scope`` — a NON-REQUEST caller has no ambient tenant. The write folds run inside
      an SDK request that installs one (``use_record_tenant`` / ``_record_tenant``), but
      ``tools/strip_graph_entity_vectors.py`` is a fresh operator process: it declares
      ``--org-id``/``--graph-id`` on its command line and holds no ContextVar, so the
      ambient resolution answers *"no tenant"* forever and ``mirror_required`` answers
      ``True`` (keep the mirror) for EVERY label. That is #13796's second half: the gate
      was unsatisfiable from the only tool that runs it. A declared scope is the caller's
      own tenant, exactly as the SDK's carried tenant is the request's.
    * ``graph_population`` / ``graph_vectors`` — the denominator lives ON THE GRAPH and
      only a caller holding a handle can count it (#13610). Without one, the verdict is
      taken CACHE-ONLY (:func:`coverage_verified`), which is correct for a write fold —
      re-counting on every write would put a full-label aggregate behind each one — and
      wrong for an operator tool that runs once and holds the handle it is about to
      strip. Supplying one makes the verdict MEASURED on a cache miss and, because
      :func:`coverage` caches what it took, still free on a hit. ⛔ IT IS NEVER A
      PERMISSION: the supplier is asked for a COUNT, and the comparison it feeds is the
      same ``record_vectors >= graph_vectors`` the read path uses. A hard-coded override
      or an operator's "yes I backfilled" boolean would be the asserted gate this whole
      design exists to avoid.
    * ``require_substantive`` — the DESTRUCTIVE caller's form (`#14560`): a TRIVIAL
      verdict (``0 >= 0``, whose count compared two zeroes and proved nothing about any
      row) keeps the copy instead of licensing its deletion. The TWO destructive doors
      use it — the DR restore (`hosted_backup._restore_retires_vector`) and the SDK
      update door (`sdk::_update_entity`), whose dropped vectors `#5004` forbids
      re-encoding — and the flag is a keyword rather than a second predicate so there
      stays exactly ONE place that turns a count into a decision (:func:`_mirror_answer`).
      ⛔ It cannot be used to make a write STOP: it only ever adds a `True` (keep) arm.

    ``record_dsn`` is the record leg the caller means, when it did not come from the
    ambient ``TORTOISE_RECORD_DSN`` (the stripper's ``--record-dsn``); it is resolved by
    the same :func:`tortoise.record_writer.record_dsn` the cache key uses, so the verdict
    taken here is the verdict a later cache-only ask in the same process reads.

    Every conservative answer the predicate has — a label nobody gates, a rolled-back
    arm, no record leg, no tenant, an unmeasurable graph — is preserved verbatim, and
    each says so in the reason rather than answering a bare ``True``.
    """
    if entity_type not in COVERAGE_GATED_LABELS:
        return True, (
            f"{entity_type!r} is not a coverage-gated label, so the record has never "
            "been asked to cover it — the graph copy is the only copy")
    if not cutover_armed():
        return True, (
            f"the record dense leg is ROLLED BACK ({ARMING_ENV} is explicitly falsy), so "
            "every graph write is retained whatever the record holds")
    try:
        from .record_writer import record_dsn as _resolve

        dsn = _resolve(record_dsn)
    except Exception as exc:  # noqa: BLE001, RUF100 — unarmed, so the mirror stays
        return True, (
            f"the record leg could not be resolved ({type(exc).__name__}: {exc}), so "
            "the graph copy is kept")
    if not dsn:
        return True, (
            "no record leg is configured, so nothing can prove coverage and the graph "
            "copy is kept")
    resolved = _declared_scope(scope)
    if resolved is None:
        # ⛔ A DECLARED BUT INCOMPLETE TENANT IS A DIFFERENT ANSWER FROM NO DECLARATION
        # (review round 6). `_declared_scope` refuses a half pair by design, and this
        # sentence used to describe that refusal as *"no tenant … and none was declared"* —
        # false in both clauses for a caller that DID declare one and may well run with an
        # ambient tenant installed. The refusal is right either way; the account has to be
        # too, or the operator is sent to look for a missing env var that is not the
        # problem.
        if scope is not None:
            return True, (
                "the tenant this caller DECLARED is not a whole (org_id, graph_id) pair, "
                "so it is refused rather than silently resolved against the ambient "
                "tenant — a mis-scoped read returns zero rows under RLS with no error")
        return True, (
            "no tenant is installed on this process and none was declared, so the "
            "record cannot be asked about a label")
    if graph_population is None and graph_vectors is None:
        # The WRITE path's door: cache first, then one bounded persisted-table
        # hydration per TTL so cold restarts retain the write-stop (#13632).
        cached = _cached_coverage(entity_type, resolved, record_dsn)
        if cached is None and _hydrate_persisted_coverage(resolved, record_dsn):
            cached = _cached_coverage(entity_type, resolved, record_dsn)
        if cached is not None:
            return _mirror_answer(cached, require_substantive)
        return True, (
            f"the record has not proved it holds this label's vectors in this process "
            f"(no coverage verdict was taken for {entity_type!r} since boot)")
    verdict = coverage(entity_type, resolved, graph_population=graph_population,
                       graph_vectors=graph_vectors,
                       graph_vector_ids=graph_vector_ids,
                       record_dsn=record_dsn)
    return _mirror_answer(verdict, require_substantive)


def _mirror_answer(verdict: Coverage, require_substantive: bool) -> tuple[bool, str]:
    """``(mirror_required, reason)`` for one verdict — the ONE mapping from a count to
    a decision, so the cache-only arm and the measured arm cannot disagree.

    ⛔ ``require_substantive`` IS FOR A DESTRUCTIVE CALLER, AND ITS ONE CASE IS THE
    TRIVIAL VERDICT (`#14560`). ``0 >= 0`` is VERIFIED and proves nothing about any ROW
    (`#13798`'s marker), so a caller that would DELETE a copy — the DR restore
    (`hosted_backup._restore_retires_vector`) or the SDK update door
    (`sdk::_update_entity`), whose dropped vectors `#5004` forbids re-encoding — may not
    act on it. `#13798` names this consumer: *"a consumer that may not read a vacuous pass
    as evidence asks ``verdict.verified and not verdict.trivial``"*. A write fold asks
    without the flag (writing a redundant vector costs bytes, and the marker is for the
    delete side); the strip asks without it too, because its plan is measured per key and
    refuses a stale one. Keeping the copy here is the same fail-closed direction the rest
    of this function takes in every unknown.
    """
    if not verdict.verified:
        return True, verdict.reason
    if require_substantive and verdict.trivial:
        return True, (
            verdict.reason +
            " — ⛔ the copy is KEPT anyway: this caller would DELETE it, and a TRIVIAL "
            "verdict (the count compared two zeroes) is not evidence about the row it "
            "would delete (#13798)")
    return False, verdict.reason


def mirror_required(entity_type: str, *,
                    scope: _Scope | tuple[str, str] | None = None,
                    record_dsn: str | None = None,
                    graph_population: Callable[[str], int | None] | None = None,
                    graph_vectors: int | None = None,
                    graph_vector_ids: Callable[[str, int], Sequence[str] | None] | None = None,
                    require_substantive: bool = False) -> bool:
    """Must the GRAPH still store this label's derived vector? (#13610, option 2)

    ``True`` — write it, because the graph is (or may be) this label's answering
    leg and a row in neither store is the one outcome that is never permitted.
    ``False`` — the record has proved it holds this label's vectors, so the graph
    copy is redundant and the target design is reached for this deployment.

    ⛔ THIS IS #13610's CHOSEN OPTION (2 of the issue's three): *the graph write is
    retained while unarmed and removed only on the armed path*. It is the option
    that does not need a perfect backfill, because the double-storage it keeps is
    a TRANSITIONAL state that ends per-deployment the moment the record proves
    coverage — and until then nothing is lost, because the store that lacks the
    vector is not the store being read.

    The answer is conservative in EVERY unknown: an unarmed deployment, an
    unresolvable DSN, no tenant on this request AT ALL, and a label nobody has
    verified all answer ``True``. Writing the mirror is the safe error: it costs
    storage, while skipping it costs the row.

    ⛔ THE ``(org_id, graph_id)`` RESOLUTION IS THE ONE GAP THIS GATE USED TO HAVE,
    and it is closed at the write door rather than here. A fold runs inside the
    SDK's own graph write, which has no tenant of its own to hand down — while the
    REQUEST may carry the tenant BY VALUE (`sdk._record_tenant`, the hosted REST
    lane) instead of ambiently (`use_record_tenant`, the MCP lane). Asking
    :func:`_resolve_scope` with no carried value would therefore answer "no
    tenant" for every hosted write and keep the mirror for ever — the double
    storage this issue exists to end, on the lane built for multi-tenancy, while
    the READ half of the same request cut over. So the SDK installs its carried
    tenant as the ambient carrier for the duration of ONE graph write
    (``TortoiseSDK._record_tenant_scope``), which is the same tenant the request
    already files its record row under — one carrier, two doors, no second
    predicate. An ambient read that finds none (a non-SDK door that holds no
    carrier) still answers ``True``, which is the safe direction.

    ⚠️ ``coverage_verified`` is CACHE-ONLY: a process that has served no gated
    dense read since boot holds no verdict and keeps the mirror until it does. That
    is deliberate — re-taking the count on the write path would put a full-label
    aggregate on every write — and it is bounded by the first dense read for the
    label.

    ⛔ THE CACHE-ONLY RULE IS THE WRITE PATH'S, NOT THE PREDICATE'S (#13796). A caller
    that is NOT a request — an operator tool holding the graph handle and its own tenant
    — passes ``scope`` and a ``graph_population`` supplier and gets a MEASURED verdict,
    because "this process has served no dense read" is not a fact about the record. See
    :func:`mirror_verdict`, which is where the decision lives; this function is its
    boolean, and both doors are spelled the same way so no caller needs a second
    predicate to ask a second question.
    """
    return mirror_verdict(
        entity_type, scope=scope, record_dsn=record_dsn,
        graph_population=graph_population, graph_vectors=graph_vectors,
        graph_vector_ids=graph_vector_ids,
        require_substantive=require_substantive)[0]


@dataclass(frozen=True)
class _Scope:
    org_id: str
    graph_id: str


def armed(record_dsn: str | None = None) -> bool:
    """Is the record's dense leg available to this process, for this request?

    TWO questions, both answered by the modules that declare them: a record DSN
    resolves (:func:`tortoise.record_writer.record_dsn`, the arming surface) AND
    a record TENANT is installed on this request. Either answer ``False`` and
    the caller keeps the graph branch — which is correct, not degraded, because
    the graph still holds the payload.
    """
    return searcher(record_dsn) is not None


def _resolve_scope(carried: tuple[str, str] | None = None) -> _Scope | None:
    """The request's tenant, or ``None`` — never a guess.

    ⛔ THE RESOLUTION IS ``record_tenant_effective``, NOT ``record_tenant``, and
    the difference is a whole LANE (#11642 review round 2, P1). The tenants
    arrive by two different doors:

    * AMBIENT — the ``use_record_tenant`` ContextVar, which the MCP lane installs;
    * BY VALUE — ``sdk._record_tenant`` on the SDK the hosted REST lane opens
      (``hosted_api._data_sdk`` → ``_bind_record_tenant``, "#the auth seam is a
      plain dependency … holds no `with`").

    Reading the ContextVar alone answers "no tenant" on the hosted lane, so
    ``pg_vector`` would be ``None`` on every ``/v1/search`` and the two former
    ``db.idx.vector.queryNodes`` sites would NEVER read Postgres there — while
    this same change retires the in-graph index, turning every hosted dense read
    into a brute-force ``:Point`` scan. That is the silent-degradation class
    ``#10067`` already paid for once (its producer asked ``record_tenant`` while
    the write seam applied the carried tenant), which is why
    ``record_tenant_effective(carried=…)`` exists and why this is the ONE
    resolver that must be called here.

    A one-element or non-string answer is refused: a mis-scoped read returns ZERO
    rows under RLS with no error, so "half a tenant" is the one input that
    produces a silent empty leg.
    """
    from .record_writer import record_tenant_effective

    tenant = record_tenant_effective(carried=carried)
    if not isinstance(tenant, tuple) or len(tenant) != 2:
        return None
    org_id, graph_id = tenant
    if not isinstance(org_id, str) or not org_id:
        return None
    if not isinstance(graph_id, str) or not graph_id:
        return None
    return _Scope(org_id=org_id, graph_id=graph_id)


#: The sentinel `_STATUS_COLUMN` uses for a label whose status is NOT a column on
#: its record row. A record table cannot hold it (§2.6: the value is a
#: projection-owned CACHE, and `chk_object_props_no_derived` refuses it in the
#: props tail), so the cage is applied from the record's own journal fold instead
#: of from SQL. ⛔ It is a VALUE, never a column name, so a lane that renames a
#: column cannot collide with it; the leading NUL makes `sql` refuse it outright
#: if it ever reaches a statement.
_FOLDED_STATUS = "\x00folded"

#: The sentinel `_STATUS_COLUMN` uses for a label whose lifecycle status and
#: position fields (`status`, `isClosed`, `pipelineSlot`) live directly in its
#: record row's `props` jsonb rather than in a top-level column or in
#: `EVENT_STREAM_FOLDS` (#16675). `event` is this shape: `public.event` has no
#: `status` column and `"Event"` is NOT in `cache_projection.EVENT_STREAM_FOLDS`,
#: so scanning `public.journal_event` via `_folded_terminal_keys` was pure waste
#: (5-15s full scan over 1.84M journal rows on live-v4) whose fold always no-oped.
_PROPS_STATUS = "\x00props"

#: ``entity_type -> (status column, carries the legacy `outdated` flag)`` for the
#: labels whose dense leg must not leak TERMINAL rows (`#689`).
#:
#: ⛔ THIS IS NOT A SECOND VOCABULARY. The values come from
#: `search_engine._status_vocab_for`, the ONE family→vocabulary dispatcher, at
#: call time; this map only says WHERE the status lives on each label and whether
#: the legacy `outdated` conjunct applies — facts about the SCHEMA, which the
#: record owns. `source` is absent because it carries no status on the dense leg
#: today. `event` answers :data:`_FOLDED_STATUS` (added with `Event` to
#: `search_engine._STATUS_FILTERED_LABELS` in #15147): the record's `event` table
#: has no `status` COLUMN — the word rides the `props` jsonb, which `node_from_row`
#: seeds into `node.props` — so there is nothing to put in a SQL predicate and the
#: cage is applied from the folded row view, exactly as `object`/`subject` do.
#:
#: ⛔ `object`/`subject` ANSWER :data:`_FOLDED_STATUS`, WHICH IS NOT A COLUMN, and
#: the distinction is the whole of `#13422`. Their status is a projection-owned
#: cache the schema refuses as a column (§2.6), so it is not readable from the
#: row; it is derived by replaying the record's journal through the ONE fold
#: (`_folded_terminal_keys`). A label whose status IS a column keeps the cheap
#: SQL predicate; a label whose status is folded pays two prefetch reads for the
#: cage. Both apply the SAME vocabulary and the same exclusion, which is what
#: `tests/test_13422_object_subject_dense_leg.py` pins structurally: every
#: label in `search_engine._STATUS_FILTERED_LABELS` has an entry here, so a family
#: added to that tuple cannot silently skip the exclusion on the record leg.
#:
#: ⛔ THE FOLDED ARM'S POPULATION IS THE FOLD'S POPULATION, BOUNDS INCLUDED — and
#: its bounds are NAMED, not assumed away (`#13466` cycle 3, P2). The one-home rule
#: requires this leg to consume `apply_event_stream_folds` rather than invent a
#: second fold, so wherever that fold and the live graph fold disagree, this leg
#: answers with the fold. Those disagreements are RECORDED as open in that home —
#: cited by SYMBOL and not by line, because a line number in a 7k-line file that
#: this leg does not own re-points at unrelated prose on the next insertion above it
#: (the repo's cite-by-symbol rule, `#10524`): the ``EVENT_STREAM_FOLDS`` docstring's
#: ``(a-2)`` clause (a delete-then-re-create ordering answers `absent`/`live` where
#: the graph holds `archived`) and its ``(b)``/``(c)`` clauses (the opposite,
#: conservative direction), each measured there over an exhaustive sweep. So
#: the honest statement is NOT "the record can never serve a row the graph hides":
#: it is that the record leg serves exactly the fold's answer, and the fold has a
#: named, bounded, pre-existing ordering gap owned on `#9974`. ⚠️ That gap is
#: NOT introduced here and is not this leg's to close — closing it in `record_vector`
#: would be the second declaration the rule forbids — but a reader must not infer a
#: guarantee this change did not make. ⚠️ `#13610` MOVED THIS: the arm defaults ON and
#: the coverage gate retires the graph per label, so once a label's count verifies the
#: record's fold answer — including this ordering gap — is what ships for that label.
#: The gap is therefore REACHABLE on the default path now, which is why it is stated
#: here and on `#9974` rather than described as dormant. See the comment relayed to
#: `#9974`.
_STATUS_COLUMN: dict[str, tuple[str, bool]] = {
    "point": ("status", True),
    "operator": ("status", True),
    "object": (_FOLDED_STATUS, False),
    "subject": (_FOLDED_STATUS, False),
    "event": (_PROPS_STATUS, False),
}


def _status_predicates(entity_type: str,
                      excluded_statuses: tuple | None) -> list[str]:
    """The terminal-status predicates the GRAPH branches apply, in SQL.

    ⛔ THE RECORD LEG MUST NOT BE A LOOPHOLE AROUND `#689`. Both graph branches of
    `run_vector_query` filter retracted/superseded Points out of the dense leg,
    and nothing downstream re-filters (`sdk.recall_state` applies its kind and
    scope filters, not the terminal-status one) — so a record leg that skipped
    this predicate would return exactly the rows `#689` exists to hide, on the
    branch that now carries production traffic. Measured by review, not by
    reading: the moved `#6214` pin passes `excluded_statuses=()` (the audit
    opt-in), so no pin would have caught it.

    ``excluded_statuses is ()`` is the caller's explicit "terminal rows IN" opt
    (the #1353 supersede-structure surface uses it), and the graph branches honor
    it by emitting NO clause — mirrored here, because a different reading would
    make the two legs disagree about the same request.

    ⛔ THIS IS ONLY THE COLUMN ARM. A label whose status is NOT a column
    (``object``/``subject``, :data:`_FOLDED_STATUS`) cannot be filtered here and
    is filtered by :func:`_folded_terminal_keys` instead — the clause for it
    names the fold's own answer rather than a column, so emitting an empty list
    here is correct and is NOT "no cage". Calling this for a folded label and
    reading the empty answer as "nothing to exclude" is the `#689` regression
    this split exists to prevent.
    """
    mapping = _STATUS_COLUMN.get(entity_type)
    if mapping is None or excluded_statuses == ():
        return []
    column, has_outdated_flag = mapping
    if column == _FOLDED_STATUS:
        # Not expressible as a column predicate — see the docstring. The folded
        # arm is applied by the caller, not by this function.
        return []
    from .search_engine import _status_vocab_for

    vocabulary, include_outdated = _status_vocab_for(
        "Point" if entity_type == "operator" else entity_type.capitalize())
    literal = ", ".join(_sql_literal(value) for value in sorted(
        excluded_statuses or vocabulary))
    if column == _PROPS_STATUS:
        # Status and position fields live directly in `props` jsonb (e.g.
        # `public.event`); cage both axes in SQL without scanning `journal_event`.
        from .record_projection import _terminal_position_sql

        return [
            f"coalesce(t.props->>'status', '') NOT IN ({literal})",
            f"NOT ({_terminal_position_sql('t')})",
        ]
    predicates = [f"coalesce(t.{column}, '') NOT IN ({literal})"]
    if has_outdated_flag and include_outdated:
        # The legacy flag conjunct, same polarity as the graph clause: a row is
        # excluded when it carries the flag TRUE.
        predicates.append("coalesce(t.outdated, false) IS NOT TRUE")
    return predicates


#: A status value is caller-independent data, never SQL — but `_status_vocab_for`
#: and the enum vocabularies are the only sources, and both are Python string
#: LITERALS. Quoting them here (rather than binding them) keeps the statement's
#: parameter count fixed, which the shortfall probe re-uses; the escape is
#: doubled so a value carrying a quote cannot break out.
def _sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


#: How many folded terminal keys one dense read will bind into its statement.
#: On the candidate-scoped arm (`_folded_vector_search`) it bounds the keys a
#: single statement binds — the round's candidate fold window (clamped to it),
#: the `<> ALL(%s)` exclusion of seen ids (declined when it would pass it), and
#: the `#16224` carrier-population name/id arrays (declined past it).
#:
#: ⛔ A BOUND, NOT A QUALITY KNOB, and it fails toward the LEG THAT ALWAYS ANSWERED.
#: The folded arm passes the record's own terminal keys as ``<> ALL(%s)``; a tenant
#: whose fold calls an enormous number of Objects terminal would make that array
#: the dominant cost of the read's statement. Past this bound the leg DECLINES its
#: turn (:class:`RecordVectorDeclined`, which the caller answers from the graph
#: with the identical cage applied in Cypher) — so the bound itself can neither
#: hide a live row nor serve a terminal one: it only changes WHICH LEG answers, and
#: the graph leg's cage is the live fold's. (What the record CAN serve is the FOLD's
#: answer, whose own ordering bounds are named at :data:`_STATUS_COLUMN` and owned
#: on `#9974` — that is a property of the one home, not of this bound.)
#: Materialising the fold, which makes the list disappear, is what removes the bound.
#:
#: ⚠️ WHEN IT CAN FIRE, stated because the first cut of this constant was justified
#: by a cost that was not this one (`#13466` review P2). The prefetch reads the
#: label's rows, so reaching 4,000 terminal keys means ~4,000 rows in this tenant,
#: and the bound is therefore reachable only while the PREFETCH fits its statement
#: share — which is why that prefetch selects every column EXCEPT the two payload
#: ones (:func:`_fold_prefetch_select`). MEASURED on 8,000 `object` rows: `SELECT *`
#: took **~2.0 s** and the payload-free read took **~0.19 s** (≈47 ms of it the
#: SELECT, the rest `node_from_row` + `apply_event_stream_folds`), against the
#: ~0.125 s share a 500 ms read gives three folded statements plus the graph's
#: reserve. So the bound is the operative guard it claims to be at this scale,
#: while `SELECT *` made it unreachable — the statement was cancelled first, and the
#: leg reported a timeout while presenting a bound it could never fire.
#:
#: ⛔ THE RESIDUAL, named rather than implied, and named CORRECTLY (`#13466` review
#: cycle 2 P3, then cycle 4 P3 — the first statement of it was wrong in its
#: mechanism, and the second named only HALF of its observable outcomes):
#: `statement_timeout` bounds STATEMENTS, `record_statement_ms` divides the read
#: among them, and the fold runs BETWEEN them where that arithmetic does not reach.
#: Its Python work is therefore bounded by ROW AND EVENT COUNTS
#: (:data:`_FOLDED_PREFETCH_ROW_BUDGET`, :data:`_FOLDED_PREFETCH_EVENT_BUDGET`),
#: because a count is the only thing this module can enforce across statements.
#:
#: ⛔ AN OVERRUN THEREFORE HAS **TWO** OBSERVABLE OUTCOMES, and naming one is how a
#: diagnoser is sent to a trace they will never see:
#:   * past a declared BUDGET — a prefetch row/event count
#:     (:data:`_FOLDED_PREFETCH_ROW_BUDGET`, :data:`_FOLDED_PREFETCH_EVENT_BUDGET`)
#:     or the fold's terminal-key count (:data:`_FOLDED_TERMINAL_KEY_BUDGET`) — the
#:     leg RAISES :class:`RecordVectorDeclined`, so the caller takes its NAMED
#:     `scan_fallback` arm with `remaining_read_ms`. Measured on 8,000 objects with
#:     4,001 archive events: 215 ms warm / 619 ms cold, the `#4999` surface;
#:   * ⚠️ UNDER every budget the fold is still not a clock: a tenant whose prefetch
#:     is inside both counts but whose fold is slow for another reason (a
#:     pathological props payload, a slow `node_from_row`, a busy host) overruns
#:     what is LEFT of the read, and then nothing raises — the fused read's
#:     collector (`search_engine.degradation_chain`) expires on its own deadline and
#:     DISCARDS the rows as `timeout`, which is the `#11691` outcome the divisor
#:     work exists to prevent, one layer up, and the one with NO `scan_fallback` and
#:     no trace entry of its own to point at.
#: Both end in the graph branch; they differ in what the trace says, which is the
#: whole reason this paragraph enumerates instead of summarising.
#:
#: At the measured 0.19 s for 8,000 rows inside a 500 ms read the leg ANSWERS; at
#: 10,000 rows it declines. Materialising the fold is what removes both the cost and
#: the bound — the follow-up that makes the prefetch and these constants disappear.
#: Filed rather than attempted here: a per-target narrowing of the node read is
#: exactly the place where a missed path becomes a `#689` LEAK, and
#: correctness-before-cost is the order this lane was given.
_FOLDED_TERMINAL_KEY_BUDGET = 4000

#: How many of the label's ROWS one dense read will prefetch for the fold.
#:
#: ⛔ IT BOUNDS THE HALF `statement_timeout` CANNOT REACH. `_folded_terminal_keys`
#: reads every row of the label for the tenant and runs `node_from_row` over each in
#: the CLIENT process — the per-statement bound does not reach between statements,
#: so nothing else in this module bounds that work (the residual at
#: :data:`_FOLDED_TERMINAL_KEY_BUDGET` states the mechanism). Past this many rows
#: the leg DECLINES (`RecordVectorDeclined`), so the caller NAMES the fallback and
#: its graph branch answers with the graph's own cage — CORRECT not degraded, and
#: ⛔ NOT a claim that the two legs agree row-for-row: the leg serves the FOLD's
#: answer, and the fold's recorded ordering bound (`cache_projection`'s `(a-2)`,
#: reachable through a delete-then-re-create under an explicit id) can answer LIVE
#: where the graph answers terminal. That divergence PRE-EXISTS this change and is
#: #9974's, not this bound's business.
#:
#: ⚠️ AND DECLINING IS NOT THE SAME AS TRUNCATING. A trimmed row set would silently
#: drop terminal keys, so the leg would serve rows the FOLD calls terminal — the
#: `#689` fail-OPEN direction. Declining serves nothing from the record at all.
#:
#: The number is tied to the measurement above rather than picked: 10,000 rows is
#: already ~0.18 s of unfoldable Python inside a read whose folded arm gets ~0.125 s
#: per statement, so a tenant past it is not record-served at fleet scale anyway
#: (~0.19 s for 8,000 rows, measured) — this bound only makes the answer NAMED and
#: bounded instead of a cancellation somewhere downstream. Materialising the fold is
#: what removes it.
_FOLDED_PREFETCH_ROW_BUDGET = 10_000

#: How many JOURNAL EVENTS one dense read will replay for the fold.
#:
#: The prefetch's second read is the tenant's status-bearing journal subset
#: (`read_lifecycle_events` with no `target`), and `apply_event_stream_folds`
#: builds two dicts over it before folding — again in Python, again uncancellable.
#: Per-event work is a dict insert rather than a row projection, so this bound is
#: an order of magnitude looser than the row one; past it the leg declines for the
#: same reason, and with the same fail-safe direction, as the row budget above.
_FOLDED_PREFETCH_EVENT_BUDGET = 50_000

#: Candidate-scoped HNSW post-folding knobs for `object`/`subject` dense reads
#: (`#13629`). Instead of prefetching the whole table (which declines past
#: :data:`_FOLDED_PREFETCH_ROW_BUDGET` — `live-v4` holds 43k+ `public.object`
#: rows), each round pulls a bounded HNSW candidate window, fetches those rows
#: by primary key (`node_key = ANY(%s)`, `chk_*_node_key_is_contract_key` pins
#: `node_key = id`), and replays lifecycle events ONLY for those candidates.
_FOLDED_CANDIDATE_MIN_WINDOW = 32
_FOLDED_CANDIDATE_OVERFETCH = 4
_FOLDED_CANDIDATE_MAX_WINDOW = 512


#: The column names dropped from the fold's prefetch: the record's STORED payloads.
#:
#: ⛔ NOT A THIRD DECLARATION — both are read from the homes that already declare
#: them. `stored_form.STORED_VECTOR_PROPS` is the set of STORED vector properties,
#: and `cache_projection.GENERATED_COLUMNS` is the generated-column set (the
#: `embedding_vec` the ONE converter derives). `#13466` review cycle 2 (P3) caught
#: the first cut hardcoding both names while its own docstring claimed it was
#: reading those declarations: a vector prop added to either home would have been
#: re-selected here (cost) with nothing going red.
def _fold_prefetch_dropped() -> frozenset[str]:
    """The columns the fold never reads — declared by the modules that own them."""
    from .cache_projection import GENERATED_COLUMNS
    from .stored_form import STORED_VECTOR_PROPS

    return frozenset(STORED_VECTOR_PROPS) | frozenset(GENERATED_COLUMNS)


def _fold_prefetch_select(table: str) -> str:
    """`t.col, t.col, …` for `table` — every column EXCEPT the stored payloads.

    ⛔ WHY THE PAYLOAD IS DROPPED, measured (`#13466` review P2): the fold reads
    `id`/`name`/kind/`superseded_by`/`superseded_at`, the NULL-ness of
    `embedding_vec`, and `props` — the jsonb `node_from_row` genuinely needs, so
    it is NOT dropped here. What IS dropped, and dominates the row, are the two
    VECTOR payloads (`embedding` and `embedding_vec`). `SELECT *` materialises
    both, and on 8,000 rows it measured **~2.0 s** against **~0.19 s** for this
    projection. Per-row sizes, measured with `pg_column_size` on `pgvector/pgvector:pg16`
    (`#13466` review cycle 2): `embedding_vec` is a FIXED `vector(384)` = **1,544 B**
    (it is a fixed-width type, so it cannot be larger), and `embedding` jsonb for a
    384-element array is **4.6–7.7 KB** depending on whether the floats are
    short-repr or full-precision. Both dwarf every column the fold does read.

    ⚠️ NOTHING IS SILENTLY LOST BY THE NARROWER ROW. `cache_projection.projected_columns`
    excludes these two for both labels, so `_props_from_row` never projected them in
    the first place — the `RecordNode`s here are byte-identical to the ones
    `SELECT *` produced (verified in `#13466` cycle 2: keys equal, props identical,
    no prop gained or lost). A missing payload column therefore cannot change a fold
    OUTCOME, which is what makes this a cost fix rather than a behaviour change.

    ⛔ RE-DERIVED PER CALL FROM THE CENSUS, deliberately UNCACHED here.
    `record_projection.table_columns()` answers from the process's RESIDENT
    schema: resolved ONCE per process and memoised once that read was COMPLETE
    (`#4625`), so a call is a fresh copy of an already-parsed map — no `stat`
    pass, no fingerprint, and no file read once warm.

    ⚠️ THE REASON THIS BLOCK USED TO GIVE IS NO LONGER TRUE, and the reason it is
    kept uncached is a different one. It said a process-lifetime cache here would
    "defeat exactly that invalidation: a column added by a migration mid-process
    would be silently absent" — that was right while `table_columns()` revalidated
    against the migration files on every call. Since `#4625` it does not: the
    resident schema is NOT re-read per call, so a column added by a migration
    mid-process is absent from `table_columns()` too, whether or not this module
    caches. Edit-freshness on the resident path is now a VERB —
    `record_projection._release_schema_cache()` — not something a caller-side
    cache can preserve or destroy. Keeping this derived value uncached therefore
    buys no freshness; it is kept uncached because it is ONE invalidation rule
    fewer to keep correct, and the re-derivation is now a dict copy against a leg
    that spends tens of milliseconds. ⛔ Do not re-instate the old paragraph: an
    uncached reader here does not make a mid-process migration visible.
    """
    from .record_projection import table_columns

    dropped = _fold_prefetch_dropped()
    return ", ".join(f"t.{column}"
                     for column in sorted(table_columns()[table] - dropped))


def _rows_as_dicts(cur: Any) -> list[dict[str, Any]]:
    """The rows a cursor just fetched, as dicts by column name.

    ⛔ NOT `cache_projection._rows`: that is a private of a module this one
    already imports lazily for the fold, and reaching into it would couple two
    modules' internals for a `zip`. The shape, not the function, is what both
    need.

    ⛔ AND IT TAKES NO STATEMENT — the `execute` stays at the CALL SITE, with the
    statement written there. That is not style: `tools/cypher_inventory.py`
    classifies an `execute` by resolving its first argument, so a shared helper
    taking `sql` as a parameter makes every call site an **unresolvable door
    call** — counted in the Cypher census's `unresolved` bucket, which is where a
    migration-candidate is looked for. A Postgres `SELECT` recorded as an
    unclassifiable CYPHER statement is a false row in exactly the document that
    exists to decide what may move off the graph. Written at the call site, the
    same statement resolves and lands in the `non_cypher_door_calls` bucket that
    exists for it.
    """
    columns = [d[0] for d in (cur.description or ())]
    return [dict(zip(columns, row, strict=False)) for row in cur.fetchall()]


def _folded_terminal_keys(conn: Any, cur: Any, scope: _Scope, entity_type: str,
                          excluded_statuses: tuple | None, *,
                          folded_props: dict[str, dict] | None = None,
                          ) -> tuple[list[str], int] | None:
    """The keys this label's RECORD fold calls TERMINAL, and how much it has.

    ⛔ THE CAGE FOR A LABEL WHOSE STATUS IS NOT A COLUMN (`#13422`). `object` and
    `subject` cannot answer :func:`_status_predicates` — the record refuses
    `status` as a column (§2.6, `chk_object_props_no_derived`) and the SQL view
    that folds it knows only `live`/`superseded` (`#13335`). Returning an empty
    predicate for them and calling the cage applied is the `#689` regression the
    whole gate exists to prevent, so the leg applies it from the fold instead.

    WHY THIS IS NOT A SECOND DECLARATION OF THE FOLD. Nothing here restates the
    rule. The rows become `RecordNode`s through `cache_projection.node_from_row`
    — the SAME row→property map both record doors read, which is also where
    `DERIVED_FROM_RECORD`'s carrier fold (`superseded_by`/`superseded_at` →
    `superseded`) is applied — and `cache_projection.apply_event_stream_folds`
    replays the record's journal over them through `status_folds`' vocabulary and
    the live fold's own per-event guard. So the four terminal words come from the
    ONE home, the sequencing comes from the record's `seq`, and a change to the
    fold reaches this leg without an edit here.

    WHICH WORDS ARE "TERMINAL" is still `search_engine._status_vocab_for`, the
    ONE family→vocabulary dispatcher, and ``excluded_statuses`` is the caller's
    opt-in exactly as it is on the graph branches (``()`` = terminal rows IN,
    which yields an EMPTY key list because the answer is "exclude nothing").
    ⚠️ The comparison is EXACT and case-sensitive ON PURPOSE: the graph clauses
    are ``coalesce(n.status, '') NOT IN ('archived', …)``, which a stored
    `'Archived'` survives, so a case-folding comparison here would hide a name the
    graph leg still returns — the "hide-a-live-name" direction `#9974` review
    round 7 refused.

    ⚠️ THE KEY THIS RETURNS IS THE LEG'S OWN `id` COLUMN — ``LABEL_SERVED``\'s
    second slot — not the record's ``node_key``. For `object`/`subject` the
    contract key `node_from_row` folds by is `id` (`cache_projection.KEY_PROPERTY`),
    the same column the kNN SELECTs and the same value the caller joins back to the
    graph with, so a list built from `node_key` (= `name`) would name the wrong
    side of the row and exclude NOTHING while looking correct. Pinned by
    `tests/test_13422_object_subject_dense_leg.py::test_the_folded_keys_are_the_columns_the_leg_returns`.

    ⚠️ A row whose `id` is NULL or empty is SKIPPED here rather than raising: the
    kNN's own post-filter already drops such a row (`a NULL key is not addressable
    by the caller`), so it can neither be served nor excluded, and letting
    `node_from_row` raise on it would turn one legacy row into a `RecordVectorError`
    for the whole label — a graph fallback caused by a row the leg was never going
    to return.

    Returns ``(keys, available)`` where ``available`` is how many non-terminal
    rows of this label carry a usable vector. That is the number the shortfall
    assertion needs, and it is EXACT rather than a second `count(*)` over the same
    predicate — which is why these two labels spend their three statement shares
    on (rows, events, kNN) and need no fourth.

    ⛔ AND IT RETURNS ``None`` WHEN EITHER PREFETCH IS OVER ITS BUDGET
    (:data:`_FOLDED_PREFETCH_ROW_BUDGET`, :data:`_FOLDED_PREFETCH_EVENT_BUDGET`).
    ``None`` is this leg's "not served HERE": the caller answers from the graph
    branch, which applies the identical cage in Cypher. ⚠️ The only alternative —
    TRUNCATING the prefetch — is the `#689` fail-OPEN direction: a row or event
    left out of the fold is a terminal key this leg would then SERVE. So the
    read declines instead, and the ``LIMIT`` below is ``budget + 1`` precisely so
    "exactly at the budget" and "one past it" are distinguishable.
    """
    from .cache_projection import (
        LifecycleEventStreamTruncated,
        apply_event_stream_folds,
        node_from_row,
        read_lifecycle_events,
    )
    from .live import is_position_ended
    from .search_engine import _status_vocab_for

    label = entity_type.capitalize()
    table, id_column = LABEL_SERVED[entity_type][0], LABEL_SERVED[entity_type][1]
    # `embedding_vec` is a pgvector `vector`, which psycopg2 hands back as an
    # unregistered (string) type. The question here is only NULL-ness, so it is
    # asked in SQL and never parsed in Python — a caster this module does not own
    # is not worth depending on for a boolean.
    cur.execute(
        f"SELECT {_fold_prefetch_select(table)}, "
        f"       (t.embedding_vec IS NOT NULL) AS has_embedding_vec "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"  AND t.{id_column} IS NOT NULL AND t.{id_column} <> '' "
        f"LIMIT %s",
        (scope.org_id, scope.graph_id, _FOLDED_PREFETCH_ROW_BUDGET + 1),
    )
    rows = _rows_as_dicts(cur)
    if len(rows) > _FOLDED_PREFETCH_ROW_BUDGET:
        # See _FOLDED_PREFETCH_ROW_BUDGET: a bounded decline, never a truncated
        # fold (a dropped row is a terminal key this leg would serve).
        return None
    if not rows:
        return [], 0
    # ⛔ THE PROBE COLUMN IS POPPED BEFORE THE PROJECTION. `node_from_row` refuses
    # an unclassified column by design
    # (`object.has_embedding_vec is not classified by the placement table, not
    # refused by the schema, and not record bookkeeping`) — so handing it the raw
    # row makes the whole label raise `UnknownRecordColumn`, i.e. a graph fallback
    # for these two labels on EVERY read. The datum is read here, in Python, and the
    # row the projection sees is the record's own.
    has_vector = {row.get(id_column): bool(row.pop("has_embedding_vec"))
                  for row in rows}
    target_ids = [key for key in has_vector if isinstance(key, str) and key]
    targets = ([row.get("name") for row in rows
                if isinstance(row.get("name"), str) and row.get("name")]
               if label == "Object" else None)
    nodes = [node_from_row(label, row) for row in rows]
    try:
        # Narrow by the prefetched rows' ids (and display names for Object
        # connector folds) so `read_lifecycle_events` routes through the
        # indexed `record_lifecycle_events_for_batch` SECURITY DEFINER RPC
        # (#16656, #16675) rather than full-scanning `public.journal_event`
        # under RLS.
        events = read_lifecycle_events(
            conn, org_id=scope.org_id, graph_id=scope.graph_id,
            targets=targets or None,
            target_ids=target_ids or None,
            limit=_FOLDED_PREFETCH_EVENT_BUDGET + 1)
    except LifecycleEventStreamTruncated:
        # Same bound, same direction: the replay is Python and uncancellable, and
        # a truncated stream would leave terminal folds unapplied.
        # ⛔ THE OVERFLOW IS THE READER'S TO REPORT, and it has to be: the LIMIT
        # bounds ROWS while the parse loop DROPS rows, so `len(events)`
        # under-counts the stream by the number of drops and a comparison HERE
        # cannot witness truncation once one row is skipped (measured: 50,001
        # raw rows + one unparseable => 50,000 events => guard silent, 10,000
        # events never seen). Comparing the count here was the fail-OPEN bug.
        return None
    folded = apply_event_stream_folds(nodes, events)
    vocabulary, _include_outdated = _status_vocab_for(label)
    # ⛔ `excluded_statuses == ()` IS NOT "use the default". It is the caller's
    # terminal-rows-IN opt (the `#1353` supersede-structure surface), and the graph
    # branches honour it by emitting NO clause. Written as
    # `frozenset(excluded_statuses or vocabulary)` the empty tuple is FALSY and
    # silently becomes the whole vocabulary — i.e. the one caller that asked to SEE
    # terminal rows gets them filtered out. Measured by
    # `test_the_audit_opt_in_returns_terminal_rows_on_the_record_leg`.
    excluded = (frozenset() if excluded_statuses == ()
                else frozenset(excluded_statuses or vocabulary))

    # ⛔ THE CAGE IS TWO AXES, NOT THE STATUS WORD ALONE (`#13034`, design §6).
    # Both graph dense branches cage with `search_engine._exclude_status_clause`,
    # which delegates to `live._terminal_excluded` — and that predicate excludes a
    # row whose STATUS word is terminal **and** a row the POSITION axis records as
    # ended (`isClosed`, or a `terminal` pipeline slot). Its own docstring forbids
    # a reader opting out of the position axis: "a reader may therefore pick its
    # vocabulary and its flag conjunct; it may not opt out of the position axis".
    #
    # A status-only cage here therefore SERVES an `:Object` ended only by
    # `isClosed` (`status` absent or `live`, the flag set) that the graph leg
    # HIDES — the `#689` fail-OPEN direction, silently, and it reads as better
    # recall. The connector/pack stage fold writes that marker, and
    # `apply_event_stream_folds` above has ALREADY put both props on `node.props`
    # (`pipeline.stage_move_props` is the one spelling of `STAGE_PROPS`), so the
    # datum is here and `public.object` needing no `is_closed` column is not a gap.
    # It also inflated `available`, so the shortfall assertion was measured against
    # an uncaged population.
    #
    # ⚠️ `excluded` empty is the caller's TERMINAL-ROWS-IN opt-in, and the graph
    # honours it by emitting NO clause at all (`_exclude_status_clause` returns ""
    # for a falsy vocabulary, taking the position axis with it) — so the whole cage
    # is gated on it, not just the status test.
    keys: list[str] = []
    available = 0
    for node in folded:
        # Lexical hydration needs the same status the fold just computed.
        # Retain references only for this read, never the vector payloads.
        if folded_props is not None:
            folded_props[node.key] = node.props
        if excluded:
            status = node.props.get("status")
            if isinstance(status, str) and status in excluded:
                keys.append(node.key)
                continue
            if is_position_ended(
                    is_closed=node.props.get("isClosed"),
                    stage_slot=node.props.get("pipelineSlot")):
                keys.append(node.key)
                continue
        if has_vector.get(node.key):
            available += 1
    return keys, available


def _folded_props_for_ids(
    conn: Any,
    cur: Any,
    scope: _Scope,
    entity_type: str,
    ids: Sequence[str],
) -> dict[str, dict] | None:
    """Fold lifecycle properties for a bounded set of ``object``/``subject`` IDs.

    Unlike :func:`_folded_terminal_keys` (which prefetches the entire label up
    to ``_FOLDED_PREFETCH_ROW_BUDGET`` so it can build a full exclusion list),
    cold hit hydration already holds the exact candidate IDs (<= page limit).
    Querying via ``t.node_key = ANY(%s)`` hits ``object_pkey`` / ``subject_pkey``
    (both tables enforce ``chk_*_node_key_is_contract_key``: ``node_key = id``)
    and replays lifecycle events only for those targets, avoiding both the
    full-label prefetch and false ``Lifecycle fold over budget`` declines on
    large (>10k object) graphs.
    """
    from .cache_projection import (
        LifecycleEventStreamTruncated,
        apply_event_stream_folds,
        node_from_row,
        read_lifecycle_events,
    )
    from .record_serve import carrier_population_nodes

    wanted = [i for i in dict.fromkeys(ids) if isinstance(i, str) and i]
    if not wanted:
        return {}
    if len(wanted) > _FOLDED_TERMINAL_KEY_BUDGET:
        return None

    label = entity_type.capitalize()
    table, id_column = LABEL_SERVED[entity_type][0], LABEL_SERVED[entity_type][1]
    predicate, params = _space_prefilter(scope) or ("", ())
    cur.execute(
        f"SELECT {_fold_prefetch_select(table)} "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"  AND t.node_key = ANY(%s) "
        f"  AND jsonb_typeof(t.props) = 'object' "
        f"  AND t.{id_column} IS NOT NULL AND t.{id_column} <> ''"
        + (f" AND {predicate}" if predicate else ""),
        (scope.org_id, scope.graph_id, wanted, *params),
    )
    rows = _rows_as_dicts(cur)
    if not rows:
        return {}
    wanted_set = set(wanted)
    rows = [row for row in rows if row.get(id_column) in wanted_set]
    if not rows:
        return {}
    target_ids = [row[id_column] for row in rows if isinstance(row.get(id_column), str) and row[id_column]]
    targets = ([row.get("name") for row in rows
                if isinstance(row.get("name"), str) and row.get("name")]
               if label == "Object" else None)
    nodes = [node_from_row(label, row) for row in rows]
    try:
        events = read_lifecycle_events(
            conn,
            org_id=scope.org_id,
            graph_id=scope.graph_id,
            targets=targets or None,
            target_ids=target_ids or None,
            limit=_FOLDED_PREFETCH_EVENT_BUDGET + 1,
        )
    except LifecycleEventStreamTruncated:
        return None
    # #16224: name-ambiguity and id-pinned target checks require the carrier
    # population for any same-named siblings, matching _folded_candidate_terminal_keys.
    fold_nodes = carrier_population_nodes(
        cur,
        org_id=scope.org_id,
        graph_id=scope.graph_id,
        label=label,
        nodes=nodes,
        events=events,
        max_array_keys=_FOLDED_TERMINAL_KEY_BUDGET,
        drop_vector_payloads=True,
    )
    if fold_nodes is None:
        return None
    folded = apply_event_stream_folds(fold_nodes, events)
    # Siblings used to resolve a name can include requested IDs that failed
    # the Space predicate. Only the original SQL result may supply a hit.
    scoped_ids = set(target_ids)
    return {node.key: node.props for node in folded if node.key in scoped_ids}


def score_record_dense_similarity(
    entity_type: str,
    ids: Sequence[str],
    query_vec: Sequence[float],
    *,
    carried: tuple[str, str] | None = None,
    record_dsn: str | None = None,
    timeout_ms: int | None = None,
) -> dict[str, float]:
    """Compute exact dense cosine similarity from Postgres ``embedding_vec`` (#17348).

    Backfills FTS-only survivors whose FalkorDB node carries no ``embedding``
    property (e.g. ``:Event`` rows and retired-mirror ``:Point``/``:Object``
    rows whose vectors live in Postgres). Queries strictly by the tenant-scoped
    primary key ``(org_id, graph_id, node_key)`` under RLS and fails open to
    ``{}`` when the record is unconfigured, unscoped, or unavailable.
    """
    if entity_type not in ("point", "object", "event") or not ids or not query_vec:
        return {}
    wanted = [str(i) for i in dict.fromkeys(ids) if isinstance(i, str) and i]
    if not wanted:
        return {}
    try:
        qvec = [float(x) for x in query_vec]
    except (TypeError, ValueError):
        return {}
    if not qvec or not all(math.isfinite(v) for v in qvec):
        return {}

    from .record_writer import record_dsn as _resolve_record_dsn

    dsn = record_dsn if record_dsn is not None else _resolve_record_dsn()
    if not dsn:
        return {}
    scope = _resolve_scope(carried)
    if scope is None:
        return {}

    from .record_projection import scope_connection
    from .record_serve import open_record

    literal = "[" + ",".join(repr(v) for v in qvec) + "]"
    bounded_ms = 400
    if timeout_ms is not None:
        try:
            bounded_ms = min(max(int(timeout_ms), 50), 500)
        except (TypeError, ValueError, OverflowError):
            bounded_ms = 400
    wanted_set = set(wanted)
    try:
        with contextlib.closing(
            open_record(dsn, statement_timeout_ms=bounded_ms)
        ) as conn:
            cur = scope_connection(conn, scope.org_id)
            if entity_type == "point":
                cur.execute(
                    "SELECT t.node_key, (t.embedding_vec <=> %s::public.vector) AS dist "
                    "FROM public.point AS t "
                    "WHERE t.org_id = %s AND t.graph_id = %s "
                    "  AND t.node_key = ANY(%s) AND t.embedding_vec IS NOT NULL",
                    (literal, scope.org_id, scope.graph_id, wanted),
                )
            elif entity_type == "object":
                cur.execute(
                    "SELECT coalesce(t.id, t.node_key), "
                    "       (t.embedding_vec <=> %s::public.vector) AS dist "
                    "FROM public.object AS t "
                    "WHERE t.org_id = %s AND t.graph_id = %s "
                    "  AND t.node_key = ANY(%s) AND t.embedding_vec IS NOT NULL",
                    (literal, scope.org_id, scope.graph_id, wanted),
                )
            else:
                cur.execute(
                    "SELECT coalesce(t.event_id, t.node_key), "
                    "       (t.embedding_vec <=> %s::public.vector) AS dist "
                    "FROM public.event AS t "
                    "WHERE t.org_id = %s AND t.graph_id = %s "
                    "  AND t.node_key = ANY(%s) AND t.embedding_vec IS NOT NULL",
                    (literal, scope.org_id, scope.graph_id, wanted),
                )
            rows = cur.fetchall()
    except Exception:  # noqa: BLE001, RUF100 — fail open; dense backfill must never break search
        logging.getLogger(LOG_NAME).debug(
            "score_record_dense_similarity skipped (%s)",
            entity_type,
            exc_info=True,
        )
        return {}

    out: dict[str, float] = {}
    for row in rows or ():
        if not row or row[0] is None or row[1] is None:
            continue
        eid = str(row[0])
        if eid not in wanted_set:
            continue
        try:
            dist = float(row[1])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(dist):
            continue
        sim = max(0.0, min(1.0, 1.0 - dist))
        prev = out.get(eid)
        if prev is None or sim > prev:
            out[eid] = sim
    return out


class _FoldedArmBudget:
    """Keeps the multi-round folded arm inside its share of the read (`#11691`).

    ``statement_timeout`` bounds ONE statement, and the candidate-scoped arm
    issues several statements per round across however many rounds the bind
    budget allows. ``FOLD_ARM_DIVISOR`` fixes each
    statement's share; :meth:`guard` runs before every data statement and
    declines once the arm can no longer leave one full share — the graph
    branch's reserve — on the clock, so no number of rounds spends the reserve.
    """

    def __init__(self, timeout_ms: int | None) -> None:
        self.timeout_ms = timeout_ms
        self.started_at = time.monotonic()
        self.share_ms = (
            record_statement_ms(timeout_ms, FOLD_ARM_DIVISOR)
            if timeout_ms is not None else None)

    def guard(self) -> None:
        if self.timeout_ms is None:
            return
        elapsed_ms = int((time.monotonic() - self.started_at) * 1000.0)
        remaining_ms = int(self.timeout_ms) - elapsed_ms
        # Need room for this statement's full share AND the graph's reserve.
        if remaining_ms < 2 * int(self.share_ms):
            raise RecordVectorDeclined(
                "the folded candidate post-fold exhausted its share of the "
                f"read budget ({self.timeout_ms} ms, keeping "
                f"{self.share_ms} ms for the graph branch)")


def _folded_candidate_terminal_keys(
    conn: Any,
    cur: Any,
    scope: _Scope,
    entity_type: str,
    candidate_ids: Sequence[str],
    excluded_statuses: tuple | None,
    *,
    arm: _FoldedArmBudget | None = None,
    folded_props: dict[str, dict] | None = None,
    unresolved_ids: set[str] | None = None,
) -> set[str] | None:
    """Which of ``candidate_ids`` this label's RECORD fold calls TERMINAL (`#13629`).

    Candidate-scoped counterpart to :func:`_folded_terminal_keys`: reuses the
    EXACT same single homes (`cache_projection.node_from_row`,
    `cache_projection.read_lifecycle_events`,
    `cache_projection.apply_event_stream_folds`,
    `search_engine._status_vocab_for`, and `live.is_position_ended`), but
    fetches ONLY the candidate rows via the primary key (`t.node_key = ANY(%s)`,
    pinned equal to `id` by `chk_*_node_key_is_contract_key`) and replays only
    those candidates' lifecycle events. The `#16224` carrier-population rows a
    name-ambiguity / stale-id decision needs are fetched with
    `record_serve.carrier_population_nodes`, so the fold agrees with the other
    doors; only the candidates' own terminal status is reported.

    When ``folded_props`` is supplied, records each folded candidate's property
    dict keyed by ``node.key`` so lexical hydration reuses the fold without a
    whole-table prefetch.

    Returns ``set()`` with zero queries when ``excluded_statuses == ()`` (and
    ``folded_props is None``) or ``candidate_ids`` is empty. Returns ``None`` if
    the candidate lifecycle-event read hits ``LifecycleEventStreamTruncated``.
    Fail-closed: when ``excluded_statuses != ()``, any candidate id that
    disappears or fails to fold is included in the returned terminal set so it
    cannot leak through unverified.
    """
    if not candidate_ids or (excluded_statuses == () and folded_props is None):
        return set()
    from .cache_projection import (
        LifecycleEventStreamTruncated,
        apply_event_stream_folds,
        node_from_row,
        read_lifecycle_events,
    )
    from .live import is_position_ended
    from .record_serve import carrier_population_nodes
    from .search_engine import _status_vocab_for

    label = entity_type.capitalize()
    table, id_column = LABEL_SERVED[entity_type][0], LABEL_SERVED[entity_type][1]
    if arm is not None:
        arm.guard()
    cur.execute(
        f"SELECT {_fold_prefetch_select(table)} "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s AND t.node_key = ANY(%s) "
        f"AND jsonb_typeof(t.props) = 'object'",
        (scope.org_id, scope.graph_id, list(candidate_ids)),
    )
    rows = _rows_as_dicts(cur)
    valid_rows = [
        row for row in rows
        if isinstance(row.get(id_column), str) and row.get(id_column)
    ]
    nodes = [node_from_row(label, row) for row in valid_rows]
    folded_keys: set[str] = set()
    terminal: set[str] = set()
    if nodes:
        target_ids = [row[id_column] for row in valid_rows]
        targets = (
            [row.get("name") for row in valid_rows
             if isinstance(row.get("name"), str) and row.get("name")]
            if label == "Object" else None
        )
        if arm is not None:
            arm.guard()
        try:
            events = read_lifecycle_events(
                conn, org_id=scope.org_id, graph_id=scope.graph_id,
                targets=targets or None,
                target_ids=target_ids or None,
                limit=_FOLDED_PREFETCH_EVENT_BUDGET + 1)
        except LifecycleEventStreamTruncated:
            return None
        # `#16224`: the name-ambiguity / stale-id decisions are properties of
        # the record's whole Object carrier population, not this candidate
        # window, or the fold disagrees with `read_node`/rebuild.
        if arm is not None:
            arm.guard()
        fold_nodes = carrier_population_nodes(
            cur, org_id=scope.org_id, graph_id=scope.graph_id,
            label=label, nodes=nodes, events=events,
            max_array_keys=_FOLDED_TERMINAL_KEY_BUDGET,
            drop_vector_payloads=True)
        if fold_nodes is None:
            logging.getLogger(LOG_NAME).info(
                "the record's `%s` fold carrier population would bind over "
                "the %d-key bind budget, so this read declines to the graph "
                "branch (a bound, not a degradation)",
                entity_type, _FOLDED_TERMINAL_KEY_BUDGET)
            raise RecordVectorDeclined(
                f"the `{entity_type}` fold carrier population would bind over "
                f"the {_FOLDED_TERMINAL_KEY_BUDGET}-key bind budget")
        folded = apply_event_stream_folds(fold_nodes, events)
        vocabulary, _include_outdated = _status_vocab_for(label)
        excluded = (
            frozenset() if excluded_statuses == ()
            else frozenset(excluded_statuses or vocabulary)
        )
        # Same-name carriers can include quarantined or unrequested rows.
        candidate_set = set(target_ids)
        for node in folded:
            if node.key not in candidate_set:
                continue
            folded_keys.add(node.key)
            if folded_props is not None:
                folded_props[node.key] = node.props
            if not excluded:
                continue
            status = node.props.get("status")
            if isinstance(status, str) and status in excluded:
                terminal.add(node.key)
                continue
            if is_position_ended(
                    is_closed=node.props.get("isClosed"),
                    stage_slot=node.props.get("pipelineSlot")):
                terminal.add(node.key)
                continue
    if excluded_statuses != ():
        for cid in candidate_ids:
            if cid not in folded_keys:
                terminal.add(cid)
                if unresolved_ids is not None:
                    unresolved_ids.add(cid)
    return terminal


def _parse_knn_rows(rows: Sequence[Sequence[Any]]) -> list[tuple[str, float, Any]]:
    """Parse raw ``(key, distance, recency)`` kNN rows, dropping invalid entries."""
    out: list[tuple[str, float, Any]] = []
    for row in rows:
        key = row[0]
        if not isinstance(key, str) or not key:
            # A NULL key is not addressable by the caller (its `id_field` is the
            # join to the graph's node) — dropping it is the same rule the graph
            # leg's `WHERE n.<id_field> IS NOT NULL` applies.
            continue
        try:
            distance = float(row[1])
        except (TypeError, ValueError):
            continue
        out.append((key, distance, row[2] if len(row) > 2 else None))
    return out


def _folded_vector_search(
    conn: Any,
    cur: Any,
    scope: _Scope,
    entity_type: str,
    vec: list[float],
    limit: int,
    *,
    id_column: str,
    table: str,
    kind_filter: str,
    excluded_statuses: tuple | None,
    arm: _FoldedArmBudget,
    halfvec: bool,
    unresolved_ids: set[str] | None = None,
) -> list[tuple[str, float, Any]]:
    """Candidate-scoped HNSW post-folding dense search for folded labels (`#13629`).

    Fetches top-W HNSW candidates (with ``hnsw.iterative_scan`` enabled), folds
    lifecycle status ONLY for those candidates via
    :func:`_folded_candidate_terminal_keys`, and expands W across rounds
    (excluding prior candidates via
    ``t.{id_column} <> ALL(%s)``) until ``limit`` live rows survive or the
    vector-bearing corpus is exhausted. W is bounded by
    :data:`_FOLDED_CANDIDATE_MAX_WINDOW` but never below ``remaining``, so a
    caller limit above the window is served in one round rather than declined
    — unless that window (or the exclusion array) would exceed
    :data:`_FOLDED_TERMINAL_KEY_BUDGET`, which clamps W and declines the read
    once the exclusion array would pass the budget.
    """
    target_limit = int(limit)
    base_where = [
        "t.embedding_vec IS NOT NULL",
        f"t.{id_column} IS NOT NULL AND t.{id_column} <> ''",
    ]
    if kind_filter:
        base_where.append(kind_filter)
    base_predicate = " AND ".join(base_where)
    _pref = _space_prefilter(scope)
    _count_predicate = base_predicate
    _count_params_tail: tuple[Any, ...] = ()
    if _pref is not None:
        _count_predicate = f"{base_predicate} AND {_pref[0]}"
        _count_params_tail = _pref[1]
    cur.execute("SELECT set_config('hnsw.iterative_scan', %s, true)",
                (HNSW_ITERATIVE_SCAN,))

    if excluded_statuses == ():
        statement = knn_statement(entity_type, scope, vec, target_limit,
                                  where=base_where, halfvec=halfvec)
        if statement is None:
            return []
        sql, params = statement
        arm.guard()
        cur.execute(sql, params)
        raw_rows = cur.fetchall()
        if len(raw_rows) < target_limit:
            arm.guard()
            cur.execute(
                f"SELECT count(*) FROM public.{table} AS t "
                f"WHERE t.org_id = %s AND t.graph_id = %s AND {_count_predicate}",
                (scope.org_id, scope.graph_id, *_count_params_tail),
            )
            counted = cur.fetchone()
            available = int(counted[0]) if counted else 0
            if available > len(raw_rows):
                raise VectorShortfall(
                    f"the record's dense leg returned {len(raw_rows)} of the "
                    f"{available} rows `{entity_type}` selects "
                    f"(limit {target_limit}, hnsw.iterative_scan="
                    f"{HNSW_ITERATIVE_SCAN}) — a SHORT answer, not a small "
                    "corpus")
        return _parse_knn_rows(raw_rows)

    survivors: list[tuple[str, float, Any]] = []
    seen_ids: list[str] = []
    seen_set: set[str] = set()
    round_idx = 0
    while len(survivors) < target_limit:
        remaining = target_limit - len(survivors)
        mult = _FOLDED_CANDIDATE_OVERFETCH * (2 ** round_idx)
        window = min(
            max(
                remaining,
                min(max(remaining * mult, _FOLDED_CANDIDATE_MIN_WINDOW),
                    _FOLDED_CANDIDATE_MAX_WINDOW),
            ),
            _FOLDED_TERMINAL_KEY_BUDGET,
        )
        # The budget bounds the KEYS ONE STATEMENT BINDS: the kNN's exclusion
        # array (every id already seen) and this round's candidate fold (up to
        # `window` ids, clamped above). Decline once the exclusion array would
        # pass it; the round-1 window is clamped above so it never can.
        if len(seen_ids) > _FOLDED_TERMINAL_KEY_BUDGET:
            logging.getLogger(LOG_NAME).info(
                "the record's fold bound %d `%s` keys — over the %d-key bind "
                "budget, so this read declines to the graph branch (a bound, "
                "not a degradation)",
                len(seen_ids), entity_type, _FOLDED_TERMINAL_KEY_BUDGET)
            raise RecordVectorDeclined(
                f"the folded `{entity_type}` set holds {len(seen_ids)} keys, "
                f"over the {_FOLDED_TERMINAL_KEY_BUDGET}-key bind budget")
        round_where = list(base_where)
        round_key_params: list[Any] = []
        if seen_ids:
            round_where.append(f"t.{id_column} <> ALL(%s)")
            round_key_params.append(list(seen_ids))
        statement = knn_statement(entity_type, scope, vec, window,
                                  where=round_where, key_params=round_key_params,
                                  halfvec=halfvec)
        if statement is None:
            return []
        sql, params = statement
        arm.guard()
        cur.execute(sql, params)
        batch = cur.fetchall()
        batch_entries = _parse_knn_rows(batch)
        seen_before = len(seen_set)
        new_ids: list[str] = []
        for entry in batch_entries:
            if entry[0] not in seen_set:
                seen_set.add(entry[0])
                seen_ids.append(entry[0])
                new_ids.append(entry[0])
        if new_ids:
            terminal = _folded_candidate_terminal_keys(
                conn, cur, scope, entity_type, new_ids, excluded_statuses,
                arm=arm, unresolved_ids=unresolved_ids)
            if terminal is None:
                logging.getLogger(LOG_NAME).info(
                    "the record's `%s` fold prefetch is over its event "
                    "budget, so this read declines to the graph branch (a "
                    "bound, not a degradation)", entity_type)
                raise RecordVectorDeclined(
                    f"the `{entity_type}` fold prefetch is over its "
                    f"event budget ({_FOLDED_PREFETCH_EVENT_BUDGET} events)")
            survivors.extend(entry for entry in batch_entries if entry[0] not in terminal)
        if len(survivors) >= target_limit:
            break
        if len(batch) < window:
            arm.guard()
            cur.execute(
                f"SELECT count(*) FROM public.{table} AS t "
                f"WHERE t.org_id = %s AND t.graph_id = %s AND {_count_predicate}",
                (scope.org_id, scope.graph_id, *_count_params_tail),
            )
            counted = cur.fetchone()
            total_with_vec = int(counted[0]) if counted else 0
            if total_with_vec > len(seen_set):
                raise VectorShortfall(
                    f"the record's dense leg returned {len(seen_set)} of the "
                    f"{total_with_vec} rows `{entity_type}` selects "
                    f"(window {window}, hnsw.iterative_scan="
                    f"{HNSW_ITERATIVE_SCAN}) — a SHORT answer, not a small "
                    "corpus")
            break
        if len(seen_set) == seen_before:
            raise RecordVectorDeclined(
                f"the `{entity_type}` candidate post-fold made no progress "
                f"({len(seen_set)} candidates, "
                f"{len(survivors)}/{target_limit} live rows)")
        round_idx += 1
    # Halfvec windows can overlap in float32 distance. Rank the full final
    # batch with earlier survivors, using the caller's tie-break before slicing.
    from .search_engine import recency_tie_key

    survivors.sort(key=lambda row: recency_tie_key(row[2], row[0]), reverse=True)
    # PostgreSQL orders NaN (zero-vector cosine on a sequential scan) last.
    survivors.sort(key=lambda row: math.inf if math.isnan(row[1]) else row[1])
    return survivors[:target_limit]


def _props_terminal_keys(
    cur: Any,
    scope: _Scope,
    entity_type: str,
    excluded_statuses: tuple | None,
) -> list[str] | None:
    """Terminal keys for a ``_PROPS_STATUS`` label (e.g. ``event``) (#16675).

    Reads ONLY the terminal row keys directly from ``public.<table>.props``
    (status word + position axis), never transferring live rows and never
    scanning ``public.journal_event``. Used by callers whose RPC takes an
    explicit ``p_excluded_keys`` array (``record_lexical_search_event``).

    Returns ``[]`` with zero queries when ``excluded_statuses == ()`` (the
    audit opt-in), or ``None`` if the terminal-key set exceeds
    :data:`_FOLDED_TERMINAL_KEY_BUDGET`.
    """
    if excluded_statuses == ():
        return []
    from .record_projection import _terminal_position_sql
    from .search_engine import _status_vocab_for

    table, id_column = LABEL_SERVED[entity_type][0], LABEL_SERVED[entity_type][1]
    vocabulary, _include_outdated = _status_vocab_for(entity_type.capitalize())
    literal = ", ".join(_sql_literal(value) for value in sorted(
        excluded_statuses or vocabulary))
    cur.execute(
        f"SELECT t.{id_column} "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"  AND t.{id_column} IS NOT NULL AND t.{id_column} <> '' "
        f"  AND (coalesce(t.props->>'status', '') IN ({literal}) "
        f"       OR ({_terminal_position_sql('t')})) "
        f"LIMIT %s",
        (scope.org_id, scope.graph_id, _FOLDED_TERMINAL_KEY_BUDGET + 1),
    )
    rows = cur.fetchall()
    if len(rows) > _FOLDED_TERMINAL_KEY_BUDGET:
        return None
    return [row[0] for row in rows if isinstance(row[0], str) and row[0]]


def _props_candidate_terminal_keys(
    cur: Any,
    scope: _Scope,
    entity_type: str,
    candidate_node_keys: Sequence[str],
    excluded_statuses: tuple | None,
) -> set[str]:
    """Candidate-scoped terminal-key check for ``_PROPS_STATUS`` labels (e.g. ``event``).

    Primary-key counterpart to :func:`_props_terminal_keys`: checks ONLY the
    bounded candidate window returned by GIN lexical search via
    ``t.node_key = ANY(%s)`` (the PK `(org_id, graph_id, node_key)`) instead of
    sequentially scanning every row's JSONB ``props`` in ``public.event``
    (measured on live-v4: 498 ms full-table scan -> <2 ms PK lookup).

    Returns the set of terminal keys (both ``hit_key`` and ``node_key``) so the
    caller can filter survivors reliably even if a legacy row's ``event_id``
    differs from ``node_key``. Returns ``set()`` with zero queries when
    ``excluded_statuses == ()`` or ``candidate_node_keys`` is empty.
    """
    if excluded_statuses == () or not candidate_node_keys:
        return set()
    from .record_projection import _terminal_position_sql
    from .search_engine import _status_vocab_for

    table, id_column = LABEL_SERVED[entity_type][0], LABEL_SERVED[entity_type][1]
    vocabulary, _include_outdated = _status_vocab_for(entity_type.capitalize())
    literal = ", ".join(_sql_literal(value) for value in sorted(
        excluded_statuses or vocabulary))
    cur.execute(
        f"SELECT coalesce(t.{id_column}, t.node_key), t.node_key "
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"  AND t.node_key = ANY(%s) "
        f"  AND (coalesce(t.props->>'status', '') IN ({literal}) "
        f"       OR ({_terminal_position_sql('t')}))",
        (scope.org_id, scope.graph_id, list(candidate_node_keys)),
    )
    terminal: set[str] = set()
    for row in cur.fetchall():
        if not row:
            continue
        for val in row[:2]:
            if isinstance(val, str) and val:
                terminal.add(val)
    return terminal


def _recency_sql(columns: tuple[str | None, str | None], alias: str = "t") -> str:
    """The recency projection, mirroring `search_engine.recency_key_expr`.

    The graph's expression is ``CASE WHEN coalesce(updatedAt, '') = '' THEN
    coalesce(createdAt, '') ELSE updatedAt END``, and the CASE (not a plain
    ``coalesce``) is load-bearing there: a ``coalesce`` stops at the first
    NON-NULL, so an ``updatedAt`` of ``''`` would suppress a valid ``createdAt``
    and sort the row as OLDEST in the window while the tie-break called it
    NEWEST. The same shape is emitted here, over the record's snake_case columns,
    so the two legs hand the caller's ONE sort the same key.
    """
    updated, created = columns
    if updated is None:
        return "''"
    if created is None:
        return f"coalesce({alias}.{updated}, '')"
    return (
        f"CASE WHEN coalesce({alias}.{updated}, '') = '' "
        f"THEN coalesce({alias}.{created}, '') ELSE {alias}.{updated} END"
    )


def cutover_armed() -> bool:
    """Is the dense leg's CUTOVER armed? **Default YES** — see :data:`ARMING_ENV`.

    ⛔ PUBLIC, and a separate question from :func:`armed`, because one consumer
    outside this module must ask it: `projection.vector_index_retired()` gates
    both the `#4997` log LEVEL and the RETIREMENT itself on whether a replacement
    actually answers the dense read. A DSN alone stopped being that answer when
    this switch was added (#11660 review round 6, P1-3), and the retirement's
    dependence on the same answer is round 4's P1: dropping the in-graph index
    while nothing replaces it leaves the store with NEITHER an ANN index NOR a
    record leg — every dense read a brute-force `:Point` scan recording
    `scan_fallback`. One predicate, three consumers, no second opinion.
    """
    from .env_truthy import env_flag

    # #13610: default ON, an explicit falsy is the rollback. See ARMING_DEFAULT
    # for why the default moved and why moving it is safe.
    return env_flag(ARMING_ENV, ARMING_DEFAULT)


#: Where this process's tenant journal lives — the SECOND input a coverage check
#: needs. `journal_coverage` reads the RECORD; the journal's own enumeration is
#: the caller's fact, and on the read path nobody holds it (the searcher has the
#: record's `(org_id, graph_id)`, never the cache graph name the journal path is
#: derived from). So the operator DECLARES it — the same declaration discipline
#: `TORTOISE_RECORD_SINGLE_TENANT` already takes, and for the same reason: a
#: wrong guess about which tenant this process serves would gate the wrong one.
#:
#: Unset is NOT an error and NOT a silent skip: the gate CANNOT answer without
#: it, so `journal_ready` returns "not enforced" and a WARNING is emitted once per
#: process naming exactly what is unchecked (see :func:`journal_ready`).
#:
#: ⛔ THE DECLARATION IS SUBJECT TO `#9192`'s RULE, and this module ENFORCES it
#: rather than repeating its name: a journal path is process-global, so it can
#: only describe ONE tenant. `journal_ready` therefore refuses to apply it unless
#: the deployment declared single tenancy
#: (`single_tenant_declared()`, `TORTOISE_RECORD_SINGLE_TENANT=1`) — on a process
#: serving several tenants the comparison would be tenant A's journal against
#: tenant B's rows, which `record_writer`'s own docstring calls "not a weaker
#: answer than the scope — it is a WRONG one, and it fails silently". The
#: direction is `#9192`'s: NOT READY (and one warning naming the declaration),
#: because a check that cannot be applied to this tenant must never report that
#: tenant as complete. The consequence is stated where it bites: an armed
#: MULTI-TENANT deployment keeps the graph branch until the journal can be
#: resolved PER SCOPE rather than from the environment (#13366).
RECORD_JOURNAL_ENV = "TORTOISE_RECORD_JOURNAL"

#: How long one tenant's readiness verdict is trusted. A coverage read is one
#: aggregate over `journal_event`, but this gate runs on EVERY read construction,
#: and a search must not pay a round trip it does not need. 30 s bounds how long
#: a record that has just fallen behind can still be served by the dense leg —
#: and a positive verdict is the only one that can be wrong in that direction
#: (a NEGATIVE verdict keeps the graph branch, which is always correct).
READINESS_TTL_SECONDS = 30.0

#: `(dsn, org, graph, journal) -> (checked_at, ready)`.
_READINESS: dict[tuple[str, str, str, str], tuple[float, bool]] = {}
_READINESS_LOCK = threading.Lock()


def _readiness_key(scope: _Scope, record_dsn: str | None) -> tuple[str, str, str, str] | None:
    """The cache key, or ``None`` when the DSN cannot be resolved.

    ⛔ A MALFORMED DSN IS "NOT READY", not an exception into the search path.
    `searcher` resolves the DSN before calling this, so the arm is unreachable
    from there — but this function is also reachable from the public
    :func:`journal_ready`, and the read path's rule is that a check which cannot
    run keeps the graph branch (it never turns a search into a 500).
    """
    # The DSN is keyed by its FINGERPRINT, never by value (#2903/#2796): this
    # dict is process-global and a raw DSN is secret material.
    from .record_writer import dsn_fingerprint
    from .record_writer import record_dsn as _resolve

    try:
        dsn = _resolve(record_dsn) or ""
    except Exception:
        return None
    return (dsn_fingerprint(dsn) if dsn else "", scope.org_id,
            scope.graph_id, os.environ.get(RECORD_JOURNAL_ENV, ""))


def reset_readiness_cache() -> None:
    """Forget every readiness verdict. For tests, and for an operator who has
    just completed a backfill and does not want to wait out the TTL."""
    with _READINESS_LOCK:
        _READINESS.clear()


def journal_ready(scope: _Scope, *, record_dsn: str | None = None,
                  now: float | None = None,
                  timeout_ms: int | None = None) -> bool:
    """Does the record hold this tenant's journal? The dense leg's gate (#13331).

    `ARMING_ENV` is a DEPLOYMENT switch; this is the per-tenant CONDITION that
    keeps it honest. Requirement 5 of `#13331`: *"do not arm the dense leg for a
    tenant whose backfill is incomplete."* The record is a fold of the journal,
    so a fold that is short of positions is a corpus that is short of memories
    — and the dense leg would answer from it with `mechanism=pgvector,
    reason=ok`, which is the silent-invisibility class `#5090` Q2 forbids.

    THE CHECK IS EXACT AND IT NEEDS BOTH SIDES: `journal_event`'s positions (the
    RECORD) against the journal's own enumeration (`EventLog.position()`), which
    is the number a replay numbers against. The read path holds only the
    record's `(org_id, graph_id)` — the journal path is derived from the CACHE
    graph's name, which this scope does not carry — so the operator DECLARES the
    path (:data:`RECORD_JOURNAL_ENV`), the same declaration discipline
    `TORTOISE_RECORD_SINGLE_TENANT` takes and for the same reason.

    ⛔ WITHOUT THE DECLARATION THE CHECK CANNOT RUN, and this is stated rather
    than papered over. The tempting record-only fallback is WRONG in both
    directions and is therefore not implemented:

    * requiring a contiguous prefix from 1 would refuse EVERY live-write tenant —
      a fresh graph is seeded at its journal's floor and legitimately starts at
      position N > 1 (`record_runner.read_checkpoint`'s `allocated` arm exists
      for exactly that shape), so the gate would disable the very population
      this issue is about;
    * accepting any contiguous suffix would never catch an incomplete backfill,
      which is the defect the gate exists for.

    So an undeclared journal returns ``True`` (the deployment switch decides, as
    it did before this issue) and emits ONE WARNING per process naming what is
    unchecked. The arming procedure makes the declaration part of the act: read
    `python -m tortoise record-reconcile --journal <path>` (it exits 3 with
    `verdict=unprojected_journal` while the record lags, and it REFUSES the leg
    with exit 2 rather than reporting a clean pass when the path cannot be
    counted), then declare the path AND `TORTOISE_RECORD_SINGLE_TENANT=1` for
    any tenant the leg is armed for — the second is what lets the declaration be
    applied at all (see below).

    FAIL-CLOSED once declared: an unreadable journal, an unreadable record, a
    missing dependency — every failure keeps the graph branch, which is a correct
    answer (`#11642` P1), and a check that cannot run must never be read as
    "ready".

    ⛔ THE MEASUREMENT IS BOUND BY THE READ'S OWN BUDGET (`timeout_ms`), because
    it runs on the REQUEST's thread *before* :func:`searcher` returns; an
    unbounded read here is the `#11691` defect re-opened one function above the
    fix for it. See :func:`_measure_readiness`.

    ⛔ AND THE DECLARATION MUST BE APPLICABLE TO THIS TENANT, or it is not
    applied (the `#9192` rule, ENFORCED here rather than cited): a
    process-global journal path describes ONE tenant, so on a process that did
    not declare single tenancy
    (:func:`tortoise.record_writer.single_tenant_declared`) the comparison would
    be one tenant's journal against another tenant's rows. That is not a weaker
    answer than the scope, it is a WRONG one, and it fails silently — so this
    returns ``False`` with ONE warning naming `TORTOISE_RECORD_SINGLE_TENANT`.
    The graph branch answers instead, which is `#11642` P1's correct answer,
    until the journal can be resolved per scope (#13366).

    ⛔ THE COUNT COMES FROM `EventLog.position_readonly()`, never from
    `EventLog.position()` (#13331 review F2): the latter takes the append lock
    and opens the journal for WRITING, so a read-shaped call on the request
    thread could suppress the `seq` of a concurrent live write for 30 s (the
    `_FLOCK_UNHEALTHY` amplification) and would need write permission on a
    journal a reader is legitimately mounting read-only. A journal path that
    does not EXIST is "not measured" (``None``), never "0 records, so nothing is
    missing" — the false PASS of review F3/B.
    """
    if not os.environ.get(RECORD_JOURNAL_ENV):
        _warn_readiness_undeclared()
        return True
    if not _journal_declaration_applies():
        return False
    clock = time.monotonic() if now is None else now
    key = _readiness_key(scope, record_dsn)
    if key is None:
        return False
    with _READINESS_LOCK:
        cached = _READINESS.get(key)
    if cached is not None and clock - cached[0] < READINESS_TTL_SECONDS:
        return cached[1]
    ready = _measure_readiness(scope, record_dsn=record_dsn,
                               timeout_ms=timeout_ms)
    with _READINESS_LOCK:
        _READINESS[key] = (clock, ready)
    return ready


#: One warning per process, not one per read.
_WARNED_UNDECLARED = False
_WARN_LOCK = threading.Lock()


def _warn_readiness_undeclared() -> None:
    global _WARNED_UNDECLARED
    with _WARN_LOCK:
        if _WARNED_UNDECLARED:
            return
        _WARNED_UNDECLARED = True
    logging.getLogger(LOG_NAME).warning(
        "record dense leg: %s is armed but %s is unset, so the PER-TENANT "
        "backfill-coverage gate cannot run — the leg will serve any tenant the "
        "deployment switch admits, including one whose record is short of "
        "journal positions (#13331 requirement 5, #5090 Q2). Declare the "
        "tenant's journal path and re-check with `python -m tortoise "
        "record-reconcile --journal <path>` before arming a tenant",
        ARMING_ENV, RECORD_JOURNAL_ENV)


def _journal_declaration_applies() -> bool:
    """May this process's journal declaration be applied to a tenant at all?

    ⛔ ONE PATH, PROCESS-GLOBAL, THEREFORE ONE TENANT (#9192). The env pair
    `TORTOISE_RECORD_ORG`/`TORTOISE_RECORD_GRAPH` is gated exactly this way by
    :func:`tortoise.record_writer.single_tenant_declared`, whose docstring states
    the reason verbatim: *"it can only be correct where the process serves one
    graph … on a process serving several tenants it is not a weaker answer than
    the scope — it is a WRONG one, and it fails silently."* `journal_ready`
    measures THIS tenant's rows against the journal the declaration names, so a
    declaration that does not apply to this tenant must not produce a verdict
    about it: ``False`` keeps the graph branch (a correct answer, `#11642` P1),
    while ``True`` would be a false PASS over a tenant nobody measured.

    Unset AND unimportable are the same answer (not applicable): this runs on
    the SEARCH path, where a missing arming module is not worth a raise.
    """
    try:
        from .record_writer import single_tenant_declared
    except Exception:  # noqa: BLE001, RUF100 — an unimportable arming module is "unarmed"
        return False
    try:
        applies = bool(single_tenant_declared())
    except Exception:  # noqa: BLE001, RUF100 — a raising declaration is not a declaration
        return False
    if not applies:
        _warn_readiness_multitenant()
    return applies


#: One warning per process for the multi-tenant refusal, like the undeclared one.
_WARNED_MULTITENANT = False

#: A THIRD absence, and the one an operator is most likely to cause: the journal
#: IS declared and the tenancy IS declared, but the path cannot be counted
#: (a typo, a reader deployment that does not mount the writer's volume). Keyed
#: by path so the message can name the one to fix.
_WARNED_UNMEASURABLE: set[str] = set()


#: A FOURTH absence: the journal was COUNTED, and the count contradicts the
#: record (it enumerates no records while the record holds rows). Keyed by path
#: like `_WARNED_UNMEASURABLE`, and reported for the same reason.
_WARNED_CONTRADICTORY: set[str] = set()


def _warn_readiness_unmeasurable(path: str | None) -> None:
    """Say ONCE PER PATH that a declared journal could not be counted.

    ⛔ WARNING, not DEBUG (#13331 review F2, point 3). The gate is CORRECTLY
    off — a check that cannot run is not ready — but this is the one failure the
    operator CAUSED, by declaring a path, and it was the quietest of the three:
    "nothing declared" warns (`_warn_readiness_undeclared`) and "cannot be
    attributed" warns (`_warn_readiness_multitenant`), so a typo in the path was
    the only way to disable the dense leg with nothing in the default log. The
    review priced exactly that: *"the dense leg is silently off for ever on that
    box with no operator-visible signal in the default log level"*. Once per
    path, because a read path must not log per read.
    """
    key = path or ""
    with _WARN_LOCK:
        if key in _WARNED_UNMEASURABLE:
            return
        _WARNED_UNMEASURABLE.add(key)
    logging.getLogger(LOG_NAME).warning(
        "record dense leg: %s declares %r, which this process cannot count — "
        "it is missing, unreadable, or not a regular file. An uncountable "
        "journal is NOT an empty one, so every tenant keeps the graph branch "
        "until the path is fixed (#13331, #5090 Q2). Reported once per path.",
        RECORD_JOURNAL_ENV, key)


def _warn_readiness_contradictory(path: str | None, cov) -> None:
    """Say ONCE PER PATH that a counted journal CONTRADICTS the record.

    ⛔ A LEG THAT IS CORRECTLY OFF MUST NOT BE SILENTLY OFF — the same rule
    `_warn_readiness_unmeasurable` states, for the shape one branch over
    (#13345 review P2). Here the journal WAS counted and the count cannot be the
    one behind this tenant's rows, so `JournalCoverage.unprojected` refuses to
    answer and the gate keeps the graph branch. Without this, declaring a
    rotated, replaced or freshly-truncated path would disable the dense leg for
    ever with nothing in the default log — the failure an operator caused
    THEMSELVES being the quietest one, which review F2 point 3 already priced.

    ⛔ THE REASON IS THE COVERAGE'S OWN (#13345 review F2), not a sentence
    re-spelled here. The first cut hardcoded "enumerates NO records", which was
    the whole vocabulary when the empty-journal shape was the only one guarded;
    the guard now refuses ANY record holding more positions than its journal
    enumerates (a rotated file that has since received a few lines), and a
    message that names the empty case for a 100-row record would send the
    operator looking for an empty file. Quoting the reading is also what
    `record_reconcile.log_result` does, so the log and the reconcile line cannot
    describe one contradiction in two ways.
    """
    key = path or ""
    with _WARN_LOCK:
        if key in _WARNED_CONTRADICTORY:
            return
        _WARNED_CONTRADICTORY.add(key)
    logging.getLogger(LOG_NAME).warning(
        "record dense leg: %s declares %r, which CONTRADICTS this tenant's "
        "record — %s. Its lag cannot be measured, so every tenant keeps the "
        "graph branch (a correct answer, #11642 P1) until the declaration "
        "names the right file (#13371, #13345). Reported once per path.",
        RECORD_JOURNAL_ENV, key, cov.unprojected_unknown_reason)


def _warn_readiness_multitenant() -> None:
    """Say ONCE PER PROCESS that one journal cannot serve several tenants.

    ⛔ IT NAMES THE DECLARATION IN PROSE AND NEVER READS IT (#9192's reader
    pin). This module must not touch the process-global tenant variables —
    `tests/test_9192_tenant_armed_by_request.py::
    test_the_env_pair_has_no_reader_outside_the_gated_resolver` allows those
    literals only inside `record_writer`'s gated resolver, and the earlier cut
    of this warning imported `RECORD_SINGLE_TENANT_ENV` to format its message.
    That import is a READER as far as the AST pin can tell, and it is the exact
    shape the pin exists to refuse (a copy of the read shape beside the gate).
    Naming the variable in an operator message is not a read — `cache_leg.py`
    already spells it the same way — and the only thing this function needs is
    the WORD the operator can search for, never the value.
    """
    global _WARNED_MULTITENANT
    with _WARN_LOCK:
        if _WARNED_MULTITENANT:
            return
        _WARNED_MULTITENANT = True

    logging.getLogger(LOG_NAME).warning(
        "record dense leg: %s names ONE journal, but this process did not "
        "declare single tenancy (TORTOISE_RECORD_SINGLE_TENANT is unset), so "
        "the per-tenant backfill "
        "coverage of EACH tenant cannot be measured — comparing one tenant's "
        "journal against another tenant's rows is a wrong answer, not a weak "
        "one (#9192). Every tenant on this process keeps the graph branch, "
        "which is a correct answer, until the journal is declared per tenant "
        "(#13366); set TORTOISE_RECORD_SINGLE_TENANT=1 ONLY in a process that "
        "serves one graph",
        RECORD_JOURNAL_ENV)


def _measure_readiness(scope: _Scope, *, record_dsn: str | None,
                       timeout_ms: int | None = None) -> bool:
    """The coverage read behind :func:`journal_ready`. Never raises.

    ⛔ ``present > 0`` IS PART OF THE ANSWER, not a formality: `contiguous` is
    true for an EMPTY record (there is no hole to find), so without it a tenant
    whose backfill never ran would read as ready and be served an empty dense
    leg as though it were a small corpus.

    ⛔ BOUNDED BY THE READ'S BUDGET, AND ONLY THE STATEMENT IT NEEDS (#13331
    review F3). This runs on the REQUEST's thread, before :func:`searcher`
    returns, so an unbounded door here is the `#11691` defect one function above
    the fix for it: the door's ceiling is ``RECORD_STATEMENT_TIMEOUT_MS`` (15 s)
    and the read's own budget is typically 500 ms, so a wedged record could
    stall the request for the door's ceiling *before* the leg's budget existed
    at all. Two things keep that shut, and both are needed:

    * the budget is DIVIDED by :func:`record_statement_ms` — the same one
      convention :func:`vector_search` uses — and reaches the door as its
      ``statement_timeout_ms``, so the read's budget TIGHTENS the ceiling and
      never widens it;
    * ``want_gap=False``: :func:`journal_coverage` otherwise issues a SECOND
      statement (``_FIRST_GAP_SQL``) whose answer this function never reads —
      readiness asks only ``unprojected`` and ``present``. Issuing it would
      spend the read's budget on a fact nobody consumes.

    ⛔ AND IT IS ``_FIRST_GAP_SQL`` AND NOTHING ELSE THAT ``want_gap`` SWITCHES
    OFF (#14002 review cycle 4, P3-3). Every coverage read still issues
    ``CURSOR_PRESENCE_SQL`` (plus its savepoint bookkeeping) to classify the
    journal, because ``unprojected`` — the ONE thing this gate reads — depends on
    that classification: :attr:`JournalCoverage.unprojected_unknown_reason`
    refuses ``present > enumerated`` unless the record owns the ordinal, and on a
    cut-over graph that shape is the HEALTHY one. Gating the classification on
    ``want_gap`` would therefore re-arm the cycle-2 P1 this change exists to
    close (the dense leg disarmed for ever on every cut-over graph), so the cost
    of this gate is two statements plus the savepoint, never one. Stated because
    the budget rule here is what the neighbouring refusals cite.

    ⛔ AND THE JOURNAL IS COUNTED READ-ONLY (#13331 review F2).
    `EventLog.position_readonly()` is `position()` without its side effects: no
    append lock (so a wedged peer cannot park this call, and a timeout here can
    never stamp the path `_FLOCK_UNHEALTHY` and suppress a concurrent writer's
    `seq` for 30 s), no ``a+b`` open (so a journal mounted READ-ONLY is
    countable instead of an endless `OSError`), and ``None`` for a path it could
    not count — which is this function's ``False``, not the ``0`` that would read
    as "the journal is empty, so the record holds all of it" (review F3/B).
    """
    path = os.environ.get(RECORD_JOURNAL_ENV)
    try:
        from .log import EventLog

        enumerated = EventLog(path).position_readonly()
    except Exception as exc:
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: the declared journal %r could not be counted "
            "(%s) — keeping the graph branch", path, type(exc).__name__)
        return False
    if enumerated is None:
        # ⛔ NOT ZERO (#13331 review F3/B). A declared path that does not exist
        # is the shape a mistyped value or an unmounted volume takes, and a `0`
        # here makes `unprojected` 0 for any tenant whose record holds a row —
        # i.e. the gate reports a journal it never counted as fully projected.
        # WARNED once per path, not DEBUG: see `_warn_readiness_unmeasurable`.
        _warn_readiness_unmeasurable(path)
        return False
    conn = None
    try:
        from .record_projection import journal_coverage
        from .record_serve import open_record

        # ⚠️ TWO CALL SHAPES ON PURPOSE, as in `vector_search`: with no budget
        # the door is asked exactly as it was before this fix (no kwarg, the
        # door's own bound), so the unbudgeted callers and the one-argument
        # doubles that stub this door stay honest about what is asked for.
        conn = (open_record(record_dsn) if timeout_ms is None
                else open_record(record_dsn,
                                 statement_timeout_ms=record_statement_ms(timeout_ms)))
        cov = journal_coverage(conn, org_id=scope.org_id,
                               graph_id=scope.graph_id,
                               enumerated=enumerated,
                               want_gap=False)
    except Exception as exc:
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: the coverage check could not answer (%s) — "
            "keeping the graph branch", type(exc).__name__)
        return False
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
    # Exact: no position the journal enumerates may be missing from the record.
    # `present > 0` guards the shape where the journal itself is empty (a brand
    # new tenant whose first live write has not landed): there is nothing to
    # serve, and the graph branch is the correct answer.
    # ⛔ `unprojected` answers `None` — never `0` — when the reading is not a
    # measurement, and the JOURNAL-AHEAD-IMPOSSIBLE shape is one of them: a
    # record holding MORE positions than its journal enumerates cannot be a
    # fold of that journal (it is the empty-journal case when the journal
    # enumerates none, and a rotated/replaced file when it enumerates fewer
    # than the record holds), so `max(enumerated - within_prefix, 0)` there is a
    # detectable contradiction, and `== 0` below would arm the dense leg on the
    # strength of it (JournalCoverage.unprojected_unknown_reason,
    # #13371/#13345 P2/F2). The `None` cannot come
    # from an uncountable journal here — that arm returned above — so it is
    # exactly that contradiction, and it is REPORTED rather than silently off.
    # ⛔ AND IT IS NOT THAT CONTRADICTION ON A CUT-OVER GRAPH (#14002): there the
    # journal stops being appended to while the record keeps gaining positions, so
    # `present > enumerated` is the HEALTHY shape and `journal_coverage` answers
    # `unprojected == 0` (`JournalCoverage.journal_is_export`). Without that, this
    # gate read the cutover as a contradiction and kept the graph branch for ever —
    # disarming the very leg the record exists to serve, with a WARNING claiming
    # the journal could not have fed the record.
    if cov.unprojected is None:
        _warn_readiness_contradictory(path, cov)
        return False
    return cov.unprojected == 0 and cov.present > 0


#: The shape `run_vector_query` consumes for BOTH legs: ``(id, distance,
#: recency)`` rows, or ``None`` for "this label is not served here". The FOURTH
#: positional argument is the caller's `#689` `excluded_statuses` — declared so a
#: reader of the annotation cannot conclude the status filter is unavailable
#: (#11660 review round 6, P3-7).
DenseSearcher = Callable[
    [str, Sequence[float], int, tuple | None],
    list[tuple[str, float, Any]] | None,
]


class RecordAnswer(list):
    """The record's dense answer, CARRYING that it is the whole answer (#13610).

    A ``list`` subclass, not a new result type: every consumer already reads the
    leg as a list of rows, and the only new fact is one the caller cannot
    otherwise see — **whether an EMPTY answer is the answer**.

    ⛔ WHY A MARKER IS NEEDED AT ALL. Before the contract the record is a fold
    with no backfill, so an empty record answer legitimately meant "ask the
    graph, which holds the payload" — `run_vector_query` falls through on
    ``[]`` and records ``scan_fallback``. After the contract (`coverage`
    verified) the mirror has stopped, so the graph's cohort is FROZEN at the
    contract instant: falling through on an empty record answer returns a
    SMALLER cohort, labelled as an index fallback. ``coverage()`` verified and
    ``vector_search()`` returning ``[]`` is a complete, honest "nothing
    matches", and the two cases are indistinguishable from the rows alone.

    So the searcher stamps the contracted case, and only that case. A caller
    that does not know this class (a graph-only leg, a test double) is
    unaffected: it sees a plain list.
    """


def searcher(
    record_dsn: str | None = None,
    carried: tuple[str, str] | None = None,
    timeout_ms: int | None = None,
    graph_population: Callable[[str], int | None] | None = None,
    graph_vector_ids: Callable[[str, int], Sequence[str] | None] | None = None,
    source_hits: dict[str, dict] | None = None,
) -> DenseSearcher | None:
    """A dense searcher bound to this request's tenant, or ``None`` when unarmed.

    The returned callable has the signature
    ``search(entity_type, query_vec, limit, excluded_statuses=None) ->
    [(id, distance, recency), …]`` and its shape is deliberately the SHAPE THE
    CYPHER YIELD PRODUCED, so `run_vector_query`'s single ordering pass consumes
    both legs identically and the ranking cannot drift between them by
    construction.

    ⛔ THE FOURTH PARAMETER IS NOT OPTIONAL IN THE CONTRACT (#11660 review round
    6, P3-7): ``excluded_statuses`` is the caller's `#689` terminal-status
    exclusion (`None` = exclude the default set, `()` = the audit opt-in that
    emits no clause). A caller following a three-argument description would not
    know the status filter exists, and the graph branches apply it on every
    Point read — so leaving it out is how the two legs start answering different
    populations again.

    ``carried`` is the request's ``(org_id, graph_id)`` when the caller holds it
    BY VALUE — the hosted REST lane's shape, where the tenant rides the SDK
    rather than a ContextVar. It is threaded to
    :func:`tortoise.record_writer.record_tenant_effective`, so both doors resolve
    identically; see :func:`_resolve_scope` for why reading the ContextVar alone
    would leave a whole lane unserved.

    ``None`` means "not armed" for every reason there is: no DSN, no tenant from
    either door, no driver. The caller takes the graph branch in all of them — it
    is the branch that has always answered, and the payload has not moved out of
    the graph.

    ⛔ ``timeout_ms`` IS THE READ'S OWN BUDGET, BOUND HERE AT CONSTRUCTION (#11691)
    — deliberately NOT a fifth argument on the returned callable. The four-argument
    shape above is load-bearing (one ordering pass consumes both legs, so the
    ranking cannot drift by construction), and a per-call budget argument would be
    the same drift re-opened in a new position: a caller that omitted it would
    silently get the door's 15 s bound again.

    Why it has to be bound at all: ``run_vector_query`` gives the GRAPH branches
    500 ms (``graph.query(..., timeout=timeout_ms)``) while this leg inherited
    ``record_serve.RECORD_STATEMENT_TIMEOUT_MS`` = **15 s** plus a 10 s connect
    bound — a 30x mismatch. The fused read then JOINED its workers
    (``ThreadPoolExecutor.__exit__``, ``search_engine.degradation_chain``), so the
    cap did not save the caller: one slow record query turned a 500 ms search
    into a multi-second one and the leg was recorded as ``timeout``, discarding a
    result it may have had. #10893 removed that join, so the caller no longer
    pays — this bound still earns its keep by bounding the ABANDONED leg's own
    store work, and by keeping the graph branch's remainder meaningful. With the budget bound here the statement timeout is
    ``min(RECORD_STATEMENT_TIMEOUT_MS, record_statement_ms(timeout_ms, statements))``
    — the door's ceiling, tightened, and then DIVIDED by the count of statements
    THIS label's arm issues (``statements`` is decided in :func:`vector_search`,
    where the folded/column split is known — not in this closure) — so the query
    is cancelled with part of the read's budget still on the clock, the graph
    branch answers inside that remainder
    (``run_vector_query`` pins it to ``search_engine.remaining_read_ms`` of the
    record leg's own start, #11691 review P2), and the trace records the NAMED
    fallback (``scan_fallback``) instead of a ``timeout`` with no rows.

    ⚠️ ``timeout_ms`` IS THE READ'S BUDGET, NOT THE STATEMENT'S, and the
    difference is not cosmetic: a budget applied whole to each statement would
    let one leg spend the whole read. ⛔ HOW MANY STATEMENTS IS PER-ARM, and the
    divisor is NOT always :data:`RECORD_LEG_STATEMENTS_PER_READ` (`#13466`
    cycle 5, P3): a **column-filtered** label issues two (the kNN and, on the
    short path, the shortfall ``count(*)``) and divides by
    :data:`RECORD_LEG_STATEMENTS_PER_READ`; a **folded-status** label
    (`object`/`subject`) issues :data:`FOLD_ARM_STATEMENTS` (four) per round and
    divides by :data:`FOLD_ARM_DIVISOR`, with :class:`_FoldedArmBudget` guarding
    the reserve across rounds. Reading only this paragraph is how a
    lane diagnosing a folded ``scan_fallback`` gets sent to the wrong arm's
    arithmetic. The division happens in ONE place
    (:func:`record_statement_ms`), so the arithmetic that keeps the fallback
    inside the deadline has a single home rather than a constant copied into
    every caller.

    ``None`` (the default) leaves the door's own bound in place, unchanged — the
    reconstruction reads (health, replay, backup, restore) legitimately need
    seconds, which is why the ceiling is a per-door constant and this is a
    tightening only. Pinned by
    ``tests/test_11691_vector_leg_budget.py::test_the_record_leg_is_bound_by_the_reads_own_budget``.

    ``graph_population`` (#13610) is the caller's OWN measurement of how many
    nodes of a label carry an `embedding` on the graph this read is against —
    only the caller holds a graph handle, so this factory cannot take it itself,
    and the count is what makes the arm safe to be the DEFAULT (:func:`coverage`).
    It is a CALLABLE rather than a number because it is asked per label, and only
    for the labels in :data:`COVERAGE_GATED_LABELS`; it is asked at most once per
    :data:`COVERAGE_TTL_SECONDS` per tenant per label, whatever the read rate.

    ⛔ ``graph_population=None`` IS NOT NEUTRAL, and the difference is worth
    knowing before wiring a new caller: with no supplier the coverage question
    cannot be answered, so the gated labels DECLINE and the graph branch keeps
    answering. That is the safe direction (a deployment in double-storage, not a
    deployment serving a short cohort) but it also means an unwired caller gets
    NONE of #13610's benefit — which is why the wiring is pinned rather than
    assumed: ``tests/test_13610_graph_vector_copy.py::
    test_every_searcher_construction_site_passes_a_graph_population``.

    ⚠️ THE ONE WINDOW THIS DOES NOT BOUND, stated rather than implied: the
    CONNECT. ``record_writer._default_connect`` applies
    ``CONNECT_TIMEOUT_SECONDS`` (10 s) — or a ``connect_timeout`` the operator put
    in the DSN — and neither is reachable from here, because the handle is pooled
    (#9558) and its connect parameters are the pool's, not this read's. So the
    STATEMENTS are bounded by a share of the read's budget
    (:func:`record_statement_ms`) and the connect is not. It is named
    rather than fixed because bounding it means changing what the POOL hands
    every other borrower; the measured failure this issue prices (a 15 s
    STATEMENT on a 500 ms read) is the one that was observed.
    """
    try:
        from .record_writer import record_dsn as _resolve_record_dsn
    except Exception:  # noqa: BLE001, RUF100 — an unimportable arming module is "unarmed"
        return None
    try:
        dsn = _resolve_record_dsn(record_dsn)
    except Exception:  # noqa: BLE001, RUF100 — a malformed DSN is "unarmed" for a READ
        # ⛔ Deliberately NOT raised. This is the SEARCH path: the graph branch
        # is a correct answer, so a misconfigured DSN must not turn every
        # search into a 500. (`record_serve`, whose whole subject is proving an
        # ABSENCE, raises instead — the two postures differ because the
        # questions differ.)
        logging.getLogger(LOG_NAME).debug(
            "record DSN unusable — the dense leg stays on the graph")
        return None
    if not dsn:
        return None
    if not cutover_armed():
        # #13610: the default is ON; this branch is the ROLLBACK
        # (`TORTOISE_RECORD_VECTOR_LEG=0`). It restores the pre-#13610 posture
        # whole — the graph arms answer the dense read AND the graph write is
        # retained (`mirror_required`) — so nothing is lost by rolling back.
        return None
    scope = _resolve_scope(carried)
    if scope is None:
        return None
    # #13331 requirement 5 — the PER-TENANT condition on the deployment switch:
    # a tenant whose record does not hold its journal is not served from it. This
    # is the arm `#13210` §7.4 said could only start moving once live writes were
    # wired: a fresh tenant's positions are consumed at write time, so its record
    # is authoritative for new rows with no backfill to wait for.
    if not journal_ready(scope, record_dsn=record_dsn,
                         timeout_ms=timeout_ms):
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: tenant %s/%s's record does not hold its journal "
            "yet (or could not be measured) — the graph branch answers, which "
            "is the correct branch and not a degraded one (#11642 P1, #13331)",
            scope.org_id, scope.graph_id)
        return None

    from .ep_visibility import _bind_record_space_scope, is_id_visible, resolve_visible_ids

    visible = resolve_visible_ids()

    @_bind_record_space_scope
    def _search(
        entity_type: str, query_vec: Sequence[float], limit: int,
        excluded_statuses: tuple | None = None,
    ) -> list[tuple[str, float, Any]] | None:
        # ── #13610: THE COVERAGE GATE, before the record answers ────────────
        # `ARMING_ENV`'s hazard was never "the arm might be slow", it was
        # `#5090` Q2: a store whose vectors live only in the graph getting a
        # SHORT answer from the record and reporting it as the corpus. The
        # gate is the answer, and it is a COUNT (`coverage`), so a deployment
        # that has not backfilled pays one aggregate per TTL and keeps the
        # graph branch — the branch that is CORRECT, because the graph write
        # is retained while the count is short (`mirror_required`, the same
        # predicate inverted).
        #
        # ⛔ THREE DIFFERENT "THE RECORD DID NOT ANSWER" OUTCOMES FOLLOW, and the
        # difference is whether the graph is still a complete copy:
        #   * UNVERIFIED -> the graph IS complete -> decline, so the caller
        #     records the NAMED fallback (`#4999`) and hands the graph the
        #     remainder of the read (`#11691`);
        #   * VERIFIED and in MIRROR_RETIRED_LABELS -> the graph has been FROZEN
        #     since the contract -> a graph answer would be a SMALLER cohort
        #     presented as the answer, so the leg reports it could not look;
        #   * VERIFIED and NOT in it -> the record answers first, but this label's
        #     fold is still writing the graph copy (that is what the set means),
        #     so the graph is a COMPLETE copy and a record blip keeps the named
        #     fallback. ⛔ CARRYING THE CONTRACT OVER TO THESE FIVE would empty the
        #     dense leg for `point` on the default posture — a regression against
        #     `main` on the label the product retrieves by (`#13617` review F1).
        #
        # ⛔ AND "THE GRAPH HAS BEEN FROZEN" IS A CLAIM ABOUT THE **LABEL**, not about
        # this `entity_type` (#13854 review). A writer stops for a label: the four
        # writers of `:Source` ask BOTH halves and store while EITHER answers KEEP, so
        # `document` verifying while `source` has not proves nothing about the copy a
        # graph answer would return — it is still complete and still being fed. The
        # membership test alone read the contract off the type, which is why
        # `label_frozen` is the conjunct and why the two `:Source` halves cannot both
        # clear it while the graph denominator is label-wide.
        contracted = False
        if entity_type in COVERAGE_GATED_LABELS:
            verdict = coverage(entity_type, scope,
                               graph_population=graph_population,
                               graph_vector_ids=graph_vector_ids,
                               record_dsn=record_dsn, timeout_ms=timeout_ms)
            if not verdict.verified:
                # ⛔ THIS IS THE ONE STATED RESIDUAL OF OPTION 2. "Unverified"
                # means the graph is still a complete copy, because the mirror is
                # written while the count is short — WITHIN THIS PROCESS. A restart
                # between the contract and the first write that resumes the mirror
                # leaves a window where the verdict is unmeasured AND the graph copy
                # is frozen at the contract, and this branch declines to it: the
                # answer is the cohort as it stood at the restart. Closing that needs
                # the contract PERSISTED (a per-tenant row the write path can read);
                # it is a schema decision filed from this change, not folded into it,
                # and the window is bounded by the first write (`mirror_required`
                # answers True while unverified, so the mirror resumes immediately).
                logging.getLogger(LOG_NAME).debug(
                    "record dense leg: `%s` coverage unverified (%s) — the "
                    "graph branch answers, which is a complete copy because "
                    "the graph write is retained while this count is short",
                    entity_type, verdict.reason)
                raise RecordVectorDeclined(
                    f"the record's `{entity_type}` vector coverage is not proven "
                    f"({verdict.reason}) — the graph branch answers")
            if verdict.trivial:
                # ⛔ THE VACUOUS PASS IS REPORTED ON THE PATH THAT SERVES IT (#13798).
                # The branch above logs its `reason` only when it DECLINES, which a
                # verified verdict never reaches — so a label holding nothing in
                # either store was served by a leg whose trace never said WHICH state
                # it was in: where the contract owns the label (`object`/`subject`)
                # the record answers `mechanism=pgvector, reason=empty_results`, the
                # SAME token a backfilled label's empty read records, and everywhere
                # else the empty answer FALLS THROUGH and the GRAPH records
                # `mechanism=scan_fallback, reason=no_embeddings, degraded=True`.
                # This line is the difference, and it
                # DECIDES NOTHING: the read proceeds exactly as before, because with
                # both sides empty the two stores answer identically (which is why
                # the two-zero case is marked rather than refused).
                # ⛔ IT STATES A **MEASUREMENT-TIME** FACT, NOT A PRESENT-TENSE ONE
                # (#13799 review). `verdict` here is frequently CACHED — a verified
                # verdict is sticky for the life of the process (`_cached_coverage`),
                # and a trivial one is verified — so between taking the verdict and
                # this read the tenant may have WRITTEN: the record grows, the mirror
                # stays off (`mirror_required` is already False, because a trivial
                # verdict is verified), and this read RETURNS ROWS. A line reading
                # "this read is empty because the POPULATION is empty" would then be
                # false on every such read — the trace that lies, and it would
                # mislabel the caught-up case the line exists to distinguish from the
                # vacuous one. Nothing needs emitting after the query for this: the
                # line's subject is the VERDICT's provenance (why the gate passed),
                # and `reason`'s own prose is already measurement-time ("BOTH SIDES
                # ARE EMPTY"), so the framing below is what keeps the two aligned.
                logging.getLogger(LOG_NAME).debug(
                    "record dense leg: `%s` coverage was verified TRIVIALLY (%s) — "
                    "that verdict was TAKEN when both stores held no vector for "
                    "this label, so it is evidence about that MEASUREMENT and not "
                    "about this read's population",
                    entity_type, verdict.reason)
            # ⛔ THE CONTRACT IS THE NARROW SET, not the gate's set: only a label
            # whose fold actually stops writing has a graph worth refusing. And the
            # narrow set is per LABEL — membership here names a fold, not a frozen
            # graph, so the freeze is measured over every type that shares it.
            contracted = (entity_type in MIRROR_RETIRED_LABELS
                          and label_frozen(entity_type, scope,
                                           graph_population=graph_population,
                                           graph_vector_ids=graph_vector_ids,
                                           record_dsn=record_dsn,
                                           timeout_ms=timeout_ms))
        try:
            # An unresolved fold is excluded like a terminal row. Only
            # failures visible to this request may affect completeness.
            unresolved: set[str] = set()
            check_fold = entity_type in ("object", "subject")
            rows = vector_search(scope, entity_type, query_vec, limit,
                                 record_dsn=record_dsn,
                                 excluded_statuses=excluded_statuses,
                                 **({"unresolved_ids": unresolved} if check_fold else {}),
                                 **({"source_hits": source_hits} if source_hits is not None else {}),
                                 # The read's budget, captured HERE (on the
                                 # request's thread, at construction) rather
                                 # than passed per call — see (#11691).
                                 timeout_ms=timeout_ms)
            _search.incomplete_eligibility = any(is_id_visible(key, visible) for key in unresolved)
            # ⛔ POST-CONTRACT, THE ANSWER IS THE ANSWER — EMPTY INCLUDED (#13610).
            # `RecordAnswer` is how that reaches the caller: an empty plain list is
            # the PRE-contract "ask the graph" signal, and after the contract the
            # graph's cohort is frozen, so a fall-through would answer with a
            # smaller population and call it a fallback.
            if contracted and rows is not None:
                return RecordAnswer(rows)
            return rows
        except RecordVectorDeclined as e:
            if not contracted:
                raise
            raise RecordVectorWithoutFallback(
                f"the record is `{entity_type}`'s only dense source (its "
                f"coverage is verified) and it declined this read: {e}") from e
        except VectorShortfall as e:
            if not contracted:
                raise
            raise RecordVectorWithoutFallback(
                f"the record is `{entity_type}`'s only dense source (its "
                f"coverage is verified) and it answered short: {e}") from e
        except RecordVectorError as e:
            if not contracted:
                raise
            raise RecordVectorWithoutFallback(
                f"the record is `{entity_type}`'s only dense source (its "
                f"coverage is verified) and it did not answer: {e}") from e

    return _search


def _safe_population(graph_population: Callable[[str], int | None],
                     entity_type: str) -> int | None:
    """Ask the caller for the graph's vector count; ``None`` on ANY failure.

    ⛔ ``None`` is UNVERIFIED, never ``0``. A supplier that raised (or a graph
    handle that is gone) must not be read as "the graph holds no vector-bearing
    node", which would verify coverage on no evidence at all and retire the graph
    for a deployment that needs it — an absence is not a verdict.
    """
    try:
        value = graph_population(entity_type)
    except Exception:  # noqa: BLE001, RUF100 — unmeasurable, so unverified
        logging.getLogger(LOG_NAME).debug(
            "record dense leg: the graph's `%s` vector count raised — coverage "
            "stays unverified and the graph branch keeps the read",
            entity_type, exc_info=True)
        return None
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def halfvec_enabled() -> bool:
    """Set TORTOISE_RECORD_VECTOR_HALFVEC=0 to use the original float32 HNSW."""
    from .env_truthy import env_flag

    return env_flag("TORTOISE_RECORD_VECTOR_HALFVEC", True)


def _read_with_index_fallback(
    cur: Any, read: Callable[[bool], list[tuple[str, float, Any]]],
) -> list[tuple[str, float, Any]]:
    """Retry only a missing expand migration, preserving tenant and snapshot."""
    if not halfvec_enabled():
        return read(False)

    cur.execute("SAVEPOINT record_vector_halfvec")
    try:
        rows = read(True)
    except Exception as exc:
        # psycopg2 includes the failing SQL in str(exc). Match the primary
        # diagnostic only, never a reference in the echoed ORDER BY.
        primary = (getattr(getattr(exc, "diag", None), "message_primary", None)
                   or str(exc).partition("\n")[0])
        if getattr(exc, "pgcode", None) != "42883" or not primary.startswith((
            "function public.record_embedding_halfvec(", "function record_embedding_halfvec(",
        )):
            raise
        cur.execute("ROLLBACK TO SAVEPOINT record_vector_halfvec")
        cur.execute("RELEASE SAVEPOINT record_vector_halfvec")
        logging.getLogger(LOG_NAME).info(
            "record_embedding_halfvec missing, using float32 HNSW")
        return read(False)
    cur.execute("RELEASE SAVEPOINT record_vector_halfvec")
    return rows


def _space_prefilter(scope: _Scope) -> tuple[str, tuple[Any, ...]] | None:
    """Optional Space-ID SQL pre-filter for the active visibility frame."""
    from .ep_visibility import current_allowed_space_ids, current_graph_namespace

    allowed = current_allowed_space_ids()
    if allowed is None:
        return None
    return (
        "public.record_item_allowed_by_space("
        "%s, coalesce(t.id, t.node_key), %s::text[], %s::text)",
        (scope.org_id, sorted(allowed), current_graph_namespace()),
    )


def knn_statement(
    entity_type: str,
    scope: _Scope,
    query_vec: Sequence[float],
    limit: int,
    *,
    where: Sequence[str] | None = None,
    key_params: Sequence[Any] = (),
    halfvec: bool | None = None,
    physical_sources: bool = False,
) -> tuple[str, tuple[Any, ...]] | None:
    """The kNN SELECT this module runs, as ``(sql, params)`` — ONE definition.

    ⛔ WHY A NAMED BUILDER AND NOT A LOCAL. The statement's SHAPE is evidence
    about WHICH PLAN answered the read, and an instrument that re-spells the
    SELECT to plan it can only ever prove something about its own spelling. That
    is the reviewed defect exactly (`tools/vector_parity_13906.py` proved an HNSW
    index was LISTED while an EXACT SEQ SCAN answered), so the parity harness
    plans **this** statement: `vector_search` and the caller that EXPLAINs it
    share one string, and neither can drift from the other.

    ``where``/``key_params`` let a caller supply a predicate it has already built
    (the folded-status arm's terminal-key exclusion). Omitted, the DEFAULT
    predicate for the label is built here, which is the column-filtered arm —
    ``point`` included, the label the parity harness reads.
    """
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None:
        return None
    table, id_column, kind_filter, recency_columns = mapping
    vec = [float(x) for x in query_vec]
    if limit <= 0 or not vec:
        return None
    literal = "[" + ",".join(repr(v) for v in vec) + "]"
    if where is None:
        built = ["t.embedding_vec IS NOT NULL"]
        if kind_filter:
            built.append(kind_filter)
        built.extend(_status_predicates(entity_type, None))
        where, key_params = built, ()
    _pref = _space_prefilter(scope)
    if _pref is not None:
        where = [*where, _pref[0]]
        key_params = (*key_params, *_pref[1])
    source = (
        f"FROM public.{table} AS t "
        f"WHERE t.org_id = %s AND t.graph_id = %s "
        f"AND {' AND '.join(where)} "
    )
    recency = _recency_sql(recency_columns)
    # Keep the nomination and its physical snapshot on one read. In the
    # halfvec plan both projections must carry the same Source columns.
    detail = ""
    if physical_sources and table == "source":
        from .record_lexical import _HIT_FIELDS

        id_column = "node_key"
        detail = ", t.url, " + ", ".join(
            col for field, col in _HIT_FIELDS[entity_type].items() if field != "id")
    if halfvec is None:
        halfvec = halfvec_enabled()
    if halfvec:
        # The inner LIMIT bounds the exact sort. Keep all filters (including
        # previous folded rounds) inside it, and the expression identical to
        # the index. Scaling ordinary vectors to unit float32 can reorder
        # near ties. Only normalize when either squared norm risks float32
        # overflow or underflow (vector_norm itself accumulates in float64).
        sql = (
            f"SELECT t.{id_column}, "
            "CASE WHEN public.vector_norm(t.embedding_vec) BETWEEN 1e-18 AND 1e18 "
            "AND public.vector_norm(q.vec) BETWEEN 1e-18 AND 1e18 "
            "THEN t.embedding_vec <=> q.vec "
            "ELSE public.l2_normalize(t.embedding_vec) <=> public.l2_normalize(q.vec) "
            f"END AS distance, t.recency{detail} "
            "FROM (SELECT %s::public.vector AS vec) AS q CROSS JOIN ("
            f"SELECT t.{id_column}, t.embedding_vec, {recency} AS recency{detail} "
            f"{source}"
            "ORDER BY (public.record_embedding_halfvec(t.embedding_vec)::public.halfvec(384)) "
            "<=> (public.record_embedding_halfvec(%s::public.vector(384))::public.halfvec(384)) "
            "LIMIT %s) AS t ORDER BY distance LIMIT %s"
        )
        params = (literal, scope.org_id, scope.graph_id, *key_params,
                  literal, 2 * int(limit), int(limit))
    else:
        sql = (
            f"SELECT t.{id_column}, (t.embedding_vec <=> %s::public.vector) AS distance, "
            f"{recency} AS recency{detail} {source}"
            "ORDER BY t.embedding_vec <=> %s::public.vector LIMIT %s"
        )
        params = (literal, scope.org_id, scope.graph_id, *key_params,
                  literal, int(limit))
    return sql, params


def vector_search(
    scope: _Scope,
    entity_type: str,
    query_vec: Sequence[float],
    limit: int,
    *,
    record_dsn: str | None = None,
    excluded_statuses: tuple | None = None,
    timeout_ms: int | None = None,
    unresolved_ids: set[str] | None = None,
    source_hits: dict[str, dict] | None = None,
) -> list[tuple[str, float, Any]] | None:
    """The kNN read — bounded per STATEMENT, tenant-scoped, shortfall asserted.

    THREE outcomes, and the third is the one that is easy to get wrong:

    * ``None`` — **no record table serves this ``entity_type`` at all**. The caller
      MUST take its graph branch; this is not an empty answer and must never be
      rendered as one.
    * ``[]`` — served, asked, and the filter genuinely selects nothing.
    * rows — the answer.

    Raises :class:`RecordVectorDeclined` when a SERVED label declines THIS read
    (its folded terminal-key set exceeded :data:`_FOLDED_TERMINAL_KEY_BUDGET`, the
    folded arm exhausted its read budget or candidate rounds, or the lifecycle
    stream hit its event budget) — a
    different answer from ``None`` on purpose, because the caller must NAME the
    fallback and hand the graph only the remainder of the read;
    :class:`RecordVectorError` when the record cannot answer (same two consequences);
    and :class:`VectorShortfall` when it answered with fewer rows than the filter
    selects (so the caller reports an incomplete answer rather than a small one).

    ``timeout_ms`` is the READ's budget (#11691) — not the statement's. It is
    divided once (:func:`record_statement_ms`) and the quotient is what
    :func:`tortoise.record_serve.open_record` applies, as
    ``min(RECORD_STATEMENT_TIMEOUT_MS, quotient)``: the door's ceiling, tightened,
    never widened. ``None`` keeps the door bound. A query cancelled by it raises
    (``QueryCanceled``) and surfaces as :class:`RecordVectorError`, i.e. the
    caller's NAMED graph fallback rather than a silent multi-second stall: without
    the bound a slow record read ran to 15 s while the read's own cap was 500 ms,
    and the leg was then recorded as ``timeout`` with its rows discarded.

    ⛔ THREE STATEMENTS AT MOST, NAMED RATHER THAN IMPLIED — and WHICH THREE
    depends on the label. ``statement_timeout`` bounds each statement, so the
    read's budget is divided into shares instead of being applied whole, and the
    DIVISOR is one more than the arm issues (:func:`record_statement_ms`), so the
    share the arm does not spend is what the graph branch answers from after a
    cancellation — bounded there by ``search_engine.remaining_read_ms``, so the
    reserve is spent by the graph branch rather than merely left unclaimed
    (#11691 review P2).

    * a **column-filtered** label (`point`, `operator`, `source`, `document`,
      `event`) issues the kNN read and — on the SHORT path only — the shortfall
      ``count(*)``: at most two statements, so it divides by
      :data:`RECORD_LEG_STATEMENTS_PER_READ` (three) and the graph keeps the
      remaining THIRD;
    * a **folded-status** label (`object`, `subject`, `#13422`/`#13629`) runs
      candidate-scoped HNSW post-folding (:func:`_folded_vector_search`): per
      round the kNN read, the candidate PK fetch, the `#16224`
      carrier-population fetch, and the candidates' lifecycle-event read —
      :data:`FOLD_ARM_STATEMENTS` (four) statements, so it divides by
      :data:`FOLD_ARM_DIVISOR` (five) for each statement's share, and
      :class:`_FoldedArmBudget` re-checks the remaining budget before every
      statement so the graph keeps its reserved share however many rounds run.
      Large corpora (>10k rows) stay bounded to the candidate window instead of
      full-table prefetching.

    ⚠️ That reserve is not slack, and how MUCH of it exists depends on the arm: a
    column-filtered label keeps a third, a folded one keeps a fifth — it does
    NOT have none left (dividing by
    :data:`RECORD_LEG_STATEMENTS_PER_READ` for the folded arm is exactly
    the bug `#13466` cycle 4 fixed, since a floored ``1 ms`` is no reserve at
    all). A record
    read that overruns its share is CANCELLED and falls through to the graph
    branch as the named ``scan_fallback``, which is correct-but-slower rather
    than wrong; the cost is real and it is named here so a lane reading a
    `scan_fallback` trace for these two labels knows which statement to look at
    before concluding the record is broken — and can size the bound from the
    arm's OWN divisor (budget / 5 here, budget / 3 for the column arm) rather
    than from a single figure that is wrong for one of them. Reducing the leg to
    fewer statements
    is not available — the shortfall assertion is what stops a truncated kNN
    answer being rendered as a small corpus (§6.1) — so it is bounded by
    arithmetic rather than removed.
    """
    mapping = LABEL_SERVED.get(entity_type)
    if mapping is None:
        # A label no record table serves. NOT an empty result: the caller's graph
        # branch is this label's real path and always was.
        return None
    table, id_column, kind_filter, _recency_columns = mapping
    if limit <= 0:
        return []
    vec = [float(x) for x in query_vec]
    if not vec:
        return []

    from .record_projection import scope_connection
    from .record_serve import open_record

    # ⛔ THE VECTOR LITERAL IS `knn_statement`'s NOW (it is the one place the
    # SELECT and its binds may be spelled), so it is not built here.
    # ⛔ THE DIVISOR IS DECIDED HERE, BEFORE ANY STATEMENT RUNS, because the DOOR
    # applies it: a folded label issues :data:`FOLD_ARM_STATEMENTS` data statements
    # per round (kNN, candidate PK fetch, carrier population, lifecycle events)
    # against the column arm's :data:`RECORD_LEG_STATEMENTS_PER_READ` divisor, so
    # it must divide by :data:`FOLD_ARM_DIVISOR` — one MORE than it issues — or it
    # spends the whole read and hands the graph branch a floored 1 ms. See
    # `record_statement_ms`.
    status_source = _STATUS_COLUMN.get(entity_type)
    folded = status_source is not None and status_source[0] == _FOLDED_STATUS
    statements = (FOLD_ARM_DIVISOR if folded
                  else RECORD_LEG_STATEMENTS_PER_READ)

    try:
        # ⚠️ TWO CALL SHAPES ON PURPOSE: with no budget the door is asked exactly
        # as it was before #11691 — no kwarg, the door's own bound — so the
        # unbudgeted path is byte-identical (and the pins that stub `open_record`
        # with a one-argument double stay honest about what the leg asks for).
        # A budget is the READ's, so it is divided here and only the quotient
        # reaches the door — see `record_statement_ms` for why (the divisor is
        # the ARM's, and it counts one share to leave behind for the graph
        # branch, so a folded label divides by five and a column-filtered one by
        # three; not a flat "two statements").
        snapshot = {"consistent_read": True} if folded else {}
        conn = (open_record(record_dsn, **snapshot) if timeout_ms is None
                else open_record(record_dsn, **snapshot,
                                 statement_timeout_ms=record_statement_ms(
                                     timeout_ms, statements)))
    except Exception as e:  # noqa: BLE001, RUF100 — every failure is "the record did not answer"
        raise RecordVectorError(
            f"the record could not be opened ({type(e).__name__}) — the dense "
            "leg did not answer") from e
    try:
        cur = scope_connection(conn, scope.org_id)
        arm = _FoldedArmBudget(timeout_ms) if folded else None

        def read(halfvec: bool) -> list[tuple[str, float, Any]]:
            # ── THE PREDICATE, built HERE because one arm needs the record ──
            # A label whose status is a COLUMN filters in SQL. A label whose
            # status is FOLDED (object/subject) cannot: the value is a
            # projection-owned cache the schema refuses as a column, so dense
            # reads post-fold a bounded HNSW candidate window instead of
            # prefetching the whole table (#13629).
            if arm is not None:
                return _folded_vector_search(
                    conn, cur, scope, entity_type, vec, limit,
                    id_column=id_column, table=table, kind_filter=kind_filter,
                    excluded_statuses=excluded_statuses,
                    arm=arm, halfvec=halfvec, unresolved_ids=unresolved_ids)
            where = ["t.embedding_vec IS NOT NULL"]
            key_params: list[Any] = []
            if kind_filter:
                where.append(kind_filter)
            where.extend(_status_predicates(entity_type, excluded_statuses))
            # ⛔ THE STATEMENT COMES FROM `knn_statement`, the single definition
            # the parity harness also EXPLAINs — see its docstring. The shortfall
            # `count(*)` below reuses the same PREDICATE, so the two statements
            # cannot disagree about which rows were selected.
            predicate = " AND ".join(where)
            _pref = _space_prefilter(scope)
            _count_predicate = predicate
            _count_params_tail: tuple[Any, ...] = ()
            if _pref is not None:
                _count_predicate = f"{predicate} AND {_pref[0]}"
                _count_params_tail = _pref[1]
            statement = knn_statement(entity_type, scope, vec, limit,
                                      where=where, key_params=key_params,
                                      halfvec=halfvec, physical_sources=source_hits is not None)
            if statement is None:          # unreachable: both were checked above
                return []
            sql, params = statement
            # ⛔ TRANSACTION-LOCAL and set BEFORE the read: the default returns a
            # SHORT answer on a selective filter (0 rows where 152 exist —
            # measured, see HNSW_ITERATIVE_SCAN), and a short answer is
            # indistinguishable from a small corpus at the caller.
            cur.execute("SELECT set_config('hnsw.iterative_scan', %s, true)",
                        (HNSW_ITERATIVE_SCAN,))
            cur.execute(sql, params)
            rows = cur.fetchall()
            # ── §6.1's SHORTFALL ASSERTION, and its cost, stated ──────────
            # A short answer is only ONE of two things: a corpus smaller than
            # the limit (honest, and the common case for a small tenant) or a
            # scan that stopped (a lie). Nothing in the row shape can tell them
            # apart, so on the SHORT path only we learn how much material the
            # filter selects. It is not free and it is not silent — a caller that
            # wants it off must say so by arming nothing.
            if len(rows) < int(limit):
                cur.execute(
                    f"SELECT count(*) FROM public.{table} AS t "
                    f"WHERE t.org_id = %s AND t.graph_id = %s AND {_count_predicate}",
                    (scope.org_id, scope.graph_id, *key_params, *_count_params_tail),
                )
                counted = cur.fetchone()
                available = int(counted[0]) if counted else 0
                if available > len(rows):
                    raise VectorShortfall(
                        f"the record's dense leg returned {len(rows)} of the "
                        f"{available} rows `{entity_type}` selects "
                        f"(limit {int(limit)}, hnsw.iterative_scan="
                        f"{HNSW_ITERATIVE_SCAN}) — a SHORT answer, not a small "
                        "corpus")
            if source_hits is not None and table == "source":
                from .record_lexical import _hit_properties

                for node_id, _, _, url, *values in rows:
                    props = _hit_properties(entity_type, (node_id, *values))
                    source_hits[node_id] = dict(props, url=url)
            return _parse_knn_rows(rows)

        try:
            return _read_with_index_fallback(cur, read)
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    except (VectorShortfall, RecordVectorDeclined):
        raise
    except Exception as e:  # noqa: BLE001, RUF100
        raise RecordVectorError(
            f"the record did not answer the dense leg ({type(e).__name__})"
        ) from e
    finally:
        with contextlib.suppress(Exception):
            conn.close()
