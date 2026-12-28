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
       semantics (``sdk.approve_merge``) — never silently hard-deleting nodes.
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

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .ep_visibility import current_ep_visibility_scope, is_id_visible
from .probabilistic_supersession import fetch_node_grounding
from .projection_eviction import _graph_query
from .ranking import GROUNDING_STAGE_ESTABLISHED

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

_TERMINAL_POINT_STATUSES: frozenset[str] = frozenset({
    "deprecated",
    "retracted",
    "superseded",
    "archived",
    "deleted",
})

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


def _resolve_altitude(
    props: Mapping[str, Any], *, reg: Any = None, proj: Any = None
) -> str | None:
    preset = props.get("altitude")
    if isinstance(preset, str) and preset.strip().lower() in ("spine", "execution", "ops"):
        return preset.strip().lower()
    raw_kind = props.get("objectKind") or props.get("subjectKind") or props.get("pointKind") or ""
    if raw_kind:
        from .sense_making import resolve_kind_altitude

        resolved = resolve_kind_altitude(str(raw_kind), registry=reg, proj=proj)
        if resolved:
            return resolved
        sk = _short_kind(str(raw_kind))
        if str(raw_kind).strip().lower() in _FALLBACK_SPINE_KINDS or sk in _FALLBACK_SPINE_KINDS:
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

def ensure_consolidation_source(sdk: Any) -> str:
    """Register or retrieve the consolidation worker's agent ``:Source`` (T4 / agentSession)."""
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


def _link_committed(receipt: Any) -> bool:
    """Structural edges return a creation flag, operators return their ID."""
    if not isinstance(receipt, Mapping):
        return False
    if "created" in receipt:
        return receipt["created"] is True
    return bool(receipt.get("id"))


def _cite_agent_source(
    sdk: Any,
    node_id: str,
    agent_source_id: str,
    *,
    edge_type: str = "references",
    node_label: str = "Object",
) -> None:
    """Ensure a provenance edge ``(node)-[:references|extractedFrom]->(agent_source)`` exists."""
    proj = sdk._get_proj()
    rel = "extractedFrom" if edge_type == "extractedFrom" else "references"
    label = node_label if node_label in _ALLOWED_CITE_LABELS else "Object"
    _graph_query(
        proj.g,
        f"MATCH (n:{label}), (s:Source) "
        f"WHERE n.id = $nid AND s.id = $sid "
        f"MERGE (n)-[r:{rel}]->(s) "
        f"SET r.consolidatedBy = 'memory_consolidation'",
        {"nid": node_id, "sid": agent_source_id},
    )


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
    from .live import _terminal_excluded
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
    from .sense_making import _safe_registry

    proj = sdk._get_proj()
    reg = _safe_registry()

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
        alt = _resolve_altitude(props or {}, reg=reg, proj=proj)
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
    agent_source_id: str,
) -> dict[str, Any]:
    """Execute the graph mutation for an accepted Clarify item."""
    kind = str(item.get("kind") or "")
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}

    if kind == "merge_entities":
        cand_id = str(payload.get("candidate_id") or "")
        surv_id = str(payload.get("survivor_id") or "")
        if not cand_id or not surv_id:
            raise ValueError("merge_entities payload missing candidate_id or survivor_id")
        res = sdk.approve_merge(cand_id, action="merge", target_id=surv_id)
        return {"action": "merge_entities", "candidate_id": cand_id, "survivor_id": surv_id, "result": res}

    if kind == "spine_bridge":
        from_id = str(payload.get("from_id") or "")
        to_id = str(payload.get("to_id") or "")
        predicate = str(payload.get("predicate") or "addresses")
        if not from_id or not to_id:
            raise ValueError("spine_bridge payload missing from_id or to_id")
        sdk.link_entities(predicate, from_id, to_id)
        _cite_agent_source(sdk, from_id, agent_source_id, edge_type="references", node_label="Object")
        return {"action": "spine_bridge", "from_id": from_id, "to_id": to_id, "predicate": predicate}

    if kind == "link_claim":
        claim_id = str(payload.get("claim_id") or "")
        target_id = str(payload.get("target_id") or "")
        relation = str(payload.get("relation") or "aboutObject")
        if not claim_id or not target_id:
            raise ValueError("link_claim payload missing claim_id or target_id")
        sdk.link_entities(relation, claim_id, target_id)
        _cite_agent_source(sdk, claim_id, agent_source_id, edge_type="references", node_label="Point")
        return {"action": "link_claim", "claim_id": claim_id, "target_id": target_id, "relation": relation}

    if kind == RECONCILIATION_CLARIFY_KIND:
        claim_a = str(payload.get("claim_a_id") or "")
        claim_b = str(payload.get("claim_b_id") or "")
        if not claim_a or not claim_b:
            raise ValueError(
                "cross_source_conflict payload missing claim_a_id or claim_b_id"
            )
        res = sdk.link_entities("refutes", claim_a, claim_b)
        _cite_agent_source(sdk, claim_a, agent_source_id, edge_type="references", node_label="Point")
        _cite_agent_source(sdk, claim_b, agent_source_id, edge_type="references", node_label="Point")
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

    agent_source_id = ensure_consolidation_source(sdk) if candidates else None
    for item in candidates:
        try:
            action_res = _apply_clarify_action(
                sdk, item, agent_source_id=agent_source_id or ""
            )
            _graph_query(
                proj.g,
                "MATCH (c:ConsolidationClarify {id: $cid}) "
                "SET c.status = 'accepted', c.updatedAt = $now_iso, c.acceptedBy = $actor",
                {"cid": item["id"], "now_iso": now_iso, "actor": actor_id or ""},
            )
            accepted_ids.append(item["id"])
            results.append({"id": item["id"], **action_res})
        except Exception as exc:
            skipped_ids.append(item["id"])
            results.append({"id": item["id"], "error": str(exc)})

    return {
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
    from .sense_making import _safe_registry

    proj = sdk._get_proj()
    reg = _safe_registry()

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
        altitude = _resolve_altitude(p, reg=reg, proj=proj)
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


def _read_reconciliation_watermark(proj: Any) -> dict[str, str] | None:
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark {id: $id}) "
        "RETURN coalesce(w.updatedAt, ''), coalesce(w.lastId, ''), "
        "coalesce(w.lastRunAt, '') LIMIT 1",
        params={"id": RECONCILIATION_WATERMARK_ID},
    ).result_set
    if not rows:
        return None
    return {
        "updated_at": str(rows[0][0] or ""),
        "last_id": str(rows[0][1] or ""),
        "last_run_at": str(rows[0][2] or ""),
    }


def _write_reconciliation_watermark(
    proj: Any, *, updated_at: str, last_id: str, last_run_at: str
) -> None:
    _graph_query(
        proj.g,
        "MERGE (w:ConsolidationWatermark {id: $id}) "
        "SET w.updatedAt = $updated_at, w.lastId = $last_id, "
        "w.lastRunAt = $last_run_at",
        {
            "id": RECONCILIATION_WATERMARK_ID,
            "updated_at": updated_at,
            "last_id": last_id,
            "last_run_at": last_run_at,
        },
    )


def _load_reconciliation_points(
    proj: Any, *, limit: int | None = None
) -> tuple[list[dict[str, Any]], bool]:
    base = (
        "MATCH (p:Point) "
        "WHERE NOT (coalesce(p.status, 'live') IN "
        "['deprecated','retracted','superseded','archived','deleted']) "
        "AND coalesce(p.pointKind, '') <> 'operator' "
        "AND (p.is_operator IS NULL OR p.is_operator = false) "
        "AND p.op_type IS NULL "
        "AND p.content IS NOT NULL "
        "AND coalesce(p.dedup_reviewed, '') <> 'merge' "
        "RETURN p.id, p.content, coalesce(p.content_hash, ''), "
        "coalesce(p.confidence, 0.5), coalesce(p.updatedAt, p.createdAt, ''), "
        "coalesce(p.pointKind, 'statement'), p.extractedFrom, p.source, "
        "p.source_id, p.sourceId "
        "ORDER BY coalesce(p.updatedAt, p.createdAt, '') ASC, p.id ASC "
    )
    truncated = False
    if limit is None:
        rows = proj.g.ro_query(base).result_set
    else:
        probe_limit = max(1, int(limit)) + 1
        rows = proj.g.ro_query(
            base + "LIMIT $lim", params={"lim": probe_limit}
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
            try:
                rows = proj.g.ro_query(cypher, params={"ids": point_ids}).result_set
            except Exception:  # noqa: BLE001, RUF100 — provenance read is best-effort
                rows = []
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
            "coalesce(e.objectKind, e.subjectKind, '') LIMIT $lim",
            params={"ids": point_ids, "lim": max(1, len(point_ids) * 32)},
        ).result_set
        from .sense_making import _safe_registry

        try:
            reg = _safe_registry()
        except Exception:  # noqa: BLE001, RUF100
            reg = None
        for pid, eid, name, kind in rows or ():
            if not pid or not eid:
                continue
            aid = str(eid)
            anchors_by_point.setdefault(str(pid), set()).add(aid)
            if aid not in anchor_meta:
                kind_s = str(kind or "")
                alt = None
                try:
                    alt = _resolve_altitude(
                        {"objectKind": kind_s}, reg=reg, proj=proj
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
    return {tok for tok in _tokenize(text) if tok.isalpha()}


def _normalize_reconciliation_text(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


def _option_marked(text: str) -> bool:
    # Do not use _tokenize here: it strips stopwords, and "could"/"may" are
    # both stopwords and option markers. Option-phrased pairs are alternatives,
    # never contradictions (#14924).
    return bool(_name_tokens(text) & _OPTION_MARKERS)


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
) -> dict[str, Any] | None:
    """AD-2 Stage 1 — the cheap deterministic classifier (0 model calls).

    Uses the repo's shipped deterministic deciders (``#14924`` localised
    refutation, ``constraint_incompatibility.check_pair``, and O4's
    ``hard_never_across_difference`` guard) plus an attribute-anchored value
    check so different attributes on the same entity are NOT mistaken for a
    contradiction.
    """
    ca = str(a.get("content") or "").strip()
    cb = str(b.get("content") or "").strip()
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
            constraints=_declared_reconciliation_constraints(),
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
                "constraint": {"constraint": cid, "expression": expr},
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


def _confirm_reconciliation_verdict(
    verdict: Mapping[str, Any] | None,
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    *,
    shared_anchor_names: set[str],
) -> dict[str, Any] | None:
    """AD-2 Stage 2 — confirm ONLY a proposed write before it lands.

    Deterministic and fail-closed: the Stage-1 proposal is re-derived from the
    primary guards, so a proposal from a weaker Stage-1 signal never writes
    unconfirmed. A model-backed confirmation can be supplied by the caller, but
    the default path costs 0 tokens (deterministic-only consolidation).
    """
    if not verdict:
        return None
    ca = str(a.get("content") or "").strip()
    cb = str(b.get("content") or "").strip()
    if not ca or not cb:
        return None
    if _option_marked(ca) and _option_marked(cb):
        return None
    try:
        from .extractor_v2 import hard_never_across_difference

        differing = hard_never_across_difference(ca, cb)
    except Exception:  # noqa: BLE001, RUF100
        differing = "unreadable"
    kind = str(verdict.get("verdict") or "")
    band = str(verdict.get("band") or "")
    if kind == "duplicate":
        if differing is not None:
            return None
        if band == "identity" or _normalize_reconciliation_text(ca) == _normalize_reconciliation_text(cb):
            return dict(verdict) | {"confirmed": True}
        try:
            from .dedup_service import canonical_fold

            may_fold, _basis, _ov = canonical_fold(ca, cb)
        except Exception:  # noqa: BLE001, RUF100
            may_fold = False
        if may_fold:
            return dict(verdict) | {"confirmed": True}
        attr_a = _blocking_tokens(ca) - set(shared_anchor_names)
        attr_b = _blocking_tokens(cb) - set(shared_anchor_names)
        same_attr, _shared, _ratio = _same_attribute(attr_a, attr_b)
        try:
            from .extractor_v2 import _token_overlap

            overlap = float(_token_overlap(ca, cb))
        except Exception:  # noqa: BLE001, RUF100
            overlap = 0.0
        if same_attr and overlap >= 0.80:
            return dict(verdict) | {"confirmed": True}
        return None
    if kind == "contradiction":
        if band == "stated_opposition":
            try:
                from .connection_dispatch import stated_opposition

                fired, _cues = stated_opposition(ca, cb)
            except Exception:  # noqa: BLE001, RUF100
                fired = False
            return dict(verdict) | {"confirmed": True} if fired else None
        if band == "constraint":
            constraint = verdict.get("constraint") or {}
            expected_cid = (
                str(constraint.get("constraint")) if isinstance(constraint, Mapping) else ""
            )
            if not expected_cid:
                return None
            try:
                from .constraint_incompatibility import check_pair

                cv = check_pair(
                    ca,
                    cb,
                    constraints=_declared_reconciliation_constraints(),
                    subjects=shared_anchor_names or (),
                )
            except Exception:  # noqa: BLE001, RUF100
                cv = None
            got_cid = str(getattr(cv, "constraint_id", "") or "") if cv is not None else ""
            return dict(verdict) | {"confirmed": True} if got_cid == expected_cid else None
        if band in ("attribute_conflict", "lexical_opposition"):
            if differing not in _ATTRIBUTE_CONTRADICTION_DIMENSIONS and band == "attribute_conflict":
                return None
            attr_a = _blocking_tokens(ca) - set(shared_anchor_names)
            attr_b = _blocking_tokens(cb) - set(shared_anchor_names)
            same_attr, _shared, _ratio = _same_attribute(attr_a, attr_b)
            if not same_attr:
                return None
            if band == "lexical_opposition":
                if _antonym_pair(attr_a, attr_b) is None:
                    return None
            elif differing not in _ATTRIBUTE_CONTRADICTION_DIMENSIONS:
                return None
            return dict(verdict) | {"confirmed": True}
    return None


def _point_source_identity_set(
    point: Mapping[str, Any],
    links: Mapping[str, Sequence[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> set[str]:
    pid = str(point.get("id") or "")
    out: set[str] = set()
    for sid in links.get(pid, ()) or ():
        meta = source_meta.get(str(sid)) or {}
        url = str(meta.get("url") or "")
        if url == CONSOLIDATION_AGENT_SOURCE_URL:
            continue
        out.add(str(sid))
    for ref in point.get("prop_source_refs") or ():
        out.add(f"ref:{ref}")
    return out


def _sources_independent(sa: set[str], sb: set[str]) -> bool:
    return bool(sa) and bool(sb) and bool(sa - sb) and bool(sb - sa)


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


def _select_dirty_point_ids(
    points: Sequence[Mapping[str, Any]],
    links: Mapping[str, Sequence[str]],
    source_meta: Mapping[str, Mapping[str, Any]],
    watermark: Mapping[str, str] | None,
    *,
    force_full: bool,
    since: datetime | str | None,
) -> tuple[list[str], str]:
    since_iso: str | None = None
    if since is not None:
        dt = _parse_iso(since) if isinstance(since, str) else _now_utc(since)
        since_iso = dt.isoformat() if dt is not None else None
    if force_full:
        return [str(p["id"]) for p in points], "full"
    def _source_changed_since(pid: str, threshold: str, *, inclusive: bool = False) -> bool:
        for sid in links.get(pid, ()) or ():
            meta = source_meta.get(str(sid)) or {}
            if meta.get("url") == CONSOLIDATION_AGENT_SOURCE_URL:
                continue
            updated = str(meta.get("updated_at") or "")
            if (updated >= threshold) if inclusive else (updated > threshold):
                return True
        return False

    if since_iso is not None:
        return (
            [
                str(p["id"]) for p in points
                if str(p.get("updated_at") or "") >= since_iso
                or _source_changed_since(str(p["id"]), since_iso, inclusive=True)
            ],
            "since",
        )
    if watermark is None:
        return [str(p["id"]) for p in points], "full"
    cursor_ts = str(watermark.get("updated_at") or "")
    cursor_id = str(watermark.get("last_id") or "")
    last_run = str(watermark.get("last_run_at") or "")
    dirty: list[str] = []
    for p in points:
        pid = str(p["id"])
        ts = str(p.get("updated_at") or "")
        if ts > cursor_ts or (ts == cursor_ts and pid > cursor_id):
            dirty.append(pid)
            continue
        if last_run and _source_changed_since(pid, last_run):
            dirty.append(pid)
    return dirty, "incremental"


def _generate_reconciliation_pairs(
    sdk: Any,
    points: Sequence[Mapping[str, Any]],
    dirty_ids: Sequence[str],
    anchors_by_point: Mapping[str, Sequence[str]],
    *,
    max_pairs: int,
    exclude_pairs: set[tuple[str, str]] | None = None,
) -> tuple[list[tuple[str, str]], bool, bool]:
    """Blocking-based candidate generation: shared entity anchors + rare
    tokens + record FTS/pgvector seeds (when armed). Never an O(N²) scan."""
    from collections import defaultdict

    point_by_id = {str(p["id"]): p for p in points}
    if not dirty_ids or not point_by_id or max_pairs <= 0:
        return [], False, False
    anchor_buckets: dict[str, list[str]] = defaultdict(list)
    token_buckets: dict[str, list[str]] = defaultdict(list)
    for p in points:
        pid = str(p["id"])
        for aid in anchors_by_point.get(pid, ()) or ():
            anchor_buckets[str(aid)].append(pid)
        for tok in _blocking_tokens(str(p.get("content") or "")):
            token_buckets[tok].append(pid)

    anchor_bucket_cap = RECONCILIATION_ANCHOR_BUCKET_CAP
    token_bucket_cap = RECONCILIATION_TOKEN_BUCKET_CAP
    seed_user = None
    seed_cache: dict[str, list[str]] = {}
    try:
        from .dedup_service import record_claim_seed_ids

        seed_user = record_claim_seed_ids
    except Exception:  # noqa: BLE001, RUF100
        seed_user = None

    import heapq

    dirty_sorted = sorted(
        (pid for pid in dirty_ids if pid in point_by_id),
        key=lambda pid: (str(point_by_id[pid].get("updated_at") or ""), pid),
    )
    best_pairs: dict[tuple[str, str], float] = {}
    used_record = False
    for pid in dirty_sorted:
        p = point_by_id[pid]
        scores: dict[str, float] = {}
        for aid in anchors_by_point.get(pid, ()) or ():
            bucket = anchor_buckets.get(str(aid)) or ()
            if len(bucket) > anchor_bucket_cap:
                continue
            for other in bucket:
                if other != pid:
                    scores[other] = scores.get(other, 0.0) + 3.0
        for tok in _blocking_tokens(str(p.get("content") or "")):
            bucket = token_buckets.get(tok) or ()
            if len(bucket) > token_bucket_cap:
                continue
            weight = 1.0 / max(1.0, float(len(bucket) ** 0.5))
            for other in bucket:
                if other != pid:
                    scores[other] = scores.get(other, 0.0) + weight
        if seed_user is not None:
            content = str(p.get("content") or "")
            if content:
                if content not in seed_cache:
                    try:
                        seed_cache[content] = list(seed_user(
                            sdk,
                            content=content,
                            limit=RECONCILIATION_MAX_CANDIDATES_PER_POINT,
                            exclude_ids=(pid,),
                        ) or [])
                    except Exception:  # noqa: BLE001, RUF100
                        seed_cache[content] = []
                for other in seed_cache[content]:
                    other = str(other)
                    if other != pid and other in point_by_id:
                        scores[other] = scores.get(other, 0.0) + 2.0
                        used_record = True
        ranked = sorted(scores, key=lambda other: (-scores[other], other))
        for other in ranked[:RECONCILIATION_MAX_CANDIDATES_PER_POINT]:
            key = tuple(sorted((pid, other)))
            if exclude_pairs and key in exclude_pairs:
                continue
            score = float(scores[other])
            if key not in best_pairs or score > best_pairs[key]:
                best_pairs[key] = score

    truncated = len(best_pairs) > max_pairs
    if truncated:
        top = heapq.nsmallest(
            max_pairs,
            best_pairs.items(),
            key=lambda item: (-item[1], item[0]),
        )
    else:
        top = sorted(best_pairs.items(), key=lambda item: (-item[1], item[0]))
    pairs = [key for key, _score in top]
    return pairs, truncated, used_record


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
    stats: dict[str, Any] = {
        "mode": "full" if force_full else "incremental",
        "backend": "embedded_blocking",
        "scanned_points": 0,
        "dirty_points": 0,
        "points_truncated": False,
        "candidate_pairs": 0,
        "pairs_truncated": False,
        "contradictions_found": 0,
        "nands_written": 0,
        "nand_write_failures": 0,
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
    stats["points_truncated"] = bool(points_truncated)
    stats["scanned_points"] = len(points)
    point_ids = [str(p["id"]) for p in points]
    links, source_meta = _load_reconciliation_sources(proj, point_ids)
    anchors_by_point, anchor_meta = _load_reconciliation_anchors(proj, point_ids)
    dirty_ids, mode = _select_dirty_point_ids(
        points,
        links,
        source_meta,
        watermark,
        force_full=force_full,
        since=since,
    )
    point_by_id = {str(p["id"]): p for p in points}
    dirty_ids = sorted(
        dirty_ids,
        key=lambda pid: (
            str((point_by_id.get(pid) or {}).get("updated_at") or ""),
            pid,
        ),
    )
    dirty_cap = int(cfg.max_reconciliation_points)
    dirty_truncated = len(dirty_ids) > dirty_cap
    if dirty_truncated:
        dirty_ids = dirty_ids[:dirty_cap]
        stats["budget_capped"] = True
    stats["mode"] = mode
    stats["dirty_points"] = len(dirty_ids)
    stats["dirty_points_truncated"] = bool(dirty_truncated)
    defer_watermark = mode == "since"

    existing_nand = _load_existing_nand_pairs(proj, point_ids)
    existing_clarify_pairs = _load_existing_clarify_conflict_pairs(proj, point_ids)
    resolved_pairs = existing_nand | existing_clarify_pairs
    pairs: list[tuple[str, str]] = []
    used_record = False
    if dirty_ids:
        pairs, truncated, used_record = _generate_reconciliation_pairs(
            sdk,
            points,
            dirty_ids,
            anchors_by_point,
            max_pairs=cfg.max_reconciliation_pairs,
            exclude_pairs=resolved_pairs,
        )
        stats["pairs_truncated"] = bool(truncated)
        if truncated:
            stats["budget_capped"] = True
            defer_watermark = True
    stats["backend"] = "record+blocking" if used_record else "embedded_blocking"
    stats["candidate_pairs"] = len(pairs)
    def _watermark_target() -> tuple[str, str]:
        if dirty_truncated and dirty_ids and not defer_watermark:
            last_pid = dirty_ids[-1]
            last = point_by_id.get(last_pid) or {}
            return (
                str(last.get("updated_at") or ""),
                str(last.get("id") or last_pid),
            )
        if points:
            last = points[-1]
            return (
                str(last.get("updated_at") or ""),
                str(last.get("id") or ""),
            )
        return (
            str((watermark or {}).get("updated_at") or ""),
            str((watermark or {}).get("last_id") or ""),
        )

    if not pairs:
        if not dry_run and not defer_watermark:
            wm_ts, wm_id = _watermark_target()
            _write_reconciliation_watermark(
                proj,
                updated_at=wm_ts,
                last_id=wm_id,
                last_run_at=now_iso,
            )
        return stats
    folded_ids: set[str] = set()
    queued_clarify: list[dict[str, Any]] = []
    nand_proposals: list[dict[str, Any]] = []
    agent_source_id: str | None = None

    def _ensure_sid() -> str:
        nonlocal agent_source_id
        if agent_source_id is None:
            agent_source_id = ensure_consolidation_source(sdk)
        return agent_source_id

    def _can_queue() -> bool:
        if cfg.max_proposals <= 0:
            return False
        return len(queued_clarify) < min(
            cfg.max_clarify_items, HIGH_IMPACT_CLARIFY_CYCLE_CAP
        )

    for ida, idb in pairs:
        a = point_by_id.get(ida)
        b = point_by_id.get(idb)
        if a is None or b is None:
            continue
        anchor_ids = sorted(
            set(anchors_by_point.get(ida, ()) or ())
            & set(anchors_by_point.get(idb, ()) or ())
        )
        shared_names = _shared_anchor_name_tokens(anchor_ids, anchor_meta)
        stage1 = _classify_reconciliation_pair(
            a, b, shared_anchor_names=shared_names
        )
        if stage1 is None:
            continue
        confirmed = _confirm_reconciliation_verdict(
            stage1, a, b, shared_anchor_names=shared_names
        )
        if confirmed is None:
            continue
        kind = str(confirmed.get("verdict") or "")
        band = str(confirmed.get("band") or "")
        confidence = float(confirmed.get("confidence") or 0.0)
        evidence = str(confirmed.get("evidence") or "")
        sa = _point_source_identity_set(a, links, source_meta)
        sb = _point_source_identity_set(b, links, source_meta)
        independent = _sources_independent(sa, sb)
        assessment: dict[str, Any] = {
            "claim_a_id": ida,
            "claim_b_id": idb,
            "verdict": kind,
            "band": band,
            "confidence": round(confidence, 4),
            "evidence": evidence,
            "differing": confirmed.get("differing"),
            "shared_anchors": anchor_ids,
            "source_independent": independent,
            "action": None,
        }

        if kind == "duplicate":
            if ida in folded_ids or idb in folded_ids:
                assessment["action"] = "skipped_already_folded"
                stats["assessments"].append(assessment)
                continue
            pair_points = [a, b]
            # Deterministic survivor: more evidence, higher confidence, earlier
            # updatedAt, then id.
            pair_points.sort(key=lambda p: (
                -len(_point_source_identity_set(p, links, source_meta)),
                -float(p.get("confidence") or 0.5),
                str(p.get("updated_at") or "~"),
                str(p.get("id") or ""),
            ))
            survivor = pair_points[0]
            folded = pair_points[1]
            sid = str(survivor["id"])
            fid = str(folded["id"])
            stats["duplicates_found"] += 1
            fold_record: dict[str, Any] = {
                "kind": "cross_source_dedup_fold",
                "survivor_id": sid,
                "folded_id": fid,
                "cross_source": independent,
                "band": band,
                "confidence": round(confidence, 4),
                "sources_attached": [],
                "written": False,
            }
            assessment["survivor_id"] = sid
            assessment["folded_id"] = fid
            assessment["action"] = "fold"
            if not dry_run:
                try:
                    present_refs = _point_source_urls(proj, sid)
                    dup_refs = _point_source_urls(proj, fid)
                    missing = sorted(set(dup_refs) - set(present_refs))
                    if missing:
                        sdk._fold_source_evidence(sid, present_refs, missing)
                        fold_record["sources_attached"] = missing
                except Exception as exc:  # noqa: BLE001, RUF100
                    fold_record["source_fold_error"] = f"{type(exc).__name__}: {exc}"
                    defer_watermark = True
                try:
                    sdk.approve_merge(fid, action="merge", target_id=sid)
                    fold_record["written"] = True
                    folded_ids.add(fid)
                    stats["duplicates_folded"] += 1
                except Exception as exc:  # noqa: BLE001, RUF100
                    fold_record["merge_error"] = f"{type(exc).__name__}: {exc}"
                    defer_watermark = True
            else:
                fold_record["planned"] = True
            stats["folds"].append(fold_record)
            stats["assessments"].append(assessment)
            continue

        if kind != "contradiction":
            stats["assessments"].append(assessment)
            continue

        stats["contradictions_found"] += 1
        pair_key = tuple(sorted((ida, idb)))
        if not independent:
            assessment["action"] = "held_non_independent_sources"
            stats["assessments"].append(assessment)
            continue
        if pair_key in existing_nand:
            assessment["action"] = "already_linked_nand"
            stats["assessments"].append(assessment)
            continue
        impact = max(
            _claim_impact(
                proj,
                a,
                anchors_by_point=anchors_by_point,
                anchor_meta=anchor_meta,
                links=links,
                source_meta=source_meta,
            ),
            _claim_impact(
                proj,
                b,
                anchors_by_point=anchors_by_point,
                anchor_meta=anchor_meta,
                links=links,
                source_meta=source_meta,
            ),
        )
        assessment["impact"] = impact
        if impact >= HIGH_IMPACT_NAND_THRESHOLD:
            if not _can_queue():
                stats["budget_capped"] = True
                defer_watermark = True
                assessment["action"] = "high_impact_clarify_capped"
                stats["assessments"].append(assessment)
                continue
            voi = compute_voi(impact, confidence)
            item_id = _stable_clarify_id(
                RECONCILIATION_CLARIFY_KIND, f"{pair_key[0]}|{pair_key[1]}"
            )
            summary = (
                "Cross-source contradiction: "
                f"'{str(a['content'])[:70]}' vs '{str(b['content'])[:70]}'?"
            )
            payload = {
                "claim_a_id": ida,
                "claim_b_id": idb,
                "relation": "NAND",
                "verdict": "contradiction",
                "band": band,
                "evidence": evidence,
                "source_ids": sorted(sa | sb),
            }
            if dry_run:
                item_dict = {
                    "id": item_id,
                    "kind": RECONCILIATION_CLARIFY_KIND,
                    "summary": summary,
                    "confidence": round(confidence, 4),
                    "impact": round(impact, 4),
                    "voi_score": voi,
                    "entity_ids": [ida, idb],
                    "source_ids": sorted(sa | sb),
                    "payload": payload,
                    "status": "open",
                }
                queued_clarify.append(item_dict)
                stats["nands_clarified"] += 1
                assessment["action"] = "clarify_planned"
            else:
                item_dict, active = _upsert_clarify_item(
                    proj,
                    item_id=item_id,
                    kind=RECONCILIATION_CLARIFY_KIND,
                    summary=summary,
                    confidence=confidence,
                    impact=impact,
                    voi_score=voi,
                    entity_ids=[ida, idb],
                    source_ids=sorted(sa | sb),
                    payload=payload,
                    pattern_key=f"{RECONCILIATION_CLARIFY_KIND}:{band}",
                    now_iso=now_iso,
                )
                if active:
                    queued_clarify.append(item_dict)
                    stats["nands_clarified"] += 1
                    assessment["action"] = "clarify"
                else:
                    assessment["action"] = "clarify_existing"
            stats["assessments"].append(assessment)
            continue

        # Low-impact deterministic conflict -> autonomous T4-cited NAND (#14924).
        if len(nand_proposals) + stats["nand_write_failures"] >= cfg.max_proposals:
            stats["budget_capped"] = True
            defer_watermark = True
            assessment["action"] = "nand_write_capped"
            stats["assessments"].append(assessment)
            continue
        op_id = None
        written = False
        if not dry_run:
            try:
                sid = _ensure_sid()
                res = sdk.link_entities("refutes", ida, idb)
                op_id = res.get("id") if isinstance(res, Mapping) else None
                if not op_id or not _link_committed(res):
                    raise RuntimeError("refutes returned no committed operator")
                # The operator is committed before the separate provenance writes.
                existing_nand.add(pair_key)
                written = True
                stats["nands_written"] += 1
                _cite_agent_source(sdk, ida, sid, edge_type="references", node_label="Point")
                _cite_agent_source(sdk, idb, sid, edge_type="references", node_label="Point")
                _cite_agent_source(sdk, str(op_id), sid, edge_type="references", node_label="Point")
            except Exception as exc:  # noqa: BLE001, RUF100
                assessment["write_error"] = f"{type(exc).__name__}: {exc}"
                defer_watermark = True
                if not written:
                    stats["nand_write_failures"] += 1
                    stats["assessments"].append(assessment | {"action": "nand_write_failed"})
                    continue
        else:
            stats["nands_written"] += 1
        proposal: dict[str, Any] = {
            "kind": "cross_source_nand",
            "claim_a": ida,
            "claim_b": idb,
            "confidence": round(confidence, 4),
            "band": band,
            "evidence": evidence,
            "source_id": agent_source_id if written else None,
            "provenance_edge": "references",
            "operator_id": op_id,
        }
        nand_proposals.append(proposal)
        stats["assessments"].append(assessment | {"action": "nand_written"})

    stats["proposals"] = nand_proposals
    stats["clarify_items"] = queued_clarify
    stats["agent_source_id"] = agent_source_id
    if not dry_run and not defer_watermark:
        wm_ts, wm_id = _watermark_target()
        _write_reconciliation_watermark(
            proj,
            updated_at=wm_ts,
            last_id=wm_id,
            last_run_at=now_iso,
        )
    return stats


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
            "proposals_written": 0,
            "proposal_write_failures": 0,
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

    agent_source_id: str | None = None

    def _ensure_source() -> str:
        nonlocal agent_source_id
        if agent_source_id is None:
            agent_source_id = ensure_consolidation_source(sdk)
        return agent_source_id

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
    if reconciliation.get("agent_source_id"):
        agent_source_id = reconciliation["agent_source_id"]
    # Failed attempts consume the same cycle budget, but are never reported as writes.
    proposal_write_failures = reconciliation.get("nand_write_failures", 0)
    written_proposals.extend(reconciliation.get("proposals") or [])
    queued_clarify.extend(reconciliation.get("clarify_items") or [])
    if reconciliation.get("budget_capped"):
        budget_capped = True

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
        if len(written_proposals) + proposal_write_failures >= cfg.max_proposals:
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
            if not dry_run:
                sid = _ensure_source()
                if not _link_committed(sdk.link_entities(best_pred, from_node["id"], to_node["id"])):
                    proposal_write_failures += 1
                    continue
                _cite_agent_source(sdk, src["id"], sid, edge_type="references", node_label="Object")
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
        if len(written_proposals) + proposal_write_failures >= cfg.max_proposals:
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
            if not dry_run:
                sid = _ensure_source()
                if not _link_committed(sdk.link_entities("aboutObject", claim["id"], best_ent["id"])):
                    proposal_write_failures += 1
                    continue
                _cite_agent_source(sdk, claim["id"], sid, edge_type="references", node_label="Point")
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
        "proposals_written": len(written_proposals),
        "proposal_write_failures": proposal_write_failures,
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
