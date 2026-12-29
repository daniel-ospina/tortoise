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
from collections.abc import Collection, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from .ep_visibility import current_ep_visibility_scope, is_id_visible
from .live import _terminal_excluded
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
    if not refs:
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
        if sdk._journal_is_live_record() and _journal_point_removed(sdk, oid):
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
    if not sdk._journal_is_live_record():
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
                return not (
                    sdk._journal_is_live_record()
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
               "SET w.confirmed=coalesce(w.confirmed,false) OR $committed "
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
                if item_id and relation == "refutes":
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
    except Exception as exc:
        receipt.setdefault("write_error", str(exc) or type(exc).__name__)
    finally:
        with locks:
            if acquired:
                discard = receipt.pop("discard", False)
                _release_transfer(proj, lease, receipt, discard)
    return receipt


def _clarify_item_open(proj: Any, item_id: str) -> bool:
    """Whether the approval item that owns a pending intent is still open."""
    rows = proj.g.ro_query(
        "MATCH (c:ConsolidationClarify {id:$cid}) RETURN coalesce(c.status, 'open')",
        params={"cid": item_id},
    ).result_set
    return bool(rows) and rows[0][0] == "open"


def _recover_links(sdk: Any, limit: int) -> list[dict[str, Any]]:
    proj = sdk._get_proj()
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark) WHERE w.id STARTS WITH 'citation:' "
        "AND w.progressJson IS NOT NULL RETURN w.progressJson ORDER BY w.id"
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
                        d["source_id"], recover=True) for d in pending[:limit]]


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
        "    c.status = coalesce(c.status, 'open'), "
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
        "RETURN properties(c)",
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
            res = sdk.approve_merge(cand_id, action="merge", target_id=surv_id)
            if not isinstance(res, Mapping) or res.get("action") != "merge":
                raise RuntimeError("merge refused")
            if res.get("already_reviewed") and res.get("survived_id") != surv_id:
                raise ValueError("candidate was merged into a different survivor")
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
        link(predicate, from_id, to_id, "Object")
        return {"action": "spine_bridge", "from_id": from_id, "to_id": to_id, "predicate": predicate}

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
        "RETURN properties(c)",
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
            action_res = _apply_clarify_action(sdk, item, receipt=receipt)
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
    proj: Any, *, limit: int | None = None, ids: Sequence[str] | None = None
) -> tuple[list[dict[str, Any]], bool]:
    where = _terminal_excluded("p.status")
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
        "AND coalesce(p.dedup_reviewed, '') <> 'merge' "
        "RETURN p.id, p.content, coalesce(p.content_hash, ''), "
        "coalesce(p.confidence, 0.5), coalesce(p.updatedAt, p.createdAt, ''), "
        "coalesce(p.pointKind, 'statement'), p.extractedFrom, p.source, "
        "p.source_id, p.sourceId, p.validFrom, p.validTo, p.asOf, p.scope, "
        "p.subject, p.predicate, p.dedup_reviewed "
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


_NONASSERTION_OPENERS = frozenset({
    "who", "whom", "whose", "what", "which", "when", "where", "why", "how", "whoever", "whomever",
    "whichever", "whatever", "whenever", "wherever", "whether", "is", "are", "was", "were", "am",
    "do", "does", "did", "has", "have", "had", "can", "could", "will", "would", "shall", "should",
    "may", "might", "must", "ought", "if", "unless", "suppose", "supposing", "assume", "assuming",
    "imagine", "imagining", "provided", "providing", "consider", "considering", "given",
})
_NONASSERTION_LABELS = frozenset({
    "alternative", "alternatives", "option", "options", "proposal", "proposed", "candidate",
    "draft", "idea", "suggestion", "scenario", "hypothesis", "hypothetical", "question", "q",
    "assumption", "tentative", "consider", "suppose", "example",
})
_NONASSERTION_MARKERS = _OPTION_MARKERS | frozenset({
    "can", "should", "would", "ought", "must", "shall", "if", "unless", "whether", "suppose", "supposing",
    "assuming", "hypothetically", "hypothetical", "potentially", "potential", "tentatively",
    "tentative", "presumably", "allegedly", "reportedly", "supposedly", "alternative",
    "alternatives", "proposal", "proposed", "candidate",
})
_FRAME_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
_FRAME_SEPARATORS = ":：—–"
_FRAME_MARKER = re.compile(r"""^(?:[-+•>–—#]+|[*_`~"'(\[]|(?:[0-9]+|[a-z])[.)](?=\s))""", re.I)
_FRAME_LABEL = re.compile(r"^[a-z][a-z0-9 _-]{0,30}\s*[:：—–]", re.I)
_FRAME_LEAD = re.compile(r"""^[a-z][\w-]* (?:[a-z0-9][\w-]* ){0,5}(?=[*_`~"'(\[])""", re.I)
_DELIMITER = re.compile(r"""\*+|_+|`+|~+|[\[\]()"']""")
_CLOSE = {"[": "]", "(": ")", '"': '"', "'": "'"}
_EMPHASIS = frozenset("*_`")


def _peel_wrapped_head(text: str) -> tuple[str, str] | None:
    """Split one balanced leading span from its untouched suffix."""
    first = _DELIMITER.match(text)
    if not first or first[0] in {"]", ")"}:
        return None
    opening = first[0]
    # A list bullet can't open emphasis. Paired brackets allow inner spaces.
    if opening[0] not in "[(" and (first.end() >= len(text) or text[first.end()].isspace()):
        return None
    stack = [_CLOSE.get(opening, opening)]
    for token in _DELIMITER.finditer(text, first.end()):
        mark = token[0]
        if mark == "'" and text[token.start() - 1].isalnum() and text[token.end():token.end() + 1].isalnum():
            continue
        # After whitespace a symmetric run can only open a nested span.
        # A closing run can finish several levels and leave a suffix.
        can_close = mark in {")", "]"} or (
            token.start() > first.end() and not text[token.start() - 1].isspace()
        )
        if can_close:
            while stack and mark.startswith(stack[-1]):
                mark = mark[len(stack.pop()):]
            if not stack:
                end = token.end() - len(mark)
                return text[first.end():end - len(opening)], text[end:]
        if mark in {")", "]"}:
            return None
        if mark:
            if mark[0] not in "[(" and (token.end() >= len(text) or text[token.end()].isspace()):
                continue
            stack.append(_CLOSE.get(mark, mark))
    return None


def _unwrap_nested(span: str, *, emphasis_only: bool = False) -> str:
    """Unwrap complete enclosing layers without a recursion depth limit."""
    while span and (not emphasis_only or span[0] in _EMPHASIS):
        wrapped = _peel_wrapped_head(span)
        if not wrapped or wrapped[1]:
            break
        span = wrapped[0].strip()
    return span


def _unwrap_leading_emphasis(text: str) -> str:
    """Remove presentation markup only. Preserve casing and scope prefixes."""
    text = text.strip()
    if not text or text[0] not in _EMPHASIS:
        return text
    wrapped = _peel_wrapped_head(text)
    if not wrapped:
        return text
    span, rest = wrapped
    if rest and (not rest[0].isspace() or rest.lstrip()[:1] in _FRAME_SEPARATORS):
        return text
    return _unwrap_nested(span, emphasis_only=True) + rest


def _declarative_body(text: str) -> str:
    """Inspect consecutive labels before committing to a subject."""
    kept: list[str] = []
    while text:
        wrapped = _peel_wrapped_head(text)
        if wrapped:
            span, rest = wrapped
            label = _unwrap_nested(span.strip())
            if not _NONASSERTION_LABELS.isdisjoint(_TOKEN_RE.findall(label.lower())):
                return ""
            rest = rest.lstrip()
            if rest and rest[0] in _FRAME_SEPARATORS:
                kept.clear()
                rest = rest[1:].lstrip()
            elif any(c in label for c in _FRAME_SEPARATORS) or (text[0] in "[(" and not kept):
                kept.clear()
            else:
                # A benign wrapper might be part of the subject. Keep it
                # provisionally, even when another wrapper follows.
                kept.append(label)
            text = rest
            continue
        bare = _FRAME_LABEL.match(text)
        words = bare or _FRAME_LEAD.match(text)
        if words:
            tokens = _TOKEN_RE.findall(words[0].lower())
            if not _NONASSERTION_LABELS.isdisjoint(tokens):
                return ""
            # A dash may introduce a comment on a complete clause. Keep
            # its predicate for the subsequent assertion checks.
            clause = bare and bare[0][-1] in "—–" and not _NONASSERTION_OPENERS.isdisjoint(tokens)
            if bare and not clause:
                kept.clear()
            else:
                kept.append(words[0].rstrip())
            text = text[words.end():].lstrip()
            continue
        marker = _FRAME_MARKER.match(text)
        if not marker:
            break
        text = text[marker.end():].lstrip()
    return " ".join([*kept, text]).strip()


_NEGATIVE_BASE = {"won't": "will", "can't": "can", "shan't": "shall", "ain't": "is"}
_CONDITIONAL_PHRASE_RE = re.compile(
    r"\b(?:what if|in case|even if|as if|only if|provided that|providing that|assuming that|"
    r"given that|supposing that|as long as|so long as|on condition|subject to|depending on|"
    r"in the event)\b|,\s*provided\b"
)
_PROVIDE_VERB = re.compile(r"\b(?:provided|providing)\b", re.I)
_PROVIDE_AUXILIARIES = frozenset({"has", "have", "had", "is", "are", "was", "were", "been"})


def _provides_object(subject: str, complement: str) -> bool:
    """Accept a main verb with a simple subject and object, never a second clause."""
    words = subject.split()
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
    obj = complement.strip().removesuffix(".").lower().split()
    if not obj or obj[0] in PRONOUNS or not _NONASSERTION_OPENERS.isdisjoint(obj):
        return False
    if obj[0].isdecimal() or obj[0] in DETERMINERS:
        obj = obj[1:]
    return len(obj) == 1 and obj[0].isalpha() and obj[0] not in {"be", "been"}


def _assertion_eligible(text: str) -> bool:
    """Require a declarative claim before any confirmation or fold."""
    text = " ".join(text.split()).translate(_FRAME_QUOTES)
    if "?" in text or "？" in text or _CONDITIONAL_PHRASE_RE.search(text.lower()):
        return False
    text = _declarative_body(text)
    if not text:
        return False
    verb = _PROVIDE_VERB.search(text)
    if verb and not _provides_object(text[:verb.start()], text[verb.end():]):
        return False
    # A transcript may lack a question mark. Keep contractions intact until
    # the auxiliary is recovered, even when the modality is mid-sentence.
    words = [_NEGATIVE_BASE.get(word, word.removesuffix("n't"))
             for word in re.findall(r"[a-z0-9]+(?:'t)?", text.lower())]
    return bool(words) and words[0] not in _NONASSERTION_OPENERS and _NONASSERTION_MARKERS.isdisjoint(words)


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


def _read_pair_progress(proj: Any) -> dict[str, Any]:
    rows = proj.g.ro_query(
        "MATCH (w:ConsolidationWatermark {id: $id}) RETURN w.progressJson",
        params={"id": "reconciliation-pairs"},
    ).result_set
    return _parse_json_dict(rows[0][0]) if rows else {}


def _save_pair_progress(proj: Any, progress: dict[str, Any]) -> None:
    _graph_query(
        proj.g,
        "MERGE (w:ConsolidationWatermark {id: $id}) SET w.progressJson = $data",
        {"id": "reconciliation-pairs", "data": json.dumps(progress, separators=(",", ":"))},
    )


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
    ids = [str(a["id"]), str(b["id"])]
    rows, _ = _load_reconciliation_points(proj, ids=ids)
    expected = {str(p["id"]): p for p in (a, b)}
    if len(rows) != 2 or {p["id"] for p in rows} != set(ids):
        return False
    current_anchors, _ = _load_reconciliation_anchors(proj, ids)
    for row in rows:
        pid = row["id"]
        if current_anchors[pid] != list(anchors[pid]):
            return False
        if any(row[k] != expected[pid][k] for k in ("content", "point_kind", "context", "reviewed")):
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
        "RETURN s.id, s.url, r.sourceVersion, p.extractedFromAll, p.sourceVersionTransit",
        params={"id": pid},
    ).result_set
    if not rows:
        return {}, {}, False
    edges = {str(row[0]): str(row[1]) for row in rows if row[0] and row[1]}
    versions = {str(row[1]): str(row[2]) if row[2] else None for row in rows if row[1]}
    refs = {resolve_source_key(proj.g, url) for url in _point_source_refs(rows[0][3])}
    transit = {resolve_source_key(proj.g, url): version for url, version in rows[0][4] or ()}
    return edges, versions, set(edges.values()) <= refs and all(
        transit.get(url) == version for url, version in versions.items()
    )


def _record_point_props(sdk: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    """Point props from the record, including journal writes Postgres has not projected."""
    found = sdk._lookup_nodes_in_record(ids, labels=("Point",))
    props = {pid: dict(found[pid][1]) for pid in ids if pid in found}
    if sdk._pg_record_scope() is not None and sdk._journal_is_live_record():
        typed = sdk._journal_truth_snapshot().get("typed_nodes") or {}
        for pid in ids:
            node = typed.get(("Point", pid))
            if isinstance(node, dict):
                props.setdefault(pid, {}).update(node)
    return props


def _recover_fold_stage(
    sdk: Any, sid: str, fid: str, reads: dict[str, str | None], fold: dict[str, Any],
) -> None:
    """Catch the cache up to a committed stage before issuing the next write."""
    from .allowance_gate import has_cache_fold_denial
    from .projection import _replay_write_scope
    from .projection.entities import _point_source_refs
    from .source_identity import resolve_source_key

    record = _record_point_props(sdk, [sid, fid])
    survivor = record.get(sid, {})
    marker = record.get(fid, {})
    if marker.get("dedup_reviewed") == "merge" and marker.get("dedup_target_id") == sid:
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
    reads: dict[str, str | None], *, recovered: bool,
) -> list[str]:
    """Transfer and read back every source before recording a non-destructive fold."""
    proj = sdk._get_proj()
    sid, fid = survivor["id"], folded["id"]
    edges, versions, complete = _fold_provenance(proj, sid)
    if not versions.items() <= reads.items():
        raise RuntimeError("survivor read versions changed")
    present = sorted(set(edges.values()))
    missing = sorted(set(required.values()).difference(present))
    if missing or not complete:
        sdk._fold_source_evidence(sid, present, missing, restate_versions=reads)
    attached, actual, complete = _fold_provenance(proj, sid)
    if not complete or not required.items() <= attached.items() or not reads.items() <= actual.items():
        raise RuntimeError("source attachment incomplete")
    if not _pair_current(proj, survivor, folded, anchors):
        raise RuntimeError("fold endpoints changed during attachment")
    # Forced merge aliases are user decisions. A recovered marker is already in
    # the record, so it converges in replay scope without a second journal append.
    if recovered:
        from .projection import _replay_write_scope

        with _replay_write_scope():
            _graph_query(proj.g, "MATCH (n:Point {id:$fid}) SET n.dedup_reviewed='merge', "
                         "n.dedup_target_id=$sid, n.reviewed=true", {"sid": sid, "fid": fid})
    else:
        sdk._update_point(fid, dedup_reviewed="merge", dedup_target_id=sid, reviewed=True)
    stored = sdk._get_point(fid)
    if stored.get("dedup_reviewed") != "merge" or stored.get("dedup_target_id") != sid:
        raise RuntimeError("fold marker not persisted")
    return missing


def _fold_metadata(
    pair: tuple[str, str], points: Mapping[str, Mapping[str, Any]], anchors: Mapping[str, Sequence[str]],
) -> str:
    snapshot = [(points[i]["content"], points[i]["point_kind"], points[i]["context"], sorted(anchors[i]))
                for i in pair]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def _pending_fold_eligible(
    pending: Mapping[str, Any], points: Mapping[str, Mapping[str, Any]],
    anchors: Mapping[str, Sequence[str]], sources: Mapping[str, set[str]],
) -> bool:
    """Restore original witnesses only for the exact transfer that was interrupted."""
    from .dedup_service import independent_sources

    sid, fid = pending.get("survivor"), pending.get("folded")
    if not sid or not fid or sid not in points or fid not in points:
        return False
    survivor, folded = points[sid], points[fid]
    prior, incoming = set(pending.get("to", ())), set(pending.get("from", ()))
    return (
        survivor["point_kind"] == folded["point_kind"]
        and survivor["context"] == folded["context"]
        and anchors[sid] == anchors[fid]
        and all(p["reviewed"] != "reject" and _assertion_eligible(p["content"]) for p in (survivor, folded))
        and independent_sources(prior, incoming)
        and sources[fid] == incoming
        and prior <= sources[sid] <= prior | incoming
        and pending.get("metadata") == _fold_metadata((sid, fid), points, anchors)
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
    if not dry_run and cfg.max_nodes > 0 and cfg.max_proposals > 0:
        receipts.extend(_recover_links(sdk, cfg.max_proposals))
        stats.update(_outcome(receipts))
        stats["proposal_attempts"] = len(receipts)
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
    stats["points_truncated"] = bool(points_truncated)
    stats["scanned_points"] = len(points)
    point_ids = [str(p["id"]) for p in points]
    links, source_meta = _load_reconciliation_sources(proj, point_ids)
    anchors_by_point, anchor_meta = _load_reconciliation_anchors(proj, point_ids)
    point_by_id = {str(p["id"]): p for p in points}
    changes = sorted(_reconciliation_change_key(p, links, source_meta) for p in points)
    since_dt = _parse_iso(since) if isinstance(since, str) else since
    if since_dt is not None and not force_full:
        mode = "since"
        threshold = _now_utc(since_dt).isoformat()
        changes = [key for key in changes if key[0] >= threshold]
    elif watermark is not None and not force_full:
        mode = "incremental"
        cursor = (watermark["updated_at"], watermark["last_id"])
        changes = [key for key in changes if key > cursor]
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
    previous = _read_pair_progress(proj)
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
    pending = previous.get("fold") or {}
    if pending and not _pending_fold_eligible(pending, point_by_id, anchors_by_point, sources):
        pending = {}

    pairs, truncated, retrieval = _generate_reconciliation_pairs(
        sdk, points, dirty_ids, anchors_by_point,
        max_pairs=cfg.max_reconciliation_pairs,
        exclude_pairs=resolved_pairs, sources=sources, progress=previous, versions=versions,
    )
    if pending:
        left, right = sorted((pending["survivor"], pending["folded"]))
        retry = (left, right)
        if retry not in resolved_pairs:
            if retry not in pairs and len(pairs) >= cfg.max_reconciliation_pairs:
                displaced = pairs.pop()
                retrieval.deferred.add(displaced)
                for pid in displaced:
                    retrieval.point_more_pairs[pid] = True
                truncated = True
            pairs = [retry] + [pair for pair in pairs if pair != retry]
        else:
            pending = {}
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

    def save_progress() -> None:
        checkpoint_deferred = retrieval.deferred | pending_carried
        if pending:
            left, right = sorted((pending["survivor"], pending["folded"]))
            checkpoint_deferred.discard((left, right))
        _save_pair_progress(proj, {
            "points": retrieval.points,
            "deferred": sorted(checkpoint_deferred),
            "next_pid": retrieval.next_pid,
            "attempts": [[a, b, count] for (a, b), count in sorted(retrieval.attempts.items())],
            "examined": [[a, b, versions[a], versions[b]] for a, b in sorted(examined)],
            "fold": pending,
        })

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
                -len(sources[p["id"]]), -p["confidence"], p["updated_at"], p["id"],
            ))
            sid, fid = survivor["id"], folded["id"]
            prior_sources = sources[sid]
            if pending and {pending["survivor"], pending["folded"]} == {ida, idb}:
                sid, fid = pending["survivor"], pending["folded"]
                survivor, folded = point_by_id[sid], point_by_id[fid]
                # Only this transfer can use its original witnesses. Every
                # other comparison must see the live, partially joined set.
                prior_sources = set(pending["to"])
            decision = resolve_claim(
                dict(folded, about_entities=anchors_by_point[fid]),
                [dict(survivor, about_entities=anchors_by_point[sid])],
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
            kept_edges: dict[str, str] = {}
            fold_locks = ExitStack()
            try:
                key = "fold:" + hashlib.sha256(json.dumps(sorted([sid, fid])).encode()).hexdigest()
                lease = {"key": key, "owner": uuid4().hex}
                _claim_transfer(sdk, lease, fold_locks)
                fold_locks.callback(_release_transfer, proj, lease, fold, True)
                if not all(required.values()):
                    raise ValueError("source URL unavailable")
                # Pin both sets of reads before the first journal append. A
                # single edge cannot losslessly represent two different reads
                # of the same Source, even when both claims have identical text.
                kept_edges, kept, _ = _fold_provenance(proj, sid)
                incoming_edges, incoming, _ = _fold_provenance(proj, fid)
                retrying = pending and (sid, fid) == (pending["survivor"], pending["folded"])
                reads = pending.get("reads", kept | incoming) if retrying else kept | incoming
                if (not kept.items() <= reads.items() or not incoming.items() <= reads.items()
                        or set(kept_edges) != sources[sid] or set(incoming_edges) != sources[fid]
                        or set(reads) != set(required.values())):
                    # A permanent incompatibility cannot be fixed by retrying
                    # the same transfer. Leave both Points intact and move on.
                    assessment["action"] = "incompatible_source_reads"
                    examined.add((ida, idb))
                    pending_carried.discard((ida, idb))
                    if retrying:
                        pending = {}
                    continue
                pending = {"survivor": sid, "folded": fid, "from": sorted(sources[fid]),
                           "to": sorted(prior_sources), "reads": reads,
                           "metadata": _fold_metadata((sid, fid), point_by_id, anchors_by_point)}
                save_progress()
                # A competing run may have committed after discovery but
                # before reservation, including on a previously fresh pair.
                _recover_fold_stage(sdk, sid, fid, reads, fold)
                fold["sources_attached"] = _apply_reconciliation_fold(
                    sdk, survivor, folded, anchors_by_point, required, reads, recovered=bool(fold.get("recovered")),
                )
            except Exception as exc:
                if kept_edges:
                    # Both SDK writes commit to the record before projection.
                    # A lost response can leave the graph one step behind.
                    from .projection.entities import _point_source_refs
                    from .source_identity import resolve_source_key

                    record = _record_point_props(sdk, [sid, fid])
                    survivor_record = record.get(sid, {})
                    current = set(_fold_provenance(proj, sid)[0].values())
                    current.update(
                        resolve_source_key(proj.g, url)
                        for url in _point_source_refs(survivor_record.get("extractedFromAll"))
                    )
                    fold["sources_attached"] = sorted(
                        current.intersection(required.values()) - set(kept_edges.values())
                    )
                    stored = record[fid] if fid in record else sdk._get_point(fid) or {}
                    fold["written"] = (stored.get("dedup_reviewed") == "merge"
                                       and stored.get("dedup_target_id") == sid)
                    if fold.get("evidence_recovered") and not fold["written"]:
                        fold["recovered"] = True
                    stats["duplicates_folded"] += int(fold["written"] and not fold.get("recovered"))
                fold["committed"] = bool(fold["sources_attached"] or fold["written"])
                fold["write_error"] = fold["source_fold_error"] = type(exc).__name__
                receipts.append(fold)
                assessment["action"] = "fold_failed"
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
            receipt = _write_link(sdk, "refutes", ida, idb, "Point", agent_source_id)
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
        if truncated or retrieval.point_deferred or retrieval.failed_legs:
            retrieval.advance_completed()
            save_progress()
        else:
            if previous or stats["duplicates_folded"]:
                _save_pair_progress(proj, {})
            if mode == "since":
                return stats
            if dirty_ids or watermark is None:
                last_ts, last_id = changes[len(dirty_ids) - 1] if dirty_ids else ("", "")
                _write_reconciliation_watermark(
                    proj, updated_at=last_ts, last_id=last_id, last_run_at=now_iso,
                )
    return stats


# Aliased for callers that name the pass by its issue title.
run_reconciliation_pass = run_retrospective_reconciliation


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
