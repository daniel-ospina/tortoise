"""Startup consistency check — does the projection still equal `replay(journal)`?

The projection is a derived view folded from the domain event log (the
reconstruction source — not the durability authority; see
docs/durability-posture.md). This module verifies the counts haven't diverged
AND, since #5011, that the projection's CONTENT still equals what a replay of
the journal produces.

#5011 — why content, not count:
    A count check passes a projection that is WRONG but the right size — a
    stale ``status``, a wrong ``content``, a dropped field all satisfy
    ``log_points == db_points``. The invariant is
    ``derived tables = replay(the journal)`` (docs/architecture/
    STORAGE-ARCHITECTURE.md §3), and size is not a proxy for it.

    So the check folds the journal, canonicalises both sides, and compares them
    FIELD BY FIELD over the projection's DECLARED content schema (`_EXCLUSION_REASONS`
    and the tables below), reporting every exclusion it actually exercised. The
    verdict is that field-aware comparison (``hash_match``), NOT a digest
    equality, because the recorded baseline and the journal comparison are
    different jobs:

      * ``db_hash`` — a SHA-256 of the GRAPH's own canonical content, a pure
        function of the graph. A healthy run records it; the next run compares
        it, so a graph that moved while the JOURNAL did not is a divergence in
        its own right (``unrecorded-mutation``), even when the field-aware
        comparison finds no mismatched field.
      * ``hash_match`` — whether the graph equals ``replay(journal)``.

    They are reported side by side and neither is derived from the other; a
    digest equality cannot be the verdict because the writer's non-deterministic
    defaults and the store's float round-trip have to be reconciled first.

    Both halves of the invariant are honestly bounded, and the bounds are
    REPORTED rather than hidden: ``excluded_fields`` / ``one_sided_fields`` name
    every field the comparison did not decide, and ``uncarried_journal_fields``
    names journal content the projection cannot hold. Adoption of a pre-existing
    graph — which has no recorded baseline and must NOT be reported as diverged
    on first run — is the ``adopted`` outcome.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import re
import stat
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from .cache_projection import (
    SKOS_CONCEPT_CONCEPT_REL_TYPES,
    SKOS_ENTITY_LABELS,
    SKOS_TAXONOMY_REL_TYPES,
    canonical_concept_props,
    canonical_concept_scheme_props,
    canonical_skos_edge_props,
    normalize_skos_alt_labels,
    skos_edge_key,
)
from .cypher_guard import tolerates_altered_numbers
from .exceptions import UnrepresentableNumberError

# #17536: normalisation and the direct-edge reference fold have ONE home —
# the deterministic fold kernel. Every `_fold_journal*` leg normalises through
# it so the reference fold cannot disagree with the truth snapshot or rebuild.
from .journal_fold import (
    fold_events as _fold_journal_kernel,
)
from .journal_fold import (
    normalize_event as _norm,
)

# #10524 review ISSUE 3 (P3): ONE declaration for "what an absent status
# reports", never a hand-rolled ``or "live"`` copy. `live` imports nothing, so
# this cannot cycle.
from .live import status_as_reported

# #8864 review P1: the stub carrier's id is the SHARED deterministic mint
# (`_event_plain_merge` / `_upsert_object` both use it), never a re-derivation.
from .projection import (
    _CANONICAL_ENTITY_LABELS,
    _ENTITY_ID_PROP,
    _ENTITY_MUTATION_STATE_OPS,
    _REFERENCE_FOLD_ENTITY_LABELS,
    WipePreconditionRefused,
    _annotator_value_ok,
    _apply_one,
    _creation_entity_id_from_record,
    _fold_point_kind,
    _FoldPacks,
    _hard_deleted_any,
    _journal_forward_reference,
    _load_prewipe_snapshot,
    _object_hard_deleted_ids,
    _object_supersede_miss_detail,
    _promotion_point_with_operator,
    _replay_write_scope,  # #7951 §17.1: replay folds are authorized, live ones are not
    _writable_id,
    entities,
    fold_with_entities,
    hard_deleted_pairs,
    journal_epistemic_existence,
    journal_first_materialization,
    journal_hard_delete_seqs,
    journal_object_established,
    journal_object_surviving_keys,
    journal_recreate_seqs,
    plan_point_restamp_folds,
    prewipe_snapshot_path,
    supersede_object_address,  # #3590 D2/#10204: the ONE address predicate
)
from .projection.entities import (
    BELIEF_BOOL_PROPS,
    BELIEF_PROPS,
    _derive_point_identifier_aliases,
    _EntityHandlers,
    _is_persistable_prop_value,
    _storable_bound,
    _store_holds_prop_value,
    _usable_instant,
    _writable_journalled_vector,
    append_identifier_aliases,
    encode_json_record_props,
    flatten_search_keys_prop,
    is_non_operator_payload,
    promote_status_applies,
    strip_identifier_aliases,
)
from .projection.nonfolded import (  # #3585 — R8/R9 fail-closed set
    SHAPE_POINT_SUPERSEDED_NO_NEW_ID,
    SHAPE_STATE_OP_MISS,
    assert_no_non_folded,
    classify_terminalizer_miss,
    collect_identity_skips,
    collect_malformed_envelopes,
    collect_non_folded,
    record_malformed_envelope,
    record_non_folded,
    refusal_remedy,
    refused_events,
)
from .stored_form import narrow_to_stored_width


def _fold_journal_direct_edges(events: list[dict]):
    """Reference fold for direct edges — the ONE ``journal_fold`` kernel (#17536).

    ``sdk._journal_truth_snapshot``, ``projection.rebuild_all``'s replay plan
    and this reference leg all read the same folded state, so
    ``snapshot == rebuild == reference-fold`` holds by construction instead of
    by three hand-maintained copies.
    """
    return _fold_journal_kernel(events)

logger = logging.getLogger(__name__)

# The writer's OWN declarations of which props it owns, and which list-valued
# props it will persist — READ rather than re-listed, so a change there cannot
# silently desync this check. `_EntityHandlers` is the private point-writer mixin
# and these are class attributes; a rename breaks the import LOUDLY, which is the
# point (the first draft of this file hand-copied its deny-list and was measured
# 11 keys behind it).
_POINT_HANDLED: frozenset = _EntityHandlers._POINT_HANDLED
_POINT_LIST_PROPS: frozenset = _EntityHandlers._POINT_LIST_PROPS
_POINT_DENY: frozenset = _EntityHandlers._POINT_DENY
# #8006: the props the SHARED Point writer normalizes from a payload LIST into
# the graph's flat STRING (`flatten_search_keys_prop`). Read from the writer's
# own declaration for the same reason as the three above: `_uncarried` must not
# call such a value "the projection cannot hold this" when it now carries it,
# and the canonical view must compare the WRITER'S form, not the payload's.
_POINT_FLATTEN_LIST_PROPS: frozenset = entities._POINT_FLATTEN_LIST_PROPS
# #11239: the props the SAME writer encodes from a payload LIST OF RECORDS into
# one compact JSON SCALAR (`encode_json_record_props`). Read from the writer's
# own declaration for the same reason as the set above — `_uncarried` must not
# call `mentions` "the projection cannot hold this" now that it carries it, and
# the canonical view must compare the WRITER'S bytes rather than the payload's
# record shape (a list of dicts vs a JSON string would otherwise be a FALSE
# content divergence on every faithfully replayed claim that made a mention).
_POINT_JSON_RECORD_PROPS: frozenset = entities._POINT_JSON_RECORD_PROPS
# #13207: the AUTHOR-SET prior pair, read from the writer's own declaration
# for the same reason as the three sets above — `_uncarried` must not call a
# journaled CLEAR a carriage loss (see the `v is None` arm).
_AUTHOR_BASELINE_PROPS: tuple = entities.AUTHOR_BASELINE_PROPS


# ── #5011: the projection's declared content schema ───────────────────────
#
# The comparison is over the projection's DECLARED content fields, not over
# "everything either side happens to hold". Every exclusion is declared HERE
# with its reason, and every exclusion that is actually present in a compared
# run is REPORTED by name (`excluded_fields`) — an exclusion that cannot be
# seen is the same defect as one that is not declared.
#
# Two rules keep the schema honest:
#   * the exclusion tables derive from the WRITER'S OWN declarations wherever
#     one exists — a hand-copied second list drifts (the first draft of this
#     file was already 11 keys behind `_EntityHandlers._POINT_DENY`);
#   * the drop rules of the journal→graph passthrough are READ from the writer's
#     own predicate (`_is_persistable_prop_value` + `_POINT_LIST_PROPS`), so
#     "the projection cannot hold this" is the writer's answer, not ours.

# Keys excluded from the comparison, each with the reason it cannot be a
# journal-derivable content field. `_POINT_DENY` is merged in below rather than
# re-listed (see the merge note).
_EXCLUSION_REASONS: dict[str, str] = {
    # Structural — carried as edges, or derived at write time from the payload.
    "operator": "nested payload → is_operator / op_type / operator edges",
    "about_entities": "carried as about* edges, never a node prop",
    "aboutEntities": "carried as about* edges, never a node prop",
    "context": "retired (Phase 2 #49) — never written",
    "new_context": "retired (Phase 2 #49) — never written",
    "reason": "deny-listed per D4 — never a node property",
    # Recomputed / replay-owned — a pure function of the row, or a write time.
    "content_hash": "pure f(content) — RECOMPUTE (STORAGE-ARCHITECTURE §3)",
    "updatedAt": (
        "excluded because the stamp is not journal-derivable for every writer "
        "— a retraction now replays it from the record (#5048), but "
        "pass-1a/other writers still set it from the replay clock"),
    "_nid": "replay bookkeeping",
    "_graph_id": "replay bookkeeping",
    # #5004: the embedding's IDENTITY is journal PAYLOAD metadata (`_POINT_HANDLED`)
    # — by design it is never a node property. The vector itself IS compared,
    # presence-conditionally, further down.
    "embedding_model": "#5004 — payload-only embedding identity, never a node prop",
    "embedding_revision": "#5004 — payload-only embedding identity, never a node prop",
    "embedding_text_hash": "#5004 — payload-only embedding identity, never a node prop",
    "embedding_preserved": "#5004 — payload-only capture marker, never a node prop",
    # #11821 P0: the width the payload's vector TEXT was written at. A property
    # of the journal's encoding (`embeddings.JOURNAL_VECTOR_WIDTH_KEY`), so the
    # graph has no counterpart to compare it against — a payload carrying it and
    # a node lacking it is a FAITHFUL projection, not a missing property.
    "embedding_width": (
        "#11821 — payload-only vector-width marker, never a node prop"),
    "embedding_omitted": (
        "#17426 — payload-only PointPromoted vector-omission marker, never a "
        "node prop"),
    "evidence_fold": (
        "#10010 — payload-only record flag (`_fold_source_evidence`): this "
        "PointAdded folded evidence into an EXISTING Point, it created nothing"),
    # EP-owned runtime state. `ep_dirty`/`ep_dirty_at` are mutated out of band by
    # ep.py/dream.py with NO journal record; they are NOT in `_POINT_DENY`, so
    # the replay passthrough does copy them out of a payload — which is a
    # separate defect (#5166: a rebuild then restores a STALE flag). Excluded
    # here because the journal's last word is not their current value either way.
    "ep_dirty": "EP operational flag — rewritten live by ep.py/dream.py, no journal event (#5166)",
    "ep_dirty_at": "EP operational timestamp — rewritten live by ep.py/dream.py (#5166)",
    # #13207: `baseline_source` keeps its exclusion — the PointAdded PASSTHROUGH
    # drops the token (a caller-supplied one in a create payload is a forgery
    # surface), so a point whose only journal witness is its creation has a
    # graph token the journal view cannot have. But the reason is NOT the generic
    # deny one: since #13207 the writer's own `PointRevised` DOES state the token
    # for every later transition, and both replay arms fold it. Stated here so
    # the reported `excluded_fields` reason does not claim a record does not
    # exist when it does.
    "baseline_source": (
        "#13207 — the token is journaled by every `set_point_baseline` write and "
        "folded by both replay arms, but the PointAdded PASSTHROUGH still drops "
        "it, so the journal view lacks it for a create-only point"),
    # Compared SEPARATELY, not skipped: `provenance` is translated to the flat
    # `provenanceSource`; `embedding` is compared at the store's float width.
    "provenance": "translated — nested source_id → the graph's flat provenanceSource",
    "embedding": "compared separately, presence-conditionally, at the stored width",
}

# Keys in `_META_KEYS` that no fixed clause writes: envelope metadata and the
# `about*`/`ownedBy`/`managedBy` edge carriers. `_persist_extra_props` drops them
# (`skip = _META_KEYS | handled_keys`), so a journal payload carrying one reads
# as a missing graph property unless it is excluded — and a real producer
# (`EventAPI.add_point(**fields)`) does carry them.
_NEVER_A_NODE_PROP: frozenset[str] = (
    (_EntityHandlers._META_KEYS - _POINT_HANDLED) | {"created_at"}
)
_EXCLUSION_REASONS.update({
    k: "`_META_KEYS` — envelope metadata / an edge carrier, dropped by the "
       "passthrough and never written as a node property"
    for k in _NEVER_A_NODE_PROP - {"created_at"}
})
_EXCLUSION_REASONS["created_at"] = (
    "consumed by the writer as the `createdAt` alias (`p.get(\"created_at\")`) "
    "— never a node property of its own name"
)

# D1/D4: the writer's own deny-list — merged rather than re-listed, because a
# hand-copied second list drifts (the first draft of this file was measured 11
# keys behind). BUT the deny-list answers a DIFFERENT question than this one: it
# says "the open-set passthrough must not reload this from a payload", not "the
# journal cannot state this". Six of its entries ARE journal-derived through a
# fixed clause, so excluding them would be a blind spot with a false reason:
#   embedding       — compared separately, at the stored width
#   posterior_alpha / posterior_beta / lastDreamedAt
#                   — folded from `ConfidenceChanged` (BELIEF_PROPS)
#   expiredAt / outdated
#                   — restored verbatim by the PointSuperseded /
#                     PointInvalidated replay fold (entities.py `SET n.outdated`,
#                     `n.expiredAt`), which `_fold_journal` mirrors
# What remains is genuinely never-restorable: EP runtime state written only by
# ep.py/dream.py (`ep_alpha`, `ep_beta`, `c_cal`, `baseline_set`, `inherited_at`)
# plus the recomputed/never-written keys. ⚠️ `baseline_source` is the ONE entry
# that has moved since this paragraph was written: #13207 makes the revision
# record carry it, so it is NOT "never restorable" any more — but the PointAdded
# PASSTHROUGH still drops it, so the journal view can lack a token the graph
# holds and it stays excluded. It gets its own reason below rather than this
# one, which would be false.
_JOURNAL_RESTORABLE_DENY: frozenset[str] = frozenset({
    "embedding", "posterior_alpha", "posterior_beta", "lastDreamedAt",
    "expiredAt", "outdated",
})
_DENY_REASON = (
    "`_EntityHandlers._POINT_DENY`: written only by ep.py/dream.py at runtime, "
    "or recomputed — no journal event states its current value (D1/D4, #2884)"
)
_EXCLUSION_REASONS = {
    **{k: _DENY_REASON for k in (_POINT_DENY - _JOURNAL_RESTORABLE_DENY)},
    **_EXCLUSION_REASONS,
}

# Keys whose drop is NAMED (rather than caught by the generic list rule in
# `_uncarried`) because the loss has its own issue and its own reason. They are
# excluded from the comparison PER POINT, by `_uncarried` — not statically — so a
# graph-only value is still compared and can still be reported as a divergence.
#
# EMPTY since #2897 landed: `tags` was the only entry, and it is now CARRIED
# (`_POINT_HANDLED`, with its own node-property clause plus the pass-2
# `:Tag`/`TAGGED` sync), so the checker COMPARES it instead of exempting it —
# which is what makes a future regression on that door visible instead of
# silently tolerated. ⚠️ That widening also moves the graph FINGERPRINT for
# every baseline whose graph holds a tag, which is why
# `_PROJECTION_STATE_FORMAT` went to 2 in the same change. The dict is kept
# (rather than deleted) because the mechanism is the right home for the next
# declared live/replay asymmetry.
_UNCARRIED_CONTENT_PROPS: dict[str, str] = {}

# A key whose EXISTENCE legitimately depends on the payload, so a one-sided
# presence is a representation asymmetry rather than content the journal
# authored. These ARE compared whenever both sides carry them — which is where a
# real divergence shows — and a one-sided presence is REPORTED (`one_sided_fields`)
# rather than flagged.
_ONE_SIDED_REASONS: dict[str, str] = {
    "speaker": (
        "`fold` mirrors `provenance.speaker` while `_upsert_point_props` writes "
        "it only when the payload carried it; the live `update_point(speaker=…)` "
        "path writes it graph-only — the live/replay parity class (#2164)"
    ),
    "embedding_verbatim": (
        "written `CASE WHEN $evb THEN true ELSE <unchanged>`, so a falsy flag "
        "leaves the node ABSENT while the journal may carry an explicit `false`; "
        "`update_entity(embedding=…)` sets it live-only by design (#5004)"
    ),
}

# Statically excluded + separately handled.
_NOT_COMPARED: frozenset[str] = frozenset(_EXCLUSION_REASONS)

#: #13207: the AUTHOR-SET prior's pair (`baseline_alpha`/`baseline_beta`) is
#: JOURNALED on every write that moves it — at CREATE the `PointAdded` snapshot
#: carries it (`_baseline_create_fields`), and every later transition (the
#: explicit `tortoise_set_point_baseline` tool, the idempotent re-mitigation, a
#: dedup hit, and the inherited recompute's CLEAR) appends a `PointRevised` from
#: `_set_point_baseline` itself carrying the statement's OUTCOME, with `None` for
#: the clear.
#:
#: ⛔ IT IS THEREFORE COMPARED UNCONDITIONALLY, and that is the whole point of
#: the record: this pair is the record's PRIMARY `baseline` triple's numeric
#: half (#13207 exists to keep `public.point` and this graph in lockstep), so an
#: exclusion here is a blind spot on the one value the issue protects. The
#: earlier per-point, journal-gated skip (a `_CONDITIONAL_EXCLUSION_REASONS` /
#: `_baseline_pair_skip` pair, since DELETED with the record that made it
#: unnecessary) was a symptom of the missing record, and it answered
#: the wrong way round: it disabled the comparison on the majority class of
#: points, so a graph-only `SET n.baseline_alpha = 99.0` read as clean (measured
#: in review). Journaling the write removes the reason for the exclusion instead
#: of narrowing it.
#:
#: What the record does NOT state: `ep_alpha`, `ep_beta` and `baseline_set`
#: are still `_POINT_DENY` and no record carries them. `baseline_source` IS
#: carried by the revision record and folded by both replay arms, but it is
#: still dropped by the PointAdded PASSTHROUGH (a caller-supplied token in a
#: create payload is a forgery surface), so a JOURNAL rebuild of a point whose
#: only snapshot is its creation restores the pair without its token, where it
#: is inert. A RECORD-sourced rebuild does not read any of it off the journal at
#: all: it hydrates from `public.point`'s PRIMARY triple
#: (`projection._hydrate_rebuilt_point_baselines`), whose clear IS recorded.

# #5256: `sourceVersionTransit` (the `extractedFrom` read-version carrier —
# the EDGE scalar `sourceVersion` is the model; this node prop is the replay
# transit) is deliberately NOT added to `_EXCLUSION_REASONS`. It is a declared
# node property that the live writer resolves from the :Source and carries in
# the Point's own journaled snapshot (`get_point` → the `PointAdded` payload),
# and pass 2 re-stamps the SAME value from that snapshot. Both sides therefore
# carry it and it MUST be compared; excluding it would be a blind spot. It is
# symmetric-absent for an un-sourced Point or one whose Source has no recorded
# hash; a one-sided presence is reported as a **divergence** (the mismatch
# channel names it: `_uncarried` skips it because it IS `_POINT_HANDLED`, and it
# is not in `_ONE_SIDED_REASONS`) — never silenced here. (`_upsert_point_edges`
# never reads the Source, so the replay can only reproduce what the payload states.)

# #548: operators store NO `content`/`pointKind` as node properties (the live
# writer creates the node without them). The replay writer sets them
# UNCONDITIONALLY (`n.content=$content` with `p.get("content", "")` — the
# `_WRITER_DEFAULTS` empty string; `n.pointKind=coalesce($pk, n.pointKind)`), so
# on an OPERATOR node they are ONE-SIDED by design. #5089 removed the extra
# label the journal seam used to SYNTHESIZE on top of that (`sdk.py`: a
# fabricated `IMPL(inputs)` content that no writer had stored and the replay then
# persisted) — the asymmetry is now the empty string alone.
#
# On an OPERATOR node they are therefore ONE-SIDED by design (the live graph
# lacks them, the journal/replay has them) — but they are NOT silently dropped:
# they are compared whenever BOTH sides carry them, the one-sided case is
# REPORTED (`one_sided_fields`), and they are kept out of the graph fingerprint
# for operators so a live-built and a replay-built operator hash the same. A
# plain `removal` from the canonical view on both sides would have been an
# invisible blind spot.
_OPERATOR_ABSENT_PROPS: frozenset[str] = frozenset({"content", "pointKind"})
_OPERATOR_ABSENT_REASON = (
    "#548 — operators store no `content`/`pointKind`; the replay writer "
    "sets both unconditionally, so the journal side carries them"
)

# Writer defaults for keys it sets with a DETERMINISTIC default. When the
# journal omits one, the graph's value must EQUAL the default: a faithful replay
# produces exactly that, while any other value is the graph holding something
# the journal never authored — a divergence, not a default.
_WRITER_DEFAULTS: dict[str, object] = {"content": "", "status": "live"}

# Writer defaults whose value is NOT deterministic, so a journal that omits the
# key cannot state an expectation. Skipped ONLY in that direction — the key IS
# compared whenever the journal carries it — and every skip is REPORTED, so the
# bound is visible:
#   createdAt  — `coalesce($ca, n.createdAt, $now)`
#   expiredAt  — the PointSuperseded/PointInvalidated fold's own
#                `ev.get("expired_at") or _now_iso()` fallback
_GRAPH_DEFAULTED_PROPS: frozenset[str] = frozenset({"createdAt", "expiredAt"})
_GRAPH_DEFAULTED_REASON = (
    "not journal-stated on this record: the writer fell back to a wall-clock "
    "timestamp (`coalesce($ca, n.createdAt, $now)` / `or _now_iso()`)"
)

# The store does not round-trip a float bit-exactly (measured on the docker
# lane: `0.8214927174495666` reads back `0.821492717449567`), so a bit-equal
# comparison of a faithful replay fails on every float prop (`confidence`, the
# annotator dims, …). Compare numerically at a relative tolerance — 1e-9 is
# ~6 orders of magnitude above the observed round-trip error and far below any
# real value change.
_FLOAT_REL_TOL = 1e-9

# A key the journal omits while the graph holds the writer's own deterministic
# default for it — faithful, not the graph authoring a value.
_WRITER_DEFAULTS_REASON = (
    "the journal omits it and the graph holds the writer's own deterministic "
    "default — faithful, not the graph authoring a value"
)
_MAX_DIVERGENT_POINTS = 50
# The drop rules of the journal→graph open-set passthrough, as ONE reason per
# sub-rule. Read from the writer's own predicate so the two cannot drift.
_UNCARRIED_NULL = "explicit null — the writer cannot persist a null property"
_UNCARRIED_NON_PERSISTABLE = (
    "a value FalkorDB rejects as a node property (map/dict at any depth, bytes, "
    "set) — `_is_persistable_prop_value` filters it before the SET"
)
# #8317 review round 3: the `tags` carriage question asks the writer's EFFECTIVE
# predicate (transport gate + numeric domain), not the shape allowlist — so a
# value that passes the shape test but is nulled by the `#7369` transport gate
# (a non-finite float, a NUL/surrogate string, a null inside an array) or
# CLAMPED by a 4.16–4.20 engine / refused at parameter parse by a 6.x one (an
# int outside INT64) gets its own, accurate reason.
_UNCARRIED_TAGS_UNWRITABLE = (
    "a `tags` value the store cannot hold as stated — the `#7369` transport "
    "gate nulls what `_value_ok` refuses (non-finite float, NUL/surrogate "
    "string, null inside an array, map/bytes/set) and an int outside INT64 is "
    "clamped or refused (`_store_holds_prop_value`)"
)
#: #15708: the same value-dependent carriage for a `Point`'s `aliases[]` — the
#: writer's clause is presence+`_store_holds_prop_value` gated exactly like
#: `tags`, so a value the store cannot hold must be NAMED rather than swallowed
#: by the `_POINT_HANDLED` short-circuit (which would surface as an UNCLEARABLE
#: `divergence="content"` whose advice reproduces the existing graph — the
#: `#8317` class). The reason names the right prop: the `tags` text would tell a
#: reader the wrong thing about an alias loss.
_UNCARRIED_ALIASES_UNWRITABLE = (
    "an `aliases` value the store cannot hold as stated — the `#7369` transport "
    "gate nulls what `_value_ok` refuses (non-finite float, NUL/surrogate "
    "string, null inside an array, map/bytes/set) and an int outside INT64 is "
    "clamped or refused (`_store_holds_prop_value`)"
)
# #11239: the same predicate for the JSON-RECORD props, with the reason naming
# the right prop — the `tags` text would tell a reader the wrong thing about a
# `mentions` loss. Judged on the writer's OUTPUT (the encoded scalar), which is
# what the store actually receives.
#: A shape the encoder POPS rather than stores. Distinct from
#: `_UNCARRIED_NON_PERSISTABLE`, whose text blames `_is_persistable_prop_value` —
#: measured, `5`/`True`/`2.5` PASS that filter and are dropped by the encoder's
#: own `pop` arm, so reusing that reason misdirects the diagnosis.
_UNCARRIED_JSON_RECORD_POPPED = (
    "a `mentions` value the encoder POPS — a shape that is neither a `str` nor "
    "a `list`/`tuple` is dropped before the SET rather than refused by "
    "`_is_persistable_prop_value` (`encode_json_record_props`)"
)
_UNCARRIED_JSON_RECORD_UNWRITABLE = (
    "a `mentions` record the store cannot hold as stated — the `#7369` "
    "transport gate nulls what `_value_ok` refuses (a NUL/surrogate string, a "
    "null inside an array), so the encoded scalar never lands even though the "
    "payload states the record (`_store_holds_prop_value`)"
)
# ⚠️ BOUND, stated rather than implied, on the `tags` branch that reads the
# reason above (#8317 review round 4):
#   * an `_uncarried` key is skipped on BOTH sides (journal AND graph) and left
#     out of `_graph_fingerprint`, so a GRAPH-only `tags` on a point whose
#     JOURNAL value is unwritable goes uncompared. That is PRE-EXISTING
#     `_uncarried` semantics (every `_UNCARRIED_*` reason behaves this way), not
#     something the `tags` case introduces — `_UNCARRIED_LIST` and
#     `_UNCARRIED_NULL` are the PRE-EXISTING cases with this exact behaviour, and
#     pre-#2897 `tags` was one too (see the reason text above). Recorded on the
#     `tags` branch because carrying `tags` made the hole observable through a
#     property `check_consistency` now COMPARES;
#   * the verdict deliberately differs from the #5011 numeric contract for a
#     GENERIC prop, where an over-range number is a DIVERGENCE
#     (`test_an_over_range_int_is_a_divergence_not_a_crash`): `tags` has a
#     declared carriage rule whose writer states "no property" for that value,
#     so naming the drop is the accurate verdict. The generic rule is untouched.
_UNCARRIED_LIST = (
    "list-valued prop the REPLAYED writer refuses (`_POINT_LIST_PROPS` is empty, "
    "#2795); the live path may still write it raw — the live/replay asymmetry "
    "class (`tags` was the named instance until #2897 replayed it)"
)


def _is_numeric(value) -> bool:
    """True for a real number — `bool` is excluded (it is an `int` subclass)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _vec_raw_equal(a: list, b: list) -> bool:
    """Total, nan-aware element comparison for a vector the STORE cannot hold.

    Used only when at least one side refuses `_writable_journalled_vector`
    (non-numeric / non-finite / over-range element): such a vector never reaches
    the store, so both sides holding one is already abnormal. Compare the raw
    values WITHOUT raising, and treat two identical non-finite elements as equal
    — plain `==` says `nan != nan`, which would report an abnormal-but-faithful
    pair as a divergence on every run with no repair able to clear it.

    The bool check is the SAME rule `_values_equal` applies at top level, and it
    is needed here for the same reason: `True == 1`, so a raw `==` would report a
    vector of flags as faithful against a vector of their int forms.
    """
    if len(a) != len(b):
        return False
    for x, y in zip(a, b, strict=True):
        if isinstance(x, bool) != isinstance(y, bool):
            return False
        if isinstance(x, float) and isinstance(y, float) \
                and math.isnan(x) and math.isnan(y):
            # Before `_values_equal`: nan != nan there by design (a nan is not a
            # value), but two identical non-finite VECTOR elements are the same
            # abnormal-but-faithful input.
            continue
        if not _values_equal(x, y):
            return False
    return True


def _values_equal(a, b) -> bool:
    """Field equality, with the store's float round-trip tolerance applied.

    TOTAL, and STRICT about booleans — both are correctness boundaries, not
    style:

    * a journal record is a FILE (hand-editable, or written by an older/newer
      code path), so a value no double can hold must compare UNEQUAL rather
      than raise. `_belief_prop_value_ok` (projection/entities.py) documents the
      same class — "a >308-digit journaled posterior raised `OverflowError`";
      here it would abort the whole check, durably, on every run.
    * `isinstance(True, int)` is exactly why a flag cannot go through the
      numeric branch: `True == 1`, so the plain `==` would report a graph
      holding `1` for a journal `True` as faithful — a fail-open on the check's
      own job (`_belief_bool_value_ok` documents the same boundary for the
      writer). The rule applies at EVERY depth: `[True] == [1]` and
      `{"k": True} == {"k": 1}` in Python, and a list-valued prop is compared
      verbatim (it is `_POINT_HANDLED`, so `_uncarried` exempts it), so a
      top-level-only check left the container case open.
    """
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_values_equal(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _values_equal(x, y) for x, y in zip(a, b, strict=True))
    if a == b:
        return True
    if _is_numeric(a) and _is_numeric(b):
        # ONLY a float/float pair gets the round-trip tolerance. Every other
        # numeric pairing is exact:
        #   * int/int — the store holds an int64 without loss, so routing these
        #     through `float()` made `2**53` equal to `2**53 + 1`;
        #   * int/float — Python's `==` compares them exactly, and a faithful
        #     replay of an INT prop yields an int, so a differing pair is a
        #     divergence rather than precision loss (measuring it through
        #     `isclose` made `1000000000` equal to `1000000001.0`);
        # and neither can raise, so there is no `float()` conversion left to
        # overflow on an int no double can hold (a journal record is a FILE).
        if isinstance(a, float) and isinstance(b, float):
            return math.isclose(a, b, rel_tol=_FLOAT_REL_TOL, abs_tol=0.0)
        return a == b
    return False


def _retracted_identifier_aliases(prev_content, prev_keys) -> set[str]:
    """#10203 P1 — the alias tokens a CONTENT EDIT retracts from a Point.

    A revision is not a capture: ``revise_identifier_aliases`` recomputes the
    derived half of ``search_keys``, and its base is the node's own value MINUS
    the aliases its PREVIOUS content derived (those are the stale ones — an
    edit that drops an identifier must stop matching the old code). The
    JOURNAL records no ``search_keys`` for that edit (the recomputed value is
    derived, so it is stripped from ``PointRevised``), which means the
    reference view kept the creation's tokens while the node lost them: the two
    halves disagree on exactly this token set.

    This returns that set, from the journal's OWN content history, so
    ``strip_identifier_aliases`` can take it out of BOTH views. It is the
    second half of ONE canonical rule — "an alias token is not independent
    evidence, at the current content or at any content the point HELD" — and
    without it the same token was invisible while derivable and decisive once
    stale (#10203 review, P1: ``create(search_keys="err4032 release")`` over
    ``content="error ERR-4032 on deploy"``, then ``update_point(content="deploy
    failed")`` → node ``release``, journal ``err4032 release``,
    ``check_consistency`` reports ``fields=['search_keys']`` on a faithful
    graph and its advice reproduces the same red).

    ``prev_keys`` is the RECORD's value (the create payload), while the writer
    saw the NODE's, which is normally that value PLUS the aliases the ADD door
    appended (``_upsert_point_props``). The node's stale set is therefore a
    superset of the payload's on the ordinary path, so the emulation runs the
    writer's own two helpers (:func:`flatten_search_keys_prop` +
    :func:`append_identifier_aliases`) before deriving — re-spelling either rule
    here is how a checker starts disagreeing with its writer.

    ⚠️ ONE shape breaks that superset relation, and it is PRE-EXISTING rather
    than this function's: a bare same-id ``PointAdded`` re-emit whose payload
    states no ``search_keys`` leaves the node's keys intact
    (``_upsert_point_props`` appends) while ``_apply_one``'s PointAdded arm
    rebuilds the fold entry from the payload and drops them, so that shape
    already reports a ``search_keys`` divergence on a faithful graph without
    any retraction involved. Widening the emulation to guess at it would be a
    second model of the ADD door; the gap is the fold's carry-forward to close.

    ⛔ UNGATED (``_derive_point_identifier_aliases``, never
    ``point_identifier_aliases``): whether the stale token is still on the node
    is a function of the WRITER's ``TORTOISE_IDENTIFIER_TOKENS`` at edit time,
    not of the graph's faithfulness, so the canonical form must not depend on
    the CHECKER's env (#10203 round 7, F2).
    """
    node_view = {"content": prev_content, "search_keys": prev_keys}
    flatten_search_keys_prop(node_view)
    append_identifier_aliases(
        node_view, _derive_point_identifier_aliases(node_view))
    return set(_derive_point_identifier_aliases(node_view))


def _canonical_point_fields(props: dict, skip: frozenset = frozenset(),
                            retracted=None,
                            ) -> dict:
    """The projection's declared content view of ONE point (side-agnostic).

    Applied to both the journal fold and the graph read, so the two views are
    comparable. Three normalisations make a faithful replay compare equal:

      * a ``None`` value is dropped — the writer cannot persist a null property
        (`coalesce(...)` for the fixed clauses, an explicit `v is None` filter
        in `_persist_extra_props`), so a journal-side null is "absent", not a
        value;
      * nested ``provenance.source_id`` → the graph's flat ``provenanceSource``;
        nested ``operator.op_type`` → the graph's flat ``op_type``, plus the
        graph's derived ``is_operator`` — EXCEPT for a point whose own payload
        states ``is_operator: false`` (a mitigation, see below).

    ``#5048``: a MITIGATION is a NON-operator Point that still carries an
    ``operator`` EDGE descriptor (``#4937``) solely so the replay fold can
    rebuild its ``(m)-[:IMPL]->(op)`` half. Reading that descriptor back as a
    flat ``op_type`` re-typed the mitigation's JOURNAL view as an operator
    while the (faithfully replayed) GRAPH node carries no ``op_type`` — so
    ``check_consistency`` reported a FALSE ``divergence="content"`` on
    ``op_type`` for a rebuild that was in fact byte-faithful, and its advice
    ("reconcile by replaying the journal") could never clear it. The point's
    OWN explicit-False identity therefore outranks the descriptor, exactly as
    it does in ``projection/entities.py::_upsert_point_props``.

    #8006: the ``_POINT_FLATTEN_LIST_PROPS`` keys are normalized to the graph's
    canonical STRING form on BOTH sides, through the writer's own function. The
    journal records E3's ``list[str]`` while the node holds the space-joined
    string, so comparing the raw values would report a FALSE content divergence
    on every faithfully replayed point that carries one — and the graph's
    legacy ARRAY form (#5444, which the writer's fixup repairs) normalizes too,
    so a legitimate repair is not reported as a divergence. Presence is still
    compared: a journal list with NO graph value reports the key, which is the
    coverage the pre-#8006 ``uncarried`` classification did not have.

    #8933 Stage 2: the derived IDENTIFIER ALIASES the writer appends to
    ``search_keys`` (``_upsert_point_props``). The alias is a PURE function of
    the view's own ``content``/``search_keys`` and is never recorded in the
    journal, so it states nothing the comparison does not already have —
    ``strip_identifier_aliases`` therefore takes it OUT of both sides. The
    asymmetry that preceded it (derive on the journal side only) is recorded at
    that call site as a measured P0: the revise door never derives, so every
    content edit introducing an identifier produced an unclearable false red.

    Skipped when the fold declared ``search_keys`` uncarried (the key is not in
    the view at all), so this cannot resurrect an exclusion.

    ``retracted`` (#10203 review, P1) is the STALE half of the same rule: the
    alias tokens the point's PREVIOUS content derived, which a content edit
    retracts from the node while the record keeps them. They come from the
    journal's own history (``_retracted_identifier_aliases``) because no view
    can state them — the graph has no history and the record's ``PointRevised``
    deliberately carries no derived value. Both sides lose them, so a caller
    that happened to author the token its own content derives compares clean.

    Operator ``content``/``pointKind`` are NOT dropped here: `_compare_views`
    decides them (compared when both sides carry them, reported when one-sided),
    so the exclusion stays visible instead of becoming a silent hole.
    """
    if not isinstance(props, dict):
        return {}
    out = {
        k: v for k, v in props.items()
        if k not in _NOT_COMPARED and k not in skip and v is not None
    }
    # The writer's OWN normalization, so the checker's view of a point matches
    # what the writer makes of it (#8006, #8933). Applied to the flattened copy
    # exactly as ``_upsert_point_props`` applies it. Skipped when the fold
    # declared ``search_keys`` uncarried for this point, so the normalisation
    # cannot re-add a key the uncarried classification deliberately excluded.
    flatten_search_keys_prop(out)
    # #11239: the writer's OTHER payload normalization, applied identically on
    # both sides — a payload list of mention RECORDS and the node's compact
    # JSON scalar are the same value in the graph's canonical form. No-op for a
    # view that already carries the string.
    encode_json_record_props(out)
    # #8933 Stage 2, #10203 review round 6 (measured P0): the derived IDENTIFIER
    # ALIASES come OUT of the comparison, on BOTH sides. The alias is a pure
    # function of the view's own `content`/`search_keys`, so it is not
    # independent evidence — two views that agree on `content` and on the
    # payload-owned keys are the same point whether or not the node's
    # `search_keys` happens to carry the derived token.
    #
    # The FIRST shape of this change derived it on the JOURNAL side only, and
    # that is a false red, not a proof: the revise door never derives (a content
    # edit writes `n.content` and leaves `search_keys` alone — the ruling writes
    # the alias AT CAPTURE), so any `PointRevised` introducing an identifier made
    # the reference view mint an alias the node could never hold. Measured: a
    # create + `PointRevised(new_content="error ERR-4032 on deploy")` reported
    # `ok=False`, `divergence="content"`, `fields=['search_keys']`, with the
    # action "reconcile by replaying the journal" — which reproduces the same red.
    # An unclearable red on a faithful graph is the #5048/#8006/#8317 class this
    # checker exists to refuse, and `TORTOISE_IDENTIFIER_TOKENS=0` on the same
    # journal+graph returns `ok=True`, i.e. the red was this change's alone.
    #
    # Stripping also keeps `db_hash` alias-INVARIANT (this function feeds
    # `_graph_fingerprint`), which is what makes the backfill safe: a rebuild
    # that only ADDS aliases cannot move a recorded baseline into
    # `unrecorded-mutation`. (The REMOVAL direction does move one — see the two
    # paragraphs below and the v3 → v4 entry in `_PROJECTION_STATE_FORMAT_HISTORY`.)
    #
    # ⚠️ THE REMOVAL DIRECTION IS NOT FREE, and `retracted` below is the second
    # half of it (#10203 review round 2, P2). Both halves can REMOVE a token a
    # graph really holds when that token was authored by the CALLER (the
    # ambiguity `tests/test_consistency_divergence_5011.py`
    # `::test_the_graph_fingerprint_is_alias_invariant` pins as desired): the
    # current-content half removes it while the content still derives it, the
    # stale half removes it after an edit stopped deriving it. Neither is a
    # released behaviour — the alias mechanism itself ships in this change — so
    # a baseline recorded by RELEASED code can hold such a token, moves once on
    # upgrade, and (because `record_projection_state` is gated on `ok`) would
    # keep repeating `unrecorded-mutation`. That is why v3 → v4 is appended to
    # `_PROJECTION_STATE_FORMAT_HISTORY` above: the predecessor migrates instead
    # of reding. See that history entry for the measured shape.
    strip_identifier_aliases(out, retracted)
    prov = props.get("provenance")
    if isinstance(prov, dict) and prov.get("source_id"):
        out["provenanceSource"] = prov["source_id"]
    op = props.get("operator")
    # Read the identity from the RAW payload, not from ``out``: ``skip`` may
    # legitimately exclude ``is_operator``, and reading it back out of ``out``
    # would then re-derive it from the descriptor (True) and undo this fix.
    # The rule is IMPORTED from the graph writer, not re-spelled: the checker's
    # view of a point must match what the writer makes of it, or the two
    # disagree only on the journal side — which is a false divergence.
    explicit_non_operator = is_non_operator_payload(props)
    if "is_operator" not in out:
        # A flat operator snapshot (OperatorPromoted) already carries the key;
        # never clobber it — only the nested payload needs the derivation.
        out["is_operator"] = (
            False if explicit_non_operator
            else (bool(op) if isinstance(op, dict) else False))
    if (isinstance(op, dict) and op.get("op_type")
            and not explicit_non_operator):
        out["op_type"] = op["op_type"]
    return out


def _as_f32(vec: list) -> list | None:
    """Round a vector to the store's `vecf32` width, or None if not numeric.

    ⛔ **The premise was RE-STATED for #11821 P0; the conclusion and the
    narrowing are unchanged, and the narrowing must be KEPT.** The journal no
    longer carries the ingest encoder's float64 for a vector the writer
    produced: it carries the **shortest float32 round-trip decimal** (`0.1`,
    which is OFF the float32 grid as a float64), while the node stores
    `vecf32($embedding)` (`0.10000000149011612`). So the two still differ on the
    last mantissa bits — for a different reason than before — and an exact
    comparison of a faithful replay still fails. Compare at the stored width:
    `narrow_to_stored_width(journal 0.1)` → `0.10000000149011612` == the node.

    A caller-owned (`embedding_verbatim`) vector never reaches this function:
    `_compare_views` reads the marker on either side (`consistency.py:945`) and
    normalises such a pair WITHOUT narrowing, so it compares exactly.

    #8615: the rounding itself lives in `tortoise/stored_form.py` — ONE spelling
    shared with the writer (`cache_projection.node_statement`) and with the
    record↔cache check (`reconciliation`), so the three cannot disagree about
    what width the store holds. This name stays as the journal half's local
    seam (its callers read as `jf32`/`gf32`).
    """
    return narrow_to_stored_width(vec)


def _uncarried(journal_by_id: dict) -> dict[str, dict[str, str]]:
    """Per point: journal content the projection cannot hold → ``{key: reason}``.

    Per POINT, not per key: a key that is list-valued on one point must not
    suppress the comparison of a same-named SCALAR on another (that made one
    point's list a global blind spot).

    The predicate is the writer's own: a key it explicitly handles
    (`_POINT_HANDLED`) or one already excluded with its own reason is not a
    "loss", and anything else that `_persist_extra_props` would drop (null,
    non-persistable value, undeclared list) is.

    #8006: a list-valued `_POINT_FLATTEN_LIST_PROPS` key is NOT a loss — the
    shared writer flattens it to the graph's string form, so the journal's list
    is carried (in its canonical form) rather than dropped. Excluding it here
    is what lets `_canonical_point_fields` compare it: leaving it out would have
    made the checker blind to a future regression on that very door.
    """
    out: dict[str, dict[str, str]] = {}
    for pid, props in journal_by_id.items():
        if not isinstance(props, dict):
            continue
        found: dict[str, str] = {}
        for k, v in props.items():
            if k in ("tags", "aliases"):
                # #2897: the one `_POINT_HANDLED` key whose carriage depends on
                # the VALUE's type rather than the key's presence. Its writer's
                # clause is presence+`_store_holds_prop_value` gated
                # (`_stated_tags`), so a value the store cannot HOLD AS STATED
                # is genuinely uncarried and must be NAMED — the `_POINT_HANDLED`
                # short-circuit below would swallow it, and an unnamed drop
                # surfaced as an UNCLEARABLE `divergence="content"` whose
                # `action` ("replay the journal") produces exactly the graph that
                # is already there (#8317 review round 2 with a map; round 3 with
                # `[nan]`/`[NUL]`/`[2**70]`, all reproduced). The predicate is
                # the writer's EFFECTIVE one, NOT `_is_persistable_prop_value`:
                # the shape allowlist admits a non-finite float and a huge int,
                # which the transport gate nulls and a 4.16–4.20 engine clamps
                # (6.x refuses it at parameter parse) respectively. (Deliberately
                # a NARROW `tags` case, not a reorder
                # of the generic list/persistable tests above the
                # `_POINT_HANDLED` check: `provenance` is also
                # handled-and-dict-valued, and a generic reorder would newly flag
                # it.)
                if v is not None and not _store_holds_prop_value(v):
                    found[k] = (_UNCARRIED_TAGS_UNWRITABLE if k == "tags"
                                else _UNCARRIED_ALIASES_UNWRITABLE)
                continue
            if k in _POINT_HANDLED or k in _NOT_COMPARED:
                continue
            if v is None:
                # #13207: a journaled CLEAR of the prior pair or of the two
                # server-owned markers cleared beside it (`credibility`,
                # `baseline_system_default`) is a STATEMENT ("this property was
                # explicitly removed"), not a carriage loss. Classifying it as
                # uncarried SKIPPED those keys on BOTH sides for every point
                # whose last transition cleared them — letting out-of-band graph
                # mutations read as clean (`ok=True`). `_canonical_point_fields`
                # drops `None` on both sides anyway, so the key compares as
                # ABSENT-vs-PRESENT and tampering is reported.
                if k not in (*_AUTHOR_BASELINE_PROPS, "credibility", "baseline_system_default"):
                    found[k] = _UNCARRIED_NULL
                continue
            if k in _POINT_FLATTEN_LIST_PROPS:
                # Carried in canonical form — not uncarried, whatever its
                # payload type (a list flattens, a str is already canonical).
                continue
            elif k in _POINT_JSON_RECORD_PROPS:
                # #11239: carried in canonical form too — the payload's list of
                # mention records is encoded to one JSON scalar by the same
                # writer (`encode_json_record_props`), so this is not a loss.
                # ⚠️ Only for the shapes that writer ACCEPTS: it pops a value
                # that is neither a `str` nor a `list`/`tuple` (the `pop` arm in
                # `entities.py`), so a journal carrying `mentions: 5` is a real
                # drop and must be NAMED — exactly the value-dependent carriage
                # the `tags` branch above exists for (review P3 on PR #11795).
                #
                # ⛔ BOUND, stated rather than implied (review on PR #11795): on
                # the `PointAdded`/`PointRevised` path the fold applies the same
                # predicate FIRST (`stated_json_record_prop` → `_apply_one`), so
                # a store-refusing value is removed upstream and never arrives
                # here. It DOES arrive on the PROMOTION arms — `_fold_journal`
                # merges a `PointPromoted`'s snapshot verbatim (`merged.update(p)`
                # / `merged | p`) with no disposition pass — which is reachable
                # from `check_consistency` and is where these tests earn their
                # keep (a foreign or older-emitter snapshot, and a promotion that
                # copies the node's own scalar). On the ordinary path what the
                # branch still decides is (i) the EMPTY list, which must not be
                # reported as an `_UNCARRIED_LIST` loss, and (ii) the
                # non-str/non-list shapes the fold's `skip` arm leaves in the
                # view. Pinned by
                # `tests/test_mention_write_11239.py::test_the_uncarried_branch_names_what_the_encoder_pops`
                # and `…::test_a_promotion_carrying_a_store_refusing_scalar_is_named_uncarried`.
                if isinstance(v, str):
                    # A canonical string is carried only when the STORE can hold
                    # it EXACTLY: `#7369` degrades a NUL / lone-surrogate string
                    # to null before dispatch, so the property never lands. Same
                    # predicate as the `tags` branch above.
                    if not _store_holds_prop_value(v):
                        found[k] = _UNCARRIED_JSON_RECORD_UNWRITABLE
                    continue
                if isinstance(v, (list, tuple)):
                    # Judged on the writer's OUTPUT, not on the payload type: the
                    # store receives `encode_json_record_props(v)`, so a record
                    # whose encoded scalar it cannot carry (a lone surrogate in a
                    # `surface`) is as uncarried as its `str` spelling. Same
                    # predicate, both spellings — defence for the hand-built
                    # case above.
                    _view = {k: v}
                    encode_json_record_props(_view)
                    _encoded = _view.get(k)
                    if _encoded is not None and not _store_holds_prop_value(
                            _encoded):
                        found[k] = _UNCARRIED_JSON_RECORD_UNWRITABLE
                    continue
                # A shape neither carried nor encoded: `encode_json_record_props`
                # POPS it, so `_is_persistable_prop_value` is not the reason it
                # is missing (measured: `_is_persistable_prop_value(5)` is True).
                found[k] = _UNCARRIED_JSON_RECORD_POPPED
                continue
            elif isinstance(v, list) and k not in _POINT_LIST_PROPS:
                if k == "semantics":
                    if not _store_holds_prop_value(v):
                        found[k] = _UNCARRIED_NON_PERSISTABLE
                    continue
                found[k] = _UNCARRIED_CONTENT_PROPS.get(k, _UNCARRIED_LIST)
            elif not _is_persistable_prop_value(v):
                found[k] = _UNCARRIED_NON_PERSISTABLE
        if found:
            out[pid] = found
    return out


def _compare_views(journal_by_id: dict, graph_by_id: dict,
                   uncarried: dict | None = None,
                   projection=None,
                   retracted: dict | None = None,
                   derived_kcid_ids: set[str] | frozenset[str] | None = None,
                   ) -> tuple[list[dict], int, int, dict, dict]:
    """The field-aware verdict, the per-id/field diagnosis, and what was excluded.

    Presence is compared for EVERY id (a ghost, or a lost write, is a
    divergence even when the SIZE is unchanged). Content is compared
    presence-conditionally — see the declared tables above.

    Returns ``(mismatches, divergent_count, compared_embeddings, excluded_seen,
    one_sided_seen)``

    — `mismatches` is CAPPED at `_MAX_DIVERGENT_POINTS` while
    `divergent_count` is the true total, so a caller must never derive the
    count from the list.

    Three rules are worth reading the code for rather than the summary:

    * the EMBEDDING is direction-sensitive. A graph-only vector is legitimate
      (the pre-#5004 recompute path for a strip-era journal); a JOURNAL-only
      vector is legitimate only where the writer declares a refusal (an operator
      node, or a width the store cannot hold, #5004) — anywhere else it is a
      divergence, which is the case a presence-conditional comparison used to
      lose;
    * the one-sided keys are reported, never silently skipped;
    * a graph-only `createdAt`/`expiredAt` is skipped because the writer's own
      fallback is a wall-clock timestamp — and the skip is reported.
    """
    uncarried = uncarried or {}
    mismatches: list[dict] = []
    divergent_count = 0
    compared_embeddings = 0
    excluded_seen: dict[str, str] = {}
    one_sided_seen: dict[str, str] = {}
    required_dim = getattr(projection, "required_embedding_dim", None)
    for pid in sorted(set(journal_by_id) | set(graph_by_id)):
        if pid not in journal_by_id or pid not in graph_by_id:
            divergent_count += 1
            if len(mismatches) < _MAX_DIVERGENT_POINTS:
                mismatches.append({"id": pid, "fields": ["__present__"]})
            continue
        jprops = journal_by_id.get(pid) or {}
        gprops = graph_by_id.get(pid) or {}
        # Report every excluded key actually present, so the un-modelled surface
        # is visible on a green run too.
        for k in set(jprops) | set(gprops):
            if k in _EXCLUSION_REASONS:
                excluded_seen.setdefault(k, _EXCLUSION_REASONS[k])
        # #13207: the author-set pair is NOT excluded here — `set_point_baseline`
        # journals every write that moves it, so a graph-only value is a real
        # divergence and must be reported as one. The only skip left is
        # `_uncarried`'s, which no longer covers the pair (see its `v is None`
        # arm).
        skip = frozenset(uncarried.get(pid, {}))
        # Both sides are the SAME canonical view now (the #8933 alias is
        # stripped symmetrically — see `_canonical_point_fields`), so neither
        # carries a writer-only derivation the other cannot. `retracted` is the
        # STALE half of the same strip: the tokens a content edit retracted from
        # the node while the record kept them (#10203 review, P1).
        stale = retracted.get(pid) if retracted else None
        jf = _canonical_point_fields(jprops, skip, stale)
        gf = _canonical_point_fields(gprops, skip, stale)
        is_operator = bool(jf.get("is_operator") or gf.get("is_operator"))
        fields: list[str] = []
        for k in sorted(set(jf) | set(gf)):
            in_journal, in_graph = k in jf, k in gf
            if in_journal != in_graph:
                if (k == "kindConceptId" and in_journal and not in_graph
                        and derived_kcid_ids is not None and pid in derived_kcid_ids):
                    one_sided_seen.setdefault(
                        k,
                        "#15783 — derived deterministically from kind on journal fold "
                        "for pre-#15783 graph nodes lacking stored property",
                    )
                    continue
                if k in _ONE_SIDED_REASONS:
                    one_sided_seen.setdefault(k, _ONE_SIDED_REASONS[k])
                    continue
                if k in _OPERATOR_ABSENT_PROPS and is_operator:
                    # #548 — the journal seam synthesizes them; the live operator
                    # node never has them. Compared when BOTH sides carry them
                    # (below), reported when only one does.
                    one_sided_seen.setdefault(k, _OPERATOR_ABSENT_REASON)
                    continue
            if not in_journal:
                # A graph-only key is faithful when the writer's own default put
                # it there, or when its value is a non-deterministic fallback.
                if k in _WRITER_DEFAULTS and _values_equal(
                        gf[k], _WRITER_DEFAULTS[k]):
                    excluded_seen.setdefault(
                        k, _WRITER_DEFAULTS_REASON)
                    continue
                if k in _GRAPH_DEFAULTED_PROPS:
                    excluded_seen.setdefault(k, _GRAPH_DEFAULTED_REASON)
                    continue
            if not (in_journal and in_graph) \
                    or not _values_equal(jf[k], gf[k]):
                fields.append(k)
        jvec = jprops.get("embedding") if isinstance(jprops, dict) else None
        gvec = gprops.get("embedding") if isinstance(gprops, dict) else None
        jvec_present = isinstance(jvec, list) and len(jvec) > 0
        gvec_present = isinstance(gvec, list) and len(gvec) > 0
        if jvec_present and gvec_present and len(jvec) == len(gvec):
            compared_embeddings += 1
            # The journal is the AUTHORITY on the storage FORM (`embedding_verbatim`
            # rides the journal payload). Reading it from the graph would let a
            # narrowed vector hide behind a dropped flag on its own node.
            verbatim = bool(jprops.get("embedding_verbatim")) \
                or bool(gprops.get("embedding_verbatim"))
            if verbatim:
                # Through the writer's OWN normaliser: a journal vector is a
                # FILE, so a non-numeric / non-finite / over-range element must
                # DEGRADE to "not equal" rather than raise inside the check
                # (`_writable_journalled_vector` handles exactly this class,
                # #5004/#19 — a bare `float()` raised ValueError/OverflowError
                # here and made the gate un-runnable until the journal was
                # hand-repaired). A non-writable vector on either side falls
                # back to a raw comparison, which cannot raise.
                jnorm = _writable_journalled_vector(jvec)
                gnorm = _writable_journalled_vector(gvec)
                if jnorm is not None and gnorm is not None:
                    same = jnorm == gnorm
                else:
                    same = _vec_raw_equal(list(jvec), list(gvec))
            else:
                jf32, gf32 = _as_f32(jvec), _as_f32(gvec)
                same = (jf32 is not None and jf32 == gf32)
            if not same:
                fields.append("embedding")
        elif jvec_present and gvec_present:
            # Both sides carry a vector, of DIFFERENT width. `replay(journal)`
            # cannot produce that (`n.embedding=vecf32($embedding)` writes the
            # journal's width), so the graph holds a vector the journal does not
            # describe — a divergence, not a near-miss (#4194/#4280).
            fields.append("embedding")
        elif jvec_present and not gvec_present:
            # DIRECTION MATTERS. A graph-only vector is faithful (the pre-#5004
            # recompute path for a strip-era journal), but a JOURNAL-only vector
            # is only faithful where the writer DECLARES a refusal — an operator
            # node (no content to rank) or a width the store cannot hold
            # (#5004, recorded decision). Anywhere else the graph lost a vector
            # the journal recorded, and a presence-conditional comparison let
            # that through.
            if is_operator:
                one_sided_seen.setdefault(
                    "embedding", "#5004 — the writer refuses a journalled "
                    "vector for an operator point (no content to rank)")
            elif required_dim is not None and len(jvec) != required_dim:
                one_sided_seen.setdefault(
                    "embedding", "#5004 — the writer refuses a journalled "
                    f"vector of width {len(jvec)} in a store of width "
                    f"{required_dim} rather than rewriting it")
            else:
                fields.append("embedding")
        if fields:
            divergent_count += 1
            if len(mismatches) < _MAX_DIVERGENT_POINTS:
                mismatches.append({"id": pid, "fields": sorted(set(fields))})
    return (mismatches, divergent_count, compared_embeddings,
            excluded_seen, one_sided_seen)


def _digest(views: dict) -> str:
    """Order-independent SHA-256 of a canonical (sorted, compact) JSON view."""
    canonical = json.dumps(
        views, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entity_node_view(props: dict) -> dict:
    """The canonical view of ONE non-Point reference-fold node (#7936).

    Exactly the fields the entity leg DECIDES (``_ENTITY_BELIEF_FIELDS`` plus
    ``status``). ONE builder, read by both ``_graph_entities`` (the
    comparison) and ``_graph_fingerprint`` (the baseline) — a second hand-copied
    field list is how a widened writer drifts out of the baseline silently.

    The two consumers do NOT decide the same field set, and the difference is
    stated rather than flattened: the COMPARISON bounds ``status`` to
    ``entity_parity_bounds["status_compared"]`` (``Object`` / ``Subject`` /
    ``Event`` since #15147), while this view carries ``status`` on EVERY
    reference-fold label, so the BASELINE sees a ``status`` write on a label the
    comparison does not decide too. Covering a field the comparison declares
    undecidable is deliberate on the baseline's side: a field nobody folds is
    exactly a field a graph-only write can move unnoticed.

    An ``:Event``'s ``status`` cannot manufacture a false red either, but NOT
    because the value is constant — in-tree Events DO carry it (``status`` is
    not in ``_EVENT_HANDLED``, so ``_persist_extra_props`` puts a
    writer-supplied ``status`` on the node, and ``sdk._promote_incident_operators``
    reads it as a live/draft gate; see the `_EVENT_HANDLED` note in
    ``projection/entities.py``). The reason is SYMMETRY: live and replay write
    that prop through the same ``_upsert_event`` → ``_persist_extra_props``
    path, and a live ``status`` change is journalled as ``EntityMutated``, so a
    reproduced value cannot move ``db_hash`` and the baseline only moves on a
    write ``replay(journal)`` cannot reproduce — the #4240 class it exists to
    catch. Read this as a bound on the WRITERS, not on the value.

    ``status`` is always present (``None`` when the node carries none) because
    the entity leg compares it presence-conditionally: a stub minted by
    ``_event_plain_merge`` has NO ``status`` at all (``MERGE … ON CREATE SET
    s.id=…, s._stub=true``), and a stub that later gains ``live`` is a real
    move — the digest must see it as one. ``_stub`` itself is deliberately NOT
    covered: it is a discriminator the canonical registration CLEARS, so
    including it would move the baseline on the adoption of a node the journal
    did describe.
    """
    rec = {"status": props.get("status")}
    for key in _ENTITY_BELIEF_FIELDS:
        if key in props:
            rec[key] = props[key]
    return rec


def _graph_fingerprint(graph_view: dict,
                      uncarried: dict | None = None,
                      retracted: dict | None = None,
                      skos_view: dict | None = None,
                      *,
                      optional_shipped_skos: bool = False) -> dict:
    """Pure GRAPH-only canonical view — the baseline a later run compares to.

    ``graph_view`` is the ONE ``(label, id)`` graph index (:func:`_graph_view`),
    covering every label the reference fold models — listed here from
    ``_GRAPH_VIEW_LABELS`` (the one home) rather than re-typed from memory:
    ``Point`` through ``_canonical_point_fields`` and every label in
    ``_GRAPH_VIEW_LABELS`` after it through :func:`_entity_node_view`.
    Keying it by label is what stops a non-Point node
    from being invisible to the baseline (#7936): with a Point-only index a
    graph-only ``Object``/``Subject``/``Event`` — or a belief/status rewrite on
    one — left ``db_hash`` unmoved, so the check reported a clean graph for a
    mutation ``replay(journal)`` cannot reproduce while the SAME mutation on a
    ``:Point`` was ``unrecorded-mutation``. Pinned by
    ``tests/test_7936_reference_fold_label_rekey.py``.

    The returned view is NESTED by label (``{label: {id: view}}``) rather than
    keyed by a tuple: :func:`_digest` hands this to ``json.dumps``, whose object
    keys must be strings — a tuple key raises ``TypeError``. Nesting is also the
    unambiguous form: a ``:Point`` and an ``:Event`` may legitimately share an
    id (#7936 P2), so a flat ``{id: view}`` would collapse them.

    Covers the same declared content plus the embedding, so a vector-only
    rewrite of an otherwise-identical graph still moves the baseline (and so
    cannot hide behind the presence-conditional embedding comparison).

    It reads ONLY the graph, but it is NOT independent of the journal: one skip
    set below (`uncarried`) is journal-derived, deliberately — a digest that
    ignored it would move on every legitimate repair of an uncarried list prop
    and report that repair as an unrecorded mutation. `retracted` (#10203
    review, P1) is the second, for the same reason: the STALE identifier aliases
    a content edit retracts are present or absent depending on the WRITER's
    ``TORTOISE_IDENTIFIER_TOKENS`` gate and on whether the caller happened to
    author the same token, so a digest that kept them would re-baseline on a
    bisect flip. The journal dependence is therefore narrow and declared, not
    absent.

    The keys the COMPARISON declares undecidable are dropped here too, because a
    DECLARED asymmetry must not move the baseline and be read as an unrecorded
    mutation:

      * the one-sided parity keys — a live-only `speaker`/`embedding_verbatim`;
      * `_GRAPH_DEFAULTED_PROPS` — the non-deterministic writer fallbacks the
        journal never states (the baseline is what catches a rewrite of those);
      * the per-point `uncarried` keys — an undeclared list survives on a LIVE
        graph and is DROPPED by the replayed writer (#2795), so without this a
        repair reads as an unrecorded mutation for ever;
      * the operator `content`/`pointKind` (#548) — the live node lacks them and
        a replayed one has them.

    KNOWN BOUND, stated rather than implied: a graph-only change to a key in
    those skip sets cannot be attributed to a journal delta once the journal has
    advanced, so it can neither be flagged nor distinguished from the legitimate
    live/replay asymmetry. The sets are REPORTED on every run
    (`uncarried_journal_fields`, `one_sided_fields`, `excluded_fields`), so the
    bound is visible; the follow-up that would close it (per-point hashes
    attributed to the journal delta) is filed separately.
    """
    uncarried = uncarried or {}
    retracted = retracted or {}
    out: dict = {}
    for (label, nid), props in graph_view.items():
        props = props if isinstance(props, dict) else {}
        if label != "Point":
            out.setdefault(label, {})[nid] = _entity_node_view(props)
            continue
        skip = set(_ONE_SIDED_REASONS) | set(_GRAPH_DEFAULTED_PROPS)
        skip |= set(uncarried.get(nid, {}))
        # #13207: the author-set pair is in the digest too, for the same reason
        # it is in the comparison — the producer journals every write that moves
        # it, so a digest that moves is a write the journal did NOT record.
        view = _canonical_point_fields(props, frozenset(skip),
                                       retracted.get(nid))
        if props.get("is_operator"):
            for k in _OPERATOR_ABSENT_PROPS:
                view.pop(k, None)
        if isinstance(props.get("embedding"), list):
            view["embedding"] = props["embedding"]
        out.setdefault(label, {})[nid] = view
    if isinstance(skos_view, Mapping):
        if optional_shipped_skos:
            base_s, base_c, base_e = _shipped_skos_baseline()
            fp_schemes = {
                k: v for k, v in (skos_view.get("schemes") or {}).items()
                if base_s.get(k) != v
            }
            fp_concepts = {
                k: v for k, v in (skos_view.get("concepts") or {}).items()
                if base_c.get(k) != v
            }
            fp_edges = {
                k: v for k, v in (skos_view.get("edges") or {}).items()
                if base_e.get(k) != v
            }
        else:
            fp_schemes = dict(skos_view.get("schemes") or {})
            fp_concepts = dict(skos_view.get("concepts") or {})
            fp_edges = dict(skos_view.get("edges") or {})
        if fp_schemes:
            out["ConceptScheme"] = fp_schemes
        if fp_concepts:
            out["Concept"] = fp_concepts
        if fp_edges:
            out["SKOS_EDGES"] = fp_edges
        if skos_view.get("duplicates"):
            out["SKOS_DUPLICATES"] = sorted(
                (_canonical_props(d) for d in skos_view["duplicates"]), key=str,
            )
        if skos_view.get("keyless"):
            out["SKOS_KEYLESS"] = sorted(
                (_canonical_props(d) for d in skos_view["keyless"]), key=str,
            )
    return out


# ── #5011: the watermark + baseline, stored WITH the reconstruction source ──
#
# A sidecar next to the event log — the same shape `recover_from_log` already
# reads for the #2943 pre-wipe snapshot — NOT a graph node. A graph node would
# have to be excluded from every node-counting surface (the export skip set in
# `hosted_api.py`, the DR dump's data-node count, `migrate_db`, `backup`'s RDB
# probe, the recovery emptiness test), and `_EXPORT_SKIP_LABELS` is outside this
# lane's file family. A sidecar touches none of them.
#
# ⚠️ This OVERRIDES the design decision recorded on #5011 (§3), which specified a
# `:ProjectionState` node in the projection's own graph; the issue carries the
# `OVERRIDES:` line and the reason (the export skip set is out of family). The
# override has a CONSEQUENCE that the node form did not: a rebuild wipes the
# graph and so would have cleared a node baseline, but nothing clears this file —
# so a repair that lands without a check makes the next run report
# `unrecorded-mutation` until the operator re-baselines, and that divergence's
# `action` names the repair case.
#
# Trade-off, stated: the state is keyed to the JOURNAL path, so it is
# per-projection where one journal feeds one projection — every supported
# deployment shape, and the journal is the reconstruction source the invariant
# names.
_PROJECTION_STATE_SUFFIX = ".projection-state.json"
# The format HISTORY, oldest first. `_PROJECTION_STATE_FORMAT` is its LAST
# entry; every earlier one is a KNOWN PREDECESSOR the migration below
# re-baselines instead of refusing for ever.
#
# ⛔ BUMPING THE FORMAT MEANS APPENDING HERE. A new format whose predecessor is
# not appended makes that predecessor an UNKNOWN format, which falls back to the
# pre-migration reading (UNTRUSTED, baseline inert for ever) — the fail-safe
# direction, and the suite's `_PROJECTION_STATE_FORMAT - 1` predecessor fixture
# reds loudly when it happens, so the omission cannot ship silently.
#
# v1 → v2 (#2897): the per-point canonical view widened by `tags`. It left
# `_UNCARRIED_CONTENT_PROPS` so the field-aware comparison would SEE it, and the
# same view feeds `_graph_fingerprint` — so `projection_hash_sha256` MOVES for
# every existing baseline whose graph holds a tag. Without a migration the next
# run would find `journal_moved=False, graph_moved=True` and report
# `unrecorded-mutation` on a healthy graph — an `action` telling the operator to
# hunt an unjournalled writer that does not exist.
#
# #8268/#7936: the bump ALONE was the precursor, and it was not enough. A
# superseded format was read as untrusted, and `record_projection_state` is
# gated on `state_error is None` — so the baseline half stayed INERT for ever
# and the migration was unreachable. Recognising a well-formed predecessor and
# re-baselining it is what makes a digest widening landable at all, and it is
# the prerequisite #7936's `(label, id)` re-key names: that is a SECOND widening
# of the same digest and needs `_PROJECTION_STATE_FORMAT` → 3 (append `3`; `2`
# then migrates too, exactly like `1` does now).
#
# v2 → v3 (#7936): the `(label, id)` re-key. `_graph_fingerprint` now folds the
# WHOLE graph index (`_graph_view`: Point + Object/Subject/Event), so
# `projection_hash_sha256` moves again for every existing baseline that holds a
# non-Point node — which is every real graph. Same consequence as v1 → v2,
# same answer: append the format, let a v2 sidecar migrate on the next healthy
# recording run. Without the bump the first post-upgrade run would read a
# healthy graph as `journal_moved=False, graph_moved=True` — an
# `unrecorded-mutation` whose `action` sends the operator hunting an
# unjournalled writer that does not exist.
# v3 → v4 (#10203): the identifier-ALIAS canonical form
# (`strip_identifier_aliases`, BOTH halves). Each half REMOVES a token a graph
# really holds when the CALLER named the alias themselves — the current-content
# half while the content still derives it, the STALE half (#10203 review P1)
# after an edit stopped deriving it. Released code has neither half, so a
# baseline recorded on such a graph moves once, and `record_projection_state` is
# gated on `ok`, which makes the red STICKY: every later run repeats
# `unrecorded-mutation` and its action sends the operator hunting an unjournalled
# writer that does not exist. Measured (review round 2, docker lane): the
# released shape `create(search_keys="err4032 release")` over
# `content="error ERR-4032 on deploy"` then `update(content="deploy failed")`
# leaves the token on the graph; its fingerprint is `782470cd…` without the stale
# half and `7a15bb6f…` with it. Same consequence and same answer as v1 → v2
# (`tags`) and v2 → v3 (the `(label, id)` re-key): append the format, so a v3
# sidecar is a KNOWN predecessor that migrates on the next healthy recording
# run.
# v4 → v5 (#9974 R1): the `:Object`/`:Subject` BIRTH status is DERIVED-OR-ABSENT.
# `_entity_node_view` folds `status` into the baseline, and the released fold
# seeded `coalesce($st, 'live')` for a record that stated no status — that
# property is now ABSENT (and reads LIVE, `live._terminal_excluded`). Every
# entity registered by a producer that never stated a status therefore loses the
# property on the first post-upgrade replay, so `db_hash` moves while the journal
# does not — `unrecorded-mutation` on a healthy graph, sticky because
# `record_projection_state` is gated on `ok`. Same consequence and same answer as
# v1 → v2 (`tags`), v2 → v3 (the `(label, id)` re-key) and v3 → v4 (identifier
# aliases): append the format, so a v4 sidecar is a KNOWN predecessor that
# migrates on the next healthy recording run.
# v5 → v6 (#13207): the author-set prior pair (`baseline_alpha`/
# `baseline_beta`) LEFT the static digest skip. `_set_point_baseline` now
# journals every write that moves it, so the pair is comparable on both sides —
# and the digest is where an UNRECORDED write has to show. Widening the digest
# moves `db_hash`/`projection_hash_sha256` for every existing baseline whose
# graph holds an author-set pair, which is what `tags` did at v1 → v2; without
# the bump the first post-upgrade run reads a healthy graph as
# `journal_moved=False, graph_moved=True` — an `unrecorded-mutation` whose
# action sends the operator hunting an unjournalled writer that does not exist.
# Same consequence and same answer as every bump above: append the format, so a
# v5 sidecar is a KNOWN predecessor that migrates on the next healthy recording
# run.
# v6 → v7 (#16503): SKOS taxonomy state (``ConceptScheme``, ``Concept``, and
# taxonomy edges ``TAGGED``/``HAS_KIND``/``HAS_GENRE``/``BROADER``/``RELATED``/
# ``EXACT_MATCH``) joined ``_graph_fingerprint`` so unrecorded SKOS graph writes
# move ``db_hash``. Append format 7 so existing healthy v6 sidecars auto-migrate
# cleanly as ``state_superseded_format=6`` rather than false ``unrecorded-mutation``.
# v7 → v8 (#16580): ``optional_shipped_skos`` in the fingerprint is derived from
# the GRAPH (a graph that holds only the shipped SKOS baseline) instead of from
# the journal's ``optional_shipped_skos`` flag, so a healthy graph whose
# journal fold says False and whose graph holds only the baseline (or the
# reverse) moves its digest on BOTH sides of the comparison. Append format 8
# so a v7 sidecar is a KNOWN predecessor and re-baselines once instead of
# reading a healthy graph as ``unrecorded-mutation`` (which is sticky because
# `record_projection_state` is gated on `ok`).
_PROJECTION_STATE_FORMAT_HISTORY: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8)
_PROJECTION_STATE_FORMAT: int = _PROJECTION_STATE_FORMAT_HISTORY[-1]
_PROJECTION_STATE_SUPERSEDED_FORMATS: frozenset[int] = frozenset(
    _PROJECTION_STATE_FORMAT_HISTORY[:-1])


def projection_state_path(log_path) -> str:
    """The sidecar path for a journal. `.json`, never `.jsonl`, so it can never
    be mistaken for a second journal by `recover_from_log`'s single-log check."""
    return str(log_path) + _PROJECTION_STATE_SUFFIX


def baseline_warning(result: dict, log_path) -> str | None:
    """The operator-visible warning for a STRANDED baseline, or ``None``.

    #2897 review round 2: ``check_consistency`` can return ``ok=True`` while the
    BASELINE half of the invariant is inert. An untrusted sidecar — a torn file,
    a planted FIFO/symlink, a malformed watermark — makes
    :func:`read_projection_state` error, so ``stored`` is ``None`` and every run
    ADOPTS. ``state_recorded`` is gated on ``state_error is None``
    (deliberately: recording over an untrusted state would destroy the only
    evidence of what the graph looked like before), so the state is never
    replaced either. The green verdict says nothing about any of that, which is
    how an inert guard reads as a healthy graph — so the surface names it, with
    the recovery, instead of leaving it to a field the CLI never printed.

    #8268/#7936: a WELL-FORMED predecessor format is no longer in that class —
    it is MIGRATED (re-baselined at the current format) on a healthy recording
    run, so it is reported as the migration it is, not as an inert/stranded
    guard. The only remaining inert case is a read-only run
    (``record_state=False``), where the predecessor is still awaiting its
    re-baseline.

    A function rather than inline prose in ``__main__`` so the surface is
    PINNED by a test without needing a live URI (the CLI's ``--db`` resolves
    only ``docker``/``redis``/``rediss``).
    """
    superseded = result.get("state_superseded_format")
    if superseded is not None and not result.get("state_error"):
        if result.get("state_recorded"):
            return (
                f"projection baseline MIGRATED (format {superseded} -> "
                f"{_PROJECTION_STATE_FORMAT}) — the recorded digest was written "
                "by an older format, so it was re-baselined on this healthy "
                "run. A graph write that bypassed the journal BEFORE this run "
                "cannot be seen by the new baseline."
            )
        return (
            f"projection baseline SUPERSEDED (format {superseded} -> "
            f"{_PROJECTION_STATE_FORMAT}) and the baseline half is INERT until a "
            "RECORDING run re-baselines it — a graph write that bypasses the "
            "journal cannot be detected while it is inert. Re-run with recording "
            "enabled to migrate it."
        )
    error = result.get("state_error")
    if not error:
        return None
    return (
        f"projection baseline UNTRUSTED ({error}) — the baseline check is INERT "
        "until it is re-baselined, so a graph write that bypasses the journal "
        "cannot be detected on this graph. Confirm no unjournalled writer "
        f"exists, then remove {projection_state_path(log_path)} and re-run to "
        "record a fresh baseline."
    )


def read_projection_state(log_path) -> tuple[dict | None, str | None]:
    """Read ``(state, error)`` for a journal.

    ``(None, None)`` means "no TRUSTED baseline" — never baselined (the normal
    ADOPTION case), OR a well-formed predecessor format awaiting migration
    (:func:`read_projection_state_detail` reports that predecessor separately;
    this view collapses it to "no trusted baseline" so a caller that cannot
    migrate still adopts rather than mistaking version skew for corruption).
    ``(None, "<why>")`` means a baseline exists but cannot be trusted; the
    caller must not treat that as a divergence, and must not silently adopt
    over it either, so the reason is reported.
    """
    state, error, superseded = read_projection_state_detail(log_path)
    if superseded is not None:
        return None, None
    return state, error


def read_projection_state_detail(
        log_path) -> tuple[dict | None, str | None, int | None]:
    """``(state, error, superseded_format)`` for a journal.

    The third element is the format of a WELL-FORMED predecessor sidecar
    (#8268/#7936) — version skew, not evidence of corruption. It is reported so
    ``check_consistency`` can MIGRATE it (re-baseline at the current format on
    the next healthy run) instead of reading it as untrusted and leaving the
    baseline half of the invariant inert for ever.

    A malformed sidecar (a bad watermark/digest, a FIFO, a symlink, a torn
    file, an UNKNOWN format) keeps ``superseded_format = None`` and stays
    exactly as untrusted as it was: "never overwrite a baseline we could not
    read" is unchanged for anything that is not a known, well-formed
    predecessor.
    """
    path = projection_state_path(log_path)
    try:
        # `lstat`, then a regular-file check: a FIFO planted at this path would
        # hang an unbounded `open()` read, and a symlink would read a file the
        # sidecar does not own. Both are operator-tier (the journal DIRECTORY is
        # writable), and both are cheap to refuse.
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None, None
    except OSError as e:
        return None, f"projection state unreadable: {e}", None
    if not stat.S_ISREG(st.st_mode):
        return None, "projection state is not a regular file", None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:  # any unreadable sidecar is untrusted
        return None, f"projection state unreadable: {e}", None
    if not isinstance(data, dict):
        return None, "projection state is not a JSON object", None
    seq = data.get("last_applied_seq")
    digest = data.get("projection_hash_sha256")
    fmt = data.get("format_version")
    # The FORMAT gate runs first so its message is the one reported, but a known
    # predecessor is NOT thereby exempt from the structural gate below:
    # `superseded_format` is a verdict on a WELL-FORMED older sidecar, never a
    # bypass of the malformed/tampered checks. An unknown format (0, 99, a
    # string, `true`, `1.0`, a FUTURE version written by newer code) is
    # untrusted — an older build must never overwrite a newer baseline.
    #
    # `isinstance(fmt, bool)`/`not isinstance(fmt, int)` FIRST, before the
    # membership test: `_PROJECTION_STATE_SUPERSEDED_FORMATS` is a frozenset of
    # ints and `in` binds by `==`/`hash`, so `True in frozenset({1})` and
    # `1.0 in frozenset({1})` are BOTH True. Without the type check a boolean
    # or float `format_version` is coerced into the known-predecessor set and
    # MIGRATED (re-baselined and OVERWRITTEN) instead of refused — the one
    # class the docstring above promises is still treated as untrusted. Same
    # strict-bool rule as the watermark and `_values_equal`, on the path that
    # reads operator-planted sidecars.
    if isinstance(fmt, bool) or not isinstance(fmt, int) \
            or (fmt != _PROJECTION_STATE_FORMAT
                and fmt not in _PROJECTION_STATE_SUPERSEDED_FORMATS):
        return None, (f"projection state format {fmt!r} "
                      f"is not {_PROJECTION_STATE_FORMAT}"), None
    # `isinstance(seq, bool)` first: `isinstance(True, int)` is true, so a
    # boolean watermark would otherwise be accepted as a valid baseline (and
    # `True == 1` would then trust it against a 1-event journal). Same strict
    # bool rule as `_values_equal`, on the path that reads operator-planted
    # sidecars.
    if isinstance(seq, bool) or not isinstance(seq, int) \
            or not isinstance(digest, str) \
            or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None, f"projection state malformed (seq={seq!r})", None
    if fmt != _PROJECTION_STATE_FORMAT:
        return None, (f"projection state format {fmt!r} is a superseded "
                      f"predecessor of {_PROJECTION_STATE_FORMAT}"), fmt
    return {
        "last_applied_seq": seq,
        "content_hash": digest,
        "format_version": fmt,
        "updatedAt": data.get("updatedAt"),
    }, None, None


def record_projection_state(log_path, *, last_applied_seq: int,
                            content_hash: str) -> bool:
    """Atomically write the watermark + baseline digest next to the journal.

    Best-effort: a read-only directory must not fail the check, so the outcome
    is returned (and reported) rather than raised.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash or ""):
        return False
    payload = {
        "format_version": _PROJECTION_STATE_FORMAT,
        "last_applied_seq": int(last_applied_seq),
        "projection_hash_sha256": content_hash,
        "updatedAt": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
    }
    path = projection_state_path(log_path)
    # Per-process tmp: two concurrent runs sharing one tmp path would interleave
    # and publish a TORN sidecar, and the next run would read it as unreadable
    # and (correctly) refuse to re-baseline — permanently disabling the baseline
    # half. `O_EXCL|O_NOFOLLOW` also refuses a planted symlink/FIFO at the tmp
    # path (`embedded_reaper.py` uses the same per-pid convention).
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except Exception as e:  # report, never raise (best-effort)
        logger.warning("could not record projection state at %s: %s", path, e)
        with suppress(OSError):
            os.unlink(tmp)
        return False


# The BELIEF half of a terminalizing write: `decay_clause` (live.py) appends
# `confidence=0.5, posterior_alpha=1.0, posterior_beta=1.0` — crash-atomic with
# the status/flag write it rides. The replay folds the same values (at the
# event's own seq, per #2884), so the journal side must too.
_DECAY = {"confidence": 0.5, "posterior_alpha": 1.0, "posterior_beta": 1.0}


class _RestampSignatureError(TypeError):
    """#7719: the terminalizer consumer was called with a bad signature.

    Distinct from a bare ``TypeError`` so ``recover_from_log``'s per-record
    ``except Exception`` cannot degrade a programming error into a ``torn``
    skip — which would leave ``recovered=True`` standing over a journal whose
    terminalizers were never folded (the exact false PASS #7719 closes).
    """


def _fold_journal(events: list[dict], retracted_out: dict | None = None,
                  derived_kcid_ids: set[str] | None = None) -> dict:
    """The journal side of the comparison: the writer's own fold, PLUS the
    lifecycle arms `fold` does not have.

    `fold` is the in-memory POINT-only index. It HAS an arm for `PointRetracted`
    (status, the vacuity belief, and the #5048 recorded `updatedAt` — no belief
    decay), and none for `PointPromoted`,
    `OperatorPromoted`, `PointSuperseded` or `PointInvalidated` — a documented,
    intentional scope gap its own `_NO_POINT_FOLD` names (#3692 records the same
    four). The GRAPH writer folds all of them: `apply()` for the promotions,
    and `rebuild_all`'s deferred pass for supersede/invalidate, so a reference
    built on `fold` alone reports a healthy graph as diverged on any promotion
    and on any retract/supersede/invalidate.

    ⚠️ `recover_from_log` does NOT reach `rebuild_all` on its normal path — it
    replays through `projection.apply()`, which has no arm for
    `PointSuperseded`/`PointInvalidated` (#3305) and so cannot rebuild the props
    this arm folds. The reference is still `rebuild_all`'s full-fidelity replay
    (it is what the invariant `derived = replay(journal)` means), but a graph
    repaired that way stays diverged until #3305 lands, and the returned
    `action` says so rather than sending the operator round a repair loop.

    Folded in ONE ORDERED PASS, deliberately: the writer applies each
    terminalizer's decay at its own journal position (#2884 A3 — the fold used
    to apply it post-hoc and clobbered every later belief writer), so a
    PointRevised AFTER a retract must win. Taking `fold(events)` and then
    re-applying the lifecycle arms over the whole list would reintroduce the
    exact defect the writer removed.

    Ground truth is `_apply_one` — the same function `fold` loops over — so the
    base types cannot drift from the writer's fold; only the four missing arms
    are ours:

      PointPromoted / OperatorPromoted  — upsert the snapshot (with the
        operator-ness synthesis that prevents a silent operator→claim
        conversion). Merge, not replace: `_upsert_point_props` only SETs the
        keys the payload carries, except `content`/`is_operator`/`op_type`
        and — since #8488 — `embeddingText`, which it sets UNCONDITIONALLY
        (`n.embeddingText=$et`, `projection/entities.py`: an absent value is
        None and `SET …=NULL` REMOVES, so an ON→OFF re-capture reverts to the
        raw-only node) — so a snapshot that omits those RESETS them, and this
        arm pins them the same way. ⛔ `embeddingText` is load-bearing there:
        the RECORD lane's upsert MERGES its props tail, so an omitted key
        cannot clear a stale text; the unconditional clause is the only shape
        that removes it.
      PointRetracted  — `_retract` (`_apply_one`'s arm sets the same four:
        status, `VACUITY_BELIEF`, the #5048 recorded `updatedAt`, and the #4282
        `validTo` window end):
        `status='retracted'` + the `decay_clause` belief decay, which is why
        this arm exists at all rather than deferring to `_apply_one`.
      PointSuperseded — `_fold_point_superseded`: requires `new_id` (a
        PointSuperseded without it is a no-op on the graph), then
        `status='superseded'`, `outdated=true`, `validTo`/`expiredAt` from the
        payload, + the decay.
      PointInvalidated — `_fold_point_invalidated`: `outdated=true`,
        `validTo`/`expiredAt`, + the decay (no status write).

    A terminalizer is also gated on the id's last hard delete seq (as the writer
    is): one at or before that boundary belongs to a dead incarnation. The
    ordered pass is what actually makes the recreate case correct — a later
    PointAdded replaces the entry outright — so the gate is defence in depth
    that mirrors the writer's own boundary rather than the load-bearing half.

    The right long-term fix is the arms on `fold` itself and lives outside this
    lane's file family (#3692 covers the promotions).

    #3305 KNOWN GAP: these terminalizer arms are NOT driven by
    ``plan_point_restamp_folds``, the selection the replay engines obey, so this
    reference fold can disagree with a correctly replayed graph. Measured on a
    bare same-id ``PointAdded`` re-emit after an invalidate: the graph holds the
    decayed belief (both engines keep it — a bare re-emit MERGEs live), while
    this fold's ``_apply_one`` PointAdded arm REPLACES the entry and drops the
    decay, so ``check_consistency`` reports ``divergence="content"`` on
    ``confidence``/``posterior_alpha``/``posterior_beta`` for a healthy replay.
    That disagreement with the ``rebuild_all`` graph predates #3305; the #3305
    fix widened it to the apply() arm by making that arm agree with
    ``rebuild_all``. Driving these arms from the plan is the durable fix and is
    deliberately left to the consistency lane.
    """
    # `journal_hard_delete_seqs` normalises internally, and stays on the RAW
    # list (the anchor boundary is an envelope property).
    # #10203 P1: per point, the alias tokens each APPLIED content edit
    # RETRACTS from the node (`_retracted_identifier_aliases`). Collected on the
    # ordered pass — the same walk that knows which edit actually applied — into
    # the caller's dict when it asks for them (`retracted_out`), so
    # `_compare_views`/`_graph_fingerprint` can canonicalise that edge away on
    # BOTH sides.
    anchors = journal_hard_delete_seqs(events)
    # #7719: the anchor-gated MEMBERSHIP map, hoisted ONCE beside ``anchors`` —
    # never rebuilt inside the per-event loop (that is the O(N²) class this
    # file already fixed). ``anchors`` remains the ORDERED-boundary reader; the
    # gated map is the exemption predicate shared with the graph engines.
    hard_deleted = hard_deleted_pairs(events)
    # #3585 re-review: the same journal-wide existence map `fold` passes — an
    # order-dependent refusal (a belief/annotator write, a terminalizer) is
    # mirrored only when the target is NOT a forward reference. The ORDERED map
    # (first materialization seq), not a creation-id set, is what lets a
    # create→hard-delete→fold journal still refuse.
    _first_materialized = journal_first_materialization(events)
    # #7936 review: the ORDERED creation/hard-delete boundary, hoisted ONCE
    # beside the existence map. `_apply_one`'s non-Point belief exemption asks
    # whether the target EXISTS at the record — a first-materialization map plus
    # a last-delete-wins map cannot express a re-creation or a delete on either
    # side of the write, so the reference verdict would disagree with
    # `rebuild_all`.
    _epistemic_existence = journal_epistemic_existence(events)
    # #8317 review round 3: the re-creation boundary, so `_apply_one` preserves a
    # prop (`tags`) the payload states no WRITABLE value for on a bare re-emit,
    # and drops it on a real delete→recreate — the writer's own MERGE-vs-wipe
    # semantics.
    _recreate_seqs = journal_recreate_seqs(events)
    concept_cache = _FoldPacks()
    pinned_kinds: set[str] = set()
    by_id: dict = {}
    for seq, ev in enumerate(events):
        # Same normalisation the writer applies (`_apply_one`/`apply`): the
        # nested envelope shape is NOT a difference, so a terminalizer written
        # as `{"type": ..., "point": {...}}` must not be read as id-less and
        # dropped — that made a healthy graph report a `content` divergence and
        # advise a wipe+replay (#3722).
        ev = _norm(ev)
        t = ev.get("type")
        if t in ("PointPromoted", "OperatorPromoted"):
            p = ev.get("point")
            if isinstance(p, dict) and p.get("id"):
                from tortoise.skos_kind_resolver import kind_alias_spellings

                _kind_aliases = kind_alias_spellings()
                if any(_ka in p for _ka in _kind_aliases):
                    p = {k: v for k, v in p.items() if k not in _kind_aliases}
                if t == "OperatorPromoted":
                    p = _promotion_point_with_operator(p)
                if "semantics" in p:
                    _sem_v = p["semantics"]
                    if (
                        _sem_v is None
                        or isinstance(_sem_v, (list, tuple))
                        or not _store_holds_prop_value(_sem_v)
                    ):
                        p = {k: v for k, v in p.items() if k != "semantics"}
                entry = by_id.get(p["id"])
                if isinstance(entry, dict):
                    merged = dict(entry)
                    if (t == "PointPromoted"
                            and not promote_status_applies(
                                entry.get("status"))):
                        # #6239: live's promote emitters are gated on a
                        # ``draft``/status-less Point, so a ``PointPromoted``
                        # replayed over a terminal status (a supersede is
                        # status-TERMINAL) is a status NO-OP — fold the rest of
                        # the snapshot, withhold the status column. Without
                        # this the reference fold re-lived the Point while the
                        # rebuilt graph kept it terminal, and
                        # ``check_consistency`` red a faithful replay. Same
                        # predicate as the graph engines, so the two cannot
                        # drift (see ``promote_status_applies``).
                        merged.update({k: v for k, v in p.items()
                                       if k != "status"})
                    else:
                        merged.update(p)
                    # The writer's NON-coalesce SET clauses: an omitted key is
                    # RESET, not preserved (`n.content=$content` with
                    # `p.get("content", "")`; `n.is_operator=$isop` /
                    # `n.op_type=$opt` from the nested or flat snapshot).
                    merged["content"] = p.get("content", "")
                    if "operator" not in p:
                        merged.pop("operator", None)
                        merged["is_operator"] = p.get("is_operator") is True
                        merged["op_type"] = p.get("op_type")
                    by_id[p["id"]] = merged
                else:
                    by_id[p["id"]] = p
            elif t == "OperatorPromoted":
                # `apply()`'s fallback arm: no snapshot means a status-SET on an
                # existing node (a MATCH-SET that no-ops when it is absent).
                # The writer's replay reads the id as `id or event_id` (both
                # `apply()` and `rebuild_all`), so this fold MUST read it the
                # same way: reading only `id` makes a faithful graph -- one the
                # writer's own replay produced -- report as `content` divergent.
                oid = ev.get("id") or ev.get("event_id")
                entry = by_id.get(oid) if isinstance(oid, str) else None
                if isinstance(entry, dict):
                    entry["status"] = "live"
            continue
        if t in ("PointRetracted", "PointSuperseded", "PointInvalidated"):
            pid = ev.get("id")
            if not isinstance(pid, str):
                continue
            # The writer's delete/recreate boundary: a terminalizer at or
            # before the id's last hard delete must not touch the new
            # incarnation.
            if (anchors.get(pid, {}).get("Point") or -1) >= seq:
                continue
            if t == "PointSuperseded" and not ev.get("new_id"):
                # #3585: the NAMED exemption — the graph fold treats a
                # new_id-less supersede as a documented no-op, so the
                # reference fold mirrors it. Recorded, not fatal.
                record_non_folded(
                    SHAPE_POINT_SUPERSEDED_NO_NEW_ID,
                    event_id=ev.get("event_id"),
                    event_type=t, seq=seq,
                    detail="reference fold: supersede with no new_id is a no-op",
                )
                continue
            entry = by_id.get(pid)
            if not isinstance(entry, dict):
                # #3585 (R8): the reference fold could not resolve the
                # terminalizer to a point — the journal claims a state change
                # this fold cannot produce. Recording it is what makes the
                # #5011 content comparison non-vacuous.
                #
                # #3585 review: a supersede/invalidate whose target the journal
                # HARD-DELETED earlier is the GRAPH fold's named exemption too
                # (the deferred sweep runs after the delete, so a 0-row match is
                # legitimate). Refusing it here made `check_consistency` red on
                # exactly the journal `rebuild_all` accepts — the two classifiers
                # must agree, or the fail-closed set is not one set.
                _del_seq = anchors.get(pid, {}).get("Point")
                # #7719: the exemption predicate is the SHARED anchor-gated map,
                # with the EXISTING ordered boundary retained as an ADDITIONAL
                # exemption — the journal [PointAdded X(0), delete X(1),
                # PointSuperseded X→Y(2), PointAdded X(3)] is GREEN on both
                # engines today, and dropping the ordered test would refuse a
                # record the shared plan DROPS.
                _target_deleted = (
                    _hard_deleted_any(hard_deleted, "Point", pid)
                    or (isinstance(_del_seq, int) and _del_seq < seq))
                if (_target_deleted
                        and t in ("PointSuperseded", "PointInvalidated")):
                    record_non_folded(
                        classify_terminalizer_miss(
                            t, has_successor=bool(ev.get("new_id")),
                            target_deleted=True),
                        event_id=ev.get("event_id"), event_type=t, seq=seq,
                        id=pid,
                        candidates=(ev.get("new_id"), ev.get("corrected_by")),
                        detail=("reference fold: target hard-deleted earlier "
                                "(graph fold's named exemption)"),
                    )
                    continue
                # #3585 (P1-1): a terminalizer whose target the JOURNAL
                # materializes only LATER is a forward reference — the live
                # write no-op'd it and `rebuild_all`'s creation hoist skips
                # it, so refusing it here reds a journal the graph reproduces
                # exactly. The two named exemptions above are unaffected; the
                # ORDERED map keeps a create→hard-delete→terminalizer journal
                # (first <= seq) a genuine miss.
                if _journal_forward_reference(
                        _first_materialized, seq, "Point", pid):
                    continue
                record_non_folded(
                    classify_terminalizer_miss(
                        t, has_successor=bool(ev.get("new_id")),
                        target_deleted=_target_deleted),
                    event_id=ev.get("event_id"), event_type=t, seq=seq, id=pid,
                    candidates=(ev.get("new_id"), ev.get("corrected_by")),
                    detail="reference fold: terminalizer matched no point",
                )
                continue
            if t == "PointSuperseded" and entry.get("status") != "superseded":
                # #17493: canonical supersede saves the pre-decay belief triple
                # on the node for a later reconciliation revival; mirror that
                # in the reference fold. Only the FIRST supersede in an
                # incarnation decays/snapshots — repeated historical hops
                # re-stamp without re-decaying a later belief write.
                if entry.get("confidence") is not None:
                    entry["supersessionPriorConfidence"] = entry.get("confidence")
                if entry.get("posterior_alpha") is not None:
                    entry["supersessionPriorAlpha"] = entry.get("posterior_alpha")
                if entry.get("posterior_beta") is not None:
                    entry["supersessionPriorBeta"] = entry.get("posterior_beta")
            if t != "PointSuperseded" or entry.get("status") != "superseded":
                entry.update(_DECAY)
            if t == "PointRetracted":
                entry["status"] = "retracted"
                # #5048: `updatedAt` is RECORDED, and this is the reference
                # fold `check_consistency` compares the graph against — its own
                # docstring says ground truth is `_apply_one`, which now stamps
                # this field. Same predicate as both replay arms
                # (`_usable_instant`, NOT bare `_writable_id`, which accepts
                # the empty string), and only "when the journal states it": a
                # writer's wall-clock fallback states nothing, exactly as
                # `expired_at` below. (Without this the reference disagreed
                # with BOTH `fold()` and the rebuilt graph on the one field
                # this change makes recorded — invisible only while the field
                # is excluded from comparison.)
                if _usable_instant(ev.get("ts")):
                    entry["updatedAt"] = ev["ts"]
                # #4282 (PR #10053 review, P1): the WINDOW END a dated retraction
                # carries, mirrored from the same record through the SAME gate both
                # replay engines use (`projection/__init__.py`'s `_apply_one` arm and
                # `projection/entities.py`'s `_retract` both write `validTo` under
                # `_usable_instant`). Without this the key was GRAPH-ONLY: it is in
                # neither `_EXCLUSION_REASONS` nor `_ONE_SIDED_REASONS` nor
                # `_WRITER_DEFAULTS` nor `_GRAPH_DEFAULTED_PROPS`, and `_compare_views`
                # iterates the union of both sides, so every faithful graph produced
                # `divergence="content"` naming `validTo` — and the verdict's own
                # advice ("replay the journal") could never clear it, because replay
                # writes the key onto the GRAPH. That is the #5048/#3817 class, one
                # level down: not just "the field is excluded from comparison" but
                # "the reference cannot state a field the graph is required to have".
                # The gate is the BOUND's own (`_storable_bound`), not the INSTANT
                # predicate `updatedAt` uses above: ``validTo = ""`` / `"TBD"` is a
                # legal STORED END_UNKNOWN (#9202) that the producer writes, so the
                # falsy half of `_usable_instant` would make this reference disagree
                # with a faithful graph — the same divergence one spelling over
                # (#10053 review). A `None`/unstorable value writes nothing, exactly
                # as the two replay arms write no column for it, so the legacy
                # ts-less/no-end path stays symmetric-absent.
                if _storable_bound(ev.get("valid_to")):
                    entry["validTo"] = ev["valid_to"]
            elif t == "PointSuperseded":
                entry["status"] = "superseded"
            if t in ("PointSuperseded", "PointInvalidated"):
                entry["outdated"] = True
                entry["validTo"] = ev.get("valid_to")
                # #2350: `validToPrecision` rides the SAME node the live writers
                # stamp (`sdk.py` `invalidate_point`/`supersede_point` SET
                # `n.validToPrecision`, and the graph/replay folds restore it).
                # Mirroring `validTo` keeps this reference (the ground truth
                # `check_consistency` compares the graph against) able to state
                # it: without this the key was graph-ONLY, in neither
                # `_EXCLUSION_REASONS` nor `_ONE_SIDED_REASONS`, so a health
                # check reddened every precision-carrying terminalizer with a
                # divergence its own advice could not clear — the #5048/#3817
                # class. A `None` value is dropped by `_canonical_point_fields`
                # (the writer cannot persist a null property), so the legacy
                # no-precision path stays symmetric-absent.
                entry["validToPrecision"] = ev.get("valid_to_precision")
                # Only when the journal states it: the writer falls back to a
                # wall-clock `_now_iso()`, which the journal cannot state.
                if ev.get("expired_at"):
                    entry["expiredAt"] = ev["expired_at"]
            continue
        pre_edit = None
        if retracted_out is not None and seq in _recreate_seqs:
            # #10203 P1 (review round 2, measured): a RE-CREATED incarnation is a
            # FRESH record. The retractions of the incarnation that was hard
            # deleted say nothing about it, and carrying them over would strip a
            # token the live node really HOLDS — measured before this reset: the
            # journal `create(search_keys="err4032 release")` → content edit →
            # hard delete → `create(content="deploy failed",
            # search_keys="release")`, then an UNJOURNALLED
            # `SET n.search_keys='release err4032'`, read `ok=True`: a real
            # unjournalled write made invisible by a dead incarnation's set, the
            # one thing this checker exists to catch. The boundary is the fold's
            # OWN (`journal_recreate_seqs`, the same gate `_apply_one` reads), so
            # a bare same-id re-emit KEEPS the set — which is what a node that
            # retained the token across that re-emit needs.
            retracted_out.pop(ev.get("id"), None)
        if retracted_out is not None and t == "PointRevised":
            # #10203 P1: the view the write path will compare its recomputed
            # `search_keys` against — the PRE-edit content and keys. Read BEFORE
            # `_apply_one` mutates the entry (the #4208 arm below runs after and
            # therefore cannot see it), and only when the record owns no
            # `search_keys`: a caller-supplied list REPLACES rather than merges
            # (`revise_identifier_aliases(caller_search_keys=...)`), so nothing
            # is retracted from it.
            _rev = _norm(ev)
            _rid0 = _rev.get("id")
            _entry0 = by_id.get(_rid0) if _writable_id(_rid0) else None
            if (isinstance(_entry0, dict)
                    and _rev.get("new_content") is not None
                    and _annotator_value_ok(_rev.get("new_content"))
                    and "search_keys" not in _rev):
                pre_edit = (_rid0, _entry0.get("content"),
                            _entry0.get("search_keys"))
        _apply_one(by_id, ev,
                   journal_first_materialized=_first_materialized,
                   journal_seq=seq,
                   journal_existence=_epistemic_existence,
                   journal_recreate=seq in _recreate_seqs, pinned_kinds=pinned_kinds,
                   resolve_added_kind=True, derived_kcid_ids=derived_kcid_ids, concept_cache=concept_cache)
        # #4208: a content EDIT re-derives the vector. The live `update_point`
        # and the replay's `_revise_point` both re-encode from the new content,
        # so the journal states no vector for the edited point — yet the entry
        # `_apply_one` just mutated still carries the CREATION vector, which the
        # graph no longer holds. Dropping it keeps this reference honest: the
        # comparison's own embedding arm already declares a graph-only vector
        # faithful for the recompute path (see the `jvec_present and not
        # gvec_present` note), while leaving the stale creation vector in made a
        # healthy content edit read as a `content` divergence on EVERY update.
        # Mirrors the static `content_hash` exclusion ("pure f(content) —
        # RECOMPUTE"): the gate is `_apply_one`'s OWN content gate (normalize,
        # then `new_content is not None and _annotator_value_ok`), read from the
        # same projection function rather than re-spelled, so a content value
        # the fold refused cannot drop a vector here.
        #
        # #5238 review P2: the drop is correct ONLY when the vector was
        # DERIVED — i.e. the record owns no `embedding`. When a caller supplies
        # BOTH `content` and `embedding` (a supported #5046 shape), the vector
        # is caller-owned, NOT recomputed: the graph holds the caller's vector
        # while `replay(journal)` re-encodes (the declared #5046 exemption), so
        # live != rebuild. Popping here would delete the fold's only vector,
        # the comparison would declare the caller-owned graph-only vector
        # faithful for a recompute path it is not on, and the durability gate
        # would go blind to a real divergence. Leaving the fold's existing
        # (creation) vector in place is the honest signal the fold CAN give:
        # it does not equal the caller-owned graph vector, so the divergence is
        # reported. (Writing the record's claimed vector onto the fold instead
        # would make both sides equal — but `replay` does NOT honour that
        # vector, so the fold would lie about replay and hide the divergence
        # for ever.) `"embedding" not in` is deliberate: an explicit
        # `embedding: null` clear is a caller write too, and the same blindness
        # applies.
        if t == "PointRevised":
            _nev = _norm(ev)
            _nc = _nev.get("new_content")
            if (_nc is not None and _annotator_value_ok(_nc)
                    and "embedding" not in _nev):
                # #5238 review P3: `_apply_one` guards every id lookup with
                # `_writable_id` (#331 review r4); a JSON-legal non-string id
                # (list/dict) must degrade to "no entry", not raise
                # `TypeError: unhashable type` out of the durability fold.
                _rid = _nev.get("id")
                _entry = by_id.get(_rid) if _writable_id(_rid) else None
                if isinstance(_entry, dict):
                    _entry.pop("embedding", None)
            # #10203 P1: did the SAME edit APPLY? (`_apply_one` drops a
            # `new_content` the store cannot take, and drops a revision for an
            # id it cannot resolve or has not materialised yet.) Only an applied
            # edit retracted anything on the node, so only then does this point
            # own a stale-alias set. The test is the entry's own post-apply
            # content, not a re-spelling of `_apply_one`'s gates.
            if pre_edit is not None and retracted_out is not None:
                _pid0, _prev_content, _prev_keys = pre_edit
                _after = by_id.get(_pid0)
                if (isinstance(_after, dict)
                        and _after.get("content") == _nc):
                    stale = _retracted_identifier_aliases(
                        _prev_content, _prev_keys)
                    if stale:
                        retracted_out.setdefault(_pid0, set()).update(stale)
    for _pid, _entry in by_id.items():
        if not isinstance(_entry, dict) or "kindConceptId" in _entry:
            continue
        _kcid = _fold_point_kind(_entry.get("pointKind"), concept_cache)
        if _kcid:
            _entry["kindConceptId"] = _kcid
            if derived_kcid_ids is not None:
                derived_kcid_ids.add(_pid)
    return by_id


# ── #3585: entity parity — the invariant's non-Point leg ─────────────────
#
# `_fold_journal` above is POINT-only (it returns a `{id: point}` index), so
# before #3585 the `rebuild == live` invariant was structurally blind to a
# non-Point burial: shapes A and B of #3573 flip an OBJECT's `status`, and the
# point-only check cannot see the Object at all. This leg closes that hole for
# the fields a burial actually moves — entity PRESENCE and `status`.
#
# Deliberate bounds:
#   * `Source` is excluded — its graph identity is ``url`` while the journal's
#     delete/mutation records carry ``id`` (#4649's url-keyed no-op class), so
#     a presence comparison there would be a false positive by construction.
#   * Only `status` is compared, not `name` — `#3574`'s ``name[:200]``
#     truncation is a known journal/graph asymmetry.
#   * Object/Subject PRESENCE is compared by ID, and by id ONLY: since #3590
#     `_upsert_object`/`_upsert_subject` MERGE on the record's own `id`, so two
#     journal registrations of one name under different ids are TWO nodes and a
#     journal id has exactly one carrier. The name fallback that used to sit
#     here — justified by the `name`-keyed MERGE those writers no longer issue —
#     is RETIRED; `_compare_entities` records the false-GREEN it produced, and
#     an id absent from the graph is ABSENT, with no name standing in for it.
#   * A name-only `ObjectSuperseded` (no id, >1 carrier) leaves the object's
#     status AMBIGUOUS: the fold's own resolution is heuristic, so those
#     objects' STATUS leg is excluded from the comparison — PRESENCE is still
#     compared — and the exclusion is REPORTED to the caller
#     (`entity_parity_ambiguous*`), never silently absorbed. A name-only
#     supersede with NO carrier at all is NOT ambiguity: it records a refused
#     `object-superseded-miss`, matching the graph fold.
#   * The COMPARISON runs in ONE direction, journal→graph (`entity_parity_bounds`
#     states it): a node the GRAPH holds with no journal record is not a CONTENT
#     divergence here. That is not a licence to hold such a node, it is a
#     division of labour: a graph-only node is the baseline's question
#     (`unrecorded-mutation`, #7936), not the field comparison's — the baseline
#     is RECORDED on the first healthy run, so a pre-existing
#     graph-only node from a legacy/unscoped writer is baselined once instead
#     of red-ing every run, while a CHANGE to the entity set with a still
#     journal is reported. Widening the COMPARISON instead would report every
#     such node on every run, with no way to tell a legacy graph from a fresh
#     burial. On a journal-backed projection (#7951 §17.1) the FOLD and the
#     public raw-query lane are REFUSED outright, so the sanctioned writers of
#     a journal-backed graph journal first — a graph-only node there is the
#     #4240 bypass class the baseline exists to surface. ⛔ But that refusal is
#     NOT complete, and this bound must not be read as if it were: a mutating
#     statement issued straight at the guarded handle (`proj.g.query(...)` —
#     also the live lane of every SDK writer) is not refused, because
#     converting that 300+-site surface IS §17.1's atomic write, still open on
#     #7951 (`tortoise/projection/__init__.py` states the same scope, so the
#     two cannot disagree). Journalling first is therefore a CONVENTION for
#     that lane, and that is why the baseline REPORTS a graph-only entity
#     belief/`status` write instead of the guard preventing it.
#   * ACCEPT/REFUSE parity is JOURNAL-WIDE; CONTENT parity is not, for one
#     DEFERRED fold. `rebuild_all` folds an `ObjectSuperseded` in a trailing
#     sweep, so a supersede the sweep resolves differently from a chronological
#     inline fold — a FORWARD reference (its `ObjectRegistered` later in the
#     journal), or a delete-then-recreate (the sweep folds the LAST
#     incarnation) — is folded there. The apply-based engines (`rebuild`,
#     `recover_from_log`, `backup.restore`) fold it inline, chronologically,
#     and leave the final node `live`. All the engines therefore AGREE on
#     accept/refuse, but `check_consistency` run against an apply-replayed
#     graph reports `divergence="content"` for that one field where the same
#     journal checked against a `rebuild_all` graph is `ok/None`. This is the
#     SAME class as the deliberately-deferred
#     `DirectEdgeRepoint` fold in the one-record `apply()` engine (A10 #1048):
#     a STATED bound, not a hidden caveat. (`DirectEdgeCreated` is no longer in
#     that class for `rebuild_all` — #8499 landed its pass-2b fold — but the
#     `apply()` engine still does not fold either type, so the parity bound
#     below holds for that engine on both.) Closing it means re-implementing
#     the sweep's
#     after-creations pass + #4743 state re-fold inside the apply engines —
#     the larger change this lane declines in favour of one canonical sweep.
#     The invariant this leg enforces is accept/refuse; the content bound is
#     named here, in the `apply()` branch's STATED PARITY BOUND comment, and in
#     the PR body.
#   * NO event-driven status fold is modelled (#8652). This reference fold
#     carries the creation default (`live`), the `status`-writing state ops
#     and `ObjectSuperseded` — not the built-in connector fold
#     (`github.issue.closed` → `completed`) nor the #2729 pack-declared
#     per-kind fold (`venture:disbursement` → `released`). `check_consistency`
#     therefore reports `divergence="content"` for an Object whose `status` an
#     `EventRecorded` folded, on a faithful journal — the #3311 class. The
#     shape PRE-EXISTS #2729 (the built-in fold already hit it); #2729 widens
#     the kinds it can hit. Closing it means teaching this fold the fold
#     vocabulary AND the ownership rule (a lifecycle-declaring kind suppresses
#     the built-in connector fold), which is its own change (#8652).
#: The non-Point labels the ENTITY leg models, with the graph MATCH key each is
#: addressed by (``_ENTITY_ID_PROP`` — since #15734 every entity label including
#: Event keys on ``id``, with ``eventId`` mirrored as a legacy read alias). Kept
#: as a declaration even though :func:`_graph_view` indexes the WHOLE
#: ``(label, id)`` set, so the entity half has a named home and a reader can see
#: the two sets are different questions.
_ENTITY_PARITY: tuple[tuple[str, str], ...] = tuple(
    (label, _ENTITY_ID_PROP[label])
    # #8859 follow-up review round 2 (P2, same fail-open-drift class): DERIVED from
    # the one home, never re-listed. The literal this replaced
    # (`("Object", "Subject", "Event")`) was a hand-copied second home two lines
    # above `_ENTITY_CREATION`, whose own comment says "the hand-copied second list
    # is what this file's doctrine forbids" — and unlike the three surfaces a
    # widening IS pin-forced into, no test referenced this table at all. Measured
    # on a simulated fourth creation row: the comparison DROPPED the graph node
    # (`_entities_from_view` builds its `id_prop` map from this table) and reported
    # `divergence="content"`, `ok=False` on a FAITHFUL graph, with an `action`
    # telling the operator to replay/repair a graph whose only defect was the
    # checker's label table. Latent, not live — the sets are equal today.
    for label in sorted(_REFERENCE_FOLD_ENTITY_LABELS)
)
# (label, default status) per creation record. The ID PROP is NOT re-listed:
# `_creation_entity_id` reads the writer's own `_CANONICAL_ENTITY_ID_PROPS`,
# so a change there cannot silently desync this leg (the hand-copied second
# list is what this file's doctrine forbids).
#
# ⛔ The default stays `'live'` (#9974 R1) — and it is the COMPARISON, not the
# writer, that reconciles it with the graph. A status-less birth now stores NO
# `status` (the fold seeds `status=$st`; the door no longer fabricates one), and
# `live._terminal_excluded` reads an ABSENT status as LIVE — so "the record says
# the birth default, the graph holds nothing" is AGREEMENT, not divergence.
# Defaulting this row to `None` instead (the first draft of #9974 R1) made `jv
# is None` mean "no expectation", which switched the status leg OFF for every
# status-less birth — an out-of-band `SET o.status='retracted'` then read
# `ok=True, divergence=None`: a FALSE PASS in a durability verifier, and
# `tests/test_rebuild_parity_fail_loud_3585.py`'s burial leg reds on it.
_ENTITY_CREATION: dict[str, tuple[str, str | None]] = {
    "ObjectRegistered": ("Object", "live"),
    "SubjectAdded": ("Subject", "live"),
    # D10 (#5127) retired the `:Document` NODE label: `_upsert_document` MERGEs a
    # document as a `:Source` keyed `url`, and `doc_status` was retired with it.
    # `DocumentCreated` is deliberately absent here for the same reason `Source`
    # is absent from the entity leg — a url-keyed node compared against
    # an id-keyed journal record is a false positive by construction (#4649).
    "EventRecorded": ("Event", None),
}
#: The non-Point labels the entity reference fold models. ONE home: the
#: projection's `_REFERENCE_FOLD_ENTITY_LABELS` is the same set the GRAPH fold
#: reads to decide whether a state-op miss is recordable at all (the two
#: classifiers must agree, #3585). The suite pins it equal to the labels of
#: `_ENTITY_CREATION` above, so adding a row here cannot leave the two folds
#: disagreeing silently.
_ENTITY_CREATION_LABELS: frozenset[str] = _REFERENCE_FOLD_ENTITY_LABELS
#: Labels that CARRY a `name` as a mutable natural key (R2), and so are the
#: labels whose registrations the carrier index tracks by name. ⚠️ `name` is
#: **not** their MERGE key: since #3590 `_upsert_object` / `_upsert_subject`
#: MERGE on the record's own `id`, so a second registration of ONE name under a
#: fresh id creates a SECOND node and NOTHING collapses. What the name still
#: decides is whether a node is written AT ALL (the writers early-return on a
#: name that fails `_writable_id`), which is why the carrier index is keyed on
#: it and why `no_node_ids` is a name-keyed question. An id-keyed label with no
#: such property (`Event`) is absent. This is the DECLARATION for the
#: name-resolution leg, the state-op guard below, and the emitted
#: `name_keyed`/`identity` bounds — `journal_object_surviving_keys` is
#: deliberately Object-only (it models `_upsert_object` alone) and
#: `_graph_entities` indexes EVERY label, so neither can share this constant
#: without changing what it means.
_NAME_MERGE_LABELS: frozenset[str] = frozenset({"Object", "Subject"})

#: The labels whose ``status`` the COMPARISON decides. ``Event`` joined them in
#: #15147: the reversal gave an ``:Event`` the same four-word lifecycle every
#: knowledge kind carries, so a status write on one is a projection-owned value
#: the durability gate must compare like any other. The reference fold already
#: models the field — ``EventRecorded`` reads ``status`` and the state-op arm
#: applies ``EntityMutated {state: {status: …}}`` — so widening the comparison
#: cannot manufacture a false red: both sides derive it from the same records.
#: (``eventStatus`` remains the INGEST marker, ``pending`` / ``indexed``, and is
#: never compared here.) ONE home (#8859 follow-up review round 2, P3): the
#: status comparison in `_compare_entities` reads this, and
#: `entity_parity_bounds["status_compared"]` emits it — the two used to be
#: re-typed at both sites, so a widened status leg would have left the emitted
#: bound telling a reader the check does not decide what it does decide.
_STATUS_COMPARED_LABELS: frozenset[str] = frozenset({"Object", "Subject", "Event"})

#: #7936 — the belief properties the entity leg COMPARES, read from the
#: writer's own declarations (``_fold_confidence_changed`` writes exactly this
#: set), so a key added to the writer cannot silently stay outside the check.
#: Before this the entity leg compared entity PRESENCE and Object/Subject
#: ``status`` only, so a wrong, stale or lost belief on a ``:Subject`` /
#: ``:Object`` / ``:Event`` was invisible to the whole durability gate: the
#: Point-only ``_compare_views`` never sees the id, and (being graph-only) the
#: Point-only fingerprint could not move either. Measured: corrupting an
#: ``:Event``'s ``confidence`` left ``ok=True, divergence=None``.
#:
#: STATED BOUND: the COMPARISON leg still runs journal→graph only, so a
#: graph-only belief write on a non-Point node with NO ``ConfidenceChanged``
#: anywhere in the journal (an unjournalled producer — the #4240 class) is not
#: this leg's to decide. The ``db_hash`` BASELINE covers it instead (#7936):
#: ``_graph_fingerprint`` now folds the whole ``(label, id)`` graph view, so
#: such a write moves the digest and is reported as ``unrecorded-mutation``
#: when the journal did not move. That widening is why
#: ``_PROJECTION_STATE_FORMAT`` is 3 — every existing baseline's
#: ``content_hash`` moves with it, and the previous format is a KNOWN
#: PREDECESSOR that is MIGRATED (re-baselined) on the next healthy recording
#: run instead of reporting for ever (#8268/#8644).
_ENTITY_BELIEF_FIELDS: tuple[str, ...] = tuple(BELIEF_PROPS) + tuple(
    BELIEF_BOOL_PROPS)


def _creation_entity_id(t: str, ev: dict) -> object:
    """The id a creation record registers, resolved as the GRAPH fold does.

    Delegates to the projection's ``_creation_entity_id_from_record`` — the
    SAME reader ``journal_first_materialization`` uses — so the reference
    fold's key and the existence map's key cannot drift (a shared key is what
    makes the non-Point forward-reference gate agree with the graph fold).
    """
    return _creation_entity_id_from_record(t, ev)


def _fold_journal_entities(events: list[dict]) -> tuple[dict, set, set]:
    """Reference fold for non-Point entities (#3585).

    Returns ``(entities, deleted, ambiguous)``:
      entities  — ``{(label, id): {"status": ...}}``
      deleted   — ``{(label, id)}`` the journal hard-deletes
      ambiguous — Object names a name-only supersede could not resolve
    """
    entities: dict = {}
    deleted: set = set()
    ambiguous: set = set()
    # #3585 re-review (cycle 2, FIX B): `rebuild_all` DEFERS the
    # `ObjectSuperseded` fold to a sweep AFTER every Object-creation event AND
    # every delete, so a supersede that PRECEDES its own `ObjectRegistered` is
    # legitimately foldable there. This reference fold therefore resolves EVERY
    # supersede in ONE trailing sweep against the journal's END index.
    #
    # #3585 (P1-1): the whole-journal EXISTENCE map — the non-Point leg of
    # `journal_first_materialization`. A state op whose entity the journal
    # materializes only LATER is a forward reference: the live write no-op'd
    # it and the graph fold skips it too, so it is neither folded nor recorded.
    _first_materialized = journal_first_materialization(events)
    #
    # #5285 cycle-4 (FIX 1): there is exactly ONE resolution path. An earlier
    # cut applied non-held supersedes INLINE at their own seq and re-evaluated
    # only the held ones; an inline resolve is never re-examined, so a later
    # delete+recreate left the reference fold at `superseded` while
    # `rebuild_all`'s sweep folds the LAST incarnation (a false `content`
    # divergence on a correct journal). Deferring EVERY supersede subsumes the
    # forward-reference case and removes the second path that kept drifting.
    # ⛔ #3590: only the ID half is read. The NAMES half fed the retired
    # name-keyed supersede resolution (and the `_stub_hit` arm); the fold is
    # now `MATCH (o:Object {id:$id})` on every surface, so a surviving NAME is
    # not evidence that any engine could fold the record. Named `_` rather than
    # dropped so the sibling oracle's pair stays unpacked in ONE place.
    surviving_ids, _surviving_names = journal_object_surviving_keys(events)
    # #3590 D2: the journal's OWN addressability oracle — the sibling of the
    # surviving-keys pair, and the third surface `classify_terminalizer_miss`
    # must agree with (`rebuild_all` and `apply()` are the other two).
    object_established = journal_object_established(events)
    # #7719: the anchor-gated MEMBERSHIP map — the named
    # `supersede-target-deleted` exemption `rebuild_all`'s sweep carries. The
    # ungated `journal_object_hard_deleted_ids` used here before exempted an
    # anchor-suppressed delete too (a reachable divergence from the graph
    # fold); the gated map is the shared predicate.
    hard_deleted = hard_deleted_pairs(events)
    # EVERY `ObjectSuperseded`, in journal order, resolved by the ONE trailing
    # sweep below — never applied inline.
    supersede_events: list[tuple[int, dict]] = []
    # The seq of the last `status`-writing state op per entity, so the
    # trailing sweep honours `rebuild_all`'s #4743 ordering.
    last_status_seq: dict = {}
    # #5285 (DEFECT 1): the ids CURRENTLY carrying each name, built as the walk
    # proceeds. ⚠️ Since #3590 this is NOT a MERGE-collapse model — an id-keyed
    # MERGE keeps every carrier — it is the SEQ-AWARE table the state-op guard
    # consults, together with `no_node_ids` (a name failing `_writable_id`
    # writes no node at all). A state op folds iff its id is a live carrier AT
    # ITS OWN SEQ: the journal-END `surviving_ids` key set is the wrong question
    # for an INLINE state op (an id that was the carrier early and was renamed
    # or deleted away later genuinely folded at that earlier point). Keyed by
    # ``(label, name)`` because Object and Subject MERGE in SEPARATE spaces, so
    # a shared name must not alias one label's carrier onto the other. The value
    # is a SET, not a single id: a RENAME `SET`s the name property in place, so
    # two ids can legitimately share a name (a rename onto an existing name
    # does NOT MERGE), and BOTH then MATCH by id. Collapsing them to one id
    # produced a FALSE REFUSAL of a live id in exactly that shape — a
    # disagreement with the graph fold in the fail-CLOSED direction, the one
    # error this guard must never make.
    carriers_by_name: dict[tuple[str, str], set] = {}
    # ⛔ #3590: the `mention_stub_carriers` / `mention_stub_ids` tables that
    # used to live here are GONE, together with the `_stub_hit` arm that read
    # them. They modelled the retired fold's Object mention STUB (a node
    # `_event_plain_merge` MERGEed by the mention's name, `ON CREATE` id = that
    # name) so the trailing supersede sweep could keep a journal the graph
    # folded out of the refusal report. `_event_plain_merge` no longer mints an
    # Object stub (D9: the fold never mints — a fold-time mint is not
    # replay-deterministic) and `_fold_object_superseded` is id-keyed, so
    # nothing populated either table and nothing could reach the arm. A
    # never-populated table is worse than an absent one: it reads as live
    # protection for the #10157/#5285 shapes while protecting nothing.
    # #5285 cycle-6: the NAME each id was registered under — since #3590 the
    # writers MERGE on `id`, but they still early-return on a `name` that fails
    # `_writable_id` (no node is created), and `title` is NEVER that name. So
    # this table answers "which name gates this id's node, and is it a name the
    # graph actually carries", never "what is this id's MERGE key". The display
    # name below legitimately falls back to `title` for PARITY, but the carrier
    # index must not: keying it on the display name let a title-only
    # registration EVICT the live carrier of the real node, and the state-op
    # guard then falsely refused `state-op-miss` a journal all three replay
    # engines fold (review round 6, P1). An id with no name recorded here has no
    # graph node this fold can model, so the guard stays fail-OPEN for it.
    merge_key_by_id: dict[tuple[str, str], str] = {}
    # #5285 cycle-7: ids whose journal CREATION produced NO graph node at all,
    # because `_writable_id` skips an empty / non-writable MERGE key. The graph's
    # state-op fold is `MATCH (n:$label {id:$rid})`, so for these ids it is a
    # 0-row miss and every replay engine refuses `state-op-miss`. "No merge key"
    # is therefore DECIDABLE here (`rec` exists, so the journal DID create the
    # id) and must not be treated as unmodelled: review round 7 found 12 journals
    # the three replay engines refuse while this fold accepted them, in the
    # fail-OPEN direction, on the previous head.
    no_node_ids: set[tuple[str, str]] = set()
    # #5285 (DEFECT 2): ``name -> [keys]``, populated ONCE after the walk and
    # read by `_object_target`'s trailing sweep. Declared here so the closure
    # below resolves it at call time.
    object_keys_by_name: dict[str, list] = {}

    def _object_target(oid, oname):
        """``(target_key, ambiguous_here)`` against the CURRENT index.

        ``ambiguous_here`` is LOCAL to THIS event: the >1-carrier carve-out
        must not leak through the never-cleared ``ambiguous`` reporting set,
        or every LATER zero-carrier supersede of a once-ambiguous name is
        silently exempted — passing a journal `rebuild_all` refuses.

        ⛔ #3590: this resolves by ID ONLY, mirroring the query the graph fold
        actually issues — ``MATCH (o:Object {id:$id})`` and nothing else. The
        name branch of ``_fold_object_superseded`` is RETIRED, so a name-keyed
        resolution here *invented* a target no engine folds and the two halves
        of one classification disagreed on the same journal. Measured on
        ``[ObjectRegistered(obj-5285-a, TERM), ObjectSuperseded(name=TERM)]``:
        the graph engines refuse (``object-superseded-miss``) while this fold
        resolved the name, wrote ``status='superseded'`` into the ENTITY model,
        and reported a bogus ``content`` divergence against the correct graph.
        R8's contract is one journal -> one disposition on every surface.

        #5285 cycle-4 (FIX 2) still applies to the ID limb: two ids sharing a
        name collapse into ONE node carrying the LAST id, so
        ``MATCH (o:Object {id:$oid})`` folds 0 rows for the collapsed-away id
        and every replay engine REFUSES. A bare ``entities`` membership test
        recorded NO miss (the collapsed-away id is still in the reference
        index), so ``check_consistency`` passed a journal the graph refuses —
        the fail-open this lane exists to remove. An id is a live carrier only
        when it SURVIVES to the journal's end (the same key set the apply
        engines' refusal gate reads).

        The name is read in the NO-ID arm ONLY to report the >1-carrier
        ambiguity, never to resolve a target: an id-less record is
        unaddressable on every engine (the D2 exemption or the
        ``object-superseded-miss`` refusal, decided by
        ``_supersede_name_unregistered``), so resolving it here would be the
        same false fold in the other direction.
        """
        if isinstance(oid, str) and oid:
            if ("Object", oid) in entities and oid in surviving_ids:
                return ("Object", oid), False
            # A stale / absent / collapsed-away id is a MISS, never a name
            # re-resolution: the graph fold does not consult the name either.
            return None, False
        # #5285 (DEFECT 2): read the ONCE-built `name -> [keys]` index instead
        # of rescanning ALL of `entities` on EVERY call. The scan was
        # O(len(entities)) PER SUPERSEDE, so a journal of N name-only supersedes
        # cost O(N^2) (measured: 4000 supersedes = 17.5s, 8000 = 61.7s) — a
        # denial of service on this very health gate. The index preserves the
        # scan's EXACT semantics: same membership, same `entities` insertion
        # order, and it is built only after the walk, so nothing mutates
        # underneath it.
        carriers = (object_keys_by_name.get(oname, [])
                    if isinstance(oname, str) and oname else [])
        if len(carriers) > 1:
            # #5285 cycle-3: `status != "superseded"` gates the >1-carrier
            # AMBIGUITY decision only (exactly one still-live carrier is the
            # only one a fold could claim), never target EXISTENCE.
            live = [k for k in carriers
                    if entities[k].get("status") != "superseded"]
            return None, len(live) != 1
        return None, False

    def _object_hard_deleted(oid) -> bool:
        # #7719: the SHARED gated predicate, so this Object leg and
        # `rebuild_all`'s Object arm reach one verdict.
        return _hard_deleted_any(hard_deleted, "Object", oid)

    def _record_supersede_miss(seq: int, ev: dict) -> None:
        candidate = ev.get("name") if isinstance(ev.get("name"), str) \
            and ev.get("name") else ev.get("id")
        # #3590 D2 as amended on #10204: exempt ONLY a record the journal cannot
        # ADDRESS, so this fold agrees with `rebuild_all`'s sweep. The bound is
        # about ADDRESSES, not about a name: the record must carry AT LEAST ONE
        # address (a name, an id, or both — they are two spellings of one
        # assertion, #10183) and the journal must have established NONE of the
        # addresses it carries. An established name (a registration, a rename's
        # state op, a mention stub) or an established id (a registration, a
        # stub's deterministic id, a state op's target id) keeps
        # `object-superseded-miss` and refuses; a record carrying NO address at
        # all gets its own refusing `object-superseded-no-address` shape.
        # #10107 review P2: the SAME predicate the two graph engines use, so
        # the two halves of one classification cannot read different spellings
        # (this fold iterates the RAW journal; they normalise).
        _sup_shape = classify_terminalizer_miss(
            "ObjectSuperseded", target_deleted=False,
            object_address=supersede_object_address(
                ev, object_established))
        record_non_folded(
            _sup_shape,
            event_id=ev.get("event_id"), event_type="ObjectSuperseded",
            seq=seq,
            id=ev.get("id") if isinstance(ev.get("id"), str) else None,
            candidates=(candidate,),
            # #10183/#10204: the receipt names the outcome the caller can act on.
            detail=_object_supersede_miss_detail(
                _sup_shape, prefix="reference fold: "),
        )

    for seq, ev in enumerate(events):
        t = ev.get("type")
        if t in _ENTITY_CREATION:
            label, default_status = _ENTITY_CREATION[t]
            eid = _creation_entity_id(t, ev)
            if not isinstance(eid, str) or not eid:
                continue
            # The nested EventRecorded shape carries its fields one level down;
            # unwrap it the same way so status/name are read where the writer
            # put them.
            payload = ev
            if t == "EventRecorded" and isinstance(ev.get("event"), dict):
                payload = ev["event"]
            rec = entities.setdefault((label, eid), {})
            # A later creation RE-CREATES the incarnation: the id is live
            # again, so an earlier journaled delete no longer owns it.
            deleted.discard((label, eid))
            # ⛔ `status` FIRST, and for an `:Event` it is the ONLY source: the
            # `eventStatus` fallback below is the INGEST marker (`pending` /
            # `indexed`, written by the session/meeting indexers), NOT a lifecycle
            # word, and since #15147 `Event` is a `_STATUS_COMPARED_LABELS` member
            # — so reading the marker here compared the graph's (absent) lifecycle
            # word against `pending` and red every healthy Event with
            # `expected 'pending', found None`. Measured on this tree before the
            # fix: one Event created through `create_entity` produced exactly that
            # divergence. The two fields are distinct by design (ONTOLOGY §4.5) and
            # nothing else on this leg spells a status anywhere but `status`.
            status = payload.get("status")
            if status is None and label != "Event":
                status = payload.get("eventStatus")
            if status is None:
                status = default_status
            if isinstance(status, str) and status and "status" not in rec:
                rec["status"] = status
            # #5285 cycle-6 (P1): `name` is the WRITE GATE — `title` is a
            # DISPLAY fallback the writers never gate on, and an unwritable name
            # creates no node at all (both `_upsert_*` early-return; the MERGE
            # key itself is the `id` since #3590). The carrier index must use
            # this gate key, never the display name.
            # #5285 cycle-8 (P2): the predicate is the GRAPH's own writability
            # check, not "a non-empty str". `_writable_id` is what
            # `_upsert_object` / `_upsert_subject` use, and it rejects a
            # non-empty but NON-writable MERGE key (NUL / lone surrogate — the
            # #7369 class). For such a name the graph writes NO node, so a state
            # op on that id is a 0-row miss and must be refused; the previous
            # `isinstance(str) and truthy` test agreed with the graph only for
            # the EMPTY key, so that fold-leg accepted a `state-op-miss` the
            # three replay engines refuse.
            _merge_key = payload.get("name")
            _merge_key = (_merge_key if _writable_id(_merge_key) else None)
            if label in _NAME_MERGE_LABELS:
                if _merge_key is not None:
                    # Since #3590 the graph MERGEs Object/Subject on the record's
                    # own `id`, so a registration neither re-ids NOR evicts any
                    # other carrier of the key — the LAST registration does not
                    # own the node (see `_NAME_MERGE_LABELS`, and the
                    # `_live.add` arm below). What this arm still tracks is
                    # which key THIS id carries: a re-creation of the same id
                    # under a new key drops the id from its OLD key's set first,
                    # so the index never holds one id under two names.
                    _old = merge_key_by_id.pop((label, eid), None)
                    if _old is not None:
                        _prev = carriers_by_name.get((label, _old))
                        if _prev is not None:
                            _prev.discard(eid)
                    merge_key_by_id[(label, eid)] = _merge_key
                    no_node_ids.discard((label, eid))
                    _live = carriers_by_name.setdefault(
                        (label, _merge_key), set())
                    # #3590: NO COLLAPSE, on any carrier count. `_upsert_object`
                    # / `_upsert_subject` MERGE on the record's OWN `id`
                    # unconditionally, so a second registration of ONE name
                    # under a fresh id creates a SECOND node and BOTH ids stay
                    # live carriers of that name (D2: `name` is a mutable
                    # natural key, not an identity) — whatever the count was
                    # when this record arrived.
                    #
                    # This arm used to `clear()` the set first, for EVERY
                    # count. That modelled the pre-#3590 graph, where the node
                    # was MERGEed by `name` and re-id'd onto the LAST id, so
                    # the earlier id really did stop existing. Under an
                    # id-keyed MERGE the eviction is a modelling error in the
                    # fail-CLOSED direction: the state-op guard below then
                    # sees `eid` missing from the set of a name the graph folded
                    # two live nodes under and records a NON-EXEMPT
                    # `state-op-miss` — refusing a legal journal on all three
                    # replay engines (`#9876` review P1,
                    # `check-fail-closed-false-refusal`). Adding without
                    # clearing is also the only choice that cannot refuse a node
                    # the graph still holds.
                    _live.add(eid)
                elif (label, eid) not in merge_key_by_id:
                    # #5285 cycle-7: the graph writes NOTHING for this creation —
                    # no node exists for the id, so a state op on it is refused
                    # `state-op-miss` exactly as the graph's 0-row MATCH is.
                    no_node_ids.add((label, eid))
                # else: an UNUSABLE name on an id that ALREADY has a merge key is
                # a graph NO-OP — `MERGE` on the unchanged key keeps the node and
                # its id. The existing key and carriers are therefore PRESERVED;
                # popping them hid the later collapse from the guard (review
                # round 7, P1).
            if t == "EventRecorded":
                # #3590: `_event_plain_merge` no longer MINTS Object/Subject
                # name stubs for a mention (the projection never mints — a
                # fold-time mint is not replay-deterministic), so this record
                # contributes no carrier of its own. The former #8864 seeding
                # here modelled a stub the fold no longer creates; keeping it
                # would invent carriers that do not exist.
                pass
            name = payload.get("name") or payload.get("title")
            if isinstance(name, str) and name:
                rec["name"] = name
        elif t == "EntityMutated":
            label, eid, op = ev.get("label"), ev.get("id"), ev.get("op")
            if not isinstance(eid, str):
                continue
            if op == "delete":
                if (isinstance(label, str)
                        and label in _CANONICAL_ENTITY_LABELS):
                    deleted.add((label, eid))
                    entities.pop((label, eid), None)
                else:
                    # Legacy id-wide delete: `_delete_entity_by_id` scopes ONLY
                    # a CANONICAL label and falls back to the id-wide delete
                    # for a missing/unknown/non-canonical one — so a bare
                    # `isinstance(label, str)` here marked the wrong kind and
                    # reported a false `absent-from-graph`.
                    for k in [k for k in entities if k[1] == eid]:
                        deleted.add(k)
                        entities.pop(k, None)
                continue
            if isinstance(label, str) and op in _ENTITY_MUTATION_STATE_OPS:
                rec = entities.get((label, eid))
                state = ev.get("state")
                if rec is None or not isinstance(state, dict):
                    # #3585 re-review: the graph fold records `state-op-miss`
                    # (refused) when a state op resolves to no entity or
                    # carries no applied map, so the reference fold must agree.
                    # Only the labels this fold models are handled here —
                    # `_apply_one` owns the Point case.
                    # #3585 (P1-1): a WELL-FORMED state op whose entity the
                    # journal materializes only LATER is a forward reference —
                    # the live write no-op'd it and the graph fold skips it, so
                    # neither side records it. The malformed-state case still
                    # records in either order, exactly as `_fold_entity_mutation`
                    # does (its forward gate sits AFTER the state guard).
                    if (rec is None and isinstance(state, dict)
                            and _journal_forward_reference(
                                _first_materialized, seq, label, eid)):
                        continue
                    # `Source` is canonical to the graph fold but has no entry
                    # in `_ENTITY_CREATION` (no `SourceCreated` shape), so this
                    # fold cannot refuse a Source state-op miss. #3585 (P1-2)
                    # resolved the asymmetry in THAT direction: the graph
                    # fold's `_warn_entity_mutation_fold_miss` records the miss
                    # only for a label in `_REFERENCE_FOLD_ENTITY_LABELS`, so
                    # neither classifier refuses it (the warning is retained).
                    # Adding a `Source` row here would need a `Source` entry in
                    # the entity-parity comparison, which the parity leg still
                    # does not model; the label stays out of BOTH folds.
                    if label in _ENTITY_CREATION_LABELS:
                        record_non_folded(
                            SHAPE_STATE_OP_MISS, event_id=ev.get("event_id"),
                            event_type="EntityMutated", label=label, id=eid,
                            op=op, seq=seq,
                            detail=("reference fold: state op matched no "
                                    "entity"),
                        )
                    continue
                # #5285 (DEFECT 1): the graph fold MATCHes a state op by primary
                # ID (`MATCH (n:$label {id:$rid}) SET n += $s`), so a state op
                # whose id the graph does not hold folds 0 rows there while
                # `entities` still holds that id (the reference index is keyed by
                # every id the journal ever saw) — the `rec is None` gate above
                # does NOT catch it. This fold used to APPLY state the graph
                # dropped, and `check_consistency` passed a journal all three
                # replay engines refuse — the fail-open this lane exists to
                # remove. Refuse with the SAME `state-op-miss` shape the
                # malformed branch records.
                # ⚠️ The reachable cases are `no_node_ids` (checked next) and a
                # carrier index that disagrees with itself, NOT a name collapse:
                # since #3590 both writers are id-keyed, so one name registered
                # under two ids keeps BOTH nodes (`carriers_by_name` adds, never
                # evicts).
                # SEQ-AWARE by construction: `carriers_by_name` is the carrier
                # SET at THIS point in the walk, so an id that WAS the sole
                # carrier before a later same-name registration still folds here
                # (a journal-END `surviving_ids` test would wrongly refuse it).
                # A name the fold never indexed stays fail-OPEN, exactly as
                # `_object_target` falls through — an unmodelled shape must not
                # become a false refusal. The guard fires only when the name IS
                # indexed and this id is NOT among its live carriers — i.e. the
                # carrier index contradicts itself, which the walk cannot
                # produce; it is retained so a future edit that breaks that
                # invariant fails closed with a recorded disposition instead of
                # silently accepting a graph the fold does not model.
                # #5285 cycle-7 (P1): an id whose CREATION produced no graph node
                # (an empty / non-writable merge key) is a 0-row miss there, so
                # the reference fold must refuse it too. This check sits BEFORE
                # the fold, so it covers the rename arm as well.
                if (label in _NAME_MERGE_LABELS
                        and (label, eid) in no_node_ids):
                    record_non_folded(
                        SHAPE_STATE_OP_MISS, event_id=ev.get("event_id"),
                        event_type="EntityMutated", label=label, id=eid,
                        op=op, seq=seq,
                        detail=("reference fold: state op matched no "
                                "entity"),
                    )
                    continue
                # #5285 cycle-6 (P1): read the id's NAME GATE, never the
                # display name — see `merge_key_by_id`. An id with no name gate
                # has no node this fold models, so the guard stays fail-open.
                _carrier_name = (merge_key_by_id.get((label, eid))
                                 if label in _NAME_MERGE_LABELS else None)
                _live_carriers = (
                    carriers_by_name.get((label, _carrier_name))
                    if _carrier_name else None)
                if _live_carriers is not None and eid not in _live_carriers:
                    record_non_folded(
                        SHAPE_STATE_OP_MISS, event_id=ev.get("event_id"),
                        event_type="EntityMutated", label=label, id=eid,
                        op=op, seq=seq,
                        detail=("reference fold: state op matched no "
                                "entity"),
                    )
                    continue
                status = state.get("status")
                if isinstance(status, str) and status:
                    rec["status"] = status
                    # Remember WHERE a status write sits so the trailing
                    # supersede sweep below honours `rebuild_all`'s #4743
                    # un-clobber (a state op AFTER the deferred supersede
                    # wins); see that loop.
                    last_status_seq[(label, eid)] = seq
                newname = state.get("name")
                if label in _NAME_MERGE_LABELS and "name" in state:
                    # #5285 cycle-6 (P2): the graph runs `SET n += $s`, so ANY
                    # `name` key in `state` rewrites the MERGE key — including a
                    # falsy or non-string one. Acting only on a non-empty str
                    # left the index keyed on a name the graph no longer had, and
                    # a later registration of the OLD key then evicted a
                    # still-live id: a false `state-op-miss` on a journal all
                    # three replay engines fold (review round 6, P2). When the
                    # new key is not a usable non-empty str the graph's node
                    # identity is undefined for this fold, so the id is DROPPED
                    # from the index — fail-OPEN, because an unmodelled shape
                    # must not become a false refusal.
                    _old = merge_key_by_id.pop((label, eid), None)
                    if _old is not None:
                        _prev = carriers_by_name.get((label, _old))
                        if _prev is not None:
                            _prev.discard(eid)
                    if isinstance(newname, str) and newname:
                        merge_key_by_id[(label, eid)] = newname
                        carriers_by_name.setdefault(
                            (label, newname), set()).add(eid)
                if isinstance(newname, str) and newname:
                    # The graph's rename SETs `name` in place; the node KEEPS
                    # its id, so `eid` joins the NEW key's live carriers (and
                    # leaves the old key's). A rename onto a key another id
                    # already carries does NOT MERGE — both nodes stay live
                    # under one name — which is why the carrier value is a SET,
                    # not a single id.
                    rec["name"] = newname
        elif t == "ObjectSuperseded":
            # #5285 cycle-4 (FIX 1): defer EVERY supersede to the ONE trailing
            # sweep — never apply it here. See the sweep below.
            # #10107 review P2: normalise ONCE here, so the trailing sweep's
            # `_object_target` reads the same name/id the classifying predicate
            # does. ⚠️ `_norm` splices a nested `point` payload ONLY — it does
            # NOT unwrap a nested `event` payload (review P2: this comment
            # previously claimed both, which no surface implements; a producer
            # emitting a nested `event` for `ObjectSuperseded` gets no
            # normalisation on any engine, and `_fold_object_superseded` reads
            # the flat envelope).
            supersede_events.append((seq, _norm(ev)))
    # ── #5285 cycle-4 (FIX 1): the ONE trailing supersede sweep.
    #
    # EVERY `ObjectSuperseded` resolves here, against the journal's END index —
    # exactly the query `rebuild_all`'s deferred sweep runs. Nothing is applied
    # inline: an inline resolve happens at its own seq and is never
    # re-evaluated, so `[Reg(x,X), Sup(id=x), Del(x), Reg(x,X)]` left the
    # reference fold `superseded` (the resolve died with the deleted
    # incarnation) while the sweep folds the LAST incarnation — a false
    # `content` divergence on a correct journal. Resolving after the whole loop
    # also subsumes the held-forward-reference case, so there is no second path
    # to drift from.
    #
    # The `seq > last_status_seq` guard reproduces the sweep's ORDER, not just
    # its membership: `rebuild_all` applies the deferred supersede LAST and
    # then re-folds every state op the journal puts AFTER it (#4743), so a
    # status write later than the supersede must win. Applying the supersede
    # at the end unconditionally would clobber it and invent a divergence on a
    # journal the graph folds correctly. A creation's default status is NOT
    # such a write (it precedes the sweep), so it is deliberately not counted.
    # #5285 (DEFECT 2): build the `name -> [keys]` index ONCE, against the
    # FINAL `entities` state this sweep resolves against. Built here (not
    # incrementally) so it mirrors the per-call scan it replaces exactly —
    # including the `entities` insertion order the ambiguity branch relies on.
    for _key, _rec in entities.items():
        _nm = _rec.get("name")
        if _key[0] == "Object" and isinstance(_nm, str) and _nm:
            object_keys_by_name.setdefault(_nm, []).append(_key)
    for seq, ev in supersede_events:
        oid, oname = ev.get("id"), ev.get("name")
        target, ambiguous_here = _object_target(oid, oname)
        if target is not None:
            if seq > last_status_seq.get(target, -1):
                entities[target]["status"] = "superseded"
        elif ambiguous_here:
            # Genuine >1-carrier ambiguity: the fold's STATUS resolution is
            # heuristic, so the status leg is excluded (and reported). The
            # carve-out is LOCAL to THIS event — never the never-cleared
            # `ambiguous` set consulted by later events, which would silently
            # exempt every later zero-carrier supersede of a once-ambiguous
            # name.
            ambiguous.add(oname)
        elif _object_hard_deleted(oid):
            # Named exemption: the journal HARD-DELETED the target, so the
            # deferred sweep's 0-row match is legitimate
            # (`supersede-target-deleted`), never a miss.
            pass
        else:
            # The record addressed nothing: it carries no id (or one the
            # journal does not leave in place), and the graph fold — now
            # ID-KEYED ONLY — folded nothing there either. The classifier is
            # the SAME one the three replay engines use, so the two halves of
            # one disposition cannot disagree.
            #
            # ⛔ #3590 removed the `_stub_hit` arm that used to sit here. It
            # existed because the retired fold MERGEed an Object by a mention
            # STUB's name (`_event_plain_merge`, `ON CREATE` id = the name),
            # which the reference ENTITY model deliberately does not carry
            # (#3590 D1: a mention creates no entity) — so the arm kept a
            # journal the graph folded out of the refusal report. Both halves
            # of that premise are gone: no mention stub is minted for an
            # Object, and the fold is id-keyed. The tables it read
            # (`mention_stub_carriers` / `mention_stub_ids`) were removed with
            # it, because a never-populated table is a guard that READS as
            # live protection while protecting nothing — the next lane would
            # assume #10157/#5285's shapes were still covered by it.
            _record_supersede_miss(seq, ev)
    return entities, deleted, ambiguous


#: The labels :func:`_graph_view` indexes: the Point lifecycle (``_apply_one``)
#: plus every label the reference fold models. DERIVED from
#: `_REFERENCE_FOLD_ENTITY_LABELS`, never re-listed — the literal it replaced
#: was a second home for the same three labels, and the fail-open that created
#: was invisible: a new creation row widened the fold while the digest kept
#: indexing the old four labels, leaving a graph-only node of the new label
#: with `db_hash` unmoved and every existing label-set pin still green.
#:
#: WHERE THE SET ACTUALLY GROWS (the direction matters, and this comment used
#: to state the reverse): `_REFERENCE_FOLD_ENTITY_LABELS` is derived in
#: ``projection/__init__.py`` from `projection._ENTITY_CREATION_EVENT_LABEL`,
#: NOT from this module's `_ENTITY_CREATION`. Adding a creation row there grows
#: the label set; adding it here alone does NOT, and it REDS the one-home pin
#: (`tests/test_rebuild_parity_fail_loud_3585.py::
#: TestReferenceFoldEntityLabelSetHasOneHome`) because
#: `consistency._ENTITY_CREATION` is the ALIAS kept in step with it (see
#: `_ENTITY_CREATION_LABELS` above). So: row lands in
#: `projection._ENTITY_CREATION_EVENT_LABEL`, and this module's
#: `_ENTITY_CREATION` follows because the pin forces it.
#:
#: ONE further declaration this depends on, named so it is not discovered by
#: surprise: the index KEY comes from `_ENTITY_ID_PROP`
#: (`projection._CANONICAL_ENTITY_ID_PROPS`), and :func:`_graph_view_key`
#: returns ``None`` — DROPPING the node — for a label with no entry there, or a
#: node whose entry is absent. So a creation row added to
#: `projection._ENTITY_CREATION_EVENT_LABEL` but not to `_ENTITY_ID_PROP` would
#: reach the query and vanish from the index: the same fail-open one
#: declaration further along. Pinned (not merely stated) by
#: `tests/test_7936_reference_fold_label_rekey.py`, which asserts this set is a
#: subset of `_ENTITY_ID_PROP`.
_GRAPH_VIEW_LABELS: tuple[str, ...] = (
    "Point", *sorted(_REFERENCE_FOLD_ENTITY_LABELS))


def _graph_view_query() -> str:
    """The ONE read query behind :func:`_graph_view`.

    A function rather than a module constant so the label set is read at CALL
    time: the labels have one home (``_GRAPH_VIEW_LABELS``) and a test can
    prove the emitted Cypher really tracks it by patching that home.
    """
    return ("MATCH (n) WHERE "
            + " OR ".join(f"n:{label}" for label in _GRAPH_VIEW_LABELS)
            + " RETURN labels(n), properties(n)")


def _graph_view_key(label: str, props: dict) -> tuple[str, bool] | None:
    """``(id, via_fallback)`` — the identity a node of ``label`` is indexed
    under, and whether that identity came from the declared fallback.

    ``_ENTITY_ID_PROP[label]`` is the key the entity WRITERS and the entity
    comparison address a node by — ``id`` for Point/Object/Subject **and Event**
    (since #15734) — and it is tried first so the in-tree shape gets exactly ONE
    key.

    ONE declared fallback, for ``Event`` only, and it is now a BACKLOG arm rather
    than a live shape: the BELIEF fold does not use ``eventId`` —
    ``_fold_confidence_changed`` expands
    ``epistemic_label_queries("MATCH (n:{label} {id:$id})")``, so it matches an
    ``:Event`` by ``id`` like the other three labels. A PRE-#15734
    ``:Event`` carrying ``eventId`` and no ``id`` (``session_indexer`` minted
    them) therefore had a WRITABLE belief while its ``eventId`` yielded nothing.
    #15734 fixed those writers and ``projection._heal_event_identity`` repairs
    the nodes they left; the fallback stays so a view read BEFORE that heal — or
    on a graph an older build wrote — still indexes the node instead of dropping
    it, which is the residual this file's fix removes.

    ``via_fallback`` is returned because the fallback WIDENS an existing
    key-collision surface (see :func:`_graph_view`): caller-side, a node keyed
    by its own match key must outrank one keyed only by the fallback, or the
    digest depends on the order the store happened to return the rows.
    """
    prop = _ENTITY_ID_PROP.get(label)
    if not prop:
        return None
    nid = props.get(prop)
    if isinstance(nid, str):
        return nid, False
    if label == "Event":
        # The MIRRORED ALIAS, not the key: since #15734 the Event's canonical
        # prop IS `id`, so the only node this arm can still widen to is one an
        # OLDER build minted with `eventId` and no `id` (the backlog
        # `projection._heal_event_identity` repairs). Before #15734 this read the
        # reverse direction — `id` as the fallback for an `eventId`-keyed Event —
        # and leaving it that way would have made the fallback a no-op that
        # returned the SAME missing prop.
        alt = props.get("eventId")
        if isinstance(alt, str):
            return alt, True
    return None


def _canonical_props(props: dict) -> str:
    """A stable rendering of a node's properties, for deterministic ties."""
    return json.dumps(props, sort_keys=True, default=str)


def _graph_view(projection) -> dict:
    """THE ``(label, id)`` graph index the reference fold reads (#7936).

    ``{(label, id): properties(n)}`` over ``_GRAPH_VIEW_LABELS`` — the Point
    lifecycle (``_apply_one``) plus every label the entity fold models, the
    set DERIVED rather than re-listed (``_graph_view_query`` emits it from
    ``_GRAPH_VIEW_LABELS``). ONE query and ONE index, because the two
    consumers that used to read the graph separately (the Point view and the
    entity view) are answering the same question about the same graph: what
    does the store actually hold? Two queries is how the reference fold came to
    index ``:Point`` only while the graph held the belief on an ``:Event``.

    The key comes from :func:`_graph_view_key` — the label's own graph MATCH
    key with the ``Event``/``id`` fallback the belief fold's match implies. A
    node with no (or a non-string) identity is DROPPED, because one no writer
    and no fold can address is not one replay can reproduce or compare. The id
    is carried as the LABELED tuple, so a ``:Point`` and an ``:Event``
    legitimately sharing an id stay two distinct entries (each is a different
    node the graph really holds).

    KEY COLLISIONS — resolution and the residual (the review's stated bound).
    Two DISTINCT nodes of one label can resolve to the same key: a faithful
    ``:Event {eventId: "X"}`` and a graph-only ``:Event {id: "X"}`` both key as
    ``("Event", "X")``. ``db_hash`` is documented above as a pure function of
    the GRAPH, so which node's properties win may NOT be the order the store
    returned the rows (that would make the same graph hash two ways and read as
    a false ``unrecorded-mutation``). Resolution is therefore deterministic:
    the node keyed by the label's OWN match key outranks one keyed by the
    ``Event``/``id`` fallback, and within a class the winner is the smaller
    canonical rendering of its properties.

    The RESIDUAL, stated rather than silent: a collision still keeps ONE entry,
    so the loser is not in the digest — a graph-only ``id``-only ``:Event``
    whose id also appears as a faithful ``:Event {eventId}`` is invisible to
    ``db_hash`` (the false-GREEN direction of #7936, now narrowed to two nodes
    that claim one id). Closing it needs a key that can hold both (a
    ``(label, id, key-source)`` triple, or reporting the collision on the
    verdict beside ``uncarried_journal_fields``); filed as #8879, not absorbed
    here — no in-tree writer mints the shape (``_upsert_event`` always sets
    ``id == eventId``).
    """
    view: dict = {}
    primary: dict = {}
    rows = projection.query(_graph_view_query()).result_set or []
    for row in rows:
        if len(row) < 2:
            continue
        labels, props = row[0], row[1]
        if not isinstance(props, dict) or not isinstance(labels, (list, tuple)):
            continue
        for label in labels:
            resolved = _graph_view_key(label, props)
            if resolved is None:
                continue
            nid, via_fallback = resolved
            key = (label, nid)
            held = view.get(key)
            if held is None:
                view[key] = props
                primary[key] = not via_fallback
                continue
            # Collision: prefer the node keyed by the label's own match key,
            # then break the tie canonically so row order cannot decide.
            if (not via_fallback) != primary.get(key, False):
                keep_new = not via_fallback
            else:
                keep_new = _canonical_props(props) < _canonical_props(held)
            if keep_new:
                view[key] = props
                primary[key] = not via_fallback
    return view


def _graph_entities(projection) -> tuple[dict, dict]:
    """The graph's non-Point entities, indexed two ways.

    Returns ``({(label, id): {"status": …}}, {(label, name): same-record})``.
    The NAME index exists because `_upsert_object`/`_upsert_subject` MERGE on
    name, so the id a journal record registered may not be the id the node
    carries (#3585 review).

    A projection over :func:`_graph_view` — the SAME ``(label, id)`` index the
    baseline digest folds (:func:`_graph_fingerprint`), so the comparison and
    the digest cannot disagree about which nodes exist.
    """
    return _entities_from_view(_graph_view(projection))


def _entities_from_view(graph_view: dict) -> tuple[dict, dict]:
    """The entity half of a :func:`_graph_view` index — see :func:`_graph_entities`.

    Keys are ``(label, id)`` resolved against the SAME graph MATCH key the
    writers use (``_ENTITY_PARITY``), so a key here is one the entity leg's
    journal side also produces.
    """
    out: dict = {}
    by_name: dict = {}
    id_prop = dict(_ENTITY_PARITY)
    for (label, eid), props in graph_view.items():
        if label not in id_prop or not eid:
            continue
        # ⛔ THE COMPARISON ADDRESSES A NODE BY ITS DECLARED KEY ONLY (#8873
        # review, P2). `_graph_view` also indexes an `:Event` that carries `id`
        # but no `eventId`: the BELIEF fold matches that shape (`{id:$id}`), so
        # the DIGEST must see it or a graph-only belief write there moves no
        # hash — the residual #7936 exists to close.
        #
        # But admitting that fallback HERE would let an `id`-only node satisfy
        # PRESENCE for a journal `:Event` keyed by `eventId`. Bury the faithful
        # node, leave an impostor carrying only `id` at the same value, and the
        # presence check finds the impostor, `_entity_node_view` (status +
        # belief) compares equal, and the burial reads CLEAN — a false GREEN,
        # which is the one failure mode this file must never produce.
        #
        # So: the digest keeps the fallback, the comparison leg does not. A
        # fallback-keyed node is simply not an entity-carrier here, and its
        # journal counterpart correctly reports `absent-from-graph`.
        if props.get(id_prop[label]) != eid:
            continue
        rec = _entity_node_view(props)
        out[(label, eid)] = rec
        name = props.get("name")
        if isinstance(name, str) and name:
            by_name[(label, name)] = rec
    return out, by_name


def _compare_entities(journal_entities, graph_entities,
                      deleted, ambiguous) -> tuple[list, int, list]:
    """Field-aware non-Point comparison.

    Returns ``(mismatches, count, excluded_ambiguous)``. The mismatch LIST is
    capped at ``_MAX_DIVERGENT_POINTS`` (the Point leg's contract) while
    ``count`` is the true number; ``excluded_ambiguous`` names the Objects whose
    STATUS leg the ambiguity bound skipped, so the verdict states what it did
    NOT compare. PRESENCE is still compared for those objects.
    """
    mismatches: list = []
    count = 0
    excluded_ambiguous: list = []
    for key, rec in journal_entities.items():
        label, eid = key
        # #3585 re-review: the ambiguity bound applies to the STATUS leg only.
        # Presence is decidable by ID (#3590 retired the name-keyed MERGE, so a
        # journal id has exactly one carrier), so excluding it too could hide a
        # genuine burial — and a name-only supersede with NO carrier no longer
        # marks ambiguity at all.
        ambiguous_status = label == "Object" and rec.get("name") in ambiguous
        if ambiguous_status:
            excluded_ambiguous.append((label, eid, rec.get("name")))
        # ⛔ PRESENCE IS AN IDENTITY QUESTION, AND THE NAME FALLBACK IS RETIRED
        # (#3590 round-5 review). The fallback that used to sit here resolved a
        # journal id the graph does not carry onto a SAME-NAME node under a
        # DIFFERENT id, justified by "the graph MERGEs these labels by NAME".
        # That premise is exactly what this change removes: `_upsert_object` /
        # `_upsert_subject` now merge on `id` (projection/entities.py), so a
        # second registration of one name under a fresh id is TWO nodes. Keeping
        # the fallback made the presence leg compare the STATUS of the wrong
        # incarnation and report a faithful graph — a false GREEN on the "the
        # faithful node is buried, an impostor of the same name survives" shape,
        # which is the one failure mode this file must never produce (the `:Event`
        # leg above was hardened for the identical reason).
        # An id absent from the graph is ABSENT; no name can stand in for it.
        g = graph_entities.get(key)
        if g is None:
            count += 1
            if len(mismatches) < _MAX_DIVERGENT_POINTS:
                mismatches.append({
                    "id": eid, "label": label, "field": "presence",
                    "expected": "registered-in-journal",
                    "found": "absent-from-graph",
                })
            continue
        # `status` is a NODE PROPERTY for every reference-fold family — Object,
        # Subject and (since #15147) Event. #1423 made the Subject's status
        # projection-owned (`_upsert_subject` SEEDS it ON CREATE and
        # `_SUBJECT_HANDLED` keeps a re-mention from clobbering it), so a superseded
        # team/role/person is exactly the "buried behind a live status" shape this
        # leg exists to catch. `Event` joined in #15147 for the same reason: an
        # ended decision (`deprecated` / `superseded`) must not read CLEAN when the
        # graph buried the word — and the reference fold already models the field
        # (`EventRecorded` reads `status`; the state-op arm applies
        # `EntityMutated {state: {status: …}}`). Presence is compared for every kind.
        # (The Object-only `ambiguous_status` bound is unaffected: a Subject
        # name-only ref is REFUSED as never-guess, so it never becomes
        # ambiguous.)
        if label in _STATUS_COMPARED_LABELS and not ambiguous_status:
            jv = rec.get("status")
            if jv is not None:
                # #9974 R1: `status` is no longer fabricated at birth, so an
                # absent GRAPH status is the ordinary shape AND it READS live
                # (`live._terminal_excluded`). Compare the EFFECTIVE value, or
                # every status-less birth is reported as `expected 'live', found
                # None` — `divergence="content"` on a faithful journal — while a
                # real out-of-band terminal write is still caught.
                # ⛔ The effective value comes from `live.status_as_reported`, NOT
                # an inline `gv if gv is not None else "live"` (#10524 review
                # ISSUE 3): that inline copy is a SECOND spelling of the rule, and
                # the two are not equivalent in general — the declaration carves
                # out labels whose layer has no `status` family (`:Event` → ""),
                # so a label widened into `_STATUS_COMPARED_LABELS` would silently
                # take the wrong arm of whichever copy it hit. This file's own
                # doctrine (:1835-1846) is that a hand-copied second list is
                # exactly what to avoid.
                gv = g.get("status")
                if status_as_reported(gv, label=label) != jv:
                    count += 1
                    if len(mismatches) < _MAX_DIVERGENT_POINTS:
                        mismatches.append({
                            "id": eid, "label": label, "field": "status",
                            "expected": jv, "found": gv,
                        })
        # #7936: the BELIEF leg — every reference-fold label, `Event` included
        # (the belief fold matches it on its `id` property exactly like the
        # other three; this leg models BELIEF, never the lifecycle, so #15147's
        # Event lifecycle does not reach it). Presence-conditional from the
        # leg: only a key the journal's own fold carries can state an
        # expectation, and a journal-side `None` is "absent" rather than a
        # value (`_canonical_point_fields`'s rule — the writer cannot persist a
        # null property, so the graph removes it).
        for field in _ENTITY_BELIEF_FIELDS:
            if field not in rec:
                continue
            jv = rec.get(field)
            if jv is None:
                continue
            gv = g.get(field)
            if not _values_equal(jv, gv):
                count += 1
                if len(mismatches) < _MAX_DIVERGENT_POINTS:
                    mismatches.append({
                        "id": eid, "label": label, "field": field,
                        "expected": jv, "found": gv,
                    })
    for key in deleted:
        if key in graph_entities:
            count += 1
            if len(mismatches) < _MAX_DIVERGENT_POINTS:
                mismatches.append({
                    "id": key[1], "label": key[0], "field": "presence",
                    "expected": "hard-deleted-in-journal",
                    "found": "present-in-graph",
                })
    return mismatches, count, excluded_ambiguous


# ── #16503: SKOS ConceptScheme, Concept, and taxonomy edge parity ────────────


def _skos_edge_src_tgt(edge_key: str) -> tuple[str, str, str, str] | None:
    """Parse ``rel_type:src_label:src_key->Concept:tgt_key`` -> ``(rel, src_label, src_key, tgt_key)``."""
    lhs, sep, rhs = edge_key.partition("->")
    if not sep:
        return None
    tgt_label, tgt_sep, tgt_key = rhs.partition(":")
    if not tgt_sep or tgt_label != "Concept" or not tgt_key:
        return None
    rel_type, rel_sep, rest = lhs.partition(":")
    if not rel_sep or rel_type not in SKOS_TAXONOMY_REL_TYPES:
        return None
    src_label, src_sep, src_key = rest.partition(":")
    if not src_sep or not src_key:
        return None
    return rel_type, src_label, src_key, tgt_key


def _broader_reachable(edges: Mapping[str, Any], start: str, target: str) -> bool:
    """True if *target* is reachable from *start* along directed ``BROADER`` edges."""
    if start == target:
        return True
    adj: dict[str, list[str]] = {}
    for ek in edges:
        if not ek.startswith("BROADER:Concept:"):
            continue
        parsed = _skos_edge_src_tgt(ek)
        if parsed is not None:
            adj.setdefault(parsed[2], []).append(parsed[3])
    visited = {start}
    q = deque([start])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return False


def _broader_hops(edges: Mapping[str, Any], start: str, *, reverse: bool = False, max_hops: int = 16) -> set[str]:
    """Nodes reachable within *max_hops* ``BROADER`` steps from *start* (or reverse)."""
    adj: dict[str, list[str]] = {}
    for ek in edges:
        if not ek.startswith("BROADER:Concept:"):
            continue
        parsed = _skos_edge_src_tgt(ek)
        if parsed is not None:
            src, tgt = parsed[2], parsed[3]
            if reverse:
                adj.setdefault(tgt, []).append(src)
            else:
                adj.setdefault(src, []).append(tgt)
    visited: set[str] = set()
    q = deque([(start, 0)])
    while q:
        cur, depth = q.popleft()
        if depth >= max_hops:
            continue
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                q.append((nxt, depth + 1))
    return visited


def _apply_skos_concept_node_event(
    ev: dict,
    schemes: dict[str, dict],
    concepts: dict[str, dict],
) -> None:
    """Fold one SKOS node event (``ConceptSchemeUpserted`` / ``ConceptCreated`` / ``ConceptUpdated`` / status-only ``ConceptSuperseded``)."""
    from tortoise.ids import concept_id_for_origin, deterministic_scheme_id

    t = ev.get("type")
    if t == "ConceptSchemeUpserted":
        slug = ev.get("slug")
        sid = ev.get("id") or (
            deterministic_scheme_id(slug) if isinstance(slug, str) and slug.strip() else None
        )
        if not _writable_id(sid) or not _writable_id(slug):
            return
        schemes[str(sid)] = canonical_concept_scheme_props({**ev, "id": sid})
        return

    if t == "ConceptCreated":
        scheme_id = ev.get("scheme_id") or ev.get("schemeId")
        slug = ev.get("slug")
        origin = ev.get("origin") or "runtime"
        scheme_slug = ev.get("scheme_slug") or ev.get("schemeSlug") or ""
        cid = ev.get("id")
        if not cid and isinstance(slug, str) and slug.strip() and isinstance(scheme_slug, str) and scheme_slug.strip():
            cid = concept_id_for_origin(str(origin), str(scheme_slug), slug)
        pref_label = ev.get("pref_label") or ev.get("prefLabel") or slug
        if not _writable_id(cid) or not _writable_id(scheme_id) or not _writable_id(slug) or not _writable_id(pref_label):
            return
        scheme_roles = {k: str(v.get("role") or "topic") for k, v in schemes.items()}
        incoming = canonical_concept_props({**ev, "id": cid}, scheme_roles=scheme_roles)
        cid_s = str(cid)
        if cid_s not in concepts:
            concepts[cid_s] = incoming
        else:
            existing = dict(concepts[cid_s])
            scheme_role_stated = ev.get("scheme_role") or ev.get("schemeRole") or None
            existing["id"] = cid_s
            existing["schemeId"] = incoming["schemeId"]
            if scheme_role_stated:
                existing["schemeRole"] = scheme_role_stated
            existing["slug"] = incoming["slug"]
            existing["prefLabel"] = incoming["prefLabel"]
            existing["altLabels"] = list(incoming.get("altLabels", []))
            for opt_key in ("status", "origin", "packId", "definition", "scopeNote", "behaviorJson"):
                if opt_key in incoming and incoming[opt_key] is not None:
                    existing[opt_key] = incoming[opt_key]
            concepts[cid_s] = existing
        return

    if t == "ConceptUpdated":
        cid = ev.get("id")
        if not _writable_id(cid) or str(cid) not in concepts:
            return
        c = dict(concepts[str(cid)])
        pref_label = ev.get("pref_label", ev.get("prefLabel"))
        if pref_label is not None:
            c["prefLabel"] = pref_label
        if "alt_labels" in ev or "altLabels" in ev:
            c["altLabels"] = normalize_skos_alt_labels(ev.get("alt_labels", ev.get("altLabels")))
        status = ev.get("status")
        if status is not None:
            c["status"] = status
        definition = ev.get("definition")
        if definition is not None:
            c["definition"] = definition
        scope_note = ev.get("scope_note") or ev.get("scopeNote") or None
        if scope_note is not None:
            c["scopeNote"] = scope_note
        behavior = ev.get("behavior")
        if isinstance(behavior, Mapping):
            if behavior:
                c["behaviorJson"] = json.dumps(dict(behavior), sort_keys=True)
            else:
                c.pop("behaviorJson", None)
        concepts[str(cid)] = c
        return

    if t == "ConceptSuperseded":
        cid = ev.get("id")
        if not _writable_id(cid) or str(cid) not in concepts:
            return
        merged_into = ev.get("merged_into") or ev.get("mergedInto")
        sup_by = ev.get("superseded_by", ev.get("supersededBy")) or merged_into
        c = dict(concepts[str(cid)])
        c["status"] = "superseded"
        if isinstance(sup_by, str) and sup_by:
            c["supersededBy"] = sup_by
        concepts[str(cid)] = c


def _apply_skos_concept_linked(
    raw_ev: dict,
    ev: dict,
    concepts: Mapping[str, dict],
    edges: dict[str, dict],
) -> None:
    """Fold one ``ConceptLinked`` event into *edges* (matching ``_fold_concept_linked``)."""
    src_id = ev.get("src_id") or ev.get("srcId") or ev.get("src")
    tgt_id = ev.get("tgt_id") or ev.get("tgtId") or ev.get("tgt")
    rel_type = ev.get("rel_type") or ev.get("edge_type") or ev.get("relType")
    if (
        not isinstance(rel_type, str)
        or rel_type not in SKOS_CONCEPT_CONCEPT_REL_TYPES
        or not _writable_id(src_id)
        or not _writable_id(tgt_id)
        or str(src_id) not in concepts
        or str(tgt_id) not in concepts
    ):
        return
    src_s, tgt_s = str(src_id), str(tgt_id)
    if rel_type == "BROADER" and _broader_reachable(edges, tgt_s, src_s):
        return
    point_payload = raw_ev.get("point")
    extra_strip = frozenset(point_payload) if isinstance(point_payload, Mapping) else frozenset()
    props = canonical_skos_edge_props(rel_type, ev, extra_strip=extra_strip)
    key = skos_edge_key(rel_type, "Concept", src_s, "Concept", tgt_s)
    if key in edges:
        merged = dict(edges[key])
        merged.update(props)
        edges[key] = merged
    else:
        edges[key] = props


def _apply_skos_superseded_repoint(
    ev: dict,
    concepts: dict[str, dict],
    edges: dict[str, dict],
) -> None:
    """Mirror ``entities.py::_repoint_superseded_concept_tags`` onto *concepts*/*edges*."""
    cid = ev.get("id")
    if not _writable_id(cid) or str(cid) not in concepts:
        return
    cid_s = str(cid)
    merged_into = ev.get("merged_into") or ev.get("mergedInto")
    sup_by = ev.get("superseded_by", ev.get("supersededBy")) or merged_into
    has_merge_fields = (
        merged_into is not None
        or "absorbed_alt_labels" in ev
        or "absorbedAltLabels" in ev
    )
    if not (has_merge_fields and isinstance(sup_by, str) and _writable_id(sup_by) and sup_by != cid_s and sup_by in concepts):
        return
    target_id = sup_by

    # 1. Absorb alt_labels onto target Concept (whitespace/case-insensitive dedup, excl prefLabel).
    extra_alts = normalize_skos_alt_labels(
        ev.get("absorbed_alt_labels", ev.get("absorbedAltLabels"))
    )
    if extra_alts:
        t_concept = dict(concepts[target_id])
        t_pref = " ".join(str(t_concept.get("prefLabel") or "").strip().lower().split())
        existing_alts = normalize_skos_alt_labels(t_concept.get("altLabels"))
        merged_alts: list[str] = []
        seen: set[str] = set()
        for lbl in (*existing_alts, *extra_alts):
            norm = " ".join(lbl.strip().lower().split())
            if norm and norm != t_pref and norm not in seen:
                seen.add(norm)
                merged_alts.append(lbl)
        t_concept["altLabels"] = merged_alts
        concepts[target_id] = t_concept

    # 2. Re-point TAGGED edges from cid_s -> target_id.
    for ek in list(edges):
        if not ek.startswith("TAGGED:"):
            continue
        parsed = _skos_edge_src_tgt(ek)
        if parsed is None or parsed[3] != cid_s:
            continue
        edges.pop(ek, None)
        new_key = skos_edge_key("TAGGED", parsed[1], parsed[2], "Concept", target_id)
        edges.setdefault(new_key, {})

    # 3. Re-point incoming BROADER edges (c2 -> cid_s) with cycle prevention.
    blocked_parents = _broader_hops(edges, target_id, reverse=False, max_hops=16) | {target_id}
    for ek in list(edges):
        if not ek.startswith("BROADER:Concept:"):
            continue
        parsed = _skos_edge_src_tgt(ek)
        if parsed is None or parsed[3] != cid_s:
            continue
        edges.pop(ek, None)
        if parsed[2] not in blocked_parents:
            edges.setdefault(skos_edge_key("BROADER", "Concept", parsed[2], "Concept", target_id), {})

    # 4. Re-point outgoing BROADER edges (cid_s -> c2) with cycle prevention.
    blocked_children = _broader_hops(edges, target_id, reverse=True, max_hops=16) | {target_id}
    for ek in list(edges):
        if not ek.startswith("BROADER:Concept:"):
            continue
        parsed = _skos_edge_src_tgt(ek)
        if parsed is None or parsed[2] != cid_s:
            continue
        edges.pop(ek, None)
        if parsed[3] not in blocked_children:
            edges.setdefault(skos_edge_key("BROADER", "Concept", target_id, "Concept", parsed[3]), {})

    # 5. Re-point RELATED and EXACT_MATCH edges (avoiding self-loops).
    for rel in ("RELATED", "EXACT_MATCH"):
        prefix = f"{rel}:Concept:"
        for ek in list(edges):
            if not ek.startswith(prefix):
                continue
            parsed = _skos_edge_src_tgt(ek)
            if parsed is None:
                continue
            _, _, s_id, t_id = parsed
            if t_id == cid_s:
                edges.pop(ek, None)
                if s_id != target_id:
                    edges.setdefault(skos_edge_key(rel, "Concept", s_id, "Concept", target_id), {})
            elif s_id == cid_s:
                edges.pop(ek, None)
                if t_id != target_id:
                    edges.setdefault(skos_edge_key(rel, "Concept", target_id, "Concept", t_id), {})


@lru_cache(maxsize=1)
def _shipped_skos_baseline() -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Cached canonical SKOS baseline produced by ``build_type_scheme_seed_events()``."""
    from tortoise.skos_type_seeder import build_type_scheme_seed_events

    schemes: dict[str, dict] = {}
    concepts: dict[str, dict] = {}
    edges: dict[str, dict] = {}
    seed_events = build_type_scheme_seed_events()
    for ev in seed_events:
        if ev.get("type") == "ConceptLinked":
            _apply_skos_concept_linked(ev, ev, concepts, edges)
        else:
            _apply_skos_concept_node_event(ev, schemes, concepts)
    return schemes, concepts, edges


def _resolve_superseded_concept_id(concepts: Mapping[str, dict], cid: str) -> str:
    """Follow ``supersededBy`` chain (up to 10 hops) matching ``_fold_entity_tagged``."""
    cur = cid
    seen = {cur}
    for _ in range(10):
        c = concepts.get(cur)
        if not isinstance(c, Mapping):
            break
        sup_by = c.get("supersededBy")
        if c.get("status") == "superseded" and isinstance(sup_by, str) and sup_by and sup_by not in seen:
            seen.add(sup_by)
            cur = sup_by
        else:
            break
    return cur


def _fold_journal_skos(
    events: list[dict],
    *,
    journal_points: Mapping[str, dict] | None = None,
    journal_entities: Mapping[tuple[str, str], dict] | None = None,
    has_graph_skos_schemes: bool = False,
) -> tuple[dict[str, dict[str, dict]], set[tuple[str, str]]]:
    """Fold SKOS ``ConceptScheme``, ``Concept``, and taxonomy edges from *events* (#16503).

    Returns ``({"schemes": ..., "concepts": ..., "edges": ...}, modeled_entities)``
    where ``modeled_entities`` is the set of ``(label, id)`` entities explicitly
    modeled by the journal (used to scope ``HAS_KIND``/``HAS_GENRE`` extra-edge
    checks so implicitly minted ``extractedFrom`` ``:Source`` nodes with random
    projection-time ULIDs never cause false positives).
    """
    from tortoise.concept_cache import (
        DEFAULT_TOPIC_SCHEME_ID,
        DEFAULT_TOPIC_SCHEME_SLUG,
        TOPIC_ENTITY_LABELS,
        ConceptCache,
    )
    from tortoise.ids import deterministic_concept_id, normalize_tag_name
    from tortoise.skos_kind_resolver import (
        _normalize_type_ids,
        explicit_type_ids,
        normalize_kind_aliases,
        resolve_kind_concept_id,
    )
    from tortoise.skos_type_seeder import (
        _shipped_vocabulary_ids,
        build_type_scheme_seed_events,
        journal_needs_shipped_type_schemes,
    )
    from tortoise.source_identity import deterministic_source_id

    schemes: dict[str, dict] = {}
    concepts: dict[str, dict] = {}
    edges: dict[str, dict] = {}

    needs_shipped = journal_needs_shipped_type_schemes(events)
    shipped_ids = _shipped_vocabulary_ids()
    has_explicit_shipped_concept = False
    for raw in events:
        if not isinstance(raw, dict):
            continue
        ev = _norm(raw)
        if ev.get("type") in (
            "ConceptSchemeUpserted", "ConceptCreated", "ConceptUpdated",
            "ConceptSuperseded", "ConceptLinked",
        ):
            for k in ("id", "scheme_id", "schemeId", "src_id", "srcId", "tgt_id", "tgtId"):
                v = ev.get(k)
                if isinstance(v, str) and v in shipped_ids:
                    has_explicit_shipped_concept = True
                    break

    # Pre-scan surviving entities to decide whether `only_if_entities=True` seeds
    # shipped Type Schemes (matching `recover_from_log` / `rebuild_all` / `apply`).
    hard_delete_seqs = journal_hard_delete_seqs(events)

    def _is_suppressed(label: str, eid: str, seq: int) -> bool:
        entry = hard_delete_seqs.get(eid)
        if not isinstance(entry, Mapping):
            return False
        del_seq = entry.get(label)
        return isinstance(del_seq, int) and del_seq >= seq

    # Chronological Point existence: (seq, alive) transitions from create /
    # promote and from deletes / merges, so a snapshot folds only when the
    # Point was materialised at-or-before its seq and not deleted before it
    # (matching the graph engines' alive tracking; a later delete still lets a
    # created Point's own snapshot mint its placeholder).
    _point_alive_transitions: dict[str, list[tuple[int, bool]]] = {}
    for _aseq, _araw in enumerate(events):
        if not isinstance(_araw, dict):
            continue
        _aev = _norm(_araw)
        _at = _aev.get("type")
        if _at in ("PointAdded", "PointPromoted", "OperatorAdded", "OperatorPromoted"):
            _ap = _aev.get("point") if isinstance(_aev.get("point"), Mapping) else _aev
            _apid = _ap.get("id") or _aev.get("id")
            if isinstance(_apid, str) and _apid:
                _point_alive_transitions.setdefault(_apid, []).append((_aseq, True))
        elif _at == "EntityMutated" and _aev.get("op") == "delete":
            _dlbl = _aev.get("label")
            _did = _aev.get("id")
            if _dlbl in (None, "Point") and isinstance(_did, str) and _did:
                _point_alive_transitions.setdefault(_did, []).append((_aseq, False))
        elif _at == "PointsMerged":
            for _mid in _aev.get("merge_ids") or []:
                if isinstance(_mid, str) and _mid:
                    _point_alive_transitions.setdefault(_mid, []).append((_aseq, False))

    def _point_alive_at(pid: str, seq: int) -> bool:
        _alive = False
        for _tseq, _state in _point_alive_transitions.get(pid, ()):
            if _tseq > seq:
                break
            _alive = _state
        return _alive

    # Build ConceptCache including shipped vocabulary so kind resolution mirrors
    # the live/replay writers, while deciding separately whether shipped nodes
    # are materialized in the graph (matching `only_if_entities=True`).
    cc_events: list[dict] = list(build_type_scheme_seed_events()) if needs_shipped else []
    for raw in events:
        if not isinstance(raw, dict):
            continue
        ev = _norm(raw)
        if ev.get("type") in (
            "ConceptSchemeUpserted", "ConceptCreated", "ConceptUpdated",
            "ConceptSuperseded", "ConceptLinked",
        ):
            cc_events.append(ev)
    concept_cache = ConceptCache.from_events(cc_events) if cc_events else ConceptCache()

    # Pass 1: Track surviving modeled entities and chronological HAS_KIND / HAS_GENRE
    # assignments (including EntityMutated state ops, re-upserts, EntityKindSet,
    # PointAdded/PointPromoted/PointRevised, and URL-only SourceCreated).
    modeled_entities: set[tuple[str, str]] = set()
    # First seq each Point was MATERIALISED at (create/promote, not suppressed):
    # a snapshot folds only when the Point existed at its own seq, so a
    # `PointRevised` for a never-created Point (even one that is deleted later)
    # mints nothing.
    _point_first_created: dict[str, int] = {}
    entity_kind_ids: dict[tuple[str, str], str] = {}
    pinned_kinds: dict[tuple[str, str], str] = {}
    source_genre_ids: dict[str, str] = {}
    pinned_genres: dict[str, str] = {}
    source_raw_kinds: dict[str, str] = {}
    source_raw_genres: dict[str, str] = {}
    event_id_aliases: dict[str, str] = {}
    source_url_to_id: dict[str, str] = {}

    if journal_entities:
        for key in journal_entities:
            if isinstance(key, tuple) and len(key) == 2:
                modeled_entities.add(key)

    def _apply_kind_assignment(
        label: str,
        eid: str,
        resolved_kcid: str | None,
        *,
        explicit_kcid: str | None = None,
    ) -> None:
        key = (label, eid)
        if isinstance(explicit_kcid, str) and explicit_kcid.strip():
            k = explicit_kcid.strip()
            pinned_kinds[key] = k
            entity_kind_ids[key] = k
            return
        if key in pinned_kinds:
            entity_kind_ids[key] = pinned_kinds[key]
            return
        if isinstance(resolved_kcid, str) and resolved_kcid.strip():
            entity_kind_ids[key] = resolved_kcid.strip()

    def _apply_genre_assignment(
        sid: str,
        resolved_gcid: str | None,
        *,
        explicit_gcid: str | None = None,
    ) -> None:
        if isinstance(explicit_gcid, str) and explicit_gcid.strip():
            g = explicit_gcid.strip()
            pinned_genres[sid] = g
            source_genre_ids[sid] = g
            return
        if sid in pinned_genres:
            source_genre_ids[sid] = pinned_genres[sid]
            return
        if isinstance(resolved_gcid, str) and resolved_gcid.strip():
            source_genre_ids[sid] = resolved_gcid.strip()

    def _resolve_stated_or_raw_kind(
        stated: Any, raw_kind: Any, table: str,
    ) -> str | None:
        if isinstance(stated, str) and stated.strip():
            return stated.strip()
        if isinstance(raw_kind, str) and raw_kind.strip():
            return resolve_kind_concept_id(
                raw_kind, table=table, concept_cache=concept_cache, fallback_to_other=False,
            )
        return None

    for seq, raw in enumerate(events):
        if not isinstance(raw, dict):
            continue
        ev = _norm(raw)
        t = ev.get("type")

        if t == "ObjectRegistered":
            oid = ev.get("id")
            if not isinstance(oid, str) or not _writable_id(oid) or _is_suppressed("Object", oid, seq):
                continue
            modeled_entities.add(("Object", oid))
            raw_kind = ev.get("object_kind")
            if raw_kind is None:
                raw_kind = ev.get("objectKind")
            explicit_kcid = explicit_type_ids(ev, ev.get("_skos_inferred")).get("kind")
            stated_kcid = ev.get("kindConceptId") or ev.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "object")
            _apply_kind_assignment("Object", oid, kcid, explicit_kcid=explicit_kcid)

        elif t == "SubjectAdded":
            sid = _creation_entity_id(t, ev)
            if not isinstance(sid, str) or not _writable_id(sid) or _is_suppressed("Subject", sid, seq):
                continue
            modeled_entities.add(("Subject", sid))
            raw_kind = ev.get("subject_kind") or ev.get("subjectKind")
            explicit_kcid = explicit_type_ids(ev, ev.get("_skos_inferred")).get("kind")
            stated_kcid = ev.get("kindConceptId") or ev.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "subject")
            _apply_kind_assignment("Subject", sid, kcid, explicit_kcid=explicit_kcid)

        elif t == "EventRecorded":
            inner = ev.get("event") if isinstance(ev.get("event"), Mapping) else ev
            eid = inner.get("id") or inner.get("eventId") or ev.get("id") or ev.get("eventId")
            ev_alias = inner.get("eventId") or ev.get("eventId")
            if not isinstance(eid, str) or not _writable_id(eid) or _is_suppressed("Event", eid, seq):
                continue
            modeled_entities.add(("Event", eid))
            if isinstance(ev_alias, str) and ev_alias:
                event_id_aliases[ev_alias] = eid
            raw_kind = (
                inner.get("eventKind")
                or inner.get("event_kind")
                or ev.get("eventKind")
                or ev.get("event_kind")
            )
            explicit_kcid = (
                explicit_type_ids(inner, ev.get("_skos_inferred")).get("kind")
                or explicit_type_ids(ev, ev.get("_skos_inferred")).get("kind")
            )
            stated_kcid = (
                inner.get("kindConceptId")
                or inner.get("kind_concept_id")
                or ev.get("kindConceptId")
                or ev.get("kind_concept_id")
            )
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "event")
            _apply_kind_assignment("Event", eid, kcid, explicit_kcid=explicit_kcid)

        elif t == "SourceCreated":
            raw_id = ev.get("id")
            url = ev.get("url")
            url_s = url if isinstance(url, str) and _writable_id(url) else None
            if isinstance(raw_id, str) and _writable_id(raw_id):
                sid = raw_id
            elif url_s:
                sid = source_url_to_id.get(url_s) or deterministic_source_id(url_s)
            else:
                continue
            if _is_suppressed("Source", sid, seq) or (url_s and _is_suppressed("Source", url_s, seq)):
                continue
            is_new = ("Source", sid) not in modeled_entities
            modeled_entities.add(("Source", sid))
            if url_s:
                source_url_to_id[url_s] = sid
            explicit_tids = explicit_type_ids(ev, ev.get("_skos_inferred"))
            if "sourceKind" in ev:
                raw_kind = ev.get("sourceKind")
            elif "source_kind" in ev:
                raw_kind = ev.get("source_kind")
            else:
                raw_kind = "document" if is_new else None
            stated_kcid = ev.get("kindConceptId") or ev.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "source")
            if is_new or explicit_tids.get("kind"):
                _apply_kind_assignment("Source", sid, kcid, explicit_kcid=explicit_tids.get("kind"))
            elif ("Source", sid) not in entity_kind_ids and source_raw_kinds.get(sid, "") in ("", raw_kind or ""):
                _apply_kind_assignment("Source", sid, kcid)
            if isinstance(raw_kind, str) and raw_kind and not source_raw_kinds.get(sid):
                source_raw_kinds[sid] = raw_kind

            raw_genre = ev.get("documentKind") or ev.get("document_kind")
            stated_gcid = ev.get("genreConceptId") or ev.get("genre_concept_id")
            gcid = _resolve_stated_or_raw_kind(stated_gcid, raw_genre, "document")
            _apply_genre_assignment(sid, gcid, explicit_gcid=explicit_tids.get("genre"))
            if isinstance(raw_genre, str) and raw_genre:
                source_raw_genres[sid] = raw_genre

        elif t == "DocumentCreated":
            raw_id = ev.get("id")
            url = ev.get("url")
            did = raw_id if isinstance(raw_id, str) and _writable_id(raw_id) else (
                url if isinstance(url, str) and _writable_id(url) else None
            )
            if not did:
                continue
            sid = source_url_to_id.get(did) or did
            if _is_suppressed("Source", sid, seq) or _is_suppressed("Source", did, seq):
                continue
            is_new = ("Source", sid) not in modeled_entities
            modeled_entities.add(("Source", sid))
            source_url_to_id[did] = sid
            if isinstance(url, str) and url:
                source_url_to_id[url] = sid
            explicit_tids = explicit_type_ids(ev, ev.get("_skos_inferred"))
            stated_kcid = ev.get("kindConceptId") or ev.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, "document", "source")
            if is_new or explicit_tids.get("kind"):
                _apply_kind_assignment("Source", sid, kcid, explicit_kcid=explicit_tids.get("kind"))
            elif ("Source", sid) not in entity_kind_ids and source_raw_kinds.get(sid, "") in ("", "document"):
                _apply_kind_assignment("Source", sid, kcid)
            if not source_raw_kinds.get(sid):
                source_raw_kinds[sid] = "document"

            raw_genre = ev.get("documentKind") or ev.get("document_kind")
            stated_gcid = ev.get("genreConceptId") or ev.get("genre_concept_id")
            gcid = _resolve_stated_or_raw_kind(stated_gcid, raw_genre, "document")
            prev_genre = source_raw_genres.get(sid)
            demoting_metered = (
                prev_genre is not None
                and prev_genre != "transcript"
                and raw_genre == "transcript"
            )
            if explicit_tids.get("genre") or not demoting_metered:
                _apply_genre_assignment(sid, gcid, explicit_gcid=explicit_tids.get("genre"))
            if not demoting_metered and isinstance(raw_genre, str):
                source_raw_genres[sid] = raw_genre
            elif is_new and sid not in source_raw_genres:
                source_raw_genres[sid] = ""

        elif t in ("PointAdded", "PointPromoted", "OperatorAdded", "OperatorPromoted"):
            p = ev.get("point") if isinstance(ev.get("point"), Mapping) else ev
            pid = p.get("id") or ev.get("id")
            if not isinstance(pid, str) or not pid:
                continue
            # Record the materialisation seq BEFORE the suppression filter: a
            # Point that is later hard-deleted was still materialised here, so
            # its own tag snapshot folds (mints its placeholder).
            _point_first_created.setdefault(pid, seq)
            if _is_suppressed("Point", pid, seq):
                continue
            modeled_entities.add(("Point", pid))
            explicit_kcid = explicit_type_ids(p, ev.get("_skos_inferred")).get("kind")
            raw_kind = p.get("pointKind")
            stated_kcid = p.get("kindConceptId") or p.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "point")
            _apply_kind_assignment("Point", pid, kcid, explicit_kcid=explicit_kcid)

        elif t == "PointRevised":
            p = ev.get("point") if isinstance(ev.get("point"), Mapping) else ev
            pid = p.get("id") or ev.get("id")
            if not isinstance(pid, str) or not pid or _is_suppressed("Point", pid, seq):
                continue
            if not _point_alive_at(pid, seq):
                continue
            explicit_kcid = explicit_type_ids(ev, ev.get("_skos_inferred")).get("kind")
            raw_kind = ev.get("pointKind")
            stated_kcid = ev.get("kindConceptId") or ev.get("kind_concept_id")
            kcid = _resolve_stated_or_raw_kind(stated_kcid, raw_kind, "point")
            _apply_kind_assignment("Point", pid, kcid, explicit_kcid=explicit_kcid)

        elif t == "PointsMerged":
            for mid in ev.get("merge_ids") or []:
                if isinstance(mid, str):
                    modeled_entities.discard(("Point", mid))
                    entity_kind_ids.pop(("Point", mid), None)
                    pinned_kinds.pop(("Point", mid), None)

        elif t == "EntityKindSet":
            elbl = ev.get("entity_label") or ev.get("entityLabel") or ev.get("label")
            eid = ev.get("entity_id") or ev.get("entityId") or ev.get("id") or ev.get("key")
            if not isinstance(elbl, str) or elbl not in SKOS_ENTITY_LABELS or not isinstance(eid, str) or not eid.strip():
                continue
            if elbl == "Source" and eid in source_url_to_id:
                eid = source_url_to_id[eid]
            elif elbl == "Event" and eid in event_id_aliases:
                eid = event_id_aliases[eid]
            if _is_suppressed(elbl, eid, seq) or (elbl, eid) not in modeled_entities:
                continue
            tids = explicit_type_ids(ev)
            explicit_kcid = tids.get("kind")
            raw_kind = (
                ev.get("kind") or ev.get("objectKind") or ev.get("subjectKind")
                or ev.get("pointKind") or ev.get("eventKind") or ev.get("sourceKind")
            )
            kcid = _resolve_stated_or_raw_kind(explicit_kcid, raw_kind, elbl.lower())
            _apply_kind_assignment(elbl, eid, kcid, explicit_kcid=explicit_kcid)
            if elbl == "Source":
                explicit_gcid = tids.get("genre")
                raw_genre = ev.get("genre") or ev.get("documentKind") or ev.get("document_kind")
                gcid = _resolve_stated_or_raw_kind(explicit_gcid, raw_genre, "document")
                _apply_genre_assignment(eid, gcid, explicit_gcid=explicit_gcid)

        elif t == "EntityMutated":
            op = ev.get("op")
            rid = ev.get("id")
            elbl = ev.get("label")
            if not isinstance(rid, str):
                continue
            if op == "delete":
                if isinstance(elbl, str) and elbl in SKOS_ENTITY_LABELS:
                    eid = (
                        source_url_to_id.get(rid, rid)
                        if elbl == "Source"
                        else (event_id_aliases.get(rid, rid) if elbl == "Event" else rid)
                    )
                    modeled_entities.discard((elbl, eid))
                    entity_kind_ids.pop((elbl, eid), None)
                    pinned_kinds.pop((elbl, eid), None)
                    if elbl == "Source":
                        source_genre_ids.pop(eid, None)
                        pinned_genres.pop(eid, None)
                        source_raw_kinds.pop(eid, None)
                        source_raw_genres.pop(eid, None)
                else:
                    for key in [k for k in modeled_entities if k[1] == rid]:
                        modeled_entities.discard(key)
                        entity_kind_ids.pop(key, None)
                        pinned_kinds.pop(key, None)
                        if key[0] == "Source":
                            source_genre_ids.pop(key[1], None)
                            pinned_genres.pop(key[1], None)
                            source_raw_kinds.pop(key[1], None)
                            source_raw_genres.pop(key[1], None)
                continue
            if (
                op not in _ENTITY_MUTATION_STATE_OPS
                or not isinstance(elbl, str)
                or elbl not in SKOS_ENTITY_LABELS
                or not isinstance(ev.get("state"), dict)
            ):
                continue
            eid = (
                source_url_to_id.get(rid, rid)
                if elbl == "Source"
                else (event_id_aliases.get(rid, rid) if elbl == "Event" else rid)
            )
            if _is_suppressed(elbl, eid, seq) or (elbl, eid) not in modeled_entities:
                continue
            state = dict(ev["state"])
            _normalize_type_ids(state)
            normalize_kind_aliases(state, clear_alias=True)
            if elbl == "Source":
                new_url = state.get("url")
                if isinstance(new_url, str) and new_url:
                    source_url_to_id[new_url] = eid
            _lk_prop, _lk_snake = {
                "Object": ("objectKind", "object_kind"),
                "Subject": ("subjectKind", "subject_kind"),
                "Point": ("pointKind", "point_kind"),
                "Event": ("eventKind", "event_kind"),
                "Source": ("sourceKind", "source_kind"),
            }.get(elbl, (None, None))
            _rk = (
                state.get(_lk_prop)
                if (_lk_prop and _lk_prop in state)
                else (state.get(_lk_snake) if (_lk_snake and _lk_snake in state) else None)
            )
            _existing_kcid = state.get("kindConceptId") or state.get("kind_concept_id")
            seed = ev.get("source_trust") if elbl == "Source" and op == "revise" else None
            if (
                seed is None
                and isinstance(_rk, str)
                and not (isinstance(_existing_kcid, str) and _existing_kcid.strip())
            ):
                _rk_cid = resolve_kind_concept_id(
                    _rk, entity_label=elbl, concept_cache=concept_cache, fallback_to_other=False,
                )
                if _rk_cid:
                    state["kindConceptId"] = _rk_cid
            if elbl == "Source":
                _existing_gcid = state.get("genreConceptId") or state.get("genre_concept_id")
                if ("documentKind" in state or "document_kind" in state) and not (
                    isinstance(_existing_gcid, str) and _existing_gcid.strip()
                ):
                    _dg = state.get("documentKind") or state.get("document_kind")
                    _dg_cid = (
                        resolve_kind_concept_id(
                            _dg, entity_label="Document", concept_cache=concept_cache, fallback_to_other=False,
                        )
                        if isinstance(_dg, str)
                        else None
                    )
                    if _dg_cid:
                        state["genreConceptId"] = _dg_cid
            explicit_pins = explicit_type_ids(ev["state"], ev.get("_skos_inferred"))
            _mut_kcid = state.get("kindConceptId") or state.get("kind_concept_id")
            _apply_kind_assignment(elbl, eid, _mut_kcid, explicit_kcid=explicit_pins.get("kind"))
            if elbl == "Source":
                if isinstance(_rk, str) and _rk.strip():
                    source_raw_kinds[eid] = _rk.strip()
                _mut_gcid = state.get("genreConceptId") or state.get("genre_concept_id")
                _apply_genre_assignment(eid, _mut_gcid, explicit_gcid=explicit_pins.get("genre"))
                _dg_val = state.get("documentKind") or state.get("document_kind")
                if isinstance(_dg_val, str):
                    source_raw_genres[eid] = _dg_val

    if journal_points:
        for pid, pprops in journal_points.items():
            if not isinstance(pid, str) or not pid:
                continue
            if ("Point", pid) not in modeled_entities:
                modeled_entities.add(("Point", pid))
                if isinstance(pprops, Mapping):
                    kcid = pprops.get("kindConceptId")
                    if isinstance(kcid, str) and kcid.strip():
                        entity_kind_ids[("Point", pid)] = kcid

    # Seed shipped Type Schemes when explicit Concept events reference shipped
    # IDs OR any surviving entity carries a resolved kind/genre Concept ID
    # (matching `ensure_graph_type_schemes_seeded(..., only_if_entities=True)`).
    # When no surviving entity carries a kind/genre Concept ID (e.g. legacy
    # kind-less fixtures or all-deleted journals), align with the graph's
    # seeded presence so both `apply()` and `rebuild_all()` read clean.
    has_surviving_typed_entities = bool(entity_kind_ids) or bool(source_genre_ids)
    optional_shipped_skos = (
        needs_shipped
        and not has_explicit_shipped_concept
        and not has_surviving_typed_entities
    )
    seed_shipped = needs_shipped and (
        has_explicit_shipped_concept
        or has_surviving_typed_entities
        or has_graph_skos_schemes
    )
    if seed_shipped:
        base_s, base_c, base_e = _shipped_skos_baseline()
        schemes = {k: dict(v) for k, v in base_s.items()}
        concepts = {
            k: {**v, "altLabels": list(v.get("altLabels", []))}
            for k, v in base_c.items()
        }
        edges = {k: dict(v) for k, v in base_e.items()}

    # Pass 2: Fold SKOS node mutations, ConceptSuperseded alt-label absorption +
    # edge repointing, ConceptLinked, Point.tags, EntityTagged, and EntityUntagged
    # in exact chronological journal order (matching live `apply()` / `recover_from_log()`).
    def _find_topic_concept_for_tag(norm_slug: str, raw_lower: str) -> str | None:
        candidates: list[tuple[int, int, str]] = []
        for cid_cand, c in concepts.items():
            if c.get("schemeId") != DEFAULT_TOPIC_SCHEME_ID:
                continue
            st = c.get("status") or "live"
            if st not in ("live", "draft", "superseded"):
                continue
            slug = str(c.get("slug") or "")
            pref = str(c.get("prefLabel") or "").lower()
            alts = {str(a).lower() for a in (c.get("altLabels") or ()) if isinstance(a, str)}
            if slug == norm_slug or pref in (norm_slug, raw_lower) or norm_slug in alts or raw_lower in alts:
                st_rank = 0 if st == "live" else (1 if st == "draft" else 2)
                slug_rank = 0 if slug == norm_slug else 1
                candidates.append((st_rank, slug_rank, cid_cand))
        if not candidates:
            return None
        candidates.sort()
        return _resolve_superseded_concept_id(concepts, candidates[0][2])

    def _fold_entity_tagged_ev(seq: int, ev: dict) -> bool:
        """Fold one ``EntityTagged``; False means DEFER (its Concept is not yet in
        the folded vocabulary — it is created LATER in the journal, the same
        forward-reference contract ``ConceptLinked`` gets)."""
        elbl = ev.get("entity_label") or ev.get("entityLabel")
        eid = ev.get("entity_id") or ev.get("entityId")
        cid = ev.get("concept_id") or ev.get("conceptId")
        if (
            not isinstance(elbl, str) or elbl not in TOPIC_ENTITY_LABELS
            or not isinstance(eid, str) or not _writable_id(eid)
            or not isinstance(cid, str) or not _writable_id(cid)
        ):
            return True
        if elbl == "Event" and eid in event_id_aliases:
            eid = event_id_aliases[eid]
        elif elbl == "Source" and eid in source_url_to_id:
            eid = source_url_to_id[eid]
        if not _is_suppressed(elbl, eid, seq) and (elbl, eid) not in modeled_entities:
            return True
        resolved_cid = _resolve_superseded_concept_id(concepts, cid)
        if resolved_cid not in concepts:
            return False
        edges[skos_edge_key("TAGGED", elbl, eid, "Concept", resolved_cid)] = {}
        # Reconcile speculative deterministic placeholder Concept minted by PointAdded/Revised.
        raw_labels = ev.get("tag_labels") or ev.get("tagLabels") or ev.get("tag_label") or ev.get("tagLabel")
        labels_list: list[str] = []
        if isinstance(raw_labels, str) and raw_labels.strip():
            labels_list = [raw_labels.strip()]
        elif isinstance(raw_labels, (list, tuple)):
            labels_list = [str(x).strip() for x in raw_labels if isinstance(x, str) and x.strip()]
        for lbl in labels_list:
            norm_lbl = normalize_tag_name(lbl)
            if not norm_lbl:
                continue
            det_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, norm_lbl)
            if not det_cid or det_cid == resolved_cid:
                continue
            det_c = concepts.get(det_cid)
            if not det_c:
                continue
            if (
                (det_c.get("origin") or "runtime") == "runtime"
                and (det_c.get("status") or "live") == "live"
                and not det_c.get("supersededBy")
                and not det_c.get("definition")
                and not det_c.get("scopeNote")
                and not det_c.get("altLabels")
                and not any(
                    ek.startswith(("BROADER:", "RELATED:", "EXACT_MATCH:"))
                    and (f":Concept:{det_cid}->" in ek or ek.endswith(f"->Concept:{det_cid}"))
                    for ek in edges
                )
            ):
                _det_edge_key = skos_edge_key(
                    "TAGGED", elbl, eid, "Concept", det_cid)
                if _det_edge_key in edges:
                    edges.pop(_det_edge_key, None)
                    still_tagged = any(
                        ek.startswith("TAGGED:")
                        and ek.endswith(f"->Concept:{det_cid}")
                        for ek in edges
                    )
                    if not still_tagged:
                        concepts.pop(det_cid, None)
        return True

    def _entity_tag_key(ev: dict) -> tuple | None:
        elbl = ev.get("entity_label") or ev.get("entityLabel")
        eid = ev.get("entity_id") or ev.get("entityId")
        if not (isinstance(elbl, str) and isinstance(eid, str)
                and _writable_id(eid)):
            return None
        if elbl == "Event" and eid in event_id_aliases:
            eid = event_id_aliases[eid]
        elif elbl == "Source" and eid in source_url_to_id:
            eid = source_url_to_id[eid]
        return (elbl, eid)

    def _fold_entity_untagged_ev(seq: int, ev: dict) -> None:
        elbl = ev.get("entity_label") or ev.get("entityLabel")
        eid = ev.get("entity_id") or ev.get("entityId")
        cid = ev.get("concept_id") or ev.get("conceptId")
        if (
            not isinstance(elbl, str) or elbl not in TOPIC_ENTITY_LABELS
            or not isinstance(eid, str) or not _writable_id(eid)
            or not isinstance(cid, str) or not _writable_id(cid)
        ):
            return
        if elbl == "Event" and eid in event_id_aliases:
            eid = event_id_aliases[eid]
        elif elbl == "Source" and eid in source_url_to_id:
            eid = source_url_to_id[eid]
        if _is_suppressed(elbl, eid, seq):
            return
        edges.pop(skos_edge_key("TAGGED", elbl, eid, "Concept", cid), None)

    # ONE seq-ordered deferred-op list for ConceptLinked + EntityTagged +
    # EntityUntagged, retried after the pass — the same single sorted list
    # recover_from_log / rebuild(log) use, so retry order cannot differ
    # across the replay engines.
    deferred_ops: list[tuple[int, str, object]] = []
    pending_tag_entities: set[tuple] = set()
    for seq, raw in enumerate(events):
        if not isinstance(raw, dict):
            continue
        ev = _norm(raw)
        t = ev.get("type")

        if t in ("ConceptSchemeUpserted", "ConceptCreated", "ConceptUpdated"):
            _apply_skos_concept_node_event(ev, schemes, concepts)
        elif t == "ConceptSuperseded":
            _apply_skos_concept_node_event(ev, schemes, concepts)
            _apply_skos_superseded_repoint(ev, concepts, edges)
        elif t == "ConceptLinked":
            _lsrc = ev.get("src_id") or ev.get("srcId") or ev.get("src")
            _ltgt = ev.get("tgt_id") or ev.get("tgtId") or ev.get("tgt")
            if (
                not isinstance(_lsrc, str) or _lsrc not in concepts
                or not isinstance(_ltgt, str) or _ltgt not in concepts
            ):
                deferred_ops.append((seq, "link", (raw, ev)))
            else:
                _apply_skos_concept_linked(raw, ev, concepts, edges)
        elif t == "PointsMerged":
            for _mid in ev.get("merge_ids") or []:
                if isinstance(_mid, str) and _mid:
                    _m_prefix = f"TAGGED:Point:{_mid}->Concept:"
                    for _ek in [k for k in edges
                                if k.startswith(_m_prefix)]:
                        edges.pop(_ek, None)
        elif t == "EntityMutated":
            if ev.get("op") == "delete":
                _d_id = ev.get("id")
                _d_lbl = ev.get("label")
                if isinstance(_d_id, str) and _d_id:
                    _d_labels = (
                        [_d_lbl] if isinstance(_d_lbl, str)
                        and _d_lbl in SKOS_ENTITY_LABELS
                        else list(SKOS_ENTITY_LABELS)
                    )
                    for _dl in _d_labels:
                        _d_prefix = f"TAGGED:{_dl}:{_d_id}->Concept:"
                        for _ek in [k for k in edges
                                    if k.startswith(_d_prefix)]:
                            edges.pop(_ek, None)
        elif t in (
            "PointAdded", "PointRevised", "PointPromoted",
            "OperatorAdded", "OperatorPromoted",
        ):
            p = ev.get("point") if isinstance(ev.get("point"), Mapping) else ev
            pid = p.get("id") or ev.get("id")
            if not isinstance(pid, str) or not pid:
                continue
            if not _point_alive_at(pid, seq):
                continue
            tag_payload = p if "tags" in p else ev
            wrote_tags, stated_tags = entities._stated_tags(tag_payload)
            tags_to_sync: list | None = None
            if wrote_tags and isinstance(stated_tags, (list, tuple)):
                # An explicit empty list is a CLEAR on any of these snapshot
                # events (the live writer syncs `tags or []` and deletes stale
                # TAGGED edges).
                tags_to_sync = list(stated_tags)
            elif t == "PointRevised" and "tags" in tag_payload and not tag_payload["tags"]:
                tags_to_sync = []
            if tags_to_sync is None:
                continue
            wanted_cids: set[str] = set()
            for tag in tags_to_sync:
                if not isinstance(tag, (str, int, float, bool)):
                    continue
                pref_label = str(tag).strip()
                norm_slug = normalize_tag_name(tag)
                if not pref_label or not norm_slug:
                    continue
                cid = _find_topic_concept_for_tag(norm_slug, pref_label.lower())
                if cid is None:
                    cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, norm_slug)
                    if DEFAULT_TOPIC_SCHEME_ID not in schemes:
                        schemes[DEFAULT_TOPIC_SCHEME_ID] = {
                            "id": DEFAULT_TOPIC_SCHEME_ID,
                            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                            "role": "topic",
                            "governanceMode": "open",
                            "title": "Topics",
                        }
                    if cid not in concepts:
                        concepts[cid] = {
                            "id": cid,
                            "schemeId": DEFAULT_TOPIC_SCHEME_ID,
                            "schemeRole": "topic",
                            "slug": norm_slug,
                            "prefLabel": pref_label,
                            "altLabels": [],
                            "status": "live",
                            "origin": "runtime",
                        }
                wanted_cids.add(cid)
                edges[skos_edge_key("TAGGED", "Point", pid, "Concept", cid)] = {}
            # Remove stale TAGGED edges on this Point not in wanted_cids (no Concept GC).
            prefix = f"TAGGED:Point:{pid}->Concept:"
            for ek in list(edges):
                if ek.startswith(prefix):
                    tgt_cid = ek[len(prefix):]
                    if tgt_cid not in wanted_cids:
                        edges.pop(ek, None)
            # A later snapshot's stated tags supersede earlier deferred
            # EntityTagged/Untagged ops for this Point (journal order).
            _pkey = ("Point", pid)
            if _pkey in pending_tag_entities:
                deferred_ops[:] = [
                    _d for _d in deferred_ops
                    if not (_d[1] != "link"
                            and _entity_tag_key(_d[2]) == _pkey)
                ]
                if not any(_d[1] != "link"
                           and _entity_tag_key(_d[2]) == _pkey
                           for _d in deferred_ops):
                    pending_tag_entities.discard(_pkey)
        elif t == "EntityTagged":
            _tag_key = _entity_tag_key(ev)
            if _tag_key is not None and _tag_key in pending_tag_entities:
                deferred_ops.append((seq, "tag", ev))
            elif not _fold_entity_tagged_ev(seq, ev):
                deferred_ops.append((seq, "tag", ev))
                if _tag_key is not None:
                    pending_tag_entities.add(_tag_key)
        elif t == "EntityUntagged":
            elbl = ev.get("entity_label") or ev.get("entityLabel")
            eid = ev.get("entity_id") or ev.get("entityId")
            cid = ev.get("concept_id") or ev.get("conceptId")
            if (
                not isinstance(elbl, str) or elbl not in TOPIC_ENTITY_LABELS
                or not isinstance(eid, str) or not _writable_id(eid)
                or not isinstance(cid, str) or not _writable_id(cid)
            ):
                continue
            _tag_key = _entity_tag_key(ev)
            if _tag_key is not None and _tag_key in pending_tag_entities:
                deferred_ops.append((seq, "untag", ev))
                continue
            _fold_entity_untagged_ev(seq, ev)

    # Forward-referenced / order-coupled ConceptLinked + EntityTagged +
    # EntityUntagged ops retry in ONE seq-ordered pass (matching
    # recover_from_log / rebuild(log) / rebuild_all's forward-reference
    # contract, #16499/#16580).
    for _dseq, _dkind, _dobj in sorted(deferred_ops, key=lambda item: item[0]):
        if _dkind == "link":
            _lpair: tuple[Any, Any] = _dobj
            _apply_skos_concept_linked(_lpair[0], _lpair[1], concepts, edges)
        elif _dkind == "tag":
            _d_key = _entity_tag_key(_dobj)
            if _d_key is not None and _d_key not in modeled_entities:
                continue
            _fold_entity_tagged_ev(_dseq, _dobj)
        else:
            _fold_entity_untagged_ev(_dseq, _dobj)

    # Materialize HAS_KIND and HAS_GENRE for surviving modeled entities whose
    # target Concept exists in the final folded vocabulary.
    for (elbl, eid), kcid in entity_kind_ids.items():
        if (elbl, eid) in modeled_entities and kcid in concepts:
            edges[skos_edge_key("HAS_KIND", elbl, eid, "Concept", kcid)] = {}
    for sid, gcid in source_genre_ids.items():
        if ("Source", sid) in modeled_entities and gcid in concepts:
            edges[skos_edge_key("HAS_GENRE", "Source", sid, "Concept", gcid)] = {}
    return {
        "schemes": schemes,
        "concepts": concepts,
        "edges": edges,
        "optional_shipped_skos": optional_shipped_skos,
    }, modeled_entities


def _graph_skos_view(projection) -> dict[str, dict[str, dict]]:
    """Read live SKOS ``:ConceptScheme``, ``:Concept``, and taxonomy edges from *projection* (#16503).

    Duplicate ids/edges and keyless rows are recorded under ``duplicates`` /
    ``keyless`` rather than silently collapsed (a dict key overwrite would hide
    an extra graph node or edge and turn the SKOS check into a false PASS).
    """
    schemes: dict[str, dict] = {}
    concepts: dict[str, dict] = {}
    edges: dict[str, dict] = {}
    duplicates: list[dict] = []
    keyless: list[dict] = []

    scheme_rows = projection.query(
        "MATCH (s:ConceptScheme) RETURN properties(s)"
    ).result_set or []
    for row in scheme_rows:
        if not row or not isinstance(row[0], Mapping):
            keyless.append({"kind": "ConceptScheme"})
            continue
        props = canonical_concept_scheme_props(row[0])
        sid = props.get("id")
        if not (isinstance(sid, str) and sid):
            keyless.append({"kind": "ConceptScheme"})
            continue
        if sid in schemes:
            duplicates.append({"kind": "ConceptScheme", "id": sid})
        schemes[sid] = props

    scheme_roles = {sid: str(s.get("role") or "topic") for sid, s in schemes.items()}
    concept_rows = projection.query(
        "MATCH (c:Concept) RETURN properties(c)"
    ).result_set or []
    for row in concept_rows:
        if not row or not isinstance(row[0], Mapping):
            keyless.append({"kind": "Concept"})
            continue
        props = canonical_concept_props(row[0], scheme_roles=scheme_roles)
        cid = props.get("id")
        if not (isinstance(cid, str) and cid):
            keyless.append({"kind": "Concept"})
            continue
        if cid in concepts:
            duplicates.append({"kind": "Concept", "id": cid})
        concepts[cid] = props

    edge_rows = projection.query(
        "MATCH (a)-[r:TAGGED|HAS_KIND|HAS_GENRE|BROADER|RELATED|EXACT_MATCH]->(b:Concept) "
        "WHERE a:Concept OR a:Point OR a:Object OR a:Subject OR a:Event OR a:Source "
        "RETURN labels(a), a.id, a.eventId, type(r), properties(r), b.id"
    ).result_set or []
    for row in edge_rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            keyless.append({"kind": "edge"})
            continue
        a_labels, a_id, a_event_id, rel_type, r_props, b_id = row[:6]
        if (
            not isinstance(a_labels, (list, tuple))
            or not isinstance(rel_type, str)
            or rel_type not in SKOS_TAXONOMY_REL_TYPES
            or not isinstance(b_id, str)
            or not b_id
        ):
            keyless.append({"kind": "edge"})
            continue
        emitted = False
        for src_label in a_labels:
            if not isinstance(src_label, str):
                continue
            if rel_type in SKOS_CONCEPT_CONCEPT_REL_TYPES:
                if src_label != "Concept":
                    continue
            elif rel_type == "HAS_GENRE":
                if src_label != "Source":
                    continue
            elif src_label not in SKOS_ENTITY_LABELS:
                continue
            src_key = a_id if isinstance(a_id, str) and a_id else (
                a_event_id if src_label == "Event" and isinstance(a_event_id, str) and a_event_id
                else None
            )
            if not src_key:
                continue
            emitted = True
            ek = skos_edge_key(rel_type, src_label, src_key, "Concept", b_id)
            if ek in edges:
                duplicates.append({"kind": "edge", "key": ek})
            edges[ek] = canonical_skos_edge_props(
                rel_type, r_props if isinstance(r_props, Mapping) else None,
            )
        if not emitted:
            keyless.append({"kind": "edge"})

    return {
        "schemes": schemes,
        "concepts": concepts,
        "edges": edges,
        "duplicates": duplicates,
        "keyless": keyless,
    }


def _compare_skos(
    journal_skos: Mapping[str, Mapping[str, dict]],
    graph_skos: Mapping[str, Mapping[str, dict]],
    modeled_entities: set[tuple[str, str]],
) -> tuple[list[dict], int]:
    """Compare folded SKOS schemes, concepts, and taxonomy edges against the graph (#16503)."""
    mismatches: list[dict] = []
    count = 0

    def _record(entry: dict) -> None:
        nonlocal count
        count += 1
        if len(mismatches) < _MAX_DIVERGENT_POINTS:
            mismatches.append(entry)

    for entry in graph_skos.get("keyless") or ():
        _record({**entry, "field": "keyless",
                 "expected": "addressable-id", "found": "keyless-in-graph"})
    for entry in graph_skos.get("duplicates") or ():
        _record({**entry, "field": "duplicate",
                 "expected": "unique", "found": "duplicate-in-graph"})

    for kind, bucket in (("ConceptScheme", "schemes"), ("Concept", "concepts")):
        j_map = journal_skos.get(bucket, {})
        g_map = graph_skos.get(bucket, {})
        for nid in sorted(set(j_map) | set(g_map)):
            jv = j_map.get(nid)
            gv = g_map.get(nid)
            if jv is None:
                _record({
                    "kind": kind, "id": nid, "field": "presence",
                    "expected": "absent-from-journal", "found": "present-in-graph",
                })
                continue
            if gv is None:
                _record({
                    "kind": kind, "id": nid, "field": "presence",
                    "expected": "present-in-journal", "found": "absent-from-graph",
                })
                continue
            diff_fields = [
                f for f in sorted(set(jv) | set(gv))
                if not _values_equal(jv.get(f), gv.get(f)) or (f in jv) != (f in gv)
            ]
            if diff_fields:
                _record({
                    "kind": kind, "id": nid, "fields": diff_fields,
                    "expected": {f: jv.get(f) for f in diff_fields},
                    "found": {f: gv.get(f) for f in diff_fields},
                })

    j_edges = journal_skos.get("edges", {})
    g_edges = graph_skos.get("edges", {})
    for ek in sorted(set(j_edges) | set(g_edges)):
        jv = j_edges.get(ek)
        gv = g_edges.get(ek)
        if jv is None:
            parsed = _skos_edge_src_tgt(ek)
            # Implicitly-minted entities not modeled by the journal (e.g., an
            # `extractedFrom` Source minted with a random ULID at projection time)
            # carry HAS_KIND/HAS_GENRE in the graph that cannot be predicted by ID;
            # those edges still enter `_graph_fingerprint` (`db_hash`).
            if (
                parsed is not None
                and parsed[0] in ("HAS_KIND", "HAS_GENRE")
                and (parsed[1], parsed[2]) not in modeled_entities
            ):
                continue
            _record({
                "kind": "edge", "key": ek, "field": "presence",
                "expected": "absent-from-journal", "found": "present-in-graph",
            })
            continue
        if gv is None:
            _record({
                "kind": "edge", "key": ek, "field": "presence",
                "expected": "present-in-journal", "found": "absent-from-graph",
            })
            continue
        if jv != gv:
            _record({
                "kind": "edge", "key": ek, "field": "props",
                "expected": jv, "found": gv,
            })

    return mismatches, count


def check_consistency(log_path: str, projection, *,
                      record_state: bool = True) -> dict:
    """Fold the event log and compare the projection against `replay(journal)`.

    projection must have .query(cypher) returning an object with .result_set.

    Returns the original keys {ok, log_points, db_points, delta} — so existing
    callers (the `check-consistency` CLI, tests) keep working — plus the #5011
    content verdict:

      db_hash                           — canonical GRAPH digest (the recorded
                                          baseline; a pure function of the graph)
      hash_match                        — graph == replay(journal), field-aware
      divergence                        — None | "content" | "lag" |
                                          "unrecorded-mutation" | "non-folded"
      divergent_points                  — per-id field diagnosis (capped at
                                          `_MAX_DIVERGENT_POINTS`)
      divergent_point_count             — the true number of diverged ids
      divergent_entities                — per-entity (label, id) diagnosis for
                                          the non-Point leg (#3585)
      divergent_entity_count            — non-Point divergences
      non_folded_events                 — the R8 set, as strings (#3585)
      non_folded_count / non_folded_refused_count
                                        — size of the set / the failing subset
      watermark / journal_events / watermark_lag — the per-projection seq
      adopted                           — True on the FIRST healthy run against
                                          a pre-existing graph (never "diverged")
      state_error                       — a recorded baseline that exists but
                                          cannot be trusted (distinct from
                                          "never baselined"); reported, never
                                          treated as a divergence
      state_superseded_format           — the format of a WELL-FORMED
                                          predecessor baseline this run
                                          OBSERVED (#8268/#7936); version skew,
                                          not corruption — so it is NOT a
                                          divergence and NOT a state_error.
                                          The migration is APPLIED only when
                                          `state_recorded` is True: a read-only
                                          or non-healthy run reports the
                                          predecessor and leaves the
                                          re-baseline to the next recording run
      excluded_fields                   — {key: reason} for every field the
                                          comparison did NOT decide but saw
      one_sided_fields                  — {key: reason} for a field present on
                                          only one side, where the writer's
                                          treatment makes that legitimate
      uncarried_journal_fields          — journal content the projection drops
      embedding_compared                — vectors actually compared
      action                            — the defined action on a mismatch

    The check is READ-ONLY apart from recording the watermark/baseline, and it
    only records when the run is already healthy. Repair is the existing
    guarded path (`recover_from_log`) and stays the caller's decision — never a
    silent auto-wipe.
    """
    from .log import EventLog

    log = EventLog(log_path)
    events = log.read_all()
    # #3585 (R9): the reference fold runs inside the non-folded collector. A
    # non-object the fold could not resolve makes BOTH sides of the content
    # comparison equally incomplete, so the comparison alone would pass
    # vacuously — the collected set is what makes that a failure.
    with collect_non_folded() as _nf_entries:
        # #10203 P1: the fold also reports, per point, the alias tokens each
        # applied content edit RETRACTS from the node while the record keeps
        # them (the record journals no derived `search_keys`). Both sides of the
        # comparison then canonicalise them away — see
        # `strip_identifier_aliases(extra=…)`.
        retracted: dict[str, set[str]] = {}
        derived_kcid_ids: set[str] = set()
        journal_by_id = _fold_journal(
            events, retracted_out=retracted, derived_kcid_ids=derived_kcid_ids,
        )
        # #3585 review: the ENTITY reference fold belongs inside the collector
        # too — a fold that cannot resolve an entity is the same class of event,
        # and outside the block its `record_non_folded` calls would be no-ops.
        journal_entities, entity_deleted, entity_ambiguous = (
            _fold_journal_entities(events))
        journal_direct_edges = _fold_journal_direct_edges(events)
    non_folded = list(_nf_entries)
    non_folded_refused = refused_events(non_folded)

    # #7936: the non-Point BELIEF leg. `_fold_journal` above is the point-only
    # index and `_fold_journal_entities` models the entity LIFECYCLE (creation /
    # rename / collapse / supersede) but folds no belief, so before this the
    # whole check was blind to a belief on a `:Subject`/`:Object`/`:Event`.
    # ONE authority folds it — `projection.fold_with_entities`, through the very
    # `_apply_belief_props` the Point arm uses — and the result is merged onto
    # the records `_compare_entities` already reads (a record the entity fold
    # does not model is NOT invented here: presence stays the entity fold's
    # question). Called OUTSIDE the non-folded collector on purpose: this walk
    # visits every record, so an unknown/unimplemented type would be recorded a
    # SECOND time and the diagnostic's own count would double.
    for _key, _belief in fold_with_entities(events)[1].items():
        _rec = journal_entities.get(_key)
        if isinstance(_rec, dict):
            _rec.update(_belief)

    # The COUNT is read from the graph directly, NOT from the index's Point
    # slice. The slice is keyed by `id`, so two Point nodes sharing an id (or a
    # node whose id is not a string) would COLLAPSE and the size check would
    # pass while the graph holds more nodes than the journal — a fail-open. The
    # comparison and the digest use the index; the count does not.
    #
    # ⛔ #7936 CLOSED (content leg): the non-Point BELIEF blind spot is removed.
    # The entity leg (`_fold_journal_entities` + `_compare_entities`) folds and
    # compares the belief properties (`_ENTITY_BELIEF_FIELDS`) on every
    # `:Subject`/`:Object`/`:Event`, so a wrong, stale or lost belief there is a
    # `divergence="content"` instead of `ok=True`. Measured before/after on the
    # shape `rebuild_all` had just produced (`hash_match=True`): corrupting the
    # Event's `confidence` read `ok=True, divergence=None`; it now reports
    # `ok=False, divergence="content"` with the `confidence` field named.
    # Pinned by `tests/test_7853_confidence_label_propagation.py::
    # test_content_comparison_sees_a_non_point_belief_divergence` (the inverted
    # form of the gap pin that used to assert the blind spot).
    #
    # ⛔ #7936 CLOSED (baseline leg): the `(label, id)` re-key landed.
    # `_graph_view` is now ONE index over every reference-fold label and
    # `db_hash` folds ALL of it (`_graph_fingerprint`), so a graph-only
    # `:Object`/`:Subject`/`:Event` node — or a belief/status write on one with
    # no journal record — moves the baseline and is reported as
    # `unrecorded-mutation`, exactly as the same mutation on a `:Point` always
    # was. Before it, `db_hash` was Point-only and `_compare_views` never saw a
    # non-Point id, so the mutation was INVISIBLE (`ok=True, divergence=None`).
    # The digest widening moves `content_hash` for every existing baseline,
    # which is why `_PROJECTION_STATE_FORMAT` is 3: a v2 predecessor is a KNOWN
    # predecessor (#8268/#8644) that the next healthy recording run MIGRATES,
    # so no deployment is stranded and none is told to hunt an unjournalled
    # writer that does not exist.
    #
    # STILL OPEN on #7936 (stated, not implied): `log_points` / `db_points` /
    # `_compare_views` remain the POINT leg — they are the Point SLICE of this
    # same index, and the non-Point content question is decided by the entity
    # leg (`_compare_entities`), not by a re-keyed `_compare_views`. Unifying
    # the two folds into one `(label, id)` fold and one field-aware comparison
    # is the remaining step: it is not needed for either leg's correctness
    # today (presence + beliefs on the entity labels are covered by the entity
    # leg, and graph-only moves by the digest), and re-keying
    # `log_points`/`db_points` would change a published verdict field's
    # MEANING (the count of POINTS), which is a separate decision.
    count_rows = projection.query("MATCH (n:Point) RETURN count(n)").result_set
    db_count = 0
    if count_rows and len(count_rows[0]) > 0:
        raw = count_rows[0][0]
        if isinstance(raw, int):
            db_count = raw

    # THE one graph index (#7936): every label the reference fold models, keyed
    # `(label, id)`. Both consumers below are SLICES of it — the Point one for
    # the field-aware comparison, the whole thing for the baseline — so the two
    # cannot read different graphs.
    graph_view = _graph_view(projection)
    graph_by_id = {nid: props for (label, nid), props in graph_view.items()
                   if label == "Point"}
    graph_skos = _graph_skos_view(projection)

    log_count = len(journal_by_id)
    uncarried = _uncarried(journal_by_id)
    (mismatches, divergent_count, compared_embeddings, excluded_seen,
     one_sided_seen) = _compare_views(journal_by_id, graph_by_id, uncarried,
                                      projection, retracted,
                                      derived_kcid_ids=derived_kcid_ids)
    counts_ok = log_count == db_count
    # #16503: SKOS ConceptScheme, Concept, and taxonomy edges leg.
    from tortoise.skos_kind_resolver import CORE_OBJECT_TYPES_SCHEME, SCHEME_IDS

    has_shipped_type_schemes = (
        SCHEME_IDS[CORE_OBJECT_TYPES_SCHEME] in graph_skos.get("schemes", {})
    )
    journal_skos, modeled_skos_entities = _fold_journal_skos(
        events,
        journal_points=journal_by_id,
        journal_entities=journal_entities,
        has_graph_skos_schemes=has_shipped_type_schemes,
    )
    # #15783: a pre-#15783 graph node may carry a raw `pointKind` with no
    # stored `kindConceptId` / `HAS_KIND` edge. `_compare_views` already treats
    # the journal's derived `kindConceptId` as a legal one-sided field for
    # those nodes; drop the matching derived HAS_KIND expectation here so the
    # SKOS leg applies the same exclusion instead of reporting a false
    # divergence.
    if derived_kcid_ids:
        graph_edges = graph_skos.get("edges", {})
        for _pid in derived_kcid_ids:
            _gprops = graph_by_id.get(_pid)
            if not isinstance(_gprops, Mapping) or _gprops.get("kindConceptId"):
                continue
            _prefix = f"HAS_KIND:Point:{_pid}->Concept:"
            if any(_ek.startswith(_prefix) for _ek in graph_edges):
                continue
            for _ek in [_k for _k in journal_skos.get("edges", {}) if _k.startswith(_prefix)]:
                journal_skos["edges"].pop(_ek, None)
    skos_mismatches, skos_divergent_count = _compare_skos(
        journal_skos, graph_skos, modeled_skos_entities,
    )
    skos_ok = not skos_mismatches
    hash_ok = (not mismatches) and skos_ok
    # #3585: the non-Point leg. `_fold_journal`/`_compare_views` above are
    # Point-only, so an Object/Subject burial would be invisible; this compares
    # the journal's entity reference against the graph's entity nodes.
    graph_entities, _graph_entity_names = _entities_from_view(graph_view)
    entity_mismatches, entity_divergent_count, entity_ambiguous_excluded = (
        _compare_entities(journal_entities, graph_entities,
                          entity_deleted, entity_ambiguous))
    entities_ok = not entity_mismatches
    # `db_hash` is a pure function of the GRAPH — the fields the verdict covers
    # PLUS the embedding and SKOS taxonomy state, so a vector-only or SKOS-only
    # rewrite of an otherwise-identical graph still moves the baseline (and so
    # cannot hide under `hash_match`).
    # Being graph-only, it is storable and comparable across runs; the verdict
    # itself is the field-aware comparison above, never a digest equality.
    _base_s, _base_c, _base_e = _shipped_skos_baseline()

    def _only_shipped_baseline(gmap: Mapping, base: Mapping) -> bool:
        return all(k in base and base[k] == v for k, v in (gmap or {}).items())

    _graph_optional_shipped = (
        _only_shipped_baseline(graph_skos.get("schemes") or {}, _base_s)
        and _only_shipped_baseline(graph_skos.get("concepts") or {}, _base_c)
        and _only_shipped_baseline(graph_skos.get("edges") or {}, _base_e)
    )
    db_hash = _digest(_graph_fingerprint(
        graph_view, uncarried, retracted,
        skos_view=graph_skos,
        optional_shipped_skos=_graph_optional_shipped,
    ))

    stored, state_error, state_superseded_format = (
        read_projection_state_detail(log_path))
    # #8268/#7936: a WELL-FORMED predecessor format is version skew, not
    # corruption — so it must NOT keep reading as `state_error`. The gate below
    # (`state_recorded = ... and state_error is None`) is what made the
    # migration unreachable: a predecessor sidecar raised the error on EVERY
    # run, so the re-record was refused for ever and the baseline half stayed
    # INERT. Clearing the error here lets THIS healthy run re-baseline at the
    # current format, and `state_superseded_format` on the verdict reports what
    # was migrated. The MALFORMED/tampered case still sets `state_error`, so
    # "never overwrite a baseline we could not read" is unchanged where the
    # state is evidence rather than skew.
    if state_superseded_format is not None:
        state_error = None
    # Both halves of the invariant are checked. The field-aware comparison
    # catches a graph that disagrees with the journal; the BASELINE catches a
    # graph that moved while the journal did NOT — the case the field-aware
    # comparison cannot see, because every field it would have checked is
    # deliberately excluded (an embedding the journal side lacks, an
    # operator-only key, a one-sided parity field) at the moment it matters.
    # Without this, such a mutation left `hash_match` True and was silently
    # re-baselined by the very next run.
    journal_moved = stored is None or stored.get("last_applied_seq") != len(events)
    graph_moved = stored is not None and stored.get("content_hash") != db_hash
    unrecorded_mutation = graph_moved and not journal_moved

    divergence = None
    if non_folded_refused:
        # #3585 (R9): an event the reference fold could not resolve makes the
        # content comparison vacuously incomplete on BOTH sides. This is the
        # first-class failure R9 exists for — it outranks the content classes.
        divergence = "non-folded"
    elif not counts_ok or not hash_ok or unrecorded_mutation or not entities_ok or not skos_ok:
        # Divergence, classified by WHICH side moved since the baseline. Each
        # cause names a different root cause:
        #   journal moved, graph did not → the projection is behind (a dropped
        #     projection write) — "lag".
        #   journal still, graph moved → a write that bypassed the journal
        #     (the #4240 class).
        #   both moved but disagree → a wrong/partial fold.
        if stored is None:
            divergence = "content"
        elif unrecorded_mutation:
            divergence = "unrecorded-mutation"
        elif journal_moved and not graph_moved:
            divergence = "lag"
        else:
            divergence = "content"

    ok = divergence is None
    # Adoption is a property of the RUN, not of whether we were allowed to write
    # the baseline: a read-only probe against a pre-existing graph is still the
    # first healthy sighting of it.
    # A MIGRATED predecessor is a re-baseline of a graph we already knew about,
    # not a first sighting — so it is not "adopted" (`adopted` stays the
    # first-healthy-run signal); `state_superseded_format` names it instead.
    adopted = ok and stored is None and state_superseded_format is None
    state_recorded = False
    if ok and record_state and state_error is None:
        # Never overwrite a baseline we could not read: recording over a
        # malformed/untrusted state would destroy the only evidence of what the
        # graph looked like before, and adopt silently on the next run.
        state_recorded = record_projection_state(
            log_path, last_applied_seq=len(events), content_hash=db_hash)

    # The reported watermark is the POST-RUN truth: whenever this healthy run
    # recorded the baseline, it advanced to (or was created at) this journal's
    # length.
    watermark = stored.get("last_applied_seq") if stored else None
    if state_recorded:
        watermark = len(events)
    watermark_lag = (len(events) - watermark) if watermark is not None else None

    action = {
        "content": ("derived != replay(journal): reconcile by replaying the "
                    "journal through the guarded repair (recover_from_log / "
                    "`tortoise rebuild`) — the check itself never wipes"),
        "lag": ("the journal advanced and the projection did not: re-apply "
                "the missing events (or guarded replay) — do NOT wipe"),
        "unrecorded-mutation": ("a graph write moved the projection without "
                               "advancing the journal (#4240 class): find the "
                               "unjournalled writer. A REPAIR/rebuild that "
                               "landed without a check reaches this branch "
                               "too (the baseline is not cleared by a wipe, "
                               "and this lane may not edit the rebuild path), "
                               "so confirm no unjournalled writer exists "
                               "before re-baselining"),
        "non-folded": ("the journal contains event(s) the reference fold "
                       "could not resolve to exactly one node, so both "
                       "projections are equally incomplete (R8/#3585) and "
                       # ⛔ NOT "the loss" (#10211 review round 7): a refused
                       # set that is SOLELY the no-address shape lost nothing
                       # observable — the record names no target at all — so a
                       # loss verdict would be the same unprovable claim the
                       # receipt dropped. Scoped to the incompleteness, which
                       # is true of every refused set.
                       "re-baselining would bake in the incompleteness: "
                       # #10204/#10183: the SAME remedy home the raised error
                       # uses, so one record cannot get contradictory
                       # instructions from the two surfaces. A refusal whose
                       # only record carries no address does NOT
                       # prescribe a journal reconciliation that cannot apply.
                       + refusal_remedy(non_folded_refused)),
    }.get(divergence)

    return {
        "ok": ok,
        "log_points": log_count,
        "db_points": db_count,
        "delta": log_count - db_count,
        # ── #5011 content verdict ──────────────────────────────────────
        "db_hash": db_hash,
        "hash_match": hash_ok,
        "divergence": divergence,
        "divergent_points": mismatches,
        "divergent_point_count": divergent_count,
        # ── #3585 non-Point leg + the non-folded set (R8/R9) ───────────
        "divergent_entities": entity_mismatches,
        "divergent_entity_count": entity_divergent_count,
        # ── #16503 SKOS ConceptScheme / Concept / taxonomy edges leg ───
        "skos_ok": skos_ok,
        "divergent_skos": skos_mismatches,
        "divergent_skos_count": skos_divergent_count,
        # #17536: the folded reference edge set size (same kernel as snapshot
        # and rebuild — additive observability field).
        "journal_folded_edges": len(journal_direct_edges.edges),
        # #3585 review: the bounds are REPORTED, not silent. `…ambiguous` names
        # the Objects the ambiguity rule excluded (so `ok` states what it did
        # not compare), and `…bounds` states the direction and the compared
        # field set.
        "entity_parity_ambiguous": [
            {"label": lbl, "id": iid, "name": nm}
            for lbl, iid, nm in entity_ambiguous_excluded],
        "entity_parity_ambiguous_count": len(entity_ambiguous_excluded),
        "entity_parity_bounds": {
            "direction": "journal->graph",
            "status_compared": sorted(_STATUS_COMPARED_LABELS),
            # #7936: the non-Point belief leg. `fields` are the properties
            # compared on every reference-fold label. `baseline_digest_covers`
            # names what the BASELINE sees; the bound below names what NEITHER
            # half decides, so the check states its own blind spots instead of
            # implying a coverage it does not have.
            "belief_compared": list(_ENTITY_BELIEF_FIELDS),
            # #7936: the `(label, id)` re-key. The digest is no longer
            # Point-only, so a graph-only non-Point node (or a belief/status
            # write on one) MOVES it and is reported as `unrecorded-mutation`.
            # #8859 follow-up review P2 (fail-open-drift): the label list is
            # emitted from `_GRAPH_VIEW_LABELS`, never re-listed here. The
            # literal this replaced (`Point/Object/Subject/Event`) was a SECOND
            # home for the set: a new `projection._ENTITY_CREATION_EVENT_LABEL`
            # row widened the query and the digest while this bound kept naming
            # the old four — so an operator was told the digest does not cover
            # the new label and could dismiss a genuine `unrecorded-mutation` on
            # it as out of scope. That is the false-GREEN #7936 exists to close.
            "baseline_digest_covers": (
                "(label, id) over "
                + "/".join(_GRAPH_VIEW_LABELS)
                + ": the Point "
                "content fields plus, per entity, `status` and "
                "`belief_compared` (graph-only, so a moved entity node moves "
                "the baseline). `status` is covered on EVERY label here, and "
                "since #15147 that INCLUDES Event — the comparison decides it "
                "too (`status_compared`), so an Event `status` write is caught "
                "by both legs rather than only by the baseline"),
            "baseline_digest_does_not_cover": (
                "non-Point fields outside `belief_compared`+`status` (e.g. a "
                "graph-only `name`/`eventKind` edit with no id change), "
                "the Source/url-keyed labels the reference fold does not "
                "model, nodes with no identity property at all (no "
                "`_ENTITY_ID_PROP` entry, or the property absent or not a "
                "string — `_graph_view_key` drops the node, so it stays "
                "invisible; raw-writer only), and — the one `(label, id)` key "
                "that can hold TWO distinct nodes — a legacy `eventId`-only "
                "Event whose `eventId` is also another Event's `id`: one node "
                "wins the key deterministically (the `id`-keyed one) and the "
                "other is not in the digest (#8879 / #15734)"),
            "point_counts_cover": (
                "the POINT leg only: `log_points`/`db_points` remain point "
                "counts (a graph-only non-Point node is caught by the "
                "baseline digest, not by this count)"),
            # #8859 follow-up review round 2 (P3): all three emitted from their homes,
            # never re-typed. Same bytes today; the point is that a widening which
            # moves the DECISION also moves what the verdict SAYS it decided.
            "name_keyed": sorted(_NAME_MERGE_LABELS),
            "identity": {
                label: ("name" if label in _NAME_MERGE_LABELS
                        else _ENTITY_ID_PROP[label])
                for label, _ in _ENTITY_PARITY
            },
        },
        # #5285 (DEFECT 3): the COUNT (`non_folded_count` below) is
        # authoritative; this list is a bounded SAMPLE. An unrecognised-type
        # journal (the mixed-version case) would otherwise format O(n) strings
        # into the verdict payload; the cap matches the sibling diagnostic
        # lists (`_MAX_DIVERGENT_POINTS`).
        "non_folded_events": [str(e) for e in non_folded[:_MAX_DIVERGENT_POINTS]],
        "non_folded_count": len(non_folded),
        "non_folded_refused_count": len(non_folded_refused),
        "watermark": watermark,
        "journal_events": len(events),
        "watermark_lag": watermark_lag,
        "adopted": adopted,
        "state_recorded": state_recorded,
        "state_error": state_error,
        # #8268/#7936: the format of a WELL-FORMED predecessor baseline this
        # run OBSERVED (None when there was none). `state_recorded` says whether
        # the migration was APPLIED (a read-only run, or a non-healthy run —
        # `state_recorded` is gated on `ok` — reports the predecessor and leaves
        # the re-baseline to the next recording healthy run). Distinct from
        # `state_error`, which now only ever names an UNTRUSTED
        # (malformed/tampered/unknown-format) sidecar.
        "state_superseded_format": state_superseded_format,
        "excluded_fields": excluded_seen,
        "one_sided_fields": one_sided_seen,
        "uncarried_journal_fields": sorted(
            {k for per_point in uncarried.values() for k in per_point}),
        "embedding_compared": compared_embeddings,
        "action": action,
    }


def _corrupt_skip_note(n: int) -> str:
    """The one sentence that reports a replay which salvaged over damage (#5612).

    ONE home for the wording on the two routes a replay reaches a RESULT
    (the ordinary replay and the pending pre-wipe snapshot); the refusal route
    names the same count in its own bracket form, because its sentence is
    about the refusal rather than about the graph. A salvaged replay reported
    as clean on either result route is the silent partial loss this clause
    exists to prevent, and one home is what keeps the two from drifting. It is
    a pure function so the sentence is pinned without a live store.
    """
    if not n:
        return ""
    lost = ("the record it carried is" if n == 1
            else "the records they carried are")
    return (f" ({n} corrupt mid-file line(s) SKIPPED — {lost} NOT in this "
            f"graph, #5612)")


@tolerates_altered_numbers
def recover_from_log(events_dir: str, projection) -> dict:
    """Rebuild a projection from a JSONL event-log dir when its graph was lost.

    Corruption recovery (#428): the projection is a derived view rebuilt from
    the domain event log (the reconstruction source — not the durability
    authority; see docs/durability-posture.md). An embedded DB that answers
    0 nodes while its adjacent JSONL log has events was lost — redislite
    starts fresh when its RDB is corrupt, an interrupted restore left an
    empty graph, or the DB was deleted out from under the log. Rebuild =
    wipe + full replay.

    Safety (mirrors migrate_db's 3-way discriminator):
      - Only rebuilds when db has 0 total nodes and the log has > 0 events
        (the "lost DB" case). Partial divergence (0 < db < log) is left
        alone — the graph may hold SDK-created points that never appear in
        the log; a rebuild would destroy them. db >= log is healthy (the log
        is append-only).
      - Only rebuilds from an UNambiguous log: exactly one adjacent .jsonl.
        Multiple logs could be mid-restore artifacts (backup copy + live
        log); auto-rebuilding the wrong one loses data, so we refuse.
      - Replays faithfully via projection.apply() (same path as restore) —
        NOT rebuild_all, whose replay chain is a different two-pass
        implementation. A lossy rebuild is worse than no recovery for a
        transparent path.
      - EXCEPTION (#2943): for the 0-node case this function handles, a
        durable pre-wipe snapshot sidecar (a previous rebuild_all was
        interrupted after its wipe) routes recovery through
        projection.rebuild_all instead, because that is the only path that
        re-merges graph-only Points / :Batch markers — the apply()-only
        replay cannot restore them (the JSONL has no event for them by
        definition). This is CONTINUOUS with the interrupted run rather than
        a substitution: a sidecar is written only by a rebuild_all that was
        in flight for this very directory, so completing it with rebuild_all
        reproduces exactly the replay the operator asked for. (A sidecar can
        also outlive a COMPLETED rebuild if its retirement could not be
        written; it is then entry-less, `_load_prewipe_snapshot` reports it
        as absent, and this route does not fire — see
        `_clear_prewipe_snapshot`.) Either way the #428 single-log
        discriminator still governs the route (it is a destructive
        wipe+replay, so an ambiguous log set is still refused), and the
        db_count > 0 early return above is unchanged: a PARTIALLY replayed
        graph keeps its sidecar (nothing is lost) for a later explicit
        rebuild — this function never rebuilds a non-empty graph.
      - Query/log failures are caught and reported in the result, never
        raised — the caller decides fail-loud policy. A torn trailing line
        (crash mid-append) is skipped when its loss is the data-LOSS
        direction the tolerance was written for; when the dropped record is a
        removal/terminal one, dropping it would RESURRECT the state it
        removed, so the replay is refused before any event is applied
        (#3316). Mid-file damage is treated the same way: the read SALVAGES it
        (#5612 — skipped, counted, logged) and the #3316 classifier refuses the
        replay when the loss could revive removed state; a loss in the
        data-LOSS direction replays and is REPORTED. The count is named on
        every route. The ONE deliberate exception is
        a PROGRAMMING error in this engine's own wiring: if the projection's
        ``apply_journal_point_restamp`` cannot accept the required
        ``hard_deleted=`` context, this raises ``_RestampSignatureError``
        (a ``TypeError``) instead of reporting a ``torn`` skip — the
        per-record tolerance would otherwise turn a bad call signature into
        `recovered=True` over a journal whose terminalizers were never folded
        (#7719).

    Returns {recovered, log_points, db_points, reason} — plus `onboarding_gap`,
    the trigger flag set whenever a completed replay left the graph's onboarding
    state NOT confirmed intact (non-zero for a confirmed loss, an unverified
    restore, OR a state-UNKNOWN rescue file), plus `onboarding_state_unknown`,
    set ONLY for the rescue-file shape (#4641). `reason` carries an ADDITIVE
    clause naming which of the three applies. `recovered` is still True in
    every one of those cases: the rebuild did complete and refusing to open the
    store would be strictly worse, so the signal is PROPAGATED for the caller
    to branch on rather than swallowed into a success-shaped result.

    #5353 adds the `:TeamMeta` first-org marker on the SAME four-part shape —
    `team_meta_gap`, `team_meta_state_unknown`, and their own additive `reason`
    clauses — because the class is the entire `#2789` first-org guard: a marker
    the rebuild did not carry back leaves that guard reading 0, so the next
    provisioning call re-mints it with the control plane's name and a fresh
    `created`. The two classes report SEPARATELY (neither aggregate absorbs the
    other) for the same reason the three onboarding shapes do.

    #9752 adds the `:PackSelection` pack-set marker on that same four-part
    shape — `pack_selection_gap`, `pack_selection_state_unknown`,
    `pack_selection_conflict` (a DIFFERENT marker is live, so the graph IS
    configured and may hold a NEWER set — a reported conflict, never an
    asserted loss), `pack_selection_verified` (forwarded so a caller can tell an
    UNVERIFIED read from an observed loss), and their own
    additive `reason` clauses — because an absent marker makes the rebuilt
    graph read as UNCONFIGURED: `resolved_pack_set` falls back to the
    records/union arms, so a pack an admin REMOVED is re-admitted with its
    `revision` reset. All three classes report SEPARATELY, for the same reason
    the onboarding shapes do.

    ATOMICITY on refusal (#7929): the refusals this function can only reach
    AFTER the replay has landed (the non-folded set and a non-empty `ok: False`
    verdict) are UNDONE before the `recovered: False` result is returned — the
    freshly replayed nodes are wiped, restoring the empty state the call found.
    This is an exact rollback, not a loss: the function returns early on
    `db_count > 0`, so every node present at a post-replay refusal was created
    by that replay, and the JSONL it replayed is a file it never writes. The
    result carries the additive key `replay_rolled_back` (the number of nodes
    the declined replay had produced and this function then discarded) and
    reports `db_points: 0`, because the store really is empty again.

    The destructive pending-snapshot route is the exception, and it is a
    deliberate one: its refusal can arrive only after `rebuild_all` has retired
    its own #2943 sidecar, so the graph is then the last copy of the graph-only
    nodes. A rollback there is REFUSED (with the reason naming it) rather than
    performed, and the partial graph is left for an explicit
    `tortoise rebuild --dir`. A rollback that could not run for any other
    reason (no `_wipe_all_nodes`, or a backend that died) appends a named
    WARNING to `reason` instead and leaves the partial state visible.

    Without this the store was left partially populated and the NEXT open's
    `db_count > 0` refusal ("graph already has nodes — no rebuild") destroyed
    the retry path, serving a store that was neither empty nor correct.

    #3044 adds the one refusal that is NOT rolled back, because it happens
    BEFORE the wipe: the pending-snapshot route's ``rebuild_all`` is called
    with ``require_empty=True``, so it re-validates the 0-node probe this
    function took before the journal parse. If the graph gained nodes in that
    window the wipe is refused with :class:`WipePreconditionRefused` and the
    graph is returned to the caller UNTOUCHED — rolling back there would be
    the very destruction the refusal exists to prevent (the nodes present were
    not created by a declined replay, which is the only shape the rollback is
    sound for).

    #8702 adds `identity_skipped` and its additive `reason` clause: the number
    of records this replay DROPPED because the fold refused their identity
    (``_writable_id``) instead of aborting. The #7406 skip is deliberate and is
    KEPT — a corrupt identity must not make this gate un-runnable on every
    retry — but a skipped record is not a replayed one. It is counted apart
    from `applied` (it used to be counted AS applied, so a journal
    `{healthy PointAdded, PointAdded with a NUL-bearing id}` reported
    "replayed 2 events" over a graph holding one node) and apart from `torn`
    (whose cause is crash damage), and the clause names the TRUE cause: an
    identity that is PRESENT but unwritable, never "missing". `log_points`
    still counts the records READ, so reads = applied + identity_skipped +
    malformed_skipped + torn + refused reconciles for a WELL-FORMED journal
    (``malformed_skipped`` added by #8843 — see the closing paragraphs, which
    name the channels this fix does NOT close, with their DIRECTIONS: one leaves
    the sum short, the rest leave it balanced with the drop inside ``applied``.
    Deliberately no count — an earlier draft said "two", then "three", and each
    numeral went stale the moment another channel was found; review cycle 8.)

    ⛔ GRANULARITY (#8840 review P1): the collector these counts read sees
    every refused identity, and most of them are NESTED inside a record that
    FOLDS (an ``aboutEntities``/``extractedFrom``/``contains_session`` name
    refused while the Point node was already written). Counting any entry as
    "this record was dropped" under-counted `applied`, and on a single-record
    journal that flipped `ok` to False — which WIPES the replay that had just
    succeeded (``_roll_back_declined_replay``), leaving a permanently
    un-openable store. So a record is counted as dropped ONLY from the entries
    its own fold declared (`IdentitySkip.drops_record`, set at the creation
    anchors); nested skips are reported as their own clause — the record IS in
    the graph, only the refused edge/stub is missing — and never suppress
    `applied`. This is also why no ``max(...)`` against the collector length is
    needed: a trailing sweep's skips are nested, and a fold that recorded a
    drop and then raised is counted ONCE, as `torn`.

    #8843 closes the remaining hole in that accounting, and it is deliberately
    NOT folded into `identity_skipped`: ``apply()`` also drops a record whose
    ENVELOPE itself is broken (the ``#331`` guard — a missing/non-string
    ``type``; the ``#325`` guard — a non-dict ``point``). Both returned
    normally, so the replay loop's
    ``else`` arm incremented ``applied`` and a journal of
    ``[healthy PointAdded, {"event_id": "ev-x", "type": null}]`` reported a
    complete, faithful recovery over a record it had dropped. Those drops get
    their OWN tally and their own clause (``malformed_skipped``), because the
    causes send an operator to different places — an identity skip is a
    well-formed record with an unwritable key, a malformed envelope leaves no
    record to key. The count is written by the GUARD itself into the run's
    collector (``collect_malformed_envelopes``), never re-derived here, so the
    replay loop and ``apply()`` cannot disagree about what is malformed. The
    malformed-ENVELOPE channel is therefore IN the sum:

        reads = applied + identity_skipped + malformed_skipped + torn + refused

    ⛔ NOT claimed complete, and this is a correction rather than a caveat:
    four channels remain UNACCOUNTED, all PRE-EXISTING and all untouched here
    (measured on the branch, disclosed so no reader infers exhaustiveness from
    the sentence above — the mistake the paragraph this replaced warned about).
    ⛔ They do NOT all fail the same way, and conflating them under one heading
    would mislead the lane that fixes them (review cycle 3; the third and fourth
    were found by cycles 6 and 7):

    * a `EntityLinked` record the ``fold_deferred_entity_links`` trailing sweep
      DROPS (malformed, absent endpoint, or stale) BREAKS THE SUM. That sweep
      returns the links APPLIED — see ``fold_deferred_entity_links``'s own
      "a MALFORMED record, an ABSENT endpoint, and a STALE link are all
      DROPPED and never counted as applied" — so the record matches no bucket
      and ``log_points`` exceeds the sum by one per drop (MEASURED:
      ``log_points=2``, ``reason='replayed 1 events'``).
    * a Point-lifecycle terminalizer whose entry in ``plan_point_restamp_folds``
      is ineligible (an id the store cannot write maps to ``(False, False)``):
      ``apply_journal_point_restamp`` returns ``None`` without folding, and the
      row still arrives in the ``else`` arm and increments `applied`. The SUM
      STILL BALANCES — ``log_points == applied`` — because `applied` is the
      term that absorbs the record; the falsehood is one level down, inside
      `applied`, which is #8843's shape at a third site rather than a
      reconciliation deficit. (MEASURED: ``log_points=2``,
      ``reason='replayed 2 events'`` over a one-node graph. Do NOT 'fix' this by
      adjusting the sum — the sum is arithmetically correct.)
    * a record whose type is in ``_APPLY_WARN_ONLY_TYPES``
      (``DirectEdgeRepoint``, ``DirectEdgeCreated``) — recognized, folded by
      ``rebuild_all``'s deferred pass-2b, and folded by NOTHING in this
      one-record engine. ``apply()`` warns and returns; the row reaches the
      ``else`` arm and increments `applied`. SAME DIRECTION as the terminalizer
      above and for the same reason: the SUM BALANCES and `applied` lies.
      (MEASURED: a journal of ``[healthy PointAdded, DirectEdgeRepoint]`` →
      ``log_points=2``, ``reason='replayed 2 events'``, one node, no bucket.
      This is the *deliberate* parity gap #3585/#8499 preserved so a journal
      holding a direct-edge descriptor stays recoverable — counting it is a
      REPORTING gap, not a reason to refuse.)
    * a record whose type is in ``_NO_PROJECTION_FOLD`` — ``BatchIdStamped``
      (and ``IngestStarted``, which is audit-only and has no graph effect to
      lose). ``apply()`` falls through its ``pass``, the row reaches the ``else``
      arm and increments `applied`. ⛔ The batch id is restored from the
      PRE-WIPE ``batch_point_links`` capture in ``rebuild_all``'s **pass-1b
      tail** — never from the journal record — so a JOURNAL-ONLY rebuild
      (``rebuild()`` / ``recover_from_log`` from the journal alone) loses it.
      (``sdk.py``'s A10 note calls this journal-only gap "pass-2b" — the A10
      PROGRAMME name — and ``_NO_PROJECTION_FOLD``'s comment labels the
      SNAPSHOT RESTORE "rebuild_all pass-2b" even though that restore runs in
      the pass-1b tail, so the two labels disagree about the same code. Named
      precisely here because a lane closing this will grep for what actually
      applies the value and find the comment asserting the opposite; review
      cycles 8 and 9.) SAME DIRECTION as the two above: the SUM BALANCES and
      `applied` lies. (MEASURED: a journal of
      ``[PointAdded p-ok, BatchIdStamped{p-ok, batch_id="batch-42"}]`` →
      ``log_points=2``, ``reason='replayed 2 events'``, and
      ``n.batch_id`` is NULL afterwards.) ``IngestStarted`` is genuinely
      audit-only, so a lane closing this should count the type, not the
      category.

    All four are recorded as **#9643**, not folded into this fix: each needs
    its own drop/refusal signal, not a widened tally here.
    """
    import os

    def _node_count() -> int | None:
        try:
            rows = projection.query("MATCH (n) RETURN count(n)").result_set
            return int(rows[0][0]) if rows and rows[0][0] is not None else 0
        except Exception:
            return None

    def _roll_back_declined_replay(result: dict, after: int | None, *,
                                   source_durable: bool = True) -> dict:
        """Restore the EMPTY pre-call state for a refusal found AFTER the
        replay landed, and return `result` (#7929).

        Every refusal below this point is discovered late: the non-folded set
        and the final `ok` verdict both depend on the graph the replay LANDS on
        — which is why #7767 rejected a journal-only pre-flight for the same
        family on `backup.restore` — and the pending-snapshot route's
        `rebuild_all` wipes before it can raise. A verdict after the mutation
        cannot un-apply it by ordering, so it is undone instead.

        SAFE BY THE ENTRY INVARIANT, not by inspection: this function returns
        early on `db_count is None` and on `db_count > 0`, so reaching any
        post-replay branch PROVES the graph held 0 nodes when the call started
        and that every node now present was created by the replay being
        declined. Wiping it back is therefore an exact rollback, not a loss —
        PROVIDED the source those nodes were reconstructed from is still
        durable, which is what `source_durable` asserts:

          * the apply-replay legs rebuild from the adjacent JSONL, a file this
            function never writes, so their source is ALWAYS durable and the
            rollback is always safe; the retry re-reads the same log.
          * the pending-snapshot route goes through `rebuild_all`, which is
            DESTRUCTIVE and whose `@_fail_closed` assertion runs AFTER the
            function body — so a post-replay refusal retires the #2943 sidecar
            (``_clear_prewipe_snapshot``) before it raises. There the graph is
            the last copy of those graph-only nodes, and wiping it would
            destroy data rather than undo a derivation. The rollback is
            therefore REFUSED for that shape, and the partial graph is kept
            for an explicit `tortoise rebuild --dir` (the #2943 "no loss
            without proof" posture) with the reason naming why.

        WITHOUT the rollback the store is left PARTIALLY populated by a
        recovery the caller is about to refuse. The next open then reads
        `db_count > 0` and takes the OTHER refusal (`"graph already has nodes —
        no rebuild"`), so the retry path is gone and a store that is neither
        empty nor correct is served — loudly on the `_recover_or_raise` leg,
        but only as a warning on the lost-graph leg. Restoring the empty state
        keeps the failure loud AND retryable: a repaired journal, or a
        deliberate node-less reset, re-enters this same path.

        Never raises — this function's contract is to REPORT a replay failure
        (`recovered: False`), so a refused or failed rollback becomes an
        additive `reason` clause rather than an exception. A `db_count` of
        0/None means there is nothing to undo (the replay applied nothing, or
        the backend died before the verdict and cannot be asked to wipe).
        """
        if not after:
            return result
        if not source_durable:
            result["reason"] = (
                f"{result.get('reason')}; the declined replay had already "
                f"populated the graph, but its reconstruction source is no "
                f"longer durable — the destructive route retired the #2943 "
                f"pre-wipe sidecar before the refusal — so the rollback is "
                f"REFUSED: wiping here would destroy the last copy of the "
                f"graph-only nodes. The partial graph is kept; replay it "
                f"explicitly with `tortoise rebuild --dir {events_dir}` "
                f"(#7929/#2943).")
            return result
        wipe = getattr(projection, "_wipe_all_nodes", None)
        if not callable(wipe):
            result["reason"] = (
                f"{result.get('reason')}; WARNING: the declined replay had "
                f"already populated the graph and {type(projection).__name__} "
                f"provides no rollback wipe (_wipe_all_nodes) — the store is "
                f"left PARTIALLY rebuilt (#7929)")
            return result
        try:
            # #2944: a non-empty wipe routes through the REBUILD-LANE path,
            # which owns the per-call destructive opt-in token. The wipe is not
            # a new deletion policy — it undoes nodes this very call created.
            wipe(confirm_destructive=True,
                 operation="recover_from_log rollback")
        except Exception as e:
            result["reason"] = (
                f"{result.get('reason')}; WARNING: the declined replay had "
                f"already populated the graph and the rollback wipe FAILED "
                f"({e}) — the store is left PARTIALLY rebuilt; replay it "
                f"explicitly with `tortoise rebuild --dir {events_dir}` "
                f"(#7929)")
            return result
        result["replay_rolled_back"] = after
        # The store IS empty again, so the reported count must say so: leaving
        # the pre-wipe number here would contradict the graph a caller that
        # ignores `replay_rolled_back` goes on to query. The discarded count is
        # preserved on the flag itself.
        result["db_points"] = 0
        return result

    db_count = _node_count()
    if db_count is None:
        return {"recovered": False, "log_points": 0, "db_points": None,
                "reason": "graph unresponsive — recovery requires a live DB"}
    if db_count > 0:
        return {"recovered": False, "log_points": 0, "db_points": db_count,
                "reason": "graph already has nodes — no rebuild"}

    # db_count == 0: enumerate the adjacent logs (exactly one required).
    try:
        files = sorted(f for f in os.listdir(events_dir)
                       if f.endswith(".jsonl"))
    except OSError as e:
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": f"event-log dir unreadable: {e}"}

    # #2943: a durable pre-wipe snapshot next to the log means a previous
    # rebuild_all was interrupted after its wipe — graph-only Points (and
    # :Batch markers) live only in that sidecar. Only rebuild_all re-merges
    # it; the apply()-only replay below would rebuild from the JSONL alone
    # and destroy them permanently (their defining property is that the
    # JSONL has no event for them). Reached only with db_count == 0 — a
    # partially replayed graph keeps the sidecar and is left alone, above.
    #
    # The route is a destructive wipe+replay, so the #428 single-log
    # discriminator applies: with an AMBIGUOUS log set (more than one
    # adjacent .jsonl) we refuse and leave the sidecar in place for an
    # explicit `tortoise rebuild --dir <dir>`. Zero logs is NOT ambiguous —
    # the sidecar is then the only record of anything, and rebuild_all
    # replays it without a journal (the documented #428 ">0 events" clause is
    # knowingly waived here, and only while a sidecar is pending).
    #
    # Presence is decided by the LOADER, not by `os.path.lexists`: a sidecar
    # that exists but is entry-less (a retirement artifact whose unlink
    # failed) must NOT divert this transparent path into a destructive
    # wipe+replay, and one that is unreadable/untrustworthy must be refused
    # here rather than fall through to the apply()-only replay, which would
    # report success while the graph-only nodes it alone held stay lost.
    snapshot_path = prewipe_snapshot_path(events_dir)
    try:
        pending = _load_prewipe_snapshot(snapshot_path) is not None
    except Exception as e:
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": (f"a pre-wipe snapshot at {snapshot_path} cannot "
                           f"be trusted: {e}")}
    if pending:
        if len(files) > 1:
            return {"recovered": False, "log_points": 0, "db_points": 0,
                    "reason": (f"pending pre-wipe snapshot but {len(files)} "
                               f"adjacent JSONL log(s) — refusing to "
                               f"auto-rebuild from an ambiguous log set "
                               f"(#2943/#428); run `tortoise rebuild --dir "
                               f"{events_dir}`")}
        if not callable(getattr(projection, "rebuild_all", None)):
            return {"recovered": False, "log_points": 0, "db_points": 0,
                    "reason": ("pending pre-wipe snapshot needs "
                               "projection.rebuild_all, which "
                               f"{type(projection).__name__} does not "
                               "provide — refusing to replay the JSONL "
                               "alone (#2943)")}
        #2944 L1: rebuild_all is destructive, so the caller opts in at
        # this call site. Safe here because this branch is reached only
        # with db_count == 0 (the early return above) — the wipe is a
        # no-op on an empty graph, but the token is still required.
        #
        # #3044: `require_empty=True` makes that safety RE-VALIDATED at the
        # wipe instead of assumed from the probe ~200 lines above (which
        # happens before the whole journal parse). A graph that gained nodes
        # since is refused, not wiped — see the ATOMICITY note above.
        try:
            counts = projection.rebuild_all(events_dir,
                                            confirm_destructive=True,
                                            require_empty=True)
            nodes = int(counts.get("nodes") or 0)
            events = int(counts.get("events") or 0)
            edges = int(counts.get("edges") or 0)
            # #5612 review (P2): the lines `rebuild_all`'s salvage read had to
            # skip. Carried into `reason` below — this route is a WIPE+REPLAY
            # the caller believes succeeded, so a dropped record must not be
            # visible only in a log line.
            rebuilt_corrupt = int(counts.get("corrupt_lines") or 0)
        except WipePreconditionRefused as e:
            # #3044: nothing was wiped, so there is nothing to roll back — and
            # a rollback would BE the destruction this refusal exists to
            # prevent. `_roll_back_declined_replay` is sound only when every
            # node present was created by the declined replay; no replay ever
            # ran here. Report the guard's OWN measurement, which travels on
            # the exception: re-querying with `_node_count()` would flatten
            # the UNMEASURABLE shape (an absent/NULL count row) to 0 and so
            # describe a store that was never observed as EMPTY, contradicting
            # the refusal's own "could not be MEASURED" message in the very
            # line `_auto_health_recover` reads. `None` = UNMEASURABLE.
            return {"recovered": False, "log_points": 0,
                    "db_points": getattr(e, "db_points", None),
                    "reason": ("rebuild from the pending pre-wipe snapshot "
                               f"refused: {e}")}
        except Exception as e:
            # #3044 review (P1): the rollback is bound to the ONE shape it is
            # sound on. `rebuild_all` exposes `_rebuild_wiped`, set only as its
            # destructive statement is issued; a failure BEFORE that point ran
            # no wipe and applied no replay, so every node present — including
            # one a writer landed in the #3044 window (the seconds-long journal
            # parse IS that window) — came from somewhere other than a declined
            # replay. `_roll_back_declined_replay`'s entry invariant is
            # therefore false on this shape, and its `MATCH (n) DETACH DELETE n`
            # would destroy the very node this route's `require_empty` guard
            # exists to protect. Return untouched instead. Absent attribute
            # (a projection whose `rebuild_all` is a test double) keeps the
            # pre-existing rollback behaviour.
            if getattr(projection, "_rebuild_wiped", True) is False:
                return {"recovered": False, "log_points": 0,
                        "db_points": _node_count(),
                        "reason": ("rebuild from the pending pre-wipe snapshot "
                                   f"failed before the wipe: {e}")}
            # #7929: `rebuild_all` wipes before it can raise, so this refusal
            # can land on a partially replayed graph. Roll it back ONLY while
            # the sidecar still exists — a post-replay `NonFoldedEventsError`
            # (the `@_fail_closed` decorator, which runs after `rebuild_all`'s
            # body) has ALREADY retired it, and the graph is then the last copy
            # of the graph-only nodes: wiping there would lose data, so the
            # rollback is refused and named instead. `db_points` reports the
            # MEASURED count, not a hard-coded 0 — the store is not empty on
            # the refused shape, and saying otherwise is the same lie about the
            # store this change removes.
            after = _node_count()
            return _roll_back_declined_replay(
                {"recovered": False, "log_points": 0,
                 # `db_points` reports the MEASURED count, not a hard-coded 0,
                 # and `None` reports it as UNMEASURABLE — the comment above
                 # said this while the code flattened None to 0 (#7929
                 # review). `_node_count` returns None on a dead backend, and
                 # flattening it asserted an empty store that was never
                 # observed.
                 "db_points": after,
                 "reason": ("rebuild from the pending pre-wipe snapshot "
                            f"failed: {e}")}, after,
                source_durable=os.path.exists(snapshot_path))
        # rebuild_all RAISES on failure, so reaching here IS a completed
        # recovery — not `nodes > 0`: a snapshot can legitimately carry only
        # the #990 half (a quarantined :Batch with no Points), and reporting
        # that as `recovered: False` makes the caller (`_recover_or_raise`)
        # refuse to open a DB whose quarantine state was just restored.
        #
        # `rebuild_all` CAN, however, complete with a gap it could not close
        # (#4641): onboarding state/edges are raw writes no journal event
        # carries, so a post-wipe raise would strand the store empty (#2943).
        # Reporting `recovered: True` while swallowing that gap is the silent
        # partial loss itself, so the counts are PROPAGATED — the new
        # `onboarding_gap` key is additive, but note this is NOT a
        # purely-value-preserving change: `reason` has a suffix APPENDED below
        # for the gap case (in-repo callers only log it). `recovered` itself is
        # unchanged, exactly as the sticky config-reset marker is.
        # The projection returns the shapes as canonical counts — it owns the
        # definitions. Summing the granular keys here double-counted a single
        # destroyed org (it lands in BOTH `onboarding_restore_failures` and
        # `onboarding_missing_orgs`) and let a transient restore failure read
        # as loss. `onboarding_gap` is the trigger (non-zero for all three
        # shapes) and `onboarding_missing_total` discriminates a real loss from
        # an UNKNOWN/unverified one, so a caller that must not describe all
        # three as loss reads the key it needs rather than re-deriving either
        # from the granular keys (#4641 review rounds 6-7).
        onboarding_gap = int(counts.get("onboarding_gap") or 0)
        onboarding_missing_total = int(
            counts.get("onboarding_missing_total") or 0)
        onboarding_unknown = bool(counts.get("onboarding_state_unknown"))
        result = {"recovered": True,
                  "log_points": events,
                  "db_points": nodes,
                  "reason": ("rebuilt from the pending pre-wipe snapshot "
                             f"(#2943): {nodes} nodes, {edges} edges")}
        result["reason"] += _corrupt_skip_note(rebuilt_corrupt)
        result["corrupt_lines"] = rebuilt_corrupt
        if onboarding_gap:
            result["onboarding_gap"] = onboarding_gap
            # Additive, not a chain: a confirmed partial loss and a
            # pre-preservation UNKNOWN can coexist, and one must not suppress
            # the other (#4641 review round 7).
            if counts.get("onboarding_verified") is False:
                result["reason"] += (
                    "; WARNING: the onboarding post-restore verification "
                    "COULD NOT RUN, so the rebuilt graph's onboarding state "
                    "is UNVERIFIED (not confirmed intact, and not observed "
                    "gone) — see #4641")
            if onboarding_missing_total:
                result["reason"] += (
                    f"; WARNING: {onboarding_missing_total} onboarding "
                    "state/edge restore gap(s) the replay could not close — "
                    "see the rebuild ERROR log (#4641)")
            if onboarding_unknown:
                result["onboarding_state_unknown"] = True
                result["reason"] += (
                    "; WARNING: the pending pre-wipe snapshot does not "
                    "carry a usable onboarding record — it either predates "
                    "onboarding preservation, carries only one of the two "
                    "onboarding sections, or inherits a state-UNKNOWN marker "
                    "from an earlier interrupted rebuild — so this graph's "
                    "onboarding state is UNKNOWN (not confirmed absent) — "
                    "see #4641")
        # #5353: the `:TeamMeta` first-org marker, reported separately for the
        # same reason as the onboarding legs — its gap key is a max over three
        # shapes (a confirmed loss, an unverified restore, a pre-preservation
        # UNKNOWN), so a caller must read the shape it needs rather than infer
        # it from the aggregate. A marker that did not come back leaves the
        # `#2789` guard reading 0, which is the whole reason the class is
        # carried.
        team_meta_gap = int(counts.get("team_meta_gap") or 0)
        if team_meta_gap:
            result["team_meta_gap"] = team_meta_gap
            if counts.get("team_meta_verified") is False:
                result["reason"] += (
                    "; WARNING: the :TeamMeta post-restore verification "
                    "COULD NOT RUN, so the rebuilt graph's first-org marker "
                    "is UNVERIFIED (not confirmed intact, and not observed "
                    "gone) — see #5353")
            elif (counts.get("team_meta_expected")
                  and not counts.get("team_meta_restored")):
                result["reason"] += (
                    "; WARNING: the pre-wipe :TeamMeta first-org marker was "
                    "NOT restored, so the #2789 guard reads 0 and a later "
                    "provisioning call can re-mint it with the control "
                    "plane's name — see the rebuild ERROR log (#5353)")
            if counts.get("team_meta_state_unknown"):
                result["team_meta_state_unknown"] = True
                result["reason"] += (
                    "; WARNING: the pending pre-wipe snapshot does not carry "
                    "a usable :TeamMeta record — it either predates marker "
                    "preservation or inherits a state-UNKNOWN marker from an "
                    "earlier interrupted rebuild — so whether this graph's "
                    "first-org marker was destroyed CANNOT be determined — "
                    "see #5353")
        # #9752: the `:PackSelection` pack-set marker, forwarded on exactly the
        # same contract as the `:TeamMeta` leg above — and for the same reason.
        # Both consumers that can SEE this gap (`_auto_health_recover` and
        # `_recover_or_raise`) read it off THIS dict, so a key that is not
        # copied here is a warning that can never fire: the projection builds
        # `pack_selection_gap` in `rebuild_all`'s counts and nothing else
        # carries it out of the replay. The pending sidecar is retired once the
        # replay lands, so these keys plus the `reason` clause are the only
        # record the recovery entry point can hand its caller — an absent
        # marker makes the graph read as UNCONFIGURED, which re-arms the
        # records/union arms and so re-admits a pack an admin REMOVED, with its
        # `revision` reset.
        #
        # Additive, not a chain (the #4641 round-7 rule the onboarding legs
        # apply): a confirmed loss and a pre-preservation UNKNOWN can coexist,
        # and one must not suppress the other.
        pack_selection_gap = int(counts.get("pack_selection_gap") or 0)
        if pack_selection_gap:
            result["pack_selection_gap"] = pack_selection_gap
            # The shape discriminator travels with the count, so no consumer has
            # to re-infer it from `expected and not restored` (which cannot tell
            # an absence from a DIFFERENT live marker).
            if counts.get("pack_selection_conflict"):
                result["pack_selection_conflict"] = True
            # ⛔ The UNVERIFIED discriminator MUST travel in `result`, not only in
            # the `reason` clause below: both recovery consumers
            # (`_auto_health_recover`, `_recover_or_raise`) label the gap by
            # calling `pack_selection_shape(result)`, and without this key the
            # helper cannot see the unverified state — so it fell through to
            # "restore gap … reads as UNCONFIGURED" while the SAME line's reason
            # said "COULD NOT RUN … UNVERIFIED". Reproduced on a real run at
            # head ebe23a2b26 (#9752 review round 5, P1). `migrate_db` already
            # forwards it; this was the odd one out.
            if "pack_selection_verified" in counts:
                result["pack_selection_verified"] = counts.get(
                    "pack_selection_verified")
            if counts.get("pack_selection_verified") is False:
                result["reason"] += (
                    "; WARNING: the :PackSelection post-restore verification "
                    "COULD NOT RUN, so the rebuilt graph's pack-set marker is "
                    "UNVERIFIED (not confirmed intact, and not observed "
                    "gone) — the graph may now read as UNCONFIGURED and "
                    "re-admit a pack an admin removed — see #9752")
            elif counts.get("pack_selection_conflict"):
                # A DIFFERENT marker is present: the graph IS configured, and its
                # marker may be NEWER than the captured one, so this is a
                # reported CONFLICT rather than an observed loss — and the
                # "re-pin" remedy of the arm below would overwrite that newer
                # decision (the projection's own ERROR log says the same).
                result["reason"] += (
                    "; WARNING: a DIFFERENT :PackSelection marker is present in "
                    "the rebuilt graph — the captured marker was NOT applied "
                    "(a concurrent pack-set write landed between the wipe and "
                    "the restore). This is a reported CONFLICT, not a loss: the "
                    "graph IS configured and may hold a NEWER pack set, so do "
                    "not re-pin over it without checking which is intended — "
                    "see the rebuild ERROR log (#9752)")
            elif (counts.get("pack_selection_expected")
                  and not counts.get("pack_selection_restored")):
                result["reason"] += (
                    "; WARNING: the pre-wipe :PackSelection pack-set marker "
                    "was NOT restored, so the graph reads as UNCONFIGURED and "
                    "a pack an admin had REMOVED can be re-admitted with its "
                    "`revision` reset — see the rebuild ERROR log (#9752)")
            if counts.get("pack_selection_state_unknown"):
                result["pack_selection_state_unknown"] = True
                result["reason"] += (
                    "; WARNING: the pending pre-wipe snapshot does not carry "
                    "a usable :PackSelection record — it either predates "
                    "pack-set marker preservation or inherits a state-UNKNOWN "
                    "marker from an earlier interrupted rebuild — so whether "
                    "this graph's pack-set marker was destroyed CANNOT be "
                    "determined — see #9752")
        return result

    if not files:
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": "no JSONL event log present"}
    if len(files) > 1:
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": f"ambiguous: {len(files)} adjacent JSONL logs "
                           f"({', '.join(files[:3])}...) — refusing auto-rebuild"}

    # Parse the single log. THE SHARED READER, so this engine cannot diverge
    # from the others: a torn TRAILING line is skipped + counted, and a
    # malformed MID-FILE line is skipped + counted + CLASSIFIED by the salvage
    # read (#5612) and refused by the #3316 refusal below when its loss could
    # revive state — instead of being dropped one-by-one as a local
    # `except: torn += 1` loop did. That loop discarded corruption ANYWHERE in
    # the file with no count, no classification and no report; here the skip is
    # counted (`corrupt_line_count`), classified, and named in `reason`.
    log_path = os.path.join(events_dir, files[0])
    from tortoise.log import (
        EventLog,
        TornTailResurrectionError,
        read_for_replay,
        refuse_torn_tail_revival,
    )

    log = EventLog(log_path)
    try:
        # #5612: SALVAGE read. This is the recovery entry point the journal
        # exists for, so a damaged mid-file line must not make it refuse
        # forever — the skipped lines are counted and classified below, and
        # the #3316 refusal still fires (before any fold) when the loss could
        # revive removed state.
        events = read_for_replay(log)
    except OSError as e:
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": f"event log unreadable: {e}"}
    except ValueError as e:
        # DEFENSIVE since #5612: a salvage read does not raise for a damaged
        # line (it skips and counts it, and the #3316 refusal below decides).
        # Kept because a reader other than `EventLog` — an injected one in a
        # test, or a future format gate — can still refuse to parse, and
        # replaying the surviving records would produce a graph that
        # contradicts the journal. It must be refused BEFORE the replay, since
        # a verdict after the mutation cannot un-apply it.
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": (f"refusing to replay {files[0]}: {e} — the graph "
                           "was NOT rebuilt")}
    # #5612: the mid-file lines the salvage read had to skip. Its own tally and
    # its own clause: it is neither crash damage (`torn`) nor a fold refusal,
    # and folding it into either would name a cause that is false for the
    # records it describes. Read BEFORE the empty-log return below — a journal
    # whose every line is damaged parses to ZERO records, and calling that
    # "empty or unreadable" invites deleting the one artifact that still holds
    # them.
    corrupt = int(getattr(log, "corrupt_line_count", 0) or 0)

    if not events:
        reason = "event log empty or unreadable — nothing to recover"
        if corrupt:
            reason += _corrupt_skip_note(corrupt) + (
                " — the journal is NOT empty: every line failed to parse")
        return {"recovered": False, "log_points": 0, "db_points": 0,
                "reason": reason, "corrupt_lines": corrupt}

    # #3316: a torn TRAILING record whose loss can REVIVE state is not the
    # data-LOSS direction the tear tolerance was written for. A truncated
    # record cannot be reconstructed, so the retraction survives only by not
    # being contradicted: refuse the whole replay BEFORE applying anything,
    # rather than rebuilding a graph that serves removed state as current.
    # The classification AND the message come from the shared home in
    # :mod:`tortoise.log` — this engine only converts the raise into its own
    # dict-shaped result, so there is exactly ONE refusal string to keep true.
    revival = log.torn_tail_revival_records()
    if revival:
        try:
            refuse_torn_tail_revival(revival)
        except TornTailResurrectionError as e:
            # #5612: state the skipped count in the refusal too — the operator
            # needs to know how much of the journal the reader consumed
            # without replaying, not only which type it could not prove
            # harmless.
            _skipped = (f" [{corrupt} mid-file line(s) skipped by the "
                        f"salvage read]" if corrupt else "")
            return {"recovered": False, "log_points": len(events),
                    "db_points": 0, "reason": f"{files[0]}: {e}{_skipped}"}

    torn = log.torn_trailing_count

    # Faithful replay via apply() (preserves context; restore uses the same
    # path). Per-event guard: one bad event must not abort the whole recovery.
    # #3664: EntityLinked records are buffered and folded AFTER the pass —
    # apply() is a one-record API, so folding the type inline would lose a link
    # whose endpoint is created later in the log. This is the same trailing
    # sweep ``rebuild_all``/``rebuild`` give the type, so all three replay
    # engines agree on a forward-reference journal. The records carry their
    # journal seq so the sweep can suppress a link whose endpoint was
    # HARD-DELETED afterwards (#3722 review P2), and the sweep returns the
    # number of links actually APPLIED so a dropped record is not counted as
    # replayed.
    applied = 0
    # #8702: the SKIP is not `applied` and is not `torn`. #7406 made a record
    # whose identity the store cannot take be DROPPED rather than raising (so a
    # corrupt journal cannot make this gate un-runnable on every retry), but the
    # loop still counted the normal return as a replay: a journal
    # `{healthy PointAdded, PointAdded with a NUL-bearing id}` reported
    # "replayed 2 events" over a graph holding ONE node, with the drop visible
    # only in a log warning. The projection records each skip into the run's
    # collector (`collect_identity_skips`), which is what makes it countable
    # here. It keeps its OWN tally and its own clause: `torn` means crash
    # damage, and reporting a deliberate degrade as damage is the confusion
    # #7174 removed for the numeric-domain refusal.
    identity_skipped = 0
    # #8843: the OTHER record-drop channel, and its OWN tally. `apply()` drops a
    # record whose ENVELOPE is broken (a missing/non-string `type` — the #331
    # guard; a non-dict `point` — the #325 guard) and returns NORMALLY, so the
    # `else` arm below counted the drop as a replay: a journal of
    # `[healthy PointAdded, {"event_id":"ev-x", "type": null}]` reported a
    # complete, faithful recovery over a record it had dropped, and the
    # documented reconciliation over-reported. Kept apart from `identity_skipped`
    # because the causes send an operator to different places (no key at all vs.
    # a key the store cannot take), and apart from `torn` because a broken record
    # the fold declined is not crash damage.
    malformed_skipped = 0
    # #7174: a record the store's numeric domain would ALTER is not a TORN
    # record, so it gets its own tally and its own ADDITIVE clause in `reason`.
    # DEFENSIVE by construction: this function runs under the journal-path
    # tolerance (see the decorator), so the param guard itself cannot raise here —
    # the clause covers a projection that refuses DIRECTLY (an injected backend,
    # or a future in-scope raiser). Not dead code: without it such a refusal
    # would be counted as crash damage and reported as a skipped line.
    refused = 0
    first_refusal = ""
    hard_delete_seqs = journal_hard_delete_seqs(events)
    # #7719: the anchor-gated hard-delete MEMBERSHIP map, hoisted ONCE for the
    # whole journal (never per record).
    hard_deleted = hard_deleted_pairs(events)
    entity_link_events: list[tuple[int, dict]] = []
    # #3585 re-review (cycle 2, FIX A): the whole-journal surviving Object
    # keys (`apply()` refuses an ObjectSuperseded whose target the journal
    # never leaves in place, while a forward reference is NOT refused) plus the
    # ids the journal hard-deletes (the named `supersede-target-deleted`
    # exemption).
    # Passed only to a projection whose ``apply()`` accepts them — the fake /
    # injected backends used in tests take ``apply(ev)`` alone, and a kwarg
    # they do not accept would be miscounted as a TORN record.
    journal_object_surviving = journal_object_surviving_keys(events)
    # #3590 D2: the journal's own addressability oracle — passed alongside the
    # pair above so `apply()`'s supersede gate reaches the same verdict as
    # `rebuild_all`'s sweep and this module's reference fold.
    object_established = journal_object_established(events)
    # #7719: derived from the GATED map via `_hard_deleted_any`, so an
    # anchor-suppressed delete no longer exempts the supersede.
    journal_object_deleted = _object_hard_deleted_ids(hard_deleted)
    # #3585 (P1-1): the whole-journal EXISTENCE map — a retract/state-op that
    # PRECEDES its own creation is folded by `rebuild_all`'s hoist and no-op'd
    # live, so this chronological engine must not refuse it. `journal_seq` is
    # passed per record below (the map alone cannot decide the order).
    first_materialized = journal_first_materialization(events)
    # #7936 review: the ORDERED creation/hard-delete boundary for the belief
    # gate — label-agnostic and delete-aware, the sibling of the map above.
    epistemic_existence = journal_epistemic_existence(events)
    apply_kwargs: dict = {}
    _pass_seq = False
    try:
        _apply_params = inspect.signature(projection.apply).parameters
    except (TypeError, ValueError):
        _apply_params = {}
    if "journal_object_surviving" in _apply_params:
        apply_kwargs["journal_object_surviving"] = journal_object_surviving
        apply_kwargs["journal_object_deleted"] = journal_object_deleted
    if "journal_first_materialized" in _apply_params:
        apply_kwargs["journal_first_materialized"] = first_materialized
        _pass_seq = "journal_seq" in _apply_params
    if "journal_existence" in _apply_params:
        apply_kwargs["journal_existence"] = epistemic_existence
    if "journal_object_established" in _apply_params:
        apply_kwargs["journal_object_established"] = object_established
    # #3585 (R8/R9): this apply-based engine folds inside the non-folded
    # collector too. A refused event means the recovery REPLAYED an incomplete
    # journal — reporting `recovered: True` there is the false PASS #3947's
    # guard exists to prevent, so the run fails loudly (recovered=False, with
    # the set named) and the caller refuses to open the DB.
    # #8702: the identity-skip collector rides the SAME run boundary — a skip
    # is recorded by the fold and counted below, so the two views of "this
    # record was not folded" cannot drift apart.
    # #8843: the malformed-ENVELOPE collector rides it too. It is a SEPARATE
    # collector, not a fold into `collect_identity_skips`: a malformed envelope
    # has no identity to attribute, and conflating the two causes would tell an
    # operator to look for an unwritable key on a record that has none.
    from contextlib import contextmanager

    @contextmanager
    def _replay_log_scope():
        projection._in_replay_log = True
        try:
            yield
        finally:
            projection._in_replay_log = False

    with collect_non_folded() as _nf_entries, \
            collect_identity_skips() as _id_skips, \
            collect_malformed_envelopes() as _malformed, \
            _replay_log_scope():
        _has_concept_events = any(
            isinstance(_ev, dict)
            and _ev.get("type") in (
                "ConceptSchemeUpserted", "ConceptCreated",
                "ConceptUpdated", "ConceptSuperseded", "ConceptLinked",
            )
            for _ev in events
        )
        from tortoise.skos_type_seeder import journal_needs_shipped_type_schemes

        _needs_shipped = journal_needs_shipped_type_schemes(events)
        # SKOS node events are replayed CHRONOLOGICALLY by the main loop below
        # (matching live `apply()`), so a PointAdded/EntityTagged resolves
        # against the concepts that existed at that seq — not against the
        # journal's final vocabulary. Only shipped Type Schemes are seeded
        # upfront (the same seed live writes perform). A `ConceptLinked` is
        # folded at its own seq and retried ONCE after the loop when — and
        # only when — that fold returned `absent` (its endpoints were not both
        # materialised yet). Preserves #16499's forward-reference contract
        # without pre-exposing future topic aliases.
        #
        # The deferral is an OBSERVATION of the fold, not a prediction of the
        # journal's vocabulary: a timeline of "what will exist at seq N" cannot
        # know what the replay actually materialised (a forward-referenced
        # PointRevised mints no tag placeholder, a tag resolves to an existing
        # Concept instead of the deterministic one, a shipped seed materialises
        # only under `only_if_entities`), and every prediction error either
        # dropped the edge or folded it twice (a supersede in between repoints
        # the early edge and the retry re-creates it on the superseded node).
        deferred_concept_links: list[tuple[int, str, dict]] = []
        pending_skos_entities: set[tuple] = set()
        _skos_fold_names = {
            "ConceptLinked": "_fold_concept_linked",
            "EntityTagged": "_fold_entity_tagged",
            "EntityUntagged": "_fold_entity_untagged",
        }

        def _pending_skos_key(_dev: dict):
            _devn = _norm(_dev)
            return (
                _devn.get("entity_label") or _devn.get("entityLabel"),
                _devn.get("entity_id") or _devn.get("entityId"),
            )

        def _flush_pending_skos(entity_key: tuple) -> None:
            nonlocal applied, malformed_skipped, torn
            if not deferred_concept_links:
                return
            _keep: list[tuple[int, str, dict]] = []
            for _dseq, _dkind, _dev in deferred_concept_links:
                if _pending_skos_key(_dev) != entity_key:
                    _keep.append((_dseq, _dkind, _dev))
                    continue
                _dfold = getattr(projection, _skos_fold_names[_dkind], None)
                if not callable(_dfold):
                    _keep.append((_dseq, _dkind, _dev))
                    continue
                try:
                    with _replay_write_scope():
                        _dm, _dr = _dfold(_norm(_dev))
                except Exception:
                    logger.exception(
                        "recover_from_log: pending %s fold failed", _dkind)
                    torn += 1
                    continue
                if _dr == "malformed":
                    malformed_skipped += 1
                    record_malformed_envelope(
                        _dkind,
                        "SKOS edge fold reported a malformed envelope",
                        event_id=(
                            _dev.get("event_id")
                            if isinstance(_dev, dict)
                            and isinstance(_dev.get("event_id"), str)
                            else None
                        ),
                    )
                elif _dm == 0 and _dr == "absent":
                    if _dkind == "EntityUntagged":
                        if any(
                            _k[1] == "EntityTagged" and _k[0] < _dseq
                            and _pending_skos_key(_k[2]) == entity_key
                            for _k in _keep
                        ):
                            _keep.append((_dseq, _dkind, _dev))
                    else:
                        _keep.append((_dseq, _dkind, _dev))
                else:
                    applied += 1
            deferred_concept_links[:] = _keep
            if not any(
                _pending_skos_key(_dev) == entity_key
                for _dseq, _dkind, _dev in deferred_concept_links
            ):
                pending_skos_entities.discard(entity_key)

        _fold_concept_linked_callable = callable(getattr(projection, "_fold_concept_linked", None))
        if _has_concept_events and _needs_shipped and _fold_concept_linked_callable:
            from tortoise.skos_type_seeder import ensure_graph_type_schemes_seeded

            with _replay_write_scope():
                ensure_graph_type_schemes_seeded(projection)
        # #3305: the Point lifecycle terminalizers are folded by the SHARED
        # whole-journal plan, not by ``apply()``'s inline branch — that branch
        # folds every terminalizer, while ``rebuild_all`` deliberately drops the
        # pre-recreation ones and canonicalizes supersedes. Computing the plan
        # here keeps this recovery engine on the same selection.
        restamp_plan, _ = plan_point_restamp_folds(events)
        # #3305: defer the terminalizers' CORRECTS edges — an endpoint created later
        # in the journal cannot be merged chronologically (see
        # ``fold_deferred_corrects_edges``), and ``rebuild_all``'s after-creations
        # sweep resolves it, so the engines would disagree.
        # #7719 (E7): validate the consumer's contract ONCE, before the loop.
        # A missing/renamed kwarg must fail LOUD — the per-record
        # `except Exception` below would otherwise count it as crash damage
        # (`torn`) and the function would return `recovered=True` over a journal
        # whose terminalizers were never folded (the exact false PASS this
        # change closes). Probing the signature is the same idiom `apply`'s
        # kwargs use above, and it keeps the per-record handler free to count
        # REAL fold failures.
        #
        # Guarded on a NON-EMPTY plan: a journal with no terminalizer folds
        # calls the consumer zero times, so an injected projection that does not
        # implement it is not violating the contract (#7174's fake projection).
        # Only a journal that WILL call it is refused a missing kwarg.
        if restamp_plan:
            try:
                _restamp_params = inspect.signature(
                    projection.apply_journal_point_restamp).parameters
            except (AttributeError, TypeError, ValueError):
                # AttributeError: no such method at all; TypeError: not
                # callable. Both mean the required kwarg cannot be supplied.
                _restamp_params = {}
            if "hard_deleted" not in _restamp_params and not any(
                    _p.kind is inspect.Parameter.VAR_KEYWORD
                    for _p in _restamp_params.values()):
                raise _RestampSignatureError(
                    "recover_from_log: the projection's "
                    "apply_journal_point_restamp does not accept "
                    "hard_deleted=...; refusing rather than reporting a false "
                    "recovery (#7719)")
        deferred_corrects: list[tuple[int, str, str]] = []
        for seq, ev in enumerate(events):
            if (isinstance(ev, dict) and ev.get("type") == "EntityLinked"
                    and ev.get("edge_type") != "CONTAINS"):
                entity_link_events.append((seq, ev))
                continue
            if (isinstance(ev, dict) and ev.get("type") in (
                    "ConceptLinked", "EntityTagged", "EntityUntagged")):
                # Fold the SKOS edge record AT ITS OWN SEQ; defer it to the
                # post-loop sweep ONLY when its fold reports `absent` (an
                # endpoint is not materialised yet) AND no earlier tag/untag
                # for the same entity is already pending. Every other outcome —
                # folded, malformed, cycle — is final and must not be folded a
                # second time. Later tag/untag events for a pending entity are
                # deferred too and retried in seq order, so the retry cannot
                # invert against an event that already ran inline.
                _evt_kind = ev.get("type")
                _skos_entity_key = None
                if _evt_kind in ("EntityTagged", "EntityUntagged"):
                    _sk_elbl = ev.get("entity_label") or ev.get("entityLabel")
                    _sk_eid = ev.get("entity_id") or ev.get("entityId")
                    if (isinstance(_sk_elbl, str) and isinstance(_sk_eid, str)
                            and _writable_id(_sk_eid)):
                        _skos_entity_key = (_sk_elbl, _sk_eid)
                    if (_skos_entity_key is not None
                            and _skos_entity_key in pending_skos_entities):
                        deferred_concept_links.append((seq, _evt_kind, ev))
                        continue
                _skos_folder = getattr(projection, {
                    "ConceptLinked": "_fold_concept_linked",
                    "EntityTagged": "_fold_entity_tagged",
                    "EntityUntagged": "_fold_entity_untagged",
                }[_evt_kind], None)
                if callable(_skos_folder):
                    try:
                        with _replay_write_scope():
                            _tmatched, _treason = _skos_folder(_norm(ev))
                    except UnrepresentableNumberError as exc:
                        refused += 1
                        if not first_refusal:
                            first_refusal = str(exc)
                    except Exception:
                        torn += 1
                    else:
                        if _treason == "malformed":
                            malformed_skipped += 1
                            record_malformed_envelope(
                                _evt_kind,
                                "SKOS edge fold reported a malformed envelope",
                                event_id=(
                                    ev.get("event_id")
                                    if isinstance(ev.get("event_id"), str) else None
                                ),
                            )
                        elif (_evt_kind != "EntityUntagged"
                                and _tmatched == 0 and _treason == "absent"):
                            deferred_concept_links.append((seq, _evt_kind, ev))
                            if _skos_entity_key is not None:
                                pending_skos_entities.add(_skos_entity_key)
                        else:
                            applied += 1
                    continue
            try:
                # Keyed on the PLAN, not the raw envelope type — the plan selects
                # by the NORMALIZED type (``_norm`` splices a nested payload), so a
                # raw-type guard would let a ``type``-in-``point`` terminalizer fall
                # through to ``apply()``'s inline branch and its unshared selection
                # (#325/#3722's raw-vs-normalized class).
                # #8702: an identity skip is recorded BY the fold (deep inside
                # `apply()`, where the `_writable_id` gate lives), so the
                # record's outcome is read from the collector around its own
                # fold — not from what `apply` returned, which is `None` for a
                # drop and for a fold alike.
                # #8840 review P1: the delta is a slice, and only the entries
                # whose fold DECLARED a record drop count as one (see the
                # docstring's GRANULARITY note).
                skips_before = len(_id_skips)
                # #8843: the same delta shape for the malformed-envelope
                # collector, which `apply()` writes from INSIDE the fold (the
                # #331/#325 guards). Reading the collector — rather than
                # re-testing the envelope here — is what keeps ONE reader of
                # "what is a malformed envelope": this loop and the guard
                # cannot disagree about it.
                malformed_before = len(_malformed)
                if seq in restamp_plan:
                    # #7719 (E7): the consumer's contract was validated ONCE
                    # before this loop, so a genuine fold failure inside this
                    # call is NOT reclassified as a signature error — it stays a
                    # per-record failure the `except Exception` below counts as
                    # `torn`, exactly as before this change.
                    edge = projection.apply_journal_point_restamp(
                        ev, seq, restamp_plan, hard_deleted=hard_deleted)
                    if edge is not None:
                        deferred_corrects.append(edge)
                else:
                    if _pass_seq:
                        with _replay_write_scope():
                            projection.apply(ev, journal_seq=seq, **apply_kwargs)
                    else:
                        with _replay_write_scope():
                            projection.apply(ev, **apply_kwargs)
            except UnrepresentableNumberError as exc:
                refused += 1
                if not first_refusal:
                    first_refusal = str(exc)
            except _RestampSignatureError:
                # #7719 (E7): a bad call signature is a programming error, not
                # crash damage (``torn``). Fail LOUD rather than letting the
                # generic handler below turn it into a skip that leaves
                # ``recovered=True`` standing.
                raise
            except Exception:
                # #8840 review P2: a fold that recorded a drop and THEN raised is
                # counted ONCE — as crash damage. This arm never reaches the
                # `else` below, so the entries it recorded are never promoted
                # into `identity_skipped` as well (the old
                # `max(identity_skipped, len(_id_skips))` fallback did exactly
                # that).
                torn += 1
            else:
                # #8840 review P1: attribute at RECORD granularity. A record is
                # DROPPED only when its own fold declared it (the creation
                # anchors pass `drops_record=True`); an identity refused NESTED
                # inside a record that folded still leaves that record's node in
                # the graph, so it is `applied` — its skip is evidence in the
                # clause, not a drop. `any()` (not a count): the tally is
                # records, and one record cannot be dropped twice.
                if len(_malformed) > malformed_before:
                    # #8843: the fold DROPPED this record because its envelope
                    # is broken (the #331/#325 guards). It reached the fold and
                    # RETURNED normally, so only the collector can tell this
                    # apart from a replay — which is exactly the false PASS
                    # this arm closes. Checked first: an envelope-level drop
                    # cannot also be an identity skip (there is no record left
                    # to carry an identity).
                    malformed_skipped += 1
                elif any(s.drops_record for s in _id_skips[skips_before:]):
                    identity_skipped += 1
                else:
                    applied += 1
                _nev = _norm(ev)
                if (isinstance(_nev, dict) and _nev.get("type") in (
                        "PointAdded", "PointRevised", "PointPromoted",
                        "OperatorAdded", "OperatorPromoted")):
                    _np = (_nev.get("point")
                           if isinstance(_nev.get("point"), dict) else _nev)
                    _npid = _np.get("id") or _nev.get("id")
                    if (isinstance(_npid, str) and _npid
                            and ("Point", _npid) in pending_skos_entities):
                        _flush_pending_skos(("Point", _npid))
                        _npayload = _np if "tags" in _np else _nev
                        _nwrote, _nstated = entities._stated_tags(_npayload)
                        _nsync = None
                        if _nwrote and isinstance(_nstated, (list, tuple)):
                            _nsync = list(_nstated)
                        elif (_nev.get("type") == "PointRevised"
                                and "tags" in _npayload
                                and not _npayload["tags"]):
                            _nsync = []
                        if _nsync is not None:
                            # This snapshot states the Point's tags later in the
                            # journal; drop any still-pending earlier tag ops
                            # for the entity instead of letting the post-loop
                            # retry resurrect an edge it cleared.
                            _pkey = ("Point", _npid)
                            deferred_concept_links[:] = [
                                _d for _d in deferred_concept_links
                                if not (_d[0] < seq and _pending_skos_key(_d[2]) == _pkey)
                            ]
                            if not any(
                                _pending_skos_key(_d[2]) == _pkey
                                for _d in deferred_concept_links
                            ):
                                pending_skos_entities.discard(_pkey)
                        if (_nsync is not None
                                and callable(getattr(projection, "_sync_tags", None))):
                            _prev_seq = getattr(projection, "_replay_seq", -1)
                            projection._replay_seq = seq
                            try:
                                with _replay_write_scope():
                                    projection._sync_tags(_npid, _nsync)
                            finally:
                                projection._replay_seq = _prev_seq
        if deferred_corrects:
            try:
                projection.fold_deferred_corrects_edges(
                    deferred_corrects, hard_delete_seqs)
            except Exception:
                logger.exception(
                    "recover_from_log: deferred CORRECTS fold failed; %d "
                    "edge(s) not replayed", len(deferred_corrects))
        if entity_link_events:
            try:
                applied += projection.fold_deferred_entity_links(
                    entity_link_events, hard_delete_seqs)
            except Exception:
                torn += len(entity_link_events)
        if deferred_concept_links:
            with _replay_write_scope():
                for _dseq, _dkind, _dev in sorted(
                        deferred_concept_links, key=lambda item: item[0]):
                    _dfold = getattr(projection, _skos_fold_names[_dkind], None)
                    if not callable(_dfold):
                        continue
                    try:
                        _dm, _dr = _dfold(_norm(_dev))
                    except Exception:
                        logger.exception(
                            "recover_from_log: deferred %s fold failed", _dkind)
                        torn += 1
                    else:
                        if _dr == "malformed":
                            malformed_skipped += 1
                            record_malformed_envelope(
                                _dkind,
                                "SKOS edge fold reported a malformed envelope",
                                event_id=(
                                    _dev.get("event_id")
                                    if isinstance(_dev, dict)
                                    and isinstance(_dev.get("event_id"), str)
                                    else None
                                ),
                            )
                        else:
                            applied += 1
    # #4125: re-derive the migrated session-Source identity from the journal
    # just replayed. The pre-#4005 basename node is re-materialised by the
    # replay (its `SourceCreated` line, and `_link_source`'s stub mint from any
    # PointAdded naming the bare basename) while the canonical `session:<id>`
    # node is recreated beside it; this engine's trailing sweep is the only
    # place that can converge them, exactly as `rebuild`/`rebuild_all` do.
    # Deliberately OUTSIDE the non-folded collector above: this is a post-replay
    # identity reconciliation, not a fold of any record, so it must not be
    # counted as one. Never raises (post-wipe: #2943).
    from tortoise.session_source_migration import reconcile_after_replay
    reconcile_after_replay(projection, engine="recover_from_log")
    # #11070: rebuild-DETECTED, not repaired (see `projection.rebuild`'s call).
    # With no record handle the hook is PLAN-ONLY and writes nothing, so a
    # recovery replay does not restore the repair — re-run the CLI with
    # `--graph <the cache graph>` and `--record-dsn` (without `--graph` it
    # addresses the URI's default graph, not the one this replay wrote). The
    # pre-#10852 `SourceCreated` record carries the utterance, so this replay
    # re-mints the `summary`/`_searchText` prose pair. PLAN-ONLY here (no record
    # handle): the clear arm is destructive and not self-correcting, so it never
    # runs without the record — see the hook's docstring. Never raises.
    from tortoise import session_source_prose_migration as sspm

    sspm.reconcile_after_replay(projection, engine="recover_from_log")
    after = _node_count()
    # #8840 review P1/P2: NO `max(identity_skipped, len(_id_skips))` fallback.
    # Every entry a TRAILING sweep records (`fold_deferred_entity_links`) is a
    # nested identity of a record whose links are already counted in `applied`,
    # and a fold that recorded a drop and then raised is already counted as
    # `torn` — so the per-record attribution above is the whole tally. The old
    # `max` could only inflate it (the per-record deltas are disjoint), which
    # broke the documented reconciliation.
    #
    # Nested skips are still EVIDENCE and are reported — as their own clause,
    # which never claims the record is missing from the graph (it is not).
    nested_skips = [s for s in _id_skips if not s.drops_record]
    nf_events = refused_events(_nf_entries)
    if nf_events:
        # #7929: the refused set is only knowable AFTER the replay, so this
        # refusal lands on a graph the replay already populated. Restore the
        # empty pre-call state (the entry invariant proves it), so the caller's
        # refusal does not destroy the retry path.
        return _roll_back_declined_replay({
            "recovered": False, "log_points": len(events),
            # #7929 review: `after is None` means the graph could not be
            # MEASURED (the backend died between the replay and the count), not
            # that it is empty — and the replayed nodes are necessarily left in
            # place, because there is no reachable backend to wipe them. `None`
            # is this surface's established "unmeasurable" value (see the
            # `db_count is None` early return above); reporting 0 here would be
            # the same false "the store is empty" claim this change exists to
            # remove.
            "db_points": after,
            "reason": (
                f"replay refused {len(nf_events)} journal event(s) it could not "
                f"resolve to exactly one node (R8/#3585) — the rebuilt graph "
                f"would be silently incomplete: "
                + "; ".join(str(e) for e in nf_events[:5])),
            # #5285 (DEFECT 3): a bounded SAMPLE; `reason` carries the true
            # count, so the cap cannot make a large refusal look small.
            "non_folded_events": [
                str(e) for e in _nf_entries[:_MAX_DIVERGENT_POINTS]],
        }, after)
    # #10204: the EXEMPT subset is reported through the SAME run boundary the
    # other engines use. This surface cannot call `assert_no_non_folded`
    # UNCONDITIONALLY — its refusal path has to roll the replay back first, so
    # the refused case returns above — but once the refused set is empty the
    # call can only take its exempt branch, and that branch is the ONE home of
    # the wording (`#5380`: an exemption still requires the record). Without
    # this, a journal this engine accepts reports an exemption NOWHERE: the
    # record is collected and then dropped, so a record #10204 made exempt went
    # from a loud refusal to a SILENT skip on the DB-recovery path.
    assert_no_non_folded(_nf_entries, engine="recover_from_log")
    ok = applied > 0 and after is not None and after > 0
    if ok and _needs_shipped:
        from tortoise.skos_type_seeder import ensure_graph_type_schemes_seeded

        with _replay_write_scope():
            ensure_graph_type_schemes_seeded(projection, only_if_entities=True)
            _mat_edges = getattr(
                projection, "_materialize_rebuild_kind_concept_edges", None,
            )
            if callable(_mat_edges):
                _mat_edges()
    if refused:
        logger.warning(
            "recover_from_log: %d record(s) NOT replayed — the store's numeric "
            "domain (#7174) would have altered them; first: %s",
            refused,
            first_refusal,
        )
    extra = f" ({torn} skipped)" if torn else ""
    if corrupt:
        # #5612: NEVER silent. A salvage read that skipped a damaged mid-file
        # line replayed the records around it, so the recovery SUCCEEDED over a
        # journal it could only partly read — the one thing an operator must
        # not have to infer from silence.
        extra += _corrupt_skip_note(corrupt)
    if refused:
        extra += f" ({refused} refused by the numeric domain)"
    if identity_skipped:
        # #8702: the skip gets its OWN clause, never folded into `torn` (crash
        # damage) and never counted as replayed. It names the TRUE cause: a
        # present-but-unwritable id is not a missing one, and "missing point
        # id" for a record that carries one sends the operator to the wrong
        # place.
        # #8840 review P1(c): the exemplars are the DROPPED records only, and
        # `str(entry)` carries `event_id` — an operator must be able to tell
        # WHICH record is missing from the graph.
        _dropped = [s for s in _id_skips if s.drops_record]
        _named = "; ".join(str(s) for s in _dropped[:3])
        _more = (f" (+{len(_dropped) - 3} more)"
                 if len(_dropped) > 3 else "")
        extra += (
            f" ({identity_skipped} dropped — the fold SKIPPED "
            f"{'a record' if identity_skipped == 1 else 'records'}"
            f" rather than aborting the replay (#7406), so "
            f"{'it is' if identity_skipped == 1 else 'they are'} NOT in this "
            f"graph: {_named}{_more})")
    if malformed_skipped:
        # #8843: its OWN clause. `torn` would report a broken RECORD as crash
        # damage, and `identity_skipped` would send the operator looking for an
        # unwritable key on a record that carries none — the #8018 class (a
        # report naming a cause that is false for the record it describes).
        # The exemplars are the dropped records, each carrying `event_id`, so an
        # operator can find WHICH line to repair.
        # ⛔ The AGGREGATE sentence is deliberately NEUTRAL ("it could not
        # read"), review cycle 7: it covers FOUR causes and the earlier "whose
        # discriminator is unreadable" was FALSE for two of them — a
        # `PointAdded` with `point: "not-a-dict"` has a perfectly readable
        # discriminator; the PAYLOAD is what is bad. Only three exemplars are
        # rendered, so for a fourth-and-later drop this sentence is the ONLY
        # description the operator gets.
        _bad_named = "; ".join(str(s) for s in _malformed[:3])
        _bad_more = (f" (+{len(_malformed) - 3} more)"
                     if len(_malformed) > 3 else "")
        extra += (
            f" ({malformed_skipped} dropped — the fold SKIPPED "
            f"{'a record' if malformed_skipped == 1 else 'records'} it could "
            f"not read (#331/#325 — see the note), so "
            f"{'it is' if malformed_skipped == 1 else 'they are'} NOT in this "
            f"graph and the journal line needs repair: {_bad_named}{_bad_more})")
    if nested_skips:
        # #8840 review P1(c): the OTHER direction, and the reason it gets its
        # own sentence rather than sharing the clause above: these records DID
        # replay — their node is in this graph. Only the refused identity's
        # edge/stub is missing, so saying "NOT in this graph" about them would
        # be the #8018 class (a report naming a cause that is false for the
        # record it describes) reintroduced at a new site.
        _nested_more = (f" (+{len(nested_skips) - 3} more)"
                        if len(nested_skips) > 3 else "")
        extra += (
            f" ({len(nested_skips)} identit"
            f"{'y' if len(nested_skips) == 1 else 'ies'} refused INSIDE a "
            f"record that still replayed — the record IS in this graph, only "
            f"the refused edge/stub is missing: "
            + "; ".join(str(s) for s in nested_skips[:3]) + _nested_more + ")")
    result = {"recovered": ok, "log_points": len(events),
              # #5612: additive, and read by the auto-recovery legs
              # (`_auto_health_recover` / `_recover_or_raise`), which DROP
              # `reason` on their clean line — without this key a salvaged
              # replay is a success shape with no loss signal at all.
              "corrupt_lines": corrupt,
              # #7929 review: `after` is `None` when the count could not be
              # taken — pass it through rather than flattening it to 0, so a
              # reader can tell "the store is empty" from "the store could not
              # be measured".
              "db_points": after,
              # The clause is ADDITIVE, so it rides BOTH branches — an `ok: False`
              # result is exactly when a refused count matters most.
              "reason": (f"replayed {applied} events from {files[0]}{extra}"
                         if ok else
                         # #7929 review: with `applied > 0` and no measurement
                         # the graph is NOT empty — the replayed nodes are still
                         # there. Say that, instead of asserting an emptiness
                         # that was never observed.
                         (f"replayed {applied} events from {files[0]}{extra} "
                          f"but the graph could not be measured afterwards, so "
                          f"the replayed state may remain"
                          if applied > 0 and after is None
                          else f"replay produced an empty graph{extra}"))}
    if identity_skipped:
        # #8702: the count as a FIELD, not only as prose — a caller branching on
        # the returned dict must be able to see the drop without parsing
        # `reason`. Additive, and present only when non-zero (the same shape as
        # `onboarding_gap` / `team_meta_gap`).
        result["identity_skipped"] = identity_skipped
    if malformed_skipped:
        # #8843: same additive field shape, for the same reason: a caller
        # reconciling `log_points` against the graph must be able to see the
        # malformed drop without parsing prose. Present only when non-zero, so
        # the key's absence keeps meaning "no malformed record".
        result["malformed_skipped"] = malformed_skipped
    # #7929: `ok is False` is the other late verdict this replay can reach —
    # nothing applied yet the graph is non-empty (a deferred CORRECTS/link fold
    # landed) — and it must not leave that partial population behind either.
    return result if ok else _roll_back_declined_replay(result, after)
