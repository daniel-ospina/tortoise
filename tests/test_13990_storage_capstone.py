"""#13990 storage capstone (C1–C12) — deterministic scripted acceptance tests.

The heavy E2E numbers live in ``docs/evidence/13990-storage-capstone/`` and are
produced by ``tools/capstone_13990_verify.py``. This suite pins the same
contracts hermetically where possible and runs the throwaway-store E2E script at
a small configured allowance when Docker (or explicit throwaway endpoints) is
available.

Reused rather than re-implemented:
* the projection-eviction fixtures (``_fold`` / ``FakeGraph`` / ``_probe_servable``)
  from ``tests/test_13989_projection_eviction.py``;
* the capstone harness's pure/seam checks and preregistration constants in
  ``tools/capstone_13990_verify.py``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "capstone_13990_verify.py"
EVIDENCE = ROOT / "docs" / "evidence" / "13990-storage-capstone" / "measurement.json"

# Mirror conftest's default secret pepper so an import in a bare shell works;
# a real deployment value in the environment still wins (setdefault).
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-only")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


CAP = _load_module("capstone_13990_verify_tested", TOOL)
PE_TESTS = _load_module(
    "projection_eviction_tests_13989",
    ROOT / "tests" / "test_13989_projection_eviction.py",
)


# ── C2 preregistration + tool runtime guard ─────────────────────────────────


def test_c2_margin_is_preregistered_before_measurement_and_band_is_the_ruling():
    pre = CAP.PREREGISTRATION
    assert pre["criterion"] == "C2"
    assert pre["registered_before_measurement"] is True
    assert pre["recall_at_3_margin_pp"] == 5.0
    assert pre["working_set_band_mb"] == 153.0
    assert pre["working_set_headroom_target_mb"] == 102.0
    assert "2026-12-18" in pre["owner_ruling"]
    assert "153 MB" in pre["owner_ruling"]
    # The runtime guard refuses a <3.12 interpreter before the real imports.
    source = TOOL.read_text(encoding="utf-8")
    assert "sys.version_info < (3, 12)" in source
    assert "requires Python >= 3.12" in source
    # A committed artifact must carry the same preregistered margin.
    if EVIDENCE.is_file():
        artifact = json.loads(EVIDENCE.read_text(encoding="utf-8"))
        assert artifact["preregistration"]["recall_at_3_margin_pp"] == 5.0
        assert artifact["preregistration"]["registered_before_measurement"] is True


# ── C3 / C4: usage recency and a class booster that is not absolute ─────────


def _fold_for(*rows: tuple[str, str, float | None, float]):
    return PE_TESTS._fold(
        {(label, key): (read_ago, written_ago)
         for label, key, read_ago, written_ago in rows})


def test_c3_usage_recency_main_and_counter_test():
    # Main: A was searched recently (2h); newer nodes were never searched.
    folded = _fold_for(
        ("Point", "A", 0.0833, 1.0),
        ("Point", "new-1", None, 0.0),
        ("Point", "new-2", None, 0.0),
    )
    from tortoise.projection_eviction import make_room, rank

    ordered = [c.key for c in rank(folded, now=PE_TESTS.NOW)]
    assert ordered[:2] == ["new-1", "new-2"]
    assert ordered[2] == "A", "a searched A survives; newer unsearched nodes leave first"

    graph = PE_TESTS.FakeGraph(["A", "new-1", "new-2"])
    rep = make_room(
        graph, target_mb=1.0, measure=graph.reading,
        record_probe=PE_TESTS._probe_servable({"A", "new-1", "new-2"}),
        folded=folded, now=PE_TESTS.NOW, batch=1, max_passes=2,
        hot_floor=0.0, dry_run=False,
    )
    assert rep.ok, rep.as_dict()
    assert "A" in graph.resident.values()
    assert "new-1" not in graph.resident.values()

    # Counter: A created last and never searched; B searched older -> B survives.
    folded_c = _fold_for(
        ("Point", "B", 0.0833, 50.0),
        ("Point", "A", None, 0.0),
    )
    ordered_c = [c.key for c in rank(folded_c, now=PE_TESTS.NOW)]
    assert ordered_c[0] == "A", "usage recency, not creation recency, orders the eviction"
    graph_c = PE_TESTS.FakeGraph(["B", "A"])
    rep_c = make_room(
        graph_c, target_mb=1.0, measure=graph_c.reading,
        record_probe=PE_TESTS._probe_servable({"B", "A"}),
        folded=folded_c, now=PE_TESTS.NOW, batch=1, max_passes=1,
        hot_floor=0.0, dry_run=False,
    )
    assert rep_c.ok, rep_c.as_dict()
    assert "B" in graph_c.resident.values()
    assert "A" not in graph_c.resident.values()


def test_c4_class_booster_survives_a_tie_but_a_fresh_point_beats_a_cold_hub():
    from tortoise.projection_eviction import CLASS_BOOSTER, rank

    for hub in ("Object", "Subject", "Source"):
        folded = PE_TESTS._fold({
            ("Point", "p"): (3.0, 0.0),
            (hub, "h"): (3.0, 0.0),
        })
        ordered = rank(folded, now=PE_TESTS.NOW)
        assert ordered[0].key == "p", f"Point must leave before equal-recency {hub}"
        assert ordered[0].booster == CLASS_BOOSTER["point"]
        assert ordered[1].booster == CLASS_BOOSTER[hub.lower()]

    # Counter-test: the booster is not absolute — a meaningfully fresher Point
    # must outrank a cold Object (the Object is colder and leaves first).
    folded = PE_TESTS._fold({
        ("Object", "hub"): (40.0, 0.0),
        ("Point", "fresh"): (1.0, 0.0),
    })
    ordered = rank(folded, now=PE_TESTS.NOW)
    assert [c.key for c in ordered] == ["hub", "fresh"]


# ── C5: partiality names keyword vs connectivity in one response ────────────


def test_c5_partiality_response_names_each_leg_separately():
    response = CAP.compose_partiality_response(
        "what changed?",
        results={"ids": ["p1"]},
        keyword_response={"residency": "not-hot", "status": "degraded"},
        keyword_trace=[{"leg": "fts", "reason": "empty_results"}],
        connectivity_response={
            "degraded": "insufficient_graph",
            "residency": "not-hot",
            "confidence": None,
        },
    )
    partiality = response["partiality"]
    assert set(partiality) == {"keyword", "connectivity"}
    assert "leg" not in partiality  # one generic flag is not enough
    assert partiality["keyword"]["partial"] is True
    assert partiality["connectivity"]["partial"] is True
    assert partiality["keyword"]["leg"] != partiality["connectivity"]["leg"]
    assert partiality["keyword"]["response"] != partiality["connectivity"]["response"]
    assert response["declared_partial"] is True

    # A healthy keyword response must not be reported as a keyword miss even
    # when the connectivity read declares a gap.
    only_conn = CAP.compose_partiality_response(
        "what changed?", results={"ids": []},
        keyword_response={"residency": "hot", "status": "empty"},
        keyword_trace=[{"leg": "fts", "reason": "ok"}],
        connectivity_response={"degraded": "truncated_boundary"},
    )
    assert only_conn["partiality"]["keyword"]["partial"] is False
    assert only_conn["partiality"]["connectivity"]["partial"] is True
    assert only_conn["declared_partial"] is True


# ── C6 / C7 / C8 / C9 / C12 pure checks (reused from the harness) ───────────


def test_c6_capacity_notice_goldens_vocab_gauge_and_two_week_cadence():
    result = CAP.c6_notice_checks()
    assert result["pass"] is True, result
    assert result["scripted_two_week"]["sends_80"] == 1
    assert result["scripted_two_week"]["sends_100"] == 1
    assert result["gauge_unreadable_sends"] == 0
    assert result["vocabulary_guard_passed"] is True
    assert result["public_docs_page"]["url_is_zero_hop_canonical"] is True
    for threshold in ("80", "100"):
        assert result["golden"][threshold] == {
            "docs_link_present": True,
            "forbidden_absent": True,
            "html_matches": True,
            "subject_matches": True,
            "text_matches": True,
        }


def test_c7_allowance_is_derived_from_measured_working_set():
    report = CAP.c7_derivation_report()
    assert report["m5_measured_windows_mb"] == {"solo": 77, "pro": 102, "team": 615}
    assert report["pricing_allowance_mb"] == {"solo": 75.0, "pro": 100.0, "team": 600.0}
    assert report["arming_fixture"]["cap_mb"] == 20.0
    assert report["arming_fixture"]["freed_mb"] == 6.0
    m2 = report["m2_solo_target_recall3"]
    assert m2["complete"] == pytest.approx(0.8833, abs=1e-4)
    assert m2["windowed_0.50"] == pytest.approx(0.46, abs=1e-4)
    assert "Option B" in report["drift_note"]


def test_c8_two_graphs_of_one_account_resolve_different_allowances():
    result = CAP.c8_per_graph_allowance_check()
    assert result["pass"] is True, result
    assert result["resolved_differ"] is True
    assert result["graph_allowances_mb"] == {"graph-a": 2, "graph-b": 5}
    assert result["admitted_under_each"] == {"graph-a": True, "graph-b": True}
    assert result["refused_over_graph_a_allowance"] is True
    assert result["graph_b_not_refused_by_graph_a_allowance"] is True


def test_c9_identifier_fixture_bm25_bound_and_tokenisation_win():
    result = CAP.c9_static_contract_checks()
    assert result["pass"] is True, result
    assert all(row["statement_bound"] for row in result["identifier_fixture"])
    assert result["bm25_constant_terms_delta_pt"] == 1.33
    assert abs(result["bm25_constant_terms_delta_pt"]) <= result["bm25_bound_pt"]
    assert result["bm25_within_bound_from_artifact"] is True
    assert result["tokenisation_win_pt"] == 25.0


def test_c12_cost_claim_uses_live_artifact_rates_and_flags_stale_issue_quote():
    rates = CAP.pricing_rates()
    assert rates["graph_storage_usd_per_gb_month"] == 100.0
    assert rates["postgres_storage_usd_per_gb_month"] == 0.5
    assert rates["ratio"] == 200.0
    assert rates["issue_quoted_rates"]["matches_artifact"] is False
    assert rates["issue_quoted_rates"]["graph_storage_usd_per_gb_month"] == 85.0
    cost = CAP.c12_cost_math(40_000_000, 1_000_000, rates)
    assert cost["cost_per_gb_searchable_text_usd_month"]["graph_complete"] == 100.0
    assert cost["cost_per_gb_searchable_text_usd_month"]["postgres_complete"] == 0.5
    assert cost["before_14000_usd_month"] == pytest.approx(4.0, abs=1e-6)
    # 1 MB resident in graph + 40 MB in the record after #14000.
    assert cost["after_14000_usd_month"] == pytest.approx(0.1 + 0.02, abs=1e-6)
    assert cost["after_14000_usd_month"] < cost["before_14000_usd_month"]


# ── C1/C2/C5/C10/C11 live E2E through the throwaway fixture harness ─────────


def _has_throwaway_stores() -> bool:
    if importlib.util.find_spec("psycopg2") is None:
        return False
    db_uri = os.environ.get("TORTOISE_CAPSTONE_DB_URI")
    pg_dsn = os.environ.get("TORTOISE_CAPSTONE_RECORD_DSN")
    if (
        db_uri
        and pg_dsn
        and CAP.is_safe_throwaway_uri(db_uri, "FalkorDB")
        and CAP.is_safe_throwaway_uri(pg_dsn, "Postgres")
    ):
        return True
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        capture_output=True, text=True, timeout=20)
    if probe.returncode != 0:
        return False
    for image in (CAP.FALKOR_IMAGE, CAP.POSTGRES_IMAGE):
        insp = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True, text=True, timeout=20)
        if insp.returncode != 0:
            return False
    return True


def test_throwaway_uri_guard_rejects_remote_and_canonical_16379(monkeypatch):
    assert CAP.is_safe_throwaway_uri("redis://prod.example.com:6379/g", "FalkorDB") is False
    assert CAP.is_safe_throwaway_uri(
        "postgresql://u:p@db.supabase.co:5432/postgres", "Postgres") is False
    assert CAP.is_safe_throwaway_uri("docker://:@127.0.0.1:16379/g", "FalkorDB") is False
    assert CAP.is_safe_throwaway_uri("127.0.0.1:54322/cap13990", "Postgres") is False
    assert CAP.is_safe_throwaway_uri("docker://:@127.0.0.1:54321/test_g", "FalkorDB") is True
    assert CAP.is_safe_throwaway_uri(
        "postgresql://postgres:pw@127.0.0.1:54322/cap13990", "Postgres") is True

    monkeypatch.setenv("TORTOISE_DB_URI", "redis://ambient-prod.example.com:6379/g")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u:p@ambient.supabase.co:5432/db")
    monkeypatch.delenv("TORTOISE_CAPSTONE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_CAPSTONE_RECORD_DSN", raising=False)
    stores = CAP._ThrowawayStores()
    assert stores.db_uri is None
    assert stores.record_owner_dsn is None

    monkeypatch.setenv("TORTOISE_CAPSTONE_DB_URI", "redis://remote.example.com:6379/g")
    with pytest.raises(RuntimeError, match="non-loopback"):
        CAP._ThrowawayStores()

    monkeypatch.setenv("TORTOISE_CAPSTONE_DB_URI", "docker://:@127.0.0.1:16379/g")
    with pytest.raises(RuntimeError, match="16379"):
        CAP._ThrowawayStores()


def test_has_throwaway_stores_ignores_ambient_env_and_requires_pinned_images(monkeypatch):
    # Stub the optional-dependency gate too, or this test passes trivially on
    # the [test] install (no psycopg2) without ever reaching the docker probes.
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec",
        lambda name, *a: object() if name == "psycopg2" else real_find_spec(name, *a),
    )
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:@127.0.0.1:54321/ambient")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u:p@127.0.0.1:54322/ambient")
    monkeypatch.delenv("TORTOISE_CAPSTONE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_CAPSTONE_RECORD_DSN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/docker")

    calls: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        calls.append(list(cmd[:3]))
        if cmd[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="27.0.0", stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert _has_throwaway_stores() is False
    assert ["docker", "image", "inspect"] in calls


def test_capstone_env_pins_embedder_off_and_restores(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(
        EmbeddingModel,
        "get",
        classmethod(lambda cls, load_timeout=None: "SENTINEL"),
    )
    stores = SimpleNamespace(
        db_uri="docker://:@127.0.0.1:54321/g",
        app_dsn="postgresql://u:p@127.0.0.1:54322/db",
    )
    tenant = {
        "org_id": "o1",
        "graph_id": "g1",
        "graph_name": "org_o1",
        "label": "solo",
    }
    with CAP._CapstoneEnv(stores, tenant, tmp_path):
        assert EmbeddingModel.get() is None
    assert EmbeddingModel.get() == "SENTINEL"


def test_live_capstone_c1_to_c12_throwaway_scripted_run(tmp_path):
    """One scripted throwaway-store run exercises C1–C12 on solo and team.

    The allowance is the lane harness's configured per-graph seam (2 MB), so
    the 10x corpus is small and the run stays deterministic/fast. The full
    measured lane-profile artifact is committed under docs/evidence.
    """
    if not _has_throwaway_stores():
        pytest.skip(
            "missing local pinned Docker images or loopback "
            "TORTOISE_CAPSTONE_DB_URI / TORTOISE_CAPSTONE_RECORD_DSN"
        )
    out = tmp_path / "measurement.json"
    proc = subprocess.run(
        [sys.executable, str(TOOL), "--profile", "lane",
         "--allowance-mb", "2.0", "--out", str(out)],
        cwd=ROOT, capture_output=True, text=True, timeout=900,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    artifact = json.loads(out.read_text(encoding="utf-8"))
    assert artifact["all_passed"] is True, artifact.get("verdicts")
    assert artifact["preregistration"]["registered_before_measurement"] is True
    assert artifact["scale"]["tier_scale_executed"] is False
    criteria = artifact["criteria"]
    for name in [f"C{i}" for i in range(1, 13)]:
        assert criteria[name]["solo"]["status"] == "PASS", name
        assert criteria[name]["team"]["status"] == "PASS", name

    # Counter-tests are part of the acceptance, not only the happy paths.
    c2 = criteria["C2"]["solo"]["recall_floor"]
    assert c2["within_preregistered_margin"] is True
    assert c2["counter_test_reproduces_degradation"] is True
    assert c2["found_deep_of_demoted_when_disabled"] == 0
    assert c2["recall_does_not_hydrate_graph"] is True
    assert criteria["C3"]["solo"]["counter_test"]["pass"] is True
    assert criteria["C4"]["solo"]["counter_test"]["pass"] is True
    assert criteria["C10"]["solo"]["pass"] is True
    c11_off = criteria["C11"]["solo"]["counter_test_hydration_disabled"]
    assert c11_off["short_chain"] is True
    assert c11_off["declared_gap"] is True
    c11 = criteria["C11"]["solo"]
    assert c11["record_state_before"] == c11["record_state_after"]
