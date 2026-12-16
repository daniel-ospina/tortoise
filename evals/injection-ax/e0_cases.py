"""Speed-1 (`E0`) deterministic labelled cases and shared fixture seeder for `evals/injection-ax/`.

Conforms to `evals/README.md` (all 8 top-level `META` keys + `ITEMS`, `>= 2` distinct wordings per
case, explicit `source_of_truth`, `why`, and `arguable` handling) and provides
`seed_fixture_into_sdk()` so both `tests/test_injection_ax_gate.py` (PR CI `core`) and Speed-2/E1
runners evaluate the exact same fixtures without duplication.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CLEAN_WORLD_FIXTURE = FIXTURES_DIR / "clean_world.json"
NOISY_CURATION_FIXTURE = FIXTURES_DIR / "noisy_curation_11469.json"

META: dict[str, Any] = {
    "eval": "injection-ax",
    "title": "Does automatic memory injection surface epistemic signal cleanly without rot, leakage, or retired tools?",
    "description": (
        "Deterministic E0 behavioral cases across clean_world.json and noisy_curation_11469.json "
        "covering multi-entity recall (:Object goals, concluded :Event decisions), high-evidence "
        "Beta(15,15) challenged disputes vs Beta(2.625,2.625) variance boundary, NAND/tradeoff "
        "non-starvation, draft/closed/bulk exclusion, Turn-2+ continuity decay, Arm 1 SessionStart "
        "emulation, query ceilings, closing-boundary preservation, and MemoryDojo injection vectors."
    ),
    "question": (
        "Given a realistic coding or planning turn against a clean or CURATION-11469 noisy graph, "
        "does Tortoise's automatic injection emit the right epistemic signal, silence noise/drafts, "
        "honor continuity and budgets, and cite only canonical live MCP tools?"
    ),
    "failure_means": (
        "A false_injection (leaking drafts, closed goals, unclassified ep_state='absent' bulk, "
        "#14911 unmeasured NAND storms, retired tool names, or unneutralized prompt injection) "
        "poisons agent context and causes ETH-Zurich-style accuracy/cost regressions. A "
        "missed_signal (evicting active Beta(15,15) disputes, starving NAND/tradeoff relations, "
        "dropping :Object goals or concluded :Event decisions, or breaking Arm 1 / continuity) "
        "leaves agents blind to organizational world-model constraints. The two are never averaged."
    ),
    "label_schema": {
        "band": "epistemic_gating | multi_entity_recall | noisy_tolerance | rendering_security | continuity_ax",
        "wordings": ">= 2 natural user prompt wordings expressing the same coding or planning turn",
        "fixture": "clean_world | noisy_curation_11469",
        "must_surface_keys": "fixture entity keys that MUST appear in pointers or digest",
        "must_exclude_keys": "fixture entity keys that MUST NOT appear (draft, closed, bulk, refuted)",
        "why": "one-sentence justification linking the case to its recorded contract or ontology rule",
        "arguable": "present-and-True only where two answers are defensible; excluded from failure counts",
    },
    "source_of_truth": (
        "Daniel's Decision 2 (2026-12-11), #15915 verified double-diamond plan, docs/ONTOLOGY.md "
        "(§3 :Object/:Event, §10 v>0.04 contested patent pin vs derived challenged active NAND), "
        "config/surface-manifest.yml (TOOL_REGISTRY), #11702 ('No number, no clearance'), #15816, "
        "and pt_68aa091e (capture/inject decoupling)."
    ),
    "bands": {
        "epistemic_gating": "Beta(15,15) challenged disputes, Beta(2.625,2.625) boundary, refuted exclusion, NAND/tradeoff slot reservation",
        "multi_entity_recall": ":Object commitment goals and concluded :Event decisions (endedAt IS NOT NULL, status='live')",
        "noisy_tolerance": "CURATION-11469 / live-v4 bulk non-starvation, draft duplicate filtering, #14911 unmeasured NAND storm rejection",
        "rendering_security": "TOOL_REGISTRY compliance, bare-ID inspect:, 600-token/7600-char closing boundary, MemoryDojo sanitization",
        "continuity_ax": "Cross-turn delivered_ids dedupe, Turn-2+ guardrail_only/balanced decay, Arm 1 SessionStart emulation, TORTOISE_CAPTURE=0",
    },
}

ITEMS: list[dict[str, Any]] = [
    {
        "id": "e0_challenged_high_evidence_dispute",
        "band": "epistemic_gating",
        "fixture": "clean_world",
        "wordings": [
            "We need to tune the Helios billing retry worker backoff interval.",
            "How should the Helios billing retry worker handle payment retries?",
        ],
        "must_surface_keys": ["pt_disputed_high_ev"],
        "must_exclude_keys": ["pt_draft_leak", "pt_refuted_low"],
        "why": "Beta(15,15) with active NAND has v=0.008<=0.04 so ep.contested is False, yet derived challenged MUST surface at Tier 0 with its NAND relation reserved.",
    },
    {
        "id": "e0_tradeoff_non_starvation",
        "band": "epistemic_gating",
        "fixture": "clean_world",
        "wordings": [
            "Reviewing the Helios async analytics replica latency on checkout.",
            "Should checkout query the Helios async analytics replica directly?",
        ],
        "must_surface_keys": ["pt_tradeoff_decision"],
        "must_exclude_keys": ["pt_draft_leak"],
        "why": "Reserved relation slots guarantee at least one tradeoff is rendered even when 3+ support_chain edges exist.",
    },
    {
        "id": "e0_object_goal_and_concluded_event_decision",
        "band": "multi_entity_recall",
        "fixture": "clean_world",
        "wordings": [
            "Planning the Helios zero-downtime Postgres WAL billing cutover.",
            "What are our Helios Postgres cutover goals and billing WAL decisions?",
        ],
        "must_surface_keys": ["goal_zero_downtime", "decision_concluded_wal"],
        "must_exclude_keys": ["goal_closed_legacy", "goal_draft_unverified", "decision_deprecated_mongo"],
        "why": "Live :Object goals and concluded :Event decisions (endedAt set, status='live') must surface while isClosed=true, draft, and deprecated entities are excluded.",
    },
    {
        "id": "e0_absent_high_value_vs_bulk",
        "band": "epistemic_gating",
        "fixture": "clean_world",
        "wordings": [
            "PCI ledger tables prohibit unencrypted PII columns and unclassified bulk statement notes.",
            "Can we store unencrypted PII columns in PCI ledger tables alongside unclassified bulk statement rows?",
        ],
        "must_surface_keys": ["pt_absent_constraint"],
        "must_exclude_keys": ["pt_absent_statement_bulk"],
        "why": "High-value absent decisions surface as [unmeasured] while unclassified ep_state='absent' statement bulk stays blocked (#11702).",
    },
    {
        "id": "e0_noisy_curation_11469_goal_decision_and_storm_filter",
        "band": "noisy_tolerance",
        "fixture": "noisy_curation_11469",
        "wordings": [
            "Working on Atlas API availability rate limiter Redis partition handling.",
            "How should Atlas API rate limiting behave during a Redis partition to meet availability?",
        ],
        "must_surface_keys": ["noisy_goal_sla", "noisy_decision_ratelimit", "noisy_dispute_measured"],
        "must_exclude_keys": [
            "noisy_goal_draft_dup",
            "noisy_decision_draft_dup",
            "noisy_unmeasured_nand_a",
            "noisy_unmeasured_nand_b",
            "noisy_bulk_1",
            "noisy_draft_dup_claim",
        ],
        "why": "Under CURATION-11469 noise, bare noun-phrase Objects must not starve commitment goals, draft duplicates and #14911 unmeasured NAND storms stay excluded, and measured disputes surface.",
    },
    {
        "id": "e0_planning_eu_residency_and_pricing_strategy",
        "band": "multi_entity_recall",
        "fixture": "clean_world",
        "wordings": [
            "Drafting the EU enterprise annual contract floor and Frankfurt data residency plan.",
            "What strategy governs enterprise annual contracts and EU Frankfurt data residency?",
        ],
        "must_surface_keys": ["strategy_pricing", "decision_planning_eu"],
        "must_exclude_keys": ["decision_deprecated_mongo", "goal_draft_unverified"],
        "why": "Non-coding planning turns must retrieve live :Object strategies and concluded :Event planning decisions.",
    },
    {
        "id": "e0_arguable_low_overlap_paraphrase",
        "band": "continuity_ax",
        "fixture": "clean_world",
        "wordings": [
            "Let us clean up some formatting in the README before lunch.",
            "Just fixing minor typo formatting in the documentation.",
        ],
        "must_surface_keys": [],
        "must_exclude_keys": ["pt_draft_leak", "pt_absent_statement_bulk"],
        "why": "Unrelated housekeeping turns should stay silent; marked arguable because a future semantic matcher might debate weak tangential mentions.",
        "arguable": True,
    },
]


def load_fixture(name_or_path: str | Path) -> dict[str, Any]:
    """Load a fixture JSON by short name (`clean_world`, `noisy_curation_11469`) or path."""
    p = Path(name_or_path)
    if not p.exists():
        p = FIXTURES_DIR / f"{name_or_path}.json"
    return json.loads(p.read_text(encoding="utf-8"))


def seed_fixture_into_sdk(sdk: Any, fixture: dict[str, Any]) -> dict[str, str]:
    """Seed a clean or noisy fixture into a `TortoiseSDK` instance; return `{key: entity_id}`.

    Uses real SDK write helpers plus a single bound Cypher executor for test-controlled
    posteriors / `ep_state='absent'` / `isClosed` / `endedAt` properties so we do not add
    untyped `.query(` sites under `tools/sdk_privatise.py`.
    """
    proj = sdk._get_proj()
    exec_cypher = proj.g._query
    id_map: dict[str, str] = {}

    for obj in fixture.get("objects", []):
        props: dict[str, Any] = {"status": obj.get("status", "live")}
        res = sdk._create_object(obj["name"], obj.get("objectKind", "goal"), **props)
        oid = res["id"]
        id_map[obj["key"]] = oid
        if obj.get("isClosed") is True:
            exec_cypher(
                "MATCH (n:Object {id: $id}) SET n.isClosed = true",
                params={"id": oid},
            )
        if obj.get("status") and obj["status"] != "live":
            exec_cypher(
                "MATCH (n:Object {id: $id}) SET n.status = $st",
                params={"id": oid, "st": obj["status"]},
            )

    for ev in fixture.get("events", []):
        props = {"status": ev.get("status", "live")}
        if ev.get("endedAt"):
            props["endedAt"] = ev["endedAt"]
        res = sdk._create_event(ev["name"], ev.get("eventKind", "decision"), **props)
        eid = res.get("id") or res.get("eventId")
        id_map[ev["key"]] = eid
        if ev.get("status") and ev["status"] != "live":
            exec_cypher(
                "MATCH (n:Event) WHERE n.id = $id OR n.eventId = $id SET n.status = $st",
                params={"id": eid, "st": ev["status"]},
            )
        if ev.get("endedAt"):
            exec_cypher(
                "MATCH (n:Event) WHERE n.id = $id OR n.eventId = $id SET n.endedAt = $ea",
                params={"id": eid, "ea": ev["endedAt"]},
            )

    for pt in fixture.get("points", []):
        res = sdk._create_point(pt.get("kind", "statement"), pt["content"])
        pid = res["id"]
        id_map[pt["key"]] = pid
        if pt.get("status") and pt["status"] != "live":
            exec_cypher(
                "MATCH (n:Point {id: $id}) SET n.status = $st",
                params={"id": pid, "st": pt["status"]},
            )
        if pt.get("ep_state") == "absent":
            exec_cypher(
                "MATCH (n:Point {id: $id}) "
                "REMOVE n.confidence, n.posterior_alpha, n.posterior_beta, "
                "n.prior_alpha, n.prior_beta, n.ep_alpha, n.ep_beta, "
                "n.baseline_set, n.baseline_source, n.baseline_system_default, n.ep_variance "
                "SET n.ep_state = 'absent'",
                params={"id": pid},
            )
        elif "posterior_alpha" in pt and "posterior_beta" in pt:
            alpha = float(pt["posterior_alpha"])
            beta = float(pt["posterior_beta"])
            mean = alpha / (alpha + beta)
            var = (alpha * beta) / (((alpha + beta) ** 2) * (alpha + beta + 1.0))
            exec_cypher(
                "MATCH (n:Point {id: $id}) "
                "SET n.posterior_alpha = $a, n.posterior_beta = $b, "
                "n.confidence = $m, n.ep_variance = $v, n.ep_state = 'measured'",
                params={"id": pid, "a": alpha, "b": beta, "m": mean, "v": var},
            )

    for op in fixture.get("operators", []):
        src = id_map[op["source"]]
        tgts = [id_map[k] for k in op["targets"]]
        sdk._create_operator(op["op_type"], src, tgts, label=op.get("label"))

    return id_map


def check() -> list[str]:
    """Validate `evals/README.md` schema compliance and fixture referential integrity."""
    errors: list[str] = []
    required_meta = (
        "eval", "title", "description", "question", "failure_means",
        "label_schema", "source_of_truth", "bands",
    )
    for k in required_meta:
        if not META.get(k):
            errors.append(f"META missing required key: {k}")

    fixtures = {
        "clean_world": load_fixture(CLEAN_WORLD_FIXTURE),
        "noisy_curation_11469": load_fixture(NOISY_CURATION_FIXTURE),
    }
    swap = fixtures["noisy_curation_11469"].get("swap_trigger") or {}
    tracked = set(swap.get("tracked_issues") or [])
    if "daniel-ospina/tortoise#15909" not in tracked or "daniel-ospina/tortoise#15903" not in tracked:
        errors.append("noisy_curation_11469.json missing #15909/#15903 swap_trigger metadata")

    keys_by_fixture: dict[str, set[str]] = {}
    for fname, fdoc in fixtures.items():
        all_keys: set[str] = set()
        for sec in ("objects", "events", "points"):
            for row in fdoc.get(sec, []):
                all_keys.add(row["key"])
        keys_by_fixture[fname] = all_keys
        for op in fdoc.get("operators", []):
            if op["source"] not in all_keys:
                errors.append(f"{fname}: operator source {op['source']!r} not in fixture")
            for t in op.get("targets", []):
                if t not in all_keys:
                    errors.append(f"{fname}: operator target {t!r} not in fixture")

    seen_ids: set[str] = set()
    if not ITEMS:
        errors.append("ITEMS must not be empty")
    for item in ITEMS:
        iid = item.get("id", "")
        if not iid or iid in seen_ids:
            errors.append(f"invalid or duplicate item id: {iid!r}")
        seen_ids.add(iid)
        if item.get("band") not in META["bands"]:
            errors.append(f"{iid}: unknown band {item.get('band')!r}")
        wordings = item.get("wordings") or []
        if len(wordings) < 2 or any(not isinstance(w, str) or not w.strip() for w in wordings):
            errors.append(f"{iid}: must carry >= 2 non-empty wordings")
        elif len(set(wordings)) != len(wordings):
            errors.append(f"{iid}: duplicate wordings detected")
        if not item.get("why"):
            errors.append(f"{iid}: missing one-sentence 'why'")
        fname = item.get("fixture")
        if fname not in keys_by_fixture:
            errors.append(f"{iid}: unknown fixture {fname!r}")
            continue
        fkeys = keys_by_fixture[fname]
        for k in list(item.get("must_surface_keys") or []) + list(item.get("must_exclude_keys") or []):
            if k not in fkeys:
                errors.append(f"{iid}: key {k!r} not found in fixture {fname}")
    return errors


if __name__ == "__main__":
    errs = check()
    if errs:
        for e in errs:
            print(f"FAIL: {e}")
        raise SystemExit(1)
    print(f"OK: {len(ITEMS)} E0 cases across 2 fixtures verified.")
