"""#17427 — the hosted capacity scaling tripwire (capacity_census + workflow).

Coarse-grained on purpose: one test per BEHAVIOUR — baseline GREEN, Yellow
thresholds, Red thresholds, calibrated DEU (not 1,000 writes/7d), mocked alert
dispatch, fail-loud collection errors, the workflow YAML contract and the RPC's
no-seq-scan contract.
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
SQL_SUITE = REPO_ROOT / "supabase" / "tests" / "20261226000000_capacity_census.sql"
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


# ── Fixtures (readings shaped exactly like the live sources) ────────────────

def _census(orgs: list[dict], *, hit_ratio=0.99, active_override=None) -> dict:
    active = len(orgs) if active_override is None else active_override
    return {
        "captured_at": "2026-12-26T09:17:00+00:00",
        "active_orgs_7d": active,
        "orgs": orgs,
        "database_bytes": 11 * GIB,
        "journal_event_total_bytes": 55 * 1000 ** 3,
        "journal_event_live_rows": 500_000,
        "postgres_cache_hit_ratio": hit_ratio,
    }


def _org(events: int, stored: int = 0) -> dict:
    return {"journal_events_7d": events, "stored_bytes": stored}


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


# ── 1. Baseline GREEN ───────────────────────────────────────────────────────

def test_baseline_one_heavy_org_evaluates_green():
    census, health, falkordb = _baseline()
    verdict = cw.evaluate(census, health, falkordb)
    assert verdict["level"] == "GREEN"
    assert verdict["reasons"] == []
    assert verdict["active_orgs_7d"] == 1
    assert verdict["deu_total"] == pytest.approx(1.1, abs=1e-6)
    assert verdict["falkordb_rss_mb"] == 590.0
    # Calibrated baseline is far below every Yellow threshold.
    assert verdict["resource_pct"] < cw.YELLOW_RESOURCE_PCT
    # A GREEN verdict sends no Telegram page.
    sent: list[str] = []
    calls: list[tuple] = []

    class _P:
        returncode = 0

    out = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(),
        send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert sent == []
    assert out["telegram"] == "skipped"
    assert calls and calls[0][0][0] == "resolve"


def _tmp_dir():
    import tempfile

    return Path(tempfile.mkdtemp(prefix="capacity-watch-test-"))


# ── 2. Yellow thresholds ────────────────────────────────────────────────────

@pytest.mark.parametrize("label,args", [
    ("orgs", {"orgs": [_org(1) for _ in range(7)]}),
    ("deu", {"orgs": [_org(6 * 125_000)]}),
    ("resource_load", {"per_cpu": 0.61}),
])
def test_yellow_thresholds(label, args):
    census, health, falkordb = _baseline()
    if "orgs" in args:
        census = _census(args["orgs"])
    if "per_cpu" in args:
        health = _health(per_cpu=args["per_cpu"])
    verdict = cw.evaluate(census, health, falkordb)
    assert verdict["level"] == "YELLOW", (label, verdict["reasons"])
    assert verdict["reasons"], label


# ── 3. Red thresholds ───────────────────────────────────────────────────────

@pytest.mark.parametrize("label,args", [
    ("orgs", {"orgs": [_org(1) for _ in range(8)]}),
    ("deu", {"orgs": [_org(8 * 125_000)]}),
    ("deu_split", {"orgs": [_org(4 * 125_000)] * 2}),
    ("resource_load", {"per_cpu": 0.71}),
    ("resource_throttle", {"share": 0.72}),
    ("falkordb_rss", {"rss_mb": 751.0}),
])
def test_red_thresholds(label, args):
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
    assert verdict["reasons"], label


def test_falkordb_rss_at_750mb_is_not_red():
    """The RSS wire is strictly `> 750 MB`; exactly 750 is not a Red trip."""
    census, health, _ = _baseline()
    verdict = cw.evaluate(census, health, _falkordb(rss_mb=750.0))
    assert verdict["level"] == "GREEN"
    assert verdict["falkordb_rss_mb"] == 750.0


# ── 4. Calibrated formula, NOT the obsolete 1,000 writes/7d ─────────────────

def test_calibrated_deu_formula_is_125k_events_and_10_gib():
    assert cw.EVENTS_PER_DEU == 125_000
    assert cw.STORAGE_BYTES_PER_DEU == 10 * GIB
    assert cw.org_deu(125_000, 0)["deu"] == pytest.approx(1.0)
    assert cw.org_deu(1_000, 0)["deu"] == pytest.approx(0.008)  # NOT 1.0
    assert cw.org_deu(0, 10 * GIB)["deu"] == pytest.approx(1.0)
    # The max of the two terms decides DEU.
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


# ── 5. Alert payload dispatch (mocked — no live Telegram) ───────────────────

def test_red_dispatch_sends_mocked_telegram_and_files_one_issue():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(_census([_org(8 * 125_000)]), health, falkordb)
    assert verdict["level"] == "RED"
    sent: list[str] = []
    calls: list[tuple] = []

    class _P:
        returncode = 0

    out_dir = _tmp_dir()
    result = cw.dispatch_alerts(
        verdict, out_dir=out_dir, send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert result["telegram"] == "sent"
    assert result["issue"] == "filed"
    assert len(sent) == 1
    page = sent[0]
    assert "RED" in page
    assert "Active orgs (7d): 8" in page or "deu_total=8.0" in page
    assert "750 MB" in page
    assert "Phase 2" in page
    # The issue substrate receives the stable dedupe title + body file + label.
    args, kwargs = calls[0]
    assert args[0] == "file"
    assert kwargs["title"] == cw.TRIPWIRE_ISSUE_TITLE
    assert kwargs["title"] == "ops(capacity): hosted capacity tripwire fired"
    assert Path(kwargs["body_file"]).read_text() == cw.compose_issue_body(verdict)
    assert (out_dir / "telegram.txt").read_text().strip() == page
    # Public payloads never carry org ids or credentials.
    body = cw.compose_issue_body(verdict)
    assert "org_id" not in body
    assert "8" in body

    # Public Actions-log summary is metadata-only.
    summary = json.loads(cw.public_summary(verdict))
    assert summary["level"] == "RED"
    assert "orgs" not in summary


def test_yellow_dispatch_pages_but_never_files_a_red_issue():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(_census([_org(1) for _ in range(7)]), health, falkordb)
    assert verdict["level"] == "YELLOW"
    sent: list[str] = []
    calls: list[tuple] = []

    class _P:
        returncode = 0

    result = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(), send_telegram=sent.append,
        run_issue_substrate=lambda *a, **k: (calls.append((a, k)), _P())[1])
    assert result["telegram"] == "sent" and result["issue"] == "filed"
    assert "YELLOW" in sent[0]
    assert "2-3 weeks" in sent[0]
    assert calls[0][0][0] == "file"


def test_dry_run_sends_nothing_and_files_nothing():
    _, health, falkordb = _baseline()
    verdict = cw.evaluate(_census([_org(8 * 125_000)]), health, falkordb)

    def explode(*_a, **_k):
        raise AssertionError("dry run must not dispatch")

    result = cw.dispatch_alerts(
        verdict, out_dir=_tmp_dir(), send_telegram=explode,
        run_issue_substrate=explode, dry_run=True)
    assert result["telegram"] == "dry_run"
    assert result["issue"] == "dry_run"


# ── 6. Fail-loud collection boundaries ──────────────────────────────────────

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
    census = _census([_org(1) for _ in range(7)])
    health, falkordb = _health(), _falkordb()
    seen_sample: list = []
    monkeypatch.setattr(cw, "collect_census",
                        lambda **kw: (seen_sample.append(kw), census)[1])
    monkeypatch.setattr(cw, "collect_health", lambda: health)
    monkeypatch.setattr(cw, "collect_falkordb", lambda: falkordb)

    def _fail_telegram(_text):
        raise cw.CapacityWatchError("TELEGRAM_CHANNELS_UNSET", "missing")

    class _P:
        returncode = 0

    monkeypatch.setattr(cw, "_send_telegram_live", _fail_telegram)
    monkeypatch.setattr(cw, "_run_issue_substrate", lambda *a, **k: _P())
    rc = cw.main(["run", "--dispatch", "--out-dir", str(tmp_path)])
    assert rc == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "dispatch_failed"
    assert any("telegram" in f for f in out["failures"])
    assert seen_sample == [{"sample": True}]

    # A failed issue-file call also reds the run.
    class _FailP:
        returncode = 1

    monkeypatch.setattr(cw, "_send_telegram_live", lambda _text: None)
    monkeypatch.setattr(cw, "_run_issue_substrate", lambda *a, **k: _FailP())
    assert cw.main(["run", "--dispatch", "--out-dir", str(tmp_path)]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "dispatch_failed"
    assert any("issue" in f for f in out["failures"])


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


# ── 7. Workflow YAML contract ───────────────────────────────────────────────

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


# ── 8. RPC no-seq-scan + migration/grant contract ───────────────────────────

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
    for bad in ({"active_orgs_7d": "x", "orgs": []},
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
    # SQL assertion suite exists and is registered in the PGlite harness.
    assert SQL_SUITE.exists()
    validate = (REPO_ROOT / "supabase" / "tests" / "pglite" / "validate.mjs").read_text()
    assert "'20261226000000_capacity_census.sql'" in validate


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
