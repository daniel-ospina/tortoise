"""The single deterministic, incarnation-keyed journal fold kernel (#17536).

``derived = replay(journal)`` (``docs/architecture/STORAGE-ARCHITECTURE.md``
§3) is only sound when *every* replay consumer folds the journal through ONE
implementation.  Before this module the repository carried separate fold
logic in ``projection/__init__.py``, ``sdk.py:_journal_truth_snapshot`` and
``consistency.py``; each had its own identity, alias, tombstone, supersession
and attribute-merge model, so a fix in one drifted from the other two.

This module is that ONE kernel:

* **Pure.**  ``reduce_event(state, event)`` is a deterministic
  ``(State, Event) -> State`` transition with no database, network, cache or
  clock access.  ``fold_events(events)`` runs the per-event phase and then
  ``finalize_state`` (the two-pass edge fold the incarnation/tombstone rules
  require: an edge record must be judged against the journal's FINAL
  supersede map and delete boundaries, not only its own position).
* **Incarnation-keyed.**  A typed identity is ``(label, storage_key)``; each
  birth/rewrite records a ``birth_seq`` so delete + recreate resets terminal
  state and ``supersede_last`` instead of inheriting them, and a stale alias
  from a dead incarnation cannot re-target a live one.
* **One label/alias resolver.**  Endpoint pins (``source_label``/
  ``src_label``, ``target_label``/``tgt_label``), the Tier-1 canonical ``id``
  then Tier-2 alias resolution, and the historical owner/ambiguity map at
  journal position ``seq`` are all recorded here, in the same pass that folds
  node state.
* **One semantics for direct edges.** ``DirectEdgeCreated``,
  ``DirectEdgeDeleted`` and ``DirectEdgeRepoint`` are folded once; consumers
  read the resulting snapshot (``to_snapshot``) and the graph replay plan
  (``direct_edge_ops``) instead of re-deriving any of it.

The module is intentionally free of top-level imports from
``tortoise.projection`` (which imports this module): projection constants are
read lazily inside the functions that need them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .live import EPISTEMIC_LABELS, is_terminal_status

#: The five labels a direct-edge endpoint may pin / resolve against.
ALLOWED_EDGE_LABELS: tuple[str, ...] = ("Point", "Object", "Subject", "Event", "Source")

#: The label's mirrored read alias property (Tier-2 alias resolution).
ALIAS_FIELD_BY_LABEL: dict[str, str] = {
    "Event": "eventId",
    "Subject": "url",
    "Source": "url",
}

#: Event-envelope keys stripped from node payloads.
ENVELOPE_KEYS: frozenset[str] = frozenset({
    "event_id", "ts", "recorded_ts", "seq", "type", "initiated_by",
    "projection_version", "actor_user_id", "recorded_by",
    "_skos_inferred",
})

#: Supersede's 2a direct-edge family (IMPL/NAND move in both directions).
SUPERSEDE_DIRECT_RELS: frozenset[str] = frozenset({"IMPL", "NAND"})


def normalize_event(ev: Any) -> dict:
    """The ONE journal envelope normaliser.

    Tolerates the API (flat) and script (nested ``point``) shapes by splicing
    the nested point payload over the envelope.  A non-dict record degrades to
    an empty event (callers skip it via the type guard).
    """
    if not isinstance(ev, dict):
        return {}
    if isinstance(ev.get("point"), dict):
        return {**ev, **ev["point"]}
    return ev


def valid_subject_name(name: object) -> bool:
    if not isinstance(name, str):
        return False
    # Validate the string content that JSON persists, even for str subclasses.
    name = str.__str__(name)
    return bool(name.strip()) and _writable_id_value(name)


def require_subject_name(name: object) -> None:
    """Live registrations must fail before emitting a record replay would ignore."""
    if not valid_subject_name(name):
        raise ValueError("name must be a non-empty string")


def subject_registration_props(existing: dict | None, incoming: dict) -> dict:
    """Return the SubjectAdded patch. Only EntityMutated can rename or restatus."""
    from .entity_visibility import subject_alias_props

    props = dict(incoming)
    if existing is not None:
        # Absence at birth also latches: absent status reads as live.
        props.pop("status", None)
        # A registration can set or refresh a vector only for the surviving name,
        # and a missing/null incoming vector never erases an established one.
        if incoming.get("embedding") is None or (
            existing.get("name") is not None and incoming.get("name") != existing["name"]
        ):
            props.pop("embedding", None)
        for key in ("name", "canonical_name"):
            if existing.get(key) is not None:
                props.pop(key, None)
    for key in ("aliases", "aliasSources", "_aliasText"):
        props.pop(key, None)
    # Preserve explicit empty values when registration retires the final alias.
    props.update(subject_alias_props(existing or {}, incoming))
    return props


def _norm_rel(rel: str) -> str:
    """Canonical relation name: the legacy ``uses`` alias is ``access``."""
    return "access" if rel == "uses" else rel


def _merged_point_ids(ev: dict) -> list[str]:
    """The merge targets of a PointsMerged record (flat/nested, list/string)."""
    raw = None
    if isinstance(ev.get("point"), dict):
        raw = ev["point"].get("merge_ids")
    if raw is None:
        raw = ev.get("merge_ids")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        return [mid for mid in raw if isinstance(mid, str)]
    return []


def _writable_id_value(val: Any) -> bool:
    """Mirror of ``projection._writable_id`` without importing projection.

    A non-empty string with no NUL / lone surrogate.  Whitespace-only stays
    writable (the projection owns that decision; kept in lockstep).
    """
    if not isinstance(val, str) or not val:
        return False
    if "\x00" in val:
        return False
    try:
        val.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _read_label(ev_obj: dict, primary: str, alt: str) -> tuple[str | None, bool]:
    """Read a pinned endpoint label, returning ``(label|None, invalid)``.

    Both spellings are honoured (``primary`` then ``alt``); a non-empty value
    outside :data:`ALLOWED_EDGE_LABELS` is reported invalid rather than
    silently ignored.
    """
    raw = ev_obj.get(primary)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = ev_obj.get(alt)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, False
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned in ALLOWED_EDGE_LABELS:
            return cleaned, False
        # D10 retired the `:Document` label (a document is a `:Source`); a
        # pre-D10 descriptor still carries it. Treat it as an UNPINNED legacy
        # shape (NEVER as an unknown/forged label): the structural resolver
        # refuses the title key and the delete-leg cleans its residue (#5228).
        if cleaned == "Document":
            return None, False
    return None, True


def supersede_took_edge(
    etype: str, ev_seq: int, src: str, tgt: str,
    succ: dict[str, str], supersede_last: dict[str, tuple[int, dict]],
) -> bool:
    """Did a supersede MOVE this recorded direct edge away from its endpoints?

    IMPL/NAND (2a) move in both directions; the transferred structural rels
    (2b) move only the outgoing side and only when the edge existed at the
    supersede's journal position.
    """
    if etype in SUPERSEDE_DIRECT_RELS:
        return src in succ or tgt in succ
    if etype not in _moved_rels():
        return False
    if src not in succ:
        return False
    superseded_at = supersede_last.get(src)
    if superseded_at is None:
        return True
    return ev_seq < superseded_at[0]


def _read_canonical_label(ev_obj: dict, primary: str, alt: str) -> tuple[str | None, bool]:
    """Read an EntityMutated label against the EXACT canonical entity allowlist.

    Unlike edge pins, a retired ``Document`` label is NOT a legacy alias here:
    it is refused for state ops and falls back to id-wide delete, matching
    ``_canonical_entity_label`` in the projection fold.
    """
    raw = ev_obj.get(primary)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = ev_obj.get(alt)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, False
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned in ALLOWED_EDGE_LABELS:
            return cleaned, False
    return None, True


def _moved_rels() -> frozenset[str]:
    """Every edge type a supersede MOVES live (2a direct + 2b structural)."""
    from .projection import _supersede_moved_rels

    return _supersede_moved_rels()


def _structural_constants() -> tuple[
    frozenset[str], frozenset[str], frozenset[str], dict[str, str],
    frozenset[str],
]:
    """Read the structural vocabulary from its one home (projection.edges)."""
    from .projection.edges import (
        ID_ADDRESSED_STRUCTURAL_RELS,
        STRUCTURAL_REL_LABELS,
        STRUCTURAL_REPOINT_RELS,
        STRUCTURAL_WRITE_PREDICATES,
    )

    return (
        ID_ADDRESSED_STRUCTURAL_RELS,
        STRUCTURAL_REPOINT_RELS,
        STRUCTURAL_WRITE_PREDICATES,
        STRUCTURAL_REL_LABELS,
        ID_ADDRESSED_STRUCTURAL_RELS,
    )


@dataclass(frozen=True)
class EndpointLookup:
    """How a consumer resolves a folded typed endpoint back to a graph node.

    ``label`` is the typed identity's label; ``key`` its storage key (Event:
    ``eventId``; others: canonical ``id``/``url``); ``id_value`` the canonical
    ``id`` property token; ``alias_field``/``alias_value`` the mirrored read
    alias.  Projection uses this only to fetch the internal node id — every
    decision has already been made by the fold.
    """

    label: str | None
    key: str
    id_value: str | None = None
    alias_field: str | None = None
    alias_value: str | None = None
    raw: str | None = None
    pin: str | None = None
    legacy_fallback: bool = False


@dataclass(frozen=True)
class EdgeOp:
    """One graph-replay directive produced by the fold.

    ``kind`` is one of ``create``, ``delete``, ``old_delete``,
    ``repoint_delete_only_structural``, ``repoint_structural`` or
    ``repoint_move``.  ``payload`` carries the resolved endpoints, relation,
    attributes and the kernel's eligibility flags; the projection executes
    Cypher from it and never re-folds the journal.
    """

    kind: str
    seq: int
    event: dict
    payload: dict


@dataclass
class JournalFoldState:
    """Mutable accumulator for the pure reducer; ``fold_events`` returns the
    finalized state.

    The dataclass owns every index in one place so the snapshot, the truth
    readers and the projection replay plan cannot disagree about identity,
    aliases, tombstones or attributes.
    """

    # -- typed node state (incarnation-keyed typed identity) ----------------
    typed_nodes: dict[tuple[str, str], dict] = field(default_factory=dict)
    birth_seq: dict[tuple[str, str], int] = field(default_factory=dict)
    typed_birth: dict[tuple[str, str, int], tuple[str, str]] = field(default_factory=dict)
    nodes: dict[str, dict] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    by_label_id: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    by_id: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    by_label_alias: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    by_alias: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    by_key: dict[str, list[str]] = field(default_factory=dict)
    indexed_tokens: dict[tuple[str, str], tuple[str | None, str | None]] = field(default_factory=dict)

    # -- edges + lifecycle ---------------------------------------------------
    edges: dict[tuple, dict] = field(default_factory=dict)
    point_succ: dict[str, str] = field(default_factory=dict)
    supersede_last: dict[str, tuple[int, dict]] = field(default_factory=dict)
    last_deleted_typed: dict[tuple[str, str], int] = field(default_factory=dict)
    last_deleted_label_ids: dict[tuple[str, str], int] = field(default_factory=dict)
    last_deleted_raw: dict[str, int] = field(default_factory=dict)
    ever_registered_ids: set[str] = field(default_factory=set)
    ever_deleted_ids: set[str] = field(default_factory=set)
    alias_owners: dict[tuple[int, str], tuple] = field(default_factory=dict)
    owner_tkeys: dict[tuple[int, str], tuple[str, str]] = field(default_factory=dict)

    # -- pending direct-edge records + resolved replay plan ------------------
    direct_edge_events: list[tuple[int, dict]] = field(default_factory=list)
    direct_edge_ops: list[EdgeOp] = field(default_factory=list)
    replayed_at_terminal: set[tuple[str, str, tuple[str, str]]] = field(default_factory=set)
    _finalized: bool = False

    # -- live token model (one pass, alias-owner recording) ------------------
    live_tokens: dict[tuple[str, str], tuple[str | None, str | None]] = field(default_factory=dict)
    live_id: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    live_alias: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    live_order: dict[str, list[str]] = field(default_factory=dict)

    # -- token index helpers -------------------------------------------------
    def _add_index(self, index: dict, key, tkey: tuple[str, str]) -> None:
        bucket = index.get(key)
        if bucket is None:
            index[key] = {tkey}
        else:
            bucket.add(tkey)

    def _rem_index(self, index: dict, key, tkey: tuple[str, str]) -> None:
        bucket = index.get(key)
        if bucket is None:
            return
        bucket.discard(tkey)
        if not bucket:
            index.pop(key, None)

    def _node_tokens(self, label: str, key: str, props: dict) -> tuple[str | None, str | None]:
        raw_id = props.get("id")
        if isinstance(raw_id, str) and raw_id:
            id_val: str | None = raw_id
        elif raw_id is None:
            id_val = key
        else:
            id_val = None
        afield = ALIAS_FIELD_BY_LABEL.get(label)
        raw_alias = props.get(afield) if afield else None
        al_val = raw_alias if isinstance(raw_alias, str) and raw_alias else None
        return id_val, al_val

    def _unindex_node(self, tkey: tuple[str, str]) -> None:
        old = self.indexed_tokens.pop(tkey, None)
        if old is None:
            return
        lbl = tkey[0]
        old_id, old_al = old
        if old_id is not None:
            self._rem_index(self.by_label_id, (lbl, old_id), tkey)
            self._rem_index(self.by_id, old_id, tkey)
        if old_al is not None:
            self._rem_index(self.by_label_alias, (lbl, old_al), tkey)
            self._rem_index(self.by_alias, old_al, tkey)

    def _index_node(self, tkey: tuple[str, str], props: dict) -> None:
        self._unindex_node(tkey)
        lbl, nkey = tkey
        id_val, al_val = self._node_tokens(lbl, nkey, props)
        self.indexed_tokens[tkey] = (id_val, al_val)
        if id_val is not None:
            self._add_index(self.by_label_id, (lbl, id_val), tkey)
            self._add_index(self.by_id, id_val, tkey)
        if al_val is not None:
            self._add_index(self.by_label_alias, (lbl, al_val), tkey)
            self._add_index(self.by_alias, al_val, tkey)

    def _resolve_visible_key(self, key: str) -> str | None:
        if key in self.nodes:
            return key
        hits = self.by_alias.get(key)
        if not hits:
            return None
        ordered = sorted(
            hits,
            key=lambda item: (0 if item[0] == "Event" else 1, item[0], item[1]),
        )
        for _hlbl, hkey in ordered:
            if hkey in self.nodes:
                return hkey
        return None

    def _resolve_typed_endpoint(
        self,
        raw_id: str,
        raw_lbl: str | None,
        *,
        allow_alias: bool = True,
    ) -> tuple[tuple[str, str] | None, str]:
        """Tier-1 canonical ``id`` across candidate labels, then Tier-2 alias."""
        if raw_lbl is not None:
            id_hits = self.by_label_id.get((raw_lbl, raw_id))
        else:
            id_hits = self.by_id.get(raw_id)
        if id_hits:
            if len(id_hits) > 1:
                return None, "ambiguous"
            return next(iter(id_hits)), "resolved"
        if not allow_alias:
            return None, "missing"
        if raw_lbl is not None:
            alias_hits = self.by_label_alias.get((raw_lbl, raw_id))
        else:
            alias_hits = self.by_alias.get(raw_id)
        if alias_hits:
            if len(alias_hits) > 1:
                return None, "ambiguous"
            return next(iter(alias_hits)), "resolved"
        return None, "missing"

    def _resolve_tests_endpoint(
        self, raw_id: str, pin: str | None, pin_invalid: bool,
    ) -> tuple[tuple[str, str] | None, bool]:
        """#17200 pinned-first with all-label fallback, pure typed-state form.

        Returns ``(typed_endpoint|None, fell_back)``.  A forged ``tests`` label
        pin that misses falls back across all allowed labels so projection can
        record the kind mismatch; a non-``tests`` record never reaches here.
        """
        if pin_invalid:
            hit, status = self._resolve_typed_endpoint(raw_id, None, allow_alias=True)
            if status == "ambiguous":
                return None, True
            return hit, True
        if pin is not None:
            hit, status = self._resolve_typed_endpoint(raw_id, pin, allow_alias=True)
            if status == "ambiguous":
                return None, True
            if hit is not None:
                return hit, False
            hit2, status2 = self._resolve_typed_endpoint(raw_id, None, allow_alias=True)
            if status2 == "ambiguous":
                return None, True
            if hit2 is not None:
                return hit2, True
            return None, False
        hit, status = self._resolve_typed_endpoint(raw_id, None, allow_alias=True)
        if status == "ambiguous":
            return None, False
        return hit, False

    # -- live token model (historical alias ownership) -----------------------
    def _live_add_bucket(self, index: dict, key, tkey: tuple[str, str]) -> None:
        bucket = index.get(key)
        if bucket is None:
            index[key] = {tkey}
        else:
            bucket.add(tkey)

    def _live_rem_bucket(self, index: dict, key, tkey: tuple[str, str]) -> None:
        bucket = index.get(key)
        if bucket is None:
            return
        bucket.discard(tkey)
        if not bucket:
            index.pop(key, None)

    def _rem_live(self, tkey: tuple[str, str]) -> None:
        old = self.live_tokens.pop(tkey, None)
        if old is None:
            return
        lbl, ckey = tkey
        old_id, old_al = old
        if old_id is not None:
            self._live_rem_bucket(self.live_id, (lbl, old_id), tkey)
        if old_al is not None:
            self._live_rem_bucket(self.live_alias, (lbl, old_al), tkey)
        ord_list = self.live_order.get(ckey)
        if ord_list is not None:
            if lbl in ord_list:
                ord_list.remove(lbl)
            if not ord_list:
                self.live_order.pop(ckey, None)

    def _set_live(self, tkey: tuple[str, str], id_val: str | None,
                  al_val: str | None) -> None:
        self._rem_live(tkey)
        lbl, ckey = tkey
        self.live_tokens[tkey] = (id_val, al_val)
        if id_val is not None:
            self._live_add_bucket(self.live_id, (lbl, id_val), tkey)
        if al_val is not None:
            self._live_add_bucket(self.live_alias, (lbl, al_val), tkey)
        ord_list = self.live_order.get(ckey)
        if ord_list is None:
            self.live_order[ckey] = [lbl]
        else:
            if lbl in ord_list:
                ord_list.remove(lbl)
            ord_list.append(lbl)

    def _lookup_live(
        self, raw_val: str, cand_lbls: tuple[str, ...],
    ) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
        id_hits: set[tuple[str, str]] = set()
        for _lbl in cand_lbls:
            id_hits.update(self.live_id.get((_lbl, raw_val), ()))
        if id_hits:
            return id_hits, set()
        al_hits: set[tuple[str, str]] = set()
        for _lbl in cand_lbls:
            al_hits.update(self.live_alias.get((_lbl, raw_val), ()))
        return set(), al_hits

    # -- typed node mutations ------------------------------------------------
    def _drop_node(self, nid: str, *, pinned_label: str | None = None,
                   cur_seq: int = -1) -> None:
        branches = (pinned_label,) if pinned_label is not None else ALLOWED_EDGE_LABELS
        drop_typed: set[tuple[str, str]] = set()
        for blbl in branches:
            primary = self.by_label_id.get((blbl, nid))
            if primary:
                drop_typed.update(primary)
                continue
            if blbl == "Event":
                drop_typed.update(self.by_label_alias.get(("Event", nid), ()))
            elif blbl == "Source":
                legacy_srcs = [
                    tk for tk in self.by_label_alias.get(("Source", nid), ())
                    if self.typed_nodes.get(tk, {}).get("id") is None
                ]
                if len(legacy_srcs) == 1:
                    drop_typed.add(legacy_srcs[0])
        self.ever_deleted_ids.add(nid)
        for _lbl, _dk in drop_typed:
            self.ever_deleted_ids.add(_dk)
        _alias_noop = (
            not drop_typed
            and pinned_label is not None
            and bool(self.by_label_alias.get((pinned_label, nid)))
        )
        if cur_seq >= 0 and not _alias_noop:
            for tkey in drop_typed:
                self.last_deleted_typed[tkey] = cur_seq
                _idv, _alv = self.indexed_tokens.get(tkey, (None, None))
                _tok = _idv if isinstance(_idv, str) and _idv else tkey[1]
                self.last_deleted_label_ids[(tkey[0], _tok)] = cur_seq
            # A resolved delete tombstones the dropped storage key(s) only:
            # the raw id may be another node's storage key (an Event's eventId
            # vs a surviving Event's canonical key), and fanning the raw id out
            # would suppress that surviving node's edges.
            if not drop_typed:
                if pinned_label is not None:
                    self.last_deleted_typed[(pinned_label, nid)] = cur_seq
                    self.last_deleted_label_ids[(pinned_label, nid)] = cur_seq
                else:
                    for blbl in ALLOWED_EDGE_LABELS:
                        self.last_deleted_typed[(blbl, nid)] = cur_seq
                        self.last_deleted_label_ids[(blbl, nid)] = cur_seq
            self.last_deleted_raw[nid] = cur_seq
        affected_keys = {k for _lbl, k in drop_typed}
        for tkey in drop_typed:
            dlbl, dk = tkey
            self.typed_nodes.pop(tkey, None)
            self._unindex_node(tkey)
            self.typed_birth.pop(tkey, None)
            lbl_list = self.by_key.get(dk)
            if lbl_list is not None:
                if dlbl in lbl_list:
                    lbl_list.remove(dlbl)
                if not lbl_list:
                    self.by_key.pop(dk, None)
        if pinned_label is None:
            ck = self._resolve_visible_key(nid)
            if ck is not None and ck not in self.by_key:
                affected_keys.add(ck)
        for k in affected_keys:
            rem = self.by_key.get(k)
            if rem:
                s_lbl = rem[-1]
                self.nodes[k] = self.typed_nodes[(s_lbl, k)]
                self.labels[k] = s_lbl
            else:
                self.nodes.pop(k, None)
                self.labels.pop(k, None)
        for ek, ed in list(self.edges.items()):
            if (
                (ed.get("src_label"), ed.get("src")) in drop_typed
                or (ed.get("tgt_label"), ed.get("tgt")) in drop_typed
                or (
                    not drop_typed
                    and pinned_label is None
                    and (ed.get("src") == nid or ed.get("tgt") == nid)
                )
            ):
                self.edges.pop(ek, None)

    def _merge_node(self, nid: str, label: str, props: dict, *,
                    reset_terminal: bool = False, birth_seq: int | None = None) -> dict:
        cur = self.typed_nodes.get((label, nid))
        if isinstance(cur, dict):
            base_cur = (
                {k: v for k, v in cur.items()
                 if k not in ("status", "outdated", "validTo", "isClosed", "pipelineSlot")}
                if reset_terminal else cur
            )
            merged = {**base_cur, **props}
        else:
            merged = dict(props)
        if birth_seq is not None:
            self.birth_seq[(label, nid)] = birth_seq
            self.typed_birth[(label, nid, birth_seq)] = (label, nid)
        self.typed_nodes[(label, nid)] = merged
        self._index_node((label, nid), merged)
        self.ever_registered_ids.add(nid)
        for _tok_k in ("id", "url", "eventId"):
            _tok_v = merged.get(_tok_k)
            if isinstance(_tok_v, str) and _tok_v:
                self.ever_registered_ids.add(_tok_v)
        lbl_list = self.by_key.get(nid)
        if lbl_list is None:
            self.by_key[nid] = [label]
        else:
            if label in lbl_list:
                lbl_list.remove(label)
            lbl_list.append(label)
        self.nodes[nid] = merged
        self.labels[nid] = label
        return merged

    def _commit_node_update(self, nlbl: str, nkey: str, updated: dict) -> None:
        self.typed_nodes[(nlbl, nkey)] = updated
        self._index_node((nlbl, nkey), updated)
        if self.labels.get(nkey) == nlbl:
            self.nodes[nkey] = updated

    def _update_typed_node(self, target_lbl: str, raw_id: str, updater) -> None:
        hit, _st = self._resolve_typed_endpoint(
            raw_id, target_lbl,
            allow_alias=target_lbl in ("Event", "Source"))
        if hit is not None:
            nlbl, nkey = hit
            self._commit_node_update(
                nlbl, nkey, updater(dict(self.typed_nodes[(nlbl, nkey)])),
            )

    def incarnation_of(self, label: str, key: str) -> tuple[str, str, int] | None:
        """The current incarnation ``(label, canonical_key, birth_seq)``."""
        birth = self.birth_seq.get((label, key))
        if birth is None or (label, key) not in self.typed_nodes:
            return None
        return (label, key, birth)

    # -- historical endpoint owner -------------------------------------------
    def _parse_owner_pin(self, ev_obj: dict, primary: str,
                         alt: str) -> tuple[str | None, bool]:
        return _read_label(ev_obj, primary, alt)

    def _record_alias_owners(self, seq: int, ev: dict, etype: str) -> None:
        allowed = (*EPISTEMIC_LABELS, "Source")
        specs = [
            ("src", "source_label", "src_label"),
            ("tgt", "target_label", "tgt_label"),
        ]
        if etype == "DirectEdgeRepoint":
            specs.extend([
                ("old_src", "source_label", "src_label"),
                ("old_tgt", "target_label", "tgt_label"),
            ])
        for field_name, p1, p2 in specs:
            raw_val = ev.get(field_name)
            if not isinstance(raw_val, str) or not raw_val:
                continue
            pinned, inv = self._parse_owner_pin(ev, p1, p2)
            if inv:
                continue
            cand_lbls = (pinned,) if pinned is not None else allowed
            id_hits, al_hits = self._lookup_live(raw_val, cand_lbls)
            if id_hits:
                if len(id_hits) > 1:
                    self.alias_owners[(seq, field_name)] = ("ambiguous",)
                else:
                    hit_tk = next(iter(id_hits))
                    self.owner_tkeys[(seq, field_name)] = hit_tk
                    hit_id, hit_al = self.live_tokens[hit_tk]
                    if hit_id is not None:
                        self.alias_owners[(seq, field_name)] = ("id", hit_tk[0], hit_id)
                    elif hit_al is not None:
                        self.alias_owners[(seq, field_name)] = ("alias", hit_tk[0], hit_al)
                    else:
                        self.alias_owners[(seq, field_name)] = ("no_alias",)
                continue
            if len(al_hits) == 1:
                hit_tk = next(iter(al_hits))
                self.owner_tkeys[(seq, field_name)] = hit_tk
                hit_id, hit_al = self.live_tokens[hit_tk]
                if hit_id is not None:
                    self.alias_owners[(seq, field_name)] = ("id", hit_tk[0], hit_id)
                elif hit_al is not None:
                    self.alias_owners[(seq, field_name)] = ("alias", hit_tk[0], hit_al)
                else:
                    self.alias_owners[(seq, field_name)] = ("no_alias",)
            elif len(al_hits) > 1:
                self.alias_owners[(seq, field_name)] = ("ambiguous",)
            else:
                self.alias_owners[(seq, field_name)] = ("no_alias",)

    def _resolve_ep_at_seq(
        self,
        ev_seq: int,
        field_name: str,
        raw_id: str,
        lbl_hint: str | None,
        *,
        allow_legacy_point_fallback: bool,
    ) -> tuple[tuple[str, str] | None, str]:
        owner = self.alias_owners.get((ev_seq, field_name))
        if owner == ("ambiguous",):
            return None, "ambiguous"
        if owner is not None and owner[0] == "id":
            return self._resolve_typed_endpoint(owner[2], owner[1], allow_alias=False)
        if owner is not None and owner[0] == "alias":
            return self._resolve_typed_endpoint(owner[2], owner[1], allow_alias=True)
        hit, status = self._resolve_typed_endpoint(raw_id, lbl_hint, allow_alias=False)
        if status == "ambiguous":
            return None, "ambiguous"
        if hit is not None:
            return hit, "resolved"
        if (
            lbl_hint is None
            and allow_legacy_point_fallback
            and raw_id not in self.ever_registered_ids
            and raw_id not in self.ever_deleted_ids
        ):
            return ("Point", raw_id), "resolved"
        return None, "missing"

    # -- endpoint lookup for replay consumers --------------------------------
    def _lookup_for(self, tkey: tuple[str, str] | None,
                    raw_id: str | None = None,
                    pin: str | None = None) -> EndpointLookup | None:
        if tkey is None:
            return None
        lbl, key = tkey
        props = self.typed_nodes.get(tkey)
        if props is not None:
            id_val, al_val = self.indexed_tokens.get(tkey, (None, None))
        else:
            id_val = key
            al_val = None
        return EndpointLookup(
            label=lbl,
            key=key,
            id_value=id_val,
            alias_field=ALIAS_FIELD_BY_LABEL.get(lbl),
            alias_value=al_val,
            raw=raw_id,
            pin=pin,
            legacy_fallback=(props is None and pin is None),
        )

    def to_snapshot(self) -> dict:
        """The bounded read-only snapshot shape consumed by truth readers."""
        return snapshot_from_state(self)

    def _absent_between_incarnations(
        self, ev_seq: int, tkey: tuple[str, str],
    ) -> bool:
        """True when the record sits in a dead window: after a hard delete of
        this typed identity and BEFORE the current incarnation's birth."""
        birth = self.birth_seq.get(tkey)
        if birth is None:
            return False
        id_val, _al = self.indexed_tokens.get(tkey, (None, None))
        tok = id_val if isinstance(id_val, str) and id_val else tkey[1]
        del_seq = max(
            self.last_deleted_typed.get(tkey, -1),
            self.last_deleted_label_ids.get((tkey[0], tok), -1),
        )
        return del_seq >= 0 and del_seq < ev_seq < birth

    def _suppressed_at(
        self, ev_seq: int, tkey: tuple[str, str], raw_id: str,
        lbl_hint: str | None, *, allow_raw: bool,
    ) -> bool:
        id_val, _al = self.indexed_tokens.get(tkey, (None, None))
        _tok = id_val if isinstance(id_val, str) and id_val else raw_id
        if ev_seq < self.last_deleted_label_ids.get((tkey[0], _tok), -1):
            return True
        _birth = self.birth_seq.get(tkey)
        _raw_del = self.last_deleted_raw.get(raw_id, -1)
        if (_birth is not None and _raw_del >= 0
                and _raw_del < ev_seq < _birth):
            return True
        return (
            ev_seq < self.last_deleted_typed.get(tkey, -1)
            or self._absent_between_incarnations(ev_seq, tkey)
            or (
                allow_raw
                and lbl_hint is None
                and tkey not in self.typed_nodes
                and ev_seq < _raw_del
            )
        )

    # -- replay plan helpers -------------------------------------------------
    def _emit(self, kind: str, seq: int, event: dict, payload: dict) -> None:
        self.direct_edge_ops.append(EdgeOp(kind=kind, seq=seq, event=event, payload=payload))

    @staticmethod
    def _attrs_from(ev: dict) -> dict:
        from .projection.edges import DIRECT_EDGE_ATTR_KEYS

        return {k: ev[k] for k in DIRECT_EDGE_ATTR_KEYS if k in ev}


def _update_live_for_event(state: JournalFoldState, raw_ev: dict, ev: dict,
                           etype: str) -> None:
    """Advance the historical live-token index (one pass, no edge fold)."""
    alias_fields = ALIAS_FIELD_BY_LABEL
    allowed = (*EPISTEMIC_LABELS, "Source")
    if etype in ("PointAdded", "OperatorAdded", "PointPromoted", "OperatorPromoted"):
        pt = raw_ev.get("point")
        if isinstance(pt, dict):
            pid = pt.get("id")
            if isinstance(pid, str) and pid:
                state._set_live(("Point", pid), pid, None)
            if etype in ("PointAdded", "PointPromoted") and isinstance(pt.get("sources"), list):
                for src_u in pt["sources"]:
                    if (
                        isinstance(src_u, str)
                        and src_u
                        and not state.live_alias.get(("Source", src_u))
                    ):
                        state._set_live(("Source", src_u), None, src_u)
    elif etype == "ObjectRegistered":
        oid = ev.get("id")
        if isinstance(oid, str) and oid:
            state._set_live(("Object", oid), oid, None)
    elif etype == "SubjectAdded":
        sid = ev.get("id")
        if isinstance(sid, str) and sid:
            if "url" in ev:
                raw_url = ev.get("url")
                al_val = raw_url if isinstance(raw_url, str) and raw_url else None
            else:
                prev = state.live_tokens.get(("Subject", sid))
                al_val = prev[1] if prev else None
            state._set_live(("Subject", sid), sid, al_val)
    elif etype == "EventRecorded":
        src_ev = ev.get("event") if isinstance(ev.get("event"), dict) else ev
        eid = src_ev.get("id")
        ev_id = src_ev.get("eventId")
        id_val = eid if isinstance(eid, str) and eid else (ev_id if isinstance(ev_id, str) and ev_id else None)
        ckey = None
        prev_al = None
        if id_val is not None:
            hits = state.live_id.get(("Event", id_val))
            if hits and len(hits) == 1:
                tk = next(iter(hits))
                ckey = tk[1]
                prev = state.live_tokens.get(tk)
                prev_al = prev[1] if prev else None
        if ev_id is None and prev_al:
            ev_id = prev_al
        al_val = ev_id if isinstance(ev_id, str) and ev_id else id_val
        if id_val is not None or al_val is not None:
            ckey = ckey or al_val or id_val
            state._set_live(("Event", ckey), id_val, al_val)
    elif etype in ("DocumentCreated", "SourceCreated"):
        raw_id = ev.get("id") if isinstance(ev.get("id"), str) and ev.get("id") else None
        raw_url = ev.get("url") if isinstance(ev.get("url"), str) and ev.get("url") else None
        if raw_id is not None and raw_url is None:
            prev = state.live_tokens.get(("Source", raw_id))
            if prev and prev[1]:
                raw_url = prev[1]
        if raw_id is None and raw_url is not None:
            hits = state.live_alias.get(("Source", raw_url))
            if hits and len(hits) == 1:
                prev_tk = next(iter(hits))
                prev = state.live_tokens.get(prev_tk)
                if prev and prev[0]:
                    raw_id = prev[0]
        if raw_id is not None or raw_url is not None:
            ckey = raw_id or raw_url
            if raw_id is not None and raw_url is not None and raw_url != raw_id:
                old_stub = state.live_tokens.get(("Source", raw_url))
                if old_stub is not None and old_stub[0] is None:
                    state._rem_live(("Source", raw_url))
            state._set_live(("Source", ckey), raw_id, raw_url)
    elif etype == "PointsMerged":
        for mid in _merged_point_ids(ev):
            if mid:
                state._rem_live(("Point", mid))
    elif etype == "EntityMutated":
        nid = ev.get("id")
        if not isinstance(nid, str) or not nid:
            return
        if ev.get("op") == "delete":
            if ev.get("cache_tier") == "record_only":
                return
            pinned, inv = _read_canonical_label(ev, "label", "entity_label")
            branches = allowed if inv else (
                (pinned,) if pinned is not None else allowed
            )
            drop: set[tuple[str, str]] = set()
            for blbl in branches:
                primary = state.live_id.get((blbl, nid))
                if primary:
                    drop.update(primary)
                    continue
                if blbl == "Event":
                    drop.update(state.live_alias.get(("Event", nid), ()))
                elif blbl == "Source":
                    legacy_srcs = [
                        tk for tk in state.live_alias.get(("Source", nid), ())
                        if state.live_tokens.get(tk, (None, None))[0] is None
                    ]
                    if len(legacy_srcs) == 1:
                        drop.add(legacy_srcs[0])
            for tkey in drop:
                state._rem_live(tkey)
        elif isinstance(ev.get("state"), dict):
            pinned, inv = _read_canonical_label(ev, "label", "entity_label")
            if inv:
                return
            st = ev["state"]
            if pinned is not None:
                if pinned in ("Event", "Source"):
                    id_hits, al_hits = state._lookup_live(nid, (pinned,))
                    target = (
                        next(iter(id_hits))
                        if len(id_hits) == 1
                        else (next(iter(al_hits)) if not id_hits and len(al_hits) == 1 else None)
                    )
                else:
                    id_hits = state.live_id.get((pinned, nid), set())
                    target = next(iter(id_hits)) if len(id_hits) == 1 else None
            else:
                id_hits = set()
                for _lbl in allowed:
                    id_hits.update(state.live_id.get((_lbl, nid), ()))
                if len(id_hits) == 1:
                    target = next(iter(id_hits))
                else:
                    target = None
                    if not id_hits:
                        for _lbl in ("Event", "Source"):
                            _ah = state.live_alias.get((_lbl, nid), ())
                            if _ah:
                                if len(_ah) == 1:
                                    target = next(iter(_ah))
                                break
                    if target is None:
                        ord_list = state.live_order.get(nid)
                        if ord_list:
                            _cand = (ord_list[-1], nid)
                            if _cand in state.live_tokens:
                                target = _cand
            if target is not None and target in state.live_tokens:
                cur_id, cur_al = state.live_tokens[target]
                new_id = cur_id
                if "id" in st:
                    raw_new_id = st.get("id")
                    new_id = raw_new_id if isinstance(raw_new_id, str) and raw_new_id else None
                new_al = cur_al
                afield = alias_fields.get(target[0])
                if afield and afield in st:
                    raw_new_al = st.get(afield)
                    new_al = raw_new_al if isinstance(raw_new_al, str) and raw_new_al else None
                state._set_live(target, new_id, new_al)


def reduce_event(state: JournalFoldState, raw_event: Any, seq: int = 0) -> JournalFoldState:
    """Pure ``(State, Event) -> State`` transition for one journal record.

    Updates the historical live-token index, records direct-edge endpoint
    owners at ``seq``, and advances typed node state.  Direct edge records are
    queued for :func:`finalize_state` (which must see the journal's final
    supersede and delete boundaries).  Zero I/O.
    """
    if not isinstance(raw_event, dict):
        return state
    ev = normalize_event(raw_event)
    etype = raw_event.get("type") or ev.get("type")

    if etype == "SubjectAdded" and not valid_subject_name(ev.get("name")):
        return state

    # 1. Historical live-token model + alias-owner recording at journal seq.
    _update_live_for_event(state, raw_event, ev, etype)
    if etype in ("DirectEdgeCreated", "DirectEdgeDeleted", "DirectEdgeRepoint"):
        state._record_alias_owners(seq, ev, etype)

    envelope = ENVELOPE_KEYS
    if etype in ("PointAdded", "OperatorAdded", "PointPromoted", "OperatorPromoted"):
        pt = raw_event.get("point")
        if not isinstance(pt, dict):
            return state
        pid = pt.get("id")
        if not isinstance(pid, str) or not pid:
            return state
        base = {k: v for k, v in pt.items() if k != "operator"}
        _evidence_fold = False
        if etype in ("PointAdded", "OperatorAdded"):
            from .projection import record_is_evidence_fold

            _evidence_fold = record_is_evidence_fold(raw_event)
        _is_new_incarnation = (
            etype in ("PointAdded", "OperatorAdded") and not _evidence_fold
        )
        _birth = seq if (
            not _evidence_fold and ("Point", pid) not in state.typed_nodes
        ) else None
        if etype == "PointPromoted":
            # #6239: a Point promotion is a same-node draft->live snapshot; over
            # a status it could not have overwritten live (a supersede is
            # terminal) the status column is a no-op. OperatorPromoted is not
            # gated here — graph replay and the reference fold let it restore
            # status='live'.
            from .projection.entities import promote_status_applies

            _prior_status = state.typed_nodes.get(("Point", pid), {}).get("status")
            if not promote_status_applies(_prior_status):
                base.pop("status", None)
        merged = state._merge_node(
            pid, "Point", base,
            reset_terminal=_is_new_incarnation, birth_seq=_birth)
        if _is_new_incarnation:
            state.supersede_last.pop(pid, None)
        op_desc = pt.get("operator") if isinstance(pt.get("operator"), dict) else None
        if op_desc:
            op_type = op_desc.get("op_type") or "IMPL"
            inputs = op_desc.get("inputs") or []
            is_real_op = (
                merged.get("is_operator") is True
                or merged.get("op_type") is not None
            )
            if is_real_op:
                rel = op_type
                if op_type == "coherence":
                    rel = "IMPL"
                for idx, inp in enumerate(inputs):
                    if not isinstance(inp, str) or not inp:
                        continue
                    tgt_lbl = state.labels.get(
                        state._resolve_visible_key(inp) or inp, "Point")
                    key = (_norm_rel(rel), pid, inp, "Point", tgt_lbl, idx)
                    state.edges[key] = {
                        "rel": rel, "src": pid, "tgt": inp,
                        "src_label": "Point",
                        "tgt_label": state.labels.get(
                            state._resolve_visible_key(inp) or inp, "Point"),
                        "idx": idx,
                        "direction": merged.get("direction"),
                        "weight": None,
                        "label": merged.get("label"),
                        "confidence": None,
                    }
            else:
                from .ep import mechanism_rel_type as _mech_rel_type
                from .projection.entities import (
                    has_usable_mitigation_strength,
                    is_non_operator_payload,
                )

                if (is_non_operator_payload(base)
                        and has_usable_mitigation_strength(base)
                        and _mech_rel_type(op_type) == "IMPL"):
                    for inp in inputs:
                        if not isinstance(inp, str) or not inp:
                            continue
                        key = ("mitigated_by", inp, pid, "Point", "Point", 0)
                        state.edges[key] = {
                            "rel": "mitigated_by", "src": inp, "tgt": pid,
                            "src_label": "Point", "tgt_label": "Point",
                            "idx": 0, "direction": None, "weight": None,
                            "label": None, "confidence": None,
                        }
    elif etype in ("DedupeRecorded", "DedupeRejected"):
        from .projection import _dedupe_review_props, _store_holds_prop_value

        pid, updates = _dedupe_review_props(ev)
        if pid:
            def _apply_dedupe_review(cur: dict, _updates=updates) -> dict:
                for field, value in _updates.items():
                    if value is None or not _store_holds_prop_value(value):
                        cur.pop(field, None)
                    else:
                        cur[field] = value
                return cur
            state._update_typed_node("Point", pid, _apply_dedupe_review)
    elif etype in ("PointRevised", "OperatorAnnotated"):
        pid = ev.get("id")
        if isinstance(pid, str) and pid:
            def _apply_pt_update(cur: dict, _ev=ev, _et=etype) -> dict:
                _skip_point = isinstance(_ev.get("point"), dict)
                for k, v in _ev.items():
                    if k in envelope or k == "id" or (_skip_point and k == "point"):
                        continue
                    if k == "new_content":
                        if v is not None:
                            cur["content"] = v
                    elif (_et == "OperatorAnnotated"
                          and k in ("bias", "precision", "consistency", "directness")):
                        pref = f"annotator_{k}"
                        if pref not in _ev:
                            cur[pref] = v
                    else:
                        cur[k] = v
                return cur
            state._update_typed_node("Point", pid, _apply_pt_update)
    elif etype == "PointRetracted":
        pid = ev.get("id")
        if isinstance(pid, str) and pid:
            vto = ev.get("valid_to")

            def _apply_retract(cur: dict, _vto=vto) -> dict:
                cur["status"] = "retracted"
                if _vto is not None:
                    cur["validTo"] = _vto
                return cur
            state._update_typed_node("Point", pid, _apply_retract)
    elif etype == "PointSuperseded":
        pid = ev.get("id")
        if isinstance(pid, str) and pid:
            state.supersede_last[pid] = (seq, ev)
            state._update_typed_node(
                "Point", pid,
                lambda cur: {**cur, "status": "superseded", "outdated": True},
            )
    elif etype == "PointInvalidated":
        pid = ev.get("id")
        if isinstance(pid, str) and pid:
            state._update_typed_node(
                "Point", pid,
                lambda cur: {**cur, "outdated": True},
            )
    elif etype == "PointsMerged":
        for mid in _merged_point_ids(ev):
            state._drop_node(mid, pinned_label="Point", cur_seq=seq)
    elif etype == "ObjectRegistered":
        oid = ev.get("id")
        if isinstance(oid, str) and oid:
            props = {k: v for k, v in ev.items()
                     if k not in envelope and k != "id"}
            props["id"] = oid
            state._merge_node(
                oid, "Object", props,
                birth_seq=seq if ("Object", oid) not in state.typed_nodes else None)
    elif etype == "SubjectAdded":
        sid = ev.get("id")
        if isinstance(sid, str) and sid:
            props = {k: v for k, v in ev.items()
                     if k not in envelope and k != "id"}
            props["id"] = sid
            existing = state.typed_nodes.get(("Subject", sid))
            state._merge_node(
                sid, "Subject", subject_registration_props(existing, props),
                birth_seq=seq if existing is None else None)
    elif etype == "EventRecorded":
        src_ev = (ev.get("event")
                  if isinstance(ev.get("event"), dict) else ev)
        eid = src_ev.get("id") or src_ev.get("eventId")
        ev_id = src_ev.get("eventId")
        existing_key = None
        if isinstance(eid, str) and eid:
            id_hits = state.by_label_id.get(("Event", eid))
            if id_hits and len(id_hits) == 1:
                existing_key = next(iter(id_hits))[1]
        if ev_id is None and existing_key is not None:
            _prev = state.typed_nodes.get(("Event", existing_key)) or {}
            ev_id = _prev.get("eventId") or existing_key
        if ev_id is None:
            ev_id = eid
        if isinstance(eid, str) or isinstance(ev_id, str):
            canonical = existing_key if existing_key is not None else (
                ev_id if isinstance(ev_id, str) else eid)
            props = {k: v for k, v in src_ev.items() if k not in envelope}
            props["id"] = eid or canonical
            props["eventId"] = ev_id or canonical
            state._merge_node(
                canonical, "Event", props,
                birth_seq=seq if ("Event", canonical) not in state.typed_nodes else None)
    elif etype in ("DocumentCreated", "SourceCreated"):
        sid = ev.get("id") or ev.get("url")
        if isinstance(sid, str) and sid:
            props = {k: v for k, v in ev.items() if k not in envelope}
            if "documentKind" not in props and "document_kind" in props:
                props["documentKind"] = props["document_kind"]
            props.setdefault("id", sid)
            state._merge_node(
                sid, "Source", props,
                birth_seq=seq if ("Source", sid) not in state.typed_nodes else None)
    elif etype == "EntityMutated":
        nid = ev.get("id")
        if isinstance(nid, str) and nid:
            if ev.get("op") == "delete":
                if ev.get("cache_tier") != "record_only":
                    _del_lbl, _del_inv = _read_canonical_label(ev, "label", "entity_label")
                    state._drop_node(nid, pinned_label=_del_lbl, cur_seq=seq)
            elif isinstance(ev.get("state"), dict):
                upd_lbl, _upd_inv = _read_canonical_label(ev, "label", "entity_label")
                _state = ev["state"]
                if upd_lbl is not None:
                    state._update_typed_node(
                        upd_lbl, nid, lambda cur, _s=_state: {**cur, **_s},
                    )
                elif not _upd_inv:
                    hit, status = state._resolve_typed_endpoint(
                        nid, None, allow_alias=False)
                    if hit is None and status == "missing":
                        for _lbl in ("Event", "Source"):
                            _h, _st = state._resolve_typed_endpoint(
                                nid, _lbl, allow_alias=True)
                            if _h is not None:
                                hit = _h
                                break
                    if hit is not None:
                        nlbl, nkey = hit
                        state._commit_node_update(
                            nlbl, nkey,
                            {**state.typed_nodes[(nlbl, nkey)], **_state},
                        )
                    elif status == "ambiguous":
                        ck = state._resolve_visible_key(nid)
                        if ck is not None and (state.labels.get(ck), ck) in state.typed_nodes:
                            state._commit_node_update(
                                state.labels[ck], ck,
                                {**state.typed_nodes[(state.labels[ck], ck)], **_state},
                            )
    elif etype in ("DirectEdgeCreated", "DirectEdgeDeleted", "DirectEdgeRepoint"):
        if etype == "DirectEdgeRepoint" and (seq, "tgt") not in state.owner_tkeys:
            _rel = ev.get("edge_type")
            _rel_s = _rel.strip() if isinstance(_rel, str) else ""
            from .projection.edges import ID_ADDRESSED_STRUCTURAL_RELS

            if _rel_s and _rel_s not in ID_ADDRESSED_STRUCTURAL_RELS:
                _tlbl, _tinv = _read_label(ev, "target_label", "tgt_label")
                _tgt = ev.get("tgt")
                if (not _tinv and _tlbl in ("Subject", "Object", "Event")
                        and isinstance(_tgt, str) and _tgt):
                    _hits = [
                        tkey for tkey, pr in state.typed_nodes.items()
                        if tkey[0] == _tlbl and pr.get("name") == _tgt
                    ]
                    if len(_hits) == 1:
                        state.owner_tkeys[(seq, "tgt")] = _hits[0]
        state.direct_edge_events.append((seq, ev))
    return state


def finalize_state(state: JournalFoldState) -> JournalFoldState:
    """Two-pass edge fold + replay-plan emission (idempotent)."""
    if state._finalized:
        return state
    state._finalized = True

    (
        ID_ADDRESSED_STRUCTURAL_RELS,
        STRUCTURAL_REPOINT_RELS,
        STRUCTURAL_WRITE_PREDICATES,
        STRUCTURAL_REL_LABELS,
        _,
    ) = _structural_constants()
    moved_rels = _moved_rels()

    for _oid, (_, _sev) in state.supersede_last.items():
        _nid = _sev.get("new_id")
        if isinstance(_nid, str) and _nid and _nid != _oid:
            state.point_succ[_oid] = _nid

    def _final_point(pid: str) -> str:
        seen: set[str] = set()
        while pid in state.point_succ and pid not in seen:
            seen.add(pid)
            pid = state.point_succ[pid]
        return pid

    def _is_terminal_point(pid: str) -> bool:
        pt = state.typed_nodes.get(("Point", pid))
        if pt is None:
            return True
        return is_terminal_status(
            pt.get("status"),
            bool(pt.get("outdated")),
            is_closed=pt.get("isClosed"),
            stage_slot=pt.get("pipelineSlot"),
        )

    def _put_edge(key: tuple, base: dict, ev: dict) -> None:
        """Merge explicitly supplied attrs into an existing typed edge
        (SET += semantics: omitted keys preserve prior values)."""
        cur = state.edges.get(key)
        if cur is None:
            cur = dict(base)
            for _ak in ("direction", "weight", "label", "confidence"):
                cur.setdefault(_ak, None)
            state.edges[key] = cur
        from .projection.edges import DIRECT_EDGE_ATTR_KEYS

        for _ak in DIRECT_EDGE_ATTR_KEYS:
            if _ak in ev:
                cur[_ak] = ev[_ak]

    def _edge_matches(ed: dict, norm_rel: str, match_src: tuple, match_tgt: tuple) -> bool:
        return (
            _norm_rel(ed.get("rel") or "") == norm_rel
            and ed.get("src") == match_src[1]
            and ed.get("tgt") == match_tgt[1]
            and (match_src[0] is None or ed.get("src_label") == match_src[0])
            and (match_tgt[0] is None or ed.get("tgt_label") == match_tgt[0])
        )

    for ev_seq, ev in state.direct_edge_events:
        etype = ev.get("type")
        if etype == "DirectEdgeCreated":
            rel = ev.get("edge_type") or ev.get("rel_type")
            src = ev.get("src")
            tgt = ev.get("tgt")
            if not (isinstance(rel, str) and rel.strip()
                    and isinstance(src, str) and isinstance(tgt, str)):
                continue
            rel_str = rel.strip()
            norm_rel = _norm_rel(rel_str)
            src_lbl_hint, src_lbl_inv = _read_label(ev, "source_label", "src_label")
            tgt_lbl_hint, tgt_lbl_inv = _read_label(ev, "target_label", "tgt_label")
            is_tests = rel_str == "tests"
            pin_invalid = src_lbl_inv or tgt_lbl_inv
            if pin_invalid and not is_tests:
                continue
            if src == tgt:
                continue
            try:
                idx = int(ev.get("idx") or 0)
            except (TypeError, ValueError):
                idx = 0
            attrs = state._attrs_from(ev)

            if is_tests:
                # #17200: a tests record may carry a forged label pin; resolve
                # the ACTUAL layers so the projection records the mismatch,
                # while the snapshot only materializes a valid pinned edge.
                snap_src, _ = state._resolve_ep_at_seq(
                    ev_seq, "src", src, src_lbl_hint,
                    allow_legacy_point_fallback=True,
                )
                snap_tgt, _ = state._resolve_ep_at_seq(
                    ev_seq, "tgt", tgt, tgt_lbl_hint,
                    allow_legacy_point_fallback=True,
                )
                tgt_props = (state.typed_nodes.get(snap_tgt, {})
                             if snap_tgt is not None else {})
                tgt_is_op = (
                    bool(tgt_props.get("is_operator"))
                    or tgt_props.get("op_type") is not None
                )
                snap_shape_ok = (
                    snap_src is not None and snap_tgt is not None
                    and snap_src[0] in ("Object", "Event")
                    and snap_tgt[0] == "Point"
                    and not tgt_is_op
                )
                snap_ok = (
                    not pin_invalid and snap_shape_ok
                    and not state._suppressed_at(
                        ev_seq, snap_src, src, src_lbl_hint, allow_raw=True)
                    and not state._suppressed_at(
                        ev_seq, snap_tgt, tgt, tgt_lbl_hint, allow_raw=True)
                )
                if snap_ok:
                    src_lbl, src_key = snap_src
                    tgt_lbl, tgt_key = snap_tgt
                    if rel_str in SUPERSEDE_DIRECT_RELS and (
                        (src_lbl == "Point" and src_key in state.point_succ)
                        or (tgt_lbl == "Point" and tgt_key in state.point_succ)
                    ):
                        snap_ok = False
                    elif rel_str in moved_rels and src_lbl == "Point" and src_key in state.point_succ:
                        sup_at = state.supersede_last.get(src_key)
                        if sup_at is None or ev_seq < sup_at[0]:
                            snap_ok = False
                    if snap_ok:
                        key = (norm_rel, src_key, tgt_key, src_lbl, tgt_lbl, idx)
                        _put_edge(key, {
                            "rel": rel_str, "src": src_key, "tgt": tgt_key,
                            "src_label": src_lbl, "tgt_label": tgt_lbl, "idx": idx,
                        }, ev)
                        if src_lbl == "Point" and src_key in state.point_succ:
                            state.replayed_at_terminal.add(
                                (src_key, norm_rel, (tgt_lbl, tgt_key)))
                # Projection plan: tests diagnostics need the fallback result.
                t_src, t_src_fb = state._resolve_tests_endpoint(
                    src, src_lbl_hint, src_lbl_inv)
                t_tgt, t_tgt_fb = state._resolve_tests_endpoint(
                    tgt, tgt_lbl_hint, tgt_lbl_inv)
                if t_src is None or t_tgt is None:
                    continue
                if (
                    state._suppressed_at(ev_seq, t_src, src, src_lbl_hint, allow_raw=True)
                    or state._suppressed_at(ev_seq, t_tgt, tgt, tgt_lbl_hint, allow_raw=True)
                ):
                    continue
                state._emit("create", ev_seq, ev, {
                    "rel": rel_str,
                    "norm_rel": norm_rel,
                    "raw_src": src,
                    "raw_tgt": tgt,
                    "src_pin": src_lbl_hint,
                    "tgt_pin": tgt_lbl_hint,
                    "pin_invalid": pin_invalid,
                    "is_tests": True,
                    "src_lookup": state._lookup_for(t_src, src, src_lbl_hint),
                    "tgt_lookup": state._lookup_for(t_tgt, tgt, tgt_lbl_hint),
                    "pinned_fallback": bool(
                        src_lbl_inv or tgt_lbl_inv or t_src_fb or t_tgt_fb),
                    "idx": idx,
                    "attrs": attrs,
                    "record_at_terminal": bool(
                        t_src[0] == "Point" and t_src[1] in state.point_succ),
                })
                continue

            resolved_src, _src_st = state._resolve_ep_at_seq(
                ev_seq, "src", src, src_lbl_hint,
                allow_legacy_point_fallback=True,
            )
            resolved_tgt, _tgt_st = state._resolve_ep_at_seq(
                ev_seq, "tgt", tgt, tgt_lbl_hint,
                allow_legacy_point_fallback=True,
            )
            if (resolved_tgt is None and tgt_lbl_hint == "Subject"
                    and isinstance(tgt, str) and tgt):
                # #9833: pass-2 materializes an aboutSubject stub for a Point
                # snapshot's aboutEntities name; mirror that stub in the fold.
                for (lbl, _k), pr in state.typed_nodes.items():
                    if lbl != "Point":
                        continue
                    _about = pr.get("aboutEntities") or pr.get("about_entities")
                    if isinstance(_about, (list, tuple)) and tgt in _about:
                        resolved_tgt = ("Subject", tgt)
                        break

            def _lookup_or_pin(tkey, raw, pin):
                if tkey is not None:
                    return state._lookup_for(tkey, raw, pin)
                if pin is not None and isinstance(raw, str) and raw:
                    return EndpointLookup(
                        label=pin, key=raw, id_value=raw,
                        alias_field=ALIAS_FIELD_BY_LABEL.get(pin),
                        alias_value=raw if pin in ("Event", "Subject", "Source") else None,
                        raw=raw, pin=pin)
                return None

            _src_lookup = _lookup_or_pin(resolved_src, src, src_lbl_hint)
            _tgt_lookup = _lookup_or_pin(resolved_tgt, tgt, tgt_lbl_hint)
            if _src_lookup is None or _tgt_lookup is None:
                continue
            if resolved_src is None or resolved_tgt is None:
                state._emit("create", ev_seq, ev, {
                    "rel": rel_str,
                    "norm_rel": norm_rel,
                    "raw_src": src,
                    "raw_tgt": tgt,
                    "src_pin": src_lbl_hint,
                    "tgt_pin": tgt_lbl_hint,
                    "pin_invalid": False,
                    "is_tests": False,
                    "src_lookup": _src_lookup,
                    "tgt_lookup": _tgt_lookup,
                    "pinned_fallback": False,
                    "idx": idx,
                    "attrs": attrs,
                    "record_at_terminal": False,
                })
                continue
            if (
                state._suppressed_at(ev_seq, resolved_src, src, src_lbl_hint, allow_raw=True)
                or state._suppressed_at(ev_seq, resolved_tgt, tgt, tgt_lbl_hint, allow_raw=True)
            ):
                continue
            src_lbl, src_key = resolved_src
            tgt_lbl, tgt_key = resolved_tgt
            if rel_str in SUPERSEDE_DIRECT_RELS and (
                (src_lbl == "Point" and src_key in state.point_succ)
                or (tgt_lbl == "Point" and tgt_key in state.point_succ)
            ):
                continue
            if rel_str in moved_rels and src_lbl == "Point" and src_key in state.point_succ:
                sup_at = state.supersede_last.get(src_key)
                if sup_at is None or ev_seq < sup_at[0]:
                    continue
            key = (norm_rel, src_key, tgt_key, src_lbl, tgt_lbl, idx)
            _put_edge(key, {
                "rel": rel_str, "src": src_key, "tgt": tgt_key,
                "src_label": src_lbl, "tgt_label": tgt_lbl, "idx": idx,
            }, ev)
            # Deletion discards the edge and its witnesses together. Publish
            # each immutable snapshot to the same replay plan the cache uses.
            token = ev.get("carrierToken")
            if norm_rel == "hasMember" and isinstance(token, str) and token:
                edge = state.edges[key]
                tokens = edge.get("carrierTokens", [])
                if token not in tokens:
                    tokens = [*tokens, token]
                edge["carrierTokens"] = attrs["carrierTokens"] = tokens
            state.edges[key]["raw_src"] = src
            state.edges[key]["raw_tgt"] = tgt
            record_at_terminal = bool(src_lbl == "Point" and src_key in state.point_succ)
            if record_at_terminal:
                state.replayed_at_terminal.add((src_key, norm_rel, (tgt_lbl, tgt_key)))
            state._emit("create", ev_seq, ev, {
                "rel": rel_str,
                "norm_rel": norm_rel,
                "raw_src": src,
                "raw_tgt": tgt,
                "src_pin": src_lbl_hint,
                "tgt_pin": tgt_lbl_hint,
                "pin_invalid": False,
                "is_tests": False,
                "src_lookup": _src_lookup,
                "tgt_lookup": _tgt_lookup,
                "pinned_fallback": False,
                "idx": idx,
                "attrs": attrs,
                "record_at_terminal": record_at_terminal,
            })

        elif etype == "DirectEdgeDeleted":
            rel = ev.get("edge_type") or ev.get("rel_type")
            src = ev.get("src")
            tgt = ev.get("tgt")
            if not (isinstance(rel, str) and rel.strip()
                    and isinstance(src, str) and isinstance(tgt, str)):
                continue
            norm_rel = _norm_rel(rel.strip())
            if norm_rel not in STRUCTURAL_WRITE_PREDICATES:
                continue
            del_src_lbl, del_src_inv = _read_label(ev, "source_label", "src_label")
            del_tgt_lbl, del_tgt_inv = _read_label(ev, "target_label", "tgt_label")
            if del_src_inv or del_tgt_inv:
                continue
            src_hit, src_status = state._resolve_ep_at_seq(
                ev_seq, "src", src, del_src_lbl, allow_legacy_point_fallback=False)
            tgt_hit, tgt_status = state._resolve_ep_at_seq(
                ev_seq, "tgt", tgt, del_tgt_lbl, allow_legacy_point_fallback=False)
            if src_status == "ambiguous" or tgt_status == "ambiguous":
                continue
            if src_hit is not None:
                match_src = src_hit
            elif del_src_lbl is not None:
                match_src = (del_src_lbl, src)
            else:
                cand_srcs = {
                    (ed.get("src_label"), ed.get("src"))
                    for ed in state.edges.values()
                    if _norm_rel(ed.get("rel") or "") == norm_rel
                    and ed.get("src") == src
                }
                if len(cand_srcs) != 1:
                    continue
                match_src = next(iter(cand_srcs))
            if tgt_hit is not None:
                match_tgt = tgt_hit
            elif del_tgt_lbl is not None:
                match_tgt = (del_tgt_lbl, tgt)
            else:
                cand_tgts = {
                    (ed.get("tgt_label"), ed.get("tgt"))
                    for ed in state.edges.values()
                    if _norm_rel(ed.get("rel") or "") == norm_rel
                    and ed.get("tgt") == tgt
                }
                if len(cand_tgts) != 1:
                    continue
                match_tgt = next(iter(cand_tgts))
            for ek, ed in list(state.edges.items()):
                if _edge_matches(ed, norm_rel, match_src, match_tgt):
                    state.edges.pop(ek, None)
            state._emit("delete", ev_seq, ev, {
                "rel": rel.strip(),
                "norm_rel": norm_rel,
                "src_lookup": state._lookup_for(match_src, src, del_src_lbl),
                "tgt_lookup": state._lookup_for(match_tgt, tgt, del_tgt_lbl),
            })

        elif etype == "DirectEdgeRepoint":
            rel = ev.get("edge_type")
            if not isinstance(rel, str) or not rel.strip():
                continue
            rel_str = rel.strip()
            if rel_str == "tests":
                continue
            norm_rel = _norm_rel(rel_str)
            src_lbl_hint, src_lbl_inv = _read_label(ev, "source_label", "src_label")
            tgt_lbl_hint, tgt_lbl_inv = _read_label(ev, "target_label", "tgt_label")
            if src_lbl_inv or tgt_lbl_inv:
                continue
            attrs = state._attrs_from(ev)

            def _rp_resolve(field_name, raw_id, lbl_hint, _cur_seq=ev_seq):
                if not isinstance(raw_id, str):
                    return None, "missing"
                return state._resolve_ep_at_seq(
                    _cur_seq, field_name, raw_id, lbl_hint,
                    allow_legacy_point_fallback=False,
                )

            def _rp_drop(src_field, tgt_field, raw_s, raw_t, s_lbl_h, t_lbl_h,
                         _nrel=norm_rel, _emit_op=True, _ev_seq=ev_seq,
                         _ev=ev, _rel_str=rel_str):
                if not isinstance(raw_s, str) or not isinstance(raw_t, str):
                    return
                s_hit, s_st = _rp_resolve(src_field, raw_s, s_lbl_h)
                t_hit, t_st = _rp_resolve(tgt_field, raw_t, t_lbl_h)
                if s_st == "ambiguous" or t_st == "ambiguous":
                    return
                ms = s_hit[1] if s_hit is not None else raw_s
                mt = t_hit[1] if t_hit is not None else raw_t
                ms_lbl = s_hit[0] if s_hit is not None else s_lbl_h
                mt_lbl = t_hit[0] if t_hit is not None else t_lbl_h
                for ek, ed in list(state.edges.items()):
                    if (_norm_rel(ed.get("rel") or "") == _nrel
                            and ed.get("src") == ms
                            and ed.get("tgt") == mt
                            and (ms_lbl is None or ed.get("src_label") == ms_lbl)
                            and (mt_lbl is None or ed.get("tgt_label") == mt_lbl)):
                        state.edges.pop(ek, None)
                if _emit_op:
                    src_lookup = (
                        state._lookup_for(s_hit, raw_s, s_lbl_h)
                        if s_hit is not None
                        else EndpointLookup(
                            label=ms_lbl, key=ms, id_value=ms,
                            alias_field=ALIAS_FIELD_BY_LABEL.get(ms_lbl) if ms_lbl else None,
                            raw=raw_s, pin=s_lbl_h)
                    )
                    tgt_lookup = (
                        state._lookup_for(t_hit, raw_t, t_lbl_h)
                        if t_hit is not None
                        else EndpointLookup(
                            label=mt_lbl, key=mt, id_value=mt,
                            alias_field=ALIAS_FIELD_BY_LABEL.get(mt_lbl) if mt_lbl else None,
                            raw=raw_t, pin=t_lbl_h)
                    )
                    state._emit("old_delete", _ev_seq, _ev, {
                        "rel": _rel_str,
                        "norm_rel": _nrel,
                        "src_lookup": src_lookup,
                        "tgt_lookup": tgt_lookup,
                    })

            if ev.get("delete_only"):
                if rel_str in STRUCTURAL_REPOINT_RELS:
                    src = ev.get("src")
                    tgt = ev.get("tgt")
                    if not isinstance(src, str) or not isinstance(tgt, str):
                        continue
                    if (src_lbl_hint is not None and src_lbl_hint != "Point") or (
                        tgt_lbl_hint is not None and tgt_lbl_hint != "Point"
                    ):
                        continue
                    if not _is_terminal_point(src):
                        continue
                    if ev_seq < state.last_deleted_typed.get(("Point", src), -1):
                        continue
                    if state._absent_between_incarnations(ev_seq, ("Point", src)):
                        continue
                    tgt_ids = {tgt, _final_point(tgt) if tgt in state.point_succ else None}
                    for t_id in tgt_ids:
                        if not t_id:
                            continue
                        if (src, norm_rel, ("Point", t_id)) in state.replayed_at_terminal:
                            continue
                        for ek, ed in list(state.edges.items()):
                            if (
                                _norm_rel(ed.get("rel") or "") == norm_rel
                                and ed.get("src_label") == "Point"
                                and ed.get("src") == src
                                and ed.get("tgt_label") == "Point"
                                and ed.get("tgt") == t_id
                            ):
                                state.edges.pop(ek, None)
                    state._emit("repoint_delete_only_structural", ev_seq, ev, {
                        "rel": rel_str,
                        "norm_rel": norm_rel,
                        "src": src,
                        "tgt_ids": sorted(x for x in tgt_ids if x),
                    })
                else:
                    _rp_drop("src", "tgt", ev.get("src"), ev.get("tgt"),
                             src_lbl_hint, tgt_lbl_hint)
                    _rp_drop("old_src", "old_tgt", ev.get("old_src"), ev.get("old_tgt"),
                             src_lbl_hint, tgt_lbl_hint)
            elif rel_str in STRUCTURAL_REPOINT_RELS:
                src = ev.get("src")
                tgt = ev.get("tgt")
                if not isinstance(src, str) or not isinstance(tgt, str):
                    continue
                if src_lbl_hint is not None and src_lbl_hint != "Point":
                    continue
                resolve_label: str | None = None
                scheme: str | None = None
                if rel_str in ID_ADDRESSED_STRUCTURAL_RELS:
                    if tgt_lbl_hint is None:
                        continue
                    resolve_label = tgt_lbl_hint
                    from .projection.edges import ID_ADDRESSED_TARGET_ADDRESSING
                    scheme = ID_ADDRESSED_TARGET_ADDRESSING.get(resolve_label)
                    if scheme is None:
                        continue
                    tgt_hit, _ = state._resolve_typed_endpoint(tgt, tgt_lbl_hint)
                else:
                    expected_tgt_lbl = STRUCTURAL_REL_LABELS[rel_str]
                    if tgt_lbl_hint is not None and tgt_lbl_hint != expected_tgt_lbl:
                        continue
                    resolve_label = expected_tgt_lbl
                    tgt_hit, _ = state._resolve_typed_endpoint(tgt, expected_tgt_lbl)
                    if tgt_hit is None and expected_tgt_lbl in ("Subject", "Object", "Event"):
                        name_hits = [
                            (expected_tgt_lbl, k)
                            for (lbl, k), pr in state.typed_nodes.items()
                            if lbl == expected_tgt_lbl and pr.get("name") == tgt
                        ]
                        tgt_hit = name_hits[0] if len(name_hits) == 1 else None
                _hist_tkey = state.owner_tkeys.get((ev_seq, "tgt"))
                if (_hist_tkey is not None
                        and _hist_tkey[0] == resolve_label):
                    tgt_hit = _hist_tkey
                if (rel_str == "aboutDocument" and tgt_hit is not None
                        and (state.typed_nodes.get(tgt_hit) or {}).get(
                            "documentKind") is None):
                    # D10: aboutDocument's target is a DOCUMENT Source; the
                    # graph resolver requires documentKind IS NOT NULL, so a
                    # provenance Source must not materialize in the snapshot.
                    tgt_hit = None
                _mint_hit = None
                if (tgt_hit is None and rel_str == "aboutSubject"
                        and isinstance(tgt, str) and _writable_id_value(tgt)):
                    _name_hits = [
                        (lbl, k)
                        for (lbl, k), pr in state.typed_nodes.items()
                        if lbl == "Subject" and pr.get("name") == tgt
                    ]
                    if not _name_hits:
                        _mint_hit = ("Subject", tgt)
                elif (tgt_hit is None and rel_str == "extractedFrom"
                      and isinstance(tgt, str) and tgt.strip()
                      and _writable_id_value(tgt)):
                    from .source_identity import (
                        deterministic_source_id,
                        normalize_source_url,
                    )
                    _canon = normalize_source_url(tgt)
                    _src_hits = []
                    for (lbl, k), pr in state.typed_nodes.items():
                        if lbl != "Source":
                            continue
                        _u = pr.get("url")
                        _cu = pr.get("canonicalUrl")
                        if ((isinstance(_u, str)
                             and normalize_source_url(_u) == _canon)
                                or (isinstance(_cu, str)
                                    and normalize_source_url(_cu) == _canon)):
                            _src_hits.append((lbl, k))
                    if len(_src_hits) == 1:
                        _mint_hit = _src_hits[0]
                    elif not _src_hits:
                        _mint_hit = (
                            "Source", deterministic_source_id(tgt))
                _edge_tgt = tgt_hit if tgt_hit is not None else _mint_hit
                if not _is_terminal_point(src):
                    continue
                if ev_seq < state.last_deleted_typed.get(("Point", src), -1):
                    continue
                if state._absent_between_incarnations(ev_seq, ("Point", src)):
                    continue
                # Old-side delete + move eligibility (the delete-leg runs even
                # when the create leg is skipped, matching the graph replay).
                dest = state.point_succ.get(src)
                _explicit_dest = ev.get("dest")
                _has_explicit_dest = (isinstance(_explicit_dest, str)
                                      and bool(_explicit_dest))
                if _has_explicit_dest:
                    # Reconciliation's pending-owner descriptor names the
                    # live top directly; ordinary hop-by-hop descriptors keep
                    # the immediate-successor walk so later hops' attributes
                    # retain precedence.
                    dest = _explicit_dest
                create_allowed = (
                    _edge_tgt is not None
                    and dest is not None
                    and ("Point", dest) in state.typed_nodes
                    and _edge_tgt != ("Point", dest)
                    and ev_seq >= state.last_deleted_typed.get(("Point", dest), -1)
                    and not state._absent_between_incarnations(ev_seq, ("Point", dest))
                    and not state._suppressed_at(
                        ev_seq, ("Point", dest), dest, "Point", allow_raw=False)
                    and (ev_seq >= state.last_deleted_typed.get(_edge_tgt, -1)
                         and not state._absent_between_incarnations(ev_seq, _edge_tgt))
                    and not state._suppressed_at(
                        ev_seq, _edge_tgt, _edge_tgt[1], None, allow_raw=False)
                )
                if (tgt_hit is not None
                        and (src, norm_rel, tgt_hit)
                        not in state.replayed_at_terminal):
                    for ek, ed in list(state.edges.items()):
                        if (
                            _norm_rel(ed.get("rel") or "") == norm_rel
                            and ed.get("src_label") == "Point"
                            and ed.get("src") == src
                            and (ed.get("tgt_label"), ed.get("tgt")) == tgt_hit
                        ):
                            state.edges.pop(ek, None)
                if create_allowed and _edge_tgt is not None:
                    try:
                        idx = int(ev.get("idx") or 0)
                    except (TypeError, ValueError):
                        idx = 0
                    move_key = (norm_rel, dest, _edge_tgt[1], "Point", _edge_tgt[0], idx)
                    if move_key not in state.edges:
                        _move_edge = {
                            "rel": rel_str, "src": dest, "tgt": _edge_tgt[1],
                            "src_label": "Point", "tgt_label": _edge_tgt[0],
                            "idx": idx,
                            "direction": ev.get("direction"),
                            "weight": ev.get("weight"),
                            "label": ev.get("label"),
                            "confidence": ev.get("confidence"),
                        }
                        for _ak, _av in attrs.items():
                            _move_edge[_ak] = _av
                        state.edges[move_key] = _move_edge
                state._emit("repoint_structural", ev_seq, ev, {
                    "rel": rel_str,
                    "norm_rel": norm_rel,
                    "src": src,
                    "tgt_raw": tgt,
                    "resolve_label": resolve_label,
                    "scheme": scheme,
                    "resolve_label_kind": (
                        tgt_lbl_hint if rel_str in ID_ADDRESSED_STRUCTURAL_RELS
                        else STRUCTURAL_REL_LABELS[rel_str]),
                    "dest": dest,
                    "dest_explicit": _has_explicit_dest,
                    "create_allowed": create_allowed,
                    "attrs": attrs,
                    "tgt_hit": tgt_hit,
                })
            else:
                _rp_drop("old_src", "old_tgt", ev.get("old_src"), ev.get("old_tgt"),
                         src_lbl_hint, tgt_lbl_hint)
                src = ev.get("src")
                tgt = ev.get("tgt")
                if isinstance(src, str) and isinstance(tgt, str):
                    def _rp_resolve_direct_ep(
                        field_name: str, raw_id: str, lbl_hint: str | None,
                        _cur_seq=ev_seq,
                    ) -> tuple[str, str] | None:
                        pre_hit, pre_st = state._resolve_ep_at_seq(
                            _cur_seq, field_name, raw_id, lbl_hint,
                            allow_legacy_point_fallback=False,
                        )
                        if pre_st == "ambiguous":
                            return None
                        if pre_hit is not None:
                            if pre_hit[0] == "Point" and pre_hit[1] in state.point_succ:
                                hopped_hit, _ = state._resolve_typed_endpoint(
                                    _final_point(pre_hit[1]), "Point", allow_alias=False)
                                return hopped_hit
                            return pre_hit
                        if (lbl_hint is None or lbl_hint == "Point") and raw_id in state.point_succ:
                            hopped_hit, _ = state._resolve_typed_endpoint(
                                _final_point(raw_id), "Point", allow_alias=False)
                            return hopped_hit
                        return None

                    resolved_src = _rp_resolve_direct_ep("src", src, src_lbl_hint)
                    resolved_tgt = _rp_resolve_direct_ep("tgt", tgt, tgt_lbl_hint)
                    if resolved_src is None or resolved_tgt is None:
                        continue
                    if (
                        ev_seq < state.last_deleted_typed.get(resolved_src, -1)
                        or ev_seq < state.last_deleted_typed.get(resolved_tgt, -1)
                        or state._absent_between_incarnations(ev_seq, resolved_src)
                        or state._absent_between_incarnations(ev_seq, resolved_tgt)
                        or state._suppressed_at(
                            ev_seq, resolved_src, src, src_lbl_hint,
                            allow_raw=False)
                        or state._suppressed_at(
                            ev_seq, resolved_tgt, tgt, tgt_lbl_hint,
                            allow_raw=False)
                    ):
                        continue
                    if resolved_src == resolved_tgt:
                        continue
                    src_lbl, src_key = resolved_src
                    tgt_lbl, tgt_key = resolved_tgt
                    try:
                        idx = int(ev.get("idx") or 0)
                    except (TypeError, ValueError):
                        idx = 0
                    _put_edge(
                        (norm_rel, src_key, tgt_key, src_lbl, tgt_lbl, idx),
                        {
                            "rel": rel_str, "src": src_key, "tgt": tgt_key,
                            "src_label": src_lbl, "tgt_label": tgt_lbl,
                            "idx": idx,
                        },
                        ev,
                    )
                    state._emit("repoint_move", ev_seq, ev, {
                        "rel": rel_str,
                        "norm_rel": norm_rel,
                        "src_lookup": state._lookup_for(resolved_src, src, src_lbl_hint),
                        "tgt_lookup": state._lookup_for(resolved_tgt, tgt, tgt_lbl_hint),
                        "attrs": attrs,
                    })
    return state


def fold_events(events: Any) -> JournalFoldState:
    """Fold a journal iterable into its final :class:`JournalFoldState`."""
    state = JournalFoldState()
    for seq, raw_event in enumerate(events):
        reduce_event(state, raw_event, seq)
    return finalize_state(state)


def snapshot_from_state(state: JournalFoldState) -> dict:
    """Build the bounded read-only snapshot shape truth readers consume."""
    aliases: dict[str, str] = {}
    for (slbl, skey), sprops in state.typed_nodes.items():
        if slbl == "Event":
            for alias in (sprops.get("id"), sprops.get("eventId")):
                if isinstance(alias, str) and alias:
                    aliases[alias] = skey
        else:
            for alias in (sprops.get("id"), sprops.get("url")):
                if isinstance(alias, str) and alias:
                    aliases.setdefault(alias, skey)
    return {
        "nodes": state.nodes,
        "labels": state.labels,
        "aliases": aliases,
        "id_targets": state.by_id,
        "alias_targets": state.by_alias,
        "typed_nodes": state.typed_nodes,
        "edges": list(state.edges.values()),
    }


def journal_direct_edge_alias_owners(events: Any) -> dict[tuple[int, str], tuple]:
    """Historical direct-edge endpoint owners at each journal position."""
    return fold_events(events).alias_owners
