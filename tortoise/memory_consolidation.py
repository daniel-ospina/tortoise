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

    max_nodes: int = 200
    max_proposals: int = 25
    max_clarify_items: int = 50
    max_tokens_per_cycle: int = 0
    monthly_cost_cap_usd: float = DEFAULT_MONTHLY_COST_CAP_USD
    cost_per_1k_tokens_usd: float = DEFAULT_COST_PER_1K_TOKENS_USD
    monthly_spend_usd: float = 0.0
    deterministic_only: bool = True

    def __post_init__(self) -> None:
        if self.max_nodes < 0:
            raise ValueError("max_nodes must be >= 0")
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
        "RETURN c.status, c.snoozedUntil LIMIT 1",
        params={"cid": item_id},
    ).result_set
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
        if len(written_proposals) >= cfg.max_proposals:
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
                sdk.link_entities(best_pred, from_node["id"], to_node["id"])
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
        if len(written_proposals) >= cfg.max_proposals:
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
                sdk.link_entities("aboutObject", claim["id"], best_ent["id"])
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
    }


__all__ = [
    "BATCH_ACCEPT_CONFIDENCE_FLOOR",
    "CERTAIN_DUPLICATE_CONFIDENCE",
    "CONSOLIDATION_AGENT_SOURCE_KIND",
    "CONSOLIDATION_AGENT_SOURCE_NAME",
    "CONSOLIDATION_AGENT_SOURCE_TIER",
    "CONSOLIDATION_AGENT_SOURCE_URL",
    "DEFAULT_FATIGUE_CAP",
    "DEFAULT_MONTHLY_COST_CAP_USD",
    "DEFAULT_SNOOZE_DAYS",
    "SPINE_BRIDGE_PREDICATES",
    "ConsolidationBudget",
    "batch_accept_clarify_items",
    "compute_voi",
    "dismiss_clarify_item",
    "ensure_consolidation_source",
    "list_clarify_queue",
    "measure_spine_connectedness",
    "run_consolidation_cycle",
    "snooze_clarify_item",
    "sweep_interval_s",
    "top_clarify_nudge_for_entity",
]
