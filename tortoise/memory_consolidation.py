"""Wave 4A (#15903): Decoupled Memory Consolidation Worker & VOI-Ranked Clarify Queue.

Implements the Owner-ratified D3 Option A + Autonomous Foundation architecture:
  1. **Decoupled periodic worker:** Runs strictly outside ``dream.py``'s fast EP
     inference loop (never invokes or blocks ``TortoiseEP`` / ``dream``).
  2. **Deterministic-first Spine gap & link detectors (0 LLM tokens):**
     - *Orphan Spine Bridge Detector*: detects disconnected ``altitude="spine"``
       objects/goals sharing text/claim overlap with another Spine node and
       proposes one of the 5 canonical Wave 2A Spine bridges
       (``serves``, ``addresses``, ``realises``, ``dependsOn``, ``hasPart``).
     - *Near-Duplicate Entity Detector*: detects high-similarity Spine/Execution
       entity pairs (case/token overlap + shared neighbors) and queues high-value
       merge candidates for ``Clarify`` using reversible non-destructive merge
       semantics (``sdk._approve_merge``) — never silently hard-deleting nodes.
     - *Unlinked High-Signal Claim Promoter*: detects corroborated raw ``:Point``
       claims mentioning a Spine entity without an ``:aboutObject`` /
       ``:aboutSubject`` edge and wires the link citing the consolidation agent
       ``:Source``.
  3. **Autonomous Emerging Writes vs. Low-Fatigue VOI-Ranked Clarify Routing:**
     - Routine low-risk links/proposals are written directly citing the
       registered consolidation agent ``:Source`` (``sourceKind="agentSession"``,
       ``credibilityTier="T4"``) via ``:references`` / ``:extractedFrom`` so
       Wave 2B.1's ``compute_structural_grounding`` keeps them naturally in
       Staging/Emerging and never overwrites established Spine nodes.
     - High-value AND uncertain edits route to the persistent ``Clarify`` queue
       ranked by Value of Information (``VOI = impact * uncertainty``), with:
       * strict fatigue cap (default 5 surfaced items),
       * batch-accept for high-confidence (``>= 0.85``) queued items,
       * 14-day snooze / mute per item,
       * ``#16596`` / ``perm-d7`` caller-visibility non-interference (zero leaks).
  4. **Cost / COGS Budget Cap:** Enforces per-cycle node/proposal/token caps and
     a monthly dollar cap (default ``<$9/mo``); deterministic passes use 0 tokens.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import re
import unicodedata
from collections import deque
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from .ep_visibility import current_ep_visibility_scope, is_id_visible
from .live import DRAFT_STATUS, TERMINAL_EXCLUDED_STATUSES, _live_only, _terminal_excluded
from .probabilistic_supersession import fetch_node_grounding
from .projection_eviction import _graph_query
from .ranking import GROUNDING_STAGE_ESTABLISHED
from .referentiality import DEICTIC_HEADS, DETERMINERS, GENERIC_HEADS, PRONOUNS

# ── Constants ────────────────────────────────────────────────────────────────
CONSOLIDATION_AGENT_SOURCE_URL = "agent://tortoise/memory-consolidation"
CONSOLIDATION_AGENT_SOURCE_KIND = "agentSession"
CONSOLIDATION_AGENT_SOURCE_TIER = "T4"
CONSOLIDATION_AGENT_SOURCE_NAME = "Tortoise Memory Consolidation Worker"

SPINE_BRIDGE_PREDICATES: tuple[str, ...] = (
    "serves",
    "addresses",
    "realises",
    "dependsOn",
    "hasPart",
)

DEFAULT_MONTHLY_COST_CAP_USD = 8.50  # strictly < $9/mo COGS default
DEFAULT_COST_PER_1K_TOKENS_USD = 0.002
DEFAULT_FATIGUE_CAP = 5
DEFAULT_SNOOZE_DAYS = 14
BATCH_ACCEPT_CONFIDENCE_FLOOR = 0.85
#: The legacy deterministic detectors keep their bounded 200-node snapshot
#: (they contain O(objects²) / O(claims×spines) loops). The #17490 retrospective
#: pass has its own ceiling and blocking-based incremental scan so it can cover
#: 10k+ Points without turning those legacy loops quadratic.
DEFAULT_MAX_NODES = 200
DEFAULT_MAX_RECONCILIATION_POINTS = 20_000
DEFAULT_MAX_RECONCILIATION_PAIRS = 2_000
RECONCILIATION_ANCHOR_BUCKET_CAP = 200
RECONCILIATION_TOKEN_BUCKET_CAP = 150
RECONCILIATION_MAX_CANDIDATES_PER_POINT = 32
RECONCILIATION_WATERMARK_ID = "reconciliation"
RECONCILIATION_CLARIFY_KIND = "cross_source_conflict"
HIGH_IMPACT_NAND_THRESHOLD = 0.70
HIGH_IMPACT_CLARIFY_CYCLE_CAP = DEFAULT_FATIGUE_CAP

_ATTRIBUTE_CONTRADICTION_DIMENSIONS: frozenset[str] = frozenset({
    "number",
    "date",
    "negation",
    "condition",
    "scope",
    "role_inversion",
    "name",
    "language",
})

_CONFLICTING_ANTONYMS: tuple[tuple[str, ...], ...] = (
    ("enabled", "disabled"),
    ("enable", "disable"),
    ("active", "inactive"),
    ("allow", "deny"),
    ("allowed", "denied"),
    ("supported", "unsupported"),
    ("approved", "rejected"),
    ("approve", "reject"),
    ("increase", "decrease"),
    ("increased", "decreased"),
    ("higher", "lower"),
    ("faster", "slower"),
    ("success", "failure"),
    ("succeeded", "failed"),
    ("true", "false"),
    ("always", "never"),
    ("open", "closed"),
)

_OPTION_MARKERS: frozenset[str] = frozenset({
    "could",
    "might",
    "may",
    "maybe",
    "possibly",
    "perhaps",
    "option",
    "options",
    "either",
})
# Near-duplicate similarity is heuristic; only a score at/above this ceiling is
# treated as a certain duplicate and kept out of the Clarify queue.
CERTAIN_DUPLICATE_CONFIDENCE = 0.99
CONSOLIDATION_INTERVAL_ENV = "TORTOISE_MEMORY_CONSOLIDATION_INTERVAL_S"
CONSOLIDATION_INTERVAL_DEFAULT_S = 86400


def sweep_interval_s() -> int:
    """Validate ``TORTOISE_MEMORY_CONSOLIDATION_INTERVAL_S`` to a positive int."""
    import os

    raw = os.environ.get(CONSOLIDATION_INTERVAL_ENV)
    if raw is None or not str(raw).strip():
        return CONSOLIDATION_INTERVAL_DEFAULT_S
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return CONSOLIDATION_INTERVAL_DEFAULT_S
    return value

# Fallback Spine kind keywords when a kind is not registered in a pack manifest
_FALLBACK_SPINE_KINDS: frozenset[str] = frozenset({
    "goal",
    "core:goal",
    "objective",
    "product",
    "offer",
    "service",
    "platform",
    "market",
    "segment",
    "icp",
    "persona",
    "customer",
    "customer_segment",
    "pain_point",
    "painpoint",
    "problem",
    "capability",
    "feature",
    "value_proposition",
    "valueproposition",
    "business_model",
    "strategy",
    "initiative",
    "channel",
    "competitor",
    "metric",
    "north_star",
})

_PRODUCT_LIKE = frozenset({
    "product",
    "offer",
    "service",
    "platform",
    "solution",
    "capability",
    "feature",
    "app",
})
_MARKET_LIKE = frozenset({
    "market",
    "segment",
    "icp",
    "persona",
    "customer",
    "customer_segment",
    "audience",
    "buyer",
})
_PAIN_OR_GOAL_LIKE = frozenset({
    "pain_point",
    "painpoint",
    "problem",
    "goal",
    "core:goal",
    "objective",
    "opportunity",
    "risk",
    "challenge",
})
_REALISATION_SRC_LIKE = frozenset({
    "feature",
    "capability",
    "initiative",
    "project",
    "epic",
    "component",
    "architecture",
})
_REALISATION_DST_LIKE = frozenset({
    "value_proposition",
    "valueproposition",
    "strategy",
    "requirement",
    "goal",
    "core:goal",
    "product",
})
_CONTAINER_LIKE = frozenset({
    "product",
    "platform",
    "system",
    "program",
    "market",
    "portfolio",
})
_PART_LIKE = frozenset({
    "feature",
    "component",
    "module",
    "segment",
    "capability",
    "subgoal",
})

_STOPWORDS: frozenset[str] = frozenset({
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "over",
    "under",
    "about",
    "above",
    "below",
    "are",
    "was",
    "were",
    "been",
    "have",
    "has",
    "had",
    "will",
    "would",
    "could",
    "should",
    "our",
    "their",
    "your",
    "its",
    "not",
    "but",
    "all",
    "any",
    "can",
    "more",
    "most",
    "new",
    "via",
    "per",
    "who",
    "how",
    "what",
    "when",
    "where",
    "why",
})

_TOKEN_RE = re.compile(r"[a-z0-9]+")


# ── Budget Dataclass ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ConsolidationBudget:
    """Strict per-cycle and monthly COGS/budget guardrails for consolidation."""

    max_nodes: int = DEFAULT_MAX_NODES
    max_proposals: int = 25
    max_clarify_items: int = 50
    max_tokens_per_cycle: int = 0
    monthly_cost_cap_usd: float = DEFAULT_MONTHLY_COST_CAP_USD
    cost_per_1k_tokens_usd: float = DEFAULT_COST_PER_1K_TOKENS_USD
    monthly_spend_usd: float = 0.0
    deterministic_only: bool = True
    max_reconciliation_points: int = DEFAULT_MAX_RECONCILIATION_POINTS
    max_reconciliation_pairs: int = DEFAULT_MAX_RECONCILIATION_PAIRS

    def __post_init__(self) -> None:
        if self.max_nodes < 0:
            raise ValueError("max_nodes must be >= 0")
        if self.max_reconciliation_points < 0:
            raise ValueError("max_reconciliation_points must be >= 0")
        if self.max_reconciliation_pairs < 0:
            raise ValueError("max_reconciliation_pairs must be >= 0")
        if self.max_proposals < 0:
            raise ValueError("max_proposals must be >= 0")
        if self.max_clarify_items < 0:
            raise ValueError("max_clarify_items must be >= 0")
        if self.max_tokens_per_cycle < 0:
            raise ValueError("max_tokens_per_cycle must be >= 0")
        if self.monthly_cost_cap_usd < 0.0:
            raise ValueError("monthly_cost_cap_usd must be >= 0.0")
        if self.monthly_spend_usd < 0.0:
            raise ValueError("monthly_spend_usd must be >= 0.0")

    @property
    def remaining_monthly_budget_usd(self) -> float:
        return max(0.0, round(self.monthly_cost_cap_usd - self.monthly_spend_usd, 6))

    def estimate_cost_usd(self, tokens: int) -> float:
        if tokens <= 0:
            return 0.0
        return round((tokens / 1000.0) * self.cost_per_1k_tokens_usd, 6)

    def can_spend_tokens(self, tokens: int, *, used_tokens: int = 0) -> bool:
        if tokens <= 0:
            return True
        if self.deterministic_only:
            return False
        if used_tokens + tokens > self.max_tokens_per_cycle:
            return False
        projected_cost = self.estimate_cost_usd(used_tokens + tokens)
        return (self.monthly_spend_usd + projected_cost) <= self.monthly_cost_cap_usd + 1e-9


# ── Helpers ──────────────────────────────────────────────────────────────────

def _now_utc(now: datetime | None = None) -> datetime:
    if now is not None:
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)  # noqa: UP017
    return datetime.now(timezone.utc)  # noqa: UP017


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    except Exception:
        return None


def _month_key(dt: datetime) -> str:
    return dt.strftime("%Y-%m")


def _read_monthly_spend_usd(proj: Any, now_dt: datetime) -> float:
    """Read the persisted current-month consolidation spend (0.0 when absent)."""
    rows = proj.g.ro_query(
        "MATCH (b:ConsolidationBudgetState {id: 'monthly'}) "
        "RETURN b.month, b.spendUsd LIMIT 1",
    ).result_set
    if not rows:
        return 0.0
    month, spend = rows[0][0], rows[0][1]
    if str(month or "") != _month_key(now_dt):
        return 0.0
    try:
        return max(0.0, float(spend or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _record_monthly_spend_usd(
    proj: Any,
    amount_usd: float,
    now_dt: datetime,
    *,
    prior_override: float | None = None,
) -> float:
    """Persist this month's cumulative spend; returns the new total.

    Always writes the month state (including a deterministic-only 0-token
    cycle) so the persisted guard and the pre-write cap check read the same
    source of truth across cycles.
    """
    month = _month_key(now_dt)
    prior = _read_monthly_spend_usd(proj, now_dt)
    if prior_override is not None:
        prior = max(prior, max(0.0, float(prior_override)))
    total = round(prior + max(0.0, float(amount_usd)), 6)
    _graph_query(
        proj.g,
        "MERGE (b:ConsolidationBudgetState {id: 'monthly'}) "
        "SET b.month = $month, b.spendUsd = $total, b.updatedAt = $now_iso",
        {"month": month, "total": total, "now_iso": now_dt.isoformat()},
    )
    return total


def _short_kind(kind: str | None) -> str:
    if not kind:
        return ""
    raw = str(kind).strip().lower()
    if ":" in raw:
        return raw.rsplit(":", 1)[-1]
    return raw


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) >= 3 and tok not in _STOPWORDS
    }


def _name_tokens(text: str) -> set[str]:
    if not text:
        return set()
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    union = len(a | b)
    return inter / union if union else 0.0


def _stable_clarify_id(kind: str, key: str) -> str:
    digest = hashlib.sha256(f"{kind}:{key}".encode()).hexdigest()[:16]
    return f"clarify__{kind}__{digest}"


def compute_voi(impact: float, confidence: float) -> float:
    """Value of Information = impact * uncertainty, bounded in [0.0, 1.0]."""
    clamped_impact = max(0.0, min(1.0, float(impact)))
    clamped_conf = max(0.0, min(1.0, float(confidence)))
    uncertainty = max(0.05, min(1.0, 1.0 - clamped_conf))
    return round(clamped_impact * uncertainty, 4)


def _is_id_admitted(node_id: str, *, visibility: Any = None) -> bool:
    """Fail-closed visibility check compatible with both ReadVisibilityPolicy and EP scope."""
    if not node_id:
        return False
    if visibility is not None:
        from .sense_making import _admit_node

        if not _admit_node(visibility, node_id):
            return False
    scope = current_ep_visibility_scope()
    return not (scope is not None and not is_id_visible(node_id, scope))


_PAYLOAD_ID_KEYS: tuple[str, ...] = (
    "candidate_id",
    "survivor_id",
    "from_id",
    "to_id",
    "claim_id",
    "target_id",
    "claim_a_id",
    "claim_b_id",
)

#: A ``resolving`` claim on a Clarify ``entity_hold`` older than this is treated
#: as stale and reclaimed/re-openable so a crashed worker cannot strand it (#17488).
RESOLVING_LEASE_SECONDS = 300


def _stale_resolving_before(ref_now: datetime) -> str:
    return (ref_now - timedelta(seconds=RESOLVING_LEASE_SECONDS)).isoformat()


def _is_clarify_item_visible(item: Mapping[str, Any], *, visibility: Any = None) -> bool:
    """Return True iff EVERY entity_id, source_id, and payload target ID on the
    Clarify item is caller-visible (failing closed if no references exist under
    an active visibility scope)."""
    if visibility is None and current_ep_visibility_scope() is None:
        return True
    refs: list[str] = []
    for eid in item.get("entity_ids") or ():
        if isinstance(eid, str) and eid:
            refs.append(eid)
    for sid in item.get("source_ids") or ():
        if isinstance(sid, str) and sid:
            refs.append(sid)
    payload = item.get("payload")
    if isinstance(payload, Mapping):
        for key in _PAYLOAD_ID_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val:
                refs.append(val)
        # #17488: candidate ids may live only in the nested candidate list.
        for cand in payload.get("candidates") or ():
            if isinstance(cand, Mapping):
                cid = cand.get("id")
                if isinstance(cid, str) and cid:
                    refs.append(cid)
    if not refs:
        # Fail closed: a ref-less item states withheld source content (mention,
        # quote, session) with no node the visibility policy can check.
        return False
    return all(_is_id_admitted(rid, visibility=visibility) for rid in refs)


def _parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except Exception:
            pass
    return []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


_ALTITUDE_PRESETS = frozenset({"spine", "execution", "ops"})


def _preset_altitude(props: Mapping[str, Any]) -> str | None:
    preset = props.get("altitude")
    if isinstance(preset, str):
        normalized = preset.strip().lower()
        if normalized in _ALTITUDE_PRESETS:
            return normalized
    return None


def _raw_altitude_kind(props: Mapping[str, Any]) -> str:
    return str(
        props.get("objectKind")
        or props.get("subjectKind")
        or props.get("pointKind")
        or ""
    )


def _needs_kind_taxonomy(props: Mapping[str, Any]) -> bool:
    return _preset_altitude(props) is None and bool(_raw_altitude_kind(props))


def _resolve_altitude(
    props: Mapping[str, Any],
    *,
    reg: Any = None,
    proj: Any = None,
    caches: tuple[Any, ...] | None = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> str | None:
    preset = _preset_altitude(props)
    if preset is not None:
        return preset
    raw_kind = _raw_altitude_kind(props)
    if raw_kind:
        from .sense_making import resolve_kind_altitude

        resolved = resolve_kind_altitude(
            raw_kind,
            registry=reg,
            proj=proj,
            caches=caches,
            meta_cache=meta_cache,
        )
        if resolved:
            return resolved
        sk = _short_kind(raw_kind)
        if raw_kind.strip().lower() in _FALLBACK_SPINE_KINDS or sk in _FALLBACK_SPINE_KINDS:
            return "spine"
    return None


def _select_spine_bridge_predicate(
    src_kind: str, dst_kind: str
) -> tuple[str, bool]:
    """Choose one of the 5 canonical Spine bridges and whether direction is (src->dst).

    Returns ``(predicate, forward)`` where ``forward=False`` means flip to ``(dst->src)``.
    """
    sk = _short_kind(src_kind)
    dk = _short_kind(dst_kind)

    if sk in _PRODUCT_LIKE and dk in _MARKET_LIKE:
        return "serves", True
    if dk in _PRODUCT_LIKE and sk in _MARKET_LIKE:
        return "serves", False

    if sk in _PRODUCT_LIKE and dk in _PAIN_OR_GOAL_LIKE:
        return "addresses", True
    if dk in _PRODUCT_LIKE and sk in _PAIN_OR_GOAL_LIKE:
        return "addresses", False

    if sk in _REALISATION_SRC_LIKE and dk in _REALISATION_DST_LIKE:
        return "realises", True
    if dk in _REALISATION_SRC_LIKE and sk in _REALISATION_DST_LIKE:
        return "realises", False

    if sk in _CONTAINER_LIKE and dk in _PART_LIKE:
        return "hasPart", True
    if dk in _CONTAINER_LIKE and sk in _PART_LIKE:
        return "hasPart", False

    if sk in _PAIN_OR_GOAL_LIKE and dk not in _PAIN_OR_GOAL_LIKE:
        return "addresses", False
    if dk in _PAIN_OR_GOAL_LIKE and sk not in _PAIN_OR_GOAL_LIKE:
        return "addresses", True

    return "dependsOn", True


# ── Agent Source Provenance ──────────────────────────────────────────────────

def _restore_consolidation_source(sdk: Any, expected: str | None = None) -> str | None:
    """Prefer the journaled identity even if the first registration was cache-denied."""
    from .allowance_gate import has_cache_fold_denial
    from .projection import _replay_write_scope

    proj = sdk._get_proj()
    source = sdk._lookup_source_by_url_in_record(CONSOLIDATION_AGENT_SOURCE_URL)
    if source and (expected is None or source.get("id") == expected):
        sid = source["id"]
        if not has_cache_fold_denial() and not proj.g.ro_query(
            "MATCH (s:Source {id:$sid}) RETURN s.id", params={"sid": sid},
        ).result_set:
            with _replay_write_scope():
                proj._upsert_source(source)
        return sid
    return None


def ensure_consolidation_source(sdk: Any) -> str:
    """Register or retrieve the consolidation worker's agent ``:Source`` (T4 / agentSession)."""
    restored = _restore_consolidation_source(sdk)
    if restored:
        return restored
    res = sdk.register_source(
        CONSOLIDATION_AGENT_SOURCE_URL,
        CONSOLIDATION_AGENT_SOURCE_KIND,
        tier=CONSOLIDATION_AGENT_SOURCE_TIER,
        name=CONSOLIDATION_AGENT_SOURCE_NAME,
    )
    if isinstance(res, Mapping):
        node = res.get("node") if isinstance(res.get("node"), Mapping) else res
        sid = node.get("id") or res.get("id") or res.get("source_id")
        if isinstance(sid, str) and sid:
            return sid
    proj = sdk._get_proj()
    rows = proj.g.ro_query(
        "MATCH (s:Source) WHERE s.url = $url RETURN s.id LIMIT 1",
        params={"url": CONSOLIDATION_AGENT_SOURCE_URL},
    ).result_set
    if rows and rows[0][0]:
        return str(rows[0][0])
    raise RuntimeError("Failed to register consolidation agent :Source")


_ALLOWED_CITE_LABELS = frozenset({"Object", "Subject", "Point", "Event"})


def _cite_agent_source(
    sdk: Any,
    node_id: str,
    agent_source_id: str,
    *,
    edge_type: str = "references",
    node_label: str = "Object",
    effect: tuple[str, dict[str, str]] | None = None,
) -> None:
    """Ensure a provenance edge ``(node)-[:references|extractedFrom]->(agent_source)`` exists."""
    proj = sdk._get_proj()
    rel = "extractedFrom" if edge_type == "extractedFrom" else "references"
    label = node_label if node_label in _ALLOWED_CITE_LABELS else "Object"
    guard = ""
    params = {"nid": node_id, "sid": agent_source_id}
    if effect:
        guard, bindings = effect
        params.update(bindings)
    _graph_query(
        proj.g,
        guard + f"MATCH (n:{label}), (s:Source) "
        f"WHERE n.id = $nid AND s.id = $sid "
        f"MERGE (n)-[r:{rel}]->(s) "
        f"SET r.consolidatedBy = 'memory_consolidation'",
        params,
    )


def _outcome(receipts: list[dict[str, Any]], *, planned: int = 0) -> dict[str, Any]:
    failed = [r for r in receipts if r.get("write_error")]
    return {
        "status": "incomplete" if failed else "complete",
        "receipts": receipts,
        "proposals_written": planned + sum(r["committed"] and not r.get("recovered") for r in receipts),
        "proposals_cited": sum(bool(r.get("cited")) for r in receipts),
        "proposal_write_failures": len(failed),
        "nand_write_failures": sum(r.get("relation") == "refutes" for r in failed),
    }


def _creation_store(sdk: Any, *, operator: str = "", batch: str = "") -> str | None:
    """Absence from a current view cannot distinguish a refused append from deletion."""
    scope = sdk._pg_record_scope()
    kind = "OperatorAdded" if operator else "DirectEdgeCreated"
    if scope is not None:
        org, graph = scope
        identity = "payload->'point'->>'id'" if operator else "payload->>'batch_id'"
        with sdk._scoped_pg_record(org) as (_, cur):
            cur.execute(
                "SELECT 1 FROM public.journal_event WHERE org_id=%s AND graph_id=%s "
                f"AND event_type=%s AND {identity}=%s LIMIT 1", (org, graph, kind, operator or batch),
            )
            if cur.fetchone():
                return "pg"
    state = sdk._journal_live_state()
    if state is None:
        # Unmeasured is not absence: the effect may be in the journal.
        raise RuntimeError("record cut-over state unmeasured")
    if not state:
        # A frozen cut-over journal prefix is a historical view, not the record.
        return None
    for line in sdk._iter_journal_lines():
        if kind.encode() in line:
            try:
                event = json.loads(line)
            except Exception:
                # A torn trailing append is expected after a crash.
                continue
            if not isinstance(event, dict):
                continue
            point = event.get("point")
            key = (point.get("id") if isinstance(point, dict) else None) if operator else event.get("batch_id")
            if event.get("type") == kind and key == (operator or batch):
                return "journal"
    return None


def _journal_point_removed(sdk: Any, oid: str) -> bool:
    """Whether the journal's newest lifecycle record for *oid* is a removal."""
    removed = False
    needle = oid.encode()
    for line in sdk._iter_journal_lines():
        if needle not in line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        etype = event.get("type")
        if etype in ("PointAdded", "OperatorAdded", "PointPromoted", "OperatorPromoted"):
            point = event.get("point")
            if isinstance(point, dict) and point.get("id") == oid:
                removed = False
        elif etype == "EntityMutated" and event.get("id") == oid:
            if (event.get("op") == "delete" and event.get("cache_tier") != "record_only"
                    and (event.get("label") or event.get("entity_label")) in (None, "Point")):
                removed = True
        elif etype in ("PointRetracted", "PointSuperseded", "PointInvalidated"):
            if event.get("id") == oid:
                removed = True
        elif etype == "PointsMerged":
            point = event.get("point")
            ids = point.get("merge_ids") if isinstance(point, dict) else None
            if ids is None:
                ids = event.get("merge_ids")
            if isinstance(ids, str):
                ids = [ids]
            if isinstance(ids, (list, tuple, set)) and oid in ids:
                removed = True
    return removed


def _direct_journal_found(sdk: Any, src: str, dst: str, rel: str, batch: str) -> bool | None:
    """The journal's verdict for one direct-edge attempt, tombstones included."""
    found = None
    seen_attempt = False
    for line in sdk._iter_journal_lines():
        if b"DirectEdge" not in line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            # A torn trailing append is expected after a crash.
            continue
        if not isinstance(event, dict):
            continue
        if (event.get("src"), event.get("tgt"), event.get("edge_type")) != (src, dst, rel):
            continue
        etype = event.get("type")
        if etype == "DirectEdgeDeleted":
            # A tombstone predating this creation leaves the record empty.
            # A deletion of this attempt must never be repaired as a failed append.
            found = False if seen_attempt else None
            continue
        if etype != "DirectEdgeCreated":
            continue
        event_batch = event.get("batch_id")
        if event_batch == batch:
            found = True
            seen_attempt = True
        elif event_batch is None and found is True:
            # A batchless repeat of the same edge does not replace its identity.
            continue
        else:
            found = False
    return found


def _operator_record_matches(sdk: Any, oid: str, mechanism: str, inputs: list[str]) -> bool:
    """A subscription GraphEvent can precede a refused append. Read the current record."""
    from .live import is_terminal_status

    if sdk._pg_record_scope() is not None:
        live_state = sdk._journal_live_state()
        if live_state is None:
            raise RuntimeError("record cut-over state unmeasured")
        if live_state and _journal_point_removed(sdk, oid):
            # A deletion can commit to the journal while its PG projection lags;
            # the newer durable event outranks the stale row.
            return False
        record = sdk._lookup_nodes_in_record([oid], labels=("Point",))
        props = record[oid][1] if oid in record else {}
        slots = sdk._committed_operator_inputs_batch(
            sdk._get_proj(), [oid], mechanism, authoritative=True,
        ).get(oid)
    else:
        snapshot = sdk._journal_truth_snapshot()
        props = snapshot["typed_nodes"].get(("Point", oid), {})
        indexed = sorted((e["idx"], e["tgt"]) for e in snapshot["edges"]
                         if e["src_label"] == "Point" and e["src"] == oid and e["rel"] == mechanism)
        if indexed != list(enumerate(inputs)):
            return False
        slots = inputs
    return bool(props.get("is_operator") and slots == inputs and not is_terminal_status(
        props.get("status"), props.get("outdated", False),
        is_closed=props.get("isClosed"), stage_slot=props.get("pipelineSlot"),
    ))


def _operator_journal_pending(sdk: Any, oid: str) -> bool:
    """A journaled operator whose PostgreSQL projection has not converged yet."""
    live_state = sdk._journal_live_state()
    if live_state is None:
        raise RuntimeError("record cut-over state unmeasured")
    if not live_state:
        return False
    from .live import is_terminal_status

    journal_point = sdk._journal_truth_snapshot()["typed_nodes"].get(("Point", oid))
    return isinstance(journal_point, dict) and not is_terminal_status(
        journal_point.get("status"), journal_point.get("outdated", False),
        is_closed=journal_point.get("isClosed"),
        stage_slot=journal_point.get("pipelineSlot"))


def _operator_ready(sdk: Any, point: dict[str, Any], receipt: dict[str, Any]) -> None:
    """Resume the SDK's record-first write without allocating a second operator."""
    from .allowance_gate import has_cache_fold_denial
    from .ep import MECHANISM_REL_TYPES
    from .projection import _replay_write_scope

    proj = sdk._get_proj()
    oid = receipt["operator_id"] = point["id"]
    inputs = point["operator"]["inputs"]
    mechanism = MECHANISM_REL_TYPES[point["operator"]["op_type"]]

    def slots() -> list[Any]:
        return proj.g.ro_query(
            "MATCH (op:Point {id:$id}) OPTIONAL MATCH (op)-[r:IMPL|NAND]->(n) "
            "RETURN op.id, r.idx, n.id ORDER BY r.idx", params={"id": oid},
        ).result_set

    record_configured = bool(sdk._event_log_path or sdk._pg_record_scope() is not None)
    try:
        rows = slots()
    except Exception as exc:
        # A lost projection read must not turn a record-committed operator into
        # a zero-write failure.
        if record_configured and (
            _operator_record_matches(sdk, oid, mechanism, inputs)
            or (sdk._pg_record_scope() is not None and _operator_journal_pending(sdk, oid))
        ):
            receipt["committed"] = True
        raise RuntimeError("operator projection unreadable") from exc
    if record_configured:
        if not _operator_record_matches(sdk, oid, mechanism, inputs):
            # The append can succeed before the PostgreSQL projection fails.
            # Keep its citation obligation until replay converges.
            if sdk._pg_record_scope() is not None and _operator_journal_pending(sdk, oid):
                receipt["committed"] = True
                raise RuntimeError("operator record projection pending")
            return
    elif not rows:
        return
    receipt["committed"] = True
    expected = [[oid, idx, nid] for idx, nid in enumerate(inputs)]
    if rows == expected:
        return
    if not receipt["recovered"] or has_cache_fold_denial():
        raise RuntimeError("operator projection pending")
    # The replay writer can synthesize stubs. Never do so for deleted endpoints.
    live = proj.g.ro_query(
        "MATCH (n) WHERE n.id IN $ids AND " + _terminal_excluded("n.status") +
        " RETURN DISTINCT n.id", params={"ids": inputs},
    ).result_set
    if {row[0] for row in live} != set(inputs):
        raise RuntimeError("operator endpoints changed")
    with _replay_write_scope():
        if not rows:
            proj._upsert_point_props(point)
        proj._create_edges(point)
    sdk._mark_dirty(inputs)
    sdk._get_ep().invalidate_messages(inputs)
    if slots() != expected:
        raise RuntimeError("operator projection incomplete")


def _direct_record_committed(
    sdk: Any, data: dict[str, Any], receipt: dict[str, Any] | None = None,
) -> bool | None:
    """Match an exact worker attempt, never just a human edge on the same pair."""
    src, dst, rel = data["from_id"], data["to_id"], data["edge_type"]
    batch = data["direct"]["batch_id"] if "direct" in data else data["attempt"]
    src_label, tgt_label = data.get("src_label", "Object"), data.get("tgt_label", "Object")
    scope = sdk._pg_record_scope()
    if scope is not None:
        org, graph = scope
        with sdk._scoped_pg_record(org) as (_, cur):
            cur.execute(
                "SELECT batch_id FROM public.relation WHERE org_id=%s AND graph_id=%s "
                "AND src_label=%s AND tgt_label=%s AND src_key=%s AND tgt_key=%s AND rel_type=%s",
                (org, graph, src_label, tgt_label, src, dst, rel),
            )
            row = cur.fetchone()
            if row:
                if not bool(row[0] == batch):
                    return False
                # A deletion can commit to the journal while its PG projection lags.
                live_state = sdk._journal_live_state()
                if live_state is None:
                    raise RuntimeError("record cut-over state unmeasured")
                return not (
                    live_state
                    and _direct_journal_found(sdk, src, dst, rel, batch) is False
                )
        store = _creation_store(sdk, batch=batch)
        if store == "journal":
            # A deletion of this attempt outranks its journaled creation.
            if _direct_journal_found(sdk, src, dst, rel, batch) is False:
                return False
            # Replay still owes the creation. Neither re-emit nor discard it.
            if receipt is not None:
                receipt["committed"] = True
            raise RuntimeError("direct record projection pending")
        return False if store == "pg" else None
    state = sdk._journal_live_state()
    if state is None:
        raise RuntimeError("record cut-over state unmeasured")
    return _direct_journal_found(sdk, src, dst, rel, batch) if state else None


def _direct_ready(sdk: Any, data: dict[str, Any], receipt: dict[str, Any]) -> None:
    from .allowance_gate import has_cache_fold_denial
    from .projection import _replay_write_scope

    proj = sdk._get_proj()
    attrs = data["direct"]
    rel = data["edge_type"]
    if rel not in ("IMPL", "NAND"):
        raise ValueError("unexpected direct mechanism")
    params = {"src": data["from_id"], "dst": data["to_id"]}
    pattern = f"(a:Object {{id:$src}})-[r:{rel}]->(b:Object {{id:$dst}})"
    record_configured = bool(sdk._event_log_path or sdk._pg_record_scope() is not None)
    try:
        rows = proj.g.ro_query(f"MATCH {pattern} RETURN r.batch_id", params=params).result_set
    except Exception as exc:
        # A lost projection read must not turn a record-committed edge into a
        # zero-write failure.
        if record_configured and _direct_record_committed(sdk, data, receipt):
            receipt["committed"] = True
        raise RuntimeError("direct edge projection unreadable") from exc
    if record_configured:
        if not _direct_record_committed(sdk, data, receipt):
            return
    elif not rows:
        return
    if rows:
        receipt["committed"] = rows == [[attrs["batch_id"]]]
        return
    receipt["committed"] = True
    if not receipt["recovered"] or has_cache_fold_denial():
        raise RuntimeError("direct edge projection pending")
    label = attrs.get("label")
    if label:
        # #11656: replay classifies the kind pair without refusing the
        # committed effect it is recovering.
        from .kind_pair_binding import enforce_kind_pair

        kinds = sdk._endpoint_kind_map([data["from_id"], data["to_id"]])
        from_label, from_kind = kinds.get(data["from_id"], (None, None))
        to_label, to_kind = kinds.get(data["to_id"], (None, None))
        ns_fn = getattr(proj, "get_installed_pack_namespaces", None)
        enforce_kind_pair(
            predicate=label,
            from_kind=from_kind,
            to_kind=to_kind,
            from_label=from_label,
            to_label=to_label,
            bound_ns=ns_fn() if callable(ns_fn) else None,
            direction=attrs.get("direction"),
            replay=True,
            surface="direct_edge.replay",
        )
    with _replay_write_scope():
        result = _graph_query(
            proj.g,
            "MATCH (a:Object {id:$src}), (b:Object {id:$dst}) "
            f"MERGE (a)-[r:{rel}]->(b) ON CREATE SET r.batch_id = $batch "
            "WITH r WHERE r.batch_id = $batch SET r += $attrs RETURN r.batch_id",
            {**params, "attrs": attrs, "batch": attrs["batch_id"]},
        )
    if not result.result_set:
        raise RuntimeError("direct edge projection incomplete")
    sdk._mark_dirty(list(params.values()))
    sdk._get_ep().invalidate_messages(list(params.values()))


def _effect_guard(data: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Match the original effect in the same statement as the citation or acceptance."""
    params = {"src": data["from_id"], "dst": data["to_id"]}
    if "point" in data:
        from .ep import MECHANISM_REL_TYPES

        point = data["point"]
        params.update(oid=point["id"], rel=MECHANISM_REL_TYPES[point["operator"]["op_type"]])
        return (
            "MATCH (op:Point {id:$oid})-[lhs]->(origin {id:$src}), (op)-[rhs]->(target {id:$dst}) "
            "WHERE type(lhs)=$rel AND type(rhs)=$rel AND lhs.idx=0 AND rhs.idx=1 ", params,
        )
    batch = data["direct"]["batch_id"] if "direct" in data else data["attempt"]
    params.update(rel=data["edge_type"], batch=batch)
    return (
        "MATCH (origin {id:$src})-[created]->(target {id:$dst}) "
        "WHERE type(created)=$rel AND created.batch_id=$batch ", params,
    )


def _finish_link(sdk: Any, data: dict[str, Any], receipt: dict[str, Any]) -> None:
    from .allowance_gate import has_cache_fold_denial

    proj = sdk._get_proj()
    effect = _effect_guard(data)
    if "point" in data:
        _operator_ready(sdk, data["point"], receipt)
    elif "direct" in data:
        _direct_ready(sdk, data, receipt)
    else:
        # ON CREATE stamps only the edge we minted. A replacement, even on
        # the very same endpoints, cannot inherit a pending citation.
        record_configured = bool(sdk._event_log_path or sdk._pg_record_scope() is not None)
        if not data.get("attempt"):
            receipt["discard"] = not data["item_id"]
            raise RuntimeError("structural edge removed or replaced")
        try:
            present = bool(proj.g.ro_query(
                effect[0] + "RETURN origin.id", params=effect[1]).result_set)
        except Exception as exc:
            # A lost projection read must not turn a record-committed edge into
            # a zero-write failure.
            if record_configured and _direct_record_committed(sdk, data, receipt):
                receipt["committed"] = True
            raise RuntimeError("structural edge unreadable") from exc
        if not present:
            receipt["discard"] = not data["item_id"]
            raise RuntimeError("structural edge removed or replaced")
        if record_configured:
            recorded = _direct_record_committed(sdk, data, receipt)
            if recorded is None and receipt["recovered"] and not has_cache_fold_denial():
                sdk._record_structural_edge({
                    "src": data["from_id"], "tgt": data["to_id"], "edge_type": data["edge_type"],
                    "src_label": data["src_label"], "tgt_label": data["tgt_label"], "batch_id": data["attempt"],
                })
                recorded = _direct_record_committed(sdk, data, receipt)
            if not recorded:
                if recorded is False:
                    receipt["discard"] = not data["item_id"]
                raise RuntimeError("structural record pending")
        receipt["committed"] = True
    if not receipt["committed"]:
        receipt["discard"] = not (data["item_id"] and receipt["recovered"])
        receipt.setdefault("write_error", "uncommitted link")
        return
    if receipt.get("write_error"):
        return
    ids = [data["from_id"]]
    if data["relation"] == "refutes":
        ids.extend([data["to_id"], receipt["operator_id"]])
    sid = data["source_id"]
    if (receipt["recovered"] and not proj.g.ro_query(
        "MATCH (s:Source {id:$sid}) RETURN s.id", params={"sid": sid},
    ).result_set and (has_cache_fold_denial() or _restore_consolidation_source(sdk, sid) != sid)):
        raise RuntimeError("consolidation source projection pending")

    def cited_ids() -> set[str]:
        return {row[0] for row in proj.g.ro_query(
            "MATCH (n)-[:references]->(s:Source {id:$sid}) WHERE n.id IN $ids RETURN DISTINCT n.id",
            params={"ids": ids, "sid": sid},
        ).result_set}

    present = cited_ids()
    try:
        for nid in ids:
            if nid not in present:
                if has_cache_fold_denial():
                    raise RuntimeError("citation projection pending")
                _cite_agent_source(sdk, nid, sid, node_label=data["label"], effect=effect)
    finally:
        receipt["citations_completed"] = len(cited_ids())
        receipt["cited"] = receipt["citations_completed"] == len(ids)
    if not receipt["cited"]:
        raise RuntimeError("citation did not land")
    if data["item_id"]:
        receipt["_effect"] = effect
    else:
        receipt["discard"] = True


def _record_has_link(sdk: Any, relation: str, src: str, dst: str, label: str) -> bool:
    """Check the record even if a crash preceded the cache-skipped flag."""
    if relation != "refutes" and sdk._has_edge_in_record(src, dst, relation, force=True):
        return True
    if label != "Object" and relation != "refutes":
        return False
    # A one-way operator prices source-to-target pairs, never two siblings.
    # Use the SDK's full slot and terminal-state readers on both backends.
    operators, direct = sdk._mechanism_population_in_record({src, dst}, force=True)
    pair = frozenset((src, dst))
    return any(pair in pairs and (relation != "refutes" or mechanism == "NAND")
               for mechanism, pairs in operators.values()) or any(
        {a, b} == pair and (relation != "refutes" or rel == "NAND") for a, b, rel in direct
    )


def _reserve_link_record(
    sdk: Any, lease: dict[str, str], locks: ExitStack, claim: ExitStack,
) -> bool:
    """Serialize takeover with the actual append, even if a writer is suspended."""
    scope = sdk._pg_record_scope()
    if scope is not None:
        from .record_projection import scope_connection
        from .record_writer import _use_analytic_pre_replay_guard, record_owns_position

        org, graph = scope
        coordinate = json.dumps([org, graph, lease["key"]])

        def reserve(cur: Any) -> None:
            cur.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (coordinate,))
            if not cur.fetchone()[0]:
                raise RuntimeError("link write in progress")

        def fence(target: Any, org_id: str, graph_id: str, records: Any) -> None:
            if (org_id, graph_id) != scope:
                raise RuntimeError("link tenant changed")
            # The lock must last until the writer commits, not merely until
            # the last preflight read. An expired writer cannot reacquire it
            # and append against a replacement's checkpoint.
            with target.cursor() as cur:
                reserve(cur)
            if not sdk._get_proj().g.ro_query(
                "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) RETURN w.id", params=lease,
            ).result_set:
                raise RuntimeError("link reservation lost")

        conn = claim.enter_context(sdk._open_pg_record())
        claim.callback(conn.rollback)
        with scope_connection(conn, org) as cur:
            reserve(cur)
        locks.enter_context(_use_analytic_pre_replay_guard(fence))
        if record_owns_position(tenant=scope):
            return False
    if sdk._event_log_path:
        from pathlib import Path

        from .log import fcntl

        if fcntl is not None:
            # EventLog itself locks the journal inode during append. Use a
            # separate lock for the surrounding read/append/recovery sequence.
            path = Path(sdk._event_log_path).resolve()
            handle = locks.enter_context(path.with_name(path.name + ".consolidation.lock").open("a"))
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return scope is None
    return False


def _claim_transfer(sdk: Any, lease: dict[str, str], locks: ExitStack) -> list[Any]:
    """Serialize graph takeover with the record transaction and any file append."""
    with ExitStack() as claim:
        locked = _reserve_link_record(sdk, lease, locks, claim)
        rows = _graph_query(
            sdk._get_proj().g,
            "MERGE (w:ConsolidationWatermark {id:$key}) WITH w "
            "WHERE $locked OR w.owner IS NULL OR w.expiresAt < timestamp() "
            "SET w.owner=$owner, w.expiresAt=timestamp()+300000 RETURN w.progressJson, w.confirmed",
            {**lease, "locked": locked},
        ).result_set
        if not rows:
            raise RuntimeError("transfer in progress")
        return rows


def _release_transfer(
    proj: Any, lease: dict[str, str], receipt: dict[str, Any], discard: bool,
) -> None:
    """A lost acknowledgement cannot erase the effect or release a successor."""
    match = "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
    release = ("DELETE w" if discard else
               "SET w.confirmed=coalesce(w.confirmed,false) OR $committed, "
               "w.recoveryAttempts=coalesce(w.recoveryAttempts, 0) + 1, "
               "w.lastAttemptAt=timestamp() "
               "REMOVE w.owner, w.expiresAt WITH w WHERE w.progressJson IS NULL DELETE w")
    params = {**lease, "committed": receipt.get("committed", False)}
    try:
        _graph_query(proj.g, match + release, params)
    except Exception as exc:
        receipt.setdefault("write_error", type(exc).__name__)
        try:
            if proj.g.ro_query(match + "RETURN w.id", params=lease).result_set:
                _graph_query(proj.g, match + release, params)
        except Exception:
            receipt["release_pending"] = True


def _intent_absent(sdk: Any, data: dict[str, Any]) -> bool:
    """Only a record-first intent with neither effect can be safely restarted."""
    proj = sdk._get_proj()
    if "point" in data:
        oid = data["point"]["id"]
        return not _creation_store(sdk, operator=oid) and not proj.g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.id", params={"oid": oid},
        ).result_set
    if "direct" in data:
        return _direct_record_committed(sdk, data) is None and not sdk._probe_direct_edge_exists(
            proj, "Object", "Object", data["edge_type"], data["from_id"], data["to_id"],
        )
    return False


def _write_link(
    sdk: Any, relation: str, src: str, dst: str, label: str, source_id: str | None,
    *, item_id: str = "", recover: bool = False,
    contended_out: list[bool] | None = None,
) -> dict[str, Any]:
    """Keep an effect-specific receipt until citation (and any approval) completes."""
    from .projection.edges import _link_checkpoint, _LinkCheckpoint

    proj = sdk._get_proj()
    pair = sorted([src, dst]) if relation == "refutes" else [src, dst]
    key = "citation:" + hashlib.sha256(json.dumps([relation, *pair]).encode()).hexdigest()
    owner = uuid4().hex
    lease = {"key": key, "owner": owner}
    receipt: dict[str, Any] = {
        "relation": relation, "from_id": src, "to_id": dst, "source_id": source_id,
        "committed": False, "cited": False, "citations_completed": 0, "recovered": False,
    }

    locks = ExitStack()
    acquired = False
    data: dict[str, Any] = {}
    try:
        rows = _claim_transfer(sdk, lease, locks)
        acquired = True
        data = json.loads(rows[0][0]) if rows[0][0] else {}
        if data:
            if data["item_id"] != item_id:
                if item_id or _clarify_item_open(proj, data["item_id"]):
                    raise RuntimeError("link awaiting separate approval")
                # A dismissed or muted approval item can never complete: release
                # its intent instead of wedging the pair as pending forever.
                if _intent_absent(sdk, data):
                    _graph_query(proj.g, "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
                                 "REMOVE w.progressJson, w.attempt", lease)
                    data = {}
                else:
                    data["item_id"] = ""
            # An abandoned intent can precede the append. Revalidate after
            # acquisition, without treating a previously confirmed deletion as new.
            if item_id and not rows[0][1] and _intent_absent(sdk, data):
                _graph_query(proj.g, "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
                             "REMOVE w.progressJson, w.attempt", lease)
                data = {}
        if data:
            receipt["recovered"] = True
            receipt["source_id"] = data["source_id"]
        elif not recover:
            if _record_has_link(sdk, relation, src, dst, label):
                raise ValueError("link already recorded")
            if relation == "refutes" and _load_existing_nand_pairs(proj, [src, dst]):
                raise ValueError("existing conflict")
            if label == "Object" and _operator_object_bridges(proj, {src, dst}):
                raise ValueError("existing bridge")
            receipt["source_id"] = source_id or ensure_consolidation_source(sdk)
            checkpoint = _LinkCheckpoint(proj, key, owner, {
                "attempt": owner,
                "relation": relation, "from_id": src, "to_id": dst, "label": label,
                "source_id": receipt["source_id"], "item_id": item_id,
            })
            token = _link_checkpoint.set(checkpoint)
            try:
                result = sdk.link_entities(relation, src, dst)
                if item_id:
                    receipt["result"] = result
            except Exception as exc:
                receipt["write_error"] = type(exc).__name__
            finally:
                _link_checkpoint.reset(token)
            try:
                rows = proj.g.ro_query(
                    "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) RETURN w.progressJson",
                    params=lease,
                ).result_set
                data = json.loads(rows[0][0]) if rows and rows[0][0] else {}
            except Exception as exc:
                # The in-flight intent identifies the effect. Its normal
                # record and projection checks still have to prove commitment.
                receipt["write_error"] = type(exc).__name__
                data = checkpoint.data
            if not data:
                receipt["discard"] = True
                receipt.setdefault("write_error", "link refused or already present")
        if data:
            _finish_link(sdk, data, receipt)
            if item_id:
                receipt["key"] = key
                receipt["attempt"] = data.get("attempt")
                if receipt.get("operator_id") and not (
                    isinstance(receipt.get("result"), Mapping)
                    and receipt["result"].get("is_operator")
                    and receipt["result"].get("id") == receipt["operator_id"]
                ):
                    receipt["result"] = {"id": receipt["operator_id"], "is_operator": True}
    except Exception as exc:
        receipt.setdefault("write_error", str(exc) or type(exc).__name__)
        if not acquired and contended_out is not None and (
            isinstance(exc, BlockingIOError)
            or (
                isinstance(exc, RuntimeError)
                and str(exc) in {"transfer in progress", "link write in progress"}
            )
        ):
            contended_out.append(True)
    finally:
        with locks:
            if acquired:
                discard = receipt.pop("discard", False)
                _release_transfer(proj, lease, receipt, discard)
            elif recover and receipt.get("write_error"):
                with suppress(Exception):
                    _graph_query(
                        proj.g,
                        "MATCH (w:ConsolidationWatermark {id:$key}) "
                        "WHERE (w.owner IS NULL OR w.expiresAt < timestamp()) "
                        "AND w.progressJson IS NOT NULL "
                        "SET w.recoveryAttempts=coalesce(w.recoveryAttempts, 0) + 1, "
                        "w.lastAttemptAt=timestamp()",
                        {"key": key},
                    )
    return receipt


def _clarify_item_open(proj: Any, item_id: str) -> bool:
    """Whether the approval item that owns a pending intent is still open."""
    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify {id:$cid}) RETURN coalesce(c.status, 'open')",
        params={"cid": item_id},
    ).result_set
    return bool(rows) and rows[0][0] == "open"


def _recover_links(
    sdk: Any, limit: int, *, contended_out: list[bool] | None = None,
) -> list[dict[str, Any]]:
    proj = sdk._get_proj()
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark) WHERE w.id STARTS WITH 'citation:' "
        "AND w.progressJson IS NOT NULL RETURN w.progressJson "
        "ORDER BY CASE WHEN w.owner IS NOT NULL AND w.expiresAt >= timestamp() THEN 1 ELSE 0 END ASC, "
        "coalesce(w.recoveryAttempts, 0) ASC, coalesce(w.lastAttemptAt, 0) ASC, w.id ASC"
    ).result_set
    # Approvals must pass through visibility and authorization again.
    pending: list[dict[str, Any]] = []
    for (raw,) in rows:
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        if not isinstance(entry, dict) or not entry.get("relation"):
            continue
        if entry.get("item_id") and _clarify_item_open(proj, entry["item_id"]):
            continue
        pending.append(entry)
    return [_write_link(sdk, d["relation"], d["from_id"], d["to_id"], d["label"],
                        d["source_id"], recover=True, contended_out=contended_out)
            for d in pending[:limit]]


# ── Connectedness Metric (Eval Track 5) ──────────────────────────────────────

def _operator_object_bridges(
    proj: Any, obj_ids: set[str],
) -> list[tuple[str, str, str]]:
    """Return unique ``(a_id, b_id, op_id)`` Object↔Object pairs priced by live operators.

    Reconstructs ALL indexed operator endpoints (not just ``:Object`` ends) and
    delegates to :func:`tortoise.sdk._operator_slots_to_priced` /
    ``TortoiseEP._factor_pairs`` so one-way stars never invent sibling edges,
    mutual operators retain cliques, and :func:`tortoise.live._terminal_excluded`
    excludes legacy ``outdated=true`` operators alongside terminal statuses.
    """
    if not obj_ids:
        return []
    from .sdk import _operator_slots_to_priced

    op_rows = proj.g.ro_query(
        "MATCH (op:Point)-[:IMPL|NAND]->(hit:Object), "
        "      (op)-[r:IMPL|NAND]->(ep) "
        "WHERE hit.id IN $ids "
        "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
        f"AND {_terminal_excluded('op.status')} "
        "AND coalesce(op.direction, '->') <> '-' "
        "RETURN DISTINCT op.id, op.op_type, op.direction, "
        "coalesce(ep.id, ep.eventId), r.idx",
        params={"ids": sorted(obj_ids)},
    ).result_set
    grouped: dict[str, tuple[str | None, str | None, dict[str, int | None]]] = {}
    for oid, otype, odir, epid, idx in op_rows:
        if not oid or not epid:
            continue
        oid_s, epid_s = str(oid), str(epid)
        slots = grouped.setdefault(oid_s, (otype, odir, {}))[2]
        if epid_s not in slots:
            slots[epid_s] = idx
        elif slots[epid_s] is None:
            continue
        elif idx is None or idx < slots[epid_s]:
            slots[epid_s] = idx
    priced = _operator_slots_to_priced(grouped)
    bridges: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for oid_s, (_otype, pairs) in priced.items():
        for pair in pairs:
            if len(pair) != 2:
                continue
            a_s, b_s = sorted(str(x) for x in pair)
            if a_s in obj_ids and b_s in obj_ids:
                key = (a_s, b_s, oid_s)
                if key not in seen:
                    seen.add(key)
                    bridges.append(key)
    return bridges


def measure_spine_connectedness(sdk: Any) -> dict[str, Any]:
    """Measure Business Spine graph connectedness and claim-link coverage."""
    from .sense_making import _concept_caches_for_proj, _safe_registry

    proj = sdk._get_proj()
    reg = _safe_registry()
    caches: tuple[Any, ...] | None = None
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}

    obj_rows = proj.g.ro_query(
        "MATCH (o:Object) "
        "WHERE NOT (coalesce(o.status, 'live') IN ['superseded', 'retracted', 'archived', 'deleted']) "
        "AND coalesce(o.dedup_reviewed, '') <> 'merge' "
        "RETURN o.id, properties(o)",
    ).result_set

    spine_ids: set[str] = set()
    for oid, props in obj_rows:
        if not oid:
            continue
        pdict = props or {}
        if caches is None and _needs_kind_taxonomy(pdict):
            caches = _concept_caches_for_proj(proj, registry=reg)
        alt = _resolve_altitude(
            pdict, reg=reg, proj=proj, caches=caches, meta_cache=meta_cache
        )
        if alt == "spine":
            spine_ids.add(str(oid))

    adj: dict[str, set[str]] = {sid: set() for sid in spine_ids}
    edge_count = 0
    if spine_ids:
        edge_rows = proj.g.ro_query(
            "MATCH (a:Object)-[r]-(b:Object) "
            "WHERE a.id IN $ids AND b.id IN $ids AND a.id < b.id "
            "RETURN DISTINCT a.id, b.id, type(r)",
            params={"ids": sorted(spine_ids)},
        ).result_set
        for aid, bid, _rtype in edge_rows:
            a_str, b_str = str(aid), str(bid)
            if a_str in adj and b_str in adj:
                adj[a_str].add(b_str)
                adj[b_str].add(a_str)
                edge_count += 1
        for a_str, b_str, _op_id in _operator_object_bridges(proj, spine_ids):
            if a_str in adj and b_str in adj:
                adj[a_str].add(b_str)
                adj[b_str].add(a_str)
                edge_count += 1

    # Largest connected component via BFS
    visited: set[str] = set()
    largest_cc = 0
    components = 0
    for sid in sorted(spine_ids):
        if sid in visited:
            continue
        components += 1
        stack = [sid]
        comp_size = 0
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp_size += 1
            for nbr in adj[cur]:
                if nbr not in visited:
                    stack.append(nbr)
        if comp_size > largest_cc:
            largest_cc = comp_size

    isolated_count = sum(1 for sid in spine_ids if not adj[sid])
    spine_count = len(spine_ids)
    lcc_ratio = round(largest_cc / spine_count, 4) if spine_count else 0.0

    # Linked claim ratio
    claim_rows = proj.g.ro_query(
        "MATCH (p:Point) "
        "WHERE NOT (coalesce(p.status, 'live') IN ['superseded', 'retracted', 'archived', 'deleted']) "
        "AND coalesce(p.pointKind, '') <> 'operator' "
        "AND (p.is_operator IS NULL OR p.is_operator = false) "
        "AND p.op_type IS NULL "
        "OPTIONAL MATCH (p)-[:aboutObject|aboutSubject]->(e) "
        "RETURN count(DISTINCT p), count(DISTINCT CASE WHEN e IS NOT NULL THEN p END)",
    ).result_set
    total_claims = int(claim_rows[0][0]) if claim_rows and claim_rows[0][0] else 0
    linked_claims = int(claim_rows[0][1]) if claim_rows and claim_rows[0][1] else 0
    linked_claim_ratio = round(linked_claims / total_claims, 4) if total_claims else 0.0

    return {
        "spine_node_count": spine_count,
        "spine_edge_count": edge_count,
        "component_count": components,
        "largest_component_size": largest_cc,
        "largest_component_ratio": lcc_ratio,
        "isolated_spine_count": isolated_count,
        "total_claims": total_claims,
        "linked_claims": linked_claims,
        "linked_claim_ratio": linked_claim_ratio,
    }


# ── Clarify Queue Persistence (:ConsolidationClarify) ────────────────────────

def _hold_occurrences(payload: dict[str, Any], sources: list[str]) -> list[dict[str, Any]]:
    """Read grouped evidence, lifting a pre-grouping hold into one occurrence."""
    if not payload:
        return []
    if payload.get("occurrences"):
        return list(payload["occurrences"])
    return [{
        "source_ids": sorted(set(sources)),
        **{key: payload.get(key) for key in (
            "session_id", "source_quote", "source_span", "mention", "hold_reason", "vetoes",
        )},
    }]


def _upsert_clarify_item(
    proj: Any,
    *,
    item_id: str,
    kind: str,
    summary: str,
    confidence: float,
    impact: float,
    voi_score: float,
    entity_ids: list[str],
    source_ids: list[str],
    payload: dict[str, Any],
    pattern_key: str,
    now_iso: str,
) -> tuple[dict[str, Any], bool]:
    """Upsert a ``:ConsolidationClarify`` node without reviving snoozed/muted/dismissed items.

    Returns ``(item_dict, was_newly_queued_or_open)``.
    """
    existing = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify) WHERE c.id = $cid "
        "RETURN c.status, c.snoozedUntil, c.sourceIdsJson, c.payloadJson LIMIT 1",
        params={"cid": item_id},
    ).result_set
    if kind == "entity_hold":
        old_sources = _parse_json_list(existing[0][2]) if existing else []
        old_payload = _parse_json_dict(existing[0][3]) if existing else {}
        occurrences = _hold_occurrences(old_payload, old_sources)
        for occurrence in _hold_occurrences(payload, source_ids):
            if occurrence not in occurrences:
                occurrences.append(occurrence)
        payload = {**payload, "occurrences": occurrences}
        source_ids = list(dict.fromkeys([*old_sources, *source_ids]))
    if existing:
        ex_status = str(existing[0][0] or "open")
        ex_snooze = str(existing[0][1] or "")
        if ex_status in ("accepted", "dismissed", "muted"):
            return {
                "id": item_id,
                "kind": kind,
                "status": ex_status,
                "skipped_existing": True,
            }, False
        if ex_snooze:
            snooze_dt = _parse_iso(ex_snooze)
            now_dt = _parse_iso(now_iso)
            if snooze_dt and now_dt and snooze_dt > now_dt:
                if kind == "entity_hold":
                    # Accumulate evidence without changing the snooze deadline.
                    _graph_query(
                        proj.g,
                        "MATCH (c:ConsolidationClarify {id:$cid}) "
                        "SET c.sourceIdsJson=$sources, c.payloadJson=$payload",
                        {"cid": item_id, "sources": json.dumps(source_ids),
                         "payload": json.dumps(payload)},
                    )
                return {
                    "id": item_id,
                    "kind": kind,
                    "status": "snoozed",
                    "snoozed_until": ex_snooze,
                    "skipped_existing": True,
                }, False

    now_dt = _parse_iso(now_iso)
    stale_before = (
        _stale_resolving_before(now_dt)
        if now_dt is not None else (now_iso or "")
    )
    _graph_query(
        proj.g,
        "MERGE (c:ConsolidationClarify {id: $cid}) "
        "SET c.kind = $kind, "
        "    c.summary = $summary, "
        "    c.confidence = $confidence, "
        "    c.impact = $impact, "
        "    c.voiScore = $voi_score, "
        "    c.entityIdsJson = $entity_ids_json, "
        "    c.sourceIdsJson = $source_ids_json, "
        "    c.payloadJson = $payload_json, "
        "    c.patternKey = $pattern_key, "
        "    c.status = CASE "
        "        WHEN c.status = 'resolving' AND (c.updatedAt IS NULL "
        "             OR c.updatedAt = '' OR c.updatedAt < $stale_before) "
        "        THEN 'open' ELSE coalesce(c.status, 'open') END, "
        "    c.snoozedUntil = coalesce(c.snoozedUntil, ''), "
        "    c.createdAt = coalesce(c.createdAt, $now_iso), "
        "    c.updatedAt = $now_iso",
        {
            "cid": item_id,
            "kind": kind,
            "summary": summary,
            "confidence": round(float(confidence), 4),
            "impact": round(float(impact), 4),
            "voi_score": round(float(voi_score), 4),
            "entity_ids_json": json.dumps(entity_ids),
            "source_ids_json": json.dumps(source_ids),
            "payload_json": json.dumps(payload),
            "pattern_key": pattern_key,
            "now_iso": now_iso,
            "stale_before": stale_before,
        },
    )
    return {
        "id": item_id,
        "kind": kind,
        "summary": summary,
        "confidence": round(float(confidence), 4),
        "impact": round(float(impact), 4),
        "voi_score": round(float(voi_score), 4),
        "entity_ids": list(entity_ids),
        "source_ids": list(source_ids),
        "payload": dict(payload),
        "status": "open",
    }, True


def _hydrate_clarify_row(props: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(props.get("id") or ""),
        "kind": str(props.get("kind") or ""),
        "summary": str(props.get("summary") or ""),
        "confidence": float(props.get("confidence") or 0.0),
        "impact": float(props.get("impact") or 0.0),
        "voi_score": float(props.get("voiScore") or 0.0),
        "entity_ids": _parse_json_list(props.get("entityIdsJson")),
        "source_ids": _parse_json_list(props.get("sourceIdsJson")),
        "payload": _parse_json_dict(props.get("payloadJson")),
        "pattern_key": str(props.get("patternKey") or ""),
        "status": str(props.get("status") or "open"),
        "snoozed_until": str(props.get("snoozedUntil") or "") or None,
        "created_at": str(props.get("createdAt") or "") or None,
        "updated_at": str(props.get("updatedAt") or "") or None,
    }


def _clarify_workspace_url(
    item: Mapping[str, Any],
    *,
    primary_entity_id: str | None = None,
    graph_id: str | None = None,
    hosted: bool = False,
) -> str | None:
    from .sense_making import build_workspace_url

    entity_ids = item.get("entity_ids") or ()
    if primary_entity_id and primary_entity_id in entity_ids:
        primary_id: str | None = primary_entity_id
    else:
        primary_id = next((e for e in entity_ids if isinstance(e, str) and e), None)
    if primary_id:
        return build_workspace_url(
            "entity",
            primary_id,
            graph_id=graph_id,
            drawer="clarify",
            hosted=hosted,
        )
    return build_workspace_url(
        "data-model",
        None,
        graph_id=graph_id,
        drawer="clarify",
        hosted=hosted,
    )


def list_clarify_queue(
    sdk: Any,
    *,
    visibility: Any = None,
    limit: int | None = DEFAULT_FATIGUE_CAP,
    include_snoozed: bool = False,
    graph_id: str | None = None,
    hosted: bool = False,
    now: datetime | None = None,
    capabilities: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Return caller-visible VOI-ranked Clarify items respecting fatigue cap & snooze."""
    proj = sdk._get_proj()
    ref_now = _now_utc(now)
    cap = None if limit is None else max(0, int(limit))

    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify) "
        "WHERE coalesce(c.status, 'open') = 'open' "
        "   OR (c.status = 'resolving' AND (c.updatedAt IS NULL "
        "       OR c.updatedAt = '' OR c.updatedAt < $stale_before)) "
        "RETURN properties(c)",
        params={"stale_before": _stale_resolving_before(ref_now)},
    ).result_set

    visible_open: list[dict[str, Any]] = []
    for (props,) in rows:
        if not isinstance(props, Mapping):
            continue
        item = _hydrate_clarify_row(props)
        if not _is_clarify_item_visible(item, visibility=visibility):
            continue
        snooze_dt = _parse_iso(item.get("snoozed_until"))
        if not include_snoozed and snooze_dt is not None and snooze_dt > ref_now:
            continue
        item["workspace_url"] = _clarify_workspace_url(
            item, graph_id=graph_id, hosted=hosted
        )
        if capabilities is not None:
            item["capabilities"] = dict(capabilities)
        visible_open.append(item)

    visible_open.sort(
        key=lambda x: (-float(x["voi_score"]), -float(x["impact"]), str(x["id"]))
    )
    total_open = len(visible_open)
    surfaced = (
        list(visible_open)
        if cap is None
        else (visible_open[:cap] if cap > 0 else [])
    )
    batch_eligible = sum(
        1 for it in surfaced if float(it["confidence"]) >= BATCH_ACCEPT_CONFIDENCE_FLOOR
    )

    return {
        "items": surfaced,
        "count": len(surfaced),
        "total_open": total_open,
        "fatigue_cap": cap if cap is not None else total_open,
        "batch_accept_eligible": batch_eligible,
    }


def _apply_clarify_action(
    sdk: Any,
    item: Mapping[str, Any],
    *,
    receipt: dict[str, Any],
    require_fresh_merge: bool = False,
) -> dict[str, Any]:
    """Execute the graph mutation for an accepted Clarify item."""
    kind = str(item.get("kind") or "")
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}

    def link(relation: str, src: str, dst: str, label: str) -> Any:
        receipt.update(_write_link(sdk, relation, src, dst, label, None, item_id=item["id"]))
        if receipt.get("write_error"):
            receipt.pop("_effect", None)
            raise RuntimeError(receipt["write_error"])
        return receipt.pop("result", None)

    if kind == "merge_entities":
        cand_id = str(payload.get("candidate_id") or "")
        surv_id = str(payload.get("survivor_id") or "")
        if not cand_id or not surv_id:
            raise ValueError("merge_entities payload missing candidate_id or survivor_id")
        receipt.update(candidate_id=cand_id, survivor_id=surv_id)

        def merge_state() -> list[Any]:
            return sdk._get_proj().g.ro_query(
                "MATCH (c:Object {id:$cid}), (s:Object {id:$sid}) "
                "RETURN c.resolved_from, s.merge_history",
                params={"cid": cand_id, "sid": surv_id},
            ).result_set

        before = merge_state()
        try:
            res = sdk._approve_merge(cand_id, action="merge", target_id=surv_id)
            if (
                not isinstance(res, Mapping)
                or res.get("action") != "merge"
                or res.get("candidate_type") != "entity"
            ):
                raise ValueError("This proposal no longer identifies a pending entity merge")
            if res.get("already_reviewed"):
                if require_fresh_merge:
                    raise ValueError("This proposal no longer identifies a pending entity merge")
                if res.get("survived_id") != surv_id:
                    raise ValueError("candidate was merged into a different survivor")
            elif not res.get("merge_id"):
                raise ValueError("This proposal no longer identifies a pending entity merge")
        except Exception:
            # Survivor history is saved before the candidate is retired.
            after = merge_state()
            receipt["committed"] = bool(after and after != before)
            raise
        receipt.update(committed=True, recovered=bool(res.get("already_reviewed")))
        return {"action": "merge_entities", "candidate_id": cand_id, "survivor_id": surv_id, "result": res}

    if kind == "spine_bridge":
        from_id = str(payload.get("from_id") or "")
        to_id = str(payload.get("to_id") or "")
        predicate = str(payload.get("predicate") or "addresses")
        if not from_id or not to_id:
            raise ValueError("spine_bridge payload missing from_id or to_id")
        res = link(predicate, from_id, to_id, "Object")
        result: dict[str, Any] = {
            "action": "spine_bridge", "from_id": from_id, "to_id": to_id, "predicate": predicate,
        }
        if isinstance(res, Mapping) and res.get("is_operator"):
            result["result"] = {"id": res["id"], "is_operator": True}
        return result

    if kind == "link_claim":
        claim_id = str(payload.get("claim_id") or "")
        target_id = str(payload.get("target_id") or "")
        relation = str(payload.get("relation") or "aboutObject")
        if not claim_id or not target_id:
            raise ValueError("link_claim payload missing claim_id or target_id")
        link(relation, claim_id, target_id, "Point")
        return {"action": "link_claim", "claim_id": claim_id, "target_id": target_id, "relation": relation}

    if kind == RECONCILIATION_CLARIFY_KIND:
        claim_a = str(payload.get("claim_a_id") or "")
        claim_b = str(payload.get("claim_b_id") or "")
        if not claim_a or not claim_b:
            raise ValueError(
                "cross_source_conflict payload missing claim_a_id or claim_b_id"
            )
        if len(_load_reconciliation_points(sdk._get_proj(), ids=[claim_a, claim_b])[0]) != 2:
            raise ValueError("conflict endpoints are no longer eligible")
        res = link("refutes", claim_a, claim_b, "Point")
        return {
            "action": "cross_source_conflict",
            "claim_a_id": claim_a,
            "claim_b_id": claim_b,
            "relation": "NAND",
            "result": res,
        }

    if kind == "entity_hold":
        # #17488: held entity disambiguation needs an explicit human choice
        # (Merge vs Keep Separate); batch-accept must never guess an identity.
        raise ValueError(
            "entity_hold items require explicit resolution: merge or keep_separate")

    raise ValueError(f"Unsupported Clarify item kind: {kind!r}")


def batch_accept_clarify_items(
    sdk: Any,
    *,
    item_ids: Sequence[str] | None = None,
    min_confidence: float = BATCH_ACCEPT_CONFIDENCE_FLOOR,
    visibility: Any = None,
    actor_id: str | None = None,
    now: datetime | None = None,
    authorize: Any = None,
    require_fresh_merge: bool = False,
) -> dict[str, Any]:
    """Batch-accept caller-visible Clarify items (default: confidence >= 0.85).

    ``authorize``, when supplied, is called once per candidate BEFORE any
    mutation; a raising callable aborts the whole batch (used by the REST route
    to enforce promotion authority on every target, including items past the
    fatigue-cap display slice).
    """
    proj = sdk._get_proj()
    ref_now = _now_utc(now)
    now_iso = ref_now.isoformat()

    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify) "
        "WHERE coalesce(c.status, 'open') = 'open' "
        "   OR (c.status = 'resolving' AND (c.updatedAt IS NULL "
        "       OR c.updatedAt = '' OR c.updatedAt < $stale_before)) "
        "RETURN properties(c)",
        params={"stale_before": _stale_resolving_before(ref_now)},
    ).result_set

    explicit_set = {str(i) for i in item_ids if i} if item_ids is not None else None
    candidates: list[dict[str, Any]] = []
    for (props,) in rows:
        if not isinstance(props, Mapping):
            continue
        item = _hydrate_clarify_row(props)
        if not _is_clarify_item_visible(item, visibility=visibility):
            continue
        snooze_dt = _parse_iso(item.get("snoozed_until"))
        if snooze_dt is not None and snooze_dt > ref_now:
            continue
        if explicit_set is not None:
            if item["id"] in explicit_set:
                candidates.append(item)
        else:
            if float(item["confidence"]) >= float(min_confidence):
                candidates.append(item)

    if authorize is not None:
        for item in candidates:
            authorize(item)

    accepted_ids: list[str] = []
    skipped_ids: list[str] = []
    results: list[dict[str, Any]] = []

    receipts: list[dict[str, Any]] = []
    for item in candidates:
        receipt: dict[str, Any] = {"item_id": item["id"], "committed": False}
        receipts.append(receipt)
        try:
            action_res = _apply_clarify_action(
                sdk, item, receipt=receipt, require_fresh_merge=require_fresh_merge,
            )
            params = {"cid": item["id"], "now_iso": now_iso, "actor": actor_id or "",
                      "key": receipt.get("key", ""), "attempt": receipt.get("attempt")}
            guard, bindings = receipt.pop("_effect", ("", {}))
            params.update(bindings)
            try:
                result = _graph_query(
                    proj.g,
                    guard + "MATCH (c:ConsolidationClarify {id: $cid}) WHERE coalesce(c.status, 'open')='open' "
                    "SET c.status = 'accepted', c.updatedAt = $now_iso, c.acceptedBy = $actor "
                    "WITH c OPTIONAL MATCH (w:ConsolidationWatermark {id:$key}) "
                    "WHERE w.owner IS NULL AND w.attempt=$attempt DELETE w RETURN c.id", params,
                )
                if not result.result_set:
                    raise RuntimeError("approval did not land")
            except Exception:
                confirmed = proj.g.ro_query(
                    "MATCH (c:ConsolidationClarify {id:$cid}) RETURN c.status, c.acceptedBy, c.updatedAt",
                    params={"cid": item["id"]},
                ).result_set
                if confirmed != [["accepted", actor_id or "", now_iso]]:
                    raise
            accepted_ids.append(item["id"])
            results.append({"id": item["id"], **action_res})
        except Exception as exc:
            receipt.setdefault("write_error", type(exc).__name__)
            skipped_ids.append(item["id"])
            results.append({"id": item["id"], "error": str(exc)})

    return {
        **_outcome(receipts),
        "accepted_ids": accepted_ids,
        "skipped_ids": skipped_ids,
        "count": len(accepted_ids),
        "results": results,
    }


def _load_visible_clarify_item(
    proj: Any, item_id: str, *, visibility: Any = None
) -> dict[str, Any]:
    from .sense_making import SenseMakingNotFoundError

    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify) WHERE c.id = $cid RETURN properties(c) LIMIT 1",
        params={"cid": item_id},
    ).result_set
    if not rows or not isinstance(rows[0][0], Mapping):
        raise SenseMakingNotFoundError(f"Clarify item not found: {item_id!r}")
    item = _hydrate_clarify_row(rows[0][0])
    if not _is_clarify_item_visible(item, visibility=visibility):
        raise SenseMakingNotFoundError(f"Clarify item not found: {item_id!r}")
    return item


def snooze_clarify_item(
    sdk: Any,
    item_id: str,
    *,
    days: int = DEFAULT_SNOOZE_DAYS,
    mute: bool = False,
    visibility: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Snooze a Clarify item for ``days`` (default 14) or mute it permanently."""
    if not mute and int(days) <= 0:
        raise ValueError("days must be > 0 when mute is False")
    proj = sdk._get_proj()
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    ref_now = _now_utc(now)
    now_iso = ref_now.isoformat()

    if mute:
        _graph_query(
            proj.g,
            "MATCH (c:ConsolidationClarify {id: $cid}) "
            "SET c.status = 'muted', c.updatedAt = $now_iso",
            {"cid": item_id, "now_iso": now_iso},
        )
        item["status"] = "muted"
        item["updated_at"] = now_iso
        return item

    snoozed_until = (ref_now + timedelta(days=int(days))).isoformat()
    _graph_query(
        proj.g,
        "MATCH (c:ConsolidationClarify {id: $cid}) "
        "SET c.snoozedUntil = $until, c.updatedAt = $now_iso",
        {"cid": item_id, "until": snoozed_until, "now_iso": now_iso},
    )
    item["snoozed_until"] = snoozed_until
    item["updated_at"] = now_iso
    return item


def dismiss_clarify_item(
    sdk: Any,
    item_id: str,
    *,
    visibility: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Dismiss a Clarify item so it is no longer surfaced."""
    proj = sdk._get_proj()
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    now_iso = _now_utc(now).isoformat()
    _graph_query(
        proj.g,
        "MATCH (c:ConsolidationClarify {id: $cid}) "
        "SET c.status = 'dismissed', c.updatedAt = $now_iso",
        {"cid": item_id, "now_iso": now_iso},
    )
    item["status"] = "dismissed"
    item["updated_at"] = now_iso
    return item


def top_clarify_nudge_for_entity(
    sdk: Any,
    entity_id: str,
    *,
    visibility: Any = None,
    graph_id: str | None = None,
    hosted: bool = False,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return at most 1 highest-VOI caller-visible Clarify nudge for ``entity_id``."""
    if not entity_id or not _is_id_admitted(entity_id, visibility=visibility):
        return None
    queue = list_clarify_queue(
        sdk,
        visibility=visibility,
        limit=50,
        include_snoozed=False,
        graph_id=graph_id,
        hosted=hosted,
        now=now,
    )
    for item in queue["items"]:
        if entity_id in (item.get("entity_ids") or ()):
            return {
                "id": item["id"],
                "kind": item["kind"],
                "summary": item["summary"],
                "voi_score": item["voi_score"],
                "confidence": item["confidence"],
                "workspace_url": _clarify_workspace_url(
                    item,
                    primary_entity_id=entity_id,
                    graph_id=graph_id,
                    hosted=hosted,
                ),
            }
    return None


# ── Deterministic Detectors & Decoupled Consolidation Cycle ──────────────────

def _load_graph_snapshot(
    sdk: Any, *, max_nodes: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[tuple[str, str]], dict[str, set[str]]]:
    """Read live Objects, live unlinked Points, existing Object-Object edges, and neighbor sets."""
    from .sense_making import _concept_caches_for_proj, _safe_registry

    proj = sdk._get_proj()
    reg = _safe_registry()
    caches: tuple[Any, ...] | None = None
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}

    obj_rows = proj.g.ro_query(
        "MATCH (o:Object) "
        "WHERE NOT (coalesce(o.status, 'live') IN ['superseded', 'retracted', 'archived', 'deleted']) "
        "AND coalesce(o.dedup_reviewed, '') <> 'merge' "
        "RETURN o.id, properties(o) "
        "LIMIT $lim",
        params={"lim": max(1, int(max_nodes))},
    ).result_set

    objects: list[dict[str, Any]] = []
    obj_ids: list[str] = []
    for oid, props in obj_rows:
        if not oid:
            continue
        p = dict(props or {})
        oid_str = str(oid)
        obj_ids.append(oid_str)
        name = str(p.get("name") or p.get("title") or oid_str)
        desc = str(p.get("description") or p.get("summary") or p.get("text") or "")
        aliases = p.get("aliases") if isinstance(p.get("aliases"), list) else []
        kind = str(p.get("objectKind") or "object")
        if caches is None and _needs_kind_taxonomy(p):
            caches = _concept_caches_for_proj(proj, registry=reg)
        altitude = _resolve_altitude(
            p, reg=reg, proj=proj, caches=caches, meta_cache=meta_cache
        )
        objects.append({
            "id": oid_str,
            "name": name,
            "description": desc,
            "aliases": [str(a) for a in aliases if a],
            "kind": kind,
            "short_kind": _short_kind(kind),
            "altitude": altitude,
            "props": p,
            "tokens": _tokenize(f"{name} {desc} {' '.join(str(a) for a in aliases)}"),
            "name_tokens": _name_tokens(name),
        })

    # Enrich object tokens with linked claims text + collect existing Object-Object edges
    existing_pairs: set[tuple[str, str]] = set()
    neighbors: dict[str, set[str]] = {o["id"]: set() for o in objects}
    if obj_ids:
        claim_link_rows = proj.g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(o:Object) "
            "WHERE o.id IN $ids "
            "RETURN o.id, coalesce(p.content, p.statement, p.text, p.name, p.title)",
            params={"ids": obj_ids},
        ).result_set
        obj_by_id = {o["id"]: o for o in objects}
        for oid, ptext in claim_link_rows:
            ent = obj_by_id.get(str(oid))
            if ent is not None and ptext:
                ent["tokens"] |= _tokenize(str(ptext))

        edge_rows = proj.g.ro_query(
            "MATCH (a:Object)-[r]-(b:Object) "
            "WHERE a.id IN $ids AND b.id IN $ids AND a.id <> b.id "
            "RETURN DISTINCT a.id, b.id",
            params={"ids": obj_ids},
        ).result_set
        for aid, bid in edge_rows:
            a_s, b_s = str(aid), str(bid)
            existing_pairs.add((a_s, b_s))
            existing_pairs.add((b_s, a_s))
            if a_s in neighbors:
                neighbors[a_s].add(b_s)
            if b_s in neighbors:
                neighbors[b_s].add(a_s)

        for a_s, b_s, _op_id in _operator_object_bridges(proj, set(obj_ids)):
            existing_pairs.add((a_s, b_s))
            existing_pairs.add((b_s, a_s))
            if a_s in neighbors:
                neighbors[a_s].add(b_s)
            if b_s in neighbors:
                neighbors[b_s].add(a_s)

    # Unlinked corroborated Points
    point_rows = proj.g.ro_query(
        "MATCH (p:Point) "
        "WHERE NOT (coalesce(p.status, 'live') IN ['superseded', 'retracted', 'archived', 'deleted']) "
        "AND coalesce(p.pointKind, '') <> 'operator' "
        "AND (p.is_operator IS NULL OR p.is_operator = false) "
        "AND p.op_type IS NULL "
        "AND NOT (p)-[:aboutObject|aboutSubject]->() "
        "OPTIONAL MATCH (p)-[:references|extractedFrom]->(s:Source) "
        "RETURN p.id, coalesce(p.content, p.statement, p.text, p.name, p.title), "
        "coalesce(p.confidence, 0.5), collect(DISTINCT s.id) "
        "LIMIT $lim",
        params={"lim": max(1, int(max_nodes))},
    ).result_set
    unlinked_claims: list[dict[str, Any]] = []
    for pid, ptext, conf, sids in point_rows:
        if not pid:
            continue
        text = str(ptext or "").strip()
        if not text:
            continue
        src_list = [str(s) for s in (sids or ()) if s]
        unlinked_claims.append({
            "id": str(pid),
            "text": text,
            "confidence": float(conf or 0.5),
            "source_ids": src_list,
            "tokens": _tokenize(text),
        })

    return objects, unlinked_claims, existing_pairs, neighbors


# ── Retrospective Cross-Source Reconciliation Pass (#17490) ────────────────


def _read_reconciliation_watermark(proj: Any) -> dict[str, Any] | None:
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark {id: $id}) "
        "RETURN coalesce(w.updatedAt, ''), coalesce(w.lastId, ''), "
        "coalesce(w.lastRunAt, ''), coalesce(w.draftIdsJson, '[]') LIMIT 1",
        params={"id": RECONCILIATION_WATERMARK_ID},
    ).result_set
    if not rows:
        return None
    return {
        "updated_at": str(rows[0][0] or ""),
        "last_id": str(rows[0][1] or ""),
        "last_run_at": str(rows[0][2] or ""),
        "draft_ids": _parse_json_list(rows[0][3]),
    }


def _write_reconciliation_watermark(
    proj: Any, *, updated_at: str, last_id: str, last_run_at: str, draft_ids: Sequence[str] = (),
    expected_version: int | None = None,
) -> bool:
    params: dict[str, Any] = {
        "id": RECONCILIATION_WATERMARK_ID,
        "updated_at": updated_at,
        "last_id": last_id,
        "last_run_at": last_run_at,
        "draft_ids_json": json.dumps(sorted(set(draft_ids)), separators=(",", ":")),
    }
    if expected_version is None:
        _graph_query(
            proj.g,
            "MERGE (w:ConsolidationWatermark {id: $id}) "
            "SET w.updatedAt = $updated_at, w.lastId = $last_id, "
            "w.lastRunAt = $last_run_at, w.draftIdsJson = $draft_ids_json",
            params,
        )
        return True
    if expected_version == 0:
        res = _graph_query(
            proj.g,
            "MERGE (p:ConsolidationWatermark {id: $pid}) "
            "WITH p WHERE coalesce(p.progressVersion, 0) = 0 "
            "MERGE (w:ConsolidationWatermark {id: $id}) "
            "SET w.updatedAt = $updated_at, w.lastId = $last_id, "
            "w.lastRunAt = $last_run_at, w.draftIdsJson = $draft_ids_json "
            "RETURN w.id",
            {**params, "pid": "reconciliation-pairs"},
        )
        return bool(res.result_set)
    res = _graph_query(
        proj.g,
        "MATCH (p:ConsolidationWatermark {id: $pid}) "
        "WHERE coalesce(p.progressVersion, 0) = $expected "
        "MERGE (w:ConsolidationWatermark {id: $id}) "
        "SET w.updatedAt = $updated_at, w.lastId = $last_id, "
        "w.lastRunAt = $last_run_at, w.draftIdsJson = $draft_ids_json "
        "RETURN w.id",
        {**params, "pid": "reconciliation-pairs", "expected": expected_version},
    )
    return bool(res.result_set)


def _is_live_survivor(point: Mapping[str, Any]) -> bool:
    """The scan already excludes closed and outdated Points on the other lifecycle axes."""
    status = point.get("status")
    return status not in (DRAFT_STATUS, "deleted") and status not in TERMINAL_EXCLUDED_STATUSES


def _load_reconciliation_points(
    proj: Any, *, limit: int | None = None, ids: Sequence[str] | None = None,
    include_merged: bool = False, live_only: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    where = _live_only("p.status") if live_only else _terminal_excluded("p.status")
    if not include_merged:
        where += " AND coalesce(p.dedup_reviewed, '') <> 'merge'"
    params: dict[str, Any] = {}
    if ids is not None:
        where += " AND p.id IN $ids"
        params["ids"] = list(ids)
    base = (
        f"MATCH (p:Point) WHERE {where} "
        "AND coalesce(p.status, '') <> 'deleted' "
        "AND coalesce(p.pointKind, '') <> 'operator' "
        "AND (p.is_operator IS NULL OR p.is_operator = false) "
        "AND p.op_type IS NULL "
        "AND p.content IS NOT NULL "
        "RETURN p.id, p.content, coalesce(p.content_hash, ''), "
        "coalesce(p.confidence, 0.5), coalesce(p.updatedAt, p.createdAt, ''), "
        "coalesce(p.pointKind, 'statement'), p.extractedFrom, p.source, "
        "p.source_id, p.sourceId, p.validFrom, p.validTo, p.asOf, p.scope, "
        "p.subject, p.predicate, p.dedup_reviewed, p.dedup_target_id, p.reviewed, p.pointKind, p.status, "
        "coalesce(p.dedup_candidate, false) "
        "ORDER BY coalesce(p.updatedAt, p.createdAt, '') ASC, p.id ASC "
    )
    truncated = False
    if limit is None:
        rows = proj.g.ro_query(base, params=params).result_set
    else:
        probe_limit = max(1, int(limit)) + 1
        rows = proj.g.ro_query(
            base + "LIMIT $lim", params={**params, "lim": probe_limit}
        ).result_set
        truncated = len(rows) > max(1, int(limit))
        if truncated:
            rows = rows[:max(1, int(limit))]
    out: list[dict[str, Any]] = []
    for row in rows:
        if not row or not row[0]:
            continue
        try:
            conf = float(row[3] if row[3] is not None else 0.5)
        except (TypeError, ValueError):
            conf = 0.5
        refs = _parse_json_list(row[6]) if isinstance(row[6], (list, tuple)) else (
            [str(row[6])] if isinstance(row[6], str) and row[6] else []
        )
        for raw in (row[7], row[8], row[9]):
            if isinstance(raw, str) and raw.strip():
                refs.append(raw.strip())
        out.append({
            "id": str(row[0]),
            "content": str(row[1] or ""),
            "content_hash": str(row[2] or ""),
            "confidence": conf,
            "updated_at": str(row[4] or ""),
            "point_kind": str(row[5] or "statement"),
            "prop_source_refs": sorted(set(refs)),
            "context": tuple(row[10:16]),
            "reviewed": row[16],
            "dedup_target_id": row[17],
            "reviewed_flag": row[18],
            "raw_point_kind": row[19],
            "status": row[20],
            "dedup_candidate": bool(row[21]),
        })
    return out, truncated


def _load_reconciliation_sources(
    proj: Any, point_ids: list[str]
) -> tuple[dict[str, list[str]], dict[str, dict[str, Any]]]:
    links: dict[str, set[str]] = {pid: set() for pid in point_ids}
    source_meta: dict[str, dict[str, Any]] = {}
    if point_ids:
        for cypher in (
            "MATCH (p:Point)-[:extractedFrom|references]->(s:Source) "
            "WHERE p.id IN $ids RETURN DISTINCT p.id, s.id, s.url, "
            "coalesce(s.credibilityTier, ''), coalesce(s.updatedAt, s.createdAt, '')",
            "MATCH (s:Source)-[:references]->(p:Point) "
            "WHERE p.id IN $ids RETURN DISTINCT p.id, s.id, s.url, "
            "coalesce(s.credibilityTier, ''), coalesce(s.updatedAt, s.createdAt, '')",
        ):
            rows = proj.g.ro_query(cypher, params={"ids": point_ids}).result_set
            for pid, sid, url, tier, updated in rows or ():
                if not pid or not sid:
                    continue
                links.setdefault(str(pid), set()).add(str(sid))
                source_meta[str(sid)] = {
                    "id": str(sid),
                    "url": str(url or ""),
                    "tier": str(tier or ""),
                    "updated_at": str(updated or ""),
                }
    return {pid: sorted(vals) for pid, vals in links.items()}, source_meta


def _load_reconciliation_anchors(
    proj: Any, point_ids: list[str]
) -> tuple[dict[str, list[str]], dict[str, dict[str, Any]]]:
    anchors_by_point: dict[str, set[str]] = {pid: set() for pid in point_ids}
    anchor_meta: dict[str, dict[str, Any]] = {}
    if point_ids:
        rows = proj.g.ro_query(
            "MATCH (p:Point)-[:aboutObject|aboutSubject]->(e) "
            "WHERE p.id IN $ids RETURN DISTINCT p.id, e.id, "
            "coalesce(e.name, e.title, ''), "
            "coalesce(e.objectKind, e.subjectKind, '')",
            params={"ids": point_ids},
        ).result_set
        from .sense_making import _concept_caches_for_proj, _safe_registry

        try:
            reg = _safe_registry()
        except Exception:  # noqa: BLE001, RUF100
            reg = None
        caches: tuple[Any, ...] | None = None
        meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
        for pid, eid, name, kind in rows or ():
            if not pid or not eid:
                continue
            aid = str(eid)
            anchors_by_point.setdefault(str(pid), set()).add(aid)
            if aid not in anchor_meta:
                kind_s = str(kind or "")
                alt = None
                try:
                    anchor_props = {"objectKind": kind_s}
                    if caches is None and _needs_kind_taxonomy(anchor_props):
                        caches = _concept_caches_for_proj(proj, registry=reg)
                    alt = _resolve_altitude(
                        anchor_props,
                        reg=reg,
                        proj=proj,
                        caches=caches,
                        meta_cache=meta_cache,
                    )
                except Exception:  # noqa: BLE001, RUF100
                    alt = None
                short = _short_kind(kind_s)
                is_spine = alt == "spine" or kind_s.lower() in _FALLBACK_SPINE_KINDS or short in _FALLBACK_SPINE_KINDS
                anchor_meta[aid] = {
                    "id": aid,
                    "name": str(name or ""),
                    "kind": kind_s,
                    "is_spine": bool(is_spine),
                }
    return {pid: sorted(vals) for pid, vals in anchors_by_point.items()}, anchor_meta


def _load_existing_nand_pairs(proj: Any, point_ids: list[str]) -> set[tuple[str, str]]:
    if not point_ids:
        return set()
    rows = proj.g.ro_query(
        "MATCH (op:Point)-[:NAND]->(a:Point), (op)-[:NAND]->(b:Point) "
        "WHERE a.id IN $ids AND b.id IN $ids AND a.id <> b.id "
        "RETURN DISTINCT a.id, b.id",
        params={"ids": point_ids},
    ).result_set
    return {
        tuple(sorted((str(a), str(b))))
        for a, b in (rows or ()) if a and b
    }


def _load_existing_clarify_conflict_pairs(
    proj: Any, point_ids: list[str]
) -> set[tuple[str, str]]:
    if not point_ids:
        return set()
    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify) WHERE c.kind = $kind "
        "RETURN c.payloadJson",
        params={"kind": RECONCILIATION_CLARIFY_KIND},
    ).result_set
    allowed = set(point_ids)
    out: set[tuple[str, str]] = set()
    for (payload_json,) in rows or ():
        payload = _parse_json_dict(payload_json)
        a = str(payload.get("claim_a_id") or "")
        b = str(payload.get("claim_b_id") or "")
        if a and b and a in allowed and b in allowed:
            out.add(tuple(sorted((a, b))))
    return out


def _blocking_tokens(text: str) -> set[str]:
    """Alpha-only significant tokens for blocking/attribute comparison.

    Pure numeric/digit-bearing tokens are excluded on purpose: a contradiction
    usually differs in its VALUE (``200ms`` vs ``500ms``), so the shared
    attribute words are the blocking key and the value difference is the signal.
    """
    return {tok for tok in _tokenize(unicodedata.normalize("NFC", text)) if tok.isalpha()}


def _normalize_reconciliation_text(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(text or "")).lower().split())


def _option_marked(text: str) -> bool:
    # Do not use _tokenize here: it strips stopwords, and "could"/"may" are
    # both stopwords and option markers. Option-phrased pairs are alternatives,
    # never contradictions (#14924).
    return bool(_name_tokens(text) & _OPTION_MARKERS)


_NONASSERTION_OPENERS = frozenset({
    "who", "whom", "whose", "what", "which", "when", "where", "why", "how", "whoever", "whomever",
    "whichever", "whatever", "whenever", "wherever", "whether", "is", "are", "was", "were", "am",
    "do", "does", "did", "has", "have", "had", "can", "could", "will", "would", "shall", "should",
    "may", "might", "must", "ought", "if", "unless", "suppose", "supposing", "assume", "assuming",
    "imagine", "imagining", "provided", "providing", "consider", "considering", "given",
})
_SUBJECT_VERBS = frozenset({
    "is", "are", "was", "were", "am", "do", "does", "did", "has", "have", "had",
    "will", "provided", "providing",
})
_NONASSERTION_LABELS = frozenset({
    "alternative", "alternatives", "option", "options", "proposal", "proposed", "candidate",
    "draft", "idea", "suggestion", "scenario", "hypothesis", "hypothetical", "question", "q",
    "assumption", "tentative", "consider", "suppose", "example",
})
_NONASSERTION_MARKERS = _OPTION_MARKERS | frozenset({
    "can", "cannot", "should", "would", "ought", "must", "shall", "if", "unless", "whether", "suppose", "supposing",
    "assuming", "hypothetically", "hypothetical", "potentially", "potential", "tentatively",
    "tentative", "presumably", "allegedly", "reportedly", "supposedly", "alternative",
    "alternatives", "proposal", "proposed", "candidate", "draft",
    "probably", "probable", "likely", "unlikely", "possible", "unconfirmed", "unverified",
    "speculative", "speculatively", "rumored", "rumoured", "unsure", "uncertain",
})
_QUALIFIERS = _NONASSERTION_LABELS | _NONASSERTION_MARKERS
_FRAME_DISQUALIFIERS = frozenset({
    "not", "no", "never", "neither", "nor", "none", "will", "false", "wrong", "incorrect",
    "untrue", "rejected", "denied", "refuted", "disputed", "retracted", "withdrawn",
    "canceled", "cancelled", "obsolete", "deprecated", "outdated",
})
_TAIL_STATUS_PREFIXES = frozenset({
    "not", "no", "never", "neither", "nor", "none",
    "false", "wrong", "incorrect", "untrue",
})
_FILLER_QUOTES = str.maketrans({
    "\u115f": "\u200b", "\u1160": "\u200b", "\u3164": "\u200b", "\uffa0": "\u200b",
})
_FRAME_QUOTES = str.maketrans({
    "‘": "'", "’": "'", "\u02bc": "'", "\uff07": "'", "“": '"', "”": '"',
    "\u115f": "\u200b", "\u1160": "\u200b", "\u3164": "\u200b", "\uffa0": "\u200b",
})
_DASH = re.compile(r"[—–]|(?<=\s)-+(?=\s)|(?<=[^\s-])--+(?=[^\s-])")
_FRAME_SEPARATOR = re.compile(rf"[:：]|{_DASH.pattern}")
_LIST_MARKER = re.compile(r"(?:[0-9]+(?:\.[0-9]+)*|[a-z])(?:\)|\.(?=\s))", re.I)
# Match the whole option or none of it, so a trailing dash cannot expose a shorter prefix.
_CLI_OPTION_PREFIX = frozenset(" ([`'\"*_")
_CLI_OPTION_BODY_RE = re.compile(r"--(?>[a-z0-9]+(?:-[a-z0-9]+)*)(?!-)", re.I)
_CLI_OPTION_RE = re.compile(rf"""(?:(?<=^)|(?<=[ (\[`'"*_])){_CLI_OPTION_BODY_RE.pattern}""", re.I)
# Keep scheme and port colons inside a value, leaving compact and numbered labels for the next pass.
_UNQUOTED_ASSIGN = r"""(?:(?!--)(?:[^\s:：—–()\[\]]|:(?=/|(?>\d+(?:\.\d+)*)(?!\)|\.\s))))*"""
_ASSIGN_VALUE = rf"""(?>"[^"]+"|'[^']+'|{_UNQUOTED_ASSIGN})"""
_ASSIGN_KEY = r"""[a-z](?:[a-z0-9_.]|-(?!-))*"""
_ASSIGN_TOKEN = re.compile(rf"{_ASSIGN_KEY}={_ASSIGN_VALUE}", re.I)
_ASSIGN_UNQUOTED = re.compile(rf"{_ASSIGN_KEY}=(?>{_UNQUOTED_ASSIGN})", re.I)
_HYPHEN_ASSIGN = re.compile(rf"-(?:[a-z0-9_.]|-(?!-))*={_ASSIGN_VALUE}", re.I)
_HYPHEN_ASSIGN_UNQUOTED = re.compile(rf"-(?:[a-z0-9_.]|-(?!-))*=(?>{_UNQUOTED_ASSIGN})", re.I)
_WORD_TOKEN = re.compile(r"""(?:[^\W_]|[.']|(?<=[^\W_])(?>_+[^\W_])|-(?!-))+""")
_WORD_TOKEN_SEP = re.compile(r"""(?:[^\W_]|[.']|(?<=[^\W_])(?>_+[^\W_])|-(?!-))+%?""")
_LEX_TOKEN_RE = re.compile(r"[^\W_]+")
_ASSERTION_WORD_RE = re.compile(r"[^\W_]+(?:'t(?![^\W_]))?")
_WORD_JOINERS = frozenset({"\u200c", "\u200d"})
_IGNORABLE_MARKS = frozenset(
    "\u034f\u17b4\u17b5\u180b\u180c\u180d\u180f\u2065"
    + "".join(chr(cp) for cp in range(0xFE00, 0xFE10))
    + "".join(chr(cp) for cp in range(0xFFF0, 0xFFF9))
    + "".join(chr(cp) for cp in range(0xE0000, 0xE1000))
)
_HARD_LABEL_SEP = frozenset("/|:：,;=")
_JOIN_CONNECTORS = frozenset("-.")
_CONTRACTION_RE = re.compile(r"(?<![^\W_])[a-z]+n['’]t(?![^\W_])")
_OBFUSCATED_WORDS = _QUALIFIERS | _NONASSERTION_OPENERS | _FRAME_DISQUALIFIERS
_OBFUSCATED_MAX_CHUNKS = max(
    len(w) - (1 if any(w[:k] in _OBFUSCATED_WORDS for k in range(1, len(w))) else 0)
    for w in _OBFUSCATED_WORDS
)


def _is_ignorable(ch: str) -> bool:
    return ch in _IGNORABLE_MARKS or unicodedata.category(ch) == "Cf"


def _strip_ignorable(text: str) -> str:
    return "".join(ch for ch in text if not _is_ignorable(ch))


def _space_ignorable(text: str) -> str:
    return "".join(" " if _is_ignorable(ch) else ch for ch in text)


def _drop_ignorable_before_marks(text: str) -> str:
    """Drop invisible separators before combining marks and at end of string."""
    out: list[str] = []
    pending: list[str] = []
    for ch in text:
        if _is_ignorable(ch):
            pending.append(ch)
        else:
            if unicodedata.category(ch) not in {"Mn", "Mc"}:
                out.extend(pending)
            pending.clear()
            out.append(ch)
    return "".join(out)


_INTRA_EMPH_CHARS = frozenset("*_~`")
_INTRA_EMPH_TOKEN_RE = re.compile(r"\s+|\\|\*+|_+|~+|`+")
_CM_SCAN_TOKEN_RE = re.compile(r"\\|`+|!\[|\[|\]|<")
_BACKTICK_RUN_RE = re.compile(r"`+")
_CM_FENCE_RE = re.compile(r"(`{3,})[^`]*$|(~{3,}).*$")
_CM_ATX_RE = re.compile(r"#{1,6}(?:[ \t]|$)")
_CM_SETEXT_RE = re.compile(r"(?:=+|-+)[ \t]*$")
_CM_HR_RE = re.compile(r"(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_CM_LIST_MARKER_RE = re.compile(r"([-*+]|([0-9]{1,9})[.)])(?=[ \t]|$)")
_CM_HTML_BLOCK_RE = re.compile(
    r"(?:(?ai:<(?:pre|script|style|textarea)(?:[ \t>]|$))"
    r"|<!--|<![A-Za-z]|<!\[CDATA\["
    r"|(?ai:</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup"
    r"|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset"
    r"|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol"
    r"|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr"
    r"|track|ul)(?:[ \t>]|/>|$)))"
)
_CM_HTML_TYPE1_END_RE = re.compile(r"</(?:pre|script|style|textarea)>", re.I | re.ASCII)
_CM_HTML_TYPE7_EXCLUDED = frozenset({"<pre/>", "<script/>", "<style/>", "<textarea/>"})
_CM_HTML_TAG_RE = re.compile(
    r"""<[A-Za-z][A-Za-z0-9-]*(?>[ \t\n]+[A-Za-z_:][A-Za-z0-9:._-]*"""
    r"""(?>[ \t\n]*=[ \t\n]*(?>[^"'=<>` \t\n]+|'[^']*'|"[^"]*"))?)*[ \t\n]*/?>"""
    r"""|</[A-Za-z][A-Za-z0-9-]*[ \t]*>"""
)
_CM_AUTOLINK_RE = re.compile(
    r"""<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20<>]*>"""
    r"""|<[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"""
    r"""[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"""
    r"""(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*>"""
)


def _match_cm_angle(
    text: str, pos: int, last_gt: int, last_comment: int, last_cdata: int,
) -> int | None:
    """Match CommonMark inline raw HTML or autolink starting at ``text[pos] == '<'`` in O(N)."""
    if pos >= last_gt:
        return None
    if text.startswith("<!--", pos):
        if text.startswith("<!-->", pos):
            return pos + 5
        if text.startswith("<!--->", pos):
            return pos + 6
        if pos + 4 > last_comment:
            return None
        return text.find("-->", pos + 4) + 3
    if text.startswith("<![CDATA[", pos):
        if pos + 9 > last_cdata:
            return None
        return text.find("]]>", pos + 9) + 3
    if text[pos + 1] == "!" and text[pos + 2].isascii() and text[pos + 2].isalpha():
        return text.find(">", pos + 2) + 1
    m = _CM_HTML_TAG_RE.match(text, pos) or _CM_AUTOLINK_RE.match(text, pos)
    return m.end() if m else None


def _match_cm_link_tail(
    text: str, pos: int, last_rparen: int, last_dquote: int, last_squote: int,
) -> int | None:
    """Match CommonMark inline link ``(dest [title])`` starting at ``text[pos] == '('`` in O(N)."""
    if pos >= last_rparen:
        return None
    j = pos + 1
    while text[j] in " \t\n":
        j += 1
    if text[j] == ")":
        return j + 1
    if text[j] == "<":
        j += 1
        while j < last_rparen:
            ch = text[j]
            if ch in "\n<":
                return None
            if ch == ">":
                j += 1
                break
            j += 2 if ch == "\\" else 1
        else:
            return None
    else:
        level = 0
        while j < last_rparen:
            code = ord(text[j])
            if code <= 0x20 or code == 0x7F:
                break
            if text[j] == "\\":
                if j + 1 >= last_rparen:
                    return None
                if text[j + 1] == " ":
                    break
                j += 2
                continue
            if text[j] == "(":
                level += 1
                if level > 32:
                    return None
            elif text[j] == ")":
                if level == 0:
                    break
                level -= 1
            j += 1
        if level != 0:
            return None
    ws_start = j
    while text[j] in " \t\n":
        j += 1
    if text[j] == ")":
        return j + 1
    if j > ws_start and text[j] in "\"'(":
        opener = text[j]
        closer = ")" if opener == "(" else opener
        limit = last_rparen if closer == ")" else (last_dquote if closer == '"' else last_squote)
        j += 1
        if j > limit:
            return None
        while j < last_rparen:
            ch = text[j]
            if ch == closer:
                j += 1
                break
            if closer == ")" and ch == "(":
                return None
            j += 2 if ch == "\\" else 1
        else:
            return None
        while text[j] in " \t\n":
            j += 1
        if text[j] == ")":
            return j + 1
    return None


def _is_cm_punct(ch: str) -> bool:
    return unicodedata.category(ch)[0] in {"P", "S"}


def _mask_cli_options(text: str) -> str:
    """Mask intact CLI options across leading ignorables while preserving split options."""
    def repl(m: re.Match[str]) -> str:
        i = m.start() - 1
        while i >= 0 and _is_ignorable(text[i]):
            i -= 1
        if i >= 0 and not text[i].isspace() and text[i].translate(_FRAME_QUOTES) not in _CLI_OPTION_PREFIX:
            return m[0]
        j = m.end()
        while j < len(text) and (_is_ignorable(text[j]) or text[j] in _INTRA_EMPH_CHARS):
            j += 1
        if j > m.end() and j < len(text) and text[j].isalnum():
            return m[0]
        return "cliopt"

    return _CLI_OPTION_BODY_RE.sub(repl, text)


def _consume_cm_cols(
    ln: str, pos: int, col: int, virt: int, max_cols: int,
) -> tuple[int, int, int, int]:
    """Consume up to ``max_cols`` ASCII space/tab columns using CommonMark 4-column tab stops."""
    n_ln = len(ln)
    consumed = min(virt, max_cols)
    virt -= consumed
    col += consumed
    while consumed < max_cols and pos < n_ln:
        ch = ln[pos]
        if ch == " ":
            pos += 1
            col += 1
            consumed += 1
        elif ch == "\t":
            w = 4 - (col % 4)
            take = min(w, max_cols - consumed)
            pos += 1
            col += take
            consumed += take
            virt = w - take
        else:
            break
    return pos, col, virt, consumed


def _peek_cm_spaces(ln: str, pos: int, col: int, virt: int) -> tuple[int, int, int]:
    """Advance past all leading ASCII spaces/tabs and return ``(pos, col, total_cols)``."""
    n_ln = len(ln)
    total = virt
    col += virt
    while pos < n_ln:
        ch = ln[pos]
        if ch == " ":
            pos += 1
            col += 1
            total += 1
        elif ch == "\t":
            w = 4 - (col % 4)
            pos += 1
            col += w
            total += w
        else:
            break
    return pos, col, total


def _match_cm_containers(
    ln: str,
    non_ws_end: int,
    containers: list[tuple[int, int]],
    bq_indices: list[int],
    empty_list: int,
    *,
    allow_blank_list: bool,
) -> tuple[int, int, int, int]:
    """Match open CommonMark blockquote/list containers in order, in O(len(ln) + log depth)."""
    n_ln = len(ln)
    n_c = len(containers)
    pos = col = virt = idx = 0
    while idx < n_c:
        kind, req = containers[idx]
        if kind == 0:
            p_s, c_s, sp = _peek_cm_spaces(ln, pos, col, virt)
            if sp <= 3 and p_s < n_ln and ln[p_s] == ">":
                pos, col, virt = p_s + 1, c_s + 1, 0
                pos, col, virt, _ = _consume_cm_cols(ln, pos, col, virt, 1)
                idx += 1
                continue
            break
        if pos >= non_ws_end and allow_blank_list:
            stop = n_c
            if bq_indices and bq_indices[-1] >= idx:
                stop = bq_indices[bisect.bisect_left(bq_indices, idx)]
            if empty_list >= idx:
                stop = min(stop, empty_list)
            return stop, pos, col, virt
        p2, c2, v2, got = _consume_cm_cols(ln, pos, col, virt, req)
        if got < req:
            break
        pos, col, virt = p2, c2, v2
        idx += 1
    return idx, pos, col, virt


def _strip_cm_blocks(text: str) -> str | None:
    """Evaluate CommonMark block boundaries before running inline emphasis/strike scans in O(N)."""
    lines = text.split("\n")
    out: list[str] = []
    para_prefixes: list[str] = []
    para_lines: list[str] = []
    containers: list[tuple[int, int]] = []
    bq_indices: list[int] = []
    empty_list = -1
    fence_ch = ""
    fence_len = 0
    html_mode = 0

    def pop_containers(cut: int) -> None:
        nonlocal empty_list
        del containers[cut:]
        while bq_indices and bq_indices[-1] >= cut:
            bq_indices.pop()
        empty_list = -1

    def flush_para() -> bool:
        if not para_lines:
            return True
        joined = "\n".join(para_lines)
        stripped = _strip_intraword_emphasis(joined, _single_block=True)
        if stripped is None:
            return False
        for pref, ln_out in zip(para_prefixes, stripped.split("\n"), strict=True):
            out.append(pref + ln_out)
        para_prefixes.clear()
        para_lines.clear()
        return True

    for ln in lines:
        n_ln = len(ln)
        non_ws_end = n_ln
        while non_ws_end > 0 and ln[non_ws_end - 1] in " \t":
            non_ws_end -= 1
        if fence_ch:
            matched, pos, col, virt = _match_cm_containers(
                ln, non_ws_end, containers, bq_indices, empty_list, allow_blank_list=True,
            )
            if matched == len(containers):
                out.append(ln)
                p_non, _, sp = _peek_cm_spaces(ln, pos, col, virt)
                if sp <= 3 and p_non < n_ln and ln[p_non] == fence_ch:
                    k = p_non
                    while k < n_ln and ln[k] == fence_ch:
                        k += 1
                    if k - p_non >= fence_len and k >= non_ws_end:
                        fence_ch, fence_len = "", 0
                continue
            fence_ch, fence_len = "", 0
        elif html_mode:
            matched, pos, col, virt = _match_cm_containers(
                ln, non_ws_end, containers, bq_indices, empty_list, allow_blank_list=False,
            )
            if matched == len(containers):
                if html_mode == 6 and pos >= non_ws_end:
                    html_mode = 0
                    out.append(ln)
                    continue
                inner = ln[pos:]
                out.append(ln)
                if (
                    (html_mode == 1 and _CM_HTML_TYPE1_END_RE.search(inner))
                    or (html_mode == 2 and "-->" in inner)
                    or (html_mode == 4 and ">" in inner)
                    or (html_mode == 5 and "]]>" in inner)
                ):
                    html_mode = 0
                continue
            html_mode = 0

        matched, pos, col, virt = _match_cm_containers(
            ln, non_ws_end, containers, bq_indices, empty_list, allow_blank_list=True,
        )
        if pos >= non_ws_end:
            if not flush_para():
                return None
            pop_containers(matched)
            out.append(ln)
            continue

        tail_idx = non_ws_end - 1
        tail_ch = ln[tail_idx]
        tail_start = n_ln
        if tail_ch in "-*_":
            k = tail_idx
            while k >= 0 and ln[k] in (tail_ch, " ", "\t"):
                k -= 1
            tail_start = k + 1

        all_matched = matched == len(containers)
        cur_pos, cur_col, cur_virt = pos, col, virt
        broke_container = False
        while True:
            p_s, c_s, sp = _peek_cm_spaces(ln, cur_pos, cur_col, cur_virt)
            if sp > 3 or p_s >= n_ln:
                break
            if ln[p_s] == ">":
                if not broke_container:
                    if not flush_para():
                        return None
                    pop_containers(matched)
                    broke_container = True
                bq_indices.append(len(containers))
                containers.append((0, 0))
                cur_pos, cur_col, cur_virt = p_s + 1, c_s + 1, 0
                cur_pos, cur_col, cur_virt, _ = _consume_cm_cols(ln, cur_pos, cur_col, cur_virt, 1)
                continue
            if p_s >= tail_start and _CM_HR_RE.match(ln, p_s):
                break
            lm = _CM_LIST_MARKER_RE.match(ln, p_s)
            if lm:
                marker_w = lm.end() - p_s
                m_end_col = c_s + marker_w
                p_after, c_after, ws_after = _peek_cm_spaces(ln, lm.end(), m_end_col, 0)
                blank_after = p_after >= n_ln
                in_p_here = bool(para_lines) and all_matched and not broke_container
                if in_p_here and (blank_after or (lm[2] is not None and int(lm[2]) != 1)):
                    break
                if not broke_container:
                    if not flush_para():
                        return None
                    pop_containers(matched)
                    broke_container = True
                if blank_after or ws_after >= 5:
                    req = sp + marker_w + 1
                    cur_pos, cur_col, cur_virt, _ = _consume_cm_cols(ln, lm.end(), m_end_col, 0, 1)
                else:
                    req = sp + marker_w + ws_after
                    cur_pos, cur_col, cur_virt = p_after, c_after, 0
                if blank_after:
                    empty_list = len(containers)
                containers.append((1, req))
                continue
            break

        if broke_container:
            matched = len(containers)
            all_matched = True
            pos, col, virt = cur_pos, cur_col, cur_virt
        else:
            empty_list = -1

        if pos >= non_ws_end:
            out.append(ln)
            continue
        p_s, _, sp = _peek_cm_spaces(ln, pos, col, virt)

        in_p = bool(para_lines)
        if not in_p and sp >= 4:
            pop_containers(matched)
            out.append(ln)
            continue

        s = ln[p_s:] if sp <= 3 else None
        if s is not None:
            fm = _CM_FENCE_RE.match(s)
            if fm:
                if not flush_para():
                    return None
                pop_containers(matched)
                tok = fm[1] or fm[2]
                fence_ch, fence_len = tok[0], len(tok)
                out.append(ln)
                continue
            if in_p and all_matched and _CM_SETEXT_RE.match(s):
                if not flush_para():
                    return None
                out.append(ln)
                continue
            if _CM_HR_RE.match(s):
                if not flush_para():
                    return None
                pop_containers(matched)
                out.append(ln)
                continue
            am = _CM_ATX_RE.match(s)
            if am:
                if not flush_para():
                    return None
                pop_containers(matched)
                atx_end = p_s + am.end()
                stripped = _strip_intraword_emphasis(ln[atx_end:], _single_block=True)
                if stripped is None:
                    return None
                out.append(ln[:atx_end] + stripped)
                continue
            hm = _CM_HTML_BLOCK_RE.match(s)
            if hm:
                if not flush_para():
                    return None
                pop_containers(matched)
                out.append(ln)
                low_h = hm[0].lower()
                if low_h.startswith("<!--"):
                    html_mode = 0 if "-->" in s else 2
                elif low_h.startswith("<![cdata["):
                    html_mode = 0 if "]]>" in s else 5
                elif low_h.startswith("<!"):
                    html_mode = 0 if ">" in s else 4
                elif any(low_h.startswith(t) for t in ("<pre", "<script", "<style", "<textarea")):
                    html_mode = 0 if _CM_HTML_TYPE1_END_RE.search(s) else 1
                else:
                    html_mode = 6
                continue
            if not in_p:
                tm = _CM_HTML_TAG_RE.match(s)
                if (
                    tm
                    and tm.end() >= non_ws_end - p_s
                    and tm[0].lower() not in _CM_HTML_TYPE7_EXCLUDED
                ):
                    pop_containers(matched)
                    out.append(ln)
                    html_mode = 6
                    continue

        if not in_p:
            pop_containers(matched)
        para_prefixes.append(ln[:pos])
        para_lines.append(ln[pos:])

    if not flush_para():
        return None
    return "\n".join(out)


def _strip_intraword_emphasis(text: str, *, _single_block: bool = False) -> str | None:
    """Strip balanced inline emphasis runs that split words and reject GFM strikethrough in O(N)."""
    if not any(ch in text for ch in _INTRA_EMPH_CHARS):
        return text
    if not _single_block and "\n" in text:
        return _strip_cm_blocks(text)
    n = len(text)
    left_word = [False] * (n + 1)
    prev_alnum = False
    for i, ch in enumerate(text):
        if ch.isalnum():
            prev_alnum = True
        elif ch == "'" or _is_ignorable(ch) or ch in _INTRA_EMPH_CHARS:
            pass
        else:
            prev_alnum = False
        left_word[i + 1] = prev_alnum
    right_word = [False] * (n + 1)
    next_alnum = False
    for i in range(n - 1, -1, -1):
        ch = text[i]
        if ch.isalnum():
            next_alnum = True
        elif ch == "'" or _is_ignorable(ch) or ch in _INTRA_EMPH_CHARS:
            pass
        else:
            next_alnum = False
        right_word[i] = next_alnum

    ticks_by_len: dict[int, deque[int]] = {}
    if "`" in text:
        for m in _BACKTICK_RUN_RE.finditer(text):
            ticks_by_len.setdefault(m.end() - m.start(), deque()).append(m.start())

    remove = [False] * n
    changed = False

    # Phase 1: resolve CommonMark escapes, code spans, raw HTML/autolinks, and link/image barriers in O(N).
    opaque: list[tuple[int, int]] = []
    barriers: list[tuple[int, int]] = []
    if any(ch in text for ch in "\\`<[]"):
        last_gt = text.rfind(">")
        last_comment = text.rfind("-->")
        last_cdata = text.rfind("]]>")
        last_rparen = text.rfind(")")
        last_dquote = text.rfind('"')
        last_squote = text.rfind("'")
        brackets: list[list[int]] = []
        p1_skip = 0
        for m in _CM_SCAN_TOKEN_RE.finditer(text):
            pos = m.start()
            end = m.end()
            if end <= p1_skip:
                continue
            if pos < p1_skip:
                pos = p1_skip
            ch = text[pos]
            if ch == "\\":
                if pos + 1 < n and not text[pos + 1].isspace():
                    opaque.append((pos, pos + 2))
                    p1_skip = pos + 2
                continue
            if ch == "`":
                orig_len = end - pos
                q = ticks_by_len.get(orig_len)
                if q:
                    while q and q[0] <= pos:
                        q.popleft()
                    if q:
                        close_pos = q.popleft()
                        close_end = close_pos + orig_len
                        if left_word[pos] or right_word[close_end]:
                            for k in range(pos, end):
                                remove[k] = True
                            for k in range(close_pos, close_end):
                                remove[k] = True
                            changed = True
                        opaque.append((pos, close_end))
                        p1_skip = close_end
                continue
            if ch == "<":
                html_end = _match_cm_angle(text, pos, last_gt, last_comment, last_cdata)
                if html_end is not None:
                    opaque.append((pos, html_end))
                    p1_skip = html_end
                continue
            if ch == "!" or ch == "[":
                brackets.append([end, 1 if ch == "!" else 0, 0])
                continue
            if brackets:
                open_inner, is_img, has_link = brackets.pop()
                if (is_img or not has_link) and pos + 1 < n and text[pos + 1] == "(":
                    tail_end = _match_cm_link_tail(
                        text, pos + 1, last_rparen, last_dquote, last_squote,
                    )
                    if tail_end is not None:
                        if not is_img and brackets:
                            brackets[-1][2] = 1
                        if open_inner < pos:
                            barriers.append((open_inner, pos))
                        opaque.append((pos + 1, tail_end))
                        p1_skip = tail_end
                        continue
                if has_link and brackets:
                    brackets[-1][2] = 1

    # Phase 2: evaluate emphasis and GFM strikethrough within each isolated barrier scope in O(N).
    def new_scope() -> tuple[dict[str, list[list[int]]], dict[str, list[int]], list[int]]:
        return (
            {k: [] for k in ("*", "_", "_cm", "~")},
            {k: [0] * 6 for k in ("*", "_", "_cm", "~")},
            [],
        )

    events: list[tuple[int, int]] = []
    for b_open, b_close in barriers:
        events.append((b_open, 1))
        events.append((b_close, 0))
    events.sort()

    scopes = [new_scope()]
    openers, bottoms, strike_stack = scopes[-1]

    def match_delim(
        key: str, pos: int, orig_len: int, can_open: int, can_close: int,
        *, strip_intra: bool, cross_other: str | None = None,
    ) -> None:
        nonlocal changed
        stack = openers[key]
        rem = orig_len
        if can_close:
            b_idx = can_open * 3 + (orig_len % 3)
            b_arr = bottoms[key]
            while rem > 0:
                floor = b_arr[b_idx]
                idx = len(stack) - 1
                while idx >= floor:
                    _, _, o_orig, o_close = stack[idx]
                    if (
                        (can_open or o_close)
                        and (o_orig + orig_len) % 3 == 0
                        and not (o_orig % 3 == 0 and orig_len % 3 == 0)
                    ):
                        idx -= 1
                        continue
                    break
                if idx < floor:
                    b_arr[b_idx] = len(stack)
                    break
                opener = stack[idx]
                open_end = opener[0] + opener[1]
                take = min(opener[1], rem)
                o_s = open_end - take
                c_e = pos + take
                if strip_intra and (left_word[o_s] or right_word[c_e]):
                    for k in range(o_s, open_end):
                        remove[k] = True
                    for k in range(pos, c_e):
                        remove[k] = True
                    changed = True
                if cross_other is not None:
                    while strike_stack and strike_stack[-1] > opener[0]:
                        strike_stack.pop()
                    os_stack = openers[cross_other]
                    while os_stack and os_stack[-1][0] > opener[0]:
                        os_stack.pop()
                    ob = bottoms[cross_other]
                    od = len(os_stack)
                    for k in range(6):
                        if ob[k] > od:
                            ob[k] = od
                del stack[idx + 1:]
                opener[1] -= take
                if opener[1] == 0:
                    stack.pop(idx)
                depth = len(stack)
                for k in range(6):
                    if b_arr[k] > depth:
                        b_arr[k] = depth
                pos += take
                rem -= take
        if rem > 0 and can_open:
            stack.append([pos, rem, orig_len, can_close])

    op_idx = 0
    ev_idx = 0
    for m in _INTRA_EMPH_TOKEN_RE.finditer(text):
        pos = m.start()
        end = m.end()
        while op_idx < len(opaque) and opaque[op_idx][1] <= pos:
            op_idx += 1
        if op_idx < len(opaque) and opaque[op_idx][0] < end:
            if opaque[op_idx][1] >= end:
                continue
            pos = opaque[op_idx][1]
        while ev_idx < len(events) and events[ev_idx][0] <= pos:
            _, kind = events[ev_idx]
            if kind == 1:
                scopes.append(new_scope())
            else:
                scopes.pop()
            openers, bottoms, strike_stack = scopes[-1]
            ev_idx += 1
        ch = text[pos]
        if ch in "\\`":
            continue
        if ch.isspace():
            openers["_"].clear()
            bottoms["_"] = [0] * 6
            continue
        orig_len = end - pos
        before_ws = pos == 0 or text[pos - 1].isspace()
        after_ws = end == n or text[end].isspace()
        before_punct = not before_ws and _is_cm_punct(text[pos - 1])
        after_punct = not after_ws and _is_cm_punct(text[end])
        left_flank = not after_ws and (not after_punct or before_ws or before_punct)
        right_flank = not before_ws and (not before_punct or after_ws or after_punct)
        if ch == "~" and orig_len >= 2:
            if right_flank and strike_stack:
                return None
            if left_flank:
                strike_stack.append(pos)
            continue
        can_close = 1 if not before_ws else 0
        can_open = 1 if not after_ws else 0
        if ch == "*":
            match_delim(
                "*", pos, orig_len, int(left_flank), int(right_flank),
                strip_intra=True, cross_other="_cm",
            )
        elif ch == "_":
            cm_open = 1 if (left_flank and (not right_flank or before_punct)) else 0
            cm_close = 1 if (right_flank and (not left_flank or after_punct)) else 0
            match_delim(
                "_cm", pos, orig_len, cm_open, cm_close,
                strip_intra=False, cross_other="*",
            )
            match_delim(
                "_", pos, orig_len, can_open, can_close,
                strip_intra=True,
            )
        else:
            match_delim(
                "~", pos, orig_len, can_open, can_close,
                strip_intra=True,
            )
    if not changed:
        return text
    return "".join(ch for idx, ch in enumerate(text) if not remove[idx])


def _reconstruct_obfuscated(masked: str) -> str | None:
    """Return None on unconditional obfuscated disqualifiers, else rebuild context-sensitive ones."""
    out: list[str] = []
    prev_ign = False
    for ch in masked:
        if _is_ignorable(ch):
            if not prev_ign:
                out.append("\ufdd0")
                prev_ign = True
        else:
            out.append(ch)
            prev_ign = False
    if _CONDITIONAL_OBF_RE.search("".join(out).replace("\n", " ").lower()):
        return None
    n = len(masked)
    pos = 0
    edits: list[tuple[int, int, str]] = []
    while pos < n:
        if not masked[pos].isalnum():
            pos += 1
            continue
        chunks: list[tuple[int, int, str]] = []
        ign_prefix: list[int] = []
        ign_count = 0
        while pos < n:
            if masked[pos] == "'":
                chunks.append((pos, pos + 1, "'"))
                ign_prefix.append(ign_count)
                pos += 1
            else:
                start = pos
                while pos < n and masked[pos].isalnum():
                    pos += 1
                if pos > start:
                    chunks.append((start, pos, masked[start:pos]))
                    ign_prefix.append(ign_count)
            sep_start = pos
            while pos < n and _is_ignorable(masked[pos]):
                pos += 1
            if pos > sep_start:
                ign_count += 1
            elif pos >= n or not (masked[pos].isalnum() or masked[pos] == "'"):
                break
        priority_hits: list[tuple[int, int, str]] = []
        fallback_hits: list[tuple[int, int, str]] = []
        for i in range(len(chunks) - 1):
            merged = chunks[i][2]
            for j in range(i + 1, min(len(chunks), i + _OBFUSCATED_MAX_CHUNKS)):
                merged += chunks[j][2]
                if ign_prefix[j] <= ign_prefix[i]:
                    continue
                low = merged.lower()
                if low in _QUALIFIERS:
                    return None
                if _CONTRACTION_RE.fullmatch(low):
                    if _NEGATIVE_BASE.get(low, low.removesuffix("n't")) in _NONASSERTION_MARKERS:
                        return None
                    priority_hits.append((i, j, merged))
                elif low in _OBFUSCATED_WORDS:
                    target = fallback_hits if low in _SUBJECT_VERBS else priority_hits
                    target.append((i, j, merged))
        used = [False] * len(chunks)
        chosen: list[tuple[int, int, str]] = []
        for bucket in (priority_hits, fallback_hits):
            for ci, cj, word in bucket:
                if not any(used[ci:cj + 1]):
                    used[ci:cj + 1] = [True] * (cj + 1 - ci)
                    chosen.append((chunks[ci][0], chunks[cj][1], word))
        if chosen:
            chosen.sort()
            edits.extend(chosen)
    if not edits:
        return ""
    parts: list[str] = []
    cursor = 0
    for s, e, word in edits:
        parts.append(masked[cursor:s])
        parts.append(word)
        cursor = e
    parts.append(masked[cursor:])
    return "".join(parts)


def _extend_token_end(text: str, end: int, limit: int, pattern: Any) -> int:
    while end < limit:
        ch = text[end]
        if unicodedata.category(ch) in {"Mn", "Mc"} and ch not in _IGNORABLE_MARKS:
            end += 1
            nxt = pattern.match(text, end, limit)
            if nxt:
                end = nxt.end()
        elif ch in _WORD_JOINERS and not text[end - 1].isascii():
            j = end + 1
            while j < limit and text[j] in _WORD_JOINERS:
                j += 1
            if j >= limit or text[j].isascii():
                break
            nxt = pattern.match(text, j, limit)
            if not nxt:
                break
            end = nxt.end()
        else:
            break
    return end


def _iter_lex_tokens(
    text: str, start: int = 0, end: int | None = None, *, pattern: Any = None,
) -> Iterator[str]:
    """Yield lexical tokens while keeping combining marks and medial joiners attached."""
    pat = _LEX_TOKEN_RE if pattern is None else pattern
    limit = len(text) if end is None else end
    pos = start
    while pos < limit:
        m = pat.search(text, pos, limit)
        if not m:
            break
        tok_end = _extend_token_end(text, m.end(), limit, pat)
        yield text[m.start():tok_end]
        pos = tok_end


def _is_lex_token(text: str, start: int, end: int) -> bool:
    m = _LEX_TOKEN_RE.match(text, start, end)
    return m is not None and _extend_token_end(text, m.end(), end, _LEX_TOKEN_RE) == end
_DELIMITER = re.compile(r"""\*+|_+|`+|~+|[\[\]()"']""")
_CLOSE = {"[": "]", "(": ")", '"': '"', "'": "'"}
_EMPHASIS = frozenset("*_`")


def _peel_wrapped_span(
    text: str,
    start: int = 0,
    *,
    _allow_quotes: bool = True,
    _cache: dict[tuple[Any, ...], Any] | None = None,
) -> tuple[int, int, int] | None:
    """Return ``(span_start, span_end, rest_start)`` for one balanced leading span."""
    key = (start, _allow_quotes)
    if _cache is not None and key in _cache:
        cached = _cache[key]
        if cached is not None:
            return None if (text[start] not in "[(" and text[cached[0]:cached[0] + 1].isspace()) else cached
        if not _allow_quotes:
            return None
        return _peel_wrapped_span(text, start, _allow_quotes=False, _cache=_cache)
    first = _DELIMITER.match(text, start)
    if not first or first[0] in {"]", ")"}:
        return None
    opening = first[0]
    if not _allow_quotes and opening in {"'", '"'}:
        return None
    # A list bullet can't open emphasis. Paired brackets allow inner spaces.
    if opening[0] not in "[(" and (first.end() >= len(text) or text[first.end()].isspace()):
        if _cache is not None and opening[0] in "*_`~":
            _cache[("skip", start)] = first.end()
        return None
    need = _CLOSE.get(opening, opening)
    stack = [(start, first.end(), need)]
    max_close = 0
    seen_top: dict[int, list[tuple[int, int]]] = {}
    hit_tail = False

    def _commit_reach(
        ost: int, cl: str, target_pos: int | None, target_w: int,
    ) -> None:
        assert _cache is not None
        entries = seen_top.pop(ost, None)
        if not entries:
            return
        ch = cl[0]
        if ch in "*_`~":
            mono: list[tuple[int, int | None]] = [(target_w, target_pos)]
            for p, cw in reversed(entries):
                while mono[-1][1] is not None and mono[-1][0] <= cw:
                    mono.pop()
                tw, tp = mono[-1]
                _cache[("reach", p, ch, _allow_quotes)] = (cw, tp, tw)
                if cw > 0:
                    mono.append((cw, p))
        else:
            end_val = None if target_pos is None else target_pos + len(cl)
            for p, _ in entries:
                _cache[("tail", p, cl, _allow_quotes)] = end_val

    scan_pos = first.end()
    while (token := _DELIMITER.search(text, scan_pos)) is not None:
        scan_pos = token.end()
        if _cache is not None:
            top_ost, top_oend, top_cl = stack[-1]
            if token.start() > top_oend:
                if top_cl[0] in "*_`~":
                    rch = top_cl[0]
                    need = len(top_cl)
                    cur_pos = token.start()
                    rc = _cache.get(("reach", cur_pos, rch, _allow_quotes))
                    if rc is not None and need > rc[0]:
                        while True:
                            rmw, tpos, tw = rc
                            if tpos is None:
                                if rmw > 0 and top_ost in seen_top:
                                    seen_top[top_ost].append((cur_pos, rmw))
                                _commit_reach(top_ost, top_cl, None, 0)
                                hit_tail = True
                                break
                            if need <= tw:
                                if rmw > 0 and top_ost in seen_top:
                                    seen_top[top_ost].append((cur_pos, rmw))
                                _commit_reach(top_ost, top_cl, tpos, tw)
                                stack.pop()
                                end = tpos + need
                                res = (top_oend, tpos, end)
                                _cache[(top_ost, _allow_quotes)] = res
                                if not stack:
                                    return res
                                scan_pos = end
                                break
                            seen_top.setdefault(top_ost, []).append((cur_pos, rmw))
                            nxt = _cache.get(("reach", tpos, rch, _allow_quotes))
                            if nxt is None:
                                scan_pos = tpos
                                break
                            cur_pos = tpos
                            rc = nxt
                        if hit_tail:
                            break
                        continue
                else:
                    tkey = ("tail", token.start(), top_cl, _allow_quotes)
                    if tkey in _cache:
                        end = _cache[tkey]
                        _commit_reach(
                            top_ost, top_cl,
                            None if end is None else end - len(top_cl), 0,
                        )
                        if end is not None:
                            stack.pop()
                            res = (top_oend, end - len(top_cl), end)
                            _cache[(top_ost, _allow_quotes)] = res
                            if not stack:
                                return res
                            scan_pos = end
                            continue
                        hit_tail = True
                        break
        mark = token[0]
        before = text[token.start() - 1]
        after = text[token.end():token.end() + 1]
        if (mark == "'" or mark[0] == "_") and before.isalnum() and after.isalnum():
            if _cache is not None and token.start() > stack[-1][1]:
                seen_top.setdefault(stack[-1][0], []).append((token.start(), 0))
            continue
        if not _allow_quotes and mark in {"'", '"'}:
            if _cache is not None and token.start() > stack[-1][1]:
                seen_top.setdefault(stack[-1][0], []).append((token.start(), 0))
            continue
        if stack[-1][2] in {"'", '"'}:
            if mark != stack[-1][2]:
                if _cache is not None and token.start() > stack[-1][1]:
                    seen_top.setdefault(stack[-1][0], []).append((token.start(), 0))
                continue
            # A quoted word after whitespace can itself open a nested quote.
            can_close = not (before.isspace() and after.isalnum())
        else:
            can_close = mark in {")", "]"} or (
                token.start() > stack[-1][1] and not before.isspace()
            )
        m_pos = 0
        if can_close:
            span_res: tuple[int, int, int] | None = None
            while stack and mark.startswith(stack[-1][2], m_pos):
                ost, oend, cl = stack.pop()
                tpos = token.start() + m_pos
                tw = len(mark) - m_pos
                m_pos += len(cl)
                end = token.start() + m_pos
                span_res = (oend, tpos, end)
                if _cache is not None:
                    _cache[(ost, _allow_quotes)] = span_res
                    _commit_reach(ost, cl, tpos, tw)
            if not stack:
                return span_res
            if (len(stack) == 1 and m_pos < len(mark)
                    and mark[m_pos] == opening[0] and opening[0] in "*_`~"):
                rem_len = len(mark) - m_pos
                if rem_len > max_close:
                    max_close = rem_len
        if m_pos < len(mark):
            cur_ost, cur_oend, cur_cl = stack[-1]
            rem_pos = token.start() + m_pos
            if _cache is not None and rem_pos > cur_oend:
                cw = (
                    len(mark) - m_pos
                    if (cur_cl[0] in "*_`~" and can_close and mark[m_pos] == cur_cl[0])
                    else 0
                )
                seen_top.setdefault(cur_ost, []).append((rem_pos, cw))
            rem_ch = mark[m_pos]
            if rem_ch in {")", "]"}:
                break
            # A quoted assignment may start with whitespace.
            if (rem_ch not in "[(" and after.isspace()
                    and not (rem_ch in {"'", '"'} and before == "=")):
                continue
            if _cache is not None and _cache.get((rem_pos, _allow_quotes), False) is None:
                break
            rem = mark if m_pos == 0 else mark[m_pos:]
            stack.append((rem_pos, token.end(), _CLOSE.get(rem, rem)))
    if _cache is not None:
        if opening[0] in "*_`~" and not hit_tail and first.end() - max_close > start:
            skip_to = first.end() - max_close
            prev_skip = _cache.get(("skip", start))
            _cache[("skip", start)] = skip_to if prev_skip is None else min(prev_skip, skip_to)
        for ost, _, cl in stack:
            _cache[(ost, _allow_quotes)] = None
            _commit_reach(ost, cl, None, 0)
    # Retry with literal quotes if an unmatched inner quote blocked balancing.
    return _peel_wrapped_span(text, start, _allow_quotes=False, _cache=_cache) if _allow_quotes else None


def _peel_wrapped_head(text: str) -> tuple[str, str] | None:
    """Split one balanced leading span from its untouched suffix."""
    span = _peel_wrapped_span(text)
    return (text[span[0]:span[1]], text[span[2]:]) if span else None


def _unwrap_nested_bounds(
    text: str,
    s: int,
    e: int,
    cache: dict[tuple[Any, ...], Any],
    *,
    emphasis_only: bool = False,
    keep_brackets: bool = False,
) -> tuple[int, int]:
    """Unwrap complete enclosing layers in O(N) using the shared span cache."""
    while s < e:
        while s < e and text[s].isspace():
            s += 1
        while e > s and text[e - 1].isspace():
            e -= 1
        if (
            s >= e
            or (emphasis_only and text[s] not in _EMPHASIS)
            or (keep_brackets and text[s] in "[(")
        ):
            break
        wrapped = _peel_wrapped_span(text, s, _cache=cache)
        if not wrapped or wrapped[2] != e:
            break
        s, e = wrapped[0], wrapped[1]
    return s, e


def _unwrap_leading_emphasis(text: str) -> str:
    """Remove presentation markup only. Preserve casing and scope prefixes."""
    text = text.strip()
    if not text or text[0] not in _EMPHASIS:
        return text
    cache: dict[tuple[Any, ...], Any] = {}
    wrapped = _peel_wrapped_span(text, 0, _cache=cache)
    if not wrapped:
        return text
    s, e, after_pos = wrapped
    rest = text[after_pos:]
    if rest and (not rest[0].isspace() or _FRAME_SEPARATOR.match(rest, len(rest) - len(rest.lstrip()))):
        return text
    us, ue = _unwrap_nested_bounds(text, s, e, cache, emphasis_only=True)
    return text[us:ue] + rest


_REVERSE_BRACKETS = str.maketrans("[]()", "][)(")


def _is_url_scheme_sep(text: str, pos: int, limit: int) -> bool:
    return text.startswith("://", pos) and pos + 3 < limit and text[pos + 3].isalnum()


def _scan_label(
    label: str, start: int, end: int, *, is_frame: bool, start_seg: int = 2,
    contraction_openers: bool = False,
    cache: dict[tuple[Any, ...], Any] | None = None,
    span_end: int | None = None,
) -> tuple[bool, int | None]:
    """Scan a label once, returning ``(disqualifies, first_hard_sep)``."""
    seg = start_seg
    prev_word = False
    word_cap = False
    prev_cap = False
    just_closed = False
    last_tok = ""
    emph_stack: list[tuple[str, int]] = []
    br_subj: list[bool] = []
    first_sep: int | None = None
    match_end = end if span_end is None else span_end
    pos = start
    pat = _ASSERTION_WORD_RE if contraction_openers else _LEX_TOKEN_RE
    while pos < end:
        ch = label[pos]
        if ch.isspace():
            if ch == "\n":
                if first_sep is None:
                    first_sep = pos
                seg = 2
                word_cap = False
                emph_stack.clear()
                br_subj.clear()
            prev_word = False
            just_closed = False
            last_tok = ""
            pos += 1
            continue
        m = pat.match(label, pos, end)
        if m:
            tok_end = _extend_token_end(label, m.end(), end, pat)
            raw = label[pos:tok_end]
            low = raw.lower()
            tok = (
                _NEGATIVE_BASE.get(low, low.removesuffix("n't"))
                if contraction_openers
                else low
            )
            if tok in _QUALIFIERS:
                return True, None
            if seg and tok in _NONASSERTION_OPENERS and (
                seg == 2
                or raw != low
                or tok not in _SUBJECT_VERBS
                or _is_inverted_question_tail(label, tok_end, tok)
                or (emph_stack and _is_named_question_tail(label, tok_end, end, emph_stack[0][1], tok))
            ):
                return True, None
            if is_frame and tok in _FRAME_DISQUALIFIERS:
                return True, None
            if last_tok.endswith("."):
                last_tok += raw
            else:
                prev_cap = word_cap
                word_cap = raw[0].isupper()
                last_tok = raw
            seg = 0
            prev_word = True
            just_closed = False
            pos = tok_end
            continue
        if ch == ":" and prev_word and _is_url_scheme_sep(label, pos, end):
            prev_word = False
            word_cap = False
            just_closed = False
            last_tok = ""
            pos += 3
            continue
        if ch in _HARD_LABEL_SEP or ch in _CLAUSE_TERMINATORS or ch in "[(—–":
            if first_sep is None:
                first_sep = pos
            if ch in "[(":
                br_subj.append(seg == 0)
            else:
                br_subj.clear()
            seg = 2
            prev_word = False
            word_cap = False
            just_closed = False
            last_tok = ""
            emph_stack.clear()
            pos += 1
            continue
        if ch in "])":
            if br_subj:
                seg = 1 if br_subj.pop() else 2
            elif seg == 0:
                seg = 1
            prev_word = False
            word_cap = False
            just_closed = False
            last_tok = ""
            emph_stack.clear()
            pos += 1
            continue
        if ch == "-" and pos + 1 < end and (
            label[pos + 1] == "-" or (not prev_word and label[pos + 1].isspace())
        ):
            if first_sep is None:
                first_sep = pos
            seg = 2
            prev_word = False
            word_cap = False
            just_closed = False
            last_tok = ""
            emph_stack.clear()
            br_subj.clear()
            j = pos + 1
            while j < end and label[j] == "-":
                j += 1
            pos = j
            continue
        if ch in _JOIN_CONNECTORS and prev_word and pos + 1 < end and label[pos + 1].isalnum():
            if ch == ".":
                last_tok += "."
            else:
                word_cap = False
                last_tok = ""
            just_closed = False
            pos += 1
            continue
        if ch == ".":
            j = pos + 1
            while j < end and label[j] == ".":
                j += 1
            if j == pos + 1:
                abbr_lim = _abbreviation_limit(last_tok + ".") if (prev_word and last_tok) else 0
                seg = 1 if (abbr_lim == 1 or (abbr_lim == 2 and prev_cap)) else 2
            else:
                seg = 2 if (prev_word or not word_cap) else 1
            prev_word = False
            word_cap = False
            just_closed = False
            last_tok = ""
            pos = j
            continue
        if ch in "*_`\"'":
            j = pos + 1
            if ch in _EMPHASIS:
                while j < end and label[j] == ch:
                    j += 1
            if ch == "_" and prev_word and j < end and label[j].isalnum():
                word_cap = False
                just_closed = False
                last_tok = ""
                pos = j
                continue
            run_str = label[pos:j]
            matched_close = False
            if (prev_word or just_closed) and emph_stack and run_str.startswith(emph_stack[-1][0]):
                m_pos = 0
                while emph_stack and run_str.startswith(emph_stack[-1][0], m_pos):
                    m_pos += len(emph_stack.pop()[0])
                matched_close = m_pos == len(run_str)
                if not matched_close:
                    word_cap = False
            elif not prev_word and j < end and not label[j].isspace():
                if cache is None:
                    cache = {}
                w = _peel_wrapped_span(label, pos, _cache=cache)
                if w is not None and w[2] <= match_end:
                    emph_stack.append((run_str, w[1]))
                    if seg >= 1 and ch in "\"'":
                        seg = 2
                    if label[j] == ".":
                        word_cap = False
                else:
                    word_cap = False
            else:
                word_cap = False
            if seg == 0:
                seg = 1
            prev_word = False
            just_closed = matched_close
            last_tok = ""
            pos = j
            continue
        if seg == 0:
            seg = 1
        prev_word = False
        word_cap = False
        just_closed = False
        last_tok = ""
        pos += 1
    if is_frame and _CONTRACTION_RE.search(label[start:end].lower()):
        return True, None
    return False, first_sep


def _label_disqualifies(label: str, *, is_frame: bool) -> bool:
    """A discarded frame must not reverse or qualify the remaining claim."""
    return _scan_label(label, 0, len(label), is_frame=is_frame)[0]


def _span_disqualifies(
    text: str, s: int, e: int, *, is_frame: bool, safe_from: dict[tuple[int, bool], int],
    start_seg: int = 2,
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> bool:
    """Memoize clean suffix boundaries so overlapping wrapped spans stay O(N)."""
    key = (e, is_frame)
    cut = safe_from.get(key)
    end = cut if (cut is not None and s <= cut <= e) else e
    bad, first_sep = _scan_label(
        text, s, end, is_frame=is_frame, start_seg=start_seg, contraction_openers=True,
        cache=cache, span_end=e,
    )
    if bad:
        return True
    if first_sep is not None:
        safe_from[key] = first_sep
    return False


def _preceded_by_word(text: str, idx: int) -> bool:
    while idx > 0 and text[idx - 1].isspace():
        idx -= 1
    while idx > 0 and text[idx - 1] in _EMPHASIS:
        idx -= 1
    while idx > 0 and unicodedata.category(text[idx - 1]) in {"Mn", "Mc"}:
        idx -= 1
    return idx > 0 and text[idx - 1].isalnum()


_FRAME_COLON_RE = re.compile(r"[:：]")


def _strip_prefix_frames(
    text: str, start: int, end: int, cache: dict[tuple[Any, ...], Any],
) -> str:
    """Strip benign leading list, bracket, punctuation, and colon frames in O(N)."""
    p = start
    while p < end:
        while p < end and text[p].isspace():
            p += 1
        if p >= end:
            break
        lm = _LIST_MARKER.match(text, p, end)
        if lm:
            p = lm.end()
            continue
        ch_p = text[p]
        if ch_p in "[(" or ch_p in _EMPHASIS:
            w = _peel_wrapped_span(text, p, _cache=cache)
            if w is not None and w[2] <= end:
                if ch_p in "[(":
                    p = w[2]
                    continue
                us, ue = _unwrap_nested_bounds(text, w[0], w[1], cache, emphasis_only=True)
                if us < ue and text[us] in "[(":
                    bw = _peel_wrapped_span(text, us, _cache=cache)
                    if bw is not None and bw[2] == ue:
                        p = w[2]
                        continue
        if not ch_p.isalnum():
            j_p = p + 1
            while j_p < end and not text[j_p].isalnum() and not text[j_p].isspace():
                j_p += 1
            if j_p < end and text[j_p].isspace():
                p = j_p
                continue
        cm = _FRAME_COLON_RE.search(text, p, end)
        if cm:
            p = cm.end()
            continue
        break
    return text[p:end]


def _qualified_tail(text: str) -> bool:
    """Peel successive balanced tags and dash comments from the right."""
    punctuation = " .,:：" + _CLAUSE_TERMINATORS + "…"
    end_idx = len(text.rstrip(punctuation))
    if not end_idx:
        return False
    reverse = text[:end_idx][::-1].translate(_REVERSE_BRACKETS)
    cache: dict[tuple[Any, ...], Any] = {}
    seps = [i for i, ch in enumerate(text[:end_idx]) if ch in ",;"]
    dashes = [(m.start(), m.end()) for m in _DASH.finditer(text, 0, end_idx)]
    n = len(reverse)
    prev_dash_start = [-1] * (n + 1)
    if dashes:
        cur_ds = -1
        di = 0
        for idx in range(n + 1):
            while di < len(dashes) and dashes[di][1] <= idx:
                cur_ds = dashes[di][0]
                di += 1
            prev_dash_start[idx] = cur_ds
    sep_ptr = len(seps) - 1
    dash_ptr = len(dashes) - 1
    lex_idx: tuple[list[int], list[int], list[int]] | None = None

    def _get_lex_idx() -> tuple[list[int], list[int], list[int]]:
        nonlocal lex_idx
        if lex_idx is None:
            starts: list[int] = []
            ends: list[int] = []
            disq_pf = [0]
            pos_t = 0
            while pos_t < n:
                mt = _ASSERTION_WORD_RE.search(text, pos_t, n)
                if not mt:
                    break
                te = _extend_token_end(text, mt.end(), n, _ASSERTION_WORD_RE)
                starts.append(mt.start())
                ends.append(te)
                t_low = text[mt.start():te].lower()
                disq_pf.append(
                    disq_pf[-1]
                    + int(t_low in _FRAME_DISQUALIFIERS or bool(_CONTRACTION_RE.fullmatch(t_low)))
                )
                pos_t = te
            lex_idx = (starts, ends, disq_pf)
        return lex_idx

    fwd_cache: dict[tuple[Any, ...], Any] = {}
    rpos = 0
    r_lim = n
    emph_cont = False
    while rpos < r_lim:
        while rpos < r_lim and reverse[rpos] in punctuation:
            if not reverse[rpos].isspace():
                emph_cont = False
            rpos += 1
        if rpos >= r_lim:
            break
        tok_ch = reverse[rpos]
        wrapped = _peel_wrapped_span(reverse, rpos, _cache=cache)
        tail_seg = 2
        if wrapped and wrapped[2] <= r_lim:
            s, e, after_rpos = wrapped
            left_bound = n - r_lim
            pre_idx = n - after_rpos
            while pre_idx > left_bound and text[pre_idx - 1].isspace():
                pre_idx -= 1
            if tok_ch in _EMPHASIS and prev_dash_start[n - after_rpos] < left_bound:
                starts, ends, disq_pf = _get_lex_idx()
                lo = bisect.bisect_left(starts, n - e)
                hi = bisect.bisect_right(ends, n - s)
                tok_cnt = hi - lo
                if disq_pf[hi] > disq_pf[lo] and (tok_cnt >= 2 or emph_cont):
                    if pre_idx == left_bound:
                        if tok_cnt >= 2:
                            rpos, r_lim, emph_cont = s, e, False
                            continue
                    elif pre_idx < n - after_rpos:
                        pref = _strip_prefix_frames(text, left_bound, n - after_rpos, fwd_cache).strip()
                        if not pref:
                            if tok_cnt >= 2:
                                rpos, r_lim, emph_cont = s, e, False
                                continue
                        else:
                            pref_toks = list(_iter_lex_tokens(pref))
                            pref_pe = pref.rstrip("*_`")
                            al = (
                                _abbreviation_limit(pref_pe.rsplit(None, 1)[-1].lstrip("*_`"))
                                if pref_pe.endswith(".")
                                else 0
                            )
                            has_abbr = al == 1 or (
                                al == 2 and len(pref_toks) >= 2 and pref_toks[-2][0].isupper()
                            )
                            if _preceded_by_word(text, n - after_rpos) or has_abbr:
                                first_raw = text[starts[lo]:ends[lo]]
                                if (
                                    first_raw[0].islower()
                                    and first_raw.lower() not in _TAIL_STATUS_PREFIXES
                                    and pref_toks
                                    and (
                                        (len(pref_toks) == 2 and pref_toks[0].lower() in {"the", "a", "an"})
                                        or all(w[0].isupper() for w in pref_toks)
                                    )
                                ):
                                    rpos, r_lim, emph_cont = s, e, False
                                    continue
            emph_cont = tok_ch in _EMPHASIS
            rpos = after_rpos
            tag = reverse[s:e]
            if _preceded_by_word(text, n - rpos):
                tail_seg = 1
        else:
            emph_cont = False
            # Collect short comments provisionally. An ordinary comma
            # correction is part of the claim unless the chain has a frame.
            b_end = n - rpos
            while sep_ptr >= 0 and seps[sep_ptr] >= b_end:
                sep_ptr -= 1
            while dash_ptr >= 0 and dashes[dash_ptr][1] > b_end:
                dash_ptr -= 1
            last_dash_start = dashes[dash_ptr][0] if dash_ptr >= 0 else -1
            p = sep_ptr
            comments: list[tuple[int, int]] = []
            framed = False
            while p >= 0:
                sep = seps[p]
                if last_dash_start > sep:
                    break
                tok_count = 0
                for _ in _iter_lex_tokens(text, sep + 1, b_end):
                    tok_count += 1
                    if tok_count > 4:
                        break
                if not 1 <= tok_count <= 4:
                    break
                comments.append((sep + 1, b_end))
                b_end = sep
                p -= 1
                while b_end > 0 and text[b_end - 1] in punctuation:
                    b_end -= 1
                while p >= 0 and seps[p] >= b_end:
                    p -= 1
                if b_end > 0 and text[b_end - 1] in ")]*`_~\"'":
                    framed = True
                    break
            if comments and framed:
                if any(_label_disqualifies(text[cs:ce], is_frame=True) for cs, ce in comments):
                    return True
                rpos = n - b_end
                continue
            if dash_ptr < 0:
                break
            d_start, d_end = dashes[dash_ptr]
            tag = reverse[rpos:n - d_end]
            rpos = n - d_start
        if _scan_label(tag[::-1].translate(_REVERSE_BRACKETS), 0, len(tag), is_frame=True, start_seg=tail_seg)[0]:
            return True
    return False


_INITIALISM_RE = re.compile(r"(?:[A-Z]\.){2,}")
_SUBJECT_ABBREVIATIONS = frozenset({"inc", "corp", "ltd", "co", "jr", "sr"})


def _abbreviation_limit(tok: str) -> int:
    if _INITIALISM_RE.fullmatch(tok):
        return 1
    if tok[0].isupper() and tok[:-1].lower() in _SUBJECT_ABBREVIATIONS:
        return 2
    return 0


def _opener_word(word: str) -> str:
    word = word.strip("'")
    if word.endswith("n't"):
        return _NEGATIVE_BASE.get(word, word.removesuffix("n't"))
    return word.partition("'")[0]


_INVERTED_SUBJECTS = frozenset({
    "i", "you", "he", "she", "it", "we", "they", "there",
    "this", "that", "these", "those",
    "anyone", "anybody", "everyone", "everybody", "someone", "somebody", "nobody",
})
_DEMONSTRATIVE_DETERMINERS = frozenset({"this", "that", "these", "those"})
_COPULA_VERBS = frozenset({"is", "are", "was", "were", "am"})
_TAIL_WORD_RE = re.compile(r"[^\W_]+(?:'[^\W_]*)*")


_CLAUSE_TERMINATORS = "!;！。；．"
_TAIL_CLAUSE_BREAKS = _CLAUSE_TERMINATORS + "\n"


def _collapse_ws(text: str) -> str:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs: list[str] = []
    cur: list[str] = []
    for line in norm.split("\n"):
        if all(ch.isspace() or _is_ignorable(ch) for ch in line):
            if cur:
                paragraphs.append(" ".join(" ".join(cur).split()))
                cur.clear()
        else:
            cur.append(line)
    if cur:
        paragraphs.append(" ".join(" ".join(cur).split()))
    return "\n".join(paragraphs)


def _is_inverted_question_tail(text: str, pos: int, verb: str = "") -> bool:
    m1 = _TAIL_WORD_RE.search(text, pos)
    if not m1 or any(ch in _TAIL_CLAUSE_BREAKS for ch in text[pos:m1.start()]):
        return False
    low1 = m1[0].lower()
    if low1 not in _INVERTED_SUBJECTS:
        return False
    if verb in _COPULA_VERBS and low1 in _DEMONSTRATIVE_DETERMINERS:
        m2 = _TAIL_WORD_RE.search(text, m1.end())
        if m2:
            low2 = m2[0].lower()
            base2 = low2.partition("'")[0]
            if (
                low2.endswith(("'s", "s'"))
                and base2 not in _INVERTED_SUBJECTS
                and base2 not in _NONASSERTION_OPENERS
            ):
                m3 = _TAIL_WORD_RE.search(text, m2.end())
                if m3 and _opener_word(m3[0].lower()) not in _NONASSERTION_OPENERS:
                    m4 = _TAIL_WORD_RE.search(text, m3.end())
                    if m4 is None:
                        return False
                    gap = text[m3.end():m4.start()]
                    if "!" in gap and any(ch.isspace() for ch in gap):
                        return False
    return True


def _only_ws_or_emph(text: str, start: int, end: int) -> bool:
    return all(ch.isspace() or ch in _EMPHASIS for ch in text[start:end])


def _skip_subject_dot(text: str, start: int, end: int, tok: str, limit: int) -> int:
    if tok[-1].isdigit() and end + 1 < limit and text[end] == "." and text[end + 1].isdigit():
        return end + 1
    im = _INITIALISM_RE.match(text, start, limit)
    if im:
        return im.end()
    if end < limit and text[end] == "." and _abbreviation_limit(tok + ".") > 0:
        return end + 1
    return end


def _is_named_question_tail(
    text: str, pos: int, limit: int, emph_end: int, verb: str = "",
) -> bool:
    """Detect an inverted subject + predicate after an emphasized auxiliary."""
    if verb in {"provided", "providing"}:
        return False
    m1 = _TAIL_WORD_RE.search(text, pos, limit)
    if not m1 or not _only_ws_or_emph(text, pos, m1.start()):
        return False
    w1 = m1[0]
    has_det = w1.lower() in DETERMINERS
    if not (w1[0].isupper() or has_det):
        return False
    scan_lim = emph_end if has_det else limit
    if has_det:
        m2 = _TAIL_WORD_RE.search(text, m1.end(), scan_lim)
        if not m2 or not _only_ws_or_emph(text, m1.end(), m2.start()):
            return False
        cur_start, cur_end, cur_tok = m2.start(), m2.end(), m2[0]
    else:
        cur_start, cur_end, cur_tok = m1.start(), m1.end(), w1
    while True:
        if cur_tok.lower().endswith(("'s", "s'")):
            break
        cur_end = _skip_subject_dot(text, cur_start, cur_end, cur_tok, scan_lim)
        if (
            cur_end + 2 < scan_lim
            and text[cur_end:cur_end + 2].lower() == "'s"
            and not text[cur_end + 2].isalnum()
        ):
            cur_end += 2
            break
        nxt = _TAIL_WORD_RE.search(text, cur_end, scan_lim)
        if not nxt or not _only_ws_or_emph(text, cur_end, nxt.start()):
            return False
        nw = nxt[0]
        if nw[0].isupper() or nw[0].isdigit():
            cur_start, cur_end, cur_tok = nxt.start(), nxt.end(), nw
            continue
        return nw[0].islower()
    m_sub = _TAIL_WORD_RE.search(text, cur_end, emph_end)
    if not m_sub or not _only_ws_or_emph(text, cur_end, m_sub.start()):
        return False
    cur_end = _skip_subject_dot(text, m_sub.start(), m_sub.end(), m_sub[0], emph_end)
    while True:
        nxt = _TAIL_WORD_RE.search(text, cur_end, emph_end)
        if not nxt or not _only_ws_or_emph(text, cur_end, nxt.start()):
            return False
        nw = nxt[0]
        if nw[0].isupper() or nw[0].isdigit():
            cur_end = _skip_subject_dot(text, nxt.start(), nxt.end(), nw, emph_end)
            continue
        return nw[0].islower()


def _has_period_opener(tok: str, *, shouting: bool = False, url_host: bool = False) -> bool:
    stripped = tok.rstrip(".")
    if "." not in stripped:
        return False
    parts = stripped.split(".")
    if _opener_word(parts[-1].lower()) in _NONASSERTION_OPENERS:
        return True
    if url_host and not tok.endswith(".") and "'" not in stripped:
        return False
    if (
        not shouting
        and len(parts) < 4
        and parts[0] == "WWW"
        and not tok.endswith(".")
        and all(p.isupper() and "'" not in p for p in parts)
    ):
        return False
    mixed_id = (
        not stripped.isupper()
        and all(p[:1].isupper() and "'" not in p for p in parts)
    )
    for i, part in enumerate(parts[1:-1], 1):
        low = part.lower()
        if part != low:
            word = _opener_word(low)
            if word in _NONASSERTION_OPENERS and not (
                mixed_id
                and word in _SUBJECT_VERBS
                and parts[i + 1].lower() not in _INVERTED_SUBJECTS
            ):
                return True
    return False


def _advance_hdr(hdr: int, tok: str) -> int:
    if "." in tok or "%" in tok:
        return 4
    toks = list(_iter_lex_tokens(tok.lower()))
    return 4 if not _NONASSERTION_OPENERS.isdisjoint(toks) else min(4, hdr + len(toks))


def _next_kept_state(ks: int, label: str) -> int:
    return 2 if (ks == 2 or _label_disqualifies(label, is_frame=True)) else 1


def _scan_frames(text: str) -> str | None:
    """Single-pass O(N) token scanner over leading frames."""
    n = len(text)
    shouting = text.isupper()
    sep_spans = [
        (m.start(), m.end())
        for m in _FRAME_SEPARATOR.finditer(text)
        if m.start() > 0 and not (
            m[0] == ":"
            and text[m.start() - 1].isalnum()
            and _is_url_scheme_sep(text, m.start(), n)
        )
    ]
    last_sep = sep_spans[-1][0] if sep_spans else -1
    sep_idx: list[int] = []
    if sep_spans:
        sep_idx = [len(sep_spans)] * (n + 1)
        prev = 0
        for i, (a, _) in enumerate(sep_spans):
            sep_idx[prev:a + 1] = [i] * (a + 1 - prev)
            prev = a + 1
    cache: dict[tuple[Any, ...], Any] = {}
    safe_from: dict[tuple[int, bool], int] = {}
    seen: set[tuple[int, int, int, int, int]] = set()
    pending: list[tuple[int, int, int, int, int]] = []

    def has_internal_sep(s: int, e: int) -> bool:
        if not sep_idx:
            return False
        idx = sep_idx[s]
        while idx < len(sep_spans) and sep_spans[idx][0] < e:
            a, b = sep_spans[idx]
            if text[a] != "-" or (a > s and b < e):
                return True
            idx += 1
        return False

    tail_punct = ".,:：" + _CLAUSE_TERMINATORS + "…"
    next_non_tail = [n] * (n + 1)
    for k in range(n - 1, -1, -1):
        next_non_tail[k] = (
            next_non_tail[k + 1]
            if (text[k].isspace() or text[k] in tail_punct)
            else k
        )
    tail_cache: dict[tuple[int, int], int] = {}

    def trailing_bracket_tail(p: int, limit: int) -> int:
        key = (p, limit)
        cached = tail_cache.get(key)
        if cached is not None:
            return cached
        disq = False
        work = [(p, limit)]
        while work:
            q, lim = work.pop()
            has_tag = False
            while q < lim:
                while q < lim and (text[q].isspace() or text[q] in tail_punct):
                    q += 1
                if q >= lim:
                    break
                w = _peel_wrapped_span(text, q, _cache=cache)
                if not w or w[2] > lim:
                    tail_cache[key] = 0
                    return 0
                if text[q] in "[(":
                    if not disq and _span_disqualifies(
                        text, w[0], w[1], is_frame=True, safe_from=safe_from, cache=cache,
                    ):
                        disq = True
                else:
                    work.append(_unwrap_nested_bounds(text, w[0], w[1], cache, keep_brackets=True))
                has_tag = True
                q = w[2]
            if not has_tag:
                tail_cache[key] = 0
                return 0
        res = -1 if disq else 1
        tail_cache[key] = res
        return res

    def run(
        start: int, ks: int, seg: int, hdr: int, subj: int, *, keep_body: bool,
    ) -> str | None:
        kept: list[str] = []
        glue = ""
        pos = start
        had_word = False
        after_abbr = False
        cur_limit = n
        bounds: list[tuple[int, int, int, bool, bool, bool, bool]] = []
        outer_term = True
        inner_word = False
        inner_framed = False
        body_words = 0

        while True:
            if not glue:
                ws = pos
                while pos < cur_limit and text[pos].isspace():
                    if text[pos] == "\n":
                        seg, subj, after_abbr = 3, 1, False
                    pos += 1
                if pos > ws:
                    had_word = False
                if pos >= cur_limit:
                    if not bounds:
                        break
                    pos, cur_limit, outer_seg, prev_word, prev_framed, outer_hdr4, outer_term = bounds.pop()
                    hdr = 4 if (outer_hdr4 or hdr >= 4) else 0
                    inner_seg = seg
                    if inner_seg < 2:
                        seg = outer_seg if outer_seg >= 3 else 1
                    if not (inner_framed and not inner_word):
                        subj = subj if (inner_word and inner_seg in {0, 3}) else 0
                    inner_word = inner_word if inner_framed else (prev_word or inner_word)
                    inner_framed = prev_framed or inner_framed
                    had_word = False
                    continue
                if not keep_body and not bounds:
                    st = (pos, ks, seg, hdr, subj)
                    if st in seen:
                        return ""
                    seen.add(st)
                sep = _FRAME_SEPARATOR.match(text, pos, cur_limit)
                if sep:
                    if (
                        sep[0] == ":"
                        and had_word
                        and ks != 2
                        and _is_url_scheme_sep(text, pos, cur_limit)
                    ):
                        if keep_body:
                            kept[-1] += "://"
                        seg, subj, had_word, after_abbr = 0, 0, False, False
                        pos += 3
                        continue
                    is_colon = sep[0] in {":", "："}
                    tail_kind = 0 if is_colon else trailing_bracket_tail(sep.end(), cur_limit)
                    if tail_kind < 0 or (tail_kind > 0 and not outer_term):
                        return None
                    is_tail = tail_kind > 0
                    if is_tail and body_words >= 2:
                        if ks == 2 and hdr <= 3 and body_words <= 3:
                            return None
                        break
                    if is_colon or (1 <= hdr <= 3) or is_tail:
                        if ks == 2:
                            return None
                        kept.clear()
                        body_words = 0
                        inner_word = False
                        inner_framed = True
                        ks, seg, hdr, subj, had_word, after_abbr = 0, 2, 0, 1, False, False
                        pos = sep.end()
                        continue
                    if hdr > 0:
                        if keep_body:
                            kept.append(sep[0])
                        seg, hdr, subj, had_word, after_abbr = 0, 0, 0, False, False
                        pos = sep.end()
                        continue
                    seg, subj, had_word, after_abbr = 2, 1, False, False
                    pos = sep.end()
                    continue
                if not had_word or text[pos] in "[(":
                    wrapped = _peel_wrapped_span(text, pos, _cache=cache)
                    if wrapped and wrapped[2] <= cur_limit:
                        s, e, after_pos = wrapped
                        is_bracket = text[pos] in "[("
                        us, ue = _unwrap_nested_bounds(
                            text, s, e, cache, keep_brackets=not is_bracket,
                        )
                        rest_ws = after_pos
                        while rest_ws < cur_limit and text[rest_ws].isspace():
                            rest_ws += 1
                        separator = _FRAME_SEPARATOR.match(text, rest_ws, cur_limit)
                        defer_dash = bool(
                            separator
                            and separator[0] not in {":", "："}
                            and not is_bracket
                            and trailing_bracket_tail(separator.end(), cur_limit) > 0
                        )
                        if defer_dash:
                            separator = None
                        link_dest = (
                            _peel_wrapped_span(text, after_pos, _cache=cache)
                            if (
                                ks == 0
                                and seg == 2
                                and text[pos] == "["
                                and after_pos < cur_limit
                                and text[after_pos] == "("
                            )
                            else None
                        )
                        is_md_link = link_dest is not None and link_dest[2] <= cur_limit
                        int_sep = has_internal_sep(us, ue)
                        after_term = next_non_tail[after_pos] >= cur_limit
                        terminal_wrap = ks == 0 and (defer_dash or after_term)
                        frame = bool(
                            separator
                            or (int_sep and not terminal_wrap)
                            or (
                                is_bracket
                                and (seg == 2 or ks == 0 or (seg == 3 and ks == 2))
                                and not is_md_link
                            )
                        )
                        check_frame = frame or (is_bracket and seg > 0)
                        span_seg = 1 if (
                            not frame
                            and seg != 3
                            and text[pos] in _EMPHASIS
                            and (_preceded_by_word(text, pos) or after_abbr)
                        ) else 2
                        is_glued = (
                            after_pos + 1 < cur_limit
                            and text[after_pos] == "-"
                            and text[after_pos + 1].isalnum()
                            and _is_lex_token(text, us, ue)
                        )
                        if frame or is_bracket or is_glued:
                            if (_span_disqualifies(
                                text, us, ue, is_frame=check_frame, safe_from=safe_from, start_seg=span_seg,
                                cache=cache,
                            )
                                    or (frame and ks == 2)):
                                return None
                            if separator:
                                kept.clear()
                                body_words = 0
                                inner_word = False
                                inner_framed = True
                                ks, seg, hdr, subj, had_word, after_abbr = 0, 2, 0, 1, False, False
                                pos = separator.end()
                            elif is_glued:
                                glue = text[us:ue]
                                after_abbr = False
                                pos = after_pos
                            elif frame:
                                kept.clear()
                                body_words = 0
                                inner_word = False
                                inner_framed = True
                                ks, seg, hdr, subj, had_word, after_abbr = (
                                    0, (3 if seg == 3 else 2), 0, 1, False, False,
                                )
                                pos = after_pos
                            else:
                                if keep_body:
                                    kept.append(text[us:ue] if is_md_link else text[pos:after_pos])
                                ks = 2 if (
                                    ks == 2
                                    or _span_disqualifies(
                                        text, us, ue, is_frame=True, safe_from=safe_from, cache=cache,
                                    )
                                ) else 1
                                inner_word = True
                                if seg < 2 or is_md_link:
                                    seg = 1
                                hdr, subj, had_word, after_abbr = (4 if hdr >= 4 else 0), 0, False, False
                                pos = after_pos
                            continue
                        bounds.append((after_pos, cur_limit, seg, inner_word, inner_framed, hdr >= 4, outer_term))
                        outer_term = outer_term and after_term
                        pos, cur_limit = us, ue
                        seg = 3 if seg == 3 else span_seg
                        inner_word = False
                        inner_framed = False
                        hdr, had_word, after_abbr = 0, False, False
                        continue
                    skip_to = cache.get(("skip", pos))
                    if skip_to is not None and pos < skip_to <= cur_limit:
                        if keep_body and ks != 0:
                            kept.append(text[pos:skip_to])
                        if seg == 0:
                            seg = 1
                        if ks != 0:
                            subj = 0
                        had_word, after_abbr = False, False
                        pos = skip_to
                        continue
                lm = _LIST_MARKER.match(text, pos, cur_limit)
                if lm:
                    if keep_body and ks != 0:
                        kept.append(lm[0])
                    seg, hdr, subj, had_word, after_abbr = 2, 0, (1 if ks == 0 else 0), False, False
                    pos = lm.end()
                    continue
            assign_re = _HYPHEN_ASSIGN if glue else _ASSIGN_TOKEN
            unq_re = _HYPHEN_ASSIGN_UNQUOTED if glue else _ASSIGN_UNQUOTED
            am = assign_re.match(text, pos, cur_limit)
            if am:
                tok = glue + am[0]
                if _label_disqualifies(tok, is_frame=False):
                    return None
                if not bounds and pos < last_sep:
                    um = unq_re.match(text, pos, cur_limit)
                    if um and um.end() < am.end():
                        u_tok = glue + um[0]
                        pending.append((
                            um.end(), _next_kept_state(ks, u_tok), 1, _advance_hdr(hdr, u_tok), 0,
                        ))
                glue = ""
                if keep_body:
                    kept.append(tok)
                ks = _next_kept_state(ks, tok)
                inner_word = True
                body_words += 1
                hdr = _advance_hdr(hdr, tok)
                if tok[-1] in _CLAUSE_TERMINATORS or tok[-1] == ".":
                    seg, subj = 3, 1
                else:
                    seg, subj = 1, 0
                had_word, after_abbr = False, False
                pos = am.end()
                continue
            word_re = _WORD_TOKEN_SEP if (not bounds and pos < last_sep) else _WORD_TOKEN
            wm = word_re.match(text, pos, cur_limit)
            if wm:
                end = _extend_token_end(text, wm.end(), cur_limit, word_re)
                tok = glue + text[pos:end]
                glue = ""
                low = tok.lower()
                if low == "cliopt":
                    if keep_body:
                        kept.append(tok)
                    if ks == 0:
                        ks = 1
                    inner_word = True
                    body_words += 1
                    hdr = _advance_hdr(hdr, tok)
                    seg, subj, had_word, after_abbr = 1, 0, True, False
                    pos = end
                    continue
                wt = list(_iter_lex_tokens(low))
                if not wt:
                    if keep_body and ks != 0:
                        kept.append(tok)
                    if tok.count(".") == 1 or ("." in tok and (seg >= 2 or not subj)):
                        seg, subj = 3, 1
                    else:
                        if seg == 0:
                            seg = 1
                        if ks != 0:
                            subj = 0
                    hdr = _advance_hdr(hdr, tok)
                    had_word, after_abbr = False, False
                    pos = end
                    continue
                if not _QUALIFIERS.isdisjoint(wt):
                    return None
                url_host = (
                    seg == 0 and not shouting and text.endswith("://", 0, pos)
                )
                if "." in tok and _has_period_opener(tok, shouting=shouting, url_host=url_host):
                    return None
                first = next(_iter_lex_tokens(low, pattern=_ASSERTION_WORD_RE), "")
                head = _NEGATIVE_BASE.get(first, first.removesuffix("n't"))
                if (
                    seg or not tok[0].isalnum() or (tok != low and not url_host)
                ) and head in _NONASSERTION_OPENERS:
                    if (
                        seg >= 2
                        or tok != low
                        or head not in _SUBJECT_VERBS
                        or _is_inverted_question_tail(text, end, head)
                    ):
                        return None
                    ks = 2
                elif ks != 2 and (not _FRAME_DISQUALIFIERS.isdisjoint(wt)
                                  or bool(_CONTRACTION_RE.search(low))):
                    ks = 2
                elif ks == 0:
                    ks = 1
                inner_word = True
                body_words += 1
                if keep_body:
                    kept.append(tok)
                hdr = _advance_hdr(hdr, tok)
                after_abbr = False
                if tok.endswith("."):
                    abbr_lim = _abbreviation_limit(tok)
                    if abbr_lim:
                        after_abbr = abbr_lim <= subj <= abbr_lim + 1
                        seg = 1 if after_abbr else 3
                    else:
                        seg = 3
                        if not tok[0].isupper():
                            subj = 1
                    had_word = False
                elif tok[-1] in "%'-":
                    seg, subj, had_word = 1, 0, False
                else:
                    if subj and tok[0].isupper():
                        if len(tok) > 1 and tok.isupper():
                            subj = min(4, subj + 1)
                        elif subj == 1:
                            subj = 2
                    else:
                        subj = 0
                    seg = 0
                    had_word = True
                pos = end
                continue
            if had_word:
                if text[pos] == "%":
                    if keep_body:
                        kept[-1] += "%"
                    seg, subj, had_word, after_abbr = 1, 0, False, False
                    pos += 1
                    continue
                if text[pos] in '*`~"':
                    wrapped = _peel_wrapped_span(text, pos, _cache=cache)
                    if (
                        wrapped is not None
                        and wrapped[2] <= cur_limit
                        and (wrapped[2] >= cur_limit or text[wrapped[2]] != text[pos])
                        and _is_lex_token(text, wrapped[0], wrapped[1])
                    ):
                        if keep_body:
                            kept[-1] += text[pos:wrapped[2]]
                        seg, subj, had_word, after_abbr = 1, 0, False, False
                        pos = wrapped[2]
                        continue
            ch = text[pos]
            end_pos = pos + 1
            if ch in "#-*_`~":
                while end_pos < cur_limit and text[end_pos] == ch:
                    end_pos += 1
            if keep_body and (
                ks != 0
                or (end_pos < cur_limit and not text[end_pos].isspace())
                or (
                    end_pos == cur_limit
                    and bounds
                    and bounds[-1][0] < bounds[-1][1]
                    and text[bounds[-1][0]].isalnum()
                )
            ):
                kept.append(text[pos:end_pos])
            if ch in _CLAUSE_TERMINATORS:
                seg, subj = 3, 1
            elif ch in "/|" or (ch == "#" and not had_word):
                seg = 2
                if ks != 0:
                    subj = 0
            else:
                if seg == 0:
                    seg = 1
                if ks != 0 and ch != ",":
                    subj = 0
            had_word, after_abbr = False, False
            pos = end_pos
        if not keep_body:
            return ""
        return " ".join(kept).strip()

    body = run(0, 0, 2, 0, 1, keep_body=True)
    if body is None:
        return None
    while pending:
        sp, ks, seg, hdr, subj = pending.pop()
        if run(sp, ks, seg, hdr, subj, keep_body=False) is None:
            return None
    return body


def _declarative_body(text: str) -> str:
    """Inspect consecutive labels before committing to a subject."""
    text = unicodedata.normalize("NFC", text)
    if _qualified_tail(text):
        return ""
    body = _scan_frames(text)
    return "" if body is None else body


_NEGATIVE_BASE = {"won't": "will", "can't": "can", "shan't": "shall", "ain't": "is"}
_CONDITIONAL_PHRASES = (
    ("in", "case"), ("provided", "that"), ("providing", "that"), ("given", "that"),
    ("as", "long", "as"), ("so", "long", "as"), ("on", "condition"),
    ("subject", "to"), ("depending", "on"), ("in", "the", "event"),
)
_COND_EMPH = r"(?>[*_~`]*)"
_CONDITIONAL_PHRASE_RE = re.compile(
    r"(?<!\w)(?>_*)(?:"
    + "|".join(f"{_COND_EMPH} (?>[ *_~`]*)".join(p) for p in _CONDITIONAL_PHRASES)
    + r")(?>_*)(?!\w)"
)
_CONDITIONAL_OBF_RE = re.compile(
    r"(?<!\w)(?>_*)(?:"
    + "|".join(
        f"{_COND_EMPH}[ \ufdd0](?>[ \ufdd0*_~`]*)".join(r"\ufdd0?".join(w) for w in p)
        for p in _CONDITIONAL_PHRASES
    )
    + r")(?>_*)(?!\w)"
)
_PROVIDE_VERB = re.compile(r"\b(?:provided|providing)\b", re.I)
_PROVIDE_AUXILIARIES = frozenset({"has", "have", "had", "is", "are", "was", "were", "been"})


def _provides_object(subject: str, complement: str) -> bool:
    """Accept a main verb with a simple subject and object, never a second clause."""
    words = _space_ignorable(subject).split()
    while words and words[-1].lower() in _PROVIDE_AUXILIARIES:
        words.pop()
    if not words or not all(word.isalpha() for word in words):
        return False
    if words[0].lower() in {"the", "a", "an"}:
        if len(words) != 2:
            return False
    elif not all(word[0].isupper() for word in words):
        return False
    # A quantity or determiner identifies an object. A bare name followed
    # by a predicate ("Fund B agrees") could instead introduce a condition.
    obj = _space_ignorable(complement).strip().removesuffix(".").lower().split()
    if not obj or obj[0] in PRONOUNS or not _NONASSERTION_OPENERS.isdisjoint(obj):
        return False
    if obj[0].isdecimal() or obj[0] in DETERMINERS:
        obj = obj[1:]
    return len(obj) == 1 and obj[0].isalpha() and obj[0] not in {"be", "been"}


def _assertion_eligible_once(text: str) -> bool:
    if "?" in text or "？" in text or _CONDITIONAL_PHRASE_RE.search(text.replace("\n", " ").lower()):
        return False
    # Check modality before removing a frame, including contracted modals.
    if not _NONASSERTION_MARKERS.isdisjoint(_assertion_words(text)):
        return False
    body = _declarative_body(text)
    if not body:
        return False
    verb = _PROVIDE_VERB.search(body)
    if verb and not _provides_object(body[:verb.start()], body[verb.end():]):
        return False
    words = _assertion_words(body)
    return bool(words) and words[0] not in _NONASSERTION_OPENERS


def _assertion_eligible_views(text: str, *, mask_cli: bool = True) -> bool:
    norm = _collapse_ws(text)
    masked = _mask_cli_options(norm) if mask_cli else norm
    if not _assertion_eligible_once(masked):
        return False
    stripped = _strip_ignorable(norm)
    if stripped == norm:
        return True
    rebuilt = _reconstruct_obfuscated(masked)
    return (
        rebuilt is not None
        and (
            not rebuilt
            or (
                _assertion_eligible_once(rebuilt)
                and _assertion_eligible_once(_space_ignorable(rebuilt))
            )
        )
        and _assertion_eligible_once(_mask_cli_options(stripped) if mask_cli else stripped)
        and _assertion_eligible_once(
            _mask_cli_options(_space_ignorable(norm)) if mask_cli else _space_ignorable(norm)
        )
    )


_SHY_PROVIDE_RE = re.compile(
    r"(?>\u200b*)".join("provid")
    + r"(?>\u200b*)(?:"
    + r"(?>\u200b*)".join("ed")
    + "|"
    + r"(?>\u200b*)".join("ing")
    + ")",
    re.I,
)


def _shy_space_non_provide(text: str) -> str:
    norm = "".join("\u200b" if _is_ignorable(ch) else ch for ch in text)
    parts: list[str] = []
    cursor = 0
    for m in _SHY_PROVIDE_RE.finditer(norm):
        s, e = m.span()
        parts.append(text[cursor:s].replace("\u00ad", " "))
        parts.append(text[s:e].replace("\u00ad", ""))
        cursor = e
    parts.append(text[cursor:].replace("\u00ad", " "))
    return "".join(parts)


def _provide_body_ok(text: str) -> bool:
    body = _declarative_body(text)
    if not body:
        return True
    verb = _PROVIDE_VERB.search(body)
    return not verb or _provides_object(body[:verb.start()], body[verb.end():])


def _assertion_eligible(text: str) -> bool:
    """Require a declarative claim before any confirmation or fold."""
    clean = unicodedata.normalize(
        "NFC", _drop_ignorable_before_marks(text.translate(_FRAME_QUOTES).replace("\u00ad", "")),
    )
    if not _assertion_eligible_views(clean):
        return False
    cm_raw = text.replace("\x00", "\ufffd").replace("\r\n", "\n").replace("\r", "\n")
    raw_unemph = _strip_intraword_emphasis(cm_raw)
    if raw_unemph is None:
        return False
    cm_src = cm_raw.translate(_FILLER_QUOTES)
    raw_cm = unicodedata.normalize("NFC", _drop_ignorable_before_marks(cm_src.replace("\u00ad", "")))
    masked = _mask_cli_options(raw_cm)
    stripped_masked = _strip_ignorable(masked)
    for view in (masked,) if stripped_masked == masked else (masked, stripped_masked):
        unemph = raw_unemph if view == cm_raw else _strip_intraword_emphasis(view)
        if unemph is None:
            return False
        if unemph != view and not _assertion_eligible_views(
            unemph.translate(_FRAME_QUOTES), mask_cli=False
        ):
            return False
    if "\u00ad" in text:
        shy = unicodedata.normalize("NFC", _drop_ignorable_before_marks(cm_src))
        shy_unemph = _strip_intraword_emphasis(shy)
        if shy_unemph is None:
            return False
        for raw_view in (shy,) if shy_unemph == shy else (shy, shy_unemph):
            norm_view = " ".join(raw_view.translate(_FRAME_QUOTES).split())
            candidate = _mask_cli_options(_shy_space_non_provide(norm_view))
            if not _provide_body_ok(_space_ignorable(candidate)):
                return False
            if _strip_ignorable(candidate) != candidate:
                rebuilt = _reconstruct_obfuscated(candidate)
                if rebuilt and not _provide_body_ok(rebuilt):
                    return False
    return True


def _assertion_words(text: str) -> list[str]:
    return [_NEGATIVE_BASE.get(word, word.removesuffix("n't"))
            for word in _iter_lex_tokens(text.lower(), pattern=_ASSERTION_WORD_RE)]


def _antonym_pair(attr_a: set[str], attr_b: set[str]) -> tuple[str, str] | None:
    for left, right in _CONFLICTING_ANTONYMS:
        if left in attr_a and right in attr_b:
            return left, right
        if right in attr_a and left in attr_b:
            return right, left
    return None


def _shared_anchor_name_tokens(
    anchor_ids: list[str], anchor_meta: Mapping[str, Mapping[str, Any]]
) -> set[str]:
    names: set[str] = set()
    for aid in anchor_ids:
        meta = anchor_meta.get(aid) or {}
        names |= _tokenize(str(meta.get("name") or ""))
    return names


def _same_attribute(attr_a: set[str], attr_b: set[str]) -> tuple[bool, set[str], float]:
    """True when two claims share the same attribute/predicate anchor.

    Claim-atomization guard: sharing only the object noun (e.g. two different
    statements both about "restaurant accounts") is NOT the same attribute.
    The shared portion must cover at least half of the shorter attribute set
    (or be a substantial 3+ token overlap).
    """
    shared = attr_a & attr_b
    denom = max(1, min(len(attr_a), len(attr_b)))
    ratio = len(shared) / denom
    same = bool(shared) and (ratio >= 0.5 or (len(shared) >= 3 and ratio >= 0.4))
    return same, shared, ratio


def _declared_reconciliation_constraints() -> tuple[Any, ...]:
    try:
        from .declared_constraints import declared_constraints

        return tuple(declared_constraints() or ())
    except Exception:  # noqa: BLE001, RUF100
        return ()


def _classify_reconciliation_pair(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    *,
    shared_anchor_names: set[str],
    constraints: tuple[Any, ...] | None = None,
) -> dict[str, Any] | None:
    """AD-2 Stage 1 — the cheap deterministic classifier (0 model calls).

    Uses the repo's shipped deterministic deciders (``#14924`` localised
    refutation, ``constraint_incompatibility.check_pair``, and O4's
    ``hard_never_across_difference`` guard) plus an attribute-anchored value
    check so different attributes on the same entity are NOT mistaken for a
    contradiction.
    """
    ca = unicodedata.normalize("NFC", str(a.get("content") or "").strip())
    cb = unicodedata.normalize("NFC", str(b.get("content") or "").strip())
    if not ca or not cb:
        return None
    if _normalize_reconciliation_text(ca) == _normalize_reconciliation_text(cb):
        return {
            "verdict": "duplicate",
            "band": "identity",
            "confidence": 1.0,
            "evidence": "the two statements are identical after whitespace/case normalization",
            "differing": None,
        }
    try:
        from .extractor_v2 import hard_never_across_difference

        differing = hard_never_across_difference(ca, cb)
    except Exception:  # noqa: BLE001, RUF100
        differing = "unreadable"
    attr_a = _blocking_tokens(ca) - set(shared_anchor_names)
    attr_b = _blocking_tokens(cb) - set(shared_anchor_names)
    same_attr, shared_attr, _attr_ratio = _same_attribute(attr_a, attr_b)

    # 1) Deterministic localised refutation (#14924).
    try:
        from .connection_dispatch import stated_opposition

        fired, cues = stated_opposition(ca, cb)
    except Exception:  # noqa: BLE001, RUF100
        fired, cues = False, frozenset()
    if fired:
        return {
            "verdict": "contradiction",
            "band": "stated_opposition",
            "confidence": 0.96,
            "evidence": (
                "one statement refutes the other with the same remaining claim "
                f"(cues={sorted(cues)})"
            ),
            "differing": differing,
        }

    # 2) Deterministic arithmetic/constraint incompatibility (#14924).
    try:
        from .constraint_incompatibility import check_pair

        cv = check_pair(
            ca,
            cb,
            constraints=constraints if constraints is not None else _declared_reconciliation_constraints(),
            subjects=shared_anchor_names or (),
        )
    except Exception:  # noqa: BLE001, RUF100
        cv = None
    if cv is not None:
        cid = str(getattr(cv, "constraint_id", "") or "")
        expr = str(getattr(cv, "expression", "") or "")
        if cid:
            return {
                "verdict": "contradiction",
                "band": "constraint",
                "confidence": 0.97,
                "evidence": f"declared constraint {cid!r} makes both impossible together: {expr}",
                "differing": differing,
                "constraint": cv.as_record(),
            }

    options = _option_marked(ca) and _option_marked(cb)
    # 3) Same-attribute differing value/polarity (numeric, date, negation,
    #    condition, scope, role inversion). Different attributes on the same
    #    entity do not pass `same_attr`, so they never spend NLI budget.
    if (
        same_attr
        and differing in _ATTRIBUTE_CONTRADICTION_DIMENSIONS
        and not options
    ):
        return {
            "verdict": "contradiction",
            "band": "attribute_conflict",
            "confidence": 0.88,
            "evidence": (
                "same attribute anchor "
                f"{sorted(shared_attr)} differs on {differing!r}"
            ),
            "differing": differing,
        }

    # 4) Guarded antonym polarity conflict (e.g. enabled/disabled).
    if same_attr and differing is None and not options:
        anti = _antonym_pair(attr_a, attr_b)
        if anti is not None:
            return {
                "verdict": "contradiction",
                "band": "lexical_opposition",
                "confidence": 0.85,
                "evidence": f"same attribute carries opposing values {anti[0]!r}/{anti[1]!r}",
                "differing": differing,
            }

    # 5) Guard-clean paraphrase/duplicate (O4 hard_never_across_difference
    #    returned no distinguishing dimension).
    if differing is None:
        may_fold = False
        basis = ""
        try:
            from .dedup_service import canonical_fold

            may_fold, basis, _ov = canonical_fold(ca, cb)
        except Exception:  # noqa: BLE001, RUF100
            may_fold, basis = False, ""
        try:
            from .extractor_v2 import _token_overlap

            overlap = float(_token_overlap(ca, cb))
        except Exception:  # noqa: BLE001, RUF100
            overlap = 0.0
        if may_fold:
            return {
                "verdict": "duplicate",
                "band": basis or "canonical_fold",
                "confidence": max(0.85, min(0.99, overlap)),
                "evidence": f"guard-clean fold ({basis or 'canonical_fold'}, overlap {overlap:.2f})",
                "differing": differing,
            }
        if same_attr and overlap >= 0.65:
            return {
                "verdict": "duplicate",
                "band": "high_overlap_paraphrase",
                "confidence": min(0.95, 0.80 + overlap * 0.15),
                "evidence": f"guard-clean high-overlap paraphrase (overlap {overlap:.2f})",
                "differing": differing,
            }
    return None


_NUMBER_SLOT = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?!\d)")
_BOUND = re.compile(
    r"[<>≤≥~]|\b(?:at least|at most|up to|more than|less than|about|approximately|over|under|between)\b"
)
# An indefinite quantity, partitive or selection can refer to different
# members on each side even when the rest of the wording is identical.
_PARTIAL_POPULATION = frozenset({
    "certain", "several", "many", "most", "few", "various", "multiple", "numerous",
    "subset", "portion", "part", "half", "fraction", "minority", "majority",
    "select", "selected", "different",
    "sample", "samples", "sampled", "random",
})
_UNIVERSAL_DETERMINERS = frozenset({"all", "every"})
_SCALAR_SUBJECT_QUALIFIERS = frozenset({"api", "queue", "depth", "rate", "retention", "telemetry"})
_DURATION_UNITS = frozenset({
    "ns", "nanosecond", "nanoseconds", "us", "microsecond", "microseconds", "ms", "millisecond",
    "milliseconds", "s", "sec", "secs", "second", "seconds", "min", "mins", "minute", "minutes",
    "hr", "hrs", "hour", "hours", "day", "days", "week", "weeks", "month", "months", "year",
    "years",
})
_ADVERBIAL_QUALIFIERS = frozenset({
    "now", "today", "tomorrow", "yesterday", "tonight", "then", "soon", "later", "earlier",
    "forever", "ever", "never", "always", "sometimes", "often", "seldom", "rarely", "usually",
    "here", "there", "once", "twice", "awhile", "nowadays", "good", "sure", "example", "instance",
    "starters", "free", "modulo", "overnight",
})
_TEMPORAL_NOUNS = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday", "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "spring", "summer", "autumn", "fall", "winter",
    "weekend", "weekday", "morning", "afternoon", "evening", "night",
    "moment", "time", "present", "interim", "meantime", "duration", "while", "period", "phase",
    "stage", "quarter", "semester", "term", "era", "epoch", "decade", "century", "centuries",
    "millennium", "millennia", "future", "past", "day", "week", "month", "year", "hour", "minute",
    "second", "millisecond", "noon", "midnight", "holiday", "season", "dawn", "dusk", "eve",
})
# After the optional determiner, every word must name the population
# directly. A clause can interrupt even an anchored subject.
_POPULATION_BOUNDARIES = DETERMINERS | PRONOUNS | DEICTIC_HEADS | GENERIC_HEADS | _ADVERBIAL_QUALIFIERS | frozenset({
    # Prepositions, conjunctions and clause markers.
    "aboard", "about", "absent", "across", "after", "against", "albeit", "along", "alongside", "although",
    "amid", "amidst", "among", "amongst", "and", "around", "as", "at", "atop", "barring",
    "because", "before", "behind", "beneath", "beside", "besides", "between", "beyond", "but",
    "by", "concerning", "considering", "despite", "down", "during", "except", "excepting",
    "excluding", "for", "from", "given", "if", "in", "including", "inside", "into", "lest",
    "like", "minus", "near", "nor", "notwithstanding", "of", "off", "on", "once", "onto", "or",
    "out", "outside", "over", "past", "pending", "per", "plus", "provided", "regarding",
    "round", "sans", "save", "since",
    "so", "than", "though", "through", "throughout", "till", "to", "toward", "towards", "under",
    "underneath", "unless", "unlike", "until", "up", "upon", "versus", "via", "vs", "when",
    "whenever", "where", "whereas", "whereby", "wherein", "wherever", "whether", "while",
    "whilst", "with", "within", "without", "worth", "yet",
    # Bare references and comparisons beyond the shared vocabulary.
    "anywhere", "aught", "either", "else", "enough", "everywhere", "fewer", "fewest", "less",
    "more", "much", "naught", "neither", "nought", "nowhere", "others", "plenty",
    "somewhere", "who", "whom",
})


def _closed_population_head(word: str) -> bool:
    return (
        word.isalpha() and not word.endswith(("self", "selves", "ever", "ly"))
        and word not in _POPULATION_BOUNDARIES and word not in _PARTIAL_POPULATION
        and word not in _TEMPORAL_NOUNS and word.removesuffix("s") not in _TEMPORAL_NOUNS
    )


def _closed_population_phrase(tokens: Sequence[str]) -> bool:
    """A retained object is a single head, optionally universally quantified."""
    words = tokens[1:] if tokens and tokens[0] in _UNIVERSAL_DETERMINERS else tokens
    return len(words) == 1 and _closed_population_head(words[0])


def _limit_unit(word: str, *, denominator: bool = False) -> bool:
    """Only a rate denominator may name a unit of time, as in requests per minute."""
    return (denominator and word in _DURATION_UNITS) or _closed_population_head(word)


def _scalar_subject(
    tokens: Sequence[str], shared_anchor_phrases: Collection[tuple[str, ...]],
) -> tuple[str, ...]:
    """Return the resolved name without technical qualifiers, or one proper noun."""
    words = tuple(token.lower() for token in tokens)
    if not all(map(_closed_population_head, words)):
        return ()
    # Stop at the longest resolved name. A qualifier can itself be part
    # of a name (e.g. Zephyr Telemetry).
    while words and words[-1] in _SCALAR_SUBJECT_QUALIFIERS and words not in shared_anchor_phrases:
        words = words[:-1]
    if shared_anchor_phrases:
        return words if words in shared_anchor_phrases else ()
    return words if len(words) == 1 and tokens[0][0].isupper() else ()


def _resolved_measurement_scope(
    scope: Sequence[str], subject: tuple[str, ...], shared_anchor_phrases: Collection[tuple[str, ...]],
) -> bool:
    """A quantifier does not resolve a scope. Require its own shared entity."""
    words = scope[1:] if len(scope) > 1 and scope[0] in _UNIVERSAL_DETERMINERS else scope
    name = tuple(words)
    return bool(name) and name != subject and name in shared_anchor_phrases and all(map(_closed_population_head, name))


def _scalar_relation(
    text: str, *, shared_anchor_phrases: Collection[tuple[str, ...]] = (),
) -> Literal["exact", "bounded", "offering", "unknown"]:
    """Only closed measurement frames assert one value for the whole subject.

    Parse the original slot boundaries before tokenization loses a plus sign
    or turns a compound modifier into a standalone count. Possession alone
    gives no evidence that two available configurations exclude one another.
    """
    text = _unwrap_leading_emphasis(text)
    parts = _NUMBER_SLOT.split(" ".join(text.split()))
    if len(parts) != 2:
        return "unknown"
    before, after = parts
    original = before.split()
    prefix = [word.lower() for word in original]
    suffix = after.lower().removesuffix(".").split()
    if _BOUND.search(text.lower()) or after.startswith("+") or "or" in suffix:
        return "bounded"
    if after.startswith("-") or prefix[-1:] == ["has"]:
        return "offering"
    if not before.endswith(" ") or not after.startswith(" ") or not suffix:
        return "unknown"
    # A duration, a rate, or a measurement with an explicit scope. Extra
    # complements do not establish equality and must not be discarded.
    unit, *tail = suffix
    if not unit.isalpha():
        return "unknown"
    if prefix[-1:] == ["for"]:
        # <subject> keeps/retains <object> for <value> <unit>
        verbs = [i for i, word in enumerate(prefix) if word in {"keeps", "retains"}]
        if tail or len(verbs) != 1 or unit not in _DURATION_UNITS:
            return "unknown"
        verb_index = verbs[0]
        if (_scalar_subject(original[:verb_index], shared_anchor_phrases)
                and _closed_population_phrase(prefix[verb_index + 1:-1])):
            return "exact"
        return "unknown"
    # <subject> <attribute> <verb> <value> <unit> [for <scope> | per <unit>]
    subject = _scalar_subject(original[:-2], shared_anchor_phrases)
    if not subject:
        return "unknown"
    attribute, verb = prefix[-2:]
    if (attribute in {"latency", "timeout", "duration"} and verb in {"is", "was", "records", "equals"}
            and unit in _DURATION_UNITS
            and (not tail or (tail[0] == "for" and _resolved_measurement_scope(
                tail[1:], subject, shared_anchor_phrases)))):
        return "exact"
    if (attribute == "limit" and verb in {"is", "was", "equals"}
            and _limit_unit(unit)
            and (not tail or (len(tail) == 2 and tail[0] == "per"
                              and _limit_unit(tail[1], denominator=True)))):
        return "exact"
    return "unknown"


def _confirmed_constraint(
    ca: str, cb: str, proposed: Mapping[str, Any], subjects: set[str], constraints: tuple[Any, ...],
) -> bool:
    """Reconstruct the proposed arithmetic witness using only its named rule."""
    from .constraint_incompatibility import SHARE_OF_ONE_WHOLE, check_pair, period_tokens

    cid = proposed.get("constraint")
    if not cid or period_tokens(ca) != period_tokens(cb):
        return False
    rules = tuple(spec for spec in constraints if spec.id == cid)
    if cid == SHARE_OF_ONE_WHOLE:
        rules = ()
    elif len(rules) != 1 or not subjects:
        return False
    # The shared arithmetic engine owns pool identity, declared subject
    # matching, unit mappings, and comparator semantics. Compare all terms,
    # including units and the bound, rather than just matching the rule ID.
    witness = check_pair(ca, cb, constraints=rules, subjects=subjects)
    return witness is not None and witness.as_record() == proposed


def _same_assertion(
    ca: str, cb: str, band: str, *, shared_anchor_phrases: Collection[tuple[str, ...]] = (),
) -> bool:
    """Independent witness: one changed scalar or polarity in an ordered assertion.

    A difference that prevents an O4 fold is insufficient. Keep every other
    token, including named subjects, units, conditions, dates and modifiers.
    """
    if not all(map(_assertion_eligible, (ca, cb))):
        return False
    # Inspect labels before stripping presentation markup, and keep the raw
    # originals for the independent, case-sensitive scalar subject check.
    left, right = (_normalize_reconciliation_text(_unwrap_leading_emphasis(t)) for t in (ca, cb))
    if _BOUND.search(left) or _BOUND.search(right):
        return False
    if band == "attribute_conflict":
        from decimal import Decimal

        from .extractor_v2 import _value_bindings

        slots = [_NUMBER_SLOT.findall(text) for text in (left, right)]
        if any(len(values) != 1 for values in slots):
            return False
        x, y = (Decimal(values[0]) for values in slots)
        if x == y:
            return False
        if _NUMBER_SLOT.sub("#", left) != _NUMBER_SLOT.sub("#", right):
            return False
        # Matching normalized frames can still differ in original casing.
        if any(_scalar_relation(text, shared_anchor_phrases=shared_anchor_phrases) != "exact"
               for text in (ca, cb)):
            return False
        a, b = (_value_bindings(t, with_following=True, asserted_only=True)
                for t in (left, right))
        return (len(a) == len(b) == 1 and bool(a[0][0])
                and a[0][0] == b[0][0] and a[0][2] == b[0][2]
                and a[0][1] != b[0][1])
    if band == "lexical_opposition":
        words_a, words_b = left.split(), right.split()
        if len(words_a) != len(words_b):
            return False
        diff = [(a.strip(".,"), b.strip(".,")) for a, b in zip(words_a, words_b, strict=True) if a != b]
        return len(diff) == 1 and (diff[0] in _CONFLICTING_ANTONYMS
                                   or diff[0][::-1] in _CONFLICTING_ANTONYMS)
    if band in ("stated_opposition", "attribute_conflict_negation"):
        # Preserve order and inflection when eliminating do-support.
        for negated, asserted in ((left, right), (right, left)):
            if negated.count(" not ") != 1:
                continue
            positive = re.sub(r"\bdoes not (\w+)\b", r"\1s", negated)
            positive = positive.replace(" do not ", " ").replace(" not ", " ")
            if positive == asserted:
                return True
    return False


def _confirm_reconciliation_verdict(
    verdict: Mapping[str, Any] | None,
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    *,
    shared_anchor_names: set[str],
    shared_anchor_phrases: Collection[tuple[str, ...]] = (),
    constraints: tuple[Any, ...] = (),
) -> dict[str, Any]:
    """AD-2 Stage 2. Explicitly abstain whenever equivalence is uncertain."""
    abstain = {"verdict": "abstain", "confirmed": False}
    if not verdict or a.get("point_kind") != b.get("point_kind") or a.get("context") != b.get("context"):
        return abstain
    ca, cb = str(a["content"]), str(b["content"])
    if not all(map(_assertion_eligible, (ca, cb))):
        return abstain
    if verdict["verdict"] == "duplicate":
        from .dedup_service import canonical_fold, hard_never_across_difference

        if not any(map(_is_live_survivor, (a, b))):
            return abstain
        if hard_never_across_difference(ca, cb) or not canonical_fold(ca, cb)[0]:
            return abstain
    elif verdict["verdict"] == "contradiction":
        band = str(verdict["band"])
        if band == "attribute_conflict" and verdict.get("differing") == "negation":
            band = "attribute_conflict_negation"
        if band == "constraint":
            if not _confirmed_constraint(ca, cb, verdict["constraint"], shared_anchor_names, constraints):
                return abstain
        elif not _same_assertion(ca, cb, band, shared_anchor_phrases=shared_anchor_phrases):
            return abstain
    else:
        return abstain
    return dict(verdict) | {"confirmed": True}


def _point_source_identity_set(
    point: Mapping[str, Any],
    links: Mapping[str, Sequence[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> set[str]:
    pid = str(point.get("id") or "")
    # Graph edges are authoritative. A scalar property often repeats a URL
    # for one of these IDs and cannot supply a second independent witness.
    return {sid for sid in links.get(pid, ())
            if source_meta.get(sid, {}).get("url") != CONSOLIDATION_AGENT_SOURCE_URL}


def _claim_impact(
    proj: Any,
    point: Mapping[str, Any],
    *,
    anchors_by_point: Mapping[str, Sequence[str]],
    anchor_meta: Mapping[str, Mapping[str, Any]],
    links: Mapping[str, Sequence[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> float:
    pid = str(point.get("id") or "")
    best = 0.40
    try:
        info, locked = fetch_node_grounding(proj, pid)
        if locked or str((info or {}).get("stage") or "") == GROUNDING_STAGE_ESTABLISHED:
            best = max(best, 0.95)
        try:
            if float((info or {}).get("score") or 0.0) >= 0.75:
                best = max(best, 0.82)
        except (TypeError, ValueError):
            pass
    except Exception:  # noqa: BLE001, RUF100
        pass
    try:
        conf = float(point.get("confidence") or 0.5)
    except (TypeError, ValueError):
        conf = 0.5
    if conf >= 0.80:
        best = max(best, 0.80)
    elif conf >= 0.65:
        best = max(best, 0.70)
    for aid in anchors_by_point.get(pid, ()) or ():
        meta = anchor_meta.get(str(aid)) or {}
        if meta.get("is_spine"):
            best = max(best, 0.85)
    for sid in links.get(pid, ()) or ():
        meta = source_meta.get(str(sid)) or {}
        if meta.get("url") == CONSOLIDATION_AGENT_SOURCE_URL:
            continue
        tier = str(meta.get("tier") or "").strip().upper()
        if tier in ("T0", "T1"):
            best = max(best, 0.85)
        elif tier == "T2":
            best = max(best, 0.75)
    return round(best, 4)


def _point_source_urls(proj: Any, pid: str) -> list[str]:
    rows = proj.g.ro_query(
        "MATCH (p:Point {id: $pid})-[:extractedFrom|references]->(s:Source) "
        "RETURN DISTINCT s.url ORDER BY s.url",
        params={"pid": pid},
    ).result_set
    return sorted({str(r[0]) for r in (rows or ()) if r and r[0]})


def _reconciliation_change_key(
    point: Mapping[str, Any],
    links: Mapping[str, Sequence[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str]:
    """Order both kinds of edits with the same cursor, including Source fan-out."""
    pid = str(point["id"])
    latest = str(point.get("updated_at") or "")
    for sid in links.get(pid, ()):
        meta = source_meta[sid]
        if meta.get("url") != CONSOLIDATION_AGENT_SOURCE_URL:
            latest = max(latest, str(meta.get("updated_at") or ""))
    return latest, pid


class _ProgressConflictError(RuntimeError):
    """Raised when another worker updated reconciliation-pairs concurrently."""


_PROGRESS_CAS_STATE: ContextVar[list[int] | None] = ContextVar(
    "_reconciliation_progress_cas_state", default=None,
)


def _read_pair_progress_versioned(proj: Any) -> tuple[dict[str, Any], int]:
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark {id: $id}) "
        "RETURN w.progressJson, coalesce(w.progressVersion, 0)",
        params={"id": "reconciliation-pairs"},
    ).result_set
    if not rows:
        return {}, 0
    return _parse_json_dict(rows[0][0]), int(rows[0][1] or 0)


def _read_pair_progress(proj: Any) -> dict[str, Any]:
    progress, _ = _read_pair_progress_versioned(proj)
    return progress


def _save_pair_progress(proj: Any, progress: dict[str, Any]) -> None:
    data = json.dumps(progress, separators=(",", ":"))
    cas_box = _PROGRESS_CAS_STATE.get()
    if cas_box is None:
        _graph_query(
            proj.g,
            "MERGE (w:ConsolidationWatermark {id: $id}) "
            "SET w.progressJson = $data, "
            "w.progressVersion = coalesce(w.progressVersion, 0) + 1",
            {"id": "reconciliation-pairs", "data": data},
        )
        return
    expected = cas_box[0]
    if expected == 0:
        res = _graph_query(
            proj.g,
            "MERGE (w:ConsolidationWatermark {id: $id}) "
            "WITH w WHERE coalesce(w.progressVersion, 0) = 0 "
            "SET w.progressJson = $data, w.progressVersion = 1 "
            "RETURN w.progressVersion",
            {"id": "reconciliation-pairs", "data": data},
        )
    else:
        res = _graph_query(
            proj.g,
            "MATCH (w:ConsolidationWatermark {id: $id}) "
            "WHERE coalesce(w.progressVersion, 0) = $expected "
            "SET w.progressJson = $data, w.progressVersion = $next "
            "RETURN w.progressVersion",
            {"id": "reconciliation-pairs", "data": data, "expected": expected, "next": expected + 1},
        )
    if not res.result_set:
        raise _ProgressConflictError("reconciliation progress changed concurrently")
    cas_box[0] = int(res.result_set[0][0])


@dataclass
class _Coverage:
    state: str = "unconfigured"
    failed_legs: tuple[str, ...] = ()
    overflow: bool = False
    deferred: set[tuple[str, str]] = field(default_factory=set)
    point_more_pairs: dict[str, bool] = field(default_factory=dict)
    point_deferred: set[str] = field(default_factory=set)
    attempts: dict[tuple[str, str], int] = field(default_factory=dict)
    next_pid: str | None = None
    # A page is speculative until every selected pair has been handled.
    points: dict[str, dict[str, Any]] = field(default_factory=dict)
    next_points: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def more_pairs(self) -> bool:
        return bool(self.deferred) or any(self.point_more_pairs.values())

    def advance_completed(self) -> None:
        for pid, cursor in self.next_points.items():
            if pid not in self.point_deferred and not self.point_more_pairs.get(pid):
                self.points[pid] = cursor

    def include(self, result: Any) -> None:
        if self.state == "unconfigured":
            self.state = result.state
        elif self.state != result.state:
            self.state = "degraded"
        self.failed_legs = tuple(sorted(set(self.failed_legs).union(result.failed_legs)))


def _generate_reconciliation_pairs(
    sdk: Any,
    points: Sequence[Mapping[str, Any]],
    dirty_ids: Sequence[str],
    anchors_by_point: Mapping[str, Sequence[str]],
    *,
    max_pairs: int,
    exclude_pairs: set[tuple[str, str]] | None = None,
    sources: Mapping[str, set[str]] | None = None,
    page: int = 0,
    progress: Mapping[str, Any] | None = None,
    versions: Mapping[str, str] | None = None,
) -> tuple[list[tuple[str, str]], bool, _Coverage]:
    """Rank eligible pairs in bounded postings, paging dense anchors and predicates."""
    import heapq
    from collections import defaultdict, deque
    from functools import cache, lru_cache

    from .dedup_service import independent_sources, record_claim_seeds

    coverage = _Coverage()
    if not dirty_ids and not (progress or {}).get("deferred"):
        # Validate the DSN and tenant even on the initial empty scan. An
        # empty query resolves configuration without issuing a search.
        coverage.include(record_claim_seeds(sdk, content=""))
        return [], False, coverage
    by_id = {str(p["id"]): p for p in points}
    anchors = {pid: frozenset(anchors_by_point.get(pid, ())) for pid in by_id}
    # Partition postings before measuring density or fingerprinting them.
    # A claim outside this subject and kind cannot shift a page boundary.
    Posting = tuple[str, str, frozenset[str], str | None]
    postings: dict[Posting, list[str]] = defaultdict(list)
    keys: dict[str, list[Posting]] = {}
    for pid, point in by_id.items():
        content = str(point["content"])
        # Keep numeric subject identifiers when masking a trailing scalar.
        # A posting proposes a comparison, it cannot authorize a write.
        predicate = _normalize_reconciliation_text(content)
        slots = list(_NUMBER_SLOT.finditer(predicate))
        if slots:
            value = slots[-1]
            predicate = predicate[:value.start()] + "#" + predicate[value.end():]
        scope = (anchors[pid], point.get("point_kind"))
        keys[pid] = [("predicate", predicate, *scope)]
        keys[pid].extend(("anchor", aid, *scope) for aid in sorted(anchors[pid]))
        keys[pid].extend(("token", word, *scope) for word in sorted(_blocking_tokens(content)))
        for key in keys[pid]:
            postings[key].append(pid)

    @lru_cache(maxsize=512)
    def eligible_posting(key: Posting, witnesses: frozenset[str] | None) -> tuple[str, ...]:
        # Eligibility determines both density and page boundaries. A peer
        # excluded from the fingerprint must never change the paging mode.
        return tuple(
            other for other in postings[key]
            if sources is None or witnesses is None or independent_sources(witnesses, sources[other])
        )

    @cache
    def posting_membership(key: Posting, witnesses: frozenset[str] | None) -> str:
        members = eligible_posting(key, witnesses)
        return hashlib.sha256(json.dumps(members).encode()).hexdigest()

    prior = (progress or {}).get("points", {})
    # Attempts affect priority only. They survive endpoint edits within
    # this scan, unlike a version-bound negative assessment.
    coverage.attempts = {
        (a, b): count for a, b, count in (progress or {}).get("attempts", ())
        if a in by_id and b in by_id
    }
    window = RECONCILIATION_MAX_CANDIDATES_PER_POINT

    excluded = exclude_pairs or set()

    def eligible_pair(a: str, b: str) -> bool:
        return (
            a != b and a in by_id and b in by_id
            and by_id[a].get("point_kind") == by_id[b].get("point_kind")
            and anchors[a] == anchors[b]
            and (sources is None or independent_sources(sources[a], sources[b]))
            and (a, b) not in excluded
        )

    # An unfinished shared comparison outlives either endpoint's cursor.
    # Revalidate before spending a turn. The original page may no longer
    # exist, or the other endpoint may already be marked complete.
    coverage.deferred = {
        (a, b) for a, b in (progress or {}).get("deferred", ()) if eligible_pair(a, b)
    }
    carry = deque(sorted(coverage.deferred, key=lambda pair: (coverage.attempts.get(pair, 0), pair)))

    queues: dict[str, deque[tuple[str, str]]] = {}
    unranked: set[str] = set()
    priority: dict[str, float] = {}
    seed_cache = {}
    for pid in dirty_ids:
        if pid not in by_id:
            continue
        point = by_id[pid]
        witnesses = frozenset(sources[pid]) if sources is not None else None
        # A dense token posting contributes nothing when the anchor covers
        # it. Use exactly the same postings for cursor identity and scoring.
        active_keys = [key for key in keys[pid] if not (
            anchors[pid] and key[0] == "token" and len(eligible_posting(key, witnesses)) > RECONCILIATION_TOKEN_BUCKET_CAP
        )]
        cursor: dict[str, Any] = {}
        if versions is not None:
            fingerprint = [versions[pid], *(posting_membership(key, witnesses) for key in active_keys)]
            version = hashlib.sha256("".join(fingerprint).encode()).hexdigest()
            cursor = prior.get(pid, {})
            if cursor.get("version") != version:
                cursor = {"version": version, "page": 0, "seen_seeds": []}
            coverage.points[pid] = cursor
            if cursor.get("complete"):
                coverage.next_points[pid] = cursor
                continue
        current_page = cursor.get("page", page)
        seen = tuple(cursor.get("seen_seeds", ()))
        overflow = False
        scores: dict[str, float] = defaultdict(float)
        for key in active_keys:
            bucket = eligible_posting(key, witnesses)
            kind = key[0]
            cap = RECONCILIATION_TOKEN_BUCKET_CAP if kind == "token" else RECONCILIATION_ANCHOR_BUCKET_CAP
            if len(bucket) > cap:
                offset = current_page * window
                bucket = bucket[offset:offset + window + 1]
                overflow |= len(bucket) > window
                bucket = bucket[:window]
            elif current_page:
                continue
            if not bucket:
                continue
            weight = {"anchor": 3.0, "predicate": 4.0, "token": len(bucket) ** -0.5}[kind]
            for other in bucket:
                scores[other] += weight
        content = str(point["content"])
        # Fusing a deeper search can promote an unseen hit above all
        # previous ranks. Continue by identity, never by fused position.
        query = (content, seen)
        if query not in seed_cache:
            seed_cache[query] = record_claim_seeds(sdk, content=content, limit=window, exclude_ids=seen)
        seeds = seed_cache[query]
        coverage.include(seeds)
        if seeds.failed_legs:
            coverage.point_deferred.add(pid)
        if overflow or seeds.truncated:
            coverage.overflow = True
            coverage.next_points[pid] = cursor | {
                "page": current_page + 1, "seen_seeds": [*seen, *seeds.ids],
            }
        else:
            coverage.next_points[pid] = cursor | {"complete": True}
        for other in seeds.ids:
            if other in by_id:
                scores[other] += 2.0 + seeds.scores[other]
        eligible_pairs = []
        for other in scores:
            pair = (pid, other) if pid < other else (other, pid)
            if pair not in coverage.deferred and eligible_pair(*pair):
                eligible_pairs.append((coverage.attempts.get(pair, 0), -scores[other], pair))
        if eligible_pairs:
            # Any tail outside the ranked window must hold this cursor,
            # even if a sibling takes responsibility for every visible pair.
            ranked = heapq.nsmallest(max_pairs, eligible_pairs)
            if len(ranked) < len(eligible_pairs):
                unranked.add(pid)
            priority[pid] = ranked[0][1]
            queues[pid] = deque(pair for _, _, pair in ranked)

    # Rank within each Point, then take one unique pair per turn. Carry
    # the next turn across passes when the budget is smaller than the batch.
    # Give distinct first choices the initial turns. Both endpoints still
    # keep a turn when a shared first choice consumes just one budget slot.
    first_choices: dict[tuple[str, str], str] = {}
    shared_choices = []
    for pid in sorted(queues, key=lambda pid: (priority[pid], pid)):
        if first_choices.setdefault(queues[pid][0], pid) != pid:
            shared_choices.append(pid)
    turns: deque[str | None] = deque(first_choices.values())
    turns.extend(shared_choices)
    if carry:
        # None represents the shared queue, never a graph Point ID.
        turns.append(None)
    resume = (progress or {}).get("next_pid")
    if resume in turns:
        turns.rotate(-turns.index(resume))
    selected: dict[tuple[str, str], None] = {}
    while turns and len(selected) < max_pairs:
        turn = turns.popleft()
        queue = carry if turn is None else queues[turn]
        while queue and queue[0] in selected:
            queue.popleft()
        if queue:
            selected[queue.popleft()] = None
            if queue:
                turns.append(turn)
    coverage.deferred = set(carry)
    # Do not let a shorter queue wait on work also in a longer one. When
    # it advances, save the shared remainder independently of both cursors.
    accounted: set[tuple[str, str]] = set()
    for pid in sorted(queues, key=lambda i: (-len(queues[i]), i)):
        remaining = set(queues[pid]).difference(selected)
        more = pid in unranked or not remaining.issubset(accounted)
        coverage.point_more_pairs[pid] = more
        if not more:
            coverage.deferred.update(remaining)
        accounted.update(remaining)
    coverage.next_pid = next((
        turn for turn in turns if turn is None or coverage.point_more_pairs[turn]
    ), None)
    return list(selected), coverage.more_pairs or coverage.overflow, coverage


def _pair_current(
    proj: Any, a: Mapping[str, Any], b: Mapping[str, Any],
    anchors: Mapping[str, Sequence[str]],
) -> bool:
    return _endpoints_match(proj, a, b, anchors, include_merged=False)


def _fold_endpoints_intact(
    proj: Any, survivor: Mapping[str, Any], folded: Mapping[str, Any],
    anchors: Mapping[str, Sequence[str]],
) -> bool:
    if not _is_live_survivor(survivor):
        return False
    marked = {**folded, "reviewed": "merge", "dedup_target_id": survivor["id"], "reviewed_flag": True}
    return _endpoints_match(proj, survivor, marked, anchors, include_merged=True)


def _endpoints_match(
    proj: Any, a: Mapping[str, Any], b: Mapping[str, Any],
    anchors: Mapping[str, Sequence[str]], *, include_merged: bool,
) -> bool:
    ids = [str(a["id"]), str(b["id"])]
    rows, _ = _load_reconciliation_points(proj, ids=ids, include_merged=include_merged)
    expected = {str(p["id"]): p for p in (a, b)}
    if len(rows) != 2 or {p["id"] for p in rows} != set(ids):
        return False
    current_anchors, _ = _load_reconciliation_anchors(proj, ids)
    for row in rows:
        pid = row["id"]
        if current_anchors[pid] != list(anchors[pid]):
            return False
        if any(row[k] != expected[pid][k] for k in (
            "content", "raw_point_kind", "context", "status", "reviewed", "dedup_target_id", "reviewed_flag",
        )):
            return False
    return True


def _fold_provenance(
    proj: Any, pid: str,
) -> tuple[dict[str, str], dict[str, str | None], bool]:
    """Read the authoritative edges and the journal-replayable property set."""
    from .projection.entities import _point_source_refs
    from .source_identity import resolve_source_key

    rows = proj.g.ro_query(
        "MATCH (p:Point {id:$id})-[r:extractedFrom]->(s:Source) "
        "RETURN s.id, s.url, r.sourceVersion, coalesce(p.extractedFromAll, p.extractedFrom), p.sourceVersionTransit",
        params={"id": pid},
    ).result_set
    if not rows:
        return {}, {}, False
    edges = {str(row[0]): str(row[1]) for row in rows if row[0] and row[1]}
    if len(edges) != len(rows):
        # A partial map would hide a malformed or duplicate edge from
        # equality checks. No subset of this read is safe to transfer.
        return {}, {}, False
    versions = {str(row[1]): str(row[2]) if row[2] else None for row in rows if row[1]}
    refs = {resolve_source_key(proj.g, url) for url in _point_source_refs(rows[0][3])}
    transit = {resolve_source_key(proj.g, url): version for url, version in rows[0][4] or ()}
    return edges, versions, set(edges.values()) <= refs and all(
        transit.get(url) == version for url, version in versions.items()
    )


class _FoldBoundaryError(RuntimeError):
    """Internal marker for an unverified or failed fold boundary check."""


class _CompetingFoldDecisionError(_FoldBoundaryError):
    """Durable review state superseded an in-flight or pending fold."""


def _reopen_fold(
    sdk: Any, fid: str, sid: str, prior_reviewed: str | None, prior_target_id: str | None,
    prior_reviewed_flag: bool | None,
) -> bool:
    """Undo only our own marker. A concurrent reviewer owns any other state."""
    sdk._update_point(
        fid, _cas={"dedup_reviewed": "merge", "dedup_target_id": sid},
        dedup_reviewed=prior_reviewed, dedup_target_id=prior_target_id, reviewed=prior_reviewed_flag,
    )
    restored = sdk._get_point(fid)
    if restored.get("id") == fid:
        state = (restored.get("dedup_reviewed"), restored.get("dedup_target_id"), restored.get("reviewed"))
        if state == (prior_reviewed, prior_target_id, prior_reviewed_flag):
            return True
        if state[:2] != ("merge", sid):
            return False
    raise _FoldBoundaryError("fold marker not cleared")


def _has_durable_record(sdk: Any) -> bool:
    """True when the SDK carries a real journal path or PG record scope."""
    from pathlib import Path

    log_path = getattr(sdk, "_event_log_path", None)
    if isinstance(log_path, (str, Path)) and bool(str(log_path)):
        return True
    scope_fn = getattr(sdk, "_pg_record_scope", None)
    if callable(scope_fn):
        scope = scope_fn()
        return isinstance(scope, tuple) and len(scope) == 2
    return False


def _events_had_explicit_target_clear(
    events: Iterable[tuple[str | None, Mapping[str, Any]]],
    point_id: str,
) -> bool:
    from .projection import EVIDENCE_FOLD_KEY

    cleared = False
    for ev_type, ev in events:
        if ev_type == "PointAdded":
            pt = ev.get("point")
            if isinstance(pt, Mapping) and pt.get("id") == point_id:
                if bool(pt.get(EVIDENCE_FOLD_KEY) or ev.get(EVIDENCE_FOLD_KEY)):
                    if "dedup_target_id" in pt:
                        cleared = pt["dedup_target_id"] is None
                else:
                    cleared = False
        elif ev_type == "PointRevised" and ev.get("id") == point_id:
            if "dedup_target_id" in ev:
                cleared = ev["dedup_target_id"] is None
        elif ev_type in ("DedupeRecorded", "DedupeRejected"):
            pt = ev.get("point")
            pid = (
                pt.get("id")
                if isinstance(pt, Mapping) and isinstance(pt.get("id"), str)
                else ev.get("id")
            )
            if pid == point_id:
                if isinstance(pt, Mapping) and "dedup_target_id" in pt:
                    cleared = pt["dedup_target_id"] is None
                elif "dedup_target_id" in ev:
                    cleared = ev["dedup_target_id"] is None
    return cleared


def _record_had_explicit_target_clear(
    sdk: Any,
    point_id: str,
    *,
    pg_conn: Any = None,
    pg_org_id: str | None = None,
    pg_graph_id: str | None = None,
) -> bool:
    """True when the durable record explicitly cleared dedup_target_id to None after creation."""
    scope = sdk._pg_record_scope()
    if scope is not None:
        live_state = sdk._journal_live_state()
        if live_state is None:
            raise RuntimeError("record cut-over state unmeasured")
        if live_state is True and getattr(sdk, "_event_log_path", None):
            log = sdk._get_event_log()
            if log is None:
                return False
            return _events_had_explicit_target_clear(
                ((ev.get("type"), ev) for ev in log.read_all()), point_id,
            )
        sql = (
            "SELECT event_type, payload FROM public.journal_event "
            "WHERE org_id = %s AND graph_id = %s "
            "AND event_type IN ('PointAdded', 'PointRevised', 'DedupeRecorded', 'DedupeRejected') "
            "AND (payload->>'id' = %s OR payload->'point'->>'id' = %s) "
            "ORDER BY seq ASC"
        )
        if pg_conn is not None and pg_org_id and pg_graph_id:
            from .record_projection import scope_connection

            cur = scope_connection(pg_conn, pg_org_id)
            try:
                cur.execute(sql, (pg_org_id, pg_graph_id, point_id, point_id))
                rows = cur.fetchall()
            finally:
                with suppress(Exception):
                    cur.close()
        else:
            with sdk._scoped_pg_record(scope[0]) as (_, cur):
                cur.execute(sql, (scope[0], scope[1], point_id, point_id))
                rows = cur.fetchall()
        events: list[tuple[str | None, Mapping[str, Any]]] = []
        for row in rows:
            if isinstance(row, Mapping):
                ev_type = row.get("event_type")
                payload = row.get("payload")
            else:
                ev_type, payload = row[0], row[1]
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    continue
            if isinstance(payload, Mapping):
                events.append((ev_type if isinstance(ev_type, str) else None, payload))
        return _events_had_explicit_target_clear(events, point_id)
    if not getattr(sdk, "_event_log_path", None):
        return False
    log = sdk._get_event_log()
    if log is None:
        return False
    return _events_had_explicit_target_clear(
        ((ev.get("type"), ev) for ev in log.read_all()), point_id,
    )


def _durable_review_diverged(
    record_state: tuple[Any, Any, Any],
    prior_state: tuple[Any, Any, Any],
    *,
    advisory_candidate: bool = False,
    durable_target_cleared: bool = False,
) -> bool:
    if record_state == prior_state:
        return False
    # _dedup_content_candidates writes an advisory dedup_target_id only on
    # the graph; an unreviewed record carrying no review fields is not a
    # competing durable decision unless the journal explicitly cleared the target.
    return not (
        advisory_candidate
        and not durable_target_cleared
        and record_state == (None, None, None)
        and prior_state[0] is None
        and prior_state[2] is None
    )


def _review_diverged_for_sdk(
    sdk: Any,
    point_id: str,
    record_state: tuple[Any, Any, Any],
    prior_state: tuple[Any, Any, Any],
    *,
    advisory_candidate: bool = False,
    pg_conn: Any = None,
    pg_org_id: str | None = None,
    pg_graph_id: str | None = None,
) -> bool:
    if record_state == prior_state:
        return False
    durable_cleared = False
    if (
        advisory_candidate
        and record_state == (None, None, None)
        and prior_state[0] is None
        and prior_state[2] is None
        and prior_state[1] is not None
    ):
        durable_cleared = _record_had_explicit_target_clear(
            sdk, point_id, pg_conn=pg_conn, pg_org_id=pg_org_id, pg_graph_id=pg_graph_id,
        )
    return _durable_review_diverged(
        record_state,
        prior_state,
        advisory_candidate=advisory_candidate,
        durable_target_cleared=durable_cleared,
    )


def _recover_fold_marker(sdk: Any, pending: Mapping[str, Any]) -> bool:
    """Inspect only the merge owned by this journal, after an interrupted commit."""
    sid, fid = pending.get("survivor"), pending.get("folded")
    if not sid or not fid:
        return False
    stored = sdk._get_point(fid) or {}
    graph_present = stored.get("id") == fid
    graph_state = (stored.get("dedup_reviewed"), stored.get("dedup_target_id"),
                   stored.get("reviewed"))
    graph_merged = graph_present and graph_state[:2] == ("merge", sid)
    prior_reviewed = pending.get("reviewed")
    prior_target_id = pending.get("target_id")
    prior_reviewed_flag = pending.get("reviewed_flag")
    prior_state = (prior_reviewed, prior_target_id, prior_reviewed_flag)
    if _has_durable_record(sdk):
        record_map = _record_point_props(sdk, [fid])
        record_present = fid in record_map
        record_fid = record_map.get(fid, {})
        record_state = (record_fid.get("dedup_reviewed"), record_fid.get("dedup_target_id"),
                        record_fid.get("reviewed"))
        record_merged = record_present and record_state[:2] == ("merge", sid)
    else:
        record_present, record_state, record_merged = graph_present, graph_state, graph_merged
    advisory = bool(stored.get("dedup_candidate")) or bool(pending.get("advisory_candidate"))
    if not graph_merged and not record_merged:
        if graph_present and record_present and _review_diverged_for_sdk(
            sdk, fid, record_state, prior_state, advisory_candidate=advisory,
        ) and graph_state == prior_state:
            from .projection import _replay_write_scope
            from .sdk import _build_fold_cas_update

            proj = sdk._get_proj()
            stmt, cas_params = _build_fold_cas_update(
                fid,
                {"dedup_reviewed": record_state[0], "dedup_target_id": record_state[1],
                 "reviewed": record_state[2]},
                {"exact": {"dedup_reviewed": prior_reviewed, "dedup_target_id": prior_target_id,
                           "reviewed": prior_reviewed_flag}},
            )
            with _replay_write_scope():
                _graph_query(proj.g, stmt + " RETURN count(n)", cas_params)
        return False
    if graph_merged and not record_merged:
        # Graph marker landed before the durable PointRevised append failed, or
        # the durable record already holds a newer competing decision. Converge
        # the lagging graph without overwriting durable ownership.
        if not record_present:
            raise _FoldBoundaryError("fold marker record state unresolved")
        diverged = _review_diverged_for_sdk(
            sdk, fid, record_state, prior_state, advisory_candidate=advisory,
        )
        target_state = record_state if diverged else prior_state
        from .projection import _replay_write_scope
        from .sdk import _build_fold_cas_update

        proj = sdk._get_proj()
        stmt, cas_params = _build_fold_cas_update(
            fid,
            {"dedup_reviewed": target_state[0], "dedup_target_id": target_state[1],
             "reviewed": target_state[2]},
            {"dedup_reviewed": "merge", "dedup_target_id": sid},
        )
        with _replay_write_scope():
            _graph_query(proj.g, stmt + " RETURN count(n)", cas_params)
        restored = sdk._get_point(fid) or {}
        if restored.get("id") == fid:
            state = (restored.get("dedup_reviewed"), restored.get("dedup_target_id"),
                     restored.get("reviewed"))
            if state == target_state:
                return not diverged
            if state[:2] != ("merge", sid):
                return False
        raise _FoldBoundaryError("fold marker not cleared")
    if not graph_merged and record_merged:
        # Compensation cleared the graph marker before its durable append failed.
        # Append the missing durable compensation only if the graph still holds
        # the exact prior state (never overwriting a concurrent reviewer decision).
        if not graph_present:
            raise _FoldBoundaryError("fold compensation unresolved: point absent from graph")
        if graph_state != prior_state:
            return False
        res = sdk._update_point(
            fid,
            _cas={"exact": {"dedup_reviewed": prior_reviewed, "dedup_target_id": prior_target_id,
                            "reviewed": prior_reviewed_flag},
                  "record_expected_merge_target": sid},
            dedup_reviewed=prior_reviewed, dedup_target_id=prior_target_id,
            reviewed=prior_reviewed_flag,
        )
        if res:
            return True
        after = sdk._get_point(fid) or {}
        after_state = (after.get("dedup_reviewed"), after.get("dedup_target_id"),
                       after.get("reviewed"))
        if after.get("id") == fid and after_state != prior_state and after_state[:2] != ("merge", sid):
            return False
        raise _FoldBoundaryError("fold compensation unresolved")
    proj = sdk._get_proj()
    kept, reads, kept_ok = _fold_provenance(proj, sid)
    incoming, versions, incoming_ok = _fold_provenance(proj, fid)
    live_sid, _ = _load_reconciliation_points(proj, ids=[sid], live_only=True)
    merged_fid, _ = _load_reconciliation_points(proj, ids=[fid], include_merged=True)
    anchors, _ = _load_reconciliation_anchors(proj, [sid, fid])
    if (live_sid and merged_fid
            and pending.get("metadata") == _fold_metadata(
                (sid, fid), {sid: live_sid[0], fid: merged_fid[0]}, anchors)
            and live_sid[0]["reviewed"] != "reject"
            and _assertion_eligible(live_sid[0]["content"])
            and _assertion_eligible(merged_fid[0]["content"])
            and kept_ok and incoming_ok and incoming.items() <= kept.items()
            and versions.items() <= reads.items()):
        return False
    return _reopen_fold(sdk, fid, sid, prior_reviewed, prior_target_id, prior_reviewed_flag)


def _record_point_props(
    sdk: Any,
    ids: list[str],
    *,
    pg_conn: Any = None,
    pg_org_id: str | None = None,
    pg_graph_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Point props from the record, including journal writes Postgres has not projected."""
    props: dict[str, dict[str, Any]] = {}
    if pg_conn is not None and pg_org_id and pg_graph_id:
        from . import record_serve

        for pid in ids:
            row_props = record_serve.read_node(
                pg_conn, org_id=pg_org_id, graph_id=pg_graph_id, label="Point", key=pid,
            )
            if isinstance(row_props, dict):
                props[pid] = dict(row_props)
    else:
        found = sdk._lookup_nodes_in_record(ids, labels=("Point",))
        props = {pid: dict(found[pid][1]) for pid in ids if pid in found}
    if sdk._pg_record_scope() is not None:
        live_state = sdk._journal_live_state()
        if live_state is None:
            raise RuntimeError("record cut-over state unmeasured")
        if live_state:
            typed = sdk._journal_truth_snapshot().get("typed_nodes") or {}
            for pid in ids:
                node = typed.get(("Point", pid))
                if isinstance(node, dict):
                    target_props = props.setdefault(pid, {})
                    target_props.update(node)
                    for _rf in ("dedup_reviewed", "dedup_target_id", "reviewed"):
                        if _rf not in node or node[_rf] is None:
                            target_props.pop(_rf, None)
    return props


def _recover_fold_stage(
    sdk: Any, sid: str, fid: str, reads: dict[str, str | None], fold: dict[str, Any],
    *,
    prior_review: tuple[Any, Any, Any] | None = None,
    survivor_review: tuple[Any, Any, Any] | None = None,
    advisory_candidate: bool = False,
) -> None:
    """Catch the cache up to a committed stage before issuing the next write."""
    from .allowance_gate import has_cache_fold_denial
    from .projection import _replay_write_scope
    from .projection.entities import _point_source_refs
    from .source_identity import resolve_source_key

    record = _record_point_props(sdk, [sid, fid])
    survivor = record.get(sid, {})
    marker = record.get(fid, {})
    if _has_durable_record(sdk):
        if fid in record:
            marker_state = (marker.get("dedup_reviewed"), marker.get("dedup_target_id"),
                            marker.get("reviewed"))
            if marker_state[:2] == ("merge", sid):
                fold["recovered"] = True
            elif prior_review is not None and _review_diverged_for_sdk(
                sdk, fid, marker_state, prior_review, advisory_candidate=advisory_candidate,
            ):
                from .sdk import _build_fold_cas_update

                proj = sdk._get_proj()
                stmt, cas_params = _build_fold_cas_update(
                    fid,
                    {"dedup_reviewed": marker_state[0], "dedup_target_id": marker_state[1],
                     "reviewed": marker_state[2]},
                    {"exact": {"dedup_reviewed": prior_review[0], "dedup_target_id": prior_review[1],
                               "reviewed": prior_review[2]}},
                )
                with _replay_write_scope():
                    _graph_query(proj.g, stmt + " RETURN count(n)", cas_params)
                raise _CompetingFoldDecisionError("durable review state superseded fold")
        if sid in record:
            survivor_state = (survivor.get("dedup_reviewed"), survivor.get("dedup_target_id"),
                              survivor.get("reviewed"))
            if survivor.get("dedup_reviewed") in {"reject", "merge"} and (
                survivor_review is None or survivor_state != survivor_review
            ):
                if survivor_review is not None:
                    from .sdk import _build_fold_cas_update

                    proj = sdk._get_proj()
                    stmt, cas_params = _build_fold_cas_update(
                        sid,
                        {"dedup_reviewed": survivor_state[0], "dedup_target_id": survivor_state[1],
                         "reviewed": survivor_state[2]},
                        {"exact": {"dedup_reviewed": survivor_review[0], "dedup_target_id": survivor_review[1],
                                   "reviewed": survivor_review[2]}},
                    )
                    with _replay_write_scope():
                        _graph_query(proj.g, stmt + " RETURN count(n)", cas_params)
                raise _CompetingFoldDecisionError("durable survivor review state superseded fold")
    elif marker.get("dedup_reviewed") == "merge" and marker.get("dedup_target_id") == sid:
        fold["recovered"] = True
    proj = sdk._get_proj()
    refs = survivor.get("extractedFromAll")
    # Property refs keep the caller's raw spelling; reads are keyed by the
    # stored Source url. Both sides resolve to one identity, as in _fold_provenance.
    resolved_refs = {
        resolve_source_key(proj.g, url) for url in _point_source_refs(refs)
    }
    if not set(reads) <= resolved_refs:
        if fold.get("recovered"):
            raise RuntimeError("committed fold evidence unavailable")
        return
    fold["evidence_recovered"] = True
    transit = survivor.get("sourceVersionTransit")
    versions = {
        resolve_source_key(proj.g, url): version
        for url, version in (transit or ())
    }
    if any(versions.get(url) != version for url, version in reads.items()):
        raise RuntimeError("recorded fold versions changed")
    if has_cache_fold_denial():
        raise RuntimeError("fold projection pending")
    edges, _, complete = _fold_provenance(proj, sid)
    if not complete or not set(reads) <= set(edges.values()):
        with _replay_write_scope():
            proj._link_source(sid, sorted(reads), source_versions=versions)
            _graph_query(
                proj.g, "MATCH (n:Point {id:$id}) SET n.extractedFrom=$ref, "
                "n.extractedFromAll=$refs, n.sourceVersionTransit=$transit",
                {"id": sid, "ref": survivor.get("extractedFrom"), "refs": refs, "transit": transit},
            )


def _apply_reconciliation_fold(
    sdk: Any, survivor: dict[str, Any], folded: dict[str, Any],
    anchors: Mapping[str, Sequence[str]], required: dict[str, str],
    reads: dict[str, str | None], incoming_edges: dict[str, str],
    incoming_versions: dict[str, str | None], *, recovered: bool = False,
) -> list[str]:
    """Transfer and read back every source before recording a non-destructive fold."""
    proj = sdk._get_proj()
    sid, fid = survivor["id"], folded["id"]
    edges, versions, complete = _fold_provenance(proj, sid)
    if not edges or not edges.items() <= required.items() or not versions.items() <= reads.items():
        raise RuntimeError("survivor evidence changed")
    if _fold_provenance(proj, fid) != (incoming_edges, incoming_versions, True):
        raise RuntimeError("incoming evidence changed before attachment")
    present = sorted(set(edges.values()))
    missing = sorted(set(required.values()).difference(present))
    if missing or not complete:
        sdk._fold_source_evidence(sid, present, missing, restate_versions=reads)
    if not _pair_current(proj, survivor, folded, anchors):
        raise RuntimeError("fold endpoints changed during attachment")
    attached, actual, complete = _fold_provenance(proj, sid)
    if not complete or attached != required or actual != reads:
        raise RuntimeError("source attachment incomplete")
    if _fold_provenance(proj, fid) != (incoming_edges, incoming_versions, True):
        raise RuntimeError("incoming evidence changed during attachment")
    # Forced merge aliases are user decisions. A recovered marker is already in
    # the record, so it converges in replay scope without a second journal append.
    if recovered:
        from .projection import _replay_write_scope
        from .sdk import _build_fold_cas_update

        stmt, cas_params = _build_fold_cas_update(
            fid,
            {"dedup_reviewed": "merge", "dedup_target_id": sid, "reviewed": True},
            {"survivor_id": sid, "survivor": survivor, "folded": folded},
        )
        with _replay_write_scope():
            res = _graph_query(proj.g, stmt + " RETURN count(n)", cas_params)
        if not res.result_set or not res.result_set[0] or int(res.result_set[0][0] or 0) < 1:
            raise _FoldBoundaryError("fold endpoints changed before recovered marker")
    elif not sdk._update_point(
        fid, _cas={"survivor_id": sid, "survivor": survivor, "folded": folded},
        dedup_reviewed="merge", dedup_target_id=sid, reviewed=True,
    ):
        raise _FoldBoundaryError("fold endpoints changed before marker")
    try:
        stored = sdk._get_point(fid) or {}
        if stored.get("dedup_reviewed") != "merge" or stored.get("dedup_target_id") != sid:
            raise _FoldBoundaryError("fold marker not persisted")
        verified = (_fold_provenance(proj, sid) == (required, reads, True)
                    and _fold_provenance(proj, fid) == (incoming_edges, incoming_versions, True)
                    and _fold_endpoints_intact(proj, survivor, folded, anchors))
    except _FoldBoundaryError:
        raise
    except Exception as exc:
        raise _FoldBoundaryError("evidence verification failed at merge boundary") from exc
    if not verified:
        try:
            _reopen_fold(sdk, fid, sid, folded["reviewed"], folded["dedup_target_id"], folded["reviewed_flag"])
        except _FoldBoundaryError:
            raise
        except Exception as exc:
            raise _FoldBoundaryError("fold compensation failed at merge boundary") from exc
        raise _FoldBoundaryError("evidence changed at merge boundary")
    return missing


def _fold_metadata(
    pair: tuple[str, str], points: Mapping[str, Mapping[str, Any]], anchors: Mapping[str, Sequence[str]],
) -> str:
    snapshot = [(points[i]["content"], points[i]["point_kind"], points[i]["context"],
                 points[i].get("status"), sorted(anchors[i]))
                for i in pair]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def _valid_pending_fold(candidate: Any) -> bool:
    if not isinstance(candidate, Mapping):
        return False
    sid = candidate.get("survivor")
    fid = candidate.get("folded")
    raw_from = candidate.get("from")
    raw_to = candidate.get("to")
    reads = candidate.get("reads")
    urls = candidate.get("urls")
    metadata = candidate.get("metadata")
    return (
        isinstance(sid, str) and bool(sid)
        and isinstance(fid, str) and bool(fid) and sid != fid
        and isinstance(raw_from, list) and bool(raw_from)
        and all(isinstance(x, str) and bool(x) for x in raw_from)
        and isinstance(raw_to, list) and bool(raw_to)
        and all(isinstance(x, str) and bool(x) for x in raw_to)
        and isinstance(reads, Mapping) and bool(reads)
        and all(isinstance(k, str) and bool(k) and (v is None or isinstance(v, str)) for k, v in reads.items())
        and isinstance(urls, Mapping) and bool(urls)
        and all(isinstance(k, str) and bool(k) and isinstance(v, str) and bool(v) for k, v in urls.items())
        and (set(raw_from) | set(raw_to)) == set(urls)
        and set(urls.values()) == set(reads)
        and isinstance(metadata, str) and bool(metadata)
        and (candidate.get("reviewed") is None or isinstance(candidate.get("reviewed"), str))
        and (candidate.get("target_id") is None or isinstance(candidate.get("target_id"), str))
        and (candidate.get("reviewed_flag") is None or isinstance(candidate.get("reviewed_flag"), bool))
        and (candidate.get("recheck") is None or isinstance(candidate.get("recheck"), bool))
        and (candidate.get("advisory_candidate") is None or isinstance(candidate.get("advisory_candidate"), bool))
    )


def _pending_fold_eligible(
    proj: Any, pending: Mapping[str, Any], points: Mapping[str, Mapping[str, Any]],
    anchors: Mapping[str, Sequence[str]], sources: Mapping[str, set[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Restore original witnesses only for the exact transfer that was interrupted."""
    from .dedup_service import independent_sources

    sid, fid = pending.get("survivor"), pending.get("folded")
    if not sid or not fid or sid not in points or fid not in points:
        return False
    survivor, folded = points[sid], points[fid]
    raw_to, raw_from = pending.get("to", ()), pending.get("from", ())
    if not isinstance(raw_to, (list, tuple, set)) or not isinstance(raw_from, (list, tuple, set)):
        return False
    prior, incoming = set(raw_to), set(raw_from)
    if not (
        _is_live_survivor(survivor)
        and survivor["point_kind"] == folded["point_kind"]
        and survivor["context"] == folded["context"]
        and anchors[sid] == anchors[fid]
        and all(p["reviewed"] != "reject" and _assertion_eligible(p["content"]) for p in (survivor, folded))
        and independent_sources(prior, incoming)
        and sources[fid] == incoming
        and prior <= sources[sid]
        and pending.get("metadata") == _fold_metadata((sid, fid), points, anchors)
    ):
        return False
    reads = pending.get("reads")
    saved_urls = pending.get("urls")
    expected_urls = {i: source_meta.get(i, {}).get("url") for i in sources[sid] | sources[fid]}
    if not all(expected_urls.values()):
        return False
    if (
        not isinstance(saved_urls, Mapping)
        or set(saved_urls) != (prior | incoming)
        or any(saved_urls.get(i) != expected_urls.get(i) for i in prior | incoming)
    ):
        return False
    if not isinstance(reads, Mapping) or set(reads) != set(saved_urls.values()):
        return False
    fid_edges, fid_versions, _ = _fold_provenance(proj, fid)
    if (
        set(fid_edges) != incoming
        or any(fid_edges[i] != saved_urls[i] for i in incoming)
        or not fid_versions.items() <= reads.items()
    ):
        return False
    sid_edges, sid_versions, _ = _fold_provenance(proj, sid)
    return not (
        set(sid_edges) != sources[sid]
        or any(sid_edges[i] != expected_urls[i] for i in sources[sid])
        or any(ver != reads[url] for url, ver in sid_versions.items() if url in reads)
    )


def run_retrospective_reconciliation(
    sdk: Any,
    *,
    budget: ConsolidationBudget | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    force_full: bool = False,
    since: datetime | str | None = None,
) -> dict[str, Any]:
    """Run ONE incremental retrospective cross-source reconciliation pass.

    AD-2 pipeline: blocking (shared anchors + rare tokens + record FTS/pgvector
    seeds) → cheap deterministic Stage 1 → Stage 2 confirmation only on a
    proposed write. Enforces ``#14924`` (independent cross-source disagreement
    emits NAND, never silent supersession) and D7 (high-impact NANDs route to
    the VOI-ranked Clarify queue; low-risk folds/writes run autonomously cited
    to the T4 consolidation agent source).
    """
    cfg = budget if budget is not None else ConsolidationBudget()
    ref_now = _now_utc(now)
    now_iso = ref_now.isoformat()
    proj = sdk._get_proj()
    receipts: list[dict[str, Any]] = []
    stats: dict[str, Any] = {
        **_outcome(receipts),
        "proposal_attempts": 0,
        "mode": "full" if force_full else "incremental",
        "backend": "embedded_blocking",
        "retrieval_state": "unconfigured",
        "failed_legs": [],
        "scanned_points": 0,
        "dirty_points": 0,
        "points_truncated": False,
        "candidate_pairs": 0,
        "pairs_truncated": False,
        "contradictions_found": 0,
        "nands_written": 0,
        "nands_clarified": 0,
        "duplicates_found": 0,
        "duplicates_folded": 0,
        "assessments": [],
        "folds": [],
        "proposals": [],
        "clarify_items": [],
        "agent_source_id": None,
        "budget_capped": False,
    }
    # Structural links can be written even when pair discovery is disabled.
    recover_contended: list[bool] = []
    if not dry_run and cfg.max_nodes > 0 and cfg.max_proposals > 0:
        receipts.extend(_recover_links(sdk, cfg.max_proposals, contended_out=recover_contended))
        stats.update(_outcome(receipts))
        stats["proposal_attempts"] = len(receipts)
        if recover_contended:
            stats["status"] = "incomplete"
            return stats
        if len(receipts) >= cfg.max_proposals:
            stats["budget_capped"] = True
            return stats

    if (
        cfg.max_nodes <= 0
        or cfg.max_reconciliation_points <= 0
        or cfg.max_reconciliation_pairs <= 0
    ):
        stats["budget_capped"] = True
        return stats

    watermark = _read_reconciliation_watermark(proj)
    # Load the whole live-Point index (O(N), one read) so a bounded dirty scan
    # still blocks new claims against every older claim; max_reconciliation_points
    # bounds how many dirty points are processed per cycle (cursor-safe).
    points, points_truncated = _load_reconciliation_points(proj, limit=None)
    previous, progress_version = _read_pair_progress_versioned(proj)
    cas_box = [progress_version]
    cas_token = _PROGRESS_CAS_STATE.set(cas_box)
    try:
        def _pair_key_of(entry: Mapping[str, Any]) -> tuple[str, str]:
            left, right = sorted((str(entry["survivor"]), str(entry["folded"])))
            return (left, right)

        def _append_preserved_fold(
            queue: list[dict[str, Any]],
            entry: Mapping[str, Any],
            *,
            keep_existing: bool = False,
        ) -> None:
            pair_key = _pair_key_of(entry)
            for idx, existing in enumerate(queue):
                if _pair_key_of(existing) == pair_key:
                    if not keep_existing:
                        queue[idx] = dict(entry)
                    return
            queue.append(dict(entry))

        def _drop_preserved_pair(queue: list[dict[str, Any]], a_id: str, b_id: str) -> None:
            left, right = sorted((str(a_id), str(b_id)))
            pair_key = (left, right)
            queue[:] = [entry for entry in queue if _pair_key_of(entry) != pair_key]

        def _recovery_failure(err_name: str, fold_obj: Any = None) -> dict[str, Any]:
            surv = fold_obj.get("survivor") if isinstance(fold_obj, Mapping) else None
            fld = fold_obj.get("folded") if isinstance(fold_obj, Mapping) else None
            fold_err: dict[str, Any] = {
                "kind": "cross_source_dedup_fold",
                "survivor_id": surv,
                "folded_id": fld,
                "cross_source": True,
                "sources_attached": [],
                "written": False,
                "committed": False,
                "recovered": True,
                "write_error": err_name,
                "source_fold_error": err_name,
            }
            stats["folds"].append(fold_err)
            receipts.append(fold_err)
            stats.update(_outcome(receipts))
            stats["proposal_attempts"] = len(receipts)
            return stats

        raw_fold = previous.get("fold")
        raw_preserved_list = previous.get("preserved_folds")
        raw_preserved_legacy = previous.get("preserved_fold")
        preserved_folds: list[dict[str, Any]] = []
        if raw_preserved_list is not None:
            if not isinstance(raw_preserved_list, list):
                return _recovery_failure("RuntimeError", raw_preserved_list)
            for item in raw_preserved_list:
                if not _valid_pending_fold(item):
                    return _recovery_failure("RuntimeError", item)
                _append_preserved_fold(preserved_folds, dict(item))
        if raw_preserved_legacy not in (None, {}):
            if not _valid_pending_fold(raw_preserved_legacy):
                return _recovery_failure("RuntimeError", raw_preserved_legacy)
            _append_preserved_fold(preserved_folds, dict(raw_preserved_legacy))
        orphan_fold_key: str | None = None
        orphan_fold_raw: Any = None
        if raw_fold in (None, {}):
            orphan_rows = proj.g.ro_query(
                "MATCH (w:ConsolidationWatermark) "
                "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL "
                "RETURN w.id, w.progressJson, "
                "(w.owner IS NULL OR coalesce(w.expiresAt, 0) < timestamp()) "
                "ORDER BY w.id ASC"
            ).result_set
            if orphan_rows:
                orphan_rows = sorted(orphan_rows, key=lambda r: (not bool(r[2]), str(r[0])))
                orphan_fold_key = str(orphan_rows[0][0])
                orphan_fold_raw = orphan_rows[0][1]
            elif preserved_folds:
                raw_fold = preserved_folds.pop(0)

        pending: dict[str, Any] = {}
        recovered_reopen_pair: tuple[str, str] | None = None
        has_raw_fold = raw_fold not in (None, {}) or orphan_fold_key is not None
        if has_raw_fold:
            if dry_run:
                candidate = raw_fold
                if orphan_fold_key is not None:
                    try:
                        candidate = json.loads(orphan_fold_raw)
                    except Exception as exc:
                        return _recovery_failure(type(exc).__name__)
                if not _valid_pending_fold(candidate):
                    return _recovery_failure("RuntimeError", candidate)
                pending = dict(candidate)
                _drop_preserved_pair(
                    preserved_folds, str(pending["survivor"]), str(pending["folded"]),
                )
            else:
                recovery_locks = ExitStack()
                recovery_completed = False
                try:
                    candidate = raw_fold
                    if orphan_fold_key is not None:
                        try:
                            candidate = json.loads(orphan_fold_raw)
                        except Exception as exc:
                            raise _FoldBoundaryError("malformed pending fold journal") from exc
                    if not _valid_pending_fold(candidate):
                        raise _FoldBoundaryError("malformed pending fold journal")
                    pending = dict(candidate)
                    _drop_preserved_pair(
                        preserved_folds, str(pending["survivor"]), str(pending["folded"]),
                    )
                    sid_p = str(pending["survivor"])
                    fid_p = str(pending["folded"])
                    fid_live = any(p["id"] == fid_p for p in points)
                    record_merged = False
                    record_diverged = False
                    if fid_live and _has_durable_record(sdk):
                        record_map = _record_point_props(sdk, [fid_p])
                        if fid_p in record_map:
                            record_fid = record_map[fid_p]
                            record_state = (
                                record_fid.get("dedup_reviewed"),
                                record_fid.get("dedup_target_id"),
                                record_fid.get("reviewed"),
                            )
                            prior_state = (
                                pending.get("reviewed"),
                                pending.get("target_id"),
                                pending.get("reviewed_flag"),
                            )
                            fid_point = next((p for p in points if p["id"] == fid_p), None)
                            record_merged = record_state[:2] == ("merge", sid_p)
                            record_diverged = _review_diverged_for_sdk(
                                sdk,
                                fid_p,
                                record_state,
                                prior_state,
                                advisory_candidate=(
                                    bool((fid_point or {}).get("dedup_candidate"))
                                    or bool(pending.get("advisory_candidate"))
                                ),
                            )
                    fold_key = orphan_fold_key or (
                        "fold:" + hashlib.sha256(json.dumps(sorted([sid_p, fid_p])).encode()).hexdigest()
                    )
                    has_pair_orphan = False
                    if orphan_fold_key is None:
                        pair_orphan_rows = proj.g.ro_query(
                            "MATCH (w:ConsolidationWatermark {id:$key}) "
                            "WHERE w.progressJson IS NOT NULL RETURN w.progressJson",
                            params={"key": fold_key},
                        ).result_set
                        has_pair_orphan = bool(pair_orphan_rows)
                    if (
                        not fid_live
                        or record_merged
                        or record_diverged
                        or orphan_fold_key is not None
                        or has_pair_orphan
                    ):
                        lease = {"key": fold_key, "owner": uuid4().hex}
                        claim_rows = _claim_transfer(sdk, lease, recovery_locks)

                        def _release_recovery(
                            lease_arg: dict[str, str] = lease,
                        ) -> None:
                            _release_transfer(
                                proj, lease_arg, {"committed": False}, recovery_completed,
                            )

                        recovery_locks.callback(_release_recovery)
                        _, cur_ver = _read_pair_progress_versioned(proj)
                        if cur_ver != cas_box[0]:
                            raise _ProgressConflictError("reconciliation progress changed before recovery")
                        if orphan_fold_key is None and claim_rows and claim_rows[0][0] is not None:
                            try:
                                claim_orphan = json.loads(claim_rows[0][0])
                            except Exception as exc:
                                raise _FoldBoundaryError("malformed pending fold journal") from exc
                            if not _valid_pending_fold(claim_orphan):
                                raise _FoldBoundaryError("malformed pending fold journal")
                        if not fid_live or record_merged or record_diverged:
                            reopened_marker = _recover_fold_marker(sdk, pending)
                            if reopened_marker:
                                # A merge marker hides the incoming Point from the live scan. Put
                                # it back before loading Sources or advancing any cursor.
                                if not fid_live:
                                    reopened, _ = _load_reconciliation_points(proj, ids=[fid_p])
                                    points.extend(reopened)
                                left_r, right_r = sorted((sid_p, fid_p))
                                recovered_reopen_pair = (left_r, right_r)
                                updated_prev: dict[str, Any] = {
                                    **previous,
                                    "fold": {**pending, "recheck": True},
                                }
                                if orphan_fold_key is not None:
                                    existing_def = {
                                        (str(x[0]), str(x[1]))
                                        for x in previous.get("deferred", ())
                                        if isinstance(x, (list, tuple)) and len(x) == 2
                                    }
                                    existing_def.add((left_r, right_r))
                                    updated_prev["deferred"] = sorted(existing_def)
                                updated_prev.pop("preserved_fold", None)
                                if preserved_folds:
                                    updated_prev["preserved_folds"] = list(preserved_folds)
                                else:
                                    updated_prev.pop("preserved_folds", None)
                                _save_pair_progress(proj, updated_prev)
                                previous = updated_prev
                                pending = dict(updated_prev["fold"])
                            else:
                                if record_diverged:
                                    refreshed, _ = _load_reconciliation_points(proj, ids=[fid_p])
                                    points = [p for p in points if p["id"] != fid_p] + refreshed
                                if orphan_fold_key is not None:
                                    pending = {}
                            recovery_completed = True
                        elif orphan_fold_key is not None:
                            by_id_live = {p["id"]: p for p in points}
                            if (
                                sid_p in by_id_live
                                and fid_p in by_id_live
                                and by_id_live[sid_p]["reviewed"] != "reject"
                                and by_id_live[fid_p]["reviewed"] != "reject"
                            ):
                                left_r, right_r = sorted((sid_p, fid_p))
                                recovered_reopen_pair = (left_r, right_r)
                                existing_def = {
                                    (str(x[0]), str(x[1]))
                                    for x in previous.get("deferred", ())
                                    if isinstance(x, (list, tuple)) and len(x) == 2
                                }
                                existing_def.add((left_r, right_r))
                                updated_prev = {
                                    **previous,
                                    "deferred": sorted(existing_def),
                                    "fold": {**pending, "recheck": True},
                                }
                                updated_prev.pop("preserved_fold", None)
                                if preserved_folds:
                                    updated_prev["preserved_folds"] = list(preserved_folds)
                                else:
                                    updated_prev.pop("preserved_folds", None)
                                _save_pair_progress(proj, updated_prev)
                                previous = updated_prev
                                pending = dict(updated_prev["fold"])
                            else:
                                pending = {}
                            recovery_completed = True
                        else:
                            # Pair progress already holds the retry at the verified version
                            # and fid is live & unmerged; safe to drop the stale duplicate orphan.
                            recovery_completed = True
                except Exception as exc:
                    err_name = (
                        (type(exc.__cause__).__name__ if exc.__cause__ is not None else "RuntimeError")
                        if isinstance(exc, _FoldBoundaryError)
                        else type(exc).__name__
                    )
                    return _recovery_failure(err_name, pending if pending else raw_fold)
                finally:
                    recovery_locks.close()
        stats["points_truncated"] = bool(points_truncated)
        stats["scanned_points"] = len(points)
        point_ids = [str(p["id"]) for p in points]
        links, source_meta = _load_reconciliation_sources(proj, point_ids)
        anchors_by_point, anchor_meta = _load_reconciliation_anchors(proj, point_ids)
        point_by_id = {str(p["id"]): p for p in points}
        # Promotion can change status without moving the Point or Source timestamp.
        current_drafts = {pid for pid, p in point_by_id.items() if not _is_live_survivor(p)}
        previous_drafts = set(watermark["draft_ids"]) if watermark is not None else set()
        promoted_ids = (previous_drafts & point_by_id.keys()) - current_drafts
        changes = sorted(_reconciliation_change_key(p, links, source_meta) for p in points)
        since_dt = _parse_iso(since) if isinstance(since, str) else since
        if since_dt is not None and not force_full:
            mode = "since"
            threshold = _now_utc(since_dt).isoformat()
            changes = [key for key in changes if key[0] >= threshold]
        elif watermark is not None and not force_full:
            mode = "incremental"
            cursor = (watermark["updated_at"], watermark["last_id"])
            changes = [key for key in changes if key > cursor or key[1] in promoted_ids]
        else:
            mode = "full"
        dirty_ids = [pid for _, pid in changes]
        dirty_cap = int(cfg.max_reconciliation_points)
        dirty_truncated = len(dirty_ids) > dirty_cap
        if dirty_truncated:
            dirty_ids = dirty_ids[:dirty_cap]
            stats["budget_capped"] = True
        stats["mode"] = mode
        stats["dirty_points"] = len(dirty_ids)
        stats["dirty_points_truncated"] = bool(dirty_truncated)

        existing_nand = _load_existing_nand_pairs(proj, point_ids)
        existing_clarify_pairs = _load_existing_clarify_conflict_pairs(proj, point_ids)
        resolved_pairs = existing_nand | existing_clarify_pairs
        # Recovery already spent an attempt on each committed NAND, even when
        # quota prevents its slots from appearing in the graph this pass.
        for receipt in receipts:
            if receipt["relation"] == "refutes" and receipt["committed"]:
                left, right = sorted((receipt["from_id"], receipt["to_id"]))
                resolved_pairs.add((left, right))
        # Pages depend on active postings, abstentions only on both endpoints.
        # Mutation retries are separate: attaching evidence can itself change the snapshot.
        sources = {pid: _point_source_identity_set(p, links, source_meta)
                   for pid, p in point_by_id.items()}
        def digest(value: Any) -> str:
            return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

        versions = {
            pid: digest([6, p, [anchor_meta[aid] for aid in anchors_by_point[pid]],
                         [(sid, source_meta[sid]) for sid in sorted(sources[pid])]])
            for pid, p in point_by_id.items()
        }
        examined = {
            (a, b) for a, b, va, vb in previous.get("examined", [])
            if versions.get(a) == va and versions.get(b) == vb
        }
        resolved_pairs |= examined
        recheck_pair: tuple[str, str] | None = None
        if pending and not _pending_fold_eligible(proj, pending, point_by_id, anchors_by_point, sources, source_meta):
            if pending.get("recheck") or recovered_reopen_pair is not None:
                from .dedup_service import independent_sources

                sid_p, fid_p = pending.get("survivor"), pending.get("folded")
                if sid_p in point_by_id and fid_p in point_by_id:
                    pair_key = sorted((str(sid_p), str(fid_p)))
                    a_p, b_p = pair_key[0], pair_key[1]
                    if (
                        point_by_id[a_p]["reviewed"] != "reject"
                        and point_by_id[b_p]["reviewed"] != "reject"
                        and point_by_id[a_p]["point_kind"] == point_by_id[b_p]["point_kind"]
                        and anchors_by_point[a_p] == anchors_by_point[b_p]
                        and independent_sources(sources[a_p], sources[b_p])
                        and (a_p, b_p) not in resolved_pairs
                    ):
                        recheck_pair = (a_p, b_p)
            pending = {}

        pairs, truncated, retrieval = _generate_reconciliation_pairs(
            sdk, points, dirty_ids, anchors_by_point,
            max_pairs=cfg.max_reconciliation_pairs,
            exclude_pairs=resolved_pairs, sources=sources, progress=previous, versions=versions,
        )
        if recheck_pair is not None and recheck_pair not in pairs and recheck_pair not in resolved_pairs:
            if len(pairs) < cfg.max_reconciliation_pairs:
                pairs.append(recheck_pair)
                retrieval.deferred.discard(recheck_pair)
            else:
                retrieval.deferred.add(recheck_pair)
                truncated = True
        if pending:
            left, right = sorted((pending["survivor"], pending["folded"]))
            retry = (left, right)
            if retry not in resolved_pairs:
                if retry not in pairs and len(pairs) >= cfg.max_reconciliation_pairs:
                    if recovered_reopen_pair is not None:
                        _append_preserved_fold(preserved_folds, pending)
                        pending = {}
                        truncated = True
                    else:
                        displaced = pairs.pop()
                        retrieval.deferred.add(displaced)
                        for pid in displaced:
                            retrieval.point_more_pairs[pid] = True
                        truncated = True
                        pairs = [retry] + [pair for pair in pairs if pair != retry]
                else:
                    pairs = [retry] + [pair for pair in pairs if pair != retry]
            else:
                pending = {}
        if preserved_folds:
            truncated = True
        stats["retrieval_state"] = retrieval.state
        stats["failed_legs"] = list(retrieval.failed_legs)
        if retrieval.state != "unconfigured":
            stats["backend"] = "record+blocking"
        stats["pairs_truncated"] = truncated
        if truncated:
            stats["budget_capped"] = True
        stats["candidate_pairs"] = len(pairs)

        # Selecting a carried pair takes it off the queue, but its original
        # posting may be gone. Keep it recoverable through every intervening
        # checkpoint until its own assessment or write is durable.
        pending_carried = {(a, b) for a, b in previous.get("deferred", ())}.intersection(pairs)
        if recheck_pair is not None and recheck_pair in pairs:
            pending_carried.add(recheck_pair)

        progress_cleared = False
        progress_conflict = False
        transfer_contended = bool(recover_contended)

        def save_progress(*, finish: bool = False) -> None:
            nonlocal progress_cleared
            all_folds: list[dict[str, Any]] = []
            if pending:
                _append_preserved_fold(all_folds, pending)
            for entry in preserved_folds:
                _append_preserved_fold(all_folds, entry, keep_existing=True)
            active_fold = all_folds[0] if all_folds else {}
            extra_preserved = all_folds[1:]
            progress_cleared = finish and not active_fold
            if finish and not active_fold:
                _save_pair_progress(proj, {})
                return
            checkpoint_deferred = retrieval.deferred | pending_carried
            for entry in all_folds:
                left, right = sorted((entry["survivor"], entry["folded"]))
                checkpoint_deferred.discard((left, right))
            payload: dict[str, Any] = {
                "points": retrieval.points,
                "deferred": sorted(checkpoint_deferred),
                "next_pid": retrieval.next_pid,
                "attempts": [[a, b, count] for (a, b), count in sorted(retrieval.attempts.items())],
                "examined": [[a, b, versions[a], versions[b]] for a, b in sorted(examined)],
                "fold": active_fold,
            }
            if extra_preserved:
                payload["preserved_folds"] = extra_preserved
            _save_pair_progress(proj, payload)

        confirmed_pairs: list[dict[str, Any]] = []
        # Loading the pack catalog for every pair makes dense pages prohibitively
        # expensive. All pairs in a pass must see the same declarations.
        constraints = _declared_reconciliation_constraints() if pairs else ()
        for ida, idb in pairs:
            a, b = point_by_id[ida], point_by_id[idb]
            anchors = anchors_by_point[ida]
            names = _shared_anchor_name_tokens(anchors, anchor_meta)
            phrases = {tuple(_TOKEN_RE.findall(anchor_meta[aid]["name"].lower())) for aid in anchors}
            proposal = _classify_reconciliation_pair(
                a, b, shared_anchor_names=names, constraints=constraints,
            )
            result = _confirm_reconciliation_verdict(
                proposal, a, b, shared_anchor_names=names, shared_anchor_phrases=phrases, constraints=constraints,
            )
            assessment = {
                **result, "claim_a_id": ida, "claim_b_id": idb,
                "shared_anchors": anchors, "source_independent": True,
                "action": "abstain",
            }
            stats["assessments"].append(assessment)
            retrieval.attempts[ida, idb] = retrieval.attempts.get((ida, idb), 0) + 1
            if not result["confirmed"]:
                examined.add((ida, idb))
                pending_carried.discard((ida, idb))
                continue
            impact = 0.0
            if result["verdict"] == "contradiction":
                stats["contradictions_found"] += 1
                impact = max(
                    _claim_impact(proj, p, anchors_by_point=anchors_by_point,
                                  anchor_meta=anchor_meta, links=links, source_meta=source_meta)
                    for p in (a, b)
                )
            else:
                stats["duplicates_found"] += 1
            assessment["impact"] = impact
            assessment["voi_score"] = compute_voi(impact, result["confidence"])
            confirmed_pairs.append(assessment)

        # D7 admits by value of information across all confirmed conflicts.
        confirmed_pairs.sort(key=lambda item: (
            -item["voi_score"], item["claim_a_id"], item["claim_b_id"],
        ))
        if pending:
            confirmed_pairs.sort(key=lambda item: {item["claim_a_id"], item["claim_b_id"]}
                                 != {pending["survivor"], pending["folded"]})
        writes = len(receipts)
        agent_source_id: str | None = None
        for position, assessment in enumerate(confirmed_pairs):
            ida, idb = assessment["claim_a_id"], assessment["claim_b_id"]
            a, b = point_by_id[ida], point_by_id[idb]
            kind = assessment["verdict"]
            confidence = assessment["confidence"]
            band = assessment["band"]
            evidence = assessment["evidence"]
            impact = assessment["impact"]
            if writes >= cfg.max_proposals:
                retrieval.point_deferred.update((ida, idb))
                stats["budget_capped"] = True
                assessment["action"] = "write_capped"
                continue
            if not _pair_current(proj, a, b, anchors_by_point):
                assessment["action"] = "stale"
                retrieval.point_deferred.update((ida, idb))
                continue
            current_links, meta = _load_reconciliation_sources(proj, [ida, idb])
            if any(
                _point_source_identity_set(point_by_id[i], current_links, meta)
                != _point_source_identity_set(point_by_id[i], links, source_meta)
                for i in (ida, idb)
            ):
                assessment["action"] = "sources_changed"
                retrieval.point_deferred.update((ida, idb))
                continue
            if kind == "duplicate":
                from .dedup_service import resolve_claim

                survivor, folded = sorted((a, b), key=lambda p: (
                    not _is_live_survivor(p), -len(sources[p["id"]]), -p["confidence"], p["updated_at"], p["id"],
                ))
                sid, fid = survivor["id"], folded["id"]
                prior_sources = sources[sid]
                is_pending_pair = bool(pending and {pending["survivor"], pending["folded"]} == {ida, idb})
                if is_pending_pair:
                    sid, fid = pending["survivor"], pending["folded"]
                    survivor, folded = point_by_id[sid], point_by_id[fid]
                    # Only this transfer can use its original witnesses. Every
                    # other comparison must see the live, partially joined set.
                    prior_sources = set(pending["to"]) | (sources[sid] - set(pending["from"]))
                preserved_endpoints = {
                    str(ep)
                    for pf in preserved_folds
                    for ep in (pf.get("survivor"), pf.get("folded"))
                    if ep
                }
                preserved_folded_ids = {
                    str(pf.get("folded"))
                    for pf in preserved_folds
                    if pf.get("folded")
                }
                if (
                    not is_pending_pair
                    and (fid in preserved_endpoints or sid in preserved_folded_ids)
                ):
                    retrieval.deferred.add((ida, idb))
                    retrieval.point_deferred.update((ida, idb))
                    truncated = True
                    assessment["action"] = "deferred_for_preserved_fold"
                    continue
                decision = resolve_claim(
                    dict(
                        folded,
                        content=unicodedata.normalize("NFC", str(folded.get("content") or "")),
                        about_entities=anchors_by_point[fid],
                    ),
                    [dict(
                        survivor,
                        content=unicodedata.normalize("NFC", str(survivor.get("content") or "")),
                        about_entities=anchors_by_point[sid],
                    )],
                    prior_sources={sid: sorted(prior_sources)},
                    source=min(sources[fid] - prior_sources),
                )
                if not decision.is_fold or decision.prior_id != sid or decision.union_entities or (
                    a["reviewed"] == "reject" or b["reviewed"] == "reject"
                ):
                    examined.add((ida, idb))
                    pending_carried.discard((ida, idb))
                    continue
                required = {i: meta[i]["url"] for i in sources[sid] | sources[fid]}
                fold: dict[str, Any] = {
                    "kind": "cross_source_dedup_fold", "survivor_id": sid, "folded_id": fid,
                    "cross_source": True, "band": band, "confidence": confidence,
                    "sources_attached": [], "written": False,
                }
                stats["folds"].append(fold)
                assessment |= {"action": "fold", "survivor_id": sid, "folded_id": fid}
                writes += 1
                if dry_run:
                    fold["planned"] = True
                    continue
                pinned = None
                kept_edges: dict[str, str] = {}
                verifying = False
                fold_claimed = False
                existing_orphan = False
                fold_state = [False]
                fold_locks = ExitStack()
                try:
                    key = "fold:" + hashlib.sha256(json.dumps(sorted([sid, fid])).encode()).hexdigest()
                    lease = {"key": key, "owner": uuid4().hex}
                    claim_rows = _claim_transfer(sdk, lease, fold_locks)
                    existing_orphan = bool(claim_rows and claim_rows[0][0] is not None)
                    fold_claimed = True

                    def _release_fold(
                        lease_arg: dict[str, str] = lease,
                        fold_arg: dict[str, Any] = fold,
                        state_arg: list[bool] = fold_state,
                    ) -> None:
                        _release_transfer(proj, lease_arg, fold_arg, state_arg[0])

                    fold_locks.callback(_release_fold)
                    if existing_orphan:
                        raise _ProgressConflictError("pending fold verification journal exists")
                    if not all(required.values()):
                        raise ValueError("source URL unavailable")
                    # Pin both sets of reads before the first journal append. A
                    # single edge cannot losslessly represent two different reads
                    # of the same Source, even when both claims have identical text.
                    kept_edges, kept, _ = _fold_provenance(proj, sid)
                    incoming_edges, incoming, _ = _fold_provenance(proj, fid)
                    retrying = bool(pending and (sid, fid) == (pending["survivor"], pending["folded"]))
                    if retrying:
                        saved_urls = pending.get("urls") or {}
                        saved_reads = pending.get("reads") or {}
                        urls_ok = (
                            isinstance(saved_urls, Mapping)
                            and saved_urls.items() <= required.items()
                            and isinstance(saved_reads, Mapping)
                            and all(
                                kept[u] == saved_reads[u]
                                for u in kept.keys() & saved_reads.keys()
                            )
                        )
                        reads = {**kept, **saved_reads} if urls_ok else {}
                    else:
                        urls_ok = True
                        reads = kept | incoming
                    if ((retrying and not urls_ok)
                            or not kept.items() <= reads.items() or not incoming.items() <= reads.items()
                            or set(kept_edges) != sources[sid] or set(incoming_edges) != sources[fid]
                            or set(reads) != set(required.values())):
                        # A permanent incompatibility cannot be fixed by retrying
                        # the same transfer. Leave both Points intact and move on.
                        assessment["action"] = "incompatible_source_reads"
                        examined.add((ida, idb))
                        pending_carried.discard((ida, idb))
                        if retrying:
                            pending = {}
                            _drop_preserved_pair(preserved_folds, sid, fid)
                        fold_state[0] = True
                        continue
                    pending = {"survivor": sid, "folded": fid, "from": sorted(sources[fid]),
                               "to": sorted(prior_sources), "reads": reads, "urls": dict(required),
                               "reviewed": folded["reviewed"], "target_id": folded["dedup_target_id"],
                               "reviewed_flag": folded["reviewed_flag"],
                               "advisory_candidate": bool(folded.get("dedup_candidate")),
                               "metadata": _fold_metadata((sid, fid), point_by_id, anchors_by_point)}
                    pinned = (incoming_edges, incoming, True)
                    save_progress()
                    # A competing run may have committed after discovery but
                    # before reservation, including on a previously fresh pair.
                    _recover_fold_stage(
                        sdk, sid, fid, reads, fold,
                        prior_review=(folded["reviewed"], folded["dedup_target_id"], folded["reviewed_flag"]),
                        survivor_review=(survivor["reviewed"], survivor["dedup_target_id"], survivor["reviewed_flag"]),
                        advisory_candidate=bool(folded.get("dedup_candidate")),
                    )
                    fold["sources_attached"] = _apply_reconciliation_fold(
                        sdk, survivor, folded, anchors_by_point, required, reads,
                        incoming_edges, incoming, recovered=bool(fold.get("recovered")),
                    )
                    # Persist verification-pending state on fold:<hash> before
                    # clearing reconciliation-pairs so an abrupt termination
                    # between checkpoint clear and verification still recovers.
                    pending_snapshot = pending
                    pin_res = _graph_query(
                        proj.g,
                        "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
                        "SET w.progressJson = $data RETURN w.id",
                        {**lease, "data": json.dumps(pending_snapshot, separators=(",", ":"))},
                    )
                    if not pin_res.result_set:
                        raise _FoldBoundaryError("fold verification lease lost")
                    pending = {}
                    _drop_preserved_pair(preserved_folds, sid, fid)
                    pending_carried.discard((ida, idb))
                    verifying = True
                    try:
                        save_progress(finish=position + 1 == len(confirmed_pairs)
                                      and not (truncated or retrieval.point_deferred or retrieval.failed_legs))
                        intact = (_fold_provenance(proj, sid) == (required, reads, True)
                                  and _fold_provenance(proj, fid) == pinned
                                  and _fold_endpoints_intact(proj, survivor, folded, anchors_by_point))
                    except Exception:
                        pending = pending_snapshot
                        raise
                    if not intact:
                        pending = {**pending_snapshot, "recheck": True}
                        save_progress()
                        reopened = _reopen_fold(
                            sdk, fid, sid, folded["reviewed"], folded["dedup_target_id"],
                            folded["reviewed_flag"],
                        )
                        pending = {}
                        if reopened:
                            retrieval.deferred.add((ida, idb))
                        retrieval.point_deferred.update((ida, idb))
                        assessment["action"] = "fold_failed"
                        fold["committed"] = bool(fold["sources_attached"] or not reopened)
                        fold["write_error"] = fold["source_fold_error"] = "RuntimeError"
                        receipts.append(fold)
                        save_progress()
                        fold_state[0] = True
                        continue
                    fold_state[0] = True
                except Exception as exc:
                    from .exceptions import WriteNotLandedError

                    if isinstance(exc, _ProgressConflictError):
                        progress_conflict = True
                        if not verifying and not existing_orphan:
                            fold_state[0] = True
                    elif isinstance(exc, _CompetingFoldDecisionError):
                        pending = {}
                        _drop_preserved_pair(preserved_folds, sid, fid)
                        fold_state[0] = True
                    elif not fold_claimed:
                        transfer_contended = True
                    durable_refused = isinstance(exc, WriteNotLandedError) or isinstance(
                        exc.__cause__, WriteNotLandedError
                    )
                    boundary_failed = verifying or isinstance(exc, _FoldBoundaryError) or durable_refused
                    record_configured = _has_durable_record(sdk)
                    record_readable = True
                    marker_present = False
                    if kept_edges:
                        # Both SDK writes commit to the record before projection.
                        # A lost response can leave the graph one step behind.
                        from .projection.entities import _point_source_refs
                        from .source_identity import resolve_source_key

                        if record_configured:
                            try:
                                record = _record_point_props(sdk, [sid, fid])
                            except Exception:
                                record = {}
                                record_readable = False
                        else:
                            record = {}
                        survivor_record = record.get(sid, {})
                        try:
                            current = set(_fold_provenance(proj, sid)[0].values())
                        except Exception:
                            current = set()
                        with suppress(Exception):
                            current.update(
                                resolve_source_key(proj.g, url)
                                for url in _point_source_refs(survivor_record.get("extractedFromAll"))
                            )
                        if current:
                            fold["sources_attached"] = sorted(
                                current.intersection(required.values()) - set(kept_edges.values())
                            )
                        if record_configured:
                            stored = record.get(fid, {}) if record_readable else {}
                        else:
                            try:
                                stored = sdk._get_point(fid) or {}
                            except Exception:
                                stored = {}
                        marker_present = (stored.get("dedup_reviewed") == "merge"
                                          and stored.get("dedup_target_id") == sid)
                        boundary_verified = False
                        if marker_present and not boundary_failed and pinned is not None:
                            try:
                                endpoints_ok = (
                                    _fold_endpoints_intact(proj, survivor, folded, anchors_by_point)
                                    or (record_configured and _pair_current(proj, survivor, folded, anchors_by_point))
                                )
                                boundary_verified = (
                                    _fold_provenance(proj, sid) == (required, reads, True)
                                    and _fold_provenance(proj, fid) == pinned
                                    and endpoints_ok
                                )
                            except Exception:
                                boundary_verified = False
                        fold["written"] = marker_present and not boundary_failed and boundary_verified
                        if fold.get("evidence_recovered") and not fold["written"]:
                            fold["recovered"] = True
                        stats["duplicates_folded"] += int(fold["written"] and not fold.get("recovered"))
                    fold["committed"] = bool(fold["sources_attached"] or marker_present)
                    if isinstance(exc, _FoldBoundaryError):
                        err_name = type(exc.__cause__).__name__ if exc.__cause__ is not None else "RuntimeError"
                    else:
                        err_name = type(exc).__name__
                    fold["write_error"] = fold["source_fold_error"] = err_name
                    receipts.append(fold)
                    assessment["action"] = "fold_failed"
                    if not isinstance(exc, (_CompetingFoldDecisionError, _ProgressConflictError)) and pinned is not None and not fold["written"]:
                        # Replan a changed transfer from live evidence. A transient
                        # failure (including a failed reread) needs the original journal.
                        try:
                            changed = (
                                not durable_refused
                                and record_readable
                                and not marker_present
                                and _fold_provenance(proj, fid) != pinned
                                and sdk._get_point(fid).get("dedup_reviewed") != "merge"
                            )
                        except Exception:
                            changed = False
                        if changed:
                            pending = {}
                            _drop_preserved_pair(preserved_folds, sid, fid)
                            fold_state[0] = True
                            retrieval.deferred.add((ida, idb))
                        elif pending and boundary_failed:
                            pending["recheck"] = True
                    # The fold journal holds a single transfer. Retry the
                    # untouched tail as well as the interrupted pair.
                    for unhandled in confirmed_pairs[position:]:
                        retrieval.point_deferred.update((unhandled["claim_a_id"], unhandled["claim_b_id"]))
                    break
                finally:
                    fold_locks.close()
                pending = {}
                fold["committed"] = fold["written"] = True
                receipts.append(fold)
                pending_carried.discard((ida, idb))
                stats["duplicates_folded"] += int(not fold.get("recovered"))
                continue

            if impact >= HIGH_IMPACT_NAND_THRESHOLD:
                if len(stats["clarify_items"]) >= min(cfg.max_clarify_items, HIGH_IMPACT_CLARIFY_CYCLE_CAP):
                    stats["budget_capped"] = True
                    retrieval.point_deferred.update((ida, idb))
                    assessment["action"] = "high_impact_clarify_capped"
                    continue
                source_ids = sorted(sources[ida] | sources[idb])
                item_id = _stable_clarify_id(RECONCILIATION_CLARIFY_KIND, f"{ida}|{idb}")
                fields: dict[str, Any] = {
                    "kind": RECONCILIATION_CLARIFY_KIND,
                    "summary": f"Cross-source contradiction: '{a['content'][:70]}' vs '{b['content'][:70]}'?",
                    "confidence": confidence, "impact": impact, "voi_score": assessment["voi_score"],
                    "entity_ids": [ida, idb], "source_ids": source_ids,
                    "payload": {
                        "claim_a_id": ida, "claim_b_id": idb, "relation": "NAND",
                        "verdict": kind, "band": band, "evidence": evidence, "source_ids": source_ids,
                    },
                }
                if dry_run:
                    item_dict, active = dict(fields, id=item_id, status="open"), True
                else:
                    item_dict, active = _upsert_clarify_item(
                        proj, item_id=item_id, **fields,
                        pattern_key=f"{RECONCILIATION_CLARIFY_KIND}:{band}", now_iso=now_iso,
                    )
                    pending_carried.discard((ida, idb))
                if active:
                    stats["clarify_items"].append(item_dict)
                    stats["nands_clarified"] += 1
                    assessment["action"] = "clarify_planned" if dry_run else "clarify"
                else:
                    assessment["action"] = "clarify_existing"
                continue

            writes += 1
            op_id = None
            assessment["action"] = "nand_written"
            if not dry_run:
                link_contended: list[bool] = []
                receipt = _write_link(
                    sdk, "refutes", ida, idb, "Point", agent_source_id,
                    contended_out=link_contended,
                )
                if link_contended:
                    transfer_contended = True
                    receipts.append(receipt)
                    agent_source_id = receipt["source_id"]
                    assessment["write_error"] = receipt.get("write_error")
                    assessment["action"] = "nand_write_failed"
                    retrieval.point_deferred.update((ida, idb))
                    break
                receipts.append(receipt)
                agent_source_id = receipt["source_id"]
                op_id = receipt.get("operator_id")
                if receipt.get("write_error"):
                    assessment["write_error"] = receipt["write_error"]
                    assessment["action"] = "nand_write_failed"
                    retrieval.point_deferred.update((ida, idb))
                if not receipt["committed"]:
                    continue
                pending_carried.discard((ida, idb))
            stats["nands_written"] += 1
            stats["proposals"].append({
                "kind": "cross_source_nand", "claim_a": ida, "claim_b": idb,
                "confidence": confidence, "band": band, "evidence": evidence,
                "source_id": agent_source_id, "provenance_edge": "references",
                "operator_id": op_id,
            })

        stats.update(_outcome(receipts, planned=writes if dry_run else 0))
        stats["proposal_attempts"] = writes
        stats["agent_source_id"] = agent_source_id
        if not dry_run:
            if progress_conflict or transfer_contended:
                stats["status"] = "incomplete"
                return stats
            if truncated or retrieval.point_deferred or retrieval.failed_legs or pending or preserved_folds:
                retrieval.advance_completed()
                try:
                    save_progress()
                except _ProgressConflictError:
                    stats["status"] = "incomplete"
                    return stats
            else:
                if not progress_cleared and (previous or stats["duplicates_folded"]):
                    try:
                        _save_pair_progress(proj, {})
                    except _ProgressConflictError:
                        stats["status"] = "incomplete"
                        return stats
                _, current_version = _read_pair_progress_versioned(proj)
                if current_version != cas_box[0]:
                    stats["status"] = "incomplete"
                    return stats
                if mode == "since":
                    return stats
                # A fold can retire a draft or a promoted peer outside the dirty page.
                folded_ids = {str(f["folded_id"]) for f in stats["folds"] if f.get("written")}
                remaining_drafts = (current_drafts | (promoted_ids - set(dirty_ids))) - folded_ids
                if dirty_ids or remaining_drafts != previous_drafts or mode == "full":
                    last_ts, last_id = changes[len(dirty_ids) - 1] if dirty_ids else ("", "")
                    # A full scan starts its own cursor, even if this page is empty.
                    if watermark is not None and mode == "incremental":
                        last_ts, last_id = max((last_ts, last_id), (watermark["updated_at"], watermark["last_id"]))
                    if not _write_reconciliation_watermark(
                        proj, updated_at=last_ts, last_id=last_id, last_run_at=now_iso,
                        draft_ids=list(remaining_drafts), expected_version=cas_box[0],
                    ):
                        stats["status"] = "incomplete"
                        return stats
        return stats
    finally:
        _PROGRESS_CAS_STATE.reset(cas_token)


# Aliased for callers that name the pass by its issue title.
run_reconciliation_pass = run_retrospective_reconciliation


def _pair_guard_blocked(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when a reviewer recorded ``a`` and ``b`` as NOT a merge pair (#17488).

    The never-merge guard (Keep Separate / Unmerge) and the older per-pair
    reject verdict both suppress the pair here — the Clarify producer must not
    re-offer a pair a human already answered.
    """

    def _ids(raw: object) -> set[str]:
        if raw is None:
            return set()
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return set()
            try:
                parsed = json.loads(text)
            except Exception:
                return {text}
            raw = parsed if isinstance(parsed, list) else [parsed]
        if isinstance(raw, (list, tuple, set)):
            return {str(x).strip() for x in raw
                    if x is not None and str(x).strip()}
        return {str(raw).strip()}

    for side, other in ((a, b), (b, a)):
        props = side.get("props") if isinstance(side.get("props"), Mapping) else {}
        other_id = str(other.get("id") or "")
        if other_id and (
                other_id in _ids(props.get("never_merge_with"))
                or other_id in _ids(props.get("dedup_rejected_targets"))):
            return True
        if (other_id
                and str(props.get("dedup_reviewed") or "") == "reject"
                and str(props.get("dedup_target_id") or "") == other_id):
            return True
    return False


def run_consolidation_cycle(
    sdk: Any,
    *,
    budget: ConsolidationBudget | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one decoupled memory consolidation cycle outside ``dream.py``'s EP loop.

    Deterministic detectors run first at 0 LLM tokens:
      1. Near-duplicate entity detector -> VOI-ranked ``Clarify`` queue.
      2. Orphan Spine bridge detector -> autonomous agent-cited bridge write (or
         ``Clarify`` when high-value & uncertain).
      3. Unlinked high-signal claim promoter -> autonomous agent-cited
         ``:aboutObject`` link (or ``Clarify`` when ambiguous).
    """
    ref_now = _now_utc(now)
    now_iso = ref_now.isoformat()
    proj = sdk._get_proj()
    cfg = budget if budget is not None else ConsolidationBudget()
    persisted_spend = _read_monthly_spend_usd(proj, ref_now)
    effective_spend = max(persisted_spend, cfg.monthly_spend_usd)

    connectedness_before = measure_spine_connectedness(sdk)

    tokens_used = 0
    budget_capped = False
    written_proposals: list[dict[str, Any]] = []
    queued_clarify: list[dict[str, Any]] = []

    if cfg.max_nodes == 0 or effective_spend >= cfg.monthly_cost_cap_usd:
        monthly_spend_at_cap = (
            effective_spend
            if dry_run
            else _record_monthly_spend_usd(
                proj, 0.0, ref_now, prior_override=effective_spend
            )
        )
        return {
            "dry_run": dry_run,
            "agent_source_id": None,
            **_outcome([]),
            "proposals": [],
            "clarify_queued": 0,
            "clarify_items": [],
            "connectedness_before": connectedness_before,
            "connectedness_after": connectedness_before,
            "tokens_used": 0,
            "estimated_cost_usd": 0.0,
            "monthly_spend_usd": monthly_spend_at_cap,
            "monthly_cost_cap_usd": cfg.monthly_cost_cap_usd,
            "budget_capped": True,
            "reconciliation": {
                **_outcome([]),
                "mode": "skipped",
                "backend": "embedded_blocking",
                "scanned_points": 0,
                "dirty_points": 0,
                "candidate_pairs": 0,
                "contradictions_found": 0,
                "nands_written": 0,
                "nands_clarified": 0,
                "duplicates_found": 0,
                "duplicates_folded": 0,
                "assessments": [],
                "folds": [],
                "proposals": [],
                "clarify_items": [],
            },
            "contradictions_found": 0,
            "nands_written": 0,
            "nands_clarified": 0,
            "duplicates_found": 0,
            "duplicates_folded": 0,
        }

    agent_source_id: str | None = None

    def write_link(relation: str, src: str, dst: str, label: str) -> bool:
        nonlocal agent_source_id, attempts
        attempts += 1
        if dry_run:
            return True
        receipt = _write_link(sdk, relation, src, dst, label, agent_source_id)
        receipts.append(receipt)
        agent_source_id = receipt["source_id"]
        return bool(receipt["committed"])

    def _can_queue_clarify() -> bool:
        # max_proposals=0 disables Clarify writes too; max_clarify_items bounds
        # the per-cycle Clarify queue writes.
        if cfg.max_proposals <= 0:
            return False
        return len(queued_clarify) < cfg.max_clarify_items

    # ── Detector 0 (#17490): Incremental Retrospective Cross-Source Pass ───
    reconciliation = run_retrospective_reconciliation(
        sdk, budget=cfg, dry_run=dry_run, now=ref_now
    )
    receipts = list(reconciliation["receipts"])
    attempts = reconciliation["proposal_attempts"]
    if reconciliation.get("agent_source_id"):
        agent_source_id = reconciliation["agent_source_id"]
    written_proposals.extend(reconciliation.get("proposals") or [])
    queued_clarify.extend(reconciliation.get("clarify_items") or [])
    if reconciliation.get("budget_capped"):
        budget_capped = True

    # Recovery can finish a bridge. Detect orphans against the repaired graph.
    objects, unlinked_claims, existing_pairs, neighbors = _load_graph_snapshot(
        sdk, max_nodes=cfg.max_nodes
    )

    # Precompute structural grounding per object (reusing Wave 2B.1)
    grounding_by_id: dict[str, dict[str, Any]] = {}
    locked_by_id: dict[str, bool] = {}
    for obj in objects:
        g_info, locked = fetch_node_grounding(proj, obj["id"])
        grounding_by_id[obj["id"]] = g_info
        locked_by_id[obj["id"]] = locked

    # ── Detector 1: Near-Duplicate Entity Detector -> Clarify (reversible merge) ─
    duplicate_pairs: set[tuple[str, str]] = set()
    for idx, a in enumerate(objects):
        for b in objects[idx + 1:]:
            if a["short_kind"] != b["short_kind"]:
                continue
            name_a = a["name"].strip().lower()
            name_b = b["name"].strip().lower()
            tok_sim = _jaccard(a["name_tokens"], b["name_tokens"])
            prefix_match = (
                len(name_a) >= 4
                and len(name_b) >= 4
                and (name_a in name_b or name_b in name_a)
            )
            shared_nbrs = len(neighbors.get(a["id"], set()) & neighbors.get(b["id"], set()))
            nbr_bonus = min(0.20, 0.10 * shared_nbrs)
            sim = min(1.0, max(tok_sim, 0.72 if prefix_match else 0.0) + nbr_bonus)
            if sim < 0.55:
                continue
            if _pair_guard_blocked(a, b):
                continue

            pair_key = tuple(sorted((a["id"], b["id"])))
            duplicate_pairs.add(pair_key)

            ga = grounding_by_id[a["id"]]
            gb = grounding_by_id[b["id"]]
            if (float(ga["score"]), a["id"]) >= (float(gb["score"]), b["id"]):
                survivor, candidate = a, b
                surv_g, cand_g = ga, gb
            else:
                survivor, candidate = b, a
                surv_g, cand_g = gb, ga

            both_spine = a["altitude"] == "spine" and b["altitude"] == "spine"
            either_established = (
                surv_g["stage"] == GROUNDING_STAGE_ESTABLISHED
                or cand_g["stage"] == GROUNDING_STAGE_ESTABLISHED
                or locked_by_id[survivor["id"]]
                or locked_by_id[candidate["id"]]
            )
            # Owner ruling: route to Clarify only when uncertain AND high-value
            # (established/confirmed or Spine-to-Spine). Low-value duplicate
            # pairs are not queued for human review.
            if not (either_established or both_spine):
                continue
            confidence = round(sim, 4)
            if confidence >= CERTAIN_DUPLICATE_CONFIDENCE:
                continue
            if not _can_queue_clarify():
                budget_capped = True
                continue
            impact = 0.90 if either_established else 0.75
            voi = compute_voi(impact, confidence)

            item_id = _stable_clarify_id("merge_entities", f"{pair_key[0]}|{pair_key[1]}")
            summary = f"Merge duplicate '{candidate['name']}' into '{survivor['name']}'?"
            payload = {
                "candidate_id": candidate["id"],
                "survivor_id": survivor["id"],
                "similarity": confidence,
            }
            if dry_run:
                queued_clarify.append({
                    "id": item_id,
                    "kind": "merge_entities",
                    "summary": summary,
                    "confidence": confidence,
                    "impact": impact,
                    "voi_score": voi,
                    "entity_ids": [survivor["id"], candidate["id"]],
                    "source_ids": [],
                    "payload": payload,
                    "status": "open",
                })
            elif len(queued_clarify) >= cfg.max_clarify_items:
                budget_capped = True
            else:
                item_dict, active = _upsert_clarify_item(
                    proj,
                    item_id=item_id,
                    kind="merge_entities",
                    summary=summary,
                    confidence=confidence,
                    impact=impact,
                    voi_score=voi,
                    entity_ids=[survivor["id"], candidate["id"]],
                    source_ids=[],
                    payload=payload,
                    pattern_key=f"merge_entities:{a['short_kind']}",
                    now_iso=now_iso,
                )
                if active:
                    queued_clarify.append(item_dict)

    # ── Detector 2: Orphan Spine Bridge Detector ─────────────────────────────
    spine_objects = [o for o in objects if o["altitude"] == "spine"]
    spine_id_set = {o["id"] for o in spine_objects}

    for src in spine_objects:
        if attempts >= cfg.max_proposals:
            budget_capped = True
            break
        # Check if disconnected from other Spine nodes
        spine_nbrs = neighbors.get(src["id"], set()) & spine_id_set
        if spine_nbrs:
            continue

        # Score candidate Spine targets by text/claim token overlap
        scored: list[tuple[float, dict[str, Any], str, bool]] = []
        for dst in spine_objects:
            if dst["id"] == src["id"]:
                continue
            if (src["id"], dst["id"]) in existing_pairs:
                continue
            if tuple(sorted((src["id"], dst["id"]))) in duplicate_pairs:
                continue
            overlap = _jaccard(src["tokens"], dst["tokens"])
            shared_toks = len(src["tokens"] & dst["tokens"])
            if shared_toks == 0:
                continue
            pred, forward = _select_spine_bridge_predicate(src["kind"], dst["kind"])
            kind_bonus = 0.25 if src["short_kind"] != dst["short_kind"] else 0.05
            conf = min(0.92, round(0.40 + 0.45 * overlap + kind_bonus, 4))
            scored.append((conf, dst, pred, forward))

        if not scored:
            continue
        scored.sort(key=lambda x: (-x[0], x[1]["id"]))
        best_conf, best_dst, best_pred, forward = scored[0]
        second_conf = scored[1][0] if len(scored) > 1 else 0.0

        from_node, to_node = (src, best_dst) if forward else (best_dst, src)
        src_g = grounding_by_id[src["id"]]
        dst_g = grounding_by_id[best_dst["id"]]
        is_goal_bridge = (
            src["short_kind"] == "goal" or best_dst["short_kind"] == "goal"
        )
        ambiguous = len(scored) > 1 and (best_conf - second_conf) < 0.08
        either_established = (
            src_g["stage"] == GROUNDING_STAGE_ESTABLISHED
            or dst_g["stage"] == GROUNDING_STAGE_ESTABLISHED
            or locked_by_id[src["id"]]
            or locked_by_id[best_dst["id"]]
        )
        is_high_value_uncertain = (ambiguous and (is_goal_bridge or either_established)) or (
            either_established and best_conf < 0.65
        )

        if is_high_value_uncertain:
            if not _can_queue_clarify():
                budget_capped = True
                continue
            impact = 0.85 if (is_goal_bridge or either_established) else 0.65
            voi = compute_voi(impact, best_conf)
            item_id = _stable_clarify_id(
                "spine_bridge", f"{from_node['id']}|{best_pred}|{to_node['id']}"
            )
            summary = f"Connect '{from_node['name']}' to '{to_node['name']}' ({best_pred})?"
            payload = {
                "from_id": from_node["id"],
                "to_id": to_node["id"],
                "predicate": best_pred,
            }
            if dry_run:
                queued_clarify.append({
                    "id": item_id,
                    "kind": "spine_bridge",
                    "summary": summary,
                    "confidence": best_conf,
                    "impact": impact,
                    "voi_score": voi,
                    "entity_ids": [from_node["id"], to_node["id"]],
                    "source_ids": [],
                    "payload": payload,
                    "status": "open",
                })
            elif len(queued_clarify) >= cfg.max_clarify_items:
                budget_capped = True
            else:
                item_dict, active = _upsert_clarify_item(
                    proj,
                    item_id=item_id,
                    kind="spine_bridge",
                    summary=summary,
                    confidence=best_conf,
                    impact=impact,
                    voi_score=voi,
                    entity_ids=[from_node["id"], to_node["id"]],
                    source_ids=[],
                    payload=payload,
                    pattern_key=f"spine_bridge:{best_pred}",
                    now_iso=now_iso,
                )
                if active:
                    queued_clarify.append(item_dict)
        else:
            if not write_link(best_pred, from_node["id"], to_node["id"], "Object"):
                continue
            if not dry_run:
                existing_pairs.add((from_node["id"], to_node["id"]))
                existing_pairs.add((to_node["id"], from_node["id"]))
                neighbors.setdefault(from_node["id"], set()).add(to_node["id"])
                neighbors.setdefault(to_node["id"], set()).add(from_node["id"])
            written_proposals.append({
                "kind": "spine_bridge",
                "predicate": best_pred,
                "from_id": from_node["id"],
                "to_id": to_node["id"],
                "confidence": best_conf,
                "source_id": agent_source_id,
                "provenance_edge": "references",
            })

    # ── Detector 3: Unlinked High-Signal Claim Promoter ──────────────────────
    for claim in unlinked_claims:
        if attempts >= cfg.max_proposals:
            budget_capped = True
            break
        # Require corroboration: either >= 1 source or confidence >= 0.60
        if not claim["source_ids"] and claim["confidence"] < 0.60:
            continue

        claim_lower = claim["text"].lower()
        matches: list[tuple[float, dict[str, Any]]] = []
        for ent in spine_objects:
            ent_name_l = ent["name"].strip().lower()
            exact_hit = len(ent_name_l) >= 3 and ent_name_l in claim_lower
            alias_hit = any(
                len(al.strip()) >= 3 and al.strip().lower() in claim_lower
                for al in ent["aliases"]
            )
            tok_overlap = _jaccard(claim["tokens"], ent["name_tokens"])
            if exact_hit or alias_hit:
                score = 0.90
            elif tok_overlap >= 0.40:
                score = round(0.55 + 0.35 * tok_overlap, 4)
            else:
                continue
            matches.append((score, ent))

        if not matches:
            continue
        matches.sort(key=lambda x: (-x[0], x[1]["id"]))
        best_score, best_ent = matches[0]
        ambiguous = len(matches) > 1 and (best_score - matches[1][0]) < 0.10

        if ambiguous:
            best_g = grounding_by_id.get(best_ent["id"], {})
            high_value_claim_link = (
                best_g.get("stage") == GROUNDING_STAGE_ESTABLISHED
                or best_ent["short_kind"] == "goal"
                or len(claim["source_ids"]) >= 2
            )
            if not high_value_claim_link:
                continue
            if not _can_queue_clarify():
                budget_capped = True
                continue
            impact = 0.70
            voi = compute_voi(impact, best_score)
            item_id = _stable_clarify_id("link_claim", f"{claim['id']}|{best_ent['id']}")
            summary = f"Link finding about '{best_ent['name']}' to the right topic?"
            payload = {
                "claim_id": claim["id"],
                "target_id": best_ent["id"],
                "relation": "aboutObject",
            }
            if dry_run:
                queued_clarify.append({
                    "id": item_id,
                    "kind": "link_claim",
                    "summary": summary,
                    "confidence": best_score,
                    "impact": impact,
                    "voi_score": voi,
                    "entity_ids": [claim["id"], best_ent["id"]],
                    "source_ids": list(claim["source_ids"]),
                    "payload": payload,
                    "status": "open",
                })
            elif len(queued_clarify) >= cfg.max_clarify_items:
                budget_capped = True
            else:
                item_dict, active = _upsert_clarify_item(
                    proj,
                    item_id=item_id,
                    kind="link_claim",
                    summary=summary,
                    confidence=best_score,
                    impact=impact,
                    voi_score=voi,
                    entity_ids=[claim["id"], best_ent["id"]],
                    source_ids=list(claim["source_ids"]),
                    payload=payload,
                    pattern_key="link_claim:aboutObject",
                    now_iso=now_iso,
                )
                if active:
                    queued_clarify.append(item_dict)
        else:
            if not write_link("aboutObject", claim["id"], best_ent["id"], "Point"):
                continue
            written_proposals.append({
                "kind": "link_claim",
                "relation": "aboutObject",
                "claim_id": claim["id"],
                "target_id": best_ent["id"],
                "confidence": best_score,
                "source_id": agent_source_id,
                "provenance_edge": "references",
            })

    connectedness_after = (
        connectedness_before if dry_run else measure_spine_connectedness(sdk)
    )
    estimated_cost = cfg.estimate_cost_usd(tokens_used)
    if dry_run:
        monthly_spend_after = round(effective_spend + estimated_cost, 6)
    else:
        monthly_spend_after = _record_monthly_spend_usd(
            proj, estimated_cost, ref_now, prior_override=effective_spend
        )
    if monthly_spend_after > cfg.monthly_cost_cap_usd:
        budget_capped = True

    return {
        "dry_run": dry_run,
        "agent_source_id": agent_source_id,
        **_outcome(receipts, planned=attempts if dry_run else 0),
        "proposals": written_proposals,
        "clarify_queued": len(queued_clarify),
        "clarify_items": queued_clarify,
        "connectedness_before": connectedness_before,
        "connectedness_after": connectedness_after,
        "tokens_used": tokens_used,
        "estimated_cost_usd": estimated_cost,
        "monthly_spend_usd": monthly_spend_after,
        "monthly_cost_cap_usd": cfg.monthly_cost_cap_usd,
        "budget_capped": budget_capped,
        "reconciliation": reconciliation,
        "contradictions_found": reconciliation.get("contradictions_found", 0),
        "nands_written": reconciliation.get("nands_written", 0),
        "nands_clarified": reconciliation.get("nands_clarified", 0),
        "duplicates_found": reconciliation.get("duplicates_found", 0),
        "duplicates_folded": reconciliation.get("duplicates_folded", 0),
    }


__all__ = [
    "BATCH_ACCEPT_CONFIDENCE_FLOOR",
    "CERTAIN_DUPLICATE_CONFIDENCE",
    "CONSOLIDATION_AGENT_SOURCE_KIND",
    "CONSOLIDATION_AGENT_SOURCE_NAME",
    "CONSOLIDATION_AGENT_SOURCE_TIER",
    "CONSOLIDATION_AGENT_SOURCE_URL",
    "DEFAULT_FATIGUE_CAP",
    "DEFAULT_MAX_NODES",
    "DEFAULT_MAX_RECONCILIATION_PAIRS",
    "DEFAULT_MONTHLY_COST_CAP_USD",
    "DEFAULT_SNOOZE_DAYS",
    "HIGH_IMPACT_NAND_THRESHOLD",
    "RECONCILIATION_CLARIFY_KIND",
    "SPINE_BRIDGE_PREDICATES",
    "ConsolidationBudget",
    "batch_accept_clarify_items",
    "compute_voi",
    "dismiss_clarify_item",
    "ensure_consolidation_source",
    "list_clarify_queue",
    "measure_spine_connectedness",
    "run_consolidation_cycle",
    "run_reconciliation_pass",
    "run_retrospective_reconciliation",
    "snooze_clarify_item",
    "sweep_interval_s",
    "top_clarify_nudge_for_entity",
]
