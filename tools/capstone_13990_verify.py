#!/usr/bin/env python
"""#13990 Storage Capstone (C1–C12) — scripted E2E acceptance against throwaway stores.

WHAT THIS IS
------------
One command that stands up (or reuses) a **throwaway FalkorDB graph and a
throwaway Postgres record**, runs the twelve criteria of `#13990` on **solo** and
**team** legs, and writes a structured `measurement.json` plus a compact verdict
table. It never touches production: when no URI/DSN is supplied it starts
local Docker containers with names prefixed `cap13990-` and removes them on exit.

The 2026-11-20/12-18 owner criteria (and every refinement recorded on `#13990`)
are quoted in `PREREGISTRATION` below. The C2 recall margin is **pre-registered**
before any measurement runs:

    C2 recall@3 margin: <= 5.0 pp vs the complete-graph arm on the same
    population and query set.

Why 5.0 pp: `docs/evidence/12186-m2-windowed-quality/measurement.json` records a
recall@k reproducibility delta of at most 1.0 pp across three runs; M3's observed
scorer error is ±1.33 pp (`#12298`/`#14000`). A 5.0 pp floor leaves room for the
small lane fixture and still rejects the measured no-fault-in degradation
(88.3% -> 46.0%, a 42.3 pp fall in M2).

SCALE — DISCLOSED, NOT SILENT
-----------------------------
`--profile lane` (default) runs each tier with a **configured per-graph
allowance** (`solo=4 MB`, `team=8 MB`) so the 10× corpus (`40 MB` / `80 MB`) is
practical on a lane box. The guard scans the inlined param header of every
Cypher write (`cypher_guard._numeric_literal_reason`), which caps the write door
at ~1.5 MB/s measured on this box; a literal `--profile tier` run (75 MB / 600 MB
allowances, 750 MB / 6 GB corpora) is supported but takes ~10+ minutes solo and
~1 hour team. The configured allowance is the C8 per-graph-configuration seam,
is recorded beside the tier allowance from `product/pricing.json`, and the
`tier_scale_executed` flag in the artifact is `false` for a lane run. Nothing is
reported as a tier-scale measurement when it was not one.

RESEARCH MANDATE — what was read (full summary in the evidence README)
-----------------------------------------------------------------------
`docs/ONTOLOGY.md` (core types / §2 state-centric model / §4.6 Source / §8),
`docs/architecture/STORAGE-ARCHITECTURE.md` §2.0/§8/§15,
`docs/architecture/SEARCH-ARCHITECTURE.md` §7/§9/§9.1/§9.2,
`product/pricing.json`, `docs/evidence/12186-m2-windowed-quality/`,
`docs/research/2026-11-13-12298-m3-fts-leg/`,
`docs/evidence/13989-eviction-arming/`,
`docs/evidence/14000-postgres-keyword-cost/`, `docs/evidence/14015-m5-miss-rate/`.
**Contradiction found and reported:** the issue text quotes `$85.00/GB-mo` graph
vs `$0.30/GB-mo` Postgres (283×), but `product/pricing.json` (owner-confirmed
2026-12-18, `#16828`/`#16838`) now says **$100.00/GB-mo** vs **$0.50/GB-mo**
(200×). C12 quotes the live artifact and flags the stale issue text. Secondary
drift: the issue's `<= 153 MB` C2 band was the pre-Option-B pro stop
(102 MB × 1.5); Option B set pro 100 / team 600 MB (stops 150 / 900 MB). The lane
run stays under 153 MB for both legs; the tier-allowance check uses the artifact.

USAGE
-----
    # self-contained (starts and removes local Docker containers):
    uv run python tools/capstone_13990_verify.py \\
        --out docs/evidence/13990-storage-capstone/measurement.json

    # against explicit throwaway loopback endpoints (no Docker lifecycle):
    TORTOISE_CAPSTONE_DB_URI=docker://:@127.0.0.1:PORT/test_graph \\
    TORTOISE_CAPSTONE_RECORD_DSN=postgresql://postgres:pw@127.0.0.1:PORT/cap13990 \\
        uv run python tools/capstone_13990_verify.py --profile lane

EXIT CODES: 0 all criteria passed · 1 a criterion failed · 2 usage ·
3 no reachable throwaway store.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before any real import, so the refusal is
# ATTRIBUTED rather than a traceback from inside a function. `--help`, not the
# bare path, because main() has a usage path and the bare form can exit 2.
if sys.version_info < (3, 12):  # noqa: UP036 -- intentional RUNTIME guard
    raise SystemExit(
        f"tools/capstone_13990_verify.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/capstone_13990_verify.py --help`"
    )

import argparse
import asyncio
import contextlib
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

EVIDENCE_DIR = REPO_ROOT / "docs" / "evidence" / "13990-storage-capstone"

#: Pre-registered BEFORE any measurement run. Changing this after a measurement
#: is weakening the criterion — the artifact records it at the top of the JSON.
C2_RECALL_MARGIN_PP = 5.0
C2_WORKING_SET_BAND_MB = 153.0
C2_WORKING_SET_TARGET_MB = 102.0
PREREGISTRATION = {
    "criterion": "C2",
    "recall_at_3_margin_pp": C2_RECALL_MARGIN_PP,
    "basis": (
        "M2 reproducibility: recall@k moved at most 1.0 pp across three runs "
        "(docs/evidence/12186-m2-windowed-quality/measurement.json); M3 scorer "
        "error ±1.33 pp (#12298/#14000). 5.0 pp leaves fixture noise room and "
        "still rejects the no-fault-in degradation (88.3% -> 46.0%, -42.3 pp)."
    ),
    "working_set_band_mb": C2_WORKING_SET_BAND_MB,
    "working_set_headroom_target_mb": C2_WORKING_SET_TARGET_MB,
    "owner_ruling": (
        "2026-12-18 comment on #13990: C2 grades against the 2026-12-17 "
        "working-set band (<= 153 MB with active eviction/replacing keeping "
        "headroom toward ~102 MB, aligned with working-set cache practice and "
        "non-ontology)."
    ),
    "registered_before_measurement": True,
}

LANE_PROFILE = {"solo": 4.0, "team": 8.0}
#: Local-container defaults. Both images are pinned to the engine the repo tests.
FALKOR_IMAGE = "falkordb/falkordb-server:v4.20.6"
POSTGRES_IMAGE = "pgvector/pgvector:pg16"

CORPUS_NODE_CONTENT_BYTES = 100_000
RECALL_NODE_CONTENT_BYTES = 80_000


# ════════════════════════════════════════════════════════════════════════════
# Pure / reusable checks (imported by tests/test_13990_storage_capstone.py)
# ════════════════════════════════════════════════════════════════════════════


def pricing_rates() -> dict:
    """Read the live sale rates + tier allowances from product/pricing.json."""
    data = json.loads((REPO_ROOT / "product" / "pricing.json").read_text())
    dims = data["billing"]["storage"]["dimensions"]
    graph_rate = float(dims["graph_storage"]["overage_price_usd_per_gb_month"])
    pg_rate = float(dims["postgres_storage"]["overage_price_usd_per_gb_month"])
    allowances = {
        tier: float(data["tiers"][tier]["max_graph_storage_mb"])
        for tier in ("solo", "pro", "team")
    }
    return {
        "graph_storage_usd_per_gb_month": graph_rate,
        "postgres_storage_usd_per_gb_month": pg_rate,
        "ratio": round(graph_rate / pg_rate, 2) if pg_rate else None,
        "tier_graph_allowance_mb": allowances,
        "bytes_per_gb": int(data["billing"]["storage"]["bytes_per_gb"]),
        "source": "product/pricing.json",
        "owner_confirmed": data.get("owner_confirmed"),
        "issue_quoted_rates": {
            "graph_storage_usd_per_gb_month": 85.0,
            "postgres_storage_usd_per_gb_month": 0.30,
            "ratio": round(85.0 / 0.30, 2),
            "matches_artifact": (graph_rate == 85.0 and pg_rate == 0.30),
        },
    }


def c12_cost_math(corpus_text_bytes: int | float,
                  resident_text_bytes: int | float,
                  rates: dict | None = None) -> dict:
    """Price searchable-text bytes at the two artifact rates.

    ``before_14000`` assumes the complete text corpus sits in the graph (the
    pre-#14000 placement); ``after_14000`` keeps the working set resident in the
    graph and the record owns 100% of the corpus.
    """
    rates = rates or pricing_rates()
    bpg = float(rates["bytes_per_gb"])
    graph = float(rates["graph_storage_usd_per_gb_month"])
    pg = float(rates["postgres_storage_usd_per_gb_month"])
    corpus_gb = max(0.0, float(corpus_text_bytes)) / bpg
    resident_gb = max(0.0, float(resident_text_bytes)) / bpg
    before_graph_cost = corpus_gb * graph
    after_graph_cost = resident_gb * graph
    after_pg_cost = corpus_gb * pg
    # Before #14000 the searchable text corpus was resident in the graph;
    # after #14000 the record holds 100% and the graph holds the working set.
    before_total = before_graph_cost
    after_total = after_graph_cost + after_pg_cost
    return {
        "corpus_text_bytes": int(corpus_text_bytes),
        "resident_text_bytes": int(resident_text_bytes),
        "resident_share_pct": round(
            (resident_text_bytes / corpus_text_bytes) * 100.0, 2)
        if corpus_text_bytes else None,
        "graph_rate_usd_per_gb_month": graph,
        "postgres_rate_usd_per_gb_month": pg,
        "ratio_graph_to_postgres": round(graph / pg, 2) if pg else None,
        "cost_per_gb_searchable_text_usd_month": {
            "graph_complete": graph,
            "postgres_complete": pg,
            "after_14000_working_set_graph": graph,
            "after_14000_record": pg,
        },
        "before_14000_usd_month": round(before_total, 6),
        "after_14000_usd_month": round(after_total, 6),
        "saved_usd_month": round(before_total - after_total, 6),
        "saved_pct": round(
            ((before_total - after_total) / before_total) * 100.0, 2)
        if before_total else None,
        "cost_model": (
            "before #14000: searchable text corpus resident in graph only; "
            "after #14000: record holds 100% of corpus + graph holds the "
            "resident working set"
        ),
    }


def c7_derivation_report() -> dict:
    """C7: the allowance is a working-set budget derived from measurement."""
    pricing = pricing_rates()
    m5_path = REPO_ROOT / "docs" / "evidence" / "14015-m5-miss-rate" / "measurement.json"
    arm_path = REPO_ROOT / "docs" / "evidence" / "13989-eviction-arming" / "measurement.json"
    m2_path = REPO_ROOT / "docs" / "evidence" / "12186-m2-windowed-quality" / "measurement.json"
    m5 = json.loads(m5_path.read_text())
    arm = json.loads(arm_path.read_text())
    m2 = json.loads(m2_path.read_text())
    measured_windows = m5.get("windows", {}).get("mb", {})
    artifact_allowances = pricing["tier_graph_allowance_mb"]
    obj = m5.get("labels", {}).get("object", {})
    pt = m5.get("labels", {}).get("point", {})
    arming = {
        "cap_mb": arm.get("cap_mb"),
        "org_sum_mb": arm.get("stages", {}).get("C_units", {}).get("org_sum_mb"),
        "freed_mb": arm.get("stages", {}).get("A_seam_graph_handle", {}).get("freed_mb"),
        "shrunk_from_mb": arm.get("stages", {}).get("A_seam_graph_handle", {}).get("before_mb"),
        "shrunk_to_mb": arm.get("stages", {}).get("A_seam_graph_handle", {}).get("after_mb"),
    }
    m2_solo = {
        "population": "object",
        "complete": m2.get("populations", {}).get("object", {}).get("arms", {}).get("complete", {}).get("recall@3"),
        "windowed_0.50": m2.get("populations", {}).get("object", {}).get("arms", {}).get("tail@0.5", {}).get("recall@3"),
    }
    c7_ok = bool(
        measured_windows
        and all(isinstance(measured_windows.get(t), (int, float))
                and measured_windows[t] > 0 for t in ("solo", "pro", "team"))
        and all(isinstance(artifact_allowances.get(t), (int, float))
                and artifact_allowances[t] > 0 for t in ("solo", "pro", "team"))
        and all(isinstance(v, (int, float)) and v > 0 for v in arming.values())
        and isinstance(m2_solo["complete"], (int, float))
        and isinstance(m2_solo["windowed_0.50"], (int, float))
        and m2_solo["complete"] > m2_solo["windowed_0.50"]
        and all(
            0.95 * measured_windows[t]
            <= artifact_allowances[t]
            <= 1.05 * measured_windows[t]
            for t in ("solo", "pro", "team")
        )
    )
    return {
        "pass": c7_ok,
        "sources": [
            "docs/evidence/14015-m5-miss-rate/measurement.json",
            "docs/evidence/13989-eviction-arming/measurement.json",
            "docs/evidence/12186-m2-windowed-quality/measurement.json",
        ],
        "m5_measured_windows_mb": measured_windows,
        "m5_artifact_generated_at": m5.get("generated_at"),
        "m5_miss_at_150mb": {
            "object": obj.get("windows", {}).get("150", {}),
            "point": pt.get("windows", {}).get("150", {}),
        },
        "m5_largest_tenant_at_10pct_miss_bar_mb": {
            "object": obj.get("largest_tenant_mb", {}),
            "point": pt.get("largest_tenant_mb", {}),
        },
        "arming_fixture": arming,
        "m2_solo_target_recall3": m2_solo,
        "pricing_allowance_mb": artifact_allowances,
        "drift_note": (
            "M5's artifact was generated 2026-12-18 22:34 UTC before Option B "
            "pricing landed at 22:35 UTC, so it records 77/102/615 while "
            "product/pricing.json now publishes owner-confirmed 75/100/600. "
            "The allowance was derived from measured working sets (M5) and not "
            "tightened for margin; the <=3% Option B move is an owner decision."
        ),
    }


def c6_notice_checks() -> dict:
    """C6: the 80%/100% notices — golden copy, vocab guard, gauge, ledger, docs."""
    from tortoise import capacity_notice as cn
    try:
        from tests.fake_control_plane import FakeControlPlane
    except Exception:  # pragma: no cover - tests tree unavailable in a wheel
        FakeControlPlane = None
    fixtures = REPO_ROOT / "tests" / "fixtures"
    forbidden = ("allowance reached", "upgrade your plan", "exact-word", "may miss")
    golden = {}
    vocab_ok = True
    for threshold in cn.THRESHOLDS:
        copy = cn.render(threshold, "Dana")
        subj = (fixtures / f"13998_notice_{threshold}_subject.txt").read_text().strip()
        txt = (fixtures / f"13998_notice_{threshold}.txt").read_text()
        html = (fixtures / f"13998_notice_{threshold}.html").read_text()
        golden[str(threshold)] = {
            "subject_matches": copy.subject == subj,
            "text_matches": copy.text == txt,
            "html_matches": copy.html == html,
            "docs_link_present": cn.STORAGE_DOCS_URL in copy.text
            and cn.STORAGE_DOCS_URL in copy.html,
            "forbidden_absent": all(
                phrase not in (copy.subject + copy.text + copy.html).lower()
                for phrase in forbidden),
        }
        vocab_ok = vocab_ok and all(golden[str(threshold)].values())
    docs_page = REPO_ROOT / "website" / "docs.html"
    docs_page_ok = docs_page.is_file() and 'id="storage"' in docs_page.read_text(
        encoding="utf-8")
    docs_public_url = cn.STORAGE_DOCS_URL == "https://premiselabs.co/tortoise/docs#storage"

    # Scripted two-week run: one send per threshold across repeated passes.
    two_week = {"simulated_days": 14, "passes": 0, "sends_80": 0, "sends_100": 0}
    gauge_fail_sends = 0
    if FakeControlPlane is not None:
        org = "org_cap13990_c6"
        row = {"id": org, "name": "Capstone", "tier": "solo",
               "email": "dana@example.test", "storage_notice_pct": None}
        cp = FakeControlPlane({"organizations": [dict(row)]})
        limits = {"org_id": org, "tier": "solo", "max_points": None,
                  "max_graph_storage_mb": 100}

        class _R:
            def __init__(self, used):
                self.used = used
                self.estimated = True

        sends = []

        async def _send(copy):
            sends.append(copy)
            return {"status": "sent", "message_id": f"m{len(sends)}"}

        def _pass(used):
            with patch("tortoise.quota.resolve_org_limits", lambda _o: limits), \
                 patch("tortoise.allowance_gate.read_dimension",
                       lambda d, o, **_kw: _R(used)):
                return asyncio.run(cn.sweep_pass(
                    cp=cp, send=_send,
                    enumerate_orgs=lambda limit=None: [dict(cp.tables["organizations"][0])]))

        for day in range(14):
            two_week["passes"] += 1
            used = 81.0 if day < 7 else 101.0
            # The control-plane row keeps its mark in the fake; re-read each day.
            _pass(used)
        two_week["sends_80"] = sum(1 for c in sends if c.subject.startswith("Your search layer is at 80%"))
        two_week["sends_100"] = sum(1 for c in sends if c.subject.startswith("Your search layer is at 100%"))
        # Fail-closed: a gauge read that cannot be answered sends nothing.
        cp2 = FakeControlPlane({"organizations": [dict(row)]})
        sends_before = len(sends)
        with patch("tortoise.quota.resolve_org_limits", lambda _o: limits), \
             patch("tortoise.allowance_gate.read_dimension",
                   lambda d, o, **_kw: None):
            asyncio.run(cn.sweep_pass(
                cp=cp2, send=_send,
                enumerate_orgs=lambda limit=None: [dict(cp2.tables["organizations"][0])]))
        gauge_fail_sends = len(sends) - sends_before

    ok = bool(
        vocab_ok and docs_page_ok and docs_public_url and gauge_fail_sends == 0
        and two_week["sends_80"] == 1 and two_week["sends_100"] == 1
    )
    return {
        "pass": ok,
        "golden": golden,
        "vocabulary_guard_passed": vocab_ok,
        "public_docs_page": {
            "file": "website/docs.html",
            "storage_anchor_present": docs_page_ok,
            "url": cn.STORAGE_DOCS_URL,
            "url_is_zero_hop_canonical": docs_public_url,
        },
        "scripted_two_week": two_week,
        "gauge_unreadable_sends": gauge_fail_sends,
        "source_of_gauge": "quota.resolve_org_limits + allowance_gate.read_dimension",
        "fail_closed_when_gauge_unreadable": gauge_fail_sends == 0,
    }


def c8_per_graph_allowance_check() -> dict:
    """C8: two different allowances resolve for two graphs of ONE account.

    This proves the allowance seam is not precluded from per-graph configuration:
    the gate consumes a per-call limits dict, so a builder-configurable resolver
    can emit a different ``max_graph_storage_mb`` for each graph while the
    published price artifact stays account-scoped (#11758).
    """
    from tortoise.allowance_gate import MeterReading, enforce_allowances
    from tortoise.quota import QuotaExceededError

    org = "org_cap13990_c8"
    overrides = {"graph-a": 2, "graph-b": 5}

    def resolve_for_graph(graph_id: str) -> dict:
        return {"org_id": org, "tier": "solo", "max_points": None,
                "max_api_keys": None, "max_sessions": None,
                "max_users": None, "max_graphs": None,
                "max_graph_storage_mb": overrides[graph_id]}

    def meter(used):
        return lambda _org: MeterReading(
            used=used, measured_at=datetime.now(UTC).isoformat(),
            estimated=True, note="capstone c8 fixture")

    limits_a = resolve_for_graph("graph-a")
    limits_b = resolve_for_graph("graph-b")
    admitted_a = admitted_b = refused_a = refused_b = False
    try:
        enforce_allowances(limits_a, resource="points",
                           meters={"graph_storage": meter(1.0)})
        admitted_a = True
    except QuotaExceededError:
        admitted_a = False
    try:
        enforce_allowances(limits_b, resource="points",
                           meters={"graph_storage": meter(3.0)})
        admitted_b = True
    except QuotaExceededError:
        admitted_b = False
    try:
        enforce_allowances(limits_a, resource="points",
                           meters={"graph_storage": meter(3.5)})
    except QuotaExceededError:
        refused_a = True
    try:
        enforce_allowances(limits_b, resource="points",
                           meters={"graph_storage": meter(3.5)})
    except QuotaExceededError:
        refused_b = True
    return {
        "pass": bool(
            limits_a["max_graph_storage_mb"] != limits_b["max_graph_storage_mb"]
            and admitted_a and admitted_b and refused_a and not refused_b
        ),
        "org_id": org,
        "graph_allowances_mb": dict(overrides),
        "resolved_differ": limits_a["max_graph_storage_mb"] != limits_b["max_graph_storage_mb"],
        "admitted_under_each": {"graph-a": admitted_a, "graph-b": admitted_b},
        "refused_over_graph_a_allowance": refused_a,
        "graph_b_not_refused_by_graph_a_allowance": not refused_b,
        "pricing_scope_remains": "account (#11758); per-graph config is a builder seam, not a price unit",
    }


def c9_static_contract_checks() -> dict:
    """C9 static half: shipped identifier tokenisation + BM25 evidence bound."""
    from tortoise import record_lexical as rl
    from tortoise.sparse import or_query_terms, underscore_run_terms
    fixtures = (
        ("ERR-4032", "ERR-4032"),
        ("INV-2024-0091", "INV-2024-0091"),
        ("abc_def", "abc_def"),
        ("test_7949_capstone_verdict_check", "test_7949_capstone_verdict_check"),
        ("ERR-4032 retry", "ERR-4032"),
    )
    scope = SimpleNamespace(org_id="org_c9", graph_id="g_c9")
    carried = []
    for stored, query in fixtures:
        stmt = rl.text_statement("point", scope, query, 5)
        _sql, params = stmt or ("", ())
        terms, _ = or_query_terms(query)
        carried.append({
            "stored": stored,
            "query": query,
            "statement_bound": query in params and all(t in params for t in terms),
            "underscore_preserved": (
                stored in underscore_run_terms(query) if "_" in stored else None),
        })
    # M3 artifact (measured primary numbers, not prose grep): swapping
    # TF-IDF -> BM25 at constant terms moved recall@3 by +1.33 pts (p=0.34375,
    # within the ±1.33 pt bound), while identifier tokenisation recovered +25 pts.
    m3_path = (REPO_ROOT / "docs" / "research" / "2026-11-13-12298-m3-fts-leg"
               / "artifact.json")
    m3 = json.loads(m3_path.read_text(encoding="utf-8")) if m3_path.is_file() else {}
    comps = m3.get("comparisons", {})
    bm25_cmp = comps.get("falkordb_tfidf__vs__postgres_bm25/tokens", {}).get("k3", {})
    token_cmp = comps.get("falkordb_tfidf__vs__falkordb_tfidf__tokens_fixed", {}).get("k3", {})
    bm25_delta = bm25_cmp.get("delta_pts")
    bm25_p = bm25_cmp.get("mcnemar_p_two_sided")
    token_win = token_cmp.get("delta_pts")
    bm25_bound_ok = (
        isinstance(bm25_delta, (int, float))
        and abs(float(bm25_delta)) <= 1.33
    )
    return {
        "pass": all(row["statement_bound"] for row in carried)
        and all(row["underscore_preserved"] is not False for row in carried)
        and bm25_bound_ok and token_win == 25.0,
        "identifier_fixture": carried,
        "bm25_artifact": "docs/research/2026-11-13-12298-m3-fts-leg/artifact.json",
        "bm25_shipped_recall_at_3": bm25_cmp.get("a_recall"),
        "bm25_postgres_recall_at_3": bm25_cmp.get("b_recall"),
        "bm25_constant_terms_delta_pt": bm25_delta,
        "bm25_mcnemar_p_two_sided": bm25_p,
        "bm25_bound_pt": 1.33,
        "bm25_within_bound_from_artifact": bm25_bound_ok,
        "tokenisation_win_pt": token_win,
    }


def compose_partiality_response(
    query: str, *,
    results: dict,
    keyword_response: dict,
    keyword_trace: list[dict] | None,
    connectivity_response: dict,
) -> dict:
    """Assemble one response from the PRODUCT's two partiality declarations.

    The keyword leg's declaration is the actual read-status/residency/leg-trace
    returned by ``sdk._tortoise_fts_query``; the connectivity leg's declaration
    is the actual ``sdk._get_confidence`` EP-boundary response. The ``partial``
    booleans are derived from those responses, never passed in by a caller.
    """
    from tortoise.residency import EP_BOUNDARY_DEGRADATIONS, RESIDENCY_NOT_HOT

    keyword_partial = bool(
        keyword_response.get("residency") == RESIDENCY_NOT_HOT
        and keyword_response.get("status") == "degraded"
        and any(
            e.get("leg") == "fts" and e.get("reason") == "empty_results"
            for e in (keyword_trace or ())
        )
    )
    connectivity_partial = bool(
        connectivity_response.get("degraded") in EP_BOUNDARY_DEGRADATIONS
    )
    return {
        "query": query,
        "results": results,
        "partiality": {
            "keyword": {
                "partial": keyword_partial,
                "leg": "keyword/fts",
                "response": dict(keyword_response),
                "leg_trace": list(keyword_trace or ()),
            },
            "connectivity": {
                "partial": connectivity_partial,
                "leg": "ep-confidence",
                "response": dict(connectivity_response),
            },
        },
        "declared_partial": bool(keyword_partial or connectivity_partial),
    }


def build_verdict_table(criteria: dict[str, dict]) -> list[dict]:
    rows = []
    for name in sorted(criteria, key=lambda c: int(c[1:])):
        item = criteria[name]
        rows.append({
            "criterion": name,
            "solo": item.get("solo", {}).get("status", "n/a"),
            "team": item.get("team", {}).get("status", "n/a"),
            "note": item.get("note", ""),
        })
    return rows


# ════════════════════════════════════════════════════════════════════════════
# Live throwaway-store harness
# ════════════════════════════════════════════════════════════════════════════


def _docker_available() -> bool:
    try:
        out = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True, text=True, timeout=10)
        return out.returncode == 0
    except Exception:
        return False


def _free_published_port(container: str, container_port: int) -> int:
    out = subprocess.run(["docker", "port", container, f"{container_port}/tcp"],
                         capture_output=True, text=True, check=True)
    line = out.stdout.strip().splitlines()[0]
    return int(line.rsplit(":", 1)[1])


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_throwaway_uri(uri: str, kind: str) -> str:
    parsed = urlsplit(uri)
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"invalid {kind} URI port: {exc}") from exc
    if not parsed.scheme or host not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"refusing non-loopback {kind} URI: host={host!r} "
            "(capstone requires throwaway loopback stores)"
        )
    if kind == "FalkorDB" and port == 16379:
        raise RuntimeError(
            "refusing canonical FalkorDB port 16379 for throwaway capstone"
        )
    return uri


def is_safe_throwaway_uri(uri: str | None, kind: str) -> bool:
    if not uri:
        return False
    try:
        _validate_throwaway_uri(uri, kind)
        return True
    except (RuntimeError, ValueError):
        return False


class _ThrowawayStores:
    """Own (or reuse) a throwaway FalkorDB + Postgres; never production."""

    def __init__(self, *, keep: bool = False):
        self.keep = keep
        self.started: list[str] = []
        raw_db_uri = os.environ.get("TORTOISE_CAPSTONE_DB_URI") or None
        raw_pg_dsn = os.environ.get("TORTOISE_CAPSTONE_RECORD_DSN") or None
        self.db_uri = (
            _validate_throwaway_uri(raw_db_uri, "FalkorDB")
            if raw_db_uri else None
        )
        self.record_owner_dsn = (
            _validate_throwaway_uri(raw_pg_dsn, "Postgres")
            if raw_pg_dsn else None
        )
        self.graph_container: str | None = None
        self.pg_container: str | None = None
        self.pg_db = "cap13990"
        self._owner_conn = None
        self.app_dsn: str | None = None

    def start(self) -> None:
        if not _docker_available() and not (self.db_uri and self.record_owner_dsn):
            raise RuntimeError(
                "no Docker and no TORTOISE_CAPSTONE_DB_URI / "
                "TORTOISE_CAPSTONE_RECORD_DSN — cannot stand up a throwaway pair")
        token = secrets.token_hex(4)
        if not self.db_uri:
            image = FALKOR_IMAGE
            insp = subprocess.run(["docker", "image", "inspect", image],
                                  capture_output=True)
            if insp.returncode != 0:
                raise RuntimeError(f"FalkorDB image {image} not present locally")
            name = f"cap13990-fdb-{token}"
            subprocess.run([
                "docker", "run", "-d", "--rm", "--name", name,
                "-p", "127.0.0.1::6379",
                "-e", "FALKORDB_ARGS=THREAD_COUNT 8 TIMEOUT_MAX 30000",
                image,
            ], check=True, capture_output=True, text=True)
            self.started.append(name)
            self.graph_container = name
            port = _free_published_port(name, 6379)
            self.db_uri = f"docker://:@127.0.0.1:{port}/test_cap13990_{token}"
        if not self.record_owner_dsn:
            image = POSTGRES_IMAGE
            insp = subprocess.run(["docker", "image", "inspect", image],
                                  capture_output=True)
            if insp.returncode != 0:
                raise RuntimeError(f"Postgres image {image} not present locally")
            pw = secrets.token_hex(12)
            name = f"cap13990-pg-{token}"
            subprocess.run([
                "docker", "run", "-d", "--rm", "--name", name,
                "-e", f"POSTGRES_PASSWORD={pw}",
                "-e", f"POSTGRES_DB={self.pg_db}",
                "-p", "127.0.0.1::5432",
                image,
            ], check=True, capture_output=True, text=True)
            self.started.append(name)
            self.pg_container = name
            for _ in range(120):
                probe = subprocess.run(
                    ["docker", "exec", name, "pg_isready", "-U", "postgres",
                     "-d", self.pg_db],
                    capture_output=True)
                if probe.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("throwaway Postgres did not become ready")
            port = _free_published_port(name, 5432)
            self.record_owner_dsn = (
                f"postgresql://postgres:{pw}@127.0.0.1:{port}/{self.pg_db}")
        os.environ["TORTOISE_DB_URI"] = self.db_uri
        self._ensure_schema()

    def _load_9078(self):
        path = REPO_ROOT / "tests" / "test_9078_record_written_by_production_path.py"
        spec = importlib.util.spec_from_file_location("_cap13990_9078", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _ensure_schema(self) -> None:
        import psycopg2

        helper = self._load_9078()
        self.app_dsn = helper._app_role_dsn(self.record_owner_dsn)
        conn = psycopg2.connect(self.record_owner_dsn)
        conn.autocommit = True
        try:
            helper._ensure_record_schema(conn)
        finally:
            conn.close()
        os.environ["TORTOISE_RECORD_DSN"] = self.app_dsn

    def owner_conn(self):
        if self._owner_conn is None:
            import psycopg2

            conn = psycopg2.connect(self.record_owner_dsn)
            conn.autocommit = True
            self._owner_conn = conn
        return self._owner_conn

    def create_tenant(self, label: str, index: int) -> dict:
        token = secrets.token_hex(4)
        org_id = f"cap13990org{token}{index}"
        graph_id = "g_" + secrets.token_hex(8)
        graph_name = f"org_{org_id}"
        conn = self.owner_conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO public.organizations (id, name, graph_name) "
            "VALUES (%s, %s, %s)",
            (org_id, f"capstone-{label}", graph_name))
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name, namespace) "
            "VALUES (%s, %s, %s, %s)",
            (graph_id, org_id, graph_name, graph_name))
        cur.close()
        return {"org_id": org_id, "graph_id": graph_id,
                "graph_name": graph_name, "label": label}

    def close(self) -> None:
        if self._owner_conn is not None:
            with contextlib.suppress(Exception):
                self._owner_conn.close()
            self._owner_conn = None
        if not self.keep:
            for name in reversed(self.started):
                with contextlib.suppress(Exception):
                    subprocess.run(["docker", "rm", "-f", name],
                                   capture_output=True, timeout=60)
        self.started.clear()


class _CapstoneEnv:
    """Per-scenario env + control-plane seam patch (restored on exit)."""

    ENV_KEYS = (
        "TORTOISE_DB_URI", "TORTOISE_RECORD_DSN", "TORTOISE_USAGE_SIGNAL",
        "TORTOISE_USAGE_SIGNAL_PATH", "TORTOISE_PROJECTION_EVICTION_ARMED",
        "TORTOISE_LIVE_GRAPH_METER", "TORTOISE_EVICTION_COOLDOWN_S",
        "TORTOISE_CACHE_REHYDRATE", "TORTOISE_RESIDENCY",
        "TORTOISE_RECORD_TEXT_LEG", "TORTOISE_GRAPH_FULLTEXT_INDEX",
        "TORTOISE_EMBEDDER_WARMUP", "TORTOISE_PROJECTION_EVICTION_ALLOW_UNOBSERVED",
        "TORTOISE_RECORD_LEXICAL_ENGINE", "TORTOISE_REHYDRATE_MAX_NEIGHBORS",
        "TORTOISE_REHYDRATE_MIN_TOUCHES", "TORTOISE_REHYDRATE_MAX_TOUCHES",
        "TORTOISE_PIN_MAX_NODES", "TORTOISE_PIN_MAX_DEGREE",
        # #17485: the write-admission window would hold the scenario corpus
        # (written through the SDK doors) out of the sweep for 1800 s; the
        # capstone measures eviction, so the window is disabled here.
        "TORTOISE_PROJECTION_WRITE_GRACE_S",
    )

    def __init__(self, stores: _ThrowawayStores, tenant: dict, tmp: Path,
                 *, rehydrate: bool = True, record_text_leg: bool = True,
                 graph_fts: bool = False, allow_unobserved: bool = False):
        self.stores = stores
        self.tenant = tenant
        self.tmp = tmp
        self.usage_path = tmp / f"usage-{tenant['graph_id']}.jsonl"
        self.journal_path = tmp / f"journal-{tenant['graph_id']}.jsonl"
        self.values = {
            "TORTOISE_DB_URI": stores.db_uri,
            "TORTOISE_RECORD_DSN": stores.app_dsn,
            "TORTOISE_USAGE_SIGNAL": "1",
            "TORTOISE_USAGE_SIGNAL_PATH": str(self.usage_path),
            "TORTOISE_PROJECTION_EVICTION_ARMED": "1",
            "TORTOISE_LIVE_GRAPH_METER": "1",
            "TORTOISE_EVICTION_COOLDOWN_S": "0",
            "TORTOISE_CACHE_REHYDRATE": "1" if rehydrate else "0",
            "TORTOISE_RESIDENCY": "1",
            "TORTOISE_RECORD_TEXT_LEG": "1" if record_text_leg else "0",
            "TORTOISE_GRAPH_FULLTEXT_INDEX": "1" if graph_fts else "0",
            "TORTOISE_EMBEDDER_WARMUP": "0",
            "TORTOISE_PROJECTION_EVICTION_ALLOW_UNOBSERVED":
                "1" if allow_unobserved else "0",
            "TORTOISE_PIN_MAX_NODES": "4096",
            "TORTOISE_PROJECTION_WRITE_GRACE_S": "0",
        }
        self._saved_env: dict[str, str | None] = {}
        self._saved_patches: list[tuple[object, str, object]] = []
        self._embed_patch = None

    def __enter__(self):
        for key in self.ENV_KEYS:
            self._saved_env[key] = os.environ.get(key)
        os.environ.update(self.values)
        # Control-plane enumeration is stubbed, and the embedder is pinned off
        # (mirroring `force_sparse_tfidf`) so hosts with cached weights stay on
        # the harness's declared keyword-only contract instead of invoking the
        # record pgvector dense leg during C2/C5 counter-tests.
        from tortoise import backup_sweep, graph_storage
        from tortoise.embeddings import EmbeddingModel

        self._embed_patch = patch.object(
            EmbeddingModel,
            "get",
            classmethod(lambda cls, load_timeout=None: None),
        )
        self._embed_patch.start()

        tenant = self.tenant
        row = [{"graph_id": tenant["graph_id"], "kind": "default",
                "namespace": tenant["graph_name"],
                "graph_name": tenant["graph_name"]}]
        self._patch(backup_sweep, "_sweep_graph_list",
                    lambda source, org_id, **_kw: list(row)
                    if org_id == tenant["org_id"] else [])
        self._patch(graph_storage, "_live_storage_source",
                    lambda sdk: object())
        return self

    def _patch(self, obj, attr, value):
        self._saved_patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def __exit__(self, exc_type, exc, tb):
        for obj, attr, old in reversed(self._saved_patches):
            setattr(obj, attr, old)
        self._saved_patches.clear()
        if self._embed_patch is not None:
            self._embed_patch.stop()
            self._embed_patch = None
        for key, old in self._saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        return False

    def make_sdk(self, *, record: bool = True):
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(
            event_log_path=str(self.journal_path) if record else None,
            graph_name=self.tenant["graph_name"],
        )
        if record:
            sdk._bind_record_tenant(self.tenant["org_id"], self.tenant["graph_id"])
        sdk._get_proj()
        return sdk

    def limits(self, allowance_mb: float) -> dict:
        return {
            "org_id": self.tenant["org_id"],
            "tier": self.tenant["label"],
            "max_points": None,
            "max_api_keys": None,
            "max_sessions": None,
            "max_users": None,
            "max_graphs": None,
            "max_graph_storage_mb": float(allowance_mb),
        }


def _graph_mem_mb(sdk) -> float:
    from tortoise.graph_storage import measure_projection_storage
    proj = sdk._get_proj()
    reading = measure_projection_storage(proj)
    if not reading.ok:
        raise RuntimeError(f"GRAPH.MEMORY USAGE failed: {reading.error}")
    return float(reading.total_mb)


def _graph_node_count(sdk, label: str = "Point") -> int:
    rows = sdk._get_proj().g.query(
        f"MATCH (n:{label}) RETURN count(n)").result_set
    return int(rows[0][0]) if rows and rows[0] else 0


def _record_count(stores: _ThrowawayStores, org_id: str, graph_id: str,
                  table: str = "point") -> int:
    cur = stores.owner_conn().cursor()
    cur.execute(
        f"SELECT count(*) FROM public.{table} WHERE org_id=%s AND graph_id=%s",
        (org_id, graph_id))
    n = int(cur.fetchone()[0])
    cur.close()
    return n


def _record_text_bytes(stores: _ThrowawayStores, org_id: str, graph_id: str) -> int:
    cur = stores.owner_conn().cursor()
    cur.execute(
        "SELECT coalesce(sum(octet_length(content)), 0) FROM public.point "
        "WHERE org_id=%s AND graph_id=%s", (org_id, graph_id))
    n = int(cur.fetchone()[0] or 0)
    cur.close()
    return n


def _record_relation_count(stores: _ThrowawayStores, org_id: str,
                           graph_id: str) -> int:
    cur = stores.owner_conn().cursor()
    cur.execute(
        "SELECT count(*) FROM public.relation WHERE org_id=%s AND graph_id=%s",
        (org_id, graph_id))
    n = int(cur.fetchone()[0] or 0)
    cur.close()
    return n


def _resident_ids(sdk, label: str = "Point") -> set[str]:
    rows = sdk._get_proj().g.query(
        f"MATCH (n:{label}) RETURN collect(n.id)").result_set
    vals = rows[0][0] if rows and rows[0] else []
    return {str(v) for v in vals if v is not None}


def _record_node_props(stores: _ThrowawayStores, org_id: str, graph_id: str,
                       label: str, key: str) -> dict | None:
    from tortoise import record_serve

    conn = record_serve.open_record()
    try:
        return record_serve.read_node(
            conn, org_id=org_id, graph_id=graph_id, label=label, key=key)
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _seed_serve(env: _CapstoneEnv, label: str, key: str,
                at: str | None = None) -> None:
    from tortoise import usage_signal

    usage_signal.record_serves(
        label, [{"id": key}], at=at, path=env.usage_path,
        tenant_id=env.tenant["org_id"])


# ════════════════════════════════════════════════════════════════════════════
# Criteria scenarios
# ════════════════════════════════════════════════════════════════════════════


def _corpus_filler(index: int, size: int, token: str) -> str:
    """Deterministic filler with one unique identifier token at the front."""
    prefix = f"{token}_{index:05d} "
    pad = "x" * max(0, size - len(prefix))
    return prefix + pad


def run_c1_c2(stores: _ThrowawayStores, tier: str, allowance_mb: float,
              tmp: Path, index: int) -> dict:
    """C1 + C2 on one tier leg, through the real write/gate/eviction doors."""
    from tortoise import graph_storage as _gs
    from tortoise import record_restore
    from tortoise.cache_projection import RecordNode, RecordView
    from tortoise.projection import FalkorProjection
    from tortoise.quota import QuotaExceededError, enforce_org_limit

    allowance_bytes = round(allowance_mb * 1_000_000)
    corpus_target = 10 * allowance_bytes
    n_nodes = 1 + (corpus_target + CORPUS_NODE_CONTENT_BYTES - 1) // CORPUS_NODE_CONTENT_BYTES
    tenant = stores.create_tenant(f"c1c2-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp) as env:
        sdk = env.make_sdk()
        limits = env.limits(allowance_mb)
        ids: list[str] = []
        refusals = 0
        refusal_errors: list[str] = []
        max_resident_mb = 0.0
        # One served seed makes the sanctioned usage signal orderable (a real
        # search serve would do the same; the corpus itself is never served).
        seed_id = f"p_cap13990_{tier}_seed"
        sdk._create_point(
            "statement", "capstone seed claim for usage ordering",
            id=seed_id, dedup=False)
        ids.append(seed_id)
        _seed_serve(env, "Point", seed_id)
        for i in range(1, n_nodes):
            pid = f"p_cap13990_{tier}_{i:05d}"
            try:
                _gs.invalidate_live_storage_cache(tenant["org_id"])
                enforce_org_limit(limits, "points", sdk=sdk)
            except QuotaExceededError as exc:
                refusals += 1
                refusal_errors.append(str(exc)[:200])
                continue
            sdk._create_point(
                "statement",
                _corpus_filler(i, CORPUS_NODE_CONTENT_BYTES,
                               f"capcorpus{tier}"),
                id=pid, dedup=False)
            ids.append(pid)
            if i % 10 == 0:
                max_resident_mb = max(max_resident_mb, _graph_mem_mb(sdk))
        max_resident_mb = max(max_resident_mb, _graph_mem_mb(sdk))
        final_resident_mb = _graph_mem_mb(sdk)
        record_rows = _record_count(stores, tenant["org_id"], tenant["graph_id"])
        record_bytes = _record_text_bytes(stores, tenant["org_id"], tenant["graph_id"])
        resident_ids = _resident_ids(sdk)
        evicted_ids = sorted(set(ids) - resident_ids)
        cur = stores.owner_conn().cursor()
        cur.execute(
            "SELECT coalesce(sum(octet_length(content)),0) FROM public.point "
            "WHERE org_id=%s AND graph_id=%s AND node_key = ANY(%s)",
            (tenant["org_id"], tenant["graph_id"], list(resident_ids)))
        resident_text_bytes = int(cur.fetchone()[0] or 0)
        cur.close()
        # Sample restore: read real record rows for evicted ids and run the
        # shipped record-restore over that sampled View into a fresh test graph.
        sample = evicted_ids[:5]
        nodes = []
        for pid in sample:
            props = _record_node_props(
                stores, tenant["org_id"], tenant["graph_id"], "Point", pid)
            if props is not None:
                nodes.append(RecordNode(label="Point", key=pid, props=dict(props)))
        restore_graph = f"test_cap13990_restore_{tier}_{index}"
        restored_ids: list[str] = []
        restore_error = None
        if nodes:
            proj = FalkorProjection.from_uri(
                stores.db_uri, graph_name=restore_graph)
            try:
                outcome = record_restore.restore_from_record_view(
                    RecordView(nodes=tuple(nodes)),
                    org_id=tenant["org_id"], graph_id=tenant["graph_id"],
                    cache_graph=restore_graph, project=proj)
                restored_ids = sorted(_resident_ids_from_proj(proj))
                restore_written = outcome.nodes_written
            except Exception as exc:
                restore_error = f"{type(exc).__name__}: {exc}"
                restore_written = 0
            finally:
                with contextlib.suppress(Exception):
                    proj.close()
        else:
            restore_written = 0

        # ── C2 recall floor: 2x configured window so ~50% of points are evicted.
        recall = _run_recall_floor(
            stores, tier, allowance_mb, tmp, index, env, limits)
        sdk.close()

    tier_allowance_mb = pricing_rates()["tier_graph_allowance_mb"][tier]
    c1_ok = (refusals == 0 and record_rows >= len(ids)
             and len(ids) >= 4)
    c2_bound_ok = max_resident_mb <= allowance_mb * 1.5
    c2_band_ok = max_resident_mb <= C2_WORKING_SET_BAND_MB
    c2_tier_ok = max_resident_mb <= tier_allowance_mb
    c2_record_ok = record_rows == len(ids)
    c2_evicted_ok = len(evicted_ids) > 0
    restored_ids_set = set(restored_ids)
    c2_restore_ok = bool(
        sample
        and len(nodes) == len(sample)
        and restore_written == len(sample)
        and not restore_error
        and set(sample) <= restored_ids_set
    )
    return {
        "C1": {
            "pass": bool(c1_ok),
            "refusal_count": refusals,
            "refusal_errors": refusal_errors,
            "corpus_nodes_written": len(ids),
            "corpus_text_bytes_target": corpus_target,
            "corpus_text_bytes_measured": record_bytes,
            "record_row_count": record_rows,
            "configured_allowance_mb": allowance_mb,
            "tier_allowance_mb": tier_allowance_mb,
            "tier_scale_executed": bool(allowance_mb >= tier_allowance_mb),
            "corpus_x_configured_allowance": round(
                record_bytes / allowance_bytes, 2) if allowance_bytes else None,
        },
        "C2": {
            "pass": bool(c2_bound_ok and c2_band_ok and c2_tier_ok
                         and c2_record_ok and c2_evicted_ok and c2_restore_ok
                         and recall["pass"]),
            "max_resident_graph_mb": max_resident_mb,
            "final_resident_graph_mb": final_resident_mb,
            "allowance_mb_configured": allowance_mb,
            "tier_allowance_mb": tier_allowance_mb,
            "working_set_band_mb": C2_WORKING_SET_BAND_MB,
            "within_153mb_band": c2_band_ok,
            "within_tier_allowance": c2_tier_ok,
            "record_rows": record_rows,
            "corpus_nodes": len(ids),
            "corpus_text_bytes": record_bytes,
            "resident_text_bytes": resident_text_bytes,
            "record_holds_100pct": c2_record_ok,
            "evicted_count": len(evicted_ids),
            "sampled_evicted_ids": sample,
            "record_restore": {
                "nodes_requested": len(nodes),
                "nodes_written": restore_written,
                "restored_ids": restored_ids,
                "error": restore_error,
                "returns_evicted_ids": bool(sample) and set(sample) <= set(restored_ids),
            },
            "recall_floor": recall,
            "fault_in_path": recall.get("fault_in_path"),
        },
    }


def _resident_ids_from_proj(proj) -> set[str]:
    rows = proj.g.query("MATCH (n:Point) RETURN collect(n.id)").result_set
    vals = rows[0][0] if rows and rows[0] else []
    return {str(v) for v in vals if v is not None}


def _run_recall_floor(stores: _ThrowawayStores, tier: str, allowance_mb: float,
                      tmp: Path, index: int, parent_env: _CapstoneEnv,
                      limits: dict) -> dict:
    """C2 recall@3 on the same population/query set: complete vs windowed.

    Fault-in ON = shipped Postgres record lexical leg (#14000/#15597).
    Fault-in OFF = graph fulltext only (declared counter-test).
    """
    from tortoise import graph_storage as _gs
    from tortoise.quota import enforce_org_limit

    n = max(20, int((2 * allowance_mb * 1_000_000) // RECALL_NODE_CONTENT_BYTES))
    query_ids = [f"p_caprec{tier}_{i:03d}" for i in range(n)]
    # One unique alphabetic token per point, no shared prefix: the OR-union
    # tokeniser would otherwise match every row on the shared prefix and make
    # the record leg `ts_rank_cd` the whole corpus per query (a >500 ms read).
    query_tokens = [f"caprecall{tier}alpha{i:03d}" for i in range(n)]

    # Complete-graph arm (no eviction, graph index on, record text leg off).
    comp_tenant = stores.create_tenant(f"recall-complete-{tier}", index + 100)
    with _CapstoneEnv(stores, comp_tenant, tmp, record_text_leg=False,
                      graph_fts=True) as cenv:
        csdk = cenv.make_sdk(record=False)
        for i, pid in enumerate(query_ids):
            tok = query_tokens[i]
            body = tok + " " + "x" * max(0, RECALL_NODE_CONTENT_BYTES - len(tok) - 1)
            csdk._create_point("statement", body, id=pid, dedup=False)
        _wait_graph_index(csdk, n)
        complete_hits = _recall_hits(csdk, query_ids, query_tokens)
        csdk.close()

    # Windowed arm: write through the gate with eviction active at the configured
    # allowance; population is 2x allowance so roughly half is evicted.
    win_tenant = stores.create_tenant(f"recall-window-{tier}", index + 200)
    with _CapstoneEnv(stores, win_tenant, tmp, record_text_leg=True,
                      graph_fts=True) as wenv:
        wsdk = wenv.make_sdk()
        wlimits = wenv.limits(allowance_mb)
        seed = f"p_caprec_{tier}_seed"
        wsdk._create_point("statement", "recall window seed", id=seed,
                           dedup=False)
        _seed_serve(wenv, "Point", seed)
        for i, pid in enumerate(query_ids):
            _gs.invalidate_live_storage_cache(win_tenant["org_id"])
            enforce_org_limit(wlimits, "points", sdk=wsdk)
            tok = query_tokens[i]
            body = tok + " " + "x" * max(0, RECALL_NODE_CONTENT_BYTES - len(tok) - 1)
            wsdk._create_point("statement", body, id=pid, dedup=False)
        resident = _resident_ids(wsdk)
        resident_query = [pid for pid in query_ids if pid in resident]
        evicted_query = [pid for pid in query_ids if pid not in resident]
        _wait_graph_index(wsdk, max(1, len(resident)))
        # Fault-in ON: shipped record lexical leg answers first. The graph
        # index stays built, but placement is back to the shipped default
        # (record reader armed -> graph index retired) so the record leg runs
        # inline rather than in the graph-reserve worker.
        os.environ["TORTOISE_GRAPH_FULLTEXT_INDEX"] = "0"
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "1"
        fault_in_hits = _recall_hits(wsdk, query_ids, query_tokens)
        resident_after_fault_in = _resident_ids(wsdk)
        # Counter-test: disable the record text leg; graph only.
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "0"
        graph_only_hits = _recall_hits(wsdk, query_ids, query_tokens)
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "1"
        os.environ["TORTOISE_GRAPH_FULLTEXT_INDEX"] = "1"
        wsdk.close()

    def _rate(hits):
        return round(sum(1 for ok in hits.values() if ok) / len(query_ids) * 100.0, 2)

    complete_rate = _rate(complete_hits)
    fault_in_rate = _rate(fault_in_hits)
    graph_only_rate = _rate(graph_only_hits)
    evicted_found_graph_only = sum(
        1 for pid in evicted_query if graph_only_hits.get(pid))
    resident_share = len(resident_query) / len(query_ids) * 100.0
    margin_ok = abs(complete_rate - fault_in_rate) <= C2_RECALL_MARGIN_PP
    counter_reproduced = (
        evicted_found_graph_only == 0
        and abs(graph_only_rate - resident_share) <= 10.0
        and fault_in_rate - graph_only_rate >= 15.0
    )
    recall_no_hydration = (
        len(resident_after_fault_in & set(query_ids))
        <= len(resident_query))
    return {
        "pass": bool(margin_ok and counter_reproduced and fault_in_rate >= 80.0
                     and recall_no_hydration),
        "population": n,
        "query_set": n,
        "recall_at_3_complete_pct": complete_rate,
        "recall_at_3_windowed_fault_in_pct": fault_in_rate,
        "recall_at_3_windowed_fault_in_disabled_pct": graph_only_rate,
        "delta_vs_complete_pp": round(fault_in_rate - complete_rate, 2),
        "preregistered_margin_pp": C2_RECALL_MARGIN_PP,
        "within_preregistered_margin": margin_ok,
        "resident_count": len(resident_query),
        "resident_count_after_fault_in": len(
            resident_after_fault_in & set(query_ids)),
        "recall_does_not_hydrate_graph": recall_no_hydration,
        "evicted_count": len(evicted_query),
        "resident_share_pct": round(resident_share, 2),
        "found_deep_of_demoted_when_disabled": evicted_found_graph_only,
        "counter_test_reproduces_degradation": counter_reproduced,
        "fault_in_path": {
            "keyword": "Postgres record lexical leg (#14000/#15597) — appears first; graph fallback only when empty",
            "dense": "not exercised (embedder off / keyword_only) — record pgvector leg is unaffected by eviction by design",
            "hydrate": "hydrate-on-miss also armed (TORTOISE_CACHE_REHYDRATE=1) for traversal/seed misses",
        },
    }


def _wait_graph_index(sdk, expected: int, label: str = "Point",
                      timeout_s: float = 30.0) -> None:
    proj = sdk._get_proj()
    t0 = time.time()
    last = -1
    while time.time() - t0 < timeout_s:
        last = -1
        for row in proj.g.query("CALL db.indexes()").result_set:
            if not row or row[0] != label:
                continue
            stats = next((c for c in row
                          if isinstance(c, dict) and "numDocuments" in c), None)
            if stats:
                last = int(stats["numDocuments"])
            break
        if last >= expected:
            return
        time.sleep(0.2)
    raise RuntimeError(
        f"graph fulltext index for {label} reported {last} of {expected} after "
        f"{timeout_s}s")


def _recall_hits(sdk, ids: list[str], tokens: list[str]) -> dict[str, bool]:
    out = {}
    for pid, query in zip(ids, tokens, strict=True):
        rows = sdk._tortoise_fts_query(
            query, entity_type="point", limit=3,
            _rerank_candidates=False)
        got = [str(r.get("id")) for r in (rows or [])]
        out[pid] = pid in got
    return out


def run_c3_c4(stores: _ThrowawayStores, tier: str, allowance_mb: float,
              tmp: Path, index: int) -> dict:
    """C3 usage-recency + C4 class booster on a real throwaway graph/record."""
    from tortoise import projection_eviction as pe
    from tortoise import usage_signal
    from tortoise.graph_storage import measure_projection_storage

    def _make_node(sdk, node_kind: str, node_id: str, name: str,
                   pad: int = 120_000) -> str:
        if node_kind == "Point":
            sdk._create_point(
                "statement", f"{name} capstone claim " + "y" * pad,
                id=node_id, dedup=False)
            return node_id
        # Pad via props, never the name: `public.object` has a btree index on
        # the name and a 300 KB lexeme exceeds its index row limit (54000),
        # which would leave the Object unprojected in the record and un-evictable.
        blob = "z" * pad
        if node_kind == "Object":
            res = sdk.create_entity(
                "object", name, _server_id=node_id, objectKind="tool",
                padBlob=blob)
            return res["node"]["id"]
        res = sdk.create_entity(
            "subject", name, _server_id=node_id, subjectKind="naturalPerson",
            padBlob=blob)
        return res["node"]["id"]

    def _rank_and_evict(env, sdk, *, served: dict[str, str], batch: int = 1):
        for key, (label, stamp) in served.items():
            _seed_serve(env, label, key, at=stamp)
        reading = usage_signal.refresh(
            path=env.usage_path, tenant=env.tenant["org_id"], force=True)
        ranked = pe.rank_from_usage_signal(
            sdk._get_proj().g, reading, tenant=env.tenant["org_id"])
        probe, close_probe = pe._open_record_probe(
            env.tenant["org_id"], env.tenant["graph_id"])
        try:
            before = measure_projection_storage(sdk._get_proj())
            target = max(0.0, float(before.total_mb) - 1.0)
            rep = pe.make_room(
                sdk._get_proj(), target_mb=target,
                measure=lambda: measure_projection_storage(sdk._get_proj()),
                record_probe=probe.read, before_delete=probe.verify,
                ranked=ranked, tenant=env.tenant["org_id"],
                hot_floor=pe.PRODUCTION_HOT_FLOOR,
                batch=batch, max_passes=1, dry_run=False)
        finally:
            close_probe()
        return ranked, rep

    now = datetime.now(UTC)
    old = (now - timedelta(hours=2)).isoformat()
    # 60 days is outside PRODUCTION_HOT_FLOOR (~42 days), so these keys are
    # evictable under the production floor while `old`/`fresh` stay protected.
    cold = (now - timedelta(days=60)).isoformat()
    fresh = (now - timedelta(hours=1)).isoformat()

    # ── C3 main: A searched old; newer unsearched nodes created after A.
    tenant = stores.create_tenant(f"c3main-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp, allow_unobserved=True) as env:
        sdk = env.make_sdk()
        a_id = _make_node(sdk, "Point", f"p_c3a_{tier}", "A searched old")
        newer = []
        for i in range(12):
            nid = f"p_c3new_{tier}_{i:02d}"
            _make_node(sdk, "Point", nid, f"newer unsearched {i}")
            newer.append(nid)
        ranked, rep = _rank_and_evict(
            env, sdk, served={a_id: ("Point", old)})
        resident = _resident_ids(sdk)
        a_resident = a_id in resident
        newer_deleted = [n for n in newer if n not in resident]
        ranked_main = [{"label": c.label, "node_id": c.key,
                        "score": round(c.score, 4), "heat": round(c.heat, 4),
                        "booster": c.booster} for c in ranked[:10]]
        sdk.close()
    c3_main_ok = a_resident and bool(newer_deleted) and rep.removed >= 1

    # ── C3 counter: older B searched; A created LAST unsearched -> A leaves.
    tenant = stores.create_tenant(f"c3counter-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp, allow_unobserved=True) as env:
        sdk = env.make_sdk()
        b_id = _make_node(sdk, "Point", f"p_aaa_b_{tier}", "B searched older")
        for i in range(8):
            _make_node(sdk, "Point", f"p_mmm_{tier}_{i}", f"cold {i}")
        a_id = _make_node(sdk, "Point", f"p_aaa_a_{tier}", "A created last")
        ranked, rep_c3c = _rank_and_evict(
            env, sdk, served={b_id: ("Point", old)})
        resident_c3c = _resident_ids(sdk)
        sdk.close()
    c3_counter_ok = (b_id in resident_c3c and a_id not in resident_c3c
                     and rep_c3c.removed >= 1)

    # ── C4 equal recency: Point leaves before Object and Subject.
    tenant = stores.create_tenant(f"c4main-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp, allow_unobserved=True) as env:
        sdk = env.make_sdk()
        p_id = _make_node(sdk, "Point", f"p_c4same_{tier}",
                          "Point same recency", pad=600_000)
        o_id = _make_node(sdk, "Object", f"o_c4same_{tier}",
                          "Object same recency", pad=600_000)
        s_id = _make_node(sdk, "Subject", f"s_c4same_{tier}",
                          "Subject same recency", pad=600_000)
        src_res = sdk._create_source(
            f"https://example.test/capstone/{tier}", "web",
            title=f"Source same recency {tier}")
        src_id = src_res["id"]
        ranked, rep_c4 = _rank_and_evict(
            env, sdk, served={
                p_id: ("Point", cold),
                o_id: ("Object", cold),
                s_id: ("Subject", cold),
                src_id: ("Source", cold),
            })
        by_key = {c.key: c for c in ranked}
        point_lower = (by_key[p_id].score < by_key[o_id].score
                       and by_key[p_id].score < by_key[s_id].score
                       and by_key[p_id].score < by_key[src_id].score)
        p_present = p_id in _resident_ids(sdk)
        o_present = o_id in _resident_ids(sdk, "Object")
        s_present = s_id in _resident_ids(sdk, "Subject")
        src_present = src_id in _resident_ids(sdk, "Source")
        scores = [
            {"label": c.label, "node_id": c.key, "score": round(c.score, 5),
             "heat": round(c.heat, 5), "booster": c.booster}
            for c in ranked
        ]
        sdk.close()
    c4_main_ok = (point_lower and not p_present and o_present and s_present
                  and src_present)

    # ── C4 counter: meaningfully more-recent Point beats a cold Object.
    tenant = stores.create_tenant(f"c4counter-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp, allow_unobserved=True) as env:
        sdk = env.make_sdk()
        o_id = _make_node(sdk, "Object", f"o_c4cold_{tier}", "Cold Object",
                          pad=600_000)
        p_id = _make_node(sdk, "Point", f"p_c4fresh_{tier}", "Fresh Point",
                          pad=600_000)
        ranked, rep_c4c = _rank_and_evict(
            env, sdk, served={
                o_id: ("Object", cold),
                p_id: ("Point", fresh),
            })
        by_key = {c.key: c for c in ranked}
        point_beats = by_key[p_id].score > by_key[o_id].score
        p_present_c = p_id in _resident_ids(sdk)
        o_present_c = o_id in _resident_ids(sdk, "Object")
        sdk.close()
    c4_counter_ok = point_beats and p_present_c and not o_present_c

    return {
        "C3": {
            "pass": bool(c3_main_ok and c3_counter_ok),
            "main": {
                "pass": c3_main_ok,
                "A_survived": a_resident,
                "newer_unsearched_left": newer_deleted,
                "removed": rep.removed,
                "ranked": ranked_main,
                "report": rep.as_dict(),
            },
            "counter_test": {
                "pass": c3_counter_ok,
                "B_survived": b_id in resident_c3c,
                "A_left": a_id not in resident_c3c,
                "removed": rep_c3c.removed,
            },
        },
        "C4": {
            "pass": bool(c4_main_ok and c4_counter_ok),
            "equal_recency": {
                "pass": c4_main_ok,
                "point_lower_score_than_hubs": point_lower,
                "point_evicted": not p_present,
                "object_survived": o_present,
                "subject_survived": s_present,
                "source_survived": src_present,
                "scores": scores,
                "removed": rep_c4.removed,
            },
            "counter_test": {
                "pass": c4_counter_ok,
                "more_recent_point_beats_cold_object": point_beats,
                "point_survived": p_present_c,
                "object_evicted": not o_present_c,
                "removed": rep_c4c.removed,
            },
        },
    }


def run_c5_c10_c11(stores: _ThrowawayStores, tier: str, tmp: Path,
                   index: int) -> dict:
    """C5 partiality declaration + C10 hub safety + C11 hydration/counter-tests."""
    from tortoise import cache_rehydrate
    from tortoise.projection import _live_write_scope
    from tortoise.residency import (
        COVERAGE_PARTIAL,
        DEGRADED_INSUFFICIENT_GRAPH,
        EP_BOUNDARY_DEGRADATIONS,
        RESIDENCY_FAULTED_IN,
        RESIDENCY_NOT_HOT,
        ResidencyDeclaration,
        declare_residency,
        read_declaration,
    )

    # ── Fixture graph: surviving seed + Object hub + neighbour + keyword node. ──
    tenant = stores.create_tenant(f"c5c10c11-{tier}", index)
    with _CapstoneEnv(stores, tenant, tmp, rehydrate=False,
                      graph_fts=True) as env:
        sdk = env.make_sdk()
        seed_id = f"p_cap_{tier}_seed"
        hub_id = f"o_cap_{tier}_hub"
        nbr_id = f"p_cap_{tier}_nbr"
        kw_id = f"p_cap_{tier}_kw"
        fan_id = f"p_cap_{tier}_fan"
        sdk._create_point(
            "statement", f"capstone seed claim about the hub {tier}",
            id=seed_id, dedup=False)
        sdk._create_point(
            "statement", f"capstone neighbour claim {tier}",
            id=nbr_id, dedup=False)
        sdk._create_point(
            "statement", f"capstonekeyword{tier} evicted keyword claim",
            id=kw_id, dedup=False)
        sdk._create_point(
            "statement", f"capstonefanout{tier} hub fan claim",
            id=fan_id, dedup=False)
        hub_res = sdk.create_entity(
            "object", f"Capstone Hub {tier}", _server_id=hub_id,
            objectKind="tool")
        hub_id = hub_res["node"]["id"]
        # Edges that live in the record relation table.
        sdk._create_edge("related", seed_id, hub_id)
        sdk._create_edge("related", seed_id, nbr_id)
        sdk._create_edge("related", hub_id, nbr_id)
        sdk.link_entities("IMPL", seed_id, nbr_id)
        # Pathological fan-out: fan_id -> 8 extra points.
        fan_neighbors = []
        for i in range(8):
            fid = f"p_cap_{tier}_fan_{i}"
            sdk._create_point(
                "statement", f"fanout neighbour {i}", id=fid, dedup=False)
            sdk._create_edge("related", fan_id, fid)
            fan_neighbors.append(fid)
        _wait_graph_index(sdk, 12)

        proj = sdk._get_proj()
        declare_residency(
            proj.g,
            ResidencyDeclaration(
                coverage=COVERAGE_PARTIAL,
                hot_keys=frozenset()))
        declaration_before = read_declaration(proj.g)

        # ── C5: one query produces keyword AND connectivity declarations. ──
        # The keyword node is removed from the graph but retained in the record;
        # the partial declaration makes the graph-only miss a residency miss.
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "0"
        with _live_write_scope("capstone-partiality-fixture"):
            proj.g.query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": [kw_id]})
        keyword_rows: list[dict] = []
        trace: list[dict] = []
        rs: dict = {}
        trunc: dict = {}
        for _ in range(40):
            trace.clear()
            rs.clear()
            trunc.clear()
            keyword_rows = sdk._tortoise_fts_query(
                f"capstonekeyword{tier}", entity_type="point", limit=10,
                leg_trace=trace, read_status_out=rs,
                _truncation_out=trunc, _rerank_candidates=False)
            if not any(r.get("id") == kw_id for r in keyword_rows):
                break
            time.sleep(0.25)
        # Actual product connectivity declaration for the same record-resident
        # claim (present in the record, absent from the graph).
        confidence_view = sdk._get_confidence(kw_id, require_calibration=False)
        c5_response = compose_partiality_response(
            f"capstonekeyword{tier}",
            results={"ids": [r.get("id") for r in keyword_rows]},
            keyword_response=rs,
            keyword_trace=trace,
            connectivity_response=confidence_view,
        )
        # Record leg finds the evicted-but-record-resident term (C9.3).
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "1"
        rec_rows = sdk._tortoise_fts_query(
            f"capstonekeyword{tier}", entity_type="point", limit=10,
            _rerank_candidates=False)
        record_finds_evicted = any(r.get("id") == kw_id for r in rec_rows)
        os.environ["TORTOISE_RECORD_TEXT_LEG"] = "0"

        # ── C10: hub eviction — direct hub resolves from record; a connectivity
        # read over the surviving seed declares the gap under the partial map.
        with _live_write_scope("capstone-hub-eviction"):
            proj.g.query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": [hub_id, nbr_id]})
        hub_walk = sdk._recall_subgraph(hub_id, depth=1)
        hub_from_record = bool(
            hub_walk.get("stats", {}).get("residency") == RESIDENCY_FAULTED_IN
            and any(n.get("id") == hub_id and n.get("servedFrom") == "record"
                    for n in hub_walk.get("nodes", ()))
        )
        seed_walk_off = sdk._recall_subgraph(seed_id, depth=1)
        off_node_ids = {n.get("id") for n in seed_walk_off.get("nodes", ())}
        gap_view = sdk._get_confidence(seed_id, require_calibration=False)
        short_chain_gap_declared = bool(
            hub_id not in off_node_ids
            and nbr_id not in off_node_ids
            and gap_view.get("degraded") in EP_BOUNDARY_DEGRADATIONS
        )
        c10_ok = bool(hub_from_record and short_chain_gap_declared)

        # ── C11: traversal miss HYDRATES; no record/journal writeback. ──
        # Capture the record/journal state BEFORE the first hydration pass.
        record_rows_before = _record_count(stores, tenant["org_id"],
                                           tenant["graph_id"])
        relation_rows_before = _record_relation_count(
            stores, tenant["org_id"], tenant["graph_id"])
        journal_lines_before = _journal_line_count(env.journal_path)
        # Delete the seed too so the first traversal starts from a cold seed.
        with _live_write_scope("capstone-hydrate-seed"):
            proj.g.query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": [seed_id]})
        cache_rehydrate.reset_rehydrate_counts()
        cache_rehydrate.reset_admission_state()
        os.environ["TORTOISE_CACHE_REHYDRATE"] = "1"
        os.environ["TORTOISE_REHYDRATE_MAX_NEIGHBORS"] = "50"
        os.environ["TORTOISE_REHYDRATE_MIN_TOUCHES"] = "1"
        t0 = time.perf_counter()
        first_walk = sdk._recall_subgraph(seed_id, depth=1)
        first_s = time.perf_counter() - t0
        first_hydrated = bool(first_walk.get("stats", {}).get("hydrated"))
        first_ids = {n.get("id") for n in first_walk.get("nodes", ())}
        first_complete = bool(
            first_hydrated
            and {seed_id, hub_id, nbr_id} <= first_ids
            and bool(first_walk.get("edges"))
        )
        cache_rehydrate.reset_rehydrate_counts()
        t1 = time.perf_counter()
        second_walk = sdk._recall_subgraph(seed_id, depth=1)
        second_s = time.perf_counter() - t1
        second_hit = bool(
            "hydrated" not in second_walk.get("stats", {})
            and seed_id in {n.get("id") for n in second_walk.get("nodes", ())}
            and hub_id in {n.get("id") for n in second_walk.get("nodes", ())}
        )
        materially_faster = second_s <= max(first_s, 1e-6) * 0.75
        record_rows_after = _record_count(stores, tenant["org_id"],
                                          tenant["graph_id"])
        relation_rows_after = _record_relation_count(
            stores, tenant["org_id"], tenant["graph_id"])
        journal_lines_after = _journal_line_count(env.journal_path)
        no_writeback = bool(
            record_rows_after == record_rows_before
            and relation_rows_after == relation_rows_before
            and journal_lines_after == journal_lines_before
        )

        # Pathological fan-out truncation: cold walk on fan_id with bound 2.
        with _live_write_scope("capstone-fanout-fixture"):
            proj.g.query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": [fan_id, *fan_neighbors]})
        os.environ["TORTOISE_REHYDRATE_MAX_NEIGHBORS"] = "2"
        cache_rehydrate.reset_admission_state()
        cache_rehydrate.reset_rehydrate_counts()
        fan_walk = sdk._recall_subgraph(fan_id, depth=1)
        fan_truncated = bool(fan_walk.get("stats", {}).get("truncated"))
        fan_nodes = len(fan_walk.get("nodes", ()))

        # Counter-test: hydration disabled -> short chain + PRODUCT gap
        # declaration (insufficient_graph / not-hot from _get_confidence).
        with _live_write_scope("capstone-hydrate-off"):
            proj.g.query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": [seed_id, hub_id, nbr_id]})
        os.environ["TORTOISE_CACHE_REHYDRATE"] = "0"
        cache_rehydrate.reset_admission_state()
        cache_rehydrate.reset_rehydrate_counts()
        off_walk = sdk._recall_subgraph(seed_id, depth=1)
        off_gap_view = sdk._get_confidence(seed_id, require_calibration=False)
        off_ids = {n.get("id") for n in off_walk.get("nodes", ())}
        off_short = bool(
            off_ids == {seed_id}
            and not off_walk.get("edges")
            and off_walk.get("stats", {}).get("residency") == RESIDENCY_FAULTED_IN
        )
        off_declared_gap = bool(
            off_gap_view.get("degraded") == DEGRADED_INSUFFICIENT_GRAPH
            and off_gap_view.get("residency") == RESIDENCY_NOT_HOT
        )
        sdk.close()

    c11_ok = bool(
        first_hydrated and first_complete and second_hit
        and materially_faster and fan_truncated and fan_nodes <= 3
        and no_writeback and off_short and off_declared_gap
    )
    c5_ok = bool(
        c5_response["partiality"]["keyword"]["partial"]
        and c5_response["partiality"]["connectivity"]["partial"]
        and c5_response["declared_partial"]
    )
    return {
        "C5": {
            "pass": c5_ok,
            "response": c5_response,
            "keyword_partial_declared": c5_response["partiality"]["keyword"]["partial"],
            "connectivity_partial_declared": c5_response["partiality"]["connectivity"]["partial"],
            "same_query_one_response": bool(
                c5_response["partiality"]["keyword"]["partial"]
                and c5_response["partiality"]["connectivity"]["partial"]
            ),
            "record_leg_finds_evicted_term": record_finds_evicted,
            "residency_declaration": declaration_before.coverage
            if declaration_before else None,
        },
        "C10": {
            "pass": c10_ok,
            "hub_resolved_from_record": hub_from_record,
            "short_chain_declares_gap": short_chain_gap_declared,
            "hub_seed_answer": hub_walk,
            "seed_walk_without_hydration": seed_walk_off,
            "gap_declaration": gap_view,
        },
        "C11": {
            "pass": c11_ok,
            "first_traversal": {
                "hydrated_declared": first_hydrated,
                "complete_closure": first_complete,
                "seconds": round(first_s, 6),
                "nodes": len(first_walk.get("nodes", ())),
                "edges": len(first_walk.get("edges", ())),
            },
            "second_traversal": {
                "is_hit_no_hydrate": second_hit,
                "seconds": round(second_s, 6),
                "materially_faster": materially_faster,
                "speedup_ratio": round(first_s / second_s, 2)
                if second_s > 0 else None,
            },
            "pathological_fanout": {
                "truncated_declared": fan_truncated,
                "nodes_returned": fan_nodes,
                "max_neighbors_bound": 2,
            },
            "no_write_back_to_record": no_writeback,
            "record_state_before": {
                "point_rows": record_rows_before,
                "relation_rows": relation_rows_before,
                "journal_lines": journal_lines_before,
            },
            "record_state_after": {
                "point_rows": record_rows_after,
                "relation_rows": relation_rows_after,
                "journal_lines": journal_lines_after,
            },
            "counter_test_hydration_disabled": {
                "short_chain": off_short,
                "declared_gap": off_declared_gap,
                "nodes": sorted(off_ids),
                "stats": off_walk.get("stats"),
                "traversal_response": off_walk,
                "gap_declaration": off_gap_view,
            },
        },
    }


def _journal_line_count(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def run_c9_live(stores: _ThrowawayStores, tier: str, index: int) -> dict:
    """C9 live: identifier fixture 5/5 + declared pg_search fallback posture."""
    from tortoise import record_lexical as rl

    token = secrets.token_hex(4)
    org_id = f"cap13990c9{token}{index}"
    graph_id = "g_" + secrets.token_hex(8)
    conn = stores.owner_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO public.organizations (id, name, graph_name) VALUES (%s,%s,%s)",
        (org_id, org_id, f"org_{org_id}"))
    cur.execute(
        "INSERT INTO public.graphs (id, org_id, name, namespace) VALUES (%s,%s,%s,%s)",
        (graph_id, org_id, f"org_{org_id}", f"org_{org_id}"))
    rows = (
        ("p_err_4032", "ERR-4032", "ERR-4032"),
        ("p_inv", "INV-2024-0091", "INV-2024-0091"),
        ("p_abc_def", "abc_def", "abc_def"),
        ("p_capstone", "test_7949_capstone_verdict_check",
         "test_7949_capstone_verdict_check"),
        ("p_err_retry", "ERR-4032 retry", "ERR-4032"),
    )
    try:
        cur.execute(
            "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
            "SELECT %s, %s, 'Point', k FROM unnest(%s::text[]) AS k",
            (org_id, graph_id, [r[0] for r in rows]))
        for node_key, content, _q in rows:
            cur.execute(
                "INSERT INTO public.point (org_id, graph_id, node_key, id, content, "
                "search_keys, quote, point_kind, status, created_at, updated_at, props) "
                "VALUES (%s,%s,%s,%s,%s,'','','fact','live',"
                "'2026-12-05T00:00:00Z','2026-12-06T00:00:00Z','{}'::jsonb)",
                (org_id, graph_id, node_key, node_key, content))
        cur.execute("ANALYZE public.point")
        scope = SimpleNamespace(org_id=org_id, graph_id=graph_id)
        outcomes = []
        old_engine = os.environ.get(rl.ENGINE_ENV)
        try:
            os.environ[rl.ENGINE_ENV] = rl.ENGINE_TSVECTOR
            for node_key, _content, query in rows:
                stmt = rl.text_statement("point", scope, query, 5)
                sql, params = stmt
                cur.execute(sql, params)
                keys = [r[0] for r in cur.fetchall()]
                outcomes.append({"node": node_key, "query": query,
                                 "hit": node_key in keys})
            hits = sum(1 for o in outcomes if o["hit"])
            # Opt-in BM25 posture: with pg_search absent from the throwaway
            # Postgres, the leg must declare the fallback (never claim BM25 ran).
            os.environ[rl.ENGINE_ENV] = rl.ENGINE_PG_SEARCH
            trace: list[dict] = []
            rl.text_search(
                scope, "point", "ERR-4032 retry", 5, status_trace=trace)
            fallback_declared = any(
                e.get("reason") == rl.PG_SEARCH_UNAVAILABLE_FALLBACK
                for e in trace)
        finally:
            if old_engine is None:
                os.environ.pop(rl.ENGINE_ENV, None)
            else:
                os.environ[rl.ENGINE_ENV] = old_engine
        cur.execute("SELECT extname FROM pg_extension WHERE extname='pg_search'")
        pg_search_installed = cur.fetchone() is not None
    finally:
        cur.close()
    return {
        "identifier_fixture_hits": hits,
        "identifier_fixture_total": len(rows),
        "identifier_fixture_5_of_5": hits == 5,
        "outcomes": outcomes,
        "pg_search_installed_in_throwaway": pg_search_installed,
        "pg_search_fallback_declared": fallback_declared,
        "bm25_leg_posture": (
            "pg_search opted in; extension absent in throwaway Postgres -> "
            "declared tsvector fallback (never silent)"
            if not pg_search_installed else "pg_search present and BM25 used"),
        "bm25_measurement_source": (
            "docs/research/2026-11-13-12298-m3-fts-leg/artifact.json "
            "(pg_search extension not installed in this throwaway Postgres; "
            "static artifact check carries the measured delta)"
        ),
    }


# ════════════════════════════════════════════════════════════════════════════
# Runner
# ════════════════════════════════════════════════════════════════════════════


def _git_head() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else None
    except Exception:
        return None


def run(args: argparse.Namespace) -> int:
    import logging

    os.environ.setdefault("TORTOISE_SECRET_PEPPER", "capstone-harness-pepper")
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("tortoise.sdk", "tortoise.projection", "tortoise.projection_eviction",
                  "tortoise.cypher_guard", "tortoise.backup_sweep",
                  "tortoise.record_writer", "tortoise.cache_rehydrate",
                  "tortoise.record_lexical", "tortoise.pack_registry"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)

    rates = pricing_rates()
    profile_allowances = dict(LANE_PROFILE)
    tier_scale = False
    if args.profile == "tier":
        profile_allowances = {
            "solo": float(rates["tier_graph_allowance_mb"]["solo"]),
            "team": float(rates["tier_graph_allowance_mb"]["team"]),
        }
        tier_scale = True
    elif args.allowance_mb:
        profile_allowances = {"solo": float(args.allowance_mb),
                              "team": float(args.allowance_mb)}

    stores = None
    try:
        stores = _ThrowawayStores(keep=args.keep_containers)
        stores.start()
    except Exception as exc:
        # A partial start may already have containers running; `close()` removes
        # whatever `start()` appended to `started` before it raised.
        if stores is not None:
            with contextlib.suppress(Exception):
                stores.close()
        print(f"REFUSED: cannot start throwaway stores: {exc}", file=sys.stderr)
        return 3
    try:
        return _run_with_stores(args, stores, rates, profile_allowances, tier_scale)
    finally:
        stores.close()


def _run_with_stores(args, stores, rates, profile_allowances, tier_scale) -> int:
    from tortoise import graph_storage
    from tortoise.allowance_gate import reset_signal_state_for_tests
    from tortoise.projection_eviction import reset_production_state_for_tests

    tmp = Path(tempfile.mkdtemp(prefix="cap13990-"))
    artifact: dict = {
        "issue": 13990,
        "title": "Storage capstone C1-C12 scripted E2E acceptance",
        "generated_at": datetime.now(UTC).isoformat(),
        "git_head": _git_head(),
        "profile": args.profile,
        "preregistration": dict(PREREGISTRATION),
        "pricing": rates,
        "scale": {
            "tier_scale_executed": tier_scale,
            "configured_allowance_mb": profile_allowances,
            "tier_allowance_mb": rates["tier_graph_allowance_mb"],
            "reason": (
                "lane profile uses C8 per-graph configured allowances so the "
                "10x corpus is practical; writing at ~1.5 MB/s through the "
                "guarded Cypher door makes a literal 6 GB team corpus ~1 hour."
                if not tier_scale else
                "tier profile: literal tier allowances and 10x tier corpora."
            ),
        },
        "environment": {
            "falkordb": (
                "throwaway container"
                if stores.graph_container else "TORTOISE_CAPSTONE_DB_URI"
            ),
            "postgres": (
                "throwaway container"
                if stores.pg_container else "TORTOISE_CAPSTONE_RECORD_DSN"
            ),
            "production_touched": False,
        },
        "research_mandate": {
            "read": [
                "docs/ONTOLOGY.md (core + state-centric §2; Source §4.6; §8)",
                "docs/architecture/STORAGE-ARCHITECTURE.md §2.0/§8/§15",
                "docs/architecture/SEARCH-ARCHITECTURE.md §7/§9/§9.1/§9.2",
                "product/pricing.json",
                "docs/evidence/12186-m2-windowed-quality/",
                "docs/research/2026-11-13-12298-m3-fts-leg/",
                "docs/evidence/13989-eviction-arming/",
                "docs/evidence/14000-postgres-keyword-cost/",
                "docs/evidence/14015-m5-miss-rate/",
            ],
            "external_rung": (
                "RUNG 3 web_fetch (no rung-1/2 MCP search configured in this "
                "shell): PostgreSQL 16 §12.9 Preferred Index Types for Text "
                "Search (GIN inverted index over tsvector is the preferred "
                "full-text index) and ParadeDB README (BM25 + pgvector "
                "compatibility inside Postgres); pgvector README fetched for "
                "the record dense leg. ParadeDB docs URLs "
                "/index/advanced/bm25, /index/overview and /index/advanced "
                "returned HTTP 404; the GitHub README is the primary source "
                "used instead."
            ),
            "contradictions": [
                {
                    "where": "C12 rate quote in issue #13990 vs product/pricing.json",
                    "issue_text": "$85.00/GB-mo graph vs $0.30/GB-mo postgres (283x)",
                    "artifact_actual": (
                        f"${rates['graph_storage_usd_per_gb_month']:.2f}/GB-mo "
                        f"graph vs ${rates['postgres_storage_usd_per_gb_month']:.2f}/GB-mo "
                        f"postgres ({rates['ratio']}x)"),
                    "resolution": (
                        "quote the live artifact (owner-confirmed 2026-12-18, "
                        "#16828/#16838); issue text is stale, not a reason to "
                        "change the artifact"),
                },
                {
                    "where": "C2 literal <=153 MB band vs tier allowances",
                    "detail": (
                        "153 MB was the pre-Option-B pro hard stop (102x1.5); "
                        "Option B sets solo 75 / pro 100 / team 600 (stops "
                        "112.5/150/900). The lane run measures both legs under "
                        "153 MB; the tier-allowance assertion uses pricing.json."),
                },
                {
                    "where": "C8 per-graph config vs #11758 per-account scope",
                    "detail": (
                        "proven as a configuration seam at the gate (two limits "
                        "for one account); the pricing artifact stays account-"
                        "scoped and no per-graph price/unit is introduced."),
                },
            ],
        },
        "criteria": {f"C{i}": {"solo": {}, "team": {}} for i in range(1, 13)},
    }

    index = 0
    for tier in ("solo", "team"):
        allowance = profile_allowances[tier]
        print(f"[capstone] tier={tier} configured_allowance={allowance} MB")
        reset_signal_state_for_tests()
        reset_production_state_for_tests()
        with graph_storage._live_cache_lock:
            graph_storage._live_cache.clear()
            graph_storage._live_names_cache.clear()
        c1c2 = run_c1_c2(stores, tier, allowance, tmp, index)
        index += 1
        c3c4 = run_c3_c4(stores, tier, allowance, tmp, index + 10)
        index += 1
        c5c10c11 = run_c5_c10_c11(stores, tier, tmp, index + 20)
        index += 1
        c9live = run_c9_live(stores, tier, index + 30)
        index += 1
        c12_math = c12_cost_math(
            c1c2["C2"]["corpus_text_bytes"],
            c1c2["C2"]["resident_text_bytes"], rates)
        c12 = {
            "pass": bool(
                c1c2["C2"]["corpus_text_bytes"] > 0
                and c1c2["C2"]["record_holds_100pct"] is True
                and c1c2["C2"]["resident_text_bytes"]
                <= c1c2["C2"]["corpus_text_bytes"]
                and c12_math["after_14000_usd_month"]
                < c12_math["before_14000_usd_month"]
                and rates["ratio"] and rates["ratio"] > 1),
            "record_holds_100pct": c1c2["C2"]["record_holds_100pct"],
            "rates": rates,
            **c12_math,
        }
        c6 = c6_notice_checks()
        c7 = c7_derivation_report()
        c8 = c8_per_graph_allowance_check()
        c9static = c9_static_contract_checks()
        c9 = {"pass": bool(c9static["pass"] and c9live["identifier_fixture_5_of_5"]
                           and c9live["pg_search_fallback_declared"]
                           and c5c10c11["C5"]["record_leg_finds_evicted_term"]),
              "static": c9static, "live": c9live,
              "record_leg_finds_evicted_term": c5c10c11["C5"]["record_leg_finds_evicted_term"]}
        tiers = artifact["criteria"]
        tiers["C1"][tier] = c1c2["C1"]
        tiers["C1"][tier]["status"] = "PASS" if c1c2["C1"]["pass"] else "FAIL"
        tiers["C2"][tier] = c1c2["C2"]
        tiers["C2"][tier]["status"] = "PASS" if c1c2["C2"]["pass"] else "FAIL"
        tiers["C3"][tier] = c3c4["C3"]
        tiers["C3"][tier]["status"] = "PASS" if c3c4["C3"]["pass"] else "FAIL"
        tiers["C4"][tier] = c3c4["C4"]
        tiers["C4"][tier]["status"] = "PASS" if c3c4["C4"]["pass"] else "FAIL"
        tiers["C5"][tier] = c5c10c11["C5"]
        tiers["C5"][tier]["status"] = "PASS" if c5c10c11["C5"]["pass"] else "FAIL"
        tiers["C6"][tier] = dict(c6)
        tiers["C6"][tier]["status"] = "PASS" if c6["pass"] else "FAIL"
        tiers["C7"][tier] = dict(c7)
        tiers["C7"][tier]["status"] = "PASS" if c7.get("pass") else "FAIL"
        tiers["C8"][tier] = dict(c8)
        tiers["C8"][tier]["status"] = "PASS" if c8["pass"] else "FAIL"
        tiers["C9"][tier] = c9
        tiers["C9"][tier]["status"] = "PASS" if c9["pass"] else "FAIL"
        tiers["C10"][tier] = c5c10c11["C10"]
        tiers["C10"][tier]["status"] = "PASS" if c5c10c11["C10"]["pass"] else "FAIL"
        tiers["C11"][tier] = c5c10c11["C11"]
        tiers["C11"][tier]["status"] = "PASS" if c5c10c11["C11"]["pass"] else "FAIL"
        tiers["C12"][tier] = c12
        tiers["C12"][tier]["status"] = "PASS" if c12["pass"] else "FAIL"

    artifact["verdicts"] = build_verdict_table(artifact["criteria"])
    artifact["all_passed"] = all(
        row["solo"] == "PASS" and row["team"] == "PASS"
        for row in artifact["verdicts"])
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n")

    print("\n#13990 capstone verdicts")
    print(f"{'C':<4} {'solo':<6} {'team':<6} note")
    for row in artifact["verdicts"]:
        print(f"{row['criterion']:<4} {row['solo']:<6} {row['team']:<6} {row['note']}")
    print(f"\nALL_PASSED={artifact['all_passed']} artifact={out_path}")
    return 0 if artifact["all_passed"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="capstone_13990_verify.py",
        description="#13990 storage capstone C1-C12 scripted E2E acceptance")
    ap.add_argument(
        "--out", default=str(EVIDENCE_DIR / "measurement.json"),
        help="output measurement.json path")
    ap.add_argument(
        "--profile", choices=("lane", "tier"), default="lane",
        help="lane (default, configured 4/8 MB allowances) or tier (literal pricing)")
    ap.add_argument(
        "--allowance-mb", type=float, default=None,
        help="override both tier configured allowances (lane practice only)")
    ap.add_argument(
        "--keep-containers", action="store_true",
        help="do not remove throwaway Docker containers on exit")
    args = ap.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
