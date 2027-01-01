"""Wave 2C.2 (#16672): 3-Band Probabilistic Supersession & Reversible Lock-In.

Implements the Owner-ratified D2b Option A probabilistic supersession engine:
  - Band 1 (``unverified_challenge`` / "Update suggested"): low-authority or
    single uncorroborated mention challenging an established / high-grounding
    node. Predecessor stays primary and live; challenge is recorded
    non-destructively for verification.
  - Band 2 (``likely_superseded`` / "Likely outdated"): corroborated challenge
    (multiple independent sources or verification). Replacement leads in reads
    with clear contested metadata while predecessor stays preserved & inspectable.
  - Band 3 (``settled`` / "Settled"): crosses the Wald SPRT automatic stopping
    bound OR receives explicit authorized Lock-In. Predecessor is cleanly
    superseded with full lineage preserved and agents stop re-verifying.

Governance & safety invariants:
  - Zero new MCP tools and zero new public SDK methods (surface frozen).
  - Zero ACL edges inside the graph (#2082); caller-visibility filtering
    closes side-channel leaks (#16596 / perm-d7).
  - Low-grounding / staging targets settle directly to preserve backward
    compatibility with direct-supersession flows.
  - All settled / locked-in supersessions remain cleanly reversible via
    :func:`restore_superseded_node`.
"""
from __future__ import annotations

import base64
import contextlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .ep_visibility import (
    INTERNAL_SUPERSESSION_VISIBILITY_PROPS as SUPERSESSION_STATE_PROPS,
)
from .ep_visibility import (
    current_ep_visibility_scope,
    is_id_visible,
    resolve_visible_ids,
)
from .lifecycle_vocabulary import names_a_decision
from .live import _live_only, is_neutral_direction, operator_semantics_matches
from .ranking import compute_structural_grounding

# ── 3-Band Vocabulary ────────────────────────────────────────────────────────
BAND_UNVERIFIED_CHALLENGE = "unverified_challenge"
BAND_LIKELY_SUPERSEDED = "likely_superseded"
BAND_SETTLED = "settled"

# The closed Event lifecycle words that end a record (docs/ONTOLOGY.md §4.5):
# a terminal predecessor is never re-terminalized. Includes the legacy read-set
# aliases so a stale row cannot be re-superseded either.
_EVENT_TERMINAL_STATUSES = frozenset(
    {"superseded", "deprecated", "archived", "retracted", "outdated"}
)

SUPERSESSION_BANDS: tuple[str, ...] = (
    BAND_UNVERIFIED_CHALLENGE,
    BAND_LIKELY_SUPERSEDED,
    BAND_SETTLED,
)

BAND_LABELS: dict[str, str] = {
    BAND_UNVERIFIED_CHALLENGE: "Update suggested",
    BAND_LIKELY_SUPERSEDED: "Likely outdated",
    BAND_SETTLED: "Settled",
}

# SPRT evidence weights per source credibility tier / kind
_TIER_LLR: dict[str, float] = {
    "T0": 1.15,
    "T1": 1.15,
    "T2": 1.00,
    "T3": 0.90,
    "T4": 0.50,
}
_DEFAULT_UNTIERED_LLR = 0.90
_SESSION_LLR = 0.50
_VERIFICATION_LLR = 0.95
_DECISION_LLR = 2.50

# Grounding thresholds separating direct-supersession targets from guarded ones
_GUARDED_SCORE_FLOOR = 0.35
_LOCK_IN_RESISTANCE_BONUS = 0.80
_LOWER_BOUND_MULTIPLIER = 0.80
_UPPER_BOUND_MULTIPLIER = 1.35

# Node properties written for probabilistic supersession state (zero ACL edges).
# Canonical frozenset lives in ``tortoise/ep_visibility.py`` so raw read/export
# surfaces strip them automatically whenever a caller-visibility scope is active.


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _encode_b64url(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_b64url(raw: str) -> str | None:
    if not raw:
        return None
    try:
        padded = raw + ("=" * ((-len(raw)) % 4))
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return None
    return decoded or None


def _parse_v2_transition_id(transition_id: str) -> tuple[str, str] | None:
    """Parse unambiguous ``sup2.<b64url(old_id)>.<b64url(new_id)>`` IDs."""
    if not isinstance(transition_id, str) or not transition_id.startswith("sup2."):
        return None
    parts = transition_id.split(".")
    if len(parts) != 3 or parts[0] != "sup2":
        return None
    old_id = _decode_b64url(parts[1])
    new_id = _decode_b64url(parts[2])
    if not old_id or not new_id:
        return None
    return old_id, new_id


def make_transition_id(old_id: str, new_id: str) -> str:
    """Deterministic URL-safe transition identifier for ``(old_id, new_id)``."""
    if (
        "__" in old_id
        or "__" in new_id
        or old_id.endswith("_")
        or new_id.startswith("_")
        or old_id.startswith("sup2.")
        or new_id.startswith("sup2.")
        or any(ch in old_id or ch in new_id for ch in ("/", "?", "#", "%"))
    ):
        return f"sup2.{_encode_b64url(old_id)}.{_encode_b64url(new_id)}"
    return f"sup__{old_id}__{new_id}"


def parse_transition_id(transition_id: str) -> tuple[str, str] | None:
    """Parse ``sup2.<old>.<new>`` or legacy ``sup__<old_id>__<new_id>``."""
    v2 = _parse_v2_transition_id(transition_id)
    if v2 is not None:
        return v2
    if not isinstance(transition_id, str) or not transition_id.startswith("sup__"):
        return None
    rest = transition_id[len("sup__"):]
    parts = rest.split("__", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


def _challenge_id_matches(
    proj: Any,
    chal_raw: Any,
    old_id: str,
    new_id: str,
    *,
    default_when_unparseable: bool,
) -> bool:
    """True when stored ``supersessionChallengeId`` names ``old_id -> new_id``.

    Checks exact ``make_transition_id(old_id, new_id)`` first so canonical IDs
    that contain ``__`` or start with ``sup__`` match without mis-splitting.
    """
    chal_str = str(chal_raw or "").strip()
    if not chal_str:
        return default_when_unparseable
    if chal_str in (make_transition_id(old_id, new_id), f"sup__{old_id}__{new_id}"):
        return True
    parsed = parse_transition_id(chal_str)
    if parsed is None:
        return default_when_unparseable
    return (
        _canonical_node_id(proj, parsed[0]) == old_id
        and _canonical_node_id(proj, parsed[1]) == new_id
    )


def _source_key(src: Any, idx: int) -> str:
    if isinstance(src, str) and src.strip():
        return src.strip()
    if isinstance(src, Mapping):
        # Source id is the immutable canonical identity (#15702); preferring it
        # over url keeps a stored source summary (id + tier) deduplicating
        # against the freshly fetched Source props (id + url + tier).
        for k in ("id", "canonical_url", "canonicalUrl", "url"):
            val = src.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return f"__anon_challenge_src_{idx}"


def _source_identity_values(source: Any) -> list[str]:
    """Every identity spelling carried by a source value (id/url/canonical)."""
    if isinstance(source, Mapping):
        out: list[str] = []
        for key in ("id", "url", "canonicalUrl", "canonical_url"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
        return out
    if isinstance(source, str) and source.strip():
        return [source.strip()]
    return []


def _source_is_visible(
    source: Any, *, visibility: Any = None, vis_set: frozenset[str] | None = None
) -> bool:
    """A source is visible when ANY of its identities is in the caller scope."""
    if visibility is None and vis_set is None:
        return True
    vals = _source_identity_values(source)
    if not vals:
        return False
    return any(
        _is_visible_to_caller(v, visibility=visibility, vis_set=vis_set)
        for v in vals
    )


def _redact_source_for_scope(
    source: Any, *, visibility: Any = None, vis_set: frozenset[str] | None = None
) -> Any:
    """Drop hidden identity spellings from a source visible by another identity."""
    if visibility is None and vis_set is None:
        return source
    if not isinstance(source, Mapping):
        return source
    clean = dict(source)
    for key in (
        "id", "url", "canonicalUrl", "canonical_url", "externalId",
    ):
        val = clean.get(key)
        if (
            isinstance(val, str) and val.strip()
            and not _is_visible_to_caller(
                val.strip(), visibility=visibility, vis_set=vis_set
            )
        ):
            clean.pop(key, None)
    aliases = clean.get("urlAliases")
    if isinstance(aliases, (list, tuple)):
        kept = [
            v for v in aliases
            if isinstance(v, str) and _is_visible_to_caller(
                v.strip(), visibility=visibility, vis_set=vis_set
            )
        ]
        if kept:
            clean["urlAliases"] = kept
        else:
            clean.pop("urlAliases", None)
    return clean


def _source_llr(src: Any) -> float:
    if isinstance(src, str):
        return _DEFAULT_UNTIERED_LLR
    if not isinstance(src, Mapping):
        return _DEFAULT_UNTIERED_LLR
    src_kind = str(src.get("source_kind") or src.get("sourceKind") or "").strip()
    if src_kind == "agentSession":
        return _SESSION_LLR
    tier = str(src.get("credibility_tier") or src.get("credibilityTier") or "").strip().upper()
    if tier in _TIER_LLR:
        return _TIER_LLR[tier]
    return _DEFAULT_UNTIERED_LLR


def _dedup_sources(sources: Iterable[Any]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    aliases: dict[str, str] = {}
    for idx, raw in enumerate(sources or ()):
        keys = _source_identity_values(raw)
        key = _source_key(raw, idx)
        if key not in keys:
            keys.append(key)
        existing = next(
            (aliases[k] for k in keys if k in aliases), None
        )
        if existing is not None:
            for k in keys:
                aliases.setdefault(k, existing)
            continue
        if isinstance(raw, Mapping):
            entry = dict(raw)
            entry.setdefault("id", key)
        elif isinstance(raw, str) and raw.strip():
            entry = {"id": raw.strip()}
        else:
            continue
        seen[key] = entry
        for k in keys:
            aliases[k] = key
    return list(seen.values())


def is_guarded_target(
    target_grounding: Mapping[str, Any] | None,
    *,
    target_locked_in: bool = False,
) -> bool:
    """Return True when the target node has sufficient grounding or lock-in to
    require probabilistic 3-band supersession rather than immediate settling."""
    if target_locked_in:
        return True
    if not isinstance(target_grounding, Mapping):
        return False
    stage = str(target_grounding.get("stage") or "staging").strip().lower()
    score = float(target_grounding.get("score") or 0.0)
    distinct_sources = int(target_grounding.get("distinct_sources") or 0)
    decision_links = int(target_grounding.get("decision_links") or 0)
    goal_links = int(target_grounding.get("goal_links") or 0)
    if stage == "established":
        return True
    if score >= _GUARDED_SCORE_FLOOR:
        return True
    return stage == "emerging" and (decision_links > 0 or goal_links > 0 or distinct_sources >= 2)


def evaluate_supersession_band(
    *,
    target_grounding: Mapping[str, Any] | None = None,
    target_locked_in: bool = False,
    challenge_sources: Iterable[Any] = (),
    challenge_verifications: int = 0,
    explicit_lock_in: bool = False,
    challenge_is_decision: bool = False,
    force_guarded: bool = False,
) -> dict[str, Any]:
    """Pure, deterministic Wald SPRT-style 3-band supersession evaluation.

    Compares incoming challenge corroboration/authority against the target's
    derived Structural Groundedness (``compute_structural_grounding``).
    """
    deduped = _dedup_sources(challenge_sources)
    corroboration_count = len(deduped)
    verifications = max(0, int(challenge_verifications or 0))
    target_score = float((target_grounding or {}).get("score") or 0.0)
    target_stage = str((target_grounding or {}).get("stage") or "staging")

    resistance = round(
        1.0 + target_score + (_LOCK_IN_RESISTANCE_BONUS if target_locked_in else 0.0),
        4,
    )
    lower_bound = round(_LOWER_BOUND_MULTIPLIER * resistance, 4)
    upper_bound = round(_UPPER_BOUND_MULTIPLIER * resistance, 4)

    source_llr = sum(_source_llr(s) for s in deduped)
    llr = round(
        source_llr
        + (_VERIFICATION_LLR * verifications)
        + (_DECISION_LLR if challenge_is_decision else 0.0),
        4,
    )

    if explicit_lock_in:
        return {
            "band": BAND_SETTLED,
            "band_label": BAND_LABELS[BAND_SETTLED],
            "confidence": 0.99,
            "llr": max(llr, upper_bound),
            "resistance": resistance,
            "ratio": round(max(llr, upper_bound) / resistance, 4),
            "lower_bound": lower_bound,
            "upper_bound": upper_bound,
            "corroboration_count": corroboration_count,
            "verifications": verifications,
            "target_stage": target_stage,
            "target_score": round(target_score, 4),
            "guarded": True,
            "should_stop_verifying": True,
            "needs_verification": False,
            "stopping_reason": "authorized_lock_in",
            "locked_in": True,
        }

    if not force_guarded and not is_guarded_target(
        target_grounding, target_locked_in=target_locked_in
    ):
        return {
            "band": BAND_SETTLED,
            "band_label": BAND_LABELS[BAND_SETTLED],
            "confidence": 0.95,
            "llr": llr,
            "resistance": resistance,
            "ratio": round(llr / resistance, 4) if resistance > 0 else 1.0,
            "lower_bound": lower_bound,
            "upper_bound": upper_bound,
            "corroboration_count": corroboration_count,
            "verifications": verifications,
            "target_stage": target_stage,
            "target_score": round(target_score, 4),
            "guarded": False,
            "should_stop_verifying": True,
            "needs_verification": False,
            "stopping_reason": "low_grounding_target",
            "locked_in": False,
        }

    # Logistic posterior probability from SPRT log-likelihood margin
    margin = llr - resistance
    confidence = round(max(0.01, min(0.99, 1.0 / (1.0 + math.exp(-margin)))), 4)
    ratio = round(llr / resistance, 4) if resistance > 0 else 0.0

    has_multi_corroboration = (
        corroboration_count >= 2
        or verifications >= 1
        or (challenge_is_decision and not target_locked_in)
    )
    has_stopping_corroboration = (
        corroboration_count >= 3
        or (corroboration_count >= 2 and verifications >= 1)
        or verifications >= 2
        or (challenge_is_decision and not target_locked_in)
    )

    if llr >= upper_bound and has_stopping_corroboration:
        band = BAND_SETTLED
        should_stop = True
        needs_verif = False
        stopping_reason = "sprt_threshold"
    elif llr >= lower_bound and has_multi_corroboration:
        band = BAND_LIKELY_SUPERSEDED
        should_stop = False
        needs_verif = True
        stopping_reason = None
    else:
        band = BAND_UNVERIFIED_CHALLENGE
        should_stop = False
        needs_verif = True
        stopping_reason = None

    return {
        "band": band,
        "band_label": BAND_LABELS[band],
        "confidence": confidence,
        "llr": llr,
        "resistance": resistance,
        "ratio": ratio,
        "lower_bound": lower_bound,
        "upper_bound": upper_bound,
        "corroboration_count": corroboration_count,
        "verifications": verifications,
        "target_stage": target_stage,
        "target_score": round(target_score, 4),
        "guarded": True,
        "should_stop_verifying": should_stop,
        "needs_verification": needs_verif,
        "stopping_reason": stopping_reason,
        "locked_in": False,
    }


# ── Graph Signal Fetchers (reusing ranking.compute_structural_grounding) ─────

def fetch_node_sources(
    proj: Any,
    node_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
    _node_gid: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch distinct ``:Source`` provenance records linked to ``node_id``."""
    if _node_gid is None:
        res = _resolve_node(proj, node_id, include_source=True)
        if res is None:
            return []
        _node_gid = res[0]
    has_scope = visibility is not None or vis_set is not None
    rows = proj.g.ro_query(
        "MATCH (n)-[:references|extractedFrom]->(s:Source) "
        "WHERE ID(n) = $gid "
        "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp "
        "UNION "
        "MATCH (s:Source)-[:references]->(n) "
        "WHERE ID(n) = $gid "
        "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp",
        params={"gid": _node_gid},
    ).result_set
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sid, sp in rows:
        if not sid or sid in seen:
            continue
        props = dict(sp or {})
        props.setdefault("id", str(sid))
        if has_scope:
            if not _source_is_visible(
                props, visibility=visibility, vis_set=vis_set
            ):
                continue
            props = _redact_source_for_scope(
                props, visibility=visibility, vis_set=vis_set
            )
        seen.add(str(sid))
        out.append(props)
    return out


def fetch_node_grounding(
    proj: Any,
    node_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
    _node_gid: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Compute derived Structural Groundedness for ``node_id`` using
    ``tortoise/ranking.py::compute_structural_grounding`` plus its lock-in flag."""
    has_scope = visibility is not None or vis_set is not None
    if _node_gid is not None:
        meta_rows = proj.g.ro_query(
            "MATCH (n) WHERE ID(n) = $gid "
            "RETURN ID(n), labels(n), properties(n)",
            params={"gid": _node_gid},
        ).result_set
        if meta_rows:
            node_gid = int(meta_rows[0][0])
            node_labels = set(meta_rows[0][1] or ())
            props = dict(meta_rows[0][2] or {})
            canonical_id = _canonical_id_from_props(node_id, props)
        else:
            return (
                compute_structural_grounding(
                    sources=[],
                    decision_links=0,
                    goal_links=0,
                    distinct_neighbor_kinds=0,
                    last_active_at=None,
                ),
                False,
            )
    else:
        resolved = _resolve_node(proj, node_id, include_source=True)
        if resolved is None:
            return (
                compute_structural_grounding(
                    sources=[],
                    decision_links=0,
                    goal_links=0,
                    distinct_neighbor_kinds=0,
                    last_active_at=None,
                ),
                False,
            )
        node_gid, raw_lbls, props, canonical_id = resolved
        node_labels = set(raw_lbls or ())

    created = props.get("createdAt")
    updated = props.get("updatedAt")
    last_active = str(updated or created) if (updated or created) else None
    locked_in = bool(props.get("supersessionLockedIn"))

    sources = fetch_node_sources(
        proj, canonical_id, visibility=visibility, vis_set=vis_set, _node_gid=node_gid
    )

    # Also collect sources from inbound claims about this Object/Subject
    claim_src_rows = proj.g.ro_query(
        "MATCH (p:Point)-[:aboutObject|aboutSubject|aboutPoint|aboutEvent]->(n) "
        "WHERE ID(n) = $gid "
        "MATCH (p)-[:references|extractedFrom]->(s:Source) "
        "RETURN DISTINCT p.id AS pid, coalesce(s.id, s.url) AS sid, properties(s) AS sp",
        params={"gid": node_gid},
    ).result_set
    seen_sids = {str(s.get("id") or "") for s in sources}
    for pid, sid, sp in claim_src_rows:
        sp_props = dict(sp or {})
        sp_props.setdefault("id", str(sid or ""))
        if has_scope and (
            not _is_visible_to_caller(str(pid or ""), visibility=visibility, vis_set=vis_set)
            or not _source_is_visible(sp_props, visibility=visibility, vis_set=vis_set)
        ):
            continue
        if sid and str(sid) not in seen_sids:
            seen_sids.add(str(sid))
            props = (
                _redact_source_for_scope(sp_props, visibility=visibility, vis_set=vis_set)
                if has_scope else sp_props
            )
            sources.append(props)

    # Cross-spine neighbor diversity: Decision Events, Goal objects/points, distinct kinds
    nbr_rows = proj.g.ro_query(
        "MATCH (n)-[r]-(m) WHERE ID(n) = $gid "
        "AND m <> n "
        "AND coalesce(m.id, m.eventId, m.url) IS NOT NULL "
        "AND NOT m:Source AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag "
        "RETURN DISTINCT coalesce(m.id, m.eventId, m.url), labels(m), "
        "       m.objectKind, m.subjectKind, m.pointKind, m.eventKind",
        params={"gid": node_gid},
    ).result_set
    decision_links = 0
    seen_goal_ids: set[str] = set()
    neighbor_kinds: set[str] = set()
    for mid, lbls, okind, skind, pkind, ekind in nbr_rows:
        if has_scope and not _is_visible_to_caller(
            str(mid or ""), visibility=visibility, vis_set=vis_set
        ):
            continue
        lbl_set = set(lbls or ())
        kind_raw = str(okind or skind or pkind or ekind or "").strip().lower()
        if "Event" in lbl_set and (
            kind_raw in ("decision", "core:decision", "decision_event")
            or "decision" in kind_raw
        ):
            decision_links += 1
        if mid and (kind_raw in ("goal", "core:goal") or kind_raw.endswith(":goal")):
            seen_goal_ids.add(str(mid))
        if kind_raw:
            neighbor_kinds.add(kind_raw)
        elif lbl_set:
            neighbor_kinds.add(sorted(lbl_set)[0])

    # Decision Events link to Goals through their options and operators too.
    # ONE shared definition with the Argument Graph's affected goals and the
    # Decisions list/search `linked_goal_count`.
    if "Event" in node_labels:
        from .sense_making import _safe_registry, decision_linked_goal_ids

        seen_goal_ids = set(
            decision_linked_goal_ids(
                proj.g,
                [canonical_id],
                registry=_safe_registry(),
                visibility=visibility,
                vis_set=vis_set,
            ).get(canonical_id, set())
        )

    grounding = compute_structural_grounding(
        sources=sources,
        decision_links=decision_links,
        goal_links=len(seen_goal_ids),
        distinct_neighbor_kinds=len(neighbor_kinds),
        last_active_at=last_active,
    )
    return grounding, locked_in


def _parse_stored_sources(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return _dedup_sources(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return _dedup_sources(parsed)
        except Exception:
            pass
    return []


def _serialize_sources(sources: list[dict[str, Any]]) -> str:
    compact = []
    for s in sources:
        entry: dict[str, Any] = {}
        for key in ("id", "url", "canonicalUrl", "canonical_url"):
            val = s.get(key)
            if isinstance(val, str) and val.strip():
                entry[key] = val.strip()
        if not entry:
            fallback = str(s.get("id") or s.get("url") or "")
            if not fallback:
                continue
            entry["id"] = fallback
        for k in ("credibilityTier", "credibility_tier", "sourceKind", "source_kind"):
            if s.get(k):
                entry[k] = s[k]
        compact.append(entry)
    return json.dumps(compact, sort_keys=True)


def _resolve_node(
    proj: Any,
    node_id: str,
    *,
    include_source: bool = False,
) -> tuple[int, list[str], dict[str, Any], str] | None:
    """Resolve one supersession-eligible node deterministically by canonical priority.

    Returns ``(graph_node_id, labels, props, canonical_id)`` or ``None``.
    Prefers exact canonical ``id``, then primary ``eventId`` (when ``id`` is absent),
    then alias ``eventId``, then primary ``url`` (when ``id`` and ``eventId`` are absent),
    then alias ``url``. ``include_source`` admits ``:Source`` for grounding reads.
    """
    layers = "n:Point OR n:Object OR n:Subject OR n:Event" + (
        " OR n:Source" if include_source else ""
    )
    rows = proj.g.ro_query(
        "MATCH (n) WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
        f"AND ({layers}) "
        "WITH n, CASE "
        "  WHEN n.id = $nid THEN 0 "
        "  WHEN n.id IS NULL AND n.eventId = $nid THEN 1 "
        "  WHEN n.eventId = $nid THEN 2 "
        "  WHEN n.id IS NULL AND n.eventId IS NULL AND n.url = $nid THEN 3 "
        "  ELSE 4 "
        "END AS prio, CASE WHEN n:Source THEN 1 ELSE 0 END AS is_source "
        "RETURN ID(n), labels(n), properties(n) "
        "ORDER BY is_source ASC, prio ASC, ID(n) ASC LIMIT 1",
        params={"nid": node_id},
    ).result_set
    if not rows:
        return None
    gid = int(rows[0][0])
    labels = list(rows[0][1] or ())
    props = dict(rows[0][2] or {})
    return gid, labels, props, _canonical_id_from_props(node_id, props)


def _resolve_node_by_gid(
    proj: Any,
    gid: int,
    *,
    fallback_id: str = "",
) -> tuple[int, list[str], dict[str, Any], str] | None:
    """Re-read one previously resolved node by internal graph ID ``ID(n)``."""
    rows = proj.g.ro_query(
        "MATCH (n) WHERE ID(n) = $gid "
        "AND (n:Point OR n:Object OR n:Subject OR n:Event) "
        "RETURN ID(n), labels(n), properties(n) LIMIT 1",
        params={"gid": int(gid)},
    ).result_set
    if not rows:
        return None
    labels = list(rows[0][1] or ())
    props = dict(rows[0][2] or {})
    return int(rows[0][0]), labels, props, _canonical_id_from_props(fallback_id, props)


def _node_props_by_id(proj: Any, node_id: str) -> tuple[list[str], dict[str, Any]] | None:
    res = _resolve_node(proj, node_id)
    return (res[1], res[2]) if res is not None else None


# Review-queue props written alongside a contested Point challenge. They ride
# the same EntityMutated state record so a rebuild keeps the live queue state
# rather than dropping it (the #17215 live/replay divergence class).
_SUPERSESSION_POINT_REVIEW_PROPS: tuple[str, ...] = (
    "temporal_candidate",
    "temporal_target_id",
    "reviewDecision",
    "reviewConfidence",
    "reviewDecisionAt",
    "reviewVerdictCandidate",
    "reviewVerdict",
    "reviewVerdictAt",
    "reviewVerdictBy",
)

# The Event replay writer's atomic-monotonicity guard decides `_allow_full`
# from these props; omitting them from a state record on an already-terminal
# analytic Event makes it discard every plain prop (including supersession*).
_EVENT_MONOTONIC_GUARD_PROPS: tuple[str, ...] = (
    "status",
    "eventStatus",
    "outdated",
    "isClosed",
    "pipelineSlot",
    "supersededBy",
)


def _journal_supersession_state(
    sdk: Any,
    proj: Any,
    label: str,
    node_id: str,
    *,
    gid: int | None = None,
    include_point_review: bool = False,
) -> None:
    """Journal the node's current supersession props as an EntityMutated state.

    The supersession writers mutate supersession* props directly on the graph;
    without a journal record the projection's live state and ``replay(journal)``
    diverge (#17215), and a rebuild drops contested/settled band + lock-in state.
    Read the APPLIED values back so the record states what the graph actually
    holds, including keys the write cleared (present as ``None`` so the replay
    fold removes them).
    """
    if sdk is None or not isinstance(node_id, str) or not node_id:
        return
    journal = getattr(sdk, "_journal_entity_mutation", None)
    if not callable(journal):
        return
    props: dict[str, Any] | None = None
    if gid is not None:
        rows = proj.g.ro_query(
            "MATCH (n) WHERE ID(n) = $gid RETURN properties(n) LIMIT 1",
            params={"gid": int(gid)},
        ).result_set
        if rows:
            props = dict(rows[0][0] or {})
    if props is None:
        res = _resolve_node(proj, node_id)
        props = dict(res[2]) if res is not None else {}
    keys = tuple(SUPERSESSION_STATE_PROPS)
    if label == "Event":
        keys += _EVENT_MONOTONIC_GUARD_PROPS
    if include_point_review:
        keys += _SUPERSESSION_POINT_REVIEW_PROPS
    state = {k: props.get(k) for k in keys}
    journal(label, node_id, "revise", state=state)


def _decision_downstream_review(
    proj: Any,
    decision_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
    _node_gid: int | None = None,
) -> list[dict[str, Any]]:
    """Non-destructive downstream annotation for a superseded decision Event.

    Reports WorkItems selected by the decision (``(w)-[:selectedIn]->(d)``) and
    downstream Decisions that depend on it (``(dep)-[:dependsOn]->(d)``) as
    needing review. Never deletes or mutates anything.

    Caller-visible gating (#16596 / perm-d7 non-interference): neighbours
    outside the caller's visibility scope are never named in the response.
    """
    if _node_gid is None:
        res = _resolve_node(proj, decision_id)
        if res is None or "Event" not in set(res[1]):
            return []
        _node_gid = res[0]
    if vis_set is None:
        vis_set = current_ep_visibility_scope()
    has_scope = visibility is not None or vis_set is not None
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    sel_rows = proj.g.ro_query(
        "MATCH (d:Event) WHERE ID(d) = $gid "
        "MATCH (w)-[:selectedIn]->(d) "
        "RETURN DISTINCT coalesce(w.id, w.eventId, w.url) AS wid, w.name AS name, "
        "       labels(w) AS labels, w.objectKind AS okind",
        params={"gid": _node_gid},
    ).result_set
    for wid, name, labels, okind in sel_rows:
        if not wid:
            continue
        if has_scope and not _is_visible_to_caller(
            str(wid), visibility=visibility, vis_set=vis_set
        ):
            continue
        lbls = set(labels or ())
        kind_word = str(okind or "").strip().lower()
        is_work_item = "Object" in lbls and (
            "workitem" in kind_word
            or kind_word in ("issue", "core:issue")
            or kind_word.endswith(":issue")
        )
        if not is_work_item:
            continue
        key = (str(wid), "selectedIn")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": str(wid),
            "name": str(name or ""),
            "labels": sorted(lbls),
            "kind": "work_item",
            "relation": "selectedIn",
            "reason": "selected by the superseded decision — review before continuing work",
        })
    dep_rows = proj.g.ro_query(
        "MATCH (d:Event) WHERE ID(d) = $gid "
        "MATCH (dep)-[:dependsOn]->(d) "
        "WHERE dep:Event "
        "RETURN DISTINCT coalesce(dep.id, dep.eventId, dep.url) AS dep_id, "
        "       dep.name AS name, labels(dep) AS labels, dep.eventKind AS ekind",
        params={"gid": _node_gid},
    ).result_set
    for dep_id, name, labels, ekind in dep_rows:
        if not dep_id:
            continue
        if has_scope and not _is_visible_to_caller(
            str(dep_id), visibility=visibility, vis_set=vis_set
        ):
            continue
        if not names_a_decision(ekind):
            continue
        key = (str(dep_id), "dependsOn")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": str(dep_id),
            "name": str(name or ""),
            "labels": sorted(set(labels or ())),
            "kind": "decision",
            "relation": "dependsOn",
            "reason": "depends on the superseded decision — review before relying on it",
        })
    dep_op_rows = proj.g.ro_query(
        "MATCH (d:Event) WHERE ID(d) = $gid "
        "WITH d "
        "MATCH (dep:Event)-[ri:INPUT]->(op:Point {is_operator: true})-[ro:IMPL]->(d) "
        "WHERE dep <> d AND ri.idx = 0 AND ro.idx > 0 "
        "AND op.op_type = 'coherence' "
        f"AND {_live_only('op.status')} "
        "AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.isClosed, false) = false "
        "RETURN DISTINCT op.id AS op_id, coalesce(dep.id, dep.eventId, dep.url) AS dep_id, "
        "       dep.name AS name, labels(dep) AS labels, dep.eventKind AS ekind, "
        "       op.direction AS op_dir, op.label AS op_label, op.semantics AS op_sem",
        params={"gid": _node_gid},
    ).result_set
    for op_id, dep_id, name, labels, ekind, op_dir, op_label, op_sem in dep_op_rows:
        if (
            not op_id
            or not dep_id
            or is_neutral_direction(op_dir)
            or not operator_semantics_matches(
                op_sem,
                wanted="dependsOn",
                stored_label=op_label,
                fallback_labels=("dependsOn",),
            )
        ):
            continue
        if has_scope and (
            not _is_visible_to_caller(str(op_id), visibility=visibility, vis_set=vis_set)
            or not _is_visible_to_caller(str(dep_id), visibility=visibility, vis_set=vis_set)
        ):
            continue
        if not names_a_decision(ekind):
            continue
        key = (str(dep_id), "dependsOn")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": str(dep_id),
            "name": str(name or ""),
            "labels": sorted(set(labels or ())),
            "kind": "decision",
            "relation": "dependsOn",
            "reason": "depends on the superseded decision — review before relying on it",
        })
    return out


def _supersession_label(labels: Iterable[str]) -> str:
    lbl_set = set(labels or ())
    for candidate in ("Point", "Object", "Subject", "Event"):
        if candidate in lbl_set:
            return candidate
    return "Subject"


def _event_predecessor_guard(old_id: str, old_props: Mapping[str, Any]) -> None:
    """Refuse re-terminalizing a dead Event (terminalization is one-way)."""
    old_status = str(old_props.get("status") or "live").strip().lower()
    if old_status in _EVENT_TERMINAL_STATUSES or bool(old_props.get("outdated")):
        raise ValueError(
            f"Event supersession: {old_id!r} is already terminal ({old_status}) — "
            "terminalization is one-way; the dead row keeps its recorded successor "
            "and instant."
        )


def _canonical_id_from_props(raw_id: str, props: Mapping[str, Any] | None) -> str:
    if props:
        for key in ("id", "eventId", "url"):
            val = props.get(key)
            if val is not None and str(val):
                return str(val)
    return str(raw_id)


def _canonical_node_id(proj: Any, raw_id: str) -> str:
    res = _resolve_node(proj, raw_id)
    return res[3] if res is not None else str(raw_id)


def _node_identity_keys(raw_id: str, props: Mapping[str, Any] | None) -> set[str]:
    # `url` is a LOOKUP property, not identity, outside :Source — two distinct
    # nodes may share a url, so it must not let the same-node guard conflate them.
    keys = {str(raw_id)} if raw_id else set()
    if props:
        for key in ("id", "eventId"):
            val = props.get(key)
            if val is not None and str(val):
                keys.add(str(val))
    return keys


def _event_successor_guard(
    proj: Any,
    old_id: str,
    new_id: str,
    *,
    old_props: Mapping[str, Any] | None = None,
    old_gid: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Validate an Event successor: differs, exists as :Event, live, named."""
    if str(new_id) == str(old_id):
        raise ValueError("Event supersession: old_id and new_id must differ")
    new_res = _resolve_node(proj, new_id)
    labels = list(new_res[1] or ()) if new_res else []
    if new_res is None or "Event" not in set(labels):
        raise ValueError(
            f"Event supersession: no :Event {new_id!r} — the successor must be a "
            "same-family node."
        )
    new_gid, _, new_props, _ = new_res
    resolved_old_gid = old_gid
    resolved_old_props = old_props
    if resolved_old_gid is None:
        old_res = _resolve_node(proj, old_id)
        if old_res is not None:
            resolved_old_gid = old_res[0]
            if resolved_old_props is None:
                resolved_old_props = old_res[2]
    if resolved_old_gid is not None:
        if new_gid == resolved_old_gid:
            raise ValueError("Event supersession: old_id and new_id resolve to the same node")
    elif _node_identity_keys(old_id, resolved_old_props or {}) & _node_identity_keys(new_id, new_props):
        raise ValueError("Event supersession: old_id and new_id resolve to the same node")
    new_status = str(new_props.get("status") or "live").strip().lower()
    if new_status in _EVENT_TERMINAL_STATUSES or bool(new_props.get("outdated")):
        raise ValueError(
            f"Event supersession: the successor {new_id!r} is itself terminal "
            f"({new_status}) — name a current :Event."
        )
    successor_name = str(new_props.get("name") or "").strip()
    if not successor_name:
        raise ValueError(
            f"Event supersession: the successor {new_id!r} carries no name — "
            "`supersededBy` stores the successor's NAME."
        )
    return new_props, successor_name


def _record_only_supersession(sdk, label, meta, denial):
    """Persist just the transition delta when the cache cannot take the stamp."""
    from .sdk import _raise_cache_fold_quota_exceeded

    persisted = meta.get("_persisted_state")
    if isinstance(persisted, Mapping):
        meta = {**meta, **persisted}
    old_id, new_id = meta["old_id"], meta["new_id"]
    # Either endpoint can be entirely absent from cache, or still carry
    # stale properties after an earlier skipped fold.
    nodes = sdk._lookup_nodes_in_record([old_id, new_id], labels=(label,))
    if old_id not in nodes or new_id not in nodes:
        _raise_cache_fold_quota_exceeded(denial)
    old, new = nodes[old_id][1], nodes[new_id][1]
    settled = meta["band"] == BAND_SETTLED
    shared = {
        "supersessionBand": meta["band"],
        "supersessionChallengeId": meta["transition_id"],
        "supersessionUpdatedAt": meta["updated_at"],
    }
    persisted_sources_json = meta.get("persisted_sources_json") or meta["sources_json"]
    outgoing = {
        **shared,
        "supersessionCandidateId": new_id,
        "supersessionLLR": meta["llr"],
        "supersessionConfidence": meta["confidence"],
        "supersessionRatio": meta["ratio"],
        "supersessionSources": persisted_sources_json,
        "supersessionVerifications": meta["verifications"],
    }
    if old.get("supersessionPriorStatus") is None:
        outgoing["supersessionPriorStatus"] = meta["prior_status"]
    incoming = {"supersessionUpdatedAt": meta["updated_at"]}
    # An existing inbound lock owns its target. A middle node keeps its
    # outgoing transition even when it acquires a new predecessor.
    locked = new.get("supersessionLockedIn") and new.get("supersessionTargetId") is not None
    if not locked:
        incoming["supersessionTargetId"] = old_id
        if new.get("supersessionCandidateId") is None:
            incoming.update(shared)
            if not settled:
                incoming["supersessionSources"] = persisted_sources_json
    if settled:
        outgoing.update(supersessionLockedIn=False, supersessionLockedInBy=None)
        incoming["supersessionLockedIn"] = bool(new.get("supersessionLockedIn"))
    elif label == "Point":
        outgoing["reviewVerdictCandidate"] = new_id
        incoming.update(temporal_candidate=True, temporal_target_id=old_id,
                        reviewConfidence=meta["confidence"])
        if new.get("reviewDecision") is None:
            incoming["reviewDecision"] = "queued"
        if new.get("reviewDecisionAt") is None:
            incoming["reviewDecisionAt"] = meta["updated_at"]
    for key, state in ((old_id, outgoing), (new_id, incoming)):
        if sdk._journal_entity_mutation(label, key, "revise", state=state) is not True:
            _raise_cache_fold_quota_exceeded(denial)
        sdk._mark_cache_skipped_write()


def evaluate_and_record_supersession(
    sdk: Any,
    old_id: str,
    new_id: str,
    *,
    label: str,
    extra_sources: Iterable[Any] = (),
    extra_verifications: int = 0,
    challenge_is_decision: bool = False,
    explicit_lock_in: bool = False,
    actor_id: str | None = None,
    visibility: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Evaluate 3-band probabilistic supersession for ``old_id -> new_id``.

    Returns ``(should_settle_now, result_payload)``:
      - If ``should_settle_now`` is ``True`` (Band 3 ``settled``), the caller
        proceeds with the full supersession write and stamps ``settled`` state.
      - If ``should_settle_now`` is ``False`` (Band 1 ``unverified_challenge``
        or Band 2 ``likely_superseded``), this function records the contested
        supersession state non-destructively on ``old_id`` and ``new_id``
        (preserving ``old_id`` as live) and returns the structured payload.
    """
    proj = sdk._get_proj()
    vis_set = current_ep_visibility_scope()
    has_scope = visibility is not None or vis_set is not None
    old_res = _resolve_node(proj, old_id)
    old_gid = old_res[0] if old_res is not None else None
    old_props = old_res[2] if old_res is not None else {}
    new_res = _resolve_node(proj, new_id)
    new_gid = new_res[0] if new_res is not None else None
    if str(new_id) == str(old_id) or (
        old_gid is not None and new_gid is not None and old_gid == new_gid
    ):
        raise ValueError("Supersession: old_id and new_id resolve to the same node")
    if has_scope:
        for _raw, _res in ((old_id, old_res), (new_id, new_res)):
            if _res is not None and not _is_visible_to_caller(
                str(_res[3]), visibility=visibility, vis_set=vis_set
            ):
                raise ValueError(f"Supersession target not found: {_raw!r}")
    grounding, target_locked_in = fetch_node_grounding(
        proj, old_id, _node_gid=old_gid, visibility=visibility, vis_set=vis_set
    )
    if label == "Event":
        _event_predecessor_guard(old_id, old_props)
        _event_successor_guard(proj, old_id, new_id, old_props=old_props, old_gid=old_gid)
    elif str(old_props.get("status") or "").strip().lower() == "superseded":
        # Terminalization is one-way: a superseded predecessor's recorded
        # successor lineage must not be rewritten by a later challenge.
        raise ValueError(
            f"Supersession: {old_id!r} is already terminal (superseded) — "
            "restore it instead of challenging it again"
        )
    old_id = old_res[3] if old_res is not None else str(old_id)
    new_id = new_res[3] if new_res is not None else str(new_id)
    existing_cand = old_props.get("supersessionCandidateId")
    prior_sources: list[dict[str, Any]] = []
    prior_verifications = 0
    if existing_cand and _canonical_node_id(proj, str(existing_cand)) == new_id:
        prior_sources = _parse_stored_sources(old_props.get("supersessionSources"))
        prior_verifications = int(old_props.get("supersessionVerifications") or 0)

    def _source_visible(source: Any) -> bool:
        return _source_is_visible(
            source, visibility=visibility, vis_set=vis_set
        )

    prior_visible_raw = [src for src in prior_sources if _source_visible(src)]
    # Fetch the full source set for persisted state, then derive the visible
    # subset separately: hidden sources attached to ``new_id`` must survive a
    # scoped write and still count in the authoritative evaluation.
    all_new_sources = fetch_node_sources(proj, new_id, _node_gid=new_gid)
    visible_new_raw = (
        [src for src in all_new_sources if _source_visible(src)]
        if has_scope else all_new_sources
    )
    extra_raw = list(extra_sources or ())
    extra_visible_raw = [src for src in extra_raw if _source_visible(src)]
    prior_visible = [
        _redact_source_for_scope(
            src, visibility=visibility, vis_set=vis_set
        )
        for src in prior_visible_raw
    ]
    visible_new_sources = [
        _redact_source_for_scope(
            src, visibility=visibility, vis_set=vis_set
        )
        for src in visible_new_raw
    ]
    extra_visible = [
        _redact_source_for_scope(
            src, visibility=visibility, vis_set=vis_set
        )
        for src in extra_visible_raw
    ]
    merged_sources = _dedup_sources(
        [*prior_visible, *visible_new_sources, *extra_visible]
    )
    # Preserve prior and hidden edge-attached evidence so a scoped write never
    # deletes unseen state; only visible additions are merged in visibly.
    persisted_sources = _dedup_sources(
        [*prior_sources, *all_new_sources, *extra_visible_raw]
    )
    total_verifications = prior_verifications + max(0, int(extra_verifications or 0))
    # A scoped caller's response never discloses a prior verification count
    # that may belong to hidden evidence; only the caller's own contribution is
    # returned visibly.
    visible_verifications = (
        max(0, int(extra_verifications or 0))
        if has_scope else total_verifications
    )
    if has_scope:
        # The authoritative decision/stored state always uses the full-evidence
        # view (including hidden target grounding and hidden challenge sources);
        # the scoped evaluation below exists only to redact caller-facing fields
        # and is forced guarded so a hidden target source cannot turn a visible
        # view into a low-grounding immediate-settle response.
        persisted_grounding, persisted_locked_in = fetch_node_grounding(
            proj, old_id, _node_gid=old_gid
        )
        persisted_evaluation = evaluate_supersession_band(
            target_grounding=persisted_grounding,
            target_locked_in=persisted_locked_in,
            challenge_sources=persisted_sources,
            challenge_verifications=total_verifications,
            explicit_lock_in=explicit_lock_in,
            challenge_is_decision=challenge_is_decision,
        )
        evaluation = evaluate_supersession_band(
            target_grounding=grounding,
            target_locked_in=target_locked_in,
            challenge_sources=merged_sources,
            challenge_verifications=visible_verifications,
            explicit_lock_in=explicit_lock_in,
            challenge_is_decision=challenge_is_decision,
            force_guarded=True,
        )
    else:
        evaluation = evaluate_supersession_band(
            target_grounding=grounding,
            target_locked_in=target_locked_in,
            challenge_sources=persisted_sources,
            challenge_verifications=total_verifications,
            explicit_lock_in=explicit_lock_in,
            challenge_is_decision=challenge_is_decision,
        )
        persisted_evaluation = evaluation

    transition_id = make_transition_id(old_id, new_id)
    now = _now_iso()
    sources_json = _serialize_sources(merged_sources)
    persisted_sources_json = _serialize_sources(persisted_sources)
    prior_status = str(old_props.get("status") or "live")
    downstream_review = (
        _decision_downstream_review(
            proj, old_id, visibility=visibility, vis_set=vis_set, _node_gid=old_gid
        )
        if label == "Event" else []
    )

    metadata = {
        **evaluation, "transition_id": transition_id, "old_id": old_id, "new_id": new_id,
        "sources_json": sources_json,
        "updated_at": now, "actor_id": actor_id,
        "prior_status": prior_status,
        "needs_review": [item["id"] for item in downstream_review],
        "needs_review_details": downstream_review,
    }
    if has_scope:
        # Decision fields follow the authoritative full-state evaluation so a
        # redacted view never advertises a different settle decision; numeric
        # and evidence-bearing fields stay scoped/redacted.
        for key in (
            "band", "band_label", "should_stop_verifying",
            "needs_verification", "stopping_reason", "locked_in",
        ):
            if key in persisted_evaluation:
                metadata[key] = persisted_evaluation[key]
    persisted_meta = {
        **metadata,
        **persisted_evaluation,
        "sources_json": persisted_sources_json,
        "verifications": total_verifications,
    }
    if persisted_evaluation["band"] == BAND_SETTLED:
        if has_scope:
            metadata = {
                **metadata,
                "_persisted_state": {
                    **persisted_evaluation,
                    "sources_json": persisted_sources_json,
                    "verifications": total_verifications,
                },
            }
        return True, metadata

    from .allowance_gate import cache_fold_denial
    denial = cache_fold_denial()
    if denial is not None:
        _record_only_supersession(sdk, label, persisted_meta, denial)
        old_gid = new_gid = None

    # Band 1 or Band 2: record contested supersession non-destructively!
    # Predecessor stays status='live' (never erased or terminalized).
    if old_gid is not None:
        proj.g.query(
            "MATCH (old) WHERE ID(old) = $old_gid "
            "SET old.supersessionBand = $band, "
            "    old.supersessionCandidateId = $new_id, "
            "    old.supersessionChallengeId = $tid, "
            "    old.supersessionLLR = $llr, "
            "    old.supersessionConfidence = $conf, "
            "    old.supersessionRatio = $ratio, "
            "    old.supersessionSources = $sources, "
            "    old.supersessionVerifications = $verifs, "
            "    old.supersessionUpdatedAt = $now, "
            "    old.supersessionPriorStatus = coalesce(old.supersessionPriorStatus, $prior_status)",
            params={
                "old_gid": old_gid,
                "band": persisted_evaluation["band"],
                "new_id": new_id,
                "tid": transition_id,
                "llr": persisted_evaluation["llr"],
                "conf": persisted_evaluation["confidence"],
                "ratio": persisted_evaluation["ratio"],
                "sources": persisted_sources_json,
                "verifs": total_verifications,
                "now": now,
                "prior_status": prior_status,
            },
        )
    if new_gid is not None:
        proj.g.query(
            "MATCH (nw) WHERE ID(nw) = $new_gid "
            "WITH nw, (nw.supersessionCandidateId IS NOT NULL "
            "          OR (coalesce(nw.supersessionLockedIn, false) = true "
            "              AND nw.supersessionTargetId IS NOT NULL)) AS keeps_own "
            "SET nw.supersessionTargetId = CASE "
            "      WHEN coalesce(nw.supersessionLockedIn, false) = true "
            "           AND nw.supersessionTargetId IS NOT NULL "
            "      THEN nw.supersessionTargetId ELSE $old_id END, "
            "    nw.supersessionBand = CASE WHEN keeps_own THEN nw.supersessionBand ELSE $band END, "
            "    nw.supersessionChallengeId = CASE WHEN keeps_own THEN nw.supersessionChallengeId ELSE $tid END, "
            "    nw.supersessionSources = CASE WHEN keeps_own THEN nw.supersessionSources ELSE $sources END, "
            "    nw.supersessionUpdatedAt = $now",
            params={
                "new_gid": new_gid,
                "old_id": old_id,
                "band": persisted_evaluation["band"],
                "tid": transition_id,
                "sources": persisted_sources_json,
                "now": now,
            },
        )

    # Wire review_verdicts metadata on Point challenges so VerdictLayer sees them
    if label == "Point":
        if new_gid is not None:
            proj.g.query(
                "MATCH (nw:Point) WHERE ID(nw) = $new_gid "
                "SET nw.temporal_candidate = true, "
                "    nw.temporal_target_id = $old_id, "
                "    nw.reviewDecision = coalesce(nw.reviewDecision, 'queued'), "
                "    nw.reviewConfidence = $conf, "
                "    nw.reviewDecisionAt = coalesce(nw.reviewDecisionAt, $now)",
                params={
                    "new_gid": new_gid,
                    "old_id": old_id,
                    "conf": persisted_evaluation["confidence"],
                    "now": now,
                },
            )
        if old_gid is not None:
            proj.g.query(
                "MATCH (old:Point) WHERE ID(old) = $old_gid "
                "SET old.reviewVerdictCandidate = $new_id",
                params={"old_gid": old_gid, "new_id": new_id},
            )

    _jlabel = label if label in ("Point", "Object", "Subject", "Event") else "Point"
    if label == "Point":
        if old_gid is not None:
            _journal_supersession_state(
                sdk, proj, _jlabel, old_id, gid=old_gid, include_point_review=True)
        if new_gid is not None:
            _journal_supersession_state(
                sdk, proj, _jlabel, new_id, gid=new_gid, include_point_review=True)
    else:
        if old_gid is not None:
            _journal_supersession_state(sdk, proj, _jlabel, old_id, gid=old_gid)
        if new_gid is not None:
            _journal_supersession_state(sdk, proj, _jlabel, new_id, gid=new_gid)

    return False, {
        "superseded": False,
        "contested": True,
        "predecessor_preserved": True,
        "id": old_id,
        "old_id": old_id,
        "new_id": new_id,
        "label": label,
        "transition_id": transition_id,
        "band": metadata["band"],
        "band_label": metadata["band_label"],
        "confidence": evaluation["confidence"],
        "llr": evaluation["llr"],
        "ratio": evaluation["ratio"],
        "resistance": evaluation["resistance"],
        "corroboration_count": evaluation["corroboration_count"],
        "verifications": evaluation["verifications"],
        "should_stop_verifying": metadata["should_stop_verifying"],
        "needs_verification": metadata["needs_verification"],
        "stopping_reason": metadata["stopping_reason"],
        "needs_review": [item["id"] for item in downstream_review],
        "needs_review_details": downstream_review,
        "updated_at": now,
    }


def stamp_settled_supersession(
    proj: Any,
    old_id: str,
    new_id: str,
    meta: Mapping[str, Any],
    *,
    locked_in: bool = False,
    actor_id: str | None = None,
    old_gid: int | None = None,
    new_gid: int | None = None,
    sdk: Any = None,
    label: str | None = None,
    cache_denial: Any = None,
) -> None:
    """Stamp Band 3 (``settled``) metadata on ``old_id`` and ``new_id``."""
    persisted = meta.get("_persisted_state")
    if isinstance(persisted, Mapping):
        meta = {**meta, **persisted}
    if cache_denial is not None:
        _record_only_supersession(sdk, label, meta, cache_denial)
        return
    old_res = _resolve_node(proj, old_id)
    new_res = _resolve_node(proj, new_id)
    resolved_old_gid = old_gid if old_gid is not None else (old_res[0] if old_res is not None else None)
    resolved_new_gid = new_gid if new_gid is not None else (new_res[0] if new_res is not None else None)
    old_id = old_res[3] if old_res is not None else str(old_id)
    new_id = new_res[3] if new_res is not None else str(new_id)
    raw_tid = meta.get("transition_id")
    if not raw_tid or str(raw_tid).startswith(("sup__", "sup2.")):
        tid = make_transition_id(old_id, new_id)
    else:
        tid = str(raw_tid)
    now = str(meta.get("updated_at") or _now_iso())
    prior_status = str(meta.get("prior_status") or "live")
    if resolved_old_gid is not None:
        proj.g.query(
            "MATCH (old) WHERE ID(old) = $old_gid "
            "SET old.supersessionBand = $band, "
            "    old.supersessionCandidateId = $new_id, "
            "    old.supersessionChallengeId = $tid, "
            "    old.supersessionLLR = $llr, "
            "    old.supersessionConfidence = $conf, "
            "    old.supersessionRatio = $ratio, "
            "    old.supersessionSources = $sources, "
            "    old.supersessionVerifications = $verifs, "
            "    old.supersessionUpdatedAt = $now, "
            "    old.supersessionLockedIn = $locked_in, "
            "    old.supersessionLockedInBy = $actor_id, "
            "    old.supersessionPriorStatus = coalesce(old.supersessionPriorStatus, $prior_status)",
            params={
                "old_gid": resolved_old_gid,
                "band": BAND_SETTLED,
                "new_id": new_id,
                "tid": tid,
                "llr": float(meta.get("llr") or 0.0),
                "conf": float(meta.get("confidence") or 0.95),
                "ratio": (float(meta["ratio"])
                          if meta.get("ratio") is not None else 1.0),
                "sources": str(
                    meta.get("persisted_sources_json")
                    or meta.get("sources_json")
                    or "[]"
                ),
                "verifs": int(meta.get("verifications") or 0),
                "now": now,
                "locked_in": bool(locked_in),
                "actor_id": actor_id,
                "prior_status": prior_status,
            },
        )
    if resolved_new_gid is not None:
        proj.g.query(
            "MATCH (nw) WHERE ID(nw) = $new_gid "
            "WITH nw, "
            "     (nw.supersessionCandidateId IS NOT NULL) AS keeps_own, "
            "     (coalesce(nw.supersessionLockedIn, false) = true "
            "      AND nw.supersessionTargetId IS NOT NULL) AS has_inbound_lock "
            "SET nw.supersessionTargetId = CASE "
            "      WHEN has_inbound_lock AND NOT $locked_in "
            "      THEN nw.supersessionTargetId ELSE $old_id END, "
            "    nw.supersessionBand = CASE "
            "      WHEN keeps_own OR (has_inbound_lock AND NOT $locked_in) "
            "      THEN nw.supersessionBand ELSE $band END, "
            "    nw.supersessionChallengeId = CASE "
            "      WHEN keeps_own OR (has_inbound_lock AND NOT $locked_in) "
            "      THEN nw.supersessionChallengeId ELSE $tid END, "
            "    nw.supersessionLockedIn = CASE "
            "      WHEN $locked_in OR coalesce(nw.supersessionLockedIn, false) = true "
            "      THEN true ELSE false END, "
            "    nw.supersessionUpdatedAt = $now",
            params={
                "new_gid": resolved_new_gid,
                "old_id": old_id,
                "band": BAND_SETTLED,
                "tid": tid,
                "locked_in": bool(locked_in),
                "now": now,
            },
        )
    if sdk is not None:
        _olabel = (
            label if label in ("Point", "Object", "Subject", "Event")
            else _supersession_label(old_res[1] if old_res is not None else ())
        )
        _nlabel = (
            label if label in ("Point", "Object", "Subject", "Event")
            else _supersession_label(new_res[1] if new_res is not None else ())
        )
        if resolved_old_gid is not None:
            _journal_supersession_state(
                sdk, proj, _olabel, old_id, gid=resolved_old_gid)
        if resolved_new_gid is not None:
            _journal_supersession_state(
                sdk, proj, _nlabel, new_id, gid=resolved_new_gid)


def corroborate_supersession(
    sdk: Any,
    old_id: str,
    new_id: str,
    *,
    sources: Iterable[Any] = (),
    verifications: int = 0,
    challenge_is_decision: bool = False,
    visibility: Any = None,
) -> dict[str, Any]:
    """Add independent corroboration or verification to a supersession challenge.

    Re-evaluates the 3-band SPRT model; if the challenge crosses the Band 3
    stopping threshold, settles it cleanly through the canonical SDK write path.
    """
    proj = sdk._get_proj()
    vis_set = current_ep_visibility_scope()
    has_scope = visibility is not None or vis_set is not None
    old_res = _resolve_node(proj, old_id)
    if old_res is None:
        raise ValueError(f"Supersession target not found: {old_id!r}")
    old_gid, labels, _props, old_id = old_res
    label = _supersession_label(labels)
    new_res = _resolve_node(proj, new_id)
    new_gid = new_res[0] if new_res is not None else None
    new_id = new_res[3] if new_res is not None else str(new_id)
    if has_scope and (
        not _is_visible_to_caller(old_id, visibility=visibility, vis_set=vis_set)
        or not _is_visible_to_caller(new_id, visibility=visibility, vis_set=vis_set)
    ):
        raise ValueError("Supersession target not found")

    should_settle, payload = evaluate_and_record_supersession(
        sdk,
        old_id,
        new_id,
        label=label,
        extra_sources=sources,
        extra_verifications=verifications,
        challenge_is_decision=challenge_is_decision,
        visibility=visibility,
    )
    if not should_settle:
        return payload

    # Crossed SPRT Band 3 stopping bound -> settle cleanly!
    res = _execute_settled_supersession(
        sdk, label, old_id, new_id, visibility=visibility
    )
    stamp_settled_supersession(
        proj, old_id, new_id, payload, locked_in=False, old_gid=old_gid,
        new_gid=new_gid, sdk=sdk, label=label,
    )
    return {
        **res,
        "transition_id": payload["transition_id"],
        "band": BAND_SETTLED,
        "band_label": BAND_LABELS[BAND_SETTLED],
        "confidence": payload["confidence"],
        "llr": payload["llr"],
        "ratio": payload["ratio"],
        "should_stop_verifying": True,
        "needs_verification": False,
        "stopping_reason": payload.get("stopping_reason") or "sprt_threshold",
        "locked_in": False,
    }


def _settle_event_supersession(
    sdk: Any,
    old_id: str,
    new_id: str,
    *,
    visibility: Any = None,
) -> dict[str, Any]:
    """Settle an ``:Event`` decision supersession via the Event lifecycle.

    Preserves the decision state table (``docs/ONTOLOGY.md`` §4.5): a replaced
    decision carries ``status='superseded'`` AND ``endedAt`` (stamped only when
    absent, with a marker so Restore can return it to its prior open state).
    Never writes Point-only ``CORRECTS``/``outdated`` semantics.

    Mirrors the family arms' guards: a terminal predecessor is never
    re-terminalized (its successor lineage stays intact) and the successor must
    be a live same-family ``:Event`` carrying a name.
    """
    proj = sdk._get_proj()
    old_res = _resolve_node(proj, old_id)
    if old_res is None or "Event" not in set(old_res[1] or ()):
        raise ValueError(f"Event supersession: no :Event {old_id!r}")
    old_gid, _old_labels, old_props, old_id = old_res
    _event_predecessor_guard(old_id, old_props)
    _, successor_name = _event_successor_guard(
        proj, old_id, new_id, old_props=old_props, old_gid=old_gid
    )
    now = _now_iso()
    prior_status = str(old_props.get("status") or "live").strip().lower() or "live"
    is_decision = names_a_decision(old_props.get("eventKind"))
    prior_ended = old_props.get("endedAt")
    has_ended = bool(prior_ended is not None and str(prior_ended).strip())
    existing_prior = old_props.get("supersessionPriorStatus")
    update_props: dict[str, Any] = {
        "status": "superseded",
        "supersededBy": successor_name,
        "supersededAt": now,
        "supersessionPriorStatus": (
            str(existing_prior) if existing_prior else prior_status
        ),
    }
    if is_decision and not has_ended:
        update_props["endedAt"] = now
        update_props["supersessionStampedEndedAt"] = True
    applied = sdk.update_knowledge(old_id, **update_props)
    if not applied:
        raise ValueError(
            f"Event supersession: the write on :Event {old_id!r} matched no row "
            "— nothing was superseded"
        )
    downstream = (
        _decision_downstream_review(proj, old_id, visibility=visibility, _node_gid=old_gid)
        if is_decision else []
    )
    return {
        "superseded": True,
        "id": old_id,
        "label": "Event",
        "superseded_by": successor_name,
        "superseded_at": now,
        "needs_review": [item["id"] for item in downstream],
        "needs_review_details": downstream,
    }


def _execute_settled_supersession(
    sdk: Any,
    label: str,
    old_id: str,
    new_id: str,
    *,
    visibility: Any = None,
) -> dict[str, Any]:
    if label == "Point":
        return sdk._supersede_point(old_id, new_id, _bypass_probabilistic_gate=True)
    if label == "Event":
        return _settle_event_supersession(sdk, old_id, new_id, visibility=visibility)
    return sdk._supersede_entity(label, old_id, new_id, _bypass_probabilistic_gate=True)


@dataclass(frozen=True)
class ResolvedTransitionEndpoints:
    """Structured supersession endpoints resolved once from caller input.

    Carrying this value through authorization and mutation prevents canonical
    node IDs shaped like ``sup__a__b`` from being reparsed as transitions.
    """

    old_id: str
    new_id: str | None
    label: str
    explicit_new: bool = False
    old_gid: int | None = None
    old_props: Mapping[str, Any] | None = None


def resolve_transition_target(
    proj: Any,
    transition_or_old_id: str,
    *,
    explicit_old_id: str | None = None,
    explicit_new_id: str | None = None,
) -> ResolvedTransitionEndpoints:
    """Resolve structured endpoints from explicit IDs, ``sup2.`` IDs, a direct
    node ID, or a legacy ``sup__<old>__<new>`` transition ID."""
    if explicit_old_id:
        old_res = _resolve_node(proj, explicit_old_id)
        if old_res is None:
            raise ValueError(f"Supersession target not found: {explicit_old_id!r}")
        raw_old = explicit_old_id
        old_canon = old_res[3]
        path_direct = _resolve_node(proj, transition_or_old_id)
        if (
            transition_or_old_id in (explicit_old_id, old_canon)
            or (path_direct is not None and path_direct[0] == old_res[0])
        ):
            raw_new = explicit_new_id
            explicit_new = bool(explicit_new_id)
        elif path_direct is not None:
            raise ValueError(
                f"Transition identifier {transition_or_old_id!r} does not match "
                f"predecessor {explicit_old_id!r}"
            )
        elif explicit_new_id and transition_or_old_id in {
            make_transition_id(explicit_old_id, explicit_new_id),
            make_transition_id(old_canon, explicit_new_id),
            make_transition_id(old_canon, _canonical_node_id(proj, explicit_new_id)),
            f"sup__{explicit_old_id}__{explicit_new_id}",
            f"sup__{old_canon}__{explicit_new_id}",
            f"sup__{old_canon}__{_canonical_node_id(proj, explicit_new_id)}",
        }:
            raw_new = explicit_new_id
            explicit_new = True
        else:
            parsed = parse_transition_id(transition_or_old_id)
            if parsed is None:
                raise ValueError(
                    f"Transition identifier {transition_or_old_id!r} does not match "
                    f"predecessor {explicit_old_id!r}"
                )
            parsed_old_res = _resolve_node(proj, parsed[0])
            if parsed_old_res is None or parsed_old_res[0] != old_res[0]:
                raise ValueError(
                    f"Transition identifier {transition_or_old_id!r} does not match "
                    f"predecessor {explicit_old_id!r}"
                )
            if explicit_new_id and (
                _canonical_node_id(proj, explicit_new_id)
                != _canonical_node_id(proj, parsed[1])
            ):
                raise ValueError(
                    f"Transition successor {explicit_new_id!r} does not match "
                    f"transition path {transition_or_old_id!r}"
                )
            raw_new = explicit_new_id or parsed[1]
            explicit_new = True
    else:
        if (direct := _resolve_node(proj, transition_or_old_id)) is not None:
            old_res = direct
            raw_old = transition_or_old_id
            raw_new = None
            explicit_new = False
        elif (v2 := _parse_v2_transition_id(transition_or_old_id)) is not None:
            raw_old, raw_new = v2
            explicit_new = True
            old_res = _resolve_node(proj, raw_old)
        else:
            parsed = parse_transition_id(transition_or_old_id)
            if parsed is None:
                raise ValueError(
                    f"Supersession target not found: {transition_or_old_id!r}"
                )
            raw_old, raw_new = parsed
            explicit_new = True
            old_res = _resolve_node(proj, raw_old)
        if explicit_new_id:
            if explicit_new:
                if (
                    _canonical_node_id(proj, explicit_new_id)
                    != _canonical_node_id(proj, str(raw_new or ""))
                ):
                    raise ValueError(
                        f"Transition successor {explicit_new_id!r} does not match "
                        f"transition path {transition_or_old_id!r}"
                    )
            else:
                raw_new = explicit_new_id
                explicit_new = True

    if old_res is None:
        raise ValueError(f"Supersession target not found: {raw_old!r}")
    old_gid, labels, props, canonical_id = old_res
    label = _supersession_label(labels)
    if raw_new is None:
        cand = props.get("supersessionCandidateId")
        raw_new = str(cand) if cand else None
    resolved_new = _canonical_node_id(proj, raw_new) if raw_new else None
    return ResolvedTransitionEndpoints(
        old_id=canonical_id,
        new_id=resolved_new,
        label=label,
        explicit_new=explicit_new,
        old_gid=old_gid,
        old_props=props,
    )


def resolve_transition_endpoints(proj: Any, transition_or_old_id: str) -> tuple[str, str | None, str]:
    """Resolve ``(old_id, new_id, label)`` from a ``transition_id`` or ``old_id``.

    Returns the node's canonical identity (the key the lookups matched), never
    the caller's alias — the write arms match ``{id: …}`` and an un-canonicalized
    url/eventId alias would silently no-op while reporting success.
    """
    target = resolve_transition_target(proj, transition_or_old_id)
    return target.old_id, target.new_id, target.label


def _other_approved_inbound_predecessor(
    proj: Any,
    nw_canon: str,
    nw_props: Mapping[str, Any],
    *,
    target_gid: int,
    exclude_gid: int,
) -> tuple[str, str | None] | None:
    """Return ``(oid, stored_challenge_id)`` for another locked-in settled
    predecessor whose candidate resolves to ``target_gid``, if any."""
    nw_keys = list({
        k
        for k in (nw_canon, nw_props.get("id"), nw_props.get("eventId"), nw_props.get("url"))
        if isinstance(k, str) and k
    })
    if not nw_keys:
        return None
    rows = proj.g.ro_query(
        "MATCH (other) "
        "WHERE ID(other) <> $exclude_gid "
        "AND (other:Point OR other:Object OR other:Subject OR other:Event) "
        "AND other.supersessionCandidateId IN $nw_keys "
        "AND coalesce(other.supersessionLockedIn, false) = true "
        "AND (toLower(coalesce(other.status, '')) = 'superseded' "
        "     OR toLower(coalesce(other.supersessionBand, '')) = 'settled') "
        "RETURN coalesce(other.id, other.eventId, other.url) AS oid, "
        "       other.supersessionChallengeId AS chal, "
        "       other.supersessionCandidateId AS cand "
        "ORDER BY ID(other) ASC",
        params={"exclude_gid": exclude_gid, "nw_keys": nw_keys},
    ).result_set
    for row in rows or ():
        if not row or len(row) < 3 or not row[0] or not row[2]:
            continue
        cand_res = _resolve_node(proj, str(row[2]))
        if cand_res is not None and cand_res[0] == target_gid:
            chal = str(row[1]) if row[1] else None
            return str(row[0]), chal
    return None


def _successor_cleanup_scope(
    proj: Any,
    nw_props: Mapping[str, Any],
    *,
    old_id: str,
    nw_canon: str,
) -> tuple[bool, bool, bool]:
    """Determine which supersession properties on successor ``nw`` belong to ``old_id -> nw_canon``.

    Returns ``(clear_target, clear_shared, should_unlock)``:
      - ``clear_target``: True when ``nw.supersessionTargetId`` is absent or points to ``old_id``.
      - ``clear_shared``: True when ``clear_target`` holds AND shared fields
        (``supersessionBand``, ``supersessionChallengeId``, ``supersessionSources``)
        belong to ``old_id -> nw_canon`` (never an outgoing ``nw -> C`` challenge).
      - ``should_unlock``: True when ``clear_target`` holds, ``nw`` is targeted by ``old_id``
        (or shares this transition with no unrelated lock), and ``nw`` is NOT itself a
        settled/superseded predecessor of another outgoing transition ``nw -> C``.
    """
    nw_target_raw = str(nw_props.get("supersessionTargetId") or "").strip()
    nw_target_canon = _canonical_node_id(proj, nw_target_raw) if nw_target_raw else ""
    target_matches_old = bool(nw_target_canon) and nw_target_canon == old_id
    clear_target = (not nw_target_canon) or target_matches_old

    shared_matches_this = _challenge_id_matches(
        proj,
        nw_props.get("supersessionChallengeId"),
        old_id,
        nw_canon,
        default_when_unparseable=not bool(nw_props.get("supersessionCandidateId")),
    )
    clear_shared = clear_target and shared_matches_this

    nw_status = str(nw_props.get("status") or "").strip().lower()
    nw_band = str(nw_props.get("supersessionBand") or "").strip().lower()
    nw_has_outgoing_settled = (
        not clear_shared
        and (
            nw_status == "superseded"
            or (nw_band == BAND_SETTLED and bool(nw_props.get("supersessionCandidateId")))
        )
    )
    should_unlock = (target_matches_old or clear_shared) and not nw_has_outgoing_settled
    return clear_target, clear_shared, should_unlock


def approve_and_lock_in_supersession(
    sdk: Any,
    transition_or_old_id: str,
    *,
    new_id: str | None = None,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    resolved: ResolvedTransitionEndpoints | None = None,
) -> dict[str, Any]:
    """Authorized Approve & Lock In: immediately settles to Band 3 (``settled``)
    and stamps ``supersessionLockedIn=True`` so low-authority chatter cannot
    silently undo it. Remains cleanly reversible via :func:`restore_superseded_node`."""
    proj = sdk._get_proj()
    if resolved is not None:
        old_id, resolved_new_id, label = resolved.old_id, resolved.new_id, resolved.label
        old_res = (
            _resolve_node_by_gid(proj, resolved.old_gid, fallback_id=old_id)
            if resolved.old_gid is not None
            else _resolve_node(proj, old_id)
        )
    else:
        old_id, resolved_new_id, label = resolve_transition_endpoints(proj, transition_or_old_id)
        old_res = _resolve_node(proj, old_id)
    target_new_id = new_id or resolved_new_id
    if not target_new_id:
        raise ValueError(f"No supersession candidate found for {old_id!r}")
    new_res = _resolve_node(proj, target_new_id)
    old_gid = old_res[0] if old_res is not None else None
    old_props = old_res[2] if old_res is not None else {}
    old_id = old_res[3] if old_res is not None else old_id
    new_gid = new_res[0] if new_res is not None else None
    target_new_id = new_res[3] if new_res is not None else str(target_new_id)

    already_superseded = (
        str(old_props.get("status") or "").lower() == "superseded"
    )
    if already_superseded:
        raise ValueError(
            f"Entity {old_id!r} is already terminal (superseded) — restore it "
            "instead of approving another successor"
        )

    # Preserve terminal-Event error ordering: a dead Event refuses any
    # re-supersession before the candidate mismatch check below.
    if label == "Event":
        _event_predecessor_guard(old_id, old_props)

    current_cand_raw = str(old_props.get("supersessionCandidateId") or "").strip()
    current_cand = (
        _canonical_node_id(proj, current_cand_raw) if current_cand_raw else None
    )
    if current_cand and target_new_id != current_cand:
        raise ValueError(
            f"Transition successor {target_new_id!r} does not match the current "
            f"candidate {current_cand!r} for {old_id!r}"
        )

    _, meta = evaluate_and_record_supersession(
        sdk,
        old_id,
        target_new_id,
        label=label,
        explicit_lock_in=True,
        actor_id=actor_id,
        visibility=visibility,
    )

    res = _execute_settled_supersession(
        sdk, label, old_id, target_new_id, visibility=visibility
    )

    if label == "Event" and "needs_review" not in res:
        review = meta.get("needs_review_details")
        if review is None:
            review = _decision_downstream_review(
                proj, old_id, visibility=visibility, _node_gid=old_gid
            )
        res = {
            **res,
            "needs_review": [item["id"] for item in review],
            "needs_review_details": review,
        }

    stamp_settled_supersession(
        proj,
        old_id,
        target_new_id,
        meta,
        locked_in=True,
        actor_id=actor_id,
        old_gid=old_gid,
        new_gid=new_gid,
        sdk=sdk,
        label=label,
    )
    return {
        **res,
        "action": "approved_and_locked_in",
        "transition_id": meta["transition_id"],
        "old_id": old_id,
        "new_id": target_new_id,
        "band": BAND_SETTLED,
        "band_label": BAND_LABELS[BAND_SETTLED],
        "locked_in": True,
        "locked_in_by": actor_id,
        "reason": reason,
        "should_stop_verifying": True,
        "needs_verification": False,
        "stopping_reason": "authorized_lock_in",
        "reversible": True,
    }


def reject_supersession_challenge(
    sdk: Any,
    transition_or_old_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    resolved: ResolvedTransitionEndpoints | None = None,
) -> dict[str, Any]:
    """Keep Previous / Reject: dismiss a contested supersession challenge and
    keep the predecessor active."""
    proj = sdk._get_proj()
    if resolved is not None:
        old_id, cand_id, label = resolved.old_id, resolved.new_id, resolved.label
        old_res = (
            _resolve_node_by_gid(proj, resolved.old_gid, fallback_id=old_id)
            if resolved.old_gid is not None
            else _resolve_node(proj, old_id)
        )
    else:
        old_id, cand_id, label = resolve_transition_endpoints(proj, transition_or_old_id)
        old_res = _resolve_node(proj, old_id)
    if old_res is None:
        raise ValueError(f"Supersession target not found: {old_id!r}")
    old_gid, _old_labels, old_props, old_id = old_res
    status_norm = str(old_props.get("status") or "live").strip().lower()
    band_norm = str(old_props.get("supersessionBand") or "").strip().lower()
    current_cand_raw = str(old_props.get("supersessionCandidateId") or "").strip()
    current_cand = _canonical_node_id(proj, current_cand_raw) if current_cand_raw else ""
    chal_matches_outgoing = _challenge_id_matches(
        proj,
        old_props.get("supersessionChallengeId"),
        old_id,
        current_cand,
        default_when_unparseable=True,
    )
    is_pending = (
        status_norm != "superseded"
        and not bool(old_props.get("supersededBy"))
        and band_norm in (BAND_UNVERIFIED_CHALLENGE, BAND_LIKELY_SUPERSEDED)
        and bool(current_cand)
        and chal_matches_outgoing
    )
    if not is_pending or (cand_id and cand_id != current_cand):
        raise ValueError(f"No pending supersession challenge for {old_id!r}")
    effective_cand = cand_id or current_cand
    now = _now_iso()
    surviving_inbound_on_old = _other_approved_inbound_predecessor(
        proj, old_id, old_props, target_gid=old_gid, exclude_gid=old_gid
    )
    if surviving_inbound_on_old is not None:
        surv_oid, surv_chal = surviving_inbound_on_old
        surv_tid = surv_chal or make_transition_id(surv_oid, old_id)
        proj.g.query(
            "MATCH (old) WHERE ID(old) = $old_gid "
            "REMOVE old.supersessionCandidateId, old.supersessionLLR, "
            "       old.supersessionConfidence, old.supersessionRatio, "
            "       old.supersessionSources, old.supersessionVerifications, "
            "       old.supersessionPriorStatus "
            "SET old.supersessionTargetId = $surv_oid, "
            "    old.supersessionBand = $settled_band, "
            "    old.supersessionChallengeId = $surv_tid, "
            "    old.supersessionLockedIn = true, "
            "    old.supersessionUpdatedAt = $now",
            params={
                "old_gid": old_gid,
                "surv_oid": surv_oid,
                "settled_band": BAND_SETTLED,
                "surv_tid": surv_tid,
                "now": now,
            },
        )
    else:
        proj.g.query(
            "MATCH (old) WHERE ID(old) = $old_gid "
            "REMOVE old.supersessionBand, old.supersessionCandidateId, old.supersessionChallengeId, "
            "       old.supersessionLLR, old.supersessionConfidence, old.supersessionRatio, "
            "       old.supersessionSources, old.supersessionVerifications, "
            "       old.supersessionPriorStatus "
            "SET old.supersessionUpdatedAt = $now",
            params={"old_gid": old_gid, "now": now},
        )
    if effective_cand:
        nw_res = _resolve_node(proj, effective_cand)
        if nw_res is not None:
            nw_gid, _nw_labels, nw_props, nw_canon = nw_res
            clear_target, clear_shared, _ = _successor_cleanup_scope(
                proj, nw_props, old_id=old_id, nw_canon=nw_canon
            )
            remaining_inbound = _other_approved_inbound_predecessor(
                proj, nw_canon, nw_props, target_gid=nw_gid, exclude_gid=old_gid
            )
            if remaining_inbound is not None:
                remaining_oid, remaining_chal = remaining_inbound
                if clear_target:
                    set_clauses = [
                        "nw.supersessionTargetId = $remaining_inbound",
                        "nw.supersessionLockedIn = true",
                        "nw.supersessionUpdatedAt = $now",
                    ]
                    q_params: dict[str, Any] = {
                        "nw_gid": nw_gid,
                        "remaining_inbound": remaining_oid,
                        "now": now,
                    }
                    remove_clause = ""
                    if clear_shared:
                        set_clauses.extend([
                            "nw.supersessionBand = $settled_band",
                            "nw.supersessionChallengeId = $remaining_tid",
                        ])
                        q_params["settled_band"] = BAND_SETTLED
                        q_params["remaining_tid"] = remaining_chal or make_transition_id(
                            remaining_oid, nw_canon
                        )
                        remove_clause = " REMOVE nw.supersessionSources"
                    proj.g.query(
                        "MATCH (nw) WHERE ID(nw) = $nw_gid "
                        f"SET {', '.join(set_clauses)}{remove_clause}",
                        params=q_params,
                    )
            elif clear_target:
                remove_props = ["nw.supersessionTargetId"]
                if clear_shared:
                    remove_props.extend([
                        "nw.supersessionBand",
                        "nw.supersessionChallengeId",
                        "nw.supersessionSources",
                    ])
                proj.g.query(
                    "MATCH (nw) WHERE ID(nw) = $nw_gid "
                    f"REMOVE {', '.join(remove_props)} "
                    "SET nw.supersessionUpdatedAt = $now",
                    params={"nw_gid": nw_gid, "now": now},
                )
            # Keep Previous always decides the rejected Point challenger, whether
            # or not any cleanup ran above.
            proj.g.query(
                "MATCH (nw:Point) WHERE ID(nw) = $nw_gid "
                "SET nw.reviewDecision = 'decided', "
                "    nw.reviewVerdict = 'reject', "
                "    nw.reviewVerdictAt = $now, "
                "    nw.reviewVerdictBy = $actor",
                params={"nw_gid": nw_gid, "now": now, "actor": actor_id},
            )
            _nw_label = _supersession_label(_nw_labels)
            if clear_target or remaining_inbound is not None or _nw_label == "Point":
                _journal_supersession_state(
                    sdk, proj, _nw_label, nw_canon, gid=nw_gid,
                    include_point_review=(_nw_label == "Point"))
    _jlabel = (
        label if label in ("Point", "Object", "Subject", "Event")
        else _supersession_label(old_res[1] if old_res is not None else ())
    )
    _journal_supersession_state(
        sdk, proj, _jlabel, old_id, gid=old_gid,
        include_point_review=(_jlabel == "Point"))
    return {
        "action": "rejected_keep_previous",
        "old_id": old_id,
        "new_id": effective_cand,
        "label": label,
        "status": "live",
        "rejected_by": actor_id,
        "reason": reason,
        "updated_at": now,
    }


def restore_superseded_node(
    sdk: Any,
    entity_or_transition_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    resolved: ResolvedTransitionEndpoints | None = None,
) -> dict[str, Any]:
    """Reversible Restore: restore a superseded / locked-in predecessor back to
    ``status='live'`` while preserving audit history timestamps."""
    proj = sdk._get_proj()
    if resolved is not None:
        old_id, cand_id, label = resolved.old_id, resolved.new_id, resolved.label
        old_res = (
            _resolve_node_by_gid(proj, resolved.old_gid, fallback_id=old_id)
            if resolved.old_gid is not None
            else _resolve_node(proj, old_id)
        )
    else:
        old_id, cand_id, label = resolve_transition_endpoints(proj, entity_or_transition_id)
        old_res = _resolve_node(proj, old_id)
    if old_res is None:
        raise ValueError(f"Entity not found: {old_id!r}")
    old_gid, _labels, props, old_id = old_res
    current_cand_raw = str(props.get("supersessionCandidateId") or "").strip()
    current_cand = (
        _canonical_node_id(proj, current_cand_raw) if current_cand_raw else None
    )
    if current_cand:
        if cand_id and cand_id != current_cand:
            raise ValueError(
                f"Transition successor {cand_id!r} does not match the current "
                f"candidate {current_cand!r} for {old_id!r}"
            )
        cand_id = current_cand
    elif cand_id:
        raise ValueError(
            f"Transition successor {cand_id!r} does not match the current "
            f"candidate None for {old_id!r}"
        )
    status_norm = str(props.get("status") or "").strip().lower()
    band_norm = str(props.get("supersessionBand") or "").strip().lower()
    # A terminal word other than 'superseded' means the record was retired by
    # something else (archived/retracted/deprecated); supersession props it once
    # carried — or still carries — must not let restore undo that retirement.
    retired_other_way = (
        status_norm in _EVENT_TERMINAL_STATUSES and status_norm != "superseded"
    )
    settled_outgoing = False
    if band_norm == BAND_SETTLED and props.get("supersessionCandidateId"):
        cand_canon = _canonical_node_id(proj, str(props.get("supersessionCandidateId")))
        settled_outgoing = _challenge_id_matches(
            proj,
            props.get("supersessionChallengeId"),
            old_id,
            cand_canon,
            default_when_unparseable=not bool(props.get("supersessionTargetId")),
        )
    # `outdated=true` + an inbound CORRECTS edge is also written by invalidation
    # (invalid_at + corrected_by_id) with status left live, so it identifies no
    # supersession — only supersession state does.
    has_supersession_state = not retired_other_way and (
        status_norm == "superseded"
        or bool(props.get("supersededBy"))
        or str(props.get("goalState") or "").strip().lower() == "superseded"
        or settled_outgoing
    )
    if not has_supersession_state:
        raise ValueError(f"Entity {old_id!r} carries no supersession state")

    prior_status = str(props.get("supersessionPriorStatus") or "live")
    if prior_status in ("superseded", "outdated", "retracted", "archived", "deprecated"):
        prior_status = "live"
    now = _now_iso()
    surviving_inbound_on_old = _other_approved_inbound_predecessor(
        proj, old_id, props, target_gid=old_gid, exclude_gid=old_gid
    )
    surv_oid = surviving_inbound_on_old[0] if surviving_inbound_on_old is not None else None
    surv_tid = (
        (surviving_inbound_on_old[1] or make_transition_id(surv_oid, old_id))
        if surviving_inbound_on_old is not None and surv_oid is not None
        else None
    )

    if label == "Point":
        # Detach only the supersession CORRECTS edge when the successor is known,
        # so an independent invalidation CORRECTS edge survives restore.
        if cand_id:
            cand_res = _resolve_node(proj, cand_id)
            if cand_res is not None:
                proj.g.query(
                    "MATCH (nw:Point)-[r:CORRECTS]->(old:Point) "
                    "WHERE ID(nw) = $cand_gid AND ID(old) = $old_gid DELETE r",
                    params={"cand_gid": cand_res[0], "old_gid": old_gid},
                )
        else:
            proj.g.query(
                "MATCH (nw:Point)-[r:CORRECTS]->(old:Point) WHERE ID(old) = $old_gid DELETE r",
                params={"old_gid": old_gid},
            )
        rem_rows = proj.g.ro_query(
            "MATCH (:Point)-[r:CORRECTS]->(old:Point) WHERE ID(old) = $old_gid RETURN count(r)",
            params={"old_gid": old_gid},
        ).result_set
        remaining_corrects = int(rem_rows[0][0]) if rem_rows and rem_rows[0] else 0
        pt_params: dict[str, Any] = {
            "old_gid": old_gid,
            "status": prior_status,
            "now": now,
            "actor": actor_id,
        }
        if surviving_inbound_on_old is not None:
            lock_set = (
                "    old.supersessionLockedIn = true, "
                "    old.supersessionTargetId = $surv_oid, "
                "    old.supersessionBand = $settled_band, "
                "    old.supersessionChallengeId = $surv_tid, "
            )
            lock_remove = "       old.supersessionCandidateId, old.supersessionLLR, "
            pt_params["surv_oid"] = surv_oid
            pt_params["settled_band"] = BAND_SETTLED
            pt_params["surv_tid"] = surv_tid
        else:
            lock_set = "    old.supersessionLockedIn = false, "
            lock_remove = (
                "       old.supersessionBand, old.supersessionCandidateId, "
                "       old.supersessionChallengeId, old.supersessionLLR, "
            )
        if remaining_corrects > 0:
            proj.g.query(
                "MATCH (old:Point) WHERE ID(old) = $old_gid "
                "SET old.status = $status, "
                "    old.outdated = true, "
                f"{lock_set}"
                "    old.supersessionRestoredAt = $now, "
                "    old.supersessionRestoredBy = $actor, "
                "    old.supersessionUpdatedAt = $now "
                "REMOVE old.supersededBy, old.supersededAt, "
                f"{lock_remove}"
                "       old.supersessionConfidence, old.supersessionRatio, "
                "       old.supersessionSources, old.supersessionVerifications, old.supersessionPriorStatus",
                params=pt_params,
            )
        else:
            proj.g.query(
                "MATCH (old:Point) WHERE ID(old) = $old_gid "
                "SET old.status = $status, "
                "    old.outdated = false, "
                f"{lock_set}"
                "    old.supersessionRestoredAt = $now, "
                "    old.supersessionRestoredBy = $actor, "
                "    old.supersessionUpdatedAt = $now "
                "REMOVE old.expiredAt, old.validTo, old.validToPrecision, "
                "       old.supersededBy, old.supersededAt, "
                f"{lock_remove}"
                "       old.supersessionConfidence, old.supersessionRatio, "
                "       old.supersessionSources, old.supersessionVerifications, old.supersessionPriorStatus",
                params=pt_params,
            )
    elif label == "Event":
        # Restore an Event cleanly via the Event lifecycle door — never write
        # Point-only CORRECTS/outdated semantics onto it. Clear the endedAt we
        # stamped for a decision that had not ended (and any draft's endedAt),
        # returning the record to its prior active status.
        clear: dict[str, Any] = {
            "status": prior_status,
            "supersededBy": None,
            "supersededAt": None,
            "supersessionLockedIn": surviving_inbound_on_old is not None,
            "supersessionRestoredAt": now,
            "supersessionRestoredBy": actor_id,
            "supersessionUpdatedAt": now,
            "supersessionBand": BAND_SETTLED if surviving_inbound_on_old is not None else None,
            "supersessionCandidateId": None,
            "supersessionChallengeId": surv_tid if surviving_inbound_on_old is not None else None,
            "supersessionLLR": None,
            "supersessionConfidence": None,
            "supersessionRatio": None,
            "supersessionSources": None,
            "supersessionVerifications": None,
            "supersessionPriorStatus": None,
            "supersessionStampedEndedAt": None,
        }
        if surviving_inbound_on_old is not None:
            clear["supersessionTargetId"] = surv_oid
        if bool(props.get("supersessionStampedEndedAt")) or prior_status == "draft":
            clear["endedAt"] = None
        sdk.update_knowledge(old_id, **clear)
    else:
        # Restore Object / Subject cleanly
        goal_reset = (
            ", old.goalState = 'active' "
            if props.get("goalState") == "superseded"
            else " "
        )
        obj_params: dict[str, Any] = {
            "old_gid": old_gid,
            "status": prior_status,
            "now": now,
            "actor": actor_id,
        }
        if surviving_inbound_on_old is not None:
            lock_set = (
                "    old.supersessionLockedIn = true, "
                "    old.supersessionTargetId = $surv_oid, "
                "    old.supersessionBand = $settled_band, "
                "    old.supersessionChallengeId = $surv_tid, "
            )
            lock_remove = "       old.supersessionCandidateId, old.supersessionLLR, "
            obj_params["surv_oid"] = surv_oid
            obj_params["settled_band"] = BAND_SETTLED
            obj_params["surv_tid"] = surv_tid
        else:
            lock_set = "    old.supersessionLockedIn = false, "
            lock_remove = (
                "       old.supersessionBand, old.supersessionCandidateId, "
                "       old.supersessionChallengeId, old.supersessionLLR, "
            )
        proj.g.query(
            f"MATCH (old:{label}) WHERE ID(old) = $old_gid "
            "SET old.status = $status, "
            f"{lock_set}"
            "    old.supersessionRestoredAt = $now, "
            "    old.supersessionRestoredBy = $actor, "
            "    old.supersessionUpdatedAt = $now"
            f"{goal_reset}"
            # #3644: the family supersession stamps validTo, so restoring the
            # row must clear it (a live entity with a closed window would read
            # as invalidated); no Object/Subject counterpart of the Point
            # CORRECTS edge holds one open.
            "REMOVE old.validTo, old.validToPrecision, "
            "       old.supersededBy, old.supersededAt, "
            f"{lock_remove}"
            "       old.supersessionConfidence, old.supersessionRatio, "
            "       old.supersessionSources, old.supersessionVerifications, old.supersessionPriorStatus",
            params=obj_params,
        )

    if cand_id:
        nw_res = _resolve_node(proj, cand_id)
        if nw_res is not None:
            nw_gid, _nw_labels, nw_props, nw_canon = nw_res
            clear_target, clear_shared, should_unlock = _successor_cleanup_scope(
                proj, nw_props, old_id=old_id, nw_canon=nw_canon
            )
            remaining_inbound = _other_approved_inbound_predecessor(
                proj, nw_canon, nw_props, target_gid=nw_gid, exclude_gid=old_gid
            )
            if remaining_inbound is not None:
                remaining_oid, remaining_chal = remaining_inbound
                if clear_target:
                    set_clauses = [
                        "nw.supersessionTargetId = $remaining_inbound",
                        "nw.supersessionLockedIn = true",
                        "nw.supersessionUpdatedAt = $now",
                    ]
                    q_params: dict[str, Any] = {
                        "nw_gid": nw_gid,
                        "remaining_inbound": remaining_oid,
                        "now": now,
                    }
                    remove_clause = ""
                    if clear_shared:
                        set_clauses.extend([
                            "nw.supersessionBand = $settled_band",
                            "nw.supersessionChallengeId = $remaining_tid",
                        ])
                        q_params["settled_band"] = BAND_SETTLED
                        q_params["remaining_tid"] = remaining_chal or make_transition_id(
                            remaining_oid, nw_canon
                        )
                        remove_clause = " REMOVE nw.supersessionSources"
                    proj.g.query(
                        "MATCH (nw) WHERE ID(nw) = $nw_gid "
                        f"SET {', '.join(set_clauses)}{remove_clause}",
                        params=q_params,
                    )
            elif clear_target:
                remove_props = ["nw.supersessionTargetId"]
                if clear_shared:
                    remove_props.extend([
                        "nw.supersessionBand",
                        "nw.supersessionChallengeId",
                        "nw.supersessionSources",
                    ])
                set_clauses = ["nw.supersessionUpdatedAt = $now"]
                if should_unlock:
                    set_clauses.insert(0, "nw.supersessionLockedIn = false")
                proj.g.query(
                    "MATCH (nw) WHERE ID(nw) = $nw_gid "
                    f"SET {', '.join(set_clauses)} "
                    f"REMOVE {', '.join(remove_props)}",
                    params={"nw_gid": nw_gid, "now": now},
                )

    if label in ("Point", "Event"):
        affected = [old_id] + ([cand_id] if cand_id else [])
        get_ep = getattr(sdk, "_get_ep", None)
        if callable(get_ep):
            with contextlib.suppress(Exception):
                ep = get_ep()
                if ep is not None and hasattr(ep, "invalidate_factor_messages"):
                    ep.invalidate_factor_messages(affected)
        mark_dirty = getattr(sdk, "_mark_dirty", None)
        if callable(mark_dirty):
            with contextlib.suppress(Exception):
                mark_dirty(affected)

    return {
        "action": "restored",
        "id": old_id,
        "old_id": old_id,
        "previous_successor_id": cand_id,
        "label": label,
        "status": prior_status,
        "locked_in": surviving_inbound_on_old is not None,
        "restored_at": now,
        "restored_by": actor_id,
        "reason": reason,
    }


# ── Caller-Visible Gating (#16596 / perm-d7 Non-Interference) ────────────────

def _is_visible_to_caller(
    node_id: str | None,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> bool:
    if not node_id:
        return False
    try:
        if visibility is not None:
            allowed_ids = getattr(visibility, "allowed_ids", None)
            if allowed_ids is not None and node_id not in allowed_ids:
                return False
            allows = getattr(visibility, "allows_node", None)
            if callable(allows):
                if not bool(allows(node_id)):
                    return False
            elif allowed_ids is None:
                # A policy carrying no usable metadata fails closed.
                return False
        return not (vis_set is not None and not is_id_visible(node_id, vis_set))
    except Exception:
        return False


def read_visible_supersession_state(
    proj: Any,
    node_props: Mapping[str, Any],
    *,
    visibility: Any = None,
    visible_ids: Iterable[str] | None = None,
    precomputed_grounding: tuple[dict[str, Any], bool] | None = None,
) -> dict[str, Any] | None:
    """Return caller-visible probabilistic supersession state, or ``None``.

    Enforces ``#16596`` / ``perm-d7`` non-interference:
      1. If the challenging successor node (``supersessionCandidateId``) is NOT
         in the caller's visibility scope, return ``None`` (zero contested pill,
         zero band shift, zero confidence leak).
      2. If a visibility scope is active and corroborating sources exist, filter
         sources to caller-visible sources only; if restricted sources were what
         pushed the band up, re-evaluate strictly on visible sources (or hide if
         zero visible evidence remains and the challenge came solely from
         restricted sources).
    """
    band = node_props.get("supersessionBand")
    cand_id = node_props.get("supersessionCandidateId")
    if not band or not cand_id:
        return None
    band_str = str(band)
    cand_str = str(cand_id)
    old_id = str(
        node_props.get("id") or node_props.get("eventId")
        or node_props.get("url") or ""
    )

    vis_set = resolve_visible_ids(
        frozenset(visible_ids) if visible_ids is not None else None
    )
    if vis_set is None:
        vis_set = current_ep_visibility_scope()

    has_scope = visibility is not None or vis_set is not None
    if has_scope and not _is_visible_to_caller(cand_str, visibility=visibility, vis_set=vis_set):
        return None

    stored_sources = _parse_stored_sources(node_props.get("supersessionSources"))
    # An inbound approval marks a successor supersessionLockedIn while its own
    # outgoing challenge can still be pending; only a settled band's lock is
    # the outgoing transition's explicit approval.
    outgoing_locked = (
        bool(node_props.get("supersessionLockedIn"))
        and band_str == BAND_SETTLED
    )
    verifications = int(node_props.get("supersessionVerifications") or 0)

    visible_verifications = verifications
    if has_scope:
        visible_sources = [
            _redact_source_for_scope(s, visibility=visibility, vis_set=vis_set)
            for s in stored_sources
            if _source_is_visible(s, visibility=visibility, vis_set=vis_set)
        ]
        hidden_sources = len(visible_sources) < len(stored_sources)
        # Verification-only corroboration carries no source identity to filter;
        # any stored verification count is hidden-attributable under a scope
        # until per-source verification attribution exists. Fail closed.
        if verifications > 0 or hidden_sources:
            visible_verifications = 0
            if not visible_sources and not outgoing_locked:
                return None
            if precomputed_grounding is not None:
                grounding, target_locked = precomputed_grounding
            else:
                grounding, target_locked = (
                    fetch_node_grounding(proj, old_id, visibility=visibility, vis_set=vis_set)
                    if (proj and old_id)
                    else ({}, False)
                )
            re_eval = evaluate_supersession_band(
                target_grounding=grounding,
                target_locked_in=target_locked,
                challenge_sources=visible_sources,
                challenge_verifications=visible_verifications,
                explicit_lock_in=outgoing_locked,
                force_guarded=(band_str != BAND_SETTLED),
            )
            band_str = re_eval["band"]
            conf = re_eval["confidence"]
            llr = re_eval["llr"]
            ratio = re_eval["ratio"]
            corr_count = len(visible_sources)
        else:
            conf = float(node_props.get("supersessionConfidence") or 0.5)
            llr = float(node_props.get("supersessionLLR") or 0.0)
            ratio = float(node_props.get("supersessionRatio") or 0.0)
            corr_count = len(visible_sources)
    else:
        conf = float(node_props.get("supersessionConfidence") or 0.5)
        llr = float(node_props.get("supersessionLLR") or 0.0)
        ratio = float(node_props.get("supersessionRatio") or 0.0)
        corr_count = len(stored_sources)

    return {
        "transition_id": str(
            node_props.get("supersessionChallengeId") or make_transition_id(old_id, cand_str)
        ),
        "old_id": old_id,
        "new_id": cand_str,
        "band": band_str,
        "band_label": BAND_LABELS.get(band_str, band_str),
        "confidence": conf,
        "llr": llr,
        "ratio": ratio,
        "corroboration_count": corr_count,
        "verifications": visible_verifications,
        "locked_in": outgoing_locked,
        "should_stop_verifying": band_str == BAND_SETTLED,
        "needs_verification": band_str != BAND_SETTLED,
        "updated_at": node_props.get("supersessionUpdatedAt"),
    }


def strip_hidden_supersession_props(
    props: dict[str, Any],
    *,
    visibility: Any = None,
    visible_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Strip internal ``supersession*`` properties from raw property dicts when
    a visibility scope hides the challenging candidate, target, or any
    corroborating source (#16596 / perm-d7)."""
    if not any(k in props for k in SUPERSESSION_STATE_PROPS):
        return props
    vis_set = resolve_visible_ids(
        frozenset(visible_ids) if visible_ids is not None else None
    )
    if vis_set is None:
        vis_set = current_ep_visibility_scope()
    if visibility is None and vis_set is None:
        return props

    cand_id = props.get("supersessionCandidateId")
    if cand_id and not _is_visible_to_caller(str(cand_id), visibility=visibility, vis_set=vis_set):
        return {k: v for k, v in props.items() if k not in SUPERSESSION_STATE_PROPS}

    target_id = props.get("supersessionTargetId")
    if target_id and not _is_visible_to_caller(str(target_id), visibility=visibility, vis_set=vis_set):
        return {k: v for k, v in props.items() if k not in SUPERSESSION_STATE_PROPS}

    if int(props.get("supersessionVerifications") or 0) > 0:
        # Verification-only corroboration is hidden-attributable under a scope
        # (mirrors read_visible_supersession_state's fail-closed rule).
        return {k: v for k, v in props.items() if k not in SUPERSESSION_STATE_PROPS}

    stored_sources = _parse_stored_sources(props.get("supersessionSources"))
    redacted_sources: list[dict[str, Any]] = []
    changed = False
    for src in stored_sources:
        if not _source_is_visible(src, visibility=visibility, vis_set=vis_set):
            return {k: v for k, v in props.items() if k not in SUPERSESSION_STATE_PROPS}
        clean = _redact_source_for_scope(
            src, visibility=visibility, vis_set=vis_set
        )
        if isinstance(clean, Mapping) and dict(clean) != dict(src):
            changed = True
        redacted_sources.append(clean if isinstance(clean, Mapping) else src)
    if changed:
        out = dict(props)
        out["supersessionSources"] = _serialize_sources(redacted_sources)
        return out

    return props
