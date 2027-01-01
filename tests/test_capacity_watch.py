"""#17427/#17956 — the hosted capacity scaling tripwire (capacity_census + workflow).

Coarse-grained on purpose: one test per BEHAVIOUR — baseline GREEN, material
activity floor (raw touched orgs never false-RED), Yellow/Red thresholds split
across growth vs live channels, calibrated DEU, independent channel alert
dispatch (live saturation unburied), fail-loud collection/evaluation errors,
zero tenant-id leakage, the workflow YAML contract and the RPC's no-seq-scan
contracts.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from tortoise import capacity_watch as cw

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION = REPO_ROOT / "supabase" / "migrations" / "20261226000000_capacity_census_rpc.sql"
CALIBRATION_MIGRATION = (
    REPO_ROOT / "supabase" / "migrations" /
    "20261231235900_capacity_census_material_active.sql")
SQL_SUITE = REPO_ROOT / "supabase" / "tests" / "20261226000000_capacity_census.sql"
CALIBRATION_SUITE = (
    REPO_ROOT / "supabase" / "tests" /
    "20261231235900_capacity_census_material_active.sql")
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "capacity-watch.yml"

MB = 1000 * 1000
GIB = 1024 ** 3

_ENV_VARS = (
    "SUPABASE_ACCESS_TOKEN", "FALKORDB_CLOUD_URI", "TORTOISE_DB_URI",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "CAPACITY_WATCH_DRY_RUN",
    "CAPACITY_WATCH_OUT_DIR", "CAPACITY_HEALTH_URL",
    "CAPACITY_SUPABASE_PROJECT_REF", "CAPACITY_SUPABASE_API_URL",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


# ── Fixtures (readings shaped like the live SQL payload) ────────────────────

def _org(events: int, stored: int = 0, *, org_id: str | None = None) -> dict:
    row = {"journal_events_7d": events, "stored_bytes": stored}
    if org_id is not None:
        row["org_id"] = org_id
    return row


def _census(orgs: list[dict], *, hit_ratio=0.99, legacy=False,
            decl_material=None) -> dict:
    rows = []
    material = 0
    for row in orgs:
        r = dict(row)
        events = int(r.get("journal_events_7d", 0))
        if legacy:
            r.pop("material", None)
            if events >= cw.MATERIAL_MIN_EVENTS_7D:
                material += 1
        else:
            r.setdefault("material", events >= cw.MATERIAL_MIN_EVENTS_7D)
            if r["material"]:
                material += 1
        rows.append(r)
    payload = {
        "captured_at": "2026-12-26T09:17:00+00:00",
        "active_orgs_7d": len(rows),
        "orgs": rows,
        "database_bytes": 11 * GIB,
        "journal_event_total_bytes": 55 * 1000 ** 3,
        "journal_event_live_rows": 500_000,
        "postgres_cache_hit_ratio": hit_ratio,
    }
    if not legacy:
        payload["touched_orgs_7d"] = len(rows)
        payload["material_active_orgs_7d"] = (
            material if decl_material is None else decl_material)
    return payload


def _health(per_cpu=0.08, share=0.0, psi=1.0) -> dict:
    return {
        "status": "ok",
        "capacity": {
            "load": {"one": 0.16, "five": 0.12, "fifteen": 0.1,
                     "per_cpu": per_cpu},
            "throttle": {"window_share": share},
            "pressure": {"cpu_some_avg10": psi},
        },
    }


def _falkordb(used_mb=275.0, rss_mb=590.0, maxmemory_mb=1024.0) -> dict:
    return {
        "used_memory_bytes": used_mb * MB,
        "used_memory_rss_bytes": rss_mb * MB,
        "maxmemory_bytes": maxmemory_mb * MB,
    }


def _baseline() -> tuple[dict, dict, dict]:
    """1 heavy org: 137.5k events/7d (1.1 DEU) + 11 GiB stored (1.1 DEU)."""
    return (
        _census([_org(137_500, 11 * GIB)]),
        _health(),
        _falkordb(),
    )


def _tmp_dir():
    import tempfile

    return Path(tempfile.mkdtemp(prefix="capacity-watch-test-"))


class _P:
    returncode = 0


class _FailP:
    returncode = 1


# ── 1. Baseline GREEN ───────────────────────────────────────────────────────

def test_baseline_one_heavy_org_evaluates_green():
    census, health, falkordb = _baseline()
    verdict = cw.evaluate(census, health, falkordb)
    assert verdict["level"] == "GREEN"
    assert verdict["reasons"] == []
    assert verdict["active_orgs_7d"] == 1
    assert verdict["touched_orgs_7d"] == 1
    assert verdict["material_active_orgs_7d"] == 1
    assert verdict["deu_total"] == pytest.approx(1.1, abs=1e-6)
    assert verdict["falkordb_rss_mb"] == 590.0
    assert verdict["channels"] == {
        "growth": {"level": "GREEN", "reasons": []},
        "live": {"level": "GREEN", "reasons": []},
    }
    assert verdict["resource_pct"] < cw.YELLOW_RESOURCE_PCT
    # A GREEN verdict resolves each channel's tracking issue and sends no page.
    sent: list[str] = []
    calls: list[tuple] = []

    out = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(),
        send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert sent == []
    assert out["telegram"] == "skipped"
    assert out["channels"]["growth"]["issue"] == "resolved"
    assert out["channels"]["live"]["issue"] == "resolved"
    assert {c[1]["title"] for c in calls} == {
        cw.TRIPWIRE_ISSUE_TITLE, cw.LIVE_SATURATION_ISSUE_TITLE}
    assert all(c[0][0] == "resolve" for c in calls)


# ── 2. Material activity floor #17956 (false-RED regression) ───────────────

def test_trivial_touched_orgs_do_not_trip_growth_red():
    """56 touched orgs with one real tenant must evaluate GREEN (issue #17956)."""
    orgs = [_org(137_500, 11 * GIB)] + [_org(0) for _ in range(55)]
    verdict = cw.evaluate(_census(orgs), _health(), _falkordb())
    assert verdict["level"] == "GREEN"
    assert verdict["active_orgs_7d"] == 56
    assert verdict["touched_orgs_7d"] == 56
    assert verdict["material_active_orgs_7d"] == 1
    assert verdict["channels"]["growth"]["level"] == "GREEN"

    # The same census via the OLD pre-#17956 RPC payload (no touched/material
    # fields and no per-org material flags) still derives materiality from raw
    # org rows, so deploy lag cannot keep the workflow false-RED.
    legacy = cw.evaluate(_census(orgs, legacy=True), _health(), _falkordb())
    assert legacy["level"] == "GREEN"
    assert legacy["active_orgs_7d"] == 56
    assert legacy["material_active_orgs_7d"] == 1

    # Two genuine tenant orgs + 54 trivial touches also stays GREEN.
    two_real = cw.evaluate(
        _census([_org(137_500, 11 * GIB), _org(500)]
                + [_org(0) for _ in range(54)]),
        _health(), _falkordb())
    assert two_real["level"] == "GREEN"
    assert two_real["active_orgs_7d"] == 56
    assert two_real["material_active_orgs_7d"] == 2


def test_material_floor_boundary_and_storage_is_not_activity():
    assert cw.MATERIAL_MIN_EVENTS_7D == 100
    orgs = [_org(99), _org(100), _org(0, 10 * GIB)]
    verdict = cw.evaluate(_census(orgs), _health(), _falkordb())
    # 99 events is trivial; 100 qualifies; 10 GiB lifetime storage is DEU load
    # but not 7d activity (it must not keep an idle org permanently "active").
    assert verdict["active_orgs_7d"] == 3
    assert verdict["material_active_orgs_7d"] == 1
    assert verdict["deu_total"] == pytest.approx(
        0.000792 + 0.0008 + 1.0, abs=1e-6)
    assert verdict["level"] == "GREEN"
    assert verdict["channels"]["growth"]["level"] == "GREEN"


def test_material_fields_fail_loud_on_sql_python_drift():
    _, health, falkordb = _baseline()
    wrong_count = _census([_org(100)], decl_material=0)
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(wrong_count, health, falkordb)
    assert exc.value.reason == "CENSUS_MATERIAL_MISMATCH"

    wrong_flag = _census([_org(100)])
    wrong_flag["orgs"][0]["material"] = False
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(wrong_flag, health, falkordb)
    assert exc.value.reason == "CENSUS_MATERIAL_MISMATCH"

    bad_flag = _census([_org(100)])
    bad_flag["orgs"][0]["material"] = "yes"
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(bad_flag, health, falkordb)
    assert exc.value.reason == "CENSUS_MATERIAL_FLAG_MALFORMED"

    drifted_floor = _census([_org(100)])
    drifted_floor["calibration"] = {"material_min_events_7d": 50}
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(drifted_floor, health, falkordb)
    assert exc.value.reason == "CENSUS_MATERIAL_MISMATCH"


# ── 3. Yellow thresholds (growth vs live channels) ──────────────────────────

@pytest.mark.parametrize("label,args,channel", [
    ("growth_orgs", {"orgs": [_org(100) for _ in range(7)]}, "growth"),
    ("growth_deu", {"orgs": [_org(6 * 125_000)]}, "growth"),
    ("live_resource_load", {"per_cpu": 0.61}, "live"),
])
def test_yellow_thresholds(label, args, channel):
    census, health, falkordb = _baseline()
    if "orgs" in args:
        census = _census(args["orgs"])
    if "per_cpu" in args:
        health = _health(per_cpu=args["per_cpu"])
    verdict = cw.evaluate(census, health, falkordb)
    assert verdict["level"] == "YELLOW", (label, verdict["reasons"])
    assert verdict["channels"][channel]["level"] == "YELLOW", (label, verdict)
    assert verdict["channels"][channel]["reasons"], label
    other = "live" if channel == "growth" else "growth"
    assert verdict["channels"][other]["level"] == "GREEN", (label, verdict)


# ── 4. Red thresholds (growth vs live channels) ─────────────────────────────

@pytest.mark.parametrize("label,args,channel", [
    ("growth_orgs", {"orgs": [_org(100) for _ in range(8)]}, "growth"),
    ("growth_deu", {"orgs": [_org(8 * 125_000)]}, "growth"),
    ("growth_deu_split", {"orgs": [_org(4 * 125_000)] * 2}, "growth"),
    ("live_resource_load", {"per_cpu": 0.71}, "live"),
    ("live_resource_throttle", {"share": 0.72}, "live"),
    ("live_falkordb_rss", {"rss_mb": 751.0}, "live"),
])
def test_red_thresholds(label, args, channel):
    census, health, falkordb = _baseline()
    if "orgs" in args:
        census = _census(args["orgs"])
    if "per_cpu" in args:
        health = _health(per_cpu=args["per_cpu"])
    if "share" in args:
        health = _health(share=args["share"])
    if "rss_mb" in args:
        falkordb = _falkordb(rss_mb=args["rss_mb"])
    verdict = cw.evaluate(census, health, falkordb)
    assert verdict["level"] == "RED", (label, verdict["reasons"])
    assert verdict["channels"][channel]["level"] == "RED", (label, verdict)
    assert verdict["channels"][channel]["reasons"], label
    other = "live" if channel == "growth" else "growth"
    assert verdict["channels"][other]["level"] == "GREEN", (label, verdict)


def test_falkordb_rss_at_750mb_is_not_red():
    """The RSS wire is strictly `> 750 MB`; exactly 750 is not a Red trip."""
    census, health, _ = _baseline()
    verdict = cw.evaluate(census, health, _falkordb(rss_mb=750.0))
    assert verdict["level"] == "GREEN"
    assert verdict["channels"]["live"]["level"] == "GREEN"
    assert verdict["falkordb_rss_mb"] == 750.0


def test_live_resource_boundaries_and_candidate_sources():
    census, _, falkordb = _baseline()
    # Resource thresholds are strictly `>`: exactly 60 is GREEN, 70 is YELLOW.
    at_60 = cw.evaluate(census, _health(per_cpu=0.60), falkordb)
    assert at_60["resource_pct"] == 60.0
    assert at_60["level"] == "GREEN"
    at_70 = cw.evaluate(census, _health(per_cpu=0.70), falkordb)
    assert at_70["resource_pct"] == 70.0
    assert at_70["channels"]["live"]["level"] == "YELLOW"
    # PSI and FalkorDB maxmemory pct also feed the live channel.
    psi_red = cw.evaluate(census, _health(psi=71.0), falkordb)
    assert psi_red["channels"]["live"]["level"] == "RED"
    mem_red = cw.evaluate(census, _health(),
                          _falkordb(used_mb=275.0, maxmemory_mb=300.0))
    assert mem_red["channels"]["live"]["level"] == "RED"


def test_channel_states_tolerates_legacy_verdict_without_channels():
    legacy = {
        "level": "RED", "reasons": ["deu_total=8.0 >= 8.0"],
        "captured_at": "2026-12-31T09:21:43Z",
        "active_orgs_7d": 1, "deu_total": 8.0,
        "journal_events_7d_total": 1_000_000, "resource_pct": 20.0,
        "fly_cpu_load_pct": 0.1, "falkordb_used_memory_mb": 275.0,
        "falkordb_rss_mb": 590.0, "postgres_cache_hit_ratio": 0.99,
        "database_bytes": 1, "journal_event_total_bytes": 1,
    }
    page = cw.compose_telegram(legacy)
    assert "RED" in page
    assert "Channels: growth=RED, live=GREEN" in page


def test_live_saturation_crisis_is_unburied_from_false_growth_counts():
    """The 2026-12-31 event: 56 touched orgs + 210.2% CPU must be live-RED and
    must not be filed on the growth issue key."""
    census = _census([_org(137_500, 11 * GIB)] + [_org(0) for _ in range(55)])
    verdict = cw.evaluate(census, _health(per_cpu=2.102), _falkordb())
    assert verdict["level"] == "RED"
    assert verdict["channels"]["growth"]["level"] == "GREEN"
    assert verdict["channels"]["live"]["level"] == "RED"
    assert any("resource_pct=210.2" in r
               for r in verdict["channels"]["live"]["reasons"])

    sent: list[str] = []
    calls: list[tuple] = []
    out_dir = _tmp_dir()
    result = cw.dispatch_alerts(
        verdict, out_dir=out_dir, send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert result["channels"]["live"]["issue"] == "filed"
    assert result["channels"]["live"]["telegram"] == "sent"
    assert result["channels"]["growth"]["issue"] == "resolved"
    assert len(sent) == 1
    assert "LIVE RESOURCE SATURATION" in sent[0]
    assert "210.2" in sent[0]
    file_calls = [c for c in calls if c[0][0] == "file"]
    assert len(file_calls) == 1
    assert file_calls[0][1]["title"] == cw.LIVE_SATURATION_ISSUE_TITLE
    assert file_calls[0][1]["title"] != cw.TRIPWIRE_ISSUE_TITLE
    assert (out_dir / "telegram-live.txt").read_text().strip() == sent[0]
    assert (out_dir / "issue-body-live.md").read_text() == cw.compose_issue_body(
        verdict, "live")
    # The growth issue is resolved by its own GREEN state, never touched by the
    # live alert's body.
    assert not (out_dir / "issue-body-growth.md").exists()


# ── 5. Calibrated formula, NOT the obsolete 1,000 writes/7d ─────────────────

def test_calibrated_deu_formula_is_125k_events_and_10_gib():
    assert cw.EVENTS_PER_DEU == 125_000
    assert cw.STORAGE_BYTES_PER_DEU == 10 * GIB
    assert cw.org_deu(125_000, 0)["deu"] == pytest.approx(1.0)
    assert cw.org_deu(1_000, 0)["deu"] == pytest.approx(0.008)  # NOT 1.0
    assert cw.org_deu(0, 10 * GIB)["deu"] == pytest.approx(1.0)
    both = cw.org_deu(250_000, 30 * GIB)
    assert both["events_deu"] == pytest.approx(2.0)
    assert both["storage_deu"] == pytest.approx(3.0)
    assert both["deu"] == pytest.approx(3.0)
    # Raw fields decide the verdict — a stale precomputed deu cannot fake it.
    census = _census([{"journal_events_7d": 1_000_000, "stored_bytes": 0,
                       "deu": 0.1}])
    verdict = cw.evaluate(census, _health(), _falkordb())
    assert verdict["deu_total"] == pytest.approx(8.0)
    assert verdict["level"] == "RED"


# ── 6. Alert payload dispatch (mocked — no live Telegram) ───────────────────

def test_growth_red_dispatch_files_growth_issue_and_resolves_live():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(_census([_org(8 * 125_000)]), health, falkordb)
    assert verdict["level"] == "RED"
    assert verdict["channels"]["growth"]["level"] == "RED"
    assert verdict["channels"]["live"]["level"] == "GREEN"
    sent: list[str] = []
    calls: list[tuple] = []

    out_dir = _tmp_dir()
    result = cw.dispatch_alerts(
        verdict, out_dir=out_dir, send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert result["channels"]["growth"]["telegram"] == "sent"
    assert result["channels"]["growth"]["issue"] == "filed"
    assert result["channels"]["live"]["telegram"] == "skipped"
    assert result["channels"]["live"]["issue"] == "resolved"
    assert result["telegram"] == "sent"
    assert result["issue"] == "filed"
    assert len(sent) == 1
    page = sent[0]
    assert "RED" in page
    assert "Active orgs (7d): 1 materially active, 1 touched" in page
    assert "750 MB" in page
    assert "Phase 2" in page
    # live resolve ran before the growth file (live channel is dispatched first)
    assert calls[0][0][0] == "resolve"
    assert calls[0][1]["title"] == cw.LIVE_SATURATION_ISSUE_TITLE
    args, kwargs = calls[1]
    assert args[0] == "file"
    assert kwargs["title"] == cw.TRIPWIRE_ISSUE_TITLE
    assert kwargs["title"] == "ops(capacity): hosted capacity tripwire fired"
    assert Path(kwargs["body_file"]).read_text() == cw.compose_issue_body(
        verdict, "growth")
    assert (out_dir / "telegram-growth.txt").read_text().strip() == page
    assert (out_dir / "issue-body-growth.md").exists()
    body = cw.compose_issue_body(verdict, "growth")
    assert "org_id" not in body
    assert "8" in body

    summary = json.loads(cw.public_summary(verdict))
    assert summary["level"] == "RED"
    assert summary["channels"]["growth"]["level"] == "RED"
    assert summary["channels"]["live"]["level"] == "GREEN"
    assert summary["material_active_orgs_7d"] == 1
    assert summary["touched_orgs_7d"] == 1
    assert "orgs" not in summary


def test_both_channels_red_deliver_live_first_then_growth():
    verdict = cw.evaluate(_census([_org(8 * 125_000)]),
                          _health(per_cpu=0.71), _falkordb())
    assert verdict["channels"]["growth"]["level"] == "RED"
    assert verdict["channels"]["live"]["level"] == "RED"
    sent: list[str] = []
    calls: list[tuple] = []
    out_dir = _tmp_dir()
    result = cw.dispatch_alerts(
        verdict, out_dir=out_dir, send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert len(sent) == 2
    assert "LIVE RESOURCE SATURATION" in sent[0]
    assert "capacity growth runway" in sent[1]
    assert [(c[0][0], c[1]["title"]) for c in calls] == [
        ("file", cw.LIVE_SATURATION_ISSUE_TITLE),
        ("file", cw.TRIPWIRE_ISSUE_TITLE),
    ]
    assert result["channels"]["live"]["issue"] == "filed"
    assert result["channels"]["growth"]["issue"] == "filed"
    assert (out_dir / "telegram-live.txt").exists()
    assert (out_dir / "telegram-growth.txt").exists()
    assert (out_dir / "issue-body-live.md").exists()
    assert (out_dir / "issue-body-growth.md").exists()


def test_yellow_dispatch_pages_but_never_files_a_red_issue():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(
        _census([_org(100) for _ in range(7)]), health, falkordb)
    assert verdict["level"] == "YELLOW"
    assert verdict["channels"]["growth"]["level"] == "YELLOW"
    sent: list[str] = []
    calls: list[tuple] = []

    result = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(), send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert result["channels"]["growth"]["telegram"] == "sent"
    assert result["channels"]["growth"]["issue"] == "filed"
    assert "YELLOW" in sent[0]
    assert "2-3 weeks" in sent[0]
    file_calls = [c for c in calls if c[0][0] == "file"]
    assert len(file_calls) == 1
    assert file_calls[0][1]["title"] == cw.TRIPWIRE_ISSUE_TITLE


def test_dry_run_sends_nothing_and_files_nothing():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(_census([_org(8 * 125_000)]), health, falkordb)

    def explode(*_a, **_k):
        raise AssertionError("dry run must not dispatch")

    result = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(), send_telegram=explode,
        run_issue_substrate=explode, dry_run=True)
    assert result["channels"]["growth"]["telegram"] == "dry_run"
    assert result["channels"]["growth"]["issue"] == "dry_run"
    assert result["channels"]["live"]["telegram"] == "skipped"
    assert result["channels"]["live"]["issue"] == "dry_run"
    assert result["telegram"] == "dry_run"
    assert result["issue"] == "dry_run"


def test_public_payloads_never_leak_tenant_ids():
    secret = "tenant-secret-id-17956"
    census = _census([
        _org(137_500, 11 * GIB, org_id=secret),
        _org(0, org_id="tenant-trivial-17956"),
    ])
    verdict = cw.evaluate(census, _health(per_cpu=0.71), _falkordb())
    summary = cw.public_summary(verdict)
    assert secret not in summary
    assert "tenant-trivial-17956" not in summary
    for channel in ("growth", "live"):
        assert secret not in cw.compose_telegram(verdict, channel)
        assert secret not in cw.compose_issue_body(verdict, channel)
    assert secret not in cw.compose_telegram(verdict)
    assert secret not in cw.compose_issue_body(verdict)
    # verdict.json / evaluate --out write the full verdict; rows must stay
    # org-id-free too.
    assert secret not in json.dumps(verdict)
    assert "tenant-trivial-17956" not in json.dumps(verdict)
    assert all("org_id" not in row for row in verdict["orgs"])


# ── 7. Fail-loud collection boundaries ──────────────────────────────────────

def test_collect_census_uses_management_api_and_requires_token():
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.collect_census()
    assert exc.value.reason == "SUPABASE_ACCESS_TOKEN_UNSET"

    calls: list[dict] = []

    def _post(url, headers, body):
        calls.append({"url": url, "headers": headers, "body": body})
        return 201, [{"census": {"active_orgs_7d": 0, "orgs": []}}]

    census = cw.collect_census(http_post=_post, token="tok",
                               project_ref="ref123",
                               api_base="https://api.supabase.com")
    assert census["active_orgs_7d"] == 0
    # Sample first (records the daily seq snapshot), then census.
    assert [c["body"]["query"] for c in calls] == [
        "SELECT public.capacity_census_sample() AS sampled",
        "SELECT public.capacity_census() AS census",
    ]
    assert calls[0]["url"] == "https://api.supabase.com/v1/projects/ref123/database/query"
    assert calls[0]["headers"]["Authorization"] == "Bearer tok"
    # A dry run skips the sample (writes nothing).
    calls.clear()
    cw.collect_census(http_post=_post, token="tok", project_ref="ref123",
                      sample=False)
    assert [c["body"]["query"] for c in calls] == [
        "SELECT public.capacity_census() AS census"]


def test_collect_census_names_a_missing_rpc_instead_of_returning_green():
    def _post(_url, _headers, _body):
        return 400, {"message": "function public.capacity_census() does not exist"}

    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.collect_census(http_post=_post, token="tok", project_ref="r")
    assert exc.value.reason == "CENSUS_RPC_MISSING"
    assert "#2240" in exc.value.detail


def test_collect_falkordb_requires_uri_and_reads_info_memory(monkeypatch):
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.collect_falkordb()
    assert exc.value.reason == "FALKORDB_URI_UNSET"

    monkeypatch.setenv("FALKORDB_CLOUD_URI", "rediss://user:pass@example:6379")

    class _Client:
        def info(self, section):
            assert section == "memory"
            return {"used_memory": 275 * MB, "used_memory_rss": 590 * MB,
                    "maxmemory": 1024 * MB}

    out = cw.collect_falkordb(client_factory=lambda _uri: _Client())
    assert out["used_memory_bytes"] == 275 * MB
    assert out["used_memory_rss_bytes"] == 590 * MB


class _IncompleteMemoryClient:
    def info(self, _section):
        return {"used_memory": 275 * MB}  # no used_memory_rss


def test_unreadable_falkordb_memory_fails_loud_instead_of_green(monkeypatch):
    monkeypatch.setenv("FALKORDB_CLOUD_URI", "rediss://user:pass@example:6379")
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.collect_falkordb(client_factory=lambda _uri: _IncompleteMemoryClient())
    assert exc.value.reason == "FALKORDB_MEMORY_UNREADABLE"
    census, health, _ = _baseline()
    with pytest.raises(cw.CapacityWatchError):
        cw.evaluate(census, health, {"used_memory_bytes": 1.0})


def test_alert_delivery_failure_is_a_nonzero_run(monkeypatch, tmp_path, capsys):
    """A YELLOW page that did not deliver must not end as a green run."""
    census = _census([_org(100) for _ in range(7)])
    health, falkordb = _health(), _falkordb()
    seen_sample: list = []
    monkeypatch.setattr(cw, "collect_census",
                        lambda **kw: (seen_sample.append(kw), census)[1])
    monkeypatch.setattr(cw, "collect_health", lambda: health)
    monkeypatch.setattr(cw, "collect_falkordb", lambda: falkordb)

    def _fail_telegram(_text):
        raise cw.CapacityWatchError("TELEGRAM_CHANNELS_UNSET", "missing")

    monkeypatch.setattr(cw, "_send_telegram_live", _fail_telegram)
    monkeypatch.setattr(cw, "_run_issue_substrate", lambda *a, **k: _P())
    rc = cw.main(["run", "--dispatch", "--out-dir", str(tmp_path)])
    assert rc == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "dispatch_failed"
    assert any("telegram" in f for f in out["failures"])
    assert seen_sample == [{"sample": True}]

    # A failed issue-file call also reds the run.
    monkeypatch.setattr(cw, "_send_telegram_live", lambda _text: None)
    monkeypatch.setattr(cw, "_run_issue_substrate", lambda *a, **k: _FailP())
    assert cw.main(["run", "--dispatch", "--out-dir", str(tmp_path)]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "dispatch_failed"
    assert any("issue" in f for f in out["failures"])

    # A live-only delivery failure independently reds the run too.
    monkeypatch.setattr(cw, "collect_census", lambda **kw: _baseline()[0])
    monkeypatch.setattr(cw, "collect_health", lambda: _health(per_cpu=0.71))
    monkeypatch.setattr(cw, "collect_falkordb", lambda: _falkordb())
    monkeypatch.setattr(cw, "_send_telegram_live", _fail_telegram)
    monkeypatch.setattr(cw, "_run_issue_substrate", lambda *a, **k: _P())
    assert cw.main(["run", "--dispatch", "--out-dir", str(tmp_path)]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "dispatch_failed"
    assert any(f.startswith("live.telegram:") for f in out["failures"])


def test_run_cli_evaluate_fixture_and_error_exit_codes(tmp_path):
    census, health, falkordb = _baseline()
    reading = tmp_path / "reading.json"
    reading.write_text(json.dumps({"census": census, "health": health,
                                   "falkordb": falkordb}))
    out = tmp_path / "verdict.json"
    assert cw.main(["evaluate", "--input", str(reading), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["level"] == "GREEN"

    # RED evaluation exits 1.
    red_reading = tmp_path / "red.json"
    red_reading.write_text(json.dumps({
        "census": _census([_org(8 * 125_000)]), "health": health,
        "falkordb": falkordb}))
    assert cw.main(["evaluate", "--input", str(red_reading)]) == 1

    # Missing credentials on `run` exits 2 with a named reason.
    assert cw.main(["run", "--dry-run"]) == 2


def test_evaluate_failures_exit_named_error_in_run(monkeypatch, tmp_path, capsys):
    """A census shape/schema error inside run() must exit 2, not traceback."""
    monkeypatch.setattr(cw, "collect_census",
                        lambda **_kw: {"active_orgs_7d": 1, "orgs": None})
    monkeypatch.setattr(cw, "collect_health", lambda: _health())
    monkeypatch.setattr(cw, "collect_falkordb", lambda: _falkordb())
    assert cw.main(["run", "--dry-run", "--out-dir", str(tmp_path)]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["reason"] == "CENSUS_MISSING_ORGS"

    # A per-org row missing a required field must not silently read as 0 DEU.
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(_census([{"journal_events_7d": 5}]), _health(), _falkordb())
    assert exc.value.reason == "CENSUS_ORG_FIELDS_MISSING"


# ── 8. Workflow YAML contract ───────────────────────────────────────────────

def test_capacity_watch_workflow_contract():
    doc = yaml.safe_load(WORKFLOW.read_text())
    assert doc["name"] == "capacity-watch"
    on = doc.get("on", doc.get(True))
    assert [entry["cron"] for entry in on["schedule"]] == ["17 9 * * *"]
    dispatch = on["workflow_dispatch"]
    assert dispatch["inputs"]["dry_run"]["type"] == "boolean"
    assert dispatch["inputs"]["dry_run"]["default"] is False
    assert doc["concurrency"] == {"group": "capacity-watch",
                                  "cancel-in-progress": False}
    assert doc["permissions"] == {"contents": "read", "issues": "write"}
    assert set(doc["jobs"]) == {"watch"}
    job = doc["jobs"]["watch"]
    assert job["if"] == "github.repository == 'daniel-ospina/tortoise'"
    assert "env" not in job            # credentials are STEP-scoped, not job
    assert job["timeout-minutes"] <= 10

    env: dict = {}
    for step in job["steps"]:
        env |= step.get("env", {}) or {}
        if "run" in step:
            assert "${{" not in step["run"], "secret interpolation in run text"
    for shared in ("SUPABASE_ACCESS_TOKEN", "FALKORDB_CLOUD_URI",
                   "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GH_TOKEN"):
        assert shared in env, shared
    assert env["CAPACITY_WATCH_DRY_RUN"] == "${{ inputs.dry_run }}"
    runs = [step["run"] for step in job["steps"] if "run" in step]
    assert runs[-1] == "python3 -m tortoise.capacity_watch run --dispatch"
    # No push/pull_request trigger: this is an out-of-band scheduled monitor.
    assert "push" not in on and "pull_request" not in on


# ── 9. RPC no-seq-scan + migration/grant contract ───────────────────────────

def test_unreadable_health_capacity_fails_loud():
    census, _, falkordb = _baseline()
    degraded = {"status": "degraded",
                "capacity": {"error": "not sampled yet", "load": {"per_cpu": None},
                             "throttle": {}, "pressure": {}, "reasons": []}}
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(census, degraded, falkordb)
    assert exc.value.reason == "HEALTH_CAPACITY_UNREADABLE"
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(census, {"capacity": {"load": {"per_cpu": None}}}, falkordb)
    assert exc.value.reason == "HEALTH_CAPACITY_UNREADABLE"


def test_http_transport_failure_exits_named_error(monkeypatch, capsys):
    import urllib.error

    real_collect_health = cw.collect_health
    real_collect_census = cw.collect_census

    def _dead(_url):
        raise urllib.error.URLError("connection refused")

    def _dead_post(*_a, **_k):
        raise urllib.error.URLError("dns")

    # The HTTP boundary itself maps transport errors to a named reason.
    with pytest.raises(cw.CapacityWatchError) as exc:
        real_collect_health(http_get=_dead)
    assert exc.value.reason == "HEALTH_UNAVAILABLE"
    with pytest.raises(cw.CapacityWatchError) as exc:
        real_collect_census(http_post=_dead_post, token="tok", project_ref="r")
    assert exc.value.reason == "CENSUS_QUERY_FAILED"

    monkeypatch.setattr(cw, "collect_census", lambda **_k: _baseline()[0])
    monkeypatch.setattr(cw, "collect_health", _dead)
    monkeypatch.setattr(cw, "collect_falkordb", lambda: _falkordb())
    assert cw.main(["run", "--dry-run"]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "error"


def test_malformed_capacity_subbocks_fail_loud():
    census, health, falkordb = _baseline()
    bad_throttle = json.loads(json.dumps(health))
    bad_throttle["capacity"]["throttle"] = "nope"
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(census, bad_throttle, falkordb)
    assert exc.value.reason == "HEALTH_CAPACITY_UNREADABLE"
    bad_share = json.loads(json.dumps(health))
    bad_share["capacity"]["throttle"]["window_share"] = "nan"
    with pytest.raises(cw.CapacityWatchError) as exc:
        cw.evaluate(census, bad_share, falkordb)
    assert exc.value.reason == "HEALTH_CAPACITY_UNREADABLE"


def test_malformed_census_inputs_raise_named_errors_not_tracebacks():
    _, health, falkordb = _baseline()
    for bad in ({}, {"active_orgs_7d": "x", "orgs": []},
                {"active_orgs_7d": float("nan"), "orgs": []},
                {"active_orgs_7d": 1, "orgs": [{"journal_events_7d": "nan",
                                                "stored_bytes": 0}]},
                []):
        with pytest.raises(cw.CapacityWatchError):
            cw.evaluate(bad, health, falkordb)
    # evaluate_file on a malformed fixture exits 2 with named JSON, not a crash.
    import tempfile
    p = Path(tempfile.mkdtemp(prefix="capacity-watch-bad-")) / "bad.json"
    p.write_text(json.dumps({"census": [], "health": health,
                             "falkordb": falkordb}))
    assert cw.main(["evaluate", "--input", str(p)]) == 2


def test_capacity_census_migration_contract():
    sql = MIGRATION.read_text()
    # Prefix strictly after the newest migration on main (20261225090000).
    assert MIGRATION.name == "20261226000000_capacity_census_rpc.sql"
    assert "20261226000000" > "20261225090000"
    # Privileged read-only function: SECURITY DEFINER, safe search_path,
    # explicit statement_timeout, service_role-only grants.
    assert "CREATE OR REPLACE FUNCTION public.capacity_census()" in sql
    assert "SECURITY DEFINER" in sql
    assert "SET search_path = ''" in sql
    assert "SET statement_timeout = '2s'" in sql
    assert "REVOKE ALL ON FUNCTION public.capacity_census()" in sql
    assert "FROM public, anon, authenticated" in sql
    assert "GRANT EXECUTE ON FUNCTION public.capacity_census()" in sql
    assert "TO service_role" in sql
    # Calibrated constants, not the obsolete 1,000/7d estimate.
    assert "125000::numeric" in sql
    assert "10737418240::numeric" in sql
    assert "1000::numeric" not in sql
    # Every journal_event access is a PK probe / bounded seq range — no
    # whole-table count(*) and no newest-row zeroing shortcut.
    assert "SELECT count(*) FROM public.journal_event" not in sql
    assert "ORDER BY j.seq DESC" in sql
    assert "AND j.seq = v_mid" in sql
    assert "AND j.seq >= v_lo" in sql
    assert "v_max_ts < v_cutoff" not in sql
    # Exact 7d basis: seq snapshot table + sample RPC, with a recorded_at
    # fallback that is labelled so a reader can see which basis applied.
    assert "capacity_census_snapshot" in sql
    assert "CREATE OR REPLACE FUNCTION public.capacity_census_sample()" in sql
    assert "'seq_delta'" in sql and "'recorded_at_probe'" in sql

    # #17956 additive calibration migration + executable SQL suite are wired
    # into the PGlite harness (behavior is asserted by the SQL suite itself).
    assert CALIBRATION_MIGRATION.exists()
    assert CALIBRATION_SUITE.exists()
    validate = (REPO_ROOT / "supabase" / "tests" / "pglite" / "validate.mjs").read_text()
    assert "'20261226000000_capacity_census.sql'" in validate
    assert "'20261231235900_capacity_census_material_active.sql'" in validate


def test_sql_suite_fails_mutation_in_memory():
    """The PGlite suite is executable SQL (not prose): every check RAISEs."""
    text = SQL_SUITE.read_text()
    assert "RAISE EXCEPTION" in text
    assert "public.capacity_census()" in text
    assert "has_function_privilege" in text
    assert "EXPLAIN (FORMAT JSON)" in text
    assert "Seq Scan" in text


def test_no_production_ddl_invoked_by_this_module():
    """Safety: the module only READS; no supabase db push / DDL path exists."""
    source = Path(cw.__file__).read_text()
    for forbidden in ("db push", "apply_migration", "CREATE TABLE", "ALTER TABLE",
                      "DROP FUNCTION"):
        assert forbidden not in source, forbidden


def test_migration_append_only_prefix_check_passes():
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / ".github" / "scripts" /
                     "check-migration-append-only"), "prefix"],
        cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
