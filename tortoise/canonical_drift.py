"""Wave 3C.1 (#16682): Canonical Systems of Record, Dual-Layer Drift Engine & Reconciliation.

Implements Owner-ratified Decision D2c Option A for canonical external systems of
record, provider-agnostic and strictly OSS-side (zero managed-provider code, zero
hosted ``security_bindings``):

  - **Canonical binding** via explicit ``canonicalSystem`` / ``externalId`` /
    ``lastSyncedAt`` / ``officialState`` node properties, or via a registered
    canonical system found in the node's ``externalIds`` records. Default
    registered systems are the public OSS connectors ``github`` and ``linear``;
    any provider can be registered with :func:`register_canonical_system`.
  - **Invariant 1 — Official State untouched:** contradicting internal signals
    (fresher Points/Events/notes disagreeing with the synced Official State) are
    NEVER written over the Official State. The Official State keeps its
    canonical authority; drift lives in a derived layer.
  - **Invariant 2 — Dynamic Reality Confidence (symmetric, AD-6i #17545):** a
    derived ``reality_confidence`` in ``[0.0, 1.0]`` (1.0 = internal reality
    agrees with the Official State) computed symmetrically from the credibility
    tiers of BOTH contradicting and confirming signals
    (``tortoise/source_credibility.py``), their recency, and corroboration count
    via noisy-OR aggregation. Contradicting evidence lowers confidence;
    confirming evidence raises it (diluting residual contradiction pressure).
    Zero persisted EP mutation on the official record, and ``officialState`` is
    never overwritten (#16682).
  - **Invariant 3 — Ranked Drift Queue ("Out of sync with {System}"):** drifted
    items are ranked by severity (reality-confidence drop), grounding/altitude
    importance, and recency. Actively snoozed (until ``lastSyncedAt`` advances)
    and dismissed items are excluded from the queue.

Reconciliation actions (snooze/dismiss reversible; writeback audited):
  - ``writeback`` — gated by the auth-free OSS :class:`WriteAuthorityPolicy`
    protocol (``can_writeback`` defaults to ``False``; fails closed with
    ``403 INSUFFICIENT_WRITEBACK_AUTHORITY``). Invokes a registered
    provider-agnostic writeback adapter; the default OSS seam is a dry run that
    records the writeback intent without confirming an external write, so
    ``lastSyncedAt`` only advances (and drift only reconverges) when an adapter
    confirms the re-sync. Writeback pushes to the external system and is not
    locally undoable (another sync/writeback reverses it).
  - ``snooze`` — suppresses drift until ``lastSyncedAt`` advances (next sync) or
    explicit un-snooze.
  - ``dismiss`` — dismisses the drift alert with audit metadata; fully reversible
    via :func:`restore_drift` (8-second Undo toast).

Visibility (#16596 / perm-d7): every signal is filtered through the caller's
visibility scope BEFORE contradiction/confirmation evaluation, so hidden
signals/sources can never surface a drift item, move the caller-visible
``reality_confidence``, or leak through the queue. The deferred reconcile
surface (#17545, AD-6i / AD-5) exposes these engines through
``tortoise_write_tool(name="add_drift_evidence")`` and the public SDK.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from .canonical_normalize import (
    NormalizedMoney,
    as_official_period_key,
    compare_money,
    extract_money_mentions,
    normalize_currency,
    normalize_period_hint,
    parse_money,
    parse_utc,
    period_hints_compatible,
)
from .canonical_schema import (
    decode_json_prop,
    unresolved_authority_properties,
)
from .env_truthy import TRUTHY
from .ep_visibility import (
    INTERNAL_DRIFT_VISIBILITY_PROPS as DRIFT_STATE_PROPS,
)
from .ep_visibility import (
    current_ep_visibility_scope,
    is_id_visible,
    resolve_visible_ids,
)
from .projection_eviction import _graph_query
from .source_credibility import TIER_ORDER, canonical_tier, resolve_tier

# ── Canonical binding & persisted drift reconciliation state ─────────────────
# Canonical binding (preserved on the node, owned by the external system):
CANONICAL_BINDING_PROPS: frozenset[str] = frozenset({
    "canonicalSystem",
    "externalId",
    "lastSyncedAt",
    "officialState",
})

# Reconciliation action state persisted on the node. Episode-scoped by a snapshot
# of ``lastSyncedAt`` so a re-sync (next sync) naturally lapses snooze/dismiss.
# Stripped from raw-property read/export payloads whenever a caller-visibility
# scope is active (see ``tortoise/ep_visibility.py``).
DRIFT_ACTION_PROPS: frozenset[str] = frozenset(DRIFT_STATE_PROPS)

_DRIFT_SNOOZE_PROPS = (
    "driftSnoozedAt",
    "driftSnoozedBy",
    "driftSnoozedUntilSync",
    "driftSnoozedReason",
)
_DRIFT_DISMISS_PROPS = (
    "driftDismissedAt",
    "driftDismissedBy",
    "driftDismissedAtSync",
    "driftDismissReason",
)

# ── Provider-agnostic canonical system registry ──────────────────────────────
# Public OSS connectors registered by default. Zero managed-provider systems here
# (#14934 D2): callers register any additional canonical system they sync from.
_DEFAULT_CANONICAL_SYSTEMS: dict[str, str] = {
    "github": "GitHub",
    "linear": "Linear",
}
_CANONICAL_SYSTEMS: dict[str, str] = dict(_DEFAULT_CANONICAL_SYSTEMS)


def _system_key(name: str) -> str:
    return str(name or "").strip().lower()


def register_canonical_system(name: str, *, display_name: str | None = None) -> str:
    """Register a canonical external system of record (provider-agnostic).

    Returns the display name stored for the system. Idempotent.
    """
    key = _system_key(name)
    if not key:
        raise ValueError("canonical system name must be a non-empty string")
    display = (display_name or str(name)).strip() or key
    _CANONICAL_SYSTEMS[key] = display
    return display


def unregister_canonical_system(name: str) -> None:
    """Remove a registered canonical system (no-op when absent)."""
    _CANONICAL_SYSTEMS.pop(_system_key(name), None)


def reset_canonical_systems() -> None:
    """Restore the default registry (public OSS connectors only)."""
    _CANONICAL_SYSTEMS.clear()
    for key, display in _DEFAULT_CANONICAL_SYSTEMS.items():
        _CANONICAL_SYSTEMS[key] = display


def registered_canonical_systems() -> dict[str, str]:
    """Return a copy of the registered ``{key: display_name}`` map."""
    return dict(_CANONICAL_SYSTEMS)


def canonical_system_display(name: str) -> str:
    """Display name for a canonical system (registered display or given name)."""
    key = _system_key(name)
    return _CANONICAL_SYSTEMS.get(key, str(name).strip() or key)


# ── Provider-agnostic writeback adapters ─────────────────────────────────────
WritebackAdapter = Callable[[dict[str, Any]], dict[str, Any]]
_WRITEBACK_ADAPTERS: dict[str, WritebackAdapter] = {}


def register_writeback_adapter(system_name: str, adapter: WritebackAdapter) -> None:
    """Register a provider-agnostic writeback callback for ``system_name``.

    The adapter receives the writeback request dict and returns a dict with
    ``confirmed: bool`` and optionally ``synced_at`` (ISO timestamp of the
    confirmed re-sync) and ``official_state`` (snapshot returned by the external
    system after the write). Raising surfaces an error to the caller.
    """
    if not callable(adapter):
        raise TypeError("writeback adapter must be callable")
    _WRITEBACK_ADAPTERS[_system_key(system_name)] = adapter


def unregister_writeback_adapter(system_name: str) -> None:
    """Remove a registered writeback adapter (no-op when absent)."""
    _WRITEBACK_ADAPTERS.pop(_system_key(system_name), None)


def reset_writeback_adapters() -> None:
    """Clear every registered writeback adapter (restores the OSS dry-run seam)."""
    _WRITEBACK_ADAPTERS.clear()


def _default_dry_run_writeback(request: dict[str, Any]) -> dict[str, Any]:
    """OSS default writeback seam: records intent, never fabricates a sync.

    No external system is contacted, so the seam reports ``confirmed: False``.
    Drift only reconverges once a real provider-agnostic adapter confirms and
    returns the re-sync timestamp."""
    return {
        "confirmed": False,
        "mode": "dry_run",
        "dry_run": True,
        "synced_at": None,
    }


# ── Time helpers ─────────────────────────────────────────────────────────────
def _now_dt() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _now_dt().isoformat()


def _parse_ts(value: Any) -> datetime | None:
    """Parse a timestamp into aware UTC (offset spellings normalize to one instant)."""
    return parse_utc(value)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)).isoformat()


# ── Visibility helpers (#16596 / perm-d7) ────────────────────────────────────
def _is_visible_to_caller(
    node_id: str | None,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> bool:
    if not node_id:
        return False
    if visibility is not None:
        try:
            allowed_ids = getattr(visibility, "allowed_ids", None)
            if allowed_ids is not None and node_id not in allowed_ids:
                return False
            allows = getattr(visibility, "allows_node", None)
            if callable(allows):
                if not bool(allows(node_id)):
                    return False
            elif allowed_ids is None:
                # Fail closed when the policy carries no usable metadata.
                return False
        except Exception:
            return False
    return not (vis_set is not None and not is_id_visible(node_id, vis_set))


def _resolve_visibility_scope(
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> tuple[Any, frozenset[str] | None]:
    try:
        vis_set = resolve_visible_ids(
            frozenset(visible_ids) if visible_ids is not None else None
        )
        if vis_set is None:
            vis_set = current_ep_visibility_scope()
    except Exception:
        vis_set = frozenset()
    return visibility, vis_set


# ── Official state / signal helpers ──────────────────────────────────────────
def _parse_official_state(raw: Any) -> Any:
    """Decode the Official State snapshot (JSON object/list or plain string)."""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except ValueError:
                return raw
        return raw
    return raw


def encode_official_state(value: Any) -> str:
    """Encode an Official State snapshot into the stored graph scalar."""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _decode_external_ids(props: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = props.get("externalIds")
    if raw is None:
        return []
    try:
        from .projection.entities import normalize_external_ids

        return list(normalize_external_ids(raw) or [])
    except Exception:
        return []


def canonical_binding_from_props(props: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Extract canonical binding metadata from a node's properties, or ``None``.

    Explicit binding wins: ``canonicalSystem`` + ``externalId`` (+ optional
    ``lastSyncedAt`` / ``officialState``). When those are absent, the node's
    ``externalIds`` records are consulted for a provider that is a registered
    canonical system (public OSS ``github`` / ``linear`` by default, or any
    registered system).
    """
    if not isinstance(props, Mapping):
        return None
    system_raw = props.get("canonicalSystem") or props.get("canonical_system")
    external_raw = props.get("externalId") or props.get("external_id")
    last_synced = props.get("lastSyncedAt") or props.get("last_synced_at")
    official_raw = (
        props.get("officialState")
        if props.get("officialState") is not None
        else props.get("official_state")
    )

    if isinstance(system_raw, str) and system_raw.strip() and isinstance(external_raw, str) and external_raw.strip():
        key = _system_key(system_raw)
        return {
            "system_key": key,
            "system_name": canonical_system_display(system_raw),
            "external_id": external_raw.strip(),
            "last_synced_at": str(last_synced) if isinstance(last_synced, str) and last_synced.strip() else None,
            "official_state": _parse_official_state(official_raw),
        }

    for rec in _decode_external_ids(props):
        provider = rec.get("provider")
        ext = rec.get("id")
        if not isinstance(provider, str) or not isinstance(ext, str):
            continue
        key = _system_key(provider)
        if key in _CANONICAL_SYSTEMS:
            return {
                "system_key": key,
                "system_name": canonical_system_display(provider),
                "external_id": ext.strip(),
                "last_synced_at": str(last_synced) if isinstance(last_synced, str) and last_synced.strip() else None,
                "official_state": _parse_official_state(official_raw),
            }
    return None


def _scoped_binding_props(
    props: Mapping[str, Any] | None,
    visibility: Any,
    vis_set: frozenset[str] | None,
) -> Mapping[str, Any] | None:
    """Filter ``externalIds`` by visible provenance before deriving a binding.

    A merged private external id must not become the canonical binding shown to
    a restricted caller (#17495). Missing provenance or a visibility error fails
    closed by withholding every external id.
    """
    if not isinstance(props, Mapping):
        return props
    if visibility is None and vis_set is None:
        return props
    try:
        from .entity_visibility import (
            CANONICAL_SOURCE_PROP,
            canonical_source_map,
            external_id_source_map,
            filter_scoped_entity_payload,
        )

        out = dict(props)
        source_ids: set[str] = set()
        for sources in external_id_source_map(out.get("externalIdSources")).values():
            for src in sources or ():
                if isinstance(src, str) and src:
                    source_ids.add(src)
        for sources in canonical_source_map(out.get(CANONICAL_SOURCE_PROP)).values():
            for src in sources or ():
                if isinstance(src, str) and src:
                    source_ids.add(src)
        visible = frozenset(
            sid for sid in source_ids
            if _is_visible_to_caller(sid, visibility=visibility, vis_set=vis_set)
        )
        return filter_scoped_entity_payload(
            out, visible_ids=visible, entity=True,
        )
    except Exception:
        out = dict(props)
        out.pop("externalIds", None)
        for key in (
            "canonicalSystem", "canonical_system", "externalId", "external_id",
            "lastSyncedAt", "last_synced_at", "officialState", "official_state",
            "propertyAuthority", "canonicalFieldSchema", "driftHealthCards",
        ):
            out.pop(key, None)
        return out


#: String spellings of a truthy node property (``contradictsOfficialState`` and
#: peers) — property VALUES, not env reads: the contract's vocabulary plus the
#: ``y``/``t`` shorthands callers emit, minus ``on`` (never accepted here), so
#: the drift verdicts stay exactly as they were before #16023.
_TRUTHY = (TRUTHY - {"on"}) | {"y", "t"}
_CONTRADICTS_FLAGS = (
    "contradictsOfficialState",
    "contradictsOfficial",
    "contradictsCanonical",
    "contradicts_official_state",
    "contradicts_official",
)
_CONFIRMS_FLAGS = (
    "confirmsOfficialState",
    "confirmsOfficial",
    "confirmsCanonical",
    "confirms_official_state",
    "confirms_official",
)
_DRIFT_EVIDENCE_STANCE_KEYS = (
    "driftEvidenceStance",
    "drift_evidence_stance",
)
_STATUS_OBSERVATION_KEYS = (
    "signalStatus",
    "reportedStatus",
    "observedStatus",
    "contradictsStatus",
    "contradicts_status",
)


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return False


# ── Cost-bounded semantic triage seam (AD-2) ─────────────────────────────────
# Provider-agnostic, injectable semantic classifier (no model call by default;
# OSS core stays deterministic). Triage is bounded per entity evaluation and
# cached per (signal, official-state) pair so no unbounded LLM call is made per
# signal pair. Deterministic structured/prose checks always run first.
_SEMANTIC_TRIAGE: dict[str, Any] = {"fn": None, "max_calls": 2, "cache": {}}
_SEMANTIC_TRIAGE_DEFAULT_MAX = 2
_SEMANTIC_TRIAGE_CACHE_MAX = 256


def register_semantic_triage(fn: Any, *, max_calls: int = _SEMANTIC_TRIAGE_DEFAULT_MAX) -> None:
    """Register the bounded semantic prose-vs-official-state triage seam.

    ``fn(payload)`` receives ``{signal_text, official_state, binding, entity_id}``
    and returns a mapping with ``verdict`` (``contradicts`` | ``confirms`` |
    ``neutral``), optional ``reason`` and ``evidence``. Raising is contained.
    """
    if fn is not None and not callable(fn):
        raise TypeError("semantic triage seam must be callable")
    _SEMANTIC_TRIAGE["fn"] = fn
    _SEMANTIC_TRIAGE["max_calls"] = max(0, int(max_calls))
    _SEMANTIC_TRIAGE["cache"] = {}


def unregister_semantic_triage() -> None:
    _SEMANTIC_TRIAGE["fn"] = None
    _SEMANTIC_TRIAGE["max_calls"] = _SEMANTIC_TRIAGE_DEFAULT_MAX
    _SEMANTIC_TRIAGE["cache"] = {}


def reset_semantic_triage() -> None:
    unregister_semantic_triage()


def _new_triage_budget() -> dict[str, Any]:
    return {
        "limit": int(_SEMANTIC_TRIAGE.get("max_calls") or 0),
        "used": 0,
        "cache": {},
    }


_PROSE_TEXT_KEYS = (
    "name", "content", "title", "statement", "description", "text",
    "body", "summary", "notes", "quote", "message",
)


_STAGE_ALIASES: dict[str, str] = {
    "closed won": "won",
    "closed_won": "won",
    "closed-won": "won",
    "won": "won",
    "closed lost": "lost",
    "closed_lost": "lost",
    "closed-lost": "lost",
    "lost": "lost",
    "churn": "churned",
    "churned": "churned",
    "paused": "paused",
    "on hold": "paused",
    "signed": "won",
    "contract signed": "won",
    "signed contract": "won",
}

_NEGATIVE_OFFICIAL_STAGES = {
    "closed", "lost", "churned", "paused", "cancelled", "canceled",
    "terminated", "inactive", "dead",
}


_OFFICIAL_MONEY_KEYS = (
    "amount", "arr", "mrr", "annualRecurringRevenue", "annual_recurring_revenue",
    "monthlyRecurringRevenue", "monthly_recurring_revenue", "dealValue",
    "deal_value", "contractValue", "contract_value", "acv", "tcv", "value",
    "revenue",
)

_OFFICIAL_DATE_KEYS = (
    "renewalDate", "renewal_date", "contractEnd", "contract_end",
    "expiresAt", "expires_at", "closeDate", "close_date", "endDate",
    "end_date", "renewal",
)

_CHURN_EVENT_RE = re.compile(
    r"\b(?:"
    r"(?:customer|client|account|deal|they)\s+"
    r"(?:(?:has|have|is|was|already)\s+)?churn(?:ed|ing)"
    r"|no longer a customer"
    r"|(?:customer|client|account|deal|they)\s+"
    r"(?:won'?t|will not|is not|isn't|has not|hasn't|not)\s+"
    r"(?:be\s+)?renew(?:ing)?"
    r"|deal\s+(?:fell through|died|is dead|lost)"
    r"|walked away from the deal"
    r")\b",
    re.IGNORECASE,
)
_PAUSE_OBJECT_PHRASES = (
    r"deal|contract|renewal|account|subscription|agreement|opportunity|"
    r"proposal|order|purchase"
)
_PAUSE_VERBS = (
    r"paused?|pausing|cancell?ed|cancel(?:l)?ing|terminated|terminating|"
    r"shelved|deferred|postponed"
)
_AFTER_PAUSE_OBJECT = (
    r"(?![\w-])(?=\s*(?:$|[.,;:!?]|\b(?:until|to|for|by|on|in|after|"
    r"because|due|since|as|and|but|now|again)\b))"
)
_PAUSE_RE = re.compile(
    rf"(?:"
    rf"\b(?:{_PAUSE_VERBS})\s+(?:the\s+|our\s+|their\s+|this\s+|a\s+|its\s+)?"
    rf"(?:{_PAUSE_OBJECT_PHRASES}){_AFTER_PAUSE_OBJECT}"
    rf"|\b(?:{_PAUSE_OBJECT_PHRASES})\s+"
    rf"(?:is|was|are|were|now|got|has been|have been|been)\s+"
    rf"(?:{_PAUSE_VERBS})\b"
    rf"|\b(?:{_PAUSE_OBJECT_PHRASES})\s+(?:is\s+|was\s+)?(?:now\s+)?on hold\b"
    rf"|\bput\s+(?:the\s+|it\s+|this\s+|our\s+|their\s+)?"
    rf"(?:{_PAUSE_OBJECT_PHRASES})\s+on hold\b"
    rf")",
    re.IGNORECASE,
)
#: Official-state stage values that identify a customer/deal relationship.
#: Churn/pause/timeline prose is only a contradiction against such a binding —
#: generic statuses (e.g. a GitHub issue's ``open``) do not make ordinary
#: engineering prose a churn event.
_DEAL_LIKE_STAGES = {
    "discovery", "qualified", "proposal", "negotiation", "contract",
    "signed", "onboarding", "customer", "trial", "demo", "committed",
    "won", "lost", "active",
} | _NEGATIVE_OFFICIAL_STAGES
_LOST_STAGE_RE = re.compile(
    r"\b(closed[\s_-]*lost|lost the deal|deal lost|deal is lost)\b",
    re.IGNORECASE,
)
_WON_STAGE_RE = re.compile(
    r"\b(closed[\s_-]*won|won the deal|signed the contract|contract signed)\b",
    re.IGNORECASE,
)
_STATUS_CLAIM_SUBJECT_RE = (
    r"(?:the|this|that|an?|our|its)\s+"
    r"(?:issue|ticket|bug|task|item|work item|deal|contract|account|status|case)"
)
_STATUS_TRAILER_RE = (
    r"(?=\s*(?:$|[.,;:!?]|\b(?:upstream|as\s+duplicate|by|after|before|"
    r"today|now|already|and|but|so|yesterday|tomorrow|earlier|recently|"
    r"last|next|this|week|month|year|day|on|in|at|because|since|due|"
    r"when|if|again|once|permanently|automatically)\b))"
)
_CLOSED_PROSE_RE = re.compile(
    rf"(?:"
    rf"\b{_STATUS_CLAIM_SUBJECT_RE}\b[^.\n]{{0,30}}"
    rf"\b(?:was|is|now|got|been|has been|marked|reported|confirmed)\s+"
    rf"(?:as\s+)?closed(?![\w-]){_STATUS_TRAILER_RE}"
    rf"|\bclosed upstream\b"
    rf"|\bmarked (?:as )?closed(?![\w-])"
    rf")",
    re.IGNORECASE,
)
_REOPENED_PROSE_RE = re.compile(
    rf"(?:"
    rf"\b{_STATUS_CLAIM_SUBJECT_RE}\b[^.\n]{{0,30}}"
    rf"\b(?:was|is|now|got|been|has been|marked|reported|confirmed)\s+"
    rf"(?:as\s+)?reopened(?![\w-])"
    rf"|\b(?:was|is|now|got|been|has been)\s+reopened(?![\w-])"
    rf")",
    re.IGNORECASE,
)
_STAGE_CUE_RE = re.compile(
    r"\b(?:(?:deal\s+)?stage\s+(?:is\s+now|is|now|was|moved\s+to|"
    r"changed\s+to|set\s+to|advanced\s+to|pushed\s+to)|"
    r"(?:deal|opportunity|contract|account|pipeline)\s+"
    r"(?:moved\s+to|changed\s+to|set\s+to|advanced\s+to|pushed\s+to|"
    r"now\s+in|now\s+at))"
    r"\b[\s:\-]*",
    re.IGNORECASE,
)
_STAGE_REMAINDER_RE = re.compile(r"([A-Za-z][A-Za-z _-]{0,60})")
_KNOWN_STAGE_PHRASES = (
    "closed won", "closed lost", "contract sent", "on hold",
    "in negotiation", "legal review", "contract review", "verbal commit",
)


def _match_stage_mention(remainder: str, stage_values: list[str]) -> str | None:
    """Match a bounded known/official stage phrase at the start of remainder."""
    raw = remainder.strip().lower()
    raw = re.sub(r"^(?:the|a|an)\s+", "", raw)
    norm = " ".join(raw.replace("_", " ").replace("-", " ").split())
    pairs: set[tuple[str, str]] = set()
    for phrase in _KNOWN_STAGE_PHRASES:
        pairs.add((phrase, _norm_stage(phrase)))
    for word in _KNOWN_STAGE_WORDS:
        pairs.add((word, _norm_stage(word)))
    for official in stage_values:
        pairs.add((official, official))
        if official == "won":
            pairs.add(("closed won", "won"))
        if official == "lost":
            pairs.add(("closed lost", "lost"))
    for phrase_norm, stage_value in sorted(
        pairs, key=lambda pair: len(pair[0]), reverse=True
    ):
        if phrase_norm and (
            norm == phrase_norm
            or re.match(rf"{re.escape(phrase_norm)}(?:\s|$)", norm)
        ):
            return stage_value
    return None

_RENEWAL_CUE_RE = re.compile(
    r"\b(?:renewal(?:\s+date)?|renews?|contract\s+(?:end|expires?|expiration)|"
    r"expires?|expected\s+close(?:\s+date)?|close\s+date|"
    r"closes\s+(?:on|in|by)|closing\s+(?:on|in|by|date)|close\s+(?:on|by|in))\b",
    re.IGNORECASE,
)
#: Words that may sit between a date cue and its date without turning the
#: sentence into an unrelated mention (no content nouns like "call"/"pricing").
_DATE_CLAIM_GAP_RE = re.compile(
    r"^[\s:=\-–—,]*"
    r"(?:(?:the|a|an|our|their|its|this|that|it|they|we|i|you|date|day|is|was|are|were|be|"
    r"been|being|has|have|had|will|would|now|currently|still|already|"
    r"due|expected|set|scheduled|planned|tentative|moved|changed|pushed|"
    r"slides?|slips?|shifted|postponed|deferred|rescheduled|renewed|"
    r"expires?|ends?|closes?|closing|falls?|coming|lands?|happens?|"
    r"occurs?|to|on|by|in|at|from|into|until|for|of|around|then|"
    r"and|again)\b[\s,]*)*$",
    re.IGNORECASE,
)
_DATE_LIKE_STAGE_RE = re.compile(
    r"^(?:q[1-4](?:\s+20\d{2})?|fy\s*20\d{2}|20\d{2}|\d{4}-\d{2}(?:-\d{2})?|"
    r"(?:jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|"
    r"aug|august|sep|sept|september|oct|october|nov|november|dec|december)"
    r"(?:\s+20\d{2})?)$",
    re.IGNORECASE,
)
_KNOWN_STAGE_WORDS = (
    "discovery", "qualified", "proposal", "negotiation", "contract",
    "closed", "won", "lost", "signed", "onboarding", "customer",
    "churned", "paused", "active", "open", "review", "demo", "trial",
    "committed", "pending", "assigned", "resolved", "verified", "doing",
)


def _norm_stage(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip().lower().replace("-", " ").replace("_", " ")
    raw = " ".join(raw.split())
    return _STAGE_ALIASES.get(raw, raw)


_STAGE_QUALIFIER_PREFIXES = (
    "in ", "under ", "at ", "on ", "pending ", "awaiting ",
    "waiting on ", "waiting for ", "for ",
)


def _stage_equivalent(mentioned: str, official: str) -> bool:
    """Whether two normalized stage phrases denote the same stage.

    Handles leading qualifiers ("In Negotiation" vs "Negotiation", "Under
    Review" vs "Review") and signed-as-won synonyms without false alerts.
    """
    if not mentioned or not official:
        return False

    def _strip_qualifiers(value: str) -> str:
        out = value.strip()
        changed = True
        while changed:
            changed = False
            for prefix in _STAGE_QUALIFIER_PREFIXES:
                if out.startswith(prefix):
                    out = out[len(prefix):].strip()
                    changed = True
        return out

    m, o = _strip_qualifiers(mentioned), _strip_qualifiers(official)
    if m == o or m.startswith(o) or o.startswith(m):
        return True
    if re.search(rf"\b{re.escape(m)}\b", o) or re.search(rf"\b{re.escape(o)}\b", m):
        return True
    return (
        (m == "won" and ("signed" in o.split() or o.startswith("signed")))
        or (o == "won" and ("signed" in m.split() or m.startswith("signed")))
    )


def _official_stage_values(official_state: Any) -> list[str]:
    vals: list[str] = []
    if isinstance(official_state, Mapping):
        for key in (
            "stage", "dealStage", "deal_stage", "pipelineStage",
            "pipeline_stage", "status", "state",
        ):
            val = official_state.get(key)
            if isinstance(val, str) and val.strip():
                norm = _norm_stage(val)
                if norm and norm not in vals:
                    vals.append(norm)
    elif isinstance(official_state, str) and official_state.strip():
        norm = _norm_stage(official_state)
        if norm:
            vals.append(norm)
    return vals


_GENERIC_OFFICIAL_STATUSES = frozenset({
    "open", "closed", "active", "inactive", "pending", "in progress",
    "resolved", "done", "complete", "completed",
})


def _official_stage_values_for_cue(official_state: Any) -> list[str]:
    """Stage values for prose stage-cue comparison (never a generic status)."""
    vals: list[str] = []
    if isinstance(official_state, Mapping):
        for key in (
            "stage", "dealStage", "deal_stage", "pipelineStage",
            "pipeline_stage",
        ):
            val = official_state.get(key)
            if isinstance(val, str) and val.strip():
                norm = _norm_stage(val)
                if norm and norm not in vals:
                    vals.append(norm)
        if not vals:
            for key in ("status", "state"):
                val = official_state.get(key)
                if isinstance(val, str) and val.strip():
                    norm = _norm_stage(val)
                    if (
                        norm
                        and norm not in _GENERIC_OFFICIAL_STATUSES
                        and norm not in vals
                    ):
                        vals.append(norm)
    elif isinstance(official_state, str) and official_state.strip():
        norm = _norm_stage(official_state)
        if norm and norm not in _GENERIC_OFFICIAL_STATUSES:
            vals.append(norm)
    return vals


def _official_primary_status(official_state: Any) -> str | None:
    if isinstance(official_state, Mapping):
        raw_status = official_state.get("status") or official_state.get("state")
        if isinstance(raw_status, str) and raw_status.strip():
            return raw_status.strip().lower()
    elif isinstance(official_state, str) and official_state.strip():
        return official_state.strip().lower()
    return None


def _negated_status_word(text: str, match: Any, word: str) -> bool:
    """True when the matched status word is negated in its own clause."""
    idx = match.group(0).lower().rfind(word.lower())
    if idx < 0:
        return False
    verb_pos = match.start() + idx
    prefix = text[max(0, verb_pos - 80):verb_pos]
    prefix = _PARENTHETICAL_RE.sub(" ", prefix)
    prefix = _NOT_YET_RE.sub("not yet", prefix)
    clause = _CLAUSE_BREAK_RE.split(prefix)[-1]
    return bool(
        _NEGATION_RE.search(clause) or _NO_EVIDENCE_RE.search(clause)
    )


def _is_renewal_date_postponement(text: str, match: Any) -> bool:
    """postponed/deferred in a renewal-date clause is a date shift, not churn.

    Uses the shared clause-break separators (comma, semicolon, period, and
    conjunctions) so a comma/`and` clause carrying a real deal postponement is
    not masked by a separate renewal-date clause in the same sentence.
    """
    if not re.search(r"\b(?:deferred|postponed)\b", match.group(0), re.IGNORECASE):
        return False
    before = list(_CLAUSE_BREAK_RE.finditer(text, 0, match.start()))
    start = before[-1].end() if before else 0
    after = _CLAUSE_BREAK_RE.search(text, match.end())
    end = after.start() if after else len(text)
    clause = text[start:end]
    cue_in_clause = _RENEWAL_CUE_RE.search(clause) is not None
    for cue in _RENEWAL_CUE_RE.finditer(clause):
        window = clause[cue.end(): cue.end() + 70]
        if normalize_period_hint(window) or re.search(r"\b[Qq][1-4]\b", window):
            return True
    if not cue_in_clause:
        return False
    # A renewal postponement's new date often continues after and/comma:
    # "Renewal was postponed and moved to Q1 2027" / "..., and the new date is
    # Q1 2027". Only a date-continuation phrase counts; an unrelated clause
    # ("the deal was postponed to Q4 2026") has no renewal cue in its clause.
    tail = text[after.end(): after.end() + 80] if after else ""
    if not re.match(
        r"\s*(?:and\s+|then\s+|so\s+)?(?:moved\s+to|is\s+now|now\b|"
        r"the\s+new\s+date\s+is|new\s+date\s+is|the\s+date\s+is|date\s+is|"
        r"to\b)",
        tail,
        re.IGNORECASE,
    ):
        return False
    return bool(
        normalize_period_hint(tail) or re.search(r"\b[Qq][1-4]\b", tail)
    )


_NEGATION_RE = re.compile(
    r"\b(?:not|never|nor|no\s+longer|isn't|isnt|aren't|arent|wasn't|wasnt|"
    r"weren't|werent|hasn't|hasnt|haven't|havent|hadn't|hadnt|won't|wont|"
    r"cannot|can't|cant)\b|n't\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK_RE = re.compile(
    r"[.,;\n]|\b(?:but|however|and|then|so)\b|(?<!not\s)\byet\b",
    re.IGNORECASE,
)
_PARENTHETICAL_RE = re.compile(
    r",\s*(?:to\s+date|in\s+fact|so\s+far|actually|really|at\s+all|"
    r"however|though|still|as\s+of\s+now|by\s+then)\s*,",
    re.IGNORECASE,
)
# "hasn't yet"/"wasn't yet" must read as "not yet" so the yet clause
# boundary's (?<!not\s) lookbehind does not split the negation from the verb.
_NOT_YET_RE = re.compile(
    r"\b(?:\w+n't|not|never)\s+yet\b", re.IGNORECASE,
)
_NO_EVIDENCE_RE = re.compile(
    r"\bno\s+(?:indications?|signs?|evidence|reasons?|signals?|hints?|"
    r"suggestions?|proofs?|mentions?|words?)\b",
    re.IGNORECASE,
)
_MONTH_DAY_DATE_RE = (
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2}"
)
_DATE_CANDIDATE_RE = re.compile(
    r"\b20\d{2}-\d{2}-\d{2}(?!\d)"
    r"|\b20\d{2}-\d{2}(?!\d)"
    r"|\b20\d{2}\s*[-/ ]?\s*[Qq][1-4]\b"
    r"|\b[Qq][1-4]\s*(?:of\s+)?(?:FY\s*)?20\d{2}\b"
    rf"|\b{_MONTH_DAY_DATE_RE}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r"\s+20\d{2}\b",
    re.IGNORECASE,
)
_DATE_START_RE = re.compile(
    r"(?:20\d{2}-\d{2}(?:-\d{2})?|20\d{2}\s*[-/ ]?\s*[Qq][1-4]|"
    r"[Qq][1-4]\s*(?:of\s+)?(?:FY\s*)?20\d{2}|"
    rf"{_MONTH_DAY_DATE_RE}|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+20\d{2})",
    re.IGNORECASE,
)
_DATE_CLAIM_CONT_RE = re.compile(
    r"(?:(?:it|they|that|this|the\s+date)\s+)?"
    r"(?:is|was|are|were|be|will\s+be|now\s+is)\b",
    re.IGNORECASE,
)
_DATE_NEGATION_GAP_RE = re.compile(
    r"^\s*(?:(?:moved?|moves|due|set|scheduled|pushed|shifted|changed|"
    r"until|before|to|on|in|for|at|by|is|be|been|was|were|now|yet|still)\s*){0,5}$",
    re.IGNORECASE,
)


def _match_is_negated(text: str, start: int, *, window: int = 80) -> bool:
    """True when a negation precedes a match inside the same clause."""
    prefix = text[max(0, start - window): start]
    prefix = _PARENTHETICAL_RE.sub(" ", prefix)
    prefix = _NOT_YET_RE.sub("not yet", prefix)
    prefix = _CLAUSE_BREAK_RE.split(prefix)[-1]
    return bool(_NEGATION_RE.search(prefix) or _NO_EVIDENCE_RE.search(prefix))


def _first_unnegated_match(
    pattern: re.Pattern[str], text: str,
) -> re.Match[str] | None:
    for match in pattern.finditer(text):
        if not _match_is_negated(text, match.start()):
            return match
    return None


def _starts_date_claim(rest: str) -> bool:
    """Whether text after a boundary opens a date claim (not a new subject)."""
    rest = rest.lstrip()
    if not rest:
        return False
    if _DATE_START_RE.match(rest):
        return True
    m = _DATE_CLAIM_CONT_RE.match(rest)
    if not m:
        return False
    tail = rest[m.end():].lstrip()
    if _DATE_START_RE.match(tail):
        return True
    # Allow a short predicate (e.g. "is due 2027-01-15").
    return bool(
        re.match(r"(?:due|set|scheduled|moved|shifted)\b[^,.;\n]{0,16}", tail)
        and _DATE_START_RE.search(tail[:26])
    )


def _clip_date_window(window: str) -> str:
    """Clip a date-cue window at a clause boundary (not a date correction)."""
    cuts: list[int] = []
    cut = re.search(r"(?:[;\n]|\.\s)", window)
    if cut is not None:
        cuts.append(cut.start())
    for comma in re.finditer(r",", window):
        before = window[: comma.start()]
        after = window[comma.end():]
        # A "Month Day, Year" date comma is not a clause boundary.
        if re.search(
            r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
            r"\.?\s+\d{1,2}(?:st|nd|rd|th)?$",
            before, re.IGNORECASE,
        ) and re.match(r"\s*20\d{2}\b", after):
            continue
        rest = after
        if not _starts_date_claim(rest):
            cuts.append(comma.start())
    for conj in re.finditer(r"\b(?:but|however|and)\b", window, re.I):
        if not _starts_date_claim(window[conj.end():]):
            cuts.append(conj.start())
    return window[: min(cuts)] if cuts else window


def _date_claim_hints(window: str) -> list[str]:
    """Return normalized date hints in a clipped window, skipping negated ones."""
    out: list[str] = []
    for match in _DATE_CANDIDATE_RE.finditer(window):
        lead = window[: match.start()]
        # Only the text since the last clause boundary may sit between the cue
        # and this date (e.g. "not X but Y" claims Y, not the gap from the cue).
        gap = re.split(
            r"(?:[.;,]\s*|\b(?:but|and|then|so|yet|however)\b)",
            lead,
            flags=re.IGNORECASE,
        )[-1]
        if not _DATE_CLAIM_GAP_RE.fullmatch(gap):
            # The cue is followed by content words (e.g. "renewal call
            # scheduled for") — it is not a date claim.
            continue
        prefix = window[max(0, match.start() - 40): match.start()]
        prefix = re.split(r"[.;\n]", prefix)[-1]
        neg = None
        for neg_match in _NEGATION_RE.finditer(prefix):
            neg = neg_match
        if neg is not None:
            gap = prefix[neg.end():]
            if _DATE_NEGATION_GAP_RE.fullmatch(gap):
                continue
        hint = normalize_period_hint(match.group(0))
        if hint and hint not in out:
            out.append(hint)
    return out


def _prose_text(sig_props: Mapping[str, Any]) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for key in _PROSE_TEXT_KEYS:
        val = sig_props.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in seen:
            seen.add(val.strip())
            parts.append(val.strip())
    return " ".join(parts)


def _official_money_targets(official_state: Any) -> list[tuple[str, NormalizedMoney]]:
    if not isinstance(official_state, Mapping):
        return []
    currency_default = normalize_currency(official_state.get("currency"))
    targets: list[tuple[str, NormalizedMoney]] = []
    for key in _OFFICIAL_MONEY_KEYS:
        if key not in official_state:
            continue
        val = official_state.get(key)
        if val is None or isinstance(val, bool):
            continue
        period = as_official_period_key(key)
        if isinstance(val, str):
            parsed = parse_money(
                val, default_currency=currency_default, default_period=period
            )
            if parsed is None or not parsed.amount.is_finite():
                continue
            targets.append((key, parsed))
            continue
        if isinstance(val, (int, float)):
            try:
                amount = Decimal(str(val))
            except InvalidOperation:
                continue
            if not amount.is_finite():
                continue
            cur = currency_default or "USD"
            targets.append((
                key,
                NormalizedMoney(
                    amount=amount,
                    currency=cur,
                    period=period,
                    verbatim=str(val),
                ),
            ))
    return targets


def _cue_is_proximity_phrase(text: str, match: re.Match[str]) -> bool:
    """True for proximity idioms like "close to closing in Q1" (not a claim)."""
    prefix = text[max(0, match.start() - 24): match.start()]
    return bool(
        re.search(
            r"\bclose\s+to\s+(?:(?:a|an|the|being|our|their)\s+)?$",
            prefix,
            re.IGNORECASE,
        )
    )


def _official_date_targets(official_state: Any) -> list[tuple[str, str]]:
    if not isinstance(official_state, Mapping):
        return []
    out: list[tuple[str, str]] = []
    for key in _OFFICIAL_DATE_KEYS:
        if key not in official_state:
            continue
        val = official_state.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        hint = normalize_period_hint(val)
        if hint:
            out.append((key, hint))
    return out


def _is_deal_like_official_state(official_state: Any) -> bool:
    """True when the official state describes a customer/deal lifecycle."""
    if _official_money_targets(official_state):
        return True
    if _official_date_targets(official_state):
        return True
    return any(
        stage in _DEAL_LIKE_STAGES
        for stage in _official_stage_values(official_state)
    )


def _semantic_triage_result(
    payload: Mapping[str, Any],
    budget: dict[str, Any] | None,
) -> dict[str, Any] | None:
    fn = _SEMANTIC_TRIAGE.get("fn")
    if fn is None:
        return None
    if budget is None:
        budget = _new_triage_budget()
    cache = budget.setdefault("cache", {})
    cache_key = json.dumps(
        [payload.get("signal_text"), payload.get("official_state"),
         payload.get("binding"), payload.get("entity_id")],
        sort_keys=True, separators=(",", ":"), default=str,
    )
    if cache_key in cache:
        return cache[cache_key]
    global_cache = _SEMANTIC_TRIAGE.setdefault("cache", {})
    if cache_key in global_cache:
        return global_cache[cache_key]
    if int(budget.get("used", 0)) >= int(budget.get("limit", 0)):
        return None
    budget["used"] = int(budget.get("used", 0)) + 1
    try:
        raw = fn(dict(payload))
    except Exception as exc:  # bounded seam never breaks drift evaluation
        result = {"verdict": "neutral", "reason": f"semantic_triage_error:{type(exc).__name__}"}
    else:
        if not isinstance(raw, Mapping):
            result = {"verdict": "neutral", "reason": "semantic_triage_invalid"}
        else:
            verdict = str(raw.get("verdict") or "neutral").strip().lower()
            if verdict not in ("contradicts", "confirms", "neutral"):
                verdict = "neutral"
            result = {
                "verdict": verdict,
                "reason": str(raw.get("reason") or "semantic_triage"),
                "evidence": (
                    dict(raw.get("evidence")) if isinstance(raw.get("evidence"), Mapping)
                    else {}
                ),
            }
    cache[cache_key] = result
    if len(global_cache) >= _SEMANTIC_TRIAGE_CACHE_MAX:
        global_cache.pop(next(iter(global_cache)), None)
    global_cache[cache_key] = result
    return result


def classify_signal_against_official(
    sig_props: Mapping[str, Any],
    official_state: Any,
    binding: Mapping[str, Any],
    entity_id: str,
    *,
    triage_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify one signal as ``contradicts`` | ``confirms`` | ``neutral``.

    Structured checks run first (explicit flags, binding reference, status
    observation), then deterministic prose-vs-official-state checks with
    money/period/currency/date/timezone normalization. A registered semantic
    triage seam is consulted only when deterministic checks are neutral, and at
    most ``triage_budget['limit']`` times per entity evaluation (AD-2).
    """
    reasons: list[str] = []
    evidence: dict[str, Any] = {}
    normalization: dict[str, Any] = {}
    verdicts: list[str] = []

    def _record(kind: str, reason: str, ev: Mapping[str, Any] | None = None) -> None:
        verdicts.append(kind)
        if reason not in reasons:
            reasons.append(reason)
        if ev:
            evidence.update(ev)

    declared_stance: str | None = None
    for key in _DRIFT_EVIDENCE_STANCE_KEYS:
        raw_stance = sig_props.get(key)
        if isinstance(raw_stance, str) and raw_stance.strip().lower() in (
            "confirms", "contradicts",
        ):
            declared_stance = raw_stance.strip().lower()
            break
    if declared_stance == "contradicts":
        _record("contradicts", "declared_stance", {"stance": declared_stance})
    elif declared_stance == "confirms":
        _record("confirms", "declared_stance", {"stance": declared_stance})
    for flag in _CONTRADICTS_FLAGS:
        if _is_truthy(sig_props.get(flag)):
            _record("contradicts", "structured_flag", {"flag": flag})
    for flag in _CONFIRMS_FLAGS:
        if _is_truthy(sig_props.get(flag)):
            _record("confirms", "structured_flag", {"flag": flag})
    ref = sig_props.get("contradicts")
    if isinstance(ref, str) and ref.strip():
        ref_clean = ref.strip()
        # A bare system name is deliberately NOT a target: naming only the
        # system would contradict every entity bound to it.
        binding_targets = {
            str(binding.get("external_id") or ""),
            str(entity_id or ""),
            f"{binding.get('system_name')}:{binding.get('external_id')}",
            f"{binding.get('system_key')}:{binding.get('external_id')}",
        }
        binding_targets.discard("")
        if ref_clean in binding_targets:
            _record("contradicts", "binding_reference", {"contradicts": ref_clean})

    official_status = _official_primary_status(official_state)
    if official_status is not None:
        for key in _STATUS_OBSERVATION_KEYS:
            val = sig_props.get(key)
            if not (isinstance(val, str) and val.strip()):
                continue
            observed = val.strip().lower()
            if observed != official_status:
                _record(
                    "contradicts",
                    "status_observation_mismatch",
                    {"observed_status": observed, "official_status": official_status},
                )
            else:
                _record(
                    "confirms",
                    "status_observation_match",
                    {"observed_status": observed, "official_status": official_status},
                )

    # ── Prose checks (deterministic, never a model call) ──────────────────
    text = _prose_text(sig_props)
    if text:
        stage_values = _official_stage_values(official_state)
        # Mixed official state (``status: active`` + ``stage: on hold`` / ``closed
        # lost``): a negative stage/status value means pause/churn prose AGREES
        # with official state rather than contradicting it — EXCEPT a positive
        # closing stage (Closed Won), where the lifecycle word "closed" is not
        # negative and fresh churn/pause prose is genuine drift.
        positive_closing = any(
            v == "won" or v.startswith("signed") for v in stage_values
        )
        official_negative = any(
            v in _NEGATIVE_OFFICIAL_STAGES
            and not (v == "closed" and positive_closing)
            for v in stage_values
        ) and not positive_closing
        active_like = bool(stage_values) and not official_negative

        # 1. Churn / pause / cancel prose. Only a deal-like official state can
        # be contradicted by churn/pause wording, and the deterministic patterns
        # require an explicit lifecycle-event phrasing (fuzzy inference is the
        # semantic-triage seam's job).
        deal_like = _is_deal_like_official_state(official_state)
        churn_match = (
            _first_unnegated_match(_CHURN_EVENT_RE, text) if deal_like else None
        )
        pause_match = (
            _first_unnegated_match(_PAUSE_RE, text) if deal_like else None
        )
        if pause_match and _is_renewal_date_postponement(text, pause_match):
            pause_match = None
        if churn_match or pause_match:
            matched = (churn_match or pause_match).group(0)
            if active_like or not stage_values:
                _record(
                    "contradicts",
                    "prose_churn_or_pause",
                    {"matched": matched, "official_stages": stage_values},
                )
            elif official_negative:
                _record(
                    "confirms",
                    "prose_churn_or_pause_match",
                    {"matched": matched, "official_stages": stage_values},
                )

        # 1b. Status prose (closed/reopened) against official open/closed state.
        closed_prose = _first_unnegated_match(_CLOSED_PROSE_RE, text)
        if closed_prose and _negated_status_word(text, closed_prose, "closed"):
            closed_prose = None
        reopened_prose = _first_unnegated_match(_REOPENED_PROSE_RE, text)
        if reopened_prose and _negated_status_word(text, reopened_prose, "reopened"):
            reopened_prose = None
        if closed_prose or reopened_prose:
            says_closed = bool(closed_prose) and not reopened_prose
            says_reopened = bool(reopened_prose) and not closed_prose
            open_like = (
                "open", "active", "in_progress", "in progress", "pending"
            )
            if official_status in open_like:
                if says_closed:
                    _record(
                        "contradicts",
                        "prose_status_contradiction",
                        {
                            "matched": closed_prose.group(0),
                            "official_status": official_status,
                            "observed": "closed",
                        },
                    )
                elif says_reopened:
                    _record(
                        "confirms",
                        "prose_status_match",
                        {
                            "matched": reopened_prose.group(0),
                            "official_status": official_status,
                            "observed": "reopened",
                        },
                    )
            elif official_status == "closed":
                if says_closed:
                    _record(
                        "confirms",
                        "prose_status_match",
                        {
                            "matched": closed_prose.group(0),
                            "official_status": official_status,
                        },
                    )
                elif says_reopened:
                    _record(
                        "contradicts",
                        "prose_status_contradiction",
                        {
                            "matched": reopened_prose.group(0),
                            "official_status": official_status,
                            "observed": "reopened",
                        },
                    )

        # 2. Explicit closed-lost / closed-won stage prose.
        lost_match = _first_unnegated_match(_LOST_STAGE_RE, text)
        won_match = _first_unnegated_match(_WON_STAGE_RE, text)
        if lost_match or won_match:
            target = "lost" if lost_match else "won"
            matched = (lost_match or won_match).group(0)
            explicit_stages = _official_stage_values_for_cue(official_state)
            if any(
                _stage_equivalent(target, official)
                for official in explicit_stages
            ):
                _record(
                    "confirms",
                    "prose_stage_match",
                    {"matched": matched, "official_stages": stage_values},
                )
            elif explicit_stages:
                _record(
                    "contradicts",
                    "prose_stage_contradiction",
                    {"matched": matched, "expected": target,
                     "official_stages": stage_values},
                )
            elif official_status == "closed":
                # Generic closed status is consistent with closed-won/lost.
                _record(
                    "confirms",
                    "prose_stage_match",
                    {"matched": matched, "official_stages": stage_values},
                )
            # A generic status (e.g. "open") is NOT a stage: without an
            # explicit official stage, closed-won/lost prose is not a
            # contradiction (it may be an unrelated note like a churn analysis).

        stage_cue = _first_unnegated_match(_STAGE_CUE_RE, text)
        if stage_cue:
            cue_stage_values = _official_stage_values_for_cue(official_state)
            remainder_match = _STAGE_REMAINDER_RE.match(
                text[stage_cue.end(): stage_cue.end() + 61]
            )
            mentioned_raw = (
                remainder_match.group(1).strip(" .'\"")
                if remainder_match else ""
            )
            looks_like_date = bool(
                normalize_period_hint(mentioned_raw)
                or _DATE_LIKE_STAGE_RE.match(mentioned_raw.strip())
                or re.search(r"\d", mentioned_raw)
            )
            mentioned = (
                None if looks_like_date
                else _match_stage_mention(mentioned_raw, cue_stage_values)
            )
            if mentioned and cue_stage_values:
                if any(
                    _stage_equivalent(mentioned, official)
                    for official in cue_stage_values
                ):
                    _record(
                        "confirms",
                        "prose_stage_match",
                        {"matched": mentioned_raw, "stage": mentioned,
                         "official_stages": cue_stage_values},
                    )
                else:
                    _record(
                        "contradicts",
                        "prose_stage_contradiction",
                        {"matched": mentioned_raw, "stage": mentioned,
                         "official_stages": cue_stage_values},
                    )

        # 3. Money prose vs official monetary values (unit/period/currency).
        # Negated mentions ("not $40k", "did not agree to $40k") are not claims.
        prose_amounts = [
            m for m in extract_money_mentions(text)
            if not _match_is_negated(text, m.start)
        ]
        if prose_amounts:
            money_targets = _official_money_targets(official_state)
            normalization["prose_amounts"] = [m.to_dict() for m in prose_amounts]
            normalization["official_amounts"] = [
                {"field": key, **money.to_dict()} for key, money in money_targets
            ]
            if money_targets:
                any_equivalent = False
                contradicting: list[dict[str, Any]] = []
                incomparable_reasons: list[str] = []
                for mention in prose_amounts:
                    for field_name, official_money in money_targets:
                        cmp = compare_money(mention, official_money)
                        cmp_dict = cmp.to_dict()
                        cmp_dict["official_field"] = field_name
                        if cmp.status == "equivalent":
                            any_equivalent = True
                            normalization["amount_comparison"] = cmp_dict
                        elif cmp.status == "contradicts":
                            contradicting.append(cmp_dict)
                        else:
                            if cmp.reason not in incomparable_reasons:
                                incomparable_reasons.append(cmp.reason)
                if contradicting:
                    # A contradicting mention is never masked by another mention
                    # that happens to match (e.g. "from $50k to $40k").
                    normalization["amount_comparison"] = contradicting[0]
                    _record(
                        "contradicts",
                        "amount_contradiction",
                        {"amount_comparison": contradicting[0]},
                    )
                elif any_equivalent:
                    _record(
                        "confirms",
                        "amount_normalized_equivalent",
                        {"amount_comparison": normalization.get("amount_comparison")},
                    )
                elif incomparable_reasons:
                    for reason in incomparable_reasons:
                        if reason not in reasons:
                            reasons.append(reason)
                else:
                    _record(
                        "confirms",
                        "amount_normalized_equivalent",
                        {"amount_comparison": normalization.get("amount_comparison")},
                    )

        # 4. Renewal / close date prose vs official dates.
        date_cues = list(_RENEWAL_CUE_RE.finditer(text))
        if date_cues:
            cue_hints: list[tuple[str, str]] = []
            for idx, match in enumerate(date_cues):
                if _cue_is_proximity_phrase(text, match):
                    continue
                cue_text = match.group(0).lower()
                if "close" in cue_text or cue_text.startswith("clos"):
                    cue_kind = "close"
                elif "renew" in cue_text:
                    cue_kind = "renewal"
                else:
                    cue_kind = "expiry"
                next_start = (
                    date_cues[idx + 1].start()
                    if idx + 1 < len(date_cues) else len(text)
                )
                window = text[match.end(): min(match.end() + 70, next_start)]
                window = _clip_date_window(window)
                hints = _date_claim_hints(window)
                for hint in hints[:1]:
                    cue_hints.append((cue_kind, hint))
            prose_hints: list[str] = []
            for _cue_kind, hint in cue_hints:
                if hint not in prose_hints:
                    prose_hints.append(hint)
            official_dates = _official_date_targets(official_state)
            if prose_hints:
                normalization["prose_dates"] = prose_hints
                normalization["official_dates"] = [
                    {"field": key, "value": hint} for key, hint in official_dates
                ]
                if official_dates:
                    matched_any = False
                    contradicted_any = False
                    contradiction_evidence: dict[str, Any] | None = None
                    def _date_field_kind(key: str) -> str:
                        low = key.lower()
                        if "close" in low:
                            return "close"
                        if "renew" in low:
                            return "renewal"
                        return "expiry"

                    for cue_kind, hint in cue_hints:
                        # Scope to the SAME field kind: renewal vs expiry/
                        # contract-end vs closeDate never contradict each other.
                        scoped_targets = [
                            (key, official_hint)
                            for key, official_hint in official_dates
                            if _date_field_kind(key) == cue_kind
                        ]
                        for key, official_hint in scoped_targets:
                            compatible = period_hints_compatible(hint, official_hint)
                            if compatible is True:
                                matched_any = True
                            elif compatible is False:
                                contradicted_any = True
                                if contradiction_evidence is None:
                                    contradiction_evidence = {
                                        "prose_hint": hint,
                                        "cue": cue_kind,
                                        "official_field": key,
                                        "official_date": official_hint,
                                    }
                    if contradicted_any:
                        _record(
                            "contradicts",
                            "renewal_date_contradiction",
                            {
                                "prose_dates": prose_hints,
                                "official_dates": official_dates,
                                "comparison": contradiction_evidence,
                            },
                        )
                    elif matched_any:
                        _record(
                            "confirms",
                            "renewal_date_match",
                            {"prose_dates": prose_hints, "official_dates": official_dates},
                        )

    if declared_stance in ("confirms", "contradicts"):
        # An explicit evidence attachment stance is the caller's assertion; it is
        # not overridden by a heuristic prose disagreement in the same signal.
        verdict = declared_stance
    elif "contradicts" in verdicts:
        verdict = "contradicts"
    elif "confirms" in verdicts:
        verdict = "confirms"
    else:
        verdict = "neutral"

    triage_used = False
    if verdict == "neutral" and text and _SEMANTIC_TRIAGE.get("fn") is not None:
        result = _semantic_triage_result(
            {
                "signal_text": text,
                "official_state": official_state,
                "binding": dict(binding or {}),
                "entity_id": entity_id,
            },
            triage_budget,
        )
        if result is not None:
            triage_used = True
            verdict = result["verdict"]
            if result.get("reason") and result["reason"] not in reasons:
                reasons.append(result["reason"])
            if result.get("evidence"):
                evidence["semantic_triage"] = result["evidence"]

    return {
        "verdict": verdict,
        "reasons": reasons,
        "evidence": evidence,
        "normalization": normalization,
        "semantic_triage_called": triage_used,
        "source": (
            "semantic_triage" if triage_used
            else ("prose" if text else "structured")
        ),
    }


def _signal_contradicts_official(
    sig_props: Mapping[str, Any],
    official_state: Any,
    binding: Mapping[str, Any],
    entity_id: str,
) -> bool:
    """Deterministic structured + normalized prose contradiction check (no LLM)."""
    return classify_signal_against_official(
        sig_props, official_state, binding, entity_id
    )["verdict"] == "contradicts"


# Bitemporal clock precedence (event time over ingestion time): a signal's own
# evidence-age clock, then the freshest evidence date among its caller-visible
# provenance :Source nodes, then node-creation/update metadata. Creation time
# records arrival, not when the evidence was true, so a late backfill must not
# re-freshen old evidence into a post-sync observation.
_SIGNAL_EVIDENCE_AT_KEYS = (
    "observedAt",
    "observed_at",
    "sourceDate",
    "source_date",
    "validFrom",
    "valid_from",
    "startedAt",
    "started_at",
    "timestamp",
)
_SIGNAL_CREATION_AT_KEYS = (
    "createdAt",
    "created_at",
    "ingestedAt",
    "ingested_at",
    "updatedAt",
    "updated_at",
)
_SOURCE_EVIDENCE_AT_KEYS = (
    "sourceDate",
    "source_date",
    "observedAt",
    "observed_at",
    "validFrom",
    "valid_from",
    "startedAt",
    "started_at",
)


def _first_valid_ts(props: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = props.get(key)
        if isinstance(val, str) and val.strip() and _parse_ts(val.strip()) is not None:
            return val.strip()
    return None


def _signal_observed_at(sig_props: Mapping[str, Any]) -> str | None:
    return _first_valid_ts(sig_props, _SIGNAL_EVIDENCE_AT_KEYS)


def _signal_is_terminal(sig_props: Mapping[str, Any]) -> bool:
    """True for a superseded/ended signal that no longer speaks for now."""
    from .live import is_terminal_status

    return is_terminal_status(
        sig_props.get("status"),
        bool(sig_props.get("outdated")),
        is_closed=sig_props.get("isClosed"),
        stage_slot=sig_props.get("pipelineSlot"),
    )


def _signal_text(sig_props: Mapping[str, Any], sid: str) -> str:
    for key in ("name", "content", "title", "statement", "description", "url"):
        val = sig_props.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return sid


def _signal_declared_tier(sig_props: Mapping[str, Any]) -> str | None:
    tier_raw = sig_props.get("credibilityTier") or sig_props.get("credibility_tier")
    source_kind = (
        sig_props.get("sourceKind")
        or sig_props.get("source_kind")
        or sig_props.get("sourceType")
        or sig_props.get("documentKind")
    )
    if isinstance(tier_raw, str) and tier_raw.strip():
        mapped = canonical_tier(tier_raw.strip())
        if mapped:
            return mapped
    if isinstance(tier_raw, str) and isinstance(source_kind, str):
        resolved = resolve_tier(tier_raw.strip(), source_kind.strip())
        if resolved:
            return resolved
    if isinstance(source_kind, str) and source_kind.strip():
        resolved = resolve_tier(None, source_kind.strip())
        if resolved:
            return resolved
    return None


def _inherit_provenance_from_sources(
    proj: Any,
    signal_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> tuple[str | None, str | None]:
    """Best tier and freshest evidence clock among caller-visible provenance
    ``:Source`` nodes linked to a signal node. A hidden Source donates neither."""
    if not signal_id:
        return None, None
    try:
        rows = proj.g.ro_query(
            "MATCH (m)-[:references|extractedFrom]->(s:Source) "
            "WHERE coalesce(m.id, m.eventId, m.url) = $sid "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp "
            "UNION "
            "MATCH (s:Source)-[:references]->(m) "
            "WHERE coalesce(m.id, m.eventId, m.url) = $sid "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp",
            params={"sid": signal_id},
        ).result_set
    except Exception:
        return None, None
    best_tier: str | None = None
    freshest_raw: str | None = None
    freshest_dt: datetime | None = None
    from .probabilistic_supersession import (
        _redact_source_for_scope,
        _source_is_visible,
    )

    has_scope = visibility is not None or vis_set is not None
    for sid, sp in rows:
        if not sid:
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
        tier = _signal_declared_tier(props)
        if tier and (
            best_tier is None or TIER_ORDER.get(tier, 99) < TIER_ORDER.get(best_tier, 99)
        ):
            best_tier = tier
        raw = _first_valid_ts(props, _SOURCE_EVIDENCE_AT_KEYS)
        if raw is not None:
            dt = _parse_ts(raw)
            if dt is not None and (freshest_dt is None or dt > freshest_dt):
                freshest_dt = dt
                freshest_raw = raw
    return best_tier, freshest_raw


_SIGNAL_REL_TYPES = (
    "references",
    "extractedFrom",
    "aboutObject",
    "aboutSubject",
    "aboutPoint",
    "aboutEvent",
    "mentions",
    "contradicts",
    "disputes",
)


def fetch_entity_signals(
    proj: Any,
    node_id: str,
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch caller-visible internal signal nodes linked to ``node_id``.

    A signal is a non-SKOS neighbor reachable through a provenance/claim/about/
    contradiction relationship. Signals hidden from the caller's visibility
    scope are excluded BEFORE contradiction evaluation (#16596 / perm-d7).
    """
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    rel_list = ", ".join(f"'{r}'" for r in _SIGNAL_REL_TYPES)
    rows = proj.g.ro_query(
        "MATCH (n) WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
        "WITH n "  # Keep the identifier predicate bound across the traversal (#6976).
        "MATCH (n)-[r]-(m) "
        f"WHERE type(r) IN [{rel_list}] "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent "
        "RETURN DISTINCT coalesce(m.id, m.eventId, m.url) AS sid, labels(m) AS labels, properties(m) AS props",
        params={"nid": node_id},
    ).result_set
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sid, labels, raw_props in rows:
        if not sid:
            continue
        sid_str = str(sid)
        if sid_str == node_id or sid_str in seen:
            continue
        if not _is_visible_to_caller(sid_str, visibility=visibility, vis_set=vis_set):
            continue
        seen.add(sid_str)
        props = dict(raw_props or {})
        # #17493: a superseded/terminal historical claim is lineage, not a
        # current contradiction — a late backfill must not raise drift on the
        # live winner it is bounded by.
        if _signal_is_terminal(props):
            continue
        tier = _signal_declared_tier(props)
        observed_at = _signal_observed_at(props)
        provenance_clock: str | None = None
        if tier is None or observed_at is None:
            provenance_tier, provenance_clock = _inherit_provenance_from_sources(
                proj, sid_str, visibility=visibility, vis_set=vis_set
            )
            if tier is None:
                tier = provenance_tier
        if observed_at is None:
            observed_at = provenance_clock or _first_valid_ts(
                props, _SIGNAL_CREATION_AT_KEYS
            )
        out.append({
            "id": sid_str,
            "labels": list(labels or []),
            "text": _signal_text(props, sid_str),
            "credibility_tier": tier,
            "observed_at": observed_at,
            "props": props,
        })
    # Deterministic order: newest observation first, then id.
    out.sort(key=lambda s: (str(s.get("observed_at") or ""), s["id"]), reverse=True)
    return out


# ── Reality Confidence & ranking (Invariants 1-3) ────────────────────────────
# Credibility-tier weights for contradicting signals. Derived from the
# source_credibility T0-T4 tier model (T0 highest authority, T4 unverified).
_TIER_SIGNAL_WEIGHT: dict[str, float] = {
    "T0": 1.00,
    "T1": 0.90,
    "T2": 0.75,
    "T3": 0.55,
    "T4": 0.35,
}
_UNTIERED_SIGNAL_WEIGHT = 0.45
_RECENCY_HALF_LIFE_DAYS = 30.0
_RECENCY_FLOOR = 0.15

_ALTITUDE_WEIGHT: dict[str, float] = {
    "spine": 1.0,
    "execution": 0.7,
    "ops": 0.45,
}
_DEFAULT_ALTITUDE_WEIGHT = 0.6

# Queue priority blend weights — severity (reality-confidence drop) dominates,
# then grounding/altitude importance, then recency.
_PRIORITY_SEVERITY_W = 0.60
_PRIORITY_IMPORTANCE_W = 0.25
_PRIORITY_RECENCY_W = 0.15


def _recency_factor(age_days: float) -> float:
    age = max(0.0, float(age_days))
    decay = 0.5 ** (age / _RECENCY_HALF_LIFE_DAYS)
    return max(_RECENCY_FLOOR, decay)


def _sync_snapshot_matches(snapshot: Any, current: str | None) -> bool:
    """Compare an episode snapshot with ``lastSyncedAt`` by instant, never by
    raw string serialization (equivalent ISO spellings are the same sync)."""
    snap_raw = str(snapshot) if snapshot is not None else ""
    curr_raw = str(current) if current is not None else ""
    if not snap_raw and not curr_raw:
        return True
    snap_dt = _parse_ts(snapshot)
    curr_dt = _parse_ts(current)
    if snap_dt is not None and curr_dt is not None:
        return snap_dt == curr_dt
    return snap_raw == curr_raw


def _drift_status_for(
    props: Mapping[str, Any],
    last_synced_at: str | None,
    *,
    has_drift: bool,
) -> str:
    """Derive the item status; snooze/dismiss are episode-scoped by ``lastSyncedAt``."""
    if not has_drift:
        return "clean"
    dismissed_at = props.get("driftDismissedAt")
    if dismissed_at is not None and _sync_snapshot_matches(
        props.get("driftDismissedAtSync"), last_synced_at
    ):
        return "dismissed"
    snoozed_at = props.get("driftSnoozedAt")
    if snoozed_at is not None and _sync_snapshot_matches(
        props.get("driftSnoozedUntilSync"), last_synced_at
    ):
        return "snoozed"
    return "drift"


def evaluate_entity_drift(
    entity_id: str,
    node_props: Mapping[str, Any],
    signals: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    importance: float | None = None,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """Evaluate dual-layer drift for one canonical-bound entity.

    Returns ``None`` when the entity has no canonical binding. Otherwise returns
    the derived drift record (with ``status`` in ``clean | drift | snoozed |
    dismissed``). NEVER mutates ``official_state`` or any persisted EP field.
    """
    view_props = _scoped_binding_props(node_props, visibility, vis_set)
    binding = canonical_binding_from_props(view_props)
    if binding is None:
        return None

    ref_now = now or _now_dt()
    last_synced_iso = binding["last_synced_at"]
    last_synced_dt = _parse_ts(last_synced_iso)

    # One bounded semantic-triage budget per entity evaluation (AD-2): no
    # unbounded LLM call per signal pair, and deterministic checks always run
    # first. Absent a registered seam this stays zero-cost.
    triage_budget = (
        _new_triage_budget() if _SEMANTIC_TRIAGE.get("fn") is not None else None
    )
    contradicting: list[dict[str, Any]] = []
    confirming: list[dict[str, Any]] = []
    for sig in signals:
        sig_id = str(sig.get("id") or "")
        if not sig_id:
            continue
        if not _is_visible_to_caller(sig_id, visibility=visibility, vis_set=vis_set):
            continue
        props = sig.get("props") if isinstance(sig.get("props"), Mapping) else {}
        if _signal_is_terminal(props):
            continue
        sig_ts = _parse_ts(sig.get("observed_at"))
        # Fresher-than-sync gate runs BEFORE classification so a stale signal
        # never spends the bounded semantic-triage budget.
        if last_synced_dt is not None and (sig_ts is None or sig_ts <= last_synced_dt):
            continue
        classification = classify_signal_against_official(
            props,
            binding.get("official_state"),
            binding,
            entity_id,
            triage_budget=triage_budget,
        )
        verdict = classification["verdict"]
        if verdict not in ("contradicts", "confirms"):
            continue
        if sig_ts is not None:
            age_days: float | None = max(
                0.0, (ref_now - sig_ts).total_seconds() / 86400.0
            )
            recency = _recency_factor(age_days)
        else:
            # No sync baseline and no observation time: keep it low-weight.
            age_days = None
            recency = _RECENCY_FLOOR
        tier = sig.get("credibility_tier")
        base_weight = _TIER_SIGNAL_WEIGHT.get(str(tier or ""), _UNTIERED_SIGNAL_WEIGHT)
        weight = max(0.0, min(0.999999, base_weight * recency))
        entry = {
            "id": sig_id,
            "text": str(sig.get("text") or sig_id),
            "credibility_tier": tier,
            "observed_at": sig.get("observed_at"),
            "age_days": round(age_days, 4) if age_days is not None else None,
            "recency": round(recency, 6),
            "weight": round(weight, 6),
            "classification": verdict,
            "reasons": list(classification.get("reasons") or []),
            "evidence": dict(classification.get("evidence") or {}),
            "normalization": dict(classification.get("normalization") or {}),
        }
        if verdict == "contradicts":
            contradicting.append(entry)
        else:
            confirming.append(entry)

    contradicting.sort(key=lambda s: (-float(s["weight"]), s["id"]))
    confirming.sort(key=lambda s: (-float(s["weight"]), s["id"]))
    has_drift = bool(contradicting)

    def _noisy_or(rows: Sequence[Mapping[str, Any]]) -> float:
        survival = 1.0
        for row in rows:
            survival *= 1.0 - float(row["weight"])
        return max(0.0, min(1.0, 1.0 - survival))

    contradiction_pressure = _noisy_or(contradicting)
    confirmation_support = _noisy_or(confirming)

    if has_drift:
        # Symmetric evidence aggregation (AD-6i): contradiction pressure and
        # confirming support use the same credibility/recency weight model.
        # Confirming evidence dilutes the residual contradiction pressure;
        # with no confirming signals this reduces exactly to the prior 1-pressure.
        net_drift = contradiction_pressure * (1.0 - confirmation_support)
        reality_confidence = round(max(0.0, min(1.0, 1.0 - net_drift)), 4)
        severity = round(1.0 - reality_confidence, 4)
        recency_score = max(float(s["recency"]) for s in contradicting)
        newest_observed = max(
            (str(s.get("observed_at") or "") for s in contradicting),
            default="",
        )
    else:
        reality_confidence = 1.0
        severity = 0.0
        recency_score = 0.0
        newest_observed = None

    importance_score = (
        round(max(0.0, min(1.0, float(importance))), 4)
        if importance is not None
        else _importance_from_props(node_props)
    )
    priority = round(
        _PRIORITY_SEVERITY_W * severity
        + _PRIORITY_IMPORTANCE_W * importance_score
        + _PRIORITY_RECENCY_W * float(recency_score),
        6,
    )
    status = _drift_status_for(node_props, last_synced_iso, has_drift=has_drift)

    return {
        "entity_id": entity_id,
        "entity_name": str(
            node_props.get("name")
            or node_props.get("title")
            or node_props.get("url")
            or entity_id
        ),
        "system_name": binding["system_name"],
        "system_key": binding["system_key"],
        "external_id": binding["external_id"],
        "last_synced_at": last_synced_iso,
        "official_state": binding["official_state"],
        "contradicting_signals": contradicting,
        "confirming_signals": confirming,
        "evidence_counts": {
            "contradicting": len(contradicting),
            "confirming": len(confirming),
        },
        "contradiction_pressure": round(contradiction_pressure, 6),
        "confirmation_support": round(confirmation_support, 6),
        "reality_confidence": reality_confidence,
        "severity": severity,
        "importance": importance_score,
        "recency": round(float(recency_score), 6),
        "newest_signal_at": newest_observed,
        "priority": priority,
        "status": status,
        "has_drift": has_drift,
        "headline": f"Out of sync with {binding['system_name']}",
        "official_state_preserved": True,
        "property_authority": decode_json_prop(
            (view_props or {}).get("propertyAuthority"), {}
        ) or {},
        "unresolved_authority": unresolved_authority_properties(
            (view_props or {}).get("propertyAuthority")
        ),
        "semantic_triage_calls": (
            int(triage_budget.get("used", 0)) if triage_budget is not None else 0
        ),
    }


def _importance_from_props(node_props: Mapping[str, Any]) -> float:
    altitude = node_props.get("altitude")
    if isinstance(altitude, str) and altitude in _ALTITUDE_WEIGHT:
        return round(_ALTITUDE_WEIGHT[altitude], 4)
    return round(_DEFAULT_ALTITUDE_WEIGHT, 4)


def _entity_importance(
    proj: Any,
    entity_id: str,
    labels: Sequence[str],
    props: Mapping[str, Any],
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
    now: datetime | None = None,
) -> float:
    """Grounding/altitude importance in ``[0, 1]`` (derived, zero persistence)."""
    altitude = props.get("altitude")
    if not (isinstance(altitude, str) and altitude in _ALTITUDE_WEIGHT):
        kind = (
            props.get("objectKind")
            or props.get("subjectKind")
            or props.get("pointKind")
            or props.get("eventKind")
            or props.get("documentKind")
        )
        layer = next(
            (lbl for lbl in ("Object", "Subject", "Point", "Event", "Source") if lbl in set(labels or ())),
            "Object",
        )
        try:
            from .sense_making import resolve_kind_altitude

            altitude = resolve_kind_altitude(
                str(kind) if kind else None, layer, proj=proj
            )
        except Exception:
            altitude = None
    alt_weight = _ALTITUDE_WEIGHT.get(altitude, _DEFAULT_ALTITUDE_WEIGHT)

    grounding_score = 0.0
    lookup_id = entity_id
    if not lookup_id:
        for key in ("id", "eventId", "url"):
            val = props.get(key)
            if isinstance(val, str) and val:
                lookup_id = val
                break
    try:
        from .probabilistic_supersession import fetch_node_grounding

        if lookup_id:
            grounding, _locked = fetch_node_grounding(
                proj, lookup_id, visibility=visibility, vis_set=vis_set
            )
            grounding_score = float((grounding or {}).get("score") or 0.0)
    except Exception:
        grounding_score = 0.0
    return round(min(1.0, max(0.0, 0.5 * grounding_score + 0.5 * alt_weight)), 4)


# ── Read surface ─────────────────────────────────────────────────────────────
def read_visible_drift_state(
    proj: Any,
    node_props: Mapping[str, Any],
    *,
    labels: Sequence[str] | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return the caller-visible drift record for one entity, or ``None``.

    ``None`` means the entity has no canonical binding. Hidden contradicting
    signals are filtered BEFORE evaluation so an unauthorized caller sees a
    clean state (zero drift leak, zero confidence drop) — #16596 / perm-d7.
    """
    entity_id = str(
        node_props.get("id") or node_props.get("eventId") or node_props.get("url") or ""
    )
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    if (entity_id and isinstance(node_props, Mapping)
            and (visibility is not None or vis_set is not None)
            and not any(k in node_props for k in (
                "canonicalSources", "canonical_sources",
                "externalIdSources", "external_id_sources",
            ))):
        try:
            from .sense_making import _ro_resolve_entity_with_gid
            _res = _ro_resolve_entity_with_gid(proj.g, entity_id)
            if _res is not None:
                _lbls, _resolved_props, _gid = _res
                node_props = dict(node_props)
                _prows = proj.g.ro_query(
                    "MATCH (n) WHERE id(n) = $gid "
                    "RETURN n.canonicalSources, n.externalIdSources, "
                    "n.aliasSources",
                    params={"gid": _gid},
                ).result_set
                if _prows and _prows[0]:
                    _ret = _prows[0]
                    for _idx, _key in enumerate((
                        "canonicalSources", "externalIdSources", "aliasSources",
                    )):
                        if _idx < len(_ret) and _ret[_idx] is not None:
                            node_props[_key] = _ret[_idx]
        except Exception:
            pass
    binding = canonical_binding_from_props(
        _scoped_binding_props(node_props, visibility, vis_set)
    )
    if binding is None:
        return None
    if entity_id and not _is_visible_to_caller(entity_id, visibility=visibility, vis_set=vis_set):
        return None
    signals: list[dict[str, Any]] = []
    if entity_id:
        try:
            signals = fetch_entity_signals(
                proj, entity_id, visibility=visibility, visible_ids=visible_ids
            )
        except Exception:
            # Fail closed: an unverifiable signal set must not present hidden
            # contradictions as visible drift (or lower visible confidence).
            return None
    importance = (
        _entity_importance(
            proj, entity_id, list(labels or ()), node_props,
            visibility=visibility, vis_set=vis_set, now=now,
        )
        if entity_id
        else _importance_from_props(node_props)
    )
    return evaluate_entity_drift(
        entity_id,
        node_props,
        signals,
        now=now,
        importance=importance,
        visibility=visibility,
        vis_set=vis_set,
    )


def _load_entity(
    proj: Any,
    entity_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Resolve one entity fail-closed; raise ``SenseMakingNotFoundError`` when
    missing or hidden (never echoes hidden details)."""
    from .sense_making import (
        SenseMakingNotFoundError,
        _entity_id_of,
        _ro_resolve_entity_with_gid,
    )

    resolved = _ro_resolve_entity_with_gid(proj.g, entity_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    labels, raw_props, gid = resolved
    props = dict(raw_props or {})
    canonical = _entity_id_of(props) or entity_id
    if not _is_visible_to_caller(canonical, visibility=visibility, vis_set=vis_set):
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    try:
        prov_rows = proj.g.ro_query(
            "MATCH (n) WHERE id(n) = $gid "
            "RETURN n.canonicalSources, n.externalIdSources, n.aliasSources",
            params={"gid": gid},
        ).result_set
    except Exception:
        prov_rows = []
    if prov_rows and prov_rows[0]:
        ret = prov_rows[0]
        for idx, key in enumerate((
            "canonicalSources", "externalIdSources", "aliasSources",
        )):
            if idx < len(ret) and ret[idx] is not None:
                props[key] = ret[idx]
    return canonical, list(labels or []), props


def _require_binding(
    proj: Any,
    entity_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> tuple[str, list[str], dict[str, Any], dict[str, Any]]:
    from .sense_making import SenseMakingNotFoundError

    canonical, labels, loaded = _load_entity(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    binding = canonical_binding_from_props(
        _scoped_binding_props(loaded, visibility, vis_set)
    )
    if binding is None:
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    return canonical, labels, loaded, binding


def list_drift_queue(
    sdk: Any,
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    limit: int = 50,
    unbounded: bool = False,
    base_can_write: bool = False,
    write_authority_policy: Any = None,
    promotion_policy: Any = None,
    graph_id: str | None = None,
    hosted: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the ranked caller-visible Drift Queue ("Out of sync with {System}").

    Excludes clean, actively snoozed (until ``lastSyncedAt`` advances), and
    dismissed items. Ranks by severity (reality-confidence drop), then
    grounding/altitude importance, then recency. Every item carries per-item
    ``capabilities`` (``can_writeback`` from the OSS ``WriteAuthorityPolicy``
    hook, fail-closed ``False`` by default) and a ``?drawer=drift`` deep link.
    """
    from .sense_making import build_workspace_url, resolve_item_capabilities

    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    cap = None if unbounded else max(1, min(int(50 if limit is None else limit), 200))

    rows = proj.g.ro_query(
        "MATCH (n) "
        "WHERE coalesce(n.id, n.eventId, n.url) IS NOT NULL "
        "AND (n.canonicalSystem IS NOT NULL OR n.canonical_system IS NOT NULL "
        "     OR n.externalIds IS NOT NULL) "
        "RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, "
        "       properties(n) AS props"
    ).result_set

    items: list[dict[str, Any]] = []
    health_cards: list[dict[str, Any]] = []
    for eid, labels, raw_props in rows:
        if not eid:
            continue
        eid_str = str(eid)
        if not _is_visible_to_caller(eid_str, visibility=visibility, vis_set=vis_set):
            continue
        props = dict(raw_props or {})
        view_props = _scoped_binding_props(props, visibility, vis_set)
        binding = canonical_binding_from_props(view_props)
        if binding is None:
            continue
        cards = decode_json_prop(
            view_props.get("driftHealthCards")
            if isinstance(view_props, Mapping) else None,
            [],
        ) or []
        if isinstance(cards, list):
            for card in cards:
                if not isinstance(card, Mapping):
                    continue
                ceid = card.get("entity_id")
                if not (isinstance(ceid, str) and ceid
                        and _is_visible_to_caller(
                            ceid, visibility=visibility, vis_set=vis_set,
                        )):
                    continue
                cext = card.get("external_id")
                if not (isinstance(cext, str) and cext
                        and cext == str(binding.get("external_id") or "")):
                    continue
                csys = card.get("system")
                if not (isinstance(csys, str) and csys.strip()
                        and _system_key(csys)
                        == str(binding.get("system_key") or "")):
                    continue
                health_cards.append(dict(card))
        labels_list = list(labels or [])
        try:
            signals = fetch_entity_signals(
                proj, eid_str, visibility=visibility, visible_ids=visible_ids
            )
        except Exception:
            continue
        importance = _entity_importance(
            proj, eid_str, labels_list, props,
            visibility=visibility, vis_set=vis_set, now=now,
        )
        record = evaluate_entity_drift(
            eid_str,
            props,
            signals,
            now=now,
            importance=importance,
            visibility=visibility,
            vis_set=vis_set,
        )
        if record is None or record["status"] != "drift":
            continue
        item_caps = resolve_item_capabilities(
            eid_str,
            can_write=bool(base_can_write),
            promotion_policy=promotion_policy,
            write_authority_policy=write_authority_policy,
        )
        record["capabilities"] = item_caps
        try:
            record["workspace_url"] = build_workspace_url(
                "entity",
                eid_str,
                graph_id=graph_id,
                drawer="drift",
                hosted=hosted,
            )
        except Exception:
            record["workspace_url"] = None
        items.append(record)

    # Ranked by (severity / reality-confidence drop, importance, recency, id).
    items.sort(
        key=lambda r: (
            -float(r.get("severity") or 0.0),
            -float(r.get("importance") or 0.0),
            -float(r.get("recency") or 0.0),
            str(r.get("entity_id") or ""),
        )
    )
    health_cards.sort(
        key=lambda c: (str(c.get("detected_at") or ""), str(c.get("id") or "")),
        reverse=True,
    )
    total = len(items)
    return {
        "items": items[:cap],
        "total": total,
        "count": len(items[:cap]),
        "ranking": ["severity", "importance", "recency"],
        # Bounded like `items`: never serialize an unbounded card collection
        # scaling with every visible canonical entity.
        "health_cards": health_cards[:cap],
    }


# ── Reconciliation actions (reversible) ──────────────────────────────────────
def _set_node_props(
    proj: Any,
    entity_id: str,
    updates: Mapping[str, Any],
    *,
    labels: Sequence[str] | None = None,
) -> None:
    if not updates:
        return
    from .sense_making import _ro_resolve_entity_with_gid

    resolved = _ro_resolve_entity_with_gid(proj.g, entity_id)
    if resolved is None:
        return
    _labels, _props, gid = resolved
    set_parts: list[str] = []
    params: dict[str, Any] = {"gid": gid}
    for idx, (key, value) in enumerate(updates.items()):
        if value is None:
            set_parts.append(f"n.{key} = null")
        else:
            pk = f"p{idx}"
            params[pk] = value
            set_parts.append(f"n.{key} = ${pk}")
    _graph_query(
        proj.g,
        "MATCH (n) WHERE id(n) = $gid SET " + ", ".join(set_parts),
        params,
    )


def _snapshot_sync(last_synced_at: str | None) -> str:
    return last_synced_at or ""


def _reload_props(
    proj: Any,
    entity_id: str,
    visibility: Any,
    vis_set: frozenset[str] | None,
) -> dict[str, Any]:
    """Re-read the entity after a reconciliation write.

    Fail closed: a failed reload raises rather than returning ``{}`` (which
    would read as ``clean``/``reconverged`` over an unverified write).
    """
    _canonical, _labels, props = _load_entity(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    return props


def _snapshot_drift(snapshot, canonical, binding, state):
    if snapshot is None:
        return
    signals = state.get("contradicting_signals") or []
    snapshot.update(
        id=f"drift:{canonical}", kind="drift",
        pair_ids=[canonical, signals[0]["id"]] if signals else [canonical],
        reality_confidence=state.get("reality_confidence"), severity=state.get("severity"),
        impact=state.get("importance"), signal_count=len(signals),
        last_synced_at=binding["last_synced_at"],
    )


def perform_drift_writeback(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
    feedback_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Authorized writeback to the canonical external system.

    Gated by ``WriteAuthorityPolicy`` at the route layer (fail closed ``403
    INSUFFICIENT_WRITEBACK_AUTHORITY``). Invokes the registered provider-
    agnostic writeback adapter (default OSS dry-run hook). On confirmed re-sync
    the node's ``lastSyncedAt`` advances, so signals older than the new sync no
    longer drive drift and the item reconverges to clean. The Official State is
    never overwritten by contradicting internal signals.
    """
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    requested_at = _iso(ref_now)
    prior = read_visible_drift_state(
        proj, {**props, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    ) or {}
    signals = list(prior.get("contradicting_signals") or [])
    _snapshot_drift(feedback_snapshot, canonical, binding, prior)

    request_payload: dict[str, Any] = {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "system_key": binding["system_key"],
        "external_id": binding["external_id"],
        "official_state": binding["official_state"],
        "contradicting_signals": [
            {
                "id": s.get("id"),
                "text": s.get("text"),
                "credibility_tier": s.get("credibility_tier"),
                "observed_at": s.get("observed_at"),
                "weight": s.get("weight"),
            }
            for s in signals
        ],
        "actor_id": actor_id,
        "reason": reason,
        "requested_at": requested_at,
    }

    adapter = _WRITEBACK_ADAPTERS.get(binding["system_key"], _default_dry_run_writeback)
    try:
        adapter_result = adapter(request_payload) or {}
    except Exception as exc:  # surface adapter failure clearly
        raise RuntimeError(
            f"writeback adapter for {binding['system_name']!r} failed: {exc}"
        ) from exc

    # Strict booleans only: bool("false") is True, and a malformed adapter
    # must never fail open into a reconverged state.
    confirmed = adapter_result.get("confirmed") is True
    mode = str(adapter_result.get("mode") or ("dry_run" if adapter is _default_dry_run_writeback else "adapter"))
    raw_dry = adapter_result.get("dry_run")
    dry_run = (
        raw_dry
        if isinstance(raw_dry, bool)
        else (adapter is _default_dry_run_writeback)
    )
    new_last_synced = (
        str(adapter_result.get("synced_at") or adapter_result.get("last_synced_at") or requested_at)
        if confirmed
        else None
    )
    new_official = adapter_result.get("official_state") if confirmed else None

    intent = {
        "at": requested_at,
        "by": actor_id,
        "reason": reason,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "mode": mode,
        "confirmed": confirmed,
        "signal_ids": [s.get("id") for s in signals],
    }
    updates: dict[str, Any] = {
        "driftWritebackAt": requested_at,
        "driftWritebackBy": actor_id,
        "driftWritebackMode": mode,
        "driftWritebackIntent": json.dumps(intent, sort_keys=True, separators=(",", ":"), default=str),
    }
    if confirmed:
        updates["lastSyncedAt"] = new_last_synced
        updates["driftLastSyncSource"] = "writeback"
        updates["driftLastSyncAt"] = new_last_synced
        if new_official is not None:
            updates["officialState"] = encode_official_state(new_official)
        # Confirmed re-sync closes the drift episode: lapse episode-scoped actions.
        for key in _DRIFT_SNOOZE_PROPS + _DRIFT_DISMISS_PROPS:
            updates[key] = None
    _set_node_props(proj, canonical, updates, labels=labels)

    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    status_after = (after or {}).get("status") or "unknown"
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "writeback",
        "writeback": {
            "confirmed": confirmed,
            "mode": mode,
            "dry_run": dry_run,
            "requested_at": requested_at,
            "requested_by": actor_id,
            "reason": reason,
            "signal_count": len(signals),
        },
        "last_synced_at": (after or {}).get("last_synced_at") or new_last_synced or binding["last_synced_at"],
        "official_state": (after or {}).get("official_state", binding["official_state"]),
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "status": status_after,
        "reconverged": confirmed and status_after == "clean",
        # Writeback pushes to the external canonical system; there is no local
        # undo endpoint (re-sync/another writeback is the reversal path).
        "reversible": False,
        "capabilities": None,
    }


def set_drift_snooze(
    sdk: Any,
    entity_id: str,
    *,
    snoozed: bool = True,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
    feedback_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Snooze drift until ``lastSyncedAt`` advances (next sync) or explicit
    un-snooze. Reversible."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    if snoozed:
        updates: dict[str, Any] = {
            "driftSnoozedAt": at,
            "driftSnoozedBy": actor_id,
            "driftSnoozedUntilSync": _snapshot_sync(binding["last_synced_at"]),
            "driftSnoozedReason": reason,
        }
        action = "snooze"
    else:
        updates = {key: None for key in _DRIFT_SNOOZE_PROPS}
        action = "unsnooze"
    _set_node_props(proj, canonical, updates, labels=labels)
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    _snapshot_drift(feedback_snapshot, canonical, binding, after or {})
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": action,
        "snoozed": bool(snoozed) and (after or {}).get("status") == "snoozed",
        "snoozed_at": at if snoozed else None,
        "snoozed_until_sync": _snapshot_sync(binding["last_synced_at"]) if snoozed else None,
        "status": (after or {}).get("status") or "unknown",
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "last_synced_at": (after or {}).get("last_synced_at") or binding["last_synced_at"],
        "reversible": True,
    }


def dismiss_drift(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
    feedback_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dismiss the drift alert with audit metadata (reversible via
    :func:`restore_drift` for the 8-second Undo toast)."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    _set_node_props(
        proj,
        canonical,
        {
            "driftDismissedAt": at,
            "driftDismissedBy": actor_id,
            "driftDismissedAtSync": _snapshot_sync(binding["last_synced_at"]),
            "driftDismissReason": reason,
        },
        labels=labels,
    )
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    _snapshot_drift(feedback_snapshot, canonical, binding, after or {})
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "dismiss",
        "dismissed": (after or {}).get("status") == "dismissed",
        "dismissed_at": at,
        "dismissed_by": actor_id,
        "reason": reason,
        "status": (after or {}).get("status") or "unknown",
        "reversible": True,
        "undo_window_seconds": 8,
    }


def restore_drift(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
    feedback_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Undo dismiss/snooze — restores the drift alert into the active queue."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    updates: dict[str, Any] = {
        "driftRestoredAt": at,
        "driftRestoredBy": actor_id,
        "driftRestoreReason": reason,
    }
    for key in _DRIFT_SNOOZE_PROPS + _DRIFT_DISMISS_PROPS:
        updates[key] = None
    _set_node_props(proj, canonical, updates, labels=labels)
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    _snapshot_drift(feedback_snapshot, canonical, binding, after or {})
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "restore",
        "restored": after is not None,
        "restored_at": at,
        "restored_by": actor_id,
        "status": (after or {}).get("status") or "unknown",
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "last_synced_at": (after or {}).get("last_synced_at") or binding["last_synced_at"],
        "reversible": True,
    }


def add_drift_evidence(
    sdk: Any,
    entity_id: str,
    *,
    stance: str,
    text: str,
    source_url: str | None = None,
    source_kind: str = "document",
    tier: str | None = None,
    observed_at: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Attach a confirming or contradicting probabilistic signal to a canonical entity.

    Each attachment is its own journaled evidence ``:Point`` (linked to the bound
    entity with the typed ``about*`` edge and to its provenance ``:Source`` with
    ``references``), so stance, tier and observation clock are per-attachment:
    reusing a source URL never overwrites another entity's evidence, and a rebuild
    restores the complete signal from the event journal. The evaluator moves
    ``reality_confidence`` symmetrically while NEVER touching ``officialState``
    (#16682). Hidden entities/signals/sources fail closed (#16596 / §8).
    """
    stance_clean = str(stance or "").strip().lower()
    if stance_clean not in ("confirms", "contradicts"):
        raise ValueError("stance must be 'confirms' or 'contradicts'")
    text_clean = str(text or "").strip()
    if not text_clean:
        raise ValueError("text must be a non-empty evidence statement")
    tier_clean = (
        str(tier).strip().upper()
        if isinstance(tier, str) and tier.strip() else None
    )
    if tier_clean is not None and tier_clean not in TIER_ORDER:
        raise ValueError("tier must be one of T0, T1, T2, T3, T4")
    if observed_at is not None and _parse_ts(observed_at) is None:
        raise ValueError("observed_at must be an ISO-8601 timestamp")
    ref_now = _now_dt()
    observed_iso = _iso(_parse_ts(observed_at) if observed_at else ref_now)

    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    url = (
        str(source_url).strip()
        if isinstance(source_url, str) and source_url.strip()
        else f"urn:tortoise:drift-evidence:{uuid4().hex}"
    )
    source_kind_clean = str(source_kind or "document").strip() or "document"

    # Reuse an existing Source as provenance only; never mutate its tier/title/
    # clock because a shared document URL belongs to every prior attachment.
    from .probabilistic_supersession import _source_is_visible

    source_rows = proj.g.ro_query(
        "MATCH (s:Source) WHERE s.id = $key OR s.url = $key "
        "RETURN properties(s) LIMIT 1",
        params={"key": url},
    ).result_set
    has_scope = visibility is not None or vis_set is not None
    if source_rows and source_rows[0] and source_rows[0][0]:
        src_props = dict(source_rows[0][0] or {})
        src_props.setdefault("id", url)
        if has_scope and not _source_is_visible(
            src_props, visibility=visibility, vis_set=vis_set
        ):
            raise ValueError(f"Source not found: {url!r}")
        source_id = str(
            src_props.get("id") or src_props.get("url") or url
        )
        response_source_id = source_id
        if has_scope:
            for cand in (
                src_props.get("id"), src_props.get("url"),
                src_props.get("canonicalUrl"), url,
            ):
                if cand and _is_visible_to_caller(
                    str(cand), visibility=visibility, vis_set=vis_set
                ):
                    response_source_id = str(cand)
                    break
            else:
                response_source_id = url
    else:
        registered = sdk.register_source(
            url,
            source_kind_clean,
            title=text_clean,
            tier=tier_clean,
            sourceDate=observed_iso,
        )
        source_id = str(
            (registered or {}).get("id")
            or ((registered or {}).get("node") or {}).get("id")
            or url
        )
        response_source_id = source_id
        if has_scope:
            response_source_id = url

    point_props: dict[str, Any] = {
        "pointKind": "evidence",
        "status": "live",
        "observedAt": observed_iso,
        "driftEvidenceStance": stance_clean,
        "confirmsOfficialState": stance_clean == "confirms",
        "contradictsOfficialState": stance_clean == "contradicts",
        "sourceUrl": url,
        "sourceKind": source_kind_clean,
    }
    if tier_clean is not None:
        point_props["credibilityTier"] = tier_clean
    created = sdk.create_entity(
        "point", text_clean, dedup=False, **point_props
    )
    signal_id = str((created or {}).get("node", {}).get("id") or "")
    if not signal_id:
        raise RuntimeError("add_drift_evidence: evidence point was not created")

    label_set = {str(lbl) for lbl in (labels or ())}
    entity_label = next(
        (lbl for lbl in ("Object", "Subject", "Event", "Source", "Point")
         if lbl in label_set),
        "Object",
    )
    rel_map = {
        "Object": "aboutObject",
        "Subject": "aboutSubject",
        "Event": "aboutEvent",
        "Point": "aboutPoint",
        "Source": "references",
    }
    edge_rel = rel_map.get(entity_label, "references")
    if not sdk.link_entities(edge_rel, signal_id, canonical):
        raise RuntimeError("add_drift_evidence: evidence->entity edge was not created")
    if (
        source_id != canonical
        and source_id != signal_id
        and not sdk.link_entities("references", signal_id, source_id)
    ):
        raise RuntimeError("add_drift_evidence: evidence->source edge was not created")

    signal_props = {
        **point_props,
        "content": text_clean,
        "id": signal_id,
    }
    classification = classify_signal_against_official(
        signal_props, binding.get("official_state"), binding, canonical
    )
    # Include the just-created attachment in the scoped refresh while keeping
    # every pre-existing hidden signal filtered out.
    refresh_visible_ids = visible_ids
    if visibility is None and (vis_set is not None or visible_ids is not None):
        refresh_visible_ids = sorted(
            {str(x) for x in (vis_set or ())}
            | {str(canonical), str(signal_id), str(source_id)}
        )
    refreshed = read_visible_drift_state(
        proj,
        {**props, "id": canonical},
        labels=labels,
        visibility=visibility,
        visible_ids=refresh_visible_ids,
        now=ref_now,
    ) or {}
    return {
        "entity_id": canonical,
        "signal_id": signal_id,
        "source_id": response_source_id,
        "source_url": url,
        "stance": stance_clean,
        "text": text_clean,
        "tier": tier_clean,
        "observed_at": observed_iso,
        "classification": classification,
        "reality_confidence": refreshed.get("reality_confidence", 1.0),
        "status": refreshed.get("status", "clean"),
        "has_drift": bool(refreshed.get("has_drift")),
        "official_state": refreshed.get(
            "official_state", binding.get("official_state")
        ),
        "official_state_untouched": True,
        "evidence_counts": refreshed.get("evidence_counts", {}),
        "contradicting_signals": refreshed.get("contradicting_signals", []),
        "confirming_signals": refreshed.get("confirming_signals", []),
    }


__all__ = [
    "CANONICAL_BINDING_PROPS",
    "DRIFT_ACTION_PROPS",
    "add_drift_evidence",
    "canonical_binding_from_props",
    "canonical_system_display",
    "classify_signal_against_official",
    "dismiss_drift",
    "encode_official_state",
    "evaluate_entity_drift",
    "fetch_entity_signals",
    "list_drift_queue",
    "perform_drift_writeback",
    "read_visible_drift_state",
    "register_canonical_system",
    "register_semantic_triage",
    "register_writeback_adapter",
    "registered_canonical_systems",
    "reset_canonical_systems",
    "reset_semantic_triage",
    "reset_writeback_adapters",
    "restore_drift",
    "set_drift_snooze",
    "unregister_canonical_system",
    "unregister_semantic_triage",
    "unregister_writeback_adapter",
]
